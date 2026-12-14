"""add multi-tenant broker storefront tables and user access flag

Revision ID: a7e8f9c0d1b2
Revises: ff6c7d8e9f01
Create Date: 2026-12-14 00:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "a7e8f9c0d1b2"
down_revision: Union[str, Sequence[str], None] = "ff6c7d8e9f01"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


storefront_pricing_mode = postgresql.ENUM(
    "auto_market",
    "manual",
    name="storefrontpricingmode",
    create_type=False,
)
storefront_spread_type = postgresql.ENUM(
    "fixed_toman",
    "percent",
    name="storefrontspreadtype",
    create_type=False,
)
storefront_order_approval_mode = postgresql.ENUM(
    "manual_approval",
    "auto_approve",
    name="storefrontorderapprovalmode",
    create_type=False,
)
broker_order_side = postgresql.ENUM(
    "buy",
    "sell",
    name="brokerorderside",
    create_type=False,
)
broker_order_status = postgresql.ENUM(
    "pending",
    "approved",
    "rejected",
    "expired",
    "cancelled",
    name="brokerorderstatus",
    create_type=False,
)
broker_chat_sender_role = postgresql.ENUM(
    "customer",
    "broker",
    name="brokerchatsenderrole",
    create_type=False,
)


def upgrade() -> None:
    bind = op.get_bind()
    storefront_pricing_mode.create(bind, checkfirst=True)
    storefront_spread_type.create(bind, checkfirst=True)
    storefront_order_approval_mode.create(bind, checkfirst=True)
    broker_order_side.create(bind, checkfirst=True)
    broker_order_status.create(bind, checkfirst=True)
    broker_chat_sender_role.create(bind, checkfirst=True)

    op.add_column(
        "users",
        sa.Column(
            "can_use_storefront",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
    )

    op.create_table(
        "broker_storefronts",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("owner_user_id", sa.Integer(), nullable=False),
        sa.Column("subdomain", sa.String(length=32), nullable=False),
        sa.Column("brand_name", sa.String(length=80), nullable=False),
        sa.Column(
            "primary_color",
            sa.String(length=7),
            nullable=False,
            server_default=sa.text("'#8C5A00'"),
        ),
        sa.Column("logo_file_path", sa.String(length=512), nullable=True),
        sa.Column("icon_192_file_path", sa.String(length=512), nullable=True),
        sa.Column("icon_512_file_path", sa.String(length=512), nullable=True),
        sa.Column("contact_phone", sa.String(length=32), nullable=True),
        sa.Column("contact_address", sa.Text(), nullable=True),
        sa.Column("welcome_note", sa.String(length=300), nullable=True),
        sa.Column(
            "is_active",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column(
            "is_trading_open",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column(
            "order_approval_mode",
            storefront_order_approval_mode,
            nullable=False,
            server_default=sa.text("'manual_approval'"),
        ),
        sa.Column(
            "order_timeout_seconds",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("60"),
        ),
        sa.Column(
            "default_commission_rate",
            sa.Numeric(precision=5, scale=2),
            nullable=False,
            server_default=sa.text("0.00"),
        ),
        sa.Column(
            "version_id",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("1"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "length(subdomain) >= 3 AND length(subdomain) <= 32",
            name="ck_broker_storefronts_subdomain_length",
        ),
        sa.CheckConstraint(
            "order_timeout_seconds >= 15 AND order_timeout_seconds <= 600",
            name="ck_broker_storefronts_order_timeout_range",
        ),
        sa.CheckConstraint(
            "default_commission_rate >= 0 AND default_commission_rate <= 25",
            name="ck_broker_storefronts_default_commission_range",
        ),
        sa.CheckConstraint(
            "version_id >= 1",
            name="ck_broker_storefronts_version_id_positive",
        ),
        sa.ForeignKeyConstraint(["owner_user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_broker_storefronts_id"), "broker_storefronts", ["id"], unique=False)
    op.create_index(
        op.f("ix_broker_storefronts_owner_user_id"),
        "broker_storefronts",
        ["owner_user_id"],
        unique=True,
    )
    op.create_index(
        op.f("ix_broker_storefronts_subdomain"),
        "broker_storefronts",
        ["subdomain"],
        unique=True,
    )

    op.create_table(
        "broker_storefront_commodities",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("storefront_id", sa.Integer(), nullable=False),
        sa.Column("commodity_id", sa.Integer(), nullable=False),
        sa.Column("display_name", sa.String(length=120), nullable=True),
        sa.Column(
            "display_order",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "is_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column(
            "pricing_mode",
            storefront_pricing_mode,
            nullable=False,
            server_default=sa.text("'auto_market'"),
        ),
        sa.Column(
            "spread_type",
            storefront_spread_type,
            nullable=False,
            server_default=sa.text("'fixed_toman'"),
        ),
        sa.Column(
            "buy_spread_value",
            sa.Numeric(precision=14, scale=2),
            nullable=False,
            server_default=sa.text("0.00"),
        ),
        sa.Column(
            "sell_spread_value",
            sa.Numeric(precision=14, scale=2),
            nullable=False,
            server_default=sa.text("0.00"),
        ),
        sa.Column("manual_buy_price_toman", sa.BigInteger(), nullable=True),
        sa.Column("manual_sell_price_toman", sa.BigInteger(), nullable=True),
        sa.Column("min_quantity", sa.Numeric(precision=12, scale=3), nullable=True),
        sa.Column("max_quantity", sa.Numeric(precision=12, scale=3), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "buy_spread_value >= 0",
            name="ck_broker_storefront_commodities_buy_spread_nonnegative",
        ),
        sa.CheckConstraint(
            "sell_spread_value >= 0",
            name="ck_broker_storefront_commodities_sell_spread_nonnegative",
        ),
        sa.CheckConstraint(
            "manual_buy_price_toman IS NULL OR manual_buy_price_toman > 0",
            name="ck_broker_storefront_commodities_manual_buy_positive",
        ),
        sa.CheckConstraint(
            "manual_sell_price_toman IS NULL OR manual_sell_price_toman > 0",
            name="ck_broker_storefront_commodities_manual_sell_positive",
        ),
        sa.CheckConstraint(
            "min_quantity IS NULL OR min_quantity > 0",
            name="ck_broker_storefront_commodities_min_qty_positive",
        ),
        sa.CheckConstraint(
            "max_quantity IS NULL OR max_quantity > 0",
            name="ck_broker_storefront_commodities_max_qty_positive",
        ),
        sa.CheckConstraint(
            "min_quantity IS NULL OR max_quantity IS NULL OR min_quantity <= max_quantity",
            name="ck_broker_storefront_commodities_qty_bounds",
        ),
        sa.ForeignKeyConstraint(["commodity_id"], ["commodities.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["storefront_id"], ["broker_storefronts.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_broker_storefront_commodities_id"),
        "broker_storefront_commodities",
        ["id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_broker_storefront_commodities_storefront_id"),
        "broker_storefront_commodities",
        ["storefront_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_broker_storefront_commodities_commodity_id"),
        "broker_storefront_commodities",
        ["commodity_id"],
        unique=False,
    )
    op.create_index(
        "ux_broker_storefront_commodities_storefront_commodity",
        "broker_storefront_commodities",
        ["storefront_id", "commodity_id"],
        unique=True,
    )

    op.create_table(
        "broker_customers",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("storefront_id", sa.Integer(), nullable=False),
        sa.Column("full_name", sa.String(length=120), nullable=False),
        sa.Column("mobile_number", sa.String(length=32), nullable=False),
        sa.Column("normalized_mobile_number", sa.String(length=32), nullable=False),
        sa.Column("commission_rate", sa.Numeric(precision=5, scale=2), nullable=True),
        sa.Column("min_trade_quantity", sa.Numeric(precision=12, scale=3), nullable=True),
        sa.Column("max_trade_quantity", sa.Numeric(precision=12, scale=3), nullable=True),
        sa.Column("max_daily_trades", sa.Integer(), nullable=True),
        sa.Column(
            "is_active",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column("trading_restricted_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("notes", sa.String(length=300), nullable=True),
        sa.Column("last_login_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "commission_rate IS NULL OR (commission_rate >= 0 AND commission_rate <= 25)",
            name="ck_broker_customers_commission_range",
        ),
        sa.CheckConstraint(
            "min_trade_quantity IS NULL OR min_trade_quantity > 0",
            name="ck_broker_customers_min_qty_positive",
        ),
        sa.CheckConstraint(
            "max_trade_quantity IS NULL OR max_trade_quantity > 0",
            name="ck_broker_customers_max_qty_positive",
        ),
        sa.CheckConstraint(
            "min_trade_quantity IS NULL OR max_trade_quantity IS NULL OR min_trade_quantity <= max_trade_quantity",
            name="ck_broker_customers_qty_bounds",
        ),
        sa.CheckConstraint(
            "max_daily_trades IS NULL OR max_daily_trades >= 0",
            name="ck_broker_customers_max_daily_trades_nonnegative",
        ),
        sa.ForeignKeyConstraint(["storefront_id"], ["broker_storefronts.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_broker_customers_id"), "broker_customers", ["id"], unique=False)
    op.create_index(
        op.f("ix_broker_customers_storefront_id"),
        "broker_customers",
        ["storefront_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_broker_customers_normalized_mobile_number"),
        "broker_customers",
        ["normalized_mobile_number"],
        unique=False,
    )
    op.create_index(
        op.f("ix_broker_customers_deleted_at"),
        "broker_customers",
        ["deleted_at"],
        unique=False,
    )
    op.create_index(
        "ix_broker_customers_storefront_deleted",
        "broker_customers",
        ["storefront_id", "deleted_at"],
        unique=False,
    )
    op.create_index(
        "ux_broker_customers_storefront_mobile_active",
        "broker_customers",
        ["storefront_id", "normalized_mobile_number"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )

    op.create_table(
        "broker_orders",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("order_public_id", sa.String(length=32), nullable=False),
        sa.Column("storefront_id", sa.Integer(), nullable=False),
        sa.Column("broker_customer_id", sa.Integer(), nullable=False),
        sa.Column("commodity_id", sa.Integer(), nullable=False),
        sa.Column("commodity_name_snapshot", sa.String(length=120), nullable=False),
        sa.Column("side", broker_order_side, nullable=False),
        sa.Column("quantity", sa.Numeric(precision=12, scale=3), nullable=False),
        sa.Column("base_reference_price_toman", sa.BigInteger(), nullable=False),
        sa.Column("quoted_price_toman", sa.BigInteger(), nullable=False),
        sa.Column(
            "commission_rate_snapshot",
            sa.Numeric(precision=5, scale=2),
            nullable=False,
            server_default=sa.text("0.00"),
        ),
        sa.Column("total_amount_toman", sa.BigInteger(), nullable=False),
        sa.Column(
            "status",
            broker_order_status,
            nullable=False,
            server_default=sa.text("'pending'"),
        ),
        sa.Column("idempotency_key", sa.String(length=128), nullable=True),
        sa.Column("customer_note", sa.String(length=300), nullable=True),
        sa.Column("rejection_reason", sa.String(length=300), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decided_by_user_id", sa.Integer(), nullable=True),
        sa.Column(
            "version_id",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("1"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("quantity > 0", name="ck_broker_orders_quantity_positive"),
        sa.CheckConstraint(
            "base_reference_price_toman > 0",
            name="ck_broker_orders_base_price_positive",
        ),
        sa.CheckConstraint(
            "quoted_price_toman > 0",
            name="ck_broker_orders_quoted_price_positive",
        ),
        sa.CheckConstraint(
            "total_amount_toman > 0",
            name="ck_broker_orders_total_amount_positive",
        ),
        sa.CheckConstraint(
            "commission_rate_snapshot >= 0 AND commission_rate_snapshot <= 25",
            name="ck_broker_orders_commission_range",
        ),
        sa.CheckConstraint(
            "version_id >= 1",
            name="ck_broker_orders_version_id_positive",
        ),
        sa.ForeignKeyConstraint(["broker_customer_id"], ["broker_customers.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["commodity_id"], ["commodities.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["decided_by_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["storefront_id"], ["broker_storefronts.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_broker_orders_id"), "broker_orders", ["id"], unique=False)
    op.create_index(
        op.f("ix_broker_orders_order_public_id"),
        "broker_orders",
        ["order_public_id"],
        unique=True,
    )
    op.create_index(
        op.f("ix_broker_orders_storefront_id"),
        "broker_orders",
        ["storefront_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_broker_orders_broker_customer_id"),
        "broker_orders",
        ["broker_customer_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_broker_orders_commodity_id"),
        "broker_orders",
        ["commodity_id"],
        unique=False,
    )
    op.create_index(op.f("ix_broker_orders_status"), "broker_orders", ["status"], unique=False)
    op.create_index(
        op.f("ix_broker_orders_expires_at"),
        "broker_orders",
        ["expires_at"],
        unique=False,
    )
    op.create_index(
        "ux_broker_orders_customer_idempotency",
        "broker_orders",
        ["storefront_id", "broker_customer_id", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
    )
    op.create_index(
        "ix_broker_orders_storefront_status_created",
        "broker_orders",
        ["storefront_id", "status", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_broker_orders_customer_created",
        "broker_orders",
        ["broker_customer_id", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_broker_orders_pending_expires",
        "broker_orders",
        ["status", "expires_at"],
        unique=False,
    )

    op.create_table(
        "broker_chat_messages",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("storefront_id", sa.Integer(), nullable=False),
        sa.Column("broker_customer_id", sa.Integer(), nullable=False),
        sa.Column("sender_role", broker_chat_sender_role, nullable=False),
        sa.Column("sender_user_id", sa.Integer(), nullable=True),
        sa.Column("related_order_id", sa.Integer(), nullable=True),
        sa.Column("text", sa.String(length=1000), nullable=True),
        sa.Column("receipt_file_id", sa.String(length=36), nullable=True),
        sa.Column("receipt_file_path", sa.String(length=512), nullable=True),
        sa.Column("receipt_mime_type", sa.String(length=64), nullable=True),
        sa.Column("receipt_size_bytes", sa.Integer(), nullable=True),
        sa.Column(
            "is_read_by_broker",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column(
            "is_read_by_customer",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "(text IS NOT NULL AND length(trim(text)) > 0) OR receipt_file_id IS NOT NULL",
            name="ck_broker_chat_messages_nonempty_content",
        ),
        sa.CheckConstraint(
            "receipt_size_bytes IS NULL OR receipt_size_bytes > 0",
            name="ck_broker_chat_messages_receipt_size_positive",
        ),
        sa.ForeignKeyConstraint(["broker_customer_id"], ["broker_customers.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["related_order_id"], ["broker_orders.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["sender_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["storefront_id"], ["broker_storefronts.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_broker_chat_messages_id"), "broker_chat_messages", ["id"], unique=False)
    op.create_index(
        op.f("ix_broker_chat_messages_storefront_id"),
        "broker_chat_messages",
        ["storefront_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_broker_chat_messages_broker_customer_id"),
        "broker_chat_messages",
        ["broker_customer_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_broker_chat_messages_related_order_id"),
        "broker_chat_messages",
        ["related_order_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_broker_chat_messages_receipt_file_id"),
        "broker_chat_messages",
        ["receipt_file_id"],
        unique=True,
    )
    op.create_index(
        op.f("ix_broker_chat_messages_created_at"),
        "broker_chat_messages",
        ["created_at"],
        unique=False,
    )
    op.create_index(
        "ix_broker_chat_messages_thread_created",
        "broker_chat_messages",
        ["storefront_id", "broker_customer_id", "created_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_broker_chat_messages_thread_created", table_name="broker_chat_messages")
    op.drop_index(op.f("ix_broker_chat_messages_created_at"), table_name="broker_chat_messages")
    op.drop_index(op.f("ix_broker_chat_messages_receipt_file_id"), table_name="broker_chat_messages")
    op.drop_index(op.f("ix_broker_chat_messages_related_order_id"), table_name="broker_chat_messages")
    op.drop_index(op.f("ix_broker_chat_messages_broker_customer_id"), table_name="broker_chat_messages")
    op.drop_index(op.f("ix_broker_chat_messages_storefront_id"), table_name="broker_chat_messages")
    op.drop_index(op.f("ix_broker_chat_messages_id"), table_name="broker_chat_messages")
    op.drop_table("broker_chat_messages")

    op.drop_index("ix_broker_orders_pending_expires", table_name="broker_orders")
    op.drop_index("ix_broker_orders_customer_created", table_name="broker_orders")
    op.drop_index("ix_broker_orders_storefront_status_created", table_name="broker_orders")
    op.drop_index("ux_broker_orders_customer_idempotency", table_name="broker_orders")
    op.drop_index(op.f("ix_broker_orders_expires_at"), table_name="broker_orders")
    op.drop_index(op.f("ix_broker_orders_status"), table_name="broker_orders")
    op.drop_index(op.f("ix_broker_orders_commodity_id"), table_name="broker_orders")
    op.drop_index(op.f("ix_broker_orders_broker_customer_id"), table_name="broker_orders")
    op.drop_index(op.f("ix_broker_orders_storefront_id"), table_name="broker_orders")
    op.drop_index(op.f("ix_broker_orders_order_public_id"), table_name="broker_orders")
    op.drop_index(op.f("ix_broker_orders_id"), table_name="broker_orders")
    op.drop_table("broker_orders")

    op.drop_index("ux_broker_customers_storefront_mobile_active", table_name="broker_customers")
    op.drop_index("ix_broker_customers_storefront_deleted", table_name="broker_customers")
    op.drop_index(op.f("ix_broker_customers_deleted_at"), table_name="broker_customers")
    op.drop_index(op.f("ix_broker_customers_normalized_mobile_number"), table_name="broker_customers")
    op.drop_index(op.f("ix_broker_customers_storefront_id"), table_name="broker_customers")
    op.drop_index(op.f("ix_broker_customers_id"), table_name="broker_customers")
    op.drop_table("broker_customers")

    op.drop_index(
        "ux_broker_storefront_commodities_storefront_commodity",
        table_name="broker_storefront_commodities",
    )
    op.drop_index(
        op.f("ix_broker_storefront_commodities_commodity_id"),
        table_name="broker_storefront_commodities",
    )
    op.drop_index(
        op.f("ix_broker_storefront_commodities_storefront_id"),
        table_name="broker_storefront_commodities",
    )
    op.drop_index(
        op.f("ix_broker_storefront_commodities_id"),
        table_name="broker_storefront_commodities",
    )
    op.drop_table("broker_storefront_commodities")

    op.drop_index(op.f("ix_broker_storefronts_subdomain"), table_name="broker_storefronts")
    op.drop_index(op.f("ix_broker_storefronts_owner_user_id"), table_name="broker_storefronts")
    op.drop_index(op.f("ix_broker_storefronts_id"), table_name="broker_storefronts")
    op.drop_table("broker_storefronts")

    op.drop_column("users", "can_use_storefront")

    bind = op.get_bind()
    broker_chat_sender_role.drop(bind, checkfirst=True)
    broker_order_status.drop(bind, checkfirst=True)
    broker_order_side.drop(bind, checkfirst=True)
    storefront_order_approval_mode.drop(bind, checkfirst=True)
    storefront_spread_type.drop(bind, checkfirst=True)
    storefront_pricing_mode.drop(bind, checkfirst=True)
