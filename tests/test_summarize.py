"""요약 서비스 단위 테스트 — FakeProvider 주입, LLM 실호출 0회 (DESIGN §3-5).

읽기 시간을 LLM이 아니라 글자수로 계산하는지, HTML을 제거해 토큰을 아끼는지
(DESIGN §5 비용 최적화), 키워드를 정규화하는지(DESIGN §5 적용 정책 1)를 검증한다.
"""

from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError

from app.llm.provider import LLMError, LLMProvider, LLMUsage, token_count
from app.llm.providers.anthropic import AnthropicProvider
from app.llm.providers.fake import FAKE_LATENCY_MS, FakeProvider
from app.llm.providers.ollama import OllamaProvider
from app.llm.schema import LLMSummary
from app.summarize.pipeline import SummarizeResult, _is_item_save_error
from app.summarize.service import summarize_content


async def test_normalizes_keywords_and_joins_summary_lines():
    provider = FakeProvider(
        LLMSummary(summary_lines=["첫째", "둘째", "셋째"], keywords=["Docker", "도커", "Python"])
    )
    data = await summarize_content(title="제목", body="본문", provider=provider, chars_per_min=500)
    assert data.summary == "첫째\n둘째\n셋째"
    # Docker + 도커 → docker 하나로, 정규화 + 중복 제거
    assert data.keywords == ["docker", "python"]
    assert provider.call_count == 1


async def test_html_stripped_before_provider_for_token_saving():
    provider = FakeProvider(LLMSummary(summary_lines=["x"], keywords=["k"]))
    await summarize_content(
        title="t",
        body="<div>안녕 <b>세계</b><script>alert(1)</script></div>",
        provider=provider,
        chars_per_min=500,
    )
    # provider에는 태그·script 내용이 제거된 텍스트만 전달돼야 한다
    assert provider.last_body == "안녕 세계"
    assert "<" not in (provider.last_body or "")


async def test_max_chars_truncates_llm_input_but_not_reading_time():
    provider = FakeProvider(LLMSummary(summary_lines=["x"], keywords=["k"]))
    data = await summarize_content(
        title="t", body="가" * 1000, provider=provider, chars_per_min=500, max_chars=300
    )
    assert len(provider.last_body or "") == 300  # LLM에는 앞 300자만
    assert data.reading_time == 2  # 읽기 시간은 원문 1000자 기준


# --- 저장 실패의 분류: 그 글의 값 탓인가, DB·연결 탓인가 -------------------------
# 실 DB로 보는 경우(NUL로 INSERT 거부, 락 커넥션 끊김)는 tests/integration/test_pipeline_jobs.py.
# 여기서는 DB 없이 만들 수 있는 예외로 분류표 전체를 본다.


class _DriverError(Exception):
    """SQLAlchemy asyncpg 어댑터의 예외 모양 — 서버 오류면 sqlstate가 있다."""

    def __init__(self, message: str, sqlstate: str | None = None) -> None:
        super().__init__(message)
        self.sqlstate = sqlstate


def _db_error(
    sqlstate: str | None, *, cls: type[DBAPIError] = DBAPIError, invalidated: bool = False
) -> DBAPIError:
    return cls(
        "INSERT INTO summaries", {}, _DriverError("x", sqlstate), connection_invalidated=invalidated
    )


@pytest.mark.parametrize(
    ("sqlstate", "is_item_error"),
    [
        ("22021", True),  # NUL — invalid byte sequence
        ("22P05", True),  # jsonb가 받지 못하는 유니코드 이스케이프
        ("22001", True),  # 값이 너무 김
        ("23505", True),  # 제약 위반
        ("54000", True),  # 크기 한도 초과
        ("08006", False),  # 연결 실패
        ("08P01", False),
        ("53100", False),  # 디스크 가득
        ("53300", False),  # 커넥션 수 초과
        ("57014", False),  # 쿼리 취소(statement_timeout)
        ("57P01", False),  # 서버 종료(admin shutdown)
        ("58030", False),  # I/O 오류
    ],
)
def test_save_error_classification_by_sqlstate(sqlstate, is_item_error):
    assert _is_item_save_error(_db_error(sqlstate)) is is_item_error


def test_invalidated_connection_is_never_an_item_error():
    # SQLAlchemy가 끊긴 연결로 판정했으면 SQLSTATE가 무엇이든 글 탓이 아니다
    assert _is_item_save_error(_db_error("22021", invalidated=True)) is False


@pytest.mark.parametrize("cls", [InterfaceError, OperationalError])
def test_driver_level_error_without_sqlstate_is_a_connection_problem(cls):
    assert _is_item_save_error(_db_error(None, cls=cls)) is False


def test_driver_refusing_to_encode_a_value_is_an_item_error():
    # asyncpg가 값을 보내기도 전에 거부한 경우(DataError는 ValueError 계열) — 원인은 값이다
    orig = _DriverError("invalid input for query argument $1")
    orig.__cause__ = ValueError("'utf-8' codec can't encode character")
    error = InterfaceError("INSERT INTO summaries", {}, orig)
    assert _is_item_save_error(error) is True


# --- 사용량: 공급자가 달라도 같은 이름 (DESIGN §5 비용 최적화) -----------------
# 로그 한 줄의 키가 공급자마다 다르면(예전: input_tokens vs prompt_tokens) "오늘 토큰을
# 얼마나 썼는가"를 한 가지 질의로 합산할 수 없다. 두 provider를 같은 테스트에 태운다.

_OUTPUT = {"summary_lines": ["첫째", "둘째", "셋째"], "keywords": ["docker"]}
_BAD_OUTPUT = {"summary_lines": [], "keywords": ["docker"]}  # 요약 줄 0개 → 스키마가 거부


class _AnthropicClient:
    """SDK client 자리 — messages.create()가 준비된 응답을 돌려준다(네트워크 0)."""

    def __init__(self, tool_input: dict) -> None:
        self.messages = self
        self._tool_input = tool_input

    async def create(self, **kwargs):
        return SimpleNamespace(
            content=[SimpleNamespace(type="tool_use", name="emit_summary", input=self._tool_input)],
            stop_reason="tool_use",
            usage=SimpleNamespace(
                input_tokens=120,
                output_tokens=40,
                cache_read_input_tokens=30,
                cache_creation_input_tokens=5,
            ),
        )


def _anthropic(tool_input: dict) -> LLMProvider:
    return AnthropicProvider(model="m", client=_AnthropicClient(tool_input))  # type: ignore[arg-type]


def _ollama(tool_input: dict) -> LLMProvider:
    import json

    body = {
        "message": {"role": "assistant", "content": json.dumps(tool_input)},
        "prompt_eval_count": 120,
        "eval_count": 40,
        "total_duration": 1_500_000_000,
    }
    return OllamaProvider(
        model="m", transport=httpx.MockTransport(lambda request: httpx.Response(200, json=body))
    )


PROVIDERS = [
    # (만드는 함수, provider 이름, 캐시 읽기, 캐시 쓰기)
    pytest.param(_anthropic, "anthropic", 30, 5, id="anthropic"),
    # Ollama에는 프롬프트 캐시가 없다 → 0이 아니라 None("그 값이 없다")
    pytest.param(_ollama, "ollama", None, None, id="ollama"),
]


@pytest.mark.parametrize(("build", "name", "cache_read", "cache_creation"), PROVIDERS)
async def test_providers_report_usage_under_the_same_names(build, name, cache_read, cache_creation):
    result = await build(_OUTPUT).summarize(title="제목", body="본문")

    usage = result.usage
    assert (usage.provider, usage.model) == (name, "m")
    assert (usage.input_tokens, usage.output_tokens) == (120, 40)
    assert (usage.cache_read_tokens, usage.cache_creation_tokens) == (cache_read, cache_creation)
    assert isinstance(usage.latency_ms, int) and usage.latency_ms >= 0


async def test_log_fields_have_the_same_keys_for_every_provider():
    fields = [
        (await build(_OUTPUT).summarize(title="제목", body="본문")).usage.as_log_fields()
        for build in (_anthropic, _ollama, lambda _: FakeProvider())
    ]
    expected = {
        "provider",
        "model",
        "latency_ms",
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_creation_tokens",
    }
    # None인 값도 키는 남는다 — 키 집합이 같아야 공급자를 바꿔도 같은 질의가 돈다
    assert [set(f) for f in fields] == [expected] * 3
    # 금액은 싣지 않는다(단가는 설정에 없다) — 예전의 cost_usd가 돌아오면 여기서 걸린다
    assert not any("cost" in key for f in fields for key in f)


@pytest.mark.parametrize(("build", "name", "cache_read", "cache_creation"), PROVIDERS)
async def test_rejected_output_still_carries_the_tokens_it_cost(
    build, name, cache_read, cache_creation
):
    # 스키마가 거부한 출력도 토큰은 이미 썼다. 예외에 사용량이 없으면 실행 합계가 작게 나온다.
    with pytest.raises(LLMError) as excinfo:
        await build(_BAD_OUTPUT).summarize(title="제목", body="본문")

    usage = excinfo.value.usage
    assert usage is not None
    assert (usage.provider, usage.input_tokens, usage.output_tokens) == (name, 120, 40)


async def test_fake_provider_usage_is_deterministic_and_derived_from_input():
    provider = FakeProvider(LLMSummary(summary_lines=["가나", "다"], keywords=["k"]))
    first = await provider.summarize(title="제목", body="본문 내용")
    second = await provider.summarize(title="제목", body="본문 내용")

    assert first.usage == second.usage  # 시계를 재지 않는다 → 합계를 정확한 숫자로 검증 가능
    assert first.usage == LLMUsage(
        provider="fake",
        model="fake",
        latency_ms=FAKE_LATENCY_MS,
        input_tokens=len("제목") + len("본문 내용"),
        output_tokens=len("가나") + len("다"),
        cache_read_tokens=0,
        cache_creation_tokens=0,
    )


async def test_summarize_content_passes_usage_through():
    provider = FakeProvider(LLMSummary(summary_lines=["x"], keywords=["k"]))
    data = await summarize_content(
        title="t", body="<p>body</p>", provider=provider, chars_per_min=500
    )
    # 사용량은 실제로 보낸 입력(HTML 제거 뒤) 기준이다
    assert data.usage.input_tokens == len("t") + len("body")


@pytest.mark.parametrize(
    ("value", "expected"),
    [(120, 120), (0, 0), (12.0, 12), (None, None), ("120", None), (True, None), ([], None)],
)
def test_token_count_accepts_numbers_only(value, expected):
    assert token_count(value) == expected


def test_result_adds_usage_and_counts_calls_without_usage():
    result = SummarizeResult()
    result.add_usage(LLMUsage("anthropic", "m", 100, 10, 2, 3, 4))
    result.add_usage(LLMUsage("ollama", "m", 50, 7, 1))  # 캐시 None → 0으로 더한다
    result.add_usage(LLMUsage("ollama", "m", 60_000))  # 타임아웃: 토큰 없음, 시간만
    result.add_usage(None)  # 사용량을 싣지 않은 실패 — 호출 횟수에는 든다

    assert {
        key: result.as_dict()[key]
        for key in (
            "llm_calls",
            "input_tokens",
            "output_tokens",
            "cache_read_tokens",
            "cache_creation_tokens",
            "llm_latency_ms",
        )
    } == {
        "llm_calls": 4,
        "input_tokens": 17,
        "output_tokens": 3,
        "cache_read_tokens": 3,
        "cache_creation_tokens": 4,
        "llm_latency_ms": 60_150,
    }


def test_usage_totals_do_not_take_part_in_result_equality():
    # 지연은 실행마다 다르다. ==는 "처리 결과가 같은가"만 본다 — 사용량은 필드로 확인한다.
    measured = SummarizeResult(summarized=1)
    measured.add_usage(LLMUsage("ollama", "m", 1234, 10, 5))
    assert measured == SummarizeResult(summarized=1)
    assert measured != SummarizeResult(summarized=2)
