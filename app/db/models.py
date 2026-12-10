"""ORM 모델 — DESIGN §5 데이터 모델을 그대로 옮긴 단일 진실 공급원.

idempotency의 실체인 제약들 (DESIGN §5):
- contents.content_hash UNIQUE      → 본문이 같은 글 재수집·재요약 0회
- contents.original_url UNIQUE      → 주소가 같은 글(본문만 수정된 글) 재수집 0회
- digests (user_id, digest_date) UNIQUE → 중복 발송 0회
"""

from datetime import date, datetime

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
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

    content: Mapped[Content] = relationship(back_populates="summary")


class UserInterest(Base):
    __tablename__ = "user_interests"
    __table_args__ = (UniqueConstraint("user_id", "keyword", name="uq_user_keyword"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    # 등록 시 정규화 함수 적용 (소문자화 + 별칭 매핑) — 점수 함수 입력
    keyword: Mapped[str] = mapped_column(String(100), index=True)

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
    # 발송 idempotency의 실체 (DESIGN §5)
    __table_args__ = (UniqueConstraint("user_id", "digest_date", name="uq_user_digest_date"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    digest_date: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(20), default="pending")
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    user: Mapped[User] = relationship(back_populates="digests")
    items: Mapped[list["DigestItem"]] = relationship(back_populates="digest")


class DigestItem(Base):
    __tablename__ = "digest_items"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    digest_id: Mapped[int] = mapped_column(ForeignKey("digests.id", ondelete="CASCADE"))
    content_id: Mapped[int] = mapped_column(ForeignKey("contents.id", ondelete="CASCADE"))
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
    job_type: Mapped[str] = mapped_column(String(50), index=True)
    content_id: Mapped[int | None] = mapped_column(ForeignKey("contents.id", ondelete="CASCADE"))
    error: Mapped[str] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
