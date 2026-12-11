"""Anthropic(Claude) provider — 실제 SDK는 이 파일에서만 import (DESIGN §3-5).

- async SDK(AsyncAnthropic)로 통일 (DESIGN §2)
- 강제 tool use로 구조화 출력(summary_lines/keywords) → block.input(dict) 검증
- thinking 미사용(요약은 단순 작업 → 비용↓; Haiku는 effort/adaptive 미지원)
- max_retries=0 → 429를 LLMRateLimitError로 띄워 워커가 full jitter로 재시도 (DESIGN §5)
- 오류는 "누구 탓인가"로 나눈다(app/llm/provider.py): 글 탓(400·413·422·잘못된 출력)만
  dead-letter로 가고, 인증·설정 문제(401·403·404)는 LLMConfigError로 실행을 즉시 접는다
- 자격 증명이 없으면 생성 시점(워커 기동)에 읽을 수 있는 오류로 멈춘다
- 타임아웃 명시(읽기 60초) → 응답 없는 호출이 잡 타임아웃보다 먼저 일시 장애로 끝난다
- usage(토큰·캐시 읽기/쓰기·지연)를 LLMUsage로 돌려준다 → 파이프라인이 content id를 붙여
  로그로 남기고 실행 합계를 낸다(README의 "측정된 숫자" 근거). 금액은 계산하지 않는다 —
  단가는 설정에 없고 바뀌는 값이다(app/llm/provider.py LLMUsage)
"""

import time
from typing import Any

import anthropic
from anthropic import AsyncAnthropic
from anthropic.types import MessageParam, TextBlockParam, ToolChoiceToolParam, ToolParam
from pydantic import ValidationError

from app.llm.provider import (
    LLMConfigError,
    LLMError,
    LLMResult,
    LLMTransientError,
    LLMUsage,
    classify_status,
    token_count,
)
from app.llm.schema import LLMSummary

PROVIDER_NAME = "anthropic"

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
    """SDK 예외 → 파이프라인 예외 (분류표는 app/llm/provider.py classify_status).

    연결 실패·타임아웃 → LLMTransientError. HTTP 상태가 있는 오류는 공통 분류표를 따른다:
    429 → LLMRateLimitError(retry-after 포함), 408·409·5xx → LLMTransientError,
    400·413·422 → LLMError(dead-letter), 401·403·404 등 → LLMConfigError.
    상태가 없는 그 밖의 SDK 오류(응답 해석 실패 등)는 이 응답의 문제라 LLMError로 둔다.
    """
    message = f"{type(exc).__name__}: {exc}"
    # APITimeoutError는 APIConnectionError의 하위 클래스라 함께 잡힌다
    if isinstance(exc, anthropic.APIConnectionError):
        return LLMTransientError(message)
    if isinstance(exc, anthropic.APIStatusError):
        headers = exc.response.headers
        # 서버가 "다시 보내도 된다"고 명시한 경우(SDK `_should_retry`가 가장 먼저 보는 비표준
        # 헤더). 상태 코드가 무엇이든 글 탓이 아니라는 뜻이므로 일시 장애로 둔다. 429는
        # 분류표가 retry-after까지 챙기므로 그쪽에 맡긴다.
        if exc.status_code != 429 and headers.get("x-should-retry") == "true":
            return LLMTransientError(message)
        return classify_status(exc.status_code, message, headers=headers)
    return LLMError(message)


def _require_credentials(client: AsyncAnthropic) -> None:
    """자격 증명이 하나도 없으면 여기서 읽을 수 있는 오류로 멈춘다 (워커 기동 시점).

    키가 없어도 SDK는 client 생성에서 실패하지 않고, 첫 호출에서 TypeError("Could not
    resolve authentication method…")를 낸다. 그건 anthropic.APIError가 아니라서 요약
    잡이 매일 알아보기 어려운 오류로 죽는다. SDK가 실제로 인정하는 출처(ANTHROPIC_API_KEY,
    ANTHROPIC_AUTH_TOKEN, 프로필·페더레이션 자격 증명)를 SDK가 해석한 결과로 확인한다 —
    환경변수 이름을 여기서 다시 나열하면 SDK와 어긋날 수 있다.
    """
    resolved = (client.api_key, client.auth_token, getattr(client, "credentials", None))
    if all(value is None for value in resolved):
        raise LLMConfigError(
            "LLM_PROVIDER=anthropic인데 Anthropic 자격 증명이 없습니다. 환경변수 "
            "ANTHROPIC_API_KEY를 설정하세요. SDK는 프로세스 환경에서 읽습니다 — docker compose는 "
            ".env를 컨테이너 환경으로 넘겨 주지만, 로컬에서 워커를 직접 띄울 때는 셸에 export해야 "
            "합니다. 키 없이 돌리려면 LLM_PROVIDER=fake 또는 ollama."
        )


class AnthropicProvider:
    def __init__(
        self, model: str = "claude-haiku-4-5", *, client: AsyncAnthropic | None = None
    ) -> None:
        self._model = model
        # 재시도는 워커가 full jitter로 담당 → SDK 자동 재시도는 끔.
        # client는 테스트용 주입구다 — 가짜 객체를 넣어 네트워크·키 없이 summarize() 본체를
        # 검증한다. 직접 넣는 경우 max_retries=0은 넣는 쪽 책임이다(운영 경로는 None).
        if client is None:
            client = AsyncAnthropic(max_retries=0, timeout=_TIMEOUT)
            _require_credentials(client)
        self._client = client

    async def summarize(self, *, title: str, body: str) -> LLMResult:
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
        started = time.perf_counter()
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
            error = _to_llm_error(exc)
            # 응답이 없으니 토큰은 모른다. 걸린 시간만 싣는다 — 타임아웃이 이어지는 날
            # "요약 단계가 어디에 시간을 썼는가"가 합계에 남는다.
            error.usage = self._usage(started)
            raise error from exc

        # 여기부터의 실패(tool_use 없음·스키마 불일치)는 토큰 값을 이미 치른 실패다 →
        # 예외에도 같은 사용량을 싣는다.
        usage = self._usage(started, resp.usage)

        block = next((b for b in resp.content if b.type == "tool_use"), None)
        if block is None:
            raise _with_usage(
                LLMError(f"no tool_use block (stop_reason={resp.stop_reason})"), usage
            )
        # ValidationError만 잡는다 — "출력이 스키마에 안 맞는다"만 글의 실패다. except Exception
        # 이면 검증 함수의 버그(TypeError 등)까지 dead-letter에 쌓여 글이 park되고 버그는 묻힌다.
        try:
            summary = LLMSummary.model_validate(block.input)
        except ValidationError as exc:
            raise _with_usage(LLMError(f"invalid structured output: {exc}"), usage) from exc
        return LLMResult(summary=summary, usage=usage)

    async def aclose(self) -> None:
        """워커 종료 시 SDK의 HTTP 커넥션을 닫는다."""
        await self._client.close()

    def _usage(self, started: float, usage: Any = None) -> LLMUsage:
        """SDK의 usage → 공통 이름(LLMUsage). usage가 None이면 응답을 받지 못한 호출이다.

        캐시 필드는 이 공급자에 있는 개념이므로, 응답은 왔는데 값이 비어 있으면 0으로 센다
        (None은 "캐시가 없는 공급자"를 뜻한다). input_tokens는 SDK 정의 그대로 캐시와 무관한
        새 입력이다 — 캐시 분량을 더하지 않는다(단가가 달라 따로 세야 금액을 낼 수 있다).
        """
        latency_ms = int((time.perf_counter() - started) * 1000)
        if usage is None:
            return LLMUsage(provider=PROVIDER_NAME, model=self._model, latency_ms=latency_ms)
        return LLMUsage(
            provider=PROVIDER_NAME,
            model=self._model,
            latency_ms=latency_ms,
            input_tokens=token_count(getattr(usage, "input_tokens", None)),
            output_tokens=token_count(getattr(usage, "output_tokens", None)),
            cache_read_tokens=token_count(getattr(usage, "cache_read_input_tokens", None)) or 0,
            cache_creation_tokens=token_count(getattr(usage, "cache_creation_input_tokens", None))
            or 0,
        )


def _with_usage(error: LLMError, usage: LLMUsage) -> LLMError:
    error.usage = usage
    return error
