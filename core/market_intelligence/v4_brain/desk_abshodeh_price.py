"""Desk 4 — Independent Abshodeh Price (`ABSHODEH_PRICE`) V4.0 pod module.

Completely independent price prediction desk targeting forward log returns (`bps`) of
``ABSHODEH_PAPER_TOMORROW`` across ``(30, 60, 120, 240)`` minutes:
- Shares the exact same chronological ``offer_engine`` scan as Desk 3 (zero duplicate work!),
  fitting its OWN price-target ``DynamicPatternScorer6D`` head strictly inside each train fold.
- ``ABPRICE_POD1_TECH``: Direct MTF vol-normalized TA + warmup & intraday reopen damping.
- ``ABPRICE_POD2_OFFER_6D``: Direct price-target head on shared offer-by-offer 6D features.
- ``ABPRICE_POD3_CHART_ANALOG``: Dual-memory 3-view analog pod:
    - ``SHORT_4D``: pure 4-day recent Abshodeh price shape independent of XAU/Herat
    - ``RESIDUAL_4M``: full 4-month archive with XAU+Herat-neutralized residual shape
    - ``COMP_SWIM`` / ``COMP_REV`` / ``COMP_PHYS``: companion submarket charts
- ``ABPRICE_VOL_CLOCK``: Base infrastructure (`is_directional_vote=False`).
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np

from .clock_calendar import abshodeh_market_state, tehran_clock_fields
from .contracts import HORIZON_FLAT_BPS, HORIZONS_MINUTES, PARITY_FACTOR, V4_OHLCV_DB
from .db_store import (
    init_desk_db,
    insert_market_state,
    insert_pod_signal,
    log_desk_audit,
    open_db,
)
from .desk_herat import _causal_forward_target, _causal_lookup_series, load_series_1m
from .modeling import (
    coherent_direction,
    compute_rsi,
    direction_from_bps,
    ema_series,
    ewma_vol_bps,
    parkinson_vol_bps,
    rolling_zscore,
)
from .offer_engine import (
    PATTERN_COUNT,
    aggregate_events_to_grid,
    build_6d_context_keys,
)


def build_abshodeh_price_dataset(
    *,
    ohlcv_db: Path | str = V4_OHLCV_DB,
    shared_offer_events: tuple[np.ndarray, np.ndarray] | None = None,
    grid_step_sec: int = 900,
    as_of_epoch: int | None = None,
) -> dict[str, Any]:
    """Build strictly causal 15m dataset for Desk 4 (Independent Abshodeh Price)."""
    ep_ab, _, h_ab, l_ab, c_ab = load_series_1m(ohlcv_db, "ABSHODEH_PAPER_TOMORROW")
    ep_hr, _, _, _, c_hr = load_series_1m(ohlcv_db, "HERAT_PAPER_TOMORROW")
    ep_xau, _, _, _, c_xau = load_series_1m(ohlcv_db, "XAUUSD")
    ep_sw, _, _, _, c_sw = load_series_1m(ohlcv_db, "ABSHODEH_SWIM_TOMORROW")
    ep_rv, _, _, _, c_rv = load_series_1m(ohlcv_db, "ABSHODEH_REVERSE_TOMORROW")
    ep_ph, _, _, _, c_ph = load_series_1m(ohlcv_db, "ABSHODEH_PHYSICAL_TOMORROW")

    if as_of_epoch is not None:
        aoe = int(as_of_epoch)
        m_ab = (ep_ab + 60) <= aoe
        ep_ab, h_ab, l_ab, c_ab = ep_ab[m_ab], h_ab[m_ab], l_ab[m_ab], c_ab[m_ab]
        def _cap_p(e_a: np.ndarray, v_a: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
            m_a = (e_a + 60) <= aoe
            return e_a[m_a], v_a[m_a]
        ep_hr, c_hr = _cap_p(ep_hr, c_hr)
        ep_xau, c_xau = _cap_p(ep_xau, c_xau)
        ep_sw, c_sw = _cap_p(ep_sw, c_sw)
        ep_rv, c_rv = _cap_p(ep_rv, c_rv)
        ep_ph, c_ph = _cap_p(ep_ph, c_ph)

    if len(ep_ab) == 0:
        raise ValueError("ABSHODEH_PAPER_TOMORROW has no bars in v4_ohlcv_1m.sqlite3")

    t0 = (int(ep_ab[0]) // grid_step_sec + 1) * grid_step_sec
    last_close = int(ep_ab[-1]) + 60
    if as_of_epoch is not None:
        t1 = (min(int(as_of_epoch), last_close + 900) // grid_step_sec) * grid_step_sec
    else:
        t1 = (last_close // grid_step_sec) * grid_step_sec
    raw_grid = np.arange(t0, t1 + 1, grid_step_sec, dtype=np.int64)

    open_eps: list[int] = []
    w_weights: list[float] = []
    sessions: list[str] = []
    phases: list[str] = []
    ep_ab_close = ep_ab + 60
    for t in raw_grid:
        ti = int(t)
        p_prev = int(np.searchsorted(ep_ab_close, ti, side="right")) - 1
        last_ab_ep = int(ep_ab_close[p_prev]) if p_prev >= 0 else None
        reopen_ep = None
        if p_prev >= 1:
            gap_prev = int(ep_ab_close[p_prev]) - int(ep_ab_close[p_prev - 1])
            if gap_prev > 120 and (ti - int(ep_ab_close[p_prev])) < 30:
                reopen_ep = int(ep_ab_close[p_prev])
        st = abshodeh_market_state(ti, last_print_epoch=last_ab_ep, reopen_anchor_epoch=reopen_ep)
        if st.is_open:
            open_eps.append(ti)
            w_weights.append(float(st.warmup_weight))
            sessions.append(st.session)
            phases.append(st.phase)

    cand_ep = np.asarray(open_eps, dtype=np.int64)
    spot, spot_age = _causal_lookup_series(ep_ab, c_ab, cand_ep, max_age_sec=900)
    valid = np.isfinite(spot) & (spot > 0.0)
    grid_ep = cand_ep[valid]
    spot = spot[valid]
    spot_age = spot_age[valid]
    warmup_w = np.asarray(w_weights, dtype=np.float64)[valid]
    sessions_arr = np.asarray(sessions, dtype=object)[valid]
    phases_arr = np.asarray(phases, dtype=object)[valid]
    n = len(grid_ep)

    def ret_back(look_sec: int, *, max_age_override: int | None = None, clip_abs: float = 500.0) -> np.ndarray:
        max_age = max_age_override if max_age_override is not None else min(3_600, max(600, look_sec // 3))
        prev, _ = _causal_lookup_series(
            ep_ab, c_ab, grid_ep - look_sec, max_age_sec=max_age
        )
        out = np.zeros(n, dtype=np.float64)
        ok = np.isfinite(prev) & (prev > 0.0) & (spot > 0.0)
        out[ok] = np.clip(np.log(spot[ok] / prev[ok]) * 10_000.0, -clip_abs, clip_abs)
        return out

    r5 = ret_back(300)
    r15 = ret_back(900)
    r60 = ret_back(3_600)
    r240 = ret_back(14_400)
    r3d = ret_back(3 * 86_400, max_age_override=21_600, clip_abs=1_500.0)

    vol_ewma = ewma_vol_bps(r15, span=16, floor_bps=3.0)
    pvol_1m = parkinson_vol_bps(h_ab, l_ab, window=30)
    pvol, _ = _causal_lookup_series(ep_ab, pvol_1m, grid_ep, max_age_sec=1_200)
    pvol = np.where(np.isfinite(pvol) & (pvol > 0), pvol, vol_ewma / math.sqrt(15.0))

    ema12 = ema_series(spot, 12)
    ema48 = ema_series(spot, 48)
    ema_gap = np.clip((ema12 / np.maximum(ema48, 1e-9) - 1.0) * 10_000.0, -400.0, 400.0)
    rsi14 = compute_rsi(spot, 14)
    z48 = rolling_zscore(spot, window=48)

    hours = np.asarray([float(tehran_clock_fields(int(t))["tehran_hour"]) for t in grid_ep], dtype=np.float64)
    wdays = np.asarray([float(tehran_clock_fields(int(t))["jalali_weekday"]) for t in grid_ep], dtype=np.float64)

    X_pod1 = np.column_stack([
        r5 / vol_ewma,
        r15 / vol_ewma,
        r60 / vol_ewma,
        r240 / vol_ewma,
        r3d / vol_ewma,
        vol_ewma,
        pvol,
        ema_gap,
        (rsi14 - 50.0) / 25.0,
        z48,
        np.sin(2.0 * math.pi * hours / 24.0),
        np.cos(2.0 * math.pi * hours / 24.0),
        wdays / 6.0,
        warmup_w,
    ])
    pod1_names = [
        "ret5_vn", "ret15_vn", "ret60_vn", "ret240_vn", "ret3d_vn",
        "ewma_vol_bps", "parkinson_vol_bps", "ema12_48_gap_bps",
        "rsi14_centered", "price_z48", "hour_sin", "hour_cos",
        "jalali_wd_norm", "warmup_weight",
    ]

    if shared_offer_events is not None:
        ev_ep, ev_pid = shared_offer_events
        pat_counts = aggregate_events_to_grid(ev_ep, ev_pid, grid_ep, window_sec=900, n_patterns=PATTERN_COUNT)
    else:
        pat_counts = np.zeros((n, PATTERN_COUNT), dtype=np.float32)

    ctx_6d = build_6d_context_keys(
        grid_ep, ret_60m_bps=r60, ret_240m_bps=r240, ret_3d_bps=r3d, vol_60m_bps=vol_ewma * 2.0
    )

    targets: dict[int, np.ndarray] = {}
    for h_min in HORIZONS_MINUTES:
        fwd, _ = _causal_forward_target(
            ep_ab, c_ab, grid_ep, h_min * 60, max_lag_sec=600, bar_width_sec=60, is_open_fn=abshodeh_market_state
        )
        y = np.full(n, np.nan, dtype=np.float64)
        ok = np.isfinite(fwd) & (fwd > 0.0) & (spot > 0.0)
        y[ok] = np.clip(np.log(fwd[ok] / spot[ok]) * 10_000.0, -600.0, 600.0)
        targets[h_min] = y

    return {
        "desk_key": "ABSHODEH_PRICE",
        "grid_epochs": grid_ep,
        "spot": spot,
        "spot_age_sec": spot_age,
        "warmup_weight": warmup_w,
        "sessions": sessions_arr,
        "warmup_phases": phases_arr,
        "vol_60m_bps": vol_ewma * 2.0,
        "X_pod1": X_pod1,
        "pod1_names": pod1_names,
        "pat_counts": pat_counts,
        "ctx_6d": ctx_6d,
        "targets": targets,
    }


def write_abshodeh_price_sample_to_db(
    db_path: Path | str,
    *,
    dataset: Mapping[str, Any],
    horizon_min: int,
    indices: Sequence[int],
    pod1_preds: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray],
    pod2_preds: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray],
    pod3_preds: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray] | None = None,
) -> int:
    init_desk_db(db_path)
    grid_ep = dataset["grid_epochs"]
    spot = dataset["spot"]
    w_w = dataset["warmup_weight"]
    sessions = dataset["sessions"]
    phases = dataset["warmup_phases"]
    vol = dataset["vol_60m_bps"]
    ages = dataset["spot_age_sec"]

    with open_db(db_path) as con:
        for k, idx in enumerate(indices):
            ep = int(grid_ep[idx])
            sp = float(spot[idx])
            insert_market_state(
                con, origin_epoch=ep, desk_key="ABSHODEH_PRICE",
                session=str(sessions[idx]), is_open=True,
                warmup_phase=str(phases[idx]), warmup_weight=float(w_w[idx]),
                spot_value=sp, spot_source="ABSHODEH_PAPER_TOMORROW",
                bar_age_sec=float(ages[idx]), vol_bps_60m=float(vol[idx]),
            )
            insert_pod_signal(
                con, origin_epoch=ep, horizon_min=horizon_min, desk_key="ABSHODEH_PRICE",
                pod_id="ABPRICE_VOL_CLOCK", model_id="v4_vol_clock_1",
                pred_return_bps=0.0, pred_direction="NEUTRAL", pred_prob=0.5,
                origin_value=sp, warmup_weight=float(w_w[idx]), is_directional_vote=False,
            )
            for pod_id, model_id, bundle in (
                ("ABPRICE_POD1_TECH", "v4_abprice_tech_1", pod1_preds),
                ("ABPRICE_POD2_OFFER_6D", "v4_abprice_offer6d_1", pod2_preds),
                *((("ABPRICE_POD3_CHART_ANALOG", "v4_abprice_analog_3v_1", pod3_preds),) if pod3_preds is not None else ()),
            ):
                pr = float(bundle[0][k])
                ql = min(pr, float(bundle[1][k]))
                qh = max(pr, float(bundle[2][k]))
                pb = float(bundle[3][k])
                insert_pod_signal(
                    con, origin_epoch=ep, horizon_min=horizon_min, desk_key="ABSHODEH_PRICE",
                    pod_id=pod_id, model_id=model_id,
                    origin_value=sp,
                    pred_value=sp * math.exp(pr / 10_000.0),
                    pred_return_bps=pr,
                    pred_direction=coherent_direction(pr, pb, flat_bps=HORIZON_FLAT_BPS.get(horizon_min, 2.0)),
                    pred_prob=pb,
                    q10_bps=ql, q90_bps=qh,
                    warmup_weight=float(w_w[idx]),
                    is_directional_vote=True,
                )
        log_desk_audit(
            con, desk_key="ABSHODEH_PRICE", level="INFO", event_code="PHASE2_SAMPLE_WRITE",
            message=f"wrote {len(indices)} rows for h={horizon_min}m",
        )
    return len(indices)
