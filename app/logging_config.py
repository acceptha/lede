"""구조화 로깅(JSON) — Flower 대신 로그로 관측 (DESIGN §2·§8 "관측"). 외부 의존성 없음.

worker/scheduler/app가 내는 모든 로그를 JSON 한 줄로 stdout에 출력한다 — lede.* 뿐 아니라
Arq·APScheduler·uvicorn의 로그도 같은 모양이다. 한 스트림에 일반 텍스트가 섞이면 줄 단위로
파싱할 수 없고, 잡 타임아웃·처리되지 않은 예외는 Arq의 로그에만 나온다.
logger.info("event", extra={...})로 넘긴 필드를 JSON에 그대로 포함 → 비용·잡·실패 파싱 가능.

실행 문맥(run context): 한 잡이 남기는 줄들을 하나로 묶는 값(job_id·job_try·digest_date)을
contextvars에 두고, 핸들러의 필터가 모든 레코드에 실어 준다. 로그를 남기는 쪽(수집·요약·
provider)은 자기가 어느 잡 안에서 도는지 몰라도 된다 — 인자로 끌고 다니지 않는다.
"""

import contextvars
import json
import logging
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from types import MappingProxyType
from typing import Any, TextIO

# 로그에 싣는 오류 문구의 최대 글자 수. 오류 문구는 남이 만든다 — pydantic 오류 하나가
# 735 KB였던 적이 있고, SQLAlchemy의 DBAPIError는 SQL과 파라미터 조각을 문구에 싣는다.
ERROR_TEXT_LIMIT = 500
# 메시지 본문의 상한. lede.*의 메시지는 이벤트 이름이라 닿지 않는다 — 서드파티 로그용이다
# (Arq는 실패한 잡의 예외 문구를 메시지에 그대로 넣는다).
MESSAGE_LIMIT = 2000
# traceback의 상한. 넘으면 앞(어디서 시작했나)과 뒤(어디서 터졌나)를 남기고 가운데를 버린다.
TRACEBACK_LIMIT = 4000

# 핸들러를 다는 서드파티 로거. 하위 로거(arq.worker, apscheduler.scheduler, uvicorn.error 등)는
# 여기로 전파된다.
THIRD_PARTY_LOGGERS = ("arq", "apscheduler", "uvicorn")

# 표준 LogRecord 속성 집합 — 이 외의 키를 extra로 보고 JSON에 포함한다.
# color_message: uvicorn이 터미널용으로 붙이는 ANSI 색 문자열. msg와 같은 내용이라 버린다.
_STD_ATTRS = set(logging.makeLogRecord({}).__dict__) | {
    "message",
    "asctime",
    "taskName",
    "color_message",
}


def truncate_text(text: str, limit: int = ERROR_TEXT_LIMIT) -> str:
    """남이 만든 문구를 로그에 싣기 전에 자른다."""
    return text if len(text) <= limit else text[:limit]


def describe_error(exc: BaseException) -> str:
    """예외를 로그 필드 하나로: "종류: 문구"를 ERROR_TEXT_LIMIT자까지.

    `f"{type(exc).__name__}: {exc}"[:500]`을 곳곳에 다시 쓰지 않기 위한 한 곳이다 — 한 군데가
    자르기를 빠뜨리면 그 줄만 SQL·파라미터를 통째로 싣는다.
    """
    return truncate_text(f"{type(exc).__name__}: {exc}")


def _bound_traceback(text: str, limit: int = TRACEBACK_LIMIT) -> str:
    if len(text) <= limit:
        return text
    head = limit // 4
    tail = limit - head
    return f"{text[:head]}\n... [{len(text) - limit} chars omitted] ...\n{text[-tail:]}"


# --- 실행 문맥 ---------------------------------------------------------------------

# 값은 바꾸지 않는 매핑이다(매번 새 dict를 만들어 set한다). 같은 dict를 고쳐 쓰면 문맥을
# 복사해 간 다른 태스크가 그 변경을 함께 본다 — contextvars가 복사하는 것은 참조다.
_EMPTY: Mapping[str, Any] = MappingProxyType({})
_RUN_CONTEXT: contextvars.ContextVar[Mapping[str, Any]] = contextvars.ContextVar(
    "lede_run_context", default=_EMPTY
)


def current_run_context() -> Mapping[str, Any]:
    """지금 태스크의 실행 문맥. 잡 밖에서는 비어 있다."""
    return _RUN_CONTEXT.get()


@contextmanager
def run_context(**fields: Any) -> Iterator[None]:
    """블록 동안 실행 문맥에 필드를 더하고, 나갈 때(예외·취소 포함) 들어오기 전 값으로 되돌린다.

    None인 값은 싣지 않는다. 블록 안에서 add_run_context로 더한 필드도 함께 사라진다 —
    reset은 "이 set 직전의 값"으로 돌아가기 때문이다.
    """
    token = _RUN_CONTEXT.set(_merged(fields))
    try:
        yield
    finally:
        _RUN_CONTEXT.reset(token)


def add_run_context(**fields: Any) -> None:
    """이미 열린 run_context 블록에 필드를 더한다(잡이 도중에 확정하는 값: digest_date).

    되돌리는 것은 바깥 run_context가 한다. 블록 밖에서 부르면 그 태스크가 끝날 때까지 남는다.
    """
    _RUN_CONTEXT.set(_merged(fields))


def _merged(fields: Mapping[str, Any]) -> Mapping[str, Any]:
    added = {k: v for k, v in fields.items() if v is not None}
    return MappingProxyType({**_RUN_CONTEXT.get(), **added})


class RunContextFilter(logging.Filter):
    """실행 문맥의 필드를 레코드에 싣는다. 레코드에 이미 있는 값(extra)은 덮지 않는다.

    필터는 레코드를 만든 그 호출 안에서(같은 태스크에서) 돌므로, 읽는 문맥이 곧 로그를 남긴
    잡의 문맥이다.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        for key, value in _RUN_CONTEXT.get().items():
            if not hasattr(record, key):
                setattr(record, key, value)
        return True


# --- 포매터·핸들러 -----------------------------------------------------------------


class JsonFormatter(logging.Formatter):
    """레코드 하나 = JSON 한 줄. 공통 키는 ts·level·logger·msg, 나머지는 extra 필드."""

    def format(self, record: logging.LogRecord) -> str:
        data: dict = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "msg": truncate_text(record.getMessage(), MESSAGE_LIMIT),
        }
        for key, value in record.__dict__.items():
            if key not in _STD_ATTRS and not key.startswith("_"):
                data[key] = value
        if record.exc_info and record.exc_info[0] is not None:
            # traceback은 여러 줄 텍스트가 아니라 이 줄의 필드다(줄바꿈은 JSON이 \n으로 적는다).
            # 종류·문구를 따로 두는 이유: traceback이 잘려도 "무엇이 났는가"는 항상 남는다.
            data["exc_type"] = record.exc_info[0].__name__
            data["exc_msg"] = truncate_text(str(record.exc_info[1]))
            data["exc"] = _bound_traceback(self.formatException(record.exc_info))
        if record.stack_info:
            data["stack"] = _bound_traceback(self.formatStack(record.stack_info))
        return json.dumps(data, ensure_ascii=False, default=str)


class _StdoutHandler(logging.StreamHandler):
    """쓸 때마다 그 시점의 sys.stdout에 쓴다(표준 라이브러리의 _StderrHandler와 같은 방식).

    만들 때의 sys.stdout을 붙잡아 두면, 그 뒤 stdout을 바꿔 끼우는 쪽(pytest의 캡처 등)에서
    이미 닫힌 스트림에 쓰게 된다.
    """

    def __init__(self) -> None:
        logging.Handler.__init__(self)

    @property
    def stream(self) -> TextIO:
        return sys.stdout


class _DropLivenessProbe(logging.Filter):
    """uvicorn 접근 로그에서 성공한 `GET /health`만 버린다.

    compose의 healthcheck가 몇 초마다 부르는 줄이다 — 하루 수천 줄이 파이프라인의 몇 줄을
    덮는다. 실패한 확인(200이 아님)과 /health/ready를 포함한 다른 요청은 그대로 남긴다.
    uvicorn 접근 레코드의 args: (client_addr, method, path, http_version, status_code).
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        probe = (
            isinstance(args, tuple)
            and len(args) == 5
            and args[1] == "GET"
            and args[2] == "/health"
            and args[4] == 200
        )
        return not probe


def _is_ours(handler: logging.Handler) -> bool:
    return bool(getattr(handler, "_lede_json", False))


def setup_logging(level: int = logging.INFO) -> None:
    """lede.*와 Arq·APScheduler·uvicorn 로그를 JSON으로 stdout에 출력. 여러 번 불러도 같다.

    핸들러 하나를 네 로거('lede' + THIRD_PARTY_LOGGERS)에 달고 모두 propagate=False로 둔다 —
    레코드 하나는 한 번만 나온다. 루트 로거에는 달지 않는다: 라이브러리 전부(SQLAlchemy·httpx
    등)의 로그까지 받게 되고, 무엇이 나올지를 이 프로젝트가 정하지 못한다.

    서드파티 로거는 **부르는 시점에 달려 있던 핸들러를 떼어 낸다**. 그 핸들러들이 일반
    텍스트로 찍는 쪽이고, 남겨 두면 같은 레코드가 두 번 나온다. 그래서 호출 시점이 중요하다:
    - uvicorn: Config()가 자기 dictConfig를 적용한 **뒤에** 앱을 import한다(uvicorn/config.py)
      → app.main의 import 시점 호출이 그 핸들러를 대신한다. 접근 로그(uvicorn.access)는 자기
      핸들러를 떼고 'uvicorn'으로 전파시켜 같은 모양으로 남긴다.
    - Arq: CLI가 워커 모듈을 import한 **뒤에** 자기 dictConfig를 적용한다(arq/cli.py)
      → import 시점에 부르면 덮인다. 워커의 startup에서 부른다. 그 전에 찍히는 기동 로그
      두 줄까지 JSON으로 받으려면 `arq --custom-log-dict app.logging_config.ARQ_LOG_CONFIG`.
    - APScheduler: 스스로 핸들러를 달지 않는다(그래서 WARNING 이상만, 시각 없이 stderr에
      나왔다). 스케줄러 main이 맨 먼저 부른다.

    'lede' 로거의 다른 핸들러는 건드리지 않는다 — 테스트·측정 스크립트가 자기 핸들러를 붙인다.
    """
    lede = logging.getLogger("lede")
    handler = next((h for h in lede.handlers if _is_ours(h)), None)
    if handler is None:
        handler = _StdoutHandler()
        handler.setFormatter(JsonFormatter())
        handler.addFilter(RunContextFilter())
        handler._lede_json = True  # type: ignore[attr-defined]
        lede.addHandler(handler)
    lede.setLevel(level)
    lede.propagate = False

    for name in THIRD_PARTY_LOGGERS:
        _take_over(logging.getLogger(name), handler, level)

    access = logging.getLogger("uvicorn.access")
    for existing in list(access.handlers):
        access.removeHandler(existing)
    access.propagate = True  # → 'uvicorn'의 핸들러 하나로
    if not any(isinstance(f, _DropLivenessProbe) for f in access.filters):
        access.addFilter(_DropLivenessProbe())


def _take_over(logger: logging.Logger, handler: logging.Handler, level: int) -> None:
    for existing in list(logger.handlers):
        if existing is not handler:
            logger.removeHandler(existing)
    if handler not in logger.handlers:
        logger.addHandler(handler)
    logger.setLevel(level)
    logger.propagate = False


# `arq --custom-log-dict`용 dictConfig. Arq CLI는 이 설정을 워커 기동 전에 적용하므로
# startup(setup_logging)보다 먼저 찍히는 줄("Starting worker ...", Redis 정보)도 JSON이 된다.
# 'arq'만 설정한다 — 'lede' 등은 startup의 setup_logging이 맡고, 그때 여기서 단 핸들러도
# 공용 핸들러로 바뀐다(레코드가 두 번 나오지 않는다).
ARQ_LOG_CONFIG: dict[str, Any] = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {"run_context": {"()": "app.logging_config.RunContextFilter"}},
    "formatters": {"json": {"()": "app.logging_config.JsonFormatter"}},
    "handlers": {
        "json": {
            "class": "logging.StreamHandler",
            "stream": "ext://sys.stdout",
            "formatter": "json",
            "filters": ["run_context"],
        }
    },
    "loggers": {"arq": {"handlers": ["json"], "level": "INFO", "propagate": False}},
}
