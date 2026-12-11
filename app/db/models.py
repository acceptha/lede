"""ORM 모델 — DESIGN §5 데이터 모델을 그대로 옮긴 단일 진실 공급원.

idempotency의 실체인 제약들 (DESIGN §5):
- contents.content_hash UNIQUE      → 본문이 같은 글 재수집·재요약 0회
- contents.original_url UNIQUE      → 주소가 같은 글(본문만 수정된 글) 재수집 0회
- digests (user_id, digest_date) UNIQUE → 중복 발송 0회
- digest_items (digest_id, content_id) UNIQUE → 한 다이제스트에 같은 글 두 번 0회
- sources.source_url UNIQUE         → 같은 피드 중복 등록 0회 (seed 재실행 안전)

인덱스 원칙: 복합 UNIQUE는 그 자체가 인덱스이고 앞쪽 컬럼만으로도 탐색된다. 그래서
UNIQUE의 첫 컬럼에는 인덱스를 따로 만들지 않는다(쓰기 비용만 늘어난다).
"""

from datetime import date, datetime

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

# 임베딩 차원 — bge-m3 기준 1024. 모델 변경 시 마이그레이션 필요.
EMBEDDING_DIM = 1024


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    nickname: Mapped[str | None] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    interests: Mapped[list["UserInterest"]] = relationship(back_populates="user")
    digests: Mapped[list["Digest"]] = relationship(back_populates="user")


class Source(Base):
    __tablename__ = "sources"
    # 같은 피드를 두 번 등록하면 같은 글을 두 번 긁는다. seed는 이 제약 + ON CONFLICT에 기댄다
    __table_args__ = (UniqueConstraint("source_url", name="uq_sources_source_url"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    source_name: Mapped[str] = mapped_column(String(200))
    source_url: Mapped[str] = mapped_column(Text)
    # RSS / (V2+에서 crawl 등). MVP는 RSS만.
    source_type: Mapped[str] = mapped_column(String(50), default="rss")

    contents: Mapped[list["Content"]] = relationship(back_populates="source")


class Content(Base):
    __tablename__ = "contents"
    __table_args__ = (UniqueConstraint("original_url", name="uq_contents_original_url"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id", ondelete="CASCADE"))
    title: Mapped[str] = mapped_column(Text)
    content: Mapped[str] = mapped_column(Text)
    # 정규화된 URL(app/collect/urls.py). UNIQUE — 주소가 같으면 같은 글
    original_url: Mapped[str] = mapped_column(Text)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # 본문 해시 — 중복 차단 + 요약 캐시 키 (DESIGN §5)
    content_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    # 수집 시각. 피드에 발행일이 없는 글(published_at NULL)의 후보 기간 판정에 쓴다
    collected_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    source: Mapped[Source] = relationship(back_populates="contents")
    summary: Mapped["Summary | None"] = relationship(back_populates="content", uselist=False)


class Summary(Base):
    __tablename__ = "summaries"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    content_id: Mapped[int] = mapped_column(
        ForeignKey("contents.id", ondelete="CASCADE"), unique=True, index=True
    )
    summary: Mapped[str] = mapped_column(Text)
    # 정규화된 canonical 키워드 배열 (DESIGN §5 — 필요 시 GIN 인덱스)
    keywords: Mapped[list[str]] = mapped_column(JSONB, default=list)
    # 글자수 ÷ 분당 속도로 직접 계산 (LLM에 묻지 않음, DESIGN §5). 단위: 분
    reading_time: Mapped[int | None] = mapped_column(Integer)
    # 의미 임베딩 (V3 벡터 방향). NULL이면 embed_pending 대상. pgvector 코사인 거리로 검색
    embedding: Mapped[list[float] | None] = mapped_column(Vector(EMBEDDING_DIM))
    # 요약한 시각. 관측은 로그와 테이블로 한다(runs 테이블 없음) — 이 컬럼이 없으면 "이 글이
    # 언제 요약됐는가", "어제 실행이 몇 건을 요약했는가"를 테이블만으로는 답할 수 없다.
    # server_default: add_if_absent(INSERT ... ON CONFLICT)가 값을 주지 않아도 DB가 채운다.
    # 요약은 건별 커밋이라 DB의 now()(트랜잭션 시작 시각)가 곧 그 글을 저장한 시각이다.
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    content: Mapped[Content] = relationship(back_populates="summary")


class UserInterest(Base):
    __tablename__ = "user_interests"
    __table_args__ = (UniqueConstraint("user_id", "keyword", name="uq_user_keyword"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    # 등록 시 정규화 함수 적용 (소문자화 + 별칭 매핑) — 점수 함수 입력.
    # keyword 단독 인덱스는 두지 않는다 — 모든 조회가 user_id로 시작하므로
    # uq_user_keyword(user_id, keyword)가 처리한다.
    keyword: Mapped[str] = mapped_column(String(100))

    user: Mapped[User] = relationship(back_populates="interests")


class UserEvent(Base):
    __tablename__ = "user_events"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    content_id: Mapped[int] = mapped_column(ForeignKey("contents.id", ondelete="CASCADE"))
    # view / click / save — MVP는 적재만, 추천 활용은 V4
    event_type: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Digest(Base):
    __tablename__ = "digests"
    __table_args__ = (
        # 발송 idempotency의 실체 (DESIGN §5)
        UniqueConstraint("user_id", "digest_date", name="uq_user_digest_date"),
        # 상태는 pending → sent 둘뿐이다 (DESIGN §5 "다이제스트 상태와 직렬화"). 코드는
        # status = 'pending' / 'sent' 비교로 발송 여부를 정하므로, 오타나 수동 UPDATE로 다른
        # 값이 들어가면 그 다이제스트는 어느 쪽에도 걸리지 않고 조용히 방치된다.
        CheckConstraint("status IN ('pending', 'sent')", name="ck_digests_status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    digest_date: Mapped[date] = mapped_column(Date)
    # server_default: ORM을 거치지 않는 INSERT(수동 SQL)도 pending으로 시작한다
    status: Mapped[str] = mapped_column(String(20), default="pending", server_default="pending")
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    user: Mapped[User] = relationship(back_populates="digests")
    items: Mapped[list["DigestItem"]] = relationship(back_populates="digest")


class DigestItem(Base):
    __tablename__ = "digest_items"
    # 한 다이제스트에 같은 글은 한 번만. (digest_id, content_id) 순서라 digest_id만으로
    # 찾는 조회(다이제스트 본문 로드)도 이 인덱스를 쓴다.
    __table_args__ = (
        UniqueConstraint("digest_id", "content_id", name="uq_digest_item_digest_content"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    digest_id: Mapped[int] = mapped_column(ForeignKey("digests.id", ondelete="CASCADE"))
    # 인덱스 이유: 후보 조회가 매 실행마다 "이미 수록된 content_id"를 걸러 내고
    # (app/digest/repository.py), contents 삭제 시 FK CASCADE도 이 컬럼으로 행을 찾는다.
    # 위 UNIQUE는 digest_id가 앞이라 content_id 단독 탐색에는 쓰이지 않는다.
    content_id: Mapped[int] = mapped_column(
        ForeignKey("contents.id", ondelete="CASCADE"), index=True
    )
    # 선정 당시 점수 스냅샷 — 점수 함수 품질 회고 / V3·V4 측정 데이터
    score: Mapped[float] = mapped_column()

    digest: Mapped[Digest] = relationship(back_populates="items")


class DeadLetter(Base):
    """N회 실패한 작업 기록 (DESIGN §5 dead-letter). 대상당 1행, attempts 누적.

    attempts >= 임계값이면 select_pending에서 제외(park) → 무한 재시도 방지.
    content_id는 콘텐츠 단위 실패용(요약). 현재 NULL로 기록하는 경로는 없다 —
    Postgres UNIQUE는 NULL끼리를 서로 다른 값으로 보므로, job 단위 실패(NULL)를
    기록하게 되면 "대상당 1행"이 깨진다(그때 NULLS NOT DISTINCT로 바꿀 것).
    """

    __tablename__ = "dead_letters"
    __table_args__ = (UniqueConstraint("job_type", "content_id", name="uq_deadletter_job_content"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    # job_type 단독 인덱스는 두지 않는다 — uq_deadletter_job_content의 첫 컬럼이다.
    job_type: Mapped[str] = mapped_column(String(50))
    content_id: Mapped[int | None] = mapped_column(ForeignKey("contents.id", ondelete="CASCADE"))
    error: Mapped[str] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
