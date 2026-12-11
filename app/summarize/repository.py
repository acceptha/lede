"""요약 저장/조회 — 캐싱(재요약 0회)과 idempotency를 DB에 위임 (DESIGN §5).

select_pending_contents: 아직 요약 없는 콘텐츠만 → 이미 요약된 글은 다시 안 부른다(캐싱).
add_if_absent: ON CONFLICT(content_id) DO NOTHING → 재실행해도 중복 요약 0건.
summarize_run_lock: 요약 실행을 한 번에 하나로 — 겹친 실행이 같은 글로 LLM을 두 번 부르지 않게.
"""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.db.models import Content, Summary

logger = logging.getLogger("lede.summarize.lock")

# 요약 실행 락의 advisory lock 키. Postgres advisory lock은 데이터베이스 안에서 bigint 키
# 하나로 구분되며 테이블·행과 무관하다. 값 자체에 뜻은 없고("lede" ASCII 0x6C656465 +
# 일련번호 1), 이 코드베이스에서 advisory lock을 쓰는 다른 곳과 겹치지만 않으면 된다.
SUMMARIZE_LOCK_KEY = 0x6C656465_00000001


@asynccontextmanager
async def summarize_run_lock(session: AsyncSession) -> AsyncIterator[bool]:
    """요약 실행 락을 시도한다. 잡았으면 True, 다른 실행이 잡고 있으면 False(기다리지 않음).

    막으려는 것: 수동으로 건 run_pipeline·summarize_pending이 스케줄 실행과 겹치면 두
    실행이 같은 "요약 없는 글" 목록을 읽고 글마다 LLM을 한 번씩 더 부른다. 행은 UNIQUE가
    하나로 막아 주지만 LLM 비용은 이미 두 번 나갔다(DESIGN §9 "재요약 0회").

    왜 세션 수준 advisory lock인가:
    - 트랜잭션 수준 락(pg_advisory_xact_lock)은 커밋에서 풀린다. 요약은 건별 커밋이라
      첫 글이 끝나는 순간 락이 사라진다.
    - 행 락(SELECT ... FOR UPDATE SKIP LOCKED)도 트랜잭션에 묶인다. 글을 잡아 두려면
      LLM을 기다리는 동안 트랜잭션을 열어 둬야 하는데, 그것은 건별 커밋으로 피한 일이다.
    - 락 표시를 테이블에 적는 방식은 프로세스가 죽으면 표시가 남아 사람이 풀어야 한다.
      세션 수준 락은 커넥션이 끊기면(프로세스 종료·잡 타임아웃 뒤 워커 재시작) 서버가 푼다.

    왜 전용 커넥션인가: 세션 수준 락은 "그 커넥션"이 쥔다. 작업 세션은 커밋할 때마다
    커넥션을 풀에 돌려주고 다음 문에서 다른 커넥션을 받을 수 있어, 락을 쥔 커넥션이
    남의 손에 가거나 unlock이 엉뚱한 커넥션에서 실행된다. 그래서 실행 내내 붙잡고 있는
    커넥션을 하나 따로 쓴다(풀에서 1개 더 차지). AUTOCOMMIT으로 여는 이유는 그 커넥션이
    "idle in transaction"으로 수십 분 남아 VACUUM을 막지 않게 하려는 것이다.

    풀에 돌려주는 것만으로는 락이 풀리지 않으므로(커넥션은 살아 있다) finally에서 직접
    푼다. 푸는 데 실패하면 커넥션을 버리고 경고만 남긴다 — 예외를 올리지 않는다.
    실패는 사실상 "락 커넥션이 배치 도중 끊겼다"(Postgres 재시작, 유휴 연결 정리)이고,
    끊긴 커넥션의 세션 수준 락은 서버가 이미 풀었다. 요약은 건별로 커밋돼 있는데 여기서
    예외를 올리면 다 끝난 배치가 실패한 잡으로 보고되고 뒤의 임베딩 단계도 건너뛴다.
    본문에서 난 예외는 가리지 않는다(삼키는 것은 unlock의 실패뿐이고, 본문의 예외는
    finally가 끝난 뒤 그대로 올라간다). 취소(CancelledError)는 삼키지 않는다.

    남는 한계: 락 커넥션이 끊긴 순간부터 그 실행이 끝날 때까지는 락이 없다. 그 사이에
    들어온 다른 실행은 겹쳐 돌 수 있다(행은 UNIQUE가 막고, LLM 호출만 중복된다).
    """
    engine = session.bind
    if isinstance(engine, AsyncConnection):  # 세션이 커넥션에 묶인 경우 → 그 엔진에서 새로 연다
        engine = engine.engine
    if engine is None:
        raise RuntimeError("summarize_run_lock: 세션에 엔진이 묶여 있지 않다")

    async with engine.connect() as conn:
        await conn.execution_options(isolation_level="AUTOCOMMIT")
        acquired = bool(
            await conn.scalar(
                text("SELECT pg_try_advisory_lock(:key)"), {"key": SUMMARIZE_LOCK_KEY}
            )
        )
        try:
            yield acquired
        finally:
            if acquired:
                try:
                    await conn.execute(
                        text("SELECT pg_advisory_unlock(:key)"), {"key": SUMMARIZE_LOCK_KEY}
                    )
                except Exception as exc:
                    # CancelledError는 BaseException이라 여기 오지 않는다(아래에서 다시 올림)
                    logger.warning(
                        "summarize_lock_release_failed",
                        extra={
                            "event": "summarize_lock_release_failed",
                            "error": f"{type(exc).__name__}: {exc}"[:500],
                        },
                    )
                    await _discard(conn)
                except BaseException:
                    await _discard(conn)
                    raise


async def _discard(conn: AsyncConnection) -> None:
    """락 커넥션을 풀로 돌려보내지 않고 버린다. 버리다 난 오류는 무시한다.

    살아 있는 커넥션이 락을 쥔 채 풀로 돌아가면 다음 실행이 영영 락을 잡지 못한다. 버리면
    커넥션이 닫히면서 서버가 락을 푼다. 이미 끊긴 커넥션이면 닫을 것도 없다 — 그때 나는
    오류를 올리면 원래의 예외(또는 정상 종료)를 가린다.
    """
    try:
        await conn.invalidate()
    except Exception:
        logger.debug("summarize_lock_connection_discard_failed", exc_info=True)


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
