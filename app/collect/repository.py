"""실제 저장 구현 — Postgres ON CONFLICT로 idempotency를 DB에 위임.

INSERT ... ON CONFLICT DO NOTHING RETURNING id:
행이 반환되면 신규(True), 비면 중복(False). 경합 상황에서도 안전하다.
충돌 대상을 지정하지 않아 content_hash UNIQUE와 original_url UNIQUE 둘 다 잡힌다
(본문이 같은 글, 주소가 같은 글 모두 중복).

find_existing은 그 앞단의 조회다 — 이미 있는 글의 본문을 INSERT에 실어 보내지 않으려고
수집 로직(app/collect/service.py)이 먼저 부른다. 중복을 막는 실체는 여전히 ON CONFLICT다.

list_source_feeds는 소스를 id 순으로 돌려준다. 같은 글이 두 소스에 실리면 먼저 수집된
쪽이 그 글의 source_id가 되는데, ORDER BY가 없으면 "먼저"가 실행마다 달라질 수 있다.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import Text, any_, literal, or_, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Content, Source


@dataclass(frozen=True, slots=True)
class SourceFeed:
    source_id: int
    feed_url: str


async def list_source_feeds(session: AsyncSession) -> list[SourceFeed]:
    """등록된 모든 소스를 id 순(등록 순)으로."""
    rows = await session.execute(select(Source.id, Source.source_url).order_by(Source.id))
    return [SourceFeed(source_id=source_id, feed_url=url) for source_id, url in rows]


class SqlContentSink:
    """ContentSink 프로토콜의 Postgres 구현. commit은 호출부가 책임진다."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def find_existing(
        self, *, urls: Sequence[str], content_hashes: Sequence[str]
    ) -> tuple[set[str], set[str]]:
        """urls·content_hashes 중 이미 저장된 것을 조회 한 번으로 찾는다.

        본문은 읽지 않는다(URL·해시 두 컬럼만). 두 조건 모두 UNIQUE 인덱스를 탄다.
        목록은 IN (...)으로 풀지 않고 배열 파라미터 둘(= ANY)로 보낸다 — IN은 항목마다
        바인드 파라미터가 하나씩이라, 항목이 많은 피드에서 asyncpg의 파라미터 상한
        (32,767개)에 닿을 수 있다. 배열은 항목 수와 무관하게 파라미터가 2개다.
        """
        stmt = select(Content.original_url, Content.content_hash).where(
            or_(
                Content.original_url == any_(literal(list(urls), ARRAY(Text))),
                Content.content_hash == any_(literal(list(content_hashes), ARRAY(Text))),
            )
        )
        rows = (await self._session.execute(stmt)).all()
        return {url for url, _ in rows}, {content_hash for _, content_hash in rows}

    async def add_if_absent(
        self,
        *,
        source_id: int,
        title: str,
        body: str,
        url: str,
        published_at: datetime | None,
        content_hash: str,
    ) -> bool:
        stmt = (
            pg_insert(Content)
            .values(
                source_id=source_id,
                title=title,
                content=body,
                original_url=url,
                published_at=published_at,
                content_hash=content_hash,
            )
            .on_conflict_do_nothing()
            .returning(Content.id)
        )
        result = await self._session.execute(stmt)
        return result.first() is not None
