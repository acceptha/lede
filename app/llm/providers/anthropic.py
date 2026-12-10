"""Anthropic(Claude) provider — 실제 SDK는 이 파일에서만 import (DESIGN §3-5).

- async SDK(AsyncAnthropic)로 통일 (DESIGN §2)
- 강제 tool use로 구조화 출력(summary_lines/keywords) → block.input(dict) 검증
- thinking 미사용(요약은 단순 작업 → 비용↓; Haiku는 effort/adaptive 미지원)
- max_retries=0 → 429를 LLMRateLimitError로 띄워 워커가 full jitter로 재시도 (DESIGN §5)
- 타임아웃 명시(읽기 60초) → 응답 없는 호출이 잡 타임아웃보다 먼저 일시 장애로 끝난다
- usage(토큰)·추정 비용을 구조화 로깅 → README의 "측정된 숫자" 근거
"""

import logging
from typing import Any

import anthropic
from anthropic import AsyncAnthropic
from anthropic.types import MessageParam, TextBlockParam, ToolChoiceToolParam, ToolParam

from app.llm.provider import LLMError, LLMRateLimitError, LLMTransientError
from app.llm.schema import LLMSummary

logger = logging.getLogger("lede.llm.anthropic")

# Haiku 4.5 단가 (USD per 1M tokens). 캐시 read는 ~0.1x.
_PRICE_INPUT = 1.0
_PRICE_OUTPUT = 5.0
_PRICE_CACHE_READ = 0.1

# 호출 타임아웃. SDK 기본값은 연결 5초 / 읽기 600초인데, 실측 호출은 건당 약 5초다
# (docs/ANTHROPIC-실측.md). 기본값을 그대로 두면 "일시 장애 3회 연속 → 그 실행의 요약을
# 접는다"(DESIGN §5)가 동작하지 못한다 — 3 x 600초 = 1800초로 Arq job_timeout(1800초,
# app/worker.py)과 같아서 잡 타임아웃이 먼저 터지고, Arq는 타임아웃된 잡을 재시도하지 않는다.
# 읽기 60초는 실측의 약 12배 여유이고, 3회 연속 실패해도 180초에 끝난다.
# 연결 5초는 SDK 기본값을 그대로 적어 둔 것(숫자 하나만 주면 연결까지 60초가 된다).
# anthropic.Timeout을 쓴다 — 이 SDK 버전은 자체 HTTP 계층(httpx2)의 타입을 받으므로
# httpx.Timeout을 넘기면 타입이 맞지 않는다.
_TIMEOUT = anthropic.Timeout(60.0, connect=5.0)

_TOOL_NAME = "emit_summary"
_TOOL: ToolParam = {
    "name": _TOOL_NAME,
    "description": "본문의 3줄 요약과 핵심 키워드를 구조화해 반환한다.",
    "input_schema": {
        "type": "object",
        "properties": {
            "summary_lines": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "한국어 3줄 요약 (각 줄 한 문장, 줄 안에 줄바꿈 없이). 3줄을 넘기지 않는다"
                ),
            },
            "keywords": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "핵심 키워드 3~5개. 영문 소문자 canonical 형태 "
                    "(예: 도커→docker, AWS Lambda→aws lambda)"
                ),
            },
        },
        "required": ["summary_lines", "keywords"],
        "additionalProperties": False,
    },
}

_SYSTEM = (
    "너는 한국어 뉴스레터 큐레이터다. 주어진 본문을 한국어 3줄로 요약하고 핵심 키워드를 뽑아라. "
    "요약은 한 줄에 한 문장씩 쓴다. "
    "키워드는 3~5개, 영문 소문자 canonical 형태로 통일한다. 읽기 시간은 계산하지 않는다. "
    "반드시 emit_summary 도구로만 답하라."
)


def _to_llm_error(exc: Exception) -> LLMError:
    """SDK 예외 → 파이프라인 예외 (분류 기준은 app/llm/provider.py).

    429 → LLMRateLimitError, 연결 실패·타임아웃·5xx → LLMTransientError,
    그 외(400 등 요청 자체의 문제) → LLMError.
    """
    if isinstance(exc, anthropic.RateLimitError):
        return LLMRateLimitError(str(exc))
    # APITimeoutError는 APIConnectionError의 하위 클래스라 함께 잡힌다
    if isinstance(exc, anthropic.APIConnectionError):
        return LLMTransientError(f"{type(exc).__name__}: {exc}")
    if isinstance(exc, anthropic.APIStatusError) and exc.status_code >= 500:
        return LLMTransientError(f"{type(exc).__name__}: {exc}")
    return LLMError(f"{type(exc).__name__}: {exc}")


class AnthropicProvider:
    def __init__(
        self, model: str = "claude-haiku-4-5", *, client: AsyncAnthropic | None = None
    ) -> None:
        self._model = model
        # 재시도는 워커가 full jitter로 담당 → SDK 자동 재시도는 끔.
        # client는 테스트용 주입구다 — 가짜 객체를 넣어 네트워크·키 없이 summarize() 본체를
        # 검증한다. 직접 넣는 경우 max_retries=0은 넣는 쪽 책임이다(운영 경로는 None).
        self._client = (
            client if client is not None else AsyncAnthropic(max_retries=0, timeout=_TIMEOUT)
        )

    async def summarize(self, *, title: str, body: str) -> LLMSummary:
        # SDK의 TypedDict로 타입을 밝혀 둔다 — 키 이름을 틀리면 mypy가 잡는다
        system: list[TextBlockParam] = [
            {
                "type": "text",
                "text": _SYSTEM,
                # 반복 시스템 프롬프트 캐싱(기법). 단 Haiku 최소 캐시 prefix(4096토큰)
                # 미만이면 실제 캐시는 안 됨 → 주 비용 레버는 content_hash 캐싱.
                "cache_control": {"type": "ephemeral"},
            }
        ]
        messages: list[MessageParam] = [
            {"role": "user", "content": f"제목: {title}\n\n본문:\n{body}"}
        ]
        tool_choice: ToolChoiceToolParam = {"type": "tool", "name": _TOOL_NAME}
        try:
            resp = await self._client.messages.create(
                model=self._model,
                max_tokens=1024,
                system=system,
                messages=messages,
                tools=[_TOOL],
                tool_choice=tool_choice,
            )
        except anthropic.APIError as exc:
            raise _to_llm_error(exc) from exc

        self._log_usage(resp.usage)

        block = next((b for b in resp.content if b.type == "tool_use"), None)
        if block is None:
            raise LLMError(f"no tool_use block (stop_reason={resp.stop_reason})")
        try:
            return LLMSummary.model_validate(block.input)
        except Exception as exc:
            raise LLMError(f"invalid structured output: {exc}") from exc

    async def aclose(self) -> None:
        """워커 종료 시 SDK의 HTTP 커넥션을 닫는다."""
        await self._client.close()

    def _log_usage(self, usage: Any) -> None:
        cache_read = getattr(usage, "cache_read_input_tokens", 0) or 0
        cost = (
            usage.input_tokens * _PRICE_INPUT
            + cache_read * _PRICE_CACHE_READ
            + usage.output_tokens * _PRICE_OUTPUT
        ) / 1_000_000
        logger.info(
            "llm_usage",
            extra={
                "event": "llm_usage",
                "provider": "anthropic",
                "model": self._model,
                "input_tokens": usage.input_tokens,
                "cache_read": cache_read,
                "output_tokens": usage.output_tokens,
                "cost_usd": round(cost, 6),
            },
        )
