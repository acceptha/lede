"""LLM 구조화 출력 스키마 (DESIGN §5: 출력은 JSON으로 받아 파싱).

읽기 시간은 여기 없다 — LLM에 묻지 않고 글자수÷속도로 직접 계산한다.
keywords는 정규화 전 원본. 저장 직전에 normalize_keywords를 태운다.
"""

from pydantic import BaseModel, Field, field_validator


class LLMSummary(BaseModel):
    summary_lines: list[str] = Field(..., description="3줄 요약")
    keywords: list[str] = Field(default_factory=list, description="핵심 키워드(정규화 전)")

    @field_validator("summary_lines")
    @classmethod
    def _require_content(cls, lines: list[str]) -> list[str]:
        """빈 줄을 걷어내고, 남는 게 없으면 거부한다.

        요약은 한 번 저장되면 다시 만들지 않는다(캐싱). 빈 요약이 통과하면 그 글은
        영원히 빈 채로 남으므로, 저장 전 마지막 관문인 여기서 막는다.
        """
        cleaned = [line.strip() for line in lines if line.strip()]
        if not cleaned:
            raise ValueError("summary_lines가 비어 있음")
        return cleaned
