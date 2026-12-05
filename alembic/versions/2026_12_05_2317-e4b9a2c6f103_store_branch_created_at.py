"""add created_at to store_branch

Revision ID: e4b9a2c6f103
Revises: c9a3e5f71d24
Create Date: 2026-12-05 23:17:00.000000

- 新增 store_branch.created_at，記錄門市建立時間（UTC），供舊系統匯入找不到預設門市時
  選取最早建立的門市。既有門市以 CURRENT_TIMESTAMP 補值。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "e4b9a2c6f103"
down_revision: Union[str, Sequence[str], None] = "c9a3e5f71d24"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("store_branch") as batch_op:
        batch_op.add_column(
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.text("CURRENT_TIMESTAMP"),
            )
        )


def downgrade() -> None:
    with op.batch_alter_table("store_branch") as batch_op:
        batch_op.drop_column("created_at")
