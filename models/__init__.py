# models/__init__.py
"""
مدل‌های دیتابیس - SQLAlchemy ORM
"""
from .user import User
from .accountant_relation import AccountantRelation, AccountantRelationStatus
from .customer_relation import CustomerRelation, CustomerRelationStatus, CustomerTier
from .broker_storefront import (
    BrokerChatMessage,
    BrokerChatSenderRole,
    BrokerCustomer,
    BrokerOrder,
    BrokerOrderSide,
    BrokerOrderStatus,
    BrokerStorefront,
    BrokerStorefrontCommodity,
    StorefrontOrderApprovalMode,
    StorefrontPricingMode,
    StorefrontSpreadType,
)
from .invitation import Invitation, InvitationCompletionSurface, InvitationKind
from .invitation_identity_reservation import InvitationIdentityReservation
from .invitation_sms_delivery import InvitationSMSDelivery
from .telegram_registration_intent import TelegramRegistrationIntent, TelegramRegistrationIntentStatus
from .telegram_registration_command_receipt import TelegramRegistrationCommandReceipt
from .user_counter_event_receipt import UserCounterEventReceipt
from .session import (
    UserSession,
    Platform,
    SessionLoginRequest,
    LoginRequestStatus,
    SingleSessionRecoveryRequest,
    SingleSessionRecoveryAdminTarget,
    SingleSessionRecoveryStatus,
)
from .commodity import Commodity, CommodityAlias
from .notification import Notification
from .user_flag import UserFlag
from .push_subscription import PushSubscription
from .user_notification_preference import UserNotificationPreference
from .telegram_link_token import TelegramLinkToken, TelegramLinkTokenStatus
from .admin_message import AdminBroadcastMessage, AdminMarketMessage
from .trading_setting import TradingSetting
from .market_schedule_override import MarketScheduleOverride, MarketScheduleOverrideType
from .market_runtime_state import MarketRuntimeState
from .market_channel_notice_receipt import MarketChannelNoticeReceipt
from .offer import Offer, OfferType, OfferStatus
from .offer_expiry_command_receipt import OfferExpiryCommandReceipt
from .offer_request import OfferRequest, OfferRequestSourceSurface, OfferRequestStatus
from .offer_publication_state import (
    OfferPublicationState,
    OfferPublicationStatus,
    OfferPublicationSurface,
)
from .trade import Trade, TradeType, TradeStatus
from core.enums import SettlementType
from .trade_delivery_receipt import (
    TERMINAL_TRADE_DELIVERY_RECEIPT_STATUSES,
    TradeDeliveryChannel,
    TradeDeliveryReceipt,
    TradeDeliveryReceiptStatus,
)
from .telegram_admin_broadcast import (
    NON_TERMINAL_TELEGRAM_ADMIN_BROADCAST_RECEIPT_STATUSES,
    TERMINAL_TELEGRAM_ADMIN_BROADCAST_RECEIPT_STATUSES,
    TelegramAdminBroadcast,
    TelegramAdminBroadcastAudienceType,
    TelegramAdminBroadcastContentKind,
    TelegramAdminBroadcastReceipt,
    TelegramAdminBroadcastReceiptStatus,
    TelegramAdminBroadcastStatus,
)
from .telegram_notification_outbox import (
    NON_TERMINAL_TELEGRAM_NOTIFICATION_OUTBOX_STATUSES,
    TERMINAL_TELEGRAM_NOTIFICATION_OUTBOX_STATUSES,
    TelegramNotificationOutbox,
    TelegramNotificationOutboxStatus,
)
from .telegram_delivery_job import TelegramDeliveryJobRecord
from .telegram_publisher_dispatch_command import TelegramPublisherDispatchCommand
from .telegram_delivery_provider_outcome import TelegramDeliveryProviderOutcomeRecord
from .telegram_delivery_reconciliation_evidence import (
    TelegramDeliveryReconciliationEvidence,
)
from .telegram_delivery_runtime_gate import TelegramDeliveryRuntimeGate
from .telegram_delivery_feeder_state import TelegramDeliveryFeederState
from .telegram_delivery_resume_operation import TelegramDeliveryResumeOperation
from .telegram_scheduled_operation import TelegramScheduledOperation
from .telegram_channel_membership_saga import TelegramChannelMembershipSaga
from .telegram_interaction_anchor_state import TelegramInteractionAnchorState
from .chat import Chat
from .chat_member import ChatMember
from .message import Message
from .conversation import Conversation
from .user_block import UserBlock
from .chat_file import ChatFile
from .upload_session import (
    UploadBatch,
    UploadBatchMessageKind,
    UploadBatchStatus,
    UploadCaptionPolicy,
    UploadMediaType,
    UploadRoomKind,
    UploadSession,
    UploadSessionStatus,
)
from .change_log import ChangeLog
from .sync_block import SyncBlock
from .sync_apply_watermark import SyncApplyWatermark
from .coin_intelligence_market_outbox import CoinIntelligenceMarketOutbox
from .coin_intelligence_inference_audit import CoinIntelligenceInferenceAudit
from .coin_intelligence_inference_outcome import CoinIntelligenceInferenceOutcome

__all__ = [
    # User & Auth
    "User",
    "AccountantRelation",
    "AccountantRelationStatus",
    "CustomerRelation",
    "CustomerRelationStatus",
    "CustomerTier",
    "BrokerStorefront",
    "BrokerStorefrontCommodity",
    "BrokerCustomer",
    "BrokerOrder",
    "BrokerChatMessage",
    "StorefrontPricingMode",
    "StorefrontSpreadType",
    "StorefrontOrderApprovalMode",
    "BrokerOrderSide",
    "BrokerOrderStatus",
    "BrokerChatSenderRole",
    "Invitation",
    "InvitationCompletionSurface",
    "InvitationKind",
    "InvitationIdentityReservation",
    "InvitationSMSDelivery",
    "TelegramRegistrationIntent",
    "TelegramRegistrationIntentStatus",
    "TelegramRegistrationCommandReceipt",
    "UserCounterEventReceipt",
    "UserSession",
    "Platform",
    "SessionLoginRequest",
    "LoginRequestStatus",
    "SingleSessionRecoveryRequest",
    "SingleSessionRecoveryAdminTarget",
    "SingleSessionRecoveryStatus",
    "UserBlock",
    # Commodity
    "Commodity",
    "CommodityAlias",
    # Offer
    "Offer",
    "OfferExpiryCommandReceipt",
    "OfferType",
    "OfferStatus",
    "SettlementType",
    "OfferRequest",
    "OfferRequestSourceSurface",
    "OfferRequestStatus",
    "OfferPublicationState",
    "OfferPublicationStatus",
    "OfferPublicationSurface",
    # Trade
    "Trade",
    "TradeType",
    "TradeStatus",
    "TERMINAL_TRADE_DELIVERY_RECEIPT_STATUSES",
    "TradeDeliveryChannel",
    "TradeDeliveryReceipt",
    "TradeDeliveryReceiptStatus",
    "NON_TERMINAL_TELEGRAM_ADMIN_BROADCAST_RECEIPT_STATUSES",
    "TERMINAL_TELEGRAM_ADMIN_BROADCAST_RECEIPT_STATUSES",
    "TelegramAdminBroadcast",
    "TelegramAdminBroadcastAudienceType",
    "TelegramAdminBroadcastContentKind",
    "TelegramAdminBroadcastReceipt",
    "TelegramAdminBroadcastReceiptStatus",
    "TelegramAdminBroadcastStatus",
    "NON_TERMINAL_TELEGRAM_NOTIFICATION_OUTBOX_STATUSES",
    "TERMINAL_TELEGRAM_NOTIFICATION_OUTBOX_STATUSES",
    "TelegramNotificationOutbox",
    "TelegramNotificationOutboxStatus",
    "TelegramDeliveryJobRecord",
    "TelegramPublisherDispatchCommand",
    "TelegramDeliveryProviderOutcomeRecord",
    "TelegramDeliveryReconciliationEvidence",
    "TelegramDeliveryRuntimeGate",
    "TelegramDeliveryFeederState",
    "TelegramDeliveryResumeOperation",
    "TelegramScheduledOperation",
    "TelegramChannelMembershipSaga",
    # Generic Chat
    "Chat",
    "ChatMember",
    # Chat
    "Message",
    "Conversation",
    # Other
    "Notification",
    "UserFlag",
    "PushSubscription",
    "UserNotificationPreference",
    "TelegramLinkToken",
    "TelegramLinkTokenStatus",
    "AdminBroadcastMessage",
    "AdminMarketMessage",
    "TradingSetting",
    "MarketScheduleOverride",
    "MarketScheduleOverrideType",
    "MarketRuntimeState",
    "MarketChannelNoticeReceipt",
    "UploadBatch",
    "UploadBatchMessageKind",
    "UploadBatchStatus",
    "UploadCaptionPolicy",
    "UploadMediaType",
    "UploadRoomKind",
    "UploadSession",
    "UploadSessionStatus",
    # Sync
    "ChangeLog",
    "SyncBlock",
    "SyncApplyWatermark",
    "CoinIntelligenceMarketOutbox",
    "CoinIntelligenceInferenceAudit",
    "CoinIntelligenceInferenceOutcome",
]
