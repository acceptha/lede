"""미요약 콘텐츠 일괄 요약 — 건별 커밋 + 오류 종류별 처리 (DESIGN §5 실패 처리).

커밋을 건마다 하는 이유: LLM 호출은 느리고 돈이 든다. 끝에 한 번만 커밋하면 중간에
프로세스가 죽거나 잡 타임아웃에 걸렸을 때 그때까지의 요약이 전부 롤백되어 다시
요약하게 된다("재요약 0회" 위반). LLM을 기다리는 동안에는 트랜잭션도 열어두지 않는다.

오류는 "누구 탓인가"로 나뉜다 (분류는 app/llm/provider.py):
- LLMRateLimitError  → 즉시 중단하고 호출부(잡)에 알린다. 잡이 full jitter로 재시도.
- LLMConfigError     → 설정·인증 문제(401·403·404). 어느 글이든 같은 답이 오므로 즉시
                       중단하고 오류 로그를 한 줄 남긴다. dead-letter에는 쌓지 않는다.
- LLMTransientError  → 글 탓이 아니므로 dead-letter에 쌓지 않는다. 연속으로 나면
                       공급자가 죽은 것으로 보고 남은 글을 다음 실행으로 미룬다.
- 그 외 LLMError     → 이 글의 실패. dead-letter 기록(attempts++). 임계 횟수에 닿으면 park.
- 저장 실패          → 요약은 받았는데 INSERT가 거부된 경우. 연결이 끊긴 것이 아니면 그 글의
                       실패다(같은 출력은 다시 넣어도 거부된다) → 롤백하고 dead-letter 기록,
                       다음 글로 넘어간다. 연결 문제는 그대로 올린다(_is_item_save_error).

실패는 종류마다 구조화 로그를 한 줄 남긴다(content_id와 오류 문구 — 본문은 싣지 않는다).
결과 dict에는 건수만 있어서, 로그가 없으면 "왜 미뤄졌는지"가 어디에도 남지 않는다.

사용량(토큰·지연)은 provider가 값으로 돌려주고(app/llm/provider.py LLMUsage) 여기서 두 곳에
옮긴다: 호출마다 `llm_usage` 로그 한 줄(content_id 포함), 그리고 SummarizeResult의 합계.
합계는 잡이 이미 남기는 단계 결과에 실리므로 "오늘 실행이 토큰을 얼마나 썼는가"를 로그
한 줄에서 읽는다. 실패한 호출도 센다 — 잘못된 출력은 토큰을 다 쓰고 난 실패다.

dead-letter의 attempts는 "실행" 단위로 센다. 한 번 실패한 글은 재시도 간격
(deadletter_retry_interval)이 지나기 전에는 다시 부르지 않는다 — 429로 잡이 몇 초 뒤
처음부터 다시 돌 때 같은 글이 또 실패해 한 번의 스케줄 실행 안에서 park되는 것을 막는다.
요약에 성공하면 그 글의 dead-letter 행은 같은 트랜잭션에서 지운다.

실행은 한 번에 하나다(summarize_run_lock). 겹쳐 들어온 실행은 아무것도 하지 않고
skipped_concurrent=True로 돌아간다 — 같은 글로 LLM을 두 번 부르지 않기 위함.
"""

import logging
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta

from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.deadletter.repository import SqlDeadLetterRepository
from app.llm.provider import (
    LLMConfigError,
    LLMError,
    LLMProvider,
    LLMRateLimitError,
    LLMTransientError,
    LLMUsage,
)
from app.summarize.repository import SummaryRepository, summarize_run_lock
from app.summarize.service import SummaryData, summarize_content

logger = logging.getLogger("lede.summarize")

JOB_TYPE = "summarize"

# 로그에 싣는 오류 문구의 최대 글자 수. 오류 문구는 남이 만든다(pydantic 오류 하나가
# 735 KB였던 적이 있다) — 로그 한 줄이 그만큼 커지지 않게 자른다. 전체는 필요 없다:
# dead-letter로 가는 오류는 dead_letters.error에 2,000자까지 남는다.
LOG_ERROR_CHARS = 500

# 저장 실패를 "그 글의 실패"로 보지 않는 SQLSTATE 클래스(앞 두 글자) — DB나 연결의 문제다.
# 08 연결 예외, 53 자원 부족(디스크·메모리·커넥션 수), 57 운영자 개입(서버 종료·쿼리 취소),
# 58 시스템 오류. 이런 때 글마다 dead-letter를 쌓으면 DB 장애 한 번이 실패 50건이 된다.
_DB_SIDE_SQLSTATE_CLASSES = frozenset({"08", "53", "57", "58"})

# 일시 장애가 이만큼 연속되면 공급자가 내려간 것으로 보고 이번 실행을 접는다.
# 죽은 서버에 남은 글마다 타임아웃(Ollama 120초)을 기다리지 않기 위함.
TRANSIENT_ABORT_AFTER = 3


@dataclass(slots=True)
class SummarizeResult:
    summarized: int = 0
    cached_skipped: int = 0
    failed: int = 0  # dead-letter에 기록된 건수
    deferred: int = 0  # 일시 장애·중단으로 다음 실행에 미뤄진 건수
    rate_limited: bool = False
    # 429 응답이 알려 준 대기 시간(초, retry-after). 없으면 None. 잡이 재시도를 미룰 때 하한.
    retry_after: float | None = None
    # 설정·인증 문제로 실행을 접었다(API 키·모델 이름 등). 사람이 고쳐야 풀린다
    config_error: bool = False
    # 다른 요약 실행이 진행 중이라 이번 실행은 아무것도 하지 않았다
    skipped_concurrent: bool = False
    # --- 이 실행의 LLM 사용량 합계 (실패한 호출 포함). 금액은 없다 — 단가는 설정에 없다.
    # compare=False: 지연은 실행마다 다르므로 "결과가 같은가"(==)는 위의 처리 결과만 본다.
    # 사용량은 필드를 직접 읽어 확인한다.
    llm_calls: int = field(default=0, compare=False)  # provider를 부른 횟수
    input_tokens: int = field(default=0, compare=False)  # 캐시와 무관한 새 입력
    output_tokens: int = field(default=0, compare=False)
    cache_read_tokens: int = field(default=0, compare=False)
    cache_creation_tokens: int = field(default=0, compare=False)
    llm_latency_ms: int = field(default=0, compare=False)  # 호출 지연의 합

    def as_dict(self) -> dict:
        return asdict(self)

    def add_usage(self, usage: LLMUsage | None) -> None:
        """호출 한 번을 합계에 더한다. usage가 None이면(사용량을 알리지 않은 실패) 횟수만.

        None인 토큰 필드는 0으로 더한다 — 합계에서는 "그 공급자에 없는 값"과 "0"을 가를
        필요가 없다(가르는 것은 호출별 로그의 null이다).
        """
        self.llm_calls += 1
        if usage is None:
            return
        self.input_tokens += usage.input_tokens or 0
        self.output_tokens += usage.output_tokens or 0
        self.cache_read_tokens += usage.cache_read_tokens or 0
        self.cache_creation_tokens += usage.cache_creation_tokens or 0
        self.llm_latency_ms += usage.latency_ms


async def summarize_pending_contents(
    session: AsyncSession,
    provider: LLMProvider,
    *,
    chars_per_min: int,
    deadletter_max_attempts: int,
    deadletter_retry_interval: timedelta,
    now: datetime,
    max_chars: int | None = None,
    batch_limit: int | None = None,
) -> SummarizeResult:
    """chars_per_min·deadletter_*에는 기본값을 두지 않는다 — 값의 출처는 설정
    (app/config.py) 하나다. max_chars·batch_limit의 None은 설정값의 복사본이 아니라
    "제한 없음"이라는 뜻이라 남겨 둔다.

    now(aware datetime)는 이 실행의 기준 시각이다. dead-letter의 마지막 실패 시각으로
    적히고, 재시도 간격도 이 값으로 잰다. 잡이 시작할 때 한 번 정해 넘긴다 — 배치가
    30분 걸려도 그 실행에서 실패한 글은 모두 같은 시각을 갖고, 간격은 "실행 시작부터
    다음 실행 시작까지"로 재어진다.
    """
    async with summarize_run_lock(session) as acquired:
        if not acquired:
            return SummarizeResult(skipped_concurrent=True)
        return await _summarize_batch(
            session,
            provider,
            chars_per_min=chars_per_min,
            deadletter_max_attempts=deadletter_max_attempts,
            deadletter_retry_interval=deadletter_retry_interval,
            now=now,
            max_chars=max_chars,
            batch_limit=batch_limit,
        )


async def _summarize_batch(
    session: AsyncSession,
    provider: LLMProvider,
    *,
    chars_per_min: int,
    deadletter_max_attempts: int,
    deadletter_retry_interval: timedelta,
    now: datetime,
    max_chars: int | None,
    batch_limit: int | None,
) -> SummarizeResult:
    """락을 잡은 실행의 본체. 락 밖에서 부르지 않는다."""
    repo = SummaryRepository(session)
    dead_letters = SqlDeadLetterRepository(session)
    result = SummarizeResult()

    # 제외: (1) N회 이상 실패해 park된 글 → 무한 재시도 방지,
    # (2) 재시도 간격이 안 지난 글 → 잡 재시도(429)가 attempts를 태우지 않게
    excluded = await dead_letters.excluded_content_ids(
        job_type=JOB_TYPE,
        max_attempts=deadletter_max_attempts,
        failed_after=now - deadletter_retry_interval,
    )
    rows = await repo.select_pending_contents(exclude_ids=excluded, limit=batch_limit)
    # ORM 객체가 아니라 값으로 들고 돈다. 저장 실패 때 세션을 롤백하는데, 롤백은 세션에 붙은
    # 객체를 전부 만료시킨다 — 그 뒤 content.title을 읽으면 async 세션에서는 지연 로딩이
    # 불가능해 오류가 난다. 값(같은 문자열 객체를 가리킬 뿐 복사가 아니다)은 영향받지 않는다.
    pending = [(row.id, row.title, row.content) for row in rows]
    await session.commit()  # 읽기 트랜잭션을 닫는다 — LLM 대기 동안 열어두지 않음

    async def dead_letter(content_id: int, error: str, *, stage: str) -> None:
        attempts = await dead_letters.record(
            job_type=JOB_TYPE, content_id=content_id, error=error, now=now
        )
        await session.commit()
        result.failed += 1
        # parked: 이번 실패로 임계에 닿았다 → 이 글은 사람이 dead-letter 행을 지우기 전까지
        # 다시 시도되지 않는다. 평범한 실패(다음 실행이 다시 시도)와 같은 경고로 남으면
        # "글 하나가 영구 제외됐다"는 사건을 로그에서 골라낼 수 없다.
        logger.warning(
            "summarize_dead_lettered",
            extra={
                "event": "summarize_dead_lettered",
                "content_id": content_id,
                "stage": stage,
                "attempts": attempts,
                "parked": attempts >= deadletter_max_attempts,
                "error": error[:LOG_ERROR_CHARS],
            },
        )

    def track(content_id: int, usage: LLMUsage | None, *, ok: bool) -> None:
        """provider 호출 한 번을 합계에 더하고 `llm_usage` 한 줄을 남긴다.

        로그를 provider가 아니라 여기서 남기는 이유: content_id를 아는 곳이 여기다.
        usage가 None이면(사용량을 싣지 않은 예외) 줄을 남기지 않는다 — 적을 숫자가 없고,
        그 실패는 아래의 실패 로그가 따로 알린다.
        """
        result.add_usage(usage)
        if usage is not None:
            logger.info(
                "llm_usage",
                extra={
                    "event": "llm_usage",
                    "content_id": content_id,
                    "ok": ok,
                    **usage.as_log_fields(),
                },
            )

    consecutive_transient = 0
    for index, (content_id, title, body) in enumerate(pending):
        remaining = len(pending) - index
        try:
            data = await summarize_content(
                title=title,
                body=body,
                provider=provider,
                chars_per_min=chars_per_min,
                max_chars=max_chars,
            )
        except LLMRateLimitError as exc:
            track(content_id, exc.usage, ok=False)
            result.rate_limited = True
            result.retry_after = exc.retry_after
            result.deferred += remaining
            logger.warning(
                "summarize_rate_limited",
                extra={
                    "event": "summarize_rate_limited",
                    "content_id": content_id,
                    "retry_after": exc.retry_after,
                    "deferred": remaining,
                    "error": _clip(exc),
                },
            )
            break
        except LLMConfigError as exc:
            # 다음 글을 보내도 같은 답이 온다(틀린 키로 49번 더 부를 이유가 없다) → 즉시 중단.
            # warning이 아니라 error: 기다리면 풀리는 일이 아니라 사람이 설정을 고쳐야 한다.
            track(content_id, exc.usage, ok=False)
            result.config_error = True
            result.deferred += remaining
            logger.error(
                "summarize_config_error",
                extra={
                    "event": "summarize_config_error",
                    "content_id": content_id,
                    "deferred": remaining,
                    "error": _clip(exc),
                },
            )
            break
        except LLMTransientError as exc:
            track(content_id, exc.usage, ok=False)
            consecutive_transient += 1
            aborting = consecutive_transient >= TRANSIENT_ABORT_AFTER
            logger.warning(
                "summarize_transient_error",
                extra={
                    "event": "summarize_transient_error",
                    "content_id": content_id,
                    "consecutive": consecutive_transient,
                    "aborting": aborting,
                    "deferred": remaining if aborting else 1,
                    "error": _clip(exc),
                },
            )
            if aborting:
                result.deferred += remaining
                break
            result.deferred += 1
            continue
        except LLMError as exc:
            track(content_id, exc.usage, ok=False)
            await dead_letter(content_id, str(exc), stage="llm")
            consecutive_transient = 0
            continue

        # 여기까지 왔으면 공급자는 응답했다 → 저장 결과와 무관하게 연속 장애 카운터를 끊는다.
        # 사용량도 저장 전에 센다: 저장이 거부돼도 토큰은 이미 썼다.
        track(content_id, data.usage, ok=True)
        consecutive_transient = 0
        try:
            inserted = await _save(repo, dead_letters, content_id, data)
            await session.commit()  # 건별 커밋 — 이후에 무슨 일이 나도 이 요약은 남는다
        except DBAPIError as exc:
            if not _is_item_save_error(exc):
                raise  # 연결·DB 쪽 문제 — 글을 벌주지 않고 잡을 실패로 남긴다
            # 이 글의 출력이 저장을 거부당했다. 예외를 올리면 대기 글을 id 순으로 읽는 탓에
            # 같은 글이 매 실행의 맨 앞에서 배치를 죽이고 뒤의 글은 영영 요약되지 않는다.
            await session.rollback()
            error = f"save failed: {type(exc.orig).__name__}: {exc.orig}"
            await dead_letter(content_id, error, stage="save")
            continue
        if inserted:
            result.summarized += 1
        else:
            result.cached_skipped += 1

    return result


async def _save(
    repo: SummaryRepository,
    dead_letters: SqlDeadLetterRepository,
    content_id: int,
    data: SummaryData,
) -> bool:
    """요약 저장 + 그 글의 dead-letter 행 삭제를 한 트랜잭션에 싣는다. 커밋은 호출부.

    전에 실패했던 글이면 dead-letter 행을 같은 트랜잭션에서 지운다. 따로 커밋하면
    그 사이에 죽었을 때 "요약은 있는데 실패 기록도 남은" 상태가 된다.
    """
    inserted = await repo.add_if_absent(
        content_id=content_id,
        summary=data.summary,
        keywords=data.keywords,
        reading_time=data.reading_time,
    )
    await dead_letters.clear(job_type=JOB_TYPE, content_id=content_id)
    return inserted


def _is_item_save_error(exc: DBAPIError) -> bool:
    """저장 실패가 "이 글의 값" 때문인가 — 아니면(연결·DB 쪽 문제) False.

    False면 호출부가 예외를 그대로 올린다. Postgres가 내려갔는데 글마다 dead-letter를
    쌓으려 들면 장애 한 번이 실패 50건으로 바뀐다(그 기록조차 실패하겠지만).

    DB 쪽으로 보는 것: SQLAlchemy가 끊긴 연결로 판정한 경우(connection_invalidated),
    드라이버의 연결·인터페이스 계열 예외, SQLSTATE 클래스 08·53·57·58.
    그 밖의 서버 오류(22 데이터 예외, 23 제약 위반, 54 크기 한도 등)는 값의 문제다.

    드라이버가 서버에 보내기도 전에 값을 거부한 경우(asyncpg DataError — 인코딩할 수 없는
    문자열 등)는 SQLSTATE가 없고 SQLAlchemy에서는 InterfaceError로 보이지만, 원인은 값이다.
    연결 끊김과 구분하려고 원본 예외가 ValueError 계열인지 본다(asyncpg DataError가 그렇다).
    """
    if exc.connection_invalidated:
        return False
    sqlstate = getattr(exc.orig, "sqlstate", None)
    if isinstance(sqlstate, str):
        return sqlstate[:2] not in _DB_SIDE_SQLSTATE_CLASSES
    if isinstance(exc, InterfaceError | OperationalError):
        return _caused_by_value_error(exc.orig)
    return True


def _caused_by_value_error(error: BaseException | None) -> bool:
    """예외의 원인 사슬에 ValueError가 있는가 (드라이버가 값을 인코딩하지 못한 경우)."""
    seen: set[int] = set()
    while error is not None and id(error) not in seen:
        if isinstance(error, ValueError):
            return True
        seen.add(id(error))
        error = error.__cause__
    return False


def _clip(exc: BaseException) -> str:
    """로그용 오류 문구 — 앞 LOG_ERROR_CHARS자만."""
    return str(exc)[:LOG_ERROR_CHARS]
