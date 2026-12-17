"""add storefront schedule settlement and customer messages

Revision ID: b8f1a2c3d4e5
Revises: a7e8f9c0d1b2
Create Date: 2026-12-17 00:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "b8f1a2c3d4e5"
down_revision: Union[str, Sequence[str], None] = "a7e8f9c0d1b2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "broker_storefronts",
        sa.Column(
            "trading_schedule_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.add_column(
        "broker_storefronts",
        sa.Column(
            "trading_days",
            sa.String(length=64),
            nullable=False,
            server_default=sa.text("'sat,sun,mon,tue,wed,thu'"),
        ),
    )
    op.add_column(
        "broker_storefronts",
        sa.Column(
            "trading_open_time",
            sa.String(length=5),
            nullable=True,
            server_default=sa.text("'10:00'"),
        ),
    )
    op.add_column(
        "broker_storefronts",
        sa.Column(
            "trading_close_time",
            sa.String(length=5),
            nullable=True,
            server_default=sa.text("'20:00'"),
        ),
    )
    op.add_column(
        "broker_storefronts",
        sa.Column(
            "cash_cutoff_time",
            sa.String(length=5),
            nullable=True,
            server_default=sa.text("'15:00'"),
        ),
    )
    op.add_column(
        "broker_storefronts",
        sa.Column("tomorrow_weekday_override", sa.String(length=32), nullable=True),
    )
    op.add_column(
        "broker_storefronts",
        sa.Column("tomorrow_date_override", sa.String(length=32), nullable=True),
    )
    op.add_column(
        "broker_storefronts",
        sa.Column("day_after_weekday_override", sa.String(length=32), nullable=True),
    )
    op.add_column(
        "broker_storefronts",
        sa.Column("day_after_date_override", sa.String(length=32), nullable=True),
    )
    op.add_column(
        "broker_storefronts",
        sa.Column("market_header_message", sa.String(length=500), nullable=True),
    )
    op.add_column(
        "broker_storefronts",
        sa.Column("entry_notice_message", sa.String(length=1000), nullable=True),
    )

    op.add_column(
        "broker_customers",
        sa.Column("custom_market_header_message", sa.String(length=500), nullable=True),
    )
    op.add_column(
        "broker_customers",
        sa.Column("custom_entry_notice_message", sa.String(length=1000), nullable=True),
    )

    op.add_column(
        "broker_orders",
        sa.Column(
            "settlement_type",
            sa.String(length=16),
            nullable=False,
            server_default=sa.text("'cash'"),
        ),
    )
    op.add_column(
        "broker_orders",
        sa.Column("settlement_label_snapshot", sa.String(length=120), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("broker_orders", "settlement_label_snapshot")
    op.drop_column("broker_orders", "settlement_type")

    op.drop_column("broker_customers", "custom_entry_notice_message")
    op.drop_column("broker_customers", "custom_market_header_message")

    op.drop_column("broker_storefronts", "entry_notice_message")
    op.drop_column("broker_storefronts", "market_header_message")
    op.drop_column("broker_storefronts", "day_after_date_override")
    op.drop_column("broker_storefronts", "day_after_weekday_override")
    op.drop_column("broker_storefronts", "tomorrow_date_override")
    op.drop_column("broker_storefronts", "tomorrow_weekday_override")
    op.drop_column("broker_storefronts", "cash_cutoff_time")
    op.drop_column("broker_storefronts", "trading_close_time")
    op.drop_column("broker_storefronts", "trading_open_time")
    op.drop_column("broker_storefronts", "trading_days")
    op.drop_column("broker_storefronts", "trading_schedule_enabled")
