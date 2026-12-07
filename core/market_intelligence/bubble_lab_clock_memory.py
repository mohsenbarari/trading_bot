"""Adaptive Clock-Hour (Time-of-Day) Memory & 10-Day Cutoff Ablation.

Tests whether a strictly causal rolling Tehran clock-hour memory (7-day fast
regime + 45-day structural seasonality + daily non-overlapping enforcement +
fast miss-streak kill switch) improves upon the current live Bubble Shadow
models across (30m, 45m, 60m, 240m) AND on raw Abshodeh price returns (60m, 240m).
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from typing import Any, Callable, Sequence

import numpy as np

from core.market_intelligence.bubble_lab_calendar import (
    HorizonLabels,
    horizon_spec,
    label_trading_time_horizons,
    nonoverlapping_indices,
)
from core.market_intelligence.bubble_lab_dual_memory import (
    _evaluate_predictions,
    _settlement_buckets,
    evaluate_dual_memory_from_frozen_specs,
    fit_control_model_params,
    predict_control_from_params,
    time_decayed_pattern_lift,
)
from core.market_intelligence.bubble_lab_models import fit_lightgbm
from core.market_intelligence.bubble_lab_patterns import (
    bar_event_aggregates,
    build_token_streams,
    fit_control_baseline,
    fold_pattern_features,
    iso_weeks,
    mine_atomic_events,
    mine_composite_patterns,
    mine_gapped_sequences,
    mine_stumpy_motifs,
    score_candidates,
    serialize_pattern_specs,
)
from core.market_intelligence.bubble_lab_tape import EventTape, LabBarDataset

TEHRAN_TZ = timezone(timedelta(hours=3, minutes=30))
SESSION_HOURS: tuple[int, ...] = tuple(range(9, 22))
DEFAULT_BUBBLE_HORIZONS: tuple[str, ...] = ("30m", "45m", "60m", "240m")
DEFAULT_PRICE_HORIZONS: tuple[str, ...] = ("60m", "240m")
DUAL_MEMORY_HORIZONS: frozenset[str] = frozenset({"30m", "45m", "60m"})

CLOCK_HOUR_FEATURE_NAMES: tuple[str, ...] = (
    "clock_recent_lift_bps",
    "clock_struct_lift_bps",
    "clock_recent_up_prob",
    "clock_regime_shift_bps",
)

BUBBLE_ARMS: tuple[str, ...] = (
    "zero_change",
    "current_live_shadow",
    "clock_direct_7d",
    "clock_only_lgbm",
    "live_plus_clock_lgbm",
    "live_plus_clock_residual",
)

PRICE_ARMS: tuple[str, ...] = (
    "zero_change",
    "clock_absh_7d",
    "clock_absh_45d",
    "clock_absh_tuned",
)


def compute_adaptive_clock_hour_features(
    bar_epochs: np.ndarray,
    target_values: np.ndarray,
    maturity_epoch: np.ndarray,
    *,
    short_half_life_days: float = 7.0,
    long_half_life_days: float = 45.0,
    min_day_spacing_seconds: int = 12 * 3600,
    short_prior_k: float = 5.0,
    long_prior_k: float = 10.0,
    short_min_neff: float = 2.5,
    long_min_neff: float = 5.0,
    cap_bps: float = 25.0,
    ewma_alpha: float = 0.35,
) -> tuple[np.ndarray, dict[str, Any]]:
    """Compute 4 strictly causal Tehran clock-hour memory features per 5m bar."""

    epochs = np.asarray(bar_epochs, dtype=np.int64)
    vals = np.asarray(target_values, dtype=np.float64)
    mat_arr = np.asarray(maturity_epoch, dtype=np.int64)
    n = int(epochs.size)
    out = np.zeros((n, len(CLOCK_HOUR_FEATURE_NAMES)), dtype=np.float32)
    if n == 0:
        return out, {"hours": []}

    n_buckets = len(SESSION_HOURS)
    bucket_of_bar = np.full(n, -1, dtype=np.int64)
    for t in range(n):
        hr = datetime.fromtimestamp(int(epochs[t]), TEHRAN_TZ).hour
        if 9 <= hr <= 21:
            bucket_of_bar[t] = hr - 9

    hl_s_sec = max(float(short_half_life_days) * 86_400.0, 1.0)
    hl_l_sec = max(float(long_half_life_days) * 86_400.0, 1.0)
    day_spacing = max(int(min_day_spacing_seconds), 3600)

    sw_s = np.zeros(n_buckets, dtype=np.float64)
    swx_s = np.zeros(n_buckets, dtype=np.float64)
    sw2_s = np.zeros(n_buckets, dtype=np.float64)
    sw_up_s = np.zeros(n_buckets, dtype=np.float64)

    sw_l = np.zeros(n_buckets, dtype=np.float64)
    swx_l = np.zeros(n_buckets, dtype=np.float64)
    sw2_l = np.zeros(n_buckets, dtype=np.float64)

    ewma_hit = np.full(n_buckets, 0.55, dtype=np.float64)
    settled_n = np.zeros(n_buckets, dtype=np.int64)
    miss_streak = np.zeros(n_buckets, dtype=np.int64)
    last_settled_origin = np.full(n_buckets, -10**12, dtype=np.int64)

    buckets = _settlement_buckets(epochs, mat_arr, vals)

    for t in range(n):
        t_ep = int(epochs[t])
        if t > 0:
            dt = max(0.0, float(t_ep - int(epochs[t - 1])))
            if dt > 0.0:
                dec_s = 0.5 ** (dt / hl_s_sec)
                sw_s *= dec_s
                swx_s *= dec_s
                sw_up_s *= dec_s
                sw2_s *= dec_s * dec_s

                dec_l = 0.5 ** (dt / hl_l_sec)
                sw_l *= dec_l
                swx_l *= dec_l
                sw2_l *= dec_l * dec_l

        for s in buckets[t]:
            b = int(bucket_of_bar[s])
            if b < 0:
                continue
            s_ep = int(epochs[s])
            if s_ep - int(last_settled_origin[b]) < day_spacing:
                continue
            last_settled_origin[b] = s_ep
            val = float(vals[s])
            age = max(0.0, float(t_ep - s_ep))
            w_s = 0.5 ** (age / hl_s_sec)
            w_l = 0.5 ** (age / hl_l_sec)

            if sw_s[b] > 1e-12 and sw2_s[b] > 1e-18 and abs(val) >= 1e-12:
                n_eff_prev = (sw_s[b] * sw_s[b]) / sw2_s[b]
                prev_mean = swx_s[b] / sw_s[b]
                if n_eff_prev >= float(short_min_neff) and abs(prev_mean) >= 1e-12:
                    hit = 1.0 if (val > 0.0) == (prev_mean > 0.0) else 0.0
                    ewma_hit[b] = (1.0 - ewma_alpha) * ewma_hit[b] + ewma_alpha * hit
                    settled_n[b] += 1
                    miss_streak[b] = 0 if hit > 0.5 else int(miss_streak[b]) + 1

            sw_s[b] += w_s
            swx_s[b] += w_s * val
            sw2_s[b] += w_s * w_s
            sw_up_s[b] += w_s * (1.0 if val > 0.0 else 0.0)

            sw_l[b] += w_l
            swx_l[b] += w_l * val
            sw2_l[b] += w_l * w_l

        cur_b = int(bucket_of_bar[t])
        if cur_b < 0:
            out[t, 2] = 0.5
            continue

        killed = (miss_streak[cur_b] >= 2) or (
            settled_n[cur_b] >= 4 and ewma_hit[cur_b] < 0.45
        )
        recent_lift = 0.0
        if not killed and sw_s[cur_b] > 1e-12 and sw2_s[cur_b] > 1e-18:
            n_eff_s = (sw_s[cur_b] * sw_s[cur_b]) / sw2_s[cur_b]
            if n_eff_s >= float(short_min_neff):
                mean_s = swx_s[cur_b] / sw_s[cur_b]
                recent_lift = float(
                    np.clip(
                        mean_s * (n_eff_s / (n_eff_s + float(short_prior_k))),
                        -float(cap_bps),
                        float(cap_bps),
                    )
                )

        struct_lift = 0.0
        if sw_l[cur_b] > 1e-12 and sw2_l[cur_b] > 1e-18:
            n_eff_l = (sw_l[cur_b] * sw_l[cur_b]) / sw2_l[cur_b]
            if n_eff_l >= float(long_min_neff):
                mean_l = swx_l[cur_b] / sw_l[cur_b]
                struct_lift = float(
                    np.clip(
                        mean_l * (n_eff_l / (n_eff_l + float(long_prior_k))),
                        -float(cap_bps),
                        float(cap_bps),
                    )
                )

        up_prob = (sw_up_s[cur_b] + 2.5) / (sw_s[cur_b] + 5.0)
        out[t, 0] = recent_lift
        out[t, 1] = struct_lift
        out[t, 2] = up_prob
        out[t, 3] = recent_lift - struct_lift

    hour_diag: list[dict[str, Any]] = []
    for b, hr in enumerate(SESSION_HOURS):
        n_eff_s = (
            (sw_s[b] * sw_s[b]) / sw2_s[b]
            if (sw_s[b] > 1e-12 and sw2_s[b] > 1e-18)
            else 0.0
        )
        n_eff_l = (
            (sw_l[b] * sw_l[b]) / sw2_l[b]
            if (sw_l[b] > 1e-12 and sw2_l[b] > 1e-18)
            else 0.0
        )
        killed = bool(
            (miss_streak[b] >= 2) or (settled_n[b] >= 4 and ewma_hit[b] < 0.45)
        )
        recent_l = 0.0
        if not killed and n_eff_s >= float(short_min_neff):
            recent_l = float(
                np.clip(
                    (swx_s[b] / sw_s[b]) * (n_eff_s / (n_eff_s + float(short_prior_k))),
                    -float(cap_bps),
                    float(cap_bps),
                )
            )
        struct_l = 0.0
        if n_eff_l >= float(long_min_neff):
            struct_l = float(
                np.clip(
                    (swx_l[b] / sw_l[b]) * (n_eff_l / (n_eff_l + float(long_prior_k))),
                    -float(cap_bps),
                    float(cap_bps),
                )
            )
        hour_diag.append(
            {
                "tehran_hour": f"{hr:02d}:00",
                "recent_lift_bps": round(recent_l, 2),
                "struct_lift_bps": round(struct_l, 2),
                "recent_up_prob": round(float((sw_up_s[b] + 2.5) / (sw_s[b] + 5.0)), 3),
                "n_eff_days": round(float(n_eff_s), 2),
                "killed": killed,
            }
        )
    return out, {"hours": hour_diag}


def _eval_vs_ref(
    actual_bps: np.ndarray,
    pred_bps: np.ndarray,
    scale_toman: np.ndarray,
    ref_mae_bps: float | None = None,
) -> dict[str, Any]:
    res = _evaluate_predictions(actual_bps, pred_bps, scale_toman, baseline_mae_bps=ref_mae_bps)
    res["delta_vs_ref_pct"] = res.pop("delta_vs_baseline_pct", None)
    return res


def _slice_eval(
    bar_epochs: np.ndarray,
    labels: HorizonLabels,
    target_bps: np.ndarray,
    eval_idx: np.ndarray,
    preds_by_arm: dict[str, np.ndarray],
    arm_order: Sequence[str],
    ref_arm: str,
    scale_toman: np.ndarray,
) -> dict[str, dict[str, dict[str, Any]]]:
    idx = np.asarray(eval_idx, dtype=np.int64)
    if idx.size == 0:
        empty = {a: _eval_vs_ref(np.array([]), np.array([]), np.array([])) for a in arm_order}
        return {"all": empty, "intraday": empty, "overnight": empty, "nonoverlapping": empty}

    ov = np.asarray(labels.crosses_overnight[idx], dtype=bool)
    nonov_idx = nonoverlapping_indices(bar_epochs, labels.maturity_epoch, idx)
    slices = {
        "all": idx,
        "intraday": idx[~ov],
        "overnight": idx[ov],
        "nonoverlapping": nonov_idx,
    }
    out: dict[str, dict[str, dict[str, Any]]] = {}
    for slice_name, s_idx in slices.items():
        ref_eval = _eval_vs_ref(target_bps[s_idx], preds_by_arm[ref_arm][s_idx], scale_toman[s_idx])
        ref_mae = float(ref_eval["mae_bps"]) if ref_eval["mae_bps"] is not None else None
        arm_map: dict[str, dict[str, Any]] = {}
        for arm in arm_order:
            arm_map[arm] = _eval_vs_ref(
                target_bps[s_idx],
                preds_by_arm[arm][s_idx],
                scale_toman[s_idx],
                ref_mae_bps=None if arm == ref_arm else ref_mae,
            )
        out[slice_name] = arm_map
    return out


def _tune_1d_lambda(base_pred: np.ndarray, sig: np.ndarray, y_val: np.ndarray) -> float:
    best_lam = 0.0
    best_mae = float("inf")
    for lam in (0.0, 0.05, 0.10, 0.15, 0.25, 0.35, 0.50, 0.75, 1.0):
        pred = base_pred + lam * sig
        mae = float(np.mean(np.abs(y_val - pred)))
        if mae < best_mae - 1e-9:
            best_mae = mae
            best_lam = float(lam)
    return best_lam


def _tune_2d_clock_weights(
    c_short: np.ndarray, c_long: np.ndarray, y_val: np.ndarray
) -> tuple[float, float]:
    best_w = (0.0, 0.0)
    best_mae = float(np.mean(np.abs(y_val)))
    grid = (0.0, 0.25, 0.50, 0.75, 1.0)
    for ws in grid:
        for wl in grid:
            pred = ws * c_short + wl * c_long
            mae = float(np.mean(np.abs(y_val - pred)))
            if mae < best_mae - 1e-9:
                best_mae = mae
                best_w = (float(ws), float(wl))
    return best_w


def _verdict(
    slice_metrics: dict[str, dict[str, dict[str, Any]]],
    ref_arm: str,
    candidate_arms: Sequence[str],
    keep_label: str,
) -> dict[str, Any]:
    all_m = slice_metrics.get("all", {})
    nonov_m = slice_metrics.get("nonoverlapping", {})
    ref_all = all_m.get(ref_arm, {})
    ref_nonov = nonov_m.get(ref_arm, {})
    r_all = ref_all.get("mae_bps")
    r_nov = ref_nonov.get("mae_bps")
    r_dir = ref_all.get("dir_acc")
    best_arm = ref_arm
    best_mae = r_all if r_all is not None else float("inf")
    winners: list[str] = []
    for arm in candidate_arms:
        ma = all_m.get(arm, {})
        mn = nonov_m.get(arm, {})
        mae_a = ma.get("mae_bps")
        mae_n = mn.get("mae_bps")
        dir_a = ma.get("dir_acc")
        if mae_a is None or mae_n is None or r_all is None or r_nov is None:
            continue
        if mae_a < best_mae:
            best_mae = mae_a
            best_arm = arm
        if mae_a < r_all and mae_n < r_nov and (r_dir is None or (dir_a is not None and dir_a >= r_dir - 0.005)):
            winners.append(arm)
    status = "PROMOTE" if winners else ("MARGINAL" if best_arm != ref_arm else keep_label)
    return {"status": status, "best_arm": best_arm, "promotable_arms": winners}


def _hourly_archive_vs_recent_table(
    bar_epochs: np.ndarray,
    labels: HorizonLabels,
    target_bps: np.ndarray,
    scale_toman: np.ndarray,
    cutoff_epoch: int,
) -> list[dict[str, Any]]:
    tehran_hrs = np.array([datetime.fromtimestamp(int(ep), TEHRAN_TZ).hour for ep in bar_epochs.tolist()])
    ok = labels.matched() & np.isfinite(target_bps) & (~labels.crosses_overnight)
    pre_mask = ok & (labels.maturity_epoch <= cutoff_epoch)
    rec_mask = ok & (bar_epochs > cutoff_epoch)
    rows: list[dict[str, Any]] = []
    for hr in SESSION_HOURS:
        hm_pre = pre_mask & (tehran_hrs == hr)
        hm_rec = rec_mask & (tehran_hrs == hr)
        rows.append(
            {
                "tehran_hour": f"{hr:02d}:00",
                "archive_n": int(np.count_nonzero(hm_pre)),
                "archive_mean_bps": round(float(target_bps[hm_pre].mean()), 2) if np.any(hm_pre) else None,
                "archive_up_pct": round(100.0 * float(np.mean(target_bps[hm_pre] > 0.0)), 1) if np.any(hm_pre) else None,
                "recent10d_n": int(np.count_nonzero(hm_rec)),
                "recent10d_mean_bps": round(float(target_bps[hm_rec].mean()), 2) if np.any(hm_rec) else None,
                "recent10d_mean_toman": int(round(float(np.mean(target_bps[hm_rec] * scale_toman[hm_rec] / 10_000.0)))) if np.any(hm_rec) else None,
                "recent10d_up_pct": round(100.0 * float(np.mean(target_bps[hm_rec] > 0.0)), 1) if np.any(hm_rec) else None,
            }
        )
    return rows


def run_clock_memory_10d_ablation(
    dataset: LabBarDataset,
    tape: EventTape,
    *,
    bubble_horizons: Sequence[str] = DEFAULT_BUBBLE_HORIZONS,
    price_horizons: Sequence[str] = DEFAULT_PRICE_HORIZONS,
    test_days: int = 10,
    embargo_seconds: int = 86_400,
    val_fraction: float = 0.15,
    min_support: int = 30,
    min_weeks: int = 3,
    min_t_stat: float = 2.0,
    half_life_days: float = 14.0,
    fast_half_life_hours: float = 6.0,
    short_clock_half_life_days: float = 7.0,
    long_clock_half_life_days: float = 45.0,
    n_jobs: int = 8,
    seed: int = 0,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Run strictly causal 10-day frozen-cutoff ablation for Clock-Hour Memory."""

    from core.market_intelligence.bubble_lab_shadow import _design_for_horizon

    all_horizons = tuple(dict.fromkeys(list(bubble_horizons) + list(price_horizons)))
    specs = tuple(horizon_spec(h) for h in all_horizons)
    labels_by_horizon = label_trading_time_horizons(
        dataset.bar_end_epoch, dataset.bubble_bps, specs
    )
    bar_epochs = np.asarray(dataset.bar_end_epoch, dtype=np.int64)
    cutoff_epoch = int(bar_epochs[-1]) - int(test_days) * 86_400

    aggregates = bar_event_aggregates(tape, dataset)
    streams_all = build_token_streams(tape, dataset, np.arange(dataset.n_bars, dtype=np.int64))
    weeks = iso_weeks(bar_epochs)
    intrabar = dataset.matrix(dataset.intrabar_feature_names)
    parity = np.asarray(dataset.parity_price_toman, dtype=np.float64)
    absh_px = np.asarray(dataset.channel_price_toman, dtype=np.float64)
    ep_to_idx = {int(ep): idx for idx, ep in enumerate(bar_epochs.tolist())}

    bubble_results: dict[str, Any] = {}
    for h_name in bubble_horizons:
        labels = labels_by_horizon[h_name]
        target = np.asarray(labels.target_change_bps, dtype=np.float64)
        matched = np.flatnonzero(labels.matched() & np.isfinite(target))
        pre_idx = matched[labels.maturity_epoch[matched] <= cutoff_epoch]
        test_idx = matched[bar_epochs[matched] > cutoff_epoch]
        if pre_idx.size < 40 or test_idx.size < 10:
            raise ValueError(f"insufficient rows for {h_name}: pre={pre_idx.size}, test={test_idx.size}")

        val_n = min(max(int(round(pre_idx.size * float(val_fraction))), 25), max(pre_idx.size // 3, 1))
        h_val_idx = pre_idx[-val_n:]
        train_cutoff = int(bar_epochs[int(h_val_idx[0])]) - int(embargo_seconds)
        h_train_idx = pre_idx[labels.maturity_epoch[pre_idx] <= train_cutoff]
        if h_train_idx.size < 30:
            h_train_idx = pre_idx[:-val_n]

        use_dual = h_name in DUAL_MEMORY_HORIZONS
        if use_dual:
            ctrl_params = fit_control_model_params(dataset, labels, h_train_idx)
            control = predict_control_from_params(dataset, labels.crosses_overnight, ctrl_params)
        else:
            ctrl_params = None
            control = fit_control_baseline(dataset, labels, h_train_idx)
        excess = target - control

        candidates = mine_atomic_events(dataset, h_train_idx, h_name, aggregates=aggregates)
        candidates += mine_gapped_sequences(
            tape, dataset, h_train_idx, h_name,
            min_support=min_support, min_weeks=min_weeks,
            streams=streams_all.for_train(h_train_idx), weeks=weeks,
        )
        candidates += mine_stumpy_motifs(dataset, h_train_idx, h_name, m=12, max_motifs=12, backend="auto")
        score_candidates(candidates, excess, h_train_idx, weeks)
        level1 = sorted(
            [p for p in candidates if p.selectable(min_support=min_support, min_weeks=min_weeks, min_t_stat=min_t_stat)],
            key=lambda p: -abs(p.train_t_stat),
        )
        composites = mine_composite_patterns(dataset, h_name, level1)
        score_candidates(composites, excess, h_train_idx, weeks)
        candidates += composites
        selected_ids = {
            p.pattern_id for p in candidates
            if p.selectable(min_support=min_support, min_weeks=min_weeks, min_t_stat=min_t_stat)
        }
        selected_patterns = [p for p in candidates if p.pattern_id in selected_ids]

        if use_dual and ctrl_params is not None:
            decayed = [
                replace(
                    p,
                    shrunk_lift_bps=time_decayed_pattern_lift(
                        p.mask, h_train_idx, excess, bar_epochs, half_life_days=half_life_days
                    )[0],
                )
                if p.pattern_id in selected_ids
                else p
                for p in candidates
            ]
            frozen_specs = serialize_pattern_specs(decayed, selected_ids)
            live_pat, _ = evaluate_dual_memory_from_frozen_specs(
                dataset, tape, frozen_specs, ctrl_params,
                horizon=h_name, half_life_hours=fast_half_life_hours, sparse_mode=True,
            )
        else:
            live_pat = fold_pattern_features(dataset, selected_patterns)

        clock_mat, clock_diag = compute_adaptive_clock_hour_features(
            bar_epochs,
            excess,
            labels.maturity_epoch,
            short_half_life_days=short_clock_half_life_days,
            long_half_life_days=long_clock_half_life_days,
        )

        n_bars = dataset.n_bars
        preds_by_arm: dict[str, np.ndarray] = {
            "zero_change": np.zeros(n_bars, dtype=np.float64),
            "clock_direct_7d": clock_mat[:, 0].astype(np.float64),
        }
        lgbm_designs = {
            "current_live_shadow": _design_for_horizon(
                dataset, dataset.quote_feature_names, labels.crosses_overnight,
                extra=np.hstack([intrabar, live_pat]),
            ),
            "clock_only_lgbm": _design_for_horizon(
                dataset, dataset.quote_feature_names, labels.crosses_overnight,
                extra=np.hstack([intrabar, clock_mat]),
            ),
            "live_plus_clock_lgbm": _design_for_horizon(
                dataset, dataset.quote_feature_names, labels.crosses_overnight,
                extra=np.hstack([intrabar, live_pat, clock_mat]),
            ),
        }
        for arm_name, design in lgbm_designs.items():
            reg = fit_lightgbm(
                design[h_train_idx], target[h_train_idx], seed=seed, n_jobs=n_jobs,
                X_val=design[h_val_idx] if h_val_idx.size >= 20 else None,
                y_val=target[h_val_idx] if h_val_idx.size >= 20 else None,
            )
            preds_by_arm[arm_name] = np.asarray(reg.predict(design), dtype=np.float64)

        clk_sig = clock_mat[:, 0].astype(np.float64)
        lam_clk = _tune_1d_lambda(preds_by_arm["current_live_shadow"][h_val_idx], clk_sig[h_val_idx], target[h_val_idx])
        preds_by_arm["live_plus_clock_residual"] = preds_by_arm["current_live_shadow"] + lam_clk * clk_sig

        slices = _slice_eval(bar_epochs, labels, target, test_idx, preds_by_arm, BUBBLE_ARMS, "current_live_shadow", parity)
        verdict = _verdict(slices, "current_live_shadow", ("clock_direct_7d", "clock_only_lgbm", "live_plus_clock_lgbm", "live_plus_clock_residual"), "KEEP_CURRENT_SHADOW")
        bubble_results[h_name] = {
            "minutes": int(labels.minutes),
            "live_mode": "dual_memory_sparse" if use_dual else "baseline_static",
            "train_n": int(h_train_idx.size),
            "val_n": int(h_val_idx.size),
            "test_n": int(test_idx.size),
            "tuned_clock_lambda": float(lam_clk),
            "clock_hours_end": clock_diag["hours"],
            "archive_vs_recent10d_hours": _hourly_archive_vs_recent_table(bar_epochs, labels, target, parity, cutoff_epoch),
            "slices": slices,
            "verdict": verdict,
        }
        if progress is not None:
            cur_m = slices["all"]["current_live_shadow"]["mae_bps"]
            clk_m = slices["all"]["live_plus_clock_lgbm"]["mae_bps"]
            res_m = slices["all"]["live_plus_clock_residual"]["mae_bps"]
            progress(f"bubble {h_name}: cur_live={cur_m} +clock_lgbm={clk_m} +clock_res={res_m} (lam={lam_clk}) verdict={verdict['status']}")

    price_results: dict[str, Any] = {}
    for h_name in price_horizons:
        labels = labels_by_horizon[h_name]
        ret_bps = np.full(dataset.n_bars, np.nan, dtype=np.float64)
        for i in range(dataset.n_bars):
            if not labels.matched()[i]:
                continue
            ti = ep_to_idx.get(int(labels.maturity_epoch[i]))
            if ti is not None and absh_px[i] > 0.0 and absh_px[ti] > 0.0:
                ret_bps[i] = 10_000.0 * (absh_px[ti] - absh_px[i]) / absh_px[i]

        matched = np.flatnonzero(np.isfinite(ret_bps))
        pre_idx = matched[labels.maturity_epoch[matched] <= cutoff_epoch]
        test_idx = matched[bar_epochs[matched] > cutoff_epoch]
        if pre_idx.size < 40 or test_idx.size < 10:
            continue
        val_n = min(max(int(round(pre_idx.size * float(val_fraction))), 25), max(pre_idx.size // 3, 1))
        h_val_idx = pre_idx[-val_n:]
        absh_clock_mat, absh_clock_diag = compute_adaptive_clock_hour_features(
            bar_epochs,
            ret_bps,
            labels.maturity_epoch,
            short_half_life_days=short_clock_half_life_days,
            long_half_life_days=long_clock_half_life_days,
            cap_bps=35.0,
        )
        ws, wl = _tune_2d_clock_weights(
            absh_clock_mat[h_val_idx, 0].astype(np.float64),
            absh_clock_mat[h_val_idx, 1].astype(np.float64),
            ret_bps[h_val_idx],
        )
        preds_px = {
            "zero_change": np.zeros(dataset.n_bars, dtype=np.float64),
            "clock_absh_7d": absh_clock_mat[:, 0].astype(np.float64),
            "clock_absh_45d": absh_clock_mat[:, 1].astype(np.float64),
            "clock_absh_tuned": ws * absh_clock_mat[:, 0].astype(np.float64) + wl * absh_clock_mat[:, 1].astype(np.float64),
        }
        slices_px = _slice_eval(bar_epochs, labels, ret_bps, test_idx, preds_px, PRICE_ARMS, "zero_change", absh_px)
        verdict_px = _verdict(slices_px, "zero_change", ("clock_absh_7d", "clock_absh_45d", "clock_absh_tuned"), "NO_CLOCK_EDGE")
        price_results[h_name] = {
            "minutes": int(labels.minutes),
            "test_n": int(test_idx.size),
            "tuned_weights": {"w_short_7d": ws, "w_long_45d": wl},
            "clock_hours_end": absh_clock_diag["hours"],
            "archive_vs_recent10d_hours": _hourly_archive_vs_recent_table(bar_epochs, labels, ret_bps, absh_px, cutoff_epoch),
            "slices": slices_px,
            "verdict": verdict_px,
        }
        if progress is not None:
            z_m = slices_px["all"]["zero_change"]["mae_bps"]
            c7_m = slices_px["all"]["clock_absh_7d"]["mae_bps"]
            ct_m = slices_px["all"]["clock_absh_tuned"]["mae_bps"]
            progress(f"abshodeh_price {h_name}: zero={z_m} clock7d={c7_m} tuned={ct_m} (w={ws},{wl}) verdict={verdict_px['status']}")

    promote_bubble = [h for h in bubble_horizons if bubble_results[h]["verdict"]["status"] == "PROMOTE"]
    return {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "test_days": int(test_days),
        "cutoff_epoch": int(cutoff_epoch),
        "last_bar_epoch": int(bar_epochs[-1]),
        "short_clock_half_life_days": float(short_clock_half_life_days),
        "long_clock_half_life_days": float(long_clock_half_life_days),
        "overall_verdict": {
            "bubble_promote_horizons": promote_bubble,
            "status": "PROMOTE" if promote_bubble else "KEEP_CURRENT_SHADOW",
        },
        "bubble_horizons": bubble_results,
        "abshodeh_price_horizons": price_results,
    }


def render_clock_memory_10d_md(report: dict[str, Any]) -> str:
    ov = report.get("overall_verdict") or {}
    lines = [
        "# Adaptive Clock-Hour Memory 10-Day Frozen-Cutoff Ablation",
        "",
        f"- Generated (UTC): `{report.get('generated_at_utc', '')}`",
        f"- Frozen Cutoff Epoch: `{report.get('cutoff_epoch')}` -> Last Bar: `{report.get('last_bar_epoch')}` (`test_days={report.get('test_days')}`)",
        f"- Clock Half-Lives: short=`{report.get('short_clock_half_life_days')}d`, long=`{report.get('long_clock_half_life_days')}d`",
        f"- Overall Bubble Verdict: **`{ov.get('status')}`** (promotable: `{ov.get('bubble_promote_horizons')}`)",
        "",
        "## Part A: Bubble Path (`vs current_live_shadow`)",
        "",
    ]
    for h_name, h_doc in (report.get("bubble_horizons") or {}).items():
        v = h_doc.get("verdict") or {}
        lines.extend(
            [
                f"### Bubble `{h_name}` (`{h_doc.get('live_mode')}`) — Verdict: `{v.get('status')}` (best: `{v.get('best_arm')}`, `lam={h_doc.get('tuned_clock_lambda')}`)",
                "",
                "| Slice | Arm | n | MAE (bps) | MAE (Toman) | Skill vs Zero | vs Current Shadow | Dir Acc |",
                "|---|---|---:|---:|---:|---:|---:|---:|",
            ]
        )
        for s_name in ("all", "intraday", "overnight", "nonoverlapping"):
            arm_map = (h_doc.get("slices") or {}).get(s_name) or {}
            for arm in BUBBLE_ARMS:
                m = arm_map.get(arm) or {}
                lines.append(
                    f"| `{s_name}` | `{arm}` | {m.get('n', 0)} | {m.get('mae_bps')} | "
                    f"{m.get('mae_toman')} | {m.get('skill_vs_zero_pct')}% | {m.get('delta_vs_ref_pct')}% | {m.get('dir_acc')} |"
                )
        lines.append("")

    lines.extend(["## Part B: Raw Abshodeh Price Returns (`vs zero_change`)", ""])
    for h_name, p_doc in (report.get("abshodeh_price_horizons") or {}).items():
        v = p_doc.get("verdict") or {}
        tw = p_doc.get("tuned_weights") or {}
        lines.extend(
            [
                f"### Abshodeh Price `{h_name}` — Verdict: `{v.get('status')}` (best: `{v.get('best_arm')}`, weights=`{tw}`)",
                "",
                "| Slice | Arm | n | MAE (bps) | MAE (Toman) | Skill vs Zero | Dir Acc |",
                "|---|---|---:|---:|---:|---:|---:|",
            ]
        )
        for s_name in ("all", "intraday", "overnight", "nonoverlapping"):
            arm_map = (p_doc.get("slices") or {}).get(s_name) or {}
            for arm in PRICE_ARMS:
                m = arm_map.get(arm) or {}
                lines.append(
                    f"| `{s_name}` | `{arm}` | {m.get('n', 0)} | {m.get('mae_bps')} | "
                    f"{m.get('mae_toman')} | {m.get('skill_vs_zero_pct')}% | {m.get('dir_acc')} |"
                )
        lines.extend(
            [
                "",
                f"#### Abshodeh `{h_name}` Hourly Cycle: Full Archive (pre-cutoff) vs Last 10 Days",
                "",
                "| Tehran Hour | Archive n | Archive Mean (bps) | Archive Up% | Last 10d n | Last 10d Mean (bps) | Last 10d Mean (Toman) | Last 10d Up% |",
                "|---|---:|---:|---:|---:|---:|---:|---:|",
            ]
        )
        for row in p_doc.get("archive_vs_recent10d_hours") or []:
            lines.append(
                f"| `{row['tehran_hour']}` | {row['archive_n']} | {row['archive_mean_bps']} | {row['archive_up_pct']}% | "
                f"{row['recent10d_n']} | {row['recent10d_mean_bps']} | {row['recent10d_mean_toman']} | {row['recent10d_up_pct']}% |"
            )
        lines.append("")
    return "\n".join(lines)


def save_clock_memory_report(out_dir: str | Path, report: dict[str, Any]) -> tuple[Path, Path]:
    dest = Path(out_dir)
    dest.mkdir(parents=True, exist_ok=True)
    json_path = dest / "clock_memory_10d_report.json"
    md_path = dest / "clock_memory_10d_report.md"
    json_path.write_text(
        json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    md_path.write_text(render_clock_memory_10d_md(report), encoding="utf-8")
    return json_path, md_path
