"""실 DB 통합 테스트 — 점수 선정·다이제스트 idempotency + dead-letter park."""

from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.db.models import Content, Digest, DigestItem, Source, Summary, User, UserInterest
from app.deadletter.repository import SqlDeadLetterRepository
from app.digest.repository import DigestRepository
from app.scoring.service import score_and_select

pytestmark = pytest.mark.integration


async def _seed_content(session, *, keywords: list[str], hash_: str) -> int:
    src = Source(source_name="t", source_url=f"http://t/{hash_}", source_type="rss")
    session.add(src)
    await session.flush()
    c = Content(
        source_id=src.id,
        title="제목",
        content="본문",
        original_url=f"http://a/{hash_}",
        published_at=None,
        content_hash=hash_,
    )
    session.add(c)
    await session.flush()
    session.add(Summary(content_id=c.id, summary="요약", keywords=keywords, reading_time=2))
    await session.flush()
    return c.id


async def _seed_user(session, *, interests: list[str]) -> int:
    u = User(email="me@x.com", nickname="seed")
    session.add(u)
    await session.flush()
    for kw in interests:
        session.add(UserInterest(user_id=u.id, keyword=kw))
    await session.flush()
    return u.id


async def test_second_digest_for_same_user_and_date_is_rejected_by_db(db_session, verify_session):
    """(user_id, digest_date) UNIQUE — 발송 idempotency의 실체 (DESIGN §5).

    파이프라인은 get_by_date로 먼저 확인하지만 그건 코드의 약속일 뿐이다. 잡이 겹쳐 돌아
    둘 다 "없음"을 본 경우에 두 번째 INSERT를 막는 것은 이 제약뿐이라 제약을 직접 찌른다.
    """
    uid = await _seed_user(db_session, interests=[])
    other = User(email="other@x.com", nickname="other")
    db_session.add(other)
    await db_session.commit()
    other_id = other.id  # rollback 뒤에는 ORM 객체가 만료되므로 값을 미리 꺼내 둔다
    repo = DigestRepository(db_session)
    day = date(2026, 1, 1)

    await repo.create(user_id=uid, digest_date=day)
    # 제약은 (유저, 날짜) 쌍에 걸린다 — 날짜만 같거나 유저만 같은 것은 허용
    await repo.create(user_id=uid, digest_date=date(2026, 1, 2))
    await repo.create(user_id=other_id, digest_date=day)
    await db_session.commit()

    with pytest.raises(IntegrityError, match="uq_user_digest_date"):
        await repo.create(user_id=uid, digest_date=day)
    await db_session.rollback()

    rows = (await verify_session.execute(select(Digest.user_id, Digest.digest_date))).all()
    assert sorted(tuple(r) for r in rows) == [
        (uid, day),
        (uid, date(2026, 1, 2)),
        (other_id, day),
    ]


async def test_scoring_selection_and_sent_status_persisted(db_session, verify_session):
    cid_match = await _seed_content(db_session, keywords=["ai", "수출통제"], hash_="m")
    await _seed_content(db_session, keywords=["스포츠"], hash_="n")  # 미겹침 → 제외
    uid = await _seed_user(db_session, interests=["ai", "수출통제"])
    await db_session.commit()

    repo = DigestRepository(db_session)
    interests = await repo.get_interest_keywords(user_id=uid)
    since = datetime.now(UTC) - timedelta(days=7)
    candidates = await repo.select_keyword_candidates(since=since)
    selections = score_and_select(candidates=candidates, interests=interests, top_n=5)

    ids = [s.content_id for s in selections]
    assert cid_match in ids  # 겹치는 콘텐츠 선정
    assert all(s.score > 0 for s in selections)  # score>0만
    assert len(selections) == 1  # 미겹침 콘텐츠는 제외

    digest = await repo.create(user_id=uid, digest_date=date(2026, 1, 1))
    await repo.add_items(digest_id=digest.id, selections=selections)
    await db_session.commit()

    # 발송 처리 → 같은 날 다이제스트는 sent로 조회 (재발송 방지의 근거).
    # 쓴 세션으로 다시 읽으면 identity map의 객체를 돌려받을 뿐이라, 다른 커넥션에서
    # get_by_date를 불러 "DB에 sent로 남았는가"를 본다.
    sent_at = datetime(2026, 1, 1, 8, 0, tzinfo=UTC)
    assert await repo.mark_sent(digest_id=digest.id, sent_at=sent_at) is True
    await db_session.commit()
    # 전이는 pending → sent 한 방향, 한 번뿐이다. 이미 sent인 행에는 적용되지 않고(False),
    # 처음 보낸 시각이 나중 값으로 덮이지 않는다.
    later = sent_at + timedelta(hours=1)
    assert await repo.mark_sent(digest_id=digest.id, sent_at=later) is False
    await db_session.commit()
    again = await DigestRepository(verify_session).get_by_date(
        user_id=uid, digest_date=date(2026, 1, 1)
    )
    assert again is not None
    assert (again.status, again.sent_at) == ("sent", sent_at)
    assert (
        await DigestRepository(verify_session).get_by_date(
            user_id=uid, digest_date=date(2026, 1, 2)
        )
        is None
    )  # 날짜가 다르면 별개 — 다음 날 발송을 막지 않는다
    stored = (await verify_session.execute(select(DigestItem.content_id, DigestItem.score))).all()
    assert [tuple(r) for r in stored] == [(cid_match, 1.0)]


async def test_dead_letter_upsert_and_park(db_session):
    cid = await _seed_content(db_session, keywords=["x"], hash_="d")
    await db_session.commit()

    dlq = SqlDeadLetterRepository(db_session)
    await dlq.record(job_type="summarize", content_id=cid, error="e1")
    await db_session.commit()
    await dlq.record(job_type="summarize", content_id=cid, error="e2")
    await db_session.commit()

    rows = await dlq.list()
    assert len(rows) == 1  # 대상당 1행(upsert)
    assert rows[0].attempts == 2  # 누적
    assert rows[0].error == "e2"  # 최신 에러로 갱신

    # 임계값에 따라 park 여부
    assert await dlq.parked_content_ids(job_type="summarize", max_attempts=2) == {cid}
    assert await dlq.parked_content_ids(job_type="summarize", max_attempts=3) == set()
