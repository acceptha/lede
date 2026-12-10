"""dead-letter API 테스트 — repo를 FakeRepo로 오버라이드해 DB 없이 검증."""

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from app.db.session import get_session
from app.deadletter.router import get_deadletter_repo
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
