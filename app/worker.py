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

잡 구조 (DESIGN §5 "실패 처리"):
- run_pipeline: 수집 → 요약 → (임베딩). 끝나면 build_and_send_digest를 **별도 잡으로**
  큐에 넣는다. 단계가 예상치 못한 예외나 기한 초과로 끝나도 넣는다(run_pipeline 주석).
- build_and_send_digest: 선정 + 발송. 자기 재시도 횟수(job_try)를 따로 가진다.
발송을 같은 잡 안에서 부르면 발송 실패의 재시도가 수집·요약까지 다시 돌리고(LLM 호출
최대 SUMMARIZE_BATCH_LIMIT건), 요약이 429로 시도 횟수를 쓴 날엔 발송이 재시도할
횟수가 남지 않는다.

재시도 정책 (DESIGN §5):
- 수집: 소스별 결정론적 백오프. 본체 안에서 처리하고 잡을 재시도하지 않는다.
- 요약: 429면 run_pipeline 잡 단위 full jitter 재시도. 마지막 시도면 포기하고 다음
  단계로 넘어간다. 이 재시도는 수집도 다시 돌린다 — 의도적으로 나누지 않았다
  (run_pipeline의 주석 참고).
- 발송: 실패하면 다이제스트 잡 단위 결정론적 백오프 재시도.
- 관심사 임베딩(embedding 전략의 선정 단계): 발송과 같은 결정론적 백오프. 하루 한 번
  유저 한 명분이라 herd가 없다. 재시도하지 않으면 그날 다이제스트가 조용히 사라진다.

관측 (DESIGN §8 "관측"):
- 잡마다 실행 문맥(job·job_id·job_try, 날짜가 정해지면 digest_date)을 열어 그 잡이 남기는
  모든 로그 줄에 실리게 한다(_in_run_context). 본체는 문맥을 모른다.
- 두 진입 잡은 끝을 한 줄로 남긴다: run_pipeline은 pipeline_started / pipeline_done,
  build_and_send_digest는 digest_done(또는 digest_failed).
"""

import asyncio
import functools
import logging
import time
from collections.abc import Awaitable, Callable, Coroutine
from datetime import UTC, date, datetime, timedelta
from typing import Any, cast

import httpx
from arq import Retry, func
from arq.connections import RedisSettings

from app.clock import today_in
from app.collect.pipeline import collect_all_sources
from app.collect.rss import DEFAULT_TIMEOUT, fetch_feed
from app.config import Settings, get_settings
from app.db.session import SessionFactory, dispose_engine
from app.digest.pipeline import DigestLockTimeoutError, build_and_send
from app.email.factory import get_email_sender
from app.email.sender import EmailError
from app.embedding.factory import get_embedding_provider
from app.embedding.pipeline import embed_pending_summaries
from app.embedding.provider import EmbeddingError
from app.llm.factory import get_provider
from app.logging_config import (
    add_run_context,
    current_run_context,
    describe_error,
    run_context,
    setup_logging,
)
from app.retry import deterministic_backoff, rate_limit_delay
from app.scoring.strategy import uses_embedding
from app.summarize.pipeline import summarize_pending_contents

logger = logging.getLogger("lede.worker")

# 잡 최대 시도 횟수 (Arq max_tries). 잡마다 따로 센다 — run_pipeline은 요약 429에,
# build_and_send_digest는 발송 실패·관심사 임베딩 실패에 쓴다.
MAX_TRIES = 4

# Arq 잡 타임아웃(초). 로컬 LLM(CPU)은 건당 수십 초라 기본 300s로는 부족하다. 한 실행의
# 요약 건수는 summarize_batch_limit(기본 50)으로 제한된다 — 그 상한과 함께 잡은 값.
JOB_TIMEOUT_SECONDS = 1800
# run_pipeline이 수집·요약·임베딩에 쓰는 자체 기한. Arq 타임아웃보다 먼저 끝나게 둔다 —
# 이유는 run_pipeline 주석("기한"). 차이 60초는 취소된 단계가 정리(세션 롤백)를 마치고
# 다이제스트 잡을 큐에 넣을 시간이다.
PIPELINE_DEADLINE_SECONDS = JOB_TIMEOUT_SECONDS - 60


# 소요 시간을 재는 시계. 모듈 이름으로 한 번 감싸 둔 이유는 테스트다 — time.monotonic 자체를
# 바꿔치기하면 asyncio 이벤트 루프의 시계까지 바뀐다.
_monotonic = time.monotonic


def _elapsed_ms(started: float) -> int:
    return round((_monotonic() - started) * 1000)


def _job_try(ctx: dict) -> int:
    return int(ctx.get("job_try", 1))


def _in_run_context[F: Callable[..., Coroutine[Any, Any, Any]]](job: F) -> F:
    """잡이 도는 동안 실행 문맥을 열어 둔다 — 그 안에서 남는 모든 로그 줄에 실린다.

    job_id·job_try는 Arq가 ctx에 넣어 준 값이다(arq/worker.py run_job의 job_ctx).

    다른 잡의 문맥과 섞이지 않는 이유는 둘이다:
    1. Arq는 잡마다 태스크를 따로 만든다(arq/worker.py run_job:
       `self.loop.create_task(function.coroutine(ctx, ...))`). 태스크는 만들어질 때 문맥을
       복사해 가지므로, 잡 안에서 set한 값은 그 태스크의 복사본에만 있다 — 동시에 도는 다른
       잡(max_jobs 기본 10)도, 워커의 폴링 루프도 보지 못한다.
    2. 그래도 나갈 때 되돌린다(run_context의 finally — 예외·취소·타임아웃 포함). 태스크를
       거치지 않고 직접 부르는 경우(테스트, 스크립트)에 다음 호출로 새지 않게 한다.

    이미 문맥이 열려 있으면(run_pipeline이 단계 잡을 직접 부를 때) 새로 열지 않는다 — 단계의
    로그는 그것을 부른 파이프라인 실행의 줄로 남아야 한다.
    """

    @functools.wraps(job)
    async def wrapper(ctx: dict, *args: Any, **kwargs: Any) -> Any:
        if current_run_context():
            return await job(ctx, *args, **kwargs)
        with run_context(job=job.__name__, job_id=ctx.get("job_id"), job_try=_job_try(ctx)):
            return await job(ctx, *args, **kwargs)

    # 돌려주는 타입은 받은 함수 그대로다 — Arq의 func()가 __qualname__이 있는 함수를 요구하고,
    # 호출하는 쪽의 인자 검사도 원래 시그니처로 남는다(wraps가 런타임 쪽을 맞춘다).
    return cast(F, wrapper)


def _settings(ctx: dict) -> Settings:
    """startup이 ctx에 넣어 둔 설정. ctx는 타입 없는 dict라 여기서 한 번 좁힌다."""
    settings: Settings = ctx["settings"]
    return settings


async def ping(ctx: dict) -> str:
    """워커-Redis 왕복 확인용 최소 잡."""
    return "pong"


@_in_run_context
async def collect_feeds(ctx: dict) -> dict:
    """등록된 모든 RSS 소스를 수집한다. 소스 실패는 격리되고 잡은 실패하지 않는다."""
    client: httpx.AsyncClient = ctx["http_client"]
    settings = _settings(ctx)

    async def fetch(url: str) -> bytes:
        # 피드 한 건의 크기·전체 시간 상한 (근거는 app/collect/rss.py)
        return await fetch_feed(
            url,
            client,
            max_bytes=settings.collect_max_feed_bytes,
            total_timeout=settings.collect_fetch_timeout_seconds,
        )

    async with ctx["session_factory"]() as session:
        summary = await collect_all_sources(
            session, fetch=fetch, max_tries=settings.collect_max_tries
        )
    return summary.as_dict()


@_in_run_context
async def summarize_pending(ctx: dict) -> dict:
    """아직 요약 없는 콘텐츠를 요약한다.

    429를 만나면 full jitter로 잡을 재시도한다. 마지막 시도에서는 재시도하지 않고
    결과를 돌려준다 — 남은 글은 다음 실행이 처리하고, run_pipeline은 이미 요약된
    글로 다이제스트까지 진행한다(429가 그날 발송을 막지 않음).

    대기 시간은 rate_limit_delay가 정한다: 서버가 429에 실어 준 retry-after(있으면)를
    하한으로 깔고 그 위에 full jitter를 더한다(app/retry.py).

    설정·인증 문제(config_error)는 재시도하지 않는다 — 몇 분 뒤에 다시 돌아도 같은 답이
    온다. 본체가 오류 로그를 남기고 결과에 표시해 돌려주며, 그날 다이제스트는 이미 요약된
    글로 나간다.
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
            deadletter_retry_interval=timedelta(hours=settings.deadletter_retry_interval_hours),
            # 잡이 시작할 때(재시도면 그 재시도가 시작할 때) 한 번 정한다
            now=datetime.now(UTC),
        )
    if result.rate_limited and _job_try(ctx) < MAX_TRIES:
        defer = rate_limit_delay(_job_try(ctx), result.retry_after)
        # 재시도 사실과 대기 시간을 남긴다 — Arq의 재시도 로그에는 "왜"와 서버가 준
        # retry-after가 없다. 실제 대기 분포를 봐야 jitter 기준값을 조정할 수 있다.
        logger.warning(
            "summarize_retry_scheduled",
            extra={
                "event": "summarize_retry_scheduled",
                "job_try": _job_try(ctx),
                "max_tries": MAX_TRIES,
                "defer_seconds": round(defer, 3),
                "retry_after": result.retry_after,
                "summarized": result.summarized,
                "deferred": result.deferred,
            },
        )
        raise Retry(defer=defer)
    return result.as_dict()


@_in_run_context
async def embed_pending(ctx: dict) -> dict:
    """임베딩 없는 요약을 임베딩한다 (V3). 수동 실행용 — 전략과 무관하게 항상 돈다.

    한 번에 EMBED_BATCH_LIMIT건까지만 한다. 밀린 요약이 많으면(전략 전환 직후) 이 잡을
    여러 번 걸어 빨리 채울 수 있다 — 매번 남은 것을 최신부터 이어서 집는다.
    """
    settings = _settings(ctx)
    async with ctx["session_factory"]() as session:
        result = await embed_pending_summaries(
            session, ctx["embedding_provider"], batch_limit=settings.embed_batch_limit
        )
    return result.as_dict()


# digest_done의 수준. sent·already_sent·skipped_no_items는 설계가 정한 정상 종료다(매칭 0건인
# 날은 보내지 않는다 — DESIGN §5). no_seed_user만 ERROR다: 잡은 "성공"으로 끝나지만 누가
# seed를 넣기 전에는 메일이 영영 나가지 않는다 — 요약의 설정 오류와 같은 종류다.
_DIGEST_DONE_LEVELS = {"no_seed_user": logging.ERROR}


@_in_run_context
async def build_and_send_digest(ctx: dict, digest_date: str | None = None) -> dict:
    """다이제스트를 만들어 seed 유저에게 발송한다.

    run_pipeline이 끝나면서 큐에 넣는 별도 잡이다 — 재시도 횟수를 따로 가지므로 발송
    실패가 수집·요약을 다시 돌리지 않는다.

    digest_date(ISO 날짜)는 스케줄러가 확정한 값을 run_pipeline이 그대로 넘겨 준다.
    없으면(이 잡을 직접 건 수동 실행) 스케줄 타임존의 오늘.

    발송 실패(EmailError)와 관심사 임베딩 실패(EmbeddingError)는 결정론적 백오프로
    재시도한다. 둘 다 "다시 하면 될 일"이다 — 삼키면 그날 다이제스트가 기록 없이 사라진다
    (CLAUDE.md 절대 규칙 5: 일시 장애는 버리지 않고 미룬다). 마지막 시도에서도 실패하면
    예외를 그대로 올려 잡을 실패로 남긴다 — Arq 결과와 로그에 흔적이 남는다.

    끝나면 digest_done 한 줄을 남긴다. 이 잡은 결과를 Redis에 남기지 않고(keep_result=0),
    skipped_no_items·no_seed_user는 digests 행도 남기지 않는다 — 이 줄이 없으면 "오늘 왜
    메일이 안 왔는가"에 답할 기록이 어디에도 없다.
    """
    settings = _settings(ctx)
    target = (
        date.fromisoformat(digest_date) if digest_date else today_in(settings.schedule_timezone)
    )
    add_run_context(digest_date=target.isoformat())
    started = _monotonic()
    async with ctx["session_factory"]() as session:
        try:
            result = await build_and_send(
                session,
                sender=ctx["email_sender"],
                user_email=settings.seed_user_email,
                digest_date=target,
                # 시각 값이 아니라 함수를 넘긴다 — sent_at은 발송이 끝난 뒤에 잰다
                clock=lambda: datetime.now(UTC),
                # 후보 기간의 시작을 digest_date의 0시(스케줄 타임존)에서 계산한다
                timezone=settings.schedule_timezone,
                strategy=settings.scoring_strategy,
                embedding_provider=ctx["embedding_provider"],
                top_n=settings.digest_top_n,
                candidate_days=settings.digest_candidate_days,
                lock_timeout_seconds=settings.digest_lock_timeout_seconds,
            )
        # 락 대기 초과도 "나중에 다시 하면 될 일"이라 발송 실패와 같은 백오프로 미룬다
        except (EmailError, EmbeddingError, DigestLockTimeoutError) as exc:
            if _job_try(ctx) < MAX_TRIES:
                defer = deterministic_backoff(_job_try(ctx))
                # Retry로 바꾸면서 원인 사슬을 끊으므로(from None) 여기서 적지 않으면 1~3번째
                # 시도의 오류 문구는 어디에도 남지 않는다 — 마지막 시도의 예외만 Arq에 보인다.
                logger.warning(
                    "digest_retry_scheduled",
                    extra={
                        "event": "digest_retry_scheduled",
                        "digest_date": target.isoformat(),
                        "job_try": _job_try(ctx),
                        "max_tries": MAX_TRIES,
                        "defer_seconds": defer,
                        "error": describe_error(exc),
                    },
                )
                raise Retry(defer=defer) from None
            # 재시도를 다 썼다. Arq도 이 예외를 남기지만 그 줄은 워커의 태스크에서 찍혀 실행
            # 문맥이 없다 — digest_done과 같은 자리에서 찾을 수 있는 줄을 하나 남긴다.
            # 그 밖의 예외(코드 결함)는 여기서 적지 않는다: Arq의 줄에 traceback이 실린다.
            logger.error(
                "digest_failed",
                extra={
                    "event": "digest_failed",
                    "max_tries": MAX_TRIES,
                    "duration_ms": _elapsed_ms(started),
                    "error": describe_error(exc),
                },
            )
            raise
    logger.log(
        _DIGEST_DONE_LEVELS.get(result.status, logging.INFO),
        "digest_done",
        extra={
            "event": "digest_done",
            "status": result.status,
            "digest_id": result.digest_id,
            # 해당 없는 값은 0으로 — 줄마다 키가 같아야 집계하기 쉽다(잡 결과 dict는 키를 뺀다)
            "items": result.items or 0,
            "resent": result.resent or 0,  # 이번 실행이 다시 보낸 밀린 다이제스트 수
            "duration_ms": _elapsed_ms(started),
        },
    )
    return result.as_dict()


def digest_job_id(digest_date: str) -> str:
    """다이제스트 잡의 Arq job id — 날짜에서 정해지는 값이라 같은 날짜는 같은 id다.

    중복 발송을 막는 실체는 digests의 (user_id, digest_date) UNIQUE다(DESIGN §5). 이 id는
    그 앞단에서 "같은 날짜의 잡이 큐에 두 개 쌓이는 것"을 막는다 — run_pipeline이 워커
    재시작으로 다시 돌거나 수동으로 한 번 더 걸려도, 다이제스트 잡이 아직 대기·재시도
    중이면 enqueue_job이 None을 돌려주고 큐에는 하나만 남는다.

    Arq 0.28 동작(arq/connections.py ArqRedis.enqueue_job): 같은 id의 잡 키
    (arq:job:<id>, 대기·실행·재시도 중) **또는 결과 키**(arq:result:<id>)가 있으면 넣지
    않고 None을 돌려준다. 결과는 기본 1시간(keep_result=3600) 남으므로, 그대로 두면 잡이
    끝난 뒤 1시간 동안 같은 날짜를 다시 걸 수 없다 — 최종 실패한 뒤 원인을 고치고 다시
    돌리는 정당한 재실행까지 막힌다. 그래서 다이제스트 잡은 결과를 Redis에 남기지 않도록
    등록한다(아래 DIGEST_JOB, keep_result=0): 잡이 끝나면 id가 바로 풀린다.
    """
    return f"digest:{digest_date}"


async def _timed[T](stage_ms: dict[str, int], name: str, stage: Awaitable[T]) -> T:
    """단계를 기다리고 걸린 시간(ms)을 stage_ms[name]에 적는다. 실패·취소로 끝나도 적는다."""
    started = _monotonic()
    try:
        return await stage
    finally:
        stage_ms[name] = _elapsed_ms(started)


def _pipeline_problems(collected: dict, summarized: dict, embedded: dict) -> list[str]:
    """잡은 끝까지 갔지만 사람이 볼 일이 남은 이유들. 비어 있으면 깨끗한 실행이다."""
    checks = {
        "collect_failed": collected.get("failed"),  # 끝내 못 긁은 소스
        "summarize_config_error": summarized.get("config_error"),
        "summarize_rate_limited": summarized.get("rate_limited"),  # 마지막 시도까지 429
        "summarize_failed": summarized.get("failed"),  # dead-letter에 기록된 글
        "summarize_deferred": summarized.get("deferred"),  # 일시 장애로 미뤄진 글
        "embed_failed_batches": embedded.get("failed_batches"),
    }
    return [name for name, value in checks.items() if value]


@_in_run_context
async def run_pipeline(ctx: dict, digest_date: str | None = None) -> dict:
    """스케줄러가 매일 거는 진입 잡: 수집 → 요약 → 임베딩, 끝나면 다이제스트 잡을 큐에 넣는다.

    다이제스트(선정·발송)는 여기서 부르지 않고 별도 잡으로 넘긴다. 같은 잡 안에서 부르면
    발송 실패의 재시도가 이 잡 전체를 다시 돌려 피드를 또 긁고 요약 배치를 또 돌리며,
    요약이 429로 시도 횟수를 쓴 날엔 발송이 재시도할 횟수가 없다(모듈 docstring).

    수집과 요약은 나누지 않았다. 요약의 429 재시도는 수집부터 다시 돌지만, 수집은
    (1) 멱등이고(URL·content_hash UNIQUE) LLM 비용이 없으며, (2) 스스로 Retry를 내지
    않아 이 잡의 시도 횟수를 쓰지 않는다 — 발송에서 문제였던 두 가지가 모두 해당하지
    않는다. 나누면 잡과 큐 등록 지점만 하나 더 늘어난다.

    요약 단계가 Retry를 올리면 다이제스트 잡을 걸지 않는다 — 이 잡이 다시 돌 것이고,
    지금 걸면 요약이 덜 된 채로 그날 다이제스트가 나간다. 마지막 시도의 429는 Retry가
    아니라 결과로 돌아오므로, 이미 요약된 글로 다이제스트 잡이 걸린다(DESIGN §5).

    단계가 그 밖의 예외로 끝나도 다이제스트 잡은 건다(그리고 원래 예외를 그대로 올린다).
    Arq는 Retry가 아닌 예외를 재시도하지 않으므로, 여기서 걸지 않으면 그날은 다이제스트가
    없다 — 요약은 건별 커밋이라 그때까지 끝난 요약은 DB에 있는데도. 다이제스트 잡은 밀린
    pending 재발송도 맡으므로 새 요약이 0건이어도 걸 이유가 있다.

    기한(PIPELINE_DEADLINE_SECONDS): Arq의 잡 타임아웃은 asyncio.wait_for(task, timeout_s)다
    (arq/worker.py 599행). 시간이 다 되면 잡 코루틴은 CancelledError를 받는데, 워커 종료
    (SIGTERM) 때 받는 취소와 구분할 수 없다. 종료 때는 Arq가 잡을 다시 돌리므로
    (worker.py 625행 "cancelled, will be run again") 다이제스트를 걸면 안 되고, 타임아웃
    때는 다시 돌리지 않으므로(TimeoutError → 628행 else: 실패 처리) 걸어야 한다. 그래서
    Arq보다 먼저 끝나는 자체 기한을 둔다 — 그 초과는 TimeoutError(일반 예외)라 위 "그 밖의
    예외" 경로를 탄다. CancelledError에서는 걸지 않는다(종료·중단으로 본다).
    남는 한계: 자체 기한 뒤 정리가 60초를 넘겨 Arq 타임아웃까지 걸리거나, 프로세스가
    강제 종료(SIGKILL·OOM)되면 걸리지 않는다. 그날 요약된 글은 후보 기간 안에 남아
    다음 실행의 다이제스트에 실린다.

    digest_date는 잡 인자라 재시도해도 같은 값이고, 그 값을 그대로 다이제스트 잡에
    넘긴다 — 재시도가 자정을 넘겨도 다이제스트 날짜가 바뀌지 않는다.

    로그: 시작에 pipeline_started, 끝에 pipeline_done(단계별·전체 소요 시간 포함). 시작 줄이
    있어야 끝 줄이 없는 실행(취소·강제 종료)이 "돌지 않은 날"과 구분된다.
    pipeline_done의 수준은 결과를 따른다 — 잡이 끝까지 갔어도 설정 오류·dead-letter·끝내
    실패한 소스 등이 있으면 WARNING이고 problems에 이유를 적는다. 하루 한 줄인 요약 줄이
    늘 INFO면 "WARNING 이상만 보기"로는 문제 있는 날을 고를 수 없다. ERROR는 쓰지 않는다 —
    잡 자체가 실패한 경우(예외)의 몫이고, 그 줄은 Arq가 남긴다.
    """
    settings = _settings(ctx)
    strategy = settings.scoring_strategy
    # 날짜 없이 걸린 수동 실행도 여기서 날짜를 확정해 넘긴다. 다이제스트 잡이 재시도
    # 도중 자정을 넘겨도 같은 날짜로 남고, job id도 날짜에서 나오기 때문이다.
    # 단계보다 먼저 정한다 — 단계가 실패해도 같은 날짜로 다이제스트 잡을 걸어야 한다.
    target = digest_date or today_in(settings.schedule_timezone).isoformat()
    add_run_context(digest_date=target)
    started = _monotonic()
    stage_ms: dict[str, int] = {}  # 돈 단계만 키가 생긴다(임베딩을 건너뛰면 embed 없음)
    logger.info(
        "pipeline_started",
        extra={"event": "pipeline_started", "scoring_strategy": strategy, "max_tries": MAX_TRIES},
    )
    try:
        async with asyncio.timeout(PIPELINE_DEADLINE_SECONDS):
            collected = await _timed(stage_ms, "collect", collect_feeds(ctx))
            summarized = await _timed(stage_ms, "summarize", summarize_pending(ctx))
            # 임베딩은 그것을 쓰는 전략일 때만 만든다. jaccard인데도 돌리면 쓰지 않을 벡터를
            # 매일 계산하고, 기본값인 가짜 provider의 벡터가 DB에 남아 나중에 실제 모델로
            # 바꿔도 다시 임베딩되지 않는다(NULL만 대상이라).
            # "쓰는 전략인가"는 전략 모듈이 답한다(uses_embedding) — 이름을 직접 비교하지 않는다.
            if uses_embedding(strategy):
                embedded = await _timed(stage_ms, "embed", embed_pending(ctx))
            else:
                embedded = {"skipped": f"scoring_strategy={strategy}"}
    except Retry:
        raise  # 이 잡이 다시 돈다 → 다이제스트는 그때
    except Exception as exc:
        # except Exception이라 CancelledError(BaseException)는 여기 오지 않는다 — 의도된 것.
        await _enqueue_digest_after_failure(
            ctx, target, exc, stage_ms=stage_ms, duration_ms=_elapsed_ms(started)
        )
        raise

    job_id = digest_job_id(target)
    if summarized.get("skipped_concurrent"):
        # 다른 실행이 지금 요약 중이라 이 실행은 요약을 건너뛰었다. 여기서 다이제스트 잡을
        # 걸면 그 실행의 요약이 끝나기 전에 오늘 다이제스트가 나가고, 뒤늦게 끝난 요약은
        # 오늘 메일에서 빠진다. 다이제스트는 요약을 실제로 하고 있는 그 실행이 끝나면서 건다.
        enqueued = False
    else:
        job = await ctx["redis"].enqueue_job(DIGEST_JOB.name, target, _job_id=job_id)
        # None: 같은 날짜의 다이제스트 잡이 이미 큐에 있다(대기·재시도 중).
        # 그 잡이 실행될 때 이번 실행이 요약한 글까지 후보로 본다.
        enqueued = job is not None
    result = {
        "collect": collected,
        "summarize": summarized,
        "embed": embedded,
        "digest": {"job_id": job_id, "digest_date": target, "enqueued": enqueued},
        "stage_ms": stage_ms,
        "duration_ms": _elapsed_ms(started),
    }
    problems = _pipeline_problems(collected, summarized, embedded)
    logger.log(
        logging.WARNING if problems else logging.INFO,
        "pipeline_done",
        extra={"event": "pipeline_done", **result, "problems": problems},
    )
    return result


async def _enqueue_digest_after_failure(
    ctx: dict, target: str, cause: Exception, *, stage_ms: dict[str, int], duration_ms: int
) -> None:
    """run_pipeline의 단계가 실패했을 때 다이제스트 잡을 건다. 스스로는 예외를 내지 않는다.

    큐 등록까지 실패해도(Redis 장애) 삼키고 로그만 남긴다 — 여기서 새 예외가 나가면
    호출부가 올리려던 원래 예외(진짜 원인)가 가려진다.
    """
    job_id = digest_job_id(target)
    try:
        job = await ctx["redis"].enqueue_job(DIGEST_JOB.name, target, _job_id=job_id)
    except Exception:
        logger.exception(
            "pipeline_failed_digest_not_enqueued",
            extra={"event": "pipeline_failed_digest_not_enqueued", "digest_date": target},
        )
        return
    logger.warning(
        "pipeline_failed_digest_enqueued",
        extra={
            "event": "pipeline_failed_digest_enqueued",
            "digest_date": target,
            "enqueued": job is not None,
            # 다른 곳과 같은 상한으로 자른다 — DBAPIError는 SQL·파라미터 조각을 문구에 싣는다
            "error": describe_error(cause),
            # 어느 단계에서 얼마나 걸리다 끝났는지 (마지막 키가 실패한 단계다)
            "stage_ms": stage_ms,
            "duration_ms": duration_ms,
        },
    )


async def startup(ctx: dict) -> None:
    # 여기서 부르는 이유: Arq CLI는 이 모듈을 import한 뒤에 자기 로깅 설정을 적용하므로
    # import 시점에 부르면 덮인다(app/logging_config.py setup_logging 주석).
    setup_logging()
    settings = get_settings()
    ctx["settings"] = settings  # 잡은 설정을 여기서만 꺼낸다 (_settings)
    ctx["session_factory"] = SessionFactory
    # 고른 공급자에 필요한 설정(API 키·서버 주소·모델 이름)이 없으면 여기서 LLMConfigError로
    # 기동이 멈춘다(app/llm/factory.py). 첫 요약 잡에서 알아보기 어려운 오류로 죽는 것보다
    # 워커가 뜨지 않는 편이 빨리 드러난다 — compose에서는 컨테이너가 재시작을 반복한다.
    ctx["llm_provider"] = get_provider(settings)
    ctx["embedding_provider"] = get_embedding_provider(settings)
    ctx["email_sender"] = get_email_sender(settings)
    # User-Agent는 여기서 싣지 않는다 — fetch_feed가 요청마다 싣는다(app/collect/rss.py).
    # 두 곳에 두면 한쪽만 바꿨을 때 어느 값이 나가는지 헷갈린다.
    ctx["http_client"] = httpx.AsyncClient(timeout=DEFAULT_TIMEOUT, follow_redirects=True)


async def shutdown(ctx: dict) -> None:
    """startup에서 연 HTTP 커넥션들을 닫고 DB 풀을 비운다. provider는 aclose가 있는 것만."""
    for key in ("http_client", "llm_provider", "embedding_provider"):
        aclose = getattr(ctx.get(key), "aclose", None)
        if aclose is not None:
            await aclose()
    # DB 연결은 이벤트 루프가 살아 있는 동안 닫는다(app/db/session.py dispose_engine).
    await dispose_engine()


# 다이제스트 잡 등록. keep_result=0: 결과를 Redis에 남기지 않는다 — 날짜로 정한 job id가
# 잡이 끝나는 즉시 풀리게 하려는 것이다(digest_job_id 주석). 결과를 잃는 것은 아니다:
# 발송 여부는 digests 테이블(status·sent_at)에, 실패는 워커 로그에 남는다(DESIGN §2
# "모니터링은 구조화 로깅 + 작업 결과 테이블").
# 예외 하나: 워커가 실행 도중 죽기를 반복해 시도 횟수를 넘긴 경우에는 Arq가 워커 기본
# 보관 시간(1시간)으로 실패 결과를 남긴다(arq/worker.py finish_failed_job). 그 1시간은
# 같은 날짜를 run_pipeline으로 다시 걸 수 없고, build_and_send_digest를 직접 걸면 된다.
DIGEST_JOB = func(build_and_send_digest, keep_result=0)


class WorkerSettings:
    """`arq app.worker.WorkerSettings` 로 기동."""

    functions = [
        ping,
        collect_feeds,
        summarize_pending,
        embed_pending,
        DIGEST_JOB,
        # run_pipeline만 결과를 24시간(86,400초) 남긴다 — 워커 기본값은 1시간이다.
        # 스케줄 실행의 job id는 날짜에서 나오고(pipeline:<날짜>), Arq는 결과가 남아 있는
        # 동안 같은 id를 다시 받지 않는다. 스케줄러는 다시 뜰 때마다 오늘 분을 한 번 더
        # 걸므로(기동 시 따라잡기), 결과가 1시간 만에 사라지면 오후의 재시작·배포가 이미
        # 끝난 파이프라인을 또 돌린다. 다시 돌아도 데이터는 안전하지만 피드를 또 긁고 LLM을
        # 더 부를 수 있다. 근거와 "두 번 걸리면?"은 app/scheduler.py pipeline_job_id 주석.
        func(run_pipeline, keep_result=86_400),
    ]
    on_startup = startup
    on_shutdown = shutdown
    max_tries = MAX_TRIES
    job_timeout = JOB_TIMEOUT_SECONDS  # 근거는 상수 정의 쪽 주석
    # 워커가 Redis에 "살아 있다" 표시(health check 키)를 다시 쓰는 주기(초). Arq 기본은
    # 3,600초인데, 키의 만료가 주기 + 1초라 그대로 두면 죽은 워커가 최대 1시간 동안 건강해
    # 보인다. compose의 worker healthcheck(`arq --check`)가 이 키를 읽는다 — 60초면
    # 워커(폴링 루프)가 멈춘 지 약 1분 뒤부터 검사가 실패한다. 비용은 분당 Redis 쓰기 한 번.
    health_check_interval = 60
    # Arq는 클래스 속성을 워커 기동 전에 읽는다(ctx가 생기기 전) — 여기만 설정을 직접 읽는다.
    redis_settings = RedisSettings.from_dsn(str(get_settings().redis_url))
