"""임베딩 없는 요약을 배치로 임베딩해 저장 (V3, DESIGN §10).

실패한 배치는 건너뛴다(격리). embedding이 NULL로 남으므로 다음 실행이 다시 집는다
(자가 치유). 배치마다 커밋해 앞 배치의 결과가 뒤 배치의 문제로 사라지지 않게 한다.

차원이 컬럼(vector(EMBEDDING_DIM))과 다른 벡터는 저장 전에 걸러 실패한 배치로 센다.
그대로 UPDATE하면 DB 오류가 나고, 그 예외가 파이프라인 전체(다이제스트 발송까지)를
멈춘다 — 임베딩 모델을 바꿨는데 마이그레이션을 안 한 경우에 생기는 일이다.
"""

import logging
from dataclasses import asdict, dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import EMBEDDING_DIM
from app.embedding.provider import EmbeddingError, EmbeddingProvider
from app.embedding.repository import EmbeddingRepository

logger = logging.getLogger("lede.embedding")

# 한 번에 provider로 보내는 요약 개수
EMBED_BATCH = 16


@dataclass(frozen=True, slots=True)
class EmbedResult:
    embedded: int  # 임베딩을 저장한 요약 수
    failed_batches: int  # provider 실패·차원 불일치로 건너뛴 배치 수

    def as_dict(self) -> dict:
        return asdict(self)


async def embed_pending_summaries(
    session: AsyncSession,
    provider: EmbeddingProvider,
    *,
    batch_size: int = EMBED_BATCH,
) -> EmbedResult:
    embedded = failed_batches = 0
    repo = EmbeddingRepository(session)
    rows = await repo.select_needs_embedding()
    await session.commit()  # 읽기 트랜잭션을 닫는다 — provider 대기 동안 열어두지 않음

    for start in range(0, len(rows), batch_size):
        batch = rows[start : start + batch_size]
        try:
            vectors = await provider.embed([r.summary for r in batch])
        except EmbeddingError:
            failed_batches += 1
            continue
        if any(len(vector) != EMBEDDING_DIM for vector in vectors):
            logger.error(
                "embedding_dim_mismatch",
                extra={
                    "event": "embedding_dim_mismatch",
                    "expected": EMBEDDING_DIM,
                    "got": sorted({len(v) for v in vectors}),
                },
            )
            failed_batches += 1
            continue
        for row, vector in zip(batch, vectors, strict=True):
            await repo.set_embedding(summary_id=row.id, vector=vector)
        await session.commit()
        embedded += len(batch)
    return EmbedResult(embedded=embedded, failed_batches=failed_batches)
