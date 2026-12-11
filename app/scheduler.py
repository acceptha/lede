"""APScheduler — worker 컨테이너 내 별도 프로세스 (DESIGN §2 '알람시계').

정해진 시각에 run_pipeline 잡을 Redis(Arq) 큐에 등록만 한다. 실제 실행은 워커가 한다.
예정 시각을 지나서 뜨면 오늘 분을 한 번 건다(catch_up_missed_run) — 잡 저장소가 메모리라
다시 뜬 프로세스는 놓친 실행을 모르기 때문이다.
스케줄러가 거는 잡은 이것 하나다 — 다이제스트 잡은 run_pipeline이 끝나면서 건다(app/worker.py).
무거운 일을 직접 하지 않으므로 가볍고, 운영 시 Arq cron으로 흡수 가능.
"""

import asyncio
import logging
import signal
import sys
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from arq import create_pool
from arq.connections import RedisSettings
from redis.exceptions import RedisError

from app.clock import today_in
from app.config import Settings, get_settings
from app.logging_config import setup_logging
from app.retry import deterministic_backoff

logger = logging.getLogger("lede.scheduler")

# 예정 시각을 놓쳤을 때(이벤트 루프 지연 등) 이 시간(초) 안이면 늦게라도 실행한다.
# APScheduler 기본값은 1초라, 조금만 늦어도 그날 실행이 조용히 건너뛰어진다.
MISFIRE_GRACE_SECONDS = 3600

# 큐에 넣는 잡 이름. Arq는 잡을 함수 이름 문자열로 찾으므로 app/worker.py의 함수 이름과
# 같아야 한다. 워커를 import해 이름을 얻지 않는 이유: 워커 모듈은 DB 엔진·provider까지
# 끌고 오는데, 스케줄러는 Redis에 등록만 하는 가벼운 프로세스다. 대신 두 이름이
# 어긋나면 tests/test_scheduler.py가 실패한다.
PIPELINE_JOB_NAME = "run_pipeline"

# 큐 등록(enqueue) 재시도. 예정 시각에 Redis가 잠깐 안 닿으면(재시작 중 등) 한 번의 시도로
# 그날 실행을 잃지 않게 한다. 대기는 결정론적 백오프다 — jitter는 LLM 호출 전용이고
# (DESIGN §5), 여기는 하루 한 번 프로세스 하나가 거는 것이라 흩뿌릴 herd가 없다.
# 5회 = 대기 5 + 10 + 20 + 40 = 75초. Redis 컨테이너가 죽었다 restart 정책으로 다시 떠
# AOF를 읽는 데 걸리는 시간(수 초)을 넉넉히 덮는다. 그보다 긴 장애는 여기서 기다리지 않고
# 프로세스를 끝낸다 — 그 뒤는 기동 시 따라잡기(catch_up_missed_run)가 맡는다(main 주석).
ENQUEUE_MAX_TRIES = 5
ENQUEUE_BACKOFF_BASE_SECONDS = 5.0

# 다시 하면 될 실패: Redis 쪽 오류(연결 실패·타임아웃·LOADING 등)와 소켓 오류.
# 그 밖의 예외(인자 직렬화 실패 같은 코드 결함)는 다시 해도 같으므로 재시도하지 않는다.
RETRYABLE_ENQUEUE_ERRORS = (RedisError, OSError)


class EnqueueGaveUp(Exception):
    """재시도를 다 쓰고도 큐에 넣지 못했다. 마지막 실패는 이미 로그에 남긴 뒤다."""


class JobQueue(Protocol):
    """스케줄러가 큐에서 쓰는 것은 enqueue_job 하나뿐이다.

    실제로는 Arq의 ArqRedis가 들어오고, 테스트에서는 호출을 기록하는 가짜가 들어온다.
    """

    async def enqueue_job(self, function: str, *args: Any, **kwargs: Any) -> Any: ...


def pipeline_job_id(digest_date: str) -> str:
    """스케줄러가 거는 run_pipeline 잡의 Arq job id — 날짜에서 정해진다.

    id 없이 걸면 Arq가 매번 새 id(uuid)를 만들어, 같은 날짜를 두 번 enqueue하면 같은 날짜의
    파이프라인이 큐에 두 개 쌓인다. 두 번 거는 경우는 실제로 있다:
    - 스케줄러는 worker 컨테이너 안에서 도는 프로세스라(DESIGN §2), worker 컨테이너를 둘
      띄우면 스케줄러도 둘이 된다.
    - 스케줄러가 다시 뜨면 기동 시 따라잡기(catch_up_missed_run)가 오늘 분을 한 번 더 건다.

    Arq 0.28 동작(arq/connections.py ArqRedis.enqueue_job): 같은 id의 잡 키
    (arq:job:<id> — 대기·실행·재시도 중, 기본 만료 24시간) 또는 결과 키(arq:result:<id>)가
    있으면 넣지 않고 None을 돌려준다. run_pipeline은 결과를 24시간 남기도록 등록돼 있어
    (app/worker.py WorkerSettings.functions), 이 id는 잡이 끝난 뒤에도 하루 동안 잠긴다.
    워커 기본값(1시간)으로는 부족하다 — 08:05에 끝난 날 오후에 worker 컨테이너가 다시 뜨면
    (배포·재부팅) 따라잡기가 오늘 분을 또 걸고, 결과 키가 이미 사라져 그대로 들어간다.
    다시 돌아도 데이터는 안전하지만(수집·요약·발송 모두 DB에서 멱등) 피드를 또 긁고, 일시
    장애로 미뤄 둔 글의 LLM 호출이 예정보다 일찍 나간다. 24시간이면 충분한 이유: 따라잡기는
    "오늘" 날짜만 걸고, 결과는 예정 시각 뒤에 쓰이므로 그날 자정까지는 반드시 남아 있다.

    그래서 실패로 끝난 스케줄 실행도 같은 날에는 재시작만으로 다시 돌지 않는다. 따라잡기는
    "놓친 실행"을 위한 것이지 "실패한 실행"의 재시도가 아니다 — 원인을 고친 뒤 사람이 건다.

    수동 재실행은 막지 않는다. 사람이 거는 run_pipeline은 이 id를 쓰지 않으므로(id 없이
    걸면 uuid) 언제든 큐에 들어간다 — 원인을 고친 뒤 같은 날짜를 다시 돌리는 정당한
    재실행이다. 그때 스케줄 실행과 겹쳐도 LLM을 두 번 부르지 않게 하는 것은 요약 단계의
    락(app/summarize/repository.py summarize_run_lock)이다.
    """
    return f"pipeline:{digest_date}"


async def enqueue_daily_pipeline(
    queue: JobQueue, settings: Settings, *, now: datetime | None = None
) -> str:
    """오늘치 run_pipeline 잡을 큐에 등록하고, 확정한 다이제스트 날짜(ISO)를 돌려준다.

    다이제스트 날짜는 enqueue 시점에 스케줄 타임존 기준으로 확정해 잡 인자로 넘긴다.
    워커가 실행 시점에 날짜를 구하면 컨테이너 시계(UTC)와 재시도 시각에 흔들린다
    (DESIGN §5 "다이제스트 날짜").

    main() 안의 클로저가 아니라 모듈 함수로 둔 이유는 테스트다. 큐·설정·현재 시각을
    인자로 받으므로 Redis나 APScheduler 없이 위 보장을 검증할 수 있다.
    now는 테스트용 주입(aware datetime)이고, 운영에서는 비워 둬 실제 현재 시각을 쓴다.
    """
    digest_date = today_in(settings.schedule_timezone, now=now).isoformat()
    job_id = pipeline_job_id(digest_date)
    job = await queue.enqueue_job(PIPELINE_JOB_NAME, digest_date, _job_id=job_id)
    # 한 이벤트에 enqueued로 구분한다(워커가 다이제스트 잡을 걸 때의 digest.enqueued와 같은
    # 뜻). job_id는 워커의 실행 문맥에 실리는 값과 같다 — 이 줄에서 그 실행의 줄들로 이어진다.
    # enqueued=False: 같은 날짜의 스케줄 실행이 이미 큐에 있거나 끝난 지 24시간 안이다
    # (pipeline_job_id 주석). 재시작 뒤의 따라잡기에서는 평소에 보는 값이다.
    logger.info(
        "pipeline_enqueued",
        extra={
            "event": "pipeline_enqueued",
            "job_id": job_id,
            "digest_date": digest_date,
            "enqueued": job is not None,
        },
    )
    return digest_date


async def enqueue_with_retry(
    queue: JobQueue,
    settings: Settings,
    *,
    now: datetime | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    max_tries: int = ENQUEUE_MAX_TRIES,
) -> str:
    """enqueue_daily_pipeline을 결정론적 백오프로 재시도한다. 끝내 실패하면 EnqueueGaveUp.

    날짜는 첫 시도 전에 한 번 확정한다(now). 재시도가 자정을 넘겨도 "예정 시각의 날짜"로
    걸려야 한다 — 시도마다 시계를 다시 읽으면 23:59에 시작한 재시도가 다음 날 것을 건다.

    실패는 매번 이 프로젝트의 로거로, event와 시도 횟수를 달아 남긴다. APScheduler에 예외를
    그대로 올리면 APScheduler의 로거가 남기는데(이제 같은 JSON 모양이긴 하다 — setup_logging),
    그 줄에는 event도, 몇 번째 시도였는지도 없다.
    sleep은 테스트용 주입 — 실제로 기다리지 않고 대기 시간만 기록한다.
    """
    now = now if now is not None else datetime.now(UTC)
    for attempt in range(1, max_tries + 1):
        try:
            return await enqueue_daily_pipeline(queue, settings, now=now)
        except RETRYABLE_ENQUEUE_ERRORS as exc:
            if attempt == max_tries:
                logger.exception(
                    "pipeline_enqueue_gave_up",
                    extra={"event": "pipeline_enqueue_gave_up", "attempts": attempt},
                )
                raise EnqueueGaveUp(f"{type(exc).__name__}: {exc}") from exc
            delay = deterministic_backoff(attempt, base=ENQUEUE_BACKOFF_BASE_SECONDS)
            logger.exception(
                "pipeline_enqueue_failed",
                extra={
                    "event": "pipeline_enqueue_failed",
                    "attempt": attempt,
                    "max_tries": max_tries,
                    "retry_in_seconds": delay,
                },
            )
            await sleep(delay)
    raise AssertionError("unreachable")  # max_tries >= 1이면 위 루프가 반환하거나 예외를 낸다


def scheduled_time_passed(settings: Settings, now: datetime) -> bool:
    """스케줄 타임존 기준으로 오늘의 예정 시각이 이미 지났는가. now는 aware datetime."""
    local = now.astimezone(ZoneInfo(settings.schedule_timezone))
    scheduled = local.replace(
        hour=settings.schedule_hour, minute=settings.schedule_minute, second=0, microsecond=0
    )
    return local >= scheduled


async def catch_up_missed_run(
    queue: JobQueue,
    settings: Settings,
    *,
    now: datetime | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> str | None:
    """기동 시 따라잡기: 오늘의 예정 시각이 이미 지났으면 오늘 분을 한 번 건다.

    돌려주는 값은 건 날짜(ISO)이고, 걸 필요가 없었으면(예정 시각 전이거나 꺼 둠) None이다.

    왜 필요한가: 잡 저장소가 메모리라 다시 뜬 스케줄러는 놓친 실행을 모른다. 예정 시각에
    프로세스가 떠 있지 않았으면(그 무렵의 배포·재시작 루프·host 절전) 그날 실행은 흔적 없이
    사라진다. misfire_grace_time은 같은 프로세스 안에서 늦어진 경우만 덮는다 — 08:20에 뜬
    프로세스의 다음 실행 시각은 내일 08:00이다.

    "두 번 걸리면?" — 프로세스는 오늘 분이 이미 돌았는지 모르므로, 예정 시각 뒤에 뜨면
    무조건 건다. 중복은 뒤에서 세 겹으로 막힌다:
    1. job id `pipeline:<날짜>`(pipeline_job_id): 오늘 분이 대기·실행·재시도 중이거나 끝난 지
       24시간 안이면 Arq가 넣지 않는다(None) — 평소의 재시작은 여기서 끝난다.
    2. Redis 데이터가 사라져 1이 뚫려도 파이프라인은 다시 돌 수 있게 만들어져 있다: 수집은
       URL·content_hash UNIQUE, 요약은 "요약 없는 글"만 집는다(재요약 0회).
    3. 발송은 digests (user_id, digest_date) UNIQUE와 status가 막는다 — sent인 날짜는 다시
       보내지 않는다(DESIGN §5).

    날짜는 따라잡는 시점이 아니라 스케줄 타임존의 "오늘"이다 — 정시 실행과 같은 규칙이라
    정시에 걸린 잡과 id가 같아진다. 자정을 넘긴 뒤 뜨면 어제 분은 따라잡지 않는다: 그때의
    "오늘"은 새 날짜이고 그 예정 시각은 아직 오지 않았다. 어제 요약된 글은 후보 기간 안에
    남아 다음 다이제스트의 후보가 된다.
    """
    now = now if now is not None else datetime.now(UTC)
    if not settings.schedule_catch_up or not scheduled_time_passed(settings, now):
        return None
    logger.info(
        "schedule_catch_up",
        extra={
            "event": "schedule_catch_up",
            "scheduled": f"{settings.schedule_hour:02d}:{settings.schedule_minute:02d}",
            "timezone": settings.schedule_timezone,
        },
    )
    return await enqueue_with_retry(queue, settings, now=now, sleep=sleep)


async def run_scheduled_enqueue(
    queue: JobQueue,
    settings: Settings,
    on_give_up: Callable[[], None],
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """APScheduler가 예정 시각에 부르는 함수. 예외를 APScheduler로 올리지 않는다.

    재시도를 다 쓰면 on_give_up을 부른다(main이 프로세스를 끝낸다). 재시도 대상이 아닌
    예외는 로그만 남기고 프로세스를 유지한다 — 코드 결함으로 컨테이너가 재시작을 반복하면
    그때마다 워커의 실행 중인 잡이 취소된다.
    """
    try:
        await enqueue_with_retry(queue, settings, sleep=sleep)
    except EnqueueGaveUp:
        on_give_up()
    except Exception:
        logger.exception("pipeline_enqueue_error", extra={"event": "pipeline_enqueue_error"})


async def main() -> int:
    """스케줄러 프로세스 본체. 돌려주는 값이 프로세스 종료 코드다.

    0: 종료 요청(SIGTERM·SIGINT)으로 끝났다. 1: 스스로 끝냈다 — Redis에 닿지 못했다.
    1로 끝나면 worker 컨테이너의 감시 스크립트가 컨테이너를 내리고 restart 정책이 다시
    올린다(docker-compose.yml). 다시 뜬 스케줄러는 Redis가 돌아올 때까지 같은 방식으로 끝나기를
    반복하다가, 돌아오면 따라잡기로 오늘 분을 건다. 프로세스 안에서 무한정 기다리지 않는
    이유다: 기다리는 동안은 "살아 있지만 아무것도 못 거는" 상태라 밖에서 보이지 않는다.
    """
    setup_logging()
    settings = get_settings()
    try:
        # create_pool은 연결을 5회(1초 간격)까지 다시 시도한 뒤 예외를 올린다(arq/connections.py).
        # compose의 depends_on(redis: service_healthy)이 첫 기동 순서를 맞추지만, Docker 데몬
        # 재시작처럼 restart 정책으로 뜰 때는 순서가 보장되지 않는다.
        redis = await create_pool(RedisSettings.from_dsn(str(settings.redis_url)))
    except RETRYABLE_ENQUEUE_ERRORS:
        logger.exception(
            "scheduler_redis_unavailable", extra={"event": "scheduler_redis_unavailable"}
        )
        return 1

    loop = asyncio.get_running_loop()
    exit_code: asyncio.Future[int] = loop.create_future()

    def finish(code: int) -> None:
        if not exit_code.done():
            exit_code.set_result(code)

    # 종료 신호를 받으면 정리(스케줄러 정지·Redis 연결 닫기)를 하고 0으로 끝난다. 핸들러가
    # 없으면 파이썬 기본 동작대로 그 자리에서 죽고(종료 코드 143), `docker stop` 같은 정상
    # 종료가 로그에는 비정상 종료처럼 남는다.
    for signum in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(signum, finish, 0)
        except NotImplementedError:  # Windows의 이벤트 루프 — 로컬 개발에서만 해당
            pass

    scheduler = AsyncIOScheduler(timezone=settings.schedule_timezone)
    scheduler.add_job(
        run_scheduled_enqueue,
        CronTrigger(
            hour=settings.schedule_hour,
            minute=settings.schedule_minute,
            timezone=settings.schedule_timezone,
        ),
        args=[redis, settings, lambda: finish(1)],
        id="daily_pipeline",
        misfire_grace_time=MISFIRE_GRACE_SECONDS,
        coalesce=True,
    )
    scheduler.start()
    logger.info(
        "scheduler_started",
        extra={
            "event": "scheduler_started",
            "scheduled": f"{settings.schedule_hour:02d}:{settings.schedule_minute:02d}",
            "timezone": settings.schedule_timezone,
            "catch_up": settings.schedule_catch_up,
        },
    )

    # 따라잡기는 scheduler.start() 뒤에 한다. 먼저 하면 07:59:59에 "아직 예정 시각 전"으로
    # 판단하고, 스케줄러는 08:00:01에 시작해 다음 실행을 내일로 잡는 틈이 생긴다. 뒤에 하면
    # 경계에서 정시 실행과 따라잡기가 둘 다 걸 수 있지만, id가 같아 하나만 들어간다.
    # 태스크로 띄워 두고 기다리지 않는다 — Redis가 안 닿아 재시도하는 동안(최대 75초)에도
    # 종료 신호에 바로 반응해야 한다(컨테이너의 stop_grace_period는 30초).
    async def catch_up() -> None:
        try:
            await catch_up_missed_run(redis, settings)
        except EnqueueGaveUp:
            finish(1)
        except Exception:
            logger.exception("schedule_catch_up_error", extra={"event": "schedule_catch_up_error"})

    catch_up_task = asyncio.create_task(catch_up())

    code = await exit_code
    logger.info("scheduler_stopping", extra={"event": "scheduler_stopping", "exit_code": code})
    catch_up_task.cancel()
    scheduler.shutdown(wait=False)
    await redis.aclose(close_connection_pool=True)
    return code


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
