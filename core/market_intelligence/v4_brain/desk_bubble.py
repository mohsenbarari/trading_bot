"""Desk 3 — Abshodeh Bubble (`ABSHODEH`) V4.0 pod module.

Uses the locked 4-mode parity & bubble engine (``NORMAL``, ``FRI_AM_EST_HERAT``,
``WKND_XAU_CLOSED``, ``HERAT_SILENCE_EST``) strictly inside ``abshodeh_market_state``
hours (Sat-Fri 09:00-22:00 Tehran, FRIDAY OPEN!).

Pods:
- ``BUBBLE_POD1_MEANREV_TECH``: equilibrium z-scores (`2h/6h/24h/72h`), OU reversion slope,
  parity mode flags, morning warmup & intraday reopen flags.
- ``BUBBLE_POD2_OFFER_6D``: bubble-target head consuming the SHARED ``offer_engine`` scan
  + ``DynamicPatternScorer6D`` (fitted strictly inside each train fold!).
- ``BUBBLE_POD3_CHART_ANALOG``: 3-view multi-scale analog on bubble curve & submarket spreads.
- ``BUBBLE_VOL_CLOCK``: Base infrastructure (`is_directional_vote=False`).
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np

from .bubble_parity import (
    MODE_FRI_AM_EST_HERAT,
    MODE_HERAT_SILENCE_EST,
    MODE_NORMAL,
    MODE_WKND_XAU_CLOSED,
    compute_bubble_parity,
)
from .clock_calendar import abshodeh_market_state, tehran_clock_fields, to_tehran_dt
from .contracts import BUBBLE_BPS_MAX, BUBBLE_BPS_MIN, HORIZON_FLAT_BPS, HORIZONS_MINUTES, V4_OHLCV_DB
from .db_store import (
    init_desk_db,
    insert_market_state,
    insert_pod_signal,
    log_desk_audit,
    open_db,
)
from .desk_herat import _causal_lookup_series, load_series_1m
from .modeling import coherent_direction, direction_from_bps, ewma_vol_bps, rolling_zscore
from .offer_engine import (
    PATTERN_COUNT,
    aggregate_events_to_grid,
    build_6d_context_keys,
)


def _last_known_with_epoch(
    src_ep: np.ndarray,
    src_val: np.ndarray,
    grid_ep: np.ndarray,
    *,
    bar_width_sec: int = 60,
) -> tuple[np.ndarray, np.ndarray]:
    """Return ``(values, close_epochs)`` using last **COMPLETED** bar (``bar_close <= grid_ep``)."""
    n = len(grid_ep)
    vals = np.full(n, np.nan, dtype=np.float64)
    eps = np.full(n, -1, dtype=np.int64)
    if len(src_ep) == 0 or n == 0:
        return vals, eps
    close_ep = np.asarray(src_ep, dtype=np.int64) + int(bar_width_sec)
    pos = np.searchsorted(close_ep, grid_ep, side="right") - 1
    ok = pos >= 0
    idx = np.flatnonzero(ok)
    if len(idx) > 0:
        p = pos[idx]
        vals[idx] = src_val[p]
        eps[idx] = close_ep[p]
    return vals, eps


def build_bubble_dataset(
    *,
    ohlcv_db: Path | str = V4_OHLCV_DB,
    shared_offer_events: tuple[np.ndarray, np.ndarray] | None = None,
    grid_step_sec: int = 900,
    as_of_epoch: int | None = None,
) -> dict[str, Any]:
    """Build strictly causal 15m dataset for Desk 3 (Abshodeh Bubble)."""
    ep_ab, _, _, _, c_ab = load_series_1m(ohlcv_db, "ABSHODEH_PAPER_TOMORROW")
    ep_hr, _, _, _, c_hr = load_series_1m(ohlcv_db, "HERAT_PAPER_TOMORROW")
    ep_xau, _, _, _, c_xau = load_series_1m(ohlcv_db, "XAUUSD")
    ep_usdt, _, _, _, c_usdt = load_series_1m(ohlcv_db, "USDT_IRT")
    ep_swim, _, _, _, c_swim = load_series_1m(ohlcv_db, "ABSHODEH_SWIM_TOMORROW")
    ep_rev, _, _, _, c_rev = load_series_1m(ohlcv_db, "ABSHODEH_REVERSE_TOMORROW")
    ep_ph, _, _, _, c_ph = load_series_1m(ohlcv_db, "ABSHODEH_PHYSICAL_TOMORROW")

    if as_of_epoch is not None:
        aoe = int(as_of_epoch)
        def _cap(e_a: np.ndarray, v_a: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
            m_a = (e_a + 60) <= aoe
            return e_a[m_a], v_a[m_a]
        ep_ab, c_ab = _cap(ep_ab, c_ab)
        ep_hr, c_hr = _cap(ep_hr, c_hr)
        ep_xau, c_xau = _cap(ep_xau, c_xau)
        ep_usdt, c_usdt = _cap(ep_usdt, c_usdt)
        ep_swim, c_swim = _cap(ep_swim, c_swim)
        ep_rev, c_rev = _cap(ep_rev, c_rev)
        ep_ph, c_ph = _cap(ep_ph, c_ph)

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
    ab_px, ab_age = _causal_lookup_series(ep_ab, c_ab, cand_ep, max_age_sec=900)
    hr_px, hr_ep = _last_known_with_epoch(ep_hr, c_hr, cand_ep)
    xau_px, xau_ep = _last_known_with_epoch(ep_xau, c_xau, cand_ep)
    usdt_now, usdt_ep = _last_known_with_epoch(ep_usdt, c_usdt, cand_ep)

    # USDT at last Herat print (3600s staleness cap)
    usdt_at_hr = np.full(len(cand_ep), np.nan, dtype=np.float64)
    hr_pos = np.flatnonzero(hr_ep > 0)
    ep_u_close = ep_usdt + 60
    if len(hr_pos) > 0 and len(ep_usdt) > 0:
        u_pos = np.searchsorted(ep_u_close, hr_ep[hr_pos], side="right") - 1
        u_ok = (u_pos >= 0) & ((hr_ep[hr_pos] - ep_u_close[np.maximum(0, u_pos)]) <= 3_600)
        usdt_at_hr[hr_pos[u_ok]] = c_usdt[u_pos[u_ok]]

    # Pre-track Thursday Herat anchor (+ its own USDT!) & first Friday 13:00+ Herat print for smooth Friday blend
    ep_hr_close = ep_hr + 60
    fri_first_map: dict[Any, tuple[int, float | None, float | None]] = {}
    for i_c in range(len(ep_hr_close)):
        t_c = int(ep_hr_close[i_c])
        if as_of_epoch is not None and t_c > int(as_of_epoch):
            break
        dt_c = to_tehran_dt(t_c)
        if dt_c.weekday() == 4 and dt_c.hour >= 12:
            d_k = dt_c.date()
            if d_k not in fri_first_map:
                prev_pos = i_c - 1
                while prev_pos >= 0 and to_tehran_dt(int(ep_hr_close[prev_pos])).date() >= d_k:
                    prev_pos -= 1
                prev_px = None
                prev_usdt = None
                if prev_pos >= 0 and (t_c - int(ep_hr_close[prev_pos])) <= 36 * 3_600:
                    prev_px = float(c_hr[prev_pos])
                    if len(ep_u_close) > 0:
                        prev_h_ep = int(ep_hr_close[prev_pos])
                        up = int(np.searchsorted(ep_u_close, prev_h_ep, side="right")) - 1
                        if up >= 0 and (prev_h_ep - int(ep_u_close[up])) <= 3_600:
                            prev_usdt = float(c_usdt[up])
                fri_first_map[d_k] = (t_c, prev_px, prev_usdt)

    keep_ep: list[int] = []
    bubble_list: list[float] = []
    mode_list: list[str] = []
    ab_keep: list[float] = []
    age_keep: list[float] = []
    w_keep: list[float] = []
    sess_keep: list[str] = []
    ph_keep: list[str] = []

    for i in range(len(cand_ep)):
        if not np.isfinite(ab_px[i]) or ab_px[i] <= 0:
            continue
        cep = int(cand_ep[i])
        dt_cep = to_tehran_dt(cep)
        fri_info = fri_first_map.get(dt_cep.date()) if dt_cep.weekday() == 4 else None
        f_ep = fri_info[0] if (fri_info is not None and fri_info[0] <= cep) else None
        p_hr = fri_info[1] if (fri_info is not None and fri_info[0] <= cep) else None
        p_usdt = fri_info[2] if (fri_info is not None and fri_info[0] <= cep) else None
        res = compute_bubble_parity(
            origin_epoch=cep,
            abshodeh_price=float(ab_px[i]),
            herat_price=float(hr_px[i]) if np.isfinite(hr_px[i]) else None,
            herat_epoch=int(hr_ep[i]) if hr_ep[i] > 0 else None,
            xau_price=float(xau_px[i]) if np.isfinite(xau_px[i]) else None,
            xau_epoch=int(xau_ep[i]) if xau_ep[i] > 0 else None,
            usdt_now=float(usdt_now[i]) if np.isfinite(usdt_now[i]) else None,
            usdt_epoch=int(usdt_ep[i]) if usdt_ep[i] > 0 else None,
            usdt_at_last_herat=float(usdt_at_hr[i]) if np.isfinite(usdt_at_hr[i]) else None,
            frozen_xau_close=float(xau_px[i]) if np.isfinite(xau_px[i]) else None,
            first_fri_herat_epoch=f_ep,
            prev_herat_anchor=p_hr,
            usdt_at_prev_herat=p_usdt,
        )
        if not res.parity_valid or res.log_bubble_bps is None:
            continue
        keep_ep.append(cep)
        # Use additive log_bubble_bps so r_A ≈ r_H + r_X + Δlog_B holds identically!
        bubble_list.append(float(res.log_bubble_bps))
        mode_list.append(res.mode)
        ab_keep.append(float(ab_px[i]))
        age_keep.append(float(ab_age[i]))
        w_keep.append(w_weights[i])
        sess_keep.append(sessions[i])
        ph_keep.append(phases[i])

    grid_ep = np.asarray(keep_ep, dtype=np.int64)
    bubble = np.asarray(bubble_list, dtype=np.float64)
    modes = np.asarray(mode_list, dtype=object)
    ab_arr = np.asarray(ab_keep, dtype=np.float64)
    n = len(grid_ep)

    # Strictly time-based causal differences (zero overnight/gap index-diff spikes!)
    def diff_back(look_sec: int, max_age_sec: int) -> np.ndarray:
        prev, _ = _causal_lookup_series(grid_ep, bubble, grid_ep - look_sec, max_age_sec=max_age_sec, bar_width_sec=0)
        return np.where(np.isfinite(prev), bubble - prev, 0.0)

    db15 = diff_back(900, 900)
    db60 = diff_back(3_600, 1_800)
    db240 = diff_back(14_400, 3_600)
    db3d = diff_back(3 * 86_400, 86_400)
    vol_b = ewma_vol_bps(db15, span=16, floor_bps=3.0)

    z8 = rolling_zscore(bubble, window=8)
    z24 = rolling_zscore(bubble, window=24)
    z96 = rolling_zscore(bubble, window=96)
    z288 = rolling_zscore(bubble, window=288)

    is_norm = np.asarray([1.0 if m == MODE_NORMAL else 0.0 for m in modes], dtype=np.float64)
    is_fri_am = np.asarray([1.0 if m == MODE_FRI_AM_EST_HERAT else 0.0 for m in modes], dtype=np.float64)
    is_wknd = np.asarray([1.0 if m == MODE_WKND_XAU_CLOSED else 0.0 for m in modes], dtype=np.float64)
    is_sil = np.asarray([1.0 if m == MODE_HERAT_SILENCE_EST else 0.0 for m in modes], dtype=np.float64)

    # Submarket spreads (SWIM, REVERSE, PHYSICAL vs PAPER_TOMORROW)
    sw_now, _ = _causal_lookup_series(ep_swim, c_swim, grid_ep, max_age_sec=1_800)
    rv_now, _ = _causal_lookup_series(ep_rev, c_rev, grid_ep, max_age_sec=1_800)
    ph_now, _ = _causal_lookup_series(ep_ph, c_ph, grid_ep, max_age_sec=1_800)
    sp_sw = np.where(np.isfinite(sw_now) & (sw_now > 0), np.clip((sw_now / ab_arr - 1.0) * 10_000.0, -500.0, 500.0), 0.0)
    sp_rv = np.where(np.isfinite(rv_now) & (rv_now > 0), np.clip((rv_now / ab_arr - 1.0) * 10_000.0, -500.0, 500.0), 0.0)
    sp_ph = np.where(np.isfinite(ph_now) & (ph_now > 0), np.clip((ph_now / ab_arr - 1.0) * 10_000.0, -500.0, 500.0), 0.0)

    w_arr = np.asarray(w_keep, dtype=np.float64)
    hours = np.asarray([float(tehran_clock_fields(int(t))["tehran_hour"]) for t in grid_ep], dtype=np.float64)
    X_pod1 = np.column_stack([
        bubble,
        db15 / vol_b,
        db60 / vol_b,
        db240 / vol_b,
        z8, z24, z96, z288,
        vol_b,
        sp_sw, sp_rv, sp_ph,
        is_norm, is_fri_am, is_wknd, is_sil,
        w_arr,
        np.sin(2.0 * math.pi * hours / 24.0),
        np.cos(2.0 * math.pi * hours / 24.0),
    ])
    pod1_names = [
        "bubble_bps", "db15_vn", "db60_vn", "db240_vn",
        "bubble_z8", "bubble_z24", "bubble_z96", "bubble_z288",
        "bubble_vol_bps", "sp_swim_bps", "sp_rev_bps", "sp_phys_bps",
        "is_normal_parity", "is_fri_am_est", "is_wknd_xau_closed", "is_herat_silence_est",
        "warmup_weight", "hour_sin", "hour_cos",
    ]

    # Shared offer-by-offer pattern counts
    if shared_offer_events is not None:
        ev_ep, ev_pid = shared_offer_events
        pat_counts = aggregate_events_to_grid(ev_ep, ev_pid, grid_ep, window_sec=900, n_patterns=PATTERN_COUNT)
    else:
        pat_counts = np.zeros((n, PATTERN_COUNT), dtype=np.float32)

    ctx_6d = build_6d_context_keys(
        grid_ep,
        ret_60m_bps=db60,
        ret_240m_bps=db240,
        ret_3d_bps=db3d,
        vol_60m_bps=vol_b * 2.0,
    )

    # Forward additive log-bubble targets resolved strictly against the earliest CLOSED
    # ABSHODEH_PAPER_TOMORROW 1m bar in [fwd_ep, fwd_ep + 600] — single source of truth
    # matching live ``settle_bubble_ledger_rows`` bit-for-bit (fixes H6!).
    def _parity_at_close(cep_t: int, ab_p: float) -> float | None:
        if not (math.isfinite(ab_p) and ab_p > 0.0):
            return None
        def _lk(ep_s: np.ndarray, v_s: np.ndarray) -> tuple[float | None, int | None]:
            if len(ep_s) == 0:
                return None, None
            p = int(np.searchsorted(ep_s + 60, cep_t, side="right")) - 1
            if p < 0:
                return None, None
            return float(v_s[p]), int(ep_s[p]) + 60

        hr_p, hr_e = _lk(ep_hr, c_hr)
        x_p, x_e = _lk(ep_xau, c_xau)
        u_p, u_e = _lk(ep_usdt, c_usdt)
        u_hr = None
        if hr_e is not None and len(ep_u_close) > 0:
            up = int(np.searchsorted(ep_u_close, hr_e, side="right")) - 1
            if up >= 0 and (hr_e - int(ep_u_close[up])) <= 3_600:
                u_hr = float(c_usdt[up])
        dt_t = to_tehran_dt(cep_t)
        fi_t = fri_first_map.get(dt_t.date()) if dt_t.weekday() == 4 else None
        r_t = compute_bubble_parity(
            origin_epoch=cep_t,
            abshodeh_price=ab_p,
            herat_price=hr_p,
            herat_epoch=hr_e,
            xau_price=x_p,
            xau_epoch=x_e,
            usdt_now=u_p,
            usdt_epoch=u_e,
            usdt_at_last_herat=u_hr,
            frozen_xau_close=x_p,
            first_fri_herat_epoch=fi_t[0] if (fi_t is not None and fi_t[0] <= cep_t) else None,
            prev_herat_anchor=fi_t[1] if (fi_t is not None and fi_t[0] <= cep_t) else None,
            usdt_at_prev_herat=fi_t[2] if (fi_t is not None and fi_t[0] <= cep_t) else None,
        )
        if not r_t.parity_valid or r_t.log_bubble_bps is None:
            return None
        return float(r_t.log_bubble_bps)

    ab_close_arr = ep_ab + 60
    n_ab = len(ab_close_arr)
    tgt_cache: dict[int, float | None] = {}
    targets: dict[int, np.ndarray] = {}
    for h_min in HORIZONS_MINUTES:
        y = np.full(n, np.nan, dtype=np.float64)
        for i in range(n):
            fwd_ep = int(grid_ep[i]) + h_min * 60
            p = int(np.searchsorted(ab_close_arr, fwd_ep, side="left"))
            while p < n_ab:
                c_ep = int(ab_close_arr[p])
                if c_ep > fwd_ep + 600:
                    break
                if c_ep not in tgt_cache:
                    tgt_cache[c_ep] = _parity_at_close(c_ep, float(c_ab[p]))
                bv = tgt_cache[c_ep]
                if bv is not None:
                    y[i] = max(-600.0, min(600.0, bv - float(bubble[i])))
                    break
                p += 1
        targets[h_min] = y

    return {
        "desk_key": "ABSHODEH",
        "grid_epochs": grid_ep,
        "spot": bubble,  # Desk 3 spot is bubble_bps!
        "spot_age_sec": np.asarray(age_keep, dtype=np.float64),
        "warmup_weight": np.asarray(w_keep, dtype=np.float64),
        "sessions": np.asarray(sess_keep, dtype=object),
        "warmup_phases": np.asarray(ph_keep, dtype=object),
        "parity_modes": modes,
        "vol_60m_bps": vol_b * 2.0,
        "X_pod1": X_pod1,
        "pod1_names": pod1_names,
        "pat_counts": pat_counts,
        "ctx_6d": ctx_6d,
        "targets": targets,
    }


def write_bubble_sample_to_db(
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
    modes = dataset["parity_modes"]
    vol = dataset["vol_60m_bps"]
    ages = dataset["spot_age_sec"]

    with open_db(db_path) as con:
        for k, idx in enumerate(indices):
            ep = int(grid_ep[idx])
            bb = float(spot[idx])
            insert_market_state(
                con, origin_epoch=ep, desk_key="ABSHODEH",
                session=str(sessions[idx]), is_open=True,
                warmup_phase=str(phases[idx]), warmup_weight=float(w_w[idx]),
                spot_value=bb, spot_source="PARITY_BUBBLE_BPS",
                bar_age_sec=float(ages[idx]), parity_mode=str(modes[idx]),
                parity_valid=True, vol_bps_60m=float(vol[idx]),
            )
            insert_pod_signal(
                con, origin_epoch=ep, horizon_min=horizon_min, desk_key="ABSHODEH",
                pod_id="BUBBLE_VOL_CLOCK", model_id="v4_vol_clock_1",
                pred_return_bps=0.0, pred_direction="NEUTRAL", pred_prob=0.5,
                origin_value=bb, warmup_weight=float(w_w[idx]), is_directional_vote=False,
            )
            for pod_id, model_id, bundle in (
                ("BUBBLE_POD1_MEANREV", "v4_bubble_meanrev_1", pod1_preds),
                ("BUBBLE_POD2_OFFER_6D", "v4_bubble_offer6d_1", pod2_preds),
                *((("BUBBLE_POD3_CHART_ANALOG", "v4_bubble_analog_3v_1", pod3_preds),) if pod3_preds is not None else ()),
            ):
                pr = float(bundle[0][k])
                ql = min(pr, float(bundle[1][k]))
                qh = max(pr, float(bundle[2][k]))
                pb = float(bundle[3][k])
                insert_pod_signal(
                    con, origin_epoch=ep, horizon_min=horizon_min, desk_key="ABSHODEH",
                    pod_id=pod_id, model_id=model_id,
                    origin_value=bb,
                    pred_value=max(BUBBLE_BPS_MIN, min(BUBBLE_BPS_MAX, bb + pr)),
                    pred_return_bps=pr,
                    pred_direction=coherent_direction(pr, pb, flat_bps=HORIZON_FLAT_BPS.get(horizon_min, 2.0)),
                    pred_prob=pb,
                    q10_bps=ql, q90_bps=qh,
                    warmup_weight=float(w_w[idx]),
                    is_directional_vote=True,
                )
        log_desk_audit(
            con, desk_key="ABSHODEH", level="INFO", event_code="PHASE2_SAMPLE_WRITE",
            message=f"wrote {len(indices)} rows for h={horizon_min}m",
        )
    return len(indices)
