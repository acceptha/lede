"""날짜 기준 단위 테스트 — "오늘"은 스케줄 타임존으로 정한다."""

from datetime import UTC, date, datetime

from app.clock import today_in


def test_kst_morning_is_next_day_relative_to_utc():
    # 스케줄 시각 KST 08:00 = UTC 전날 23:00. UTC 날짜를 쓰면 하루 밀린다.
    now = datetime(2026, 12, 9, 23, 0, tzinfo=UTC)
    assert today_in("Asia/Seoul", now=now) == date(2026, 12, 10)
    assert today_in("UTC", now=now) == date(2026, 12, 9)
