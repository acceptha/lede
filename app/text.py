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

# script/style은 파서에 넣기 전에 걷어낸다. HTMLParser는 <script>를 만나면
# </script>가 나올 때까지 전부 스크립트로 취급해서, 닫는 태그가 없으면(잘린 본문 등)
# 뒤따르는 글 전체가 사라진다.
#
# 규칙은 두 단계다(아래 _drop_pairs → _drop_open_tags):
# 1. 여는 태그부터 가장 가까운 같은 이름의 닫는 태그까지를 통째로 지운다.
# 2. 짝이 없는 여는 태그는 태그만 지운다. 그 안의 코드가 텍스트로 섞여 들어오지만,
#    어디까지가 코드인지 알 수 없으므로 글을 통째로 잃는 것보다 낫다고 본 선택이다.
#
# 예전에는 이 두 단계를 정규식 두 개로 했다:
#   <(script|style)\b[^>]*>.*?</\1\s*>   와   <(script|style)\b[^>]*>
# 결과는 같지만, 닫는 태그가 없는 여는 태그가 많으면 여는 태그마다 문서 끝까지 훑고
# 실패하기를 반복해 입력 길이의 제곱으로 느려졌다. 실측(닫히지 않은 <script> 반복):
# 16 KB 0.10초 → 64 KB 1.56초 → 256 KB 25.1초 (길이 4배에 시간 16배). `>`조차 없는
# `<script ` 반복은 256 KB에 6.5초. Atom type="text" 본문은 feedparser가 정리하지 않고
# 그대로 넘기므로 실제 경로로 들어온다(64 KB 본문 1.49초).
# 이 함수는 async 잡 안에서 도는 동기 CPU 작업이라, 도는 동안 이벤트 루프가 멈추고
# Arq의 잡 타임아웃도 발동하지 못한다(CLAUDE.md 절대 규칙 4). 그래서 "같은 곳을 두 번
# 훑지 않는" 전진 스캔으로 바꿨다 — 시간이 입력 길이에 비례한다.
#
# 정규식은 태그 이름을 찾는 데만 쓴다(문서 끝까지 가는 `[^>]*`·`.*?`가 없다).
# 그룹을 둘로 나눈 것은 어느 태그인지 lastindex로 알기 위해서다.
# 대소문자는 IGNORECASE 대신 글자 집합으로 적었다. 유니코드 IGNORECASE는 `s`가 `ſ`(U+017F,
# 긴 s)와도 같다고 보는데, HTMLParser에게 `<ſcript>`는 script 태그가 아니다(그냥 모르는
# 태그라 내용이 사라지지 않는다) — 파서가 script로 보는 것만 여기서 걷어내면 된다.
_OPEN_NAME_RE = re.compile(r"<(?:([sS][cC][rR][iI][pP][tT])|([sS][tT][yY][lL][eE]))\b")
# lastindex(1=script, 2=style) → 그 태그의 닫는 태그
_CLOSE_RES = {
    1: re.compile(r"</[sS][cC][rR][iI][pP][tT]\s*>"),
    2: re.compile(r"</[sS][tT][yY][lL][eE]\s*>"),
}


def _drop_pairs(html: str) -> str:
    """<script>…</script>, <style>…</style> 쌍을 내용째 지운다. 짝 없는 여는 태그는 남긴다.

    선형인 이유 — 문서 끝까지 가는 탐색 두 가지를 각각 한 번씩만 하게 만든다:
    - 여는 태그의 `>` 찾기: 찾은 위치를 기억해 두고, 아직 그 앞에 있으면 다시 찾지 않는다.
      `>`가 더 없으면 뒤에 완성된 태그가 있을 수 없으므로 거기서 끝낸다.
    - 닫는 태그 찾기: 찾으면 그 뒤로 건너뛰므로 훑은 구간이 겹치지 않는다. 못 찾으면
      "이 이름의 닫는 태그는 뒤에 더 없다"를 기억해 같은 이름으로는 다시 찾지 않는다.
    """
    out: list[str] = []
    copied = 0  # html[:copied]까지는 out에 옮겼거나 버렸다
    pos = 0  # 다음 여는 태그를 찾기 시작할 위치
    gt = -1  # 마지막으로 찾은 `>`의 위치
    no_closer: set[int] = set()  # 닫는 태그가 뒤에 더 없다고 확인된 태그(lastindex)
    while len(no_closer) < len(_CLOSE_RES):
        opener = _OPEN_NAME_RE.search(html, pos)
        if opener is None:
            break
        kind = opener.lastindex
        assert kind is not None  # 두 그룹 중 하나는 반드시 잡힌다
        # 짝이 없으면 이 태그는 건드리지 않고 바로 뒤부터 다시 찾는다. 이 여는 태그의
        # 속성 자리에 다른 여는 태그가 들어 있을 수 있어서 `>` 뒤로 건너뛰지 않는다.
        pos = opener.end()
        if kind in no_closer:
            continue
        if gt < opener.end():
            gt = html.find(">", opener.end())
            if gt == -1:
                break
        closer = _CLOSE_RES[kind].search(html, gt + 1)
        if closer is None:
            no_closer.add(kind)
            continue
        out.append(html[copied : opener.start()])
        copied = pos = closer.end()
    out.append(html[copied:])
    return "".join(out)


def _drop_open_tags(html: str) -> str:
    """남은 script/style 여는 태그를 태그만 지운다(뒤따르는 내용은 둔다).

    `>`를 찾으면 그 뒤로 건너뛰고, 못 찾으면 끝내므로 훑은 구간이 겹치지 않는다.
    `>`가 없는 여는 태그(`<script ` 로 끝난 잘린 본문)는 예전과 같이 그대로 둔다.
    """
    out: list[str] = []
    copied = 0
    while True:
        opener = _OPEN_NAME_RE.search(html, copied)
        if opener is None:
            break
        gt = html.find(">", opener.end())
        if gt == -1:
            break
        out.append(html[copied : opener.start()])
        copied = gt + 1
    out.append(html[copied:])
    return "".join(out)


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
    # 두 단계를 따로 돈다. 쌍을 지우면서 앞뒤 조각이 붙어 새 여는 태그가 생길 수 있고
    # (`<scr<script>x</script>ipt>`), 그것까지 지워야 파서가 뒤따르는 글을 삼키지 않는다.
    html = _drop_open_tags(_drop_pairs(html))
    parser = _TextExtractor()
    parser.feed(html)
    parser.close()  # 버퍼에 남은 꼬리 텍스트("a < b"로 끝나는 본문 등)까지 내보낸다
    return parser.text
