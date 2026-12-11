"""임베딩 없는 요약을 배치로 임베딩해 저장 (V3, DESIGN §10).

실패한 배치는 건너뛴다(격리). embedding이 NULL로 남으므로 다음 실행이 다시 집는다
(자가 치유). 배치마다 커밋해 앞 배치의 결과가 뒤 배치의 문제로 사라지지 않게 한다.

차원이 컬럼(vector(EMBEDDING_DIM))과 다른 벡터는 저장 전에 걸러 실패한 배치로 센다.
그대로 UPDATE하면 DB 오류가 나고, 그 예외가 파이프라인 전체(다이제스트 발송까지)를
멈춘다 — 임베딩 모델을 바꿨는데 마이그레이션을 안 한 경우에 생기는 일이다.

한 실행이 처리하는 건수에는 상한(batch_limit ← EMBED_BATCH_LIMIT)이 있다. 상한이 없으면
밀린 요약이 전부 한 잡에 실린다 — jaccard로 운영하다 embedding으로 바꾼 뒤의 첫 실행이
그렇다. 실측(합성 데이터): 대기 9,900건 → 조회 9.1 MB, provider 호출 619회가 잡 하나에.
메모리보다 호출 횟수가 문제다: 수집·요약과 같은 잡(job_timeout 1800초) 안에서 돌고,
Arq는 시간 초과된 잡을 재시도하지 않는다. 남은 요약은 다음 실행이 이어서 채운다
(조회가 "embedding이 NULL인 요약"이라 자동으로 이어진다 — 요약의 SUMMARIZE_BATCH_LIMIT과
같은 방식). 최신 요약부터 채우는 이유는 app/embedding/repository.py.

같은 실행의 다이제스트는 임베딩이 아직 없는 글을 후보에서 뺀다
(DigestRepository.select_embedded_candidates의 IS NOT NULL). 오류가 나지 않고, 그 글은
임베딩이 채워진 뒤의 실행에서 후보가 된다(후보 기간 안이라면).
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
    batch_limit: int | None,
    batch_size: int = EMBED_BATCH,
) -> EmbedResult:
    """batch_limit에는 기본값을 두지 않는다 — 값의 출처는 설정(embed_batch_limit) 하나다.
    기본값이 있으면 호출부가 인자를 빠뜨려도 조용히 "전부"로 돌아간다(이번에 고친 문제).
    None은 "제한 없음"을 명시적으로 고르는 값이다.
    """
    embedded = failed_batches = 0
    repo = EmbeddingRepository(session)
    rows = await repo.select_needs_embedding(limit=batch_limit)
    await session.commit()  # 읽기 트랜잭션을 닫는다 — provider 대기 동안 열어두지 않음

    for start in range(0, len(rows), batch_size):
        batch = rows[start : start + batch_size]
        try:
            vectors = await provider.embed([r.summary for r in batch])
        except EmbeddingError as exc:
            # 건수만 세면 "왜 실패했는지"가 어디에도 남지 않는다(예: 모델을 내려받지 않아
            # 배치마다 404). 요약 본문은 싣지 않는다 — 어느 배치인지와 오류 문구만.
            logger.warning(
                "embedding_batch_failed",
                extra={
                    "event": "embedding_batch_failed",
                    "batch_start": start,
                    "batch_size": len(batch),
                    "first_summary_id": batch[0].id,
                    "last_summary_id": batch[-1].id,
                    "error": str(exc)[:500],
                },
            )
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
        # 배치 하나 = 문 하나 = 커밋 하나 (행마다 UPDATE하지 않는 이유는 set_embeddings)
        await repo.set_embeddings(
            [(row.id, vector) for row, vector in zip(batch, vectors, strict=True)]
        )
        await session.commit()
        embedded += len(batch)
    return EmbedResult(embedded=embedded, failed_batches=failed_batches)
