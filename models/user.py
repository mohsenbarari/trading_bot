import enum
from datetime import datetime
from sqlalchemy import BigInteger, Boolean, CheckConstraint, Column, Computed, DateTime, Enum, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.sql import func
from core.enums import UserAccountStatus
from core.registration_identity import (
    NORMALIZED_ACCOUNT_NAME_SQL,
    NORMALIZED_MOBILE_NUMBER_SQL,
)
from .database import Base

class UserRole(str, enum.Enum):
    WATCH = "تماشا"
    STANDARD = "عادی"
    POLICE = "پلیس"
    MIDDLE_MANAGER = "مدیر میانی"
    SUPER_ADMIN = "مدیر ارشد"

class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint("sync_version >= 1", name="ck_users_sync_version_positive"),
        CheckConstraint("counter_epoch >= 1", name="ck_users_counter_epoch_positive"),
        CheckConstraint(
            "offer_overtime_minutes BETWEEN 0 AND 10",
            name="ck_users_offer_overtime_minutes_range",
        ),
        Index(
            "ux_users_normalized_account_name",
            "normalized_account_name",
            unique=True,
        ),
        Index(
            "ux_users_normalized_mobile_number",
            "normalized_mobile_number",
            unique=True,
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    account_name = Column(String, unique=True, index=True, nullable=False)
    mobile_number = Column(String, unique=True, index=True, nullable=False)
    normalized_account_name = Column(
        String,
        Computed(NORMALIZED_ACCOUNT_NAME_SQL, persisted=True),
        nullable=False,
    )
    normalized_mobile_number = Column(
        String,
        Computed(NORMALIZED_MOBILE_NUMBER_SQL, persisted=True),
        nullable=False,
    )
    
    # telegram_id nullable to support web-only users
    telegram_id = Column(BigInteger, unique=True, index=True, nullable=True)
    
    username = Column(String, nullable=True)
    full_name = Column(String, nullable=False)
    address = Column(Text, nullable=False)
    avatar_file_id = Column(String(36), ForeignKey("chat_files.id"), nullable=True)
    role = Column(Enum(UserRole), nullable=False, default=UserRole.WATCH)
    account_status = Column(
        Enum(
            UserAccountStatus,
            name="useraccountstatus",
            values_callable=lambda obj: [e.value for e in obj],
        ),
        nullable=False,
        default=UserAccountStatus.ACTIVE,
        index=True,
    )
    deactivated_at = Column(DateTime, nullable=True)
    messenger_grace_expires_at = Column(DateTime, nullable=True, index=True)
    messenger_blocked_at = Column(DateTime, nullable=True)
    has_bot_access = Column(Boolean, default=True, nullable=False)
    bot_onboarding_required_step = Column(Integer, default=0, nullable=False)
    bot_onboarding_completed_step = Column(Integer, default=0, nullable=False)
    bot_onboarding_completed_at = Column(DateTime(timezone=True), nullable=True)
    
    is_deleted = Column(Boolean, default=False, index=True)
    deleted_at = Column(DateTime, nullable=True)

    # Admin Password Management (SUPER_ADMIN / MIDDLE_MANAGER)
    admin_password_hash = Column(String(255), nullable=True)
    must_change_password = Column(Boolean, default=False, nullable=False)

    # Minutes an offer of this user stays open for owner-approved trades after
    # its normal lifetime ends. Zero disables the feature for that user. Iran is
    # the only writer; the value is snapshotted onto each offer at creation.
    offer_overtime_minutes = Column(Integer, nullable=False, default=0, server_default=text("0"))

    # Trading restrictions
    trading_restricted_until = Column(DateTime, nullable=True)
    max_daily_trades = Column(Integer, nullable=True)
    max_active_commodities = Column(Integer, nullable=True)
    max_daily_requests = Column(Integer, nullable=True)
    limitations_expire_at = Column(DateTime, nullable=True)

    # Denormalized counters
    trades_count = Column(Integer, default=0, nullable=False)
    commodities_traded_count = Column(Integer, default=0, nullable=False)
    channel_messages_count = Column(Integer, default=0, nullable=False)
    counter_epoch = Column(BigInteger, nullable=False, default=1, server_default=text("1"))

    # Session management
    max_sessions = Column(Integer, default=1, nullable=False)
    max_accountants = Column(Integer, default=3, nullable=False)
    max_customers = Column(Integer, default=5, nullable=False)
    can_use_storefront = Column(Boolean, default=True, server_default=text("true"), nullable=False)
    home_server = Column(String(16), nullable=False, default="foreign")
    sync_version = Column(BigInteger, nullable=False, default=1, server_default=text("1"))
    __mapper_args__ = {
        "version_id_col": sync_version,
        "version_id_generator": False,
    }

    can_block_users = Column(Boolean, default=True)
    max_blocked_users = Column(Integer, default=10)

    last_seen_at = Column(DateTime, nullable=True)
    
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    def soft_delete(self):
        """Soft delete: mark user as deleted without removing from DB."""
        self.is_deleted = True
        self.deleted_at = datetime.utcnow()
        if hasattr(self, "id") and self.id:
            self.account_name = f"{self.account_name}_del_{self.id}"
            self.mobile_number = f"{self.mobile_number}_del_{self.id}"
        self.telegram_id = None


def set_legacy_has_bot_access_compatibility(user: User | object, *, enabled: bool) -> None:
    setattr(user, "has_bot_access", bool(enabled))
