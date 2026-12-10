"""통합 테스트 전용 픽스처 — "커밋됐는가"를 확인하는 별도 세션.

파이프라인이 쓰는 세션으로 다시 읽으면 flush만 된 행도 보인다. 그러면 커밋을 빼먹어도
테스트가 통과한다. 건별·소스별 커밋(DESIGN §5)은 "프로세스가 죽어도 남는다"는 약속이므로,
다른 커넥션에서 보이는지로 확인해야 한다.
"""

import os

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool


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
