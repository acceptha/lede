"""테스트·로컬용 가짜 임베딩 provider — 네트워크 0, 결정론적.

같은 텍스트 → 같은 벡터(코사인 1.0)라 테스트에서 안정적. mapping으로 알려진 벡터 주입 가능.
dim은 저장 컬럼의 차원과 맞춰야 DB에 들어간다(factory가 EMBEDDING_DIM을 넘긴다).
"""

import hashlib

from app.embedding.provider import EmbeddingError


class FakeEmbeddingProvider:
    def __init__(self, mapping: dict[str, list[float]] | None = None, dim: int = 8) -> None:
        self._mapping = mapping or {}
        self._dim = dim
        self.call_count = 0

    async def embed(self, texts: list[str]) -> list[list[float]]:
        # 실제 provider는 빈 입력에 EmbeddingError를 낸다. Fake만 []를 돌려주면 "빈 목록을
        # 보내는 버그"가 테스트에서는 통과하고 운영에서만 터진다 — 계약을 맞춘다.
        if not texts:
            raise EmbeddingError("fake embed: 빈 입력")
        self.call_count += 1
        return [self._mapping.get(t) or self._deterministic(t) for t in texts]

    def _deterministic(self, text: str) -> list[float]:
        # sha256은 32바이트뿐이라 dim이 그보다 크면 되풀이해 채운다
        digest = hashlib.sha256(text.encode("utf-8")).digest()
        return [digest[i % len(digest)] / 255.0 for i in range(self._dim)]
