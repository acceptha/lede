"""Anthropic provider 단위 테스트 — 네트워크/키 없이 에러 매핑과 summarize() 본체를 검증.

두 층으로 본다:
1. _to_llm_error — SDK 예외 → 파이프라인 예외 변환: 429는 LLMRateLimitError,
   연결 실패·5xx는 LLMTransientError, 그 외(4xx)는 LLMError.
2. summarize() 본체 — 가짜 client 객체를 주입해 응답 해석(tool_use 블록, 스키마 검증)을
   확인한다. 실제 SDK client는 테스트에서 만들지 않는다(네트워크에 닿을 수 있는 객체 0개).

실제 호출은 키·네트워크가 필요해 자동 테스트 대상이 아니다(수동 검증).
"""

from types import SimpleNamespace
from typing import Any

import anthropic
import httpx
import pytest

import app.llm.providers.anthropic as provider_module
from app.llm.provider import LLMError, LLMRateLimitError, LLMTransientError
from app.llm.providers.anthropic import AnthropicProvider, _to_llm_error


def _resp(status: int) -> httpx.Response:
    return httpx.Response(status, request=httpx.Request("POST", "https://api"))


def test_rate_limit_maps_to_retryable():
    exc = anthropic.RateLimitError("429", response=_resp(429), body=None)
    assert isinstance(_to_llm_error(exc), LLMRateLimitError)


def test_server_error_maps_to_transient():
    exc = anthropic.APIStatusError("500", response=_resp(500), body=None)
    mapped = _to_llm_error(exc)
    assert isinstance(mapped, LLMTransientError)
    assert not isinstance(mapped, LLMRateLimitError)


def test_connection_error_maps_to_transient():
    exc = anthropic.APIConnectionError(request=httpx.Request("POST", "https://api"))
    assert isinstance(_to_llm_error(exc), LLMTransientError)


def test_timeout_maps_to_transient():
    # 명시한 타임아웃(60초)에 걸린 호출은 APITimeoutError로 올라온다. 이것이 일시 장애로
    # 분류돼야 "3회 연속이면 요약을 접는다"(DESIGN §5)가 잡 타임아웃보다 먼저 동작한다.
    exc = anthropic.APITimeoutError(request=httpx.Request("POST", "https://api"))
    mapped = _to_llm_error(exc)
    assert isinstance(mapped, LLMTransientError)
    assert not isinstance(mapped, LLMRateLimitError)


def test_bad_request_maps_to_permanent():
    exc = anthropic.BadRequestError("400", response=_resp(400), body=None)
    mapped = _to_llm_error(exc)
    assert isinstance(mapped, LLMError)
    assert not isinstance(mapped, LLMTransientError)


def test_generic_exception_maps_to_llm_error():
    mapped = _to_llm_error(ValueError("boom"))
    assert isinstance(mapped, LLMError)
    assert not isinstance(mapped, LLMTransientError)


# --- summarize() 본체: 가짜 client 주입 ----------------------------------------


class _FakeMessages:
    """SDK의 client.messages 자리. create()가 준비된 응답을 돌려주거나 예외를 던진다."""

    def __init__(self, outcome: Any) -> None:
        self._outcome = outcome
        self.calls: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if isinstance(self._outcome, Exception):
            raise self._outcome
        return self._outcome


class _FakeClient:
    def __init__(self, outcome: Any) -> None:
        self.messages = _FakeMessages(outcome)
        self.closed = False

    async def close(self) -> None:
        self.closed = True


def _message(*blocks: Any, stop_reason: str = "tool_use") -> SimpleNamespace:
    """SDK Message에서 provider가 읽는 부분만 흉내 낸다(content, stop_reason, usage)."""
    return SimpleNamespace(
        content=list(blocks),
        stop_reason=stop_reason,
        usage=SimpleNamespace(input_tokens=100, output_tokens=20, cache_read_input_tokens=0),
    )


def _tool_use(tool_input: Any) -> SimpleNamespace:
    return SimpleNamespace(type="tool_use", name="emit_summary", input=tool_input)


def _text(text: str) -> SimpleNamespace:
    return SimpleNamespace(type="text", text=text)


async def _summarize(outcome: Any):
    provider = AnthropicProvider(client=_FakeClient(outcome))
    return await provider.summarize(title="제목", body="본문")


async def _raises_permanent(outcome: Any) -> None:
    """영구 오류(LLMError이되 일시 장애 계열이 아님) → dead-letter 경로."""
    with pytest.raises(LLMError) as excinfo:
        await _summarize(outcome)
    assert not isinstance(excinfo.value, LLMTransientError)


async def test_summarize_returns_validated_tool_input():
    result = await _summarize(
        _message(
            _text("도구를 호출합니다"),  # 앞에 text 블록이 섞여 있어도 tool_use를 찾아낸다
            _tool_use({"summary_lines": ["첫째", "둘째", "셋째"], "keywords": ["docker"]}),
        )
    )
    assert result.summary_lines == ["첫째", "둘째", "셋째"]
    assert result.keywords == ["docker"]


async def test_summarize_forces_the_summary_tool():
    client = _FakeClient(_message(_tool_use({"summary_lines": ["가"], "keywords": ["docker"]})))
    await AnthropicProvider(model="some-model", client=client).summarize(title="도커", body="본문")

    sent = client.messages.calls[0]
    assert sent["model"] == "some-model"
    # 구조화 출력의 근거: 도구를 하나만 주고 그 도구를 쓰도록 강제한다
    assert sent["tool_choice"] == {"type": "tool", "name": "emit_summary"}
    assert [tool["name"] for tool in sent["tools"]] == ["emit_summary"]
    assert "도커" in sent["messages"][0]["content"]
    # thinking은 쓰지 않는다 — 켜면 강제 tool_choice와 충돌하고 비용만 는다
    assert "thinking" not in sent


async def test_summarize_without_tool_use_block_is_permanent_error():
    # 모델이 도구 대신 글로만 답한 경우(예: max_tokens로 잘림)
    await _raises_permanent(_message(_text("요약입니다"), stop_reason="max_tokens"))


async def test_summarize_with_empty_content_is_permanent_error():
    await _raises_permanent(_message(stop_reason="end_turn"))


@pytest.mark.parametrize(
    "tool_input",
    [
        {"keywords": ["docker"]},  # 필수 필드 누락
        {"summary_lines": "한 줄 문자열", "keywords": ["docker"]},  # 타입 불일치
        # 빈 요약 — 저장되면 영원히 빈 채로 캐싱된다
        {"summary_lines": [], "keywords": ["docker"]},
        {"summary_lines": ["  ", ""], "keywords": ["docker"]},  # 공백뿐인 줄
        # 키워드 0개 — Jaccard가 항상 0이라 어떤 관심사에도 뽑히지 않는 요약이 캐싱된다
        {"summary_lines": ["가"], "keywords": []},
        {"summary_lines": ["가"], "keywords": ["", " ", "\u200b"]},
        {"summary_lines": ["가"]},
        "not a dict",
        None,
    ],
)
async def test_summarize_with_invalid_tool_input_is_permanent_error(tool_input):
    await _raises_permanent(_message(_tool_use(tool_input)))


async def test_summarize_maps_sdk_rate_limit_to_job_level_retry():
    exc = anthropic.RateLimitError("429", response=_resp(429), body=None)
    with pytest.raises(LLMRateLimitError):
        await _summarize(exc)


async def test_summarize_maps_sdk_server_error_to_transient():
    exc = anthropic.APIStatusError("503", response=_resp(503), body=None)
    with pytest.raises(LLMTransientError) as excinfo:
        await _summarize(exc)
    assert not isinstance(excinfo.value, LLMRateLimitError)


async def test_summarize_maps_sdk_timeout_to_transient():
    exc = anthropic.APITimeoutError(request=httpx.Request("POST", "https://api"))
    with pytest.raises(LLMTransientError) as excinfo:
        await _summarize(exc)
    assert not isinstance(excinfo.value, LLMRateLimitError)


async def test_summarize_maps_sdk_bad_request_to_permanent_error():
    await _raises_permanent(anthropic.BadRequestError("400", response=_resp(400), body=None))


async def test_aclose_closes_the_client():
    client = _FakeClient(None)
    await AnthropicProvider(client=client).aclose()
    assert client.closed


# --- SDK 자동 재시도는 끄고, 타임아웃은 명시한다 ---------------------------------


def test_default_client_disables_sdk_retries_and_sets_timeout(monkeypatch):
    # 재시도는 잡(Arq Retry + full jitter)의 일이다(DESIGN §5). SDK가 따로 재시도하면
    # 429가 SDK 안에서 삼켜져 잡이 rate limit을 알지 못하고, 재시도가 두 겹이 된다.
    # 실제 SDK client를 만들지 않도록 생성자를 기록용 가짜로 바꿔 인자만 확인한다.
    created: list[dict[str, Any]] = []

    class _RecordingClient:
        def __init__(self, **kwargs: Any) -> None:
            created.append(kwargs)

    monkeypatch.setattr(provider_module, "AsyncAnthropic", _RecordingClient)

    AnthropicProvider()

    assert len(created) == 1
    assert created[0]["max_retries"] == 0
    # SDK 기본 읽기 타임아웃은 600초다. 3회 연속 실패 = 1800초 = Arq job_timeout이라
    # 잡 타임아웃이 먼저 터진다. 60초(실측 약 5초의 12배)면 3회가 180초에 끝난다.
    timeout = created[0]["timeout"]
    assert isinstance(timeout, anthropic.Timeout)
    assert timeout.read == 60.0
    assert timeout.connect == 5.0
    assert set(created[0]) == {"max_retries", "timeout"}


def test_injected_client_is_used_instead_of_building_one(monkeypatch):
    def _must_not_build(**kwargs: Any) -> None:
        raise AssertionError("client를 주입했는데 SDK client를 새로 만들었다")

    monkeypatch.setattr(provider_module, "AsyncAnthropic", _must_not_build)

    AnthropicProvider(client=_FakeClient(None))  # 예외 없이 생성되면 통과
