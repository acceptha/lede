"""요약 저장/조회 — 캐싱(재요약 0회)과 idempotency를 DB에 위임 (DESIGN §5).

select_pending_contents: 아직 요약 없는 콘텐츠만 → 이미 요약된 글은 다시 안 부른다(캐싱).
add_if_absent: ON CONFLICT(content_id) DO NOTHING → 재실행해도 중복 요약 0건.
"""

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Content, Summary


class SummaryRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def select_pending_contents(
        self, *, exclude_ids: set[int] | None = None, limit: int | None = None
    ) -> list[Content]:
        """요약 없는 콘텐츠를 오래된 것부터. limit으로 한 번에 읽는 양을 제한한다."""
        stmt = (
            select(Content)
            .outerjoin(Summary, Summary.content_id == Content.id)
            .where(Summary.id.is_(None))
            .order_by(Content.id)
        )
        if exclude_ids:
            # dead-letter로 park된 콘텐츠는 재시도에서 제외
            stmt = stmt.where(Content.id.not_in(exclude_ids))
        if limit is not None:
            stmt = stmt.limit(limit)
        return list((await self._session.execute(stmt)).scalars().all())

    async def add_if_absent(
        self,
        *,
        content_id: int,
        summary: str,
        keywords: list[str],
        reading_time: int,
    ) -> bool:
        stmt = (
            pg_insert(Summary)
            .values(
                content_id=content_id,
                summary=summary,
                keywords=keywords,
                reading_time=reading_time,
            )
            .on_conflict_do_nothing(index_elements=["content_id"])
            .returning(Summary.id)
        )
        result = await self._session.execute(stmt)
        return result.first() is not None
