"""테스트 공통 설정 — 안전장치와 통합 테스트용 DB 픽스처.

이 파일이 하는 일:
1. provider 환경변수를 `fake`로 고정한다 (로컬 `.env`가 ollama여도 실호출 0회).
2. 테스트 중 외부 호스트로 나가는 연결을 막는다.
3. TEST_DATABASE_URL이 `_test`로 끝나는 DB가 아니면 실행을 중단한다 (TRUNCATE 사고 방지).
4. tests/integration/ 아래 테스트에 `integration` 마커를 자동으로 붙인다.
5. 통합 테스트용 스키마를 세션당 한 번 Alembic으로 만들고, 테스트마다 TRUNCATE만 한다.

TEST_DATABASE_URL이 없으면 통합 테스트는 skip한다. 단 CI에서는 skip이 아니라 실패다 —
skip은 종료 코드 0이라, 설정이 빠진 채로 통합 테스트 0건이 "통과"로 보이기 때문이다.
"""

import asyncio
import logging
import os
import socket
import subprocess
import sys
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

# provider는 반드시 fake — app 모듈을 import하기 "전에" 고정해야 한다.
# app.worker·app.main은 import 시점에 get_settings()를 읽고, Settings는 `.env`도 읽는다.
# 환경변수는 `.env`보다 우선하므로 여기서 덮어쓰면 `.env`나 셸에 ollama가 있어도 무시된다.
# 테스트가 Settings(llm_provider="ollama")처럼 직접 넘기는 값은 환경변수보다 우선하므로
# 다른 값을 일부러 만드는 테스트에는 영향이 없다.
for _name in ("LLM_PROVIDER", "EMBEDDING_PROVIDER", "EMAIL_PROVIDER"):
    os.environ[_name] = "fake"

import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402
from sqlalchemy.ext.asyncio import (  # noqa: E402
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool  # noqa: E402

from app.db import models  # noqa: E402, F401  (테이블 등록)
from app.db.base import Base  # noqa: E402

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")
# GitHub Actions 등 CI는 CI=true를 넣어 준다.
IN_CI = os.getenv("CI", "").lower() not in ("", "0", "false")

REPO_ROOT = Path(__file__).resolve().parent.parent
INTEGRATION_DIR = Path(__file__).resolve().parent / "integration"


# --- 1. 테스트 DB 보호 -------------------------------------------------------------


def pytest_configure(config: pytest.Config) -> None:
    """DB 이름이 `_test`로 끝나지 않으면 아무것도 건드리기 전에 실행을 중단한다.

    db_session은 매 테스트마다 전 테이블을 TRUNCATE한다. TEST_DATABASE_URL에 개발 DB
    (`lede`)를 실수로 넣으면 데이터가 전부 사라지므로, 접속하기 전에 이름으로 막는다.
    skip이 아니라 중단인 이유: skip은 "통과"처럼 보여 잘못된 설정을 알아채기 어렵다.
    """
    if not TEST_DATABASE_URL:
        return
    database = make_url(TEST_DATABASE_URL).database or ""
    if not database.endswith("_test"):
        pytest.exit(
            f"TEST_DATABASE_URL의 DB 이름이 '{database}'입니다. 통합 테스트는 매 테스트마다 "
            "전 테이블을 TRUNCATE하므로 이름이 '_test'로 끝나는 DB만 허용합니다 "
            "(예: lede_test). 만드는 법은 README '테스트' 절 참고.",
            returncode=2,
        )


# --- 2. 마커 ----------------------------------------------------------------------


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """tests/integration/ 아래 테스트에 `integration` 마커를 경로 기준으로 붙인다.

    파일마다 `pytestmark`를 적는 방식은 새 파일에서 빠뜨리기 쉽다. 빠뜨리면 그 테스트는
    `-m "not integration"`(단위 테스트 실행)에 섞여 들어가 DB 없이 깨진다.
    tryfirst인 이유: `-m` 선택이 이 마커를 보고 걸러내므로 그보다 먼저 붙어 있어야 한다.
    이미 pytestmark가 있는 파일은 마커가 두 번 붙지만 동작은 같다.
    """
    for item in items:
        if INTEGRATION_DIR in item.path.parents:
            item.add_marker(pytest.mark.integration)


def pytest_runtest_setup(item: pytest.Item) -> None:
    """TEST_DATABASE_URL이 없을 때: 로컬은 skip, CI는 실패."""
    if TEST_DATABASE_URL or "integration" not in item.keywords:
        return
    if IN_CI:
        # CI에서 skip하면 통합 테스트가 0건 실행돼도 종료 코드 0(초록불)이 된다.
        pytest.fail("CI인데 TEST_DATABASE_URL이 없습니다 — 통합 테스트를 건너뛸 수 없습니다.")
    pytest.skip("TEST_DATABASE_URL 미설정 — 통합 테스트 skip")


# --- 3. 외부 네트워크 차단 ---------------------------------------------------------


def _allowed_hosts() -> set[str]:
    hosts = {"localhost", "127.0.0.1", "::1"}
    if TEST_DATABASE_URL:
        # 테스트 DB가 다른 호스트(예: 컨테이너 이름 postgres)에 있어도 접속은 돼야 한다.
        host = make_url(TEST_DATABASE_URL).host
        if host:
            hosts.add(host)
    return hosts


@pytest.fixture(autouse=True)
def _lede_logs_reach_caplog(monkeypatch: pytest.MonkeyPatch) -> None:
    """caplog이 lede.* 로그를 실행 순서와 무관하게 받게 한다.

    setup_logging(app.main·워커 기동)이 'lede' 로거의 propagate를 끈다. caplog은 루트
    로거에서 받으므로, 앞선 테스트가 앱을 한 번 띄우면 그 뒤 테스트의 caplog이 비어
    혼자 돌릴 때만 통과하는 테스트가 생긴다. 테스트 동안만 propagate를 켠다.
    """
    monkeypatch.setattr(logging.getLogger("lede"), "propagate", True)


@pytest.fixture(autouse=True)
def _block_external_network(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """로컬이 아닌 호스트로 나가는 연결을 테스트 실패로 만든다.

    "pytest 중 실제 LLM 호출 0회"(CLAUDE.md 절대 규칙 1)를 규칙이 아니라 장치로 지킨다.
    httpx.MockTransport·ASGITransport는 소켓을 열지 않으므로 영향이 없다.

    막는 지점이 셋인 이유 — 연결 경로가 플랫폼마다 다르다:
    - getaddrinfo: 호스트 이름(api.anthropic.com 등)은 어느 플랫폼이든 여기를 지난다.
    - socket.connect: IP를 직접 쓴 연결 (Linux·macOS의 asyncio, 동기 코드).
    - IocpProactor.connect: Windows의 asyncio는 socket.connect를 거치지 않는다.

    한계: localhost는 허용이라 로컬 Ollama(localhost:11434) 호출은 막지 못한다.
    그쪽은 위의 provider 환경변수 고정이 막는다.

    예외를 던지는 것만으로는 부족하다 — 파이프라인이 예외를 잡아 재시도·실패 격리로
    처리하면 테스트는 그대로 통과한다. 그래서 시도를 기록해 두고 끝에서 실패시킨다.
    """
    allowed = _allowed_hosts()
    attempts: list[str] = []

    def check(host: object) -> None:
        if isinstance(host, bytes):
            host = host.decode("ascii", "replace")
        # 빈 호스트(None, "")는 bind용 조회라 통과시킨다.
        if isinstance(host, str) and host and host not in allowed:
            attempts.append(host)
            raise RuntimeError(f"테스트 중 외부 네트워크 연결 시도: {host}")

    def check_address(address: object) -> None:
        # AF_INET/AF_INET6 주소는 (host, port, ...) 튜플. 유닉스 소켓(str 경로)은 로컬이다.
        if isinstance(address, tuple) and address:
            check(address[0])

    real_getaddrinfo = socket.getaddrinfo
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def guarded_getaddrinfo(host, *args, **kwargs):  # type: ignore[no-untyped-def]
        check(host)
        return real_getaddrinfo(host, *args, **kwargs)

    def guarded_connect(self, address):  # type: ignore[no-untyped-def]
        check_address(address)
        return real_connect(self, address)

    def guarded_connect_ex(self, address):  # type: ignore[no-untyped-def]
        check_address(address)
        return real_connect_ex(self, address)

    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)

    if sys.platform == "win32":
        from asyncio import windows_events

        real_iocp_connect = windows_events.IocpProactor.connect

        def guarded_iocp_connect(self, conn, address):  # type: ignore[no-untyped-def]
            check_address(address)
            return real_iocp_connect(self, conn, address)

        monkeypatch.setattr(windows_events.IocpProactor, "connect", guarded_iocp_connect)

    yield

    if attempts:
        pytest.fail(f"테스트 중 외부 네트워크 연결 시도: {sorted(set(attempts))}")


# --- 4. 통합 테스트용 DB -----------------------------------------------------------


async def _drop_schema_built_without_alembic(url: str) -> None:
    """예전 방식(create_all)으로 만들어진 스키마면 비운다.

    테이블은 있는데 alembic_version이 없으면 Alembic은 빈 DB로 보고 첫 마이그레이션부터
    실행하다가 "relation already exists"로 실패한다. DB 이름이 `_test`임은
    pytest_configure가 이미 확인했으므로 스키마를 통째로 지워도 안전하다.
    """
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.begin() as conn:
            has_version = await conn.scalar(text("SELECT to_regclass('public.alembic_version')"))
            table_count = await conn.scalar(
                text("SELECT count(*) FROM pg_tables WHERE schemaname = 'public'")
            )
            if has_version is None and table_count:
                await conn.execute(text("DROP SCHEMA public CASCADE"))
                await conn.execute(text("CREATE SCHEMA public"))
    finally:
        await engine.dispose()


@pytest.fixture(scope="session")
def db_engine() -> Iterator[AsyncEngine]:
    """세션당 한 번: 마이그레이션으로 스키마를 만들고 엔진을 하나 만든다.

    스키마를 create_all이 아니라 `alembic upgrade head`로 만드는 이유: create_all은 모델만
    보므로 마이그레이션이 깨졌거나 모델과 어긋나도 테스트가 통과한다. 운영 DB를 만드는
    것은 마이그레이션이니 테스트도 같은 길로 만든다. 이미 head면 아무 일도 하지 않는다.

    별도 프로세스로 돌리는 이유: alembic/env.py가 (1) asyncio.run()을 호출하고
    (2) 로깅 설정을 통째로 바꾼다(fileConfig). 같은 프로세스에서 부르면 테스트의
    이벤트 루프·로그 캡처와 부딪힌다. env.py는 DATABASE_URL을 읽으므로 그것만 넘긴다.

    동기 픽스처 + NullPool인 이유: pytest-asyncio는 테스트마다 이벤트 루프를 새로 만드는데,
    asyncpg 연결은 만들어진 루프에서만 쓸 수 있다. 풀에 연결을 남겨 두면 다음 테스트가
    죽은 루프의 연결을 받는다. NullPool은 연결을 재사용하지 않으므로 엔진 객체는 세션
    내내 하나로 두고도 루프 설정을 건드리지 않아도 된다. 대가는 테스트마다 새 연결 1번
    (로컬 기준 수 ms) — 예전처럼 매번 CREATE EXTENSION·create_all을 돌리는 것보다 훨씬 싸다.
    """
    assert TEST_DATABASE_URL is not None  # 없으면 pytest_runtest_setup에서 이미 skip/fail
    asyncio.run(_drop_schema_built_without_alembic(TEST_DATABASE_URL))

    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=REPO_ROOT,
        env={**os.environ, "DATABASE_URL": TEST_DATABASE_URL},
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        pytest.exit(f"alembic upgrade head 실패:\n{result.stderr[-2000:]}", returncode=2)

    engine = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool)
    yield engine
    # NullPool이라 닫을 연결이 남아 있지 않다 — dispose 불필요.


@pytest_asyncio.fixture
async def db_session(db_engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    """테스트마다 전 테이블을 비우고 세션 하나를 준다 (격리)."""
    tables = ", ".join(t.name for t in reversed(Base.metadata.sorted_tables))
    async with db_engine.begin() as conn:
        await conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))

    maker = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as session:
        yield session
