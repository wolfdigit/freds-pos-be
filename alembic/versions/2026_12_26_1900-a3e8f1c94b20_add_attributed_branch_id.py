"""add attributed_branch_id to checkout_order

Revision ID: a3e8f1c94b20
Revises: f6c1a8d24e90
Create Date: 2026-12-26 19:00:00.000000

未綁原單的退貨單可由店員手動指定歸屬門市，存在 attributed_branch_id；
branch_id 維持記錄實際辦理門市。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a3e8f1c94b20"
down_revision: Union[str, Sequence[str], None] = "f6c1a8d24e90"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "checkout_order",
        sa.Column("attributed_branch_id", sa.String(length=128), nullable=True),
    )
    op.create_index(
        "ix_checkout_order_attributed_branch_id",
        "checkout_order",
        ["attributed_branch_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_checkout_order_attributed_branch_id", table_name="checkout_order")
    op.drop_column("checkout_order", "attributed_branch_id")
