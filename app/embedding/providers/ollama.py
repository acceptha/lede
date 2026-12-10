"""Ollama(로컬) 임베딩 provider — httpx로 /api/embed 호출 (DESIGN §3-5). 비용 $0.

기본 모델 bge-m3(다국어, 한국어 포함). SDK 없이 REST 배치 호출.

어떤 실패든 EmbeddingError 하나로 바꿔 내보낸다 — 임베딩 파이프라인은 그 예외만 잡아
배치를 건너뛴다(격리). 다른 예외가 새면 임베딩 단계가 통째로 죽고 뒤의 다이제스트까지
멈춘다. LLM 쪽과 달리 일시/영구를 나누지 않는 이유: 실패한 배치는 dead-letter 없이
embedding이 NULL로 남아 다음 실행이 다시 집으므로(자가 치유), 나눠도 처리가 같다.
"""

import logging
from typing import Any

import httpx

from app.embedding.provider import EmbeddingError

logger = logging.getLogger("lede.embedding.ollama")

# 연결 타임아웃. 읽기(timeout 인자, 기본 60초)와 따로 둔다 — 패킷이 버려지는 호스트
# (방화벽에 막힌 host.docker.internal)에서 배치마다 60초씩 기다리지 않도록 연결만 5초로
# 끊는다. LLM 쪽 Ollama provider와 같은 값·같은 이유다.
_CONNECT_TIMEOUT = 5.0


def _is_vector(value: Any) -> bool:
    # bool은 int의 하위 클래스라 따로 걸러낸다(True가 1.0으로 저장되는 것 방지)
    return (
        isinstance(value, list)
        and bool(value)
        and all(isinstance(x, int | float) and not isinstance(x, bool) for x in value)
    )


def _parse_embeddings(data: Any, expected: int) -> list[list[float]]:
    """Ollama /api/embed 응답 → 벡터 목록. 모양이 어긋나면 EmbeddingError.

    data는 resp.json()의 결과라 dict가 아닐 수도 있다(list, 문자열, null…). 믿고 .get()을
    부르면 AttributeError가 새므로 모양부터 확인한다. 개수만 맞고 원소가 벡터가 아닌 경우
    (예: 길이가 같은 문자열)도 여기서 막는다 — 통과시키면 DB 저장 단계에서 터진다.
    """
    embeddings = data.get("embeddings") if isinstance(data, dict) else None
    if (
        not isinstance(embeddings, list)
        or len(embeddings) != expected
        or not all(_is_vector(vector) for vector in embeddings)
    ):
        raise EmbeddingError(f"ollama embed: 벡터 {expected}개를 기대, 실제 {data!r}"[:200])
    return embeddings


class OllamaEmbeddingProvider:
    def __init__(
        self,
        *,
        base_url: str = "http://localhost:11434",
        model: str = "bge-m3",
        timeout: float = 60.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._model = model
        # 클라이언트는 한 번 만들어 재사용한다(커넥션 재사용).
        # transport는 테스트용 주입구(httpx.MockTransport). None이면 운영 동작 그대로.
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            timeout=httpx.Timeout(timeout, connect=_CONNECT_TIMEOUT),
            transport=transport,
        )

    async def embed(self, texts: list[str]) -> list[list[float]]:
        # 빈 입력은 호출부의 실수다. 서버에 보내도 빈 목록이 돌아와 어차피 오류가 되므로
        # 네트워크를 타기 전에 같은 예외로 알린다. FakeEmbeddingProvider도 같은 계약을 따른다.
        if not texts:
            raise EmbeddingError("ollama embed: 빈 입력")
        payload = {"model": self._model, "input": texts}
        try:
            resp = await self._client.post("/api/embed", json=payload)
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise EmbeddingError(f"ollama embed request failed: {exc!r}") from exc
        # 200인데 JSON이 아닌 본문 — JSONDecodeError는 ValueError의 하위 클래스이고
        # httpx.HTTPError가 아니라서 위 except로는 잡히지 않는다.
        try:
            data = resp.json()
        except ValueError as exc:
            raise EmbeddingError(f"ollama embed returned non-JSON body: {exc}") from exc
        return _parse_embeddings(data, len(texts))

    async def aclose(self) -> None:
        """워커 종료 시 HTTP 커넥션을 닫는다."""
        await self._client.aclose()
