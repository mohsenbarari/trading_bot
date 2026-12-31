"""Shared settlement normalization and Persian presentation labels."""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from core.enums import SettlementType


def settlement_type_value(value: Any, *, default: SettlementType = SettlementType.CASH) -> str:
    raw_value = getattr(value, "value", value)
    normalized = str(raw_value or "").strip().lower()
    if normalized == SettlementType.DAY_AFTER_TOMORROW.value:
        return SettlementType.DAY_AFTER_TOMORROW.value
    if normalized == SettlementType.TOMORROW.value:
        return SettlementType.TOMORROW.value
    if normalized == SettlementType.CASH.value:
        return SettlementType.CASH.value
    return default.value


def normalize_settlement_type(value: Any) -> SettlementType:
    return SettlementType(settlement_type_value(value))


def settlement_type_to_market_term(value: Any) -> str:
    settlement = settlement_type_value(value)
    if settlement == SettlementType.DAY_AFTER_TOMORROW.value:
        return "DAY_AFTER_TOMORROW"
    if settlement == SettlementType.TOMORROW.value:
        return "TOMORROW"
    return "CASH"


def offer_settlement_label(value: Any) -> str:
    settlement = settlement_type_value(value)
    if settlement == SettlementType.DAY_AFTER_TOMORROW.value:
        return "پس‌فردا ⚠️"
    if settlement == SettlementType.TOMORROW.value:
        return "فردا 📆"
    return "نقد حاضر ☀️"


def trade_settlement_label(value: Any) -> str:
    settlement = settlement_type_value(value)
    if settlement == SettlementType.DAY_AFTER_TOMORROW.value:
        return "پس‌فردایی"
    if settlement == SettlementType.TOMORROW.value:
        return "فردایی"
    return "نقد حاضر"


def trade_settlement_emoji(value: Any) -> str:
    """Return the compact visual cue used on Telegram trade settlement rows."""
    settlement = settlement_type_value(value)
    if settlement == SettlementType.DAY_AFTER_TOMORROW.value:
        return "⚠️"
    if settlement == SettlementType.TOMORROW.value:
        return "📆"
    return "☀️"


def trade_settlement_message_line(value: Any) -> str:
    return f"{trade_settlement_emoji(value)} تسویه: {trade_settlement_label(value)}"


def offer_draft_prefix(offer_type: Any, settlement_type: Any) -> str:
    raw_offer_type = getattr(offer_type, "value", offer_type)
    trade_label = "خ" if str(raw_offer_type or "buy").strip().lower() == "buy" else "ف"
    settlement = settlement_type_value(settlement_type)
    if settlement == SettlementType.DAY_AFTER_TOMORROW.value:
        return f"{trade_label} پس"
    if settlement == SettlementType.TOMORROW.value:
        return f"{trade_label} ف"
    return f"{trade_label} نقد"


def build_offer_draft_text(
    *,
    offer_type: Any,
    settlement_type: Any,
    commodity_name: Any,
    quantity: Any,
    price: Any,
    is_wholesale: bool = True,
    lot_sizes: Iterable[Any] | None = None,
    notes: Any = None,
) -> str:
    """Build compact text accepted by the shared offer parser, without publishing it."""
    normalized_commodity_name = str(commodity_name or "").strip()
    parts = [
        offer_draft_prefix(offer_type, settlement_type),
        normalized_commodity_name,
        str(int(quantity)),
        "عدد",
        str(int(price)),
    ]
    from core.pack_commodities import is_pack_commodity_name

    if not is_wholesale and lot_sizes:
        parts.extend(str(int(item)) for item in lot_sizes)
    elif is_wholesale and int(quantity) > 1 and not is_pack_commodity_name(normalized_commodity_name):
        parts.append("یکجا")

    draft = " ".join(part for part in parts if part)
    normalized_notes = str(notes or "").strip()
    if normalized_notes:
        draft += f": {normalized_notes}"
    return draft


def build_offer_summary_text(
    *,
    offer_type: Any,
    settlement_type: Any,
    commodity_name: Any,
    quantity: Any,
    price: Any,
) -> str:
    raw_offer_type = getattr(offer_type, "value", offer_type)
    normalized_offer_type = str(raw_offer_type or "buy").strip().lower()
    trade_emoji = "🟢" if normalized_offer_type == "buy" else "🔴"
    trade_label = "خرید" if normalized_offer_type == "buy" else "فروش"
    normalized_commodity_name = str(commodity_name or "نامشخص").strip() or "نامشخص"
    try:
        formatted_price = f"{int(price or 0):,}"
    except (TypeError, ValueError):
        formatted_price = str(price or 0)
    return (
        f"{trade_emoji}{trade_label} {normalized_commodity_name} {quantity} عدد "
        f"{offer_settlement_label(settlement_type)} {formatted_price}"
    )
