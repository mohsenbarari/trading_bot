"""Pure-stdlib read-only reader for the Phase 2B/2C Bubble Shadow SQLite ledger.

This module intentionally uses ONLY the Python standard library so the operator
web dashboard (`apps/coin_rate_estimator/live_server.py`, running under system
``python3``) can read isolated Shadow timeline data without pulling ML deps or
modifying any production runtime behavior.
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

DEFAULT_BUBBLE_SHADOW_DIR = Path(
    "/srv/trading-bot/market-data/research-models/bubble-pattern-lab-shadow"
)
DEFAULT_BUBBLE_SHADOW_LEDGER_PATH = DEFAULT_BUBBLE_SHADOW_DIR / "shadow_ledger.sqlite3"
DEFAULT_TA_SHADOW_DIR = Path(
    "/srv/trading-bot/market-data/research-models/ta-lab-shadow"
)
DEFAULT_TA_SHADOW_SNAPSHOT_PATH = DEFAULT_TA_SHADOW_DIR / "ta_shadow_latest_snapshot.json"
DEFAULT_TA_SHADOW_LEDGER_PATH = DEFAULT_TA_SHADOW_DIR / "ta_shadow_ledger.sqlite3"
DEFAULT_POD_ORCHESTRATOR_DIR = Path(
    "/srv/trading-bot/market-data/research-models/pod-orchestrator"
)
DEFAULT_POD_SIGNAL_BUS_PATH = DEFAULT_POD_ORCHESTRATOR_DIR / "signal_bus.sqlite3"
DEFAULT_POD_SCENARIO_LEDGER_PATH = DEFAULT_POD_ORCHESTRATOR_DIR / "scenario_ledger.sqlite3"
DEFAULT_POD_V3_EVAL_LEDGER_PATH = DEFAULT_POD_ORCHESTRATOR_DIR / "v3_eval_ledger.sqlite3"
DEFAULT_POD_V32_SHADOW_DIR = Path(
    "/srv/trading-bot/market-data/research-models/pod-v32-shadow"
)
DEFAULT_POD_V32_SHADOW_LEDGER_PATH = (
    DEFAULT_POD_V32_SHADOW_DIR / "v32_shadow_ledger.sqlite3"
)
DEFAULT_POD_V32_SOAK_STATUS_PATH = (
    DEFAULT_POD_V32_SHADOW_DIR / "v32_shadow_soak_status.json"
)
DEFAULT_OHLCV_DB_PATH = Path(
    "/srv/trading-bot/production-data/market-pipeline/snapshots/herat-abshodeh-ohlcv.sqlite3"
)
DEFAULT_PRIMARY_SNAPSHOT_PATH = Path(
    "/srv/trading-bot/production-data/market-pipeline/snapshots/latest-estimator-snapshot.json"
)

POD_STALE_PENDING_CUTOFF_SEC = 2700
POD_TIMELINE_HORIZONS: tuple[str, ...] = ("30m", "60m", "240m")
POD_PREDICTIVE_NAMES: tuple[str, ...] = (
    "pod_v2_no_news_baseline",
    "price_anchor_pod",
    "bubble_pod",
    "offer_microstructure_pod",
    "regime_time_pod",
    "cross_asset_leadlag_pod",
    "herat_pod",
    "structure_global_pod",
    "structure_global_pure_ta",
    "xau_cloud_news_pod",
    "global_macro_news_pod",
    "iran_news_pod",
)
POD_SERIES_ORDER: tuple[str, ...] = (
    "pod_v2_meta",
    "pod_v2_no_news_baseline",
    "pod_main_scenario",
    "pod_bubble_path",
    "pod_dollar_path",
    "price_anchor_pod",
    "bubble_pod",
    "offer_microstructure_pod",
    "regime_time_pod",
    "cross_asset_leadlag_pod",
    "herat_pod",
    "structure_global_pod",
    "structure_global_pure_ta",
    "xau_cloud_news_pod",
    "global_macro_news_pod",
    "iran_news_pod",
)
POD_CONFLICT_LABELS_FA: dict[str, str] = {
    "ALIGNED_BULL": "هم‌سویی صعودی",
    "ALIGNED_BEAR": "هم‌سویی نزولی",
    "DIVERGENCE_BUBBLE_UP_DOLLAR_DOWN": "واگرایی: حباب بالا / دلار پایین",
    "DIVERGENCE_BUBBLE_DOWN_DOLLAR_UP": "واگرایی: حباب پایین / دلار بالا",
    "NEUTRAL_RANGE": "رنج خنثی",
}
POD_V3_SERIES_ORDER: tuple[str, ...] = (
    "quant_core_4a",
    "brain_final_4b",
    "brain_plus_haiku",
    "brain_plus_luna",
    "brain_no_gemini_escalated",
    "xau_desk_fused",
    "herat_desk_fused",
    "bubble_with_offer_session",
    "v2_main_scenario",
    "p2_shadow",
    "unchanged_zero_dist",
)

POD_V32_SERIES_ORDER: tuple[str, ...] = (
    "V3.2",
    "V3.1",
    "B0_zero",
    "B0_mr",
    "H0",
    "X0",
    "Unchanged",
)
POD_V32_HORIZON_MINUTES: dict[int, str] = {30: "30m", 60: "60m", 240: "240m"}
#: Branches whose native target really IS the Abshodeh price (so a Toman/bps
#: price error is a genuine end-to-end forecast error).
#: The component desks/decompositions are deliberately excluded: their native
#: targets are XAU bps, Herat bps and Delta-Bubble bps, not the Abshodeh price.
ABSHODEH_NATIVE_V3_BRANCHES: frozenset[str] = frozenset(
    {
        "quant_core_4a",
        "brain_final_4b",
        "brain_plus_haiku",
        "brain_plus_luna",
        "brain_no_gemini_escalated",
        "v2_main_scenario",
        "p2_shadow",
        "unchanged_zero_dist",
    }
)

#: Deadband (bps) a directional call must clear to count as a hit when the
#: authoritative ``called_hit`` score row is unavailable.
POD_V3_DIRECTIONAL_DEADBAND_BPS: dict[str, float] = {"30m": 10.0, "60m": 15.0, "240m": 25.0}

POD_V3_DECISION_LABELS_FA: dict[str, str] = {
    "CALL_UP": "صعودی",
    "CALL_DOWN": "نزولی",
    "CALL_RANGE": "رنج قطعی",
    "ABSTAIN": "خودداری (سکوت)",
}

ALLOWED_HORIZONS: tuple[str, ...] = (
    "30m",
    "45m",
    "60m",
    "90m",
    "120m",
    "240m",
    "300m",
)
ALLOWED_MODELS: tuple[str, ...] = (
    "regime_ensemble_v2",
    "offer_seq_hybrid",
    "lgbm_spreads_plus_patterns",
    "lgbm_quote_spreads",
    "granite_ttm_finetuned",
    "past_state",
)
TEHRAN_TZ = timezone(timedelta(hours=3, minutes=30))

STATE_LABELS_FA: dict[str, str] = {
    "STABLE": "ثابت",
    "MORE_NEGATIVE": "منفی‌تر",
    "MORE_POSITIVE": "مثبت‌تر",
    "TOWARD_PARITY": "به سمت تعادل",
    "ENTER_POSITIVE": "ورود به مثبت",
    "ENTER_NEGATIVE": "ورود به منفی",
    "UNKNOWN": "نامشخص",
}
REGIME_LABELS_FA: dict[str, str] = {
    "BULL_CALM": "صعودی آرام",
    "RANGE_COMPRESSED": "رنج فشرده",
    "HIGH_VOL_BEAR": "پرنوسان / نزولی",
}
CONFLUENCE_LABELS_FA: dict[str, str] = {
    "ALIGNED": "هم‌سو (تایید دوگانه)",
    "CONFLICTED": "تعارض (خلاف جهت)",
    "NEUTRAL": "خنثی",
}
RISK_GATE_LABELS_FA: dict[str, str] = {
    "HIGH_CONFIDENCE": "اطمینان بالا (هم‌سو)",
    "NORMAL": "عادی",
    "CONFLICT_CAUTION": "احتیاط: تعارض حباب و دلار",
    "HIGH_VOL_CAUTION": "هشدار: رژیم پرنوسان",
    "OVERNIGHT_CAUTION": "احتیاط: افق شبانه ۴ ساعته",
}



def _bubble_toman_from_bps(parity_toman: float, bubble_bps: float) -> float:
    return float(parity_toman) * math.expm1(float(bubble_bps) / 10_000.0)


def _price_from_bubble_bps(parity_toman: float, bubble_bps: float) -> float:
    return float(parity_toman) * math.exp(float(bubble_bps) / 10_000.0)


def _gregorian_to_jalali(gy: int, gm: int, gd: int) -> tuple[int, int, int]:
    """Convert Gregorian date to Jalali (Persian) `(jy, jm, jd)` in pure stdlib."""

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


def _format_tehran_ts(epoch: int) -> dict[str, str]:
    dt = datetime.fromtimestamp(int(epoch), TEHRAN_TZ)
    jy, jm, jd = _gregorian_to_jalali(dt.year, dt.month, dt.day)
    time_s = f"{dt.hour:02d}:{dt.minute:02d}"
    date_j = f"{jy:04d}/{jm:02d}/{jd:02d}"
    return {
        "time": time_s,
        "date_jalali": date_j,
        "jalali_dt": f"{date_j} {time_s}",
        "iso_tehran": dt.strftime("%Y-%m-%d %H:%M"),
    }


def _resolve_ledger_path(ledger_path: Path | None) -> Path:
    if ledger_path is not None:
        return Path(ledger_path)
    env_val = os.environ.get("BUBBLE_LAB_SHADOW_LEDGER_PATH", "").strip()
    if env_val:
        return Path(env_val)
    return DEFAULT_BUBBLE_SHADOW_LEDGER_PATH


def _open_readonly_sqlite(
    path: Path, probe_sql: str = "SELECT 1 FROM shadow_predictions LIMIT 1"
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


def _resolve_ta_snapshot_path(snapshot_path: Path | None) -> Path:
    if snapshot_path is not None:
        return Path(snapshot_path)
    env_val = os.environ.get("TA_LAB_SHADOW_SNAPSHOT_PATH", "").strip()
    if env_val:
        return Path(env_val)
    return DEFAULT_TA_SHADOW_SNAPSHOT_PATH


def _resolve_ta_ledger_path(ledger_path: Path | None) -> Path:
    if ledger_path is not None:
        return Path(ledger_path)
    env_val = os.environ.get("TA_LAB_SHADOW_LEDGER_PATH", "").strip()
    if env_val:
        return Path(env_val)
    return DEFAULT_TA_SHADOW_LEDGER_PATH


def _resolve_pod_signal_bus_path(signal_bus_path: Path | None) -> Path:
    if signal_bus_path is not None:
        return Path(signal_bus_path)
    env_val = os.environ.get("POD_SIGNAL_BUS_PATH", "").strip()
    if env_val:
        return Path(env_val)
    dir_val = os.environ.get("POD_ORCHESTRATOR_DIR", "").strip()
    if dir_val:
        return Path(dir_val) / "signal_bus.sqlite3"
    return DEFAULT_POD_SIGNAL_BUS_PATH


def _resolve_pod_scenario_ledger_path(scenario_ledger_path: Path | None) -> Path:
    if scenario_ledger_path is not None:
        return Path(scenario_ledger_path)
    env_val = os.environ.get("POD_SCENARIO_LEDGER_PATH", "").strip()
    if env_val:
        return Path(env_val)
    dir_val = os.environ.get("POD_ORCHESTRATOR_DIR", "").strip()
    if dir_val:
        return Path(dir_val) / "scenario_ledger.sqlite3"
    return DEFAULT_POD_SCENARIO_LEDGER_PATH


def _resolve_pod_v3_eval_ledger_path(eval_ledger_path: Path | None) -> Path:
    if eval_ledger_path is not None:
        return Path(eval_ledger_path)
    env_val = os.environ.get("POD_V3_EVAL_LEDGER_PATH", "").strip()
    if env_val:
        return Path(env_val)
    dir_val = os.environ.get("POD_ORCHESTRATOR_DIR", "").strip()
    if dir_val:
        return Path(dir_val) / "v3_eval_ledger.sqlite3"
    return DEFAULT_POD_V3_EVAL_LEDGER_PATH


def _resolve_pod_v32_shadow_ledger_path(shadow_ledger_path: Path | None) -> Path:
    if shadow_ledger_path is not None:
        return Path(shadow_ledger_path)
    env_val = os.environ.get("POD_V32_SHADOW_LEDGER_PATH", "").strip()
    if env_val:
        return Path(env_val)
    dir_val = os.environ.get("POD_V32_SHADOW_DIR", "").strip()
    if dir_val:
        return Path(dir_val) / "v32_shadow_ledger.sqlite3"
    return DEFAULT_POD_V32_SHADOW_LEDGER_PATH


def _resolve_pod_v32_soak_status_path(
    soak_status_path: Path | None, resolved_ledger: Path
) -> Path:
    if soak_status_path is not None:
        return Path(soak_status_path)
    env_val = os.environ.get("POD_V32_SOAK_STATUS_PATH", "").strip()
    if env_val:
        return Path(env_val)
    if resolved_ledger == DEFAULT_POD_V32_SHADOW_LEDGER_PATH:
        return DEFAULT_POD_V32_SOAK_STATUS_PATH
    return resolved_ledger.parent / "v32_shadow_soak_status.json"


def _resolve_ohlcv_db_path(
    ohlcv_db_path: Path | None, *, ledger_path: Path | None = None
) -> Path | None:
    """Resolve the closed 5m OHLCV store, isolating temp-DB unit tests."""

    if ohlcv_db_path is not None:
        return Path(ohlcv_db_path)
    for env_key in ("POD_OHLCV_DB_PATH", "MARKET_OHLCV_DB_PATH"):
        env_val = os.environ.get(env_key, "").strip()
        if env_val:
            return Path(env_val)
    if ledger_path is not None:
        candidate = Path(ledger_path).parent / "herat-abshodeh-ohlcv.sqlite3"
        return candidate if candidate.exists() else None
    return DEFAULT_OHLCV_DB_PATH


def _resolve_primary_snapshot_path(
    primary_snapshot_path: Path | None, *, ledger_path: Path | None = None
) -> Path | None:
    """Resolve the live estimator snapshot path, isolating temp-DB tests."""

    if primary_snapshot_path is not None:
        return Path(primary_snapshot_path)
    if ledger_path is not None:
        return None
    env_val = os.environ.get("COIN_RATE_ESTIMATOR_PRIMARY_SNAPSHOT", "").strip()
    if env_val:
        return Path(env_val)
    return DEFAULT_PRIMARY_SNAPSHOT_PATH


def _load_live_abshodeh_quote(
    primary_snapshot_path: Path | None,
    ohlcv_db_path: Path | None,
    ohlcv_closes: Mapping[int, int],
    *,
    now_epoch: int,
) -> dict[str, Any] | None:
    """Resolve real-time melted gold quote: live snapshot -> in-progress bar -> closed bar."""

    now_ep = int(now_epoch)
    if primary_snapshot_path is not None and Path(primary_snapshot_path).exists():
        snap = _safe_read_json(Path(primary_snapshot_path))
        inputs = snap.get("inputs") if isinstance(snap, Mapping) else None
        if isinstance(inputs, list):
            for item in inputs:
                if not isinstance(item, Mapping):
                    continue
                if str(item.get("component") or "").strip().upper() != "MELTED_PAPER_TOMORROW":
                    continue
                if str(item.get("freshness") or "").strip().upper() != "FRESH":
                    continue
                val_f = _finite_float(item.get("point_value"))
                if val_f is None or val_f <= 0.0:
                    continue
                age_val = _finite_float(item.get("age_seconds"))
                if age_val is not None and age_val > 900.0:
                    continue
                quote_ep = now_ep
                occ_raw = str(item.get("occurred_at_utc") or "").strip()
                if occ_raw:
                    try:
                        occ_dt = datetime.fromisoformat(occ_raw.replace("Z", "+00:00"))
                        if occ_dt.tzinfo is None:
                            occ_dt = occ_dt.replace(tzinfo=timezone.utc)
                        quote_ep = int(occ_dt.timestamp())
                    except ValueError:
                        quote_ep = now_ep
                if abs(now_ep - quote_ep) > 900:
                    continue
                ts = _format_tehran_ts(quote_ep)
                return {
                    "price_toman": int(round(val_f)),
                    "epoch": int(quote_ep),
                    "time": ts["time"],
                    "date_jalali": ts["date_jalali"],
                    "jalali_dt": ts["jalali_dt"],
                    "source": "estimator_live_snapshot",
                    "age_sec": max(0, now_ep - int(quote_ep)),
                    "is_live": True,
                }

    if ohlcv_db_path is not None and Path(ohlcv_db_path).exists():
        try:
            conn = _open_readonly_sqlite(
                Path(ohlcv_db_path), "SELECT 1 FROM rollup_bars LIMIT 1"
            )
        except (OSError, sqlite3.Error):
            conn = None
        if conn is not None:
            row = None
            try:
                row = conn.execute(
                    """
                    SELECT bar_epoch, close FROM rollup_bars
                    WHERE timeframe = '5m' AND series_code = 'ABSHODEH_PAPER_TOMORROW'
                      AND bar_epoch <= ? AND bar_epoch + 300 > ?
                    ORDER BY bar_epoch DESC
                    LIMIT 1
                    """,
                    (now_ep, now_ep),
                ).fetchone()
            except (OSError, sqlite3.Error):
                row = None
            finally:
                conn.close()
            if row is not None:
                bar_ep_f = _finite_float(row[0])
                close_f = _finite_float(row[1])
                if bar_ep_f is not None and close_f is not None and close_f > 0.0:
                    ts = _format_tehran_ts(now_ep)
                    return {
                        "price_toman": int(round(close_f)),
                        "epoch": now_ep,
                        "time": ts["time"],
                        "date_jalali": ts["date_jalali"],
                        "jalali_dt": ts["jalali_dt"],
                        "source": "ohlcv_5m_in_progress",
                        "age_sec": max(0, now_ep - int(bar_ep_f)),
                        "is_live": True,
                    }

    if ohlcv_closes:
        max_ep = max(ohlcv_closes)
        ts = _format_tehran_ts(max_ep)
        return {
            "price_toman": int(ohlcv_closes[max_ep]),
            "epoch": int(max_ep),
            "time": ts["time"],
            "date_jalali": ts["date_jalali"],
            "jalali_dt": ts["jalali_dt"],
            "source": "ohlcv_5m_closed",
            "age_sec": max(0, now_ep - int(max_ep)),
            "is_live": False,
        }
    return None


def _build_actual_price_tape(
    ohlcv_closes: Mapping[int, int],
    live_quote: Mapping[str, Any] | None,
    *,
    min_epoch: int,
    max_epoch: int,
) -> list[dict[str, Any]]:
    """Build a continuous sorted tape of finalized 5m closes plus live tip."""

    tape: list[dict[str, Any]] = []
    lo = int(min_epoch)
    hi = int(max_epoch)
    for ep in sorted(ohlcv_closes):
        if ep < lo or ep > hi:
            continue
        px = ohlcv_closes.get(ep)
        if px is None or px <= 0:
            continue
        ts = _format_tehran_ts(int(ep))
        tape.append(
            {
                "epoch": int(ep),
                "time": ts["time"],
                "date_jalali": ts["date_jalali"],
                "jalali_dt": ts["jalali_dt"],
                "price_toman": int(px),
                "is_live": False,
            }
        )
    if isinstance(live_quote, Mapping) and bool(live_quote.get("is_live")):
        live_px = live_quote.get("price_toman")
        live_ep = live_quote.get("epoch")
        if (
            live_px is not None
            and live_ep is not None
            and int(live_px) > 0
            and int(live_ep) >= lo
        ):
            live_ep_i = int(live_ep)
            point = {
                "epoch": live_ep_i,
                "time": str(live_quote.get("time") or ""),
                "date_jalali": str(live_quote.get("date_jalali") or ""),
                "jalali_dt": str(live_quote.get("jalali_dt") or ""),
                "price_toman": int(live_px),
                "is_live": True,
            }
            if not tape or live_ep_i > int(tape[-1]["epoch"]):
                tape.append(point)
            elif live_ep_i == int(tape[-1]["epoch"]):
                tape[-1] = point
    return tape


def _load_closed_5m_abshodeh_closes(
    ohlcv_db_path: Path | None, *, min_close_epoch: int, max_close_epoch: int
) -> dict[int, int]:
    """Map already-closed 5m Abshodeh bar close epochs to integer Toman closes."""

    if ohlcv_db_path is None or not Path(ohlcv_db_path).exists():
        return {}
    try:
        conn = _open_readonly_sqlite(
            Path(ohlcv_db_path), "SELECT 1 FROM rollup_bars LIMIT 1"
        )
    except (OSError, sqlite3.Error):
        return {}
    try:
        rows = conn.execute(
            """
            SELECT bar_epoch, close FROM rollup_bars
            WHERE timeframe = '5m' AND series_code = 'ABSHODEH_PAPER_TOMORROW'
              AND bar_epoch >= ? AND bar_epoch <= ?
            ORDER BY bar_epoch ASC
            """,
            (int(min_close_epoch) - 300, int(max_close_epoch) - 300),
        ).fetchall()
    except (OSError, sqlite3.Error):
        return {}
    finally:
        conn.close()
    closes: dict[int, int] = {}
    for bar_ep, close_v in rows:
        if close_v is None:
            continue
        try:
            close_f = float(close_v)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(close_f) or close_f <= 0.0:
            continue
        close_epoch = int(bar_ep) + 300
        if close_epoch > int(max_close_epoch):
            continue
        closes[close_epoch] = int(round(close_f))
    return closes


def _lookup_closed_ohlcv_price(
    ohlcv_closes: Mapping[int, int] | None,
    primary_epoch: int | None,
    fallback_epoch: int | None = None,
) -> int | None:
    """Resolve a finalized closed 5m Abshodeh price by primary then fallback epoch."""

    if not ohlcv_closes:
        return None
    if primary_epoch is not None:
        val = ohlcv_closes.get(int(primary_epoch))
        if val is not None:
            return int(val)
    if fallback_epoch is not None:
        val = ohlcv_closes.get(int(fallback_epoch))
        if val is not None:
            return int(val)
    return None



def _first_param(query: Mapping[str, Sequence[str]] | None, key: str) -> str:
    if not query or key not in query:
        return ""
    vals = query[key]
    if not vals:
        return ""
    return str(vals[0]).strip()


def _safe_read_json(path: Path | None) -> dict[str, Any]:
    if path is None or not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _parse_int_hours(query: Mapping[str, Sequence[str]] | None) -> int:
    raw = _first_param(query, "hours")
    if not raw:
        return 48
    try:
        val = int(raw)
    except ValueError:
        return 48
    return max(6, min(168, val))


def load_bubble_shadow_tab_pills(
    ledger_path: Path | None = None,
    *,
    now_epoch: int | None = None,
) -> dict[str, Any]:
    """Return compact read-only telemetry for the workspace tab pill."""

    resolved = _resolve_ledger_path(ledger_path)
    if not resolved.exists():
        return {}
    try:
        conn = _open_readonly_sqlite(resolved)
    except (OSError, sqlite3.Error):
        return {}
    try:
        now_ep = int(now_epoch) if now_epoch is not None else int(time.time())
        cutoff_ep = now_ep - 48 * 3600
        row = conn.execute(
            """
            SELECT bar_end_epoch, horizon, parity_price_toman, pred_final_bps, sigma_bps
            FROM shadow_predictions
            WHERE is_pre_maturity = 1 AND model = 'regime_ensemble_v2' AND horizon = '30m'
            ORDER BY bar_end_epoch DESC
            LIMIT 1
            """
        ).fetchone()
        cnt = conn.execute(
            """
            SELECT COUNT(*),
                   SUM(CASE WHEN matured_at_utc IS NOT NULL THEN 1 ELSE 0 END)
            FROM shadow_predictions
            WHERE is_pre_maturity = 1 AND model = 'regime_ensemble_v2' AND horizon = '30m'
              AND bar_end_epoch >= ?
            """,
            (cutoff_ep,),
        ).fetchone()
    except sqlite3.Error:
        return {}
    finally:
        conn.close()

    total_48h = int(cnt[0] or 0) if cnt else 0
    matured_48h = int(cnt[1] or 0) if cnt else 0
    if not row:
        return {"available": False, "total_48h": total_48h, "matured_48h": matured_48h}
    bar_ep, horizon, parity, pred_final_bps, _sigma_bps = row
    pred_toman = int(round(_bubble_toman_from_bps(float(parity), float(pred_final_bps))))
    ts = _format_tehran_ts(int(bar_ep))
    return {
        "available": True,
        "horizon": str(horizon),
        "origin_time": ts["time"],
        "pred_bubble_toman": pred_toman,
        "total_48h": total_48h,
        "matured_48h": matured_48h,
    }


def _build_multi_model_payload(
    raw_rows: Sequence[Sequence[Any]],
    bar_prices: Mapping[int, tuple[float, float, float]],
    complementary_ta: Mapping[str, Any],
    horizon: str,
    *,
    ohlcv_closes: Mapping[int, int] | None = None,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, dict[str, Any]]]:
    """Assemble compact multi-model series and per-model summary stats."""

    ts_cache: dict[int, dict[str, str]] = {}
    closed_closes: Mapping[int, int] = ohlcv_closes or {}

    def _ts(ep: int) -> dict[str, str]:
        cached = ts_cache.get(ep)
        if cached is None:
            cached = _format_tehran_ts(ep)
            ts_cache[ep] = cached
        return cached

    by_model: dict[str, list[dict[str, Any]]] = {}
    stats_acc: dict[str, dict[str, Any]] = {}

    for row in raw_rows:
        (
            m_str,
            bar_ep,
            target_ep,
            crosses_ov,
            _start_bps,
            parity,
            abshodeh,
            pred_chg_bps,
            pred_fin_bps,
            sigma_bps,
            matured_utc,
            matched_ep,
            act_fin_bps,
            abs_err_bps,
            zero_err_bps,
            dir_hit,
        ) = row

        m_key = str(m_str)
        origin_ep_i = int(bar_ep)
        target_ep_i = int(target_ep)
        par_f = float(parity)
        absh_f = float(abshodeh)
        pred_fin_f = float(pred_fin_bps)
        pred_chg_f = float(pred_chg_bps)
        sig_f = float(sigma_bps)

        orig_ts = _ts(origin_ep_i)
        tgt_ts = _ts(target_ep_i)
        orig_bub_toman = int(round(absh_f - par_f))
        pred_bub_toman = int(round(_bubble_toman_from_bps(par_f, pred_fin_f)))
        pred_chg_toman = pred_bub_toman - orig_bub_toman
        pred_absh_toman = int(round(_price_from_bubble_bps(par_f, pred_fin_f)))
        sigma_toman = int(round(sig_f * par_f / 10_000.0))

        is_matured = matured_utc is not None and act_fin_bps is not None
        status = "matured" if is_matured else "pending"
        target_absh_toman: int | None = None
        act_bub_toman: int | None = None
        err_toman: int | None = None
        price_err_toman: int | None = None
        dir_hit_out: int | None = int(dir_hit) if dir_hit is not None else None

        acc = stats_acc.setdefault(
            m_key,
            {
                "matured_count": 0,
                "pending_count": 0,
                "errs_toman": [],
                "price_errs_toman": [],
                "errs_bps": [],
                "zero_bps": [],
                "dir_hits": [],
            },
        )

        if is_matured:
            acc["matured_count"] += 1
            t_lookup = bar_prices.get(int(matched_ep)) if matched_ep is not None else None
            target_par_f = t_lookup[1] if t_lookup is not None else par_f
            act_bub_toman = int(round(_bubble_toman_from_bps(target_par_f, float(act_fin_bps))))
            target_absh_toman = (
                int(round(t_lookup[0]))
                if t_lookup is not None
                else int(round(target_par_f + act_bub_toman))
            )
            closed_px = _lookup_closed_ohlcv_price(
                closed_closes,
                int(matched_ep) if matched_ep is not None else None,
                target_ep_i,
            )
            if closed_px is not None:
                target_absh_toman = closed_px
            err_toman = act_bub_toman - pred_bub_toman
            price_err_toman = target_absh_toman - pred_absh_toman
            acc["errs_toman"].append(abs(float(err_toman)))
            acc["price_errs_toman"].append(abs(float(price_err_toman)))
            if abs_err_bps is not None and math.isfinite(float(abs_err_bps)):
                acc["errs_bps"].append(float(abs_err_bps))
            if zero_err_bps is not None and math.isfinite(float(zero_err_bps)):
                acc["zero_bps"].append(float(zero_err_bps))
            if dir_hit_out is not None:
                acc["dir_hits"].append(dir_hit_out)
        else:
            acc["pending_count"] += 1

        by_model.setdefault(m_key, []).append(
            {
                "origin_epoch": origin_ep_i,
                "target_epoch": target_ep_i,
                "crosses_overnight": bool(crosses_ov),
                "status": status,
                "origin_time": orig_ts["time"],
                "origin_jalali": orig_ts["jalali_dt"],
                "target_time": tgt_ts["time"],
                "target_date_jalali": tgt_ts["date_jalali"],
                "target_jalali": tgt_ts["jalali_dt"],
                "origin_abshodeh_toman": int(round(absh_f)),
                "origin_bubble_toman": orig_bub_toman,
                "pred_abshodeh_toman": pred_absh_toman,
                "pred_bubble_toman": pred_bub_toman,
                "pred_change_toman": pred_chg_toman,
                "pred_final_bps": round(pred_fin_f, 2),
                "pred_change_bps": round(pred_chg_f, 2),
                "sigma_toman": sigma_toman,
                "target_abshodeh_toman": target_absh_toman,
                "actual_bubble_toman": act_bub_toman,
                "error_toman": err_toman,
                "price_error_toman": price_err_toman,
                "dir_hit": dir_hit_out,
            }
        )

    ordered_series: dict[str, list[dict[str, Any]]] = {}
    ordered_summary: dict[str, dict[str, Any]] = {}
    model_order = list(ALLOWED_MODELS) + [k for k in by_model if k not in ALLOWED_MODELS]
    for m_key in model_order:
        pts_m = by_model.get(m_key)
        if not pts_m:
            continue
        ordered_series[m_key] = pts_m
        acc = stats_acc[m_key]
        errs_t = acc["errs_toman"]
        price_errs_t = acc["price_errs_toman"]
        errs_b = acc["errs_bps"]
        zero_b = acc["zero_bps"]
        hits = acc["dir_hits"]
        latest = max(pts_m, key=lambda p: (int(p["origin_epoch"]), int(p["target_epoch"])))
        sum_zero = sum(zero_b)
        ordered_summary[m_key] = {
            "total_points": len(pts_m),
            "matured_count": int(acc["matured_count"]),
            "pending_count": int(acc["pending_count"]),
            "mae_toman": int(round(sum(errs_t) / len(errs_t))) if errs_t else None,
            "price_mae_toman": int(round(sum(price_errs_t) / len(price_errs_t)))
            if price_errs_t
            else None,
            "mae_bps": round(sum(errs_b) / len(errs_b), 2) if errs_b else None,
            "skill_pct": round(100.0 * (1.0 - (sum(errs_b) / sum_zero)), 2)
            if errs_b and sum_zero > 0.0
            else None,
            "dir_acc": round(sum(hits) / len(hits), 3) if hits else None,
            "latest_pred_abshodeh_toman": latest["pred_abshodeh_toman"],
            "latest_pred_bubble_toman": latest["pred_bubble_toman"],
            "latest_pred_change_toman": latest["pred_change_toman"],
            "latest_target_time": latest["target_time"],
            "latest_target_epoch": latest["target_epoch"],
        }

    if isinstance(complementary_ta, Mapping) and complementary_ta.get("available"):
        by_h = complementary_ta.get("joint_series_by_horizon")
        joint_rows = by_h.get(horizon) if isinstance(by_h, Mapping) else None
        if isinstance(joint_rows, list) and joint_rows:
            j_errs = [abs(float(r["joint_err_toman"])) for r in joint_rows if r.get("joint_err_toman") is not None]
            z_errs = [abs(float(r["zero_err_toman"])) for r in joint_rows if r.get("zero_err_toman") is not None]
            j_hits = [int(r["joint_dir_hit"]) for r in joint_rows if r.get("joint_dir_hit") is not None]
            j_matured = sum(1 for r in joint_rows if r.get("status") == "matured")
            j_pending = len(joint_rows) - j_matured
            j_latest = max(
                joint_rows,
                key=lambda r: (int(r.get("origin_epoch") or 0), int(r.get("target_epoch") or 0)),
            )
            n_skill = min(len(j_errs), len(z_errs))
            sum_z = sum(z_errs[:n_skill]) if n_skill else 0.0
            ordered_summary["joint_ta"] = {
                "total_points": len(joint_rows),
                "matured_count": j_matured,
                "pending_count": j_pending,
                "price_mae_toman": int(round(sum(j_errs) / len(j_errs))) if j_errs else None,
                "skill_pct": round(100.0 * (1.0 - (sum(j_errs[:n_skill]) / sum_z)), 2)
                if n_skill and sum_z > 0.0
                else None,
                "dir_acc": round(sum(j_hits) / len(j_hits), 3) if j_hits else None,
                "latest_pred_abshodeh_toman": j_latest.get("joint_pred_toman"),
                "latest_pred_change_toman": j_latest.get("joint_change_toman"),
                "latest_target_time": j_latest.get("target_time") or "",
                "latest_target_epoch": j_latest.get("target_epoch"),
            }

    return ordered_series, ordered_summary


def build_bubble_shadow_timeline_document(
    query: Mapping[str, Sequence[str]] | None = None,
    *,
    ledger_path: Path | None = None,
    meta_path: Path | None = None,
    live_vs_prod_path: Path | None = None,
    now_epoch: int | None = None,
    ta_snapshot_path: Path | None = None,
    ta_ledger_path: Path | None = None,
    pod_signal_bus_path: Path | None = None,
    pod_scenario_ledger_path: Path | None = None,
    pod_v3_eval_ledger_path: Path | None = None,
    pod_v32_shadow_ledger_path: Path | None = None,
    pod_v32_soak_status_path: Path | None = None,
    ohlcv_db_path: Path | None = None,
    primary_snapshot_path: Path | None = None,
) -> dict[str, Any]:
    """Build the 48-hour (or configurable 6-168h) Bubble Shadow timeline JSON payload."""

    raw_horizon = _first_param(query, "horizon")
    horizon = raw_horizon if raw_horizon in ALLOWED_HORIZONS else "30m"
    raw_model = _first_param(query, "model")
    model = raw_model if raw_model in ALLOWED_MODELS else "regime_ensemble_v2"
    hours = _parse_int_hours(query)

    resolved_ledger = _resolve_ledger_path(ledger_path)
    resolved_meta = meta_path or (resolved_ledger.parent / "shadow_bundle_meta.json")
    resolved_lvp = live_vs_prod_path or (resolved_ledger.parent / "live_vs_prod_report.json")
    now_ep = int(now_epoch) if now_epoch is not None else int(time.time())
    cutoff_ep = now_ep - hours * 3600
    isolation_ledger = (
        ledger_path
        or pod_scenario_ledger_path
        or pod_v3_eval_ledger_path
        or pod_v32_shadow_ledger_path
    )
    resolved_ohlcv_db = _resolve_ohlcv_db_path(
        ohlcv_db_path, ledger_path=isolation_ledger
    )
    ohlcv_closes = _load_closed_5m_abshodeh_closes(
        resolved_ohlcv_db,
        min_close_epoch=cutoff_ep - 86_400,
        max_close_epoch=now_ep,
    )
    resolved_primary_snap = _resolve_primary_snapshot_path(
        primary_snapshot_path, ledger_path=isolation_ledger
    )
    live_abshodeh = _load_live_abshodeh_quote(
        resolved_primary_snap,
        resolved_ohlcv_db,
        ohlcv_closes,
        now_epoch=now_ep,
    )
    actual_price_tape = _build_actual_price_tape(
        ohlcv_closes,
        live_abshodeh,
        min_epoch=cutoff_ep - 3_600,
        max_epoch=now_ep,
    )
    complementary_ta = load_complementary_ta_block(
        ta_snapshot_path,
        ta_ledger_path,
        hours=hours,
        now_epoch=now_ep,
        ohlcv_closes=ohlcv_closes,
    )
    pod_models = load_pod_timeline_block(
        pod_signal_bus_path,
        pod_scenario_ledger_path,
        hours=hours,
        now_epoch=now_ep,
        ohlcv_db_path=ohlcv_db_path,
        ohlcv_closes=ohlcv_closes,
    )
    pod_v3_models = load_pod_v3_timeline_block(
        pod_v3_eval_ledger_path,
        hours=hours,
        now_epoch=now_ep,
        ohlcv_db_path=ohlcv_db_path,
        ohlcv_closes=ohlcv_closes,
    )
    pod_v32_models = load_pod_v32_timeline_block(
        pod_v32_shadow_ledger_path,
        soak_status_path=pod_v32_soak_status_path,
        hours=hours,
        now_epoch=now_ep,
        ohlcv_db_path=ohlcv_db_path,
        ohlcv_closes=ohlcv_closes,
    )

    if not resolved_ledger.exists():
        return {
            "available": False,
            "error": "دفتر ثبت مدل Shadow هنوز ایجاد نشده است.",
            "now_epoch": now_ep,
            "live_abshodeh": live_abshodeh,
            "actual_price_tape": actual_price_tape,
            "horizon": horizon,
            "model": model,
            "hours": hours,
            "allowed_horizons": list(ALLOWED_HORIZONS),
            "allowed_models": list(ALLOWED_MODELS),
            "points": [],
            "multi_model_series": {},
            "multi_model_summary": {},
            "latest_horizons": [],
            "summary": {},
            "complementary_ta": complementary_ta,
            "pod_models": pod_models,
            "pod_v3_models": pod_v3_models,
            "pod_v32_models": pod_v32_models,
        }

    conn = _open_readonly_sqlite(resolved_ledger)
    try:
        rows = conn.execute(
            """
            SELECT bar_end_epoch, horizon, minutes, model, bundle_id,
                   target_epoch, crosses_overnight, start_bubble_bps,
                   parity_price_toman, abshodeh_price_toman,
                   pred_change_bps, pred_final_bps, sigma_bps,
                   prob_stable, prob_more_negative, prob_more_positive, prob_toward_parity,
                   predicted_state, matured_at_utc, matched_bar_epoch,
                   actual_final_bps, actual_change_bps, actual_state,
                   abs_error_bps, zero_abs_error_bps, dir_hit, brier_score
            FROM shadow_predictions
            WHERE is_pre_maturity = 1
              AND model = ?
              AND horizon = ?
              AND bar_end_epoch >= ?
            ORDER BY target_epoch ASC, bar_end_epoch ASC
            """,
            (model, horizon, cutoff_ep),
        ).fetchall()

        price_rows = conn.execute(
            """
            SELECT DISTINCT bar_end_epoch, abshodeh_price_toman, parity_price_toman, start_bubble_bps
            FROM shadow_predictions
            WHERE bar_end_epoch >= ?
            """,
            (cutoff_ep - 86_400,),
        ).fetchall()
        bar_prices: dict[int, tuple[float, float, float]] = {
            int(ep): (float(absh), float(par), float(sbps))
            for ep, absh, par, sbps in price_rows
        }

        latest_horizon_rows = conn.execute(
            """
            SELECT bar_end_epoch, horizon, minutes, target_epoch, crosses_overnight,
                   start_bubble_bps, parity_price_toman, abshodeh_price_toman,
                   pred_change_bps, pred_final_bps, sigma_bps, predicted_state,
                   prob_toward_parity, prob_more_negative, prob_more_positive, prob_stable
            FROM shadow_predictions
            WHERE is_pre_maturity = 1
              AND model = ?
              AND bar_end_epoch = (
                  SELECT MAX(bar_end_epoch)
                  FROM shadow_predictions
                  WHERE is_pre_maturity = 1 AND model = ?
              )
            ORDER BY minutes ASC
            """,
            (model, model),
        ).fetchall()

        offer_seq_horizon_rows = conn.execute(
            """
            SELECT horizon, parity_price_toman, abshodeh_price_toman,
                   pred_change_bps, pred_final_bps
            FROM shadow_predictions
            WHERE is_pre_maturity = 1
              AND model = 'offer_seq_hybrid'
              AND bar_end_epoch = (
                  SELECT MAX(bar_end_epoch)
                  FROM shadow_predictions
                  WHERE is_pre_maturity = 1 AND model = 'offer_seq_hybrid'
              )
            """
        ).fetchall()

        multi_rows = conn.execute(
            """
            SELECT model, bar_end_epoch, target_epoch, crosses_overnight,
                   start_bubble_bps, parity_price_toman, abshodeh_price_toman,
                   pred_change_bps, pred_final_bps, sigma_bps,
                   matured_at_utc, matched_bar_epoch, actual_final_bps,
                   abs_error_bps, zero_abs_error_bps, dir_hit
            FROM shadow_predictions
            WHERE is_pre_maturity = 1
              AND horizon = ?
              AND bar_end_epoch >= ?
            ORDER BY model ASC, target_epoch ASC, bar_end_epoch ASC
            """,
            (horizon, cutoff_ep),
        ).fetchall()

        run_row = conn.execute(
            """
            SELECT run_id, finished_at_utc, status, bundle_id, latest_bar_epoch,
                   offers_total, quotes_total, inserted_rows, settled_rows
            FROM shadow_runs
            ORDER BY run_id DESC
            LIMIT 1
            """
        ).fetchone()
    finally:
        conn.close()

    joint_lookup: dict[tuple[int, str], dict[str, Any]] = {}
    if isinstance(complementary_ta, Mapping) and complementary_ta.get("available"):
        by_horizon = complementary_ta.get("joint_series_by_horizon")
        if isinstance(by_horizon, Mapping):
            for _h_key, j_rows in by_horizon.items():
                if not isinstance(j_rows, list):
                    continue
                for jp in j_rows:
                    if isinstance(jp, dict) and jp.get("origin_epoch") is not None:
                        joint_lookup[(int(jp["origin_epoch"]), str(jp.get("horizon") or _h_key))] = jp
        for jp in complementary_ta.get("joint_points") or []:
            if isinstance(jp, dict) and jp.get("origin_epoch") is not None:
                joint_lookup.setdefault((int(jp["origin_epoch"]), str(jp.get("horizon") or "")), jp)

    points: list[dict[str, Any]] = []
    matured_errs_toman: list[float] = []
    matured_zero_toman: list[float] = []
    matured_errs_bps: list[float] = []
    matured_zero_bps: list[float] = []
    dir_hits: list[int] = []
    briers: list[float] = []

    for row in rows:
        (
            bar_ep,
            h_str,
            minutes_i,
            _m_str,
            bundle_id,
            target_ep,
            crosses_ov,
            start_bps,
            parity,
            abshodeh,
            pred_chg_bps,
            pred_fin_bps,
            sigma_bps,
            p_st,
            p_mn,
            p_mp,
            p_tp,
            pred_state,
            matured_utc,
            matched_ep,
            act_fin_bps,
            act_chg_bps,
            act_state,
            abs_err_bps,
            zero_err_bps,
            dir_hit,
            brier_val,
        ) = row

        origin_ep_i = int(bar_ep)
        target_ep_i = int(target_ep)
        par_f = float(parity)
        absh_f = float(abshodeh)
        pred_fin_f = float(pred_fin_bps)
        pred_chg_f = float(pred_chg_bps)
        sig_f = float(sigma_bps)

        orig_ts = _format_tehran_ts(origin_ep_i)
        tgt_ts = _format_tehran_ts(target_ep_i)
        orig_bub_toman = int(round(absh_f - par_f))
        pred_bub_toman = int(round(_bubble_toman_from_bps(par_f, pred_fin_f)))
        pred_chg_toman = pred_bub_toman - orig_bub_toman
        pred_absh_toman = int(round(_price_from_bubble_bps(par_f, pred_fin_f)))
        sigma_toman = int(round(sig_f * par_f / 10_000.0))

        is_matured = matured_utc is not None and act_fin_bps is not None
        status = "matured" if is_matured else "pending"

        target_absh_toman: int | None = None
        target_par_toman: int | None = None
        act_bub_toman: int | None = None
        act_fin_out: float | None = None
        act_chg_out: float | None = None
        act_state_out: str | None = None
        act_state_fa: str | None = None
        err_toman: int | None = None
        abs_err_toman: int | None = None
        abs_err_bps_out: float | None = None
        zero_err_bps_out: float | None = None
        dir_hit_out: int | None = int(dir_hit) if dir_hit is not None else None
        brier_out: float | None = (
            round(float(brier_val), 4)
            if brier_val is not None and math.isfinite(float(brier_val))
            else None
        )

        if is_matured:
            act_fin_out = round(float(act_fin_bps), 2)
            act_chg_out = round(float(act_chg_bps), 2) if act_chg_bps is not None else None
            act_state_out = str(act_state or "UNKNOWN")
            act_state_fa = STATE_LABELS_FA.get(act_state_out, act_state_out)
            t_lookup = bar_prices.get(int(matched_ep)) if matched_ep is not None else None
            target_par_f = t_lookup[1] if t_lookup is not None else par_f
            target_par_toman = int(round(target_par_f))
            act_bub_toman = int(round(_bubble_toman_from_bps(target_par_f, float(act_fin_bps))))
            target_absh_toman = (
                int(round(t_lookup[0]))
                if t_lookup is not None
                else int(round(target_par_f + act_bub_toman))
            )
            closed_px = _lookup_closed_ohlcv_price(
                ohlcv_closes,
                int(matched_ep) if matched_ep is not None else None,
                target_ep_i,
            )
            if closed_px is not None:
                target_absh_toman = closed_px
            err_toman = act_bub_toman - pred_bub_toman
            abs_err_toman = abs(err_toman)
            if abs_err_bps is not None and math.isfinite(float(abs_err_bps)):
                abs_err_bps_out = round(float(abs_err_bps), 2)
                matured_errs_bps.append(float(abs_err_bps))
            if zero_err_bps is not None and math.isfinite(float(zero_err_bps)):
                zero_err_bps_out = round(float(zero_err_bps), 2)
                matured_zero_bps.append(float(zero_err_bps))
            matured_errs_toman.append(float(abs_err_toman))
            matured_zero_toman.append(abs(float(act_bub_toman - orig_bub_toman)))
            if dir_hit_out is not None:
                dir_hits.append(dir_hit_out)
            if brier_out is not None:
                briers.append(brier_out)

        pred_state_s = str(pred_state)
        points.append(
            {
                "origin_epoch": origin_ep_i,
                "target_epoch": target_ep_i,
                "matched_bar_epoch": int(matched_ep) if matched_ep is not None else None,
                "horizon": str(h_str),
                "minutes": int(minutes_i),
                "bundle_id": str(bundle_id),
                "crosses_overnight": bool(crosses_ov),
                "status": status,
                "origin_time": orig_ts["time"],
                "origin_jalali": orig_ts["jalali_dt"],
                "target_time": tgt_ts["time"],
                "target_date_jalali": tgt_ts["date_jalali"],
                "target_jalali": tgt_ts["jalali_dt"],
                "origin_abshodeh_toman": int(round(absh_f)),
                "origin_parity_toman": int(round(par_f)),
                "origin_bubble_bps": round(float(start_bps), 2),
                "origin_bubble_toman": orig_bub_toman,
                "pred_change_bps": round(pred_chg_f, 2),
                "pred_final_bps": round(pred_fin_f, 2),
                "pred_bubble_toman": pred_bub_toman,
                "pred_change_toman": pred_chg_toman,
                "pred_abshodeh_toman": pred_absh_toman,
                "sigma_bps": round(sig_f, 2),
                "sigma_toman": sigma_toman,
                "predicted_state": pred_state_s,
                "predicted_state_fa": STATE_LABELS_FA.get(pred_state_s, pred_state_s),
                "prob_toward_parity": round(float(p_tp), 3),
                "prob_more_negative": round(float(p_mn), 3),
                "prob_more_positive": round(float(p_mp), 3),
                "prob_stable": round(float(p_st), 3),
                "target_abshodeh_toman": target_absh_toman,
                "target_parity_toman": target_par_toman,
                "actual_bubble_toman": act_bub_toman,
                "actual_final_bps": act_fin_out,
                "actual_change_bps": act_chg_out,
                "actual_state": act_state_out,
                "actual_state_fa": act_state_fa,
                "error_toman": err_toman,
                "abs_error_toman": abs_err_toman,
                "abs_error_bps": abs_err_bps_out,
                "zero_abs_error_bps": zero_err_bps_out,
                "dir_hit": dir_hit_out,
                "brier_score": brier_out,
                "joint": joint_lookup.get((origin_ep_i, str(h_str)))
                if model == "regime_ensemble_v2"
                else None,
            }
        )

    latest_point = max(points, key=lambda p: p["origin_epoch"]) if points else None
    matured_points = [p for p in points if p["status"] == "matured"]
    pending_points = [p for p in points if p["status"] == "pending"]
    latest_matured = (
        max(matured_points, key=lambda p: p["target_epoch"]) if matured_points else None
    )

    mae_bps = (
        round(sum(matured_errs_bps) / len(matured_errs_bps), 2)
        if matured_errs_bps
        else None
    )
    zero_mae_bps = (
        round(sum(matured_zero_bps) / len(matured_zero_bps), 2)
        if matured_zero_bps
        else None
    )
    skill_pct = (
        round(100.0 * (1.0 - (sum(matured_errs_bps) / sum(matured_zero_bps))), 2)
        if matured_errs_bps and sum(matured_zero_bps) > 0.0
        else None
    )
    mae_toman = (
        int(round(sum(matured_errs_toman) / len(matured_errs_toman)))
        if matured_errs_toman
        else None
    )
    zero_mae_toman = (
        int(round(sum(matured_zero_toman) / len(matured_zero_toman)))
        if matured_zero_toman
        else None
    )
    toman_saved = (
        int(zero_mae_toman - mae_toman)
        if mae_toman is not None and zero_mae_toman is not None
        else None
    )
    dir_acc = (
        round(sum(dir_hits) / len(dir_hits), 3) if dir_hits else None
    )
    t_brier = (
        round(sum(briers) / len(briers), 4) if briers else None
    )

    offer_seq_by_horizon: dict[str, tuple[int, int, float]] = {}
    for o_h, o_par, o_absh, o_chg_bps, o_fin_bps in offer_seq_horizon_rows:
        if o_par is None or o_absh is None or o_fin_bps is None or o_chg_bps is None:
            continue
        o_par_f = float(o_par)
        o_absh_f = float(o_absh)
        o_orig_bub = int(round(o_absh_f - o_par_f))
        o_pred_bub = int(round(_bubble_toman_from_bps(o_par_f, float(o_fin_bps))))
        offer_seq_by_horizon[str(o_h)] = (
            o_pred_bub,
            o_pred_bub - o_orig_bub,
            round(float(o_chg_bps), 2),
        )

    latest_horizons: list[dict[str, Any]] = []
    for lr in latest_horizon_rows:
        (
            l_bar_ep,
            l_h,
            l_min,
            l_tgt_ep,
            l_ov,
            l_start_bps,
            l_par,
            l_absh,
            l_pred_chg,
            l_pred_fin,
            l_sig,
            l_state,
            l_tp,
            l_mn,
            l_mp,
            l_st,
        ) = lr
        l_par_f = float(l_par)
        l_absh_f = float(l_absh)
        l_tgt_ts = _format_tehran_ts(int(l_tgt_ep))
        l_orig_ts = _format_tehran_ts(int(l_bar_ep))
        l_state_s = str(l_state)
        l_orig_bub = int(round(l_absh_f - l_par_f))
        l_pred_bub = int(round(_bubble_toman_from_bps(l_par_f, float(l_pred_fin))))
        o_cmp = offer_seq_by_horizon.get(str(l_h))
        latest_horizons.append(
            {
                "horizon": str(l_h),
                "minutes": int(l_min),
                "origin_epoch": int(l_bar_ep),
                "origin_jalali": l_orig_ts["jalali_dt"],
                "target_epoch": int(l_tgt_ep),
                "target_time": l_tgt_ts["time"],
                "target_jalali": l_tgt_ts["jalali_dt"],
                "crosses_overnight": bool(l_ov),
                "origin_bubble_toman": l_orig_bub,
                "origin_bubble_bps": round(float(l_start_bps), 2),
                "pred_bubble_toman": l_pred_bub,
                "pred_change_toman": l_pred_bub - l_orig_bub,
                "pred_final_bps": round(float(l_pred_fin), 2),
                "pred_change_bps": round(float(l_pred_chg), 2),
                "sigma_toman": int(round(float(l_sig) * l_par_f / 10_000.0)),
                "predicted_state": l_state_s,
                "predicted_state_fa": STATE_LABELS_FA.get(l_state_s, l_state_s),
                "prob_toward_parity": round(float(l_tp), 3),
                "prob_more_negative": round(float(l_mn), 3),
                "prob_more_positive": round(float(l_mp), 3),
                "prob_stable": round(float(l_st), 3),
                "offer_seq_pred_bubble_toman": o_cmp[0] if o_cmp is not None else None,
                "offer_seq_pred_change_toman": o_cmp[1] if o_cmp is not None else None,
                "offer_seq_pred_change_bps": o_cmp[2] if o_cmp is not None else None,
            }
        )

    latest_run: dict[str, Any] = {}
    if run_row:
        r_ep = run_row[4]
        latest_run = {
            "run_id": int(run_row[0]),
            "finished_at_utc": str(run_row[1]),
            "finished_tehran_jalali": _format_tehran_ts(int(datetime.fromisoformat(str(run_row[1]).replace("Z", "+00:00")).timestamp()))["jalali_dt"]
            if run_row[1]
            else "",
            "status": str(run_row[2]),
            "bundle_id": str(run_row[3]),
            "latest_bar_epoch": int(r_ep) if r_ep is not None else None,
            "latest_bar_jalali": _format_tehran_ts(int(r_ep))["jalali_dt"] if r_ep is not None else "",
            "offers_total": int(run_row[5]) if run_row[5] is not None else None,
            "quotes_total": int(run_row[6]) if run_row[6] is not None else None,
            "inserted_rows": int(run_row[7] or 0),
            "settled_rows": int(run_row[8] or 0),
        }

    bundle_meta = _safe_read_json(resolved_meta)
    lvp = _safe_read_json(resolved_lvp)
    promo = lvp.get("promotion_readiness") if isinstance(lvp.get("promotion_readiness"), dict) else {}

    span_hours = (
        round((points[-1]["target_epoch"] - points[0]["origin_epoch"]) / 3600.0, 1)
        if len(points) >= 2
        else 0.0
    )

    multi_model_series, multi_model_summary = _build_multi_model_payload(
        multi_rows, bar_prices, complementary_ta, horizon, ohlcv_closes=ohlcv_closes
    )

    return {
        "available": True,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "now_epoch": now_ep,
        "live_abshodeh": live_abshodeh,
        "actual_price_tape": actual_price_tape,
        "horizon": horizon,
        "model": model,
        "hours": hours,
        "allowed_horizons": list(ALLOWED_HORIZONS),
        "allowed_models": list(ALLOWED_MODELS),
        "points": points,
        "multi_model_series": multi_model_series,
        "multi_model_summary": multi_model_summary,
        "latest_horizons": latest_horizons,
        "latest_run": latest_run,
        "bundle_id": str(bundle_meta.get("bundle_id") or latest_run.get("bundle_id") or ""),
        "promotion_readiness": promo,
        "complementary_ta": complementary_ta,
        "pod_models": pod_models,
        "pod_v3_models": pod_v3_models,
        "pod_v32_models": pod_v32_models,
        "distinct_tehran_days": int(lvp.get("distinct_tehran_days") or 0),
        "summary": {
            "total_points": len(points),
            "matured_count": len(matured_points),
            "pending_count": len(pending_points),
            "span_hours": span_hours,
            "mae_bps": mae_bps,
            "zero_mae_bps": zero_mae_bps,
            "skill_pct": skill_pct,
            "mae_toman": mae_toman,
            "zero_mae_toman": zero_mae_toman,
            "toman_saved": toman_saved,
            "dir_acc": dir_acc,
            "dir_n": len(dir_hits),
            "transition_brier": t_brier,
            "latest_point": latest_point,
            "latest_matured_point": latest_matured,
            "first_origin_jalali": points[0]["origin_jalali"] if points else "",
            "last_target_jalali": points[-1]["target_jalali"] if points else "",
        },
    }


def _aggregate_joint_metrics(rows: Sequence[Sequence[Any]]) -> dict[str, Any]:
    """Pure-stdlib Toman MAE / skill / direction aggregation for joint rows."""

    bubble_errs = [abs(float(row[0])) for row in rows if row[0] is not None]
    joint_errs = [abs(float(row[1])) for row in rows if row[1] is not None]
    zero_errs = [abs(float(row[2])) for row in rows if row[2] is not None]
    bubble_hits = [int(row[3]) for row in rows if row[3] is not None]
    joint_hits = [int(row[4]) for row in rows if row[4] is not None]
    n = min(len(bubble_errs), len(joint_errs), len(zero_errs))
    if n <= 0:
        return {
            "n": 0,
            "bubble_mae_toman": None,
            "joint_mae_toman": None,
            "zero_mae_toman": None,
            "bubble_skill_pct": None,
            "joint_skill_pct": None,
            "bubble_dir_acc": None,
            "joint_dir_acc": None,
        }
    bubble_mae = sum(bubble_errs) / n
    joint_mae = sum(joint_errs) / n
    zero_mae = sum(zero_errs) / n
    return {
        "n": n,
        "bubble_mae_toman": int(round(bubble_mae)),
        "joint_mae_toman": int(round(joint_mae)),
        "zero_mae_toman": int(round(zero_mae)),
        "bubble_skill_pct": (
            round(100.0 * (1.0 - bubble_mae / zero_mae), 2)
            if zero_mae > 0.0
            else None
        ),
        "joint_skill_pct": (
            round(100.0 * (1.0 - joint_mae / zero_mae), 2)
            if zero_mae > 0.0
            else None
        ),
        "bubble_dir_acc": (
            round(sum(bubble_hits) / len(bubble_hits), 3) if bubble_hits else None
        ),
        "joint_dir_acc": (
            round(sum(joint_hits) / len(joint_hits), 3) if joint_hits else None
        ),
    }


def _safe_int_diff(lhs: Any, rhs: Any) -> int | None:
    if lhs is None or rhs is None:
        return None
    try:
        a = float(lhs)
        b = float(rhs)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(a) and math.isfinite(b)):
        return None
    return int(round(a - b))


def _format_joint_latest(point: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(point)
    origin = point.get("origin_epoch")
    target = point.get("target_epoch")
    if origin is not None:
        origin_ts = _format_tehran_ts(int(origin))
        out["origin_jalali"] = origin_ts["jalali_dt"]
        out["origin_time"] = origin_ts["time"]
    else:
        out["origin_jalali"] = ""
        out["origin_time"] = ""
    if target is not None:
        target_ts = _format_tehran_ts(int(target))
        out["target_jalali"] = target_ts["jalali_dt"]
        out["target_time"] = target_ts["time"]
        out["target_date_jalali"] = target_ts["date_jalali"]
    else:
        out["target_jalali"] = ""
        out["target_time"] = ""
        out["target_date_jalali"] = ""
    out["joint_change_toman"] = _safe_int_diff(
        point.get("joint_pred_toman"), point.get("origin_abshodeh_toman")
    )
    out["bubble_change_toman"] = _safe_int_diff(
        point.get("bubble_only_pred_toman"), point.get("origin_abshodeh_toman")
    )
    out["ta_adjustment_toman"] = _safe_int_diff(
        point.get("joint_pred_toman"), point.get("bubble_only_pred_toman")
    )
    regime = str(point.get("herat_regime") or "")
    out["herat_regime_fa"] = point.get("herat_regime_fa") or REGIME_LABELS_FA.get(
        regime, regime
    )
    confluence = str(point.get("confluence_state") or "")
    out["confluence_fa"] = point.get("confluence_fa") or CONFLUENCE_LABELS_FA.get(
        confluence, confluence
    )
    risk = str(point.get("risk_gate_status") or "")
    out["risk_gate_fa"] = point.get("risk_gate_fa") or RISK_GATE_LABELS_FA.get(
        risk, risk
    )
    return out



def load_complementary_ta_block(
    ta_snapshot_path: Path | None = None,
    ta_ledger_path: Path | None = None,
    *,
    hours: int = 48,
    now_epoch: int | None = None,
    ohlcv_closes: Mapping[int, int] | None = None,
) -> dict[str, Any]:
    """Read-only complementary TA block for Tab 4 (always pure stdlib, fail-open)."""

    snapshot_path = _resolve_ta_snapshot_path(ta_snapshot_path)
    ledger_path = _resolve_ta_ledger_path(ta_ledger_path)
    snapshot = _safe_read_json(snapshot_path)
    now_ep = int(now_epoch) if now_epoch is not None else int(time.time())
    window_hours = max(6, min(168, int(hours)))

    joint_scoreboard: dict[str, Any] = {
        "window_hours": window_hours,
        "horizons": {
            "60m": {
                "all": _aggregate_joint_metrics([]),
                "intraday": _aggregate_joint_metrics([]),
            },
            "240m": {
                "all": _aggregate_joint_metrics([]),
                "intraday": _aggregate_joint_metrics([]),
            },
        },
        "all": {
            "all": _aggregate_joint_metrics([]),
            "intraday": _aggregate_joint_metrics([]),
        },
    }
    all_joint_points: list[dict[str, Any]] = []
    if ledger_path.exists():
        try:
            conn = _open_readonly_sqlite(
                ledger_path, "SELECT 1 FROM joint_shadow_predictions LIMIT 1"
            )
        except (OSError, sqlite3.Error):
            conn = None
        if conn is not None:
            settled: list[Any] = []
            try:
                cutoff = now_ep - window_hours * 3600
                recent = conn.execute(
                    """
                    SELECT origin_epoch, horizon, minutes, target_epoch,
                           crosses_overnight, origin_abshodeh_toman,
                           origin_parity_toman, start_bubble_bps,
                           bubble_pred_change_bps, bubble_only_pred_toman,
                           herat_rule_bps, herat_ens_bps, herat_regime,
                           ta_fx_bps, joint_pred_toman, joint_pred_ret_bps,
                           confluence_state, risk_gate_status, combination_tag,
                           matured_at_utc, matched_target_epoch,
                           actual_abshodeh_toman, bubble_err_toman,
                           joint_err_toman, zero_err_toman, bubble_dir_hit,
                           joint_dir_hit
                    FROM joint_shadow_predictions
                    WHERE origin_epoch >= ?
                    ORDER BY origin_epoch DESC
                    LIMIT 600
                    """,
                    (cutoff,),
                ).fetchall()
                for row in recent:
                    all_joint_points.append(
                        _format_joint_point_row(row, ohlcv_closes=ohlcv_closes)
                    )
                settled = conn.execute(
                    """
                    SELECT horizon, crosses_overnight, bubble_err_toman,
                           joint_err_toman, zero_err_toman, bubble_dir_hit,
                           joint_dir_hit
                    FROM joint_shadow_predictions
                    WHERE matured_at_utc IS NOT NULL AND target_epoch >= ?
                    """,
                    (cutoff,),
                ).fetchall()
            except sqlite3.Error:
                settled = []
            finally:
                conn.close()
            joint_scoreboard["horizons"] = _joint_scoreboard_by_horizon(settled)
            joint_scoreboard["all"] = {
                "all": _aggregate_joint_metrics([row[2:7] for row in settled]),
                "intraday": _aggregate_joint_metrics(
                    [row[2:7] for row in settled if int(row[1]) == 0]
                ),
            }


    available = bool(snapshot) and bool(
        snapshot.get("assets") or snapshot.get("joint_latest")
    )
    if not available:
        return {"available": False}

    assets_raw = snapshot.get("assets")
    assets_out: dict[str, Any] = {}
    if isinstance(assets_raw, dict):
        for key, entry in assets_raw.items():
            if not isinstance(entry, dict):
                continue
            timestamp = entry.get("timestamp")
            updated = (
                _format_tehran_ts(int(timestamp))["jalali_dt"]
                if timestamp is not None
                else ""
            )
            regime = str(entry.get("regime") or "")
            assets_out[str(key)] = {
                "asset": entry.get("asset") or str(key).split("|")[0],
                "timeframe": entry.get("timeframe")
                or (str(key).split("|")[1] if "|" in str(key) else ""),
                "updated_jalali": updated,
                "latest_close": entry.get("latest_close"),
                "regime": regime,
                "regime_fa": entry.get("regime_fa")
                or REGIME_LABELS_FA.get(regime, regime),
                "trend_state": entry.get("trend_state"),
                "rsi_14": entry.get("rsi_14"),
                "support_zones": list(entry.get("support_zones") or [])[:3],
                "resistance_zones": list(entry.get("resistance_zones") or [])[:3],
            }

    joint_series_by_horizon: dict[str, list[dict[str, Any]]] = {
        horizon: sorted(
            [pt for pt in all_joint_points if pt.get("horizon") == horizon],
            key=lambda item: (int(item["target_epoch"]), int(item["origin_epoch"])),
        )
        for horizon in ("60m", "240m")
    }
    joint_points = all_joint_points[:80]

    joint_latest_out = [
        _format_joint_latest(point)
        for point in (snapshot.get("joint_latest") or [])
        if isinstance(point, Mapping)
    ]
    generated_epoch = snapshot.get("generated_at_epoch")
    return {
        "available": True,
        "bundle_id": str(snapshot.get("bundle_id") or ""),
        "generated_at_epoch": int(generated_epoch)
        if generated_epoch is not None
        else None,
        "generated_at_jalali": (
            _format_tehran_ts(int(generated_epoch))["jalali_dt"]
            if generated_epoch is not None
            else ""
        ),
        "assets": assets_out,
        "joint_latest": joint_latest_out,
        "joint_scoreboard": joint_scoreboard,
        "joint_points": joint_points,
        "joint_series_by_horizon": joint_series_by_horizon,
    }


def _format_joint_point_row(
    row: Sequence[Any], *, ohlcv_closes: Mapping[int, int] | None = None
) -> dict[str, Any]:
    origin_ep = int(row[0])
    target_ep = int(row[3])
    origin_ts = _format_tehran_ts(origin_ep)
    target_ts = _format_tehran_ts(target_ep)
    matured = row[19] is not None
    origin_absh_f = float(row[5])
    bubble_pred_f = float(row[9])
    joint_pred_f = float(row[14])
    actual_absh_i = int(round(float(row[21]))) if row[21] is not None else None
    if matured and ohlcv_closes:
        closed_px = _lookup_closed_ohlcv_price(
            ohlcv_closes,
            int(row[20]) if row[20] is not None else None,
            target_ep,
        )
        if closed_px is not None:
            actual_absh_i = closed_px
    return {
        "origin_epoch": origin_ep,
        "target_epoch": target_ep,
        "horizon": str(row[1]),
        "minutes": int(row[2]),
        "crosses_overnight": bool(row[4]),
        "status": "matured" if matured else "pending",
        "origin_time": origin_ts["time"],
        "origin_jalali": origin_ts["jalali_dt"],
        "target_time": target_ts["time"],
        "target_date_jalali": target_ts["date_jalali"],
        "target_jalali": target_ts["jalali_dt"],
        "origin_abshodeh_toman": int(round(origin_absh_f)),
        "origin_parity_toman": int(round(float(row[6]))),
        "start_bubble_bps": round(float(row[7]), 2),
        "bubble_pred_change_bps": round(float(row[8]), 2),
        "bubble_only_pred_toman": int(round(bubble_pred_f)),
        "bubble_change_toman": int(round(bubble_pred_f - origin_absh_f)),
        "herat_rule_bps": round(float(row[10]), 2),
        "herat_ens_bps": round(float(row[11]), 2),
        "herat_regime": str(row[12]),
        "herat_regime_fa": REGIME_LABELS_FA.get(str(row[12]), str(row[12])),
        "ta_fx_bps": round(float(row[13]), 2),
        "ta_adjustment_toman": int(round(joint_pred_f - bubble_pred_f)),
        "joint_pred_toman": int(round(joint_pred_f)),
        "joint_change_toman": int(round(joint_pred_f - origin_absh_f)),
        "joint_pred_ret_bps": round(float(row[15]), 2),
        "confluence_state": str(row[16]),
        "confluence_fa": CONFLUENCE_LABELS_FA.get(str(row[16]), str(row[16])),
        "risk_gate_status": str(row[17]),
        "risk_gate_fa": RISK_GATE_LABELS_FA.get(str(row[17]), str(row[17])),
        "combination_tag": str(row[18]),
        "matured_at_utc": row[19],
        "matched_target_epoch": int(row[20]) if row[20] is not None else None,
        "actual_abshodeh_toman": actual_absh_i,
        "bubble_err_toman": float(row[22]) if row[22] is not None else None,
        "joint_err_toman": float(row[23]) if row[23] is not None else None,
        "zero_err_toman": float(row[24]) if row[24] is not None else None,
        "bubble_dir_hit": int(row[25]) if row[25] is not None else None,
        "joint_dir_hit": int(row[26]) if row[26] is not None else None,
    }


def _joint_scoreboard_by_horizon(rows: Sequence[Sequence[Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for horizon in ("60m", "240m"):
        horizon_rows = [row for row in rows if str(row[0]) == horizon]
        intraday = [row for row in horizon_rows if int(row[1]) == 0]
        out[horizon] = {
            "all": _aggregate_joint_metrics([row[2:7] for row in horizon_rows]),
            "intraday": _aggregate_joint_metrics([row[2:7] for row in intraday]),
        }
    return out



def load_ta_sr_overlay_for_series(
    series_code: str, *, ta_snapshot_path: Path | None = None
) -> dict[str, Any]:
    """Resolve the latest TA S/R overlay for one chart series (fail-open)."""

    code = str(series_code or "").strip()
    upper = code.upper()
    if upper == "XAUUSD":
        asset = "XAUUSD"
    elif upper.startswith("HERAT"):
        asset = "HERAT_PAPER_TOMORROW"
    else:
        asset = "ABSHODEH_PAPER_TOMORROW"

    empty = {
        "available": False,
        "series_code": code,
        "support_zones": [],
        "resistance_zones": [],
    }
    snapshot = _safe_read_json(_resolve_ta_snapshot_path(ta_snapshot_path))
    assets = snapshot.get("assets") if isinstance(snapshot.get("assets"), dict) else {}
    entry: dict[str, Any] | None = None
    timeframe = ""
    for candidate_tf in ("1h", "15m"):
        candidate = assets.get(f"{asset}|{candidate_tf}")
        if isinstance(candidate, dict):
            entry = candidate
            timeframe = candidate_tf
            break
    if entry is None:
        return empty

    timestamp = entry.get("timestamp")
    regime = str(entry.get("regime") or "")
    return {
        "available": True,
        "asset": str(entry.get("asset") or asset),
        "timeframe": str(entry.get("timeframe") or timeframe),
        "updated_jalali": (
            _format_tehran_ts(int(timestamp))["jalali_dt"]
            if timestamp is not None
            else ""
        ),
        "regime": regime,
        "regime_fa": entry.get("regime_fa") or REGIME_LABELS_FA.get(regime, regime),
        "trend_state": entry.get("trend_state"),
        "rsi_14": entry.get("rsi_14"),
        "support_zones": list(entry.get("support_zones") or [])[:3],
        "resistance_zones": list(entry.get("resistance_zones") or [])[:3],
        "latest_close": entry.get("latest_close"),
    }


def _pod_toman_from_bps(origin_toman: float, pred_bps: float) -> int:
    bps_f = max(-800.0, min(800.0, float(pred_bps)))
    return int(round(float(origin_toman) * math.exp(bps_f / 10_000.0)))


def _pod_bps_from_price(origin_toman: float, target_toman: float) -> float:
    if origin_toman <= 0.0 or target_toman <= 0.0:
        return 0.0
    return round(10_000.0 * math.log(float(target_toman) / float(origin_toman)), 2)


def load_pod_timeline_block(
    signal_bus_path: Path | None = None,
    scenario_ledger_path: Path | None = None,
    *,
    hours: int = 48,
    now_epoch: int | None = None,
    ohlcv_db_path: Path | None = None,
    ohlcv_closes: Mapping[int, int] | None = None,
) -> dict[str, Any]:
    """Read-only Pod V2 multi-horizon timeline + per-pod diff vs Meta (pure stdlib)."""

    now_ep = int(now_epoch) if now_epoch is not None else int(time.time())
    window_hours = max(6, min(168, int(hours)))
    cutoff_ep = now_ep - window_hours * 3600

    empty: dict[str, Any] = {
        "available": False,
        "window_hours": window_hours,
        "allowed_horizons": list(POD_TIMELINE_HORIZONS),
        "series_order": list(POD_SERIES_ORDER),
        "horizons": {},
    }

    ledger_path = _resolve_pod_scenario_ledger_path(scenario_ledger_path)
    bus_path = _resolve_pod_signal_bus_path(signal_bus_path)
    if not ledger_path.exists():
        return empty
    if ohlcv_closes is None:
        ohlcv_closes = _load_closed_5m_abshodeh_closes(
            _resolve_ohlcv_db_path(ohlcv_db_path, ledger_path=scenario_ledger_path),
            min_close_epoch=cutoff_ep - 86_400,
            max_close_epoch=now_ep,
        )

    scenario_rows: list[Any] = []
    try:
        s_conn = _open_readonly_sqlite(
            ledger_path, "SELECT 1 FROM scenario_forecasts LIMIT 1"
        )
    except (OSError, sqlite3.Error):
        return empty

    try:
        scenario_rows = s_conn.execute(
            """
            SELECT tick_epoch, horizon, target_epoch, crosses_overnight,
                   origin_abshodeh_toman, anchor_price_toman,
                   bubble_only_price_toman, dollar_implied_price_toman,
                   main_target_toman, main_p10_toman, main_p90_toman,
                   conflict_state, consensus_direction,
                   prob_main, prob_alt, prob_risk,
                   matured_at_utc, actual_abshodeh_toman, matched_bar_epoch,
                   scenario_brier, main_hit, anchor_abs_err_toman, zero_abs_err_toman,
                   winning_scenario_id
            FROM scenario_forecasts
            WHERE horizon IN ('30m', '60m', '240m')
              AND tick_epoch >= ?
            ORDER BY target_epoch ASC, tick_epoch ASC
            LIMIT 1200
            """,
            (cutoff_ep,),
        ).fetchall()
    except sqlite3.Error:
        scenario_rows = []
    finally:
        s_conn.close()

    if not scenario_rows:
        return empty

    min_tick = min(int(row[0]) for row in scenario_rows)
    signal_index: dict[tuple[int, str, str], tuple[float, float, str, str]] = {}
    if bus_path.exists():
        try:
            b_conn = _open_readonly_sqlite(
                bus_path, "SELECT 1 FROM pod_signals LIMIT 1"
            )
        except (OSError, sqlite3.Error):
            b_conn = None
        if b_conn is not None:
            try:
                placeholders = ",".join("?" for _ in POD_PREDICTIVE_NAMES)
                sig_rows = b_conn.execute(
                    f"""
                    SELECT tick_epoch, horizon, pod_name, pred_bps, pred_toman, status, regime
                    FROM pod_signals
                    WHERE tick_epoch >= ?
                      AND horizon IN ('30m', '60m', '240m')
                      AND pod_name IN ({placeholders})
                      AND status IN ('OK', 'MARKET_CLOSED', 'STALE', 'DEGRADED')
                    """,
                    (min_tick, *POD_PREDICTIVE_NAMES),
                ).fetchall()
                for t_ep, h_str, p_name, p_bps, p_tom, st, reg in sig_rows:
                    signal_index[(int(t_ep), str(h_str), str(p_name))] = (
                        float(p_bps),
                        float(p_tom),
                        str(st),
                        str(reg),
                    )
            except sqlite3.Error:
                pass
            finally:
                b_conn.close()

    ts_cache: dict[int, dict[str, str]] = {}

    def _ts(ep: int) -> dict[str, str]:
        cached = ts_cache.get(ep)
        if cached is None:
            cached = _format_tehran_ts(ep)
            ts_cache[ep] = cached
        return cached

    horizon_series: dict[str, dict[str, list[dict[str, Any]]]] = {
        h: {} for h in POD_TIMELINE_HORIZONS
    }
    horizon_stats: dict[str, dict[str, dict[str, Any]]] = {
        h: {} for h in POD_TIMELINE_HORIZONS
    }
    horizon_board: dict[str, dict[str, Any]] = {
        h: {
            "total_ticks": 0,
            "matured_count": 0,
            "pending_count": 0,
            "closed_count": 0,
            "briers": [],
            "hits": [],
            "meta_errs": [],
            "zero_errs": [],
            "latest_conflict_state": "",
            "latest_conflict_fa": "",
            "latest_tick_jalali": "",
            "latest_tick_epoch": 0,
        }
        for h in POD_TIMELINE_HORIZONS
    }

    for row in scenario_rows:
        (
            t_ep_raw,
            h_raw,
            tgt_ep_raw,
            ov_raw,
            origin_raw,
            anchor_raw,
            bubble_only_raw,
            dollar_imp_raw,
            main_tgt_raw,
            p10_raw,
            p90_raw,
            conflict_raw,
            consensus_raw,
            prob_m_raw,
            prob_a_raw,
            prob_r_raw,
            matured_utc,
            actual_raw,
            matched_bar_raw,
            brier_raw,
            main_hit_raw,
            anchor_err_raw,
            zero_err_raw,
            winning_raw,
        ) = row

        h_str = str(h_raw)
        if h_str not in horizon_series:
            continue
        origin_f = float(origin_raw or 0.0)
        if origin_f <= 0.0 or not math.isfinite(origin_f):
            continue
        tick_ep = int(t_ep_raw)
        target_ep = int(tgt_ep_raw)
        orig_ts = _ts(tick_ep)
        tgt_ts = _ts(target_ep)
        origin_i = int(round(origin_f))

        meta_f = float(anchor_raw or origin_f)
        if meta_f <= 0.0 or not math.isfinite(meta_f):
            meta_f = origin_f
        meta_i = int(round(meta_f))
        conflict_s = str(conflict_raw or "NEUTRAL_RANGE")
        conflict_fa = POD_CONFLICT_LABELS_FA.get(conflict_s, conflict_s)

        is_matured = matured_utc is not None and actual_raw is not None and float(actual_raw) > 0.0
        is_closed = (not is_matured) and (
            str(winning_raw or "").upper() == "MARKET_CLOSED"
            or matured_utc is not None
            or target_ep <= now_ep - POD_STALE_PENDING_CUTOFF_SEC
        )
        hb = horizon_board[h_str]
        if is_closed:
            hb["closed_count"] += 1
            continue
        status = "matured" if is_matured else "pending"
        actual_i = int(round(float(actual_raw))) if is_matured else None
        matched_bar_i = int(matched_bar_raw) if matched_bar_raw is not None else None
        if is_matured and matched_bar_i is not None and ohlcv_closes:
            closed_px = ohlcv_closes.get(matched_bar_i)
            if closed_px is not None and matched_bar_i <= now_ep:
                actual_i = int(closed_px)
        zero_err = (
            abs(float(zero_err_raw))
            if is_matured and zero_err_raw is not None and math.isfinite(float(zero_err_raw))
            else (abs(float(actual_i - origin_i)) if is_matured and actual_i is not None else None)
        )

        hb["total_ticks"] += 1
        if tick_ep >= hb["latest_tick_epoch"]:
            hb["latest_tick_epoch"] = tick_ep
            hb["latest_tick_jalali"] = orig_ts["jalali_dt"]
            hb["latest_conflict_state"] = conflict_s
            hb["latest_conflict_fa"] = conflict_fa
        if is_matured:
            hb["matured_count"] += 1
            if brier_raw is not None and math.isfinite(float(brier_raw)):
                hb["briers"].append(float(brier_raw))
            if main_hit_raw is not None:
                hb["hits"].append(int(main_hit_raw))
            m_err = (
                abs(float(anchor_err_raw))
                if anchor_err_raw is not None and math.isfinite(float(anchor_err_raw))
                else (abs(float(actual_i - meta_i)) if actual_i is not None else None)
            )
            if m_err is not None:
                hb["meta_errs"].append(m_err)
            if zero_err is not None:
                hb["zero_errs"].append(zero_err)
        else:
            hb["pending_count"] += 1

        def _append_pt(
            series_id: str,
            pred_price_i: int,
            pred_bps_val: float,
            extra: Mapping[str, Any] | None = None,
        ) -> None:
            chg = pred_price_i - origin_i
            diff_meta = pred_price_i - meta_i
            p_err = (actual_i - pred_price_i) if is_matured and actual_i is not None else None
            d_hit: int | None = None
            if is_matured and actual_i is not None:
                act_chg = actual_i - origin_i
                if act_chg != 0 and chg != 0:
                    d_hit = 1 if ((chg > 0 and act_chg > 0) or (chg < 0 and act_chg < 0)) else 0
            pt: dict[str, Any] = {
                "origin_epoch": tick_ep,
                "target_epoch": target_ep,
                "matched_bar_epoch": matched_bar_i,
                "crosses_overnight": bool(ov_raw),
                "status": status,
                "origin_time": orig_ts["time"],
                "origin_jalali": orig_ts["jalali_dt"],
                "target_time": tgt_ts["time"],
                "target_date_jalali": tgt_ts["date_jalali"],
                "target_jalali": tgt_ts["jalali_dt"],
                "origin_abshodeh_toman": origin_i,
                "pred_abshodeh_toman": pred_price_i,
                "pred_change_toman": chg,
                "diff_vs_meta_toman": diff_meta,
                "pred_bps": round(float(pred_bps_val), 2),
                "actual_abshodeh_toman": actual_i,
                "price_error_toman": p_err,
                "dir_hit": d_hit,
            }
            if extra:
                pt.update(extra)
            horizon_series[h_str].setdefault(series_id, []).append(pt)
            st_acc = horizon_stats[h_str].setdefault(
                series_id,
                {"matured": 0, "pending": 0, "errs": [], "zero_errs": [], "hits": []},
            )
            if is_matured:
                st_acc["matured"] += 1
                if p_err is not None:
                    st_acc["errs"].append(abs(float(p_err)))
                if zero_err is not None:
                    st_acc["zero_errs"].append(float(zero_err))
                if d_hit is not None:
                    st_acc["hits"].append(d_hit)
            else:
                st_acc["pending"] += 1

        meta_extra = {
            "p10_toman": int(round(float(p10_raw))) if p10_raw and float(p10_raw) > 0 else None,
            "p90_toman": int(round(float(p90_raw))) if p90_raw and float(p90_raw) > 0 else None,
            "conflict_state": conflict_s,
            "conflict_fa": conflict_fa,
            "consensus_direction": str(consensus_raw or "RANGE"),
            "prob_main": round(float(prob_m_raw), 3) if prob_m_raw is not None else None,
            "prob_alt": round(float(prob_a_raw), 3) if prob_a_raw is not None else None,
            "prob_risk": round(float(prob_r_raw), 3) if prob_r_raw is not None else None,
            "scenario_brier": round(float(brier_raw), 4) if is_matured and brier_raw is not None else None,
            "main_hit": int(main_hit_raw) if is_matured and main_hit_raw is not None else None,
        }
        _append_pt("pod_v2_meta", meta_i, _pod_bps_from_price(origin_f, meta_f), meta_extra)

        for sid, raw_val in (
            ("pod_main_scenario", main_tgt_raw),
            ("pod_bubble_path", bubble_only_raw),
            ("pod_dollar_path", dollar_imp_raw),
        ):
            val_f = float(raw_val or 0.0)
            if val_f > 0.0 and math.isfinite(val_f):
                _append_pt(sid, int(round(val_f)), _pod_bps_from_price(origin_f, val_f))

        for pod_name in POD_PREDICTIVE_NAMES:
            sig = signal_index.get((tick_ep, h_str, pod_name))
            if sig is None:
                continue
            p_bps, p_tom, sig_status, sig_regime = sig
            if not math.isfinite(p_bps):
                continue
            if (
                pod_name in ("price_anchor_pod", "pod_v2_no_news_baseline")
                and math.isfinite(p_tom)
                and 0.9 * origin_f <= p_tom <= 1.1 * origin_f
            ):
                pod_price_i = int(round(p_tom))
            else:
                pod_price_i = _pod_toman_from_bps(origin_f, p_bps)
            _append_pt(
                pod_name,
                pod_price_i,
                p_bps,
                {"pod_status": sig_status, "pod_regime": sig_regime},
            )

    horizons_out: dict[str, Any] = {}
    any_data = False
    for h_str in POD_TIMELINE_HORIZONS:
        raw_series = horizon_series[h_str]
        if not raw_series:
            continue
        any_data = True
        ordered_ser: dict[str, list[dict[str, Any]]] = {}
        ordered_sum: dict[str, dict[str, Any]] = {}
        for sid in POD_SERIES_ORDER:
            pts = raw_series.get(sid)
            if not pts:
                continue
            ordered_ser[sid] = pts
            acc = horizon_stats[h_str][sid]
            errs = acc["errs"]
            z_errs = acc["zero_errs"]
            hits = acc["hits"]
            n_sk = min(len(errs), len(z_errs))
            sum_z = sum(z_errs[:n_sk]) if n_sk else 0.0
            latest = max(pts, key=lambda p: (int(p["origin_epoch"]), int(p["target_epoch"])))
            ordered_sum[sid] = {
                "total_points": len(pts),
                "matured_count": int(acc["matured"]),
                "pending_count": int(acc["pending"]),
                "price_mae_toman": int(round(sum(errs) / len(errs))) if errs else None,
                "skill_pct": (
                    round(100.0 * (1.0 - sum(errs[:n_sk]) / sum_z), 2)
                    if n_sk and sum_z > 0.0
                    else None
                ),
                "dir_acc": round(sum(hits) / len(hits), 3) if hits else None,
                "latest_pred_abshodeh_toman": latest["pred_abshodeh_toman"],
                "latest_pred_change_toman": latest["pred_change_toman"],
                "latest_diff_vs_meta_toman": latest["diff_vs_meta_toman"],
                "latest_pred_bps": latest["pred_bps"],
                "latest_target_time": latest["target_time"],
                "latest_target_epoch": latest["target_epoch"],
            }
        hb = horizon_board[h_str]
        n_m = len(hb["meta_errs"])
        n_z = min(n_m, len(hb["zero_errs"]))
        m_sum_z = sum(hb["zero_errs"][:n_z]) if n_z else 0.0
        meta_mae = int(round(sum(hb["meta_errs"]) / n_m)) if n_m else None
        zero_mae = int(round(m_sum_z / n_z)) if n_z else None
        horizons_out[h_str] = {
            "series": ordered_ser,
            "summary": ordered_sum,
            "scoreboard": {
                "total_ticks": int(hb["total_ticks"]),
                "matured_count": int(hb["matured_count"]),
                "pending_count": int(hb["pending_count"]),
                "closed_count": int(hb["closed_count"]),
                "meta_mae_toman": meta_mae,
                "zero_mae_toman": zero_mae,
                "meta_skill_pct": (
                    round(100.0 * (1.0 - sum(hb["meta_errs"][:n_z]) / m_sum_z), 2)
                    if n_z and m_sum_z > 0.0
                    else None
                ),
                "mean_brier": (
                    round(sum(hb["briers"]) / len(hb["briers"]), 4)
                    if hb["briers"]
                    else None
                ),
                "main_hit_rate": (
                    round(sum(hb["hits"]) / len(hb["hits"]), 3) if hb["hits"] else None
                ),
                "latest_conflict_state": hb["latest_conflict_state"],
                "latest_conflict_fa": hb["latest_conflict_fa"],
                "latest_tick_jalali": hb["latest_tick_jalali"],
            },
        }

    if not any_data:
        return empty
    return {
        "available": True,
        "window_hours": window_hours,
        "allowed_horizons": list(POD_TIMELINE_HORIZONS),
        "series_order": list(POD_SERIES_ORDER),
        "horizons": horizons_out,
    }


def _finite_float(value: Any) -> float | None:
    """Return finite float or None (rejects bool/None/NaN/Inf)."""

    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return num if math.isfinite(num) else None


def _safe_json_obj(raw: Any) -> dict[str, Any]:
    if not raw or not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


def _mean_or_none(values: Sequence[float], digits: int) -> float | None:
    if not values:
        return None
    return round(sum(values) / len(values), digits)


def load_pod_v3_timeline_block(
    eval_ledger_path: Path | None = None,
    *,
    hours: int = 48,
    now_epoch: int | None = None,
    ohlcv_db_path: Path | None = None,
    ohlcv_closes: Mapping[int, int] | None = None,
) -> dict[str, Any]:
    """Read-only Pod V3.1 multi-horizon timeline from ``v3_eval_ledger.sqlite3`` (pure stdlib)."""

    now_ep = int(now_epoch) if now_epoch is not None else int(time.time())
    window_hours = max(6, min(168, int(hours)))
    cutoff_ep = now_ep - window_hours * 3600

    empty: dict[str, Any] = {
        "available": False,
        "window_hours": window_hours,
        "allowed_horizons": list(POD_TIMELINE_HORIZONS),
        "series_order": list(POD_V3_SERIES_ORDER),
        "horizons": {},
    }

    resolved_path = _resolve_pod_v3_eval_ledger_path(eval_ledger_path)
    if not resolved_path.exists():
        return empty
    if ohlcv_closes is None:
        ohlcv_closes = _load_closed_5m_abshodeh_closes(
            _resolve_ohlcv_db_path(ohlcv_db_path, ledger_path=eval_ledger_path),
            min_close_epoch=cutoff_ep - 86_400,
            max_close_epoch=now_ep,
        )

    try:
        conn = _open_readonly_sqlite(resolved_path, "SELECT 1 FROM eval_ticks LIMIT 1")
    except (OSError, sqlite3.Error):
        return empty

    tick_rows: list[Any] = []
    pred_index: dict[tuple[int, str, str], tuple[Any, ...]] = {}
    score_index: dict[tuple[int, str, str], tuple[Any, ...]] = {}
    try:
        tick_rows = conn.execute(
            """
            SELECT t.tick_epoch, t.horizon, t.origin_bar_epoch, t.target_epoch,
                   t.crosses_overnight, t.origin_abshodeh_toman, t.market_regime,
                   t.xau_state, t.herat_state, t.tehran_state,
                   o.status, o.abshodeh_status, o.actual_abshodeh_toman,
                   o.actual_abshodeh_log_bps, o.abshodeh_event,
                   o.matched_abshodeh_bar_epoch
            FROM eval_ticks t
            LEFT JOIN eval_outcomes o
              ON t.tick_epoch = o.tick_epoch AND t.horizon = o.horizon
            WHERE t.horizon IN ('30m', '60m', '240m')
              AND t.tick_epoch >= ?
            ORDER BY t.target_epoch ASC, t.tick_epoch ASC
            LIMIT 1600
            """,
            (cutoff_ep,),
        ).fetchall()
        if not tick_rows:
            return empty
        min_tick = min(int(r[0]) for r in tick_rows)
        placeholders = ",".join("?" for _ in POD_V3_SERIES_ORDER)
        pred_rows = conn.execute(
            f"""
            SELECT tick_epoch, horizon, branch_id, decision_state, abstain_reason,
                   p10_bps, p50_bps, p90_bps, prob_up, prob_range, prob_down,
                   confidence, meta_json
            FROM eval_branch_predictions
            WHERE tick_epoch >= ?
              AND horizon IN ('30m', '60m', '240m')
              AND branch_id IN ({placeholders})
              AND available = 1
              AND p50_bps IS NOT NULL
            """,
            (min_tick, *POD_V3_SERIES_ORDER),
        ).fetchall()
        for prow in pred_rows:
            pred_index[(int(prow[0]), str(prow[1]), str(prow[2]))] = prow
        try:
            score_rows = conn.execute(
                f"""
                SELECT tick_epoch, horizon, branch_id, native_err_bps,
                       native_winkler_80_bps, native_in_band_80,
                       native_event_brier, called_hit, abstained
                FROM eval_branch_scores
                WHERE tick_epoch >= ?
                  AND horizon IN ('30m', '60m', '240m')
                  AND branch_id IN ({placeholders})
                """,
                (min_tick, *POD_V3_SERIES_ORDER),
            ).fetchall()
            for srow in score_rows:
                score_index[(int(srow[0]), str(srow[1]), str(srow[2]))] = srow
        except sqlite3.Error:
            score_index = {}
    except sqlite3.Error:
        return empty
    finally:
        conn.close()

    # Keep only ticks where calibrated quant_core_4a is available, and deduplicate
    # multiple ticks within the same 5-minute (origin_bar_epoch, target_epoch) bar.
    deduped: dict[tuple[str, int, int], tuple[Any, ...]] = {}
    for row in tick_rows:
        t_ep = int(row[0])
        h_str = str(row[1])
        if h_str not in POD_TIMELINE_HORIZONS:
            continue
        origin_f = _finite_float(row[5])
        if origin_f is None or origin_f <= 0.0:
            continue
        q4a_row = pred_index.get((t_ep, h_str, "quant_core_4a"))
        if q4a_row is None or _finite_float(q4a_row[6]) is None:
            continue
        bar_key = (h_str, int(row[2]), int(row[3]))
        prev = deduped.get(bar_key)
        if prev is None or t_ep >= int(prev[0]):
            deduped[bar_key] = row

    if not deduped:
        return empty

    surviving = sorted(deduped.values(), key=lambda r: (int(r[3]), int(r[0])))
    ts_cache: dict[int, dict[str, str]] = {}

    def _ts(ep: int) -> dict[str, str]:
        cached = ts_cache.get(ep)
        if cached is None:
            cached = _format_tehran_ts(ep)
            ts_cache[ep] = cached
        return cached

    horizon_series: dict[str, dict[str, list[dict[str, Any]]]] = {
        h: {} for h in POD_TIMELINE_HORIZONS
    }
    horizon_stats: dict[str, dict[str, dict[str, Any]]] = {
        h: {} for h in POD_TIMELINE_HORIZONS
    }
    horizon_board: dict[str, dict[str, Any]] = {
        h: {
            "total_ticks": 0,
            "matured_count": 0,
            "pending_count": 0,
            "closed_count": 0,
            "v3_errs": [],
            "v3_errs_bps": [],
            "zero_errs": [],
            "v2_errs": [],
            "winklers": [],
            "in_bands": [],
            "briers": [],
            "hits": [],
            "latest_tick_epoch": 0,
            "latest_tick_jalali": "",
            "latest_decision_state": "",
            "latest_decision_fa": "",
            "latest_abstain_reason": "",
            "latest_prob_up": None,
            "latest_prob_range": None,
            "latest_prob_down": None,
            "latest_desk_conflict_score": None,
            "latest_abstain_mean_damped": None,
            "latest_factor_xau_bps": None,
            "latest_factor_herat_bps": None,
            "latest_factor_delta_bubble_bps": None,
            "latest_xau_state": "",
            "latest_herat_state": "",
            "latest_tehran_state": "",
        }
        for h in POD_TIMELINE_HORIZONS
    }

    for row in surviving:
        (
            t_ep_raw,
            h_raw,
            _orig_bar_raw,
            tgt_ep_raw,
            ov_raw,
            origin_raw,
            _regime_raw,
            xau_state_raw,
            herat_state_raw,
            tehran_state_raw,
            overall_status_raw,
            abshodeh_status_raw,
            actual_raw,
            _actual_bps_raw,
            _actual_event_raw,
            matched_abshodeh_raw,
        ) = row
        h_str = str(h_raw)
        tick_ep = int(t_ep_raw)
        target_ep = int(tgt_ep_raw)
        origin_f = float(origin_raw)
        origin_i = int(round(origin_f))
        orig_ts = _ts(tick_ep)
        tgt_ts = _ts(target_ep)

        overall_status = str(overall_status_raw or "PENDING").upper()
        abshodeh_status = str(abshodeh_status_raw or "PENDING").upper()
        actual_f = _finite_float(actual_raw)
        is_matured = bool(
            (abshodeh_status == "SETTLED" or overall_status == "SETTLED")
            and actual_f is not None
            and actual_f > 0.0
        )
        is_closed = (not is_matured) and (
            abshodeh_status == "MARKET_CLOSED"
            or overall_status == "MARKET_CLOSED"
            or target_ep <= now_ep - POD_STALE_PENDING_CUTOFF_SEC
        )
        hb = horizon_board[h_str]
        if is_closed:
            hb["closed_count"] += 1
            continue

        status = "matured" if is_matured else "pending"
        actual_i = int(round(float(actual_f))) if is_matured and actual_f is not None else None
        if is_matured and ohlcv_closes:
            closed_px = _lookup_closed_ohlcv_price(
                ohlcv_closes,
                int(matched_abshodeh_raw) if matched_abshodeh_raw is not None else None,
                target_ep,
            )
            if closed_px is not None:
                actual_i = closed_px
        actual_bps_val = (
            _pod_bps_from_price(origin_f, float(actual_f))
            if is_matured and actual_f is not None
            else None
        )
        zero_err = (
            abs(float(actual_i - origin_i))
            if is_matured and actual_i is not None
            else None
        )

        q4a_row = pred_index[(tick_ep, h_str, "quant_core_4a")]
        q4a_p50_bps = float(q4a_row[6])
        v3_price_i = _pod_toman_from_bps(origin_f, q4a_p50_bps)
        q4a_meta = _safe_json_obj(q4a_row[12])
        factors = q4a_meta.get("factor_means_bps")
        factor_map = factors if isinstance(factors, Mapping) else {}
        factor_xau = _finite_float(factor_map.get("xau_bps"))
        factor_herat = _finite_float(factor_map.get("herat_bps"))
        factor_bubble = _finite_float(factor_map.get("delta_bubble_bps"))
        desk_conflict = _finite_float(q4a_meta.get("desk_conflict_score"))
        abstain_damped = (
            bool(q4a_meta.get("abstain_mean_damped"))
            if q4a_meta.get("abstain_mean_damped") is not None
            else None
        )
        fusion_mode = str(q4a_meta.get("fusion_mode") or "")
        residual_source = str(q4a_meta.get("residual_source") or "")

        hb["total_ticks"] += 1
        if is_matured:
            hb["matured_count"] += 1
        else:
            hb["pending_count"] += 1

        q4a_ds = str(q4a_row[3] or "ABSTAIN")
        q4a_ds_fa = POD_V3_DECISION_LABELS_FA.get(q4a_ds, q4a_ds)
        if tick_ep >= hb["latest_tick_epoch"]:
            hb["latest_tick_epoch"] = tick_ep
            hb["latest_tick_jalali"] = orig_ts["jalali_dt"]
            hb["latest_decision_state"] = q4a_ds
            hb["latest_decision_fa"] = q4a_ds_fa
            hb["latest_abstain_reason"] = str(q4a_row[4] or "")
            hb["latest_prob_up"] = _finite_float(q4a_row[8])
            hb["latest_prob_range"] = _finite_float(q4a_row[9])
            hb["latest_prob_down"] = _finite_float(q4a_row[10])
            hb["latest_desk_conflict_score"] = desk_conflict
            hb["latest_abstain_mean_damped"] = abstain_damped
            hb["latest_factor_xau_bps"] = factor_xau
            hb["latest_factor_herat_bps"] = factor_herat
            hb["latest_factor_delta_bubble_bps"] = factor_bubble
            hb["latest_xau_state"] = str(xau_state_raw or "")
            hb["latest_herat_state"] = str(herat_state_raw or "")
            hb["latest_tehran_state"] = str(tehran_state_raw or "")

        for sid in POD_V3_SERIES_ORDER:
            prow = pred_index.get((tick_ep, h_str, sid))
            if prow is None:
                continue
            p50_bps = _finite_float(prow[6])
            if p50_bps is None:
                continue
            pred_price_i = _pod_toman_from_bps(origin_f, p50_bps)
            p10_bps = _finite_float(prow[5])
            p90_bps = _finite_float(prow[7])
            p10_tom = _pod_toman_from_bps(origin_f, p10_bps) if p10_bps is not None else None
            p90_tom = _pod_toman_from_bps(origin_f, p90_bps) if p90_bps is not None else None

            chg = pred_price_i - origin_i
            diff_v3 = pred_price_i - v3_price_i
            is_abshodeh_native = sid in ABSHODEH_NATIVE_V3_BRANCHES
            ds = str(prow[3] or "ABSTAIN")
            srow = score_index.get((tick_ep, h_str, sid))
            if is_abshodeh_native:
                p_err = (
                    (actual_i - pred_price_i)
                    if is_matured and actual_i is not None
                    else None
                )
                err_bps_abs: float | None = (
                    abs(actual_bps_val - p50_bps)
                    if is_matured and actual_bps_val is not None
                    else None
                )
            else:
                # Component factor branches (XAU/Herat/Bubble) do NOT predict the
                # Abshodeh price: any Toman MAE/skill here would be a fake
                # "Abshodeh drift" attributed to a pure bps factor.
                p_err = None
                err_bps_abs = None

            # Directional hit is ONLY meaningful for an actual directional call;
            # ABSTAIN / CALL_RANGE ticks must never inflate the hit rate.
            d_hit: int | None = None
            if is_matured and ds in ("CALL_UP", "CALL_DOWN"):
                if srow is not None and srow[7] is not None:
                    d_hit = int(srow[7])
                elif is_abshodeh_native and actual_bps_val is not None:
                    deadband = POD_V3_DIRECTIONAL_DEADBAND_BPS.get(h_str, 15.0)
                    hit = (ds == "CALL_UP" and actual_bps_val > deadband) or (
                        ds == "CALL_DOWN" and actual_bps_val < -deadband
                    )
                    d_hit = 1 if hit else 0

            pt: dict[str, Any] = {
                "origin_epoch": tick_ep,
                "target_epoch": target_ep,
                "crosses_overnight": bool(ov_raw),
                "status": status,
                "origin_time": orig_ts["time"],
                "origin_jalali": orig_ts["jalali_dt"],
                "target_time": tgt_ts["time"],
                "target_date_jalali": tgt_ts["date_jalali"],
                "target_jalali": tgt_ts["jalali_dt"],
                "origin_abshodeh_toman": origin_i,
                "pred_abshodeh_toman": pred_price_i,
                "pred_change_toman": chg,
                "diff_vs_v3_toman": diff_v3,
                "pred_bps": round(p50_bps, 2),
                "p10_bps": round(p10_bps, 2) if p10_bps is not None else None,
                "p90_bps": round(p90_bps, 2) if p90_bps is not None else None,
                "p10_toman": p10_tom,
                "p90_toman": p90_tom,
                "decision_state": ds,
                "decision_fa": POD_V3_DECISION_LABELS_FA.get(ds, ds),
                "abstain_reason": str(prow[4] or ""),
                "prob_up": _finite_float(prow[8]),
                "prob_range": _finite_float(prow[9]),
                "prob_down": _finite_float(prow[10]),
                "confidence": _finite_float(prow[11]),
                "actual_abshodeh_toman": actual_i,
                "price_error_toman": p_err,
                "dir_hit": d_hit,
            }
            if sid == "quant_core_4a":
                pt.update(
                    {
                        "factor_xau_bps": factor_xau,
                        "factor_herat_bps": factor_herat,
                        "factor_delta_bubble_bps": factor_bubble,
                        "desk_conflict_score": desk_conflict,
                        "abstain_mean_damped": abstain_damped,
                        "fusion_mode": fusion_mode,
                        "residual_source": residual_source,
                        "xau_state": str(xau_state_raw or ""),
                        "herat_state": str(herat_state_raw or ""),
                        "tehran_state": str(tehran_state_raw or ""),
                    }
                )
            elif sid == "brain_final_4b":
                b4b_meta = _safe_json_obj(prow[12])
                pt["applied_shift_bps"] = _finite_float(b4b_meta.get("applied_shift_bps"))
                pt["committee_mode"] = str(b4b_meta.get("committee_mode") or "")

            winkler_v = _finite_float(srow[4]) if srow is not None else None
            in_band_v = (
                int(srow[5]) if srow is not None and srow[5] is not None else None
            )
            brier_v = _finite_float(srow[6]) if srow is not None else None
            if is_matured and srow is not None:
                if _finite_float(srow[3]) is not None:
                    err_bps_abs = abs(float(srow[3]))
                pt["winkler_80_bps"] = round(winkler_v, 2) if winkler_v is not None else None
                pt["in_band_80"] = in_band_v
                pt["event_brier"] = round(brier_v, 4) if brier_v is not None else None
                pt["called_hit"] = (
                    int(srow[7]) if srow[7] is not None else None
                )
                pt["abstained"] = int(srow[8]) if srow[8] is not None else None

            horizon_series[h_str].setdefault(sid, []).append(pt)
            acc = horizon_stats[h_str].setdefault(
                sid,
                {
                    "matured": 0,
                    "pending": 0,
                    "errs": [],
                    "zero_errs": [],
                    "errs_bps": [],
                    "winklers": [],
                    "in_bands": [],
                    "briers": [],
                    "hits": [],
                    "is_native": sid in ABSHODEH_NATIVE_V3_BRANCHES,
                },
            )
            if is_matured:
                acc["matured"] += 1
                if p_err is not None:
                    acc["errs"].append(abs(float(p_err)))
                if zero_err is not None:
                    acc["zero_errs"].append(float(zero_err))
                if err_bps_abs is not None:
                    acc["errs_bps"].append(err_bps_abs)
                if winkler_v is not None:
                    acc["winklers"].append(winkler_v)
                if in_band_v is not None:
                    acc["in_bands"].append(float(in_band_v))
                if brier_v is not None:
                    acc["briers"].append(brier_v)
                if d_hit is not None:
                    acc["hits"].append(float(d_hit))
                if sid == "quant_core_4a":
                    if p_err is not None:
                        hb["v3_errs"].append(abs(float(p_err)))
                    if zero_err is not None:
                        hb["zero_errs"].append(float(zero_err))
                    if err_bps_abs is not None:
                        hb["v3_errs_bps"].append(err_bps_abs)
                    if winkler_v is not None:
                        hb["winklers"].append(winkler_v)
                    if in_band_v is not None:
                        hb["in_bands"].append(float(in_band_v))
                    if brier_v is not None:
                        hb["briers"].append(brier_v)
                    if d_hit is not None:
                        hb["hits"].append(float(d_hit))
                elif sid == "v2_main_scenario" and p_err is not None:
                    hb["v2_errs"].append(abs(float(p_err)))
            else:
                acc["pending"] += 1

    horizons_out: dict[str, Any] = {}
    any_data = False
    for h_str in POD_TIMELINE_HORIZONS:
        raw_series = horizon_series[h_str]
        if not raw_series:
            continue
        any_data = True
        ordered_ser: dict[str, list[dict[str, Any]]] = {}
        ordered_sum: dict[str, dict[str, Any]] = {}
        for sid in POD_V3_SERIES_ORDER:
            pts = raw_series.get(sid)
            if not pts:
                continue
            ordered_ser[sid] = pts
            acc = horizon_stats[h_str][sid]
            errs = acc["errs"]
            z_errs = acc["zero_errs"]
            n_sk = min(len(errs), len(z_errs))
            sum_z = sum(z_errs[:n_sk]) if n_sk else 0.0
            latest = max(
                pts, key=lambda p: (int(p["origin_epoch"]), int(p["target_epoch"]))
            )
            ordered_sum[sid] = {
                "total_points": len(pts),
                "matured_count": int(acc["matured"]),
                "pending_count": int(acc["pending"]),
                "price_mae_toman": int(round(sum(errs) / len(errs))) if errs else None,
                "mae_bps": _mean_or_none(acc["errs_bps"], 2),
                "skill_pct": (
                    round(100.0 * (1.0 - sum(errs[:n_sk]) / sum_z), 2)
                    if n_sk and sum_z > 0.0
                    else None
                ),
                "winkler_80_bps": _mean_or_none(acc["winklers"], 2),
                "coverage_80": _mean_or_none(acc["in_bands"], 3),
                "event_brier": _mean_or_none(acc["briers"], 4),
                "dir_acc": _mean_or_none(acc["hits"], 3),
                "call_count": int(len(acc["hits"])),
                "is_factor_component": bool(not acc["is_native"]),
                "latest_pred_abshodeh_toman": latest["pred_abshodeh_toman"],
                "latest_pred_change_toman": latest["pred_change_toman"],
                "latest_diff_vs_v3_toman": latest["diff_vs_v3_toman"],
                "latest_pred_bps": latest["pred_bps"],
                "latest_decision_state": latest["decision_state"],
                "latest_decision_fa": latest["decision_fa"],
                "latest_target_time": latest["target_time"],
                "latest_target_epoch": latest["target_epoch"],
            }
        hb = horizon_board[h_str]
        n_v3 = len(hb["v3_errs"])
        n_z = min(n_v3, len(hb["zero_errs"]))
        sum_z_v3 = sum(hb["zero_errs"][:n_z]) if n_z else 0.0
        horizons_out[h_str] = {
            "series": ordered_ser,
            "summary": ordered_sum,
            "scoreboard": {
                "total_ticks": int(hb["total_ticks"]),
                "matured_count": int(hb["matured_count"]),
                "pending_count": int(hb["pending_count"]),
                "closed_count": int(hb["closed_count"]),
                "v3_mae_toman": int(round(sum(hb["v3_errs"]) / n_v3)) if n_v3 else None,
                "v3_mae_bps": _mean_or_none(hb["v3_errs_bps"], 2),
                "zero_mae_toman": int(round(sum_z_v3 / n_z)) if n_z else None,
                "v2_mae_toman": (
                    int(round(sum(hb["v2_errs"]) / len(hb["v2_errs"])))
                    if hb["v2_errs"]
                    else None
                ),
                "v3_skill_pct": (
                    round(100.0 * (1.0 - sum(hb["v3_errs"][:n_z]) / sum_z_v3), 2)
                    if n_z and sum_z_v3 > 0.0
                    else None
                ),
                "v3_winkler_80_bps": _mean_or_none(hb["winklers"], 2),
                "v3_coverage_80": _mean_or_none(hb["in_bands"], 3),
                "v3_mean_brier": _mean_or_none(hb["briers"], 4),
                "v3_dir_acc": _mean_or_none(hb["hits"], 3),
                "v3_call_count": int(len(hb["hits"])),
                "latest_decision_state": hb["latest_decision_state"],
                "latest_decision_fa": hb["latest_decision_fa"],
                "latest_abstain_reason": hb["latest_abstain_reason"],
                "latest_prob_up": hb["latest_prob_up"],
                "latest_prob_range": hb["latest_prob_range"],
                "latest_prob_down": hb["latest_prob_down"],
                "latest_desk_conflict_score": hb["latest_desk_conflict_score"],
                "latest_abstain_mean_damped": hb["latest_abstain_mean_damped"],
                "latest_factor_xau_bps": hb["latest_factor_xau_bps"],
                "latest_factor_herat_bps": hb["latest_factor_herat_bps"],
                "latest_factor_delta_bubble_bps": hb["latest_factor_delta_bubble_bps"],
                "latest_xau_state": hb["latest_xau_state"],
                "latest_herat_state": hb["latest_herat_state"],
                "latest_tehran_state": hb["latest_tehran_state"],
                "latest_tick_jalali": hb["latest_tick_jalali"],
            },
        }

    if not any_data:
        return empty
    return {
        "available": True,
        "window_hours": window_hours,
        "allowed_horizons": list(POD_TIMELINE_HORIZONS),
        "series_order": list(POD_V3_SERIES_ORDER),
        "horizons": horizons_out,
    }


def _pod_v32_row_p50_bps(row: Sequence[Any], origin_f: float) -> float | None:
    """Resolve a prediction's P50 bps from ``raw_p50_bps`` or ``raw_pred_toman``."""

    p50_bps = _finite_float(row[8])
    if p50_bps is not None:
        return p50_bps
    raw_pred_toman = _finite_float(row[11])
    if raw_pred_toman is not None and raw_pred_toman > 0.0 and origin_f > 0.0:
        return _pod_bps_from_price(origin_f, raw_pred_toman)
    return None


def _pod_v32_int_or_none(value: Any) -> int | None:
    num = _finite_float(value)
    return int(round(num)) if num is not None else None


def _normalize_pod_v32_soak_status(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    """Normalize the on-disk ``v32_shadow_soak_status.json`` for the dashboard."""

    data = raw if isinstance(raw, Mapping) else {}
    last_origin_ep = _pod_v32_int_or_none(data.get("last_origin_close_epoch"))
    generated_ep = _pod_v32_int_or_none(data.get("generated_wall_epoch"))
    sessions_raw = data.get("independent_sessions_settled")
    sessions = (
        {str(k): int(v) for k, v in sessions_raw.items()}
        if isinstance(sessions_raw, Mapping)
        else {}
    )
    paired_sessions_raw = data.get("fully_paired_prospective_sessions_by_horizon")
    paired_sessions = (
        {
            str(k): int(_finite_float(v) or 0)
            for k, v in paired_sessions_raw.items()
            if str(k) in POD_TIMELINE_HORIZONS
        }
        if isinstance(paired_sessions_raw, Mapping)
        else {}
    )
    min_paired_sessions = (
        min(paired_sessions.get(h, 0) for h in POD_TIMELINE_HORIZONS)
        if paired_sessions
        else 0
    )
    return {
        "bundle_id": str(data.get("bundle_id") or ""),
        "bundle_sha256": str(data.get("bundle_sha256") or ""),
        "git_commit_sha": str(data.get("git_commit_sha") or ""),
        "last_market_status": str(
            data.get("last_market_status") or data.get("market_status") or ""
        ),
        "last_origin_close_epoch": last_origin_ep,
        "last_origin_jalali": (
            _format_tehran_ts(last_origin_ep)["jalali_dt"]
            if last_origin_ep is not None
            else ""
        ),
        "generated_wall_epoch": generated_ep,
        "generated_jalali": (
            _format_tehran_ts(generated_ep)["jalali_dt"]
            if generated_ep is not None
            else ""
        ),
        "open_cycles_logged": int(_finite_float(data.get("open_cycles_logged")) or 0),
        "prospective_cycle_count": int(
            _finite_float(data.get("prospective_cycle_count")) or 0
        ),
        "replay_cycle_count": int(_finite_float(data.get("replay_cycle_count")) or 0),
        "mixed_bundle_hashes": bool(data.get("mixed_bundle_hashes")),
        "settled_exact_count": int(_finite_float(data.get("settled_exact_count")) or 0),
        "settled_late_excluded_count": int(
            _finite_float(data.get("settled_late_excluded_count")) or 0
        ),
        "settled_missing_count": int(
            _finite_float(data.get("settled_missing_count")) or 0
        ),
        "pending_count": int(_finite_float(data.get("pending_count")) or 0),
        "independent_sessions_settled": sessions,
        "min_independent_sessions_settled": int(
            _finite_float(data.get("min_independent_sessions_settled")) or 0
        ),
        "fully_paired_prospective_sessions_by_horizon": paired_sessions,
        "min_paired_sessions_settled": int(min_paired_sessions),
        "target_soak_sessions": int(
            _finite_float(data.get("target_soak_sessions")) or 40
        ),
        "ready_for_release_gate": bool(data.get("ready_for_release_gate")),
        "p50_ms": _finite_float(data.get("p50_ms")),
        "p95_ms": _finite_float(data.get("p95_ms")),
        "p99_ms": _finite_float(data.get("p99_ms")),
        "max_rss_mb": _finite_float(data.get("max_rss_mb")) or 0.0,
        "max_identity_err": _finite_float(data.get("max_identity_err")) or 0.0,
        "max_recon_err": _finite_float(data.get("max_recon_err")) or 0.0,
        "ttm_enabled": bool(data.get("ttm_enabled")),
    }

def load_pod_v32_timeline_block(
    shadow_ledger_path: Path | None = None,
    *,
    soak_status_path: Path | None = None,
    hours: int = 48,
    now_epoch: int | None = None,
    ohlcv_db_path: Path | None = None,
    ohlcv_closes: Mapping[int, int] | None = None,
) -> dict[str, Any]:
    """Read-only Pod V3.2 isolated shadow-soak timeline (pure stdlib).

    Only ``EXACT`` settlements mature: ``LATE_EXCLUDED`` / ``MISSING`` outcomes
    are surfaced as ``excluded`` and are deliberately kept out of every
    MAE / Energy / Winkler / Coverage / Brier metric.
    """

    now_ep = int(now_epoch) if now_epoch is not None else int(time.time())
    window_hours = max(6, min(168, int(hours)))
    cutoff_ep = now_ep - window_hours * 3600

    resolved_ledger = _resolve_pod_v32_shadow_ledger_path(shadow_ledger_path)
    resolved_soak = _resolve_pod_v32_soak_status_path(soak_status_path, resolved_ledger)
    soak_status = _normalize_pod_v32_soak_status(_safe_read_json(resolved_soak))
    ledger_exists = resolved_ledger.exists()
    soak_exists = resolved_soak.exists()

    def _base(available: bool) -> dict[str, Any]:
        return {
            "available": available,
            "has_points": False,
            "window_hours": window_hours,
            "allowed_horizons": list(POD_TIMELINE_HORIZONS),
            "series_order": list(POD_V32_SERIES_ORDER),
            "soak_status": soak_status if (soak_exists or ledger_exists) else {},
            "horizons": {},
        }

    if not ledger_exists and not soak_exists:
        return _base(False)
    if not ledger_exists:
        # Soak telemetry exists but the ledger was not created yet: show pre-open
        # soak progress instead of treating it as an error.
        return _base(True)

    if ohlcv_closes is None:
        ohlcv_closes = _load_closed_5m_abshodeh_closes(
            _resolve_ohlcv_db_path(ohlcv_db_path, ledger_path=shadow_ledger_path),
            min_close_epoch=cutoff_ep - 86_400,
            max_close_epoch=now_ep,
        )

    try:
        conn = _open_readonly_sqlite(
            resolved_ledger, "SELECT 1 FROM shadow_cycles LIMIT 1"
        )
    except (OSError, sqlite3.Error):
        return _base(True)

    try:
        cycle_rows = conn.execute(
            """
            SELECT origin_close_epoch, recorded_wall_epoch, tehran_session_id,
                   market_status, bundle_id, bundle_sha256, git_commit_sha,
                   origin_abshodeh_toman, origin_herat_toman, origin_xau_usd,
                   origin_parity_toman, origin_bubble_bps, is_xau_open_origin,
                   bubble_regime_bin, offer_count_window, incremental_inference_ms,
                   total_tick_ms, rss_mb, max_identity_err, max_recon_err,
                   ttm_enabled, notes_json
            FROM shadow_cycles
            WHERE origin_close_epoch >= ? AND market_status = 'OPEN'
            ORDER BY origin_close_epoch DESC
            LIMIT 1600
            """,
            (cutoff_ep,),
        ).fetchall()

        pred_rows = conn.execute(
            """
            SELECT origin_close_epoch, horizon_minutes, model_name,
                   target_close_epoch, tehran_session_id, venue_regime,
                   policy_active_call, raw_p10_bps, raw_p50_bps, raw_p90_bps,
                   raw_sigma_bps, raw_pred_toman, raw_prob_up, raw_prob_range,
                   raw_prob_down, policy_p50_bps, policy_pred_toman,
                   calibration_stage, xau_p50_bps, herat_p50_bps, bubble_p50_bps,
                   meta_json
            FROM shadow_predictions
            WHERE origin_close_epoch >= ? AND horizon_minutes IN (30, 60, 240)
            """,
            (cutoff_ep,),
        ).fetchall()

        outcome_rows = conn.execute(
            """
            SELECT origin_close_epoch, horizon_minutes, target_close_epoch,
                   tehran_session_id, status, settled_wall_epoch,
                   matched_abshodeh_close_epoch, matched_herat_close_epoch,
                   matched_xau_close_epoch, signed_lag_sec, actual_abshodeh_toman
            FROM shadow_outcomes
            WHERE origin_close_epoch >= ? AND horizon_minutes IN (30, 60, 240)
            """,
            (cutoff_ep,),
        ).fetchall()

        try:
            score_rows = conn.execute(
                """
                SELECT origin_close_epoch, horizon_minutes, model_name,
                       energy_score_raw_bps, winkler_80_raw_bps, in_band_80_raw,
                       brier_3class_raw
                FROM shadow_scores
                WHERE origin_close_epoch >= ? AND horizon_minutes IN (30, 60, 240)
                """,
                (cutoff_ep,),
            ).fetchall()
        except sqlite3.Error:
            score_rows = []
    except sqlite3.Error:
        return _base(True)
    finally:
        conn.close()

    if not cycle_rows:
        return _base(True)

    cycle_index: dict[int, tuple[Any, ...]] = {}
    for crow in cycle_rows:
        cycle_index[int(crow[0])] = crow

    pred_index: dict[tuple[int, int], dict[str, tuple[Any, ...]]] = {}
    for prow in pred_rows:
        orig_ep = int(prow[0])
        if orig_ep not in cycle_index:
            continue
        h_min = int(prow[1])
        if h_min not in POD_V32_HORIZON_MINUTES:
            continue
        pred_index.setdefault((orig_ep, h_min), {})[str(prow[2])] = prow

    outcome_index: dict[tuple[int, int], tuple[Any, ...]] = {}
    for orow in outcome_rows:
        outcome_index[(int(orow[0]), int(orow[1]))] = orow

    score_index: dict[tuple[int, int, str], tuple[Any, ...]] = {}
    for srow in score_rows:
        score_index[(int(srow[0]), int(srow[1]), str(srow[2]))] = srow

    ts_cache: dict[int, dict[str, str]] = {}

    def _ts(ep: int) -> dict[str, str]:
        cached = ts_cache.get(ep)
        if cached is None:
            cached = _format_tehran_ts(ep)
            ts_cache[ep] = cached
        return cached


    horizon_series: dict[str, dict[str, list[dict[str, Any]]]] = {
        h: {} for h in POD_TIMELINE_HORIZONS
    }
    horizon_stats: dict[str, dict[str, dict[str, Any]]] = {
        h: {} for h in POD_TIMELINE_HORIZONS
    }
    horizon_sessions: dict[str, set[str]] = {h: set() for h in POD_TIMELINE_HORIZONS}
    horizon_counts: dict[str, dict[str, int]] = {
        h: {
            "matured": 0,
            "pending": 0,
            "excluded": 0,
            "late_excluded": 0,
            "missing": 0,
        }
        for h in POD_TIMELINE_HORIZONS
    }
    slot_errors: dict[tuple[int, int], dict[str, float]] = {}
    cycles_considered = 0

    for c_ep in sorted(cycle_index):
        cycle = cycle_index[c_ep]
        origin_f = _finite_float(cycle[7])
        if origin_f is None or origin_f <= 0.0:
            continue
        origin_i = int(round(origin_f))
        orig_ts = _ts(c_ep)
        session_id = str(cycle[2] or "")
        offer_count_window = _pod_v32_int_or_none(cycle[14])
        incremental_inference_ms = _finite_float(cycle[15])
        bundle_id = str(cycle[4] or "")
        ttm_enabled = bool(cycle[20])
        cycles_considered += 1

        for h_min, h_str in POD_V32_HORIZON_MINUTES.items():
            preds = pred_index.get((c_ep, h_min))
            if not preds:
                continue
            v32_row = preds.get("V3.2")
            if v32_row is None:
                continue
            v32_p50_bps = _pod_v32_row_p50_bps(v32_row, origin_f)
            if v32_p50_bps is None:
                continue

            target_ep = int(v32_row[3])
            tgt_ts = _ts(target_ep)
            v32_price_i = _pod_toman_from_bps(origin_f, v32_p50_bps)

            outcome = outcome_index.get((c_ep, h_min))
            outcome_status = (
                str(outcome[4] or "PENDING").upper()
                if outcome is not None
                else "PENDING"
            )
            actual_raw = _finite_float(outcome[10]) if outcome is not None else None
            matched_abshodeh_raw = outcome[6] if outcome is not None else None
            signed_lag_sec = _pod_v32_int_or_none(outcome[9]) if outcome else None

            actual_i: int | None = None
            ohlcv_actual_i: int | None = None
            actual_revision_i: int | None = None
            if (
                outcome_status == "EXACT"
                and actual_raw is not None
                and actual_raw > 0.0
            ):
                status = "matured"
                settlement_status = "EXACT"
                # Keep ledger settlement price authoritative so MAE and skill
                # stay 100% consistent with shadow_scores Energy/Winkler metrics.
                actual_i = int(round(actual_raw))
                if ohlcv_closes:
                    closed_px = _lookup_closed_ohlcv_price(
                        ohlcv_closes,
                        _pod_v32_int_or_none(matched_abshodeh_raw),
                        target_ep,
                    )
                    if closed_px is not None:
                        ohlcv_actual_i = closed_px
                        actual_revision_i = closed_px - actual_i
                horizon_counts[h_str]["matured"] += 1
            elif outcome_status in ("LATE_EXCLUDED", "MISSING"):
                status = "excluded"
                settlement_status = outcome_status
                horizon_counts[h_str]["excluded"] += 1
                if outcome_status == "LATE_EXCLUDED":
                    horizon_counts[h_str]["late_excluded"] += 1
                else:
                    horizon_counts[h_str]["missing"] += 1
            else:
                status = "pending"
                settlement_status = "PENDING"
                horizon_counts[h_str]["pending"] += 1

            actual_bps_val = (
                _pod_bps_from_price(origin_f, float(actual_i))
                if status == "matured" and actual_i is not None
                else None
            )
            if session_id:
                horizon_sessions[h_str].add(session_id)
            is_matured = status == "matured"


            for sid in POD_V32_SERIES_ORDER:
                prow = preds.get(sid)
                if prow is None:
                    continue
                p50_bps = _pod_v32_row_p50_bps(prow, origin_f)
                if p50_bps is None:
                    continue
                pred_price_i = _pod_toman_from_bps(origin_f, p50_bps)
                p10_bps = _finite_float(prow[7])
                p90_bps = _finite_float(prow[9])
                sigma_bps = _finite_float(prow[10])
                p10_tom = (
                    _pod_toman_from_bps(origin_f, p10_bps)
                    if p10_bps is not None
                    else None
                )
                p90_tom = (
                    _pod_toman_from_bps(origin_f, p90_bps)
                    if p90_bps is not None
                    else None
                )
                policy_pred_raw = _finite_float(prow[16])
                policy_pred_tom = (
                    int(round(policy_pred_raw))
                    if policy_pred_raw is not None
                    else None
                )
                chg = pred_price_i - origin_i
                diff_v32 = pred_price_i - v32_price_i
                p_err = (
                    actual_i - pred_price_i
                    if is_matured and actual_i is not None
                    else None
                )
                err_bps_abs: float | None = (
                    abs(actual_bps_val - p50_bps)
                    if is_matured and actual_bps_val is not None
                    else None
                )
                srow = score_index.get((c_ep, h_min, sid))
                energy_v = _finite_float(srow[3]) if srow is not None else None
                winkler_v = _finite_float(srow[4]) if srow is not None else None
                in_band_v = (
                    int(srow[5])
                    if srow is not None and srow[5] is not None
                    else None
                )
                brier_v = _finite_float(srow[6]) if srow is not None else None

                pt: dict[str, Any] = {
                    "origin_epoch": c_ep,
                    "target_epoch": target_ep,
                    "status": status,
                    "settlement_status": settlement_status,
                    "origin_time": orig_ts["time"],
                    "origin_jalali": orig_ts["jalali_dt"],
                    "target_time": tgt_ts["time"],
                    "target_date_jalali": tgt_ts["date_jalali"],
                    "target_jalali": tgt_ts["jalali_dt"],
                    "origin_abshodeh_toman": origin_i,
                    "pred_abshodeh_toman": pred_price_i,
                    "pred_change_toman": chg,
                    "diff_vs_v32_toman": diff_v32,
                    "pred_bps": round(p50_bps, 2),
                    "p10_bps": round(p10_bps, 2) if p10_bps is not None else None,
                    "p90_bps": round(p90_bps, 2) if p90_bps is not None else None,
                    "p10_toman": p10_tom,
                    "p90_toman": p90_tom,
                    "sigma_bps": (
                        round(sigma_bps, 2) if sigma_bps is not None else None
                    ),
                    "prob_up": _finite_float(prow[12]),
                    "prob_range": _finite_float(prow[13]),
                    "prob_down": _finite_float(prow[14]),
                    "policy_active_call": (
                        int(prow[6]) if prow[6] is not None else None
                    ),
                    "policy_pred_toman": policy_pred_tom,
                    "actual_abshodeh_toman": (actual_i if is_matured else None),
                    "ohlcv_actual_abshodeh_toman": (
                        ohlcv_actual_i if is_matured else None
                    ),
                    "actual_price_revision_toman": (
                        actual_revision_i if is_matured else None
                    ),
                    "price_error_toman": p_err,
                    "energy_score_bps": (
                        round(energy_v, 2)
                        if is_matured and energy_v is not None
                        else None
                    ),
                    "winkler_80_bps": (
                        round(winkler_v, 2)
                        if is_matured and winkler_v is not None
                        else None
                    ),
                    "in_band_80": in_band_v if is_matured else None,
                    "brier_3class": (
                        round(brier_v, 4)
                        if is_matured and brier_v is not None
                        else None
                    ),
                }


                if sid == "V3.2":
                    pt.update(
                        {
                            "xau_p50_bps": _finite_float(prow[18]),
                            "herat_p50_bps": _finite_float(prow[19]),
                            "bubble_p50_bps": _finite_float(prow[20]),
                            "calibration_stage": str(prow[17] or ""),
                            "venue_regime": str(prow[5] or ""),
                            "tehran_session_id": str(prow[4] or session_id),
                            "offer_count_window": offer_count_window,
                            "incremental_inference_ms": incremental_inference_ms,
                            "bundle_id": bundle_id,
                            "ttm_enabled": ttm_enabled,
                            "signed_lag_sec": signed_lag_sec,
                        }
                    )

                horizon_series[h_str].setdefault(sid, []).append(pt)
                acc = horizon_stats[h_str].setdefault(
                    sid,
                    {
                        "matured": 0,
                        "pending": 0,
                        "excluded": 0,
                        "errs": [],
                        "errs_bps": [],
                        "energies": [],
                        "winklers": [],
                        "in_bands": [],
                        "briers": [],
                    },
                )
                if is_matured:
                    acc["matured"] += 1
                    if p_err is not None:
                        acc["errs"].append(abs(float(p_err)))
                        slot_errors.setdefault((c_ep, h_min), {})[sid] = abs(
                            float(p_err)
                        )
                    if err_bps_abs is not None:
                        acc["errs_bps"].append(err_bps_abs)
                    if energy_v is not None:
                        acc["energies"].append(energy_v)
                    if winkler_v is not None:
                        acc["winklers"].append(winkler_v)
                    if in_band_v is not None:
                        acc["in_bands"].append(float(in_band_v))
                    if brier_v is not None:
                        acc["briers"].append(brier_v)
                elif status == "excluded":
                    acc["excluded"] += 1
                else:
                    acc["pending"] += 1

    # Sort each series by (target_epoch, origin_epoch).
    for h_str in POD_TIMELINE_HORIZONS:
        for sid, pts in horizon_series[h_str].items():
            pts.sort(key=lambda p: (int(p["target_epoch"]), int(p["origin_epoch"])))


    # Skill vs. the frozen Unchanged baseline, computed only over paired matured
    # slots so a missing comparator can never fabricate a skill number.
    def _skill_vs_unchanged(h_str: str) -> float | None:
        h_min = next(
            (m for m, h in POD_V32_HORIZON_MINUTES.items() if h == h_str), None
        )
        if h_min is None:
            return None
        v32_errs: list[float] = []
        unch_errs: list[float] = []
        for slot, errs in slot_errors.items():
            if slot[1] != h_min:
                continue
            if "V3.2" in errs and "Unchanged" in errs:
                v32_errs.append(errs["V3.2"])
                unch_errs.append(errs["Unchanged"])
        total_unch = sum(unch_errs)
        if not v32_errs or total_unch <= 0.0:
            return None
        return round(100.0 * (1.0 - sum(v32_errs) / total_unch), 2)

    horizons_out: dict[str, Any] = {}
    any_data = False
    for h_str in POD_TIMELINE_HORIZONS:
        raw_series = horizon_series[h_str]
        if not raw_series.get("V3.2"):
            continue
        any_data = True
        ordered_ser: dict[str, list[dict[str, Any]]] = {}
        ordered_sum: dict[str, dict[str, Any]] = {}
        for sid in POD_V32_SERIES_ORDER:
            pts = raw_series.get(sid)
            if not pts:
                continue
            ordered_ser[sid] = pts
            acc = horizon_stats[h_str][sid]
            latest = max(
                pts, key=lambda p: (int(p["target_epoch"]), int(p["origin_epoch"]))
            )
            ordered_sum[sid] = {
                "total_points": len(pts),
                "matured_count": int(acc["matured"]),
                "pending_count": int(acc["pending"]),
                "excluded_count": int(acc["excluded"]),
                "price_mae_toman": (
                    int(round(sum(acc["errs"]) / len(acc["errs"])))
                    if acc["errs"]
                    else None
                ),
                "mae_bps": _mean_or_none(acc["errs_bps"], 2),
                "energy_score_bps": _mean_or_none(acc["energies"], 2),
                "winkler_80_bps": _mean_or_none(acc["winklers"], 2),
                "coverage_80": _mean_or_none(acc["in_bands"], 3),
                "brier_3class": _mean_or_none(acc["briers"], 4),
                "latest_status": latest["status"],
                "latest_settlement_status": latest["settlement_status"],
                "latest_pred_abshodeh_toman": latest["pred_abshodeh_toman"],
                "latest_pred_change_toman": latest["pred_change_toman"],
                "latest_diff_vs_v32_toman": latest["diff_vs_v32_toman"],
                "latest_pred_bps": latest["pred_bps"],
                "latest_target_time": latest["target_time"],
                "latest_target_epoch": latest["target_epoch"],
                "latest_origin_jalali": latest["origin_jalali"],
            }

        v32_sum = ordered_sum.get("V3.2", {})
        latest_v32 = ordered_ser["V3.2"][-1]
        hb = horizon_counts[h_str]
        horizons_out[h_str] = {
            "series": ordered_ser,
            "summary": ordered_sum,
            "scoreboard": {
                "total_points": int(ordered_sum["V3.2"]["total_points"]),
                "total_cycles": int(cycles_considered),
                "matured_count": int(hb["matured"]),
                "pending_count": int(hb["pending"]),
                "excluded_count": int(hb["excluded"]),
                "exact_count": int(hb["matured"]),
                "late_excluded_count": int(hb["late_excluded"]),
                "missing_count": int(hb["missing"]),
                "distinct_sessions_in_window": len(horizon_sessions[h_str]),
                "v32_mae_toman": v32_sum.get("price_mae_toman"),
                "v32_mae_bps": v32_sum.get("mae_bps"),
                "unchanged_mae_toman": ordered_sum.get("Unchanged", {}).get(
                    "price_mae_toman"
                ),
                "b0_zero_mae_toman": ordered_sum.get("B0_zero", {}).get(
                    "price_mae_toman"
                ),
                "b0_mr_mae_toman": ordered_sum.get("B0_mr", {}).get(
                    "price_mae_toman"
                ),
                "h0_mae_toman": ordered_sum.get("H0", {}).get("price_mae_toman"),
                "x0_mae_toman": ordered_sum.get("X0", {}).get("price_mae_toman"),
                "v31_mae_toman": ordered_sum.get("V3.1", {}).get("price_mae_toman"),
                "v32_skill_vs_unchanged_pct": _skill_vs_unchanged(h_str),
                "v32_energy_score_bps": v32_sum.get("energy_score_bps"),
                "v32_winkler_80_bps": v32_sum.get("winkler_80_bps"),
                "v32_coverage_80": v32_sum.get("coverage_80"),
                "v32_brier_3class": v32_sum.get("brier_3class"),
                "latest_status": latest_v32["status"],
                "latest_settlement_status": latest_v32["settlement_status"],
                "latest_origin_epoch": latest_v32["origin_epoch"],
                "latest_origin_jalali": latest_v32["origin_jalali"],
                "latest_target_epoch": latest_v32["target_epoch"],
                "latest_target_time": latest_v32["target_time"],
                "latest_pred_abshodeh_toman": latest_v32["pred_abshodeh_toman"],
                "latest_pred_bps": latest_v32["pred_bps"],
                "latest_calibration_stage": latest_v32.get("calibration_stage", ""),
                "latest_venue_regime": latest_v32.get("venue_regime", ""),
                "latest_bundle_id": latest_v32.get("bundle_id", ""),
                "latest_inference_ms": latest_v32.get("incremental_inference_ms"),
                "latest_offer_count": latest_v32.get("offer_count_window"),
                "latest_ttm_enabled": latest_v32.get("ttm_enabled"),
                "latest_xau_p50_bps": latest_v32.get("xau_p50_bps"),
                "latest_herat_p50_bps": latest_v32.get("herat_p50_bps"),
                "latest_bubble_p50_bps": latest_v32.get("bubble_p50_bps"),
            },
        }

    if not any_data:
        return _base(True)
    result = _base(True)
    result["has_points"] = True
    result["horizons"] = horizons_out
    return result


