"""HTML → 플레인 텍스트. 외부 의존성 없이 stdlib만.

content:encoded 본문에서 태그를 제거해 (1) LLM에 보낼 토큰을 아끼고(DESIGN §5 비용 최적화),
(2) 읽기 시간 글자수 기준을 본문 텍스트로 맞춘다. script/style 내용은 버린다.

블록 요소(p·li·제목 등)의 경계는 줄바꿈으로 남긴다. 경계를 없애면 "첫 문장.둘째"처럼
문장이 붙어 LLM 입력 품질이 떨어지고, 목록 항목이 한 단어로 뭉친다.
"""

import re
from html.parser import HTMLParser

# 줄을 나누는 태그. 여기 없는 태그(b·a·span·code 등 인라인)는 앞뒤 글자를 그대로 붙인다.
_BLOCK_TAGS = frozenset(
    {
        "address", "article", "aside", "blockquote", "br", "caption", "dd", "details",
        "div", "dl", "dt", "figcaption", "figure", "footer", "h1", "h2", "h3", "h4",
        "h5", "h6", "header", "hr", "li", "main", "nav", "ol", "p", "pre", "section",
        "summary", "table", "tbody", "tfoot", "thead", "tr", "ul",
    }
)  # fmt: skip

# 표의 칸은 줄을 나누지 않고 공백으로만 띄운다 — 한 행이 한 줄로 읽히게.
_CELL_TAGS = frozenset({"td", "th"})

# script/style은 파서에 넣기 전에 정규식으로 걷어낸다. HTMLParser는 <script>를 만나면
# </script>가 나올 때까지 전부 스크립트로 취급해서, 닫는 태그가 없으면(잘린 본문 등)
# 뒤따르는 글 전체가 사라진다.
_DROP_PAIR_RE = re.compile(r"<(script|style)\b[^>]*>.*?</\1\s*>", re.IGNORECASE | re.DOTALL)
# 짝이 없는 여는 태그는 태그만 지운다. 그 안의 코드가 텍스트로 섞여 들어오지만,
# 어디까지가 코드인지 알 수 없으므로 글을 통째로 잃는 것보다 낫다고 본 선택이다.
_DROP_OPEN_RE = re.compile(r"<(script|style)\b[^>]*>", re.IGNORECASE)


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        # 줄 단위 조각 목록. 원문 HTML의 개행은 그냥 공백이므로 줄바꿈으로 치지 않고,
        # 블록 태그를 만났을 때만 새 줄을 시작한다.
        self._lines: list[list[str]] = [[]]

    def _boundary(self, tag: str) -> None:
        if tag in _BLOCK_TAGS:
            self._lines.append([])
        elif tag in _CELL_TAGS:
            self._lines[-1].append(" ")

    def handle_starttag(self, tag: str, attrs: list) -> None:
        self._boundary(tag)

    def handle_endtag(self, tag: str) -> None:
        self._boundary(tag)

    def handle_data(self, data: str) -> None:
        self._lines[-1].append(data)

    @property
    def text(self) -> str:
        # 줄 안의 연속 공백은 하나로 접고, 빈 줄은 버린다(중첩 블록이 만든 빈 줄 포함).
        lines = (" ".join("".join(parts).split()) for parts in self._lines)
        return "\n".join(line for line in lines if line)


def html_to_text(html: str) -> str:
    html = _DROP_OPEN_RE.sub("", _DROP_PAIR_RE.sub("", html))
    parser = _TextExtractor()
    parser.feed(html)
    parser.close()  # 버퍼에 남은 꼬리 텍스트("a < b"로 끝나는 본문 등)까지 내보낸다
    return parser.text
