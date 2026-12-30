"""Standardized V4.0 SQLite schema, hard insert quality gates, and in-place settlement.

All 5 desks share the exact same 4-table structure:
1. ``market_state_grid``
2. ``pod_signals_ledger``
3. ``desk_head_ledger``
4. ``desk_audit_log`` (30-day rolling prune)

``master_v4_brain.sqlite3`` stores:
1. ``master_market_state``
2. ``master_desk_inputs``
3. ``master_signals_ledger``
4. ``model_registry_log``
5. ``master_audit_log`` (30-day rolling prune)
"""

from __future__ import annotations

from contextlib import contextmanager
import json
import math
import numbers
from pathlib import Path
import sqlite3
import time
from typing import Any, Iterator, Mapping
import urllib.parse

from .bubble_parity import compute_bubble_parity
from .clock_calendar import tehran_clock_fields
from .contracts import (
    AUDIT_LOG_RETENTION_DAYS,
    DESK_KEYS,
    ENGINE_VERSION,
    HORIZON_FLAT_BPS,
    HORIZONS_MINUTES,
    SCHEMA_VERSION,
    is_finite_number,
    is_valid_bubble_bps,
    is_valid_horizon,
    is_valid_price,
    is_valid_return_bps,
)

DESK_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS market_state_grid (
    origin_epoch INTEGER PRIMARY KEY,
    desk_key TEXT NOT NULL,
    engine_version TEXT NOT NULL,
    schema_version TEXT NOT NULL,
    tehran_hour INTEGER NOT NULL CHECK (tehran_hour BETWEEN 0 AND 23),
    jalali_weekday INTEGER NOT NULL CHECK (jalali_weekday BETWEEN 0 AND 6),
    jalali_date TEXT NOT NULL,
    session TEXT NOT NULL,
    is_open INTEGER NOT NULL,
    warmup_phase TEXT NOT NULL,
    warmup_weight REAL NOT NULL,
    suppress_burst INTEGER NOT NULL DEFAULT 0,
    spot_value REAL,
    spot_source TEXT NOT NULL DEFAULT '',
    bar_age_sec REAL,
    regime TEXT NOT NULL DEFAULT 'UNKNOWN',
    parity_mode TEXT NOT NULL DEFAULT '',
    parity_valid INTEGER NOT NULL DEFAULT 1,
    shock_mask_active INTEGER NOT NULL DEFAULT 0,
    vol_bps_60m REAL,
    meta_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS pod_signals_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    origin_epoch INTEGER NOT NULL,
    target_epoch INTEGER NOT NULL,
    horizon_min INTEGER NOT NULL CHECK (horizon_min IN (30, 60, 120, 240)),
    desk_key TEXT NOT NULL,
    pod_id TEXT NOT NULL,
    model_id TEXT NOT NULL,
    engine_version TEXT NOT NULL,
    tehran_hour INTEGER NOT NULL CHECK (tehran_hour BETWEEN 0 AND 23),
    jalali_weekday INTEGER NOT NULL CHECK (jalali_weekday BETWEEN 0 AND 6),
    origin_value REAL,
    pred_value REAL,
    pred_return_bps REAL NOT NULL,
    pred_direction TEXT NOT NULL,
    pred_prob REAL NOT NULL CHECK (pred_prob >= 0.0 AND pred_prob <= 1.0),
    q10_bps REAL,
    q90_bps REAL,
    warmup_weight REAL NOT NULL DEFAULT 1.0,
    is_directional_vote INTEGER NOT NULL DEFAULT 1,
    shock_mask_active INTEGER NOT NULL DEFAULT 0,
    features_json TEXT NOT NULL DEFAULT '{}',
    -- Same-row settlement columns populated in-place once target_epoch is reached
    actual_value REAL,
    actual_return_bps REAL,
    abs_error_bps REAL,
    direction_hit INTEGER,
    inside_band INTEGER,
    path_max_bps REAL,
    path_min_bps REAL,
    outcome_status TEXT NOT NULL DEFAULT 'PENDING',
    settled_epoch INTEGER,
    UNIQUE(origin_epoch, horizon_min, pod_id)
);

CREATE TABLE IF NOT EXISTS desk_head_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    origin_epoch INTEGER NOT NULL,
    target_epoch INTEGER NOT NULL,
    horizon_min INTEGER NOT NULL CHECK (horizon_min IN (30, 60, 120, 240)),
    desk_key TEXT NOT NULL,
    head_id TEXT NOT NULL,
    model_id TEXT NOT NULL,
    engine_version TEXT NOT NULL,
    tehran_hour INTEGER NOT NULL CHECK (tehran_hour BETWEEN 0 AND 23),
    jalali_weekday INTEGER NOT NULL CHECK (jalali_weekday BETWEEN 0 AND 6),
    origin_value REAL,
    pred_value REAL,
    pred_return_bps REAL NOT NULL,
    pred_direction TEXT NOT NULL,
    pred_prob REAL NOT NULL CHECK (pred_prob >= 0.0 AND pred_prob <= 1.0),
    q10_bps REAL,
    q90_bps REAL,
    ai_used INTEGER NOT NULL DEFAULT 0,
    ai_model_id TEXT NOT NULL DEFAULT '',
    weights_json TEXT NOT NULL DEFAULT '{}',
    reasoning_fa TEXT NOT NULL DEFAULT '',
    -- Same-row settlement columns populated in-place once target_epoch is reached
    actual_value REAL,
    actual_return_bps REAL,
    abs_error_bps REAL,
    direction_hit INTEGER,
    inside_band INTEGER,
    path_max_bps REAL,
    path_min_bps REAL,
    outcome_status TEXT NOT NULL DEFAULT 'PENDING',
    settled_epoch INTEGER,
    UNIQUE(origin_epoch, horizon_min, head_id)
);

CREATE TABLE IF NOT EXISTS desk_audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_epoch INTEGER NOT NULL,
    desk_key TEXT NOT NULL,
    engine_version TEXT NOT NULL,
    tehran_hour INTEGER NOT NULL CHECK (tehran_hour BETWEEN 0 AND 23),
    jalali_weekday INTEGER NOT NULL CHECK (jalali_weekday BETWEEN 0 AND 6),
    level TEXT NOT NULL,
    event_code TEXT NOT NULL,
    message TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_pod_ledger_target ON pod_signals_ledger(target_epoch);
CREATE INDEX IF NOT EXISTS idx_pod_ledger_pending ON pod_signals_ledger(outcome_status, target_epoch);
CREATE INDEX IF NOT EXISTS idx_pod_ledger_origin_h ON pod_signals_ledger(origin_epoch, horizon_min);
CREATE INDEX IF NOT EXISTS idx_head_ledger_target ON desk_head_ledger(target_epoch);
CREATE INDEX IF NOT EXISTS idx_head_ledger_pending ON desk_head_ledger(outcome_status, target_epoch);
CREATE INDEX IF NOT EXISTS idx_head_ledger_origin_h ON desk_head_ledger(origin_epoch, horizon_min);
CREATE INDEX IF NOT EXISTS idx_desk_audit_ts ON desk_audit_log(ts_epoch);
"""

MASTER_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS master_market_state (
    origin_epoch INTEGER PRIMARY KEY,
    engine_version TEXT NOT NULL,
    schema_version TEXT NOT NULL,
    tehran_hour INTEGER NOT NULL CHECK (tehran_hour BETWEEN 0 AND 23),
    jalali_weekday INTEGER NOT NULL CHECK (jalali_weekday BETWEEN 0 AND 6),
    jalali_date TEXT NOT NULL,
    abshodeh_spot REAL,
    herat_spot REAL,
    xau_spot REAL,
    bubble_bps REAL,
    parity_mode TEXT NOT NULL DEFAULT '',
    parity_valid INTEGER NOT NULL DEFAULT 0,
    shock_mask_active INTEGER NOT NULL DEFAULT 0,
    meta_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS master_desk_inputs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    origin_epoch INTEGER NOT NULL,
    horizon_min INTEGER NOT NULL CHECK (horizon_min IN (30, 60, 120, 240)),
    desk_key TEXT NOT NULL,
    engine_version TEXT NOT NULL,
    model_id TEXT NOT NULL,
    tehran_hour INTEGER NOT NULL CHECK (tehran_hour BETWEEN 0 AND 23),
    jalali_weekday INTEGER NOT NULL CHECK (jalali_weekday BETWEEN 0 AND 6),
    desk_pred_return_bps REAL,
    desk_pred_direction TEXT NOT NULL DEFAULT 'NEUTRAL',
    desk_pred_prob REAL,
    desk_q10_bps REAL,
    desk_q90_bps REAL,
    desk_age_sec REAL,
    is_fresh INTEGER NOT NULL DEFAULT 0,
    weight_used REAL NOT NULL DEFAULT 0.0,
    UNIQUE(origin_epoch, horizon_min, desk_key)
);

CREATE TABLE IF NOT EXISTS master_signals_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    origin_epoch INTEGER NOT NULL,
    target_epoch INTEGER NOT NULL,
    horizon_min INTEGER NOT NULL CHECK (horizon_min IN (30, 60, 120, 240)),
    model_id TEXT NOT NULL,
    engine_version TEXT NOT NULL,
    tehran_hour INTEGER NOT NULL CHECK (tehran_hour BETWEEN 0 AND 23),
    jalali_weekday INTEGER NOT NULL CHECK (jalali_weekday BETWEEN 0 AND 6),
    origin_price REAL,
    pred_price REAL,
    pred_return_bps REAL NOT NULL,
    pred_direction TEXT NOT NULL,
    pred_prob REAL NOT NULL CHECK (pred_prob >= 0.0 AND pred_prob <= 1.0),
    q10_bps REAL,
    q90_bps REAL,
    ai_used INTEGER NOT NULL DEFAULT 0,
    ai_model_id TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    -- Same-row settlement
    actual_price REAL,
    actual_return_bps REAL,
    abs_error_bps REAL,
    direction_hit INTEGER,
    inside_band INTEGER,
    path_max_bps REAL,
    path_min_bps REAL,
    outcome_status TEXT NOT NULL DEFAULT 'PENDING',
    settled_epoch INTEGER,
    UNIQUE(origin_epoch, horizon_min, model_id)
);

CREATE TABLE IF NOT EXISTS model_registry_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    registered_epoch INTEGER NOT NULL,
    desk_key TEXT NOT NULL,
    model_id TEXT NOT NULL,
    engine_version TEXT NOT NULL,
    artifact_path TEXT NOT NULL DEFAULT '',
    train_start_iso TEXT NOT NULL DEFAULT '',
    train_end_iso TEXT NOT NULL DEFAULT '',
    metrics_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'CANDIDATE',
    UNIQUE(desk_key, model_id)
);

CREATE TABLE IF NOT EXISTS master_audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_epoch INTEGER NOT NULL,
    engine_version TEXT NOT NULL,
    tehran_hour INTEGER NOT NULL CHECK (tehran_hour BETWEEN 0 AND 23),
    jalali_weekday INTEGER NOT NULL CHECK (jalali_weekday BETWEEN 0 AND 6),
    level TEXT NOT NULL,
    event_code TEXT NOT NULL,
    message TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_master_signals_target ON master_signals_ledger(target_epoch);
CREATE INDEX IF NOT EXISTS idx_master_signals_pending ON master_signals_ledger(outcome_status, target_epoch);
CREATE INDEX IF NOT EXISTS idx_master_inputs_origin ON master_desk_inputs(origin_epoch, horizon_min);
CREATE INDEX IF NOT EXISTS idx_master_audit_ts ON master_audit_log(ts_epoch);

CREATE TABLE IF NOT EXISTS v4_ai_usage_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_epoch INTEGER NOT NULL,
    day_utc TEXT NOT NULL,
    model_id TEXT NOT NULL,
    role TEXT NOT NULL,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0.0,
    ok INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_v4_ai_usage_day ON v4_ai_usage_log(day_utc);
"""


def _connect(db_path: Path | str, *, read_only: bool = False) -> sqlite3.Connection:
    path = Path(db_path)
    if read_only:
        qpath = urllib.parse.quote(str(path.resolve()), safe="/:")
        con = sqlite3.connect(f"file:{qpath}?mode=ro", uri=True, timeout=30.0)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Autocommit mode lets open_db() start explicit BEGIN IMMEDIATE transactions
        # avoiding SQLite WAL read-to-write upgrade SQLITE_BUSY deadlocks.
        con = sqlite3.connect(str(path), timeout=30.0, isolation_level=None)
        con.execute("PRAGMA busy_timeout=30000")
        con.execute("PRAGMA synchronous=NORMAL")
    con.row_factory = sqlite3.Row
    return con


@contextmanager
def open_db(db_path: Path | str, *, read_only: bool = False) -> Iterator[sqlite3.Connection]:
    con = _connect(db_path, read_only=read_only)
    try:
        if not read_only:
            con.execute("BEGIN IMMEDIATE")
        yield con
        if not read_only and con.in_transaction:
            con.execute("COMMIT")
    except Exception:
        if not read_only and con.in_transaction:
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()


def _init_wal(path: Path, schema_sql: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path), timeout=30.0, isolation_level=None)
    try:
        con.execute("PRAGMA busy_timeout=30000")
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        con.executescript(schema_sql)
    finally:
        con.close()
    return path


def init_desk_db(db_path: Path | str) -> Path:
    return _init_wal(Path(db_path), DESK_SCHEMA_SQL)


def init_master_db(db_path: Path | str) -> Path:
    return _init_wal(Path(db_path), MASTER_SCHEMA_SQL)


def _validate_direction(direction: str) -> str:
    d = str(direction).strip().upper()
    if d not in {"UP", "DOWN", "FLAT", "NEUTRAL"}:
        raise ValueError(f"Invalid direction: {direction!r}")
    return d


def _validate_prob(prob: float) -> float:
    if not is_finite_number(prob):
        raise ValueError(f"pred_prob must be finite, got {prob!r}")
    p = float(prob)
    if not (0.0 <= p <= 1.0):
        raise ValueError(f"pred_prob out of [0, 1]: {p}")
    return p


def _validate_spot_optional(desk_key: str, value: float | None) -> float | None:
    if value is None:
        return None
    dk = str(desk_key).strip().upper()
    if dk == "ABSHODEH":
        if not is_valid_bubble_bps(value):
            raise ValueError(f"Invalid bubble_bps for ABSHODEH: {value!r}")
        return float(value)
    if dk == "NEWS_EVENTS":
        if not is_finite_number(value):
            raise ValueError(f"Invalid numeric value for NEWS_EVENTS: {value!r}")
        return float(value)
    if not is_valid_price(dk, value):
        raise ValueError(f"Invalid spot price for {dk}: {value!r}")
    return float(value)


def _json_dumps(obj: Mapping[str, Any] | None) -> str:
    return json.dumps(dict(obj or {}), ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def insert_market_state(
    con: sqlite3.Connection,
    *,
    origin_epoch: int,
    desk_key: str,
    session: str,
    is_open: bool,
    warmup_phase: str,
    warmup_weight: float,
    suppress_burst: bool = False,
    spot_value: float | None = None,
    spot_source: str = "",
    bar_age_sec: float | None = None,
    regime: str = "UNKNOWN",
    parity_mode: str = "",
    parity_valid: bool = True,
    shock_mask_active: bool = False,
    vol_bps_60m: float | None = None,
    meta: Mapping[str, Any] | None = None,
) -> None:
    origin_ep = _validate_epoch(origin_epoch, "origin_epoch")
    dk = _validate_desk_key(desk_key)
    if not is_finite_number(warmup_weight) or not (0.0 <= float(warmup_weight) <= 1.0):
        raise ValueError(f"Invalid warmup_weight: {warmup_weight!r}")
    if bar_age_sec is not None and (not is_finite_number(bar_age_sec) or float(bar_age_sec) < 0.0):
        raise ValueError(f"Invalid bar_age_sec: {bar_age_sec!r}")
    clk = tehran_clock_fields(origin_ep)
    validated_spot = _validate_spot_optional(dk, spot_value)
    if vol_bps_60m is not None and (not is_finite_number(vol_bps_60m) or float(vol_bps_60m) < 0):
        raise ValueError(f"Invalid vol_bps_60m: {vol_bps_60m!r}")
    con.execute(
        """
        INSERT OR REPLACE INTO market_state_grid (
            origin_epoch, desk_key, engine_version, schema_version,
            tehran_hour, jalali_weekday, jalali_date, session,
            is_open, warmup_phase, warmup_weight, suppress_burst,
            spot_value, spot_source, bar_age_sec, regime,
            parity_mode, parity_valid, shock_mask_active, vol_bps_60m, meta_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            origin_ep,
            dk,
            ENGINE_VERSION,
            SCHEMA_VERSION,
            int(clk["tehran_hour"]),
            int(clk["jalali_weekday"]),
            str(clk["jalali_date"]),
            str(session),
            1 if is_open else 0,
            str(warmup_phase),
            float(warmup_weight),
            1 if suppress_burst else 0,
            validated_spot,
            str(spot_source),
            None if bar_age_sec is None else float(bar_age_sec),
            str(regime),
            str(parity_mode),
            1 if parity_valid else 0,
            1 if shock_mask_active else 0,
            None if vol_bps_60m is None else float(vol_bps_60m),
            _json_dumps(meta),
        ),
    )


def _validate_epoch(epoch: Any, name: str = "origin_epoch") -> int:
    if isinstance(epoch, bool) or type(epoch).__name__ == "bool_":
        raise ValueError(f"{name} must be an integer epoch, got bool {epoch!r}")
    if isinstance(epoch, numbers.Integral):
        ep = int(epoch)
    elif isinstance(epoch, float) and math.isfinite(epoch) and epoch.is_integer():
        ep = int(epoch)
    else:
        raise ValueError(f"{name} must be a positive integer epoch, got {epoch!r}")
    if ep <= 0:
        raise ValueError(f"{name} must be positive, got {ep}")
    return ep


def _validate_desk_key(desk_key: str) -> str:
    dk = str(desk_key).strip().upper()
    if dk not in DESK_KEYS:
        raise ValueError(f"Unknown desk_key: {desk_key!r}; allowed={DESK_KEYS}")
    return dk


def _validate_quantiles(q10_bps: float | None, q90_bps: float | None) -> tuple[float | None, float | None]:
    q10_v: float | None = None
    q90_v: float | None = None
    if q10_bps is not None:
        if not is_finite_number(q10_bps):
            raise ValueError(f"q10_bps must be finite: {q10_bps!r}")
        q10_v = float(q10_bps)
        if not (-10_000.0 <= q10_v <= 10_000.0):
            raise ValueError(f"q10_bps out of bounds [-10000, 10000]: {q10_v}")
    if q90_bps is not None:
        if not is_finite_number(q90_bps):
            raise ValueError(f"q90_bps must be finite: {q90_bps!r}")
        q90_v = float(q90_bps)
        if not (-10_000.0 <= q90_v <= 10_000.0):
            raise ValueError(f"q90_bps out of bounds [-10000, 10000]: {q90_v}")
    if q10_v is not None and q90_v is not None and q10_v > q90_v:
        raise ValueError(f"q10_bps ({q10_v}) > q90_bps ({q90_v})")
    return q10_v, q90_v


def insert_pod_signal(
    con: sqlite3.Connection,
    *,
    origin_epoch: int,
    horizon_min: int,
    desk_key: str,
    pod_id: str,
    model_id: str,
    pred_return_bps: float,
    pred_direction: str,
    pred_prob: float,
    origin_value: float | None = None,
    pred_value: float | None = None,
    q10_bps: float | None = None,
    q90_bps: float | None = None,
    warmup_weight: float = 1.0,
    is_directional_vote: bool = True,
    shock_mask_active: bool = False,
    features: Mapping[str, Any] | None = None,
) -> None:
    origin_ep = _validate_epoch(origin_epoch, "origin_epoch")
    dk = _validate_desk_key(desk_key)
    if not is_valid_horizon(horizon_min):
        raise ValueError(f"Unsupported horizon_min: {horizon_min!r}; allowed={HORIZONS_MINUTES}")
    if not is_valid_return_bps(pred_return_bps):
        raise ValueError(f"Invalid pred_return_bps: {pred_return_bps!r}")
    if not is_finite_number(warmup_weight) or not (0.0 <= float(warmup_weight) <= 1.0):
        raise ValueError(f"Invalid warmup_weight: {warmup_weight!r}")
    q10_v, q90_v = _validate_quantiles(q10_bps, q90_bps)
    val_origin = _validate_spot_optional(dk, origin_value)
    val_pred = _validate_spot_optional(dk, pred_value)
    direction = _validate_direction(pred_direction)
    prob = _validate_prob(pred_prob)
    clk = tehran_clock_fields(origin_ep)
    target_epoch = origin_ep + int(horizon_min) * 60
    con.execute(
        """
        INSERT INTO pod_signals_ledger (
            origin_epoch, target_epoch, horizon_min, desk_key, pod_id, model_id,
            engine_version, tehran_hour, jalali_weekday,
            origin_value, pred_value, pred_return_bps, pred_direction, pred_prob,
            q10_bps, q90_bps, warmup_weight, is_directional_vote, shock_mask_active,
            features_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(origin_epoch, horizon_min, pod_id) DO UPDATE SET
            target_epoch = excluded.target_epoch,
            desk_key = excluded.desk_key,
            model_id = excluded.model_id,
            engine_version = excluded.engine_version,
            tehran_hour = excluded.tehran_hour,
            jalali_weekday = excluded.jalali_weekday,
            origin_value = excluded.origin_value,
            pred_value = excluded.pred_value,
            pred_return_bps = excluded.pred_return_bps,
            pred_direction = excluded.pred_direction,
            pred_prob = excluded.pred_prob,
            q10_bps = excluded.q10_bps,
            q90_bps = excluded.q90_bps,
            warmup_weight = excluded.warmup_weight,
            is_directional_vote = excluded.is_directional_vote,
            shock_mask_active = excluded.shock_mask_active,
            features_json = excluded.features_json
        WHERE outcome_status = 'PENDING'
        """,
        (
            origin_ep,
            target_epoch,
            int(horizon_min),
            dk,
            str(pod_id),
            str(model_id),
            ENGINE_VERSION,
            int(clk["tehran_hour"]),
            int(clk["jalali_weekday"]),
            val_origin,
            val_pred,
            float(pred_return_bps),
            direction,
            prob,
            q10_v,
            q90_v,
            float(warmup_weight),
            1 if is_directional_vote else 0,
            1 if shock_mask_active else 0,
            _json_dumps(features),
        ),
    )


def insert_desk_head_signal(
    con: sqlite3.Connection,
    *,
    origin_epoch: int,
    horizon_min: int,
    desk_key: str,
    head_id: str,
    model_id: str,
    pred_return_bps: float,
    pred_direction: str,
    pred_prob: float,
    origin_value: float | None = None,
    pred_value: float | None = None,
    q10_bps: float | None = None,
    q90_bps: float | None = None,
    ai_used: bool = False,
    ai_model_id: str = "",
    weights: Mapping[str, Any] | None = None,
    reasoning_fa: str = "",
) -> None:
    origin_ep = _validate_epoch(origin_epoch, "origin_epoch")
    dk = _validate_desk_key(desk_key)
    if not is_valid_horizon(horizon_min):
        raise ValueError(f"Unsupported horizon_min: {horizon_min!r}; allowed={HORIZONS_MINUTES}")
    if not is_valid_return_bps(pred_return_bps):
        raise ValueError(f"Invalid pred_return_bps: {pred_return_bps!r}")
    q10_v, q90_v = _validate_quantiles(q10_bps, q90_bps)
    val_origin = _validate_spot_optional(dk, origin_value)
    val_pred = _validate_spot_optional(dk, pred_value)
    direction = _validate_direction(pred_direction)
    prob = _validate_prob(pred_prob)
    clk = tehran_clock_fields(origin_ep)
    target_epoch = origin_ep + int(horizon_min) * 60
    con.execute(
        """
        INSERT INTO desk_head_ledger (
            origin_epoch, target_epoch, horizon_min, desk_key, head_id, model_id,
            engine_version, tehran_hour, jalali_weekday,
            origin_value, pred_value, pred_return_bps, pred_direction, pred_prob,
            q10_bps, q90_bps, ai_used, ai_model_id, weights_json, reasoning_fa
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(origin_epoch, horizon_min, head_id) DO UPDATE SET
            target_epoch = excluded.target_epoch,
            desk_key = excluded.desk_key,
            model_id = excluded.model_id,
            engine_version = excluded.engine_version,
            tehran_hour = excluded.tehran_hour,
            jalali_weekday = excluded.jalali_weekday,
            origin_value = excluded.origin_value,
            pred_value = excluded.pred_value,
            pred_return_bps = excluded.pred_return_bps,
            pred_direction = excluded.pred_direction,
            pred_prob = excluded.pred_prob,
            q10_bps = excluded.q10_bps,
            q90_bps = excluded.q90_bps,
            ai_used = excluded.ai_used,
            ai_model_id = excluded.ai_model_id,
            weights_json = excluded.weights_json,
            reasoning_fa = excluded.reasoning_fa
        WHERE outcome_status = 'PENDING'
        """,
        (
            origin_ep,
            target_epoch,
            int(horizon_min),
            dk,
            str(head_id),
            str(model_id),
            ENGINE_VERSION,
            int(clk["tehran_hour"]),
            int(clk["jalali_weekday"]),
            val_origin,
            val_pred,
            float(pred_return_bps),
            direction,
            prob,
            q10_v,
            q90_v,
            1 if ai_used else 0,
            str(ai_model_id),
            _json_dumps(weights),
            str(reasoning_fa),
        ),
    )


def insert_master_market_state(
    con: sqlite3.Connection,
    *,
    origin_epoch: int,
    abshodeh_spot: float,
    herat_spot: float | None = None,
    xau_spot: float | None = None,
    bubble_bps: float | None = None,
    parity_mode: str = "NORMAL",
    parity_valid: bool = True,
    shock_mask_active: bool = False,
    meta: Mapping[str, Any] | None = None,
) -> None:
    origin_ep = _validate_epoch(origin_epoch, "origin_epoch")
    if not is_valid_price("ABSHODEH", abshodeh_spot):
        raise ValueError(f"Invalid master abshodeh_spot: {abshodeh_spot!r}")
    hr_v = _validate_spot_optional("HERAT", herat_spot)
    x_v = _validate_spot_optional("XAU", xau_spot)
    bb_v = _validate_spot_optional("ABSHODEH", bubble_bps)
    clk = tehran_clock_fields(origin_ep)
    con.execute(
        """
        INSERT OR REPLACE INTO master_market_state (
            origin_epoch, engine_version, schema_version, tehran_hour, jalali_weekday, jalali_date,
            abshodeh_spot, herat_spot, xau_spot, bubble_bps, parity_mode, parity_valid, shock_mask_active, meta_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            origin_ep,
            ENGINE_VERSION,
            SCHEMA_VERSION,
            int(clk["tehran_hour"]),
            int(clk["jalali_weekday"]),
            str(clk["jalali_date"]),
            float(abshodeh_spot),
            hr_v,
            x_v,
            bb_v,
            str(parity_mode),
            1 if parity_valid else 0,
            1 if shock_mask_active else 0,
            _json_dumps(meta),
        ),
    )


def insert_master_desk_input(
    con: sqlite3.Connection,
    *,
    origin_epoch: int,
    horizon_min: int,
    desk_key: str,
    model_id: str,
    desk_pred_return_bps: float,
    desk_pred_direction: str,
    desk_pred_prob: float,
    desk_q10_bps: float | None = None,
    desk_q90_bps: float | None = None,
    desk_age_sec: float | None = None,
    is_fresh: bool = True,
    weight_used: float = 0.0,
) -> None:
    origin_ep = _validate_epoch(origin_epoch, "origin_epoch")
    dk = _validate_desk_key(desk_key)
    if not is_valid_horizon(horizon_min):
        raise ValueError(f"Unsupported horizon_min: {horizon_min!r}")
    if not is_valid_return_bps(desk_pred_return_bps):
        raise ValueError(f"Invalid desk_pred_return_bps: {desk_pred_return_bps!r}")
    if desk_age_sec is not None and (not is_finite_number(desk_age_sec) or float(desk_age_sec) < 0.0):
        raise ValueError(f"Invalid desk_age_sec: {desk_age_sec!r}")
    if not is_finite_number(weight_used):
        raise ValueError(f"Invalid weight_used: {weight_used!r}")
    q10_v, q90_v = _validate_quantiles(desk_q10_bps, desk_q90_bps)
    direction = _validate_direction(desk_pred_direction)
    prob = _validate_prob(desk_pred_prob)
    clk = tehran_clock_fields(origin_ep)
    con.execute(
        """
        INSERT OR REPLACE INTO master_desk_inputs (
            origin_epoch, horizon_min, desk_key, engine_version, model_id,
            tehran_hour, jalali_weekday, desk_pred_return_bps, desk_pred_direction,
            desk_pred_prob, desk_q10_bps, desk_q90_bps, desk_age_sec, is_fresh, weight_used
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            origin_ep,
            int(horizon_min),
            dk,
            ENGINE_VERSION,
            str(model_id),
            int(clk["tehran_hour"]),
            int(clk["jalali_weekday"]),
            float(desk_pred_return_bps),
            direction,
            prob,
            q10_v,
            q90_v,
            None if desk_age_sec is None else float(desk_age_sec),
            1 if is_fresh else 0,
            float(weight_used),
        ),
    )


def insert_master_signal(
    con: sqlite3.Connection,
    *,
    origin_epoch: int,
    horizon_min: int,
    model_id: str,
    origin_price: float,
    pred_price: float,
    pred_return_bps: float,
    pred_direction: str,
    pred_prob: float,
    q10_bps: float | None = None,
    q90_bps: float | None = None,
    ai_used: bool = False,
    ai_model_id: str = "",
    payload: Mapping[str, Any] | None = None,
) -> None:
    origin_ep = _validate_epoch(origin_epoch, "origin_epoch")
    if not is_valid_horizon(horizon_min):
        raise ValueError(f"Unsupported horizon_min: {horizon_min!r}")
    if not is_valid_price("ABSHODEH", origin_price) or not is_valid_price("ABSHODEH", pred_price):
        raise ValueError(f"Invalid master origin/pred price: {origin_price!r}, {pred_price!r}")
    if not is_valid_return_bps(pred_return_bps):
        raise ValueError(f"Invalid master pred_return_bps: {pred_return_bps!r}")
    q10_v, q90_v = _validate_quantiles(q10_bps, q90_bps)
    direction = _validate_direction(pred_direction)
    prob = _validate_prob(pred_prob)
    clk = tehran_clock_fields(origin_ep)
    target_epoch = origin_ep + int(horizon_min) * 60
    con.execute(
        """
        INSERT INTO master_signals_ledger (
            origin_epoch, target_epoch, horizon_min, model_id, engine_version,
            tehran_hour, jalali_weekday, origin_price, pred_price,
            pred_return_bps, pred_direction, pred_prob, q10_bps, q90_bps,
            ai_used, ai_model_id, payload_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(origin_epoch, horizon_min, model_id) DO UPDATE SET
            target_epoch = excluded.target_epoch,
            engine_version = excluded.engine_version,
            tehran_hour = excluded.tehran_hour,
            jalali_weekday = excluded.jalali_weekday,
            origin_price = excluded.origin_price,
            pred_price = excluded.pred_price,
            pred_return_bps = excluded.pred_return_bps,
            pred_direction = excluded.pred_direction,
            pred_prob = excluded.pred_prob,
            q10_bps = excluded.q10_bps,
            q90_bps = excluded.q90_bps,
            ai_used = excluded.ai_used,
            ai_model_id = excluded.ai_model_id,
            payload_json = excluded.payload_json
        WHERE outcome_status = 'PENDING'
        """,
        (
            origin_ep,
            target_epoch,
            int(horizon_min),
            str(model_id),
            ENGINE_VERSION,
            int(clk["tehran_hour"]),
            int(clk["jalali_weekday"]),
            float(origin_price),
            float(pred_price),
            float(pred_return_bps),
            direction,
            prob,
            q10_v,
            q90_v,
            1 if ai_used else 0,
            str(ai_model_id),
            _json_dumps(payload),
        ),
    )


def log_desk_audit(
    con: sqlite3.Connection,
    *,
    desk_key: str,
    level: str,
    event_code: str,
    message: str,
    ts_epoch: int | None = None,
    payload: Mapping[str, Any] | None = None,
) -> None:
    dk = _validate_desk_key(desk_key)
    ts = _validate_epoch(ts_epoch if ts_epoch is not None else int(time.time()), "ts_epoch")
    clk = tehran_clock_fields(ts)
    con.execute(
        """
        INSERT INTO desk_audit_log (
            ts_epoch, desk_key, engine_version, tehran_hour, jalali_weekday,
            level, event_code, message, payload_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            ts,
            dk,
            ENGINE_VERSION,
            int(clk["tehran_hour"]),
            int(clk["jalali_weekday"]),
            str(level).upper(),
            str(event_code),
            str(message),
            _json_dumps(payload),
        ),
    )


def log_master_audit(
    con: sqlite3.Connection,
    *,
    level: str,
    event_code: str,
    message: str,
    ts_epoch: int | None = None,
    payload: Mapping[str, Any] | None = None,
) -> None:
    ts = _validate_epoch(ts_epoch if ts_epoch is not None else int(time.time()), "ts_epoch")
    clk = tehran_clock_fields(ts)
    con.execute(
        """
        INSERT INTO master_audit_log (
            ts_epoch, engine_version, tehran_hour, jalali_weekday,
            level, event_code, message, payload_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            ts,
            ENGINE_VERSION,
            int(clk["tehran_hour"]),
            int(clk["jalali_weekday"]),
            str(level).upper(),
            str(event_code),
            str(message),
            _json_dumps(payload),
        ),
    )


def prune_audit_log(
    con: sqlite3.Connection,
    table: str,
    *,
    now_epoch: int | None = None,
    retention_days: int = AUDIT_LOG_RETENTION_DAYS,
) -> int:
    """Prune audit rows older than ``retention_days`` (default 30 days)."""
    if table not in {"desk_audit_log", "master_audit_log"}:
        raise ValueError(f"Unsupported audit table: {table!r}")
    now_ts = int(now_epoch if now_epoch is not None else time.time())
    cutoff = now_ts - max(1, int(retention_days)) * 86_400
    cur = con.execute(f"DELETE FROM {table} WHERE ts_epoch < ?", (cutoff,))
    return int(cur.rowcount or 0)


def _price_asset_for_series(series_code: str) -> str:
    sc = str(series_code).upper()
    if "HERAT" in sc:
        return "HERAT"
    if "USDT" in sc:
        return "USDT_IRT"
    if "XAU" in sc or "PAXG" in sc:
        return "XAU"
    return "ABSHODEH"


def _compute_settlement_scores(
    *,
    pred_ret: float,
    pred_dir: str,
    actual_ret_bps: float,
    q10: Any,
    q90: Any,
    flat_threshold_bps: float,
) -> tuple[float, int | None, int | None]:
    abs_err = abs(actual_ret_bps - pred_ret)
    if abs(actual_ret_bps) < flat_threshold_bps:
        actual_dir = "FLAT"
    else:
        actual_dir = "UP" if actual_ret_bps > 0.0 else "DOWN"
    if pred_dir in {"UP", "DOWN"}:
        dir_hit: int | None = 1 if (
            (pred_dir == "UP" and actual_ret_bps > 0.0)
            or (pred_dir == "DOWN" and actual_ret_bps < 0.0)
        ) else 0
    elif pred_dir == "FLAT":
        dir_hit = 1 if actual_dir == "FLAT" else 0
    else:
        dir_hit = None
    if q10 is not None and q90 is not None:
        inside_band: int | None = 1 if float(q10) <= actual_ret_bps <= float(q90) else 0
    else:
        inside_band = None
    return abs_err, dir_hit, inside_band


def _resolve_flat_bps(
    horizon_min: int,
    flat_threshold_bps: float | Mapping[int, float] | None,
) -> float:
    if flat_threshold_bps is None:
        return float(HORIZON_FLAT_BPS.get(int(horizon_min), 2.0))
    if isinstance(flat_threshold_bps, Mapping):
        return float(flat_threshold_bps.get(int(horizon_min), HORIZON_FLAT_BPS.get(int(horizon_min), 2.0)))
    return float(flat_threshold_bps)


def settle_ledger_rows(
    con: sqlite3.Connection,
    *,
    table: str,
    ohlcv_con: sqlite3.Connection,
    series_code: str,
    as_of_epoch: int,
    max_target_lag_sec: int = 600,
    flat_threshold_bps: float | Mapping[int, float] | None = None,
    is_bubble_series: bool = False,
) -> dict[str, int]:
    """Settle PENDING rows in-place using strictly closed 1m bars & signed post-target lag.

    Rules (V4.0.3 anti-bug-loop):
    - ``bar_epoch`` in ``minute_bars`` is bar-OPEN, so ``bar_close = bar_epoch + 60``.
    - Match the earliest closed bar satisfying
      ``target_ep <= bar_close <= min(as_of_epoch, target_ep + max_target_lag_sec)``.
    - Only mark ``NO_TARGET_BAR`` once the DB watermark ``db_closed_horizon`` AND
      ``as_of_epoch`` have both passed ``target_ep + max_target_lag_sec``.
    """
    if table not in {"pod_signals_ledger", "desk_head_ledger", "master_signals_ledger"}:
        raise ValueError(f"Unsupported ledger table: {table!r}")

    val_col = "origin_price" if table == "master_signals_ledger" else "origin_value"
    actual_col = "actual_price" if table == "master_signals_ledger" else "actual_value"
    asset_key = _price_asset_for_series(series_code)
    as_of_i = int(as_of_epoch)
    lag_i = max(60, int(max_target_lag_sec))

    mx_row = ohlcv_con.execute(
        "SELECT MAX(bar_epoch) FROM minute_bars WHERE series_code = ?", (series_code,)
    ).fetchone()
    db_closed_horizon = (int(mx_row[0]) + 60) if (mx_row is not None and mx_row[0] is not None) else 0

    rows = con.execute(
        f"""
        SELECT id, origin_epoch, target_epoch, horizon_min, {val_col} AS origin_val,
               pred_return_bps, pred_direction, q10_bps, q90_bps
        FROM {table}
        WHERE outcome_status = 'PENDING'
          AND target_epoch <= ?
        ORDER BY target_epoch ASC
        """,
        (as_of_i,),
    ).fetchall()

    settled = 0
    missing = 0
    waiting = 0
    for row in rows:
        origin_ep = int(row["origin_epoch"])
        target_ep = int(row["target_epoch"])
        horizon_i = int(row["horizon_min"])
        row_flat_bps = _resolve_flat_bps(horizon_i, flat_threshold_bps)
        origin_val = row["origin_val"]

        # Origin closed-bar lookup if origin_val missing (bar_close <= origin_ep, max_age=900s)
        if origin_val is None:
            obar = ohlcv_con.execute(
                """
                SELECT close FROM minute_bars
                WHERE series_code = ? AND bar_epoch <= ? AND bar_epoch >= ?
                ORDER BY bar_epoch DESC LIMIT 1
                """,
                (series_code, origin_ep - 60, origin_ep - 960),
            ).fetchone()
            origin_val = float(obar[0]) if obar is not None else None

        # Signed post-target closed-bar lookup: target_ep <= (bar_epoch + 60) <= min(as_of, target_ep + lag)
        upper_open = min(as_of_i - 60, target_ep + lag_i - 60)
        cand_bars = ohlcv_con.execute(
            """
            SELECT bar_epoch, close FROM minute_bars
            WHERE series_code = ? AND bar_epoch >= ? AND bar_epoch <= ?
            ORDER BY bar_epoch ASC
            """,
            (series_code, target_ep - 60, upper_open),
        ).fetchall()

        if origin_val is None or not cand_bars:
            from .clock_calendar import is_desk_target_open
            desk_cal_key = (
                "XAU" if series_code == "XAUUSD"
                else ("HERAT" if series_code.startswith("HERAT") else "ABSHODEH")
            )
            # If the target market is closed across the ENTIRE [target_ep, target_ep + lag_i]
            # window, classify explicitly as CLOSED_TARGET instead of stalling overnight/weekend!
            if (
                not cand_bars
                and as_of_i >= (target_ep + lag_i)
                and (not is_desk_target_open(desk_cal_key, target_ep))
                and (not is_desk_target_open(desk_cal_key, target_ep + lag_i))
            ):
                con.execute(
                    f"""
                    UPDATE {table}
                    SET outcome_status = 'CLOSED_TARGET', settled_epoch = ?
                    WHERE id = ? AND outcome_status = 'PENDING'
                    """,
                    (as_of_i, int(row["id"])),
                )
                missing += 1
            elif db_closed_horizon >= (target_ep + lag_i) and as_of_i >= (target_ep + lag_i):
                con.execute(
                    f"""
                    UPDATE {table}
                    SET outcome_status = 'NO_TARGET_BAR', settled_epoch = ?
                    WHERE id = ? AND outcome_status = 'PENDING'
                    """,
                    (as_of_i, int(row["id"])),
                )
                missing += 1
            else:
                waiting += 1
            continue

        origin_f = float(origin_val)
        origin_ok = is_valid_bubble_bps(origin_f) if is_bubble_series else is_valid_price(asset_key, origin_f)
        if not origin_ok:
            con.execute(
                f"UPDATE {table} SET outcome_status = 'INVALID_PRICE', settled_epoch = ? WHERE id = ? AND outcome_status = 'PENDING'",
                (as_of_i, int(row["id"])),
            )
            missing += 1
            continue

        tbar = None
        actual_val = 0.0
        actual_ret_bps = 0.0
        for cb in cand_bars:
            av = float(cb[1])
            if is_bubble_series:
                if not is_valid_bubble_bps(av):
                    continue
                ar = av - origin_f
            else:
                if not is_valid_price(asset_key, av):
                    continue
                ar = math.log(av / origin_f) * 10_000.0
            if not is_valid_return_bps(ar):
                continue
            tbar = cb
            actual_val = av
            actual_ret_bps = ar
            break

        if tbar is None:
            # All bars seen so far were invalid/typo: wait if lag window still open, else mark INVALID_PRICE
            if db_closed_horizon >= (target_ep + lag_i) and as_of_i >= (target_ep + lag_i):
                con.execute(
                    f"UPDATE {table} SET outcome_status = 'INVALID_PRICE', settled_epoch = ? WHERE id = ? AND outcome_status = 'PENDING'",
                    (as_of_i, int(row["id"])),
                )
                missing += 1
            else:
                waiting += 1
            continue

        # Intra-horizon path extrema over strictly post-origin bars in [origin_ep, settled tbar]
        tbar_open = int(tbar[0])
        ext = ohlcv_con.execute(
            """
            SELECT MAX(high), MIN(low) FROM minute_bars
            WHERE series_code = ? AND bar_epoch >= ? AND bar_epoch <= ?
            """,
            (series_code, origin_ep, tbar_open),
        ).fetchone()
        path_max_bps: float | None = None
        path_min_bps: float | None = None
        if ext is not None and ext[0] is not None and ext[1] is not None:
            hi_f = float(ext[0])
            lo_f = float(ext[1])
            if is_bubble_series and is_valid_bubble_bps(hi_f) and is_valid_bubble_bps(lo_f):
                path_max_bps = max(actual_ret_bps, hi_f - origin_f)
                path_min_bps = min(actual_ret_bps, lo_f - origin_f)
            elif not is_bubble_series and is_valid_price(asset_key, hi_f) and is_valid_price(asset_key, lo_f):
                path_max_bps = max(actual_ret_bps, math.log(hi_f / origin_f) * 10_000.0)
                path_min_bps = min(actual_ret_bps, math.log(lo_f / origin_f) * 10_000.0)

        abs_err, dir_hit, inside_band = _compute_settlement_scores(
            pred_ret=float(row["pred_return_bps"]),
            pred_dir=str(row["pred_direction"]).upper(),
            actual_ret_bps=actual_ret_bps,
            q10=row["q10_bps"],
            q90=row["q90_bps"],
            flat_threshold_bps=row_flat_bps,
        )
        con.execute(
            f"""
            UPDATE {table}
            SET {val_col} = COALESCE({val_col}, ?),
                {actual_col} = ?,
                actual_return_bps = ?,
                abs_error_bps = ?,
                direction_hit = ?,
                inside_band = ?,
                path_max_bps = ?,
                path_min_bps = ?,
                outcome_status = 'SETTLED',
                settled_epoch = ?
            WHERE id = ? AND outcome_status = 'PENDING'
            """,
            (
                origin_f,
                actual_val,
                actual_ret_bps,
                abs_err,
                dir_hit,
                inside_band,
                path_max_bps,
                path_min_bps,
                as_of_i,
                int(row["id"]),
            ),
        )
        settled += 1

    return {"settled": settled, "missing": missing, "waiting": waiting, "checked": len(rows)}


def _lookup_closed_bar_at(
    ohlcv_con: sqlite3.Connection,
    series_code: str,
    ref_ep: int,
    *,
    max_age_sec: int = 900,
) -> tuple[int, float] | None:
    row = ohlcv_con.execute(
        """
        SELECT bar_epoch, close FROM minute_bars
        WHERE series_code = ? AND bar_epoch <= ? AND bar_epoch >= ?
        ORDER BY bar_epoch DESC LIMIT 1
        """,
        (series_code, int(ref_ep) - 60, int(ref_ep) - 60 - int(max_age_sec)),
    ).fetchone()
    if row is None:
        return None
    return int(row[0]) + 60, float(row[1])


def _resolve_bubble_at_epoch(
    ohlcv_con: sqlite3.Connection,
    ref_ep: int,
    *,
    use_log_bubble: bool = True,
) -> float | None:
    from .clock_calendar import tehran_day_epoch, to_tehran_dt

    ab = _lookup_closed_bar_at(ohlcv_con, "ABSHODEH_PAPER_TOMORROW", ref_ep, max_age_sec=900)
    if ab is None:
        return None
    hr = _lookup_closed_bar_at(ohlcv_con, "HERAT_PAPER_TOMORROW", ref_ep, max_age_sec=36 * 3_600)
    xau = _lookup_closed_bar_at(ohlcv_con, "XAUUSD", ref_ep, max_age_sec=5 * 86_400)
    usdt = _lookup_closed_bar_at(ohlcv_con, "USDT_IRT", ref_ep, max_age_sec=3_600)
    usdt_at_hr = None
    if hr is not None:
        uh = _lookup_closed_bar_at(ohlcv_con, "USDT_IRT", hr[0], max_age_sec=3_600)
        usdt_at_hr = uh[1] if uh is not None else None

    first_fri_hr_ep: int | None = None
    prev_hr_anchor: float | None = None
    usdt_at_prev_hr: float | None = None
    dt_teh = to_tehran_dt(int(ref_ep))
    if dt_teh.weekday() == 4:
        fri_noon = tehran_day_epoch(dt_teh.date(), 12, 0, 0)
        frow = ohlcv_con.execute(
            """
            SELECT bar_epoch FROM minute_bars
            WHERE series_code = 'HERAT_PAPER_TOMORROW'
              AND bar_epoch >= ? AND bar_epoch <= ?
            ORDER BY bar_epoch ASC LIMIT 1
            """,
            (fri_noon - 60, int(ref_ep) - 60),
        ).fetchone()
        if frow is not None:
            first_fri_hr_ep = int(frow[0]) + 60
            if 0 <= (int(ref_ep) - first_fri_hr_ep) < 300:
                fri_midnight = tehran_day_epoch(dt_teh.date(), 0, 0, 0)
                prow = _lookup_closed_bar_at(ohlcv_con, "HERAT_PAPER_TOMORROW", fri_midnight - 1, max_age_sec=36 * 3_600)
                if prow is not None:
                    prev_hr_anchor = prow[1]
                    up = _lookup_closed_bar_at(ohlcv_con, "USDT_IRT", prow[0], max_age_sec=3_600)
                    usdt_at_prev_hr = up[1] if up is not None else None

    res = compute_bubble_parity(
        origin_epoch=int(ref_ep),
        abshodeh_price=ab[1],
        herat_price=hr[1] if hr is not None else None,
        herat_epoch=hr[0] if hr is not None else None,
        xau_price=xau[1] if xau is not None else None,
        xau_epoch=xau[0] if xau is not None else None,
        usdt_now=usdt[1] if usdt is not None else None,
        usdt_epoch=usdt[0] if usdt is not None else None,
        usdt_at_last_herat=usdt_at_hr,
        frozen_xau_close=xau[1] if xau is not None else None,
        first_fri_herat_epoch=first_fri_hr_ep,
        prev_herat_anchor=prev_hr_anchor,
        usdt_at_prev_herat=usdt_at_prev_hr,
    )
    if not res.parity_valid:
        return None
    return res.log_bubble_bps if use_log_bubble else res.bubble_bps


def _last_open_close_before(state_fn: Any, ep: int, *, max_hours: int = 120) -> int:
    """Return close epoch (minute_open + 60) of the last open minute strictly before ``ep``."""
    base = (int(ep) // 60) * 60 - 60
    if bool(state_fn(base).is_open):
        return base + 60
    cur = base
    limit_ep = base - int(max_hours) * 3_600
    while cur >= limit_ep:
        cur -= 3_600
        if bool(state_fn(cur).is_open):
            # Walk forward minute-by-minute inside the found open hour to the exact closing minute
            lo = cur
            while lo + 60 <= base and bool(state_fn(lo + 60).is_open):
                lo += 60
            return lo + 60
    return 0


def _session_close_after(state_fn: Any, ep: int, *, max_hours: int = 24) -> int:
    """Return close boundary epoch of the active open session containing ``ep``."""
    cur = (int(ep) // 60) * 60
    if not bool(state_fn(cur).is_open):
        return cur
    limit_ep = cur + int(max_hours) * 3_600
    probe = cur
    while probe <= limit_ep and bool(state_fn(probe).is_open):
        probe += 3_600
    hi = min(probe, limit_ep)
    lo = max(cur, hi - 3_600)
    while lo + 60 <= hi and bool(state_fn(lo + 60).is_open):
        lo += 60
    return lo + 60


def settle_bubble_ledger_rows(
    con: sqlite3.Connection,
    *,
    table: str,
    ohlcv_con: sqlite3.Connection,
    as_of_epoch: int,
    max_target_lag_sec: int = 600,
    flat_threshold_bps: float | Mapping[int, float] | None = None,
    use_log_bubble: bool = True,
) -> dict[str, int]:
    """Synchronously settle Desk 3 (``ABSHODEH`` bubble) PENDING rows using 3-leg closed parity.

    Checks ALL required leg watermarks (both OPEN and CLOSED legs!) BEFORE settling each
    candidate epoch and BEFORE emitting ``NO_TARGET_BAR``:
    - Closed legs must have reached at least ``_last_open_close_before(ep) - 3600`` (never
      empty or stale mid-session Thursday).
    - Open sparse Herat near session close releases once the session has closed + 300s
      grace and Herat printed during that session (eliminates 10-15h overnight stalls).
    """
    from .clock_calendar import (
        abshodeh_market_state,
        herat_market_state,
        is_desk_target_open,
        is_minute_bar_open,
        xau_market_state,
    )

    if table not in {"pod_signals_ledger", "desk_head_ledger"}:
        raise ValueError(f"Unsupported bubble ledger table: {table!r}")
    as_of_i = int(as_of_epoch)
    lag_i = max(60, int(max_target_lag_sec))
    wm: dict[str, int] = {}
    for sc in ("ABSHODEH_PAPER_TOMORROW", "HERAT_PAPER_TOMORROW", "XAUUSD", "USDT_IRT"):
        r = ohlcv_con.execute("SELECT MAX(bar_epoch) FROM minute_bars WHERE series_code = ?", (sc,)).fetchone()
        wm[sc] = (int(r[0]) + 60) if (r is not None and r[0] is not None) else 0
    ab_closed_horizon = wm["ABSHODEH_PAPER_TOMORROW"]

    def _legs_ready_at(ep: int) -> bool:
        if wm["USDT_IRT"] < ep:
            return False
        bar_open = ep - 60
        # XAUUSD leg readiness (evaluate bar-OPEN ep-60 so exact closing-bell bar stays OPEN + 900s grace!)
        if is_minute_bar_open(xau_market_state, bar_open):
            if wm["XAUUSD"] < ep:
                xau_close = _session_close_after(xau_market_state, bar_open)
                if not (as_of_i >= xau_close + 900 and wm["XAUUSD"] >= ep - 3_600):
                    return False
        else:
            last_xau_close = _last_open_close_before(xau_market_state, ep)
            if wm["XAUUSD"] <= 0 or (
                last_xau_close > 0
                and (as_of_i < last_xau_close + 900 or wm["XAUUSD"] < last_xau_close - 3_600)
            ):
                return False
        # HERAT leg readiness (bar-OPEN ep-60 fixes 22:00 premature settlement on stale Herat!)
        if is_minute_bar_open(herat_market_state, bar_open):
            if wm["HERAT_PAPER_TOMORROW"] < ep:
                hr_close = _session_close_after(herat_market_state, bar_open)
                if not (as_of_i >= hr_close + 900 and wm["HERAT_PAPER_TOMORROW"] >= ep - 3_600):
                    return False
        else:
            last_hr_close = _last_open_close_before(herat_market_state, ep)
            if wm["HERAT_PAPER_TOMORROW"] <= 0 or (
                last_hr_close > 0
                and (as_of_i < last_hr_close + 900 or wm["HERAT_PAPER_TOMORROW"] < last_hr_close - 3_600)
            ):
                return False
        return True

    rows = con.execute(
        f"""
        SELECT id, origin_epoch, target_epoch, horizon_min, origin_value,
               pred_return_bps, pred_direction, q10_bps, q90_bps
        FROM {table}
        WHERE outcome_status = 'PENDING'
          AND target_epoch <= ?
        ORDER BY target_epoch ASC
        """,
        (as_of_i,),
    ).fetchall()

    settled = 0
    missing = 0
    waiting = 0
    for row in rows:
        origin_ep = int(row["origin_epoch"])
        target_ep = int(row["target_epoch"])
        row_flat_bps = _resolve_flat_bps(int(row["horizon_min"]), flat_threshold_bps)
        origin_val = row["origin_value"]
        if origin_val is None and not _legs_ready_at(origin_ep):
            waiting += 1
            continue
        origin_f = float(origin_val) if origin_val is not None else _resolve_bubble_at_epoch(
            ohlcv_con, origin_ep, use_log_bubble=use_log_bubble
        )

        # Scan ALL closed Abshodeh bars inside [target_ep, min(as_of, target_ep + lag_i)]
        upper_open = min(as_of_i - 60, target_ep + lag_i - 60)
        cand_bars = ohlcv_con.execute(
            """
            SELECT bar_epoch FROM minute_bars
            WHERE series_code = 'ABSHODEH_PAPER_TOMORROW'
              AND bar_epoch >= ? AND bar_epoch <= ?
            ORDER BY bar_epoch ASC
            """,
            (target_ep - 60, upper_open),
        ).fetchall()
        actual_val: float | None = None
        settled_close_ep: int | None = None
        blocked_on_async_leg = False
        for cb in cand_bars:
            c_ep = int(cb[0]) + 60
            # Do NOT settle synchronously against a stale leg that has simply not arrived yet!
            if not _legs_ready_at(c_ep):
                blocked_on_async_leg = True
                break
            av = _resolve_bubble_at_epoch(ohlcv_con, c_ep, use_log_bubble=use_log_bubble)
            if av is not None:
                actual_val = av
                settled_close_ep = c_ep
                break

        if blocked_on_async_leg:
            waiting += 1
            continue

        if origin_f is None or actual_val is None or settled_close_ep is None:
            # Closed-market targets classify cleanly as CLOSED_TARGET instead of stalling overnight!
            if (
                not cand_bars
                and as_of_i >= (target_ep + lag_i)
                and (not is_desk_target_open("ABSHODEH", target_ep))
                and (not is_desk_target_open("ABSHODEH", target_ep + lag_i))
            ):
                con.execute(
                    f"UPDATE {table} SET outcome_status = 'CLOSED_TARGET', settled_epoch = ? WHERE id = ? AND outcome_status = 'PENDING'",
                    (as_of_i, int(row["id"])),
                )
                missing += 1
                continue
            # Verify ALL legs (at both target_ep AND target_ep + lag_i) have caught up before killing row
            all_legs_caught_up = (
                (ab_closed_horizon >= (target_ep + lag_i))
                and (as_of_i >= (target_ep + lag_i))
                and _legs_ready_at(target_ep)
                and _legs_ready_at(target_ep + lag_i)
            )
            if all_legs_caught_up:
                con.execute(
                    f"UPDATE {table} SET outcome_status = 'NO_TARGET_BAR', settled_epoch = ? WHERE id = ? AND outcome_status = 'PENDING'",
                    (as_of_i, int(row["id"])),
                )
                missing += 1
            else:
                waiting += 1
            continue

        actual_ret_bps = float(actual_val) - float(origin_f)
        if not (is_valid_bubble_bps(origin_f) and is_valid_bubble_bps(actual_val) and is_valid_return_bps(actual_ret_bps)):
            con.execute(
                f"UPDATE {table} SET outcome_status = 'INVALID_PRICE', settled_epoch = ? WHERE id = ? AND outcome_status = 'PENDING'",
                (as_of_i, int(row["id"])),
            )
            missing += 1
            continue
        # Compute sampled bubble path extrema over [origin_ep, settled_close_ep]
        path_vals: list[float] = [actual_ret_bps]
        mid_rows = ohlcv_con.execute(
            """
            SELECT bar_epoch FROM minute_bars
            WHERE series_code = 'ABSHODEH_PAPER_TOMORROW'
              AND bar_epoch >= ? AND bar_epoch <= ? AND (bar_epoch % 300) = 0
            ORDER BY bar_epoch ASC
            """,
            (origin_ep, settled_close_ep - 60),
        ).fetchall()
        for mr in mid_rows:
            mv = _resolve_bubble_at_epoch(ohlcv_con, int(mr[0]) + 60, use_log_bubble=use_log_bubble)
            if mv is not None and is_valid_bubble_bps(mv):
                path_vals.append(float(mv) - float(origin_f))
        path_max_bps = max(path_vals)
        path_min_bps = min(path_vals)

        abs_err, dir_hit, inside_band = _compute_settlement_scores(
            pred_ret=float(row["pred_return_bps"]),
            pred_dir=str(row["pred_direction"]).upper(),
            actual_ret_bps=actual_ret_bps,
            q10=row["q10_bps"],
            q90=row["q90_bps"],
            flat_threshold_bps=row_flat_bps,
        )
        con.execute(
            f"""
            UPDATE {table}
            SET origin_value = COALESCE(origin_value, ?),
                actual_value = ?,
                actual_return_bps = ?,
                abs_error_bps = ?,
                direction_hit = ?,
                inside_band = ?,
                path_max_bps = ?,
                path_min_bps = ?,
                outcome_status = 'SETTLED',
                settled_epoch = ?
            WHERE id = ? AND outcome_status = 'PENDING'
            """,
            (
                origin_f,
                float(actual_val),
                actual_ret_bps,
                abs_err,
                dir_hit,
                inside_band,
                path_max_bps,
                path_min_bps,
                as_of_i,
                int(row["id"]),
            ),
        )
        settled += 1

    return {"settled": settled, "missing": missing, "waiting": waiting, "checked": len(rows)}
