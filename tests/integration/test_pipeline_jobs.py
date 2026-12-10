"""실 DB 통합 테스트 — 파이프라인 본체(수집·요약·임베딩·발송)의 실패 처리와 멱등성.

DESIGN §5·§9가 약속하는 동작을 실제 Postgres + 가짜 provider로 검증한다:
건별 커밋, 오류 종류별 처리(dead-letter vs 미루기), 소스 격리, 재실행 시 재발송 0회.
"""

from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import func, select

from app.collect.pipeline import collect_all_sources
from app.collect.rss import FeedFetchError
from app.db.models import (
    Content,
    DeadLetter,
    Digest,
    DigestItem,
    Source,
    Summary,
    User,
    UserInterest,
)
from app.digest.pipeline import build_and_send
from app.email.sender import EmailError
from app.email.senders.fake import FakeEmailSender
from app.embedding.pipeline import embed_pending_summaries
from app.embedding.provider import EmbeddingError
from app.llm.provider import LLMError, LLMRateLimitError, LLMTransientError
from app.llm.schema import LLMSummary
from app.summarize.pipeline import TRANSIENT_ABORT_AFTER, summarize_pending_contents

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 10, 0, 0, tzinfo=UTC)
TODAY = date(2026, 12, 10)
EMAIL = "me@example.com"


# --- 시드 헬퍼 ---------------------------------------------------------------


async def _seed_source(session, url: str = "http://feed/a") -> int:
    src = Source(source_name="t", source_url=url, source_type="rss")
    session.add(src)
    await session.flush()
    return src.id


async def _seed_contents(session, n: int) -> list[int]:
    sid = await _seed_source(session)
    ids = []
    for i in range(n):
        c = Content(
            source_id=sid,
            title=f"제목{i}",
            content=f"본문{i}",
            original_url=f"http://a/{i}",
            published_at=NOW - timedelta(hours=1),
            content_hash=f"h{i}",
        )
        session.add(c)
        await session.flush()
        ids.append(c.id)
    await session.commit()
    return ids


async def _seed_summarized(
    session, *, keywords: list[str], key: str, published_at: datetime | None
) -> int:
    sid = await _seed_source(session, url=f"http://feed/{key}")
    c = Content(
        source_id=sid,
        title=f"제목 {key}",
        content="본문",
        original_url=f"http://a/{key}",
        published_at=published_at,
        content_hash=key,
    )
    session.add(c)
    await session.flush()
    session.add(Summary(content_id=c.id, summary="요약", keywords=keywords, reading_time=1))
    await session.flush()
    return c.id


async def _seed_user(session, interests: list[str]) -> int:
    user = User(email=EMAIL, nickname="seed")
    session.add(user)
    await session.flush()
    for kw in interests:
        session.add(UserInterest(user_id=user.id, keyword=kw))
    await session.commit()
    return user.id


async def _count(session, model) -> int:
    return await session.scalar(select(func.count()).select_from(model))


# --- 가짜 provider -----------------------------------------------------------


class ScriptedProvider:
    """호출 순서대로 정해진 결과를 낸다. 예외 인스턴스를 넣으면 그 호출에서 raise."""

    def __init__(self, script: list) -> None:
        self._script = list(script)
        self.call_count = 0

    async def summarize(self, *, title: str, body: str) -> LLMSummary:
        self.call_count += 1
        step = self._script.pop(0) if self._script else "ok"
        if isinstance(step, BaseException):
            raise step
        return LLMSummary(summary_lines=[f"{title} 요약"], keywords=["k"])


class FailingSender:
    async def send(self, **kwargs) -> None:
        raise EmailError("smtp down")


# --- 요약: 건별 커밋 ---------------------------------------------------------


async def test_summaries_survive_a_crash_later_in_the_batch(db_session):
    """3번째 글에서 예기치 못한 예외로 죽어도 앞의 2건은 남는다 → 재실행 시 재요약 0회."""
    await _seed_contents(db_session, 3)
    crashing = ScriptedProvider(["ok", "ok", RuntimeError("worker killed")])

    with pytest.raises(RuntimeError):
        await summarize_pending_contents(db_session, crashing)
    await db_session.rollback()  # 죽은 프로세스의 미커밋분은 사라진다
    assert await _count(db_session, Summary) == 2

    rerun = ScriptedProvider([])
    result = await summarize_pending_contents(db_session, rerun)
    assert rerun.call_count == 1  # 남은 1건만 LLM 호출
    assert result.summarized == 1
    assert await _count(db_session, Summary) == 3


async def test_rerun_makes_zero_llm_calls(db_session):
    await _seed_contents(db_session, 2)
    await summarize_pending_contents(db_session, ScriptedProvider([]))

    again = ScriptedProvider([])
    result = await summarize_pending_contents(db_session, again)
    assert again.call_count == 0
    assert result.summarized == 0


async def test_batch_limit_bounds_one_run_and_next_run_continues(db_session):
    await _seed_contents(db_session, 5)
    first = await summarize_pending_contents(db_session, ScriptedProvider([]), batch_limit=2)
    assert first.summarized == 2
    second = await summarize_pending_contents(db_session, ScriptedProvider([]), batch_limit=10)
    assert second.summarized == 3


# --- 요약: 오류 종류별 처리 --------------------------------------------------


async def test_permanent_error_is_dead_lettered_and_others_continue(db_session):
    ids = await _seed_contents(db_session, 3)
    provider = ScriptedProvider(["ok", LLMError("invalid structured output"), "ok"])

    result = await summarize_pending_contents(db_session, provider)

    assert (result.summarized, result.failed) == (2, 1)  # 한 건 실패가 나머지를 막지 않음
    row = await db_session.scalar(select(DeadLetter))
    assert (row.content_id, row.attempts, row.job_type) == (ids[1], 1, "summarize")


async def test_repeated_permanent_error_parks_content(db_session):
    """같은 글이 임계 횟수만큼 실패하면 park → 더는 LLM을 부르지 않는다."""
    await _seed_contents(db_session, 1)
    for _ in range(2):
        provider = ScriptedProvider([LLMError("bad")])
        await summarize_pending_contents(db_session, provider, deadletter_max_attempts=2)
        assert provider.call_count == 1

    parked = ScriptedProvider([])
    result = await summarize_pending_contents(db_session, parked, deadletter_max_attempts=2)
    assert parked.call_count == 0
    assert result.summarized == 0


async def test_provider_outage_does_not_fill_dead_letters(db_session):
    """공급자가 죽어 있으면 글을 벌주지 않는다 — dead-letter 0건, 연속 N회면 중단.

    일시 장애를 dead-letter로 세면 며칠 장애만으로 밀린 글이 전부 park되어 영구 제외된다.
    """
    await _seed_contents(db_session, 6)
    down = ScriptedProvider([LLMTransientError("connection refused")] * 6)

    result = await summarize_pending_contents(db_session, down)

    assert down.call_count == TRANSIENT_ABORT_AFTER  # 남은 글마다 타임아웃을 기다리지 않음
    assert result.deferred == 6
    assert result.failed == 0
    assert await _count(db_session, DeadLetter) == 0

    # 공급자가 돌아오면 전부 정상 처리된다
    recovered = await summarize_pending_contents(db_session, ScriptedProvider([]))
    assert recovered.summarized == 6


async def test_single_transient_blip_only_defers_that_content(db_session):
    await _seed_contents(db_session, 3)
    provider = ScriptedProvider(["ok", LLMTransientError("timeout"), "ok"])
    result = await summarize_pending_contents(db_session, provider)
    assert (result.summarized, result.deferred, result.failed) == (2, 1, 0)


async def test_rate_limit_stops_batch_and_keeps_progress(db_session):
    await _seed_contents(db_session, 3)
    provider = ScriptedProvider(["ok", LLMRateLimitError("429")])

    result = await summarize_pending_contents(db_session, provider)

    assert result.rate_limited is True  # 잡이 이 신호를 보고 full jitter로 재시도
    assert provider.call_count == 2  # 429 이후로는 더 부르지 않음
    assert (result.summarized, result.deferred) == (1, 2)
    await db_session.rollback()
    assert await _count(db_session, Summary) == 1  # 진행분은 커밋돼 있다
    assert await _count(db_session, DeadLetter) == 0


# --- 수집: 소스 격리 + 소스별 재시도 -----------------------------------------

FEED = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>
<item><title>A</title><link>https://e.com/a?utm_source=rss</link>
<description>body a</description></item>
<item><title>B</title><link>https://e.com/b</link>
<description>body b</description></item>
</channel></rss>"""


async def test_one_dead_source_does_not_block_others(db_session):
    await _seed_source(db_session, "http://dead/feed")
    await _seed_source(db_session, "http://ok/feed")
    await db_session.commit()
    calls: list[str] = []
    slept: list[float] = []

    async def fetch(url: str) -> bytes:
        calls.append(url)
        if "dead" in url:
            raise FeedFetchError("403")
        return FEED

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    summary = await collect_all_sources(db_session, fetch=fetch, max_tries=3, sleep=sleep)

    assert summary == {"sources": 1, "new": 2, "duplicate": 0, "failed": 1}
    assert calls.count("http://dead/feed") == 3  # 죽은 소스만 재시도
    assert calls.count("http://ok/feed") == 1  # 멀쩡한 소스는 한 번만
    assert slept == [2.0, 4.0]  # 결정론적 지수 백오프(jitter 없음)


async def test_source_recovers_within_retries(db_session):
    await _seed_source(db_session, "http://flaky/feed")
    await db_session.commit()
    attempts = 0

    async def fetch(url: str) -> bytes:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise FeedFetchError("timeout")
        return FEED

    async def sleep(seconds: float) -> None:
        return None

    summary = await collect_all_sources(db_session, fetch=fetch, sleep=sleep)
    assert (summary["sources"], summary["failed"], summary["new"]) == (1, 0, 2)


async def test_collect_rerun_is_idempotent_and_stores_normalized_url(db_session):
    await _seed_source(db_session)
    await db_session.commit()

    async def fetch(url: str) -> bytes:
        return FEED

    await collect_all_sources(db_session, fetch=fetch)
    second = await collect_all_sources(db_session, fetch=fetch)

    assert (second["new"], second["duplicate"]) == (0, 2)
    urls = set(await db_session.scalars(select(Content.original_url)))
    assert urls == {"https://e.com/a", "https://e.com/b"}  # 추적 쿼리 제거


async def test_edited_article_with_same_url_is_not_collected_again(db_session):
    """본문이 수정돼 해시가 달라져도 URL이 같으면 같은 글 → 재요약·중복 수록 방지."""
    await _seed_source(db_session)
    await db_session.commit()
    edited = FEED.replace(b"body a", b"body a (typo fixed)")

    async def first(url: str) -> bytes:
        return FEED

    async def second(url: str) -> bytes:
        return edited

    await collect_all_sources(db_session, fetch=first)
    summary = await collect_all_sources(db_session, fetch=second)

    assert (summary["new"], summary["duplicate"]) == (0, 2)
    assert await _count(db_session, Content) == 2


# --- 임베딩: 배치 격리 -------------------------------------------------------


async def test_failed_embedding_batch_is_skipped_and_retried_next_run(db_session):
    for i in range(3):
        await _seed_summarized(db_session, keywords=["k"], key=f"e{i}", published_at=NOW)
    await db_session.commit()

    class FlakyEmbedder:
        def __init__(self) -> None:
            self.calls = 0

        async def embed(self, texts: list[str]) -> list[list[float]]:
            self.calls += 1
            if self.calls == 2:
                raise EmbeddingError("down")
            return [[0.1] * 1024 for _ in texts]

    provider = FlakyEmbedder()
    result = await embed_pending_summaries(db_session, provider, batch_size=1)
    assert result == {"embedded": 2, "failed_batches": 1}

    healed = await embed_pending_summaries(db_session, provider, batch_size=1)
    assert healed == {"embedded": 1, "failed_batches": 0}  # NULL로 남은 1건만 다시


async def test_wrong_dimension_vectors_are_not_written(db_session):
    """차원이 컬럼과 다르면 DB 오류로 파이프라인을 멈추는 대신 실패한 배치로 센다."""
    await _seed_summarized(db_session, keywords=["k"], key="d", published_at=NOW)
    await db_session.commit()

    class WrongDim:
        async def embed(self, texts: list[str]) -> list[list[float]]:
            return [[0.1] * 8 for _ in texts]

    result = await embed_pending_summaries(db_session, WrongDim())
    assert result == {"embedded": 0, "failed_batches": 1}


# --- 다이제스트: 선정 · 발송 멱등성 ------------------------------------------


async def _send(session, sender, **overrides) -> dict:
    params = dict(sender=sender, user_email=EMAIL, digest_date=TODAY, now=NOW)
    params.update(overrides)
    return await build_and_send(session, **params)


async def test_digest_sent_once_even_if_job_reruns(db_session):
    match = await _seed_summarized(
        db_session, keywords=["docker"], key="m", published_at=NOW - timedelta(days=1)
    )
    await _seed_summarized(
        db_session, keywords=["스포츠"], key="n", published_at=NOW - timedelta(days=1)
    )
    await _seed_user(db_session, ["docker"])
    sender = FakeEmailSender()

    first = await _send(db_session, sender)
    second = await _send(db_session, sender)

    assert first["status"] == "sent" and first["items"] == 1
    assert second["status"] == "already_sent"
    assert len(sender.sent) == 1  # 중복 발송 0회
    assert sender.sent[0].subject.startswith("[lede] 2026-12-10")
    items = list(await db_session.scalars(select(DigestItem.content_id)))
    assert items == [match]  # 관심사와 안 겹치는 글은 미포함


async def test_send_failure_keeps_digest_and_retry_sends_same_items(db_session):
    await _seed_summarized(db_session, keywords=["docker"], key="m", published_at=NOW)
    await _seed_user(db_session, ["docker"])

    with pytest.raises(EmailError):
        await _send(db_session, FailingSender())
    await db_session.rollback()
    digest = await db_session.scalar(select(Digest))
    assert digest.status == "pending"  # 빌드분은 커밋돼 있다

    # 재시도 사이에 새 글이 들어와도 이미 정해진 항목으로만 발송한다
    await _seed_summarized(db_session, keywords=["docker"], key="late", published_at=NOW)
    await db_session.commit()
    sender = FakeEmailSender()
    result = await _send(db_session, sender)

    assert result == {"status": "sent", "digest_id": digest.id, "items": 1}
    assert await _count(db_session, Digest) == 1
    assert len(sender.sent) == 1


async def test_no_match_skips_digest(db_session):
    await _seed_summarized(db_session, keywords=["스포츠"], key="n", published_at=NOW)
    await _seed_user(db_session, ["docker"])
    sender = FakeEmailSender()

    result = await _send(db_session, sender)

    assert result == {"status": "skipped_no_items"}
    assert sender.sent == []
    assert await _count(db_session, Digest) == 0


async def test_content_older_than_candidate_window_is_excluded(db_session):
    fresh = await _seed_summarized(
        db_session, keywords=["docker"], key="fresh", published_at=NOW - timedelta(days=2)
    )
    await _seed_summarized(
        db_session, keywords=["docker"], key="stale", published_at=NOW - timedelta(days=30)
    )
    # 발행일이 없는 글은 수집 시각(방금)으로 판정 → 후보에 포함
    undated = await _seed_summarized(db_session, keywords=["docker"], key="x", published_at=None)
    await db_session.execute(
        Content.__table__.update().where(Content.id == undated).values(collected_at=NOW)
    )
    await _seed_user(db_session, ["docker"])

    await _send(db_session, FakeEmailSender(), candidate_days=7)

    picked = set(await db_session.scalars(select(DigestItem.content_id)))
    assert picked == {fresh, undated}


async def test_missing_seed_user_is_reported_not_raised(db_session):
    result = await _send(db_session, FakeEmailSender())
    assert result == {"status": "no_seed_user"}
