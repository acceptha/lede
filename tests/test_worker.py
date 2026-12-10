"""워커 잡(얇은 래퍼) 단위 테스트 — 본체를 가짜로 바꿔 DB·LLM·네트워크 없이 검증.

여기서 보는 것은 래퍼의 책임뿐이다: 단계 순서, 인자 전달, 본체 결과 → Arq Retry 변환.
본체(수집·요약·발송)의 동작은 실 DB로 tests/integration/test_pipeline_jobs.py가 검증한다.
"""

from contextlib import asynccontextmanager
from datetime import date

import pytest
from arq import Retry

import app.worker as w
from app.email.sender import EmailError
from app.summarize.pipeline import SummarizeResult


@asynccontextmanager
async def _no_session():
    yield None  # 본체를 가짜로 바꾸므로 세션은 쓰이지 않는다


def _ctx(job_try: int = 1) -> dict:
    return {
        "job_try": job_try,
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
    monkeypatch.setattr(w.settings, "scoring_strategy", "embedding")

    result = await w.run_pipeline(_ctx(), "2026-12-10")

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
    monkeypatch.setattr(w.settings, "scoring_strategy", "jaccard")

    result = await w.run_pipeline(_ctx(), "2026-12-10")

    assert calls == []  # 쓰지 않을 벡터는 만들지 않는다
    assert "skipped" in result["embed"]


# --- summarize_pending: 429 → full jitter 재시도 -----------------------------


def _patch_summarize(monkeypatch, result: SummarizeResult) -> None:
    async def fake(session, provider, **kwargs):
        return result

    monkeypatch.setattr(w, "summarize_pending_contents", fake)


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
    _patch_summarize(monkeypatch, SummarizeResult(summarized=2, failed=1))
    result = await w.summarize_pending(_ctx())
    assert result == {
        "summarized": 2,
        "cached_skipped": 0,
        "failed": 1,
        "deferred": 0,
        "rate_limited": False,
    }


# --- build_and_send_digest: 발송 실패 → 결정론적 백오프 재시도 ----------------


async def test_digest_email_failure_retries_with_deterministic_backoff(monkeypatch):
    async def fake(session, **kwargs):
        raise EmailError("ses down")

    monkeypatch.setattr(w, "build_and_send", fake)
    with pytest.raises(Retry) as excinfo:
        await w.build_and_send_digest(_ctx(job_try=2), "2026-12-10")
    # job_try=2 → 2·base(2.0) = 4초. jitter가 없으므로 값이 정확히 일치한다
    assert excinfo.value.defer_score == 4000


async def test_digest_email_failure_on_last_try_raises(monkeypatch):
    async def fake(session, **kwargs):
        raise EmailError("ses down")

    monkeypatch.setattr(w, "build_and_send", fake)
    with pytest.raises(EmailError):
        await w.build_and_send_digest(_ctx(job_try=w.MAX_TRIES), "2026-12-10")


async def test_digest_date_argument_is_used(monkeypatch):
    seen: dict = {}

    async def fake(session, **kwargs):
        seen.update(kwargs)
        return {"status": "sent"}

    monkeypatch.setattr(w, "build_and_send", fake)
    await w.build_and_send_digest(_ctx(), "2026-12-10")
    assert seen["digest_date"] == date(2026, 12, 10)


async def test_digest_date_defaults_to_schedule_timezone_today(monkeypatch):
    seen: dict = {}

    async def fake(session, **kwargs):
        seen.update(kwargs)
        return {"status": "sent"}

    monkeypatch.setattr(w, "build_and_send", fake)
    monkeypatch.setattr(w, "today_in", lambda tz: date(2026, 1, 2))
    await w.build_and_send_digest(_ctx())
    assert seen["digest_date"] == date(2026, 1, 2)
