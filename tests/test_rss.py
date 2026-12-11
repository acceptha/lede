"""RSS 수집 단위 테스트 — 네트워크·DB·LLM 실호출 0회 (가짜 주입)."""

import asyncio
import gzip
import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy.exc import DBAPIError, InterfaceError, ProgrammingError

import app.collect.pipeline as collect_pipeline
from app.collect.hashing import compute_content_hash
from app.collect.rss import (
    USER_AGENT,
    FeedFetchError,
    FeedTooLargeError,
    FeedUrlError,
    RawEntry,
    fetch_feed,
    parse_feed,
)
from app.collect.service import collect_source

SAMPLE_RSS = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Test Feed</title>
    <item>
      <title>First post</title>
      <link>https://example.com/1</link>
      <description>Body one</description>
      <pubDate>Mon, 09 Jun 2026 10:00:00 +0000</pubDate>
    </item>
    <item>
      <title>Second post</title>
      <link>https://example.com/2</link>
      <description>Body two</description>
      <pubDate>Tue, 10 Jun 2026 10:00:00 +0000</pubDate>
    </item>
    <item>
      <title>No link, should be skipped</title>
      <description>orphan body</description>
    </item>
  </channel>
</rss>
"""


class FakeSink:
    """content_hash 집합으로 중복을 흉내내는 가짜 저장소.

    lookup_sees_nothing=True면 find_existing이 항상 "없다"고 답한다 — 조회와 INSERT 사이에
    다른 실행이 같은 글을 넣은 경합을 흉내낸다(조회는 못 봤지만 INSERT는 충돌한다).
    """

    def __init__(self, *, lookup_sees_nothing: bool = False) -> None:
        self.seen: set[str] = set()
        self.rows: list[dict] = []
        self.lookups = 0  # find_existing 호출 횟수
        self.insert_attempts = 0  # add_if_absent 호출 횟수 (= DB로 보낸 INSERT 수)
        self._lookup_sees_nothing = lookup_sees_nothing

    async def find_existing(self, *, urls, content_hashes) -> tuple[set[str], set[str]]:
        self.lookups += 1
        if self._lookup_sees_nothing:
            return set(), set()
        return set(), self.seen & set(content_hashes)

    async def add_if_absent(self, *, content_hash: str, **fields) -> bool:
        self.insert_attempts += 1
        if content_hash in self.seen:
            return False
        self.seen.add(content_hash)
        self.rows.append({"content_hash": content_hash, **fields})
        return True


async def fake_fetch(url: str) -> bytes:
    return SAMPLE_RSS


# --- hashing ---------------------------------------------------------------


def test_content_hash_normalizes_whitespace():
    # 공백/개행만 다른 본문은 같은 해시여야 한다 (표기 흔들림 흡수)
    assert compute_content_hash("a  b\n c") == compute_content_hash("a b c")


def test_content_hash_is_sha256_hex():
    h = compute_content_hash("hello")
    assert len(h) == 64
    assert all(c in "0123456789abcdef" for c in h)


# --- parsing ---------------------------------------------------------------


def test_parse_feed_extracts_entries_and_skips_incomplete():
    entries = parse_feed(SAMPLE_RSS)
    # link 없는 3번째 항목은 제외 → 2건
    assert len(entries) == 2
    first = entries[0]
    assert first.title == "First post"
    assert first.url == "https://example.com/1"
    assert first.body == "Body one"
    assert first.published_at == datetime(2026, 6, 9, 10, 0, 0, tzinfo=UTC)


def _rss(items: str) -> bytes:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/">
  <channel>
    <title>Test Feed</title>
    {items}
  </channel>
</rss>
""".encode()


def _atom(entries: str) -> bytes:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Test Atom</title>
  <id>https://example.com/</id>
  <updated>2026-06-09T10:00:00Z</updated>
  {entries}
</feed>
""".encode()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param(
            # 전문(content:encoded)이 있으면 발췌(description)를 쓰지 않는다 —
            # "본문 전문이 있는 소스만 채택"이라는 소스 선정 기준(DESIGN §11)의 코드 쪽 짝.
            _rss(
                """<item>
                  <title>Full text</title>
                  <link>https://example.com/full</link>
                  <description>short excerpt</description>
                  <content:encoded><![CDATA[<p>full article body</p>]]></content:encoded>
                  <pubDate>Mon, 09 Jun 2026 10:00:00 +0000</pubDate>
                </item>"""
            ),
            [
                RawEntry(
                    title="Full text",
                    url="https://example.com/full",
                    body="<p>full article body</p>",
                    published_at=datetime(2026, 6, 9, 10, 0, 0, tzinfo=UTC),
                )
            ],
            id="content-encoded-preferred-over-description",
        ),
        pytest.param(
            # 태그 순서가 바뀌어도 전문이 우선이다
            _rss(
                """<item>
                  <title>Full text</title>
                  <link>https://example.com/full</link>
                  <content:encoded><![CDATA[<p>full article body</p>]]></content:encoded>
                  <description>short excerpt</description>
                </item>"""
            ),
            [
                RawEntry(
                    title="Full text",
                    url="https://example.com/full",
                    body="<p>full article body</p>",
                )
            ],
            id="content-encoded-preferred-regardless-of-order",
        ),
        pytest.param(
            # 네이버 D2 형태: Atom + <content type="html">
            _atom(
                """<entry>
                  <title>Atom post</title>
                  <link rel="alternate" href="https://d2.example.com/helloworld/1"/>
                  <id>https://d2.example.com/helloworld/1</id>
                  <updated>2026-06-09T10:00:00Z</updated>
                  <summary>excerpt</summary>
                  <content type="html">&lt;p&gt;atom full body&lt;/p&gt;</content>
                </entry>"""
            ),
            [
                RawEntry(
                    title="Atom post",
                    url="https://d2.example.com/helloworld/1",
                    body="<p>atom full body</p>",
                    published_at=datetime(2026, 6, 9, 10, 0, 0, tzinfo=UTC),
                )
            ],
            id="atom-content",
        ),
        pytest.param(
            # 발행일이 없어도 글은 수집한다 (후보 기간은 collected_at으로 판정, DESIGN §5)
            _rss(
                """<item>
                  <title>Undated</title>
                  <link>https://example.com/undated</link>
                  <description>body</description>
                </item>"""
            ),
            [RawEntry(title="Undated", url="https://example.com/undated", body="body")],
            id="no-published-date",
        ),
        pytest.param(
            # KST 08:30 = UTC 전날 23:30 — 날짜가 넘어가는 경계로 변환을 확인한다
            _rss(
                """<item>
                  <title>KST</title>
                  <link>https://example.com/kst</link>
                  <description>body</description>
                  <pubDate>Tue, 10 Jun 2026 08:30:00 +0900</pubDate>
                </item>"""
            ),
            [
                RawEntry(
                    title="KST",
                    url="https://example.com/kst",
                    body="body",
                    published_at=datetime(2026, 6, 9, 23, 30, 0, tzinfo=UTC),
                )
            ],
            id="plus-0900-converted-to-utc",
        ),
        pytest.param(
            # 본문이 비면 요약할 것이 없다 (헤드라인형 피드 — 너겟 사례)
            _rss(
                """<item>
                  <title>Headline only</title>
                  <link>https://example.com/empty</link>
                  <description></description>
                </item>
                <item>
                  <title>Whitespace only</title>
                  <link>https://example.com/blank</link>
                  <description>   </description>
                </item>
                <item>
                  <title>Kept</title>
                  <link>https://example.com/kept</link>
                  <description>body</description>
                </item>"""
            ),
            [RawEntry(title="Kept", url="https://example.com/kept", body="body")],
            id="empty-body-skipped",
        ),
        pytest.param(
            _rss(
                """<item>
                  <title>Orphan</title>
                  <description>body without link</description>
                </item>"""
            ),
            [],
            id="no-link-skipped",
        ),
    ],
)
def test_parse_feed_cases(raw: bytes, expected: list[RawEntry]) -> None:
    assert parse_feed(raw) == expected


def _item(*, title: str = "t", link: str = "https://example.com/a", body: str = "body") -> str:
    return (
        f"<item><title>{title}</title><link>{link}</link><description>{body}</description></item>"
    )


@pytest.fixture
def rss_log():
    """lede.collect.rss 로거의 레코드를 모은다.

    caplog을 쓰지 않는 이유: 앱이 한 번 뜨면(다른 테스트가 app.main을 import)
    setup_logging이 'lede' 로거의 propagate를 끈다. caplog은 루트 로거에서 받으므로
    테스트 실행 순서에 따라 레코드가 보이기도 안 보이기도 한다. 로거에 직접 붙인다.
    """
    records: list[logging.LogRecord] = []

    class _Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = _Collect(level=logging.WARNING)
    logger = logging.getLogger("lede.collect.rss")
    logger.addHandler(handler)
    yield records
    logger.removeHandler(handler)


# --- 링크: http(s) 절대 URL만 ---------------------------------------------------
# 저장된 URL은 그대로 이메일의 href가 된다.


@pytest.mark.parametrize(
    "link",
    [
        "javascript:alert(1)",  # 클릭하면 실행되는 링크
        "JavaScript:alert(1)",
        "data:text/html,hi",
        "mailto:a@example.com",
        "ftp://example.com/a",
        "file:///etc/passwd",
        "/article/abc",  # 상대 경로 — 메일에서는 갈 곳이 없다
        "article/abc",
        "//example.com/a",  # 스킴 없는 URL
        "http://",  # 호스트 없음
    ],
)
def test_parse_feed_skips_entries_without_an_http_link(link: str, rss_log) -> None:
    raw = _rss(_item(link=link) + _item(title="Kept", link="https://example.com/kept"))
    entries = parse_feed(raw)
    assert [e.url for e in entries] == ["https://example.com/kept"]
    # 건너뛴 수는 피드당 한 번 로그로 남는다 — 아니면 "새 글 0건"과 구분되지 않는다
    (record,) = rss_log
    assert record.getMessage() == "feed_entries_skipped"
    assert (record.bad_link, record.no_text, record.kept) == (1, 0, 1)


@pytest.mark.parametrize(
    "link",
    [
        "https://example.com/a",
        "http://example.com/a",
        "HTTPS://Example.com/a",  # 대소문자는 뒤 단계(normalize_url)가 정리한다
        "https://example.com:8443/a?x=1#frag",
        "https://한글.example/글",
    ],
)
def test_parse_feed_keeps_http_and_https_links(link: str) -> None:
    assert [e.url for e in parse_feed(_rss(_item(link=link)))] == [link]


def test_parse_feed_does_not_log_when_nothing_is_skipped(rss_log) -> None:
    parse_feed(SAMPLE_RSS)  # 링크 없는 항목은 예전부터 조용히 건너뛴다
    assert rss_log == []


# --- 본문: 글자가 없는 글은 수집하지 않는다 ----------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        '<![CDATA[<img src="https://example.com/a.png"/>]]>',  # 이미지뿐
        "<![CDATA[<p>  </p><br/><div></div>]]>",  # 빈 태그뿐
        "<![CDATA[&nbsp; &nbsp;]]>",
    ],
)
def test_parse_feed_skips_entries_whose_body_has_no_text(body: str, rss_log) -> None:
    # 수집하면 요약 단계가 빈 본문을 LLM에 보내고, 모델이 제목만으로 요약을 지어낸다
    raw = _rss(_item(body=body) + _item(title="Kept", link="https://example.com/kept"))
    assert [e.title for e in parse_feed(raw)] == ["Kept"]
    (record,) = rss_log
    assert (record.bad_link, record.no_text, record.kept) == (0, 1, 1)


def test_parse_feed_keeps_raw_body_so_content_hash_is_unchanged() -> None:
    # 글자 유무 판정에만 html_to_text를 쓴다 — 저장하는 body는 원문(HTML) 그대로여야
    # 이미 수집한 글의 content_hash가 바뀌지 않는다(바뀌면 전부 새 글로 다시 수집·요약된다)
    html = "<p>본문 <b>강조</b></p>"
    (entry,) = parse_feed(_rss(_item(body=f"<![CDATA[{html}]]>")))
    assert entry.body == html  # 태그가 남아 있다 = 판정용 텍스트로 바꿔 저장하지 않았다
    assert compute_content_hash(entry.body) == compute_content_hash(html)


# --- DB에 넣을 수 없는 글자: 글을 버리지 않고 그 글자만 지운다 ----------------------
# NUL은 Postgres text에 들어가지 않고, 짝 없는 서로게이트는 UTF-8로 바꿀 수 없다.
# 걸러내지 않으면 글 하나가 수집 전체와 그날의 요약을 멈춘다.


@pytest.mark.parametrize(
    ("title", "body", "expected_title", "expected_body"),
    [
        pytest.param("Hello", "body text", "Hello", "body text", id="clean-entry-unchanged"),
        pytest.param("He&#0;llo", "body text", "Hello", "body text", id="nul-reference-in-title"),
        pytest.param("Hello", "body&#0; text", "Hello", "body text", id="nul-reference-in-body"),
        pytest.param("He\x00llo", "body\x00 text", "Hello", "body text", id="raw-nul-bytes"),
        pytest.param(
            "Hello",
            "<![CDATA[<p>body\x00 text</p>]]>",
            "Hello",
            "<p>body text</p>",
            id="nul-inside-cdata",
        ),
        # 서로게이트 참조는 feedparser.parse를 문서째로 죽인다 → 파싱 전에 지운다
        pytest.param("Hello", "body&#xD800; text", "Hello", "body text", id="lone-surrogate-hex"),
        pytest.param("He&#56320;llo", "body text", "Hello", "body text", id="lone-surrogate-dec"),
        pytest.param("Hello", "body&#x110000; text", "Hello", "body text", id="beyond-unicode"),
        pytest.param(
            "Hello", "body&#99999999999999999999; text", "Hello", "body text", id="absurdly-long"
        ),
        # 정상 참조는 그대로 글자가 된다
        pytest.param(
            "Q&amp;A &#x1F600;",
            "caf&#233; &#x1F600;",
            "Q&A \U0001f600",
            "caf\u00e9 \U0001f600",
            id="valid-references-kept",
        ),
    ],
)
def test_parse_feed_removes_characters_the_database_cannot_store(
    title: str, body: str, expected_title: str, expected_body: str
) -> None:
    raw = _rss(_item(title=title, body=body) + _item(title="Next", link="https://example.com/n"))
    first, second = parse_feed(raw)  # 문제 글도, 그 뒤의 글도 수집된다
    assert (first.title, first.body, first.url) == (
        expected_title,
        expected_body,
        "https://example.com/a",
    )
    assert second.title == "Next"


def test_parse_feed_removes_nul_from_the_link() -> None:
    (entry,) = parse_feed(_rss(_item(link="https://example.com/a&#0;b")))
    assert entry.url == "https://example.com/ab"


async def test_content_hash_is_computed_from_the_sanitised_body() -> None:
    # 저장되는 본문과 해시가 어긋나지 않아야 한다 — 해시는 지운 뒤의 본문으로 계산한다.
    # 그래서 NUL만 다른 같은 글은 같은 해시가 된다(중복으로 걸린다).
    async def fetch(url: str) -> bytes:
        return _rss(_item(body="body&#0; text"))

    sink = FakeSink()
    await collect_source(source_id=1, feed_url="x", fetch=fetch, sink=sink)

    (row,) = sink.rows
    assert row["body"] == "body text"
    assert row["content_hash"] == compute_content_hash("body text")


# --- 제목: HTML 타입일 때만 태그·엔티티를 푼다 -------------------------------------


def _atom_entry(title_xml: str) -> bytes:
    return _atom(
        f"""<entry>
          {title_xml}
          <link rel="alternate" href="https://example.com/a"/>
          <id>https://example.com/a</id>
          <updated>2026-06-09T10:00:00Z</updated>
          <content type="html">body</content>
        </entry>"""
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # 플레인 텍스트 제목 — feedparser가 이미 풀어 준다. 건드리지 않는다
        pytest.param(_rss(_item(title="M&amp;A")), "M&A", id="rss-plain-ampersand"),
        pytest.param(
            # `<String>`이 태그로 읽혀 사라지면 안 된다
            _rss(_item(title="List&lt;String&gt; guide")),
            "List<String> guide",
            id="rss-plain-angle-brackets",
        ),
        pytest.param(
            _rss(_item(title="<![CDATA[List<String> guide]]>")),
            "List<String> guide",
            id="rss-cdata-angle-brackets",
        ),
        pytest.param(_rss(_item(title="a &lt; b")), "a < b", id="rss-plain-less-than"),
        # HTML 타입 — 엔티티가 남아 온다. 풀지 않으면 이메일에 `M&amp;amp;A`로 보인다
        pytest.param(_rss(_item(title="<![CDATA[M&amp;A]]>")), "M&A", id="rss-cdata-entity"),
        pytest.param(
            _atom_entry('<title type="html">Q&amp;amp;A: List&amp;lt;T&amp;gt;</title>'),
            "Q&A: List<T>",
            id="atom-html",
        ),
        pytest.param(
            _atom_entry('<title type="html">&lt;b&gt;Bold&lt;/b&gt; M&amp;amp;A</title>'),
            "Bold M&A",
            id="atom-html-with-tags",
        ),
        pytest.param(
            _atom_entry('<title type="text">Q&amp;A: List&lt;T&gt;</title>'),
            "Q&A: List<T>",
            id="atom-text",
        ),
        pytest.param(_atom_entry("<title>M&amp;A</title>"), "M&A", id="atom-default-type"),
    ],
)
def test_parse_feed_title(raw: bytes, expected: str) -> None:
    (entry,) = parse_feed(raw)
    assert entry.title == expected


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(
            b"<!DOCTYPE html><html><head><title>Just a moment...</title></head>"
            b"<body><h1>Access denied</h1></body></html>",
            id="html-block-page",
        ),
        pytest.param(b'{"error": "forbidden"}', id="json"),
        pytest.param(b"", id="empty-response"),
    ],
)
def test_parse_feed_rejects_non_feed_document(raw: bytes) -> None:
    # 200으로 온 차단 페이지를 빈 피드로 받아들이면 막힌 소스가 "성공, 0건"으로 집계된다
    with pytest.raises(FeedFetchError):
        parse_feed(raw)


@pytest.mark.parametrize(
    "raw",
    [pytest.param(_rss(""), id="rss"), pytest.param(_atom(""), id="atom")],
)
def test_parse_feed_returns_empty_list_for_feed_without_entries(raw: bytes) -> None:
    # 글이 아직 없는 진짜 피드는 실패가 아니다
    assert parse_feed(raw) == []


# --- fetch (httpx.MockTransport — 실제 네트워크 0회) -------------------------


def _client(handler) -> httpx.AsyncClient:
    # 일부러 UA를 지정하지 않는다 — fetch_feed가 스스로 싣는지 보려는 것
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_fetch_feed_returns_body_and_sends_browser_user_agent():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=SAMPLE_RSS)

    async with _client(handler) as client:
        raw = await fetch_feed("https://example.com/feed", client)

    assert [e.url for e in parse_feed(raw)] == ["https://example.com/1", "https://example.com/2"]
    assert len(seen) == 1
    assert str(seen[0].url) == "https://example.com/feed"
    # 토스 피드는 비표준 UA를 막는다 — 기본 UA(python-httpx/x.y)가 나가면 안 된다
    assert seen[0].headers["User-Agent"] == USER_AGENT


@pytest.mark.parametrize("status", [403, 404, 500, 503])
async def test_fetch_feed_wraps_http_error_status(status: int):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, content=b"<html>blocked</html>")

    async with _client(handler) as client:
        with pytest.raises(FeedFetchError) as excinfo:
            await fetch_feed("https://example.com/feed", client)
    # 어느 소스가 왜 실패했는지 로그에서 읽을 수 있어야 한다
    assert "https://example.com/feed" in str(excinfo.value)
    assert str(status) in str(excinfo.value)


@pytest.mark.parametrize(
    "exc_type",
    [httpx.ConnectTimeout, httpx.ReadTimeout, httpx.ConnectError],
)
async def test_fetch_feed_wraps_transport_errors(exc_type: type[httpx.TransportError]):
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc_type("boom", request=request)

    async with _client(handler) as client:
        with pytest.raises(FeedFetchError) as excinfo:
            await fetch_feed("https://example.com/feed", client)
    # 수집 로직은 httpx 타입을 모른다 — 원인은 __cause__로만 남는다
    assert isinstance(excinfo.value.__cause__, exc_type)


@pytest.mark.parametrize("url", ["http://[::1", "https://exa\x00mple.com/feed"])
async def test_fetch_feed_wraps_invalid_url_without_sending_a_request(url: str):
    # httpx.InvalidURL은 httpx.HTTPError의 하위 타입이 아니다 — 따로 감싸지 않으면
    # 잘못 등록된 소스 하나가 수집 전체를 죽인다
    sent = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal sent
        sent += 1
        return httpx.Response(200, content=SAMPLE_RSS)

    async with _client(handler) as client:
        with pytest.raises(FeedUrlError) as excinfo:
            await fetch_feed(url, client)

    assert isinstance(excinfo.value, FeedFetchError)  # "이 소스는 실패"로 격리된다
    assert isinstance(excinfo.value.__cause__, httpx.InvalidURL)
    assert sent == 0


# --- fetch: 크기·전체 시간 상한 ----------------------------------------------
# 상한이 없으면 큰 피드·압축 폭탄이 그대로 메모리에 올라오고(feedparser는 문서 크기의
# 약 4.2배를 쓴다), 조금씩 흘려보내는 서버가 잡 타임아웃까지 수집을 붙잡는다.

_LIMIT = 4096  # 테스트용 크기 상한 — 운영 기본값(5 MB)을 그대로 쓰면 테스트가 무거워진다


def _feed_of_size(size: int) -> bytes:
    """정확히 size 바이트인 유효한 RSS 문서 (본문 길이로 크기를 맞춘다)."""
    template = _rss(
        "<item><title>t</title><link>https://example.com/big</link>"
        "<description>{}</description></item>"
    )
    padding = size - len(template) + len(b"{}")
    return template.replace(b"{}", b"a" * padding)


async def test_fetch_feed_accepts_body_at_the_size_limit():
    body = _feed_of_size(_LIMIT)  # 상한과 같은 크기까지는 받는다 (넘어야 끊는다)
    assert len(body) == _LIMIT

    async with _client(lambda request: httpx.Response(200, content=body)) as client:
        raw = await fetch_feed("https://example.com/feed", client, max_bytes=_LIMIT)

    assert raw == body
    assert [e.url for e in parse_feed(raw)] == ["https://example.com/big"]


async def test_fetch_feed_rejects_body_over_declared_content_length():
    # 빠른 경로: Content-Length가 상한을 넘으면 본문을 읽기 전에 끊는다
    body = _feed_of_size(_LIMIT + 1)
    consumed: list[bytes] = []

    async def stream() -> AsyncIterator[bytes]:
        consumed.append(body)
        yield body

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=stream(), headers={"Content-Length": str(len(body))})

    async with _client(handler) as client:
        with pytest.raises(FeedTooLargeError) as excinfo:
            await fetch_feed("https://example.com/feed", client, max_bytes=_LIMIT)

    assert consumed == []  # 본문 스트림을 한 조각도 꺼내지 않았다
    assert "https://example.com/feed" in str(excinfo.value)
    assert str(_LIMIT) in str(excinfo.value)


async def test_fetch_feed_rejects_oversize_body_without_content_length():
    # Content-Length만 믿으면 안 된다 — chunked 응답에는 그 헤더가 없다.
    # 상한을 넘는 순간 끊고, 남은 조각은 받지 않는다.
    yielded = 0

    async def stream() -> AsyncIterator[bytes]:
        nonlocal yielded
        for _ in range(100):
            yielded += 1
            yield b"a" * 1024

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=stream())

    async with _client(handler) as client:
        with pytest.raises(FeedTooLargeError):
            await fetch_feed("https://example.com/feed", client, max_bytes=_LIMIT)

    assert yielded <= _LIMIT // 1024 + 1  # 4 KB 상한 → 5번째 조각에서 멈춘다 (100개 중)


async def test_fetch_feed_rejects_gzip_body_that_expands_past_the_limit():
    # 압축 폭탄: 보내는 크기(=Content-Length)는 상한보다 한참 작지만 풀면 넘는다.
    # httpx가 gzip을 알아서 풀기 때문에 상한은 "푼 뒤의 크기"로 재야 한다.
    plain = b"a" * (_LIMIT * 50)
    compressed = gzip.compress(plain)
    assert len(compressed) < _LIMIT < len(plain)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=compressed, headers={"Content-Encoding": "gzip"})

    async with _client(handler) as client:
        with pytest.raises(FeedTooLargeError):
            await fetch_feed("https://example.com/feed", client, max_bytes=_LIMIT)


async def test_fetch_feed_accepts_gzip_body_within_the_limit():
    # 정상적인 gzip 응답은 풀린 내용으로 돌려준다
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=gzip.compress(SAMPLE_RSS), headers={"Content-Encoding": "gzip"}
        )

    async with _client(handler) as client:
        raw = await fetch_feed("https://example.com/feed", client, max_bytes=_LIMIT)

    assert raw == SAMPLE_RSS


async def test_fetch_feed_bounds_total_time_of_a_trickling_response():
    # 조각 사이 간격(0.01초)은 어떤 읽기 타임아웃에도 걸리지 않지만, 전체로는 끝나지 않는다.
    # 예전에는 이런 서버가 잡 타임아웃(1800초)까지 수집을 붙잡을 수 있었다.
    async def trickle() -> AsyncIterator[bytes]:
        while True:
            yield b" "
            await asyncio.sleep(0.01)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=trickle())

    async with _client(handler) as client:
        loop = asyncio.get_running_loop()
        started = loop.time()
        with pytest.raises(FeedFetchError) as excinfo:
            await fetch_feed(
                "https://example.com/feed", client, max_bytes=10**9, total_timeout=0.05
            )
        elapsed = loop.time() - started

    # 시간 초과는 다시 해 볼 만한 실패다 — 재시도하지 않는 FeedTooLargeError가 아니어야 한다
    assert not isinstance(excinfo.value, FeedTooLargeError)
    assert "https://example.com/feed" in str(excinfo.value)
    assert elapsed < 2.0  # 0.05초 근처에서 끊긴다 (느린 CI를 감안한 넉넉한 상한)


async def test_fetch_feed_bounds_total_time_before_headers_arrive():
    # 본문뿐 아니라 응답 헤더를 기다리는 시간도 전체 시간에 들어간다
    async def handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(30)
        return httpx.Response(200, content=SAMPLE_RSS)

    async with _client(handler) as client:
        with pytest.raises(FeedFetchError):
            await fetch_feed("https://example.com/feed", client, total_timeout=0.05)


# --- 재시도 루프: 크기 초과는 다시 받지 않는다 --------------------------------
# 본체의 나머지 동작(백오프 값·소스 격리·커밋)은 실 DB로
# tests/integration/test_pipeline_jobs.py가 검증한다. 여기서는 DB 없이 볼 수 있는
# "어떤 오류를 재시도하는가"만 본다.


class _FakeSession:
    def __init__(self) -> None:
        self.rollbacks = 0

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        self.rollbacks += 1


async def _collect_failing_with(monkeypatch, error: FeedFetchError) -> tuple[int, list[float], int]:
    """모든 fetch가 error로 실패할 때 (fetch 횟수, 대기 목록, 실패 소스 수)."""

    async def one_feed(session):
        return [SimpleNamespace(source_id=1, feed_url="https://example.com/feed")]

    monkeypatch.setattr(collect_pipeline, "list_source_feeds", one_feed)
    calls = 0
    slept: list[float] = []

    async def fetch(url: str) -> bytes:
        nonlocal calls
        calls += 1
        raise error

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    summary = await collect_pipeline.collect_all_sources(
        _FakeSession(),  # type: ignore[arg-type]
        fetch=fetch,
        max_tries=3,
        sleep=sleep,
    )
    return calls, slept, summary.failed


async def test_oversize_feed_is_not_retried(monkeypatch):
    calls, slept, failed = await _collect_failing_with(monkeypatch, FeedTooLargeError("too big"))
    # 다시 받아도 같은 크기다 — 한 번만 받고, 백오프도 기다리지 않고, 실패로 집계한다
    assert (calls, slept, failed) == (1, [], 1)


async def test_invalid_feed_url_is_not_retried(monkeypatch):
    calls, slept, failed = await _collect_failing_with(monkeypatch, FeedUrlError("bad url"))
    # 다시 해도 같은 URL이다 — 크기 초과와 같은 방식으로 바로 포기한다
    assert (calls, slept, failed) == (1, [], 1)


async def test_other_fetch_errors_are_still_retried(monkeypatch):
    calls, slept, failed = await _collect_failing_with(monkeypatch, FeedFetchError("timeout"))
    assert calls == 3
    assert len(slept) == 2  # 시도 사이마다 한 번씩
    assert failed == 1


# --- 수집 루프: DB 오류 중 격리하지 않는 것 -----------------------------------
# 격리되는 경우(DB가 한 소스의 값을 거부)는 실 DB로 tests/integration이 검증한다.
# 여기서는 "소스 탓이 아닌 DB 오류는 삼키지 않는다"만 본다.


async def _collect_with_db_error(monkeypatch, error: Exception) -> tuple[list[str], _FakeSession]:
    """첫 소스에서 error가 날 때 (수집을 시도한 URL 목록, 세션)."""

    async def two_feeds(session):
        return [
            SimpleNamespace(source_id=1, feed_url="https://example.com/one"),
            SimpleNamespace(source_id=2, feed_url="https://example.com/two"),
        ]

    monkeypatch.setattr(collect_pipeline, "list_source_feeds", two_feeds)
    tried: list[str] = []

    async def collect_source(*, source_id, feed_url, fetch, sink):
        tried.append(feed_url)
        raise error

    monkeypatch.setattr(collect_pipeline, "collect_source", collect_source)
    session = _FakeSession()

    async def fetch(url: str) -> bytes:
        return SAMPLE_RSS

    async def sleep(seconds: float) -> None:
        return None

    await collect_pipeline.collect_all_sources(
        session,  # type: ignore[arg-type]
        fetch=fetch,
        max_tries=3,
        sleep=sleep,
    )
    return tried, session


async def test_lost_connection_stops_collection_instead_of_failing_every_source(monkeypatch):
    # 커넥션이 끊기면 남은 소스도 전부 같은 이유로 실패한다 — 하나씩 "실패"로 세지 않고 멈춘다
    gone = DBAPIError("INSERT ...", {}, Exception("connection is closed"))
    gone.connection_invalidated = True

    with pytest.raises(DBAPIError):
        await _collect_with_db_error(monkeypatch, gone)


@pytest.mark.parametrize("error_type", [ProgrammingError, InterfaceError])
async def test_schema_or_driver_errors_are_not_counted_as_a_failed_source(
    monkeypatch, error_type: type[DBAPIError]
):
    # 없는 테이블·드라이버 오용은 코드 오류다 — "소스 실패"로 집계하면 버그가 가려진다
    with pytest.raises(error_type):
        await _collect_with_db_error(monkeypatch, error_type("INSERT ...", {}, Exception("boom")))


# --- 수집 루프: 소스별 로그와 URL 가리기 ---------------------------------------


@pytest.fixture
def collect_log():
    """lede.collect 로거의 INFO 이상 레코드를 모은다 (rss_log와 같은 이유로 직접 붙인다).

    소스별 성공 줄은 INFO다. 앱을 띄우지 않은 테스트 실행에서는 로거 수준이 WARNING이라
    여기서 INFO로 내렸다가 되돌린다.
    """
    records: list[logging.LogRecord] = []

    class _Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = _Collect(level=logging.INFO)
    logger = logging.getLogger("lede.collect")
    previous = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    yield records
    logger.removeHandler(handler)
    logger.setLevel(previous)


def _collect_events(records: list[logging.LogRecord], event: str) -> list[logging.LogRecord]:
    return [r for r in records if getattr(r, "event", "") == event]


PRIVATE_FEED = "https://user:hunter2@feeds.example.com/private/rss?token=s3cr3t&utm_x=1#top"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (PRIVATE_FEED, "https://feeds.example.com/private/rss"),
        ("https://example.com/feed", "https://example.com/feed"),  # 가릴 것이 없으면 그대로
        ("https://example.com?key=abc", "https://example.com"),
        ("HTTP://Example.com/a#frag", "HTTP://Example.com/a"),
        # 오류 문구 안의 URL — 앞의 것도, 따옴표로 인용된 것도
        (
            "https://h/f?token=abc: HTTPStatusError(\"Client error '401' for url "
            "'https://h/f?token=abc'\")",
            "https://h/f: HTTPStatusError(\"Client error '401' for url 'https://h/f'\")",
        ),
        ("not a feed document (120 bytes)", "not a feed document (120 bytes)"),
        ("is this ok? #1", "is this ok? #1"),  # URL 밖의 ?·#는 건드리지 않는다
    ],
)
def test_redact_urls_drops_userinfo_query_and_fragment(text: str, expected: str) -> None:
    assert collect_pipeline.redact_urls(text) == expected


async def _collect_one_feed(monkeypatch, fetch, *, max_tries: int = 3) -> list[float]:
    """PRIVATE_FEED 하나를 가진 소스 7번을 수집한다. 백오프로 기다린 값 목록을 돌려준다."""

    async def one_feed(session):
        return [SimpleNamespace(source_id=7, feed_url=PRIVATE_FEED)]

    monkeypatch.setattr(collect_pipeline, "list_source_feeds", one_feed)
    monkeypatch.setattr(collect_pipeline, "SqlContentSink", lambda session: FakeSink())
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    await collect_pipeline.collect_all_sources(
        _FakeSession(),  # type: ignore[arg-type]
        fetch=fetch,
        max_tries=max_tries,
        sleep=sleep,
    )
    return slept


async def test_failed_source_log_has_no_token_in_url_or_error(monkeypatch, collect_log):
    async def fetch(url: str) -> bytes:
        # app/collect/rss.py가 만드는 문구 모양: URL로 시작하고 httpx 오류가 URL을 또 인용한다
        raise FeedUrlError(f"{url}: HTTPStatusError(\"401 for url '{url}'\")")

    await _collect_one_feed(monkeypatch, fetch)

    [record] = _collect_events(collect_log, "collect_source_failed")
    assert record.source_id == 7  # 어느 소스인지는 id로 안다
    assert record.url == "https://feeds.example.com/private/rss"
    assert record.attempts == 1
    logged = repr(record.__dict__)
    assert "s3cr3t" not in logged and "hunter2" not in logged
    assert "401" in record.error  # 원인은 남는다


async def test_store_failure_log_redacts_the_url(monkeypatch, collect_log):
    async def collect_source(*, source_id, feed_url, fetch, sink):
        raise DBAPIError("INSERT ...", {}, Exception("value too long"))

    monkeypatch.setattr(collect_pipeline, "collect_source", collect_source)

    async def fetch(url: str) -> bytes:
        return SAMPLE_RSS

    await _collect_one_feed(monkeypatch, fetch)

    [record] = _collect_events(collect_log, "collect_source_store_failed")
    assert (record.source_id, record.url) == (7, "https://feeds.example.com/private/rss")
    assert "s3cr3t" not in repr(record.__dict__)


async def test_each_source_logs_one_line_with_counts_attempts_and_duration(
    monkeypatch, collect_log
):
    async def fetch(url: str) -> bytes:
        return SAMPLE_RSS  # 유효 항목 2건

    await _collect_one_feed(monkeypatch, fetch)

    [record] = _collect_events(collect_log, "collect_source_done")
    assert record.levelno == logging.INFO
    assert (record.source_id, record.fetched, record.new, record.duplicate) == (7, 2, 2, 0)
    assert record.attempts == 1
    assert isinstance(record.duration_ms, int) and record.duration_ms >= 0
    assert "s3cr3t" not in repr(record.__dict__)


async def test_source_that_succeeds_after_retries_records_the_attempts(monkeypatch, collect_log):
    # 두 번 실패하고 세 번째에 성공한 소스 — 결과 합계로는 한 번에 성공한 것과 구분되지 않는다
    calls = 0

    async def fetch(url: str) -> bytes:
        nonlocal calls
        calls += 1
        if calls < 3:
            raise FeedFetchError("timeout")
        return SAMPLE_RSS

    slept = await _collect_one_feed(monkeypatch, fetch)

    assert len(slept) == 2
    [record] = _collect_events(collect_log, "collect_source_done")
    assert record.attempts == 3
    assert not _collect_events(collect_log, "collect_source_failed")  # 끝내 성공했다


async def test_failed_source_reports_how_many_attempts_it_took(monkeypatch, collect_log):
    async def fetch(url: str) -> bytes:
        raise FeedFetchError("timeout")

    await _collect_one_feed(monkeypatch, fetch)

    [record] = _collect_events(collect_log, "collect_source_failed")
    assert record.attempts == 3
    assert not _collect_events(collect_log, "collect_source_done")


# --- collect orchestration -------------------------------------------------


async def test_collect_source_counts_new():
    sink = FakeSink()
    result = await collect_source(source_id=1, feed_url="x", fetch=fake_fetch, sink=sink)
    assert result.fetched == 2
    assert result.new == 2
    assert result.duplicate == 0


async def test_collect_source_is_idempotent_on_rerun():
    # 같은 sink로 두 번 수집 → 두 번째는 전부 중복 (재실행 시 중복 0건, DESIGN §5 idempotency)
    sink = FakeSink()
    await collect_source(source_id=1, feed_url="x", fetch=fake_fetch, sink=sink)
    second = await collect_source(source_id=1, feed_url="x", fetch=fake_fetch, sink=sink)
    assert second.new == 0
    assert second.duplicate == 2
    assert len(sink.rows) == 2


async def test_collect_source_does_not_send_known_items_to_the_sink():
    # 이미 있는 글은 조회 한 번으로 걸러지고 INSERT(본문 전송)까지 가지 않는다
    sink = FakeSink()
    await collect_source(source_id=1, feed_url="x", fetch=fake_fetch, sink=sink)
    assert (sink.lookups, sink.insert_attempts) == (1, 2)

    second = await collect_source(source_id=1, feed_url="x", fetch=fake_fetch, sink=sink)

    assert (sink.lookups, sink.insert_attempts) == (2, 2)  # 조회만 한 번 더, INSERT는 0회
    assert (second.new, second.duplicate) == (0, 2)


async def test_collect_source_counts_new_from_the_insert_not_from_the_lookup():
    # 조회는 "없다"고 했지만 그사이 다른 실행이 넣었다 → INSERT가 충돌한다.
    # new는 조회 결과가 아니라 INSERT가 실제로 쓴 행 수여야 한다.
    sink = FakeSink(lookup_sees_nothing=True)
    await collect_source(source_id=1, feed_url="x", fetch=fake_fetch, sink=sink)

    raced = await collect_source(source_id=1, feed_url="x", fetch=fake_fetch, sink=sink)

    assert sink.insert_attempts == 4  # 조회가 못 걸렀으니 INSERT까지 갔다
    assert (raced.new, raced.duplicate) == (0, 2)
    assert len(sink.rows) == 2


async def test_collect_source_skips_the_lookup_for_an_empty_feed():
    async def empty(url: str) -> bytes:
        return (
            b"""<?xml version="1.0"?><rss version="2.0"><channel><title>t</title></channel></rss>"""
        )

    sink = FakeSink()
    result = await collect_source(source_id=1, feed_url="x", fetch=empty, sink=sink)

    assert (result.fetched, result.new, result.duplicate) == (0, 0, 0)
    assert sink.lookups == 0
