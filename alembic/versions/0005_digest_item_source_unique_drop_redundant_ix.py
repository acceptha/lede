"""digest_items/sources unique constraints, drop redundant indexes

Revision ID: 0005
Revises: c4a9e1b6d2f0
Create Date: 2026-12-10

구조 리뷰 반영 — 제약과 인덱스를 실제 쿼리에 맞춘다.

추가:
- digest_items (digest_id, content_id) UNIQUE — 한 다이제스트에 같은 글이 두 번 담기는
  것을 DB가 막는다. digest_id로 시작하므로 다이제스트 본문 조회도 이 인덱스를 쓴다.
- digest_items.content_id 인덱스 — 후보 조회가 매 실행마다 "이미 수록된 content_id"를
  걸러 내고, contents 삭제 시 FK CASCADE도 이 컬럼으로 행을 찾는다.
- sources.source_url UNIQUE — seed가 "조회 후 삽입" 대신 제약 + ON CONFLICT에 기댄다.

제거 (복합 UNIQUE의 첫 컬럼과 겹쳐 쓰기 비용만 내던 인덱스):
- ix_user_interests_keyword — 모든 조회가 user_id로 시작 → uq_user_keyword가 처리.
- ix_dead_letters_job_type  — uq_deadletter_job_content(job_type, content_id)의 첫 컬럼.

리비전 ID가 해시가 아니라 번호인 이유: 파일 이름을 `번호_설명`으로 맞추기 위해서다
(alembic.ini의 file_template 설명 참고). 앞선 리비전들의 ID는 이미 적용된 DB의
alembic_version에 기록돼 있어 바꾸지 않는다.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0005"
down_revision: str | Sequence[str] | None = "c4a9e1b6d2f0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # --- digest_items: 중복 정리 후 UNIQUE -------------------------------------------
    # 지금까지 제약이 없었으므로 같은 (digest_id, content_id)가 두 번 들어가 있을 수 있다.
    # 그대로 UNIQUE를 걸면 업그레이드가 실패하니, 먼저 들어간 행 하나만 남긴다(0004와 같은 방식).
    op.execute(
        """
        DELETE FROM digest_items AS newer
        USING digest_items AS older
        WHERE newer.digest_id = older.digest_id
          AND newer.content_id = older.content_id
          AND newer.id > older.id
        """
    )
    op.create_unique_constraint(
        "uq_digest_item_digest_content", "digest_items", ["digest_id", "content_id"]
    )
    op.create_index("ix_digest_items_content_id", "digest_items", ["content_id"])

    # --- sources: 중복 정리 후 UNIQUE ------------------------------------------------
    # 같은 URL의 소스가 여럿이면 id가 가장 작은 행을 남긴다. 순서가 중요하다:
    # contents.source_id는 ON DELETE CASCADE라, 소스를 먼저 지우면 그 소스로 수집된 글
    # (과 딸린 요약·다이제스트 항목)이 함께 사라진다. 그래서 글을 남길 소스로 먼저 옮긴다.
    # 옮겨도 contents의 UNIQUE(original_url, content_hash)는 source_id와 무관해 충돌하지 않는다.
    op.execute(
        """
        UPDATE contents AS c
        SET source_id = keep.id
        FROM sources AS dup
        JOIN (
            SELECT source_url, min(id) AS id FROM sources GROUP BY source_url
        ) AS keep ON keep.source_url = dup.source_url
        WHERE c.source_id = dup.id
          AND dup.id <> keep.id
        """
    )
    op.execute(
        """
        DELETE FROM sources AS newer
        USING sources AS older
        WHERE newer.source_url = older.source_url
          AND newer.id > older.id
        """
    )
    op.create_unique_constraint("uq_sources_source_url", "sources", ["source_url"])

    # --- 중복 인덱스 제거 ------------------------------------------------------------
    op.drop_index("ix_user_interests_keyword", table_name="user_interests")
    op.drop_index("ix_dead_letters_job_type", table_name="dead_letters")


def downgrade() -> None:
    # 스키마만 되돌린다. upgrade에서 지운 중복 행은 되살리지 않는다(어느 쪽이든 같은 정보).
    op.create_index("ix_dead_letters_job_type", "dead_letters", ["job_type"])
    op.create_index("ix_user_interests_keyword", "user_interests", ["keyword"])
    op.drop_constraint("uq_sources_source_url", "sources", type_="unique")
    op.drop_index("ix_digest_items_content_id", table_name="digest_items")
    op.drop_constraint("uq_digest_item_digest_content", "digest_items", type_="unique")
