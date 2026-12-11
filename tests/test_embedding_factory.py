"""임베딩 factory의 기동 시점 확인 — 쓸 수 없는 설정이 첫 잡이 아니라 여기서 드러나는지.

워커는 기동할 때 get_embedding_provider(settings)를 부른다(app/worker.py startup).
LLM 쪽의 같은 확인은 tests/test_ollama_provider.py·tests/test_anthropic_provider.py.
네트워크는 타지 않는다 — provider를 만들기만 한다.
"""

import pytest

from app.config import Settings
from app.embedding.factory import EmbeddingConfigError, get_embedding_provider
from app.embedding.provider import EmbeddingError
from app.embedding.providers.fake import FakeEmbeddingProvider
from app.embedding.providers.ollama import OllamaEmbeddingProvider


def _settings(**overrides) -> Settings:
    return Settings(_env_file=None, **overrides)


def test_config_error_is_an_embedding_error():
    # "임베딩 쪽 오류"를 한 갈래로 잡는 코드가 이것도 잡는다
    assert issubclass(EmbeddingConfigError, EmbeddingError)


# --- fake --------------------------------------------------------------------


def test_fake_provider_with_jaccard_strategy_is_built():
    # 기본 조합 — 임베딩 단계가 돌지 않으므로 가짜 벡터가 저장될 일이 없다
    provider = get_embedding_provider(
        _settings(embedding_provider="fake", scoring_strategy="jaccard")
    )
    assert isinstance(provider, FakeEmbeddingProvider)


def test_fake_provider_with_embedding_strategy_is_rejected():
    # 가짜 벡터가 summaries.embedding에 저장되고, NULL만 채우는 임베딩 단계는 provider를
    # 바꾼 뒤에도 그 행을 다시 만들지 않는다
    with pytest.raises(EmbeddingConfigError) as exc:
        get_embedding_provider(_settings(embedding_provider="fake", scoring_strategy="embedding"))
    message = str(exc.value)
    # 무엇을 고쳐야 하는지 두 설정의 이름이 모두 나와야 한다
    assert "SCORING_STRATEGY" in message
    assert "EMBEDDING_PROVIDER" in message


# --- ollama ------------------------------------------------------------------


@pytest.mark.parametrize("strategy", ["jaccard", "embedding"])
async def test_ollama_provider_with_complete_settings_is_built(strategy):
    provider = get_embedding_provider(
        _settings(embedding_provider="ollama", scoring_strategy=strategy)
    )
    assert isinstance(provider, OllamaEmbeddingProvider)
    await provider.aclose()


@pytest.mark.parametrize(
    "overrides,expected",
    [
        ({"ollama_base_url": ""}, "OLLAMA_BASE_URL"),  # .env에 이름만 남긴 경우
        ({"ollama_base_url": "localhost:11434"}, "OLLAMA_BASE_URL"),  # 스킴 없음
        ({"ollama_embed_model": ""}, "OLLAMA_EMBED_MODEL"),
        ({"ollama_embed_model": "   "}, "OLLAMA_EMBED_MODEL"),
    ],
)
def test_ollama_provider_with_missing_settings_is_rejected(overrides, expected):
    with pytest.raises(EmbeddingConfigError) as exc:
        get_embedding_provider(_settings(embedding_provider="ollama", **overrides))
    assert expected in str(exc.value)


def test_blank_ollama_settings_do_not_matter_when_fake_is_selected():
    # 쓰지 않는 공급자의 값이 비었다고 기동을 막지 않는다
    provider = get_embedding_provider(
        _settings(embedding_provider="fake", ollama_base_url="", ollama_embed_model="")
    )
    assert isinstance(provider, FakeEmbeddingProvider)
