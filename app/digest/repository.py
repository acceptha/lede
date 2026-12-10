"""다이제스트 후보 조회·저장·발송 상태 — idempotency를 DB로 보장 (DESIGN §5).

- select_*_candidates: 요약이 있고, 아직 어떤 다이제스트에도 안 담겼고, 후보 기간 안의 글
- get_by_date: 그날 다이제스트 존재 여부 ((user_id, digest_date) UNIQUE)
- mark_sent: pending → sent 전이. 이미 sent면 다시 안 보낸다

후보 조회는 Content.id 순으로 돌려준다. ORDER BY가 없으면 Postgres는 순서를 약속하지
않는다 — 선정 쪽이 동점까지 정렬하긴 하지만(app/scoring/service.py ranking_key),
같은 DB 상태에서 같은 목록이 나와야 로그·디버깅·테스트가 재현된다.
"""

from datetime import date, datetime
from typing import cast

from sqlalchemy import ColumnElement, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Content, Digest, DigestItem, Summary, User, UserInterest
from app.digest.service import DigestItemView
from app.scoring.service import Candidate, EmbeddedCandidate, Selection


def _is_candidate(since: datetime) -> ColumnElement[bool]:
    """후보 조건: 미수록 + 후보 기간 안. 발행일이 없으면 수집 시각으로 판정한다.

    기간을 두지 않으면 한 번 안 뽑힌 글이 영원히 후보로 남아, 몇 달 전 글이 오늘
    다이제스트에 들어갈 수 있고 후보 수도 끝없이 늘어난다.
    """
    already = select(DigestItem.content_id)
    return Content.id.not_in(already) & (
        func.coalesce(Content.published_at, Content.collected_at) >= since
    )


class DigestRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_user_by_email(self, *, email: str) -> User | None:
        return await self._session.scalar(select(User).where(User.email == email))

    async def get_interest_keywords(self, *, user_id: int) -> set[str]:
        rows = await self._session.scalars(
            select(UserInterest.keyword).where(UserInterest.user_id == user_id)
        )
        return set(rows)

    async def select_keyword_candidates(self, *, since: datetime) -> list[Candidate]:
        """Jaccard 전략용 후보 (content_id, keywords, published_at)."""
        stmt = (
            select(Content.id, Summary.keywords, Content.published_at)
            .join(Summary, Summary.content_id == Content.id)
            .where(_is_candidate(since))
            .order_by(Content.id)
        )
        rows = (await self._session.execute(stmt)).all()
        return [
            Candidate(content_id=cid, keywords=kw or [], published_at=pa) for cid, kw, pa in rows
        ]

    async def select_embedded_candidates(self, *, since: datetime) -> list[EmbeddedCandidate]:
        """코사인 전략용 후보 (content_id, embedding, published_at) — 임베딩이 있는 글만.

        "임베딩이 있는"은 SQL의 IS NOT NULL 한 곳에서만 거른다. 파이썬에서 한 번 더 거르면
        조건이 두 군데가 되어, 한쪽만 고쳐도 테스트가 통과한다.
        """
        stmt = (
            select(Content.id, Summary.embedding, Content.published_at)
            .join(Summary, Summary.content_id == Content.id)
            .where(_is_candidate(since))
            .where(Summary.embedding.is_not(None))
            .order_by(Content.id)
        )
        rows = (await self._session.execute(stmt)).all()
        # cast는 거르는 것이 아니라 타입만 좁힌다 — 컬럼은 NULL 허용이라 타입이 Optional인데,
        # 위 WHERE가 NULL 행을 이미 뺐다는 사실을 mypy는 모른다.
        # list(...)로 한 번 더 복사하지 않는다 — pgvector의 결과 처리기가 이미 행마다 새
        # list[float]를 만들어 준다. 복사는 후보당 8.3 KB를 한 번 더 쓰는 일이었다(실측).
        return [
            EmbeddedCandidate(content_id=cid, embedding=cast(list[float], emb), published_at=pa)
            for cid, emb, pa in rows
        ]

    async def get_by_date(self, *, user_id: int, digest_date: date) -> Digest | None:
        return await self._session.scalar(
            select(Digest).where(Digest.user_id == user_id, Digest.digest_date == digest_date)
        )

    async def create(self, *, user_id: int, digest_date: date) -> Digest:
        digest = Digest(user_id=user_id, digest_date=digest_date, status="pending")
        self._session.add(digest)
        await self._session.flush()  # digest.id 확보
        return digest

    async def add_items(self, *, digest_id: int, selections: list[Selection]) -> None:
        """선정 순서대로 담는다. score는 선정 당시 점수 스냅샷으로 남는다.

        순서가 곧 메일에 실리는 순서다(load_item_views가 DigestItem.id 순으로 읽는다).
        """
        for selection in selections:
            self._session.add(
                DigestItem(
                    digest_id=digest_id, content_id=selection.content_id, score=selection.score
                )
            )

    async def load_item_views(self, *, digest_id: int) -> list[DigestItemView]:
        stmt = (
            select(
                Content.title,
                Summary.summary,
                Summary.reading_time,
                Content.original_url,
            )
            .join(DigestItem, DigestItem.content_id == Content.id)
            .join(Summary, Summary.content_id == Content.id)
            .where(DigestItem.digest_id == digest_id)
            .order_by(DigestItem.id)
        )
        rows = (await self._session.execute(stmt)).all()
        return [
            DigestItemView(title=t, summary=s, reading_time=rt or 0, url=u) for t, s, rt, u in rows
        ]

    async def mark_sent(self, *, digest_id: int, sent_at: datetime) -> None:
        await self._session.execute(
            update(Digest).where(Digest.id == digest_id).values(status="sent", sent_at=sent_at)
        )
