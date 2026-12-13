"""V3.2 Phase 2 - Herat FX Desk (pure-stdlib 3-branch conditional fusion desk).

The desk fuses exactly three **truly orthogonal** research parts into one
probabilistic ``HERAT_PAPER_TOMORROW`` verdict per horizon:

1. :func:`_build_herat_pure_ta_branch` - ``herat_pure_ta`` reads *only* the
   price tape (``HERAT_PAPER_TOMORROW`` TA snapshot or its own closed OHLCV
   bars). Zero quote patterns, zero Cash/Today spreads, zero ``USDT_IRT``
   lead-lag and zero news.
2. :func:`_build_herat_pattern_usdt_branch` - ``herat_pattern_usdt`` reads
   *only* behavioural quote patterns (minus the pure-TA pattern codes),
   buy/sell order flow, Tomorrow-vs-Cash / Tomorrow-vs-Today carry spreads and
   the ``USDT_IRT`` lead-lag impulse. Zero price-only TA, zero news and never
   the visual-only execution trades series.
3. :func:`_build_herat_news_branch` - ``herat_news_only`` reads *only* the
   Phase 0A.1 ``iran_news_pod`` score surface (plus the Phase 0B calendar
   shield on ``channel="HERAT"``).

Everything is pure stdlib: ``bisect``/``dataclasses``/``datetime``/``json``/
``math``/``os``/``pathlib``/``sqlite3``/``statistics``/``time``/``typing`` plus
the pure-stdlib local modules ``contracts``, ``eval_ledger`` and
``macro_calendar_engine``. No numpy/pandas/scipy/lightgbm/requests/httpx,
no ``bus``, and never the numpy-based Herat pattern/TA v2 module.
"""

from __future__ import annotations

import bisect
from dataclasses import dataclass, field
from datetime import datetime, timezone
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
    DEFAULT_TA_SHADOW_SNAPSHOT,
    HORIZON_SECONDS,
    POD_HORIZONS,
    epoch_to_utc_iso,
    is_herat_market_open,
    normalize_probabilities,
)
from core.market_intelligence.pod_orchestrator.eval_ledger import (
    EVAL_DEADBAND_BPS,
    HERAT_SERIES,
    BranchPrediction,
    CanonicalHorizonClock,
    classify_horizon_market_state,
    gaussian_event_probs,
    log_return_bps,
    resolve_canonical_clocks,
    simple_to_log_bps,
)

DESK_HERAT_SCHEMA_VERSION = "v3_desk_herat_v1"
DEFAULT_DESK_HERAT_LATEST_JSON = DEFAULT_POD_OUTPUT_DIR / "desk_herat_latest.json"

#: Every canonical Herat branch the desk emits on the shared evaluation clock.
HERAT_DESK_BRANCH_IDS: tuple[str, ...] = (
    "herat_pure_ta",
    "herat_pattern_usdt",
    "herat_news_only",
    "herat_minus_ta",
    "herat_minus_pattern",
    "herat_minus_news",
    "herat_desk_fused",
)

#: Herat market clock states emitted per horizon.
HERAT_MARKET_STATES: tuple[str, ...] = (
    "OPEN",
    "CLOSED_FULL_HORIZON",
    "REOPENS_MID_HORIZON",
    "CLOSES_MID_HORIZON",
)

#: Explicit internal decision regimes (never inferred from free text).
HERAT_DECISION_REGIMES: tuple[str, ...] = (
    "HERAT_DIRECTIONAL_CALL",
    "HERAT_FLAT_CONVICTION",
    "HERAT_ABSTAIN",
    "HERAT_STALE_OR_CLOSED",
)
#: Strict behavioural (non-TA) pattern catalog split. Branch 2 may only read
#: these codes; the four pure-TA pattern codes stay in the TA branch alone.
BEHAVIORAL_PATTERN_POLARITY: dict[str, int] = {
    "bull_tom_cash_premium": 1,
    "bull_tom_today_premium": 1,
    "bull_all3_buy_dominance": 1,
    "bull_tom_cash_buy_surge": 1,
    "bull_flow_divergence": 1,
    "bull_usdt_gap_reopen": 1,
    "bull_usdt_lead_up": 1,
    "bull_poshtkhati_momentum": 1,
    "bear_tom_cash_discount": -1,
    "bear_tom_today_discount": -1,
    "bear_all3_sell_dominance": -1,
    "bear_tom_cash_sell_surge": -1,
    "bear_flow_divergence": -1,
    "bear_usdt_gap_reopen": -1,
    "bear_usdt_lead_down": -1,
    "bear_poshtkhati_fade": -1,
}

#: The pure behavioural USDT patterns (still allowed inside Branch 2 only).
USDT_PATTERN_CODES: frozenset[str] = frozenset(
    {
        "bull_usdt_gap_reopen",
        "bear_usdt_gap_reopen",
        "bull_usdt_lead_up",
        "bear_usdt_lead_down",
    }
)

#: Pure-TA pattern codes that are NEVER counted inside Branch 2.
EXCLUDED_TA_PATTERN_CODES: frozenset[str] = frozenset(
    {
        "bull_mtf_confluence",
        "bear_mtf_confluence",
        "bull_pdl_sweep_or_squeeze",
        "bear_pdh_sweep_or_squeeze",
    }
)

#: Series codes Branch 2 may read (never the visual-only trades series).
USDT_SERIES = "USDT_IRT"
HERAT_TODAY_SERIES = "HERAT_PAPER_TODAY"
HERAT_CASH_SERIES = "HERAT_CASH"

#: Explicit, configurable experimental priors (every value is calibratable).
HERAT_DESK_DEFAULT_PRIORS: dict[str, Any] = {
    "ta_shrinkage": {"30m": 0.70, "60m": 0.85, "240m": 1.00},
    "ta_cap_bps": {"30m": 24.0, "60m": 38.0, "240m": 65.0},
    "pattern_usdt_cap_bps": {"30m": 20.0, "60m": 32.0, "240m": 48.0},
    "pattern_per_code_bps": {"30m": 3.5, "60m": 5.5, "240m": 8.0},
    "rt_news_bps_scale": {"30m": 26.0, "60m": 40.0, "240m": 62.0},
    "rt_news_cap_bps": {"30m": 22.0, "60m": 35.0, "240m": 55.0},
    "branch_prior_weights": {"ta": 1.0, "pattern_usdt": 0.30, "news": 0.35},
    "carry_baseline_min_pairs": 48,
    "fused_shrinkage": {"30m": 0.72, "60m": 0.85, "240m": 1.00},
    "reopen_fallback_sigma_bps": {"30m": 32.0, "60m": 44.0, "240m": 65.0},
    "overlap_haircut": 0.50,
    "overlap_window_min": 20.0,
    "overlap_min_usdt_bps": 12.0,
    "conflict_band_mult": 1.25,
    "alignment_conf_boost": 0.10,
    "call_prob_threshold": 0.45,
    "flat_conviction_prob_threshold": 0.52,
    "flat_max_conflict_score": 0.35,
    "reopen_call_z_threshold": 1.0,
    "shield_widen_span": 1.25,
    "shield_widen_active": 1.35,
    "bazaar_closure_band_mult": 1.35,
    "today_max_age_sec": 7_200,
    "experimental_prior": True,
}
#: Base news half-band (bps) before the shock / shield multipliers.
_NEWS_BASE_HALF_BAND_BPS: dict[str, float] = {"30m": 20.0, "60m": 30.0, "240m": 45.0}
#: Minimum TA half-band (bps) so a degenerate band never yields zero variance.
_TA_MIN_HALF_BAND_BPS: dict[str, float] = {"30m": 10.0, "60m": 14.0, "240m": 24.0}
#: Branch-2 fallback sigma (bps) when no closed Herat bars are available.
_PATTERN_FALLBACK_SIGMA_BPS: dict[str, float] = {"30m": 20.0, "60m": 30.0, "240m": 48.0}
#: Horizon scaling of the order-flow / USDT sub-components.
_ORDERFLOW_HORIZON_SCALE: dict[str, float] = {"30m": 0.70, "60m": 1.00, "240m": 1.25}
_USDT_HORIZON_SCALE: dict[str, float] = {"30m": 0.75, "60m": 1.00, "240m": 1.30}
#: ``HERAT_PAPER_TOMORROW|1h`` publishes an ``H4`` forecast (240 minutes).
_TA_1H_FALLBACK_SCALE: dict[str, float] = {"30m": 0.125, "60m": 0.25, "240m": 1.0}

_Z80 = 1.2816
_SIGMA_DIVISOR = 2.563103131
_MARKET_CLOCK_SAMPLE_SEC = 300
_BAR_SHIFT_5M_SEC = 300
_CLOSE_GAP_MIN_SEC = 8 * 3600
_CLOSE_GAP_MAX_SEC = 72 * 3600
_REOPEN_MAX_POST_SEC = 14_400
_REOPEN_MIN_GAPS = 4
_REOPEN_SIGMA_HARD_FLOOR_BPS = 15.0
_OUTLIER_CLIP_BPS = 800.0
_TA_SNAPSHOT_MAX_AGE_SEC = 3_600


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
def resolve_desk_herat_priors(
    priors: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Merge caller overrides on top of :data:`HERAT_DESK_DEFAULT_PRIORS`."""

    resolved: dict[str, Any] = {}
    for key, value in HERAT_DESK_DEFAULT_PRIORS.items():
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


def _ordered_band(
    p10: float, p50: float, p90: float, *, min_half: float
) -> tuple[float, float, float]:
    """Enforce ``p10 <= p50 <= p90`` and a minimum half-width around ``p50``."""

    mid = _f(p50, 0.0)
    lo = min(_f(p10, mid), mid)
    hi = max(_f(p90, mid), mid)
    floor = max(_f(min_half, 0.0), 0.0)
    if (hi - lo) < 2.0 * floor:
        lo = mid - floor
        hi = mid + floor
    return (round(lo, 3), round(mid, 3), round(hi, 3))


def _deadband_for(horizon: str) -> float:
    """Herat native-asset dead-band (bps) for one horizon."""

    band = EVAL_DEADBAND_BPS.get(HERAT_SERIES) or {}
    return _f(band.get(str(horizon)), 15.0)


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
    """One Herat desk branch prediction (native asset is ``HERAT_PAPER_TOMORROW``)."""

    return BranchPrediction(
        branch_id=str(branch_id),
        horizon=str(horizon),
        desk_group="HERAT",
        native_asset=HERAT_SERIES,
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
class HeratHorizonVerdict:
    """One horizon of the Herat desk: 7 branches + desk diagnostics."""

    tick_epoch: int
    horizon: str
    origin_bar_epoch: int
    target_epoch: int
    herat_market_state: str
    crosses_overnight: bool
    active_horizon_fraction: float
    status: str
    fusion_mode: str
    herat_decision_regime: str
    ta_branch: BranchPrediction
    pattern_usdt_branch: BranchPrediction
    news_branch: BranchPrediction
    minus_ta_branch: BranchPrediction
    minus_pattern_branch: BranchPrediction
    minus_news_branch: BranchPrediction
    fused_branch: BranchPrediction
    shared_drivers: list[str] = field(default_factory=list)
    usdt_overlap_detected: bool = False
    already_realized_usdt_bps: float = 0.0
    remaining_move_factor: float = 1.0
    conflict_score: float = 0.0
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
            "herat_market_state": str(self.herat_market_state),
            "crosses_overnight": bool(self.crosses_overnight),
            "active_horizon_fraction": float(self.active_horizon_fraction),
            "status": str(self.status),
            "fusion_mode": str(self.fusion_mode),
            "herat_decision_regime": str(self.herat_decision_regime),
            "ta_branch": branch_prediction_to_dict(self.ta_branch),
            "pattern_usdt_branch": branch_prediction_to_dict(
                self.pattern_usdt_branch
            ),
            "news_branch": branch_prediction_to_dict(self.news_branch),
            "minus_ta_branch": branch_prediction_to_dict(self.minus_ta_branch),
            "minus_pattern_branch": branch_prediction_to_dict(
                self.minus_pattern_branch
            ),
            "minus_news_branch": branch_prediction_to_dict(
                self.minus_news_branch
            ),
            "fused_branch": branch_prediction_to_dict(self.fused_branch),
            "shared_drivers": [str(item) for item in self.shared_drivers],
            "usdt_overlap_detected": bool(self.usdt_overlap_detected),
            "already_realized_usdt_bps": float(self.already_realized_usdt_bps),
            "remaining_move_factor": float(self.remaining_move_factor),
            "conflict_score": float(self.conflict_score),
            "bazaar_closure_alert": bool(self.bazaar_closure_alert),
            "shield_mode": str(self.shield_mode),
            "spans_red_event": bool(self.spans_red_event),
            "conditional_scenarios": [
                dict(item) for item in self.conditional_scenarios
            ],
            "meta": dict(self.meta),
        }
@dataclass(frozen=True)
class HeratDeskSynthesis:
    """Full 3-horizon Herat desk synthesis (7 parallel branches per horizon)."""

    schema_version: str
    tick_epoch: int
    generated_utc: str
    horizons: dict[str, HeratHorizonVerdict]
    active_event_cluster_key: str | None = None
    experimental_priors: dict[str, Any] = field(default_factory=dict)

    def all_branch_predictions(self) -> list[BranchPrediction]:
        """Every ``7 * len(horizons)`` branch prediction for the eval ledger."""

        predictions: list[BranchPrediction] = []
        for horizon in POD_HORIZONS:
            verdict = self.horizons.get(horizon)
            if verdict is None:
                continue
            predictions.extend(
                (
                    verdict.ta_branch,
                    verdict.pattern_usdt_branch,
                    verdict.news_branch,
                    verdict.minus_ta_branch,
                    verdict.minus_pattern_branch,
                    verdict.minus_news_branch,
                    verdict.fused_branch,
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
            "branch_ids": list(HERAT_DESK_BRANCH_IDS),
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
# Herat market clock helpers + strictly causal SQLite loaders
# ---------------------------------------------------------------------------


def compute_herat_open_fraction(start_epoch: int, end_epoch: int) -> float:
    """Fraction of ``[start_epoch, end_epoch]`` the Herat market is open.

    Samples :func:`is_herat_market_open` every 300s (5m) and always includes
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
        flags = [1.0 if is_herat_market_open(ts) else 0.0 for ts in samples]
    except (TypeError, ValueError, OSError, OverflowError):
        return 0.0
    if not flags:
        return 0.0
    return _clip(float(sum(flags)) / float(len(flags)), 0.0, 1.0)


def _closed_herat_bars(
    conn: sqlite3.Connection, *, start_epoch: int, end_epoch: int
) -> tuple[list[int], list[float]]:
    """Closed 5m ``HERAT_PAPER_TOMORROW`` closes as exact bar-close epochs."""

    try:
        rows = conn.execute(
            """
            SELECT bar_epoch, close
            FROM rollup_bars
            WHERE timeframe = '5m' AND series_code = ?
              AND bar_epoch >= ? AND bar_epoch <= ?
            ORDER BY bar_epoch ASC
            """,
            (HERAT_SERIES, int(start_epoch) - _BAR_SHIFT_5M_SEC, int(end_epoch)),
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


def load_empirical_herat_reopen_sigma_bps(
    ohlcv_db_path: Path | str | None,
    *,
    origin_bar_epoch: int,
    horizon: str,
    lookback_days: int = 60,
    fallback_sigma_bps: float | None = None,
) -> tuple[float, int]:
    """Strictly causal empirical Herat reopen sigma ``(sigma_bps, n_gaps)``.

    Only genuine overnight/weekend closures count: a gap must be between 8h and
    72h **and** the pre-close bar must already sit outside Herat trading hours
    (``not is_herat_market_open(epochs[i] + 3600)``), so a mid-day feed outage
    can never masquerade as an overnight gap.
    """

    key = str(horizon)
    default_fallback = _f(
        (HERAT_DESK_DEFAULT_PRIORS["reopen_fallback_sigma_bps"] or {}).get(key),
        44.0,
    )
    fallback = (
        max(_f(fallback_sigma_bps, default_fallback), _REOPEN_SIGMA_HARD_FLOOR_BPS)
        if fallback_sigma_bps is not None
        else default_fallback
    )
    origin = int(origin_bar_epoch)
    horizon_sec = int(HORIZON_SECONDS.get(key, 3_600))
    conn = _open_readonly_sqlite(ohlcv_db_path)
    if conn is None:
        return (fallback, 0)
    try:
        epochs, closes = _closed_herat_bars(
            conn,
            start_epoch=origin - max(int(lookback_days), 1) * 86_400,
            end_epoch=origin,
        )
    finally:
        conn.close()
    returns: list[float] = []
    for index in range(len(epochs) - 1):
        gap_sec = epochs[index + 1] - epochs[index]
        if gap_sec < _CLOSE_GAP_MIN_SEC or gap_sec > _CLOSE_GAP_MAX_SEC:
            continue
        try:
            pre_close_closed = not is_herat_market_open(epochs[index] + 3_600)
        except (TypeError, ValueError, OSError, OverflowError):
            continue
        if not pre_close_closed:
            continue
        reopen_epoch = epochs[index + 1]
        target_epoch = reopen_epoch + min(horizon_sec, _REOPEN_MAX_POST_SEC)
        position = bisect.bisect_left(epochs, target_epoch)
        if position < len(epochs) and epochs[position] - target_epoch <= 3_600:
            post_close = closes[position]
        else:
            post_close = closes[index + 1]
        value = log_return_bps(closes[index], post_close)
        if value is None or abs(value) > _OUTLIER_CLIP_BPS:
            continue
        returns.append(value)
    n_gaps = int(len(returns))
    if n_gaps < _REOPEN_MIN_GAPS:
        return (fallback, n_gaps)
    rms = math.sqrt(statistics.fmean([value * value for value in returns]))
    return (round(max(float(rms), _REOPEN_SIGMA_HARD_FLOOR_BPS), 3), n_gaps)
def load_recent_series_move_bps(
    ohlcv_db_path: Path | str | None,
    *,
    series_code: str,
    origin_bar_epoch: int,
    lookback_sec: int = 900,
) -> float:
    """Strictly causal closed 5m log move of ``series_code`` over ``lookback_sec``."""

    origin = int(origin_bar_epoch)
    window = max(int(lookback_sec), _BAR_SHIFT_5M_SEC)
    conn = _open_readonly_sqlite(ohlcv_db_path)
    if conn is None:
        return 0.0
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
                origin - window - 3_600,
                origin,
            ),
        ).fetchall()
    except sqlite3.Error:
        return 0.0
    finally:
        conn.close()
    epochs: list[int] = []
    closes: list[float] = []
    for row in rows:
        bar_epoch = int(_f(row[0]))
        close = _f(row[1])
        close_epoch = bar_epoch + _BAR_SHIFT_5M_SEC
        if close_epoch > origin or close <= 0.0:
            continue
        epochs.append(close_epoch)
        closes.append(close)
    if len(epochs) < 2:
        return 0.0
    latest = bisect.bisect_right(epochs, origin) - 1
    if latest <= 0:
        return 0.0
    earlier = bisect.bisect_right(epochs, origin - window) - 1
    earlier = min(max(earlier, 0), latest - 1)
    value = log_return_bps(closes[earlier], closes[latest])
    if value is None:
        return 0.0
    return round(value, 3)


def load_herat_ohlcv_tail(
    ohlcv_db_path: Path | str | None,
    *,
    origin_bar_epoch: int,
    lookback_sec: int = 3 * 86_400,
) -> list[dict[str, float]]:
    """Closed 5m ``HERAT_PAPER_TOMORROW`` OHLC bars ``<= origin_bar_epoch``."""

    origin = int(origin_bar_epoch)
    window = max(int(lookback_sec), _BAR_SHIFT_5M_SEC)
    conn = _open_readonly_sqlite(ohlcv_db_path)
    if conn is None:
        return []
    try:
        rows = conn.execute(
            """
            SELECT bar_epoch, open, high, low, close
            FROM rollup_bars
            WHERE timeframe = '5m' AND series_code = ?
              AND bar_epoch >= ? AND bar_epoch <= ?
            ORDER BY bar_epoch ASC
            """,
            (HERAT_SERIES, origin - window - _BAR_SHIFT_5M_SEC, origin),
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    bars: list[dict[str, float]] = []
    for row in rows:
        bar_epoch = int(_f(row[0]))
        close = _f(row[4])
        close_epoch = bar_epoch + _BAR_SHIFT_5M_SEC
        if close_epoch > origin or close <= 0.0:
            continue
        bars.append(
            {
                "close_epoch": float(close_epoch),
                "open": _f(row[1], close),
                "high": _f(row[2], close),
                "low": _f(row[3], close),
                "close": close,
            }
        )
    return bars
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


def _window_log_return_bps(
    bars: Sequence[Mapping[str, float]], *, start_epoch: int, end_epoch: int
) -> float:
    """Log return between the last close before ``start_epoch`` and ``end``."""

    epochs = [int(_f(bar.get("close_epoch"))) for bar in bars]
    closes = [_f(bar.get("close")) for bar in bars]
    if len(epochs) < 2:
        return 0.0
    latest = bisect.bisect_right(epochs, int(end_epoch)) - 1
    if latest <= 0:
        return 0.0
    earlier = bisect.bisect_right(epochs, int(start_epoch)) - 1
    earlier = min(max(earlier, 0), latest - 1)
    value = log_return_bps(closes[earlier], closes[latest])
    return 0.0 if value is None else round(value, 3)


def _flow_imbalance(
    bars: Sequence[Mapping[str, float]], *, start_epoch: int
) -> tuple[float, float]:
    """``(log buy/sell imbalance, 1h net flow)`` for bars newer than ``start``."""

    buy = 0.0
    sell = 0.0
    for bar in bars:
        if int(_f(bar.get("close_epoch"))) > int(start_epoch):
            buy += _f(bar.get("buy_count"))
            sell += _f(bar.get("sell_count"))
    imbalance = math.log((buy + 1.0) / (sell + 1.0))
    return (round(imbalance, 4), round(buy - sell, 3))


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
    return round((statistics.fmean(recent) - mean) / (std / math.sqrt(len(recent))), 4)
def load_herat_orderflow_spreads_from_db(
    ohlcv_db_path: Path | str | None,
    *,
    origin_bar_epoch: int,
    today_max_age_sec: int = 7_200,
    carry_baseline_min_pairs: int = 48,
) -> dict[str, Any]:
    """Strictly causal Branch-2 fallback: spreads, order flow and USDT lead-lag.

    Reads closed 5m ``HERAT_PAPER_TOMORROW``, ``HERAT_PAPER_TODAY`` (age-gated),
    ``HERAT_CASH`` and ``USDT_IRT`` ``close``/``buy_count``/``sell_count``.
    The visual-only execution trades series is never touched.
    """

    origin = int(origin_bar_epoch)
    empty: dict[str, Any] = {
        "available": False,
        "source": "OHLCV_DB_FALLBACK",
        "tom_minus_cash_bps": 0.0,
        "tom_minus_today_bps": 0.0,
        "carry_baseline_tom_cash_bps": 0.0,
        "carry_baseline_tom_today_bps": 0.0,
        "carry_tom_cash_pairs": 0,
        "carry_tom_today_pairs": 0,
        "today_age_sec": None,
        "all3_log_buy_sell_1h": 0.0,
        "tom_cvd_1h_z": 0.0,
        "cash_bs_imb_1h": 0.0,
        "usdt_lead_diff_1h": 0.0,
        "usdt_ret_1h_bps": 0.0,
        "usdt_overnight_gap_bps": 0.0,
    }
    conn = _open_readonly_sqlite(ohlcv_db_path)
    if conn is None:
        return empty
    window_start = origin - 10 * 86_400
    try:
        tom = _flow_bars(
            conn, HERAT_SERIES, start_epoch=window_start, end_epoch=origin
        )
        today = _flow_bars(
            conn, HERAT_TODAY_SERIES, start_epoch=window_start, end_epoch=origin
        )
        cash = _flow_bars(
            conn, HERAT_CASH_SERIES, start_epoch=window_start, end_epoch=origin
        )
        usdt = _flow_bars(conn, USDT_SERIES, start_epoch=window_start, end_epoch=origin)
    finally:
        conn.close()
    if not tom:
        return empty

    hour_start = origin - 3_600
    tom_close = float(tom[-1]["close"])
    cash_close = float(cash[-1]["close"]) if cash else 0.0
    today_close = float(today[-1]["close"]) if today else 0.0
    today_age = int(origin - int(today[-1]["close_epoch"])) if today else None
    tom_minus_cash = (
        log_return_bps(cash_close, tom_close) if cash_close > 0.0 else 0.0
    ) or 0.0
    tom_minus_today = (
        log_return_bps(today_close, tom_close)
        if (
            today_close > 0.0
            and today_age is not None
            and today_age <= int(today_max_age_sec)
        )
        else 0.0
    ) or 0.0

    imbalances: list[float] = []
    for series_bars in (tom, today, cash):
        if not series_bars:
            continue
        imbalance, _net = _flow_imbalance(series_bars, start_epoch=hour_start)
        imbalances.append(imbalance)
    all3 = round(statistics.fmean(imbalances), 4) if imbalances else 0.0
    cash_imb = _flow_imbalance(cash, start_epoch=hour_start)[0] if cash else 0.0
    cvd_nets = [
        _f(bar.get("buy_count")) - _f(bar.get("sell_count")) for bar in tom
    ]
    tom_cvd_z = _cvd_z_score(cvd_nets, n_recent=12) if cvd_nets else 0.0

    usdt_ret_1h = (
        _window_log_return_bps(usdt, start_epoch=hour_start, end_epoch=origin)
        if usdt
        else 0.0
    )
    herat_ret_1h = _window_log_return_bps(tom, start_epoch=hour_start, end_epoch=origin)
    # USDT trades 24/7 while Herat closes overnight: measure Tether's move
    # while Herat was closed (or across a fresh Herat reopen within the last 1h).
    usdt_gap = 0.0
    if usdt and tom:
        last_tom_epoch = int(tom[-1]["close_epoch"])
        if origin - last_tom_epoch >= 3_600:
            usdt_gap = _window_log_return_bps(
                usdt, start_epoch=last_tom_epoch, end_epoch=origin
            )
        elif (
            len(tom) >= 2
            and int(tom[-1]["close_epoch"] - tom[-2]["close_epoch"]) >= _CLOSE_GAP_MIN_SEC
            and origin - last_tom_epoch <= 3_600
        ):
            usdt_gap = _window_log_return_bps(
                usdt,
                start_epoch=int(tom[-2]["close_epoch"]),
                end_epoch=last_tom_epoch,
            )

    tom_by_ep = {
        int(bar["close_epoch"]): float(bar["close"])
        for bar in tom
        if float(bar["close"]) > 0.0
    }
    tc_spreads: list[float] = []
    for bar in cash:
        ep = int(bar["close_epoch"])
        c_val = float(bar["close"])
        if ep in tom_by_ep and c_val > 0.0:
            val = log_return_bps(c_val, tom_by_ep[ep])
            if val is not None and abs(val) <= 400.0:
                tc_spreads.append(float(val))
    tt_spreads: list[float] = []
    for bar in today:
        ep = int(bar["close_epoch"])
        t_val = float(bar["close"])
        if ep in tom_by_ep and t_val > 0.0:
            val = log_return_bps(t_val, tom_by_ep[ep])
            if val is not None and abs(val) <= 400.0:
                tt_spreads.append(float(val))
    min_pairs = max(int(carry_baseline_min_pairs), 1)
    carry_tc = (
        round(float(statistics.median(tc_spreads)), 3)
        if len(tc_spreads) >= min_pairs
        else 0.0
    )
    carry_tt = (
        round(float(statistics.median(tt_spreads)), 3)
        if len(tt_spreads) >= min_pairs
        else 0.0
    )

    return {
        "available": True,
        "source": "OHLCV_DB_FALLBACK",
        "tom_minus_cash_bps": round(float(tom_minus_cash), 3),
        "tom_minus_today_bps": round(float(tom_minus_today), 3),
        "carry_baseline_tom_cash_bps": float(carry_tc),
        "carry_baseline_tom_today_bps": float(carry_tt),
        "carry_tom_cash_pairs": int(len(tc_spreads)),
        "carry_tom_today_pairs": int(len(tt_spreads)),
        "today_age_sec": today_age,
        "all3_log_buy_sell_1h": float(all3),
        "tom_cvd_1h_z": float(tom_cvd_z),
        "cash_bs_imb_1h": round(float(cash_imb), 4),
        "usdt_lead_diff_1h": round(float(usdt_ret_1h) - float(herat_ret_1h), 3),
        "usdt_ret_1h_bps": round(float(usdt_ret_1h), 3),
        "usdt_overnight_gap_bps": float(usdt_gap),
    }
# ---------------------------------------------------------------------------
# Canonical clock normalisation + Phase 0B shield context (channel ``HERAT``)
# ---------------------------------------------------------------------------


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
def load_herat_shield_context(
    macro_calendar_db_path: Path | str | None,
    *,
    tick_epoch: int,
    clocks: Mapping[str, CanonicalHorizonClock],
) -> dict[str, Any]:
    """Phase 0B shields for the ``HERAT`` channel only (fail-open to ``CLEAR``)."""

    tick = int(tick_epoch)
    windows: dict[str, tuple[int, int]] = {}
    for horizon, clock in clocks.items():
        windows[str(horizon)] = (int(clock.origin_bar_epoch), int(clock.target_epoch))
    events = _load_red_events(macro_calendar_db_path)
    shields: dict[str, dict[str, Any]] = {}
    cluster_key: str | None = None
    if events:
        try:
            evaluated = evaluate_horizon_event_shields(
                events, tick_epoch=tick, horizons=windows, channel="HERAT"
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
        "channel": "HERAT",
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


def load_ta_snapshot(ta_snapshot_path: Path | str | None) -> dict[str, Any]:
    """Fail-open read of the TA-shadow ``ta_shadow_latest_snapshot.json``."""

    if ta_snapshot_path is None:
        return {}
    try:
        payload = json.loads(Path(ta_snapshot_path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    return dict(payload) if isinstance(payload, Mapping) else {}
# ---------------------------------------------------------------------------
# Branch 1: herat_pure_ta (price-only, zero patterns/USDT/news)
# ---------------------------------------------------------------------------


def _ema(values: Sequence[float], span: int) -> list[float]:
    """Pure-stdlib EMA series (seeded with the SMA of the first ``span`` values)."""

    window = max(int(span), 1)
    if len(values) < window:
        return []
    alpha = 2.0 / (float(window) + 1.0)
    seed = statistics.fmean([float(value) for value in values[:window]])
    out = [seed]
    for value in values[window:]:
        out.append(alpha * float(value) + (1.0 - alpha) * out[-1])
    return out


def _rsi(values: Sequence[float], period: int = 14) -> float:
    """Classic simple-mean RSI on the latest ``period`` changes."""

    if len(values) < period + 1:
        return 50.0
    gains: list[float] = []
    losses: list[float] = []
    for index in range(len(values) - period, len(values)):
        change = float(values[index]) - float(values[index - 1])
        if change > 0.0:
            gains.append(change)
            losses.append(0.0)
        else:
            gains.append(0.0)
            losses.append(-change)
    avg_gain = statistics.fmean(gains) if gains else 0.0
    avg_loss = statistics.fmean(losses) if losses else 0.0
    if avg_loss <= 0.0:
        return 100.0 if avg_gain > 0.0 else 50.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def _zone_pressure_bps(
    asset_snapshot: Mapping[str, Any], *, cap: float = 8.0
) -> tuple[float, dict[str, Any]]:
    """Small S/R wall pressure bounded to ``±cap`` bps (never load-bearing)."""

    supports = [
        zone
        for zone in (asset_snapshot.get("support_zones") or [])
        if isinstance(zone, Mapping)
    ]
    resistances = [
        zone
        for zone in (asset_snapshot.get("resistance_zones") or [])
        if isinstance(zone, Mapping)
    ]
    pressure = 0.0
    detail: dict[str, Any] = {
        "nearest_support_atr": None,
        "nearest_resistance_atr": None,
    }
    if supports:
        nearest = min(
            supports, key=lambda zone: abs(_f(zone.get("distance_atr"), 99.0))
        )
        distance = abs(_f(nearest.get("distance_atr"), 99.0))
        detail["nearest_support_atr"] = round(distance, 4)
        if distance <= 0.5:
            pressure += 3.0
    if resistances:
        nearest = min(
            resistances, key=lambda zone: abs(_f(zone.get("distance_atr"), 99.0))
        )
        distance = abs(_f(nearest.get("distance_atr"), 99.0))
        detail["nearest_resistance_atr"] = round(distance, 4)
        if distance <= 0.5:
            pressure -= 3.0
    return (_clip(pressure, -cap, cap), detail)
def _snapshot_ta_forecast_bps(
    ta_snapshot: Mapping[str, Any],
    *,
    horizon: str,
    tick_epoch: int,
) -> tuple[float | None, float | None, str, dict[str, Any]]:
    """``(p50_simple_bps, sigma_bps, source_kind, detail)`` from the TA snapshot."""

    assets = ta_snapshot.get("assets") or {}
    if not isinstance(assets, Mapping):
        return (None, None, "", {})
    tick = int(tick_epoch)
    asset15 = assets.get("HERAT_PAPER_TOMORROW|15m") or {}
    asset1h = assets.get("HERAT_PAPER_TOMORROW|1h") or {}
    if not isinstance(asset15, Mapping):
        asset15 = {}
    if not isinstance(asset1h, Mapping):
        asset1h = {}
    source_epoch = int(_f(asset15.get("timestamp"))) or int(
        _f(ta_snapshot.get("generated_at_epoch"))
    )
    fresh = bool(source_epoch) and 0 <= tick - source_epoch <= _TA_SNAPSHOT_MAX_AGE_SEC
    detail: dict[str, Any] = {
        "snapshot_source_epoch": int(source_epoch),
        "snapshot_freshness_sec": (
            int(max(tick - source_epoch, 0)) if source_epoch else 0
        ),
        "snapshot_fresh": bool(fresh),
        "snapshot_source_utc": (
            datetime.fromtimestamp(source_epoch, tz=timezone.utc).isoformat(
                timespec="seconds"
            )
            if source_epoch > 0
            else ""
        ),
    }
    zone_pressure, zone_detail = _zone_pressure_bps(asset15 or asset1h)
    detail.update(zone_detail)
    detail["zone_pressure_bps"] = round(float(zone_pressure), 3)

    if fresh:
        forecasts = asset15.get("forecasts") or {}
        if not isinstance(forecasts, Mapping):
            forecasts = {}
        forecast: Mapping[str, Any] = {}
        if horizon == "240m":
            forecast = forecasts.get("H16") or {}
        elif horizon == "60m":
            forecast = forecasts.get("H4") or {}
        else:
            forecast = forecasts.get("H4") or {}
        forecast = forecast if isinstance(forecast, Mapping) else {}
        p50 = _opt_float(forecast.get("ret_p50_bps"))
        used_1h = False
        active_forecast: Mapping[str, Any] = forecast
        if horizon == "30m" and p50 is not None:
            p50 = 0.5 * p50
        if p50 is None:
            forecast_1h = (asset1h.get("forecasts") or {}).get("H4") or {}
            forecast_1h = (
                forecast_1h if isinstance(forecast_1h, Mapping) else {}
            )
            p50_1h = _opt_float(forecast_1h.get("ret_p50_bps"))
            if p50_1h is not None:
                p50 = float(p50_1h) * _TA_1H_FALLBACK_SCALE.get(horizon, 0.25)
                active_forecast = forecast_1h
                used_1h = True
                detail["snapshot_forecast_1h_scaled"] = True
        if p50 is not None:
            p10 = _opt_float(active_forecast.get("ret_p10_bps"))
            p90 = _opt_float(active_forecast.get("ret_p90_bps"))
            sigma: float | None = None
            if p10 is not None and p90 is not None and p90 > p10:
                sigma = (float(p90) - float(p10)) / _SIGMA_DIVISOR
                if used_1h:
                    sigma *= math.sqrt(_TA_1H_FALLBACK_SCALE.get(horizon, 0.25))
                elif horizon == "30m":
                    sigma *= 1.0 / math.sqrt(2.0)
            return (
                float(p50) + float(zone_pressure),
                sigma,
                "TA_SNAPSHOT",
                detail,
            )
    return (None, None, "", detail)


def _ohlcv_ta_bps(
    bars: Sequence[Mapping[str, float]],
    *,
    horizon: str,
) -> tuple[float | None, float | None, dict[str, Any]]:
    """Pure price-only OHLCV TA: ``(p50_simple_bps, sigma_bps, detail)``."""

    if len(bars) < 24:
        return (None, None, {"ohlcv_bars": int(len(bars))})
    closes = [_f(bar.get("close")) for bar in bars]
    highs = [_f(bar.get("high"), closes[-1]) for bar in bars]
    lows = [_f(bar.get("low"), closes[-1]) for bar in bars]
    ema_fast = _ema(closes, 12)
    ema_slow = _ema(closes, 48)
    slope_bps = 0.0
    if ema_fast and ema_slow and ema_slow[-1] > 0.0:
        slope_bps = _clip(10_000.0 * math.log(ema_fast[-1] / ema_slow[-1]), -80.0, 80.0)
    trend_bps = 0.6 * slope_bps
    rsi = _rsi(closes[-60:], 14)
    if trend_bps > 0.0 and rsi >= 72.0:
        trend_bps *= 0.60
    elif trend_bps < 0.0 and rsi <= 28.0:
        trend_bps *= 0.60
    day_bars = min(len(bars), 288)  # 24h of closed 5m bars
    window_high = max(highs[-day_bars:])
    window_low = min(lows[-day_bars:])
    pivot_bps = 0.0
    if window_high > window_low:
        position = (closes[-1] - window_low) / (window_high - window_low)
        pivot_bps = _clip((position - 0.5) * 2.0 * 6.0, -6.0, 6.0)
    returns: list[float] = []
    for index in range(1, len(bars)):
        prev_close = closes[index - 1]
        if prev_close <= 0.0:
            continue
        dt_sec = int(_f(bars[index].get("close_epoch"))) - int(
            _f(bars[index - 1].get("close_epoch"))
        )
        # Skip overnight/weekend gaps so 12h jumps never inflate 5m vol.
        if dt_sec <= 0 or dt_sec > 900:
            continue
        ret = 10_000.0 * math.log(closes[index] / prev_close)
        if abs(ret) <= _OUTLIER_CLIP_BPS:
            returns.append(ret)
    std_5m = statistics.pstdev(returns[-120:]) if len(returns) >= 2 else 0.0
    horizon_bars = max(int(HORIZON_SECONDS.get(str(horizon), 3_600)) // 300, 1)
    sigma = max(std_5m * math.sqrt(horizon_bars), 1.0)
    p50 = _clip(trend_bps + pivot_bps, -90.0, 90.0)
    detail = {
        "ohlcv_bars": int(len(bars)),
        "ema12_vs_ema48_bps": round(float(slope_bps), 3),
        "rsi_14": round(float(rsi), 3),
        "pivot_position_bps": round(float(pivot_bps), 3),
        "std_5m_bps": round(float(std_5m), 3),
        "horizon_bars": int(horizon_bars),
    }
    return (float(p50), float(sigma), detail)
def _build_herat_pure_ta_branch(
    index: Mapping[tuple[str, str], Mapping[str, Any]],
    *,
    horizon: str,
    tick_epoch: int,
    ta_snapshot: Mapping[str, Any],
    ohlcv_tail: Sequence[Mapping[str, float]],
    priors: Mapping[str, Any],
) -> BranchPrediction:
    """``herat_pure_ta``: price-only TA (zero patterns, spreads, USDT or news)."""

    key = str(horizon)
    deadband = _deadband_for(key)
    min_half = _TA_MIN_HALF_BAND_BPS.get(key, 14.0)
    shrinkage = _prior_map(priors, "ta_shrinkage").get(key, 1.0)
    cap = _prior_map(priors, "ta_cap_bps").get(key, 38.0)
    detail: dict[str, Any] = {}

    # ---- Priority 1: the TA-shadow snapshot forecast ----------------------
    snapshot_p50, snapshot_sigma, source_kind, snapshot_detail = (
        _snapshot_ta_forecast_bps(ta_snapshot, horizon=key, tick_epoch=tick_epoch)
    )
    detail.update(snapshot_detail)

    # ---- Priority 2: pure OHLCV TA on closed HERAT_PAPER_TOMORROW bars ----
    ohlcv_p50: float | None = None
    ohlcv_sigma: float | None = None
    ohlcv_detail: dict[str, Any] = {}
    if snapshot_p50 is None and len(ohlcv_tail) >= 24:
        ohlcv_p50, ohlcv_sigma, ohlcv_detail = _ohlcv_ta_bps(
            ohlcv_tail, horizon=key
        )
        if ohlcv_p50 is not None:
            source_kind = "OHLCV_DIRECT"
            detail.update(ohlcv_detail)

    # ---- Priority 3: the herat_pod pure-TA (ta_v1_*) fallback -------------
    if snapshot_p50 is None and ohlcv_p50 is None:
        view = index.get(("herat_pod", key))
        if _usable(view, tick_epoch):
            evidence = dict(view.get("evidence") or {})
            fallback = _opt_float(evidence.get("ta_v1_ens_bps"))
            if fallback is None:
                fallback = _opt_float(evidence.get("ta_v1_rule_bps"))
            if fallback is not None:
                snapshot_p50 = float(fallback)
                snapshot_sigma = max(0.6 * abs(float(fallback)), min_half)
                source_kind = "HERAT_POD_TA_V1_FALLBACK"
                detail["herat_pod_ta_v1_bps"] = round(float(fallback), 3)
    if snapshot_p50 is None and ohlcv_p50 is None:
        return _unavailable(
            "herat_pure_ta",
            key,
            "PURE_TA_UNAVAILABLE",
            meta={
                "desk_part": "TA",
                "orthogonality_audit": "PURE_OHLCV_NO_PATTERNS_NO_USDT_NO_NEWS",
                **detail,
            },
        )

    raw_p50 = float(snapshot_p50 if snapshot_p50 is not None else (ohlcv_p50 or 0.0))
    raw_sigma = (
        snapshot_sigma
        if snapshot_sigma is not None
        else (
            ohlcv_sigma
            if ohlcv_sigma is not None
            else max(0.6 * abs(raw_p50), min_half / _Z80)
        )
    )
    p50 = _clip(simple_to_log_bps(raw_p50 * shrinkage), -cap, cap)
    # ``raw_sigma`` is a 1-sigma std dev; P10/P90 requires ±1.2816 * sigma.
    # Shrinkage calibrates point bias, never compresses real market volatility.
    half = max(float(raw_sigma) * _Z80, min_half)
    band = _ordered_band(p50 - half, p50, p50 + half, min_half=min_half)
    probs = gaussian_event_probs(band[0], band[1], band[2], deadband)
    decision, reason = _decide(*probs, priors=priors)
    confidence = _clip(0.40 + abs(band[1]) / max(cap, 1.0) * 0.45, 0.0, 0.90)
    return _branch(
        "herat_pure_ta",
        key,
        available=True,
        p10=band[0],
        p50=band[1],
        p90=band[2],
        prob_up=probs[0],
        prob_range=probs[1],
        prob_down=probs[2],
        confidence=confidence,
        decision_state=decision,
        abstain_reason=reason,
        meta={
            "desk_part": "TA",
            "source_kind": source_kind or "PURE_TA",
            "raw_p50_bps": round(float(raw_p50), 3),
            "ta_shrinkage": round(float(shrinkage), 4),
            "ta_cap_bps": round(float(cap), 3),
            "deadband_bps": deadband,
            "orthogonality_audit": "PURE_OHLCV_NO_PATTERNS_NO_USDT_NO_NEWS",
            **detail,
        },
    )
# ---------------------------------------------------------------------------
# Branch 2: herat_pattern_usdt (behavioural patterns, flow, spreads, USDT)
# ---------------------------------------------------------------------------


def _realized_sigma_bps(
    bars: Sequence[Mapping[str, float]], *, horizon: str, fallback: float
) -> float:
    """Realised 5m Herat volatility scaled to ``horizon`` (fallback when thin)."""

    if len(bars) < 12:
        return float(fallback)
    closes = [_f(bar.get("close")) for bar in bars]
    returns: list[float] = []
    for index in range(1, len(bars)):
        prev_close = closes[index - 1]
        if prev_close <= 0.0:
            continue
        dt_sec = int(_f(bars[index].get("close_epoch"))) - int(
            _f(bars[index - 1].get("close_epoch"))
        )
        if dt_sec <= 0 or dt_sec > 900:
            continue
        ret = 10_000.0 * math.log(closes[index] / prev_close)
        if abs(ret) <= _OUTLIER_CLIP_BPS:
            returns.append(ret)
    if len(returns) < 2:
        return float(fallback)
    std_5m = statistics.pstdev(returns[-120:])
    horizon_bars = max(int(HORIZON_SECONDS.get(str(horizon), 3_600)) // 300, 1)
    sigma = std_5m * math.sqrt(horizon_bars)
    if sigma <= 0.0 or not math.isfinite(sigma):
        return float(fallback)
    return round(float(sigma), 3)


def _build_herat_pattern_usdt_branch(
    index: Mapping[tuple[str, str], Mapping[str, Any]],
    *,
    horizon: str,
    tick_epoch: int,
    db_spreads: Mapping[str, Any] | None,
    ohlcv_tail: Sequence[Mapping[str, float]],
    priors: Mapping[str, Any],
) -> BranchPrediction:
    """``herat_pattern_usdt``: purely behavioural quotes, flow and USDT lead-lag."""

    key = str(horizon)
    deadband = _deadband_for(key)
    cap = _prior_map(priors, "pattern_usdt_cap_bps").get(key, 32.0)
    per_code = _prior_map(priors, "pattern_per_code_bps").get(key, 5.5)
    today_max_age = _f(priors.get("today_max_age_sec"), 7_200.0)
    fallback_sigma = _PATTERN_FALLBACK_SIGMA_BPS.get(key, 30.0)

    hash_view = index.get(("herat_pod", key))
    evidence: dict[str, Any] = {}
    source = ""
    if _usable(hash_view, tick_epoch):
        evidence = dict((hash_view or {}).get("evidence") or {})
        source = "HERAT_POD"
    elif isinstance(db_spreads, Mapping) and db_spreads.get("available"):
        evidence = dict(db_spreads)
        source = "OHLCV_DB_FALLBACK"

    active_patterns = [
        dict(item)
        for item in (evidence.get("active_patterns") or [])
        if isinstance(item, Mapping)
    ]
    behavioural: list[str] = []
    excluded: list[str] = []
    unknown: list[str] = []
    pattern_bps = 0.0
    for item in active_patterns:
        code = str(item.get("code") or "")
        if code in BEHAVIORAL_PATTERN_POLARITY:
            behavioural.append(code)
            pattern_bps += float(BEHAVIORAL_PATTERN_POLARITY[code]) * per_code
        elif code in EXCLUDED_TA_PATTERN_CODES:
            excluded.append(code)
        elif code:
            unknown.append(code)
    pattern_bps = _clip(pattern_bps, -0.55 * cap, 0.55 * cap)

    today_age_raw = evidence.get("today_age_sec")
    today_age = _opt_float(today_age_raw)
    today_ok = (
        today_age is not None and 0.0 <= float(today_age) <= float(today_max_age)
    )
    tom_minus_cash = _f(evidence.get("tom_minus_cash_bps"))
    tom_minus_today = _f(evidence.get("tom_minus_today_bps"))
    carry_tc = _f((db_spreads or {}).get("carry_baseline_tom_cash_bps"), 0.0)
    carry_tt = _f((db_spreads or {}).get("carry_baseline_tom_today_bps"), 0.0)
    tom_minus_cash_excess = tom_minus_cash - carry_tc
    tom_minus_today_excess = tom_minus_today - carry_tt
    spread_bps = _clip(0.18 * tom_minus_cash_excess, -8.0, 8.0)
    spread_bps += _clip(0.12 * tom_minus_today_excess, -5.0, 5.0) if today_ok else 0.0
    spread_bps = _clip(spread_bps, -13.0, 13.0)

    orderflow_raw = (
        3.5 * _f(evidence.get("all3_log_buy_sell_1h"))
        + 2.5 * _f(evidence.get("tom_cvd_1h_z"))
        + 2.0 * _f(evidence.get("cash_bs_imb_1h"))
    )
    orderflow_bps = _clip(orderflow_raw, -10.0, 10.0) * _ORDERFLOW_HORIZON_SCALE.get(
        key, 1.0
    )
    usdt_raw = (
        0.45 * _f(evidence.get("usdt_lead_diff_1h"))
        + 0.25 * _f(evidence.get("usdt_ret_1h_bps"))
        + 0.30 * _f(evidence.get("usdt_overnight_gap_bps"))
    )
    usdt_bps = _clip(usdt_raw, -12.0, 12.0) * _USDT_HORIZON_SCALE.get(key, 1.0)
    active_usdt_pattern = any(code in USDT_PATTERN_CODES for code in behavioural)
    usdt_dominant = bool(abs(usdt_bps) >= 6.0 or active_usdt_pattern)

    combined = _clip(pattern_bps + spread_bps + orderflow_bps + usdt_bps, -cap, cap)
    if not source:
        return _unavailable(
            "herat_pattern_usdt",
            key,
            "PATTERN_USDT_INPUTS_UNAVAILABLE",
            meta={
                "desk_part": "PATTERN_USDT",
                "orthogonality_audit": "PATTERNS_SPREADS_ORDERFLOW_USDT_ONLY",
            },
        )
    sigma = _realized_sigma_bps(
        ohlcv_tail, horizon=key, fallback=float(fallback_sigma)
    )
    p50 = simple_to_log_bps(float(combined))
    band = _ordered_band(
        p50 - sigma * _Z80, p50, p50 + sigma * _Z80, min_half=max(4.0, 0.25 * sigma)
    )
    probs = gaussian_event_probs(band[0], band[1], band[2], deadband)
    decision, reason = _decide(*probs, priors=priors)
    confidence = _clip(
        0.38
        + 0.35 * abs(float(combined)) / max(cap, 1.0)
        + (0.05 if active_usdt_pattern else 0.0),
        0.0,
        0.90,
    )
    return _branch(
        "herat_pattern_usdt",
        key,
        available=True,
        p10=band[0],
        p50=band[1],
        p90=band[2],
        prob_up=probs[0],
        prob_range=probs[1],
        prob_down=probs[2],
        confidence=confidence,
        decision_state=decision,
        abstain_reason=reason,
        meta={
            "desk_part": "PATTERN_USDT",
            "source": source,
            "source_kind": source,
            "pattern_bps": round(float(pattern_bps), 3),
            "spread_bps": round(float(spread_bps), 3),
            "orderflow_bps": round(float(orderflow_bps), 3),
            "usdt_component_bps": round(float(usdt_bps), 3),
            "usdt_dominant": bool(usdt_dominant),
            "active_usdt_pattern": bool(active_usdt_pattern),
            "combined_bps": round(float(combined), 3),
            "pattern_usdt_cap_bps": round(float(cap), 3),
            "pattern_per_code_bps": round(float(per_code), 3),
            "today_included": bool(today_ok),
            "today_age_sec": None if today_age is None else int(today_age),
            "tom_minus_cash_bps": round(float(tom_minus_cash), 3),
            "tom_minus_today_bps": round(float(tom_minus_today), 3),
            "carry_baseline_tom_cash_bps": round(float(carry_tc), 3),
            "carry_baseline_tom_today_bps": round(float(carry_tt), 3),
            "tom_minus_cash_excess_bps": round(float(tom_minus_cash_excess), 3),
            "tom_minus_today_excess_bps": round(float(tom_minus_today_excess), 3),
            "usdt_overnight_gap_bps": round(
                float(evidence.get("usdt_overnight_gap_bps") or 0.0), 3
            ),
            "active_behavioral_patterns": behavioural,
            "excluded_ta_patterns": excluded,
            "unknown_patterns": unknown,
            "deadband_bps": deadband,
            "sigma_bps": round(float(sigma), 3),
            "orthogonality_audit": "PATTERNS_SPREADS_ORDERFLOW_USDT_ONLY",
        },
    )
# ---------------------------------------------------------------------------
# Branch 3: herat_news_only (Iran/regional FX news + HERAT calendar shield)
# ---------------------------------------------------------------------------


def _newest_catalyst(
    catalysts: Sequence[Any], *, tick_epoch: int, exclude_flat: bool = False
) -> tuple[int, float, dict[str, Any] | None]:
    """Newest live (non-denied, non-zero) catalyst epoch / age / payload."""

    newest_epoch = 0
    newest_age = -1.0
    newest: dict[str, Any] | None = None
    for item in catalysts:
        if not isinstance(item, Mapping):
            continue
        if str(item.get("event_status") or "") in ("DENIED", "CANCELLED"):
            continue
        if exclude_flat and str(item.get("tape_status") or "") in (
            "TAPE_PRICED_IN_FLAT",
            "TAPE_REVERSED",
        ):
            continue
        if abs(_f(item.get("effective_score"))) <= 0.0:
            continue
        age_min = _f(item.get("age_min"), -1.0)
        if age_min < 0.0:
            continue
        epoch = int(tick_epoch) - int(age_min * 60.0)
        if epoch > newest_epoch:
            newest_epoch = epoch
            newest_age = age_min
            newest = dict(item)
    return int(newest_epoch), float(newest_age), newest


def _build_herat_news_branch(
    index: Mapping[tuple[str, str], Mapping[str, Any]],
    *,
    horizon: str,
    tick_epoch: int,
    shield: Mapping[str, Any],
    priors: Mapping[str, Any],
) -> BranchPrediction:
    """``herat_news_only``: Iran/regional news score + ``HERAT`` shield widening."""

    key = str(horizon)
    deadband = _deadband_for(key)
    view = index.get(("iran_news_pod", key))
    if not _usable(view, tick_epoch):
        return _unavailable(
            "herat_news_only",
            key,
            "NEWS_SIGNAL_UNAVAILABLE",
            meta={"desk_part": "NEWS", "shield_mode": str(shield.get("shield_mode"))},
        )
    evidence = dict((view or {}).get("evidence") or {})
    effective = _f(
        evidence.get("herat_effective_score"), _f(evidence.get("effective_score"))
    )
    ladder = str(evidence.get("dominant_ladder") or "NONE")
    tape_confirmed = int(_f(evidence.get("tape_confirmed_count")))
    priced_in = int(_f(evidence.get("priced_in_filtered_count")))
    neutral_moved = int(_f(evidence.get("neutral_moved_count")))
    event_status_counts = {
        str(status): int(_f(count))
        for status, count in dict(evidence.get("event_status_counts") or {}).items()
    }
    occurred_or_live = (
        event_status_counts.get("OCCURRED", 0)
        + event_status_counts.get("ANNOUNCED", 0)
        + event_status_counts.get("SPECULATION", 0)
    )
    denied_cnt = (
        event_status_counts.get("DENIED", 0)
        + event_status_counts.get("CANCELLED", 0)
    )
    bazaar_closure = bool(evidence.get("bazaar_closure_alert")) and not (
        denied_cnt > 0 and occurred_or_live == 0
    )
    shock = _clip(_f(evidence.get("shock_band_multiplier"), 1.0), 1.0, 1.35)
    catalysts = [
        dict(item)
        for item in (evidence.get("top_catalysts") or [])
        if isinstance(item, Mapping)
        and str(item.get("event_status") or "") not in ("DENIED", "CANCELLED")
    ]
    newest_epoch, newest_age, newest = _newest_catalyst(
        catalysts, tick_epoch=int(tick_epoch)
    )

    scale = _prior_map(priors, "rt_news_bps_scale").get(key, 40.0)
    cap = _prior_map(priors, "rt_news_cap_bps").get(key, 35.0)
    news_simple = _clip(effective * scale, -cap, cap)
    base_half = _NEWS_BASE_HALF_BAND_BPS.get(key, 30.0) * shock
    widen = 1.0
    shield_mode = str(shield.get("shield_mode") or "CLEAR")
    if shield_mode == "ACTIVE_ABSTAIN_SHIELD":
        widen = max(widen, _f(priors.get("shield_widen_active"), 1.35))
    elif shield.get("spans_red_event"):
        widen = max(widen, _f(priors.get("shield_widen_span"), 1.25))
    if bazaar_closure:
        widen = max(widen, _f(priors.get("bazaar_closure_band_mult"), 1.35))

    half = max(base_half * widen, 2.0)
    p50 = simple_to_log_bps(float(news_simple))
    band = _ordered_band(p50 - half, p50, p50 + half, min_half=base_half * 0.25)
    probs = gaussian_event_probs(band[0], band[1], band[2], deadband)
    decision, reason = _decide(*probs, priors=priors)
    if bazaar_closure:
        decision = "ABSTAIN"
        reason = "BAZAAR_CLOSURE_ALERT"
    elif bool(shield.get("enforce_abstain")):
        decision = "ABSTAIN"
        reason = str(shield.get("abstain_reason") or "PRE_EVENT_VOLATILITY_SHIELD")
    confidence = _clip(0.40 + abs(effective) * 0.45, 0.0, 0.92)
    return _branch(
        "herat_news_only",
        key,
        available=True,
        p10=band[0],
        p50=band[1],
        p90=band[2],
        prob_up=probs[0],
        prob_range=probs[1],
        prob_down=probs[2],
        confidence=confidence,
        decision_state=decision,
        abstain_reason=reason,
        meta={
            "desk_part": "NEWS",
            "source": "IRAN_NEWS_POD",
            "effective_score": round(float(effective), 4),
            "herat_effective_score": round(float(effective), 4),
            "dominant_ladder": ladder,
            "tape_confirmed_count": int(tape_confirmed),
            "priced_in_filtered_count": int(priced_in),
            "neutral_moved_count": int(neutral_moved),
            "event_status_counts": event_status_counts,
            "bazaar_closure_alert": bool(bazaar_closure),
            "shock_band_multiplier": float(shock),
            "news_bps": round(float(news_simple), 3),
            "rt_news_cap_bps": round(float(cap), 3),
            "rt_news_bps_scale": round(float(scale), 3),
            "band_widen": round(float(widen), 4),
            "shield_mode": shield_mode,
            "spans_red_event": bool(shield.get("spans_red_event")),
            "newest_catalyst_epoch": int(newest_epoch),
            "newest_catalyst_age_min": float(newest_age),
            "newest_catalyst_tape_status": str(
                (newest or {}).get("tape_status") or ""
            ),
            "newest_catalyst_tape_bps": round(
                _f((newest or {}).get("tape_bps")), 3
            ),
            "newest_catalyst_title": str((newest or {}).get("title") or ""),
            "catalysts_seen": int(len(catalysts)),
            "deadband_bps": deadband,
            "orthogonality_audit": "IRAN_NEWS_AND_HERAT_SHIELD_ONLY",
        },
    )
# ---------------------------------------------------------------------------
# Shared-source attribution (USDT impulse / Middle-East kinetic shared driver)
# ---------------------------------------------------------------------------


def _news_quality(meta: Mapping[str, Any]) -> float:
    """News-quality multiplier on the inverse-variance weight (bounded)."""

    quality = 1.0
    ladder = str(meta.get("dominant_ladder") or "NONE")
    if ladder in ("L3_POLICY_ACTION", "L4_KINETIC_CLOSURE") and int(
        _f(meta.get("tape_confirmed_count"), 0)
    ) > 0:
        quality *= 1.15
    if ladder == "L1_RHETORIC":
        quality *= 0.70
    if int(_f(meta.get("priced_in_filtered_count"), 0)) > 0 and int(
        _f(meta.get("tape_confirmed_count"), 0)
    ) == 0:
        quality *= 0.60
    return _clip(quality, 0.25, 1.50)


def _detect_usdt_overlap(
    pattern_branch: BranchPrediction,
    news_branch: BranchPrediction,
    *,
    recent_usdt_move_bps: float,
    priors: Mapping[str, Any],
) -> bool:
    """True when the tape/news already paid the same-direction USDT impulse."""

    if not (pattern_branch.available and news_branch.available):
        return False
    pat_p50 = _f(pattern_branch.p50_bps)
    news_p50 = _f(news_branch.p50_bps)
    if pat_p50 == 0.0 or news_p50 == 0.0 or pat_p50 * news_p50 <= 0.0:
        return False
    pmeta = dict(pattern_branch.meta or {})
    nmeta = dict(news_branch.meta or {})
    window = _f(priors.get("overlap_window_min"), 20.0)
    min_bps = _f(priors.get("overlap_min_usdt_bps"), 12.0)
    age_min = _f(nmeta.get("newest_catalyst_age_min"), -1.0)
    tape_status = str(nmeta.get("newest_catalyst_tape_status") or "")
    tape_bps = _f(nmeta.get("newest_catalyst_tape_bps"), 0.0)
    if not (
        0.0 <= age_min <= window
        and tape_status == "TAPE_CONFIRMED"
        and abs(tape_bps) >= min_bps
        and tape_bps * pat_p50 > 0.0
    ):
        return False
    usdt_component = _f(pmeta.get("usdt_component_bps"), 0.0)
    active_usdt_pattern = bool(pmeta.get("active_usdt_pattern"))
    usdt_impulse = bool(
        (abs(usdt_component) >= 6.0 and usdt_component * pat_p50 > 0.0)
        or (abs(recent_usdt_move_bps) >= min_bps and recent_usdt_move_bps * pat_p50 > 0.0)
        or active_usdt_pattern
    )
    return usdt_impulse


def _detect_shared_drivers(
    *,
    horizon: str,
    tick_epoch: int,
    index: Mapping[tuple[str, str], Mapping[str, Any]],
    pattern_branch: BranchPrediction,
    news_branch: BranchPrediction,
    recent_usdt_move_bps: float,
    xau_synthesis: Any,
    priors: Mapping[str, Any],
) -> list[str]:
    """Attributable shared drivers: ``USDT_IMPULSE`` and ``ME_KINETIC_SHARED``."""

    key = str(horizon)
    drivers: list[str] = []
    if _detect_usdt_overlap(
        pattern_branch,
        news_branch,
        recent_usdt_move_bps=recent_usdt_move_bps,
        priors=priors,
    ):
        drivers.append("USDT_IMPULSE")

    nmeta = dict(news_branch.meta or {})
    herat_ladder = str(nmeta.get("dominant_ladder") or "NONE")
    herat_effective = abs(_f(nmeta.get("herat_effective_score")))
    xau_ladder = ""
    xau_effective = 0.0
    global_view = index.get(("global_macro_news_pod", key))
    if _usable(global_view, tick_epoch):
        g_ev = dict((global_view or {}).get("evidence") or {})
        xau_ladder = str(g_ev.get("dominant_ladder") or "")
        xau_effective = _f(
            g_ev.get("xau_effective_score"), _f(g_ev.get("effective_score"))
        )
    if xau_synthesis is not None:
        horizons = getattr(xau_synthesis, "horizons", None)
        verdict = (
            dict(horizons).get(key) if isinstance(horizons, Mapping) else None
        )
        news_meta = getattr(
            getattr(verdict, "news_branch", None), "meta", None
        )
        if isinstance(news_meta, Mapping):
            if str(news_meta.get("dominant_ladder") or "") in (
                "L3_POLICY_ACTION",
                "L4_KINETIC_CLOSURE",
            ):
                xau_ladder = str(news_meta.get("dominant_ladder"))
            xau_effective = max(xau_effective, abs(_f(news_meta.get("effective_score"))))
    if (
        xau_ladder in ("L3_POLICY_ACTION", "L4_KINETIC_CLOSURE")
        and abs(xau_effective) >= 0.25
        and herat_ladder in ("L3_POLICY_ACTION", "L4_KINETIC_CLOSURE")
        and herat_effective >= 0.15
    ):
        drivers.append("ME_KINETIC_SHARED")
    return drivers
# ---------------------------------------------------------------------------
# Generic subset fusion engine (fused verdict + every leave-one-out ablation)
# ---------------------------------------------------------------------------


def _weighted_precision(
    cores: Mapping[str, Mapping[str, Any]],
    *,
    priors: Mapping[str, Any] | None = None,
) -> tuple[float, float]:
    """``(weighted_mean, inv_var_total)`` with branch priors and news quality."""

    raw_weights = dict((priors or {}).get("branch_prior_weights") or {})
    raw_inv_total = 0.0
    w_inv_total = 0.0
    weighted = 0.0
    for name, core in cores.items():
        prior_w = _clip(_f(raw_weights.get(str(name)), 1.0), 0.05, 2.0)
        quality = _news_quality(core.get("meta") or {}) if str(name) == "news" else 1.0
        raw_inv_var = 1.0 / max(float(core["sigma"]) ** 2, 64.0)
        w_inv_var = prior_w * quality * raw_inv_var
        raw_inv_total += raw_inv_var
        w_inv_total += w_inv_var
        weighted += float(core["p50"]) * w_inv_var
    if w_inv_total <= 0.0:
        return (0.0, 0.0)
    return (weighted / w_inv_total, raw_inv_total)


def _weighted_mean(
    cores: Mapping[str, Mapping[str, Any]],
    *,
    priors: Mapping[str, Any] | None = None,
) -> float:
    """Prior- and precision-weighted mean of the supplied branch cores."""

    return _weighted_precision(cores, priors=priors)[0]


def _herat_core_fusion(
    parts: Mapping[str, BranchPrediction],
    *,
    usdt_overlap_detected: bool,
    realized_usdt_bps: float,
    priors: Mapping[str, Any],
) -> dict[str, Any]:
    """Gate 2 + Gate 3: anti-double-counting and conditional conflict fusion."""

    cores: dict[str, dict[str, Any]] = {}
    for name, branch in parts.items():
        if branch is None or not branch.available or branch.p50_bps is None:
            continue
        sigma = _sigma_from_band(
            _f(branch.p10_bps), _f(branch.p50_bps), _f(branch.p90_bps)
        )
        meta = dict(branch.meta or {})
        widen = max(_f(meta.get("band_widen"), 1.0), 1.0)
        cores[str(name)] = {
            "p50": float(branch.p50_bps),
            "sigma": max(sigma / widen, 1.0),
            "conf": _f(branch.confidence, 0.40),
            "meta": meta,
        }
    if not cores:
        return {"available": False, "mode": "UNAVAILABLE", "conflict_score": 0.0}
    if len(cores) == 1:
        name, core = next(iter(cores.items()))
        return {
            "available": True,
            "mode": "SINGLE_BRANCH_FALLBACK",
            "p50": float(core["p50"]),
            "sigma": float(core["sigma"]),
            "confidence": _clip(float(core["conf"]), 0.0, 0.90),
            "conflict_score": 0.0,
            "used_part": name,
        }

    conflict_mult = _f(priors.get("conflict_band_mult"), 1.25)
    boost = _f(priors.get("alignment_conf_boost"), 0.10)
    live = {k: v for k, v in cores.items() if abs(float(v["p50"])) >= 4.0}
    conflict = 0.0
    if len(live) >= 2:
        values = [float(v["p50"]) for v in live.values()]
        denom = sum(abs(value) for value in values)
        if denom > 0.0:
            conflict = _clip(1.0 - abs(sum(values)) / denom, 0.0, 1.0)

    # ---- Gate 2: shared USDT anti-double-counting -------------------------
    if (
        "pattern_usdt" in cores
        and "news" in cores
        and usdt_overlap_detected
    ):
        pat = cores["pattern_usdt"]
        news = cores["news"]
        base = max(abs(float(pat["p50"])), abs(float(news["p50"])))
        hair = _f(priors.get("overlap_haircut"), 0.50)
        sign = 1.0 if float(pat["p50"]) >= 0.0 else -1.0
        cat_tape_bps = _f((news.get("meta") or {}).get("newest_catalyst_tape_bps"))
        effective_realized = max(
            abs(float(realized_usdt_bps))
            if float(realized_usdt_bps) * sign > 0.0
            else 0.0,
            abs(cat_tape_bps) if cat_tape_bps * sign > 0.0 else 0.0,
        )
        consumed = _clip(effective_realized / max(base, 15.0), 0.0, 1.0)
        remaining = _clip(1.0 - hair * consumed, 0.35, 0.90)
        pair_p50 = sign * base * remaining
        pair_sigma = max(float(pat["sigma"]), float(news["sigma"]))
        pair_conf = min(float(pat["conf"]), float(news["conf"]))
        fusion: dict[str, Any] = {
            "available": True,
            "mode": "FUSED_SHARED_USDT_TRIMMED",
            "base_move_bps": round(float(base), 3),
            "consumed_fraction": round(float(consumed), 4),
            "remaining_move_factor": round(float(remaining), 4),
            "effective_realized_usdt_bps": round(sign * effective_realized, 3),
        }
        if "ta" in cores:
            ta = cores["ta"]
            var_ta = max(float(ta["sigma"]) ** 2, 64.0)
            var_pair = max(pair_sigma**2, 64.0)
            weight_ta = (1.0 / var_ta) / ((1.0 / var_ta) + (1.0 / var_pair))
            fusion["p50"] = weight_ta * float(ta["p50"]) + (1.0 - weight_ta) * pair_p50
            fusion["sigma"] = max(float(ta["sigma"]), pair_sigma)
            fusion["confidence"] = _clip(
                weight_ta * float(ta["conf"]) + (1.0 - weight_ta) * pair_conf,
                0.0,
                0.95,
            )
            fusion["ta_weight"] = round(float(weight_ta), 4)
        else:
            fusion["p50"] = pair_p50
            fusion["sigma"] = pair_sigma
            fusion["confidence"] = _clip(pair_conf, 0.0, 0.95)
        fusion["conflict_score"] = round(float(conflict), 4)
        return fusion
    # ---- Gate 3: conditional conflict discipline --------------------------
    news_core = cores.get("news")
    if news_core is not None:
        nmeta = dict(news_core["meta"])
        ladder = str(nmeta.get("dominant_ladder") or "NONE")
        status_counts = dict(nmeta.get("event_status_counts") or {})
        tape_confirmed = int(_f(nmeta.get("tape_confirmed_count")))
        priced_in = int(_f(nmeta.get("priced_in_filtered_count")))
        occurred = int(_f(status_counts.get("OCCURRED"))) > 0
        denied = (
            int(_f(status_counts.get("DENIED")))
            + int(_f(status_counts.get("CANCELLED")))
        ) > 0
        denied_only = denied and not occurred and tape_confirmed == 0
        news_p50 = float(news_core["p50"])
        others = {k: v for k, v in cores.items() if k != "news"}
        opposing = {
            k: v
            for k, v in others.items()
            if abs(float(v["p50"])) >= 4.0 and float(v["p50"]) * news_p50 < 0.0
        }
        if (
            opposing
            and abs(news_p50) >= 4.0
            and ladder in ("L3_POLICY_ACTION", "L4_KINETIC_CLOSURE")
            and occurred
            and tape_confirmed > 0
        ):
            weighted_others = _weighted_mean(others, priors=priors)
            return {
                "available": True,
                "mode": "FUSED_SHOCK_OVERRIDE",
                "p50": 0.70 * news_p50 + 0.30 * weighted_others,
                "sigma": max(float(v["sigma"]) for v in cores.values())
                * conflict_mult,
                "confidence": _clip(
                    max(float(v["conf"]) for v in cores.values()) * 0.95, 0.0, 0.95
                ),
                "conflict_score": round(float(conflict), 4),
                "news_weight": 0.70,
            }
        if opposing and (
            ladder == "L1_RHETORIC"
            or denied_only
            or (priced_in > 0 and tape_confirmed == 0)
        ):
            weighted_others = _weighted_mean(others, priors=priors)
            return {
                "available": True,
                "mode": "FUSED_NOISE_FILTERED",
                "p50": 0.90 * weighted_others + 0.10 * news_p50,
                "sigma": max(
                    max(float(v["sigma"]) for v in others.values()),
                    0.5 * float(news_core["sigma"]),
                ),
                "confidence": _clip(
                    max(float(v["conf"]) for v in others.values()) * 0.95, 0.0, 0.95
                ),
                "conflict_score": round(float(conflict), 4),
                "news_weight": 0.10,
            }

    if conflict >= 0.45 and len(live) >= 2:
        return {
            "available": True,
            "mode": "FUSED_CONFLICT_SHRUNK",
            "p50": 0.60 * _weighted_mean(cores, priors=priors),
            "sigma": max(float(v["sigma"]) for v in cores.values()) * conflict_mult,
            "confidence": _clip(
                min(float(v["conf"]) for v in cores.values()) * 0.90, 0.0, 0.90
            ),
            "conflict_score": round(float(conflict), 4),
        }

    active = {k: v for k, v in cores.items() if abs(float(v["p50"])) >= 2.0}
    aligned = False
    if len(active) >= 2:
        signs = {1 if float(v["p50"]) > 0.0 else -1 for v in active.values()}
        aligned = len(signs) == 1
    if aligned:
        mean_val, inv_total = _weighted_precision(active, priors=priors)
        min_sigma = min(float(v["sigma"]) for v in active.values())
        precision_sigma = math.sqrt(1.0 / max(inv_total, 1e-9))
        return {
            "available": True,
            "mode": (
                "FUSED_3WAY_ALIGNED" if len(active) >= 3 else "FUSED_2WAY_ALIGNED"
            ),
            "p50": mean_val,
            "sigma": max(precision_sigma, 0.65 * min_sigma),
            "confidence": _clip(
                max(float(v["conf"]) for v in active.values()) + boost, 0.0, 0.90
            ),
            "conflict_score": round(float(conflict), 4),
        }

    # Quiet / neutral branches: keep quiet ``ta`` inside the weighted mean so
    # auxiliary branches cannot hijack 100% of the verdict, and preserve sharp sigma.
    pool = active or cores
    return {
        "available": True,
        "mode": "FUSED_3WAY_ALIGNED" if len(cores) >= 3 else "FUSED_2WAY_ALIGNED",
        "p50": _weighted_mean(cores, priors=priors),
        "sigma": max(float(v["sigma"]) for v in pool.values()),
        "confidence": _clip(max(float(v["conf"]) for v in cores.values()), 0.0, 0.90),
        "conflict_score": round(float(conflict), 4),
    }
def _herat_decision_gate(
    probs: Sequence[float],
    *,
    mode: str,
    conflict: float,
    p50: float,
    sigma: float,
    shield: Mapping[str, Any],
    priors: Mapping[str, Any],
) -> tuple[str, str, str]:
    """Gate 5: ``(decision_state, abstain_reason, herat_decision_regime)``."""

    if mode == "CLOSED_ZERO":
        return ("ABSTAIN", "HERAT_CLOSED_FULL_HORIZON", "HERAT_STALE_OR_CLOSED")
    if mode == "BAZAAR_CLOSURE_ABSTAIN":
        return ("ABSTAIN", "BAZAAR_CLOSURE_ALERT", "HERAT_STALE_OR_CLOSED")
    if mode == "SHIELD_ABSTAIN":
        reason = str(shield.get("abstain_reason") or "PRE_EVENT_VOLATILITY_SHIELD")
        return ("ABSTAIN", reason, "HERAT_ABSTAIN")
    if mode == "REOPEN_GAP_GUARD":
        z_threshold = _f(priors.get("reopen_call_z_threshold"), 1.0)
        if abs(float(p50)) < z_threshold * max(float(sigma), 1e-9):
            return (
                "ABSTAIN",
                "HERAT_REOPENS_MID_HORIZON_GAP_RISK",
                "HERAT_ABSTAIN",
            )
        return (
            "CALL_UP" if float(p50) > 0.0 else "CALL_DOWN",
            "",
            "HERAT_DIRECTIONAL_CALL",
        )
    normalised = normalize_probabilities([float(value) for value in probs])
    if len(normalised) != 3:
        return ("ABSTAIN", "NO_PROBABILITY_MASS", "HERAT_ABSTAIN")
    up, rng, down = (float(value) for value in normalised)
    call_threshold = _f(priors.get("call_prob_threshold"), 0.45)
    flat_threshold = _f(priors.get("flat_conviction_prob_threshold"), 0.52)
    flat_max_conflict = _f(priors.get("flat_max_conflict_score"), 0.35)
    if up >= call_threshold and up >= max(rng, down) and conflict < 0.65:
        return ("CALL_UP", "", "HERAT_DIRECTIONAL_CALL")
    if down >= call_threshold and down >= max(rng, up) and conflict < 0.65:
        return ("CALL_DOWN", "", "HERAT_DIRECTIONAL_CALL")
    if rng >= flat_threshold and conflict <= flat_max_conflict:
        return ("CALL_RANGE", "", "HERAT_FLAT_CONVICTION")
    reason = (
        "HIGH_INTER_BRANCH_CONFLICT"
        if conflict > flat_max_conflict
        else "LOW_CONVICTION"
    )
    return ("ABSTAIN", reason, "HERAT_ABSTAIN")


def _closed_market_branch(branch: BranchPrediction) -> BranchPrediction:
    """Mark a part branch as ``HERAT_CLOSED_FULL_HORIZON`` (band kept if live)."""

    if not branch.available:
        return _unavailable(
            branch.branch_id,
            branch.horizon,
            "HERAT_CLOSED_FULL_HORIZON",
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
        abstain_reason="HERAT_CLOSED_FULL_HORIZON",
        meta=dict(branch.meta),
    )
def _fuse_herat_subset(
    parts: Sequence[tuple[str, BranchPrediction]],
    *,
    branch_id: str,
    horizon: str,
    origin_bar_epoch: int,
    target_epoch: int,
    herat_market_state: str,
    active_fraction: float,
    shield: Mapping[str, Any],
    bazaar_closure_alert: bool,
    usdt_overlap_detected: bool,
    realized_usdt_bps: float,
    usdt_overnight_gap_bps: float,
    ohlcv_db_path: Path | str | None,
    priors: Mapping[str, Any],
) -> tuple[BranchPrediction, dict[str, Any]]:
    """Market clock -> shared-USDT trim -> conflict -> calibration -> decision."""

    key = str(horizon)
    deadband = _deadband_for(key)
    part_map: dict[str, BranchPrediction] = {
        str(name): branch for name, branch in parts if branch is not None
    }
    shield_mode = str(shield.get("shield_mode") or "CLEAR")
    spans_red = bool(shield.get("spans_red_event"))
    news_branch = part_map.get("news")
    news_meta = dict(news_branch.meta or {}) if news_branch is not None else {}

    if herat_market_state == "CLOSED_FULL_HORIZON":
        fused = _branch(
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
            abstain_reason="HERAT_CLOSED_FULL_HORIZON",
            meta={
                "fusion_mode": "CLOSED_ZERO",
                "branch_subset": sorted(part_map),
                "herat_market_state": herat_market_state,
                "active_horizon_fraction": float(active_fraction),
                "herat_decision_regime": "HERAT_STALE_OR_CLOSED",
                "deadband_bps": deadband,
                "bazaar_closure_alert": bool(bazaar_closure_alert),
                "shield_mode": shield_mode,
            },
        )
        return fused, {
            "status": "MARKET_CLOSED",
            "fusion_mode": "CLOSED_ZERO",
            "herat_decision_regime": "HERAT_STALE_OR_CLOSED",
            "conflict_score": 0.0,
            "remaining_move_factor": 1.0,
            "closed": True,
        }

    if herat_market_state == "REOPENS_MID_HORIZON":
        reopen_fallback = _prior_map(priors, "reopen_fallback_sigma_bps").get(key)
        reopen_sigma, n_gaps = load_empirical_herat_reopen_sigma_bps(
            ohlcv_db_path,
            origin_bar_epoch=int(origin_bar_epoch),
            horizon=key,
            fallback_sigma_bps=reopen_fallback,
        )
        news_bias = (
            _f(part_map["news"].p50_bps)
            if "news" in part_map and part_map["news"].available
            else 0.0
        )
        gap_bias = (
            _f(usdt_overnight_gap_bps) if "pattern_usdt" in part_map else 0.0
        )
        bias = gap_bias if abs(gap_bias) > 0.0 else news_bias
        sigma = max(reopen_sigma, abs(gap_bias) * 0.65, _REOPEN_SIGMA_HARD_FLOOR_BPS)
        center = _clip(0.65 * bias, -0.5 * sigma, 0.5 * sigma)
        fusion: dict[str, Any] = {
            "available": True,
            "mode": "REOPEN_GAP_GUARD",
            "p50": float(center),
            "sigma": float(sigma),
            "confidence": _clip(
                max(
                    [
                        _f(branch.confidence, 0.40)
                        for branch in part_map.values()
                        if branch.available
                    ]
                    or [0.40]
                )
                * 0.75,
                0.0,
                0.75,
            ),
            "conflict_score": 0.0,
            "reopen_sigma_bps": round(float(sigma), 3),
            "reopen_gaps": int(n_gaps),
            "reopen_bias_bps": round(float(bias), 3),
        }
    else:
        fusion = _herat_core_fusion(
            part_map,
            usdt_overlap_detected=usdt_overlap_detected,
            realized_usdt_bps=realized_usdt_bps,
            priors=priors,
        )

    if not fusion.get("available"):
        extras: dict[str, Any] = {
            "status": "DEGRADED",
            "fusion_mode": "UNAVAILABLE",
            "herat_decision_regime": "HERAT_ABSTAIN",
            "conflict_score": 0.0,
            "remaining_move_factor": 1.0,
        }
        return (
            _unavailable(
                branch_id,
                key,
                "HERAT_DESK_UNAVAILABLE",
                meta={
                    "fusion_mode": "UNAVAILABLE",
                    "branch_subset": sorted(part_map),
                    "herat_market_state": herat_market_state,
                },
            ),
            extras,
        )
    p50 = _f(fusion.get("p50"))
    sigma = max(_f(fusion.get("sigma")), 1.0)
    mode = str(fusion.get("mode") or "FUSED_2WAY_ALIGNED")
    confidence = _clip(_f(fusion.get("confidence"), 0.45), 0.0, 0.95)
    conflict = _clip(_f(fusion.get("conflict_score")), 0.0, 1.0)
    remaining = _clip(_f(fusion.get("remaining_move_factor"), 1.0), 0.0, 1.0)

    # ---- Gate 4: magnitude calibration + shield + closure + closing ------
    # Keep leave-news-out ablations pure: bazaar closure comes from iran_news_pod.
    effective_bazaar_alert = bool(bazaar_closure_alert and "news" in part_map)
    shrink = 1.0
    if mode != "REOPEN_GAP_GUARD":
        shrink = _prior_map(priors, "fused_shrinkage").get(key, 1.0)
        p50 *= shrink
    gate4_widen = 1.0
    if bool(shield.get("enforce_abstain")):
        gate4_widen = max(gate4_widen, _f(priors.get("shield_widen_active"), 1.35))
        mode = "SHIELD_ABSTAIN"
    elif spans_red and mode != "REOPEN_GAP_GUARD":
        gate4_widen = max(gate4_widen, _f(priors.get("shield_widen_span"), 1.25))
    if effective_bazaar_alert:
        gate4_widen = max(
            gate4_widen, _f(priors.get("bazaar_closure_band_mult"), 1.35)
        )
        mode = "BAZAAR_CLOSURE_ABSTAIN"
    sigma *= gate4_widen
    if herat_market_state == "CLOSES_MID_HORIZON":
        fraction = _clip(active_fraction, 0.0, 1.0)
        p50 *= fraction
        sigma *= math.sqrt(max(fraction, 0.10))

    effective_realized_usdt = _f(
        fusion.get("effective_realized_usdt_bps"), realized_usdt_bps
    )
    band = _band_from_center(p50, sigma)
    probs = gaussian_event_probs(band[0], band[1], band[2], deadband)
    decision, reason, regime = _herat_decision_gate(
        probs,
        mode=mode,
        conflict=conflict,
        p50=band[1],
        sigma=sigma,
        shield=shield,
        priors=priors,
    )
    meta: dict[str, Any] = {
        "fusion_mode": mode,
        "branch_subset": sorted(part_map),
        "herat_market_state": herat_market_state,
        "active_horizon_fraction": round(float(active_fraction), 4),
        "herat_decision_regime": regime,
        "conflict_score": round(float(conflict), 4),
        "deadband_bps": deadband,
        "fused_shrinkage": round(float(shrink), 4),
        "shield_mode": shield_mode,
        "spans_red_event": spans_red,
        "bazaar_closure_alert": bool(effective_bazaar_alert),
        "usdt_overlap_detected": bool(usdt_overlap_detected),
        "already_realized_usdt_bps": round(_f(effective_realized_usdt), 3),
        "remaining_move_factor": round(float(remaining), 4),
        "dominant_ladder": str(news_meta.get("dominant_ladder") or "NONE"),
        "effective_score": _f(news_meta.get("herat_effective_score")),
    }
    for name, branch in part_map.items():
        meta[f"{name}_p50_bps"] = (
            None if branch.p50_bps is None else round(_f(branch.p50_bps), 3)
        )
    for extra_key in (
        "ta_weight",
        "base_move_bps",
        "consumed_fraction",
        "reopen_sigma_bps",
        "reopen_gaps",
        "reopen_bias_bps",
        "news_weight",
        "used_part",
    ):
        if extra_key in fusion:
            meta[extra_key] = fusion[extra_key]

    fused = _branch(
        branch_id,
        key,
        available=True,
        p10=band[0],
        p50=band[1],
        p90=band[2],
        prob_up=probs[0],
        prob_range=probs[1],
        prob_down=probs[2],
        confidence=confidence,
        decision_state=decision,
        abstain_reason=reason,
        meta=meta,
    )
    return fused, {
        "status": "OK",
        "fusion_mode": mode,
        "herat_decision_regime": regime,
        "conflict_score": round(float(conflict), 4),
        "remaining_move_factor": round(float(remaining), 4),
        "closed": False,
    }
# ---------------------------------------------------------------------------
# High-level entry points
# ---------------------------------------------------------------------------


def synthesize_herat_desk(
    signals: Any,
    *,
    tick_epoch: int,
    clocks: Mapping[str, Any] | None = None,
    ohlcv_db_path: Path | str | None = None,
    ta_snapshot_path: Path | str | None = None,
    macro_calendar_db_path: Path | str | None = None,
    xau_synthesis: Any = None,
    priors: Mapping[str, Any] | None = None,
) -> HeratDeskSynthesis:
    """Fuse the 3 orthogonal parts into all 7 canonical Herat branches per horizon.

    ``signals`` (``PodSignal`` sequence or ``(pod, horizon) -> signal`` mapping)
    and the supplied clocks are treated as strictly read-only.
    """

    tick = int(tick_epoch)
    resolved_priors = resolve_desk_herat_priors(priors)
    resolved_clocks = normalise_canonical_clocks(
        clocks, tick_epoch=tick, ohlcv_db_path=ohlcv_db_path
    )
    shield_context = load_herat_shield_context(
        macro_calendar_db_path, tick_epoch=tick, clocks=resolved_clocks
    )
    index = _index_signals(signals)
    ta_snapshot = load_ta_snapshot(ta_snapshot_path)

    tail_cache: dict[int, list[dict[str, float]]] = {}
    spreads_cache: dict[int, dict[str, Any]] = {}
    move_cache: dict[int, float] = {}
    today_max_age = _f(resolved_priors.get("today_max_age_sec"), 7_200.0)

    verdicts: dict[str, HeratHorizonVerdict] = {}
    for horizon in POD_HORIZONS:
        clock = resolved_clocks.get(horizon)
        if clock is None:
            continue
        origin = int(clock.origin_bar_epoch)
        target = int(clock.target_epoch)
        herat_state = str(clock.herat_state or "").upper()
        if herat_state not in HERAT_MARKET_STATES:
            herat_state = classify_horizon_market_state(origin, target, "HERAT")
        active_fraction = compute_herat_open_fraction(origin, target)
        shield = _horizon_shield(shield_context, horizon)

        if origin not in tail_cache:
            tail_cache[origin] = load_herat_ohlcv_tail(
                ohlcv_db_path, origin_bar_epoch=origin
            )
        if origin not in spreads_cache:
            spreads_cache[origin] = load_herat_orderflow_spreads_from_db(
                ohlcv_db_path,
                origin_bar_epoch=origin,
                today_max_age_sec=int(today_max_age),
                carry_baseline_min_pairs=int(
                    _f(resolved_priors.get("carry_baseline_min_pairs"), 48)
                ),
            )
        if origin not in move_cache:
            move_cache[origin] = load_recent_series_move_bps(
                ohlcv_db_path,
                series_code=USDT_SERIES,
                origin_bar_epoch=origin,
                lookback_sec=900,
            )
        ohlcv_tail = tail_cache[origin]
        db_spreads = spreads_cache[origin]
        recent_usdt_move = move_cache[origin]

        ta_branch = _build_herat_pure_ta_branch(
            index,
            horizon=horizon,
            tick_epoch=tick,
            ta_snapshot=ta_snapshot,
            ohlcv_tail=ohlcv_tail,
            priors=resolved_priors,
        )
        pattern_branch = _build_herat_pattern_usdt_branch(
            index,
            horizon=horizon,
            tick_epoch=tick,
            db_spreads=db_spreads,
            ohlcv_tail=ohlcv_tail,
            priors=resolved_priors,
        )
        news_branch = _build_herat_news_branch(
            index,
            horizon=horizon,
            tick_epoch=tick,
            shield=shield,
            priors=resolved_priors,
        )
        if herat_state == "CLOSED_FULL_HORIZON":
            ta_branch = _closed_market_branch(ta_branch)
            pattern_branch = _closed_market_branch(pattern_branch)
            news_branch = _closed_market_branch(news_branch)

        shared_drivers = _detect_shared_drivers(
            horizon=horizon,
            tick_epoch=tick,
            index=index,
            pattern_branch=pattern_branch,
            news_branch=news_branch,
            recent_usdt_move_bps=recent_usdt_move,
            xau_synthesis=xau_synthesis,
            priors=resolved_priors,
        )
        usdt_overlap = "USDT_IMPULSE" in shared_drivers
        news_meta = dict(news_branch.meta or {})
        pattern_meta = dict(pattern_branch.meta or {})
        bazaar_alert = bool(news_meta.get("bazaar_closure_alert"))
        usdt_overnight_gap = _f(pattern_meta.get("usdt_overnight_gap_bps"))

        fuse_kwargs: dict[str, Any] = {
            "horizon": horizon,
            "origin_bar_epoch": origin,
            "target_epoch": target,
            "herat_market_state": herat_state,
            "active_fraction": active_fraction,
            "shield": shield,
            "bazaar_closure_alert": bazaar_alert,
            "usdt_overlap_detected": usdt_overlap,
            "realized_usdt_bps": recent_usdt_move,
            "usdt_overnight_gap_bps": usdt_overnight_gap,
            "ohlcv_db_path": ohlcv_db_path,
            "priors": resolved_priors,
        }
        fused_branch, extras = _fuse_herat_subset(
            [("ta", ta_branch), ("pattern_usdt", pattern_branch), ("news", news_branch)],
            branch_id="herat_desk_fused",
            **fuse_kwargs,
        )
        minus_ta_branch, _ = _fuse_herat_subset(
            [("pattern_usdt", pattern_branch), ("news", news_branch)],
            branch_id="herat_minus_ta",
            **fuse_kwargs,
        )
        minus_pattern_branch, _ = _fuse_herat_subset(
            [("ta", ta_branch), ("news", news_branch)],
            branch_id="herat_minus_pattern",
            **fuse_kwargs,
        )
        minus_news_branch, _ = _fuse_herat_subset(
            [("ta", ta_branch), ("pattern_usdt", pattern_branch)],
            branch_id="herat_minus_news",
            **fuse_kwargs,
        )
        meta: dict[str, Any] = {
            "priors_experimental": True,
            "recent_usdt_move_bps": round(float(recent_usdt_move), 3),
            "shield_widen_prior": _f(shield.get("widen_band_prior"), 1.0),
            "blocking_event_ids": [
                str(item.get("event_id") or "")
                for item in (shield.get("blocking_events") or [])
                if isinstance(item, Mapping)
            ],
            "branch_p50_bps": {
                "ta": None
                if ta_branch.p50_bps is None
                else round(_f(ta_branch.p50_bps), 3),
                "pattern_usdt": None
                if pattern_branch.p50_bps is None
                else round(_f(pattern_branch.p50_bps), 3),
                "news": None
                if news_branch.p50_bps is None
                else round(_f(news_branch.p50_bps), 3),
            },
            "ta_source_kind": str((ta_branch.meta or {}).get("source_kind") or ""),
            "pattern_source_kind": str(
                (pattern_branch.meta or {}).get("source_kind") or ""
            ),
        }
        verdicts[horizon] = HeratHorizonVerdict(
            tick_epoch=tick,
            horizon=horizon,
            origin_bar_epoch=origin,
            target_epoch=target,
            herat_market_state=herat_state,
            crosses_overnight=bool(clock.crosses_overnight),
            active_horizon_fraction=round(float(active_fraction), 4),
            status=str(extras.get("status") or "OK"),
            fusion_mode=str(extras.get("fusion_mode") or "UNAVAILABLE"),
            herat_decision_regime=str(
                extras.get("herat_decision_regime") or "HERAT_ABSTAIN"
            ),
            ta_branch=ta_branch,
            pattern_usdt_branch=pattern_branch,
            news_branch=news_branch,
            minus_ta_branch=minus_ta_branch,
            minus_pattern_branch=minus_pattern_branch,
            minus_news_branch=minus_news_branch,
            fused_branch=fused_branch,
            shared_drivers=list(shared_drivers),
            usdt_overlap_detected=bool(usdt_overlap),
            already_realized_usdt_bps=round(
                _f(
                    (fused_branch.meta or {}).get("already_realized_usdt_bps"),
                    recent_usdt_move,
                ),
                3,
            ),
            remaining_move_factor=_f(extras.get("remaining_move_factor"), 1.0),
            conflict_score=_clip(_f(extras.get("conflict_score")), 0.0, 1.0),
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

    return HeratDeskSynthesis(
        schema_version=DESK_HERAT_SCHEMA_VERSION,
        tick_epoch=tick,
        generated_utc=_utc_iso(tick) or _utc_iso(time.time()),
        horizons=verdicts,
        active_event_cluster_key=shield_context.get("active_event_cluster_key"),
        experimental_priors=resolved_priors,
    )


def run_herat_desk_cycle(
    signals: Any,
    *,
    tick_epoch: int,
    clocks: Mapping[str, Any] | None = None,
    ohlcv_db_path: Path | str = DEFAULT_OHLCV_DB,
    ta_snapshot_path: Path | str = DEFAULT_TA_SHADOW_SNAPSHOT,
    macro_calendar_db_path: Path | str = DEFAULT_MACRO_CALENDAR_DB,
    xau_synthesis: Any = None,
    latest_json_path: Path | str = DEFAULT_DESK_HERAT_LATEST_JSON,
    priors: Mapping[str, Any] | None = None,
) -> tuple[HeratDeskSynthesis, list[BranchPrediction]]:
    """Synthesise all 3 horizons, atomically publish, and return the 21 branches.

    The returned branch list is ready for
    ``run_eval_ledger_cycle(..., extra_branches=...)`` so ``v3_eval_ledger``
    logs every canonical Herat branch on the exact shared canonical clock.
    """

    synthesis = synthesize_herat_desk(
        signals,
        tick_epoch=tick_epoch,
        clocks=clocks,
        ohlcv_db_path=ohlcv_db_path,
        ta_snapshot_path=ta_snapshot_path,
        macro_calendar_db_path=macro_calendar_db_path,
        xau_synthesis=xau_synthesis,
        priors=priors,
    )
    try:
        _write_json_atomic(latest_json_path, synthesis.to_dict())
    except OSError:
        pass
    return synthesis, synthesis.all_branch_predictions()
