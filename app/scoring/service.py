"""점수 선정 — 후보들을 Jaccard로 점수 매겨 top-N 선정 (DESIGN §5 적용 정책).

정책: score>0 만, 상위 N건, 동점은 published_at 최신순. 0건이면 빈 리스트.
양쪽 키워드를 정규화 후 비교(이미 canonical이라 멱등·방어적) → 표기 흔들림 흡수
(DESIGN §5 적용 정책 1).

후보·선정 결과 타입(Candidate, EmbeddedCandidate, Selection)과 정렬 기준(ranking_key)을
여기 둔다. 코사인 경로(app/scoring/cosine.py)도 같은 타입과 같은 동점 규칙을 쓴다 —
전략이 달라도 "무엇을 받아 무엇을 돌려주는가"는 하나여야 호출부가 분기하지 않는다.
"""

from dataclasses import dataclass
from datetime import datetime

from app.keywords import normalize_keywords
from app.scoring.jaccard import jaccard


@dataclass(slots=True)
class Candidate:
    """Jaccard 전략의 후보 — 키워드로 점수를 매긴다."""

    content_id: int
    keywords: list[str]
    published_at: datetime | None


@dataclass(slots=True)
class EmbeddedCandidate:
    """임베딩 전략의 후보 — 벡터로 점수를 매긴다. published_at은 동점 처리에 쓴다."""

    content_id: int
    embedding: list[float]
    published_at: datetime | None


@dataclass(slots=True)
class Selection:
    content_id: int
    score: float


def ranking_key(
    *, score: float, published_at: datetime | None, content_id: int
) -> tuple[float, float, int]:
    """선정 순서의 정렬 키 (오름차순 정렬에 쓴다).

    1순위 점수 내림차순, 2순위 published_at 최신순(None은 가장 오래된 것으로) — 여기까지가
    DESIGN §5 적용 정책 2다. 3순위 content_id 오름차순은 문서에 없는 마지막 안전장치다:
    점수와 발행 시각까지 같으면 순서가 입력 순서(=DB가 돌려준 순서)에 맡겨지고, 그러면
    top-N 경계에서 누가 잘리는지가 실행마다 달라질 수 있다.
    """
    published = published_at.timestamp() if published_at else float("-inf")
    return (-score, -published, content_id)


def score_and_select(
    *,
    candidates: list[Candidate],
    interests: set[str] | list[str],
    top_n: int,
) -> list[Selection]:
    """top_n은 양수여야 한다 — 설정(digest_top_n, gt=0)이 보장하므로 "0이면 전부" 같은
    특수값은 두지 않는다. 기본값도 두지 않는다(설정과 값이 두 곳에 있으면 어긋난다).
    """
    interest_set = set(normalize_keywords(list(interests)))
    if not interest_set:
        return []  # 관심사 없으면 매칭 0건

    scored: list[tuple[Candidate, float]] = []
    for candidate in candidates:
        score = jaccard(interest_set, set(normalize_keywords(candidate.keywords)))
        if score > 0:
            scored.append((candidate, score))

    scored.sort(
        key=lambda cs: ranking_key(
            score=cs[1], published_at=cs[0].published_at, content_id=cs[0].content_id
        )
    )
    return [Selection(content_id=c.content_id, score=s) for c, s in scored[:top_n]]
