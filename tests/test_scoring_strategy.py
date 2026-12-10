"""점수 전략 선택 단위 테스트 — 가짜 후보 소스 + 가짜 임베딩 provider (DB·네트워크 0)."""

from datetime import UTC, datetime

import pytest

from app.embedding.provider import EmbeddingError
from app.embedding.providers.fake import FakeEmbeddingProvider
from app.scoring.service import Candidate, EmbeddedCandidate, Selection
from app.scoring.strategy import select_digest_items, uses_embedding

SINCE = datetime(2026, 12, 1, tzinfo=UTC)


class FakeSource:
    def __init__(self) -> None:
        self.since_seen: list[datetime] = []

    async def select_keyword_candidates(self, *, since):
        self.since_seen.append(since)
        return [
            Candidate(content_id=1, keywords=["docker", "python"], published_at=None),
            Candidate(content_id=2, keywords=["스포츠"], published_at=None),
        ]

    async def select_embedded_candidates(self, *, since):
        self.since_seen.append(since)
        return [
            EmbeddedCandidate(content_id=1, embedding=[1.0, 0.0], published_at=None),
            EmbeddedCandidate(content_id=2, embedding=[0.0, 1.0], published_at=None),
        ]


async def _select(strategy, *, interests, provider=None, source=None):
    return await select_digest_items(
        strategy=strategy,
        interests=interests,
        source=source or FakeSource(),
        embedding_provider=provider,
        top_n=5,
        since=SINCE,
    )


async def test_no_interests_selects_nothing():
    assert await _select("jaccard", interests=set()) == []


async def test_jaccard_keeps_only_overlapping_content():
    source = FakeSource()
    picked = await _select("jaccard", interests={"docker"}, source=source)
    assert picked == [Selection(content_id=1, score=0.5)]  # 겹치지 않는 2번은 제외(score>0만)
    assert source.since_seen == [SINCE]  # 후보 기간이 조회까지 전달된다


async def test_embedding_ranks_by_cosine_to_interest_centroid():
    provider = FakeEmbeddingProvider(mapping={"docker": [1.0, 0.0]})
    picked = await _select("embedding", interests={"docker"}, provider=provider)
    # Jaccard 경로와 같은 타입이 나온다 — 호출부(다이제스트 파이프라인)는 전략을 모른다
    assert all(isinstance(s, Selection) for s in picked)
    assert [s.content_id for s in picked] == [1, 2]  # 관심 벡터와 같은 방향인 1번이 먼저
    assert picked[0].score == pytest.approx(1.0)


async def test_embedding_without_provider_is_an_error():
    with pytest.raises(ValueError):
        await _select("embedding", interests={"docker"}, provider=None)


async def test_embedding_provider_failure_propagates():
    # 삼키거나 빈 목록으로 바꾸면 "글 없음"과 구분이 안 되어 그날 다이제스트가 조용히 사라진다.
    # 올려 보내야 잡이 재시도한다(tests/test_worker.py).
    class Down:
        async def embed(self, texts):
            raise EmbeddingError("down")

    with pytest.raises(EmbeddingError):
        await _select("embedding", interests={"docker"}, provider=Down())


def test_uses_embedding_is_true_only_for_embedding_strategy():
    # 워커가 임베딩 단계를 돌릴지 정하는 기준 — 전략 이름 비교가 한 곳(strategy.py)에만 있다
    assert uses_embedding("embedding") is True
    assert uses_embedding("jaccard") is False
