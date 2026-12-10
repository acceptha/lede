"""다이제스트 빌드 + 발송 — idempotent (DESIGN §5).

재실행 안전성의 근거:
- 그날 다이제스트가 이미 있으면 다시 고르지 않고 그 다이제스트를 이어서 처리한다.
- status가 sent면 발송하지 않는다.
- 발송이 실패하면 빌드분(다이제스트·항목)을 커밋해 두고 EmailError를 그대로 올린다.
  재시도는 같은 항목으로 발송만 다시 한다(재시도 사이에 선정 결과가 바뀌지 않음).

알려진 구멍: sender.send() 성공과 mark_sent 커밋 사이에 프로세스가 죽으면 재발송된다
(at-least-once). DESIGN §8 참고.
"""

from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import User
from app.digest.repository import DigestRepository
from app.digest.service import render_email
from app.email.sender import EmailError, EmailSender
from app.embedding.provider import EmbeddingProvider
from app.scoring.strategy import Strategy, select_digest_items


async def build_and_send(
    session: AsyncSession,
    *,
    sender: EmailSender,
    user_email: str,
    digest_date: date,
    now: datetime,
    strategy: Strategy = "jaccard",
    embedding_provider: EmbeddingProvider | None = None,
    top_n: int = 5,
    candidate_days: int = 7,
) -> dict:
    """user_email 유저의 digest_date 다이제스트를 만들고 발송한다.

    매칭 0건(관심사 미등록 포함)이면 다이제스트를 만들지 않는다 (DESIGN §5 적용 정책 2).
    발송 실패 시 EmailError를 올린다 — 재시도 여부는 호출부(잡)가 정한다.
    """
    user = await session.scalar(select(User).where(User.email == user_email))
    if user is None:
        return {"status": "no_seed_user"}

    repo = DigestRepository(session)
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
            return {"status": "skipped_no_items"}
        digest = await repo.create(user_id=user.id, digest_date=digest_date)
        await repo.add_items(digest_id=digest.id, selections=selections)

    if digest.status == "sent":
        await session.commit()
        return {"status": "already_sent", "digest_id": digest.id}

    views = await repo.load_item_views(digest_id=digest.id)
    subject, text, html = render_email(digest_date=digest_date, items=views)
    try:
        await sender.send(to=user.email, subject=subject, text=text, html=html)
    except EmailError:
        await session.commit()  # 빌드분 보존 → 재시도는 같은 항목으로 발송만
        raise

    await repo.mark_sent(digest_id=digest.id, sent_at=now)
    await session.commit()
    return {"status": "sent", "digest_id": digest.id, "items": len(views)}
