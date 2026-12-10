"""점수 전략 선택 — 다이제스트에 담을 글(Selection)을 고른다 (DESIGN §5·§10).

전략마다 필요한 후보 데이터가 다르다(Jaccard는 키워드, 코사인은 임베딩). 그 차이를
여기 한 곳에 모아두면 호출부(다이제스트 파이프라인)는 전략 이름만 넘기면 된다.
"이 전략이 임베딩을 쓰는가"도 여기서 답한다(uses_embedding) — 워커가 전략 이름을
직접 비교하면, 전략이 늘 때 고칠 곳이 두 군데가 된다.
후보 조회는 Protocol로 받는다 — 점수 로직이 DB 구현을 직접 알지 않게 하기 위함.
(app.db.models에서 가져오는 것은 임베딩 차원 상수 하나뿐이다 — 차원의 SSOT가 컬럼 정의다.)
"""

import math
from datetime import datetime
from typing import Literal, Protocol

from app.db.models import EMBEDDING_DIM
from app.embedding.provider import EmbeddingError, EmbeddingProvider
from app.scoring.cosine import mean_vector, rank_by_cosine
from app.scoring.service import Candidate, EmbeddedCandidate, Selection, score_and_select

Strategy = Literal["jaccard", "embedding"]


def uses_embedding(strategy: Strategy) -> bool:
    """이 전략이 summaries.embedding을 읽는가 — 파이프라인이 임베딩 단계를 돌릴지의 기준."""
    return strategy == "embedding"


class CandidateSource(Protocol):
    async def select_keyword_candidates(self, *, since: datetime) -> list[Candidate]: ...

    async def select_embedded_candidates(self, *, since: datetime) -> list[EmbeddedCandidate]: ...


async def select_digest_items(
    *,
    strategy: Strategy,
    interests: set[str],
    source: CandidateSource,
    embedding_provider: EmbeddingProvider | None,
    top_n: int,
    since: datetime,
    embedding_dim: int = EMBEDDING_DIM,
) -> list[Selection]:
    """관심사가 없으면 빈 목록(발송 스킵). 두 전략 모두 같은 타입을 같은 동점 규칙으로 돌려준다.

    jaccard: 관심사↔콘텐츠 키워드 겹침. score>0만, 동점은 최신순.
    embedding: 관심사 임베딩의 평균(centroid)과 콘텐츠 임베딩의 코사인 유사도.
               하한선이 없다는 한계는 DESIGN §5 "알려진 한계" 참고.
               관심사 임베딩이 실패하면 EmbeddingError가 그대로 올라간다 — 재시도 여부는
               잡이 정한다(app/worker.py). 쓸 수 없는 벡터가 돌아온 것도 같은 실패로
               올린다(_interest_centroid).

    embedding_dim은 저장된 콘텐츠 임베딩의 차원(summaries.embedding 컬럼)이다. 기본값이
    운영 값이고, 인자로 둔 것은 테스트가 작은 벡터로 검증할 수 있게 하기 위함이다.
    """
    if not interests:
        return []

    if uses_embedding(strategy):
        if embedding_provider is None:
            raise ValueError("embedding 전략에는 embedding_provider가 필요하다")
        # sorted: 같은 관심사 집합이면 항상 같은 순서로 임베딩 요청(결정론)
        centroid = _interest_centroid(
            await embedding_provider.embed(sorted(interests)), embedding_dim
        )
        return rank_by_cosine(
            centroid, await source.select_embedded_candidates(since=since), top_n=top_n
        )

    return score_and_select(
        candidates=await source.select_keyword_candidates(since=since),
        interests=interests,
        top_n=top_n,
    )


def _interest_centroid(vectors: list[list[float]], embedding_dim: int) -> list[float]:
    """관심사 임베딩의 평균. 점수에 쓸 수 없는 벡터면 EmbeddingError.

    provider가 돌려준 것을 그대로 믿으면 두 가지가 샌다:
    - 차원이 다르거나 길이가 섞인 벡터 → 코사인 계산이 ValueError로 터진다. 잡은
      EmbeddingError만 재시도로 바꾸므로(app/worker.py) 그날 다이제스트가 재시도 없이 죽는다.
    - 전부 0인 벡터 → 모든 글의 코사인이 0.0이 되어 동점이고, 동점 규칙(최신순)에 따라
      "가장 새로운 N건"이 관심사와 무관하게 발송된다. 오류 없이 틀린 다이제스트가 나간다.

    둘 다 "관심사 임베딩을 얻지 못했다"는 같은 실패다. 임베딩 모델이 바뀌었거나(차원),
    provider가 깨진 값을 준 경우이므로 EmbeddingError로 올려 잡의 재시도·실패 처리에 맡긴다.
    콘텐츠 쪽 벡터는 저장 전에 같은 차원 검사를 거친다(app/embedding/pipeline.py).
    """
    try:
        centroid = mean_vector(vectors)
    except ValueError as exc:
        raise EmbeddingError(f"관심사 임베딩의 차원이 서로 다르다: {exc}") from exc
    if len(centroid) != embedding_dim:
        raise EmbeddingError(
            f"관심사 임베딩 차원 불일치: {embedding_dim}차원을 기대, 실제 {len(centroid)}차원"
        )
    # NaN·inf도 영벡터와 같은 문제다 — 점수가 NaN이 되어 정렬 순서가 의미를 잃는다.
    if not all(math.isfinite(x) for x in centroid):
        raise EmbeddingError("관심사 임베딩에 유한하지 않은 값(NaN·inf)이 있다")
    if not any(centroid):
        raise EmbeddingError("관심사 임베딩이 영벡터다 — 모든 글의 점수가 0이 된다")
    return centroid
