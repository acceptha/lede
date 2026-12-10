"""Ollama provider 응답 파싱 단위 테스트 — 네트워크 없이 순수 함수만 검증.

실제 호출은 로컬 Ollama가 필요해 자동 테스트 대상이 아니다(수동 검증). 여기서는
/api/chat 응답(dict) → LLMSummary 변환, 빈 응답 처리, httpx 예외 분류를 본다.
"""

import httpx
import pytest

from app.llm.provider import LLMError, LLMTransientError
from app.llm.providers.ollama import _parse_response, _to_llm_error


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
        _parse_response({"message": {"content": '{"summary_lines": [], "keywords": []}'}})


# --- 예외 분류: 서버가 꺼진 것(일시)과 요청이 거부된 것(영구)을 구분 -----------

_REQ = httpx.Request("POST", "http://localhost:11434/api/chat")


def _status_error(status: int) -> httpx.HTTPStatusError:
    return httpx.HTTPStatusError("x", request=_REQ, response=httpx.Response(status, request=_REQ))


@pytest.mark.parametrize(
    "exc",
    [httpx.ConnectError("refused"), httpx.ReadTimeout("slow"), _status_error(503)],
)
def test_unavailable_server_is_transient(exc):
    assert isinstance(_to_llm_error(exc), LLMTransientError)


def test_rejected_request_is_permanent():
    mapped = _to_llm_error(_status_error(404))  # 예: 모델 이름 오타
    assert isinstance(mapped, LLMError)
    assert not isinstance(mapped, LLMTransientError)


# --- 요청 옵션 ---------------------------------------------------------------


def test_options_set_context_window_and_optional_gpu_layers():
    from app.llm.providers.ollama import OllamaProvider

    default = OllamaProvider(num_ctx=4096)
    assert default._options == {"temperature": 0, "num_ctx": 4096}  # num_gpu는 Ollama에 맡김

    cpu_only = OllamaProvider(num_gpu=0)
    assert cpu_only._options["num_gpu"] == 0  # 0도 "지정됨"이다 — 빠뜨리면 안 된다
