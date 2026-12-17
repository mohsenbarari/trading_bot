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

from .contracts import (
    DEFAULT_MASTER_BRAIN_DB,
    DEFAULT_V33_LATEST_JSON,
    TEHRAN_TZ,
)

__all__ = [
    "V33_DASHBOARD_CSS",
    "build_v33_bubble_shadow_json",
    "build_v33_pod_scenarios_json",
    "load_v33_master_snapshot",
    "render_v33_bubble_shadow_panel",
    "render_v33_gold_intelligence_panel",
    "render_v33_pod_scenarios_page",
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


def _tehran_timestamp(snapshot: Mapping[str, Any]) -> str:
    parsed = _parse_utc(snapshot.get("generated_at_utc"))
    if parsed is not None:
        local = parsed.astimezone(TEHRAN_TZ)
        return local.strftime("%Y-%m-%d %H:%M").translate(FA_DIGITS)
    origin_tehran = str(snapshot.get("origin_tehran") or "").strip()
    if origin_tehran:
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
            "tier": head.get("tier"),
            "health": head.get("health"),
            "verdict": {
                horizon_min: _safe_verdict(
                    _horizon_entry(verdicts, horizon_min + "m")
                )
                for horizon_min in ("30", "60", "120", "240")
                if _horizon_entry(verdicts, horizon_min + "m")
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
    if not _snapshot_available(resolved):
        return (
            opening
            + '<div class="bs-banner surface-panel"><div>'
            '<span class="section-kicker">آزمایشگاه حباب · انتقال به مغز مرکزی V3.3</span>'
            f'<h2 id="bs-timeline-heading">{FALLBACK_HEADING_FA}</h2>'
            f'<p>{FALLBACK_BODY_FA}</p>'
            '</div><div class="bs-banner-meta">'
            + pod_link
            + "</div></div></section>"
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
    banner = (
        '<div class="bs-banner surface-panel">'
        "<div>"
        '<span class="section-kicker">آزمایشگاه حباب · مغز مرکزی V3.3 '
        "(۳ میز × ۴ پاد)</span>"
        '<h2 id="bs-timeline-heading">تایم‌لاین زندهٔ مغز مرکزی V3.3 — '
        "تفکیک کامل ۳ میز و پادها</h2>"
        f"<p>{headline}</p>"
        "</div>"
        '<div class="bs-banner-meta">'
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
        f"<style>{V33_POD_PAGE_CSS}</style>"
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
        f'<main id="pod-body">{body_html}</main>'
        "</div>"
        f"{V33_POD_SCENARIOS_SCRIPT}"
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
    latest_json_path: Path | str = DEFAULT_V33_LATEST_JSON,
    master_db_path: Path | str = DEFAULT_MASTER_BRAIN_DB,
) -> dict[str, Any]:
    """Clean JSON payload for ``/bubble-shadow/data.json``."""

    resolved = _resolve_snapshot(snapshot, latest_json_path, master_db_path)
    if not _snapshot_available(resolved):
        return _unavailable_json_payload(
            "دادهٔ تایم‌لاین حباب مغز مرکزی V3.3 در دسترس نیست."
        )
    return _base_json_payload(resolved)


def build_v33_pod_scenarios_json(
    snapshot: Mapping[str, Any] | None = None,
    *,
    home_url: str = "/bubble-shadow",
    latest_json_path: Path | str = DEFAULT_V33_LATEST_JSON,
    master_db_path: Path | str = DEFAULT_MASTER_BRAIN_DB,
) -> dict[str, Any]:
    """Clean JSON payload for ``/pod-scenarios/data.json``."""

    resolved = _resolve_snapshot(snapshot, latest_json_path, master_db_path)
    pod_base = _derive_pod_scenarios_base(home_url)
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
        }
    )
    return payload


V33_DASHBOARD_CSS = """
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

V33_POD_PAGE_CSS = (
    V33_DASHBOARD_CSS
    + """
body { margin:0; background:#0b1329; color:#f8fafc;
  font-family:Vazirmatn,Tahoma,sans-serif; line-height:1.9; }
a { color:#f59e0b; text-decoration:none; }
.pod-shell { width:min(1180px, 95%); margin:24px auto 48px; display:grid; gap:16px; }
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














