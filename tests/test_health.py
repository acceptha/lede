"""헬스 체크 테스트 — /health(liveness)와 /health/ready(readiness). DB·LLM 실호출 0회.

둘의 차이가 곧 검증 대상이다: DB가 내려가도 /health는 200이고, /health/ready만 503이다.
세션은 대역으로 바꿔 끼운다 — 실제 엔진을 쓰면 테스트가 DB 유무에 따라 달라진다.
"""

import asyncio
import logging
import socket
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

import app.main as main
from app.db.session import get_session
from app.main import app

client = TestClient(app)

# 예외 메시지에 넣어 두는 표식. 응답 본문에 이 문자열이 보이면 내부 정보가 샌 것이다.
SECRET = "db-internal-host:5432/lede"

# DB에 닿지 못했을 때 실제로 올라오는 예외들 (근거는 app/main.py DATABASE_UNAVAILABLE_ERRORS)
DB_DOWN_ERRORS = [
    OperationalError("SELECT 1", {}, Exception(f"server closed the connection {SECRET}")),
    InterfaceError("SELECT 1", {}, Exception(f"connection is closed {SECRET}")),
    PoolTimeoutError(f"QueuePool limit reached {SECRET}"),
    ConnectionRefusedError(f"connect call failed {SECRET}"),
    socket.gaierror(f"name resolution failed {SECRET}"),
    TimeoutError(f"connect timed out {SECRET}"),
]


class StubSession:
    """세션 대역 — execute가 정해 둔 대로 돌아오거나, 던지거나, 늦게 돌아온다."""

    def __init__(self, *, error: Exception | None = None, delay: float = 0.0) -> None:
        self.statements: list[str] = []
        self._error = error
        self._delay = delay

    async def execute(self, statement: object) -> None:
        self.statements.append(str(statement))
        if self._delay:
            await asyncio.sleep(self._delay)
        if self._error is not None:
            raise self._error


@pytest.fixture
def use_session():
    def _use(session: StubSession) -> StubSession:
        app.dependency_overrides[get_session] = lambda: session
        return session

    yield _use
    app.dependency_overrides.clear()


def test_health_ok() -> None:
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["app"] == "lede"


def test_health_does_not_touch_the_database(use_session) -> None:
    # liveness는 DB가 내려가도 200이어야 한다. 컨테이너 health check가 이것을 보는데,
    # DB 장애로 실패하면 멀쩡한 프로세스가 재시작을 되풀이한다.
    session = use_session(StubSession(error=ConnectionRefusedError("down")))
    assert client.get("/health").status_code == 200
    assert session.statements == []


def test_ready_is_200_when_select_1_returns(use_session) -> None:
    session = use_session(StubSession())
    resp = client.get("/health/ready")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ready"}
    assert session.statements == ["SELECT 1"]


@pytest.mark.parametrize("error", DB_DOWN_ERRORS, ids=lambda e: type(e).__name__)
def test_ready_is_503_when_the_database_is_unreachable(use_session, error) -> None:
    use_session(StubSession(error=error))
    resp = client.get("/health/ready")
    assert resp.status_code == 503
    assert resp.json() == {"detail": "database unavailable"}
    assert SECRET not in resp.text


def test_ready_is_503_when_the_check_exceeds_its_timeout(use_session, monkeypatch) -> None:
    # 응답 없는 DB: execute가 돌아오지 않는다. 연결 상한(5초)을 기다리지 않고 자체 상한에서
    # 끊어야 한다. 대역의 지연(5초)까지 기다렸다면 상한이 동작하지 않은 것이다.
    monkeypatch.setattr(main.settings, "health_ready_timeout_seconds", 0.05)
    use_session(StubSession(delay=5.0))
    started = time.monotonic()
    resp = client.get("/health/ready")
    assert resp.status_code == 503
    assert resp.json() == {"detail": "database unavailable"}
    assert time.monotonic() - started < 2.0


class _Records(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def test_database_error_is_logged_without_the_statement(use_session) -> None:
    # 응답에는 고정 문구만 나가므로, 원인은 로그에서 찾을 수 있어야 한다.
    # caplog을 쓰지 않는 이유: setup_logging이 'lede' 로거의 propagate를 꺼서 루트 로거에서
    # 받는 caplog에는 보이지 않는다(tests/test_rss.py와 같은 방식으로 핸들러를 직접 단다).
    error = OperationalError("SELECT secret_column FROM t", {}, Exception("connection reset"))
    use_session(StubSession(error=error))
    handler = _Records()
    logger = logging.getLogger("lede.api")
    logger.addHandler(handler)
    try:
        client.get("/health/ready")
    finally:
        logger.removeHandler(handler)
    records = [r for r in handler.records if r.getMessage() == "database_unavailable"]
    assert len(records) == 1
    assert records[0].levelno == logging.ERROR
    assert records[0].path == "/health/ready"  # type: ignore[attr-defined]
    error_text = records[0].error  # type: ignore[attr-defined]
    assert error_text == "Exception: connection reset"  # 드라이버의 원래 오류만
    assert "secret_column" not in error_text  # SQLAlchemy가 덧붙이는 SQL은 빠진다


def test_importing_the_app_puts_uvicorn_logs_on_the_json_handler() -> None:
    # uvicorn은 자기 로깅 설정을 적용한 뒤에 app.main을 import한다. import 시점의
    # setup_logging이 그 핸들러를 대신해야 uvicorn의 줄(기동·접근 로그·처리되지 않은 예외)이
    # lede.* 로그와 같은 JSON 모양으로, 한 번만 나온다.
    uvicorn_logger = logging.getLogger("uvicorn")
    # pytest(9.1+)는 propagate가 꺼진 로거에 자기 캡처 핸들러를 직접 붙인다 — 그것은 뺀다
    ours = [h for h in uvicorn_logger.handlers if not type(h).__module__.startswith("_pytest")]
    assert [getattr(h, "_lede_json", False) for h in ours] == [True]
    assert uvicorn_logger.propagate is False
    access = logging.getLogger("uvicorn.access")
    assert access.handlers == [] and access.propagate is True  # 'uvicorn'의 핸들러 하나로
