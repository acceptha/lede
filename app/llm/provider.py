"""LLM provider 인터페이스 (DESIGN §3-5).

파이프라인 코드는 이 Protocol과 예외만 안다. 실제 SDK(anthropic 등)는
app/llm/providers/ 안의 구현체에서만 import한다. 테스트는 FakeProvider를 주입한다.

예외는 "다시 하면 될 일인가"로 나눈다 — 파이프라인의 처리가 여기서 갈린다:

    LLMError              이 글 자체의 문제(잘못된 출력, 4xx). dead-letter에 쌓는다.
    └ LLMTransientError   공급자 쪽 일시 장애(연결 실패·타임아웃·5xx). 글 탓이 아니므로
      │                   dead-letter에 쌓지 않고 다음 실행으로 미룬다.
      └ LLMRateLimitError 공유 rate limit(429). 잡 단위 full jitter 백오프 대상.
"""

from typing import Protocol

from app.llm.schema import LLMSummary


class LLMError(Exception):
    """LLM 호출 실패. 한 건 실패는 격리하고 계속 진행한다 (DESIGN §5)."""


class LLMTransientError(LLMError):
    """공급자 일시 장애 — 같은 글을 나중에 다시 보내면 성공할 수 있다."""


class LLMRateLimitError(LLMTransientError):
    """공유 rate limit(429). full jitter 백오프 대상 — 동시 재시도 파도 방지 (DESIGN §5)."""


class LLMProvider(Protocol):
    async def summarize(self, *, title: str, body: str) -> LLMSummary: ...
