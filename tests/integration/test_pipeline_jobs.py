"""실 DB 통합 테스트 — 파이프라인 본체(수집·요약·임베딩·발송)의 실패 처리와 멱등성.

DESIGN §5·§9가 약속하는 동작을 실제 Postgres + 가짜 provider로 검증한다:
건별 커밋, 오류 종류별 처리(dead-letter vs 미루기), 소스 격리, 재실행 시 재발송 0회.
"""

import asyncio
import contextlib
import logging
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.collect.pipeline import CollectSummary, collect_all_sources
from app.collect.repository import SourceFeed, list_source_feeds
from app.collect.rss import FeedFetchError
from app.db.models import (
    EMBEDDING_DIM,
    Content,
    DeadLetter,
    Digest,
    DigestItem,
    Source,
    Summary,
    User,
    UserInterest,
)
from app.deadletter.repository import MAX_ERROR_CHARS, SqlDeadLetterRepository
from app.digest.pipeline import DigestLockTimeoutError, DigestResult, build_and_send
from app.email.sender import EmailError
from app.email.senders.fake import FakeEmailSender
from app.embedding.pipeline import EmbedResult, embed_pending_summaries
from app.embedding.provider import EmbeddingError
from app.embedding.providers.fake import FakeEmbeddingProvider
from app.llm.provider import (
    LLMConfigError,
    LLMError,
    LLMRateLimitError,
    LLMResult,
    LLMTransientError,
    LLMUsage,
)
from app.llm.providers.fake import FAKE_LATENCY_MS, fake_usage
from app.llm.providers.ollama import OllamaProvider
from app.llm.schema import LLMSummary
from app.summarize.pipeline import (
    TRANSIENT_ABORT_AFTER,
    SummarizeResult,
    summarize_pending_contents,
)
from app.summarize.repository import SUMMARIZE_LOCK_KEY, SummaryRepository
from tests.integration.conftest import capture_statements
from tests.integration.test_db_embedding import _vec

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 10, 0, 0, tzinfo=UTC)
TODAY = date(2026, 12, 10)
EMAIL = "me@example.com"


class _LedeLog:
    """'lede' 로거에 직접 붙여 모은 레코드. caplog과 같은 모양(records, at_level)으로 쓴다."""

    def __init__(self) -> None:
        self.records: list[logging.LogRecord] = []

    def at_level(self, level: str, logger: str | None = None) -> contextlib.nullcontext[None]:
        return contextlib.nullcontext()  # 핸들러가 이미 WARNING 이상을 전부 받는다


def _events(log: "_LedeLog", event: str) -> list[logging.LogRecord]:
    """모은 레코드 중 extra의 event가 일치하는 것만."""
    return [r for r in log.records if getattr(r, "event", "") == event]


@pytest.fixture
def lede_log():
    """lede.* 로거의 WARNING 이상 레코드를 모은다.

    caplog을 쓰지 않는 이유: 다른 테스트가 app.main을 import하면 setup_logging이 'lede'
    로거의 propagate를 끈다. caplog은 루트 로거에서 받으므로 실행 순서에 따라 레코드가
    보이기도 안 보이기도 한다(tests/test_rss.py의 rss_log와 같은 이유·같은 방식).
    """
    log = _LedeLog()

    class _Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            log.records.append(record)

    handler = _Collect(level=logging.WARNING)
    logger = logging.getLogger("lede")
    logger.addHandler(handler)
    yield log
    logger.removeHandler(handler)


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

    async def summarize(self, *, title: str, body: str) -> LLMResult:
        self.call_count += 1
        step = self._script.pop(0) if self._script else "ok"
        if isinstance(step, BaseException):
            raise step
        return _result(LLMSummary(summary_lines=[f"{title} 요약"], keywords=["k"]), title, body)


def _result(summary: LLMSummary, title: str, body: str) -> LLMResult:
    """요약 + FakeProvider와 같은 결정론적 사용량(글자 수 기반)."""
    return LLMResult(summary=summary, usage=fake_usage(title=title, body=body, summary=summary))


class FailingSender:
    async def send(self, **kwargs) -> None:
        raise EmailError("smtp down")


# --- 본체 호출 헬퍼 ----------------------------------------------------------
# 본체 함수에는 기본값이 없다(값의 출처는 설정 하나). 테스트가 쓰는 값은 여기 한 곳에
# 적어 두고, 그 값 자체를 시험하는 테스트만 덮어쓴다.


RETRY_INTERVAL = timedelta(hours=12)
# 다음 스케줄 실행(하루 뒤)을 흉내 낼 때 더하는 값 — 재시도 간격보다 길다
NEXT_RUN = timedelta(hours=24)


async def _summarize(session, provider, **overrides) -> SummarizeResult:
    params: dict = dict(
        chars_per_min=500,
        deadletter_max_attempts=3,
        deadletter_retry_interval=RETRY_INTERVAL,
        now=NOW,
    )
    params.update(overrides)
    return await summarize_pending_contents(session, provider, **params)


async def _no_sleep(seconds: float) -> None:
    return None


async def _collect(session, fetch, **overrides) -> CollectSummary:
    params: dict = dict(max_tries=3, sleep=_no_sleep)
    params.update(overrides)
    return await collect_all_sources(session, fetch=fetch, **params)


async def _embed(session, provider, **overrides) -> EmbedResult:
    params: dict = dict(batch_limit=None)  # 상한을 시험하는 테스트만 값을 준다
    params.update(overrides)
    return await embed_pending_summaries(session, provider, **params)


# --- 요약: 건별 커밋 ---------------------------------------------------------


async def test_summaries_survive_a_crash_later_in_the_batch(db_session):
    """3번째 글에서 예기치 못한 예외로 죽어도 앞의 2건은 남는다 → 재실행 시 재요약 0회."""
    await _seed_contents(db_session, 3)
    crashing = ScriptedProvider(["ok", "ok", RuntimeError("worker killed")])

    with pytest.raises(RuntimeError):
        await _summarize(db_session, crashing)
    await db_session.rollback()  # 죽은 프로세스의 미커밋분은 사라진다
    assert await _count(db_session, Summary) == 2

    rerun = ScriptedProvider([])
    result = await _summarize(db_session, rerun)
    assert rerun.call_count == 1  # 남은 1건만 LLM 호출
    assert result.summarized == 1
    assert await _count(db_session, Summary) == 3


async def test_rerun_makes_zero_llm_calls(db_session):
    await _seed_contents(db_session, 2)
    await _summarize(db_session, ScriptedProvider([]))

    again = ScriptedProvider([])
    result = await _summarize(db_session, again)
    assert again.call_count == 0
    assert result.summarized == 0


async def test_batch_limit_bounds_one_run_and_next_run_continues(db_session):
    await _seed_contents(db_session, 5)
    first = await _summarize(db_session, ScriptedProvider([]), batch_limit=2)
    assert first.summarized == 2
    second = await _summarize(db_session, ScriptedProvider([]), batch_limit=10)
    assert second.summarized == 3


# --- 요약: 오류 종류별 처리 --------------------------------------------------


async def test_permanent_error_is_dead_lettered_and_others_continue(db_session, verify_session):
    """영구 오류는 dead-letter에 '커밋'되고, 그 뒤의 글은 계속 요약된다.

    마지막 글도 실패시키는 이유: 중간 실패의 dead-letter는 다음 글의 요약 커밋에 함께
    실려 나가므로, dead-letter 자체의 커밋이 빠져도 드러나지 않는다. 뒤에 커밋이 없는
    마지막 실패만이 그 커밋을 검증한다.
    """
    ids = await _seed_contents(db_session, 4)
    bad = LLMError("invalid structured output")
    provider = ScriptedProvider(["ok", bad, "ok", bad])

    result = await _summarize(db_session, provider)

    assert (result.summarized, result.failed) == (2, 2)  # 한 건 실패가 나머지를 막지 않음
    # 다른 커넥션에서 읽는다 — flush만 된 행은 여기서 안 보인다
    rows = (
        await verify_session.execute(
            select(DeadLetter.content_id, DeadLetter.attempts, DeadLetter.job_type).order_by(
                DeadLetter.content_id
            )
        )
    ).all()
    assert [tuple(r) for r in rows] == [(ids[1], 1, "summarize"), (ids[3], 1, "summarize")]
    summarized = set(await verify_session.scalars(select(Summary.content_id)))
    assert summarized == {ids[0], ids[2]}


async def test_repeated_permanent_error_parks_content(db_session):
    """같은 글이 임계 횟수만큼 실패하면 park → 더는 LLM을 부르지 않는다."""
    await _seed_contents(db_session, 1)
    for day in range(2):  # 실패는 실행 단위로 센다 → 하루 간격의 두 실행
        provider = ScriptedProvider([LLMError("bad")])
        await _summarize(db_session, provider, deadletter_max_attempts=2, now=NOW + day * NEXT_RUN)
        assert provider.call_count == 1

    # park는 시간이 지나도 풀리지 않는다 — 간격이 한참 지난 뒤에도 부르지 않는다
    parked = ScriptedProvider([])
    result = await _summarize(
        db_session, parked, deadletter_max_attempts=2, now=NOW + 30 * NEXT_RUN
    )
    assert parked.call_count == 0
    assert result.summarized == 0


async def test_deleting_dead_letter_unparks_content_for_next_run(db_session, verify_session):
    """park된 글의 dead-letter를 지우면(DELETE /dead-letters/{id}) 다음 실행이 다시 시도한다."""
    ids = await _seed_contents(db_session, 1)
    last_failure = NOW + NEXT_RUN
    for now in (NOW, last_failure):
        await _summarize(
            db_session, ScriptedProvider([LLMError("bad")]), deadletter_max_attempts=2, now=now
        )
    parked = ScriptedProvider([])
    await _summarize(db_session, parked, deadletter_max_attempts=2, now=last_failure)
    assert parked.call_count == 0  # 전제: 지금은 park 상태

    dead_letters = SqlDeadLetterRepository(db_session)
    (row,) = await dead_letters.list()
    assert (row.content_id, row.attempts) == (ids[0], 2)
    assert await dead_letters.delete(row.id) is True
    await db_session.commit()
    assert await _count(verify_session, DeadLetter) == 0

    # 마지막 실패와 같은 시각에 돌린다 — 간격을 기다리지 않고 바로 대상이 된다
    retried = ScriptedProvider([])
    result = await _summarize(db_session, retried, deadletter_max_attempts=2, now=last_failure)
    assert retried.call_count == 1  # 풀린 글을 다시 LLM에 보낸다
    assert result.summarized == 1
    assert set(await verify_session.scalars(select(Summary.content_id))) == {ids[0]}


async def test_provider_outage_does_not_fill_dead_letters(db_session):
    """공급자가 죽어 있으면 글을 벌주지 않는다 — dead-letter 0건, 연속 N회면 중단.

    일시 장애를 dead-letter로 세면 며칠 장애만으로 밀린 글이 전부 park되어 영구 제외된다.
    """
    await _seed_contents(db_session, 6)
    down = ScriptedProvider([LLMTransientError("connection refused")] * 6)

    result = await _summarize(db_session, down)

    assert down.call_count == TRANSIENT_ABORT_AFTER  # 남은 글마다 타임아웃을 기다리지 않음
    assert result.deferred == 6
    assert result.failed == 0
    assert await _count(db_session, DeadLetter) == 0

    # 공급자가 돌아오면 전부 정상 처리된다
    recovered = await _summarize(db_session, ScriptedProvider([]))
    assert recovered.summarized == 6


async def test_single_transient_blip_only_defers_that_content(db_session):
    await _seed_contents(db_session, 3)
    provider = ScriptedProvider(["ok", LLMTransientError("timeout"), "ok"])
    result = await _summarize(db_session, provider)
    assert (result.summarized, result.deferred, result.failed) == (2, 1, 0)


async def test_success_resets_consecutive_transient_counter(db_session):
    """일시 장애는 '연속'일 때만 중단 사유다 — 사이에 성공이 끼면 다시 0부터 센다.

    합계로 세면 장애 4회(>= TRANSIENT_ABORT_AFTER)라 4번째 호출에서 실행을 접게 되고,
    멀쩡히 응답하는 공급자를 죽은 것으로 오판해 남은 글을 전부 미룬다.
    """
    await _seed_contents(db_session, 6)
    blip = LLMTransientError("timeout")
    provider = ScriptedProvider([blip, blip, "ok", blip, blip, "ok"])

    result = await _summarize(db_session, provider)

    assert provider.call_count == 6  # 중단 없이 끝까지 돈다
    assert (result.summarized, result.deferred, result.failed) == (2, 4, 0)
    assert await _count(db_session, DeadLetter) == 0


async def test_permanent_error_also_resets_consecutive_transient_counter(db_session):
    """영구 오류도 '공급자가 응답했다'는 증거다 → 연속 장애 카운터를 끊는다."""
    await _seed_contents(db_session, 6)
    blip = LLMTransientError("timeout")
    provider = ScriptedProvider([blip, blip, LLMError("bad output"), blip, blip, "ok"])

    result = await _summarize(db_session, provider)

    assert provider.call_count == 6
    assert (result.summarized, result.deferred, result.failed) == (1, 4, 1)


async def test_rate_limit_stops_batch_and_keeps_progress(db_session):
    await _seed_contents(db_session, 3)
    provider = ScriptedProvider(["ok", LLMRateLimitError("429")])

    result = await _summarize(db_session, provider)

    assert result.rate_limited is True  # 잡이 이 신호를 보고 full jitter로 재시도
    assert provider.call_count == 2  # 429 이후로는 더 부르지 않음
    assert (result.summarized, result.deferred) == (1, 2)
    await db_session.rollback()
    assert await _count(db_session, Summary) == 1  # 진행분은 커밋돼 있다
    assert await _count(db_session, DeadLetter) == 0


# --- 요약: dead-letter attempts는 실행 단위로 센다 ----------------------------


async def _dead_letter_rows(session) -> list[tuple[int, int]]:
    """(content_id, attempts) — 커밋된 것만 보려면 verify_session을 넘긴다."""
    rows = await session.execute(
        select(DeadLetter.content_id, DeadLetter.attempts).order_by(DeadLetter.content_id)
    )
    return [tuple(r) for r in rows.all()]


async def test_job_retry_after_429_does_not_burn_dead_letter_attempts(db_session, verify_session):
    """429로 잡이 곧바로 다시 돌아도, 방금 실패한 글은 다시 부르지 않는다.

    예전 동작: 글 A가 영구 오류(attempts=1) → 뒤의 글이 429 → 잡 재시도가 처음부터 다시
    돌며 A를 또 불러 attempts=2, 3 … 한 번의 스케줄 실행 안에서 park됐다.
    """
    ids = await _seed_contents(db_session, 3)
    first = ScriptedProvider([LLMError("bad output"), "ok", LLMRateLimitError("429")])
    result = await _summarize(db_session, first)
    assert (result.failed, result.summarized, result.rate_limited) == (1, 1, True)
    assert await _dead_letter_rows(verify_session) == [(ids[0], 1)]

    # Arq Retry: 몇 초 뒤 같은 잡이 처음부터 다시 돈다. 또 429면 그다음 재시도도.
    retry = ScriptedProvider([LLMRateLimitError("429")])
    result = await _summarize(db_session, retry, now=NOW + timedelta(seconds=2))
    assert retry.call_count == 1  # 429로 못 끝낸 글(ids[2])만 불렀다 — A는 부르지 않았다
    assert result.rate_limited is True
    assert await _dead_letter_rows(verify_session) == [(ids[0], 1)]  # attempts 그대로

    last_retry = ScriptedProvider([])
    result = await _summarize(db_session, last_retry, now=NOW + timedelta(minutes=30))
    assert last_retry.call_count == 1  # 이번에도 ids[2]만
    assert (result.summarized, result.failed) == (1, 0)
    assert await _dead_letter_rows(verify_session) == [(ids[0], 1)]
    assert set(await verify_session.scalars(select(Summary.content_id))) == {ids[1], ids[2]}


async def test_dead_lettered_content_is_retried_once_the_interval_has_passed(
    db_session, verify_session
):
    """간격이 지나면(다음 스케줄 실행) 다시 시도한다 — 글이 영영 숨지 않는다.

    경계: 마지막 실패로부터 정확히 간격만큼 지난 시점부터 대상이다.
    """
    ids = await _seed_contents(db_session, 1)
    await _summarize(db_session, ScriptedProvider([LLMError("bad")]))

    just_before = ScriptedProvider([])
    await _summarize(db_session, just_before, now=NOW + RETRY_INTERVAL - timedelta(seconds=1))
    assert just_before.call_count == 0

    second_failure = NOW + RETRY_INTERVAL
    still_bad = ScriptedProvider([LLMError("bad again")])
    await _summarize(db_session, still_bad, now=second_failure)
    assert still_bad.call_count == 1
    assert await _dead_letter_rows(verify_session) == [(ids[0], 2)]  # 실행 2번 = attempts 2

    # 두 번째 실패 시각부터 다시 간격을 잰다
    too_soon = ScriptedProvider([])
    await _summarize(db_session, too_soon, now=second_failure + timedelta(hours=1))
    assert too_soon.call_count == 0

    next_day = ScriptedProvider([])
    result = await _summarize(db_session, next_day, now=second_failure + NEXT_RUN)
    assert (next_day.call_count, result.summarized) == (1, 1)


async def test_zero_retry_interval_retries_on_every_run(db_session, verify_session):
    """간격 0 = 예전 동작. 같은 시각의 재실행도 다시 부른다(값이 본체까지 전달되는지)."""
    ids = await _seed_contents(db_session, 1)
    for _ in range(2):
        await _summarize(
            db_session, ScriptedProvider([LLMError("bad")]), deadletter_retry_interval=timedelta(0)
        )
    assert await _dead_letter_rows(verify_session) == [(ids[0], 2)]


async def test_unpark_makes_content_eligible_inside_the_retry_interval(db_session, verify_session):
    """DELETE /dead-letters/{id}는 park뿐 아니라 재시도 간격도 푼다 — 바로 다음 실행의 대상."""
    ids = await _seed_contents(db_session, 1)
    await _summarize(db_session, ScriptedProvider([LLMError("bad")]))
    waiting = ScriptedProvider([])
    await _summarize(db_session, waiting, now=NOW + timedelta(minutes=1))
    assert waiting.call_count == 0  # 전제: 간격 안이라 건너뛴다

    dead_letters = SqlDeadLetterRepository(db_session)
    (row,) = await dead_letters.list()
    assert await dead_letters.delete(row.id) is True
    await db_session.commit()

    retried = ScriptedProvider([])
    result = await _summarize(db_session, retried, now=NOW + timedelta(minutes=2))
    assert retried.call_count == 1
    assert result.summarized == 1
    assert set(await verify_session.scalars(select(Summary.content_id))) == {ids[0]}


# --- 요약: 성공하면 dead-letter를 지운다 --------------------------------------


async def test_successful_summary_clears_its_dead_letter(db_session, verify_session):
    """한 번 실패했다가 나중에 성공한 글 — GET /dead-letters에 해결된 실패가 남지 않는다.

    다른 글의 dead-letter는 건드리지 않는다(여전히 실패 중인 글).
    """
    ids = await _seed_contents(db_session, 2)
    bad = LLMError("bad output")
    await _summarize(db_session, ScriptedProvider([bad, bad]))
    assert await _dead_letter_rows(verify_session) == [(ids[0], 1), (ids[1], 1)]

    result = await _summarize(db_session, ScriptedProvider(["ok", bad]), now=NOW + NEXT_RUN)

    assert (result.summarized, result.failed) == (1, 1)
    assert await _dead_letter_rows(verify_session) == [(ids[1], 2)]
    assert set(await verify_session.scalars(select(Summary.content_id))) == {ids[0]}


async def test_dead_letter_is_cleared_in_the_same_transaction_as_the_summary(
    db_session, verify_session, monkeypatch
):
    """요약 저장과 dead-letter 삭제는 한 커밋에 실린다.

    따로 커밋하면 그 사이에 죽었을 때 "요약은 있는데 실패 기록도 남은" 상태가 된다.
    요약 직후의 커밋을 실패시켜 둘 다 남지 않는지(요약 없음 + dead-letter 그대로) 본다.
    """
    ids = await _seed_contents(db_session, 1)
    await _summarize(db_session, ScriptedProvider([LLMError("bad")]))

    real_commit = db_session.commit
    commits = 0

    async def commit_fails_on_summary() -> None:
        nonlocal commits
        commits += 1
        if commits == 2:  # 1: 읽기 트랜잭션 닫기, 2: 요약 + dead-letter 삭제
            raise RuntimeError("connection lost at commit")
        await real_commit()

    monkeypatch.setattr(db_session, "commit", commit_fails_on_summary)
    with pytest.raises(RuntimeError):
        await _summarize(db_session, ScriptedProvider([]), now=NOW + NEXT_RUN)
    await db_session.rollback()

    assert await _count(verify_session, Summary) == 0
    assert await _dead_letter_rows(verify_session) == [(ids[0], 1)]


# --- 요약: 겹친 실행 ---------------------------------------------------------


class GatedProvider(ScriptedProvider):
    """첫 호출에서 멈춰 서서, 테스트가 풀어 줄 때까지 기다린다.

    "한 실행이 LLM을 기다리는 동안 다른 실행이 들어온다"를 타이밍에 기대지 않고 만든다.
    """

    def __init__(self, script: list) -> None:
        super().__init__(script)
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def summarize(self, *, title: str, body: str) -> LLMResult:
        self.started.set()
        await self.release.wait()
        return await super().summarize(title=title, body=body)


async def test_overlapping_runs_call_llm_once_per_content(db_session, db_engine, verify_session):
    """요약 실행 둘이 겹쳐도 LLM 호출은 글 수만큼뿐이다 — 늦게 온 실행은 건너뛰었다고 알린다.

    예전 동작: 두 실행이 같은 "요약 없는 글" 4건을 읽어 LLM을 8번 불렀다(행은 UNIQUE가
    4건으로 막았지만 비용은 두 번).
    """
    ids = await _seed_contents(db_session, 4)
    provider = GatedProvider([])  # 두 실행이 같은 provider를 쓴다 → 호출 수의 합을 센다

    async def second_run() -> SummarizeResult:
        await provider.started.wait()  # 첫 실행이 첫 글의 LLM을 기다리는 중
        async with AsyncSession(db_engine, expire_on_commit=False) as other:
            try:
                return await _summarize(other, provider)
            finally:
                provider.release.set()

    first, second = await asyncio.gather(_summarize(db_session, provider), second_run())

    assert provider.call_count == 4  # 글 4건 = 호출 4번
    assert first == SummarizeResult(summarized=4)
    assert second == SummarizeResult(skipped_concurrent=True)
    assert set(await verify_session.scalars(select(Summary.content_id))) == set(ids)

    # 락은 실행이 끝나면 풀린다 — 뒤이은 실행은 정상적으로 돈다(할 일이 없을 뿐)
    later = await _summarize(db_session, ScriptedProvider([]))
    assert later == SummarizeResult()


async def test_run_after_a_crashed_run_is_not_locked_out(db_session, db_engine):
    """실행이 예외로 죽어도 락이 남지 않는다 — 다음 실행(다른 세션)이 이어서 처리한다."""
    await _seed_contents(db_session, 2)
    with pytest.raises(RuntimeError):
        await _summarize(db_session, ScriptedProvider(["ok", RuntimeError("worker killed")]))
    await db_session.rollback()

    async with AsyncSession(db_engine, expire_on_commit=False) as other:
        rerun = ScriptedProvider([])
        result = await _summarize(other, rerun)
    assert result == SummarizeResult(summarized=1)
    assert rerun.call_count == 1


async def test_lock_is_released_explicitly_on_a_pooled_connection(
    db_session, db_engine, verify_session
):
    """풀을 쓰는 엔진(운영과 같은 구성)에서도 실행이 끝나면 락이 풀린다.

    세션 수준 advisory lock은 커넥션이 살아 있는 한 남는다. 테스트 엔진은 NullPool이라
    커넥션을 닫으면서 락도 사라져, unlock을 빼먹어도 위 테스트들은 통과한다. 운영 엔진은
    커넥션을 풀에 돌려줄 뿐 닫지 않으므로, 여기서는 풀 엔진을 따로 만들어 "커넥션이
    살아 있는데도 다른 커넥션이 락을 잡을 수 있는가"로 확인한다. 정상 종료와 예외 둘 다.
    """
    await _seed_contents(db_session, 2)
    pooled = create_async_engine(db_engine.url, pool_size=2, max_overflow=0)

    async def lock_is_free() -> bool:
        key = {"key": SUMMARIZE_LOCK_KEY}
        free = await verify_session.scalar(text("SELECT pg_try_advisory_lock(:key)"), key)
        if free:
            await verify_session.execute(text("SELECT pg_advisory_unlock(:key)"), key)
        return bool(free)

    try:
        async with AsyncSession(pooled, expire_on_commit=False) as session:
            with pytest.raises(RuntimeError):
                await _summarize(session, ScriptedProvider(["ok", RuntimeError("boom")]))
            await session.rollback()
            assert pooled.pool.checkedin() >= 1  # 전제: 락을 쥐었던 커넥션은 풀에 살아 있다
            assert await lock_is_free()

            result = await _summarize(session, ScriptedProvider([]))
            assert result == SummarizeResult(summarized=1)
            assert await lock_is_free()
    finally:
        await pooled.dispose()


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

    summary = await _collect(db_session, fetch, max_tries=3, sleep=sleep)

    assert summary == CollectSummary(sources=1, new=2, duplicate=0, failed=1)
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

    summary = await _collect(db_session, fetch)
    assert (summary.sources, summary.failed, summary.new) == (1, 0, 2)


async def test_max_tries_bounds_attempts_per_source(db_session):
    """시도 횟수는 넘겨받은 max_tries 그대로다 — 본체에 숨은 기본값이 없다."""
    await _seed_source(db_session, "http://dead/feed")
    await db_session.commit()
    attempts = 0

    async def fetch(url: str) -> bytes:
        nonlocal attempts
        attempts += 1
        raise FeedFetchError("403")

    summary = await _collect(db_session, fetch, max_tries=1)

    assert attempts == 1
    assert summary == CollectSummary(sources=0, new=0, duplicate=0, failed=1)


async def test_sources_are_collected_in_id_order(db_session):
    """소스는 id 순으로 수집된다 — 같은 글이 두 소스에 있으면 먼저 등록된 소스의 글이 된다.

    ORDER BY가 없으면 Postgres는 순서를 약속하지 않는다. 그러면 URL·해시 충돌에서
    어느 소스가 이기는지(=contents.source_id)가 실행마다 달라질 수 있다.
    행을 UPDATE하면 물리적 위치가 뒤로 밀려, ORDER BY 없는 조회는 보통 그 행을 나중에
    돌려준다 — 그 상황을 일부러 만든다.
    """
    first = await _seed_source(db_session, "http://first/feed")
    second = await _seed_source(db_session, "http://second/feed")
    third = await _seed_source(db_session, "http://third/feed")
    await db_session.commit()
    await db_session.execute(
        Source.__table__.update().where(Source.id == first).values(source_name="renamed")
    )
    await db_session.commit()
    order: list[str] = []

    async def fetch(url: str) -> bytes:
        order.append(url)
        return FEED  # 세 소스가 같은 글을 싣는다

    assert await list_source_feeds(db_session) == [
        SourceFeed(source_id=first, feed_url="http://first/feed"),
        SourceFeed(source_id=second, feed_url="http://second/feed"),
        SourceFeed(source_id=third, feed_url="http://third/feed"),
    ]
    summary = await _collect(db_session, fetch)

    assert order == ["http://first/feed", "http://second/feed", "http://third/feed"]
    assert summary == CollectSummary(sources=3, new=2, duplicate=4, failed=0)
    owners = set(await db_session.scalars(select(Content.source_id)))
    assert owners == {first}  # 충돌은 먼저 등록된 소스가 이긴다


async def test_earlier_source_is_committed_when_later_source_crashes(db_session, verify_session):
    """뒤 소스에서 예기치 못한 예외로 잡이 죽어도 앞 소스의 수집분은 이미 커밋돼 있다.

    FeedFetchError가 아닌 예외는 격리 대상이 아니라 그대로 올라온다. 그때 남는 것은
    소스 단위 커밋뿐이다 — 끝에 한 번만 커밋하면 앞 소스 수집분까지 롤백된다.
    """
    await _seed_source(db_session, "http://ok/feed")  # id가 작아 먼저 수집된다
    await _seed_source(db_session, "http://boom/feed")
    await db_session.commit()

    async def fetch(url: str) -> bytes:
        if "boom" in url:
            raise RuntimeError("parser exploded")
        return FEED

    with pytest.raises(RuntimeError):
        await _collect(db_session, fetch)

    # 롤백하기 전에, 다른 커넥션에서 보이는지로 판정한다
    urls = set(await verify_session.scalars(select(Content.original_url)))
    assert urls == {"https://e.com/a", "https://e.com/b"}


async def test_database_error_in_one_source_does_not_block_later_sources(
    db_session, verify_session, monkeypatch
):
    """한 소스의 글을 DB가 거부해도 그 소스만 실패로 세고 다음 소스는 수집·커밋된다.

    거부는 실제 Postgres가 낸다: 파싱 단계의 정리(parse_feed)를 건너뛰도록 sink에서 제목에
    NUL을 넣는다. 첫 소스의 첫 글은 멀쩡히 INSERT된 뒤 둘째 글에서 터지므로, 실패한
    트랜잭션을 롤백하지 않으면 다음 소스의 첫 문부터 "current transaction is aborted"다.
    """
    from app.collect import pipeline as collect_pipeline
    from app.collect.repository import SqlContentSink

    bad = await _seed_source(db_session, "http://bad/feed")  # id가 작아 먼저 수집된다
    good = await _seed_source(db_session, "http://good/feed")
    await db_session.commit()

    class RejectedSink(SqlContentSink):
        async def add_if_absent(self, *, source_id, title, **fields):
            if source_id == bad and title == "B":
                title = "B\x00"  # Postgres text는 NUL을 담지 못한다
            return await super().add_if_absent(source_id=source_id, title=title, **fields)

    fetched: list[str] = []

    async def fetch(url: str) -> bytes:
        fetched.append(url)
        return FEED  # 두 소스가 같은 글을 싣는다

    monkeypatch.setattr(collect_pipeline, "SqlContentSink", RejectedSink)
    summary = await _collect(db_session, fetch)

    assert summary == CollectSummary(sources=1, new=2, duplicate=0, failed=1)
    assert fetched == ["http://bad/feed", "http://good/feed"]  # 같은 값은 다시 넣지 않는다
    # 다른 커넥션에서 본다: 첫 소스는 먼저 넣은 글(A)까지 통째로 롤백됐고, 둘째 소스의 글은
    # 커밋돼 있다. 같은 글인데 주인이 둘째 소스라는 것이 첫 소스 분이 남지 않았다는 증거다.
    rows = (await verify_session.execute(select(Content.source_id, Content.title))).all()
    assert sorted(rows) == [(good, "A"), (good, "B")]


async def test_feed_entry_with_unstorable_characters_is_collected(db_session, verify_session):
    """NUL·짝 없는 서로게이트가 든 글도 수집된다 — 그 글자만 빠지고, 수집이 죽지 않는다.

    예전엔 이런 글 하나가 INSERT에서 DBAPIError(invalid byte sequence for encoding "UTF8":
    0x00)를 내 뒤 소스 수집과 그날의 요약을 멈췄고, 글이 피드에 남아 있는 동안 매일 반복됐다.
    """
    await _seed_source(db_session)
    await db_session.commit()
    feed = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>
<item><title>N&#0;UL</title><link>https://e.com/nul</link>
<description>body&#0; one</description></item>
<item><title>Raw\x00</title><link>https://e.com/raw</link>
<description>body\x00 two</description></item>
<item><title>Surrogate</title><link>https://e.com/surrogate</link>
<description>body&#xD800; three</description></item>
<item><title>Clean</title><link>https://e.com/clean</link>
<description>body four</description></item>
</channel></rss>"""

    async def fetch(url: str) -> bytes:
        return feed

    summary = await _collect(db_session, fetch)
    rerun = await _collect(db_session, fetch)

    assert summary == CollectSummary(sources=1, new=4, duplicate=0, failed=0)
    assert rerun == CollectSummary(sources=1, new=0, duplicate=4, failed=0)
    rows = (
        await verify_session.execute(select(Content.title, Content.content).order_by(Content.id))
    ).all()
    assert rows == [
        ("NUL", "body one"),
        ("Raw", "body two"),
        ("Surrogate", "body three"),
        ("Clean", "body four"),
    ]


async def test_collect_rerun_is_idempotent_and_stores_normalized_url(db_session):
    await _seed_source(db_session)
    await db_session.commit()

    async def fetch(url: str) -> bytes:
        return FEED

    await _collect(db_session, fetch)
    second = await _collect(db_session, fetch)

    assert (second.new, second.duplicate) == (0, 2)
    urls = set(await db_session.scalars(select(Content.original_url)))
    assert urls == {"https://e.com/a", "https://e.com/b"}  # 추적 쿼리 제거


async def test_collect_rerun_sends_no_insert(db_session, db_engine):
    """전부 이미 있는 글이면 두 번째 실행은 INSERT를 한 건도 보내지 않는다.

    예전엔 글마다 본문을 실은 INSERT ... ON CONFLICT DO NOTHING을 보냈다. 이제는 피드당
    조회 한 번으로 걸러 낸다. 집계(new·duplicate)는 전과 같다.
    """
    await _seed_source(db_session, "http://one/feed")
    await _seed_source(db_session, "http://two/feed")
    await db_session.commit()

    async def fetch(url: str) -> bytes:
        return FEED

    with capture_statements(db_engine) as first_log:
        first = await _collect(db_session, fetch)
    with capture_statements(db_engine) as second_log:
        second = await _collect(db_session, fetch)

    assert first == CollectSummary(sources=2, new=2, duplicate=2, failed=0)
    assert len(first_log.starting_with("INSERT INTO contents")) == 2  # 새 글 2건만
    assert second == CollectSummary(sources=2, new=0, duplicate=4, failed=0)
    assert second_log.starting_with("INSERT INTO contents") == []
    # 확인 조회는 피드당 한 번 (소스 목록 조회는 FROM sources라 여기에 잡히지 않는다)
    lookups = [s for s, _ in second_log.statements if "FROM contents" in s]
    assert len(lookups) == 2


async def test_collect_inserts_only_the_new_items_of_a_feed(db_session, db_engine):
    """있는 글 2건 + 새 글 1건인 피드 → INSERT는 새 글 1건만.

    충돌한 INSERT가 contents.id 시퀀스를 태우지 않는다는 것도 함께 본다: 새 글의 id가
    바로 다음 번호(3)다. 예전처럼 있는 글 2건을 INSERT로 보냈다면 5가 된다.
    """
    await _seed_source(db_session)
    await db_session.commit()
    grown = FEED.replace(
        b"</channel>",
        b"<item><title>C</title><link>https://e.com/c</link>"
        b"<description>body c</description></item></channel>",
    )

    async def first(url: str) -> bytes:
        return FEED

    async def second(url: str) -> bytes:
        return grown

    await _collect(db_session, first)
    with capture_statements(db_engine) as log:
        summary = await _collect(db_session, second)

    assert (summary.new, summary.duplicate) == (1, 2)
    assert len(log.starting_with("INSERT INTO contents")) == 1
    rows = (await db_session.execute(select(Content.id, Content.original_url))).all()
    assert sorted(rows) == [(1, "https://e.com/a"), (2, "https://e.com/b"), (3, "https://e.com/c")]


async def test_items_sharing_url_or_hash_within_one_feed_are_stored_once(db_session):
    """같은 피드 안에서 URL이나 본문이 겹치는 항목 — 조회 시점엔 둘 다 "없는 글"이다.

    조회로는 걸러지지 않고 INSERT의 ON CONFLICT DO NOTHING이 흡수한다. new는 조회가 아니라
    INSERT가 실제로 쓴 행 수라서, 겹친 항목은 duplicate로 집계된다.
    """
    await _seed_source(db_session)
    await db_session.commit()
    feed = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>
<item><title>A</title><link>https://e.com/a</link><description>body a</description></item>
<item><title>A again</title><link>https://e.com/a?utm_source=x</link>
<description>body a, edited</description></item>
<item><title>A mirror</title><link>https://e.com/mirror</link>
<description>body a</description></item>
<item><title>B</title><link>https://e.com/b</link><description>body b</description></item>
</channel></rss>"""

    async def fetch(url: str) -> bytes:
        return feed

    summary = await _collect(db_session, fetch)

    assert (summary.new, summary.duplicate) == (2, 2)  # 같은 URL 1건 + 같은 본문 1건이 중복
    titles = list(await db_session.scalars(select(Content.title).order_by(Content.id)))
    assert titles == ["A", "B"]  # 먼저 나온 항목이 남는다

    rerun = await _collect(db_session, fetch)
    assert (rerun.new, rerun.duplicate) == (0, 4)


async def test_item_inserted_by_another_run_after_the_lookup_is_counted_duplicate(
    db_session, verify_session, monkeypatch
):
    """조회와 INSERT 사이에 다른 실행이 같은 글을 넣은 경우 — ON CONFLICT가 막는다.

    fetch 시점에 다른 커넥션으로 글 하나를 먼저 넣는 것으로는 경합이 되지 않는다(조회가
    그 뒤라 걸러진다). 그래서 조회가 끝난 직후에 끼워 넣는다: find_existing을 감싸
    결과를 받은 다음 다른 커넥션이 같은 URL의 글을 커밋한다.
    """
    from app.collect import pipeline as collect_pipeline
    from app.collect.repository import SqlContentSink

    source_id = await _seed_source(db_session)
    await db_session.commit()

    class RacedSink(SqlContentSink):
        async def find_existing(self, *, urls, content_hashes):
            found = await super().find_existing(urls=urls, content_hashes=content_hashes)
            await verify_session.execute(
                Content.__table__.insert().values(
                    source_id=source_id,
                    title="from another run",
                    content="other body",
                    original_url="https://e.com/a",
                    content_hash="other-hash",
                )
            )
            return found

    async def fetch(url: str) -> bytes:
        return FEED

    monkeypatch.setattr(collect_pipeline, "SqlContentSink", RacedSink)
    summary = await _collect(db_session, fetch)

    assert (summary.new, summary.duplicate) == (1, 1)  # A는 충돌, B만 새 글
    titles = set(await verify_session.scalars(select(Content.title)))
    assert titles == {"from another run", "B"}


async def test_edited_article_with_same_url_is_not_collected_again(db_session):
    """본문이 수정돼 해시가 달라져도 URL이 같으면 같은 글 → 재요약·중복 수록 방지."""
    await _seed_source(db_session)
    await db_session.commit()
    edited = FEED.replace(b"body a", b"body a (typo fixed)")

    async def first(url: str) -> bytes:
        return FEED

    async def second(url: str) -> bytes:
        return edited

    await _collect(db_session, first)
    summary = await _collect(db_session, second)

    assert (summary.new, summary.duplicate) == (0, 2)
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
    result = await _embed(db_session, provider, batch_size=1)
    assert result == EmbedResult(embedded=2, failed_batches=1)

    healed = await _embed(db_session, provider, batch_size=1)
    assert healed == EmbedResult(embedded=1, failed_batches=0)  # NULL로 남은 1건만 다시


async def test_wrong_dimension_vectors_are_not_written(db_session):
    """차원이 컬럼과 다르면 DB 오류로 파이프라인을 멈추는 대신 실패한 배치로 센다."""
    await _seed_summarized(db_session, keywords=["k"], key="d", published_at=NOW)
    await db_session.commit()

    class WrongDim:
        async def embed(self, texts: list[str]) -> list[list[float]]:
            return [[0.1] * 8 for _ in texts]

    result = await _embed(db_session, WrongDim())
    assert result == EmbedResult(embedded=0, failed_batches=1)


# --- 임베딩: 실행당 상한 · 배치 저장 ------------------------------------------


async def _seed_numbered_summaries(session, n: int) -> list[int]:
    """요약 n건을 만들고 summary_id를 만든 순서(id 오름차순)로 돌려준다.

    요약문은 "s<번호>"다 — NumberedEmbedder가 그 번호를 벡터 첫 칸에 넣으므로,
    "어느 벡터가 어느 행에 저장됐는가"를 확인할 수 있다.
    """
    ids = []
    for i in range(n):
        content_id = await _seed_summarized(session, keywords=["k"], key=f"n{i}", published_at=NOW)
        summary = await session.scalar(select(Summary).where(Summary.content_id == content_id))
        summary.summary = f"s{i}"
        ids.append(summary.id)
    await session.commit()
    return ids


class NumberedEmbedder:
    """요약문 "s<번호>" → 첫 칸이 그 번호인 벡터. 받은 배치를 그대로 적어 둔다."""

    def __init__(self) -> None:
        self.batches: list[list[str]] = []

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.batches.append(list(texts))
        return [_vec(float(text[1:])) for text in texts]


async def _embedded_ids(session) -> list[int]:
    stmt = select(Summary.id).where(Summary.embedding.is_not(None)).order_by(Summary.id)
    return list(await session.scalars(stmt))


async def test_embedding_stops_at_batch_limit_and_next_run_continues(db_session, verify_session):
    """대기 5건·상한 3건 → 첫 실행은 최신 3건만, 두 번째 실행이 나머지 2건을 끝낸다."""
    ids = await _seed_numbered_summaries(db_session, 5)
    provider = NumberedEmbedder()

    first = await _embed(db_session, provider, batch_limit=3, batch_size=2)

    assert first == EmbedResult(embedded=3, failed_batches=0)
    # 최신부터 정해진 순서로: [4, 3] 한 배치, [2] 한 배치 — 상한을 넘겨 부르지 않는다
    assert provider.batches == [["s4", "s3"], ["s2"]]
    assert await _embedded_ids(verify_session) == ids[2:]  # 커밋된 것만 본다

    second = await _embed(db_session, provider, batch_limit=3, batch_size=2)

    assert second == EmbedResult(embedded=2, failed_batches=0)
    assert provider.batches[2:] == [["s1", "s0"]]  # 이미 채운 3건은 다시 보내지 않는다
    assert await _embedded_ids(verify_session) == ids

    third = await _embed(db_session, provider, batch_limit=3, batch_size=2)
    assert third == EmbedResult(embedded=0, failed_batches=0)  # 두 번 더 돌려도 할 일이 없다
    assert len(provider.batches) == 3


async def test_embedding_batch_is_written_with_one_statement(db_session, db_engine, verify_session):
    """배치 하나 = UPDATE 문 하나(executemany). 행마다 문을 보내지 않는다.

    문 수만 줄이고 벡터를 엉뚱한 행에 쓰면 안 되므로, 행마다 자기 벡터가 들어갔는지도 본다.
    """
    ids = await _seed_numbered_summaries(db_session, 5)

    with capture_statements(db_engine) as log:
        result = await _embed(db_session, NumberedEmbedder(), batch_size=3)

    assert result == EmbedResult(embedded=5, failed_batches=0)
    updates = log.starting_with("UPDATE summaries")
    assert len(updates) == 2  # 배치 2개(3건 + 2건) → 문 2개. 예전엔 행 수만큼(5개)
    assert all(executemany for _, executemany in updates)

    rows = (await verify_session.execute(select(Summary.id, Summary.embedding))).all()
    assert len(rows) == 5
    for summary_id, embedding in rows:
        assert embedding[0] == float(ids.index(summary_id))  # "s<i>"의 벡터가 i번째 요약에


# --- 다이제스트: 선정 · 발송 멱등성 ------------------------------------------


async def _send(session, sender, **overrides) -> DigestResult:
    params: dict = dict(
        sender=sender,
        user_email=EMAIL,
        digest_date=TODAY,
        clock=lambda: NOW,
        # UTC로 두면 후보 기간의 시작이 (TODAY - candidate_days) 0시 UTC = NOW - candidate_days다
        timezone="UTC",
        strategy="jaccard",
        top_n=5,
        candidate_days=7,
        lock_timeout_seconds=60.0,
    )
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

    assert (first.status, first.items) == ("sent", 1)
    assert second == DigestResult(status="already_sent", digest_id=first.digest_id)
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

    assert result == DigestResult(status="sent", digest_id=digest.id, items=1)
    assert await _count(db_session, Digest) == 1
    assert len(sender.sent) == 1


async def test_no_match_skips_digest(db_session):
    await _seed_summarized(db_session, keywords=["스포츠"], key="n", published_at=NOW)
    await _seed_user(db_session, ["docker"])
    sender = FakeEmailSender()

    result = await _send(db_session, sender)

    assert result == DigestResult(status="skipped_no_items")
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


async def _set_collected_at(session, content_id: int, collected_at: datetime) -> None:
    await session.execute(
        Content.__table__.update().where(Content.id == content_id).values(collected_at=collected_at)
    )


async def test_undated_content_collected_before_window_is_excluded(db_session):
    """발행일이 없다고 기간 제한을 면제받지 않는다 — 수집 시각이 기간 밖이면 제외."""
    fresh = await _seed_summarized(
        db_session, keywords=["docker"], key="fresh", published_at=NOW - timedelta(days=1)
    )
    old = await _seed_summarized(db_session, keywords=["docker"], key="old", published_at=None)
    await _set_collected_at(db_session, old, NOW - timedelta(days=30))
    edge = await _seed_summarized(db_session, keywords=["docker"], key="edge", published_at=None)
    await _set_collected_at(db_session, edge, NOW - timedelta(days=6))
    await _seed_user(db_session, ["docker"])

    await _send(db_session, FakeEmailSender(), candidate_days=7)

    picked = set(await db_session.scalars(select(DigestItem.content_id)))
    assert picked == {fresh, edge}


async def test_top_n_selection_order_and_score_snapshot(db_session, verify_session):
    """매칭 6건 중 상위 5건만, 점수 내림차순·동점은 최신순으로 담기고 점수가 기록된다.

    시드 순서를 기대 순서와 다르게 섞는다 — 삽입 순서가 우연히 정답이 되지 않게.
    관심사 {docker, python} 기준 Jaccard: 둘 다=1.0, +aws=2/3, docker만=1/2, docker+aws=1/3.
    """
    hour = timedelta(hours=1)
    dropped = await _seed_summarized(
        db_session, keywords=["docker", "aws"], key="f", published_at=NOW - 48 * hour
    )
    half_old = await _seed_summarized(
        db_session, keywords=["docker"], key="c", published_at=NOW - 2 * hour
    )
    third = await _seed_summarized(
        db_session, keywords=["docker", "aws"], key="e", published_at=NOW - 24 * hour
    )
    half_new = await _seed_summarized(
        db_session, keywords=["docker"], key="b", published_at=NOW - 1 * hour
    )
    two_thirds = await _seed_summarized(
        db_session, keywords=["docker", "python", "aws"], key="d", published_at=NOW - 72 * hour
    )
    full = await _seed_summarized(
        db_session, keywords=["docker", "python"], key="a", published_at=NOW - 96 * hour
    )
    await _seed_user(db_session, ["docker", "python"])

    result = await _send(db_session, FakeEmailSender(), top_n=5)

    assert result.items == 5
    rows = (
        await verify_session.execute(
            select(DigestItem.content_id, DigestItem.score).order_by(DigestItem.id)
        )
    ).all()
    assert [r.content_id for r in rows] == [full, two_thirds, half_new, half_old, third]
    assert [r.score for r in rows] == pytest.approx([1.0, 2 / 3, 0.5, 0.5, 1 / 3])
    assert dropped not in {r.content_id for r in rows}  # 동점에서 더 오래된 글이 밀린다


# --- 다이제스트: 유저별 직렬화 (겹쳐 도는 실행) -------------------------------
# 두 세션(=두 커넥션)으로 본체를 동시에 돌린다. 한 세션으로는 겹침을 만들 수 없다.
# 결과는 verify_session(별도 커넥션, 커밋된 것만 보임)으로 확인한다.


class SlowSender:
    """발송에 시간이 걸리는 sender. 그 사이에 다른 실행이 끼어들 틈을 만든다.

    락이 없으면 두 실행이 모두 "pending"을 보고 여기까지 와서 sent가 2건이 된다.
    """

    def __init__(self, delay: float = 0.2) -> None:
        self.sent: list[str] = []
        self._delay = delay

    async def send(self, *, to: str, subject: str, text: str, html: str | None = None) -> None:
        await asyncio.sleep(self._delay)
        self.sent.append(subject)


async def _send_concurrently(db_engine, sender, *overrides_per_run: dict) -> list:
    """실행마다 세션을 따로 열어 build_and_send를 동시에 돌린다. 예외도 결과로 돌려준다."""
    maker = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)

    async def run(overrides: dict):
        async with maker() as session:
            return await _send(session, sender, **overrides)

    return await asyncio.gather(*(run(o) for o in overrides_per_run), return_exceptions=True)


async def _digest_rows(verify_session) -> list[tuple]:
    rows = await verify_session.execute(
        select(Digest.digest_date, Digest.status).order_by(Digest.digest_date)
    )
    return [tuple(r) for r in rows]


async def test_overlapping_sends_of_a_pending_digest_send_once(
    db_session, db_engine, verify_session
):
    """발송 실패로 pending이 남은 뒤, 같은 날짜의 실행 두 개가 겹쳐도 메일은 한 통.

    (user_id, digest_date) UNIQUE는 "두 번째 행"만 막는다. 이미 있는 pending 행을 둘이
    함께 읽고 함께 보내는 것은 막지 못한다 — 유저별 락이 막는다.
    """
    await _seed_summarized(db_session, keywords=["docker"], key="m", published_at=NOW)
    await _seed_user(db_session, ["docker"])
    with pytest.raises(EmailError):
        await _send(db_session, FailingSender())
    await db_session.rollback()
    sender = SlowSender()

    results = await _send_concurrently(db_engine, sender, {}, {})

    assert sorted(r.status for r in results) == ["already_sent", "sent"]
    assert len(sender.sent) == 1
    assert await _digest_rows(verify_session) == [(TODAY, "sent")]


async def test_overlapping_first_builds_for_same_date_do_not_raise(
    db_session, db_engine, verify_session
):
    # 둘 다 "그날 다이제스트 없음"에서 출발. 락이 없으면 진 쪽이 UNIQUE 위반(IntegrityError)
    # 으로 죽는다 — 진 쪽도 정상 결과(already_sent)로 끝나야 한다.
    await _seed_summarized(db_session, keywords=["docker"], key="m", published_at=NOW)
    await _seed_user(db_session, ["docker"])
    sender = SlowSender()

    results = await _send_concurrently(db_engine, sender, {}, {})

    assert sorted(r.status for r in results) == ["already_sent", "sent"]  # 예외 없음
    assert len({r.digest_id for r in results}) == 1  # 같은 다이제스트를 가리킨다
    assert len(sender.sent) == 1
    assert await _digest_rows(verify_session) == [(TODAY, "sent")]


async def test_overlapping_builds_for_different_dates_do_not_share_items(
    db_session, db_engine, verify_session
):
    # 날짜가 다르면 digests 행도 달라 행 락·UNIQUE로는 겹침을 알 수 없다. 락이 없으면 둘 다
    # 상대의 커밋 전 digest_items를 못 보고 같은 글을 골라, 같은 글이 메일 두 통에 실린다.
    ids = [
        await _seed_summarized(db_session, keywords=["docker"], key=key, published_at=NOW)
        for key in ("a", "b")
    ]
    await _seed_user(db_session, ["docker"])
    sender = SlowSender()
    yesterday = TODAY - timedelta(days=1)

    results = await _send_concurrently(db_engine, sender, {}, {"digest_date": yesterday})

    # 먼저 락을 잡은 쪽이 두 글을 모두 가져가고, 나중 쪽은 남은 후보가 없다
    assert sorted(r.status for r in results) == ["sent", "skipped_no_items"]
    assert len(sender.sent) == 1
    listed = list(await verify_session.scalars(select(DigestItem.content_id)))
    assert sorted(listed) == sorted(ids)  # 글마다 정확히 한 번


# --- 다이제스트: 락 대기 상한 --------------------------------------------------


class HeldSender:
    """발송에 들어가면 알리고, 풀어 줄 때까지 돌아오지 않는 sender.

    "다른 실행이 락을 쥔 채 발송 중"인 순간을 시간에 기대지 않고 만든다.
    """

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.sending = asyncio.Event()
        self.release = asyncio.Event()

    async def send(self, *, to: str, subject: str, text: str, html: str | None = None) -> None:
        self.sending.set()
        await self.release.wait()
        self.sent.append(subject)


async def test_lock_timeout_is_a_retryable_error_and_the_holder_is_unaffected(
    db_session, db_engine, verify_session
):
    """락을 상한 안에 못 잡으면 재시도 가능한 오류로 끝나고, 락을 쥔 실행은 그대로 끝난다.

    전에는 기다리는 문이라 끝이 잡 타임아웃(1,800초)이었다. 오류가 EmailError 계열이어야
    잡이 결정론적 백오프로 재시도한다(app/worker.py build_and_send_digest).
    """
    await _seed_summarized(db_session, keywords=["docker"], key="m", published_at=NOW)
    await _seed_user(db_session, ["docker"])
    await db_session.commit()
    maker = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)
    sender = HeldSender()

    async def holder_run() -> DigestResult:
        async with maker() as session:
            return await _send(session, sender)

    holder = asyncio.create_task(holder_run())
    await asyncio.wait_for(sender.sending.wait(), timeout=5)  # 락을 쥐고 발송 중

    async with maker() as late:
        with pytest.raises(DigestLockTimeoutError) as excinfo:
            await _send(late, FakeEmailSender(), lock_timeout_seconds=0.1)
    # 발송 실패(EmailError)와는 다른 유형이다 — 잡이 둘을 함께 잡아 재시도로 옮긴다
    assert not isinstance(excinfo.value, EmailError)
    assert "0.1초" in str(excinfo.value)
    # 못 잡은 쪽은 아무것도 만들지 않았다 — 락을 쥔 실행의 다이제스트는 아직 커밋 전
    assert await _digest_rows(verify_session) == []

    sender.release.set()
    result = await asyncio.wait_for(holder, timeout=5)

    assert result.status == "sent"
    assert len(sender.sent) == 1
    assert await _digest_rows(verify_session) == [(TODAY, "sent")]

    # 재시도(잡이 백오프 뒤 다시 부른다): 그새 보냈으므로 already_sent — 두 번 보내지 않는다
    retry_sender = FakeEmailSender()
    async with maker() as retry:
        retried = await _send(retry, retry_sender, lock_timeout_seconds=0.1)
    assert retried.status == "already_sent"
    assert retry_sender.sent == []


async def test_lock_wait_within_the_bound_proceeds_after_the_holder(
    db_session, db_engine, verify_session
):
    # 상한은 "정상적인 발송 한 번"보다 길다 — 그 안에 풀리면 오류 없이 이어서 처리한다.
    await _seed_summarized(db_session, keywords=["docker"], key="m", published_at=NOW)
    await _seed_user(db_session, ["docker"])
    await db_session.commit()
    sender = SlowSender(delay=0.3)

    results = await _send_concurrently(
        db_engine, sender, {"lock_timeout_seconds": 5.0}, {"lock_timeout_seconds": 5.0}
    )

    assert sorted(r.status for r in results) == ["already_sent", "sent"]
    assert len(sender.sent) == 1


# --- 다이제스트: 밀린 pending · 빈 다이제스트 · 후보 기간 기준 -----------------


class FlakySender:
    """정해진 순번의 발송만 실패한다(1부터). 성공한 발송의 제목을 순서대로 적어 둔다."""

    def __init__(self, *, fail_on: set[int]) -> None:
        self.sent: list[str] = []
        self._fail_on = fail_on
        self._calls = 0

    async def send(self, *, to: str, subject: str, text: str, html: str | None = None) -> None:
        self._calls += 1
        if self._calls in self._fail_on:
            raise EmailError("smtp down")
        self.sent.append(subject)


async def _leave_pending_digest(session, *, digest_date: date, key: str) -> int:
    """digest_date에 "발송이 끝내 실패한" 다이제스트를 남긴다. 담긴 글의 id를 돌려준다."""
    published = datetime.combine(digest_date, datetime.min.time(), tzinfo=UTC)
    content_id = await _seed_summarized(
        session, keywords=["docker"], key=key, published_at=published
    )
    await session.commit()
    with pytest.raises(EmailError):
        await _send(session, FailingSender(), digest_date=digest_date)
    await session.rollback()
    return content_id


async def test_leftover_pending_digest_is_resent_before_todays(db_session, verify_session):
    """어제 발송이 끝내 실패한 다이제스트는 오늘 실행이 먼저 다시 보낸다.

    그 글들은 "이미 수록됨"이라 오늘의 후보에서 빠진다 — 다시 보내지 않으면 어느 메일에도
    실리지 않는다. 다시 보내는 것은 어제 고른 항목 그대로이고(스냅샷), 날짜도 어제다.
    """
    await _seed_user(db_session, ["docker"])
    yesterday = TODAY - timedelta(days=1)
    old = await _leave_pending_digest(db_session, digest_date=yesterday, key="old")
    new = await _seed_summarized(db_session, keywords=["docker"], key="new", published_at=NOW)
    await db_session.commit()
    sender = FakeEmailSender()

    result = await _send(db_session, sender)

    assert (result.status, result.items, result.resent) == ("sent", 1, 1)
    assert result.as_dict()["resent"] == 1
    assert [m.subject for m in sender.sent] == [
        "[lede] 2026-12-09 다이제스트 (1건)",  # 오래된 것부터
        "[lede] 2026-12-10 다이제스트 (1건)",
    ]
    assert await _digest_rows(verify_session) == [(yesterday, "sent"), (TODAY, "sent")]
    rows = await verify_session.execute(
        select(Digest.digest_date, DigestItem.content_id)
        .join(DigestItem, DigestItem.digest_id == Digest.id)
        .order_by(Digest.digest_date)
    )
    assert [tuple(r) for r in rows] == [(yesterday, old), (TODAY, new)]  # 하루 한 통, 항목 그대로


@pytest.mark.parametrize(("age_days", "resent"), [(7, True), (8, False)])
async def test_leftover_pending_is_resent_only_within_candidate_days(
    db_session, verify_session, age_days, resent
):
    # 다시 보내는 범위는 후보 기간과 같다(candidate_days=7). 그보다 오래된 pending은
    # 보내지 않고 그대로 둔다 — 몇 주 전 날짜의 메일이 갑자기 도착하지 않게.
    await _seed_user(db_session, ["docker"])
    old_date = TODAY - timedelta(days=age_days)
    await _leave_pending_digest(db_session, digest_date=old_date, key="old")
    sender = FakeEmailSender()

    result = await _send(db_session, sender, candidate_days=7)

    assert result.status == "skipped_no_items"  # 오늘 새로 실을 글은 없다
    assert len(sender.sent) == (1 if resent else 0)
    assert await _digest_rows(verify_session) == [(old_date, "sent" if resent else "pending")]


async def test_resent_leftover_is_not_sent_again_when_todays_send_fails(db_session, verify_session):
    # 밀린 것은 보내자마자 sent로 커밋한다. 뒤이은 오늘 발송이 실패해 잡이 재시도돼도
    # 밀린 것을 한 번 더 보내지 않는다.
    await _seed_user(db_session, ["docker"])
    yesterday = TODAY - timedelta(days=1)
    await _leave_pending_digest(db_session, digest_date=yesterday, key="old")
    await _seed_summarized(db_session, keywords=["docker"], key="new", published_at=NOW)
    await db_session.commit()
    sender = FlakySender(fail_on={2})

    with pytest.raises(EmailError):
        await _send(db_session, sender)
    await db_session.rollback()
    assert await _digest_rows(verify_session) == [(yesterday, "sent"), (TODAY, "pending")]

    result = await _send(db_session, sender)  # 잡 재시도

    assert (result.status, result.resent) == ("sent", None)
    assert sender.sent == [
        "[lede] 2026-12-09 다이제스트 (1건)",
        "[lede] 2026-12-10 다이제스트 (1건)",
    ]


async def test_empty_pending_digest_is_deleted_instead_of_sent(db_session, verify_session):
    """항목이 모두 사라진 pending 다이제스트는 "(0건)" 메일로 나가지 않는다.

    글이 삭제되면 digest_items가 CASCADE로 함께 사라진다. 빈 다이제스트는 지우고, 그 날짜는
    "아직 안 만듦"으로 돌아가 선정부터 다시 한다.
    """
    await _seed_user(db_session, ["docker"])
    gone = await _leave_pending_digest(db_session, digest_date=TODAY, key="gone")
    await db_session.execute(Content.__table__.delete().where(Content.id == gone))
    await db_session.commit()
    sender = FakeEmailSender()

    result = await _send(db_session, sender)

    assert result == DigestResult(status="skipped_no_items")
    assert sender.sent == []
    assert await _digest_rows(verify_session) == []  # sent로 남지 않는다

    # 같은 날 뒤늦게 글이 들어오면 그 날짜의 다이제스트를 새로 만든다 (하루 한 통은 그대로)
    late = await _seed_summarized(db_session, keywords=["docker"], key="late", published_at=NOW)
    await db_session.commit()
    again = await _send(db_session, sender)
    assert (again.status, again.items) == ("sent", 1)
    assert [m.subject for m in sender.sent] == ["[lede] 2026-12-10 다이제스트 (1건)"]
    assert list(await verify_session.scalars(select(DigestItem.content_id))) == [late]


async def test_empty_leftover_digest_is_deleted_and_todays_still_goes_out(
    db_session, verify_session
):
    await _seed_user(db_session, ["docker"])
    yesterday = TODAY - timedelta(days=1)
    gone = await _leave_pending_digest(db_session, digest_date=yesterday, key="gone")
    await db_session.execute(Content.__table__.delete().where(Content.id == gone))
    await _seed_summarized(db_session, keywords=["docker"], key="new", published_at=NOW)
    await db_session.commit()
    sender = FakeEmailSender()

    result = await _send(db_session, sender)

    assert (result.status, result.resent) == ("sent", None)
    assert [m.subject for m in sender.sent] == ["[lede] 2026-12-10 다이제스트 (1건)"]
    assert await _digest_rows(verify_session) == [(TODAY, "sent")]


async def test_candidate_window_is_anchored_to_digest_date_not_run_time(db_session):
    # 지난 날짜를 다시 돌리면 "그 날짜 기준 최근 N일"로 고른다. 실행 시각 기준이었다면
    # 10일 전 글은 어느 날짜로 돌려도 후보 기간(7일) 밖이다.
    old = await _seed_summarized(
        db_session, keywords=["docker"], key="old", published_at=NOW - timedelta(days=10)
    )
    await _seed_user(db_session, ["docker"])
    sender = FakeEmailSender()

    today = await _send(db_session, sender)  # 오늘 기준: 10일 전 글은 기간 밖
    past = await _send(db_session, sender, digest_date=TODAY - timedelta(days=5))

    assert today.status == "skipped_no_items"
    assert (past.status, past.items) == ("sent", 1)
    assert list(await db_session.scalars(select(DigestItem.content_id))) == [old]


async def test_sent_at_is_taken_after_the_send_returns(db_session, verify_session):
    # 잡 시작 시각을 찍으면 발송에 걸린 시간만큼 이르다. clock은 발송 뒤에 불려야 한다.
    await _seed_summarized(db_session, keywords=["docker"], key="m", published_at=NOW)
    await _seed_user(db_session, ["docker"])
    sender = FakeEmailSender()
    after_send = datetime(2026, 12, 10, 0, 5, tzinfo=UTC)
    sent_count_when_clock_ran: list[int] = []

    def clock() -> datetime:
        sent_count_when_clock_ran.append(len(sender.sent))
        return after_send

    await _send(db_session, sender, clock=clock)

    assert sent_count_when_clock_ran == [1]  # 발송이 끝난 뒤에 한 번
    assert await verify_session.scalar(select(Digest.sent_at)) == after_send


# --- 다이제스트: 임베딩 전략 -------------------------------------------------


async def _set_embedding(session, content_id: int, vector: list[float]) -> None:
    await session.execute(
        Summary.__table__.update().where(Summary.content_id == content_id).values(embedding=vector)
    )


async def test_embedding_strategy_selects_by_cosine_and_sends_once(db_session, verify_session):
    """임베딩 전략 전 구간: 저장된 벡터로 고르고, 임베딩 없는 글은 빼고, 재실행은 발송 0회.

    키워드를 일부러 반대로 둔다 — 임베딩이 있는 두 글은 관심사와 키워드가 안 겹치고,
    임베딩이 없는 글만 겹친다. Jaccard로 골랐다면 결과가 정반대여야 한다.
    """
    near = await _seed_summarized(db_session, keywords=["스포츠"], key="near", published_at=NOW)
    far = await _seed_summarized(db_session, keywords=["스포츠"], key="far", published_at=NOW)
    no_vector = await _seed_summarized(db_session, keywords=["docker"], key="nv", published_at=NOW)
    await _set_embedding(db_session, far, _vec(0.0, 1.0))  # 먼 글을 먼저 저장(순서 우연 방지)
    await _set_embedding(db_session, near, _vec(0.9, 0.1))
    await _seed_user(db_session, ["docker"])
    embedder = FakeEmbeddingProvider(mapping={"docker": _vec(1.0, 0.0)}, dim=EMBEDDING_DIM)
    sender = FakeEmailSender()

    first = await _send(db_session, sender, strategy="embedding", embedding_provider=embedder)
    second = await _send(db_session, sender, strategy="embedding", embedding_provider=embedder)

    assert (first.status, first.items) == ("sent", 2)
    rows = (
        await verify_session.execute(
            select(DigestItem.content_id, DigestItem.score).order_by(DigestItem.id)
        )
    ).all()
    assert [r.content_id for r in rows] == [near, far]  # 코사인 내림차순
    assert no_vector not in {r.content_id for r in rows}  # embedding NULL은 후보가 아니다
    # vector 컬럼은 float4라 0.9·0.1이 미세하게 달라진다 → 근사 비교
    assert [r.score for r in rows] == pytest.approx([0.9 / (0.82**0.5), 0.0], abs=1e-6)

    assert second == DigestResult(status="already_sent", digest_id=first.digest_id)
    assert len(sender.sent) == 1  # 중복 발송 0회
    assert embedder.call_count == 1  # 재실행은 다시 고르지 않는다 → 관심사 임베딩도 안 부른다
    assert await _count(verify_session, Digest) == 1


class DownEmbedder:
    """관심사 임베딩이 실패하는 provider (공급자 장애)."""

    def __init__(self) -> None:
        self.call_count = 0

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.call_count += 1
        raise EmbeddingError("ollama down")


async def test_interest_embedding_failure_raises_and_leaves_nothing_then_retry_sends(
    db_session, verify_session
):
    """관심사 임베딩이 실패하면 EmbeddingError가 올라가고, 재시도가 그날 다이제스트를 보낸다.

    본체가 이 오류를 삼키거나 "글 없음"으로 바꾸면 그날 다이제스트는 재시도 없이 사라진다.
    올려 보내야 잡(app/worker.py)이 결정론적 백오프로 재시도한다. 실패 시점엔 아직 아무것도
    만들지 않았으므로 DB에 남는 것이 없어야 한다 — 반쯤 만든 다이제스트가 남으면 재시도가
    "이미 있음"으로 보고 빈 메일을 보낼 수 있다.
    """
    content = await _seed_summarized(db_session, keywords=["스포츠"], key="c", published_at=NOW)
    await _set_embedding(db_session, content, _vec(1.0, 0.0))
    await _seed_user(db_session, ["docker"])
    sender = FakeEmailSender()
    down = DownEmbedder()

    with pytest.raises(EmbeddingError):
        await _send(db_session, sender, strategy="embedding", embedding_provider=down)
    await db_session.rollback()

    assert down.call_count == 1
    assert sender.sent == []
    assert await _count(verify_session, Digest) == 0
    assert await _count(verify_session, DigestItem) == 0

    # 공급자가 돌아온 뒤의 재시도 — 같은 날짜로 처음부터 다시 고르고 발송한다
    healthy = FakeEmbeddingProvider(mapping={"docker": _vec(1.0, 0.0)}, dim=EMBEDDING_DIM)
    result = await _send(db_session, sender, strategy="embedding", embedding_provider=healthy)

    assert (result.status, result.items) == ("sent", 1)
    assert len(sender.sent) == 1
    assert list(await verify_session.scalars(select(DigestItem.content_id))) == [content]


async def test_embedding_failure_does_not_affect_already_built_digest(db_session):
    """이미 만들어 둔 다이제스트의 발송 재시도는 임베딩을 다시 부르지 않는다.

    발송 실패 뒤의 재시도 시점에 임베딩 공급자가 죽어 있어도 발송은 된다 — 선정은 끝났다.
    """
    content = await _seed_summarized(db_session, keywords=["스포츠"], key="c", published_at=NOW)
    await _set_embedding(db_session, content, _vec(1.0, 0.0))
    await _seed_user(db_session, ["docker"])
    healthy = FakeEmbeddingProvider(mapping={"docker": _vec(1.0, 0.0)}, dim=EMBEDDING_DIM)
    with pytest.raises(EmailError):
        await _send(db_session, FailingSender(), strategy="embedding", embedding_provider=healthy)
    await db_session.rollback()

    down = DownEmbedder()
    sender = FakeEmailSender()
    result = await _send(db_session, sender, strategy="embedding", embedding_provider=down)

    assert (result.status, result.items) == ("sent", 1)
    assert down.call_count == 0
    assert len(sender.sent) == 1


async def test_embedding_strategy_breaks_ties_by_newest_then_cuts_at_top_n(
    db_session, verify_session
):
    """코사인 점수가 같으면 published_at 최신순, 그래도 같으면 id 순 (DESIGN §5 적용 정책 2).

    같은 벡터 다섯 건 + 점수가 낮은 한 건에서 top_n=3. 시드 순서를 기대 순서와 다르게 두고,
    한 건은 UPDATE로 물리적 위치를 뒤로 민다 — 삽입 순서나 DB가 돌려준 순서가 우연히
    정답이 되지 않게.
    """
    hour = timedelta(hours=1)
    same = _vec(1.0, 0.0)
    old = await _seed_summarized(db_session, keywords=[], key="old", published_at=NOW - 30 * hour)
    twin_a = await _seed_summarized(db_session, keywords=[], key="ta", published_at=NOW - 5 * hour)
    undated = await _seed_summarized(db_session, keywords=[], key="u", published_at=None)
    await _set_collected_at(db_session, undated, NOW)
    newest = await _seed_summarized(db_session, keywords=[], key="new", published_at=NOW - hour)
    twin_b = await _seed_summarized(db_session, keywords=[], key="tb", published_at=NOW - 5 * hour)
    lower = await _seed_summarized(db_session, keywords=[], key="low", published_at=NOW)
    for content_id in (twin_b, old, undated, newest, twin_a):
        await _set_embedding(db_session, content_id, same)
    await _set_embedding(db_session, lower, _vec(0.5, 0.5))  # 가장 최신이지만 점수가 낮다
    await _seed_user(db_session, ["docker"])
    embedder = FakeEmbeddingProvider(mapping={"docker": same}, dim=EMBEDDING_DIM)

    await _send(
        db_session, FakeEmailSender(), strategy="embedding", embedding_provider=embedder, top_n=3
    )

    picked = list(
        await verify_session.scalars(select(DigestItem.content_id).order_by(DigestItem.id))
    )
    # 최신 → 발행 시각이 같은 둘은 id가 작은 쪽. 더 오래된 글·발행일 없는 글·저점수 글은 잘린다
    assert picked == [newest, twin_a, twin_b]
    assert twin_a < twin_b


async def test_jaccard_full_tie_is_cut_by_content_id(db_session, verify_session):
    """점수·발행 시각이 모두 같은 글들의 top-N 경계는 id 순으로 정해진다(실행마다 같다)."""
    ids = [
        await _seed_summarized(db_session, keywords=["docker"], key=f"t{i}", published_at=NOW)
        for i in range(4)
    ]
    # 첫 글의 행을 UPDATE해 물리적 위치를 뒤로 민다 → ORDER BY 없는 조회라면 맨 뒤에 온다
    await db_session.execute(
        Summary.__table__.update().where(Summary.content_id == ids[0]).values(reading_time=9)
    )
    await db_session.execute(
        Content.__table__.update().where(Content.id == ids[0]).values(title="수정된 제목")
    )
    await _seed_user(db_session, ["docker"])

    await _send(db_session, FakeEmailSender(), top_n=2)

    picked = list(
        await verify_session.scalars(select(DigestItem.content_id).order_by(DigestItem.id))
    )
    assert picked == ids[:2]


async def test_missing_seed_user_is_reported_not_raised(db_session):
    result = await _send(db_session, FakeEmailSender())
    assert result == DigestResult(status="no_seed_user")


# --- 요약: 설정·인증 오류는 글의 실패가 아니다 (DESIGN §5 "LLM 오류 분류") --------


def _ollama(handler) -> OllamaProvider:
    """가짜 전송을 단 진짜 Ollama provider — 상태 코드 분류부터 파이프라인까지 한 번에 본다."""
    return OllamaProvider(transport=httpx.MockTransport(handler))


async def test_missing_model_never_fills_dead_letters_and_stops_at_first_call(
    db_session, verify_session
):
    """모델을 내려받지 않은 Ollama(404)로 나흘을 돌려도 dead-letter는 0건이다.

    예전 동작: 404가 영구 오류라 글마다 attempts가 올라 사흘째에 전부 park되고, 나흘째부터는
    실행마다 0건을 보고하며 멀쩡해 보였다 — 모델을 받은 뒤에도 그 글들은 요약되지 않았다.
    """
    await _seed_contents(db_session, 5)
    calls = 0

    def not_found(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(404, json={"error": "model 'exaone3.5:2.4b' not found"})

    provider = _ollama(not_found)
    try:
        for day in range(4):
            calls = 0
            result = await _summarize(db_session, provider, now=NOW + NEXT_RUN * day)
            # 첫 글에서 접는다 — 같은 답이 올 요청을 4번 더 보내지 않는다
            assert calls == 1
            assert result == SummarizeResult(deferred=5, config_error=True)
            assert await _count(verify_session, DeadLetter) == 0
    finally:
        await provider.aclose()

    # 모델을 받으면(설정을 고치면) 밀린 글이 전부 처리된다 — park된 글이 없다
    recovered = await _summarize(db_session, ScriptedProvider([]), now=NOW + NEXT_RUN * 4)
    assert recovered == SummarizeResult(summarized=5)


@pytest.mark.parametrize("status", [401, 403])
async def test_auth_failure_stops_the_batch_without_dead_letters(db_session, status):
    await _seed_contents(db_session, 4)
    calls = 0

    def rejected(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(status, json={"error": "invalid api key"})

    provider = _ollama(rejected)
    try:
        result = await _summarize(db_session, provider)
    finally:
        await provider.aclose()
    assert calls == 1
    assert result == SummarizeResult(deferred=4, config_error=True)
    assert await _count(db_session, DeadLetter) == 0


async def test_config_error_mid_batch_keeps_progress_and_logs_one_error(db_session, lede_log):
    await _seed_contents(db_session, 4)
    provider = ScriptedProvider(["ok", LLMConfigError("AuthenticationError: invalid x-api-key")])

    with lede_log.at_level("WARNING", logger="lede.summarize"):
        result = await _summarize(db_session, provider)

    assert provider.call_count == 2
    assert result == SummarizeResult(summarized=1, deferred=3, config_error=True)
    errors = _events(lede_log, "summarize_config_error")
    assert len(errors) == 1  # 글마다가 아니라 실행당 한 줄
    assert errors[0].levelname == "ERROR"
    assert "invalid x-api-key" in errors[0].error
    assert errors[0].deferred == 3


async def test_content_rejection_is_still_dead_lettered(db_session, verify_session):
    """400(글 때문에 거부)은 여전히 그 글의 실패다 — 설정 오류로 뭉뚱그리지 않는다."""
    ids = await _seed_contents(db_session, 2)

    def handler(request: httpx.Request) -> httpx.Response:
        if "제목0" in request.content.decode():
            return httpx.Response(400, json={"error": "bad request"})
        body = '{"summary_lines": ["요약"], "keywords": ["k"]}'
        return httpx.Response(200, json={"message": {"content": body}})

    provider = _ollama(handler)
    try:
        result = await _summarize(db_session, provider)
    finally:
        await provider.aclose()
    assert (result.summarized, result.failed, result.config_error) == (1, 1, False)
    assert await _dead_letter_rows(verify_session) == [(ids[0], 1)]


# --- 요약: 실패 원인 로그 · 429의 retry-after -----------------------------------


async def test_rate_limit_reports_retry_after_and_logs_the_cause(db_session, lede_log):
    await _seed_contents(db_session, 3)
    provider = ScriptedProvider(["ok", LLMRateLimitError("429 slow down", retry_after=42.0)])

    with lede_log.at_level("WARNING", logger="lede.summarize"):
        result = await _summarize(db_session, provider)

    # 잡이 이 값을 재시도 대기의 하한으로 쓴다(app/retry.py rate_limit_delay)
    assert (result.rate_limited, result.retry_after, result.deferred) == (True, 42.0, 2)
    [record] = _events(lede_log, "summarize_rate_limited")
    assert (record.retry_after, record.deferred) == (42.0, 2)
    assert "429 slow down" in record.error


async def test_transient_and_permanent_failures_are_logged_with_content_id(db_session, lede_log):
    """결과에는 건수만 있다 — 어느 글이 왜 미뤄지고 실패했는지는 로그에만 남는다."""
    ids = await _seed_contents(db_session, 3)
    provider = ScriptedProvider(
        [LLMTransientError("ReadTimeout: slow"), LLMError("invalid structured output: x"), "ok"]
    )

    with lede_log.at_level("WARNING", logger="lede.summarize"):
        await _summarize(db_session, provider)

    by_event = {getattr(r, "event", ""): r for r in lede_log.records}
    transient = by_event["summarize_transient_error"]
    assert (transient.content_id, transient.consecutive, transient.aborting) == (ids[0], 1, False)
    assert "ReadTimeout" in transient.error
    dead = by_event["summarize_dead_lettered"]
    assert (dead.content_id, dead.stage) == (ids[1], "llm")
    assert "invalid structured output" in dead.error
    # 본문은 로그에 싣지 않는다
    assert not any("본문" in str(vars(r)) for r in lede_log.records)


async def test_log_and_stored_error_are_bounded_for_a_huge_error_message(
    db_session, verify_session, lede_log
):
    """735 KB짜리 오류 문구가 와도 dead_letters.error는 2,000자, 로그는 500자다."""
    await _seed_contents(db_session, 1)
    huge = "invalid structured output: " + "e" * 735_000

    with lede_log.at_level("WARNING", logger="lede.summarize"):
        await _summarize(db_session, ScriptedProvider([LLMError(huge)]))

    stored = await verify_session.scalar(select(DeadLetter.error))
    assert len(stored) == MAX_ERROR_CHARS
    assert stored.startswith("invalid structured output: eee")
    [record] = _events(lede_log, "summarize_dead_lettered")
    assert len(record.error) == 500


async def test_failed_embedding_batch_logs_batch_range_and_error(db_session, lede_log):
    for i in range(2):
        await _seed_summarized(db_session, keywords=["k"], key=f"log{i}", published_at=NOW)
    await db_session.commit()

    class Down:
        async def embed(self, texts: list[str]) -> list[list[float]]:
            raise EmbeddingError("ollama embed request failed: 404 model not found")

    with lede_log.at_level("WARNING", logger="lede.embedding"):
        result = await _embed(db_session, Down(), batch_size=1)

    assert result == EmbedResult(embedded=0, failed_batches=2)
    records = _events(lede_log, "embedding_batch_failed")
    assert len(records) == 2  # 실패한 배치마다 한 줄
    assert all("404 model not found" in r.error and r.batch_size == 1 for r in records)
    assert {r.first_summary_id for r in records} == set(
        await db_session.scalars(select(Summary.id))
    )
    assert not any("요약" in str(vars(r)) for r in records)  # 요약 본문은 싣지 않는다


# --- 요약: 저장할 수 없는 출력 · 저장 실패 격리 ---------------------------------


async def test_nul_in_llm_output_is_stored_cleanly(db_session, verify_session):
    """모델이 JSON 이스케이프로 NUL을 적어도(\\u0000) 요약은 저장된다 — dead-letter 0건.

    예전 동작: 스키마를 통과한 NUL이 INSERT에서 DBAPIError를 냈고, 그 예외가 루프 밖으로
    나가 배치를 죽였다. 대기 글은 id 순이라 같은 글이 매일 맨 앞에서 같은 일을 반복했다.
    """
    ids = await _seed_contents(db_session, 2)
    body = '{"summary_lines": ["첫\\u0000째 줄", "둘째"], "keywords": ["do\\u0000cker"]}'
    provider = _ollama(lambda request: httpx.Response(200, json={"message": {"content": body}}))
    try:
        result = await _summarize(db_session, provider)
    finally:
        await provider.aclose()

    assert result == SummarizeResult(summarized=2)
    rows = (await verify_session.execute(select(Summary.summary, Summary.keywords))).all()
    assert [tuple(row) for row in rows] == [("첫째 줄\n둘째", ["docker"])] * 2
    assert await _count(verify_session, DeadLetter) == 0
    assert len(ids) == 2


class UnstorableFirst(ScriptedProvider):
    """첫 호출만 스키마 검증을 건너뛴 출력(NUL 포함)을 낸다 — "스키마가 놓친 저장 불가 값"."""

    async def summarize(self, *, title: str, body: str) -> LLMResult:
        self.call_count += 1
        if self.call_count == 1:
            return _result(
                LLMSummary.model_construct(summary_lines=["a\x00b"], keywords=["k"]), title, body
            )
        return _result(LLMSummary(summary_lines=[f"{title} 요약"], keywords=["k"]), title, body)


async def test_save_error_dead_letters_that_item_and_the_rest_are_summarized(
    db_session, verify_session, lede_log
):
    """DB가 한 글의 요약을 거부해도 그 글만 dead-letter로 가고 뒤의 글은 요약된다."""
    ids = await _seed_contents(db_session, 3)
    provider = UnstorableFirst([])

    with lede_log.at_level("WARNING", logger="lede.summarize"):
        result = await _summarize(db_session, provider)

    assert provider.call_count == 3  # 배치가 첫 글에서 죽지 않는다
    assert (result.summarized, result.failed) == (2, 1)
    assert set(await verify_session.scalars(select(Summary.content_id))) == set(ids[1:])
    assert await _dead_letter_rows(verify_session) == [(ids[0], 1)]
    error = await verify_session.scalar(select(DeadLetter.error))
    assert error.startswith("save failed:")
    [record] = _events(lede_log, "summarize_dead_lettered")
    assert (record.content_id, record.stage) == (ids[0], "save")

    # 다음 날 실행은 그 글을 다시 시도한다(여느 dead-letter와 같은 규칙) — 이번엔 저장된다
    retry = ScriptedProvider([])
    next_day = await _summarize(db_session, retry, now=NOW + NEXT_RUN)
    assert (retry.call_count, next_day.summarized) == (1, 1)
    assert await _count(verify_session, DeadLetter) == 0


async def test_lost_connection_while_saving_propagates_without_dead_letters(
    db_session, verify_session, monkeypatch
):
    """저장 중 연결이 끊긴 것은 글의 실패가 아니다 — 올리고, dead-letter를 쌓지 않는다.

    DB 장애를 글마다 실패로 세면 장애 한 번이 dead-letter 50건이 된다.
    """
    await _seed_contents(db_session, 3)

    async def connection_reset(self, **kwargs):
        raise OperationalError("INSERT INTO summaries", {}, ConnectionResetError("reset by peer"))

    monkeypatch.setattr(SummaryRepository, "add_if_absent", connection_reset)
    provider = ScriptedProvider([])
    with pytest.raises(OperationalError):
        await _summarize(db_session, provider)
    await db_session.rollback()

    assert provider.call_count == 1  # 다음 글로 넘어가지 않는다
    assert await _count(verify_session, DeadLetter) == 0
    assert await _count(verify_session, Summary) == 0


# --- 요약: 락 커넥션이 배치 도중 끊겨도 실행은 실패하지 않는다 --------------------


class LockKiller(ScriptedProvider):
    """n번째 호출에서 요약 실행 락을 쥔 백엔드를 끊는다(Postgres 재시작·유휴 연결 정리 흉내).

    테스트 DB 유저는 자기 세션을 끊을 수 있다(pg_terminate_backend는 같은 role이면 허용).
    """

    def __init__(self, script: list, *, session: AsyncSession, kill_on_call: int) -> None:
        super().__init__(script)
        self._session = session
        self._kill_on_call = kill_on_call
        self.killed = 0

    async def summarize(self, *, title: str, body: str) -> LLMResult:
        if self.call_count + 1 == self._kill_on_call:
            pids = await self._session.scalars(
                text(
                    "SELECT pid FROM pg_locks WHERE locktype = 'advisory' AND granted "
                    "AND database = "
                    "(SELECT oid FROM pg_database WHERE datname = current_database())"
                )
            )
            for pid in pids.all():
                await self._session.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid})
                self.killed += 1
        return await super().summarize(title=title, body=body)


async def test_losing_the_lock_connection_mid_batch_does_not_fail_the_run(
    db_session, verify_session, lede_log
):
    """예전 동작: finally의 unlock이 InterfaceError를 내, 전 건이 커밋된 배치가 실패한 잡으로
    보고되고 뒤의 임베딩 단계까지 건너뛰었다."""
    ids = await _seed_contents(db_session, 3)
    provider = LockKiller([], session=verify_session, kill_on_call=2)

    with lede_log.at_level("WARNING", logger="lede.summarize.lock"):
        result = await _summarize(db_session, provider)

    assert provider.killed == 1  # 전제: 락 커넥션을 실제로 끊었다
    assert result == SummarizeResult(summarized=3)
    assert set(await verify_session.scalars(select(Summary.content_id))) == set(ids)
    events = [getattr(r, "event", "") for r in lede_log.records]
    assert events.count("summarize_lock_release_failed") == 1

    # 끊긴 커넥션의 락은 서버가 풀었다 — 다음 실행이 막히지 않는다
    later = await _summarize(db_session, ScriptedProvider([]))
    assert later == SummarizeResult()


async def test_lock_connection_loss_does_not_mask_an_error_from_the_batch(
    db_session, verify_session
):
    """본문이 낸 예외가 unlock 실패에 가려지면 안 된다 — 진짜 원인이 그대로 올라온다."""
    await _seed_contents(db_session, 2)
    provider = LockKiller(
        ["ok", RuntimeError("worker bug")], session=verify_session, kill_on_call=2
    )

    with pytest.raises(RuntimeError, match="worker bug"):
        await _summarize(db_session, provider)
    await db_session.rollback()
    assert provider.killed == 1
    assert await _count(verify_session, Summary) == 1  # 앞의 요약은 커밋돼 있다


async def test_cancellation_is_not_swallowed_when_the_lock_connection_is_gone(
    db_session, verify_session
):
    """취소는 unlock 실패와 함께 와도 삼키지 않는다 — 워커 종료 시 Arq가 잡을 다시 돌린다."""
    await _seed_contents(db_session, 2)
    provider = LockKiller(["ok", asyncio.CancelledError()], session=verify_session, kill_on_call=2)
    with pytest.raises(asyncio.CancelledError):
        await _summarize(db_session, provider)
    await db_session.rollback()


# --- 관측: 사용량 합계·호출별 로그, park 표시, 임베딩 호출 수 --------------------


@pytest.fixture
def lede_info_log():
    """lede.* 로거의 INFO 이상 레코드를 모은다 (lede_log는 WARNING 이상만 받는다).

    호출별 사용량(`llm_usage`)은 INFO다. 앱을 띄우지 않은 테스트 실행에서는 'lede' 로거의
    수준이 정해져 있지 않아 INFO가 버려지므로, 여기서 INFO로 내렸다가 되돌린다.
    """
    log = _LedeLog()

    class _Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            log.records.append(record)

    handler = _Collect(level=logging.INFO)
    logger = logging.getLogger("lede")
    previous = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    yield log
    logger.removeHandler(handler)
    logger.setLevel(previous)


def _spent(tokens_in: int, tokens_out: int, *, latency_ms: int = 11) -> LLMUsage:
    return LLMUsage(
        provider="fake",
        model="fake",
        latency_ms=latency_ms,
        input_tokens=tokens_in,
        output_tokens=tokens_out,
        cache_read_tokens=3,
        cache_creation_tokens=2,
    )


def _with_usage(error: LLMError, usage: LLMUsage) -> LLMError:
    error.usage = usage
    return error


async def test_run_totals_include_failed_calls_and_each_call_logs_its_content_id(
    db_session, lede_info_log
):
    """실행 합계 = 성공한 호출 + 실패한 호출. 호출마다 content_id가 붙은 줄이 남는다.

    "오늘 실행이 토큰을 얼마나 썼는가"를 단계 결과 한 줄에서 읽으려는 것이다. 잘못된 출력은
    토큰을 다 쓰고 난 실패라, 성공한 호출만 더하면 합계가 실제보다 작다.
    """
    ids = await _seed_contents(db_session, 4)  # 제목i / 본문i — 각 3글자
    provider = ScriptedProvider(
        [
            "ok",
            # 출력이 스키마에 안 맞음: 토큰은 썼다 → dead-letter
            _with_usage(LLMError("invalid structured output: x"), _spent(100, 40)),
            # 타임아웃: 토큰은 모르고 시간만 썼다 → 미룸
            _with_usage(
                LLMTransientError("ReadTimeout"),
                LLMUsage(provider="fake", model="fake", latency_ms=60_000),
            ),
            "ok",
        ]
    )

    result = await _summarize(db_session, provider)

    assert result == SummarizeResult(summarized=2, failed=1, deferred=1)
    ok_in, ok_out = len("제목0") + len("본문0"), len("제목0 요약")  # 성공한 호출 하나의 값
    assert result.llm_calls == 4  # 실패한 두 번도 호출이다
    assert result.input_tokens == 2 * ok_in + 100
    assert result.output_tokens == 2 * ok_out + 40
    assert (result.cache_read_tokens, result.cache_creation_tokens) == (3, 2)
    assert result.llm_latency_ms == 2 * FAKE_LATENCY_MS + 11 + 60_000
    # 잡이 로그·Arq 결과로 내보내는 모양에도 합계가 실린다
    assert result.as_dict()["input_tokens"] == result.input_tokens
    assert result.as_dict()["llm_calls"] == 4

    lines = _events(lede_info_log, "llm_usage")
    assert [(r.content_id, r.ok) for r in lines] == [
        (ids[0], True),
        (ids[1], False),
        (ids[2], False),
        (ids[3], True),
    ]
    assert all(r.levelno == logging.INFO for r in lines)
    assert (lines[1].input_tokens, lines[1].output_tokens) == (100, 40)
    # 타임아웃 줄: 토큰은 0이 아니라 null, 지연만 있다
    assert (lines[2].input_tokens, lines[2].latency_ms) == (None, 60_000)
    # 줄마다 같은 이름 — 합계는 줄들을 더한 값과 같다
    assert sum(r.input_tokens or 0 for r in lines) == result.input_tokens
    assert sum(r.latency_ms for r in lines) == result.llm_latency_ms


async def test_error_without_usage_counts_the_call_but_logs_no_usage_line(
    db_session, lede_info_log
):
    # 사용량을 싣지 않은 예외(provider가 모르는 경우)도 호출 횟수에는 든다. 적을 숫자가
    # 없으므로 llm_usage 줄은 없고, 실패 자체는 summarize_dead_lettered가 알린다.
    await _seed_contents(db_session, 1)

    result = await _summarize(db_session, ScriptedProvider([LLMError("bad")]))

    assert (result.llm_calls, result.input_tokens, result.llm_latency_ms) == (1, 0, 0)
    assert _events(lede_info_log, "llm_usage") == []
    assert len(_events(lede_info_log, "summarize_dead_lettered")) == 1


async def test_usage_is_counted_even_when_saving_the_summary_fails(db_session, lede_info_log):
    # 저장이 거부돼도 LLM은 이미 불렀다 — 합계에서 빠지면 안 된다
    await _seed_contents(db_session, 1)

    result = await _summarize(db_session, UnstorableFirst([]))

    assert (result.summarized, result.failed, result.llm_calls) == (0, 1, 1)
    assert result.input_tokens == len("제목0") + len("본문0")
    [line] = _events(lede_info_log, "llm_usage")
    assert line.ok is True  # 호출은 성공했다. 실패한 것은 저장이다(stage=save)
    [dead] = _events(lede_info_log, "summarize_dead_lettered")
    assert (dead.stage, dead.attempts, dead.parked) == ("save", 1, False)


async def test_skipped_or_empty_run_reports_zero_usage(db_session):
    result = await _summarize(db_session, ScriptedProvider([]))  # 대기 글 없음
    assert (result.llm_calls, result.input_tokens, result.llm_latency_ms) == (0, 0, 0)


async def test_dead_letter_log_marks_the_failure_that_parks_the_content(
    db_session, verify_session, lede_log
):
    """세 번째 실패(임계)의 경고에만 parked=True가 붙는다.

    park는 "이 글은 사람이 풀기 전까지 다시 시도되지 않는다"는 사건이다. 앞의 두 번(다음
    실행이 다시 시도한다)과 같은 줄로 남으면 로그에서 골라낼 수 없다.
    """
    ids = await _seed_contents(db_session, 1)
    for run in range(3):
        await _summarize(
            db_session, ScriptedProvider([LLMError("bad output")]), now=NOW + NEXT_RUN * run
        )

    records = _events(lede_log, "summarize_dead_lettered")
    assert [(r.content_id, r.attempts, r.parked) for r in records] == [
        (ids[0], 1, False),
        (ids[0], 2, False),
        (ids[0], 3, True),
    ]
    assert all(r.stage == "llm" and r.error == "bad output" for r in records)
    # 로그의 attempts는 DB에 실제로 적힌 값이다(upsert의 RETURNING)
    assert await _dead_letter_rows(verify_session) == [(ids[0], 3)]

    # park된 뒤의 실행은 그 글을 부르지 않으므로 줄도 더 생기지 않는다
    await _summarize(db_session, ScriptedProvider([]), now=NOW + NEXT_RUN * 3)
    assert len(_events(lede_log, "summarize_dead_lettered")) == 3


async def test_park_threshold_comes_from_the_setting(db_session, lede_log):
    await _seed_contents(db_session, 1)
    await _summarize(db_session, ScriptedProvider([LLMError("bad")]), deadletter_max_attempts=1)

    [record] = _events(lede_log, "summarize_dead_lettered")
    assert (record.attempts, record.parked) == (1, True)


async def test_dead_letter_record_returns_attempts_after_the_upsert(db_session):
    ids = await _seed_contents(db_session, 2)
    dead_letters = SqlDeadLetterRepository(db_session)

    first = await dead_letters.record(job_type="summarize", content_id=ids[0], error="e1")
    second = await dead_letters.record(job_type="summarize", content_id=ids[0], error="e2")
    other = await dead_letters.record(job_type="summarize", content_id=ids[1], error="e")

    assert (first, second, other) == (1, 2, 1)  # 대상마다 따로 센다


async def test_embed_result_counts_provider_calls_and_latency_including_failures(db_session):
    for i in range(3):
        await _seed_summarized(db_session, keywords=["k"], key=f"calls{i}", published_at=NOW)
    await db_session.commit()

    class FirstBatchDown(FakeEmbeddingProvider):
        async def embed(self, texts: list[str]) -> list[list[float]]:
            if self.call_count == 0:
                self.call_count += 1
                raise EmbeddingError("timeout")
            return await super().embed(texts)

    result = await _embed(db_session, FirstBatchDown(dim=EMBEDDING_DIM), batch_size=1)

    assert result == EmbedResult(embedded=2, failed_batches=1)
    assert result.embed_calls == 3  # 실패한 배치도 호출이다 (타임아웃이 시간을 쓴다)
    assert isinstance(result.embed_latency_ms, int) and result.embed_latency_ms >= 0
    assert result.as_dict() == {
        "embedded": 2,
        "failed_batches": 1,
        "embed_calls": 3,
        "embed_latency_ms": result.embed_latency_ms,
    }


async def test_failed_embedding_batch_log_carries_its_latency(db_session, lede_log):
    await _seed_summarized(db_session, keywords=["k"], key="lat", published_at=NOW)
    await db_session.commit()

    class Down:
        async def embed(self, texts: list[str]) -> list[list[float]]:
            raise EmbeddingError("ReadTimeout")

    await _embed(db_session, Down())

    [record] = _events(lede_log, "embedding_batch_failed")
    assert isinstance(record.latency_ms, int) and record.latency_ms >= 0
