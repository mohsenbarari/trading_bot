"""add storefront per-coin commission toman

Revision ID: e1f4a5b6c7d8
Revises: d0e3f4a5b6c7
Create Date: 2026-12-18 00:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "e1f4a5b6c7d8"
down_revision: Union[str, Sequence[str], None] = "d0e3f4a5b6c7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "broker_storefronts",
        sa.Column("default_commissions_toman", sa.JSON(), nullable=True),
    )
    op.add_column(
        "broker_customers",
        sa.Column("commodity_commissions_toman", sa.JSON(), nullable=True),
    )
    op.add_column(
        "broker_orders",
        sa.Column(
            "commission_amount_toman_snapshot",
            sa.BigInteger(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.create_check_constraint(
        "ck_broker_orders_commission_amount_nonnegative",
        "broker_orders",
        "commission_amount_toman_snapshot >= 0",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_broker_orders_commission_amount_nonnegative",
        "broker_orders",
        type_="check",
    )
    op.drop_column("broker_orders", "commission_amount_toman_snapshot")
    op.drop_column("broker_customers", "commodity_commissions_toman")
    op.drop_column("broker_storefronts", "default_commissions_toman")
