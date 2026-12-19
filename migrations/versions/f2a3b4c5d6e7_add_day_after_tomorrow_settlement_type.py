"""add day after tomorrow settlement type

Revision ID: f2a3b4c5d6e7
Revises: e1f4a5b6c7d8
Create Date: 2026-12-19 00:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "f2a3b4c5d6e7"
down_revision: Union[str, Sequence[str], None] = "e1f4a5b6c7d8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_TABLE = "coin_intelligence_inference_audits"
_CONSTRAINT = "ck_coin_intelligence_inference_audit_settlement_term"
_EXTENDED_CHECK = "settlement_term IN ('CASH', 'TOMORROW', 'DAY_AFTER_TOMORROW')"
_LEGACY_CHECK = "settlement_term IN ('CASH', 'TOMORROW')"


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        # PostgreSQL requires a commit before a new enum value can be
        # referenced by a later migration in the same Alembic invocation.
        with op.get_context().autocommit_block():
            op.execute(
                "ALTER TYPE settlementtype ADD VALUE IF NOT EXISTS 'DAY_AFTER_TOMORROW'"
            )
        op.alter_column(
            _TABLE,
            "settlement_term",
            existing_type=sa.String(length=16),
            type_=sa.String(length=32),
            existing_nullable=False,
        )
        op.drop_constraint(_CONSTRAINT, _TABLE, type_="check")
        op.create_check_constraint(_CONSTRAINT, _TABLE, _EXTENDED_CHECK)
        return
    with op.batch_alter_table(_TABLE, recreate="always") as batch_op:
        batch_op.alter_column(
            "settlement_term",
            existing_type=sa.String(length=16),
            type_=sa.String(length=32),
            existing_nullable=False,
        )
        batch_op.drop_constraint(_CONSTRAINT, type_="check")
        batch_op.create_check_constraint(_CONSTRAINT, _EXTENDED_CHECK)


def downgrade() -> None:
    # Intentionally do not attempt to remove the PostgreSQL enum value:
    # PostgreSQL cannot safely drop enum values in place.
    bind = op.get_bind()
    has_day_after_tomorrow = bind.execute(
        sa.text(
            f"SELECT 1 FROM {_TABLE} "
            "WHERE settlement_term = 'DAY_AFTER_TOMORROW' LIMIT 1"
        )
    ).first() is not None
    if has_day_after_tomorrow:
        # Never delete append-only audit evidence to force a downgrade; keep
        # the widened column and extended constraint while such rows exist.
        return
    if bind.dialect.name == "postgresql":
        op.drop_constraint(_CONSTRAINT, _TABLE, type_="check")
        op.create_check_constraint(_CONSTRAINT, _TABLE, _LEGACY_CHECK)
        op.alter_column(
            _TABLE,
            "settlement_term",
            existing_type=sa.String(length=32),
            type_=sa.String(length=16),
            existing_nullable=False,
        )
        return
    with op.batch_alter_table(_TABLE, recreate="always") as batch_op:
        batch_op.drop_constraint(_CONSTRAINT, type_="check")
        batch_op.create_check_constraint(_CONSTRAINT, _LEGACY_CHECK)
        batch_op.alter_column(
            "settlement_term",
            existing_type=sa.String(length=32),
            type_=sa.String(length=16),
            existing_nullable=False,
        )
