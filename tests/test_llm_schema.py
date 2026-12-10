"""LLM 출력 스키마 단위 테스트 — 빈 요약이 저장(영구 캐시)되기 전에 막는지.

스키마가 "실제로 강제하는 것"과 "강제하지 않는 것"을 둘 다 적는다. 강제하지 않는 쪽은
의도인지 구멍인지와 별개로 현재 동작을 고정해, 바뀔 때 눈에 띄게 한다.
"""

import pytest
from pydantic import ValidationError

from app.llm.schema import LLMSummary

# --- summary_lines: 강제하는 것 ----------------------------------------------


def test_blank_lines_are_dropped():
    summary = LLMSummary(summary_lines=[" 첫째 ", "", "  ", "둘째"], keywords=[])
    assert summary.summary_lines == ["첫째", "둘째"]


@pytest.mark.parametrize(
    "lines",
    [
        [],
        [""],
        ["", "   "],
        ["\t", "\n", "　"],  # 탭·개행·전각 공백만 있는 줄도 빈 줄이다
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
        LLMSummary(summary_lines=lines, keywords=[])


# --- summary_lines: 강제하지 않는 것 (현재 동작 고정) --------------------------


@pytest.mark.parametrize("count", [1, 2, 3, 4, 10])
def test_summary_line_count_is_not_enforced(count):
    # DESIGN·필드 설명은 "3줄 요약"이지만 스키마는 줄 수를 세지 않는다 — 1줄도 10줄도 통과.
    # 줄 수는 프롬프트에만 맡겨져 있다. 강제하기로 하면 이 테스트를 고친다.
    lines = [f"줄 {i}" for i in range(count)]
    assert LLMSummary(summary_lines=lines).summary_lines == lines


def test_newline_inside_a_line_is_kept():
    # 한 항목 안의 개행은 쪼개지 않는다 → 저장 시 "\n".join 하면 줄 수가 늘어난다
    assert LLMSummary(summary_lines=["첫째\n둘째"]).summary_lines == ["첫째\n둘째"]


# --- keywords ----------------------------------------------------------------


def test_keywords_default_to_empty_list():
    assert LLMSummary(summary_lines=["x"]).keywords == []


def test_empty_keywords_are_allowed():
    # 키워드가 없어도 요약은 유효하다 — 점수가 0이 되어 다이제스트에서 빠질 뿐
    assert LLMSummary(summary_lines=["x"], keywords=[]).keywords == []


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


def test_keywords_are_kept_raw_not_normalized():
    # 스키마는 정규화하지 않는다(모듈 docstring) — 저장 직전 normalize_keywords가 담당.
    # 대소문자·별칭·공백·빈 값·중복이 그대로 남는다
    raw = ["Docker", "도커", "  AWS   Lambda ", "", "   ", "Docker"]
    assert LLMSummary(summary_lines=["x"], keywords=raw).keywords == raw


# --- 여분 필드 ----------------------------------------------------------------


def test_extra_fields_are_ignored():
    # LLM이 시키지 않은 필드를 덧붙여도 거부하지 않고 버린다. 읽기 시간은 LLM 값이 아니라
    # 글자수로 계산하므로(DESIGN §5), reading_time이 와도 모델에 실리지 않아야 한다
    summary = LLMSummary.model_validate_json(
        '{"summary_lines": ["x"], "keywords": ["a"], "reading_time": 99, "title": "t"}'
    )
    assert summary.model_dump() == {"summary_lines": ["x"], "keywords": ["a"]}
    assert not hasattr(summary, "reading_time")
