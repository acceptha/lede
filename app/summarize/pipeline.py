"""미요약 콘텐츠 일괄 요약 — 건별 커밋 + 오류 종류별 처리 (DESIGN §5 실패 처리).

커밋을 건마다 하는 이유: LLM 호출은 느리고 돈이 든다. 끝에 한 번만 커밋하면 중간에
프로세스가 죽거나 잡 타임아웃에 걸렸을 때 그때까지의 요약이 전부 롤백되어 다시
요약하게 된다("재요약 0회" 위반). LLM을 기다리는 동안에는 트랜잭션도 열어두지 않는다.

오류는 세 갈래로 나뉜다 (분류는 app/llm/provider.py):
- LLMRateLimitError  → 즉시 중단하고 호출부(잡)에 알린다. 잡이 full jitter로 재시도.
- LLMTransientError  → 글 탓이 아니므로 dead-letter에 쌓지 않는다. 연속으로 나면
                       공급자가 죽은 것으로 보고 남은 글을 다음 실행으로 미룬다.
- 그 외 LLMError     → dead-letter 기록(attempts++). 임계 횟수에 닿으면 park.
"""

from dataclasses import asdict, dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.deadletter.repository import SqlDeadLetterRepository
from app.llm.provider import LLMError, LLMProvider, LLMRateLimitError, LLMTransientError
from app.summarize.repository import SummaryRepository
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

    def as_dict(self) -> dict:
        return asdict(self)


async def summarize_pending_contents(
    session: AsyncSession,
    provider: LLMProvider,
    *,
    chars_per_min: int,
    deadletter_max_attempts: int,
    max_chars: int | None = None,
    batch_limit: int | None = None,
) -> SummarizeResult:
    """chars_per_min·deadletter_max_attempts에는 기본값을 두지 않는다 — 값의 출처는
    설정(app/config.py) 하나다. max_chars·batch_limit의 None은 설정값의 복사본이 아니라
    "제한 없음"이라는 뜻이라 남겨 둔다.
    """
    repo = SummaryRepository(session)
    dead_letters = SqlDeadLetterRepository(session)
    result = SummarizeResult()

    # N회 이상 실패한 콘텐츠는 제외(park) → 무한 재시도 방지
    parked = await dead_letters.parked_content_ids(
        job_type=JOB_TYPE, max_attempts=deadletter_max_attempts
    )
    pending = await repo.select_pending_contents(exclude_ids=parked, limit=batch_limit)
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
            await dead_letters.record(job_type=JOB_TYPE, content_id=content.id, error=str(exc))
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
        await session.commit()  # 건별 커밋 — 이후에 무슨 일이 나도 이 요약은 남는다
        consecutive_transient = 0
        if inserted:
            result.summarized += 1
        else:
            result.cached_skipped += 1

    return result
