"""summaries.created_at

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-11

관측 리뷰 반영 (DESIGN §5 `summaries`).

- summaries.created_at timestamptz NOT NULL DEFAULT now() — 요약이 저장된 시각.
  관측 수단은 구조화 로그와 테이블뿐인데(모니터링 도구·runs 테이블 없음), 테이블에는
  "언제 요약됐는가"가 없었다. 로그가 회전된 뒤에는 어느 실행이 어떤 글을 요약했는지
  되짚을 방법이 없다.

기존 행: 이 마이그레이션을 적용한 시각이 들어간다. 진짜 요약 시각은 어디에도 남아 있지
않다 — contents.collected_at은 수집 시각이고, 요약은 그 뒤 언제든(재시도 끝에 며칠 뒤일
수도) 만들어진다. 근사값을 지어 넣으면 사실처럼 읽히므로, 알 수 있는 유일한 사실인
"늦어도 이 시각에는 있었다"를 적는다. 따라서 적용 시각과 같은 created_at을 가진 행들은
"마이그레이션 이전에 요약된 글"로 읽어야 한다.

Postgres 11 이상은 상수로 평가되는 DEFAULT(now()는 문 하나 안에서 값이 고정된다)를 가진
컬럼 추가에 테이블을 다시 쓰지 않는다 — 큰 테이블에서도 잠금은 짧다.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007"
down_revision: str | Sequence[str] | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "summaries",
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    # 컬럼과 함께 값도 사라진다. 다시 올리면 그때의 적용 시각으로 채워진다.
    op.drop_column("summaries", "created_at")
