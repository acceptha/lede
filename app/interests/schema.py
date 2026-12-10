"""관심사 API 요청/응답 스키마 (Pydantic v2).

키워드 정규화(DESIGN §5 적용 정책 1)를 여기서 한다. 라우터 본문에서 하면 "새 엔드포인트를
만드는 사람이 정규화를 기억하는가"에 불변식이 달린다. 타입에 묶어 두면 API를 통해 들어온
키워드는 검증을 통과한 시점에 이미 정규화돼 있고, repo는 정규화 안 된 값을 받을 길이 없다.
(삭제만 예외다 — 옛 규칙으로 저장된 행도 지워야 해서 경로 인자를 여러 형태로 편다.
app/keywords.py stored_forms, router의 remove_interest 참고.)
LLM 키워드 쪽과 같은 함수(app/keywords.py)를 써야 두 집합이 같은 공간에 놓인다.
"""

from typing import Annotated

from pydantic import BaseModel, Field, StringConstraints, field_validator

from app.keywords import normalize_keywords

# user_interests.keyword 컬럼이 String(100)이다. 여기서 먼저 걸러야 DB 오류(500)가
# 아니라 검증 오류(422)로 응답한다.
MAX_KEYWORD_CHARS = 100
Keyword = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_KEYWORD_CHARS)
]

# 한 요청에 실을 수 있는 키워드 수. 상한이 없으면 5,000개짜리 요청도 그대로 저장된다.
# 관심사가 많을수록 Jaccard의 분모(합집합)가 커져 모든 글의 점수가 깎이므로(DESIGN §5
# 적용 정책 3) 수십 개를 넘는 관심사는 쓸모도 없다. 50은 "손으로 관리하는 목록"의 넉넉한
# 상한으로 잡은 출발값이다. 요청당 상한이지 유저당 총량의 상한은 아니다.
MAX_KEYWORDS_PER_REQUEST = 50


class InterestCreate(BaseModel):
    keywords: list[Keyword] = Field(
        ...,
        min_length=1,
        max_length=MAX_KEYWORDS_PER_REQUEST,
        description=f"등록할 관심 키워드들 (한 요청에 최대 {MAX_KEYWORDS_PER_REQUEST}개)",
    )

    @field_validator("keywords")
    @classmethod
    def _normalize(cls, value: list[str]) -> list[str]:
        """정규화 + 빈 값 제거 + 중복 제거 (`Docker`·`도커` → `docker` 하나)."""
        normalized = normalize_keywords(value)
        if not normalized:
            # 위 min_length=1은 정규화 "전" 개수만 본다. 정규화하면 빈 값이 되는 문자
            # (예: 제어문자 \x1f — pydantic의 strip은 통과하지만 str.split()은 공백으로 본다)만
            # 보내면 등록할 키워드가 0개가 된다. 빈 목록과 같은 요청이므로 같은 422로 답한다.
            raise ValueError("정규화하면 남는 키워드가 없습니다")
        # 위 max_length=100도 정규화 "전" 길이다. 정규화는 길이를 늘릴 수 있다 — NFKC는
        # 호환 문자를 풀어 쓰고(`㈜` → `(주)`), 별칭은 더 긴 canonical로 바꾼다(`람다` →
        # `aws lambda`). 늘어난 뒤 컬럼 길이를 넘으면 DB 오류(500)가 되므로 다시 확인한다.
        too_long = [kw for kw in normalized if len(kw) > MAX_KEYWORD_CHARS]
        if too_long:
            raise ValueError(
                f"정규화한 키워드가 {MAX_KEYWORD_CHARS}자를 넘습니다: {too_long[0][:20]}…"
            )
        return normalized


class InterestList(BaseModel):
    keywords: list[str]
