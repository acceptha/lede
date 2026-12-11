"""dead-letter API 테스트 — repo를 FakeRepo로 오버라이드해 DB 없이 검증."""

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy.exc import InterfaceError, OperationalError

from app.db.session import get_session
from app.deadletter.repository import MAX_ERROR_CHARS, truncate_error
from app.deadletter.router import get_deadletter_repo
from app.llm.schema import LLMSummary
from app.main import app


class _Row:
    def __init__(self, job_type, content_id, error, attempts, id=1):
        self.id = id
        self.job_type = job_type
        self.content_id = content_id
        self.error = error
        self.attempts = attempts
        self.created_at = datetime(2026, 6, 23, tzinfo=UTC)
        self.updated_at = datetime(2026, 6, 23, tzinfo=UTC)


class FakeDeadLetterRepo:
    def __init__(self, rows):
        self._rows = rows

    async def record(self, *, job_type, content_id, error):
        self._rows.append(_Row(job_type, content_id, error, 1))
        return 1  # 기록 뒤의 attempts (Protocol 계약)

    async def list(self):
        return self._rows

    async def delete(self, dead_letter_id):
        before = len(self._rows)
        self._rows[:] = [r for r in self._rows if r.id != dead_letter_id]
        return len(self._rows) < before


class FakeSession:
    """세션 대역 — commit 호출 횟수만 센다.

    FakeDeadLetterRepo는 리스트를 바로 고치므로, 라우터가 commit을 빼먹어도 "지워진
    것처럼" 보인다. 실제 DB에서는 commit이 없으면 요청이 끝날 때 삭제가 롤백된다.
    그 차이를 잡으려면 commit 자체를 관찰해야 한다.
    """

    def __init__(self) -> None:
        self.commits = 0

    async def commit(self) -> None:
        self.commits += 1


@pytest.fixture
def session():
    return FakeSession()


@pytest.fixture
def client_with_rows(session):
    def _make(rows):
        app.dependency_overrides[get_deadletter_repo] = lambda: FakeDeadLetterRepo(rows)
        # 세션도 바꿔 끼운다. 그대로 두면 라우터가 진짜 SessionFactory 세션에 commit한다
        # (연결을 맺지 않아 조용히 통과할 뿐, 아무것도 검증하지 못한다).
        app.dependency_overrides[get_session] = lambda: session
        return TestClient(app)

    yield _make
    app.dependency_overrides.clear()


def test_list_dead_letters_returns_rows(client_with_rows):
    rows = [_Row("summarize", 7, "ollama request failed", 3)]
    resp = client_with_rows(rows).get("/dead-letters")
    assert resp.status_code == 200
    body = resp.json()
    assert len(body) == 1
    assert body[0]["job_type"] == "summarize"
    assert body[0]["content_id"] == 7
    assert body[0]["attempts"] == 3
    assert "ollama" in body[0]["error"]


def test_list_dead_letters_empty(client_with_rows):
    resp = client_with_rows([]).get("/dead-letters")
    assert resp.status_code == 200
    assert resp.json() == []


def test_release_dead_letter_removes_row(client_with_rows):
    # 행을 지우면 park가 풀린다 → 다음 실행이 그 글을 다시 시도
    rows = [_Row("summarize", 7, "bad output", 3, id=5)]
    client = client_with_rows(rows)
    assert client.delete("/dead-letters/5").status_code == 204
    assert client.get("/dead-letters").json() == []


def test_release_dead_letter_commits_exactly_once(client_with_rows, session):
    # 삭제는 commit돼야 DB에 남는다. router에서 session.commit()을 지우면 여기서 실패한다.
    client = client_with_rows([_Row("summarize", 7, "bad output", 3, id=5)])
    assert client.delete("/dead-letters/5").status_code == 204
    assert session.commits == 1


def test_release_unknown_dead_letter_is_404(client_with_rows, session):
    resp = client_with_rows([]).delete("/dead-letters/999")
    assert resp.status_code == 404
    assert resp.json() == {"detail": "dead-letter 없음"}
    assert session.commits == 0  # 지운 게 없으면 commit할 것도 없다


def test_release_does_not_touch_other_rows(client_with_rows, session):
    rows = [_Row("summarize", 7, "a", 3, id=5), _Row("summarize", 8, "b", 3, id=6)]
    client = client_with_rows(rows)
    assert client.delete("/dead-letters/5").status_code == 204
    assert [r["id"] for r in client.get("/dead-letters").json()] == [6]
    assert session.commits == 1  # 조회(GET)는 commit하지 않는다


def test_release_with_non_integer_id_is_422(client_with_rows, session):
    # 경로 인자 검증은 FastAPI가 한다 — repo에 닿기 전에 422로 끝나고 commit도 없다
    rows = [_Row("summarize", 7, "bad output", 3, id=5)]
    resp = client_with_rows(rows).delete("/dead-letters/abc")
    assert resp.status_code == 422
    assert resp.json()["detail"][0]["loc"] == ["path", "dead_letter_id"]
    assert len(rows) == 1
    assert session.commits == 0


# --- DB에 닿지 못함 → 503 (app/main.py의 database_unavailable 핸들러) ----------------


class UnreachableDbRepo:
    """DB가 내려간 상태를 흉내 낸다 — 첫 쿼리에서 연결 오류가 난다."""

    def __init__(self, error: Exception) -> None:
        self._error = error

    async def list(self):
        raise self._error

    async def delete(self, dead_letter_id):
        raise self._error


@pytest.mark.parametrize(
    "error",
    [
        OperationalError("SELECT 1", {}, Exception("connection lost db-internal:5432")),
        InterfaceError("SELECT 1", {}, Exception("connection is closed db-internal:5432")),
        ConnectionRefusedError("connect call failed db-internal:5432"),
        TimeoutError("connect timed out db-internal:5432"),
    ],
    ids=lambda e: type(e).__name__,
)
@pytest.mark.parametrize("method,path", [("GET", "/dead-letters"), ("DELETE", "/dead-letters/5")])
def test_unreachable_database_is_503_without_details(session, method, path, error):
    # 전에는 원인 없는 500이었다. 본문에는 호스트·SQL 없이 고정 문구만 나간다.
    app.dependency_overrides[get_deadletter_repo] = lambda: UnreachableDbRepo(error)
    app.dependency_overrides[get_session] = lambda: session
    try:
        resp = TestClient(app).request(method, path)
    finally:
        app.dependency_overrides.clear()
    assert resp.status_code == 503
    assert resp.json() == {"detail": "database unavailable"}
    assert "db-internal" not in resp.text
    assert session.commits == 0


# --- 저장하는 오류 문구의 길이 상한 ----------------------------------------------


def test_short_error_is_stored_as_is():
    assert truncate_error("invalid structured output: boom") == "invalid structured output: boom"
    assert truncate_error("x" * MAX_ERROR_CHARS) == "x" * MAX_ERROR_CHARS  # 경계: 딱 맞으면 그대로


def test_long_error_is_cut_to_the_limit_and_marked():
    # 원소 2,000개짜리 잘못된 배열의 ValidationError는 735 KB였다 — 그대로 저장되면
    # GET /dead-letters 응답에 통째로 실린다
    stored = truncate_error("e" * 735_000)
    assert len(stored) == MAX_ERROR_CHARS
    assert stored.startswith("e" * 100)  # 앞부분(무엇이 틀렸는지)이 남는다
    assert stored.endswith("(잘림)")  # 잘렸다는 사실이 보인다


def test_real_validation_error_for_a_huge_wrong_typed_array_is_bounded():
    with pytest.raises(ValidationError) as excinfo:
        LLMSummary.model_validate({"summary_lines": [1] * 2000, "keywords": ["k"]})
    message = f"invalid structured output: {excinfo.value}"
    assert len(message) > 100_000  # 전제: 자르지 않으면 이만큼 크다
    stored = truncate_error(message)
    assert len(stored) == MAX_ERROR_CHARS
    assert "summary_lines" in stored


def test_nul_is_removed_from_the_stored_error():
    # text 컬럼은 NUL을 받지 못한다 — 오류 문구에 섞이면 실패를 기록하는 문이 실패한다
    assert truncate_error("bad \x00 byte") == "bad  byte"
