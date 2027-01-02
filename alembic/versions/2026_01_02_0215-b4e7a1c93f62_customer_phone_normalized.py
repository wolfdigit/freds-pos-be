"""customer phone_normalized column and backfill

Revision ID: b4e7a1c93f62
Revises: a3e8f1c94b20
Create Date: 2026-01-02 02:15:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

from src.services.phone import normalize_phone

revision: str = "b4e7a1c93f62"
down_revision: Union[str, Sequence[str], None] = "a3e8f1c94b20"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "customer",
        sa.Column("phone_normalized", sa.String(length=64), nullable=True),
    )
    connection = op.get_bind()
    rows = connection.execute(sa.text("SELECT id, phone FROM customer")).fetchall()
    for row in rows:
        normalized = normalize_phone(row.phone or "")
        connection.execute(
            sa.text("UPDATE customer SET phone_normalized = :normalized WHERE id = :id"),
            {"normalized": normalized, "id": row.id},
        )
    op.alter_column("customer", "phone_normalized", nullable=False)
    op.create_index(
        "ix_customer_phone_normalized", "customer", ["phone_normalized"], unique=False
    )


def downgrade() -> None:
    op.drop_index("ix_customer_phone_normalized", table_name="customer")
    op.drop_column("customer", "phone_normalized")