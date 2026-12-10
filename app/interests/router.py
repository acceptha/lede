"""관심사 등록/조회 API (Swagger UI = 관리자 콘솔, DESIGN §3-3).

키워드 정규화(DESIGN §5 적용 정책 1)는 등록에서는 스키마(app/interests/schema.py)가 한다 —
핸들러에 닿은 키워드는 이미 정규화돼 있어 점수 함수와 같은 키워드 공간에 놓인다.
삭제는 같은 정규화 함수(app/keywords.py)로 경로 인자를 "지울 형태들"로 편다.
repo는 Depends로 주입 → 테스트는 FakeRepo로 오버라이드(DB 없이 검증).

트랜잭션은 router가 소유한다(repo는 commit하지 않는다) — dead-letter router와 같은 규칙.
"""

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.db.session import get_session
from app.interests.repository import (
    InterestRepository,
    SqlInterestRepository,
    find_seed_user_id,
)
from app.interests.schema import InterestCreate, InterestList
from app.keywords import stored_forms

router = APIRouter(prefix="/interests", tags=["interests"])


async def get_seed_user_id(
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> int:
    """이 요청이 다루는 유저의 id — MVP는 seed 유저 1명 (DESIGN §3-2).

    요청당 한 번만 조회한다(FastAPI가 한 요청 안에서 의존성 결과를 재사용).
    설정을 Depends로 받으므로 테스트는 dependency_overrides로 바꿔 끼울 수 있다.
    인증이 생기는 V2에서는 이 의존성만 "로그인한 유저의 id"로 바꾸면 된다.
    """
    return await find_seed_user_id(session, settings.seed_user_email)


def get_interest_repo(
    session: AsyncSession = Depends(get_session),
    user_id: int = Depends(get_seed_user_id),
) -> InterestRepository:
    return SqlInterestRepository(session, user_id)


@router.post("", response_model=InterestList)
async def register_interests(
    body: InterestCreate,
    repo: InterestRepository = Depends(get_interest_repo),
    session: AsyncSession = Depends(get_session),
) -> InterestList:
    await repo.add(body.keywords)
    # repo가 받은 세션과 같은 객체다(한 요청 안에서 get_session 결과는 하나).
    await session.commit()
    return InterestList(keywords=await repo.list())


@router.get("", response_model=InterestList)
async def list_interests(
    repo: InterestRepository = Depends(get_interest_repo),
) -> InterestList:
    return InterestList(keywords=await repo.list())


# `{keyword:path}` — 기본 경로 인자는 `/`에서 끊긴다. `CI/CD`는 등록하면 `ci/cd`로 저장되는데,
# `{keyword}`로는 `/interests/ci/cd`도 `/interests/ci%2Fcd`도(서버가 라우팅 전에 `%2F`를
# 푼다) 이 라우트에 닿지 못해 404였다 — 등록은 되는데 지울 수 없는 키워드가 생긴다.
# path 변환기는 남은 경로 전체를 받는다. 이 라우터에 `/interests/` 아래 다른 경로가
# 없어서 가로챌 라우트도 없다(생기면 이 라우트보다 먼저 등록해야 한다).
@router.delete("/{keyword:path}", response_model=InterestList)
async def remove_interest(
    keyword: str,
    repo: InterestRepository = Depends(get_interest_repo),
    session: AsyncSession = Depends(get_session),
) -> InterestList:
    """키워드를 지우고 남은 목록을 돌려준다. 없는 키워드여도 200이다(멱등).

    dead-letter DELETE(404/204)와 다른 것은 의도다. 관심사는 "집합"이라 삭제 요청의 뜻이
    "이 키워드가 없는 상태로 만들어라"이고, 이미 없어도 그 상태는 달성돼 있다. 반면
    dead-letter는 id로 특정한 "한 행"을 푸는 조작이라, 없는 id는 호출자의 착오일 가능성이
    커서 404로 알린다.

    경로 인자에도 등록과 같은 정규화가 걸린다(`Go` → `go`, `도커` → `docker`). 거기에 더해
    옛 규칙으로 저장된 형태도 함께 지운다(stored_forms) — 정규화 규칙이 바뀌기 전에 저장된
    행은 canonical만 찾아서는 지울 수 없기 때문이다. 대부분의 키워드는 형태가 하나라
    DELETE도 한 번이다. 빈 값(공백뿐인 경로)은 형태가 0개 — 지울 게 없을 뿐 오류는 아니다.
    """
    for form in stored_forms(keyword):
        await repo.remove(form)
    await session.commit()
    return InterestList(keywords=await repo.list())
