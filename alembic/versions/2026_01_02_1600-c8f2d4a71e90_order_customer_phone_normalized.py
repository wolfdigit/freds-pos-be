"""order customer_phone_normalized snapshot key

Revision ID: c8f2d4a71e90
Revises: b4e7a1c93f62
Create Date: 2026-01-02 16:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

from src.services.phone import normalize_phone_or_none

revision: str = "c8f2d4a71e90"
down_revision: Union[str, Sequence[str], None] = "b4e7a1c93f62"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "checkout_order",
        sa.Column("customer_phone_normalized", sa.String(length=64), nullable=True),
    )
    connection = op.get_bind()
    rows = connection.execute(
        sa.text("SELECT id, customer_phone FROM checkout_order")
    ).fetchall()
    for row in rows:
        normalized = normalize_phone_or_none(row.customer_phone)
        connection.execute(
            sa.text(
                "UPDATE checkout_order SET customer_phone_normalized = :normalized WHERE id = :id"
            ),
            {"normalized": normalized, "id": row.id},
        )
    op.create_index(
        "ix_checkout_order_customer_phone_normalized",
        "checkout_order",
        ["customer_phone_normalized"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_checkout_order_customer_phone_normalized", table_name="checkout_order"
    )
    op.drop_column("checkout_order", "customer_phone_normalized")
