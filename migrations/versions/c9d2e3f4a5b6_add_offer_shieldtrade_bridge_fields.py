"""add offer shieldtrade bridge fields

Revision ID: c9d2e3f4a5b6
Revises: b8f1a2c3d4e5
Create Date: 2026-12-17 00:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "c9d2e3f4a5b6"
down_revision: Union[str, Sequence[str], None] = "b8f1a2c3d4e5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

EXTERNAL_SOURCE_INDEX = "ix_offers_external_source"
EXTERNAL_SOURCE_KEY_INDEX = "ux_offers_external_source_key"


def upgrade() -> None:
    op.add_column(
        "offers",
        sa.Column("external_source", sa.String(length=32), nullable=True),
    )
    op.add_column(
        "offers",
        sa.Column("external_source_key", sa.String(length=96), nullable=True),
    )
    op.add_column(
        "offers",
        sa.Column("external_chat_id", sa.BigInteger(), nullable=True),
    )
    op.add_column(
        "offers",
        sa.Column("external_message_id", sa.BigInteger(), nullable=True),
    )
    op.add_column(
        "offers",
        sa.Column("normal_lifetime_minutes_override", sa.Integer(), nullable=True),
    )
    op.create_index(
        EXTERNAL_SOURCE_INDEX,
        "offers",
        ["external_source"],
        unique=False,
    )
    op.create_index(
        EXTERNAL_SOURCE_KEY_INDEX,
        "offers",
        ["external_source_key"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index(EXTERNAL_SOURCE_KEY_INDEX, table_name="offers")
    op.drop_index(EXTERNAL_SOURCE_INDEX, table_name="offers")
    op.drop_column("offers", "normal_lifetime_minutes_override")
    op.drop_column("offers", "external_message_id")
    op.drop_column("offers", "external_chat_id")
    op.drop_column("offers", "external_source_key")
    op.drop_column("offers", "external_source")