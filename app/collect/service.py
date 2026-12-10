"""한 소스 수집 — fetch와 sink를 주입받아 네트워크·DB로부터 분리.

LLM provider 주입과 같은 철학(DESIGN §3-5): 수집 로직은 인터페이스만 알고,
테스트는 가짜 fetch + 가짜 sink로 비용·부작용 0으로 검증한다.

저장 전에 "이미 있는 글"을 피드당 조회 한 번으로 걸러 낸다. 피드는 매일 거의 같은 글을
다시 싣는데, 전부 INSERT ... ON CONFLICT DO NOTHING으로 보내면 저장되지 않을 본문을 매번
DB로 실어 보낸다. 실측(피드 3개 × 20건, 본문 8,500자, 전부 이미 있는 글 — Windows Docker
포트 포워딩이라 절대 시간은 환경에 따라 다르다): INSERT 60개·본문 약 1.3 MB·3.0초 →
URL·해시 60건을 확인하는 조회는 5.8 ms. 충돌한 INSERT는 contents.id 시퀀스 값도 하나씩
버린다(재실행할 때마다 id에 구멍).
"""

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from app.collect.hashing import compute_content_hash
from app.collect.rss import parse_feed
from app.collect.urls import normalize_url

# (feed_url) -> 피드 바이트
FetchFn = Callable[[str], Awaitable[bytes]]


@dataclass(slots=True)
class CollectResult:
    source_id: int
    fetched: int  # 파싱된 유효 항목 수
    new: int  # 새로 저장된 수
    duplicate: int  # 본문 해시 또는 URL 중복으로 건너뛴 수


class ContentSink(Protocol):
    """저장 인터페이스."""

    async def find_existing(
        self, *, urls: Sequence[str], content_hashes: Sequence[str]
    ) -> tuple[set[str], set[str]]:
        """주어진 URL·본문 해시 중 이미 저장된 것을 (URL 집합, 해시 집합)으로.

        둘 중 하나만 일치해도 중복이다(주소가 같은 글, 본문이 같은 글 — DESIGN §7).
        """
        ...

    async def add_if_absent(
        self,
        *,
        source_id: int,
        title: str,
        body: str,
        url: str,
        published_at: datetime | None,
        content_hash: str,
    ) -> bool:
        """신규 저장이면 True, 이미 있으면 False."""
        ...


async def collect_source(
    *,
    source_id: int,
    feed_url: str,
    fetch: FetchFn,
    sink: ContentSink,
) -> CollectResult:
    """한 소스를 수집해 저장한다. 재실행해도 중복 0건 (DESIGN §5 idempotency).

    중복 판정은 두 단계다:
    1. find_existing — 이 피드의 URL·해시 중 이미 있는 것을 조회 한 번으로 확인하고,
       있는 글은 INSERT를 보내지 않는다(본문이 DB로 가지 않는다).
    2. add_if_absent의 ON CONFLICT DO NOTHING — 중복을 막는 실체. 조회는 INSERT를 줄이는
       최적화일 뿐이다: 조회와 INSERT 사이에 다른 실행이 같은 글을 넣을 수 있고, 같은 피드
       안에서 URL이나 해시가 겹치는 두 항목은 조회 시점엔 둘 다 "없는 글"이다. 두 경우
       모두 INSERT까지 가서 ON CONFLICT가 흡수한다.

    그래서 new는 조회 결과에서 계산하지 않는다 — INSERT가 실제로 행을 썼을 때
    (add_if_absent가 True, 즉 RETURNING이 행을 돌려줬을 때)만 센다.
    duplicate = 조회에서 걸린 글 + INSERT가 충돌한 글(피드 안 중복·경합). 뜻은 전과 같다.
    """
    raw = await fetch(feed_url)
    entries = parse_feed(raw)
    items = [
        (entry, normalize_url(entry.url), compute_content_hash(entry.body)) for entry in entries
    ]
    existing_urls: set[str] = set()
    existing_hashes: set[str] = set()
    if items:  # 빈 피드는 조회도 하지 않는다
        existing_urls, existing_hashes = await sink.find_existing(
            urls=[url for _, url, _ in items],
            content_hashes=[content_hash for _, _, content_hash in items],
        )

    new = duplicate = 0
    for entry, url, content_hash in items:
        if url in existing_urls or content_hash in existing_hashes:
            duplicate += 1
            continue
        inserted = await sink.add_if_absent(
            source_id=source_id,
            title=entry.title,
            body=entry.body,
            url=url,
            published_at=entry.published_at,
            content_hash=content_hash,
        )
        if inserted:
            new += 1
        else:
            duplicate += 1
    return CollectResult(source_id=source_id, fetched=len(entries), new=new, duplicate=duplicate)
