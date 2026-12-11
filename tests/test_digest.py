"""다이제스트 렌더 + 이메일 sender 단위 테스트 — 실발송 0회 (Fake 주입)."""

from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta, timezone

import pytest
from arq import Retry

from app import worker
from app.config import Settings
from app.digest.pipeline import DigestLockTimeoutError, candidate_window_start
from app.digest.service import DigestItemView, render_email
from app.email.senders.fake import FakeEmailSender
from app.retry import deterministic_backoff


def _items() -> list[DigestItemView]:
    return [
        DigestItemView(
            title="제목A", summary="요약1\n요약2\n요약3", reading_time=5, url="https://e.com/a"
        ),
        DigestItemView(title="제목B", summary="한 줄 요약", reading_time=2, url="https://e.com/b"),
    ]


def test_render_email_lists_items_with_reading_time_and_link():
    subject, text, html = render_email(digest_date=date(2026, 6, 16), items=_items())
    assert "2026-06-16" in subject
    assert "2건" in subject
    # text 본문
    assert "제목A" in text
    assert "요약1" in text
    assert "5분" in text
    assert "https://e.com/a" in text
    # html 본문
    assert "제목B" in html
    assert "원문" in html


def test_render_email_escapes_untrusted_fields():
    items = [
        DigestItemView(
            title="<script>x</script>",
            summary="a & b",
            reading_time=1,
            url="https://e.com/x?q=1&y=2",
        )
    ]
    _, _, html = render_email(digest_date=date(2026, 6, 16), items=items)
    assert "<script>" not in html  # 이스케이프됨
    assert "&lt;script&gt;" in html
    assert "a &amp; b" in html


async def test_fake_email_sender_records_without_sending():
    sender = FakeEmailSender()
    await sender.send(to="a@b.com", subject="s", text="t", html="<p>t</p>")
    assert len(sender.sent) == 1
    assert sender.sent[0].to == "a@b.com"
    assert sender.sent[0].subject == "s"


def test_candidate_window_starts_at_midnight_of_schedule_timezone_n_days_before_digest_date():
    # 시작 시각은 실행 시각이 아니라 digest_date에서 나온다 — 같은 날짜면 언제 돌려도 같다.
    # 0시는 스케줄 타임존의 0시다(UTC 0시가 아님): KST 12/3 00:00 = UTC 12/2 15:00.
    start = candidate_window_start(
        digest_date=date(2026, 12, 10), candidate_days=7, timezone="Asia/Seoul"
    )
    assert start == datetime(2026, 12, 3, 0, 0, tzinfo=timezone(timedelta(hours=9)))
    assert start == datetime(2026, 12, 2, 15, 0, tzinfo=UTC)


# --- 락 대기 상한 초과 → 잡의 재시도 -------------------------------------------
# 본체가 실제 락에서 이 오류를 올리는지는 tests/integration/test_pipeline_jobs.py가 본다.
# 여기서는 그 오류가 잡에서 무엇이 되는지를 본다.


def _job_ctx(job_try: int) -> dict:
    @asynccontextmanager
    async def no_session():
        yield None  # 본체를 가짜로 바꾸므로 세션은 쓰이지 않는다

    return {
        "job_try": job_try,
        "settings": Settings(_env_file=None),
        "session_factory": no_session,
        "embedding_provider": None,
        "email_sender": None,
    }


def _lock_always_times_out(monkeypatch) -> None:
    async def fake(session, **kwargs):
        raise DigestLockTimeoutError("다이제스트 락을 60초 안에 잡지 못했습니다")

    monkeypatch.setattr(worker, "build_and_send", fake)


@pytest.mark.parametrize("job_try", [1, 2, 3])
async def test_lock_timeout_makes_the_digest_job_retry_with_deterministic_backoff(
    monkeypatch, job_try
):
    # 발송 실패와 같은 백오프(무작위화 없음)로 미룬다. 그동안 앞선 실행이 끝나면 재시도는
    # already_sent로 끝난다. 원인 불명의 실패(Arq가 재시도하지 않는 예외)로 끝나면 안 된다.
    _lock_always_times_out(monkeypatch)
    with pytest.raises(Retry) as excinfo:
        await worker.build_and_send_digest(_job_ctx(job_try), "2026-12-10")
    assert excinfo.value.defer_score == deterministic_backoff(job_try) * 1000  # ms


async def test_lock_timeout_on_the_last_try_fails_the_job_under_its_own_name(monkeypatch):
    # 끝까지 못 잡으면 락을 쥔 쪽이 멈춘 것이다. 조용히 끝내지 않고 이 이름으로 실패를 남긴다.
    _lock_always_times_out(monkeypatch)
    with pytest.raises(DigestLockTimeoutError):
        await worker.build_and_send_digest(_job_ctx(worker.MAX_TRIES), "2026-12-10")
