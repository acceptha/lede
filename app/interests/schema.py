"""관심사 API 요청/응답 스키마 (Pydantic v2)."""

from typing import Annotated

from pydantic import BaseModel, Field, StringConstraints

# user_interests.keyword 컬럼이 String(100)이다. 여기서 먼저 걸러야 DB 오류(500)가
# 아니라 검증 오류(422)로 응답한다.
Keyword = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


class InterestCreate(BaseModel):
    keywords: list[Keyword] = Field(..., min_length=1, description="등록할 관심 키워드들")


class InterestList(BaseModel):
    keywords: list[str]
