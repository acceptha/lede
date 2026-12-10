"""설정 검증 단위 테스트 — 선택지 오타가 기동 시점에 드러나는지."""

import pytest
from pydantic import ValidationError

from app.config import Settings


def test_defaults_are_valid():
    settings = Settings(_env_file=None)
    assert settings.scoring_strategy == "jaccard"
    assert settings.llm_provider == "fake"


@pytest.mark.parametrize(
    "field,value",
    [
        ("scoring_strategy", "embeding"),  # 오타 — 예전엔 조용히 jaccard로 동작했다
        ("llm_provider", "openai"),
        ("embedding_provider", "openai"),
        ("email_provider", "ses"),  # 미구현 (DESIGN §8)
    ],
)
def test_unknown_choice_is_rejected(field, value):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **{field: value})
