"""Ollama(로컬) provider — 외부 SDK 없이 httpx로 로컬 REST API 호출 (DESIGN §3-5).

- async httpx로 localhost:11434/api/chat 호출 (sync 블로킹 없음)
- Ollama의 JSON 스키마 `format`으로 구조화 출력(summary_lines/keywords) 강제
- 로컬 실행이라 비용 $0, rate limit 없음
- 연결 실패·타임아웃·5xx는 LLMTransientError(서버가 꺼져 있을 뿐 글 탓이 아님),
  4xx와 잘못된 출력은 LLMError(이 글·이 요청의 문제)
- usage(토큰)·소요 시간을 구조화 로깅 (cost=0)
"""

import logging
from typing import Any

import httpx

from app.llm.provider import LLMError, LLMTransientError
from app.llm.schema import LLMSummary

logger = logging.getLogger("lede.llm.ollama")

# LLMSummary 구조화 출력 스키마 (Ollama structured outputs)
_FORMAT: dict[str, Any] = {
    "type": "object",
    "properties": {
        "summary_lines": {"type": "array", "items": {"type": "string"}},
        "keywords": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["summary_lines", "keywords"],
}

_SYSTEM = (
    "너는 한국어 뉴스레터 큐레이터다. 주어진 본문을 한국어 3줄로 요약하고 핵심 키워드를 뽑아라. "
    "summary_lines에는 3개의 문장을, keywords에는 영문 소문자 canonical 형태의 키워드를 담는다. "
    "읽기 시간은 계산하지 않는다."
)


def _parse_response(data: dict[str, Any]) -> LLMSummary:
    """Ollama /api/chat 응답(dict) → LLMSummary. content는 스키마에 맞는 JSON 문자열."""
    content = (data.get("message") or {}).get("content")
    if not content:
        raise LLMError(f"ollama returned no content (keys={list(data)})")
    try:
        return LLMSummary.model_validate_json(content)
    except Exception as exc:
        raise LLMError(f"invalid structured output: {exc}") from exc


def _to_llm_error(exc: httpx.HTTPError) -> LLMError:
    """httpx 예외 → 파이프라인 예외. 4xx만 영구 오류, 나머지는 일시 장애."""
    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code < 500:
        return LLMError(f"ollama request rejected: {exc!r}")
    return LLMTransientError(f"ollama unavailable: {exc!r}")


class OllamaProvider:
    def __init__(
        self,
        *,
        base_url: str = "http://localhost:11434",
        model: str = "exaone3.5:2.4b",
        num_ctx: int = 8192,
        num_gpu: int | None = None,
        timeout: float = 120.0,
    ) -> None:
        self._model = model
        self._options: dict[str, Any] = {"temperature": 0, "num_ctx": num_ctx}
        if num_gpu is not None:
            self._options["num_gpu"] = num_gpu
        # 클라이언트는 한 번 만들어 재사용한다(커넥션 재사용). 첫 호출은 모델을 메모리에
        # 로딩하느라 느릴 수 있어 타임아웃을 넉넉히 둔다.
        self._client = httpx.AsyncClient(base_url=base_url.rstrip("/"), timeout=timeout)

    async def summarize(self, *, title: str, body: str) -> LLMSummary:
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
        try:
            resp = await self._client.post("/api/chat", json=payload)
            resp.raise_for_status()
            data = resp.json()
        except httpx.HTTPError as exc:
            raise _to_llm_error(exc) from exc

        self._log_usage(data)
        return _parse_response(data)

    async def aclose(self) -> None:
        """워커 종료 시 HTTP 커넥션을 닫는다."""
        await self._client.aclose()

    def _log_usage(self, data: dict[str, Any]) -> None:
        logger.info(
            "llm_usage",
            extra={
                "event": "llm_usage",
                "provider": "ollama",
                "model": self._model,
                "prompt_tokens": data.get("prompt_eval_count"),
                "eval_tokens": data.get("eval_count"),
                "total_ms": (data.get("total_duration") or 0) // 1_000_000,
                "cost_usd": 0,  # 로컬 실행
            },
        )
