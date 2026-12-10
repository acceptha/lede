"""관심사 저장/조회 — MVP 단일 seed 유저 대상.

키워드는 요청 스키마에서 정규화(DESIGN §5 적용 정책 1)된 채로 들어온다.
등록은 (user_id, keyword) UNIQUE + ON CONFLICT로 idempotent.
Protocol로 추상화해 API 테스트는 FakeRepo를 주입한다.

commit은 호출부(router)가 책임진다 — dead-letter repo·파이프라인 repo와 같은 규칙이다.
repo가 스스로 commit하면 "어디까지가 한 트랜잭션인가"를 호출부가 정할 수 없고,
repo마다 규칙이 다르면 읽는 사람이 매번 구현을 열어 봐야 한다.
"""

from typing import Protocol

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import User, UserInterest


class SeedUserMissingError(LookupError):
    """seed 유저가 DB에 없음 — 부트스트랩(`python -m app.seed`)이 아직 안 돌았다."""


async def find_seed_user_id(session: AsyncSession, email: str) -> int:
    """seed 유저의 id를 찾는다. 없으면 SeedUserMissingError (→ app/main.py가 503으로 변환).

    email을 인자로 받는 이유: 여기서 get_settings()를 직접 부르면 설정이 숨은 의존성이
    되어 테스트가 바꿔 끼울 수 없다. 설정을 읽는 일은 router의 의존성이 맡는다.
    """
    uid = await session.scalar(select(User.id).where(User.email == email))
    if uid is None:
        raise SeedUserMissingError(f"seed user 없음: {email} (`python -m app.seed` 실행)")
    return uid


class InterestRepository(Protocol):
    async def add(self, keywords: list[str]) -> None: ...
    async def list(self) -> list[str]: ...
    async def remove(self, keyword: str) -> None: ...


class SqlInterestRepository:
    """commit은 호출부가 책임진다.

    user_id를 생성자에서 받는다 — "누구의 관심사인가"는 요청당 한 번 정해지는 값이라
    메서드마다 다시 조회할 이유가 없다(예전엔 POST 한 번에 seed 유저를 두 번 조회했다).
    """

    def __init__(self, session: AsyncSession, user_id: int) -> None:
        self._session = session
        self._user_id = user_id

    async def add(self, keywords: list[str]) -> None:
        for kw in keywords:
            await self._session.execute(
                pg_insert(UserInterest)
                .values(user_id=self._user_id, keyword=kw)
                .on_conflict_do_nothing(constraint="uq_user_keyword")
            )

    async def list(self) -> list[str]:
        rows = await self._session.scalars(
            select(UserInterest.keyword)
            .where(UserInterest.user_id == self._user_id)
            .order_by(UserInterest.keyword)
        )
        return list(rows)

    async def remove(self, keyword: str) -> None:
        # "지웠는가"를 돌려주지 않는다 — 삭제 API가 멱등이라 쓰는 곳이 없다
        # (router의 remove_interest 참고). 쓰지 않는 반환값은 읽는 사람을 헷갈리게 한다.
        await self._session.execute(
            delete(UserInterest).where(
                UserInterest.user_id == self._user_id, UserInterest.keyword == keyword
            )
        )
