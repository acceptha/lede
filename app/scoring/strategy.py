"""점수 전략 선택 — 다이제스트에 담을 글(Selection)을 고른다 (DESIGN §5·§10).

전략마다 필요한 후보 데이터가 다르다(Jaccard는 키워드, 코사인은 임베딩). 그 차이를
여기 한 곳에 모아두면 호출부(다이제스트 파이프라인)는 전략 이름만 넘기면 된다.
"이 전략이 임베딩을 쓰는가"도 여기서 답한다(uses_embedding) — 워커가 전략 이름을
직접 비교하면, 전략이 늘 때 고칠 곳이 두 군데가 된다.
후보 조회는 Protocol로 받는다 — 점수 로직이 DB 구현을 직접 알지 않게 하기 위함.
"""

from datetime import datetime
from typing import Literal, Protocol

from app.embedding.provider import EmbeddingProvider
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
) -> list[Selection]:
    """관심사가 없으면 빈 목록(발송 스킵). 두 전략 모두 같은 타입을 같은 동점 규칙으로 돌려준다.

    jaccard: 관심사↔콘텐츠 키워드 겹침. score>0만, 동점은 최신순.
    embedding: 관심사 임베딩의 평균(centroid)과 콘텐츠 임베딩의 코사인 유사도.
               하한선이 없다는 한계는 DESIGN §5 "알려진 한계" 참고.
               관심사 임베딩이 실패하면 EmbeddingError가 그대로 올라간다 — 재시도 여부는
               잡이 정한다(app/worker.py).
    """
    if not interests:
        return []

    if uses_embedding(strategy):
        if embedding_provider is None:
            raise ValueError("embedding 전략에는 embedding_provider가 필요하다")
        # sorted: 같은 관심사 집합이면 항상 같은 순서로 임베딩 요청(결정론)
        centroid = mean_vector(await embedding_provider.embed(sorted(interests)))
        return rank_by_cosine(
            centroid, await source.select_embedded_candidates(since=since), top_n=top_n
        )

    return score_and_select(
        candidates=await source.select_keyword_candidates(since=since),
        interests=interests,
        top_n=top_n,
    )
