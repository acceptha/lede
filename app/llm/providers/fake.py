"""테스트·로컬용 가짜 provider — 네트워크/비용 0, 결정론적.

pytest는 항상 이걸 주입한다(실호출 0회면 정상, 1회라도 나가면 버그 — DESIGN §3-5).
call_count로 캐싱(재요약 0회)을, last_body로 토큰 절약(HTML 제거)을 검증할 수 있다.

사용량도 결정론적으로 보고한다(fake_usage) — 실행 합계(SummarizeResult)를 테스트에서
정확한 숫자로 확인하려면 입력만으로 정해지는 값이어야 한다. 토큰 수 자리에 글자 수를
쓴다: 진짜 토큰이 아니라 "입력이 길면 커지는, 계산해 맞춰 볼 수 있는 수"다.
"""

from app.llm.provider import LLMResult, LLMUsage
from app.llm.schema import LLMSummary

# 가짜 호출 한 번의 지연. 시계를 재지 않는다 — 재면 합계가 실행마다 달라진다.
FAKE_LATENCY_MS = 7


def fake_usage(*, title: str, body: str, summary: LLMSummary) -> LLMUsage:
    """입력·출력의 글자 수에서 만든 사용량. 테스트가 같은 함수로 기대값을 계산한다."""
    return LLMUsage(
        provider="fake",
        model="fake",
        latency_ms=FAKE_LATENCY_MS,
        input_tokens=len(title) + len(body),
        output_tokens=sum(len(line) for line in summary.summary_lines),
        cache_read_tokens=0,
        cache_creation_tokens=0,
    )


class FakeProvider:
    """response를 주면 그대로 반환, 없으면 입력에서 결정론적으로 생성한다."""

    def __init__(self, response: LLMSummary | None = None) -> None:
        self._response = response
        self.call_count = 0
        self.last_title: str | None = None
        self.last_body: str | None = None

    async def summarize(self, *, title: str, body: str) -> LLMResult:
        self.call_count += 1
        self.last_title = title
        self.last_body = body
        summary = self._response
        if summary is None:
            words = [w for w in body.split() if w][:3]
            summary = LLMSummary(
                summary_lines=[f"{title} 요약 {i}" for i in (1, 2, 3)],
                keywords=words,
            )
        return LLMResult(summary=summary, usage=fake_usage(title=title, body=body, summary=summary))
