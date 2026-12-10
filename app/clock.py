"""날짜 기준 — "오늘"은 서버 시계가 아니라 스케줄 타임존으로 정한다.

컨테이너의 시스템 타임존은 UTC다. 스케줄이 Asia/Seoul 08:00이면 그 순간 UTC는
전날 23:00이라, `date.today()`를 쓰면 다이제스트 날짜가 하루 밀린다.
"""

from datetime import date, datetime
from zoneinfo import ZoneInfo


def today_in(timezone: str, *, now: datetime | None = None) -> date:
    """timezone 기준의 오늘 날짜. now는 테스트용 주입(aware datetime)."""
    tz = ZoneInfo(timezone)
    current = now.astimezone(tz) if now is not None else datetime.now(tz)
    return current.date()
