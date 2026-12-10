"""dead-letter 조회·해제 API — 실패한 작업 관측 (Swagger=관리자 콘솔, DESIGN §3-3).

DELETE는 park를 푸는 수단이다. 원인을 고친 뒤(프롬프트 수정, 모델 교체 등) 행을 지우면
다음 실행이 그 글을 다시 요약한다. 이게 없으면 한 번 park된 글은 DB를 직접 고쳐야만
되살릴 수 있다.
"""

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import DeadLetter
from app.db.session import get_session
from app.deadletter.repository import DeadLetterRepository, SqlDeadLetterRepository
from app.deadletter.schema import DeadLetterOut

router = APIRouter(prefix="/dead-letters", tags=["dead-letters"])


def get_deadletter_repo(
    session: AsyncSession = Depends(get_session),
) -> DeadLetterRepository:
    return SqlDeadLetterRepository(session)


@router.get("", response_model=list[DeadLetterOut])
async def list_dead_letters(
    repo: DeadLetterRepository = Depends(get_deadletter_repo),
) -> list[DeadLetter]:
    # ORM 행을 그대로 돌려준다 — 응답 형태로의 변환은 response_model이 한다
    return await repo.list()


@router.delete("/{dead_letter_id}", status_code=status.HTTP_204_NO_CONTENT)
async def release_dead_letter(
    dead_letter_id: int,
    repo: DeadLetterRepository = Depends(get_deadletter_repo),
    session: AsyncSession = Depends(get_session),
) -> Response:
    """dead-letter 행을 지워 재시도 대상으로 되돌린다."""
    if not await repo.delete(dead_letter_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "dead-letter 없음")
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
