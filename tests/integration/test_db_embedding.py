"""실 DB 통합 테스트 — pgvector 임베딩 저장 + 코사인 최근접 검색 (V3)."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.db.models import Content, Source, Summary
from app.embedding.repository import EmbeddingRepository

pytestmark = pytest.mark.integration

DIM = 1024


def _vec(*head: float) -> list[float]:
    """앞부분만 지정하고 나머지는 0으로 채운 DIM 차원 벡터."""
    v = list(head) + [0.0] * (DIM - len(head))
    return v[:DIM]


async def _seed_summary(session, *, hash_: str) -> int:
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
    s = Summary(content_id=c.id, summary="요약", keywords=["k"], reading_time=1)
    session.add(s)
    await session.flush()
    return s.id  # summary_id


async def test_needs_embedding_then_set(db_session):
    sid = await _seed_summary(db_session, hash_="e1")
    await db_session.commit()
    repo = EmbeddingRepository(db_session)

    needs = await repo.select_needs_embedding()
    assert sid in [r.id for r in needs]  # 임베딩 없으면 대상

    await repo.set_embeddings([(sid, _vec(1.0, 0.0))])
    await db_session.commit()

    needs_after = await repo.select_needs_embedding()
    assert sid not in [r.id for r in needs_after]  # 채워지면 제외


async def test_find_similar_orders_by_cosine_distance(db_session):
    sid_a = await _seed_summary(db_session, hash_="a")  # [1,0,...]
    sid_b = await _seed_summary(db_session, hash_="b")  # [0,1,...]
    repo = EmbeddingRepository(db_session)
    await repo.set_embeddings([(sid_a, _vec(1.0, 0.0))])
    await repo.set_embeddings([(sid_b, _vec(0.0, 1.0))])
    await db_session.commit()

    # query가 A에 가까움 → A의 content가 상위
    near = await repo.find_similar(embedding=_vec(0.9, 0.1), k=2)
    assert len(near) == 2
    a_content = (
        await db_session.execute(select(Summary.content_id).where(Summary.id == sid_a))
    ).scalar_one()
    assert near[0].content_id == a_content
    assert near[0].distance < near[1].distance  # 거리 오름차순(가까운 것 먼저)


async def test_select_embedded_candidates_excludes_null(db_session):
    from app.digest.repository import DigestRepository

    sid_e = await _seed_summary(db_session, hash_="has_emb")
    await _seed_summary(db_session, hash_="no_emb")  # 임베딩 없음
    repo = EmbeddingRepository(db_session)
    await repo.set_embeddings([(sid_e, _vec(1.0, 0.0))])
    await db_session.commit()

    since = datetime.now(UTC) - timedelta(days=7)
    candidates = await DigestRepository(db_session).select_embedded_candidates(since=since)
    # 임베딩 있는 콘텐츠만 후보 (NULL은 제외) — 거르는 곳은 SQL의 IS NOT NULL 하나다
    assert len(candidates) == 1
    assert len(candidates[0].embedding) == DIM
    # 드라이버가 준 것이 이미 list다 — 저장소가 list(...)로 다시 복사하지 않는 근거
    assert type(candidates[0].embedding) is list
    assert candidates[0].published_at is None  # 동점 처리에 쓰는 발행일도 함께 온다


async def test_needs_embedding_is_newest_first_and_limit_none_means_all(db_session):
    """대상은 id 역순(최신부터)으로 나온다. limit=None이면 전부, 숫자면 최신부터 그만큼.

    최신부터인 이유: 상한이 있을 때 오늘 다이제스트 후보(최근 글)가 먼저 임베딩돼야 한다.
    가운데 요약을 UPDATE해 물리적 위치를 뒤로 민다 — ORDER BY가 없으면 보통 맨 뒤로 가서
    어느 방향의 정렬과도 다른 순서가 된다.
    """
    ids = [await _seed_summary(db_session, hash_=f"o{i}") for i in range(3)]
    await db_session.commit()
    await db_session.execute(
        Summary.__table__.update().where(Summary.id == ids[1]).values(reading_time=9)
    )
    await db_session.commit()
    repo = EmbeddingRepository(db_session)

    newest_first = ids[::-1]
    assert [r.id for r in await repo.select_needs_embedding()] == newest_first
    assert [r.id for r in await repo.select_needs_embedding(limit=None)] == newest_first
    assert [r.id for r in await repo.select_needs_embedding(limit=2)] == newest_first[:2]


async def test_set_embeddings_with_empty_batch_touches_nothing(db_session):
    """빈 목록은 아무것도 하지 않는다 — 조건 없는 UPDATE로 새지 않는다."""
    sid = await _seed_summary(db_session, hash_="keep")
    repo = EmbeddingRepository(db_session)
    await repo.set_embeddings([(sid, _vec(1.0, 0.0))])
    await db_session.commit()

    await repo.set_embeddings([])
    await db_session.commit()

    stored = await db_session.scalar(select(Summary.embedding).where(Summary.id == sid))
    assert list(stored)[:2] == [1.0, 0.0]


async def test_candidates_come_back_in_content_id_order(db_session):
    from app.digest.repository import DigestRepository

    sids = [await _seed_summary(db_session, hash_=f"c{i}") for i in range(3)]
    repo = EmbeddingRepository(db_session)
    for sid in reversed(sids):  # 뒤에서부터 채운다 → 행의 물리적 순서가 id 순과 달라진다
        await repo.set_embeddings([(sid, _vec(1.0, 0.0))])
    await db_session.commit()
    content_ids = list(await db_session.scalars(select(Content.id).order_by(Content.id)))

    digest_repo = DigestRepository(db_session)
    since = datetime.now(UTC) - timedelta(days=7)
    embedded = await digest_repo.select_embedded_candidates(since=since)
    keyword = await digest_repo.select_keyword_candidates(since=since)

    assert [c.content_id for c in embedded] == content_ids
    assert [c.content_id for c in keyword] == content_ids
