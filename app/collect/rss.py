"""RSS 수집 — 네트워크(async httpx)와 파싱(feedparser)을 분리.

fetch_feed: 네트워크 I/O만 (async). parse_feed: 받아온 바이트를 파싱 (순수 함수, I/O 없음).
이렇게 나눠야 테스트에서 네트워크 없이 parse_feed를 검증할 수 있다.
"""

import asyncio
import logging
import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import feedparser
import httpx
from pydantic import BaseModel

from app.config import DEFAULT_COLLECT_FETCH_TIMEOUT_SECONDS, DEFAULT_COLLECT_MAX_FEED_BYTES
from app.text import html_to_text

logger = logging.getLogger("lede.collect.rss")

# RSS 호출 타임아웃(초). RSS 경로는 결정론적 백오프로 재시도 (DESIGN §5).
# httpx의 timeout은 단계별(연결·읽기 한 번·쓰기)이다 — 읽기와 읽기 사이가 15초를 넘지
# 않으면 전체가 아무리 길어져도 끊기지 않는다. 전체 시간은 아래 DEFAULT_TOTAL_TIMEOUT이 맡는다.
DEFAULT_TIMEOUT = 15.0

# 피드 한 건의 상한 두 가지. 운영 값은 설정에서 온다(app/config.py
# collect_max_feed_bytes·collect_fetch_timeout_seconds). 아래 두 이름은 그 설정의 기본값을
# 그대로 가리킨다 — 숫자의 정의는 app/config.py 한 곳이고, 여기서는 fetch_feed의 인자
# 기본값으로 쓴다. 가져오는 것은 상수뿐이다(전역 설정 객체는 여전히 읽지 않는다).
#
# 크기 상한(압축을 푼 뒤 기준) 5 MB. 실측:
# - feedparser의 최대 메모리는 문서 크기의 약 4.2배다. 현실적인 큰 피드(50건 × 8,500자,
#   0.63 MB)는 2.6 MB를 쓰고 0.18초에 파싱된다. 18 MB 피드는 약 92 MB를 쓰고 파싱하는
#   4.9초 동안 이벤트 루프를 막는다(parse_feed는 동기 CPU 작업).
# - httpx는 gzip을 알아서 풀기 때문에, 상한이 없으면 압축 폭탄이 그대로 메모리에 펼쳐진다.
# 5 MB는 측정한 가장 큰 현실적 피드(0.63 MB)의 약 8배 — 정상 피드는 걸리지 않고, 걸려도
# 파싱 메모리가 약 21 MB(5 × 4.2)에서 멈춘다.
DEFAULT_MAX_FEED_BYTES = DEFAULT_COLLECT_MAX_FEED_BYTES
# 전체 시간 상한 30초. 바이트를 조금씩 흘리는 서버는 읽기 타임아웃(15초)에 걸리지 않아
# 잡 타임아웃(1800초, app/worker.py)까지 수집을 붙잡을 수 있고, 그러면 그날 다이제스트를
# 잃는다. 소스당 최악은 30초 × COLLECT_MAX_TRIES + 백오프로 묶인다.
DEFAULT_TOTAL_TIMEOUT = DEFAULT_COLLECT_FETCH_TIMEOUT_SECONDS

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


class FeedUrlError(FeedFetchError):
    """등록된 피드 URL 자체가 잘못됨(`http://[::1` 등). 다시 해도 같은 URL이라 재시도하지 않는다.

    FeedTooLargeError와 같은 방식이다 — "이 소스는 실패"로 격리되고 재시도만 건너뛴다.
    httpx는 이것을 요청을 만들기도 전에 httpx.InvalidURL로 알리는데, 이 타입은
    httpx.HTTPError의 하위 타입이 아니다 — 따로 감싸지 않으면 수집 전체가 죽는다.
    """


# DB에 넣을 수 없는 글자: NUL과 짝 없는 서로게이트.
# - NUL(U+0000): Postgres의 text는 NUL을 담지 못한다(invalid byte sequence for encoding
#   "UTF8": 0x00). 피드에 `&#0;`이나 NUL 바이트가 있으면 feedparser가 그대로 넘겨준다.
# - 서로게이트(U+D800–U+DFFF): 파이썬 str 안에서는 전부 "짝 없는" 것이다(짝이 맞으면 한
#   글자로 합쳐져 있다). UTF-8로 바꿀 수 없어 해시 계산·DB 전송에서 UnicodeEncodeError가 난다.
_UNSTORABLE_CHARS = re.compile(r"[\x00\ud800-\udfff]")

# 숫자 문자 참조(`&#xD800;`, `&#55296;`). 값은 _drop_unconvertible_charrefs가 본다.
_NUMERIC_CHARREF = re.compile(rb"&#(?:[xX]([0-9a-fA-F]+)|([0-9]+));?")


def _clean_text(value: str) -> str:
    """피드에서 온 문자열에서 DB에 넣을 수 없는 글자를 지운다 (_UNSTORABLE_CHARS).

    글자 하나 때문에 글을 버리지 않는다 — 지우고 나머지를 수집한다. parse_feed가 피드에서
    꺼낸 모든 문자열(제목·본문·링크)에 이 함수를 태운다.
    """
    return _UNSTORABLE_CHARS.sub("", value)


def _drop_unconvertible_charrefs(raw: bytes) -> bytes:
    """글자로 바꿀 수 없는 숫자 문자 참조를 파싱 전에 지운다.

    서로게이트(`&#xD800;`)나 유니코드 범위 밖(`&#x110000;`) 참조가 하나라도 있으면
    feedparser.parse가 문서 전체에서 예외로 죽는다(실측: UnicodeEncodeError·ValueError —
    엄격한 XML 파서가 거부한 뒤 넘어가는 느슨한 파서가 chr()·encode()를 그대로 부른다).
    항목을 꺼내기도 전이라 _clean_text로는 막을 수 없다. 그래서 바이트 단계에서 지운다.
    정상 참조(`&#x1F600;`, `&amp;`)는 건드리지 않는다. `&#0;`은 feedparser가 NUL로 바꿔
    넘겨주므로 여기가 아니라 _clean_text가 맡는다.
    """

    def drop_if_unconvertible(match: re.Match[bytes]) -> bytes:
        hex_digits, dec_digits = match.groups()
        # 자릿수가 터무니없이 긴 참조는 숫자로 바꿔 볼 것도 없이 범위 밖이다
        if len(hex_digits or dec_digits) > 8:
            return b""
        code = int(hex_digits, 16) if hex_digits else int(dec_digits)
        if 0xD800 <= code <= 0xDFFF or code > 0x10FFFF:
            return b""
        return match.group(0)

    return _NUMERIC_CHARREF.sub(drop_if_unconvertible, raw)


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
    테스트)을 위한 것이고 app/config.py의 기본값 상수를 그대로 쓴다.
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
    except httpx.InvalidURL as exc:
        # httpx 0.28의 예외 중 HTTPError 밖에 있는 것은 InvalidURL·CookieConflict·StreamError
        # 셋이다. 입력(등록된 URL)이 원인인 것은 InvalidURL뿐이라 이것만 감싼다 — 리다이렉트
        # 응답의 잘못된 Location은 httpx가 RemoteProtocolError(HTTPError)로 바꿔 준다.
        # 나머지 둘은 클라이언트를 잘못 쓴 코드 오류라 그대로 올라가게 둔다.
        raise FeedUrlError(f"{url}: {exc!r}") from exc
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


def _extract_title(entry: Any) -> str:
    """제목을 플레인 텍스트로. HTML이라고 표시된 제목만 태그·엔티티를 푼다.

    feedparser는 제목의 타입을 title_detail.type으로 알려 준다. 플레인 텍스트 제목은 이미
    풀려 있다(`M&amp;A` → `M&A`). HTML 타입(CDATA 안의 `M&amp;A`, Atom `type="html"`)은
    엔티티가 그대로 남아 오는데, 이메일 렌더링이 한 번 더 이스케이프하므로 그대로 저장하면
    `M&amp;amp;A`로 보인다.

    타입을 보지 않고 전부 html_to_text에 넣으면 안 된다 — 플레인 텍스트 제목
    `List<String> 가이드`의 `<String>`이 태그로 읽혀 사라진다.
    """
    title = str(entry.get("title") or "")
    detail = entry.get("title_detail") or {}
    if detail.get("type") in ("text/html", "application/xhtml+xml"):
        # 블록 태그가 만든 줄바꿈까지 한 줄로 편다 — 제목은 한 줄이다.
        return " ".join(html_to_text(title).split())
    return title.strip()


def _is_web_link(url: str) -> bool:
    """http(s) 절대 URL인가 — 스킴이 http/https이고 호스트가 있어야 한다.

    이 URL은 그대로 이메일의 href가 된다. `javascript:alert(1)`은 클릭하면 실행되는
    링크이고, `/article/abc` 같은 상대 경로는 메일에서 갈 곳이 없다(피드 바이트만 받으므로
    기준 URL로 풀어 줄 수도 없다). 그런 항목은 저장하지 않는다.
    """
    try:
        parts = urlsplit(url)
    except ValueError:  # 닫히지 않은 IPv6 대괄호 등
        return False
    return parts.scheme in ("http", "https") and bool(parts.hostname)


def parse_feed(raw: bytes) -> list[RawEntry]:
    """피드 바이트를 RawEntry 목록으로. 쓸 수 없는 항목은 건너뛴다(아래 세 가지).

    - 링크가 없거나 http(s) 절대 URL이 아니다 (_is_web_link)
    - 본문이 없다
    - 본문에 글자가 없다: 태그를 걷어내면 빈 본문(이미지 태그뿐인 글 등). 수집하면 요약
      단계가 빈 본문을 LLM에 보내고, 모델은 제목만 보고 요약을 지어낸다(읽기 시간 0분).
      판정에만 html_to_text를 쓰고 저장하는 body는 원문 그대로다 — content_hash는 원문
      본문으로 계산하므로(app/collect/service.py) 기존 글의 해시가 바뀌지 않는다.

    건너뛴 항목은 결과에 없으므로 CollectResult.fetched(유효 항목 수)에도 들지 않는다.
    링크·글자 없는 본문으로 건너뛴 수는 피드당 한 번 로그로 남긴다 — 소스가 통째로
    이런 항목뿐이면 "수집 성공, 새 글 0건"으로만 보이기 때문이다.

    피드가 아닌 문서(200으로 온 차단 페이지 등)는 FeedFetchError로 올린다. 빈 목록으로
    돌려주면 막힌 소스가 "수집 성공, 새 글 0건"으로 집계되어 장애가 보이지 않는다.
    글이 0건인 진짜 피드는 그대로 빈 목록이다.

    여기에는 상한이 없다(확인된 사실, 따로 강제하지 않음): 피드 하나의 항목 수에도,
    글 한 건의 본문 길이에도 제한을 두지 않는다. 실질적인 상한은 fetch_feed의 피드 크기
    상한(max_bytes) 하나다 — 항목이 아무리 많고 글이 아무리 길어도 합쳐서 그 크기를
    넘지 못한다. LLM에 보내는 길이는 요약 단계가 따로 자른다(SUMMARIZE_MAX_CHARS).

    DB에 넣을 수 없는 글자(NUL·짝 없는 서로게이트)는 글을 버리지 않고 그 글자만 지운다
    (_drop_unconvertible_charrefs·_clean_text). 지운 뒤의 본문이 RawEntry.body이고
    content_hash도 그 본문으로 계산되므로(app/collect/service.py) 저장된 본문과 해시가
    어긋나지 않는다. 그런 글자가 없는 글은 한 글자도 바뀌지 않는다 — 기존 해시 그대로다.
    """
    try:
        parsed = feedparser.parse(_drop_unconvertible_charrefs(raw))
    except (UnicodeError, ValueError) as exc:
        # 안전망: 위에서 거른 것 말고도 feedparser가 입력 때문에 죽는 경로가 있을 수 있다.
        # 이 한 줄(남이 만든 파서 + 믿을 수 없는 입력)에서 난 것만 "이 소스 실패"로 바꾼다.
        raise FeedFetchError(f"feed parser failed: {exc!r}") from exc
    # feedparser는 RSS/Atom으로 인식한 문서에만 version을 채운다. bozo는 기준으로 쓰지
    # 않는다 — HTML 페이지는 bozo 없이 통과하고, 반대로 조금 깨진 진짜 피드엔 켜진다.
    if not parsed.get("version"):
        raise FeedFetchError(f"not a feed document ({len(raw)} bytes)")
    entries: list[RawEntry] = []
    bad_link = no_text = 0
    for entry in parsed.entries:
        url = _clean_text(entry.get("link") or "").strip()
        body = _clean_text(_extract_body(entry)).strip()
        if not url or not body:
            continue
        if not _is_web_link(url):
            bad_link += 1
            continue
        if not html_to_text(body):
            no_text += 1
            continue
        entries.append(
            RawEntry(
                title=_clean_text(_extract_title(entry)).strip(),
                body=body,
                url=url,
                published_at=_extract_published(entry),
            )
        )
    if bad_link or no_text:
        logger.warning(
            "feed_entries_skipped",
            extra={
                "event": "feed_entries_skipped",
                "bad_link": bad_link,
                "no_text": no_text,
                "kept": len(entries),
            },
        )
    return entries
