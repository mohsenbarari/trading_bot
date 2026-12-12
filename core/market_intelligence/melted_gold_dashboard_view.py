"""Stage 6 melted-gold forecast center (tab 2 of the gold intelligence page).

Every live number in this view belongs to the reference market **کاغذ فردا**
(``PAPER_NORMAL / TOMORROW``) of the private channel and is expressed in
**Toman per mesghal 750**.  ``private_gold_intelligence`` is the only live
forecast; ``private_gold_research`` is an offline research backtest and is
rendered last inside a collapsed ``<details>`` element.

The module is stdlib-only (``jdatetime`` is an optional accelerator) and renders
strict, dependency-free HTML with inline CSS/JS so it satisfies the dashboard
CSP (``default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'``).
"""

from __future__ import annotations

import html
import math
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from core.market_intelligence.private_gold_research_display import (
    BUBBLE_TRANSITION_LABELS,
    BUBBLE_ZONE_LABELS,
)

try:  # pragma: no cover - optional runtime dependency
    import jdatetime  # type: ignore[import-not-found]
except Exception:  # noqa: BLE001 - the view must import without jdatetime
    jdatetime = None  # type: ignore[assignment]


__all__ = [
    "MELTED_GOLD_VIEW_CSS",
    "MELTED_GOLD_VIEW_JS",
    "render_melted_gold_forecast_center",
]


TEHRAN = ZoneInfo("Asia/Tehran")
NO_DATA = "—"
FA_TRANSLATION = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
DECIMAL_SEPARATOR = "٫"
PERCENT_SIGN = "٪"
REFERENCE_MARKET_FA = "کاغذ فردا"

LIVE_STATUSES = {"OK", "STALE"}

HORIZONS: tuple[tuple[str, str, int], ...] = (
    ("15m", "۱۵ دقیقهٔ آینده", 15),
    ("2h", "۲ ساعت آینده", 120),
    ("1d", "۲۴ ساعت آینده", 1440),
    ("7d", "۷ روز آینده", 10080),
)
HORIZON_TITLES = {key: title for key, title, _ in HORIZONS}
HORIZON_MINUTES = {key: minutes for key, _, minutes in HORIZONS}

DRIVER_NOWCAST_TITLE = "ارزش منصفانهٔ همین لحظه"

CONFIDENCE_FA = {
    "HIGH": "بالا",
    "MEDIUM": "متوسط",
    "LOW": "پایین",
    "EXPERIMENTAL_7D": "آزمایشی",
}

DIRECTION_FA = {
    "UP": ("up", "▲", "صعودی"),
    "DOWN": ("down", "▼", "نزولی"),
}
FLAT_DIRECTION = ("flat", "◆", "بدون تغییر محسوس")

PULSE_EXPLAIN_FA = {
    "CALM": "رفتار کانال عادی است و نشانهٔ هماهنگی غیرعادی دیده نمی‌شود.",
    "BULLISH_PULSE": (
        "نشانه‌های خرید هماهنگ یا خریدهای درشت در کانال دیده می‌شود؛ "
        "احتمال فشار رو به بالا."
    ),
    "BEARISH_PULSE": (
        "نشانه‌های فروش هماهنگ در کانال دیده می‌شود؛ احتمال فشار رو به پایین."
    ),
    "SPOOF_RISK": (
        "قیمت کانال بدون حرکت اونس و دلار جهش کرده و هم‌زمان سفارش‌های مشکوک "
        "دیده می‌شود؛ احتمال تلهٔ قیمتی."
    ),
    "ROTATION_ALERT": (
        "الگوی علامت‌دهی کانال نسبت به سه هفتهٔ اخیر تغییر کرده است؛ "
        "مدل در حال تطبیق است."
    ),
}
PULSE_EXPLAIN_DEFAULT_FA = "وضعیت نبض کانال نامشخص است."

RESEARCH_HORIZONS: tuple[tuple[str, str], ...] = (
    ("15m", "۱۵ دقیقه"),
    ("2h", "۲ ساعت"),
    ("24h", "۲۴ ساعت"),
    ("7d", "۷ روز"),
)
RESEARCH_LANES_FA: tuple[tuple[str, str], ...] = (
    ("market", "مسیر بازار"),
    ("news", "مسیر خبر و تحلیل"),
    ("combined", "مسیر ترکیبی"),
)
RESEARCH_STATUS_FA = {
    "NO_NEWS_SUPPLIED": "آرشیو خبری در دسترس نیست",
    "NEWS_MODEL_NOT_VALIDATED": "شواهد آزمون ناکافی",
    "NEWS_EVIDENCE_UNAVAILABLE": "شواهد خبری اخیر ناکافی",
    "NEWS_INSUFFICIENT_HISTORY": "سابقهٔ خبری ناکافی",
    "NEWS_INPUT_REJECTED": "ورودی خبری نامعتبر",
    "INSUFFICIENT_COVERAGE": "پوشش آزمون ناکافی",
    "ABSTAIN_INSUFFICIENT_PAIRED_SUPPORT": "شواهد مشترک بازار و خبر ناکافی",
}
RESEARCH_STATUS_DEFAULT_FA = "دادهٔ کافی در دسترس نیست"

JALALI_MONTHS_FA = (
    "فروردین",
    "اردیبهشت",
    "خرداد",
    "تیر",
    "مرداد",
    "شهریور",
    "مهر",
    "آبان",
    "آذر",
    "دی",
    "بهمن",
    "اسفند",
)
WEEKDAYS_FA = ("شنبه", "یکشنبه", "دوشنبه", "سه‌شنبه", "چهارشنبه", "پنجشنبه", "جمعه")


# ---------------------------------------------------------------------------
# Safe reads and Persian formatting
# ---------------------------------------------------------------------------


def _mapping(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _num(value: object) -> float | None:
    """Return a finite float, rejecting bools, NaN, infinities and non-numbers."""

    if isinstance(value, bool):
        return None
    if not isinstance(value, (int, float)):
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(numeric):
        return None
    return numeric


def _fa_digits(text: str) -> str:
    return text.translate(FA_TRANSLATION)


def _fa_number(value: float, *, decimals: int = 0) -> str:
    return _fa_digits(f"{value:,.{decimals}f}")


def _fa_integer(value: object) -> str:
    numeric = _num(value)
    if numeric is None:
        return NO_DATA
    return _fa_number(float(round(numeric)))


def _toman_round(value: float) -> int:
    """Round a Toman amount to the nearest 1,000."""

    return int(round(value / 1000.0)) * 1000


def _toman_text(value: object) -> str:
    numeric = _num(value)
    if numeric is None:
        return NO_DATA
    return _fa_number(float(_toman_round(numeric)))


def _toman_exact(value: object) -> str:
    numeric = _num(value)
    if numeric is None:
        return NO_DATA
    return _fa_number(float(round(numeric)))


def _signed_text(value: float, *, decimals: int = 0) -> str:
    body = _fa_number(abs(value), decimals=decimals)
    if decimals == 0:
        body = body.replace(".", DECIMAL_SEPARATOR)
    if value > 0:
        return "+" + body
    if value < 0:
        return "-" + body
    return body


def _signed_toman(value: object) -> str:
    """Signed rounded Toman wrapped in ``<bdi>`` so the sign stays LTR."""

    numeric = _num(value)
    if numeric is None:
        return f'<bdi dir="ltr">{NO_DATA}</bdi>'
    return f'<bdi dir="ltr">{_signed_text(float(_toman_round(numeric)))}</bdi>'


def _signed_toman_plain(value: object) -> str:
    numeric = _num(value)
    if numeric is None:
        return NO_DATA
    return _signed_text(float(_toman_round(numeric)))


def _pct_text(delta: float, base: float) -> str:
    pct = delta / base * 100.0
    body = _fa_number(abs(pct), decimals=2).replace(".", DECIMAL_SEPARATOR)
    if pct > 0:
        return "+" + body + PERCENT_SIGN
    if pct < 0:
        return "-" + body + PERCENT_SIGN
    return body + PERCENT_SIGN


def _signed_pct(delta: object, base: object) -> str:
    numeric = _num(delta)
    reference = _num(base)
    if numeric is None or reference is None or reference == 0:
        return NO_DATA
    return _pct_text(numeric, reference)


def _bps_to_toman(bps: object, reference_price: object) -> float | None:
    numeric = _num(bps)
    reference = _num(reference_price)
    if numeric is None or reference is None:
        return None
    return numeric / 10_000.0 * reference


def _escape(value: object) -> str:
    return html.escape(str(value if value is not None else ""))


# ---------------------------------------------------------------------------
# Tehran / Jalali time helpers
# ---------------------------------------------------------------------------


def _parse_utc(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _tehran(moment: datetime) -> datetime:
    return moment.astimezone(TEHRAN)


def _tehran_clock(moment: datetime) -> str:
    local = _tehran(moment)
    return _fa_digits(f"{local.hour:02d}:{local.minute:02d}")


def _gregorian_to_jalali(year: int, month: int, day: int) -> tuple[int, int, int]:
    """Local Gregorian -> Jalali conversion used when ``jdatetime`` is absent."""

    gregorian_month_days = (31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
    jalali_month_days = (31, 31, 31, 31, 31, 31, 30, 30, 30, 30, 30, 29)
    gy = year - 1600
    gm = month - 1
    gd = day - 1
    g_day_no = 365 * gy + (gy + 3) // 4 - (gy + 99) // 100 + (gy + 399) // 400
    for index in range(gm):
        g_day_no += gregorian_month_days[index]
    if gm > 1 and ((year % 4 == 0 and year % 100 != 0) or year % 400 == 0):
        g_day_no += 1
    g_day_no += gd
    j_day_no = g_day_no - 79
    j_np = j_day_no // 12053
    j_day_no %= 12053
    jy = 979 + 33 * j_np + 4 * (j_day_no // 1461)
    j_day_no %= 1461
    if j_day_no >= 366:
        jy += (j_day_no - 1) // 365
        j_day_no = (j_day_no - 1) % 365
    jm = 11
    for index in range(11):
        if j_day_no < jalali_month_days[index]:
            jm = index
            break
        j_day_no -= jalali_month_days[index]
    return jy, jm + 1, j_day_no + 1


def _jalali_parts(moment: datetime) -> tuple[int, int, int]:
    local_date: date = _tehran(moment).date()
    if jdatetime is not None:  # pragma: no branch - optional accelerator
        try:
            converted = jdatetime.date.fromgregorian(date=local_date)
            return int(converted.year), int(converted.month), int(converted.day)
        except Exception:  # noqa: BLE001 - fall back to the local converter
            pass
    return _gregorian_to_jalali(local_date.year, local_date.month, local_date.day)


def _weekday_fa(moment: datetime) -> str:
    # Saturday is the first day of the Persian week.
    return WEEKDAYS_FA[(_tehran(moment).weekday() + 2) % 7]


def _jalali_day_month_text(moment: datetime) -> str:
    _year, month, day = _jalali_parts(moment)
    return _fa_digits(f"{day} {JALALI_MONTHS_FA[month - 1]}")


def _jalali_datetime_text(moment: datetime) -> str:
    year, month, day = _jalali_parts(moment)
    local = _tehran(moment)
    return _fa_digits(f"{year:04d}/{month:02d}/{day:02d} {local.hour:02d}:{local.minute:02d}")


def _target_text(key: str, minutes: int, base: datetime | None) -> str:
    if base is None:
        return NO_DATA
    target = base + timedelta(minutes=minutes)
    clock = _tehran_clock(target)
    if key == "7d":
        return f"تا {_weekday_fa(target)} {_jalali_day_month_text(target)}"
    if key == "1d":
        return f"تا فردا حدود ساعت {clock}"
    today = _tehran(base).date()
    tomorrow = _tehran(target).date()
    prefix = "فردا " if tomorrow != today else ""
    return f"تا {prefix}حدود ساعت {clock}"


# ---------------------------------------------------------------------------
# Shared layout pieces
# ---------------------------------------------------------------------------


def _intel_valid(intel: object) -> bool:
    if not isinstance(intel, dict):
        return False
    return str(intel.get("status") or "").strip().upper() in LIVE_STATUSES


def _research_valid(research: object) -> bool:
    return isinstance(research, dict) and isinstance(research.get("horizons"), dict)


def _base_moment(intel: dict[str, Any]) -> datetime | None:
    return _parse_utc(intel.get("generated_at_utc")) or _parse_utc(intel.get("bar_end_utc"))


def _reference_price(fair: dict[str, Any]) -> float | None:
    channel = _num(fair.get("channel_price_toman"))
    if channel is not None:
        return channel
    return _num(fair.get("nowcast_fair_price_toman"))


def _bubble_step(has_live: bool) -> str:
    """The research-study badge follows the six live sections when they exist."""

    return "۷" if has_live else "۱"


def _research_step(has_live: bool, has_bubble: bool) -> str:
    """Number the offline study after every section that is actually rendered."""

    if has_live and has_bubble:
        return "۸"
    if has_live:
        return "۷"
    return "۲" if has_bubble else "۱"


def _nav_items(
    has_live: bool, has_research: bool, has_bubble: bool = False
) -> tuple[tuple[str, str, str], ...]:
    items: list[tuple[str, str, str]] = []
    if has_live:
        items.extend(
            (
                ("mg-now", "۱", "قیمت الان"),
                ("mg-forecast", "۲", "پیش‌بینی ۴ بازه"),
                ("mg-drivers", "۳", "چرا؟ عوامل مؤثر"),
                ("mg-submarkets", "۴", "زیربازارها"),
                ("mg-pulse", "۵", "نبض کانال"),
                ("mg-trust", "۶", "اعتبار مدل"),
            )
        )
    if has_bubble:
        items.append(("mg-bubble", _bubble_step(has_live), "پژوهش حباب"))
    if has_research:
        items.append(
            (
                "private-gold-research",
                _research_step(has_live, has_bubble),
                "آزمون سه‌مسیره",
            )
        )
    return tuple(items)


def _render_nav(has_live: bool, has_research: bool, charts_path: str, *, has_bubble: bool = False) -> str:
    links = "".join(
        f'<a href="#{anchor}" data-mg-jump="{anchor}"><b>{number}</b>{_escape(text)}</a>'
        for anchor, number, text in _nav_items(has_live, has_research, has_bubble)
    )
    return (
        '<nav class="mg-nav" aria-label="بخش‌های مرکز پیش‌بینی آب‌شده">'
        f"{links}"
        '<a class="mg-nav-chart" data-workspace-tab="charts"'
        f' href="{_escape(charts_path)}">نمودار زندهٔ آب‌شده ↗</a>'
        "</nav>"
    )


def _render_header_status(intel: dict[str, Any] | None) -> str:
    if intel is None:
        return '<span class="mg-chip mg-chip-stale">مدل زنده فعلاً خروجی ندارد</span>'
    status = str(intel.get("status") or "").strip().upper()
    if status == "OK":
        chip = '<span class="mg-chip mg-chip-live">● زنده</span>'
    else:
        chip = '<span class="mg-chip mg-chip-stale">● تأخیر در دادهٔ کانال</span>'
    base = _base_moment(intel)
    updated = (
        f'<span class="mg-chip">به‌روزرسانی: ساعت {_tehran_clock(base)} تهران</span>'
        if base is not None
        else '<span class="mg-chip">به‌روزرسانی: ساعت — تهران</span>'
    )
    calibration = _mapping(intel.get("calibration"))
    cal_status = str(calibration.get("status") or "").strip().upper()
    cal_tone = "ok" if cal_status == "CALIBRATED" else "warn"
    cal_label = str(calibration.get("label_fa") or "").strip() or "در حال انباشت نمونه"
    return (
        chip
        + updated
        + f'<span class="mg-chip mg-chip-{cal_tone}">'
        f"خودتنظیمی مدل: {_escape(cal_label)}</span>"
    )


def _render_header(
    intel: dict[str, Any] | None, has_research: bool, charts_path: str, *, has_bubble: bool = False
) -> str:
    return (
        '<header class="mg-header">'
        '<span class="mg-kicker">مرکز پیش‌بینی طلای آب‌شده</span>'
        '<h2 id="mg-title">پیش‌بینی قیمت آب‌شده · کاغذ فردا</h2>'
        '<p class="mg-subtitle">همهٔ قیمت‌ها به تومان برای هر مثقال ۷۵۰ و مربوط به بازار '
        "مرجع «کاغذ فردا» در کانال خصوصی آب‌شده است.</p>"
        f'<div class="mg-status">{_render_header_status(intel)}</div>'
        f"{_render_nav(intel is not None, has_research, charts_path, has_bubble=has_bubble)}"
        "</header>"
    )


def _render_section_head(step: str, title: str, help_text: str) -> str:
    return (
        '<div class="mg-section-head">'
        f'<span class="mg-step">{step}</span>'
        f"<div><h3>{_escape(title)}</h3><p>{_escape(help_text)}</p></div>"
        "</div>"
    )


# ---------------------------------------------------------------------------
# Section 1 — price now
# ---------------------------------------------------------------------------


def _abs_pct_text(delta: float, base: float) -> str:
    pct = delta / base * 100.0
    return _fa_number(abs(pct), decimals=2).replace(".", DECIMAL_SEPARATOR) + PERCENT_SIGN


def _render_now_section(
    fair: dict[str, Any], *, observed_reference: bool = False, observed_bubble: object = None
) -> str:
    channel = _num(fair.get("channel_price_toman"))
    nowcast = _num(fair.get("nowcast_fair_price_toman"))
    parity = _num(fair.get("parity_price_toman"))
    xau = _num(fair.get("xau_eff_usd"))
    fx = _num(fair.get("fx_eff_toman"))

    parity_hint = ""
    if xau is not None or fx is not None:
        xau_text = (
            NO_DATA
            if xau is None
            else _fa_number(xau, decimals=2).replace(".", DECIMAL_SEPARATOR)
        )
        fx_text = NO_DATA if fx is None else _toman_exact(fx)
        parity_hint = (
            f"<small>اونس {xau_text} دلار · دلار هرات {fx_text} تومان</small>"
        )

    parity_title = "مبنای ارزش‌گذاری مدل قیمت" if observed_reference else "قیمت برابری جهانی (اونس × دلار هرات)"
    cards = (
        '<div class="mg-now-grid">'
        '<article class="mg-stat mg-stat-primary">'
        f"<span>آخرین قیمت کانال · {_escape(REFERENCE_MARKET_FA)}</span>"
        f"<strong>{_toman_exact(channel)}<small>تومان</small></strong>"
        "</article>"
        '<article class="mg-stat">'
        "<span>ارزش منصفانهٔ مدل در همین لحظه</span>"
        f"<strong>{_toman_text(nowcast)}<small>تومان</small></strong>"
        "</article>"
        '<article class="mg-stat">'
        f"<span>{parity_title}</span>"
        f"<strong>{_toman_text(parity)}<small>تومان</small></strong>"
        f"{parity_hint}"
        "</article>"
        "</div>"
    )

    verdict = ""
    mispricing = _num(fair.get("mispricing_vs_nowcast_toman"))
    mispricing_bps = _num(fair.get("mispricing_vs_nowcast_bps"))
    if mispricing is not None:
        if mispricing_bps is not None and abs(mispricing_bps) < 10:
            tone = "fair"
            headline = (
                "قیمت کانال در محدودهٔ ارزش منصفانه است "
                f"(اختلاف {_fa_number(float(abs(_toman_round(mispricing))))} تومان)."
            )
        elif mispricing > 0:
            tone = "expensive"
            pct = _abs_pct_text(mispricing, nowcast) if nowcast else NO_DATA
            headline = (
                f"قیمت کانال {_fa_number(float(_toman_round(mispricing)))} تومان "
                f"({pct}) بالاتر از ارزش منصفانه است."
            )
        else:
            tone = "cheap"
            pct = _abs_pct_text(mispricing, nowcast) if nowcast else NO_DATA
            headline = (
                f"قیمت کانال {_fa_number(float(abs(_toman_round(mispricing))))} تومان "
                f"({pct}) پایین‌تر از ارزش منصفانه است."
            )
        basis = _num(fair.get("observed_basis_toman"))
        basis_line = ""
        if basis is not None and parity and not observed_reference:
            direction = "بالاتر" if basis > 0 else "پایین‌تر"
            basis_line = (
                "<span>"
                f"مظنهٔ کانال {_fa_number(float(abs(_toman_round(basis))))} تومان "
                f"({_abs_pct_text(basis, parity)}) {direction} از قیمت برابری جهانی "
                "است.</span>"
            )
        verdict = (
            f'<div class="mg-verdict mg-tone-{tone}">'
            f"<strong>{headline}</strong>{basis_line}</div>"
        )

    strip = _render_observed_bubble(observed_bubble, as_section=False) if observed_bubble else ""
    return (
        '<section id="mg-now" class="mg-section">'
        + _render_section_head(
            "۱",
            "قیمت الان",
            "آخرین قیمت کانال در کنار ارزش منصفانهٔ مدل و قیمت برابری جهانی",
        )
        + cards
        + verdict
        + strip
        + "</section>"
    )


# ---------------------------------------------------------------------------
# Section 2 — four-horizon forecast
# ---------------------------------------------------------------------------


MIN_RELIABLE_SAMPLES = 30


def _reliability_cell(calibration: dict[str, Any], key: str) -> tuple[str, str]:
    """Return ``(css class, html body)`` for the live directional accuracy."""

    summary = _mapping(_mapping(calibration.get("horizons")).get(key))
    matured = _num(summary.get("matured_samples"))
    accuracy = _num(summary.get("live_directional_accuracy"))
    pending = _num(summary.get("pending_samples"))
    if matured is not None and matured > 0 and accuracy is not None:
        if matured < MIN_RELIABLE_SAMPLES:
            body = (
                f"{_fa_number(float(round(accuracy * 100)))}٪"
                f" <small>(فقط {_fa_number(float(round(matured)))} نمونه؛ هنوز قابل اتکا نیست)</small>"
            )
            return "none", body
        if accuracy >= 0.60:
            css = "good"
        elif accuracy >= 0.50:
            css = "mid"
        else:
            css = "weak"
        body = (
            f"{_fa_number(float(round(accuracy * 100)))}٪"
            f" <small>({_fa_number(float(round(matured)))} نمونهٔ سررسیده)</small>"
        )
        return css, body
    body = "در انتظار اولین سررسید"
    if pending is not None:
        body += f" <small>({_fa_number(float(round(pending)))} پیش‌بینی ثبت شده)</small>"
    return "none", body


def _mae_text(calibration: dict[str, Any], key: str, reference: float | None) -> str:
    summary = _mapping(_mapping(calibration.get("horizons")).get(key))
    toman = _bps_to_toman(summary.get("live_mae_bps"), reference)
    if toman is None:
        return NO_DATA
    return f"≈ {_fa_number(float(_toman_round(toman)))} تومان"


def _render_forecast_card(
    key: str,
    *,
    block: dict[str, Any],
    channel_price: float | None,
    base: datetime | None,
    calibration: dict[str, Any],
    reference: float | None,
) -> str:
    title = HORIZON_TITLES[key]
    direction = str(block.get("direction") or "").strip().upper()
    tone, glyph, direction_label = DIRECTION_FA.get(direction, FLAT_DIRECTION)
    target = _num(block.get("pred_target_price_toman"))
    target_text = _target_text(key, HORIZON_MINUTES[key], base)

    if target is not None and channel_price is not None:
        delta = target - channel_price
        pct_html = f'<bdi dir="ltr">{_signed_pct(delta, channel_price)}</bdi>'
        delta_html = (
            f'<div class="mg-fc-delta">{_signed_toman(delta)} تومان '
            f"<small>({pct_html})</small> نسبت به قیمت فعلی کانال</div>"
        )
    else:
        delta_html = (
            f'<div class="mg-fc-delta"><bdi dir="ltr">{NO_DATA}</bdi>'
            " نسبت به قیمت فعلی کانال</div>"
        )

    confidence = CONFIDENCE_FA.get(
        str(block.get("confidence_tier") or "").strip().upper(), NO_DATA
    )
    quality_css, quality_html = _reliability_cell(calibration, key)
    mae_html = _mae_text(calibration, key, reference)

    warnings: list[str] = []
    if quality_css == "weak":
        warnings.append(
            "در عمل جهت این بازه کمتر از نیمی از موارد درست بوده است؛ "
            "به جهت آن تکیه نکنید و عدد را با احتیاط ببینید."
        )
    if str(block.get("confidence_tier") or "").strip().upper() == "EXPERIMENTAL_7D":
        warnings.append(
            "این بازه آزمایشی است و هنوز با دادهٔ واقعی اعتبارسنجی نشده است."
        )
    warn_html = (
        f'<p class="mg-fc-warn">{" ".join(warnings)}</p>' if warnings else ""
    )

    return (
        f'<article class="mg-fc mg-tone-{tone}" data-horizon="{_escape(key)}">'
        f'<header><span class="mg-fc-h">{_escape(title)}</span>'
        f'<span class="mg-fc-t">{_escape(target_text)}</span></header>'
        f'<div class="mg-fc-dir"><i aria-hidden="true">{glyph}</i>'
        f"{_escape(direction_label)}</div>"
        f'<strong class="mg-fc-price">{_toman_text(target)}<small>تومان</small></strong>'
        f"{delta_html}"
        '<dl class="mg-fc-meta">'
        f"<div><dt>سطح اطمینان مدل</dt><dd>{_escape(confidence)}</dd></div>"
        "<div><dt>دقت جهت در عمل</dt>"
        f'<dd class="mg-q-{quality_css}">{quality_html}</dd></div>'
        f"<div><dt>میانگین خطای واقعی</dt><dd>{mae_html}</dd></div>"
        "</dl>"
        f"{warn_html}"
        f'<a class="mg-fc-why" href="#mg-drivers-{_escape(key)}"'
        f' data-mg-jump="mg-drivers-{_escape(key)}">'
        "چرا؟ عوامل این پیش‌بینی ↓</a>"
        "</article>"
    )


def _render_forecast_section(
    intel: dict[str, Any],
    *,
    fair: dict[str, Any],
    channel_price: float | None,
    base: datetime | None,
    reference: float | None,
) -> str:
    horizons = _mapping(intel.get("horizons"))
    calibration = _mapping(intel.get("calibration"))
    cards = [
        _render_forecast_card(
            key,
            block=block,
            channel_price=channel_price,
            base=base,
            calibration=calibration,
            reference=reference,
        )
        for key, _title, _minutes in HORIZONS
        for block in (_mapping(horizons.get(key)),)
        if block
    ]
    return (
        '<section id="mg-forecast" class="mg-section">'
        + _render_section_head(
            "۲",
            "پیش‌بینی ۴ بازه",
            "قیمت پیش‌بینی‌شدهٔ کاغذ فردا برای هر بازه، تغییر نسبت به قیمت فعلی کانال "
            "و میزان قابل‌اتکا بودن آن",
        )
        + (f'<div class="mg-forecast-grid">{"".join(cards)}</div>' if cards else "")
        + "</section>"
    )


# ---------------------------------------------------------------------------
# Section 3 — drivers
# ---------------------------------------------------------------------------


def _driver_impact(driver: dict[str, Any], reference: float | None) -> float | None:
    impact = _num(driver.get("impact_toman"))
    if impact is not None:
        return impact
    return _bps_to_toman(driver.get("impact_bps"), reference)


def _render_driver_column(
    anchor: str,
    title: str,
    drivers: object,
    *,
    reference: float | None,
) -> str:
    rows = [driver for driver in drivers if isinstance(driver, dict)][:4] if isinstance(
        drivers, list
    ) else []
    header = f'<h4>{_escape(title)}</h4>'
    if not rows:
        return (
            f'<article class="mg-drv-col" id="{_escape(anchor)}">{header}'
            '<p class="mg-empty">عاملی گزارش نشده است.</p></article>'
        )
    impacts = [_driver_impact(row, reference) for row in rows]
    biggest = max(
        (abs(impact) for impact in impacts if impact is not None), default=0.0
    )
    blocks: list[str] = []
    for driver, impact in zip(rows, impacts):
        direction = str(driver.get("direction") or "").strip().upper()
        tone = "up" if direction == "UP" else "down" if direction == "DOWN" else "flat"
        if impact is None or biggest <= 0:
            width = 6
        else:
            width = int(round(abs(impact) / biggest * 100))
            width = max(6, min(100, width))
        family = str(driver.get("family_label_fa") or "").strip()
        family_html = f"<small>{_escape(family)}</small>" if family else ""
        label = str(driver.get("label_fa") or "").strip() or NO_DATA
        blocks.append(
            f'<div class="mg-drv mg-drv-{tone}">'
            '<div class="mg-drv-label">'
            f"<b>{_escape(label)}</b>{family_html}</div>"
            f'<div class="mg-drv-bar" aria-hidden="true"><span style="width:{width}%"></span></div>'
            f"<em>{_signed_toman(impact)} تومان</em>"
            "</div>"
        )
    return (
        f'<article class="mg-drv-col" id="{_escape(anchor)}">{header}'
        f'{"".join(blocks)}</article>'
    )


def _render_drivers_section(intel: dict[str, Any], *, reference: float | None) -> str:
    fair = _mapping(intel.get("fair_value"))
    horizons = _mapping(intel.get("horizons"))
    columns = [
        _render_driver_column(
            "mg-drivers-now",
            DRIVER_NOWCAST_TITLE,
            fair.get("top_drivers"),
            reference=reference,
        )
    ]
    for key, title, _minutes in HORIZONS:
        block = _mapping(horizons.get(key))
        if not block:
            continue
        columns.append(
            _render_driver_column(
                f"mg-drivers-{key}",
                title,
                block.get("top_drivers"),
                reference=reference,
            )
        )
    return (
        '<section id="mg-drivers" class="mg-section">'
        + _render_section_head(
            "۳",
            "چرا؟ عوامل مؤثر",
            "سهم هر عامل در پیش‌بینی به تومان؛ سبز قیمت را بالا می‌برد و قرمز پایین می‌آورد.",
        )
        + f'<div class="mg-drivers-grid">{"".join(columns)}</div>'
        + "</section>"
    )


# ---------------------------------------------------------------------------
# Section 4 — submarkets
# ---------------------------------------------------------------------------


def _status_pill(diff: float | None, fair_price: float | None, *, has_observed: bool) -> str:
    if not has_observed:
        return '<span class="mg-pill mg-pill-none">بدون مظنه</span>'
    if diff is None or fair_price is None:
        return '<span class="mg-pill mg-pill-none">—</span>'
    threshold = max(100_000.0, 0.001 * abs(fair_price))
    if abs(diff) <= threshold:
        return '<span class="mg-pill mg-pill-fair">منصفانه</span>'
    if diff > 0:
        return (
            '<span class="mg-pill mg-pill-expensive">گران‌تر از منصفانه</span>'
        )
    return '<span class="mg-pill mg-pill-cheap">ارزان‌تر از منصفانه</span>'


def _render_submarkets_section(fair: dict[str, Any], intel: dict[str, Any]) -> str:
    channel = _num(fair.get("channel_price_toman"))
    nowcast = _num(fair.get("nowcast_fair_price_toman"))
    reference_diff = (
        None if (channel is None or nowcast is None) else channel - nowcast
    )
    rows = [
        '<tr class="mg-row-ref">'
        f"<td>{_escape(REFERENCE_MARKET_FA)} <small>بازار مرجع</small></td>"
        f"<td>{_toman_exact(channel)}</td>"
        f"<td>{_toman_text(nowcast)}</td>"
        f"<td>{_signed_toman(reference_diff)}</td>"
        f"<td>{_status_pill(reference_diff, nowcast, has_observed=channel is not None)}</td>"
        "<td>—</td>"
        "</tr>"
    ]

    for key, raw in _mapping(intel.get("submarket_fair_values")).items():
        block = _mapping(raw)
        if not block:
            continue
        label = str(block.get("label_fa") or key).strip()
        observed = _num(block.get("latest_observed_price_toman"))
        fair_price = _num(block.get("fair_price_toman"))
        deviation = _num(block.get("deviation_toman"))
        if deviation is None and observed is not None and fair_price is not None:
            deviation = observed - fair_price
        band = _num(block.get("ingress_quarantine_band_toman"))
        observed_text = "بدون مظنهٔ تازه" if observed is None else _toman_exact(observed)
        band_text = "—" if band is None else f"± {_toman_text(band)}"
        rows.append(
            "<tr>"
            f"<td>{_escape(label)}</td>"
            f"<td>{observed_text}</td>"
            f"<td>{_toman_text(fair_price)}</td>"
            f"<td>{_signed_toman(deviation)}</td>"
            f"<td>{_status_pill(deviation, fair_price, has_observed=observed is not None)}</td>"
            f"<td>{band_text}</td>"
            "</tr>"
        )

    table = (
        '<div class="mg-table-wrap"><table class="mg-table">'
        "<thead><tr>"
        "<th>بازار</th><th>آخرین قیمت کانال</th><th>ارزش منصفانهٔ مدل</th>"
        "<th>اختلاف</th><th>وضعیت</th><th>سپر قیمت اشتباه</th>"
        "</tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table></div>"
    )
    note = (
        '<p class="mg-note">سپر قیمت اشتباه: اگر قیمتی بیش از این مقدار با ارزش '
        "منصفانه فاصله داشته باشد، به‌عنوان احتمال خطای تایپی (مثل اختلاف "
        "یک‌میلیونی) قرنطینه و بررسی می‌شود.</p>"
    )
    return (
        '<section id="mg-submarkets" class="mg-section">'
        + _render_section_head(
            "۴",
            "زیربازارها",
            "قیمت هر زیربازار کانال در برابر ارزش منصفانهٔ مدل",
        )
        + table
        + note
        + "</section>"
    )


# ---------------------------------------------------------------------------
# Section 5 — channel pulse
# ---------------------------------------------------------------------------


def _count_text(value: object) -> str:
    numeric = _num(value)
    if numeric is None:
        return NO_DATA
    return f"{_fa_number(float(round(numeric)))} مورد"


def _signed_percent_point(value: object) -> str:
    numeric = _num(value)
    if numeric is None:
        return NO_DATA
    return _signed_text(numeric * 100.0, decimals=0) + PERCENT_SIGN


def _unsigned_percent_point(value: object) -> str:
    numeric = _num(value)
    if numeric is None:
        return NO_DATA
    return _fa_number(float(round(numeric * 100.0))) + PERCENT_SIGN


def _ratio_text(value: object) -> str:
    numeric = _num(value)
    if numeric is None:
        return NO_DATA
    return _fa_number(numeric, decimals=2).replace(".", DECIMAL_SEPARATOR) + " از ۱"


def _pulse_metric(label: str, value: str, hint: str) -> str:
    return (
        '<div class="mg-metric">'
        f"<span>{_escape(label)}</span>"
        f"<strong>{value}</strong>"
        f"<small>{_escape(hint)}</small>"
        "</div>"
    )


def _render_pulse_section(pulse: dict[str, Any], *, reference: float | None) -> str:
    alert = str(pulse.get("alert_level") or "").strip().upper()
    pulse_class = alert.lower() or "calm"
    label = str(pulse.get("label_fa") or "").strip() or "وضعیت نبض کانال نامشخص است"
    explain = PULSE_EXPLAIN_FA.get(alert, PULSE_EXPLAIN_DEFAULT_FA)
    banner = (
        f'<div class="mg-pulse-banner mg-pulse-{_escape(pulse_class)}">'
        f"<strong>{_escape(label)}</strong>"
        f"<span>{_escape(explain)}</span>"
        "</div>"
    )

    ignition = _bps_to_toman(pulse.get("unexplained_channel_ignition_15m_bps"), reference)
    pulse_2d = _bps_to_toman(pulse.get("adaptive_pulse_2d_15m_bps"), reference)
    pulse_7d = _bps_to_toman(pulse.get("adaptive_pulse_7d_15m_bps"), reference)
    if pulse_2d is None and pulse_7d is None:
        pulse_text = NO_DATA
    else:
        pulse_text = (
            f"{_signed_toman_plain(pulse_2d)} / {_signed_toman_plain(pulse_7d)} تومان"
        )

    metrics = (
        _pulse_metric(
            "خرید درشت نقد حاضر",
            _count_text(pulse.get("whale_physical_today_buy_lot3_60m")),
            "سفارش‌های ۳ واحدی · ۶۰ دقیقهٔ اخیر",
        )
        + _pulse_metric(
            "فروش درشت کاغذ معمولی",
            _count_text(pulse.get("contrarian_normal_sell_lot3_15m")),
            "سفارش‌های ۳ واحدی · ۱۵ دقیقهٔ اخیر",
        )
        + _pulse_metric(
            "فروش شنا ۲ و ۳ واحدی",
            _count_text(pulse.get("swim_sell_lot23_count_15m")),
            "۱۵ دقیقهٔ اخیر",
        )
        + _pulse_metric(
            "توازن خرید و فروش درشت",
            _signed_percent_point(pulse.get("lot3_buy_minus_sell_15m")),
            "مثبت = غلبهٔ خرید · ۱۵ دقیقه",
        )
        + _pulse_metric(
            "سهم قیمت‌های غیررُند",
            _unsigned_percent_point(pulse.get("odd_10k_ending_share_15m")),
            "از نشانه‌های احتمالی علامت‌دهی · ۱۵ دقیقه",
        )
        + _pulse_metric(
            "جهش بی‌دلیل کانال",
            f"≈ {_signed_toman_plain(ignition)} تومان",
            "حرکت کانال بدون حرکت اونس و هرات · ۱۵ دقیقه",
        )
        + _pulse_metric(
            "قدرت پالس کوتاه‌مدت / میان‌مدت",
            pulse_text,
            "الگوی ۲ روز اخیر / ۷ روز اخیر",
        )
        + _pulse_metric(
            "تغییر الگوی علامت‌دهی",
            _ratio_text(pulse.get("adaptive_regime_churn_2d_vs_21d")),
            "بالاتر از ۰٫۸۵ یعنی الگوی کانال عوض شده است",
        )
    )

    return (
        '<section id="mg-pulse" class="mg-section">'
        + _render_section_head(
            "۵",
            "نبض کانال",
            "نشانه‌های هماهنگی، خرید و فروش درشت و جهش‌های غیرعادی در کانال",
        )
        + banner
        + f'<div class="mg-metric-grid">{metrics}</div>'
        + "</section>"
    )


# ---------------------------------------------------------------------------
# Section 6 — model trust
# ---------------------------------------------------------------------------

TRUST_ROWS: tuple[tuple[str, str], ...] = (
    ("nowcast", "ارزش منصفانهٔ لحظه‌ای"),
    ("15m", HORIZON_TITLES["15m"]),
    ("2h", HORIZON_TITLES["2h"]),
    ("1d", HORIZON_TITLES["1d"]),
    ("7d", HORIZON_TITLES["7d"]),
)


def _accuracy_text(summary: dict[str, Any]) -> str:
    accuracy = _num(summary.get("live_directional_accuracy"))
    if accuracy is None:
        return NO_DATA
    return _fa_number(float(round(accuracy * 100))) + PERCENT_SIGN


def _render_trust_section(intel: dict[str, Any], *, reference: float | None) -> str:
    calibration = _mapping(intel.get("calibration"))
    horizons = _mapping(calibration.get("horizons"))
    rows: list[str] = []
    for key, label in TRUST_ROWS:
        summary = _mapping(horizons.get(key))
        if not summary:
            continue
        bias = _bps_to_toman(summary.get("applied_bias_bps"), reference)
        bias_html = f"{_signed_toman(bias)} تومان" if bias is not None else NO_DATA
        rows.append(
            "<tr>"
            f"<td>{_escape(label)}</td>"
            f"<td>{_fa_integer(summary.get('matured_samples'))}</td>"
            f"<td>{_fa_integer(summary.get('pending_samples'))}</td>"
            f"<td>{_accuracy_text(summary)}</td>"
            f"<td>{_mae_text(calibration, key, reference)}</td>"
            f"<td>{bias_html}</td>"
            "</tr>"
        )
    if rows:
        body = (
            '<div class="mg-table-wrap"><table class="mg-table">'
            "<thead><tr>"
            "<th>بازه</th><th>پیش‌بینی‌های سررسیده</th><th>در انتظار سررسید</th>"
            "<th>دقت جهت</th><th>میانگین خطای واقعی</th><th>اصلاح خودکار فعلی</th>"
            "</tr></thead>"
            f"<tbody>{''.join(rows)}</tbody></table></div>"
        )
    else:
        body = '<p class="mg-empty">هنوز نمونه‌ای برای سنجش ثبت نشده است.</p>'
    return (
        '<section id="mg-trust" class="mg-section">'
        + _render_section_head(
            "۶",
            "اعتبار مدل",
            "مدل هر پیش‌بینی را پس از رسیدن موعدش با قیمت واقعی مقایسه و خطای "
            "تکراری را خودکار اصلاح می‌کند.",
        )
        + body
        + "</section>"
    )


# ---------------------------------------------------------------------------
# Section 7 — offline research backtest
# ---------------------------------------------------------------------------


def _research_lane_cell(lane: object) -> str:
    block = _mapping(lane)
    price = _num(block.get("price_toman"))
    if price is not None:
        status = str(block.get("status") or "").strip().upper()
        if status == "MARKET_FALLBACK":
            note = "جایگزین بازار"
        elif block.get("persistence"):
            note = "مبنای قیمت ثابت"
        else:
            note = "خروجی مدل"
        return (
            f"<td><strong>{_fa_number(float(round(price)))}</strong>"
            f"<small>{_escape(note)}</small></td>"
        )
    status = str(block.get("status") or "").strip().upper()
    message = RESEARCH_STATUS_FA.get(status, RESEARCH_STATUS_DEFAULT_FA)
    return f'<td><span class="mg-muted">{_escape(message)}</span></td>'


def _research_result_cell(block: dict[str, Any]) -> str:
    model = _num(block.get("model_mae_toman"))
    baseline = _num(block.get("baseline_mae_toman"))
    if model is None or baseline is None:
        return f"<td>{NO_DATA}</td>"
    if model <= 0.995 * baseline:
        pill = '<span class="mg-pill mg-pill-cheap">بهتر از فرض «بدون تغییر»</span>'
    else:
        pill = (
            '<span class="mg-pill mg-pill-none">'
            "مزیتی نسبت به فرض «بدون تغییر» ندارد</span>"
        )
    windows = _fa_integer(block.get("nonoverlapping_windows"))
    detail = (
        f"<small>خطای مدل {_fa_number(float(_toman_round(model)))} · "
        f"بدون تغییر {_fa_number(float(_toman_round(baseline)))} تومان · "
        f"{windows} پنجره</small>"
    )
    return f"<td>{pill}{detail}</td>"


def _research_factors(horizons: dict[str, Any]) -> str:
    rows: list[str] = []
    for key, label in RESEARCH_HORIZONS:
        factors = _mapping(horizons.get(key)).get("factors")
        if not isinstance(factors, list) or not factors:
            continue
        pills: list[str] = []
        for factor in factors[:3]:
            factor_map = _mapping(factor)
            if not factor_map:
                continue
            text = str(factor_map.get("label") or "").strip()
            if not text:
                continue
            positive = factor_map.get("positive_on_holdout") is True
            css = "cheap" if positive else "none"
            verdict = "مثبت در آزمون" if positive else "شواهد ناکافی"
            pills.append(
                f'<span class="mg-pill mg-pill-{css}">{_escape(text)} · '
                f"{_escape(verdict)}</span>"
            )
        if pills:
            rows.append(f"<div><b>{_escape(label)}</b>{''.join(pills)}</div>")
    if not rows:
        return ""
    return f'<div class="mg-research-factors">{"".join(rows)}</div>'


def _render_research_section(research: dict[str, Any], *, step: str = "۷") -> str:
    horizons = _mapping(research.get("horizons"))
    rows: list[str] = []
    for key, label in RESEARCH_HORIZONS:
        block = _mapping(horizons.get(key))
        if not block:
            continue
        lanes = _mapping(block.get("lanes"))
        cells = "".join(
            _research_lane_cell(lanes.get(lane)) for lane, _label in RESEARCH_LANES_FA
        )
        rows.append(
            f"<tr><td>{_escape(label)}</td>{cells}"
            f"{_research_result_cell(block)}</tr>"
        )
    if rows:
        table = (
            '<div class="mg-table-wrap"><table class="mg-table">'
            "<thead><tr><th>بازه</th>"
            + "".join(f"<th>{_escape(label)}</th>" for _lane, label in RESEARCH_LANES_FA)
            + "<th>نتیجهٔ آزمون</th></tr></thead>"
            f"<tbody>{''.join(rows)}</tbody></table></div>"
        )
    else:
        table = '<p class="mg-empty">دادهٔ کافی در دسترس نیست.</p>'
    as_of = _parse_utc(research.get("as_of_utc"))
    as_of_text = _jalali_datetime_text(as_of) if as_of is not None else NO_DATA
    note = (
        '<p class="mg-note">'
        f"آخرین اجرای آزمون از مبدأ {as_of_text} تهران. برای تصمیم‌گیری از "
        "«پیش‌بینی ۴ بازه» در بالا استفاده کنید.</p>"
    )
    return (
        '<section id="private-gold-research" class="mg-section mg-research">'
        '<details class="mg-details" data-mg-details="research">'
        '<summary><span class="mg-step">' + _escape(step) + "</span><div>"
        "<h3>آزمون پژوهشی سه‌مسیره · بازار، خبر، ترکیبی</h3>"
        "<p>نتیجهٔ بازپخش تاریخی مدل پژوهشی جدید؛ این بخش پیش‌بینی زنده نیست.</p>"
        '</div><span class="mg-badge">پژوهشی</span></summary>'
        f"{note}{table}{_research_factors(horizons)}"
        "</details>"
        "</section>"
    )


def _bubble_pp(value: object) -> str:
    number = _num(value)
    return _fa_number(number / 100, decimals=3) if number is not None else NO_DATA


def _bubble_probability(value: object) -> str:
    number = _num(value)
    return f"{_fa_number(100 * number, decimals=1)}{PERCENT_SIGN}" if number is not None else NO_DATA


def _render_observed_bubble(value: object, *, as_section: bool = True) -> str:
    """Render the observed paper-tomorrow bubble as a strip or a standalone section.

    The compact strip lives inside ``#mg-now`` so the live price keeps the first
    screen; the section form is the degraded-live fallback.
    """

    from core.market_intelligence.private_gold_bubble_reference import BUBBLE_REFERENCE_POLICY

    data = _mapping(value)
    if data.get("reference_policy") != BUBBLE_REFERENCE_POLICY:
        return ""
    origin = _num(data.get("origin_epoch"))
    parity, change = _num(data.get("parity_toman")), _num(data.get("bubble_bps"))
    if origin is None or not 946_684_800 <= origin <= 4_102_444_800 or parity is None or change is None:
        return ""
    stamp = _jalali_datetime_text(datetime.fromtimestamp(origin, tz=timezone.utc))
    today = "روز" if data.get("herat_series") == "HERAT_TODAY" else "فردا"
    xau_age = _num(data.get("gold_age_seconds"))
    fx_age = _num(data.get("herat_age_seconds"))
    xau_minutes = _fa_integer(xau_age / 60) if xau_age is not None else NO_DATA
    fx_minutes = _fa_integer(fx_age / 60) if fx_age is not None else NO_DATA
    cards = (
        '<div class="mg-now-grid"><article class="mg-stat mg-stat-primary">'
        f'<span>حباب نسبت به مرجع</span><strong><bdi dir="ltr">{_bubble_pp(change)}٪</bdi></strong>'
        f'<small>{_toman_exact(data.get("bubble_toman"))} تومان</small></article>'
        '<article class="mg-stat"><span>قیمت کاغذ فردا</span>'
        f'<strong>{_toman_exact(data.get("channel_price_toman"))}<small>تومان</small></strong></article>'
        f'<article class="mg-stat"><span>ارزش برابری · با هرات {today}</span>'
        f'<strong>{_toman_exact(parity)}<small>تومان</small></strong>'
        f'<small>سن اونس {xau_minutes} دقیقه · سن هرات {fx_minutes} دقیقه</small></article></div>'
    )
    if as_section:
        return (
            '<section id="mg-observed-bubble" class="mg-section" aria-labelledby="mg-observed-bubble-title">'
            '<h3 id="mg-observed-bubble-title">حباب مشاهده‌شدهٔ کاغذ فردا</h3>'
            f'<p class="mg-note">پایان کندل {stamp}</p>'
            f"{cards}</section>"
        )
    return (
        '<div id="mg-observed-bubble" class="mg-observed-bubble-strip" '
        'aria-labelledby="mg-observed-bubble-title">'
        '<div class="mg-observed-head">'
        '<h4 id="mg-observed-bubble-title">حباب مشاهده‌شدهٔ کاغذ فردا</h4>'
        f'<span class="mg-note">پایان کندل {stamp}</span>'
        "</div>"
        f"{cards}</div>"
    )


def _render_bubble_patterns(rows: object) -> str:
    patterns = []
    for value in rows if isinstance(rows, list) else ():
        rule = _mapping(value)
        terms = rule.get("conditions")
        conditions = []
        for term in terms if isinstance(terms, list) else ():
            constraint = _mapping(term)
            caption, operator = constraint.get("label"), constraint.get("operator")
            threshold = _num(constraint.get("threshold"))
            if isinstance(caption, str) and operator in (">", "<=") and threshold is not None:
                if "(bp)" in caption:
                    caption = caption.replace("(bp)", "(واحد درصد)")
                    threshold /= 100
                    shown = _fa_number(threshold, decimals=3).replace(".", DECIMAL_SEPARATOR)
                elif "سهم" in caption and 0.0 <= threshold <= 1.0:
                    if not caption.endswith(PERCENT_SIGN) and not caption.endswith("(٪)"):
                        caption += "(٪)"
                    shown = (
                        _fa_number(threshold * 100.0, decimals=1).replace(".", DECIMAL_SEPARATOR)
                        + PERCENT_SIGN
                    )
                else:
                    shown = _fa_number(threshold, decimals=3).replace(".", DECIMAL_SEPARATOR)
                conditions.append(
                    f'{_escape(caption)} <bdi dir="ltr">{_escape(operator)} '
                    f"{_escape(shown)}</bdi>"
                )
        if not conditions:
            continue
        evidence = [
            text for flag, text in (
                ("amount_supported", "شواهد اندازه"), ("transition_supported", "شواهد احتمال گذار"),
                ("sign_supported", "شواهد علامت"), ("interval_supported", "شواهد پهنای تغییر"),
            ) if rule.get(flag)
        ]
        grade = " و ".join(evidence) or "شواهد ناکافی"
        stats = [
            grade, f'{_fa_integer(rule.get("windows"))} پنجرهٔ بدون هم‌پوشانی',
            f'تغییر میانه {_bubble_pp(rule.get("median_bps"))} واحد درصد',
        ]
        if _num(rule.get("median_absolute_bps")) is not None:
            stats.append(f'اندازهٔ میانه {_bubble_pp(rule.get("median_absolute_bps"))} واحد درصد')
        if _num(rule.get("positive_share")) is not None:
            stats.append(f'حباب مثبت در پایان {_bubble_probability(rule.get("positive_share"))}')
        patterns.append(f'<li>{" و ".join(conditions)}<small>{" · ".join(stats)}</small></li>')
    return f"<ul>{''.join(patterns)}</ul>" if patterns else '<p class="mg-empty">الگویی برای نمایش در دسترس نیست.</p>'


def _render_bubble_distribution(data: dict[str, Any], title: str) -> str:
    if not data:
        return ""
    rows = []
    metrics = _mapping(data.get("metrics"))
    for name, label in (
        ("transition", "خطای احتمال گذار"), ("sign", "خطای علامت در پایان"),
        ("interval", "خطای بازهٔ ۸۰٪ · واحد درصد"),
    ):
        scores = _mapping(metrics.get(name))
        shaped, past = _num(scores.get("shaped")), _num(scores.get("past"))
        if shaped is None or past is None:
            continue
        shown = [_bubble_pp(value) if name == "interval" else _fa_number(value, decimals=3)
                 for value in (shaped, past)]
        evidence = "کاهش خطا در آزمون" if scores.get("supported") else "شواهد ناکافی"
        rows.append(f"<tr><td>{label}</td><td>{shown[0]}</td><td>{shown[1]}</td><td>{evidence}</td></tr>")
    score_table = ""
    if rows:
        score_table = (
            '<div class="mg-table-wrap"><table class="mg-table"><thead><tr>'
            '<th scope="col">شاخص</th><th scope="col">مدل</th><th scope="col">سابقهٔ حباب</th>'
            '<th scope="col">نتیجهٔ آزمون</th></tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table></div>'
        )
    windows = _fa_integer(data.get("windows"))
    forward = _num(data.get("forward_windows"))
    extra = f" · {_fa_integer(forward)} پنجره در نمونهٔ تازه‌تر" if forward is not None else ""
    return (
        f'<h5>{title}</h5><p class="mg-note">{_fa_integer(data.get("tested"))} الگوی آزموده'
        f" · {windows} پنجرهٔ بدون هم‌پوشانی{extra}</p>"
        f"{score_table}{_render_bubble_patterns(data.get('patterns'))}"
    )


def _render_bubble_discovery(horizons: dict[str, Any], candidate_columns: object) -> str:
    sections = []
    for key, label in RESEARCH_HORIZONS:
        block = _mapping(horizons.get(key))
        discovery = _mapping(block.get("discovery"))
        if not discovery:
            continue
        brier, baseline = _num(discovery.get("full_brier")), _num(discovery.get("past_state_brier"))
        error = (
            f'<p class="mg-note">خطای احتمال در جست‌وجوی چندعاملی {_fa_number(brier, decimals=3)} '
            f'و در سابقهٔ وضعیت حباب {_fa_number(baseline, decimals=3)}.</p>'
            if brier is not None and baseline is not None else ""
        )
        count = _fa_integer(discovery.get("tested"))
        shape = _render_bubble_distribution(_mapping(discovery.get("distribution")), "علامت و دامنهٔ تغییر")
        sections.append(
            f'<details class="mg-details" data-mg-details="bubble-discovery-{key}">'
            f'<summary>{label} · {count} الگوی آزموده برای تغییر میانه</summary>{error}'
            f"{_render_bubble_patterns(discovery.get('patterns'))}{shape}</details>"
        )
    if not sections:
        return ""
    return (
        '<h4>الگوهای پیدا شده از دادهٔ بازار</h4>'
        f'<p class="mg-note">{_fa_integer(candidate_columns)} ویژگی نامزد. شرط‌ها پیش از آزمون دوره‌های بعد تعیین شدند.</p>'
        + "".join(sections)
    )


def _render_bubble_transitions(horizons: dict[str, Any], neutral_band: object) -> str:
    sections = []
    for key, label in RESEARCH_HORIZONS:
        transitions = _mapping(_mapping(horizons.get(key)).get("transitions"))
        observed = _mapping(transitions.get("observed"))
        if not observed:
            continue
        rows = []
        for zone, zone_label in BUBBLE_ZONE_LABELS.items():
            state = _mapping(observed.get(zone))
            if not state:
                continue
            rates = _mapping(state.get("rates"))
            events = "".join(
                f"<small>{text} {_bubble_probability(rates[event])}</small>"
                for event, text in BUBBLE_TRANSITION_LABELS.items()
                if (_num(rates.get(event)) or 0) > 0
            )
            window_count = _num(state.get("windows"))
            support = " · پوشش محدود" if window_count is not None and window_count < 6 else ""
            rows.append(
                f"<tr><td>{zone_label}</td><td>مثبت {_bubble_probability(state.get('positive'))}"
                f"<small>منفی {_bubble_probability(state.get('negative'))}</small></td>"
                f"<td>{events or NO_DATA}</td>"
                f"<td>{_bubble_pp(state.get('median_change_bps'))}"
                f"<small>{_bubble_pp(state.get('change_p10_bps'))} تا "
                f"{_bubble_pp(state.get('change_p90_bps'))}</small></td>"
                f"<td>{_fa_integer(state.get('rows'))} مشاهده"
                f"<small>{_fa_integer(window_count)} پنجرهٔ بدون هم‌پوشانی{support}</small></td></tr>"
            )
        scenario = _mapping(transitions.get("scenario"))
        recent = ""
        if scenario.get("state_baseline") is True:
            stamp = _parse_utc(scenario.get("as_of_utc"))
            rate_data = _mapping(scenario.get("rates"))
            outcomes = " · ".join(
                f"{text} {_bubble_probability(rate_data[event])}"
                for event, text in BUBBLE_TRANSITION_LABELS.items()
                if (_num(rate_data.get(event)) or 0) > 0
            )
            recent = (
                '<p class="mg-note">برآورد از سابقهٔ وضعیت مشابه در مبدأ '
                f"{_jalali_datetime_text(stamp) if stamp is not None else NO_DATA}"
                f" · حباب شروع {_bubble_pp(scenario.get('start_bps'))}٪"
                f" · {_fa_integer(scenario.get('windows'))} پنجرهٔ بدون هم‌پوشانی<br>"
                f"علامت در پایان · مثبت {_bubble_probability(scenario.get('positive'))}"
                f" · منفی {_bubble_probability(scenario.get('negative'))}<br>"
                f"{outcomes}<br>تغییر میانه {_bubble_pp(scenario.get('median_change_bps'))}"
                f" · بازهٔ ۸۰٪ {_bubble_pp(scenario.get('change_p10_bps'))}"
                f" تا {_bubble_pp(scenario.get('change_p90_bps'))} واحد درصد</p>"
            )
        elif scenario:
            recent = '<p class="mg-note">پوشش مستقل برای برآورد در آخرین مبدأ کافی نیست.</p>'
        full = _num(transitions.get("factor_brier"))
        baseline = _num(transitions.get("state_baseline_brier"))
        score = (
            '<p class="mg-note">خطای احتمال گذار در مدل عوامل '
            f"{_fa_number(full, decimals=3)} و در سابقهٔ وضعیت شروع {_fa_number(baseline, decimals=3)}. "
            "عدد کوچک‌تر بهتر است.</p>"
            if full is not None and baseline is not None else ""
        )
        opened = " open" if not sections else ""
        sections.append(
            f'<details class="mg-details" data-mg-details="bubble-transitions-{key}"{opened}>'
            f"<summary>گذار حباب در {label}</summary>{recent}"
            '<div class="mg-table-wrap"><table class="mg-table"><thead><tr>'
            '<th scope="col">حباب در مبدأ</th><th scope="col">علامت در پایان</th>'
            '<th scope="col">حالت‌های مشاهده‌شده</th><th scope="col">تغییر میانه و بازهٔ ۸۰٪ نمونه‌ها</th>'
            '<th scope="col">پوشش آزمون</th></tr></thead>'
            f"<tbody>{''.join(rows)}</tbody></table></div>{score}</details>"
        )
    if not sections:
        return ""
    return (
        '<h4>چه‌وقت حباب تغییر سمت می‌دهد؟</h4>'
        '<p class="mg-note">درصدها فراوانی آزمون تاریخی‌اند. '
        f"بازهٔ نزدیک برابری و حد تغییر کم، ±{_bubble_pp(neutral_band)} واحد درصد است.</p>"
        + "".join(sections)
    )


def _render_bubble_condition(factor: dict[str, Any], feature_name: str | None) -> str:
    data = _mapping(factor.get("condition"))
    zone = data.get("zone")
    if not feature_name or not isinstance(zone, str) or zone not in BUBBLE_ZONE_LABELS:
        return ""
    low, high = _mapping(data.get("low_rates")), _mapping(data.get("high_rates"))
    events = {
        "NEGATIVE": ("ENTER_POSITIVE", "MORE_NEGATIVE"),
        "NEAR_PARITY": ("ENTER_POSITIVE", "ENTER_NEGATIVE"),
        "POSITIVE": ("MORE_POSITIVE", "ENTER_NEGATIVE"),
    }
    rates = "".join(
        f"<small>{BUBBLE_TRANSITION_LABELS[event]} در چارک بالا {_bubble_probability(high[event])}"
        f" و در چارک پایین {_bubble_probability(low[event])}</small>"
        for event in events[zone] if event in high and event in low
    )
    return (
        f"<small>در نمونه‌های هم‌سطحِ «{BUBBLE_ZONE_LABELS[zone]}»، میانگین تغییر حباب برای "
        f"چارک بالای {_escape(feature_name)} {_bubble_pp(data.get('high_move'))} و برای چارک پایین "
        f"{_bubble_pp(data.get('low_move'))} واحد درصد بود.</small>{rates}"
    )


def _render_bubble_study(study: dict[str, Any], *, step: str = "۷") -> str:
    from core.market_intelligence.private_gold_live_intelligence import FEATURE_LABELS_FA

    horizons = _mapping(study.get("horizons"))
    rows = []
    for key, label in RESEARCH_HORIZONS:
        block = _mapping(horizons.get(key))
        if not block:
            continue
        available = block.get("factors")
        factors = []
        for value in available if isinstance(available, list) else ():
            factor = _mapping(value)
            label_text = factor.get("label")
            if not isinstance(label_text, str):
                continue
            supported = factor.get("supported") is True
            primary_evidence = factor.get("primary_evidence") is True
            primary_transition = factor.get("transition_evidence") is True
            tag = (
                "شواهد پایدار در آزمون" if supported else
                "شواهد در آزمون اصلی" if primary_evidence else
                "نامزد با شواهد ناکافی"
            )
            style = "cheap" if supported else "none"
            feature = factor.get("feature")
            feature_name = (
                FEATURE_LABELS_FA.get(feature) if isinstance(feature, str)
                and (primary_evidence or primary_transition) else None
            )
            sign = factor.get("direction")
            direction = {"INCREASE": "افزایش", "DECREASE": "کاهش"}.get(sign) if isinstance(sign, str) else None
            detail = (
                f"<small>{_escape(feature_name)} · جهت برآوردی {direction} حباب</small>"
                if feature_name and direction else ""
            )
            gain = _num(factor.get("gain_added_to_controls_bps"))
            error_note = (
                f"<small>{'کاهش' if gain >= 0 else 'افزایش'} خطا با افزودن عامل "
                f"{_bubble_pp(abs(gain))} واحد درصد</small>"
                if gain is not None else ""
            )
            transition_note = ""
            if factor.get("transition_gain") is not None:
                evidence = (
                    "شواهد پایدار" if factor.get("robust_transition_evidence") else
                    "شواهد در آزمون اصلی" if primary_transition else "شواهد ناکافی"
                )
                transition_note = f"<small>اثر بر احتمال گذار · {evidence}</small>"
            factors.append(
                f"<div><strong>{_escape(label_text)}</strong> "
                f'<span class="mg-pill mg-pill-{style}">{tag}</span>'
                f"{detail}{error_note}{transition_note}{_render_bubble_condition(factor, feature_name)}</div>"
            )
        factor_text = "".join(factors[:3]) or "نمونهٔ قابل مقایسه کافی نیست."
        if len(factors) > 3:
            factor_text += (
                f'<details data-mg-details="bubble-{key}"><summary>سایر عوامل</summary>'
                f"{''.join(factors[3:])}</details>"
            )
        rows.append(
            f"<tr><td>{label}</td><td>{factor_text}</td>"
            f"<td>{_fa_integer(block.get('holdout_rows'))} مشاهده"
            f"<small>{_fa_integer(block.get('windows'))} پنجرهٔ بدون هم‌پوشانی</small></td>"
            f"<td>{_bubble_pp(block.get('bubble_control_mae_bps'))}"
            f"<small>حباب ثابت {_bubble_pp(block.get('persistence_mae_bps'))}</small></td></tr>"
        )
    date = _parse_utc(study.get("as_of_utc"))
    as_of = _jalali_datetime_text(date) if date is not None else NO_DATA
    coverage = (
        f"{_fa_integer(study.get('direct_bars'))} کندل با مظنهٔ مستقیم از "
        f"{_fa_integer(study.get('price_bars'))} کندل بازار"
    )
    description = "آزمون تاریخی بر پایهٔ آفرهای کاغذ فردا و مظنه‌های مرجع اونس و هرات."
    cutoff_label = "پایان پوشش مستقیم"
    if study.get("observed_policy") is True:
        from core.market_intelligence.private_gold_bubble_reference import (
            LEGACY_BUBBLE_REFERENCE_POLICIES,
        )

        legacy_policy = study.get("reference_policy") in LEGACY_BUBBLE_REFERENCE_POLICIES
        if legacy_policy:
            description += " مرجع از آخرین مظنهٔ اونس و بزرگ‌ترِ آخرین نرخ‌های روز و فردای هرات به دست می‌آید."
            coverage += f" · هرات روز در {_fa_integer(study.get('today_bars'))} کندل"
        else:
            description += " مرجع از آخرین مظنهٔ اونس و آخرین نرخ هرات فردایی به دست می‌آید."
        cutoff_label = "آخرین کندل قابل‌سنجش"
        coverage += f" · ادامهٔ آخرین نرخ در {_fa_integer(study.get('carried_bars'))} کندل"
    return (
        '<section id="mg-bubble" class="mg-section mg-research" aria-labelledby="mg-bubble-title">'
        '<details class="mg-details" data-mg-details="bubble-research">'
        f'<summary><span class="mg-step">{_escape(step)}</span><div>'
        '<h3 id="mg-bubble-title">پژوهش عوامل و گذار حباب آب‌شده</h3>'
        "<p>نتیجهٔ بازپخش تاریخی بر پایهٔ آفر و مظنه؛ این بخش پیش‌بینی زنده نیست.</p>"
        '</div><span class="mg-badge">پژوهشی</span></summary>'
        "<h4>عوامل تغییر حباب آب‌شده</h4>"
        f'<p class="mg-note">{description}</p>'
        f'<p class="mg-note">{coverage} · {cutoff_label} {as_of}</p>'
        f"{_render_bubble_transitions(horizons, study.get('neutral_band_bps'))}"
        f"{_render_bubble_discovery(horizons, study.get('candidate_columns'))}"
        '<div class="mg-table-wrap"><table class="mg-table">'
        '<thead><tr><th scope="col">افق</th><th scope="col">شواهد عوامل</th>'
        '<th scope="col">پوشش آزمون</th><th scope="col">خطای حباب · واحد درصد</th></tr></thead>'
        f"<tbody>{''.join(rows)}</tbody></table></div>"
        "</details></section>"
    )


# ---------------------------------------------------------------------------
# Public renderer
# ---------------------------------------------------------------------------


def render_melted_gold_forecast_center(
    intel: object, research: object, *, charts_path: str = "/charts", bubble_research: object = None
) -> str:
    """Render the melted-gold forecast center, or ``""`` when nothing is usable."""

    intel_ok = _intel_valid(intel)
    research_ok = _research_valid(research)
    bubble = _mapping(bubble_research)
    has_bubble = bool(_mapping(bubble.get("horizons")))
    observed_value = _mapping(intel).get("observed_bubble")
    observed_strip = _render_observed_bubble(observed_value, as_section=False)
    observed_section = _render_observed_bubble(observed_value, as_section=True)
    if not intel_ok and not research_ok and not has_bubble and not observed_strip:
        return ""
    charts = (
        charts_path
        if isinstance(charts_path, str) and charts_path.strip()
        else "/charts"
    )

    parts: list[str] = [
        '<section id="melted-gold-center" class="mg-root" aria-labelledby="mg-title">'
    ]
    intel_map = _mapping(intel) if intel_ok else None
    parts.append(_render_header(intel_map, research_ok, charts, has_bubble=has_bubble))
    if intel_ok:
        intel_map = _mapping(intel)
        fair = _mapping(intel_map.get("fair_value"))
        reference = _reference_price(fair)
        channel = _num(fair.get("channel_price_toman"))
        base = _base_moment(intel_map)
        parts.append(
            _render_now_section(
                fair,
                observed_reference=bool(observed_strip),
                observed_bubble=intel_map.get("observed_bubble") if observed_strip else None,
            )
        )
        parts.append(
            _render_forecast_section(
                intel_map,
                fair=fair,
                channel_price=channel,
                base=base,
                reference=reference,
            )
        )
        parts.append(_render_drivers_section(intel_map, reference=reference))
        parts.append(_render_submarkets_section(fair, intel_map))
        parts.append(
            _render_pulse_section(
                _mapping(intel_map.get("syndicate_pulse")), reference=reference
            )
        )
        parts.append(_render_trust_section(intel_map, reference=reference))
    else:
        if observed_section:
            parts.append(observed_section)
        parts.append(
            '<p class="mg-notice">پیش‌بینی زندهٔ آب‌شده در این لحظه در دسترس نیست.</p>'
        )
    if has_bubble:
        parts.append(_render_bubble_study(bubble, step=_bubble_step(intel_ok)))
    if research_ok:
        research_map: dict[str, Any] = research  # type: ignore[assignment]
        parts.append(
            _render_research_section(
                research_map, step=_research_step(intel_ok, has_bubble)
            )
        )
    parts.append("</section>")
    return "".join(parts)


MELTED_GOLD_VIEW_JS = """
(function () {
  "use strict";
  if (window.__mgViewBooted) return;
  window.__mgViewBooted = true;
  window.__mgOpenDetails = window.__mgOpenDetails || {};
  document.addEventListener("toggle", function (event) {
    var node = event.target;
    if (!(node instanceof Element) || !node.hasAttribute("data-mg-details")) return;
    window.__mgOpenDetails[node.getAttribute("data-mg-details")] = node.open;
  }, true);
  window.mgRestoreUi = function () {
    document.querySelectorAll("details[data-mg-details]").forEach(function (node) {
      var key = node.getAttribute("data-mg-details");
      if (Object.prototype.hasOwnProperty.call(window.__mgOpenDetails, key)) {
        node.open = !!window.__mgOpenDetails[key];
      }
    });
  };
  document.addEventListener("click", function (event) {
    if (!(event.target instanceof Element)) return;
    var link = event.target.closest("a[data-mg-jump]");
    if (!link) return;
    var target = document.getElementById(link.getAttribute("data-mg-jump"));
    if (!target) return;
    event.preventDefault();
    var details = target.matches("details[data-mg-details]") ? target : target.querySelector("details[data-mg-details]");
    if (details) { details.open = true; window.__mgOpenDetails[details.getAttribute("data-mg-details")] = true; }
    target.scrollIntoView({ behavior: "smooth", block: "start" });
    target.classList.add("mg-flash");
    window.setTimeout(function () { target.classList.remove("mg-flash"); }, 1200);
  });
})();
""".strip()


MELTED_GOLD_VIEW_CSS = """
/* Stage 6 — melted-gold forecast center: own visual identity, scoped to .mg-root */
.mg-root {
  --mg-bg: #15110b; --mg-bg2: #1f1810; --mg-card: rgba(255, 244, 214, 0.035);
  --mg-card-hi: rgba(255, 244, 214, 0.065); --mg-line: rgba(233, 196, 106, 0.14);
  --mg-line-hi: rgba(233, 196, 106, 0.42); --mg-gold: #e9c46a; --mg-gold-deep: #b8862b;
  --mg-text: #f7f1e3; --mg-muted: #bcae90; --mg-faint: #8c7f66;
  --mg-up: #4ade80; --mg-down: #fb7185; --mg-flat: #d6c9a8; --mg-warn: #fbbf24;
  position: relative; display: grid; gap: 18px; padding: 24px; border-radius: 26px;
  color: var(--mg-text); font-variant-numeric: tabular-nums;
  background:
    radial-gradient(110% 120% at 100% 0%, rgba(233, 196, 106, 0.13) 0%, rgba(21, 17, 11, 0) 55%),
    radial-gradient(80% 90% at 0% 100%, rgba(184, 134, 43, 0.10) 0%, rgba(21, 17, 11, 0) 60%),
    linear-gradient(180deg, var(--mg-bg2), var(--mg-bg));
  border: 1px solid var(--mg-line-hi);
  box-shadow: 0 30px 70px rgba(0, 0, 0, 0.5), inset 0 1px 0 rgba(255, 236, 190, 0.07);
}
.mg-root h2, .mg-root h3, .mg-root h4, .mg-root p { margin: 0; }
/* Neutralise the dashboard's global element rules (header/section/h2/th) inside the center. */
.mg-root header, .mg-root section { margin: 0; backdrop-filter: none; box-shadow: none; }
.mg-root header { display: block; padding: 0; background: none; border: 0; border-radius: 0; }
.mg-root .mg-header { display: grid; padding: 0 0 16px; border-bottom: 1px solid var(--mg-line); }
.mg-root .mg-fc header { display: flex; }
.mg-root h2 { display: block; }
.mg-header { display: grid; gap: 12px; padding-bottom: 16px; border-bottom: 1px solid var(--mg-line); }
.mg-kicker { font-size: 11px; letter-spacing: 0.4px; color: var(--mg-gold); font-weight: 700; }
.mg-header h2 { font-size: 24px; font-weight: 900; line-height: 1.5;
  background: linear-gradient(90deg, #fff4d6, var(--mg-gold)); -webkit-background-clip: text;
  background-clip: text; color: transparent; }
.mg-subtitle { font-size: 12.5px; line-height: 2; color: var(--mg-muted); max-width: 820px; }
.mg-status { display: flex; flex-wrap: wrap; gap: 8px; }
.mg-chip { display: inline-flex; align-items: center; gap: 6px; padding: 4px 12px; border-radius: 999px;
  font-size: 11.5px; color: var(--mg-muted); background: var(--mg-card); border: 1px solid var(--mg-line); }
.mg-chip-live { color: #86efac; border-color: rgba(74, 222, 128, 0.35); background: rgba(74, 222, 128, 0.08); }
.mg-chip-stale, .mg-chip-warn { color: #fcd34d; border-color: rgba(251, 191, 36, 0.35); background: rgba(251, 191, 36, 0.08); }
.mg-chip-ok { color: #86efac; border-color: rgba(74, 222, 128, 0.28); }
.mg-nav { display: flex; flex-wrap: wrap; gap: 8px; }
.mg-nav a { display: inline-flex; align-items: center; gap: 8px; padding: 7px 14px 7px 12px;
  border-radius: 12px; font-size: 12.5px; font-weight: 700; color: var(--mg-text); text-decoration: none;
  background: var(--mg-card); border: 1px solid var(--mg-line); transition: all 0.15s ease; }
.mg-nav a b { display: inline-grid; place-items: center; width: 22px; height: 22px; border-radius: 7px;
  font-size: 11px; color: #1b140a; background: linear-gradient(135deg, #fff1c7, var(--mg-gold)); }
.mg-nav a:hover { border-color: var(--mg-line-hi); background: var(--mg-card-hi); transform: translateY(-1px); }
.mg-nav a.mg-nav-chart { color: var(--mg-gold); border-style: dashed; }
.mg-section { display: grid; gap: 14px; padding: 18px; border-radius: 20px; scroll-margin-top: 96px;
  background: var(--mg-card); border: 1px solid var(--mg-line); transition: box-shadow 0.3s ease; }
.mg-section.mg-flash { box-shadow: 0 0 0 2px var(--mg-gold), 0 0 28px rgba(233, 196, 106, 0.35); }
.mg-section-head { display: flex; align-items: flex-start; gap: 12px; }
.mg-step { flex: none; display: inline-grid; place-items: center; width: 34px; height: 34px; border-radius: 11px;
  font-size: 15px; font-weight: 900; color: #1b140a; background: linear-gradient(135deg, #fff1c7, var(--mg-gold) 60%, var(--mg-gold-deep));
  box-shadow: 0 6px 16px rgba(233, 196, 106, 0.25); }
.mg-section-head h3, .mg-details summary h3 { font-size: 17px; font-weight: 900; color: var(--mg-text); line-height: 1.6; }
.mg-section-head p, .mg-details summary p { font-size: 12px; color: var(--mg-muted); line-height: 1.9; }
.mg-now-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; }
.mg-observed-bubble-strip { display: grid; gap: 10px; min-width: 0; padding-top: 14px;
  border-top: 1px dashed var(--mg-line); }
.mg-observed-head { display: flex; flex-wrap: wrap; justify-content: space-between;
  align-items: baseline; gap: 8px; }
.mg-observed-head h4 { font-size: 14px; font-weight: 800; color: var(--mg-gold); }
@media (max-width: 520px) {
  .mg-observed-head { justify-content: flex-start; }
  .mg-observed-bubble-strip .mg-now-grid { grid-template-columns: minmax(0, 1fr); }
}
.mg-stat { display: grid; gap: 6px; align-content: start; padding: 16px; border-radius: 16px;
  background: rgba(0, 0, 0, 0.22); border: 1px solid var(--mg-line); min-width: 0; }
.mg-stat > span { font-size: 12px; color: var(--mg-muted); }
.mg-stat strong { font-size: 26px; font-weight: 900; line-height: 1.3; color: var(--mg-text); }
.mg-stat strong small, .mg-fc-price small { font-size: 12px; font-weight: 600; color: var(--mg-muted); margin-inline-start: 6px; }
.mg-stat > small { font-size: 11.5px; color: var(--mg-faint); line-height: 1.8; }
.mg-stat-primary { border-color: var(--mg-line-hi); background: linear-gradient(160deg, rgba(233, 196, 106, 0.16), rgba(0, 0, 0, 0.2)); }
.mg-stat-primary strong { color: #fff4d6; }
.mg-verdict { display: grid; gap: 4px; padding: 14px 16px; border-radius: 14px; border: 1px solid var(--mg-line);
  border-inline-start-width: 4px; background: rgba(0, 0, 0, 0.2); }
.mg-verdict strong { font-size: 14.5px; line-height: 1.9; }
.mg-verdict span { font-size: 12.5px; color: var(--mg-muted); line-height: 1.9; }
.mg-tone-fair { border-inline-start-color: var(--mg-flat); }
.mg-tone-expensive { border-inline-start-color: var(--mg-down); }
.mg-tone-expensive strong { color: #fecdd3; }
.mg-tone-cheap { border-inline-start-color: var(--mg-up); }
.mg-tone-cheap strong { color: #bbf7d0; }
.mg-forecast-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; }
.mg-fc { display: grid; gap: 10px; align-content: start; padding: 16px; border-radius: 18px; min-width: 0;
  background: linear-gradient(180deg, rgba(255, 244, 214, 0.06), rgba(0, 0, 0, 0.22)); border: 1px solid var(--mg-line);
  border-top: 3px solid var(--mg-flat); }
.mg-fc.mg-tone-up { border-top-color: var(--mg-up); }
.mg-fc.mg-tone-down { border-top-color: var(--mg-down); }
.mg-fc header { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: baseline; gap: 6px; }
.mg-fc-h { font-size: 15px; font-weight: 900; color: var(--mg-gold); }
.mg-fc-t { font-size: 11px; color: var(--mg-faint); }
.mg-fc-dir { display: inline-flex; align-items: center; gap: 6px; justify-self: start; padding: 3px 10px;
  border-radius: 999px; font-size: 12px; font-weight: 800; background: rgba(214, 201, 168, 0.1); color: var(--mg-flat); }
.mg-tone-up .mg-fc-dir { background: rgba(74, 222, 128, 0.12); color: #86efac; }
.mg-tone-down .mg-fc-dir { background: rgba(251, 113, 133, 0.12); color: #fda4af; }
.mg-fc-dir i { font-style: normal; font-size: 10px; }
.mg-fc-price { font-size: 25px; font-weight: 900; line-height: 1.3; color: #fff4d6; }
.mg-fc-delta { font-size: 12.5px; color: var(--mg-muted); line-height: 1.9; }
.mg-tone-up .mg-fc-delta bdi { color: #86efac; font-weight: 800; }
.mg-tone-down .mg-fc-delta bdi { color: #fda4af; font-weight: 800; }
.mg-fc-meta { display: grid; gap: 6px; margin: 0; padding-top: 10px; border-top: 1px dashed var(--mg-line); }
.mg-fc-meta div { display: grid; gap: 1px; font-size: 12.5px; }
.mg-fc-meta dt { font-size: 11px; color: var(--mg-faint); }
.mg-fc-meta dd { margin: 0; font-weight: 700; color: var(--mg-text); line-height: 1.8; }
.mg-fc-meta dd small { font-weight: 500; color: var(--mg-faint); }
.mg-q-good { color: #86efac !important; }
.mg-q-mid { color: var(--mg-flat) !important; }
.mg-q-weak { color: #fda4af !important; }
.mg-q-none { color: var(--mg-faint) !important; font-weight: 500 !important; }
.mg-fc-warn { font-size: 11.5px; line-height: 1.9; color: #fcd34d; padding: 8px 10px; border-radius: 10px;
  background: rgba(251, 191, 36, 0.07); border: 1px solid rgba(251, 191, 36, 0.22); }
.mg-fc-why { justify-self: start; font-size: 12px; font-weight: 700; color: var(--mg-gold); text-decoration: none; }
.mg-fc-why:hover { text-decoration: underline; }
.mg-drivers-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(230px, 1fr)); gap: 12px; }
.mg-drv-col { display: grid; gap: 10px; align-content: start; padding: 14px; border-radius: 16px; scroll-margin-top: 96px;
  background: rgba(0, 0, 0, 0.2); border: 1px solid var(--mg-line); transition: box-shadow 0.3s ease; }
.mg-drv-col.mg-flash { box-shadow: 0 0 0 2px var(--mg-gold), 0 0 24px rgba(233, 196, 106, 0.35); }
.mg-drv-col h4 { font-size: 13.5px; font-weight: 900; color: var(--mg-gold); }
.mg-drv { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 4px 10px; align-items: center; }
.mg-drv-label { grid-column: 1 / -1; display: grid; gap: 1px; }
.mg-drv-label b { font-size: 12px; font-weight: 700; line-height: 1.7; }
.mg-drv-label small { font-size: 10.5px; color: var(--mg-faint); }
.mg-drv-bar { height: 7px; border-radius: 999px; background: rgba(255, 244, 214, 0.07); overflow: hidden; }
.mg-drv-bar span { display: block; height: 100%; border-radius: 999px; background: var(--mg-flat); }
.mg-drv-up .mg-drv-bar span { background: linear-gradient(90deg, #22c55e, var(--mg-up)); }
.mg-drv-down .mg-drv-bar span { background: linear-gradient(90deg, #e11d48, var(--mg-down)); }
.mg-drv em { font-style: normal; font-size: 12px; font-weight: 800; white-space: nowrap; }
.mg-drv-up em { color: #86efac; }
.mg-drv-down em { color: #fda4af; }
.mg-table-wrap { overflow-x: auto; border-radius: 14px; border: 1px solid var(--mg-line); }
.mg-table { width: 100%; border-collapse: collapse; font-size: 12.5px; }
.mg-table th { position: sticky; top: 0; padding: 10px 12px; text-align: right; font-size: 11.5px; font-weight: 700;
  color: var(--mg-gold); background: #241c11; border-bottom: 1px solid var(--mg-line-hi); white-space: nowrap; }
.mg-table td { padding: 10px 12px; border-bottom: 1px solid var(--mg-line); color: var(--mg-text); white-space: nowrap; }
.mg-table td small { display: block; font-size: 10.5px; color: var(--mg-faint); white-space: normal; }
.mg-table tbody tr:hover td { background: rgba(233, 196, 106, 0.05); }
.mg-row-ref td { background: rgba(233, 196, 106, 0.08); font-weight: 800; }
.mg-pill { display: inline-block; padding: 2px 10px; border-radius: 999px; font-size: 11px; font-weight: 700;
  border: 1px solid var(--mg-line); color: var(--mg-flat); background: rgba(214, 201, 168, 0.08); }
.mg-pill-expensive { color: #fda4af; border-color: rgba(251, 113, 133, 0.35); background: rgba(251, 113, 133, 0.1); }
.mg-pill-cheap { color: #86efac; border-color: rgba(74, 222, 128, 0.35); background: rgba(74, 222, 128, 0.1); }
.mg-pill-none { color: var(--mg-faint); }
.mg-note { font-size: 11.5px; line-height: 2; color: var(--mg-muted); }
.mg-empty, .mg-muted { font-size: 12px; color: var(--mg-faint); }
.mg-pulse-banner { display: grid; gap: 4px; padding: 14px 16px; border-radius: 14px; border: 1px solid var(--mg-line);
  border-inline-start-width: 4px; border-inline-start-color: var(--mg-flat); background: rgba(0, 0, 0, 0.2); }
.mg-pulse-banner strong { font-size: 14.5px; }
.mg-pulse-banner span { font-size: 12.5px; color: var(--mg-muted); line-height: 1.9; }
.mg-pulse-bullish_pulse { border-inline-start-color: var(--mg-up); }
.mg-pulse-bullish_pulse strong { color: #86efac; }
.mg-pulse-bearish_pulse { border-inline-start-color: var(--mg-down); }
.mg-pulse-bearish_pulse strong { color: #fda4af; }
.mg-pulse-spoof_risk, .mg-pulse-rotation_alert { border-inline-start-color: var(--mg-warn); }
.mg-pulse-spoof_risk strong, .mg-pulse-rotation_alert strong { color: #fcd34d; }
.mg-metric-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 10px; }
.mg-metric { display: grid; gap: 3px; padding: 12px; border-radius: 14px; background: rgba(0, 0, 0, 0.2); border: 1px solid var(--mg-line); }
.mg-metric span { font-size: 11.5px; color: var(--mg-muted); }
.mg-metric strong { font-size: 17px; font-weight: 900; }
.mg-metric small { font-size: 10.5px; color: var(--mg-faint); line-height: 1.7; }
.mg-research { padding: 0; }
.mg-details > summary { list-style: none; cursor: pointer; display: flex; align-items: flex-start; gap: 12px; padding: 18px; }
.mg-details > summary::-webkit-details-marker { display: none; }
.mg-details > summary > div { flex: 1; }
.mg-details > summary::after { content: "▾"; color: var(--mg-gold); font-size: 16px; transition: transform 0.2s ease; }
.mg-details[open] > summary::after { transform: rotate(180deg); }
.mg-details > :not(summary) { margin: 0 18px 14px; }
.mg-badge { padding: 3px 10px; border-radius: 999px; font-size: 11px; font-weight: 800; color: #fcd34d;
  border: 1px dashed rgba(251, 191, 36, 0.45); background: rgba(251, 191, 36, 0.08); }
.mg-research-factors { display: grid; gap: 8px; }
.mg-research-factors div { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; font-size: 12px; }
.mg-research-factors b { color: var(--mg-gold); min-width: 64px; }
.mg-notice { padding: 14px 16px; border-radius: 14px; font-size: 13px; color: #fcd34d;
  background: rgba(251, 191, 36, 0.07); border: 1px solid rgba(251, 191, 36, 0.25); }
@media (max-width: 1200px) {
  .mg-forecast-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .mg-metric-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@media (max-width: 760px) {
  .mg-root { padding: 14px; border-radius: 18px; }
  .mg-now-grid, .mg-forecast-grid, .mg-metric-grid { grid-template-columns: 1fr; }
  .mg-header h2 { font-size: 19px; }
  .mg-stat strong, .mg-fc-price { font-size: 22px; }
}
""".strip()
