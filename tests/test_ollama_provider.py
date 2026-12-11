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

from app.config import Settings
from app.llm.factory import get_provider
from app.llm.provider import LLMConfigError, LLMError, LLMRateLimitError, LLMTransientError
from app.llm.providers.ollama import OllamaProvider, _parse_response, _to_llm_error
from app.llm.schema import LLMSummary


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


# 분류표: 상태 코드 → 예외 유형 (DESIGN §5 "LLM 오류 분류", Anthropic provider와 같은 표).
# 유형은 "정확히 그 클래스"로 본다 — 하위 클래스 관계 때문에 isinstance로는 서로 바뀌어도
# 통과한다.
STATUS_TABLE = [
    (400, LLMError),  # 글 때문에 거부 → dead-letter
    (413, LLMError),
    (422, LLMError),
    (404, LLMConfigError),  # 모델을 내려받지 않았거나 이름 오타 — 글 탓이 아니다
    (401, LLMConfigError),  # 앞단 프록시의 인증
    (403, LLMConfigError),
    (405, LLMConfigError),
    (408, LLMTransientError),
    (409, LLMTransientError),
    (500, LLMTransientError),
    (502, LLMTransientError),
    (503, LLMTransientError),
    (429, LLMRateLimitError),
]


@pytest.mark.parametrize(("status", "expected"), STATUS_TABLE)
def test_status_code_classification(status, expected):
    assert type(_to_llm_error(_status_error(status))) is expected


def test_rejected_request_is_permanent():
    mapped = _to_llm_error(_status_error(400))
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
    assert result.summary.summary_lines == ["첫째", "둘째", "셋째"]
    assert result.summary.keywords == ["docker"]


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


async def test_summarize_404_is_config_error_and_names_the_cause():
    # 모델을 내려받지 않은 Ollama의 실제 응답 모양. 예전에는 영구 오류라 사흘 뒤 밀린 글이
    # 전부 park됐다. 오류 문구에 서버가 준 원인이 실려야 무엇을 고칠지 알 수 있다.
    body = {"error": "model 'exaone3.5:2.4b' not found, try pulling it first"}
    with pytest.raises(LLMConfigError) as excinfo:
        await _summarize(lambda request: httpx.Response(404, json=body))
    assert "404" in str(excinfo.value)
    assert "try pulling it first" in str(excinfo.value)


async def test_summarize_400_is_permanent_error():
    await _raises_permanent(lambda request: httpx.Response(400, json={"error": "bad"}))


async def test_summarize_429_raises_rate_limit():
    with pytest.raises(LLMRateLimitError) as excinfo:
        await _summarize(lambda request: httpx.Response(429, text="slow down"))
    assert excinfo.value.retry_after is None  # 헤더가 없으면 "모름"


async def test_summarize_429_carries_retry_after():
    # 앞단 게이트웨이가 준 retry-after를 예외에 실어 올린다 → 잡이 재시도 하한으로 쓴다
    with pytest.raises(LLMRateLimitError) as excinfo:
        await _summarize(lambda request: httpx.Response(429, headers={"Retry-After": "42"}))
    assert excinfo.value.retry_after == 42.0


async def test_summarize_non_string_content_is_permanent_error():
    # content가 문자열이 아니면 model_validate_json이 TypeError를 낸다 — 좁힌 except
    # (ValidationError)에 걸리지 않으므로 그 전에 모양 오류로 바꿔야 한다
    await _raises_permanent(
        lambda request: httpx.Response(200, json={"message": {"content": {"a": 1}}})
    )


async def test_summarize_does_not_turn_a_validator_bug_into_a_dead_letter(monkeypatch):
    # 검증 중 ValidationError가 아닌 예외는 우리 코드의 버그다 → LLMError로 감싸지 않는다
    def buggy(value):
        raise RuntimeError("validator bug")

    monkeypatch.setattr(LLMSummary, "model_validate_json", buggy)
    with pytest.raises(RuntimeError, match="validator bug"):
        await _summarize(lambda request: httpx.Response(200, json=_OK_BODY))


# --- 필요한 설정이 없으면 기동 시점(factory)에 멈춘다 ---------------------------


@pytest.mark.parametrize(
    ("overrides", "names"),
    [
        ({"ollama_base_url": ""}, "OLLAMA_BASE_URL"),
        ({"ollama_base_url": "localhost:11434"}, "OLLAMA_BASE_URL"),  # 스킴 빠짐
        ({"ollama_model": ""}, "OLLAMA_MODEL"),
        ({"ollama_model": "  "}, "OLLAMA_MODEL"),
    ],
)
def test_factory_rejects_missing_ollama_settings(overrides, names):
    # 워커 startup이 부르는 경로. 빈 값이 통과하면 첫 호출에서 httpx의 URL 오류나 서버의
    # 400(글 탓으로 분류 → park)으로 드러난다.
    with pytest.raises(LLMConfigError, match=names):
        get_provider(Settings(_env_file=None, llm_provider="ollama", **overrides))


async def test_factory_builds_ollama_provider_with_valid_settings():
    provider = get_provider(Settings(_env_file=None, llm_provider="ollama"))
    assert isinstance(provider, OllamaProvider)
    await provider.aclose()  # 요청은 보내지 않는다


async def test_summarize_tolerates_odd_usage_fields():
    # 사용량 필드는 관측용일 뿐이다 — 모양이 이상해도 멀쩡한 요약을 버리지 않는다.
    # 읽을 수 없는 값은 0이 아니라 None이다("0토큰을 썼다"는 거짓 숫자를 합계에 넣지 않는다).
    body = {**_OK_BODY, "prompt_eval_count": "many", "eval_count": None}
    result = await _summarize(lambda request: httpx.Response(200, json=body))
    assert result.summary.keywords == ["docker"]
    assert (result.usage.input_tokens, result.usage.output_tokens) == (None, None)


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


# --- 사용량 (LLMUsage) ---------------------------------------------------------
# 두 공급자의 이름이 같은지는 tests/test_summarize.py가 본다. 여기는 Ollama만의 사정.


async def test_usage_maps_ollama_counters_and_measures_wall_clock_latency():
    usage = (await _summarize(lambda request: httpx.Response(200, json=_OK_BODY))).usage
    assert (usage.provider, usage.input_tokens, usage.output_tokens) == ("ollama", 120, 40)
    # 지연은 서버의 total_duration(1.5초)이 아니라 여기서 잰 시간이다 — MockTransport는
    # 즉시 답하므로 1.5초일 수 없다. Anthropic과 같은 정의여야 숫자를 나란히 놓을 수 있다.
    assert 0 <= usage.latency_ms < 1500


@pytest.mark.parametrize("status", [404, 429, 500])
async def test_failed_request_carries_latency_but_no_tokens(status):
    with pytest.raises(LLMError) as excinfo:
        await _summarize(lambda request: httpx.Response(status, json={"error": "x"}))
    usage = excinfo.value.usage
    assert usage is not None and usage.provider == "ollama"
    assert (usage.input_tokens, usage.output_tokens) == (None, None)


async def test_rejected_output_reports_the_tokens_the_model_spent():
    body = {**_OK_BODY, "message": {"content": '{"summary_lines": [], "keywords": ["k"]}'}}
    with pytest.raises(LLMError) as excinfo:
        await _summarize(lambda request: httpx.Response(200, json=body))
    assert excinfo.value.usage is not None
    assert (excinfo.value.usage.input_tokens, excinfo.value.usage.output_tokens) == (120, 40)
