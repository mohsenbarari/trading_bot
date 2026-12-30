"""Pure-stdlib read-only V4.1.0 Master Brain dashboard adapter for ``live_server.py``.

Guaranteed zero heavy dependencies (NO numpy/scipy/lightgbm/pandas/torch) so it
imports cleanly under bare ``/usr/bin/python3`` inside ``coin-rate-estimator-dashboard``.
Reads strictly read-only (``?mode=ro`` + URL-quoted resolved path + ``PRAGMA query_only=ON``)
from ``/srv/trading-bot/market-data/v4-brain/`` ONLY — never touches any ``v33-brain`` DB/JSON.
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
import urllib.parse

from .clock_calendar import TEHRAN_TZ, gregorian_to_jalali, tehran_clock_fields, xau_market_state
from .contracts import (
    DESK_DB_FILENAMES,
    ENGINE_VERSION,
    HORIZONS_MINUTES,
    PARITY_FACTOR,
    V4_DATA_DIR,
    V4_MASTER_DB,
    V4_OHLCV_DB,
)
from core.market_intelligence.v33_brain.dashboard_reader import (
    V33_BUBBLE_REFRESH_SCRIPT,
    V33_DASHBOARD_CSS,
    V33_POD_PAGE_CSS,
    V33_POD_SCENARIOS_SCRIPT,
    V33_QUAD_CHARTS_CSS,
    V33_QUAD_CHARTS_JS,
)


def _rebrand(text: str) -> str:
    return (
        text.replace("V3.3", f"V{ENGINE_VERSION}")
        .replace("۳ میز × ۴ پاد", "۵ میز تخصصی (۴ عددی + اخبار)")
    )


V4_DASHBOARD_CSS = V33_DASHBOARD_CSS + "\n.bs-v33-desk-abprice{border-color:rgba(56,189,248,.35)}\n"
V4_QUAD_CHARTS_CSS = V33_QUAD_CHARTS_CSS
V4_QUAD_CHARTS_JS = _rebrand(V33_QUAD_CHARTS_JS)
_V4_BUBBLE_REFRESH_SCRIPT = V33_BUBBLE_REFRESH_SCRIPT
_V4_POD_PAGE_CSS = V33_POD_PAGE_CSS
_V4_POD_SCENARIOS_SCRIPT = V33_POD_SCENARIOS_SCRIPT

__all__ = [
    "V4_DASHBOARD_CSS",
    "V4_QUAD_CHARTS_CSS",
    "V4_QUAD_CHARTS_JS",
    "build_v4_bubble_shadow_json",
    "build_v4_pod_scenarios_json",
    "build_v4_quad_charts_payload",
    "load_v4_master_snapshot",
    "render_v4_bubble_shadow_panel",
    "render_v4_gold_intelligence_panel",
    "render_v4_pod_scenarios_page",
    "render_v4_quad_charts_section",
    "render_v4_workspace_pills",
]

HORIZON_ORDER: tuple[str, ...] = ("30m", "60m", "120m", "240m")
HORIZON_LABELS_FA: dict[str, str] = {
    "30m": "۳۰ دقیقه",
    "60m": "۱ ساعت",
    "120m": "۲ ساعت",
    "240m": "۴ ساعت",
}
DESK_ORDER: tuple[str, ...] = ("HERAT", "XAU", "ABSHODEH", "ABSHODEH_PRICE", "NEWS_EVENTS")
DESK_LABELS_FA: dict[str, str] = {
    "HERAT": "میز ۱ · دلار هرات",
    "XAU": "میز ۲ · اونس جهانی",
    "ABSHODEH": "میز ۳ · حباب آب‌شده",
    "ABSHODEH_PRICE": "میز ۴ · قیمت مستقل آب‌شده",
    "NEWS_EVENTS": "میز ۵ · اخبار و رویدادها",
}
DIRECTION_LABELS_FA: dict[str, str] = {
    "UP": "صعودی ↑",
    "DOWN": "نزولی ↓",
    "ABSTAIN": "خنثی / صبر",
}
DIRECTION_SHORT_FA: dict[str, str] = {
    "UP": "صعودی",
    "DOWN": "نزولی",
    "ABSTAIN": "خنثی",
}
DIRECTION_CLASSES: dict[str, str] = {
    "UP": "mg-dir-up",
    "DOWN": "mg-dir-down",
    "ABSTAIN": "mg-dir-abstain",
}
DEFAULT_LABELS_FA: dict[str, str] = {
    "UP": "صعودی",
    "DOWN": "نزولی",
    "ABSTAIN": "خنثی / صبر",
    "FLAT": "خنثی",
    "weekend_closed": "بازار جهانی طلا تعطیل است",
    "fallback": "هستهٔ فریز‌شده V4.1.0 فعال است",
}
V4_QUAD_PANEL_SPECS: tuple[tuple[str, str, str, str, str], ...] = (
    (
        "herat_usd",
        "v33-chart-herat",
        "پنل ۱ · بالا",
        "۱) میز دلار هرات — نرخ و جهت دلار هرات (تومان)",
        "اسپات دلار هرات و پیش‌بینی عددی V4.1.0",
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
        "فقط حباب خالص (اختلاف آب‌شده با برابری)؛ بدون قیمت ۱۰۰ میلیونی",
    ),
    (
        "master_price",
        "v33-chart-master",
        "پنل ۴ · پایین (نمودار کلی)",
        "۴) نمودار کلی — مغز مرکزی V4.1.0 (قیمت آب‌شده · تومان)",
        "اسپات آب‌شده و پیش‌بینی ترکیبی STRUCTURAL_BLEND با بازه اطمینان ۸۰٪",
    ),
)

_FA_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
_NO_DATA = "—"
_STALE_SEC = 1800.0
_FORWARD_SEC = 14400


def _esc(val: Any, default: str = _NO_DATA) -> str:
    txt = str(val).strip() if val is not None else ""
    return html.escape(txt or default, quote=True)


def _num(val: Any) -> float | None:
    if val is None or isinstance(val, bool) or type(val).__name__ in ("bool", "bool_"):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError, OverflowError):
        return None
    return f if math.isfinite(f) else None


def _fa_num(val: Any, *, decimals: int = 0) -> str:
    f = _num(val)
    if f is None:
        return _NO_DATA
    return f"{f:,.{max(0, int(decimals))}f}".translate(_FA_DIGITS)


def _fa_signed(val: Any, *, decimals: int = 1) -> str:
    f = _num(val)
    if f is None:
        return _NO_DATA
    body = f"{abs(f):,.{max(0, int(decimals))}f}".translate(_FA_DIGITS)
    return ("+" + body) if f > 0 else (("-" + body) if f < 0 else body)


def _fa_pct(val: Any, *, decimals: int = 1) -> str:
    f = _num(val)
    if f is None:
        return _NO_DATA
    p = f * 100.0 if abs(f) <= 1.5 else f
    return _fa_num(p, decimals=decimals) + "٪"


def _map_dir(raw_dir: Any) -> str:
    d = str(raw_dir or "").strip().upper()
    if d == "UP":
        return "UP"
    if d == "DOWN":
        return "DOWN"
    return "ABSTAIN"


def _fmt_tehran_fa(ep: int | float | None) -> str:
    e = _num(ep)
    if e is None or e <= 0:
        return _NO_DATA
    try:
        dt = datetime.fromtimestamp(e, tz=timezone.utc).astimezone(TEHRAN_TZ)
        jy, jm, jd = gregorian_to_jalali(dt.year, dt.month, dt.day)
        return f"{jy:04d}/{jm:02d}/{jd:02d} {dt.hour:02d}:{dt.minute:02d}".translate(_FA_DIGITS)
    except (OSError, OverflowError, ValueError):
        return _NO_DATA


def _fmt_tehran_iso(ep: int | float) -> str:
    try:
        return datetime.fromtimestamp(float(ep), tz=timezone.utc).astimezone(TEHRAN_TZ).strftime("%Y-%m-%d %H:%M:%S")
    except (OSError, OverflowError, ValueError):
        return ""


def _ro_conn(path: Path) -> sqlite3.Connection | None:
    if not path.exists():
        return None
    try:
        qpath = urllib.parse.quote(str(path.resolve()), safe="/:")
        con = sqlite3.connect(f"file:{qpath}?mode=ro", uri=True, timeout=10.0)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA query_only = ON")
        return con
    except sqlite3.Error:
        return None


def _read_json_safe(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        obj = json.loads(
            path.read_text(encoding="utf-8"),
            parse_constant=lambda _t: (_ for _ in ()).throw(ValueError("non_finite")),
        )
        return dict(obj) if isinstance(obj, Mapping) else {}
    except Exception:
        return {}


def _bubble_toman_from_bps(bubble_bps: float | None, abshodeh_spot: float | None) -> tuple[float | None, float | None]:
    if bubble_bps is None or abshodeh_spot is None or abshodeh_spot <= 0:
        return None, None
    ratio = math.exp(bubble_bps / 10_000.0)
    parity = abshodeh_spot / ratio if ratio > 0 else None
    if parity is None:
        return None, None
    return abshodeh_spot - parity, parity


def _load_bundle_meta(data_dir: Path) -> dict[str, Any]:
    return _read_json_safe(data_dir / "models" / "v4_bundle_meta.json")


def _load_scorecard(master_db: Path, bundle_meta: Mapping[str, Any]) -> dict[str, Any]:
    n_settled = 0
    n_dir_eval = 0
    dir_hits = 0
    mae_sum = 0.0
    n_pending = 0
    by_horizon: dict[str, dict[str, Any]] = {}
    con = _ro_conn(master_db)
    if con is not None:
        try:
            row_p = con.execute(
                "SELECT COUNT(*) FROM master_signals_ledger WHERE outcome_status = 'PENDING'"
            ).fetchone()
            n_pending = int(row_p[0] or 0) if row_p else 0
            rows = con.execute(
                """
                SELECT horizon_min, abs_error_bps, direction_hit
                FROM master_signals_ledger
                WHERE outcome_status = 'SETTLED'
                """
            ).fetchall()
            h_acc: dict[str, dict[str, float]] = {}
            for r in rows:
                n_settled += 1
                hk = str(int(r["horizon_min"]))
                slot = h_acc.setdefault(hk, {"n": 0, "nd": 0, "dh": 0, "mae": 0.0})
                slot["n"] += 1
                err = _num(r["abs_error_bps"])
                if err is not None:
                    mae_sum += err
                    slot["mae"] += err
                dh = r["direction_hit"]
                if dh is not None:
                    n_dir_eval += 1
                    dir_hits += int(dh)
                    slot["nd"] += 1
                    slot["dh"] += int(dh)
            for hk, s in h_acc.items():
                by_horizon[hk] = {
                    "n_settled": int(s["n"]),
                    "n_dir_eval": int(s["nd"]),
                    "dir_hit_rate": (s["dh"] / s["nd"]) if s["nd"] > 0 else None,
                    "mae_bps": (s["mae"] / s["n"]) if s["n"] > 0 else None,
                }
        except sqlite3.Error:
            pass
        finally:
            con.close()

    oos_map = bundle_meta.get("oos_metrics") if isinstance(bundle_meta.get("oos_metrics"), Mapping) else {}
    h60_oos = oos_map.get("60") if isinstance(oos_map.get("60"), Mapping) else {}
    return {
        "n_settled": n_settled,
        "settled_count": n_settled,
        "n_pending": n_pending,
        "n_dir_eval": n_dir_eval,
        "dir_hit_rate_recent": (dir_hits / n_dir_eval) if n_dir_eval > 0 else None,
        "mae_bps_recent": (mae_sum / n_settled) if n_settled > 0 else None,
        "by_horizon": by_horizon,
        "oos_h60_ic": _num(h60_oos.get("spearman_ic")),
        "oos_h60_hi_conv_da": _num(h60_oos.get("hi_conv_da")),
        "oos_h60_cov80": _num(h60_oos.get("band_coverage_80")),
        "oos_metrics": dict(oos_map) if oos_map else {},
    }


def _load_desk_snapshot(data_dir: Path, desk_key: str, origin_hint: int | None) -> dict[str, Any] | None:
    db_name = DESK_DB_FILENAMES.get(desk_key)
    if not db_name:
        return None
    con = _ro_conn(data_dir / db_name)
    if con is None:
        return None
    try:
        ms_row = con.execute(
            "SELECT * FROM market_state_grid ORDER BY origin_epoch DESC LIMIT 1"
        ).fetchone()
        if ms_row is None:
            return None
        latest_ep = int(ms_row["origin_epoch"])
        heads = con.execute(
            "SELECT * FROM desk_head_ledger WHERE origin_epoch = ? ORDER BY horizon_min ASC",
            (latest_ep,),
        ).fetchall()
        pods_rows = con.execute(
            "SELECT * FROM pod_signals_ledger WHERE origin_epoch = ? ORDER BY pod_id ASC, horizon_min ASC",
            (latest_ep,),
        ).fetchall()
        verdicts: dict[str, Any] = {}
        weights_seen: dict[str, float] = {}
        for hr in heads:
            hk = f"{int(hr['horizon_min'])}m"
            verdicts[hk] = {
                "origin_epoch": latest_ep,
                "horizon_min": int(hr["horizon_min"]),
                "model_name": str(hr["head_id"]),
                "direction": _map_dir(hr["pred_direction"]),
                "pred_bps": _num(hr["pred_return_bps"]),
                "pred_return_bps": _num(hr["pred_return_bps"]),
                "q10_bps": _num(hr["q10_bps"]),
                "q90_bps": _num(hr["q90_bps"]),
                "confidence": _num(hr["pred_prob"]),
                "pred_value": _num(hr["pred_value"]),
                "origin_value": _num(hr["origin_value"]),
            }
            if hk == "60m":
                try:
                    wobj = json.loads(hr["weights_json"] or "{}")
                    if isinstance(wobj, Mapping):
                        weights_seen = {str(k): float(v) for k, v in wobj.items() if _num(v) is not None}
                except Exception:
                    pass
        pods: dict[str, Any] = {}
        for pr in pods_rows:
            pid = str(pr["pod_id"])
            slot = pods.setdefault(
                pid,
                {
                    "pod_key": pid,
                    "label_fa": pid,
                    "health": "OK",
                    "horizons": {},
                },
            )
            hk = f"{int(pr['horizon_min'])}m"
            slot["horizons"][hk] = {
                "origin_epoch": latest_ep,
                "horizon_min": int(pr["horizon_min"]),
                "model_name": pid,
                "direction": _map_dir(pr["pred_direction"]),
                "pred_bps": _num(pr["pred_return_bps"]),
                "q10_bps": _num(pr["q10_bps"]),
                "q90_bps": _num(pr["q90_bps"]),
                "confidence": _num(pr["pred_prob"]),
            }
        return {
            "desk_key": desk_key,
            "label_fa": DESK_LABELS_FA.get(desk_key, desk_key),
            "origin_epoch": latest_ep,
            "spot_price": _num(ms_row["spot_value"]),
            "is_weekend_closed": (desk_key == "XAU" and not bool(ms_row["is_open"])),
            "split_tag": str(ms_row["session"] or ""),
            "weights": weights_seen,
            "desk_head": {
                "used_llm": False,
                "tier": "CONVEX_NONNEG",
                "health": "OK" if bool(ms_row["is_open"]) else "CLOSED",
                "reason_fa": f"فاز: {ms_row['session']}" if ms_row["session"] else "",
                "verdict": verdicts,
                "combo_b": {},
            },
            "pods": pods,
            "pod_health": {k: "OK" for k in pods},
            "meta": {
                "news_active": bool(ms_row["shock_mask_active"]),
                "macro_active": False,
                "origin_hint": origin_hint,
            },
        }
    except sqlite3.Error:
        return None
    finally:
        con.close()


def load_v4_master_snapshot(
    *,
    data_dir: Path | str = V4_DATA_DIR,
    latest_json_path: Path | str | None = None,
    master_db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Load the latest V4.1.0 snapshot strictly read-only into a unified dict."""
    root = Path(data_dir)
    jp = Path(latest_json_path) if latest_json_path is not None else (root / "v4_master_latest.json")
    mdb = Path(master_db_path) if master_db_path is not None else (root / "master_v4_brain.sqlite3")
    raw = _read_json_safe(jp)
    if not raw or not isinstance(raw.get("horizons"), Mapping):
        return {"available": False, "status": "V4_UNAVAILABLE", "engine_version": ENGINE_VERSION}

    origin_ep = int(_num(raw.get("origin_epoch")) or 0)
    gen_utc = str(raw.get("generated_utc") or "")
    age_sec: float | None = None
    if gen_utc:
        try:
            dt_g = datetime.fromisoformat(gen_utc.replace("Z", "+00:00"))
            if dt_g.tzinfo is None:
                dt_g = dt_g.replace(tzinfo=timezone.utc)
            age_sec = max(0.0, (datetime.now(timezone.utc) - dt_g.astimezone(timezone.utc)).total_seconds())
        except ValueError:
            age_sec = None

    ab_spot = _num(raw.get("spot_abshodeh_toman"))
    herat_spot: float | None = None
    xau_spot: float | None = None
    bubble_bps: float | None = None
    mcon = _ro_conn(mdb)
    if mcon is not None:
        try:
            ms = mcon.execute(
                "SELECT * FROM master_market_state ORDER BY origin_epoch DESC LIMIT 1"
            ).fetchone()
            if ms is not None:
                ab_spot = ab_spot if ab_spot is not None else _num(ms["abshodeh_spot"])
                herat_spot = _num(ms["herat_spot"])
                xau_spot = _num(ms["xau_spot"])
                bubble_bps = _num(ms["bubble_bps"])
        except sqlite3.Error:
            pass
        finally:
            mcon.close()

    bubble_toman, parity_toman = _bubble_toman_from_bps(bubble_bps, ab_spot)
    master_horizons: dict[str, dict[str, Any]] = {}
    raw_h = raw.get("horizons") or {}
    for h_min in HORIZONS_MINUTES:
        item = raw_h.get(str(h_min))
        if not isinstance(item, Mapping):
            continue
        hk = f"{h_min}m"
        pr_bps = _num(item.get("pred_return_bps")) or 0.0
        q10_bps = _num(item.get("q10_bps"))
        q90_bps = _num(item.get("q90_bps"))
        pred_px = _num(item.get("pred_price_toman"))
        p10 = (ab_spot * math.exp(q10_bps / 10_000.0)) if (ab_spot and q10_bps is not None) else None
        p90 = (ab_spot * math.exp(q90_bps / 10_000.0)) if (ab_spot and q90_bps is not None) else None
        delta_px = (pred_px - ab_spot) if (pred_px is not None and ab_spot is not None) else None
        prob_up = _num(item.get("prob_up"))
        mapped_dir = _map_dir(item.get("pred_direction"))
        conf = (
            prob_up if mapped_dir == "UP"
            else ((1.0 - prob_up) if (mapped_dir == "DOWN" and prob_up is not None) else (prob_up if prob_up is not None else 0.5))
        )
        master_horizons[hk] = {
            "horizon_min": h_min,
            "label_fa": HORIZON_LABELS_FA[hk],
            "pred_log_bps": pr_bps,
            "pred_return_log_bps": pr_bps,
            "pred_price_toman": pred_px,
            "pred_delta_toman": delta_px,
            "q10_log_bps": q10_bps,
            "q50_log_bps": pr_bps,
            "q90_log_bps": q90_bps,
            "p10_toman": p10,
            "p50_toman": pred_px,
            "p90_toman": p90,
            "sigma_bps": ((q90_bps - q10_bps) / 2.563) if (q10_bps is not None and q90_bps is not None) else None,
            "confidence": conf,
            "prob_up": prob_up,
            "m2_confidence": conf,
            "m2_direction": mapped_dir,
            "direction": mapped_dir,
            "direction_fa": DIRECTION_LABELS_FA[mapped_dir],
            "conviction_tier": str(item.get("conviction_tier") or "STANDARD"),
            "weights": dict(item.get("weights") or {}),
            "shock_mask": dict(item.get("shock_mask") or {}),
            "ai": dict(item.get("ai") or {}),
            "l4_news_shock_active": bool(item.get("l4_news_shock_active") or False),
            "active_macro_release": bool(item.get("active_macro_release") or False),
            "pillar1_degraded": bool(item.get("pillar1_degraded") or False),
            "m2": {
                "model_name": "STRUCTURAL_BLEND",
                "direction": mapped_dir,
                "pred_log_bps": pr_bps,
                "pred_price_toman": pred_px,
                "prob_up": prob_up,
                "prob_down": (1.0 - prob_up) if prob_up is not None else None,
                "confidence": conf,
            },
        }

    bundle_meta = _load_bundle_meta(root)
    scorecard = _load_scorecard(mdb, bundle_meta)
    desks: dict[str, Any] = {}
    for dk in DESK_ORDER:
        d = _load_desk_snapshot(root, dk, origin_ep)
        if d is not None:
            desks[dk] = d

    return {
        "available": True,
        "status": "ACTIVE_V41",
        "schema_version": str(raw.get("schema_version") or "v4_master_latest_1"),
        "engine_version": str(raw.get("engine_version") or ENGINE_VERSION),
        "origin_epoch": origin_ep,
        "generated_at_utc": gen_utc,
        "generated_at_tehran_fa": _fmt_tehran_fa(origin_ep),
        "age_seconds": age_sec,
        "age_minutes": (age_sec / 60.0) if age_sec is not None else None,
        "is_stale": (age_sec is None or age_sec > _STALE_SEC),
        "headline_fa": f"مغز مرکزی فریز‌شده V{raw.get('engine_version') or ENGINE_VERSION} · حالت برابری: {raw.get('parity_mode') or 'NORMAL'}",
        "abshodeh_spot_toman": ab_spot,
        "herat_spot_toman": herat_spot,
        "xau_spot_usd": xau_spot,
        "xau_is_weekend_closed": not bool(raw.get("xau_open", True)),
        "herat_open": bool(raw.get("herat_open", True)),
        "current_bubble_toman": bubble_toman,
        "current_bubble_bps": bubble_bps,
        "parity_toman": parity_toman,
        "session_phase": str(raw.get("parity_mode") or "NORMAL"),
        "weekend_regime": "XAU_CLOSED" if not bool(raw.get("xau_open", True)) else "NORMAL",
        "l4_news_shock_active": bool(raw.get("l4_news_shock_active") or False),
        "active_macro_release": bool(raw.get("active_macro_release") or False),
        "master_horizons": master_horizons,
        "desks": desks,
        "scorecard": scorecard,
        "db_summary": scorecard,
        "labels_fa": dict(DEFAULT_LABELS_FA),
    }


def _read_ohlcv_actual(
    ocon: sqlite3.Connection | None,
    series_code: str,
    start_ep: int,
    max_ep: int,
    *,
    step_sec: int = 300,
) -> list[dict[str, Any]]:
    if ocon is None:
        return []
    try:
        rows = ocon.execute(
            """
            SELECT bar_epoch, close FROM minute_bars
            WHERE series_code = ? AND bar_epoch >= ? AND bar_epoch <= ? AND close > 0
            ORDER BY bar_epoch ASC
            """,
            (series_code, int(start_ep) - 60, int(max_ep) - 60),
        ).fetchall()
    except sqlite3.Error:
        return []
    buckets: dict[int, tuple[int, float]] = {}
    for r in rows:
        cep = int(r[0]) + 60
        b = (cep // step_sec) * step_sec
        buckets[b] = (cep, float(r[1]))
    return [{"t": t_ep, "v": px, "tehran": _fmt_tehran_iso(t_ep)} for _, (t_ep, px) in sorted(buckets.items())]


def _read_bubble_actual(
    ocon: sqlite3.Connection | None,
    start_ep: int,
    max_ep: int,
    *,
    bubble_unit: str = "toman",
    step_sec: int = 300,
) -> list[dict[str, Any]]:
    if ocon is None:
        return []
    ab = _read_ohlcv_actual(ocon, "ABSHODEH_PAPER_TOMORROW", start_ep, max_ep, step_sec=step_sec)
    hr = _read_ohlcv_actual(ocon, "HERAT_PAPER_TOMORROW", start_ep - 36 * 3_600, max_ep, step_sec=step_sec)
    xau = _read_ohlcv_actual(ocon, "XAUUSD", start_ep - 5 * 86_400, max_ep, step_sec=step_sec)
    if not ab or not hr or not xau:
        return []
    hi = 0
    xi = 0
    out: list[dict[str, Any]] = []
    for pt in ab:
        t = int(pt["t"])
        a_px = float(pt["v"])
        while hi + 1 < len(hr) and int(hr[hi + 1]["t"]) <= t:
            hi += 1
        while xi + 1 < len(xau) and int(xau[xi + 1]["t"]) <= t:
            xi += 1
        if int(hr[hi]["t"]) > t or int(xau[xi]["t"]) > t:
            continue
        h_px = float(hr[hi]["v"])
        x_px = float(xau[xi]["v"])
        if h_px <= 0 or x_px <= 0:
            continue
        parity = h_px * x_px * PARITY_FACTOR
        if parity <= 0:
            continue
        bt = a_px - parity
        bb = math.log(a_px / parity) * 10_000.0
        if not (math.isfinite(bt) and math.isfinite(bb) and abs(bb) <= 2_400.0):
            continue
        v_sel = bb if bubble_unit == "bps" else bt
        out.append({
            "t": t,
            "v": round(v_sel, 2),
            "v_toman": round(bt, 0),
            "v_bps": round(bb, 3),
            "tehran": _fmt_tehran_iso(t),
        })
    return out


def _xau_weekend_bands(start_ep: int, end_ep: int) -> list[dict[str, Any]]:
    bands: list[dict[str, Any]] = []
    cur = (int(start_ep) // 900) * 900
    in_start: int | None = None
    while cur <= end_ep:
        is_open = bool(xau_market_state(cur).is_open)
        if not is_open and in_start is None:
            in_start = cur
        elif is_open and in_start is not None:
            bands.append({"start": in_start, "end": cur, "label": "تعطیل آخر هفته"})
            in_start = None
        cur += 900
    if in_start is not None:
        bands.append({"start": in_start, "end": end_ep, "label": "تعطیل آخر هفته"})
    return bands


def _read_history_and_forward(
    db_path: Path,
    table: str,
    *,
    is_master: bool,
    is_bubble: bool,
    bubble_unit: str,
    horizon_min: int,
    start_ep: int,
    anchor_ep: int,
    spot_now: float | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    con = _ro_conn(db_path)
    if con is None:
        return [], [], {}
    val_col = "origin_price" if is_master else "origin_value"
    pred_col = "pred_price" if is_master else "pred_value"
    act_col = "actual_price" if is_master else "actual_value"
    hist: list[dict[str, Any]] = []
    fwd: list[dict[str, Any]] = []
    mae_acc = 0.0
    n_set = 0
    nd = 0
    dh = 0
    try:
        rows = con.execute(
            f"""
            SELECT origin_epoch, target_epoch, horizon_min, {val_col} AS ov, {pred_col} AS pv,
                   pred_return_bps, pred_direction, pred_prob, q10_bps, q90_bps,
                   {act_col} AS av, abs_error_bps, direction_hit, outcome_status
            FROM {table}
            WHERE horizon_min = ? AND origin_epoch >= ? AND origin_epoch <= ?
            ORDER BY target_epoch ASC
            """,
            (int(horizon_min), int(start_ep), int(anchor_ep)),
        ).fetchall()
        for r in rows:
            ov = _num(r["ov"])
            pv = _num(r["pv"])
            pr_bps = _num(r["pred_return_bps"]) or 0.0
            q10_b = _num(r["q10_bps"])
            q90_b = _num(r["q90_bps"])
            av = _num(r["av"])
            if is_bubble:
                if ov is None or pv is None:
                    continue
                if bubble_unit == "bps":
                    pred_v, q10_v, q90_v = pv, (ov + q10_b if q10_b is not None else pv), (ov + q90_b if q90_b is not None else pv)
                    act_v = av
                else:
                    scale = (spot_now / 10_000.0) if (spot_now and spot_now > 0) else 10_900.0
                    pred_v = pv * scale
                    q10_v = (ov + q10_b) * scale if q10_b is not None else pred_v
                    q90_v = (ov + q90_b) * scale if q90_b is not None else pred_v
                    act_v = (av * scale) if av is not None else None
            else:
                if ov is None or pv is None or ov <= 0:
                    continue
                pred_v = pv
                q10_v = ov * math.exp(q10_b / 10_000.0) if q10_b is not None else pv
                q90_v = ov * math.exp(q90_b / 10_000.0) if q90_b is not None else pv
                act_v = av
            settled = str(r["outcome_status"] or "") == "SETTLED"
            if settled and act_v is not None:
                n_set += 1
                mae_acc += abs(act_v - pred_v)
                if r["direction_hit"] is not None:
                    nd += 1
                    dh += int(r["direction_hit"])
            hist.append({
                "origin_t": int(r["origin_epoch"]),
                "t": int(r["target_epoch"]),
                "pred": round(pred_v, 2),
                "q10": round(q10_v, 2),
                "q90": round(q90_v, 2),
                "pred_bps": round(pr_bps, 3),
                "dir": _map_dir(r["pred_direction"]),
                "conf": round(_num(r["pred_prob"]) or 0.5, 4),
                "actual_at_target": round(act_v, 2) if act_v is not None else None,
                "err": round(act_v - pred_v, 2) if act_v is not None else None,
                "is_settled": settled,
            })

        f_rows = con.execute(
            f"""
            SELECT origin_epoch, target_epoch, horizon_min, {val_col} AS ov, {pred_col} AS pv,
                   pred_return_bps, pred_direction, pred_prob, q10_bps, q90_bps
            FROM {table}
            WHERE origin_epoch = (SELECT MAX(origin_epoch) FROM {table} WHERE origin_epoch <= ?)
            ORDER BY horizon_min ASC
            """,
            (int(anchor_ep),),
        ).fetchall()
        for r in f_rows:
            ov = _num(r["ov"])
            pv = _num(r["pv"])
            q10_b = _num(r["q10_bps"])
            q90_b = _num(r["q90_bps"])
            hm = int(r["horizon_min"])
            if ov is None or pv is None:
                continue
            if is_bubble:
                if bubble_unit == "bps":
                    pred_v, q10_v, q90_v = pv, (ov + q10_b if q10_b is not None else pv), (ov + q90_b if q90_b is not None else pv)
                else:
                    scale = (spot_now / 10_000.0) if (spot_now and spot_now > 0) else 10_900.0
                    pred_v = pv * scale
                    q10_v = (ov + q10_b) * scale if q10_b is not None else pred_v
                    q90_v = (ov + q90_b) * scale if q90_b is not None else pred_v
            else:
                if ov <= 0:
                    continue
                pred_v = pv
                q10_v = ov * math.exp(q10_b / 10_000.0) if q10_b is not None else pv
                q90_v = ov * math.exp(q90_b / 10_000.0) if q90_b is not None else pv
            fwd.append({
                "h_min": hm,
                "h_label": HORIZON_LABELS_FA.get(f"{hm}m", f"{hm}m"),
                "origin_t": int(r["origin_epoch"]),
                "t": int(r["target_epoch"]),
                "pred": round(pred_v, 2),
                "q10": round(q10_v, 2),
                "q90": round(q90_v, 2),
                "pred_bps": round(_num(r["pred_return_bps"]) or 0.0, 3),
                "dir": _map_dir(r["pred_direction"]),
                "conf": round(_num(r["pred_prob"]) or 0.5, 4),
            })
    except sqlite3.Error:
        return [], [], {}
    finally:
        con.close()
    metrics = {
        "n_settled": n_set,
        "mae_unit": (mae_acc / n_set) if n_set > 0 else None,
        "dir_hit_rate": (dh / nd) if nd > 0 else None,
    }
    return hist, fwd, metrics


def build_v4_quad_charts_payload(
    *,
    horizon: str = "60m",
    hours: int = 48,
    bubble_unit: str = "toman",
    data_dir: Path | str = V4_DATA_DIR,
    ohlcv_db_path: Path | str = V4_OHLCV_DB,
    snapshot: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the 4-panel chart payload compatible with ``V4_QUAD_CHARTS_JS``."""
    root = Path(data_dir)
    h_key = str(horizon or "60m").lower()
    h_min = int(h_key[:-1]) if h_key.endswith("m") and h_key[:-1].isdigit() else 60
    if h_min not in HORIZONS_MINUTES:
        h_min = 60
    h_key = f"{h_min}m"
    hours_w = max(6, min(168, int(hours or 48)))
    b_unit = "bps" if str(bubble_unit).lower() == "bps" else "toman"
    snap = dict(snapshot) if isinstance(snapshot, Mapping) else load_v4_master_snapshot(data_dir=root)
    ab_spot = _num(snap.get("abshodeh_spot_toman"))

    ocon = _ro_conn(Path(ohlcv_db_path))
    try:
        anchor_ep = int(_num(snap.get("origin_epoch")) or 0)
        if anchor_ep <= 0 and ocon is not None:
            r = ocon.execute(
                "SELECT MAX(bar_epoch) FROM minute_bars WHERE series_code = 'ABSHODEH_PAPER_TOMORROW' AND close > 0"
            ).fetchone()
            anchor_ep = (int(r[0]) + 60) if (r and r[0] is not None) else 0
        if anchor_ep <= 0:
            anchor_ep = int(datetime.now(timezone.utc).timestamp())
        start_ep = anchor_ep - hours_w * 3_600
        step = 300 if hours_w <= 72 else 900

        hr_act = _read_ohlcv_actual(ocon, "HERAT_PAPER_TOMORROW", start_ep, anchor_ep, step_sec=step)
        x_act = _read_ohlcv_actual(ocon, "XAUUSD", start_ep, anchor_ep, step_sec=step)
        bb_act = _read_bubble_actual(ocon, start_ep, anchor_ep, bubble_unit=b_unit, step_sec=step)
        ab_act = _read_ohlcv_actual(ocon, "ABSHODEH_PAPER_TOMORROW", start_ep, anchor_ep, step_sec=step)
    finally:
        if ocon is not None:
            ocon.close()

    wk_bands = _xau_weekend_bands(start_ep, anchor_ep + _FORWARD_SEC)

    def _mk_panel(
        key: str,
        title_fa: str,
        subtitle_fa: str,
        unit: str,
        actual: list[dict[str, Any]],
        dbp: Path,
        tbl: str,
        *,
        is_master: bool = False,
        is_bubble: bool = False,
        is_xau: bool = False,
    ) -> dict[str, Any]:
        hist, fwd, mets = _read_history_and_forward(
            dbp, tbl, is_master=is_master, is_bubble=is_bubble,
            bubble_unit=b_unit, horizon_min=h_min,
            start_ep=start_ep, anchor_ep=anchor_ep, spot_now=ab_spot,
        )
        latest_fc = next((f for f in fwd if int(f["h_min"]) == h_min), fwd[0] if fwd else None)
        mets["latest_actual"] = actual[-1]["v"] if actual else None
        mets["latest_pred"] = latest_fc["pred"] if latest_fc else None
        mets["latest_dir"] = latest_fc["dir"] if latest_fc else "ABSTAIN"
        if is_xau:
            mets["is_weekend_closed"] = bool(snap.get("xau_is_weekend_closed"))
        return {
            "key": key,
            "title_fa": title_fa,
            "subtitle_fa": subtitle_fa,
            "unit": unit,
            "is_pure_bubble": is_bubble,
            "zero_line": 0.0 if is_bubble else None,
            "actual_series": actual,
            "predicted_history": hist,
            "forward_forecast": fwd,
            "weekend_bands": wk_bands if is_xau else [],
            "metrics": mets,
        }

    panels = {
        "herat_usd": _mk_panel(
            "herat_usd", "دلار هرات — پنل ۱ (بالا)", "میز ۱ هرات (V4.1.0)", "تومان",
            hr_act, root / DESK_DB_FILENAMES["HERAT"], "desk_head_ledger",
        ),
        "xau_ounce": _mk_panel(
            "xau_ounce", "اونس جهانی طلا — پنل ۲", "میز ۲ اونس (V4.1.0)", "دلار",
            x_act, root / DESK_DB_FILENAMES["XAU"], "desk_head_ledger", is_xau=True,
        ),
        "abshodeh_bubble": _mk_panel(
            "abshodeh_bubble", "حباب خالص آب‌شده — پنل ۳", "میز ۳ حباب خالص (بدون قیمت)",
            "bps" if b_unit == "bps" else "تومان",
            bb_act, root / DESK_DB_FILENAMES["ABSHODEH"], "desk_head_ledger", is_bubble=True,
        ),
        "master_price": _mk_panel(
            "master_price", "مغز مرکزی V4.1.0 — پنل ۴ (کلی)", "ترکیب جمعی STRUCTURAL_BLEND", "تومان",
            ab_act, root / "master_v4_brain.sqlite3", "master_signals_ledger", is_master=True,
        ),
    }
    return {
        "schema_version": "v4_quad_charts/v1",
        "engine_version": str(snap.get("engine_version") or ENGINE_VERSION),
        "available": True,
        "anchor_epoch": anchor_ep,
        "selected": {"horizon": h_key, "horizon_min": h_min, "hours": hours_w, "bubble_unit": b_unit},
        "shared_time_range": {"min_epoch": start_ep, "now_epoch": anchor_ep, "max_epoch": anchor_ep + _FORWARD_SEC},
        "panels": panels,
    }


def _render_scorecard_grid(sc: Mapping[str, Any]) -> str:
    n_set = _num(sc.get("n_settled"))
    n_pend = _num(sc.get("n_pending"))
    oos_ic = _num(sc.get("oos_h60_ic"))
    oos_hc = _num(sc.get("oos_h60_hi_conv_da"))
    oos_cov = _num(sc.get("oos_h60_cov80"))
    return (
        "<div class='mg-score-grid'>"
        f"<div class='mg-score-card'><span>تسویه‌شده زنده</span><strong>{_fa_num(n_set)}</strong></div>"
        f"<div class='mg-score-card'><span>در انتظار تسویه</span><strong>{_fa_num(n_pend)}</strong></div>"
        f"<div class='mg-score-card'><span>OOS IC (۶۰د)</span><strong>{_fa_signed(oos_ic, decimals=4)}</strong></div>"
        f"<div class='mg-score-card'><span>دقت اطمینان بالا (۶۰د)</span><strong>{_fa_pct(oos_hc)}</strong></div>"
        f"<div class='mg-score-card'><span>پوشش باند ۸۰٪ (۶۰د)</span><strong>{_fa_pct(oos_cov)}</strong></div>"
        "</div>"
    )


def _render_desk_card(desk_key: str, desk: Mapping[str, Any]) -> str:
    label = _esc(desk.get("label_fa") or DESK_LABELS_FA.get(desk_key, desk_key))
    verdicts = dict((desk.get("desk_head") or {}).get("verdict") or {})
    h60 = verdicts.get("60m") or verdicts.get("30m") or {}
    d_code = _map_dir(h60.get("direction"))
    pred_bps = _num(h60.get("pred_bps"))
    prob = _num(h60.get("confidence"))
    weights = desk.get("weights") or {}
    w_txt = " · ".join(f"{html.escape(str(k))}: {_fa_num(v, decimals=2)}" for k, v in weights.items()) or _NO_DATA
    extra_cls = " bs-v33-desk-abprice" if desk_key == "ABSHODEH_PRICE" else ""
    pods = desk.get("pods") or {}
    pod_items = []
    for pid, pinfo in pods.items():
        ph60 = (pinfo.get("horizons") or {}).get("60m") or {}
        pd_code = _map_dir(ph60.get("direction"))
        pod_items.append(
            f"<div class='bs-v33-pod'><span class='bs-v33-pod-name'>{_esc(pid)}</span>"
            f"<span class='{DIRECTION_CLASSES[pd_code]}'>{DIRECTION_SHORT_FA[pd_code]}</span>"
            f"<small>{_fa_signed(ph60.get('pred_bps'), decimals=1)} bps</small></div>"
        )
    pods_html = f"<div class='bs-v33-pods'>{''.join(pod_items)}</div>" if pod_items else ""
    return (
        f"<article class='bs-v33-desk{extra_cls}'>"
        f"<header><h4>{label}</h4><span class='{DIRECTION_CLASSES[d_code]}'>{DIRECTION_LABELS_FA[d_code]}</span></header>"
        f"<p class='mg-sub'>۶۰ دقیقه: {_fa_signed(pred_bps, decimals=1)} bps · احتمال {_fa_pct(prob)} · وزن‌ها: {w_txt}</p>"
        f"{pods_html}</article>"
    )


def render_v4_quad_charts_section(
    *,
    data_path: str = "/bubble-shadow/data.json",
    autostart: bool = True,
    default_horizon: str = "60m",
    default_hours: int = 48,
    default_bubble_unit: str = "toman",
    engine_version: str | None = None,
) -> str:
    safe_path = html.escape(str(data_path or "/bubble-shadow/data.json"), quote=True)
    ver_label = f"V{html.escape(str(engine_version or ENGINE_VERSION))}"

    def _btn(attr: str, val: str, lbl: str, active: bool) -> str:
        cls = "v33-quad-btn is-active" if active else "v33-quad-btn"
        return f'<button type="button" class="{cls}" {attr}="{html.escape(val, quote=True)}" aria-pressed="{"true" if active else "false"}">{html.escape(lbl)}</button>'

    h_btns = "".join(_btn("data-v33-quad-horizon", v, l, v == default_horizon) for v, l in (("30m", "۳۰ دقیقه"), ("60m", "۶۰ دقیقه"), ("120m", "۱۲۰ دقیقه"), ("240m", "۲۴۰ دقیقه")))
    t_btns = "".join(_btn("data-v33-quad-hours", v, l, v == str(default_hours)) for v, l in (("12", "۱۲ ساعت"), ("24", "۲۴ ساعت"), ("48", "۴۸ ساعت"), ("72", "۷۲ ساعت"), ("168", "۷ روز")))
    u_btns = "".join(_btn("data-v33-quad-bubble-unit", v, l, v == default_bubble_unit) for v, l in (("toman", "تومان"), ("bps", "bps")))

    cards = []
    for key, cid, kicker, title, sub in V4_QUAD_PANEL_SPECS:
        cards.append(
            f'<article class="v33-quad-card" data-v33-quad-card="{key}">'
            '<div class="v33-quad-pane-bar">'
            f'<header class="v33-quad-card-head"><div><span class="v33-quad-card-kicker">{kicker}</span>'
            f'<h4 class="v33-quad-card-title">{title}</h4><span class="v33-quad-card-sub">{sub}</span></div>'
            f'<span class="v33-quad-badge" data-v33-quad-badge="{key}" id="v33-quad-badge-{key}">در حال بارگذاری…</span></header>'
            f'<div class="v33-quad-hud" data-v33-quad-hud="{key}">'
            '<span class="v33-quad-hud-item"><span>واقعی</span><strong data-v33-hud="actual">—</strong></span>'
            '<span class="v33-quad-hud-item"><span>پیش‌بینی</span>(<span class="v33-quad-hud-h" data-v33-hud="horizon">۶۰د</span>)<strong data-v33-hud="pred">—</strong><span class="v33-quad-delta" data-v33-hud="delta"></span></span>'
            '<span class="v33-quad-hud-item"><span>بازه ۸۰٪</span><strong data-v33-hud="band">—</strong></span>'
            '<span class="v33-quad-hud-item"><span>خطا</span><strong data-v33-hud="err">—</strong></span>'
            '<span class="v33-quad-hud-item"><span>دقت جهت</span><strong data-v33-hud="hit">—</strong></span>'
            '</div></div>'
            f'<div class="v33-quad-canvas-wrap"><canvas id="{cid}" class="v33-quad-canvas" data-v33-quad-canvas="{key}" dir="ltr" role="img"></canvas></div></article>'
        )

    return (
        f'<section id="v33-quad-charts-section" class="v33-quad-charts" aria-label="چارت ۴ بخشی {ver_label}" '
        f'data-v33-quad-data-path="{safe_path}" data-v33-quad-autostart="{"1" if autostart else "0"}" '
        f'data-v33-quad-horizon="{html.escape(default_horizon, quote=True)}" '
        f'data-v33-quad-hours="{int(default_hours)}" '
        f'data-v33-quad-bubble-unit="{html.escape(default_bubble_unit, quote=True)}">'
        f'<header class="v33-quad-head"><div><span class="v33-quad-kicker">چارت یکپارچه ۴ لایه {ver_label} · هرات / اونس / حباب / کلی</span>'
        f'<h3 class="v33-quad-title">چارت تمام‌صفحه عملکرد و پیش‌بینی {ver_label}</h3></div>'
        f'<div class="v33-quad-head-actions"><span class="v33-quad-version-badge" id="v33-quad-version-badge">موتور فعال: {ver_label}</span>'
        '<span class="v33-quad-status" id="v33-quad-status">به‌روزرسانی خودکار ۶۰ ثانیه‌ای</span>'
        '<button type="button" class="v33-quad-btn v33-quad-fullscreen" id="v33-quad-fullscreen-btn" aria-pressed="false">تمام‌صفحه ⛶</button>'
        '<button type="button" class="v33-quad-btn v33-quad-refresh" id="v33-quad-refresh-btn">بروزرسانی</button></div></header>'
        f'<div class="v33-quad-toolbar" id="v33-quad-toolbar" role="toolbar">'
        f'<div class="v33-quad-group"><span class="v33-quad-group-label">افق پیش‌بینی</span>{h_btns}</div>'
        f'<div class="v33-quad-group"><span class="v33-quad-group-label">بازه زمانی</span>{t_btns}</div>'
        f'<div class="v33-quad-group"><span class="v33-quad-group-label">واحد حباب</span>{u_btns}</div>'
        '<div class="v33-quad-group v33-quad-toggles">'
        '<label class="v33-quad-toggle"><input type="checkbox" id="v33-quad-ci-toggle" checked> بازه اطمینان ۸۰٪</label>'
        '<label class="v33-quad-toggle"><input type="checkbox" id="v33-quad-dir-toggle" checked> نشانگرهای جهت</label></div></div>'
        '<div class="v33-quad-legend"><span class="v33-legend-item"><i class="v33-swatch v33-sw-actual"></i>واقعی</span>'
        '<span class="v33-legend-item"><i class="v33-swatch v33-sw-hist"></i>پیش‌بینی گذشته</span>'
        '<span class="v33-legend-item"><i class="v33-swatch v33-sw-fc"></i>پیش‌بینی آینده (+۳۰د تا +۴س)</span>'
        '<span class="v33-legend-item"><i class="v33-swatch v33-sw-band"></i>بازه ۸۰٪</span>'
        '<span class="v33-legend-clock">🕒 ساعت رسمی تهران (شمسی)</span></div>'
        f'<div class="v33-quad-grid" id="v33-quad-charts-grid">{"".join(cards)}</div>'
        '<div class="v33-quad-inspector" id="v33-quad-inspector" aria-live="polite">'
        '<span class="v33-insp-time" data-v33-insp="time">🕒 آخرین داده</span>'
        '<span class="v33-insp-mode" data-v33-insp="mode">نمای زنده</span>'
        '<div class="v33-insp-metrics">'
        '<span class="v33-insp-chip"><i class="v33-insp-dot" style="background:#10b981"></i><span>هرات</span><strong data-v33-insp="herat">—</strong></span>'
        '<span class="v33-insp-chip"><i class="v33-insp-dot" style="background:#f59e0b"></i><span>اونس</span><strong data-v33-insp="xau">—</strong></span>'
        '<span class="v33-insp-chip"><i class="v33-insp-dot" style="background:#a78bfa"></i><span>حباب</span><strong data-v33-insp="bubble">—</strong></span>'
        '<span class="v33-insp-chip"><i class="v33-insp-dot" style="background:#38bdf8"></i><span>آب‌شده</span><strong data-v33-insp="master">—</strong></span>'
        '</div><span class="v33-insp-detail" data-v33-insp="detail">—</span></div>'
        f'<div class="v33-quad-foot">موتور اصلی فعال: مغز مرکزی {ver_label} (۵ میز تخصصی · ترکیب جمعی STRUCTURAL_BLEND · هسته فریز‌شده و ممیزی‌شده).</div></section>'
    )


def render_v4_gold_intelligence_panel(
    snapshot: Mapping[str, Any] | None = None,
    *,
    data_dir: Path | str = V4_DATA_DIR,
) -> str:
    resolved = dict(snapshot) if isinstance(snapshot, Mapping) and "master_horizons" in snapshot else load_v4_master_snapshot(data_dir=data_dir)
    if not resolved.get("available"):
        return (
            '<section id="melted-gold-center" class="mg-root"><header class="mg-head">'
            f'<div><span class="mg-kicker">مغز مرکزی V{ENGINE_VERSION}</span>'
            f'<h2 id="mg-title">هوش مصنوعی آب‌شده — در حال اتصال به V{ENGINE_VERSION}</h2></div></header>'
            '<p class="mg-muted">خروجی زنده مغز مرکزی V4.1.0 هنوز تولید نشده است.</p></section>'
        )
    ver = _esc(resolved.get("engine_version") or ENGINE_VERSION)
    xau_closed = bool(resolved.get("xau_is_weekend_closed"))
    xau_badge = "<span class='mg-closed-badge'>تعطیل آخر هفته</span>" if xau_closed else "<span class='mg-open-badge'>باز</span>"
    shock_badge = (
        "<span class='mg-closed-badge'>شوک خبری L4 فعال</span>"
        if resolved.get("l4_news_shock_active")
        else ("<span class='mg-closed-badge'>پنجره رویداد کلان</span>" if resolved.get("active_macro_release") else "<span class='mg-open-badge'>اخبار عادی</span>")
    )
    h_cards = []
    mh = resolved.get("master_horizons") or {}
    for hk in HORIZON_ORDER:
        e = mh.get(hk)
        if not e:
            continue
        dc = _map_dir(e.get("direction"))
        h_cards.append(
            f"<article class='mg-horizon-card' data-mg-horizon='{hk}'>"
            f"<header><strong>{HORIZON_LABELS_FA[hk]}</strong><span class='{DIRECTION_CLASSES[dc]}'>{DIRECTION_LABELS_FA[dc]}</span></header>"
            f"<div class='mg-price'>{_fa_num(e.get('pred_price_toman'))} تومان</div>"
            f"<div class='mg-sub'>{_fa_signed(e.get('pred_log_bps'), decimals=1)} bps · احتمال صعود {_fa_pct(e.get('prob_up'))}</div>"
            f"<div class='mg-sub'>بازه ۸۰٪: {_fa_num(e.get('p10_toman'))} تا {_fa_num(e.get('p90_toman'))}</div>"
            f"</article>"
        )
    return (
        f'<section id="melted-gold-center" class="mg-root" data-mg-status="ACTIVE_V41" data-mg-generated-at="{_esc(resolved.get("generated_at_utc"), "")}">'
        "<header class='mg-head'>"
        f"<div class='mg-head-title'><span class='mg-kicker'>مغز مرکزی V{ver} · ۵ میز تخصصی (هرات، اونس، حباب، قیمت مستقل، اخبار)</span>"
        f"<h2 id='mg-title'>هوش مصنوعی آب‌شده — نبض زندهٔ مغز مرکزی V{ver}</h2></div>"
        "<div class='mg-head-meta'>"
        f"<span class='mg-badge mg-badge-live'>زمان تهران: {_esc(resolved.get('generated_at_tehran_fa'))}</span>"
        f"<span class='mg-badge'>برابری: {_esc(resolved.get('session_phase'))}</span>"
        f"{shock_badge}"
        f'<a class="mg-v33-charts-cta" href="#bubble-shadow">مشاهده نمودار ۴ بخشی V{ver} ↗</a>'
        "</div></header>"
        "<div class='mg-spot-grid'>"
        f"<div class='mg-spot-card'><span class='mg-spot-label'>اسپات آب‌شده</span><strong class='mg-spot-value'>{_fa_num(resolved.get('abshodeh_spot_toman'))} تومان</strong></div>"
        f"<div class='mg-spot-card'><span class='mg-spot-label'>دلار هرات</span><strong class='mg-spot-value'>{_fa_num(resolved.get('herat_spot_toman'))} تومان</strong></div>"
        f"<div class='mg-spot-card'><span class='mg-spot-label'>اونس جهانی (XAU/USD)</span><strong class='mg-spot-value'>{_fa_num(resolved.get('xau_spot_usd'), decimals=2)} دلار</strong><span class='mg-spot-extra'>{xau_badge}</span></div>"
        f"<div class='mg-spot-card'><span class='mg-spot-label'>حباب خالص فعلی</span><strong class='mg-spot-value'>{_fa_num(resolved.get('current_bubble_toman'))} تومان</strong><small class='mg-sub'>{_fa_signed(resolved.get('current_bubble_bps'), decimals=1)} bps</small></div>"
        "</div>"
        f"<div class='mg-horizons-grid'>{''.join(h_cards)}</div>"
        "<section class='mg-scorecard'><div class='mg-score-head'><span class='section-kicker'>کارنامه واقعی و OOS</span>"
        f"<h3>عملکرد مغز مرکزی V{ver}</h3></div>{_render_scorecard_grid(resolved.get('scorecard') or {})}</section></section>"
    )


def render_v4_workspace_pills(
    snapshot: Mapping[str, Any] | None = None,
    *,
    data_dir: Path | str = V4_DATA_DIR,
) -> str:
    resolved = dict(snapshot) if isinstance(snapshot, Mapping) and "master_horizons" in snapshot else load_v4_master_snapshot(data_dir=data_dir)
    if not resolved.get("available"):
        return f"<span class='workspace-tab-pills'><span class='workspace-pill'>V{ENGINE_VERSION} در حال اتصال</span></span>"
    mh = resolved.get("master_horizons") or {}
    primary = mh.get("60m") or mh.get("30m") or {}
    dc = _map_dir(primary.get("direction"))
    pills = [
        f"<span class='workspace-pill'>V{ENGINE_VERSION} · ۶۰د: {DIRECTION_SHORT_FA[dc]}</span>",
    ]
    bt = _num(resolved.get("current_bubble_toman"))
    bb = _num(resolved.get("current_bubble_bps"))
    if bt is not None:
        pills.append(f"<span class='workspace-pill'>حباب: {_fa_num(bt)} ت ({_fa_signed(bb, decimals=1)} bps)</span>")
    pills.append(
        "<span class='workspace-pill'>اونس: تعطیل آخر هفته</span>"
        if resolved.get("xau_is_weekend_closed")
        else "<span class='workspace-pill'>اونس: باز</span>"
    )
    return f"<span class='workspace-tab-pills'>{''.join(pills)}</span>"


def render_v4_bubble_shadow_panel(
    snapshot: Mapping[str, Any] | None = None,
    *,
    bubble_shadow_path: str = "/bubble-shadow",
    bubble_shadow_data_path: str = "/bubble-shadow/data.json",
    autostart: bool = False,
    data_dir: Path | str = V4_DATA_DIR,
) -> str:
    resolved = dict(snapshot) if isinstance(snapshot, Mapping) and "master_horizons" in snapshot else load_v4_master_snapshot(data_dir=data_dir)
    ver = _esc(resolved.get("engine_version") or ENGINE_VERSION)
    pod_path = (bubble_shadow_path.rstrip("/")[: -len("/bubble-shadow")] + "/pod-scenarios") if bubble_shadow_path.rstrip("/").endswith("/bubble-shadow") else "/pod-scenarios"
    quad_section = render_v4_quad_charts_section(data_path=bubble_shadow_data_path, autostart=autostart, engine_version=ver)
    pod_link = f'<a class="bs-btn bs-btn-v2-link" id="bs-pod-scenarios-link" href="{html.escape(pod_path, quote=True)}" target="_blank" rel="noopener">اتاق فرمان ۵ میز V{ver} ↗</a>'
    if not resolved.get("available"):
        return (
            f'<section id="bubble-shadow-studio" class="bs-shell" data-bubble-shadow-path="{html.escape(bubble_shadow_path, quote=True)}" '
            f'data-bubble-shadow-data-path="{html.escape(bubble_shadow_data_path, quote=True)}" data-bubble-shadow-autostart="{"1" if autostart else "0"}">'
            f'<div class="bs-banner surface-panel"><div><h2>مغز مرکزی V{ver} در حال بارگذاری</h2></div><div>{pod_link}</div></div>'
            f'{quad_section}</section>'
        )
    desks = resolved.get("desks") or {}
    desk_cards = "".join(_render_desk_card(dk, desks[dk]) for dk in DESK_ORDER if dk in desks)
    return (
        f'<section id="bubble-shadow-studio" class="bs-shell" data-bubble-shadow-path="{html.escape(bubble_shadow_path, quote=True)}" '
        f'data-bubble-shadow-data-path="{html.escape(bubble_shadow_data_path, quote=True)}" data-bubble-shadow-autostart="{"1" if autostart else "0"}">'
        '<div class="bs-banner surface-panel"><div>'
        f'<span class="section-kicker">موتور اصلی فعال · مغز مرکزی V{ver}</span>'
        f'<h2 id="bs-timeline-heading">تایم‌لاین زندهٔ V{ver} — تفکیک کامل ۵ میز و پادها</h2>'
        f'<p>{_esc(resolved.get("headline_fa"))}</p></div>'
        '<div class="bs-banner-meta">'
        f'<span class="bs-badge bs-badge-version">نسخه فعال: V{ver}</span>'
        f'<span class="bs-badge bs-badge-iso">تهران: {_esc(resolved.get("generated_at_tehran_fa"))}</span>'
        f'{pod_link}</div></div>'
        f'<div class="bs-refresh-hook" id="bs-v33-refresh" data-bs-refresh-url="{html.escape(bubble_shadow_data_path, quote=True)}">'
        f'<span class="bs-badge" id="bs-v33-generated">آخرین تولید: {_esc(resolved.get("generated_at_tehran_fa"))}</span>'
        '<button type="button" class="bs-btn bs-btn-refresh" id="bs-v33-refresh-btn">به‌روزرسانی JSON زنده</button></div>'
        f'{quad_section}'
        f'<section class="bs-v33-desks-section"><h3 class="bs-v33-section-title">تفکیک ۵ میز تخصصی V{ver}</h3>'
        f'<div class="bs-v33-desks">{desk_cards}</div></section>'
        f'<section class="bs-v33-score-section surface-panel"><h3 class="bs-v33-section-title">کارنامه تسویه‌شده و OOS مغز مرکزی V{ver}</h3>'
        f'{_render_scorecard_grid(resolved.get("scorecard") or {})}</section>'
        f'{_V4_BUBBLE_REFRESH_SCRIPT}</section>'
    )


def build_v4_bubble_shadow_json(
    snapshot: Mapping[str, Any] | None = None,
    *,
    horizon: str = "60m",
    hours: int = 48,
    bubble_unit: str = "toman",
    data_dir: Path | str = V4_DATA_DIR,
    ohlcv_db_path: Path | str = V4_OHLCV_DB,
) -> dict[str, Any]:
    root = Path(data_dir)
    resolved = dict(snapshot) if isinstance(snapshot, Mapping) and "master_horizons" in snapshot else load_v4_master_snapshot(data_dir=root)
    quad = build_v4_quad_charts_payload(
        horizon=horizon, hours=hours, bubble_unit=bubble_unit,
        data_dir=root, ohlcv_db_path=ohlcv_db_path, snapshot=resolved,
    )
    if not resolved.get("available"):
        return {"available": False, "status": "V4_UNAVAILABLE", "engine_version": ENGINE_VERSION, "v33_quad_charts": quad}
    payload = dict(resolved)
    payload["v33_quad_charts"] = quad
    return payload


def build_v4_pod_scenarios_json(
    snapshot: Mapping[str, Any] | None = None,
    *,
    home_url: str = "/bubble-shadow",
    horizon: str = "60m",
    hours: int = 48,
    bubble_unit: str = "toman",
    data_dir: Path | str = V4_DATA_DIR,
    ohlcv_db_path: Path | str = V4_OHLCV_DB,
) -> dict[str, Any]:
    payload = build_v4_bubble_shadow_json(
        snapshot, horizon=horizon, hours=hours, bubble_unit=bubble_unit,
        data_dir=data_dir, ohlcv_db_path=ohlcv_db_path,
    )
    pod_base = (home_url.rstrip("/")[: -len("/bubble-shadow")] + "/pod-scenarios") if home_url.rstrip("/").endswith("/bubble-shadow") else "/pod-scenarios"
    desks = payload.get("desks") or {}
    payload.update({
        "home_url": home_url,
        "data_url": pod_base + "/data.json",
        "master_brain": {
            "model_name": "STRUCTURAL_BLEND",
            "horizons": payload.get("master_horizons") or {},
            "scorecard": payload.get("scorecard") or {},
        },
        "pods": {dk: d.get("pods", {}) for dk, d in desks.items()},
        "desk_keys": list(desks.keys()),
    })
    return payload


def render_v4_pod_scenarios_page(
    snapshot: Mapping[str, Any] | None = None,
    *,
    home_url: str = "/bubble-shadow",
    data_dir: Path | str = V4_DATA_DIR,
) -> bytes:
    resolved = dict(snapshot) if isinstance(snapshot, Mapping) and "master_horizons" in snapshot else load_v4_master_snapshot(data_dir=data_dir)
    ver = _esc(resolved.get("engine_version") or ENGINE_VERSION)
    pod_base = (home_url.rstrip("/")[: -len("/bubble-shadow")] + "/pod-scenarios") if home_url.rstrip("/").endswith("/bubble-shadow") else "/pod-scenarios"
    data_url = pod_base + "/data.json"
    quad = render_v4_quad_charts_section(data_path=data_url, autostart=True, engine_version=ver)
    desks = resolved.get("desks") or {}
    desk_cards = "".join(_render_desk_card(dk, desks[dk]) for dk in DESK_ORDER if dk in desks)
    body = (
        f'<section class="pod-panel"><h2>کارنامه و OOS مغز مرکزی V{ver}</h2>{_render_scorecard_grid(resolved.get("scorecard") or {})}</section>'
        f'<section class="pod-panel"><h2>۵ میز تخصصی V{ver}</h2><div class="pod-desks">{desk_cards}</div></section>'
    )
    page = (
        f'<!doctype html><html lang="fa" dir="rtl"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>اتاق فرمان پادها — مغز مرکزی V{ver}</title><style>{_V4_POD_PAGE_CSS}{V4_QUAD_CHARTS_CSS}</style></head><body>'
        f'<div class="pod-shell" id="pod-scenarios-root" data-pod-data-url="{html.escape(data_url, quote=True)}">'
        f'<header class="pod-head"><div><span class="pod-kicker">مغز مرکزی V{ver} · هسته فریز‌شده</span><h1>اتاق فرمان ۵ میز و پادها</h1>'
        f'<p>{_esc(resolved.get("headline_fa"))}</p></div><div class="pod-actions">'
        f'<span class="pod-pill">تهران: {_esc(resolved.get("generated_at_tehran_fa"))}</span>'
        '<button type="button" class="pod-refresh" id="pod-refresh-btn">به‌روزرسانی</button>'
        f'<a class="pod-back" href="{html.escape(home_url, quote=True)}">بازگشت ↗</a></div></header>'
        f'<main id="pod-body">{quad}{body}</main></div>{_V4_POD_SCENARIOS_SCRIPT}<script>{V4_QUAD_CHARTS_JS}</script></body></html>'
    )
    return page.encode("utf-8")
