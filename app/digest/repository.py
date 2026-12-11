"""다이제스트 후보 조회·저장·발송 상태 — idempotency를 DB로 보장 (DESIGN §5).

- select_*_candidates: 요약이 있고, 아직 어떤 다이제스트에도 안 담겼고, 후보 기간 안의 글
- lock_user: 유저별 트랜잭션 락. 다이제스트 작업(선정·발송)을 유저 단위로 한 줄로 세운다.
  기다리는 시간에 상한이 있고, 넘으면 False를 돌려준다
- get_by_date: 그날 다이제스트 존재 여부 ((user_id, digest_date) UNIQUE)
- list_pending_dates: 발송하지 못하고 남은 이전 날짜의 다이제스트
- mark_sent: pending → sent 전이(조건부 UPDATE). 이미 sent면 바꾸지 않고 False
- delete: 항목이 모두 사라진 다이제스트를 지운다 (빈 메일을 보내지 않으려는 것)

후보 조회는 Content.id 순으로 돌려준다. ORDER BY가 없으면 Postgres는 순서를 약속하지
않는다 — 선정 쪽이 동점까지 정렬하긴 하지만(app/scoring/service.py ranking_key),
같은 DB 상태에서 같은 목록이 나와야 로그·디버깅·테스트가 재현된다.
"""

import asyncio
from datetime import date, datetime
from typing import cast

from sqlalchemy import ColumnElement, CursorResult, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Content, Digest, DigestItem, Summary, User, UserInterest
from app.digest.service import DigestItemView
from app.scoring.service import Candidate, EmbeddedCandidate, Selection

# 다이제스트 락의 네임스페이스("dgst"의 ASCII). pg_advisory_xact_lock(int4, int4)의 첫 인자로
# 쓴다 — 두 번째 인자가 user_id다. advisory lock은 DB 전체에서 숫자만으로 구분되므로,
# 다른 용도의 락과 겹치지 않게 용도마다 고정된 네임스페이스를 둔다.
_DIGEST_LOCK_NAMESPACE = 0x64677374

# 락을 다시 시도하는 간격(초). 락은 다른 실행의 발송이 끝날 때 풀리고 그 발송이 초 단위라,
# 0.25초면 풀린 뒤 늦어도 그만큼 뒤에 잡는다. 시도 한 번은 왕복 1회(ms 미만)여서 대기
# 상한(기본 60초)을 다 써도 240회다.
_LOCK_POLL_SECONDS = 0.25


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

    async def lock_user(self, *, user_id: int, timeout: float) -> bool:
        """이 유저의 다이제스트 작업 락을 잡는다. timeout초 안에 못 잡으면 False.

        트랜잭션 범위 락(pg_try_advisory_xact_lock)이라 커밋·롤백·연결 종료 때 저절로 풀린다 —
        프로세스가 죽어도 락이 남지 않고, 풀어 주는 코드를 빠뜨릴 수도 없다. 대신 커밋하면
        풀리므로, 커밋 뒤에 작업을 이어 가려면 다시 잡아야 한다.

        기다리는 문(pg_advisory_xact_lock) 대신 try를 되풀이하는 이유:
        - 기다리는 문에는 끝이 없다. 락을 쥔 실행이 멈추면 잡 타임아웃(1,800초)까지 기다린다.
        - 그 문에 SET LOCAL lock_timeout을 거는 방법도 있지만, 대기 상한(발송 한 번보다 길어야
          한다)이 문 실행 상한(DB_STATEMENT_TIMEOUT_SECONDS, 서버·드라이버 양쪽)보다 길어
          그 둘도 이 문에서만 풀어 줘야 하고, 상한을 넘기면 트랜잭션이 오류 상태가 된다.
        - try는 바로 돌아오는 문이라 어느 상한과도 얽히지 않고, 실패해도 트랜잭션이 멀쩡하다.
        대가는 순서다: 기다리는 쪽이 여럿이면 먼저 온 쪽이 먼저 잡는다는 보장이 없다.
        유저당 하루 한 통이라 기다리는 쪽은 많아야 하나둘이고, 누가 먼저든 결과는 같다
        (락을 잡은 뒤 상태를 다시 읽는다).

        digests 행에 SELECT ... FOR UPDATE를 거는 방식을 쓰지 않은 이유: 행 락은 이미 있는
        행에만 걸린다. (1) 그날 다이제스트가 아직 없을 때 겹친 두 빌드(둘 다 "없음"을 보고
        INSERT → 한쪽이 UNIQUE 위반)와 (2) 날짜가 다른 두 빌드(서로 다른 행이라 락이 겹치지
        않고, 상대의 커밋 전 digest_items를 못 봐 같은 글을 둘 다 고른다)를 막지 못한다.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            acquired = await self._session.scalar(
                select(func.pg_try_advisory_xact_lock(_DIGEST_LOCK_NAMESPACE, user_id))
            )
            if acquired:
                return True
            remaining = deadline - loop.time()
            if remaining <= 0:
                return False
            await asyncio.sleep(min(_LOCK_POLL_SECONDS, remaining))

    async def get_by_date(self, *, user_id: int, digest_date: date) -> Digest | None:
        """그날 다이제스트. 락을 잡은 뒤 "지금 DB의 상태"를 다시 확인하는 데 쓴다.

        populate_existing: 같은 세션이 이 행을 이미 읽었으면 SQLAlchemy는 DB에서 새로 읽은
        값을 버리고 메모리의 객체를 그대로 돌려준다(identity map). 락을 기다리는 동안 다른
        트랜잭션이 sent로 바꿨어도 pending으로 보이게 된다 — 그래서 읽은 값으로 덮어쓴다.
        """
        return await self._session.scalar(
            select(Digest)
            .where(Digest.user_id == user_id, Digest.digest_date == digest_date)
            .execution_options(populate_existing=True)
        )

    async def list_pending_dates(self, *, user_id: int, since: date, before: date) -> list[date]:
        """since 이상 before 미만 날짜 중 아직 pending인 다이제스트의 날짜 (오래된 순)."""
        rows = await self._session.scalars(
            select(Digest.digest_date)
            .where(
                Digest.user_id == user_id,
                Digest.status == "pending",
                Digest.digest_date >= since,
                Digest.digest_date < before,
            )
            .order_by(Digest.digest_date)
        )
        return list(rows)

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

    async def mark_sent(self, *, digest_id: int, sent_at: datetime) -> bool:
        """pending → sent. 바꿨으면 True, 이미 pending이 아니었으면(다른 쪽이 보냄) False.

        WHERE status='pending'이 전이의 실체다. 조건이 없으면 이미 sent인 행의 sent_at을
        덮어써서 "언제 보냈는가"가 나중 값으로 바뀐다.
        """
        result = cast(
            CursorResult,
            await self._session.execute(
                update(Digest)
                .where(Digest.id == digest_id, Digest.status == "pending")
                .values(status="sent", sent_at=sent_at)
            ),
        )
        return result.rowcount == 1

    async def delete(self, *, digest_id: int) -> None:
        """다이제스트 행을 지운다.

        DELETE 문을 바로 보내므로(ORM 삭제는 flush 때까지 미뤄진다) 같은 트랜잭션에서 그 날짜의
        다이제스트를 다시 만들어도 UNIQUE에 걸리지 않는다.
        """
        await self._session.execute(delete(Digest).where(Digest.id == digest_id))
