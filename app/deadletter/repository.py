"""dead-letter 저장/조회 (DESIGN §5 — N회 실패 기록하고 계속).

record: 대상당 1행 upsert(attempts += 1), 기록 뒤의 attempts를 돌려준다.
parked_content_ids: attempts 임계 이상(park) 집합.
excluded_content_ids: 이번 실행이 건드리지 않을 집합 = park + 재시도 간격이 안 지난 글.
clear: 대상이 결국 성공했을 때 그 행을 지운다(해결된 실패를 목록에 남기지 않는다).
delete: 행을 지워 park를 푼다 → 다음 실행에서 그 글을 다시 시도한다.
실패가 영속되어 "어떤 글이 왜 실패했는지"가 남고, 임계 초과 시 재시도에서 제외된다.
"""

from datetime import datetime
from typing import Any, Protocol, cast

from sqlalchemy import CursorResult, delete, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import DeadLetter

# dead_letters.error에 저장하는 최대 글자 수. 컬럼은 길이 제한이 없는 text이고 오류 문구는
# 남이 만든다 — 원소 2,000개짜리 잘못된 배열에 대한 pydantic ValidationError는 735 KB였고,
# 그대로 저장되어 GET /dead-letters 응답에 통째로 실렸다. 2,000자는 pydantic 오류 항목
# 십여 개가 들어가는 길이라 "왜 실패했는지"는 읽을 수 있다.
MAX_ERROR_CHARS = 2000
_TRUNCATED_MARK = "… (잘림)"


def truncate_error(error: str) -> str:
    """오류 문구를 MAX_ERROR_CHARS자 이하로 자른다. 잘랐으면 끝에 표시를 남긴다.

    NUL도 지운다 — text 컬럼에 넣을 수 없어서, 오류 문구에 섞이면 실패를 기록하는 문이
    실패한다(모델 출력이나 DB 오류 문구가 입력을 그대로 인용하는 경우).
    """
    error = error.replace("\x00", "")
    if len(error) <= MAX_ERROR_CHARS:
        return error
    return error[: MAX_ERROR_CHARS - len(_TRUNCATED_MARK)] + _TRUNCATED_MARK


class DeadLetterRepository(Protocol):
    async def record(self, *, job_type: str, content_id: int | None, error: str) -> int: ...
    async def list(self) -> list[DeadLetter]: ...
    async def delete(self, dead_letter_id: int) -> bool: ...


class SqlDeadLetterRepository:
    """commit은 호출부가 책임진다."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def record(
        self, *, job_type: str, content_id: int | None, error: str, now: datetime | None = None
    ) -> int:
        """실패를 기록하고, 기록 뒤의 attempts(이번 실패까지 센 횟수)를 돌려준다.

        호출부는 그 값으로 "이번 실패로 park 임계에 닿았는가"를 로그에 남긴다. upsert의
        RETURNING으로 받으므로 조회를 따로 보내지 않고, 다른 실행과 겹쳐도 이 문이 실제로
        쓴 값이다(먼저 읽고 더하는 방식이면 사이에 낀 실패를 놓친다).

        now를 주면 updated_at(마지막 실패 시각)을 그 값으로 적는다. 없으면 DB의 now().

        요약 파이프라인은 now를 준다 — 재시도 간격(excluded_content_ids)을 같은 시계로
        재야 하기 때문이다. 쓰는 쪽은 DB 시계, 읽는 쪽은 앱 시계면 두 시계의 차이만큼
        간격이 어긋나고, 테스트에서 시각을 주입할 수도 없다.

        error는 여기서 자른다(truncate_error) — 기록하는 곳이 한 군데라 호출부가 잊을 수 없다.
        """
        error = truncate_error(error)
        values: dict[str, Any] = dict(
            job_type=job_type, content_id=content_id, error=error, attempts=1
        )
        if now is not None:
            values["updated_at"] = now
        stmt = (
            pg_insert(DeadLetter)
            .values(**values)
            .on_conflict_do_update(
                constraint="uq_deadletter_job_content",
                set_={
                    "attempts": DeadLetter.attempts + 1,
                    "error": error,
                    "updated_at": now if now is not None else func.now(),
                },
            )
            .returning(DeadLetter.attempts)
        )
        return (await self._session.execute(stmt)).scalar_one()

    async def parked_content_ids(self, *, job_type: str, max_attempts: int) -> set[int]:
        rows = await self._session.scalars(
            select(DeadLetter.content_id).where(
                DeadLetter.job_type == job_type,
                DeadLetter.attempts >= max_attempts,
                DeadLetter.content_id.is_not(None),
            )
        )
        return {content_id for content_id in rows if content_id is not None}

    async def excluded_content_ids(
        self, *, job_type: str, max_attempts: int, failed_after: datetime
    ) -> set[int]:
        """이번 실행에서 다시 시도하지 않을 콘텐츠.

        - park: attempts가 임계 이상 → 사람이 행을 지워 풀기 전까지 제외.
        - 재시도 간격 안: 마지막 실패(updated_at)가 failed_after보다 나중 → 이번만 제외.
          Arq Retry(429)는 잡을 몇 초~몇 분 뒤 처음부터 다시 돌린다. 간격이 없으면 방금
          실패한 글을 그때마다 다시 불러 attempts가 한 번의 스케줄 실행 안에서 임계까지
          오른다("N회 실패"가 "N번의 실행"이 아니라 "N번의 잡 재시도"가 된다).

        두 경우 모두 행이 있어야 제외된다 — 행을 지우면(DELETE /dead-letters/{id}) 그 글은
        바로 다음 실행의 대상이다. 간격은 시간이 지나면 저절로 풀리므로 글이 영영
        숨는 일은 없다.
        """
        rows = await self._session.scalars(
            select(DeadLetter.content_id).where(
                DeadLetter.job_type == job_type,
                DeadLetter.content_id.is_not(None),
                or_(DeadLetter.attempts >= max_attempts, DeadLetter.updated_at > failed_after),
            )
        )
        return {content_id for content_id in rows if content_id is not None}

    async def clear(self, *, job_type: str, content_id: int) -> None:
        """대상의 dead-letter 행을 지운다. 없으면 아무 일도 하지 않는다."""
        await self._session.execute(
            delete(DeadLetter).where(
                DeadLetter.job_type == job_type, DeadLetter.content_id == content_id
            )
        )

    async def list(self) -> list[DeadLetter]:
        result = await self._session.execute(
            select(DeadLetter).order_by(DeadLetter.updated_at.desc())
        )
        return list(result.scalars().all())

    async def delete(self, dead_letter_id: int) -> bool:
        result = cast(
            CursorResult[Any],
            await self._session.execute(delete(DeadLetter).where(DeadLetter.id == dead_letter_id)),
        )
        return result.rowcount > 0
