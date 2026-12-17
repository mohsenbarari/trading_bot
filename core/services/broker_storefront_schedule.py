"""Storefront trading schedule, cash cutoff and Jalali settlement calendar.

Pure, deterministic runtime helpers shared by the customer storefront and the
broker console.  All runtime evaluators use ``getattr`` defaults so lightweight
test/mock objects that predate the schedule columns keep working fail-safe.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import re

from core.market_intelligence.v33_brain.clock_calendar import (
    TEHRAN_TZ,
    gregorian_to_jalali,
)
from core.registration_identity import normalize_persian_numerals
from core.utils import utc_now


WEEKDAY_TOKENS: tuple[str, ...] = (
    "sat",
    "sun",
    "mon",
    "tue",
    "wed",
    "thu",
    "fri",
)
WEEKDAY_LABELS_FA: dict[str, str] = {
    "sat": "شنبه",
    "sun": "یکشنبه",
    "mon": "دوشنبه",
    "tue": "سه‌شنبه",
    "wed": "چهارشنبه",
    "thu": "پنج‌شنبه",
    "fri": "جمعه",
}
PERSIAN_WEEKDAY_NAMES: frozenset[str] = frozenset(WEEKDAY_LABELS_FA.values())
PYTHON_WEEKDAY_TO_TOKEN: dict[int, str] = {
    5: "sat",
    6: "sun",
    0: "mon",
    1: "tue",
    2: "wed",
    3: "thu",
    4: "fri",
}
DEFAULT_TRADING_DAYS = "sat,sun,mon,tue,wed,thu"
DEFAULT_SETTLEMENT_TYPE = "cash"
VALID_SETTLEMENT_TYPES: frozenset[str] = frozenset({"cash", "tomorrow", "day_after"})

_HHMM_PATTERN = re.compile(r"^(\d{1,2}):(\d{2})$")
_JALALI_DATE_PATTERN = re.compile(r"^(\d{4})[/-](\d{2})[/-](\d{2})$")

_FAILED_STATUS_LABELS = {
    "storefront_inactive": "این وب‌اپ غیرفعال است.",
    "manual_closed": "معاملات به صورت دستی بسته شده است.",
    "outside_trading_days": "امروز در روزهای مجاز معامله قرار ندارد.",
}


def _error(code: str, detail: str):
    from core.services.broker_storefront_service import BrokerStorefrontError

    return BrokerStorefrontError(code=code, detail=detail, status_code=400)


def _to_tehran(now: datetime | None) -> datetime:
    if now is None:
        now = utc_now()
    elif now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(TEHRAN_TZ)


def _weekday_token_for_date(value: date) -> str:
    return PYTHON_WEEKDAY_TO_TOKEN[value.weekday()]


def _weekday_label_for_date(value: date) -> str:
    return WEEKDAY_LABELS_FA[_weekday_token_for_date(value)]


def _jalali_string(value: date) -> str:
    jy, jm, jd = gregorian_to_jalali(value.year, value.month, value.day)
    return f"{jy:04d}/{jm:02d}/{jd:02d}"


def normalize_trading_days(raw_value: object) -> str:
    """Validate and canonicalize trading weekdays into Sat->Fri order."""

    if isinstance(raw_value, (list, tuple, set, frozenset)):
        raw_tokens = [str(item) for item in raw_value]
    elif isinstance(raw_value, str):
        raw_tokens = raw_value.split(",")
    else:
        raise _error("invalid_trading_days", "روزهای مجاز معامله نامعتبر است.")

    selected: set[str] = set()
    for raw_token in raw_tokens:
        token = str(raw_token).strip().lower()
        if not token:
            continue
        if token not in WEEKDAY_TOKENS:
            raise _error("invalid_trading_days", "روزهای مجاز معامله نامعتبر است.")
        selected.add(token)
    if not selected:
        raise _error(
            "invalid_trading_days",
            "حداقل یک روز مجاز معامله باید انتخاب شود.",
        )
    return ",".join(token for token in WEEKDAY_TOKENS if token in selected)


def normalize_hhmm_time(
    raw_value: object,
    *,
    field_label: str,
    allow_none: bool = True,
) -> str | None:
    """Normalize a Persian-digit HH:MM clock value or return None."""

    if raw_value is None:
        if allow_none:
            return None
        raise _error("invalid_time_format", f"مقدار «{field_label}» الزامی است.")
    if isinstance(raw_value, bool) or not isinstance(raw_value, str):
        raise _error("invalid_time_format", f"مقدار «{field_label}» نامعتبر است.")
    cleaned = normalize_persian_numerals(raw_value.strip())
    if not cleaned:
        if allow_none:
            return None
        raise _error("invalid_time_format", f"مقدار «{field_label}» الزامی است.")

    match = _HHMM_PATTERN.fullmatch(cleaned)
    if match is None:
        raise _error(
            "invalid_time_format",
            f"مقدار «{field_label}» باید در قالب HH:MM باشد.",
        )
    hour = int(match.group(1))
    minute = int(match.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise _error(
            "invalid_time_format",
            f"مقدار «{field_label}» باید ساعت معتبر بین ۰۰:۰۰ تا ۲۳:۵۹ باشد.",
        )
    return f"{hour:02d}:{minute:02d}"


def validate_trading_hours(
    open_time: str | None,
    close_time: str | None,
    *,
    schedule_enabled: bool,
) -> None:
    if not schedule_enabled:
        return
    if not open_time or not close_time:
        raise _error(
            "invalid_trading_hours",
            "در صورت فعال بودن زمان‌بندی، ساعت شروع و پایان معاملات الزامی است.",
        )
    if open_time >= close_time:
        raise _error(
            "invalid_trading_hours",
            "ساعت شروع معاملات باید قبل از ساعت پایان باشد.",
        )


def normalize_persian_weekday_override(
    raw_value: object,
    *,
    field_label: str,
) -> str | None:
    if raw_value is None:
        return None
    if isinstance(raw_value, bool) or not isinstance(raw_value, str):
        raise _error("invalid_weekday_override", f"مقدار «{field_label}» نامعتبر است.")
    cleaned = raw_value.replace("ي", "ی").replace("ك", "ک").strip()
    if not cleaned:
        return None
    if cleaned not in PERSIAN_WEEKDAY_NAMES:
        raise _error(
            "invalid_weekday_override",
            f"مقدار «{field_label}» باید نام یک روز هفته فارسی معتبر باشد.",
        )
    return cleaned


def normalize_jalali_date_override(
    raw_value: object,
    *,
    field_label: str,
) -> str | None:
    if raw_value is None:
        return None
    if isinstance(raw_value, bool) or not isinstance(raw_value, str):
        raise _error("invalid_date_override", f"مقدار «{field_label}» نامعتبر است.")
    if "<" in raw_value or ">" in raw_value:
        raise _error(
            "invalid_date_override",
            f"مقدار «{field_label}» شامل کاراکتر غیرمجاز است.",
        )
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_value):
        raise _error(
            "invalid_date_override",
            f"مقدار «{field_label}» شامل کاراکتر غیرمجاز است.",
        )
    cleaned = normalize_persian_numerals(raw_value.strip())
    if not cleaned:
        return None
    match = _JALALI_DATE_PATTERN.fullmatch(cleaned)
    if match is None:
        raise _error(
            "invalid_date_override",
            f"مقدار «{field_label}» باید در قالب YYYY/MM/DD باشد.",
        )
    year, month, day = (int(part) for part in match.groups())
    if not (1300 <= year <= 1500 and 1 <= month <= 12 and 1 <= day <= 31):
        raise _error("invalid_date_override", f"تاریخ «{field_label}» معتبر نیست.")
    return f"{year:04d}/{month:02d}/{day:02d}"


def normalize_settlement_type(raw_value: object) -> str:
    raw = getattr(raw_value, "value", raw_value)
    normalized = str(raw).strip().lower() if isinstance(raw, str) else ""
    if normalized not in VALID_SETTLEMENT_TYPES:
        raise _error("invalid_settlement_type", "نوع تسویه نامعتبر است.")
    return normalized



# ----------------------------------------------------------- runtime checks


def _parse_trading_day_tokens(raw_value: object) -> list[str]:
    if isinstance(raw_value, (list, tuple, set, frozenset)):
        tokens = [str(item).strip().lower() for item in raw_value]
    elif isinstance(raw_value, str):
        tokens = [part.strip().lower() for part in raw_value.split(",")]
    else:
        tokens = []
    selected = {token for token in tokens if token in WEEKDAY_TOKENS}
    if not selected:
        selected = set(DEFAULT_TRADING_DAYS.split(","))
    return [token for token in WEEKDAY_TOKENS if token in selected]


def _normalize_runtime_time(raw_value: object) -> str | None:
    if not isinstance(raw_value, str):
        return None
    cleaned = normalize_persian_numerals(raw_value.strip())
    match = _HHMM_PATTERN.fullmatch(cleaned)
    if match is None:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return f"{hour:02d}:{minute:02d}"


def evaluate_storefront_trading_status(
    storefront,
    now: datetime | None = None,
) -> dict:
    now_local = _to_tehran(now)
    manual_is_open = bool(getattr(storefront, "is_trading_open", False))
    schedule_enabled = bool(getattr(storefront, "trading_schedule_enabled", False))
    trading_days = _parse_trading_day_tokens(
        getattr(storefront, "trading_days", DEFAULT_TRADING_DAYS)
    )
    trading_open_time = getattr(storefront, "trading_open_time", None)
    trading_close_time = getattr(storefront, "trading_close_time", None)

    is_open = False
    reason_code: str | None = None
    reason_label_fa: str

    if not bool(getattr(storefront, "is_active", True)):
        reason_code = "storefront_inactive"
        reason_label_fa = _FAILED_STATUS_LABELS[reason_code]
    elif not manual_is_open:
        reason_code = "manual_closed"
        reason_label_fa = _FAILED_STATUS_LABELS[reason_code]
    elif schedule_enabled:
        today_token = PYTHON_WEEKDAY_TO_TOKEN[now_local.weekday()]
        if today_token not in trading_days:
            reason_code = "outside_trading_days"
            reason_label_fa = _FAILED_STATUS_LABELS[reason_code]
        else:
            open_norm = _normalize_runtime_time(trading_open_time)
            close_norm = _normalize_runtime_time(trading_close_time)
            current_hhmm = now_local.strftime("%H:%M")
            if (
                open_norm is not None
                and close_norm is not None
                and not (open_norm <= current_hhmm < close_norm)
            ):
                reason_code = "outside_trading_hours"
                reason_label_fa = (
                    f"معاملات فقط در بازه {open_norm} تا {close_norm} باز است."
                )
            else:
                is_open = True
                reason_label_fa = "معاملات باز است."
    else:
        is_open = True
        reason_label_fa = "معاملات باز است."

    if is_open:
        reason_code = None

    return {
        "is_open": is_open,
        "manual_is_open": manual_is_open,
        "schedule_enabled": schedule_enabled,
        "trading_days": trading_days,
        "trading_open_time": trading_open_time,
        "trading_close_time": trading_close_time,
        "reason_code": reason_code,
        "reason_label_fa": reason_label_fa,
    }


def is_cash_settlement_visible(
    storefront,
    now: datetime | None = None,
) -> bool:
    raw_cutoff = getattr(storefront, "cash_cutoff_time", None)
    if raw_cutoff is None:
        return True
    cutoff = _normalize_runtime_time(raw_cutoff)
    if cutoff is None:
        return True
    now_local = _to_tehran(now)
    return now_local.strftime("%H:%M") < cutoff


def next_iran_trading_day(value: date) -> date:
    candidate = value + timedelta(days=1)
    while candidate.weekday() == 4:  # Friday
        candidate += timedelta(days=1)
    return candidate



def _format_settlement_date(value: date) -> dict:
    weekday = _weekday_label_for_date(value)
    jalali_date = _jalali_string(value)
    return {"weekday": weekday, "jalali_date": jalali_date}


def build_settlement_calendar(
    storefront,
    now: datetime | None = None,
) -> dict:
    today_local = _to_tehran(now).date()
    t_date = next_iran_trading_day(today_local)
    d_date = next_iran_trading_day(t_date)

    suggested_tomorrow_base = _format_settlement_date(t_date)
    suggested_day_after_base = _format_settlement_date(d_date)
    suggested_tomorrow = {
        **suggested_tomorrow_base,
        "label": (
            f"فردا — {suggested_tomorrow_base['weekday']} "
            f"{suggested_tomorrow_base['jalali_date']}"
        ),
    }
    suggested_day_after = {
        **suggested_day_after_base,
        "label": (
            f"پس‌فردا — {suggested_day_after_base['weekday']} "
            f"{suggested_day_after_base['jalali_date']}"
        ),
    }

    tomorrow_weekday_override = getattr(
        storefront, "tomorrow_weekday_override", None
    )
    tomorrow_date_override = getattr(storefront, "tomorrow_date_override", None)
    day_after_weekday_override = getattr(
        storefront, "day_after_weekday_override", None
    )
    day_after_date_override = getattr(storefront, "day_after_date_override", None)

    eff_tomorrow_wd = tomorrow_weekday_override or suggested_tomorrow["weekday"]
    eff_tomorrow_date = tomorrow_date_override or suggested_tomorrow["jalali_date"]
    effective_tomorrow = {
        "weekday": eff_tomorrow_wd,
        "jalali_date": eff_tomorrow_date,
        "label": f"فردا — {eff_tomorrow_wd} {eff_tomorrow_date}",
    }
    eff_day_after_wd = day_after_weekday_override or suggested_day_after["weekday"]
    eff_day_after_date = day_after_date_override or suggested_day_after["jalali_date"]
    effective_day_after = {
        "weekday": eff_day_after_wd,
        "jalali_date": eff_day_after_date,
        "label": f"پس‌فردا — {eff_day_after_wd} {eff_day_after_date}",
    }

    return {
        "cash_visible": is_cash_settlement_visible(storefront, now=now),
        "cash_cutoff_time": getattr(storefront, "cash_cutoff_time", None),
        "suggested_tomorrow": suggested_tomorrow,
        "suggested_day_after": suggested_day_after,
        "effective_tomorrow": effective_tomorrow,
        "effective_day_after": effective_day_after,
        "overrides": {
            "tomorrow_weekday": tomorrow_weekday_override,
            "tomorrow_date": tomorrow_date_override,
            "day_after_weekday": day_after_weekday_override,
            "day_after_date": day_after_date_override,
        },
    }


def _clean_message(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned or None


def resolve_customer_messages(
    storefront,
    customer=None,
    *,
    now: datetime | None = None,
) -> dict:
    customer_header = (
        getattr(customer, "custom_market_header_message", None)
        if customer is not None
        else None
    )
    customer_notice = (
        getattr(customer, "custom_entry_notice_message", None)
        if customer is not None
        else None
    )
    header_clean = _clean_message(
        customer_header or getattr(storefront, "market_header_message", None)
    )
    notice_clean = _clean_message(
        customer_notice or getattr(storefront, "entry_notice_message", None)
    )

    calendar = build_settlement_calendar(storefront, now=now)
    hash_payload = json.dumps(
        {
            "tomorrow": calendar["effective_tomorrow"],
            "day_after": calendar["effective_day_after"],
            "cash_cutoff_time": calendar["cash_cutoff_time"],
            "notice": notice_clean,
        },
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    notice_version_hash = hashlib.sha256(hash_payload.encode("utf-8")).hexdigest()[:16]

    return {
        "market_header_message": header_clean,
        "entry_notice": {
            "message": notice_clean,
            "tomorrow": calendar["effective_tomorrow"],
            "day_after": calendar["effective_day_after"],
            "cash_cutoff_time": calendar["cash_cutoff_time"],
            "cash_visible": calendar["cash_visible"],
            "notice_version_hash": notice_version_hash,
        },
    }


__all__ = [
    "DEFAULT_SETTLEMENT_TYPE",
    "DEFAULT_TRADING_DAYS",
    "PERSIAN_WEEKDAY_NAMES",
    "PYTHON_WEEKDAY_TO_TOKEN",
    "VALID_SETTLEMENT_TYPES",
    "WEEKDAY_LABELS_FA",
    "WEEKDAY_TOKENS",
    "build_settlement_calendar",
    "evaluate_storefront_trading_status",
    "is_cash_settlement_visible",
    "next_iran_trading_day",
    "normalize_hhmm_time",
    "normalize_jalali_date_override",
    "normalize_persian_weekday_override",
    "normalize_settlement_type",
    "normalize_trading_days",
    "resolve_customer_messages",
    "validate_trading_hours",
]

