"""Arq 워커 진입점 — 잡은 얇게, 본체는 각 도메인의 pipeline 모듈에.

잡 함수가 하는 일은 세 가지뿐이다:
1. ctx에서 의존성(세션 팩토리·provider·sender)을 꺼낸다.
2. 세션을 열어 본체 함수를 부른다.
3. 본체의 결과를 Arq의 재시도(Retry)로 옮긴다.

본체를 분리해 둔 이유는 테스트다. 본체는 세션과 provider를 인자로 받으므로 Arq 없이
실 DB + 가짜 provider로 검증할 수 있다(tests/integration/test_pipeline_jobs.py).

재시도 정책 (DESIGN §5):
- 수집: 소스별 결정론적 백오프. 본체 안에서 처리하고 잡을 재시도하지 않는다.
- 요약: 429면 잡 단위 full jitter 재시도. 마지막 시도면 포기하고 다음 단계로 넘어간다.
- 발송: 실패하면 잡 단위 결정론적 백오프 재시도.
"""

import logging
from datetime import UTC, date, datetime

import httpx
from arq import Retry
from arq.connections import RedisSettings

from app.clock import today_in
from app.collect.pipeline import collect_all_sources
from app.collect.rss import DEFAULT_TIMEOUT, USER_AGENT, fetch_feed
from app.config import get_settings
from app.db.session import SessionFactory
from app.digest.pipeline import build_and_send
from app.email.factory import get_email_sender
from app.email.sender import EmailError
from app.embedding.factory import get_embedding_provider
from app.embedding.pipeline import embed_pending_summaries
from app.llm.factory import get_provider
from app.logging_config import setup_logging
from app.retry import deterministic_backoff, full_jitter
from app.summarize.pipeline import summarize_pending_contents

settings = get_settings()
logger = logging.getLogger("lede.worker")

# 잡 최대 시도 횟수 (Arq max_tries). 요약 429·발송 실패의 재시도 한도.
MAX_TRIES = 4


def _job_try(ctx: dict) -> int:
    return int(ctx.get("job_try", 1))


async def ping(ctx: dict) -> str:
    """워커-Redis 왕복 확인용 최소 잡."""
    return "pong"


async def collect_feeds(ctx: dict) -> dict:
    """등록된 모든 RSS 소스를 수집한다. 소스 실패는 격리되고 잡은 실패하지 않는다."""
    client: httpx.AsyncClient = ctx["http_client"]

    async def fetch(url: str) -> bytes:
        return await fetch_feed(url, client)

    async with ctx["session_factory"]() as session:
        return await collect_all_sources(session, fetch=fetch, max_tries=settings.collect_max_tries)


async def summarize_pending(ctx: dict) -> dict:
    """아직 요약 없는 콘텐츠를 요약한다.

    429를 만나면 full jitter로 잡을 재시도한다. 마지막 시도에서는 재시도하지 않고
    결과를 돌려준다 — 남은 글은 다음 실행이 처리하고, run_pipeline은 이미 요약된
    글로 다이제스트까지 진행한다(429가 그날 발송을 막지 않음).
    """
    async with ctx["session_factory"]() as session:
        result = await summarize_pending_contents(
            session,
            ctx["llm_provider"],
            chars_per_min=settings.chars_per_min,
            max_chars=settings.summarize_max_chars,
            batch_limit=settings.summarize_batch_limit,
            deadletter_max_attempts=settings.deadletter_max_attempts,
        )
    if result.rate_limited and _job_try(ctx) < MAX_TRIES:
        raise Retry(defer=full_jitter(_job_try(ctx)))
    return result.as_dict()


async def embed_pending(ctx: dict) -> dict:
    """임베딩 없는 요약을 임베딩한다 (V3). 수동 실행용 — 전략과 무관하게 항상 돈다."""
    async with ctx["session_factory"]() as session:
        return await embed_pending_summaries(session, ctx["embedding_provider"])


async def build_and_send_digest(ctx: dict, digest_date: str | None = None) -> dict:
    """다이제스트를 만들어 seed 유저에게 발송한다.

    digest_date(ISO 날짜)는 스케줄러가 넣어 준다. 없으면(수동 실행) 스케줄 타임존의
    오늘. 발송 실패는 결정론적 백오프로 재시도한다.
    """
    target = (
        date.fromisoformat(digest_date) if digest_date else today_in(settings.schedule_timezone)
    )
    async with ctx["session_factory"]() as session:
        try:
            return await build_and_send(
                session,
                sender=ctx["email_sender"],
                user_email=settings.seed_user_email,
                digest_date=target,
                now=datetime.now(UTC),
                strategy=settings.scoring_strategy,
                embedding_provider=ctx["embedding_provider"],
                top_n=settings.digest_top_n,
                candidate_days=settings.digest_candidate_days,
            )
        except EmailError:
            if _job_try(ctx) < MAX_TRIES:
                raise Retry(defer=deterministic_backoff(_job_try(ctx))) from None
            raise


async def run_pipeline(ctx: dict, digest_date: str | None = None) -> dict:
    """스케줄러가 매일 거는 오케스트레이터: 수집 → 요약 → 임베딩 → 다이제스트.

    모든 단계가 멱등이라 잡이 재시도되어 처음부터 다시 돌아도 중복이 생기지 않는다.
    digest_date는 잡 인자라 재시도해도 같은 값이다 — 재시도가 자정을 넘겨도
    다이제스트 날짜가 바뀌지 않는다.
    """
    collected = await collect_feeds(ctx)
    summarized = await summarize_pending(ctx)
    # 임베딩은 그것을 쓰는 전략일 때만 만든다. jaccard인데도 돌리면 쓰지 않을 벡터를
    # 매일 계산하고, 기본값인 가짜 provider의 벡터가 DB에 남아 나중에 실제 모델로
    # 바꿔도 다시 임베딩되지 않는다(NULL만 대상이라).
    if settings.scoring_strategy == "embedding":
        embedded = await embed_pending(ctx)
    else:
        embedded = {"skipped": f"scoring_strategy={settings.scoring_strategy}"}
    digested = await build_and_send_digest(ctx, digest_date)
    result = {
        "collect": collected,
        "summarize": summarized,
        "embed": embedded,
        "digest": digested,
    }
    logger.info("pipeline_done", extra={"event": "pipeline_done", **result})
    return result


async def startup(ctx: dict) -> None:
    setup_logging()
    ctx["settings"] = settings
    ctx["session_factory"] = SessionFactory
    ctx["llm_provider"] = get_provider(settings)
    ctx["embedding_provider"] = get_embedding_provider(settings)
    ctx["email_sender"] = get_email_sender(settings)
    ctx["http_client"] = httpx.AsyncClient(
        timeout=DEFAULT_TIMEOUT,
        follow_redirects=True,
        headers={"User-Agent": USER_AGENT},
    )


async def shutdown(ctx: dict) -> None:
    """startup에서 연 HTTP 커넥션들을 닫는다. provider는 aclose가 있는 것만."""
    for key in ("http_client", "llm_provider", "embedding_provider"):
        aclose = getattr(ctx.get(key), "aclose", None)
        if aclose is not None:
            await aclose()


class WorkerSettings:
    """`arq app.worker.WorkerSettings` 로 기동."""

    functions = [
        ping,
        collect_feeds,
        summarize_pending,
        embed_pending,
        build_and_send_digest,
        run_pipeline,
    ]
    on_startup = startup
    on_shutdown = shutdown
    max_tries = MAX_TRIES
    # 로컬 LLM(CPU)은 건당 수십 초라 기본 300s로는 부족하다. 한 실행의 요약 건수는
    # summarize_batch_limit(기본 50)으로 제한된다 — 그 상한과 함께 잡은 값.
    job_timeout = 1800
    redis_settings = RedisSettings.from_dsn(str(settings.redis_url))
