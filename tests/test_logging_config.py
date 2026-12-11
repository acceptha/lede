"""로깅 설정 테스트 — 실행 문맥(contextvars), 서드파티 로그의 JSON 통일, 예외 한 줄.

실제 핸들러를 달고 stdout에 찍힌 줄을 읽는다(capsys) — 운영에서 로그를 읽는 쪽이 보는 것이
그 줄이기 때문이다. 포매터의 기본 동작(필드 포함 등)은 tests/test_logging.py에 있다.
"""

import asyncio
import json
import logging
import logging.config
from collections.abc import Iterator

import pytest
from uvicorn.config import LOGGING_CONFIG as UVICORN_LOGGING_CONFIG

from app.logging_config import (
    ARQ_LOG_CONFIG,
    ERROR_TEXT_LIMIT,
    MESSAGE_LIMIT,
    TRACEBACK_LIMIT,
    RunContextFilter,
    add_run_context,
    current_run_context,
    describe_error,
    run_context,
    setup_logging,
)

COMMON_KEYS = {"ts", "level", "logger", "msg"}
_TOUCHED = ("lede", "arq", "apscheduler", "uvicorn", "uvicorn.error", "uvicorn.access")


@pytest.fixture(autouse=True)
def _restore_loggers() -> Iterator[None]:
    """setup_logging은 전역 로거를 바꾼다 — 테스트가 끝나면 들어오기 전 상태로 되돌린다."""
    saved = {
        name: (list(lg.handlers), list(lg.filters), lg.level, lg.propagate)
        for name in _TOUCHED
        for lg in [logging.getLogger(name)]
    }
    yield
    for name, (handlers, filters, level, propagate) in saved.items():
        lg = logging.getLogger(name)
        lg.handlers[:] = handlers
        lg.filters[:] = filters
        lg.setLevel(level)
        lg.propagate = propagate


def _lines(capsys: pytest.CaptureFixture[str]) -> list[dict]:
    """stdout에 찍힌 줄을 전부 JSON으로 읽는다. 한 줄이라도 JSON이 아니면 여기서 실패한다."""
    out, err = capsys.readouterr()
    assert err == ""  # 일반 텍스트로 stderr에 새는 줄이 없어야 한다
    return [json.loads(line) for line in out.splitlines()]


# --- 실행 문맥 ---------------------------------------------------------------------


def test_filter_injects_run_context_into_every_line(capsys):
    setup_logging()
    with run_context(job="run_pipeline", job_id="pipeline:2026-12-10", job_try=2):
        add_run_context(digest_date="2026-12-10")
        # 로그를 남기는 쪽은 문맥을 모른다 — extra에 넣지 않아도 실린다
        logging.getLogger("lede.summarize").warning("x", extra={"event": "x", "content_id": 7})

    [line] = _lines(capsys)
    assert line["job"] == "run_pipeline"
    assert line["job_id"] == "pipeline:2026-12-10"
    assert line["job_try"] == 2
    assert line["digest_date"] == "2026-12-10"
    assert line["content_id"] == 7


def test_run_context_is_absent_outside_a_job(capsys):
    setup_logging()
    with run_context(job_id="a", job_try=1):
        pass
    logging.getLogger("lede.api").info("outside")

    [line] = _lines(capsys)
    assert current_run_context() == {}
    assert {"job", "job_id", "job_try", "digest_date"}.isdisjoint(line)


def test_explicit_extra_wins_over_run_context(capsys):
    setup_logging()
    with run_context(job_try=1):
        logging.getLogger("lede.worker").info("x", extra={"job_try": 3})

    [line] = _lines(capsys)
    assert line["job_try"] == 3


def test_run_context_skips_none_values():
    with run_context(job_id=None, job_try=1):
        assert dict(current_run_context()) == {"job_try": 1}


def test_run_context_is_reset_on_exception_including_fields_added_inside():
    with pytest.raises(ValueError), run_context(job_id="a"):
        add_run_context(digest_date="2026-12-10")
        raise ValueError("boom")
    assert current_run_context() == {}


async def test_run_context_is_reset_on_cancellation():
    async def job() -> None:
        with run_context(job_id="a"):
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await job()  # 태스크를 거치지 않고 직접 — 되돌리지 않으면 이 태스크에 남는다
    assert current_run_context() == {}


async def test_run_context_does_not_leak_between_concurrent_jobs():
    # Arq는 잡마다 태스크를 만든다(gather도 코루틴을 태스크로 감싼다). 두 잡이 번갈아
    # 돌면서 로그를 남겨도 각 줄에는 자기 문맥만 실려야 한다.
    records: list[logging.LogRecord] = []

    class Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = Collect()
    handler.addFilter(RunContextFilter())
    logger = logging.getLogger("lede.test_isolation")
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    other_started = {"a": asyncio.Event(), "b": asyncio.Event()}

    async def job(name: str, other: str) -> None:
        with run_context(job_id=name, job_try=1):
            other_started[name].set()
            await other_started[other].wait()  # 상대가 자기 문맥을 set한 뒤에야 로그를 남긴다
            for step in range(3):
                add_run_context(digest_date=f"date-{name}")
                logger.info("step", extra={"expected": name, "step": step})
                await asyncio.sleep(0)  # 매 줄마다 상대에게 넘긴다

    try:
        await asyncio.gather(job("a", "b"), job("b", "a"))
    finally:
        logger.removeHandler(handler)

    assert len(records) == 6
    assert {r.expected for r in records} == {"a", "b"}  # type: ignore[attr-defined]
    for record in records:
        assert record.job_id == record.expected  # type: ignore[attr-defined]
        assert record.digest_date == f"date-{record.expected}"  # type: ignore[attr-defined]
    # 잡을 띄운 쪽(워커의 폴링 루프에 해당)의 문맥에도 남지 않는다
    assert current_run_context() == {}


# --- 서드파티 로그도 같은 모양 -----------------------------------------------------


@pytest.mark.parametrize(
    "name", ["lede.worker", "arq.worker", "apscheduler.scheduler", "uvicorn.error"]
)
def test_every_logger_emits_one_json_line_with_the_same_keys(capsys, name):
    setup_logging()
    logging.getLogger(name).info("job %s done in %0.2fs", "pipeline:2026-12-10", 1.5)

    [line] = _lines(capsys)  # 한 번만 — 두 핸들러가 같은 레코드를 찍지 않는다
    assert COMMON_KEYS <= set(line)
    assert line["logger"] == name
    assert line["level"] == "INFO"
    assert line["msg"] == "job pipeline:2026-12-10 done in 1.50s"
    assert "T" in line["ts"]  # 날짜가 있는 시각 (Arq 기본 포맷은 시:분:초뿐이었다)


def test_third_party_lines_inside_a_job_carry_the_run_context(capsys):
    setup_logging()
    with run_context(job_id="pipeline:2026-12-10", job_try=1):
        logging.getLogger("arq.worker").info("x")
    [line] = _lines(capsys)
    assert line["job_id"] == "pipeline:2026-12-10"


def test_setup_replaces_the_handlers_uvicorn_installed(capsys):
    # uvicorn은 앱을 import하기 전에 자기 dictConfig를 적용한다. 그 핸들러를 남겨 두면
    # 같은 줄이 일반 텍스트(stderr)와 JSON으로 두 번 나온다.
    logging.config.dictConfig(UVICORN_LOGGING_CONFIG)
    setup_logging()
    setup_logging()  # 두 번 불러도 같다

    logging.getLogger("uvicorn.error").info("Started server process [%d]", 1)
    logging.getLogger("uvicorn.access").info(
        '%s - "%s %s HTTP/%s" %d', "10.0.0.1:5000", "GET", "/interests", "1.1", 200
    )

    lines = _lines(capsys)
    assert [line["logger"] for line in lines] == ["uvicorn.error", "uvicorn.access"]
    assert lines[1]["msg"] == '10.0.0.1:5000 - "GET /interests HTTP/1.1" 200'


def test_uvicorn_color_message_is_not_a_field(capsys):
    setup_logging()
    logging.getLogger("uvicorn.error").info("x", extra={"color_message": "\x1b[32mx\x1b[0m"})
    [line] = _lines(capsys)
    assert "color_message" not in line


@pytest.mark.parametrize(
    ("method", "path", "status", "kept"),
    [
        ("GET", "/health", 200, False),  # compose healthcheck — 하루 수천 줄
        ("GET", "/health", 500, True),  # 실패한 확인은 남긴다
        ("GET", "/health/ready", 200, True),
        ("GET", "/interests", 200, True),
    ],
)
def test_access_log_drops_only_successful_liveness_probes(capsys, method, path, status, kept):
    setup_logging()
    logging.getLogger("uvicorn.access").info(
        '%s - "%s %s HTTP/%s" %d', "127.0.0.1:1", method, path, "1.1", status
    )
    assert len(_lines(capsys)) == (1 if kept else 0)


def test_arq_log_config_is_json_and_setup_does_not_double_it(capsys):
    # `arq --custom-log-dict app.logging_config.ARQ_LOG_CONFIG`가 적용하는 설정
    logging.config.dictConfig(ARQ_LOG_CONFIG)
    logging.getLogger("arq.worker").info("Starting worker for %d functions", 6)
    setup_logging()  # 워커의 startup
    logging.getLogger("arq.worker").info("after startup")

    lines = _lines(capsys)
    assert [line["msg"] for line in lines] == ["Starting worker for 6 functions", "after startup"]
    assert all(COMMON_KEYS <= set(line) for line in lines)


def test_setup_keeps_other_handlers_on_the_lede_logger():
    # 테스트·측정 스크립트가 'lede'에 붙인 핸들러는 떼지 않는다
    mine = logging.NullHandler()
    logging.getLogger("lede").addHandler(mine)
    setup_logging()
    assert mine in logging.getLogger("lede").handlers


# --- 예외는 한 줄의 필드 -----------------------------------------------------------


def _raise_deep(depth: int) -> None:
    if depth == 0:
        raise ValueError("bottom\nsecond line")
    _raise_deep(depth - 1)


def test_exception_is_one_line_with_type_message_and_traceback(capsys):
    setup_logging()
    try:
        _raise_deep(2)
    except ValueError:
        # Arq가 실패한 잡을 남길 때와 같은 호출(logger.exception)
        logging.getLogger("arq.worker").exception("job failed")

    out, _ = capsys.readouterr()
    assert out.count("\n") == 1  # traceback이 여러 줄로 풀리지 않는다
    line = json.loads(out)
    assert line["level"] == "ERROR"
    assert line["exc_type"] == "ValueError"
    assert line["exc_msg"] == "bottom\nsecond line"
    assert "Traceback (most recent call last)" in line["exc"]
    assert "_raise_deep" in line["exc"]


def test_traceback_and_messages_are_bounded(capsys):
    setup_logging()
    huge = "x" * 100_000  # 남이 만든 오류 문구 — 735 KB였던 적이 있다
    try:
        raise RuntimeError("INSERT INTO contents " + huge)
    except RuntimeError:
        # Arq는 실패한 잡의 예외 문구를 메시지에도 넣는다
        logging.getLogger("arq.worker").exception("job failed, RuntimeError: %s", huge)

    out, _ = capsys.readouterr()
    assert len(out) < 10_000  # 한 줄이 문구 크기(100 KB)를 따라가지 않는다
    line = json.loads(out)
    assert len(line["msg"]) == MESSAGE_LIMIT
    assert len(line["exc_msg"]) == ERROR_TEXT_LIMIT
    assert len(line["exc"]) < TRACEBACK_LIMIT + 100  # 생략 표시만큼만 더
    assert "chars omitted" in line["exc"]
    assert line["exc"].startswith("Traceback")  # 앞(어디서 시작했나)은 남는다
    assert line["exc_type"] == "RuntimeError"
    assert line["exc_msg"].startswith("INSERT INTO contents")  # 무엇이 났는지도


def test_describe_error_names_the_type_and_cuts_at_the_shared_limit():
    assert describe_error(ValueError("bad")) == "ValueError: bad"
    assert len(describe_error(ValueError("y" * 10_000))) == ERROR_TEXT_LIMIT
