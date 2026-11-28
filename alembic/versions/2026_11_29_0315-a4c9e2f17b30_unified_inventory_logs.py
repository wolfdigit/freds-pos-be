"""unified inventory logs: add movement location_name and seq, drop adjustment log

Revision ID: a4c9e2f17b30
Revises: f1a9c3d82e47
Create Date: 2026-11-29 03:15:00.000000

- inventory_movement 新增 location_name（快照地點名稱，地點刪除後仍可顯示）與 seq（同筆單據內的異動順序）。
- 從 inventory_location、inventory_receipt、checkout_order_item、inventory_adjustment_log 與 product 回填既有流水的 location_name、sku、name。
- 移除已被 GET /inventory/logs 取代的 inventory_adjustment_log 表（downgrade 只重建空表）。
"""
import json
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a4c9e2f17b30"
down_revision: Union[str, Sequence[str], None] = "f1a9c3d82e47"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("inventory_movement", sa.Column("location_name", sa.String(length=128), nullable=True))
    op.add_column("inventory_movement", sa.Column("seq", sa.Integer(), nullable=False, server_default="0"))

    bind = op.get_bind()
    bind.execute(
        sa.text(
            """
            UPDATE inventory_movement
            SET location_name = (
                SELECT inventory_location.name
                FROM inventory_location
                WHERE inventory_location.id = inventory_movement.location_id
            )
            WHERE location_name IS NULL
            """
        )
    )
    bind.execute(
        sa.text(
            """
            UPDATE inventory_movement
            SET location_name = (
                SELECT inventory_receipt.location_name
                FROM inventory_receipt
                WHERE inventory_receipt.id = inventory_movement.source_id
            )
            WHERE location_name IS NULL AND source_type = 'receipt'
            """
        )
    )
    bind.execute(
        sa.text(
            """
            UPDATE inventory_movement
            SET location_name = (
                SELECT MAX(checkout_order_item.inventory_location_name)
                FROM checkout_order_item
                WHERE checkout_order_item.order_id = inventory_movement.source_id
                  AND checkout_order_item.inventory_location_id = inventory_movement.location_id
            )
            WHERE location_name IS NULL AND source_type = 'checkout_order'
            """
        )
    )

    adj_rows = bind.execute(sa.text("SELECT id, items_json FROM inventory_adjustment_log")).fetchall()
    for log_id, items_json in adj_rows:
        try:
            items = json.loads(items_json or "[]")
        except Exception:
            continue
        loc_names: dict[str, str] = {}
        for item in items:
            for change in item.get("changes") or []:
                loc_id = change.get("location")
                loc_name = change.get("locationName")
                if loc_id and loc_name:
                    loc_names[loc_id] = loc_name
        for loc_id, loc_name in loc_names.items():
            bind.execute(
                sa.text(
                    """
                    UPDATE inventory_movement
                    SET location_name = :loc_name
                    WHERE source_type = 'adjustment'
                      AND source_id = :source_id
                      AND location_id = :loc_id
                      AND location_name IS NULL
                    """
                ).bindparams(loc_name=loc_name, source_id=log_id, loc_id=loc_id)
            )

    bind.execute(
        sa.text(
            """
            UPDATE inventory_movement
            SET sku = COALESCE(
                    sku,
                    (SELECT product.sku FROM product WHERE product.id = inventory_movement.product_id)
                ),
                name = COALESCE(
                    name,
                    (SELECT product.name FROM product WHERE product.id = inventory_movement.product_id)
                )
            WHERE sku IS NULL OR name IS NULL
            """
        )
    )

    op.drop_table("inventory_adjustment_log")


def downgrade() -> None:
    op.create_table(
        "inventory_adjustment_log",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("timestamp", sa.DateTime(timezone=True), nullable=False),
        sa.Column("operator_name", sa.String(length=128), nullable=False),
        sa.Column("items_json", sa.Text(), nullable=False),
        sa.Column("total_qty_change", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("note", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id", name="inventory_adjustment_log_pkey"),
    )
    op.drop_column("inventory_movement", "seq")
    op.drop_column("inventory_movement", "location_name")
