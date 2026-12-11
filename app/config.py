"""환경변수 기반 설정. 시크릿 하드코딩 금지 — 모든 값은 env → Settings로 주입.

선택지가 정해진 값은 Literal로 받는다. 오타(`SCORING_STRATEGY=embeding`)가 조용히
기본 동작으로 흘러가지 않고 기동 시점에 ValidationError로 드러나게 하기 위함이다.
"""

from functools import lru_cache
from typing import Literal, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, RedisDsn, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

# DB URL에 허용하는 유일한 스킴. 앱·워커·Alembic 모두 async 엔진이라 asyncpg만 쓴다 (DESIGN §2)
ASYNC_DB_SCHEME = "postgresql+asyncpg"

# 피드 한 건의 상한 두 가지의 기본값. 정의는 여기 한 곳이다 — app/collect/rss.py가 이 값을
# 가져다 fetch_feed의 인자 기본값으로 쓴다(설정 없이 부르는 scripts/·테스트용). 방향이
# 이쪽인 이유: 이 모듈은 app의 다른 모듈을 import하지 않아 순환이 생기지 않고, 반대로
# 하면 설정만 읽는 쪽(Alembic)까지 feedparser·httpx를 로드한다. 값의 근거는 rss.py 주석.
DEFAULT_COLLECT_MAX_FEED_BYTES = 5 * 1024 * 1024
DEFAULT_COLLECT_FETCH_TIMEOUT_SECONDS = 30.0

# 다이제스트 락 대기의 총 예산(초) = Arq 잡 타임아웃(app/worker.py JOB_TIMEOUT_SECONDS).
# 그 상수를 직접 가져오지 않는 이유: app.worker가 이 모듈을 import하므로 순환이 된다.
# 숫자가 두 곳에 있는 대신 tests/test_config.py가 둘이 같은지 고정한다.
DIGEST_LOCK_WAIT_BUDGET_SECONDS = 1800


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        # 검증 오류에 입력값을 싣지 않는다. pydantic은 기본으로 오류 문구 끝에
        # `input_value='postgresql://u:비밀번호@h/db'`를 붙이고, 그 문구는 기동 실패 로그
        # (컨테이너 로그, CI의 `docker compose logs`)에 그대로 남는다. 어느 필드가 왜
        # 틀렸는지는 필드 이름과 메시지로 충분하다.
        hide_input_in_errors=True,
    )

    # 필드는 관심사별로, 파이프라인이 흐르는 순서(수집 → 요약 → 임베딩 → 점수·다이제스트
    # → 발송)대로 둔다. 검증 함수는 필드 뒤에 모은다 — 필드 목록이 한눈에 읽히도록.

    # --- 앱 메타 ---
    app_name: str = "lede"
    environment: str = "local"

    # --- 영속 / 큐 ---
    # async 드라이버(asyncpg)만 허용 — 아래 _database_url_must_use_asyncpg 참고
    # repr=False: 두 URL은 비밀번호를 담을 수 있다(redis://:pw@host). repr(settings)가
    # 로그나 traceback에 찍혀도 값이 나오지 않게 한다. model_dump()에는 그대로 나온다 —
    # 값을 쓰는 쪽(엔진·Arq)이 문자열을 받아야 해서다. 설정을 통째로 로그에 싣지 말 것.
    database_url: str = Field(
        default="postgresql+asyncpg://lede:lede@postgres:5432/lede", repr=False
    )
    redis_url: RedisDsn = Field(default=RedisDsn("redis://redis:6379/0"), repr=False)
    # DB 연결·문 실행 시간 상한 (DESIGN §5 "외부 호출 상한"). 엔진에 넣는 곳은 app/db/session.py.
    # 연결 상한(초): asyncpg 기본은 60초다. Postgres는 같은 compose 네트워크에 있어 정상
    # 연결은 수십 ms라, 5초면 100배 가까운 여유다. 그보다 오래 걸리면 DB가 내려갔거나
    # 네트워크가 끊긴 것이고, 60초를 기다려도 결과는 같다 — API는 그만큼 늦게 503을 낸다.
    db_connect_timeout_seconds: float = Field(default=5.0, gt=0, le=60)
    # 문 하나의 실행 상한(초). 서버의 statement_timeout과 드라이버의 command_timeout에 쓴다.
    # 실측: 가장 무거운 정기 조회가 글 10,000건에서 한 자릿수 ms, 가장 큰 쓰기는 8,500자
    # 본문 INSERT와 임베딩 벡터 묶음 UPDATE로 역시 ms 단위다. 30초는 그 수천 배라 정상
    # 문이 걸릴 일이 없고, 걸렸다면 락 대기나 잘못된 쿼리다 — 잡 타임아웃(1,800초)까지
    # 붙잡히는 대신 그 문만 실패한다. 하한 0.001: statement_timeout은 ms 정수이고 0은
    # "제한 없음"이라, 반올림으로 0이 되는 값을 받으면 상한이 조용히 꺼진다.
    # 문이 아닌 대기(트랜잭션을 연 채 LLM·발송을 기다리는 시간, 유휴 연결)는 세지 않는다.
    db_statement_timeout_seconds: float = Field(default=30.0, ge=0.001, le=600)

    # --- 스케줄러 — 매일 정해진 시각에 run_pipeline enqueue (DESIGN §2) ---
    schedule_hour: int = Field(default=8, ge=0, le=23)
    schedule_minute: int = Field(default=0, ge=0, le=59)
    schedule_timezone: str = "Asia/Seoul"
    # 기동 시 따라잡기 — 스케줄러가 예정 시각을 지나서 뜨면 오늘 분을 한 번 건다
    # (app/scheduler.py catch_up_missed_run). 끄는 경우: 오후에 스택을 띄울 때마다
    # 파이프라인이 바로 도는 것을 원치 않는 로컬 개발, 외부 피드를 부르면 안 되는 CI.
    schedule_catch_up: bool = True

    # --- 수집 — 소스별 최대 시도 횟수 (결정론적 백오프, DESIGN §5) ---
    collect_max_tries: int = Field(default=3, gt=0)
    # 피드 한 건의 크기 상한(바이트, 압축을 푼 뒤 기준). 넘으면 그 소스는 실패로 처리하고
    # 재시도하지 않는다. feedparser는 문서 크기의 약 4.2배 메모리를 쓰고 파싱하는 동안
    # 이벤트 루프를 막는다(실측: 18 MB 피드 → 약 92 MB, 4.9초). 기본 5 MB는 측정한 가장 큰
    # 현실적 피드(50건 × 8,500자 = 0.63 MB)의 약 8배다. 근거는 app/collect/rss.py.
    collect_max_feed_bytes: int = Field(default=DEFAULT_COLLECT_MAX_FEED_BYTES, gt=0)
    # 피드 한 건을 받는 전체 시간 상한(초). httpx의 타임아웃(15초)은 읽기 사이의 간격만
    # 재므로, 조금씩 흘려보내는 서버가 잡 타임아웃(1800초)까지 수집을 붙잡을 수 있다.
    collect_fetch_timeout_seconds: float = Field(
        default=DEFAULT_COLLECT_FETCH_TIMEOUT_SECONDS, gt=0
    )

    # --- LLM provider — 기본은 가짜 provider(비용 0). 공급자 선택 근거는 DESIGN §11 ---
    # ANTHROPIC_API_KEY는 SDK가 env에서 직접 읽음 — Settings에 두지 않음(로깅 유출 방지)
    llm_provider: Literal["fake", "anthropic", "ollama"] = "fake"
    anthropic_model: str = "claude-haiku-4-5"  # 저비용 모델로 시작 (DESIGN §5 비용 최적화)
    # Ollama(로컬, 무료). 컨테이너에서는 host.docker.internal로 host의 Ollama 접근
    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "exaone3.5:2.4b"  # 한국어 특화 (LG EXAONE 3.5)
    # Ollama 컨텍스트 창(토큰). 지정하지 않으면 서버 기본값이 적용돼 긴 본문이
    # 조용히 잘린다 → 명시한다. 8192는 본문 상한 12000자(약 5,560토큰)가 다 들어가는 값
    # (실측: docs/OLLAMA.md).
    ollama_num_ctx: int = Field(default=8192, gt=0)
    # GPU에 올릴 레이어 수. 비워 두면 Ollama가 정한다. 0이면 CPU만 사용 — VRAM이 작은
    # GPU에서 모델 로딩이 CUDA 오류로 죽을 때의 우회 수단 (docs/OLLAMA.md 트러블슈팅)
    # `OLLAMA_NUM_GPU=`(빈 값)도 "비워 둠"으로 읽는다 — 아래 _empty_means_unset.
    ollama_num_gpu: int | None = Field(default=None, ge=0)

    # --- 요약 ---
    # LLM에 보내는 본문 상한(글자). 초과분은 잘라서 보낸다 — 비용·컨텍스트 창 통제.
    summarize_max_chars: int = Field(default=12000, gt=0)
    # 한 번의 실행에서 요약할 최대 건수 — 잡 시간(job_timeout)과 메모리의 상한.
    # 남은 글은 다음 실행이 이어서 처리한다(조회가 "요약 없는 글"이라 자동으로 이어짐).
    summarize_batch_limit: int = Field(default=50, gt=0)
    # 읽기 시간 계산용 분당 글자수 — LLM에 묻지 않고 직접 계산한다 (DESIGN §5)
    chars_per_min: int = Field(default=500, gt=0)
    # dead-letter — 요약 실패가 이 횟수 이상이면 park(재시도 제외) (DESIGN §5)
    deadletter_max_attempts: int = Field(default=3, gt=0)
    # 한 번 실패한 글을 다시 시도하기까지의 최소 간격(시간). attempts를 "잡 재시도"가
    # 아니라 "실행" 단위로 세기 위한 값이다 — 429로 run_pipeline이 처음부터 다시 돌아도
    # 방금 실패한 글은 건너뛴다. 기본 12시간의 근거:
    # - 아래쪽: 한 번의 스케줄 실행이 끝나기까지의 최악은 시도 4회 × job_timeout 1,800초
    #   = 2시간, 여기에 429 재시도 대기가 최대 약 34분 붙는다(3회 × retry-after 상한 600초
    #   + jitter 상한 30·60·120초, app/retry.py). 12시간은 그 4배가 넘어 재시도가 다시 집을
    #   일이 없다.
    # - 위쪽: 스케줄 간격 24시간보다 작아야 다음 날 실행이 그 글을 다시 시도한다. 간격은
    #   실행 시작 시각끼리 재므로 정확히 24시간 뒤와 비교되고, 12시간이면 스케줄 시각을
    #   몇 시간 옮겨도 하루를 통째로 건너뛰지 않는다.
    # 0이면 간격 없이 매 실행(잡 재시도 포함)마다 다시 시도한다.
    deadletter_retry_interval_hours: float = Field(default=12.0, ge=0)

    # --- 임베딩(V3 벡터 방향) — 기본 fake, ollama 시 bge-m3(다국어) ---
    embedding_provider: Literal["fake", "ollama"] = "fake"
    ollama_embed_model: str = "bge-m3"
    # 한 번의 실행에서 임베딩할 최대 요약 수. 남은 요약은 다음 실행이 최신부터 이어서 채운다.
    # 상한이 없으면 jaccard → embedding 전환 직후 밀린 요약이 전부 한 잡에 실린다
    # (실측: 대기 9,900건 = 조회 9.1 MB, provider 호출 619회).
    # 기본 160 = provider 배치(EMBED_BATCH 16건) × 10회. 두 가지를 보고 잡았다:
    # (1) 하루에 새로 생기는 요약의 상한 SUMMARIZE_BATCH_LIMIT(50)의 3배 남짓이라, 평소엔
    #     그날 요약을 전부 임베딩하고도 밀린 분량을 하루 110건 이상 줄인다.
    # (2) 호출 10회는 최악(매번 읽기 타임아웃 60초)에도 600초 — 수집·요약과 함께 쓰는
    #     job_timeout 1800초 안에 든다. 실제 임베딩 지연은 아직 재지 않았다 —
    #     재고 나서 올린다(DESIGN §5 "측정 후에만 승급").
    embed_batch_limit: int = Field(default=160, gt=0)

    # --- 점수 / 다이제스트 선정 ---
    # 점수 전략 — jaccard(토큰 겹침) | embedding(관심사↔콘텐츠 임베딩 코사인, V3)
    scoring_strategy: Literal["jaccard", "embedding"] = "jaccard"
    digest_top_n: int = Field(default=5, gt=0)  # 점수 상위 N건만 담음 (DESIGN §5)
    # 후보 기간(일) — 이보다 오래된 글은 다이제스트 후보에서 제외 (DESIGN §5 적용 정책 4)
    # 상한 30: 이 값은 밀린 pending 다이제스트를 다시 보내는 범위이기도 하다(DESIGN §5).
    # 365 같은 값은 몇 달 전 날짜의 메일을 보내고, 락 대기 예산(아래 검증)도 넘긴다.
    # 30은 측정한 값이 아니라 "한 달이면 충분하다"는 출발값이다.
    digest_candidate_days: int = Field(default=7, gt=0, le=30)
    # 유저별 다이제스트 락을 기다리는 상한(초). 넘으면 잡은 결정론적 백오프로 재시도한다
    # (app/digest/pipeline.py DigestLockTimeoutError). 락은 다른 실행이 그 유저의 다이제스트를
    # 만들고 보내는 동안 잡혀 있으므로(발송 포함), 정상적인 발송 한 번보다 길어야 한다 —
    # 짧으면 멀쩡히 진행 중인 실행 뒤에서 매번 포기한다. 발송 API 한 번은 보통 1초 안팎이고
    # sender의 타임아웃도 수십 초 수준일 것이라 60초로 잡았다(SES를 붙일 때 그 타임아웃보다
    # 크게 유지할 것). 락은 밀린 날짜마다 다시 잡으므로 최악 대기는
    # (DIGEST_CANDIDATE_DAYS + 1)회 × 이 값이고, 그것이 잡 타임아웃(1,800초) 안에 들어야 한다.
    # 그 관계는 두 필드를 함께 봐야 해서 아래 _digest_lock_wait_fits_job_timeout이 확인한다
    # (기본 7일이면 225초 미만까지). 여기의 상한 300은 이 필드 하나만의 한도다.
    digest_lock_timeout_seconds: float = Field(default=60.0, gt=0, le=300)

    # --- 이메일 발송 ---
    email_provider: Literal["fake"] = "fake"  # 실 SES는 미구현 (DESIGN §8)
    # 0단계 "내 메일" 수신자 — .env에서 덮어쓴다. 형식은 아래 _seed_email_must_look_like_one
    seed_user_email: str = "me@example.com"

    # --- API 준비 상태 확인 (/health/ready) ---
    # `SELECT 1` 한 번(연결 포함)에 주는 시간(초). 정상이면 수 ms다. 연결 상한(5초)보다
    # 짧게 둔다 — 준비 상태 확인은 몇 초마다 불리는 것이라 빨리 답하는 쪽이 낫다.
    health_ready_timeout_seconds: float = Field(default=2.0, gt=0, le=30)

    # --- 검증 ---

    @field_validator("ollama_num_gpu", mode="before")
    @classmethod
    def _empty_means_unset(cls, value: object) -> object:
        """빈 문자열을 "지정하지 않음"(None)으로 읽는다.

        .env에서 값을 끄는 방법은 줄을 주석 처리하는 것과 `OLLAMA_NUM_GPU=`처럼 값만
        지우는 것 두 가지인데, 뒤쪽은 빈 문자열로 들어와 "정수가 아니다"로 기동이 멈췄다.
        "없음"이 뜻이 있는 필드(None을 받는 숫자)에만 건다 — 지금은 이 필드 하나다.
        None을 받지 않는 숫자(OLLAMA_NUM_CTX 등)의 빈 값은 계속 오류다: 조용히 기본값으로
        바꾸면 `SUMMARIZE_BATCH_LIMIT=`가 오타인지 의도인지 알 수 없다.
        """
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("seed_user_email")
    @classmethod
    def _seed_email_must_look_like_one(cls, value: str) -> str:
        """비었거나 `@`가 없는 주소를 기동 시점에 막는다.

        `SEED_USER_EMAIL=`이 통과하면 seed가 빈 주소의 유저를 만들고, 다이제스트는 그
        주소로 "발송"된다. 형식 전체를 검사하지는 않는다(그러려면 의존성이 하나 는다) —
        `@` 앞뒤에 무언가 있는지만 본다.
        """
        local, separator, domain = value.strip().rpartition("@")
        if not separator or not local or not domain:
            raise ValueError("SEED_USER_EMAIL은 이메일 주소여야 합니다 (예: me@example.com)")
        return value.strip()

    @field_validator("database_url")
    @classmethod
    def _database_url_must_use_asyncpg(cls, value: str) -> str:
        """async 드라이버 URL인지, 호스트가 있는지 기동 시점에 확인한다.

        str로만 받으면 `postgresql://`(드라이버 생략 = 동기 psycopg2)나
        `postgresql+psycopg2://`가 설정 로드를 통과하고, 엔진이 만들어지거나 첫 쿼리가
        나가는 순간에야 알아보기 어려운 오류로 터진다. 앱·워커·Alembic이 모두 async
        엔진을 쓰므로(DESIGN §2) 허용 스킴은 하나뿐이다.

        오류 메시지에 URL 전체를 넣지 않는다 — 비밀번호가 들어 있다. 스킴만 보여 준다.
        """
        scheme, separator, _ = value.partition("://")
        if not separator or scheme != ASYNC_DB_SCHEME:
            raise ValueError(
                f"DATABASE_URL은 async 드라이버 URL이어야 합니다: '{ASYNC_DB_SCHEME}://...' "
                f"(받은 스킴: {scheme if separator else '없음'!r}). "
                "'postgresql://'·'postgresql+psycopg2://'는 동기 드라이버라 쓸 수 없습니다."
            )
        # 호스트가 없는 URL(`postgresql+asyncpg:///lede`)은 드라이버가 로컬 유닉스 소켓으로
        # 붙으려 한다 — 컨테이너에는 그런 소켓이 없어 첫 쿼리에서야 연결 오류가 난다.
        # 엔진이 쓰는 것과 같은 파서로 본다(비밀번호의 `/`·`?`를 urlsplit과 다르게 읽는다).
        # 파서의 오류 문구는 옮기지 않는다 — URL이 섞여 나올 수 있다.
        try:
            host = make_url(value).host
        except ArgumentError:
            host = None
        if not host:
            raise ValueError(
                "DATABASE_URL에 호스트가 없거나 형식이 잘못됐습니다: "
                f"'{ASYNC_DB_SCHEME}://유저:비밀번호@호스트:포트/DB이름'"
            )
        return value

    @field_validator("schedule_timezone")
    @classmethod
    def _timezone_must_be_loadable(cls, value: str) -> str:
        """IANA 타임존 이름인지 기동 시점에 확인한다.

        str로만 받으면 오타(`Asia/Seoull`)가 설정 로드를 통과하고, 스케줄러가 뜨거나
        워커가 다이제스트 날짜를 구하는 순간에야 터진다. 위 Literal들과 같은 취지로
        기동 시점의 ValidationError로 앞당긴다. 실제로 쓰는 쪽(app/clock.py)과 같은
        방법(ZoneInfo 로드)으로 확인해야 "검증은 통과했는데 실행은 실패"가 없다.
        """
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
            # ZoneInfoNotFoundError: 없는 이름. ValueError: 빈 문자열·`../` 같은 잘못된 키.
            # OSError: 키가 디렉터리를 가리킬 때(`Asia`) 플랫폼에 따라 나온다.
            raise ValueError(f"알 수 없는 타임존: {value!r} (예: Asia/Seoul, UTC)") from exc
        return value

    @model_validator(mode="after")
    def _anthropic_model_required_when_selected(self) -> Self:
        """LLM_PROVIDER=anthropic이면 모델 이름이 있어야 한다.

        `ANTHROPIC_MODEL=`이 통과하면 첫 요약 호출에서야 공급자의 4xx로 드러난다. 고른
        공급자일 때만 본다 — Ollama 쪽 확인(app/llm/factory.py)과 같은 규칙이다. 쓰지 않는
        공급자의 값이 비었다고 기동을 막지 않는다.
        """
        if self.llm_provider == "anthropic" and not self.anthropic_model.strip():
            raise ValueError(
                "LLM_PROVIDER=anthropic인데 ANTHROPIC_MODEL이 비어 있습니다 (예: claude-haiku-4-5)"
            )
        return self

    @model_validator(mode="after")
    def _digest_lock_wait_fits_job_timeout(self) -> Self:
        """락 대기의 최악 합이 잡 타임아웃 안에 드는지 두 필드를 함께 본다.

        다이제스트 잡은 밀린 날짜(최대 DIGEST_CANDIDATE_DAYS일)와 자기 날짜마다 락을 다시
        잡는다. 매번 상한까지 기다리면 (일수 + 1) × DIGEST_LOCK_TIMEOUT_SECONDS초다. 이것이
        잡 타임아웃 이상이면 잡은 락만 기다리다 Arq에 의해 끊기고(Arq는 시간 초과를
        재시도하지 않는다) 그날 다이제스트가 없다. 필드별 상한만으로는 이 관계가 지켜지지
        않았다 — 300초 × (7 + 1) = 2,400초가 통과했다.
        """
        worst_wait = (self.digest_candidate_days + 1) * self.digest_lock_timeout_seconds
        if worst_wait >= DIGEST_LOCK_WAIT_BUDGET_SECONDS:
            raise ValueError(
                "(DIGEST_CANDIDATE_DAYS + 1) × DIGEST_LOCK_TIMEOUT_SECONDS = "
                f"{worst_wait:g}초가 잡 타임아웃({DIGEST_LOCK_WAIT_BUDGET_SECONDS}초) "
                "이상입니다. 둘 중 하나를 줄이세요."
            )
        return self

    # --- 조합 확인 (검증이 아니라 질문) ---

    @property
    def stores_fake_embeddings(self) -> bool:
        """가짜 임베딩이 DB에 저장될 조합인가 (SCORING_STRATEGY=embedding + provider fake).

        임베딩 단계는 embedding 전략일 때만 돌고 NULL인 행만 채운다. 그래서 가짜 벡터가
        한 번 저장되면 진짜 provider로 바꾼 뒤에도 그대로 남아 점수를 망친다.
        여기서 ValidationError로 막지 않는 이유: 테스트는 이 조합의 Settings를 만들고
        provider를 직접 주입한다(환경변수는 conftest가 fake로 고정). 막는 곳은 provider를
        "설정에서" 만드는 유일한 지점인 app/embedding/factory.py — 워커 기동이 그것을 부른다.
        """
        return self.scoring_strategy == "embedding" and self.embedding_provider == "fake"


@lru_cache
def get_settings() -> Settings:
    """프로세스당 한 번만 로드 (app·worker 공용)."""
    return Settings()
