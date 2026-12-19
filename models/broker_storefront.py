"""ORM models for the multi-tenant broker storefront (*.talahub.net) domain."""

from __future__ import annotations

from decimal import Decimal
import enum

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    JSON,
    Numeric,
    String,
    Text,
    text as sa_text,
)
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func

from .database import Base


def _enum_values(enum_cls):
    return [member.value for member in enum_cls]


class StorefrontPricingMode(str, enum.Enum):
    AUTO_MARKET = "auto_market"
    MANUAL = "manual"


class StorefrontSpreadType(str, enum.Enum):
    FIXED_TOMAN = "fixed_toman"
    PERCENT = "percent"


class StorefrontOrderApprovalMode(str, enum.Enum):
    MANUAL_APPROVAL = "manual_approval"
    AUTO_APPROVE = "auto_approve"


class BrokerOrderSide(str, enum.Enum):
    BUY = "buy"
    SELL = "sell"


class BrokerOrderStatus(str, enum.Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


class BrokerChatSenderRole(str, enum.Enum):
    CUSTOMER = "customer"
    BROKER = "broker"


class StorefrontSettlementType(str, enum.Enum):
    CASH = "cash"
    TOMORROW = "tomorrow"
    DAY_AFTER = "day_after"


class BrokerStorefront(Base):
    """Per-broker storefront configuration and branding bound to a unique subdomain."""

    __tablename__ = "broker_storefronts"
    __table_args__ = (
        CheckConstraint(
            "length(subdomain) >= 3 AND length(subdomain) <= 32",
            name="ck_broker_storefronts_subdomain_length",
        ),
        CheckConstraint(
            "order_timeout_seconds >= 15 AND order_timeout_seconds <= 600",
            name="ck_broker_storefronts_order_timeout_range",
        ),
        CheckConstraint(
            "default_commission_rate >= 0 AND default_commission_rate <= 25",
            name="ck_broker_storefronts_default_commission_range",
        ),
        CheckConstraint(
            "version_id >= 1",
            name="ck_broker_storefronts_version_id_positive",
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    owner_user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        index=True,
    )
    subdomain = Column(String(32), nullable=False, unique=True, index=True)
    brand_name = Column(String(80), nullable=False)
    primary_color = Column(
        String(7),
        nullable=False,
        default="#8C5A00",
        server_default=sa_text("'#8C5A00'"),
    )
    logo_file_path = Column(String(512), nullable=True)
    icon_192_file_path = Column(String(512), nullable=True)
    icon_512_file_path = Column(String(512), nullable=True)
    contact_phone = Column(String(32), nullable=True)
    contact_address = Column(Text, nullable=True)
    welcome_note = Column(String(300), nullable=True)

    is_active = Column(
        Boolean,
        nullable=False,
        default=True,
        server_default=sa_text("true"),
    )
    is_trading_open = Column(
        Boolean,
        nullable=False,
        default=False,
        server_default=sa_text("false"),
    )
    order_approval_mode = Column(
        Enum(
            StorefrontOrderApprovalMode,
            name="storefrontorderapprovalmode",
            values_callable=_enum_values,
        ),
        nullable=False,
        default=StorefrontOrderApprovalMode.MANUAL_APPROVAL,
        server_default=sa_text("'manual_approval'"),
    )
    order_timeout_seconds = Column(
        Integer,
        nullable=False,
        default=60,
        server_default=sa_text("60"),
    )
    default_commission_rate = Column(
        Numeric(5, 2),
        nullable=False,
        default=Decimal("0.00"),
        server_default=sa_text("0.00"),
    )
    default_commissions_toman = Column(JSON, nullable=True)
    trading_schedule_enabled = Column(
        Boolean,
        nullable=False,
        default=False,
        server_default=sa_text("false"),
    )
    trading_days = Column(
        String(64),
        nullable=False,
        default="sat,sun,mon,tue,wed,thu",
        server_default=sa_text("'sat,sun,mon,tue,wed,thu'"),
    )
    trading_open_time = Column(
        String(5),
        nullable=True,
        default="10:00",
        server_default=sa_text("'10:00'"),
    )
    trading_close_time = Column(
        String(5),
        nullable=True,
        default="20:00",
        server_default=sa_text("'20:00'"),
    )
    cash_cutoff_time = Column(
        String(5),
        nullable=True,
        default="15:00",
        server_default=sa_text("'15:00'"),
    )
    tomorrow_weekday_override = Column(String(32), nullable=True)
    tomorrow_date_override = Column(String(32), nullable=True)
    day_after_weekday_override = Column(String(32), nullable=True)
    day_after_date_override = Column(String(32), nullable=True)
    market_header_message = Column(String(500), nullable=True)
    entry_notice_message = Column(String(1000), nullable=True)
    version_id = Column(
        Integer,
        nullable=False,
        default=1,
        server_default=sa_text("1"),
    )

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), onupdate=func.now(), nullable=True)

    owner_user = relationship("User", foreign_keys=[owner_user_id])


class BrokerStorefrontCommodity(Base):
    """Per-storefront tradeable commodity pricing and quantity rules (canonical Toman)."""

    __tablename__ = "broker_storefront_commodities"
    __table_args__ = (
        Index(
            "ux_broker_storefront_commodities_storefront_commodity",
            "storefront_id",
            "commodity_id",
            unique=True,
        ),
        CheckConstraint(
            "buy_spread_value >= 0",
            name="ck_broker_storefront_commodities_buy_spread_nonnegative",
        ),
        CheckConstraint(
            "sell_spread_value >= 0",
            name="ck_broker_storefront_commodities_sell_spread_nonnegative",
        ),
        CheckConstraint(
            "manual_buy_price_toman IS NULL OR manual_buy_price_toman > 0",
            name="ck_broker_storefront_commodities_manual_buy_positive",
        ),
        CheckConstraint(
            "manual_sell_price_toman IS NULL OR manual_sell_price_toman > 0",
            name="ck_broker_storefront_commodities_manual_sell_positive",
        ),
        CheckConstraint(
            "min_quantity IS NULL OR min_quantity > 0",
            name="ck_broker_storefront_commodities_min_qty_positive",
        ),
        CheckConstraint(
            "max_quantity IS NULL OR max_quantity > 0",
            name="ck_broker_storefront_commodities_max_qty_positive",
        ),
        CheckConstraint(
            "min_quantity IS NULL OR max_quantity IS NULL OR min_quantity <= max_quantity",
            name="ck_broker_storefront_commodities_qty_bounds",
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    storefront_id = Column(
        Integer,
        ForeignKey("broker_storefronts.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    commodity_id = Column(
        Integer,
        ForeignKey("commodities.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    display_name = Column(String(120), nullable=True)
    display_order = Column(
        Integer,
        nullable=False,
        default=0,
        server_default=sa_text("0"),
    )
    is_enabled = Column(
        Boolean,
        nullable=False,
        default=True,
        server_default=sa_text("true"),
    )
    pricing_mode = Column(
        Enum(
            StorefrontPricingMode,
            name="storefrontpricingmode",
            values_callable=_enum_values,
        ),
        nullable=False,
        default=StorefrontPricingMode.AUTO_MARKET,
        server_default=sa_text("'auto_market'"),
    )
    spread_type = Column(
        Enum(
            StorefrontSpreadType,
            name="storefrontspreadtype",
            values_callable=_enum_values,
        ),
        nullable=False,
        default=StorefrontSpreadType.FIXED_TOMAN,
        server_default=sa_text("'fixed_toman'"),
    )
    buy_spread_value = Column(
        Numeric(14, 2),
        nullable=False,
        default=Decimal("0.00"),
        server_default=sa_text("0.00"),
    )
    sell_spread_value = Column(
        Numeric(14, 2),
        nullable=False,
        default=Decimal("0.00"),
        server_default=sa_text("0.00"),
    )
    manual_buy_price_toman = Column(BigInteger, nullable=True)
    manual_sell_price_toman = Column(BigInteger, nullable=True)
    settlement_prices_toman = Column(
        JSON,
        nullable=False,
        default=dict,
        server_default=sa_text("'{}'"),
    )
    min_quantity = Column(Numeric(12, 3), nullable=True)
    max_quantity = Column(Numeric(12, 3), nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), onupdate=func.now(), nullable=True)

    storefront = relationship("BrokerStorefront", foreign_keys=[storefront_id])
    commodity = relationship("Commodity", foreign_keys=[commodity_id])


class BrokerCustomer(Base):
    """Storefront-scoped customer profile independent of platform users table."""

    __tablename__ = "broker_customers"
    __table_args__ = (
        Index(
            "ux_broker_customers_storefront_mobile_active",
            "storefront_id",
            "normalized_mobile_number",
            unique=True,
            postgresql_where=sa_text("deleted_at IS NULL"),
            sqlite_where=sa_text("deleted_at IS NULL"),
        ),
        Index(
            "ix_broker_customers_storefront_deleted",
            "storefront_id",
            "deleted_at",
        ),
        CheckConstraint(
            "commission_rate IS NULL OR (commission_rate >= 0 AND commission_rate <= 25)",
            name="ck_broker_customers_commission_range",
        ),
        CheckConstraint(
            "min_trade_quantity IS NULL OR min_trade_quantity > 0",
            name="ck_broker_customers_min_qty_positive",
        ),
        CheckConstraint(
            "max_trade_quantity IS NULL OR max_trade_quantity > 0",
            name="ck_broker_customers_max_qty_positive",
        ),
        CheckConstraint(
            "min_trade_quantity IS NULL OR max_trade_quantity IS NULL OR min_trade_quantity <= max_trade_quantity",
            name="ck_broker_customers_qty_bounds",
        ),
        CheckConstraint(
            "max_daily_trades IS NULL OR max_daily_trades >= 0",
            name="ck_broker_customers_max_daily_trades_nonnegative",
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    storefront_id = Column(
        Integer,
        ForeignKey("broker_storefronts.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    full_name = Column(String(120), nullable=False)
    mobile_number = Column(String(32), nullable=False)
    normalized_mobile_number = Column(String(32), nullable=False, index=True)
    commission_rate = Column(Numeric(5, 2), nullable=True)
    commodity_commissions_toman = Column(JSON, nullable=True)
    min_trade_quantity = Column(Numeric(12, 3), nullable=True)
    max_trade_quantity = Column(Numeric(12, 3), nullable=True)
    max_daily_trades = Column(Integer, nullable=True)
    is_active = Column(
        Boolean,
        nullable=False,
        default=True,
        server_default=sa_text("true"),
    )
    trading_restricted_until = Column(DateTime(timezone=True), nullable=True)
    notes = Column(String(300), nullable=True)
    custom_market_header_message = Column(String(500), nullable=True)
    custom_entry_notice_message = Column(String(1000), nullable=True)
    last_login_at = Column(DateTime(timezone=True), nullable=True)
    deleted_at = Column(DateTime(timezone=True), nullable=True, index=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), onupdate=func.now(), nullable=True)

    storefront = relationship("BrokerStorefront", foreign_keys=[storefront_id])


class BrokerOrder(Base):
    """Customer order placed on a broker storefront with immutable quoted-price snapshot."""

    __tablename__ = "broker_orders"
    __table_args__ = (
        Index(
            "ux_broker_orders_customer_idempotency",
            "storefront_id",
            "broker_customer_id",
            "idempotency_key",
            unique=True,
            postgresql_where=sa_text("idempotency_key IS NOT NULL"),
            sqlite_where=sa_text("idempotency_key IS NOT NULL"),
        ),
        Index(
            "ix_broker_orders_storefront_status_created",
            "storefront_id",
            "status",
            "created_at",
        ),
        Index(
            "ix_broker_orders_customer_created",
            "broker_customer_id",
            "created_at",
        ),
        Index(
            "ix_broker_orders_pending_expires",
            "status",
            "expires_at",
        ),
        CheckConstraint("quantity > 0", name="ck_broker_orders_quantity_positive"),
        CheckConstraint(
            "base_reference_price_toman > 0",
            name="ck_broker_orders_base_price_positive",
        ),
        CheckConstraint(
            "quoted_price_toman > 0",
            name="ck_broker_orders_quoted_price_positive",
        ),
        CheckConstraint(
            "total_amount_toman > 0",
            name="ck_broker_orders_total_amount_positive",
        ),
        CheckConstraint(
            "commission_rate_snapshot >= 0 AND commission_rate_snapshot <= 25",
            name="ck_broker_orders_commission_range",
        ),
        CheckConstraint(
            "commission_amount_toman_snapshot >= 0",
            name="ck_broker_orders_commission_amount_nonnegative",
        ),
        CheckConstraint(
            "version_id >= 1",
            name="ck_broker_orders_version_id_positive",
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    order_public_id = Column(String(32), nullable=False, unique=True, index=True)
    storefront_id = Column(
        Integer,
        ForeignKey("broker_storefronts.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    broker_customer_id = Column(
        Integer,
        ForeignKey("broker_customers.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    commodity_id = Column(
        Integer,
        ForeignKey("commodities.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    commodity_name_snapshot = Column(String(120), nullable=False)
    side = Column(
        Enum(
            BrokerOrderSide,
            name="brokerorderside",
            values_callable=_enum_values,
        ),
        nullable=False,
    )
    quantity = Column(Numeric(12, 3), nullable=False)
    base_reference_price_toman = Column(BigInteger, nullable=False)
    quoted_price_toman = Column(BigInteger, nullable=False)
    commission_rate_snapshot = Column(
        Numeric(5, 2),
        nullable=False,
        default=Decimal("0.00"),
        server_default=sa_text("0.00"),
    )
    commission_amount_toman_snapshot = Column(
        BigInteger,
        nullable=False,
        default=0,
        server_default=sa_text("0"),
    )
    settlement_type = Column(
        String(16),
        nullable=False,
        default="cash",
        server_default=sa_text("'cash'"),
    )
    settlement_label_snapshot = Column(String(120), nullable=True)
    total_amount_toman = Column(BigInteger, nullable=False)
    status = Column(
        Enum(
            BrokerOrderStatus,
            name="brokerorderstatus",
            values_callable=_enum_values,
        ),
        nullable=False,
        default=BrokerOrderStatus.PENDING,
        server_default=sa_text("'pending'"),
        index=True,
    )
    idempotency_key = Column(String(128), nullable=True)
    customer_note = Column(String(300), nullable=True)
    rejection_reason = Column(String(300), nullable=True)
    expires_at = Column(DateTime(timezone=True), nullable=True, index=True)
    decided_at = Column(DateTime(timezone=True), nullable=True)
    decided_by_user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    version_id = Column(
        Integer,
        nullable=False,
        default=1,
        server_default=sa_text("1"),
    )

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), onupdate=func.now(), nullable=True)

    storefront = relationship("BrokerStorefront", foreign_keys=[storefront_id])
    broker_customer = relationship("BrokerCustomer", foreign_keys=[broker_customer_id])
    commodity = relationship("Commodity", foreign_keys=[commodity_id])
    decided_by_user = relationship("User", foreign_keys=[decided_by_user_id])


class BrokerChatMessage(Base):
    """Limited receipt-upload and text thread between a storefront customer and broker."""

    __tablename__ = "broker_chat_messages"
    __table_args__ = (
        Index(
            "ix_broker_chat_messages_thread_created",
            "storefront_id",
            "broker_customer_id",
            "created_at",
        ),
        CheckConstraint(
            "(text IS NOT NULL AND length(trim(text)) > 0) OR receipt_file_id IS NOT NULL",
            name="ck_broker_chat_messages_nonempty_content",
        ),
        CheckConstraint(
            "receipt_size_bytes IS NULL OR receipt_size_bytes > 0",
            name="ck_broker_chat_messages_receipt_size_positive",
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    storefront_id = Column(
        Integer,
        ForeignKey("broker_storefronts.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    broker_customer_id = Column(
        Integer,
        ForeignKey("broker_customers.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    sender_role = Column(
        Enum(
            BrokerChatSenderRole,
            name="brokerchatsenderrole",
            values_callable=_enum_values,
        ),
        nullable=False,
    )
    sender_user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    related_order_id = Column(
        Integer,
        ForeignKey("broker_orders.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    text = Column(String(1000), nullable=True)
    receipt_file_id = Column(String(36), nullable=True, unique=True, index=True)
    receipt_file_path = Column(String(512), nullable=True)
    receipt_mime_type = Column(String(64), nullable=True)
    receipt_size_bytes = Column(Integer, nullable=True)
    is_read_by_broker = Column(
        Boolean,
        nullable=False,
        default=False,
        server_default=sa_text("false"),
    )
    is_read_by_customer = Column(
        Boolean,
        nullable=False,
        default=False,
        server_default=sa_text("false"),
    )

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False, index=True)

    storefront = relationship("BrokerStorefront", foreign_keys=[storefront_id])
    broker_customer = relationship("BrokerCustomer", foreign_keys=[broker_customer_id])
    sender_user = relationship("User", foreign_keys=[sender_user_id])
    related_order = relationship("BrokerOrder", foreign_keys=[related_order_id])
