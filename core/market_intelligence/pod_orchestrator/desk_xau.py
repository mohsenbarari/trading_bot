"""V3.2 Phase 1 - XAU Global Desk (pure-stdlib conditional fusion desk).

The desk fuses exactly two independent research parts into one probabilistic
``XAUUSD`` verdict per horizon:

1. :func:`_build_xau_pure_ta_branch` - ``xau_pure_ta`` reads the technical
   engine (``structure_global_pure_ta`` preferred, ``structure_global_pod``'s
   ``pure_ta_*`` evidence as the fallback) and never trusts an expired signal.
2. :func:`_build_xau_news_macro_branch` - ``xau_news_only`` reads **both**
   ``global_macro_news_pod`` (Phase 0A.1 five-stage real-time score) **and**
   ``xau_cloud_news_pod`` (90m macro strategist + Second-Opinion Auditor).
   It never uses ``if/elif`` on the two sources, which permanently removes the
   ``pods.py`` breaking-news blind spot inside the desk.

:func:`_fuse_xau_branches` then applies the desk discipline:

* the exact 3-state global XAU market clock (``OPEN``,
  ``CLOSED_FULL_HORIZON``, ``REOPENS_MID_HORIZON`` / ``CLOSES_MID_HORIZON``)
  gates every number **before** any fusion happens;
* anti-double-counting / remaining-move trimming when the tape already paid
  the news impulse (no 1.3x-1.5x stacking on top of TA + news);
* conditional conflict rules (shock override vs. noise-filtered TA dominance);
* the Phase 0B pre-event volatility shield (channel ``XAU`` only, so an Iran
  domestic gold-coin auction can never block the global desk).

Everything is pure stdlib: ``bisect``/``dataclasses``/``datetime``/``json``/
``math``/``os``/``pathlib``/``sqlite3``/``statistics``/``time``/``typing`` plus
the pure-stdlib local modules ``contracts``, ``eval_ledger`` and
``macro_calendar_engine``. No numpy/pandas/scipy/lightgbm/requests/httpx/``bus``.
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
    DEFAULT_MACRO_CALENDAR_LATEST_JSON,
    MacroCalendarStore,
    evaluate_horizon_event_shields,
)
from core.market_intelligence.pod_orchestrator.contracts import (
    DEFAULT_OHLCV_DB,
    DEFAULT_POD_OUTPUT_DIR,
    HORIZON_SECONDS,
    POD_HORIZONS,
    epoch_to_utc_iso,
    is_global_xau_market_open,
    normalize_probabilities,
)
from core.market_intelligence.pod_orchestrator.eval_ledger import (
    EVAL_DEADBAND_BPS,
    XAU_SERIES,
    BranchPrediction,
    CanonicalHorizonClock,
    classify_horizon_market_state,
    gaussian_event_probs,
    log_return_bps,
    resolve_canonical_clocks,
    simple_to_log_bps,
)

DESK_XAU_SCHEMA_VERSION = "v3_desk_xau_v1"
DEFAULT_DESK_XAU_LATEST_JSON = DEFAULT_POD_OUTPUT_DIR / "desk_xau_latest.json"

#: The three parallel branches the desk logs on the shared canonical clock.
XAU_DESK_BRANCH_IDS: tuple[str, ...] = (
    "xau_pure_ta",
    "xau_news_only",
    "xau_desk_fused",
)

#: Global XAU clock states emitted per horizon.
XAU_MARKET_STATES: tuple[str, ...] = (
    "OPEN",
    "CLOSED_FULL_HORIZON",
    "REOPENS_MID_HORIZON",
    "CLOSES_MID_HORIZON",
)

_Z80 = 1.2816
_SIGMA_DIVISOR = 2.563103131
_MARKET_CLOCK_SAMPLE_SEC = 300
_WEEKEND_GAP_MIN_SEC = 24 * 3600
_REOPEN_MAX_POST_SEC = 14_400
_REOPEN_MIN_GAPS = 4
_BAR_SHIFT_5M_SEC = 300
_MACRO_CALENDAR_FRESHNESS_SEC = 7_200
_OUTLIER_CLIP_BPS = 800.0

#: Explicit, configurable experimental priors. Every multiplier is tagged
#: ``experimental_prior=True`` so ``eval_ledger.py`` ablations can calibrate or
#: replace it without touching code.
XAU_DESK_DEFAULT_PRIORS: dict[str, Any] = {
    "rt_news_bps_scale": {"30m": 22.0, "60m": 32.0, "240m": 48.0},
    "rt_news_cap_bps": {"30m": 18.0, "60m": 28.0, "240m": 42.0},
    "reopen_fallback_sigma_bps": {"30m": 34.0, "60m": 42.0, "240m": 58.0},
    "overlap_haircut": 0.50,
    "overlap_window_min": 20.0,
    "overlap_min_tape_bps": 10.0,
    "conflict_band_mult": 1.25,
    "alignment_conf_boost": 0.10,
    "second_opinion_damp": {"AGREE": 1.0, "PARTIAL": 0.90, "CONFLICT": 0.75},
    "call_prob_threshold": 0.45,
    "reopen_call_z_threshold": 1.0,
    "shield_widen_span": 1.25,
    "shield_widen_active": 1.35,
    "experimental_prior": True,
}

#: Base half-band (bps) used when a news part has no explicit band.
_NEWS_BASE_HALF_BAND_BPS: dict[str, float] = {"30m": 20.0, "60m": 30.0, "240m": 45.0}
#: Minimum TA half-band (bps) so a degenerate p10==p90 never yields zero variance.
_TA_MIN_HALF_BAND_BPS: dict[str, float] = {"30m": 8.0, "60m": 12.0, "240m": 20.0}
#: Reopen sigma floors (bps): the Sunday gap is never allowed to zero variance.
_REOPEN_SIGMA_FLOOR_BPS = 25.0
_REOPEN_SIGMA_HARD_FLOOR_BPS = 15.0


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


def resolve_desk_xau_priors(
    priors: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Merge caller overrides on top of :data:`XAU_DESK_DEFAULT_PRIORS`."""

    resolved: dict[str, Any] = {}
    for key, value in XAU_DESK_DEFAULT_PRIORS.items():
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


def _decide(
    prob_up: float, prob_range: float, prob_down: float, *, priors: Mapping[str, Any]
) -> tuple[str, str]:
    """``CALL_*`` vs ``ABSTAIN`` by conviction threshold."""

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
    """One XAU desk branch prediction (native asset is always ``XAUUSD``)."""

    return BranchPrediction(
        branch_id=str(branch_id),
        horizon=str(horizon),
        desk_group="XAU",
        native_asset=XAU_SERIES,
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


@dataclass(frozen=True)
class XauHorizonVerdict:
    """One horizon of the XAU desk: 3 parallel branches + desk diagnostics."""

    tick_epoch: int
    horizon: str
    origin_bar_epoch: int
    target_epoch: int
    xau_market_state: str
    active_horizon_fraction: float
    status: str
    fusion_mode: str
    ta_branch: BranchPrediction
    news_branch: BranchPrediction
    fused_branch: BranchPrediction
    overlap_detected: bool = False
    already_realized_bps: float = 0.0
    remaining_move_factor: float = 1.0
    fresh_breaking_since_strategist: bool = False
    second_opinion_verdict: str = "NONE"
    shield_mode: str = "CLEAR"
    spans_red_event: bool = False
    equity_regime_tag: str = ""
    conditional_scenarios: list[dict[str, Any]] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tick_epoch": int(self.tick_epoch),
            "horizon": str(self.horizon),
            "origin_bar_epoch": int(self.origin_bar_epoch),
            "target_epoch": int(self.target_epoch),
            "xau_market_state": str(self.xau_market_state),
            "active_horizon_fraction": float(self.active_horizon_fraction),
            "status": str(self.status),
            "fusion_mode": str(self.fusion_mode),
            "ta_branch": branch_prediction_to_dict(self.ta_branch),
            "news_branch": branch_prediction_to_dict(self.news_branch),
            "fused_branch": branch_prediction_to_dict(self.fused_branch),
            "overlap_detected": bool(self.overlap_detected),
            "already_realized_bps": float(self.already_realized_bps),
            "remaining_move_factor": float(self.remaining_move_factor),
            "fresh_breaking_since_strategist": bool(
                self.fresh_breaking_since_strategist
            ),
            "second_opinion_verdict": str(self.second_opinion_verdict),
            "shield_mode": str(self.shield_mode),
            "spans_red_event": bool(self.spans_red_event),
            "equity_regime_tag": str(self.equity_regime_tag),
            "conditional_scenarios": [
                dict(item) for item in self.conditional_scenarios
            ],
            "meta": dict(self.meta),
        }


@dataclass(frozen=True)
class XauDeskSynthesis:
    """Full 3-horizon XAU desk synthesis (3 parallel branches per horizon)."""

    schema_version: str
    tick_epoch: int
    generated_utc: str
    horizons: dict[str, XauHorizonVerdict]
    equity_regime_tag: str = ""
    active_event_cluster_key: str | None = None
    experimental_priors: dict[str, Any] = field(default_factory=dict)

    def all_branch_predictions(self) -> list[BranchPrediction]:
        """Every ``3 * len(horizons)`` branch prediction for the eval ledger."""

        predictions: list[BranchPrediction] = []
        for horizon in POD_HORIZONS:
            verdict = self.horizons.get(horizon)
            if verdict is None:
                continue
            predictions.extend(
                (verdict.ta_branch, verdict.news_branch, verdict.fused_branch)
            )
        return predictions

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": str(self.schema_version),
            "tick_epoch": int(self.tick_epoch),
            "generated_utc": str(self.generated_utc),
            "equity_regime_tag": str(self.equity_regime_tag),
            "active_event_cluster_key": self.active_event_cluster_key,
            "experimental_priors": dict(self.experimental_priors),
            "horizons": {
                str(horizon): verdict.to_dict()
                for horizon, verdict in self.horizons.items()
            },
            "branch_ids": list(XAU_DESK_BRANCH_IDS),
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
# Global XAU market clock helpers
# ---------------------------------------------------------------------------


def compute_open_fraction(start_epoch: int, end_epoch: int) -> float:
    """Fraction of ``[start_epoch, end_epoch]`` the global XAU market is open.

    Samples :func:`is_global_xau_market_open` every 300s (5m) and always
    includes ``end_epoch``; the result is clamped into ``[0.0, 1.0]``.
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
        flags = [1.0 if is_global_xau_market_open(ts) else 0.0 for ts in samples]
    except (TypeError, ValueError, OSError, OverflowError):
        return 0.0
    if not flags:
        return 0.0
    return _clip(float(sum(flags)) / float(len(flags)), 0.0, 1.0)


def _closed_xau_bars(
    conn: sqlite3.Connection, *, start_epoch: int, end_epoch: int
) -> tuple[list[int], list[float]]:
    """Closed 5m ``XAUUSD`` closes as exact bar-close epochs (causal only)."""

    try:
        rows = conn.execute(
            """
            SELECT bar_epoch, close
            FROM rollup_bars
            WHERE timeframe = '5m' AND series_code = ?
              AND bar_epoch >= ? AND bar_epoch <= ?
            ORDER BY bar_epoch ASC
            """,
            (XAU_SERIES, int(start_epoch) - _BAR_SHIFT_5M_SEC, int(end_epoch)),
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


def load_empirical_xau_reopen_sigma_bps(
    ohlcv_db_path: Path | str | None,
    *,
    origin_bar_epoch: int,
    horizon: str,
    lookback_days: int = 90,
    fallback_sigma_bps: float | None = None,
) -> tuple[float, int]:
    """Strictly causal empirical Sunday-reopen sigma ``(sigma_bps, n_gaps)``.

    Reads closed 5m ``XAUUSD`` bars (``close_epoch <= origin_bar_epoch``),
    detects Friday-close -> Sunday-reopen weekend gaps (``>= 24h`` apart) and
    measures the exact log return from the pre-close to the reopen bar (or the
    bar at ``reopen_epoch + min(horizon_sec, 4h)``). Fewer than four gaps fall
    back to the configurable :data:`XAU_DESK_DEFAULT_PRIORS` sigma.
    """

    key = str(horizon)
    default_fallback = _f(
        (XAU_DESK_DEFAULT_PRIORS["reopen_fallback_sigma_bps"] or {}).get(key), 42.0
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
        epochs, closes = _closed_xau_bars(
            conn,
            start_epoch=origin - max(int(lookback_days), 1) * 86_400,
            end_epoch=origin,
        )
    finally:
        conn.close()
    returns: list[float] = []
    for index in range(len(epochs) - 1):
        gap_sec = epochs[index + 1] - epochs[index]
        if gap_sec < _WEEKEND_GAP_MIN_SEC or gap_sec > 80 * 3_600:
            continue
        pre_wd = datetime.fromtimestamp(epochs[index], tz=timezone.utc).weekday()
        reopen_wd = datetime.fromtimestamp(
            epochs[index + 1], tz=timezone.utc
        ).weekday()
        # Only genuine Friday(/holiday-Thu) close -> Sunday(/Mon) reopen gaps;
        # mid-week feed outages must never masquerade as weekend reopen gaps.
        if pre_wd not in (3, 4) or reopen_wd not in (6, 0):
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


def load_recent_xau_move_bps(
    ohlcv_db_path: Path | str | None,
    *,
    origin_bar_epoch: int,
    lookback_sec: int = 900,
) -> float:
    """Strictly causal closed 5m ``XAUUSD`` move over the last ``lookback_sec``."""

    origin = int(origin_bar_epoch)
    window = max(int(lookback_sec), _BAR_SHIFT_5M_SEC)
    conn = _open_readonly_sqlite(ohlcv_db_path)
    if conn is None:
        return 0.0
    try:
        epochs, closes = _closed_xau_bars(
            conn, start_epoch=origin - window - 3_600, end_epoch=origin
        )
    finally:
        conn.close()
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


# ---------------------------------------------------------------------------
# Canonical clock normalisation + Phase 0B shield context (channel ``XAU``)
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


def _load_equity_regime_tag(
    latest_path: Path | str | None, *, tick_epoch: int
) -> str:
    """Fail-open read of ``equity_regime_tag`` from ``macro_calendar_latest.json``."""

    if latest_path is None:
        return ""
    try:
        payload = json.loads(Path(latest_path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return ""
    if not isinstance(payload, Mapping):
        return ""
    as_of_epoch = int(_f(payload.get("as_of_epoch"), 0) or 0)
    if as_of_epoch <= 0 or int(tick_epoch) - as_of_epoch > _MACRO_CALENDAR_FRESHNESS_SEC:
        return ""
    if as_of_epoch > int(tick_epoch):
        return ""
    equity = payload.get("equity_watch")
    if not isinstance(equity, Mapping):
        return ""
    return str(equity.get("equity_regime_tag") or "")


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


def load_xau_shield_context(
    macro_calendar_db_path: Path | str | None,
    macro_calendar_latest_path: Path | str | None,
    *,
    tick_epoch: int,
    clocks: Mapping[str, CanonicalHorizonClock],
) -> dict[str, Any]:
    """Phase 0B shields for the ``XAU`` channel only (fail-open to ``CLEAR``)."""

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
                events, tick_epoch=tick, horizons=windows, channel="XAU"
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
        "equity_regime_tag": _load_equity_regime_tag(
            macro_calendar_latest_path, tick_epoch=tick
        ),
    }


# ---------------------------------------------------------------------------
# Part 1: xau_pure_ta (technical engine only)
# ---------------------------------------------------------------------------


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


def _build_xau_pure_ta_branch(
    index: Mapping[tuple[str, str], Mapping[str, Any]],
    *,
    horizon: str,
    tick_epoch: int,
    priors: Mapping[str, Any],
) -> BranchPrediction:
    """``xau_pure_ta``: the technical engine, no news influence at all."""

    key = str(horizon)
    deadband = _f((EVAL_DEADBAND_BPS.get(XAU_SERIES) or {}).get(key), 12.0)
    min_half = _TA_MIN_HALF_BAND_BPS.get(key, 12.0)
    for pod_name in ("structure_global_pure_ta", "structure_global_pod"):
        view = index.get((pod_name, key))
        if not _usable(view, tick_epoch):
            continue
        evidence = view.get("evidence") or {}
        if pod_name == "structure_global_pod":
            p50_simple = _opt_float(evidence.get("pure_ta_pred_bps"))
            p10_simple = _opt_float(evidence.get("pure_ta_p10_bps"))
            p90_simple = _opt_float(evidence.get("pure_ta_p90_bps"))
            confidence = _opt_float(evidence.get("pure_ta_confidence"))
            regime = str(evidence.get("xauusd_regime") or view.get("regime") or "")
        else:
            p50_simple = _opt_float(view.get("pred_bps"))
            p10_simple = _opt_float(view.get("p10_bps"))
            p90_simple = _opt_float(view.get("p90_bps"))
            confidence = _opt_float(view.get("confidence"))
            regime = str(view.get("regime") or "")
        if p50_simple is None:
            continue
        p50 = simple_to_log_bps(p50_simple)
        p10 = (
            simple_to_log_bps(p10_simple)
            if p10_simple is not None
            else p50 - min_half
        )
        p90 = (
            simple_to_log_bps(p90_simple)
            if p90_simple is not None
            else p50 + min_half
        )
        band = _ordered_band(p10, p50, p90, min_half=min_half)
        probs = gaussian_event_probs(band[0], band[1], band[2], deadband)
        decision, reason = _decide(*probs, priors=priors)
        return _branch(
            "xau_pure_ta",
            key,
            available=True,
            p10=band[0],
            p50=band[1],
            p90=band[2],
            prob_up=probs[0],
            prob_range=probs[1],
            prob_down=probs[2],
            confidence=_clip(_f(confidence, 0.5), 0.0, 1.0),
            decision_state=decision,
            abstain_reason=reason,
            meta={
                "source_pod": pod_name,
                "source_bar_epoch": int(_f(view.get("source_bar_epoch"), 0)),
                "freshness_sec": int(_f(view.get("freshness_sec"), 0)),
                "deadband_bps": deadband,
                "regime": regime,
                "simple_p50_bps": round(float(p50_simple), 3),
                "desk_part": "TA",
            },
        )
    return _unavailable(
        "xau_pure_ta", key, "SIGNAL_UNAVAILABLE_OR_EXPIRED", meta={"desk_part": "TA"}
    )


# ---------------------------------------------------------------------------
# Part 2: xau_news_only (global macro/news AND 90m strategist, never if/elif)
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


def _second_opinion_verdict(evidence: Mapping[str, Any]) -> str:
    """``AGREE`` / ``PARTIAL`` / ``CONFLICT`` / ``NONE`` from the auditor block."""

    raw = evidence.get("second_opinion")
    if isinstance(raw, Mapping):
        verdict = str(raw.get("agreement_state") or "").upper()
    else:
        verdict = str(raw or "").upper()
    return verdict if verdict in ("AGREE", "PARTIAL", "CONFLICT") else "NONE"


def _build_xau_news_macro_branch(
    index: Mapping[tuple[str, str], Mapping[str, Any]],
    *,
    horizon: str,
    tick_epoch: int,
    shield: Mapping[str, Any],
    priors: Mapping[str, Any],
) -> BranchPrediction:
    """``xau_news_only``: both news sources inspected independently, never elif."""

    key = str(horizon)
    gsig = index.get(("global_macro_news_pod", key))
    csig = index.get(("xau_cloud_news_pod", key))
    g_ok = _usable(gsig, tick_epoch)
    c_ok = _usable(csig, tick_epoch)
    if not (g_ok or c_ok):
        return _unavailable(
            "xau_news_only",
            key,
            "NEWS_SIGNAL_UNAVAILABLE",
            meta={
                "desk_part": "NEWS",
                "global_available": False,
                "cloud_available": False,
            },
        )
    g_ev: Mapping[str, Any] = dict(gsig.get("evidence") or {}) if g_ok else {}
    c_ev: Mapping[str, Any] = dict(csig.get("evidence") or {}) if c_ok else {}

    effective = (
        _f(g_ev.get("xau_effective_score"), _f(g_ev.get("effective_score"), 0.0))
        if g_ok
        else 0.0
    )
    ladder = str(g_ev.get("dominant_ladder") or "NONE") if g_ok else "NONE"
    tape_confirmed = int(_f(g_ev.get("tape_confirmed_count"), 0)) if g_ok else 0
    priced_in = int(_f(g_ev.get("priced_in_filtered_count"), 0)) if g_ok else 0
    event_status_counts = dict(g_ev.get("event_status_counts") or {}) if g_ok else {}
    shock_g = (
        _clip(_f(g_ev.get("shock_band_multiplier"), 1.0), 1.0, 1.35) if g_ok else 1.0
    )
    catalysts = list(g_ev.get("top_catalysts") or []) if g_ok else []
    newest_epoch, newest_age, newest = _newest_catalyst(
        catalysts, tick_epoch=int(tick_epoch)
    )
    breaking_epoch, _breaking_age, _breaking = _newest_catalyst(
        catalysts, tick_epoch=int(tick_epoch), exclude_flat=True
    )
    newest_tape_bps = _f((newest or {}).get("tape_bps"), 0.0)
    newest_tape_status = str((newest or {}).get("tape_status") or "")

    rt_scale = _prior_map(priors, "rt_news_bps_scale").get(key, 32.0)
    rt_cap = _prior_map(priors, "rt_news_cap_bps").get(key, 28.0)
    rt_bps = _clip(effective * rt_scale, -rt_cap, rt_cap) if g_ok else 0.0
    rt_conf = _clip(0.45 + abs(effective) * 0.45, 0.05, 0.95)
    base_half = _NEWS_BASE_HALF_BAND_BPS.get(key, 30.0)
    rt_half = max(base_half * shock_g, 4.0)

    # ---- Phase 0A.1 freshness: does breaking news postdate the strategist? --
    csig_source_epoch = int(_f(csig.get("source_bar_epoch"), 0)) if c_ok else 0
    breaking_active = bool(
        g_ok
        and (
            abs(effective) >= 0.12
            or (
                ladder in ("L3_POLICY_ACTION", "L4_KINETIC_CLOSURE")
                and abs(effective) >= 0.05
                and breaking_epoch > 0
            )
        )
    )
    # Ignore catalysts whose tape was explicitly PRICED_IN_FLAT / REVERSED when
    # deciding whether real-time news should override the 90m strategist.
    fresh_breaking = bool(
        breaking_active
        and (
            (not c_ok and (not catalysts or breaking_epoch > 0))
            or (c_ok and csig_source_epoch <= 0 and (not catalysts or breaking_epoch > 0))
            or (breaking_epoch > 0 and breaking_epoch > csig_source_epoch)
        )
    )

    # ---- cloud strategist component ---------------------------------------
    shock_c = (
        _clip(_f(c_ev.get("shock_band_multiplier"), 1.0), 1.0, 1.35) if c_ok else 1.0
    )
    if c_ok:
        cloud_simple = _f(csig.get("pred_bps"), 0.0)
        cloud_p50 = simple_to_log_bps(cloud_simple)
        cloud_p10_simple = _opt_float(csig.get("p10_bps"))
        cloud_p90_simple = _opt_float(csig.get("p90_bps"))
        if cloud_p10_simple is not None and cloud_p90_simple is not None:
            raw_cloud_half = (
                simple_to_log_bps(cloud_p90_simple)
                - simple_to_log_bps(cloud_p10_simple)
            ) / 2.0
            cloud_half = max(raw_cloud_half, base_half * 0.5 * shock_c)
        else:
            cloud_half = max(base_half * shock_c, 4.0)
        cloud_conf = _clip(_f(csig.get("confidence"), 0.5), 0.0, 1.0)
    else:
        cloud_simple = 0.0
        cloud_p50 = 0.0
        cloud_half = 0.0
        cloud_conf = 0.0
    verdict = _second_opinion_verdict(c_ev) if c_ok else "NONE"

    if g_ok and c_ok:
        if fresh_breaking:
            w_rt = (
                0.85
                if (ladder == "L4_KINETIC_CLOSURE" and tape_confirmed > 0)
                else 0.70
            )
        else:
            w_rt = 0.25
        w_cloud = 1.0 - w_rt
        p50 = w_cloud * cloud_p50 + w_rt * float(rt_bps)
        half = max(cloud_half, rt_half)
        confidence = w_cloud * cloud_conf + w_rt * rt_conf
        source = "BOTH"
    elif g_ok:
        w_rt = 1.0
        p50 = float(rt_bps)
        half = rt_half
        confidence = rt_conf
        source = "GLOBAL_ONLY"
    else:
        w_rt = 0.0
        p50 = cloud_p50
        half = cloud_half
        confidence = cloud_conf
        source = "CLOUD_ONLY"

    meta: dict[str, Any] = {
        "desk_part": "NEWS",
        "news_source": source,
        "global_available": bool(g_ok),
        "cloud_available": bool(c_ok),
        "rt_bps": round(float(rt_bps), 3),
        "rt_half_bps": round(float(rt_half), 3),
        "rt_weight": round(float(w_rt), 4),
        "cloud_pred_bps": round(float(cloud_simple), 3),
        "cloud_half_bps": round(float(cloud_half), 3),
        "cloud_source_bar_epoch": int(csig_source_epoch),
        "effective_score": round(float(effective), 4),
        "dominant_ladder": ladder,
        "tape_confirmed_count": int(tape_confirmed),
        "priced_in_filtered_count": int(priced_in),
        "event_status_counts": event_status_counts,
        "shock_band_multiplier": float(shock_g),
        "fresh_breaking_since_strategist": bool(fresh_breaking),
        "newest_catalyst_epoch": int(newest_epoch),
        "newest_catalyst_age_min": float(newest_age),
        "newest_catalyst_tape_status": newest_tape_status,
        "newest_catalyst_tape_bps": round(float(newest_tape_bps), 3),
        "newest_catalyst_title": str((newest or {}).get("title") or ""),
        "second_opinion_verdict": verdict,
        "weekend_gap_bps": _opt_float(c_ev.get("weekend_gap_bps")),
        "priced_in_verdict": str(c_ev.get("priced_in_verdict") or ""),
    }
    return _finalise_news_branch(
        key,
        center=p50,
        half=half,
        confidence=confidence,
        shield=shield,
        priors=priors,
        verdict=verdict,
        meta=meta,
    )


def _finalise_news_branch(
    horizon: str,
    *,
    center: float,
    half: float,
    confidence: float,
    shield: Mapping[str, Any],
    priors: Mapping[str, Any],
    verdict: str,
    meta: dict[str, Any],
) -> BranchPrediction:
    """Apply the second-opinion / shield band priors and emit the news branch."""

    widen = 1.0
    shield_mode = str(shield.get("shield_mode") or "CLEAR")
    if shield_mode == "ACTIVE_ABSTAIN_SHIELD":
        widen = max(widen, _f(priors.get("shield_widen_active"), 1.35))
    elif shield.get("spans_red_event"):
        widen = max(widen, _f(priors.get("shield_widen_span"), 1.25))
    band_half = max(_f(half, 0.0), 0.0)
    if verdict == "CONFLICT":
        band_half *= 1.15
    damp = _f(dict(priors.get("second_opinion_damp") or {}).get(verdict), 1.0)
    band_half = max(band_half * widen, 2.0)
    base_half = _NEWS_BASE_HALF_BAND_BPS.get(str(horizon), 30.0)
    band = _ordered_band(
        center - band_half, center, center + band_half, min_half=base_half * 0.25
    )
    deadband = _f(
        (EVAL_DEADBAND_BPS.get(XAU_SERIES) or {}).get(str(horizon)), 12.0
    )
    probs = gaussian_event_probs(band[0], band[1], band[2], deadband)
    decision, reason = _decide(*probs, priors=priors)
    if bool(shield.get("enforce_abstain")):
        decision = "ABSTAIN"
        reason = str(shield.get("abstain_reason") or "PRE_EVENT_VOLATILITY_SHIELD")
    enriched = dict(meta)
    enriched["band_widen"] = round(float(widen), 4)
    enriched["shield_mode"] = shield_mode
    enriched["second_opinion_damp"] = round(float(damp), 4)
    return _branch(
        "xau_news_only",
        str(horizon),
        available=True,
        p10=band[0],
        p50=band[1],
        p90=band[2],
        prob_up=probs[0],
        prob_range=probs[1],
        prob_down=probs[2],
        confidence=_clip(_f(confidence, 0.0) * damp, 0.0, 1.0),
        decision_state=decision,
        abstain_reason=reason,
        meta=enriched,
    )


# ---------------------------------------------------------------------------
# Conditional fusion + anti-double-counting (remaining-move discipline)
# ---------------------------------------------------------------------------


def _branch_center_sigma(branch: BranchPrediction) -> tuple[float, float]:
    """``(p50, sigma)`` of an available branch; ``(0.0, 0.0)`` when unavailable."""

    if not branch.available or branch.p50_bps is None:
        return (0.0, 0.0)
    sigma = _sigma_from_band(
        _f(branch.p10_bps), _f(branch.p50_bps), _f(branch.p90_bps)
    )
    return (float(branch.p50_bps), float(sigma))


def _news_quality(meta: Mapping[str, Any]) -> float:
    """News-quality multiplier on the inverse-variance weight (bounded)."""

    quality = 1.0
    ladder = str(meta.get("dominant_ladder") or "NONE")
    if bool(meta.get("fresh_breaking_since_strategist")):
        quality *= 1.20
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


def _detect_overlap(
    ta: BranchPrediction,
    news: BranchPrediction,
    *,
    recent_move_bps: float,
    priors: Mapping[str, Any],
) -> bool:
    """True when the tape already paid the same-direction news impulse."""

    ta_p50, _ = _branch_center_sigma(ta)
    news_p50, _ = _branch_center_sigma(news)
    if not (ta.available and news.available):
        return False
    if ta_p50 == 0.0 or news_p50 == 0.0 or ta_p50 * news_p50 <= 0.0:
        return False
    meta = dict(news.meta or {})
    window = _f(priors.get("overlap_window_min"), 20.0)
    min_bps = _f(priors.get("overlap_min_tape_bps"), 10.0)
    age_min = _f(meta.get("newest_catalyst_age_min"), -1.0)
    tape_status = str(meta.get("newest_catalyst_tape_status") or "")
    tape_bps = _f(meta.get("newest_catalyst_tape_bps"), 0.0)
    fresh_catalyst = bool(
        0.0 <= age_min <= window
        and tape_status == "TAPE_CONFIRMED"
        and abs(tape_bps) >= min_bps
    )
    if not fresh_catalyst:
        return False
    if tape_bps * ta_p50 <= 0.0:
        return False
    if abs(recent_move_bps) >= min_bps and recent_move_bps * ta_p50 > 0.0:
        return True
    # DB tape missing or move occurred earlier inside the 20m catalyst window:
    # trust the pod's own same-direction per-channel tape confirmation.
    return bool(abs(recent_move_bps) < 1e-9 or recent_move_bps * ta_p50 >= 0.0)


def _conditional_fusion(
    ta: BranchPrediction,
    news: BranchPrediction,
    *,
    priors: Mapping[str, Any],
) -> dict[str, Any]:
    """Precision-weighted, conditional (aligned / conflict / shock) fusion."""

    ta_p50, ta_sigma = _branch_center_sigma(ta)
    news_p50, news_sigma = _branch_center_sigma(news)
    meta = dict(news.meta or {})
    # The news part already carries the shield widening (`band_widen`); divide it
    # out here so the shield prior is applied exactly ONCE on the fused band.
    news_widen = max(_f(meta.get("band_widen"), 1.0), 1.0)
    news_sigma_core = news_sigma / news_widen
    ta_ok = bool(ta.available and ta.p50_bps is not None)
    news_ok = bool(news.available and news.p50_bps is not None)
    if not ta_ok and not news_ok:
        return {"available": False, "mode": "UNAVAILABLE"}
    if not news_ok:
        return {
            "available": True,
            "mode": "TA_ONLY_FALLBACK",
            "p50": ta_p50,
            "sigma": ta_sigma,
            "confidence": _clip(_f(ta.confidence, 0.4), 0.0, 1.0),
        }
    if not ta_ok:
        return {
            "available": True,
            "mode": "NEWS_ONLY_FALLBACK",
            "p50": news_p50,
            "sigma": news_sigma_core,
            "confidence": _clip(_f(news.confidence, 0.4), 0.0, 1.0),
        }

    ladder = str(meta.get("dominant_ladder") or "NONE")
    status_counts = dict(meta.get("event_status_counts") or {})
    tape_confirmed = int(_f(meta.get("tape_confirmed_count"), 0))
    priced_in = int(_f(meta.get("priced_in_filtered_count"), 0))
    occurred = int(_f(status_counts.get("OCCURRED"), 0)) > 0
    denied = (
        int(_f(status_counts.get("DENIED"), 0))
        + int(_f(status_counts.get("CANCELLED"), 0))
    ) > 0
    denied_only = denied and not occurred and tape_confirmed == 0
    conflict_mult = _f(priors.get("conflict_band_mult"), 1.25)
    inv_var_ta = 1.0 / max(ta_sigma * ta_sigma, 64.0)
    inv_var_news = _news_quality(meta) / max(news_sigma_core * news_sigma_core, 64.0)
    aligned = (
        abs(ta_p50) >= 2.0 and abs(news_p50) >= 2.0 and ta_p50 * news_p50 > 0.0
    )

    if aligned:
        weight_ta = inv_var_ta / (inv_var_ta + inv_var_news)
        sigma = math.sqrt(1.0 / (inv_var_ta + inv_var_news))
        return {
            "available": True,
            "mode": "FUSED_ALIGNED",
            "p50": weight_ta * ta_p50 + (1.0 - weight_ta) * news_p50,
            "sigma": max(sigma, 0.5 * min(ta_sigma, news_sigma_core)),
            "confidence": min(
                0.90,
                max(_f(ta.confidence, 0.4), _f(news.confidence, 0.4))
                + _f(priors.get("alignment_conf_boost"), 0.10),
            ),
            "ta_weight": weight_ta,
        }

    if abs(ta_p50) >= 4.0 and abs(news_p50) >= 4.0 and ta_p50 * news_p50 < 0.0:
        if (
            ladder in ("L3_POLICY_ACTION", "L4_KINETIC_CLOSURE")
            and occurred
            and tape_confirmed > 0
        ):
            return {
                "available": True,
                "mode": "FUSED_SHOCK_OVERRIDE",
                "p50": 0.75 * news_p50 + 0.25 * ta_p50,
                "sigma": max(ta_sigma, news_sigma_core) * conflict_mult,
                "confidence": _clip(
                    max(_f(news.confidence, 0.4), _f(ta.confidence, 0.4)) * 0.95,
                    0.0,
                    0.95,
                ),
                "ta_weight": 0.25,
            }
        if (
            ladder == "L1_RHETORIC"
            or denied_only
            or (priced_in > 0 and tape_confirmed == 0)
        ):
            return {
                "available": True,
                "mode": "FUSED_TA_DOMINANT_NOISE_FILTERED",
                "p50": 0.85 * ta_p50 + 0.15 * news_p50,
                "sigma": max(ta_sigma, news_sigma_core * 0.5),
                "confidence": _clip(_f(ta.confidence, 0.4) * 0.95, 0.0, 0.95),
                "ta_weight": 0.85,
            }
        weight_ta = inv_var_ta / (inv_var_ta + inv_var_news)
        weighted = weight_ta * ta_p50 + (1.0 - weight_ta) * news_p50
        return {
            "available": True,
            "mode": "FUSED_CONFLICT_SHRUNK",
            "p50": 0.60 * weighted,
            "sigma": max(ta_sigma, news_sigma_core) * conflict_mult,
            "confidence": _clip(
                min(_f(ta.confidence, 0.4), _f(news.confidence, 0.4)) * 0.90,
                0.0,
                0.90,
            ),
            "ta_weight": weight_ta,
        }

    # One or both sides sit inside the quiet/neutral dead-band: keep the
    # informative side without artificially inflating sigma on quiet news days.
    if abs(ta_p50) >= abs(news_p50):
        return {
            "available": True,
            "mode": "FUSED_ALIGNED",
            "p50": ta_p50,
            "sigma": (
                ta_sigma
                if abs(news_p50) < 1e-9
                else max(ta_sigma, 0.85 * news_sigma_core)
            ),
            "confidence": _clip(_f(ta.confidence, 0.4), 0.0, 0.90),
            "ta_weight": 1.0,
        }
    return {
        "available": True,
        "mode": "FUSED_ALIGNED",
        "p50": news_p50,
        "sigma": (
            news_sigma_core
            if abs(ta_p50) < 1e-9
            else max(news_sigma_core, 0.85 * ta_sigma)
        ),
        "confidence": _clip(_f(news.confidence, 0.4), 0.0, 0.90),
        "ta_weight": 0.0,
    }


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


def _closed_market_branch(branch: BranchPrediction) -> BranchPrediction:
    """Mark a part branch as ``XAU_CLOSED_FULL_HORIZON`` (band kept if live)."""

    if not branch.available:
        return _unavailable(
            branch.branch_id,
            branch.horizon,
            "XAU_CLOSED_FULL_HORIZON",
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
        abstain_reason="XAU_CLOSED_FULL_HORIZON",
        meta=dict(branch.meta),
    )


def _fuse_xau_branches(
    *,
    horizon: str,
    tick_epoch: int,
    origin_bar_epoch: int,
    target_epoch: int,
    xau_market_state: str,
    active_fraction: float,
    ta: BranchPrediction,
    news: BranchPrediction,
    shield: Mapping[str, Any],
    recent_move_bps: float,
    ohlcv_db_path: Path | str | None,
    priors: Mapping[str, Any],
) -> tuple[BranchPrediction, dict[str, Any]]:
    """Market-clock gate -> shield/overlap discipline -> final fused branch."""

    key = str(horizon)
    deadband = _f((EVAL_DEADBAND_BPS.get(XAU_SERIES) or {}).get(key), 12.0)
    nmeta = dict(news.meta or {})
    fresh = bool(nmeta.get("fresh_breaking_since_strategist"))
    second = str(nmeta.get("second_opinion_verdict") or "NONE")
    shield_mode = str(shield.get("shield_mode") or "CLEAR")
    spans_red = bool(shield.get("spans_red_event"))
    scenarios = _shield_scenarios(shield) if shield_mode != "CLEAR" else []
    already_realized = round(_f(recent_move_bps), 3)
    overlap = False
    remaining = 1.0
    extras: dict[str, Any] = {
        "overlap_detected": False,
        "already_realized_bps": already_realized,
        "remaining_move_factor": 1.0,
        "fresh_breaking_since_strategist": fresh,
        "second_opinion_verdict": second,
        "shield_mode": shield_mode,
        "spans_red_event": spans_red,
        "conditional_scenarios": scenarios,
        "status": "OK",
    }

    # ---- 1) Market-clock gate FIRST ---------------------------------------
    if xau_market_state == "CLOSED_FULL_HORIZON":
        fused = _branch(
            "xau_desk_fused",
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
            abstain_reason="XAU_CLOSED_FULL_HORIZON",
            meta={
                "fusion_mode": "CLOSED_ZERO",
                "xau_market_state": xau_market_state,
                "active_horizon_fraction": float(active_fraction),
            },
        )
        extras.update(
            {
                "ta_branch": _closed_market_branch(ta),
                "news_branch": _closed_market_branch(news),
                "status": "MARKET_CLOSED",
            }
        )
        return fused, extras

    # ---- 2) Base fusion: reopen guard vs. standard conditional fusion -----
    if xau_market_state == "REOPENS_MID_HORIZON":
        reopen_fallback = _prior_map(priors, "reopen_fallback_sigma_bps").get(key)
        reopen_sigma, n_gaps = load_empirical_xau_reopen_sigma_bps(
            ohlcv_db_path,
            origin_bar_epoch=int(origin_bar_epoch),
            horizon=key,
            fallback_sigma_bps=reopen_fallback,
        )
        weekend_gap = _f(nmeta.get("weekend_gap_bps"), 0.0)
        bias = (
            weekend_gap
            if abs(weekend_gap) > 0.0
            else (float(news.p50_bps) if news.available and news.p50_bps else 0.0)
        )
        sigma = max(reopen_sigma, abs(weekend_gap) * 0.65, _REOPEN_SIGMA_FLOOR_BPS)
        center = _clip(0.65 * bias, -0.5 * sigma, 0.5 * sigma)
        fusion: dict[str, Any] = {
            "available": True,
            "mode": "REOPEN_GAP_GUARD",
            "p50": center,
            "sigma": sigma,
            "confidence": _clip(
                max(_f(ta.confidence, 0.4), _f(news.confidence, 0.4)) * 0.75,
                0.0,
                0.75,
            ),
            "reopen_sigma_bps": round(float(sigma), 3),
            "reopen_gaps": int(n_gaps),
            "reopen_bias_bps": round(float(bias), 3),
        }
    else:
        overlap = _detect_overlap(
            ta, news, recent_move_bps=already_realized, priors=priors
        )
        if overlap:
            ta_p50, ta_sigma = _branch_center_sigma(ta)
            news_p50, news_sigma = _branch_center_sigma(news)
            news_widen = max(_f(nmeta.get("band_widen"), 1.0), 1.0)
            base_move = max(abs(ta_p50), abs(news_p50))
            hair = _f(priors.get("overlap_haircut"), 0.50)
            cat_tape_bps = _f(nmeta.get("newest_catalyst_tape_bps"), 0.0)
            realized_mag = max(
                abs(already_realized) if already_realized * ta_p50 > 0.0 else 0.0,
                abs(cat_tape_bps) if cat_tape_bps * ta_p50 > 0.0 else 0.0,
            )
            if abs(already_realized) < 1e-9 and abs(cat_tape_bps) > 0.0:
                already_realized = round(cat_tape_bps, 3)
                extras["already_realized_bps"] = already_realized
            consumed = _clip(realized_mag / max(base_move, 15.0), 0.0, 1.0)
            remaining = _clip(1.0 - hair * consumed, 0.35, 0.90)
            fusion = {
                "available": True,
                "mode": "FUSED_OVERLAP_TRIMMED",
                "p50": math.copysign(base_move * remaining, ta_p50),
                "sigma": max(ta_sigma, news_sigma / news_widen),
                "confidence": _clip(
                    min(_f(ta.confidence, 0.4), _f(news.confidence, 0.4)),
                    0.0,
                    1.0,
                ),
                "base_move_bps": round(float(base_move), 3),
                "consumed_fraction": round(float(consumed), 4),
            }
        else:
            fusion = _conditional_fusion(ta, news, priors=priors)
    if not fusion.get("available"):
        extras["status"] = "DEGRADED"
        fused = _unavailable(
            "xau_desk_fused",
            key,
            "XAU_DESK_UNAVAILABLE",
            meta={"fusion_mode": "UNAVAILABLE", "xau_market_state": xau_market_state},
        )
        return fused, extras

    p50 = _f(fusion.get("p50"), 0.0)
    sigma = max(_f(fusion.get("sigma"), 0.0), 1.0)
    mode = str(fusion.get("mode") or "FUSED_ALIGNED")
    confidence = _clip(_f(fusion.get("confidence"), 0.5), 0.0, 0.95)

    # ---- 3) Pre-event shield + horizon-fraction discipline ----------------
    if bool(shield.get("enforce_abstain")):
        sigma *= _f(priors.get("shield_widen_active"), 1.35)
        mode = "SHIELD_ABSTAIN"
    elif spans_red and mode != "REOPEN_GAP_GUARD":
        sigma *= _f(priors.get("shield_widen_span"), 1.25)
    if xau_market_state == "CLOSES_MID_HORIZON":
        fraction = _clip(active_fraction, 0.0, 1.0)
        p50 *= fraction
        sigma *= math.sqrt(max(fraction, 0.10))

    band = _band_from_center(p50, sigma)
    probs = gaussian_event_probs(band[0], band[1], band[2], deadband)
    decision, reason = _decide(*probs, priors=priors)
    if mode == "SHIELD_ABSTAIN":
        decision = "ABSTAIN"
        reason = str(shield.get("abstain_reason") or "PRE_EVENT_VOLATILITY_SHIELD")
    elif mode == "REOPEN_GAP_GUARD":
        z_threshold = _f(priors.get("reopen_call_z_threshold"), 1.0)
        if abs(band[1]) < z_threshold * sigma:
            decision = "ABSTAIN"
            reason = "XAU_REOPENS_MID_HORIZON_GAP_RISK"

    meta: dict[str, Any] = {
        "fusion_mode": mode,
        "xau_market_state": xau_market_state,
        "active_horizon_fraction": float(active_fraction),
        "ta_p50_bps": None if ta.p50_bps is None else round(_f(ta.p50_bps), 3),
        "news_p50_bps": None if news.p50_bps is None else round(_f(news.p50_bps), 3),
        "ta_available": bool(ta.available),
        "news_available": bool(news.available),
        "overlap_detected": bool(overlap),
        "already_realized_bps": float(already_realized),
        "remaining_move_factor": round(float(remaining), 4),
        "fresh_breaking_since_strategist": fresh,
        "second_opinion_verdict": second,
        "dominant_ladder": str(nmeta.get("dominant_ladder") or "NONE"),
        "effective_score": _f(nmeta.get("effective_score"), 0.0),
        "shield_mode": shield_mode,
        "spans_red_event": spans_red,
        "conditional_scenarios": scenarios,
        "deadband_bps": deadband,
    }
    for extra_key in (
        "ta_weight",
        "reopen_sigma_bps",
        "reopen_gaps",
        "reopen_bias_bps",
        "base_move_bps",
        "consumed_fraction",
    ):
        if extra_key in fusion:
            meta[extra_key] = fusion[extra_key]

    fused = _branch(
        "xau_desk_fused",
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
    extras.update(
        {
            "overlap_detected": bool(overlap),
            "remaining_move_factor": round(float(remaining), 4),
        }
    )
    return fused, extras


# ---------------------------------------------------------------------------
# High-level entry points
# ---------------------------------------------------------------------------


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


def synthesize_xau_desk(
    signals: Any,
    *,
    tick_epoch: int,
    clocks: Mapping[str, Any] | None = None,
    ohlcv_db_path: Path | str | None = None,
    macro_calendar_db_path: Path | str | None = None,
    macro_calendar_latest_path: Path | str | None = None,
    priors: Mapping[str, Any] | None = None,
) -> XauDeskSynthesis:
    """Fuse 2 parts into ``xau_pure_ta`` / ``xau_news_only`` / ``xau_desk_fused``.

    ``signals`` (``PodSignal`` sequence or ``(pod, horizon) -> signal`` mapping)
    and the supplied clocks are treated as strictly read-only.
    """

    tick = int(tick_epoch)
    resolved_priors = resolve_desk_xau_priors(priors)
    resolved_clocks = normalise_canonical_clocks(
        clocks, tick_epoch=tick, ohlcv_db_path=ohlcv_db_path
    )
    shield_context = load_xau_shield_context(
        macro_calendar_db_path,
        macro_calendar_latest_path,
        tick_epoch=tick,
        clocks=resolved_clocks,
    )
    index = _index_signals(signals)
    equity_tag = str(shield_context.get("equity_regime_tag") or "")

    verdicts: dict[str, XauHorizonVerdict] = {}
    for horizon in POD_HORIZONS:
        clock = resolved_clocks.get(horizon)
        if clock is None:
            continue
        origin = int(clock.origin_bar_epoch)
        target = int(clock.target_epoch)
        xau_state = str(clock.xau_state or "").upper()
        if xau_state not in XAU_MARKET_STATES:
            xau_state = classify_horizon_market_state(origin, target, "XAU")
        active_fraction = compute_open_fraction(origin, target)
        shield = _horizon_shield(shield_context, horizon)

        ta_branch = _build_xau_pure_ta_branch(
            index, horizon=horizon, tick_epoch=tick, priors=resolved_priors
        )
        news_branch = _build_xau_news_macro_branch(
            index,
            horizon=horizon,
            tick_epoch=tick,
            shield=shield,
            priors=resolved_priors,
        )
        recent_move = load_recent_xau_move_bps(
            ohlcv_db_path, origin_bar_epoch=origin, lookback_sec=900
        )
        fused_branch, extras = _fuse_xau_branches(
            horizon=horizon,
            tick_epoch=tick,
            origin_bar_epoch=origin,
            target_epoch=target,
            xau_market_state=xau_state,
            active_fraction=active_fraction,
            ta=ta_branch,
            news=news_branch,
            shield=shield,
            recent_move_bps=recent_move,
            ohlcv_db_path=ohlcv_db_path,
            priors=resolved_priors,
        )
        ta_out = extras.pop("ta_branch", ta_branch)
        news_out = extras.pop("news_branch", news_branch)
        status = str(extras.pop("status", "OK"))
        fusion_mode = str(
            (fused_branch.meta or {}).get("fusion_mode") or "UNAVAILABLE"
        )
        verdicts[horizon] = XauHorizonVerdict(
            tick_epoch=tick,
            horizon=horizon,
            origin_bar_epoch=origin,
            target_epoch=target,
            xau_market_state=xau_state,
            active_horizon_fraction=round(float(active_fraction), 4),
            status=status,
            fusion_mode=fusion_mode,
            ta_branch=ta_out,
            news_branch=news_out,
            fused_branch=fused_branch,
            overlap_detected=bool(extras.get("overlap_detected")),
            already_realized_bps=_f(extras.get("already_realized_bps")),
            remaining_move_factor=_f(extras.get("remaining_move_factor"), 1.0),
            fresh_breaking_since_strategist=bool(
                extras.get("fresh_breaking_since_strategist")
            ),
            second_opinion_verdict=str(
                extras.get("second_opinion_verdict") or "NONE"
            ),
            shield_mode=str(extras.get("shield_mode") or "CLEAR"),
            spans_red_event=bool(extras.get("spans_red_event")),
            equity_regime_tag=equity_tag,
            conditional_scenarios=list(extras.get("conditional_scenarios") or []),
            meta={
                "priors_experimental": True,
                "recent_xau_move_bps": recent_move,
                "shield_widen_prior": _f(shield.get("widen_band_prior"), 1.0),
                "blocking_event_ids": [
                    str(item.get("event_id") or "")
                    for item in (shield.get("blocking_events") or [])
                    if isinstance(item, Mapping)
                ],
            },
        )

    return XauDeskSynthesis(
        schema_version=DESK_XAU_SCHEMA_VERSION,
        tick_epoch=tick,
        generated_utc=_utc_iso(tick) or _utc_iso(time.time()),
        horizons=verdicts,
        equity_regime_tag=equity_tag,
        active_event_cluster_key=shield_context.get("active_event_cluster_key"),
        experimental_priors=resolved_priors,
    )


def run_xau_desk_cycle(
    signals: Any,
    *,
    tick_epoch: int,
    clocks: Mapping[str, Any] | None = None,
    ohlcv_db_path: Path | str = DEFAULT_OHLCV_DB,
    macro_calendar_db_path: Path | str = DEFAULT_MACRO_CALENDAR_DB,
    macro_calendar_latest_path: Path | str = DEFAULT_MACRO_CALENDAR_LATEST_JSON,
    latest_json_path: Path | str = DEFAULT_DESK_XAU_LATEST_JSON,
    priors: Mapping[str, Any] | None = None,
) -> tuple[XauDeskSynthesis, list[BranchPrediction]]:
    """Synthesise all 3 horizons, atomically publish, and return the branches.

    The returned branch list is ready for
    ``run_eval_ledger_cycle(..., extra_branches=...)`` so ``v3_eval_ledger``
    logs ``xau_pure_ta`` / ``xau_news_only`` / ``xau_desk_fused`` on the exact
    shared canonical clock from Day 1.
    """

    synthesis = synthesize_xau_desk(
        signals,
        tick_epoch=tick_epoch,
        clocks=clocks,
        ohlcv_db_path=ohlcv_db_path,
        macro_calendar_db_path=macro_calendar_db_path,
        macro_calendar_latest_path=macro_calendar_latest_path,
        priors=priors,
    )
    try:
        _write_json_atomic(latest_json_path, synthesis.to_dict())
    except OSError:
        pass
    return synthesis, synthesis.all_branch_predictions()

