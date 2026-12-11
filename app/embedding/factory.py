"""임베딩 provider 선택 — 설정값으로 구현체를 고른다 (lazy import).

고른 설정으로는 일할 수 없으면 여기서 EmbeddingConfigError로 멈춘다. 워커는 기동할 때
(app/worker.py startup) 이 함수를 부르므로, 문제는 첫 임베딩 잡이 아니라 기동 시점에 읽을
수 있는 문구로 드러난다 — LLM 쪽(app/llm/factory.py)과 같은 방식이다. 네트워크는 타지
않는다: 모델이 받아져 있는지는 첫 호출이 알려 준다.
- fake인데 SCORING_STRATEGY=embedding: 가짜 벡터가 저장된다(아래).
- ollama: 서버 주소(http/https URL)와 모델 이름.
"""

from app.config import Settings
from app.db.models import EMBEDDING_DIM
from app.embedding.provider import EmbeddingError, EmbeddingProvider
from app.embedding.providers.fake import FakeEmbeddingProvider


class EmbeddingConfigError(EmbeddingError):
    """임베딩 설정이 빠졌거나 쓸 수 없는 조합이다. 다시 해도 같으므로 기동을 멈춘다.

    EmbeddingError의 하위 타입으로 둔 것은 "임베딩 쪽 오류"를 한 갈래로 잡는 코드가 있어서다.
    이 예외는 provider를 만들 때만 나오므로 파이프라인의 배치 건너뛰기에는 닿지 않는다.
    """


def get_embedding_provider(settings: Settings) -> EmbeddingProvider:
    if settings.embedding_provider == "fake":
        # 임베딩 단계는 embedding 전략일 때만 돌고, NULL인 행만 채운다. 이 조합으로 하루만
        # 돌아도 해시로 만든 가짜 벡터가 summaries.embedding에 저장되고, 나중에 ollama로
        # 바꿔도 그 행들은 다시 임베딩되지 않는다. 설정에서 provider를 만드는 곳은 여기뿐이라
        # (테스트는 Fake를 직접 주입한다) 여기서 막으면 운영 경로만 막힌다.
        if settings.stores_fake_embeddings:
            raise EmbeddingConfigError(
                "SCORING_STRATEGY=embedding인데 EMBEDDING_PROVIDER=fake입니다. 가짜 벡터가 "
                "DB에 저장되고 provider를 바꾼 뒤에도 남습니다. EMBEDDING_PROVIDER=ollama로 "
                "바꾸거나 SCORING_STRATEGY=jaccard로 두세요."
            )
        return FakeEmbeddingProvider(dim=EMBEDDING_DIM)
    if settings.embedding_provider == "ollama":
        from app.embedding.providers.ollama import OllamaEmbeddingProvider

        # 빈 값은 .env에 `OLLAMA_EMBED_MODEL=`처럼 이름만 남긴 경우다. 그대로 두면 첫 임베딩
        # 잡에서 httpx의 URL 오류나 서버의 400으로 드러나고, 임베딩 파이프라인은 그것을 배치
        # 실패로 보고 건너뛰어 매 실행 0건으로 조용히 끝난다.
        if not settings.ollama_base_url.startswith(("http://", "https://")):
            raise EmbeddingConfigError(
                "EMBEDDING_PROVIDER=ollama인데 OLLAMA_BASE_URL이 http(s) URL이 아닙니다: "
                f"{settings.ollama_base_url!r} (예: http://localhost:11434)"
            )
        if not settings.ollama_embed_model.strip():
            raise EmbeddingConfigError(
                "EMBEDDING_PROVIDER=ollama인데 OLLAMA_EMBED_MODEL이 비어 있습니다 (예: bge-m3)"
            )
        return OllamaEmbeddingProvider(
            base_url=settings.ollama_base_url, model=settings.ollama_embed_model
        )
    raise ValueError(f"unknown embedding_provider: {settings.embedding_provider!r}")
