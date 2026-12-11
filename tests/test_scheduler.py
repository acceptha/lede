"""스케줄러 단위 테스트 — 다이제스트 날짜가 enqueue 시점에 확정되는지 (DESIGN §5).

Redis도 APScheduler도 띄우지 않는다. 큐 자리에 호출을 기록하는 가짜를 넣고,
enqueue_daily_pipeline이 "무슨 이름의 잡을 어떤 인자로" 등록하는지만 본다.
"""

import inspect
import logging
from datetime import UTC, date, datetime

import pytest
from arq.worker import Function
from redis.exceptions import ConnectionError as RedisConnectionError

from app import worker
from app.config import Settings
from app.scheduler import (
    ENQUEUE_MAX_TRIES,
    PIPELINE_JOB_NAME,
    EnqueueGaveUp,
    catch_up_missed_run,
    enqueue_daily_pipeline,
    enqueue_with_retry,
    pipeline_job_id,
    run_scheduled_enqueue,
    scheduled_time_passed,
)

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


def _settings(timezone: str, **overrides) -> Settings:
    # _env_file=None + 명시 인자 → 개발자의 .env·환경변수와 무관하게 값이 고정된다.
    # 스케줄 시각·따라잡기도 명시한다(기본 08:00, 켜짐) — 환경변수가 끼어들지 못하게.
    values = {"schedule_hour": 8, "schedule_minute": 0, "schedule_catch_up": True} | overrides
    return Settings(_env_file=None, schedule_timezone=timezone, **values)


def _registered_run_pipeline() -> Function:
    """WorkerSettings.functions에 등록된 run_pipeline (Arq Function으로 감싸 등록돼 있다)."""
    (found,) = [
        f
        for f in worker.WorkerSettings.functions
        if isinstance(f, Function) and f.coroutine is worker.run_pipeline
    ]
    return found


class FlakyQueue(FakeQueue):
    """처음 failures번은 연결 오류를 내고 그 뒤에는 받는다 — 잠깐 안 닿는 Redis 대역."""

    def __init__(self, failures: int, error: Exception | None = None) -> None:
        super().__init__()
        self._failures = failures
        self._error = error if error is not None else RedisConnectionError("connection refused")

    async def enqueue_job(self, function: str, *args, **kwargs):
        await super().enqueue_job(function, *args, **kwargs)
        if len(self.calls) <= self._failures:
            raise self._error
        return self._job


class SleepRecorder:
    """asyncio.sleep 대역 — 기다리지 않고 요청된 대기 시간만 적는다."""

    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)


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

    # job id도 같은 날짜에서 나온다 — 스케줄 타임존 기준 날짜가 그대로 실린다
    assert queue.calls == [(PIPELINE_JOB_NAME, (expected,), {"_job_id": f"pipeline:{expected}"})]
    assert returned == expected


def test_pipeline_job_id_is_derived_from_date_only():
    """같은 날짜는 같은 id, 다른 날짜는 다른 id — Arq가 같은 날의 두 번째 enqueue를 거절한다.

    다이제스트 잡의 id(digest:<날짜>)와 겹치면 안 된다: Arq의 id는 잡 종류와 무관하게
    하나의 공간이라, 겹치면 run_pipeline이 도는 동안 다이제스트 잡이 걸리지 않는다.
    """
    assert pipeline_job_id("2026-12-10") == pipeline_job_id("2026-12-10") == "pipeline:2026-12-10"
    assert pipeline_job_id("2026-12-11") != pipeline_job_id("2026-12-10")
    assert pipeline_job_id("2026-12-10") != worker.digest_job_id("2026-12-10")


async def test_same_day_enqueued_twice_uses_the_same_job_id():
    # 스케줄러가 둘 떠서 같은 날 두 번 걸어도 id가 같다 → 두 번째는 Arq가 거절한다(None)
    queue = FakeQueue()
    settings = _settings("Asia/Seoul")
    await enqueue_daily_pipeline(queue, settings, now=NOW)
    await enqueue_daily_pipeline(queue, settings, now=NOW.replace(minute=59))
    assert [kwargs["_job_id"] for _, _, kwargs in queue.calls] == ["pipeline:2026-12-10"] * 2


async def test_enqueued_job_matches_worker_signature():
    """스케줄러가 큐에 넣는 이름·인자가 워커의 잡과 맞는지.

    Arq는 잡을 문자열 이름으로 찾는다. 워커 쪽 함수 이름이나 인자가 바뀌면 enqueue는
    성공하고 워커에서만 실패하므로(그날 다이제스트가 조용히 안 나감), 여기서 묶어 둔다.
    """
    queue = FakeQueue()
    await enqueue_daily_pipeline(queue, _settings("Asia/Seoul"), now=NOW)
    name, args, kwargs = queue.calls[0]
    # 밑줄로 시작하는 키워드(_job_id 등)는 Arq의 enqueue 옵션이다 — 잡 함수로 넘어가지 않는다
    assert set(kwargs) == {"_job_id"}
    kwargs = {}

    # 이름: 워커 함수의 실제 이름이고, 워커에 등록돼 있어야 한다
    assert name == worker.run_pipeline.__name__
    assert _registered_run_pipeline().name == name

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
    ((_, args, kwargs),) = queue.calls
    assert args == (returned,)
    assert kwargs == {"_job_id": pipeline_job_id(returned)}
    date.fromisoformat(returned)


# --- 기동 시 따라잡기 (DESIGN §2) ---
#
# 스케줄은 KST 08:00. 아래 시각은 모두 UTC로 적는다 — 컨테이너의 시계가 UTC다.


@pytest.mark.parametrize(
    "now,expected",
    [
        (datetime(2026, 12, 9, 22, 59, 59, tzinfo=UTC), False),  # KST 12/10 07:59:59
        (datetime(2026, 12, 9, 23, 0, tzinfo=UTC), True),  # KST 12/10 08:00:00 — 정각 포함
        (datetime(2026, 12, 10, 14, 59, tzinfo=UTC), True),  # KST 12/10 23:59
        (datetime(2026, 12, 10, 15, 0, tzinfo=UTC), False),  # KST 12/11 00:00 — 새 날, 아직 전
    ],
)
def test_scheduled_time_passed_is_judged_in_schedule_timezone(now, expected):
    assert scheduled_time_passed(_settings("Asia/Seoul"), now) is expected


async def test_no_catch_up_when_started_before_scheduled_time():
    # KST 07:30에 떴다 → 오늘 분은 정시 실행이 건다. 여기서 걸면 30분 일찍 도는 셈이다.
    queue = FakeQueue()
    now = datetime(2026, 12, 9, 22, 30, tzinfo=UTC)

    assert await catch_up_missed_run(queue, _settings("Asia/Seoul"), now=now) is None
    assert queue.calls == []


async def test_catch_up_enqueues_today_once_when_started_after_scheduled_time():
    # KST 12/10 08:20에 떴다(예정 시각 무렵의 재시작). UTC로는 아직 12/9다 — 날짜는 스케줄
    # 타임존의 오늘(12/10)이어야 정시에 걸렸을 잡과 id가 같다.
    queue = FakeQueue()
    now = datetime(2026, 12, 9, 23, 20, tzinfo=UTC)

    returned = await catch_up_missed_run(queue, _settings("Asia/Seoul"), now=now)

    assert returned == "2026-12-10"
    assert queue.calls == [
        (PIPELINE_JOB_NAME, ("2026-12-10",), {"_job_id": pipeline_job_id("2026-12-10")})
    ]


async def test_catch_up_when_utc_is_a_day_ahead_of_schedule_timezone():
    # 반대 방향: 스케줄 타임존이 UTC보다 늦은 경우. UTC 12/10 03:00 = 뉴욕 12/9 22:00.
    queue = FakeQueue()
    now = datetime(2026, 12, 10, 3, 0, tzinfo=UTC)

    returned = await catch_up_missed_run(queue, _settings("America/New_York"), now=now)

    assert returned == "2026-12-09"
    assert [kwargs["_job_id"] for _, _, kwargs in queue.calls] == ["pipeline:2026-12-09"]


async def test_catch_up_does_not_reach_back_to_yesterday():
    # KST 12/11 00:30에 떴다. 어제(12/10) 분을 놓쳤더라도 걸지 않는다 — "오늘"은 12/11이고
    # 그 예정 시각은 아직 오지 않았다.
    queue = FakeQueue()
    now = datetime(2026, 12, 10, 15, 30, tzinfo=UTC)

    assert await catch_up_missed_run(queue, _settings("Asia/Seoul"), now=now) is None
    assert queue.calls == []


async def test_catch_up_can_be_turned_off():
    queue = FakeQueue()
    now = datetime(2026, 12, 9, 23, 20, tzinfo=UTC)
    settings = _settings("Asia/Seoul", schedule_catch_up=False)

    assert await catch_up_missed_run(queue, settings, now=now) is None
    assert queue.calls == []


async def test_catch_up_uses_the_same_job_id_as_the_scheduled_run():
    # 정시 실행(08:00)과 따라잡기(08:20)가 같은 날 둘 다 걸어도 id가 같다 → Arq가 두 번째를
    # 받지 않는다(실 Redis 없이 볼 수 있는 것은 id가 같다는 데까지다).
    queue = FakeQueue()
    settings = _settings("Asia/Seoul")
    await enqueue_daily_pipeline(queue, settings, now=datetime(2026, 12, 9, 23, 0, tzinfo=UTC))
    await catch_up_missed_run(queue, settings, now=datetime(2026, 12, 9, 23, 20, tzinfo=UTC))
    assert [kwargs["_job_id"] for _, _, kwargs in queue.calls] == ["pipeline:2026-12-10"] * 2


def test_scheduled_run_result_outlives_the_day():
    """따라잡기가 끝난 파이프라인을 다시 돌리지 않으려면 결과가 그날 끝까지 남아야 한다.

    Arq는 결과가 남아 있는 job id를 다시 받지 않는다. 결과는 예정 시각 뒤에 쓰이므로
    24시간 남으면 그날 자정까지는 반드시 있다. 워커 기본값(1시간)으로 돌아가면 오후의
    재시작마다 파이프라인이 한 번 더 돈다.
    """
    assert _registered_run_pipeline().keep_result_s == 24 * 3600


# --- enqueue 재시도 ---


async def test_enqueue_is_retried_with_deterministic_backoff():
    queue = FlakyQueue(failures=2)
    sleep = SleepRecorder()

    returned = await enqueue_with_retry(queue, _settings("Asia/Seoul"), now=NOW, sleep=sleep)

    assert returned == "2026-12-10"
    assert len(queue.calls) == 3
    # 무작위화 없는 지수 백오프 — jitter는 LLM 호출 전용이다 (DESIGN §5)
    assert sleep.delays == [5.0, 10.0]


async def test_enqueue_retries_keep_the_first_attempts_date(monkeypatch):
    # now를 주지 않은 운영 경로: 날짜는 첫 시도 전에 한 번 정해지고 재시도마다 다시 읽지 않는다.
    # 시도마다 시계를 읽으면 자정 직전에 시작한 재시도가 다음 날 것을 건다.
    seen: list[datetime | None] = []
    real = enqueue_daily_pipeline

    async def spy(queue, settings, *, now=None):
        seen.append(now)
        return await real(queue, settings, now=now)

    monkeypatch.setattr("app.scheduler.enqueue_daily_pipeline", spy)
    queue = FlakyQueue(failures=2)

    await enqueue_with_retry(queue, _settings("Asia/Seoul"), sleep=SleepRecorder())

    assert len(seen) == 3
    assert seen[0] is not None
    assert seen[0] == seen[1] == seen[2]
    assert len({args for _, args, _ in queue.calls}) == 1


async def test_enqueue_gives_up_after_max_tries_and_logs_json_events(caplog):
    queue = FlakyQueue(failures=99)
    sleep = SleepRecorder()

    with caplog.at_level("ERROR", logger="lede.scheduler"), pytest.raises(EnqueueGaveUp):
        await enqueue_with_retry(queue, _settings("Asia/Seoul"), now=NOW, sleep=sleep)

    assert len(queue.calls) == ENQUEUE_MAX_TRIES
    assert sleep.delays == [5.0, 10.0, 20.0, 40.0]  # 마지막 실패 뒤에는 기다리지 않는다
    # 실패마다 이 프로젝트의 로거로, event 필드와 traceback을 달고 남는다
    events = [getattr(r, "event", None) for r in caplog.records]
    assert events == ["pipeline_enqueue_failed"] * (ENQUEUE_MAX_TRIES - 1) + [
        "pipeline_enqueue_gave_up"
    ]
    assert all(r.exc_info for r in caplog.records)


async def test_enqueue_does_not_retry_programming_errors():
    # 다시 해도 같은 실패(코드 결함)는 재시도하지 않고 그대로 올린다
    queue = FlakyQueue(failures=99, error=TypeError("not serializable"))
    sleep = SleepRecorder()

    with pytest.raises(TypeError):
        await enqueue_with_retry(queue, _settings("Asia/Seoul"), now=NOW, sleep=sleep)

    assert len(queue.calls) == 1
    assert sleep.delays == []


async def test_scheduled_run_signals_give_up_instead_of_raising():
    # APScheduler로 예외를 올리지 않는다(올리면 APScheduler의 로거가 일반 텍스트로 찍는다).
    # 대신 포기했다고 알린다 → main이 프로세스를 끝내고, 다시 뜬 뒤 따라잡기가 건다.
    gave_up: list[bool] = []
    queue = FlakyQueue(failures=99)

    await run_scheduled_enqueue(
        queue, _settings("Asia/Seoul"), lambda: gave_up.append(True), sleep=SleepRecorder()
    )

    assert gave_up == [True]


async def test_scheduled_run_survives_unexpected_error(caplog):
    # 재시도 대상이 아닌 예외: 로그만 남기고 프로세스는 유지한다(컨테이너 재시작 반복 방지)
    gave_up: list[bool] = []
    queue = FlakyQueue(failures=99, error=TypeError("not serializable"))

    with caplog.at_level("ERROR", logger="lede.scheduler"):
        await run_scheduled_enqueue(
            queue, _settings("Asia/Seoul"), lambda: gave_up.append(True), sleep=SleepRecorder()
        )

    assert gave_up == []
    assert [getattr(r, "event", None) for r in caplog.records] == ["pipeline_enqueue_error"]


async def test_scheduled_run_success_does_not_signal():
    gave_up: list[bool] = []
    queue = FakeQueue()

    await run_scheduled_enqueue(queue, _settings("Asia/Seoul"), lambda: gave_up.append(True))

    assert gave_up == []
    assert len(queue.calls) == 1


# --- 큐 등록 로그: event와 구조화 필드 ---------------------------------------


def _scheduler_events(caplog, event: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records if getattr(r, "event", None) == event]


async def test_enqueue_logs_event_with_job_id_and_date_as_fields(caplog):
    # job id가 메시지 문장 안에 있으면 파싱해야 꺼낼 수 있다. 필드로 두면 워커 쪽 줄의
    # job_id(실행 문맥)와 같은 키로 이어진다.
    with caplog.at_level("INFO", logger="lede.scheduler"):
        await enqueue_daily_pipeline(FakeQueue(), _settings("Asia/Seoul"), now=NOW)

    [record] = _scheduler_events(caplog, "pipeline_enqueued")
    assert record.getMessage() == "pipeline_enqueued"  # 메시지는 이벤트 이름뿐
    assert record.job_id == pipeline_job_id("2026-12-10")
    assert record.digest_date == "2026-12-10"
    assert record.enqueued is True


async def test_duplicate_enqueue_is_logged_as_not_enqueued(caplog):
    class _NoneQueue(FakeQueue):  # Arq가 같은 id를 만났을 때처럼 None을 돌려준다
        async def enqueue_job(self, function, *args, **kwargs):
            await super().enqueue_job(function, *args, **kwargs)
            return None

    with caplog.at_level("INFO", logger="lede.scheduler"):
        await enqueue_daily_pipeline(_NoneQueue(), _settings("Asia/Seoul"), now=NOW)

    [record] = _scheduler_events(caplog, "pipeline_enqueued")
    assert record.enqueued is False
    assert record.job_id == pipeline_job_id("2026-12-10")
