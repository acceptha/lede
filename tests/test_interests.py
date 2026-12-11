"""관심사 API 테스트 — repo를 FakeRepo로 오버라이드해 DB 없이 검증.

등록 시 정규화(DESIGN §5 적용 정책 1)와 중복 제거가 일어나는지, 조회·삭제가 동작하는지 확인.
실제 repo(SqlInterestRepository)는 tests/integration/test_db_interests.py가 실 DB로 검증한다.
"""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import InterfaceError, OperationalError

from app.config import Settings, get_settings
from app.db.session import get_session
from app.interests.repository import SeedUserMissingError
from app.interests.router import get_interest_repo
from app.interests.schema import MAX_KEYWORDS_PER_REQUEST
from app.main import app


class FakeInterestRepo:
    def __init__(self) -> None:
        self._kw: set[str] = set()

    async def add(self, keywords: list[str]) -> None:
        self._kw.update(keywords)

    async def list(self) -> list[str]:
        return sorted(self._kw)

    async def remove(self, keyword: str) -> None:
        self._kw.discard(keyword)


class FakeSession:
    """세션 대역 — commit 호출 횟수만 센다 (tests/test_deadletter.py와 같은 이유).

    FakeInterestRepo는 set을 바로 고치므로, 라우터가 commit을 빼먹어도 "저장된 것처럼"
    보인다. 실제 DB에서는 commit이 없으면 요청이 끝날 때 롤백된다. repo가 commit하지
    않게 된 지금은 라우터의 commit이 유일한 commit이라, 그 호출 자체를 관찰해야 한다.
    """

    def __init__(self, seed_user_id: int | None = None) -> None:
        self.commits = 0
        self._seed_user_id = seed_user_id

    async def commit(self) -> None:
        self.commits += 1

    async def scalar(self, statement: object) -> int | None:
        # find_seed_user_id가 부르는 유일한 조회 — seed 유저 id(없으면 None)를 돌려준다.
        return self._seed_user_id


@pytest.fixture
def session():
    return FakeSession()


@pytest.fixture
def client(session):
    fake = FakeInterestRepo()
    app.dependency_overrides[get_interest_repo] = lambda: fake
    # 세션도 바꿔 끼운다. 그대로 두면 라우터가 진짜 SessionFactory 세션에 commit한다
    # (연결을 맺지 않아 조용히 통과할 뿐, 아무것도 검증하지 못한다).
    app.dependency_overrides[get_session] = lambda: session
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_register_normalizes_and_dedupes(client):
    resp = client.post("/interests", json={"keywords": ["Docker", "도커", "Python"]})
    assert resp.status_code == 200
    # Docker + 도커 → docker 하나로 합쳐짐
    assert resp.json()["keywords"] == ["docker", "python"]


def test_list_after_register(client):
    client.post("/interests", json={"keywords": ["AWS Lambda"]})
    resp = client.get("/interests")
    assert resp.json()["keywords"] == ["aws lambda"]


def test_remove_normalizes_keyword(client):
    client.post("/interests", json={"keywords": ["go", "rust"]})
    resp = client.delete("/interests/Go")  # 대문자 → 정규화 → go 삭제
    assert resp.status_code == 200
    assert "go" not in resp.json()["keywords"]
    assert "rust" in resp.json()["keywords"]


def test_empty_keywords_rejected(client):
    resp = client.post("/interests", json={"keywords": []})
    assert resp.status_code == 422  # min_length=1 검증
    # 422 본문은 FastAPI 기본 형태 — 어느 필드가 틀렸는지 loc으로 알려 준다
    assert resp.json()["detail"][0]["loc"] == ["body", "keywords"]


def test_missing_body_field_rejected(client):
    resp = client.post("/interests", json={})
    assert resp.status_code == 422
    assert resp.json()["detail"][0]["loc"] == ["body", "keywords"]


def test_whitespace_only_keyword_rejected(client, session):
    # 공백뿐인 키워드는 정규화하면 빈 값이다 — 등록하지 않고 422로 알린다.
    resp = client.post("/interests", json={"keywords": ["   "]})
    assert resp.status_code == 422
    assert resp.json()["detail"][0]["loc"] == ["body", "keywords", 0]
    assert session.commits == 0


def test_keywords_all_empty_after_normalization_rejected(client, session):
    # \x1f(제어문자)는 pydantic의 strip은 통과하지만 정규화(str.split)는 공백으로 본다.
    # 정규화하고 나면 등록할 키워드가 0개 → 빈 목록과 같은 422.
    resp = client.post("/interests", json={"keywords": ["\x1f"]})
    assert resp.status_code == 422
    assert resp.json()["detail"][0]["loc"] == ["body", "keywords"]
    assert session.commits == 0


def test_empty_after_normalization_is_dropped_when_others_remain(client):
    # 남는 키워드가 하나라도 있으면 빈 값만 버리고 등록한다.
    resp = client.post("/interests", json={"keywords": ["\x1f", "Python"]})
    assert resp.status_code == 200
    assert resp.json()["keywords"] == ["python"]


def test_too_long_keyword_rejected(client):
    # user_interests.keyword는 String(100) — DB 오류(500)가 아니라 422여야 한다.
    resp = client.post("/interests", json={"keywords": ["a" * 101]})
    assert resp.status_code == 422
    assert resp.json()["detail"][0]["loc"] == ["body", "keywords", 0]


def test_remove_unknown_keyword_is_idempotent_200(client):
    # 관심사는 집합이다 — 없는 키워드 삭제도 "없는 상태"가 달성됐으므로 200 + 현재 목록.
    # (dead-letter DELETE의 404와 다른 것은 의도 — app/interests/router.py 주석 참고)
    client.post("/interests", json={"keywords": ["rust"]})
    resp = client.delete("/interests/go")
    assert resp.status_code == 200
    assert resp.json()["keywords"] == ["rust"]


def test_remove_applies_alias_mapping(client):
    # 경로 인자에도 등록과 같은 정규화가 걸린다 — 별칭(도커)으로 지워도 docker가 지워진다.
    client.post("/interests", json={"keywords": ["docker"]})
    resp = client.delete("/interests/도커")
    assert resp.json()["keywords"] == []


def test_remove_blank_keyword_is_noop_200(client):
    # 경로 인자는 길이를 검사하지 않는다(멱등 삭제) — 빈 값이 되어도 지울 게 없을 뿐이다.
    client.post("/interests", json={"keywords": ["rust"]})
    resp = client.delete("/interests/%20")
    assert resp.status_code == 200
    assert resp.json()["keywords"] == ["rust"]


# --- `/`가 든 키워드 삭제 --------------------------------------------------------


@pytest.mark.parametrize(
    ("registered", "stored", "delete_path"),
    [
        ("CI/CD", "ci/cd", "/interests/ci/cd"),
        ("CI/CD", "ci/cd", "/interests/ci%2Fcd"),  # 인코딩해서 보내도 같은 라우트에 닿는다
        ("CI/CD", "ci/cd", "/interests/CI/CD"),  # 경로 인자에도 정규화가 걸린다
        ("tcp/ip", "tcp/ip", "/interests/tcp/ip"),
        ("tcp/ip", "tcp/ip", "/interests/TCP%2FIP"),
        ("a/b/c", "a/b/c", "/interests/a/b/c"),  # 슬래시가 여러 개여도
    ],
)
def test_keyword_with_slash_can_be_removed(client, registered, stored, delete_path):
    # 예전에는 등록은 되는데(`ci/cd` 저장) DELETE가 라우트에 닿지 못해 404였다
    created = client.post("/interests", json={"keywords": [registered, "rust"]})
    assert created.json()["keywords"] == sorted([stored, "rust"])
    resp = client.delete(delete_path)
    assert resp.status_code == 200
    assert resp.json()["keywords"] == ["rust"]


def test_remove_reaches_rows_stored_under_older_rules(client):
    # 정규화 규칙이 바뀌기 전에 저장된 행(전각, 별칭 추가 전의 raw 형태)은 canonical과 다르다.
    # 목록에 보이는 그 표기로 DELETE하면 지워져야 한다 — 아니면 API로는 지울 길이 없다.
    repo = app.dependency_overrides[get_interest_repo]()
    repo._kw.update(["ｄｏｃｋｅｒ", "aws 람다", "rust"])  # API를 거치지 않고 옛 형태를 직접 심는다
    assert client.delete("/interests/ｄｏｃｋｅｒ").json()["keywords"] == ["aws 람다", "rust"]
    assert client.delete("/interests/aws 람다").json()["keywords"] == ["rust"]


# --- 유니코드 형태 (app/keywords.py와 같은 함수) -----------------------------------


def test_register_folds_unicode_forms(client):
    nfd = "".join(chr(c) for c in (0x1100, 0x1173, 0x11B7, 0x1105, 0x1175))  # "금리"의 NFD
    resp = client.post("/interests", json={"keywords": ["Ｄｏｃｋｅｒ", nfd, "\u200bPython"]})
    assert resp.status_code == 200
    assert resp.json()["keywords"] == ["docker", "python", "금리"]


@pytest.mark.parametrize("invisible", ["\u200b", "\ufeff", "\u200b\u200c\u200d"])
def test_zero_width_only_keyword_rejected(client, session, invisible):
    # 예전에는 200으로 보이지 않는 관심사가 등록됐다
    resp = client.post("/interests", json={"keywords": [invisible]})
    assert resp.status_code == 422
    assert session.commits == 0


def test_keyword_too_long_after_normalization_rejected(client, session):
    # `㈜` 한 글자는 NFKC로 `(주)` 세 글자가 된다 — 입력은 100자 이내여도 저장 형태는 넘는다.
    # 컬럼(String(100))에 닿기 전에 422로 막아야 500이 되지 않는다.
    resp = client.post("/interests", json={"keywords": ["㈜" * 40]})
    assert resp.status_code == 422
    assert session.commits == 0


# --- 요청당 키워드 수 상한 --------------------------------------------------------


def test_fifty_keywords_are_accepted(client):
    keywords = [f"k{i}" for i in range(MAX_KEYWORDS_PER_REQUEST)]
    resp = client.post("/interests", json={"keywords": keywords})
    assert resp.status_code == 200
    assert len(resp.json()["keywords"]) == MAX_KEYWORDS_PER_REQUEST == 50


@pytest.mark.parametrize("count", [51, 5000])
def test_too_many_keywords_rejected(client, session, count):
    resp = client.post("/interests", json={"keywords": [f"k{i}" for i in range(count)]})
    assert resp.status_code == 422
    assert resp.json()["detail"][0]["loc"] == ["body", "keywords"]
    assert session.commits == 0


# --- commit 소유: repo가 아니라 router ---------------------------------------------


def test_register_commits_exactly_once(client, session):
    # router에서 session.commit()을 지우면 여기서 실패한다. 키워드가 여러 개여도 한 번 —
    # 한 요청의 등록은 한 트랜잭션이다.
    assert client.post("/interests", json={"keywords": ["go", "rust"]}).status_code == 200
    assert session.commits == 1


def test_remove_commits_exactly_once(client, session):
    client.post("/interests", json={"keywords": ["go"]})
    assert client.delete("/interests/go").status_code == 200
    assert session.commits == 2  # 등록 1 + 삭제 1


def test_list_does_not_commit(client, session):
    assert client.get("/interests").status_code == 200
    assert session.commits == 0  # 조회는 쓸 것이 없다


def test_rejected_request_does_not_commit(client, session):
    # 검증에서 끝난 요청은 핸들러에 닿지 않는다 — repo도 commit도 없다
    assert client.post("/interests", json={"keywords": []}).status_code == 422
    assert session.commits == 0


# --- seed 유저 없음 → 503 (app/main.py의 예외 핸들러) ---------------------------


class SeedlessInterestRepo:
    """seed 유저가 없는 DB를 흉내 낸다 — 실제 repo는 모든 메서드에서 이 예외를 던진다."""

    _MESSAGE = "seed user 없음: me@example.com (`python -m app.seed` 실행)"

    async def add(self, keywords: list[str]) -> None:
        raise SeedUserMissingError(self._MESSAGE)

    async def list(self) -> list[str]:
        raise SeedUserMissingError(self._MESSAGE)

    async def remove(self, keyword: str) -> None:
        raise SeedUserMissingError(self._MESSAGE)


@pytest.fixture
def seedless_client(session):
    app.dependency_overrides[get_interest_repo] = lambda: SeedlessInterestRepo()
    app.dependency_overrides[get_session] = lambda: session
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("GET", "/interests", None),
        ("POST", "/interests", {"keywords": ["python"]}),
        ("DELETE", "/interests/python", None),
    ],
)
def test_seed_user_missing_is_503_with_cause(seedless_client, method, path, body):
    # 부트스트랩(seed)이 안 돈 상태는 요청 잘못(4xx)도 코드 버그(500)도 아니다.
    # "지금은 준비가 안 됐다"는 503 + 무엇을 하면 되는지가 본문에 실려야 한다.
    # TestClient는 처리되지 않은 예외를 그대로 다시 던지므로, 핸들러 등록이 빠지면
    # 이 테스트는 503 비교까지 가지 못하고 SeedUserMissingError로 실패한다.
    resp = seedless_client.request(method, path, json=body)
    assert resp.status_code == 503
    assert resp.json() == {"detail": SeedlessInterestRepo._MESSAGE}


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("GET", "/interests", None),
        ("POST", "/interests", {"keywords": ["python"]}),
        ("DELETE", "/interests/python", None),
    ],
)
def test_seed_user_dependency_maps_missing_user_to_503(method, path, body):
    # 위 테스트는 repo를 통째로 바꿔 끼우므로 실제 조회 경로(get_seed_user_id 의존성)를
    # 지나지 않는다. 여기서는 repo를 그대로 두고 세션과 설정만 바꿔, "설정의 이메일로
    # 찾는다 → 없으면 503"이 진짜 의존성에서 일어나는지 본다.
    session = FakeSession(seed_user_id=None)
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[get_settings] = lambda: Settings(seed_user_email="nobody@x.com")
    try:
        resp = TestClient(app).request(method, path, json=body)
    finally:
        app.dependency_overrides.clear()
    assert resp.status_code == 503
    # 오버라이드한 설정의 이메일이 본문에 실린다 = 설정이 의존성으로 주입됐다
    assert resp.json() == {"detail": "seed user 없음: nobody@x.com (`python -m app.seed` 실행)"}
    assert session.commits == 0  # 유저를 못 찾았으면 쓴 것도 없다


# --- DB에 닿지 못함 → 503 (app/main.py의 database_unavailable 핸들러) ----------------


class UnreachableDbRepo:
    """DB가 내려간 상태를 흉내 낸다 — 어느 메서드든 첫 쿼리에서 연결 오류가 난다."""

    def __init__(self, error: Exception) -> None:
        self._error = error

    async def add(self, keywords: list[str]) -> None:
        raise self._error

    async def list(self) -> list[str]:
        raise self._error

    async def remove(self, keyword: str) -> None:
        raise self._error


# 예외 메시지에 넣는 표식 — 응답 본문에 보이면 접속 정보가 샌 것이다.
_DB_SECRET = "lede:pw@db-internal:5432"

_DB_DOWN_ERRORS = [
    OperationalError("SELECT 1", {}, Exception(f"connection lost {_DB_SECRET}")),
    InterfaceError("SELECT 1", {}, Exception(f"connection is closed {_DB_SECRET}")),
    ConnectionRefusedError(f"connect call failed {_DB_SECRET}"),
    TimeoutError(f"connect timed out {_DB_SECRET}"),
]


@pytest.mark.parametrize("error", _DB_DOWN_ERRORS, ids=lambda e: type(e).__name__)
@pytest.mark.parametrize(
    "method,path,body",
    [
        ("GET", "/interests", None),
        ("POST", "/interests", {"keywords": ["python"]}),
        ("DELETE", "/interests/python", None),
    ],
)
def test_unreachable_database_is_503_without_details(session, method, path, body, error):
    # 전에는 원인 없는 500 "Internal Server Error"였다. DB가 내려간 것은 코드 버그가 아니라
    # "지금은 안 된다"이므로 503이고, 본문에는 접속 정보·SQL 없이 고정 문구만 나간다.
    app.dependency_overrides[get_interest_repo] = lambda: UnreachableDbRepo(error)
    app.dependency_overrides[get_session] = lambda: session
    try:
        resp = TestClient(app).request(method, path, json=body)
    finally:
        app.dependency_overrides.clear()
    assert resp.status_code == 503
    assert resp.json() == {"detail": "database unavailable"}
    assert _DB_SECRET not in resp.text
    assert session.commits == 0
