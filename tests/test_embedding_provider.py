"""임베딩 provider 단위 테스트 — Fake 결정론성 + Ollama 응답 파싱·embed() 본체 (네트워크 0).

Ollama 쪽은 httpx.MockTransport로 가짜 서버 응답을 흘려 embed() 본체를 검증한다.
임베딩 파이프라인은 EmbeddingError만 잡아 배치를 건너뛰므로, 어떤 응답이 와도 그 예외
하나로만 나와야 한다(다른 예외가 새면 임베딩 단계가 통째로 죽는다).
"""

import json
import logging
from collections.abc import Callable

import httpx
import pytest

from app.embedding.provider import EmbeddingError
from app.embedding.providers.fake import FakeEmbeddingProvider
from app.embedding.providers.ollama import OllamaEmbeddingProvider, _parse_embeddings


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


async def test_factory_fake_matches_storage_dimension():
    from app.config import Settings
    from app.db.models import EMBEDDING_DIM
    from app.embedding.factory import get_embedding_provider

    # 내부 속성이 아니라 실제로 나오는 벡터의 길이로 확인한다 — DB가 보는 것은 이것이다
    provider = get_embedding_provider(Settings(_env_file=None))
    vector = (await provider.embed(["x"]))[0]
    assert len(vector) == EMBEDDING_DIM


def test_parse_ollama_ok():
    vectors = _parse_embeddings({"embeddings": [[0.1, 0.2], [0.3, 0.4]]}, 2)
    assert vectors == [[0.1, 0.2], [0.3, 0.4]]


def test_parse_ollama_missing_raises():
    with pytest.raises(EmbeddingError):
        _parse_embeddings({}, 1)


def test_parse_ollama_count_mismatch_raises():
    with pytest.raises(EmbeddingError):
        _parse_embeddings({"embeddings": [[0.1]]}, 2)


# --- Fake와 실제의 계약 일치: 빈 입력 ------------------------------------------


async def test_fake_rejects_empty_input_like_real_provider():
    # Fake만 []를 돌려주면 "빈 목록을 보내는 버그"가 테스트에서만 통과한다
    provider = FakeEmbeddingProvider()
    with pytest.raises(EmbeddingError):
        await provider.embed([])
    assert provider.call_count == 0


async def test_ollama_rejects_empty_input_without_calling_server():
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"embeddings": []})

    provider = OllamaEmbeddingProvider(transport=httpx.MockTransport(handler))
    with pytest.raises(EmbeddingError):
        await provider.embed([])
    await provider.aclose()
    assert calls == 0


# --- Ollama embed() 본체: 가짜 전송(MockTransport)으로 서버 응답을 흉내 ---------

Handler = Callable[[httpx.Request], httpx.Response]


async def _embed(handler: Handler, texts: list[str], **kwargs) -> list[list[float]]:
    provider = OllamaEmbeddingProvider(transport=httpx.MockTransport(handler), **kwargs)
    try:
        return await provider.embed(texts)
    finally:
        await provider.aclose()


async def test_ollama_embed_success_returns_vectors_in_order():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"embeddings": [[0.1, 0.2], [0.3, 0.4]]})

    vectors = await _embed(handler, ["가", "나"], model="some-embed-model")

    assert vectors == [[0.1, 0.2], [0.3, 0.4]]
    assert seen[0].url.path == "/api/embed"
    assert json.loads(seen[0].content) == {"model": "some-embed-model", "input": ["가", "나"]}


async def test_ollama_embed_200_non_json_body_raises_embedding_error():
    # JSONDecodeError가 그대로 새면 파이프라인이 잡지 못한다
    with pytest.raises(EmbeddingError):
        await _embed(lambda request: httpx.Response(200, text="<html>gateway</html>"), ["가"])


@pytest.mark.parametrize(
    "body",
    [
        [[0.1, 0.2]],  # dict가 아닌 JSON — .get()을 부르면 AttributeError
        "just a string",
        None,
        {"error": "model not found"},
        {"embeddings": "x"},  # 길이는 1로 맞지만 벡터 목록이 아니다
        {"embeddings": ["ab"]},  # 원소가 벡터가 아니다
        {"embeddings": [["a", "b"]]},  # 벡터의 원소가 숫자가 아니다
        {"embeddings": [[]]},  # 빈 벡터
        {"embeddings": [[0.1], [0.2]]},  # 개수 불일치
    ],
)
async def test_ollama_embed_200_wrong_shape_raises_embedding_error(body):
    with pytest.raises(EmbeddingError):
        await _embed(lambda request: httpx.Response(200, json=body), ["가"])


@pytest.mark.parametrize("status", [404, 429, 500])
async def test_ollama_embed_http_error_raises_embedding_error(status):
    with pytest.raises(EmbeddingError):
        await _embed(lambda request: httpx.Response(status, text="boom"), ["가"])


@pytest.mark.parametrize("exc_type", [httpx.ConnectError, httpx.ReadTimeout])
async def test_ollama_embed_connection_failure_raises_embedding_error(exc_type):
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc_type("down", request=request)

    with pytest.raises(EmbeddingError):
        await _embed(handler, ["가"])


async def test_ollama_embed_connect_timeout_is_short_and_read_stays_long():
    # 연결 5초 / 읽기 60초 — 실제 요청에 실려 나간 값으로 확인한다(LLM 쪽 provider와 같은 이유)
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.extensions["timeout"])
        return httpx.Response(200, json={"embeddings": [[0.1, 0.2]]})

    await _embed(handler, ["가"])

    assert seen[0]["connect"] == 5.0
    assert seen[0]["read"] == 60.0


# --- 사용량 로그: 성공한 호출마다 embedding_usage 한 줄 -------------------------


@pytest.fixture
def embedding_log():
    """lede.embedding.ollama 로거의 INFO 이상 레코드를 모은다.

    caplog을 쓰지 않는 이유는 tests/test_rss.py의 rss_log와 같다('lede' 로거의 propagate가
    실행 순서에 따라 꺼져 있다). 로거 수준도 여기서 INFO로 내렸다가 되돌린다.
    """
    records: list[logging.LogRecord] = []

    class _Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = _Collect(level=logging.INFO)
    logger = logging.getLogger("lede.embedding.ollama")
    previous = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    yield records
    logger.removeHandler(handler)
    logger.setLevel(previous)


async def test_ollama_embed_logs_one_usage_line_with_count_model_and_latency(embedding_log):
    body = {"embeddings": [[0.1, 0.2], [0.3, 0.4]], "prompt_eval_count": 37}
    await _embed(lambda request: httpx.Response(200, json=body), ["가", "나"], model="bge-x")

    [record] = [r for r in embedding_log if getattr(r, "event", "") == "embedding_usage"]
    assert (record.provider, record.model, record.count) == ("ollama", "bge-x", 2)
    assert record.input_tokens == 37  # 서버가 알려 준 값 그대로
    assert isinstance(record.latency_ms, int) and record.latency_ms >= 0
    # 요약 본문은 싣지 않는다
    assert "가" not in json.dumps(record.__dict__, default=str, ensure_ascii=False)


@pytest.mark.parametrize("extra", [{}, {"prompt_eval_count": "many"}, {"prompt_eval_count": True}])
async def test_ollama_embed_usage_tokens_are_null_when_the_server_does_not_report_them(
    extra, embedding_log
):
    body = {"embeddings": [[0.1, 0.2]], **extra}
    vectors = await _embed(lambda request: httpx.Response(200, json=body), ["가"])

    assert vectors == [[0.1, 0.2]]  # 사용량 필드 때문에 벡터를 버리지 않는다
    [record] = [r for r in embedding_log if getattr(r, "event", "") == "embedding_usage"]
    assert record.input_tokens is None


async def test_ollama_embed_failure_logs_no_usage_line(embedding_log):
    # 실패는 호출부(임베딩 파이프라인의 embedding_batch_failed)가 남긴다 — 두 줄이 되지 않게
    with pytest.raises(EmbeddingError):
        await _embed(lambda request: httpx.Response(500), ["가"])
    assert not [r for r in embedding_log if getattr(r, "event", "") == "embedding_usage"]
