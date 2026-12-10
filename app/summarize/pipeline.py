"""미요약 콘텐츠 일괄 요약 — 건별 커밋 + 오류 종류별 처리 (DESIGN §5 실패 처리).

커밋을 건마다 하는 이유: LLM 호출은 느리고 돈이 든다. 끝에 한 번만 커밋하면 중간에
프로세스가 죽거나 잡 타임아웃에 걸렸을 때 그때까지의 요약이 전부 롤백되어 다시
요약하게 된다("재요약 0회" 위반). LLM을 기다리는 동안에는 트랜잭션도 열어두지 않는다.

오류는 세 갈래로 나뉜다 (분류는 app/llm/provider.py):
- LLMRateLimitError  → 즉시 중단하고 호출부(잡)에 알린다. 잡이 full jitter로 재시도.
- LLMTransientError  → 글 탓이 아니므로 dead-letter에 쌓지 않는다. 연속으로 나면
                       공급자가 죽은 것으로 보고 남은 글을 다음 실행으로 미룬다.
- 그 외 LLMError     → dead-letter 기록(attempts++). 임계 횟수에 닿으면 park.

dead-letter의 attempts는 "실행" 단위로 센다. 한 번 실패한 글은 재시도 간격
(deadletter_retry_interval)이 지나기 전에는 다시 부르지 않는다 — 429로 잡이 몇 초 뒤
처음부터 다시 돌 때 같은 글이 또 실패해 한 번의 스케줄 실행 안에서 park되는 것을 막는다.
요약에 성공하면 그 글의 dead-letter 행은 같은 트랜잭션에서 지운다.

실행은 한 번에 하나다(summarize_run_lock). 겹쳐 들어온 실행은 아무것도 하지 않고
skipped_concurrent=True로 돌아간다 — 같은 글로 LLM을 두 번 부르지 않기 위함.
"""

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.deadletter.repository import SqlDeadLetterRepository
from app.llm.provider import LLMError, LLMProvider, LLMRateLimitError, LLMTransientError
from app.summarize.repository import SummaryRepository, summarize_run_lock
from app.summarize.service import summarize_content

JOB_TYPE = "summarize"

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
    # 다른 요약 실행이 진행 중이라 이번 실행은 아무것도 하지 않았다
    skipped_concurrent: bool = False

    def as_dict(self) -> dict:
        return asdict(self)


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
    pending = await repo.select_pending_contents(exclude_ids=excluded, limit=batch_limit)
    await session.commit()  # 읽기 트랜잭션을 닫는다 — LLM 대기 동안 열어두지 않음

    consecutive_transient = 0
    for index, content in enumerate(pending):
        remaining = len(pending) - index
        try:
            data = await summarize_content(
                title=content.title,
                body=content.content,
                provider=provider,
                chars_per_min=chars_per_min,
                max_chars=max_chars,
            )
        except LLMRateLimitError:
            result.rate_limited = True
            result.deferred += remaining
            break
        except LLMTransientError:
            consecutive_transient += 1
            if consecutive_transient >= TRANSIENT_ABORT_AFTER:
                result.deferred += remaining
                break
            result.deferred += 1
            continue
        except LLMError as exc:
            await dead_letters.record(
                job_type=JOB_TYPE, content_id=content.id, error=str(exc), now=now
            )
            await session.commit()
            result.failed += 1
            consecutive_transient = 0
            continue

        inserted = await repo.add_if_absent(
            content_id=content.id,
            summary=data.summary,
            keywords=data.keywords,
            reading_time=data.reading_time,
        )
        # 전에 실패했던 글이면 dead-letter 행을 같은 트랜잭션에서 지운다. 따로 커밋하면
        # 그 사이에 죽었을 때 "요약은 있는데 실패 기록도 남은" 상태가 된다.
        await dead_letters.clear(job_type=JOB_TYPE, content_id=content.id)
        await session.commit()  # 건별 커밋 — 이후에 무슨 일이 나도 이 요약은 남는다
        consecutive_transient = 0
        if inserted:
            result.summarized += 1
        else:
            result.cached_skipped += 1

    return result
