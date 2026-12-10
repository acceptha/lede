"""임베딩 provider 단위 테스트 — Fake 결정론성 + Ollama 응답 파싱 (네트워크 0)."""

import pytest

from app.embedding.provider import EmbeddingError
from app.embedding.providers.fake import FakeEmbeddingProvider
from app.embedding.providers.ollama import _parse_embeddings


async def test_fake_is_deterministic():
    provider = FakeEmbeddingProvider()
    first = await provider.embed(["안녕"])
    second = await provider.embed(["안녕"])
    assert first == second  # 같은 텍스트 → 같은 벡터
    assert provider.call_count == 2


async def test_fake_mapping_override():
    provider = FakeEmbeddingProvider(mapping={"x": [1.0, 0.0]})
    assert (await provider.embed(["x"]))[0] == [1.0, 0.0]


async def test_fake_batch_length():
    provider = FakeEmbeddingProvider()
    out = await provider.embed(["a", "b", "c"])
    assert len(out) == 3


async def test_fake_fills_requested_dimension():
    # sha256(32바이트)보다 큰 차원도 채운다 — 저장 컬럼 vector(1024)에 들어가야 한다
    vector = (await FakeEmbeddingProvider(dim=1024).embed(["x"]))[0]
    assert len(vector) == 1024


def test_factory_fake_matches_storage_dimension():
    from app.config import Settings
    from app.db.models import EMBEDDING_DIM
    from app.embedding.factory import get_embedding_provider

    provider = get_embedding_provider(Settings(_env_file=None))
    assert provider._dim == EMBEDDING_DIM


def test_parse_ollama_ok():
    vectors = _parse_embeddings({"embeddings": [[0.1, 0.2], [0.3, 0.4]]}, 2)
    assert vectors == [[0.1, 0.2], [0.3, 0.4]]


def test_parse_ollama_missing_raises():
    with pytest.raises(EmbeddingError):
        _parse_embeddings({}, 1)


def test_parse_ollama_count_mismatch_raises():
    with pytest.raises(EmbeddingError):
        _parse_embeddings({"embeddings": [[0.1]]}, 2)
