"""RSS 수집 — 네트워크(async httpx)와 파싱(feedparser)을 분리.

fetch_feed: 네트워크 I/O만 (async). parse_feed: 받아온 바이트를 파싱 (순수 함수, I/O 없음).
이렇게 나눠야 테스트에서 네트워크 없이 parse_feed를 검증할 수 있다.
"""

from datetime import UTC, datetime
from typing import Any

import feedparser
import httpx
from pydantic import BaseModel

# RSS 호출 타임아웃(초). RSS 경로는 결정론적 백오프로 재시도 (DESIGN §5).
DEFAULT_TIMEOUT = 15.0

# 일부 피드(토스 등)는 비표준 UA를 차단 → 브라우저형 UA로 공개 RSS를 정상 수신.
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


class FeedFetchError(Exception):
    """피드를 가져오지 못함(연결 실패·타임아웃·4xx/5xx, 또는 받은 문서가 피드가 아님).

    수집 로직이 httpx 예외 타입을 직접 알지 않도록 여기서 한 번 감싼다.
    """


class RawEntry(BaseModel):
    """피드에서 추출한 한 건의 원문 (DB 저장 전 단계)."""

    title: str
    body: str
    url: str
    published_at: datetime | None = None


async def fetch_feed(url: str, client: httpx.AsyncClient) -> bytes:
    """피드 원본 바이트를 가져온다. 실패는 FeedFetchError → 호출부에서 재시도 판단."""
    try:
        # UA를 요청마다 직접 싣는다 — 클라이언트를 만드는 쪽이 헤더를 빠뜨려도
        # 비표준 UA를 막는 소스(토스)가 조용히 403으로 떨어지지 않게.
        resp = await client.get(url, headers={"User-Agent": USER_AGENT})
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        raise FeedFetchError(f"{url}: {exc!r}") from exc
    return resp.content


def _extract_body(entry: Any) -> str:
    """본문 추출: content[].value(전문) 우선, 없으면 summary(요약)."""
    contents = entry.get("content")
    if contents:
        return str(contents[0].get("value", ""))
    return str(entry.get("summary", ""))


def _extract_published(entry: Any) -> datetime | None:
    """feedparser가 UTC로 정규화한 struct_time → aware datetime."""
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    if parsed is None:
        return None
    year, month, day, hour, minute, second = parsed[:6]
    return datetime(year, month, day, hour, minute, second, tzinfo=UTC)


def parse_feed(raw: bytes) -> list[RawEntry]:
    """피드 바이트를 RawEntry 목록으로. link/body가 없는 불완전 항목은 건너뛴다.

    피드가 아닌 문서(200으로 온 차단 페이지 등)는 FeedFetchError로 올린다. 빈 목록으로
    돌려주면 막힌 소스가 "수집 성공, 새 글 0건"으로 집계되어 장애가 보이지 않는다.
    글이 0건인 진짜 피드는 그대로 빈 목록이다.
    """
    parsed = feedparser.parse(raw)
    # feedparser는 RSS/Atom으로 인식한 문서에만 version을 채운다. bozo는 기준으로 쓰지
    # 않는다 — HTML 페이지는 bozo 없이 통과하고, 반대로 조금 깨진 진짜 피드엔 켜진다.
    if not parsed.get("version"):
        raise FeedFetchError(f"not a feed document ({len(raw)} bytes)")
    entries: list[RawEntry] = []
    for entry in parsed.entries:
        title = (entry.get("title") or "").strip()
        url = (entry.get("link") or "").strip()
        body = _extract_body(entry).strip()
        if not url or not body:
            continue
        entries.append(
            RawEntry(
                title=title,
                body=body,
                url=url,
                published_at=_extract_published(entry),
            )
        )
    return entries
