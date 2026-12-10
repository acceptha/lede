"""관심사 API 테스트 — repo를 FakeRepo로 오버라이드해 DB 없이 검증.

등록 시 정규화(DESIGN §5 적용 정책 1)와 중복 제거가 일어나는지, 조회·삭제가 동작하는지 확인.
"""

import pytest
from fastapi.testclient import TestClient

from app.interests.repository import SeedUserMissingError
from app.interests.router import get_interest_repo
from app.main import app


class FakeInterestRepo:
    def __init__(self) -> None:
        self._kw: set[str] = set()

    async def add(self, keywords: list[str]) -> None:
        self._kw.update(keywords)

    async def list(self) -> list[str]:
        return sorted(self._kw)

    async def remove(self, keyword: str) -> bool:
        if keyword in self._kw:
            self._kw.discard(keyword)
            return True
        return False


@pytest.fixture
def client():
    fake = FakeInterestRepo()
    app.dependency_overrides[get_interest_repo] = lambda: fake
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


# --- seed 유저 없음 → 503 (app/main.py의 예외 핸들러) ---------------------------


class SeedlessInterestRepo:
    """seed 유저가 없는 DB를 흉내 낸다 — 실제 repo는 모든 메서드에서 이 예외를 던진다."""

    _MESSAGE = "seed user 없음: me@example.com (`python -m app.seed` 실행)"

    async def add(self, keywords: list[str]) -> None:
        raise SeedUserMissingError(self._MESSAGE)

    async def list(self) -> list[str]:
        raise SeedUserMissingError(self._MESSAGE)

    async def remove(self, keyword: str) -> bool:
        raise SeedUserMissingError(self._MESSAGE)


@pytest.fixture
def seedless_client():
    app.dependency_overrides[get_interest_repo] = lambda: SeedlessInterestRepo()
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
