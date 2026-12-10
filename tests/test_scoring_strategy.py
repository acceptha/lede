"""점수 전략 선택 단위 테스트 — 가짜 후보 소스 + 가짜 임베딩 provider (DB·네트워크 0)."""

from datetime import UTC, datetime

import pytest

from app.embedding.providers.fake import FakeEmbeddingProvider
from app.scoring.service import Candidate
from app.scoring.strategy import select_digest_items

SINCE = datetime(2026, 12, 1, tzinfo=UTC)


class FakeSource:
    def __init__(self) -> None:
        self.since_seen: list[datetime] = []

    async def select_scoring_candidates(self, *, since):
        self.since_seen.append(since)
        return [
            Candidate(content_id=1, keywords=["docker", "python"], published_at=None),
            Candidate(content_id=2, keywords=["스포츠"], published_at=None),
        ]

    async def select_embedded_candidates(self, *, since):
        self.since_seen.append(since)
        return [(1, [1.0, 0.0]), (2, [0.0, 1.0])]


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
    assert [cid for cid, _ in picked] == [1]  # 겹치지 않는 2번은 제외(score>0만)
    assert source.since_seen == [SINCE]  # 후보 기간이 조회까지 전달된다


async def test_embedding_ranks_by_cosine_to_interest_centroid():
    provider = FakeEmbeddingProvider(mapping={"docker": [1.0, 0.0]})
    picked = await _select("embedding", interests={"docker"}, provider=provider)
    assert [cid for cid, _ in picked] == [1, 2]  # 관심 벡터와 같은 방향인 1번이 먼저
    assert picked[0][1] == pytest.approx(1.0)


async def test_embedding_without_provider_is_an_error():
    with pytest.raises(ValueError):
        await _select("embedding", interests={"docker"}, provider=None)
