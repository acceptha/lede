"""설정 검증 단위 테스트 — 잘못된 값이 기동 시점에 드러나는지.

Settings는 값을 (1) 생성자 인자 (2) 환경변수 (3) .env 순으로 찾는다. 여기서는
`_env_file=None`으로 .env를 끄고, 검사하는 필드는 항상 생성자 인자로 넘긴다 —
인자가 환경변수보다 우선이라 개발자 PC의 설정과 무관하게 결과가 같다.
기본값을 보는 테스트만 해당 환경변수를 지운 뒤 만든다.
"""

import pytest
from pydantic import ValidationError

from app.collect.rss import DEFAULT_MAX_FEED_BYTES, DEFAULT_TOTAL_TIMEOUT
from app.config import Settings


def _settings(**overrides) -> Settings:
    return Settings(_env_file=None, **overrides)


def test_defaults_are_valid(monkeypatch):
    # 기본값은 생성자 인자로 줄 수 없으니, 환경변수가 끼어들지 못하게 지운다
    for name in ("SCORING_STRATEGY", "LLM_PROVIDER", "SCHEDULE_TIMEZONE"):
        monkeypatch.delenv(name, raising=False)
    settings = _settings()
    assert settings.scoring_strategy == "jaccard"
    assert settings.llm_provider == "fake"
    assert settings.schedule_timezone == "Asia/Seoul"


@pytest.mark.parametrize(
    "field,value",
    [
        ("scoring_strategy", "embeding"),  # 오타 — 예전엔 조용히 jaccard로 동작했다
        ("llm_provider", "openai"),
        ("embedding_provider", "openai"),
        ("email_provider", "ses"),  # 미구현 (DESIGN §8)
    ],
)
def test_unknown_choice_is_rejected(field, value):
    with pytest.raises(ValidationError):
        _settings(**{field: value})


def test_feed_limit_defaults_match_fetch_feed_defaults(monkeypatch):
    # 같은 기본값이 두 곳(설정, fetch_feed의 인자 기본값)에 있다. 운영 경로는 설정 값을
    # 넘기지만, 설정 없이 fetch_feed를 부르는 쪽(scripts/)이 다른 상한으로 돌지 않게 고정한다.
    for name in ("COLLECT_MAX_FEED_BYTES", "COLLECT_FETCH_TIMEOUT_SECONDS"):
        monkeypatch.delenv(name, raising=False)
    settings = _settings()
    assert settings.collect_max_feed_bytes == DEFAULT_MAX_FEED_BYTES == 5 * 1024 * 1024
    assert settings.collect_fetch_timeout_seconds == DEFAULT_TOTAL_TIMEOUT == 30.0


def test_feed_limits_are_read_from_environment(monkeypatch):
    monkeypatch.setenv("COLLECT_MAX_FEED_BYTES", "1048576")
    monkeypatch.setenv("COLLECT_FETCH_TIMEOUT_SECONDS", "12.5")
    settings = _settings()
    assert settings.collect_max_feed_bytes == 1048576
    assert settings.collect_fetch_timeout_seconds == 12.5


# --- DB URL 드라이버 -----------------------------------------------------------


def test_asyncpg_database_url_is_accepted():
    url = "postgresql+asyncpg://lede:lede@localhost:5433/lede"
    assert _settings(database_url=url).database_url == url


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://lede:lede@localhost:5433/lede",  # 드라이버 생략 = 동기 psycopg2
        "postgresql+psycopg2://lede:lede@localhost:5433/lede",
        "postgres://lede:lede@localhost:5433/lede",  # 호스팅 서비스가 흔히 주는 형태
        "sqlite+aiosqlite:///lede.db",  # async지만 Postgres가 아니다 (JSONB·pgvector 사용)
        "localhost:5433/lede",  # 스킴 없음
        "",
    ],
)
def test_non_asyncpg_database_url_is_rejected(url):
    # 예전엔 통과하고, async 엔진이 만들어지거나 첫 쿼리가 나갈 때에야 터졌다
    with pytest.raises(ValidationError) as exc:
        _settings(database_url=url)
    error = exc.value.errors()[0]
    assert error["loc"] == ("database_url",)
    # 무엇으로 고쳐야 하는지 메시지에 드러나야 한다
    assert "postgresql+asyncpg://" in error["msg"]


def test_database_url_error_message_does_not_leak_password():
    with pytest.raises(ValidationError) as exc:
        _settings(database_url="postgresql://lede:s3cret@localhost:5433/lede")
    assert "s3cret" not in exc.value.errors()[0]["msg"]


def test_database_url_from_environment_is_validated(monkeypatch):
    # 실제 주입 경로는 환경변수다 (Alembic도 Settings를 거쳐 이 값을 읽는다)
    monkeypatch.setenv("DATABASE_URL", "postgresql://lede:lede@localhost:5433/lede")
    with pytest.raises(ValidationError):
        _settings()


# --- 스케줄 타임존 -------------------------------------------------------------


@pytest.mark.parametrize("timezone", ["Asia/Seoul", "UTC", "America/New_York"])
def test_known_timezone_is_accepted(timezone):
    assert _settings(schedule_timezone=timezone).schedule_timezone == timezone


@pytest.mark.parametrize(
    "timezone",
    [
        "Asia/Seoull",  # 오타 — 예전엔 통과하고 스케줄러 기동·날짜 계산 때에야 터졌다
        "KST",  # 흔히 쓰는 약어지만 IANA 이름이 아니다
        "",
        "../etc/passwd",  # 경로처럼 생긴 키
    ],
)
def test_unknown_timezone_is_rejected(timezone):
    with pytest.raises(ValidationError) as exc:
        _settings(schedule_timezone=timezone)
    # 어느 설정이 틀렸는지 오류에 드러나야 고칠 수 있다
    assert exc.value.errors()[0]["loc"] == ("schedule_timezone",)


def test_timezone_from_environment_is_validated(monkeypatch):
    # 실제 주입 경로는 환경변수다 — 그 경로에서도 검증이 도는지
    monkeypatch.setenv("SCHEDULE_TIMEZONE", "Asia/Seoull")
    with pytest.raises(ValidationError):
        _settings()


# --- 숫자 설정의 경계 ----------------------------------------------------------
# 각 필드의 "허용되는 가장자리"와 "바로 바깥"을 짝으로 고정한다. 제약을 실수로 풀거나
# (gt=0 → ge=0) 좁히면 여기서 드러난다.


@pytest.mark.parametrize(
    "field,value",
    [
        ("schedule_hour", 0),
        ("schedule_hour", 23),
        ("schedule_minute", 0),
        ("schedule_minute", 59),
        ("digest_top_n", 1),
        ("digest_candidate_days", 1),
        ("summarize_batch_limit", 1),
        ("embed_batch_limit", 1),
        ("summarize_max_chars", 1),
        ("collect_max_tries", 1),
        ("collect_max_feed_bytes", 1),
        ("collect_fetch_timeout_seconds", 0.5),  # 초 단위 실수 — 1초 미만도 받는다
        ("deadletter_max_attempts", 1),
        ("chars_per_min", 1),
        ("ollama_num_ctx", 1),
        ("ollama_num_gpu", 0),  # 0은 "CPU만"이라는 뜻이 있는 값 — 유일하게 0을 받는다
        ("ollama_num_gpu", None),  # 비워 두면 Ollama가 정한다
    ],
)
def test_numeric_boundary_is_accepted(field, value):
    assert getattr(_settings(**{field: value}), field) == value


@pytest.mark.parametrize(
    "field,value",
    [
        ("schedule_hour", -1),
        ("schedule_hour", 24),  # 24시는 없다 — CronTrigger가 뜨는 시점이 아니라 여기서 막는다
        ("schedule_minute", -1),
        ("schedule_minute", 60),
        ("digest_top_n", 0),  # 0건짜리 다이제스트는 "매일 발송 스킵"과 같다
        ("digest_top_n", -1),
        ("digest_candidate_days", 0),  # 후보 기간 0일 → 후보가 항상 비어 버린다
        ("digest_candidate_days", -1),
        ("summarize_batch_limit", 0),  # 0이면 요약이 영원히 한 건도 진행되지 않는다
        ("summarize_batch_limit", -1),
        ("embed_batch_limit", 0),  # 0이면 임베딩이 영원히 한 건도 진행되지 않는다
        ("embed_batch_limit", -1),
        ("summarize_max_chars", 0),
        ("collect_max_tries", 0),  # 0회 시도 = 수집하지 않음
        ("collect_max_tries", -1),
        ("collect_max_feed_bytes", 0),  # 0바이트 상한 = 모든 피드를 거부
        ("collect_max_feed_bytes", -1),
        ("collect_fetch_timeout_seconds", 0),  # 0초 = 모든 수집이 즉시 시간 초과
        ("collect_fetch_timeout_seconds", -1),
        ("deadletter_max_attempts", 0),  # 0이면 실패 한 번 없이도 park 조건이 참이 된다
        ("deadletter_max_attempts", -1),
        ("chars_per_min", 0),  # 읽기 시간 계산의 분모
        ("ollama_num_ctx", 0),
        ("ollama_num_gpu", -1),
    ],
)
def test_numeric_out_of_range_is_rejected(field, value):
    with pytest.raises(ValidationError) as exc:
        _settings(**{field: value})
    assert exc.value.errors()[0]["loc"] == (field,)


@pytest.mark.parametrize("field", ["schedule_hour", "digest_top_n", "summarize_batch_limit"])
def test_non_integer_is_rejected(field):
    # 환경변수는 전부 문자열로 들어온다. "8"은 8로 읽히지만 "8.5"·"eight"는 거부된다.
    assert getattr(_settings(**{field: "8"}), field) == 8
    for bad in ("8.5", "eight"):
        with pytest.raises(ValidationError):
            _settings(**{field: bad})


# --- dead-letter 재시도 간격 ---------------------------------------------------


def test_deadletter_retry_interval_default_sits_between_retry_window_and_schedule(monkeypatch):
    """기본값의 근거를 고정한다: 잡 재시도 구간보다 길고, 스케줄 간격(24시간)보다 짧다.

    아래쪽을 넘지 못하면 429 재시도가 방금 실패한 글을 다시 집어 attempts를 태우고,
    위쪽을 넘으면 다음 날 실행이 그 글을 건너뛴다.
    """
    from app import worker

    monkeypatch.delenv("DEADLETTER_RETRY_INTERVAL_HOURS", raising=False)
    hours = _settings().deadletter_retry_interval_hours
    worst_run_hours = worker.MAX_TRIES * worker.WorkerSettings.job_timeout / 3600
    assert worst_run_hours < hours < 24


@pytest.mark.parametrize("value", [0, 0.5, 12, 48])
def test_deadletter_retry_interval_accepts_zero_and_fractions(value):
    # 0은 "간격 없음"이라는 뜻이 있는 값이다. 분 단위로 줄이려면 소수로 준다.
    assert _settings(deadletter_retry_interval_hours=value).deadletter_retry_interval_hours == value


def test_deadletter_retry_interval_rejects_negative():
    with pytest.raises(ValidationError) as exc:
        _settings(deadletter_retry_interval_hours=-1)
    assert exc.value.errors()[0]["loc"] == ("deadletter_retry_interval_hours",)


# --- DB 시간 상한 · 다이제스트 락 대기 · 준비 상태 확인 ---------------------------


def test_db_timeout_defaults(monkeypatch):
    for name in (
        "DB_CONNECT_TIMEOUT_SECONDS",
        "DB_STATEMENT_TIMEOUT_SECONDS",
        "DIGEST_LOCK_TIMEOUT_SECONDS",
        "HEALTH_READY_TIMEOUT_SECONDS",
    ):
        monkeypatch.delenv(name, raising=False)
    settings = _settings()
    assert settings.db_connect_timeout_seconds == 5.0
    assert settings.db_statement_timeout_seconds == 30.0
    assert settings.digest_lock_timeout_seconds == 60.0
    assert settings.health_ready_timeout_seconds == 2.0


def test_default_timeouts_keep_their_order(monkeypatch):
    """기본값 사이의 관계를 고정한다 — 숫자 하나만 바꿔 근거가 깨지는 것을 막는다."""
    from app import worker

    for name in (
        "DB_CONNECT_TIMEOUT_SECONDS",
        "DB_STATEMENT_TIMEOUT_SECONDS",
        "DIGEST_LOCK_TIMEOUT_SECONDS",
        "HEALTH_READY_TIMEOUT_SECONDS",
        "DIGEST_CANDIDATE_DAYS",
    ):
        monkeypatch.delenv(name, raising=False)
    settings = _settings()
    # 준비 상태 확인은 연결 상한을 다 기다리지 않는다
    assert settings.health_ready_timeout_seconds < settings.db_connect_timeout_seconds
    # 문 하나가 잡 타임아웃까지 붙잡지 못한다
    assert settings.db_statement_timeout_seconds < worker.JOB_TIMEOUT_SECONDS
    # 락은 밀린 날짜마다 다시 잡는다 — 최악의 대기 합이 잡 타임아웃 안에 든다
    worst_lock_wait = (settings.digest_candidate_days + 1) * settings.digest_lock_timeout_seconds
    assert worst_lock_wait < worker.JOB_TIMEOUT_SECONDS


@pytest.mark.parametrize(
    "field,accepted,rejected",
    [
        ("db_connect_timeout_seconds", [0.1, 60], [0, -1, 60.1]),
        # 0.001초 = 1 ms. 그 아래는 ms 정수로 반올림하면 0("제한 없음")이 된다
        ("db_statement_timeout_seconds", [0.001, 600], [0, 0.0004, -1, 600.1]),
        ("digest_lock_timeout_seconds", [0.1, 300], [0, -1, 300.1]),
        ("health_ready_timeout_seconds", [0.1, 30], [0, -1, 30.1]),
    ],
)
def test_timeout_settings_validate_their_range(field, accepted, rejected):
    for good in accepted:
        assert getattr(_settings(**{field: good}), field) == good
    for bad in rejected:
        with pytest.raises(ValidationError) as exc:
            _settings(**{field: bad})
        assert exc.value.errors()[0]["loc"] == (field,)


def test_connect_args_carry_the_timeouts_to_the_driver():
    # 설정 → asyncpg.connect() 인자. 서버 쪽 값은 ms 문자열이고, 드라이버 쪽 상한은 서버
    # 쪽보다 길다(서버가 먼저 끊어야 오류가 분명하다 — app/db/session.py).
    from app.db.session import CLIENT_TIMEOUT_MARGIN_SECONDS, build_connect_args

    args = build_connect_args(
        _settings(db_connect_timeout_seconds=3, db_statement_timeout_seconds=1.5)
    )
    assert args["timeout"] == 3
    assert args["server_settings"] == {"statement_timeout": "1500"}
    assert args["command_timeout"] == 1.5 + CLIENT_TIMEOUT_MARGIN_SECONDS
    assert args["command_timeout"] > 1.5


def test_smallest_statement_timeout_does_not_round_to_unlimited():
    from app.db.session import build_connect_args

    args = build_connect_args(_settings(db_statement_timeout_seconds=0.001))
    assert args["server_settings"]["statement_timeout"] == "1"  # 0이면 제한 없음
