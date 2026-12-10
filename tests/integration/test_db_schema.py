"""실 DB 통합 테스트 — 스키마의 제약·인덱스가 실제로 걸려 있는지.

스키마는 `alembic upgrade head`로 만들어진다(tests/conftest.py). 그래서 여기서 통과한다는
것은 모델 선언이 아니라 "마이그레이션이 만든 DB"에 제약이 있다는 뜻이다.
ORM을 거치지 않는 경로(직접 INSERT, 다른 도구)도 막히는지 보려는 것이므로 DB가
거부하는지(IntegrityError)로 확인한다.
"""

from datetime import date

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.db.models import Content, Digest, DigestItem, Source, User

pytestmark = pytest.mark.integration


async def _digest_and_content(session) -> tuple[int, int]:
    user = User(email="schema@example.com")
    source = Source(source_name="t", source_url="http://t/feed", source_type="rss")
    session.add_all([user, source])
    await session.flush()
    content = Content(
        source_id=source.id, title="A", content="본문", original_url="http://a", content_hash="h1"
    )
    digest = Digest(user_id=user.id, digest_date=date(2026, 12, 10))
    session.add_all([content, digest])
    await session.flush()
    return digest.id, content.id


async def test_duplicate_digest_item_is_rejected(db_session):
    digest_id, content_id = await _digest_and_content(db_session)
    db_session.add(DigestItem(digest_id=digest_id, content_id=content_id, score=0.5))
    await db_session.flush()

    # 같은 다이제스트에 같은 글을 한 번 더 → uq_digest_item_digest_content가 거부
    db_session.add(DigestItem(digest_id=digest_id, content_id=content_id, score=0.9))
    with pytest.raises(IntegrityError) as exc:
        await db_session.flush()
    assert "uq_digest_item_digest_content" in str(exc.value)


async def test_same_content_in_another_digest_is_allowed(db_session):
    # 제약은 (digest_id, content_id) 쌍에 걸린다 — content_id 단독 UNIQUE로 잘못 걸면
    # 여기서 깨진다. (같은 글을 다른 날 다시 싣지 않는 것은 후보 조회의 몫이지 제약이 아니다.)
    digest_id, content_id = await _digest_and_content(db_session)
    user_id = await db_session.scalar(
        text("SELECT user_id FROM digests WHERE id = :id"), {"id": digest_id}
    )
    other = Digest(user_id=user_id, digest_date=date(2026, 12, 11))
    db_session.add(other)
    await db_session.flush()

    db_session.add_all(
        [
            DigestItem(digest_id=digest_id, content_id=content_id, score=0.5),
            DigestItem(digest_id=other.id, content_id=content_id, score=0.5),
        ]
    )
    await db_session.flush()  # 예외 없음


async def test_digest_status_outside_lifecycle_is_rejected(db_session):
    # 상태는 pending·sent뿐이다 (DESIGN §5). 코드는 이 두 값과의 비교로 발송 여부를 정하므로
    # 다른 값이 들어간 다이제스트는 발송도 재발송도 되지 않는다 → ck_digests_status가 거부.
    digest_id, _ = await _digest_and_content(db_session)
    with pytest.raises(IntegrityError) as exc:
        await db_session.execute(
            text("UPDATE digests SET status = 'sending' WHERE id = :id"), {"id": digest_id}
        )
    assert "ck_digests_status" in str(exc.value)


async def test_digest_inserted_without_status_starts_pending(db_session):
    # ORM을 거치지 않는 INSERT(수동 SQL)도 같은 상태에서 시작한다 — 컬럼의 server default
    digest_id, _ = await _digest_and_content(db_session)
    user_id = await db_session.scalar(
        text("SELECT user_id FROM digests WHERE id = :id"), {"id": digest_id}
    )
    status = await db_session.scalar(
        text(
            "INSERT INTO digests (user_id, digest_date) VALUES (:uid, '2026-12-11') "
            "RETURNING status"
        ),
        {"uid": user_id},
    )
    assert status == "pending"


async def test_duplicate_source_url_is_rejected(db_session):
    db_session.add(Source(source_name="처음", source_url="http://dup/feed", source_type="rss"))
    await db_session.flush()

    # 이름이 달라도 URL이 같으면 같은 피드다 → uq_sources_source_url이 거부
    db_session.add(Source(source_name="다시", source_url="http://dup/feed", source_type="rss"))
    with pytest.raises(IntegrityError) as exc:
        await db_session.flush()
    assert "uq_sources_source_url" in str(exc.value)


async def test_indexes_match_query_patterns(db_session):
    rows = await db_session.execute(
        text("SELECT indexname FROM pg_indexes WHERE schemaname = 'public'")
    )
    indexes = {name for (name,) in rows}

    # 후보 조회의 "이미 수록된 content_id" 걸러내기 + contents 삭제 시 CASCADE 탐색용
    assert "ix_digest_items_content_id" in indexes
    # 복합 UNIQUE의 첫 컬럼과 겹치던 인덱스는 없어야 한다 (쓰기 비용만 든다)
    assert "ix_user_interests_keyword" not in indexes
    assert "ix_dead_letters_job_type" not in indexes
