"""URL 정규화 — 같은 글을 가리키는 표기 차이를 하나로 접는다 (DESIGN §7 중복 제거).

content_hash는 "본문이 같은 글"을 막고, 정규화된 URL은 "주소가 같은 글"을 막는다.
원문이 오탈자 수정 등으로 조금 바뀌면 해시는 달라지지만 URL은 그대로라, URL까지
봐야 같은 글을 다시 요약·수록하지 않는다.
"""

from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

# 유입 경로 추적용 쿼리 — 글의 정체성과 무관하므로 버린다.
_TRACKING_PREFIXES = ("utm_",)
_TRACKING_KEYS = {"fbclid", "gclid"}


def _is_tracking(key: str) -> bool:
    lowered = key.lower()
    return lowered in _TRACKING_KEYS or lowered.startswith(_TRACKING_PREFIXES)


def normalize_url(url: str) -> str:
    """scheme·host 소문자화, fragment·추적 쿼리 제거, 경로 끝 슬래시 제거."""
    parts = urlsplit(url.strip())
    query = urlencode(
        [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not _is_tracking(k)]
    )
    path = parts.path.rstrip("/")
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, query, ""))
