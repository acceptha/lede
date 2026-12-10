"""APScheduler — worker 컨테이너 내 별도 프로세스 (DESIGN §2 '알람시계').

정해진 시각에 run_pipeline 잡을 Redis(Arq) 큐에 등록만 한다. 실제 실행은 워커가 한다.
무거운 일을 직접 하지 않으므로 가볍고, 운영 시 Arq cron으로 흡수 가능.
"""

import asyncio
import logging

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from arq import create_pool
from arq.connections import RedisSettings

from app.clock import today_in
from app.config import get_settings
from app.logging_config import setup_logging

logger = logging.getLogger("lede.scheduler")

# 예정 시각을 놓쳤을 때(이벤트 루프 지연 등) 이 시간(초) 안이면 늦게라도 실행한다.
# APScheduler 기본값은 1초라, 조금만 늦어도 그날 실행이 조용히 건너뛰어진다.
MISFIRE_GRACE_SECONDS = 3600


async def main() -> None:
    setup_logging()
    settings = get_settings()
    redis = await create_pool(RedisSettings.from_dsn(str(settings.redis_url)))

    async def trigger() -> None:
        # 다이제스트 날짜는 enqueue 시점에 스케줄 타임존 기준으로 확정해 잡 인자로 넘긴다.
        # 워커가 실행 시점에 날짜를 구하면 컨테이너 시계(UTC)와 재시도 시각에 흔들린다.
        digest_date = today_in(settings.schedule_timezone).isoformat()
        job = await redis.enqueue_job("run_pipeline", digest_date)
        logger.info(
            "run_pipeline enqueued (job_id=%s, digest_date=%s)",
            job.job_id if job else None,
            digest_date,
        )

    scheduler = AsyncIOScheduler(timezone=settings.schedule_timezone)
    scheduler.add_job(
        trigger,
        CronTrigger(
            hour=settings.schedule_hour,
            minute=settings.schedule_minute,
            timezone=settings.schedule_timezone,
        ),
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
