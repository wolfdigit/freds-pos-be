"""checkout payment change log

Revision ID: b7e4d2a91c35
Revises: a4c9e2f17b30
Create Date: 2026-11-30 15:00:00.000000

- 新增 checkout_payment_change：事後更改付款方式的紀錄（誰、何時、改前改後、原因）。
- 只新增資料表，不動既有欄位或資料。downgrade 會刪掉這張表與裡面的紀錄。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "b7e4d2a91c35"
down_revision: Union[str, Sequence[str], None] = "a4c9e2f17b30"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "checkout_payment_change",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("order_id", sa.String(length=64), nullable=False),
        sa.Column("changed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("changed_by_account_id", sa.String(length=64), nullable=False),
        sa.Column("changed_by_name", sa.String(length=128), nullable=False),
        sa.Column("store_name", sa.String(length=128), nullable=True),
        sa.Column("before_json", sa.Text(), nullable=False),
        sa.Column("after_json", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(["order_id"], ["checkout_order.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_checkout_payment_change_order_id"),
        "checkout_payment_change",
        ["order_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_checkout_payment_change_order_id"), table_name="checkout_payment_change")
    op.drop_table("checkout_payment_change")
