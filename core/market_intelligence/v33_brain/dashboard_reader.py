"""Pure-stdlib read-only V3.3 Master Brain dashboard reader and renderer.

This module is intentionally **100% Python standard library** (plus the local
``v33_brain.contracts`` constants module, which is itself stdlib-only).  It is
safe to import from ``apps/coin_rate_estimator/live_server.py`` under the
lightweight Market Data virtualenv where ``numpy``/``torch``/``lightgbm`` are
never installed.

Every read of ``master_v33_brain.sqlite3`` is strictly read-only
(``file:...?mode=ro`` with ``uri=True`` + ``PRAGMA query_only``).  Missing,
partial, or corrupt JSON/SQLite inputs fail open into clean Persian RTL
fallback panels instead of raising.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
import html
import json
import math
from pathlib import Path
import sqlite3
from typing import Any

from .chart_series import build_v33_quad_charts_payload
from .contracts import (
    DEFAULT_ABSHODEH_DESK_DB,
    DEFAULT_HERAT_DESK_DB,
    DEFAULT_MASTER_BRAIN_DB,
    DEFAULT_OHLCV_DB,
    DEFAULT_V33_LATEST_JSON,
    DEFAULT_XAU_DESK_DB,
    ENGINE_VERSION,
    TEHRAN_TZ,
)

__all__ = [
    "V33_DASHBOARD_CSS",
    "V33_QUAD_CHARTS_CSS",
    "V33_QUAD_CHARTS_JS",
    "build_v33_bubble_shadow_json",
    "build_v33_pod_scenarios_json",
    "load_v33_master_snapshot",
    "render_v33_bubble_shadow_panel",
    "render_v33_gold_intelligence_panel",
    "render_v33_pod_scenarios_page",
    "render_v33_quad_charts_section",
    "render_v33_workspace_pills",
]

# ---------------------------------------------------------------------------
# Constants (display-only; shared contracts live in ``contracts.py``)
# ---------------------------------------------------------------------------

HORIZON_ORDER: tuple[str, ...] = ("30m", "60m", "120m", "240m")
HORIZON_LABELS_FA: dict[str, str] = {
    "30m": "۳۰ دقیقه",
    "60m": "۱ ساعت",
    "120m": "۲ ساعت",
    "240m": "۴ ساعت",
}
DESK_ORDER: tuple[str, ...] = ("HERAT", "XAU", "ABSHODEH")
DESK_LABELS_FA: dict[str, str] = {
    "HERAT": "میز دلار هرات",
    "XAU": "میز اونس جهانی",
    "ABSHODEH": "میز حباب آب‌شده",
}
POD_ORDER: tuple[str, ...] = ("pod1", "pod2", "pod3", "pod4")
POD_LABELS_FA: dict[str, str] = {
    "pod1": "پاد ۱",
    "pod2": "پاد ۲",
    "pod3": "پاد ۳",
    "pod4": "پاد ۴",
}
DIRECTION_LABELS_FA: dict[str, str] = {
    "UP": "صعودی ↑",
    "DOWN": "نزولی ↓",
    "ABSTAIN": "صبر (بدون سیگنال قطعی)",
}
DIRECTION_SHORT_FA: dict[str, str] = {
    "UP": "صعودی",
    "DOWN": "نزولی",
    "ABSTAIN": "صبر",
}
DIRECTION_CLASSES: dict[str, str] = {
    "UP": "mg-dir-up",
    "DOWN": "mg-dir-down",
    "ABSTAIN": "mg-dir-abstain",
}
DEFAULT_LABELS_FA: dict[str, str] = {
    "UP": "صعودی",
    "DOWN": "نزولی",
    "ABSTAIN": "احتیاط / عدم قطعیت",
    "FLAT": "خنثی",
    "weekend_closed": "بازار جهانی طلا تعطیل است",
    "fallback": "بازگشت ایمن به موتور عددی M2 و سیگنال جهت‌دار C4/C8",
}
FALLBACK_HEADING_FA = "هوش مصنوعی آب‌شده — در حال اتصال به مغز مرکزی V3.3"
FALLBACK_BODY_FA = (
    "مدل‌های قدیمی و موازی حذف شدند؛ ساختار یکپارچهٔ ۳ میز هرات، آب‌شده و اونس "
    "V3.3 به‌عنوان مدل اصلی جایگزین می‌شود."
)
XAU_WEEKEND_BADGE_FA = "تعطیل آخر هفته"
SNAPSHOT_STALE_AFTER_SECONDS = 1800.0
NO_DATA_TOKEN = "—"
FA_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")

# Workstream E2: 4-panel V3.3 quad charts (pure stdlib HTML/CSS/canvas UI).
V33_QUAD_HORIZON_OPTIONS: tuple[tuple[str, str], ...] = (
    ("30m", "۳۰ دقیقه"),
    ("60m", "۶۰ دقیقه"),
    ("120m", "۱۲۰ دقیقه"),
    ("240m", "۲۴۰ دقیقه"),
)
V33_QUAD_HOURS_OPTIONS: tuple[tuple[str, str], ...] = (
    ("12", "۱۲ ساعت"),
    ("24", "۲۴ ساعت"),
    ("48", "۴۸ ساعت"),
    ("72", "۷۲ ساعت"),
    ("168", "۷ روز"),
)
V33_QUAD_BUBBLE_UNIT_OPTIONS: tuple[tuple[str, str], ...] = (
    ("toman", "تومان"),
    ("bps", "bps"),
)
V33_QUAD_PANEL_SPECS: tuple[tuple[str, str, str, str, str], ...] = (
    (
        "herat_usd",
        "v33-chart-herat",
        "پنل ۱ · بالا",
        "۱) میز دلار هرات — نرخ و جهت دلار هرات (تومان)",
        "اسپات دلار هرات و پیش‌بینی عددی میز",
    ),
    (
        "xau_ounce",
        "v33-chart-xau",
        "پنل ۲",
        "۲) میز اونس جهانی — نرخ و جهت XAUUSD ($)",
        "اونس جهانی طلا و بازه‌های تعطیل آخر هفته",
    ),
    (
        "abshodeh_bubble",
        "v33-chart-abshodeh-bubble",
        "پنل ۳",
        "۳) میز حباب آبشده — مقدار و جهت خالص حباب (بدون قیمت)",
        "فقط حباب خالص (اختلاف آب‌شده با برابری)؛ رشد حباب ▲ / تخلیه حباب ▼ / صبر ⏸ · بدون قیمت",
    ),
    (
        "master_price",
        "v33-chart-master",
        "پنل ۴ · پایین (نمودار کلی)",
        "۴) نمودار کلی — مغز مرکزی V3.3 (قیمت و جهت کلی آبشده · تومان)",
        "اسپات آب‌شده و پیش‌بینی ترکیبی M2 + گیت جهت‌دار C4/C8",
    ),
)

# ---------------------------------------------------------------------------
# Small formatting helpers
# ---------------------------------------------------------------------------


def _mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _esc(value: Any, default: str = NO_DATA_TOKEN) -> str:
    text = str(value).strip() if value is not None else ""
    return html.escape(text or default, quote=True)


def _first_number(*values: Any) -> float | None:
    for value in values:
        if value is None or isinstance(value, bool):
            continue
        try:
            numeric = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(numeric):
            return numeric
    return None


def fa_number(value: Any, *, decimals: int = 0) -> str:
    """Format a number with thousands separators and Persian digits."""

    numeric = _first_number(value)
    if numeric is None:
        return NO_DATA_TOKEN
    return f"{numeric:,.{max(0, int(decimals))}f}".translate(FA_DIGITS)


def fa_signed(value: Any, *, decimals: int = 1) -> str:
    """Signed Persian number (``+۳.۴`` / ``-۲.۱``)."""

    numeric = _first_number(value)
    if numeric is None:
        return NO_DATA_TOKEN
    body = f"{abs(numeric):,.{max(0, int(decimals))}f}".translate(FA_DIGITS)
    if numeric > 0:
        return "+" + body
    if numeric < 0:
        return "-" + body
    return body


def fa_percent(value: Any, *, decimals: int = 1) -> str:
    """Format a 0..1 fraction (or already-percent value) as Persian percent."""

    numeric = _first_number(value)
    if numeric is None:
        return NO_DATA_TOKEN
    percent = numeric * 100.0 if abs(numeric) <= 1.5 else numeric
    return fa_number(percent, decimals=decimals) + "٪"


def _parse_utc(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value or "").strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _age_seconds(generated_at_utc: Any, now_utc: datetime | None = None) -> float | None:
    parsed = _parse_utc(generated_at_utc)
    if parsed is None:
        return None
    moment = now_utc or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    delta = (moment.astimezone(timezone.utc) - parsed).total_seconds()
    return max(0.0, delta)


_JALALI_MONTHS_FA: tuple[str, ...] = (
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


def _gregorian_to_jalali(gy: int, gm: int, gd: int) -> tuple[int, int, int]:
    """Pure-stdlib exact Gregorian-to-Shamsi (Jalali) date conversion."""

    g_d_m = (0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334)
    gy2 = gy + 1 if gm > 2 else gy
    days = (
        355666
        + (365 * gy)
        + ((gy2 + 3) // 4)
        - ((gy2 + 99) // 100)
        + ((gy2 + 399) // 400)
        + gd
        + g_d_m[gm - 1]
    )
    jy = -1595 + (33 * (days // 12053))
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
    return (jy, jm, jd)


def _format_shamsi_dt(dt_local: datetime) -> str:
    jy, jm, jd = _gregorian_to_jalali(dt_local.year, dt_local.month, dt_local.day)
    return f"{jy:04d}/{jm:02d}/{jd:02d} {dt_local.hour:02d}:{dt_local.minute:02d}".translate(
        FA_DIGITS
    )


def _tehran_timestamp(snapshot: Mapping[str, Any]) -> str:
    parsed = _parse_utc(snapshot.get("generated_at_utc"))
    if parsed is not None:
        return _format_shamsi_dt(parsed.astimezone(TEHRAN_TZ))
    origin_tehran = str(snapshot.get("origin_tehran") or "").strip()
    if origin_tehran:
        try:
            local = datetime.fromisoformat(origin_tehran[:16].replace(" ", "T"))
            return _format_shamsi_dt(local)
        except ValueError:
            return origin_tehran[:16].translate(FA_DIGITS)
    return NO_DATA_TOKEN


def _age_minutes_text(age_minutes: Any) -> str:
    numeric = _first_number(age_minutes)
    if numeric is None:
        return NO_DATA_TOKEN
    if numeric < 1.0:
        return "کمتر از ۱ دقیقه"
    return fa_number(numeric, decimals=0) + " دقیقه"


# ---------------------------------------------------------------------------
# Read-only snapshot loading
# ---------------------------------------------------------------------------


def _empty_db_summary() -> dict[str, Any]:
    return {
        "available": False,
        "status": "UNAVAILABLE",
        "total_settled": 0,
        "price_valid": 0,
        "bubble_valid": 0,
        "origins_settled": 0,
        "latest_target_epoch": None,
        "by_horizon": {},
    }


def _load_db_summary(master_db_path: Path | str) -> dict[str, Any]:
    """Lightweight read-only summary of ``master_settled_outcomes``."""

    summary = _empty_db_summary()
    try:
        path = Path(master_db_path)
        if not path.is_file():
            return summary
        uri = path.resolve().as_uri() + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=1.0)
        try:
            connection.execute("PRAGMA query_only = ON")
            row = connection.execute(
                "SELECT COUNT(*), "
                "COALESCE(SUM(is_price_valid), 0), "
                "COALESCE(SUM(is_bubble_valid), 0), "
                "COUNT(DISTINCT origin_epoch), "
                "MAX(target_epoch) "
                "FROM master_settled_outcomes"
            ).fetchone()
            by_horizon: dict[str, int] = {}
            for horizon_min, count in connection.execute(
                "SELECT horizon_min, COUNT(*) FROM master_settled_outcomes "
                "GROUP BY horizon_min"
            ):
                try:
                    by_horizon[str(int(horizon_min))] = int(count)
                except (TypeError, ValueError):
                    continue
        finally:
            connection.close()
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return summary
    if not row:
        return summary
    summary.update(
        {
            "available": True,
            "status": "OK",
            "total_settled": int(row[0] or 0),
            "price_valid": int(row[1] or 0),
            "bubble_valid": int(row[2] or 0),
            "origins_settled": int(row[3] or 0),
            "latest_target_epoch": int(row[4]) if row[4] is not None else None,
            "by_horizon": by_horizon,
        }
    )
    return summary


def load_v33_master_snapshot(
    latest_json_path: Path | str = DEFAULT_V33_LATEST_JSON,
    master_db_path: Path | str = DEFAULT_MASTER_BRAIN_DB,
) -> dict[str, Any]:
    """Read ``v33_master_latest.json`` plus a lightweight RO DB summary.

    Missing, empty, non-object, or corrupt JSON fails open to a deterministic
    ``{"available": False, "status": "MIGRATED_TO_V33", ...}`` document.
    """

    db_summary = _load_db_summary(master_db_path)
    fallback: dict[str, Any] = {
        "available": False,
        "status": "MIGRATED_TO_V33",
        "reason_fa": "دادهٔ مغز مرکزی V3.3 هنوز در دسترس نیست؛ در حال اتصال.",
        "generated_at_utc": None,
        "age_seconds": None,
        "age_minutes": None,
        "is_stale": True,
        "fresh": False,
        "master_horizons": {},
        "desks": {},
        "scorecard": {},
        "labels_fa": dict(DEFAULT_LABELS_FA),
        "db_summary": db_summary,
    }
    try:
        raw = Path(latest_json_path).read_text(encoding="utf-8")
        parsed = json.loads(raw)
    except (OSError, ValueError, TypeError):
        return fallback
    if not isinstance(parsed, Mapping):
        return fallback

    snapshot = dict(parsed)
    snapshot["available"] = True
    snapshot["status"] = "ACTIVE_V33"
    age_seconds = _age_seconds(snapshot.get("generated_at_utc"))
    snapshot["age_seconds"] = (
        round(age_seconds, 3) if age_seconds is not None else None
    )
    snapshot["age_minutes"] = (
        round(age_seconds / 60.0, 3) if age_seconds is not None else None
    )
    is_stale = (
        age_seconds is not None and age_seconds > SNAPSHOT_STALE_AFTER_SECONDS
    )
    snapshot["is_stale"] = bool(is_stale)
    snapshot["fresh"] = not is_stale
    snapshot["db_summary"] = db_summary
    return snapshot


def _snapshot_available(snapshot: Any) -> bool:
    if not isinstance(snapshot, Mapping):
        return False
    if "available" in snapshot:
        return bool(snapshot.get("available"))
    return any(
        key in snapshot
        for key in (
            "master_horizons",
            "desks",
            "abshodeh_spot_toman",
            "schema_version",
            "generated_at_utc",
        )
    )


def _resolve_snapshot(
    snapshot: Any,
    latest_json_path: Path | str,
    master_db_path: Path | str,
) -> Mapping[str, Any]:
    if snapshot is None:
        return load_v33_master_snapshot(
            latest_json_path=latest_json_path,
            master_db_path=master_db_path,
        )
    return snapshot if isinstance(snapshot, Mapping) else {}


# ---------------------------------------------------------------------------
# Shared horizon / desk extraction and safe JSON whitelists
# ---------------------------------------------------------------------------


def _horizon_entry(horizons: Any, key: str) -> dict[str, Any]:
    if not isinstance(horizons, Mapping):
        return {}
    candidates = [key]
    if key.endswith("m"):
        candidates.append(key[:-1])
    else:
        candidates.append(key + "m")
    for candidate in candidates:
        entry = horizons.get(candidate)
        if isinstance(entry, Mapping):
            return dict(entry)
    return {}


def _direction_code(direction: Any) -> str:
    code = str(direction or "").strip().upper()
    if code in ("UP", "DOWN"):
        return code
    return "ABSTAIN"


def _entry_direction_code(entry: Mapping[str, Any]) -> str:
    direction = entry.get("direction")
    if direction is None:
        direction = _mapping(entry.get("c4_c8")).get("direction")
    if direction is None:
        direction = _mapping(entry.get("m2")).get("direction")
    return _direction_code(direction)


def _safe_horizon(entry: Mapping[str, Any] | None) -> dict[str, Any]:
    entry = _mapping(entry)
    out: dict[str, Any] = {}
    for key in (
        "horizon_min",
        "label_fa",
        "summary_fa",
        "pred_log_bps",
        "pred_return_log_bps",
        "pred_price_toman",
        "pred_delta_toman",
        "q10_log_bps",
        "q50_log_bps",
        "q90_log_bps",
        "p10_toman",
        "p50_toman",
        "p90_toman",
        "sigma_bps",
        "confidence",
        "m2_confidence",
        "m2_direction",
        "direction",
        "direction_fa",
        "abstain_reason",
    ):
        if key in entry:
            out[key] = entry.get(key)
    m2 = entry.get("m2")
    if isinstance(m2, Mapping):
        out["m2"] = {
            key: m2.get(key)
            for key in (
                "model_name",
                "direction",
                "pred_log_bps",
                "pred_price_toman",
                "pred_delta_toman",
                "q10_log_bps",
                "q50_log_bps",
                "q90_log_bps",
                "p10_toman",
                "p50_toman",
                "p90_toman",
                "sigma_bps",
                "prob_up",
                "prob_range",
                "prob_down",
                "confidence",
                "herat_contrib_bps",
                "xau_contrib_bps",
                "bubble_contrib_bps",
            )
            if key in m2
        }
    c4_c8 = entry.get("c4_c8")
    if isinstance(c4_c8, Mapping):
        out["c4_c8"] = {
            key: c4_c8.get(key)
            for key in (
                "model_name",
                "direction",
                "direction_fa",
                "p_up",
                "p_down",
                "p_flat",
                "confidence",
                "margin",
                "abstain_reason",
            )
            if key in c4_c8
        }
    combo_b = entry.get("combo_b")
    if isinstance(combo_b, Mapping):
        out["combo_b"] = {
            key: combo_b.get(key)
            for key in (
                "active",
                "model_name",
                "pred_log_bps",
                "pred_price_toman",
                "pred_delta_toman",
                "direction",
                "confidence",
                "q10_log_bps",
                "q50_log_bps",
                "q90_log_bps",
                "reason_fa",
                "fallback_to",
                "status",
            )
            if key in combo_b
        }
    return out


def _safe_verdict(entry: Mapping[str, Any] | None) -> dict[str, Any]:
    entry = _mapping(entry)
    return {
        key: entry.get(key)
        for key in (
            "origin_epoch",
            "horizon_min",
            "model_name",
            "direction",
            "pred_bps",
            "pred_return_bps",
            "pred_delta",
            "q10_bps",
            "q50_bps",
            "q90_bps",
            "sigma_bps",
            "confidence",
            "regime_tag",
            "expires_epoch",
            "ttl_sec",
        )
        if key in entry
    }


def _safe_desk(desk_key: str, desk: Mapping[str, Any] | None) -> dict[str, Any]:
    desk = _mapping(desk)
    head = _mapping(desk.get("desk_head"))
    verdicts = _mapping(head.get("verdict"))
    pods = _mapping(desk.get("pods"))
    meta = _mapping(desk.get("meta"))
    safe_pods: dict[str, Any] = {}
    for pod_key in POD_ORDER:
        pod = pods.get(pod_key)
        if not isinstance(pod, Mapping):
            continue
        pod_horizons = _mapping(pod.get("horizons"))
        safe_pods[pod_key] = {
            "pod_key": pod_key,
            "label_fa": POD_LABELS_FA[pod_key],
            "health": pod.get("health"),
            "horizons": {
                horizon_min: _safe_verdict(
                    _horizon_entry(pod_horizons, horizon_min + "m")
                )
                for horizon_min in ("30", "60", "120", "240")
                if _horizon_entry(pod_horizons, horizon_min + "m")
            },
        }
    return {
        "desk_key": str(desk.get("desk_key") or desk_key),
        "label_fa": DESK_LABELS_FA.get(desk_key, desk_key),
        "spot_price": desk.get("spot_price"),
        "is_weekend_closed": bool(desk.get("is_weekend_closed")),
        "split_tag": desk.get("split_tag"),
        "desk_head": {
            "used_llm": bool(head.get("used_llm")),
            "tier": head.get("tier"),
            "health": head.get("health"),
            "reason_fa": head.get("reason_fa") or "",
            "verdict": {
                horizon_min: _safe_verdict(
                    _horizon_entry(verdicts, horizon_min + "m")
                )
                for horizon_min in ("30", "60", "120", "240")
                if _horizon_entry(verdicts, horizon_min + "m")
            },
            "combo_b": {
                horizon_min: _safe_verdict(
                    _horizon_entry(_mapping(head.get("combo_b")), horizon_min + "m")
                )
                for horizon_min in ("30", "60", "120", "240")
                if _horizon_entry(_mapping(head.get("combo_b")), horizon_min + "m")
            },
        },
        "pods": safe_pods,
        "pod_health": dict(desk.get("pod_health") or {}),
        "meta": {
            "news_active": meta.get("news_active"),
            "macro_active": meta.get("macro_active"),
        },
    }


def _safe_scorecard(scorecard: Mapping[str, Any] | None) -> dict[str, Any]:
    scorecard = _mapping(scorecard)
    out: dict[str, Any] = {}
    for key in (
        "n_settled",
        "settled_count",
        "n_price_valid",
        "n_bubble_valid",
        "n_origins_settled",
        "latest_target_epoch",
        "n_dir_eval",
        "dir_hit_rate_recent",
        "mae_bps_recent",
        "recent_window",
        "as_of_epoch",
    ):
        if key in scorecard:
            out[key] = scorecard.get(key)
    by_horizon = scorecard.get("by_horizon")
    if isinstance(by_horizon, Mapping):
        safe_by_horizon: dict[str, Any] = {}
        for horizon_key, value in by_horizon.items():
            if not isinstance(value, Mapping):
                continue
            safe_by_horizon[str(horizon_key)] = {
                key: value.get(key)
                for key in ("n_settled", "n_dir_eval", "dir_hit_rate", "mae_bps")
                if key in value
            }
        out["by_horizon"] = safe_by_horizon
    return out


def _safe_db_summary(value: Any) -> dict[str, Any]:
    summary = _mapping(value)
    if not summary:
        return _empty_db_summary()
    return {
        "available": bool(summary.get("available")),
        "status": summary.get("status", "UNAVAILABLE"),
        "total_settled": summary.get("total_settled", 0),
        "price_valid": summary.get("price_valid", 0),
        "bubble_valid": summary.get("bubble_valid", 0),
        "origins_settled": summary.get("origins_settled", 0),
        "latest_target_epoch": summary.get("latest_target_epoch"),
        "by_horizon": dict(_mapping(summary.get("by_horizon"))),
    }


def _safe_labels(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    labels = _mapping(snapshot.get("labels_fa"))
    merged = dict(DEFAULT_LABELS_FA)
    for key, value in labels.items():
        merged[str(key)] = value
    return merged


def _derive_pod_scenarios_base(bubble_shadow_path: str) -> str:
    cleaned = (bubble_shadow_path or "").rstrip("/")
    if cleaned.endswith("/bubble-shadow"):
        prefix = cleaned[: -len("/bubble-shadow")]
        return (prefix or "") + "/pod-scenarios"
    return "/pod-scenarios"


# ---------------------------------------------------------------------------
# HTML fragments
# ---------------------------------------------------------------------------


def _render_gold_fallback() -> str:
    return (
        '<section id="melted-gold-center" class="mg-root" aria-labelledby="mg-title">'
        '<div class="mg-transition-grid">'
        f'<h2 id="mg-title">{FALLBACK_HEADING_FA}</h2>'
        f'<p>{FALLBACK_BODY_FA}</p>'
        '<a class="mg-v33-charts-cta" href="#bubble-shadow">'
        "مشاهده نمودار ۴ بخشی عملکرد و پیش‌بینی V3.3 ↗</a>"
        "</div>"
        "</section>"
    )


def _render_scorecard_grid(scorecard: Mapping[str, Any] | None) -> str:
    score = _mapping(scorecard)
    hit_rate = _first_number(score.get("dir_hit_rate_recent"))
    settled = _first_number(score.get("n_settled"), score.get("settled_count"))
    mae = _first_number(score.get("mae_bps_recent"))
    dir_eval = _first_number(score.get("n_dir_eval"))
    return (
        '<div class="mg-score-grid">'
        '<div class="mg-score-card"><span>نرخ دقت واقعی</span>'
        f'<strong>{fa_percent(hit_rate)}</strong></div>'
        '<div class="mg-score-card"><span>تعداد تسویه‌شده</span>'
        f'<strong>{fa_number(settled)}</strong></div>'
        '<div class="mg-score-card"><span>خطای میانگین</span>'
        f'<strong>{fa_number(mae, decimals=1)} <small>bps</small></strong></div>'
        '<div class="mg-score-card"><span>ارزیابی جهت</span>'
        f'<strong>{fa_number(dir_eval)}</strong></div>'
        "</div>"
    )


def _render_desk_card(desk_key: str, desk: Mapping[str, Any] | None) -> str:
    desk = _mapping(desk)
    label = DESK_LABELS_FA.get(desk_key, desk_key)
    spot = _first_number(desk.get("spot_price"))
    if desk_key == "XAU":
        spot_text = f"{fa_number(spot, decimals=2)} دلار"
    else:
        spot_text = f"{fa_number(spot)} تومان"
    closed_badge = (
        f"<span class='bs-v33-closed'>{XAU_WEEKEND_BADGE_FA}</span>"
        if bool(desk.get("is_weekend_closed"))
        else ""
    )
    head = _mapping(desk.get("desk_head"))
    verdicts = _mapping(head.get("verdict"))
    head_rows: list[str] = []
    for horizon_key in HORIZON_ORDER:
        verdict = _horizon_entry(verdicts, horizon_key)
        if not verdict:
            continue
        code = _entry_direction_code(verdict)
        head_rows.append(
            "<li>"
            f"<span>{HORIZON_LABELS_FA[horizon_key]}</span>"
            f"<strong class='bs-v33-dir {DIRECTION_CLASSES[code]}'>"
            f"{DIRECTION_LABELS_FA[code]}</strong>"
            f"<em>{fa_signed(_first_number(verdict.get('pred_bps')), decimals=1)}"
            " <small>bps</small></em>"
            "</li>"
        )
    head_html = (
        "<ul class='bs-v33-horizon-list'>" + "".join(head_rows) + "</ul>"
        if head_rows
        else "<p class='bs-v33-muted'>سیگنال سرِ میز در دسترس نیست.</p>"
    )
    pods = _mapping(desk.get("pods"))
    pod_cards: list[str] = []
    for pod_key in POD_ORDER:
        pod = pods.get(pod_key)
        if not isinstance(pod, Mapping):
            continue
        pod_horizons = _mapping(pod.get("horizons"))
        rows: list[str] = []
        for horizon_key in HORIZON_ORDER:
            entry = _horizon_entry(pod_horizons, horizon_key)
            if not entry:
                continue
            code = _entry_direction_code(entry)
            confidence = _first_number(entry.get("confidence"))
            rows.append(
                "<li>"
                f"<span>{HORIZON_LABELS_FA[horizon_key]}</span>"
                f"<strong class='bs-v33-dir {DIRECTION_CLASSES[code]}'>"
                f"{DIRECTION_LABELS_FA[code]}</strong>"
                f"<em>{fa_signed(_first_number(entry.get('pred_bps')), decimals=1)}"
                " <small>bps</small></em>"
                f"<small class='bs-v33-conf'>اطمینان {fa_percent(confidence)}</small>"
                "</li>"
            )
        pod_cards.append(
            f"<article class='bs-v33-pod' data-bs-pod='{pod_key}'>"
            "<header>"
            f"<h4>{POD_LABELS_FA[pod_key]}</h4>"
            f"<span class='bs-badge'>سلامت: {_esc(pod.get('health'), 'OK')}</span>"
            "</header>"
            "<ul class='bs-v33-horizon-list'>"
            + (
                "".join(rows)
                if rows
                else "<li class='bs-v33-muted'>افق‌ها در دسترس نیستند.</li>"
            )
            + "</ul>"
            "</article>"
        )
    pods_html = (
        "<div class='bs-v33-pods'>" + "".join(pod_cards) + "</div>"
        if pod_cards
        else "<p class='bs-v33-muted'>پادهای این میز در دسترس نیستند.</p>"
    )
    return (
        f"<article class='bs-v33-desk' data-bs-desk='{desk_key}'>"
        "<header class='bs-v33-desk-head'>"
        f"<h3>{label}</h3>"
        f"<span class='bs-v33-spot'>{spot_text} {closed_badge}</span>"
        f"<span class='bs-badge'>تیر: {_esc(head.get('tier'))} · "
        f"سلامت: {_esc(head.get('health'))}</span>"
        "</header>"
        "<section class='bs-v33-desk-section'>"
        "<h4>اجماع سرِ میز (Desk Head)</h4>"
        f"{head_html}"
        "</section>"
        "<section class='bs-v33-desk-section'>"
        "<h4>۴ پاد تخصصی میز</h4>"
        f"{pods_html}"
        "</section>"
        "</article>"
    )


def _render_gold_horizon_card(
    horizon_key: str, entry: Mapping[str, Any]
) -> str:
    code = _entry_direction_code(entry)
    c4_c8 = _mapping(entry.get("c4_c8"))
    confidence = _first_number(c4_c8.get("confidence"), entry.get("confidence"))
    delta = _first_number(
        entry.get("pred_return_log_bps"), entry.get("pred_log_bps")
    )
    p10 = _first_number(entry.get("p10_toman"))
    p90 = _first_number(entry.get("p90_toman"))
    middle = _first_number(entry.get("p50_toman"), entry.get("pred_price_toman"))
    abstain_reason = str(entry.get("abstain_reason") or "").strip()
    reason_html = (
        f"<small class='mg-reason'>دلیل احتیاط: {_esc(abstain_reason)}</small>"
        if code == "ABSTAIN" and abstain_reason
        else ""
    )
    return (
        f"<article class='mg-horizon-card' data-mg-horizon='{horizon_key}'>"
        "<header class='mg-horizon-head'>"
        f"<h3>{HORIZON_LABELS_FA[horizon_key]}</h3>"
        f"<span class='mg-dir {DIRECTION_CLASSES[code]}'>"
        f"{DIRECTION_LABELS_FA[code]}</span>"
        "</header>"
        "<div class='mg-range'>"
        "<span>بازهٔ پیش‌بینی (q10..q90)</span>"
        f"<strong>{fa_number(p10)} تا {fa_number(p90)} تومان</strong>"
        f"<small>میانه: {fa_number(middle)} تومان</small>"
        "</div>"
        "<div class='mg-delta'>"
        "<span>تغییر مورد انتظار M2</span>"
        f"<strong>{fa_signed(delta, decimals=1)} بیت‌پوینت "
        "<small>bps</small></strong>"
        "</div>"
        "<div class='mg-confidence'>"
        f"<span>سطح اطمینان</span><strong>{fa_percent(confidence)}</strong>"
        "</div>"
        f"{reason_html}"
        "</article>"
    )


def render_v33_gold_intelligence_panel(
    snapshot: Mapping[str, Any] | None = None,
    *,
    latest_json_path: Path | str = DEFAULT_V33_LATEST_JSON,
    master_db_path: Path | str = DEFAULT_MASTER_BRAIN_DB,
) -> str:
    """Render the live RTL Persian V3.3 Master Brain panel (or fallback)."""

    resolved = _resolve_snapshot(snapshot, latest_json_path, master_db_path)
    if not _snapshot_available(resolved):
        return _render_gold_fallback()

    generated_tehran = _tehran_timestamp(resolved)
    age_minutes = resolved.get("age_minutes")
    if age_minutes is None:
        age = _age_seconds(resolved.get("generated_at_utc"))
        age_minutes = age / 60.0 if age is not None else None
    age_text = _age_minutes_text(age_minutes)
    session_phase = _esc(resolved.get("session_phase"), NO_DATA_TOKEN)
    xau_closed = bool(resolved.get("xau_is_weekend_closed"))
    desks = _mapping(resolved.get("desks"))
    xau_desk = _mapping(desks.get("XAU"))
    if not xau_closed and bool(xau_desk.get("is_weekend_closed")):
        xau_closed = True

    abshodeh_spot = _first_number(resolved.get("abshodeh_spot_toman"))
    herat_spot = _first_number(resolved.get("herat_spot_toman"))
    xau_spot = _first_number(resolved.get("xau_spot_usd"))
    bubble_toman = _first_number(resolved.get("current_bubble_toman"))
    bubble_bps = _first_number(resolved.get("current_bubble_bps"))
    xau_status_badge = (
        f"<span class='mg-closed-badge'>{XAU_WEEKEND_BADGE_FA}</span>"
        if xau_closed
        else "<span class='mg-open-badge'>باز</span>"
    )
    spot_cards = (
        "<div class='mg-spot-grid'>"
        "<div class='mg-spot-card' data-mg-spot='abshodeh'>"
        "<span class='mg-spot-label'>اسپات آب‌شده</span>"
        f"<strong class='mg-spot-value'>{fa_number(abshodeh_spot)} تومان</strong>"
        "</div>"
        "<div class='mg-spot-card' data-mg-spot='herat'>"
        "<span class='mg-spot-label'>دلار هرات</span>"
        f"<strong class='mg-spot-value'>{fa_number(herat_spot)} تومان</strong>"
        "</div>"
        "<div class='mg-spot-card' data-mg-spot='xau'>"
        "<span class='mg-spot-label'>اونس جهانی (XAU/USD)</span>"
        f"<strong class='mg-spot-value'>{fa_number(xau_spot, decimals=2)} دلار</strong>"
        f"<span class='mg-spot-extra'>{xau_status_badge}</span>"
        "</div>"
        "<div class='mg-spot-card' data-mg-spot='bubble'>"
        "<span class='mg-spot-label'>حباب خالص فعلی</span>"
        f"<strong class='mg-spot-value'>{fa_number(bubble_toman)} تومان</strong>"
        f"<small class='mg-sub'>{fa_signed(bubble_bps, decimals=1)} بیت‌پوینت "
        "<small>bps</small></small>"
        "</div>"
        "</div>"
    )
    horizons = _mapping(resolved.get("master_horizons"))
    horizon_cards = [
        _render_gold_horizon_card(horizon_key, entry)
        for horizon_key in HORIZON_ORDER
        if (entry := _horizon_entry(horizons, horizon_key))
    ]
    horizons_html = (
        "<div class='mg-horizons-grid'>" + "".join(horizon_cards) + "</div>"
        if horizon_cards
        else "<p class='mg-muted'>افق‌های پیش‌بینی در دسترس نیستند.</p>"
    )
    scorecard = _mapping(resolved.get("scorecard"))
    generated_attr = _esc(resolved.get("generated_at_utc"), "")
    return (
        '<section id="melted-gold-center" class="mg-root" aria-labelledby="mg-title"'
        f' data-mg-status="{_esc(resolved.get("status"), "ACTIVE_V33")}"'
        f' data-mg-generated-at="{generated_attr}">'
        "<header class='mg-head'>"
        "<div class='mg-head-title'>"
        "<span class='mg-kicker'>مغز مرکزی V3.3 · ۳ میز × ۴ پاد + مستر برین</span>"
        "<h2 id='mg-title'>هوش مصنوعی آب‌شده — نبض زندهٔ مغز مرکزی V3.3</h2>"
        "</div>"
        "<div class='mg-head-meta'>"
        f"<span class='mg-badge mg-badge-live'>زمان تهران: {generated_tehran}</span>"
        f"<span class='mg-badge'>سن: {age_text}</span>"
        f"<span class='mg-badge'>فاز بازار: {session_phase}</span>"
        '<a class="mg-v33-charts-cta" href="#bubble-shadow">'
        "مشاهده نمودار ۴ بخشی عملکرد و پیش‌بینی V3.3 ↗</a>"
        "</div>"
        "</header>"
        f"{spot_cards}"
        f"{horizons_html}"
        "<section class='mg-scorecard' aria-label='کارنامهٔ تسویه‌شدهٔ واقعی'>"
        "<div class='mg-score-head'>"
        "<span class='section-kicker'>کارنامهٔ واقعی مغز مرکزی</span>"
        "<h3>کارنامهٔ تسویه‌شدهٔ V3.3</h3>"
        "</div>"
        f"{_render_scorecard_grid(scorecard)}"
        "</section>"
        "</section>"
    )


def render_v33_workspace_pills(
    snapshot: Mapping[str, Any] | None = None,
    *,
    latest_json_path: Path | str = DEFAULT_V33_LATEST_JSON,
    master_db_path: Path | str = DEFAULT_MASTER_BRAIN_DB,
) -> str:
    """Compact live workspace pills for Tab 4 (60m signal, bubble, XAU)."""

    resolved = _resolve_snapshot(snapshot, latest_json_path, master_db_path)
    if not _snapshot_available(resolved):
        return (
            "<span class='workspace-tab-pills'>"
            "<span class='workspace-pill'>V3.3 در حال اتصال</span>"
            "</span>"
        )
    horizons = _mapping(resolved.get("master_horizons"))
    primary = _horizon_entry(horizons, "60m")
    if not primary:
        primary = _horizon_entry(horizons, "30m")
    code = _entry_direction_code(primary)
    pills: list[str] = [
        "<span class='workspace-pill'>سیگنال ۶۰ دقیقه: "
        f"{DIRECTION_SHORT_FA[code]}</span>"
    ]
    bubble_toman = _first_number(resolved.get("current_bubble_toman"))
    bubble_bps = _first_number(resolved.get("current_bubble_bps"))
    if bubble_toman is not None:
        bubbles_parts = f"{fa_number(bubble_toman)} تومان"
        if bubble_bps is not None:
            bubbles_parts += f" ({fa_signed(bubble_bps, decimals=1)} bps)"
        pills.append(
            f"<span class='workspace-pill'>حباب آب‌شده: {bubbles_parts}</span>"
        )
    xau_closed = bool(resolved.get("xau_is_weekend_closed"))
    if not xau_closed:
        xau_desk = _mapping(_mapping(resolved.get("desks")).get("XAU"))
        xau_closed = bool(xau_desk.get("is_weekend_closed"))
    if xau_closed:
        pills.append(
            f"<span class='workspace-pill'>اونس جهانی: {XAU_WEEKEND_BADGE_FA}</span>"
        )
    else:
        pills.append("<span class='workspace-pill'>اونس جهانی: باز</span>")
    return f"<span class='workspace-tab-pills'>{''.join(pills)}</span>"


def _render_pure_bubble_breakdown(snapshot: Mapping[str, Any]) -> str:
    bubble_toman = _first_number(snapshot.get("current_bubble_toman"))
    bubble_bps = _first_number(snapshot.get("current_bubble_bps"))
    parity_toman = _first_number(snapshot.get("parity_toman"))
    horizons = _mapping(snapshot.get("master_horizons"))
    breakdown_source: dict[str, Any] = {}
    breakdown_label = ""
    for horizon_key in HORIZON_ORDER:
        entry = _horizon_entry(horizons, horizon_key)
        m2 = _mapping(entry.get("m2"))
        if bubble_toman is None and "bubble_contrib_bps" in m2:
            bubble_toman = _first_number(entry.get("pred_price_toman"))
        if m2:
            breakdown_source = m2
            breakdown_label = HORIZON_LABELS_FA[horizon_key]
            if any(
                key in m2
                for key in (
                    "herat_contrib_bps",
                    "xau_contrib_bps",
                    "bubble_contrib_bps",
                )
            ):
                break
    items = [
        "<div class='bs-v33-factor'><span>حباب خالص فعلی</span>"
        f"<strong>{fa_number(bubble_toman)} تومان</strong>"
        f"<small>{fa_signed(bubble_bps, decimals=1)} بیت‌پوینت (bps)</small></div>",
        "<div class='bs-v33-factor'><span>قیمت تعادلی (Parity)</span>"
        f"<strong>{fa_number(parity_toman)} تومان</strong>"
        "<small>مبنای محاسبهٔ حباب</small></div>",
    ]
    if breakdown_source:
        title_suffix = f" (افق {breakdown_label})" if breakdown_label else ""
        items.extend(
            [
                "<div class='bs-v33-factor'><span>سهم دلار هرات"
                f"{title_suffix}</span>"
                f"<strong>{fa_signed(breakdown_source.get('herat_contrib_bps'), decimals=1)}"
                " <small>bps</small></strong></div>",
                "<div class='bs-v33-factor'><span>سهم اونس جهانی"
                f"{title_suffix}</span>"
                f"<strong>{fa_signed(breakdown_source.get('xau_contrib_bps'), decimals=1)}"
                " <small>bps</small></strong></div>",
                "<div class='bs-v33-factor'><span>سهم حباب آب‌شده"
                f"{title_suffix}</span>"
                f"<strong>{fa_signed(breakdown_source.get('bubble_contrib_bps'), decimals=1)}"
                " <small>bps</small></strong></div>",
            ]
        )
    return "<div class='bs-v33-factors'>" + "".join(items) + "</div>"


V33_BUBBLE_REFRESH_SCRIPT = (
    "<script>"
    "(function(){"
    "var root=document.getElementById('bs-v33-refresh');"
    "if(!root){return;}"
    "var url=root.getAttribute('data-bs-refresh-url')||'';"
    "var badge=document.getElementById('bs-v33-generated');"
    "var btn=document.getElementById('bs-v33-refresh-btn');"
    "if(!url||!btn){return;}"
    "btn.addEventListener('click',function(){"
    "fetch(url,{credentials:'same-origin',cache:'no-store'})"
    ".then(function(r){return r.ok?r.json():null;})"
    ".then(function(doc){"
    "if(doc&&badge){"
    "badge.textContent='آخرین تولید: '+(doc.generated_at_tehran_fa||doc.generated_at_utc||'—');"
    "}})"
    ".catch(function(){});"
    "});"
    "})();"
    "</script>"
)


def _normalize_quad_defaults(
    default_horizon: Any, default_hours: Any, default_bubble_unit: Any
) -> tuple[str, int, str]:
    horizon = str(default_horizon or "").strip().lower()
    if horizon not in {value for value, _ in V33_QUAD_HORIZON_OPTIONS}:
        horizon = "60m"
    try:
        hours = int(default_hours)
    except (TypeError, ValueError):
        hours = 48
    if hours < 6:
        hours = 6
    elif hours > 168:
        hours = 168
    bubble_unit = str(default_bubble_unit or "").strip().lower()
    if bubble_unit not in {value for value, _ in V33_QUAD_BUBBLE_UNIT_OPTIONS}:
        bubble_unit = "toman"
    return horizon, hours, bubble_unit


def _quad_button(attribute: str, value: str, label: str, *, active: bool) -> str:
    classes = "v33-quad-btn is-active" if active else "v33-quad-btn"
    pressed = "true" if active else "false"
    safe_value = html.escape(str(value), quote=True)
    return (
        f'<button type="button" class="{classes}" {attribute}="{safe_value}" '
        f'aria-pressed="{pressed}">{label}</button>'
    )


def _render_quad_chart_card(
    key: str, canvas_id: str, kicker: str, title: str, subtitle: str
) -> str:
    safe_key = html.escape(key, quote=True)
    safe_canvas = html.escape(canvas_id, quote=True)
    return (
        f'<article class="v33-quad-card" data-v33-quad-card="{safe_key}">'
        '<div class="v33-quad-pane-bar">'
        '<header class="v33-quad-card-head"><div>'
        f'<span class="v33-quad-card-kicker">{kicker}</span>'
        f'<h4 class="v33-quad-card-title">{title}</h4>'
        f'<span class="v33-quad-card-sub">{subtitle}</span>'
        "</div>"
        f'<span class="v33-quad-badge" data-v33-quad-badge="{safe_key}" '
        f'id="v33-quad-badge-{safe_key}">در حال بارگذاری…</span>'
        "</header>"
        f'<div class="v33-quad-hud" data-v33-quad-hud="{safe_key}">'
        '<span class="v33-quad-hud-item"><span>واقعی</span>'
        '<strong data-v33-hud="actual">—</strong></span>'
        '<span class="v33-quad-hud-item"><span>پیش‌بینی</span>'
        '(<span class="v33-quad-hud-h" data-v33-hud="horizon">۶۰د</span>)'
        '<strong data-v33-hud="pred">—</strong>'
        '<span class="v33-quad-delta" data-v33-hud="delta"></span></span>'
        '<span class="v33-quad-hud-item"><span>بازه ۸۰٪</span>'
        '<strong data-v33-hud="band">—</strong></span>'
        '<span class="v33-quad-hud-item"><span>خطا</span>'
        '<strong data-v33-hud="err">—</strong></span>'
        '<span class="v33-quad-hud-item"><span>دقت جهت</span>'
        '<strong data-v33-hud="hit">—</strong></span>'
        "</div>"
        "</div>"
        '<div class="v33-quad-canvas-wrap">'
        f'<canvas id="{safe_canvas}" class="v33-quad-canvas" '
        f'data-v33-quad-canvas="{safe_key}" dir="ltr" role="img" '
        f'aria-label="{html.escape(title, quote=True)}"></canvas>'
        "</div>"
        "</article>"
    )


def render_v33_quad_charts_section(
    *,
    data_path: str = "/bubble-shadow/data.json",
    autostart: bool = True,
    default_horizon: str = "60m",
    default_hours: int = 48,
    default_bubble_unit: str = "toman",
    engine_version: str | None = None,
) -> str:
    """Render the unified full-screen stacked HiDPI HTML5 canvas V3.3 chart studio.

    The returned fragment is pure HTML (zero inline scripts) so page shells
    can inject ``V33_QUAD_CHARTS_JS`` once; CSS lives in
    ``V33_QUAD_CHARTS_CSS``.  Panel 3 is strictly pure Abshodeh Bubble.
    """

    horizon, hours, bubble_unit = _normalize_quad_defaults(
        default_horizon, default_hours, default_bubble_unit
    )
    safe_path = html.escape(str(data_path or "/bubble-shadow/data.json"), quote=True)
    autostart_attr = "1" if autostart else "0"

    horizon_buttons = "".join(
        _quad_button("data-v33-quad-horizon", value, label, active=value == horizon)
        for value, label in V33_QUAD_HORIZON_OPTIONS
    )
    hours_buttons = "".join(
        _quad_button(
            "data-v33-quad-hours", value, label, active=value == str(hours)
        )
        for value, label in V33_QUAD_HOURS_OPTIONS
    )
    unit_buttons = "".join(
        _quad_button(
            "data-v33-quad-bubble-unit",
            value,
            label,
            active=value == bubble_unit,
        )
        for value, label in V33_QUAD_BUBBLE_UNIT_OPTIONS
    )
    cards_html = "".join(
        _render_quad_chart_card(key, canvas_id, kicker, title, subtitle)
        for key, canvas_id, kicker, title, subtitle in V33_QUAD_PANEL_SPECS
    )
    ver_label = f"V{html.escape(str(engine_version or ENGINE_VERSION))}"
    header = (
        '<header class="v33-quad-head">'
        "<div>"
        f'<span class="v33-quad-kicker">چارت یکپارچه ۴ لایه همگام {ver_label} · هرات / اونس / حباب / کلی</span>'
        f'<h3 class="v33-quad-title">چارت تمام‌صفحه عملکرد و پیش‌بینی {ver_label}</h3>'
        "</div>"
        '<div class="v33-quad-head-actions">'
        f'<span class="v33-quad-version-badge" id="v33-quad-version-badge">موتور فعال: {ver_label}</span>'
        '<span class="v33-quad-status" id="v33-quad-status">'
        "به‌روزرسانی خودکار ۶۰ ثانیه‌ای</span>"
        '<button type="button" class="v33-quad-btn v33-quad-fullscreen" '
        'id="v33-quad-fullscreen-btn" aria-pressed="false">تمام‌صفحه ⛶</button>'
        '<button type="button" class="v33-quad-btn v33-quad-refresh" '
        'id="v33-quad-refresh-btn">بروزرسانی</button>'
        "</div>"
        "</header>"
    )
    toolbar = (
        '<div class="v33-quad-toolbar" id="v33-quad-toolbar" role="toolbar" '
        'aria-label="کنترل نمودارهای V3.3">'
        '<div class="v33-quad-group" role="group" aria-label="افق پیش‌بینی">'
        '<span class="v33-quad-group-label">افق پیش‌بینی</span>'
        f"{horizon_buttons}</div>"
        '<div class="v33-quad-group" role="group" aria-label="بازه زمانی">'
        '<span class="v33-quad-group-label">بازه زمانی</span>'
        f"{hours_buttons}</div>"
        '<div class="v33-quad-group" role="group" '
        'aria-label="واحد حباب آب‌شده (پنل ۳)">'
        '<span class="v33-quad-group-label">واحد حباب آب‌شده (پنل ۳)</span>'
        f"{unit_buttons}</div>"
        '<div class="v33-quad-group v33-quad-toggles">'
        '<label class="v33-quad-toggle">'
        '<input type="checkbox" id="v33-quad-ci-toggle" checked> '
        "بازه اطمینان ۸۰٪</label>"
        '<label class="v33-quad-toggle">'
        '<input type="checkbox" id="v33-quad-dir-toggle" checked> '
        "نشانگرهای جهت</label>"
        "</div>"
        "</div>"
    )
    legend = (
        '<div class="v33-quad-legend" aria-label="راهنمای خطوط چارت">'
        '<span class="v33-legend-item"><i class="v33-swatch v33-sw-actual"></i>'
        "خط پیوسته: قیمت / حباب واقعی</span>"
        '<span class="v33-legend-item"><i class="v33-swatch v33-sw-hist"></i>'
        "خط‌چین بنفش: پیش‌بینی گذشته (روی ساعت هدف)</span>"
        '<span class="v33-legend-item"><i class="v33-swatch v33-sw-fc"></i>'
        "خط طلایی درخشان: مسیر پیش‌بینی آینده (+۳۰د تا +۴س)</span>"
        '<span class="v33-legend-item"><i class="v33-swatch v33-sw-band"></i>'
        "سایه طلایی: بازه اطمینان ۸۰٪</span>"
        '<span class="v33-legend-clock">🕒 ساعت رسمی تهران (شمسی · UTC+۳:۳۰)</span>'
        "</div>"
    )
    inspector = (
        '<div class="v33-quad-inspector" id="v33-quad-inspector" aria-live="polite">'
        '<span class="v33-insp-time" data-v33-insp="time">🕒 آخرین داده</span>'
        '<span class="v33-insp-mode" data-v33-insp="mode">نمای زنده</span>'
        '<div class="v33-insp-metrics">'
        '<span class="v33-insp-chip"><i class="v33-insp-dot" style="background:#10b981"></i>'
        '<span>هرات</span><strong data-v33-insp="herat">—</strong></span>'
        '<span class="v33-insp-chip"><i class="v33-insp-dot" style="background:#f59e0b"></i>'
        '<span>اونس</span><strong data-v33-insp="xau">—</strong></span>'
        '<span class="v33-insp-chip"><i class="v33-insp-dot" style="background:#a78bfa"></i>'
        '<span>حباب</span><strong data-v33-insp="bubble">—</strong></span>'
        '<span class="v33-insp-chip"><i class="v33-insp-dot" style="background:#38bdf8"></i>'
        '<span>آب‌شده</span><strong data-v33-insp="master">—</strong></span>'
        '</div>'
        '<span class="v33-insp-detail" data-v33-insp="detail">—</span>'
        '</div>'
    )
    footer = (
        '<div class="v33-quad-foot">'
        "نشانگر زندهٔ هر پنل: صعودی ↑ / نزولی ↓ / صبر ⏸ / تعطیل آخر هفته. "
        "ترتیب یکپارچه از بالا به پایین: ۱) دلار هرات ← ۲) اونس جهانی ← "
        "۳) حباب خالص آب‌شده (بدون قیمت، با خط تعادل صفر) ← ۴) نمودار کلی مغز مرکزی V3.3. "
        "خط‌چین عمودی «الان» مرز دادهٔ واقعی و ناحیهٔ پیش‌بینی است."
        "</div>"
    )
    return (
        '<section id="v33-quad-charts-section" class="v33-quad-charts" '
        'aria-label="چارت تمام‌صفحه عملکرد و پیش‌بینی V3.3" '
        f'data-v33-quad-data-path="{safe_path}" '
        f'data-v33-quad-autostart="{autostart_attr}" '
        f'data-v33-quad-horizon="{horizon}" '
        f'data-v33-quad-hours="{hours}" '
        f'data-v33-quad-bubble-unit="{bubble_unit}">'
        f"{header}{toolbar}{legend}"
        f'<div class="v33-quad-grid" id="v33-quad-charts-grid">{cards_html}</div>'
        f"{inspector}{footer}"
        "</section>"
    )


def render_v33_bubble_shadow_panel(
    snapshot: Mapping[str, Any] | None = None,
    *,
    bubble_shadow_path: str = "/bubble-shadow",
    bubble_shadow_data_path: str = "/bubble-shadow/data.json",
    autostart: bool = False,
    latest_json_path: Path | str = DEFAULT_V33_LATEST_JSON,
    master_db_path: Path | str = DEFAULT_MASTER_BRAIN_DB,
) -> str:
    """Render Tab 4's V3.3 Bubble Shadow shell (live 3-Desk breakdown)."""

    resolved = _resolve_snapshot(snapshot, latest_json_path, master_db_path)
    pod_path = _derive_pod_scenarios_base(bubble_shadow_path)
    autostart_attr = "1" if autostart else "0"
    opening = (
        '<section id="bubble-shadow-studio" class="bs-shell"'
        f' data-bubble-shadow-path="{html.escape(bubble_shadow_path, quote=True)}"'
        f' data-bubble-shadow-data-path="{html.escape(bubble_shadow_data_path, quote=True)}"'
        f' data-bubble-shadow-autostart="{autostart_attr}"'
        ' aria-label="آزمایشگاه حباب و مغز مرکزی V3.3">'
    )
    pod_link = (
        '<a class="bs-btn bs-btn-v2-link" id="bs-pod-scenarios-link"'
        f' href="{html.escape(pod_path, quote=True)}"'
        ' target="_blank" rel="noopener">اتاق فرمان پادها و سناریوها ↗</a>'
    )
    quad_section = render_v33_quad_charts_section(
        data_path=bubble_shadow_data_path,
        autostart=autostart,
        engine_version=str(resolved.get("engine_version") or ENGINE_VERSION),
    )
    if not _snapshot_available(resolved):
        return (
            opening
            + '<div class="bs-banner surface-panel"><div>'
            '<span class="section-kicker">آزمایشگاه حباب · انتقال به مغز مرکزی V3.3</span>'
            f'<h2 id="bs-timeline-heading">{FALLBACK_HEADING_FA}</h2>'
            f'<p>{FALLBACK_BODY_FA}</p>'
            '</div><div class="bs-banner-meta">'
            + pod_link
            + "</div></div>"
            + quad_section
            + "</section>"
        )

    generated_tehran = _tehran_timestamp(resolved)
    age_minutes = resolved.get("age_minutes")
    if age_minutes is None:
        age = _age_seconds(resolved.get("generated_at_utc"))
        age_minutes = age / 60.0 if age is not None else None
    age_text = _age_minutes_text(age_minutes)
    headline = _esc(resolved.get("headline_fa"), FALLBACK_BODY_FA)
    xau_closed = bool(resolved.get("xau_is_weekend_closed"))
    if not xau_closed:
        xau_desk = _mapping(_mapping(resolved.get("desks")).get("XAU"))
        xau_closed = bool(xau_desk.get("is_weekend_closed"))
    closed_badge = (
        f"<span class='bs-badge bs-closed-badge'>{XAU_WEEKEND_BADGE_FA}</span>"
        if xau_closed
        else ""
    )
    ver = html.escape(str(resolved.get("engine_version") or ENGINE_VERSION))
    banner = (
        '<div class="bs-banner surface-panel">'
        "<div>"
        f'<span class="section-kicker">آزمایشگاه حباب · مغز مرکزی V{ver} '
        "(۳ میز × ۴ پاد)</span>"
        f'<h2 id="bs-timeline-heading">تایم‌لاین زندهٔ مغز مرکزی V{ver} — '
        "تفکیک کامل ۳ میز و پادها</h2>"
        f"<p>{headline}</p>"
        "</div>"
        '<div class="bs-banner-meta">'
        f'<span class="bs-badge bs-badge-version">نسخه موتور: V{ver}</span>'
        f'<span class="bs-badge bs-badge-iso">زمان تهران: {generated_tehran}</span>'
        f'<span class="bs-badge">سن: {age_text}</span>'
        f"{closed_badge}"
        f"{pod_link}"
        "</div>"
        "</div>"
    )
    spots = (
        "<div class='bs-v33-spots surface-panel'>"
        f"<span>اسپات آب‌شده: <strong>"
        f"{fa_number(resolved.get('abshodeh_spot_toman'))} تومان</strong></span>"
        f"<span>دلار هرات: <strong>"
        f"{fa_number(resolved.get('herat_spot_toman'))} تومان</strong></span>"
        f"<span>اونس جهانی: <strong>"
        f"{fa_number(resolved.get('xau_spot_usd'), decimals=2)} دلار</strong></span>"
        f"<span>حباب خالص: <strong>"
        f"{fa_number(resolved.get('current_bubble_toman'))} تومان</strong></span>"
        "</div>"
    )
    refresh_hook = (
        '<div class="bs-refresh-hook" id="bs-v33-refresh"'
        f' data-bs-refresh-url="{html.escape(bubble_shadow_data_path, quote=True)}">'
        f'<span class="bs-badge" id="bs-v33-generated">'
        f"آخرین تولید: {generated_tehran}</span>"
        '<button type="button" class="bs-btn bs-btn-refresh"'
        ' id="bs-v33-refresh-btn">به‌روزرسانی JSON زنده</button>'
        "</div>"
    )
    desks = _mapping(resolved.get("desks"))
    desk_cards = [
        _render_desk_card(desk_key, _mapping(desks.get(desk_key)))
        for desk_key in DESK_ORDER
        if isinstance(desks.get(desk_key), Mapping)
    ]
    desks_html = (
        "<section class='bs-v33-desks-section'>"
        "<h3 class='bs-v33-section-title'>تفکیک ۳ میز و ۴ پاد هر میز</h3>"
        "<div class='bs-v33-desks'>" + "".join(desk_cards) + "</div>"
        "</section>"
        if desk_cards
        else "<p class='bs-v33-muted'>داده‌های میزها در دسترس نیستند.</p>"
    )
    breakdown = (
        "<section class='bs-v33-bubble-section'>"
        "<h3 class='bs-v33-section-title'>تفکیک حباب خالص آب‌شده</h3>"
        f"{_render_pure_bubble_breakdown(resolved)}"
        "</section>"
    )
    score_section = (
        "<section class='bs-v33-score-section surface-panel'>"
        "<h3 class='bs-v33-section-title'>کارنامهٔ تسویه‌شدهٔ واقعی مغز مرکزی</h3>"
        f"{_render_scorecard_grid(resolved.get('scorecard'))}"
        "</section>"
    )
    return (
        opening
        + banner
        + spots
        + refresh_hook
        + quad_section
        + breakdown
        + desks_html
        + score_section
        + V33_BUBBLE_REFRESH_SCRIPT
        + "</section>"
    )


def _xau_is_closed(snapshot: Mapping[str, Any]) -> bool:
    if bool(snapshot.get("xau_is_weekend_closed")):
        return True
    xau_desk = _mapping(_mapping(snapshot.get("desks")).get("XAU"))
    return bool(xau_desk.get("is_weekend_closed"))


def _render_master_brain_block(snapshot: Mapping[str, Any]) -> str:
    horizons = _mapping(snapshot.get("master_horizons"))
    rows: list[str] = []
    for horizon_key in HORIZON_ORDER:
        entry = _horizon_entry(horizons, horizon_key)
        if not entry:
            continue
        code = _entry_direction_code(entry)
        c4_c8 = _mapping(entry.get("c4_c8"))
        m2 = _mapping(entry.get("m2"))
        confidence = _first_number(
            c4_c8.get("confidence"), entry.get("confidence")
        )
        rows.append(
            f"<tr data-mg-horizon='{horizon_key}'>"
            f"<td>{HORIZON_LABELS_FA[horizon_key]}</td>"
            f"<td>{fa_number(entry.get('p10_toman'))} تا "
            f"{fa_number(entry.get('p90_toman'))} تومان</td>"
            "<td>"
            f"{fa_signed(_first_number(entry.get('pred_return_log_bps'), entry.get('pred_log_bps')), decimals=1)}"
            " <small>bps</small></td>"
            f"<td class='{DIRECTION_CLASSES[code]}'>"
            f"{DIRECTION_LABELS_FA[code]}</td>"
            f"<td>{fa_percent(confidence)}</td>"
            f"<td>{fa_percent(c4_c8.get('p_up'))} / "
            f"{fa_percent(c4_c8.get('p_down'))} / "
            f"{fa_percent(c4_c8.get('p_flat'))}</td>"
            f"<td>{_esc(m2.get('model_name'), 'M2')}</td>"
            "</tr>"
        )
    table = (
        "<div class='pod-table-wrap'><table class='pod-table'>"
        "<thead><tr>"
        "<th>افق</th><th>بازهٔ پیش‌بینی</th><th>تغییر M2</th>"
        "<th>سیگنال انتخابی C4/C8</th><th>اطمینان</th>"
        "<th>صعود / نزول / خنثی</th><th>مدل پایه</th>"
        "</tr></thead>"
        "<tbody>" + "".join(rows) + "</tbody></table></div>"
        if rows
        else "<p class='pod-muted'>افق‌های مستر برین در دسترس نیستند.</p>"
    )
    scorecard = _mapping(snapshot.get("scorecard"))
    return (
        "<section class='pod-panel' id='pod-master-brain'>"
        "<span class='pod-kicker'>مستر برین · موتور عددی M2 + گیت انتخابی C4/C8</span>"
        "<h2>مغز مرکزی V3.3 — پیش‌بینی ۴ افق و کارنامهٔ واقعی</h2>"
        f"{table}"
        "<h3>کارنامهٔ تسویه‌شدهٔ واقعی</h3>"
        f"{_render_scorecard_grid(scorecard)}"
        "</section>"
    )


V33_POD_SCENARIOS_SCRIPT = (
    "<script>"
    "(function(){"
    "var root=document.getElementById('pod-scenarios-root');"
    "var btn=document.getElementById('pod-refresh-btn');"
    "if(!root||!btn){return;}"
    "btn.addEventListener('click',function(){"
    "var url=root.getAttribute('data-pod-data-url')||'';"
    "if(typeof window.fetch==='function'&&url){"
    "window.fetch(url,{credentials:'same-origin',cache:'no-store'})"
    ".then(function(){window.location.reload();})"
    ".catch(function(){window.location.reload();});"
    "}else{window.location.reload();}"
    "});"
    "})();"
    "</script>"
)


def render_v33_pod_scenarios_page(
    snapshot: Mapping[str, Any] | None = None,
    *,
    home_url: str = "/bubble-shadow",
    latest_json_path: Path | str = DEFAULT_V33_LATEST_JSON,
    master_db_path: Path | str = DEFAULT_MASTER_BRAIN_DB,
) -> bytes:
    """Standalone RTL Persian command-room page: 3 Desks × 4 Pods + Master."""

    resolved = _resolve_snapshot(snapshot, latest_json_path, master_db_path)
    pod_base = _derive_pod_scenarios_base(home_url)
    data_url = pod_base + "/data.json"
    safe_home = html.escape(str(home_url or "/bubble-shadow"), quote=True)
    safe_data = html.escape(data_url, quote=True)
    quad_section = render_v33_quad_charts_section(
        data_path=data_url,
        autostart=True,
        engine_version=str(resolved.get("engine_version") or ENGINE_VERSION),
    )
    if _snapshot_available(resolved):
        generated_tehran = _tehran_timestamp(resolved)
        age_minutes = resolved.get("age_minutes")
        if age_minutes is None:
            age = _age_seconds(resolved.get("generated_at_utc"))
            age_minutes = age / 60.0 if age is not None else None
        age_text = _age_minutes_text(age_minutes)
        headline = _esc(resolved.get("headline_fa"), FALLBACK_BODY_FA)
        closed_badge = (
            f" <span class='pod-closed'>{XAU_WEEKEND_BADGE_FA}</span>"
            if _xau_is_closed(resolved)
            else ""
        )
        spots = (
            "<section class='pod-panel' id='pod-spots'>"
            "<h2>وضعیت لحظه‌ای بازار</h2>"
            "<div class='pod-spots-grid'>"
            "<div class='pod-spot'><span>اسپات آب‌شده</span>"
            f"<strong>{fa_number(resolved.get('abshodeh_spot_toman'))} تومان</strong>"
            "</div>"
            "<div class='pod-spot'><span>دلار هرات</span>"
            f"<strong>{fa_number(resolved.get('herat_spot_toman'))} تومان</strong>"
            "</div>"
            "<div class='pod-spot'><span>اونس جهانی</span>"
            f"<strong>{fa_number(resolved.get('xau_spot_usd'), decimals=2)} دلار</strong>"
            f"{closed_badge}</div>"
            "<div class='pod-spot'><span>حباب خالص فعلی</span>"
            f"<strong>{fa_number(resolved.get('current_bubble_toman'))} تومان</strong>"
            f"<small>{fa_signed(resolved.get('current_bubble_bps'), decimals=1)}"
            " بیت‌پوینت</small></div>"
            "</div></section>"
        )
        master_block = _render_master_brain_block(resolved)
        desks = _mapping(resolved.get("desks"))
        desk_cards = [
            _render_desk_card(desk_key, _mapping(desks.get(desk_key)))
            for desk_key in DESK_ORDER
            if isinstance(desks.get(desk_key), Mapping)
        ]
        desks_block = (
            "<section class='pod-panel' id='pod-desks'>"
            "<span class='pod-kicker'>۳ میز تخصصی · هر میز ۴ پاد</span>"
            "<h2>اتاق فرمان میزها و پادها</h2>"
            "<div class='pod-desks'>" + "".join(desk_cards) + "</div>"
            "</section>"
            if desk_cards
            else ""
        )
        body_html = spots + master_block + desks_block
        generated_label = (
            f"آخرین به‌روزرسانی تهران: {generated_tehran} · سن: {age_text}"
        )
    else:
        headline = FALLBACK_BODY_FA
        body_html = (
            "<section class='pod-panel' id='pod-unavailable'>"
            f"<h2>{FALLBACK_HEADING_FA}</h2>"
            f"<p>{FALLBACK_BODY_FA}</p>"
            "</section>"
        )
        generated_label = NO_DATA_TOKEN
    page = (
        "<!doctype html>"
        '<html lang="fa" dir="rtl">'
        "<head>"
        '<meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        "<title>اتاق فرمان پادها و سناریوها — مغز مرکزی V3.3</title>"
        f"<style>{V33_POD_PAGE_CSS}{V33_QUAD_CHARTS_CSS}</style>"
        "</head>"
        "<body>"
        '<div class="pod-shell" id="pod-scenarios-root"'
        f' data-pod-data-url="{safe_data}">'
        '<header class="pod-head">'
        "<div>"
        '<span class="pod-kicker">مغز مرکزی V3.3 · ۳ میز × ۴ پاد + مستر برین</span>'
        "<h1>اتاق فرمان پادها و سناریوها</h1>"
        f"<p>{headline}</p>"
        "</div>"
        '<div class="pod-actions">'
        f'<span class="pod-pill" id="pod-generated-pill">{generated_label}</span>'
        '<button type="button" class="pod-refresh"'
        ' id="pod-refresh-btn">به‌روزرسانی</button>'
        f'<a class="pod-back" id="pod-back-link" href="{safe_home}">'
        "بازگشت به تایم‌لاین حباب ↗</a>"
        "</div>"
        "</header>"
        f'<main id="pod-body">{quad_section}{body_html}</main>'
        "</div>"
        f"{V33_POD_SCENARIOS_SCRIPT}"
        f"<script>{V33_QUAD_CHARTS_JS}</script>"
        "</body></html>"
    )
    return page.encode("utf-8")


def _base_json_payload(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    horizons = _mapping(snapshot.get("master_horizons"))
    desks = _mapping(snapshot.get("desks"))
    return {
        "available": True,
        "status": "ACTIVE_V33",
        "schema_version": snapshot.get("schema_version")
        or "v33_master_latest/v1",
        "engine_version": str(snapshot.get("engine_version") or ENGINE_VERSION),
        "generated_at_utc": snapshot.get("generated_at_utc"),
        "generated_at_tehran_fa": _tehran_timestamp(snapshot),
        "age_seconds": snapshot.get("age_seconds"),
        "age_minutes": snapshot.get("age_minutes"),
        "is_stale": bool(snapshot.get("is_stale")),
        "headline_fa": snapshot.get("headline_fa"),
        "abshodeh_spot_toman": snapshot.get("abshodeh_spot_toman"),
        "herat_spot_toman": snapshot.get("herat_spot_toman"),
        "xau_spot_usd": snapshot.get("xau_spot_usd"),
        "xau_is_weekend_closed": _xau_is_closed(snapshot),
        "current_bubble_toman": snapshot.get("current_bubble_toman"),
        "current_bubble_bps": snapshot.get("current_bubble_bps"),
        "parity_toman": snapshot.get("parity_toman"),
        "session_phase": snapshot.get("session_phase"),
        "weekend_regime": snapshot.get("weekend_regime"),
        "spot": {
            "abshodeh_toman": snapshot.get("abshodeh_spot_toman"),
            "herat_toman": snapshot.get("herat_spot_toman"),
            "xau_usd": snapshot.get("xau_spot_usd"),
            "xau_is_weekend_closed": _xau_is_closed(snapshot),
        },
        "bubble": {
            "toman": snapshot.get("current_bubble_toman"),
            "bps": snapshot.get("current_bubble_bps"),
            "parity_toman": snapshot.get("parity_toman"),
        },
        "master_horizons": {
            horizon_key: _safe_horizon(_horizon_entry(horizons, horizon_key))
            for horizon_key in HORIZON_ORDER
            if _horizon_entry(horizons, horizon_key)
        },
        "desks": {
            desk_key: _safe_desk(desk_key, _mapping(desks.get(desk_key)))
            for desk_key in DESK_ORDER
            if isinstance(desks.get(desk_key), Mapping)
        },
        "scorecard": _safe_scorecard(_mapping(snapshot.get("scorecard"))),
        "settled_db": _safe_db_summary(snapshot.get("db_summary")),
        "labels_fa": _safe_labels(snapshot),
        "support_zones": [],
        "resistance_zones": [],
    }


def _unavailable_json_payload(reason_fa: str) -> dict[str, Any]:
    return {
        "available": False,
        "status": "MIGRATED_TO_V33",
        "reason_fa": reason_fa,
        "generated_at_utc": None,
        "generated_at_tehran_fa": None,
        "age_seconds": None,
        "age_minutes": None,
        "is_stale": True,
        "master_horizons": {},
        "desks": {},
        "scorecard": {},
        "settled_db": _empty_db_summary(),
        "labels_fa": dict(DEFAULT_LABELS_FA),
        "support_zones": [],
        "resistance_zones": [],
    }


def build_v33_bubble_shadow_json(
    snapshot: Mapping[str, Any] | None = None,
    *,
    horizon: str = "60m",
    hours: int = 48,
    bubble_unit: str = "toman",
    latest_json_path: Path | str = DEFAULT_V33_LATEST_JSON,
    master_db_path: Path | str = DEFAULT_MASTER_BRAIN_DB,
    herat_db_path: Path | str = DEFAULT_HERAT_DESK_DB,
    xau_db_path: Path | str = DEFAULT_XAU_DESK_DB,
    abshodeh_db_path: Path | str = DEFAULT_ABSHODEH_DESK_DB,
    ohlcv_db_path: Path | str = DEFAULT_OHLCV_DB,
) -> dict[str, Any]:
    """Clean JSON payload for ``/bubble-shadow/data.json``."""

    resolved = _resolve_snapshot(snapshot, latest_json_path, master_db_path)
    if not _snapshot_available(resolved):
        payload = _unavailable_json_payload(
            "دادهٔ تایم‌لاین حباب مغز مرکزی V3.3 در دسترس نیست."
        )
    else:
        payload = _base_json_payload(resolved)
    payload["v33_quad_charts"] = build_v33_quad_charts_payload(
        horizon=horizon,
        hours=hours,
        bubble_unit=bubble_unit,
        latest_json_path=latest_json_path,
        master_db_path=master_db_path,
        herat_db_path=herat_db_path,
        xau_db_path=xau_db_path,
        abshodeh_db_path=abshodeh_db_path,
        ohlcv_db_path=ohlcv_db_path,
        snapshot=None if snapshot is None else resolved,
    )
    return payload


def build_v33_pod_scenarios_json(
    snapshot: Mapping[str, Any] | None = None,
    *,
    home_url: str = "/bubble-shadow",
    horizon: str = "60m",
    hours: int = 48,
    bubble_unit: str = "toman",
    latest_json_path: Path | str = DEFAULT_V33_LATEST_JSON,
    master_db_path: Path | str = DEFAULT_MASTER_BRAIN_DB,
    herat_db_path: Path | str = DEFAULT_HERAT_DESK_DB,
    xau_db_path: Path | str = DEFAULT_XAU_DESK_DB,
    abshodeh_db_path: Path | str = DEFAULT_ABSHODEH_DESK_DB,
    ohlcv_db_path: Path | str = DEFAULT_OHLCV_DB,
) -> dict[str, Any]:
    """Clean JSON payload for ``/pod-scenarios/data.json``."""

    resolved = _resolve_snapshot(snapshot, latest_json_path, master_db_path)
    pod_base = _derive_pod_scenarios_base(home_url)
    quad_charts = build_v33_quad_charts_payload(
        horizon=horizon,
        hours=hours,
        bubble_unit=bubble_unit,
        latest_json_path=latest_json_path,
        master_db_path=master_db_path,
        herat_db_path=herat_db_path,
        xau_db_path=xau_db_path,
        abshodeh_db_path=abshodeh_db_path,
        ohlcv_db_path=ohlcv_db_path,
        snapshot=None if snapshot is None else resolved,
    )
    if not _snapshot_available(resolved):
        payload = _unavailable_json_payload(
            "دادهٔ اتاق فرمان پادها و سناریوهای V3.3 در دسترس نیست."
        )
        payload.update(
            {
                "home_url": home_url,
                "data_url": pod_base + "/data.json",
                "master_brain": {
                    "model_name": "MASTER_C4_C8_SELECTIVE",
                    "m2_model_name": "M2_Causal_Cov_Identity",
                    "horizons": {},
                    "selective_gate": {},
                    "scorecard": {},
                    "settled_db": _empty_db_summary(),
                },
                "pods": {},
                "horizon_keys": [],
                "desk_keys": [],
                "v33_quad_charts": quad_charts,
            }
        )
        return payload
    payload = _base_json_payload(resolved)
    horizons = _mapping(payload.get("master_horizons"))
    selective_gate: dict[str, Any] = {}
    for horizon_key, horizon_entry in horizons.items():
        c4_c8 = _mapping(horizon_entry).get("c4_c8")
        if isinstance(c4_c8, Mapping):
            selective_gate[horizon_key] = dict(c4_c8)
    desks = _mapping(payload.get("desks"))
    payload.update(
        {
            "home_url": home_url,
            "data_url": pod_base + "/data.json",
            "master_brain": {
                "model_name": "MASTER_C4_C8_SELECTIVE",
                "m2_model_name": "M2_Causal_Cov_Identity",
                "headline_fa": payload.get("headline_fa"),
                "horizons": horizons,
                "selective_gate": selective_gate,
                "scorecard": payload.get("scorecard") or {},
                "settled_db": payload.get("settled_db") or _empty_db_summary(),
            },
            "pods": {
                desk_key: desk_payload.get("pods", {})
                for desk_key, desk_payload in desks.items()
            },
            "horizon_keys": list(horizons.keys()),
            "desk_keys": list(desks.keys()),
            "v33_quad_charts": quad_charts,
        }
    )
    return payload


V33_DASHBOARD_CSS = """
.mg-root header,
.bs-v33-desk header,
.bs-v33-pod header {
  margin: 0; padding: 0; background: transparent; border: 0;
  box-shadow: none; border-radius: 0; backdrop-filter: none;
  -webkit-backdrop-filter: none;
}
.mg-root .mg-transition-grid {
  display: grid;
  gap: 10px;
  grid-template-columns: repeat(auto-fit, minmax(230px, 1fr));
}
.mg-root .mg-head {
  display: flex; flex-wrap: wrap; justify-content: space-between;
  align-items: flex-start; gap: 12px; margin-bottom: 14px;
}
.mg-root .mg-kicker,
.bs-v33-section-title,
.bs-v33-muted { color: #94a3b8; }
.mg-root .mg-kicker { font-size: 12px; font-weight: 700; }
.mg-root .mg-head h2 { margin: 4px 0 0; font-size: 1.05rem; }
.mg-root .mg-head-meta { display: flex; flex-wrap: wrap; gap: 6px; }
.mg-root .mg-badge,
.bs-badge.bs-badge-iso {
  display: inline-flex; align-items: center; gap: 4px;
  padding: 4px 10px; border-radius: 999px; font-size: 11px;
  border: 1px solid rgba(245, 158, 11, 0.35);
  background: rgba(15, 23, 42, 0.72); color: #f8fafc;
}
.bs-badge.bs-badge-version {
  display: inline-flex; align-items: center; gap: 4px;
  padding: 4px 10px; border-radius: 999px; font-size: 11px; font-weight: 700;
  border: 1px solid rgba(16, 185, 129, 0.55);
  background: rgba(16, 185, 129, 0.16); color: #6ee7b7;
}
.mg-root .mg-badge-live { border-color: rgba(16, 185, 129, 0.45); color: #6ee7b7; }
.mg-root .mg-spot-grid,
.mg-root .mg-horizons-grid {
  display: grid; gap: 10px;
  grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
  margin-bottom: 14px;
}
.mg-root .mg-spot-card,
.mg-root .mg-horizon-card,
.bs-v33-desk,
.bs-v33-bubble-section,
.bs-v33-score-section {
  padding: 12px 14px; border-radius: 14px;
  background: #141f36; border: 1px solid rgba(148, 163, 184, 0.22);
}
.mg-root .mg-spot-card { display: grid; gap: 4px; }
.mg-root .mg-spot-label { font-size: 11px; color: #94a3b8; }
.mg-root .mg-spot-value { font-size: 15px; font-weight: 800; color: #fde68a; }
.mg-root .mg-sub { font-size: 11px; color: #cbd5e1; }
.mg-root .mg-closed-badge,
.bs-closed-badge,
.bs-v33-closed,
.pod-closed {
  display: inline-block; padding: 2px 8px; border-radius: 999px;
  font-size: 10px; font-weight: 700; color: #fca5a5;
  border: 1px solid rgba(244, 63, 94, 0.45);
  background: rgba(244, 63, 94, 0.14);
}
.mg-root .mg-open-badge {
  display: inline-block; padding: 2px 8px; border-radius: 999px;
  font-size: 10px; color: #6ee7b7;
  border: 1px solid rgba(16, 185, 129, 0.4);
  background: rgba(16, 185, 129, 0.12);
}
.mg-root .mg-horizon-card { display: grid; gap: 8px; }
.mg-root .mg-horizon-head {
  display: flex; justify-content: space-between; align-items: center; gap: 8px;
}
.mg-root .mg-horizon-head h3 { margin: 0; font-size: 14px; }
.mg-root .mg-dir,
.bs-v33-dir { font-weight: 800; font-size: 12px; }
.mg-root .mg-dir-up, .bs-v33-dir.mg-dir-up { color: #34d399; }
.mg-root .mg-dir-down, .bs-v33-dir.mg-dir-down { color: #fb7185; }
.mg-root .mg-dir-abstain, .bs-v33-dir.mg-dir-abstain { color: #fcd34d; }
.mg-root .mg-range, .mg-root .mg-delta, .mg-root .mg-confidence {
  display: flex; flex-direction: column; gap: 2px; font-size: 12px;
}
.mg-root .mg-range span, .mg-root .mg-delta span,
.mg-root .mg-confidence span { color: #94a3b8; font-size: 11px; }
.mg-root .mg-range strong, .mg-root .mg-delta strong,
.mg-root .mg-confidence strong { color: #f8fafc; font-weight: 700; }
.mg-root .mg-reason { color: #fcd34d; font-size: 11px; }
.mg-root .mg-muted, .bs-v33-muted { font-size: 12px; }
.mg-root .mg-scorecard { display: grid; gap: 8px; }
.mg-root .mg-score-head h3 { margin: 2px 0 0; font-size: 14px; }
.mg-root .mg-score-grid,
.bs-v33-spots { display: flex; flex-wrap: wrap; gap: 10px; }
.mg-root .mg-score-card,
.bs-v33-factor {
  flex: 1 1 150px; display: grid; gap: 3px; padding: 10px 12px;
  border-radius: 12px; background: rgba(11, 19, 41, 0.65);
  border: 1px solid rgba(148, 163, 184, 0.18);
}
.mg-root .mg-score-card span, .bs-v33-factor span { font-size: 11px; color: #94a3b8; }
.mg-root .mg-score-card strong, .bs-v33-factor strong {
  font-size: 14px; font-weight: 800; color: #f8fafc;
}
.bs-v33-spots {
  padding: 10px 14px; border-radius: 14px; background: #141f36;
  border: 1px solid rgba(148, 163, 184, 0.22); font-size: 12px;
}
.bs-v33-spots strong { color: #fde68a; }
.bs-refresh-hook { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.bs-v33-section-title { margin: 4px 0 8px; font-size: 14px; }
.bs-v33-bubble-section, .bs-v33-score-section { display: grid; gap: 8px; }
.bs-v33-factors { display: flex; flex-wrap: wrap; gap: 8px; }
.bs-v33-desks {
  display: grid; gap: 12px;
  grid-template-columns: repeat(auto-fit, minmax(280px, 1fr));
}
.bs-v33-desk { display: grid; gap: 10px; }
.bs-v33-desk-head { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.bs-v33-desk-head h3 { margin: 0; font-size: 14px; color: #fde68a; }
.bs-v33-spot { font-size: 12px; color: #f8fafc; font-weight: 700; }
.bs-v33-desk-section h4 { margin: 0 0 6px; font-size: 12px; color: #94a3b8; }
.bs-v33-pods {
  display: grid; gap: 8px;
  grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
}
.bs-v33-pod {
  padding: 8px 10px; border-radius: 12px;
  background: rgba(11, 19, 41, 0.6);
  border: 1px solid rgba(148, 163, 184, 0.16);
}
.bs-v33-pod header {
  display: flex; justify-content: space-between; align-items: center;
  gap: 6px; margin-bottom: 4px;
}
.bs-v33-pod h4 { margin: 0; font-size: 12px; color: #f8fafc; }
.bs-v33-horizon-list {
  list-style: none; margin: 0; padding: 0; display: grid; gap: 4px;
}
.bs-v33-horizon-list li {
  display: flex; flex-wrap: wrap; align-items: center; gap: 6px;
  font-size: 11px; color: #cbd5e1;
}
.bs-v33-horizon-list li > span:first-child { min-width: 54px; color: #94a3b8; }
.bs-v33-horizon-list em { font-style: normal; color: #e2e8f0; }
.bs-v33-conf { color: #94a3b8; }
"""

V33_QUAD_CHARTS_CSS = """
.wrap:has(#workspace-panel-bubble-shadow:not([hidden])) {
  width: min(100vw - 16px, 2400px); margin: 8px auto 24px;
}
body.v33-quad-fs-open { overflow: hidden; }
.v33-quad-charts header,
.v33-quad-head,
.v33-quad-card-head {
  margin: 0; padding: 0; background: transparent; border: 0;
  box-shadow: none; border-radius: 0; backdrop-filter: none;
  -webkit-backdrop-filter: none;
}
.v33-quad-charts {
  display: flex; flex-direction: column; gap: 8px; direction: rtl; margin: 10px 0;
  padding: 12px 14px; width: 100%; height: auto; min-height: 0; overflow: visible;
  border-radius: 16px;
  background: linear-gradient(180deg, #0d162a 0%, #060c18 100%);
  border: 1px solid rgba(56, 189, 248, 0.30);
  box-shadow: 0 20px 50px rgba(2, 6, 23, 0.60), inset 0 1px 0 rgba(148, 163, 184, 0.08);
  color: #f8fafc;
  font-variant-numeric: tabular-nums;
}
.v33-quad-charts:fullscreen,
.v33-quad-charts:-webkit-full-screen,
.v33-quad-charts.is-v33-fullscreen {
  position: fixed; inset: 0; width: 100vw; height: 100vh; height: 100dvh;
  max-width: none; min-height: 0; margin: 0; border-radius: 0;
  overflow-y: auto; overscroll-behavior: contain;
  z-index: 9999; padding: 8px 10px; background: #060c18; border: 0;
  box-shadow: none;
}
.v33-quad-head {
  display: flex; flex-wrap: wrap; justify-content: space-between;
  align-items: center; gap: 8px 12px; flex: 0 0 auto;
  padding: 0 0 8px; border-bottom: 1px solid rgba(148, 163, 184, 0.16);
}
.v33-quad-kicker {
  display: block; font-size: 11px; font-weight: 700; color: #7dd3fc; letter-spacing: 0.01em;
}
.v33-quad-title { margin: 2px 0 0; font-size: 15px; font-weight: 800; color: #f8fafc; }
.v33-quad-head-actions {
  display: flex; flex-wrap: wrap; gap: 8px; align-items: center;
}
.v33-quad-status { font-size: 11px; color: #cbd5e1; }
.v33-quad-version-badge {
  display: inline-flex; align-items: center; gap: 4px;
  padding: 3px 10px; border-radius: 999px; font-size: 11px; font-weight: 700;
  border: 1px solid rgba(16, 185, 129, 0.55);
  background: rgba(16, 185, 129, 0.16); color: #6ee7b7;
}
.v33-quad-btn {
  font-family: inherit; font-size: 11px; padding: 4px 11px;
  border-radius: 999px; border: 1px solid rgba(148, 163, 184, 0.35);
  background: rgba(15, 23, 42, 0.85); color: #e2e8f0; cursor: pointer;
  transition: border-color 0.15s ease, background 0.15s ease, color 0.15s ease;
}
.v33-quad-btn:hover { border-color: rgba(56, 189, 248, 0.72); color: #f8fafc; }
.v33-quad-btn:focus-visible { outline: 2px solid #38bdf8; outline-offset: 2px; }
.v33-quad-btn.is-active {
  border-color: rgba(56, 189, 248, 0.88);
  background: rgba(56, 189, 248, 0.22); color: #f0f9ff; font-weight: 700;
}
.v33-quad-fullscreen {
  border-color: rgba(56, 189, 248, 0.55);
  background: rgba(56, 189, 248, 0.16); color: #bae6fd; font-weight: 700;
}
.v33-quad-fullscreen.is-active {
  border-color: rgba(251, 113, 133, 0.65);
  background: rgba(244, 63, 94, 0.18); color: #fecdd3;
}
.v33-quad-refresh {
  border-color: rgba(245, 158, 11, 0.52);
  background: rgba(245, 158, 11, 0.16); color: #fde68a;
}
.v33-quad-toolbar {
  display: flex; flex-wrap: wrap; gap: 8px 14px; align-items: center;
  padding: 7px 12px; border-radius: 12px; flex: 0 0 auto;
  background: rgba(11, 19, 41, 0.82);
  border: 1px solid rgba(148, 163, 184, 0.20);
}
.v33-quad-group {
  display: flex; flex-wrap: wrap; gap: 5px; align-items: center;
}
.v33-quad-group-label { font-size: 11px; color: #cbd5e1; font-weight: 600; }
.v33-quad-toggle {
  display: inline-flex; align-items: center; gap: 5px;
  font-size: 11px; color: #e2e8f0; cursor: pointer;
}
.v33-quad-legend {
  display: flex; flex-wrap: wrap; gap: 6px 16px; align-items: center;
  padding: 5px 12px; border-radius: 10px; flex: 0 0 auto;
  background: rgba(15, 23, 42, 0.66);
  border: 1px solid rgba(148, 163, 184, 0.16);
  font-size: 10.5px; color: #e2e8f0;
}
.v33-legend-item { display: inline-flex; align-items: center; gap: 6px; }
.v33-legend-clock { margin-inline-start: auto; color: #7dd3fc; font-weight: 700; }
.v33-swatch { display: inline-block; width: 16px; height: 3px; border-radius: 2px; }
.v33-sw-actual { background: linear-gradient(90deg, #10b981, #38bdf8); height: 3px; }
.v33-sw-hist { border-top: 2px dashed #c084fc; height: 0; }
.v33-sw-fc { background: #fbbf24; box-shadow: 0 0 6px #f59e0b; height: 3px; }
.v33-sw-band { background: rgba(245, 158, 11, 0.28); border: 1px solid rgba(245, 158, 11, 0.55); height: 9px; }
.v33-quad-grid,
#v33-quad-charts-grid {
  display: flex; flex-direction: column; gap: 0; flex: 1 1 auto; min-height: 0;
  border-radius: 14px; overflow: clip; background: #060c18;
  border: 1px solid rgba(56, 189, 248, 0.34);
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.04);
}
.v33-quad-charts.is-crosshair #v33-quad-charts-grid {
  border-color: rgba(56, 189, 248, 0.68);
}
.v33-quad-card {
  display: flex; flex-direction: column; flex: 0 0 auto; min-height: 0;
  padding: 0; gap: 0; border-radius: 0; border: 0;
  border-bottom: 1px solid rgba(148, 163, 184, 0.22);
  background: #060c18; min-width: 0;
  contain: layout style;
}
.v33-quad-card[data-v33-quad-card="master_price"] {
  border-bottom: 0;
}
.v33-quad-charts:fullscreen .v33-quad-card,
.v33-quad-charts:-webkit-full-screen .v33-quad-card,
.v33-quad-charts.is-v33-fullscreen .v33-quad-card {
  flex: 1 1 0; min-height: 125px;
}
.v33-quad-charts:fullscreen .v33-quad-card[data-v33-quad-card="master_price"],
.v33-quad-charts:-webkit-full-screen .v33-quad-card[data-v33-quad-card="master_price"],
.v33-quad-charts.is-v33-fullscreen .v33-quad-card[data-v33-quad-card="master_price"] {
  flex: 1.32 1 0; min-height: 165px;
}
.v33-quad-pane-bar {
  display: flex; flex-wrap: wrap; align-items: center;
  justify-content: space-between; gap: 6px 12px; flex: 0 0 auto;
  padding: 6px 12px;
  background: linear-gradient(90deg, rgba(15, 23, 42, 0.96), rgba(11, 19, 38, 0.92));
  border-bottom: 1px solid rgba(148, 163, 184, 0.16);
  border-inline-start: 3px solid #38bdf8;
  transition: background 0.15s ease;
}
.v33-quad-card.is-hovered .v33-quad-pane-bar {
  background: linear-gradient(90deg, rgba(22, 36, 66, 0.98), rgba(15, 26, 52, 0.96));
}
.v33-quad-card[data-v33-quad-card="herat_usd"] .v33-quad-pane-bar { border-inline-start-color: #10b981; }
.v33-quad-card[data-v33-quad-card="xau_ounce"] .v33-quad-pane-bar { border-inline-start-color: #f59e0b; }
.v33-quad-card[data-v33-quad-card="abshodeh_bubble"] .v33-quad-pane-bar { border-inline-start-color: #a78bfa; }
.v33-quad-card[data-v33-quad-card="master_price"] .v33-quad-pane-bar { border-inline-start-color: #38bdf8; }
.v33-quad-card-head {
  display: flex; flex-wrap: wrap; justify-content: flex-start;
  align-items: center; gap: 4px 10px; min-width: 0;
}
.v33-quad-card-head > div {
  display: flex; flex-wrap: wrap; align-items: baseline; gap: 2px 8px; min-width: 0;
}
.v33-quad-card-kicker {
  display: inline-block; font-size: 10.5px; color: #7dd3fc; font-weight: 700;
}
.v33-quad-card-title {
  display: inline-block; margin: 0; font-size: 12.5px; color: #f8fafc; font-weight: 800;
}
.v33-quad-card-sub {
  display: inline-block; font-size: 10.5px; color: #cbd5e1;
}
.v33-quad-badge {
  display: inline-flex; align-items: center; gap: 4px;
  padding: 2px 9px; border-radius: 999px; font-size: 10.5px; font-weight: 800;
  border: 1px solid rgba(148, 163, 184, 0.35);
  background: rgba(15, 23, 42, 0.80); color: #e2e8f0; white-space: nowrap;
}
.v33-quad-badge.is-up {
  color: #34d399; border-color: rgba(52, 211, 153, 0.55);
  background: rgba(16, 185, 129, 0.16);
}
.v33-quad-badge.is-down {
  color: #fb7185; border-color: rgba(251, 113, 133, 0.55);
  background: rgba(244, 63, 94, 0.16);
}
.v33-quad-badge.is-abstain {
  color: #fcd34d; border-color: rgba(252, 211, 77, 0.55);
  background: rgba(245, 158, 11, 0.16);
}
.v33-quad-badge.is-closed {
  color: #fca5a5; border-color: rgba(244, 63, 94, 0.48);
  background: rgba(244, 63, 94, 0.16);
}
.v33-quad-hud {
  display: flex; flex-wrap: wrap; gap: 4px 6px;
  font-size: 11px; color: #cbd5e1; align-items: center;
  font-variant-numeric: tabular-nums;
}
.v33-quad-hud-item {
  display: inline-flex; align-items: center; gap: 4px;
  padding: 2px 7px; border-radius: 7px;
  background: rgba(15, 23, 42, 0.72);
  border: 1px solid rgba(148, 163, 184, 0.16);
}
.v33-quad-hud strong { color: #f8fafc; font-weight: 700; }
.v33-quad-hud-h { font-size: 10px; color: #fbbf24; font-weight: 700; }
.v33-quad-delta { font-size: 10px; font-weight: 700; padding: 0 4px; border-radius: 4px; }
.v33-quad-delta.is-pos { color: #34d399; background: rgba(16, 185, 129, 0.14); }
.v33-quad-delta.is-neg { color: #fb7185; background: rgba(244, 63, 94, 0.14); }
.v33-quad-delta.is-flat { color: #cbd5e1; }
.v33-quad-canvas-wrap {
  position: relative; flex: 1 1 auto; min-height: 110px; height: 175px;
  border-radius: 0; border: 0; overflow: clip; background: #060c18;
}
.v33-quad-card[data-v33-quad-card="master_price"] .v33-quad-canvas-wrap {
  height: 225px;
}
.v33-quad-charts:fullscreen .v33-quad-canvas-wrap,
.v33-quad-charts:-webkit-full-screen .v33-quad-canvas-wrap,
.v33-quad-charts.is-v33-fullscreen .v33-quad-canvas-wrap {
  height: auto; min-height: 110px;
}
.v33-quad-canvas {
  display: block; width: 100%; height: 100%; touch-action: pan-y; cursor: crosshair;
}
.v33-quad-inspector {
  flex: 0 0 auto; display: flex; flex-wrap: wrap; align-items: center;
  gap: 6px 12px; padding: 8px 12px; border-radius: 12px;
  background: rgba(11, 19, 41, 0.92);
  border: 1px solid rgba(148, 163, 184, 0.24);
  font-size: 11.5px; color: #e2e8f0;
  font-variant-numeric: tabular-nums;
  transition: border-color 0.15s ease, background 0.15s ease;
}
.v33-quad-inspector.is-active {
  border-color: rgba(56, 189, 248, 0.65);
  background: rgba(13, 25, 52, 0.96);
}
.v33-insp-time {
  font-weight: 800; color: #f8fafc; white-space: nowrap;
}
.v33-insp-mode {
  display: inline-flex; align-items: center; padding: 2px 8px;
  border-radius: 999px; font-size: 10.5px; font-weight: 700;
  background: rgba(16, 185, 129, 0.14); color: #6ee7b7;
  border: 1px solid rgba(16, 185, 129, 0.40); white-space: nowrap;
}
.v33-insp-mode.is-hist {
  background: rgba(56, 189, 248, 0.14); color: #7dd3fc;
  border-color: rgba(56, 189, 248, 0.42);
}
.v33-insp-mode.is-fc {
  background: rgba(245, 158, 11, 0.16); color: #fde68a;
  border-color: rgba(245, 158, 11, 0.48);
}
.v33-insp-metrics {
  display: flex; flex-wrap: wrap; gap: 6px 8px; align-items: center;
}
.v33-insp-chip {
  display: inline-flex; align-items: center; gap: 5px;
  padding: 2px 8px; border-radius: 8px;
  background: rgba(15, 23, 42, 0.80);
  border: 1px solid rgba(148, 163, 184, 0.18);
  color: #cbd5e1; white-space: nowrap;
}
.v33-insp-chip strong { color: #f8fafc; font-weight: 700; }
.v33-insp-dot {
  display: inline-block; width: 7px; height: 7px; border-radius: 50%; flex: 0 0 auto;
}
.v33-insp-detail {
  margin-inline-start: auto; color: #fde68a; font-size: 11px; font-weight: 600;
}
.v33-quad-foot { font-size: 11px; color: #cbd5e1; flex: 0 0 auto; line-height: 1.7; }
@media (max-width: 900px) {
  .v33-quad-charts header,
  .v33-quad-head,
  .v33-quad-card-head {
    flex-direction: row; align-items: center;
  }
  .v33-quad-charts:not(.is-v33-fullscreen) { height: auto; min-height: 0; }
  .v33-quad-charts:not(.is-v33-fullscreen) .v33-quad-card {
    flex: 0 0 auto; min-height: 0;
  }
  .v33-quad-charts:not(.is-v33-fullscreen) .v33-quad-canvas-wrap {
    min-height: 190px; height: 190px;
  }
  .v33-quad-card-sub { display: none; }
  .v33-legend-clock { margin-inline-start: 0; }
  .v33-insp-detail { margin-inline-start: 0; width: 100%; }
}
.mg-v33-charts-cta {
  display: inline-flex; align-items: center; gap: 4px;
  padding: 4px 10px; border-radius: 999px; font-size: 11px;
  font-weight: 700; color: #7dd3fc; text-decoration: none;
  border: 1px solid rgba(56, 189, 248, 0.45);
  background: rgba(56, 189, 248, 0.12);
}
.mg-v33-charts-cta:hover { border-color: rgba(56, 189, 248, 0.8); }
"""



V33_POD_PAGE_CSS = (
    V33_DASHBOARD_CSS
    + """
body { margin:0; background:#0b1329; color:#f8fafc;
  font-family:Vazirmatn,Tahoma,sans-serif; line-height:1.9; }
a { color:#f59e0b; text-decoration:none; }
.pod-shell { width:min(100vw - 16px, 2400px); margin:12px auto 32px; display:grid; gap:16px; }
.pod-head { display:flex; flex-wrap:wrap; justify-content:space-between;
  align-items:flex-start; gap:12px; padding:18px 20px; border-radius:18px;
  background:#141f36; border:1px solid rgba(245,158,11,.35); }
.pod-kicker { font-size:12px; color:#94a3b8; font-weight:700; }
.pod-head h1 { margin:4px 0; font-size:20px; }
.pod-head p { margin:0; color:#cbd5e1; font-size:13px; }
.pod-actions { display:flex; flex-wrap:wrap; gap:8px; align-items:center; }
.pod-pill { padding:4px 10px; border-radius:999px; font-size:11px;
  color:#6ee7b7; border:1px solid rgba(16,185,129,.45);
  background:rgba(16,185,129,.12); }
.pod-refresh, .pod-back { padding:6px 12px; border-radius:10px; font-size:12px;
  border:1px solid rgba(245,158,11,.45); background:rgba(245,158,11,.16);
  color:#fde68a; cursor:pointer; font-family:inherit; }
.pod-back { border-color:rgba(16,185,129,.48); background:rgba(16,185,129,.14);
  color:#6ee7b7; font-weight:700; }
.pod-panel { padding:16px 18px; border-radius:18px; background:#141f36;
  border:1px solid rgba(148,163,184,.22); display:grid; gap:10px; }
.pod-panel h2 { margin:0; font-size:16px; }
.pod-panel h3 { margin:4px 0 0; font-size:14px; color:#fde68a; }
.pod-muted { color:#94a3b8; font-size:12px; }
.pod-spots-grid { display:grid; gap:10px;
  grid-template-columns:repeat(auto-fit, minmax(170px, 1fr)); }
.pod-spot { display:grid; gap:3px; padding:10px 12px; border-radius:12px;
  background:rgba(11,19,41,.65); border:1px solid rgba(148,163,184,.18); }
.pod-spot span { font-size:11px; color:#94a3b8; }
.pod-spot strong { font-size:14px; color:#fde68a; }
.pod-table-wrap { overflow-x:auto; }
.pod-table { width:100%; border-collapse:collapse; font-size:12px; }
.pod-table th, .pod-table td { padding:8px 10px;
  border-bottom:1px solid rgba(148,163,184,.16); text-align:right;
  white-space:nowrap; }
.pod-table th { color:#94a3b8; font-weight:700; }
.pod-desks { display:grid; gap:12px;
  grid-template-columns:repeat(auto-fit, minmax(300px, 1fr)); }
.mg-score-grid { display:flex; flex-wrap:wrap; gap:10px; }
.mg-score-card { flex:1 1 150px; display:grid; gap:3px; padding:10px 12px;
  border-radius:12px; background:rgba(11,19,41,.65);
  border:1px solid rgba(148,163,184,.18); }
.mg-score-card span { font-size:11px; color:#94a3b8; }
.mg-score-card strong { font-size:14px; color:#f8fafc; }
.mg-dir-up { color:#34d399; }
.mg-dir-down { color:#fb7185; }
.mg-dir-abstain { color:#fcd34d; }
"""
)














V33_QUAD_CHARTS_JS = r"""/* Workstream E2: dependency-free 4-panel V3.3 canvas chart studio. */
(function () {
  "use strict";

  if (window.__v33QuadChartsBoot && window.__v33QuadChartsBoot.__v33Boot) {
    return;
  }

  var SECTION_ID = "v33-quad-charts-section";
  var GRID_ID = "v33-quad-charts-grid";
  var REFRESH_MS = 60000;
  var CACHE_TTL_MS = 60000;
  var PANELS = [
    { key: "herat_usd", canvasId: "v33-chart-herat", isTop: true, isBottom: false },
    { key: "xau_ounce", canvasId: "v33-chart-xau", isTop: false, isBottom: false },
    { key: "abshodeh_bubble", canvasId: "v33-chart-abshodeh-bubble", isTop: false, isBottom: false },
    { key: "master_price", canvasId: "v33-chart-master", isTop: false, isBottom: true }
  ];
  var FA_DIGITS = ["۰", "۱", "۲", "۳", "۴", "۵", "۶", "۷", "۸", "۹"];
  var JALALI_MONTHS = [
    "فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور",
    "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند"
  ];
  var JALALI_WEEKDAYS = [
    "یکشنبه", "دوشنبه", "سه‌شنبه", "چهارشنبه", "پنجشنبه", "جمعه", "شنبه"
  ];
  var TEHRAN_OFFSET_SEC = 12600;
  var PANEL_THEMES = {
    herat_usd: {
      line: "#10b981",
      fillTop: "rgba(16, 185, 129, 0.24)",
      fillBot: "rgba(16, 185, 129, 0.01)"
    },
    xau_ounce: {
      line: "#f59e0b",
      fillTop: "rgba(245, 158, 11, 0.22)",
      fillBot: "rgba(245, 158, 11, 0.01)"
    },
    abshodeh_bubble: {
      line: "#a78bfa",
      fillTop: "rgba(16, 185, 129, 0.24)",
      fillBot: "rgba(244, 63, 94, 0.24)"
    },
    master_price: {
      line: "#38bdf8",
      fillTop: "rgba(56, 189, 248, 0.24)",
      fillBot: "rgba(56, 189, 248, 0.01)"
    }
  };
  var COLORS = {
    bg: "#060c18",
    grid: "rgba(148, 163, 184, 0.11)",
    axis: "#94a3b8",
    axisDay: "#e2e8f0",
    muted: "#94a3b8",
    actual: "#38bdf8",
    pred: "#c084fc",
    forecast: "#fbbf24",
    forecastDot: "#fde68a",
    glow: "rgba(245, 158, 11, 0.85)",
    bandFill: "rgba(245, 158, 11, 0.14)",
    bandStroke: "rgba(245, 158, 11, 0.34)",
    weekendFill: "rgba(244, 63, 94, 0.10)",
    closed: "#fca5a5",
    forecastFill: "rgba(245, 158, 11, 0.055)",
    nowLine: "rgba(245, 158, 11, 0.72)",
    nowText: "#fcd34d",
    zeroLine: "rgba(226, 232, 240, 0.65)",
    zeroText: "#e2e8f0",
    up: "#34d399",
    down: "#fb7185",
    flat: "#fcd34d",
    crosshair: "rgba(226, 232, 240, 0.72)",
    crosshairText: "#e2e8f0",
    pillInk: "#060c18"
  };
  var state = {
    booted: false,
    loading: false,
    timer: null,
    horizon: "60m",
    hours: 48,
    bubbleUnit: "toman",
    showBand: true,
    showMarkers: true,
    charts: null,
    range: null,
    hoverEpoch: null,
    hoverPanelKey: null,
    rafPending: false,
    windowBound: false,
    canvasBound: {},
    resizeObserver: null,
    abortController: null,
    requestSeq: 0,
    cache: {}
  };

  function sectionEl() {
    return document.getElementById(SECTION_ID);
  }

  function numeric(value) {
    if (typeof value === "number") {
      return isFinite(value) ? value : null;
    }
    if (value === null || value === undefined || value === "") return null;
    var parsed = Number(value);
    return isFinite(parsed) ? parsed : null;
  }

  function faDigits(text) {
    return String(text).replace(/[0-9]/g, function (digit) {
      return FA_DIGITS[Number(digit)];
    });
  }

  function faNum(value, decimals) {
    var n = numeric(value);
    if (n === null) return "—";
    var digits = decimals === undefined ? 0 : Math.max(0, decimals);
    var parts = Math.abs(n).toFixed(digits).split(".");
    parts[0] = parts[0].replace(/\B(?=(\d{3})+(?!\d))/g, ",");
    return (n < 0 ? "-" : "") + faDigits(parts.join("."));
  }

  function faSigned(value, decimals) {
    var n = numeric(value);
    if (n === null) return "—";
    var body = faNum(Math.abs(n), decimals);
    if (n > 0) return "+" + body;
    if (n < 0) return "-" + body;
    return body;
  }

  function faPercent(value) {
    var n = numeric(value);
    if (n === null) return "—";
    var pct = Math.abs(n) <= 1.5 ? n * 100 : n;
    return faNum(pct, 1) + "٪";
  }


  function pad2(value) {
    return (value < 10 ? "0" : "") + value;
  }

  function gregorianToJalali(gy, gm, gd) {
    var gdm = [0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334];
    var gy2 = gm > 2 ? gy + 1 : gy;
    var days = 355666 + (365 * gy)
      + Math.floor((gy2 + 3) / 4)
      - Math.floor((gy2 + 99) / 100)
      + Math.floor((gy2 + 399) / 400)
      + gd + gdm[gm - 1];
    var jy = -1595 + (33 * Math.floor(days / 12053));
    days %= 12053;
    jy += 4 * Math.floor(days / 1461);
    days %= 1461;
    if (days > 365) {
      jy += Math.floor((days - 1) / 365);
      days = (days - 1) % 365;
    }
    var jm;
    var jd;
    if (days < 186) {
      jm = 1 + Math.floor(days / 31);
      jd = 1 + (days % 31);
    } else {
      jm = 7 + Math.floor((days - 186) / 30);
      jd = 1 + ((days - 186) % 30);
    }
    return [jy, jm, jd];
  }

  function tehranParts(epoch) {
    var moment = new Date((Number(epoch) + TEHRAN_OFFSET_SEC) * 1000);
    var gy = moment.getUTCFullYear();
    var gm = moment.getUTCMonth() + 1;
    var gd = moment.getUTCDate();
    var jal = gregorianToJalali(gy, gm, gd);
    return {
      gy: gy,
      gm: gm,
      gd: gd,
      jy: jal[0],
      jm: jal[1],
      jd: jal[2],
      monthName: JALALI_MONTHS[jal[1] - 1] || "",
      weekdayName: JALALI_WEEKDAYS[moment.getUTCDay()] || "",
      hour: moment.getUTCHours(),
      minute: moment.getUTCMinutes()
    };
  }

  function fmtTehranClock(epoch) {
    var p = tehranParts(epoch);
    return faDigits(pad2(p.hour) + ":" + pad2(p.minute));
  }

  function fmtShamsiShort(epoch) {
    var p = tehranParts(epoch);
    return faDigits(String(p.jd)) + " " + p.monthName;
  }

  function fmtShamsiDateTime(epoch) {
    return fmtShamsiShort(epoch) + " " + fmtTehranClock(epoch);
  }

  function fmtShamsiFull(epoch) {
    var p = tehranParts(epoch);
    return p.weekdayName + " " + faDigits(String(p.jd)) + " " + p.monthName
      + " " + faDigits(String(p.jy)) + " · " + fmtTehranClock(epoch);
  }

  function fmtTime(epoch, withDate) {
    return withDate ? fmtShamsiDateTime(epoch) : fmtTehranClock(epoch);
  }

  function unitOf(panel) {
    return panel && panel.unit ? String(panel.unit) : "";
  }

  function fmtValue(panel, value, signed) {
    var n = numeric(value);
    if (n === null) return "—";
    var unit = unitOf(panel);
    if (unit === "bps") return (signed ? faSigned(n, 1) : faNum(n, 1)) + " bps";
    if (unit === "دلار") return (signed ? faSigned(n, 2) : faNum(n, 2)) + " $";
    return (signed ? faSigned(n, 0) : faNum(n, 0)) + " تومان";
  }

  function fmtCompact(panel, value, signed) {
    var n = numeric(value);
    if (n === null) return "—";
    var unit = unitOf(panel);
    if (unit === "bps") return (signed ? faSigned(n, 1) : faNum(n, 1)) + " bps";
    if (unit === "دلار") return (signed ? faSigned(n, 2) : faNum(n, 2)) + " $";
    var abs = Math.abs(n);
    var prefix = signed ? (n > 0 ? "+" : (n < 0 ? "-" : "")) : (n < 0 ? "-" : "");
    if (abs >= 1e9) return prefix + faNum(abs / 1e9, 2) + " م‌د";
    if (abs >= 1e6) return prefix + faNum(abs / 1e6, 2) + " م";
    if (abs >= 1000) return prefix + faNum(Math.round(abs / 1000), 0) + " هز";
    return prefix + faNum(abs, 0);
  }

  function fmtAxis(panel, value) {
    var n = numeric(value);
    if (n === null) return "—";
    var unit = unitOf(panel);
    if (unit === "bps") return faNum(n, 1);
    if (unit === "دلار") return faNum(n, 2);
    var abs = Math.abs(n);
    if (abs >= 1e9) return faNum(n / 1e9, 2) + " م‌د";
    if (abs >= 1e6) return faNum(n / 1e6, 2) + " م";
    if (abs >= 10000) return faNum(Math.round(n / 1000), 0) + " هزار";
    return faNum(n, 0);
  }

  function horizonShortFa(h) {
    if (h === "30m" || h === 30) return "۳۰د";
    if (h === "60m" || h === 60) return "۱س";
    if (h === "120m" || h === 120) return "۲س";
    if (h === "240m" || h === 240) return "۴س";
    return String(h || "");
  }

  function tehranClockTicks(minEpoch, nowEpoch) {
    if (!isFinite(minEpoch) || !isFinite(nowEpoch) || nowEpoch <= minEpoch) {
      return [];
    }
    var span = nowEpoch - minEpoch;
    var step;
    if (span <= 16 * 3600) step = 2 * 3600;
    else if (span <= 30 * 3600) step = 4 * 3600;
    else if (span <= 56 * 3600) step = 6 * 3600;
    else if (span <= 84 * 3600) step = 12 * 3600;
    else step = 24 * 3600;
    var startLocal = Math.ceil((minEpoch + TEHRAN_OFFSET_SEC) / step) * step;
    var firstEpoch = startLocal - TEHRAN_OFFSET_SEC;
    var ticks = [];
    for (var ep = firstEpoch; ep < nowEpoch - span * 0.035; ep += step) {
      if (ep >= minEpoch + span * 0.025) {
        ticks.push(ep);
        if (ticks.length > 16) break;
      }
    }
    return ticks;
  }

  function niceTicks(minimum, maximum, count) {
    if (!isFinite(minimum) || !isFinite(maximum) || maximum <= minimum) {
      return [];
    }
    var span = maximum - minimum;
    var step = span / Math.max(2, count);
    var magnitude = Math.pow(10, Math.floor(Math.log(step) / Math.LN10));
    var error = step / magnitude;
    if (error >= 7.5) step = magnitude * 10;
    else if (error >= 3.5) step = magnitude * 5;
    else if (error >= 1.5) step = magnitude * 2;
    var ticks = [];
    var start = Math.ceil(minimum / step) * step;
    for (var value = start; value <= maximum + step * 0.5; value += step) {
      ticks.push(Math.round(value * 1e6) / 1e6);
      if (ticks.length > 14) break;
    }
    return ticks;
  }

  function prepareCanvas(canvas) {
    var rect = canvas.getBoundingClientRect();
    if (!rect || rect.width < 10 || rect.height < 10) return null;
    var cssWidth = Math.max(220, Math.round(rect.width));
    var cssHeight = Math.max(96, Math.round(rect.height));
    var ratio = Math.max(1, window.devicePixelRatio || 1);
    var pixelWidth = Math.round(cssWidth * ratio);
    var pixelHeight = Math.round(cssHeight * ratio);
    if (canvas.width !== pixelWidth || canvas.height !== pixelHeight) {
      canvas.width = pixelWidth;
      canvas.height = pixelHeight;
    }
    var ctx = canvas.getContext("2d");
    if (!ctx) return null;
    ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
    return { ctx: ctx, width: cssWidth, height: cssHeight };
  }

  function geometry(width, height, isBottom, isTop) {
    var plotL = 12;
    var plotR = Math.max(plotL + 60, width - 98);
    var plotT = isTop ? 26 : 12;
    var plotB = Math.max(plotT + 36, height - (isBottom ? 36 : 8));
    return {
      plotL: plotL, plotR: plotR, plotT: plotT, plotB: plotB,
      plotW: plotR - plotL, plotH: plotB - plotT, width: width
    };
  }

  function xLayout(range, geo) {
    if (!range || range.max <= range.min) {
      return { nowX: geo.plotR, histW: geo.plotW, fcW: 0, hasFc: false };
    }
    var now = numeric(range.now);
    if (now === null || now <= range.min || now >= range.max) {
      return { nowX: geo.plotR, histW: geo.plotW, fcW: 0, hasFc: false };
    }
    var fcW = Math.min(geo.plotW * 0.32, Math.max(120, Math.round(geo.plotW * 0.21)));
    var histW = Math.max(40, geo.plotW - fcW);
    return {
      nowX: geo.plotL + histW,
      histW: histW,
      fcW: geo.plotW - histW,
      hasFc: true
    };
  }

  function xOf(epoch, range, geo) {
    if (!range || range.max <= range.min) return geo.plotL;
    var val = Number(epoch);
    var lay = xLayout(range, geo);
    if (!lay.hasFc) {
      var ratio = (val - range.min) / (range.max - range.min);
      if (!isFinite(ratio)) ratio = 0;
      return geo.plotL + Math.max(0, Math.min(1, ratio)) * geo.plotW;
    }
    if (val <= range.now) {
      var rH = (val - range.min) / Math.max(1, range.now - range.min);
      if (!isFinite(rH)) rH = 0;
      return geo.plotL + Math.max(0, Math.min(1, rH)) * lay.histW;
    }
    var rF = (val - range.now) / Math.max(1, range.max - range.now);
    if (!isFinite(rF)) rF = 0;
    return lay.nowX + Math.max(0, Math.min(1, rF)) * lay.fcW;
  }

  function epochOfX(x, range, geo) {
    if (!range || range.max <= range.min) return null;
    var clampedX = Math.max(geo.plotL, Math.min(geo.plotR, x));
    var lay = xLayout(range, geo);
    if (!lay.hasFc) {
      var f = (clampedX - geo.plotL) / Math.max(1, geo.plotW);
      return range.min + f * (range.max - range.min);
    }
    if (clampedX <= lay.nowX) {
      var fH = (clampedX - geo.plotL) / Math.max(1, lay.histW);
      return range.min + fH * (range.now - range.min);
    }
    var fF = (clampedX - lay.nowX) / Math.max(1, lay.fcW);
    return range.now + fF * (range.max - range.now);
  }

  function yOf(value, bounds, geo) {
    var ratio = (Number(value) - bounds.min) / (bounds.max - bounds.min);
    if (!isFinite(ratio)) ratio = 0;
    ratio = Math.max(0, Math.min(1, ratio));
    return geo.plotB - ratio * geo.plotH;
  }


  function resolveRange(charts) {
    var shared = charts && charts.shared_time_range ? charts.shared_time_range : null;
    var min = shared ? numeric(shared.min_epoch) : null;
    var max = shared ? numeric(shared.max_epoch) : null;
    var now = shared ? numeric(shared.now_epoch) : null;
    if (min !== null && max !== null && max > min) {
      return { min: min, max: max, now: now !== null ? now : max };
    }
    var lo = Infinity;
    var hi = -Infinity;
    var latest = null;
    var panels = charts && charts.panels ? charts.panels : {};
    Object.keys(panels).forEach(function (key) {
      var panel = panels[key] || {};
      var series = panel.actual_series || [];
      for (var i = 0; i < series.length; i++) {
        var t = numeric(series[i] && series[i].t);
        if (t !== null) {
          if (t < lo) lo = t;
          if (t > hi) hi = t;
          if (latest === null || t > latest) latest = t;
        }
      }
      var hist = panel.predicted_history || [];
      for (var j = 0; j < hist.length; j++) {
        var ht = numeric(hist[j] && hist[j].t);
        if (ht !== null) {
          if (ht < lo) lo = ht;
          if (ht > hi) hi = ht;
        }
      }
      var fc = panel.forward_forecast || [];
      for (var k = 0; k < fc.length; k++) {
        var ft = numeric(fc[k] && fc[k].t);
        if (ft !== null) {
          if (ft < lo) lo = ft;
          if (ft > hi) hi = ft;
        }
      }
    });
    if (!isFinite(lo) || !isFinite(hi) || hi <= lo) return null;
    return { min: lo, max: hi, now: latest !== null ? latest : hi };
  }

  function getPreparedPanel(panel, includeBand) {
    if (!panel || typeof panel !== "object") return null;
    var tag = includeBand ? 1 : 0;
    if (panel.__v33Prepared && panel.__v33Prepared.tag === tag) {
      return panel.__v33Prepared;
    }
    var lo = Infinity;
    var hi = -Infinity;
    function take(value) {
      if (value === null || value === undefined) return;
      var n = numeric(value);
      if (n === null) return;
      if (n < lo) lo = n;
      if (n > hi) hi = n;
    }
    var actualSeries = Array.isArray(panel.actual_series) ? panel.actual_series : [];
    var actualPoints = [];
    var i;
    for (i = 0; i < actualSeries.length; i++) {
      var ap = actualSeries[i] || {};
      var at = numeric(ap.t);
      var av = numeric(ap.v);
      if (at !== null && av !== null) {
        actualPoints.push({ t: at, v: av });
        take(av);
      }
    }
    actualPoints.sort(function (left, right) { return left.t - right.t; });

    var hist = Array.isArray(panel.predicted_history) ? panel.predicted_history : [];
    var histPoints = [];
    var predPoints = [];
    var bandPoints = [];
    for (i = 0; i < hist.length; i++) {
      var hp = hist[i] || {};
      var ht = numeric(hp.t);
      var hv = numeric(hp.pred);
      if (ht !== null && hv !== null) {
        histPoints.push({ t: ht, v: hv, dir: hp.dir });
        predPoints.push({ t: ht, pred: hv });
        take(hv);
      }
      if (includeBand) {
        var hb10 = numeric(hp.q10);
        var hb90 = numeric(hp.q90);
        take(hb10);
        take(hb90);
        if (ht !== null && hb10 !== null && hb90 !== null) {
          bandPoints.push({ t: ht, q10: hb10, q90: hb90 });
        }
      }
    }
    histPoints.sort(function (left, right) { return left.t - right.t; });

    var fc = Array.isArray(panel.forward_forecast) ? panel.forward_forecast : [];
    var fcPoints = [];
    var fp = null;
    for (i = 0; i < fc.length; i++) {
      fp = fc[i] || {};
      var ft = numeric(fp.t);
      var fv = numeric(fp.pred);
      var fq10 = numeric(fp.q10);
      var fq90 = numeric(fp.q90);
      if (ft !== null && fv !== null) {
        fcPoints.push({
          t: ft, v: fv,
          h_min: numeric(fp.h_min),
          h_label: fp.h_label || "",
          q10: fq10, q90: fq90,
          dir: fp.dir, conf: numeric(fp.conf),
          origin: numeric(fp.origin_t)
        });
        predPoints.push({ t: ft, pred: fv });
        take(fv);
      }
      if (includeBand) {
        take(fq10);
        take(fq90);
        if (ft !== null && fq10 !== null && fq90 !== null) {
          bandPoints.push({ t: ft, q10: fq10, q90: fq90 });
        }
      }
    }
    fcPoints.sort(function (left, right) { return left.t - right.t; });
    predPoints.sort(function (left, right) { return left.t - right.t; });
    bandPoints.sort(function (left, right) { return left.t - right.t; });

    var pathPoints = [];
    if (fcPoints.length) {
      if (actualPoints.length) {
        var lastActual = actualPoints[actualPoints.length - 1];
        pathPoints.push({ t: lastActual.t, v: lastActual.v });
      } else {
        var originT = fcPoints[0].origin !== null ? fcPoints[0].origin : fcPoints[0].t;
        pathPoints.push({ t: originT, v: fcPoints[0].v });
      }
      for (i = 0; i < fcPoints.length; i++) {
        pathPoints.push({ t: fcPoints[i].t, v: fcPoints[i].v });
      }
    }

    take(panel.zero_line);
    var bounds = null;
    if (isFinite(lo) && isFinite(hi)) {
      if (lo === hi) {
        var pad = Math.abs(lo) * 0.02 || 1;
        lo -= pad;
        hi += pad;
      }
      var margin = (hi - lo) * 0.08;
      bounds = { min: lo - margin, max: hi + margin };
    }

    var prepared = {
      tag: tag,
      bounds: bounds,
      actualPoints: actualPoints,
      histPoints: histPoints,
      fcPoints: fcPoints,
      pathPoints: pathPoints,
      bandPoints: bandPoints,
      predPoints: predPoints,
      latestActual: actualPoints.length ? actualPoints[actualPoints.length - 1].v : null,
      latestPred: fcPoints.length
        ? fcPoints[fcPoints.length - 1].v
        : (histPoints.length ? histPoints[histPoints.length - 1].v : null)
    };
    panel.__v33Prepared = prepared;
    return prepared;
  }

  function nearestByT(points, epoch) {
    if (!Array.isArray(points) || !points.length) return null;
    var target = numeric(epoch);
    if (target === null) return null;
    var lo = 0;
    var hi = points.length - 1;
    while (lo <= hi) {
      var mid = (lo + hi) >> 1;
      var mt = points[mid] ? numeric(points[mid].t) : null;
      if (mt === null) break;
      if (mt === target) return points[mid];
      if (mt < target) lo = mid + 1;
      else hi = mid - 1;
    }
    if (lo <= hi) {
      var best = null;
      var bestDistance = Infinity;
      for (var i = 0; i < points.length; i++) {
        var point = points[i];
        var t = point ? numeric(point.t) : null;
        if (t === null) continue;
        var distance = Math.abs(t - target);
        if (distance < bestDistance) {
          bestDistance = distance;
          best = point;
        }
      }
      return best;
    }
    var candA = lo < points.length ? points[lo] : null;
    var candB = hi >= 0 ? points[hi] : null;
    if (!candA) return candB;
    if (!candB) return candA;
    var dA = Math.abs(numeric(candA.t) - target);
    var dB = Math.abs(numeric(candB.t) - target);
    return dA <= dB ? candA : candB;
  }

  function drawAxisPill(ctx, x, y, width, text, bgColor, textColor, borderColor, pillHeight) {
    var h = pillHeight || 17;
    var halfH = h / 2;
    ctx.save();
    ctx.fillStyle = bgColor;
    ctx.beginPath();
    ctx.roundRect ? ctx.roundRect(x, y - halfH, width, h, 5) : ctx.rect(x, y - halfH, width, h);
    ctx.fill();
    if (borderColor) {
      ctx.strokeStyle = borderColor;
      ctx.lineWidth = 1;
      ctx.stroke();
    }
    ctx.fillStyle = textColor;
    ctx.font = "bold 10px Vazirmatn, Tahoma, sans-serif";
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText(text, x + width / 2, y + 0.5);
    ctx.restore();
  }

  function activeForecastPoint(prep, horizonStr) {
    if (!prep || !prep.fcPoints || !prep.fcPoints.length) return null;
    var targetMin = parseInt(String(horizonStr || "60m"), 10);
    for (var i = 0; i < prep.fcPoints.length; i++) {
      if (prep.fcPoints[i].h_min === targetMin) return prep.fcPoints[i];
    }
    return prep.fcPoints[0];
  }

  function dirFaLabel(dir) {
    if (dir === "UP") return "صعودی ↑";
    if (dir === "DOWN") return "نزولی ↓";
    return "صبر ⏸";
  }

  function drawPanel(panel, spec, canvas, range) {
    var preparedCanvas = prepareCanvas(canvas);
    if (!preparedCanvas) return;
    var ctx = preparedCanvas.ctx;
    var width = preparedCanvas.width;
    var height = preparedCanvas.height;
    var isBottom = !!(spec && spec.isBottom);
    var isTop = !!(spec && spec.isTop);
    var theme = PANEL_THEMES[spec.key] || {
      line: COLORS.actual,
      fillTop: "rgba(56, 189, 248, 0.22)",
      fillBot: "rgba(56, 189, 248, 0.01)"
    };
    ctx.clearRect(0, 0, width, height);
    ctx.fillStyle = COLORS.bg;
    ctx.fillRect(0, 0, width, height);
    var geo = geometry(width, height, isBottom, isTop);
    var prep = getPreparedPanel(panel, state.showBand);
    var bounds = prep ? prep.bounds : null;
    if (!panel || !prep || !bounds || !range) {
      ctx.fillStyle = COLORS.muted;
      ctx.font = "12px Vazirmatn, Tahoma, sans-serif";
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.fillText("دادهٔ کافی برای این پنل در دسترس نیست", width / 2, height / 2);
      return;
    }
    var i;
    var lay = xLayout(range, geo);
    var nowEpoch = numeric(range.now);

    /* Weekend closure bands (Panel 2 XAU). */
    var bands = Array.isArray(panel.weekend_bands) ? panel.weekend_bands : [];
    for (i = 0; i < bands.length; i++) {
      var band = bands[i] || {};
      var bandStart = numeric(band.start !== undefined ? band.start : band.start_epoch);
      var bandEnd = numeric(band.end !== undefined ? band.end : band.end_epoch);
      if (bandStart === null || bandEnd === null || bandEnd <= bandStart) continue;
      var clampedStart = Math.max(bandStart, range.min);
      var clampedEnd = Math.min(bandEnd, range.max);
      if (clampedEnd <= clampedStart) continue;
      var bx0 = xOf(clampedStart, range, geo);
      var bx1 = xOf(clampedEnd, range, geo);
      ctx.fillStyle = COLORS.weekendFill;
      ctx.fillRect(bx0, geo.plotT, Math.max(1, bx1 - bx0), geo.plotH);
      if (bx1 - bx0 > 34) {
        ctx.fillStyle = COLORS.closed;
        ctx.font = "10px Tahoma, sans-serif";
        ctx.textAlign = "center";
        ctx.textBaseline = "top";
        ctx.fillText("تعطیل", (bx0 + bx1) / 2, geo.plotT + 4);
      }
    }

    /* Forward forecast corridor (right side from "now") and vertical dashed "now" line. */
    var bandPoints = prep.bandPoints;
    var actualPoints = prep.actualPoints;
    var histPoints = prep.histPoints;
    var fcPoints = prep.fcPoints;
    var pathPoints = prep.pathPoints;

    if (lay.hasFc) {
      ctx.fillStyle = COLORS.forecastFill;
      ctx.fillRect(lay.nowX, geo.plotT, Math.max(0, geo.plotR - lay.nowX), geo.plotH);
      if (isTop) {
        ctx.fillStyle = COLORS.nowText;
        ctx.font = "bold 10.5px Vazirmatn, Tahoma, sans-serif";
        ctx.textAlign = "center";
        ctx.textBaseline = "top";
        ctx.fillText("منطقهٔ پیش‌بینی آینده", lay.nowX + lay.fcW / 2, Math.max(5, geo.plotT - 19));
      }
    }

    /* Gridlines + Tehran clock & Shamsi calendar axis labels. */
    ctx.save();
    ctx.strokeStyle = COLORS.grid;
    ctx.lineWidth = 1;
    ctx.font = "10px Vazirmatn, Tahoma, sans-serif";
    var yTicks = niceTicks(bounds.min, bounds.max, 4);
    for (i = 0; i < yTicks.length; i++) {
      var yv = yTicks[i];
      var yy = yOf(yv, bounds, geo);
      ctx.beginPath();
      ctx.moveTo(geo.plotL, yy);
      ctx.lineTo(geo.plotR, yy);
      ctx.stroke();
      ctx.fillStyle = COLORS.axis;
      ctx.textAlign = "left";
      ctx.textBaseline = "middle";
      ctx.fillText(fmtAxis(panel, yv), geo.plotR + 6, yy);
    }
    var xTicks = tehranClockTicks(range.min, nowEpoch !== null ? nowEpoch : range.max);
    var lastDayKey = "";
    for (i = 0; i < xTicks.length; i++) {
      var xv = xTicks[i];
      var xx = xOf(xv, range, geo);
      if (xx < geo.plotL - 1 || xx > lay.nowX - 4) continue;
      var tp = tehranParts(xv);
      var dayKey = tp.jy + "-" + tp.jm + "-" + tp.jd;
      var isMidnight = tp.hour === 0 && tp.minute === 0;
      var showDay = isMidnight || dayKey !== lastDayKey;
      lastDayKey = dayKey;
      ctx.strokeStyle = showDay ? "rgba(148, 163, 184, 0.20)" : COLORS.grid;
      ctx.beginPath();
      ctx.moveTo(xx, geo.plotT);
      ctx.lineTo(xx, geo.plotB);
      ctx.stroke();
      if (isBottom) {
        var label = showDay ? fmtShamsiShort(xv) : fmtTehranClock(xv);
        ctx.fillStyle = showDay ? COLORS.axisDay : COLORS.axis;
        ctx.font = showDay ? "bold 10.5px Vazirmatn, Tahoma, sans-serif" : "10px Vazirmatn, Tahoma, sans-serif";
        ctx.textAlign = "center";
        ctx.textBaseline = "top";
        var labelX = Math.min(Math.max(xx, geo.plotL + 28), lay.nowX - 24);
        ctx.fillText(label, labelX, geo.plotB + 10);
      }
    }

    /* Forward horizon vertical guides (+30d / +1s / +2s / +4s). */
    var lastFcLblX = -Infinity;
    for (i = 0; i < fcPoints.length; i++) {
      var fcp = fcPoints[i];
      var fcx = xOf(fcp.t, range, geo);
      ctx.save();
      ctx.setLineDash([2, 4]);
      ctx.strokeStyle = "rgba(251, 191, 36, 0.20)";
      ctx.beginPath();
      ctx.moveTo(fcx, geo.plotT);
      ctx.lineTo(fcx, geo.plotB);
      ctx.stroke();
      ctx.restore();
      if (isBottom && Math.abs(fcx - lastFcLblX) >= 26) {
        lastFcLblX = fcx;
        ctx.fillStyle = COLORS.nowText;
        ctx.font = "bold 10px Vazirmatn, Tahoma, sans-serif";
        ctx.textAlign = Math.abs(fcx - geo.plotR) < 16 ? "right" : "center";
        ctx.textBaseline = "top";
        ctx.fillText("+" + horizonShortFa(fcp.h_min), fcx, geo.plotB + 10);
      }
    }

    /* Clean L-axis divider (continuous Y gutter + bottom shared timeline). */
    ctx.strokeStyle = "rgba(148, 163, 184, 0.26)";
    ctx.beginPath();
    ctx.moveTo(geo.plotR, geo.plotT);
    ctx.lineTo(geo.plotR, geo.plotB);
    if (isBottom) {
      ctx.moveTo(geo.plotL, geo.plotB);
      ctx.lineTo(geo.plotR, geo.plotB);
    }
    ctx.stroke();
    ctx.restore();

    /* "Now" boundary dashed vertical line & Tehran clock pill. */
    if (lay.hasFc && nowEpoch !== null) {
      ctx.save();
      ctx.setLineDash([4, 3]);
      ctx.strokeStyle = COLORS.nowLine;
      ctx.lineWidth = 1.3;
      ctx.beginPath();
      ctx.moveTo(lay.nowX, geo.plotT);
      ctx.lineTo(lay.nowX, geo.plotB);
      ctx.stroke();
      ctx.restore();
      if (isTop) {
        drawAxisPill(ctx, lay.nowX - 36, 13, 72, "الان " + fmtTehranClock(nowEpoch), "#f59e0b", COLORS.pillInk, null, 18);
      }
      if (isBottom) {
        ctx.save();
        ctx.fillStyle = COLORS.nowText;
        ctx.font = "bold 10.5px Vazirmatn, Tahoma, sans-serif";
        ctx.textAlign = "center";
        ctx.textBaseline = "top";
        ctx.fillText("الان", lay.nowX, geo.plotB + 10);
        ctx.restore();
      }
    }

    /* Panel 3 horizontal zero equilibrium line (Abshodeh Bubble). */
    var zeroLine = numeric(panel.zero_line);
    var zeroY = null;
    if (zeroLine !== null) {
      zeroY = yOf(zeroLine, bounds, geo);
      ctx.save();
      ctx.setLineDash([6, 5]);
      ctx.strokeStyle = COLORS.zeroLine;
      ctx.lineWidth = 1.3;
      ctx.beginPath();
      ctx.moveTo(geo.plotL, zeroY);
      ctx.lineTo(geo.plotR, zeroY);
      ctx.stroke();
      var zeroLabel = "خط تعادل صفر حباب";
      ctx.font = "bold 10px Vazirmatn, Tahoma, sans-serif";
      var zW = Math.ceil(ctx.measureText(zeroLabel).width) + 14;
      var zX = Math.max(geo.plotL + 4, geo.plotR - zW - 6);
      var zY = Math.max(geo.plotT + 10, Math.min(geo.plotB - 10, zeroY - 12));
      ctx.restore();
      drawAxisPill(ctx, zX, zY, zW, zeroLabel, "rgba(15, 23, 42, 0.88)", COLORS.zeroText, "rgba(226, 232, 240, 0.35)", 17);
    }

    /* q10..q90 uncertainty band (history + smooth forward fan from live spot). */
    if (state.showBand) {
      var histBandPts = [];
      for (i = 0; i < bandPoints.length; i++) {
        if (nowEpoch === null || bandPoints[i].t <= nowEpoch) histBandPts.push(bandPoints[i]);
      }
      if (histBandPts.length >= 2) {
        ctx.save();
        ctx.beginPath();
        ctx.moveTo(xOf(histBandPts[0].t, range, geo), yOf(histBandPts[0].q90, bounds, geo));
        for (i = 1; i < histBandPts.length; i++) {
          ctx.lineTo(xOf(histBandPts[i].t, range, geo), yOf(histBandPts[i].q90, bounds, geo));
        }
        for (i = histBandPts.length - 1; i >= 0; i--) {
          ctx.lineTo(xOf(histBandPts[i].t, range, geo), yOf(histBandPts[i].q10, bounds, geo));
        }
        ctx.closePath();
        ctx.fillStyle = "rgba(192, 132, 252, 0.08)";
        ctx.fill();
        ctx.restore();
      }
      if (fcPoints.length) {
        var fcBand = [];
        if (actualPoints.length) {
          var spotAnchor = actualPoints[actualPoints.length - 1];
          fcBand.push({ t: spotAnchor.t, q10: spotAnchor.v, q90: spotAnchor.v });
        }
        for (i = 0; i < fcPoints.length; i++) {
          if (fcPoints[i].q10 !== null && fcPoints[i].q90 !== null) {
            fcBand.push({ t: fcPoints[i].t, q10: fcPoints[i].q10, q90: fcPoints[i].q90 });
          }
        }
        if (fcBand.length >= 2) {
          ctx.save();
          ctx.beginPath();
          ctx.moveTo(xOf(fcBand[0].t, range, geo), yOf(fcBand[0].q90, bounds, geo));
          for (i = 1; i < fcBand.length; i++) {
            ctx.lineTo(xOf(fcBand[i].t, range, geo), yOf(fcBand[i].q90, bounds, geo));
          }
          for (i = fcBand.length - 1; i >= 0; i--) {
            ctx.lineTo(xOf(fcBand[i].t, range, geo), yOf(fcBand[i].q10, bounds, geo));
          }
          ctx.closePath();
          ctx.fillStyle = COLORS.bandFill;
          ctx.fill();
          ctx.strokeStyle = COLORS.bandStroke;
          ctx.lineWidth = 1;
          ctx.stroke();
          ctx.restore();
        }
      }
    }

    /* Actual area gradient + crisp line. */
    if (actualPoints.length) {
      if (actualPoints.length >= 2) {
        if (zeroY !== null) {
          /* Bipolar fill for Abshodeh Bubble around zero line. */
          ctx.save();
          ctx.beginPath();
          ctx.rect(geo.plotL, geo.plotT, geo.plotW, Math.max(0, zeroY - geo.plotT));
          ctx.clip();
          ctx.beginPath();
          ctx.moveTo(xOf(actualPoints[0].t, range, geo), zeroY);
          for (i = 0; i < actualPoints.length; i++) {
            ctx.lineTo(xOf(actualPoints[i].t, range, geo), yOf(actualPoints[i].v, bounds, geo));
          }
          ctx.lineTo(xOf(actualPoints[actualPoints.length - 1].t, range, geo), zeroY);
          ctx.closePath();
          var gPos = ctx.createLinearGradient(0, geo.plotT, 0, zeroY);
          gPos.addColorStop(0, "rgba(16, 185, 129, 0.32)");
          gPos.addColorStop(1, "rgba(16, 185, 129, 0.03)");
          ctx.fillStyle = gPos;
          ctx.fill();
          ctx.restore();

          ctx.save();
          ctx.beginPath();
          ctx.rect(geo.plotL, zeroY, geo.plotW, Math.max(0, geo.plotB - zeroY));
          ctx.clip();
          ctx.beginPath();
          ctx.moveTo(xOf(actualPoints[0].t, range, geo), zeroY);
          for (i = 0; i < actualPoints.length; i++) {
            ctx.lineTo(xOf(actualPoints[i].t, range, geo), yOf(actualPoints[i].v, bounds, geo));
          }
          ctx.lineTo(xOf(actualPoints[actualPoints.length - 1].t, range, geo), zeroY);
          ctx.closePath();
          var gNeg = ctx.createLinearGradient(0, zeroY, 0, geo.plotB);
          gNeg.addColorStop(0, "rgba(244, 63, 94, 0.03)");
          gNeg.addColorStop(1, "rgba(244, 63, 94, 0.32)");
          ctx.fillStyle = gNeg;
          ctx.fill();
          ctx.restore();
        } else {
          ctx.save();
          ctx.beginPath();
          ctx.moveTo(xOf(actualPoints[0].t, range, geo), geo.plotB);
          for (i = 0; i < actualPoints.length; i++) {
            ctx.lineTo(xOf(actualPoints[i].t, range, geo), yOf(actualPoints[i].v, bounds, geo));
          }
          ctx.lineTo(xOf(actualPoints[actualPoints.length - 1].t, range, geo), geo.plotB);
          ctx.closePath();
          var grad = ctx.createLinearGradient(0, geo.plotT, 0, geo.plotB);
          grad.addColorStop(0, theme.fillTop);
          grad.addColorStop(1, theme.fillBot);
          ctx.fillStyle = grad;
          ctx.fill();
          ctx.restore();
        }
      }

      ctx.save();
      ctx.strokeStyle = theme.line;
      ctx.lineWidth = 2.1;
      ctx.lineJoin = "round";
      ctx.lineCap = "round";
      ctx.beginPath();
      for (i = 0; i < actualPoints.length; i++) {
        var ax = xOf(actualPoints[i].t, range, geo);
        var ay = yOf(actualPoints[i].v, bounds, geo);
        if (i === 0) ctx.moveTo(ax, ay); else ctx.lineTo(ax, ay);
      }
      ctx.stroke();
      var liveSpotPt = actualPoints[actualPoints.length - 1];
      var liveSpotX = xOf(liveSpotPt.t, range, geo);
      var liveSpotY = yOf(liveSpotPt.v, bounds, geo);
      ctx.fillStyle = theme.line;
      ctx.strokeStyle = COLORS.bg;
      ctx.lineWidth = 1.6;
      ctx.beginPath();
      ctx.arc(liveSpotX, liveSpotY, 3.6, 0, Math.PI * 2);
      ctx.fill();
      ctx.stroke();
      ctx.restore();
    }

    /* Historical predictions plotted at target_epoch (clean dashed violet, zero dot clutter). */
    if (histPoints.length) {
      ctx.save();
      ctx.strokeStyle = COLORS.pred;
      ctx.lineWidth = 1.45;
      ctx.globalAlpha = 0.85;
      ctx.setLineDash([4, 4]);
      ctx.beginPath();
      for (i = 0; i < histPoints.length; i++) {
        var hpx = xOf(histPoints[i].t, range, geo);
        var hpy = yOf(histPoints[i].v, bounds, geo);
        if (i === 0) ctx.moveTo(hpx, hpy); else ctx.lineTo(hpx, hpy);
      }
      ctx.stroke();
      ctx.restore();
    }

    /* Forward 4-horizon trajectory + highlighted selected horizon + Y-axis pills. */
    var selectedFc = activeForecastPoint(prep, state.horizon);
    if (fcPoints.length) {
      ctx.save();
      ctx.shadowColor = COLORS.glow;
      ctx.shadowBlur = 10;
      ctx.strokeStyle = COLORS.forecast;
      ctx.lineWidth = 2.6;
      ctx.lineJoin = "round";
      ctx.lineCap = "round";
      ctx.beginPath();
      for (i = 0; i < pathPoints.length; i++) {
        var fx = xOf(pathPoints[i].t, range, geo);
        var fy = yOf(pathPoints[i].v, bounds, geo);
        if (i === 0) ctx.moveTo(fx, fy); else ctx.lineTo(fx, fy);
      }
      ctx.stroke();
      ctx.restore();

      for (i = 0; i < fcPoints.length; i++) {
        var nodePt = fcPoints[i];
        var nx = xOf(nodePt.t, range, geo);
        var ny = yOf(nodePt.v, bounds, geo);
        var nodeColor = nodePt.dir === "UP"
          ? COLORS.up
          : (nodePt.dir === "DOWN" ? COLORS.down : COLORS.forecastDot);
        var isSel = selectedFc && nodePt.t === selectedFc.t;
        if (isSel) {
          ctx.save();
          ctx.setLineDash([3, 3]);
          ctx.strokeStyle = "rgba(251, 191, 36, 0.50)";
          ctx.beginPath();
          ctx.moveTo(nx, ny);
          ctx.lineTo(geo.plotR, ny);
          ctx.stroke();
          ctx.restore();

          ctx.save();
          ctx.strokeStyle = COLORS.forecast;
          ctx.lineWidth = 2;
          ctx.beginPath();
          ctx.arc(nx, ny, 7, 0, Math.PI * 2);
          ctx.stroke();
          ctx.restore();
        }
        ctx.save();
        ctx.fillStyle = nodeColor;
        ctx.strokeStyle = COLORS.bg;
        ctx.lineWidth = 1.5;
        ctx.beginPath();
        ctx.arc(nx, ny, isSel ? 4.4 : 3.2, 0, Math.PI * 2);
        ctx.fill();
        ctx.stroke();
        ctx.restore();
      }
    }

    /* Directional markers: sparse in history (>= 46px), all 4 on forward trajectory. */
    if (state.showMarkers) {
      ctx.save();
      ctx.font = "11px Tahoma, sans-serif";
      ctx.textAlign = "center";
      ctx.textBaseline = "alphabetic";
      var markerColor = { UP: COLORS.up, DOWN: COLORS.down, ABSTAIN: COLORS.flat };
      var markerGlyph = { UP: "▲", DOWN: "▼", ABSTAIN: "⏸" };
      var drawMarker = function (mx, pointV, direction) {
        var code = direction === "UP" || direction === "DOWN" ? direction : "ABSTAIN";
        var my = yOf(pointV, bounds, geo);
        var offset = code === "UP" ? -10 : (code === "DOWN" ? 15 : -10);
        ctx.fillStyle = markerColor[code];
        ctx.fillText(markerGlyph[code], mx, my + offset);
      };
      var lastMarkerX = -Infinity;
      for (i = 0; i < histPoints.length; i++) {
        var hm = histPoints[i];
        var hmx = xOf(hm.t, range, geo);
        if (i < histPoints.length - 1 && Math.abs(hmx - lastMarkerX) < 46) continue;
        lastMarkerX = hmx;
        drawMarker(hmx, hm.v, hm.dir);
      }
      for (i = 0; i < fcPoints.length; i++) {
        var fm = fcPoints[i];
        drawMarker(xOf(fm.t, range, geo), fm.v, fm.dir);
      }
      ctx.restore();
    }

    /* TradingView-style Y-axis price pills for Live Spot & Selected Forecast Target. */
    var pillX = geo.plotR + 4;
    var pillW = Math.max(54, width - pillX - 4);
    var spotPillY = null;
    if (actualPoints.length) {
      var lastAct = actualPoints[actualPoints.length - 1];
      spotPillY = Math.max(geo.plotT + 9, Math.min(geo.plotB - 9, yOf(lastAct.v, bounds, geo)));
      drawAxisPill(ctx, pillX, spotPillY, pillW, fmtCompact(panel, lastAct.v, false), theme.line, COLORS.pillInk);
    }
    if (selectedFc) {
      var fcPillY = Math.max(geo.plotT + 9, Math.min(geo.plotB - 9, yOf(selectedFc.v, bounds, geo)));
      if (spotPillY !== null && Math.abs(fcPillY - spotPillY) < 18) {
        fcPillY = fcPillY >= spotPillY
          ? Math.min(geo.plotB - 9, spotPillY + 18)
          : Math.max(geo.plotT + 9, spotPillY - 18);
      }
      drawAxisPill(ctx, pillX, fcPillY, pillW, fmtCompact(panel, selectedFc.v, false), "#f59e0b", COLORS.pillInk);
    }

    /* Synchronized crosshair (no overlapping floating box — details live in bottom inspector). */
    var hoverEpoch = numeric(state.hoverEpoch);
    if (hoverEpoch !== null && hoverEpoch >= range.min && hoverEpoch <= range.max) {
      var crossX = xOf(hoverEpoch, range, geo);
      ctx.save();
      ctx.setLineDash([4, 4]);
      ctx.strokeStyle = COLORS.crosshair;
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(crossX, geo.plotT);
      ctx.lineTo(crossX, geo.plotB);
      ctx.stroke();
      ctx.restore();
      var inFcZone = nowEpoch !== null && hoverEpoch > nowEpoch && fcPoints.length;
      var snapTarget = inFcZone
        ? nearestByT(fcPoints, hoverEpoch)
        : nearestByT(actualPoints, hoverEpoch);
      if (snapTarget) {
        var stX = xOf(snapTarget.t, range, geo);
        var stY = yOf(snapTarget.v, bounds, geo);
        var stColor = inFcZone ? COLORS.forecast : theme.line;
        if (spec.key === state.hoverPanelKey) {
          ctx.save();
          ctx.setLineDash([3, 4]);
          ctx.strokeStyle = "rgba(148, 163, 184, 0.45)";
          ctx.lineWidth = 1;
          ctx.beginPath();
          ctx.moveTo(geo.plotL, stY);
          ctx.lineTo(geo.plotR, stY);
          ctx.stroke();
          ctx.restore();
        }
        ctx.save();
        ctx.fillStyle = stColor;
        ctx.globalAlpha = 0.24;
        ctx.beginPath();
        ctx.arc(stX, stY, 8.5, 0, Math.PI * 2);
        ctx.fill();
        ctx.restore();

        ctx.save();
        ctx.fillStyle = stColor;
        ctx.strokeStyle = COLORS.bg;
        ctx.lineWidth = 1.6;
        ctx.beginPath();
        ctx.arc(stX, stY, 4.0, 0, Math.PI * 2);
        ctx.fill();
        ctx.stroke();
        ctx.restore();

        if (spec.key === state.hoverPanelKey) {
          var hPillY = Math.max(geo.plotT + 9, Math.min(geo.plotB - 9, stY));
          drawAxisPill(
            ctx, pillX, hPillY, pillW,
            fmtCompact(panel, snapTarget.v, false),
            inFcZone ? "#f59e0b" : "#0ea5e9",
            COLORS.pillInk, "#f8fafc", 18
          );
        }
      }
      if (isBottom) {
        var hoverTimeText = fmtShamsiDateTime(hoverEpoch);
        ctx.save();
        ctx.font = "bold 10.5px Vazirmatn, Tahoma, sans-serif";
        var lblW = Math.max(96, Math.ceil(ctx.measureText(hoverTimeText).width) + 20);
        ctx.restore();
        var pillLeft = Math.max(geo.plotL + 2, Math.min(geo.plotR - lblW - 2, crossX - lblW / 2));
        drawAxisPill(ctx, pillLeft, geo.plotB + 18, lblW, hoverTimeText, "#0f172a", "#f8fafc", "#38bdf8", 20);
      }
    }
  }

  function renderPlaceholder(message) {
    PANELS.forEach(function (spec) {
      var canvas = document.getElementById(spec.canvasId);
      if (!canvas) return;
      var prepared = prepareCanvas(canvas);
      if (!prepared) return;
      prepared.ctx.clearRect(0, 0, prepared.width, prepared.height);
      prepared.ctx.fillStyle = COLORS.bg;
      prepared.ctx.fillRect(0, 0, prepared.width, prepared.height);
      prepared.ctx.fillStyle = COLORS.muted;
      prepared.ctx.font = "12px Tahoma, sans-serif";
      prepared.ctx.textAlign = "center";
      prepared.ctx.textBaseline = "middle";
      prepared.ctx.fillText(message, prepared.width / 2, prepared.height / 2);
    });
  }

  function renderAll() {
    var charts = state.charts;
    if (!charts || !charts.panels || typeof charts.panels !== "object") {
      renderPlaceholder("در حال بارگذاری نمودارهای V3.3…");
      updateHuds();
      return;
    }
    var range = resolveRange(charts);
    state.range = range;
    if (!range) {
      renderPlaceholder("بازهٔ زمانی در دسترس نیست");
      updateHuds();
      return;
    }
    PANELS.forEach(function (spec) {
      var canvas = document.getElementById(spec.canvasId);
      if (!canvas) return;
      var panel = charts.panels[spec.key] || null;
      drawPanel(panel, spec, canvas, range);
    });
    updateHuds();
  }

  function requestRender() {
    if (state.rafPending) return;
    state.rafPending = true;
    var raf = window.requestAnimationFrame || function (callback) {
      return window.setTimeout(callback, 16);
    };
    raf(function () {
      state.rafPending = false;
      renderAll();
    });
  }


  function setHud(key, field, text) {
    var root = document.querySelector('[data-v33-quad-hud="' + key + '"]');
    if (!root) return;
    var node = root.querySelector('[data-v33-hud="' + field + '"]');
    if (node) node.textContent = text;
  }

  function setInsp(field, text, cls) {
    var root = document.getElementById("v33-quad-inspector");
    if (!root) return;
    var node = root.querySelector('[data-v33-insp="' + field + '"]');
    if (!node) return;
    node.textContent = text;
    if (cls !== undefined) node.className = cls;
  }

  function updateHuds() {
    var charts = state.charts;
    var hoverEpoch = numeric(state.hoverEpoch);
    var hovering = hoverEpoch !== null;
    var nowEpAll = state.range && numeric(state.range.now);
    var inFcAll = hovering && nowEpAll !== null && hoverEpoch > nowEpAll;
    var inspVals = { herat_usd: "—", xau_ounce: "—", abshodeh_bubble: "—", master_price: "—" };
    var inspDetail = "—";
    var inspFcTime = null;
    var inspFcHorizon = null;

    var inspRoot = document.getElementById("v33-quad-inspector");
    if (inspRoot) inspRoot.classList.toggle("is-active", hovering);

    PANELS.forEach(function (spec) {
      var card = document.querySelector('[data-v33-quad-card="' + spec.key + '"]');
      if (card) card.classList.toggle("is-hovered", hovering && spec.key === state.hoverPanelKey);
      var panel = charts && charts.panels && charts.panels[spec.key]
        ? charts.panels[spec.key]
        : null;
      var badge = document.querySelector('[data-v33-quad-badge="' + spec.key + '"]');
      if (!panel) {
        if (badge) {
          badge.textContent = "داده‌ای نیست";
          badge.className = "v33-quad-badge";
        }
        setHud(spec.key, "actual", "—");
        setHud(spec.key, "pred", "—");
        setHud(spec.key, "err", "—");
        setHud(spec.key, "hit", "—");
        return;
      }
      var metrics = panel.metrics && typeof panel.metrics === "object"
        ? panel.metrics
        : {};
      var direction = metrics.latest_dir;
      if (spec.key === "xau_ounce" && metrics.is_weekend_closed) {
        if (badge) {
          badge.textContent = "تعطیل آخر هفته";
          badge.className = "v33-quad-badge is-closed";
        }
      } else if (direction === "UP") {
        if (badge) {
          badge.textContent = "صعودی ↑";
          badge.className = "v33-quad-badge is-up";
        }
      } else if (direction === "DOWN") {
        if (badge) {
          badge.textContent = "نزولی ↓";
          badge.className = "v33-quad-badge is-down";
        }
      } else if (direction === "ABSTAIN") {
        if (badge) {
          badge.textContent = "صبر ⏸";
          badge.className = "v33-quad-badge is-abstain";
        }
      } else if (badge) {
        badge.textContent = "در انتظار داده";
        badge.className = "v33-quad-badge";
      }
      var prep = getPreparedPanel(panel, state.showBand);
      var actualValue = numeric(metrics.latest_actual);
      var predValue = numeric(metrics.latest_pred);
      var errValue = numeric(metrics.mae_unit);
      var hitValue = numeric(metrics.dir_hit_rate);
      if (actualValue === null && prep) actualValue = prep.latestActual;
      var selFc = activeForecastPoint(prep, state.horizon);
      if (selFc) predValue = selFc.v;
      else if (predValue === null && prep) predValue = prep.latestPred;
      var horizonLabel = horizonShortFa(state.horizon);
      var bandText = selFc && selFc.q10 !== null && selFc.q90 !== null
        ? fmtCompact(panel, selFc.q10, false) + " تا " + fmtCompact(panel, selFc.q90, false)
        : "—";
      var deltaValue = actualValue !== null && predValue !== null ? (predValue - actualValue) : null;
      var inspShowVal = actualValue;
      if (hovering && prep) {
        var nowEp = state.range && numeric(state.range.now);
        if (nowEp !== null && hoverEpoch > nowEp && prep.fcPoints.length) {
          var hFc = nearestByT(prep.fcPoints, hoverEpoch);
          if (hFc) {
            predValue = hFc.v;
            inspShowVal = hFc.v;
            inspFcTime = hFc.t;
            inspFcHorizon = hFc.h_min;
            horizonLabel = "+" + horizonShortFa(hFc.h_min);
            deltaValue = actualValue !== null ? (predValue - actualValue) : null;
            bandText = hFc.q10 !== null && hFc.q90 !== null
              ? fmtCompact(panel, hFc.q10, false) + " تا " + fmtCompact(panel, hFc.q90, false)
              : "—";
            if (spec.key === "master_price") {
              inspDetail = "هدف +" + horizonShortFa(hFc.h_min) + ": " + fmtValue(panel, hFc.v, false)
                + (deltaValue !== null ? " (" + fmtCompact(panel, deltaValue, true) + ")" : "")
                + " · بازه ۸۰٪: " + bandText + " · " + dirFaLabel(hFc.dir);
            }
          }
        } else {
          var nearestActual = nearestByT(prep.actualPoints, hoverEpoch);
          var nearestPred = nearestByT(prep.predPoints, hoverEpoch);
          if (nearestActual) {
            actualValue = nearestActual.v;
            inspShowVal = nearestActual.v;
          }
          if (nearestPred) predValue = nearestPred.pred;
          if (actualValue !== null && predValue !== null) {
            errValue = actualValue - predValue;
            deltaValue = predValue - actualValue;
          }
          if (spec.key === "master_price") {
            inspDetail = "پیش‌بینی: " + fmtValue(panel, predValue, false)
              + (errValue !== null ? " · خطا: " + fmtValue(panel, errValue, true) : "");
          }
        }
      } else if (spec.key === "master_price") {
        inspDetail = "هدف " + horizonLabel + ": " + fmtValue(panel, predValue, false)
          + (deltaValue !== null ? " (" + fmtCompact(panel, deltaValue, true) + ")" : "")
          + (bandText !== "—" ? " · بازه ۸۰٪: " + bandText : "");
      }
      inspVals[spec.key] = fmtValue(panel, inspShowVal, false);
      setHud(spec.key, "horizon", horizonLabel);
      setHud(spec.key, "actual", fmtValue(panel, actualValue, false));
      setHud(spec.key, "pred", fmtValue(panel, predValue, false));
      var deltaNode = document.querySelector('[data-v33-quad-hud="' + spec.key + '"] [data-v33-hud="delta"]');
      if (deltaNode) {
        if (deltaValue === null) {
          deltaNode.textContent = "";
          deltaNode.className = "v33-quad-delta is-flat";
        } else {
          deltaNode.textContent = fmtCompact(panel, deltaValue, true);
          deltaNode.className = "v33-quad-delta " + (deltaValue > 0 ? "is-pos" : (deltaValue < 0 ? "is-neg" : "is-flat"));
        }
      }
      setHud(spec.key, "band", bandText);
      setHud(spec.key, "err", errValue === null
        ? "—"
        : fmtValue(panel, errValue, hovering));
      setHud(spec.key, "hit", hitValue === null ? "—" : faPercent(hitValue));
    });

    if (inFcAll && inspFcTime !== null) {
      setInsp("time", "🕒 +" + horizonShortFa(inspFcHorizon) + " · " + fmtShamsiFull(inspFcTime));
      setInsp("mode", "مسیر پیش‌بینی آینده", "v33-insp-mode is-fc");
    } else if (hovering) {
      setInsp("time", "🕒 " + fmtShamsiFull(hoverEpoch));
      setInsp("mode", "بازبینی تاریخچه", "v33-insp-mode is-hist");
    } else if (nowEpAll !== null) {
      setInsp("time", "🕒 " + fmtShamsiFull(nowEpAll));
      setInsp("mode", "نمای زنده", "v33-insp-mode");
    } else {
      setInsp("time", "🕒 آخرین داده");
      setInsp("mode", "نمای زنده", "v33-insp-mode");
    }
    setInsp("herat", inspVals.herat_usd);
    setInsp("xau", inspVals.xau_ounce);
    setInsp("bubble", inspVals.abshodeh_bubble);
    setInsp("master", inspVals.master_price);
    setInsp("detail", inspDetail);
  }


  function syncToolbar() {
    var sec = sectionEl();
    if (!sec) return;
    var setGroup = function (attribute, activeValue) {
      var nodes = sec.querySelectorAll("[" + attribute + "]");
      for (var i = 0; i < nodes.length; i++) {
        var node = nodes[i];
        var active = node.getAttribute(attribute) === activeValue;
        node.classList.toggle("is-active", active);
        node.setAttribute("aria-pressed", active ? "true" : "false");
      }
    };
    setGroup("data-v33-quad-horizon", state.horizon);
    setGroup("data-v33-quad-hours", String(state.hours));
    setGroup("data-v33-quad-bubble-unit", state.bubbleUnit);
    var bandToggle = document.getElementById("v33-quad-ci-toggle");
    if (bandToggle) bandToggle.checked = !!state.showBand;
    var dirToggle = document.getElementById("v33-quad-dir-toggle");
    if (dirToggle) dirToggle.checked = !!state.showMarkers;
  }

  function readConfig(sec) {
    var horizon = sec.getAttribute("data-v33-quad-horizon");
    if (["30m", "60m", "120m", "240m"].indexOf(horizon) !== -1) {
      state.horizon = horizon;
    }
    var hours = parseInt(sec.getAttribute("data-v33-quad-hours") || "", 10);
    if (isFinite(hours) && hours > 0) state.hours = hours;
    var unit = sec.getAttribute("data-v33-quad-bubble-unit");
    if (unit === "toman" || unit === "bps") state.bubbleUnit = unit;
  }

  function setStatus(text) {
    var node = document.getElementById("v33-quad-status");
    if (node) node.textContent = text;
  }

  function updateLastUpdated() {
    var nowEpoch = Math.floor(Date.now() / 1000);
    setStatus(
      "به‌روزرسانی خودکار ۶۰ ثانیه‌ای · آخرین دریافت: " + fmtTime(nowEpoch, false)
    );
  }

  function buildUrl(sec) {
    var base = sec.getAttribute("data-v33-quad-data-path") || "/bubble-shadow/data.json";
    return base
      + "?horizon=" + encodeURIComponent(state.horizon)
      + "&hours=" + encodeURIComponent(String(state.hours))
      + "&bubble_unit=" + encodeURIComponent(state.bubbleUnit);
  }

  function cacheKey(horizon, hours, unit) {
    return String(horizon) + "|" + String(hours) + "|" + String(unit);
  }

  function findLargerCachedEntry(horizon, targetHours, unit) {
    var best = null;
    var bestHours = Infinity;
    var nowMs = Date.now();
    Object.keys(state.cache).forEach(function (k) {
      var entry = state.cache[k];
      if (!entry || nowMs - entry.ts >= CACHE_TTL_MS) return;
      if (entry.horizon !== horizon || entry.bubbleUnit !== unit) return;
      if (entry.hours > targetHours && entry.hours < bestHours) {
        bestHours = entry.hours;
        best = entry;
      }
    });
    return best;
  }

  function sliceWindowCharts(charts, targetHours) {
    if (!charts || !charts.panels || typeof charts.panels !== "object") return null;
    var shared = charts.shared_time_range || {};
    var nowEpoch = numeric(shared.now_epoch);
    if (nowEpoch === null) nowEpoch = numeric(charts.anchor_epoch);
    if (nowEpoch === null) return null;
    var minEpoch = nowEpoch - targetHours * 3600;
    var maxEpoch = numeric(shared.max_epoch);
    if (maxEpoch === null || maxEpoch <= nowEpoch) maxEpoch = nowEpoch + 14400;
    var nextPanels = {};
    Object.keys(charts.panels).forEach(function (key) {
      var src = charts.panels[key];
      if (!src || typeof src !== "object") {
        nextPanels[key] = src;
        return;
      }
      var nextActual = [];
      var sActual = Array.isArray(src.actual_series) ? src.actual_series : [];
      var i;
      for (i = 0; i < sActual.length; i++) {
        var ap = sActual[i];
        var at = ap ? numeric(ap.t) : null;
        if (at !== null && at >= minEpoch && at <= nowEpoch) nextActual.push(ap);
      }
      var nextHist = [];
      var sHist = Array.isArray(src.predicted_history) ? src.predicted_history : [];
      for (i = 0; i < sHist.length; i++) {
        var hp = sHist[i];
        var ht = hp ? numeric(hp.t) : null;
        if (ht !== null && ht >= minEpoch) nextHist.push(hp);
      }
      var nextBands = [];
      var sBands = Array.isArray(src.weekend_bands) ? src.weekend_bands : [];
      for (i = 0; i < sBands.length; i++) {
        var b = sBands[i] || {};
        var bs = numeric(b.start !== undefined ? b.start : b.start_epoch);
        var be = numeric(b.end !== undefined ? b.end : b.end_epoch);
        if (bs !== null && be !== null && be > minEpoch && bs < maxEpoch) {
          nextBands.push({
            start: Math.max(bs, minEpoch),
            end: Math.min(be, maxEpoch),
            start_epoch: Math.max(bs, minEpoch),
            end_epoch: Math.min(be, maxEpoch),
            label_fa: b.label_fa
          });
        }
      }
      nextPanels[key] = {
        key: src.key,
        title_fa: src.title_fa,
        subtitle_fa: src.subtitle_fa,
        unit: src.unit,
        is_pure_bubble: src.is_pure_bubble,
        zero_line: src.zero_line,
        weekend_bands: nextBands,
        actual_series: nextActual,
        predicted_history: nextHist,
        forward_forecast: src.forward_forecast,
        metrics: src.metrics
      };
    });
    return {
      schema_version: charts.schema_version,
      available: charts.available,
      anchor_epoch: charts.anchor_epoch,
      selected: {
        horizon: state.horizon,
        horizon_min: charts.selected ? charts.selected.horizon_min : null,
        hours: targetHours,
        bubble_unit: state.bubbleUnit
      },
      shared_time_range: {
        min_epoch: minEpoch,
        now_epoch: nowEpoch,
        max_epoch: maxEpoch
      },
      panels: nextPanels
    };
  }

  function load(options) {
    var sec = sectionEl();
    if (!sec) return;
    var force = !!(options && options.force);
    var reqHorizon = state.horizon;
    var reqHours = state.hours;
    var reqUnit = state.bubbleUnit;
    var reqKey = cacheKey(reqHorizon, reqHours, reqUnit);
    if (force) {
      state.cache = {};
    } else {
      var hit = state.cache[reqKey];
      if (hit && Date.now() - hit.ts < CACHE_TTL_MS && hit.charts) {
        if (state.abortController) {
          try { state.abortController.abort(); } catch (_error) {}
          state.abortController = null;
        }
        state.requestSeq += 1;
        state.loading = false;
        state.charts = hit.charts;
        syncToolbar();
        setStatus("به‌روزرسانی خودکار ۶۰ ثانیه‌ای · از حافظهٔ سریع");
        renderAll();
        return;
      }
      var larger = findLargerCachedEntry(reqHorizon, reqHours, reqUnit);
      if (larger && larger.charts) {
        var sliced = sliceWindowCharts(larger.charts, reqHours);
        if (sliced) {
          state.charts = sliced;
          renderAll();
        }
      }
    }
    if (typeof window.fetch !== "function") return;
    if (state.abortController) {
      try { state.abortController.abort(); } catch (_error) {}
      state.abortController = null;
    }
    var controller = typeof window.AbortController === "function"
      ? new window.AbortController()
      : null;
    state.abortController = controller;
    var reqSeq = ++state.requestSeq;
    state.loading = true;
    setStatus("در حال بارگذاری…");
    var fetchOpts = { cache: "no-store", credentials: "same-origin" };
    if (controller) fetchOpts.signal = controller.signal;
    window.fetch(buildUrl(sec), fetchOpts)
      .then(function (response) {
        return response && response.ok ? response.json() : null;
      })
      .then(function (doc) {
        if (reqSeq !== state.requestSeq) return;
        state.loading = false;
        if (state.abortController === controller) state.abortController = null;
        if (doc && typeof doc === "object") {
          var charts = doc.v33_quad_charts && typeof doc.v33_quad_charts === "object"
            ? doc.v33_quad_charts
            : doc;
          if (charts && charts.panels && typeof charts.panels === "object") {
            state.cache[reqKey] = {
              ts: Date.now(),
              horizon: reqHorizon,
              hours: reqHours,
              bubbleUnit: reqUnit,
              charts: charts
            };
            state.charts = charts;
            var vBadge = document.getElementById("v33-quad-version-badge");
            if (vBadge && charts.engine_version) {
              vBadge.textContent = "موتور فعال: V" + String(charts.engine_version);
            }
            syncToolbar();
            updateLastUpdated();
            renderAll();
            return;
          }
        }
        setStatus("دادهٔ نمودارهای V3.3 در دسترس نیست");
        renderAll();
      })
      .catch(function (err) {
        if (reqSeq !== state.requestSeq || (err && err.name === "AbortError")) return;
        state.loading = false;
        if (state.abortController === controller) state.abortController = null;
        setStatus("خطا در دریافت نمودارهای V3.3");
      });
  }


  function isActuallyVisible(element) {
    if (!element) return false;
    var node = element;
    while (node && node.nodeType === 1) {
      if (node.hidden) return false;
      if (node.style && node.style.display === "none") return false;
      node = node.parentElement;
    }
    if (typeof window.getComputedStyle === "function") {
      try {
        var computed = window.getComputedStyle(element);
        if (computed && (computed.display === "none" || computed.visibility === "hidden")) {
          return false;
        }
      } catch (_error) {}
    }
    return true;
  }

  function nativeFullscreenEl() {
    return document.fullscreenElement || document.webkitFullscreenElement || null;
  }

  function isFullscreen(sec) {
    if (!sec) return false;
    return nativeFullscreenEl() === sec || sec.classList.contains("is-v33-fullscreen");
  }

  function syncFullscreenUi(sec) {
    var active = isFullscreen(sec);
    if (sec) sec.classList.toggle("is-v33-fullscreen", active);
    if (document.body) document.body.classList.toggle("v33-quad-fs-open", active);
    var btn = document.getElementById("v33-quad-fullscreen-btn");
    if (btn) {
      btn.textContent = active ? "خروج از تمام‌صفحه ✕" : "تمام‌صفحه ⛶";
      btn.setAttribute("aria-pressed", active ? "true" : "false");
      btn.classList.toggle("is-active", active);
    }
  }

  function toggleFullscreen(sec) {
    if (!sec) return;
    var active = isFullscreen(sec);
    if (active) {
      sec.classList.remove("is-v33-fullscreen");
      if (document.body) document.body.classList.remove("v33-quad-fs-open");
      try {
        if (nativeFullscreenEl() === sec) {
          var exitFn = document.exitFullscreen || document.webkitExitFullscreen;
          if (typeof exitFn === "function") {
            var exitRes = exitFn.call(document);
            if (exitRes && typeof exitRes.catch === "function") {
              exitRes.catch(function () {});
            }
          }
        }
      } catch (_error) {}
    } else {
      sec.classList.add("is-v33-fullscreen");
      if (document.body) document.body.classList.add("v33-quad-fs-open");
      try {
        var reqFn = sec.requestFullscreen || sec.webkitRequestFullscreen;
        if (typeof reqFn === "function") {
          var reqRes = reqFn.call(sec);
          if (reqRes && typeof reqRes.catch === "function") {
            reqRes.catch(function () {});
          }
        }
      } catch (_error) {}
    }
    syncFullscreenUi(sec);
    requestRender();
    window.setTimeout(requestRender, 60);
  }

  function bindSection(sec) {
    if (sec.__v33QuadSectionBound) return;
    sec.__v33QuadSectionBound = true;
    syncFullscreenUi(sec);
    sec.addEventListener("click", function (event) {
      var target = event.target instanceof Element ? event.target : null;
      if (!target) return;
      if (target.closest("#v33-quad-fullscreen-btn")) {
        toggleFullscreen(sec);
        return;
      }
      var horizonBtn = target.closest("button[data-v33-quad-horizon]");
      if (horizonBtn) {
        var nextHorizon = horizonBtn.getAttribute("data-v33-quad-horizon");
        if (nextHorizon && nextHorizon !== state.horizon) {
          state.horizon = nextHorizon;
          syncToolbar();
          load();
        }
        return;
      }
      var hoursBtn = target.closest("button[data-v33-quad-hours]");
      if (hoursBtn) {
        var nextHours = parseInt(hoursBtn.getAttribute("data-v33-quad-hours") || "", 10);
        if (isFinite(nextHours) && nextHours !== state.hours) {
          state.hours = nextHours;
          syncToolbar();
          load();
        }
        return;
      }
      var unitBtn = target.closest("button[data-v33-quad-bubble-unit]");
      if (unitBtn) {
        var nextUnit = unitBtn.getAttribute("data-v33-quad-bubble-unit");
        if ((nextUnit === "toman" || nextUnit === "bps") && nextUnit !== state.bubbleUnit) {
          state.bubbleUnit = nextUnit;
          syncToolbar();
          load();
        }
        return;
      }
      if (target.closest("#v33-quad-refresh-btn")) {
        load({ force: true });
      }
    });
    var bandToggle = document.getElementById("v33-quad-ci-toggle");
    if (bandToggle) {
      bandToggle.addEventListener("change", function () {
        state.showBand = !!bandToggle.checked;
        renderAll();
      });
    }
    var dirToggle = document.getElementById("v33-quad-dir-toggle");
    if (dirToggle) {
      dirToggle.addEventListener("change", function () {
        state.showMarkers = !!dirToggle.checked;
        renderAll();
      });
    }
  }


  function bindCanvasEvents() {
    PANELS.forEach(function (spec) {
      var canvas = document.getElementById(spec.canvasId);
      if (!canvas || state.canvasBound[spec.key]) return;
      state.canvasBound[spec.key] = true;
      var moveFromClientX = function (clientX) {
        var range = state.range;
        if (!range || range.max <= range.min) return;
        var rect = canvas.getBoundingClientRect();
        if (!rect || rect.width < 10) return;
        var geo = geometry(rect.width, rect.height, !!spec.isBottom, !!spec.isTop);
        var x = clientX - rect.left;
        var nextEpoch = epochOfX(x, range, geo);
        if (nextEpoch === null) return;
        state.hoverEpoch = nextEpoch;
        state.hoverPanelKey = spec.key;
        var sec = sectionEl();
        if (sec) sec.classList.add("is-crosshair");
        requestRender();
      };
      var clearHover = function () {
        if (state.hoverEpoch === null) return;
        state.hoverEpoch = null;
        state.hoverPanelKey = null;
        var sec = sectionEl();
        if (sec) sec.classList.remove("is-crosshair");
        requestRender();
      };
      if (typeof window.PointerEvent !== "undefined") {
        canvas.addEventListener("pointermove", function (event) {
          moveFromClientX(event.clientX);
        });
        canvas.addEventListener("pointerdown", function (event) {
          moveFromClientX(event.clientX);
        });
        canvas.addEventListener("pointerleave", clearHover);
        canvas.addEventListener("pointercancel", clearHover);
      } else {
        canvas.addEventListener("mousemove", function (event) {
          moveFromClientX(event.clientX);
        });
        canvas.addEventListener("mouseleave", clearHover);
        canvas.addEventListener("touchstart", function (event) {
          if (event.touches && event.touches.length) {
            moveFromClientX(event.touches[0].clientX);
          }
        }, { passive: true });
        canvas.addEventListener("touchmove", function (event) {
          if (event.touches && event.touches.length) {
            moveFromClientX(event.touches[0].clientX);
          }
        }, { passive: true });
        canvas.addEventListener("touchend", clearHover);
      }
    });
  }


  function bindWindow() {
    if (state.windowBound) return;
    state.windowBound = true;
    window.addEventListener("resize", requestRender);
    var onFullscreenChange = function () {
      var sec = sectionEl();
      if (!sec) return;
      if (nativeFullscreenEl() === sec) {
        sec.classList.add("is-v33-fullscreen");
      } else {
        sec.classList.remove("is-v33-fullscreen");
      }
      syncFullscreenUi(sec);
      requestRender();
      window.setTimeout(requestRender, 60);
    };
    document.addEventListener("fullscreenchange", onFullscreenChange);
    document.addEventListener("webkitfullscreenchange", onFullscreenChange);
    document.addEventListener("keydown", function (event) {
      if (event.key !== "Escape") return;
      var sec = sectionEl();
      if (!sec || nativeFullscreenEl()) return;
      if (sec.classList.contains("is-v33-fullscreen")) {
        sec.classList.remove("is-v33-fullscreen");
        syncFullscreenUi(sec);
        requestRender();
      }
    });
    if (typeof window.ResizeObserver === "function") {
      try {
        var grid = document.getElementById(GRID_ID);
        var secNode = sectionEl();
        if (grid || secNode) {
          state.resizeObserver = new window.ResizeObserver(function () {
            requestRender();
          });
          if (grid) state.resizeObserver.observe(grid);
          if (secNode) state.resizeObserver.observe(secNode);
        }
      } catch (_error) {}
    }
    document.addEventListener("click", function (event) {
      var target = event.target instanceof Element ? event.target : null;
      if (!target) return;
      var tab = target.closest('[data-workspace-tab="bubble-shadow"]');
      if (tab) {
        window.setTimeout(function () {
          boot();
          requestRender();
        }, 0);
        return;
      }
      var cta = target.closest(".mg-v33-charts-cta");
      if (!cta) return;
      event.preventDefault();
      var tabEl = document.querySelector('[data-workspace-tab="bubble-shadow"]');
      if (tabEl) {
        if (!tabEl.classList.contains("is-active")) {
          try {
            tabEl.click();
          } catch (_error) {}
        }
      } else {
        var panel = document.getElementById("workspace-panel-bubble-shadow");
        if (panel) panel.hidden = false;
        try {
          if (window.location.hash !== "#bubble-shadow") {
            window.location.hash = "#bubble-shadow";
          }
        } catch (_error) {}
      }
      window.setTimeout(function () {
        boot();
        requestRender();
      }, 0);
    });
    window.addEventListener("hashchange", function () {
      if (window.location.hash !== "#bubble-shadow") return;
      var panel = document.getElementById("workspace-panel-bubble-shadow");
      if (panel) panel.hidden = false;
      window.setTimeout(function () {
        boot();
        requestRender();
      }, 0);
    });
  }


  function boot() {
    var sec = sectionEl();
    if (!sec) return;
    if (state.booted && state.loading) return;
    if (!state.booted) {
      state.booted = true;
      readConfig(sec);
      syncToolbar();
      bindSection(sec);
      bindCanvasEvents();
      bindWindow();
      if (!state.timer) {
        state.timer = window.setInterval(function () {
          if (state.booted && isActuallyVisible(sec)) load({ force: true });
        }, REFRESH_MS);
      }
      requestRender();
    }
    load();
  }

  function maybeBoot() {
    var sec = sectionEl();
    if (!sec) return;
    var autostart = sec.getAttribute("data-v33-quad-autostart") === "1";
    var byHash = window.location.hash === "#bubble-shadow";
    if (autostart || byHash || isActuallyVisible(sec)) {
      boot();
      return;
    }
    bindWindow();
  }

  boot.__v33Boot = true;
  window.__v33QuadChartsBoot = boot;

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", maybeBoot);
  } else {
    maybeBoot();
  }
})();
"""

