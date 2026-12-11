"""전체 소스 수집 — 소스 단위로 실패를 격리하고 재시도한다 (DESIGN §5).

재시도는 소스마다 따로 한다. 한 소스가 죽었다고 잡 전체를 다시 돌리면
(1) 멀쩡한 소스까지 다시 긁고 (2) 뒤 단계(요약·발송)가 그만큼 밀리며
(3) 잡의 재시도 횟수를 수집이 다 써버려 요약 쪽 429 재시도 여유가 사라진다.
RSS는 피드마다 호스트가 달라 herd가 없으므로 결정론적 백오프(jitter 없음)를 쓴다.

소스마다 로그를 한 줄 남긴다(성공은 collect_source_done, 실패는 collect_source_failed·
collect_source_store_failed). 실행 결과(CollectSummary)는 합계뿐이라, 줄이 없으면 "어느
소스가 몇 건을 냈는가"와 "재시도 끝에 겨우 성공한 소스"가 어디에도 남지 않는다.
로그에는 피드 URL을 그대로 싣지 않는다(redact_urls).
"""

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass

from sqlalchemy.exc import DBAPIError, InterfaceError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from app.collect.repository import SqlContentSink, list_source_feeds
from app.collect.rss import FeedFetchError, FeedTooLargeError, FeedUrlError
from app.collect.service import FetchFn, collect_source
from app.retry import deterministic_backoff

logger = logging.getLogger("lede.collect")

SleepFn = Callable[[float], Awaitable[None]]

# 로그에서 지울 부분: (1) URL의 `user:password@`, (2) `?` 또는 `#`부터 URL이 끝날 때까지.
# 비공개 피드는 접근 토큰을 쿼리(`?token=…`)나 userinfo에 싣는 경우가 흔하다. 로그는 DB보다
# 넓게 퍼진다(파일, 수집기, 붙여 넣은 이슈) — 어느 피드인지는 source_id와 경로로 충분하다.
# URL의 끝은 공백·따옴표·괄호로 본다: 오류 문구 안에 인용된 URL
# (`... for url 'https://…?token=…'`)도 같은 식으로 잡으려는 것이다.
_URL_SECRET_RE = re.compile(
    r"""(?P<scheme>https?://)(?:[^/\s'"@]*@)?(?P<rest>[^\s'"<>()?#]*)(?P<secret>[?#][^\s'"<>()]*)?""",
    re.IGNORECASE,
)


def redact_urls(text: str) -> str:
    """text 안의 모든 http(s) URL에서 userinfo·쿼리·fragment를 지운다.

    URL 하나만 넘겨도 되고, URL이 섞인 오류 문구를 넘겨도 된다. 오류 문구까지 거치는 이유:
    수집 오류(FeedFetchError)의 문구는 피드 URL로 시작하고, 그 안에 실린 httpx 오류도
    요청 URL을 인용한다 — url 필드만 가리면 같은 토큰이 error 필드로 그대로 나간다.
    """

    def keep_public_part(match: re.Match[str]) -> str:
        # 쿼리 뒤에 바로 붙은 문장부호(`…?token=abc: 오류`)는 URL이 아니라 문구의 것이다 —
        # 지우면 "https://h/feed 오류"처럼 읽기 어려워지므로 돌려놓는다.
        secret = match.group("secret") or ""
        trailing = secret[len(secret.rstrip(":,.;")) :]
        return match.group("scheme") + match.group("rest") + trailing

    return _URL_SECRET_RE.sub(keep_public_part, text)


@dataclass(frozen=True, slots=True)
class CollectSummary:
    """한 번의 수집 실행 결과. 소스별 결과(CollectResult)를 합친 것."""

    sources: int  # 수집에 성공한 소스 수
    new: int  # 새로 저장된 글 수
    duplicate: int  # 본문 해시 또는 URL 중복으로 건너뛴 글 수
    failed: int  # 실패한 소스 수 (max_tries번 시도하고도 못 가져옴, 또는 저장을 DB가 거부)

    def as_dict(self) -> dict:
        return asdict(self)


def _is_not_about_this_source(exc: DBAPIError) -> bool:
    """이 DB 오류가 소스의 데이터 탓이 아닌가 — 그렇다면 격리하지 않고 올려 보낸다.

    - 커넥션이 끊겼다(connection_invalidated): 남은 소스도 전부 같은 이유로 실패한다.
      소스마다 타임아웃을 기다리며 "실패"로 세지 말고 수집을 멈춘다.
    - ProgrammingError(없는 테이블·컬럼, SQL 문법)·InterfaceError(드라이버를 잘못 씀):
      코드나 스키마의 오류다. 조용히 "소스 실패"로 집계하면 버그가 가려진다.
    """
    return exc.connection_invalidated or isinstance(exc, ProgrammingError | InterfaceError)


async def collect_all_sources(
    session: AsyncSession,
    *,
    fetch: FetchFn,
    max_tries: int,
    sleep: SleepFn = asyncio.sleep,
) -> CollectSummary:
    """등록된 모든 소스를 id 순으로 수집한다. 소스 하나가 끝날 때마다 커밋한다.

    max_tries는 호출부가 설정(collect_max_tries)에서 꺼내 넘긴다 — 여기에 기본값을 두면
    설정과 값이 두 곳에 생긴다. sleep은 테스트에서 대기 없이 백오프 값을 검증하려고 주입받는다.
    """
    succeeded = new = duplicate = failed = 0
    feeds = await list_source_feeds(session)
    await session.commit()  # 읽기 트랜잭션을 닫는다 — 네트워크 대기 동안 열어두지 않음

    sink = SqlContentSink(session)
    for feed in feeds:
        started = time.perf_counter()
        for attempt in range(1, max_tries + 1):
            try:
                result = await collect_source(
                    source_id=feed.source_id, feed_url=feed.feed_url, fetch=fetch, sink=sink
                )
            except FeedFetchError as exc:
                # 크기 상한 초과는 다시 받아도 같은 크기다 — 백오프를 기다리지 않고 바로 포기한다.
                # 잘못된 피드 URL도 마찬가지다 — 다시 해도 같은 URL이다.
                if attempt < max_tries and not isinstance(exc, FeedTooLargeError | FeedUrlError):
                    await sleep(deterministic_backoff(attempt))
                    continue
                failed += 1
                logger.warning(
                    "collect_source_failed",
                    extra={
                        "event": "collect_source_failed",
                        "source_id": feed.source_id,
                        "url": redact_urls(feed.feed_url),
                        "attempts": attempt,
                        "duration_ms": _elapsed_ms(started),
                        "error": redact_urls(str(exc)),
                    },
                )
                break
            except DBAPIError as exc:
                # 이 소스의 글을 저장하다 DB가 거부한 경우(넣을 수 없는 값 등). 한 소스의
                # 데이터 때문에 뒤 소스 수집과 그날의 요약까지 잃지 않도록 여기서 격리한다.
                # 같은 데이터는 다시 넣어도 같은 오류라 재시도하지 않는다.
                if _is_not_about_this_source(exc):
                    raise
                # 실패한 트랜잭션을 걷어내야 다음 소스가 이 세션을 쓸 수 있다. 이 소스가
                # 그 전에 넣은 글도 함께 사라진다 — 소스는 통째로 저장되거나 통째로 실패한다.
                # 롤백마저 실패하면(커넥션이 죽은 것) 그 예외가 그대로 올라간다.
                await session.rollback()
                failed += 1
                logger.error(
                    "collect_source_store_failed",
                    extra={
                        "event": "collect_source_store_failed",
                        "source_id": feed.source_id,
                        "url": redact_urls(feed.feed_url),
                        "attempts": attempt,
                        "duration_ms": _elapsed_ms(started),
                        # 원인만 남긴다 — str(exc)에는 INSERT 문과 본문 전체가 실려 온다
                        "error": repr(exc.orig),
                    },
                )
                break
            # 소스 단위 커밋 → 뒤 소스에서 문제가 나도 앞 소스의 수집분은 남는다
            await session.commit()
            succeeded += 1
            new += result.new
            duplicate += result.duplicate
            # 성공한 소스도 한 줄 남긴다. attempts > 1이면 재시도 끝에 성공한 것이다 —
            # 이 줄이 없으면 매일 두 번씩 실패하다 성공하는 피드가 멀쩡해 보인다.
            # duration_ms는 첫 시도부터 커밋까지이고 재시도 사이의 백오프 대기를 포함한다.
            logger.info(
                "collect_source_done",
                extra={
                    "event": "collect_source_done",
                    "source_id": feed.source_id,
                    "url": redact_urls(feed.feed_url),
                    "fetched": result.fetched,
                    "new": result.new,
                    "duplicate": result.duplicate,
                    "attempts": attempt,
                    "duration_ms": _elapsed_ms(started),
                },
            )
            break
    return CollectSummary(sources=succeeded, new=new, duplicate=duplicate, failed=failed)


def _elapsed_ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)
