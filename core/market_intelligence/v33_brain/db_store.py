"""Production SQLite storage layer for the V3.3 Master Brain Engine.

Pure Python standard library only (no numpy/torch/lightgbm imports).

Creates and manages the four production SQLite databases that mirror the
verified Herat, XAU, Abshodeh and Master Brain lab schemas:

* ``herat_v33_desk.sqlite3``
* ``xau_v33_desk.sqlite3``
* ``abshodeh_v33_desk.sqlite3``
* ``master_v33_brain.sqlite3`` (plus additive ``master_directional_signals``
  and ``v33_runtime_meta`` tables)

All external/read-only openings use SQLite URI ``mode=ro`` so source databases
and lab snapshots are never mutated.
"""

from __future__ import annotations

import math
import numbers
import os
import sqlite3
from bisect import bisect_right
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from .contracts import (
    DEFAULT_ABSHODEH_DESK_DB,
    DEFAULT_HERAT_DESK_DB,
    DEFAULT_MASTER_BRAIN_DB,
    DEFAULT_XAU_DESK_DB,
    DESK_KEYS,
    HORIZONS_MINUTES,
    PARITY_FACTOR,
    TEHRAN_TZ,
    V33_DATA_DIR,
)

POD_SIGNAL_TABLES: tuple[str, ...] = (
    "pod1_tech_signals",
    "pod2_pattern_signals",
    "pod3_news_signals",
    "pod4_time_signals",
    "desk_brain_signals",
)
RELAY_TIERS: tuple[str, ...] = ("B0_NUMERIC", "DESK_HEAD_LIVE")
MASTER_SIGNAL_TABLES: tuple[str, ...] = (
    "master_brain_signals",
    "master_directional_signals",
)

TARGET_WINDOW_TOL_SEC = 300.0
MAX_PARITY_LAG_SEC = 1800.0
OUTLIER_ABS_BPS = 1500.0

_DB_FILENAMES: dict[str, str] = {
    "HERAT": "herat_v33_desk.sqlite3",
    "XAU": "xau_v33_desk.sqlite3",
    "ABSHODEH": "abshodeh_v33_desk.sqlite3",
    "MASTER": "master_v33_brain.sqlite3",
}


# ---------------------------------------------------------------------------
# Connection helpers
# ---------------------------------------------------------------------------
def _sqlite_ro_uri(path: Path | str) -> str:
    resolved = Path(path).expanduser().resolve()
    return f"{resolved.as_uri()}?mode=ro"


def open_ro(path: Path | str) -> sqlite3.Connection:
    """Open a SQLite database strictly read-only (``mode=ro`` URI).

    The file must already exist; read-only mode never creates or mutates it.
    """

    target = Path(path)
    if not target.exists():
        raise FileNotFoundError(str(target))
    conn = sqlite3.connect(_sqlite_ro_uri(target), uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA query_only=ON")
    return conn


def open_rw(path: Path | str) -> sqlite3.Connection:
    """Open (creating parent directories) a writable WAL-mode SQLite DB."""

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


# ---------------------------------------------------------------------------
# Shared table DDL fragments
# ---------------------------------------------------------------------------
_TOMAN_SIGNAL_COLUMNS: tuple[str, ...] = (
    "origin_epoch",
    "split_tag",
    "spot_price_toman",
    "horizon_min",
    "ttl_sec",
    "expires_epoch",
    "model_name",
    "direction",
    "pred_return_bps",
    "pred_delta_toman",
    "q10_bps",
    "q50_bps",
    "q90_bps",
    "sigma_bps",
    "confidence",
    "regime_tag",
    "payload_json",
)

_USD_SIGNAL_COLUMNS: tuple[str, ...] = (
    "origin_epoch",
    "split_tag",
    "spot_price_usd",
    "horizon_min",
    "ttl_sec",
    "expires_epoch",
    "model_name",
    "direction",
    "pred_return_bps",
    "pred_delta_usd",
    "q10_bps",
    "q50_bps",
    "q90_bps",
    "sigma_bps",
    "confidence",
    "regime_tag",
    "payload_json",
)


def _signal_table_sql(table: str, price_col: str, delta_col: str) -> str:
    return f"""
CREATE TABLE IF NOT EXISTS {table} (
    signal_id INTEGER PRIMARY KEY AUTOINCREMENT,
    origin_epoch INTEGER NOT NULL,
    split_tag TEXT NOT NULL,
    {price_col} REAL NOT NULL,
    horizon_min INTEGER NOT NULL,
    ttl_sec INTEGER NOT NULL,
    expires_epoch INTEGER NOT NULL,
    model_name TEXT NOT NULL,
    direction TEXT NOT NULL,
    pred_return_bps REAL NOT NULL,
    {delta_col} REAL NOT NULL,
    q10_bps REAL,
    q50_bps REAL,
    q90_bps REAL,
    sigma_bps REAL,
    confidence REAL NOT NULL,
    regime_tag TEXT,
    payload_json TEXT,
    UNIQUE(origin_epoch, horizon_min, model_name)
)
"""


# ---------------------------------------------------------------------------
# Herat desk schema
# ---------------------------------------------------------------------------
_HERAT_DECISION_GRID_SQL = """
CREATE TABLE IF NOT EXISTS decision_grid (
    origin_epoch INTEGER PRIMARY KEY,
    tehran_dt TEXT NOT NULL,
    tehran_date TEXT NOT NULL,
    tehran_hour INTEGER NOT NULL,
    jalali_weekday INTEGER NOT NULL,
    session_phase TEXT NOT NULL,
    spot_price_toman REAL NOT NULL,
    last_bar_epoch INTEGER NOT NULL,
    split_tag TEXT NOT NULL,
    wf_fold INTEGER NOT NULL
)
"""

_HERAT_SETTLED_OUTCOMES_SQL = """
CREATE TABLE IF NOT EXISTS settled_outcomes (
    origin_epoch INTEGER NOT NULL,
    horizon_min INTEGER NOT NULL,
    target_epoch INTEGER,
    origin_price_toman REAL NOT NULL,
    target_price_toman REAL,
    actual_delta_toman REAL,
    actual_return_bps REAL,
    is_valid INTEGER NOT NULL,
    invalid_reason TEXT,
    PRIMARY KEY (origin_epoch, horizon_min)
)
"""

_POD3_LIVE_SCRAPE_LOG_FA_SQL = """
CREATE TABLE IF NOT EXISTS pod3_live_scrape_log (
    scrape_id INTEGER PRIMARY KEY AUTOINCREMENT,
    scraped_epoch INTEGER NOT NULL,
    source_id TEXT NOT NULL,
    item_kind TEXT NOT NULL,
    title_fa TEXT NOT NULL,
    severity_tier TEXT NOT NULL,
    direction TEXT NOT NULL,
    is_kept INTEGER NOT NULL,
    drop_reason TEXT,
    cluster_id TEXT,
    extracted_json TEXT
)
"""

_POD3_OFFICIAL_FX_SNAPSHOTS_SQL = """
CREATE TABLE IF NOT EXISTS pod3_official_fx_snapshots (
    snap_id INTEGER PRIMARY KEY AUTOINCREMENT,
    scraped_epoch INTEGER NOT NULL,
    source_key TEXT NOT NULL,
    price_rial REAL,
    price_toman REAL,
    source_time_str TEXT,
    is_fresh INTEGER NOT NULL,
    herat_spot_toman REAL,
    free_vs_official_pct REAL
)
"""

_HERAT_STATIC_INDEX_SQL: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS idx_decision_grid_split_fold "
    "ON decision_grid(split_tag, wf_fold)",
    "CREATE INDEX IF NOT EXISTS idx_decision_grid_tehran_date "
    "ON decision_grid(tehran_date, tehran_hour)",
    "CREATE INDEX IF NOT EXISTS idx_settled_outcomes_origin_horizon "
    "ON settled_outcomes(origin_epoch, horizon_min)",
    "CREATE INDEX IF NOT EXISTS idx_settled_outcomes_horizon_origin "
    "ON settled_outcomes(horizon_min, origin_epoch)",
    "CREATE INDEX IF NOT EXISTS idx_settled_outcomes_valid "
    "ON settled_outcomes(is_valid, horizon_min)",
    "CREATE INDEX IF NOT EXISTS idx_pod3_live_scrape_log_scraped "
    "ON pod3_live_scrape_log(scraped_epoch, source_id)",
    "CREATE INDEX IF NOT EXISTS idx_pod3_live_scrape_log_kept "
    "ON pod3_live_scrape_log(is_kept, scraped_epoch)",
    "CREATE INDEX IF NOT EXISTS idx_pod3_official_fx_snapshots_scraped "
    "ON pod3_official_fx_snapshots(scraped_epoch, source_key)",
)

# ---------------------------------------------------------------------------
# XAU desk schema
# ---------------------------------------------------------------------------
_XAU_DECISION_GRID_SQL = """
CREATE TABLE IF NOT EXISTS decision_grid (
    origin_epoch INTEGER PRIMARY KEY,
    utc_dt TEXT NOT NULL,
    utc_date TEXT NOT NULL,
    utc_hour INTEGER NOT NULL,
    utc_minute INTEGER NOT NULL,
    utc_weekday INTEGER NOT NULL,
    session_phase TEXT NOT NULL,
    clock_regime TEXT NOT NULL,
    spot_price_usd REAL NOT NULL,
    last_bar_epoch INTEGER NOT NULL,
    bar_lag_sec INTEGER NOT NULL,
    paxg_usd REAL,
    paxg_basis_bps REAL,
    dxy_level REAL,
    us10y_level REAL,
    vix_level REAL,
    spx_level REAL,
    silver_usd REAL,
    gold_silver_ratio REAL,
    comex_gc_usd REAL,
    comex_basis_bps REAL,
    split_tag TEXT NOT NULL,
    wf_fold INTEGER NOT NULL
)
"""

_XAU_SETTLED_OUTCOMES_SQL = """
CREATE TABLE IF NOT EXISTS settled_outcomes (
    origin_epoch INTEGER NOT NULL,
    horizon_min INTEGER NOT NULL,
    target_epoch INTEGER,
    origin_price_usd REAL NOT NULL,
    target_price_usd REAL,
    actual_return_bps REAL,
    actual_delta_usd REAL,
    is_valid INTEGER NOT NULL,
    invalid_reason TEXT,
    PRIMARY KEY (origin_epoch, horizon_min)
)
"""

_POD3_LIVE_SCRAPE_LOG_EN_SQL = """
CREATE TABLE IF NOT EXISTS pod3_live_scrape_log (
    scrape_id INTEGER PRIMARY KEY AUTOINCREMENT,
    scraped_epoch INTEGER NOT NULL,
    source_id TEXT NOT NULL,
    item_kind TEXT NOT NULL,
    title_text TEXT NOT NULL,
    severity_tier TEXT NOT NULL,
    direction TEXT NOT NULL,
    is_kept INTEGER NOT NULL,
    drop_reason TEXT,
    cluster_id TEXT,
    extracted_json TEXT
)
"""

_POD3_GLOBAL_MACRO_SNAPSHOTS_SQL = """
CREATE TABLE IF NOT EXISTS pod3_global_macro_snapshots (
    snap_id INTEGER PRIMARY KEY AUTOINCREMENT,
    scraped_epoch INTEGER NOT NULL,
    source_key TEXT NOT NULL,
    value_num REAL,
    regime_tag TEXT,
    is_fresh INTEGER NOT NULL,
    meta_json TEXT
)
"""

_XAU_STATIC_INDEX_SQL: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS idx_decision_grid_split_fold "
    "ON decision_grid(split_tag, wf_fold)",
    "CREATE INDEX IF NOT EXISTS idx_decision_grid_utc_date "
    "ON decision_grid(utc_date, utc_hour)",
    "CREATE INDEX IF NOT EXISTS idx_decision_grid_session "
    "ON decision_grid(session_phase, clock_regime)",
    "CREATE INDEX IF NOT EXISTS idx_settled_outcomes_origin_horizon "
    "ON settled_outcomes(origin_epoch, horizon_min)",
    "CREATE INDEX IF NOT EXISTS idx_settled_outcomes_horizon_origin "
    "ON settled_outcomes(horizon_min, origin_epoch)",
    "CREATE INDEX IF NOT EXISTS idx_settled_outcomes_valid "
    "ON settled_outcomes(is_valid, horizon_min)",
    "CREATE INDEX IF NOT EXISTS idx_pod3_live_scrape_log_scraped "
    "ON pod3_live_scrape_log(scraped_epoch, source_id)",
    "CREATE INDEX IF NOT EXISTS idx_pod3_live_scrape_log_kept "
    "ON pod3_live_scrape_log(is_kept, scraped_epoch)",
    "CREATE INDEX IF NOT EXISTS idx_pod3_global_macro_snapshots_scraped "
    "ON pod3_global_macro_snapshots(scraped_epoch, source_key)",
)

# ---------------------------------------------------------------------------
# Abshodeh desk schema
# ---------------------------------------------------------------------------
_ABSHODEH_DECISION_GRID_SQL = """
CREATE TABLE IF NOT EXISTS decision_grid (
    origin_epoch INTEGER PRIMARY KEY,
    tehran_dt TEXT NOT NULL,
    tehran_date TEXT NOT NULL,
    tehran_hour INTEGER NOT NULL,
    tehran_minute INTEGER NOT NULL,
    jalali_weekday INTEGER NOT NULL,
    session_phase TEXT NOT NULL,
    weekend_regime TEXT NOT NULL,
    spot_price_toman REAL NOT NULL,
    last_bar_epoch INTEGER NOT NULL,
    herat_toman REAL,
    xau_usd REAL,
    usdt_toman REAL,
    parity_toman REAL,
    bubble_toman REAL,
    bubble_level_bps REAL,
    herat_lag_sec INTEGER,
    xau_lag_sec INTEGER,
    usdt_lag_sec INTEGER,
    xau_is_weekend_closed INTEGER NOT NULL,
    parity_valid INTEGER NOT NULL,
    split_tag TEXT NOT NULL,
    wf_fold INTEGER NOT NULL
)
"""

_ABSHODEH_SETTLED_OUTCOMES_SQL = """
CREATE TABLE IF NOT EXISTS settled_outcomes (
    origin_epoch INTEGER NOT NULL,
    horizon_min INTEGER NOT NULL,
    target_epoch INTEGER,
    origin_price_toman REAL NOT NULL,
    target_price_toman REAL,
    origin_bubble_bps REAL,
    target_bubble_bps REAL,
    actual_bubble_delta_bps REAL,
    actual_bubble_delta_toman REAL,
    actual_price_return_bps REAL,
    actual_price_delta_toman REAL,
    actual_xau_return_bps REAL,
    actual_herat_return_bps REAL,
    identity_err_bps REAL,
    is_bubble_valid INTEGER NOT NULL,
    is_price_valid INTEGER NOT NULL,
    bubble_invalid_reason TEXT,
    price_invalid_reason TEXT,
    is_valid INTEGER NOT NULL,
    invalid_reason TEXT,
    PRIMARY KEY (origin_epoch, horizon_min)
)
"""

_ABSHODEH_STATIC_INDEX_SQL: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS idx_decision_grid_split_fold "
    "ON decision_grid(split_tag, wf_fold)",
    "CREATE INDEX IF NOT EXISTS idx_decision_grid_tehran_date "
    "ON decision_grid(tehran_date, tehran_hour)",
    "CREATE INDEX IF NOT EXISTS idx_decision_grid_session "
    "ON decision_grid(session_phase, weekend_regime)",
    "CREATE INDEX IF NOT EXISTS idx_settled_outcomes_origin_horizon "
    "ON settled_outcomes(origin_epoch, horizon_min)",
    "CREATE INDEX IF NOT EXISTS idx_settled_outcomes_horizon_origin "
    "ON settled_outcomes(horizon_min, origin_epoch)",
    "CREATE INDEX IF NOT EXISTS idx_settled_outcomes_valid "
    "ON settled_outcomes(is_valid, is_bubble_valid, horizon_min)",
    "CREATE INDEX IF NOT EXISTS idx_pod3_live_scrape_log_scraped "
    "ON pod3_live_scrape_log(scraped_epoch, source_id)",
    "CREATE INDEX IF NOT EXISTS idx_pod3_live_scrape_log_kept "
    "ON pod3_live_scrape_log(is_kept, scraped_epoch)",
    "CREATE INDEX IF NOT EXISTS idx_pod3_official_fx_snapshots_scraped "
    "ON pod3_official_fx_snapshots(scraped_epoch, source_key)",
)

# ---------------------------------------------------------------------------
# Master Brain schema (plus additive directional + runtime meta tables)
# ---------------------------------------------------------------------------
_MASTER_DECISION_GRID_SQL = """
CREATE TABLE IF NOT EXISTS master_decision_grid (
    origin_epoch INTEGER PRIMARY KEY,
    tehran_dt TEXT NOT NULL,
    tehran_date TEXT NOT NULL,
    tehran_hour INTEGER NOT NULL,
    tehran_minute INTEGER NOT NULL,
    jalali_weekday INTEGER NOT NULL,
    session_phase TEXT NOT NULL,
    weekend_regime TEXT NOT NULL,
    xau_is_weekend_closed INTEGER NOT NULL,
    spot_abshodeh_toman REAL NOT NULL,
    spot_herat_toman REAL,
    spot_xau_usd REAL,
    parity_toman REAL,
    bubble_toman REAL,
    bubble_level_bps REAL,
    parity_valid INTEGER NOT NULL,
    split_tag TEXT NOT NULL,
    wf_fold INTEGER NOT NULL
)
"""

_MASTER_SETTLED_OUTCOMES_SQL = """
CREATE TABLE IF NOT EXISTS master_settled_outcomes (
    origin_epoch INTEGER NOT NULL,
    horizon_min INTEGER NOT NULL,
    target_epoch INTEGER,
    origin_price_toman REAL NOT NULL,
    target_price_toman REAL,
    origin_bubble_bps REAL,
    target_bubble_bps REAL,
    actual_price_log_bps REAL,
    actual_price_delta_toman REAL,
    actual_herat_log_bps REAL,
    actual_xau_log_bps REAL,
    actual_bubble_delta_bps REAL,
    identity_err_bps REAL,
    is_price_valid INTEGER NOT NULL,
    is_bubble_valid INTEGER NOT NULL,
    invalid_reason TEXT,
    PRIMARY KEY (origin_epoch, horizon_min)
)
"""

_DESK_RELAY_SIGNALS_SQL = """
CREATE TABLE IF NOT EXISTS desk_relay_signals (
    master_origin_epoch INTEGER NOT NULL,
    split_tag TEXT NOT NULL,
    horizon_min INTEGER NOT NULL,
    desk_key TEXT NOT NULL CHECK (desk_key IN ('HERAT', 'ABSHODEH', 'XAU')),
    tier TEXT NOT NULL CHECK (tier IN ('B0_NUMERIC', 'DESK_HEAD_LIVE')),
    desk_model_name TEXT NOT NULL,
    desk_origin_epoch INTEGER,
    desk_expires_epoch INTEGER,
    ttl_sec INTEGER NOT NULL,
    age_sec INTEGER NOT NULL,
    remaining_frac REAL NOT NULL,
    is_fresh INTEGER NOT NULL,
    is_weekend_closed INTEGER NOT NULL,
    pred_simple_bps REAL NOT NULL,
    pred_log_bps REAL NOT NULL,
    q10_log_bps REAL,
    q50_log_bps REAL,
    q90_log_bps REAL,
    sigma_bps REAL,
    confidence REAL NOT NULL,
    direction TEXT NOT NULL,
    news_active INTEGER NOT NULL,
    macro_active INTEGER NOT NULL,
    payload_json TEXT,
    PRIMARY KEY (master_origin_epoch, horizon_min, desk_key, tier)
)
"""

_MASTER_BRAIN_SIGNALS_SQL = """
CREATE TABLE IF NOT EXISTS master_brain_signals (
    signal_id INTEGER PRIMARY KEY AUTOINCREMENT,
    origin_epoch INTEGER NOT NULL,
    split_tag TEXT NOT NULL,
    spot_abshodeh_toman REAL NOT NULL,
    horizon_min INTEGER NOT NULL,
    ttl_sec INTEGER NOT NULL,
    expires_epoch INTEGER NOT NULL,
    model_name TEXT NOT NULL,
    direction TEXT NOT NULL,
    pred_return_log_bps REAL NOT NULL,
    pred_price_toman REAL NOT NULL,
    pred_delta_toman REAL NOT NULL,
    q10_log_bps REAL,
    q50_log_bps REAL,
    q90_log_bps REAL,
    p10_toman REAL,
    p50_toman REAL,
    p90_toman REAL,
    sigma_bps REAL,
    prob_up REAL,
    prob_range REAL,
    prob_down REAL,
    confidence REAL NOT NULL,
    weekend_regime TEXT NOT NULL,
    xau_is_weekend_closed INTEGER NOT NULL,
    herat_contrib_bps REAL,
    xau_contrib_bps REAL,
    bubble_contrib_bps REAL,
    reconcile_contrib_bps REAL,
    payload_json TEXT,
    UNIQUE(origin_epoch, horizon_min, model_name)
)
"""

_MASTER_DIRECTIONAL_SIGNALS_SQL = """
CREATE TABLE IF NOT EXISTS master_directional_signals (
    signal_id INTEGER PRIMARY KEY AUTOINCREMENT,
    origin_epoch INTEGER NOT NULL,
    split_tag TEXT NOT NULL,
    spot_abshodeh_toman REAL NOT NULL,
    horizon_min INTEGER NOT NULL,
    ttl_sec INTEGER NOT NULL,
    expires_epoch INTEGER NOT NULL,
    model_name TEXT NOT NULL,
    direction TEXT NOT NULL,
    pred_return_log_bps REAL NOT NULL,
    pred_price_toman REAL NOT NULL,
    pred_delta_toman REAL NOT NULL,
    prob_up REAL,
    prob_range REAL,
    prob_down REAL,
    q10_log_bps REAL,
    q50_log_bps REAL,
    q90_log_bps REAL,
    sigma_bps REAL,
    confidence REAL NOT NULL,
    weekend_regime TEXT NOT NULL,
    xau_is_weekend_closed INTEGER NOT NULL,
    payload_json TEXT,
    UNIQUE(origin_epoch, horizon_min, model_name)
)
"""

_V33_RUNTIME_META_SQL = """
CREATE TABLE IF NOT EXISTS v33_runtime_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_epoch INTEGER NOT NULL DEFAULT 0
)
"""

_MASTER_STATIC_INDEX_SQL: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS idx_master_decision_grid_split_fold "
    "ON master_decision_grid(split_tag, wf_fold)",
    "CREATE INDEX IF NOT EXISTS idx_master_decision_grid_date "
    "ON master_decision_grid(tehran_date, tehran_hour)",
    "CREATE INDEX IF NOT EXISTS idx_master_decision_grid_session "
    "ON master_decision_grid(session_phase, weekend_regime)",
    "CREATE INDEX IF NOT EXISTS idx_master_settled_outcomes_origin_horizon "
    "ON master_settled_outcomes(origin_epoch, horizon_min)",
    "CREATE INDEX IF NOT EXISTS idx_master_settled_outcomes_horizon_origin "
    "ON master_settled_outcomes(horizon_min, origin_epoch)",
    "CREATE INDEX IF NOT EXISTS idx_master_settled_outcomes_valid "
    "ON master_settled_outcomes(is_bubble_valid, is_price_valid, horizon_min)",
    "CREATE INDEX IF NOT EXISTS idx_desk_relay_signals_desk_horizon_origin "
    "ON desk_relay_signals(desk_key, horizon_min, master_origin_epoch)",
    "CREATE INDEX IF NOT EXISTS idx_desk_relay_signals_tier_fresh "
    "ON desk_relay_signals(tier, is_fresh)",
    "CREATE INDEX IF NOT EXISTS idx_desk_relay_signals_split "
    "ON desk_relay_signals(split_tag, desk_key, horizon_min)",
    "CREATE INDEX IF NOT EXISTS idx_master_brain_signals_model_horizon_origin "
    "ON master_brain_signals(model_name, horizon_min, origin_epoch)",
    "CREATE INDEX IF NOT EXISTS idx_master_brain_signals_origin "
    "ON master_brain_signals(origin_epoch)",
    "CREATE INDEX IF NOT EXISTS idx_master_directional_signals_model_horizon_origin "
    "ON master_directional_signals(model_name, horizon_min, origin_epoch)",
    "CREATE INDEX IF NOT EXISTS idx_master_directional_signals_origin "
    "ON master_directional_signals(origin_epoch)",
    "CREATE INDEX IF NOT EXISTS idx_master_directional_signals_direction "
    "ON master_directional_signals(direction, horizon_min, origin_epoch)",
)

# ---------------------------------------------------------------------------
# Exact column layouts used by upsert helpers
# ---------------------------------------------------------------------------
_DESK_GRID_COLUMNS: dict[str, tuple[str, ...]] = {
    "HERAT": (
        "origin_epoch", "tehran_dt", "tehran_date", "tehran_hour",
        "jalali_weekday", "session_phase", "spot_price_toman",
        "last_bar_epoch", "split_tag", "wf_fold",
    ),
    "XAU": (
        "origin_epoch", "utc_dt", "utc_date", "utc_hour", "utc_minute",
        "utc_weekday", "session_phase", "clock_regime", "spot_price_usd",
        "last_bar_epoch", "bar_lag_sec", "paxg_usd", "paxg_basis_bps",
        "dxy_level", "us10y_level", "vix_level", "spx_level", "silver_usd",
        "gold_silver_ratio", "comex_gc_usd", "comex_basis_bps", "split_tag",
        "wf_fold",
    ),
    "ABSHODEH": (
        "origin_epoch", "tehran_dt", "tehran_date", "tehran_hour",
        "tehran_minute", "jalali_weekday", "session_phase", "weekend_regime",
        "spot_price_toman", "last_bar_epoch", "herat_toman", "xau_usd",
        "usdt_toman", "parity_toman", "bubble_toman", "bubble_level_bps",
        "herat_lag_sec", "xau_lag_sec", "usdt_lag_sec",
        "xau_is_weekend_closed", "parity_valid", "split_tag", "wf_fold",
    ),
}

_DESK_SIGNAL_COLUMNS: dict[str, tuple[str, ...]] = {
    "HERAT": _TOMAN_SIGNAL_COLUMNS,
    "ABSHODEH": _TOMAN_SIGNAL_COLUMNS,
    "XAU": _USD_SIGNAL_COLUMNS,
}

_MASTER_GRID_COLUMNS: tuple[str, ...] = (
    "origin_epoch", "tehran_dt", "tehran_date", "tehran_hour", "tehran_minute",
    "jalali_weekday", "session_phase", "weekend_regime",
    "xau_is_weekend_closed", "spot_abshodeh_toman", "spot_herat_toman",
    "spot_xau_usd", "parity_toman", "bubble_toman", "bubble_level_bps",
    "parity_valid", "split_tag", "wf_fold",
)

_DESK_RELAY_COLUMNS: tuple[str, ...] = (
    "master_origin_epoch", "split_tag", "horizon_min", "desk_key", "tier",
    "desk_model_name", "desk_origin_epoch", "desk_expires_epoch", "ttl_sec",
    "age_sec", "remaining_frac", "is_fresh", "is_weekend_closed",
    "pred_simple_bps", "pred_log_bps", "q10_log_bps", "q50_log_bps",
    "q90_log_bps", "sigma_bps", "confidence", "direction", "news_active",
    "macro_active", "payload_json",
)

_MASTER_BRAIN_COLUMNS: tuple[str, ...] = (
    "origin_epoch", "split_tag", "spot_abshodeh_toman", "horizon_min",
    "ttl_sec", "expires_epoch", "model_name", "direction",
    "pred_return_log_bps", "pred_price_toman", "pred_delta_toman",
    "q10_log_bps", "q50_log_bps", "q90_log_bps", "p10_toman", "p50_toman",
    "p90_toman", "sigma_bps", "prob_up", "prob_range", "prob_down",
    "confidence", "weekend_regime", "xau_is_weekend_closed",
    "herat_contrib_bps", "xau_contrib_bps", "bubble_contrib_bps",
    "reconcile_contrib_bps", "payload_json",
)

_MASTER_DIRECTIONAL_COLUMNS: tuple[str, ...] = (
    "origin_epoch", "split_tag", "spot_abshodeh_toman", "horizon_min",
    "ttl_sec", "expires_epoch", "model_name", "direction",
    "pred_return_log_bps", "pred_price_toman", "pred_delta_toman",
    "prob_up", "prob_range", "prob_down", "q10_log_bps", "q50_log_bps",
    "q90_log_bps", "sigma_bps", "confidence", "weekend_regime",
    "xau_is_weekend_closed", "payload_json",
)

# ---------------------------------------------------------------------------
# Schema initialisation
# ---------------------------------------------------------------------------
def _init_desk_schema(
    conn: sqlite3.Connection,
    *,
    grid_sql: str,
    outcomes_sql: str,
    scrape_sql: str,
    extra_table_sqls: Sequence[str],
    static_index_sql: Sequence[str],
    price_col: str,
    delta_col: str,
) -> None:
    conn.execute(grid_sql)
    conn.execute(outcomes_sql)
    conn.execute(scrape_sql)
    conn.execute(_V33_RUNTIME_META_SQL)
    for sql in extra_table_sqls:
        conn.execute(sql)
    for table in POD_SIGNAL_TABLES:
        conn.execute(_signal_table_sql(table, price_col, delta_col))
        conn.execute(
            f"CREATE INDEX IF NOT EXISTS idx_{table}_model_horizon_origin "
            f"ON {table}(model_name, horizon_min, origin_epoch)"
        )
        conn.execute(
            f"CREATE INDEX IF NOT EXISTS idx_{table}_origin "
            f"ON {table}(origin_epoch)"
        )
    for stmt in static_index_sql:
        conn.execute(stmt)
    conn.commit()


def init_herat_desk_db(path: Path | str = DEFAULT_HERAT_DESK_DB) -> Path:
    target = Path(path)
    conn = open_rw(target)
    try:
        _init_desk_schema(
            conn,
            grid_sql=_HERAT_DECISION_GRID_SQL,
            outcomes_sql=_HERAT_SETTLED_OUTCOMES_SQL,
            scrape_sql=_POD3_LIVE_SCRAPE_LOG_FA_SQL,
            extra_table_sqls=(_POD3_OFFICIAL_FX_SNAPSHOTS_SQL,),
            static_index_sql=_HERAT_STATIC_INDEX_SQL,
            price_col="spot_price_toman",
            delta_col="pred_delta_toman",
        )
    finally:
        conn.close()
    return target


def init_xau_desk_db(path: Path | str = DEFAULT_XAU_DESK_DB) -> Path:
    target = Path(path)
    conn = open_rw(target)
    try:
        _init_desk_schema(
            conn,
            grid_sql=_XAU_DECISION_GRID_SQL,
            outcomes_sql=_XAU_SETTLED_OUTCOMES_SQL,
            scrape_sql=_POD3_LIVE_SCRAPE_LOG_EN_SQL,
            extra_table_sqls=(_POD3_GLOBAL_MACRO_SNAPSHOTS_SQL,),
            static_index_sql=_XAU_STATIC_INDEX_SQL,
            price_col="spot_price_usd",
            delta_col="pred_delta_usd",
        )
    finally:
        conn.close()
    return target


def init_abshodeh_desk_db(path: Path | str = DEFAULT_ABSHODEH_DESK_DB) -> Path:
    target = Path(path)
    conn = open_rw(target)
    try:
        _init_desk_schema(
            conn,
            grid_sql=_ABSHODEH_DECISION_GRID_SQL,
            outcomes_sql=_ABSHODEH_SETTLED_OUTCOMES_SQL,
            scrape_sql=_POD3_LIVE_SCRAPE_LOG_FA_SQL,
            extra_table_sqls=(_POD3_OFFICIAL_FX_SNAPSHOTS_SQL,),
            static_index_sql=_ABSHODEH_STATIC_INDEX_SQL,
            price_col="spot_price_toman",
            delta_col="pred_delta_toman",
        )
    finally:
        conn.close()
    return target


def init_master_brain_db(path: Path | str = DEFAULT_MASTER_BRAIN_DB) -> Path:
    target = Path(path)
    conn = open_rw(target)
    try:
        conn.execute(_MASTER_DECISION_GRID_SQL)
        conn.execute(_MASTER_SETTLED_OUTCOMES_SQL)
        conn.execute(_DESK_RELAY_SIGNALS_SQL)
        conn.execute(_MASTER_BRAIN_SIGNALS_SQL)
        conn.execute(_MASTER_DIRECTIONAL_SIGNALS_SQL)
        conn.execute(_V33_RUNTIME_META_SQL)
        for stmt in _MASTER_STATIC_INDEX_SQL:
            conn.execute(stmt)
        conn.commit()
    finally:
        conn.close()
    return target


def init_all_v33_dbs(base_dir: Path | str = V33_DATA_DIR) -> dict[str, Path]:
    """Create/ensure every V3.3 production database under ``base_dir``."""

    root = Path(base_dir)
    root.mkdir(parents=True, exist_ok=True)
    return {
        "HERAT": init_herat_desk_db(root / _DB_FILENAMES["HERAT"]),
        "XAU": init_xau_desk_db(root / _DB_FILENAMES["XAU"]),
        "ABSHODEH": init_abshodeh_desk_db(root / _DB_FILENAMES["ABSHODEH"]),
        "MASTER": init_master_brain_db(root / _DB_FILENAMES["MASTER"]),
    }


_INIT_BY_KEY = {
    "HERAT": init_herat_desk_db,
    "XAU": init_xau_desk_db,
    "ABSHODEH": init_abshodeh_desk_db,
    "MASTER": init_master_brain_db,
}

_DEFAULT_PROD_PATHS: dict[str, Path] = {
    "HERAT": DEFAULT_HERAT_DESK_DB,
    "XAU": DEFAULT_XAU_DESK_DB,
    "ABSHODEH": DEFAULT_ABSHODEH_DESK_DB,
    "MASTER": DEFAULT_MASTER_BRAIN_DB,
}


def _list_tables(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    return [str(r[0]) for r in rows]

def _unlink_quiet(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def bootstrap_production_dbs_from_labs(
    lab_paths: Mapping[str, Path | str],
    prod_paths: Mapping[str, Path | str] | None = None,
    *,
    overwrite: bool = False,
) -> dict[str, dict[str, Any]]:
    """Copy verified lab SQLite databases into production paths atomically.

    Each lab source is opened strictly ``mode=ro`` and copied via SQLite's
    online backup API into a temporary file next to the destination.  The
    temporary copy must pass ``PRAGMA integrity_check == 'ok'`` before it is
    atomically moved into place with ``os.replace``.  After the copy, the
    matching ``init_*`` function runs to add any new tables/indexes
    (``master_directional_signals``, ``v33_runtime_meta``) cleanly.

    The lab files are never modified.  When the destination already exists and
    ``overwrite`` is false, the copy is skipped but schema initialisation still
    runs idempotently.
    """

    if not isinstance(lab_paths, Mapping) or not lab_paths:
        raise ValueError("lab_paths must be a non-empty mapping")

    normalized_labs: dict[str, Path] = {}
    for raw_key, raw_path in lab_paths.items():
        key = str(raw_key).strip().upper()
        if key not in _INIT_BY_KEY:
            raise ValueError(f"unknown V3.3 database key: {raw_key!r}")
        src = Path(raw_path)
        if not src.exists():
            raise FileNotFoundError(str(src))
        normalized_labs[key] = src

    prod_map = dict(_DEFAULT_PROD_PATHS)
    if prod_paths is not None:
        if not isinstance(prod_paths, Mapping):
            raise TypeError("prod_paths must be a mapping or None")
        for raw_key, raw_path in prod_paths.items():
            key = str(raw_key).strip().upper()
            if key not in _INIT_BY_KEY:
                raise ValueError(f"unknown V3.3 database key: {raw_key!r}")
            prod_map[key] = Path(raw_path)

    report: dict[str, dict[str, Any]] = {}
    for key, src in normalized_labs.items():
        dst = prod_map[key]
        if src.resolve() == dst.resolve():
            raise ValueError(f"lab path equals production path for {key}: {src}")
        dst.parent.mkdir(parents=True, exist_ok=True)

        copied = False
        if overwrite or not dst.exists():
            tmp = dst.with_name(f".{dst.name}.bootstrap-{os.getpid()}.tmp")
            for suffix in ("", "-wal", "-shm"):
                _unlink_quiet(Path(str(tmp) + suffix))
            src_conn = open_ro(src)
            dst_conn: sqlite3.Connection | None = None
            pre_tables: list[str] = []
            try:
                dst_conn = open_rw(tmp)
                src_conn.backup(dst_conn)
                dst_conn.commit()
                try:
                    dst_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except sqlite3.DatabaseError:
                    pass
                pre_tables = _list_tables(dst_conn)
                check = dst_conn.execute("PRAGMA integrity_check").fetchone()[0]
                if str(check).strip().lower() != "ok":
                    raise RuntimeError(
                        f"bootstrap integrity_check failed for {key}: {check}"
                    )
            except Exception:
                if dst_conn is not None:
                    dst_conn.close()
                    dst_conn = None
                for suffix in ("", "-wal", "-shm"):
                    _unlink_quiet(Path(str(tmp) + suffix))
                raise
            finally:
                src_conn.close()
                if dst_conn is not None:
                    dst_conn.close()

            # Remove stale destination WAL sidecars before replacing the file.
            for suffix in ("-wal", "-shm"):
                _unlink_quiet(Path(str(dst) + suffix))
            os.replace(tmp, dst)
            for suffix in ("-wal", "-shm"):
                _unlink_quiet(Path(str(tmp) + suffix))
            status = "copied"
            copied = True
        else:
            ro = open_ro(dst)
            try:
                pre_tables = _list_tables(ro)
            finally:
                ro.close()
            status = "exists_skipped"

        final_path = _INIT_BY_KEY[key](dst)
        ro = open_ro(final_path)
        try:
            final_tables = _list_tables(ro)
            integrity = str(ro.execute("PRAGMA integrity_check").fetchone()[0])
        finally:
            ro.close()
        tables_added = sorted(set(final_tables) - set(pre_tables))
        report[key] = {
            "source": str(src),
            "destination": str(final_path),
            "status": status,
            "copied": copied,
            "integrity": integrity,
            "tables": final_tables,
            "tables_added": tables_added,
        }
    return report

# ---------------------------------------------------------------------------
# Row validation and idempotent upsert helpers
# ---------------------------------------------------------------------------
def _normalize_desk_key(desk_key: str) -> str:
    key = str(desk_key).strip().upper()
    if key not in DESK_KEYS:
        raise ValueError(f"unknown desk_key {desk_key!r}; expected one of {DESK_KEYS}")
    return key


def _is_row_like(value: Any) -> bool:
    return isinstance(value, (Mapping, sqlite3.Row))


def _coerce_bind(value: Any, table: str, row_idx: int, column: str) -> Any:
    if value is None or isinstance(value, (str, bytes, bool)):
        return value
    if isinstance(value, numbers.Integral):
        return int(value)
    if isinstance(value, (numbers.Real, Decimal)):
        fv = float(value)
        if not math.isfinite(fv):
            raise ValueError(
                f"Non-finite numeric value in table {table} row {row_idx} "
                f"column {column}: {value!r}"
            )
        return fv
    return value


def _prepare_rows(
    rows: Any,
    columns: Sequence[str],
    table_name: str,
    *,
    single: bool = False,
) -> list[dict[str, Any]]:
    allowed = set(columns)
    if single:
        raw_rows = [rows]
    elif _is_row_like(rows):
        raw_rows = [rows]
    else:
        if isinstance(rows, (str, bytes)):
            raise TypeError(f"rows for {table_name} must be row mappings/sequences")
        raw_rows = list(rows)

    prepared: list[dict[str, Any]] = []
    for idx, raw in enumerate(raw_rows):
        if isinstance(raw, Mapping):
            unknown = [k for k in raw.keys() if k not in allowed]
            if unknown:
                raise ValueError(f"Unknown columns for {table_name}: {unknown}")
            row = {col: raw.get(col) for col in columns}
        elif isinstance(raw, sqlite3.Row):
            keys = list(raw.keys())
            unknown = [k for k in keys if k not in allowed]
            if unknown:
                raise ValueError(f"Unknown columns for {table_name}: {unknown}")
            row = {col: (raw[col] if col in keys else None) for col in columns}
        else:
            seq = list(raw)
            if len(seq) != len(columns):
                raise ValueError(
                    f"Positional row for {table_name} must have {len(columns)} "
                    f"values, got {len(seq)}"
                )
            row = dict(zip(columns, seq))
        for col in columns:
            row[col] = _coerce_bind(row.get(col), table_name, idx, col)
        prepared.append(row)
    return prepared


def _upsert_rows(
    conn: sqlite3.Connection,
    table: str,
    columns: Sequence[str],
    key_columns: Sequence[str],
    prepared: Sequence[Mapping[str, Any]],
) -> int:
    if not prepared:
        return 0
    columns_sql = ", ".join(columns)
    placeholders = ", ".join(["?"] * len(columns))
    key_set = set(key_columns)
    update_cols = [c for c in columns if c not in key_set]
    update_sql = ", ".join(f"{c} = excluded.{c}" for c in update_cols)
    sql = (
        f"INSERT INTO {table} ({columns_sql}) VALUES ({placeholders}) "
        f"ON CONFLICT({', '.join(key_columns)}) DO UPDATE SET {update_sql}"
    )
    payload = [tuple(row[col] for col in columns) for row in prepared]
    conn.executemany(sql, payload)
    conn.commit()
    return len(payload)


def upsert_desk_grid_row(
    conn: sqlite3.Connection, desk_key: str, row: Any
) -> int:
    key = _normalize_desk_key(desk_key)
    columns = _DESK_GRID_COLUMNS[key]
    prepared = _prepare_rows(row, columns, "decision_grid", single=True)
    return _upsert_rows(
        conn, "decision_grid", columns, ("origin_epoch",), prepared
    )


def upsert_desk_signal(
    conn: sqlite3.Connection,
    desk_key: str,
    table_name: str,
    rows: Any,
) -> int:
    key = _normalize_desk_key(desk_key)
    if table_name not in POD_SIGNAL_TABLES:
        raise ValueError(
            f"Invalid signal table '{table_name}'. Must be one of {POD_SIGNAL_TABLES}"
        )
    columns = _DESK_SIGNAL_COLUMNS[key]
    prepared = _prepare_rows(rows, columns, table_name)
    return _upsert_rows(
        conn,
        table_name,
        columns,
        ("origin_epoch", "horizon_min", "model_name"),
        prepared,
    )

def upsert_master_grid_row(conn: sqlite3.Connection, row: Any) -> int:
    prepared = _prepare_rows(
        row, _MASTER_GRID_COLUMNS, "master_decision_grid", single=True
    )
    return _upsert_rows(
        conn,
        "master_decision_grid",
        _MASTER_GRID_COLUMNS,
        ("origin_epoch",),
        prepared,
    )


def upsert_desk_relay(conn: sqlite3.Connection, rows: Any) -> int:
    prepared = _prepare_rows(rows, _DESK_RELAY_COLUMNS, "desk_relay_signals")
    for idx, row in enumerate(prepared):
        if row["desk_key"] not in DESK_KEYS:
            raise ValueError(
                f"Invalid desk_key in desk_relay_signals row {idx}: "
                f"{row['desk_key']!r}"
            )
        if row["tier"] not in RELAY_TIERS:
            raise ValueError(
                f"Invalid tier in desk_relay_signals row {idx}: {row['tier']!r}"
            )
    return _upsert_rows(
        conn,
        "desk_relay_signals",
        _DESK_RELAY_COLUMNS,
        ("master_origin_epoch", "horizon_min", "desk_key", "tier"),
        prepared,
    )


def upsert_master_signal(conn: sqlite3.Connection, rows: Any) -> int:
    prepared = _prepare_rows(rows, _MASTER_BRAIN_COLUMNS, "master_brain_signals")
    return _upsert_rows(
        conn,
        "master_brain_signals",
        _MASTER_BRAIN_COLUMNS,
        ("origin_epoch", "horizon_min", "model_name"),
        prepared,
    )


def upsert_master_directional_signal(
    conn: sqlite3.Connection, rows: Any
) -> int:
    prepared = _prepare_rows(
        rows, _MASTER_DIRECTIONAL_COLUMNS, "master_directional_signals"
    )
    return _upsert_rows(
        conn,
        "master_directional_signals",
        _MASTER_DIRECTIONAL_COLUMNS,
        ("origin_epoch", "horizon_min", "model_name"),
        prepared,
    )

# ---------------------------------------------------------------------------
# Strict signed settlement helpers
# ---------------------------------------------------------------------------
class _BarSeries:
    """Sorted positive-price bar series with a causal ``latest_at`` lookup."""

    __slots__ = ("epochs", "prices", "n")

    def __init__(self, epochs: Iterable[Any], prices: Iterable[Any]) -> None:
        pairs: list[tuple[int, float]] = []
        for raw_epoch, raw_price in zip(epochs, prices):
            try:
                epoch_i = int(raw_epoch)
                price_f = float(raw_price)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(price_f) or price_f <= 0.0:
                continue
            pairs.append((epoch_i, price_f))
        pairs.sort(key=lambda item: item[0])
        dedup: dict[int, float] = {}
        for epoch_i, price_f in pairs:
            dedup[epoch_i] = price_f
        keys = sorted(dedup)
        self.epochs: list[int] = keys
        self.prices: list[float] = [dedup[k] for k in keys]
        self.n = len(keys)

    def latest_at(self, target_epoch: int) -> tuple[int | None, float | None, int | None]:
        t = int(target_epoch)
        idx = bisect_right(self.epochs, t) - 1
        if idx < 0:
            return None, None, None
        ep = self.epochs[idx]
        return ep, self.prices[idx], t - ep


def _coerce_bars(value: Any) -> _BarSeries:
    """Accept lab-like bar containers in several interchangeable shapes."""

    if isinstance(value, _BarSeries):
        return value
    if isinstance(value, Mapping):
        for ekey, pkey in (
            ("close_epochs", "close_prices"),
            ("bar_epochs", "close_prices"),
            ("bar_epoch", "close"),
            ("bar_epoch", "price"),
            ("epochs", "prices"),
        ):
            if ekey in value and pkey in value:
                return _BarSeries(value[ekey], value[pkey])
        items = []
        try:
            for k, v in value.items():
                items.append((int(k), float(v)))
        except (TypeError, ValueError) as exc:
            raise TypeError("unsupported bars mapping") from exc
        items.sort(key=lambda item: item[0])
        return _BarSeries([k for k, _ in items], [v for _, v in items])
    if isinstance(value, (tuple, list)) and len(value) == 2:
        return _BarSeries(value[0], value[1])
    if hasattr(value, "close_epochs") and hasattr(value, "close_prices"):
        return _BarSeries(value.close_epochs, value.close_prices)
    raise TypeError(f"unsupported bar series input: {type(value).__name__}")


def _tehran_date(epoch_s: int) -> str:
    return datetime.fromtimestamp(int(epoch_s), tz=TEHRAN_TZ).strftime("%Y-%m-%d")


def _utc_weekday_hour(epoch_s: int) -> tuple[int, int]:
    t = int(epoch_s)
    day = t // 86400
    hr = (t - day * 86400) // 3600
    wd = (day + 3) % 7
    return wd, hr


def _is_xau_weekend_closed(epoch_s: int) -> bool:
    """DST-aware weekly XAU weekend/holiday closure (delegates to ``desk_common``)."""
    from . import desk_common

    return bool(desk_common.is_xau_weekend_closed(int(epoch_s)))


def _is_xau_market_open(epoch_s: int) -> bool:
    """DST-aware XAU open check incl. holidays & daily 17:00-17:59 ET maint break."""
    from . import desk_common

    return bool(desk_common.is_xau_market_open(int(epoch_s)))


def _spans_xau_weekend_closure(t0: int, t1: int) -> bool:
    a = int(t0)
    b = int(t1)
    if b <= a:
        return False
    if _is_xau_weekend_closed(a) or _is_xau_weekend_closed(b):
        return True
    p = a + 1800
    while p < b:
        if _is_xau_weekend_closed(p):
            return True
        p += 1800
    return False


def _existing_settled_keys(conn: sqlite3.Connection, table: str) -> set[tuple[int, int]]:
    rows = conn.execute(
        f"SELECT origin_epoch, horizon_min FROM {table}"
    ).fetchall()
    return {(int(r[0]), int(r[1])) for r in rows}

def _settle_herat(
    conn: sqlite3.Connection, latest_closed_bar_epoch: int, primary: _BarSeries,
    *, min_origin_epoch: int | None = None,
) -> int:
    if min_origin_epoch is not None:
        rows = conn.execute(
            "SELECT origin_epoch, tehran_date, spot_price_toman "
            "FROM decision_grid WHERE origin_epoch >= ? ORDER BY origin_epoch ASC",
            (int(min_origin_epoch),),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT origin_epoch, tehran_date, spot_price_toman "
            "FROM decision_grid ORDER BY origin_epoch ASC"
        ).fetchall()
    existing = _existing_settled_keys(conn, "settled_outcomes")
    payload: list[tuple[Any, ...]] = []
    for r in rows:
        origin_epoch = int(r[0])
        origin_date = str(r[1])
        origin_price = float(r[2])
        if not math.isfinite(origin_price) or origin_price <= 0.0:
            continue
        for horizon in HORIZONS_MINUTES:
            target_req = origin_epoch + int(horizon) * 60
            if target_req > latest_closed_bar_epoch:
                continue
            if (origin_epoch, horizon) in existing:
                continue
            t_ep, t_px, t_lag = primary.latest_at(target_req)
            is_valid = 0
            reason: str | None = None
            target_epoch: int | None = None
            target_price: float | None = None
            delta: float | None = None
            ret_bps: float | None = None
            if t_ep is None or t_px is None or t_lag is None or t_lag > TARGET_WINDOW_TOL_SEC:
                reason = "NO_BAR_IN_WINDOW"
            elif _tehran_date(t_ep) != origin_date:
                reason = "SESSION_ENDED"
            else:
                cand = (t_px / origin_price - 1.0) * 10000.0
                if not math.isfinite(cand) or abs(cand) > OUTLIER_ABS_BPS:
                    reason = "OUTLIER_GLITCH"
                else:
                    is_valid = 1
                    target_epoch = t_ep
                    target_price = t_px
                    delta = t_px - origin_price
                    ret_bps = cand
            payload.append((
                origin_epoch, horizon, target_epoch, origin_price,
                target_price, delta, ret_bps, is_valid, reason,
            ))
    if payload:
        conn.executemany(
            "INSERT OR REPLACE INTO settled_outcomes ("
            "origin_epoch, horizon_min, target_epoch, origin_price_toman, "
            "target_price_toman, actual_delta_toman, actual_return_bps, "
            "is_valid, invalid_reason) VALUES (?,?,?,?,?,?,?,?,?)",
            payload,
        )
        conn.commit()
    return len(payload)


def _settle_xau(
    conn: sqlite3.Connection, latest_closed_bar_epoch: int, primary: _BarSeries,
    *, min_origin_epoch: int | None = None,
) -> int:
    if min_origin_epoch is not None:
        rows = conn.execute(
            "SELECT origin_epoch, spot_price_usd FROM decision_grid "
            "WHERE origin_epoch >= ? ORDER BY origin_epoch ASC",
            (int(min_origin_epoch),),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT origin_epoch, spot_price_usd FROM decision_grid "
            "ORDER BY origin_epoch ASC"
        ).fetchall()
    existing = _existing_settled_keys(conn, "settled_outcomes")
    payload: list[tuple[Any, ...]] = []
    for r in rows:
        origin_epoch = int(r[0])
        origin_price = float(r[1])
        if not math.isfinite(origin_price) or origin_price <= 0.0:
            continue
        for horizon in HORIZONS_MINUTES:
            target_epoch = origin_epoch + int(horizon) * 60
            if target_epoch > latest_closed_bar_epoch:
                continue
            if (origin_epoch, horizon) in existing:
                continue
            reason: str | None = None
            target_price: float | None = None
            ret_bps: float | None = None
            delta_usd: float | None = None
            if _spans_xau_weekend_closure(origin_epoch, target_epoch):
                reason = "WEEKEND_GAP"
            elif not _is_xau_market_open(origin_epoch):
                reason = "ORIGIN_CLOSED"
            elif not _is_xau_market_open(target_epoch):
                reason = "TARGET_CLOSED"
            else:
                t_ep, t_px, t_lag = primary.latest_at(target_epoch)
                if t_ep is None or t_px is None or t_lag is None or t_lag > TARGET_WINDOW_TOL_SEC:
                    reason = "STALE_TARGET_BAR"
                else:
                    cand = (t_px / origin_price - 1.0) * 10000.0
                    if not math.isfinite(cand) or abs(cand) > OUTLIER_ABS_BPS:
                        reason = "OUTLIER"
                    else:
                        target_price = t_px
                        ret_bps = cand
                        delta_usd = t_px - origin_price
            is_valid = 1 if reason is None else 0
            payload.append((
                origin_epoch, horizon, int(target_epoch), origin_price,
                target_price, ret_bps, delta_usd, is_valid, reason,
            ))
    if payload:
        conn.executemany(
            "INSERT OR REPLACE INTO settled_outcomes ("
            "origin_epoch, horizon_min, target_epoch, origin_price_usd, "
            "target_price_usd, actual_return_bps, actual_delta_usd, "
            "is_valid, invalid_reason) VALUES (?,?,?,?,?,?,?,?,?)",
            payload,
        )
        conn.commit()
    return len(payload)

def _optional_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        fv = float(value)
    except (TypeError, ValueError):
        return None
    return fv if math.isfinite(fv) else None


def _is_nonstring_sequence(value: Any) -> bool:
    return (
        not isinstance(value, (str, bytes, Mapping, _BarSeries))
        and hasattr(value, "__len__")
        and hasattr(value, "__iter__")
    )


def _is_bar_container(value: Any) -> bool:
    if isinstance(value, (_BarSeries, Mapping)):
        return True
    if isinstance(value, (tuple, list)) and len(value) == 2:
        return _is_nonstring_sequence(value[0])
    return False


def _coerce_secondary_bars(
    value: Any, primary: _BarSeries
) -> _BarSeries | None:
    """Coerce one bubble secondary leg from bars or aligned close prices."""

    if isinstance(value, _BarSeries) or isinstance(value, Mapping) or _is_bar_container(value):
        try:
            return _coerce_bars(value)
        except (TypeError, ValueError):
            return None
    if not _is_nonstring_sequence(value):
        return None
    try:
        seq = [float(v) for v in value]
    except (TypeError, ValueError):
        return None
    if len(seq) == primary.n:
        return _BarSeries(primary.epochs, seq)
    return None


def _parse_secondary_series(
    primary: _BarSeries, secondary_close_prices: Any
) -> tuple[_BarSeries | None, _BarSeries | None]:
    if secondary_close_prices is None:
        return None, None
    if isinstance(secondary_close_prices, Mapping):
        lower = {str(k).lower(): v for k, v in secondary_close_prices.items()}
        herat_series = (
            _coerce_secondary_bars(lower["herat"], primary)
            if "herat" in lower else None
        )
        if "xau" in lower:
            xau_series = _coerce_secondary_bars(lower["xau"], primary)
        elif "xauusd" in lower:
            xau_series = _coerce_secondary_bars(lower["xauusd"], primary)
        else:
            xau_series = None
        return herat_series, xau_series
    if _is_nonstring_sequence(secondary_close_prices):
        try:
            seq = list(secondary_close_prices)
        except TypeError:
            return None, None
        if len(seq) == 2:
            # Explicit pair of bar containers -> (herat, xau).
            if _is_bar_container(seq[0]) and _is_bar_container(seq[1]):
                return (
                    _coerce_secondary_bars(seq[0], primary),
                    _coerce_secondary_bars(seq[1], primary),
                )
            # A single (epochs, prices) bar series for HERAT.
            if (
                _is_nonstring_sequence(seq[0])
                and _is_nonstring_sequence(seq[1])
                and not all(isinstance(v, (int, float)) for v in seq)
            ):
                try:
                    seq0 = list(seq[0])
                    seq1 = list(seq[1])
                    epoch_like = (
                        len(seq0) == len(seq1)
                        and len(seq0) > 0
                        and all(isinstance(v, (int, float)) for v in seq0)
                        and all(isinstance(v, (int, float)) for v in seq1)
                        and all(float(v).is_integer() for v in seq0)
                    )
                    if epoch_like and primary.n:
                        tol = max(86400.0, abs(float(primary.epochs[0])) * 0.1)
                        epoch_like = (
                            abs(float(seq0[0]) - float(primary.epochs[0])) <= tol
                            and abs(float(seq0[-1]) - float(primary.epochs[-1])) <= tol
                        )
                    if epoch_like and all(
                        seq0[i] < seq0[i + 1] for i in range(len(seq0) - 1)
                    ):
                        return _BarSeries(seq0, seq1), None
                except (TypeError, ValueError):
                    pass
                # Otherwise treat as two aligned price sequences (length n).
                if len(seq[0]) == primary.n and len(seq[1]) == primary.n:
                    return (
                        _coerce_secondary_bars(seq[0], primary),
                        _coerce_secondary_bars(seq[1], primary),
                    )
        if primary.n and len(seq) == primary.n:
            try:
                if all(isinstance(v, (int, float)) for v in seq):
                    return _coerce_secondary_bars(seq, primary), None
            except TypeError:
                pass
    return None, None

def _settle_abshodeh(
    conn: sqlite3.Connection,
    latest_closed_bar_epoch: int,
    primary: _BarSeries,
    secondary_close_prices: Any,
    *,
    min_origin_epoch: int | None = None,
) -> int:
    herat_series, xau_series = _parse_secondary_series(primary, secondary_close_prices)
    if min_origin_epoch is not None:
        rows = conn.execute(
            "SELECT origin_epoch, tehran_date, spot_price_toman, herat_toman, xau_usd, "
            "parity_toman, bubble_toman, bubble_level_bps, parity_valid "
            "FROM decision_grid WHERE origin_epoch >= ? ORDER BY origin_epoch ASC",
            (int(min_origin_epoch),),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT origin_epoch, tehran_date, spot_price_toman, herat_toman, xau_usd, "
            "parity_toman, bubble_toman, bubble_level_bps, parity_valid "
            "FROM decision_grid ORDER BY origin_epoch ASC"
        ).fetchall()
    existing = _existing_settled_keys(conn, "settled_outcomes")
    payload: list[tuple[Any, ...]] = []
    for r in rows:
        origin_epoch = int(r[0])
        origin_date = str(r[1])
        origin_price = float(r[2])
        if not math.isfinite(origin_price) or origin_price <= 0.0:
            continue
        origin_her = _optional_float(r[3])
        origin_xau = _optional_float(r[4])
        origin_parity = _optional_float(r[5])
        origin_bub_toman = _optional_float(r[6])
        origin_bub_bps = _optional_float(r[7])
        origin_parity_valid = int(r[8] or 0)
        for horizon in HORIZONS_MINUTES:
            target_req = origin_epoch + int(horizon) * 60
            if target_req > latest_closed_bar_epoch:
                continue
            if (origin_epoch, horizon) in existing:
                continue
            t_abs_ep, t_abs_px, t_abs_lag = primary.latest_at(target_req)
            is_price_valid = 0
            price_reason: str | None = None
            target_epoch: int | None = None
            target_price: float | None = None
            price_ret_bps: float | None = None
            price_delta_toman: float | None = None
            if (
                t_abs_ep is None or t_abs_px is None
                or t_abs_lag is None or t_abs_lag > TARGET_WINDOW_TOL_SEC
            ):
                price_reason = "NO_BAR_IN_WINDOW"
            elif _tehran_date(t_abs_ep) != origin_date:
                price_reason = "SESSION_ENDED"
            else:
                p_ret = 10000.0 * math.log(t_abs_px / origin_price)
                if not math.isfinite(p_ret) or abs(p_ret) > OUTLIER_ABS_BPS:
                    price_reason = "OUTLIER_GLITCH"
                else:
                    is_price_valid = 1
                    target_epoch = t_abs_ep
                    target_price = t_abs_px
                    price_ret_bps = p_ret
                    price_delta_toman = t_abs_px - origin_price

            is_bubble_valid = 0
            bubble_reason: str | None = None
            target_bub_bps: float | None = None
            d_bub_bps: float | None = None
            d_bub_toman: float | None = None
            d_xau_bps: float | None = None
            d_her_bps: float | None = None
            identity_err: float | None = None
            origin_bad = (
                not origin_parity_valid or origin_parity is None
                or origin_her is None or origin_xau is None
                or origin_bub_bps is None or origin_bub_toman is None
                or origin_parity <= 0.0 or origin_her <= 0.0 or origin_xau <= 0.0
            )
            if not is_price_valid:
                bubble_reason = price_reason
            elif origin_bad:
                bubble_reason = "ORIGIN_PARITY_STALE"
            else:
                if herat_series is not None:
                    _, t_her_px, t_her_lag = herat_series.latest_at(target_req)
                else:
                    t_her_px, t_her_lag = None, None
                if xau_series is not None:
                    _, t_xau_px, t_xau_lag = xau_series.latest_at(target_req)
                else:
                    t_xau_px, t_xau_lag = None, None
                t_xau_closed = _is_xau_weekend_closed(target_req)
                if t_her_px is None or t_her_lag is None or t_her_lag > MAX_PARITY_LAG_SEC:
                    bubble_reason = "TARGET_HERAT_STALE"
                elif t_xau_px is None or t_xau_lag is None or (
                    (not t_xau_closed) and t_xau_lag > MAX_PARITY_LAG_SEC
                ):
                    bubble_reason = "TARGET_XAU_STALE"
                else:
                    t_parity = float(t_xau_px * t_her_px * PARITY_FACTOR)
                    if t_parity <= 0.0 or target_price is None or target_price <= 0.0:
                        bubble_reason = "OUTLIER_GLITCH"
                    else:
                        t_bub_bps = 10000.0 * math.log(target_price / t_parity)
                        t_bub_toman = target_price - t_parity
                        cand_d_bub = t_bub_bps - origin_bub_bps
                        cand_d_bub_toman = t_bub_toman - origin_bub_toman
                        cand_d_xau = 10000.0 * math.log(t_xau_px / origin_xau)
                        cand_d_her = 10000.0 * math.log(t_her_px / origin_her)
                        cand_id_err = price_ret_bps - (
                            cand_d_xau + cand_d_her + cand_d_bub
                        )
                        if (
                            not math.isfinite(cand_d_bub)
                            or abs(cand_d_bub) > OUTLIER_ABS_BPS
                        ):
                            bubble_reason = "OUTLIER_GLITCH"
                        else:
                            is_bubble_valid = 1
                            target_bub_bps = t_bub_bps
                            d_bub_bps = cand_d_bub
                            d_bub_toman = cand_d_bub_toman
                            d_xau_bps = cand_d_xau
                            d_her_bps = cand_d_her
                            identity_err = cand_id_err
            payload.append((
                origin_epoch, horizon, target_epoch, origin_price,
                target_price, origin_bub_bps, target_bub_bps, d_bub_bps,
                d_bub_toman, price_ret_bps, price_delta_toman, d_xau_bps,
                d_her_bps, identity_err, is_bubble_valid, is_price_valid,
                bubble_reason, price_reason, is_bubble_valid, bubble_reason,
            ))
    if payload:
        conn.executemany(
            "INSERT OR REPLACE INTO settled_outcomes ("
            "origin_epoch, horizon_min, target_epoch, origin_price_toman, "
            "target_price_toman, origin_bubble_bps, target_bubble_bps, "
            "actual_bubble_delta_bps, actual_bubble_delta_toman, "
            "actual_price_return_bps, actual_price_delta_toman, "
            "actual_xau_return_bps, actual_herat_return_bps, identity_err_bps, "
            "is_bubble_valid, is_price_valid, bubble_invalid_reason, "
            "price_invalid_reason, is_valid, invalid_reason) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            payload,
        )
        conn.commit()
    return len(payload)


def _settle_master(
    conn: sqlite3.Connection,
    latest_closed_bar_epoch: int,
    abshodeh_series: _BarSeries,
    herat_series: _BarSeries,
    xau_series: _BarSeries,
    *,
    min_origin_epoch: int | None = None,
) -> int:
    if min_origin_epoch is not None:
        rows = conn.execute(
            "SELECT origin_epoch, tehran_date, spot_abshodeh_toman, "
            "spot_herat_toman, spot_xau_usd, parity_toman, bubble_toman, "
            "bubble_level_bps, parity_valid FROM master_decision_grid "
            "WHERE origin_epoch >= ? ORDER BY origin_epoch ASC",
            (int(min_origin_epoch),),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT origin_epoch, tehran_date, spot_abshodeh_toman, "
            "spot_herat_toman, spot_xau_usd, parity_toman, bubble_toman, "
            "bubble_level_bps, parity_valid FROM master_decision_grid "
            "ORDER BY origin_epoch ASC"
        ).fetchall()
    existing = _existing_settled_keys(conn, "master_settled_outcomes")
    payload: list[tuple[Any, ...]] = []
    for r in rows:
        origin_epoch = int(r[0])
        origin_date = str(r[1])
        origin_price = float(r[2])
        if not math.isfinite(origin_price) or origin_price <= 0.0:
            continue
        origin_her = _optional_float(r[3])
        origin_xau = _optional_float(r[4])
        origin_parity = _optional_float(r[5])
        origin_bub_toman = _optional_float(r[6])
        origin_bub_bps = _optional_float(r[7])
        origin_parity_valid = int(r[8] or 0)
        for horizon in HORIZONS_MINUTES:
            target_req = origin_epoch + int(horizon) * 60
            if target_req > latest_closed_bar_epoch:
                continue
            if (origin_epoch, horizon) in existing:
                continue
            t_abs_ep, t_abs_px, t_abs_lag = abshodeh_series.latest_at(target_req)
            is_price_valid = 0
            price_reason: str | None = None
            target_epoch: int | None = None
            target_price: float | None = None
            price_log_bps: float | None = None
            price_delta_toman: float | None = None
            if (
                t_abs_ep is None or t_abs_px is None
                or t_abs_lag is None or t_abs_lag > TARGET_WINDOW_TOL_SEC
            ):
                price_reason = "NO_BAR_IN_WINDOW"
            elif _tehran_date(t_abs_ep) != origin_date:
                price_reason = "SESSION_ENDED"
            else:
                p_ret = 10000.0 * math.log(t_abs_px / origin_price)
                if not math.isfinite(p_ret) or abs(p_ret) > OUTLIER_ABS_BPS:
                    price_reason = "OUTLIER_GLITCH"
                else:
                    is_price_valid = 1
                    target_epoch = t_abs_ep
                    target_price = t_abs_px
                    price_log_bps = p_ret
                    price_delta_toman = t_abs_px - origin_price

            is_bubble_valid = 0
            bubble_reason: str | None = None
            target_bub_bps: float | None = None
            d_bub_bps: float | None = None
            d_her_bps: float | None = None
            d_xau_bps: float | None = None
            identity_err: float | None = None
            origin_bad = (
                not origin_parity_valid or origin_parity is None
                or origin_her is None or origin_xau is None
                or origin_bub_bps is None or origin_bub_toman is None
                or origin_parity <= 0.0 or origin_her <= 0.0 or origin_xau <= 0.0
            )
            if not is_price_valid:
                bubble_reason = price_reason
            elif origin_bad:
                bubble_reason = "ORIGIN_PARITY_STALE"
            else:
                _, t_her_px, t_her_lag = herat_series.latest_at(target_req)
                _, t_xau_px, t_xau_lag = xau_series.latest_at(target_req)
                t_xau_closed = _is_xau_weekend_closed(target_req)
                if t_her_px is None or t_her_lag is None or t_her_lag > MAX_PARITY_LAG_SEC:
                    bubble_reason = "TARGET_HERAT_STALE"
                elif t_xau_px is None or t_xau_lag is None or (
                    (not t_xau_closed) and t_xau_lag > MAX_PARITY_LAG_SEC
                ):
                    bubble_reason = "TARGET_XAU_STALE"
                else:
                    t_parity = float(t_xau_px * t_her_px * PARITY_FACTOR)
                    if t_parity <= 0.0 or target_price is None or target_price <= 0.0:
                        bubble_reason = "OUTLIER_GLITCH"
                    else:
                        t_bub_bps = 10000.0 * math.log(target_price / t_parity)
                        cand_d_bub = t_bub_bps - origin_bub_bps
                        cand_d_xau = 10000.0 * math.log(t_xau_px / origin_xau)
                        cand_d_her = 10000.0 * math.log(t_her_px / origin_her)
                        cand_id_err = price_log_bps - (
                            cand_d_xau + cand_d_her + cand_d_bub
                        )
                        if (
                            not math.isfinite(cand_d_bub)
                            or abs(cand_d_bub) > OUTLIER_ABS_BPS
                        ):
                            bubble_reason = "OUTLIER_GLITCH"
                        else:
                            is_bubble_valid = 1
                            target_bub_bps = t_bub_bps
                            d_bub_bps = cand_d_bub
                            d_her_bps = cand_d_her
                            d_xau_bps = cand_d_xau
                            identity_err = cand_id_err
            payload.append((
                origin_epoch, horizon, target_epoch, origin_price,
                target_price, origin_bub_bps, target_bub_bps, price_log_bps,
                price_delta_toman, d_her_bps, d_xau_bps, d_bub_bps,
                identity_err, is_price_valid, is_bubble_valid, bubble_reason,
            ))
    if payload:
        conn.executemany(
            "INSERT OR REPLACE INTO master_settled_outcomes ("
            "origin_epoch, horizon_min, target_epoch, origin_price_toman, "
            "target_price_toman, origin_bubble_bps, target_bubble_bps, "
            "actual_price_log_bps, actual_price_delta_toman, "
            "actual_herat_log_bps, actual_xau_log_bps, actual_bubble_delta_bps, "
            "identity_err_bps, is_price_valid, is_bubble_valid, invalid_reason) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            payload,
        )
        conn.commit()
    return len(payload)


def settle_matured_desk_outcomes(
    conn: sqlite3.Connection,
    desk_key: str,
    latest_closed_bar_epoch: int,
    close_epochs: Iterable[Any],
    close_prices: Iterable[Any],
    *,
    secondary_close_prices: Any = None,
    min_origin_epoch: int | None = None,
) -> int:
    """Settle only matured ``(origin_epoch, horizon_min)`` desk outcomes.

    A row is eligible only when
    ``origin_epoch + horizon_min * 60 <= latest_closed_bar_epoch``; horizons
    whose target lies after the latest closed bar are never inserted early.
    For the ``ABSHODEH`` desk, ``secondary_close_prices`` may supply the
    ``HERAT``/``XAU`` legs as ``{"herat": bars, "xau": bars}`` (each bar input
    accepts ``(epochs, prices)``, a close-column mapping, or an epoch->price
    mapping).
    """

    key = _normalize_desk_key(desk_key)
    latest = int(latest_closed_bar_epoch)
    primary = _BarSeries(close_epochs, close_prices)
    if key == "HERAT":
        return _settle_herat(conn, latest, primary, min_origin_epoch=min_origin_epoch)
    if key == "XAU":
        return _settle_xau(conn, latest, primary, min_origin_epoch=min_origin_epoch)
    return _settle_abshodeh(
        conn, latest, primary, secondary_close_prices, min_origin_epoch=min_origin_epoch
    )


def settle_matured_master_outcomes(
    conn: sqlite3.Connection,
    latest_closed_bar_epoch: int,
    abshodeh_bars: Any,
    herat_bars: Any,
    xau_bars: Any,
    *,
    min_origin_epoch: int | None = None,
) -> int:
    """Settle only matured master outcomes on ``master_settled_outcomes``."""

    return _settle_master(
        conn,
        int(latest_closed_bar_epoch),
        _coerce_bars(abshodeh_bars),
        _coerce_bars(herat_bars),
        _coerce_bars(xau_bars),
        min_origin_epoch=min_origin_epoch,
    )


# ---------------------------------------------------------------------------
# Causal signal read helper
# ---------------------------------------------------------------------------
_CAUSAL_SIGNAL_TABLES: frozenset[str] = frozenset(
    POD_SIGNAL_TABLES + MASTER_SIGNAL_TABLES
)


def load_latest_valid_signals(
    conn: sqlite3.Connection,
    table_name: str,
    origin_epoch: int,
    horizon_min: int,
    *,
    model_name: str | None = None,
) -> list[dict[str, Any]]:
    """Return the latest causally valid signal row per model.

    Enforces ``origin_epoch <= T`` and strict ``expires_epoch > T`` so a signal
    is never visible before its origin or at/after its expiration boundary.
    Results are ordered by descending origin epoch (then ``signal_id``).
    """

    if table_name not in _CAUSAL_SIGNAL_TABLES:
        raise ValueError(
            f"Invalid causal signal table '{table_name}'. "
            f"Must be one of {sorted(_CAUSAL_SIGNAL_TABLES)}"
        )
    t = int(origin_epoch)
    horizon = int(horizon_min)
    params: list[Any] = [t, t, horizon]
    sql = (
        f"SELECT * FROM {table_name} "
        "WHERE origin_epoch <= ? AND expires_epoch > ? AND horizon_min = ?"
    )
    if model_name is not None:
        sql += " AND model_name = ?"
        params.append(str(model_name))
    sql += " ORDER BY origin_epoch DESC, signal_id DESC"
    cur = conn.execute(sql, params)
    columns = [d[0] for d in cur.description]
    latest_by_model: dict[Any, dict[str, Any]] = {}
    for raw in cur.fetchall():
        if isinstance(raw, sqlite3.Row):
            row = {col: raw[col] for col in columns}
        else:
            row = dict(zip(columns, raw))
        model = row.get("model_name")
        if model not in latest_by_model:
            latest_by_model[model] = row
    return list(latest_by_model.values())

