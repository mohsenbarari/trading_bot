"""Production live orchestrator for the V3.3 Master Brain Engine.

Runs one causal live cycle: settles matured outcomes across all four V3.3 DBs,
loads bounded read-only market lookback, runs the three desks plus Master Brain,
upserts rows when not dry-run, and atomically writes v33_master_latest.json.
"""

from __future__ import annotations

import json
import math
import os
import pickle
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np

from . import contracts, db_store, desk_common, live_feeds
from . import desk_abshodeh as _desk_abshodeh
from . import desk_herat as _desk_herat
from . import desk_xau as _desk_xau
from .desk_abshodeh import AbshodehDeskEngine
from .desk_herat import HeratDeskEngine
from .desk_xau import XauDeskEngine
from .master_brain import MasterBrainEngine, compute_master_scorecard

BUNDLE_FILENAME = "v33_bundle_latest.pkl"
LATEST_JSON_SCHEMA = "v33_master_latest/v1"

DEFAULT_LAB_DIR = Path(
    "/root/.gemini/antigravity/brain/"
    "e062b51e-a05f-44cb-9c9d-8b49939b8b4b/scratch"
)
DEFAULT_LAB_PATHS: dict[str, Path] = {
    "HERAT": DEFAULT_LAB_DIR / "v33_herat_desk_lab" / "herat_v33_desk.sqlite3",
    "XAU": DEFAULT_LAB_DIR / "v33_xau_desk_lab" / "xau_v33_desk.sqlite3",
    "ABSHODEH": DEFAULT_LAB_DIR / "v33_abshodeh_desk_lab" / "abshodeh_v33_desk.sqlite3",
    "MASTER": DEFAULT_LAB_DIR / "v33_master_brain_lab" / "master_v33_brain.sqlite3",
}
_LAB_SUBDIRS: dict[str, str] = {
    "HERAT": "v33_herat_desk_lab",
    "XAU": "v33_xau_desk_lab",
    "ABSHODEH": "v33_abshodeh_desk_lab",
    "MASTER": "v33_master_brain_lab",
}
_DB_FILENAMES: dict[str, str] = {
    "HERAT": "herat_v33_desk.sqlite3",
    "XAU": "xau_v33_desk.sqlite3",
    "ABSHODEH": "abshodeh_v33_desk.sqlite3",
    "MASTER": "master_v33_brain.sqlite3",
}
_INIT_FUNCS = {
    "HERAT": db_store.init_herat_desk_db,
    "XAU": db_store.init_xau_desk_db,
    "ABSHODEH": db_store.init_abshodeh_desk_db,
    "MASTER": db_store.init_master_brain_db,
}

# Union of every OHLCV minute-bar series required by the three desks.
LIVE_SERIES_CODES: tuple[str, ...] = (
    "HERAT_PAPER_TOMORROW",
    "ABSHODEH_PAPER_TOMORROW",
    "ABSHODEH_PAPER_TODAY",
    "ABSHODEH_PHYSICAL_TOMORROW",
    "ABSHODEH_PHYSICAL_TODAY",
    "ABSHODEH_SWIM_TOMORROW",
    "XAUUSD",
    "USDT_IRT",
)
LIVE_OFFER_SOURCES: tuple[str, ...] = (
    "PRIVATE_GOLD_CHANNEL",
    "USD_HERAT",
    "WALLEX_PUBLIC_API",
    "BINANCE_PAXG_PUBLIC_API",
    "XAUUSD",
)
DEFAULT_LIVE_LOOKBACK_SEC = 9 * 86400

# ---------------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------------
def _atomic_write_text(path: Path, text: str) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.tmp-{os.getpid()}")
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp, target)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _resolve_models_dir(
    models_dir: Any | None,
    base: Path,
    *,
    data_dir: Any | None = None,
    v33_dir: Any | None = None,
) -> Path:
    if models_dir is not None:
        return Path(models_dir)
    if data_dir is not None or v33_dir is not None:
        return Path(base) / "models"
    return contracts.DEFAULT_V33_MODELS_DIR


def _resolve_latest_json(
    latest_json_path: Any | None,
    base: Path,
    *,
    data_dir: Any | None = None,
    v33_dir: Any | None = None,
) -> Path:
    if latest_json_path is not None:
        return Path(latest_json_path)
    if data_dir is not None or v33_dir is not None:
        return Path(base) / "v33_master_latest.json"
    return contracts.DEFAULT_V33_LATEST_JSON


def _ensure_v33_dbs(paths: Mapping[str, Any]) -> None:
    for key in ("HERAT", "XAU", "ABSHODEH", "MASTER"):
        _INIT_FUNCS[key](Path(paths[key]))


def _resolve_lab_paths(
    lab_paths: Mapping[str, Any] | None, lab_dir: Any | None
) -> dict[str, Path]:
    if lab_paths is not None:
        return {str(k).strip().upper(): Path(v) for k, v in lab_paths.items()}
    if lab_dir is not None:
        root = Path(lab_dir)
        out: dict[str, Path] = {}
        for key in ("HERAT", "XAU", "ABSHODEH", "MASTER"):
            sub = root / _LAB_SUBDIRS[key] / _DB_FILENAMES[key]
            flat = root / _DB_FILENAMES[key]
            out[key] = sub if sub.exists() else flat
        return out
    return dict(DEFAULT_LAB_PATHS)


def bootstrap_from_labs(
    lab_paths: Mapping[str, Any] | None = None,
    prod_paths: Mapping[str, Any] | None = None,
    lab_dir: Any | None = None,
    overwrite: bool = False,
    *,
    v33_dir: Any | None = None,
) -> dict[str, Any]:
    """Copy verified lab DBs into production paths atomically via ``db_store``."""

    labs = _resolve_lab_paths(lab_paths, lab_dir)
    prods: dict[str, Any] | None
    if prod_paths is not None:
        prods = {str(k).strip().upper(): Path(v) for k, v in prod_paths.items()}
    elif v33_dir is not None:
        base = Path(v33_dir)
        prods = {
            key: base / _DB_FILENAMES[key]
            for key in ("HERAT", "XAU", "ABSHODEH", "MASTER")
        }
    else:
        prods = None

    report = db_store.bootstrap_production_dbs_from_labs(
        labs, prods, overwrite=bool(overwrite)
    )

    # Ensure all V3.3 DBs exist with the complete schema.
    if v33_dir is not None:
        db_store.init_all_v33_dbs(v33_dir)
    if prods is None:
        db_store.init_all_v33_dbs(contracts.V33_DATA_DIR)
    else:
        for key, path in prods.items():
            if key in _INIT_FUNCS:
                _INIT_FUNCS[key](path)
    return report


# ---------------------------------------------------------------------------
# Read-only live data loader
# ---------------------------------------------------------------------------
def load_live_data(
    origin_epoch: int,
    *,
    ohlcv_db: Path | str,
    market_store_db: Path | str | None,
    news_db: Path | str | None = None,
    macro_db: Path | str | None = None,
    lookback_sec: int | None = None,
    yahoo_cache_dir: Path | str | None = None,
    include_intermarket: bool = True,
    market_store_limit: int = 500000,
) -> dict[str, Any]:
    """Load a strictly causal, bounded recent lookback from read-only feeds."""

    T = int(origin_epoch)
    lookback = int(lookback_sec if lookback_sec is not None else DEFAULT_LIVE_LOOKBACK_SEC)
    since = int(T - max(60, lookback))
    warnings: list[str] = []
    bars: dict[str, dict[str, np.ndarray]] = {}
    try:
        bars = live_feeds.load_ohlcv_bars(
            list(LIVE_SERIES_CODES), since, until_epoch=T, ohlcv_db=ohlcv_db
        )
    except Exception as exc:
        warnings.append(f"ohlcv_load_failed: {type(exc).__name__}")
        bars = {}

    offers: dict[str, Any] = {}
    if market_store_db is not None and Path(market_store_db).exists():
        # Desks need at most 48h of offer streams; avoid loading 9 full days
        offer_since = int(max(since, T - min(lookback, 48 * 3600)))
        for code in LIVE_OFFER_SOURCES:
            try:
                stream = live_feeds.load_recent_offers(
                    code,
                    offer_since,
                    until_epoch=T,
                    market_store_db=market_store_db,
                    limit=int(market_store_limit),
                )
                if len(stream.get("epoch_s", [])) > 0:
                    offers[code] = stream
            except Exception as exc:
                warnings.append(f"offer_load_failed:{code}:{type(exc).__name__}")

    news: dict[str, Any] = {"raw_items": [], "clusters": [], "analyses": []}
    if news_db is not None and Path(news_db).exists():
        try:
            news = live_feeds.load_recent_news(since, until_epoch=T, news_db=news_db)
            if isinstance(news, dict):
                try:
                    news["normalized_items"] = desk_common.normalize_news_items(news)
                except Exception:
                    pass
        except Exception as exc:
            warnings.append(f"news_load_failed: {type(exc).__name__}")

    macro: dict[str, Any] = {"events": [], "us_equity_watch": [], "meta": {}}
    if macro_db is not None and Path(macro_db).exists():
        try:
            macro = live_feeds.load_recent_macro(
                since,
                until_epoch=T,
                macro_db=macro_db,
                include_upcoming_sec=72 * 3600,
            )
        except Exception as exc:
            warnings.append(f"macro_load_failed: {type(exc).__name__}")

    intermarket: dict[str, Any] | None = None
    if include_intermarket:
        try:
            cache_dir = (
                Path(yahoo_cache_dir)
                if yahoo_cache_dir is not None
                else contracts.DEFAULT_V33_CACHE_DIR
            )
            loaded = live_feeds.load_cached_yahoo_intermarket(
                cache_dir, refresh=False, max_age_sec=3600
            )
            intermarket = loaded if loaded else None
        except Exception as exc:
            warnings.append(f"intermarket_load_failed: {type(exc).__name__}")
            intermarket = None

    return {
        "origin_epoch": T,
        "lookback_sec": lookback,
        "bars": bars,
        "offers": offers,
        "news": news,
        "macro": macro,
        "intermarket": intermarket,
        "warnings": warnings,
    }


def _spot_from_live_bars(live_data: Mapping[str, Any], code: str, T: int) -> float:
    bars_coll = live_data.get("bars") if isinstance(live_data.get("bars"), Mapping) else {}
    series = bars_coll.get(code)
    if not series:
        return 0.0
    filtered = desk_common.filter_bars_causal(series, int(T))
    _, price, _ = desk_common.latest_bar_at(filtered, int(T))
    value = desk_common.safe_float(price, 0.0)
    return float(value) if value > 0.0 else 0.0


def prepare_desk_live_data(
    live_data: Mapping[str, Any] | None, origin_epoch: int
) -> dict[str, dict[str, Any]]:
    """Return per-desk live views with each desk's own causal spot key."""

    base = dict(live_data or {})
    T = int(origin_epoch)
    herat = dict(base)
    herat_spot = _spot_from_live_bars(base, "HERAT_PAPER_TOMORROW", T)
    if herat_spot > 0.0:
        herat["spot_price_toman"] = herat_spot
    xau = dict(base)
    xau_spot = _spot_from_live_bars(base, "XAUUSD", T)
    if xau_spot > 0.0:
        xau["spot_price_usd"] = xau_spot
    absh = dict(base)
    abs_spot = _spot_from_live_bars(base, "ABSHODEH_PAPER_TOMORROW", T)
    if abs_spot > 0.0:
        absh["spot_price_toman"] = abs_spot
    return {"HERAT": herat, "XAU": xau, "ABSHODEH": absh}


def _latest_offer_price(
    live_data: Mapping[str, Any], source: str, T: int, *, usd: bool = False
) -> float | None:
    offers = live_data.get("offers") if isinstance(live_data.get("offers"), Mapping) else {}
    stream = offers.get(source)
    if not isinstance(stream, Mapping):
        return None
    ep = np.asarray(stream.get("epoch_s", []), dtype=np.int64)
    if ep.size == 0:
        return None
    key = "price_usd" if usd else "price_toman"
    px = np.asarray(stream.get(key, stream.get("price", [])), dtype=np.float64)
    if px.size != ep.size:
        return None
    avail = np.asarray(stream.get("available_epoch_s", ep), dtype=np.int64)
    if avail.size != ep.size:
        avail = ep
    idx = int(np.searchsorted(ep, int(T), side="right")) - 1
    if idx < 0:
        return None
    for i in range(idx, -1, -1):
        if int(avail[i]) <= int(T) and math.isfinite(float(px[i])) and float(px[i]) > 0:
            return float(px[i])
    return None


def _latest_intermarket_level(
    live_data: Mapping[str, Any], key: str, T: int
) -> float | None:
    inter = live_data.get("intermarket")
    if not isinstance(inter, Mapping):
        return None
    arrs = inter.get(key)
    if not isinstance(arrs, Mapping):
        return None
    avail = np.asarray(arrs.get("avail_epoch", arrs.get("open_epoch", [])), dtype=np.int64)
    close = np.asarray(arrs.get("close", []), dtype=np.float64)
    if avail.size == 0 or avail.size != close.size:
        return None
    idx = int(np.searchsorted(avail, int(T), side="right")) - 1
    if idx < 0:
        return None
    val = float(close[idx])
    return val if math.isfinite(val) and val > 0 else None


# ---------------------------------------------------------------------------
# Desk grid-row builders (exact db_store column layouts)
# ---------------------------------------------------------------------------
def _bar_tuple(bars_coll: Mapping[str, Any], code: str, T: int) -> tuple[int | None, float | None, int | None]:
    series = bars_coll.get(code)
    if not series:
        return None, None, None
    ep, px, lag = desk_common.latest_bar_at(series, int(T))
    return (
        None if ep is None else int(ep),
        None if px is None else float(px),
        None if lag is None else int(lag),
    )


def _build_herat_grid_row(
    T: int, result: Mapping[str, Any], live_data: Mapping[str, Any]
) -> dict[str, Any]:
    T_i = int(T)
    tp = desk_common.tehran_parts(T_i)
    meta = result.get("meta") if isinstance(result.get("meta"), Mapping) else {}
    clock = meta.get("clock") if isinstance(meta.get("clock"), Mapping) else None
    if not clock:
        clock = _desk_herat._herat_clock_features(T_i)
    bars_coll = live_data.get("bars") if isinstance(live_data.get("bars"), Mapping) else {}
    ep, px, _ = _bar_tuple(bars_coll, "HERAT_PAPER_TOMORROW", T_i)
    spot = desk_common.safe_float(result.get("spot_price"), 0.0)
    if spot <= 0.0 and px is not None and px > 0.0:
        spot = float(px)
    return {
        "origin_epoch": T_i,
        "tehran_dt": tp["dt"].strftime("%Y-%m-%d %H:%M:%S"),
        "tehran_date": str(tp["date"]),
        "tehran_hour": int(tp["hour"]),
        "jalali_weekday": int(tp["jalali_weekday"]),
        "session_phase": str(clock.get("session_phase") or "OFF_HOURS"),
        "spot_price_toman": float(spot),
        "last_bar_epoch": int(ep if ep is not None else T_i - 60),
        "split_tag": str(result.get("split_tag") or desk_common.split_tag_for_epoch(T_i)),
        "wf_fold": 0,
    }


def _build_xau_grid_row(
    T: int, result: Mapping[str, Any], live_data: Mapping[str, Any]
) -> dict[str, Any]:
    T_i = int(T)
    up = desk_common.utc_parts(T_i)
    macro_obj = live_data.get("macro") if isinstance(live_data.get("macro"), Mapping) else None
    macro_evs = macro_obj.get("events") if isinstance(macro_obj, Mapping) else None
    clock = _desk_xau._xau_clock_features(T_i, macro_events=macro_evs)
    bars_coll = live_data.get("bars") if isinstance(live_data.get("bars"), Mapping) else {}
    ep, px, lag = _bar_tuple(bars_coll, "XAUUSD", T_i)
    spot = desk_common.safe_float(result.get("spot_price"), 0.0)
    if spot <= 0.0 and px is not None and px > 0.0:
        spot = float(px)
    paxg = _latest_offer_price(live_data, "BINANCE_PAXG_PUBLIC_API", T_i, usd=True)
    paxg_basis = None
    if paxg is not None and spot > 0.0 and paxg > 0.0:
        # Match desk_xau.py sign convention: +1e4 * ln(PAXG / XAU).
        val = 10000.0 * math.log(paxg / spot)
        paxg_basis = float(val) if math.isfinite(val) else None
    dxy = _latest_intermarket_level(live_data, "DXY", T_i)
    us10y = _latest_intermarket_level(live_data, "US10Y", T_i)
    vix = _latest_intermarket_level(live_data, "VIX", T_i)
    spx = _latest_intermarket_level(live_data, "SPX", T_i)
    silver = _latest_intermarket_level(live_data, "SILVER", T_i)
    comex = _latest_intermarket_level(live_data, "COMEX_GC", T_i)
    gs_ratio = None
    if silver is not None and spot > 0.0 and silver > 0.0:
        val = spot / silver
        gs_ratio = float(val) if math.isfinite(val) else None
    comex_basis = None
    if comex is not None and spot > 0.0 and comex > 0.0:
        # Match desk_xau.py sign convention: +1e4 * ln(COMEX / XAU).
        val = 10000.0 * math.log(comex / spot)
        comex_basis = float(val) if math.isfinite(val) else None
    return {
        "origin_epoch": T_i,
        "utc_dt": up["dt"].strftime("%Y-%m-%d %H:%M:%S"),
        "utc_date": str(up["date"]),
        "utc_hour": int(up["hour"]),
        "utc_minute": int(up["minute"]),
        "utc_weekday": int(up["weekday"]),
        "session_phase": str(clock.get("session_phase") or "MAINT_OR_CLOSED"),
        "clock_regime": str(clock.get("clock_regime") or "STANDARD_SESSION"),
        "spot_price_usd": float(spot),
        "last_bar_epoch": int(ep if ep is not None else T_i - 60),
        "bar_lag_sec": int(lag if lag is not None else 0),
        "paxg_usd": paxg,
        "paxg_basis_bps": paxg_basis,
        "dxy_level": dxy,
        "us10y_level": us10y,
        "vix_level": vix,
        "spx_level": spx,
        "silver_usd": silver,
        "gold_silver_ratio": gs_ratio,
        "comex_gc_usd": comex,
        "comex_basis_bps": comex_basis,
        "split_tag": str(result.get("split_tag") or desk_common.split_tag_for_epoch(T_i)),
        "wf_fold": 0,
    }


def _build_abshodeh_grid_row(
    T: int, result: Mapping[str, Any], live_data: Mapping[str, Any]
) -> dict[str, Any]:
    T_i = int(T)
    tp = desk_common.tehran_parts(T_i)
    clock = _desk_abshodeh._abshodeh_clock_features(T_i)
    bars_coll = live_data.get("bars") if isinstance(live_data.get("bars"), Mapping) else {}
    pn_ep, pn_px, _ = _bar_tuple(bars_coll, "ABSHODEH_PAPER_TOMORROW", T_i)
    _, her_px, her_lag = _bar_tuple(bars_coll, "HERAT_PAPER_TOMORROW", T_i)
    _, xau_px, xau_lag = _bar_tuple(bars_coll, "XAUUSD", T_i)
    _, usdt_px, usdt_lag = _bar_tuple(bars_coll, "USDT_IRT", T_i)
    spot = desk_common.safe_float(result.get("spot_price"), 0.0)
    if spot <= 0.0 and pn_px is not None and pn_px > 0.0:
        spot = float(pn_px)
    parity: float | None = None
    bubble_toman: float | None = None
    bubble_bps: float | None = None
    parity_valid = 0
    if her_px is not None and xau_px is not None and her_px > 0.0 and xau_px > 0.0:
        candidate = float(xau_px * her_px * contracts.PARITY_FACTOR)
        if math.isfinite(candidate) and candidate > 0.0:
            parity = candidate
            parity_valid = 1
            if spot > 0.0:
                bubble_toman = float(spot - parity)
                cand_bps = 10000.0 * math.log(spot / parity)
                bubble_bps = float(cand_bps) if math.isfinite(cand_bps) else None
    xau_closed = int(
        clock.get(
            "xau_is_weekend_closed",
            int(desk_common.is_xau_weekend_closed(T_i)),
        )
    )
    return {
        "origin_epoch": T_i,
        "tehran_dt": tp["dt"].strftime("%Y-%m-%d %H:%M:%S"),
        "tehran_date": str(tp["date"]),
        "tehran_hour": int(tp["hour"]),
        "tehran_minute": int(tp["minute"]),
        "jalali_weekday": int(tp["jalali_weekday"]),
        "session_phase": str(clock.get("session_phase") or "OFF_HOURS"),
        "weekend_regime": str(clock.get("weekend_regime") or "WEEKDAY_ALL_OPEN"),
        "spot_price_toman": float(spot),
        "last_bar_epoch": int(pn_ep if pn_ep is not None else T_i - 60),
        "herat_toman": None if her_px is None else float(her_px),
        "xau_usd": None if xau_px is None else float(xau_px),
        "usdt_toman": None if usdt_px is None else float(usdt_px),
        "parity_toman": parity,
        "bubble_toman": bubble_toman,
        "bubble_level_bps": bubble_bps,
        "herat_lag_sec": None if her_lag is None else int(her_lag),
        "xau_lag_sec": None if xau_lag is None else int(xau_lag),
        "usdt_lag_sec": None if usdt_lag is None else int(usdt_lag),
        "xau_is_weekend_closed": xau_closed,
        "parity_valid": parity_valid,
        "split_tag": str(result.get("split_tag") or desk_common.split_tag_for_epoch(T_i)),
        "wf_fold": 0,
    }


# ---------------------------------------------------------------------------
# Step A: strict maturity settlement across all 4 V3.3 DBs
# ---------------------------------------------------------------------------
def _min_unsettled_origin(
    paths: Mapping[str, Any],
    latest_closed: int,
    latest_by_desk: Mapping[str, int] | None = None,
) -> int | None:
    mins: list[int] = []
    specs = (
        ("HERAT", "decision_grid", "settled_outcomes", "spot_price_toman"),
        ("XAU", "decision_grid", "settled_outcomes", "spot_price_usd"),
        ("ABSHODEH", "decision_grid", "settled_outcomes", "spot_price_toman"),
        ("MASTER", "master_decision_grid", "master_settled_outcomes", "spot_abshodeh_toman"),
    )
    for key, grid_tbl, set_tbl, spot_col in specs:
        p = Path(paths[key])
        if not p.exists():
            continue
        desk_latest = int(
            (latest_by_desk or {}).get(key, latest_closed)
        )
        if desk_latest <= 0:
            continue
        try:
            conn = db_store.open_ro(p)
            try:
                row = conn.execute(
                    f"SELECT MIN(g.origin_epoch) FROM {grid_tbl} g "
                    f"WHERE g.{spot_col} > 0 AND g.origin_epoch + 1800 <= ? "
                    f"AND (SELECT COUNT(*) FROM {set_tbl} s "
                    "WHERE s.origin_epoch = g.origin_epoch "
                    "AND s.origin_epoch + s.horizon_min * 60 <= ?) < "
                    "CASE "
                    "WHEN g.origin_epoch + 14400 <= ? THEN 4 "
                    "WHEN g.origin_epoch + 7200 <= ? THEN 3 "
                    "WHEN g.origin_epoch + 3600 <= ? THEN 2 "
                    "ELSE 1 END",
                    (desk_latest, desk_latest, desk_latest, desk_latest, desk_latest),
                ).fetchone()
                if row is not None and row[0] is not None:
                    mins.append(int(row[0]))
            finally:
                conn.close()
        except sqlite3.Error:
            return 0
    return min(mins) if mins else None


def _settle_all(
    paths: Mapping[str, Any], ohlcv_db: Path | str, *, dry_run: bool = False
) -> dict[str, Any]:
    ohlcv_path = Path(ohlcv_db)
    series_latest: dict[str, int] = {}
    conn = db_store.open_ro(ohlcv_path)
    try:
        for sc in ("HERAT_PAPER_TOMORROW", "XAUUSD", "ABSHODEH_PAPER_TOMORROW"):
            r = conn.execute(
                "SELECT MAX(bar_epoch) FROM minute_bars WHERE series_code = ?",
                (sc,),
            ).fetchone()
            if r is not None and r[0] is not None:
                series_latest[sc] = int(r[0]) + 60
        row = conn.execute("SELECT MAX(bar_epoch) FROM minute_bars").fetchone()
    finally:
        conn.close()
    max_bar = int(row[0]) if row is not None and row[0] is not None else None
    latest_closed = int(max_bar + 60) if max_bar is not None else 0
    counts: dict[str, Any] = {
        "HERAT": 0,
        "XAU": 0,
        "ABSHODEH": 0,
        "MASTER": 0,
        "latest_closed_bar_epoch": latest_closed,
        "total": 0,
    }
    if max_bar is None or dry_run:
        return counts

    her_latest = int(series_latest.get("HERAT_PAPER_TOMORROW", latest_closed))
    xau_latest = int(series_latest.get("XAUUSD", latest_closed))
    abs_latest = int(series_latest.get("ABSHODEH_PAPER_TOMORROW", latest_closed))
    pair_latest = min(
        v for v in (her_latest, abs_latest) if v > 0
    ) if (her_latest > 0 or abs_latest > 0) else latest_closed
    # Prevent premature permanent TARGET_XAU_STALE during weekday feed lag.
    if pair_latest > 0 and xau_latest > 0 and not desk_common.is_xau_weekend_closed(pair_latest):
        cross_latest = min(pair_latest, xau_latest)
    else:
        cross_latest = pair_latest
    abs_settle_latest = cross_latest
    master_settle_latest = cross_latest

    min_unsettled = _min_unsettled_origin(
        paths,
        latest_closed,
        latest_by_desk={
            "HERAT": her_latest,
            "XAU": xau_latest,
            "ABSHODEH": abs_settle_latest,
            "MASTER": master_settle_latest,
        },
    )
    if min_unsettled is None:
        return counts
    # Cap lookback to 14d so stale weekend/gap origins never force full-DB reloads;
    # pass min_origin_epoch to db_store so older unsettled rows are NEVER corrupted
    # as NO_BAR_IN_WINDOW. Load XAUUSD with extra 5d lookback so pre-closure close
    # is always available across weekends and multi-day holidays.
    floor_14d = max(0, int(latest_closed) - 14 * 86400)
    since_ep = max(floor_14d, int(min_unsettled) - 3600)
    min_orig_guard = max(0, since_ep + 3600)
    xau_since_ep = max(0, since_ep - 5 * 86400)

    bars = live_feeds.load_ohlcv_bars(
        ["HERAT_PAPER_TOMORROW", "ABSHODEH_PAPER_TOMORROW"],
        since_ep,
        ohlcv_db=ohlcv_path,
    )
    xau_bars = live_feeds.load_ohlcv_bars(
        ["XAUUSD"],
        xau_since_ep,
        ohlcv_db=ohlcv_path,
    )
    bars["XAUUSD"] = xau_bars.get("XAUUSD", {})

    def _close_ep_px(series: Mapping[str, Any]) -> tuple[np.ndarray, np.ndarray]:
        ep = np.asarray(series.get("bar_epoch", []), dtype=np.int64)
        px = np.asarray(series.get("close", []), dtype=np.float64)
        return (ep + 60 if ep.size else ep), px

    her_ep, her_px = _close_ep_px(bars.get("HERAT_PAPER_TOMORROW", {}))
    xau_ep, xau_px = _close_ep_px(bars.get("XAUUSD", {}))
    abs_ep, abs_px = _close_ep_px(bars.get("ABSHODEH_PAPER_TOMORROW", {}))

    conn = db_store.open_rw(Path(paths["HERAT"]))
    try:
        counts["HERAT"] = db_store.settle_matured_desk_outcomes(
            conn, "HERAT", her_latest, her_ep, her_px,
            min_origin_epoch=min_orig_guard,
        )
    finally:
        conn.close()

    conn = db_store.open_rw(Path(paths["XAU"]))
    try:
        counts["XAU"] = db_store.settle_matured_desk_outcomes(
            conn, "XAU", xau_latest, xau_ep, xau_px,
            min_origin_epoch=min_orig_guard,
        )
    finally:
        conn.close()

    conn = db_store.open_rw(Path(paths["ABSHODEH"]))
    try:
        counts["ABSHODEH"] = db_store.settle_matured_desk_outcomes(
            conn,
            "ABSHODEH",
            abs_settle_latest,
            abs_ep,
            abs_px,
            secondary_close_prices={
                "herat": {"close_epochs": her_ep, "close_prices": her_px},
                "xau": {"close_epochs": xau_ep, "close_prices": xau_px},
            },
            min_origin_epoch=min_orig_guard,
        )
    finally:
        conn.close()

    conn = db_store.open_rw(Path(paths["MASTER"]))
    try:
        counts["MASTER"] = db_store.settle_matured_master_outcomes(
            conn,
            master_settle_latest,
            {"close_epochs": abs_ep, "close_prices": abs_px},
            {"close_epochs": her_ep, "close_prices": her_px},
            {"close_epochs": xau_ep, "close_prices": xau_px},
            min_origin_epoch=min_orig_guard,
        )
    finally:
        conn.close()

    counts["total"] = int(
        counts["HERAT"] + counts["XAU"] + counts["ABSHODEH"] + counts["MASTER"]
    )
    return counts


# ---------------------------------------------------------------------------
# Bundle loader
# ---------------------------------------------------------------------------
def _load_bundle(bundle_path: Path | str) -> tuple[dict[str, Any], dict[str, Any]]:
    path = Path(bundle_path)
    if not path.exists():
        raise FileNotFoundError(f"V3.3 bundle not found: {path}")
    with open(path, "rb") as fh:
        bundle = pickle.load(fh)
    if not isinstance(bundle, Mapping):
        raise ValueError(f"invalid V3.3 bundle payload: {path}")
    states = bundle.get("states") or bundle.get("engines") or bundle
    if not isinstance(states, Mapping):
        raise ValueError(f"invalid V3.3 bundle states: {path}")
    required = {"HERAT", "XAU", "ABSHODEH", "MASTER"}
    missing = sorted(k for k in required if k not in states)
    if missing:
        raise ValueError(f"V3.3 bundle missing states: {missing}")
    return dict(bundle), {k: states[k] for k in ("HERAT", "XAU", "ABSHODEH", "MASTER")}


# ---------------------------------------------------------------------------
# Full live cycle
# ---------------------------------------------------------------------------
def run_live_cycle(
    *,
    data_dir: Any | None = None,
    models_dir: Any | None = None,
    v33_dir: Any | None = None,
    latest_json_path: Any | None = None,
    ohlcv_db: Any | None = None,
    market_store_db: Any | None = None,
    news_db: Any | None = None,
    macro_db: Any | None = None,
    herat_db: Any | None = None,
    xau_db: Any | None = None,
    abshodeh_db: Any | None = None,
    master_db: Any | None = None,
    bundle_path: Any | None = None,
    settle_only: bool = False,
    dry_run: bool = False,
    use_llm: bool = True,
    skip_llm_off_hours: bool = False,
    origin_epoch: int | None = None,
    llm_api_key: str | None = None,
    llm_model_id: str | None = None,
    daily_budget_usd: float = 2.0,
    yahoo_cache_dir: Any | None = None,
    lookback_sec: int | None = None,
    bootstrap_dbs: bool = False,
    lab_dir: Any | None = None,
    overwrite_bootstrap: bool = False,
    verbose: bool = False,
    **kwargs: Any,
) -> dict[str, Any]:
    """Run one complete causal V3.3 Master Brain live cycle."""

    t_start = time.perf_counter()
    from .trainer import _resolve_data_paths  # lazy to avoid module cycles

    paths = _resolve_data_paths(
        data_dir=data_dir,
        v33_dir=v33_dir,
        ohlcv_db=ohlcv_db,
        market_store_db=market_store_db,
        news_db=news_db,
        macro_db=macro_db,
        herat_db=herat_db,
        xau_db=xau_db,
        abshodeh_db=abshodeh_db,
        master_db=master_db,
    )
    base = Path(paths["base"])
    models_path = _resolve_models_dir(
        models_dir, base, data_dir=data_dir, v33_dir=v33_dir
    )
    latest_path = _resolve_latest_json(
        latest_json_path, base, data_dir=data_dir, v33_dir=v33_dir
    )

    if bootstrap_dbs:
        bootstrap_from_labs(
            lab_dir=lab_dir,
            overwrite=overwrite_bootstrap,
            prod_paths={
                key: paths[key]
                for key in ("HERAT", "XAU", "ABSHODEH", "MASTER")
            },
        )
    if not dry_run:
        _ensure_v33_dbs(paths)

    # ---- Step A: settle matured outcomes across all 4 production DBs ----
    settlement_counts = _settle_all(paths, paths["OHLCV"], dry_run=dry_run)

    # ---- Step B: settle-only early exit ----
    if settle_only:
        master_path = Path(paths["MASTER"])
        scorecard = (
            compute_master_scorecard(master_db=master_path)
            if master_path.exists()
            else compute_master_scorecard(None)
        )
        return desk_common.sanitize_json(
            {
                "ok": True,
                "settle_only": True,
                "dry_run": bool(dry_run),
                "origin_epoch": None,
                "latest_closed_bar_epoch": int(
                    settlement_counts.get("latest_closed_bar_epoch", 0)
                ),
                "settlement_counts": settlement_counts,
                "scorecard": scorecard,
                "runtime_sec": round(float(time.perf_counter() - t_start), 3),
            }
        )

    # ---- Step C: bundle + causal live lookback ----
    bundle_file = (
        Path(bundle_path)
        if bundle_path is not None
        else models_path / BUNDLE_FILENAME
    )
    bundle, states = _load_bundle(bundle_file)
    if origin_epoch is not None:
        T = int(origin_epoch)
    else:
        now = int(time.time())
        T = int(now - (now % 900))
    cache_dir = (
        Path(yahoo_cache_dir) if yahoo_cache_dir is not None else base / "cache"
    )
    live_data = load_live_data(
        T,
        ohlcv_db=paths["OHLCV"],
        market_store_db=paths["MARKET_STORE"],
        news_db=paths.get("NEWS"),
        macro_db=paths.get("MACRO"),
        lookback_sec=lookback_sec,
        yahoo_cache_dir=cache_dir,
    )
    desk_lives = prepare_desk_live_data(live_data, T)

    herat_engine = HeratDeskEngine.from_state(states["HERAT"])
    xau_engine = XauDeskEngine.from_state(states["XAU"])
    abs_engine = AbshodehDeskEngine.from_state(states["ABSHODEH"])
    master_engine = MasterBrainEngine.from_state(states["MASTER"])

    effective_use_llm = bool(use_llm) and not bool(dry_run)
    tp_now = desk_common.tehran_parts(T)
    tehran_hour = int(tp_now["hour"])
    is_iran_friday = int(tp_now["jalali_weekday"]) == 6
    off_hours_llm_gated = bool(
        skip_llm_off_hours and (tehran_hour < 9 or tehran_hour >= 22 or is_iran_friday)
    )
    desk_local_use_llm = bool(effective_use_llm and not off_hours_llm_gated)
    xau_closed = bool(desk_common.is_xau_weekend_closed(T))
    xau_open = bool(desk_common.is_xau_market_open(T))
    xau_use_llm = bool(effective_use_llm and xau_open)
    master_budget_db = Path(paths["MASTER"]) if not dry_run else None

    # Validate the allowed LLM model id early (before any DB mutation or threads).
    if llm_model_id is not None:
        desk_common.validate_llm_model_id(llm_model_id)
    # Never forward a single caller api_key across incompatible providers.
    if llm_model_id is not None:
        desk_api_key = master_api_key = llm_api_key
    else:
        desk_api_key = llm_api_key
        master_api_key = None

    def _run_desk_thread(key: str) -> dict[str, Any]:
        p = Path(paths[key])
        t_conn = db_store.open_ro(p) if p.exists() else None
        try:
            if key == "HERAT":
                return herat_engine.predict_origin(
                    T, states["HERAT"], desk_lives["HERAT"], t_conn,
                    use_llm=desk_local_use_llm, api_key=desk_api_key,
                    model_id=llm_model_id, daily_budget_usd=daily_budget_usd,
                    budget_db_path=master_budget_db,
                )
            if key == "XAU":
                return xau_engine.predict_origin(
                    T, states["XAU"], desk_lives["XAU"], t_conn,
                    use_llm=xau_use_llm, api_key=desk_api_key,
                    model_id=llm_model_id, daily_budget_usd=daily_budget_usd,
                    budget_db_path=master_budget_db,
                )
            return abs_engine.predict_origin(
                T, states["ABSHODEH"], desk_lives["ABSHODEH"], t_conn,
                use_llm=desk_local_use_llm, api_key=desk_api_key,
                model_id=llm_model_id, daily_budget_usd=daily_budget_usd,
                budget_db_path=master_budget_db,
            )
        finally:
            if t_conn is not None:
                try:
                    t_conn.close()
                except sqlite3.Error:
                    pass

    conns: dict[str, sqlite3.Connection | None] = {}
    try:
        # ---- Step D: Specialist Desk predictions in parallel (RO per-thread conns) ----
        with ThreadPoolExecutor(max_workers=3) as pool:
            f_her = pool.submit(_run_desk_thread, "HERAT")
            f_xau = pool.submit(_run_desk_thread, "XAU")
            f_abs = pool.submit(_run_desk_thread, "ABSHODEH")
            herat_res = f_her.result()
            xau_res = f_xau.result()
            abs_res = f_abs.result()
        desk_results = {
            "HERAT": herat_res,
            "XAU": xau_res,
            "ABSHODEH": abs_res,
        }

        for key in ("HERAT", "XAU", "ABSHODEH", "MASTER"):
            p = Path(paths[key])
            if not dry_run:
                conns[key] = db_store.open_rw(p)
            elif p.exists():
                conns[key] = db_store.open_ro(p)
            else:
                conns[key] = None

        grid_rows = {
            "HERAT": _build_herat_grid_row(T, herat_res, live_data),
            "XAU": _build_xau_grid_row(T, xau_res, live_data),
            "ABSHODEH": _build_abshodeh_grid_row(T, abs_res, live_data),
        }
        db_writes: dict[str, dict[str, int]] = {
            "HERAT": {},
            "XAU": {},
            "ABSHODEH": {},
            "MASTER": {},
        }
        if not dry_run:
            for key, res in (
                ("HERAT", herat_res),
                ("XAU", xau_res),
                ("ABSHODEH", abs_res),
            ):
                conn = conns.get(key)
                if conn is None:
                    continue
                db_writes[key]["decision_grid"] = db_store.upsert_desk_grid_row(
                    conn, key, grid_rows[key]
                )
                tables = res.get("tables") if isinstance(res.get("tables"), Mapping) else {}
                for table_name in (
                    "pod1_tech_signals",
                    "pod2_pattern_signals",
                    "pod3_news_signals",
                    "pod4_time_signals",
                ):
                    rows = tables.get(table_name) or []
                    db_writes[key][table_name] = (
                        db_store.upsert_desk_signal(conn, key, table_name, rows)
                        if rows
                        else 0
                    )
                brain_rows = (
                    res.get("desk_brain_signals")
                    or tables.get("desk_brain_signals")
                    or []
                )
                db_writes[key]["desk_brain_signals"] = (
                    db_store.upsert_desk_signal(
                        conn, key, "desk_brain_signals", brain_rows
                    )
                    if brain_rows
                    else 0
                )

        # ---- Step E: Central Master Brain prediction + upserts ----
        master_conn = conns.get("MASTER")
        scorecard = (
            compute_master_scorecard(master_conn, as_of_epoch=T)
            if master_conn is not None
            else (
                compute_master_scorecard(master_db=paths["MASTER"], as_of_epoch=T)
                if Path(paths["MASTER"]).exists()
                else compute_master_scorecard(None, as_of_epoch=T)
            )
        )
        master_res = master_engine.predict_origin(
            T,
            desk_results,
            live_data,
            master_conn,
            master_db_path=paths["MASTER"],
            use_llm=desk_local_use_llm,
            api_key=master_api_key,
            model_id=llm_model_id,
            daily_budget_usd=daily_budget_usd,
            budget_conn=master_conn if (not dry_run and master_conn is not None) else None,
            budget_db_path=None if (not dry_run and master_conn is not None) else master_budget_db,
            scorecard_snapshot=scorecard,
        )
        if not dry_run and master_conn is not None:
            db_writes["MASTER"] = {
                "master_decision_grid": db_store.upsert_master_grid_row(
                    master_conn, master_res["grid_row"]
                ),
                "desk_relay_signals": db_store.upsert_desk_relay(
                    master_conn, master_res["relay_rows"]
                ),
                "master_brain_signals": db_store.upsert_master_signal(
                    master_conn, master_res["signal_rows"]
                ),
                "master_directional_signals": db_store.upsert_master_directional_signal(
                    master_conn, master_res["directional_rows"]
                ),
            }

        # ---- Step F: rich v33_master_latest.json snapshot ----
        grid_row = master_res.get("grid_row") if isinstance(master_res.get("grid_row"), Mapping) else {}
        snapshot = dict(master_res.get("snapshot") or {})
        snapshot["schema_version"] = LATEST_JSON_SCHEMA
        snapshot["engine_version"] = str(bundle.get("engine_version") or contracts.ENGINE_VERSION)
        snapshot["generated_at_utc"] = snapshot.get("generated_at_utc") or contracts.utc_now_iso()
        snapshot["origin_epoch"] = int(T)
        snapshot["origin_tehran"] = snapshot.get("origin_tehran") or grid_row.get("tehran_dt")
        snapshot["abshodeh_spot_toman"] = desk_common.safe_float(
            snapshot.get("abshodeh_spot_toman", grid_row.get("spot_abshodeh_toman")), 0.0
        )
        snapshot["herat_spot_toman"] = desk_common.safe_float(
            snapshot.get("herat_spot_toman", grid_row.get("spot_herat_toman")), 0.0
        )
        snapshot["xau_spot_usd"] = desk_common.safe_float(
            snapshot.get("xau_spot_usd", grid_row.get("spot_xau_usd")), 0.0
        )
        snapshot["current_bubble_toman"] = desk_common.safe_float(
            snapshot.get("current_bubble_toman", grid_row.get("bubble_toman")), 0.0
        )
        snapshot["current_bubble_bps"] = desk_common.safe_float(
            snapshot.get("current_bubble_bps", grid_row.get("bubble_level_bps")), 0.0
        )
        snapshot["xau_is_weekend_closed"] = bool(xau_closed)

        desk_llm: dict[str, Any] = {}
        for key, res in desk_results.items():
            meta = res.get("meta") if isinstance(res.get("meta"), Mapping) else {}
            llm = meta.get("llm") if isinstance(meta.get("llm"), Mapping) else {}
            desk_llm[key] = {
                "used": bool(llm.get("used")),
                "tier": llm.get("tier"),
                "model_id": llm.get("model_id") or contracts.V33_LLM_MODEL_ID,
                "llm_calls": int(llm.get("llm_calls", 0) or 0),
                "error": llm.get("error"),
                "spend_usd_today": desk_common.safe_float(llm.get("spend_usd_today"), 0.0),
            }
        base_usage = dict(snapshot.get("llm_usage") or {})
        base_usage["model_id"] = base_usage.get("model_id") or contracts.V33_MASTER_LLM_MODEL_ID
        base_usage["desk_usage"] = desk_llm
        base_usage["desk_calls_this_cycle"] = {
            key: int(info["llm_calls"]) for key, info in desk_llm.items()
        }
        base_usage["total_calls_this_cycle"] = int(
            base_usage.get("calls_this_cycle", 0) or 0
        ) + sum(int(info["llm_calls"]) for info in desk_llm.values())
        # Ensure off-hours cycles never falsely report 0.0 spend when desks (e.g. XAU) spent budget.
        utc_day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        true_spend = desk_common._get_llm_spend(master_conn, utc_day, desk_key="GLOBAL")
        max_desk_spend = max((info["spend_usd_today"] for info in desk_llm.values()), default=0.0)
        base_usage["spend_usd_today"] = max(
            desk_common.safe_float(base_usage.get("spend_usd_today"), 0.0),
            float(true_spend),
            float(max_desk_spend),
        )
        base_usage["secrets_logged"] = False
        snapshot["llm_usage"] = base_usage
        snapshot["settlement_counts"] = dict(settlement_counts)
        snapshot["scorecard"] = scorecard
        snapshot = desk_common.sanitize_json(snapshot)

        written_path: str | None = None
        if not dry_run:
            json_text = json.dumps(
                snapshot,
                ensure_ascii=False,
                indent=2,
                allow_nan=False,
            )
            _atomic_write_text(latest_path, json_text)
            written_path = str(latest_path)

        desk_meta = {
            key: desk_common.sanitize_json(res.get("meta") or {})
            for key, res in desk_results.items()
        }
        result = {
            "ok": True,
            "dry_run": bool(dry_run),
            "origin_epoch": int(T),
            "origin_tehran": snapshot.get("origin_tehran"),
            "xau_is_weekend_closed": bool(snapshot.get("xau_is_weekend_closed")),
            "bundle_path": str(bundle_file),
            "models_dir": str(models_path),
            "latest_json_path": written_path,
            "latest_json_target": str(latest_path),
            "settlement_counts": settlement_counts,
            "db_writes": db_writes,
            "scorecard": scorecard,
            "llm_usage": snapshot.get("llm_usage"),
            "desks": snapshot.get("desks"),
            "master_horizons": snapshot.get("master_horizons"),
            "desk_meta": desk_meta,
            "snapshot": snapshot,
            "warnings": list(live_data.get("warnings") or []),
            "runtime_sec": round(float(time.perf_counter() - t_start), 3),
        }
        return desk_common.sanitize_json(result)


    finally:
        for conn in conns.values():
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass







