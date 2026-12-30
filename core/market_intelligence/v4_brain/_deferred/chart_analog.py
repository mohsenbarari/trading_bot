"""Vectorized 3-View Multi-Scale Chart Analog Matcher for V4.0.1.

Hardened zero-lookahead invariants:
- ``resample_1m_to_5m_closes`` stamps completed 5m bars at **bucket-CLOSE**
  ``(bar_open // step_sec + 1) * step_sec`` so queries at ``T`` never peek into ``[T, T+5m)``.
- Forward returns match strictly using **signed post-target lag** ``[0, max_lag_sec]``
  and mask candidates by ``(cand_ep <= qep - gap_sec) & (cand_tgt_ep <= qep)``.
- Windows spanning overnight/weekend closures are rejected (no stitched multi-day shapes).
- Additive zero-crossing series (bubble/spread/residual) use ``std`` directly for volatility,
  and relative flat epsilon prevents ``10``-Toman jitter from looking like a trend.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Sequence

import numpy as np

from .clock_calendar import tehran_clock_fields


@dataclass(frozen=True)
class AnalogViewResult:
    pred_bps: float
    prob_up: float
    q10_bps: float
    q90_bps: float
    match_count: int
    mean_corr: float


def resample_1m_to_5m_closes(
    bar_epochs: np.ndarray,
    closes: np.ndarray,
    *,
    step_sec: int = 300,
    positive_only: bool = False,
) -> tuple[np.ndarray, np.ndarray]:
    """Resample 1m open-stamped bars into completed 5m bars stamped at **bucket-CLOSE**.

    A 1m bar opened in ``[B, B + step_sec)`` completes inside ``(B, B + step_sec]`` and
    is stamped at ``B + step_sec`` so ``bar_close <= T`` is strictly causal.
    """
    step_i = int(step_sec)
    if step_i <= 0:
        raise ValueError(f"step_sec must be > 0, got {step_sec!r}")
    if len(bar_epochs) == 0:
        return np.empty(0, dtype=np.int64), np.empty(0, dtype=np.float64)
    ep = np.asarray(bar_epochs, dtype=np.int64)
    cl = np.asarray(closes, dtype=np.float64)
    fin = np.isfinite(cl) & (cl > 0.0) if positive_only else np.isfinite(cl)
    ep = ep[fin]
    cl = cl[fin]
    if len(ep) == 0:
        return np.empty(0, dtype=np.int64), np.empty(0, dtype=np.float64)
    if len(ep) > 1 and not np.all(ep[:-1] <= ep[1:]):
        ord_i = np.argsort(ep, kind="mergesort")
        ep = ep[ord_i]
        cl = cl[ord_i]
    # Stamp at bucket CLOSE: [B, B+300) -> B+300
    close_buckets = ((ep // step_i) + 1) * step_i
    uniq, idx_rev = np.unique(close_buckets[::-1], return_index=True)
    last_idx = (len(close_buckets) - 1) - idx_rev
    order = np.argsort(uniq)
    return uniq[order], cl[last_idx[order]]


def _build_zscored_windows(
    epochs: np.ndarray,
    series: np.ndarray,
    win_len: int,
    *,
    step_sec: int = 300,
    max_gap_factor: float = 1.5,
    is_additive: bool = False,
    valid_mask: np.ndarray | None = None,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Build unit-norm z-scored contiguous windows ``(M, win_len)`` and valid end indices."""
    ep = np.asarray(epochs, dtype=np.int64)
    arr = np.asarray(series, dtype=np.float64)
    n = len(arr)
    if n < win_len or len(ep) != n:
        return (
            np.empty((0, win_len), dtype=np.float64),
            np.empty(0, dtype=np.int64),
            np.empty(0, dtype=np.float64),
        )
    wins = np.lib.stride_tricks.sliding_window_view(arr, win_len)
    finite = np.all(np.isfinite(wins), axis=1)
    # Reject windows that stitch across overnight / weekend / 17:00-18:00 ET maintenance closures
    max_span = int(max(1, win_len - 1) * int(step_sec) * float(max_gap_factor))
    span_ok = (ep[win_len - 1 :] - ep[: n - win_len + 1]) <= max_span
    ep_diffs = np.diff(ep)
    if len(ep_diffs) >= max(1, win_len - 1):
        max_bar_gap = int(step_sec) * 3
        diff_wins = np.lib.stride_tricks.sliding_window_view(ep_diffs, win_len - 1) if win_len > 1 else np.zeros((n, 1), dtype=np.int64)
        gap_ok = np.all((diff_wins > 0) & (diff_wins <= max_bar_gap), axis=1) if win_len > 1 else np.ones(n, dtype=bool)
        span_ok = span_ok & gap_ok
    finite = finite & span_ok
    if valid_mask is not None:
        finite = finite & np.asarray(valid_mask[win_len - 1 :], dtype=bool)
    ends = np.flatnonzero(finite) + (win_len - 1)
    if len(ends) == 0:
        return (
            np.empty((0, win_len), dtype=np.float64),
            np.empty(0, dtype=np.int64),
            np.empty(0, dtype=np.float64),
        )
    W = wins[ends - (win_len - 1)].astype(np.float64, copy=True)
    means = np.mean(W, axis=1, keepdims=True)
    stds = np.std(W, axis=1, keepdims=True)
    # Relative flat threshold on price series prevents 10-Toman jitter becoming unit trends
    flat_thr = np.full_like(stds, 1e-3) if is_additive else np.maximum(1e-6, 1e-6 * np.abs(means))
    nonzero = np.isfinite(stds[:, 0]) & (stds[:, 0] > flat_thr[:, 0])
    W = W[nonzero]
    ends = ends[nonzero]
    stds = stds[nonzero]
    means = means[nonzero]
    Wn = (W - means) / (stds * math.sqrt(float(win_len)))
    if is_additive:
        vols = stds[:, 0]
    else:
        vols = stds[:, 0] / np.maximum(np.abs(means[:, 0]), 1e-9) * 10_000.0
    return Wn, ends.astype(np.int64), vols.astype(np.float64)


def _weighted_quantile(vals: np.ndarray, weights: np.ndarray, q: float) -> float:
    order = np.argsort(vals)
    vs = vals[order]
    ws = weights[order]
    cdf = np.cumsum(ws)
    total = float(cdf[-1])
    if total <= 1e-12:
        return float(np.quantile(vals, q))
    cdf = cdf / total
    pos = int(np.searchsorted(cdf, q, side="left"))
    pos = min(max(pos, 0), len(vs) - 1)
    return float(vs[pos])


def _weighted_summary(
    y_vals: np.ndarray,
    corrs: np.ndarray,
    *,
    cand_eps: np.ndarray | None = None,
    min_sep_sec: int = 0,
    min_corr: float = 0.70,
    top_k: int = 35,
    fallback_k: int = 12,
    uncond_q10: float | None = None,
    uncond_q90: float | None = None,
) -> tuple[float, float, float, float, int, float]:
    if len(y_vals) == 0:
        return 0.0, 0.5, -25.0, 25.0, 0, 0.0
    pos_mask = np.isfinite(corrs) & np.isfinite(y_vals) & (corrs > 0.0)
    if not np.any(pos_mask):
        return 0.0, 0.5, -25.0, 25.0, 0, 0.0
    hi_mask = pos_mask & (corrs >= float(min_corr))

    def _nms_select(mask: np.ndarray, cap_k: int) -> np.ndarray:
        if cap_k <= 0:
            return np.empty(0, dtype=np.int64)
        c_idx = np.flatnonzero(mask)
        if len(c_idx) == 0:
            return np.empty(0, dtype=np.int64)
        sub_ord = c_idx[np.argsort(-corrs[c_idx])]
        if cand_eps is not None and min_sep_sec > 0 and len(sub_ord) > 1:
            selected: list[int] = []
            sel_eps: list[int] = []
            for idx_c in sub_ord:
                ep_c = int(cand_eps[idx_c])
                if all(abs(ep_c - s_ep) >= min_sep_sec for s_ep in sel_eps):
                    selected.append(int(idx_c))
                    sel_eps.append(ep_c)
                    if len(selected) >= cap_k:
                        break
            return np.asarray(selected, dtype=np.int64) if selected else sub_ord[:cap_k]
        return sub_ord[:cap_k]

    # Check >= 5 strictly AFTER greedy temporal NMS so overlapping copies never starve fallback!
    idx_hi = _nms_select(hi_mask, top_k) if np.any(hi_mask) else np.empty(0, dtype=np.int64)
    if len(idx_hi) >= 5:
        idx = idx_hi
    else:
        idx = _nms_select(pos_mask, min(fallback_k, int(np.sum(pos_mask))))
    c_sel = np.clip(corrs[idx], 0.01, 1.0)
    y_sel = y_vals[idx]
    w = c_sel ** 2
    w_sum = float(np.sum(w))
    if w_sum <= 1e-12:
        return 0.0, 0.5, -25.0, 25.0, 0, 0.0
    w_n = w / w_sum
    # Empirical-Bayes shrinkage toward (0.0, 0.5) prevents corr=0.02 matches emitting prob=0.99
    shrink = w_sum / (w_sum + 2.0)
    raw_mean = float(np.sum(w_n * y_sel))
    pred = raw_mean * shrink
    # Exact zero returns count 0.5 (neutral), avoiding systematic downward bias
    up_ind = np.where(y_sel > 0.0, 1.0, np.where(y_sel < 0.0, 0.0, 0.5))
    prob_up = 0.5 + (float(np.sum(w_n * up_ind)) - 0.5) * shrink
    var = float(np.sum(w_n * ((y_sel - raw_mean) ** 2)))
    sd = math.sqrt(max(var, 4.0))
    has_uncond = (
        uncond_q10 is not None
        and uncond_q90 is not None
        and math.isfinite(float(uncond_q10))
        and math.isfinite(float(uncond_q90))
    )
    if len(y_sel) >= 8:
        q10 = _weighted_quantile(y_sel, w_n, 0.10)
        q90 = _weighted_quantile(y_sel, w_n, 0.90)
    elif has_uncond:
        # Center on UNSHRUNK raw_mean before applying the SINGLE shrink step below!
        q10 = raw_mean - 1.28 * sd
        q90 = raw_mean + 1.28 * sd
    else:
        # Without finite unconditional priors, center directly on shrunk pred to stay aligned.
        q10 = pred - 1.28 * sd
        q90 = pred + 1.28 * sd
    # Shrink quantiles toward causal unconditional quantiles when sample/corr is weak
    if has_uncond:
        q10 = shrink * q10 + (1.0 - shrink) * float(uncond_q10)
        q90 = shrink * q90 + (1.0 - shrink) * float(uncond_q90)
    q10 = min(q10, pred)
    q90 = max(q90, pred)
    prob_up = max(0.01, min(0.99, prob_up))
    return pred, prob_up, q10, q90, int(len(idx)), float(np.mean(c_sel))


class ChartAnalogEngine:
    """Fast vectorized multi-scale causal chart analog engine over completed bars."""

    def __init__(
        self,
        bar_epochs_5m: np.ndarray,
        shape_values: np.ndarray,
        target_values_for_horizon: np.ndarray,
        *,
        is_additive_target: bool = False,
        is_additive_shape: bool | None = None,
        scales_bars: Sequence[int] = (12, 24, 48),  # 60m, 120m, 240m on 5m bars
        max_horizon_sec: int = 14_400,
        bar_step_sec: int | None = None,
    ) -> None:
        ep = np.asarray(bar_epochs_5m, dtype=np.int64)
        sh = np.asarray(shape_values, dtype=np.float64)
        tv = np.asarray(target_values_for_horizon, dtype=np.float64)
        if not (len(ep) == len(sh) == len(tv)):
            raise ValueError(f"Array length mismatch: ep={len(ep)}, shape={len(sh)}, target={len(tv)}")
        if len(ep) > 1 and not np.all(ep[:-1] <= ep[1:]):
            ord_i = np.argsort(ep, kind="mergesort")
            ep = ep[ord_i]
            sh = sh[ord_i]
            tv = tv[ord_i]

        self.epochs = ep
        self.shape_vals = sh
        self.target_vals = tv
        self.is_additive_target = bool(is_additive_target)
        self.is_additive_shape = bool(is_additive_target) if is_additive_shape is None else bool(is_additive_shape)
        self.scales = tuple(int(s) for s in scales_bars)
        self.max_horizon_sec = int(max_horizon_sec)
        if bar_step_sec is not None:
            self.bar_step_sec = max(60, int(bar_step_sec))
        elif len(ep) >= 5:
            diffs = np.diff(ep)
            pos_diffs = diffs[diffs > 0]
            self.bar_step_sec = int(np.median(pos_diffs)) if len(pos_diffs) else 300
        else:
            self.bar_step_sec = 300

        n = len(self.epochs)
        self.hours = np.empty(n, dtype=np.int8)
        self.wdays = np.empty(n, dtype=np.int8)
        for i in range(n):
            clk = tehran_clock_fields(int(self.epochs[i]))
            self.hours[i] = int(clk["tehran_hour"])
            self.wdays[i] = int(clk["jalali_weekday"])

        self._windows: dict[int, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}
        for wl in self.scales:
            self._windows[wl] = _build_zscored_windows(
                self.epochs,
                self.shape_vals,
                wl,
                step_sec=self.bar_step_sec,
                is_additive=self.is_additive_shape,
            )

    def _compute_forward_returns_bps(
        self,
        end_indices: np.ndarray,
        horizon_sec: int,
        *,
        max_lag_sec: int = 600,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Compute causal forward returns AND actual resolved target epochs (signed lag ``>= 0``)."""
        cand_ep = self.epochs[end_indices]
        tgt_ep = cand_ep + int(horizon_sec)
        t_idx = np.searchsorted(self.epochs, tgt_ep, side="left")
        y = np.full(len(end_indices), np.nan, dtype=np.float64)
        actual_tgt_ep = np.full(len(end_indices), np.iinfo(np.int64).max, dtype=np.int64)
        in_bounds = t_idx < len(self.epochs)
        ok_idx = np.flatnonzero(in_bounds)
        if len(ok_idx) == 0:
            return y, actual_tgt_ep
        ti = t_idx[ok_idx]
        # Signed post-target lag: 0 <= actual_ep - tgt_ep <= max_lag_sec (never negative!)
        lag = self.epochs[ti] - tgt_ep[ok_idx]
        lag_ok = (lag >= 0) & (lag <= int(max_lag_sec))
        ok_idx = ok_idx[lag_ok]
        ti = ti[lag_ok]
        ei = end_indices[ok_idx]
        v0 = self.target_vals[ei]
        v1 = self.target_vals[ti]
        fin = np.isfinite(v0) & np.isfinite(v1)
        if self.is_additive_target:
            y[ok_idx[fin]] = v1[fin] - v0[fin]
            actual_tgt_ep[ok_idx[fin]] = self.epochs[ti[fin]]
        else:
            pos = fin & (v0 > 0.0) & (v1 > 0.0)
            y[ok_idx[pos]] = np.log(v1[pos] / v0[pos]) * 10_000.0
            actual_tgt_ep[ok_idx[pos]] = self.epochs[ti[pos]]
        return y, actual_tgt_ep

    def query_batch(
        self,
        query_epochs: np.ndarray,
        *,
        horizon_sec: int,
        mode: str = "PURE_SHAPE",  # PURE_SHAPE | CONTEXT_CHAINED
        min_corr: float = 0.70,
        top_k: int = 35,
        max_lookback_sec: int | None = None,
        hour_tol: int = 1,
        require_same_weekend_group: bool = False,
        vol_ratio_band: tuple[float, float] = (0.35, 2.8),
        min_gap_sec: int | None = None,
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        """Vectorized batch analog query across valid scales with zero forward-target leakage."""
        if mode not in ("PURE_SHAPE", "CONTEXT_CHAINED"):
            raise ValueError(f"Unsupported ChartAnalogEngine mode: {mode!r}")
        m = len(query_epochs)
        pred_out = np.zeros(m, dtype=np.float64)
        prob_out = np.full(m, 0.5, dtype=np.float64)
        q10_out = np.full(m, -25.0, dtype=np.float64)
        q90_out = np.full(m, 25.0, dtype=np.float64)
        cnt_out = np.zeros(m, dtype=np.int32)
        corr_out = np.zeros(m, dtype=np.float64)
        if m == 0 or len(self.epochs) == 0:
            return pred_out, prob_out, q10_out, q90_out, cnt_out, corr_out

        # Enforce hard lower bound: never allow min_gap_sec smaller than horizon_sec
        base_gap = max(self.max_horizon_sec, int(horizon_sec))
        gap_sec = max(base_gap, int(min_gap_sec)) if min_gap_sec is not None else base_gap
        max_q_age = max(600, int(self.bar_step_sec * 1.5))

        # Store wl inside each scale tuple to prevent zip misalignment when a scale is empty
        scale_data: list[
            tuple[int, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]
        ] = []
        for wl in self.scales:
            Wn, ends, vols = self._windows[wl]
            if len(ends) == 0:
                continue
            cand_ep = self.epochs[ends]
            cand_y, cand_tgt_ep = self._compute_forward_returns_bps(ends, horizon_sec)
            valid_y = np.isfinite(cand_y)
            if not np.any(valid_y):
                continue
            scale_data.append(
                (
                    wl,
                    Wn[valid_y],
                    cand_ep[valid_y],
                    cand_tgt_ep[valid_y],
                    vols[valid_y],
                    self.hours[ends[valid_y]],
                    self.wdays[ends[valid_y]],
                    cand_y[valid_y],
                )
            )
        if not scale_data:
            return pred_out, prob_out, q10_out, q90_out, cnt_out, corr_out

        max_span_map = {
            wl: int(max(1, wl - 1) * self.bar_step_sec * 1.5) for wl in self.scales
        }

        for i in range(m):
            qep = int(query_epochs[i])
            pos = int(np.searchsorted(self.epochs, qep, side="right")) - 1
            if pos < 0 or (qep - int(self.epochs[pos])) > max_q_age:
                continue
            qclk = tehran_clock_fields(qep)
            q_hour = int(qclk["tehran_hour"])
            q_wday = int(qclk["jalali_weekday"])
            q_is_wknd = q_wday == 6

            all_preds: list[float] = []
            all_probs: list[float] = []
            all_q10: list[float] = []
            all_q90: list[float] = []
            all_cnt = 0
            all_corr: list[float] = []

            for wl, Wn, cand_ep, cand_tgt_ep, cand_vol, cand_h, cand_wd, cand_y in scale_data:
                if pos - wl + 1 < 0:
                    continue
                q_ep_win = self.epochs[pos - wl + 1 : pos + 1]
                if (int(q_ep_win[-1]) - int(q_ep_win[0])) > max_span_map[wl]:
                    continue
                if wl > 1:
                    q_diffs = np.diff(q_ep_win)
                    if np.any(q_diffs <= 0) or np.any(q_diffs > self.bar_step_sec * 3):
                        continue
                q_win = self.shape_vals[pos - wl + 1 : pos + 1]
                if not np.all(np.isfinite(q_win)):
                    continue
                q_std = float(np.std(q_win))
                q_mean = float(np.mean(q_win))
                q_flat_thr = 1e-3 if self.is_additive_shape else max(1e-6, 1e-6 * abs(q_mean))
                if q_std <= q_flat_thr:
                    continue
                qn = (q_win - q_mean) / (q_std * math.sqrt(float(wl)))
                q_vol = q_std if self.is_additive_shape else (q_std / max(abs(q_mean), 1e-9) * 10_000.0)

                # Strict prefix slice + target-completion guard: NO candidate target may exceed qep!
                hi_cand = int(np.searchsorted(cand_ep, qep - gap_sec, side="right"))
                if hi_cand <= 0:
                    continue
                lo_cand = (
                    int(np.searchsorted(cand_ep, qep - int(max_lookback_sec), side="left"))
                    if max_lookback_sec is not None
                    else 0
                )
                if hi_cand <= lo_cand:
                    continue
                tgt_ok = cand_tgt_ep[lo_cand:hi_cand] <= qep
                if not np.any(tgt_ok):
                    continue
                Wn_s = Wn[lo_cand:hi_cand][tgt_ok]
                ep_s = cand_ep[lo_cand:hi_cand][tgt_ok]
                ys_s = cand_y[lo_cand:hi_cand][tgt_ok]
                cv_s = cand_vol[lo_cand:hi_cand][tgt_ok]
                ch_s = cand_h[lo_cand:hi_cand][tgt_ok]
                cwd_s = cand_wd[lo_cand:hi_cand][tgt_ok]

                uncond_q10: float | None = None
                uncond_q90: float | None = None
                if len(ys_s) >= 10:
                    uncond_q10 = float(np.percentile(ys_s, 10))
                    uncond_q90 = float(np.percentile(ys_s, 90))

                if mode == "CONTEXT_CHAINED":
                    hdiff = np.abs(ch_s - q_hour)
                    hdiff = np.minimum(hdiff, 24 - hdiff)
                    c_mask = hdiff <= int(hour_tol)
                    if require_same_weekend_group:
                        c_mask = c_mask & ((cwd_s == 6) == q_is_wknd)
                    if q_vol > 1e-6:
                        vr = cv_s / q_vol
                        v_mask = c_mask & (vr >= vol_ratio_band[0]) & (vr <= vol_ratio_band[1])
                        if int(np.sum(v_mask)) >= 10:
                            c_mask = v_mask
                    if int(np.sum(c_mask)) >= 8:
                        Wn_s = Wn_s[c_mask]
                        ep_s = ep_s[c_mask]
                        ys_s = ys_s[c_mask]

                if len(ys_s) == 0:
                    continue
                corrs = Wn_s @ qn
                min_sep_sec = max(wl // 2, 6) * self.bar_step_sec
                pr, pb, ql, qh, cnt, mc = _weighted_summary(
                    ys_s,
                    corrs,
                    cand_eps=ep_s,
                    min_sep_sec=min_sep_sec,
                    min_corr=min_corr,
                    top_k=top_k,
                    uncond_q10=uncond_q10,
                    uncond_q90=uncond_q90,
                )
                if cnt > 0:
                    all_preds.append(pr)
                    all_probs.append(pb)
                    all_q10.append(ql)
                    all_q90.append(qh)
                    all_cnt += cnt
                    all_corr.append(mc)

            if all_preds:
                # Add between-scale variance across mixture quantiles to avoid under-coverage
                mu_arr = np.asarray(all_preds, dtype=np.float64)
                p_mean = float(np.mean(mu_arr))
                between_sd = float(np.std(mu_arr))
                pred_out[i] = p_mean
                prob_out[i] = max(0.01, min(0.99, float(np.mean(all_probs))))
                q10_out[i] = min(p_mean, float(np.mean(all_q10)) - 0.5 * between_sd)
                q90_out[i] = max(p_mean, float(np.mean(all_q90)) + 0.5 * between_sd)
                cnt_out[i] = int(all_cnt)
                corr_out[i] = float(np.mean(all_corr))

        return pred_out, prob_out, q10_out, q90_out, cnt_out, corr_out
