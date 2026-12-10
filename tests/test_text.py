"""html_to_text 단위 테스트 — 이 출력이 LLM 입력이자 읽기 시간 글자수의 기준이다."""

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
