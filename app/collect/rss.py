"""RSS 수집 — 네트워크(async httpx)와 파싱(feedparser)을 분리.

fetch_feed: 네트워크 I/O만 (async). parse_feed: 받아온 바이트를 파싱 (순수 함수, I/O 없음).
이렇게 나눠야 테스트에서 네트워크 없이 parse_feed를 검증할 수 있다.
"""

import asyncio
from datetime import UTC, datetime
from typing import Any

import feedparser
import httpx
from pydantic import BaseModel

# RSS 호출 타임아웃(초). RSS 경로는 결정론적 백오프로 재시도 (DESIGN §5).
# httpx의 timeout은 단계별(연결·읽기 한 번·쓰기)이다 — 읽기와 읽기 사이가 15초를 넘지
# 않으면 전체가 아무리 길어져도 끊기지 않는다. 전체 시간은 아래 DEFAULT_TOTAL_TIMEOUT이 맡는다.
DEFAULT_TIMEOUT = 15.0

# 피드 한 건의 상한 두 가지. 운영 값은 설정에서 온다(app/config.py
# collect_max_feed_bytes·collect_fetch_timeout_seconds) — 아래는 같은 값의 기본값이다.
#
# 크기 상한(압축을 푼 뒤 기준) 5 MB. 실측:
# - feedparser의 최대 메모리는 문서 크기의 약 4.2배다. 현실적인 큰 피드(50건 × 8,500자,
#   0.63 MB)는 2.6 MB를 쓰고 0.18초에 파싱된다. 18 MB 피드는 약 92 MB를 쓰고 파싱하는
#   4.9초 동안 이벤트 루프를 막는다(parse_feed는 동기 CPU 작업).
# - httpx는 gzip을 알아서 풀기 때문에, 상한이 없으면 압축 폭탄이 그대로 메모리에 펼쳐진다.
# 5 MB는 측정한 가장 큰 현실적 피드(0.63 MB)의 약 8배 — 정상 피드는 걸리지 않고, 걸려도
# 파싱 메모리가 약 21 MB(5 × 4.2)에서 멈춘다.
DEFAULT_MAX_FEED_BYTES = 5 * 1024 * 1024
# 전체 시간 상한 30초. 바이트를 조금씩 흘리는 서버는 읽기 타임아웃(15초)에 걸리지 않아
# 잡 타임아웃(1800초, app/worker.py)까지 수집을 붙잡을 수 있고, 그러면 그날 다이제스트를
# 잃는다. 소스당 최악은 30초 × COLLECT_MAX_TRIES + 백오프로 묶인다.
DEFAULT_TOTAL_TIMEOUT = 30.0

# 일부 피드(토스 등)는 비표준 UA를 차단 → 브라우저형 UA로 공개 RSS를 정상 수신.
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


class FeedFetchError(Exception):
    """피드를 가져오지 못함(연결 실패·타임아웃·4xx/5xx, 또는 받은 문서가 피드가 아님).

    수집 로직이 httpx 예외 타입을 직접 알지 않도록 여기서 한 번 감싼다.
    """


class FeedTooLargeError(FeedFetchError):
    """피드가 크기 상한을 넘음. 다시 받아도 같은 크기라 재시도하지 않는다.

    FeedFetchError의 하위 타입이라 "이 소스는 실패"로 격리되는 것은 같고, 재시도 루프
    (app/collect/pipeline.py)만 이 타입을 보고 바로 포기한다.
    """


class RawEntry(BaseModel):
    """피드에서 추출한 한 건의 원문 (DB 저장 전 단계)."""

    title: str
    body: str
    url: str
    published_at: datetime | None = None


async def fetch_feed(
    url: str,
    client: httpx.AsyncClient,
    *,
    max_bytes: int = DEFAULT_MAX_FEED_BYTES,
    total_timeout: float = DEFAULT_TOTAL_TIMEOUT,
) -> bytes:
    """피드 원본 바이트를 가져온다. 실패는 FeedFetchError → 호출부에서 재시도 판단.

    본문을 한 번에 받지 않고 흘려 받으면서(stream) 두 가지 상한을 건다.

    - max_bytes: 압축을 푼 뒤의 누적 크기. 넘는 순간 FeedTooLargeError로 끊는다.
    - total_timeout: 연결부터 본문 끝까지의 전체 시간(초). 넘으면 FeedFetchError.
      클라이언트의 timeout(DEFAULT_TIMEOUT)은 읽기와 읽기 **사이**의 간격만 재므로,
      조금씩 계속 보내는 서버는 그것만으로는 끊기지 않는다.

    두 값은 워커가 설정(COLLECT_MAX_FEED_BYTES·COLLECT_FETCH_TIMEOUT_SECONDS)에서 꺼내
    넘긴다. 여기서는 전역 설정을 읽지 않는다 — 기본값은 설정 없이 부르는 쪽(scripts/,
    테스트)을 위한 것이고 app/config.py의 기본값과 같다(tests/test_config.py가 고정).
    """
    try:
        async with asyncio.timeout(total_timeout):
            # UA를 요청마다 직접 싣는다 — 클라이언트를 만드는 쪽이 헤더를 빠뜨려도
            # 비표준 UA를 막는 소스(토스)가 조용히 403으로 떨어지지 않게.
            async with client.stream("GET", url, headers={"User-Agent": USER_AGENT}) as resp:
                resp.raise_for_status()
                # 빠른 경로: 서버가 스스로 크다고 밝혔으면 본문을 받지 않고 끊는다.
                # 이 값만 믿지는 않는다 — 없을 수도(chunked), 거짓일 수도 있고, 압축
                # 응답에서는 압축된 크기라 풀린 크기보다 작다. 실제 판정은 아래 누적 합이다.
                declared = resp.headers.get("Content-Length", "")
                if declared.isdecimal() and int(declared) > max_bytes:
                    raise FeedTooLargeError(
                        f"{url}: Content-Length {declared} bytes exceeds limit {max_bytes}"
                    )
                chunks: list[bytes] = []
                size = 0
                # aiter_bytes는 gzip·deflate를 풀어서 준다 → size는 압축을 푼 크기다.
                # 한계: 조각 하나는 받은 만큼 통째로 풀리므로, 압축 폭탄이면 마지막 조각
                # 하나가 잠깐 크게 부풀 수 있다(네트워크 읽기 한 번 ≤ 64 KB, gzip 최대
                # 압축률 약 1000배 → 수십 MB). 그 조각에서 바로 끊기므로 누적되지는 않는다.
                async for chunk in resp.aiter_bytes():
                    size += len(chunk)
                    if size > max_bytes:
                        raise FeedTooLargeError(
                            f"{url}: body exceeds limit {max_bytes} bytes (read {size} so far)"
                        )
                    chunks.append(chunk)
    except TimeoutError as exc:
        # asyncio.timeout이 낸 것. httpx 자체의 타임아웃은 httpx.TimeoutException이라
        # (TimeoutError의 하위 타입이 아니다) 아래 HTTPError 쪽으로 간다.
        raise FeedFetchError(f"{url}: total fetch time exceeded {total_timeout}s") from exc
    except httpx.HTTPError as exc:
        raise FeedFetchError(f"{url}: {exc!r}") from exc
    return b"".join(chunks)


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

    여기에는 상한이 없다(확인된 사실, 따로 강제하지 않음): 피드 하나의 항목 수에도,
    글 한 건의 본문 길이에도 제한을 두지 않는다. 실질적인 상한은 fetch_feed의 피드 크기
    상한(max_bytes) 하나다 — 항목이 아무리 많고 글이 아무리 길어도 합쳐서 그 크기를
    넘지 못한다. LLM에 보내는 길이는 요약 단계가 따로 자른다(SUMMARIZE_MAX_CHARS).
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
