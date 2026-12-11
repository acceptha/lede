"""html_to_text 단위 테스트 — 이 출력이 LLM 입력이자 읽기 시간 글자수의 기준이다."""

import time

import pytest

from app.text import html_to_text


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        ("<p>첫 문장.</p><p>둘째</p>", "첫 문장.\n둘째"),
        ("<ul><li>a</li><li>b</li></ul>", "a\nb"),
        ("<h2>제목</h2><p>본문</p>", "제목\n본문"),
        ("<div>위</div><div>아래</div>", "위\n아래"),
        ("첫 줄<br>둘째 줄<br/>셋째 줄", "첫 줄\n둘째 줄\n셋째 줄"),
        ("<blockquote>인용</blockquote>뒤", "인용\n뒤"),
        ("앞<hr>뒤", "앞\n뒤"),
        # 대문자 태그도 같은 태그다
        ("<P>가</P><P>나</P>", "가\n나"),
        # 표: 행은 줄로, 칸은 공백으로
        (
            "<table><tr><td>이름</td><td>값</td></tr><tr><td>a</td><td>1</td></tr></table>",
            "이름 값\na 1",
        ),
    ],
)
def test_block_boundaries_become_newlines(html: str, expected: str) -> None:
    # 경계가 사라지면 "첫 문장.둘째"처럼 붙어 LLM 입력이 망가진다
    assert html_to_text(html) == expected


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        ("안녕 <b>세계</b>", "안녕 세계"),
        # 단어 중간의 인라인 태그는 글자를 떼어놓지 않는다
        ("Fast<b>API</b>와 <code>Arq</code>", "FastAPI와 Arq"),
        ('<a href="https://example.com">링크</a>를 누른다', "링크를 누른다"),
        ("<span>가</span><span>나</span><em>다</em>", "가나다"),
        ("<p>문단 안의 <strong>강조</strong>와 <i>기울임</i></p>", "문단 안의 강조와 기울임"),
    ],
)
def test_inline_tags_do_not_split_text(html: str, expected: str) -> None:
    assert html_to_text(html) == expected


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        ("R&amp;D &lt;b&gt; &quot;인용&quot;", 'R&D <b> "인용"'),
        ("가&nbsp;나", "가 나"),  # nbsp도 공백으로 접힌다
        ("&#44032;&#x1F600;", "가😀"),
        ("a &copy; b", "a © b"),
    ],
)
def test_entities_are_decoded(html: str, expected: str) -> None:
    assert html_to_text(html) == expected


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        ("<div>안녕<script>alert(1)</script> 세계</div>", "안녕 세계"),
        ("<style>p { color: red; }</style><p>본문</p>", "본문"),
        ('<SCRIPT type="text/javascript">var a = "<p>가짜</p>";</SCRIPT><p>본문</p>', "본문"),
        ("<p>앞</p><script>a()</script><p>가운데</p><style>b{}</style><p>뒤</p>", "앞\n가운데\n뒤"),
        ("<script>\nline1();\nline2();\n</script >본문", "본문"),
        ("<!-- 주석 --><p>본문</p>", "본문"),
    ],
)
def test_script_and_style_content_is_dropped(html: str, expected: str) -> None:
    assert html_to_text(html) == expected


@pytest.mark.parametrize("tag", ["script", "style"])
def test_unclosed_drop_tag_does_not_erase_following_article(tag: str) -> None:
    # 닫는 태그가 없으면 어디까지가 코드인지 알 수 없다. 코드 조각이 텍스트로 섞이는 것은
    # 감수하고, 뒤따르는 글이 통째로 사라지지 않는 쪽을 고정한다.
    text = html_to_text(f"<p>앞 문단</p><{tag}>x = 1;<p>뒤 문단</p>")
    assert text == "앞 문단\nx = 1;\n뒤 문단"


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        # 닫는 태그는 이름이 같은 것만 짝이다 — </style>은 <script>를 닫지 못한다
        ("<script>a</style>b</script>본문", "본문"),
        # 짝 없는 <script> 뒤의 <style> 쌍은 그대로 지워진다
        ("<script>가<style>p{}</style>나", "가나"),
        # 짝 없는 태그가 여러 개여도 각각 태그만 지워지고 글은 남는다
        ("<script>가<script>나<style>다", "가나다"),
        # `>`가 없는 여는 태그(잘린 본문)는 지울 태그가 완성되지 않았다 — 앞의 글은 남는다
        ("<p>본문</p><script src=", "본문"),
        # 쌍을 지운 자리에서 앞뒤가 붙어 생긴 여는 태그도 지운다(파서가 뒷글을 삼키지 않게)
        ("<scr<script>x</script>ipt>본문", "본문"),
        # 이름이 script로 시작할 뿐인 태그는 대상이 아니다
        ("<scripts>가</scripts>", "가"),
    ],
)
def test_drop_tag_edge_cases(html: str, expected: str) -> None:
    assert html_to_text(html) == expected


# --- 적대적 입력에서도 입력 길이에 비례하는 시간 -------------------------------
# html_to_text는 async 잡 안에서 도는 동기 CPU 작업이다. 느려지면 이벤트 루프가 멈춰
# Arq 잡 타임아웃도 발동하지 못한다. 예전 정규식은 닫히지 않은 여는 태그가 많으면
# 길이의 제곱으로 느려졌다(실측: 16 KB 0.10초 → 64 KB 1.56초 → 256 KB 25.1초).

_ADVERSARIAL_UNITS = [
    pytest.param("<script>x ", id="unclosed-script"),  # 예전 256 KB에 25.1초
    pytest.param("<script a ", id="script-without-gt"),  # 예전 256 KB에 6.5초
    pytest.param("<style>x ", id="unclosed-style"),
    pytest.param("<script><style x ", id="mixed"),
    pytest.param("</script >", id="closers-only"),
]


def _elapsed(html: str) -> float:
    start = time.perf_counter()
    html_to_text(html)
    return time.perf_counter() - start


@pytest.mark.parametrize("unit", _ADVERSARIAL_UNITS)
def test_adversarial_256kb_input_finishes_quickly(unit: str) -> None:
    html = unit * (256 * 1024 // len(unit))
    # 지금은 0.05초 안팎이다. 2초는 느린 CI에서도 흔들리지 않을 만큼 넉넉하게 잡은
    # 값이고, 그래도 예전 구현(25.1초·6.5초)은 확실히 걸린다.
    assert _elapsed(html) < 2.0


@pytest.mark.parametrize("unit", _ADVERSARIAL_UNITS[:2])
def test_time_grows_linearly_with_input_length(unit: str) -> None:
    # 길이를 16배로 늘리면 선형은 시간이 약 16배, 제곱은 약 256배가 된다. 기준은 100배.
    #
    # 배수를 크게 잡는 이유: 선형 알고리즘도 입력이 CPU 캐시를 벗어나면 바이트당 시간이
    # 늘어난다. 공유 CI 러너에서 512 KB → 2 MB(4배)가 두 번 연속 10.0배로 재졌다 — 길이
    # 비례보다 2.5배 느린 것이고, 4배·기준 10배이던 때는 그것만으로 실패했다(코드는 그대로).
    # 16배면 그 효과를 다 얹어도 40배 안팎이라 기준까지 2.5배, 제곱(256배)은 기준의 2.5배
    # 위다. 제곱 회귀를 잡는 일차 방어선은 위의 절대 시간 테스트이고, 이 테스트는 "느리지만
    # 1초 안에는 끝나는" 초선형 회귀를 보는 보조다.
    # 한 번의 측정은 다른 프로세스에 밀려 튈 수 있으므로 여러 번 중 가장 빠른 값끼리
    # 비교한다. 작은 쪽은 값이 작아 잡음에 더 민감하므로 더 많이 잰다.
    small = unit * (256 * 1024 // len(unit))
    large = small * 16
    fastest_small = min(_elapsed(small) for _ in range(5))
    fastest_large = min(_elapsed(large) for _ in range(2))
    assert fastest_large < fastest_small * 100


def test_nested_lists_keep_each_item_on_its_own_line() -> None:
    html = "<ul><li>과일<ul><li>사과</li><li>배</li></ul></li><li>채소</li></ul>"
    # 중첩 블록이 겹쳐도 빈 줄이 생기지 않는다
    assert html_to_text(html) == "과일\n사과\n배\n채소"


@pytest.mark.parametrize(
    "html", ["", "   \n\t ", "<p></p>", "<div><br></div>", "<script>x</script>"]
)
def test_empty_input_yields_empty_string(html: str) -> None:
    assert html_to_text(html) == ""


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        ("  가   나\t\t다  ", "가 나 다"),
        # 원문 HTML의 개행은 공백일 뿐 줄바꿈이 아니다
        ("<p>한 문단이\n  여러 줄에\n걸쳐 있다</p>", "한 문단이 여러 줄에 걸쳐 있다"),
        ("<p> 가 </p>\n\n\n<p> 나 </p>", "가\n나"),
        ("<div><div><p>깊은 중첩</p></div></div><p>다음</p>", "깊은 중첩\n다음"),
        ("가<br><br><br>나", "가\n나"),
    ],
)
def test_whitespace_is_collapsed(html: str, expected: str) -> None:
    assert html_to_text(html) == expected


def test_plain_text_passes_through() -> None:
    assert html_to_text("태그 없는 본문 a < b") == "태그 없는 본문 a < b"
