"""V3.3 Phase 3 - Bubble & Microstructure Desk (pure-stdlib, ``LOG_BUBBLE_BPS``).

The desk predicts the **native log-bubble change** ``Delta B = B_T - B_0`` (bps)
on the canonical ``HERAT_TOMORROW``-only parity clock (``30m``/``60m``/``240m``)
and emits exactly five canonical branches per horizon:

1. :func:`_build_bubble_base_branch` - ``bubble_base`` preserves the validated
   ``bubble_pod`` (``shadow-20261212T115311Z``) native ``Delta B`` prediction with
   a strictly causal empirical mean-reversion fallback when that pod is missing.
2. :func:`_build_offer_session_and_conditionals` - ``bubble_with_offer_session``
   fuses the base with **``Delta B``-native** Abshodeh buy/sell & cross-book
   spreads (read straight from closed 5m ``rollup_bars``), a causal empirical
   Tehran-session ``Delta B`` prior (Empirical-Bayes shrunk) and the Iran
   bullion/coin auction shield on ``channel="BUBBLE"``.
3. ``bubble_cond_herat_up`` / ``bubble_cond_herat_flat`` /
   ``bubble_cond_herat_down`` expose the state-dependent conditional absorption
   ``E[Delta B | r_parity = +/- sigma_parity]`` for the Phase 4A master brain.

Strict target purity: ``offer_microstructure_pod.pred_bps`` /
``regime_time_pod.pred_bps`` (Abshodeh-return natives) are **never** injected
into the ``Delta B`` target - only the contextual labels ``bubble_z_288`` and
``session_block`` are imported from those pods.

Everything is pure stdlib: ``bisect``/``dataclasses``/``datetime``/``json``/
``math``/``os``/``pathlib``/``sqlite3``/``statistics``/``time``/``typing`` plus
the pure-stdlib local modules ``contracts``, ``eval_ledger`` and
``macro_calendar_engine``. No numpy/pandas/scipy/lightgbm/requests/httpx, no
``bus``, no ``specialists_v2`` and never ``HERAT_TRADES``.
"""

from __future__ import annotations

import bisect
from dataclasses import dataclass, field
from datetime import datetime
import json
import math
import os
from pathlib import Path
import sqlite3
import statistics
import time
from typing import Any, Mapping, Sequence

from core.market_intelligence.macro_calendar_engine import (
    DEFAULT_MACRO_CALENDAR_DB,
    MacroCalendarStore,
    evaluate_horizon_event_shields,
)
from core.market_intelligence.pod_orchestrator.contracts import (
    DEFAULT_OHLCV_DB,
    DEFAULT_POD_OUTPUT_DIR,
    HORIZON_SECONDS,
    POD_HORIZONS,
    TEHRAN_TZ,
    crosses_tehran_overnight,
    epoch_to_utc_iso,
    is_tehran_abshodeh_open,
    normalize_probabilities,
)
from core.market_intelligence.pod_orchestrator.eval_ledger import (
    ABSHODEH_SERIES,
    EVAL_DEADBAND_BPS,
    HERAT_SERIES,
    LOG_BUBBLE_ASSET,
    MESGHAL_PER_OUNCE_FACTOR,
    XAU_SERIES,
    BranchPrediction,
    CanonicalHorizonClock,
    classify_horizon_market_state,
    gaussian_event_probs,
    log_bubble_bps,
    log_return_bps,
    resolve_canonical_clocks,
)

DESK_BUBBLE_SCHEMA_VERSION = "v3_desk_bubble_v1"
DEFAULT_DESK_BUBBLE_LATEST_JSON = DEFAULT_POD_OUTPUT_DIR / "desk_bubble_latest.json"

#: Every canonical bubble branch the desk emits on the shared evaluation clock.
BUBBLE_DESK_BRANCH_IDS: tuple[str, ...] = (
    "bubble_base",
    "bubble_with_offer_session",
    "bubble_cond_herat_up",
    "bubble_cond_herat_flat",
    "bubble_cond_herat_down",
)

#: Tehran Abshodeh clock states emitted per horizon.
BUBBLE_MARKET_STATES: tuple[str, ...] = (
    "OPEN",
    "CLOSED_FULL_HORIZON",
    "REOPENS_MID_HORIZON",
    "CLOSES_MID_HORIZON",
)

#: Explicit internal decision regimes (never inferred from free text).
BUBBLE_DECISION_REGIMES: tuple[str, ...] = (
    "BUBBLE_DIRECTIONAL_CALL",
    "BUBBLE_FLAT_CONVICTION",
    "BUBBLE_ABSTAIN",
    "BUBBLE_STALE_OR_CLOSED",
)

PHYSICAL_TOMORROW_SERIES = "ABSHODEH_PHYSICAL_TOMORROW"
SWIM_TOMORROW_SERIES = "ABSHODEH_SWIM_TOMORROW"

#: Tehran Abshodeh session blocks (context label, never a prediction source).
_OPEN_BLOCK = "open_09_11"
_MIDDAY_BLOCK = "midday_11_15"
_AFTERNOON_BLOCK = "afternoon_15_18"
_EVENING_BLOCK = "evening_18_20"
_PRE_CLOSE_BLOCK = "pre_close_20_22"
_CLOSED_BLOCK = "closed_overnight"

#: Explicit, configurable experimental priors (every value is calibratable).
BUBBLE_DESK_DEFAULT_PRIORS: dict[str, Any] = {
    "delta_b_cap_bps": {"30m": 28.0, "60m": 45.0, "240m": 75.0},
    "offer_adj_cap_bps": {"30m": 6.0, "60m": 9.0, "240m": 12.0},
    "session_adj_cap_bps": {"30m": 4.0, "60m": 6.0, "240m": 9.0},
    "session_eb_prior_n": 40.0,
    "auction_compression_bps": {"30m": -4.0, "60m": -7.0, "240m": -10.0},
    "fallback_absorption_beta": {"30m": -0.35, "60m": -0.42, "240m": -0.45},
    "fallback_parity_sigma_bps": {"30m": 24.0, "60m": 38.0, "240m": 68.0},
    "fallback_bubble_sigma_bps": {"30m": 20.0, "60m": 32.0, "240m": 52.0},
    "reopen_fallback_sigma_bps": {"30m": 28.0, "60m": 38.0, "240m": 55.0},
    "beta_min": -0.85,
    "beta_max": -0.05,
    "z_asymmetry_gain": 0.08,
    "offer_beta_gain": 0.06,
    "auction_beta_extra": 0.08,
    "call_prob_threshold": 0.45,
    "flat_conviction_prob_threshold": 0.50,
    "reopen_call_z_threshold": 1.0,
    "shield_widen_span": 1.25,
    "shield_widen_active": 1.35,
    "bazaar_closure_band_mult": 1.35,
    "experimental_prior": True,
}

_Z80 = 1.2816
_SIGMA_DIVISOR = 2.563103131
_MARKET_CLOCK_SAMPLE_SEC = 300
_BAR_SHIFT_5M_SEC = 300
_CLOSE_GAP_MIN_SEC = 8 * 3600
_CLOSE_GAP_MAX_SEC = 48 * 3600
_REOPEN_MAX_POST_SEC = 14_400
_REOPEN_MIN_GAPS = 4
_REOPEN_SIGMA_HARD_FLOOR_BPS = 15.0
_OUTLIER_CLIP_BPS = 400.0
_EMPIRICAL_MIN_SAMPLES = 24
_SESSION_BUBBLE_Z_WINDOW = 288
_OFFER_MAX_BAR_AGE_SEC = 7_200
_CARRY_LOOKBACK_SEC = 3 * 86_400



# ---------------------------------------------------------------------------
# Small numeric / IO helpers
# ---------------------------------------------------------------------------


def _f(value: Any, default: float = 0.0) -> float:
    """Best-effort finite float coercion."""

    try:
        result = float(value)
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(result):
        return float(default)
    return result


def _clip(value: float, low: float, high: float) -> float:
    """Clamp ``value`` into ``[low, high]`` (NaN-safe)."""

    number = _f(value, low)
    return max(float(low), min(float(high), number))


def _opt_float(value: Any) -> float | None:
    """Finite float or ``None`` (so a missing band is never silently zero)."""

    if value is None:
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(result):
        return None
    return result


def _utc_iso(epoch: int | float | None) -> str:
    """UTC ISO-8601 second precision (empty string for invalid input)."""

    return epoch_to_utc_iso(epoch)


def _write_json_atomic(path: Path | str, payload: Mapping[str, Any]) -> Path:
    """Tiny stdlib-only atomic JSON writer (PID-unique tmp + fsync + replace)."""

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
    return target


def _open_readonly_sqlite(path: Path | str | None) -> sqlite3.Connection | None:
    """Open a SQLite file strictly read-only (``mode=ro`` -> ``immutable=1``)."""

    if path is None:
        return None
    target = Path(path)
    if not target.exists():
        return None
    for suffix in ("mode=ro", "immutable=1"):
        try:
            conn = sqlite3.connect(f"file:{target}?{suffix}", uri=True, timeout=10.0)
            conn.row_factory = sqlite3.Row
            return conn
        except sqlite3.Error:
            continue
    return None


def resolve_desk_bubble_priors(
    priors: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Merge caller overrides on top of :data:`BUBBLE_DESK_DEFAULT_PRIORS`."""

    resolved: dict[str, Any] = {}
    for key, value in BUBBLE_DESK_DEFAULT_PRIORS.items():
        resolved[key] = dict(value) if isinstance(value, Mapping) else value
    for key, value in dict(priors or {}).items():
        base = resolved.get(str(key))
        if isinstance(base, Mapping) and isinstance(value, Mapping):
            merged = dict(base)
            merged.update(dict(value))
            resolved[str(key)] = merged
        else:
            resolved[str(key)] = value
    resolved["experimental_prior"] = True
    return resolved


def _prior_map(priors: Mapping[str, Any], key: str) -> dict[str, float]:
    return {
        str(horizon): _f(value, 0.0)
        for horizon, value in dict(priors.get(key) or {}).items()
    }


def _sigma_from_band(p10: float, p50: float, p90: float) -> float:
    """Gaussian sigma implied by a ``P10/P50/P90`` band (bps, floored)."""

    lo = min(_f(p10, 0.0), _f(p90, 0.0), _f(p50, 0.0))
    hi = max(_f(p10, 0.0), _f(p90, 0.0), _f(p50, 0.0))
    return max((hi - lo) / _SIGMA_DIVISOR, 1.0)


def _band_from_center(center: float, sigma: float) -> tuple[float, float, float]:
    """``(p10, p50, p90)`` for a centre + sigma, keeping ``p50`` authoritative."""

    mid = _f(center, 0.0)
    spread = max(_f(sigma, 0.0), 0.0) * _Z80
    return (round(mid - spread, 3), round(mid, 3), round(mid + spread, 3))


def _deadband_for(horizon: str) -> float:
    """Bubble native-asset dead-band (bps) for one horizon."""

    band = EVAL_DEADBAND_BPS.get(LOG_BUBBLE_ASSET) or {}
    return _f(band.get(str(horizon)), 10.0)


def _decide(
    prob_up: float, prob_range: float, prob_down: float, *, priors: Mapping[str, Any]
) -> tuple[str, str]:
    """``CALL_*`` vs ``ABSTAIN`` by conviction threshold (part branches)."""

    probs = normalize_probabilities([prob_up, prob_range, prob_down])
    if len(probs) != 3:
        return "ABSTAIN", "NO_PROBABILITY_MASS"
    up, rng, down = (float(value) for value in probs)
    threshold = _f(priors.get("call_prob_threshold"), 0.45)
    if up >= rng and up >= down and up >= threshold:
        return "CALL_UP", ""
    if down >= up and down >= rng and down >= threshold:
        return "CALL_DOWN", ""
    if rng >= up and rng >= down and rng >= threshold:
        return "CALL_RANGE", ""
    return "ABSTAIN", "LOW_CONVICTION"



def _branch(
    branch_id: str,
    horizon: str,
    *,
    available: bool,
    p10: float | None = None,
    p50: float | None = None,
    p90: float | None = None,
    prob_up: float | None = None,
    prob_range: float | None = None,
    prob_down: float | None = None,
    confidence: float | None = None,
    decision_state: str = "ABSTAIN",
    abstain_reason: str = "",
    meta: Mapping[str, Any] | None = None,
) -> BranchPrediction:
    """One bubble desk branch prediction (native asset is ``LOG_BUBBLE_BPS``)."""

    return BranchPrediction(
        branch_id=str(branch_id),
        horizon=str(horizon),
        desk_group="BUBBLE",
        native_asset=LOG_BUBBLE_ASSET,
        available=bool(available),
        decision_state=str(decision_state),
        abstain_reason=str(abstain_reason),
        p10_bps=None if p10 is None else float(p10),
        p50_bps=None if p50 is None else float(p50),
        p90_bps=None if p90 is None else float(p90),
        prob_up=None if prob_up is None else float(prob_up),
        prob_range=None if prob_range is None else float(prob_range),
        prob_down=None if prob_down is None else float(prob_down),
        confidence=None if confidence is None else float(confidence),
        meta=dict(meta or {}),
    )


def _unavailable(
    branch_id: str, horizon: str, reason: str, *, meta: Mapping[str, Any] | None = None
) -> BranchPrediction:
    """Explicit ``available=False`` stub (never a silent zero-variance band)."""

    return _branch(
        branch_id,
        horizon,
        available=False,
        decision_state="ABSTAIN",
        abstain_reason=str(reason),
        meta=dict(meta or {}),
    )


# ---------------------------------------------------------------------------
# Dataclasses: one horizon verdict + the full synthesis
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BubbleHorizonVerdict:
    """One horizon of the bubble desk: 5 branches + desk diagnostics."""

    tick_epoch: int
    horizon: str
    origin_bar_epoch: int
    target_epoch: int
    tehran_market_state: str
    crosses_overnight: bool
    active_horizon_fraction: float
    status: str
    fusion_mode: str
    bubble_decision_regime: str
    start_bubble_bps: float | None
    bubble_z_288: float
    session_block: str
    base_branch: BranchPrediction
    offer_session_branch: BranchPrediction
    cond_herat_up_branch: BranchPrediction
    cond_herat_flat_branch: BranchPrediction
    cond_herat_down_branch: BranchPrediction
    conditional_response_curve: dict[str, Any] = field(default_factory=dict)
    iran_auction_active: bool = False
    bazaar_closure_alert: bool = False
    shield_mode: str = "CLEAR"
    spans_red_event: bool = False
    conditional_scenarios: list[dict[str, Any]] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tick_epoch": int(self.tick_epoch),
            "horizon": str(self.horizon),
            "origin_bar_epoch": int(self.origin_bar_epoch),
            "target_epoch": int(self.target_epoch),
            "tehran_market_state": str(self.tehran_market_state),
            "crosses_overnight": bool(self.crosses_overnight),
            "active_horizon_fraction": float(self.active_horizon_fraction),
            "status": str(self.status),
            "fusion_mode": str(self.fusion_mode),
            "bubble_decision_regime": str(self.bubble_decision_regime),
            "start_bubble_bps": (
                None if self.start_bubble_bps is None else float(self.start_bubble_bps)
            ),
            "bubble_z_288": float(self.bubble_z_288),
            "session_block": str(self.session_block),
            "bubble_base_branch": branch_prediction_to_dict(self.base_branch),
            "bubble_with_offer_session_branch": branch_prediction_to_dict(
                self.offer_session_branch
            ),
            "cond_herat_up_branch": branch_prediction_to_dict(
                self.cond_herat_up_branch
            ),
            "cond_herat_flat_branch": branch_prediction_to_dict(
                self.cond_herat_flat_branch
            ),
            "cond_herat_down_branch": branch_prediction_to_dict(
                self.cond_herat_down_branch
            ),
            "conditional_response_curve": dict(self.conditional_response_curve),
            "iran_auction_active": bool(self.iran_auction_active),
            "bazaar_closure_alert": bool(self.bazaar_closure_alert),
            "shield_mode": str(self.shield_mode),
            "spans_red_event": bool(self.spans_red_event),
            "conditional_scenarios": [
                dict(item) for item in self.conditional_scenarios
            ],
            "meta": dict(self.meta),
        }


@dataclass(frozen=True)
class BubbleDeskSynthesis:
    """Full 3-horizon bubble desk synthesis (5 parallel branches per horizon)."""

    schema_version: str
    tick_epoch: int
    generated_utc: str
    horizons: dict[str, BubbleHorizonVerdict]
    active_event_cluster_key: str | None = None
    experimental_priors: dict[str, Any] = field(default_factory=dict)

    def all_branch_predictions(self) -> list[BranchPrediction]:
        """Every ``5 * len(horizons)`` branch prediction for the eval ledger."""

        predictions: list[BranchPrediction] = []
        for horizon in POD_HORIZONS:
            verdict = self.horizons.get(horizon)
            if verdict is None:
                continue
            predictions.extend(
                (
                    verdict.base_branch,
                    verdict.offer_session_branch,
                    verdict.cond_herat_up_branch,
                    verdict.cond_herat_flat_branch,
                    verdict.cond_herat_down_branch,
                )
            )
        return predictions

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": str(self.schema_version),
            "tick_epoch": int(self.tick_epoch),
            "generated_utc": str(self.generated_utc),
            "active_event_cluster_key": self.active_event_cluster_key,
            "experimental_priors": dict(self.experimental_priors),
            "horizons": {
                str(horizon): verdict.to_dict()
                for horizon, verdict in self.horizons.items()
            },
            "branch_ids": list(BUBBLE_DESK_BRANCH_IDS),
        }


def branch_prediction_to_dict(branch: BranchPrediction) -> dict[str, Any]:
    """JSON-safe view of one :class:`BranchPrediction`."""

    return {
        "branch_id": str(branch.branch_id),
        "horizon": str(branch.horizon),
        "desk_group": str(branch.desk_group),
        "native_asset": str(branch.native_asset),
        "available": bool(branch.available),
        "decision_state": str(branch.decision_state),
        "abstain_reason": str(branch.abstain_reason),
        "p10_bps": None if branch.p10_bps is None else float(branch.p10_bps),
        "p50_bps": None if branch.p50_bps is None else float(branch.p50_bps),
        "p90_bps": None if branch.p90_bps is None else float(branch.p90_bps),
        "prob_up": None if branch.prob_up is None else float(branch.prob_up),
        "prob_range": (
            None if branch.prob_range is None else float(branch.prob_range)
        ),
        "prob_down": None if branch.prob_down is None else float(branch.prob_down),
        "confidence": (
            None if branch.confidence is None else float(branch.confidence)
        ),
        "meta": dict(branch.meta),
    }


# ---------------------------------------------------------------------------
# Signal indexing (PodSignal / mapping, both dict-sequence and keyed mappings)
# ---------------------------------------------------------------------------


def _signal_view(entry: Any) -> dict[str, Any] | None:
    """Read-only normalised view of a ``PodSignal`` or mapping signal."""

    if isinstance(entry, Mapping):
        data = dict(entry)
    else:
        to_dict = getattr(entry, "to_dict", None)
        if not callable(to_dict):
            return None
        try:
            payload = to_dict()
        except Exception:  # noqa: BLE001 - a bad pod signal is never load-bearing
            return None
        if not isinstance(payload, Mapping):
            return None
        data = dict(payload)
    if not data.get("pod_name") or not data.get("horizon"):
        return None
    evidence = data.get("evidence")
    data["evidence"] = dict(evidence) if isinstance(evidence, Mapping) else {}
    return data


def _index_signals(signals: Any) -> dict[tuple[str, str], dict[str, Any]]:
    """``(pod_name, horizon) -> view`` index; failures are skipped, never raised."""

    views: list[dict[str, Any]] = []
    source: Any = ()
    if isinstance(signals, Mapping):
        source = list(signals.values())
    elif signals is not None:
        source = list(signals)
    for entry in source:
        view = _signal_view(entry)
        if view is not None:
            views.append(view)
    index: dict[tuple[str, str], dict[str, Any]] = {}
    for view in views:
        index[(str(view["pod_name"]), str(view["horizon"]))] = view
    return index


def _usable(view: Mapping[str, Any] | None, tick_epoch: int) -> bool:
    """A signal is usable only when ``OK``, unexpired and causally in the future."""

    if view is None:
        return False
    if str(view.get("status") or "") != "OK":
        return False
    evidence = view.get("evidence") or {}
    if bool(evidence.get("expired")):
        return False
    try:
        target_epoch = int(float(evidence.get("target_epoch") or 0))
    except (TypeError, ValueError):
        target_epoch = 0
    if target_epoch > 0 and target_epoch <= int(tick_epoch):
        return False
    return True


# ---------------------------------------------------------------------------
# Tehran session block label + Abshodeh open-fraction clock
# ---------------------------------------------------------------------------


def _tehran_session_block(epoch: int | float) -> str:
    """Tehran Abshodeh session block (mirrors ``specialists_v2.session_block_of``)."""

    try:
        hour = datetime.fromtimestamp(float(epoch), tz=TEHRAN_TZ).hour
    except (TypeError, ValueError, OSError, OverflowError):
        return _CLOSED_BLOCK
    if 9 <= hour < 11:
        return _OPEN_BLOCK
    if 11 <= hour < 15:
        return _MIDDAY_BLOCK
    if 15 <= hour < 18:
        return _AFTERNOON_BLOCK
    if 18 <= hour < 20:
        return _EVENING_BLOCK
    if 20 <= hour < 22:
        return _PRE_CLOSE_BLOCK
    return _CLOSED_BLOCK


def compute_tehran_open_fraction(start_epoch: int, end_epoch: int) -> float:
    """Fraction of ``[start_epoch, end_epoch]`` the Tehran bazaar is open.

    Samples :func:`is_tehran_abshodeh_open` every 300s (5m) and always includes
    ``end_epoch``; the result is clamped into ``[0.0, 1.0]``.
    """

    try:
        start = int(start_epoch)
        end = int(end_epoch)
    except (TypeError, ValueError):
        return 0.0
    if end < start:
        start, end = end, start
    samples = list(range(start, end, _MARKET_CLOCK_SAMPLE_SEC))
    samples.append(end)
    try:
        flags = [1.0 if is_tehran_abshodeh_open(ts) else 0.0 for ts in samples]
    except (TypeError, ValueError, OSError, OverflowError):
        return 0.0
    if not flags:
        return 0.0
    return _clip(float(sum(flags)) / float(len(flags)), 0.0, 1.0)


def normalise_canonical_clocks(
    clocks: Mapping[str, Any] | None,
    *,
    tick_epoch: int,
    ohlcv_db_path: Path | str | None,
) -> dict[str, CanonicalHorizonClock]:
    """Return the canonical clock per horizon (reusing supplied clocks)."""

    tick = int(tick_epoch)
    resolved: dict[str, CanonicalHorizonClock] = {}
    supplied = dict(clocks or {})
    for horizon in POD_HORIZONS:
        raw = supplied.get(horizon)
        data: Mapping[str, Any] | None = None
        if isinstance(raw, CanonicalHorizonClock):
            resolved[horizon] = raw
            continue
        if isinstance(raw, Mapping):
            data = raw
        if data is None:
            continue
        origin = int(_f(data.get("origin_bar_epoch"), 0) or 0)
        seconds = int(HORIZON_SECONDS.get(horizon, 0))
        if origin <= 0:
            continue
        target = int(_f(data.get("target_epoch"), 0) or (origin + seconds))
        resolved[horizon] = CanonicalHorizonClock(
            tick_epoch=int(_f(data.get("tick_epoch"), tick) or tick),
            horizon=horizon,
            origin_bar_epoch=origin,
            target_epoch=target,
            tehran_date=str(data.get("tehran_date") or ""),
            event_cluster_key=str(data.get("event_cluster_key") or ""),
            xau_state=str(data.get("xau_state") or ""),
            herat_state=str(data.get("herat_state") or ""),
            tehran_state=str(data.get("tehran_state") or ""),
            crosses_overnight=bool(data.get("crosses_overnight")),
        )
    missing = [h for h in POD_HORIZONS if h not in resolved]
    if missing:
        fallback = resolve_canonical_clocks(
            tick, ohlcv_db_path, horizons=tuple(missing)
        )
        resolved.update(fallback)
    return resolved



# ---------------------------------------------------------------------------
# Strictly causal SQLite loaders: log-bubble levels, absorption, reopen sigma
# ---------------------------------------------------------------------------


def _closed_series_bars(
    conn: sqlite3.Connection, series_code: str, *, start_epoch: int, end_epoch: int
) -> tuple[list[int], list[float]]:
    """Closed 5m closes of one series as exact bar-close epochs (``<= end``)."""

    try:
        rows = conn.execute(
            """
            SELECT bar_epoch, close
            FROM rollup_bars
            WHERE timeframe = '5m' AND series_code = ?
              AND bar_epoch >= ? AND bar_epoch <= ?
            ORDER BY bar_epoch ASC
            """,
            (str(series_code), int(start_epoch) - _BAR_SHIFT_5M_SEC, int(end_epoch)),
        ).fetchall()
    except sqlite3.Error:
        return [], []
    epochs: list[int] = []
    closes: list[float] = []
    for row in rows:
        bar_epoch = int(_f(row[0]))
        close = _f(row[1])
        close_epoch = bar_epoch + _BAR_SHIFT_5M_SEC
        if close_epoch > int(end_epoch) or close <= 0.0:
            continue
        epochs.append(close_epoch)
        closes.append(close)
    return epochs, closes


def _carried_close(
    epochs: Sequence[int], closes: Sequence[float], at_epoch: int
) -> float | None:
    """Last closed value at or before ``at_epoch`` (``None`` when none exists)."""

    position = bisect.bisect_right(epochs, int(at_epoch)) - 1
    if position < 0 or position >= len(closes):
        return None
    value = float(closes[position])
    return value if value > 0.0 else None


def _bubble_level_series(
    conn: sqlite3.Connection, *, start_epoch: int, end_epoch: int
) -> tuple[list[int], list[float], list[float]]:
    """Causal ``(epochs, log_bubble_bps, parity_toman)`` for closed Abshodeh bars.

    ``HERAT_PAPER_TOMORROW`` and ``XAUUSD`` are *carried* forward from their last
    closed bar at or before each Abshodeh close epoch, so a Saturday Tehran tick
    still computes exact parity with Friday's last global gold print.
    """

    absh_epochs, absh_closes = _closed_series_bars(
        conn, ABSHODEH_SERIES, start_epoch=start_epoch, end_epoch=end_epoch
    )
    if not absh_epochs:
        return [], [], []
    herat_epochs, herat_closes = _closed_series_bars(
        conn,
        HERAT_SERIES,
        start_epoch=start_epoch - _CARRY_LOOKBACK_SEC,
        end_epoch=end_epoch,
    )
    xau_epochs, xau_closes = _closed_series_bars(
        conn,
        XAU_SERIES,
        start_epoch=start_epoch - _CARRY_LOOKBACK_SEC,
        end_epoch=end_epoch,
    )
    epochs: list[int] = []
    levels: list[float] = []
    parities: list[float] = []
    for index, bar_epoch in enumerate(absh_epochs):
        herat = _carried_close(herat_epochs, herat_closes, bar_epoch)
        xau = _carried_close(xau_epochs, xau_closes, bar_epoch)
        if herat is None or xau is None:
            continue
        level = log_bubble_bps(absh_closes[index], xau, herat)
        if level is None:
            continue
        epochs.append(bar_epoch)
        levels.append(float(level))
        parities.append(float(xau) * float(herat) * MESGHAL_PER_OUNCE_FACTOR)
    return epochs, levels, parities


def _rolling_bubble_z(levels: Sequence[float]) -> float:
    """z-score of the latest bubble level versus its last 288 causal bars."""

    if len(levels) < 30:
        return 0.0
    window = [float(value) for value in levels[-_SESSION_BUBBLE_Z_WINDOW :]]
    mean = statistics.fmean(window)
    std = statistics.pstdev(window) if len(window) > 1 else 0.0
    if std <= 0.0:
        return 0.0
    return round((float(levels[-1]) - mean) / std, 4)



def load_empirical_bubble_absorption(
    ohlcv_db_path: Path | str | None,
    *,
    origin_bar_epoch: int,
    horizon: str,
    session_block: str,
    lookback_days: int = 14,
    priors: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Strictly causal empirical ``beta(Delta B ~ r_parity)`` + session prior.

    Every matched pair ``(ep0, ep1 = ep0 + horizon)`` uses only closed bars,
    skips Tehran-overnight horizons and clips ``|Delta B| > 400`` /
    ``|r_parity| > 400`` bps outliers. Fewer than 24 valid windows falls back to
    the deterministic experimental priors.
    """

    resolved = resolve_desk_bubble_priors(priors)
    key = str(horizon)
    origin = int(origin_bar_epoch)
    horizon_sec = int(HORIZON_SECONDS.get(key, 3_600))
    fallback_beta = _prior_map(resolved, "fallback_absorption_beta").get(key, -0.42)
    fallback_parity_sigma = _prior_map(
        resolved, "fallback_parity_sigma_bps"
    ).get(key, 38.0)
    fallback_bubble_sigma = _prior_map(
        resolved, "fallback_bubble_sigma_bps"
    ).get(key, 32.0)
    session_cap = _prior_map(resolved, "session_adj_cap_bps").get(key, 6.0)
    session_eb_n = max(_f(resolved.get("session_eb_prior_n"), 40.0), 1.0)
    beta_min = _f(resolved.get("beta_min"), -0.85)
    beta_max = _f(resolved.get("beta_max"), -0.05)

    result: dict[str, Any] = {
        "horizon": key,
        "session_block": str(session_block),
        "available": False,
        "n_samples": 0,
        "empirical_beta": round(float(fallback_beta), 4),
        "empirical_parity_sigma_bps": round(float(fallback_parity_sigma), 3),
        "empirical_bubble_sigma_bps": round(float(fallback_bubble_sigma), 3),
        "empirical_resid_sigma_bps": round(0.85 * float(fallback_bubble_sigma), 3),
        "session_delta_b_mean_bps": 0.0,
        "session_n": 0,
        "session_shrinkage": 0.0,
        "latest_bubble_bps": None,
        "bubble_z_288_fallback": 0.0,
        "source": "EXPERIMENTAL_PRIOR_FALLBACK",
    }
    conn = _open_readonly_sqlite(ohlcv_db_path)
    if conn is None:
        return result
    try:
        epochs, levels, parities = _bubble_level_series(
            conn,
            start_epoch=origin - max(int(lookback_days), 1) * 86_400,
            end_epoch=origin,
        )
    finally:
        conn.close()
    if not epochs:
        return result

    result["available"] = True
    result["latest_bubble_bps"] = round(float(levels[-1]), 3)
    result["bubble_z_288_fallback"] = _rolling_bubble_z(levels)

    windows: list[tuple[int, float, float]] = []
    for index, epoch0 in enumerate(epochs):
        target = epoch0 + horizon_sec
        position = bisect.bisect_left(epochs, target)
        if position >= len(epochs):
            continue
        epoch1 = epochs[position]
        if abs(epoch1 - target) > _BAR_SHIFT_5M_SEC:
            continue
        if crosses_tehran_overnight(epoch0, epoch1):
            continue
        delta_b = float(levels[position]) - float(levels[index])
        r_parity = log_return_bps(parities[index], parities[position])
        if r_parity is None:
            continue
        if abs(delta_b) > _OUTLIER_CLIP_BPS or abs(r_parity) > _OUTLIER_CLIP_BPS:
            continue
        windows.append((epoch0, delta_b, float(r_parity)))


    n_samples = len(windows)
    result["n_samples"] = int(n_samples)
    if n_samples >= _EMPIRICAL_MIN_SAMPLES:
        db_values = [window[1] for window in windows]
        r_values = [window[2] for window in windows]
        mean_r = statistics.fmean(r_values)
        var_r = statistics.fmean([(value - mean_r) ** 2 for value in r_values])
        mean_db = statistics.fmean(db_values)
        cov = statistics.fmean(
            [
                (r_values[i] - mean_r) * (db_values[i] - mean_db)
                for i in range(n_samples)
            ]
        )
        if var_r > 1e-6:
            beta = _clip(cov / var_r, beta_min, beta_max)
            residuals = [
                db_values[i] - beta * r_values[i] for i in range(n_samples)
            ]
            parity_sigma = statistics.stdev(r_values) if n_samples > 1 else 0.0
            bubble_sigma = statistics.stdev(db_values) if n_samples > 1 else 0.0
            resid_sigma = statistics.stdev(residuals) if n_samples > 1 else 0.0
            result["empirical_beta"] = round(float(beta), 4)
            result["empirical_parity_sigma_bps"] = round(
                max(float(parity_sigma), 1.0), 3
            )
            result["empirical_bubble_sigma_bps"] = round(
                max(float(bubble_sigma), 1.0), 3
            )
            result["empirical_resid_sigma_bps"] = round(
                max(float(resid_sigma), 0.50 * max(float(bubble_sigma), 1.0)), 3
            )
            result["source"] = "EMPIRICAL_OLS"

    session_db = [
        window[1]
        for window in windows
        if _tehran_session_block(window[0]) == str(session_block)
    ]
    session_n = len(session_db)
    result["session_n"] = int(session_n)
    if session_n > 0:
        shrink = session_n / (session_n + session_eb_n)
        raw_mean = statistics.fmean(session_db) * shrink
        result["session_shrinkage"] = round(float(shrink), 4)
        result["session_delta_b_mean_bps"] = round(
            _clip(raw_mean, -session_cap, session_cap), 3
        )
    return result


def load_empirical_bubble_reopen_sigma_bps(
    ohlcv_db_path: Path | str | None,
    *,
    origin_bar_epoch: int,
    horizon: str,
    lookback_days: int = 60,
    fallback_sigma_bps: float | None = None,
) -> tuple[float, int]:
    """Strictly causal empirical Tehran reopen ``Delta B`` sigma ``(sigma, gaps)``.

    Only genuine overnight closures count: a gap must be between 8h and 48h
    **and** the pre-close bar must already sit outside the Abshodeh session
    (``not is_tehran_abshodeh_open(epochs[i] + 3600)``), so a mid-day feed
    outage can never masquerade as an overnight gap. The post-reopen bubble is
    taken ``min(horizon, 4h)`` after the reopen bar (else the reopen bar).
    """

    key = str(horizon)
    default_fallback = _f(
        (BUBBLE_DESK_DEFAULT_PRIORS["reopen_fallback_sigma_bps"] or {}).get(key),
        38.0,
    )
    fallback = (
        max(_f(fallback_sigma_bps, default_fallback), _REOPEN_SIGMA_HARD_FLOOR_BPS)
        if fallback_sigma_bps is not None
        else max(default_fallback, _REOPEN_SIGMA_HARD_FLOOR_BPS)
    )
    origin = int(origin_bar_epoch)
    horizon_sec = int(HORIZON_SECONDS.get(key, 3_600))
    conn = _open_readonly_sqlite(ohlcv_db_path)
    if conn is None:
        return (fallback, 0)
    try:
        epochs, levels, _parities = _bubble_level_series(
            conn,
            start_epoch=origin - max(int(lookback_days), 1) * 86_400,
            end_epoch=origin,
        )
    finally:
        conn.close()
    deltas: list[float] = []
    for index in range(len(epochs) - 1):
        gap_sec = epochs[index + 1] - epochs[index]
        if gap_sec < _CLOSE_GAP_MIN_SEC or gap_sec > _CLOSE_GAP_MAX_SEC:
            continue
        try:
            pre_close_closed = not is_tehran_abshodeh_open(epochs[index] + 3_600)
        except (TypeError, ValueError, OSError, OverflowError):
            continue
        if not pre_close_closed:
            continue
        reopen_epoch = epochs[index + 1]
        target_epoch = reopen_epoch + min(horizon_sec, _REOPEN_MAX_POST_SEC)
        position = bisect.bisect_left(epochs, target_epoch)
        if position < len(epochs) and epochs[position] - target_epoch <= 3_600:
            post_level = levels[position]
        else:
            post_level = levels[index + 1]
        value = float(post_level) - float(levels[index])
        if abs(value) > _OUTLIER_CLIP_BPS:
            continue
        deltas.append(value)
    n_gaps = int(len(deltas))
    if n_gaps < _REOPEN_MIN_GAPS:
        return (round(float(fallback), 3), n_gaps)
    rms = math.sqrt(statistics.fmean([value * value for value in deltas]))
    return (round(max(float(rms), _REOPEN_SIGMA_HARD_FLOOR_BPS), 3), n_gaps)



def _flow_bars(
    conn: sqlite3.Connection,
    series_code: str,
    *,
    start_epoch: int,
    end_epoch: int,
) -> list[dict[str, float]]:
    """Closed 5m OHLCV + buy/sell counts (missing count columns default to 0)."""

    def _query(columns: str) -> list[sqlite3.Row]:
        return conn.execute(
            f"""
            SELECT {columns}
            FROM rollup_bars
            WHERE timeframe = '5m' AND series_code = ?
              AND bar_epoch >= ? AND bar_epoch <= ?
            ORDER BY bar_epoch ASC
            """,
            (str(series_code), int(start_epoch) - _BAR_SHIFT_5M_SEC, int(end_epoch)),
        ).fetchall()

    try:
        rows = _query("bar_epoch, open, high, low, close, buy_count, sell_count")
        has_counts = True
    except sqlite3.Error:
        try:
            rows = _query("bar_epoch, open, high, low, close")
            has_counts = False
        except sqlite3.Error:
            return []
    bars: list[dict[str, float]] = []
    for row in rows:
        bar_epoch = int(_f(row[0]))
        close = _f(row[4])
        close_epoch = bar_epoch + _BAR_SHIFT_5M_SEC
        if close_epoch > int(end_epoch) or close <= 0.0:
            continue
        bars.append(
            {
                "close_epoch": float(close_epoch),
                "open": _f(row[1], close),
                "high": _f(row[2], close),
                "low": _f(row[3], close),
                "close": close,
                "buy_count": _f(row[5]) if has_counts else 0.0,
                "sell_count": _f(row[6]) if has_counts else 0.0,
            }
        )
    return bars


def _cvd_z_score(nets: Sequence[float], *, n_recent: int) -> float:
    """z-score of the most recent ``n_recent`` net-flow bars versus the window."""

    cleaned = [float(value) for value in nets if math.isfinite(float(value))]
    if len(cleaned) < max(int(n_recent), 2):
        return 0.0
    recent = cleaned[-max(int(n_recent), 1) :]
    baseline = cleaned[: -len(recent)] or cleaned
    mean = statistics.fmean(baseline)
    std = statistics.pstdev(baseline) if len(baseline) > 1 else 0.0
    if std <= 0.0:
        return 0.0
    return round(
        (statistics.fmean(recent) - mean) / (std / math.sqrt(len(recent))), 4
    )


def load_abshodeh_offer_features_from_db(
    ohlcv_db_path: Path | str | None,
    *,
    origin_bar_epoch: int,
) -> dict[str, Any]:
    """Strictly causal ``Delta B``-native offer/book/session features.

    Reads **only** closed 5m ``ABSHODEH_PAPER_TOMORROW``,
    ``ABSHODEH_PHYSICAL_TOMORROW`` and ``ABSHODEH_SWIM_TOMORROW``
    ``close``/``buy_count``/``sell_count`` over the last 24h. It never touches
    ``offer_microstructure_pod.pred_bps`` (an Abshodeh-return native) and never
    the visual-only ``HERAT_TRADES`` series.
    """

    origin = int(origin_bar_epoch)
    empty: dict[str, Any] = {
        "available": False,
        "source": "OHLCV_DB",
        "abshodeh_log_bs_1h": 0.0,
        "abshodeh_cvd_1h_z": 0.0,
        "paper_minus_physical_bps": 0.0,
        "paper_minus_swim_bps": 0.0,
        "buy_count_1h": 0.0,
        "sell_count_1h": 0.0,
        "physical_age_sec": None,
        "swim_age_sec": None,
    }
    conn = _open_readonly_sqlite(ohlcv_db_path)
    if conn is None:
        return empty
    window_start = origin - 86_400
    try:
        paper = _flow_bars(
            conn, ABSHODEH_SERIES, start_epoch=window_start, end_epoch=origin
        )
        physical = _flow_bars(
            conn,
            PHYSICAL_TOMORROW_SERIES,
            start_epoch=window_start,
            end_epoch=origin,
        )
        swim = _flow_bars(
            conn, SWIM_TOMORROW_SERIES, start_epoch=window_start, end_epoch=origin
        )
    finally:
        conn.close()
    if not paper:
        return empty

    hour_start = origin - 3_600
    buy_1h = sum(
        float(bar["buy_count"])
        for bar in paper
        if int(bar["close_epoch"]) > hour_start
    )
    sell_1h = sum(
        float(bar["sell_count"])
        for bar in paper
        if int(bar["close_epoch"]) > hour_start
    )
    log_bs_1h = math.log((buy_1h + 1.0) / (sell_1h + 1.0))
    nets = [
        float(bar["buy_count"]) - float(bar["sell_count"]) for bar in paper
    ]
    cvd_z = _cvd_z_score(nets, n_recent=12) if nets else 0.0

    paper_close = float(paper[-1]["close"])
    physical_close = float(physical[-1]["close"]) if physical else 0.0
    swim_close = float(swim[-1]["close"]) if swim else 0.0
    physical_age = (
        int(origin - int(physical[-1]["close_epoch"])) if physical else None
    )
    swim_age = int(origin - int(swim[-1]["close_epoch"])) if swim else None
    paper_minus_physical = 0.0
    if (
        physical_close > 0.0
        and physical_age is not None
        and physical_age <= _OFFER_MAX_BAR_AGE_SEC
    ):
        paper_minus_physical = log_return_bps(physical_close, paper_close) or 0.0
    paper_minus_swim = 0.0
    if (
        swim_close > 0.0
        and swim_age is not None
        and swim_age <= _OFFER_MAX_BAR_AGE_SEC
    ):
        paper_minus_swim = log_return_bps(swim_close, paper_close) or 0.0

    return {
        "available": True,
        "source": "OHLCV_DB",
        "abshodeh_log_bs_1h": round(float(log_bs_1h), 4),
        "abshodeh_cvd_1h_z": round(float(cvd_z), 4),
        "paper_minus_physical_bps": round(float(paper_minus_physical), 3),
        "paper_minus_swim_bps": round(float(paper_minus_swim), 3),
        "buy_count_1h": round(float(buy_1h), 3),
        "sell_count_1h": round(float(sell_1h), 3),
        "physical_age_sec": physical_age,
        "swim_age_sec": swim_age,
    }



# ---------------------------------------------------------------------------
# Phase 0B shield context on ``channel="BUBBLE"`` + Iran bullion/coin auction
# ---------------------------------------------------------------------------

_AUCTION_ARCHETYPE = "IR_GOLD_COIN_AUCTION"
_UNCONFIRMED_AUCTION_SOURCE = "recurring_watch_ir_auction"


def _auction_schedule_confirmed(event: Mapping[str, Any]) -> bool:
    """True only for a dated/confirmed auction; unconfirmed placeholders are False."""

    if str(event.get("source") or "") == _UNCONFIRMED_AUCTION_SOURCE:
        return False
    if not bool(event.get("is_exact_time", True)):
        return False
    confirmed = event.get("schedule_confirmed")
    if confirmed is None:
        raw = event.get("raw_payload")
        if raw is None:
            raw = event.get("raw_payload_json")
        if isinstance(raw, str) and raw.strip():
            try:
                raw = json.loads(raw)
            except ValueError:
                raw = None
        if isinstance(raw, Mapping):
            confirmed = raw.get("schedule_confirmed")
    return confirmed is not False


def _is_confirmed_auction_event(event: Mapping[str, Any]) -> bool:
    """Auction gate for ``desk_bubble``: dated and schedule-confirmed."""

    if str(event.get("archetype") or "") != _AUCTION_ARCHETYPE:
        return False
    return _auction_schedule_confirmed(event)


def _load_red_events(db_path: Path | str | None) -> list[dict[str, Any]]:
    """Read-only ``RED_TIER1`` events (empty list when the DB is absent)."""

    if db_path is None:
        return []
    target = Path(db_path)
    if not target.exists():
        return []
    try:
        with MacroCalendarStore(target) as store:
            return list(store.get_events(importance="RED_TIER1"))
    except (sqlite3.Error, OSError, ValueError):
        return []


def load_bubble_shield_context(
    macro_calendar_db_path: Path | str | None,
    *,
    tick_epoch: int,
    clocks: Mapping[str, CanonicalHorizonClock],
) -> dict[str, Any]:
    """Phase 0B shields for the ``BUBBLE`` channel only (fail-open to ``CLEAR``).

    The Iran Center for Gold & Currency Exchange bullion/coin auction maps to
    ``["BUBBLE", "HERAT"]``: its event ids are surfaced so the desk can apply
    the ``Delta B``-native auction compression only while that auction is truly
    blocking or spanning a horizon.
    """

    tick = int(tick_epoch)
    windows: dict[str, tuple[int, int]] = {}
    for horizon, clock in clocks.items():
        windows[str(horizon)] = (
            int(clock.origin_bar_epoch),
            int(clock.target_epoch),
        )
    events = _load_red_events(macro_calendar_db_path)
    auction_ids = {
        str(event.get("event_id") or "")
        for event in events
        if _is_confirmed_auction_event(event)
    }
    auction_ids.discard("")
    shields: dict[str, dict[str, Any]] = {}
    cluster_key: str | None = None
    if events:
        try:
            evaluated = evaluate_horizon_event_shields(
                events, tick_epoch=tick, horizons=windows, channel="BUBBLE"
            )
            raw_horizons = evaluated.get("horizons")
            if isinstance(raw_horizons, Mapping):
                shields = {
                    str(key): dict(value)
                    for key, value in raw_horizons.items()
                    if isinstance(value, Mapping)
                }
            raw_cluster = evaluated.get("active_event_cluster_key")
            cluster_key = str(raw_cluster) if raw_cluster else None
        except Exception:  # noqa: BLE001 - the shield is never load-bearing
            shields = {}
    if not shields:
        for horizon, (origin, target) in windows.items():
            shields[horizon] = {
                "horizon": horizon,
                "origin_epoch": int(origin),
                "target_epoch": int(target),
                "shield_mode": "CLEAR",
                "enforce_abstain": False,
                "abstain_reason": "",
                "spans_red_event": False,
                "widen_band_prior": 1.0,
                "blocking_events": [],
                "spanning_events": [],
                "experimental_prior": True,
            }
    return {
        "horizons": shields,
        "active_event_cluster_key": cluster_key,
        "channel": "BUBBLE",
        "iran_auction_event_ids": sorted(auction_ids),
    }


def _horizon_shield(
    shield_context: Mapping[str, Any], horizon: str
) -> dict[str, Any]:
    """One horizon's shield verdict (fail-open ``CLEAR``)."""

    horizons = shield_context.get("horizons")
    block = (
        dict(horizons.get(str(horizon)) or {})
        if isinstance(horizons, Mapping)
        else {}
    )
    block.setdefault("shield_mode", "CLEAR")
    block.setdefault("enforce_abstain", False)
    block.setdefault("abstain_reason", "")
    block.setdefault("spans_red_event", False)
    block.setdefault("widen_band_prior", 1.0)
    block.setdefault("blocking_events", [])
    block.setdefault("spanning_events", [])
    return block



def _shield_scenarios(shield: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Up to three pre-event conditional scenarios from the blocking event."""

    events = list(shield.get("blocking_events") or []) or list(
        shield.get("spanning_events") or []
    )
    for event in events[:1]:
        if not isinstance(event, Mapping):
            continue
        scenarios = event.get("pre_event_scenarios")
        if not isinstance(scenarios, Mapping):
            continue
        prepared: list[dict[str, Any]] = []
        for key in ("ABOVE_FORECAST", "INLINE", "BELOW_FORECAST"):
            block = scenarios.get(key)
            if isinstance(block, Mapping):
                item = {"scenario": str(key)}
                item.update(dict(block))
                prepared.append(item)
        if prepared:
            return prepared[:3]
    return []


def _iran_auction_active(
    shield: Mapping[str, Any], shield_context: Mapping[str, Any]
) -> bool:
    """True while an ``IR_GOLD_COIN_AUCTION`` blocks or spans this horizon."""

    auction_ids = {
        str(item)
        for item in (shield_context.get("iran_auction_event_ids") or [])
        if str(item)
    }
    if not auction_ids:
        return False
    events = list(shield.get("blocking_events") or []) + list(
        shield.get("spanning_events") or []
    )
    return any(
        str(event.get("event_id") or "") in auction_ids
        for event in events
        if isinstance(event, Mapping)
    )


# ---------------------------------------------------------------------------
# Contextual labels (never Abshodeh predictions): bubble_z_288 + session_block
# ---------------------------------------------------------------------------


def _bubble_z_288(
    index: Mapping[tuple[str, str], Mapping[str, Any]],
    *,
    tick_epoch: int,
    fallback: float,
) -> float:
    """Contextual ``market_regime_pod.evidence["bubble_z_288"]`` (clamped)."""

    for horizon in POD_HORIZONS:
        view = index.get(("market_regime_pod", horizon))
        if not _usable(view, tick_epoch):
            continue
        evidence = dict((view or {}).get("evidence") or {})
        value = _opt_float(evidence.get("bubble_z_288"))
        if value is not None:
            return round(_clip(float(value), -12.0, 12.0), 4)
    return round(_clip(_f(fallback), -12.0, 12.0), 4)


def _session_block_label(
    index: Mapping[tuple[str, str], Mapping[str, Any]],
    *,
    tick_epoch: int,
    origin_bar_epoch: int,
) -> str:
    """Contextual ``regime_time_pod.evidence["session_block"]`` label only."""

    for horizon in POD_HORIZONS:
        view = index.get(("regime_time_pod", horizon))
        if not _usable(view, tick_epoch):
            continue
        evidence = dict((view or {}).get("evidence") or {})
        block = str(evidence.get("session_block") or "").strip()
        if block:
            return block
    return _tehran_session_block(origin_bar_epoch)


def _bazaar_closure_alert(
    index: Mapping[tuple[str, str], Mapping[str, Any]], *, tick_epoch: int
) -> bool:
    """Denial-guarded bazaar-closure label from the ``iran_news_pod`` surface."""

    for horizon in POD_HORIZONS:
        view = index.get(("iran_news_pod", horizon))
        if not _usable(view, tick_epoch):
            continue
        evidence = dict((view or {}).get("evidence") or {})
        if not bool(evidence.get("bazaar_closure_alert")):
            continue
        status_counts = dict(evidence.get("event_status_counts") or {})
        live_cnt = (
            int(_f(status_counts.get("OCCURRED")))
            + int(_f(status_counts.get("ANNOUNCED")))
            + int(_f(status_counts.get("SPECULATION")))
        )
        denied = (
            int(_f(status_counts.get("DENIED")))
            + int(_f(status_counts.get("CANCELLED")))
        ) > 0
        denied_only = denied and live_cnt == 0
        if not denied_only:
            return True
    return False


def _expected_parity_bps(
    xau_synthesis: Any, herat_synthesis: Any, horizon: str
) -> float:
    """Upstream ``E[r_parity]`` from the XAU + Herat fused desks (open only)."""

    key = str(horizon)
    expected = 0.0
    for synthesis, state_attr in (
        (xau_synthesis, "xau_market_state"),
        (herat_synthesis, "herat_market_state"),
    ):
        if synthesis is None:
            continue
        horizons = getattr(synthesis, "horizons", None)
        verdict = dict(horizons).get(key) if isinstance(horizons, Mapping) else None
        if verdict is None:
            continue
        if str(getattr(verdict, state_attr, "") or "") == "CLOSED_FULL_HORIZON":
            continue
        branch = getattr(verdict, "fused_branch", None)
        if branch is None or not bool(getattr(branch, "available", True)):
            continue
        expected += _f(getattr(branch, "p50_bps", 0.0))
    return round(float(expected), 3)



# ---------------------------------------------------------------------------
# Smooth conditional response helper for the Phase 4A master brain
# ---------------------------------------------------------------------------


def _conditional_curve(
    verdict_or_curve: Any,
) -> dict[str, Any]:
    """Resolve the conditional response curve from a verdict or a mapping."""

    if verdict_or_curve is None:
        return {}
    curve = getattr(verdict_or_curve, "conditional_response_curve", None)
    if isinstance(curve, Mapping):
        return dict(curve)
    if isinstance(verdict_or_curve, Mapping):
        nested = verdict_or_curve.get("conditional_response_curve")
        if isinstance(nested, Mapping):
            return dict(nested)
        return dict(verdict_or_curve)
    return {}


def predict_conditional_delta_bubble(
    verdict_or_curve: BubbleHorizonVerdict | Mapping[str, Any] | Any,
    parity_move_bps: float,
) -> tuple[float, float]:
    """Smooth piecewise-linear ``E[Delta B | r_parity]`` + conditional residual.

    Returns ``(expected_delta_b_bps, cond_resid_sigma_bps)``. The slope is the
    causally estimated empirical absorption ``beta`` modulated by the bubble
    z-score, the Abshodeh offer imbalance and the Iran bullion auctions, so a
    parity rally compresses more when the bubble is already rich.
    """

    curve = _conditional_curve(verdict_or_curve)
    flat = _f(curve.get("flat_p50_bps"), 0.0)
    beta_up = _f(curve.get("beta_up"), -0.42)
    beta_down = _f(curve.get("beta_down"), -0.42)
    sigma = max(_f(curve.get("cond_resid_sigma_bps"), 24.0), 0.0)
    move = _f(parity_move_bps, 0.0)
    beta = beta_up if move >= 0.0 else beta_down
    return (round(flat + beta * move, 3), round(sigma, 3))



# ---------------------------------------------------------------------------
# Branch 1: bubble_base (native Delta B from bubble_pod, causal fallback)
# ---------------------------------------------------------------------------


def _build_bubble_base_branch(
    index: Mapping[tuple[str, str], Mapping[str, Any]],
    *,
    horizon: str,
    tick_epoch: int,
    empirical: Mapping[str, Any],
    priors: Mapping[str, Any],
) -> BranchPrediction:
    """``bubble_base``: preserve the validated ``bubble_pod`` native ``Delta B``.

    ``bubble_pod.pred_bps`` is **already** a log-bubble delta in bps
    (``log_convert=False`` in the eval ledger), so it is used verbatim - never
    re-scaled through ``simple_to_log_bps`` (which would corrupt the edge).
    """

    key = str(horizon)
    deadband = _deadband_for(key)
    fallback_sigma = _prior_map(priors, "fallback_bubble_sigma_bps").get(key, 32.0)
    view = index.get(("bubble_pod", key))

    if _usable(view, tick_epoch):
        evidence = dict((view or {}).get("evidence") or {})
        p50 = _f((view or {}).get("pred_bps"))
        sigma = max(_f(evidence.get("sigma_bps"), fallback_sigma), 1.0)
        p10 = _opt_float((view or {}).get("p10_bps"))
        p90 = _opt_float((view or {}).get("p90_bps"))
        if p10 is None:
            p10 = p50 - _Z80 * sigma
        if p90 is None:
            p90 = p50 + _Z80 * sigma
        lo = min(float(p10), float(p50), float(p90))
        hi = max(float(p10), float(p50), float(p90))
        band = (round(lo, 3), round(p50, 3), round(hi, 3))
        probs = gaussian_event_probs(band[0], band[1], band[2], deadband)
        decision, reason = _decide(*probs, priors=priors)
        start_bubble = _opt_float(evidence.get("start_bubble_bps"))
        return _branch(
            "bubble_base",
            key,
            available=True,
            p10=band[0],
            p50=band[1],
            p90=band[2],
            prob_up=probs[0],
            prob_range=probs[1],
            prob_down=probs[2],
            confidence=_clip(_f((view or {}).get("confidence"), 0.45), 0.0, 1.0),
            decision_state=decision,
            abstain_reason=reason,
            meta={
                "source": "BUBBLE_POD_NATIVE",
                "source_kind": "BUBBLE_POD_NATIVE",
                "bundle_id": str(evidence.get("bundle_id") or ""),
                "native_target": "LOG_BUBBLE_BPS",
                "log_convert": False,
                "start_bubble_bps": (
                    None if start_bubble is None else round(float(start_bubble), 3)
                ),
                "bubble_z_288": _opt_float(evidence.get("bubble_z_288")),
                "agreement_ratio": _f(evidence.get("agreement_ratio")),
                "fusion_source": str(evidence.get("fusion_source") or ""),
                "sigma_bps": round(float(sigma), 3),
                "deadband_bps": deadband,
                "predicts_abshodeh_return": False,
                "target_purity_audit": "DELTA_B_NATIVE_NO_ABSHODEH_POD_PRED",
            },
        )

    latest = _opt_float(empirical.get("latest_bubble_bps"))
    if latest is not None:
        p50 = _clip(-0.15 * float(latest), -15.0, 15.0)
        sigma = max(
            _f(empirical.get("empirical_bubble_sigma_bps"), fallback_sigma),
            4.0,
        )
        band = _band_from_center(p50, sigma)
        probs = gaussian_event_probs(band[0], band[1], band[2], deadband)
        decision, reason = _decide(*probs, priors=priors)
        return _branch(
            "bubble_base",
            key,
            available=True,
            p10=band[0],
            p50=band[1],
            p90=band[2],
            prob_up=probs[0],
            prob_range=probs[1],
            prob_down=probs[2],
            confidence=0.40,
            decision_state=decision,
            abstain_reason=reason,
            meta={
                "source": "EMPIRICAL_FALLBACK",
                "source_kind": "EMPIRICAL_FALLBACK",
                "bundle_id": "",
                "native_target": "LOG_BUBBLE_BPS",
                "log_convert": False,
                "start_bubble_bps": round(float(latest), 3),
                "mean_reversion_coef": -0.15,
                "sigma_bps": round(float(sigma), 3),
                "deadband_bps": deadband,
                "predicts_abshodeh_return": False,
                "target_purity_audit": "DELTA_B_NATIVE_NO_ABSHODEH_POD_PRED",
            },
        )

    return _unavailable(
        "bubble_base",
        key,
        "BUBBLE_SIGNAL_UNAVAILABLE",
        meta={
            "desk_part": "BUBBLE_BASE",
            "native_target": "LOG_BUBBLE_BPS",
            "predicts_abshodeh_return": False,
            "target_purity_audit": "DELTA_B_NATIVE_NO_ABSHODEH_POD_PRED",
        },
    )



def _bubble_decision_gate(
    probs: Sequence[float],
    *,
    mode: str,
    p50: float,
    sigma: float,
    shield: Mapping[str, Any],
    priors: Mapping[str, Any],
) -> tuple[str, str, str]:
    """``(decision_state, abstain_reason, bubble_decision_regime)``."""

    if mode == "CLOSED_ZERO":
        return ("ABSTAIN", "TEHRAN_CLOSED_FULL_HORIZON", "BUBBLE_STALE_OR_CLOSED")
    if mode == "BAZAAR_CLOSURE_ABSTAIN":
        return ("ABSTAIN", "BAZAAR_CLOSURE_ALERT", "BUBBLE_STALE_OR_CLOSED")
    if mode == "SHIELD_ABSTAIN":
        reason = str(shield.get("abstain_reason") or "PRE_EVENT_VOLATILITY_SHIELD")
        return ("ABSTAIN", reason, "BUBBLE_ABSTAIN")
    if mode == "REOPEN_GAP_GUARD":
        z_threshold = _f(priors.get("reopen_call_z_threshold"), 1.0)
        if abs(float(p50)) < z_threshold * max(float(sigma), 1e-9):
            return (
                "ABSTAIN",
                "TEHRAN_REOPENS_MID_HORIZON_GAP_RISK",
                "BUBBLE_ABSTAIN",
            )
        return (
            "CALL_UP" if float(p50) > 0.0 else "CALL_DOWN",
            "",
            "BUBBLE_DIRECTIONAL_CALL",
        )
    normalised = normalize_probabilities([float(value) for value in probs])
    if len(normalised) != 3:
        return ("ABSTAIN", "NO_PROBABILITY_MASS", "BUBBLE_ABSTAIN")
    up, rng, down = (float(value) for value in normalised)
    call_threshold = _f(priors.get("call_prob_threshold"), 0.45)
    flat_threshold = _f(priors.get("flat_conviction_prob_threshold"), 0.50)
    if up >= call_threshold and up >= max(rng, down):
        return ("CALL_UP", "", "BUBBLE_DIRECTIONAL_CALL")
    if down >= call_threshold and down >= max(rng, up):
        return ("CALL_DOWN", "", "BUBBLE_DIRECTIONAL_CALL")
    if rng >= flat_threshold:
        return ("CALL_RANGE", "", "BUBBLE_FLAT_CONVICTION")
    return ("ABSTAIN", "LOW_CONVICTION", "BUBBLE_ABSTAIN")


def _closed_market_branch(branch: BranchPrediction) -> BranchPrediction:
    """Mark ``bubble_base`` as ``TEHRAN_CLOSED_FULL_HORIZON`` (band kept if live)."""

    if not branch.available:
        return _unavailable(
            branch.branch_id,
            branch.horizon,
            "TEHRAN_CLOSED_FULL_HORIZON",
            meta=dict(branch.meta),
        )
    return _branch(
        branch.branch_id,
        branch.horizon,
        available=True,
        p10=branch.p10_bps,
        p50=branch.p50_bps,
        p90=branch.p90_bps,
        prob_up=branch.prob_up,
        prob_range=branch.prob_range,
        prob_down=branch.prob_down,
        confidence=branch.confidence,
        decision_state="ABSTAIN",
        abstain_reason="TEHRAN_CLOSED_FULL_HORIZON",
        meta=dict(branch.meta),
    )



# ---------------------------------------------------------------------------
# State-dependent absorption betas + branch-2/3/4/5 builders
# ---------------------------------------------------------------------------


def _absorption_betas(
    empirical: Mapping[str, Any],
    offer_features: Mapping[str, Any],
    *,
    bubble_z: float,
    iran_auction_active: bool,
    horizon: str,
    priors: Mapping[str, Any],
) -> dict[str, float]:
    """``beta0`` + state-dependent ``beta_up`` / ``beta_down`` (physics-clamped).

    Signs (checked against the spec):
    * High bubble z (>0) -> ``-z_gain * z < 0`` -> ``beta_up`` MORE negative.
    * Heavy sell offers (bs<0) -> ``+offer_gain * bs < 0`` -> MORE negative.
    * Active Iran auction -> ``-auction_extra < 0`` -> MORE negative.
    * Deep negative z (<0) -> ``+z_gain * z < 0`` -> ``beta_down`` MORE negative
      so ``beta_down * (-shock)`` rebounds MORE positive on a parity dip.
    * Heavy buy offers (bs>0) -> ``-offer_gain * bs < 0`` -> MORE negative.
    """

    key = str(horizon)
    fallback_beta = _prior_map(priors, "fallback_absorption_beta").get(key, -0.42)
    fallback_parity_sigma = _prior_map(
        priors, "fallback_parity_sigma_bps"
    ).get(key, 38.0)
    beta_min = _f(priors.get("beta_min"), -0.85)
    beta_max = _f(priors.get("beta_max"), -0.05)
    z_gain = _f(priors.get("z_asymmetry_gain"), 0.08)
    offer_gain = _f(priors.get("offer_beta_gain"), 0.06)
    auction_extra = _f(priors.get("auction_beta_extra"), 0.08)

    beta0 = _clip(_f(empirical.get("empirical_beta"), fallback_beta), beta_min, beta_max)
    z_clamped = _clip(_f(bubble_z), -2.5, 2.5)
    bs_clamped = _clip(_f(offer_features.get("abshodeh_log_bs_1h")), -1.5, 1.5)
    auction_shift = auction_extra if iran_auction_active else 0.0
    beta_up = _clip(
        beta0 - z_gain * z_clamped + offer_gain * bs_clamped - auction_shift,
        beta_min,
        beta_max,
    )
    beta_down = _clip(
        beta0 + z_gain * z_clamped - offer_gain * bs_clamped,
        beta_min,
        beta_max,
    )
    shock = max(
        _f(empirical.get("empirical_parity_sigma_bps"), fallback_parity_sigma),
        15.0,
    )
    return {
        "beta0": round(float(beta0), 4),
        "beta_up": round(float(beta_up), 4),
        "beta_down": round(float(beta_down), 4),
        "shock_bps": round(float(shock), 3),
        "z_clamped": round(float(z_clamped), 4),
        "bs_clamped": round(float(bs_clamped), 4),
    }


def _build_closed_zero_branches(
    *,
    horizon: str,
    empirical: Mapping[str, Any],
    betas: Mapping[str, float],
    bubble_z: float,
    session_block: str,
    iran_auction_active: bool,
    bazaar_closure_alert: bool,
    shield: Mapping[str, Any],
    priors: Mapping[str, Any],
) -> tuple[
    BranchPrediction,
    BranchPrediction,
    BranchPrediction,
    BranchPrediction,
    dict[str, Any],
    dict[str, Any],
]:
    """``CLOSED_FULL_HORIZON``: zero-distribution ``CLOSED_ZERO`` for all four."""

    key = str(horizon)
    deadband = _deadband_for(key)
    fallback_bubble_sigma = _prior_map(
        priors, "fallback_bubble_sigma_bps"
    ).get(key, 32.0)
    cond_sigma = max(0.85 * float(fallback_bubble_sigma), 4.0)
    common_meta: dict[str, Any] = {
        "fusion_mode": "CLOSED_ZERO",
        "tehran_market_state": "CLOSED_FULL_HORIZON",
        "bubble_decision_regime": "BUBBLE_STALE_OR_CLOSED",
        "deadband_bps": deadband,
        "bubble_z_288": round(float(bubble_z), 4),
        "session_block": str(session_block),
        "iran_auction_active": bool(iran_auction_active),
        "bazaar_closure_alert": bool(bazaar_closure_alert),
        "shield_mode": str(shield.get("shield_mode") or "CLEAR"),
        "predicts_abshodeh_return": False,
        "target_purity_audit": "DELTA_B_NATIVE_NO_ABSHODEH_POD_PRED",
    }

    def _closed(branch_id: str, extra: Mapping[str, Any]) -> BranchPrediction:
        meta = dict(common_meta)
        meta.update(dict(extra))
        return _branch(
            branch_id,
            key,
            available=True,
            p10=0.0,
            p50=0.0,
            p90=0.0,
            prob_up=0.0,
            prob_range=1.0,
            prob_down=0.0,
            confidence=0.0,
            decision_state="ABSTAIN",
            abstain_reason="TEHRAN_CLOSED_FULL_HORIZON",
            meta=meta,
        )

    offer_branch = _closed(
        "bubble_with_offer_session",
        {"branch_role": "OFFER_SESSION", "offer_adj_bps": 0.0, "session_adj_bps": 0.0},
    )
    up_branch = _closed("bubble_cond_herat_up", {"scenario": "UP"})
    flat_branch = _closed("bubble_cond_herat_flat", {"scenario": "FLAT"})
    down_branch = _closed("bubble_cond_herat_down", {"scenario": "DOWN"})
    # Closed full horizon: conditional curve emits strict zero response/noise so
    # Phase 4A Master Brain never injects fake Delta B jitter while Tehran sleeps.
    curve = {
        "flat_p50_bps": 0.0,
        "beta_up": 0.0,
        "beta_down": 0.0,
        "empirical_beta": round(_f(empirical.get("empirical_beta"), -0.42), 4),
        "empirical_samples": int(_f(empirical.get("n_samples"))),
        "scenario_shock_bps": float(betas.get("shock_bps", 24.0)),
        "cond_resid_sigma_bps": 0.0,
        "expected_parity_bps": 0.0,
    }
    return (
        offer_branch,
        up_branch,
        flat_branch,
        down_branch,
        curve,
        {
            "status": "MARKET_CLOSED",
            "fusion_mode": "CLOSED_ZERO",
            "bubble_decision_regime": "BUBBLE_STALE_OR_CLOSED",
            "gate_widen": 1.0,
            "closed": True,
        },
    )


def _build_fused_conditional_branches(
    *,
    horizon: str,
    tehran_market_state: str,
    active_fraction: float,
    base_branch: BranchPrediction,
    offer_features: Mapping[str, Any],
    empirical: Mapping[str, Any],
    betas: Mapping[str, float],
    session_block: str,
    bubble_z: float,
    shield: Mapping[str, Any],
    bazaar_closure_alert: bool,
    iran_auction_active: bool,
    exp_parity_bps: float,
    priors: Mapping[str, Any],
) -> tuple[
    BranchPrediction,
    BranchPrediction,
    BranchPrediction,
    BranchPrediction,
    dict[str, Any],
    dict[str, Any],
]:
    """Unconditional fused ``Delta B`` verdict + the three absorption scenarios."""

    key = str(horizon)
    deadband = _deadband_for(key)
    cap = _prior_map(priors, "delta_b_cap_bps").get(key, 45.0)
    offer_cap = _prior_map(priors, "offer_adj_cap_bps").get(key, 9.0)
    session_cap = _prior_map(priors, "session_adj_cap_bps").get(key, 6.0)
    auction_prior = _prior_map(priors, "auction_compression_bps").get(key, 0.0)
    auction_adj = auction_prior if iran_auction_active else 0.0

    base_p50 = _f(base_branch.p50_bps)
    base_source = str((base_branch.meta or {}).get("source") or "")
    if base_branch.available:
        base_sigma = _sigma_from_band(
            _f(base_branch.p10_bps), _f(base_branch.p50_bps), _f(base_branch.p90_bps)
        )
        base_mode = (
            "BUBBLE_NATIVE_FUSED"
            if base_source == "BUBBLE_POD_NATIVE"
            else "EMPIRICAL_FALLBACK"
        )
    else:
        base_sigma = max(
            _f(empirical.get("empirical_bubble_sigma_bps"), 32.0), 4.0
        )
        has_empirical = _opt_float(empirical.get("latest_bubble_bps")) is not None
        base_mode = "EMPIRICAL_FALLBACK" if has_empirical else "UNAVAILABLE"

    # ---- Delta B-native offer / cross-book adjustment (bounded) -----------
    log_bs = _clip(_f(offer_features.get("abshodeh_log_bs_1h")), -1.5, 1.5)
    cvd_z = _clip(_f(offer_features.get("abshodeh_cvd_1h_z")), -2.0, 2.0)
    pm_phys = _clip(
        _f(offer_features.get("paper_minus_physical_bps")), -40.0, 40.0
    )
    pm_swim = _clip(
        _f(offer_features.get("paper_minus_swim_bps")), -40.0, 40.0
    )
    raw_offer = 2.5 * log_bs + 1.5 * cvd_z - 0.08 * pm_phys - 0.04 * pm_swim
    offer_adj = _clip(raw_offer, -offer_cap, offer_cap)
    session_adj = _clip(
        _f(empirical.get("session_delta_b_mean_bps")), -session_cap, session_cap
    )
    uncond_p50 = _clip(
        base_p50 + offer_adj + session_adj + auction_adj, -cap, cap
    )

    beta_up = float(betas.get("beta_up", -0.42))
    beta_down = float(betas.get("beta_down", -0.42))
    shock = float(betas.get("shock_bps", 24.0))
    beta_eff = beta_up if exp_parity_bps >= 0.0 else beta_down
    exp_parity_bounded = _clip(float(exp_parity_bps), -1.5 * shock, 1.5 * shock)
    cond_cap = 1.5 * cap
    flat_p50 = _clip(uncond_p50 - beta_eff * exp_parity_bounded, -cap, cap)
    cond_up_p50 = _clip(flat_p50 + beta_up * shock, -cond_cap, cond_cap)
    cond_down_p50 = _clip(flat_p50 + beta_down * (-shock), -cond_cap, cond_cap)
    cond_sigma = max(
        min(base_sigma, _f(empirical.get("empirical_resid_sigma_bps"), base_sigma)),
        0.50 * base_sigma,
    )

    # ---- Shield + bazaar closure widen applied exactly ONCE ---------------
    shield_mode = str(shield.get("shield_mode") or "CLEAR")
    spans_red = bool(shield.get("spans_red_event"))
    gate_widen = 1.0
    if bool(shield.get("enforce_abstain")):
        gate_widen = max(gate_widen, _f(priors.get("shield_widen_active"), 1.35))
    elif spans_red:
        gate_widen = max(gate_widen, _f(priors.get("shield_widen_span"), 1.25))
    if bazaar_closure_alert:
        gate_widen = max(
            gate_widen, _f(priors.get("bazaar_closure_band_mult"), 1.35)
        )
    mode = base_mode
    if bazaar_closure_alert:
        mode = "BAZAAR_CLOSURE_ABSTAIN"
    elif bool(shield.get("enforce_abstain")):
        mode = "SHIELD_ABSTAIN"
    elif (
        not bool(offer_features.get("available"))
        and session_adj == 0.0
        and auction_adj == 0.0
        and base_mode in ("BUBBLE_NATIVE_FUSED", "EMPIRICAL_FALLBACK")
    ):
        mode = "BUBBLE_BASE_ONLY"

    sigma_offer = max(base_sigma * gate_widen, 1.0)
    sigma_cond = max(cond_sigma * gate_widen, 1.0)

    if mode == "UNAVAILABLE":
        fallback_cond_sigma = max(
            0.85
            * _prior_map(priors, "fallback_bubble_sigma_bps").get(key, 32.0),
            4.0,
        )
        stub_meta = {
            "fusion_mode": "UNAVAILABLE",
            "tehran_market_state": str(tehran_market_state),
            "bubble_decision_regime": "BUBBLE_ABSTAIN",
            "deadband_bps": deadband,
            "bubble_z_288": round(float(bubble_z), 4),
            "session_block": str(session_block),
            "predicts_abshodeh_return": False,
            "target_purity_audit": "DELTA_B_NATIVE_NO_ABSHODEH_POD_PRED",
        }
        curve = {
            "flat_p50_bps": 0.0,
            "beta_up": round(float(beta_up), 4),
            "beta_down": round(float(beta_down), 4),
            "empirical_beta": round(_f(empirical.get("empirical_beta"), -0.42), 4),
            "empirical_samples": int(_f(empirical.get("n_samples"))),
            "scenario_shock_bps": round(float(shock), 3),
            "cond_resid_sigma_bps": round(float(fallback_cond_sigma), 3),
            "expected_parity_bps": round(float(exp_parity_bps), 3),
        }
        extras = {
            "status": "DEGRADED",
            "fusion_mode": "UNAVAILABLE",
            "bubble_decision_regime": "BUBBLE_ABSTAIN",
            "gate_widen": round(float(gate_widen), 4),
            "closed": False,
        }
        return (
            _unavailable(
                "bubble_with_offer_session",
                key,
                "BUBBLE_DESK_UNAVAILABLE",
                meta=dict(stub_meta),
            ),
            _unavailable(
                "bubble_cond_herat_up",
                key,
                "BUBBLE_DESK_UNAVAILABLE",
                meta=dict(stub_meta, scenario="UP"),
            ),
            _unavailable(
                "bubble_cond_herat_flat",
                key,
                "BUBBLE_DESK_UNAVAILABLE",
                meta=dict(stub_meta, scenario="FLAT"),
            ),
            _unavailable(
                "bubble_cond_herat_down",
                key,
                "BUBBLE_DESK_UNAVAILABLE",
                meta=dict(stub_meta, scenario="DOWN"),
            ),
            curve,
            extras,
        )

    mean_scale = 1.0
    sigma_scale = 1.0
    if str(tehran_market_state) == "CLOSES_MID_HORIZON":
        mean_scale = _clip(active_fraction, 0.0, 1.0)
        sigma_scale = math.sqrt(max(mean_scale, 0.10))

    common_meta: dict[str, Any] = {
        "fusion_mode": mode,
        "tehran_market_state": str(tehran_market_state),
        "active_horizon_fraction": round(float(active_fraction), 4),
        "deadband_bps": deadband,
        "bubble_z_288": round(float(bubble_z), 4),
        "session_block": str(session_block),
        "sigma_bps": round(float(sigma_offer), 3),
        "gate_widen": round(float(gate_widen), 4),
        "shield_mode": shield_mode,
        "spans_red_event": spans_red,
        "bazaar_closure_alert": bool(bazaar_closure_alert),
        "iran_auction_active": bool(iran_auction_active),
        "auction_adj_bps": round(float(auction_adj), 3),
        "offer_adj_bps": round(float(offer_adj), 3),
        "session_adj_bps": round(float(session_adj), 3),
        "paper_minus_physical_bps": round(float(pm_phys), 3),
        "paper_minus_swim_bps": round(float(pm_swim), 3),
        "uncond_p50_bps": round(float(uncond_p50), 3),
        "flat_p50_bps": round(float(flat_p50), 3),
        "beta_up": round(float(beta_up), 4),
        "beta_down": round(float(beta_down), 4),
        "scenario_shock_bps": round(float(shock), 3),
        "cond_resid_sigma_bps": round(max(float(sigma_cond) * sigma_scale, 1.0), 3),
        "expected_parity_bps": round(float(exp_parity_bps), 3),
        "offer_features_available": bool(offer_features.get("available")),
        "predicts_abshodeh_return": False,
        "target_purity_audit": "DELTA_B_NATIVE_NO_ABSHODEH_POD_PRED",
    }

    def _emit(
        branch_id: str,
        p50: float,
        sigma: float,
        extra: Mapping[str, Any],
        *,
        limit: float = cap,
    ) -> BranchPrediction:
        centre = _clip(float(p50) * mean_scale, -limit, limit)
        band_sigma = max(float(sigma) * sigma_scale, 1.0)
        band = _band_from_center(centre, band_sigma)
        probs = gaussian_event_probs(band[0], band[1], band[2], deadband)
        decision, reason, regime = _bubble_decision_gate(
            probs,
            mode=mode,
            p50=band[1],
            sigma=band_sigma,
            shield=shield,
            priors=priors,
        )
        meta = dict(common_meta)
        meta["sigma_bps"] = round(float(band_sigma), 3)
        meta["bubble_decision_regime"] = regime
        meta.update(dict(extra))
        return _branch(
            branch_id,
            key,
            available=True,
            p10=band[0],
            p50=band[1],
            p90=band[2],
            prob_up=probs[0],
            prob_range=probs[1],
            prob_down=probs[2],
            confidence=_clip(_f(base_branch.confidence, 0.45), 0.0, 0.95),
            decision_state=decision,
            abstain_reason=reason,
            meta=meta,
        )

    offer_branch = _emit(
        "bubble_with_offer_session",
        uncond_p50,
        sigma_offer,
        {"branch_role": "OFFER_SESSION"},
        limit=cap,
    )
    up_branch = _emit(
        "bubble_cond_herat_up",
        cond_up_p50,
        sigma_cond,
        {"scenario": "UP", "scenario_sigma_bps": round(max(float(sigma_cond) * sigma_scale, 1.0), 3)},
        limit=cond_cap,
    )
    flat_branch = _emit(
        "bubble_cond_herat_flat",
        flat_p50,
        sigma_cond,
        {"scenario": "FLAT", "scenario_sigma_bps": round(max(float(sigma_cond) * sigma_scale, 1.0), 3)},
        limit=cap,
    )
    down_branch = _emit(
        "bubble_cond_herat_down",
        cond_down_p50,
        sigma_cond,
        {"scenario": "DOWN", "scenario_sigma_bps": round(max(float(sigma_cond) * sigma_scale, 1.0), 3)},
        limit=cond_cap,
    )
    effective_cond_sigma = max(float(sigma_cond) * sigma_scale, 1.0)
    curve = {
        "flat_p50_bps": round(_f(flat_branch.p50_bps), 3),
        "beta_up": round(float(beta_up) * mean_scale, 4),
        "beta_down": round(float(beta_down) * mean_scale, 4),
        "empirical_beta": round(_f(empirical.get("empirical_beta"), -0.42), 4),
        "empirical_samples": int(_f(empirical.get("n_samples"))),
        "scenario_shock_bps": round(float(shock), 3),
        "cond_resid_sigma_bps": round(float(effective_cond_sigma), 3),
        "expected_parity_bps": round(float(exp_parity_bps), 3),
    }
    extras = {
        "status": "OK" if base_branch.available else "DEGRADED",
        "fusion_mode": mode,
        "bubble_decision_regime": str(
            (offer_branch.meta or {}).get("bubble_decision_regime")
        ),
        "gate_widen": round(float(gate_widen), 4),
        "offer_adj_bps": round(float(offer_adj), 3),
        "session_adj_bps": round(float(session_adj), 3),
        "auction_adj_bps": round(float(auction_adj), 3),
        "uncond_p50_bps": round(float(uncond_p50), 3),
        "closed": False,
    }
    return (
        offer_branch,
        up_branch,
        flat_branch,
        down_branch,
        curve,
        extras,
    )



def _build_reopen_guarded_branches(
    *,
    horizon: str,
    origin_bar_epoch: int,
    base_branch: BranchPrediction,
    empirical: Mapping[str, Any],
    betas: Mapping[str, float],
    session_block: str,
    bubble_z: float,
    shield: Mapping[str, Any],
    bazaar_closure_alert: bool,
    iran_auction_active: bool,
    exp_parity_bps: float,
    priors: Mapping[str, Any],
    ohlcv_db_path: Path | str | None,
) -> tuple[
    BranchPrediction,
    BranchPrediction,
    BranchPrediction,
    BranchPrediction,
    dict[str, Any],
    dict[str, Any],
]:
    """``REOPENS_MID_HORIZON``: never-zero-variance empirical reopen gap guard."""

    key = str(horizon)
    deadband = _deadband_for(key)
    cap = _prior_map(priors, "delta_b_cap_bps").get(key, 45.0)
    cond_cap = 1.5 * cap
    reopen_fallback = _prior_map(priors, "reopen_fallback_sigma_bps").get(key)
    sigma, n_gaps = load_empirical_bubble_reopen_sigma_bps(
        ohlcv_db_path,
        origin_bar_epoch=int(origin_bar_epoch),
        horizon=key,
        fallback_sigma_bps=reopen_fallback,
    )
    sigma = max(_f(sigma), _REOPEN_SIGMA_HARD_FLOOR_BPS)

    shield_mode = str(shield.get("shield_mode") or "CLEAR")
    spans_red = bool(shield.get("spans_red_event"))
    gate_widen = 1.0
    if bool(shield.get("enforce_abstain")):
        gate_widen = max(gate_widen, _f(priors.get("shield_widen_active"), 1.35))
    elif spans_red:
        gate_widen = max(gate_widen, _f(priors.get("shield_widen_span"), 1.25))
    if bazaar_closure_alert:
        gate_widen = max(
            gate_widen, _f(priors.get("bazaar_closure_band_mult"), 1.35)
        )
    if bazaar_closure_alert:
        mode = "BAZAAR_CLOSURE_ABSTAIN"
    elif bool(shield.get("enforce_abstain")):
        mode = "SHIELD_ABSTAIN"
    else:
        mode = "REOPEN_GAP_GUARD"
    guard_sigma = max(sigma * gate_widen, 1.0)
    base_p50 = _f(base_branch.p50_bps) * 0.65
    centre = _clip(base_p50, -0.5 * guard_sigma, 0.5 * guard_sigma)
    beta_up = float(betas.get("beta_up", -0.42))
    beta_down = float(betas.get("beta_down", -0.42))
    shock = float(betas.get("shock_bps", 24.0))

    common_meta: dict[str, Any] = {
        "fusion_mode": mode,
        "tehran_market_state": "REOPENS_MID_HORIZON",
        "deadband_bps": deadband,
        "bubble_z_288": round(float(bubble_z), 4),
        "session_block": str(session_block),
        "reopen_sigma_bps": round(float(guard_sigma), 3),
        "reopen_gaps": int(n_gaps),
        "gate_widen": round(float(gate_widen), 4),
        "shield_mode": shield_mode,
        "spans_red_event": spans_red,
        "bazaar_closure_alert": bool(bazaar_closure_alert),
        "iran_auction_active": bool(iran_auction_active),
        "beta_up": round(float(beta_up), 4),
        "beta_down": round(float(beta_down), 4),
        "scenario_shock_bps": round(float(shock), 3),
        "predicts_abshodeh_return": False,
        "target_purity_audit": "DELTA_B_NATIVE_NO_ABSHODEH_POD_PRED",
    }

    def _emit(
        branch_id: str, p50: float, extra: Mapping[str, Any]
    ) -> BranchPrediction:
        band = _band_from_center(p50, guard_sigma)
        probs = gaussian_event_probs(band[0], band[1], band[2], deadband)
        decision, reason, regime = _bubble_decision_gate(
            probs,
            mode=mode,
            p50=band[1],
            sigma=guard_sigma,
            shield=shield,
            priors=priors,
        )
        meta = dict(common_meta)
        meta["bubble_decision_regime"] = regime
        meta.update(dict(extra))
        return _branch(
            branch_id,
            key,
            available=True,
            p10=band[0],
            p50=band[1],
            p90=band[2],
            prob_up=probs[0],
            prob_range=probs[1],
            prob_down=probs[2],
            confidence=_clip(_f(base_branch.confidence, 0.40) * 0.75, 0.0, 0.75),
            decision_state=decision,
            abstain_reason=reason,
            meta=meta,
        )

    offer_branch = _emit(
        "bubble_with_offer_session", centre, {"branch_role": "OFFER_SESSION"}
    )
    up_branch = _emit(
        "bubble_cond_herat_up",
        _clip(centre + beta_up * shock, -cond_cap, cond_cap),
        {"scenario": "UP"},
    )
    flat_branch = _emit("bubble_cond_herat_flat", centre, {"scenario": "FLAT"})
    down_branch = _emit(
        "bubble_cond_herat_down",
        _clip(centre + beta_down * (-shock), -cond_cap, cond_cap),
        {"scenario": "DOWN"},
    )
    curve = {
        "flat_p50_bps": round(float(centre), 3),
        "beta_up": round(float(beta_up), 4),
        "beta_down": round(float(beta_down), 4),
        "empirical_beta": round(_f(empirical.get("empirical_beta"), -0.42), 4),
        "empirical_samples": int(_f(empirical.get("n_samples"))),
        "scenario_shock_bps": round(float(shock), 3),
        "cond_resid_sigma_bps": round(float(guard_sigma), 3),
        "expected_parity_bps": round(float(exp_parity_bps), 3),
    }
    extras = {
        "status": "OK" if base_branch.available else "DEGRADED",
        "fusion_mode": mode,
        "bubble_decision_regime": str(
            (offer_branch.meta or {}).get("bubble_decision_regime")
        ),
        "gate_widen": round(float(gate_widen), 4),
        "reopen_sigma_bps": round(float(guard_sigma), 3),
        "reopen_gaps": int(n_gaps),
        "closed": False,
    }
    return (
        offer_branch,
        up_branch,
        flat_branch,
        down_branch,
        curve,
        extras,
    )



def _build_offer_session_and_conditionals(
    *,
    horizon: str,
    origin_bar_epoch: int,
    tehran_market_state: str,
    active_fraction: float,
    base_branch: BranchPrediction,
    offer_features: Mapping[str, Any],
    empirical: Mapping[str, Any],
    betas: Mapping[str, float],
    session_block: str,
    bubble_z: float,
    shield: Mapping[str, Any],
    bazaar_closure_alert: bool,
    iran_auction_active: bool,
    exp_parity_bps: float,
    priors: Mapping[str, Any],
    ohlcv_db_path: Path | str | None,
) -> tuple[
    BranchPrediction,
    BranchPrediction,
    BranchPrediction,
    BranchPrediction,
    dict[str, Any],
    dict[str, Any],
]:
    """Market-clock gate FIRST, then the fused ``Delta B`` + 3 scenarios."""

    if str(tehran_market_state) == "CLOSED_FULL_HORIZON":
        return _build_closed_zero_branches(
            horizon=horizon,
            empirical=empirical,
            betas=betas,
            bubble_z=bubble_z,
            session_block=session_block,
            iran_auction_active=iran_auction_active,
            bazaar_closure_alert=bazaar_closure_alert,
            shield=shield,
            priors=priors,
        )
    if str(tehran_market_state) == "REOPENS_MID_HORIZON":
        return _build_reopen_guarded_branches(
            horizon=horizon,
            origin_bar_epoch=origin_bar_epoch,
            base_branch=base_branch,
            empirical=empirical,
            betas=betas,
            session_block=session_block,
            bubble_z=bubble_z,
            shield=shield,
            bazaar_closure_alert=bazaar_closure_alert,
            iran_auction_active=iran_auction_active,
            exp_parity_bps=exp_parity_bps,
            priors=priors,
            ohlcv_db_path=ohlcv_db_path,
        )
    return _build_fused_conditional_branches(
        horizon=horizon,
        tehran_market_state=tehran_market_state,
        active_fraction=active_fraction,
        base_branch=base_branch,
        offer_features=offer_features,
        empirical=empirical,
        betas=betas,
        session_block=session_block,
        bubble_z=bubble_z,
        shield=shield,
        bazaar_closure_alert=bazaar_closure_alert,
        iran_auction_active=iran_auction_active,
        exp_parity_bps=exp_parity_bps,
        priors=priors,
    )



# ---------------------------------------------------------------------------
# High-level entry points
# ---------------------------------------------------------------------------


def synthesize_bubble_desk(
    signals: Any,
    *,
    tick_epoch: int,
    clocks: Mapping[str, Any] | None = None,
    ohlcv_db_path: Path | str | None = None,
    macro_calendar_db_path: Path | str | None = None,
    xau_synthesis: Any = None,
    herat_synthesis: Any = None,
    priors: Mapping[str, Any] | None = None,
) -> BubbleDeskSynthesis:
    """Fuse the native ``Delta B`` sources into all 5 canonical branches.

    ``signals`` (``PodSignal`` sequence or ``(pod, horizon) -> signal`` mapping)
    and the supplied clocks are treated as strictly read-only.
    """

    tick = int(tick_epoch)
    resolved_priors = resolve_desk_bubble_priors(priors)
    resolved_clocks = normalise_canonical_clocks(
        clocks, tick_epoch=tick, ohlcv_db_path=ohlcv_db_path
    )
    shield_context = load_bubble_shield_context(
        macro_calendar_db_path, tick_epoch=tick, clocks=resolved_clocks
    )
    index = _index_signals(signals)
    bazaar_alert = _bazaar_closure_alert(index, tick_epoch=tick)

    empirical_cache: dict[tuple[int, str, str], dict[str, Any]] = {}
    offer_cache: dict[int, dict[str, Any]] = {}
    verdicts: dict[str, BubbleHorizonVerdict] = {}

    for horizon in POD_HORIZONS:
        clock = resolved_clocks.get(horizon)
        if clock is None:
            continue
        origin = int(clock.origin_bar_epoch)
        target = int(clock.target_epoch)
        tehran_state = str(clock.tehran_state or "").upper()
        if tehran_state not in BUBBLE_MARKET_STATES:
            tehran_state = classify_horizon_market_state(origin, target, "TEHRAN")
        active_fraction = compute_tehran_open_fraction(origin, target)
        shield = _horizon_shield(shield_context, horizon)
        session_block = _session_block_label(
            index, tick_epoch=tick, origin_bar_epoch=origin
        )

        if origin not in offer_cache:
            offer_cache[origin] = load_abshodeh_offer_features_from_db(
                ohlcv_db_path, origin_bar_epoch=origin
            )
        offer_features = offer_cache[origin]

        cache_key = (origin, horizon, session_block)
        if cache_key not in empirical_cache:
            empirical_cache[cache_key] = load_empirical_bubble_absorption(
                ohlcv_db_path,
                origin_bar_epoch=origin,
                horizon=horizon,
                session_block=session_block,
                priors=resolved_priors,
            )
        empirical = empirical_cache[cache_key]

        bubble_z = _bubble_z_288(
            index,
            tick_epoch=tick,
            fallback=_f(empirical.get("bubble_z_288_fallback")),
        )
        iran_auction = _iran_auction_active(shield, shield_context)
        exp_parity = _expected_parity_bps(xau_synthesis, herat_synthesis, horizon)
        betas = _absorption_betas(
            empirical,
            offer_features,
            bubble_z=bubble_z,
            iran_auction_active=iran_auction,
            horizon=horizon,
            priors=resolved_priors,
        )

        base_branch = _build_bubble_base_branch(
            index,
            horizon=horizon,
            tick_epoch=tick,
            empirical=empirical,
            priors=resolved_priors,
        )
        if tehran_state == "CLOSED_FULL_HORIZON":
            base_branch = _closed_market_branch(base_branch)

        (
            offer_branch,
            up_branch,
            flat_branch,
            down_branch,
            curve,
            extras,
        ) = _build_offer_session_and_conditionals(
            horizon=horizon,
            origin_bar_epoch=origin,
            tehran_market_state=tehran_state,
            active_fraction=active_fraction,
            base_branch=base_branch,
            offer_features=offer_features,
            empirical=empirical,
            betas=betas,
            session_block=session_block,
            bubble_z=bubble_z,
            shield=shield,
            bazaar_closure_alert=bazaar_alert,
            iran_auction_active=iran_auction,
            exp_parity_bps=exp_parity,
            priors=resolved_priors,
            ohlcv_db_path=ohlcv_db_path,
        )

        base_source = str((base_branch.meta or {}).get("source") or "")
        start_bubble = _opt_float((base_branch.meta or {}).get("start_bubble_bps"))
        meta: dict[str, Any] = {
            "priors_experimental": True,
            "target_purity_audit": "DELTA_B_NATIVE_NO_ABSHODEH_POD_PRED",
            "bubble_pod_native": base_source == "BUBBLE_POD_NATIVE",
            "offer_features_available": bool(offer_features.get("available")),
            "empirical_samples": int(_f(empirical.get("n_samples"))),
            "empirical_beta": round(_f(empirical.get("empirical_beta")), 4),
            "session_delta_b_mean_bps": round(
                _f(empirical.get("session_delta_b_mean_bps")), 3
            ),
            "session_n": int(_f(empirical.get("session_n"))),
            "shield_widen_prior": _f(shield.get("widen_band_prior"), 1.0),
            "blocking_event_ids": [
                str(item.get("event_id") or "")
                for item in (shield.get("blocking_events") or [])
                if isinstance(item, Mapping)
            ],
            "branch_p50_bps": {
                "base": None
                if base_branch.p50_bps is None
                else round(_f(base_branch.p50_bps), 3),
                "with_offer_session": round(_f(offer_branch.p50_bps), 3),
            },
        }
        verdicts[horizon] = BubbleHorizonVerdict(
            tick_epoch=tick,
            horizon=horizon,
            origin_bar_epoch=origin,
            target_epoch=target,
            tehran_market_state=tehran_state,
            crosses_overnight=bool(clock.crosses_overnight),
            active_horizon_fraction=round(float(active_fraction), 4),
            status=str(extras.get("status") or "OK"),
            fusion_mode=str(extras.get("fusion_mode") or "UNAVAILABLE"),
            bubble_decision_regime=str(
                extras.get("bubble_decision_regime") or "BUBBLE_ABSTAIN"
            ),
            start_bubble_bps=start_bubble,
            bubble_z_288=round(float(bubble_z), 4),
            session_block=str(session_block),
            base_branch=base_branch,
            offer_session_branch=offer_branch,
            cond_herat_up_branch=up_branch,
            cond_herat_flat_branch=flat_branch,
            cond_herat_down_branch=down_branch,
            conditional_response_curve=dict(curve),
            iran_auction_active=bool(iran_auction),
            bazaar_closure_alert=bool(bazaar_alert),
            shield_mode=str(shield.get("shield_mode") or "CLEAR"),
            spans_red_event=bool(shield.get("spans_red_event")),
            conditional_scenarios=(
                _shield_scenarios(shield)
                if str(shield.get("shield_mode") or "CLEAR") != "CLEAR"
                else []
            ),
            meta=meta,
        )

    return BubbleDeskSynthesis(
        schema_version=DESK_BUBBLE_SCHEMA_VERSION,
        tick_epoch=tick,
        generated_utc=_utc_iso(tick) or _utc_iso(time.time()),
        horizons=verdicts,
        active_event_cluster_key=shield_context.get("active_event_cluster_key"),
        experimental_priors=resolved_priors,
    )


def run_bubble_desk_cycle(
    signals: Any,
    *,
    tick_epoch: int,
    clocks: Mapping[str, Any] | None = None,
    ohlcv_db_path: Path | str = DEFAULT_OHLCV_DB,
    macro_calendar_db_path: Path | str = DEFAULT_MACRO_CALENDAR_DB,
    xau_synthesis: Any = None,
    herat_synthesis: Any = None,
    latest_json_path: Path | str = DEFAULT_DESK_BUBBLE_LATEST_JSON,
    priors: Mapping[str, Any] | None = None,
) -> tuple[BubbleDeskSynthesis, list[BranchPrediction]]:
    """Synthesise all 3 horizons, atomically publish, and return the 15 branches.

    The returned branch list is ready for
    ``run_eval_ledger_cycle(..., extra_branches=...)`` so ``v3_eval_ledger``
    logs every canonical bubble branch on the exact shared canonical clock.
    """

    synthesis = synthesize_bubble_desk(
        signals,
        tick_epoch=tick_epoch,
        clocks=clocks,
        ohlcv_db_path=ohlcv_db_path,
        macro_calendar_db_path=macro_calendar_db_path,
        xau_synthesis=xau_synthesis,
        herat_synthesis=herat_synthesis,
        priors=priors,
    )
    try:
        _write_json_atomic(latest_json_path, synthesis.to_dict())
    except OSError:
        pass
    return synthesis, synthesis.all_branch_predictions()


