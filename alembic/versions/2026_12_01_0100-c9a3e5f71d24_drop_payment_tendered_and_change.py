"""drop checkout_payment tendered_cash and change_amount

Revision ID: c9a3e5f71d24
Revises: b7e4d2a91c35
Create Date: 2026-12-01 01:00:00.000000

- 移除 checkout_payment.tendered_cash（收現）與 change_amount（找零）。前端從未送過，系統不記錄找零。
- 這兩欄原有的資料會一起刪掉。
- downgrade 只把兩欄加回成可為 NULL 的空欄位，資料不會還原。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "c9a3e5f71d24"
down_revision: Union[str, Sequence[str], None] = "b7e4d2a91c35"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("checkout_payment") as batch_op:
        batch_op.drop_column("change_amount")
        batch_op.drop_column("tendered_cash")


def downgrade() -> None:
    with op.batch_alter_table("checkout_payment") as batch_op:
        batch_op.add_column(sa.Column("tendered_cash", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("change_amount", sa.Integer(), nullable=True))
