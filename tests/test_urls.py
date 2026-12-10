"""URL 정규화 단위 테스트 — 같은 글을 가리키는 표기 차이를 하나로 접는지.

정규화된 URL은 contents.original_url UNIQUE의 키다(DESIGN §7). 여기서 접히지 않는
표기 차이는 곧 "같은 글이 두 번 수집되는 길"이므로, 접지 않는 경우도 현재 동작으로 고정해 둔다.
"""

import pytest

from app.collect.urls import normalize_url


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # 추적 쿼리 제거
        (
            "https://toss.tech/article/1?utm_source=rss&utm_medium=feed#top",
            "https://toss.tech/article/1",
        ),
        ("https://e.com/post?id=7&fbclid=abc", "https://e.com/post?id=7"),
        ("https://e.com/post?gclid=abc&id=7", "https://e.com/post?id=7"),
        # 추적 키는 대소문자를 가리지 않는다
        ("https://e.com/a?UTM_SOURCE=x&id=1", "https://e.com/a?id=1"),
        ("https://e.com/a?Utm_Campaign=x", "https://e.com/a"),
        ("https://e.com/a?GCLID=1&FbClid=2", "https://e.com/a"),
        # utm_ 접두사만 추적으로 본다 — "utm" 자체나 비슷한 이름은 의미 있는 쿼리
        ("https://e.com/a?utm=1&utmost=2", "https://e.com/a?utm=1&utmost=2"),
        # fragment 제거
        ("https://e.com/a#section-2", "https://e.com/a"),
        ("https://e.com/a?id=1#top", "https://e.com/a?id=1"),
        # scheme·host만 소문자화, 경로·쿼리 값의 대소문자는 글의 정체성이라 유지
        ("HTTPS://D2.Naver.com/Helloworld/1", "https://d2.naver.com/Helloworld/1"),
        ("https://E.COM/a?Id=AbC", "https://e.com/a?Id=AbC"),
        # 경로 끝 슬래시 제거
        ("https://e.com/a/", "https://e.com/a"),
        ("https://e.com/a//", "https://e.com/a"),
        ("https://e.com/", "https://e.com"),
        ("https://e.com/a/?id=1", "https://e.com/a?id=1"),
        # 주변 공백, 빈 쿼리
        ("  https://e.com/a \n", "https://e.com/a"),
        ("https://e.com/a?", "https://e.com/a"),
        ("https://e.com/a?k=", "https://e.com/a?k="),  # 값이 빈 쿼리는 유지
    ],
)
def test_normalize_url(raw, expected):
    assert normalize_url(raw) == expected


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("https://e.com/a/", "https://e.com/a"),
        ("https://E.com/a", "https://e.com/a"),
        ("https://e.com/a?utm_source=x", "https://e.com/a#frag"),
    ],
)
def test_equivalent_urls_collapse(left, right):
    assert normalize_url(left) == normalize_url(right)


@pytest.mark.parametrize(
    ("left", "right"),
    [
        # 쿼리 파라미터 순서를 정렬하지 않는다 → 순서만 다른 같은 글이 두 URL로 남는다
        ("https://e.com/a?a=1&b=2", "https://e.com/a?b=2&a=1"),
        # 기본 포트(:443, :80)를 떼지 않는다
        ("https://e.com:443/a", "https://e.com/a"),
        ("http://e.com:80/a", "http://e.com/a"),
        # scheme·www 차이는 접지 않는다
        ("http://e.com/a", "https://e.com/a"),
        ("https://www.e.com/a", "https://e.com/a"),
    ],
)
def test_known_non_collapsing_variants_are_pinned(left, right):
    # 현재 동작 고정 — 중복 차단의 알려진 구멍이다. 접기로 결정하면 이 행을 위 테스트로 옮긴다.
    # (같은 피드가 같은 글을 이렇게 다르게 내보낼 때만 문제가 되고, 본문이 같으면
    #  content_hash가 한 번 더 막는다.)
    assert normalize_url(left) != normalize_url(right)


@pytest.mark.parametrize(
    "raw",
    [
        "https://E.com/a/?utm_campaign=x&k=v#f",
        "HTTPS://D2.Naver.com/Helloworld/1/",
        "https://e.com/a?q=a%20b&UTM_Source=x",
        "https://e.com:443/",
    ],
)
def test_is_idempotent(raw):
    once = normalize_url(raw)
    assert normalize_url(once) == once
