"""한 건 요약 — provider를 주입받아 LLM SDK로부터 분리 (DESIGN §3-5).

HTML 제거(토큰 절약) → 길이 상한 → provider 호출(구조화 출력) → 키워드 정규화 →
읽기 시간 직접 계산. DB는 모른다 — 저장은 repository가 담당.
"""

from dataclasses import dataclass

from app.keywords import normalize_keywords
from app.llm.provider import LLMProvider, LLMUsage
from app.reading_time import estimate_reading_time
from app.text import html_to_text


@dataclass(slots=True)
class SummaryData:
    summary: str
    keywords: list[str]  # 정규화된 canonical 태그
    reading_time: int  # 분
    # 이 요약을 만든 호출의 사용량. 저장하지 않는다 — 파이프라인이 로그와 실행 합계로 옮긴다
    usage: LLMUsage


async def summarize_content(
    *,
    title: str,
    body: str,
    provider: LLMProvider,
    chars_per_min: int,
    max_chars: int | None = None,
) -> SummaryData:
    """max_chars를 주면 LLM에는 앞부분만 보낸다(비용·컨텍스트 창 통제).

    읽기 시간은 잘리기 전 전체 본문으로 계산한다 — 독자가 읽을 분량은 원문 전체다.
    """
    text = html_to_text(body)
    result = await provider.summarize(title=title, body=text[:max_chars] if max_chars else text)
    return SummaryData(
        summary="\n".join(result.summary.summary_lines),
        keywords=normalize_keywords(result.summary.keywords),
        reading_time=estimate_reading_time(text, chars_per_min),
        usage=result.usage,
    )
