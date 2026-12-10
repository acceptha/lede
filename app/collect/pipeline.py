"""전체 소스 수집 — 소스 단위로 실패를 격리하고 재시도한다 (DESIGN §5).

재시도는 소스마다 따로 한다. 한 소스가 죽었다고 잡 전체를 다시 돌리면
(1) 멀쩡한 소스까지 다시 긁고 (2) 뒤 단계(요약·발송)가 그만큼 밀리며
(3) 잡의 재시도 횟수를 수집이 다 써버려 요약 쪽 429 재시도 여유가 사라진다.
RSS는 피드마다 호스트가 달라 herd가 없으므로 결정론적 백오프(jitter 없음)를 쓴다.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.collect.repository import SqlContentSink, list_source_feeds
from app.collect.rss import FeedFetchError, FeedTooLargeError
from app.collect.service import FetchFn, collect_source
from app.retry import deterministic_backoff

logger = logging.getLogger("lede.collect")

SleepFn = Callable[[float], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class CollectSummary:
    """한 번의 수집 실행 결과. 소스별 결과(CollectResult)를 합친 것."""

    sources: int  # 수집에 성공한 소스 수
    new: int  # 새로 저장된 글 수
    duplicate: int  # 본문 해시 또는 URL 중복으로 건너뛴 글 수
    failed: int  # max_tries번 시도하고도 실패한 소스 수

    def as_dict(self) -> dict:
        return asdict(self)


async def collect_all_sources(
    session: AsyncSession,
    *,
    fetch: FetchFn,
    max_tries: int,
    sleep: SleepFn = asyncio.sleep,
) -> CollectSummary:
    """등록된 모든 소스를 id 순으로 수집한다. 소스 하나가 끝날 때마다 커밋한다.

    max_tries는 호출부가 설정(collect_max_tries)에서 꺼내 넘긴다 — 여기에 기본값을 두면
    설정과 값이 두 곳에 생긴다. sleep은 테스트에서 대기 없이 백오프 값을 검증하려고 주입받는다.
    """
    succeeded = new = duplicate = failed = 0
    feeds = await list_source_feeds(session)
    await session.commit()  # 읽기 트랜잭션을 닫는다 — 네트워크 대기 동안 열어두지 않음

    sink = SqlContentSink(session)
    for feed in feeds:
        for attempt in range(1, max_tries + 1):
            try:
                result = await collect_source(
                    source_id=feed.source_id, feed_url=feed.feed_url, fetch=fetch, sink=sink
                )
            except FeedFetchError as exc:
                # 크기 상한 초과는 다시 받아도 같은 크기다 — 백오프를 기다리지 않고 바로 포기한다.
                if attempt < max_tries and not isinstance(exc, FeedTooLargeError):
                    await sleep(deterministic_backoff(attempt))
                    continue
                failed += 1
                logger.warning(
                    "collect_source_failed",
                    extra={
                        "event": "collect_source_failed",
                        "url": feed.feed_url,
                        "error": str(exc),
                    },
                )
                break
            # 소스 단위 커밋 → 뒤 소스에서 문제가 나도 앞 소스의 수집분은 남는다
            await session.commit()
            succeeded += 1
            new += result.new
            duplicate += result.duplicate
            break
    return CollectSummary(sources=succeeded, new=new, duplicate=duplicate, failed=failed)
