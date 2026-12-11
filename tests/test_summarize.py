"""요약 서비스 단위 테스트 — FakeProvider 주입, LLM 실호출 0회 (DESIGN §3-5).

읽기 시간을 LLM이 아니라 글자수로 계산하는지, HTML을 제거해 토큰을 아끼는지
(DESIGN §5 비용 최적화), 키워드를 정규화하는지(DESIGN §5 적용 정책 1)를 검증한다.
"""

import pytest
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError

from app.llm.providers.fake import FakeProvider
from app.llm.schema import LLMSummary
from app.summarize.pipeline import _is_item_save_error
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
