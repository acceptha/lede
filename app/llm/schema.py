"""LLM 구조화 출력 스키마 (DESIGN §5: 출력은 JSON으로 받아 파싱).

읽기 시간은 여기 없다 — LLM에 묻지 않고 글자수÷속도로 직접 계산한다.

이 스키마는 요약이 저장(영구 캐시)되기 전 마지막 관문이다. 원칙은 "뜻이 온전하면 고쳐서
받고, 쓸 것이 없을 때만 거부한다"이다. 거부(ValidationError)는 provider에서 영구 오류
(LLMError)가 되어 dead-letter에 쌓이는데(DESIGN §5 "LLM 오류 분류"), Ollama는 temperature 0
이라 같은 글에는 같은 출력이 나온다 — 조금 어긋난 출력을 거부하면 재시도해도 똑같이
거부되어 그 글은 결국 park된다. 그래서:

- 고쳐서 받는 것: 줄 안의 개행(쪼갠다), 빈 줄·폭 없는 문자(버린다), 3줄 초과(앞 3줄만),
  지나치게 긴 줄(자른다), 키워드 표기·중복(정규화), 키워드 과다(앞 8개만),
  저장할 수 없는 문자(NUL·짝 없는 서로게이트 — 지운다)
- 거부하는 것: 남는 요약 줄이 0개, 남는 키워드가 0개

keywords는 여기서 정규화된다(app/keywords.py — user_interests와 같은 함수, CLAUDE.md
절대 규칙 6). 저장 직전의 normalize_keywords(app/summarize/service.py)는 멱등이라 그대로
두어도 결과가 같다.
"""

import re
from typing import Any

from pydantic import BaseModel, Field, field_validator

from app.keywords import normalize_keywords, remove_zero_width

# Postgres가 받지 못하는 문자: NUL(U+0000)은 text·jsonb 어디에도 넣을 수 없고, 짝 없는
# 서로게이트(U+D800~DFFF)는 UTF-8로 인코딩되지 않는다. JSON 이스케이프(`\u0000`,
# `\ud83d`)로는 적을 수 있어서 모델 출력에 섞여 들어온다. 통과시키면 INSERT가 실패하는데,
# 대기 글은 id 순으로 읽으므로 같은 글이 매 실행의 맨 앞에서 같은 오류를 낸다.
_UNSTORABLE_RE = re.compile("[\x00\ud800-\udfff]")

# 요약 줄 수 상한. 프롬프트는 3줄을 요청한다(PROJECT_PLAN §2.2 "3줄 요약"). 1~2줄은 받는다 —
# 본문이 두 문장뿐인 글에 3줄을 강제하면 모델이 내용을 지어내거나, 거부되어 park된다.
MAX_SUMMARY_LINES = 3

# 요약 한 줄의 글자 수 상한 — 넘으면 거부하지 않고 자른다. 프롬프트가 요청하는 것은
# "한 줄 = 한 문장"이고 한국어 한 문장 요약은 대개 40~120자다. 300자는 그 긴 쪽의 2.5배라
# 정상 요약은 닿지 않고, 닿는다면 모델이 본문을 통째로 되뇌인 경우다(실제로 2만 자 한 줄이
# 통과했다). 상한이 있으면 다이제스트 한 건의 요약이 최대 3 × 300 = 900자로 묶인다.
MAX_SUMMARY_LINE_CHARS = 300

# 키워드 개수 상한. 프롬프트는 3~5개를 요청한다. Jaccard의 분모는 합집합이라
# (DESIGN §5) 키워드가 많을수록 같은 교집합의 점수가 깎인다 — 40개짜리 요약은 관심사와
# 겹쳐도 점수가 바닥이다. 8개는 요청 상한(5)에 여유를 둔 값이고, 넘으면 앞에서부터 남긴다
# (모델은 대개 중요한 것부터 적는다).
MAX_KEYWORDS = 8


class LLMSummary(BaseModel):
    summary_lines: list[str] = Field(
        ...,
        description=(
            "한국어 요약 — 한 줄에 한 문장, 줄 안에 줄바꿈 없이. 프롬프트는 3줄을 요청하고, "
            f"스키마는 1~{MAX_SUMMARY_LINES}줄을 받는다({MAX_SUMMARY_LINES}줄을 넘는 줄은 버리고 "
            f"한 줄은 {MAX_SUMMARY_LINE_CHARS}자에서 자른다)"
        ),
    )
    keywords: list[str] = Field(
        ...,
        description=(
            f"핵심 키워드 — 프롬프트는 3~5개를 요청하고, 스키마는 정규화·중복 제거 후 "
            f"1~{MAX_KEYWORDS}개를 받는다({MAX_KEYWORDS}개를 넘으면 앞에서부터 남긴다)"
        ),
    )

    @field_validator("summary_lines", "keywords", mode="before")
    @classmethod
    def _drop_unstorable(cls, value: Any) -> Any:
        """저장할 수 없는 문자를 타입 검증보다 먼저 지운다 (거부하지 않고 고친다).

        mode="before"인 이유: 짝 없는 서로게이트가 든 문자열은 pydantic의 str 검증에서
        거부된다. 지우면 온전한 요약인데 문자 하나 때문에 글이 park되는 것을 막는다.
        문자열 목록이 아닌 입력은 건드리지 않고 넘긴다 — 타입 오류는 뒤의 검증이 알린다.
        """
        if not isinstance(value, list):
            return value
        return [_UNSTORABLE_RE.sub("", item) if isinstance(item, str) else item for item in value]

    @field_validator("summary_lines")
    @classmethod
    def _clean_lines(cls, lines: list[str]) -> list[str]:
        """줄을 정리해 최대 3줄로 만들고, 남는 게 없으면 거부한다.

        요약은 한 번 저장되면 다시 만들지 않는다(캐싱). 빈 요약이 통과하면 그 글은
        영원히 빈 채로 남으므로, 저장 전 마지막 관문인 여기서 막는다.

        저장은 "\\n".join(summary_lines)이고 이메일은 그것을 줄 단위로 목록에 그린다.
        그래서 한 항목 안의 개행은 여기서 쪼개 둔다 — 안 그러면 `["a\\n\\nb"]`의 빈 줄이
        빈 목록 항목으로 그려진다. 폭 없는 문자만 있는 줄도 보이지 않는 줄이라 빈 줄이다.
        """
        cleaned: list[str] = []
        for item in lines:
            for line in item.splitlines():
                text = remove_zero_width(line).strip()
                if text:
                    cleaned.append(text)
        if not cleaned:
            raise ValueError("summary_lines가 비어 있음")
        return [_truncate(line) for line in cleaned[:MAX_SUMMARY_LINES]]

    @field_validator("keywords")
    @classmethod
    def _normalize_keywords(cls, keywords: list[str]) -> list[str]:
        """정규화·중복 제거 후 최대 8개. 남는 게 없으면 거부한다.

        키워드 0개는 Jaccard가 항상 0이라 그 글은 어떤 관심사에도 뽑히지 않는다. 그런
        요약이 저장되면 캐시되어 다시 요약되지도 않는다 — 조용히 영구 제외되는 것보다
        영구 오류로 드러나 dead-letter에 남는 편이 낫다(운영자가 보고 풀 수 있다).
        개수는 정규화 "뒤"에 센다: `["", " ", "\\u200b"]`는 3개가 아니라 0개다.
        """
        normalized = normalize_keywords(keywords)
        if not normalized:
            raise ValueError("정규화하면 남는 키워드가 없음")
        return normalized[:MAX_KEYWORDS]


def _truncate(line: str) -> str:
    """상한을 넘는 줄은 잘라 말줄임표를 붙인다(붙인 뒤에도 상한을 넘지 않는다)."""
    if len(line) <= MAX_SUMMARY_LINE_CHARS:
        return line
    return line[: MAX_SUMMARY_LINE_CHARS - 1].rstrip() + "…"
