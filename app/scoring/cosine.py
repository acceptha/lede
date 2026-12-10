"""코사인 유사도 — 임베딩 기반 점수 전략 (V3 방향, DESIGN §5).

Jaccard는 정확 토큰 매칭이라 `AI`≠`인공지능`이면 0. 코사인은 의미 벡터 각도라
표기가 달라도 의미가 가까우면 높은 값을 준다. 순수 함수 → 단독 테스트 가능.
"""

import math

from app.scoring.service import EmbeddedCandidate, Selection, ranking_key


def mean_vector(vectors: list[list[float]]) -> list[float]:
    """벡터들의 평균(centroid). 여러 관심사 키워드 임베딩을 하나의 관심 벡터로."""
    if not vectors:
        return []
    n = len(vectors)
    dim = len(vectors[0])
    # 길이가 섞인 입력은 여기서 이름 있는 오류로 끊는다. 확인하지 않으면 짧은 벡터에서
    # IndexError가 나거나, 긴 벡터의 뒤쪽 성분이 말없이 버려진 평균이 나온다.
    if any(len(v) != dim for v in vectors):
        raise ValueError(f"차원 불일치: 벡터 길이가 섞여 있다 {sorted({len(v) for v in vectors})}")
    return [sum(v[i] for v in vectors) / n for i in range(dim)]


def cosine_similarity(a: list[float], b: list[float]) -> float:
    if len(a) != len(b):
        raise ValueError(f"차원 불일치: {len(a)} vs {len(b)}")
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return dot / (norm_a * norm_b)


def rank_by_cosine(
    query: list[float],
    candidates: list[EmbeddedCandidate],
    *,
    top_n: int,
) -> list[Selection]:
    """후보를 query와의 코사인 유사도 내림차순으로 정렬해 상위 top_n건을 고른다.

    Jaccard 경로(score_and_select)와 같은 타입을 돌려주고 같은 동점 규칙을 쓴다
    (동점은 published_at 최신순, DESIGN §5 적용 정책 2). 실수 점수라 동점이 드물어 보여도,
    같은 글이 두 소스에 실리거나 임베딩이 같은 값으로 채워지면 실제로 생긴다.
    하한선이 없다는 점은 Jaccard와 다르다(DESIGN §5 "알려진 한계").
    """
    scored = [
        (candidate, cosine_similarity(query, candidate.embedding)) for candidate in candidates
    ]
    scored.sort(
        key=lambda cs: ranking_key(
            score=cs[1], published_at=cs[0].published_at, content_id=cs[0].content_id
        )
    )
    return [Selection(content_id=c.content_id, score=s) for c, s in scored[:top_n]]
