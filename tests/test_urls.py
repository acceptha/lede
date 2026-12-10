"""URL 정규화 단위 테스트 — 같은 글을 가리키는 표기 차이를 하나로 접는지."""

from app.collect.urls import normalize_url


def test_strips_tracking_query_and_fragment():
    assert (
        normalize_url("https://toss.tech/article/1?utm_source=rss&utm_medium=feed#top")
        == "https://toss.tech/article/1"
    )


def test_keeps_meaningful_query():
    assert normalize_url("https://e.com/post?id=7&fbclid=abc") == "https://e.com/post?id=7"


def test_lowercases_scheme_and_host_but_not_path():
    assert normalize_url("HTTPS://D2.Naver.com/Helloworld/1") == "https://d2.naver.com/Helloworld/1"


def test_trailing_slash_is_ignored():
    assert normalize_url("https://e.com/a/") == normalize_url("https://e.com/a")


def test_is_idempotent():
    once = normalize_url("https://E.com/a/?utm_campaign=x&k=v#f")
    assert normalize_url(once) == once
