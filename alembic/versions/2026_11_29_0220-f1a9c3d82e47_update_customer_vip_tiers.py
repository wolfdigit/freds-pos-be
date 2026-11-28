"""migrate customer vip_tier to normal / watch / blocked

Revision ID: f1a9c3d82e47
Revises: d6a2f9c3b1e8
Create Date: 2026-11-29 02:20:00.000000

- 會員等級改為三級：normal（普通）、watch（待觀察）、blocked（封鎖）。
- 既有非上述三級的會員資料（如 Retail、B、A、S）一律遷移為 normal。
"""
from typing import Sequence, Union

from alembic import op


revision: str = "f1a9c3d82e47"
down_revision: Union[str, Sequence[str], None] = "d6a2f9c3b1e8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        UPDATE customer
        SET vip_tier = 'normal'
        WHERE vip_tier NOT IN ('normal', 'watch', 'blocked')
        """
    )


def downgrade() -> None:
    op.execute(
        """
        UPDATE customer
        SET vip_tier = 'Retail'
        WHERE vip_tier IN ('normal', 'watch', 'blocked')
        """
    )
