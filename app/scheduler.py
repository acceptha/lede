"""APScheduler — worker 컨테이너 내 별도 프로세스 (DESIGN §2 '알람시계').

정해진 시각에 run_pipeline 잡을 Redis(Arq) 큐에 등록만 한다. 실제 실행은 워커가 한다.
스케줄러가 거는 잡은 이것 하나다 — 다이제스트 잡은 run_pipeline이 끝나면서 건다(app/worker.py).
무거운 일을 직접 하지 않으므로 가볍고, 운영 시 Arq cron으로 흡수 가능.
"""

import asyncio
import logging
from datetime import datetime
from typing import Any, Protocol

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from arq import create_pool
from arq.connections import RedisSettings

from app.clock import today_in
from app.config import Settings, get_settings
from app.logging_config import setup_logging

logger = logging.getLogger("lede.scheduler")

# 예정 시각을 놓쳤을 때(이벤트 루프 지연 등) 이 시간(초) 안이면 늦게라도 실행한다.
# APScheduler 기본값은 1초라, 조금만 늦어도 그날 실행이 조용히 건너뛰어진다.
MISFIRE_GRACE_SECONDS = 3600

# 큐에 넣는 잡 이름. Arq는 잡을 함수 이름 문자열로 찾으므로 app/worker.py의 함수 이름과
# 같아야 한다. 워커를 import해 이름을 얻지 않는 이유: 워커 모듈은 DB 엔진·provider까지
# 끌고 오는데, 스케줄러는 Redis에 등록만 하는 가벼운 프로세스다. 대신 두 이름이
# 어긋나면 tests/test_scheduler.py가 실패한다.
PIPELINE_JOB_NAME = "run_pipeline"


class JobQueue(Protocol):
    """스케줄러가 큐에서 쓰는 것은 enqueue_job 하나뿐이다.

    실제로는 Arq의 ArqRedis가 들어오고, 테스트에서는 호출을 기록하는 가짜가 들어온다.
    """

    async def enqueue_job(self, function: str, *args: Any, **kwargs: Any) -> Any: ...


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
    job = await queue.enqueue_job(PIPELINE_JOB_NAME, digest_date)
    logger.info(
        "run_pipeline enqueued (job_id=%s, digest_date=%s)",
        job.job_id if job else None,
        digest_date,
    )
    return digest_date


async def main() -> None:
    setup_logging()
    settings = get_settings()
    redis = await create_pool(RedisSettings.from_dsn(str(settings.redis_url)))

    scheduler = AsyncIOScheduler(timezone=settings.schedule_timezone)
    scheduler.add_job(
        enqueue_daily_pipeline,
        CronTrigger(
            hour=settings.schedule_hour,
            minute=settings.schedule_minute,
            timezone=settings.schedule_timezone,
        ),
        args=[redis, settings],
        id="daily_pipeline",
        misfire_grace_time=MISFIRE_GRACE_SECONDS,
        coalesce=True,
    )
    scheduler.start()
    logger.info(
        "scheduler started: daily run_pipeline at %02d:%02d %s",
        settings.schedule_hour,
        settings.schedule_minute,
        settings.schedule_timezone,
    )
    await asyncio.Event().wait()  # 프로세스 유지


if __name__ == "__main__":
    asyncio.run(main())
