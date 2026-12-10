"""통합 테스트 전용 픽스처 — "커밋됐는가"를 확인하는 별도 세션.

파이프라인이 쓰는 세션으로 다시 읽으면 flush만 된 행도 보인다. 그러면 커밋을 빼먹어도
테스트가 통과한다. 건별·소스별 커밋(DESIGN §5)은 "프로세스가 죽어도 남는다"는 약속이므로,
다른 커넥션에서 보이는지로 확인해야 한다.
"""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

import pytest
import pytest_asyncio
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool


@dataclass
class StatementLog:
    """엔진이 DB로 보낸 문 목록. (SQL, executemany 여부)를 보낸 순서대로 담는다."""

    statements: list[tuple[str, bool]] = field(default_factory=list)

    def starting_with(self, prefix: str) -> list[tuple[str, bool]]:
        """SQL이 prefix로 시작하는 문만 (예: "INSERT INTO contents")."""
        return [s for s in self.statements if s[0].lstrip().upper().startswith(prefix.upper())]


@contextmanager
def capture_statements(engine: AsyncEngine) -> Iterator[StatementLog]:
    """with 블록 안에서 engine이 보낸 문을 기록한다.

    "문을 몇 개 보냈는가"는 결과만 봐서는 알 수 없다 — 행마다 UPDATE해도, 한 번에 보내도
    DB에 남는 것은 같다. 그래서 왕복 횟수를 줄인 변경은 보낸 문 자체를 세어 확인한다.
    executemany는 파라미터 묶음이 여러 개여도 문 하나로 기록된다(이벤트가 한 번 온다).
    """
    log = StatementLog()

    def record(conn, cursor, statement, parameters, context, executemany):  # type: ignore[no-untyped-def]
        log.statements.append((statement, executemany))

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        yield log
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)


@pytest_asyncio.fixture
async def verify_session(db_session) -> AsyncSession:
    """같은 DB에 붙는 별도 커넥션의 세션. 커밋된 데이터만 보인다.

    db_session에 의존하는 이유: 테이블 생성·TRUNCATE가 끝난 뒤에 열려야 한다.
    autocommit으로 여는 이유: 읽을 때마다 그 시점의 커밋된 상태를 보고, 열린 트랜잭션을
    남기지 않는다(남기면 다음 테스트의 TRUNCATE가 락을 기다린다).
    """
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL 미설정 — 통합 테스트 skip")
    engine = create_async_engine(url, poolclass=NullPool, isolation_level="AUTOCOMMIT")
    async with AsyncSession(engine, expire_on_commit=False) as session:
        yield session
    await engine.dispose()
