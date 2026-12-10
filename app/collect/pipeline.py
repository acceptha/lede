"""전체 소스 수집 — 소스 단위로 실패를 격리하고 재시도한다 (DESIGN §5).

재시도는 소스마다 따로 한다. 한 소스가 죽었다고 잡 전체를 다시 돌리면
(1) 멀쩡한 소스까지 다시 긁고 (2) 뒤 단계(요약·발송)가 그만큼 밀리며
(3) 잡의 재시도 횟수를 수집이 다 써버려 요약 쪽 429 재시도 여유가 사라진다.
RSS는 피드마다 호스트가 달라 herd가 없으므로 결정론적 백오프(jitter 없음)를 쓴다.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.collect.repository import SqlContentSink
from app.collect.rss import FeedFetchError
from app.collect.service import FetchFn, collect_source
from app.db.models import Source
from app.retry import deterministic_backoff

logger = logging.getLogger("lede.collect")

SleepFn = Callable[[float], Awaitable[None]]


async def collect_all_sources(
    session: AsyncSession,
    *,
    fetch: FetchFn,
    max_tries: int = 3,
    sleep: SleepFn = asyncio.sleep,
) -> dict:
    """등록된 모든 소스를 수집한다. 소스 하나가 끝날 때마다 커밋한다.

    sleep은 테스트에서 대기 없이 백오프 값을 검증하려고 주입받는다.
    """
    summary = {"sources": 0, "new": 0, "duplicate": 0, "failed": 0}
    sources = (await session.execute(select(Source.id, Source.source_url))).all()
    await session.commit()  # 읽기 트랜잭션을 닫는다 — 네트워크 대기 동안 열어두지 않음

    sink = SqlContentSink(session)
    for source_id, feed_url in sources:
        for attempt in range(1, max_tries + 1):
            try:
                result = await collect_source(
                    source_id=source_id, feed_url=feed_url, fetch=fetch, sink=sink
                )
            except FeedFetchError as exc:
                if attempt < max_tries:
                    await sleep(deterministic_backoff(attempt))
                    continue
                summary["failed"] += 1
                logger.warning(
                    "collect_source_failed",
                    extra={"event": "collect_source_failed", "url": feed_url, "error": str(exc)},
                )
                break
            # 소스 단위 커밋 → 뒤 소스에서 문제가 나도 앞 소스의 수집분은 남는다
            await session.commit()
            summary["sources"] += 1
            summary["new"] += result.new
            summary["duplicate"] += result.duplicate
            break
    return summary
