"""실 DB 통합 테스트 — seed는 몇 번을 실행해도 결과가 같다 (CLAUDE.md 절대 규칙 2).

seed는 `docker compose up` 때마다 migrate 단계에서 실행된다. 두 번째 실행부터 행이
늘어나면 같은 피드를 두 번 긁고, seed 유저가 둘이 된다.
"""

import pytest
from sqlalchemy import func, select

from app.config import get_settings
from app.db.models import Source, User
from app.seed import SEED_SOURCES, ensure_seed_sources, ensure_seed_user

pytestmark = pytest.mark.integration


async def test_seed_twice_leaves_one_row_per_source_and_one_user(db_session, verify_session):
    assert await ensure_seed_sources(db_session) == len(SEED_SOURCES)
    assert await ensure_seed_user(db_session) is True

    # 두 번째 실행: 추가된 것이 없다고 보고해야 하고, 예외도 없어야 한다
    assert await ensure_seed_sources(db_session) == 0
    assert await ensure_seed_user(db_session) is False

    # 커밋된 상태를 다른 커넥션에서 확인한다 — seed가 커밋을 빼먹으면 여기서 0이 된다
    urls = (await verify_session.scalars(select(Source.source_url))).all()
    assert sorted(urls) == sorted(spec["source_url"] for spec in SEED_SOURCES)
    emails = (await verify_session.scalars(select(User.email))).all()
    assert emails == [get_settings().seed_user_email]


async def test_seed_adds_only_missing_sources(db_session):
    # 이미 하나가 등록된 DB(예: seed 목록에 소스를 추가한 뒤의 재실행)
    first = SEED_SOURCES[0]
    db_session.add(Source(**first))
    await db_session.commit()

    assert await ensure_seed_sources(db_session) == len(SEED_SOURCES) - 1
    count = await db_session.scalar(select(func.count()).select_from(Source))
    assert count == len(SEED_SOURCES)
