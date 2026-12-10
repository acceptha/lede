"""seed 소스 등록 — 본문 전문(full-text) RSS를 주는 소스만.

채택 기준: 요약 파이프라인은 본문 전문이 있어야 의미가 있으므로, content:encoded 등
실제 본문이 담긴 피드만 등록한다. 보류/제외 사유는 DESIGN §11 소스 표 참조.
실행: `python -m app.seed` (DATABASE_URL은 env로 주입).
"""

import asyncio

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.models import Source, User
from app.db.session import SessionFactory, dispose_engine

SEED_SOURCES: list[dict[str, str]] = [
    {
        "source_name": "어피티",
        "source_url": "https://uppity.co.kr/feed",
        "source_type": "rss",
    },
    {
        "source_name": "토스 기술블로그",
        "source_url": "https://toss.tech/rss.xml",
        "source_type": "rss",
    },
    {
        "source_name": "네이버 D2",
        "source_url": "https://d2.naver.com/d2.atom",
        "source_type": "rss",
    },
]


async def ensure_seed_sources(session: AsyncSession) -> int:
    """소스를 source_url 기준으로 idempotent하게 보장. 새로 추가한 개수 반환.

    "있는지 조회 → 없으면 삽입"으로 하지 않는 이유: 조회와 삽입 사이에 다른 실행이
    끼어들면 둘 다 "없다"고 보고 둘 다 넣는다. 중복 판정을 DB의 UNIQUE 제약
    (uq_sources_source_url)에 맡기고 충돌은 건너뛰면 몇 번을, 동시에 실행해도 한 행이다.
    다른 테이블(contents, user_interests, dead_letters)과 같은 방식이다.
    """
    stmt = (
        pg_insert(Source)
        .values(SEED_SOURCES)
        .on_conflict_do_nothing(constraint="uq_sources_source_url")
        # 실제로 들어간 행만 돌아온다 — 충돌해서 건너뛴 행은 RETURNING에 없다
        .returning(Source.id)
    )
    added = len((await session.scalars(stmt)).all())
    await session.commit()
    return added


async def ensure_seed_user(session: AsyncSession) -> bool:
    """0단계 단일 유저(내 메일)를 email 기준으로 idempotent하게 보장. 새로 추가 시 True."""
    stmt = (
        pg_insert(User)
        .values(email=get_settings().seed_user_email, nickname="seed")
        # users.email의 유일성은 이름 붙은 제약이 아니라 유니크 인덱스(ix_users_email)라
        # 제약 이름 대신 컬럼으로 충돌 대상을 가리킨다.
        .on_conflict_do_nothing(index_elements=[User.email])
        .returning(User.id)
    )
    added = (await session.scalar(stmt)) is not None
    await session.commit()
    return added


async def _main() -> None:
    try:
        async with SessionFactory() as session:
            added_sources = await ensure_seed_sources(session)
            added_user = await ensure_seed_user(session)
    finally:
        # 한 번 돌고 끝나는 스크립트라 풀의 연결을 직접 닫는다. 닫지 않으면 이벤트 루프가
        # 먼저 닫힌 뒤 asyncpg 연결이 정리되면서 경고가 난다.
        await dispose_engine()
    print(f"seed ensured (sources added: {added_sources}, user added: {int(added_user)})")


if __name__ == "__main__":
    asyncio.run(_main())
