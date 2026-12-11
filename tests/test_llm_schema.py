"""LLM 출력 스키마 단위 테스트 — 쓸 수 없는 요약이 저장(영구 캐시)되기 전에 막는지.

스키마는 "고쳐서 받는 것"과 "거부하는 것"을 나눈다(app/llm/schema.py 모듈 docstring).
거부는 영구 오류가 되어 dead-letter에 쌓이고 temperature 0에서는 재시도해도 같은 출력이라
park로 끝나므로, 뜻이 온전한 출력은 거부하지 않고 고치는지를 함께 확인한다.
"""

import pytest
from pydantic import ValidationError

from app.llm.schema import (
    MAX_KEYWORDS,
    MAX_SUMMARY_LINE_CHARS,
    MAX_SUMMARY_LINES,
    LLMSummary,
)


def _summary(lines, keywords=("x",)):
    return LLMSummary(summary_lines=lines, keywords=list(keywords))


# --- summary_lines: 강제하는 것 ----------------------------------------------


def test_blank_lines_are_dropped():
    summary = LLMSummary(summary_lines=[" 첫째 ", "", "  ", "둘째"], keywords=["x"])
    assert summary.summary_lines == ["첫째", "둘째"]


@pytest.mark.parametrize(
    "lines",
    [
        [],
        [""],
        ["", "   "],
        ["\t", "\n", "　"],  # 탭·개행·전각 공백만 있는 줄도 빈 줄이다
        ["\u200b"],  # 폭 없는 문자뿐인 줄은 보이지 않는 요약이다
        ["\u200b \ufeff", "\n\u200d\n"],
    ],
)
def test_empty_summary_is_rejected(lines):
    with pytest.raises(ValidationError):
        LLMSummary(summary_lines=lines, keywords=["x"])


def test_summary_lines_is_required():
    with pytest.raises(ValidationError):
        LLMSummary(keywords=["x"])  # type: ignore[call-arg]


@pytest.mark.parametrize(
    "lines",
    [
        None,
        "한 줄짜리 문자열",  # 리스트가 아닌 문자열 — 글자 단위로 쪼개 받지 않는다
        [1, 2, 3],
        [None],
        {"0": "첫째"},
    ],
)
def test_summary_lines_wrong_type_is_rejected(lines):
    with pytest.raises(ValidationError):
        LLMSummary(summary_lines=lines, keywords=["x"])


# --- summary_lines: 고쳐서 받는 것 --------------------------------------------


@pytest.mark.parametrize("count", [1, 2, 3])
def test_one_to_three_lines_are_kept(count):
    # 3줄이 목표지만 1~2줄도 받는다 — 두 문장뿐인 글에 3줄을 강제하면 지어내거나 park된다
    lines = [f"줄 {i}" for i in range(count)]
    assert _summary(lines).summary_lines == lines


@pytest.mark.parametrize("count", [4, 10])
def test_lines_beyond_three_are_dropped(count):
    lines = [f"줄 {i}" for i in range(count)]
    assert _summary(lines).summary_lines == lines[:MAX_SUMMARY_LINES] == ["줄 0", "줄 1", "줄 2"]


@pytest.mark.parametrize(
    ("lines", "expected"),
    [
        (["a\nb\nc"], ["a", "b", "c"]),  # 한 항목에 세 줄을 몰아 쓴 출력
        (["a\n\nb"], ["a", "b"]),  # 안쪽 빈 줄 — 이메일에 빈 목록 항목으로 그려지던 것
        (["a\r\nb"], ["a", "b"]),
        (["첫째\n둘째", "셋째", "넷째"], ["첫째", "둘째", "셋째"]),  # 쪼갠 뒤에 3줄을 센다
        (["  a  \n  ", "\n b"], ["a", "b"]),
    ],
)
def test_newlines_inside_an_item_are_split(lines, expected):
    summary = _summary(lines)
    assert summary.summary_lines == expected
    # 저장 형태("\n".join)의 줄 수가 summary_lines의 길이와 같다 — 빈 줄이 생기지 않는다
    assert "\n".join(summary.summary_lines).split("\n") == expected


def test_zero_width_characters_are_removed_from_lines():
    assert _summary(["\u200b첫째\ufeff", "\u200b", "둘\u200c째"]).summary_lines == ["첫째", "둘째"]


def test_overlong_line_is_truncated_not_rejected():
    # 2만 자 한 줄(본문을 통째로 되뇌인 출력)도 거부하지 않고 자른다 — 앞부분은 쓸 수 있다
    summary = _summary(["가" * 20_000, "둘째"])
    first = summary.summary_lines[0]
    assert len(first) == MAX_SUMMARY_LINE_CHARS
    assert first.endswith("…")
    assert first.startswith("가" * (MAX_SUMMARY_LINE_CHARS - 1))
    assert summary.summary_lines[1] == "둘째"


def test_line_at_the_length_limit_is_untouched():
    line = "가" * MAX_SUMMARY_LINE_CHARS
    assert _summary([line]).summary_lines == [line]


# --- keywords ----------------------------------------------------------------


def test_keywords_are_required():
    # 기본값(빈 목록)으로 통과하면 키워드 0개 요약이 캐시된다
    with pytest.raises(ValidationError):
        LLMSummary(summary_lines=["x"])  # type: ignore[call-arg]


@pytest.mark.parametrize(
    "keywords",
    [
        [],
        [""],
        ["", " ", "\u200b"],  # 예전에는 ['\u200b'] 하나가 남아 통과했다
        ["\t", "\ufeff"],
    ],
)
def test_zero_keywords_after_normalization_is_rejected(keywords):
    # 키워드 0개 → Jaccard가 항상 0 → 어떤 관심사에도 뽑히지 않는 요약이 영구 캐시된다.
    # 영구 오류로 드러나야 dead-letter에 남아 운영자가 볼 수 있다
    with pytest.raises(ValidationError):
        LLMSummary(summary_lines=["x"], keywords=keywords)


@pytest.mark.parametrize(
    "keywords",
    [
        None,
        "docker",  # 리스트가 아닌 문자열
        "docker, python",
        [1, 2],
        ["docker", None],
        [["docker"]],
        {"docker": 1},
    ],
)
def test_keywords_wrong_type_is_rejected(keywords):
    with pytest.raises(ValidationError):
        LLMSummary(summary_lines=["x"], keywords=keywords)


def test_keywords_are_normalized_with_the_shared_function():
    # user_interests와 같은 함수(app/keywords.py)를 탄다 — 대소문자·별칭·공백·전각·폭 없는
    # 문자가 접히고, 빈 값과 중복은 빠지고, 첫 등장 순서는 남는다 (CLAUDE.md 절대 규칙 6)
    raw = ["Docker", "도커", "  AWS   Lambda ", "", "   ", "Docker", "Ｐｙｔｈｏｎ", "\u200bCI/CD"]
    assert _summary(["x"], raw).keywords == ["docker", "aws lambda", "python", "ci/cd"]


@pytest.mark.parametrize("count", [1, 5, MAX_KEYWORDS])
def test_keywords_up_to_the_limit_are_kept(count):
    keywords = [f"k{i}" for i in range(count)]
    assert _summary(["x"], keywords).keywords == keywords


def test_keywords_beyond_the_limit_keep_the_first_ones():
    # 40개짜리 출력은 거부하지 않고 앞 8개만 남긴다 — 합집합이 커지면 Jaccard가 깎인다
    keywords = [f"k{i}" for i in range(40)]
    assert _summary(["x"], keywords).keywords == keywords[:MAX_KEYWORDS]


def test_keyword_limit_counts_after_dedup():
    # 중복을 걷어낸 뒤에 센다 — 같은 키워드 반복이 뒤쪽의 다른 키워드를 밀어내지 않는다
    keywords = ["Docker"] * 10 + [f"k{i}" for i in range(7)]
    assert _summary(["x"], keywords).keywords == ["docker"] + [f"k{i}" for i in range(7)]


# --- 여분 필드 ----------------------------------------------------------------


def test_extra_fields_are_ignored():
    # LLM이 시키지 않은 필드를 덧붙여도 거부하지 않고 버린다. 읽기 시간은 LLM 값이 아니라
    # 글자수로 계산하므로(DESIGN §5), reading_time이 와도 모델에 실리지 않아야 한다
    summary = LLMSummary.model_validate_json(
        '{"summary_lines": ["x"], "keywords": ["a"], "reading_time": 99, "title": "t"}'
    )
    assert summary.model_dump() == {"summary_lines": ["x"], "keywords": ["a"]}
    assert not hasattr(summary, "reading_time")


# --- 저장할 수 없는 문자 (NUL·짝 없는 서로게이트) --------------------------------
# Postgres는 NUL을 text·jsonb에 넣지 못하고, 짝 없는 서로게이트는 UTF-8로 인코딩되지 않는다.
# 통과시키면 요약 INSERT가 실패한다 — 지우면 온전한 요약이므로 거부하지 않고 고친다.


def test_nul_is_removed_from_lines_and_keywords():
    summary = _summary(["첫\x00째 줄", "\x00둘째"], ["do\x00cker", "python"])
    assert summary.summary_lines == ["첫째 줄", "둘째"]
    assert summary.keywords == ["docker", "python"]


def test_nul_written_as_a_json_escape_is_removed():
    # Ollama 경로: 모델이 JSON 문자열 안에 \\u0000을 적으면 파싱 뒤 실제 NUL이 된다
    summary = LLMSummary.model_validate_json(
        '{"summary_lines": ["a\\u0000b"], "keywords": ["k\\u0000"]}'
    )
    assert summary.model_dump() == {"summary_lines": ["ab"], "keywords": ["k"]}


def test_unpaired_surrogates_are_removed_instead_of_rejected():
    # Anthropic 경로: tool input은 이미 파싱된 dict라 짝 없는 서로게이트가 str에 들어올 수
    # 있다. pydantic의 str 검증은 그런 문자열을 거부하므로, 그 전에(mode="before") 지운다.
    summary = LLMSummary.model_validate(
        {"summary_lines": ["요약\ud83d 끝"], "keywords": ["docker\udc00"]}
    )
    assert summary.summary_lines == ["요약 끝"]
    assert summary.keywords == ["docker"]
    "\n".join(summary.summary_lines).encode("utf-8")  # 저장 가능한 문자열인지


def test_valid_astral_characters_are_kept():
    # 지우는 것은 "짝 없는" 서로게이트뿐이다. 정상 이모지(파이썬 str에서는 한 글자)는 남는다
    assert _summary(["출시 🚀 완료"]).summary_lines == ["출시 🚀 완료"]


def test_line_of_only_unstorable_characters_counts_as_empty():
    with pytest.raises(ValidationError):
        _summary(["\x00", "\x00\x00"])


@pytest.mark.parametrize("bad", ["not a list", {"a": 1}, [1, 2], None])
def test_non_string_lists_still_fail_validation(bad):
    # 문자 정리는 타입 검증보다 먼저 돌지만, 타입 오류를 삼키거나 다른 예외로 바꾸지 않는다
    with pytest.raises(ValidationError):
        LLMSummary.model_validate({"summary_lines": bad, "keywords": ["k"]})
