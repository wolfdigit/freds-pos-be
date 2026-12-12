"""rename default bank-transfer payment labels

Revision ID: f6c1a8d24e90
Revises: e4b9a2c6f103
Create Date: 2026-12-12 02:40:00.000000

預設顯示名稱改為：轉帳(中信)→中信轉帳、轉帳(聯邦)→聯邦轉帳、現金→現金支付、信用卡→信用卡付款。
退款字尾一併改。自訂名稱，以及「信用卡(實體)」這類不同字串，維持不動。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "f6c1a8d24e90"
down_revision: Union[str, Sequence[str], None] = "e4b9a2c6f103"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 先改較長的退款名稱，避免「轉帳(中信)」先被換成「中信轉帳」後對不上退款列。
UPGRADE_STATEMENTS = (
    "UPDATE checkout_payment SET name = '中信轉帳退款' WHERE name = '轉帳(中信)退款'",
    "UPDATE checkout_payment SET name = '中信轉帳' WHERE name = '轉帳(中信)'",
    "UPDATE checkout_payment SET name = '聯邦轉帳退款' WHERE name = '轉帳(聯邦)退款'",
    "UPDATE checkout_payment SET name = '聯邦轉帳' WHERE name = '轉帳(聯邦)'",
    "UPDATE checkout_payment SET name = '現金支付退款' WHERE name = '現金退款'",
    "UPDATE checkout_payment SET name = '現金支付' WHERE name = '現金'",
    "UPDATE checkout_payment SET name = '信用卡付款退款' WHERE name = '信用卡退款'",
    "UPDATE checkout_payment SET name = '信用卡付款' WHERE name = '信用卡'",
)

DOWNGRADE_STATEMENTS = (
    "UPDATE checkout_payment SET name = '轉帳(中信)退款' WHERE name = '中信轉帳退款'",
    "UPDATE checkout_payment SET name = '轉帳(中信)' WHERE name = '中信轉帳'",
    "UPDATE checkout_payment SET name = '轉帳(聯邦)退款' WHERE name = '聯邦轉帳退款'",
    "UPDATE checkout_payment SET name = '轉帳(聯邦)' WHERE name = '聯邦轉帳'",
    "UPDATE checkout_payment SET name = '現金退款' WHERE name = '現金支付退款'",
    "UPDATE checkout_payment SET name = '現金' WHERE name = '現金支付'",
    "UPDATE checkout_payment SET name = '信用卡退款' WHERE name = '信用卡付款退款'",
    "UPDATE checkout_payment SET name = '信用卡' WHERE name = '信用卡付款'",
)


def apply_statements(execute, statements: tuple[str, ...]) -> None:
    for statement in statements:
        execute(sa.text(statement))


def upgrade() -> None:
    apply_statements(op.execute, UPGRADE_STATEMENTS)


def downgrade() -> None:
    apply_statements(op.execute, DOWNGRADE_STATEMENTS)
