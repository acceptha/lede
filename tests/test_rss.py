"""RSS 수집 단위 테스트 — 네트워크·DB·LLM 실호출 0회 (가짜 주입)."""

from datetime import UTC, datetime

import httpx
import pytest

from app.collect.hashing import compute_content_hash
from app.collect.rss import USER_AGENT, FeedFetchError, RawEntry, fetch_feed, parse_feed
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
    """content_hash 집합으로 중복을 흉내내는 가짜 저장소."""

    def __init__(self) -> None:
        self.seen: set[str] = set()
        self.rows: list[dict] = []

    async def add_if_absent(self, *, content_hash: str, **fields) -> bool:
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
