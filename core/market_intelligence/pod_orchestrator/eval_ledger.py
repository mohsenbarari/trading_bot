"""V3.1 Unified Parallel Evaluation Ledger (``Phase 0A.2``).

Pure Python stdlib module (imports cleanly under system ``/usr/bin/python3``
without ``numpy``/``pandas``/``scipy``/``lightgbm``/``requests``/``httpx``).

Every existing V2 baseline branch - and every future Desk / Brain /
Counterfactual branch - is recorded on **one canonical shared clock**, settled
strictly *post-target* per asset, and scored with deterministic day/event
clustered block-bootstrap 95% confidence intervals.

Separation of concerns:

* :class:`EvalLedgerStore` owns an isolated SQLite file
  (``v3_eval_ledger.sqlite3``) plus one atomic summary JSON
  (``v3_eval_ledger_latest.json``).
* The module is strictly **read-only** towards ``layer1_snapshot``, ``signals``,
  ``scenarios_latest.json``, ``signal_bus.sqlite3``, ``scenario_ledger.sqlite3``,
  ``p2_shadow_ledger.sqlite3`` and every ``.pkl`` bundle.
* :func:`run_eval_ledger_cycle` is the single high-level entry point the
  orchestrator wires in fail-open.

Canonical log-return physics (exact, multiplicative)::

    r_A = r_X + r_H + (B_T - B_0)

with ``B = 10_000 * ln(Abshodeh / (xauusd * herat * F))`` and
``F = gold-parity-v1`` Mesghal/ounce factor.
"""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import random
import sqlite3
import statistics
import time
from typing import Any, Mapping, Sequence

from core.market_intelligence.pod_orchestrator.contracts import (
    DEFAULT_OHLCV_DB,
    DEFAULT_POD_OUTPUT_DIR,
    HORIZON_SECONDS,
    POD_HORIZONS,
    TEHRAN_TZ,
    crosses_tehran_overnight,
    epoch_to_utc_iso,
    is_global_xau_market_open,
    is_herat_market_open,
    is_tehran_abshodeh_open,
    normalize_probabilities,
)

EVAL_LEDGER_SCHEMA_VERSION = "v3_eval_ledger_v1"
DEFAULT_V3_EVAL_LEDGER_DB = DEFAULT_POD_OUTPUT_DIR / "v3_eval_ledger.sqlite3"
DEFAULT_V3_EVAL_LATEST_JSON = DEFAULT_POD_OUTPUT_DIR / "v3_eval_ledger_latest.json"

# ``gold-parity-v1``: one 17-carat Mesghal holds ``4.6083 * 0.705`` fine grams and
# one troy ounce is ``31.1034768`` grams, so parity Toman = xauusd * herat * F.
MESGHAL_PER_OUNCE_FACTOR = (4.6083 * 0.705) / 31.1034768

ABSHODEH_SERIES = "ABSHODEH_PAPER_TOMORROW"
HERAT_SERIES = "HERAT_PAPER_TOMORROW"
XAU_SERIES = "XAUUSD"
LOG_BUBBLE_ASSET = "LOG_BUBBLE_BPS"

EVAL_BAR_SHIFT_5M_SEC = 300
EVAL_SETTLE_TOLERANCE_SEC = 600
EVAL_NO_DATA_AFTER_SEC = 3 * 86_400
EVAL_EMPIRICAL_LOOKBACK_DAYS = 14
EVAL_MIN_EMPIRICAL_SAMPLES = 24
EVAL_DEFAULT_BOOTSTRAP_SAMPLES = 400

#: Native-asset, per-horizon realised-event dead-bands (bps).
EVAL_DEADBAND_BPS: dict[str, dict[str, float]] = {
    ABSHODEH_SERIES: {"30m": 10.0, "60m": 15.0, "240m": 25.0},
    HERAT_SERIES: {"30m": 10.0, "60m": 15.0, "240m": 25.0},
    XAU_SERIES: {"30m": 8.0, "60m": 12.0, "240m": 25.0},
    LOG_BUBBLE_ASSET: {"30m": 6.0, "60m": 10.0, "240m": 18.0},
}

#: Canonical branch registry: ``branch_id -> {desk_group, native_asset}``.
EVAL_BRANCH_SPECS: dict[str, dict[str, str]] = {
    # ---- XAU Desk -------------------------------------------------------
    "xau_pure_ta": {"desk_group": "XAU", "native_asset": XAU_SERIES},
    "xau_news_only": {"desk_group": "XAU", "native_asset": XAU_SERIES},
    "xau_desk_fused": {"desk_group": "XAU", "native_asset": XAU_SERIES},
    # ---- Herat Desk -----------------------------------------------------
    "herat_pure_ta": {"desk_group": "HERAT", "native_asset": HERAT_SERIES},
    "herat_pattern_usdt": {"desk_group": "HERAT", "native_asset": HERAT_SERIES},
    "herat_news_only": {"desk_group": "HERAT", "native_asset": HERAT_SERIES},
    "herat_minus_ta": {"desk_group": "HERAT", "native_asset": HERAT_SERIES},
    "herat_minus_pattern": {"desk_group": "HERAT", "native_asset": HERAT_SERIES},
    "herat_minus_news": {"desk_group": "HERAT", "native_asset": HERAT_SERIES},
    "herat_desk_fused": {"desk_group": "HERAT", "native_asset": HERAT_SERIES},
    # ---- Bubble Desk ----------------------------------------------------
    "bubble_base": {"desk_group": "BUBBLE", "native_asset": LOG_BUBBLE_ASSET},
    "bubble_with_offer_session": {
        "desk_group": "BUBBLE",
        "native_asset": LOG_BUBBLE_ASSET,
    },
    "bubble_cond_herat_up": {"desk_group": "BUBBLE", "native_asset": LOG_BUBBLE_ASSET},
    "bubble_cond_herat_flat": {
        "desk_group": "BUBBLE",
        "native_asset": LOG_BUBBLE_ASSET,
    },
    "bubble_cond_herat_down": {
        "desk_group": "BUBBLE",
        "native_asset": LOG_BUBBLE_ASSET,
    },
    # ---- Brain / Abshodeh ----------------------------------------------
    "unchanged_zero_dist": {"desk_group": "BRAIN", "native_asset": ABSHODEH_SERIES},
    "v2_anchor": {"desk_group": "BRAIN", "native_asset": ABSHODEH_SERIES},
    "v2_main_scenario": {"desk_group": "BRAIN", "native_asset": ABSHODEH_SERIES},
    "v2_no_news_baseline": {"desk_group": "BRAIN", "native_asset": ABSHODEH_SERIES},
    "p2_shadow": {"desk_group": "BRAIN", "native_asset": ABSHODEH_SERIES},
    "quant_core_4a": {"desk_group": "BRAIN", "native_asset": ABSHODEH_SERIES},
    "brain_plus_luna": {"desk_group": "BRAIN", "native_asset": ABSHODEH_SERIES},
    "brain_plus_haiku": {"desk_group": "BRAIN", "native_asset": ABSHODEH_SERIES},
    "brain_no_gemini_escalated": {
        "desk_group": "BRAIN",
        "native_asset": ABSHODEH_SERIES,
    },
    "brain_final_4b": {"desk_group": "BRAIN", "native_asset": ABSHODEH_SERIES},
}

#: Matched pairwise counterfactuals scored by default (a - b, negative = a better).
DEFAULT_MATCHED_COMPARISONS: tuple[tuple[str, str], ...] = (
    ("v2_main_scenario", "unchanged_zero_dist"),
    ("v2_anchor", "unchanged_zero_dist"),
    ("p2_shadow", "unchanged_zero_dist"),
    ("p2_shadow", "v2_main_scenario"),
    ("v2_main_scenario", "v2_no_news_baseline"),
    ("xau_desk_fused", "xau_pure_ta"),
    ("herat_desk_fused", "herat_pure_ta"),
    ("herat_desk_fused", "herat_pattern_usdt"),
    ("herat_desk_fused", "herat_news_only"),
    ("herat_desk_fused", "herat_minus_ta"),
    ("herat_desk_fused", "herat_minus_pattern"),
    ("herat_desk_fused", "herat_minus_news"),
    ("bubble_with_offer_session", "bubble_base"),
    ("quant_core_4a", "v2_main_scenario"),
    ("quant_core_4a", "unchanged_zero_dist"),
    ("quant_core_4a", "v2_anchor"),
    ("quant_core_4a", "p2_shadow"),
    ("brain_plus_luna", "quant_core_4a"),
    ("brain_plus_haiku", "quant_core_4a"),
    ("brain_final_4b", "quant_core_4a"),
    ("brain_final_4b", "brain_no_gemini_escalated"),
    ("brain_final_4b", "v2_main_scenario"),
)

#: Fallback Gaussian sigma (bps) for the empirical zero-distribution branch.
_ZERO_DIST_SIGMA_BPS: dict[str, float] = {"30m": 22.0, "60m": 32.0, "240m": 65.0}
_ZERO_DIST_Z80 = 1.28155
_SIGMA_DIVISOR = 2.563103131
_OUTLIER_CLIP_BPS = 800.0
_EMPIRICAL_WINDOW_SEC = 72 * 3600
_ORIGIN_BAR_MAX_STALENESS_SEC = 900

_VENUE_ALIASES: dict[str, str] = {
    "XAU": "XAU",
    "GLOBAL_XAU": "XAU",
    "XAUUSD": "XAU",
    "HERAT": "HERAT",
    "HERAT_PAPER_TOMORROW": "HERAT",
    "TEHRAN": "TEHRAN",
    "ABSHODEH": "TEHRAN",
    "ABSHODEH_PAPER_TOMORROW": "TEHRAN",
}

CALL_STATES: tuple[str, ...] = ("CALL_UP", "CALL_DOWN", "CALL_RANGE", "ABSTAIN")

EVAL_STATUSES: tuple[str, ...] = ("PENDING", "SETTLED", "MARKET_CLOSED", "NO_DATA")


# ---------------------------------------------------------------------------
# Small numeric / IO helpers
# ---------------------------------------------------------------------------


def _safe_float(value: Any, default: float = 0.0) -> float:
    """Best-effort finite float coercion."""

    try:
        result = float(value)
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(result):
        return float(default)
    return result


def _opt_float(value: Any) -> float | None:
    """Finite float or ``None`` (used for nullable database columns)."""

    if value is None:
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(result):
        return None
    return result


def _clamp(value: float, low: float, high: float) -> float:
    """Clamp ``value`` into ``[low, high]`` (NaN-safe)."""

    if not math.isfinite(value):
        return float(low)
    return max(float(low), min(float(high), float(value)))


def _utc_iso(epoch: int | float | None) -> str:
    """UTC ISO-8601 second precision (empty string for invalid input)."""

    return epoch_to_utc_iso(epoch)


def _write_json_atomic(path: Path | str, payload: Mapping[str, Any]) -> None:
    """Tiny stdlib-only atomic JSON writer (``tmp`` file + ``os.replace``)."""

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(
        f".{target.name}.tmp-{os.getpid()}-{int(time.time() * 1000)}"
    )
    data = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _open_readonly_sqlite(path: Path | str) -> sqlite3.Connection | None:
    """Open a SQLite file strictly read-only (``mode=ro`` -> ``immutable=1``)."""

    target = Path(path)
    if not target.exists():
        return None
    for suffix in ("mode=ro", "immutable=1"):
        try:
            conn = sqlite3.connect(
                f"file:{target}?{suffix}", uri=True, timeout=10.0
            )
            conn.row_factory = sqlite3.Row
            return conn
        except sqlite3.Error:
            continue
    return None


def _quantile(sorted_values: Sequence[float], q: float) -> float:
    """Exact linear-interpolation quantile on an already sorted sequence."""

    n = len(sorted_values)
    if n <= 0:
        return 0.0
    if n == 1:
        return float(sorted_values[0])
    position = _clamp(q, 0.0, 1.0) * (n - 1)
    lower = int(math.floor(position))
    upper = min(lower + 1, n - 1)
    fraction = position - lower
    return float(sorted_values[lower]) * (1.0 - fraction) + float(
        sorted_values[upper]
    ) * fraction


def _tehran_date(epoch: int | float) -> str:
    """Tehran calendar date (``YYYY-MM-DD``) for an epoch."""

    try:
        return datetime.fromtimestamp(float(epoch), tz=TEHRAN_TZ).date().isoformat()
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


# ---------------------------------------------------------------------------
# Exact log-return parity physics & proper scores
# ---------------------------------------------------------------------------


def log_return_bps(origin_price: float, target_price: float) -> float | None:
    """Exact log return in bps, ``None`` when either price is not finite/positive."""

    try:
        origin = float(origin_price)
        target = float(target_price)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(origin) and math.isfinite(target)):
        return None
    if origin <= 0.0 or target <= 0.0:
        return None
    return 10_000.0 * math.log(target / origin)


def simple_to_log_bps(simple_bps: float) -> float:
    """Convert an arithmetic bps move into its exact log bps equivalent."""

    try:
        value = float(simple_bps)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(value):
        return value
    growth = 1.0 + value / 10_000.0
    if growth <= 0.0:
        return value
    return 10_000.0 * math.log(growth)


def log_bubble_bps(
    abshodeh_toman: float, xauusd: float, herat_toman: float
) -> float | None:
    """Exact ``log-parity`` bubble: ``10_000 * ln(Abshodeh / (xau * herat * F))``."""

    try:
        absh = float(abshodeh_toman)
        xau = float(xauusd)
        herat = float(herat_toman)
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(v) for v in (absh, xau, herat)):
        return None
    if absh <= 0.0 or xau <= 0.0 or herat <= 0.0:
        return None
    parity = xau * herat * MESGHAL_PER_OUNCE_FACTOR
    if parity <= 0.0:
        return None
    return 10_000.0 * math.log(absh / parity)


def classify_realized_event(actual_bps: float, deadband_bps: float) -> str:
    """Map a realised bps move onto ``UP`` / ``DOWN`` / ``RANGE`` (dead-banded)."""

    value = _safe_float(actual_bps)
    band = abs(_safe_float(deadband_bps))
    if value > band:
        return "UP"
    if value < -band:
        return "DOWN"
    return "RANGE"


def winkler_80_score(p10: float, p90: float, actual: float) -> float:
    """Interval (Winkler) score for an 80% band; lower is better."""

    lo = min(_safe_float(p10), _safe_float(p90))
    hi = max(_safe_float(p10), _safe_float(p90))
    value = _safe_float(actual)
    return (hi - lo) + 10.0 * max(0.0, lo - value) + 10.0 * max(0.0, value - hi)


def event_brier_score(
    prob_up: float, prob_range: float, prob_down: float, actual_event: str
) -> float:
    """3-class Brier score on the realised ``UP`` / ``RANGE`` / ``DOWN`` event."""

    probs = normalize_probabilities(
        [_safe_float(prob_up), _safe_float(prob_range), _safe_float(prob_down)]
    )
    if len(probs) != 3:
        return 0.0
    event = str(actual_event or "").upper()
    targets = (
        1.0 if event == "UP" else 0.0,
        1.0 if event == "RANGE" else 0.0,
        1.0 if event == "DOWN" else 0.0,
    )
    return float(
        sum((float(p) - target) ** 2 for p, target in zip(probs, targets))
    )


def gaussian_event_probs(
    p10_bps: float, p50_bps: float, p90_bps: float, deadband_bps: float
) -> tuple[float, float, float]:
    """Derive ``(prob_up, prob_range, prob_down)`` from a ``P10/P50/P90`` band.

    Uses ``sigma = width / 2.563103131`` (the P90-P10 width of a normal) with a
    ``1.0`` bps floor, then evaluates the dead-banded normal masses via
    :func:`math.erf` - pure stdlib, no SciPy.
    """

    lo = _safe_float(p10_bps)
    mid = _safe_float(p50_bps)
    hi = _safe_float(p90_bps)
    width = max(hi, lo) - min(hi, lo)
    sigma = max(width / _SIGMA_DIVISOR, 1.0)
    band = abs(_safe_float(deadband_bps))
    root_two = math.sqrt(2.0)
    z_up = (band - mid) / sigma
    z_down = (-band - mid) / sigma
    prob_up = 0.5 * (1.0 - math.erf(z_up / root_two))
    prob_down = 0.5 * (1.0 + math.erf(z_down / root_two))
    prob_range = max(0.0, 1.0 - prob_up - prob_down)
    probs = normalize_probabilities([prob_up, prob_range, prob_down])
    if len(probs) != 3:
        return (1.0 / 3.0, 1.0 / 3.0, 1.0 / 3.0)
    return (float(probs[0]), float(probs[1]), float(probs[2]))


def _deadband_for(native_asset: str, horizon: str) -> float:
    """Dead-band (bps) for a native asset + horizon (safe default ``15.0``)."""

    band = EVAL_DEADBAND_BPS.get(str(native_asset)) or {}
    return float(band.get(str(horizon), 15.0))


# ---------------------------------------------------------------------------
# Canonical shared clock & 3-venue market-clock states
# ---------------------------------------------------------------------------

_VENUE_OPEN_FUNCS: dict[str, Any] = {
    "XAU": is_global_xau_market_open,
    "HERAT": is_herat_market_open,
    "TEHRAN": is_tehran_abshodeh_open,
}


def classify_horizon_market_state(
    start_epoch: int, end_epoch: int, venue: str
) -> str:
    """Classify one horizon against one venue: ``OPEN`` / ``CLOSED_FULL_HORIZON``
    / ``REOPENS_MID_HORIZON`` / ``CLOSES_MID_HORIZON``.

    Samples the horizon every ``900s`` (15 minutes) from ``start_epoch`` through
    ``end_epoch`` inclusive and applies the canonical venue calendar.
    """

    start = int(start_epoch)
    end = int(end_epoch)
    if end < start:
        start, end = end, start
    alias = _VENUE_ALIASES.get(str(venue or "").upper())
    is_open = _VENUE_OPEN_FUNCS.get(alias or "")
    if is_open is None:
        # Unknown venue: never claim the market was open, so nothing settles.
        return "CLOSED_FULL_HORIZON"
    samples = list(range(start, end, 900))
    samples.append(end)
    flags = [bool(is_open(ts)) for ts in samples]
    if all(flags):
        return "OPEN"
    if not any(flags):
        return "CLOSED_FULL_HORIZON"
    if not flags[0]:
        return "REOPENS_MID_HORIZON"
    return "CLOSES_MID_HORIZON"


@dataclass(frozen=True)
class CanonicalHorizonClock:
    """One horizon of the canonical shared clock every branch is logged against."""

    tick_epoch: int
    horizon: str
    origin_bar_epoch: int
    target_epoch: int
    tehran_date: str
    event_cluster_key: str = ""
    xau_state: str = ""
    herat_state: str = ""
    tehran_state: str = ""
    crosses_overnight: bool = False

    def cluster_key(self) -> str:
        """Day/event cluster key (defaults to the Tehran calendar date)."""

        return str(self.event_cluster_key or self.tehran_date)


def _latest_closed_abshodeh_bar_epoch(
    ohlcv_db_path: Path | str | None, tick_epoch: int
) -> int | None:
    """Latest fresh closed 5m ``ABSHODEH_PAPER_TOMORROW`` close-epoch (<= 15m old).

    Snapping to a bar older than ``_ORIGIN_BAR_MAX_STALENESS_SEC`` (e.g. a
    22:00 Tehran close during a 23:00 overnight tick) would place 30m/60m
    targets in the past and violate causality for 24h venues like XAUUSD.
    """

    if ohlcv_db_path is None:
        return None
    path = Path(ohlcv_db_path)
    if not path.exists():
        return None
    conn = _open_readonly_sqlite(path)
    if conn is None:
        return None
    try:
        min_bar_epoch = (
            int(tick_epoch)
            - _ORIGIN_BAR_MAX_STALENESS_SEC
            - EVAL_BAR_SHIFT_5M_SEC
        )
        max_bar_epoch = int(tick_epoch) - EVAL_BAR_SHIFT_5M_SEC
        row = conn.execute(
            """
            SELECT MAX(bar_epoch) AS last_bar
            FROM rollup_bars
            WHERE timeframe = '5m' AND series_code = ?
              AND bar_epoch >= ? AND bar_epoch <= ?
            """,
            (
                ABSHODEH_SERIES,
                min_bar_epoch,
                max_bar_epoch,
            ),
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    last_bar = _opt_float(row["last_bar"]) if row is not None else None
    if last_bar is None or last_bar <= 0.0:
        return None
    close_epoch = int(last_bar) + EVAL_BAR_SHIFT_5M_SEC
    if int(tick_epoch) - close_epoch > _ORIGIN_BAR_MAX_STALENESS_SEC:
        return None
    return close_epoch


def resolve_canonical_clocks(
    tick_epoch: int,
    ohlcv_db_path: Path | str | None = None,
    *,
    horizons: Sequence[str] = POD_HORIZONS,
    event_cluster_key: str | None = None,
) -> dict[str, CanonicalHorizonClock]:
    """Resolve the canonical shared clock for every horizon at ``tick_epoch``.

    The origin bar is the latest **closed** 5m ``ABSHODEH_PAPER_TOMORROW`` bar
    (``bar_epoch + 300 <= tick_epoch``) inside the last 72h, else the current 5m
    bucket ``(tick_epoch // 300) * 300``.
    """

    tick = int(tick_epoch)
    origin = _latest_closed_abshodeh_bar_epoch(ohlcv_db_path, tick)
    if origin is None or origin <= 0:
        origin = (tick // EVAL_BAR_SHIFT_5M_SEC) * EVAL_BAR_SHIFT_5M_SEC
    tehran_date = _tehran_date(origin)
    cluster = str(event_cluster_key or tehran_date)
    clocks: dict[str, CanonicalHorizonClock] = {}
    for horizon in horizons:
        key = str(horizon)
        seconds = int(HORIZON_SECONDS.get(key, 0))
        if seconds <= 0:
            continue
        target = origin + seconds
        clocks[key] = CanonicalHorizonClock(
            tick_epoch=tick,
            horizon=key,
            origin_bar_epoch=origin,
            target_epoch=target,
            tehran_date=tehran_date,
            event_cluster_key=cluster,
            xau_state=classify_horizon_market_state(origin, target, "XAU"),
            herat_state=classify_horizon_market_state(origin, target, "HERAT"),
            tehran_state=classify_horizon_market_state(origin, target, "TEHRAN"),
            crosses_overnight=bool(crosses_tehran_overnight(origin, target)),
        )
    return clocks


# ---------------------------------------------------------------------------
# Branch predictions: dataclass + empirical unchanged_zero_dist baseline
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BranchPrediction:
    """One branch's probabilistic opinion for one horizon at one tick."""

    branch_id: str
    horizon: str
    desk_group: str
    native_asset: str
    available: bool = True
    decision_state: str = "ABSTAIN"
    abstain_reason: str = ""
    p10_bps: float | None = None
    p50_bps: float | None = None
    p90_bps: float | None = None
    prob_up: float | None = None
    prob_range: float | None = None
    prob_down: float | None = None
    confidence: float | None = None
    implied_abshodeh_p10_bps: float | None = None
    implied_abshodeh_p50_bps: float | None = None
    implied_abshodeh_p90_bps: float | None = None
    meta: dict[str, Any] = field(default_factory=dict)


def _load_closed_bars(
    conn: sqlite3.Connection,
    series_code: str,
    *,
    start_epoch: int,
    tick_epoch: int,
) -> tuple[list[int], list[float]]:
    """Closed 5m closes converted to their exact bar-close epoch."""

    try:
        rows = conn.execute(
            """
            SELECT bar_epoch, close
            FROM rollup_bars
            WHERE timeframe = '5m' AND series_code = ?
              AND bar_epoch >= ? AND bar_epoch <= ?
            ORDER BY bar_epoch ASC
            """,
            (
                str(series_code),
                int(start_epoch) - EVAL_BAR_SHIFT_5M_SEC,
                int(tick_epoch),
            ),
        ).fetchall()
    except sqlite3.Error:
        return [], []
    epochs: list[int] = []
    closes: list[float] = []
    for row in rows:
        bar_epoch = int(_safe_float(row[0], 0.0))
        close = _safe_float(row[1], 0.0)
        close_epoch = bar_epoch + EVAL_BAR_SHIFT_5M_SEC
        if close_epoch > int(tick_epoch) or close <= 0.0:
            continue
        epochs.append(close_epoch)
        closes.append(close)
    return epochs, closes


def _empirical_abs_returns(
    ohlcv_db_path: Path | str | None,
    origin_bar_epoch: int,
    horizon_sec: int,
    lookback_days: int,
) -> list[float]:
    """Strictly causal 5m Abshodeh log-returns for one horizon (mean-centred later)."""

    if ohlcv_db_path is None or horizon_sec <= 0:
        return []
    path = Path(ohlcv_db_path)
    if not path.exists():
        return []
    conn = _open_readonly_sqlite(path)
    if conn is None:
        return []
    try:
        epochs, closes = _load_closed_bars(
            conn,
            ABSHODEH_SERIES,
            start_epoch=int(origin_bar_epoch) - max(int(lookback_days), 1) * 86_400,
            tick_epoch=int(origin_bar_epoch),
        )
    finally:
        conn.close()
    returns: list[float] = []
    for index, t0 in enumerate(epochs):
        match = bisect_left(epochs, t0 + horizon_sec)
        if match >= len(epochs):
            continue
        t1 = epochs[match]
        if t1 > t0 + horizon_sec + EVAL_SETTLE_TOLERANCE_SEC:
            continue
        if crosses_tehran_overnight(t0, t1):
            continue
        value = log_return_bps(closes[index], closes[match])
        if value is None or abs(value) > _OUTLIER_CLIP_BPS:
            continue
        returns.append(value)
    return returns


def build_unchanged_zero_dist_branch(
    ohlcv_db_path: Path | str,
    *,
    origin_bar_epoch: int,
    horizon: str,
    lookback_days: int = EVAL_EMPIRICAL_LOOKBACK_DAYS,
) -> BranchPrediction:
    """Build the ``unchanged_zero_dist`` baseline: a zero-centred empirical band.

    Every candidate pair is strictly causal (closed bars ``close_epoch <=
    origin_bar_epoch``), skips Tehran-overnight horizons, and clips ``|r| > 800``
    bps outliers. Fewer than ``EVAL_MIN_EMPIRICAL_SAMPLES`` pairs fall back to a
    deterministic Gaussian band with ``p50_bps = 0.0``.
    """

    key = str(horizon)
    horizon_sec = int(HORIZON_SECONDS.get(key, 0))
    deadband = _deadband_for(ABSHODEH_SERIES, key)
    returns = _empirical_abs_returns(
        ohlcv_db_path, int(origin_bar_epoch), horizon_sec, int(lookback_days)
    )
    if len(returns) >= EVAL_MIN_EMPIRICAL_SAMPLES:
        mean = statistics.fmean(returns)
        centered = sorted(value - mean for value in returns)
        p10 = _quantile(centered, 0.10)
        p90 = _quantile(centered, 0.90)
        total = float(len(centered))
        up = sum(1 for value in centered if value > deadband) / total
        down = sum(1 for value in centered if value < -deadband) / total
        probs = normalize_probabilities([up, max(0.0, 1.0 - up - down), down])
        source = "empirical"
    else:
        sigma = float(_ZERO_DIST_SIGMA_BPS.get(key, 32.0))
        p10 = -_ZERO_DIST_Z80 * sigma
        p90 = _ZERO_DIST_Z80 * sigma
        probs = list(gaussian_event_probs(p10, 0.0, p90, deadband))
        source = "gaussian_fallback"
    prob_up, prob_range, prob_down = (float(v) for v in probs)
    decision = "CALL_RANGE" if prob_range >= 0.50 else "ABSTAIN"
    return BranchPrediction(
        branch_id="unchanged_zero_dist",
        horizon=key,
        desk_group="BRAIN",
        native_asset=ABSHODEH_SERIES,
        available=True,
        decision_state=decision,
        abstain_reason="" if decision != "ABSTAIN" else "NO_RANGE_EDGE",
        p10_bps=float(p10),
        p50_bps=0.0,
        p90_bps=float(p90),
        prob_up=prob_up,
        prob_range=prob_range,
        prob_down=prob_down,
        confidence=None,
        implied_abshodeh_p10_bps=float(p10),
        implied_abshodeh_p50_bps=0.0,
        implied_abshodeh_p90_bps=float(p90),
        meta={
            "empirical_n": int(len(returns)),
            "source": source,
            "lookback_days": int(lookback_days),
            "deadband_bps": deadband,
        },
    )


# ---------------------------------------------------------------------------
# Extracting baseline live branches from an orchestrator tick
# ---------------------------------------------------------------------------


def _signal_view(entry: Any) -> dict[str, Any] | None:
    """Read-only normalised view of ``PodSignal`` or mapping signal."""

    if isinstance(entry, Mapping):
        data: Mapping[str, Any] = entry
    else:
        to_dict = getattr(entry, "to_dict", None)
        if not callable(to_dict):
            return None
        try:
            data = to_dict()
        except Exception:  # noqa: BLE001 - never break on a malformed signal
            return None
    pod_name = str(data.get("pod_name") or "")
    horizon = str(data.get("horizon") or "")
    if not pod_name or not horizon:
        return None
    evidence = data.get("evidence")
    return {
        "pod_name": pod_name,
        "horizon": horizon,
        "status": str(data.get("status") or "OFFLINE"),
        "pred_bps": _safe_float(data.get("pred_bps")),
        "p10_bps": _safe_float(data.get("p10_bps")),
        "p90_bps": _safe_float(data.get("p90_bps")),
        "confidence": _safe_float(data.get("confidence")),
        "evidence": dict(evidence) if isinstance(evidence, Mapping) else {},
    }


def _signal_index(
    signals: Sequence[Any] | Mapping[Any, Any] | None,
) -> dict[tuple[str, str], dict[str, Any]]:
    """Index normalized signal views by ``(pod_name, horizon)`` (last wins)."""

    if signals is None:
        entries: Sequence[Any] = ()
    elif isinstance(signals, Mapping):
        entries = list(signals.values())
    else:
        entries = list(signals)
    index: dict[tuple[str, str], dict[str, Any]] = {}
    for entry in entries:
        view = _signal_view(entry)
        if view is None:
            continue
        index[(view["pod_name"], view["horizon"])] = view
    return index


def _view_expired(view: Mapping[str, Any], tick_epoch: int) -> bool:
    """Causal expiry check mirroring ``contracts.is_signal_expired`` for mappings."""

    evidence = view.get("evidence") or {}
    if bool(evidence.get("expired")):
        return True
    target = _opt_float(evidence.get("target_epoch"))
    if target is None or target <= 0.0:
        return False
    return float(target) <= float(int(tick_epoch))


def _branch_stub(branch_id: str, horizon: str, reason: str) -> BranchPrediction:
    """Unavailable placeholder so every canonical branch is auditable."""

    spec = EVAL_BRANCH_SPECS.get(str(branch_id)) or {}
    return BranchPrediction(
        branch_id=str(branch_id),
        horizon=str(horizon),
        desk_group=str(spec.get("desk_group") or "BRAIN"),
        native_asset=str(spec.get("native_asset") or ABSHODEH_SERIES),
        available=False,
        decision_state="ABSTAIN",
        abstain_reason=str(reason or "UNAVAILABLE"),
    )


def _decision_from_probs(
    probs: Sequence[float], threshold: float = 0.42
) -> str:
    """Pick the max-probability call, or ``ABSTAIN`` below ``threshold``."""

    up, rng, down = (float(p) for p in probs)
    best = max(up, rng, down)
    if best < float(threshold):
        return "ABSTAIN"
    if best == up:
        return "CALL_UP"
    if best == down:
        return "CALL_DOWN"
    return "CALL_RANGE"


def _ordered_band(
    p10: float | None, p50: float | None, p90: float | None
) -> tuple[float, float, float]:
    """Return ``(lo, mid, hi)`` with finite, correctly ordered bounds."""

    mid = _safe_float(p50)
    low = _safe_float(p10, mid)
    high = _safe_float(p90, mid)
    lo = min(low, high, mid)
    hi = max(low, high, mid)
    return lo, mid, hi


def _prediction_from_view(
    branch_id: str,
    horizon: str,
    view: Mapping[str, Any],
    *,
    log_convert: bool,
    meta_extra: Mapping[str, Any] | None = None,
) -> BranchPrediction:
    """Convert one live pod signal into a canonical :class:`BranchPrediction`."""

    spec = EVAL_BRANCH_SPECS.get(str(branch_id)) or {}
    native = str(spec.get("native_asset") or ABSHODEH_SERIES)
    pred = (
        simple_to_log_bps(view["pred_bps"])
        if log_convert
        else _safe_float(view["pred_bps"])
    )
    p10 = (
        simple_to_log_bps(view["p10_bps"])
        if log_convert
        else _safe_float(view["p10_bps"])
    )
    p90 = (
        simple_to_log_bps(view["p90_bps"])
        if log_convert
        else _safe_float(view["p90_bps"])
    )
    lo, mid, hi = _ordered_band(p10, pred, p90)
    probs = gaussian_event_probs(lo, mid, hi, _deadband_for(native, horizon))
    decision = _decision_from_probs(probs)
    meta: dict[str, Any] = {
        "pod_name": view["pod_name"],
        "status": view["status"],
        "log_converted": bool(log_convert),
    }
    if meta_extra:
        meta.update(dict(meta_extra))
    implied = (lo, mid, hi) if native == ABSHODEH_SERIES else (None, None, None)
    return BranchPrediction(
        branch_id=str(branch_id),
        horizon=str(horizon),
        desk_group=str(spec.get("desk_group") or "BRAIN"),
        native_asset=native,
        available=True,
        decision_state=decision,
        abstain_reason="" if decision != "ABSTAIN" else "NO_DIRECTIONAL_EDGE",
        p10_bps=lo,
        p50_bps=mid,
        p90_bps=hi,
        prob_up=probs[0],
        prob_range=probs[1],
        prob_down=probs[2],
        confidence=view["confidence"],
        implied_abshodeh_p10_bps=implied[0],
        implied_abshodeh_p50_bps=implied[1],
        implied_abshodeh_p90_bps=implied[2],
        meta=meta,
    )


def _pure_ta_view(base_view: Mapping[str, Any]) -> dict[str, Any] | None:
    """Pure-TA reference view from a pod's ``evidence`` (``None`` when absent)."""

    evidence = dict(base_view.get("evidence") or {})
    if not any(
        key in evidence
        for key in ("pure_ta_pred_bps", "pure_ta_p10_bps", "pure_ta_p90_bps")
    ):
        return None
    return {
        "pod_name": str(base_view.get("pod_name") or ""),
        "horizon": str(base_view.get("horizon") or ""),
        "status": str(base_view.get("status") or ""),
        "pred_bps": _safe_float(
            evidence.get("pure_ta_pred_bps"), base_view.get("pred_bps", 0.0)
        ),
        "p10_bps": _safe_float(
            evidence.get("pure_ta_p10_bps"), base_view.get("p10_bps", 0.0)
        ),
        "p90_bps": _safe_float(
            evidence.get("pure_ta_p90_bps"), base_view.get("p90_bps", 0.0)
        ),
        "confidence": _safe_float(
            evidence.get("pure_ta_confidence"), base_view.get("confidence", 0.0)
        ),
        "evidence": evidence,
    }


def _layer1_pack(layer1_snapshot: Mapping[str, Any], horizon: str) -> Mapping[str, Any]:
    """One horizon pack from a layer-1 snapshot (``{}`` when absent)."""

    payload = layer1_snapshot if isinstance(layer1_snapshot, Mapping) else {}
    packs = payload.get("packs")
    if isinstance(packs, Sequence) and not isinstance(packs, (str, bytes)):
        for pack in packs:
            if isinstance(pack, Mapping) and str(pack.get("horizon")) == str(horizon):
                return pack
    horizons = payload.get("horizons")
    if isinstance(horizons, Mapping):
        block = horizons.get(str(horizon))
        if isinstance(block, Mapping):
            return block
    return {}


def _layer1_market(layer1_snapshot: Mapping[str, Any]) -> Mapping[str, Any]:
    """The layer-1 ``market_snapshot`` block (``{}`` when absent)."""

    payload = layer1_snapshot if isinstance(layer1_snapshot, Mapping) else {}
    market = payload.get("market_snapshot")
    return market if isinstance(market, Mapping) else {}


def _scenario_target_bps(
    origin_toman: float, scenario: Mapping[str, Any], *keys: str
) -> float | None:
    """First positive Toman price among ``keys`` -> exact log bps vs origin."""

    for key in keys:
        value = _opt_float(scenario.get(key))
        if value is None or value <= 0.0:
            continue
        converted = log_return_bps(origin_toman, value)
        if converted is not None:
            return converted
    return None


def _target_clock_alignment_meta(
    clock: CanonicalHorizonClock, native_target: Any
) -> dict[str, Any]:
    """Canonical/native target-clock alignment metadata for V2/P2 branches."""

    meta: dict[str, Any] = {"canonical_target_epoch": int(clock.target_epoch)}
    value = _opt_float(native_target)
    if value is not None and value > 0.0:
        native_epoch = int(value)
        meta["native_target_epoch"] = native_epoch
        meta["target_clock_offset_sec"] = native_epoch - int(clock.target_epoch)
        meta["clock_aligned"] = native_epoch == int(clock.target_epoch)
    return meta


def _scenario_branch(
    layer1_snapshot: Mapping[str, Any],
    horizon: str,
    clock: CanonicalHorizonClock,
    fallback_origin_toman: float,
) -> BranchPrediction:
    """``v2_main_scenario``: ``SCENARIO_A_MAIN`` point + band + 3-way probabilities."""

    pack = _layer1_pack(layer1_snapshot, horizon)
    if not pack:
        return _branch_stub("v2_main_scenario", horizon, "NO_LAYER1_PACK")
    origin = _safe_float(pack.get("origin_abshodeh_toman"), fallback_origin_toman)
    if origin <= 0.0:
        origin = _safe_float(fallback_origin_toman)
    scenarios = pack.get("scenarios") or []
    main: Mapping[str, Any] = {}
    for item in scenarios:
        if isinstance(item, Mapping) and str(item.get("scenario_id")) == "SCENARIO_A_MAIN":
            main = item
            break
    if not main:
        return _branch_stub("v2_main_scenario", horizon, "NO_MAIN_SCENARIO")
    p50 = _scenario_target_bps(origin, main, "target_price_toman")
    if p50 is None:
        move = _opt_float(main.get("expected_move_bps"))
        p50 = None if move is None else simple_to_log_bps(move)
    if p50 is None:
        return _branch_stub("v2_main_scenario", horizon, "NO_MAIN_TARGET")
    p10 = _scenario_target_bps(
        origin, main, "band_p10_toman", "p10_price_toman", "p10_toman"
    )
    p90 = _scenario_target_bps(
        origin, main, "band_p90_toman", "p90_price_toman", "p90_toman"
    )
    up = range_p = down = 0.0
    for item in scenarios:
        if not isinstance(item, Mapping):
            continue
        probability = max(_safe_float(item.get("probability")), 0.0)
        direction = str(item.get("direction") or "RANGE").upper()
        if direction.startswith("UP"):
            up += probability
        elif direction.startswith("DOWN"):
            down += probability
        else:
            range_p += probability
    probs = normalize_probabilities([up, range_p, down])
    if not probs or sum(probs) <= 0.0:
        probs = list(
            gaussian_event_probs(
                p10 if p10 is not None else p50,
                p50,
                p90 if p90 is not None else p50,
                _deadband_for(ABSHODEH_SERIES, horizon),
            )
        )
    prob_up, prob_range, prob_down = (float(v) for v in probs)
    lo, mid, hi = _ordered_band(p10, p50, p90)
    decision = _decision_from_probs((prob_up, prob_range, prob_down), 0.42)
    meta: dict[str, Any] = _target_clock_alignment_meta(
        clock, pack.get("target_epoch")
    )
    meta.update(
        {
            "scenario_id": "SCENARIO_A_MAIN",
            "origin_abshodeh_toman": origin,
            "scenario_count": len(scenarios),
            "bubble_delta_bps": _safe_float(main.get("expected_bubble_delta_bps")),
        }
    )
    return BranchPrediction(
        branch_id="v2_main_scenario",
        horizon=horizon,
        desk_group="BRAIN",
        native_asset=ABSHODEH_SERIES,
        available=True,
        decision_state=decision,
        abstain_reason="" if decision != "ABSTAIN" else "LOW_MAX_PROB",
        p10_bps=lo,
        p50_bps=mid,
        p90_bps=hi,
        prob_up=prob_up,
        prob_range=prob_range,
        prob_down=prob_down,
        confidence=max(prob_up, prob_range, prob_down),
        implied_abshodeh_p10_bps=lo,
        implied_abshodeh_p50_bps=mid,
        implied_abshodeh_p90_bps=hi,
        meta=meta,
    )


def _p2_block(
    p2_synthesis: Mapping[str, Any] | None, horizon: str
) -> Mapping[str, Any]:
    """One horizon block from a P2 synthesis or dashboard summary."""

    if not isinstance(p2_synthesis, Mapping):
        return {}
    for key in ("horizons", "latest_by_horizon"):
        block = p2_synthesis.get(key)
        if isinstance(block, Mapping):
            entry = block.get(str(horizon))
            if isinstance(entry, Mapping):
                return entry
    direct = p2_synthesis.get(str(horizon))
    if isinstance(direct, Mapping) and (
        "p10_bps" in direct or "p50_bps" in direct or "p90_bps" in direct
    ):
        return direct
    return {}


def _p2_branch(
    p2_synthesis: Mapping[str, Any] | None,
    horizon: str,
    clock: CanonicalHorizonClock | None = None,
) -> BranchPrediction:
    """``p2_shadow``: the non-binding P2 challenger distribution (simple -> log bps)."""

    block = _p2_block(p2_synthesis, horizon)
    if not block:
        return _branch_stub("p2_shadow", horizon, "P2_UNAVAILABLE")
    p50_raw = _opt_float(block.get("p50_bps"))
    if p50_raw is None:
        return _branch_stub("p2_shadow", horizon, "P2_NO_P50")
    p10_raw = _opt_float(block.get("p10_bps"))
    p90_raw = _opt_float(block.get("p90_bps"))
    p50 = simple_to_log_bps(p50_raw)
    p10 = None if p10_raw is None else simple_to_log_bps(p10_raw)
    p90 = None if p90_raw is None else simple_to_log_bps(p90_raw)
    lo, mid, hi = _ordered_band(p10, p50, p90)
    prob_up = _opt_float(block.get("prob_up"))
    prob_range = _opt_float(block.get("prob_range"))
    prob_down = _opt_float(block.get("prob_down"))
    if prob_up is not None and prob_range is not None and prob_down is not None:
        probs = normalize_probabilities([prob_up, prob_range, prob_down])
    else:
        probs = list(
            gaussian_event_probs(lo, mid, hi, _deadband_for(ABSHODEH_SERIES, horizon))
        )
    prob_up, prob_range, prob_down = (float(v) for v in probs)
    decision = str(block.get("decision_state") or "").upper()
    if decision not in CALL_STATES:
        decision = _decision_from_probs((prob_up, prob_range, prob_down), 0.42)
    meta: dict[str, Any] = {
        "source": "p2_shadow",
        "p2_decision_state": str(block.get("decision_state") or ""),
        "p2_tick_epoch": block.get("tick_epoch"),
    }
    if clock is not None:
        meta.update(_target_clock_alignment_meta(clock, block.get("target_epoch")))
    return BranchPrediction(
        branch_id="p2_shadow",
        horizon=horizon,
        desk_group="BRAIN",
        native_asset=ABSHODEH_SERIES,
        available=True,
        decision_state=decision,
        abstain_reason="" if decision != "ABSTAIN" else "NO_DIRECTIONAL_EDGE",
        p10_bps=lo,
        p50_bps=mid,
        p90_bps=hi,
        prob_up=prob_up,
        prob_range=prob_range,
        prob_down=prob_down,
        confidence=max(prob_up, prob_range, prob_down),
        implied_abshodeh_p10_bps=lo,
        implied_abshodeh_p50_bps=mid,
        implied_abshodeh_p90_bps=hi,
        meta=meta,
    )


def extract_baseline_branches_from_tick(
    layer1_snapshot: Mapping[str, Any],
    signals: Sequence[Any] | Mapping[Any, Any] | None,
    *,
    clocks: Mapping[str, CanonicalHorizonClock],
    ohlcv_db_path: Path | str | None = None,
    p2_synthesis: Mapping[str, Any] | None = None,
    extra_branches: Sequence[BranchPrediction] = (),
) -> list[BranchPrediction]:
    """Extract every available baseline branch from one orchestrator tick.

    Strictly read-only: ``layer1_snapshot``, ``signals`` and ``p2_synthesis`` are
    never mutated. Every canonical baseline branch is emitted for every horizon
    (unavailable ones as ``available=False`` stubs) so the ledger stays auditable
    from Day 1. Caller-provided ``extra_branches`` override a same
    ``(branch_id, horizon)`` pair when later Phases 1-4B supply upgraded desks.
    """

    payload = layer1_snapshot if isinstance(layer1_snapshot, Mapping) else {}
    market = _layer1_market(payload)
    index = _signal_index(signals)
    ordered: dict[tuple[str, str], BranchPrediction] = {}

    def _put(prediction: BranchPrediction) -> None:
        ordered[(prediction.branch_id, prediction.horizon)] = prediction

    for horizon, clock in clocks.items():
        key = str(horizon)
        tick_epoch = int(clock.tick_epoch)
        pack = _layer1_pack(payload, key)
        origin_abs = _safe_float(
            pack.get("origin_abshodeh_toman"),
            _safe_float(market.get("origin_abshodeh_toman")),
        )
        # 1) Always-on empirical zero-distribution baseline.
        _put(
            build_unchanged_zero_dist_branch(
                ohlcv_db_path,
                origin_bar_epoch=clock.origin_bar_epoch,
                horizon=key,
            )
        )
        # 2) V2 price anchor (rejects stale/expired anchors).
        anchor = index.get(("price_anchor_pod", key))
        if (
            anchor is not None
            and anchor["status"] == "OK"
            and not _view_expired(anchor, tick_epoch)
        ):
            _put(
                _prediction_from_view(
                    "v2_anchor",
                    key,
                    anchor,
                    log_convert=True,
                    meta_extra=_target_clock_alignment_meta(
                        clock, (anchor.get("evidence") or {}).get("target_epoch")
                    ),
                )
            )
        else:
            _put(_branch_stub("v2_anchor", key, "SIGNAL_UNAVAILABLE_OR_EXPIRED"))
        # 3) V2 Layer-1 main scenario.
        _put(_scenario_branch(payload, key, clock, origin_abs))
        # 4) V2 no-news counterfactual meta-router signal.
        no_news = index.get(("pod_v2_no_news_baseline", key))
        if (
            no_news is not None
            and no_news["status"] == "OK"
            and not _view_expired(no_news, tick_epoch)
        ):
            _put(
                _prediction_from_view(
                    "v2_no_news_baseline",
                    key,
                    no_news,
                    log_convert=True,
                    meta_extra=_target_clock_alignment_meta(
                        clock, (no_news.get("evidence") or {}).get("target_epoch")
                    ),
                )
            )
        else:
            _put(
                _branch_stub(
                    "v2_no_news_baseline",
                    key,
                    "SIGNAL_UNAVAILABLE_OR_EXPIRED",
                )
            )
        # 5) Non-binding P2 structural challenger.
        _put(_p2_branch(p2_synthesis, key, clock))
        # 6) XAU pure TA (or the structure pod's own pure-TA evidence).
        pure_view: dict[str, Any] | None = None
        pure_signal = index.get(("structure_global_pure_ta", key))
        if (
            pure_signal is not None
            and pure_signal["status"] == "OK"
            and not _view_expired(pure_signal, tick_epoch)
        ):
            pure_view = pure_signal
        else:
            structure = index.get(("structure_global_pod", key))
            if (
                structure is not None
                and structure["status"] == "OK"
                and not _view_expired(structure, tick_epoch)
            ):
                pure_view = _pure_ta_view(structure)
        if pure_view is None:
            _put(_branch_stub("xau_pure_ta", key, "SIGNAL_UNAVAILABLE_OR_EXPIRED"))
        else:
            _put(_prediction_from_view("xau_pure_ta", key, pure_view, log_convert=True))
        # 7) XAU news-only.
        xau_news = index.get(("global_macro_news_pod", key))
        if (
            xau_news is not None
            and xau_news["status"] == "OK"
            and not _view_expired(xau_news, tick_epoch)
        ):
            evidence = xau_news.get("evidence") or {}
            _put(
                _prediction_from_view(
                    "xau_news_only",
                    key,
                    xau_news,
                    log_convert=True,
                    meta_extra={
                        "effective_score": _safe_float(
                            evidence.get("effective_score")
                        ),
                        "dominant_ladder": str(evidence.get("dominant_ladder") or ""),
                    },
                )
            )
        else:
            _put(_branch_stub("xau_news_only", key, "SIGNAL_UNAVAILABLE_OR_EXPIRED"))
        # 8) Herat pure TA (bundle forecast, pure-TA evidence preferred).
        herat = index.get(("herat_pod", key))
        herat_pure: dict[str, Any] | None = None
        if (
            herat is not None
            and herat["status"] == "OK"
            and not _view_expired(herat, tick_epoch)
        ):
            herat_pure = _pure_ta_view(herat) or herat
        if herat_pure is None:
            _put(_branch_stub("herat_pure_ta", key, "SIGNAL_UNAVAILABLE_OR_EXPIRED"))
        else:
            _put(
                _prediction_from_view(
                    "herat_pure_ta", key, herat_pure, log_convert=True
                )
            )
        # 9) Herat news-only.
        herat_news = index.get(("iran_news_pod", key))
        if (
            herat_news is not None
            and herat_news["status"] == "OK"
            and not _view_expired(herat_news, tick_epoch)
        ):
            evidence = herat_news.get("evidence") or {}
            _put(
                _prediction_from_view(
                    "herat_news_only",
                    key,
                    herat_news,
                    log_convert=True,
                    meta_extra={
                        "effective_score": _safe_float(
                            evidence.get("effective_score")
                        ),
                        "dominant_ladder": str(evidence.get("dominant_ladder") or ""),
                    },
                )
            )
        else:
            _put(_branch_stub("herat_news_only", key, "SIGNAL_UNAVAILABLE_OR_EXPIRED"))
        # 10) Bubble base (native log-bubble delta bps).
        bubble = index.get(("bubble_pod", key))
        if (
            bubble is not None
            and bubble["status"] == "OK"
            and not _view_expired(bubble, tick_epoch)
        ):
            _put(_prediction_from_view("bubble_base", key, bubble, log_convert=False))
        else:
            _put(_branch_stub("bubble_base", key, "SIGNAL_UNAVAILABLE_OR_EXPIRED"))

    # 11) Upgraded Desk / Brain / Counterfactual predictions (later Phases).
    for prediction in extra_branches or ():
        if isinstance(prediction, BranchPrediction):
            _put(prediction)
    return list(ordered.values())


# ---------------------------------------------------------------------------
# Isolated SQLite schema
# ---------------------------------------------------------------------------

_EVAL_TICKS_DDL = """
CREATE TABLE IF NOT EXISTS eval_ticks (
    tick_epoch INTEGER NOT NULL,
    horizon TEXT NOT NULL,
    schema_version TEXT NOT NULL,
    recorded_utc TEXT,
    origin_bar_epoch INTEGER NOT NULL,
    target_epoch INTEGER NOT NULL,
    tehran_date TEXT,
    event_cluster_key TEXT,
    market_regime TEXT,
    xau_state TEXT,
    herat_state TEXT,
    tehran_state TEXT,
    crosses_overnight INTEGER DEFAULT 0,
    origin_abshodeh_toman REAL,
    origin_herat_toman REAL,
    origin_xauusd REAL,
    origin_parity_toman REAL,
    origin_log_bubble_bps REAL,
    model_bundle_versions_json TEXT,
    tags_json TEXT,
    PRIMARY KEY (tick_epoch, horizon)
);

CREATE INDEX IF NOT EXISTS idx_eval_ticks_target
    ON eval_ticks(target_epoch DESC);
"""

_EVAL_BRANCH_PREDICTIONS_DDL = """
CREATE TABLE IF NOT EXISTS eval_branch_predictions (
    tick_epoch INTEGER NOT NULL,
    horizon TEXT NOT NULL,
    branch_id TEXT NOT NULL,
    desk_group TEXT,
    native_asset TEXT,
    available INTEGER DEFAULT 1,
    decision_state TEXT,
    abstain_reason TEXT,
    p10_bps REAL,
    p50_bps REAL,
    p90_bps REAL,
    prob_up REAL,
    prob_range REAL,
    prob_down REAL,
    confidence REAL,
    implied_abshodeh_p10_bps REAL,
    implied_abshodeh_p50_bps REAL,
    implied_abshodeh_p90_bps REAL,
    meta_json TEXT,
    PRIMARY KEY (tick_epoch, horizon, branch_id)
);

CREATE INDEX IF NOT EXISTS idx_eval_branch_preds_branch
    ON eval_branch_predictions(branch_id, horizon, tick_epoch DESC);
"""

_EVAL_OUTCOMES_DDL = """
CREATE TABLE IF NOT EXISTS eval_outcomes (
    tick_epoch INTEGER NOT NULL,
    horizon TEXT NOT NULL,
    origin_bar_epoch INTEGER,
    target_epoch INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING',
    settled_epoch INTEGER,
    abshodeh_status TEXT DEFAULT 'PENDING',
    herat_status TEXT DEFAULT 'PENDING',
    xau_status TEXT DEFAULT 'PENDING',
    bubble_status TEXT DEFAULT 'PENDING',
    matched_abshodeh_bar_epoch INTEGER,
    actual_abshodeh_toman REAL,
    actual_abshodeh_log_bps REAL,
    abshodeh_event TEXT,
    matched_herat_bar_epoch INTEGER,
    actual_herat_toman REAL,
    actual_herat_log_bps REAL,
    herat_event TEXT,
    matched_xau_bar_epoch INTEGER,
    actual_xauusd REAL,
    actual_xau_log_bps REAL,
    xau_event TEXT,
    actual_log_bubble_bps REAL,
    actual_delta_log_bubble_bps REAL,
    bubble_event TEXT,
    PRIMARY KEY (tick_epoch, horizon)
);

CREATE INDEX IF NOT EXISTS idx_eval_outcomes_status
    ON eval_outcomes(status, target_epoch);
"""

_EVAL_BRANCH_SCORES_DDL = """
CREATE TABLE IF NOT EXISTS eval_branch_scores (
    tick_epoch INTEGER NOT NULL,
    horizon TEXT NOT NULL,
    branch_id TEXT NOT NULL,
    desk_group TEXT,
    native_asset TEXT,
    tehran_date TEXT,
    event_cluster_key TEXT,
    settled_epoch INTEGER,
    native_actual_bps REAL,
    native_err_bps REAL,
    native_winkler_80_bps REAL,
    native_in_band_80 INTEGER,
    native_event_brier REAL,
    native_actual_event TEXT,
    decision_state TEXT,
    called_hit INTEGER,
    abstained INTEGER,
    abshodeh_err_bps REAL,
    abshodeh_err_delta_vs_unchanged_bps REAL,
    PRIMARY KEY (tick_epoch, horizon, branch_id)
);

CREATE INDEX IF NOT EXISTS idx_eval_branch_scores_lookup
    ON eval_branch_scores(branch_id, horizon, tick_epoch DESC);
"""

_EVAL_SCHEMA_DDL = (
    _EVAL_TICKS_DDL
    + _EVAL_BRANCH_PREDICTIONS_DDL
    + _EVAL_OUTCOMES_DDL
    + _EVAL_BRANCH_SCORES_DDL
)

_TICK_COLUMNS: tuple[str, ...] = (
    "tick_epoch",
    "horizon",
    "schema_version",
    "recorded_utc",
    "origin_bar_epoch",
    "target_epoch",
    "tehran_date",
    "event_cluster_key",
    "market_regime",
    "xau_state",
    "herat_state",
    "tehran_state",
    "crosses_overnight",
    "origin_abshodeh_toman",
    "origin_herat_toman",
    "origin_xauusd",
    "origin_parity_toman",
    "origin_log_bubble_bps",
    "model_bundle_versions_json",
    "tags_json",
)

_BRANCH_COLUMNS: tuple[str, ...] = (
    "tick_epoch",
    "horizon",
    "branch_id",
    "desk_group",
    "native_asset",
    "available",
    "decision_state",
    "abstain_reason",
    "p10_bps",
    "p50_bps",
    "p90_bps",
    "prob_up",
    "prob_range",
    "prob_down",
    "confidence",
    "implied_abshodeh_p10_bps",
    "implied_abshodeh_p50_bps",
    "implied_abshodeh_p90_bps",
    "meta_json",
)

_SCORE_COLUMNS: tuple[str, ...] = (
    "tick_epoch",
    "horizon",
    "branch_id",
    "desk_group",
    "native_asset",
    "tehran_date",
    "event_cluster_key",
    "settled_epoch",
    "native_actual_bps",
    "native_err_bps",
    "native_winkler_80_bps",
    "native_in_band_80",
    "native_event_brier",
    "native_actual_event",
    "decision_state",
    "called_hit",
    "abstained",
    "abshodeh_err_bps",
    "abshodeh_err_delta_vs_unchanged_bps",
)

_OUTCOME_ASSET_STATUS: dict[str, str] = {
    ABSHODEH_SERIES: "abshodeh_status",
    HERAT_SERIES: "herat_status",
    XAU_SERIES: "xau_status",
    LOG_BUBBLE_ASSET: "bubble_status",
}

_OUTCOME_ASSET_ACTUAL: dict[str, str] = {
    ABSHODEH_SERIES: "actual_abshodeh_log_bps",
    HERAT_SERIES: "actual_herat_log_bps",
    XAU_SERIES: "actual_xau_log_bps",
    LOG_BUBBLE_ASSET: "actual_delta_log_bubble_bps",
}

_OUTCOME_ASSET_EVENT: dict[str, str] = {
    ABSHODEH_SERIES: "abshodeh_event",
    HERAT_SERIES: "herat_event",
    XAU_SERIES: "xau_event",
    LOG_BUBBLE_ASSET: "bubble_event",
}


# ---------------------------------------------------------------------------
# The isolated evaluation ledger store
# ---------------------------------------------------------------------------


class EvalLedgerStore:
    """Isolated SQLite ledger for the unified parallel evaluation."""

    def __init__(self, db_path: Path | str = DEFAULT_V3_EVAL_LEDGER_DB) -> None:
        self.db_path = Path(db_path)

    def _connect(self) -> sqlite3.Connection:
        """Writable connection (WAL) with the V3 eval schema guaranteed."""

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(_EVAL_SCHEMA_DDL)
        conn.commit()
        return conn

    def init_schema(self) -> None:
        """Create the isolated evaluation tables (idempotent)."""

        conn = self._connect()
        conn.close()

    def record_tick_predictions(
        self,
        *,
        tick_epoch: int,
        clocks: Mapping[str, CanonicalHorizonClock],
        branches: Sequence[BranchPrediction],
        origin: Mapping[str, Any] | None = None,
        market_regime: str = "",
        model_bundle_versions: Mapping[str, Any] | None = None,
        tags: Mapping[str, Any] | None = None,
        schema_version: str = EVAL_LEDGER_SCHEMA_VERSION,
    ) -> int:
        """Record one tick's canonical clocks + branch predictions (idempotent)."""

        tick = int(tick_epoch)
        origin_block: Mapping[str, Any] = (
            origin if isinstance(origin, Mapping) else {}
        )
        absh = _opt_float(origin_block.get("origin_abshodeh_toman"))
        herat = _opt_float(origin_block.get("origin_herat_toman"))
        xau = _opt_float(origin_block.get("origin_xauusd"))
        parity = _opt_float(origin_block.get("origin_parity_toman"))
        if (parity is None or parity <= 0.0) and xau and herat:
            parity = xau * herat * MESGHAL_PER_OUNCE_FACTOR
        log_bubble = _opt_float(origin_block.get("origin_log_bubble_bps"))
        if log_bubble is None and absh and xau and herat:
            log_bubble = log_bubble_bps(absh, xau, herat)
        versions_json = json.dumps(
            dict(model_bundle_versions or {}), ensure_ascii=False, sort_keys=True
        )
        tags_json = json.dumps(
            dict(tags or {}), ensure_ascii=False, sort_keys=True
        )
        by_horizon: dict[str, list[BranchPrediction]] = {}
        for prediction in branches or ():
            if isinstance(prediction, BranchPrediction):
                by_horizon.setdefault(str(prediction.horizon), []).append(
                    prediction
                )
        tick_columns = ",".join(_TICK_COLUMNS)
        tick_placeholders = ",".join("?" * len(_TICK_COLUMNS))
        branch_columns = ",".join(_BRANCH_COLUMNS)
        branch_placeholders = ",".join("?" * len(_BRANCH_COLUMNS))
        inserted = 0
        conn = self._connect()
        try:
            for horizon, clock in clocks.items():
                key = str(horizon)
                tick_row = {
                    "tick_epoch": tick,
                    "horizon": key,
                    "schema_version": str(schema_version),
                    "recorded_utc": _utc_iso(tick),
                    "origin_bar_epoch": int(clock.origin_bar_epoch),
                    "target_epoch": int(clock.target_epoch),
                    "tehran_date": str(clock.tehran_date),
                    "event_cluster_key": clock.cluster_key(),
                    "market_regime": str(market_regime or ""),
                    "xau_state": str(clock.xau_state),
                    "herat_state": str(clock.herat_state),
                    "tehran_state": str(clock.tehran_state),
                    "crosses_overnight": 1 if clock.crosses_overnight else 0,
                    "origin_abshodeh_toman": absh,
                    "origin_herat_toman": herat,
                    "origin_xauusd": xau,
                    "origin_parity_toman": parity,
                    "origin_log_bubble_bps": log_bubble,
                    "model_bundle_versions_json": versions_json,
                    "tags_json": tags_json,
                }
                # Settled rows are immutable: never rewrite their origin columns
                # (or any branch prediction) on a later duplicate tick write.
                existing_outcome = conn.execute(
                    "SELECT * FROM eval_outcomes WHERE tick_epoch = ? AND horizon = ?",
                    (tick, key),
                ).fetchone()
                settled_assets: set[str] = set()
                row_settled = False
                if existing_outcome is not None:
                    for asset, status_column in _OUTCOME_ASSET_STATUS.items():
                        if str(existing_outcome[status_column] or "") == "SETTLED":
                            settled_assets.add(asset)
                    row_settled = bool(settled_assets) or str(
                        existing_outcome["status"] or "PENDING"
                    ) != "PENDING"
                existing_score_branches = {
                    str(score_row["branch_id"])
                    for score_row in conn.execute(
                        "SELECT branch_id FROM eval_branch_scores "
                        "WHERE tick_epoch = ? AND horizon = ?",
                        (tick, key),
                    ).fetchall()
                }
                tick_insert = "INSERT OR IGNORE" if row_settled else "INSERT OR REPLACE"
                conn.execute(
                    f"{tick_insert} INTO eval_ticks ({tick_columns}) "
                    f"VALUES ({tick_placeholders})",
                    tuple(tick_row[column] for column in _TICK_COLUMNS),
                )
                conn.execute(
                    """
                    INSERT OR IGNORE INTO eval_outcomes
                        (tick_epoch, horizon, origin_bar_epoch, target_epoch,
                         status, abshodeh_status, herat_status, xau_status,
                         bubble_status)
                    VALUES (?, ?, ?, ?, 'PENDING', 'PENDING', 'PENDING',
                            'PENDING', 'PENDING')
                    """,
                    (
                        tick,
                        key,
                        int(clock.origin_bar_epoch),
                        int(clock.target_epoch),
                    ),
                )
                for prediction in by_horizon.get(key, []):
                    if (
                        str(prediction.branch_id) in existing_score_branches
                        or str(prediction.native_asset) in settled_assets
                    ):
                        # Settled prediction/score pair: never desync it.
                        continue
                    branch_row = {
                        "tick_epoch": tick,
                        "horizon": key,
                        "branch_id": str(prediction.branch_id),
                        "desk_group": str(prediction.desk_group),
                        "native_asset": str(prediction.native_asset),
                        "available": 1 if prediction.available else 0,
                        "decision_state": str(prediction.decision_state),
                        "abstain_reason": str(prediction.abstain_reason),
                        "p10_bps": _opt_float(prediction.p10_bps),
                        "p50_bps": _opt_float(prediction.p50_bps),
                        "p90_bps": _opt_float(prediction.p90_bps),
                        "prob_up": _opt_float(prediction.prob_up),
                        "prob_range": _opt_float(prediction.prob_range),
                        "prob_down": _opt_float(prediction.prob_down),
                        "confidence": _opt_float(prediction.confidence),
                        "implied_abshodeh_p10_bps": _opt_float(
                            prediction.implied_abshodeh_p10_bps
                        ),
                        "implied_abshodeh_p50_bps": _opt_float(
                            prediction.implied_abshodeh_p50_bps
                        ),
                        "implied_abshodeh_p90_bps": _opt_float(
                            prediction.implied_abshodeh_p90_bps
                        ),
                        "meta_json": json.dumps(
                            dict(prediction.meta or {}),
                            ensure_ascii=False,
                            sort_keys=True,
                            default=str,
                        ),
                    }
                    conn.execute(
                        f"INSERT OR REPLACE INTO eval_branch_predictions "
                        f"({branch_columns}) VALUES ({branch_placeholders})",
                        tuple(branch_row[column] for column in _BRANCH_COLUMNS),
                    )
                    inserted += 1
            conn.commit()
        finally:
            conn.close()
        return inserted

    @staticmethod
    def _load_settlement_bars(
        ohlcv_db_path: Path | str,
        pending: Sequence[sqlite3.Row],
        now_ts: int,
    ) -> dict[str, tuple[list[int], list[float]]]:
        """Closed 5m bars for all four native assets over the pending window."""

        empty: dict[str, tuple[list[int], list[float]]] = {
            series: ([], []) for series in (ABSHODEH_SERIES, HERAT_SERIES, XAU_SERIES)
        }
        if not pending:
            return empty
        path = Path(ohlcv_db_path)
        if not path.exists():
            return empty
        conn = _open_readonly_sqlite(path)
        if conn is None:
            return empty
        targets = [int(row["target_epoch"]) for row in pending]
        window_lo = min(targets) - 7_200
        window_hi = min(
            int(now_ts),
            max(targets) + EVAL_SETTLE_TOLERANCE_SEC + EVAL_BAR_SHIFT_5M_SEC,
        )
        try:
            return {
                series: _load_closed_bars(
                    conn, series, start_epoch=window_lo, tick_epoch=window_hi
                )
                for series in (ABSHODEH_SERIES, HERAT_SERIES, XAU_SERIES)
            }
        finally:
            conn.close()

    def settle_matured_outcomes(
        self,
        ohlcv_db_path: Path | str,
        *,
        now_epoch: int | None = None,
    ) -> dict[str, int]:
        """Causally settle matured outcomes on strictly post-target 5m bars.

        Returns ``{"outcomes_updated": int, "branch_scores_written": int}``.
        """

        now_ts = int(now_epoch if now_epoch is not None else time.time())
        result = {"outcomes_updated": 0, "branch_scores_written": 0}
        if not self.db_path.exists():
            return result
        conn = self._connect()
        try:
            pending = conn.execute(
                """
                SELECT o.*, t.crosses_overnight, t.xau_state, t.herat_state,
                       t.tehran_state, t.tehran_date, t.event_cluster_key,
                       t.origin_bar_epoch AS tick_origin_bar_epoch,
                       t.origin_abshodeh_toman, t.origin_herat_toman,
                       t.origin_xauusd, t.origin_log_bubble_bps
                FROM eval_outcomes o
                JOIN eval_ticks t
                  ON t.tick_epoch = o.tick_epoch AND t.horizon = o.horizon
                WHERE o.status = 'PENDING' AND o.target_epoch <= ?
                ORDER BY o.target_epoch ASC
                LIMIT 400
                """,
                (now_ts - EVAL_BAR_SHIFT_5M_SEC,),
            ).fetchall()
            if not pending:
                return result
            bars = self._load_settlement_bars(ohlcv_db_path, pending, now_ts)
            for row in pending:
                self._settle_row(conn, row, bars, now_ts, result)
            conn.commit()
        finally:
            conn.close()
        return result

    def _settle_row(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        bars: Mapping[str, tuple[list[int], list[float]]],
        now_ts: int,
        result: dict[str, int],
    ) -> None:
        """Resolve the four native asset statuses for one matured outcome row."""

        tick = int(row["tick_epoch"])
        horizon = str(row["horizon"])
        target = int(row["target_epoch"])
        assets = (ABSHODEH_SERIES, HERAT_SERIES, XAU_SERIES, LOG_BUBBLE_ASSET)
        old = {
            asset: str(row[_OUTCOME_ASSET_STATUS[asset]] or "PENDING")
            for asset in assets
        }
        new = dict(old)
        updates: dict[str, Any] = {}

        origin_abs = _opt_float(row["origin_abshodeh_toman"])
        origin_herat = _opt_float(row["origin_herat_toman"])
        origin_xau = _opt_float(row["origin_xauusd"])
        origin_bubble = _opt_float(row["origin_log_bubble_bps"])
        crosses = bool(row["crosses_overnight"])
        xau_state = str(row["xau_state"] or "")
        herat_state = str(row["herat_state"] or "")
        tehran_state = str(row["tehran_state"] or "")

        abs_epochs, abs_closes = bars.get(ABSHODEH_SERIES, ([], []))
        herat_epochs, herat_closes = bars.get(HERAT_SERIES, ([], []))
        xau_epochs, xau_closes = bars.get(XAU_SERIES, ([], []))

        absh_price = _opt_float(row["actual_abshodeh_toman"])
        absh_ret = _opt_float(row["actual_abshodeh_log_bps"])
        herat_price = _opt_float(row["actual_herat_toman"])
        herat_ret = _opt_float(row["actual_herat_log_bps"])
        xau_price = _opt_float(row["actual_xauusd"])
        xau_ret = _opt_float(row["actual_xau_log_bps"])

        # ---- Abshodeh (Tehran bazaar; overnight horizons never settle) -----
        if old[ABSHODEH_SERIES] == "PENDING":
            if crosses or tehran_state != "OPEN":
                new[ABSHODEH_SERIES] = "MARKET_CLOSED"
            else:
                match = _match_post_target(abs_epochs, abs_closes, target)
                ret = (
                    None
                    if match is None
                    else log_return_bps(origin_abs, match[1])
                )
                if match is not None and ret is not None:
                    new[ABSHODEH_SERIES] = "SETTLED"
                    absh_price, absh_ret = match[1], ret
                    updates.update(
                        {
                            "matched_abshodeh_bar_epoch": match[0],
                            "actual_abshodeh_toman": match[1],
                            "actual_abshodeh_log_bps": ret,
                            "abshodeh_event": classify_realized_event(
                                ret, _deadband_for(ABSHODEH_SERIES, horizon)
                            ),
                        }
                    )
                elif now_ts - target > EVAL_NO_DATA_AFTER_SEC:
                    new[ABSHODEH_SERIES] = "NO_DATA"

        # ---- Herat ---------------------------------------------------------
        if old[HERAT_SERIES] == "PENDING":
            if crosses or herat_state == "CLOSED_FULL_HORIZON":
                new[HERAT_SERIES] = "MARKET_CLOSED"
            else:
                match = _match_post_target(herat_epochs, herat_closes, target)
                ret = (
                    None
                    if match is None
                    else log_return_bps(origin_herat, match[1])
                )
                if match is not None and ret is not None:
                    new[HERAT_SERIES] = "SETTLED"
                    herat_price, herat_ret = match[1], ret
                    updates.update(
                        {
                            "matched_herat_bar_epoch": match[0],
                            "actual_herat_toman": match[1],
                            "actual_herat_log_bps": ret,
                            "herat_event": classify_realized_event(
                                ret, _deadband_for(HERAT_SERIES, horizon)
                            ),
                        }
                    )
                elif now_ts - target > EVAL_NO_DATA_AFTER_SEC:
                    new[HERAT_SERIES] = "NO_DATA"

        # ---- XAU (global OTC; settles even while Tehran sleeps) ------------
        if old[XAU_SERIES] == "PENDING":
            if xau_state == "CLOSED_FULL_HORIZON":
                new[XAU_SERIES] = "MARKET_CLOSED"
            else:
                match = _match_post_target(xau_epochs, xau_closes, target)
                ret = (
                    None
                    if match is None
                    else log_return_bps(origin_xau, match[1])
                )
                if match is not None and ret is not None:
                    new[XAU_SERIES] = "SETTLED"
                    xau_price, xau_ret = match[1], ret
                    updates.update(
                        {
                            "matched_xau_bar_epoch": match[0],
                            "actual_xauusd": match[1],
                            "actual_xau_log_bps": ret,
                            "xau_event": classify_realized_event(
                                ret, _deadband_for(XAU_SERIES, horizon)
                            ),
                        }
                    )
                elif now_ts - target > EVAL_NO_DATA_AFTER_SEC:
                    new[XAU_SERIES] = "NO_DATA"

        # ---- Bubble (needs Abshodeh + Herat, and XAU unless fully closed) --
        if old[LOG_BUBBLE_ASSET] == "PENDING":
            absh_ep = updates.get(
                "matched_abshodeh_bar_epoch", row["matched_abshodeh_bar_epoch"]
            )
            herat_ep = updates.get(
                "matched_herat_bar_epoch", row["matched_herat_bar_epoch"]
            )
            xau_ep = updates.get("matched_xau_bar_epoch", row["matched_xau_bar_epoch"])
            legs_settled = (
                new[ABSHODEH_SERIES] == "SETTLED"
                and new[HERAT_SERIES] == "SETTLED"
                and (
                    new[XAU_SERIES] == "SETTLED"
                    or xau_state == "CLOSED_FULL_HORIZON"
                )
            )
            # A synchronous 3-leg bubble is only valid on the exact same closed
            # bar instant for every open leg. Mismatched first-post-target bars
            # (e.g. Abshodeh at ``target`` and Herat at ``target + 600``) are
            # immutable and can never re-match, so they must never SETTLE.
            legs_synced = (
                legs_settled
                and absh_ep is not None
                and herat_ep is not None
                and int(absh_ep) == int(herat_ep)
                and (
                    xau_state == "CLOSED_FULL_HORIZON"
                    or (xau_ep is not None and int(xau_ep) == int(absh_ep))
                )
            )
            if (
                new[ABSHODEH_SERIES] == "MARKET_CLOSED"
                or new[HERAT_SERIES] == "MARKET_CLOSED"
            ):
                new[LOG_BUBBLE_ASSET] = "MARKET_CLOSED"
            elif (
                new[ABSHODEH_SERIES] == "NO_DATA"
                or new[HERAT_SERIES] == "NO_DATA"
                or new[XAU_SERIES] == "NO_DATA"
            ):
                new[LOG_BUBBLE_ASSET] = "NO_DATA"
            elif legs_synced:
                eff_xau = (
                    xau_price if new[XAU_SERIES] == "SETTLED" else origin_xau
                )
                level = None
                if absh_price and eff_xau and herat_price:
                    level = log_bubble_bps(absh_price, eff_xau, herat_price)
                if origin_bubble is None or level is None:
                    new[LOG_BUBBLE_ASSET] = "NO_DATA"
                else:
                    delta = level - origin_bubble
                    new[LOG_BUBBLE_ASSET] = "SETTLED"
                    updates.update(
                        {
                            "actual_log_bubble_bps": level,
                            "actual_delta_log_bubble_bps": delta,
                            "bubble_event": classify_realized_event(
                                delta, _deadband_for(LOG_BUBBLE_ASSET, horizon)
                            ),
                        }
                    )
            elif legs_settled:
                # Every open leg settled on a different immutable bar instant:
                # finalize the row cleanly instead of looping in PENDING.
                new[LOG_BUBBLE_ASSET] = "NO_DATA"
            elif now_ts - target > EVAL_NO_DATA_AFTER_SEC:
                new[LOG_BUBBLE_ASSET] = "NO_DATA"

        # ---- Persist only what actually changed ---------------------------
        for asset in assets:
            if new[asset] != old[asset]:
                updates[_OUTCOME_ASSET_STATUS[asset]] = new[asset]
        statuses = [new[asset] for asset in assets]
        if "PENDING" in statuses:
            top_status = "PENDING"
        elif "SETTLED" in statuses:
            top_status = "SETTLED"
        elif all(status == "MARKET_CLOSED" for status in statuses):
            top_status = "MARKET_CLOSED"
        else:
            top_status = "NO_DATA"
        if top_status != str(row["status"] or "PENDING"):
            updates["status"] = top_status
            updates["settled_epoch"] = now_ts
        if not updates:
            return
        assignments = ", ".join(f"{column} = ?" for column in updates)
        conn.execute(
            f"UPDATE eval_outcomes SET {assignments} "
            f"WHERE tick_epoch = ? AND horizon = ?",
            (*updates.values(), tick, horizon),
        )
        result["outcomes_updated"] += 1

        newly_settled = {
            asset
            for asset in assets
            if old[asset] != "SETTLED" and new[asset] == "SETTLED"
        }
        if not newly_settled:
            return
        full = conn.execute(
            "SELECT * FROM eval_outcomes WHERE tick_epoch = ? AND horizon = ?",
            (tick, horizon),
        ).fetchone()
        if full is None:
            return
        settled: dict[str, tuple[float, str]] = {}
        for asset in assets:
            if str(full[_OUTCOME_ASSET_STATUS[asset]] or "") != "SETTLED":
                continue
            actual = _opt_float(full[_OUTCOME_ASSET_ACTUAL[asset]])
            if actual is None:
                continue
            event = str(full[_OUTCOME_ASSET_EVENT[asset]] or "RANGE")
            settled[asset] = (actual, event)
        if not settled:
            return
        self._score_branches(
            conn,
            tick,
            horizon,
            settled,
            newly_settled,
            str(row["tehran_date"] or ""),
            str(row["event_cluster_key"] or ""),
            now_ts,
            result,
        )

    def _score_branches(
        self,
        conn: sqlite3.Connection,
        tick_epoch: int,
        horizon: str,
        settled: Mapping[str, tuple[float, str]],
        newly_settled: set[str],
        tehran_date: str,
        event_cluster_key: str,
        now_ts: int,
        result: dict[str, int],
    ) -> None:
        """Score available branches whose native asset newly settled (no double-write)."""

        abshodeh_actual = settled.get(ABSHODEH_SERIES, (None, ""))[0]
        baseline_row = conn.execute(
            """
            SELECT native_err_bps FROM eval_branch_scores
            WHERE tick_epoch = ? AND horizon = ?
              AND branch_id = 'unchanged_zero_dist'
            """,
            (int(tick_epoch), str(horizon)),
        ).fetchone()
        baseline_err = (
            _opt_float(baseline_row["native_err_bps"])
            if baseline_row is not None
            else None
        )
        predictions = conn.execute(
            """
            SELECT * FROM eval_branch_predictions
            WHERE tick_epoch = ? AND horizon = ? AND available = 1
            """,
            (int(tick_epoch), str(horizon)),
        ).fetchall()
        ordered = sorted(
            predictions,
            key=lambda item: (
                0 if str(item["branch_id"]) == "unchanged_zero_dist" else 1
            ),
        )
        columns = ",".join(_SCORE_COLUMNS)
        placeholders = ",".join("?" * len(_SCORE_COLUMNS))
        for prediction in ordered:
            native = str(prediction["native_asset"] or "")
            if native not in settled:
                continue
            needs_implied_backfill = (
                ABSHODEH_SERIES in newly_settled
                and native != ABSHODEH_SERIES
                and _opt_float(prediction["implied_abshodeh_p50_bps"]) is not None
            )
            if native not in newly_settled and not needs_implied_backfill:
                continue
            actual_bps, actual_event = settled[native]
            p50 = _opt_float(prediction["p50_bps"])
            if p50 is None:
                continue
            p10 = _opt_float(prediction["p10_bps"])
            p90 = _opt_float(prediction["p90_bps"])
            err = abs(p50 - actual_bps)
            has_band = p10 is not None and p90 is not None
            winkler = (
                winkler_80_score(p10, p90, actual_bps) if has_band else None
            )
            in_band = (
                (
                    1
                    if min(p10, p90) <= actual_bps <= max(p10, p90)
                    else 0
                )
                if has_band
                else None
            )
            prob_up = _opt_float(prediction["prob_up"])
            prob_range = _opt_float(prediction["prob_range"])
            prob_down = _opt_float(prediction["prob_down"])
            brier = (
                event_brier_score(prob_up, prob_range, prob_down, actual_event)
                if prob_up is not None
                and prob_range is not None
                and prob_down is not None
                else None
            )
            decision = str(prediction["decision_state"] or "ABSTAIN")
            if decision == "CALL_UP":
                called_hit: int | None = 1 if actual_event == "UP" else 0
            elif decision == "CALL_DOWN":
                called_hit = 1 if actual_event == "DOWN" else 0
            elif decision == "CALL_RANGE":
                called_hit = 1 if actual_event == "RANGE" else 0
            else:
                called_hit = None
            absh_err: float | None = None
            absh_delta: float | None = None
            if abshodeh_actual is not None:
                implied = _opt_float(prediction["implied_abshodeh_p50_bps"])
                if implied is None and native == ABSHODEH_SERIES:
                    implied = p50
                if implied is not None:
                    absh_err = abs(implied - abshodeh_actual)
                    base = (
                        baseline_err
                        if baseline_err is not None
                        else abs(abshodeh_actual)
                    )
                    absh_delta = absh_err - base
            branch_id = str(prediction["branch_id"])
            values = {
                "tick_epoch": int(tick_epoch),
                "horizon": str(horizon),
                "branch_id": branch_id,
                "desk_group": str(prediction["desk_group"] or ""),
                "native_asset": native,
                "tehran_date": str(tehran_date),
                "event_cluster_key": str(event_cluster_key),
                "settled_epoch": int(now_ts),
                "native_actual_bps": float(actual_bps),
                "native_err_bps": float(err),
                "native_winkler_80_bps": winkler,
                "native_in_band_80": in_band,
                "native_event_brier": brier,
                "native_actual_event": str(actual_event),
                "decision_state": decision,
                "called_hit": called_hit,
                "abstained": 1 if decision == "ABSTAIN" else 0,
                "abshodeh_err_bps": absh_err,
                "abshodeh_err_delta_vs_unchanged_bps": absh_delta,
            }
            conn.execute(
                f"INSERT OR REPLACE INTO eval_branch_scores ({columns}) "
                f"VALUES ({placeholders})",
                tuple(values[column] for column in _SCORE_COLUMNS),
            )
            result["branch_scores_written"] += 1
            if branch_id == "unchanged_zero_dist" and native == ABSHODEH_SERIES:
                baseline_err = err

    def compare_branches_matched(
        self,
        branch_a: str,
        branch_b: str,
        *,
        horizon: str | None = None,
        lookback_days: int = 30,
        as_of_epoch: int | None = None,
        n_boot: int = EVAL_DEFAULT_BOOTSTRAP_SAMPLES,
    ) -> dict[str, Any]:
        """Inner-join two branches on exact ``(tick_epoch, horizon)`` pairs."""

        as_of = int(as_of_epoch if as_of_epoch is not None else time.time())
        since = as_of - max(int(lookback_days), 1) * 86_400
        summary: dict[str, Any] = {
            "branch_a": str(branch_a),
            "branch_b": str(branch_b),
            "horizon": horizon,
            "n_matched": 0,
            "n_clusters": 0,
            "mae_a": None,
            "mae_b": None,
            "delta_mae_bps": None,
            "delta_mae_ci95": (None, None),
            "delta_winkler_80_bps": None,
            "delta_winkler_ci95": (None, None),
            "delta_brier": None,
            "delta_brier_ci95": (None, None),
            "significant_mae_improvement": False,
        }
        conn = _open_readonly_sqlite(self.db_path)
        if conn is None:
            return summary
        sql = """
            SELECT a.tick_epoch AS tick_epoch,
                   a.horizon AS horizon,
                   a.event_cluster_key AS cluster_key,
                   a.native_err_bps AS err_a,
                   b.native_err_bps AS err_b,
                   a.native_winkler_80_bps AS wink_a,
                   b.native_winkler_80_bps AS wink_b,
                   a.native_event_brier AS brier_a,
                   b.native_event_brier AS brier_b
            FROM eval_branch_scores a
            JOIN eval_branch_scores b
              ON b.tick_epoch = a.tick_epoch AND b.horizon = a.horizon
            WHERE a.branch_id = ? AND b.branch_id = ?
              AND a.settled_epoch >= ? AND a.settled_epoch <= ?
              AND b.settled_epoch >= ? AND b.settled_epoch <= ?
        """
        params: list[Any] = [str(branch_a), str(branch_b), since, as_of, since, as_of]
        if horizon:
            sql += " AND a.horizon = ?"
            params.append(str(horizon))
        try:
            rows = conn.execute(sql, tuple(params)).fetchall()
        except sqlite3.Error:
            return summary
        finally:
            conn.close()
        err_pairs = [
            row
            for row in rows
            if _opt_float(row["err_a"]) is not None
            and _opt_float(row["err_b"]) is not None
        ]
        if not err_pairs:
            return summary

        def _delta_block(key_a: str, key_b: str) -> tuple[float | None, tuple[Any, Any]]:
            grouped: dict[str, list[float]] = {}
            diffs: list[float] = []
            for row in rows:
                value_a = _opt_float(row[key_a])
                value_b = _opt_float(row[key_b])
                if value_a is None or value_b is None:
                    continue
                delta = value_a - value_b
                diffs.append(delta)
                grouped.setdefault(
                    str(row["cluster_key"] or ""), []
                ).append(delta)
            if not diffs:
                return None, (None, None)
            return (
                sum(diffs) / len(diffs),
                block_bootstrap_ci(grouped, n_boot=n_boot),
            )

        mae_a = sum(_opt_float(row["err_a"]) for row in err_pairs) / len(err_pairs)
        mae_b = sum(_opt_float(row["err_b"]) for row in err_pairs) / len(err_pairs)
        clusters = {
            str(row["cluster_key"] or "")
            for row in err_pairs
            if str(row["cluster_key"] or "")
        }
        delta_mae, delta_mae_ci = _delta_block("err_a", "err_b")
        delta_winkler, delta_winkler_ci = _delta_block("wink_a", "wink_b")
        delta_brier, delta_brier_ci = _delta_block("brier_a", "brier_b")
        n_clusters = len(clusters)
        summary.update(
            {
                "n_matched": len(err_pairs),
                "n_clusters": n_clusters,
                "mae_a": round(float(mae_a), 4),
                "mae_b": round(float(mae_b), 4),
                "delta_mae_bps": (
                    None if delta_mae is None else round(float(delta_mae), 4)
                ),
                "delta_mae_ci95": delta_mae_ci,
                "delta_winkler_80_bps": (
                    None
                    if delta_winkler is None
                    else round(float(delta_winkler), 4)
                ),
                "delta_winkler_ci95": delta_winkler_ci,
                "delta_brier": (
                    None if delta_brier is None else round(float(delta_brier), 6)
                ),
                "delta_brier_ci95": delta_brier_ci,
                "significant_mae_improvement": bool(
                    delta_mae_ci[1] is not None
                    and float(delta_mae_ci[1]) < 0.0
                    and n_clusters >= 5
                ),
            }
        )
        return summary

    def compute_scoreboard(
        self,
        *,
        lookback_days: int = 30,
        as_of_epoch: int | None = None,
        n_boot: int = EVAL_DEFAULT_BOOTSTRAP_SAMPLES,
    ) -> dict[str, Any]:
        """Per-branch, per-horizon proper scores + clustered CIs + pairwise deltas."""

        as_of = int(as_of_epoch if as_of_epoch is not None else time.time())
        since = as_of - max(int(lookback_days), 1) * 86_400
        empty = _empty_scoreboard(as_of, lookback_days)
        conn = _open_readonly_sqlite(self.db_path)
        if conn is None:
            return empty
        try:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' "
                "AND name = 'eval_branch_scores'"
            ).fetchone()
            if exists is None:
                return empty
            rows = conn.execute(
                """
                SELECT s.*, p.prob_up AS pred_prob_up,
                       p.prob_range AS pred_prob_range,
                       p.prob_down AS pred_prob_down
                FROM eval_branch_scores s
                LEFT JOIN eval_branch_predictions p
                  ON p.tick_epoch = s.tick_epoch
                 AND p.horizon = s.horizon
                 AND p.branch_id = s.branch_id
                WHERE s.settled_epoch >= ? AND s.settled_epoch <= ?
                ORDER BY s.tick_epoch ASC
                """,
                (since, as_of),
            ).fetchall()
        except sqlite3.Error:
            return empty
        finally:
            conn.close()
        empty["available"] = True
        empty["n_scored_rows"] = len(rows)
        if not rows:
            return empty
        branch_rows: dict[str, list[sqlite3.Row]] = {}
        horizon_rows: dict[str, dict[str, list[sqlite3.Row]]] = {}
        for row in rows:
            branch_id = str(row["branch_id"])
            horizon = str(row["horizon"])
            branch_rows.setdefault(branch_id, []).append(row)
            horizon_rows.setdefault(branch_id, {}).setdefault(
                horizon, []
            ).append(row)
        empty["by_branch"] = {
            branch: _branch_metrics(items, n_boot)
            for branch, items in sorted(branch_rows.items())
        }
        empty["by_branch_horizon"] = {
            branch: {
                horizon: _branch_metrics(items, n_boot)
                for horizon, items in sorted(by_horizon.items())
            }
            for branch, by_horizon in sorted(horizon_rows.items())
        }
        comparisons: list[dict[str, Any]] = []
        for branch_a, branch_b in DEFAULT_MATCHED_COMPARISONS:
            if branch_a not in branch_rows or branch_b not in branch_rows:
                continue
            comparison = self.compare_branches_matched(
                branch_a,
                branch_b,
                lookback_days=lookback_days,
                as_of_epoch=as_of,
                n_boot=n_boot,
            )
            if int(comparison.get("n_matched") or 0) >= 1:
                comparisons.append(comparison)
        empty["matched_comparisons"] = comparisons
        return empty


# ---------------------------------------------------------------------------
# Deterministic day/event-clustered block bootstrap & metrics
# ---------------------------------------------------------------------------


def block_bootstrap_ci(
    clusters: Mapping[str, Sequence[float]],
    *,
    n_boot: int = EVAL_DEFAULT_BOOTSTRAP_SAMPLES,
    alpha: float = 0.05,
) -> tuple[float | None, float | None]:
    """Deterministic cluster block-bootstrap 95% CI of the pooled mean.

    The whole cluster (e.g. one Tehran date / macro event) is resampled with
    replacement, so overlapping ticks inside one day never fake independence.
    """

    prepared: list[tuple[str, list[float]]] = []
    for key in sorted(clusters or {}):
        values = [
            float(value)
            for value in (clusters[key] or ())
            if _opt_float(value) is not None
        ]
        if values:
            prepared.append((str(key), values))
    if len(prepared) < 2:
        return (None, None)
    seed_material = "|".join(f"{key}:{len(values)}" for key, values in prepared)
    seed = int.from_bytes(
        hashlib.sha256(seed_material.encode("utf-8")).digest()[:8], "big"
    )
    rng = random.Random(seed)
    stats = [(sum(values), len(values)) for _, values in prepared]
    draws: list[float] = []
    for _ in range(max(int(n_boot), 1)):
        total = 0.0
        count = 0
        for _ in range(len(stats)):
            cluster_sum, cluster_count = stats[rng.randrange(len(stats))]
            total += cluster_sum
            count += cluster_count
        draws.append(total / max(count, 1))
    draws.sort()
    low = _quantile(draws, float(alpha) / 2.0)
    high = _quantile(draws, 1.0 - float(alpha) / 2.0)
    return (round(float(low), 4), round(float(high), 4))


def _cluster_map(
    rows: Sequence[Mapping[str, Any]], key: str
) -> dict[str, list[float]]:
    """Group one numeric column by ``event_cluster_key`` (skips NULLs)."""

    grouped: dict[str, list[float]] = {}
    for row in rows:
        value = _opt_float(row[key])
        if value is None:
            continue
        cluster = str(row["event_cluster_key"] or row["tehran_date"] or "")
        grouped.setdefault(cluster, []).append(float(value))
    return grouped


def _mean(values: Sequence[float]) -> float | None:
    return round(sum(values) / len(values), 4) if values else None


def _empty_scoreboard(as_of_epoch: int, lookback_days: int) -> dict[str, Any]:
    """Empty scoreboard skeleton (also used when the DB is missing)."""

    return {
        "available": False,
        "as_of_epoch": int(as_of_epoch),
        "generated_utc": _utc_iso(as_of_epoch),
        "lookback_days": int(lookback_days),
        "n_scored_rows": 0,
        "by_branch": {},
        "by_branch_horizon": {},
        "matched_comparisons": [],
    }


_RELIABILITY_BINS = 5
_RELIABILITY_EVENTS: tuple[str, ...] = ("UP", "RANGE", "DOWN")


def _reliability_block(
    rows: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], float]:
    """5-bin multiclass reliability curve + expected calibration error."""

    counts = [[0, 0.0, 0.0] for _ in range(_RELIABILITY_BINS)]
    total = 0
    for row in rows:
        probs = (
            _opt_float(row["pred_prob_up"]),
            _opt_float(row["pred_prob_range"]),
            _opt_float(row["pred_prob_down"]),
        )
        if any(value is None for value in probs):
            continue
        norm = normalize_probabilities([float(v) for v in probs])
        if len(norm) != 3:
            continue
        actual = str(row["native_actual_event"] or "").upper()
        for event, probability in zip(_RELIABILITY_EVENTS, norm):
            value = _clamp(float(probability), 0.0, 1.0)
            index = min(int(value * _RELIABILITY_BINS), _RELIABILITY_BINS - 1)
            counts[index][0] += 1
            counts[index][1] += value
            counts[index][2] += 1.0 if actual == event else 0.0
            total += 1
    bins: list[dict[str, Any]] = []
    ece = 0.0
    for index, (count, probability_sum, outcome_sum) in enumerate(counts):
        low = index / _RELIABILITY_BINS
        high = (index + 1) / _RELIABILITY_BINS
        avg_confidence = (probability_sum / count) if count else None
        accuracy = (outcome_sum / count) if count else None
        cal_gap = (
            abs(float(accuracy) - float(avg_confidence))
            if (avg_confidence is not None and accuracy is not None)
            else None
        )
        if count and total and cal_gap is not None:
            ece += (count / total) * cal_gap
        bins.append(
            {
                "bin": f"{low:.1f}-{high:.1f}",
                "count": int(count),
                "avg_confidence": (
                    None if avg_confidence is None else round(avg_confidence, 4)
                ),
                "accuracy": None if accuracy is None else round(accuracy, 4),
                "abs_cal_gap": None if cal_gap is None else round(cal_gap, 4),
            }
        )
    return bins, round(float(ece), 4)


def _branch_metrics(
    rows: Sequence[Mapping[str, Any]],
    n_boot: int = EVAL_DEFAULT_BOOTSTRAP_SAMPLES,
) -> dict[str, Any]:
    """Proper-score + directional + calibration metrics for one branch subset."""

    total = len(rows)
    errors = [
        float(_opt_float(row["native_err_bps"]))
        for row in rows
        if _opt_float(row["native_err_bps"]) is not None
    ]
    winklers = [
        float(_opt_float(row["native_winkler_80_bps"]))
        for row in rows
        if _opt_float(row["native_winkler_80_bps"]) is not None
    ]
    briers = [
        float(_opt_float(row["native_event_brier"]))
        for row in rows
        if _opt_float(row["native_event_brier"]) is not None
    ]
    in_band = [
        float(_opt_float(row["native_in_band_80"]))
        for row in rows
        if _opt_float(row["native_in_band_80"]) is not None
    ]
    up_rows = [
        row
        for row in rows
        if str(row["decision_state"]) == "CALL_UP"
        and _opt_float(row["called_hit"]) is not None
    ]
    down_rows = [
        row
        for row in rows
        if str(row["decision_state"]) == "CALL_DOWN"
        and _opt_float(row["called_hit"]) is not None
    ]
    range_rows = [
        row
        for row in rows
        if str(row["decision_state"]) == "CALL_RANGE"
        and _opt_float(row["called_hit"]) is not None
    ]

    def _hit_rate(subset: Sequence[Mapping[str, Any]]) -> float | None:
        if not subset:
            return None
        hits = [float(_opt_float(row["called_hit"])) for row in subset]
        return round(sum(hits) / len(hits), 4)

    up_hit_rate = _hit_rate(up_rows)
    down_hit_rate = _hit_rate(down_rows)
    range_hit_rate = _hit_rate(range_rows)
    raw_dir_hit_rate = _hit_rate(up_rows + down_rows)
    balanced: float | None = None
    if up_hit_rate is not None and down_hit_rate is not None:
        balanced = round(0.5 * (up_hit_rate + down_hit_rate), 4)
    absh_errors = [
        float(_opt_float(row["abshodeh_err_bps"]))
        for row in rows
        if _opt_float(row["abshodeh_err_bps"]) is not None
    ]
    absh_deltas = [
        float(_opt_float(row["abshodeh_err_delta_vs_unchanged_bps"]))
        for row in rows
        if _opt_float(row["abshodeh_err_delta_vs_unchanged_bps"]) is not None
    ]
    clusters = {
        str(row["event_cluster_key"] or row["tehran_date"] or "")
        for row in rows
        if str(row["event_cluster_key"] or row["tehran_date"] or "")
    }
    reliability_bins, ece = _reliability_block(rows)
    return {
        "branch_id": str(rows[0]["branch_id"]),
        "desk_group": str(rows[0]["desk_group"] or ""),
        "native_asset": str(rows[0]["native_asset"] or ""),
        "n_settled": int(total),
        "n_clusters": len(clusters),
        "mae_bps": _mean(errors),
        "mae_ci95": block_bootstrap_ci(
            _cluster_map(rows, "native_err_bps"), n_boot=n_boot
        ),
        "winkler_80_bps": _mean(winklers),
        "winkler_ci95": block_bootstrap_ci(
            _cluster_map(rows, "native_winkler_80_bps"), n_boot=n_boot
        ),
        "coverage_80": _mean(in_band),
        "event_brier": _mean(briers),
        "brier_ci95": block_bootstrap_ci(
            _cluster_map(rows, "native_event_brier"), n_boot=n_boot
        ),
        "balanced_dir_accuracy": balanced,
        "raw_dir_hit_rate": raw_dir_hit_rate,
        "up_hit_rate": up_hit_rate,
        "down_hit_rate": down_hit_rate,
        "up_calls": len(up_rows),
        "down_calls": len(down_rows),
        "range_hit_rate": range_hit_rate,
        "call_rate": (
            round((len(up_rows) + len(down_rows)) / total, 4)
            if total
            else None
        ),
        "range_rate": round(len(range_rows) / total, 4) if total else None,
        "abstain_rate": (
            round(
                sum(
                    1
                    for row in rows
                    if str(row["decision_state"] or "") == "ABSTAIN"
                )
                / total,
                4,
            )
            if total
            else None
        ),
        "abshodeh_mae_bps": _mean(absh_errors),
        "abshodeh_mae_delta_vs_unchanged_bps": _mean(absh_deltas),
        "abshodeh_delta_ci95": block_bootstrap_ci(
            _cluster_map(rows, "abshodeh_err_delta_vs_unchanged_bps"),
            n_boot=n_boot,
        ),
        "reliability_bins": reliability_bins,
        "ece": ece,
    }


# ---------------------------------------------------------------------------
# Strictly post-target bar matching + origin snapshot helpers
# ---------------------------------------------------------------------------


def _match_post_target(
    epochs: Sequence[int], closes: Sequence[float], target_epoch: int
) -> tuple[int, float] | None:
    """First closed bar at/after ``target_epoch`` inside the settle tolerance.

    Never returns a pre-target bar: the matched bar close epoch is always
    ``>= target_epoch`` and ``<= target_epoch + EVAL_SETTLE_TOLERANCE_SEC``.
    """

    target = int(target_epoch)
    index = bisect_left(epochs, target)
    if index >= len(epochs) or index >= len(closes):
        return None
    matched = int(epochs[index])
    if matched > target + EVAL_SETTLE_TOLERANCE_SEC:
        return None
    return matched, float(closes[index])


def _snapshot_tick_epoch(layer1_snapshot: Mapping[str, Any] | None) -> int:
    """Best-effort tick epoch from a layer-1 snapshot (``0`` when absent)."""

    if not isinstance(layer1_snapshot, Mapping):
        return 0
    tick = _opt_float(layer1_snapshot.get("tick_epoch"))
    if tick is not None and tick > 0:
        return int(tick)
    market = _layer1_market(layer1_snapshot)
    tick = _opt_float(market.get("tick_epoch"))
    if tick is not None and tick > 0:
        return int(tick)
    packs = layer1_snapshot.get("packs")
    if isinstance(packs, Sequence) and not isinstance(packs, (str, bytes)):
        for pack in packs:
            if isinstance(pack, Mapping):
                tick = _opt_float(pack.get("tick_epoch"))
                if tick is not None and tick > 0:
                    return int(tick)
    return 0


def _latest_close_at(
    ohlcv_db_path: Path | str | None,
    series_code: str,
    epoch: int,
    *,
    max_age_sec: int = _EMPIRICAL_WINDOW_SEC,
) -> float | None:
    """Latest closed 5m close at or before ``epoch`` within ``max_age_sec``."""

    if ohlcv_db_path is None:
        return None
    path = Path(ohlcv_db_path)
    if not path.exists():
        return None
    conn = _open_readonly_sqlite(path)
    if conn is None:
        return None
    try:
        epochs, closes = _load_closed_bars(
            conn,
            series_code,
            start_epoch=int(epoch) - max(int(max_age_sec), EVAL_BAR_SHIFT_5M_SEC),
            tick_epoch=int(epoch),
        )
    finally:
        conn.close()
    if not epochs:
        return None
    if int(epoch) - int(epochs[-1]) > int(max_age_sec):
        return None
    return float(closes[-1])


def _first_positive(
    layer1_snapshot: Mapping[str, Any], key: str
) -> float:
    """First positive ``key`` across the market snapshot and horizon packs."""

    market = _layer1_market(layer1_snapshot)
    value = _opt_float(market.get(key))
    if value is not None and value > 0.0:
        return float(value)
    packs = layer1_snapshot.get("packs")
    if isinstance(packs, Sequence) and not isinstance(packs, (str, bytes)):
        for pack in packs:
            if not isinstance(pack, Mapping):
                continue
            value = _opt_float(pack.get(key))
            if value is not None and value > 0.0:
                return float(value)
    return 0.0


def _series_present(ohlcv_db_path: Path | str | None, series_code: str) -> bool:
    """True when the OHLCV DB holds at least one 5m bar for ``series_code``."""

    if ohlcv_db_path is None:
        return False
    path = Path(ohlcv_db_path)
    if not path.exists():
        return False
    conn = _open_readonly_sqlite(path)
    if conn is None:
        return False
    try:
        row = conn.execute(
            "SELECT 1 FROM rollup_bars WHERE timeframe = '5m' "
            "AND series_code = ? LIMIT 1",
            (str(series_code),),
        ).fetchone()
    except sqlite3.Error:
        return False
    finally:
        conn.close()
    return row is not None


def resolve_canonical_origin_snapshot(
    layer1_snapshot: Mapping[str, Any],
    clocks: Mapping[str, CanonicalHorizonClock],
    ohlcv_db_path: Path | str | None,
) -> dict[str, Any]:
    """Closed-bar-first origin snapshot shared by the eval tick recorder.

    Closed 5m ``rollup_bars.close`` values at/before the canonical origin bar
    **always win** over the layer-1 snapshot's ``origin_*`` prices so every
    origin is a real closed bar. The snapshot values are only a fallback when
    the DB is absent, has no bar for that series, or (for synthetic tests) the
    series does not exist at all.

    Crucially, a Herat bar that is stale while Herat/Tehran is open is *not*
    reused (e.g. a 22:00 print seen at 09:04): the stale payload parity is
    dropped instead of silently biasing the origin bubble. Whenever ``xau`` and
    ``herat`` are both positive the parity is recomputed as
    ``xau * herat * MESGHAL_PER_OUNCE_FACTOR`` (never a stale payload parity).
    """

    payload = layer1_snapshot if isinstance(layer1_snapshot, Mapping) else {}
    absh = _first_positive(payload, "origin_abshodeh_toman")
    herat = _first_positive(payload, "origin_herat_toman")
    xau = _first_positive(payload, "origin_xauusd")
    origin_bar = 0
    if clocks:
        origin_bar = int(next(iter(clocks.values())).origin_bar_epoch)
    db_ready = ohlcv_db_path is not None and Path(ohlcv_db_path).exists()
    if db_ready and origin_bar > 0:
        tehran_open = is_tehran_abshodeh_open(origin_bar)
        absh_bar = _latest_close_at(
            ohlcv_db_path,
            ABSHODEH_SERIES,
            origin_bar,
            max_age_sec=(1_800 if tehran_open else 4 * 86_400),
        )
        if absh_bar is not None and absh_bar > 0.0:
            absh = float(absh_bar)
        if is_herat_market_open(origin_bar):
            herat_bar = _latest_close_at(
                ohlcv_db_path, HERAT_SERIES, origin_bar, max_age_sec=1_800
            )
            if herat_bar is not None and herat_bar > 0.0:
                herat = float(herat_bar)
            elif _series_present(ohlcv_db_path, HERAT_SERIES):
                # Herat is open but has not printed within 1800s: never reuse
                # last night's stale price/parity.
                herat = 0.0
        else:
            herat_bar = _latest_close_at(
                ohlcv_db_path, HERAT_SERIES, origin_bar, max_age_sec=4 * 86_400
            )
            if herat_bar is not None and herat_bar > 0.0:
                herat = float(herat_bar)
            elif _series_present(ohlcv_db_path, HERAT_SERIES):
                herat = 0.0
        xau_bar = _latest_close_at(
            ohlcv_db_path,
            XAU_SERIES,
            origin_bar,
            max_age_sec=(
                1_800 if is_global_xau_market_open(origin_bar) else 4 * 86_400
            ),
        )
        if xau_bar is not None and xau_bar > 0.0:
            xau = float(xau_bar)
    parity = 0.0
    bubble: float | None = None
    if xau > 0.0 and herat > 0.0:
        parity = xau * herat * MESGHAL_PER_OUNCE_FACTOR
        if absh > 0.0:
            bubble = log_bubble_bps(absh, xau, herat)
    return {
        "origin_abshodeh_toman": float(absh),
        "origin_herat_toman": float(herat),
        "origin_xauusd": float(xau),
        "origin_parity_toman": float(parity),
        "origin_log_bubble_bps": bubble,
    }


def _extract_origin(
    layer1_snapshot: Mapping[str, Any],
    clocks: Mapping[str, CanonicalHorizonClock],
    ohlcv_db_path: Path | str | None,
) -> dict[str, Any]:
    """Read-only origin snapshot (closed-bar-first, layer-1 fallback)."""

    return resolve_canonical_origin_snapshot(layer1_snapshot, clocks, ohlcv_db_path)


# ---------------------------------------------------------------------------
# Summary + high-level orchestrator cycle
# ---------------------------------------------------------------------------


def build_eval_ledger_summary(
    db_path: Path | str = DEFAULT_V3_EVAL_LEDGER_DB,
    *,
    as_of_epoch: int | None = None,
    lookback_days: int = 30,
    n_boot: int = EVAL_DEFAULT_BOOTSTRAP_SAMPLES,
    last_cycle: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Read-only dashboard summary (counts + clustered scoreboard)."""

    path = Path(db_path)
    as_of = int(as_of_epoch if as_of_epoch is not None else time.time())
    summary: dict[str, Any] = {
        "schema_version": EVAL_LEDGER_SCHEMA_VERSION,
        "db_path": str(path),
        "generated_utc": _utc_iso(as_of),
        "available": False,
        "non_binding": True,
        "counts": {
            "ticks": 0,
            "branch_predictions": 0,
            "outcomes": 0,
            "outcomes_by_status": {},
            "branch_scores": 0,
            "last_tick_epoch": None,
            "last_target_epoch": None,
        },
        "scoreboard": _empty_scoreboard(as_of, lookback_days),
        "last_cycle": dict(last_cycle or {}),
    }
    if not path.exists():
        return summary
    conn = _open_readonly_sqlite(path)
    if conn is None:
        return summary
    try:
        has_ticks = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' "
            "AND name = 'eval_ticks'"
        ).fetchone()
        if has_ticks is None:
            return summary
        counts: dict[str, Any] = {}
        for table in (
            "eval_ticks",
            "eval_branch_predictions",
            "eval_outcomes",
            "eval_branch_scores",
        ):
            row = conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()
            counts[table] = int(row["n"]) if row is not None else 0
        status_rows = conn.execute(
            "SELECT status, COUNT(*) AS n FROM eval_outcomes GROUP BY status"
        ).fetchall()
        by_status = {
            str(row["status"]): int(row["n"]) for row in status_rows
        }
        last_tick = conn.execute(
            "SELECT MAX(tick_epoch) AS value FROM eval_ticks"
        ).fetchone()
        last_target = conn.execute(
            "SELECT MAX(target_epoch) AS value FROM eval_ticks"
        ).fetchone()
    except sqlite3.Error:
        return summary
    finally:
        conn.close()
    summary["available"] = True
    summary["counts"] = {
        "ticks": counts.get("eval_ticks", 0),
        "branch_predictions": counts.get("eval_branch_predictions", 0),
        "outcomes": counts.get("eval_outcomes", 0),
        "outcomes_by_status": by_status,
        "branch_scores": counts.get("eval_branch_scores", 0),
        "last_tick_epoch": (
            None
            if last_tick is None or _opt_float(last_tick["value"]) is None
            else int(_opt_float(last_tick["value"]))
        ),
        "last_target_epoch": (
            None
            if last_target is None or _opt_float(last_target["value"]) is None
            else int(_opt_float(last_target["value"]))
        ),
    }
    summary["scoreboard"] = EvalLedgerStore(path).compute_scoreboard(
        lookback_days=lookback_days,
        as_of_epoch=as_of,
        n_boot=n_boot,
    )
    return summary


def run_eval_ledger_cycle(
    layer1_snapshot: Mapping[str, Any],
    signals: Sequence[Any] | Mapping[Any, Any] | None,
    *,
    db_path: Path | str = DEFAULT_V3_EVAL_LEDGER_DB,
    latest_json_path: Path | str = DEFAULT_V3_EVAL_LATEST_JSON,
    ohlcv_db_path: Path | str = DEFAULT_OHLCV_DB,
    p2_synthesis: Mapping[str, Any] | None = None,
    extra_branches: Sequence[BranchPrediction] = (),
    model_bundle_versions: Mapping[str, Any] | None = None,
    tags: Mapping[str, Any] | None = None,
    event_cluster_key: str | None = None,
    clocks: Mapping[str, CanonicalHorizonClock] | None = None,
    now_epoch: int | None = None,
) -> dict[str, Any]:
    """Record -> settle -> summarise one unified evaluation cycle.

    Strictly non-binding for every V2/P2 artifact: the only writes are this
    module's isolated SQLite file and its atomic summary JSON.
    """

    tick = int(
        now_epoch
        if now_epoch is not None
        else (_snapshot_tick_epoch(layer1_snapshot) or time.time())
    )
    resolved_clocks = (
        dict(clocks)
        if clocks
        else resolve_canonical_clocks(
            tick, ohlcv_db_path, event_cluster_key=event_cluster_key
        )
    )
    origin = _extract_origin(layer1_snapshot, resolved_clocks, ohlcv_db_path)
    branches = extract_baseline_branches_from_tick(
        layer1_snapshot,
        signals,
        clocks=resolved_clocks,
        ohlcv_db_path=ohlcv_db_path,
        p2_synthesis=p2_synthesis,
        extra_branches=extra_branches,
    )
    market = _layer1_market(layer1_snapshot)
    market_regime = str(market.get("market_regime") or "")
    store = EvalLedgerStore(db_path)
    store.init_schema()
    recorded = store.record_tick_predictions(
        tick_epoch=tick,
        clocks=resolved_clocks,
        branches=branches,
        origin=origin,
        market_regime=market_regime,
        model_bundle_versions=model_bundle_versions,
        tags=tags,
    )
    settlement = store.settle_matured_outcomes(ohlcv_db_path, now_epoch=tick)
    last_cycle = {
        "status": "OK",
        "tick_epoch": tick,
        "horizons": sorted(resolved_clocks),
        "recorded": int(recorded),
        "branches_total": len(branches),
        "branches_available": int(
            sum(1 for branch in branches if branch.available)
        ),
        "outcomes_updated": int(settlement.get("outcomes_updated") or 0),
        "branch_scores_written": int(
            settlement.get("branch_scores_written") or 0
        ),
        "origin_abshodeh_toman": origin.get("origin_abshodeh_toman"),
        "non_binding": True,
    }
    summary = build_eval_ledger_summary(
        db_path, as_of_epoch=tick, last_cycle=last_cycle
    )
    try:
        _write_json_atomic(latest_json_path, summary)
    except OSError:
        pass
    return summary






