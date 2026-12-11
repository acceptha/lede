"""Ollama(로컬) provider — 외부 SDK 없이 httpx로 로컬 REST API 호출 (DESIGN §3-5).

- async httpx로 localhost:11434/api/chat 호출 (sync 블로킹 없음)
- Ollama의 JSON 스키마 `format`으로 구조화 출력(summary_lines/keywords) 강제
- 로컬 실행이라 비용 $0. 공급자 쪽 rate limit은 없지만 앞단 프록시 등이 429를 줄 수 있어 분류는 한다
- 예외는 "누구 탓인가"로 나눈다 (DESIGN §5 "LLM 오류 분류", 분류표는 app/llm/provider.py):
  연결 실패·타임아웃·408·409·5xx → LLMTransientError(서버가 꺼져 있을 뿐 글 탓이 아님),
  429 → LLMRateLimitError(잡 단위 full jitter 재시도, retry-after가 있으면 싣는다),
  404(모델을 내려받지 않음·이름 오타)·401·403 등 → LLMConfigError(설정 문제 — 실행을 즉시 접음),
  400·413·422와 잘못된 출력(JSON이 아닌 본문·엉뚱한 모양 포함) → LLMError(이 글의 문제)
- 어떤 응답이 와도 LLMError 계열만 밖으로 나간다 — 파이프라인은 그 계열만 잡으므로,
  다른 예외가 새면 글 한 건이 배치 전체를 멈춘다(실패 격리 위반)
- usage(토큰·지연)를 LLMUsage로 돌려준다 — 필드 이름은 Anthropic과 같다(app/llm/provider.py).
  로그와 실행 합계는 파이프라인이 낸다. 프롬프트 캐시가 없어 cache_* 는 None이다
"""

import time
from typing import Any

import httpx
from pydantic import ValidationError

from app.llm.provider import (
    LLMError,
    LLMResult,
    LLMTransientError,
    LLMUsage,
    classify_status,
    token_count,
)
from app.llm.schema import LLMSummary

PROVIDER_NAME = "ollama"

# LLMSummary 구조화 출력 스키마 (Ollama structured outputs)
_FORMAT: dict[str, Any] = {
    "type": "object",
    "properties": {
        "summary_lines": {"type": "array", "items": {"type": "string"}},
        "keywords": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["summary_lines", "keywords"],
}

# 연결 타임아웃. 읽기(timeout 인자, 기본 120초)와 따로 둔다. 연결 거부는 즉시 실패하지만,
# 패킷이 버려지는 경우(방화벽에 막힌 host.docker.internal)는 타임아웃까지 기다린다.
# 숫자 하나로 전 단계를 덮으면 시도마다 120초 — 일시 장애 3회 연속으로 요약을 접기까지
# (DESIGN §5) 3 x 120초 = 360초가 걸린다. 연결만 5초로 줄이면 15초에 끝난다.
# 느린 것은 모델 로딩·생성(읽기)이지 로컬 서버와의 TCP 연결이 아니다.
_CONNECT_TIMEOUT = 5.0

_SYSTEM = (
    "너는 한국어 뉴스레터 큐레이터다. 주어진 본문을 한국어 3줄로 요약하고 핵심 키워드를 뽑아라. "
    "summary_lines에는 3개의 문장을 한 항목에 한 문장씩, "
    "keywords에는 영문 소문자 canonical 형태의 키워드 3~5개를 담는다. "
    "읽기 시간은 계산하지 않는다."
)


def _parse_response(data: Any) -> LLMSummary:
    """Ollama /api/chat 응답 → LLMSummary. content는 스키마에 맞는 JSON 문자열.

    data는 resp.json()의 결과라 무엇이든 올 수 있다(list, 문자열, null…). dict라고 믿고
    .get()을 부르면 AttributeError가 나는데, 그건 LLMError가 아니라서 파이프라인이 잡지
    못한다. 그래서 모양부터 확인하고, 어긋나면 영구 오류(LLMError)로 바꾼다.
    """
    if not isinstance(data, dict):
        raise LLMError(f"ollama returned non-object JSON ({type(data).__name__})")
    message = data.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not content:
        raise LLMError(f"ollama returned no content (keys={list(data)})")
    # content가 문자열이 아닌 경우(숫자·객체)는 model_validate_json이 TypeError를 낸다 —
    # 그것도 "엉뚱한 모양"이라 미리 걸러 영구 오류로 바꾼다.
    if not isinstance(content, str):
        raise LLMError(f"ollama returned non-string content ({type(content).__name__})")
    # ValidationError만 잡는다(JSON이 깨진 경우도 pydantic은 ValidationError로 알린다).
    # except Exception이면 검증 함수의 버그까지 dead-letter에 쌓여 글이 park되고 버그는 묻힌다.
    try:
        return LLMSummary.model_validate_json(content)
    except ValidationError as exc:
        raise LLMError(f"invalid structured output: {exc}") from exc


def _to_llm_error(exc: httpx.HTTPError) -> LLMError:
    """httpx 예외 → 파이프라인 예외 (분류 기준은 app/llm/provider.py, Anthropic과 동일).

    상태가 있는 오류는 공통 분류표(classify_status)를 따르고, 나머지(연결 실패·타임아웃)는
    LLMTransientError다.

    - 404는 Ollama에서 거의 항상 "그 모델이 없다"(ollama pull을 안 했거나 OLLAMA_MODEL 오타)
      이다. 글 탓으로 세면 사흘 뒤 밀린 글이 전부 park된다 → LLMConfigError.
    - 429는 4xx지만 "지금은 바쁘다"는 뜻이다. 로컬 Ollama는 보통 주지 않지만 앞단에
      프록시·게이트웨이를 두거나 원격 Ollama를 쓰면 올 수 있다.
    메시지에 서버가 준 본문 앞부분을 싣는다 — Ollama는 원인을 본문에 적는다
    (`{"error": "model 'x' not found"}`). 상태 코드만으로는 무엇을 고쳐야 할지 모른다.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        response = exc.response
        return classify_status(
            response.status_code,
            f"ollama HTTP {response.status_code}: {_body_excerpt(response)}",
            headers=response.headers,
        )
    return LLMTransientError(f"ollama unavailable: {exc!r}")


def _body_excerpt(response: httpx.Response, limit: int = 200) -> str:
    """오류 응답 본문의 앞부분. 본문을 읽을 수 없으면 빈 문자열 — 로그 때문에 죽지 않는다."""
    try:
        return response.text[:limit]
    except Exception:  # 스트림이 닫혔거나 디코딩 실패 — 원인 문구가 없을 뿐이다
        return ""


class OllamaProvider:
    def __init__(
        self,
        *,
        base_url: str = "http://localhost:11434",
        model: str = "exaone3.5:2.4b",
        num_ctx: int = 8192,
        num_gpu: int | None = None,
        timeout: float = 120.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._model = model
        self._options: dict[str, Any] = {"temperature": 0, "num_ctx": num_ctx}
        if num_gpu is not None:
            self._options["num_gpu"] = num_gpu
        # 클라이언트는 한 번 만들어 재사용한다(커넥션 재사용). 첫 호출은 모델을 메모리에
        # 로딩하느라 느릴 수 있어 읽기 타임아웃은 넉넉히 두고, 연결만 짧게 끊는다.
        # transport는 테스트용 주입구다(httpx.MockTransport). None이면 httpx 기본 전송을
        # 쓰므로 운영 동작은 그대로다. 덕분에 네트워크 없이 summarize() 본체를 검증한다.
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            timeout=httpx.Timeout(timeout, connect=_CONNECT_TIMEOUT),
            transport=transport,
        )

    async def summarize(self, *, title: str, body: str) -> LLMResult:
        payload = {
            "model": self._model,
            "stream": False,
            "format": _FORMAT,
            "keep_alive": "30m",  # 모델을 메모리에 유지 → 배치/반복 호출 시 콜드 로딩 회피
            # num_ctx를 명시하지 않으면 서버 기본 컨텍스트 창이 적용돼 긴 본문이
            # 오류 없이 잘린다. 입력 상한(summarize_max_chars)과 함께 맞춘다.
            "options": self._options,
            "messages": [
                {"role": "system", "content": _SYSTEM},
                {"role": "user", "content": f"제목: {title}\n\n본문:\n{body}"},
            ],
        }
        started = time.perf_counter()
        try:
            resp = await self._client.post("/api/chat", json=payload)
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            error = _to_llm_error(exc)
            # 응답 본문이 없으니 토큰은 모른다. 걸린 시간만 싣는다(타임아웃 120초가 어디에
            # 쓰였는지가 실행 합계에 남는다).
            error.usage = self._usage(started)
            raise error from exc

        # 200인데 본문이 JSON이 아닌 경우(잘린 응답, 프록시의 HTML 오류 페이지 등).
        # JSONDecodeError·UnicodeDecodeError는 둘 다 ValueError의 하위 클래스이고
        # httpx.HTTPError가 아니라서 위 except에 걸리지 않는다. "잘못된 구조화 출력"이므로
        # 영구 오류다 — 바로 park되지는 않고 DEADLETTER_MAX_ATTEMPTS회까지 다시 시도된다.
        try:
            data = resp.json()
        except ValueError as exc:
            error = LLMError(f"ollama returned non-JSON body: {exc}")
            error.usage = self._usage(started)
            raise error from exc

        # 모델은 이미 돌았다 — 출력이 스키마에 안 맞아 버려지는 호출도 같은 토큰·시간을 썼다.
        usage = self._usage(started, data)
        try:
            summary = _parse_response(data)
        except LLMError as exc:
            exc.usage = usage
            raise
        return LLMResult(summary=summary, usage=usage)

    async def aclose(self) -> None:
        """워커 종료 시 HTTP 커넥션을 닫는다."""
        await self._client.aclose()

    def _usage(self, started: float, data: Any = None) -> LLMUsage:
        """/api/chat 응답 → 공통 이름(LLMUsage). data는 무엇이든 올 수 있다(dict가 아니면
        토큰은 None). prompt_eval_count → input_tokens, eval_count → output_tokens.

        지연은 서버의 total_duration이 아니라 여기서 잰 벽시계 시간이다 — Anthropic과 같은
        정의여야 두 공급자의 숫자를 나란히 놓을 수 있다.
        """
        counts = data if isinstance(data, dict) else {}
        return LLMUsage(
            provider=PROVIDER_NAME,
            model=self._model,
            latency_ms=int((time.perf_counter() - started) * 1000),
            input_tokens=token_count(counts.get("prompt_eval_count")),
            output_tokens=token_count(counts.get("eval_count")),
        )
