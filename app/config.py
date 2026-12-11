"""환경변수 기반 설정. 시크릿 하드코딩 금지 — 모든 값은 env → Settings로 주입.

선택지가 정해진 값은 Literal로 받는다. 오타(`SCORING_STRATEGY=embeding`)가 조용히
기본 동작으로 흘러가지 않고 기동 시점에 ValidationError로 드러나게 하기 위함이다.
"""

from functools import lru_cache
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, RedisDsn, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# DB URL에 허용하는 유일한 스킴. 앱·워커·Alembic 모두 async 엔진이라 asyncpg만 쓴다 (DESIGN §2)
ASYNC_DB_SCHEME = "postgresql+asyncpg"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # 필드는 관심사별로, 파이프라인이 흐르는 순서(수집 → 요약 → 임베딩 → 점수·다이제스트
    # → 발송)대로 둔다. 검증 함수는 필드 뒤에 모은다 — 필드 목록이 한눈에 읽히도록.

    # --- 앱 메타 ---
    app_name: str = "lede"
    environment: str = "local"

    # --- 영속 / 큐 ---
    # async 드라이버(asyncpg)만 허용 — 아래 _database_url_must_use_asyncpg 참고
    database_url: str = "postgresql+asyncpg://lede:lede@postgres:5432/lede"
    redis_url: RedisDsn = RedisDsn("redis://redis:6379/0")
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
    collect_max_feed_bytes: int = Field(default=5 * 1024 * 1024, gt=0)
    # 피드 한 건을 받는 전체 시간 상한(초). httpx의 타임아웃(15초)은 읽기 사이의 간격만
    # 재므로, 조금씩 흘려보내는 서버가 잡 타임아웃(1800초)까지 수집을 붙잡을 수 있다.
    collect_fetch_timeout_seconds: float = Field(default=30.0, gt=0)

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
    digest_candidate_days: int = Field(default=7, gt=0)
    # 유저별 다이제스트 락을 기다리는 상한(초). 넘으면 잡은 결정론적 백오프로 재시도한다
    # (app/digest/pipeline.py DigestLockTimeoutError). 락은 다른 실행이 그 유저의 다이제스트를
    # 만들고 보내는 동안 잡혀 있으므로(발송 포함), 정상적인 발송 한 번보다 길어야 한다 —
    # 짧으면 멀쩡히 진행 중인 실행 뒤에서 매번 포기한다. 발송 API 한 번은 보통 1초 안팎이고
    # sender의 타임아웃도 수십 초 수준일 것이라 60초로 잡았다(SES를 붙일 때 그 타임아웃보다
    # 크게 유지할 것). 상한 300: 락은 밀린 날짜마다 다시 잡으므로 최악 대기는
    # (DIGEST_CANDIDATE_DAYS + 1)회 × 이 값이고, 그것이 잡 타임아웃(1,800초) 안에 들어야 한다.
    digest_lock_timeout_seconds: float = Field(default=60.0, gt=0, le=300)

    # --- 이메일 발송 ---
    email_provider: Literal["fake"] = "fake"  # 실 SES는 미구현 (DESIGN §8)
    seed_user_email: str = "me@example.com"  # 0단계 "내 메일" 수신자 — .env에서 덮어쓴다

    # --- API 준비 상태 확인 (/health/ready) ---
    # `SELECT 1` 한 번(연결 포함)에 주는 시간(초). 정상이면 수 ms다. 연결 상한(5초)보다
    # 짧게 둔다 — 준비 상태 확인은 몇 초마다 불리는 것이라 빨리 답하는 쪽이 낫다.
    health_ready_timeout_seconds: float = Field(default=2.0, gt=0, le=30)

    # --- 검증 ---

    @field_validator("database_url")
    @classmethod
    def _database_url_must_use_asyncpg(cls, value: str) -> str:
        """async 드라이버 URL인지 기동 시점에 확인한다.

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


@lru_cache
def get_settings() -> Settings:
    """프로세스당 한 번만 로드 (app·worker 공용)."""
    return Settings()
