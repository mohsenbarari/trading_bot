"""V3 Phase 4A Master Brain: pure quant structural joint-distribution core.

The brain consumes the three domain desks on the exact shared
``CanonicalHorizonClock`` and synthesises the ``quant_core_4a`` Abshodeh
branch across ``30m`` / ``60m`` / ``240m`` with a deterministic ``N = 500``
Monte Carlo on exact path-level log-return identity::

    r_A,i = r_X,i + r_H,i + DeltaB_i | (r_X,i + r_H,i)

``desk_bubble.predict_conditional_delta_bubble`` is called **per path**, so a
rich bubble with heavy sell offers absorbs a Herat rally dynamically instead
of through one static correlation. There is **no** ``mu_micro`` term here:
offer microstructure already lives inside ``desk_bubble.py``.

Phase 4A is 100% pure stdlib and grants zero LLM authority. Imports are
limited to ``bisect``/``dataclasses``/``hashlib``/``json``/``math``/``os``/
``pathlib``/``random``/``sqlite3``/``statistics``/``time``/``typing`` plus the
pure-stdlib local modules ``contracts``, ``eval_ledger`` and ``desk_bubble``.
No numpy/pandas/scipy/lightgbm/requests/httpx, no ``bus`` and no LLM router.
"""

from __future__ import annotations

import bisect
from dataclasses import dataclass, field
import hashlib
import json
import math
import os
from pathlib import Path
import random
import sqlite3
import statistics
from typing import Any, Mapping, Sequence

from core.market_intelligence.pod_orchestrator.contracts import (
    DEFAULT_OHLCV_DB,
    DEFAULT_POD_OUTPUT_DIR,
    HORIZON_SECONDS,
    POD_HORIZONS,
    crosses_tehran_overnight,
    epoch_to_utc_iso,
    utc_now_iso,
)
from core.market_intelligence.pod_orchestrator.desk_bubble import (
    normalise_canonical_clocks,
    predict_conditional_delta_bubble,
)
from core.market_intelligence.pod_orchestrator.eval_ledger import (
    ABSHODEH_SERIES,
    DEFAULT_V3_EVAL_LEDGER_DB,
    EVAL_DEADBAND_BPS,
    HERAT_SERIES,
    XAU_SERIES,
    BranchPrediction,
    CanonicalHorizonClock,
    classify_horizon_market_state,
    log_bubble_bps,
    log_return_bps,
)

MASTER_BRAIN_4A_SCHEMA_VERSION = "v3_master_brain_4a_v1"
DEFAULT_MASTER_BRAIN_4A_LATEST_JSON = (
    DEFAULT_POD_OUTPUT_DIR / "master_brain_4a_latest.json"
)
MASTER_BRAIN_4A_BRANCH_ID = "quant_core_4a"

#: Honest residual provenance ladder (proxy -> measured desk error).
RESIDUAL_SOURCE_MODES: tuple[str, ...] = (
    "TRUE_DESK_FORECAST_ERROR",
    "COLD_START_RETURN_PROXY",
    "GAUSSIAN_FALLBACK",
)

#: Explicit internal decision regimes (never inferred from free text).
BRAIN_DECISION_REGIMES: tuple[str, ...] = (
    "BRAIN_DIRECTIONAL_CALL",
    "BRAIN_FLAT_CONVICTION",
    "BRAIN_ABSTAIN",
    "BRAIN_STALE_OR_CLOSED",
)

#: Fusion modes emitted per horizon.
BRAIN_FUSION_MODES: tuple[str, ...] = (
    "CLOSED_ZERO",
    "REOPEN_GAP_GUARD",
    "SHIELD_ABSTAIN",
    "BAZAAR_CLOSURE_ABSTAIN",
    "QUANT_CORE_JOINT_MC",
    "DOMESTIC_BUBBLE_ONLY_MC",
    "UNAVAILABLE",
)


#: Experimental structural priors (never fitted, tagged for the audit trail).
MASTER_BRAIN_4A_DEFAULT_PRIORS: dict[str, Any] = {
    # Deterministic joint Monte Carlo size (bit-for-bit reproducible).
    "mc_paths": 500,
    # Minimum causally settled matched desk error triples in the eval ledger.
    "min_true_error_samples": 36,
    # Minimum causal 14d intraday return triples in the OHLCV snapshots.
    "min_cold_start_samples": 24,
    "cold_start_lookback_days": 14,
    "true_error_lookback_days": 45,
    # Fallback Gaussian XAU-Herat correlation while ME_KINETIC_SHARED is active.
    "me_kinetic_shared_rho_xh": 0.25,
    "call_prob_threshold": 0.45,
    "call_margin_min": 0.08,
    "flat_conviction_prob_threshold": 0.50,
    "flat_max_desk_conflict": 0.45,
    "reopen_call_z_threshold": 1.0,
    "abstain_mean_shrinkage": {"30m": 0.35, "60m": 0.50, "240m": 0.45},
    "abstain_shrink_max_factor_mult": 1.5,
    # Safety guard on extreme simulated Abshodeh quantiles (bps).
    "abshodeh_cap_bps": {"30m": 120.0, "60m": 180.0, "240m": 320.0},
    "experimental_prior": True,
}

_SIGMA_DIVISOR = 2.563103131
_OUTLIER_CLIP_BPS = 400.0
_EMPIRICAL_BETA_DEFAULT = -0.42
_BAR_SEC = 300
_SETTLE_TOLERANCE_SEC = 600
_CARRY_LOOKBACK_SEC = 4 * 86_400
_HERAT_FRESH_MAX_AGE_SEC = 1_800
_XAU_GAP_MAX_AGE_SEC = 7_200
_SAMPLE_PATHS_IN_JSON = 5

_SHIELD_ACTIVE = "ACTIVE_ABSTAIN_SHIELD"
_SHIELD_FUSION = "SHIELD_ABSTAIN"

#: Conservative fallback uncertainty (bps) for an OPEN desk with no input.
_MISSING_OPEN_SIGMA_BPS: dict[str, dict[str, float]] = {
    "xau": {"30m": 18.0, "60m": 26.0, "240m": 48.0},
    "herat": {"30m": 22.0, "60m": 32.0, "240m": 58.0},
}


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


def _opt_float(value: Any) -> float | None:
    """Finite float or ``None`` (for nullable database columns)."""

    if value is None:
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(result):
        return None
    return result


def _clip(value: float, low: float, high: float) -> float:
    """Clamp ``value`` into ``[low, high]``."""

    return max(float(low), min(float(high), float(value)))


def _field(obj: Any, name: str, default: Any = None) -> Any:
    """Read ``name`` from a mapping or an object uniformly."""

    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _band_sigma(p10: Any, p50: Any, p90: Any) -> float:
    """Gaussian sigma implied by a ``P10/P50/P90`` band (bps, floored)."""

    lo = min(_f(p10), _f(p50), _f(p90))
    hi = max(_f(p10), _f(p50), _f(p90))
    return max((hi - lo) / _SIGMA_DIVISOR, 1.0)


def _deadband_for(horizon: str) -> float:
    """Canonical Abshodeh dead-band (bps) for one horizon."""

    band = EVAL_DEADBAND_BPS.get(ABSHODEH_SERIES) or {}
    return _f(band.get(str(horizon)), 15.0)


def _quantile_sorted(sorted_values: Sequence[float], q: float) -> float:
    """Exact linear-interpolation quantile on an already sorted sequence."""

    n = len(sorted_values)
    if n <= 0:
        return 0.0
    if n == 1:
        return float(sorted_values[0])
    position = _clip(q, 0.0, 1.0) * (n - 1)
    lower = int(math.floor(position))
    upper = min(lower + 1, n - 1)
    fraction = position - lower
    return float(sorted_values[lower]) * (1.0 - fraction) + float(
        sorted_values[upper]
    ) * fraction


def _write_json_atomic(path: Path | str, payload: Mapping[str, Any]) -> Path:
    """Atomic JSON publication (tmp file + ``os.replace``)."""

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, sort_keys=True, indent=2)
        handle.write("\n")
    os.replace(tmp, target)
    return target


def _open_readonly_sqlite(path: Path | str | None) -> sqlite3.Connection | None:
    """Read-only SQLite connection (``mode=ro`` -> ``immutable=1`` fallback)."""

    if path is None:
        return None
    candidate = Path(path)
    if not candidate.exists():
        return None
    for suffix in ("mode=ro", "immutable=1"):
        try:
            conn = sqlite3.connect(
                f"file:{candidate}?{suffix}", uri=True, timeout=10.0
            )
            conn.row_factory = sqlite3.Row
            return conn
        except sqlite3.Error:
            continue
    return None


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
    """One ``quant_core_4a`` branch prediction (BRAIN / Abshodeh native)."""

    return BranchPrediction(
        branch_id=str(branch_id),
        horizon=str(horizon),
        desk_group="BRAIN",
        native_asset=ABSHODEH_SERIES,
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
        meta=meta,
    )


def resolve_master_brain_4a_priors(
    priors: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Merge caller overrides on top of the experimental structural priors."""

    resolved: dict[str, Any] = {}
    for key, value in MASTER_BRAIN_4A_DEFAULT_PRIORS.items():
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
        str(horizon): _f(value)
        for horizon, value in dict(priors.get(key) or {}).items()
    }


def _synthesis_horizons(synthesis: Any) -> Mapping[str, Any]:
    """The ``horizons`` mapping of a desk synthesis (object or mapping)."""

    if synthesis is None:
        return {}
    horizons = getattr(synthesis, "horizons", None)
    if horizons is None and isinstance(synthesis, Mapping):
        horizons = synthesis.get("horizons")
    return horizons if isinstance(horizons, Mapping) else {}


def _horizon_verdict(synthesis: Any, horizon: str) -> Any:
    """One desk horizon verdict (``None`` when the desk is unavailable)."""

    return _synthesis_horizons(synthesis).get(str(horizon))


def _desk_state(clock: CanonicalHorizonClock, attr: str, venue: str) -> str:
    """Canonical venue state for one horizon (classified when the clock is bare)."""

    state = str(getattr(clock, attr, "") or "").upper()
    if state in ("OPEN", "CLOSED_FULL_HORIZON", "REOPENS_MID_HORIZON", "CLOSES_MID_HORIZON"):
        return state
    return classify_horizon_market_state(
        int(clock.origin_bar_epoch), int(clock.target_epoch), venue
    )


def _desk_component(
    synthesis: Any, horizon: str, *, market_open: bool
) -> tuple[float, float, bool]:
    """``(mu, sigma, usable)`` for XAU/Herat fused desks on an open venue."""

    if not market_open:
        return 0.0, 0.0, False
    verdict = _horizon_verdict(synthesis, horizon)
    if verdict is None:
        return 0.0, 0.0, False
    branch = _field(verdict, "fused_branch")
    if branch is None or not bool(_field(branch, "available", False)):
        return 0.0, 0.0, False
    mu = _f(_field(branch, "p50_bps"))
    sigma = _band_sigma(
        _field(branch, "p10_bps"),
        _field(branch, "p50_bps"),
        _field(branch, "p90_bps"),
    )
    return mu, sigma, True


def _status_value(verdict: Any, attr: str) -> str:
    """Uppercase string attribute from a verdict (``""`` when missing)."""

    return str(_field(verdict, attr, "") or "").upper()


# ---------------------------------------------------------------------------
# Dataclasses: one horizon verdict + the full synthesis
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Brain4AHorizonVerdict:
    """One horizon of the master brain: joint-MC verdict + audit diagnostics."""

    tick_epoch: int
    horizon: str
    origin_bar_epoch: int
    target_epoch: int
    origin_abshodeh_toman: float
    xau_market_state: str
    herat_market_state: str
    tehran_market_state: str
    crosses_overnight: bool
    status: str
    fusion_mode: str
    brain_decision_regime: str
    residual_source: str
    residual_samples: int
    mc_paths: int
    quant_branch: BranchPrediction
    target_p10_toman: float | None
    target_p50_toman: float | None
    target_p90_toman: float | None
    factor_means_bps: dict[str, float]
    desk_conflict_score: float
    shared_drivers: list[str]
    shield_active: bool
    bazaar_closure_alert: bool
    abshodeh_paths_sample: list[float] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)
    # Full in-memory paths for the Phase 4B deterministic shift primitive.
    # NEVER serialised: ``master_brain_4a_latest.json`` stays tiny and clean.
    paths_bps: tuple[float, ...] = ()
    # Per-factor in-memory paths for factor-channel attribution (never logged).
    xau_paths_bps: tuple[float, ...] = ()
    herat_paths_bps: tuple[float, ...] = ()
    eps_b_draws_bps: tuple[float, ...] = ()
    bubble_verdict_ref: Any = None

    def to_dict(self) -> dict[str, Any]:
        branch = self.quant_branch
        return {
            "tick_epoch": int(self.tick_epoch),
            "horizon": str(self.horizon),
            "origin_bar_epoch": int(self.origin_bar_epoch),
            "target_epoch": int(self.target_epoch),
            "origin_abshodeh_toman": float(self.origin_abshodeh_toman),
            "xau_market_state": str(self.xau_market_state),
            "herat_market_state": str(self.herat_market_state),
            "tehran_market_state": str(self.tehran_market_state),
            "crosses_overnight": bool(self.crosses_overnight),
            "status": str(self.status),
            "fusion_mode": str(self.fusion_mode),
            "brain_decision_regime": str(self.brain_decision_regime),
            "residual_source": str(self.residual_source),
            "residual_samples": int(self.residual_samples),
            "mc_paths": int(self.mc_paths),
            "quant_branch": {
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
                "prob_down": (
                    None if branch.prob_down is None else float(branch.prob_down)
                ),
                "confidence": (
                    None if branch.confidence is None else float(branch.confidence)
                ),
                "meta": dict(branch.meta),
            },
            "target_p10_toman": (
                None if self.target_p10_toman is None else float(self.target_p10_toman)
            ),
            "target_p50_toman": (
                None if self.target_p50_toman is None else float(self.target_p50_toman)
            ),
            "target_p90_toman": (
                None if self.target_p90_toman is None else float(self.target_p90_toman)
            ),
            "factor_means_bps": {
                str(key): float(value) for key, value in self.factor_means_bps.items()
            },
            "desk_conflict_score": float(self.desk_conflict_score),
            "shared_drivers": [str(item) for item in self.shared_drivers],
            "shield_active": bool(self.shield_active),
            "bazaar_closure_alert": bool(self.bazaar_closure_alert),
            "abshodeh_paths_sample": [
                float(value) for value in self.abshodeh_paths_sample
            ],
            "meta": dict(self.meta),
        }


@dataclass(frozen=True)
class MasterBrain4ASynthesis:
    """Full 3-horizon master brain synthesis (3 ``quant_core_4a`` branches)."""

    schema_version: str
    tick_epoch: int
    generated_utc: str
    origin_abshodeh_toman: float
    horizons: dict[str, Brain4AHorizonVerdict]
    llm_authority_enabled: bool = False
    mu_micro_removed: bool = True
    experimental_priors: dict[str, Any] = field(default_factory=dict)

    def all_branch_predictions(self) -> list[BranchPrediction]:
        """Every ``len(horizons)`` ``quant_core_4a`` branch for the ledger."""

        predictions: list[BranchPrediction] = []
        for horizon in POD_HORIZONS:
            verdict = self.horizons.get(horizon)
            if verdict is None:
                continue
            predictions.append(verdict.quant_branch)
        return predictions

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": str(self.schema_version),
            "tick_epoch": int(self.tick_epoch),
            "generated_utc": str(self.generated_utc),
            "origin_abshodeh_toman": float(self.origin_abshodeh_toman),
            "llm_authority_enabled": bool(self.llm_authority_enabled),
            "mu_micro_removed": bool(self.mu_micro_removed),
            "experimental_priors": dict(self.experimental_priors),
            "horizons": {
                str(horizon): verdict.to_dict()
                for horizon, verdict in self.horizons.items()
            },
            "branch_ids": [MASTER_BRAIN_4A_BRANCH_ID],
        }


# ---------------------------------------------------------------------------
# Strictly causal residual loaders (honest proxy -> measured desk error)
# ---------------------------------------------------------------------------


def _closed_series(
    conn: sqlite3.Connection,
    series_code: str,
    *,
    start_epoch: int,
    end_epoch: int,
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
            (
                str(series_code),
                int(start_epoch) - _BAR_SEC,
                int(end_epoch),
            ),
        ).fetchall()
    except sqlite3.Error:
        return [], []
    epochs: list[int] = []
    closes: list[float] = []
    for row in rows:
        bar_epoch = int(_f(row[0]))
        close = _f(row[1])
        close_epoch = bar_epoch + _BAR_SEC
        if close_epoch > int(end_epoch) or close <= 0.0:
            continue
        epochs.append(close_epoch)
        closes.append(close)
    return epochs, closes


def _carried_bar(
    epochs: Sequence[int], closes: Sequence[float], epoch: int
) -> tuple[int, float] | None:
    """Last ``(close_epoch, close)`` at or before ``epoch``."""

    index = bisect.bisect_right(epochs, int(epoch)) - 1
    if index < 0 or index >= len(closes):
        return None
    return int(epochs[index]), float(closes[index])


def _carried_close(
    epochs: Sequence[int], closes: Sequence[float], epoch: int
) -> float | None:
    """Last close at or before ``epoch`` (carries a weekend XAU print forward)."""

    bar = _carried_bar(epochs, closes, epoch)
    return None if bar is None else float(bar[1])


def _mean_centre(
    triples: Sequence[tuple[float, float, float]],
) -> list[tuple[float, float, float]]:
    """Mean-centre each residual dimension (so no drift is re-injected)."""

    if not triples:
        return []
    n = float(len(triples))
    mx = sum(item[0] for item in triples) / n
    mh = sum(item[1] for item in triples) / n
    mb = sum(item[2] for item in triples) / n
    return [
        (round(item[0] - mx, 6), round(item[1] - mh, 6), round(item[2] - mb, 6))
        for item in triples
    ]


def _triple_is_outlier(triple: tuple[float, float, float]) -> bool:
    return any(abs(value) > _OUTLIER_CLIP_BPS for value in triple)


def load_true_desk_error_triples(
    eval_ledger_db_path: Path | str | None,
    *,
    origin_bar_epoch: int,
    horizon: str,
    lookback_days: int = 45,
    empirical_beta: float = _EMPIRICAL_BETA_DEFAULT,
) -> list[tuple[float, float, float]]:
    """Causally settled ``(e_x, e_h, e_b_cond)`` matched desk error triples.

    Only rows whose outcome is already settled at or before ``origin_bar_epoch``
    are eligible (``settled_epoch <= origin_bar_epoch`` **and**
    ``target_epoch <= origin_bar_epoch``), so no future information can leak
    into the residual engine. The bubble error is residualised against
    ``beta_emp * (e_x + e_h)`` because that linear absorption already runs on
    every simulated path - the conditional error must never double-count it.
    """

    path = Path(eval_ledger_db_path) if eval_ledger_db_path else None
    if path is None or not path.exists():
        return []
    conn = _open_readonly_sqlite(path)
    if conn is None:
        return []
    origin = int(origin_bar_epoch)
    try:
        rows = conn.execute(
            """
            SELECT o.tick_epoch, o.target_epoch, o.settled_epoch,
                   o.xau_status, o.herat_status, o.bubble_status,
                   o.abshodeh_status,
                   o.actual_xau_log_bps, o.actual_herat_log_bps,
                   o.actual_delta_log_bubble_bps,
                   p.branch_id, p.p50_bps
            FROM eval_outcomes o
            JOIN eval_branch_predictions p
              ON p.tick_epoch = o.tick_epoch AND p.horizon = o.horizon
            WHERE o.horizon = ?
              AND p.available = 1
              AND p.branch_id IN (
                  'xau_desk_fused', 'herat_desk_fused',
                  'bubble_with_offer_session'
              )
              AND o.settled_epoch IS NOT NULL
              AND o.settled_epoch <= ?
              AND o.target_epoch <= ?
              AND o.tick_epoch >= ?
            ORDER BY o.tick_epoch ASC
            """,
            (
                str(horizon),
                origin,
                origin,
                origin - max(int(lookback_days), 1) * 86_400,
            ),
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()

    grouped: dict[int, dict[str, Any]] = {}
    for row in rows:
        tick = int(_f(row["tick_epoch"]))
        record = grouped.setdefault(
            tick,
            {
                "branches": {},
                "statuses": {},
                "actual_xau": None,
                "actual_herat": None,
                "actual_bubble": None,
            },
        )
        record["branches"][str(row["branch_id"])] = _opt_float(row["p50_bps"])
        for key in ("xau_status", "herat_status", "bubble_status", "abshodeh_status"):
            record["statuses"][key] = str(row[key] or "").upper()
        record["actual_xau"] = _opt_float(row["actual_xau_log_bps"])
        record["actual_herat"] = _opt_float(row["actual_herat_log_bps"])
        record["actual_bubble"] = _opt_float(row["actual_delta_log_bubble_bps"])

    triples: list[tuple[float, float, float]] = []
    for tick in sorted(grouped):
        record = grouped[tick]
        statuses = record["statuses"]
        if statuses.get("abshodeh_status") != "SETTLED":
            continue
        if statuses.get("bubble_status") != "SETTLED":
            continue
        if statuses.get("herat_status") != "SETTLED":
            continue
        branches = record["branches"]
        xau_status = statuses.get("xau_status")
        if xau_status not in ("SETTLED", "MARKET_CLOSED"):
            continue
        xau_p50 = branches.get("xau_desk_fused")
        herat_p50 = branches.get("herat_desk_fused")
        bubble_p50 = branches.get("bubble_with_offer_session")
        if herat_p50 is None or bubble_p50 is None:
            continue
        actual_xau = record["actual_xau"]
        actual_herat = record["actual_herat"]
        actual_bubble = record["actual_bubble"]
        if actual_herat is None or actual_bubble is None:
            continue
        if xau_status == "SETTLED":
            if xau_p50 is None or actual_xau is None:
                continue
            e_x = float(actual_xau) - float(xau_p50)
        else:
            # MARKET_CLOSED: XAU was shut; accept missing or zero prediction.
            if xau_p50 is not None and abs(float(xau_p50)) > 1e-9:
                continue
            e_x = 0.0
        e_h = float(actual_herat) - float(herat_p50)
        e_b_raw = float(actual_bubble) - float(bubble_p50)
        e_b_cond = e_b_raw - float(empirical_beta) * (e_x + e_h)
        triple = (e_x, e_h, e_b_cond)
        if _triple_is_outlier(triple):
            continue
        triples.append(triple)
    return _mean_centre(triples)


def load_cold_start_return_triples(
    ohlcv_db_path: Path | str | None,
    *,
    origin_bar_epoch: int,
    horizon: str,
    lookback_days: int = 14,
    empirical_beta: float = _EMPIRICAL_BETA_DEFAULT,
) -> list[tuple[float, float, float]]:
    """Cold-start causally closed ``(r_x, r_h, e_b_cond)`` return triples.

    Pairs the latest closed 5m bars over the lookback window at exactly
    ``horizon_sec`` apart (``<= 600s`` tolerance), skips every Tehran overnight
    span, guards against stale Herat/XAU carry jumps across closures, carries
    a weekend XAUUSD print forward (so XAU variance is never invented while
    the venue is shut) and residualises ``DeltaB`` against
    ``beta_emp * (r_x + r_h)`` exactly like the true-error loader.
    """

    horizon_sec = int(HORIZON_SECONDS.get(str(horizon), 0))
    if ohlcv_db_path is None or horizon_sec <= 0:
        return []
    path = Path(ohlcv_db_path)
    if not path.exists():
        return []
    conn = _open_readonly_sqlite(path)
    if conn is None:
        return []
    origin = int(origin_bar_epoch)
    start = origin - max(int(lookback_days), 1) * 86_400
    carry_start = start - _CARRY_LOOKBACK_SEC
    try:
        ab_epochs, ab_closes = _closed_series(
            conn, ABSHODEH_SERIES, start_epoch=start, end_epoch=origin
        )
        h_epochs, h_closes = _closed_series(
            conn, HERAT_SERIES, start_epoch=carry_start, end_epoch=origin
        )
        x_epochs, x_closes = _closed_series(
            conn, XAU_SERIES, start_epoch=carry_start, end_epoch=origin
        )
    finally:
        conn.close()
    if not ab_epochs or not h_epochs or not x_epochs:
        return []

    triples: list[tuple[float, float, float]] = []
    for index, t0 in enumerate(ab_epochs):
        target = t0 + horizon_sec
        match = bisect.bisect_left(ab_epochs, target)
        if match >= len(ab_epochs):
            continue
        t1 = int(ab_epochs[match])
        if t1 > target + _SETTLE_TOLERANCE_SEC:
            continue
        if t1 > origin:
            continue
        if crosses_tehran_overnight(t0, t1):
            continue
        a0, a1 = ab_closes[index], ab_closes[match]
        x_bar0 = _carried_bar(x_epochs, x_closes, t0)
        x_bar1 = _carried_bar(x_epochs, x_closes, t1)
        h_bar0 = _carried_bar(h_epochs, h_closes, t0)
        h_bar1 = _carried_bar(h_epochs, h_closes, t1)
        if x_bar0 is None or x_bar1 is None or h_bar0 is None or h_bar1 is None:
            continue
        x_ep0, x0 = x_bar0
        x_ep1, x1 = x_bar1
        h_ep0, h0 = h_bar0
        h_ep1, h1 = h_bar1
        # Guard against multi-hour Herat/XAU closure reopen jumps leaking into
        # intraday return triples (e.g. 09:05 Tehran before Herat opens at 09:35).
        if h_ep1 != h_ep0 and (
            (t0 - h_ep0) > _HERAT_FRESH_MAX_AGE_SEC
            or (t1 - h_ep1) > _HERAT_FRESH_MAX_AGE_SEC
        ):
            continue
        if x_ep1 != x_ep0 and (t0 - x_ep0) > _XAU_GAP_MAX_AGE_SEC:
            continue
        r_x = log_return_bps(x0, x1)
        r_h = log_return_bps(h0, h1)
        b0 = log_bubble_bps(a0, x0, h0)
        b1 = log_bubble_bps(a1, x1, h1)
        if r_x is None or r_h is None or b0 is None or b1 is None:
            continue
        delta_b = float(b1) - float(b0)
        e_b_cond = delta_b - float(empirical_beta) * (float(r_x) + float(r_h))
        triple = (float(r_x), float(r_h), e_b_cond)
        if _triple_is_outlier(triple):
            continue
        triples.append(triple)
    return _mean_centre(triples)


# ---------------------------------------------------------------------------
# Deterministic scale-preserving empirical resampler
# ---------------------------------------------------------------------------


def _residual_seed(tick_epoch: int, horizon: str, n_paths: int) -> int:
    """Stable per ``(tick, horizon, N)`` seed for the joint Monte Carlo."""

    token = f"v3_4a|{int(tick_epoch)}|{str(horizon)}|{int(n_paths)}"
    return int.from_bytes(hashlib.sha256(token.encode("utf-8")).digest()[:8], "big")


def _generate_joint_residuals(
    triples: Sequence[tuple[float, float, float]],
    *,
    tick_epoch: int,
    horizon: str,
    n_paths: int,
    target_sigmas: tuple[float, float, float],
    rho_xh: float = 0.0,
    preserve_empirical_scale: bool = False,
) -> list[tuple[float, float, float]]:
    """``N`` deterministic ``(eps_x, eps_h, eps_b)`` draws for one horizon.

    With empirical triples the draw is a scale-preserving bootstrap: each path
    picks a real historical triple so the joint shape (and any XAU-Herat
    co-movement) survives, then each leg is rescaled to the desk's target sigma.
    A leg whose empirical sigma is exactly zero (e.g. a weekend-only sample)
    falls back to an independent Gaussian at the desk sigma, so an **open**
    XAU leg can never have its variance artificially zeroed.

    Without triples the draw is the correlated Gaussian fallback: a 2x2
    Cholesky with ``rho_xh`` (only while ``ME_KINETIC_SHARED`` is active and
    both venues are open) plus an independent conditional bubble residual.
    """

    rng = random.Random(_residual_seed(tick_epoch, horizon, n_paths))
    n = max(int(n_paths), 0)
    if n <= 0:
        return []
    targets = [max(_f(value), 0.0) for value in target_sigmas]
    draws: list[tuple[float, float, float]] = []

    if triples:
        sample = list(triples)
        size = len(sample)
        sigmas = [
            statistics.pstdev([item[leg] for item in sample]) if size >= 2 else 0.0
            for leg in range(3)
        ]
        if preserve_empirical_scale:
            out_sigmas = [
                sigmas[leg] if sigmas[leg] > 1e-6 else targets[leg]
                for leg in range(3)
            ]
        else:
            out_sigmas = list(targets)
        scales = [
            (out_sigmas[leg] / sigmas[leg]) if sigmas[leg] > 1e-6 else 0.0
            for leg in range(3)
        ]
        for _ in range(n):
            base = sample[rng.randrange(size)]
            legs: list[float] = []
            for leg in range(3):
                if sigmas[leg] > 1e-6:
                    legs.append(float(base[leg]) * scales[leg])
                elif out_sigmas[leg] > 1e-6:
                    legs.append(rng.gauss(0.0, out_sigmas[leg]))
                else:
                    legs.append(0.0)
            draws.append((legs[0], legs[1], legs[2]))
        return draws

    rho = _clip(_f(rho_xh), -0.95, 0.95)
    orthogonal = math.sqrt(max(1.0 - rho * rho, 0.0))
    for _ in range(n):
        z_x = rng.gauss(0.0, 1.0)
        z_h = rng.gauss(0.0, 1.0)
        z_b = rng.gauss(0.0, 1.0)
        eps_x = targets[0] * z_x
        eps_h = targets[1] * (rho * z_x + orthogonal * z_h)
        eps_b = targets[2] * z_b
        draws.append((eps_x, eps_h, eps_b))
    return draws


# ---------------------------------------------------------------------------
# Exact path-level distribution & the Phase 4B deterministic shift primitive
# ---------------------------------------------------------------------------


def _probability_triplet(
    paths: Sequence[float], deadband_bps: float
) -> tuple[float, float, float]:
    """Exact non-overlapping ``(prob_up, prob_range, prob_down)`` from paths."""

    n = len(paths)
    if n <= 0:
        return (0.0, 1.0, 0.0)
    band = abs(_f(deadband_bps))
    up_n = sum(1 for value in paths if value > band)
    down_n = sum(1 for value in paths if value < -band)
    prob_up = round(up_n / n, 6)
    prob_down = round(down_n / n, 6)
    if prob_up + prob_down > 1.0:
        if prob_up >= prob_down:
            prob_up = round(1.0 - prob_down, 6)
        else:
            prob_down = round(1.0 - prob_up, 6)
    prob_range = round(max(0.0, 1.0 - prob_up - prob_down), 6)
    return (prob_up, prob_range, prob_down)


def recompute_distribution_from_shifted_paths(
    paths_bps: Sequence[float],
    *,
    shift_bps: float = 0.0,
    deadband_bps: float = 15.0,
    origin_abshodeh_toman: float = 0.0,
    cap_bps: float | None = None,
) -> dict[str, Any]:
    """Shift exact Monte Carlo paths, then recompute coherent quantiles.

    This is the Phase 4B primitive: the 3-agent committee moves the **same**
    paths by one bounded ``shift_bps`` and gets ``P10/P50/P90`` plus
    ``{UP, RANGE, DOWN}`` probabilities with guaranteed path-level parity.
    """

    shift = _f(shift_bps)
    cap = abs(_f(cap_bps)) if cap_bps is not None else 0.0
    shifted: list[float] = []
    for value in paths_bps or ():
        moved = _f(value) + shift
        if cap > 0.0:
            moved = _clip(moved, -cap, cap)
        shifted.append(moved)
    shifted.sort()
    p10 = _quantile_sorted(shifted, 0.10)
    p50 = _quantile_sorted(shifted, 0.50)
    p90 = _quantile_sorted(shifted, 0.90)
    mean_bps = statistics.fmean(shifted) if shifted else 0.0
    std_bps = statistics.pstdev(shifted) if len(shifted) > 1 else 0.0
    prob_up, prob_range, prob_down = _probability_triplet(shifted, deadband_bps)
    origin = max(_f(origin_abshodeh_toman), 0.0)

    def _target(bps: float) -> float:
        if origin <= 0.0:
            return 0.0
        growth = math.exp(float(bps) / 10_000.0)
        if not math.isfinite(growth):
            return 0.0
        return float(origin * growth)

    return {
        "n_paths": int(len(shifted)),
        "shift_bps": round(shift, 6),
        "cap_bps": round(cap, 6) if cap > 0.0 else None,
        "deadband_bps": round(abs(_f(deadband_bps)), 6),
        "p10_bps": p10,
        "p50_bps": p50,
        "p90_bps": p90,
        "mean_bps": mean_bps,
        "std_bps": std_bps,
        "prob_up": prob_up,
        "prob_range": prob_range,
        "prob_down": prob_down,
        "target_p10_toman": _target(p10),
        "target_p50_toman": _target(p50),
        "target_p90_toman": _target(p90),
    }


def recompute_distribution_from_factor_shifts(
    quant_verdict: Any,
    *,
    dxau_bps: float = 0.0,
    dherat_bps: float = 0.0,
    dbubble_bps: float = 0.0,
    dabshodeh_bps: float = 0.0,
    deadband_bps: float,
    origin_abshodeh_toman: float,
    cap_bps: float | None = None,
) -> dict[str, Any]:
    """Factor-channel attribution: shift each desk path, then absorb honestly.

    Unlike the flat Phase 4B :func:`recompute_distribution_from_shifted_paths`,
    a Herat catalyst is applied to the **Herat** leg only and then re-priced
    through the exact per-path conditional bubble response
    (``DeltaB | r_x + r_h``), so the Bubble Desk automatically absorbs it.
    Venue clocks are authoritative: a closed XAU/HERAT leg is forced to zero and
    a closed Tehran horizon zeroes every shift. When the in-memory factor paths
    are absent (dict-only verdicts) the call degrades gracefully to the flat
    shift primitive, so every existing caller stays bit-for-bit identical.
    """

    shift_x = _f(dxau_bps)
    shift_h = _f(dherat_bps)
    shift_b = _f(dbubble_bps)
    shift_a = _f(dabshodeh_bps)
    xau_state = _status_value(quant_verdict, "xau_market_state")
    herat_state = _status_value(quant_verdict, "herat_market_state")
    tehran_state = _status_value(quant_verdict, "tehran_market_state")
    if tehran_state == "CLOSED_FULL_HORIZON":
        shift_x = shift_h = shift_b = shift_a = 0.0
    else:
        if xau_state == "CLOSED_FULL_HORIZON":
            shift_x = 0.0
        if herat_state == "CLOSED_FULL_HORIZON":
            shift_h = 0.0

    paths = tuple(_field(quant_verdict, "paths_bps") or ())
    x_paths = tuple(_field(quant_verdict, "xau_paths_bps") or ())
    h_paths = tuple(_field(quant_verdict, "herat_paths_bps") or ())
    eps_b_draws = tuple(_field(quant_verdict, "eps_b_draws_bps") or ())
    bubble_verdict = _field(quant_verdict, "bubble_verdict_ref")
    deadband = abs(_f(deadband_bps))
    origin = _f(origin_abshodeh_toman)
    cap = float(cap_bps) if cap_bps is not None else None

    base = recompute_distribution_from_shifted_paths(
        paths,
        shift_bps=0.0,
        deadband_bps=deadband,
        origin_abshodeh_toman=origin,
        cap_bps=cap,
    )
    n = len(x_paths)
    factor_paths_available = bool(
        n > 0
        and len(h_paths) == n
        and len(eps_b_draws) == n
    )
    if factor_paths_available:
        rx = [float(value) + shift_x for value in x_paths]
        rh = [float(value) + shift_h for value in h_paths]
        if bubble_verdict is not None:
            delta_means = [
                float(predict_conditional_delta_bubble(bubble_verdict, rx[i] + rh[i])[0])
                for i in range(n)
            ]
            jensen = statistics.fmean(delta_means) - float(
                predict_conditional_delta_bubble(
                    bubble_verdict, statistics.fmean(rx) + statistics.fmean(rh)
                )[0]
            )
            rb = [
                (delta_means[i] - jensen) + float(eps_b_draws[i]) + shift_b
                for i in range(n)
            ]
        else:
            rb = [float(eps_b_draws[i]) + shift_b for i in range(n)]
        shifted_paths = [
            rx[i] + rh[i] + rb[i] + shift_a for i in range(n)
        ]
        distribution = recompute_distribution_from_shifted_paths(
            shifted_paths,
            shift_bps=0.0,
            deadband_bps=deadband,
            origin_abshodeh_toman=origin,
            cap_bps=cap,
        )
        distribution["factor_means_bps"] = {
            "xau_bps": round(statistics.fmean(rx), 3),
            "herat_bps": round(statistics.fmean(rh), 3),
            "parity_bps": round(statistics.fmean([rx[i] + rh[i] for i in range(n)]), 3),
            "delta_bubble_bps": round(statistics.fmean(rb), 3),
            "abshodeh_bps": round(statistics.fmean(shifted_paths), 3),
            "dxau_bps": round(shift_x, 6),
            "dherat_bps": round(shift_h, 6),
            "dbubble_bps": round(shift_b, 6),
            "dabshodeh_bps": round(shift_a, 6),
        }
    else:
        distribution = recompute_distribution_from_shifted_paths(
            paths,
            shift_bps=shift_x + shift_h + shift_b + shift_a,
            deadband_bps=deadband,
            origin_abshodeh_toman=origin,
            cap_bps=cap,
        )
        distribution["factor_means_bps"] = {
            "dxau_bps": round(shift_x, 6),
            "dherat_bps": round(shift_h, 6),
            "dbubble_bps": round(shift_b, 6),
            "dabshodeh_bps": round(shift_a, 6),
            "applied_shift_bps": float(distribution.get("shift_bps", 0.0)),
        }
    distribution["effective_shift_bps"] = round(
        float(distribution["p50_bps"]) - float(base["p50_bps"]), 6
    )
    return distribution


# ---------------------------------------------------------------------------
# Origin Abshodeh resolution, desk conflict and safety helpers
# ---------------------------------------------------------------------------


def _tehran_open_at(epoch: int) -> bool:
    """True when the Tehran bazaar is open on the 5m bucket at ``epoch``."""

    start = int(epoch) - (int(epoch) % _BAR_SEC)
    return (
        classify_horizon_market_state(start, start + _BAR_SEC, "TEHRAN") == "OPEN"
    )


def _resolve_origin_abshodeh_toman(
    layer1_snapshot: Mapping[str, Any] | None,
    ohlcv_db_path: Path | str | None,
    origin_bar_epoch: int,
) -> float:
    """P0 observed origin Abshodeh price (closed 5m bar first, snapshot fallback).

    The canonical clock's ``origin_bar_epoch`` is the latest **closed** 5m bar
    *close* epoch (``bar_epoch + 300 <= origin_bar_epoch <= tick_epoch``), so
    the query filters ``bar_epoch <= origin_bar_epoch - 300`` (never touching an
    in-progress 5m bar) and requires ``origin_bar_epoch - close_epoch <= 1800s``
    while Tehran is open (``<= 4 days`` across a closure). The layer-1 snapshot
    is a last resort used ONLY when there is no DB or no fresh closed bar.
    """

    snapshot = layer1_snapshot if isinstance(layer1_snapshot, Mapping) else {}
    market = snapshot.get("market_snapshot")
    fallback = 0.0
    if isinstance(market, Mapping):
        value = _opt_float(market.get("origin_abshodeh_toman"))
        if value is not None and value > 0.0:
            fallback = float(value)

    conn = _open_readonly_sqlite(ohlcv_db_path)
    if conn is None:
        return fallback
    origin = int(origin_bar_epoch)
    fresh_limit = _HERAT_FRESH_MAX_AGE_SEC if _tehran_open_at(origin) else _CARRY_LOOKBACK_SEC
    row: Any = None
    try:
        row = conn.execute(
            """
            SELECT bar_epoch, close
            FROM rollup_bars
            WHERE timeframe = '5m' AND series_code = ?
              AND bar_epoch <= ?
            ORDER BY bar_epoch DESC
            LIMIT 1
            """,
            (ABSHODEH_SERIES, origin - _BAR_SEC),
        ).fetchone()
    except sqlite3.Error:
        row = None
    finally:
        conn.close()
    if row is not None:
        candidate = _f(row[1])
        close_epoch = int(_f(row[0])) + _BAR_SEC
        if candidate > 0.0 and (origin - close_epoch) <= fresh_limit:
            return float(candidate)
    return fallback


def _desk_conflict_score(
    *,
    xau_bps: float | None,
    herat_bps: float | None,
    bubble_bps: float | None,
) -> float:
    """Normalised ``0..1`` disagreement between active directional components.

    Components weaker than ``4 bps`` carry no directional claim and are
    ignored; the score is ``2 * min(pos, neg) / (pos + neg)`` so fully aligned
    desks read ``0.0`` and perfectly opposing desks read ``1.0``.
    """

    values = [
        float(value)
        for value in (xau_bps, herat_bps, bubble_bps)
        if value is not None and abs(float(value)) >= 4.0
    ]
    if len(values) < 2:
        return 0.0
    positive = sum(value for value in values if value > 0.0)
    negative = sum(-value for value in values if value < 0.0)
    total = positive + negative
    if total <= 0.0:
        return 0.0
    return round(min(1.0, 2.0 * min(positive, negative) / total), 4)


def _active_shield(verdict: Any) -> bool:
    """True when a desk horizon verdict carries an active abstain shield."""

    return _status_value(verdict, "shield_mode") == _SHIELD_ACTIVE or _status_value(
        verdict, "fusion_mode"
    ) == _SHIELD_FUSION


def _paths_sample(paths: Sequence[float], limit: int = _SAMPLE_PATHS_IN_JSON) -> list[float]:
    """Compact deterministic path summary for the published JSON."""

    if not paths:
        return []
    if len(paths) <= limit:
        return [round(float(value), 3) for value in paths]
    step = max(len(paths) // limit, 1)
    sample = [round(float(paths[index]), 3) for index in range(0, len(paths), step)]
    return sample[:limit]


def _base_meta(
    *,
    horizon: str,
    clock: CanonicalHorizonClock,
    tick_epoch: int,
    n_paths: int,
    xau_state: str,
    herat_state: str,
    tehran_state: str,
) -> dict[str, Any]:
    """Audit-first base metadata shared by every horizon verdict."""

    return {
        "experimental_prior": True,
        "llm_authority_enabled": False,
        "mu_micro_removed": True,
        "target_purity_audit": "PURE_QUANT_JOINT_MC_NO_LLM",
        "horizon": str(horizon),
        "tick_epoch": int(tick_epoch),
        "origin_bar_epoch": int(clock.origin_bar_epoch),
        "target_epoch": int(clock.target_epoch),
        "xau_market_state": str(xau_state),
        "herat_market_state": str(herat_state),
        "tehran_market_state": str(tehran_state),
        "crosses_overnight": bool(clock.crosses_overnight),
        "mc_paths": int(n_paths),
    }


def _directional_decision(
    *,
    prob_up: float,
    prob_range: float,
    prob_down: float,
    p50_bps: float,
    deadband_bps: float,
    desk_conflict_score: float,
    priors: Mapping[str, Any],
) -> tuple[str, str, str]:
    """``(decision_state, brain_decision_regime, abstain_reason)``."""

    threshold = _f(priors.get("call_prob_threshold"), 0.45)
    margin = _f(priors.get("call_margin_min"), 0.08)
    flat_threshold = _f(priors.get("flat_conviction_prob_threshold"), 0.50)
    flat_conflict = _f(priors.get("flat_max_desk_conflict"), 0.45)
    if (
        prob_up >= max(prob_range, prob_down)
        and prob_up >= threshold
        and (prob_up - prob_down) >= margin
    ):
        return "CALL_UP", "BRAIN_DIRECTIONAL_CALL", ""
    if (
        prob_down >= max(prob_up, prob_range)
        and prob_down >= threshold
        and (prob_down - prob_up) >= margin
    ):
        return "CALL_DOWN", "BRAIN_DIRECTIONAL_CALL", ""
    if (
        prob_range >= flat_threshold
        and abs(p50_bps) <= abs(deadband_bps)
        and desk_conflict_score <= flat_conflict
    ):
        return "CALL_RANGE", "BRAIN_FLAT_CONVICTION", ""
    if desk_conflict_score > flat_conflict:
        return "ABSTAIN", "BRAIN_ABSTAIN", "HIGH_DESK_CONFLICT"
    return "ABSTAIN", "BRAIN_ABSTAIN", "NO_DIRECTIONAL_EDGE"


def _closed_zero_horizon(
    *,
    horizon: str,
    clock: CanonicalHorizonClock,
    tick_epoch: int,
    origin_abshodeh_toman: float,
    n_paths: int,
    xau_state: str,
    herat_state: str,
) -> Brain4AHorizonVerdict:
    """``TEHRAN_CLOSED_FULL_HORIZON``: identically zero paths, never a band."""

    meta = _base_meta(
        horizon=horizon,
        clock=clock,
        tick_epoch=tick_epoch,
        n_paths=n_paths,
        xau_state=xau_state,
        herat_state=herat_state,
        tehran_state="CLOSED_FULL_HORIZON",
    )
    meta.update(
        {
            "fusion_mode": "CLOSED_ZERO",
            "brain_decision_regime": "BRAIN_STALE_OR_CLOSED",
            "residual_source": "GAUSSIAN_FALLBACK",
            "residual_samples": 0,
            "desk_conflict_score": 0.0,
            "shield_active": False,
            "bazaar_closure_alert": False,
        }
    )
    branch = _branch(
        MASTER_BRAIN_4A_BRANCH_ID,
        horizon,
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
    origin = max(_f(origin_abshodeh_toman), 0.0)
    zeros = {
        "xau_bps": 0.0,
        "herat_bps": 0.0,
        "parity_bps": 0.0,
        "delta_bubble_bps": 0.0,
        "abshodeh_bps": 0.0,
        "max_path_identity_err_bps": 0.0,
    }
    return Brain4AHorizonVerdict(
        tick_epoch=int(tick_epoch),
        horizon=str(horizon),
        origin_bar_epoch=int(clock.origin_bar_epoch),
        target_epoch=int(clock.target_epoch),
        origin_abshodeh_toman=float(origin),
        xau_market_state=str(xau_state),
        herat_market_state=str(herat_state),
        tehran_market_state="CLOSED_FULL_HORIZON",
        crosses_overnight=bool(clock.crosses_overnight),
        status="MARKET_CLOSED",
        fusion_mode="CLOSED_ZERO",
        brain_decision_regime="BRAIN_STALE_OR_CLOSED",
        residual_source="GAUSSIAN_FALLBACK",
        residual_samples=0,
        mc_paths=int(n_paths),
        quant_branch=branch,
        target_p10_toman=float(origin),
        target_p50_toman=float(origin),
        target_p90_toman=float(origin),
        factor_means_bps=zeros,
        desk_conflict_score=0.0,
        shared_drivers=[],
        shield_active=False,
        bazaar_closure_alert=False,
        abshodeh_paths_sample=[0.0] * min(int(n_paths), _SAMPLE_PATHS_IN_JSON),
        meta=meta,
        paths_bps=tuple(0.0 for _ in range(max(int(n_paths), 0))),
    )


def _unavailable_horizon(
    *,
    horizon: str,
    clock: CanonicalHorizonClock,
    tick_epoch: int,
    n_paths: int,
    xau_state: str,
    herat_state: str,
    tehran_state: str,
    reason: str,
) -> Brain4AHorizonVerdict:
    """Explicitly degraded horizon: no numbers, no silent zero-variance band."""

    meta = _base_meta(
        horizon=horizon,
        clock=clock,
        tick_epoch=tick_epoch,
        n_paths=n_paths,
        xau_state=xau_state,
        herat_state=herat_state,
        tehran_state=tehran_state,
    )
    meta.update(
        {
            "fusion_mode": "UNAVAILABLE",
            "brain_decision_regime": "BRAIN_ABSTAIN",
            "residual_source": "GAUSSIAN_FALLBACK",
            "residual_samples": 0,
            "desk_conflict_score": 0.0,
            "shield_active": False,
            "bazaar_closure_alert": False,
        }
    )
    branch = _unavailable(MASTER_BRAIN_4A_BRANCH_ID, horizon, reason, meta=meta)
    zeros = {
        "xau_bps": 0.0,
        "herat_bps": 0.0,
        "parity_bps": 0.0,
        "delta_bubble_bps": 0.0,
        "abshodeh_bps": 0.0,
        "max_path_identity_err_bps": 0.0,
    }
    return Brain4AHorizonVerdict(
        tick_epoch=int(tick_epoch),
        horizon=str(horizon),
        origin_bar_epoch=int(clock.origin_bar_epoch),
        target_epoch=int(clock.target_epoch),
        origin_abshodeh_toman=0.0,
        xau_market_state=str(xau_state),
        herat_market_state=str(herat_state),
        tehran_market_state=str(tehran_state),
        crosses_overnight=bool(clock.crosses_overnight),
        status="UNAVAILABLE",
        fusion_mode="UNAVAILABLE",
        brain_decision_regime="BRAIN_ABSTAIN",
        residual_source="GAUSSIAN_FALLBACK",
        residual_samples=0,
        mc_paths=int(n_paths),
        quant_branch=branch,
        target_p10_toman=None,
        target_p50_toman=None,
        target_p90_toman=None,
        factor_means_bps=zeros,
        desk_conflict_score=0.0,
        shared_drivers=[],
        shield_active=False,
        bazaar_closure_alert=False,
        abshodeh_paths_sample=[],
        meta=meta,
        paths_bps=(),
    )


# ---------------------------------------------------------------------------
# Per-horizon joint Monte Carlo synthesis
# ---------------------------------------------------------------------------


def _synthesize_horizon(
    *,
    horizon: str,
    clock: CanonicalHorizonClock,
    tick_epoch: int,
    origin_abshodeh_toman: float,
    xau_synthesis: Any,
    herat_synthesis: Any,
    bubble_synthesis: Any,
    ohlcv_db_path: Path | str | None,
    eval_ledger_db_path: Path | str | None,
    priors: Mapping[str, Any],
) -> Brain4AHorizonVerdict:
    """One horizon: gates -> residual ladder -> exact paths -> decision."""

    key = str(horizon)
    tick = int(tick_epoch)
    origin = max(_f(origin_abshodeh_toman), 0.0)
    n_paths = max(int(_f(priors.get("mc_paths"), 500)), 1)
    deadband = _deadband_for(key)
    cap_prior = _prior_map(priors, "abshodeh_cap_bps").get(key)
    cap_bps = float(cap_prior) if cap_prior is not None and cap_prior > 0.0 else None

    xau_state = _desk_state(clock, "xau_state", "XAU")
    herat_state = _desk_state(clock, "herat_state", "HERAT")
    tehran_state = _desk_state(clock, "tehran_state", "TEHRAN")
    xau_open = xau_state != "CLOSED_FULL_HORIZON"
    herat_open = herat_state != "CLOSED_FULL_HORIZON"

    # ---- Safety gate 0: no valid origin price -> never synthesise a band ----
    if origin <= 0.0:
        return _unavailable_horizon(
            horizon=key,
            clock=clock,
            tick_epoch=tick,
            n_paths=n_paths,
            xau_state=xau_state,
            herat_state=herat_state,
            tehran_state=tehran_state,
            reason="ORIGIN_PRICE_UNAVAILABLE",
        )

    bubble_verdict = _horizon_verdict(bubble_synthesis, key)
    herat_verdict = _horizon_verdict(herat_synthesis, key)
    xau_verdict = _horizon_verdict(xau_synthesis, key)
    offer_branch = _field(bubble_verdict, "offer_session_branch")
    offer_available = bool(_field(offer_branch, "available", False))
    xau_mu, xau_sigma, xau_usable = _desk_component(
        xau_synthesis, key, market_open=xau_open
    )
    herat_mu, herat_sigma, herat_usable = _desk_component(
        herat_synthesis, key, market_open=herat_open
    )

    # ---- Safety gate 1: Tehran closed for the whole horizon --------------
    if tehran_state == "CLOSED_FULL_HORIZON":
        return _closed_zero_horizon(
            horizon=key,
            clock=clock,
            tick_epoch=tick,
            origin_abshodeh_toman=origin,
            n_paths=n_paths,
            xau_state=xau_state,
            herat_state=herat_state,
        )

    # ---- Safety gate 2: no usable structural input at all ----------------
    if (bubble_verdict is None or not offer_available) and not (
        xau_usable or herat_usable
    ):
        return _unavailable_horizon(
            horizon=key,
            clock=clock,
            tick_epoch=tick,
            n_paths=n_paths,
            xau_state=xau_state,
            herat_state=herat_state,
            tehran_state=tehran_state,
            reason="MASTER_BRAIN_INPUTS_UNAVAILABLE",
        )

    shared_drivers = [
        str(item) for item in (_field(herat_verdict, "shared_drivers") or [])
    ]
    # ---- Safety gate 2B: an OPEN desk with no usable structural input ------
    # A missing open desk must never contribute a ZERO sigma leg (that would
    # hide the outage inside a falsely narrow band); it contributes a
    # conservative fallback-uncertainty leg and forces an explicit abstain.
    bubble_missing = bubble_verdict is None or not offer_available
    missing_open_desks: list[str] = []
    if xau_open and not xau_usable:
        missing_open_desks.append("XAU")
    if herat_open and not herat_usable:
        missing_open_desks.append("HERAT")
    if tehran_state != "CLOSED_FULL_HORIZON" and bubble_missing:
        missing_open_desks.append("BUBBLE")
    xau_missing = xau_open and not xau_usable
    herat_missing = herat_open and not herat_usable
    curve_raw = _field(bubble_verdict, "conditional_response_curve")
    curve = dict(curve_raw) if isinstance(curve_raw, Mapping) else {}
    beta_emp = _clip(
        _f(curve.get("empirical_beta"), _EMPIRICAL_BETA_DEFAULT), -0.85, -0.05
    )
    _, bubble_sigma_raw = predict_conditional_delta_bubble(bubble_verdict, 0.0)
    bubble_sigma = max(_f(bubble_sigma_raw), 1.0)
    bubble_uncond = _field(offer_branch, "p50_bps") if offer_available else None
    if bubble_uncond is None and offer_available:
        bubble_uncond = _field(_field(offer_branch, "meta") or {}, "uncond_p50_bps")
    conflict = _desk_conflict_score(
        xau_bps=xau_mu if xau_usable else None,
        herat_bps=herat_mu if herat_usable else None,
        bubble_bps=(
            _f(bubble_uncond) if (offer_available and bubble_uncond is not None) else None
        ),
    )
    bazaar_alert = bool(_field(bubble_verdict, "bazaar_closure_alert")) or bool(
        _field(herat_verdict, "bazaar_closure_alert")
    )
    bubble_shielded = _active_shield(bubble_verdict)
    xau_shielded = xau_open and _active_shield(xau_verdict)
    herat_shielded = herat_open and _active_shield(herat_verdict)
    shield_active = bubble_shielded or xau_shielded or herat_shielded
    shield_reason = ""
    if bubble_shielded:
        shield_reason = str(_field(offer_branch, "abstain_reason") or "")
    if not shield_reason and xau_shielded:
        shield_reason = str(
            _field(_field(xau_verdict, "fused_branch"), "abstain_reason") or ""
        )
    if not shield_reason and herat_shielded:
        shield_reason = str(
            _field(_field(herat_verdict, "fused_branch"), "abstain_reason") or ""
        )
    if not shield_reason:
        shield_reason = "PRE_EVENT_VOLATILITY_SHIELD"

    # ---- Honest residual ladder: TRUE -> COLD_START -> GAUSSIAN ----------
    min_true = max(int(_f(priors.get("min_true_error_samples"), 36)), 1)
    min_cold = max(int(_f(priors.get("min_cold_start_samples"), 24)), 1)
    true_triples = load_true_desk_error_triples(
        eval_ledger_db_path,
        origin_bar_epoch=int(clock.origin_bar_epoch),
        horizon=key,
        lookback_days=int(_f(priors.get("true_error_lookback_days"), 45)),
        empirical_beta=beta_emp,
    )
    triples: list[tuple[float, float, float]] = []
    if len(true_triples) >= min_true:
        residual_source = "TRUE_DESK_FORECAST_ERROR"
        triples = true_triples
    else:
        cold_triples = load_cold_start_return_triples(
            ohlcv_db_path,
            origin_bar_epoch=int(clock.origin_bar_epoch),
            horizon=key,
            lookback_days=int(_f(priors.get("cold_start_lookback_days"), 14)),
            empirical_beta=beta_emp,
        )
        if len(cold_triples) >= min_cold:
            residual_source = "COLD_START_RETURN_PROXY"
            triples = cold_triples
        else:
            residual_source = "GAUSSIAN_FALLBACK"
            triples = []
    residual_samples = int(len(triples))
    if len(triples) >= 2:
        emp_sigmas = {
            "xau": round(statistics.pstdev([item[0] for item in triples]), 3),
            "herat": round(statistics.pstdev([item[1] for item in triples]), 3),
            "delta_bubble": round(
                statistics.pstdev([item[2] for item in triples]), 3
            ),
        }
    else:
        emp_sigmas = {"xau": 0.0, "herat": 0.0, "delta_bubble": 0.0}

    # A missing OPEN leg gets a conservative fallback uncertainty instead of a
    # dishonest 0.0 sigma: the live empirical error sigma when it exists, else
    # the structural prior for this horizon.
    missing_xau_sigma = (
        emp_sigmas["xau"]
        if emp_sigmas["xau"] > 0.0
        else _MISSING_OPEN_SIGMA_BPS["xau"].get(key, 26.0)
    )
    missing_herat_sigma = (
        emp_sigmas["herat"]
        if emp_sigmas["herat"] > 0.0
        else _MISSING_OPEN_SIGMA_BPS["herat"].get(key, 32.0)
    )
    target_sigmas = (
        xau_sigma if xau_usable else (missing_xau_sigma if xau_missing else 0.0),
        herat_sigma if herat_usable else (missing_herat_sigma if herat_missing else 0.0),
        bubble_sigma,
    )
    rho_xh = 0.0
    if "ME_KINETIC_SHARED" in shared_drivers and xau_usable and herat_usable:
        rho_xh = _f(priors.get("me_kinetic_shared_rho_xh"), 0.25)
    # Rescale the empirical joint copula/tail draws to the desks' live
    # conditional sigmas so regime volatility, shield widening (1.35x),
    # reopen-gap sigma and CLOSES_MID_HORIZON scaling are always respected.
    residuals = _generate_joint_residuals(
        triples,
        tick_epoch=tick,
        horizon=key,
        n_paths=n_paths,
        target_sigmas=target_sigmas,
        rho_xh=rho_xh,
        preserve_empirical_scale=False,
    )
    # A missing open desk carries zero directional information: centre its
    # residual draws at exactly 0.0 so only its honest uncertainty fan shows.
    if xau_missing and residuals:
        mean_draw = statistics.fmean(item[0] for item in residuals)
        residuals = [(item[0] - mean_draw, item[1], item[2]) for item in residuals]
    if herat_missing and residuals:
        mean_draw = statistics.fmean(item[1] for item in residuals)
        residuals = [(item[0], item[1] - mean_draw, item[2]) for item in residuals]

    # ---- Exact path-level identity r_A = r_X + r_H + DeltaB ---------------
    xau_paths: list[float] = []
    herat_paths: list[float] = []
    parity_paths: list[float] = []
    raw_delta_means: list[float] = []
    eps_b_draws: list[float] = []
    for eps_x, eps_h, eps_b in residuals:
        r_x = 0.0 if not (xau_usable or xau_missing) else xau_mu + float(eps_x)
        r_h = 0.0 if not (herat_usable or herat_missing) else herat_mu + float(eps_h)
        parity = r_x + r_h
        if bubble_missing:
            # No offer/curve authority: zero conditional absorption, the leg is
            # pure fallback uncertainty (``bubble_sigma``) around a 0 mean.
            delta_mean = 0.0
        else:
            delta_mean, _ = predict_conditional_delta_bubble(bubble_verdict, parity)
        xau_paths.append(r_x)
        herat_paths.append(r_h)
        parity_paths.append(parity)
        raw_delta_means.append(float(delta_mean))
        eps_b_draws.append(float(eps_b))

    expected_parity_mean = (
        (0.0 if not xau_usable else float(xau_mu))
        + (0.0 if not herat_usable else float(herat_mu))
    )
    if bubble_missing:
        target_delta_mean = 0.0
    else:
        target_delta_mean, _ = predict_conditional_delta_bubble(
            bubble_verdict, expected_parity_mean
        )
    jensen_correction = (
        (statistics.fmean(raw_delta_means) - float(target_delta_mean))
        if raw_delta_means
        else 0.0
    )

    paths: list[float] = []
    bubble_paths: list[float] = []
    max_identity_err = 0.0
    for r_x, r_h, d_mean, eps_b in zip(
        xau_paths, herat_paths, raw_delta_means, eps_b_draws
    ):
        r_b = (d_mean - jensen_correction) + eps_b
        r_a = r_x + r_h + r_b
        max_identity_err = max(max_identity_err, abs(r_a - (r_x + r_h + r_b)))
        bubble_paths.append(r_b)
        paths.append(r_a)

    def _mean(values: Sequence[float]) -> float:
        return round(statistics.fmean(values), 3) if values else 0.0

    factor_means = {
        "xau_bps": _mean(xau_paths),
        "herat_bps": _mean(herat_paths),
        "parity_bps": _mean(parity_paths),
        "delta_bubble_bps": _mean(bubble_paths),
        "abshodeh_bps": _mean(paths),
        "max_path_identity_err_bps": round(max_identity_err, 9),
    }
    distribution = recompute_distribution_from_shifted_paths(
        paths,
        shift_bps=0.0,
        deadband_bps=deadband,
        origin_abshodeh_toman=origin,
        cap_bps=cap_bps,
    )
    p10 = round(float(distribution["p10_bps"]), 3)
    p50 = round(float(distribution["p50_bps"]), 3)
    p90 = round(float(distribution["p90_bps"]), 3)
    prob_up = float(distribution["prob_up"])
    prob_range = float(distribution["prob_range"])
    prob_down = float(distribution["prob_down"])
    std_bps = float(distribution["std_bps"])

    def _toman(bps: float) -> float:
        if origin <= 0.0:
            return 0.0
        growth = math.exp(float(bps) / 10_000.0)
        return float(origin * growth) if math.isfinite(growth) else 0.0

    # ---- Fusion mode + safety overrides (values always stay coherent) ------
    if not xau_open and not herat_open:
        fusion_mode = "DOMESTIC_BUBBLE_ONLY_MC"
    else:
        fusion_mode = "QUANT_CORE_JOINT_MC"

    if missing_open_desks:
        # An open desk went missing mid-tick: publish the honest uncertainty fan
        # but never a directional call on top of an incomplete desk set.
        fusion_mode = "DEGRADED_OPEN_DESK_ABSTAIN"
        decision_state = "ABSTAIN"
        brain_decision_regime = "BRAIN_ABSTAIN"
        abstain_reason = "OPEN_DESK_UNAVAILABLE:" + ",".join(missing_open_desks)
    elif bazaar_alert:
        fusion_mode = "BAZAAR_CLOSURE_ABSTAIN"
        decision_state = "ABSTAIN"
        brain_decision_regime = "BRAIN_STALE_OR_CLOSED"
        abstain_reason = "BAZAAR_CLOSURE_ALERT"
    elif shield_active:
        fusion_mode = "SHIELD_ABSTAIN"
        decision_state = "ABSTAIN"
        brain_decision_regime = "BRAIN_ABSTAIN"
        abstain_reason = shield_reason
    elif tehran_state == "REOPENS_MID_HORIZON":
        fusion_mode = "REOPEN_GAP_GUARD"
        sigma_ref = max(std_bps, 1.0)
        needed = _f(priors.get("reopen_call_z_threshold"), 1.0) * sigma_ref
        if abs(p50) >= needed:
            decision_state, brain_decision_regime, abstain_reason = (
                _directional_decision(
                    prob_up=prob_up,
                    prob_range=prob_range,
                    prob_down=prob_down,
                    p50_bps=p50,
                    deadband_bps=deadband,
                    desk_conflict_score=conflict,
                    priors=priors,
                )
            )
            if decision_state == "ABSTAIN" and abstain_reason == "NO_DIRECTIONAL_EDGE":
                abstain_reason = "TEHRAN_REOPENS_MID_HORIZON_GAP_RISK"
        else:
            decision_state = "ABSTAIN"
            brain_decision_regime = "BRAIN_ABSTAIN"
            abstain_reason = "TEHRAN_REOPENS_MID_HORIZON_GAP_RISK"
    else:
        decision_state, brain_decision_regime, abstain_reason = (
            _directional_decision(
                prob_up=prob_up,
                prob_range=prob_range,
                prob_down=prob_down,
                p50_bps=p50,
                deadband_bps=deadband,
                desk_conflict_score=conflict,
                priors=priors,
            )
        )


    shrink_s = _clip(
        _prior_map(priors, "abstain_mean_shrinkage").get(key, 1.0), 0.10, 1.0
    )
    max_factor_mult = _f(priors.get("abstain_shrink_max_factor_mult"), 1.5)
    strong_factor = max(
        abs(xau_mu) if xau_usable else 0.0,
        abs(herat_mu) if herat_usable else 0.0,
    ) > max_factor_mult * abs(deadband)
    abstain_mean_damped = False
    applied_shrinkage = 1.0
    if (
        decision_state in ("ABSTAIN", "CALL_RANGE")
        and shrink_s < 1.0
        and not strong_factor
        and paths
    ):
        drop = 1.0 - shrink_s
        mean_x = statistics.fmean(xau_paths) if xau_usable and xau_paths else 0.0
        mean_h = statistics.fmean(herat_paths) if herat_usable and herat_paths else 0.0
        mean_b = statistics.fmean(bubble_paths) if bubble_paths else 0.0
        if xau_usable:
            xau_paths = [val - drop * mean_x for val in xau_paths]
        if herat_usable:
            herat_paths = [val - drop * mean_h for val in herat_paths]
        bubble_paths = [val - drop * mean_b for val in bubble_paths]
        parity_paths = [rx + rh for rx, rh in zip(xau_paths, herat_paths)]
        paths = [
            rx + rh + rb for rx, rh, rb in zip(xau_paths, herat_paths, bubble_paths)
        ]
        max_identity_err = max(
            (
                abs(ra - (rx + rh + rb))
                for ra, rx, rh, rb in zip(paths, xau_paths, herat_paths, bubble_paths)
            ),
            default=0.0,
        )
        factor_means = {
            "xau_bps": _mean(xau_paths),
            "herat_bps": _mean(herat_paths),
            "parity_bps": _mean(parity_paths),
            "delta_bubble_bps": _mean(bubble_paths),
            "abshodeh_bps": _mean(paths),
            "max_path_identity_err_bps": round(max_identity_err, 9),
        }
        distribution = recompute_distribution_from_shifted_paths(
            paths,
            shift_bps=0.0,
            deadband_bps=deadband,
            origin_abshodeh_toman=origin,
            cap_bps=cap_bps,
        )
        p10 = round(float(distribution["p10_bps"]), 3)
        p50 = round(float(distribution["p50_bps"]), 3)
        p90 = round(float(distribution["p90_bps"]), 3)
        prob_up = float(distribution["prob_up"])
        prob_range = float(distribution["prob_range"])
        prob_down = float(distribution["prob_down"])
        std_bps = float(distribution["std_bps"])
        abstain_mean_damped = True
        applied_shrinkage = round(float(shrink_s), 4)

    bubble_usable = bool(bubble_verdict is not None and offer_available)
    horizon_status = (
        "OK"
        if bubble_usable
        and (not xau_open or xau_usable)
        and (not herat_open or herat_usable)
        else "DEGRADED"
    )

    meta = _base_meta(
        horizon=key,
        clock=clock,
        tick_epoch=tick,
        n_paths=n_paths,
        xau_state=xau_state,
        herat_state=herat_state,
        tehran_state=tehran_state,
    )
    meta.update(
        {
            "fusion_mode": str(fusion_mode),
            "brain_decision_regime": str(brain_decision_regime),
            "residual_source": str(residual_source),
            "residual_samples": int(residual_samples),
            "empirical_beta": round(float(beta_emp), 4),
            "desk_conflict_score": float(conflict),
            "shared_drivers": list(shared_drivers),
            "shield_active": bool(shield_active),
            "bazaar_closure_alert": bool(bazaar_alert),
            "deadband_bps": float(deadband),
            "cap_bps": None if cap_bps is None else float(cap_bps),
            "factor_means_bps": dict(factor_means),
            "factor_sigmas_bps": {
                "xau": round(target_sigmas[0], 3),
                "herat": round(target_sigmas[1], 3),
                "delta_bubble": round(target_sigmas[2], 3),
            },
            "empirical_residual_sigmas_bps": dict(emp_sigmas),
            "jensen_delta_bubble_correction_bps": round(float(jensen_correction), 4),
            "abstain_mean_damped": bool(abstain_mean_damped),
            "abstain_mean_shrinkage": float(applied_shrinkage),
            "xau_component_usable": bool(xau_usable),
            "herat_component_usable": bool(herat_usable),
            "bubble_component_usable": bool(bubble_usable),
            "missing_open_desks": list(missing_open_desks),
        }
    )

    branch = _branch(
        MASTER_BRAIN_4A_BRANCH_ID,
        key,
        available=True,
        p10=p10,
        p50=p50,
        p90=p90,
        prob_up=prob_up,
        prob_range=prob_range,
        prob_down=prob_down,
        confidence=_clip(max(prob_up, prob_range, prob_down), 0.0, 0.95),
        decision_state=decision_state,
        abstain_reason=abstain_reason,
        meta=meta,
    )
    return Brain4AHorizonVerdict(
        tick_epoch=tick,
        horizon=key,
        origin_bar_epoch=int(clock.origin_bar_epoch),
        target_epoch=int(clock.target_epoch),
        origin_abshodeh_toman=float(origin),
        xau_market_state=str(xau_state),
        herat_market_state=str(herat_state),
        tehran_market_state=str(tehran_state),
        crosses_overnight=bool(clock.crosses_overnight),
        status=str(horizon_status),
        fusion_mode=str(fusion_mode),
        brain_decision_regime=str(brain_decision_regime),
        residual_source=str(residual_source),
        residual_samples=int(residual_samples),
        mc_paths=int(n_paths),
        quant_branch=branch,
        target_p10_toman=_toman(p10),
        target_p50_toman=_toman(p50),
        target_p90_toman=_toman(p90),
        factor_means_bps=dict(factor_means),
        desk_conflict_score=float(conflict),
        shared_drivers=list(shared_drivers),
        shield_active=bool(shield_active),
        bazaar_closure_alert=bool(bazaar_alert),
        abshodeh_paths_sample=_paths_sample(paths),
        meta=meta,
        paths_bps=tuple(paths),
        xau_paths_bps=tuple(xau_paths),
        herat_paths_bps=tuple(herat_paths),
        eps_b_draws_bps=tuple(eps_b_draws),
        bubble_verdict_ref=bubble_verdict,
    )


# ---------------------------------------------------------------------------
# High-level entry points
# ---------------------------------------------------------------------------


def synthesize_master_brain_4a(
    *,
    xau_synthesis: Any,
    herat_synthesis: Any,
    bubble_synthesis: Any,
    tick_epoch: int,
    clocks: Mapping[str, Any] | None = None,
    layer1_snapshot: Mapping[str, Any] | None = None,
    ohlcv_db_path: Path | str | None = None,
    eval_ledger_db_path: Path | str | None = None,
    priors: Mapping[str, Any] | None = None,
) -> MasterBrain4ASynthesis:
    """Synthesise all 3 ``quant_core_4a`` horizons on the shared canonical clock.

    Every input desk synthesis and clock is treated as strictly read-only; the
    brain only returns its own numbers and never touches V2/P2 artifacts.
    """

    tick = int(tick_epoch)
    resolved_priors = resolve_master_brain_4a_priors(priors)
    resolved_clocks = normalise_canonical_clocks(
        clocks, tick_epoch=tick, ohlcv_db_path=ohlcv_db_path
    )
    if resolved_clocks:
        origin_bar_epoch = int(
            next(iter(resolved_clocks.values())).origin_bar_epoch
        )
    else:
        origin_bar_epoch = tick
    origin = _resolve_origin_abshodeh_toman(
        layer1_snapshot, ohlcv_db_path, origin_bar_epoch
    )

    verdicts: dict[str, Brain4AHorizonVerdict] = {}
    for horizon in POD_HORIZONS:
        clock = resolved_clocks.get(horizon)
        if clock is None:
            continue
        verdicts[horizon] = _synthesize_horizon(
            horizon=horizon,
            clock=clock,
            tick_epoch=tick,
            origin_abshodeh_toman=origin,
            xau_synthesis=xau_synthesis,
            herat_synthesis=herat_synthesis,
            bubble_synthesis=bubble_synthesis,
            ohlcv_db_path=ohlcv_db_path,
            eval_ledger_db_path=eval_ledger_db_path,
            priors=resolved_priors,
        )

    return MasterBrain4ASynthesis(
        schema_version=MASTER_BRAIN_4A_SCHEMA_VERSION,
        tick_epoch=tick,
        generated_utc=epoch_to_utc_iso(tick) or utc_now_iso(),
        origin_abshodeh_toman=float(origin),
        horizons=verdicts,
        llm_authority_enabled=False,
        mu_micro_removed=True,
        experimental_priors=dict(resolved_priors),
    )


def run_master_brain_4a_cycle(
    *,
    xau_synthesis: Any,
    herat_synthesis: Any,
    bubble_synthesis: Any,
    tick_epoch: int,
    clocks: Mapping[str, Any] | None = None,
    layer1_snapshot: Mapping[str, Any] | None = None,
    ohlcv_db_path: Path | str = DEFAULT_OHLCV_DB,
    eval_ledger_db_path: Path | str = DEFAULT_V3_EVAL_LEDGER_DB,
    latest_json_path: Path | str = DEFAULT_MASTER_BRAIN_4A_LATEST_JSON,
    priors: Mapping[str, Any] | None = None,
) -> tuple[MasterBrain4ASynthesis, list[BranchPrediction]]:
    """Synthesise all 3 horizons, atomically publish, and return the branches.

    The returned branch list is ready for
    ``run_eval_ledger_cycle(..., extra_branches=...)`` so ``quant_core_4a`` is
    logged on the exact same canonical clock as the three domain desks.
    """

    synthesis = synthesize_master_brain_4a(
        xau_synthesis=xau_synthesis,
        herat_synthesis=herat_synthesis,
        bubble_synthesis=bubble_synthesis,
        tick_epoch=tick_epoch,
        clocks=clocks,
        layer1_snapshot=layer1_snapshot,
        ohlcv_db_path=ohlcv_db_path,
        eval_ledger_db_path=eval_ledger_db_path,
        priors=priors,
    )
    try:
        _write_json_atomic(latest_json_path, synthesis.to_dict())
    except OSError:
        pass
    return synthesis, synthesis.all_branch_predictions()

