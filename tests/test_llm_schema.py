"""LLM 출력 스키마 단위 테스트 — 빈 요약이 저장(영구 캐시)되기 전에 막는지."""

import pytest
from pydantic import ValidationError

from app.llm.schema import LLMSummary


def test_blank_lines_are_dropped():
    summary = LLMSummary(summary_lines=[" 첫째 ", "", "  ", "둘째"], keywords=[])
    assert summary.summary_lines == ["첫째", "둘째"]


@pytest.mark.parametrize("lines", [[], ["", "   "]])
def test_empty_summary_is_rejected(lines):
    with pytest.raises(ValidationError):
        LLMSummary(summary_lines=lines, keywords=["x"])
