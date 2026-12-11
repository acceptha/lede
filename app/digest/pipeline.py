"""다이제스트 빌드 + 발송 — idempotent (DESIGN §5 "다이제스트 상태와 직렬화").

상태는 둘뿐이다: pending(만들었고 아직 못 보냄) → sent(보냄). 행이 없으면 "아직 안 만듦".

재실행·동시 실행 안전성의 근거:
- 유저별 트랜잭션 락(DigestRepository.lock_user)을 잡은 뒤에만 다이제스트를 읽고, 만들고,
  보낸다. 같은 유저의 다이제스트 작업은 날짜가 달라도 한 번에 하나만 돈다. 락을 잡은
  뒤에 상태를 다시 읽으므로, 기다리는 동안 다른 쪽이 보냈으면 already_sent로 끝난다.
- 그날 다이제스트가 이미 있으면 다시 고르지 않고 그 다이제스트를 이어서 처리한다.
- status가 sent면 발송하지 않는다. sent로 바꾸는 UPDATE는 pending일 때만 적용된다.
- 발송이 실패하면 빌드분(다이제스트·항목)을 커밋해 두고 EmailError를 그대로 올린다.
  재시도는 같은 항목으로 발송만 다시 한다(재시도 사이에 선정 결과가 바뀌지 않음).
- 모든 재시도가 실패해 pending으로 남은 이전 날짜의 다이제스트는 다음 실행이 먼저 다시
  보낸다(최근 candidate_days일 안의 것만). 그 항목들은 "이미 수록됨"으로 후보에서 빠져
  있으므로, 다시 보내지 않으면 어느 메일에도 실리지 않는다.
- 항목이 모두 사라진 pending 다이제스트(글이 삭제돼 CASCADE)는 보내지 않고 지운다.
- 임베딩 전략에서 관심사 임베딩이 실패하면 EmbeddingError가 그대로 올라간다. 아직 아무것도
  만들지 않은 시점이라 남는 것이 없고, 재시도는 선정부터 다시 한다.

- 락을 lock_timeout_seconds 안에 잡지 못하면 DigestLockTimeoutError를 올린다. 그때까지
  이 실행이 바꾼 것은 없다(밀린 것을 이미 보냈다면 그것은 커밋돼 있다). 잡은 발송 실패와
  같은 결정론적 백오프로 재시도하고, 그동안 앞선 실행이 보냈으면 already_sent로 끝난다.

락과 발송: 락은 sender.send()가 도는 동안에도 잡혀 있다(그래야 "확인 → 발송 → sent 기록"
사이에 다른 실행이 끼어들지 못한다). 그 대가로 발송이 걸리는 시간만큼 트랜잭션과 DB 연결
하나가 열린 채로 있고, 같은 유저의 다른 다이제스트 잡은 그동안 락에서 기다린다. 하루 한 통
(유저당)이라 감당할 만하지만, 실제 sender(SES)는 반드시 타임아웃을 가져야 한다 — 응답 없는
발송이 락을 잡고 있으면 뒤의 잡은 락 대기 상한(DIGEST_LOCK_TIMEOUT_SECONDS)마다 포기하고
재시도하다가 실패로 끝난다. 락을 쥔 쪽 자신은 잡 타임아웃에서 연결이 닫히며 락이 풀린다.

알려진 구멍: sender.send() 성공과 mark_sent 커밋 사이에 프로세스가 죽으면 재발송된다
(at-least-once). 락은 "두 실행이 겹치는 것"을 막을 뿐 이 구간은 막지 못한다. DESIGN §8 참고.
"""

import logging
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Digest
from app.digest.repository import DigestRepository
from app.digest.service import DigestItemView, render_email
from app.email.sender import EmailError, EmailSender
from app.embedding.provider import EmbeddingProvider
from app.scoring.strategy import Strategy, select_digest_items

logger = logging.getLogger("lede.digest")

# 다이제스트 잡이 끝날 수 있는 네 가지 상태. 문자열을 그대로 쓰면 오타가 조용히
# 새 상태가 된다 — Literal로 두면 mypy가 잡는다.
# (digests.status 컬럼의 값 pending·sent와는 다른 것이다 — 이쪽은 "이번 실행의 결과".)
DigestStatus = Literal["no_seed_user", "skipped_no_items", "already_sent", "sent"]


class DigestLockTimeoutError(Exception):
    """유저별 다이제스트 락을 상한 안에 잡지 못했다 — 다른 실행이 아직 만들거나 보내는 중이다.

    "지금은 못 하지만 다시 하면 될 일"이다. 잡(app/worker.py build_and_send_digest)이
    결정론적 백오프로 재시도하고, 마지막 시도에서도 못 잡으면 이 이름으로 실패가 남는다.
    발송이 실패한 것은 아니므로 EmailError와 별개의 유형이다 — 잡이 둘을 함께 잡는다.
    """


@dataclass(frozen=True, slots=True)
class DigestResult:
    status: DigestStatus
    digest_id: int | None = None  # 다이제스트가 있는 상태(already_sent·sent)에서만
    items: int | None = None  # 실제로 발송한 경우(sent)에만
    # 이번 실행이 다시 보낸 이전 날짜 다이제스트의 수. 없으면(대부분의 날) 키 자체가 빠진다.
    resent: int | None = None

    def as_dict(self) -> dict:
        """잡 결과·로그용. 해당 없는 필드(None)는 키 자체를 뺀다."""
        return {key: value for key, value in asdict(self).items() if value is not None}


def candidate_window_start(*, digest_date: date, candidate_days: int, timezone: str) -> datetime:
    """후보 기간의 시작 시각: digest_date의 candidate_days일 전 0시(스케줄 타임존).

    실행 시각이 아니라 digest_date에서 계산한다. 실행 시각 기준이면 지난 날짜를 수동으로
    다시 돌릴 때 "그 날짜의 다이제스트"가 "오늘 기준 최근 N일"로 만들어지고, 같은 날짜라도
    몇 시에 돌렸는지에 따라 후보가 달라진다. 날짜에서 계산하면 재시도가 몇 시간 뒤에 돌아도
    시작 시각이 같다.

    상한(끝 시각)은 두지 않는다. 지난 날짜를 다시 돌리면 그 날짜 뒤에 발행된 미수록 글도
    후보에 든다 — 상한을 두면 발행 시각이 미래로 잘못 찍힌 피드의 글이 조용히 밀리고,
    평소 실행에서는 얻는 것이 없다(DESIGN §5 적용 정책 4).
    """
    start_day = digest_date - timedelta(days=candidate_days)
    return datetime.combine(start_day, time.min, tzinfo=ZoneInfo(timezone))


async def build_and_send(
    session: AsyncSession,
    *,
    sender: EmailSender,
    user_email: str,
    digest_date: date,
    clock: Callable[[], datetime],
    timezone: str,
    strategy: Strategy,
    top_n: int,
    candidate_days: int,
    embedding_provider: EmbeddingProvider | None = None,
    lock_timeout_seconds: float,
) -> DigestResult:
    """user_email 유저의 digest_date 다이제스트를 만들고 발송한다.

    그 전에, 발송하지 못하고 남은 이전 날짜의 다이제스트가 있으면 오래된 것부터 다시 보낸다.

    매칭 0건(관심사 미등록 포함)이면 다이제스트를 만들지 않는다 (DESIGN §5 적용 정책 2).
    발송 실패는 EmailError, 관심사 임베딩 실패는 EmbeddingError로 올린다 — 재시도 여부는
    호출부(잡)가 정한다.

    clock은 "지금"을 돌려주는 함수다. 시각 값이 아니라 함수로 받는 이유: sent_at은 발송이
    끝난 뒤의 시각이어야 하는데, 호출 전에 잰 값을 받으면 발송에 걸린 시간만큼 이르게 찍힌다.

    strategy·top_n·candidate_days·timezone에 기본값을 두지 않는다. 값의 출처는 설정
    (app/config.py) 하나여야 한다 — 여기에도 기본값이 있으면 호출부가 인자를 빠뜨려도
    조용히 돌아간다.

    락을 상한 안에 잡지 못하면 DigestLockTimeoutError(모듈 docstring).
    """
    repo = DigestRepository(session)
    user = await repo.get_user_by_email(email=user_email)
    if user is None:
        return DigestResult(status="no_seed_user")
    user_id, to = user.id, user.email

    # --- 1. 밀린 다이제스트: 이전 날짜의 pending을 먼저 다시 보낸다 -------------------
    # 범위를 candidate_days로 묶는 이유: 그보다 오래된 다이제스트의 글은 사실상 후보 기간
    # 밖이라 새 다이제스트에 실릴 일도 없고, 몇 주 전 날짜의 메일이 갑자기 도착하는 것은
    # 받는 사람에게 의미가 없다. 범위 밖의 pending은 그대로 남는다("보내지 못했다"는 기록).
    #
    # 이 목록은 락 없이 읽은 것이라 "후보"일 뿐이다. 날짜마다 락을 잡고 상태를 다시 읽는다.
    # 날짜마다 커밋하는 이유: 보낸 것은 바로 sent로 남겨야, 뒤의 발송이 실패해 재시도될 때
    # 앞의 것을 다시 보내지 않는다. 커밋하면 락이 풀리므로 다음 날짜에서 다시 잡는다.
    resent = 0
    leftover_dates = await repo.list_pending_dates(
        user_id=user_id, since=digest_date - timedelta(days=candidate_days), before=digest_date
    )
    for leftover_date in leftover_dates:
        await _lock_or_raise(session, repo, user_id=user_id, timeout=lock_timeout_seconds)
        leftover = await repo.get_by_date(user_id=user_id, digest_date=leftover_date)
        views = await _pending_views(repo, leftover)
        if leftover is None or not views:
            await session.commit()  # 그새 다른 실행이 보냈거나, 빈 다이제스트라 지웠다
            continue
        outcome = await _send_and_mark(
            session, repo, sender=sender, to=to, digest=leftover, views=views, clock=clock
        )
        if outcome.status == "sent":
            resent += 1
            logger.info(
                "digest_resent",
                extra={"event": "digest_resent", "digest_date": leftover_date.isoformat()},
            )

    # --- 2. digest_date의 다이제스트 -------------------------------------------------
    await _lock_or_raise(session, repo, user_id=user_id, timeout=lock_timeout_seconds)
    # 락을 잡은 뒤에 읽는다. 락 전에 읽은 상태로 판단하면, 기다리는 동안 다른 실행이 만든
    # 다이제스트를 모르고 또 만들거나(UNIQUE 위반) 이미 보낸 것을 또 보낸다.
    digest = await repo.get_by_date(user_id=user_id, digest_date=digest_date)
    if digest is not None and digest.status == "sent":
        await session.commit()
        return _result("already_sent", digest_id=digest.id, resent=resent)

    views = await _pending_views(repo, digest)
    if not views:
        # 다이제스트가 없거나, 있었지만 비어서 방금 지웠다 → 선정부터 한다.
        selections = await select_digest_items(
            strategy=strategy,
            interests=await repo.get_interest_keywords(user_id=user_id),
            source=repo,
            embedding_provider=embedding_provider,
            top_n=top_n,
            since=candidate_window_start(
                digest_date=digest_date, candidate_days=candidate_days, timezone=timezone
            ),
        )
        if not selections:
            await session.commit()
            return _result("skipped_no_items", resent=resent)
        digest = await repo.create(user_id=user_id, digest_date=digest_date)
        await repo.add_items(digest_id=digest.id, selections=selections)
        views = await repo.load_item_views(digest_id=digest.id)

    assert digest is not None  # views가 있으면 그것을 담은 다이제스트가 있다 (mypy용)
    outcome = await _send_and_mark(
        session, repo, sender=sender, to=to, digest=digest, views=views, clock=clock
    )
    return _result(outcome.status, digest_id=outcome.digest_id, items=outcome.items, resent=resent)


async def _lock_or_raise(
    session: AsyncSession, repo: DigestRepository, *, user_id: int, timeout: float
) -> None:
    """유저별 락을 잡는다. timeout초 안에 못 잡으면 DigestLockTimeoutError.

    올리기 전에 롤백한다. 이 시점의 트랜잭션에는 읽기만 있어 잃는 것이 없고(밀린 것을 보낸
    결과는 날짜마다 이미 커밋됐다), 연결을 풀에 바로 돌려준다.
    """
    if await repo.lock_user(user_id=user_id, timeout=timeout):
        return
    await session.rollback()
    logger.warning(
        "digest_lock_timeout",
        extra={"event": "digest_lock_timeout", "user_id": user_id, "waited_seconds": timeout},
    )
    raise DigestLockTimeoutError(
        f"다이제스트 락을 {timeout:g}초 안에 잡지 못했습니다 (user_id={user_id}) — "
        "같은 유저의 다른 다이제스트 실행이 진행 중입니다"
    )


def _result(
    status: DigestStatus,
    *,
    digest_id: int | None = None,
    items: int | None = None,
    resent: int,
) -> DigestResult:
    # resent가 0이면 None으로 — 평소 실행의 결과 모양(키)이 그대로 유지된다.
    return DigestResult(status=status, digest_id=digest_id, items=items, resent=resent or None)


async def _pending_views(repo: DigestRepository, digest: Digest | None) -> list[DigestItemView]:
    """pending 다이제스트의 메일 항목. 보낼 것이 없으면 빈 목록.

    항목이 하나도 없는 pending 다이제스트는 여기서 지운다. 글이 삭제되면 digest_items가
    CASCADE로 함께 사라지는데, 그대로 발송하면 "(0건)" 메일이 나가고 sent로 기록된다.
    지우는 이유(상태를 새로 만들지 않은 이유): 다이제스트의 내용은 digest_items이고, 그것이
    없는 행에는 남길 정보가 없다. 지우면 그 날짜는 "아직 안 만듦"으로 돌아가고, 그 경우는
    이미 있는 경로(선정부터)가 처리한다. 호출부가 커밋한다.
    """
    if digest is None or digest.status != "pending":
        return []
    views = await repo.load_item_views(digest_id=digest.id)
    if not views:
        await repo.delete(digest_id=digest.id)
        logger.warning(
            "digest_empty_deleted",
            extra={
                "event": "digest_empty_deleted",
                "digest_id": digest.id,
                "digest_date": digest.digest_date.isoformat(),
            },
        )
    return views


async def _send_and_mark(
    session: AsyncSession,
    repo: DigestRepository,
    *,
    sender: EmailSender,
    to: str,
    digest: Digest,
    views: list[DigestItemView],
    clock: Callable[[], datetime],
) -> DigestResult:
    """락을 잡은 채로 pending 다이제스트 하나를 보내고 sent로 남긴 뒤 커밋한다(락도 풀린다).

    제목의 날짜는 실행 날짜가 아니라 그 다이제스트의 날짜다 — 밀린 것을 다시 보낼 때도
    "어느 날의 다이제스트인지"가 그대로 보인다.
    """
    subject, text, html = render_email(digest_date=digest.digest_date, items=views)
    try:
        await sender.send(to=to, subject=subject, text=text, html=html)
    except EmailError:
        await session.commit()  # 빌드분 보존 → 재시도는 같은 항목으로 발송만
        raise

    # sent_at은 발송이 돌아온 뒤에 잰다.
    changed = await repo.mark_sent(digest_id=digest.id, sent_at=clock())
    await session.commit()
    if not changed:
        # 락을 잡고 pending임을 확인했으므로 이 코드만으로는 올 수 없는 곳이다. 락을 거치지
        # 않은 변경(수동 UPDATE 등)이 끼어든 경우 — 오류로 올리면 잡이 재시도해 한 번 더
        # 보낼 뿐이라, "이미 보낸 것"으로 끝낸다.
        return DigestResult(status="already_sent", digest_id=digest.id)
    return DigestResult(status="sent", digest_id=digest.id, items=len(views))
