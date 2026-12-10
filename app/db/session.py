"""DB 연결 — 엔진, 세션 팩토리, FastAPI용 세션 의존성.

DB는 async 드라이버(asyncpg)로만 접근한다 (DESIGN §2).
엔진 생성은 lazy라 import 시점에 실제 연결하지 않는다 — 첫 쿼리 때 연결한다.
테이블 정의만 필요한 쪽(Alembic, 테스트)은 이 모듈이 아니라 app/db/base.py를 import한다.
"""

from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.config import get_settings

# pool_pre_ping: 풀에서 연결을 꺼낼 때마다 살아 있는지 가볍게 확인한다.
# Postgres가 재시작되거나 유휴 연결이 끊기면 풀에는 죽은 연결이 남는데, 확인 없이 쓰면
# 그 연결을 받은 첫 요청·첫 잡이 실패한다. 하루 한 번 도는 배치는 유휴 시간이 길어
# 이 상황을 만나기 쉽다. 대가는 꺼낼 때마다 왕복 1회(수 ms 미만).
engine = create_async_engine(get_settings().database_url, pool_pre_ping=True)

# expire_on_commit=False: 커밋 뒤에도 객체 속성을 그대로 읽을 수 있게 한다.
# 기본값(True)이면 커밋 후 속성 접근이 재조회를 일으키는데, async에서는 그 암묵적 I/O가
# await 없이 일어날 수 없어 오류(MissingGreenlet)가 된다.
SessionFactory = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


async def get_session() -> AsyncIterator[AsyncSession]:
    """FastAPI용 async 세션 의존성. 요청마다 세션 하나, 끝나면 닫는다."""
    async with SessionFactory() as session:
        yield session


async def dispose_engine() -> None:
    """풀에 남은 연결을 모두 닫는다. 프로세스가 끝날 때 한 번 부른다.

    부르지 않아도 프로세스가 죽으면 OS가 소켓을 닫지만, 그 경우 Postgres 쪽에는
    "연결이 비정상 종료됨" 로그가 남고, 이벤트 루프가 먼저 닫히면 asyncpg가 경고를 낸다.
    """
    await engine.dispose()
