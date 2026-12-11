"""Anthropic provider 단위 테스트 — 네트워크/키 없이 에러 매핑과 summarize() 본체를 검증.

두 층으로 본다:
1. _to_llm_error — SDK 예외 → 파이프라인 예외 변환: 429는 LLMRateLimitError,
   연결 실패·408·409·5xx는 LLMTransientError, 401·403·404 등은 LLMConfigError,
   글 탓인 400·413·422만 LLMError(dead-letter).
2. summarize() 본체 — 가짜 client 객체를 주입해 응답 해석(tool_use 블록, 스키마 검증)을
   확인한다. 실제 SDK client는 테스트에서 만들지 않는다(네트워크에 닿을 수 있는 객체 0개).

실제 호출은 키·네트워크가 필요해 자동 테스트 대상이 아니다(수동 검증).
"""

import os
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx
import pytest

import app.llm.providers.anthropic as provider_module
from app.config import Settings
from app.llm.factory import get_provider
from app.llm.provider import LLMConfigError, LLMError, LLMRateLimitError, LLMTransientError
from app.llm.providers.anthropic import AnthropicProvider, _to_llm_error
from app.llm.schema import LLMSummary


def _resp(status: int, headers: dict[str, str] | None = None) -> httpx.Response:
    return httpx.Response(status, headers=headers, request=httpx.Request("POST", "https://api"))


def _status_error(status: int, headers: dict[str, str] | None = None) -> anthropic.APIStatusError:
    return anthropic.APIStatusError(str(status), response=_resp(status, headers), body=None)


# --- 분류표: 상태 코드 → 예외 유형 (DESIGN §5 "LLM 오류 분류") --------------------
# 유형은 "정확히 그 클래스"로 본다(isinstance가 아니라 type). LLMConfigError와
# LLMRateLimitError가 LLMTransientError의 하위라, isinstance로는 서로 바뀌어도 통과한다.

STATUS_TABLE = [
    # 글 때문에 거부된 것 → dead-letter
    (400, LLMError),
    (413, LLMError),
    (422, LLMError),
    # 설정·인증 → 어느 글이든 같은 답. 실행을 즉시 접고 dead-letter에는 쌓지 않는다
    (401, LLMConfigError),
    (403, LLMConfigError),
    (404, LLMConfigError),  # 모델 이름 오타
    (402, LLMConfigError),  # 목록에 없는 4xx도 글을 벌주지 않는 쪽으로
    (405, LLMConfigError),
    # SDK의 재시도 판정(_should_retry)이 "다시 보내면 될 일"로 보는 코드
    (408, LLMTransientError),
    (409, LLMTransientError),
    (500, LLMTransientError),
    (502, LLMTransientError),
    (503, LLMTransientError),
    (529, LLMTransientError),  # Anthropic overloaded
    (429, LLMRateLimitError),
]


@pytest.mark.parametrize(("status", "expected"), STATUS_TABLE)
def test_status_code_classification(status, expected):
    assert type(_to_llm_error(_status_error(status))) is expected


@pytest.mark.parametrize(
    "sdk_error",
    [
        anthropic.AuthenticationError("401", response=_resp(401), body=None),
        anthropic.PermissionDeniedError("403", response=_resp(403), body=None),
        anthropic.NotFoundError("404", response=_resp(404), body=None),
    ],
    ids=["401", "403", "404"],
)
def test_sdk_auth_and_not_found_errors_are_config_errors_not_dead_letters(sdk_error):
    # SDK가 실제로 던지는 하위 클래스로도 같은 결과여야 한다. 이 셋이 영구 오류(LLMError)로
    # 분류되던 때는 키가 틀린 채 사흘을 돌면 밀린 글이 전부 park됐다.
    mapped = _to_llm_error(sdk_error)
    assert type(mapped) is LLMConfigError
    assert type(sdk_error).__name__ in str(mapped)  # 로그에서 무엇을 고칠지 알 수 있게


def test_x_should_retry_header_overrides_status_to_transient():
    # SDK `_should_retry`가 가장 먼저 보는 헤더. 서버가 "다시 보내도 된다"고 했으면
    # 상태 코드가 400이어도 글 탓이 아니다.
    mapped = _to_llm_error(_status_error(400, {"x-should-retry": "true"}))
    assert type(mapped) is LLMTransientError


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({"retry-after": "37"}, 37.0),
        ({"retry-after-ms": "1500", "retry-after": "9"}, 1.5),  # ms가 더 정밀 → 우선
        ({}, None),
        ({"retry-after": "soon"}, None),  # 해석할 수 없으면 "모름"
    ],
)
def test_rate_limit_carries_retry_after_from_response_headers(headers, expected):
    exc = anthropic.RateLimitError("429", response=_resp(429, headers), body=None)
    mapped = _to_llm_error(exc)
    assert type(mapped) is LLMRateLimitError
    assert mapped.retry_after == expected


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
    assert result.summary.summary_lines == ["첫째", "둘째", "셋째"]
    assert result.summary.keywords == ["docker"]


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


async def test_summarize_maps_sdk_auth_error_to_config_error():
    exc = anthropic.AuthenticationError("invalid x-api-key", response=_resp(401), body=None)
    with pytest.raises(LLMConfigError):
        await _summarize(exc)


async def test_summarize_does_not_turn_a_validator_bug_into_a_dead_letter(monkeypatch):
    # 출력 검증에서 ValidationError가 아닌 예외가 나면 그건 우리 코드의 버그다. LLMError로
    # 감싸면 dead-letter에 쌓여 글이 park되고 버그는 묻힌다 → 그대로 올라와야 한다.
    def buggy(value):
        raise RuntimeError("validator bug")

    monkeypatch.setattr(LLMSummary, "model_validate", buggy)
    with pytest.raises(RuntimeError, match="validator bug"):
        await _summarize(_message(_tool_use({"summary_lines": ["a"], "keywords": ["k"]})))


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
        api_key = "sk-test"  # 자격 증명 확인(_require_credentials)을 통과시킨다
        auth_token = None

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


# --- 자격 증명이 없으면 기동 시점에 멈춘다 ---------------------------------------


def _clear_anthropic_env(monkeypatch, tmp_path) -> None:
    """SDK가 자격 증명을 찾는 모든 출처를 비운다(환경변수 + 홈 디렉터리의 프로필)."""
    for name in list(os.environ):
        if name.startswith("ANTHROPIC_"):
            monkeypatch.delenv(name, raising=False)
    for name in ("HOME", "USERPROFILE", "XDG_CONFIG_HOME", "APPDATA"):
        monkeypatch.setenv(name, str(tmp_path))


def test_missing_credentials_fail_at_construction_with_readable_message(monkeypatch, tmp_path):
    # 키가 없어도 SDK는 생성에 성공하고 첫 호출에서 TypeError를 낸다(anthropic.APIError가
    # 아니라 잡이 알아보기 어려운 오류로 죽는다). 생성 시점 = 워커 startup에서 막는다.
    # 실제 SDK client를 만들지만 요청은 보내지 않는다(네트워크 0회).
    _clear_anthropic_env(monkeypatch, tmp_path)
    with pytest.raises(LLMConfigError, match="ANTHROPIC_API_KEY"):
        AnthropicProvider()


def test_factory_surfaces_missing_credentials_for_worker_startup(monkeypatch, tmp_path):
    # 워커 startup이 부르는 경로(get_provider)에서 같은 오류가 나야 "기동 시 실패"가 된다
    _clear_anthropic_env(monkeypatch, tmp_path)
    with pytest.raises(LLMConfigError, match="LLM_PROVIDER=anthropic"):
        get_provider(Settings(_env_file=None, llm_provider="anthropic"))


@pytest.mark.parametrize("variable", ["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"])
async def test_present_credentials_pass_the_startup_check(monkeypatch, tmp_path, variable):
    _clear_anthropic_env(monkeypatch, tmp_path)
    monkeypatch.setenv(variable, "test-value-not-a-real-key")
    provider = AnthropicProvider()  # 예외 없이 생성되면 통과 — 요청은 보내지 않는다
    await provider.aclose()


def test_empty_api_key_counts_as_missing(monkeypatch, tmp_path):
    # `.env`에 `ANTHROPIC_API_KEY=`처럼 이름만 남긴 경우
    _clear_anthropic_env(monkeypatch, tmp_path)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    with pytest.raises(LLMConfigError):
        AnthropicProvider()


# --- 사용량 (LLMUsage) ---------------------------------------------------------
# 두 공급자의 이름이 같은지는 tests/test_summarize.py가 본다. 여기는 Anthropic만의 사정.


async def test_usage_reads_cache_creation_tokens():
    message = _message(_tool_use({"summary_lines": ["가"], "keywords": ["docker"]}))
    message.usage = SimpleNamespace(
        input_tokens=100,
        output_tokens=20,
        cache_read_input_tokens=4096,
        cache_creation_input_tokens=512,
    )
    usage = (await _summarize(message)).usage
    # 캐시에 쓴 분량은 단가가 다르다(쓰기는 입력보다 비싸고 읽기는 싸다) → 따로 센다.
    # input_tokens에 더하지 않는다.
    assert (usage.input_tokens, usage.cache_read_tokens, usage.cache_creation_tokens) == (
        100,
        4096,
        512,
    )


async def test_usage_without_cache_fields_counts_them_as_zero():
    # _message()의 usage에는 cache_creation_input_tokens가 없다(오래된 SDK 응답 모양).
    # 이 공급자에는 캐시가 있으므로 "없다(None)"가 아니라 0이다.
    usage = (
        await _summarize(_message(_tool_use({"summary_lines": ["가"], "keywords": ["k"]})))
    ).usage
    assert (usage.cache_read_tokens, usage.cache_creation_tokens) == (0, 0)


async def test_failed_request_carries_latency_but_no_tokens():
    # 응답이 없으면 토큰은 모른다(0이라고 적지 않는다). 걸린 시간은 잡의 예산을 썼다.
    with pytest.raises(LLMTransientError) as excinfo:
        await _summarize(anthropic.APITimeoutError(request=httpx.Request("POST", "https://api")))
    usage = excinfo.value.usage
    assert usage is not None and usage.provider == "anthropic"
    assert (usage.input_tokens, usage.output_tokens, usage.cache_read_tokens) == (None,) * 3
    assert usage.latency_ms >= 0


async def test_missing_tool_use_block_still_reports_spent_tokens():
    with pytest.raises(LLMError) as excinfo:
        await _summarize(_message(_text("도구 없이 답함")))
    assert excinfo.value.usage is not None
    assert (excinfo.value.usage.input_tokens, excinfo.value.usage.output_tokens) == (100, 20)


def test_provider_no_longer_prices_tokens():
    # 단가를 코드에 두지 않는다 — 공급자가 값을 바꾸면 로그의 금액이 조용히 틀린다.
    assert not [name for name in vars(provider_module) if "PRICE" in name.upper()]
