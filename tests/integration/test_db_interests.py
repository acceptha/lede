"""실 DB 통합 테스트 — SqlInterestRepository (관심사 등록·삭제·조회).

API 테스트(tests/test_interests.py)는 FakeRepo를 쓰므로 진짜 SQL은 한 줄도 실행하지 않는다.
ON CONFLICT가 걸리는 제약 이름, 유저별 격리, 정렬, 그리고 "repo는 commit하지 않는다"는
규칙은 실제 Postgres에서만 확인할 수 있다.
"""

import pytest
from sqlalchemy import func, select

from app.db.models import User, UserInterest
from app.interests.repository import (
    SeedUserMissingError,
    SqlInterestRepository,
    find_seed_user_id,
)

pytestmark = pytest.mark.integration


async def _create_user(session, email: str = "me@x.com") -> int:
    user = User(email=email, nickname="seed")
    session.add(user)
    await session.commit()
    return user.id


async def _committed_keywords(verify_session, user_id: int) -> list[str]:
    """다른 커넥션에서 보이는(=커밋된) 키워드."""
    rows = await verify_session.scalars(
        select(UserInterest.keyword)
        .where(UserInterest.user_id == user_id)
        .order_by(UserInterest.keyword)
    )
    return list(rows)


async def test_add_is_visible_to_others_only_after_caller_commits(db_session, verify_session):
    """repo는 commit하지 않는다 — 트랜잭션은 호출부(router) 소유.

    같은 세션으로 다시 읽으면 commit 전에도 보이므로, 별도 커넥션(verify_session)으로 본다.
    repo에 commit을 되돌려 넣으면 첫 단언이 실패한다.
    """
    uid = await _create_user(db_session)
    repo = SqlInterestRepository(db_session, uid)

    await repo.add(["python", "docker"])
    assert await _committed_keywords(verify_session, uid) == []  # 아직 커밋 전

    await db_session.commit()
    assert await _committed_keywords(verify_session, uid) == ["docker", "python"]


async def test_duplicate_add_is_idempotent(db_session, verify_session):
    """(user_id, keyword) UNIQUE + ON CONFLICT DO NOTHING — 두 번 등록해도 행은 하나.

    제약 이름(uq_user_keyword)이 마이그레이션과 어긋나면 여기서 SQL 오류로 드러난다.
    """
    uid = await _create_user(db_session)
    repo = SqlInterestRepository(db_session, uid)

    await repo.add(["python"])
    await db_session.commit()
    await repo.add(["python", "rust"])  # python은 이미 있음 → 오류 없이 건너뛴다
    await db_session.commit()

    assert await repo.list() == ["python", "rust"]
    count = await verify_session.scalar(
        select(func.count()).select_from(UserInterest).where(UserInterest.user_id == uid)
    )
    assert count == 2


async def test_duplicate_within_one_call_is_idempotent(db_session):
    # 스키마가 중복을 먼저 걸러 주지만, repo만 따로 써도(예: 스크립트) 깨지지 않아야 한다.
    uid = await _create_user(db_session)
    repo = SqlInterestRepository(db_session, uid)

    await repo.add(["go", "go"])
    await db_session.commit()

    assert await repo.list() == ["go"]


async def test_remove_deletes_only_that_keyword(db_session, verify_session):
    uid = await _create_user(db_session)
    repo = SqlInterestRepository(db_session, uid)
    await repo.add(["go", "rust"])
    await db_session.commit()

    await repo.remove("go")
    assert await _committed_keywords(verify_session, uid) == ["go", "rust"]  # 커밋 전

    await db_session.commit()
    assert await _committed_keywords(verify_session, uid) == ["rust"]


async def test_remove_unknown_keyword_is_noop(db_session):
    # 삭제 API가 멱등인 근거 — 없는 키워드를 지워도 오류 없이 그대로다.
    uid = await _create_user(db_session)
    repo = SqlInterestRepository(db_session, uid)
    await repo.add(["rust"])
    await db_session.commit()

    await repo.remove("go")
    await db_session.commit()

    assert await repo.list() == ["rust"]


async def test_list_is_sorted_by_keyword(db_session):
    # 넣은 순서가 아니라 키워드 순 — 응답 순서가 호출마다 흔들리지 않게 한다.
    uid = await _create_user(db_session)
    repo = SqlInterestRepository(db_session, uid)
    await repo.add(["rust", "aws lambda", "docker"])
    await db_session.commit()

    assert await repo.list() == ["aws lambda", "docker", "rust"]


async def test_repository_is_scoped_to_its_user(db_session):
    # 스키마는 멀티유저다(DESIGN §3-2). 같은 키워드를 두 유저가 가질 수 있고,
    # 한쪽의 조회·삭제가 다른 쪽에 닿지 않아야 한다.
    mine = await _create_user(db_session, "me@x.com")
    other = await _create_user(db_session, "other@x.com")
    my_repo = SqlInterestRepository(db_session, mine)
    other_repo = SqlInterestRepository(db_session, other)
    await my_repo.add(["python"])
    await other_repo.add(["python", "go"])
    await db_session.commit()

    await my_repo.remove("python")
    await db_session.commit()

    assert await my_repo.list() == []
    assert await other_repo.list() == ["go", "python"]


async def test_find_seed_user_id_returns_id_or_raises(db_session):
    uid = await _create_user(db_session, "me@x.com")

    assert await find_seed_user_id(db_session, "me@x.com") == uid
    # 메시지에 이메일과 해결 방법이 실린다 — 503 응답 본문이 된다(app/main.py)
    with pytest.raises(SeedUserMissingError, match="nobody@x.com"):
        await find_seed_user_id(db_session, "nobody@x.com")
