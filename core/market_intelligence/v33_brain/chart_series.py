"""Pure-stdlib 4-Panel V3.3 Performance & Forecast chart series builder.

100% Python standard library plus the local stdlib-only ``v33_brain.contracts``
and ``v33_brain.clock_calendar`` modules.  Never imports numpy/pandas/torch/
lightgbm/scipy.  Every SQLite read is strictly read-only (``file:...?mode=ro``
with ``uri=True`` + ``PRAGMA query_only = ON``).

Panel 3 (``abshodeh_bubble``) is strictly pure bubble: only
``bubble_toman = abshodeh - parity`` and
``bubble_level_bps = 10000 * ln(abshodeh / parity)``.  The ~100M Toman
Abshodeh spot price is never selected from ``abshodeh_v33_desk.decision_grid``
and never appears on Panel 3.
"""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import sqlite3
import threading
from typing import Any

from .contracts import (
    DEFAULT_ABSHODEH_DESK_DB,
    DEFAULT_HERAT_DESK_DB,
    DEFAULT_MASTER_BRAIN_DB,
    DEFAULT_OHLCV_DB,
    DEFAULT_V33_LATEST_JSON,
    DEFAULT_XAU_DESK_DB,
    ENGINE_VERSION,
    HORIZONS_MINUTES,
    HORIZON_MINUTES,
    PARITY_FACTOR,
    TEHRAN_TZ,
)

try:  # pure-stdlib calendar helper; guarded so reading stays fail-open.
    from .clock_calendar import is_venue_open_at as _calendar_venue_open_at
except Exception:  # pragma: no cover - defensive fail-open import
    _calendar_venue_open_at = None  # type: ignore[assignment]

__all__ = ["build_v33_quad_charts_payload"]

SCHEMA_VERSION = "v33_quad_charts/v1"
VALID_HORIZONS = ("30m", "60m", "120m", "240m")
HORIZON_LABELS_FA: dict[int, str] = {
    30: "۳۰ دقیقه",
    60: "۱ ساعت",
    120: "۲ ساعت",
    240: "۴ ساعت",
}
OHLCV_SERIES_ABSHODEH = "ABSHODEH_PAPER_TOMORROW"
OHLCV_SERIES_HERAT = "HERAT_PAPER_TOMORROW"
OHLCV_SERIES_XAU = "XAUUSD"
OHLCV_STEP_SECONDS = 300
ALIGN_TOLERANCE_SECONDS = 300
WEEKEND_BAND_STEP_SECONDS = 900
WEEKEND_LABEL_FA = "تعطیل آخر هفته"
FORWARD_ZONE_SECONDS = 14400

MASTER_MODEL_M2 = "M2_Causal_Cov_Identity"
MASTER_MODEL_DIRECTIONAL = "MASTER_C4_C8_SELECTIVE"
HERAT_MODEL_PREFERRED = "HERAT_DESK_BRAIN_B0"
XAU_MODEL_PREFERRED = "XAU_DESK_BRAIN_B0"
XAU_MODEL_AI_LIVE = "XAU_DESK_COMBO_B"
ABSHODEH_MODEL_PREFERRED = "ABSHODEH_DESK_BRAIN_B0"
DESK_MODEL_FALLBACK = "B0_Pure_Numeric"


# ---------------------------------------------------------------------------
# Small numeric / time helpers
# ---------------------------------------------------------------------------


def _as_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    return numeric if math.isfinite(numeric) else None


def _as_epoch(value: Any) -> int | None:
    numeric = _as_float(value)
    if numeric is None or numeric <= 0:
        return None
    return int(numeric)


def _tehran_text(epoch: int | float) -> str:
    try:
        return datetime.fromtimestamp(float(epoch), TEHRAN_TZ).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
    except (OSError, OverflowError, ValueError):
        return ""


def _parse_iso_epoch(value: Any) -> int | None:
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
    try:
        return int(parsed.astimezone(timezone.utc).timestamp())
    except (OSError, OverflowError, ValueError):
        return None


def _clamp_horizon(value: Any) -> str:
    if isinstance(value, bool) or value is None:
        return "60m"
    if isinstance(value, (int, float)) and math.isfinite(float(value)):
        value = f"{int(value)}m"
    text = str(value).strip().lower()
    if text in HORIZON_MINUTES:
        return text
    if text.isdigit():
        candidate = f"{int(text)}m"
        if candidate in HORIZON_MINUTES:
            return candidate
    return "60m"


def _clamp_hours(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 48
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return 48
    if not math.isfinite(numeric):
        return 48
    hours = int(numeric)
    if hours < 6:
        return 6
    if hours > 168:
        return 168
    return hours


def _clamp_bubble_unit(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text in ("toman", "bps"):
        return text
    return "toman"


def _direction_code(value: Any) -> str:
    code = str(value or "").strip().upper()
    if code in ("UP", "DOWN"):
        return code
    return "ABSTAIN"


def _abstain_reason(direction: str, explicit: Any = None) -> str | None:
    if explicit is not None:
        text = str(explicit).strip()
        if text:
            return text
    if direction == "ABSTAIN":
        return "LOW_CONFIDENCE"
    return None


def _mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _h_label(h_min: int) -> str:
    return HORIZON_LABELS_FA.get(int(h_min), f"{int(h_min)} دقیقه")


def _horizon_entry(horizons: Any, h_min: int) -> dict[str, Any]:
    if not isinstance(horizons, Mapping):
        return {}
    for key in (f"{int(h_min)}m", str(int(h_min)), int(h_min)):
        entry = horizons.get(key)
        if isinstance(entry, Mapping):
            return dict(entry)
    return {}


# ---------------------------------------------------------------------------
# Strict read-only SQLite access + fail-open snapshot loading
# ---------------------------------------------------------------------------


def _open_ro(path: Path | str) -> sqlite3.Connection | None:
    try:
        resolved = Path(path)
        if not resolved.is_file():
            return None
        uri = resolved.resolve().as_uri() + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=1.0)
        connection.execute("PRAGMA query_only = ON")
        return connection
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return None


def _query(
    path: Path | str, sql: str, params: Sequence[Any] = ()
) -> list[tuple[Any, ...]]:
    connection: sqlite3.Connection | None = None
    try:
        connection = _open_ro(path)
        if connection is None:
            return []
        return [tuple(row) for row in connection.execute(sql, tuple(params)).fetchall()]
    except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError):
        return []
    finally:
        if connection is not None:
            try:
                connection.close()
            except sqlite3.Error:
                pass


def _table_max_epoch(
    path: Path | str,
    table: str,
    column: str,
    where: str = "",
    params: Sequence[Any] = (),
) -> int | None:
    sql = f"SELECT MAX({column}) FROM {table}"
    if where:
        sql += f" WHERE {where}"
    rows = _query(path, sql, params)
    if not rows or not rows[0]:
        return None
    return _as_epoch(rows[0][0])


def _load_snapshot_file(latest_json_path: Path | str) -> dict[str, Any]:
    try:
        raw = Path(latest_json_path).read_text(encoding="utf-8")
        parsed = json.loads(raw)
    except (OSError, ValueError, TypeError):
        return {}
    return dict(parsed) if isinstance(parsed, Mapping) else {}


def _snapshot_available(snapshot: Any) -> bool:
    return (
        isinstance(snapshot, Mapping)
        and bool(snapshot)
        and snapshot.get("available") is not False
    )


def _snapshot_origin(snapshot: Any) -> int | None:
    if not isinstance(snapshot, Mapping):
        return None
    origin = _as_epoch(snapshot.get("origin_epoch"))
    if origin is not None:
        return origin
    for key in ("origin_utc_iso", "generated_at_utc"):
        parsed = _parse_iso_epoch(snapshot.get(key))
        if parsed is not None:
            return parsed
    return None


def _snapshot_is_fresh(snapshot: Any) -> bool:
    if not _snapshot_available(snapshot):
        return False
    if "fresh" in snapshot:
        return bool(snapshot.get("fresh"))
    if "is_stale" in snapshot:
        return not bool(snapshot.get("is_stale"))
    generated_epoch = _parse_iso_epoch(snapshot.get("generated_at_utc"))
    if generated_epoch is not None:
        age = datetime.now(timezone.utc).timestamp() - generated_epoch
        return age <= 1800.0
    return True


def _snapshot_preferred(
    snapshot: Any, snap_origin: int | None, db_origin: int | None
) -> bool:
    if not _snapshot_available(snapshot) or snap_origin is None:
        return False
    if db_origin is None:
        return True
    if snap_origin < db_origin:
        return False
    return _snapshot_is_fresh(snapshot)


# ---------------------------------------------------------------------------
# Anchor + OHLCV + grid loading
# ---------------------------------------------------------------------------


def _resolve_anchor_epoch(
    *,
    snapshot: Mapping[str, Any],
    master_db_path: Path | str,
    herat_db_path: Path | str,
    xau_db_path: Path | str,
    abshodeh_db_path: Path | str,
    ohlcv_db_path: Path | str,
) -> int:
    candidates: list[int] = []
    snap_origin = _snapshot_origin(snapshot)
    if snap_origin is not None:
        candidates.append(snap_origin)
    db_sources = (
        (
            master_db_path,
            (
                ("master_decision_grid", "origin_epoch"),
                ("master_brain_signals", "origin_epoch"),
                ("master_directional_signals", "origin_epoch"),
            ),
        ),
        (
            herat_db_path,
            (
                ("decision_grid", "origin_epoch"),
                ("desk_brain_signals", "origin_epoch"),
            ),
        ),
        (
            xau_db_path,
            (
                ("decision_grid", "origin_epoch"),
                ("desk_brain_signals", "origin_epoch"),
            ),
        ),
        (
            abshodeh_db_path,
            (
                ("decision_grid", "origin_epoch"),
                ("desk_brain_signals", "origin_epoch"),
            ),
        ),
    )
    for db_path, tables in db_sources:
        for table, column in tables:
            epoch = _table_max_epoch(db_path, table, column)
            if epoch is not None:
                candidates.append(epoch)
    ohlcv_max = _table_max_epoch(
        ohlcv_db_path,
        "minute_bars",
        "bar_epoch",
        "series_code IN (?, ?, ?)",
        (OHLCV_SERIES_ABSHODEH, OHLCV_SERIES_HERAT, OHLCV_SERIES_XAU),
    )
    if ohlcv_max is not None:
        candidates.append(ohlcv_max)
    if candidates:
        return max(candidates)
    return int(datetime.now(timezone.utc).timestamp())


def _load_ohlcv_5m(
    ohlcv_db_path: Path | str,
    series_code: str,
    start_epoch: int,
    end_epoch: int,
    step_seconds: int = OHLCV_STEP_SECONDS,
) -> list[tuple[int, float]]:
    rows = _query(
        ohlcv_db_path,
        "SELECT bar_epoch, close FROM minute_bars "
        "WHERE series_code = ? AND bar_epoch BETWEEN ? AND ? "
        "ORDER BY bar_epoch ASC",
        (series_code, int(start_epoch), int(end_epoch)),
    )
    buckets: dict[int, tuple[int, float]] = {}
    for epoch_raw, close_raw in rows:
        epoch = _as_epoch(epoch_raw)
        close = _as_float(close_raw)
        if epoch is None or close is None or close <= 0:
            continue
        buckets[epoch // step_seconds] = (epoch, close)
    return [buckets[key] for key in sorted(buckets)]


def _load_simple_grid(
    db_path: Path | str,
    table: str,
    value_column: str,
    start_epoch: int,
    end_epoch: int,
) -> dict[int, float]:
    rows = _query(
        db_path,
        f"SELECT origin_epoch, {value_column} FROM {table} "
        "WHERE origin_epoch BETWEEN ? AND ? ORDER BY origin_epoch ASC",
        (int(start_epoch), int(end_epoch)),
    )
    out: dict[int, float] = {}
    for epoch_raw, value_raw in rows:
        epoch = _as_epoch(epoch_raw)
        value = _as_float(value_raw)
        if epoch is None or value is None:
            continue
        out[epoch] = value
    return out


def _merge_price_series(
    primary: Mapping[int, float],
    supplement: Sequence[tuple[int, float]],
) -> list[tuple[int, float]]:
    merged: dict[int, float] = {
        int(epoch): float(value)
        for epoch, value in supplement
        if value is not None
    }
    for epoch, value in primary.items():
        if value is not None:
            merged[int(epoch)] = float(value)
    return [(epoch, merged[epoch]) for epoch in sorted(merged)]


def _price_points(series: Sequence[tuple[int, float]]) -> list[dict[str, Any]]:
    return [
        {"t": int(epoch), "v": float(value), "tehran": _tehran_text(epoch)}
        for epoch, value in series
        if value is not None
    ]


# ---------------------------------------------------------------------------
# Pure-bubble helpers (Panel 4)
# ---------------------------------------------------------------------------


def _bubble_bps_from_toman(
    parity: float | None,
    bubble_toman: float | None,
    fallback_bps: float | None = None,
) -> float | None:
    if (
        bubble_toman is not None
        and parity is not None
        and parity > 0
        and parity + bubble_toman > 0
    ):
        return 10000.0 * math.log((parity + bubble_toman) / parity)
    return fallback_bps


def _load_bubble_grid(
    db_path: Path | str, start_epoch: int, end_epoch: int
) -> dict[int, dict[str, float | None]]:
    # Deliberately NEVER selects ``spot_price_toman``: Panel 4 is pure bubble.
    rows = _query(
        db_path,
        "SELECT origin_epoch, parity_toman, bubble_toman, bubble_level_bps "
        "FROM decision_grid WHERE origin_epoch BETWEEN ? AND ? "
        "ORDER BY origin_epoch ASC",
        (int(start_epoch), int(end_epoch)),
    )
    out: dict[int, dict[str, float | None]] = {}
    for epoch_raw, parity_raw, bubble_toman_raw, bubble_bps_raw in rows:
        epoch = _as_epoch(epoch_raw)
        parity = _as_float(parity_raw)
        bubble_toman = _as_float(bubble_toman_raw)
        bubble_bps = _as_float(bubble_bps_raw)
        if epoch is None or bubble_toman is None:
            continue
        if bubble_bps is None:
            bubble_bps = _bubble_bps_from_toman(parity, bubble_toman)
        if bubble_bps is None:
            continue
        out[epoch] = {
            "parity_toman": parity,
            "bubble_toman": bubble_toman,
            "bubble_level_bps": bubble_bps,
        }
    return out


def _fetch_bubble_origin(
    db_path: Path | str, origin_epoch: int
) -> dict[str, float | None] | None:
    rows = _query(
        db_path,
        "SELECT parity_toman, bubble_toman, bubble_level_bps "
        "FROM decision_grid WHERE origin_epoch = ? LIMIT 1",
        (int(origin_epoch),),
    )
    if not rows:
        return None
    parity_raw, bubble_toman_raw, bubble_bps_raw = rows[0]
    parity = _as_float(parity_raw)
    bubble_toman = _as_float(bubble_toman_raw)
    bubble_bps = _as_float(bubble_bps_raw)
    if bubble_toman is None:
        return None
    if bubble_bps is None:
        bubble_bps = _bubble_bps_from_toman(parity, bubble_toman)
    if bubble_bps is None:
        return None
    return {
        "parity_toman": parity,
        "bubble_toman": bubble_toman,
        "bubble_level_bps": bubble_bps,
    }


def _project_bubble(
    origin_row: Mapping[str, Any],
    pred_delta_toman: float | None,
    pred_delta_bps: float | None,
    q10_bps: float | None = None,
    q90_bps: float | None = None,
) -> dict[str, float | None]:
    parity = _as_float(origin_row.get("parity_toman"))
    origin_bubble_toman = _as_float(origin_row.get("bubble_toman"))
    origin_bubble_bps = _as_float(origin_row.get("bubble_level_bps"))
    empty: dict[str, float | None] = {
        "proj_toman": None,
        "proj_bps": None,
        "q10_toman": None,
        "q10_bps": None,
        "q90_toman": None,
        "q90_bps": None,
        "delta_toman": None,
        "delta_bps": None,
        "origin_bubble_toman": origin_bubble_toman,
        "origin_bubble_bps": origin_bubble_bps,
        "parity_toman": parity,
    }
    if origin_bubble_toman is None:
        return empty
    if origin_bubble_bps is None:
        origin_bubble_bps = _bubble_bps_from_toman(parity, origin_bubble_toman)
        empty["origin_bubble_bps"] = origin_bubble_bps
    base_price: float | None = None
    if parity is not None and parity > 0 and parity + origin_bubble_toman > 0:
        # parity + bubble_toman is algebraically the Abshodeh spot price; it is
        # only used internally to convert bps deltas into Toman bubble deltas.
        base_price = parity + origin_bubble_toman

    delta_toman = _as_float(pred_delta_toman)
    delta_bps = _as_float(pred_delta_bps)
    if delta_toman is None and delta_bps is not None and base_price is not None:
        delta_toman = base_price * math.expm1(delta_bps / 10000.0)
    if delta_bps is None and delta_toman is not None and base_price is not None:
        new_price = base_price + delta_toman
        if new_price > 0:
            delta_bps = 10000.0 * math.log(new_price / base_price)

    proj_toman = origin_bubble_toman + delta_toman if delta_toman is not None else None
    fallback_bps = (
        origin_bubble_bps + delta_bps
        if origin_bubble_bps is not None and delta_bps is not None
        else None
    )
    proj_bps = _bubble_bps_from_toman(parity, proj_toman, fallback_bps=fallback_bps)

    def _bound(bps_value: float | None) -> tuple[float | None, float | None]:
        bps = _as_float(bps_value)
        if bps is None:
            return None, None
        if base_price is not None:
            toman = origin_bubble_toman + base_price * math.expm1(bps / 10000.0)
            level_bps = _bubble_bps_from_toman(
                parity,
                toman,
                fallback_bps=(
                    (origin_bubble_bps + bps)
                    if origin_bubble_bps is not None
                    else None
                ),
            )
            return toman, level_bps
        level_bps = (
            origin_bubble_bps + bps if origin_bubble_bps is not None else None
        )
        return None, level_bps

    q10_toman, q10_level = _bound(q10_bps)
    q90_toman, q90_level = _bound(q90_bps)
    return {
        "proj_toman": proj_toman,
        "proj_bps": proj_bps,
        "q10_toman": q10_toman,
        "q10_bps": q10_level,
        "q90_toman": q90_toman,
        "q90_bps": q90_level,
        "delta_toman": delta_toman,
        "delta_bps": delta_bps,
        "origin_bubble_toman": origin_bubble_toman,
        "origin_bubble_bps": origin_bubble_bps,
        "parity_toman": parity,
    }


def _nearest_value(
    epochs: Sequence[int],
    values: Sequence[float],
    target_epoch: int,
    tolerance: int,
) -> float | None:
    if not epochs:
        return None
    index = bisect_left(epochs, target_epoch)
    best: tuple[int, float] | None = None
    for candidate in (index - 1, index):
        if 0 <= candidate < len(epochs):
            distance = abs(epochs[candidate] - target_epoch)
            if distance <= tolerance and (best is None or distance < best[0]):
                best = (distance, values[candidate])
    return None if best is None else best[1]


def _load_bubble_ohlcv_supplement(
    ohlcv_db_path: Path | str,
    start_epoch: int,
    end_epoch: int,
    tolerance: int = ALIGN_TOLERANCE_SECONDS,
) -> dict[int, dict[str, float]]:
    absh_bars = _load_ohlcv_5m(
        ohlcv_db_path, OHLCV_SERIES_ABSHODEH, start_epoch, end_epoch
    )
    herat_bars = _load_ohlcv_5m(
        ohlcv_db_path, OHLCV_SERIES_HERAT, start_epoch, end_epoch
    )
    xau_bars = _load_ohlcv_5m(
        ohlcv_db_path, OHLCV_SERIES_XAU, start_epoch, end_epoch
    )
    if not absh_bars or not herat_bars or not xau_bars:
        return {}
    herat_epochs = [epoch for epoch, _ in herat_bars]
    herat_values = [value for _, value in herat_bars]
    xau_epochs = [epoch for epoch, _ in xau_bars]
    xau_values = [value for _, value in xau_bars]
    out: dict[int, dict[str, float]] = {}
    for epoch, absh_close in absh_bars:
        herat_close = _nearest_value(herat_epochs, herat_values, epoch, tolerance)
        xau_close = _nearest_value(xau_epochs, xau_values, epoch, tolerance)
        if herat_close is None or xau_close is None:
            continue
        parity = herat_close * xau_close * PARITY_FACTOR
        if parity <= 0 or absh_close <= 0:
            continue
        bubble_toman = absh_close - parity
        bubble_bps = 10000.0 * math.log(absh_close / parity)
        out[epoch] = {"v_toman": bubble_toman, "v_bps": bubble_bps}
    return out


# ---------------------------------------------------------------------------
# XAU weekend shading bands
# ---------------------------------------------------------------------------


def _xau_market_open(epoch: int) -> bool:
    if _calendar_venue_open_at is not None:
        try:
            return bool(_calendar_venue_open_at("GLOBAL_XAU", int(epoch)))
        except Exception:
            pass
    moment = datetime.fromtimestamp(int(epoch), timezone.utc)
    weekday = moment.weekday()
    minute_of_day = moment.hour * 60 + moment.minute
    if weekday == 5:  # Saturday
        return False
    if weekday == 4 and minute_of_day >= 21 * 60:  # Friday after close
        return False
    if weekday == 6 and minute_of_day < 22 * 60:  # Sunday before reopen
        return False
    return True


def _weekend_band(start_epoch: int, end_epoch: int) -> dict[str, Any]:
    return {
        "start_epoch": int(start_epoch),
        "end_epoch": int(end_epoch),
        "start": int(start_epoch),
        "end": int(end_epoch),
        "label_fa": WEEKEND_LABEL_FA,
    }


def _xau_weekend_bands(start_epoch: int, end_epoch: int) -> list[dict[str, Any]]:
    if end_epoch <= start_epoch:
        return []
    samples = list(
        range(int(start_epoch), int(end_epoch) + 1, WEEKEND_BAND_STEP_SECONDS)
    )
    if not samples or samples[-1] != int(end_epoch):
        samples.append(int(end_epoch))
    bands: list[dict[str, Any]] = []
    in_band = False
    band_start = 0
    for moment in samples:
        closed = not _xau_market_open(moment)
        if closed and not in_band:
            in_band = True
            band_start = moment
        elif not closed and in_band:
            in_band = False
            if moment > band_start:
                bands.append(_weekend_band(band_start, moment))
    if in_band and int(end_epoch) > band_start:
        bands.append(_weekend_band(band_start, int(end_epoch)))
    return bands


# ---------------------------------------------------------------------------
# Forecast assembly helpers (snapshot-first with DB fallback)
# ---------------------------------------------------------------------------


def _choose_forecast(
    snapshot: Any,
    snap_entries: Mapping[int, dict[str, Any]],
    db_entries: Mapping[int, dict[str, Any]],
    snap_origin: int | None,
    db_origin: int | None,
) -> dict[int, dict[str, Any]]:
    snap_usable = bool(snap_entries) and _snapshot_available(snapshot)
    if snap_usable and _snapshot_preferred(snapshot, snap_origin, db_origin):
        chosen: dict[int, dict[str, Any]] = {}
        for h_min in HORIZONS_MINUTES:
            entry = snap_entries.get(h_min) or db_entries.get(h_min)
            if entry:
                chosen[h_min] = entry
        return chosen
    chosen = {
        h_min: db_entries[h_min]
        for h_min in HORIZONS_MINUTES
        if h_min in db_entries
    }
    if not chosen and snap_usable:
        return {
            h_min: snap_entries[h_min]
            for h_min in HORIZONS_MINUTES
            if h_min in snap_entries
        }
    if snap_usable and _snapshot_is_fresh(snapshot):
        for h_min in HORIZONS_MINUTES:
            if h_min not in chosen and h_min in snap_entries:
                chosen[h_min] = snap_entries[h_min]
    return chosen


def _forecast_list(entries: Mapping[int, dict[str, Any]]) -> list[dict[str, Any]]:
    ordered: list[dict[str, Any]] = []
    for h_min in HORIZONS_MINUTES:
        entry = entries.get(h_min)
        if entry:
            ordered.append(entry)
    return ordered


def _db_latest_origin(entries: Mapping[int, dict[str, Any]]) -> int | None:
    origins = [
        int(entry["origin_t"])
        for entry in entries.values()
        if entry.get("origin_t") is not None
    ]
    return max(origins) if origins else None


def _stats_summary(
    stats: Sequence[tuple[str, float | None, float | None, float | None]],
) -> dict[str, Any]:
    errs = [abs(item[2]) for item in stats if item[2] is not None]
    errs_bps = [abs(item[3]) for item in stats if item[3] is not None]
    hits = 0
    evals = 0
    for direction, actual_delta, _err, _err_bps in stats:
        if direction in ("UP", "DOWN") and actual_delta is not None:
            evals += 1
            if (direction == "UP" and actual_delta > 0) or (
                direction == "DOWN" and actual_delta < 0
            ):
                hits += 1
    return {
        "mae_unit": (sum(errs) / len(errs)) if errs else None,
        "mae_bps": (sum(errs_bps) / len(errs_bps)) if errs_bps else None,
        "dir_hit_rate": (hits / evals) if evals else None,
        "n_settled_window": len(stats),
    }


def _metrics_payload(
    actual_series: Sequence[Mapping[str, Any]],
    forecast_entry: Mapping[str, Any] | None,
    history: Sequence[Mapping[str, Any]],
    stats: Sequence[tuple[str, float | None, float | None, float | None]],
    *,
    is_weekend_closed: bool = False,
    fallback_latest_actual: float | None = None,
) -> dict[str, Any]:
    latest_actual = (
        actual_series[-1].get("v") if actual_series else fallback_latest_actual
    )
    entry = dict(forecast_entry) if isinstance(forecast_entry, Mapping) else {}
    latest_pred = entry.get("pred")
    latest_pred_bps = entry.get("pred_bps")
    latest_dir = entry.get("dir")
    latest_conf = entry.get("conf")
    if not entry and history:
        last = history[-1]
        latest_pred = last.get("pred")
        latest_pred_bps = last.get("pred_bps")
        latest_dir = last.get("dir")
        latest_conf = last.get("conf")
    summary = _stats_summary(stats)
    return {
        "latest_actual": latest_actual,
        "latest_pred": latest_pred,
        "latest_pred_bps": latest_pred_bps,
        "latest_dir": _direction_code(latest_dir) if latest_dir is not None else None,
        "latest_conf": latest_conf,
        "mae_unit": summary["mae_unit"],
        "mae_bps": summary["mae_bps"],
        "dir_hit_rate": summary["dir_hit_rate"],
        "n_settled_window": summary["n_settled_window"],
        "is_weekend_closed": bool(is_weekend_closed),
    }


def _master_forecast_entry(
    origin_t: int,
    horizon_min: int,
    pred: float | None,
    q10: float | None,
    q90: float | None,
    pred_bps: float | None,
    direction_raw: Any,
    confidence: Any,
    abstain_explicit: Any = None,
) -> dict[str, Any] | None:
    if pred is None:
        return None
    direction = _direction_code(direction_raw)
    return {
        "h_min": int(horizon_min),
        "h_label": _h_label(horizon_min),
        "origin_t": int(origin_t),
        "t": int(origin_t) + int(horizon_min) * 60,
        "pred": pred,
        "q10": q10,
        "q90": q90,
        "pred_bps": pred_bps,
        "dir": direction,
        "conf": _as_float(confidence),
        "abstain_reason": _abstain_reason(direction, abstain_explicit),
    }


def _master_forecast_db(
    master_db_path: Path | str, anchor_epoch: int
) -> dict[int, dict[str, Any]]:
    entries: dict[int, dict[str, Any]] = {}
    for h_min in HORIZONS_MINUTES:
        rows = _query(
            master_db_path,
            "SELECT origin_epoch, direction, pred_return_log_bps, "
            "pred_price_toman, p50_toman, p10_toman, p90_toman, confidence "
            "FROM master_brain_signals "
            "WHERE model_name = ? AND horizon_min = ? AND origin_epoch <= ? "
            "ORDER BY origin_epoch DESC LIMIT 1",
            (MASTER_MODEL_M2, h_min, int(anchor_epoch)),
        )
        if not rows:
            continue
        (
            origin_raw,
            direction_raw,
            pred_bps_raw,
            pred_price_raw,
            p50_raw,
            p10_raw,
            p90_raw,
            confidence_raw,
        ) = rows[0]
        origin_t = _as_epoch(origin_raw)
        if origin_t is None:
            continue
        pred = _as_float(pred_price_raw)
        if pred is None:
            pred = _as_float(p50_raw)
        directional = _query(
            master_db_path,
            "SELECT direction, confidence FROM master_directional_signals "
            "WHERE model_name = ? AND horizon_min = ? AND origin_epoch = ? LIMIT 1",
            (MASTER_MODEL_DIRECTIONAL, h_min, origin_t),
        )
        if directional:
            direction_raw = directional[0][0]
            confidence_raw = directional[0][1]
        entry = _master_forecast_entry(
            origin_t,
            h_min,
            pred,
            _as_float(p10_raw),
            _as_float(p90_raw),
            _as_float(pred_bps_raw),
            direction_raw,
            confidence_raw,
        )
        if entry:
            entries[h_min] = entry
    return entries


def _master_forecast_snapshot(
    snapshot: Any, anchor_epoch: int
) -> tuple[dict[int, dict[str, Any]], int | None]:
    if not _snapshot_available(snapshot):
        return {}, None
    horizons = _mapping(snapshot.get("master_horizons"))
    snap_origin = _snapshot_origin(snapshot) or int(anchor_epoch)
    entries: dict[int, dict[str, Any]] = {}
    for h_min in HORIZONS_MINUTES:
        raw_entry = _horizon_entry(horizons, h_min)
        if not raw_entry:
            continue
        entry_origin = _as_epoch(raw_entry.get("origin_epoch")) or snap_origin
        pred = _as_float(raw_entry.get("pred_price_toman"))
        if pred is None:
            pred = _as_float(raw_entry.get("p50_toman"))
        pred_bps = _as_float(raw_entry.get("pred_return_log_bps"))
        if pred_bps is None:
            pred_bps = _as_float(raw_entry.get("pred_log_bps"))
        c4_c8 = _mapping(raw_entry.get("c4_c8"))
        direction_raw = raw_entry.get("direction")
        if direction_raw is None:
            direction_raw = c4_c8.get("direction")
        confidence_raw = c4_c8.get("confidence")
        if confidence_raw is None:
            confidence_raw = raw_entry.get("confidence")
        abstain_explicit = raw_entry.get("abstain_reason")
        if abstain_explicit is None:
            abstain_explicit = c4_c8.get("abstain_reason")
        entry = _master_forecast_entry(
            entry_origin,
            h_min,
            pred,
            _as_float(raw_entry.get("p10_toman")),
            _as_float(raw_entry.get("p90_toman")),
            pred_bps,
            direction_raw,
            confidence_raw,
            abstain_explicit,
        )
        if entry:
            entries[h_min] = entry
    return entries, (snap_origin if entries else None)


def _desk_price_forecast_entry(
    origin_t: int,
    horizon_min: int,
    spot: float | None,
    pred_bps: float | None,
    pred_delta: float | None,
    q10_bps: float | None,
    q90_bps: float | None,
    direction_raw: Any,
    confidence: Any,
) -> dict[str, Any] | None:
    if spot is None:
        return None
    pred: float | None = None
    if pred_delta is not None:
        pred = spot + pred_delta
    elif pred_bps is not None:
        pred = spot * math.exp(pred_bps / 10000.0)
    if pred is None:
        return None
    q10 = (
        spot * math.exp(q10_bps / 10000.0) if q10_bps is not None else None
    )
    q90 = (
        spot * math.exp(q90_bps / 10000.0) if q90_bps is not None else None
    )
    direction = _direction_code(direction_raw)
    return {
        "h_min": int(horizon_min),
        "h_label": _h_label(horizon_min),
        "origin_t": int(origin_t),
        "t": int(origin_t) + int(horizon_min) * 60,
        "pred": pred,
        "q10": q10,
        "q90": q90,
        "pred_bps": pred_bps,
        "dir": direction,
        "conf": _as_float(confidence),
        "abstain_reason": _abstain_reason(direction),
    }


def _desk_forecast_db(
    db_path: Path | str,
    anchor_epoch: int,
    *,
    spot_column: str,
    delta_column: str,
    preferred_model: str,
    fallback_model: str = DESK_MODEL_FALLBACK,
    ai_live_model: str | None = None,
) -> dict[int, dict[str, Any]]:
    entries: dict[int, dict[str, Any]] = {}
    for h_min in HORIZONS_MINUTES:
        if ai_live_model:
            rows = _query(
                db_path,
                f"SELECT origin_epoch, {spot_column}, horizon_min, model_name, "
                f"direction, pred_return_bps, {delta_column}, q10_bps, q90_bps, "
                "confidence FROM desk_brain_signals "
                "WHERE model_name IN (?, ?, ?) AND horizon_min = ? "
                "AND origin_epoch <= ? "
                "ORDER BY origin_epoch DESC, "
                "CASE model_name WHEN ? THEN 0 WHEN ? THEN 1 ELSE 2 END LIMIT 6",
                (
                    ai_live_model,
                    preferred_model,
                    fallback_model,
                    h_min,
                    int(anchor_epoch),
                    ai_live_model,
                    preferred_model,
                ),
            )
        else:
            rows = _query(
                db_path,
                f"SELECT origin_epoch, {spot_column}, horizon_min, model_name, "
                f"direction, pred_return_bps, {delta_column}, q10_bps, q90_bps, "
                "confidence FROM desk_brain_signals "
                "WHERE model_name IN (?, ?) AND horizon_min = ? "
                "AND origin_epoch <= ? "
                "ORDER BY origin_epoch DESC, "
                "CASE model_name WHEN ? THEN 0 ELSE 1 END LIMIT 4",
                (
                    preferred_model,
                    fallback_model,
                    h_min,
                    int(anchor_epoch),
                    preferred_model,
                ),
            )
        if not rows:
            continue
        (
            origin_raw,
            spot_raw,
            _horizon_raw,
            _model_raw,
            direction_raw,
            pred_bps_raw,
            delta_raw,
            q10_raw,
            q90_raw,
            confidence_raw,
        ) = rows[0]
        origin_t = _as_epoch(origin_raw)
        if origin_t is None:
            continue
        entry = _desk_price_forecast_entry(
            origin_t,
            h_min,
            _as_float(spot_raw),
            _as_float(pred_bps_raw),
            _as_float(delta_raw),
            _as_float(q10_raw),
            _as_float(q90_raw),
            direction_raw,
            confidence_raw,
        )
        if entry:
            entries[h_min] = entry
    return entries


def _desk_forecast_snapshot(
    snapshot: Any,
    desk_key: str,
    anchor_epoch: int,
    *,
    spot_fallback: Any = None,
) -> tuple[dict[int, dict[str, Any]], int | None]:
    if not _snapshot_available(snapshot):
        return {}, None
    desks = _mapping(snapshot.get("desks"))
    desk = _mapping(desks.get(desk_key))
    if not desk:
        return {}, None
    head = _mapping(desk.get("desk_head"))
    verdict = _mapping(head.get("verdict"))
    if not verdict:
        verdict = _mapping(desk.get("verdict"))
    if not verdict:
        return {}, None
    snap_origin = _snapshot_origin(snapshot) or int(anchor_epoch)
    desk_spot = _as_float(desk.get("spot_price"))
    if desk_spot is None:
        desk_spot = _as_float(spot_fallback)
    entries: dict[int, dict[str, Any]] = {}
    for h_min in HORIZONS_MINUTES:
        raw_entry = _horizon_entry(verdict, h_min)
        if not raw_entry:
            continue
        entry_origin = _as_epoch(raw_entry.get("origin_epoch")) or snap_origin
        pred_bps = _as_float(raw_entry.get("pred_return_bps"))
        if pred_bps is None:
            pred_bps = _as_float(raw_entry.get("pred_bps"))
        pred_delta = _as_float(raw_entry.get("pred_delta"))
        if pred_delta is None:
            pred_delta = _as_float(raw_entry.get("pred_delta_toman"))
        if pred_delta is None:
            pred_delta = _as_float(raw_entry.get("pred_delta_usd"))
        entry = _desk_price_forecast_entry(
            entry_origin,
            h_min,
            desk_spot,
            pred_bps,
            pred_delta,
            _as_float(raw_entry.get("q10_bps")),
            _as_float(raw_entry.get("q90_bps")),
            raw_entry.get("direction"),
            raw_entry.get("confidence"),
        )
        if entry:
            entries[h_min] = entry
    return entries, (snap_origin if entries else None)


def _bubble_forecast_item(
    origin_t: int,
    horizon_min: int,
    projection: Mapping[str, Any],
    direction_raw: Any,
    confidence: Any,
    bubble_unit: str,
) -> dict[str, Any] | None:
    unit = "bps" if bubble_unit == "bps" else "toman"
    pred = projection.get("proj_bps") if unit == "bps" else projection.get("proj_toman")
    if pred is None:
        return None
    q10 = projection.get("q10_bps") if unit == "bps" else projection.get("q10_toman")
    q90 = projection.get("q90_bps") if unit == "bps" else projection.get("q90_toman")
    direction = _direction_code(direction_raw)
    return {
        "h_min": int(horizon_min),
        "h_label": _h_label(horizon_min),
        "origin_t": int(origin_t),
        "t": int(origin_t) + int(horizon_min) * 60,
        "pred": pred,
        "q10": q10,
        "q90": q90,
        "pred_bps": projection.get("delta_bps"),
        "dir": direction,
        "conf": _as_float(confidence),
        "abstain_reason": _abstain_reason(direction),
    }


def _bubble_forecast_db(
    abshodeh_db_path: Path | str,
    anchor_epoch: int,
    bubble_unit: str,
    bubble_grid: Mapping[int, Mapping[str, Any]],
    preferred_model: str = ABSHODEH_MODEL_PREFERRED,
    fallback_model: str = DESK_MODEL_FALLBACK,
) -> dict[int, dict[str, Any]]:
    entries: dict[int, dict[str, Any]] = {}
    for h_min in HORIZONS_MINUTES:
        # Deliberately NEVER selects ``spot_price_toman``.
        rows = _query(
            abshodeh_db_path,
            "SELECT origin_epoch, horizon_min, model_name, direction, "
            "pred_return_bps, pred_delta_toman, q10_bps, q90_bps, confidence "
            "FROM desk_brain_signals "
            "WHERE model_name IN (?, ?) AND horizon_min = ? "
            "AND origin_epoch <= ? "
            "ORDER BY origin_epoch DESC, "
            "CASE model_name WHEN ? THEN 0 ELSE 1 END LIMIT 4",
            (
                preferred_model,
                fallback_model,
                h_min,
                int(anchor_epoch),
                preferred_model,
            ),
        )
        if not rows:
            continue
        (
            origin_raw,
            _horizon_raw,
            _model_raw,
            direction_raw,
            pred_bps_raw,
            delta_raw,
            q10_raw,
            q90_raw,
            confidence_raw,
        ) = rows[0]
        origin_t = _as_epoch(origin_raw)
        if origin_t is None:
            continue
        origin_row = bubble_grid.get(origin_t)
        if origin_row is None:
            origin_row = _fetch_bubble_origin(abshodeh_db_path, origin_t)
        if origin_row is None:
            continue
        projection = _project_bubble(
            origin_row,
            _as_float(delta_raw),
            _as_float(pred_bps_raw),
            _as_float(q10_raw),
            _as_float(q90_raw),
        )
        entry = _bubble_forecast_item(
            origin_t,
            h_min,
            projection,
            direction_raw,
            confidence_raw,
            bubble_unit,
        )
        if entry:
            entries[h_min] = entry
    return entries


def _bubble_origin_from_snapshot(
    snapshot: Mapping[str, Any], origin_t: int
) -> dict[str, float | None] | None:
    snap_origin = _snapshot_origin(snapshot)
    if snap_origin is not None and int(snap_origin) != int(origin_t):
        return None
    bubble_toman = _as_float(snapshot.get("current_bubble_toman"))
    bubble_bps = _as_float(snapshot.get("current_bubble_bps"))
    parity = _as_float(snapshot.get("parity_toman"))
    if bubble_toman is None:
        return None
    if bubble_bps is None:
        bubble_bps = _bubble_bps_from_toman(parity, bubble_toman)
    if bubble_bps is None:
        return None
    return {
        "parity_toman": parity,
        "bubble_toman": bubble_toman,
        "bubble_level_bps": bubble_bps,
    }


def _bubble_forecast_snapshot(
    snapshot: Any,
    anchor_epoch: int,
    bubble_unit: str,
    bubble_grid: Mapping[int, Mapping[str, Any]],
    abshodeh_db_path: Path | str,
) -> tuple[dict[int, dict[str, Any]], int | None]:
    if not _snapshot_available(snapshot):
        return {}, None
    desks = _mapping(snapshot.get("desks"))
    desk = _mapping(desks.get("ABSHODEH"))
    if not desk:
        return {}, None
    head = _mapping(desk.get("desk_head"))
    verdict = _mapping(head.get("verdict"))
    if not verdict:
        verdict = _mapping(desk.get("verdict"))
    if not verdict:
        return {}, None
    snap_origin = _snapshot_origin(snapshot) or int(anchor_epoch)
    entries: dict[int, dict[str, Any]] = {}
    for h_min in HORIZONS_MINUTES:
        raw_entry = _horizon_entry(verdict, h_min)
        if not raw_entry:
            continue
        entry_origin = _as_epoch(raw_entry.get("origin_epoch")) or snap_origin
        origin_row = bubble_grid.get(entry_origin)
        if origin_row is None:
            origin_row = _fetch_bubble_origin(abshodeh_db_path, entry_origin)
        if origin_row is None:
            origin_row = _bubble_origin_from_snapshot(snapshot, entry_origin)
        if origin_row is None:
            continue
        pred_delta = _as_float(raw_entry.get("pred_delta"))
        if pred_delta is None:
            pred_delta = _as_float(raw_entry.get("pred_delta_toman"))
        pred_bps = _as_float(raw_entry.get("pred_return_bps"))
        if pred_bps is None:
            pred_bps = _as_float(raw_entry.get("pred_bps"))
        projection = _project_bubble(
            origin_row,
            pred_delta,
            pred_bps,
            _as_float(raw_entry.get("q10_bps")),
            _as_float(raw_entry.get("q90_bps")),
        )
        entry = _bubble_forecast_item(
            entry_origin,
            h_min,
            projection,
            raw_entry.get("direction"),
            raw_entry.get("confidence"),
            bubble_unit,
        )
        if entry:
            entries[h_min] = entry
    return entries, (snap_origin if entries else None)


# ---------------------------------------------------------------------------
# Panel builders
# ---------------------------------------------------------------------------


def _base_panel(
    key: str,
    title_fa: str,
    subtitle_fa: str,
    unit: str,
    *,
    is_pure_bubble: bool = False,
    zero_line: float | None = None,
    weekend_bands: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "key": key,
        "title_fa": title_fa,
        "subtitle_fa": subtitle_fa,
        "unit": unit,
        "is_pure_bubble": bool(is_pure_bubble),
        "zero_line": zero_line,
        "weekend_bands": list(weekend_bands or []),
        "actual_series": [],
        "predicted_history": [],
        "forward_forecast": [],
        "metrics": {},
    }


def _load_master_history_sources(
    master_db_path: Path | str,
    horizon_min: int,
    start_epoch: int,
    anchor_epoch: int,
) -> tuple[
    list[tuple[Any, ...]],
    dict[int, tuple[Any, Any]],
    dict[int, dict[str, float | None]],
]:
    signals = _query(
        master_db_path,
        "SELECT origin_epoch, spot_abshodeh_toman, horizon_min, direction, "
        "pred_return_log_bps, pred_price_toman, p50_toman, q10_log_bps, "
        "q90_log_bps, p10_toman, p90_toman, confidence "
        "FROM master_brain_signals "
        "WHERE model_name = ? AND horizon_min = ? "
        "AND origin_epoch BETWEEN ? AND ? ORDER BY origin_epoch ASC",
        (MASTER_MODEL_M2, horizon_min, start_epoch, anchor_epoch),
    )
    directional_rows = _query(
        master_db_path,
        "SELECT origin_epoch, direction, confidence "
        "FROM master_directional_signals "
        "WHERE model_name = ? AND horizon_min = ? "
        "AND origin_epoch BETWEEN ? AND ? ORDER BY origin_epoch ASC",
        (MASTER_MODEL_DIRECTIONAL, horizon_min, start_epoch, anchor_epoch),
    )
    directional_map: dict[int, tuple[Any, Any]] = {}
    for origin_raw, direction_raw, confidence_raw in directional_rows:
        origin = _as_epoch(origin_raw)
        if origin is not None and origin not in directional_map:
            directional_map[origin] = (direction_raw, confidence_raw)
    settled_rows = _query(
        master_db_path,
        "SELECT origin_epoch, target_price_toman, actual_price_log_bps, "
        "actual_price_delta_toman FROM master_settled_outcomes "
        "WHERE horizon_min = ? AND origin_epoch BETWEEN ? AND ? "
        "AND is_price_valid = 1",
        (horizon_min, start_epoch, anchor_epoch),
    )
    settled_map: dict[int, dict[str, float | None]] = {}
    for origin_raw, target_raw, bps_raw, delta_raw in settled_rows:
        origin = _as_epoch(origin_raw)
        if origin is not None and origin not in settled_map:
            settled_map[origin] = {
                "target": _as_float(target_raw),
                "bps": _as_float(bps_raw),
                "delta": _as_float(delta_raw),
            }
    return signals, directional_map, settled_map


def _build_master_panel(
    *,
    snapshot: Mapping[str, Any],
    master_db_path: Path | str,
    ohlcv_db_path: Path | str,
    horizon_min: int,
    start_epoch: int,
    anchor_epoch: int,
) -> dict[str, Any]:
    panel = _base_panel(
        "master_price",
        "نمودار کلی قیمت آب‌شده — مغز مرکزی V3.3 (پنل ۴)",
        "اسپات آب‌شده و پیش‌بینی ترکیبی M2 + گیت جهت‌دار C4/C8",
        "تومان",
    )
    grid_map = _load_simple_grid(
        master_db_path,
        "master_decision_grid",
        "spot_abshodeh_toman",
        start_epoch,
        anchor_epoch,
    )
    bars = _load_ohlcv_5m(
        ohlcv_db_path, OHLCV_SERIES_ABSHODEH, start_epoch, anchor_epoch
    )
    panel["actual_series"] = _price_points(_merge_price_series(grid_map, bars))
    signal_rows, directional_map, settled_map = _load_master_history_sources(
        master_db_path, horizon_min, start_epoch, anchor_epoch
    )

    history: list[dict[str, Any]] = []
    stats: list[tuple[str, float | None, float | None, float | None]] = []
    seen: set[int] = set()
    for row in signal_rows:
        origin = _as_epoch(row[0])
        if origin is None or origin in seen:
            continue
        seen.add(origin)
        spot = _as_float(row[1])
        pred_bps = _as_float(row[4])
        pred = _as_float(row[5])
        if pred is None:
            pred = _as_float(row[6])
        if pred is None:
            continue
        p10 = _as_float(row[9])
        p90 = _as_float(row[10])
        directional = directional_map.get(origin)
        direction = _direction_code(directional[0] if directional else row[3])
        conf = _as_float(directional[1]) if directional else _as_float(row[11])
        abstain = _abstain_reason(direction)
        target_t = origin + horizon_min * 60
        settle = settled_map.get(origin)
        is_settled = False
        actual: float | None = None
        actual_bps: float | None = None
        actual_delta: float | None = None
        if settle is not None and settle.get("target") is not None:
            actual = settle["target"]
            actual_bps = settle.get("bps")
            actual_delta = settle.get("delta")
            is_settled = True
        elif target_t <= anchor_epoch and grid_map.get(target_t) is not None:
            actual = grid_map[target_t]
            if spot is not None and spot > 0 and actual > 0:
                actual_bps = 10000.0 * math.log(actual / spot)
            if spot is not None:
                actual_delta = actual - spot
        err = actual - pred if actual is not None else None
        err_bps = (
            actual_bps - pred_bps
            if actual_bps is not None and pred_bps is not None
            else None
        )
        history.append(
            {
                "origin_t": int(origin),
                "t": int(target_t),
                "pred": pred,
                "q10": p10,
                "q90": p90,
                "pred_bps": pred_bps,
                "dir": direction,
                "conf": conf,
                "abstain_reason": abstain,
                "actual_at_target": actual,
                "err": err,
                "err_bps": err_bps,
                "is_settled": bool(is_settled),
            }
        )
        if is_settled:
            stats.append((direction, actual_delta, err, err_bps))
    history.sort(key=lambda item: (item["t"], item["origin_t"]))
    panel["predicted_history"] = history

    db_entries = _master_forecast_db(master_db_path, anchor_epoch)
    snap_entries, snap_origin = _master_forecast_snapshot(snapshot, anchor_epoch)
    chosen = _choose_forecast(
        snapshot,
        snap_entries,
        db_entries,
        snap_origin,
        _db_latest_origin(db_entries),
    )
    panel["forward_forecast"] = _forecast_list(chosen)
    selected_entry = chosen.get(horizon_min)
    if selected_entry is None and panel["forward_forecast"]:
        selected_entry = panel["forward_forecast"][0]
    panel["metrics"] = _metrics_payload(
        panel["actual_series"],
        selected_entry,
        history,
        stats,
        fallback_latest_actual=_as_float(snapshot.get("abshodeh_spot_toman")),
    )
    return panel


def _load_desk_history_sources(
    db_path: Path | str,
    horizon_min: int,
    start_epoch: int,
    anchor_epoch: int,
    *,
    spot_column: str,
    delta_column: str,
    settled_delta_column: str,
    preferred_model: str,
    fallback_model: str,
    settled_target_column: str,
    ai_live_model: str | None = None,
) -> tuple[list[tuple[Any, ...]], dict[int, dict[str, float | None]]]:
    if ai_live_model:
        signals = _query(
            db_path,
            f"SELECT origin_epoch, {spot_column}, horizon_min, model_name, "
            f"direction, pred_return_bps, {delta_column}, q10_bps, q90_bps, "
            "confidence FROM desk_brain_signals "
            "WHERE horizon_min = ? AND origin_epoch BETWEEN ? AND ? "
            "AND model_name IN (?, ?, ?) "
            "ORDER BY origin_epoch ASC, CASE model_name WHEN ? THEN 0 WHEN ? THEN 1 ELSE 2 END",
            (
                horizon_min,
                start_epoch,
                anchor_epoch,
                ai_live_model,
                preferred_model,
                fallback_model,
                ai_live_model,
                preferred_model,
            ),
        )
    else:
        signals = _query(
            db_path,
            f"SELECT origin_epoch, {spot_column}, horizon_min, model_name, "
            f"direction, pred_return_bps, {delta_column}, q10_bps, q90_bps, "
            "confidence FROM desk_brain_signals "
            "WHERE horizon_min = ? AND origin_epoch BETWEEN ? AND ? "
            "AND model_name IN (?, ?) "
            "ORDER BY origin_epoch ASC, CASE model_name WHEN ? THEN 0 ELSE 1 END",
            (
                horizon_min,
                start_epoch,
                anchor_epoch,
                preferred_model,
                fallback_model,
                preferred_model,
            ),
        )
    settled_rows = _query(
        db_path,
        f"SELECT origin_epoch, {settled_target_column}, actual_return_bps, "
        f"{settled_delta_column} FROM settled_outcomes "
        "WHERE horizon_min = ? AND origin_epoch BETWEEN ? AND ? "
        "AND is_valid = 1",
        (horizon_min, start_epoch, anchor_epoch),
    )
    settled_map: dict[int, dict[str, float | None]] = {}
    for origin_raw, target_raw, bps_raw, delta_raw in settled_rows:
        origin = _as_epoch(origin_raw)
        if origin is not None and origin not in settled_map:
            settled_map[origin] = {
                "target": _as_float(target_raw),
                "bps": _as_float(bps_raw),
                "delta": _as_float(delta_raw),
            }
    return signals, settled_map


def _snapshot_first_float(
    snapshot: Mapping[str, Any], *keys: str
) -> float | None:
    for key in keys:
        value = _as_float(snapshot.get(key))
        if value is not None:
            return value
    return None


def _build_desk_history_points(
    signal_rows: Sequence[tuple[Any, ...]],
    settled_map: Mapping[int, Mapping[str, float | None]],
    grid_map: Mapping[int, float],
    horizon_min: int,
    anchor_epoch: int,
) -> tuple[
    list[dict[str, Any]],
    list[tuple[str, float | None, float | None, float | None]],
]:
    history: list[dict[str, Any]] = []
    stats: list[tuple[str, float | None, float | None, float | None]] = []
    seen: set[int] = set()
    for row in signal_rows:
        origin = _as_epoch(row[0])
        if origin is None or origin in seen:
            continue
        seen.add(origin)
        spot = _as_float(row[1])
        pred_bps = _as_float(row[5])
        pred_delta = _as_float(row[6])
        pred: float | None = None
        if spot is not None and pred_delta is not None:
            pred = spot + pred_delta
        elif spot is not None and pred_bps is not None:
            pred = spot * math.exp(pred_bps / 10000.0)
        if pred is None:
            continue
        q10_bps = _as_float(row[7])
        q90_bps = _as_float(row[8])
        q10 = (
            spot * math.exp(q10_bps / 10000.0)
            if spot is not None and q10_bps is not None
            else None
        )
        q90 = (
            spot * math.exp(q90_bps / 10000.0)
            if spot is not None and q90_bps is not None
            else None
        )
        direction = _direction_code(row[4])
        conf = _as_float(row[9])
        abstain = _abstain_reason(direction)
        target_t = origin + horizon_min * 60
        settle = settled_map.get(origin)
        is_settled = False
        actual: float | None = None
        actual_bps: float | None = None
        actual_delta: float | None = None
        if settle is not None and settle.get("target") is not None:
            actual = settle["target"]
            actual_bps = settle.get("bps")
            actual_delta = settle.get("delta")
            is_settled = True
        elif target_t <= anchor_epoch and grid_map.get(target_t) is not None:
            actual = grid_map[target_t]
            if spot is not None and spot > 0 and actual > 0:
                actual_bps = 10000.0 * math.log(actual / spot)
            if spot is not None:
                actual_delta = actual - spot
        err = actual - pred if actual is not None else None
        err_bps = (
            actual_bps - pred_bps
            if actual_bps is not None and pred_bps is not None
            else None
        )
        history.append(
            {
                "origin_t": int(origin),
                "t": int(target_t),
                "pred": pred,
                "q10": q10,
                "q90": q90,
                "pred_bps": pred_bps,
                "dir": direction,
                "conf": conf,
                "abstain_reason": abstain,
                "actual_at_target": actual,
                "err": err,
                "err_bps": err_bps,
                "is_settled": bool(is_settled),
            }
        )
        if is_settled:
            stats.append((direction, actual_delta, err, err_bps))
    history.sort(key=lambda item: (item["t"], item["origin_t"]))
    return history, stats


def _build_desk_price_panel(
    *,
    panel_key: str,
    title_fa: str,
    subtitle_fa: str,
    unit: str,
    desk_key: str,
    snapshot: Mapping[str, Any],
    db_path: Path | str,
    ohlcv_db_path: Path | str,
    ohlcv_series: str,
    spot_column: str,
    delta_column: str,
    preferred_model: str,
    fallback_model: str,
    settled_target_column: str,
    horizon_min: int,
    start_epoch: int,
    anchor_epoch: int,
    is_xau: bool = False,
    snapshot_spot_keys: tuple[str, ...] = (),
) -> dict[str, Any]:
    weekend_bands = (
        _xau_weekend_bands(start_epoch, anchor_epoch + FORWARD_ZONE_SECONDS)
        if is_xau
        else []
    )
    panel = _base_panel(
        panel_key, title_fa, subtitle_fa, unit, weekend_bands=weekend_bands
    )
    grid_map = _load_simple_grid(
        db_path, "decision_grid", spot_column, start_epoch, anchor_epoch
    )
    bars = _load_ohlcv_5m(ohlcv_db_path, ohlcv_series, start_epoch, anchor_epoch)
    panel["actual_series"] = _price_points(_merge_price_series(grid_map, bars))
    ai_live_model = XAU_MODEL_AI_LIVE if is_xau else None
    signal_rows, settled_map = _load_desk_history_sources(
        db_path,
        horizon_min,
        start_epoch,
        anchor_epoch,
        spot_column=spot_column,
        delta_column=delta_column,
        settled_delta_column=(
            "actual_delta_usd" if is_xau else "actual_delta_toman"
        ),
        preferred_model=preferred_model,
        fallback_model=fallback_model,
        settled_target_column=settled_target_column,
        ai_live_model=ai_live_model,
    )
    history, stats = _build_desk_history_points(
        signal_rows, settled_map, grid_map, horizon_min, anchor_epoch
    )
    panel["predicted_history"] = history

    db_entries = _desk_forecast_db(
        db_path,
        anchor_epoch,
        spot_column=spot_column,
        delta_column=delta_column,
        preferred_model=preferred_model,
        fallback_model=fallback_model,
        ai_live_model=ai_live_model,
    )
    spot_fallback = (
        snapshot.get(snapshot_spot_keys[0]) if snapshot_spot_keys else None
    )
    snap_entries, snap_origin = _desk_forecast_snapshot(
        snapshot, desk_key, anchor_epoch, spot_fallback=spot_fallback
    )
    chosen = _choose_forecast(
        snapshot,
        snap_entries,
        db_entries,
        snap_origin,
        _db_latest_origin(db_entries),
    )
    panel["forward_forecast"] = _forecast_list(chosen)
    selected_entry = chosen.get(horizon_min)
    if selected_entry is None and panel["forward_forecast"]:
        selected_entry = panel["forward_forecast"][0]
    is_weekend_closed = False
    if is_xau:
        snapshot_flag = snapshot.get("xau_is_weekend_closed")
        if snapshot_flag is None:
            is_weekend_closed = not _xau_market_open(anchor_epoch)
        else:
            is_weekend_closed = bool(snapshot_flag)
    panel["metrics"] = _metrics_payload(
        panel["actual_series"],
        selected_entry,
        history,
        stats,
        is_weekend_closed=is_weekend_closed,
        fallback_latest_actual=_snapshot_first_float(
            snapshot, *snapshot_spot_keys
        ),
    )
    return panel


def _build_bubble_history_points(
    signal_rows: Sequence[tuple[Any, ...]],
    settled_map: Mapping[int, Mapping[str, float | None]],
    bubble_grid: Mapping[int, Mapping[str, float | None]],
    abshodeh_db_path: Path | str,
    horizon_min: int,
    anchor_epoch: int,
    bubble_unit: str,
) -> tuple[
    list[dict[str, Any]],
    list[tuple[str, float | None, float | None, float | None]],
]:
    unit = "bps" if bubble_unit == "bps" else "toman"
    history: list[dict[str, Any]] = []
    stats: list[tuple[str, float | None, float | None, float | None]] = []
    seen: set[int] = set()
    for row in signal_rows:
        origin = _as_epoch(row[0])
        if origin is None or origin in seen:
            continue
        seen.add(origin)
        origin_row = bubble_grid.get(origin)
        if origin_row is None:
            origin_row = _fetch_bubble_origin(abshodeh_db_path, origin)
        if origin_row is None:
            continue  # Never fall back to the Abshodeh spot price.
        direction = _direction_code(row[3])
        conf = _as_float(row[8])
        abstain = _abstain_reason(direction)
        projection = _project_bubble(
            origin_row,
            _as_float(row[5]),
            _as_float(row[4]),
            _as_float(row[6]),
            _as_float(row[7]),
        )
        pred = projection.get("proj_bps") if unit == "bps" else projection.get("proj_toman")
        if pred is None:
            continue
        q10 = projection.get("q10_bps") if unit == "bps" else projection.get("q10_toman")
        q90 = projection.get("q90_bps") if unit == "bps" else projection.get("q90_toman")
        origin_bubble_toman = _as_float(origin_row.get("bubble_toman"))
        origin_bubble_bps = _as_float(origin_row.get("bubble_level_bps"))
        parity = _as_float(origin_row.get("parity_toman"))
        target_t = origin + horizon_min * 60
        settle = settled_map.get(origin)
        is_settled = False
        actual_toman: float | None = None
        actual_level_bps: float | None = None
        actual_delta_toman: float | None = None
        actual_delta_bps: float | None = None
        if settle is not None:
            actual_level_bps = settle.get("target_bps")
            actual_delta_toman = settle.get("delta_toman")
            actual_delta_bps = settle.get("delta_bps")
            if (
                actual_level_bps is None
                and origin_bubble_bps is not None
                and actual_delta_bps is not None
            ):
                actual_level_bps = origin_bubble_bps + actual_delta_bps
            if actual_delta_bps is None and actual_level_bps is not None and origin_bubble_bps is not None:
                actual_delta_bps = actual_level_bps - origin_bubble_bps
            if actual_delta_toman is not None and origin_bubble_toman is not None:
                actual_toman = origin_bubble_toman + actual_delta_toman
            elif (
                actual_level_bps is not None
                and parity is not None
                and parity > 0
            ):
                actual_toman = parity * math.exp(actual_level_bps / 10000.0) - parity
            if (
                actual_delta_toman is None
                and actual_toman is not None
                and origin_bubble_toman is not None
            ):
                actual_delta_toman = actual_toman - origin_bubble_toman
            is_settled = actual_level_bps is not None or actual_toman is not None
        elif target_t <= anchor_epoch and bubble_grid.get(target_t) is not None:
            target_row = bubble_grid[target_t]
            actual_toman = _as_float(target_row.get("bubble_toman"))
            actual_level_bps = _as_float(target_row.get("bubble_level_bps"))
            if actual_toman is not None and origin_bubble_toman is not None:
                actual_delta_toman = actual_toman - origin_bubble_toman
            if actual_level_bps is not None and origin_bubble_bps is not None:
                actual_delta_bps = actual_level_bps - origin_bubble_bps
        actual_unit = actual_level_bps if unit == "bps" else actual_toman
        err = (
            actual_unit - pred
            if actual_unit is not None and pred is not None
            else None
        )
        err_bps = (
            actual_delta_bps - projection.get("delta_bps")
            if actual_delta_bps is not None and projection.get("delta_bps") is not None
            else None
        )
        history.append(
            {
                "origin_t": int(origin),
                "t": int(target_t),
                "pred": pred,
                "q10": q10,
                "q90": q90,
                "pred_bps": projection.get("delta_bps"),
                "dir": direction,
                "conf": conf,
                "abstain_reason": abstain,
                "actual_at_target": actual_unit,
                "err": err,
                "err_bps": err_bps,
                "is_settled": bool(is_settled),
                "pred_toman": projection.get("proj_toman"),
                "pred_bps_level": projection.get("proj_bps"),
                "pred_delta_toman": projection.get("delta_toman"),
                "pred_delta_bps": projection.get("delta_bps"),
                "actual_toman": actual_toman,
                "actual_bps": actual_level_bps,
            }
        )
        if is_settled:
            stats.append(
                (
                    direction,
                    actual_delta_bps if actual_delta_bps is not None else actual_delta_toman,
                    err,
                    err_bps,
                )
            )
    history.sort(key=lambda item: (item["t"], item["origin_t"]))
    return history, stats


def _build_abshodeh_bubble_panel(
    *,
    snapshot: Mapping[str, Any],
    abshodeh_db_path: Path | str,
    ohlcv_db_path: Path | str,
    horizon_min: int,
    start_epoch: int,
    anchor_epoch: int,
    bubble_unit: str,
) -> dict[str, Any]:
    unit_key = "bps" if bubble_unit == "bps" else "toman"
    unit_label = "bps" if unit_key == "bps" else "تومان"
    panel = _base_panel(
        "abshodeh_bubble",
        "حباب خالص آب‌شده — پنل ۳",
        "فقط حباب خالص (اختلاف آب‌شده با برابری)؛ بدون قیمت اسپات آب‌شده",
        unit_label,
        is_pure_bubble=True,
        zero_line=0.0,
    )
    bubble_grid = _load_bubble_grid(abshodeh_db_path, start_epoch, anchor_epoch)
    supplement = _load_bubble_ohlcv_supplement(
        ohlcv_db_path, start_epoch, anchor_epoch
    )
    merged_series: dict[int, dict[str, float]] = {}
    for epoch, values in supplement.items():
        merged_series[int(epoch)] = {
            "v_toman": float(values["v_toman"]),
            "v_bps": float(values["v_bps"]),
        }
    for epoch, row in bubble_grid.items():
        bubble_toman = _as_float(row.get("bubble_toman"))
        bubble_bps = _as_float(row.get("bubble_level_bps"))
        if bubble_toman is None or bubble_bps is None:
            continue
        merged_series[int(epoch)] = {
            "v_toman": float(bubble_toman),
            "v_bps": float(bubble_bps),
        }
    actual_series: list[dict[str, Any]] = []
    for epoch in sorted(merged_series):
        values = merged_series[epoch]
        v_toman = values["v_toman"]
        v_bps = values["v_bps"]
        actual_series.append(
            {
                "t": int(epoch),
                "v": v_bps if unit_key == "bps" else v_toman,
                "v_toman": v_toman,
                "v_bps": v_bps,
                "tehran": _tehran_text(epoch),
            }
        )
    panel["actual_series"] = actual_series

    # Deliberately NEVER selects ``spot_price_toman`` from abshodeh tables.
    signal_rows = _query(
        abshodeh_db_path,
        "SELECT origin_epoch, horizon_min, model_name, direction, "
        "pred_return_bps, pred_delta_toman, q10_bps, q90_bps, confidence "
        "FROM desk_brain_signals "
        "WHERE horizon_min = ? AND origin_epoch BETWEEN ? AND ? "
        "AND model_name IN (?, ?) "
        "ORDER BY origin_epoch ASC, CASE model_name WHEN ? THEN 0 ELSE 1 END",
        (
            horizon_min,
            start_epoch,
            anchor_epoch,
            ABSHODEH_MODEL_PREFERRED,
            DESK_MODEL_FALLBACK,
            ABSHODEH_MODEL_PREFERRED,
        ),
    )
    settled_rows = _query(
        abshodeh_db_path,
        "SELECT origin_epoch, target_bubble_bps, actual_bubble_delta_bps, "
        "actual_bubble_delta_toman FROM settled_outcomes "
        "WHERE horizon_min = ? AND origin_epoch BETWEEN ? AND ? "
        "AND is_bubble_valid = 1",
        (horizon_min, start_epoch, anchor_epoch),
    )
    settled_map: dict[int, dict[str, float | None]] = {}
    for origin_raw, target_bps_raw, delta_bps_raw, delta_toman_raw in settled_rows:
        origin = _as_epoch(origin_raw)
        if origin is not None and origin not in settled_map:
            settled_map[origin] = {
                "target_bps": _as_float(target_bps_raw),
                "delta_bps": _as_float(delta_bps_raw),
                "delta_toman": _as_float(delta_toman_raw),
            }
    history, stats = _build_bubble_history_points(
        signal_rows,
        settled_map,
        bubble_grid,
        abshodeh_db_path,
        horizon_min,
        anchor_epoch,
        bubble_unit,
    )
    panel["predicted_history"] = history

    db_entries = _bubble_forecast_db(
        abshodeh_db_path,
        anchor_epoch,
        bubble_unit,
        bubble_grid,
    )
    snap_entries, snap_origin = _bubble_forecast_snapshot(
        snapshot,
        anchor_epoch,
        bubble_unit,
        bubble_grid,
        abshodeh_db_path,
    )
    chosen = _choose_forecast(
        snapshot,
        snap_entries,
        db_entries,
        snap_origin,
        _db_latest_origin(db_entries),
    )
    panel["forward_forecast"] = _forecast_list(chosen)
    selected_entry = chosen.get(horizon_min)
    if selected_entry is None and panel["forward_forecast"]:
        selected_entry = panel["forward_forecast"][0]
    fallback_bubble = _as_float(
        snapshot.get("current_bubble_bps")
        if unit_key == "bps"
        else snapshot.get("current_bubble_toman")
    )
    panel["metrics"] = _metrics_payload(
        actual_series,
        selected_entry,
        history,
        stats,
        is_weekend_closed=False,
        fallback_latest_actual=fallback_bubble,
    )
    return panel


# ---------------------------------------------------------------------------
# Public payload builder
# ---------------------------------------------------------------------------


_PAYLOAD_CACHE_MAX_ENTRIES = 32
_PAYLOAD_CACHE_LOCK = threading.Lock()
_PAYLOAD_CACHE: dict[tuple[Any, ...], dict[str, Any]] = {}


def _stat_pair(path: str) -> tuple[int, int]:
    try:
        st = os.stat(path)
        return (int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return (0, 0)


def _file_sig(path: Path | str) -> tuple[str, int, int, int, int]:
    raw = str(path)
    mtime_ns, size = _stat_pair(raw)
    wal_mtime_ns, wal_size = _stat_pair(raw + "-wal")
    return (raw, mtime_ns, size, wal_mtime_ns, wal_size)


def _decimate_series(
    points: list[dict[str, Any]], max_points: int
) -> list[dict[str, Any]]:
    n = len(points)
    if n <= max_points or max_points < 2:
        return points
    if max_points == 2:
        return [points[0], points[-1]]
    span = n - 1
    denom = max_points - 1
    selected: list[dict[str, Any]] = [points[0]]
    last_idx = 0
    for step in range(1, max_points - 1):
        idx = (step * span) // denom
        if idx <= last_idx:
            idx = last_idx + 1
        if idx >= span:
            break
        selected.append(points[idx])
        last_idx = idx
    if last_idx < span:
        selected.append(points[-1])
    return selected


def _sanitize(value: Any) -> Any:
    t = type(value)
    if value is None or t is int or t is str or t is bool:
        return value
    if t is float:
        return round(value, 5) if math.isfinite(value) else None
    if t is dict:
        return {str(key): _sanitize(item) for key, item in value.items()}
    if t is list or t is tuple:
        return [_sanitize(item) for item in value]
    if isinstance(value, Mapping):
        return {str(key): _sanitize(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return [_sanitize(item) for item in sorted(value, key=str)]
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return str(value)
    return round(numeric, 5) if math.isfinite(numeric) else None


def build_v33_quad_charts_payload(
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
    snapshot: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the 4-panel V3.3 performance & forecast chart payload.

    Clamps ``horizon`` to ``{30m,60m,120m,240m}`` (default ``60m``), ``hours``
    to ``[6,168]`` (default ``48``), and ``bubble_unit`` to
    ``{toman,bps}`` (default ``toman``).  Missing/corrupt DBs fail open.
    """

    horizon_key = _clamp_horizon(horizon)
    horizon_min = HORIZON_MINUTES[horizon_key]
    hours_window = _clamp_hours(hours)
    bubble_unit_key = _clamp_bubble_unit(bubble_unit)

    cache_key: tuple[Any, ...] | None = None
    if snapshot is None:
        cache_key = (
            horizon_key,
            hours_window,
            bubble_unit_key,
            _file_sig(latest_json_path),
            _file_sig(master_db_path),
            _file_sig(herat_db_path),
            _file_sig(xau_db_path),
            _file_sig(abshodeh_db_path),
            _file_sig(ohlcv_db_path),
        )
        with _PAYLOAD_CACHE_LOCK:
            cached = _PAYLOAD_CACHE.get(cache_key)
            if cached is not None:
                return cached

    if snapshot is None:
        resolved_snapshot: dict[str, Any] = _load_snapshot_file(latest_json_path)
    elif isinstance(snapshot, Mapping):
        resolved_snapshot = dict(snapshot)
    else:
        resolved_snapshot = {}

    anchor_epoch = _resolve_anchor_epoch(
        snapshot=resolved_snapshot,
        master_db_path=master_db_path,
        herat_db_path=herat_db_path,
        xau_db_path=xau_db_path,
        abshodeh_db_path=abshodeh_db_path,
        ohlcv_db_path=ohlcv_db_path,
    )
    start_epoch = int(anchor_epoch - hours_window * 3600)
    max_epoch = int(anchor_epoch + FORWARD_ZONE_SECONDS)

    master_panel = _build_master_panel(
        snapshot=resolved_snapshot,
        master_db_path=master_db_path,
        ohlcv_db_path=ohlcv_db_path,
        horizon_min=horizon_min,
        start_epoch=start_epoch,
        anchor_epoch=anchor_epoch,
    )
    herat_panel = _build_desk_price_panel(
        panel_key="herat_usd",
        title_fa="دلار هرات — پنل ۱ (بالا)",
        subtitle_fa="میز دلار هرات (تومان) و پیش‌بینی عددی",
        unit="تومان",
        desk_key="HERAT",
        snapshot=resolved_snapshot,
        db_path=herat_db_path,
        ohlcv_db_path=ohlcv_db_path,
        ohlcv_series=OHLCV_SERIES_HERAT,
        spot_column="spot_price_toman",
        delta_column="pred_delta_toman",
        preferred_model=HERAT_MODEL_PREFERRED,
        fallback_model=DESK_MODEL_FALLBACK,
        settled_target_column="target_price_toman",
        horizon_min=horizon_min,
        start_epoch=start_epoch,
        anchor_epoch=anchor_epoch,
        snapshot_spot_keys=("herat_spot_toman",),
    )
    xau_panel = _build_desk_price_panel(
        panel_key="xau_ounce",
        title_fa="اونس جهانی طلا — پنل ۲",
        subtitle_fa="میز اونس جهانی (دلار) و بازه‌های تعطیل آخر هفته",
        unit="دلار",
        desk_key="XAU",
        snapshot=resolved_snapshot,
        db_path=xau_db_path,
        ohlcv_db_path=ohlcv_db_path,
        ohlcv_series=OHLCV_SERIES_XAU,
        spot_column="spot_price_usd",
        delta_column="pred_delta_usd",
        preferred_model=XAU_MODEL_PREFERRED,
        fallback_model=DESK_MODEL_FALLBACK,
        settled_target_column="target_price_usd",
        horizon_min=horizon_min,
        start_epoch=start_epoch,
        anchor_epoch=anchor_epoch,
        is_xau=True,
        snapshot_spot_keys=("xau_spot_usd",),
    )
    bubble_panel = _build_abshodeh_bubble_panel(
        snapshot=resolved_snapshot,
        abshodeh_db_path=abshodeh_db_path,
        ohlcv_db_path=ohlcv_db_path,
        horizon_min=horizon_min,
        start_epoch=start_epoch,
        anchor_epoch=anchor_epoch,
        bubble_unit=bubble_unit_key,
    )
    panels_map = {
        "herat_usd": herat_panel,
        "xau_ounce": xau_panel,
        "abshodeh_bubble": bubble_panel,
        "master_price": master_panel,
    }
    if hours_window > 48:
        for panel_dict in panels_map.values():
            actual = panel_dict.get("actual_series")
            if isinstance(actual, list):
                panel_dict["actual_series"] = _decimate_series(actual, 480)
            history = panel_dict.get("predicted_history")
            if isinstance(history, list):
                panel_dict["predicted_history"] = _decimate_series(history, 220)

    payload = {
        "schema_version": SCHEMA_VERSION,
        "engine_version": str((resolved_snapshot or {}).get("engine_version") or ENGINE_VERSION),
        "available": True,
        "anchor_epoch": int(anchor_epoch),
        "selected": {
            "horizon": horizon_key,
            "horizon_min": horizon_min,
            "hours": hours_window,
            "bubble_unit": bubble_unit_key,
        },
        "shared_time_range": {
            "min_epoch": start_epoch,
            "now_epoch": int(anchor_epoch),
            "max_epoch": max_epoch,
        },
        "panels": panels_map,
    }
    sanitized = _sanitize(payload)
    if cache_key is not None:
        with _PAYLOAD_CACHE_LOCK:
            if len(_PAYLOAD_CACHE) >= _PAYLOAD_CACHE_MAX_ENTRIES and cache_key not in _PAYLOAD_CACHE:
                _PAYLOAD_CACHE.pop(next(iter(_PAYLOAD_CACHE)))
            _PAYLOAD_CACHE[cache_key] = sanitized
    return sanitized

















