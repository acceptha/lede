"""Ollama(로컬) 임베딩 provider — httpx로 /api/embed 호출 (DESIGN §3-5). 비용 $0.

기본 모델 bge-m3(다국어, 한국어 포함). SDK 없이 REST 배치 호출.

어떤 실패든 EmbeddingError 하나로 바꿔 내보낸다 — 임베딩 파이프라인은 그 예외만 잡아
배치를 건너뛴다(격리). 다른 예외가 새면 임베딩 단계가 통째로 죽고 뒤의 다이제스트까지
멈춘다. LLM 쪽과 달리 일시/영구를 나누지 않는 이유: 실패한 배치는 dead-letter 없이
embedding이 NULL로 남아 다음 실행이 다시 집으므로(자가 치유), 나눠도 처리가 같다.

성공한 호출마다 `embedding_usage` 한 줄을 남긴다(건수·모델·지연, 서버가 알려 주면 토큰).
LLM 쪽은 사용량을 값으로 돌려주고 파이프라인이 로그를 남기지만, 여기서는 provider가 직접
남긴다: embed()의 반환형(벡터 목록)은 점수 전략(app/scoring/strategy.py)도 함께 쓰는
계약이라 바꾸지 않았고, 모델 이름을 아는 곳은 이 파일뿐이다. 덕분에 임베딩 파이프라인의
배치와 다이제스트의 관심사 임베딩 호출이 같은 줄로 남는다. 실패한 호출은 호출부가 남긴다
(임베딩 파이프라인의 embedding_batch_failed).
"""

import logging
import time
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
        started = time.perf_counter()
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
        embeddings = _parse_embeddings(data, len(texts))
        # 파싱을 통과했으므로 data는 dict다. 토큰 수는 /api/embed가 prompt_eval_count로
        # 알려 줄 때만 숫자이고, 없거나 이상하면 null — 사용량 때문에 벡터를 버리지 않는다.
        tokens = data.get("prompt_eval_count")
        logger.info(
            "embedding_usage",
            extra={
                "event": "embedding_usage",
                "provider": "ollama",
                "model": self._model,
                "count": len(texts),
                "input_tokens": (
                    int(tokens)
                    if isinstance(tokens, int | float) and not isinstance(tokens, bool)
                    else None
                ),
                "latency_ms": int((time.perf_counter() - started) * 1000),
            },
        )
        return embeddings

    async def aclose(self) -> None:
        """워커 종료 시 HTTP 커넥션을 닫는다."""
        await self._client.aclose()
