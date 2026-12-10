"""digests.status check constraint and server default

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-11

정합성 리뷰 반영 (DESIGN v1.7 §5 "다이제스트 상태와 직렬화").

- digests.status CHECK (pending, sent) — 상태는 이 둘뿐이다. 코드는 status 값 비교로
  "보낼 것인가"를 정하므로, 다른 값이 들어간 다이제스트는 발송도 재발송도 되지 않고
  조용히 남는다. DB가 그런 값을 거부하게 한다.
- digests.status 기본값 'pending' — ORM을 거치지 않는 INSERT도 같은 상태에서 시작한다.

기존 행: 지금까지 코드가 쓴 값은 pending·sent뿐이다. 그래도 수동으로 넣은 다른 값이
있으면 제약 생성이 실패하므로, 그런 행은 sent_at 유무로 둘 중 하나에 맞춘다
(sent_at이 있으면 보낸 것).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | Sequence[str] | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        UPDATE digests
        SET status = CASE WHEN sent_at IS NULL THEN 'pending' ELSE 'sent' END
        WHERE status NOT IN ('pending', 'sent')
        """
    )
    op.alter_column(
        "digests", "status", existing_type=sa.String(length=20), server_default="pending"
    )
    op.create_check_constraint("ck_digests_status", "digests", "status IN ('pending', 'sent')")


def downgrade() -> None:
    # 스키마만 되돌린다. upgrade에서 맞춘 status 값은 되돌리지 않는다(원래 값을 알 수 없다).
    op.drop_constraint("ck_digests_status", "digests", type_="check")
    op.alter_column("digests", "status", existing_type=sa.String(length=20), server_default=None)
