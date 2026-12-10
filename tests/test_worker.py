"""워커 잡(얇은 래퍼) 단위 테스트 — 본체를 가짜로 바꿔 DB·LLM·네트워크 없이 검증.

여기서 보는 것은 래퍼의 책임뿐이다: 단계 순서, 인자 전달(설정은 ctx에서),
본체 결과 → Arq Retry·dict 변환.
본체(수집·요약·발송)의 동작은 실 DB로 tests/integration/test_pipeline_jobs.py가 검증한다.
"""

from contextlib import asynccontextmanager
from datetime import date

import pytest
from arq import Retry

import app.worker as w
from app.collect.pipeline import CollectSummary
from app.config import Settings
from app.digest.pipeline import DigestResult
from app.email.sender import EmailError
from app.embedding.pipeline import EmbedResult
from app.embedding.provider import EmbeddingError
from app.summarize.pipeline import SummarizeResult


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


# --- run_pipeline ----------------------------------------------------------


async def test_run_pipeline_runs_steps_in_order(monkeypatch):
    calls: list[str] = []

    async def fake_collect(ctx):
        calls.append("collect")
        return {"new": 3}

    async def fake_summarize(ctx):
        calls.append("summarize")
        return {"summarized": 3}

    async def fake_embed(ctx):
        calls.append("embed")
        return {"embedded": 3}

    async def fake_digest(ctx, digest_date=None):
        calls.append(f"digest:{digest_date}")
        return {"status": "sent", "items": 2}

    monkeypatch.setattr(w, "collect_feeds", fake_collect)
    monkeypatch.setattr(w, "summarize_pending", fake_summarize)
    monkeypatch.setattr(w, "embed_pending", fake_embed)
    monkeypatch.setattr(w, "build_and_send_digest", fake_digest)

    result = await w.run_pipeline(_ctx(scoring_strategy="embedding"), "2026-12-10")

    # 수집 → 요약 → 임베딩 → 다이제스트 순서, 날짜 인자는 다이제스트 단계까지 전달
    assert calls == ["collect", "summarize", "embed", "digest:2026-12-10"]
    assert result["collect"]["new"] == 3
    assert result["summarize"]["summarized"] == 3
    assert result["embed"]["embedded"] == 3
    assert result["digest"]["status"] == "sent"


async def test_run_pipeline_skips_embedding_when_strategy_does_not_use_it(monkeypatch):
    calls: list[str] = []

    async def step(ctx, *args):
        return {}

    async def fake_embed(ctx):
        calls.append("embed")
        return {}

    monkeypatch.setattr(w, "collect_feeds", step)
    monkeypatch.setattr(w, "summarize_pending", step)
    monkeypatch.setattr(w, "embed_pending", fake_embed)
    monkeypatch.setattr(w, "build_and_send_digest", step)

    result = await w.run_pipeline(_ctx(scoring_strategy="jaccard"), "2026-12-10")

    assert calls == []  # 쓰지 않을 벡터는 만들지 않는다
    assert result["embed"] == {"skipped": "scoring_strategy=jaccard"}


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


async def test_embed_pending_returns_dict(monkeypatch):
    async def fake(session, provider, **kwargs):
        return EmbedResult(embedded=3, failed_batches=1)

    monkeypatch.setattr(w, "embed_pending_summaries", fake)
    assert await w.embed_pending(_ctx()) == {"embedded": 3, "failed_batches": 1}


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
async def test_summarize_rate_limited_retries_job_with_full_jitter(monkeypatch, job_try):
    _patch_summarize(monkeypatch, SummarizeResult(summarized=1, rate_limited=True))
    # jitter는 무작위라 값을 단언할 수 없다 → 워커가 보는 full_jitter를 고정값으로 바꿔
    # "그 값이 Retry의 defer로 실려 가는지"와 "몇 번째 시도로 불렀는지"를 본다.
    # 이게 없으면 defer가 빠지거나 결정론적 백오프로 바뀌어도 Retry만 나면 통과한다.
    seen: list[int] = []

    def fake_jitter(attempt: int) -> float:
        seen.append(attempt)
        return 1.234

    def forbidden(attempt: int) -> float:
        raise AssertionError("LLM 재시도 경로는 결정론적 백오프를 쓰지 않는다 (DESIGN §5)")

    monkeypatch.setattr(w, "full_jitter", fake_jitter)
    monkeypatch.setattr(w, "deterministic_backoff", forbidden)

    with pytest.raises(Retry) as excinfo:
        await w.summarize_pending(_ctx(job_try=job_try))

    assert seen == [job_try]  # 시도 횟수가 그대로 넘어가야 상한이 지수로 자란다
    assert excinfo.value.defer_score == 1234  # arq는 defer를 ms 정수로 보관한다


async def test_summarize_rate_limited_on_last_try_returns_instead_of_failing(monkeypatch):
    # 마지막 시도의 429는 잡을 죽이지 않는다 → run_pipeline이 다이제스트까지 진행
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
        )
    )
    # 본체에는 기본값이 없다 — 네 값 모두 ctx의 설정에서 건너가야 한다
    assert seen == {
        "chars_per_min": 321,
        "max_chars": 4000,
        "batch_limit": 9,
        "deadletter_max_attempts": 2,
    }
    assert result == {
        "summarized": 2,
        "cached_skipped": 0,
        "failed": 1,
        "deferred": 0,
        "rate_limited": False,
    }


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

    def forbidden(attempt: int) -> float:
        raise AssertionError("발송·임베딩 재시도 경로는 jitter를 쓰지 않는다 (DESIGN §5)")

    monkeypatch.setattr(w, "full_jitter", forbidden)

    with pytest.raises(Retry) as excinfo:
        await w.build_and_send_digest(_ctx(job_try=job_try), "2026-12-10")
    # base(2.0)·2**(job_try-1)초. jitter가 없으므로 값이 정확히 일치한다
    assert excinfo.value.defer_score == defer_ms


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
