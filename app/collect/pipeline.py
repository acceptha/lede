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

from sqlalchemy.exc import DBAPIError, InterfaceError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from app.collect.repository import SqlContentSink, list_source_feeds
from app.collect.rss import FeedFetchError, FeedTooLargeError, FeedUrlError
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
    failed: int  # 실패한 소스 수 (max_tries번 시도하고도 못 가져옴, 또는 저장을 DB가 거부)

    def as_dict(self) -> dict:
        return asdict(self)


def _is_not_about_this_source(exc: DBAPIError) -> bool:
    """이 DB 오류가 소스의 데이터 탓이 아닌가 — 그렇다면 격리하지 않고 올려 보낸다.

    - 커넥션이 끊겼다(connection_invalidated): 남은 소스도 전부 같은 이유로 실패한다.
      소스마다 타임아웃을 기다리며 "실패"로 세지 말고 수집을 멈춘다.
    - ProgrammingError(없는 테이블·컬럼, SQL 문법)·InterfaceError(드라이버를 잘못 씀):
      코드나 스키마의 오류다. 조용히 "소스 실패"로 집계하면 버그가 가려진다.
    """
    return exc.connection_invalidated or isinstance(exc, ProgrammingError | InterfaceError)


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
                # 잘못된 피드 URL도 마찬가지다 — 다시 해도 같은 URL이다.
                if attempt < max_tries and not isinstance(exc, FeedTooLargeError | FeedUrlError):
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
            except DBAPIError as exc:
                # 이 소스의 글을 저장하다 DB가 거부한 경우(넣을 수 없는 값 등). 한 소스의
                # 데이터 때문에 뒤 소스 수집과 그날의 요약까지 잃지 않도록 여기서 격리한다.
                # 같은 데이터는 다시 넣어도 같은 오류라 재시도하지 않는다.
                if _is_not_about_this_source(exc):
                    raise
                # 실패한 트랜잭션을 걷어내야 다음 소스가 이 세션을 쓸 수 있다. 이 소스가
                # 그 전에 넣은 글도 함께 사라진다 — 소스는 통째로 저장되거나 통째로 실패한다.
                # 롤백마저 실패하면(커넥션이 죽은 것) 그 예외가 그대로 올라간다.
                await session.rollback()
                failed += 1
                logger.error(
                    "collect_source_store_failed",
                    extra={
                        "event": "collect_source_store_failed",
                        "source_id": feed.source_id,
                        "url": feed.feed_url,
                        # 원인만 남긴다 — str(exc)에는 INSERT 문과 본문 전체가 실려 온다
                        "error": repr(exc.orig),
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
