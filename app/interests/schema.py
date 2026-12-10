"""관심사 API 요청/응답 스키마 (Pydantic v2).

키워드 정규화(DESIGN §5 적용 정책 1)를 여기서 한다. 라우터 본문에서 하면 "새 엔드포인트를
만드는 사람이 정규화를 기억하는가"에 불변식이 달린다. 타입에 묶어 두면 API를 통해 들어온
키워드는 검증을 통과한 시점에 이미 정규화돼 있고, repo는 정규화 안 된 값을 받을 길이 없다.
LLM 키워드 쪽과 같은 함수(app/keywords.py)를 써야 두 집합이 같은 공간에 놓인다.
"""

from typing import Annotated

from pydantic import AfterValidator, BaseModel, Field, StringConstraints, field_validator

from app.keywords import normalize_keyword, normalize_keywords

# user_interests.keyword 컬럼이 String(100)이다. 여기서 먼저 걸러야 DB 오류(500)가
# 아니라 검증 오류(422)로 응답한다.
Keyword = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]

# DELETE 경로 인자용 — 정규화만 하고 길이는 검사하지 않는다. 삭제는 "그 키워드가 없는
# 상태로 만든다"는 요청이라, 저장될 수 없는 값(빈 값·100자 초과)도 지울 게 없을 뿐
# 오류는 아니다(멱등 삭제 — router의 remove_interest 참고).
NormalizedKeyword = Annotated[str, AfterValidator(normalize_keyword)]


class InterestCreate(BaseModel):
    keywords: list[Keyword] = Field(..., min_length=1, description="등록할 관심 키워드들")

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
        return normalized


class InterestList(BaseModel):
    keywords: list[str]
