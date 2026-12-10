"""Arq 워커 진입점 — 잡은 얇게, 본체는 각 도메인의 pipeline 모듈에.

잡 함수가 하는 일은 세 가지뿐이다:
1. ctx에서 의존성(설정·세션 팩토리·provider·sender)을 꺼낸다.
2. 세션을 열어 본체 함수를 부른다.
3. 본체의 결과를 Arq의 재시도(Retry)와 dict(잡 결과)로 옮긴다.

설정도 ctx에서 꺼낸다(ctx["settings"], startup이 넣는다). 잡이 모듈 전역을 읽으면
테스트가 전역을 바꿔치기해야 하고, 잡이 무엇에 의존하는지가 시그니처에서 보이지 않는다.

본체는 결과를 dataclass로 돌려주고, dict로 바꾸는 것은 여기(Arq 경계)에서만 한다 —
Arq가 결과를 직렬화해 Redis에 저장하고 로그에도 그대로 실리기 때문이다.

본체를 분리해 둔 이유는 테스트다. 본체는 세션과 provider를 인자로 받으므로 Arq 없이
실 DB + 가짜 provider로 검증할 수 있다(tests/integration/test_pipeline_jobs.py).

재시도 정책 (DESIGN §5):
- 수집: 소스별 결정론적 백오프. 본체 안에서 처리하고 잡을 재시도하지 않는다.
- 요약: 429면 잡 단위 full jitter 재시도. 마지막 시도면 포기하고 다음 단계로 넘어간다.
- 발송: 실패하면 잡 단위 결정론적 백오프 재시도.
- 관심사 임베딩(embedding 전략의 선정 단계): 발송과 같은 결정론적 백오프. 하루 한 번
  유저 한 명분이라 herd가 없다. 재시도하지 않으면 그날 다이제스트가 조용히 사라진다.
"""

import logging
from datetime import UTC, date, datetime

import httpx
from arq import Retry
from arq.connections import RedisSettings

from app.clock import today_in
from app.collect.pipeline import collect_all_sources
from app.collect.rss import DEFAULT_TIMEOUT, fetch_feed
from app.config import Settings, get_settings
from app.db.session import SessionFactory
from app.digest.pipeline import build_and_send
from app.email.factory import get_email_sender
from app.email.sender import EmailError
from app.embedding.factory import get_embedding_provider
from app.embedding.pipeline import embed_pending_summaries
from app.embedding.provider import EmbeddingError
from app.llm.factory import get_provider
from app.logging_config import setup_logging
from app.retry import deterministic_backoff, full_jitter
from app.scoring.strategy import uses_embedding
from app.summarize.pipeline import summarize_pending_contents

logger = logging.getLogger("lede.worker")

# 잡 최대 시도 횟수 (Arq max_tries). 요약 429·발송 실패·관심사 임베딩 실패의 재시도 한도.
MAX_TRIES = 4


def _job_try(ctx: dict) -> int:
    return int(ctx.get("job_try", 1))


def _settings(ctx: dict) -> Settings:
    """startup이 ctx에 넣어 둔 설정. ctx는 타입 없는 dict라 여기서 한 번 좁힌다."""
    settings: Settings = ctx["settings"]
    return settings


async def ping(ctx: dict) -> str:
    """워커-Redis 왕복 확인용 최소 잡."""
    return "pong"


async def collect_feeds(ctx: dict) -> dict:
    """등록된 모든 RSS 소스를 수집한다. 소스 실패는 격리되고 잡은 실패하지 않는다."""
    client: httpx.AsyncClient = ctx["http_client"]

    async def fetch(url: str) -> bytes:
        return await fetch_feed(url, client)

    async with ctx["session_factory"]() as session:
        summary = await collect_all_sources(
            session, fetch=fetch, max_tries=_settings(ctx).collect_max_tries
        )
    return summary.as_dict()


async def summarize_pending(ctx: dict) -> dict:
    """아직 요약 없는 콘텐츠를 요약한다.

    429를 만나면 full jitter로 잡을 재시도한다. 마지막 시도에서는 재시도하지 않고
    결과를 돌려준다 — 남은 글은 다음 실행이 처리하고, run_pipeline은 이미 요약된
    글로 다이제스트까지 진행한다(429가 그날 발송을 막지 않음).
    """
    settings = _settings(ctx)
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
        result = await embed_pending_summaries(session, ctx["embedding_provider"])
    return result.as_dict()


async def build_and_send_digest(ctx: dict, digest_date: str | None = None) -> dict:
    """다이제스트를 만들어 seed 유저에게 발송한다.

    digest_date(ISO 날짜)는 스케줄러가 넣어 준다. 없으면(수동 실행) 스케줄 타임존의
    오늘.

    발송 실패(EmailError)와 관심사 임베딩 실패(EmbeddingError)는 결정론적 백오프로
    재시도한다. 둘 다 "다시 하면 될 일"이다 — 삼키면 그날 다이제스트가 기록 없이 사라진다
    (CLAUDE.md 절대 규칙 5: 일시 장애는 버리지 않고 미룬다). 마지막 시도에서도 실패하면
    예외를 그대로 올려 잡을 실패로 남긴다 — Arq 결과와 로그에 흔적이 남는다.
    """
    settings = _settings(ctx)
    target = (
        date.fromisoformat(digest_date) if digest_date else today_in(settings.schedule_timezone)
    )
    async with ctx["session_factory"]() as session:
        try:
            result = await build_and_send(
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
        except (EmailError, EmbeddingError):
            if _job_try(ctx) < MAX_TRIES:
                raise Retry(defer=deterministic_backoff(_job_try(ctx))) from None
            raise
    return result.as_dict()


async def run_pipeline(ctx: dict, digest_date: str | None = None) -> dict:
    """스케줄러가 매일 거는 오케스트레이터: 수집 → 요약 → 임베딩 → 다이제스트.

    모든 단계가 멱등이라 잡이 재시도되어 처음부터 다시 돌아도 중복이 생기지 않는다.
    digest_date는 잡 인자라 재시도해도 같은 값이다 — 재시도가 자정을 넘겨도
    다이제스트 날짜가 바뀌지 않는다.
    """
    strategy = _settings(ctx).scoring_strategy
    collected = await collect_feeds(ctx)
    summarized = await summarize_pending(ctx)
    # 임베딩은 그것을 쓰는 전략일 때만 만든다. jaccard인데도 돌리면 쓰지 않을 벡터를
    # 매일 계산하고, 기본값인 가짜 provider의 벡터가 DB에 남아 나중에 실제 모델로
    # 바꿔도 다시 임베딩되지 않는다(NULL만 대상이라).
    # "쓰는 전략인가"는 전략 모듈이 답한다(uses_embedding) — 여기서 이름을 직접 비교하지 않는다.
    if uses_embedding(strategy):
        embedded = await embed_pending(ctx)
    else:
        embedded = {"skipped": f"scoring_strategy={strategy}"}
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
    settings = get_settings()
    ctx["settings"] = settings  # 잡은 설정을 여기서만 꺼낸다 (_settings)
    ctx["session_factory"] = SessionFactory
    ctx["llm_provider"] = get_provider(settings)
    ctx["embedding_provider"] = get_embedding_provider(settings)
    ctx["email_sender"] = get_email_sender(settings)
    # User-Agent는 여기서 싣지 않는다 — fetch_feed가 요청마다 싣는다(app/collect/rss.py).
    # 두 곳에 두면 한쪽만 바꿨을 때 어느 값이 나가는지 헷갈린다.
    ctx["http_client"] = httpx.AsyncClient(timeout=DEFAULT_TIMEOUT, follow_redirects=True)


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
    # Arq는 클래스 속성을 워커 기동 전에 읽는다(ctx가 생기기 전) — 여기만 설정을 직접 읽는다.
    redis_settings = RedisSettings.from_dsn(str(get_settings().redis_url))
