"""DB 시간 상한 통합 테스트 — app/db/session.py가 만든 엔진의 연결에 상한이 실제로 걸리는가.

build_connect_args의 반환값만 보는 단위 테스트(tests/test_config.py)는 "dict에 값이 있다"까지만
확인한다. 그 값이 드라이버와 서버에 닿아 문을 실제로 끊는지는 연결을 맺어 봐야 안다.

여기서 만드는 엔진은 운영과 같은 함수(create_engine)로 만들되 상한만 아주 작게 준다.
테이블은 쓰지 않는다(pg_sleep·advisory lock뿐) — 그래서 db_session(TRUNCATE)에 의존하지 않는다.
"""

import asyncio
import time
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.config import Settings
from app.db.session import create_engine
from app.digest.repository import DigestRepository
from tests.conftest import TEST_DATABASE_URL

STATEMENT_TIMEOUT = 0.2  # 초. 아래의 "오래 걸리는 문"·"유휴 대기"는 모두 이것보다 길다

# 이 파일만 쓰는 advisory lock 키 (요약 락·다이제스트 락과 겹치지 않는 임의의 값)
_TEST_LOCK_KEY = 0x74657374
# 다이제스트 락의 두 번째 인자(user_id). 실제 유저 행은 필요 없다 — 락은 숫자만 본다
_LOCK_USER_ID = 987_654


def _settings(**overrides) -> Settings:
    assert TEST_DATABASE_URL is not None  # 없으면 conftest가 이미 skip/fail했다
    return Settings(_env_file=None, **{"database_url": TEST_DATABASE_URL, **overrides})


@pytest_asyncio.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    engine = create_engine(_settings(db_statement_timeout_seconds=STATEMENT_TIMEOUT))
    yield engine
    await engine.dispose()


# --- 문 실행 상한 -------------------------------------------------------------


async def test_statement_longer_than_the_timeout_is_cancelled(engine):
    async with engine.connect() as conn:
        assert await conn.scalar(text("SHOW statement_timeout")) == "200ms"
        started = time.monotonic()
        with pytest.raises(DBAPIError, match="statement timeout"):
            await conn.execute(text("SELECT pg_sleep(5)"))
        # 서버가 상한에서 끊었다 — pg_sleep(5)이나 드라이버 쪽 상한(+5초)까지 가지 않았다
        assert time.monotonic() - started < 2.0

        # 취소된 것은 그 문 하나다. 롤백하면 같은 연결을 그대로 쓴다.
        await conn.rollback()
        assert await conn.scalar(text("SELECT 1")) == 1


async def test_every_connection_of_the_pool_gets_the_timeout(engine):
    # 세션 설정이라 연결마다 들어가야 한다. 첫 연결에만 걸리면 풀이 새 연결을 맺는 순간 사라진다.
    async with engine.connect() as first, engine.connect() as second:
        pids = {await c.scalar(text("SELECT pg_backend_pid()")) for c in (first, second)}
        assert len(pids) == 2  # 서로 다른 연결
        for conn in (first, second):
            assert await conn.scalar(text("SHOW statement_timeout")) == "200ms"


async def test_statement_within_the_timeout_is_not_affected(engine):
    async with engine.connect() as conn:
        assert await conn.scalar(text("SELECT pg_sleep(0.05) IS NOT NULL")) is True


# --- 상한이 끊으면 안 되는, 설계된 긴 대기 ---------------------------------------


async def test_idle_connection_holding_a_session_lock_outlives_the_timeout(engine):
    """요약 실행 락의 모양: 전용 연결이 세션 수준 락을 쥐고 배치 내내 유휴로 있다.

    statement_timeout은 실행 중인 문만 센다. 락을 쥔 채 쉬는 시간이 상한을 넘어도 연결과
    락이 그대로여야 한다 — 끊긴다면 요약 도중 락이 풀려 겹친 실행이 LLM을 두 번 부른다.
    """
    key = {"key": _TEST_LOCK_KEY}
    async with engine.connect() as holder, engine.connect() as other:
        holder = await holder.execution_options(isolation_level="AUTOCOMMIT")
        other = await other.execution_options(isolation_level="AUTOCOMMIT")
        assert await holder.scalar(text("SELECT pg_try_advisory_lock(:key)"), key) is True

        await asyncio.sleep(STATEMENT_TIMEOUT * 3)  # LLM을 기다리는 시간에 해당

        # 다른 연결은 여전히 못 잡는다 = 락이 살아 있다
        assert await other.scalar(text("SELECT pg_try_advisory_lock(:key)"), key) is False
        # 쥐고 있던 연결이 직접 푼다 = 연결도 살아 있다 (True: 이 연결이 쥐고 있었다)
        assert await holder.scalar(text("SELECT pg_advisory_unlock(:key)"), key) is True


async def test_open_transaction_waiting_on_something_else_outlives_the_timeout(engine):
    # 다이제스트 락을 쥔 채 발송을 기다리는 모양: 트랜잭션은 열려 있고 나가는 문이 없다.
    async with AsyncSession(engine) as session:
        repo = DigestRepository(session)
        assert await repo.lock_user(user_id=_LOCK_USER_ID, timeout=1.0) is True
        await asyncio.sleep(STATEMENT_TIMEOUT * 3)  # 발송에 걸리는 시간에 해당
        assert await session.scalar(text("SELECT 1")) == 1  # 트랜잭션이 멀쩡하다
        await session.commit()


async def test_digest_lock_wait_longer_than_the_statement_timeout_still_succeeds(engine):
    """락 대기 상한은 문 실행 상한과 따로다 — 문 상한보다 오래 기다려도 락을 잡는다.

    기다리는 문(pg_advisory_xact_lock)이었다면 0.2초에 statement timeout으로 잘렸을 것이다.
    try를 되풀이하므로 문 하나하나는 바로 돌아오고, 기다린 시간의 합만 문 상한을 넘는다.
    """
    hold_seconds = STATEMENT_TIMEOUT * 3
    async with AsyncSession(engine) as holder, AsyncSession(engine) as waiter:
        assert await DigestRepository(holder).lock_user(user_id=_LOCK_USER_ID, timeout=1.0)

        async def release_later() -> None:
            await asyncio.sleep(hold_seconds)
            await holder.commit()  # 커밋 = 락 해제

        release = asyncio.create_task(release_later())
        started = time.monotonic()
        acquired = await DigestRepository(waiter).lock_user(user_id=_LOCK_USER_ID, timeout=5.0)
        waited = time.monotonic() - started
        await release

        assert acquired is True
        assert waited >= STATEMENT_TIMEOUT  # 문 상한보다 오래 기다렸다
        await waiter.commit()


async def test_digest_lock_returns_false_at_its_own_timeout_and_keeps_the_transaction(engine):
    async with AsyncSession(engine) as holder, AsyncSession(engine) as waiter:
        assert await DigestRepository(holder).lock_user(user_id=_LOCK_USER_ID, timeout=1.0)

        started = time.monotonic()
        acquired = await DigestRepository(waiter).lock_user(user_id=_LOCK_USER_ID, timeout=0.1)
        waited = time.monotonic() - started

        assert acquired is False
        assert 0.1 <= waited < 2.0  # 상한까지는 기다렸고, 거기서 끝났다
        # 실패는 예외가 아니라 반환값이다 — 기다리던 쪽의 트랜잭션은 오류 상태가 아니다
        assert await waiter.scalar(text("SELECT 1")) == 1

        await holder.commit()
        assert await DigestRepository(waiter).lock_user(user_id=_LOCK_USER_ID, timeout=1.0)
        await waiter.commit()


# --- 연결 상한 ----------------------------------------------------------------


async def test_connect_timeout_reaches_the_driver():
    """연결을 받아 놓고 아무 답도 하지 않는 서버에 붙는다 — 설정한 상한에서 끝나야 한다.

    꺼진 포트는 OS가 바로 거부하므로 상한을 시험하지 못한다. 응답 없는 DB(멈춘 서버,
    패킷이 사라지는 네트워크)를 흉내 내려면 받기만 하는 서버가 필요하다. asyncpg 기본값
    (60초)이 쓰였다면 이 테스트는 1분 뒤에야 끝난다.
    """
    hold = asyncio.Event()

    async def accept_and_say_nothing(reader, writer) -> None:
        await hold.wait()
        writer.close()

    server = await asyncio.start_server(accept_and_say_nothing, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    url = make_url(_settings().database_url).set(host="127.0.0.1", port=port)
    engine = create_engine(
        _settings(
            database_url=url.render_as_string(hide_password=False),
            db_connect_timeout_seconds=0.3,
        )
    )
    try:
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            async with engine.connect():
                pass
        assert time.monotonic() - started < 5.0
    finally:
        hold.set()
        await engine.dispose()
        server.close()
        await server.wait_closed()
