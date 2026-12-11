"""FastAPI 앱 진입점.

무거운 일(수집·요약·발송)은 직접 하지 않고 워커에 위임한다 (DESIGN §2 역할 분리).
API는 가벼운 CRUD(관심사 등록·조회)와 헬스 체크(liveness·readiness)를 담당.
"""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.session import dispose_engine, get_session
from app.deadletter.router import router as deadletter_router
from app.interests.repository import SeedUserMissingError
from app.interests.router import router as interests_router
from app.logging_config import setup_logging

logger = logging.getLogger("lede.api")

setup_logging()
settings = get_settings()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """앱이 내려갈 때 DB 풀을 비운다. 기동 시 할 일은 없다 — 엔진은 첫 쿼리 때 연결한다."""
    yield
    await dispose_engine()


app = FastAPI(
    title=settings.app_name,
    lifespan=lifespan,
    summary="AI Newsletter Curator — Swagger UI가 관리자 콘솔 (DESIGN §3-3)",
)

app.include_router(interests_router)
app.include_router(deadletter_router)


@app.exception_handler(SeedUserMissingError)
async def seed_user_missing(request: Request, exc: SeedUserMissingError) -> JSONResponse:
    """seed 유저가 아직 없으면 500(원인 불명) 대신 503 + 원인으로 응답한다.

    예외 클래스는 그것을 던지는 조회 함수(find_seed_user_id) 옆에 둔다. 지금 seed 유저를
    찾는 API는 관심사뿐이라 그 패키지에서 가져온다. 다른 라우터도 seed 유저를 찾게 되면
    조회 함수와 함께 공용 모듈로 옮기는 것이 맞다.
    """
    return JSONResponse(status_code=503, content={"detail": str(exc)})


# DB에 닿지 못했을 때 나오는 예외들. 한 종류가 아닌 이유 — 어디서 실패했는지에 따라 다르다:
# - OSError: 연결을 맺다가 실패하면 asyncpg가 OS의 예외를 그대로 올리고 SQLAlchemy도 감싸지
#   않는다. 연결 거부(ConnectionRefusedError), 이름 조회 실패(socket.gaierror — compose에서
#   postgres 컨테이너가 내려가면 이름부터 사라진다), 연결·문 실행 상한 초과(TimeoutError —
#   파이썬 3.11부터 OSError의 하위 클래스)가 모두 여기에 든다.
# - OperationalError·InterfaceError: 맺어 둔 연결이 쓰는 도중 끊기거나 서버가 내려가는
#   중인 경우. SQLAlchemy가 감싼 형태로 온다.
# - PoolTimeoutError(sqlalchemy.exc.TimeoutError): 풀의 연결이 모두 쓰이고 있어 기다리다 포기.
# 서버의 statement_timeout에 걸린 문은 여기에 없다(확인: 하위 클래스가 아닌 DBAPIError로
# 온다). DBAPIError는 제약 위반·잘못된 SQL의 상위 클래스라 통째로 503으로 바꿀 수 없고,
# API의 문은 모두 ms 단위라 그 상한에 걸렸다면 "DB에 닿지 못함"이 아니라 조사할 일이다 → 500.
# OSError는 넓다(파일 오류도 OSError). API가 하는 I/O가 DB뿐이라 지금은 곧 "DB 연결 문제"다.
# 요청 처리에 파일·HTTP I/O가 생기면 이 목록을 좁혀야 한다 — 그 오류까지 "DB 문제"로 보인다.
DATABASE_UNAVAILABLE_ERRORS: tuple[type[Exception], ...] = (
    OperationalError,
    InterfaceError,
    PoolTimeoutError,
    OSError,
)


async def database_unavailable(request: Request, exc: Exception) -> JSONResponse:
    """DB에 닿지 못하면 500(원인 불명) 대신 503 + 짧은 원인으로 응답한다.

    500은 "서버 코드가 틀렸다", 503은 "지금은 안 되지만 다시 하면 된다"이다. DB가 내려간
    것은 후자이고, 호출한 쪽(사람이든 프록시든)이 재시도 여부를 정하는 근거가 된다.

    본문에는 고정된 문구만 싣는다. 예외 메시지에는 호스트·포트·DB 이름과 실패한 SQL이
    들어 있어 그대로 내보내면 내부 구조가 드러난다. 원인은 로그에 남긴다 — 예외 종류와
    드라이버가 준 원래 오류만 적고, SQLAlchemy가 덧붙이는 SQL·파라미터는 적지 않는다.
    """
    cause = getattr(exc, "orig", None) or exc  # SQLAlchemy가 감쌌으면 드라이버의 원래 오류
    logger.error(
        "database_unavailable",
        extra={
            "event": "database_unavailable",
            "path": request.url.path,
            "error": f"{type(cause).__name__}: {cause}",
        },
    )
    return JSONResponse(status_code=503, content={"detail": "database unavailable"})


for _error in DATABASE_UNAVAILABLE_ERRORS:
    app.add_exception_handler(_error, database_unavailable)


# 헬스 체크는 둘이다. 무엇에 쓰는지가 다르다.
# - /health (liveness): "이 프로세스가 살아 있는가". DB를 건드리지 않는다.
# - /health/ready (readiness): "지금 요청을 처리할 수 있는가". DB에 `SELECT 1`을 보낸다.
# 컨테이너 health check(compose의 healthcheck, 재시작을 정하는 probe)에는 /health를 쓴다.
# 거기에 /health/ready를 쓰면 DB가 내려간 동안 멀쩡한 API 프로세스가 unhealthy로 찍혀
# 오케스트레이터가 재시작을 되풀이한다 — 재시작해도 DB는 돌아오지 않는다. /health/ready는
# "트래픽을 보낼지"를 정하는 쪽(로드밸런서, readiness probe)과 사람이 상태를 볼 때 쓴다.


@app.get("/health")
async def health() -> dict[str, str]:
    """기동 확인용 헬스 체크(liveness). DB 상태와 무관하게 프로세스가 살아 있으면 200."""
    return {"status": "ok", "app": settings.app_name, "env": settings.environment}


@app.get("/health/ready", responses={503: {"description": "DB에 닿지 못함"}})
async def ready(session: AsyncSession = Depends(get_session)) -> dict[str, str]:
    """준비 상태 확인(readiness). DB에 `SELECT 1`이 돌아오면 200, 아니면 503.

    연결 상한(DB_CONNECT_TIMEOUT_SECONDS)보다 짧은 자체 상한을 둔다 — 몇 초마다 불리는
    확인이 매번 연결 상한을 다 기다리면 확인끼리 겹친다. 실패는 여기서 응답으로 바꾸지
    않고 그대로 올린다: 상한 초과(TimeoutError)와 연결 오류 모두 위 database_unavailable이
    503으로 바꾸므로, "DB에 닿지 못함"의 응답 모양과 로그가 한 곳에서 정해진다.
    """
    async with asyncio.timeout(settings.health_ready_timeout_seconds):
        await session.execute(text("SELECT 1"))
    return {"status": "ready"}
