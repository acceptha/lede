"""DB 연결 — 엔진, 세션 팩토리, FastAPI용 세션 의존성.

DB는 async 드라이버(asyncpg)로만 접근한다 (DESIGN §2).
엔진 생성은 lazy라 import 시점에 실제 연결하지 않는다 — 첫 쿼리 때 연결한다.
테이블 정의만 필요한 쪽(Alembic, 테스트)은 이 모듈이 아니라 app/db/base.py를 import한다.
"""

from collections.abc import AsyncIterator
from typing import Any

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.config import Settings, get_settings

# 드라이버 쪽 상한(command_timeout)을 서버 쪽 상한(statement_timeout)보다 이만큼 늦게 둔다.
# 둘이 같으면 어느 쪽이 먼저 터질지 알 수 없다. 서버가 먼저 끊어야 오류가 "statement
# timeout으로 취소됨"으로 분명하게 오고 연결도 그대로 쓸 수 있다. 드라이버 쪽은 서버가
# 아예 답하지 않을 때(네트워크 단절, 서버 멈춤)를 위한 그물이다 — 그때는 서버의 상한이
# 클라이언트에 도달하지 못한다.
CLIENT_TIMEOUT_MARGIN_SECONDS = 5.0


def build_connect_args(settings: Settings) -> dict[str, Any]:
    """asyncpg.connect()에 넘길 시간 상한 (DESIGN §5 "외부 호출 상한").

    상한이 없으면 응답 없는 DB가 잡을 잡 타임아웃(1,800초)까지, API 요청을 클라이언트가
    끊을 때까지 붙잡는다. 값과 근거는 app/config.py의 DB_* 설정.

    - timeout: 연결을 맺는 데 주는 시간(asyncpg 기본 60초).
    - server_settings.statement_timeout: 서버가 문 하나를 실행하는 시간(ms). 넘으면 서버가
      그 문을 취소한다. 연결마다 세션 설정으로 들어가므로 풀의 모든 연결에 적용된다.
    - command_timeout: 드라이버가 응답을 기다리는 시간. 위 상수만큼 서버 상한보다 길다.

    이 상한이 세는 것은 "실행 중인 문"뿐이다. 다음은 걸리지 않는다:
    - 요약 실행 락을 쥔 전용 연결(app/summarize/repository.py): 락을 잡는
      pg_try_advisory_lock은 기다리지 않고 바로 돌아오고, 그 뒤 배치 내내 연결은 유휴다.
    - 트랜잭션을 연 채 LLM·발송을 기다리는 시간: 그동안 DB로 나간 문이 없다.
    - 다이제스트 락 대기: 기다리는 문(pg_advisory_xact_lock) 대신 바로 돌아오는
      pg_try_advisory_xact_lock을 되풀이하고, 대기 상한은 따로 둔다(app/digest/repository.py).
    - Alembic 마이그레이션: alembic/env.py가 자기 엔진을 만들고 이 모듈을 import하지
      않는다. 인덱스 생성처럼 오래 걸리는 DDL이 이 상한에 잘리지 않는다.

    lock_timeout은 따로 두지 않았다. 행 락을 기다리는 문도 statement_timeout에 걸리고,
    기다리도록 설계된 락은 위의 advisory lock 둘뿐인데 둘 다 기다리는 문을 쓰지 않는다.
    """
    statement_timeout = settings.db_statement_timeout_seconds
    return {
        "timeout": settings.db_connect_timeout_seconds,
        "command_timeout": statement_timeout + CLIENT_TIMEOUT_MARGIN_SECONDS,
        # 단위를 붙이지 않은 값은 ms다. 설정 검증(ge=0.001)이 0("제한 없음")을 막는다.
        "server_settings": {"statement_timeout": str(round(statement_timeout * 1000))},
    }


def create_engine(settings: Settings) -> AsyncEngine:
    """설정으로 엔진을 만든다. 함수로 둔 이유: 테스트가 다른 상한으로 엔진을 만들어 본다.

    pool_pre_ping: 풀에서 연결을 꺼낼 때마다 살아 있는지 가볍게 확인한다.
    Postgres가 재시작되거나 유휴 연결이 끊기면 풀에는 죽은 연결이 남는데, 확인 없이 쓰면
    그 연결을 받은 첫 요청·첫 잡이 실패한다. 하루 한 번 도는 배치는 유휴 시간이 길어
    이 상황을 만나기 쉽다. 대가는 꺼낼 때마다 왕복 1회(수 ms 미만).
    """
    return create_async_engine(
        settings.database_url,
        pool_pre_ping=True,
        connect_args=build_connect_args(settings),
    )


engine = create_engine(get_settings())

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
