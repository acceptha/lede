"""Ollama provider 단위 테스트 — 네트워크 없이 응답 파싱과 summarize() 본체를 검증.

두 층으로 본다:
1. 순수 함수(_parse_response, _to_llm_error) — 변환 규칙 자체
2. summarize() 본체 — httpx.MockTransport로 가짜 서버 응답을 흘려, 어떤 응답이 와도
   LLMError 계열만 밖으로 나오는지 확인한다. 요약 파이프라인은 그 계열만 잡으므로,
   다른 예외(JSONDecodeError, AttributeError…)가 새면 글 한 건이 배치 전체를 멈춘다.

실제 Ollama 호출은 자동 테스트 대상이 아니다(수동 검증).
"""

import json
from collections.abc import Callable

import httpx
import pytest

from app.llm.provider import LLMError, LLMRateLimitError, LLMTransientError
from app.llm.providers.ollama import OllamaProvider, _parse_response, _to_llm_error


def test_parses_valid_response():
    data = {
        "message": {
            "role": "assistant",
            "content": '{"summary_lines": ["첫째", "둘째", "셋째"], "keywords": ["docker", "aws"]}',
        }
    }
    result = _parse_response(data)
    assert result.summary_lines == ["첫째", "둘째", "셋째"]
    assert result.keywords == ["docker", "aws"]


def test_empty_content_raises_llm_error():
    with pytest.raises(LLMError):
        _parse_response({"message": {"content": ""}})


def test_missing_message_raises_llm_error():
    with pytest.raises(LLMError):
        _parse_response({"error": "model not found"})


def test_malformed_json_raises_llm_error():
    with pytest.raises(LLMError):
        _parse_response({"message": {"content": "not json"}})


def test_empty_summary_lines_raise_llm_error():
    # 스키마가 빈 요약을 거부 → 저장(영구 캐시)되지 않고 dead-letter 경로로 간다
    with pytest.raises(LLMError):
        _parse_response({"message": {"content": '{"summary_lines": [], "keywords": ["docker"]}'}})


@pytest.mark.parametrize("keywords", ["[]", '["", " "]'])
def test_zero_keywords_raise_llm_error(keywords):
    # 키워드 0개 요약은 어떤 관심사에도 뽑히지 않는다 — 캐시되기 전에 영구 오류로 드러낸다
    content = f'{{"summary_lines": ["가"], "keywords": {keywords}}}'
    with pytest.raises(LLMError):
        _parse_response({"message": {"content": content}})


def test_slightly_off_output_is_repaired_not_rejected():
    # temperature 0이라 거부된 출력은 재시도해도 똑같이 나온다 → 뜻이 온전하면 고쳐서 받는다
    content = '{"summary_lines": ["첫째\\n둘째", "셋째", "넷째"], "keywords": ["Docker", "도커"]}'
    result = _parse_response({"message": {"content": content}})
    assert result.summary_lines == ["첫째", "둘째", "셋째"]
    assert result.keywords == ["docker"]


# --- 예외 분류: 서버가 꺼진 것(일시)과 요청이 거부된 것(영구)을 구분 -----------

_REQ = httpx.Request("POST", "http://localhost:11434/api/chat")


def _status_error(status: int) -> httpx.HTTPStatusError:
    return httpx.HTTPStatusError("x", request=_REQ, response=httpx.Response(status, request=_REQ))


@pytest.mark.parametrize(
    "exc",
    [httpx.ConnectError("refused"), httpx.ReadTimeout("slow"), _status_error(503)],
)
def test_unavailable_server_is_transient(exc):
    mapped = _to_llm_error(exc)
    assert isinstance(mapped, LLMTransientError)
    assert not isinstance(mapped, LLMRateLimitError)


def test_rejected_request_is_permanent():
    mapped = _to_llm_error(_status_error(404))  # 예: 모델 이름 오타
    assert isinstance(mapped, LLMError)
    assert not isinstance(mapped, LLMTransientError)


def test_rate_limit_is_job_level_retry_not_permanent():
    # 429도 4xx지만 영구 오류가 아니다 — LLMError로 두면 멀쩡한 글이 dead-letter에 쌓인다.
    # Anthropic provider와 같은 분류(DESIGN §5: 429는 잡 단위 full jitter 재시도).
    assert isinstance(_to_llm_error(_status_error(429)), LLMRateLimitError)


# --- summarize() 본체: 가짜 전송(MockTransport)으로 서버 응답을 흉내 ------------

Handler = Callable[[httpx.Request], httpx.Response]

_OK_BODY = {
    "message": {
        "role": "assistant",
        "content": '{"summary_lines": ["첫째", "둘째", "셋째"], "keywords": ["docker"]}',
    },
    "prompt_eval_count": 120,
    "eval_count": 40,
    "total_duration": 1_500_000_000,
}


def _provider(handler: Handler, **kwargs) -> OllamaProvider:
    return OllamaProvider(transport=httpx.MockTransport(handler), **kwargs)


async def _summarize(handler: Handler):
    provider = _provider(handler)
    try:
        return await provider.summarize(title="제목", body="본문")
    finally:
        await provider.aclose()


async def _raises_permanent(handler: Handler) -> None:
    """영구 오류(LLMError이되 일시 장애 계열이 아님)가 나는지 확인한다."""
    with pytest.raises(LLMError) as excinfo:
        await _summarize(handler)
    assert not isinstance(excinfo.value, LLMTransientError)


async def test_summarize_success_returns_summary():
    result = await _summarize(lambda request: httpx.Response(200, json=_OK_BODY))
    assert result.summary_lines == ["첫째", "둘째", "셋째"]
    assert result.keywords == ["docker"]


async def test_summarize_sends_title_body_and_schema():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=_OK_BODY)

    provider = _provider(handler, model="some-model")
    await provider.summarize(title="도커 입문", body="컨테이너란")
    await provider.aclose()

    assert seen[0].url.path == "/api/chat"
    payload = json.loads(seen[0].content)
    assert payload["model"] == "some-model"
    assert payload["stream"] is False
    assert set(payload["format"]["required"]) == {"summary_lines", "keywords"}
    user_message = payload["messages"][-1]["content"]
    assert "도커 입문" in user_message and "컨테이너란" in user_message


async def test_summarize_200_non_json_body_is_permanent_error():
    # 잘린 응답·프록시의 HTML 오류 페이지 등. JSONDecodeError가 그대로 새면 안 된다.
    await _raises_permanent(lambda request: httpx.Response(200, text="<html>gateway</html>"))


@pytest.mark.parametrize(
    "body",
    [
        [],  # dict가 아닌 JSON — .get()을 부르면 AttributeError
        "just a string",
        None,
        {"message": "문자열 메시지"},  # message가 dict가 아님
        {"message": {"content": "not json"}},  # content가 스키마에 안 맞음
        {"error": "model not found"},
    ],
)
async def test_summarize_200_wrong_shape_is_permanent_error(body):
    await _raises_permanent(lambda request: httpx.Response(200, json=body))


async def test_summarize_500_is_transient():
    with pytest.raises(LLMTransientError) as excinfo:
        await _summarize(lambda request: httpx.Response(500, text="boom"))
    assert not isinstance(excinfo.value, LLMRateLimitError)


@pytest.mark.parametrize("exc_type", [httpx.ConnectError, httpx.ReadTimeout])
async def test_summarize_connection_failure_is_transient(exc_type):
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc_type("down", request=request)

    with pytest.raises(LLMTransientError) as excinfo:
        await _summarize(handler)
    assert not isinstance(excinfo.value, LLMRateLimitError)


async def test_summarize_404_is_permanent_error():
    await _raises_permanent(lambda request: httpx.Response(404, json={"error": "no model"}))


async def test_summarize_429_raises_rate_limit():
    with pytest.raises(LLMRateLimitError):
        await _summarize(lambda request: httpx.Response(429, text="slow down"))


async def test_summarize_tolerates_odd_usage_fields():
    # 사용량 필드는 로깅용일 뿐이다 — 모양이 이상해도 멀쩡한 요약을 버리지 않는다
    body = {**_OK_BODY, "total_duration": "1.5s", "eval_count": None}
    result = await _summarize(lambda request: httpx.Response(200, json=body))
    assert result.keywords == ["docker"]


# --- 요청 옵션: 실제로 서버에 보내는 payload로 확인 -----------------------------


async def _sent_options(**kwargs) -> dict:
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=_OK_BODY)

    provider = _provider(handler, **kwargs)
    await provider.summarize(title="t", body="b")
    await provider.aclose()
    return seen[0]["options"]


async def test_options_set_context_window_and_optional_gpu_layers():
    # num_gpu를 지정하지 않으면 아예 보내지 않는다 — Ollama가 알아서 정한다
    assert await _sent_options(num_ctx=4096) == {"temperature": 0, "num_ctx": 4096}

    # 0도 "지정됨"이다(CPU 전용) — falsy라고 빠뜨리면 안 된다
    assert (await _sent_options(num_gpu=0))["num_gpu"] == 0


# --- 타임아웃: 연결은 짧게, 읽기는 길게 ------------------------------------------


async def _sent_timeout(**kwargs) -> dict:
    """provider가 만든 클라이언트의 타임아웃 — 실제 요청에 실려 나간 값으로 확인한다."""
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.extensions["timeout"])
        return httpx.Response(200, json=_OK_BODY)

    provider = _provider(handler, **kwargs)
    await provider.summarize(title="t", body="b")
    await provider.aclose()
    return seen[0]


async def test_connect_timeout_is_short_and_read_timeout_stays_long():
    # 패킷이 버려지는 호스트에서 시도마다 120초를 기다리면 3회 연속 실패까지 360초다.
    # 연결만 5초로 끊고, 모델 로딩·생성을 기다리는 읽기는 120초 그대로 둔다.
    timeout = await _sent_timeout()
    assert timeout["connect"] == 5.0
    assert timeout["read"] == 120.0


async def test_timeout_argument_sets_read_not_connect():
    timeout = await _sent_timeout(timeout=30.0)
    assert timeout["connect"] == 5.0
    assert timeout["read"] == 30.0
