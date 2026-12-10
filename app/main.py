"""FastAPI 앱 진입점.

무거운 일(수집·요약·발송)은 직접 하지 않고 워커에 위임한다 (DESIGN §2 역할 분리).
API는 가벼운 CRUD(관심사 등록·조회)와 헬스 체크를 담당.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.config import get_settings
from app.db.session import dispose_engine
from app.deadletter.router import router as deadletter_router
from app.interests.repository import SeedUserMissingError
from app.interests.router import router as interests_router
from app.logging_config import setup_logging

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


@app.get("/health")
async def health() -> dict[str, str]:
    """기동 확인용 헬스 체크."""
    return {"status": "ok", "app": settings.app_name, "env": settings.environment}
