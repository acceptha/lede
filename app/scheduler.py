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


def pipeline_job_id(digest_date: str) -> str:
    """스케줄러가 거는 run_pipeline 잡의 Arq job id — 날짜에서 정해진다.

    id 없이 걸면 Arq가 매번 새 id(uuid)를 만들어, 스케줄러가 같은 날짜를 두 번 enqueue하면
    같은 날짜의 파이프라인이 큐에 두 개 쌓인다. 스케줄러는 worker 컨테이너 안에서 도는
    프로세스라(DESIGN §2), worker 컨테이너를 둘 띄우면 스케줄러도 둘이 된다.

    Arq 0.28 동작(arq/connections.py ArqRedis.enqueue_job): 같은 id의 잡 키
    (arq:job:<id> — 대기·실행·재시도 중, 기본 만료 24시간) 또는 결과 키(arq:result:<id>)가
    있으면 넣지 않고 None을 돌려준다. run_pipeline은 결과를 워커 기본값(keep_result
    3600초, arq/worker.py)만큼 남기므로, 이 id는 잡이 끝난 뒤에도 1시간 동안 잠긴다.
    다이제스트 잡과 달리 그대로 둔다 — 여기서는 그 1시간이 필요하다: 스케줄러가 그날
    분을 거는 시간은 예정 시각부터 misfire grace(3600초)까지뿐이고, 결과는 잡이 "끝난" 뒤
    1시간 남으므로 먼저 걸린 잡이 금방 끝나도 그 구간을 전부 덮는다.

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
    if job is None:
        # 같은 날짜의 스케줄 실행이 이미 큐에 있거나 방금 끝났다 (pipeline_job_id 주석)
        logger.info(
            "run_pipeline already queued, skipped (job_id=%s, digest_date=%s)", job_id, digest_date
        )
    else:
        logger.info("run_pipeline enqueued (job_id=%s, digest_date=%s)", job_id, digest_date)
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
