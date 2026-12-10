"""스케줄러 단위 테스트 — 다이제스트 날짜가 enqueue 시점에 확정되는지 (DESIGN §5).

Redis도 APScheduler도 띄우지 않는다. 큐 자리에 호출을 기록하는 가짜를 넣고,
enqueue_daily_pipeline이 "무슨 이름의 잡을 어떤 인자로" 등록하는지만 본다.
"""

import inspect
from datetime import UTC, date, datetime

import pytest

from app import worker
from app.config import Settings
from app.scheduler import PIPELINE_JOB_NAME, enqueue_daily_pipeline

# 경계 시각: UTC로는 12월 9일 밤, 서울(UTC+9)로는 이미 12월 10일 아침 08:30.
# 스케줄(KST 08:00)이 실제로 도는 시간대라 "하루 밀림" 버그가 드러나는 지점이다.
NOW = datetime(2026, 12, 9, 23, 30, tzinfo=UTC)


class _Job:
    job_id = "job-1"


class FakeQueue:
    """Arq 풀 대역 — enqueue_job 호출을 그대로 적어 둔다."""

    def __init__(self, job: _Job | None = None) -> None:
        self.calls: list[tuple[str, tuple, dict]] = []
        self._job = job if job is not None else _Job()

    async def enqueue_job(self, function: str, *args, **kwargs):
        self.calls.append((function, args, kwargs))
        return self._job


def _settings(timezone: str) -> Settings:
    # _env_file=None + 명시 인자 → 개발자의 .env·환경변수와 무관하게 타임존이 고정된다
    return Settings(_env_file=None, schedule_timezone=timezone)


@pytest.mark.parametrize(
    "timezone,expected",
    [
        ("Asia/Seoul", "2026-12-10"),  # 스케줄 타임존 기준 — 서버 시계(UTC)의 날짜가 아니다
        ("UTC", "2026-12-09"),
    ],
)
async def test_digest_date_is_fixed_in_schedule_timezone(timezone, expected):
    queue = FakeQueue()

    returned = await enqueue_daily_pipeline(queue, _settings(timezone), now=NOW)

    assert queue.calls == [(PIPELINE_JOB_NAME, (expected,), {})]
    assert returned == expected


async def test_enqueued_job_matches_worker_signature():
    """스케줄러가 큐에 넣는 이름·인자가 워커의 잡과 맞는지.

    Arq는 잡을 문자열 이름으로 찾는다. 워커 쪽 함수 이름이나 인자가 바뀌면 enqueue는
    성공하고 워커에서만 실패하므로(그날 다이제스트가 조용히 안 나감), 여기서 묶어 둔다.
    """
    queue = FakeQueue()
    await enqueue_daily_pipeline(queue, _settings("Asia/Seoul"), now=NOW)
    name, args, kwargs = queue.calls[0]

    # 이름: 워커 함수의 실제 이름이고, 워커에 등록돼 있어야 한다
    assert name == worker.run_pipeline.__name__
    assert worker.run_pipeline in worker.WorkerSettings.functions

    # 인자: Arq가 ctx를 첫 인자로 붙여 run_pipeline(ctx, *args, **kwargs)로 부른다.
    # bind가 통과하면 개수·이름이 맞는 것이고, 넘긴 값은 digest_date 자리에 들어가야 한다.
    bound = inspect.signature(worker.run_pipeline).bind({}, *args, **kwargs)
    assert bound.arguments["digest_date"] == "2026-12-10"
    # run_pipeline은 이 문자열을 그대로 다이제스트 잡에 넘기고(tests/test_worker.py),
    # 그 잡이 date.fromisoformat으로 읽는다(build_and_send_digest)
    assert date.fromisoformat(bound.arguments["digest_date"]) == date(2026, 12, 10)


async def test_enqueue_tolerates_duplicate_job():
    # Arq의 enqueue_job은 같은 job_id가 이미 있으면 None을 돌려준다. 로그를 남기다 죽지 않아야 한다.
    class _NoneQueue(FakeQueue):
        async def enqueue_job(self, function: str, *args, **kwargs):
            await super().enqueue_job(function, *args, **kwargs)
            return None

    queue = _NoneQueue()
    assert await enqueue_daily_pipeline(queue, _settings("UTC"), now=NOW) == "2026-12-09"
    assert len(queue.calls) == 1


async def test_now_defaults_to_real_clock():
    # 운영 경로(now 생략)도 인자 하나짜리 ISO 날짜를 넣는다. 값은 실제 시각이라 형식만 본다.
    queue = FakeQueue()
    returned = await enqueue_daily_pipeline(queue, _settings("Asia/Seoul"))
    ((_, args, _),) = queue.calls
    assert args == (returned,)
    date.fromisoformat(returned)
