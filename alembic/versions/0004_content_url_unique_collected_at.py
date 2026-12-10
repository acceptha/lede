"""add contents.original_url unique + contents.collected_at

Revision ID: c4a9e1b6d2f0
Revises: b7e2d4f8a3c1
Create Date: 2026-12-10

URL 중복 차단(DESIGN §7)과 다이제스트 후보 기간 판정(DESIGN §5 적용 정책 4)을 위한 변경.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "c4a9e1b6d2f0"
down_revision: str | Sequence[str] | None = "b7e2d4f8a3c1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 기존 행은 수집 시각을 모르므로 마이그레이션 시각(now)으로 채워진다.
    op.add_column(
        "contents",
        sa.Column(
            "collected_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )
    # UNIQUE를 걸기 전에 같은 URL의 중복 행을 정리한다(먼저 수집된 행 하나만 남김).
    # 지금까지는 본문 해시만 봤기 때문에, 원문이 수정된 글이 같은 URL로 두 번
    # 들어와 있을 수 있다. 딸린 summaries·digest_items는 FK CASCADE로 함께 지워진다.
    op.execute(
        """
        DELETE FROM contents AS newer
        USING contents AS older
        WHERE newer.original_url = older.original_url
          AND newer.id > older.id
        """
    )
    op.create_unique_constraint("uq_contents_original_url", "contents", ["original_url"])


def downgrade() -> None:
    op.drop_constraint("uq_contents_original_url", "contents", type_="unique")
    op.drop_column("contents", "collected_at")
