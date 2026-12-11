"""워커 잡(얇은 래퍼) 단위 테스트 — 본체를 가짜로 바꿔 DB·LLM·네트워크 없이 검증.

여기서 보는 것은 래퍼의 책임뿐이다: 단계 순서, 인자 전달(설정은 ctx에서),
본체 결과 → Arq Retry·dict 변환, 다이제스트 잡을 큐에 넣는 시점과 인자.
본체(수집·요약·발송)의 동작은 실 DB로 tests/integration/test_pipeline_jobs.py가 검증한다.
"""

import asyncio
import contextlib
import inspect
import itertools
import logging
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta

import pytest
from arq import Retry
from arq.worker import Function

import app.worker as w
from app.collect.pipeline import CollectSummary
from app.config import Settings
from app.digest.pipeline import DigestResult
from app.email.sender import EmailError
from app.embedding.pipeline import EmbedResult
from app.embedding.provider import EmbeddingError
from app.logging_config import ERROR_TEXT_LIMIT, RunContextFilter, current_run_context
from app.summarize.pipeline import SummarizeResult

# run_pipeline 테스트는 단계 잡을 가짜로 바꾼다. 진짜 summarize_pending이 필요한 테스트용.
_REAL_SUMMARIZE_PENDING = w.summarize_pending


@asynccontextmanager
async def _no_session():
    yield None  # 본체를 가짜로 바꾸므로 세션은 쓰이지 않는다


def _ctx(job_try: int = 1, **settings_overrides) -> dict:
    """잡이 받는 ctx. 설정은 전역을 바꿔치기하지 않고 여기에 실어 보낸다.

    _env_file=None: 개발자 로컬 `.env` 값이 테스트 결과에 섞이지 않게 한다.
    """
    return {
        "job_try": job_try,
        "settings": Settings(_env_file=None, **settings_overrides),
        "session_factory": _no_session,
        "llm_provider": None,
        "embedding_provider": None,
        "email_sender": None,
    }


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


# --- run_pipeline: 수집 → 요약 → 임베딩, 끝나면 다이제스트 잡을 큐에 넣는다 ------


class FakeRedis:
    """ctx["redis"](Arq 풀) 대역 — enqueue_job 호출을 그대로 적어 둔다.

    duplicate=True면 Arq가 같은 job id를 만났을 때처럼 None을 돌려준다.
    down=True면 Redis 장애처럼 enqueue가 예외를 낸다.
    """

    def __init__(self, *, duplicate: bool = False, down: bool = False) -> None:
        self.calls: list[tuple[str, tuple, dict]] = []
        self._duplicate = duplicate
        self._down = down

    async def enqueue_job(self, function: str, *args, **kwargs):
        self.calls.append((function, args, kwargs))
        if self._down:
            raise ConnectionError("redis down")
        return None if self._duplicate else object()


def _patch_steps(monkeypatch, *, summarize=None) -> list[str]:
    """run_pipeline이 부르는 단계 잡을 가짜로 바꾸고, 불린 순서를 담을 list를 돌려준다.

    build_and_send_digest는 "불리면 실패"로 바꾼다 — run_pipeline은 그것을 직접 부르지
    않고 큐에 넣기만 해야 한다.
    """
    calls: list[str] = []

    async def fake_collect(ctx):
        calls.append("collect")
        return {"new": 3}

    async def fake_summarize(ctx):
        calls.append("summarize")
        if summarize is not None:
            return await summarize(ctx)
        return {"summarized": 3}

    async def fake_embed(ctx):
        calls.append("embed")
        return {"embedded": 3}

    async def forbidden_digest(ctx, digest_date=None):
        raise AssertionError("run_pipeline은 다이제스트를 직접 부르지 않는다 (별도 잡)")

    monkeypatch.setattr(w, "collect_feeds", fake_collect)
    monkeypatch.setattr(w, "summarize_pending", fake_summarize)
    monkeypatch.setattr(w, "embed_pending", fake_embed)
    monkeypatch.setattr(w, "build_and_send_digest", forbidden_digest)
    return calls


def _registered_job_names() -> set[str]:
    """워커에 등록된 잡 이름. Arq는 func()로 감싼 것은 .name, 맨 함수는 __qualname__으로 찾는다."""
    return {
        f.name if isinstance(f, Function) else f.__qualname__ for f in w.WorkerSettings.functions
    }


async def test_run_pipeline_runs_steps_then_enqueues_digest_job_once(monkeypatch):
    calls = _patch_steps(monkeypatch)
    redis = FakeRedis()
    ctx = _ctx(scoring_strategy="embedding") | {"redis": redis}

    result = await w.run_pipeline(ctx, "2026-12-10")

    assert calls == ["collect", "summarize", "embed"]
    # 다이제스트는 별도 잡으로 한 번만, 받은 날짜 그대로, 날짜에서 나온 job id로
    assert redis.calls == [
        ("build_and_send_digest", ("2026-12-10",), {"_job_id": "digest:2026-12-10"})
    ]
    assert result["collect"]["new"] == 3
    assert result["summarize"]["summarized"] == 3
    assert result["embed"]["embedded"] == 3
    assert result["digest"] == {
        "job_id": "digest:2026-12-10",
        "digest_date": "2026-12-10",
        "enqueued": True,
    }


async def test_run_pipeline_does_not_enqueue_digest_when_summarize_was_skipped(monkeypatch):
    # 다른 실행이 요약 중이라 건너뛴 실행이 다이제스트를 걸면, 그 실행의 요약이 끝나기
    # 전에 오늘 메일이 나간다. 다이제스트는 요약을 실제로 한 실행이 건다.
    async def skipped(ctx):
        return {"summarized": 0, "skipped_concurrent": True}

    _patch_steps(monkeypatch, summarize=skipped)
    redis = FakeRedis()

    result = await w.run_pipeline(_ctx() | {"redis": redis}, "2026-12-10")

    assert redis.calls == []
    assert result["digest"]["enqueued"] is False


async def test_run_pipeline_skips_embedding_when_strategy_does_not_use_it(monkeypatch):
    calls = _patch_steps(monkeypatch)
    ctx = _ctx(scoring_strategy="jaccard") | {"redis": FakeRedis()}

    result = await w.run_pipeline(ctx, "2026-12-10")

    assert "embed" not in calls  # 쓰지 않을 벡터는 만들지 않는다
    assert result["embed"] == {"skipped": "scoring_strategy=jaccard"}


async def test_run_pipeline_does_not_enqueue_digest_when_summarize_retries(monkeypatch):
    # 요약이 429로 Retry를 올리면 이 잡이 다시 돈다. 그 전에 다이제스트를 걸면 요약이
    # 덜 된 채로 그날 다이제스트가 나가 버린다.
    async def rate_limited(ctx):
        raise Retry(defer=1)

    _patch_steps(monkeypatch, summarize=rate_limited)
    redis = FakeRedis()

    with pytest.raises(Retry):
        await w.run_pipeline(_ctx() | {"redis": redis}, "2026-12-10")

    assert redis.calls == []


DIGEST_ENQUEUE = ("build_and_send_digest", ("2026-12-10",), {"_job_id": "digest:2026-12-10"})


async def test_run_pipeline_enqueues_digest_when_a_step_fails_unexpectedly(monkeypatch):
    # Arq는 Retry가 아닌 예외를 재시도하지 않는다. 여기서 걸지 않으면 그날은 다이제스트가
    # 없다 — 그때까지 커밋된 요약이 있는데도. 원래 예외는 그대로 올라가 잡이 실패로 남는다.
    async def crash(ctx):
        raise ValueError("bug in summarize")

    calls = _patch_steps(monkeypatch, summarize=crash)
    redis = FakeRedis()

    with pytest.raises(ValueError, match="bug in summarize"):
        await w.run_pipeline(_ctx(scoring_strategy="embedding") | {"redis": redis}, "2026-12-10")

    assert calls == ["collect", "summarize"]  # 실패한 단계 뒤(임베딩)는 돌지 않는다
    assert redis.calls == [DIGEST_ENQUEUE]  # 정상 종료 때와 같은 이름·날짜·job id로 한 번


async def test_run_pipeline_enqueues_digest_when_collect_fails(monkeypatch):
    # 새 요약이 0건이어도 건다 — 다이제스트 잡은 밀린 pending 재발송과 이미 있는 요약을 맡는다.
    _patch_steps(monkeypatch)

    async def crash(ctx):
        raise RuntimeError("db down")

    monkeypatch.setattr(w, "collect_feeds", crash)
    redis = FakeRedis()

    with pytest.raises(RuntimeError, match="db down"):
        await w.run_pipeline(_ctx() | {"redis": redis})

    assert len(redis.calls) == 1


async def test_run_pipeline_enqueues_digest_when_its_own_deadline_passes(monkeypatch):
    # 자체 기한(Arq 잡 타임아웃보다 60초 이르다)을 넘기면 TimeoutError — 일반 예외 경로라
    # 다이제스트 잡이 걸린다. Arq의 타임아웃은 CancelledError로 보여 종료와 구분되지 않는다.
    async def slow(ctx):
        await asyncio.sleep(10)

    _patch_steps(monkeypatch, summarize=slow)
    monkeypatch.setattr(w, "PIPELINE_DEADLINE_SECONDS", 0.01)
    redis = FakeRedis()

    with pytest.raises(TimeoutError):
        await w.run_pipeline(_ctx() | {"redis": redis}, "2026-12-10")

    assert redis.calls == [DIGEST_ENQUEUE]


async def test_pipeline_deadline_ends_before_arq_job_timeout():
    # 자체 기한이 Arq 타임아웃보다 늦으면 위 경로는 영영 타지 않는다(Arq가 먼저 취소한다).
    assert w.WorkerSettings.job_timeout == w.JOB_TIMEOUT_SECONDS
    assert 0 < w.PIPELINE_DEADLINE_SECONDS < w.JOB_TIMEOUT_SECONDS


async def test_run_pipeline_does_not_enqueue_digest_when_cancelled(monkeypatch):
    # 취소(워커 종료)면 Arq가 이 잡을 다시 돌린다(arq/worker.py "cancelled, will be run
    # again"). Retry와 같은 이유로 지금 걸지 않는다 — 다시 돈 실행이 끝에서 건다.
    async def cancelled(ctx):
        raise asyncio.CancelledError

    _patch_steps(monkeypatch, summarize=cancelled)
    redis = FakeRedis()

    with pytest.raises(asyncio.CancelledError):
        await w.run_pipeline(_ctx() | {"redis": redis}, "2026-12-10")

    assert redis.calls == []


async def test_run_pipeline_raises_original_error_even_if_enqueue_fails_too(monkeypatch):
    # 단계도 실패하고 큐 등록도 실패(Redis 장애)한 경우. 올라가는 것은 원래 예외여야 한다 —
    # 큐 등록의 예외가 덮으면 잡 실패 기록에서 진짜 원인이 사라진다.
    async def crash(ctx):
        raise ValueError("bug in summarize")

    _patch_steps(monkeypatch, summarize=crash)
    redis = FakeRedis(down=True)

    with pytest.raises(ValueError, match="bug in summarize"):
        await w.run_pipeline(_ctx() | {"redis": redis}, "2026-12-10")

    assert len(redis.calls) == 1  # 시도는 했다


async def test_run_pipeline_enqueues_digest_when_last_try_was_rate_limited(monkeypatch):
    # 마지막 시도의 429는 Retry가 아니라 결과로 돌아온다(실제 summarize_pending 사용)
    # → 이미 요약된 글로 다이제스트 잡이 걸린다 (DESIGN §5).
    calls = _patch_steps(monkeypatch)
    monkeypatch.setattr(w, "summarize_pending", _REAL_SUMMARIZE_PENDING)  # 요약만 진짜 잡으로
    _patch_summarize(monkeypatch, SummarizeResult(summarized=1, rate_limited=True))
    redis = FakeRedis()

    result = await w.run_pipeline(_ctx(job_try=w.MAX_TRIES) | {"redis": redis}, "2026-12-10")

    assert calls == ["collect"]  # 요약은 진짜 잡이 돌았다(가짜 본체)
    assert result["summarize"]["rate_limited"] is True
    assert [(name, args) for name, args, _ in redis.calls] == [
        ("build_and_send_digest", ("2026-12-10",))
    ]


async def test_run_pipeline_reports_duplicate_digest_job(monkeypatch):
    # 같은 날짜의 다이제스트 잡이 이미 큐에 있으면 Arq는 None을 돌려준다 — 잡을 죽이지
    # 않고 결과에 enqueued=False로 남긴다(이미 있는 잡이 발송한다).
    _patch_steps(monkeypatch)
    redis = FakeRedis(duplicate=True)

    result = await w.run_pipeline(_ctx() | {"redis": redis}, "2026-12-10")

    assert len(redis.calls) == 1
    assert result["digest"]["enqueued"] is False


async def test_run_pipeline_without_date_fixes_it_before_enqueueing(monkeypatch):
    # 날짜 없이 건 수동 실행도 다이제스트 잡에는 확정된 날짜를 넘긴다 — 그 잡이
    # 재시도 도중 자정을 넘겨도 같은 날의 다이제스트로 남는다.
    _patch_steps(monkeypatch)
    monkeypatch.setattr(w, "today_in", lambda tz: date(2026, 1, 2))
    redis = FakeRedis()

    await w.run_pipeline(_ctx() | {"redis": redis})

    assert redis.calls == [
        ("build_and_send_digest", ("2026-01-02",), {"_job_id": "digest:2026-01-02"})
    ]


async def test_enqueued_digest_job_matches_registered_function(monkeypatch):
    """run_pipeline이 큐에 넣는 이름·인자가 워커에 등록된 다이제스트 잡과 맞는지.

    Arq는 잡을 문자열 이름으로 찾는다. 이름이 어긋나면 enqueue는 성공하고 워커에서만
    "function not found"로 실패한다 — 그날 다이제스트가 조용히 안 나간다.
    (스케줄러 → run_pipeline 쪽의 같은 검사는 tests/test_scheduler.py)
    """
    real_digest = w.build_and_send_digest
    _patch_steps(monkeypatch)
    redis = FakeRedis()
    await w.run_pipeline(_ctx() | {"redis": redis}, "2026-12-10")
    name, args, kwargs = redis.calls[0]

    assert name in _registered_job_names()
    assert name == real_digest.__name__
    # 등록된 것이 정말 그 함수인지 (이름만 같은 다른 함수가 아닌지)
    assert w.DIGEST_JOB in w.WorkerSettings.functions
    assert w.DIGEST_JOB.coroutine is real_digest
    # 결과를 남기지 않아야 날짜로 정한 job id가 잡이 끝난 뒤 바로 풀린다 (digest_job_id 주석)
    assert w.DIGEST_JOB.keep_result_s == 0

    # 인자: `_`로 시작하는 것은 Arq가 가져가고, 나머지가 build_and_send_digest(ctx, ...)로 간다
    job_kwargs = {k: v for k, v in kwargs.items() if not k.startswith("_")}
    bound = inspect.signature(real_digest).bind({}, *args, **job_kwargs)
    assert bound.arguments["digest_date"] == "2026-12-10"


async def test_every_job_run_pipeline_and_scheduler_use_is_registered():
    assert {"run_pipeline", "build_and_send_digest"} <= _registered_job_names()


async def test_send_failure_retries_only_the_digest_job(monkeypatch):
    # 이 분리의 목적: 발송이 실패해 재시도돼도 수집·요약(LLM 호출)이 다시 돌지 않는다.
    # 다이제스트 잡은 자기 job_try로 백오프를 계산한다 — run_pipeline이 몇 번째
    # 시도였는지와 무관하다.
    upstream: list[str] = []

    async def forbidden_body(*args, **kwargs):
        upstream.append("called")
        raise AssertionError("발송 재시도가 수집·요약 본체를 다시 불렀다")

    monkeypatch.setattr(w, "collect_all_sources", forbidden_body)
    monkeypatch.setattr(w, "summarize_pending_contents", forbidden_body)
    monkeypatch.setattr(w, "embed_pending_summaries", forbidden_body)
    _patch_digest(monkeypatch, EmailError("ses down"))

    # run_pipeline이 마지막 시도(MAX_TRIES)까지 썼더라도, 새로 걸린 다이제스트 잡은 1부터 센다
    with pytest.raises(Retry) as excinfo:
        await w.build_and_send_digest(_ctx(job_try=1), "2026-12-10")

    assert excinfo.value.defer_score == 2000  # 첫 시도의 결정론적 백오프
    assert upstream == []


# --- shutdown ---------------------------------------------------------------


async def test_shutdown_closes_clients_and_disposes_engine(monkeypatch):
    closed: list[str] = []

    class Closable:
        def __init__(self, name: str) -> None:
            self._name = name

        async def aclose(self) -> None:
            closed.append(self._name)

    async def fake_dispose() -> None:
        closed.append("engine")

    monkeypatch.setattr(w, "dispose_engine", fake_dispose)
    # embedding_provider는 aclose가 없는 경우(가짜 provider)
    ctx = {
        "http_client": Closable("http"),
        "llm_provider": Closable("llm"),
        "embedding_provider": object(),
    }

    await w.shutdown(ctx)

    assert closed == ["http", "llm", "engine"]


# --- collect_feeds · embed_pending: 설정 전달 + 결과 dict 변환 ---------------


async def test_collect_feeds_passes_max_tries_from_ctx_settings_and_returns_dict(monkeypatch):
    seen: dict = {}

    async def fake(session, **kwargs):
        seen.update(kwargs)
        return CollectSummary(sources=2, new=5, duplicate=1, failed=1)

    monkeypatch.setattr(w, "collect_all_sources", fake)
    ctx = _ctx(collect_max_tries=7) | {"http_client": None}

    result = await w.collect_feeds(ctx)

    assert seen["max_tries"] == 7  # 전역이 아니라 ctx의 설정에서 온 값
    # Arq 결과·로그에 실리는 모양은 dict다 — 키가 바뀌면 로그를 읽는 쪽이 깨진다
    assert result == {"sources": 2, "new": 5, "duplicate": 1, "failed": 1}


async def test_collect_feeds_passes_feed_limits_from_ctx_settings_to_fetch_feed(monkeypatch):
    # 크기·전체 시간 상한은 잡이 ctx의 설정에서 꺼내 fetch_feed에 넘긴다
    # (fetch_feed는 전역 설정을 읽지 않는다).
    seen: dict = {}

    async def fake_fetch_feed(url, client, **kwargs):
        seen.update(url=url, client=client, **kwargs)
        return b"raw"

    async def fake_collect(session, *, fetch, **kwargs):
        assert await fetch("https://example.com/feed") == b"raw"
        return CollectSummary(sources=1, new=0, duplicate=0, failed=0)

    monkeypatch.setattr(w, "fetch_feed", fake_fetch_feed)
    monkeypatch.setattr(w, "collect_all_sources", fake_collect)
    client = object()
    ctx = _ctx(collect_max_feed_bytes=1234, collect_fetch_timeout_seconds=7.5) | {
        "http_client": client
    }

    await w.collect_feeds(ctx)

    assert seen == {
        "url": "https://example.com/feed",
        "client": client,
        "max_bytes": 1234,
        "total_timeout": 7.5,
    }


async def test_embed_pending_returns_dict(monkeypatch):
    seen: dict = {}

    async def fake(session, provider, **kwargs):
        seen.update(kwargs)
        return EmbedResult(embedded=3, failed_batches=1)

    monkeypatch.setattr(w, "embed_pending_summaries", fake)
    result = await w.embed_pending(_ctx(embed_batch_limit=7))

    # 건수 키만 본다 — 호출 횟수·지연 합계 키는 본체 쪽 테스트의 몫이다
    assert result | {"embedded": 3, "failed_batches": 1} == result
    # 본체에는 기본값이 없다 — 상한은 ctx의 설정에서 건너가야 한다.
    # 빠지면 밀린 요약 전부가 한 잡에 실린다(상한이 없던 때의 동작).
    assert seen == {"batch_limit": 7}


# --- summarize_pending: 429 → full jitter 재시도 -----------------------------


def _patch_summarize(monkeypatch, result: SummarizeResult) -> dict:
    """본체를 가짜로 바꾸고, 본체가 받은 키워드 인자를 담을 dict를 돌려준다."""
    seen: dict = {}

    async def fake(session, provider, **kwargs):
        seen.update(kwargs)
        return result

    monkeypatch.setattr(w, "summarize_pending_contents", fake)
    return seen


@pytest.mark.parametrize("job_try", [1, 2, 3])
@pytest.mark.parametrize("retry_after", [None, 42.0])
async def test_summarize_rate_limited_retries_job_with_full_jitter(
    monkeypatch, job_try, retry_after
):
    _patch_summarize(
        monkeypatch, SummarizeResult(summarized=1, rate_limited=True, retry_after=retry_after)
    )
    # jitter는 무작위라 값을 단언할 수 없다 → 워커가 보는 rate_limit_delay를 고정값으로 바꿔
    # "그 값이 Retry의 defer로 실려 가는지"와 "무엇을 넘겨 불렀는지"를 본다.
    # 이게 없으면 defer가 빠지거나 결정론적 백오프로 바뀌어도 Retry만 나면 통과한다.
    seen: list[tuple[int, float | None]] = []

    def fake_delay(attempt: int, retry_after: float | None = None) -> float:
        seen.append((attempt, retry_after))
        return 1.234

    def forbidden(attempt: int) -> float:
        raise AssertionError("LLM 재시도 경로는 결정론적 백오프를 쓰지 않는다 (DESIGN §5)")

    monkeypatch.setattr(w, "rate_limit_delay", fake_delay)
    monkeypatch.setattr(w, "deterministic_backoff", forbidden)

    with pytest.raises(Retry) as excinfo:
        await w.summarize_pending(_ctx(job_try=job_try))

    # 시도 횟수가 그대로 넘어가야 상한이 지수로 자라고, 서버가 준 retry-after가 건너가야
    # 하한으로 쓰인다(빠지면 서버가 말한 시각보다 일찍 다시 부른다)
    assert seen == [(job_try, retry_after)]
    assert excinfo.value.defer_score == 1234  # arq는 defer를 ms 정수로 보관한다


async def test_summarize_retry_waits_at_least_the_servers_retry_after(monkeypatch):
    # 실제 rate_limit_delay로: jitter가 얼마로 뽑히든 대기는 retry-after 이상이다.
    # 예전에는 첫 재시도가 [0, 2]초라 "60초 뒤에 오라"는 응답을 받고도 곧바로 다시 불렀다.
    _patch_summarize(monkeypatch, SummarizeResult(rate_limited=True, retry_after=60.0))
    for _ in range(20):
        with pytest.raises(Retry) as excinfo:
            await w.summarize_pending(_ctx(job_try=1))
        assert 60_000 <= excinfo.value.defer_score <= 90_000  # 60초 + jitter [0, 30]초


async def test_summarize_retry_logs_why_and_how_long(monkeypatch, lede_log):
    _patch_summarize(
        monkeypatch,
        SummarizeResult(summarized=2, deferred=5, rate_limited=True, retry_after=30.0),
    )
    monkeypatch.setattr(w, "rate_limit_delay", lambda attempt, retry_after=None: 33.5)
    with lede_log.at_level("WARNING", logger="lede.worker"), pytest.raises(Retry):
        await w.summarize_pending(_ctx(job_try=2))

    [record] = [
        r for r in lede_log.records if getattr(r, "event", "") == "summarize_retry_scheduled"
    ]
    assert (record.job_try, record.defer_seconds, record.retry_after) == (2, 33.5, 30.0)
    assert (record.summarized, record.deferred) == (2, 5)


async def test_summarize_config_error_is_reported_not_retried(monkeypatch):
    # 설정·인증 문제는 몇 분 뒤에 다시 돌아도 같은 답이다 → Retry로 바꾸지 않는다.
    # 결과로 돌아가므로 run_pipeline은 이미 요약된 글로 다이제스트 잡을 건다.
    _patch_summarize(monkeypatch, SummarizeResult(deferred=7, config_error=True))

    def forbidden(*args, **kwargs) -> float:
        raise AssertionError("설정 오류는 재시도 대상이 아니다")

    monkeypatch.setattr(w, "rate_limit_delay", forbidden)
    result = await w.summarize_pending(_ctx(job_try=1))
    assert result["config_error"] is True
    assert result["deferred"] == 7


async def test_summarize_rate_limited_on_last_try_returns_instead_of_failing(monkeypatch):
    # 마지막 시도의 429는 잡을 죽이지 않는다 → run_pipeline이 다이제스트 잡을 건다
    _patch_summarize(monkeypatch, SummarizeResult(summarized=1, rate_limited=True))
    result = await w.summarize_pending(_ctx(job_try=w.MAX_TRIES))
    assert result["rate_limited"] is True
    assert result["summarized"] == 1


async def test_summarize_without_rate_limit_returns_result(monkeypatch):
    seen = _patch_summarize(monkeypatch, SummarizeResult(summarized=2, failed=1))
    result = await w.summarize_pending(
        _ctx(
            chars_per_min=321,
            summarize_max_chars=4000,
            summarize_batch_limit=9,
            deadletter_max_attempts=2,
            deadletter_retry_interval_hours=6,
        )
    )
    # 기준 시각은 잡이 정해 넘긴다. 값은 실제 시각이라 "지금 근처의 aware datetime"인지만 본다
    now = seen.pop("now")
    assert abs(datetime.now(UTC) - now) < timedelta(minutes=1)
    # 본체에는 기본값이 없다 — 설정에서 온 값이 모두 ctx에서 건너가야 한다
    assert seen == {
        "chars_per_min": 321,
        "max_chars": 4000,
        "batch_limit": 9,
        "deadletter_max_attempts": 2,
        "deadletter_retry_interval": timedelta(hours=6),  # 설정은 시간, 본체는 timedelta
    }
    # 잡이 읽는 키(재시도·다이제스트 판단·pipeline_done의 problems)가 그대로 실려야 한다.
    # LLM 사용량 합계 키는 본체 쪽 테스트의 몫이라 여기서 고정하지 않는다.
    expected = {
        "summarized": 2,
        "cached_skipped": 0,
        "failed": 1,
        "deferred": 0,
        "rate_limited": False,
        "retry_after": None,
        "config_error": False,
        "skipped_concurrent": False,
    }
    assert result | expected == result


async def test_summarize_skipped_for_concurrent_run_is_reported_not_retried(monkeypatch):
    # 다른 요약 실행이 진행 중이면 본체는 아무것도 하지 않고 돌아온다. 잡은 그것을
    # 재시도하지 않고(진행 중인 실행이 처리한다) 결과에 그대로 싣는다.
    _patch_summarize(monkeypatch, SummarizeResult(skipped_concurrent=True))
    result = await w.summarize_pending(_ctx())
    assert result["skipped_concurrent"] is True
    assert result["summarized"] == 0


# --- build_and_send_digest: 발송·관심사 임베딩 실패 → 결정론적 백오프 재시도 ---


def _patch_digest(monkeypatch, outcome: DigestResult | Exception) -> dict:
    """본체를 가짜로 바꾸고, 본체가 받은 키워드 인자를 담을 dict를 돌려준다."""
    seen: dict = {}

    async def fake(session, **kwargs):
        seen.update(kwargs)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(w, "build_and_send", fake)
    return seen


# EmbeddingError: embedding 전략에서 관심사 임베딩이 실패한 경우. 재시도로 바꾸지 않으면
# 그날 다이제스트가 재시도 없이 사라진다 (CLAUDE.md 절대 규칙 5).
TRANSIENT_DIGEST_ERRORS = [EmailError("ses down"), EmbeddingError("ollama down")]


@pytest.mark.parametrize("error", TRANSIENT_DIGEST_ERRORS, ids=["email", "embedding"])
@pytest.mark.parametrize(("job_try", "defer_ms"), [(1, 2000), (2, 4000), (3, 8000)])
async def test_digest_transient_failure_retries_with_deterministic_backoff(
    monkeypatch, error, job_try, defer_ms
):
    _patch_digest(monkeypatch, error)

    def forbidden(*args, **kwargs) -> float:
        raise AssertionError("발송·임베딩 재시도 경로는 jitter를 쓰지 않는다 (DESIGN §5)")

    # 워커가 jitter에 닿는 길은 rate_limit_delay 하나다(그 안에서 full_jitter를 부른다)
    monkeypatch.setattr(w, "rate_limit_delay", forbidden)

    with pytest.raises(Retry) as excinfo:
        await w.build_and_send_digest(_ctx(job_try=job_try), "2026-12-10")
    # base(2.0)·2**(job_try-1)초. jitter가 없으므로 값이 정확히 일치한다
    assert excinfo.value.defer_score == defer_ms


@pytest.mark.parametrize("error", TRANSIENT_DIGEST_ERRORS, ids=["email", "embedding"])
async def test_digest_retry_logs_the_error_that_caused_it(monkeypatch, lede_log, error):
    # Retry로 바꾸면서 원인 사슬을 끊는다(from None). 로그가 없으면 1~3번째 시도의 오류
    # 문구("ses down")는 어디에도 남지 않는다.
    _patch_digest(monkeypatch, error)
    with lede_log.at_level("WARNING", logger="lede.worker"), pytest.raises(Retry):
        await w.build_and_send_digest(_ctx(job_try=2), "2026-12-10")

    [record] = _events(lede_log, "digest_retry_scheduled")
    assert record.error == f"{type(error).__name__}: {error}"
    assert (record.digest_date, record.job_try, record.defer_seconds) == ("2026-12-10", 2, 4.0)


@pytest.mark.parametrize("error", TRANSIENT_DIGEST_ERRORS, ids=["email", "embedding"])
async def test_digest_transient_failure_on_last_try_raises(monkeypatch, error):
    # 마지막 시도에서는 Retry가 아니라 원래 예외 → 잡이 실패로 기록된다(조용히 사라지지 않음)
    _patch_digest(monkeypatch, error)
    with pytest.raises(type(error)):
        await w.build_and_send_digest(_ctx(job_try=w.MAX_TRIES), "2026-12-10")


async def test_digest_unexpected_error_is_not_turned_into_retry(monkeypatch):
    # 재시도로 바꾸는 것은 "다시 하면 될 일"뿐이다. 버그(예: ValueError)까지 Retry로
    # 감싸면 같은 실패를 네 번 반복하고 원인이 가려진다.
    _patch_digest(monkeypatch, ValueError("bug"))
    with pytest.raises(ValueError):
        await w.build_and_send_digest(_ctx(job_try=1), "2026-12-10")


@pytest.mark.parametrize(
    ("result", "payload"),
    [
        (DigestResult(status="no_seed_user"), {"status": "no_seed_user"}),
        (DigestResult(status="skipped_no_items"), {"status": "skipped_no_items"}),
        (
            DigestResult(status="already_sent", digest_id=7),
            {"status": "already_sent", "digest_id": 7},
        ),
        (
            DigestResult(status="sent", digest_id=7, items=3),
            {"status": "sent", "digest_id": 7, "items": 3},
        ),
        (  # 밀린 다이제스트를 다시 보낸 실행에만 resent 키가 생긴다
            DigestResult(status="sent", digest_id=7, items=3, resent=2),
            {"status": "sent", "digest_id": 7, "items": 3, "resent": 2},
        ),
    ],
)
async def test_digest_result_becomes_dict_with_only_relevant_keys(monkeypatch, result, payload):
    # 잡 결과의 모양(키)은 dataclass 도입 전과 같아야 한다 — 해당 없는 필드는 키가 없다
    _patch_digest(monkeypatch, result)
    assert await w.build_and_send_digest(_ctx(), "2026-12-10") == payload


async def test_digest_passes_settings_from_ctx(monkeypatch):
    seen = _patch_digest(monkeypatch, DigestResult(status="skipped_no_items"))
    ctx = _ctx(
        scoring_strategy="embedding",
        digest_top_n=2,
        digest_candidate_days=3,
        seed_user_email="someone@example.com",
    )

    await w.build_and_send_digest(ctx, "2026-12-10")

    assert seen["strategy"] == "embedding"
    assert seen["top_n"] == 2
    assert seen["candidate_days"] == 3
    assert seen["user_email"] == "someone@example.com"


async def test_digest_passes_schedule_timezone_and_a_clock_not_a_timestamp(monkeypatch):
    seen = _patch_digest(monkeypatch, DigestResult(status="skipped_no_items"))

    await w.build_and_send_digest(_ctx(schedule_timezone="UTC"), "2026-12-10")

    # 후보 기간의 시작은 digest_date의 0시(스케줄 타임존)에서 계산한다 → 타임존이 건너가야 한다
    assert seen["timezone"] == "UTC"
    # 시각 값이 아니라 "지금"을 돌려주는 함수다 — sent_at을 발송 뒤에 재기 위해서다.
    # 잡 시작 때 잰 값(now)을 넘기던 인자는 없어야 한다.
    assert "now" not in seen
    stamped = seen["clock"]()
    assert stamped.tzinfo is not None
    assert abs(datetime.now(UTC) - stamped) < timedelta(minutes=1)


async def test_digest_date_argument_is_used(monkeypatch):
    seen = _patch_digest(monkeypatch, DigestResult(status="sent", digest_id=1, items=1))
    await w.build_and_send_digest(_ctx(), "2026-12-10")
    assert seen["digest_date"] == date(2026, 12, 10)


async def test_digest_date_defaults_to_schedule_timezone_today(monkeypatch):
    seen = _patch_digest(monkeypatch, DigestResult(status="sent", digest_id=1, items=1))
    zones: list[str] = []

    def fake_today(tz: str) -> date:
        zones.append(tz)
        return date(2026, 1, 2)

    monkeypatch.setattr(w, "today_in", fake_today)
    await w.build_and_send_digest(_ctx(schedule_timezone="UTC"))
    assert seen["digest_date"] == date(2026, 1, 2)
    assert zones == ["UTC"]  # 타임존도 ctx의 설정에서


# --- WorkerSettings: 프로세스·인프라 쪽 설정 (DESIGN §2·§8) ---


def test_worker_refreshes_health_key_every_minute():
    """compose의 worker healthcheck(`arq --check`)가 읽는 키의 갱신 주기.

    Arq 기본값은 3,600초이고 키의 만료가 주기 + 1초라, 기본값이면 죽은 워커가 최대 1시간
    동안 healthy로 보인다. 값을 바꾸면 docker-compose.yml의 healthcheck 주석도 함께 볼 것.
    """
    from arq.worker import get_kwargs

    assert w.WorkerSettings.health_check_interval == 60
    # Arq가 실제로 읽는 이름인지 — 오타면 조용히 무시되고 기본값(1시간)이 적용된다
    assert get_kwargs(w.WorkerSettings)["health_check_interval"] == 60


def test_run_pipeline_keeps_its_result_for_a_day_but_others_do_not():
    """run_pipeline만 결과를 24시간 남긴다 — 스케줄러의 기동 시 따라잡기가 이미 끝난
    그날의 파이프라인을 다시 걸지 못하게 하는 것이 이 결과 키다(app/scheduler.py).

    워커 기본값(keep_result)은 건드리지 않는다: 다이제스트 잡이 시도 횟수를 넘겨 실패했을
    때의 보관 시간이 그 기본값이고(DIGEST_JOB 주석), 그것까지 하루로 늘 이유가 없다.
    """
    from arq.worker import get_kwargs

    (pipeline,) = [
        f
        for f in w.WorkerSettings.functions
        if isinstance(f, Function) and f.coroutine is w.run_pipeline
    ]
    assert pipeline.name == "run_pipeline"  # 스케줄러가 이 이름으로 건다
    assert pipeline.keep_result_s == 86_400
    assert "keep_result" not in get_kwargs(w.WorkerSettings)


# --- 관측: 실행 문맥, pipeline_started / pipeline_done, digest_done (DESIGN §8) ---


@pytest.fixture
def run_log():
    """lede.* 로거의 모든 수준 레코드를, 운영 핸들러와 같은 필터(실행 문맥)를 거쳐 모은다.

    lede_log와 다른 점: INFO도 받고(로거 수준을 테스트 동안 INFO로 둔다 — setup_logging이
    불리지 않은 채로는 루트의 WARNING이 적용된다), 문맥 필드가 레코드에 실린다.
    """
    log = _LedeLog()

    class _Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            log.records.append(record)

    handler = _Collect()
    handler.addFilter(RunContextFilter())
    logger = logging.getLogger("lede")
    level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    yield log
    logger.removeHandler(handler)
    logger.setLevel(level)


def _fake_clock(monkeypatch, step: float = 0.25) -> None:
    """워커의 시계를 "부를 때마다 step초 흐르는" 가짜로 바꾼다 — 소요 시간이 정해진 값이 된다."""
    ticks = itertools.count()
    monkeypatch.setattr(w, "_monotonic", lambda: next(ticks) * step)


def _arq_ctx(job_id: str, job_try: int = 1, **settings_overrides) -> dict:
    """Arq가 잡에 넘기는 ctx처럼 job_id까지 실은 것 (arq/worker.py run_job의 job_ctx)."""
    return _ctx(job_try=job_try, **settings_overrides) | {"job_id": job_id, "redis": FakeRedis()}


async def test_pipeline_logs_start_and_done_with_run_context_and_durations(monkeypatch, run_log):
    _patch_steps(monkeypatch)
    _fake_clock(monkeypatch)

    result = await w.run_pipeline(_arq_ctx("pipeline:2026-12-10", job_try=2), "2026-12-10")

    [started] = _events(run_log, "pipeline_started")
    [done] = _events(run_log, "pipeline_done")
    for record in (started, done):  # 한 실행의 줄들을 묶는 값이 모든 줄에 실린다
        assert record.job == "run_pipeline"
        assert record.job_id == "pipeline:2026-12-10"
        assert record.job_try == 2
        assert record.digest_date == "2026-12-10"
    assert (started.scoring_strategy, started.max_tries) == ("jaccard", w.MAX_TRIES)
    # 시계를 부를 때마다 0.25초: 단계마다 시작·끝 한 번씩 = 250ms. 건너뛴 임베딩은 키가 없다
    assert done.stage_ms == {"collect": 250, "summarize": 250}
    assert done.duration_ms == 1250  # 시작 1 + 단계 2×2 + 끝 1 = 여섯 번째 호출
    assert done.levelno == logging.INFO
    assert done.problems == []
    assert done.digest == {
        "job_id": "digest:2026-12-10",
        "digest_date": "2026-12-10",
        "enqueued": True,
    }
    # 잡 결과(Redis에 24시간 남는다)에도 같은 값이 실린다
    assert result["stage_ms"] == done.stage_ms
    assert result["duration_ms"] == done.duration_ms


async def test_pipeline_done_times_the_embed_stage_when_it_runs(monkeypatch, run_log):
    _patch_steps(monkeypatch)
    await w.run_pipeline(_arq_ctx("p", scoring_strategy="embedding"), "2026-12-10")

    [done] = _events(run_log, "pipeline_done")
    assert set(done.stage_ms) == {"collect", "summarize", "embed"}
    assert all(isinstance(ms, int) and ms >= 0 for ms in done.stage_ms.values())
    assert isinstance(done.duration_ms, int)


@pytest.mark.parametrize(
    ("summarize", "problems"),
    [
        (
            {"summarized": 0, "deferred": 7, "config_error": True},
            ["summarize_config_error", "summarize_deferred"],
        ),
        ({"summarized": 2, "failed": 1}, ["summarize_failed"]),
        (
            {"summarized": 1, "rate_limited": True, "deferred": 3},
            ["summarize_rate_limited", "summarize_deferred"],
        ),
    ],
    ids=["config_error", "dead_letter", "rate_limited_on_last_try"],
)
async def test_pipeline_done_is_a_warning_when_the_run_left_something_to_look_at(
    monkeypatch, run_log, summarize, problems
):
    # 잡은 끝까지 갔다(다이제스트도 건다). 하지만 하루 한 줄인 요약 줄이 늘 INFO면
    # "WARNING 이상만 보기"로는 이런 날을 고를 수 없다.
    async def degraded(ctx):
        return summarize

    _patch_steps(monkeypatch, summarize=degraded)
    ctx = _arq_ctx("p")
    await w.run_pipeline(ctx, "2026-12-10")

    [done] = _events(run_log, "pipeline_done")
    assert done.levelno == logging.WARNING
    assert done.problems == problems
    assert len(ctx["redis"].calls) == 1


async def test_pipeline_done_counts_failed_sources_and_embed_batches_as_problems(
    monkeypatch, run_log
):
    _patch_steps(monkeypatch)

    async def collect(ctx):
        return {"new": 1, "failed": 1}

    async def embed(ctx):
        return {"embedded": 0, "failed_batches": 2}

    monkeypatch.setattr(w, "collect_feeds", collect)
    monkeypatch.setattr(w, "embed_pending", embed)
    await w.run_pipeline(_arq_ctx("p", scoring_strategy="embedding"), "2026-12-10")

    [done] = _events(run_log, "pipeline_done")
    assert done.problems == ["collect_failed", "embed_failed_batches"]


async def test_pipeline_failure_log_bounds_the_error_and_says_where_it_stopped(
    monkeypatch, run_log
):
    # DBAPIError의 문구에는 SQL과 파라미터 조각이 실린다 — 다른 곳과 같은 상한으로 자른다.
    async def crash(ctx):
        raise RuntimeError("INSERT INTO contents ... " + "p" * 10_000)

    _patch_steps(monkeypatch, summarize=crash)
    _fake_clock(monkeypatch)

    with pytest.raises(RuntimeError):
        await w.run_pipeline(_arq_ctx("pipeline:2026-12-10"), "2026-12-10")

    [record] = _events(run_log, "pipeline_failed_digest_enqueued")
    assert len(record.error) == ERROR_TEXT_LIMIT
    assert record.error.startswith("RuntimeError: INSERT INTO contents")
    assert record.stage_ms == {"collect": 250, "summarize": 250}  # 마지막 키가 실패한 단계
    assert record.duration_ms == 1250
    assert record.job_id == "pipeline:2026-12-10"
    assert _events(run_log, "pipeline_done") == []  # 끝까지 가지 못한 실행에는 없다


async def test_stage_logs_inside_the_pipeline_belong_to_the_pipeline_run(monkeypatch, run_log):
    # run_pipeline이 단계 잡을 직접 부를 때는 문맥을 새로 열지 않는다 — 요약 본체가 남기는
    # 줄(dead-letter, LLM 사용량)이 그 파이프라인 실행의 job_id로 묶여야 한다.
    _patch_steps(monkeypatch)
    monkeypatch.setattr(w, "summarize_pending", _REAL_SUMMARIZE_PENDING)

    async def body(session, provider, **kwargs):
        logging.getLogger("lede.summarize").warning("x", extra={"event": "from_body"})
        return SummarizeResult(summarized=1)

    monkeypatch.setattr(w, "summarize_pending_contents", body)
    await w.run_pipeline(_arq_ctx("pipeline:2026-12-10"), "2026-12-10")

    [record] = _events(run_log, "from_body")
    assert (record.job, record.job_id) == ("run_pipeline", "pipeline:2026-12-10")
    assert record.digest_date == "2026-12-10"


async def test_stage_job_run_on_its_own_opens_its_own_context(monkeypatch, run_log):
    async def body(session, provider, **kwargs):
        logging.getLogger("lede.summarize").warning("x", extra={"event": "from_body"})
        return SummarizeResult(summarized=1)

    monkeypatch.setattr(w, "summarize_pending_contents", body)
    await w.summarize_pending(_arq_ctx("manual-uuid", job_try=3))

    [record] = _events(run_log, "from_body")
    assert (record.job, record.job_id, record.job_try) == ("summarize_pending", "manual-uuid", 3)
    assert not hasattr(record, "digest_date")  # 날짜가 없는 잡


async def test_run_context_is_cleared_after_a_job_however_it_ends(monkeypatch):
    # 태스크를 거치지 않고 직접 부른 경우에도 다음 호출로 새지 않는다(성공·예외·Retry·취소).
    real_digest = w.build_and_send_digest  # _patch_steps가 "불리면 실패"로 바꾸기 전에
    _patch_steps(monkeypatch)
    await w.run_pipeline(_arq_ctx("a"), "2026-12-10")
    assert current_run_context() == {}

    for error in (ValueError("bug"), Retry(defer=1), asyncio.CancelledError()):

        async def fail(ctx, error=error):
            raise error

        monkeypatch.setattr(w, "summarize_pending", fail)
        with pytest.raises(type(error)):
            await w.run_pipeline(_arq_ctx("b"), "2026-12-10")
        assert current_run_context() == {}

    _patch_digest(monkeypatch, EmailError("ses down"))
    with pytest.raises(Retry):
        await real_digest(_arq_ctx("digest:2026-12-10"), "2026-12-10")
    assert current_run_context() == {}


async def test_two_jobs_running_concurrently_keep_their_own_context(monkeypatch, run_log):
    # Arq는 잡마다 태스크를 만든다(arq/worker.py run_job) — gather도 그렇다. 두 다이제스트
    # 잡이 번갈아 돌며 남기는 줄에 상대의 job_id·digest_date가 섞이지 않아야 한다.
    both_inside = asyncio.Barrier(2)

    async def body(session, *, digest_date, **kwargs):
        await both_inside.wait()  # 둘 다 문맥을 연 뒤에야 로그를 남긴다
        for _ in range(3):
            logging.getLogger("lede.digest").warning(
                "x", extra={"event": "from_body", "expected": digest_date.isoformat()}
            )
            await asyncio.sleep(0)
        return DigestResult(status="skipped_no_items")

    monkeypatch.setattr(w, "build_and_send", body)

    await asyncio.gather(
        w.build_and_send_digest(_arq_ctx("digest:2026-12-10"), "2026-12-10"),
        w.build_and_send_digest(_arq_ctx("digest:2026-12-11", job_try=3), "2026-12-11"),
    )

    lines = _events(run_log, "from_body") + _events(run_log, "digest_done")
    assert len(lines) == 8
    for record in lines:
        expected = getattr(record, "expected", record.digest_date)
        assert record.digest_date == expected
        assert record.job_id == f"digest:{expected}"
        assert record.job_try == (3 if expected == "2026-12-11" else 1)
    assert current_run_context() == {}  # 잡을 띄운 쪽에는 남지 않는다


@pytest.mark.parametrize(
    ("result", "level", "fields"),
    [
        (
            DigestResult(status="sent", digest_id=7, items=3, resent=2),
            logging.INFO,
            {"status": "sent", "digest_id": 7, "items": 3, "resent": 2},
        ),
        (
            DigestResult(status="already_sent", digest_id=7),
            logging.INFO,
            {"status": "already_sent", "digest_id": 7, "items": 0, "resent": 0},
        ),
        (  # 매칭 0건인 날 — digests 행도 없다. 이 줄이 "왜 메일이 안 왔는가"의 유일한 기록
            DigestResult(status="skipped_no_items"),
            logging.INFO,
            {"status": "skipped_no_items", "digest_id": None, "items": 0, "resent": 0},
        ),
        (  # 잡은 성공으로 끝나지만 seed를 넣기 전에는 메일이 영영 안 나간다 → ERROR
            DigestResult(status="no_seed_user"),
            logging.ERROR,
            {"status": "no_seed_user", "digest_id": None, "items": 0, "resent": 0},
        ),
    ],
    ids=["sent", "already_sent", "skipped_no_items", "no_seed_user"],
)
async def test_digest_job_logs_its_outcome(monkeypatch, run_log, result, level, fields):
    _patch_digest(monkeypatch, result)
    _fake_clock(monkeypatch)

    await w.build_and_send_digest(_arq_ctx("digest:2026-12-10", job_try=2), "2026-12-10")

    [done] = _events(run_log, "digest_done")
    assert done.levelno == level
    assert {key: getattr(done, key) for key in fields} == fields
    assert done.duration_ms == 250
    # 날짜·잡 식별자는 실행 문맥에서 온다
    assert done.digest_date == "2026-12-10"
    assert (done.job, done.job_id, done.job_try) == (
        "build_and_send_digest",
        "digest:2026-12-10",
        2,
    )


async def test_digest_job_that_retries_logs_no_outcome_yet(monkeypatch, run_log):
    _patch_digest(monkeypatch, EmailError("ses down"))
    with pytest.raises(Retry):
        await w.build_and_send_digest(_arq_ctx("digest:2026-12-10"), "2026-12-10")
    assert _events(run_log, "digest_done") == []
    assert _events(run_log, "digest_failed") == []


async def test_digest_job_logs_failure_when_retries_are_used_up(monkeypatch, run_log):
    # Arq도 이 예외를 남기지만 그 줄은 워커의 태스크에서 찍혀 실행 문맥이 없다.
    _patch_digest(monkeypatch, EmailError("ses down " + "x" * 10_000))
    with pytest.raises(EmailError):
        await w.build_and_send_digest(
            _arq_ctx("digest:2026-12-10", job_try=w.MAX_TRIES), "2026-12-10"
        )

    [failed] = _events(run_log, "digest_failed")
    assert failed.levelno == logging.ERROR
    assert failed.error.startswith("EmailError: ses down")
    assert len(failed.error) == ERROR_TEXT_LIMIT
    assert (failed.digest_date, failed.job_try) == ("2026-12-10", w.MAX_TRIES)
    assert _events(run_log, "digest_done") == []
