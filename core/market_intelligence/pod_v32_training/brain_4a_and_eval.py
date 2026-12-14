"""Coherent 4A trajectory engine, memory calibration, TTM challenger and evaluation.

The vectorized path engine reproduces ``pod_v32.sim_4a`` exactly and is
cross-checked against the hardened ``simulate_trajectory_ensemble`` and
``run_4a_trajectory_cycle`` implementations.  Evaluation reuses the real
``pod_v32.stage5_release`` audit helpers and never mutates a live file.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable, Mapping, Sequence

import numpy as np

from core.market_intelligence.pod_v32.clock_calendar import TEHRAN_TZ
from core.market_intelligence.pod_v32.sim_4a import (
    HORIZON_STEP_INDEX,
    STEP_SECONDS,
    STEPS_PER_TRAJECTORY,
    ConditionalBubbleCurve,
    LatentInnovations,
    OriginPrices,
    VenueStepMasks,
    simulate_trajectory_ensemble,
)
from core.market_intelligence.pod_v32.wave2_memory_cal import (
    CalibrationRow,
    FrozenCalibrationFit,
    StagedSessionCalibrator,
)

from .dataset_builder import AnchorRow

QUANTILE_KEYS: tuple[str, ...] = ("P10", "P25", "P50", "P75", "P90")
QUANTILE_LEVELS: tuple[float, ...] = (0.10, 0.25, 0.50, 0.75, 0.90)


# ---------------------------------------------------------------------------
# Conditional bubble curve (causal)
# ---------------------------------------------------------------------------
def _slope(par: np.ndarray, delta: np.ndarray, sign: int) -> float:
    mask = (par * sign) > 5.0
    if int(mask.sum()) < 20:
        return -0.10
    x = par[mask]
    y = delta[mask]
    denominator = float(np.sum(x * x))
    if denominator <= 1e-12:
        return -0.10
    slope = float(np.sum(x * y) / denominator)
    return float(np.clip(slope, -0.85, -0.05))


def fit_conditional_bubble_curve(
    rows: Sequence[AnchorRow], *, fit_cutoff_epoch: int
) -> ConditionalBubbleCurve:
    """Fit ``Delta B ~ r_parity`` with a conservative shrinkage band."""

    usable = [
        row
        for row in rows
        if row.target_close_epoch <= int(fit_cutoff_epoch)
        and row.label_available_epoch <= int(fit_cutoff_epoch)
    ]
    if not usable:
        return ConditionalBubbleCurve(
            flat_p50_bps=0.0, beta_up=-0.10, beta_down=-0.10
        )
    par = np.asarray([row.r_x_bps + row.r_h_bps for row in usable], dtype=np.float64)
    delta = np.asarray([row.delta_b_bps for row in usable], dtype=np.float64)
    flat_mask = np.abs(par) <= 5.0
    flat = float(np.median(delta[flat_mask])) if bool(flat_mask.any()) else float(np.median(delta))
    beta_up = _slope(par, delta, 1)
    beta_down = _slope(par, delta, -1)
    return ConditionalBubbleCurve(
        flat_p50_bps=float(np.clip(flat, -20.0, 20.0)),
        beta_up=beta_up,
        beta_down=beta_down,
        fitted_evidence_ids=tuple(sorted({row.tehran_session_id for row in usable})),
    )


# ---------------------------------------------------------------------------
# Shared-latent historical innovations
# ---------------------------------------------------------------------------
def sample_historical_innovations(
    pool: Mapping[str, np.ndarray],
    *,
    n_paths: int,
    steps: int = STEPS_PER_TRAJECTORY,
    seed: int = 0,
    sigma_x_bps: float = 20.0,
    sigma_h_bps: float = 20.0,
    sigma_b_bps: float = 20.0,
    masks: VenueStepMasks | None = None,
    curve: ConditionalBubbleCurve | None = None,
) -> LatentInnovations:
    """Sample shared 48-step blocks from causal 5m factor innovations.

    When ``curve`` is provided in ``HISTORICAL_BLOCK`` mode, historical ``eps_b``
    increments are orthogonalized against ``curve.absorption_only`` so that
    re-applying the conditional absorption curve inside ``simulate_trajectory``
    never double-absorbs the same historical parity move.
    """

    if n_paths <= 0:
        raise ValueError("n_paths must be > 0")
    rng = np.random.default_rng(int(seed))
    channels: dict[str, np.ndarray] = {}
    for name in ("r_x", "r_h", "eps_b"):
        values = np.asarray(pool.get(name, np.zeros(0)), dtype=np.float64)
        values = values[np.isfinite(values)]
        channels[name] = values
    count = min((len(values) for values in channels.values()), default=0)
    per_step_sigma = {
        "r_x": max(float(sigma_x_bps), 0.0) / math.sqrt(steps),
        "r_h": max(float(sigma_h_bps), 0.0) / math.sqrt(steps),
        "eps_b": max(float(sigma_b_bps), 0.0) / math.sqrt(steps),
    }
    if count < steps:
        matrix = {
            name: rng.standard_normal((n_paths, steps)) * per_step_sigma[name]
            for name in ("r_x", "r_h", "eps_b")
        }
        mode = "GAUSSIAN_FALLBACK"
    else:
        starts = rng.integers(0, count - steps + 1, size=n_paths)
        matrix = {}
        for name in ("r_x", "r_h", "eps_b"):
            values = channels[name]
            raw_sigma = float(np.std(values)) if len(values) > 1 else 0.0
            blocks = np.stack([values[start : start + steps] for start in starts])
            if raw_sigma > 1e-9:
                blocks = blocks / raw_sigma * per_step_sigma[name]
            else:
                blocks = blocks * 0.0
            matrix[name] = blocks
        mode = "HISTORICAL_BLOCK"
    if (
        mode == "HISTORICAL_BLOCK"
        and curve is not None
        and (curve.beta_up != 0.0 or curve.beta_down != 0.0)
    ):
        if masks is not None:
            xau_open_m = np.asarray(masks.xau_open, dtype=bool)
            herat_open_m = np.asarray(masks.herat_open, dtype=bool)
            tehran_open_m = np.asarray(masks.tehran_open, dtype=bool)
            jumps_x = set(masks.reopen_steps("XAU"))
            jumps_h = set(masks.reopen_steps("HERAT"))
            rx_eff = np.where(
                np.asarray([xau_open_m[s] or s in jumps_x for s in range(steps)])[None, :],
                matrix["r_x"],
                0.0,
            )
            rh_eff = np.where(
                np.asarray([herat_open_m[s] or s in jumps_h for s in range(steps)])[None, :],
                matrix["r_h"],
                0.0,
            )
            inc = np.where(tehran_open_m[None, :], rx_eff + rh_eff, 0.0)
        else:
            tehran_open_m = np.ones(steps, dtype=bool)
            inc = matrix["r_x"] + matrix["r_h"]
        cp = np.cumsum(inc, axis=1)
        prev = np.hstack([np.zeros((len(cp), 1)), cp[:, :-1]])
        abs_inc = _absorption(curve, cp) - _absorption(curve, prev)
        matrix["eps_b"] = matrix["eps_b"] - np.where(tehran_open_m[None, :], abs_inc, 0.0)
    for name in ("r_x", "r_h", "eps_b"):
        matrix[name] = matrix[name] - np.mean(matrix[name], axis=0, keepdims=True)
    if masks is not None:
        xau_open = np.asarray(masks.xau_open, dtype=np.float64)
        herat_open = np.asarray(masks.herat_open, dtype=np.float64)
        matrix["r_x"] = matrix["r_x"] * xau_open[None, :]
        matrix["r_h"] = matrix["r_h"] * herat_open[None, :]
        # A closed XAU venue never carries an innovation on any path.
    return LatentInnovations(
        r_x_bps=tuple(tuple(row) for row in matrix["r_x"]),
        r_h_bps=tuple(tuple(row) for row in matrix["r_h"]),
        eps_b_bps=tuple(tuple(row) for row in matrix["eps_b"]),
        generator_mode=mode,
        provenance={
            "pool_samples": int(count),
            "n_paths": int(n_paths),
            "sigma_x_bps": float(sigma_x_bps),
            "sigma_h_bps": float(sigma_h_bps),
            "sigma_b_bps": float(sigma_b_bps),
            "seed": int(seed),
        },
    )


# ---------------------------------------------------------------------------
# Vectorized 4A engine (bit-parity with pod_v32.sim_4a)
# ---------------------------------------------------------------------------
def _absorption(curve: ConditionalBubbleCurve, values: np.ndarray) -> np.ndarray:
    up = curve.beta_up * values
    down = curve.beta_down * values
    raw = np.where(values >= 0.0, up, down)
    if curve.clip_min_bps is not None:
        raw = np.maximum(raw, curve.clip_min_bps)
    if curve.clip_max_bps is not None:
        raw = np.minimum(raw, curve.clip_max_bps)
    return raw


@dataclass(frozen=True)
class VectorizedEnsemble:
    cumulative_r_x_bps: np.ndarray
    cumulative_r_h_bps: np.ndarray
    cumulative_bubble_bps: np.ndarray
    cumulative_r_a_bps: np.ndarray
    jensen_centering_bps: np.ndarray
    max_identity_err: float
    max_recon_err: float
    quantiles: Mapping[int, Mapping[str, float]]
    sigma_bps: Mapping[int, float]


def simulate_trajectory_vectorized(
    origin: OriginPrices,
    masks: VenueStepMasks,
    curve: ConditionalBubbleCurve,
    innovations: LatentInnovations,
    *,
    barrier_upper_bps: float = 50.0,
    barrier_lower_bps: float = -50.0,
    desk_step_drifts: Mapping[str, Sequence[float]] | None = None,
) -> VectorizedEnsemble:
    """Same maths as ``simulate_trajectory_ensemble`` in numpy form."""

    steps = STEPS_PER_TRAJECTORY
    rx = np.asarray(innovations.r_x_bps, dtype=np.float64)
    rh = np.asarray(innovations.r_h_bps, dtype=np.float64)
    eb = np.asarray(innovations.eps_b_bps, dtype=np.float64)
    drift = {
        key: np.asarray((desk_step_drifts or {}).get(key, np.zeros(steps)), dtype=np.float64)
        for key in ("XAU", "HERAT", "BUBBLE")
    }
    rx = rx + drift["XAU"][None, :]
    rh = rh + drift["HERAT"][None, :]
    eb = eb + drift["BUBBLE"][None, :]
    xau_open = np.asarray(masks.xau_open, dtype=bool)
    herat_open = np.asarray(masks.herat_open, dtype=bool)
    tehran_open = np.asarray(masks.tehran_open, dtype=bool)
    jumps_x = set(masks.reopen_steps("XAU"))
    jumps_h = set(masks.reopen_steps("HERAT"))
    for step in range(steps):
        if not xau_open[step] and step not in jumps_x:
            rx[:, step] = 0.0
        if not herat_open[step] and step not in jumps_h:
            rh[:, step] = 0.0
    increments = np.where(tehran_open[None, :], rx + rh, 0.0)
    r_par = np.cumsum(increments, axis=1)
    jensen = np.zeros(steps)
    if not (
        curve.beta_up == 0.0 and curve.beta_down == 0.0
    ):
        absorption = _absorption(curve, r_par)
        previous = np.hstack([np.zeros((len(r_par), 1)), r_par[:, :-1]])
        absorption_prev = _absorption(curve, previous)
        xau_tot = float((drift["XAU"] + np.asarray(innovations.r_x_bps).mean(axis=0)).sum())
        del xau_tot
        for step in range(steps):
            if not tehran_open[step]:
                continue
            mean_increment = float(np.mean(absorption[:, step] - absorption_prev[:, step]))
            mean_par = float(np.mean(r_par[:, step]))
            mean_prev = float(np.mean(previous[:, step]))
            center = float(curve.absorption_only(mean_par) - curve.absorption_only(mean_prev))
            jensen[step] = mean_increment - center
    open_tehran_count = int(np.sum(tehran_open))
    flat_step = curve.flat_p50_bps / open_tehran_count if open_tehran_count else 0.0
    absorption_ok = _absorption(curve, r_par)
    previous_ok = np.hstack([np.zeros((len(r_par), 1)), r_par[:, :-1]])
    absorption_prev_ok = _absorption(curve, previous_ok)
    db = np.where(
        tehran_open[None, :],
        flat_step + (absorption_ok - absorption_prev_ok) + eb - jensen[None, :],
        -(rx + rh),
    )
    ra = rx + rh + db
    cum_x = np.cumsum(rx, axis=1)
    cum_h = np.cumsum(rh, axis=1)
    cum_b = np.cumsum(db, axis=1)
    cum_a = np.cumsum(ra, axis=1)
    identity = float(np.max(np.abs(cum_a - (cum_x + cum_h + cum_b))))
    direct = origin.abshodeh_toman * np.exp(cum_a / 10000.0)
    x_price = origin.xau_usd * np.exp(cum_x / 10000.0)
    h_price = origin.herat_toman * np.exp(cum_h / 10000.0)
    parity = x_price * h_price * (origin.parity_toman / (origin.xau_usd * origin.herat_toman))
    independent = parity * np.exp((origin.bubble_log_0_bps + cum_b) / 10000.0)
    recon = float(np.max(np.abs(direct - independent) / np.maximum(np.abs(direct), 1e-300)))
    quantiles: dict[int, Mapping[str, float]] = {}
    sigmas: dict[int, float] = {}
    for horizon, index in HORIZON_STEP_INDEX.items():
        values = cum_a[:, index - 1]
        levels = np.quantile(values, QUANTILE_LEVELS, method="linear")
        quantiles[int(horizon)] = {key: float(value) for key, value in zip(QUANTILE_KEYS, levels)}
        sigmas[int(horizon)] = float(np.std(values, ddof=0))
    return VectorizedEnsemble(
        cumulative_r_x_bps=cum_x,
        cumulative_r_h_bps=cum_h,
        cumulative_bubble_bps=cum_b,
        cumulative_r_a_bps=cum_a,
        jensen_centering_bps=jensen,
        max_identity_err=identity,
        max_recon_err=recon,
        quantiles=quantiles,
        sigma_bps=sigmas,
    )


def crosscheck_vectorized_engine(
    origin: OriginPrices,
    masks: VenueStepMasks,
    curve: ConditionalBubbleCurve,
    innovations: LatentInnovations,
    *,
    cycle_id: str = "vectorized-crosscheck",
    desk_step_drifts: Mapping[str, Sequence[float]] | None = None,
) -> dict[str, float]:
    """Compare the vectorized engine against the hardened sim_4a ensemble."""

    reference = simulate_trajectory_ensemble(
        origin,
        masks,
        curve,
        innovations,
        cycle_id=cycle_id,
        desk_step_drifts=desk_step_drifts,
    )
    vector = simulate_trajectory_vectorized(
        origin,
        masks,
        curve,
        innovations,
        desk_step_drifts=desk_step_drifts,
    )
    ref_quant = {
        horizon: reference.horizon(horizon).quantiles_bps
        for horizon in HORIZON_STEP_INDEX
    }
    diff = 0.0
    for horizon, values in vector.quantiles.items():
        for key in QUANTILE_KEYS:
            diff = max(diff, abs(values[key] - float(ref_quant[horizon][key])))
    path_diff = 0.0
    for horizon, index in HORIZON_STEP_INDEX.items():
        path_diff = max(
            path_diff,
            abs(float(vector.sigma_bps[horizon]) - float(reference.horizon(horizon).sigma_bps)),
        )
    return {
        "max_path_identity_err": float(vector.max_identity_err),
        "max_quantile_diff_bps": float(diff),
        "max_sigma_diff_bps": float(path_diff),
        "reference_jensen_identity": float(
            max(abs(value) for value in reference.jensen_centering_bps)
        ),
    }


def energy_score_bps(samples: Sequence[float], realized: float) -> float:
    """1D energy score ``mean|X-y| - 0.5*mean|X-X'|``."""

    values = np.asarray(samples, dtype=np.float64)
    if values.size == 0:
        return 0.0
    first = float(np.mean(np.abs(values - float(realized))))
    ordered = np.sort(values)
    n = len(ordered)
    # Pairwise absolute differences in O(n log n): sum over i<j of (x_j - x_i).
    cumulative = np.cumsum(ordered)
    total = 0.0
    for index in range(n):
        below = float(cumulative[index - 1]) if index > 0 else 0.0
        total += index * ordered[index] - below
    mean_pairwise = 2.0 * total / (n * n)
    return first - 0.5 * mean_pairwise


# ---------------------------------------------------------------------------
# Per-anchor coherent 4A run
# ---------------------------------------------------------------------------
def historical_innovation_pool(grid: Any, *, fit_cutoff_epoch: int, days: int = 30) -> dict[str, np.ndarray]:
    """Joint 5m factor innovations from bars strictly ``<= fit_cutoff``."""

    lower = int(fit_cutoff_epoch) - days * 86400
    series = {
        name: grid.get(code)
        for name, code in (
            ("r_x", "XAUUSD"),
            ("r_h", "HERAT_PAPER_TOMORROW"),
            ("r_a", "ABSHODEH_PAPER_TOMORROW"),
        )
    }
    maps: dict[str, dict[int, float]] = {}
    for name, item in series.items():
        mapping: dict[int, float] = {}
        fallback_mapping: dict[int, float] = {}
        for index in range(1, len(item.close_epochs)):
            epoch = int(item.close_epochs[index])
            prev_epoch = int(item.close_epochs[index - 1])
            if epoch < lower or epoch > int(fit_cutoff_epoch):
                continue
            previous = float(item.close[index - 1])
            current = float(item.close[index])
            if previous > 0.0 and current > 0.0:
                ret = 10000.0 * math.log(current / previous)
                gap = epoch - prev_epoch
                if gap == STEP_SECONDS:
                    mapping[epoch] = ret
                if 0 < gap <= 1800:
                    fallback_mapping[epoch] = ret
        maps[name] = mapping if len(mapping) >= 100 else fallback_mapping
    common = sorted(set(maps["r_x"]) & set(maps["r_h"]) & set(maps["r_a"]))
    r_x = np.asarray([maps["r_x"][epoch] for epoch in common], dtype=np.float64)
    r_h = np.asarray([maps["r_h"][epoch] for epoch in common], dtype=np.float64)
    r_a = np.asarray([maps["r_a"][epoch] for epoch in common], dtype=np.float64)
    eps_b = r_a - (r_x + r_h)
    eps_b = eps_b - np.mean(eps_b) if len(eps_b) else eps_b
    return {"r_x": r_x, "r_h": r_h, "eps_b": eps_b, "epochs": np.asarray(common)}


def desk_curves_to_step_drifts(
    desk_curves: Mapping[str, Mapping[int, float]],
    masks: VenueStepMasks,
) -> dict[str, tuple[float, ...]]:
    """Mirror ``sim_4a._curve_to_step_drifts`` across ``XAU``, ``HERAT`` and ``BUBBLE``."""

    def _one(curve_map: Mapping[int, float], open_mask: Sequence[bool]) -> tuple[float, ...]:
        drifts = [0.0] * STEPS_PER_TRAJECTORY
        previous_end = 0
        previous_target = 0.0
        for horizon in sorted(curve_map):
            if int(horizon) not in HORIZON_STEP_INDEX:
                continue
            end = HORIZON_STEP_INDEX[int(horizon)]
            target = float(curve_map[int(horizon)])
            open_steps = [step for step in range(previous_end, end) if open_mask[step]]
            if open_steps:
                increment = (target - previous_target) / float(len(open_steps))
                for step in open_steps:
                    drifts[step] = increment
            previous_end = end
            previous_target = target
        return tuple(drifts)

    return {
        "XAU": _one(desk_curves.get("XAU", {}), masks.xau_open),
        "HERAT": _one(desk_curves.get("HERAT", {}), masks.herat_open),
        "BUBBLE": _one(desk_curves.get("BUBBLE", {}), masks.tehran_open),
    }


def effective_curve_for_drifts(
    curve: ConditionalBubbleCurve,
    desk_step_drifts: Mapping[str, Sequence[float]] | None,
) -> ConditionalBubbleCurve:
    """Zero ``flat_p50_bps`` when explicit BUBBLE desk drifts carry the center."""

    if desk_step_drifts is not None:
        return ConditionalBubbleCurve(
            flat_p50_bps=0.0,
            beta_up=curve.beta_up,
            beta_down=curve.beta_down,
            clip_min_bps=curve.clip_min_bps,
            clip_max_bps=curve.clip_max_bps,
            fitted_evidence_ids=curve.fitted_evidence_ids,
        )
    return curve


def run_anchor_4a(
    row: AnchorRow,
    curve: ConditionalBubbleCurve,
    pool: Mapping[str, np.ndarray],
    *,
    n_paths: int = 128,
    seed: int = 0,
    desk_step_drifts: Mapping[str, Sequence[float]] | None = None,
    sigma_x_bps: float | None = None,
    sigma_h_bps: float | None = None,
    sigma_b_bps: float | None = None,
    crosscheck: bool = False,
) -> dict[str, Any]:
    """One anchor -> coherent quantiles, samples, and identity diagnostics."""

    origin = OriginPrices(
        xau_usd=row.origin_xau_usd,
        herat_toman=row.origin_herat_toman,
        abshodeh_toman=row.origin_abshodeh_toman,
    )
    masks = VenueStepMasks.from_calendar(row.origin_close_epoch)
    r_x = np.asarray(pool.get("r_x", np.zeros(0)), dtype=np.float64)
    r_h = np.asarray(pool.get("r_h", np.zeros(0)), dtype=np.float64)
    eps = np.asarray(pool.get("eps_b", np.zeros(0)), dtype=np.float64)
    sigma_x = (
        float(sigma_x_bps)
        if sigma_x_bps is not None
        else (float(np.std(r_x) * math.sqrt(STEPS_PER_TRAJECTORY)) if len(r_x) > 1 else 20.0)
    )
    sigma_h = (
        float(sigma_h_bps)
        if sigma_h_bps is not None
        else (float(np.std(r_h) * math.sqrt(STEPS_PER_TRAJECTORY)) if len(r_h) > 1 else 20.0)
    )
    sigma_b = (
        float(sigma_b_bps)
        if sigma_b_bps is not None
        else (float(np.std(eps) * math.sqrt(STEPS_PER_TRAJECTORY)) if len(eps) > 1 else 10.0)
    )
    effective_curve = effective_curve_for_drifts(curve, desk_step_drifts)
    innovations = sample_historical_innovations(
        pool,
        n_paths=n_paths,
        seed=int(seed) ^ int(row.origin_close_epoch),
        sigma_x_bps=max(sigma_x, 1.0),
        sigma_h_bps=max(sigma_h, 1.0),
        sigma_b_bps=max(sigma_b, 1.0),
        masks=masks,
        curve=effective_curve,
    )
    ensemble = simulate_trajectory_vectorized(
        origin,
        masks,
        effective_curve,
        innovations,
        desk_step_drifts=desk_step_drifts,
    )
    result: dict[str, Any] = {
        "row": row,
        "origin": origin,
        "masks": masks,
        "innovations": innovations,
        "ensemble": ensemble,
        "quantiles": ensemble.quantiles,
        "sigma_bps": ensemble.sigma_bps,
        "max_identity_err": float(ensemble.max_identity_err),
        "max_recon_err": float(ensemble.max_recon_err),
        "samples": {
            horizon: ensemble.cumulative_r_a_bps[:, index - 1].copy()
            for horizon, index in HORIZON_STEP_INDEX.items()
        },
        "ra_paths_48": ensemble.cumulative_r_a_bps.copy(),
    }
    if crosscheck:
        result["crosscheck"] = crosscheck_vectorized_engine(
            origin,
            masks,
            effective_curve,
            innovations,
            cycle_id=f"cc-{row.anchor_id}",
            desk_step_drifts=desk_step_drifts,
        )
    return result


# ---------------------------------------------------------------------------
# 240m intraday TTM continuation challenger
# ---------------------------------------------------------------------------
from core.market_intelligence.pod_v32.wave2_ttm import (
    TTM_MODE_POST60_CONTINUATION,
    TTM_SESSION_INTRADAY,
    TTM_SESSION_OVERNIGHT,
    TtmChallengerConfig,
    assert_ensembles_identical,
    assert_ttm_prefix_frozen,
    build_post60_continuation_innovations,
)
from core.market_intelligence.pod_v32.sim_4a import simulate_trajectory_ensemble


class TtmChallenger:
    """``LGBMRegressor`` on ``delta_B(60m -> 240m)`` applied as a TTM shift."""

    def __init__(self, *, workers: int = 1) -> None:
        from .desk_models import SpecialistRegressor

        self.model = SpecialistRegressor("ttm_240m", workers=workers, min_rows=80)
        self.train_rows = 0

    def fit(
        self,
        rows_60: Sequence[AnchorRow],
        rows_240: Sequence[AnchorRow],
        *,
        fit_cutoff_epoch: int,
    ) -> "TtmChallenger":
        deltas_60 = {
            row.origin_close_epoch: row.delta_b_bps
            for row in rows_60
            if row.target_close_epoch <= int(fit_cutoff_epoch)
            and row.label_available_epoch <= int(fit_cutoff_epoch)
        }
        usable = [
            row
            for row in rows_240
            if row.origin_close_epoch in deltas_60
            and row.target_close_epoch <= int(fit_cutoff_epoch)
            and row.label_available_epoch <= int(fit_cutoff_epoch)
        ]
        self.train_rows = len(usable)
        if not usable:
            return self
        X = np.vstack(
            [np.asarray(row.features["abs_tech"], dtype=np.float64) for row in usable]
        )
        y = np.asarray(
            [row.delta_b_bps - deltas_60[row.origin_close_epoch] for row in usable],
            dtype=np.float64,
        )
        self.model.fit(X, y)
        return self

    def predict_shift(self, row_240: AnchorRow) -> float:
        if self.train_rows == 0:
            return 0.0
        vector = np.asarray(row_240.features["abs_tech"], dtype=np.float64)[None, :]
        value = float(self.model.predict(vector)[0])
        return float(np.clip(value, -45.0, 45.0))

    def apply(
        self,
        row_240: AnchorRow,
        curve: ConditionalBubbleCurve,
        pool: Mapping[str, np.ndarray],
        *,
        n_paths: int = 128,
        seed: int = 0,
        desk_step_drifts: Mapping[str, Sequence[float]] | None = None,
        sigma_x_bps: float | None = None,
        sigma_h_bps: float | None = None,
        sigma_b_bps: float | None = None,
    ) -> dict[str, Any]:
        """Return base and TTM 240m quantiles/samples with prefix/identical assertions."""

        origin = OriginPrices(
            xau_usd=row_240.origin_xau_usd,
            herat_toman=row_240.origin_herat_toman,
            abshodeh_toman=row_240.origin_abshodeh_toman,
        )
        masks = VenueStepMasks.from_calendar(row_240.origin_close_epoch)
        r_x = np.asarray(pool.get("r_x", np.zeros(0)), dtype=np.float64)
        r_h = np.asarray(pool.get("r_h", np.zeros(0)), dtype=np.float64)
        eps = np.asarray(pool.get("eps_b", np.zeros(0)), dtype=np.float64)
        sx = float(sigma_x_bps) if sigma_x_bps is not None else (float(np.std(r_x) * math.sqrt(48)) if len(r_x) > 1 else 20.0)
        sh = float(sigma_h_bps) if sigma_h_bps is not None else (float(np.std(r_h) * math.sqrt(48)) if len(r_h) > 1 else 20.0)
        sb = float(sigma_b_bps) if sigma_b_bps is not None else (float(np.std(eps) * math.sqrt(48)) if len(eps) > 1 else 10.0)
        effective_curve = effective_curve_for_drifts(curve, desk_step_drifts)
        innovations = sample_historical_innovations(
            pool,
            n_paths=n_paths,
            seed=int(seed) ^ int(row_240.origin_close_epoch),
            sigma_x_bps=max(sx, 1.0),
            sigma_h_bps=max(sh, 1.0),
            sigma_b_bps=max(sb, 1.0),
            masks=masks,
            curve=effective_curve,
        )
        base = simulate_trajectory_ensemble(
            origin,
            masks,
            effective_curve,
            innovations,
            cycle_id=f"ttm-base-{row_240.anchor_id}",
            desk_step_drifts=desk_step_drifts,
        )
        overnight = not any(masks.tehran_open)
        shift = 0.0 if overnight else self.predict_shift(row_240)
        config = TtmChallengerConfig(
            enabled=not overnight,
            session_state=TTM_SESSION_OVERNIGHT if overnight else TTM_SESSION_INTRADAY,
            mode=TTM_MODE_POST60_CONTINUATION,
            horizon_minutes=240,
            shift_240m_bps=shift,
        )
        shifted = build_post60_continuation_innovations(
            innovations, config=config, masks=masks
        )
        candidate = simulate_trajectory_ensemble(
            origin,
            masks,
            effective_curve,
            shifted,
            cycle_id=f"ttm-cand-{row_240.anchor_id}",
            desk_step_drifts=desk_step_drifts,
        )
        if overnight:
            assert_ensembles_identical(base, candidate)
        else:
            assert_ttm_prefix_frozen(base, candidate)
        base_samples = np.asarray([path[-1] for path in base.cumulative_r_a_bps], dtype=np.float64)
        ttm_samples = np.asarray([path[-1] for path in candidate.cumulative_r_a_bps], dtype=np.float64)
        return {
            "base": base.horizon(240).quantiles_bps,
            "ttm": candidate.horizon(240).quantiles_bps,
            "base_sigma_bps": float(base.horizon(240).sigma_bps),
            "ttm_sigma_bps": float(candidate.horizon(240).sigma_bps),
            "base_samples": base_samples,
            "ttm_samples": ttm_samples,
            "shift_bps": float(shift),
            "overnight": bool(overnight),
            "prefix_frozen_ok": not overnight,
            "overnight_identical_ok": bool(overnight),
        }


# ---------------------------------------------------------------------------
# Staged session calibration on Dev OOF
# ---------------------------------------------------------------------------
def fit_staged_calibrator(
    oof_rows: Sequence[Mapping[str, Any]],
    *,
    horizon_minutes: int,
    fit_cutoff_epoch: int,
    embargo_seconds: int = 86400,
    floor_sigma_bps: float = 10.0,
) -> tuple[StagedSessionCalibrator, FrozenCalibrationFit]:
    from core.market_intelligence.pod_v32.contracts import resolve_capability_grant

    capabilities = resolve_capability_grant(("scale",), declared_capabilities=("scale",))
    calibrator = StagedSessionCalibrator(
        floor_sigma_bps=max(1.0, float(floor_sigma_bps)),
        capabilities=capabilities,
    )
    rows = [
        CalibrationRow(
            row_id=f"{record['origin_close_epoch']}-{horizon_minutes}-{record['fold']}",
            horizon_minutes=int(horizon_minutes),
            venue_state=str(record.get("venue_state", "XAU_OPEN")),
            regime=str(record.get("regime", "NEUTRAL")),
            tehran_session_id=str(record["session"]),
            target_close_epoch=int(record["target_close_epoch"]),
            label_available_epoch=int(record["label_available_epoch"]),
            predicted_bps=float(record.get("ra_p50", record["p50"])),
            realized_bps=float(record.get("realized_ra", record["realized_delta"])),
        )
        for record in oof_rows
    ]
    fit = calibrator.fit(
        rows,
        fit_cutoff_epoch=int(fit_cutoff_epoch),
        embargo_seconds=int(embargo_seconds),
    )
    return calibrator, fit


def calibrate_quantiles(
    calibrator: StagedSessionCalibrator,
    fit: FrozenCalibrationFit,
    quantiles: Mapping[str, float],
    *,
    horizon_minutes: int,
    venue_state: str,
    regime: str,
    origin_epoch: int,
) -> tuple[Mapping[str, float], str]:
    result = calibrator.calibrate(
        quantiles,
        fit=fit,
        horizon_minutes=int(horizon_minutes),
        venue_state=venue_state,
        regime=regime,
        origin_epoch=int(origin_epoch),
    )
    return result.quantiles_bps, result.stage


# ---------------------------------------------------------------------------
# Holdout records and stage5 evaluation
# ---------------------------------------------------------------------------
from core.market_intelligence.pod_v32.stage5_release import (
    HoldoutAnchorRecord,
    HoldoutAuditMetadata,
    blocked_paired_bootstrap_ci,
    build_three_view_disclosure,
    compute_horizon_metrics,
    evaluate_regime_slice_support,
    validate_holdout_integrity,
)

# ``P0-07``: canonical horizon-specific deadbands matching ``eval_ledger.py``.
# A single 5bps band mislabels 240m moves as directional and inflates UP/DOWN
# probabilities for every horizon; the ledger uses 10/15/25bps for 30/60/240m.
EVENT_DEADBAND_BPS: Mapping[int, float] = {30: 10.0, 60: 15.0, 240: 25.0}
OUTCOME_THRESHOLD_BPS = 15.0  # backwards-compatible fallback default for 60m


def event_deadband_bps(horizon_minutes: int | None = None) -> float:
    """Canonical event deadband in bps for a horizon (60m when unspecified)."""

    if horizon_minutes is None:
        return float(OUTCOME_THRESHOLD_BPS)
    return float(
        EVENT_DEADBAND_BPS.get(int(horizon_minutes), OUTCOME_THRESHOLD_BPS)
    )


def _normal_cdf(value: float) -> float:
    return 0.5 * (1.0 + math.erf(value / math.sqrt(2.0)))


def quantiles_to_props(
    quantiles: Mapping[str, float],
    sigma_bps: float,
    *,
    horizon_minutes: int = 60,
) -> dict[str, float]:
    center = float(quantiles["P50"])
    sigma = max(float(sigma_bps), 1e-6)
    deadband = event_deadband_bps(horizon_minutes)
    p_up = 1.0 - _normal_cdf((deadband - center) / sigma)
    p_down = _normal_cdf((-deadband - center) / sigma)
    p_range = max(0.0, 1.0 - p_up - p_down)
    total = p_up + p_down + p_range
    if total <= 0.0:
        return {"UP": 1.0 / 3.0, "RANGE": 1.0 / 3.0, "DOWN": 1.0 / 3.0}
    return {
        "UP": p_up / total,
        "RANGE": p_range / total,
        "DOWN": p_down / total,
    }


def realized_class(
    return_bps: float, *, horizon_minutes: int = 60
) -> str:
    deadband = event_deadband_bps(horizon_minutes)
    if return_bps > deadband:
        return "UP"
    if return_bps < -deadband:
        return "DOWN"
    return "RANGE"


def build_holdout_record(
    row: AnchorRow,
    *,
    horizon_minutes: int,
    raw_quantiles: Mapping[str, float],
    raw_sigma_bps: float,
    raw_samples: Sequence[float],
    policy_quantiles: Mapping[str, float],
    policy_sigma_bps: float,
    policy_active: bool = True,
    realized_bps: float | None = None,
) -> HoldoutAnchorRecord:
    realized = row.r_a_bps if realized_bps is None else float(realized_bps)
    raw_pred = row.origin_abshodeh_toman * math.exp(float(raw_quantiles["P50"]) / 10000.0)
    policy_pred = row.origin_abshodeh_toman * math.exp(float(policy_quantiles["P50"]) / 10000.0)
    return HoldoutAnchorRecord(
        anchor_id=f"{row.anchor_id}",
        origin_epoch=int(row.origin_close_epoch),
        horizon_minutes=int(horizon_minutes),
        tehran_session_id=row.tehran_session_id,
        event_cluster_id=f"session:{row.tehran_session_id}",
        venue_regime="XAU_OPEN" if row.is_xau_open_origin else "XAU_CLOSED",
        is_scheduled=True,
        realized_abshodeh_toman=row.origin_abshodeh_toman * math.exp(realized / 10000.0),
        realized_return_bps=realized,
        realized_class=realized_class(realized, horizon_minutes=horizon_minutes),
        raw_pred_toman=raw_pred,
        raw_quantiles_bps=dict(raw_quantiles),
        raw_probs=quantiles_to_props(
            raw_quantiles, raw_sigma_bps, horizon_minutes=horizon_minutes
        ),
        raw_energy_score_bps=energy_score_bps(raw_samples, realized),
        policy_active_call=bool(policy_active),
        policy_pred_toman=policy_pred,
        policy_quantiles_bps=dict(policy_quantiles),
        policy_probs=quantiles_to_props(
            policy_quantiles, policy_sigma_bps, horizon_minutes=horizon_minutes
        ),
        policy_energy_score_bps=energy_score_bps(raw_samples, realized),
    )


def build_holdout_audit_metadata(plan: Any) -> HoldoutAuditMetadata:
    used_sessions = set(plan.warmup_sessions) | set(plan.dev_sessions)
    return HoldoutAuditMetadata(
        training_cutoff_epoch=int(plan.training_cutoff_epoch),
        holdout_start_epoch=int(plan.holdout_start_epoch),
        used_train_origin_ids=frozenset(),
        used_train_session_ids=frozenset(used_sessions),
        used_train_cluster_ids=frozenset(),
        used_selection_origin_ids=frozenset(),
        used_selection_session_ids=frozenset(),
        used_selection_cluster_ids=frozenset(),
        used_calibration_origin_ids=frozenset(),
        used_calibration_session_ids=frozenset(used_sessions),
        used_calibration_cluster_ids=frozenset(),
    )


def slice_records(
    records: Sequence[HoldoutAnchorRecord],
    predicate: Any,
) -> list[HoldoutAnchorRecord]:
    return [record for record in records if predicate(record)]


def evaluate_holdout_records(
    records: Sequence[HoldoutAnchorRecord], plan: Any
) -> dict[str, Any]:
    population = list(records)
    metadata = build_holdout_audit_metadata(plan)
    integrity = validate_holdout_integrity(population, metadata)
    support = evaluate_regime_slice_support(population)
    horizons: dict[str, Any] = {}
    for horizon in sorted({record.horizon_minutes for record in population}):
        subset = [record for record in population if record.horizon_minutes == horizon]
        disclosure = build_three_view_disclosure(population, horizon)
        horizons[str(horizon)] = {
            "metrics_raw": compute_horizon_metrics(subset, use_policy=False).__dict__,
            "metrics_policy": compute_horizon_metrics(subset, use_policy=True).__dict__,
            "disclosure": {
                "raw_unmasked_forecast": disclosure.raw_unmasked_forecast.__dict__,
                "deployed_policy_with_fallback": (
                    disclosure.deployed_policy_with_fallback.__dict__
                ),
                "active_call_coverage": (
                    disclosure.active_call_coverage.__dict__
                    if disclosure.active_call_coverage is not None
                    else None
                ),
                "total_anchor_count": disclosure.total_anchor_count,
                "active_anchor_count": disclosure.active_anchor_count,
                "active_call_rate": disclosure.active_call_rate,
                "abstention_rate": disclosure.abstention_rate,
            },
            "anchor_count": len(subset),
        }
    return {
        "integrity": integrity.__dict__,
        "support": [item.__dict__ for item in support],
        "horizons": horizons,
        "anchor_count": len(population),
    }


# ---------------------------------------------------------------------------
# Comparator records
# ---------------------------------------------------------------------------
def _quantiles_from_center(center: float, sigma: float) -> dict[str, float]:
    sigma = max(float(sigma), 1e-6)
    z = {"P10": -1.2815515655446004, "P25": -0.6744897501960817, "P50": 0.0,
         "P75": 0.6744897501960817, "P90": 1.2815515655446004}
    return {key: float(center + sigma * value) for key, value in z.items()}


def _normal_samples_from_quantiles(p50: float, sigma: float, n: int = 128) -> np.ndarray:
    """Deterministic stratified Gaussian sample set for proper scoring."""
    from statistics import NormalDist

    nd = NormalDist()
    scale = max(float(sigma), 1e-6)
    probs = (np.arange(int(n), dtype=np.float64) + 0.5) / float(n)
    return np.asarray([float(p50) + scale * nd.inv_cdf(float(p)) for p in probs], dtype=np.float64)


def build_comparator_records(
    rows: Sequence[AnchorRow],
    *,
    name: str,
    b0_fit: FrozenB0MrFit,
    ra_sigma_by_horizon: Mapping[int, float] | None = None,
    ablation_4a_by_key: Mapping[tuple[int, int], Mapping[str, Any]] | None = None,
) -> list[HoldoutAnchorRecord]:
    from .desk_models import b0_mr_p50

    default_sigmas = {30: 25.0, 60: 35.0, 240: 65.0}
    records: list[HoldoutAnchorRecord] = []
    for row in rows:
        h = int(row.horizon_minutes)
        key = (int(row.origin_close_epoch), h)
        precomputed = ablation_4a_by_key.get(key) if ablation_4a_by_key else None
        if precomputed is not None:
            quantiles = dict(precomputed["quantiles"])
            sigma = max(float(precomputed["sigma"]), 1.0)
            samples = precomputed["samples"]
        else:
            sigma = max(
                float((ra_sigma_by_horizon or {}).get(h, default_sigmas.get(h, max(b0_fit.sigma_bps, 10.0)))),
                1.0,
            )
            if name in ("B0_mr", "B0_mr_plus_XH"):
                center = b0_mr_p50(b0_fit, row.origin_bubble_bps)
            else:
                center = 0.0
            quantiles = _quantiles_from_center(center, sigma)
            samples = _normal_samples_from_quantiles(center, sigma, n=128)
        realized = row.r_a_bps
        p50 = float(quantiles["P50"])
        pred_toman = row.origin_abshodeh_toman * math.exp(p50 / 10000.0)
        es = energy_score_bps(samples, realized)
        probs = quantiles_to_props(quantiles, sigma, horizon_minutes=h)
        records.append(
            HoldoutAnchorRecord(
                anchor_id=row.anchor_id,
                origin_epoch=int(row.origin_close_epoch),
                horizon_minutes=h,
                tehran_session_id=row.tehran_session_id,
                event_cluster_id=f"session:{row.tehran_session_id}",
                venue_regime="XAU_OPEN" if row.is_xau_open_origin else "XAU_CLOSED",
                is_scheduled=True,
                realized_abshodeh_toman=row.origin_abshodeh_toman * math.exp(realized / 10000.0),
                realized_return_bps=realized,
                realized_class=realized_class(realized, horizon_minutes=h),
                raw_pred_toman=pred_toman,
                raw_quantiles_bps=quantiles,
                raw_probs=probs,
                raw_energy_score_bps=es,
                policy_active_call=True,
                policy_pred_toman=pred_toman,
                policy_quantiles_bps=quantiles,
                policy_probs=probs,
                policy_energy_score_bps=es,
            )
        )
    return records


def compare_with_comparators(
    candidate: Sequence[HoldoutAnchorRecord],
    comparators: Mapping[str, Sequence[HoldoutAnchorRecord]],
    *,
    n_bootstrap: int = 400,
) -> dict[str, Any]:
    results: dict[str, Any] = {}
    for name, population in comparators.items():
        entry: dict[str, Any] = {}
        for metric in ("energy_score_bps", "abshodeh_mae_toman"):
            try:
                bootstrap = blocked_paired_bootstrap_ci(
                    candidate,
                    population,
                    metric_name=metric,
                    comparator_name=str(name),
                    n_bootstrap=int(n_bootstrap),
                    use_policy=True,
                )
                entry[metric] = bootstrap.__dict__
            except Exception as error:  # pragma: no cover - too few blocks
                entry[metric] = {"error": str(error)}
        results[str(name)] = entry
    return results


# ---------------------------------------------------------------------------
# Dev golden path
# ---------------------------------------------------------------------------
def _oof_ablations(oof: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Strictly Dev-OOF ablations for all 3 desks, Offer Engine A/B, and Time Pillar."""

    from .desk_models import TIME_VARIANTS, TimePillarModel

    if not oof:
        return {}

    def mae_vs(preds: Sequence[float], target_key: str) -> float:
        errors = [
            abs(float(p) - float(record[target_key]))
            for p, record in zip(preds, oof)
        ]
        return float(np.mean(errors)) if errors else float("nan")

    # Fit per-fold strictly causal TimePillarModel on combiner residuals (< fold cutoff).
    oof_with_tp: list[dict[str, float]] = []
    by_fold: dict[str, int] = {}
    for rec in oof:
        f = str(rec["fold"])
        ep = int(rec["origin_close_epoch"])
        by_fold[f] = min(ep, by_fold.get(f, ep))
    fold_tps: dict[str, TimePillarModel] = {}
    for f, val_start in by_fold.items():
        cutoff = val_start - 86400
        tr_recs = [
            (
                rec["time_key"],
                float(rec["realized_delta"]) - float(rec.get("oof_bubble_p50", rec["p50"])),
            )
            for rec in oof
            if int(rec["target_close_epoch"]) <= cutoff
            and int(rec["label_available_epoch"]) <= cutoff
        ]
        fold_tps[f] = TimePillarModel().fit(tr_recs)

    for rec in oof:
        base_bubble = float(rec.get("oof_bubble_p50", rec["p50"]))
        tp = fold_tps[str(rec["fold"])]
        sig = max(float(rec.get("baseline_sigma", 10.0)), 1.0)
        entry = {"base_bubble": base_bubble}
        for variant in TIME_VARIANTS:
            center, scale = tp.apply(rec["time_key"], base_bubble, sig, variant)
            entry[f"time_{variant}"] = float(center)
            entry[f"scale_{variant}"] = float(scale)
        oof_with_tp.append(entry)

    baseline = [float(record["baseline_p50"]) for record in oof]
    w2_idx = [i for i, rec in enumerate(oof) if str(rec["fold"]) != "W1"]

    def mae_w2(vals: Sequence[float], key: str = "realized_delta") -> float:
        if not w2_idx:
            return mae_vs(vals, key)
        return float(np.mean([abs(float(vals[i]) - float(oof[i][key])) for i in w2_idx]))

    ablations: dict[str, Any] = {
        # BUBBLE native (delta_B bps, zero-anchored)
        "baseline_unchanged_delta_b": mae_vs([0.0] * len(oof), "realized_delta"),
        "baseline_b0_mr": mae_vs(baseline, "realized_delta"),
        "abs_tech_only": mae_vs(
            [float(record["signals"]["abs_tech"]) for record in oof],
            "realized_delta",
        ),
        "engine_a_only": mae_vs(
            [float(record["signals"].get("abs_engine_a", 0.0)) for record in oof],
            "realized_delta",
        ),
        "engine_b_only": mae_vs(
            [float(record["signals"].get("abs_engine_b", 0.0)) for record in oof],
            "realized_delta",
        ),
        "engine_a_plus_b": mae_vs(
            [
                float(record["signals"].get("abs_engine_a", 0.0))
                + float(record["signals"].get("abs_engine_b", 0.0))
                for record in oof
            ],
            "realized_delta",
        ),
        "abs_pattern_miner_only": mae_vs(
            [float(record["signals"].get("abs_pattern_miner", 0.0)) for record in oof],
            "realized_delta",
        ),
        "abs_cross_pod_cond_only": mae_vs(
            [float(record["signals"].get("abs_cross_pod_cond", 0.0)) for record in oof],
            "realized_delta",
        ),
        "all_desks_additive": mae_vs([float(record["p50"]) for record in oof], "realized_delta"),
        "bubble_combiner_oof": mae_vs(
            [float(record.get("oof_bubble_p50", record["p50"])) for record in oof],
            "realized_delta",
        ),
        "bubble_combiner_oof_w2_w6": mae_w2(
            [float(record.get("oof_bubble_p50", record["p50"])) for record in oof],
            "realized_delta",
        ),
        # XAU native (r_X bps)
        "xau_x0_zero": mae_vs([0.0] * len(oof), "realized_rx"),
        "xau_tech_only": mae_vs(
            [float(record["signals"].get("xau_tech", 0.0)) for record in oof],
            "realized_rx",
        ),
        "xau_combiner_oof": mae_vs(
            [float(record.get("oof_xau_p50", 0.0)) for record in oof],
            "realized_rx",
        ),
        # HERAT native (r_H bps)
        "herat_h0_zero": mae_vs([0.0] * len(oof), "realized_rh"),
        "herat_tech_only": mae_vs(
            [float(record["signals"].get("herat_tech", 0.0)) for record in oof],
            "realized_rh",
        ),
        "herat_patterns_only": mae_vs(
            [float(record["signals"].get("herat_patterns", 0.0)) for record in oof],
            "realized_rh",
        ),
        "herat_combiner_oof": mae_vs(
            [float(record.get("oof_herat_p50", 0.0)) for record in oof],
            "realized_rh",
        ),
    }
    for variant in TIME_VARIANTS:
        vals = [item[f"time_{variant}"] for item in oof_with_tp]
        ablations[f"time_{variant}"] = mae_vs(vals, "realized_delta")
        ablations[f"time_{variant}_w2_w6"] = mae_w2(vals, "realized_delta")

    none_score = ablations["time_none_w2_w6"]
    none_vals = [item["time_none"] for item in oof_with_tp]
    odd_idx = [i for i in w2_idx if str(oof[i]["fold"]) in {"W3", "W5"}]
    even_idx = [i for i in w2_idx if str(oof[i]["fold"]) in {"W2", "W4", "W6"}]

    def mae_subset(
        indices: Sequence[int], vals: Sequence[float], key: str = "realized_delta"
    ) -> float:
        if not indices:
            return float("nan")
        return float(
            np.mean([abs(float(vals[i]) - float(oof[i][key])) for i in indices])
        )

    none_odd = mae_subset(odd_idx, none_vals)
    none_even = mae_subset(even_idx, none_vals)
    w2_folds: dict[str, list[int]] = {}
    for i in w2_idx:
        w2_folds.setdefault(str(oof[i]["fold"]), []).append(i)
    best_variant = "none"
    best_score = none_score
    for variant in ("center_only", "scale_only", "both"):
        vals = [item[f"time_{variant}"] for item in oof_with_tp]
        score = ablations[f"time_{variant}_w2_w6"]
        score_odd = mae_subset(odd_idx, vals)
        score_even = mae_subset(even_idx, vals)
        improved_folds = sum(
            1
            for fidxs in w2_folds.values()
            if mae_subset(fidxs, vals) < mae_subset(fidxs, none_vals)
        )
        req_folds = math.ceil(0.8 * len(w2_folds)) if w2_folds else 1
        # A variant only earns center/scale when it improves BOTH odd & even
        # subsets by >= 0.50 bps AND beats none on >= 80% of individual folds.
        if (
            odd_idx
            and even_idx
            and math.isfinite(score_odd)
            and math.isfinite(score_even)
            and math.isfinite(score)
            and score_odd < none_odd - 0.50
            and score_even < none_even - 0.50
            and improved_folds >= req_folds
            and score < best_score
        ):
            best_variant = variant
            best_score = score
    ablations["selected_time_variant"] = best_variant

    # Fold parity ODD (W1+W3+W5) vs EVEN (W2+W4+W6)
    odd_folds = {"W1", "W3", "W5"}
    even_folds = {"W2", "W4", "W6"}
    for label, fset in (("odd_folds", odd_folds), ("even_folds", even_folds)):
        sub = [rec for rec in oof if str(rec["fold"]) in fset]
        if sub:
            ablations[f"{label}_bubble_mae"] = float(
                np.mean([abs(float(r.get("oof_bubble_p50", r["p50"])) - float(r["realized_delta"])) for r in sub])
            )
            ablations[f"{label}_b0_mr_mae"] = float(
                np.mean([abs(float(r["baseline_p50"]) - float(r["realized_delta"])) for r in sub])
            )
    return ablations


def _attach_causal_oof_combiners(
    oof: Sequence[dict[str, Any]],
    *,
    fits_by_desk: Mapping[str, Mapping[str, Any]],
) -> None:
    """Attach strictly fold-causal 3-desk combiner P50 predictions onto Dev OOF rows."""
    from .desk_models import DESK_SIGNALS, combiner_predict_p50

    for record in oof:
        fold = str(record["fold"])
        origin = int(record["origin_close_epoch"])
        horizon = int(record["horizon"])
        signals = record["signals"]

        # XAU
        xfit = fits_by_desk["XAU"].get(fold)
        if not bool(record.get("xau_open", True)):
            xau_p50 = 0.0
        elif xfit is not None and xfit.training_rows > 0:
            try:
                xau_p50 = combiner_predict_p50(
                    xfit,
                    origin_epoch=origin,
                    horizon_minutes=horizon,
                    baseline_p50_bps=0.0,
                    baseline_sigma_bps=max(float(xfit.residual_sigma_bps), 1.0),
                    signals={k: signals[k] for k in DESK_SIGNALS["XAU"] if k in signals},
                )
            except Exception:
                xau_p50 = 0.0
        else:
            xau_p50 = 0.0

        # HERAT
        hfit = fits_by_desk["HERAT"].get(fold)
        if hfit is not None and hfit.training_rows > 0:
            try:
                herat_p50 = combiner_predict_p50(
                    hfit,
                    origin_epoch=origin,
                    horizon_minutes=horizon,
                    baseline_p50_bps=0.0,
                    baseline_sigma_bps=max(float(hfit.residual_sigma_bps), 1.0),
                    signals={k: signals[k] for k in DESK_SIGNALS["HERAT"] if k in signals},
                )
            except Exception:
                herat_p50 = 0.0
        else:
            herat_p50 = 0.0

        # BUBBLE (zero-anchored; abs_b0_mr participates as a regular specialist)
        bfit = fits_by_desk["BUBBLE"].get(fold)
        if bfit is not None and bfit.training_rows > 0:
            try:
                bubble_p50 = combiner_predict_p50(
                    bfit,
                    origin_epoch=origin,
                    horizon_minutes=horizon,
                    baseline_p50_bps=0.0,
                    baseline_sigma_bps=max(float(bfit.residual_sigma_bps), 1.0),
                    signals={k: signals[k] for k in DESK_SIGNALS["BUBBLE"] if k in signals},
                )
            except Exception:
                bubble_p50 = 0.0
        else:
            bubble_p50 = 0.0

        record["oof_xau_p50"] = float(xau_p50)
        record["oof_herat_p50"] = float(herat_p50)
        record["oof_bubble_p50"] = float(bubble_p50)


def effective_time_variant_for_combiner(
    variant: str, bubble_combiner: Any | None
) -> str:
    """Block TimePillar center shift when the Bubble combiner has zero weight."""

    v = str(variant or "none")
    total_w = (
        sum(abs(float(w)) for w in bubble_combiner.weights)
        if bubble_combiner is not None
        else 0.0
    )
    if total_w <= 1e-12:
        if v == "center_only":
            return "none"
        if v == "both":
            return "scale_only"
    return v


def realized_48_step_path_bps(
    grid: Any, origin_epoch: int, origin_abshodeh_toman: float
) -> np.ndarray | None:
    """Build realized 48-step 5m path (bps vs origin) from closed Abshodeh bars."""

    if grid is None or origin_abshodeh_toman <= 0.0:
        return None
    try:
        series = grid.get("ABSHODEH_PAPER_TOMORROW")
    except KeyError:
        return None
    target_48 = int(origin_epoch) + STEPS_PER_TRAJECTORY * 300
    if series.exact(target_48) is None:
        return None
    left = int(np.searchsorted(series.close_epochs, int(origin_epoch), side="right"))
    right = int(np.searchsorted(series.close_epochs, target_48, side="right"))
    if (right - left) < 6:
        return None
    path = np.zeros(STEPS_PER_TRAJECTORY, dtype=np.float64)
    for step in range(STEPS_PER_TRAJECTORY):
        t_k = int(origin_epoch) + 300 * (step + 1)
        pos = series.last_at_or_before(t_k)
        if pos is None:
            return None
        px = float(series.close[pos])
        if px <= 0.0 or not math.isfinite(px):
            return None
        path[step] = 1.0e4 * math.log(px / float(origin_abshodeh_toman))
    return path


def compute_pathwise_metrics(
    paths_list: Sequence[np.ndarray], realized_list: Sequence[np.ndarray]
) -> dict[str, Any]:
    """48-step pathwise Energy Score, MFE/MAE excursions, peak step & reversal Brier."""

    n = min(len(paths_list), len(realized_list))
    if n == 0:
        return {
            "n_anchors": 0,
            "path_energy_score_bps": None,
            "mfe_mae_bps": None,
            "mae_excursion_mae_bps": None,
            "peak_step_mae": None,
            "reversal_brier": None,
        }
    inv_sqrt_steps = 1.0 / math.sqrt(float(STEPS_PER_TRAJECTORY))
    es_vals: list[float] = []
    mfe_errs: list[float] = []
    mae_exc_errs: list[float] = []
    peak_errs: list[float] = []
    rev_briers: list[float] = []
    for idx in range(n):
        X = np.asarray(paths_list[idx], dtype=np.float64)
        y = np.asarray(realized_list[idx], dtype=np.float64)
        if X.ndim != 2 or X.shape[0] == 0 or X.shape[1] != y.shape[0]:
            continue
        term1 = float(np.mean(np.linalg.norm(X - y[None, :], axis=1)))
        m = X.shape[0]
        if m > 1:
            if m > 128:
                X_sub = X[:128]
            else:
                X_sub = X
            diffs = X_sub[:, None, :] - X_sub[None, :, :]
            pair_norms = np.linalg.norm(diffs, axis=2)
            tri_sum = float(np.sum(pair_norms))
            k = X_sub.shape[0]
            term2 = tri_sum / float(k * (k - 1))
        else:
            term2 = 0.0
        es_vals.append((term1 - 0.5 * term2) * inv_sqrt_steps)
        mfe_pred = float(np.median(np.max(X, axis=1)))
        mfe_true = float(np.max(y))
        mfe_errs.append(abs(mfe_pred - mfe_true))
        mae_pred = float(np.median(np.min(X, axis=1)))
        mae_true = float(np.min(y))
        mae_exc_errs.append(abs(mae_pred - mae_true))
        peak_pred = float(np.median(np.argmax(np.abs(X), axis=1)))
        peak_true = float(np.argmax(np.abs(y)))
        peak_errs.append(abs(peak_pred - peak_true))
        y_rev = 1.0 if (abs(float(y[5])) >= 10.0 and (float(y[47]) - float(y[5])) * float(y[5]) < 0.0) else 0.0
        x_rev = np.where(
            (np.abs(X[:, 5]) >= 10.0) & (((X[:, 47] - X[:, 5]) * X[:, 5]) < 0.0),
            1.0,
            0.0,
        )
        p_rev = float(np.mean(x_rev))
        rev_briers.append((p_rev - y_rev) ** 2)
    return {
        "n_anchors": len(es_vals),
        "path_energy_score_bps": float(np.mean(es_vals)) if es_vals else None,
        "mfe_mae_bps": float(np.mean(mfe_errs)) if mfe_errs else None,
        "mae_excursion_mae_bps": float(np.mean(mae_exc_errs)) if mae_exc_errs else None,
        "peak_step_mae": float(np.mean(peak_errs)) if peak_errs else None,
        "reversal_brier": float(np.mean(rev_briers)) if rev_briers else None,
    }


def run_dev_pipeline(
    dataset: Any,
    offer: Any,
    *,
    horizons: Sequence[int] = (30, 60, 240),
    workers: int = 1,
    seq_threads: int = 1,
    grid: Any | None = None,
    n_paths: int = 128,
) -> dict[str, Any]:
    """Fit every Dev fold, 3 desk combiners, OOF 4A metrics, calibrator & FINAL bundles."""

    from .desk_models import (
        TimePillarModel,
        fit_desk_combiner,
        fit_final_bundle,
        gate_desk_combiner_on_dev_oof,
        run_dev_oof,
        tune_combiner_lambda_on_dev,
    )

    plan = dataset.splits
    if plan is None:
        raise ValueError("dataset must carry chronological splits")
    artifacts: dict[str, Any] = {"horizons": {}, "plan": plan}
    dev_oof_by_horizon: dict[int, list[dict[str, Any]]] = {}

    for horizon in horizons:
        h = int(horizon)
        oof = run_dev_oof(
            dataset, offer, h, workers=workers, seq_threads=seq_threads
        )
        tuning_by_desk = {
            desk: tune_combiner_lambda_on_dev(desk, oof)
            for desk in ("XAU", "HERAT", "BUBBLE")
        }
        fits_by_desk = {desk: tuning["fits"] for desk, tuning in tuning_by_desk.items()}
        _attach_causal_oof_combiners(oof, fits_by_desk=fits_by_desk)

        final_combiners = {}
        desk_authority_gate: dict[str, dict[str, Any]] = {}
        for desk in ("XAU", "HERAT", "BUBBLE"):
            raw_fit = fit_desk_combiner(
                desk,
                oof,
                fit_cutoff_epoch=plan.holdout_start_epoch,
                lam=float(tuning_by_desk[desk]["best_lambda"]),
            )
            gated_fit, gate_info = gate_desk_combiner_on_dev_oof(
                desk,
                raw_fit,
                oof,
                evaluated_folds=fits_by_desk[desk].keys(),
            )
            final_combiners[desk] = gated_fit
            desk_authority_gate[desk] = gate_info
        ablations = _oof_ablations(oof)
        raw_selected_time_variant = str(ablations.get("selected_time_variant", "none"))
        selected_time_variant = effective_time_variant_for_combiner(
            raw_selected_time_variant, final_combiners["BUBBLE"]
        )
        final_time_pillar = TimePillarModel().fit(
            [
                (
                    rec["time_key"],
                    float(rec["realized_delta"]) - float(rec["oof_bubble_p50"]),
                )
                for rec in oof
                if int(rec["target_close_epoch"]) <= int(plan.training_cutoff_epoch)
                and int(rec["label_available_epoch"]) <= int(plan.training_cutoff_epoch)
            ]
        )
        curve = fit_conditional_bubble_curve(
            dataset.for_horizon(h), fit_cutoff_epoch=plan.training_cutoff_epoch
        )
        final_bundle = fit_final_bundle(
            dataset, h, offer, workers=workers, seq_threads=seq_threads
        )
        dev_oof_by_horizon[h] = oof
        artifacts["horizons"][h] = {
            "oof": oof,
            "lambda": float(tuning_by_desk["BUBBLE"]["best_lambda"]),
            "lambda_mae": tuning_by_desk["BUBBLE"]["mae_by_lambda"],
            "desk_lambdas": {d: float(t["best_lambda"]) for d, t in tuning_by_desk.items()},
            "desk_lambda_mae": {
                d: {str(k): v for k, v in t["mae_by_lambda"].items()}
                for d, t in tuning_by_desk.items()
            },
            "combiner_fit": final_combiners["BUBBLE"],
            "combiners": final_combiners,
            "desk_authority_gate": desk_authority_gate,
            "final_bundle": final_bundle,
            "time_pillar": final_time_pillar,
            "raw_selected_time_variant": raw_selected_time_variant,
            "selected_time_variant": selected_time_variant,
            "curve": curve,
            "oof_sessions": len({record["session"] for record in oof}),
            "ablations": ablations,
        }

    # Coherent causal Dev OOF 4A simulation across all available Dev OOF origins
    fold_pools: dict[str, dict[str, np.ndarray]] = {}
    if grid is not None:
        for fold in plan.folds:
            fold_pools[fold.name] = historical_innovation_pool(
                grid, fit_cutoff_epoch=fold.fit_cutoff_epoch
            )
    else:
        empty_pool = {"r_x": np.zeros(0), "r_h": np.zeros(0), "eps_b": np.zeros(0)}
        for fold in plan.folds:
            fold_pools[fold.name] = empty_pool

    oof_by_origin: dict[int, dict[int, dict[str, Any]]] = {}
    for h, oof_list in dev_oof_by_horizon.items():
        for rec in oof_list:
            oof_by_origin.setdefault(int(rec["origin_close_epoch"]), {})[h] = rec

    fold_curves: dict[tuple[str, int], ConditionalBubbleCurve] = {}
    for fold in plan.folds:
        for h in horizons:
            fold_curves[(fold.name, int(h))] = fit_conditional_bubble_curve(
                dataset.for_horizon(int(h)), fit_cutoff_epoch=fold.fit_cutoff_epoch
            )

    dev_4a_records_by_h: dict[int, list[HoldoutAnchorRecord]] = {int(h): [] for h in horizons}
    dev_ra_sigmas_by_h: dict[int, list[float]] = {int(h): [] for h in horizons}

    # ``P0-05``: the 4A forecast must be ex-ante independent of which future
    # labels survived.  Canonical horizons and the canonical representative
    # horizon are fixed up-front; missing label horizons are predicted ex-ante
    # from the fold's already-fitted (<= fold cutoff) bundle + combiner.
    from dataclasses import replace as dataclass_replace

    from .desk_models import fit_desk_combiner, fit_fold_bundle, predict_desk_centers

    canonical_horizons = tuple(sorted(int(h) for h in horizons))
    canonical_rep_h = max(canonical_horizons)
    folds_by_name = {fold.name: fold for fold in plan.folds}
    fold_horizon_predictors: dict[tuple[str, int], tuple[Any, dict[str, Any]]] = {}

    def _fold_horizon_predictor(
        fold_name: str, horizon_minutes: int
    ) -> tuple[Any, dict[str, Any]]:
        key = (str(fold_name), int(horizon_minutes))
        if key not in fold_horizon_predictors:
            fold = folds_by_name[str(fold_name)]
            bundle = fit_fold_bundle(
                dataset,
                fold,
                int(horizon_minutes),
                offer,
                workers=workers,
                seq_threads=seq_threads,
            )
            lambdas = artifacts["horizons"][int(horizon_minutes)].get(
                "desk_lambdas", {}
            )
            combiners = {
                desk: fit_desk_combiner(
                    desk,
                    dev_oof_by_horizon[int(horizon_minutes)],
                    fit_cutoff_epoch=int(fold.fit_cutoff_epoch),
                    lam=float(lambdas.get(desk, 36.0)),
                )
                for desk in ("XAU", "HERAT", "BUBBLE")
            }
            fold_horizon_predictors[key] = (bundle, combiners)
        return fold_horizon_predictors[key]

    def _ex_ante_desk_centers(
        anchor_row: AnchorRow, fold_name: str, horizon_minutes: int
    ) -> dict[str, float] | None:
        try:
            bundle, combiners = _fold_horizon_predictor(fold_name, horizon_minutes)
            anchor = dataclass_replace(
                anchor_row,
                anchor_id=f"{int(anchor_row.origin_close_epoch)}-{int(horizon_minutes)}",
                horizon_minutes=int(horizon_minutes),
                target_close_epoch=int(anchor_row.origin_close_epoch)
                + 60 * int(horizon_minutes),
            )
            enriched, _ = predict_desk_centers(bundle, combiners, [anchor], offer)
        except (KeyError, ValueError):
            return None
        item = enriched[0]
        return {
            "XAU": float(item["xau_p50"]),
            "HERAT": float(item["herat_p50"]),
            "BUBBLE": float(item["bubble_p50"]),
        }

    for origin_ep, hmap in sorted(oof_by_origin.items()):
        any_rec = next(iter(hmap.values()))
        fold_name = str(any_rec["fold"])
        pool = fold_pools[fold_name]
        # Stable representative row: the shortest canonical horizon (always the
        # first label to survive) so the simulation inputs never depend on which
        # longer-horizon labels exist.
        base_horizon = min(canonical_horizons)
        rep_row = (hmap.get(base_horizon) or hmap[min(hmap)])["row"]
        masks = VenueStepMasks.from_calendar(origin_ep)
        desk_curves: dict[str, dict[int, float]] = {
            "XAU": {},
            "HERAT": {},
            "BUBBLE": {},
        }
        for hh in canonical_horizons:
            rec = hmap.get(hh)
            if rec is not None:
                desk_curves["XAU"][hh] = float(rec["oof_xau_p50"])
                desk_curves["HERAT"][hh] = float(rec["oof_herat_p50"])
                desk_curves["BUBBLE"][hh] = float(rec["oof_bubble_p50"])
                continue
            predicted = _ex_ante_desk_centers(rep_row, fold_name, hh)
            for desk in ("XAU", "HERAT", "BUBBLE"):
                desk_curves[desk][hh] = (
                    0.0 if predicted is None else float(predicted[desk])
                )
        drifts = desk_curves_to_step_drifts(desk_curves, masks)
        curve = fold_curves[(fold_name, canonical_rep_h)]
        sim = run_anchor_4a(
            rep_row,
            curve,
            pool,
            n_paths=n_paths,
            seed=4129,
            desk_step_drifts=drifts,
        )
        for hh, rec in sorted(hmap.items()):
            q = dict(sim["quantiles"][hh])
            sig = max(float(sim["sigma_bps"][hh]), 1.0)
            samp = sim["samples"][hh]
            rec["ra_p50"] = float(q["P50"])
            rec["ra_sigma"] = sig
            rec["ra_quantiles"] = q
            dev_ra_sigmas_by_h[hh].append(sig)
            dev_4a_records_by_h[hh].append(
                build_holdout_record(
                    rec["row"],
                    horizon_minutes=hh,
                    raw_quantiles=q,
                    raw_sigma_bps=sig,
                    raw_samples=samp,
                    policy_quantiles=q,
                    policy_sigma_bps=sig,
                    policy_active=True,
                    realized_bps=rec["row"].r_a_bps,
                )
            )

    for h in horizons:
        hh = int(h)
        oof_list = dev_oof_by_horizon[hh]
        sig_floor = float(np.median(dev_ra_sigmas_by_h[hh])) if dev_ra_sigmas_by_h[hh] else 20.0
        calibrator, calibration_fit = fit_staged_calibrator(
            oof_list,
            horizon_minutes=hh,
            fit_cutoff_epoch=plan.holdout_start_epoch,
            floor_sigma_bps=sig_floor,
        )
        dev_recs = dev_4a_records_by_h[hh]
        metrics_4a = compute_horizon_metrics(dev_recs, use_policy=False).__dict__ if dev_recs else {}
        odd_recs = [r for r in dev_recs if any(rec["fold"] in {"W1", "W3", "W5"} and rec["anchor_id"] == r.anchor_id for rec in oof_list)]
        even_recs = [r for r in dev_recs if any(rec["fold"] in {"W2", "W4", "W6"} and rec["anchor_id"] == r.anchor_id for rec in oof_list)]
        dev_ra_std = float(np.std([float(r["realized_ra"]) for r in oof_list], ddof=1)) if len(oof_list) > 1 else sig_floor
        artifacts["horizons"][hh]["calibrator"] = calibrator
        artifacts["horizons"][hh]["calibration_fit"] = calibration_fit
        artifacts["horizons"][hh]["calibration_floor_sigma_bps"] = sig_floor
        artifacts["horizons"][hh]["dev_4a_metrics"] = metrics_4a
        artifacts["horizons"][hh]["dev_4a_odd_metrics"] = compute_horizon_metrics(odd_recs, use_policy=False).__dict__ if odd_recs else {}
        artifacts["horizons"][hh]["dev_4a_even_metrics"] = compute_horizon_metrics(even_recs, use_policy=False).__dict__ if even_recs else {}
        artifacts["horizons"][hh]["dev_ra_empirical_sigma_bps"] = dev_ra_std

    ttm = TtmChallenger(workers=workers).fit(
        dataset.for_horizon(60),
        dataset.for_horizon(240),
        fit_cutoff_epoch=plan.training_cutoff_epoch,
    )
    artifacts["ttm"] = ttm
    return artifacts


def _slice_key(row: AnchorRow, plan: Any | None = None) -> dict[str, str]:
    moment_hour = datetime.fromtimestamp(int(row.origin_close_epoch), TEHRAN_TZ).hour
    odd_sessions: set[str] = set()
    even_sessions: set[str] = set()
    if plan is not None:
        odd_sessions = set(plan.holdout_groups.get("H1", ())) | set(
            plan.holdout_groups.get("H3", ())
        )
        even_sessions = set(plan.holdout_groups.get("H2", ())) | set(
            plan.holdout_groups.get("H4", ())
        )
    return {
        "stride_30m": str(int(row.origin_close_epoch) % 1800 == 0),
        "stride_60m": str(int(row.origin_close_epoch) % 3600 == 0),
        "stride_240m": str(int(row.origin_close_epoch) % 14400 == 0),
        "intraday": (
            "09-13" if 9 <= moment_hour < 13 else
            "13-17" if 13 <= moment_hour < 17 else
            "17-22" if 17 <= moment_hour < 22 else "OFF"
        ),
        "xau_state": "Weekday_XAU_Open" if row.is_xau_open_origin else "XAU_Closed_Weekend",
        "regime": row.bubble_regime_bin,
        "holdout_parity": (
            "ODD" if row.tehran_session_id in odd_sessions else
            "EVEN" if row.tehran_session_id in even_sessions else "OTHER"
        ),
        "dec9_13_news": (
            "True" if "2026-12-09" <= row.tehran_session_id <= "2026-12-13" else "False"
        ),
        "session": row.tehran_session_id,
    }


def _v31_worker(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Isolated read-only V3.1 cycle worker for one unique holdout origin tick.

    ``P0-06``: the frozen comparator must run strictly on archived closed 5m
    OHLCV + macro calendar.  No V3.2 specialist prediction (``ta_xau`` /
    ``ta_herat`` / ``ta_bubble``) and no synthetic TA snapshot JSON is injected,
    so the V3.1 baseline can never inherit current-stage signal lift.
    """

    from core.market_intelligence.pod_orchestrator.desk_xau import synthesize_xau_desk
    from core.market_intelligence.pod_orchestrator.desk_herat import synthesize_herat_desk
    from core.market_intelligence.pod_orchestrator.desk_bubble import synthesize_bubble_desk
    from core.market_intelligence.pod_orchestrator.master_brain import synthesize_master_brain_4a

    tick = int(payload["tick"])
    ohlcv_db = payload["ohlcv_db"]
    macro_db = payload["macro_db"]

    try:
        xau = synthesize_xau_desk(
            [],
            tick_epoch=tick,
            ohlcv_db_path=ohlcv_db,
            macro_calendar_db_path=macro_db or None,
        )
        herat = synthesize_herat_desk(
            [],
            tick_epoch=tick,
            ohlcv_db_path=ohlcv_db,
            ta_snapshot_path=None,
            macro_calendar_db_path=macro_db or None,
            xau_synthesis=xau,
        )
        bubble = synthesize_bubble_desk(
            [],
            tick_epoch=tick,
            ohlcv_db_path=ohlcv_db,
            macro_calendar_db_path=macro_db or None,
            xau_synthesis=xau,
            herat_synthesis=herat,
        )
        brain = synthesize_master_brain_4a(
            xau_synthesis=xau,
            herat_synthesis=herat,
            bubble_synthesis=bubble,
            tick_epoch=tick,
            ohlcv_db_path=ohlcv_db,
        )
        out_h: dict[int, Any] = {}
        for h_int in (30, 60, 240):
            hv = brain.horizons.get(f"{h_int}m")
            if hv is None or hv.quant_branch is None:
                continue
            qb = hv.quant_branch
            out_h[h_int] = {
                "p10_bps": float(qb.p10_bps) if qb.p10_bps is not None else 0.0,
                "p50_bps": float(qb.p50_bps) if qb.p50_bps is not None else 0.0,
                "p90_bps": float(qb.p90_bps) if qb.p90_bps is not None else 0.0,
                "prob_up": float(qb.prob_up) if qb.prob_up is not None else 1.0 / 3.0,
                "prob_range": float(qb.prob_range) if qb.prob_range is not None else 1.0 / 3.0,
                "prob_down": float(qb.prob_down) if qb.prob_down is not None else 1.0 / 3.0,
                "decision_state": str(qb.decision_state),
                "abstain_reason": qb.abstain_reason,
                "status": str(hv.status),
            }
        return {"tick": tick, "ok": True, "horizons": out_h}
    except Exception as error:
        return {"tick": tick, "ok": False, "error": f"{type(error).__name__}: {error}"}


def _v31_quantiles_and_samples(
    p10: float, p50: float, p90: float, *, n: int = 128
) -> tuple[dict[str, float], np.ndarray]:
    """Build monotone skewed quantiles and split-normal samples from V3.1 (P10, P50, P90)."""
    from statistics import NormalDist

    lo = min(float(p10), float(p50))
    hi = max(float(p90), float(p50))
    med = float(p50)
    ratio = 0.6744897501960817 / 1.2815515655446004
    q_map = {
        "P10": lo,
        "P25": med - ratio * (med - lo),
        "P50": med,
        "P75": med + ratio * (hi - med),
        "P90": hi,
    }
    lo_sig = max((med - lo) / 1.2815515655446004, 1.0)
    hi_sig = max((hi - med) / 1.2815515655446004, 1.0)
    nd = NormalDist()
    probs = (np.arange(int(n), dtype=np.float64) + 0.5) / float(n)
    samples = np.asarray(
        [
            med + (lo_sig if p < 0.5 else hi_sig) * nd.inv_cdf(float(p))
            for p in probs
        ],
        dtype=np.float64,
    )
    return q_map, samples


def build_frozen_v31_comparator(
    rows: Sequence[AnchorRow],
    *,
    artifacts: Mapping[str, Any] | None = None,
    ohlcv_db: str | Path,
    macro_db: str | Path,
    workers: int = 1,
    limit: int | None = None,
) -> dict[str, Any]:
    """Run frozen ``pod_orchestrator`` 4A on holdout anchors and return HoldoutAnchorRecords.

    ``artifacts`` is accepted for backwards compatibility only and is ignored
    (deprecated): injecting V3.2 specialist TA predictions or a synthetic TA
    snapshot would make the "frozen V3.1" comparator a renamed V3.2, not a
    genuinely independent baseline.
    """

    del artifacts  # deprecated: the frozen V3.1 baseline never reads V3.2 artifacts
    from concurrent.futures import ProcessPoolExecutor

    target_rows = list(rows if limit is None else rows[: int(limit)])

    by_origin: dict[int, AnchorRow] = {}
    for row in target_rows:
        by_origin.setdefault(int(row.origin_close_epoch), row)

    payloads = [
        {
            "tick": tick,
            "ohlcv_db": str(ohlcv_db),
            "macro_db": str(macro_db or ""),
        }
        for tick in sorted(by_origin)
    ]
    worker_count = max(1, min(int(workers), max(1, len(payloads))))
    if worker_count == 1:
        results = [_v31_worker(p) for p in payloads]
    else:
        with ProcessPoolExecutor(max_workers=worker_count) as pool:
            results = list(pool.map(_v31_worker, payloads, chunksize=8))

    res_by_tick = {int(item["tick"]): item for item in results}
    records: list[HoldoutAnchorRecord] = []
    abstain_count = 0
    failures = sum(1 for item in results if not item.get("ok"))
    last_error = next((str(item.get("error", "")) for item in results if not item.get("ok")), "")

    for row in target_rows:
        tick = int(row.origin_close_epoch)
        h_int = int(row.horizon_minutes)
        tick_res = res_by_tick.get(tick)
        if not tick_res or not tick_res.get("ok") or h_int not in tick_res.get("horizons", {}):
            continue
        qb = tick_res["horizons"][h_int]
        p10 = float(qb["p10_bps"])
        p50 = float(qb["p50_bps"])
        p90 = float(qb["p90_bps"])
        q_map, samples = _v31_quantiles_and_samples(p10, p50, p90, n=128)
        realized = row.r_a_bps
        active = not str(qb["decision_state"]).startswith("ABSTAIN")
        if not active:
            abstain_count += 1
        p_u = max(0.0, float(qb["prob_up"]))
        p_r = max(0.0, float(qb["prob_range"]))
        p_d = max(0.0, float(qb["prob_down"]))
        p_sum = p_u + p_r + p_d
        probs = (
            {"UP": p_u / p_sum, "RANGE": p_r / p_sum, "DOWN": p_d / p_sum}
            if p_sum > 0.0
            else {"UP": 1.0 / 3.0, "RANGE": 1.0 / 3.0, "DOWN": 1.0 / 3.0}
        )
        es = energy_score_bps(samples, realized)
        pred_toman = row.origin_abshodeh_toman * math.exp(p50 / 10000.0)
        records.append(
            HoldoutAnchorRecord(
                anchor_id=row.anchor_id,
                origin_epoch=tick,
                horizon_minutes=h_int,
                tehran_session_id=row.tehran_session_id,
                event_cluster_id=f"session:{row.tehran_session_id}",
                venue_regime="XAU_OPEN" if row.is_xau_open_origin else "XAU_CLOSED",
                is_scheduled=True,
                realized_abshodeh_toman=row.origin_abshodeh_toman * math.exp(realized / 10000.0),
                realized_return_bps=realized,
                realized_class=realized_class(realized, horizon_minutes=h_int),
                raw_pred_toman=pred_toman,
                raw_quantiles_bps=q_map,
                raw_probs=probs,
                raw_energy_score_bps=es,
                policy_active_call=active,
                policy_pred_toman=pred_toman,
                policy_quantiles_bps=q_map,
                policy_probs=probs,
                policy_energy_score_bps=es,
            )
        )
    if not records and failures:
        raise RuntimeError(
            f"frozen V3.1 comparator failed all {failures} ticks; {last_error}"
        )
    by_h: dict[str, Any] = {}
    for h_int in sorted({r.horizon_minutes for r in records}):
        sub = [r for r in records if r.horizon_minutes == h_int]
        by_h[str(h_int)] = compute_horizon_metrics(sub, use_policy=False).__dict__
    return {
        "records": records,
        "by_horizon": by_h,
        "anchor_count": len(records),
        "abstain_count": abstain_count,
        "abstain_rate": float(abstain_count / len(records)) if records else None,
        "failures": failures,
        "last_error": last_error,
    }


def _evaluate_slice_groups(
    records: Sequence[HoldoutAnchorRecord],
    slice_map: Mapping[str, Mapping[str, str]],
) -> dict[str, Any]:
    """Compute metrics across parity, non-overlapping strides, venue, intraday, regime, and news slices."""

    def metrics_by_h(sub: Sequence[HoldoutAnchorRecord]) -> dict[str, Any]:
        out: dict[str, Any] = {
            "all": compute_horizon_metrics(sub, use_policy=True).__dict__ if sub else None,
            "horizons": {},
        }
        for hh in sorted({r.horizon_minutes for r in sub}):
            hsub = [r for r in sub if r.horizon_minutes == hh]
            out["horizons"][str(hh)] = compute_horizon_metrics(hsub, use_policy=True).__dict__
        return out

    parity: dict[str, Any] = {}
    for grp in ("ODD", "EVEN"):
        sub = [r for r in records if slice_map[r.anchor_id]["holdout_parity"] == grp]
        if sub:
            parity[grp] = metrics_by_h(sub)
    for h_grp in ("H1", "H2", "H3", "H4"):
        sub = [r for r in records if slice_map[r.anchor_id]["holdout_group"] == h_grp]
        if sub:
            parity[h_grp] = metrics_by_h(sub)

    non_overlapping: dict[str, Any] = {}
    for hh, key in ((30, "stride_30m"), (60, "stride_60m"), (240, "stride_240m")):
        sub = [
            r
            for r in records
            if r.horizon_minutes == hh and slice_map[r.anchor_id][key] == "True"
        ]
        if sub:
            non_overlapping[f"{hh}m"] = compute_horizon_metrics(sub, use_policy=True).__dict__

    def _group_by_dim(dim: str) -> dict[str, Any]:
        vals = sorted({slice_map[r.anchor_id][dim] for r in records})
        return {
            val: metrics_by_h([r for r in records if slice_map[r.anchor_id][dim] == val])
            for val in vals
        }

    return {
        "holdout_parity": parity,
        "non_overlapping": non_overlapping,
        "xau_state": _group_by_dim("xau_state"),
        "intraday": _group_by_dim("intraday"),
        "regime": _group_by_dim("regime"),
        "dec9_13_news": _group_by_dim("dec9_13_news"),
    }


def run_holdout_pipeline(
    dataset: Any,
    offer: Any,
    artifacts: Mapping[str, Any],
    grid: Any,
    *,
    n_paths: int = 128,
    workers: int = 1,
) -> dict[str, Any]:
    """Evaluate untouched 40-session holdout with coherent 3-desk -> 4A paths."""

    from .desk_models import (
        DESK_SIGNALS,
        combiner_predict_p50,
        fit_b0_mr,
        predict_desk_centers,
    )

    plan = dataset.splits
    if plan is None:
        raise ValueError("dataset must carry chronological splits")
    holdout_sessions = set(plan.holdout_sessions)

    canonical_horizons = tuple(sorted(int(h) for h in artifacts["horizons"]))
    canonical_rep_h = max(canonical_horizons)
    from dataclasses import replace as dataclass_replace

    all_holdout_rows = [
        row
        for row in dataset.rows
        if row.tehran_session_id in holdout_sessions
    ]
    rows_by_origin: dict[int, dict[int, AnchorRow]] = {}
    for row in all_holdout_rows:
        rows_by_origin.setdefault(int(row.origin_close_epoch), {})[int(row.horizon_minutes)] = row

    # ``P0-05``: desk centres are ex-ante quantities.  Every origin contributes
    # ONE stable representative anchor row (the shortest canonical horizon that
    # exists) that is re-stamped to every canonical horizon and scored through
    # the frozen per-horizon bundle.  Which future labels survived in ``hmap``
    # can therefore never change a forecast.
    bases_horizon = min(canonical_horizons)
    representative_rows: dict[int, AnchorRow] = {}
    session_first_origin: dict[str, int] = {}
    for origin_ep, hmap in sorted(rows_by_origin.items()):
        rep = hmap.get(bases_horizon) or hmap[min(hmap)]
        representative_rows[origin_ep] = rep
        sid = str(rep.tehran_session_id)
        if sid not in session_first_origin or origin_ep < session_first_origin[sid]:
            session_first_origin[sid] = origin_ep

    session_pools: dict[str, dict[str, np.ndarray]] = {
        sid: historical_innovation_pool(grid, fit_cutoff_epoch=first_ep)
        for sid, first_ep in session_first_origin.items()
    }
    fallback_pool = historical_innovation_pool(grid, fit_cutoff_epoch=plan.holdout_start_epoch)

    preds_by_key: dict[tuple[int, int], dict[str, Any]] = {}
    fallbacks_by_h: dict[str, dict[str, int]] = {}
    native_desk_mae: dict[str, Any] = {}
    offer_family_masks: dict[str, tuple[str, ...]] = {
        "no_engine_a": ("abs_engine_a",),
        "no_engine_b": ("abs_engine_b",),
        "no_pattern_miner": ("abs_pattern_miner",),
        "no_cross_pod_cond": ("abs_cross_pod_cond",),
        "no_offers_all": (
            "abs_engine_a",
            "abs_engine_b",
            "abs_pattern_miner",
            "abs_cross_pod_cond",
        ),
    }
    for hh in canonical_horizons:
        h_art = artifacts["horizons"][hh]
        synthetic_rows = [
            dataclass_replace(
                rep,
                anchor_id=f"{origin_ep}-{hh}",
                horizon_minutes=int(hh),
                target_close_epoch=int(origin_ep) + 60 * int(hh),
            )
            for origin_ep, rep in sorted(representative_rows.items())
        ]
        enriched, fb = predict_desk_centers(
            h_art["final_bundle"], h_art["combiners"], synthetic_rows, offer
        )
        fallbacks_by_h[str(hh)] = dict(fb)
        tp = h_art["time_pillar"]
        bubble_combiner = h_art["combiners"].get("BUBBLE")
        raw_tp_variant = str(
            h_art.get(
                "raw_selected_time_variant",
                h_art.get("selected_time_variant", "none"),
            )
        )
        tp_variant = effective_time_variant_for_combiner(
            str(h_art.get("selected_time_variant", "none")),
            bubble_combiner,
        )
        for item in enriched:
            bubble_adj, _ = tp.apply(
                item["time_key"], item["bubble_p50"], 10.0, tp_variant
            )
            item["bubble_p50_tp"] = float(bubble_adj)
            raw_time_only_shift = 0.0
            if tp is not None and raw_tp_variant in ("center_only", "both"):
                raw_time_only_shift, _ = tp.apply(
                    item["time_key"], 0.0, 10.0, raw_tp_variant
                )
            item["raw_time_zero_p50"] = float(raw_time_only_shift)
            masked_bubbles: dict[str, float] = {}
            sigs = item["signals"]
            origin_i = int(item["row"].origin_close_epoch)
            for mname, drop_cols in offer_family_masks.items():
                if (
                    bubble_combiner is None
                    or bubble_combiner.training_rows <= 0
                    or sum(abs(float(w)) for w in bubble_combiner.weights) <= 1e-12
                ):
                    masked_bubbles[mname] = float(bubble_adj)
                    continue
                filtered_sigs = {
                    k: (0.0 if k in drop_cols else float(sigs[k]))
                    for k in DESK_SIGNALS["BUBBLE"]
                    if k in sigs
                }
                try:
                    base_b = combiner_predict_p50(
                        bubble_combiner,
                        origin_epoch=origin_i,
                        horizon_minutes=hh,
                        baseline_p50_bps=0.0,
                        baseline_sigma_bps=max(float(bubble_combiner.residual_sigma_bps), 1.0),
                        signals=filtered_sigs,
                    )
                except Exception:
                    base_b = float(item["bubble_p50"])
                adj_b, _ = tp.apply(item["time_key"], base_b, 10.0, tp_variant)
                masked_bubbles[mname] = float(adj_b)
            item["masked_bubble_p50_tp"] = masked_bubbles
            preds_by_key[(int(item["row"].origin_close_epoch), hh)] = item
        labeled: list[tuple[AnchorRow, dict[str, Any]]] = [
            (rows_by_origin[origin_ep][hh], preds_by_key[(origin_ep, hh)])
            for origin_ep in sorted(rows_by_origin)
            if hh in rows_by_origin[origin_ep]
            and (origin_ep, hh) in preds_by_key
        ]
        if labeled:
            native_desk_mae[str(hh)] = {
                "n_rows": len(labeled),
                "xau_mae_bps": float(
                    np.mean([abs(item["xau_p50"] - row.r_x_bps) for row, item in labeled])
                ),
                "x0_zero_mae_bps": float(
                    np.mean([abs(row.r_x_bps) for row, _ in labeled])
                ),
                "herat_mae_bps": float(
                    np.mean([abs(item["herat_p50"] - row.r_h_bps) for row, item in labeled])
                ),
                "h0_zero_mae_bps": float(
                    np.mean([abs(row.r_h_bps) for row, _ in labeled])
                ),
                "bubble_mae_bps": float(
                    np.mean(
                        [abs(item["bubble_p50_tp"] - row.delta_b_bps) for row, item in labeled]
                    )
                ),
                "b0_mr_mae_bps": float(
                    np.mean([abs(item["b0_mr_p50"] - row.delta_b_bps) for row, item in labeled])
                ),
                "abs_unchanged_mae_bps": float(
                    np.mean([abs(row.delta_b_bps) for row, _ in labeled])
                ),
                "time_variant": tp_variant,
            }

    h_group_lookup = {
        s: gname for gname, slist in plan.holdout_groups.items() for s in slist
    }
    slice_map: dict[str, dict[str, str]] = {}
    for row in all_holdout_rows:
        sm = _slice_key(row, plan)
        sm["holdout_group"] = h_group_lookup.get(row.tehran_session_id, "OTHER")
        slice_map[row.anchor_id] = sm

    raw_records: list[HoldoutAnchorRecord] = []
    ablation_maps: dict[str, dict[tuple[int, int], dict[str, Any]]] = {
        "X0": {},
        "H0": {},
        "B0_zero": {},
        "B0_mr": {},
        "B0_mr_plus_XH": {},
    }
    ctrl_240m_records: dict[str, list[HoldoutAnchorRecord]] = {
        "A_B0_zero": [],
        "B_plus_absorption": [],
        "C_plus_time": [],
        "D_full_v32": [],
    }
    offer_ablation_records: dict[str, list[HoldoutAnchorRecord]] = {
        mname: [] for mname in offer_family_masks
    }
    pathwise_v32_paths: list[np.ndarray] = []
    pathwise_b0_paths: list[np.ndarray] = []
    pathwise_realized: list[np.ndarray] = []
    ttm_base_records: list[HoldoutAnchorRecord] = []
    ttm_cand_records: list[HoldoutAnchorRecord] = []
    ttm_base_intraday: list[HoldoutAnchorRecord] = []
    ttm_cand_intraday: list[HoldoutAnchorRecord] = []
    ttm_stats = {"evaluated": 0, "intraday": 0, "overnight": 0, "prefix_frozen_ok": 0, "overnight_identical_ok": 0, "errors": 0}
    calibration_stages: dict[str, int] = {}
    canonical_p50_by_origin: dict[int, dict[int, float]] = {}
    max_identity_err = 0.0
    max_recon_err = 0.0
    details_count = 0

    zero_curve = ConditionalBubbleCurve(flat_p50_bps=0.0, beta_up=0.0, beta_down=0.0)
    ttm_model = artifacts.get("ttm")

    for origin_ep, hmap in sorted(rows_by_origin.items()):
        rep_row = hmap.get(min(canonical_horizons)) or hmap[min(hmap)]
        pool = session_pools.get(rep_row.tehran_session_id, fallback_pool)
        masks = VenueStepMasks.from_calendar(origin_ep)
        rep_curve = artifacts["horizons"][canonical_rep_h]["curve"]

        xau_curve = {
            hh: preds_by_key[(origin_ep, hh)]["xau_p50"]
            for hh in canonical_horizons
            if (origin_ep, hh) in preds_by_key
        }
        herat_curve = {
            hh: preds_by_key[(origin_ep, hh)]["herat_p50"]
            for hh in canonical_horizons
            if (origin_ep, hh) in preds_by_key
        }
        bubble_curve = {
            hh: preds_by_key[(origin_ep, hh)]["bubble_p50_tp"]
            for hh in canonical_horizons
            if (origin_ep, hh) in preds_by_key
        }
        b0mr_curve = {
            hh: preds_by_key[(origin_ep, hh)]["b0_mr_p50"]
            for hh in canonical_horizons
            if (origin_ep, hh) in preds_by_key
        }
        time_zero_curve = {
            hh: preds_by_key[(origin_ep, hh)]["raw_time_zero_p50"]
            for hh in canonical_horizons
            if (origin_ep, hh) in preds_by_key
        }

        full_drifts = desk_curves_to_step_drifts(
            {"XAU": xau_curve, "HERAT": herat_curve, "BUBBLE": bubble_curve}, masks
        )
        sim = run_anchor_4a(
            rep_row,
            rep_curve,
            pool,
            n_paths=n_paths,
            seed=7919,
            desk_step_drifts=full_drifts,
        )
        max_identity_err = max(max_identity_err, float(sim["max_identity_err"]))
        max_recon_err = max(max_recon_err, float(sim["max_recon_err"]))
        canonical_p50_by_origin[origin_ep] = {
            hh: float(sim["quantiles"][hh]["P50"]) for hh in canonical_horizons
        }

        cf_specs = {
            "X0": (desk_curves_to_step_drifts({"XAU": {}, "HERAT": herat_curve, "BUBBLE": bubble_curve}, masks), rep_curve),
            "H0": (desk_curves_to_step_drifts({"XAU": xau_curve, "HERAT": {}, "BUBBLE": bubble_curve}, masks), rep_curve),
            "B0_zero": (desk_curves_to_step_drifts({"XAU": xau_curve, "HERAT": herat_curve, "BUBBLE": {}}, masks), zero_curve),
            "B0_mr": (desk_curves_to_step_drifts({"XAU": {}, "HERAT": {}, "BUBBLE": b0mr_curve}, masks), rep_curve),
            "B0_mr_plus_XH": (desk_curves_to_step_drifts({"XAU": xau_curve, "HERAT": herat_curve, "BUBBLE": b0mr_curve}, masks), rep_curve),
            "B_plus_absorption": (desk_curves_to_step_drifts({"XAU": xau_curve, "HERAT": herat_curve, "BUBBLE": {}}, masks), rep_curve),
            "C_plus_time": (desk_curves_to_step_drifts({"XAU": xau_curve, "HERAT": herat_curve, "BUBBLE": time_zero_curve}, masks), rep_curve),
        }
        cf_sims = {
            cf_name: run_anchor_4a(
                rep_row, cf_curve, pool, n_paths=n_paths, seed=7919, desk_step_drifts=cf_drifts
            )
            for cf_name, (cf_drifts, cf_curve) in cf_specs.items()
        }
        offer_sims: dict[str, dict[str, Any]] = {}
        for mname in offer_family_masks:
            m_curve = {
                hh: preds_by_key[(origin_ep, hh)]["masked_bubble_p50_tp"][mname]
                for hh in canonical_horizons
                if (origin_ep, hh) in preds_by_key
            }
            if all(
                abs(m_curve.get(hh, 0.0) - bubble_curve.get(hh, 0.0)) <= 1e-12
                for hh in canonical_horizons
            ):
                offer_sims[mname] = sim
            else:
                m_drifts = desk_curves_to_step_drifts(
                    {"XAU": xau_curve, "HERAT": herat_curve, "BUBBLE": m_curve},
                    masks,
                )
                offer_sims[mname] = run_anchor_4a(
                    rep_row,
                    rep_curve,
                    pool,
                    n_paths=n_paths,
                    seed=7919,
                    desk_step_drifts=m_drifts,
                )

        if 240 in hmap:
            r_path = realized_48_step_path_bps(
                grid, origin_ep, float(rep_row.origin_abshodeh_toman)
            )
            if r_path is not None:
                pathwise_v32_paths.append(sim["ra_paths_48"])
                pathwise_b0_paths.append(cf_sims["B0_zero"]["ra_paths_48"])
                pathwise_realized.append(r_path)

        for hh, row in sorted(hmap.items()):
            h_art = artifacts["horizons"][hh]
            quantiles = dict(sim["quantiles"][hh])
            sigma = max(float(sim["sigma_bps"][hh]), 1.0)
            samples = sim["samples"][hh]
            venue_state = "XAU_OPEN" if row.is_xau_open_origin else "XAU_CLOSED"
            calibrated_quantiles, stage = calibrate_quantiles(
                h_art["calibrator"],
                h_art["calibration_fit"],
                quantiles,
                horizon_minutes=hh,
                venue_state=venue_state,
                regime=row.bubble_regime_bin,
                origin_epoch=origin_ep,
            )
            calibration_stages[stage] = calibration_stages.get(stage, 0) + 1
            rec_v32 = build_holdout_record(
                row,
                horizon_minutes=hh,
                raw_quantiles=quantiles,
                raw_sigma_bps=sigma,
                raw_samples=samples,
                policy_quantiles=calibrated_quantiles,
                policy_sigma_bps=sigma,
                policy_active=True,
                realized_bps=row.r_a_bps,
            )
            raw_records.append(rec_v32)
            details_count += 1
            for cf_name in ("X0", "H0", "B0_zero", "B0_mr", "B0_mr_plus_XH"):
                cf_res = cf_sims[cf_name]
                ablation_maps[cf_name][(origin_ep, hh)] = {
                    "quantiles": dict(cf_res["quantiles"][hh]),
                    "sigma": float(cf_res["sigma_bps"][hh]),
                    "samples": cf_res["samples"][hh],
                }
            for mname, m_sim in offer_sims.items():
                mq = dict(m_sim["quantiles"][hh])
                ms = max(float(m_sim["sigma_bps"][hh]), 1.0)
                mcal, _ = calibrate_quantiles(
                    h_art["calibrator"],
                    h_art["calibration_fit"],
                    mq,
                    horizon_minutes=hh,
                    venue_state=venue_state,
                    regime=row.bubble_regime_bin,
                    origin_epoch=origin_ep,
                )
                offer_ablation_records[mname].append(
                    build_holdout_record(
                        row,
                        horizon_minutes=hh,
                        raw_quantiles=mq,
                        raw_sigma_bps=ms,
                        raw_samples=m_sim["samples"][hh],
                        policy_quantiles=mcal,
                        policy_sigma_bps=ms,
                        policy_active=True,
                        realized_bps=row.r_a_bps,
                    )
                )
            if hh == 240:
                ctrl_240m_records["D_full_v32"].append(rec_v32)
                for ctrl_name, cf_key in (
                    ("A_B0_zero", "B0_zero"),
                    ("B_plus_absorption", "B_plus_absorption"),
                    ("C_plus_time", "C_plus_time"),
                ):
                    csim = cf_sims[cf_key]
                    cq = dict(csim["quantiles"][240])
                    csig = max(float(csim["sigma_bps"][240]), 1.0)
                    ctrl_240m_records[ctrl_name].append(
                        build_holdout_record(
                            row,
                            horizon_minutes=240,
                            raw_quantiles=cq,
                            raw_sigma_bps=csig,
                            raw_samples=csim["samples"][240],
                            policy_quantiles=cq,
                            policy_sigma_bps=csig,
                            policy_active=True,
                            realized_bps=row.r_a_bps,
                        )
                    )

        if 240 in hmap and ttm_model is not None:
            row_240 = hmap[240]
            try:
                ttm_out = ttm_model.apply(
                    row_240,
                    rep_curve,
                    pool,
                    n_paths=n_paths,
                    seed=104729,
                    desk_step_drifts=full_drifts,
                )
                ttm_stats["evaluated"] += 1
                if ttm_out["overnight"]:
                    ttm_stats["overnight"] += 1
                else:
                    ttm_stats["intraday"] += 1
                if ttm_out["prefix_frozen_ok"]:
                    ttm_stats["prefix_frozen_ok"] += 1
                if ttm_out["overnight_identical_ok"]:
                    ttm_stats["overnight_identical_ok"] += 1
                base_rec = build_holdout_record(
                    row_240,
                    horizon_minutes=240,
                    raw_quantiles=ttm_out["base"],
                    raw_sigma_bps=ttm_out["base_sigma_bps"],
                    raw_samples=ttm_out["base_samples"],
                    policy_quantiles=ttm_out["base"],
                    policy_sigma_bps=ttm_out["base_sigma_bps"],
                    policy_active=True,
                    realized_bps=row_240.r_a_bps,
                )
                cand_rec = build_holdout_record(
                    row_240,
                    horizon_minutes=240,
                    raw_quantiles=ttm_out["ttm"],
                    raw_sigma_bps=ttm_out["ttm_sigma_bps"],
                    raw_samples=ttm_out["ttm_samples"],
                    policy_quantiles=ttm_out["ttm"],
                    policy_sigma_bps=ttm_out["ttm_sigma_bps"],
                    policy_active=True,
                    realized_bps=row_240.r_a_bps,
                )
                ttm_base_records.append(base_rec)
                ttm_cand_records.append(cand_rec)
                if not ttm_out["overnight"]:
                    ttm_base_intraday.append(base_rec)
                    ttm_cand_intraday.append(cand_rec)
            except Exception:
                ttm_stats["errors"] += 1

    evaluation = evaluate_holdout_records(raw_records, plan)
    slices = _evaluate_slice_groups(raw_records, slice_map)

    train_rows = [
        row
        for row in dataset.for_horizon(60)
        if row.tehran_session_id in set(plan.dev_sessions)
    ]
    baseline_fit = fit_b0_mr(train_rows, fit_cutoff_epoch=plan.training_cutoff_epoch)
    ra_sigmas = {
        int(hh): float(h_art.get("dev_ra_empirical_sigma_bps", 35.0))
        for hh, h_art in artifacts["horizons"].items()
    }
    comparators: dict[str, list[HoldoutAnchorRecord]] = {
        "Unchanged": build_comparator_records(
            all_holdout_rows, name="Unchanged", b0_fit=baseline_fit, ra_sigma_by_horizon=ra_sigmas
        ),
    }
    for cf_name in ("X0", "H0", "B0_zero", "B0_mr", "B0_mr_plus_XH"):
        comparators[cf_name] = build_comparator_records(
            all_holdout_rows,
            name=cf_name,
            b0_fit=baseline_fit,
            ra_sigma_by_horizon=ra_sigmas,
            ablation_4a_by_key=ablation_maps[cf_name],
        )

    try:
        frozen_v31 = build_frozen_v31_comparator(
            all_holdout_rows,
            artifacts=artifacts,
            ohlcv_db=str(getattr(grid, "source_path", "") or ""),
            macro_db=str(getattr(dataset, "source_notes", {}).get("macro_db", "")),
            workers=workers,
        )
        if frozen_v31.get("records"):
            comparators["Frozen_V31"] = frozen_v31["records"]
        v31_summary = {
            k: v for k, v in frozen_v31.items() if k != "records"
        }
    except Exception as error:  # pragma: no cover - archive-dependent
        v31_summary = {"status": "ERROR", "error": f"{type(error).__name__}: {error}"}

    bootstrap = compare_with_comparators(raw_records, comparators, n_bootstrap=400)
    comparator_metrics = {
        cname: {
            "all": compute_horizon_metrics(recs, use_policy=True).__dict__ if recs else None,
            "by_horizon": {
                str(hh): compute_horizon_metrics(
                    [r for r in recs if r.horizon_minutes == hh], use_policy=True
                ).__dict__
                for hh in sorted({r.horizon_minutes for r in recs})
            },
        }
        for cname, recs in comparators.items()
    }

    ttm_eval: dict[str, Any] = {"stats": ttm_stats}
    if ttm_base_records and ttm_cand_records:
        ttm_eval["all_240m"] = {
            "base": compute_horizon_metrics(ttm_base_records, use_policy=True).__dict__,
            "ttm": compute_horizon_metrics(ttm_cand_records, use_policy=True).__dict__,
            "paired_bootstrap": compare_with_comparators(
                ttm_cand_records, {"Base_240m": ttm_base_records}, n_bootstrap=400
            ).get("Base_240m"),
        }
    if ttm_base_intraday and ttm_cand_intraday:
        ttm_eval["intraday_240m"] = {
            "base": compute_horizon_metrics(ttm_base_intraday, use_policy=True).__dict__,
            "ttm": compute_horizon_metrics(ttm_cand_intraday, use_policy=True).__dict__,
            "paired_bootstrap": compare_with_comparators(
                ttm_cand_intraday, {"Base_240m_intraday": ttm_base_intraday}, n_bootstrap=400
            ).get("Base_240m_intraday"),
        }

    ablations_240m: dict[str, Any] = {}
    base_a_metrics = (
        compute_horizon_metrics(ctrl_240m_records["A_B0_zero"], use_policy=True).__dict__
        if ctrl_240m_records["A_B0_zero"]
        else None
    )
    for cname, recs in ctrl_240m_records.items():
        if not recs:
            ablations_240m[cname] = None
            continue
        m = compute_horizon_metrics(recs, use_policy=True).__dict__
        if base_a_metrics is not None:
            m["delta_mae_vs_A"] = float(m["abshodeh_mae_toman"] - base_a_metrics["abshodeh_mae_toman"])
            m["delta_es_vs_A"] = float(m["energy_score_bps"] - base_a_metrics["energy_score_bps"])
        ablations_240m[cname] = m

    offer_family_ablations: dict[str, Any] = {}
    v32_all_metrics = compute_horizon_metrics(raw_records, use_policy=True).__dict__ if raw_records else None
    v32_by_h = {
        str(hh): compute_horizon_metrics(
            [r for r in raw_records if r.horizon_minutes == hh], use_policy=True
        ).__dict__
        for hh in sorted({r.horizon_minutes for r in raw_records})
    }
    for mname, recs in offer_ablation_records.items():
        if not recs:
            continue
        all_m = compute_horizon_metrics(recs, use_policy=True).__dict__
        if v32_all_metrics is not None:
            all_m["delta_mae_vs_v32"] = float(all_m["abshodeh_mae_toman"] - v32_all_metrics["abshodeh_mae_toman"])
            all_m["delta_es_vs_v32"] = float(all_m["energy_score_bps"] - v32_all_metrics["energy_score_bps"])
        by_h_m: dict[str, Any] = {}
        for hh in sorted({r.horizon_minutes for r in recs}):
            hm = compute_horizon_metrics([r for r in recs if r.horizon_minutes == hh], use_policy=True).__dict__
            ref_h = v32_by_h.get(str(hh))
            if ref_h is not None:
                hm["delta_mae_vs_v32"] = float(hm["abshodeh_mae_toman"] - ref_h["abshodeh_mae_toman"])
                hm["delta_es_vs_v32"] = float(hm["energy_score_bps"] - ref_h["energy_score_bps"])
            by_h_m[str(hh)] = hm
        offer_family_ablations[mname] = {"all": all_m, "by_horizon": by_h_m}

    bubble_combiner_weights: dict[str, dict[str, dict[str, float]]] = {}
    for hh, h_art in sorted(artifacts["horizons"].items()):
        bubble_combiner_weights[str(hh)] = {}
        for desk_name, fit in h_art.get("combiners", {}).items():
            bubble_combiner_weights[str(hh)][desk_name] = {
                str(cluster.cluster_id): float(weight)
                for cluster, weight in zip(fit.clusters, fit.weights)
            }

    pathwise_metrics = {
        "n_anchors": len(pathwise_realized),
        "V3.2": compute_pathwise_metrics(pathwise_v32_paths, pathwise_realized),
        "B0_zero": compute_pathwise_metrics(pathwise_b0_paths, pathwise_realized),
    }

    return {
        "evaluation": evaluation,
        "slices": slices,
        "native_desk_mae": native_desk_mae,
        "comparator_metrics": comparator_metrics,
        "comparators": {name: len(value) for name, value in comparators.items()},
        "bootstrap": bootstrap,
        "ablations_240m": ablations_240m,
        "offer_family_ablations": offer_family_ablations,
        "bubble_combiner_weights": bubble_combiner_weights,
        "pathwise_metrics": pathwise_metrics,
        "v31": v31_summary,
        "ttm": ttm_eval,
        "physics_checks": {
            "max_identity_err": max_identity_err,
            "max_recon_err": max_recon_err,
            "evaluated_rows": details_count,
            "combiner_fallbacks": fallbacks_by_h,
            "calibration_stages": calibration_stages,
        },
        "canonical_4a_p50_by_origin": {
            str(origin): {str(h): value for h, value in values.items()}
            for origin, values in sorted(canonical_p50_by_origin.items())
        },
        "n_paths": int(n_paths),
    }


# ---------------------------------------------------------------------------
# Future-label invariance
# ---------------------------------------------------------------------------
def verify_future_label_invariance(
    dataset: Any,
    offer_features: Any,
    workers: int = 1,
    *,
    horizon_minutes: int = 60,
) -> dict[str, float]:
    """Mutate every unknown future label, refit W6 + combiner, expect 0.0 diff."""

    from dataclasses import replace as dataclass_replace

    from .desk_models import (
        fit_desk_combiner,
        fit_fold_bundle,
        predict_fold,
        run_dev_oof,
    )

    plan = dataset.splits
    if plan is None:
        raise ValueError("dataset must carry chronological splits")
    fold = plan.folds[-1]
    cutoff = int(fold.fit_cutoff_epoch)

    def refit(current: Any) -> tuple[list[float], list[float]]:
        bundle = fit_fold_bundle(
            current, fold, horizon_minutes, offer_features, workers=workers
        )
        eval_rows = [
            row
            for row in current.for_horizon(horizon_minutes)
            if row.origin_close_epoch <= cutoff and row.label_available_epoch <= cutoff
        ]
        bundle_predictions = [item["p50"] for item in predict_fold(bundle, eval_rows, offer_features)]
        oof = run_dev_oof(current, offer_features, horizon_minutes, workers=workers)
        fit = fit_desk_combiner(
            "BUBBLE", oof, fit_cutoff_epoch=cutoff, lam=36.0
        )
        from .desk_models import combiner_predict_p50

        combiner_predictions: list[float] = []
        if fit.training_rows > 0:
            for item in oof:
                if int(item["origin_close_epoch"]) <= cutoff:
                    continue
                try:
                    value = combiner_predict_p50(
                        fit,
                        origin_epoch=int(item["origin_close_epoch"]),
                        horizon_minutes=int(horizon_minutes),
                        baseline_p50_bps=0.0,
                        baseline_sigma_bps=max(float(fit.residual_sigma_bps), 1.0),
                        signals=item["signals"],
                    )
                except Exception:  # pragma: no cover - degenerate tiny fold
                    continue
                combiner_predictions.append(value)
        return bundle_predictions, combiner_predictions

    baseline_bundle, baseline_combiner = refit(dataset)
    mutated_rows = tuple(
        dataclass_replace(
            row,
            delta_b_bps=row.delta_b_bps + 5000.0,
            r_a_bps=row.r_a_bps + 5000.0,
        )
        if row.target_close_epoch > cutoff
        else row
        for row in dataset.rows
    )
    mutated = dataclass_replace(dataset, rows=mutated_rows)
    mutated_bundle, mutated_combiner = refit(mutated)
    bundle_diff = max(
        (abs(left - right) for left, right in zip(baseline_bundle, mutated_bundle)),
        default=0.0,
    )
    combiner_diff = max(
        (abs(left - right) for left, right in zip(baseline_combiner, mutated_combiner)),
        default=0.0,
    )
    return {
        "max_abs_pred_diff": float(max(bundle_diff, combiner_diff)),
        "bundle_max_abs_pred_diff": float(bundle_diff),
        "combiner_max_abs_pred_diff": float(combiner_diff),
        "evaluated_rows": float(len(baseline_bundle)),
        "mutated_rows": float(
            sum(1 for row in dataset.rows if row.target_close_epoch > cutoff)
        ),
    }


def verify_missing_horizon_label_invariance(
    dataset: Any,
    offer_features: Any,
    grid: Any,
    *,
    artifacts: Mapping[str, Any] | None = None,
    workers: int = 1,
    n_paths: int = 32,
) -> dict[str, float]:
    """``P1-05``: label availability at other horizons may never move a forecast.

    Several holdout origins are re-simulated with the dataset keeping ``{30}``,
    ``{30, 60}`` and ``{30, 60, 240}`` future labels.  Because desk centres are
    predicted ex-ante across all canonical horizons, the 30m and 60m 4A p50s
    must be bit-identical in every variant (``0.0`` diff).
    """

    from dataclasses import replace as dataclass_replace

    plan = dataset.splits
    if plan is None:
        raise ValueError("dataset must carry chronological splits")
    canonical_horizons = (30, 60, 240)
    if artifacts is None:
        artifacts = run_dev_pipeline(
            dataset,
            offer_features,
            horizons=canonical_horizons,
            workers=workers,
            grid=grid,
            n_paths=n_paths,
        )
    holdout_sessions = set(plan.holdout_sessions)
    rows_by_origin: dict[int, dict[int, AnchorRow]] = {}
    for row in dataset.rows:
        if row.tehran_session_id not in holdout_sessions:
            continue
        rows_by_origin.setdefault(int(row.origin_close_epoch), {})[
            int(row.horizon_minutes)
        ] = row
    complete = [
        origin
        for origin, hmap in sorted(rows_by_origin.items())
        if all(h in hmap for h in canonical_horizons)
    ]
    chosen = (complete or sorted(rows_by_origin))[:4]
    if not chosen:
        raise ValueError("dataset carries no holdout origins to audit")
    chosen_sessions: set[str] = set()
    for origin in chosen:
        for row in rows_by_origin[origin].values():
            chosen_sessions.add(row.tehran_session_id)
    sliced_plan = dataclass_replace(
        plan,
        holdout_sessions=tuple(
            session for session in plan.holdout_sessions if session in chosen_sessions
        ),
        holdout_groups={
            key: [session for session in value if session in chosen_sessions]
            for key, value in plan.holdout_groups.items()
        },
    )
    sliced_rows = tuple(
        row for row in dataset.rows if int(row.origin_close_epoch) in set(chosen)
    )
    sliced = dataclass_replace(
        dataset,
        rows=sliced_rows,
        sessions=tuple(sorted({row.tehran_session_id for row in sliced_rows})),
        splits=sliced_plan,
    )
    keep_cutoff = int(plan.training_cutoff_epoch)

    def _keep_only(keep: tuple[int, ...]) -> Any:
        keep_set = {int(value) for value in keep}
        masked_rows = tuple(
            row
            for row in sliced.rows
            if int(row.horizon_minutes) in keep_set
            or int(row.target_close_epoch) <= keep_cutoff
        )
        return dataclass_replace(sliced, rows=masked_rows)

    variants: dict[tuple[int, ...], dict[int, dict[int, float]]] = {}
    for keep in ((30,), (30, 60), canonical_horizons):
        result = run_holdout_pipeline(
            _keep_only(keep),
            offer_features,
            artifacts,
            grid,
            n_paths=n_paths,
            workers=workers,
        )
        variants[keep] = {
            int(origin): {int(h): float(value) for h, value in values.items()}
            for origin, values in result["canonical_4a_p50_by_origin"].items()
        }
    full = variants[canonical_horizons]
    common = sorted(
        set(full) & set(variants[(30,)]) & set(variants[(30, 60)])
    )
    diffs = {30: 0.0, 60: 0.0}
    for origin in common:
        for horizon, keep in ((30, (30,)), (60, (30, 60))):
            reference = full[origin][horizon]
            variant_value = variants[keep].get(origin, {}).get(horizon)
            if variant_value is None:
                continue
            diffs[horizon] = max(diffs[horizon], abs(float(variant_value) - reference))
    return {
        "max_abs_p50_diff_30m": float(diffs[30]),
        "max_abs_p50_diff_60m": float(diffs[60]),
        "max_abs_p50_diff_bps": float(max(diffs[30], diffs[60])),
        "evaluated_origins": float(len(common)),
        "evaluated_horizons": float(len(canonical_horizons)),
    }
