"""Pure-stdlib read-only reader for the Phase 3 Modular Pod command room.

This module intentionally imports ONLY the Python standard library because the
operator dashboard (``apps/coin_rate_estimator/live_server.py``) runs under the
system ``python3`` interpreter, not the research ``bubble-lab-venv``. It never
imports numpy/pandas/lightgbm/torch and never imports ``pod_orchestrator`` ML
code; it only reads the JSON/SQLite artifacts the orchestrator already wrote.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import sqlite3
import time
from typing import Any, Mapping, Sequence

DEFAULT_POD_ORCHESTRATOR_DIR = Path(
    "/srv/trading-bot/market-data/research-models/pod-orchestrator"
)

HORIZON_ORDER: tuple[str, ...] = ("30m", "60m", "240m")
HORIZON_LABELS_FA: dict[str, str] = {
    "30m": "۳۰ دقیقه",
    "60m": "۱ ساعت",
    "240m": "۴ ساعت",
}
DEFAULT_ACTIVE_HORIZON = "60m"

V1_POD_ORDER: tuple[str, ...] = (
    "bubble_pod",
    "orderflow_rent_pod",
    "herat_pod",
    "structure_global_pod",
    "price_anchor_pod",
    "xau_cloud_news_pod",
)
V2_POD_ORDER: tuple[str, ...] = (
    "market_regime_pod",
    "offer_microstructure_pod",
    "regime_time_pod",
    "cross_asset_leadlag_pod",
    "bubble_pod",
    "herat_pod",
    "structure_global_pod",
    "price_anchor_pod",
    "xau_cloud_news_pod",
)
#: Backward-compatible alias (V1 order) for anything importing ``POD_ORDER``.
POD_ORDER: tuple[str, ...] = V1_POD_ORDER
V2_ONLY_POD_NAMES: tuple[str, ...] = (
    "market_regime_pod",
    "offer_microstructure_pod",
    "regime_time_pod",
    "cross_asset_leadlag_pod",
)
#: Pods of the legacy V1 layout that ``pod_bus_v2`` no longer publishes.
LEGACY_POD_NAMES: tuple[str, ...] = ("orderflow_rent_pod",)
POD_SCHEMA_V1 = "pod_bus_v1"
POD_SCHEMA_V2 = "pod_bus_v2"

POD_TITLES_FA: dict[str, str] = {
    "market_regime_pod": "پاد رژیم بازار",
    "offer_microstructure_pod": "پاد ریزساختار آفر",
    "regime_time_pod": "پاد رژیم و زمان تهران",
    "cross_asset_leadlag_pod": "پاد هم‌سویی بین‌بازاری",
    "bubble_pod": "پاد حباب",
    "orderflow_rent_pod": "پاد جریان آفر و رانت",
    "herat_pod": "پاد دلار هرات",
    "structure_global_pod": "پاد ساختار و بازار جهانی",
    "price_anchor_pod": "پاد لنگر قیمت آبشده",
    "xau_cloud_news_pod": "استراتژیست اونس کلاد (Gemini 4 Neon)",
    "global_macro_news_pod": "پاد اخبار جهانی و اونس (فاز ۴)",
    "iran_news_pod": "پاد اخبار و بازار طلای ایران (فاز ۴)",
}

GROUP_CONTEXT_FA = "زمینه‌ای"
GROUP_INTERNAL_FA = "ساختار داخلی"
GROUP_EXTERNAL_FA = "خارجی و جهانی"
GROUP_CENTRAL_FA = "مرکزی"
GROUP_RESERVED_FA = "رزرو فاز ۴"
GROUP_NEWS_FA = "اخبار و ریسک شوک (فاز ۴)"

POD_GROUP_FA: dict[str, str] = {
    "market_regime_pod": GROUP_CONTEXT_FA,
    "regime_time_pod": GROUP_CONTEXT_FA,
    "offer_microstructure_pod": GROUP_INTERNAL_FA,
    "bubble_pod": GROUP_INTERNAL_FA,
    "orderflow_rent_pod": GROUP_INTERNAL_FA,
    "cross_asset_leadlag_pod": GROUP_EXTERNAL_FA,
    "herat_pod": GROUP_EXTERNAL_FA,
    "structure_global_pod": GROUP_EXTERNAL_FA,
    "price_anchor_pod": GROUP_CENTRAL_FA,
    "xau_cloud_news_pod": GROUP_RESERVED_FA,
    "global_macro_news_pod": GROUP_NEWS_FA,
    "iran_news_pod": GROUP_NEWS_FA,
}

MARKET_REGIME_LABELS_FA: dict[str, str] = {
    "TREND_UP_HIGH_VOL": "روند صعودی پرنوسان",
    "TREND_DOWN_HIGH_VOL": "روند نزولی پرنوسان",
    "CALM_RANGE": "بازار آرام و کم‌نوسان",
    "SHOCK_DIVERGENCE": "شوک نوسانی یا کشیدگی حباب",
}

DIRECTION_LABELS_FA: dict[str, str] = {
    "UP": "صعودی",
    "DOWN": "نزولی",
    "FLAT": "خنثی",
    "RANGE": "رنج",
    "UNKNOWN": "نامشخص",
}
STATUS_LABELS_FA: dict[str, str] = {
    "OK": "فعال",
    "MARKET_CLOSED": "بازار بسته",
    "STALE": "تاخیر",
    "RESERVED": "رزرو",
    "ERROR": "خطا",
    "DISABLED": "غیرفعال",
    "UNKNOWN": "نامشخص",
}
STATE_LABELS_FA: dict[str, str] = {
    "STABLE": "ثابت",
    "MORE_NEGATIVE": "منفی‌تر",
    "MORE_POSITIVE": "مثبت‌تر",
    "TOWARD_PARITY": "به سمت تعادل",
    "ENTER_POSITIVE": "ورود به مثبت",
    "ENTER_NEGATIVE": "ورود به منفی",
    "UNKNOWN": "نامشخص",
}
CONFLICT_LABELS_FA: dict[str, str] = {
    "ALIGNED_BULL": "هم‌سویی صعودی حباب و دلار/اونس",
    "ALIGNED_BEAR": "هم‌سویی نزولی حباب و دلار/اونس",
    "DIVERGENCE_BUBBLE_UP_DOLLAR_DOWN": "واگرایی: حباب صعودی، دلار/اونس نزولی",
    "DIVERGENCE_BUBBLE_DOWN_DOLLAR_UP": "واگرایی: حباب نزولی، دلار/اونس صعودی",
    "NEUTRAL_RANGE": "رنج خنثی بدون فشار ساختاری",
}
CONFLICT_GROUPS: dict[str, tuple[str, ...]] = {
    "ALIGNED": ("ALIGNED_BULL", "ALIGNED_BEAR"),
    "DIVERGENCE": (
        "DIVERGENCE_BUBBLE_UP_DOLLAR_DOWN",
        "DIVERGENCE_BUBBLE_DOWN_DOLLAR_UP",
    ),
    "NEUTRAL": ("NEUTRAL_RANGE",),
}
SCENARIO_ROLE_LABELS_FA: dict[str, str] = {
    "main": "اصلی",
    "alt": "جایگزین",
    "risk": "ریسک/ابطال",
}
AI_MODE_GPU = "GPU_AI_VERIFIED"
AI_MODE_CPU = "CPU_ONLY_OFFLINE"

TEHRAN_TZ = timezone(timedelta(hours=3, minutes=30))
_FA_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
MISSING_FA = "—"


def _gregorian_to_jalali(gy: int, gm: int, gd: int) -> tuple[int, int, int]:
    """Convert Gregorian date to Jalali (Persian) ``(jy, jm, jd)`` in pure stdlib."""

    g_d_m = [0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334]
    if gy > 1600:
        jy = 979
        gy -= 1600
    else:
        jy = 0
        gy -= 621
    gy2 = gy + 1 if gm > 2 else gy
    days = (
        (365 * gy)
        + ((gy2 + 3) // 4)
        - ((gy2 + 99) // 100)
        + ((gy2 + 399) // 400)
        - 80
        + gd
        + g_d_m[gm - 1]
    )
    jy += 33 * (days // 12053)
    days %= 12053
    jy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        jy += (days - 1) // 365
        days = (days - 1) % 365
    if days < 186:
        jm = 1 + (days // 31)
        jd = 1 + (days % 31)
    else:
        jm = 7 + ((days - 186) // 30)
        jd = 1 + ((days - 186) % 30)
    return int(jy), int(jm), int(jd)


def _format_tehran_ts(epoch: int | None) -> dict[str, str]:
    """Jalali/Tehran rendering of an epoch (empty strings when unavailable)."""

    if epoch is None:
        return {"time": "", "date_jalali": "", "jalali_dt": "", "iso_tehran": ""}
    try:
        dt = datetime.fromtimestamp(int(epoch), TEHRAN_TZ)
    except (OSError, OverflowError, ValueError):
        return {"time": "", "date_jalali": "", "jalali_dt": "", "iso_tehran": ""}
    jy, jm, jd = _gregorian_to_jalali(dt.year, dt.month, dt.day)
    time_s = f"{dt.hour:02d}:{dt.minute:02d}"
    date_j = f"{jy:04d}/{jm:02d}/{jd:02d}"
    return {
        "time": time_s,
        "date_jalali": date_j,
        "jalali_dt": f"{date_j} {time_s}",
        "iso_tehran": dt.strftime("%Y-%m-%d %H:%M"),
    }


def _resolve_pod_dir(pod_dir: Path | str | None) -> Path:
    if pod_dir is not None:
        return Path(pod_dir)
    env_val = os.environ.get("POD_ORCHESTRATOR_DIR", "").strip()
    if env_val:
        return Path(env_val)
    return DEFAULT_POD_ORCHESTRATOR_DIR


def _open_readonly_sqlite(
    path: Path, probe_sql: str = "SELECT name FROM sqlite_master LIMIT 1"
) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
    try:
        conn.execute(probe_sql).fetchone()
        return conn
    except sqlite3.OperationalError:
        conn.close()
        imm = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True, timeout=2.0)
        try:
            imm.execute(probe_sql).fetchone()
        except Exception:
            imm.close()
            raise
        return imm


def _load_json(path: Path) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(number):
        return default
    return number


def _opt_float(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _clean_text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _regime_label_fa(code: Any, fallback: Any = None) -> str:
    """Persian regime label with a safe fallback (never raises)."""

    explicit = _clean_text(fallback)
    if explicit:
        return explicit
    key = _clean_text(code).upper()
    return MARKET_REGIME_LABELS_FA.get(key, "")


def _clean_weights(raw: Any) -> dict[str, float]:
    """Sanitize a ``pod_name -> weight`` mapping into plain finite floats."""

    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, float] = {}
    for key, value in raw.items():
        name = _clean_text(key)
        weight = _opt_float(value)
        if name and weight is not None:
            out[name] = weight
    return out


def _pattern_titles(raw: Any) -> list[str]:
    """Normalize pattern items (dicts or strings) to Persian titles."""

    if not isinstance(raw, (list, tuple)):
        return []
    titles: list[str] = []
    for item in raw:
        if isinstance(item, Mapping):
            title = _clean_text(
                item.get("title_fa") or item.get("code") or item.get("name")
            )
        else:
            title = _clean_text(item)
        if title and title not in titles:
            titles.append(title)
    return titles


def _clean_text_list(raw: Any) -> list[str]:
    """Sanitize a list of pattern/marker items into a clean string list."""

    return _pattern_titles(raw) if isinstance(raw, (list, tuple)) else []


def _fa_number(value: Any, *, digits: int = 0) -> str:
    """Format a number with Persian digits and the Persian thousands separator."""

    number = _opt_float(value)
    if number is None:
        return MISSING_FA
    text = f"{number:,.{max(int(digits), 0)}f}".replace(",", "٬")
    return text.translate(_FA_DIGITS)


def _fa_pct(value: Any, *, digits: int = 1, ratio: bool = True) -> str:
    number = _opt_float(value)
    if number is None:
        return MISSING_FA
    if ratio:
        number *= 100.0
    return f"{_fa_number(number, digits=digits)}٪"


def _fa_signed(value: Any, *, digits: int = 1, unit: str = "") -> str:
    number = _opt_float(value)
    if number is None:
        return MISSING_FA
    sign = "+" if number > 0 else ""
    suffix = f" {unit}" if unit else ""
    return f"{sign}{_fa_number(number, digits=digits)}{suffix}"


def _freshness_fa(seconds: Any) -> str:
    value = _opt_float(seconds)
    if value is None:
        return MISSING_FA
    if value < 90:
        return f"{_fa_number(value)} ثانیه"
    if value < 5400:
        return f"{_fa_number(value / 60.0)} دقیقه"
    return f"{_fa_number(value / 3600.0, digits=1)} ساعت"


def _direction_fa(direction: Any) -> str:
    key = _clean_text(direction).upper() or "UNKNOWN"
    return DIRECTION_LABELS_FA.get(key, key)


def _conflict_label_fa(state: Any, fallback: Any = None) -> str:
    text = _clean_text(fallback)
    if text:
        return text
    key = _clean_text(state).upper()
    return CONFLICT_LABELS_FA.get(key, key or MISSING_FA)


def _is_divergence_state(state: Any) -> bool:
    return _clean_text(state).upper().startswith("DIVERGENCE")


def _build_market_snapshot(raw: Any) -> dict[str, Any]:
    snapshot = raw if isinstance(raw, Mapping) else {}
    abshodeh = _opt_float(snapshot.get("origin_abshodeh_toman"))
    parity = _opt_float(snapshot.get("origin_parity_toman"))
    bubble_toman = None
    if abshodeh is not None and parity is not None:
        bubble_toman = abshodeh - parity
    patterns = snapshot.get("active_patterns")
    return {
        "abshodeh_toman": abshodeh,
        "parity_toman": parity,
        "bubble_toman": bubble_toman,
        "bubble_bps": _opt_float(snapshot.get("start_bubble_bps")),
        "herat_toman": _opt_float(snapshot.get("origin_herat_toman")),
        "xauusd": _opt_float(snapshot.get("origin_xauusd")),
        "anchor_price_toman": _opt_float(snapshot.get("anchor_price_toman")),
        "support_price_toman": _opt_float(snapshot.get("support_price_toman")),
        "resistance_price_toman": _opt_float(snapshot.get("resistance_price_toman")),
        "ta_v1_rule_bps": _opt_float(snapshot.get("ta_v1_rule_bps")),
        "active_patterns": [str(item) for item in patterns] if isinstance(patterns, list) else [],
        "session_fa": _clean_text(snapshot.get("session_fa")),
        "market_regime": _clean_text(snapshot.get("market_regime")).upper(),
        "market_regime_fa": _regime_label_fa(
            snapshot.get("market_regime"), snapshot.get("market_regime_fa")
        ),
        "vol_scale": _opt_float(snapshot.get("vol_scale")),
    }


def _pod_evidence_bullets(
    pod_name: str, signal: Mapping[str, Any] | None
) -> list[str]:
    """Crisp Persian evidence bullets for one pod signal (never raises)."""

    if not isinstance(signal, Mapping):
        return []
    raw_evidence = signal.get("evidence")
    evidence = raw_evidence if isinstance(raw_evidence, Mapping) else {}
    bullets: list[str] = []

    if pod_name == "market_regime_pod":
        regime_fa = _regime_label_fa(
            evidence.get("regime_code") or evidence.get("regime"),
            evidence.get("regime_fa"),
        )
        bullets.append(f"رژیم فعال بازار: {regime_fa or MISSING_FA}")
        bullets.append(
            "نسبت نوسان کوتاه/بلند: "
            f"{_fa_number(evidence.get('vol_ratio'), digits=2)}×"
        )
        bubble_abs_z = evidence.get("bubble_abs_z")
        if bubble_abs_z is None:
            bubble_abs_z = evidence.get("bubble_z_288")
        bullets.append(f"کشیدگی حباب (z): {_fa_signed(bubble_abs_z, digits=2)}")
        bullets.append(
            "گپ دلار هرات: "
            f"{_fa_signed(evidence.get('dollar_herat_gap_bps'), digits=1, unit='bps')}"
        )
        bullets.append(
            f"اطمینان رژیم: {_fa_pct(signal.get('confidence'), digits=0)}"
        )
    elif pod_name == "offer_microstructure_pod":
        bullets.append(
            "عدم‌تعادل جریان آفر: "
            f"{_fa_pct(evidence.get('order_flow_imbalance'), digits=1)}"
        )
        bullets.append(
            f"فشار جاروب آفر: {_fa_number(evidence.get('sweep_pressure'), digits=2)}×"
        )
        titles = _pattern_titles(evidence.get("active_micro_patterns"))
        bullets.append(
            "الگوهای خرد فعال: " + ("؛ ".join(titles) if titles else "بدون الگوی فعال")
        )
        bullets.append(
            "عبور از شب: " + ("بله" if evidence.get("crosses_overnight") else "خیر")
        )
        if _opt_float(evidence.get("raw_bps")) is not None:
            bullets.append(
                "خام مدل قبل از شرینک: "
                f"{_fa_signed(evidence.get('raw_bps'), digits=2, unit='bps')}"
            )
        if _opt_float(evidence.get("offers_in_window")) is not None:
            bullets.append(
                f"آفرهای پنجره: {_fa_number(evidence.get('offers_in_window'))}"
            )
    elif pod_name == "regime_time_pod":
        regime_fa = _regime_label_fa(
            evidence.get("regime_code"), evidence.get("regime_fa")
        )
        bullets.append(f"رژیم مرجع: {regime_fa or MISSING_FA}")
        session = _clean_text(evidence.get("session_fa")) or _clean_text(
            evidence.get("session_bucket") or evidence.get("session_block")
        )
        bullets.append(f"سانس معاملاتی: {session or MISSING_FA}")
        if _opt_float(evidence.get("tehran_hour")) is not None:
            bullets.append(
                f"ساعت تهران: {_fa_number(evidence.get('tehran_hour'), digits=1)}"
            )
        weekday = _clean_text(evidence.get("weekday_fa")) or _clean_text(
            evidence.get("weekday_group_fa")
        )
        if weekday:
            bullets.append(f"گروه روز هفته: {weekday}")
        prior_bps = evidence.get("eb_prior_bps")
        if prior_bps is None:
            prior_bps = evidence.get("eb_blend_bps")
        bullets.append(
            f"پیشین تجربی رژیم: {_fa_signed(prior_bps, digits=2, unit='bps')}"
        )
        bullets.append(
            f"مدل گام‌به‌گام: {_fa_signed(evidence.get('gbm_bps'), digits=2, unit='bps')}"
        )
    elif pod_name == "cross_asset_leadlag_pod":
        bullets.append(
            f"لید اونس: {_fa_signed(evidence.get('xau_lead_bps'), digits=2, unit='bps')}"
        )
        bullets.append(
            "لید تتر/هرات: "
            f"{_fa_signed(evidence.get('tether_herat_lead_bps'), digits=2, unit='bps')}"
        )
        bullets.append(f"z اسپرد بین‌بازاری: {_fa_signed(evidence.get('spread_z'), digits=2)}")
        bullets.append(
            f"امتیاز سرسره: {_fa_number(evidence.get('slide_score'), digits=2)}"
        )
        if _opt_float(evidence.get("gbm_bps")) is not None:
            bullets.append(
                f"مدل ترکیبی: {_fa_signed(evidence.get('gbm_bps'), digits=2, unit='bps')}"
            )
    elif pod_name == "bubble_pod":
        bullets.append(
            "حباب آغاز: "
            f"{_fa_signed(evidence.get('start_bubble_bps'), digits=1, unit='bps')}"
            " → پیش‌بینی "
            f"{_fa_signed(signal.get('pred_bps'), digits=1, unit='bps')}"
        )
        state = _clean_text(evidence.get("predicted_state")).upper()
        bullets.append(
            f"وضعیت پیش‌بینی‌شده: {STATE_LABELS_FA.get(state, state or MISSING_FA)}"
        )
        bullets.append(
            f"سیگما نوسان: {_fa_number(evidence.get('sigma_bps'), digits=1)} bps"
        )
        bullets.append(
            f"توافق مدل‌های زیرمجموعه: {_fa_pct(evidence.get('agreement_ratio'), digits=0)}"
        )
        bundle_id = _clean_text(evidence.get("bundle_id"))
        if bundle_id:
            bullets.append(f"باندل فعال: {bundle_id}")
    elif pod_name == "orderflow_rent_pod":
        bullets.append(
            "نسبت خرید/فروش ۶۰ دقیقه: "
            f"{_fa_number(evidence.get('buy_sell_ratio_60m'), digits=2)}"
        )
        bullets.append(
            f"عدم‌تعادل سفارش: {_fa_pct(evidence.get('imbalance_60m'), digits=1)}"
        )
        bullets.append(
            f"سهم آفر شرطی: {_fa_pct(evidence.get('conditional_share_60m'), digits=1)}"
        )
        bullets.append(
            f"شدت انفجار آفر: {_fa_number(evidence.get('burst_intensity'), digits=2)}×"
        )
        bullets.append(
            f"آفرهای ۶۰ دقیقه: {_fa_number(evidence.get('offer_count_60m'))}"
        )
    elif pod_name == "herat_pod":
        bullets.append(
            "کریر فردایی−نقدی هرات: "
            f"{_fa_signed(evidence.get('tom_minus_cash_bps'), digits=1, unit='bps')}"
        )
        bullets.append(
            "فردایی−امروز: "
            f"{_fa_signed(evidence.get('tom_minus_today_bps'), digits=2, unit='bps')}"
        )
        patterns = evidence.get("active_patterns")
        titles = _pattern_titles(patterns)
        bullets.append(
            "الگوهای فعال هرات: " + ("؛ ".join(titles) if titles else "بدون الگوی فعال")
        )
        bullets.append(
            "قاعده تکنیکال V1: "
            f"{_fa_signed(evidence.get('ta_v1_rule_bps'), digits=2, unit='bps')}"
        )
        bullets.append(
            "میانگین ترکیبی V1: "
            f"{_fa_signed(evidence.get('ta_v1_ens_bps'), digits=2, unit='bps')}"
        )
        bullets.append(
            "هم‌سویی چندتایم‌فریمی: "
            f"{_fa_number(evidence.get('mtf_trend_confluence'), digits=2)}"
        )
        news_align = _clean_text(evidence.get("news_alignment"))
        if news_align and news_align != "NONE":
            align_fa = "هم‌سو" if news_align == "ALIGNED" else "متعارض"
            bullets.append(
                f"اتصال خبر ایران: {align_fa} · تعدیل: {_fa_signed(evidence.get('news_nudge_bps'), digits=2, unit='bps')}"
            )
    elif pod_name == "structure_global_pod":
        regime_fa = _clean_text(evidence.get("xauusd_regime_fa"))
        bullets.append(
            "پیش‌بینی اونس: "
            f"{_fa_signed(evidence.get('xauusd_forecast_bps'), digits=2, unit='bps')}"
            + (f" ({regime_fa})" if regime_fa else "")
        )
        bullets.append(
            f"RSI اونس: {_fa_number(evidence.get('xauusd_rsi_14'), digits=1)}"
        )
        bullets.append(
            "هم‌راستایی سه‌گانه: "
            f"{_fa_pct(evidence.get('tri_asset_alignment'), digits=1, ratio=False)}"
        )
        zones = evidence.get("zones")
        zone_map = zones if isinstance(zones, Mapping) else {}
        support_zone = zone_map.get("nearest_support")
        resistance_zone = zone_map.get("nearest_resistance")
        sup_level = support_zone.get("level") if isinstance(support_zone, Mapping) else None
        res_level = (
            resistance_zone.get("level") if isinstance(resistance_zone, Mapping) else None
        )
        if sup_level is not None or res_level is not None:
            bullets.append(
                "نزدیک‌ترین سطوح اونس: حمایت "
                f"{_fa_number(sup_level, digits=1)} / مقاومت {_fa_number(res_level, digits=1)}"
            )
        absh_support = evidence.get("abshodeh_support")
        absh_resistance = evidence.get("abshodeh_resistance")
        sup_px = (
            absh_support[0].get("level")
            if isinstance(absh_support, list)
            and absh_support
            and isinstance(absh_support[0], Mapping)
            else None
        )
        res_px = (
            absh_resistance[0].get("level")
            if isinstance(absh_resistance, list)
            and absh_resistance
            and isinstance(absh_resistance[0], Mapping)
            else None
        )
        bullets.append(
            "حمایت/مقاومت آبشده: "
            f"{_fa_number(sup_px)} / {_fa_number(res_px)} تومان"
        )
        levels = evidence.get("abshodeh_levels")
        level_map = levels if isinstance(levels, Mapping) else {}
        if level_map:
            bullets.append(
                "PDH/PDL آبشده: "
                f"{_fa_number(level_map.get('pdh'))} / {_fa_number(level_map.get('pdl'))} تومان"
            )
            bullets.append(
                "فاصله از VWAP سانس: "
                f"{_fa_signed(level_map.get('dist_session_vwap_bps'), digits=1, unit='bps')}"
            )
        news_align = _clean_text(evidence.get("news_alignment"))
        if _opt_float(evidence.get("cloud_nudge_bps")) not in (None, 0.0) or (news_align and news_align != "NONE"):
            align_fa = "هم‌سو" if news_align == "ALIGNED" else ("متعارض" if news_align == "CONFLICTED" else "خنثی")
            bullets.append(
                f"تکنیکال خالص: {_fa_signed(evidence.get('pure_ta_pred_bps'), digits=2, unit='bps')} · "
                f"تعديل کلاد: {_fa_signed(evidence.get('cloud_nudge_bps'), digits=2, unit='bps')} ({align_fa})"
            )
    elif pod_name == "price_anchor_pod":
        bullets.append(
            "لنگر قیمت آبشده: "
            f"{_fa_number(evidence.get('joint_pred_toman'))} تومان"
            f" ({_fa_signed(evidence.get('joint_pred_ret_bps'), digits=2, unit='bps')})"
        )
        confluence = _clean_text(evidence.get("confluence_state"))
        risk_gate = _clean_text(evidence.get("risk_gate_status"))
        bullets.append(
            "هم‌سویی تکنیکال: "
            f"{confluence or MISSING_FA} · گیت ریسک: {risk_gate or MISSING_FA}"
        )
        tag = _clean_text(evidence.get("combination_tag"))
        ta_tf = _clean_text(evidence.get("ta_tf"))
        if tag or ta_tf:
            bullets.append(f"ترکیب {tag or MISSING_FA} · تایم‌فریم {ta_tf or MISSING_FA}")
        bullets.append(
            "تغییر حباب گیت‌شده: "
            f"{_fa_signed(evidence.get('gated_bubble_delta_bps'), digits=2, unit='bps')}"
        )
        anchor_weight = _opt_float(evidence.get("anchor_weight"))
        if anchor_weight is not None:
            bullets.append(
                f"وزن لنگر در متا: {_fa_pct(anchor_weight, digits=1, ratio=False)}"
            )
        joint_meta = _clean_text(evidence.get("joint_v2_meta"))
        if joint_meta:
            bullets.append(f"متای مشترک V2: {joint_meta}")
        clock_prior = evidence.get("clock_prior_bps")
        ta_rule = evidence.get("ta_v1_rule_bps")
        if _opt_float(clock_prior) is not None or _opt_float(ta_rule) is not None:
            bullets.append(
                "پیشین زمانی: "
                f"{_fa_signed(clock_prior, digits=2, unit='bps')}"
                " · قاعده TA V1: "
                f"{_fa_signed(ta_rule, digits=2, unit='bps')}"
            )
    elif pod_name == "xau_cloud_news_pod":
        if evidence.get("model_id") or evidence.get("reasoning_fa"):
            mode_fa = (
                "توکن طلای ۲۴/۷ (تعطیلات)"
                if evidence.get("anchor_mode") == "TOKENIZED_WEEKEND"
                else "اسپات اونس + کلان"
            )
            bullets.append(f"حالت پایش: {mode_fa}")
            if _opt_float(evidence.get("spot_xau_usd")) is not None:
                bullets.append(
                    f"اونس: ${_fa_number(evidence.get('spot_xau_usd'), digits=2)} | توکن طلا: ${_fa_number(evidence.get('tokenized_gold_usd'), digits=2)}"
                )
            bullets.append(
                f"احتمالات: صعود {_fa_pct(evidence.get('prob_up'), digits=0)} · رنج {_fa_pct(evidence.get('prob_range'), digits=0)} · نزول {_fa_pct(evidence.get('prob_down'), digits=0)}"
            )
            if _opt_float(evidence.get("key_support_usd")) is not None:
                bullets.append(
                    f"حمایت/مقاومت/ابطال: ${_fa_number(evidence.get('key_support_usd'), digits=1)} / ${_fa_number(evidence.get('key_resistance_usd'), digits=1)} / ${_fa_number(evidence.get('invalidation_usd'), digits=1)}"
                )
            verdict = _clean_text(evidence.get("priced_in_verdict"))
            if verdict:
                bullets.append(f"وضعیت پیش‌خور شدن: {verdict}")
            reason = _clean_text(evidence.get("reasoning_fa"))
            if reason:
                bullets.append(reason[:145])
        else:
            note = _clean_text(evidence.get("note_fa"))
            bullets.append(
                note or "رزرو فاز ۴: اخبار لحظه‌ای جهانی و تحلیل کلاد اونس"
            )
    elif pod_name in ("global_macro_news_pod", "iran_news_pod"):
        shock = _opt_float(evidence.get("shock_band_multiplier"))
        bullets.append(
            f"ضریب شوک باند: {_fa_number(shock if shock is not None else 1.0, digits=2)}×"
        )
        bullets.append(
            f"سوگیری خبری: {_fa_signed(evidence.get('directional_bias'), digits=2)}"
        )
        bullets.append(
            f"اخبار فعال: {_fa_number(evidence.get('active_headline_count') or 0)}"
        )
        if pod_name == "iran_news_pod":
            bullets.append(
                "وضعیت بازار طلای تهران: "
                + ("هشدار تعطیلی/محدودیت" if evidence.get("bazaar_closure_alert") else "عادی")
            )
        summary = _clean_text(evidence.get("summary_fa"))
        if summary:
            bullets.append(summary[:140])
    return bullets


def _pod_health_index(rows: Any) -> dict[str, dict[str, Any]]:
    index: dict[str, dict[str, Any]] = {}
    if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)):
        return index
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        name = _clean_text(row.get("pod_name"))
        if name and name not in index:
            index[name] = dict(row)
    return index


def _pod_signal_index(rows: Any) -> dict[str, dict[str, dict[str, Any]]]:
    index: dict[str, dict[str, dict[str, Any]]] = {}
    if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)):
        return index
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        name = _clean_text(row.get("pod_name"))
        horizon = _clean_text(row.get("horizon"))
        if not name or not horizon:
            continue
        index.setdefault(name, {})[horizon] = dict(row)
    return index


def _is_v2_mode(
    health_index: Mapping[str, Any],
    signal_index: Mapping[str, Any],
    pods_status: Mapping[str, Any] | None,
    schema_version: str,
) -> bool:
    """Detect ``pod_bus_v2`` from the schema tag or any V2-only pod name."""

    if _clean_text(schema_version).lower() == POD_SCHEMA_V2:
        return True
    known: set[str] = set(health_index) | set(signal_index)
    if isinstance(pods_status, Mapping):
        known |= {_clean_text(name) for name in pods_status}
    return any(name in known for name in V2_ONLY_POD_NAMES)


def _build_pods(
    health_rows: Any,
    signal_rows: Any,
    *,
    active_horizon: str,
    schema_version: str = "",
    pods_status: Mapping[str, Any] | None = None,
    learned_pod_weights: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Assemble the specialist pod grid (6 V1 cards or 9 V2 cards)."""

    health_index = _pod_health_index(health_rows)
    signal_index = _pod_signal_index(signal_rows)
    status_map: dict[str, str] = {}
    if isinstance(pods_status, Mapping):
        for name, status in pods_status.items():
            key = _clean_text(name)
            if key:
                status_map[key] = _clean_text(status).upper()
    weights = _clean_weights(learned_pod_weights)
    v2_mode = _is_v2_mode(health_index, signal_index, status_map, schema_version)

    names: list[str] = list(V2_POD_ORDER if v2_mode else V1_POD_ORDER)
    for name in sorted(set(health_index) | set(signal_index) | set(status_map)):
        if name in names:
            continue
        if name in ("pod_v2_no_news_baseline", "structure_global_pure_ta"):
            continue
        if v2_mode and name in LEGACY_POD_NAMES:
            continue
        names.append(name)

    pods: list[dict[str, Any]] = []
    for name in names:
        health = health_index.get(name, {})
        by_horizon = signal_index.get(name, {})
        horizons_out: dict[str, dict[str, Any]] = {}
        for horizon in HORIZON_ORDER:
            signal = by_horizon.get(horizon)
            if not isinstance(signal, Mapping):
                continue
            raw_evidence = signal.get("evidence")
            evidence = raw_evidence if isinstance(raw_evidence, Mapping) else {}
            horizons_out[horizon] = {
                "horizon": horizon,
                "horizon_label_fa": HORIZON_LABELS_FA.get(horizon, horizon),
                "direction": _clean_text(signal.get("direction")).upper(),
                "direction_fa": _direction_fa(signal.get("direction")),
                "status": _clean_text(signal.get("status")).upper(),
                "pred_bps": _opt_float(signal.get("pred_bps")),
                "pred_toman": _opt_float(signal.get("pred_toman")),
                "strength": _opt_float(signal.get("strength")),
                "confidence": _opt_float(signal.get("confidence")),
                "regime": _clean_text(signal.get("regime")),
                "freshness_sec": _safe_int(signal.get("freshness_sec"), 0),
                "latency_ms": _opt_float(signal.get("latency_ms")),
                "evidence_bullets": _pod_evidence_bullets(name, signal),
                "active_micro_patterns": _clean_text_list(
                    evidence.get("active_micro_patterns")
                ),
            }

        active = horizons_out.get(active_horizon)
        if active is None and horizons_out:
            active = horizons_out[next(iter(horizons_out))]

        status = _clean_text(health.get("status")).upper()
        if not status:
            status = status_map.get(name, "")
        if not status and isinstance(active, Mapping):
            status = _clean_text(active.get("status")).upper()
        if not status:
            status = "RESERVED" if name == "xau_cloud_news_pod" else "UNKNOWN"
        reserved = status == "RESERVED"
        group_fa = (
            GROUP_NEWS_FA
            if (name == "xau_cloud_news_pod" and not reserved)
            else POD_GROUP_FA.get(name, "")
        )
        last_tick_epoch = _safe_int(health.get("last_tick_epoch"), 0) or None

        pods.append(
            {
                "pod_name": name,
                "title_fa": POD_TITLES_FA.get(
                    name, _clean_text(health.get("label_fa")) or name
                ),
                "label_fa": _clean_text(health.get("label_fa"))
                or POD_TITLES_FA.get(name, name),
                "role_fa": _clean_text(health.get("role_fa")),
                "group_fa": group_fa,
                "status": status,
                "status_fa": STATUS_LABELS_FA.get(status, STATUS_LABELS_FA["UNKNOWN"]),
                "optional": bool(health.get("optional")),
                "reserved": reserved,
                "learned_weight": _opt_float(weights.get(name)),
                "freshness_sec": _safe_int(health.get("freshness_sec"), 0),
                "freshness_fa": _freshness_fa(health.get("freshness_sec")),
                "latency_ms": _opt_float(health.get("latency_ms")),
                "last_tick_epoch": last_tick_epoch,
                "last_tick_jalali": _format_tehran_ts(last_tick_epoch)["jalali_dt"],
                "error_msg": _clean_text(health.get("error_msg")),
                "horizons": horizons_out,
                "active_micro_patterns": list(
                    (active or {}).get("active_micro_patterns") or []
                ),
                "direction": _clean_text((active or {}).get("direction")).upper()
                or "UNKNOWN",
                "direction_fa": _direction_fa((active or {}).get("direction")),
                "pred_bps": (active or {}).get("pred_bps"),
                "pred_toman": (active or {}).get("pred_toman"),
                "confidence": (active or {}).get("confidence"),
                "strength": (active or {}).get("strength"),
                "regime": _clean_text((active or {}).get("regime")),
                "freshness_sec_active": _safe_int((active or {}).get("freshness_sec"), 0),
                "evidence_bullets": list((active or {}).get("evidence_bullets") or []),
            }
        )
    return pods


def _scenario_role(scenario_id: Any, index: int) -> str:
    key = _clean_text(scenario_id).upper()
    if "MAIN" in key:
        return "main"
    if "ALT" in key:
        return "alt"
    if "RISK" in key:
        return "risk"
    return ("main", "alt", "risk")[min(max(index, 0), 2)]


def _normalize_scenario(
    raw: Any, index: int, pack: Mapping[str, Any]
) -> dict[str, Any]:
    scenario = raw if isinstance(raw, Mapping) else {}
    role = _scenario_role(scenario.get("scenario_id"), index)
    trader_action = (
        _clean_text(scenario.get("trader_action_fa"))
        or _clean_text(pack.get("trader_action_fa"))
        or _clean_text(pack.get("trader_note_fa"))
    )
    trap_warning = _clean_text(scenario.get("trap_warning_fa")) or _clean_text(
        pack.get("trap_warning_fa")
    )
    support_pods = scenario.get("support_pods")
    return {
        "scenario_id": _clean_text(scenario.get("scenario_id"))
        or f"SCENARIO_{index + 1}",
        "role": role,
        "role_label_fa": SCENARIO_ROLE_LABELS_FA[role],
        "title_fa": _clean_text(scenario.get("title_fa")),
        "probability": _opt_float(scenario.get("probability")),
        "direction": _clean_text(scenario.get("direction")).upper(),
        "direction_fa": _direction_fa(scenario.get("direction")),
        "target_price_toman": _opt_float(scenario.get("target_price_toman")),
        "expected_move_toman": _opt_float(scenario.get("expected_move_toman")),
        "expected_move_bps": _opt_float(scenario.get("expected_move_bps")),
        "p10_price_toman": _opt_float(scenario.get("p10_price_toman")),
        "p90_price_toman": _opt_float(scenario.get("p90_price_toman")),
        "expected_bubble_delta_bps": _opt_float(
            scenario.get("expected_bubble_delta_bps")
        ),
        "trigger_fa": _clean_text(scenario.get("trigger_fa")),
        "invalidation_fa": _clean_text(scenario.get("invalidation_fa")),
        "rationale_fa": _clean_text(scenario.get("rationale_fa")),
        "trader_action_fa": trader_action,
        "trap_warning_fa": trap_warning,
        "support_pods": [str(item) for item in support_pods]
        if isinstance(support_pods, list)
        else [],
    }


def _normalize_horizons(payload: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Merge ``horizons`` with ``packs`` into one normalized horizon map."""

    raw_horizons = payload.get("horizons")
    horizon_map = raw_horizons if isinstance(raw_horizons, Mapping) else {}
    packs: dict[str, Mapping[str, Any]] = {}
    raw_packs = payload.get("packs")
    if isinstance(raw_packs, list):
        for item in raw_packs:
            if isinstance(item, Mapping):
                key = _clean_text(item.get("horizon"))
                if key:
                    packs[key] = item

    out: dict[str, dict[str, Any]] = {}
    for horizon in HORIZON_ORDER:
        base = horizon_map.get(horizon)
        pack = packs.get(horizon)
        if not isinstance(base, Mapping) and not isinstance(pack, Mapping):
            continue
        merged: dict[str, Any] = {}
        if isinstance(pack, Mapping):
            merged.update(pack)
        if isinstance(base, Mapping):
            merged.update(base)

        target_epoch = _safe_int(merged.get("target_epoch"), 0) or None
        conflict_state = _clean_text(merged.get("conflict_state")).upper()
        regime_code = _clean_text(merged.get("market_regime")).upper()
        raw_scenarios = merged.get("scenarios")
        scenarios: list[dict[str, Any]] = []
        if isinstance(raw_scenarios, list):
            for index, item in enumerate(raw_scenarios):
                scenarios.append(_normalize_scenario(item, index, merged))

        out[horizon] = {
            "horizon": horizon,
            "horizon_label_fa": HORIZON_LABELS_FA.get(horizon, horizon),
            "minutes": _safe_int(merged.get("minutes"), 0),
            "tick_epoch": _safe_int(merged.get("tick_epoch"), 0) or None,
            "target_epoch": target_epoch,
            "target_jalali": _format_tehran_ts(target_epoch)["jalali_dt"],
            "crosses_overnight": bool(merged.get("crosses_overnight")),
            "origin_abshodeh_toman": _opt_float(merged.get("origin_abshodeh_toman")),
            "origin_parity_toman": _opt_float(merged.get("origin_parity_toman")),
            "origin_herat_toman": _opt_float(merged.get("origin_herat_toman")),
            "origin_xauusd": _opt_float(merged.get("origin_xauusd")),
            "start_bubble_bps": _opt_float(merged.get("start_bubble_bps")),
            "anchor_price_toman": _opt_float(merged.get("anchor_price_toman")),
            "bubble_only_price_toman": _opt_float(
                merged.get("bubble_only_price_toman")
            ),
            "dollar_implied_price_toman": _opt_float(
                merged.get("dollar_implied_price_toman")
            ),
            "divergence_gap_toman": _opt_float(merged.get("divergence_gap_toman")),
            "conflict_state": conflict_state,
            "conflict_label_fa": _conflict_label_fa(
                conflict_state, merged.get("conflict_label_fa")
            ),
            "conflict_is_divergence": _is_divergence_state(conflict_state),
            "conflict_score": _opt_float(merged.get("conflict_score")),
            "consensus_direction": _clean_text(
                merged.get("consensus_direction")
            ).upper(),
            "consensus_direction_fa": _direction_fa(merged.get("consensus_direction")),
            "trader_note_fa": _clean_text(merged.get("trader_note_fa")),
            "summary_fa": _clean_text(merged.get("summary_fa")),
            "trader_action_fa": _clean_text(merged.get("trader_action_fa")),
            "trap_warning_fa": _clean_text(merged.get("trap_warning_fa")),
            "support_price_toman": _opt_float(merged.get("support_price_toman")),
            "resistance_price_toman": _opt_float(
                merged.get("resistance_price_toman")
            ),
            "market_regime": regime_code,
            "market_regime_fa": _regime_label_fa(
                regime_code, merged.get("market_regime_fa")
            ),
            "meta_model_version": _clean_text(merged.get("meta_model_version")),
            "learned_pod_weights": _clean_weights(merged.get("learned_pod_weights")),
            "active_micro_patterns": _clean_text_list(
                merged.get("active_micro_patterns")
            ),
            "scenarios": scenarios,
        }
    return out


def _resolve_active_horizon(horizons: Mapping[str, Any]) -> str:
    if DEFAULT_ACTIVE_HORIZON in horizons:
        return DEFAULT_ACTIVE_HORIZON
    for horizon in HORIZON_ORDER:
        if horizon in horizons:
            return horizon
    return DEFAULT_ACTIVE_HORIZON


def _mean_of(rows: Sequence[Mapping[str, Any]], key: str) -> float | None:
    values: list[float] = []
    for row in rows:
        value = _opt_float(row.get(key))
        if value is not None:
            values.append(value)
    if not values:
        return None
    return sum(values) / float(len(values))


def _direction_word(bps: float, deadband_bps: float = 1.5) -> str:
    if bps > deadband_bps:
        return "UP"
    if bps < -deadband_bps:
        return "DOWN"
    return "RANGE"


def _aggregate_settled_rows(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Mirror the orchestrator scoreboard math without numpy."""

    total = len(rows)
    if total == 0:
        return {
            "n": 0,
            "main_hit_rate": None,
            "top2_hit_rate": None,
            "main_band_coverage": None,
            "mean_scenario_brier": None,
            "anchor_mae_toman": None,
            "zero_mae_toman": None,
            "anchor_skill_pct": None,
            "direction_accuracy": None,
            "direction_calls_scored": 0,
            "direction_calls_skipped_range": 0,
        }

    anchor_mae = _mean_of(rows, "anchor_abs_err_toman")
    zero_mae = _mean_of(rows, "zero_abs_err_toman")
    skill: float | None = None
    if anchor_mae is not None and zero_mae is not None and zero_mae > 0.0:
        skill = 100.0 * (1.0 - anchor_mae / zero_mae)

    direction_hits: list[float] = []
    committed_avoided = 0
    for row in rows:
        actual_ret = _opt_float(row.get("actual_ret_bps"))
        if actual_ret is None:
            continue
        realised = _direction_word(actual_ret)
        if realised == "RANGE":
            continue
        called = _clean_text(row.get("consensus_direction")).upper() or "RANGE"
        if called == "RANGE":
            committed_avoided += 1
            continue
        direction_hits.append(1.0 if called == realised else 0.0)

    return {
        "n": total,
        "main_hit_rate": _mean_of(rows, "main_hit"),
        "top2_hit_rate": _mean_of(rows, "top2_hit"),
        "main_band_coverage": _mean_of(rows, "in_main_band"),
        "mean_scenario_brier": _mean_of(rows, "scenario_brier"),
        "anchor_mae_toman": anchor_mae,
        "zero_mae_toman": zero_mae,
        "anchor_skill_pct": skill,
        "direction_accuracy": (
            sum(direction_hits) / float(len(direction_hits)) if direction_hits else None
        ),
        "direction_calls_scored": len(direction_hits),
        "direction_calls_skipped_range": committed_avoided,
    }


def _empty_scorecard() -> dict[str, Any]:
    return _aggregate_settled_rows([])


def _empty_ledger(lookback_hours: int) -> dict[str, Any]:
    return {
        "available": False,
        "reason_fa": "دفترچه سناریوها در دسترس نیست.",
        "lookback_hours": max(int(lookback_hours), 1),
        "window_start_epoch": None,
        "window_start_jalali": "",
        "total_rows": 0,
        "settled_rows": 0,
        "main_hit_rate": None,
        "top2_hit_rate": None,
        "band_coverage": None,
        "mean_brier": None,
        "anchor_mae_toman": None,
        "zero_mae_toman": None,
        "anchor_skill_pct": None,
        "direction_accuracy": None,
        "aligned_vs_divergence": {
            name: _empty_scorecard() for name in CONFLICT_GROUPS
        },
        "recent_history": [],
    }


def _load_ledger(ledger_path: Path, *, lookback_hours: int) -> dict[str, Any]:
    """Read the live Scenario Ledger scorecard + last 24 settled predictions."""

    lookback = max(int(lookback_hours), 1)
    result = _empty_ledger(lookback)
    if not ledger_path.exists():
        result["reason_fa"] = "فایل دفترچه سناریوها (scenario_ledger.sqlite3) یافت نشد."
        return result
    try:
        conn = _open_readonly_sqlite(
            ledger_path, "SELECT tick_epoch FROM scenario_forecasts LIMIT 1"
        )
    except (OSError, sqlite3.Error):
        result["reason_fa"] = "دفترچه سناریوها قابل خواندن نیست."
        return result

    try:
        conn.row_factory = sqlite3.Row
        latest_row = conn.execute(
            "SELECT MAX(tick_epoch) AS latest FROM scenario_forecasts"
        ).fetchone()
        latest_epoch = _safe_int(latest_row["latest"], 0) if latest_row else 0
        now_epoch = latest_epoch or int(time.time())
        window_start = now_epoch - lookback * 3600

        total_row = conn.execute(
            "SELECT COUNT(*) AS n FROM scenario_forecasts WHERE tick_epoch >= ?",
            (window_start,),
        ).fetchone()
        total_rows = _safe_int(total_row["n"], 0) if total_row else 0

        settled_rows = [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM scenario_forecasts "
                "WHERE matured_at_utc IS NOT NULL "
                "AND actual_abshodeh_toman IS NOT NULL "
                "AND COALESCE(winning_scenario_id, '') != 'MARKET_CLOSED' "
                "AND tick_epoch >= ? "
                "ORDER BY tick_epoch DESC",
                (window_start,),
            ).fetchall()
        ]
        history_rows = conn.execute(
            "SELECT tick_epoch, horizon, conflict_state, main_target_toman, "
            "actual_abshodeh_toman, main_hit, top2_hit, in_main_band, matured_at_utc "
            "FROM scenario_forecasts "
            "WHERE horizon IN ('60m', '240m') AND tick_epoch >= ? "
            "ORDER BY tick_epoch DESC, horizon ASC LIMIT 24",
            (window_start,),
        ).fetchall()
    except sqlite3.Error:
        result["reason_fa"] = "ساختار دفترچه سناریوها خوانده نشد."
        return result
    finally:
        conn.close()

    overall = _aggregate_settled_rows(settled_rows)
    grouped: dict[str, dict[str, Any]] = {}
    for name, states in CONFLICT_GROUPS.items():
        grouped[name] = _aggregate_settled_rows(
            [
                row
                for row in settled_rows
                if _clean_text(row.get("conflict_state")).upper() in states
            ]
        )

    recent_history: list[dict[str, Any]] = []
    for row in history_rows:
        record = dict(row)
        epoch = _safe_int(record.get("tick_epoch"), 0)
        horizon = _clean_text(record.get("horizon"))
        state = _clean_text(record.get("conflict_state")).upper()
        recent_history.append(
            {
                "tick_epoch": epoch,
                "tick_jalali": _format_tehran_ts(epoch)["jalali_dt"],
                "horizon": horizon,
                "horizon_label_fa": HORIZON_LABELS_FA.get(horizon, horizon),
                "conflict_state": state,
                "conflict_label_fa": _conflict_label_fa(state),
                "main_target_toman": _opt_float(record.get("main_target_toman")),
                "actual_abshodeh_toman": _opt_float(
                    record.get("actual_abshodeh_toman")
                ),
                "main_hit": _safe_int(record.get("main_hit"), 0)
                if record.get("main_hit") is not None
                else None,
                "top2_hit": _safe_int(record.get("top2_hit"), 0)
                if record.get("top2_hit") is not None
                else None,
                "in_main_band": _safe_int(record.get("in_main_band"), 0)
                if record.get("in_main_band") is not None
                else None,
                "settled": bool(_clean_text(record.get("matured_at_utc"))),
            }
        )

    result.update(
        {
            "available": True,
            "reason_fa": "",
            "window_start_epoch": window_start,
            "window_start_jalali": _format_tehran_ts(window_start)["jalali_dt"],
            "total_rows": total_rows,
            "settled_rows": overall["n"],
            "main_hit_rate": overall["main_hit_rate"],
            "top2_hit_rate": overall["top2_hit_rate"],
            "band_coverage": overall["main_band_coverage"],
            "mean_brier": overall["mean_scenario_brier"],
            "anchor_mae_toman": overall["anchor_mae_toman"],
            "zero_mae_toman": overall["zero_mae_toman"],
            "anchor_skill_pct": overall["anchor_skill_pct"],
            "direction_accuracy": overall["direction_accuracy"],
            "aligned_vs_divergence": grouped,
            "recent_history": recent_history,
        }
    )
    return result


def _epoch_from_iso(value: Any) -> int | None:
    text = _clean_text(value)
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


def _load_signal_bus(path: Path) -> dict[str, Any]:
    """Read the latest tick from ``signal_bus.sqlite3`` (signals + health)."""

    empty: dict[str, Any] = {"tick_epoch": None, "signals": [], "health": []}
    if not path.exists():
        return empty
    try:
        conn = _open_readonly_sqlite(path, "SELECT tick_epoch FROM pod_signals LIMIT 1")
    except (OSError, sqlite3.Error):
        return empty

    try:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT MAX(tick_epoch) AS latest FROM pod_signals"
        ).fetchone()
        tick = _safe_int(row["latest"], 0) if row else 0
        health: list[dict[str, Any]] = []
        if not tick:
            row = conn.execute(
                "SELECT MAX(tick_epoch) AS latest FROM pod_health"
            ).fetchone()
            tick = _safe_int(row["latest"], 0) if row else 0
        if not tick:
            return empty
        signals: list[dict[str, Any]] = []
        for raw in conn.execute(
            "SELECT * FROM pod_signals WHERE tick_epoch = ?", (tick,)
        ).fetchall():
            item = dict(raw)
            evidence_json = item.pop("evidence_json", "{}")
            evidence: Any = {}
            if evidence_json:
                try:
                    evidence = json.loads(evidence_json)
                except ValueError:
                    evidence = {}
            item["evidence"] = evidence if isinstance(evidence, Mapping) else {}
            signals.append(item)
        try:
            health = [
                dict(raw)
                for raw in conn.execute(
                    "SELECT * FROM pod_health WHERE tick_epoch = ?", (tick,)
                ).fetchall()
            ]
        except sqlite3.Error:
            health = []
    except sqlite3.Error:
        return empty
    finally:
        conn.close()
    return {"tick_epoch": tick, "signals": signals, "health": health}


def _replay_metric_block(raw: Any) -> dict[str, Any]:
    """Normalize a replay/scoreboard metric block to stable keys."""

    block = raw if isinstance(raw, Mapping) else {}
    return {
        "n": _safe_int(block.get("n"), 0),
        "main_hit_rate": _opt_float(block.get("main_hit_rate")),
        "top2_hit_rate": _opt_float(block.get("top2_hit_rate")),
        "main_band_coverage": _opt_float(block.get("main_band_coverage")),
        "mean_scenario_brier": _opt_float(block.get("mean_scenario_brier")),
        "anchor_mae_toman": _opt_float(block.get("anchor_mae_toman")),
        "zero_mae_toman": _opt_float(block.get("zero_mae_toman")),
        "anchor_skill_pct": _opt_float(block.get("anchor_skill_pct")),
        "direction_accuracy": _opt_float(block.get("direction_accuracy")),
        "direction_calls_scored": _safe_int(block.get("direction_calls_scored"), 0),
        "direction_calls_skipped_range": _safe_int(
            block.get("direction_calls_skipped_range"), 0
        ),
    }


def _model_metrics_block(raw: Any) -> dict[str, Any]:
    """Normalize a ``(pred, actual)`` model-metrics block to stable keys."""

    block = raw if isinstance(raw, Mapping) else {}
    return {
        "n": _safe_int(block.get("n"), 0),
        "mae_bps": _opt_float(block.get("mae_bps")),
        "rmse_bps": _opt_float(block.get("rmse_bps")),
        "bias_bps": _opt_float(block.get("bias_bps")),
        "direction_accuracy": _opt_float(block.get("direction_accuracy")),
        "zero_mae_bps": _opt_float(block.get("zero_mae_bps")),
        "skill_vs_zero_pct": _opt_float(block.get("skill_vs_zero_pct")),
    }


def _normalize_v2_vs_v1(raw: Any) -> dict[str, Any]:
    """Normalize the ``v2_vs_v1`` replay block (router/baseline/joint + delta)."""

    block = raw if isinstance(raw, Mapping) else {}
    if not block:
        return {}
    out: dict[str, Any] = {}
    for key in ("pod_v2_meta_router", "pod_v1_baseline", "joint_v2_meta"):
        entry = block.get(key)
        entry_map = entry if isinstance(entry, Mapping) else {}
        row = _model_metrics_block(entry_map)
        row["scenario"] = _replay_metric_block(entry_map.get("scenario"))
        row["meta_model_version"] = _clean_text(entry_map.get("meta_model_version"))
        out[key] = row
    raw_delta = block.get("delta")
    delta_map = raw_delta if isinstance(raw_delta, Mapping) else {}
    out["delta"] = {
        _clean_text(key): _opt_float(value)
        for key, value in delta_map.items()
        if _clean_text(key)
    }
    return out


def _normalize_models_comparison(raw: Any) -> dict[str, dict[str, Any]]:
    """Normalize ``models_comparison`` into ``model_name -> metrics``."""

    block = raw if isinstance(raw, Mapping) else {}
    out: dict[str, dict[str, Any]] = {}
    for key, value in block.items():
        name = _clean_text(key)
        if not name:
            continue
        out[name] = _model_metrics_block(value)
    return out


def _normalize_per_regime(raw: Any) -> dict[str, dict[str, Any]]:
    """Normalize the ``per_regime`` replay block keyed by regime code."""

    block = raw if isinstance(raw, Mapping) else {}
    out: dict[str, dict[str, Any]] = {}
    for key, value in block.items():
        code = _clean_text(key)
        if not code:
            continue
        entry = value if isinstance(value, Mapping) else {}
        regime_code = _clean_text(entry.get("regime_code")).upper() or code.upper()
        models_raw = entry.get("models")
        models_map = models_raw if isinstance(models_raw, Mapping) else {}
        out[code] = {
            "regime_code": regime_code,
            "label_fa": _regime_label_fa(regime_code, entry.get("label_fa")),
            "scenario": _replay_metric_block(entry.get("scenario")),
            "models": {
                name: _model_metrics_block(item)
                for name, item in models_map.items()
                if _clean_text(name)
            },
        }
    return out


def _normalize_pod_ablations(raw: Any) -> dict[str, dict[str, Any]]:
    """Normalize ``pod_ablations`` (single pod vs leave-one-out)."""

    block = raw if isinstance(raw, Mapping) else {}
    out: dict[str, dict[str, Any]] = {}
    for key, value in block.items():
        name = _clean_text(key)
        if not name:
            continue
        entry = value if isinstance(value, Mapping) else {}
        single = _model_metrics_block(entry.get("single_pod"))
        leave_one_out = _model_metrics_block(entry.get("leave_one_out"))
        single_mae = single.get("mae_bps")
        loo_mae = leave_one_out.get("mae_bps")
        delta: float | None = None
        if single_mae is not None and loo_mae is not None:
            delta = round(float(loo_mae) - float(single_mae), 4)
        out[name] = {
            "single_pod": single,
            "leave_one_out": leave_one_out,
            "loo_delta_mae_bps": delta,
        }
    return out


def _normalize_learned_weights_summary(raw: Any) -> dict[str, Any]:
    """Sanitize the learned-weight summary written by the V2 replay."""

    block = raw if isinstance(raw, Mapping) else {}
    if not block:
        return {}

    def _by_regime(key: str) -> dict[str, dict[str, float]]:
        raw_map = block.get(key)
        out: dict[str, dict[str, float]] = {}
        if not isinstance(raw_map, Mapping):
            return out
        for regime, per_pod in raw_map.items():
            code = _clean_text(regime)
            if not code:
                continue
            out[code] = _clean_weights(per_pod)
        return out

    return {
        "pod_order": _clean_text_list(block.get("pod_order")),
        "weights_by_regime": _by_regime("weights_by_regime"),
        "residual_betas_by_regime": _by_regime("residual_betas_by_regime"),
        "global_weights": _clean_weights(block.get("global_weights")),
    }


def _empty_replay(reason_fa: str) -> dict[str, Any]:
    return {
        "available": False,
        "reason_fa": reason_fa,
        "status": "",
        "n_rows": 0,
        "generated_at_utc": "",
        "generated_jalali": "",
        "cutoff_epoch": None,
        "cutoff_jalali": "",
        "horizons": list(HORIZON_ORDER),
        "uniform_brier_baseline": None,
        "brier_edge_vs_uniform": None,
        "overall": _replay_metric_block({}),
        "by_horizon": {},
        "by_conflict_state": {
            name: _replay_metric_block({}) for name in CONFLICT_GROUPS
        },
        "conflict_mix": {},
        "schema_version": "",
        "n_v1_rows": 0,
        "v2_vs_v1": {},
        "models_comparison": {},
        "per_regime": {},
        "pod_ablations": {},
        "learned_weights_summary": {},
    }


def _load_replay(path: Path) -> dict[str, Any]:
    """Read ``pod_replay_10d_report.json`` (frozen 10-day OOS replay)."""

    document = _load_json(path)
    if not isinstance(document, Mapping):
        return _empty_replay(
            "گزارش ۱۰ روزهٔ آفلاین (pod_replay_10d_report.json) تولید نشده است."
        )

    generated_epoch = _epoch_from_iso(document.get("generated_at_utc"))
    cutoff_epoch = _safe_int(document.get("cutoff_epoch"), 0) or None

    raw_by_horizon = document.get("by_horizon")
    horizon_map = raw_by_horizon if isinstance(raw_by_horizon, Mapping) else {}
    ordered_horizons = list(HORIZON_ORDER)
    raw_horizons = document.get("horizons")
    if isinstance(raw_horizons, list):
        for item in raw_horizons:
            key = _clean_text(item)
            if key and key not in ordered_horizons:
                ordered_horizons.append(key)
    for key in horizon_map.keys():
        text = _clean_text(key)
        if text and text not in ordered_horizons:
            ordered_horizons.append(text)
    by_horizon: dict[str, dict[str, Any]] = {}
    for horizon in ordered_horizons:
        if horizon in horizon_map:
            by_horizon[horizon] = _replay_metric_block(horizon_map.get(horizon))

    raw_by_conflict = document.get("by_conflict_state")
    conflict_map = raw_by_conflict if isinstance(raw_by_conflict, Mapping) else {}
    by_conflict: dict[str, dict[str, Any]] = {}
    for name in CONFLICT_GROUPS:
        by_conflict[name] = _replay_metric_block(conflict_map.get(name))
    for key in conflict_map.keys():
        text = _clean_text(key)
        if text and text not in by_conflict:
            by_conflict[text] = _replay_metric_block(conflict_map.get(key))

    raw_mix = document.get("conflict_mix")
    conflict_mix: dict[str, int] = {}
    if isinstance(raw_mix, Mapping):
        for key, value in raw_mix.items():
            conflict_mix[_clean_text(key)] = _safe_int(value, 0)

    return {
        "available": True,
        "reason_fa": "",
        "status": _clean_text(document.get("status")),
        "n_rows": _safe_int(document.get("n_rows"), 0),
        "generated_at_utc": _clean_text(document.get("generated_at_utc")),
        "generated_jalali": _format_tehran_ts(generated_epoch)["jalali_dt"],
        "cutoff_epoch": cutoff_epoch,
        "cutoff_jalali": _format_tehran_ts(cutoff_epoch)["jalali_dt"],
        "horizons": ordered_horizons,
        "uniform_brier_baseline": _opt_float(document.get("uniform_brier_baseline")),
        "brier_edge_vs_uniform": _opt_float(document.get("brier_edge_vs_uniform")),
        "overall": _replay_metric_block(document.get("overall")),
        "by_horizon": by_horizon,
        "by_conflict_state": by_conflict,
        "conflict_mix": conflict_mix,
        "schema_version": _clean_text(document.get("schema_version")),
        "n_v1_rows": _safe_int(document.get("n_v1_rows"), 0),
        "v2_vs_v1": _normalize_v2_vs_v1(document.get("v2_vs_v1")),
        "models_comparison": _normalize_models_comparison(
            document.get("models_comparison")
        ),
        "per_regime": _normalize_per_regime(document.get("per_regime")),
        "pod_ablations": _normalize_pod_ablations(document.get("pod_ablations")),
        "learned_weights_summary": _normalize_learned_weights_summary(
            document.get("learned_weights_summary")
        ),
    }


def _empty_scoreboard() -> dict[str, Any]:
    return {
        "available": False,
        "lookback_hours": 0,
        "generated_jalali": "",
        "settled": 0,
        "pending_matured": 0,
        "overall": _replay_metric_block({}),
        "by_horizon": {},
        "by_conflict_state": {
            name: _replay_metric_block({}) for name in CONFLICT_GROUPS
        },
    }


def _load_scoreboard(path: Path) -> dict[str, Any]:
    """Read ``scoreboard.json`` (the 168h live window written by the orchestrator)."""

    document = _load_json(path)
    if not isinstance(document, Mapping):
        return _empty_scoreboard()
    generated_epoch = _epoch_from_iso(document.get("generated_at_utc"))
    raw_by_horizon = document.get("by_horizon")
    horizon_map = raw_by_horizon if isinstance(raw_by_horizon, Mapping) else {}
    raw_by_conflict = document.get("by_conflict_state")
    conflict_map = raw_by_conflict if isinstance(raw_by_conflict, Mapping) else {}
    return {
        "available": True,
        "lookback_hours": _safe_int(document.get("lookback_hours"), 0),
        "generated_jalali": _format_tehran_ts(generated_epoch)["jalali_dt"],
        "settled": _safe_int(document.get("settled"), 0),
        "pending_matured": _safe_int(document.get("pending_matured"), 0),
        "overall": _replay_metric_block(document.get("overall")),
        "by_horizon": {
            _clean_text(key): _replay_metric_block(value)
            for key, value in horizon_map.items()
            if _clean_text(key)
        },
        "by_conflict_state": {
            name: _replay_metric_block(conflict_map.get(name))
            for name in CONFLICT_GROUPS
        },
    }


def _base_payload(pod_dir: Path, lookback_hours: int) -> dict[str, Any]:
    """Fail-open payload shape shared by the unavailable and populated states."""

    return {
        "available": False,
        "reason_fa": "",
        "pod_dir": str(pod_dir),
        "schema_version": "",
        "generated_at_utc": "",
        "generated_jalali": "",
        "tick_epoch": None,
        "bus_tick_epoch": None,
        "ai_mode": AI_MODE_CPU,
        "ai_mode_raw": "",
        "ai_backend": "cpu",
        "ai_verified": 0,
        "ai_model": "",
        "gpu_latency_ms": 0.0,
        "peak_vram_mib": 0.0,
        "rejection_reasons": [],
        "headline_fa": "",
        "conflict_diagnosis_fa": "",
        "pod_latency_ms": 0.0,
        "market_regime": "",
        "market_regime_fa": "",
        "meta_model_version": "",
        "learned_pod_weights": {},
        "active_micro_patterns": [],
        "is_v2": False,
        "horizon_order": list(HORIZON_ORDER),
        "horizon_labels_fa": dict(HORIZON_LABELS_FA),
        "active_horizon": DEFAULT_ACTIVE_HORIZON,
        "pods_status": {},
        "market_snapshot": _build_market_snapshot({}),
        "pods": [],
        "horizons": {},
        "ledger": _empty_ledger(lookback_hours),
        "replay": _empty_replay(
            "گزارش ۱۰ روزهٔ آفلاین (pod_replay_10d_report.json) تولید نشده است."
        ),
        "scoreboard": _empty_scoreboard(),
        "news_intel": {"available": False},
        "shadow_bubble_herat": {"available": False},
        "p2_shadow": {"available": False},
        "weekly_post_mortem": {"available": False},
    }


def load_pod_scenarios_payload(
    pod_dir: Path | str | None = None, *, lookback_hours: int = 168
) -> dict[str, Any]:
    """Read-only payload for the ``/pod-scenarios`` command room (never raises)."""

    resolved = _resolve_pod_dir(pod_dir)
    lookback = max(int(lookback_hours), 1)
    payload = _base_payload(resolved, lookback)
    # The non-binding challenger + weekly post-mortem blocks are independent of
    # the Layer-1 scenario payload, so they load even when it is missing.
    payload["shadow_bubble_herat"] = _load_shadow_bubble_block(resolved)
    payload["p2_shadow"] = _load_p2_shadow_block(resolved)
    payload["weekly_post_mortem"] = _load_weekly_post_mortem_block(resolved)

    scenarios = _load_json(resolved / "scenarios_latest.json")
    if not isinstance(scenarios, Mapping):
        payload["reason_fa"] = (
            "خروجی زندهٔ اتاق فرمان پادها (scenarios_latest.json) تولید نشده یا خوانا نیست."
        )
        return payload

    payload["available"] = True
    payload["reason_fa"] = ""
    payload["schema_version"] = _clean_text(scenarios.get("schema_version"))
    tick_epoch = _safe_int(scenarios.get("tick_epoch"), 0) or None
    payload["tick_epoch"] = tick_epoch
    generated_iso = _clean_text(scenarios.get("generated_at_utc"))
    payload["generated_at_utc"] = generated_iso
    generated_jalali = _format_tehran_ts(_epoch_from_iso(generated_iso))["jalali_dt"]
    if not generated_jalali:
        generated_jalali = _format_tehran_ts(tick_epoch)["jalali_dt"]
    payload["generated_jalali"] = generated_jalali

    raw_layer2 = scenarios.get("layer2")
    layer2 = raw_layer2 if isinstance(raw_layer2, Mapping) else {}
    ai_verified = _safe_int(scenarios.get("ai_verified", layer2.get("ai_verified")), 0)
    ai_mode_raw = _clean_text(scenarios.get("ai_mode") or layer2.get("ai_mode"))
    ai_mode_upper = ai_mode_raw.upper()
    cloud_verified = ai_mode_upper.startswith("CLOUD_")
    ai_mode = (
        AI_MODE_GPU
        if ai_verified or ai_mode_upper == AI_MODE_GPU or cloud_verified
        else AI_MODE_CPU
    )
    if cloud_verified:
        if "DEEPSEEK" in ai_mode_upper:
            ai_backend = "cloud_deepseek"
        elif "GPT_LUNA" in ai_mode_upper:
            ai_backend = "cloud_gpt_luna"
        elif "CLAUDE_HAIKU" in ai_mode_upper:
            ai_backend = "cloud_claude_haiku"
        elif "GEMINI" in ai_mode_upper:
            ai_backend = "cloud_gemini"
        else:
            ai_backend = "cloud_ai"
    elif ai_mode == AI_MODE_GPU:
        ai_backend = "local_gpu"
    else:
        ai_backend = "cpu"
    payload["ai_mode"] = ai_mode
    payload["ai_mode_raw"] = ai_mode_raw
    payload["ai_backend"] = ai_backend
    payload["ai_verified"] = 1 if ai_verified else 0
    payload["ai_model"] = _clean_text(
        scenarios.get("ai_model") or layer2.get("ai_model")
    )
    payload["gpu_latency_ms"] = _safe_float(
        scenarios.get("gpu_latency_ms", layer2.get("gpu_latency_ms")), 0.0
    )
    payload["peak_vram_mib"] = _safe_float(
        scenarios.get("peak_vram_mib", layer2.get("peak_vram_mib")), 0.0
    )
    raw_reasons = scenarios.get("rejection_reasons", layer2.get("rejection_reasons"))
    payload["rejection_reasons"] = (
        [str(reason) for reason in raw_reasons] if isinstance(raw_reasons, list) else []
    )
    payload["pod_latency_ms"] = _safe_float(scenarios.get("pod_latency_ms"), 0.0)
    payload["market_snapshot"] = _build_market_snapshot(
        scenarios.get("market_snapshot")
    )

    horizons = _normalize_horizons(scenarios)
    active_horizon = _resolve_active_horizon(horizons)
    active_block = horizons.get(active_horizon, {})
    payload["horizons"] = horizons
    payload["active_horizon"] = active_horizon
    market_snapshot = payload["market_snapshot"]

    learned_weights = _clean_weights(active_block.get("learned_pod_weights"))
    if not learned_weights:
        for horizon in list(HORIZON_ORDER) + [
            key for key in horizons if key not in HORIZON_ORDER
        ]:
            block_weights = _clean_weights(
                (horizons.get(horizon) or {}).get("learned_pod_weights")
            )
            if block_weights:
                learned_weights = block_weights
                break

    regime_code = (
        _clean_text(active_block.get("market_regime"))
        or _clean_text(scenarios.get("market_regime"))
        or _clean_text(market_snapshot.get("market_regime"))
    ).upper()
    regime_fa = _regime_label_fa(
        regime_code,
        _clean_text(active_block.get("market_regime_fa"))
        or _clean_text(scenarios.get("market_regime_fa"))
        or _clean_text(market_snapshot.get("market_regime_fa")),
    )
    payload["market_regime"] = regime_code
    payload["market_regime_fa"] = regime_fa
    payload["meta_model_version"] = (
        _clean_text(active_block.get("meta_model_version"))
        or _clean_text(scenarios.get("meta_model_version"))
        or "layer1_v1"
    )
    payload["learned_pod_weights"] = learned_weights
    micro_patterns = _clean_text_list(active_block.get("active_micro_patterns"))
    if not micro_patterns:
        micro_patterns = _clean_text_list(scenarios.get("active_micro_patterns"))
    if not micro_patterns:
        micro_patterns = list(market_snapshot.get("active_patterns") or [])
    payload["active_micro_patterns"] = micro_patterns

    payload["headline_fa"] = (
        _clean_text(scenarios.get("headline_fa"))
        or _clean_text(active_block.get("summary_fa"))
        or _clean_text(active_block.get("trader_note_fa"))
    )
    payload["conflict_diagnosis_fa"] = _clean_text(
        scenarios.get("conflict_diagnosis_fa")
    ) or _clean_text(active_block.get("trader_note_fa"))

    raw_pods_status = scenarios.get("pods_status")
    pods_status: dict[str, str] = {}
    if isinstance(raw_pods_status, Mapping):
        for name, status in raw_pods_status.items():
            pods_status[_clean_text(name)] = _clean_text(status).upper()

    bus_document = _load_json(resolved / "pod_bus_latest.json")
    bus_map = bus_document if isinstance(bus_document, Mapping) else {}
    raw_health = bus_map.get("health")
    health_rows = raw_health if isinstance(raw_health, list) else []
    raw_signals = bus_map.get("signals")
    signal_rows = raw_signals if isinstance(raw_signals, list) else []
    bus_tick = _safe_int(bus_map.get("tick_epoch"), 0) or None

    if not signal_rows or not health_rows:
        sqlite_bus = _load_signal_bus(resolved / "signal_bus.sqlite3")
        if not signal_rows:
            signal_rows = list(sqlite_bus.get("signals") or [])
        if not health_rows:
            health_rows = list(sqlite_bus.get("health") or [])
        if bus_tick is None:
            bus_tick = sqlite_bus.get("tick_epoch")

    payload["bus_tick_epoch"] = bus_tick
    payload["pods_status"] = pods_status or {
        _clean_text(row.get("pod_name")): _clean_text(row.get("status")).upper()
        for row in health_rows
        if isinstance(row, Mapping) and _clean_text(row.get("pod_name"))
    }
    payload["pods"] = _build_pods(
        health_rows,
        signal_rows,
        active_horizon=active_horizon,
        schema_version=payload["schema_version"],
        pods_status=pods_status,
        learned_pod_weights=learned_weights,
    )
    payload["is_v2"] = bool(
        _clean_text(payload["schema_version"]).lower() == POD_SCHEMA_V2
        or learned_weights
        or any(pod.get("pod_name") in V2_ONLY_POD_NAMES for pod in payload["pods"])
        or any(bool(block.get("market_regime")) for block in horizons.values())
    )

    payload["ledger"] = _load_ledger(
        resolved / "scenario_ledger.sqlite3", lookback_hours=lookback
    )
    payload["replay"] = _load_replay(resolved / "pod_replay_10d_report.json")
    payload["scoreboard"] = _load_scoreboard(resolved / "scoreboard.json")
    news_db = resolved / "news_intel.sqlite3"
    if news_db.exists():
        from core.market_intelligence.news_intel import build_news_dashboard_summary

        payload["news_intel"] = build_news_dashboard_summary(news_db)
    else:
        payload["news_intel"] = {"available": False}
    return payload


def _load_shadow_bubble_block(pod_dir: Path) -> dict[str, Any]:
    """Non-binding challenger block: latest JSON first, DB summary as fallback."""

    raw = _load_json(pod_dir / "shadow_bubble_herat_latest.json")
    if isinstance(raw, Mapping) and raw.get("available") is not None:
        return dict(raw)
    try:
        from core.market_intelligence.shadow_bubble_herat_predictor import (
            build_shadow_bubble_dashboard_summary,
        )

        return build_shadow_bubble_dashboard_summary(
            pod_dir / "shadow_bubble_herat.sqlite3"
        )
    except Exception:  # noqa: BLE001 - the dashboard must never break on challengers
        return {"available": False}


def _load_p2_shadow_block(pod_dir: Path) -> dict[str, Any]:
    """P2 structural shadow block: latest JSON first, DB summary as fallback."""

    raw = _load_json(pod_dir / "p2_shadow_latest.json")
    if isinstance(raw, Mapping) and raw.get("available") is not None:
        return dict(raw)
    try:
        from core.market_intelligence.pod_orchestrator.central_p2_shadow import (
            build_p2_shadow_dashboard_summary,
        )

        return build_p2_shadow_dashboard_summary(pod_dir / "p2_shadow_ledger.sqlite3")
    except Exception:  # noqa: BLE001 - the dashboard must never break on P2
        return {"available": False}


def _load_weekly_post_mortem_block(pod_dir: Path) -> dict[str, Any]:
    """Weekly post-mortem block (`weekly_post_mortem_latest.json`), fail-open."""

    raw = _load_json(pod_dir / "weekly_post_mortem_latest.json")
    if isinstance(raw, Mapping):
        return dict(raw)
    return {"available": False}











