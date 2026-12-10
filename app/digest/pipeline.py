"""다이제스트 빌드 + 발송 — idempotent (DESIGN §5).

재실행 안전성의 근거:
- 그날 다이제스트가 이미 있으면 다시 고르지 않고 그 다이제스트를 이어서 처리한다.
- status가 sent면 발송하지 않는다.
- 발송이 실패하면 빌드분(다이제스트·항목)을 커밋해 두고 EmailError를 그대로 올린다.
  재시도는 같은 항목으로 발송만 다시 한다(재시도 사이에 선정 결과가 바뀌지 않음).
- 임베딩 전략에서 관심사 임베딩이 실패하면 EmbeddingError가 그대로 올라간다. 아직 아무것도
  만들지 않은 시점이라 남는 것이 없고, 재시도는 선정부터 다시 한다.

알려진 구멍: sender.send() 성공과 mark_sent 커밋 사이에 프로세스가 죽으면 재발송된다
(at-least-once). DESIGN §8 참고.
"""

from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from app.digest.repository import DigestRepository
from app.digest.service import render_email
from app.email.sender import EmailError, EmailSender
from app.embedding.provider import EmbeddingProvider
from app.scoring.strategy import Strategy, select_digest_items

# 다이제스트 잡이 끝날 수 있는 네 가지 상태. 문자열을 그대로 쓰면 오타가 조용히
# 새 상태가 된다 — Literal로 두면 mypy가 잡는다.
DigestStatus = Literal["no_seed_user", "skipped_no_items", "already_sent", "sent"]


@dataclass(frozen=True, slots=True)
class DigestResult:
    status: DigestStatus
    digest_id: int | None = None  # 다이제스트가 있는 상태(already_sent·sent)에서만
    items: int | None = None  # 실제로 발송한 경우(sent)에만

    def as_dict(self) -> dict:
        """잡 결과·로그용. 해당 없는 필드(None)는 키 자체를 뺀다."""
        return {key: value for key, value in asdict(self).items() if value is not None}


async def build_and_send(
    session: AsyncSession,
    *,
    sender: EmailSender,
    user_email: str,
    digest_date: date,
    now: datetime,
    strategy: Strategy,
    top_n: int,
    candidate_days: int,
    embedding_provider: EmbeddingProvider | None = None,
) -> DigestResult:
    """user_email 유저의 digest_date 다이제스트를 만들고 발송한다.

    매칭 0건(관심사 미등록 포함)이면 다이제스트를 만들지 않는다 (DESIGN §5 적용 정책 2).
    발송 실패는 EmailError, 관심사 임베딩 실패는 EmbeddingError로 올린다 — 재시도 여부는
    호출부(잡)가 정한다.

    strategy·top_n·candidate_days에 기본값을 두지 않는다. 값의 출처는 설정(app/config.py)
    하나여야 한다 — 여기에도 기본값이 있으면 호출부가 인자를 빠뜨려도 조용히 돌아간다.
    """
    repo = DigestRepository(session)
    user = await repo.get_user_by_email(email=user_email)
    if user is None:
        return DigestResult(status="no_seed_user")

    digest = await repo.get_by_date(user_id=user.id, digest_date=digest_date)
    if digest is None:
        selections = await select_digest_items(
            strategy=strategy,
            interests=await repo.get_interest_keywords(user_id=user.id),
            source=repo,
            embedding_provider=embedding_provider,
            top_n=top_n,
            since=now - timedelta(days=candidate_days),
        )
        if not selections:
            await session.commit()
            return DigestResult(status="skipped_no_items")
        digest = await repo.create(user_id=user.id, digest_date=digest_date)
        await repo.add_items(digest_id=digest.id, selections=selections)

    if digest.status == "sent":
        await session.commit()
        return DigestResult(status="already_sent", digest_id=digest.id)

    views = await repo.load_item_views(digest_id=digest.id)
    subject, text, html = render_email(digest_date=digest_date, items=views)
    try:
        await sender.send(to=user.email, subject=subject, text=text, html=html)
    except EmailError:
        await session.commit()  # 빌드분 보존 → 재시도는 같은 항목으로 발송만
        raise

    await repo.mark_sent(digest_id=digest.id, sent_at=now)
    await session.commit()
    return DigestResult(status="sent", digest_id=digest.id, items=len(views))
