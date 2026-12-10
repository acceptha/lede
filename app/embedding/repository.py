"""임베딩 저장/검색 — pgvector (V3 벡터 방향).

set_embeddings: summaries.embedding을 배치 단위로 채움. find_similar: 코사인 거리(`<=>`)
최근접 질의. select_needs_embedding: embedding NULL인 요약 → embed_pending 대상(재실행 시
자가 치유).
"""

from collections.abc import Sequence

from sqlalchemy import select, update
from sqlalchemy.engine import Row
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Summary


class EmbeddingRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def select_needs_embedding(self, *, limit: int | None = None) -> list[Row]:
        """임베딩 없는 요약을 id 역순(최신부터)으로. limit=None이면 전부.

        "제한 없음"은 None으로 쓴다 — SummaryRepository.select_pending_contents와 같은 약속.
        순서를 고정하는 이유: limit을 걸었을 때 어떤 요약이 잘리는지, 배치가 어떻게
        나뉘는지가 실행마다 같아야 한다.

        최신부터인 이유: 한 실행의 임베딩 건수에 상한(EMBED_BATCH_LIMIT)이 있다. 다이제스트
        후보는 최근 글(DIGEST_CANDIDATE_DAYS)뿐이라, 오래된 것부터 채우면 밀린 요약이 많을 때
        (jaccard → embedding 전환 직후) 밀린 분량을 다 채울 때까지 오늘 글에 임베딩이 없어
        다이제스트가 며칠씩 비게 된다. 최신부터 채우면 첫 실행부터 오늘 후보가 점수를 받고,
        오래된 요약은 이후 실행들이 이어서 채운다.
        """
        stmt = (
            select(Summary.id, Summary.summary)
            .where(Summary.embedding.is_(None))
            .order_by(Summary.id.desc())
        )
        if limit is not None:
            stmt = stmt.limit(limit)
        return list((await self._session.execute(stmt)).all())

    async def set_embeddings(self, vectors: Sequence[tuple[int, list[float]]]) -> None:
        """(summary_id, vector) 묶음을 문 하나(executemany)로 저장한다. commit은 호출부가 한다.

        행마다 UPDATE를 따로 보내면 배치 16건에 문 16개, 왕복 16번이다. 실측(1024차원,
        Windows Docker 포트 포워딩 — 절대 시간은 환경에 따라 다르다): 문 16개 801 ms →
        executemany 1개 51 ms. 파라미터 목록을 넘기면 SQLAlchemy가 PK(id) 기준 UPDATE를
        executemany로 보내고, asyncpg는 그것을 한 번의 왕복으로 처리한다.

        그사이 지워진 요약은 조용히 건너뛴다(갱신 0행) — 행마다 보내던 때와 같다.
        """
        if not vectors:
            return  # 빈 목록은 executemany가 아니라 "조건 없는 UPDATE"로 해석된다
        await self._session.execute(
            update(Summary),
            [{"id": summary_id, "embedding": vector} for summary_id, vector in vectors],
        )

    async def find_similar(
        self, *, embedding: list[float], k: int = 5, exclude_summary_id: int | None = None
    ) -> list[Row]:
        """embedding과 코사인 거리가 가까운 요약 상위 k건 (content_id, distance).

        거리가 같으면 id 순 — k번째 경계에서 누가 잘리는지가 실행마다 같게.
        """
        stmt = select(
            Summary.content_id,
            Summary.embedding.cosine_distance(embedding).label("distance"),
        ).where(Summary.embedding.is_not(None))
        if exclude_summary_id is not None:
            stmt = stmt.where(Summary.id != exclude_summary_id)
        stmt = stmt.order_by("distance", Summary.id).limit(k)
        return list((await self._session.execute(stmt)).all())
