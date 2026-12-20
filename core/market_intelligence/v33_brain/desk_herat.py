"""V3.3 Herat Specialist Desk engine (production Workstream B).

Pods:
  Pod 1 ``HERAT_POD1_TCN_CALIBRATED``    multi-scale TCN / ridge fallback
  Pod 2 ``HERAT_POD2_V2_LGBM``           causal USD_HERAT 3-tab + USDT features
  Pod 3 ``HERAT_POD3_NEWS_RIDGE``        Iran news hygiene gate + calibrated ridge
  Pod 4 ``HERAT_POD4_TIME_INTERACTION``  Tehran session/weekday prior + interactions
  Pod 5 ``HERAT_DESK_BRAIN_B0`` / ``HERAT_DESK_COMBO_B``

Zero dependencies on legacy lab/orchestrator modules.
"""

from __future__ import annotations

import math
import sqlite3
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np

from . import contracts, live_feeds
from .desk_common import (
    B0HuberCombiner, CausalPodScorecard, CLAMP_VOL_MULT, DEFAULT_FLAT_THRESH_BPS,
    DEADBAND_BPS, DeskTickResult, HorizonPrediction, MIN_SIGMA_BPS,
    PrunedVolNormLGBM, PyTorchSequenceRegressor, TabularRidgeModel,
    call_desk_head_llm, clip, compact_relay_summary, ema_series,
    filter_bars_causal, filter_offers_causal, latest_bar_at,
    make_horizon_prediction, normalize_bars_collection, normalize_macro_events,
    normalize_news_items, normalize_offer_stream, normalize_offers_collection, resample_bars,
    rolling_max, rolling_mean, rolling_min, rolling_std, rsi_from_returns,
    safe_div, safe_float, safe_int, sanitize_json, split_tag_for_epoch,
    stability_top_k, ttl_for_horizon, vol_stratified_conformal,
)

DESK_KEY = "HERAT"
POD1_MODEL = "HERAT_POD1_TCN_CALIBRATED"
POD2_MODEL = "HERAT_POD2_V2_LGBM"
POD3_MODEL = "HERAT_POD3_NEWS_RIDGE"
POD4_MODEL = "HERAT_POD4_TIME_INTERACTION"
BRAIN_B0_MODEL = "HERAT_DESK_BRAIN_B0"
BRAIN_COMBO_B_MODEL = "HERAT_DESK_COMBO_B"

VALID_SERIES = "HERAT_PAPER_TOMORROW"
TF_SPECS = ((300, "5m"), (900, "15m"), (3600, "60m"))
SEQ_LEN = 64
SEQ_CHANNELS = 8

S1, S2, S3, OFF = "S1_MORNING_3TAB", "S2_MIDDAY_2TAB", "S3_EVENING_TOM_USDT", "OFF_HOURS"
SESSION_PHASES = (S1, S2, S3, OFF)

NEWS_TIER_L4 = "L4_KINETIC_SANCTIONS_SHOCK"
NEWS_TIER_L3 = "L3_FX_POLICY_INJECTION"
NEWS_TIER_L2 = "L2_MACRO_BUDGET"
NEWS_TIER_L1 = "L1_RHETORIC"
NEWS_TIERS = (NEWS_TIER_L1, NEWS_TIER_L2, NEWS_TIER_L3, NEWS_TIER_L4)
NEWS_TTL = {NEWS_TIER_L4: 14400, NEWS_TIER_L3: 10800, NEWS_TIER_L2: 14400, NEWS_TIER_L1: 3600}
NEWS_WEIGHT = {NEWS_TIER_L4: 1.0, NEWS_TIER_L3: 0.8, NEWS_TIER_L2: 0.55, NEWS_TIER_L1: 0.2}
NEWS_HALF_LIFE = {NEWS_TIER_L4: 7200.0, NEWS_TIER_L3: 5400.0, NEWS_TIER_L2: 7200.0, NEWS_TIER_L1: 1800.0}
NEWS_LATENCY_SEC = 180
VOL_BOUNDS = {30: (8.0, 70.0), 60: (10.0, 90.0), 120: (14.0, 130.0), 240: (18.0, 170.0)}


def _bar_tf_names(tf_name: str) -> list[str]:
    names = []
    for span in (8, 21, 55):
        names.append(f"ema{span}_gap_bps_{tf_name}")
        names.append(f"ema{span}_slope3_bps_{tf_name}")
    names += [f"ema8_21_gap_bps_{tf_name}", f"ema21_55_gap_bps_{tf_name}", f"rsi14_{tf_name}"]
    names += [f"stoch_k14_{tf_name}", f"stoch_d3_{tf_name}", f"macd_line_bps_{tf_name}"]
    names += [f"macd_signal_bps_{tf_name}", f"macd_hist_bps_{tf_name}", f"bb_z20_{tf_name}", f"bb_bw20_bps_{tf_name}"]
    names += [f"atr14_bps_{tf_name}", f"body_bps_{tf_name}", f"upper_wick_bps_{tf_name}", f"lower_wick_bps_{tf_name}"]
    names += [f"rv_{w}_bps_{tf_name}" for w in ("1b", "2b", "4b", "8b", "16b")]
    names += [f"donchian_{k}b_{tf_name}" for k in (6, 24, 96)]
    return names


BAR_TECH_NAMES: list[str] = [n for _, tf in TF_SPECS for n in _bar_tf_names(tf)]


def _default_for_bar_name(name: str) -> float:
    if "rsi" in name or "stoch" in name:
        return 50.0
    if "donchian" in name:
        return 0.5
    return 0.0


def _tf_features(btf: Mapping[str, np.ndarray]) -> dict[str, np.ndarray]:
    op = np.asarray(btf.get("open", []), dtype=np.float64)
    hg = np.asarray(btf.get("high", []), dtype=np.float64)
    lo = np.asarray(btf.get("low", []), dtype=np.float64)
    cl = np.asarray(btf.get("close", []), dtype=np.float64)
    n = len(cl)
    eps = 1e-12
    out: dict[str, np.ndarray] = {}
    emas: dict[int, np.ndarray] = {}
    for span in (8, 21, 55):
        ema = ema_series(cl, span)
        emas[span] = ema
        out[f"ema{span}_gap_bps"] = np.asarray(safe_div(cl - ema, cl) * 1e4, dtype=np.float64)
        slope = np.zeros(n, dtype=np.float64)
        if n > 3:
            slope[3:] = ema[3:] - ema[:-3]
        out[f"ema{span}_slope3_bps"] = np.asarray(safe_div(slope, cl) * 1e4 / 3.0, dtype=np.float64)
    out["ema8_21_gap_bps"] = np.asarray(safe_div(emas[8] - emas[21], cl) * 1e4, dtype=np.float64)
    out["ema21_55_gap_bps"] = np.asarray(safe_div(emas[21] - emas[55], cl) * 1e4, dtype=np.float64)
    lr = np.zeros(n, dtype=np.float64)
    if n > 1:
        lr[1:] = np.log(np.maximum(cl[1:], eps) / np.maximum(cl[:-1], eps)) * 1e4
    out["rsi14"] = rsi_from_returns(lr, 14) if n else np.asarray([], dtype=np.float64)
    hh = rolling_max(hg, 14) if n else np.asarray([])
    ll = rolling_min(lo, 14) if n else np.asarray([])
    rng = np.maximum(hh - ll, eps)
    kk = (cl - ll) / rng * 100.0 if n else np.asarray([])
    dd = np.zeros(n, dtype=np.float64)
    for i in range(n):
        dd[i] = kk[max(0, i - 2):i + 1].mean()
    out["stoch_k14"] = kk
    out["stoch_d3"] = dd
    e12, e26 = ema_series(cl, 12), ema_series(cl, 26)
    macd = e12 - e26
    sig = ema_series(macd, 9)
    hist = macd - sig
    out["macd_line_bps"] = np.asarray(safe_div(macd, cl) * 1e4, dtype=np.float64)
    out["macd_signal_bps"] = np.asarray(safe_div(sig, cl) * 1e4, dtype=np.float64)
    out["macd_hist_bps"] = np.asarray(safe_div(hist, cl) * 1e4, dtype=np.float64)
    bb_mean, bb_std = rolling_mean(cl, 20), rolling_std(cl, 20)
    out["bb_z20"] = np.asarray(safe_div(cl - bb_mean, np.maximum(bb_std, eps)), dtype=np.float64)
    out["bb_bw20_bps"] = np.asarray(safe_div(2.0 * bb_std, bb_mean) * 1e4, dtype=np.float64)
    tr = np.zeros(n, dtype=np.float64)
    if n:
        tr[0] = hg[0] - lo[0]
        for i in range(1, n):
            tr[i] = max(hg[i] - lo[i], abs(hg[i] - cl[i - 1]), abs(lo[i] - cl[i - 1]))
    atr = ema_series(tr, 14)
    out["atr14_bps"] = np.asarray(safe_div(atr, cl) * 1e4, dtype=np.float64)
    out["body_bps"] = np.asarray(safe_div(cl - op, cl) * 1e4, dtype=np.float64)
    upper = hg - np.maximum(op, cl)
    lower = np.minimum(op, cl) - lo
    out["upper_wick_bps"] = np.asarray(safe_div(upper, cl) * 1e4, dtype=np.float64)
    out["lower_wick_bps"] = np.asarray(safe_div(lower, cl) * 1e4, dtype=np.float64)
    for w_bars, wname in ((1, "1b"), (2, "2b"), (4, "4b"), (8, "8b"), (16, "16b")):
        out[f"rv_{wname}_bps"] = rolling_std(lr, w_bars) if n else np.asarray([], dtype=np.float64)
    for k_bars in (6, 24, 96):
        hi = rolling_max(hg, k_bars) if n else np.asarray([])
        lo_i = rolling_min(lo, k_bars) if n else np.asarray([])
        out[f"donchian_{k_bars}b"] = (
            np.asarray(safe_div(cl - lo_i, np.maximum(hi - lo_i, eps), 0.5), dtype=np.float64)
            if n else np.asarray([], dtype=np.float64)
        )
    return out



def _gather_bucket(vals: np.ndarray, end_epoch: np.ndarray, origins: np.ndarray, default: float) -> np.ndarray:
    n = len(origins)
    out = np.full(n, float(default), dtype=np.float64)
    if len(end_epoch) == 0 or len(vals) == 0:
        return out
    idx = np.searchsorted(end_epoch, origins, side="right") - 1
    ok = idx >= 0
    if np.any(ok):
        out[ok] = np.asarray(vals, dtype=np.float64)[idx[ok]]
    return np.where(np.isfinite(out), out, float(default))


def _bar_features_for_origins(
    bars: Mapping[str, np.ndarray] | None, origins: Sequence[int], *,
    spot: Sequence[float] | None = None,
) -> dict[str, Any]:
    origins_arr = np.asarray(origins, dtype=np.int64)
    n = len(origins_arr)
    bars_c = bars if bars else {}
    cols: list[np.ndarray] = []
    tf5: dict[str, np.ndarray] = {}
    for tf_sec, tf_name in TF_SPECS:
        btf = resample_bars(bars_c, tf_sec)
        if tf_sec == 300:
            tf5 = btf
        feats = _tf_features(btf)
        end_ep = np.asarray(btf.get("end_epoch", []), dtype=np.int64)
        suffix = f"_{tf_name}"
        for col_name in _bar_tf_names(tf_name):
            raw_key = col_name[:-len(suffix)] if col_name.endswith(suffix) else col_name
            arr = feats.get(raw_key, np.asarray([], dtype=np.float64))
            cols.append(_gather_bucket(arr, end_ep, origins_arr, _default_for_bar_name(col_name)))
    X_tab = np.column_stack(cols) if cols else np.zeros((n, len(BAR_TECH_NAMES)), dtype=np.float64)
    X_tab = np.clip(np.where(np.isfinite(X_tab), X_tab, 0.0), -1e7, 1e7)
    X_seq = np.zeros((n, SEQ_LEN, SEQ_CHANNELS), dtype=np.float32)
    end5 = np.asarray(tf5.get("end_epoch", []), dtype=np.int64)
    if len(end5) > 0:
        o5, h5, l5, c5 = (np.asarray(tf5[k], dtype=np.float64) for k in ("open", "high", "low", "close"))
        tc5 = np.asarray(tf5.get("tick_count", np.zeros(len(end5))), dtype=np.float64)
        dtg = np.zeros(len(end5), dtype=np.float64)
        if len(end5) > 1:
            dtg[1:] = np.maximum((end5[1:] - end5[:-1]) / 60.0, 0.0)
        idx5 = np.searchsorted(end5, origins_arr, side="right") - 1
        for i in range(n):
            k = int(idx5[i])
            if k < 0:
                continue
            lo_i = max(0, k - SEQ_LEN + 1)
            cnt = k - lo_i + 1
            sl = slice(SEQ_LEN - cnt, SEQ_LEN)
            sp = float(spot[i]) if spot is not None and len(spot) > i and safe_float(spot[i]) > 0 else float(c5[k])
            if not math.isfinite(sp) or sp <= 0:
                sp = 1.0
            block = np.empty((cnt, SEQ_CHANNELS), dtype=np.float64)
            block[:, 0] = (o5[lo_i:k + 1] - sp) / sp * 1e4
            block[:, 1] = (h5[lo_i:k + 1] - sp) / sp * 1e4
            block[:, 2] = (l5[lo_i:k + 1] - sp) / sp * 1e4
            block[:, 3] = (c5[lo_i:k + 1] - sp) / sp * 1e4
            block[:, 4] = (h5[lo_i:k + 1] - l5[lo_i:k + 1]) / sp * 1e4
            block[:, 5] = (c5[lo_i:k + 1] - o5[lo_i:k + 1]) / sp * 1e4
            block[:, 6] = np.log1p(np.maximum(tc5[lo_i:k + 1], 0.0)) / 5.0
            block[:, 7] = np.log1p(np.maximum(dtg[lo_i:k + 1], 0.0)) / 5.0
            block[:, :6] = np.clip(block[:, :6], -1000.0, 1000.0) / 100.0
            block[:, 6:] = np.clip(block[:, 6:], -10.0, 10.0)
            block[~np.isfinite(block)] = 0.0
            X_seq[i, sl, :] = block.astype(np.float32)
    return {"X_tab": X_tab, "X_seq": X_seq, "feature_names": list(BAR_TECH_NAMES), "tf5": tf5}



# ---------------------------------------------------------------------------
# Pod 2: causal USD_HERAT three-tab + USDT_IRT offer stream features
# ---------------------------------------------------------------------------
def _float_or_zero(v: Any) -> float:
    f = safe_float(v, 0.0)
    return f if math.isfinite(f) else 0.0


def _last_quote(st: Mapping[str, np.ndarray] | None, tab: int, side: int, T: int) -> tuple[float, int | None]:
    if not st or len(st.get("epoch_s", [])) == 0:
        return float("nan"), None
    mask = (np.asarray(st["tab_id"]) == int(tab)) & (np.asarray(st["side"]) == int(side))
    ep = np.asarray(st["epoch_s"])[mask]
    px = np.asarray(st["price_toman"], dtype=np.float64)[mask]
    if len(ep) == 0:
        return float("nan"), None
    idx = int(np.searchsorted(ep, int(T), side="right")) - 1
    if idx < 0 or px[idx] <= 0:
        return float("nan"), None
    return float(px[idx]), int(ep[idx])


def _mid_quote(st: Mapping[str, np.ndarray] | None, tab: int, T: int) -> dict[str, float]:
    bp, be = _last_quote(st, tab, 1, T)
    sp, se = _last_quote(st, tab, -1, T)
    bp_ok, sp_ok = math.isfinite(bp) and bp > 0, math.isfinite(sp) and sp > 0
    if bp_ok and sp_ok:
        mid = 0.5 * (bp + sp)
    elif bp_ok:
        mid = bp
    elif sp_ok:
        mid = sp
    else:
        return {"mid": float("nan"), "age": float("nan"), "spread_bps": float("nan"),
                "buy": bp if bp_ok else float("nan"), "sell": sp if sp_ok else float("nan")}
    ages = [T - e for e in (be, se) if e is not None]
    age = float(min(ages)) if ages else float("nan")
    spread = (bp - sp) / mid * 1e4 if (bp_ok and sp_ok and mid > 0) else 0.0
    return {"mid": float(mid), "age": age, "spread_bps": float(spread),
            "buy": bp if bp_ok else float("nan"), "sell": sp if sp_ok else float("nan")}


def _stream_last_price(st: Mapping[str, np.ndarray] | None, T: int) -> tuple[float, int | None]:
    if not st or len(st.get("epoch_s", [])) == 0:
        return float("nan"), None
    ep = np.asarray(st["epoch_s"], dtype=np.int64)
    px = np.asarray(st.get("price_toman", st.get("price", [])), dtype=np.float64)
    if len(px) != len(ep):
        return float("nan"), None
    idx = int(np.searchsorted(ep, int(T), side="right")) - 1
    if idx < 0 or not math.isfinite(px[idx]) or px[idx] <= 0:
        return float("nan"), None
    return float(px[idx]), int(ep[idx])


def _stream_ret_bps(st: Mapping[str, np.ndarray] | None, T: int, lag_s: int) -> float:
    p0, _ = _stream_last_price(st, T)
    p1, _ = _stream_last_price(st, T - int(lag_s))
    if not (math.isfinite(p0) and math.isfinite(p1) and p0 > 0 and p1 > 0):
        return 0.0
    return float(10000.0 * math.log(p0 / p1))


def _stream_vol_bps(st: Mapping[str, np.ndarray] | None, T: int, window_s: int) -> float:
    if not st or len(st.get("epoch_s", [])) < 3:
        return 22.0
    ep = np.asarray(st["epoch_s"], dtype=np.int64)
    px = np.asarray(st.get("price_toman", st.get("price", [])), dtype=np.float64)
    if len(px) != len(ep):
        return 22.0
    lo = int(np.searchsorted(ep, int(T) - int(window_s), side="left"))
    hi = int(np.searchsorted(ep, int(T), side="right"))
    if hi - lo < 3:
        return 22.0
    p = px[lo:hi]
    p = p[np.isfinite(p) & (p > 0)]
    if len(p) < 3:
        return 22.0
    r = np.diff(np.log(p)) * 1e4
    sd = float(np.std(r)) if len(r) else 0.0
    return sd if math.isfinite(sd) and sd > 0 else 22.0



def _stream_rel_mean_bps(st: Mapping[str, np.ndarray] | None, T: int,
                         px_now: float, window_s: int = 14400) -> float:
    if not st or not (math.isfinite(px_now) and px_now > 0) or len(st.get("epoch_s", [])) == 0:
        return 0.0
    ep = np.asarray(st["epoch_s"], dtype=np.int64)
    px = np.asarray(st.get("price_toman", st.get("price", [])), dtype=np.float64)
    if len(px) != len(ep):
        return 0.0
    hi = int(np.searchsorted(ep, int(T), side="right"))
    lo = int(np.searchsorted(ep[:hi], int(T) - int(window_s), side="left"))
    seg = px[lo:hi]
    seg = seg[np.isfinite(seg) & (seg > 0)]
    if len(seg) < 2:
        return 0.0
    mu = float(np.mean(seg))
    if not (math.isfinite(mu) and mu > 0):
        return 0.0
    return float(clip(10000.0 * math.log(px_now / mu), -1000.0, 1000.0))


def _herat_offer_features(
    usd: Mapping[str, np.ndarray] | None,
    usdt: Mapping[str, np.ndarray] | None, T: int,
) -> tuple[np.ndarray, list[str], dict[str, Any]]:
    vals: list[float] = []
    names: list[str] = []

    def add(name: str, value: Any) -> None:
        names.append(name)
        vals.append(_float_or_zero(value))

    mids = {t: _mid_quote(usd, t, T) for t in (0, 1, 2)}
    for t, label in ((0, "tom"), (1, "today"), (2, "cash")):
        add(f"mid_{label}_rel_4h_bps", _stream_rel_mean_bps(usd, T, mids[t]["mid"], 14400))
        add(f"mid_{label}_age_sec", min(_float_or_zero(mids[t]["age"]), 100000.0))
        add(f"mid_{label}_spread_bps", mids[t]["spread_bps"])
        add(f"is_{label}_fresh", 1.0 if _float_or_zero(mids[t]["age"]) <= 300.0 and math.isfinite(mids[t]["mid"]) else 0.0)
    mt, md, mc = mids[0]["mid"], mids[1]["mid"], mids[2]["mid"]
    add("spread_tom_today_bps", safe_div(mt - md, md) * 1e4 if math.isfinite(mt) and math.isfinite(md) and md > 0 else 0.0)
    add("spread_tom_cash_bps", safe_div(mt - mc, mc) * 1e4 if math.isfinite(mt) and math.isfinite(mc) and mc > 0 else 0.0)
    add("spread_today_cash_bps", safe_div(md - mc, mc) * 1e4 if math.isfinite(md) and math.isfinite(mc) and mc > 0 else 0.0)
    add("is_3tab_active", 1.0 if all(_float_or_zero(mids[t]["age"]) <= 300.0 for t in (0, 1, 2)) else 0.0)
    for t, label in ((0, "tom"), (1, "today"), (2, "cash")):
        for lag, ln in ((300, "5m"), (900, "15m"), (1800, "30m"), (3600, "60m"), (7200, "120m"), (14400, "240m")):
            pnow, pl = mids[t]["mid"], _mid_quote(usd, t, T - lag)["mid"]
            r = 10000.0 * math.log(pnow / pl) if (math.isfinite(pnow) and math.isfinite(pl) and pnow > 0 and pl > 0) else 0.0
            add(f"ret_{label}_{ln}_bps", r)
    vol_tom_5m = _stream_vol_bps(usd, T, 300)
    vol_tom_30m = _stream_vol_bps(usd, T, 1800)
    vol_tom_60m = _stream_vol_bps(usd, T, 3600)
    vol_tom_240m = _stream_vol_bps(usd, T, 14400)
    add("offer_vol_5m_bps", vol_tom_5m)
    add("offer_vol_30m_bps", vol_tom_30m)
    add("offer_vol_60m_bps", vol_tom_60m)
    add("offer_vol_240m_bps", vol_tom_240m)
    vol_scale = float(clip(max(vol_tom_30m, vol_tom_60m, 22.0), 10.0, 80.0))
    add("offer_vol_scale_bps", vol_scale)


    if usd and len(usd.get("epoch_s", [])) > 0:
        ep = np.asarray(usd["epoch_s"], dtype=np.int64)
        side = np.asarray(usd["side"], dtype=np.int8)
        sub = np.asarray(usd["tab_id"], dtype=np.int8)
        qty = np.asarray(usd.get("qty", np.ones(len(ep))), dtype=np.float64)
        hi = int(np.searchsorted(ep, int(T), side="right"))
        for W, ln in ((60, "60s"), (300, "5m"), (900, "15m"), (3600, "60m")):
            lo = int(np.searchsorted(ep[:hi], int(T) - W, side="left"))
            sd = side[lo:hi]
            buy_n = int(np.sum(sd == 1)); sell_n = int(np.sum(sd == -1)); tot = buy_n + sell_n
            add(f"flow_net_imb_{ln}", (buy_n - sell_n) / max(1, tot))
            add(f"flow_count_{ln}", float(tot))
            add(f"flow_volume_{ln}", float(np.nansum(qty[lo:hi])) if tot else 0.0)
            add(f"flow_buy_share_{ln}", buy_n / max(1, tot))
        for tab in (0, 1, 2):
            lo = int(np.searchsorted(ep[:hi], int(T) - 900, side="left"))
            add(f"count_tab{tab}_15m", float(np.sum(sub[lo:hi] == tab)))
        add("last_offer_age_sec", float(T - int(ep[hi - 1])) if hi > 0 else 100000.0)
        lo_b = int(np.searchsorted(ep[:hi], int(T) - 60, side="left"))
        add("offer_burst_60s_log", math.log1p(max(0, hi - lo_b)))
        cross = 0.0
        if math.isfinite(mids[0]["buy"]) and math.isfinite(mids[1]["sell"]):
            cross = 1.0 if mids[0]["buy"] >= mids[1]["sell"] else 0.0
        add("cross_book_inversion_flag", cross)
    else:
        for W, ln in ((60, "60s"), (300, "5m"), (900, "15m"), (3600, "60m")):
            add(f"flow_net_imb_{ln}", 0.0); add(f"flow_count_{ln}", 0.0)
            add(f"flow_volume_{ln}", 0.0); add(f"flow_buy_share_{ln}", 0.5)
        for tab in (0, 1, 2):
            add(f"count_tab{tab}_15m", 0.0)
        add("last_offer_age_sec", 100000.0)
        add("offer_burst_60s_log", 0.0)
        add("cross_book_inversion_flag", 0.0)
    usdt_px, _ = _stream_last_price(usdt, T)
    add("usdt_rel_4h_bps", _stream_rel_mean_bps(usdt, T, usdt_px, 14400))
    for lag, ln in ((60, "1m"), (300, "5m"), (900, "15m"), (3600, "60m"), (7200, "120m"), (14400, "240m")):
        add(f"usdt_ret_{ln}_bps", _stream_ret_bps(usdt, T, lag))
    add("usdt_vol_60m_bps", _stream_vol_bps(usdt, T, 3600))
    for t, label in ((0, "tom"), (1, "today"), (2, "cash")):
        r = 10000.0 * math.log(usdt_px / mids[t]["mid"]) if (math.isfinite(usdt_px) and math.isfinite(mids[t]["mid"]) and usdt_px > 0 and mids[t]["mid"] > 0) else 0.0
        add(f"usdt_minus_{label}_bps", r)
    add("divergence_60m_bps", _stream_ret_bps(usdt, T, 3600) - _stream_ret_bps(usd, T, 3600))
    add("divergence_240m_bps", _stream_ret_bps(usdt, T, 14400) - _stream_ret_bps(usd, T, 14400))
    z1h = 0.0
    if usdt and len(usdt.get("epoch_s", [])) > 0:
        epu = np.asarray(usdt["epoch_s"], dtype=np.int64)
        pxu = np.asarray(usdt.get("price_toman", []), dtype=np.float64)
        hi_u = int(np.searchsorted(epu, int(T), side="right"))
        lo_u = int(np.searchsorted(epu[:hi_u], int(T) - 3600, side="left"))
        seg = pxu[lo_u:hi_u]
        seg = seg[np.isfinite(seg) & (seg > 0)]
        if len(seg) >= 3:
            mu, sd = float(np.mean(seg)), float(np.std(seg))
            if sd > 1e-9 and math.isfinite(usdt_px):
                z1h = (usdt_px - mu) / sd
    add("usdt_z_1h", z1h)
    arr = np.asarray(vals, dtype=np.float64)
    arr = np.clip(np.where(np.isfinite(arr), arr, 0.0), -1e7, 1e7)
    diag = {"vol_scale_bps": vol_scale, "tom_mid": mt, "usdt_last": usdt_px,
            "model_arch": "V2_2_VolNorm_PrunedLGBM"}
    return arr, names, diag



# ---------------------------------------------------------------------------
# Pod 3: Iran news hygiene gate + causal state + calibrated Ridge
# ---------------------------------------------------------------------------
_FA_MAP = str.maketrans({
    "\u064a": "\u06cc", "\u0649": "\u06cc", "\u0626": "\u06cc",
    "\u0643": "\u06a9", "\u0629": "\u0647", "\u06c0": "\u0647",
    "\u0623": "\u0627", "\u0625": "\u0627",
    "\u200c": " ", "\u200d": " ", "\u200f": " ", "\u200e": " ",
    "\u064b": "", "\u064c": "", "\u064d": "", "\u064e": "",
    "\u064f": "", "\u0650": "", "\u0652": "", "\u0640": "",
})


def normalize_fa(text: Any) -> str:
    if text is None:
        return ""
    s = str(text).translate(_FA_MAP)
    digits = "۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩"
    for i, ch in enumerate(digits):
        s = s.replace(ch, str(i % 10))
    return " ".join(s.split())


_NEWS_RELEVANT = (
    "دلار", "طلا", "ارز", "بازار", "سکه", "تورم", "بانک مرکزی", "تحریم",
    "نرخ", "عرضه", "تزریق", "بودجه", "سیاست", "تجارت", "صادرات", "واردات",
    "نقدینگی", "مالیات", "ذخایر", "مبادله", "توافقی", "نیما",
    "gold", "dollar", "fed", "inflation", "sanction", "tariff", "oil",
    "yield", "rate", "war", "central bank", "treasury", "currency", "metal",
)
_NEWS_YELLOW = ("فیلم", "ویدیو", "بازیگر", "فوتبال", "استقلال", "پرسپولیس", "هواداران",
                "سریال", "سینما", "آرایشی", "ورزش", "زلزله", "هواشناسی", "گردشگری")
_NEWS_RECAP = ("قیمت امروز", "قیمت لحظه", "نرخ امروز", "بازار امروز", "قیمت روز")
_NEWS_L4 = ("تحریم", "جنگ", "حمله", "ممنوعیت", "توقف صادرات", "بسته شدن", "تنش نظامی",
            "sanction", "war", "attack")
_NEWS_L3 = ("تزریق", "عرضه", "تخصیص", "مداخله", "بازارساز", "نرخ ارز", "توافقی",
            "نیما", "بانک مرکزی", "افزایش عرضه")
_NEWS_L2 = ("بودجه", "تورم", "نقدینگی", "مالیات", "تجارت", "صادرات", "واردات", "مالی")
_NEWS_INCREASE = ("کاهش عرضه", "توقف", "ممنوعیت", "تحریم", "جنگ", "حمله", "تنش", "کمبود", "کاهش ذخایر")
_NEWS_DECREASE = ("تزریق", "عرضه", "تخصیص", "مداخله", "بازارساز", "افزایش عرضه", "توافق", "کاهش نرخ")
_NEWS_DENIAL = ("تکذیب", "رد شد", "ردیه", "انکار", "جعل", "غیرواقعی")



def _gate_news_item(rec: Mapping[str, Any]) -> dict[str, Any]:
    title_norm = normalize_fa(rec.get("title"))
    body_norm = normalize_fa(rec.get("body"))[:1200]
    text = f"{title_norm} {body_norm}".strip()
    lowered = text.lower()
    pub = safe_int(rec.get("published_epoch", rec.get("pub_epoch", 0)))
    effective = pub + NEWS_LATENCY_SEC
    if rec.get("available_epoch") is not None:
        effective = max(effective, safe_int(rec.get("available_epoch")))
    explicit_kept = rec.get("is_kept")
    explicit_tier = str(rec.get("severity_tier") or rec.get("tier") or "")
    has_relevance = any(k in text or k in lowered for k in _NEWS_RELEVANT)
    is_yellow = any(k in text or k in lowered for k in _NEWS_YELLOW)
    is_recap = any(k in text for k in _NEWS_RECAP) and len(text) < 220
    denial = any(k in text for k in _NEWS_DENIAL)
    ai_ep_in = safe_int(rec.get("ai_analyzed_epoch"), 0)
    ai_rel_in = str(rec.get("ai_relevance") or "").upper()
    ai_cat_in = str(rec.get("ai_category") or "").upper()
    ai_only_candidate = False
    if explicit_kept is not None:
        kept = bool(safe_int(explicit_kept, 0) == 1)
        drop_reason = None if kept else "EXPLICIT_DROP"
        tier = explicit_tier if explicit_tier in NEWS_TIERS else (NEWS_TIER_L2 if kept else "L0_DROP")
    else:
        kept = bool(text) and has_relevance and not (is_yellow and not has_relevance) and not is_recap
        drop_reason = None
        if not text:
            drop_reason = "DROP_EMPTY"
        elif is_yellow and not has_relevance:
            drop_reason = "DROP_YELLOW_OR_IRRELEVANT"
        elif not has_relevance:
            drop_reason = "DROP_YELLOW_OR_IRRELEVANT"
        elif is_recap:
            drop_reason = "DROP_PRICE_RECAP"
        if not kept:
            if (
                bool(text) and not is_yellow and not is_recap
                and ai_ep_in > 0 and ai_rel_in in ("HIGH", "MEDIUM")
                and ai_cat_in in ("IRAN_FX_POLICY", "IRAN_GOLD_BAZAAR", "GEOPOLITICS", "FED_MACRO")
            ):
                kept = True
                ai_only_candidate = True
                drop_reason = None
                tier = NEWS_TIER_L1
            else:
                tier = "L0_DROP"
        elif any(k in text or k in lowered for k in _NEWS_L4):
            tier = NEWS_TIER_L4
        elif any(k in text for k in _NEWS_L3):
            tier = NEWS_TIER_L3
        elif any(k in text for k in _NEWS_L2):
            tier = NEWS_TIER_L2
        else:
            tier = NEWS_TIER_L1
    if not kept:
        return {"kept": False, "drop_reason": drop_reason or "DROP", "tier": "L0_DROP",
                "weight": 0.0, "ttl_sec": 0, "direction_sign": 0.0, "is_denial": False,
                "effective_pub_epoch": effective, "expiry_epoch": effective,
                "title_norm": title_norm, "fx_injection_usd_m": 0.0}
    direction = rec.get("direction_sign")
    if direction is not None:
        dsign = float(np.clip(safe_float(direction, 0.0), -1.0, 1.0))
    elif rec.get("direction") in ("BULLISH", "UP"):
        dsign = 1.0
    elif rec.get("direction") in ("BEARISH", "DOWN"):
        dsign = -1.0
    else:
        inc = any(k in text or k in lowered for k in _NEWS_INCREASE)
        dec = any(k in text for k in _NEWS_DECREASE)
        if inc and not dec:
            dsign = 1.0
        elif dec and not inc:
            dsign = -1.0
        else:
            dsign = 0.0
    if denial:
        dsign = 0.0
    fx_usd = rec.get("fx_injection_usd_m")
    if fx_usd is None:
        import re as _re
        fx_usd = 0.0
        m = _re.search(r"(تزریق|عرضه|تخصیص|اختصاص)\s*(?:[^\d]{0,20})?(\d[\d,\.]*)\s*(میلیون|میلیارد|هزار)", text)
        if m:
            try:
                v = float(m.group(2).replace(",", ""))
                mult = {"هزار": 0.001, "میلیون": 1.0, "میلیارد": 1000.0}.get(m.group(3), 1.0)
                fx_usd = round(v * mult, 3)
            except Exception:
                fx_usd = 0.0
    weight = float(rec.get("weight", NEWS_WEIGHT.get(tier, 0.0)))
    ttl = int(rec.get("ttl_sec", NEWS_TTL.get(tier, 0)))
    if ttl <= 0:
        ttl = NEWS_TTL.get(tier, 3600)
    return {
        "kept": True, "drop_reason": None, "tier": tier, "weight": weight,
        "ttl_sec": ttl, "direction_sign": float(dsign), "is_denial": bool(denial),
        "effective_pub_epoch": int(effective), "expiry_epoch": int(effective + ttl),
        "title_norm": title_norm, "title": str(rec.get("title") or "")[:160],
        "fx_injection_usd_m": safe_float(fx_usd, 0.0),
        "published_epoch": pub, "cluster_id": rec.get("cluster_id", rec.get("raw_id", 0)),
        "raw_id": rec.get("raw_id", 0),
        "ai_only_candidate": bool(ai_only_candidate),
        "ai_analyzed_epoch": ai_ep_in,
        "ai_relevance": ai_rel_in,
        "ai_category": ai_cat_in,
        "ai_iran_fx_direction": str(rec.get("ai_iran_fx_direction") or "").upper(),
        "ai_herat_effective_score": safe_float(rec.get("ai_herat_effective_score"), 0.0),
        "ai_impact_magnitude": safe_float(rec.get("ai_impact_magnitude"), 0.0),
        "ai_confidence": safe_float(rec.get("ai_confidence"), 0.0),
        "ai_prob_up": safe_float(rec.get("ai_prob_up"), 0.0),
        "ai_prob_down": safe_float(rec.get("ai_prob_down"), 0.0),
        "ai_event_status": str(rec.get("ai_event_status") or "").upper(),
        "ai_headline_fa": str(rec.get("ai_headline_fa") or "")[:180],
        "ai_why_important_fa": str(rec.get("ai_why_important_fa") or "")[:180],
        "ai_analysis_fa": str(rec.get("ai_analysis_fa") or "")[:240],
    }


def _strip_future_ai_fields(rec: Mapping[str, Any], T_cut: int | None) -> dict[str, Any]:
    out = dict(rec)
    if T_cut is None:
        return out
    ai_ep = safe_int(out.get("ai_analyzed_epoch"), 0)
    if ai_ep > int(T_cut):
        for k in list(out.keys()):
            if str(k).startswith("ai_"):
                out.pop(k, None)
    return out


def _prepare_herat_news(news: Any, T_cut: int | None = None) -> list[dict[str, Any]]:
    items = normalize_news_items(news, max_analyzed_epoch=T_cut)
    if T_cut is not None:
        items = [_strip_future_ai_fields(r, T_cut) for r in items if int(r["effective_pub_epoch"]) <= int(T_cut)]
    kept: list[dict[str, Any]] = []
    for rec in items:
        gated = _gate_news_item(rec)
        if gated.get("kept"):
            kept.append(gated)
    kept.sort(key=lambda r: (int(r["effective_pub_epoch"]), safe_int(r.get("raw_id"))))
    return kept


def _herat_news_state_at(
    kept: Sequence[Mapping[str, Any]], T: int,
    usdt_bars: Mapping[str, np.ndarray] | None = None,
) -> dict[str, Any]:
    T_int = int(T)
    active = [
        r for r in kept
        if int(r["effective_pub_epoch"]) <= T_int <= int(r["expiry_epoch"])
    ]
    tier_dir = {t: 0.0 for t in NEWS_TIERS}
    tier_abs = {t: 0.0 for t in NEWS_TIERS}
    active_count = len(active)
    cluster_counts: dict[Any, int] = {}
    for r in active:
        cid = r.get("cluster_id")
        cluster_counts[cid] = cluster_counts.get(cid, 0) + 1
    corrob_sum = 0.0
    novelty = 0
    denial_count = 0
    tape_signed = 0.0
    if usdt_bars is not None and len(usdt_bars.get("bar_epoch", [])) > 0:
        ep = np.asarray(usdt_bars["bar_epoch"], dtype=np.int64)
        cl = np.asarray(usdt_bars["close"], dtype=np.float64)
        idx0 = int(np.searchsorted(ep, T_int - 60, side="right")) - 1
        idx1 = int(np.searchsorted(ep, T_int - 660, side="right")) - 1
        if idx0 >= 0 and idx1 >= 0 and cl[idx0] > 0 and cl[idx1] > 0:
            tape_signed = float(clip(10000.0 * math.log(cl[idx0] / cl[idx1]), -100.0, 100.0))
    ai_analyzed_news = 0
    scored_active: list[tuple[float, dict[str, Any]]] = []
    for r in active:
        age = max(0.0, float(T_int - int(r["effective_pub_epoch"])))
        hl = max(1.0, NEWS_HALF_LIFE.get(str(r["tier"]), 3600.0))
        decay = math.exp(-age / hl)
        corr = max(1, int(cluster_counts.get(r.get("cluster_id"), 1)))
        corrob_sum += max(0, corr - 1)
        corr_boost = min(1.6, 1.0 + 0.15 * math.log1p(max(0, corr - 1)))
        mult = 0.0 if r.get("is_denial") else 1.0
        if r.get("is_denial"):
            denial_count += 1
        if age <= 1800:
            novelty = 1
        sign = safe_float(r.get("direction_sign"), 0.0)
        tier = str(r["tier"])
        eff_weight = safe_float(r.get("weight"), 0.0)
        ai_ep = safe_int(r.get("ai_analyzed_epoch"), 0)
        if r.get("ai_only_candidate") and not (0 < ai_ep <= T_int):
            continue
        ai_used = False
        if 0 < ai_ep <= T_int:
            ai_rel = str(r.get("ai_relevance") or "").upper()
            ai_ev = str(r.get("ai_event_status") or "").upper()
            if ai_rel in ("IRRELEVANT", "NOISE", "DROP") or ai_ev in ("DENIED", "CANCELLED", "RETRACTED", "FALSE"):
                mult = 0.0
            else:
                ai_dir_raw = str(r.get("ai_iran_fx_direction") or "").upper()
                ai_conf = clip(safe_float(r.get("ai_confidence"), 0.6), 0.0, 1.0)
                ai_mag = clip(safe_float(r.get("ai_impact_magnitude"), 0.5), 0.0, 1.0)
                if ai_dir_raw in ("BULLISH", "UP", "BULL"):
                    sign = max(0.4, ai_mag * max(0.5, ai_conf))
                    ai_used = True
                elif ai_dir_raw in ("BEARISH", "DOWN", "BEAR"):
                    sign = -max(0.4, ai_mag * max(0.5, ai_conf))
                    ai_used = True
                elif ai_dir_raw in ("NEUTRAL", "FLAT", "RANGE", "UNCERTAIN"):
                    p_up = safe_float(r.get("ai_prob_up"), 0.0)
                    p_dn = safe_float(r.get("ai_prob_down"), 0.0)
                    sign = float(clip((p_up - p_dn) * max(0.5, ai_conf), -1.0, 1.0))
                    ai_used = True
                if ai_rel == "HIGH" and tier in (NEWS_TIER_L1, NEWS_TIER_L2):
                    tier = NEWS_TIER_L3
                    eff_weight = max(eff_weight, NEWS_WEIGHT.get(NEWS_TIER_L3, eff_weight))
                elif ai_rel == "MEDIUM" and tier == NEWS_TIER_L1:
                    tier = NEWS_TIER_L2
                    eff_weight = max(eff_weight, NEWS_WEIGHT.get(NEWS_TIER_L2, eff_weight))
            if ai_used:
                ai_analyzed_news += 1
        burner = eff_weight * decay * corr_boost * mult
        tier_dir[tier] = tier_dir.get(tier, 0.0) + burner * sign
        tier_abs[tier] = tier_abs.get(tier, 0.0) + burner * abs(sign)
        if mult > 0.0:
            scored_active.append((abs(burner * sign) + 0.1 * burner, {
                "tier": tier,
                "dir": round(float(sign), 3),
                "weight": round(float(burner), 3),
                "ai": ai_used,
                "headline": (r.get("ai_headline_fa") or r.get("title") or r.get("title_norm") or "")[:140],
                "why_fa": (r.get("ai_why_important_fa") or "")[:140],
            }))
    scored_active.sort(key=lambda x: -x[0])
    top_active_news = [item for _, item in scored_active[:5]]
    feats = [
        tier_dir[NEWS_TIER_L1], tier_dir[NEWS_TIER_L2],
        tier_dir[NEWS_TIER_L3], tier_dir[NEWS_TIER_L4],
        math.log1p(max(0.0, corrob_sum)), float(novelty),
        clip(tape_signed / 25.0, -5.0, 5.0),
        math.log1p(max(0, active_count)),
    ]
    vec = np.asarray(feats, dtype=np.float64)
    vec = np.where(np.isfinite(vec), vec, 0.0)
    return {
        "feature_vector": vec, "active_count": active_count,
        "tier_dir": tier_dir, "tier_abs": tier_abs,
        "corroboration": corrob_sum, "novelty": novelty,
        "tape_bps_signed": tape_signed, "denial_count": denial_count,
        "max_fx_injection_usd_m": max([safe_float(r.get("fx_injection_usd_m")) for r in active] or [0.0]),
        "ai_analyzed_news": int(ai_analyzed_news),
        "top_active_news": top_active_news,
    }



# ---------------------------------------------------------------------------
# Pod 4: Tehran clock/session Bayesian-shrunk prior + Pod1/Pod2 interactions
# ---------------------------------------------------------------------------
def _herat_session_for_hour(hour: int) -> str:
    h = int(hour)
    if 9 <= h <= 13:
        return S1
    if 14 <= h <= 16:
        return S2
    if 17 <= h <= 21:
        return S3
    return OFF


def _herat_clock_features(T: int) -> dict[str, Any]:
    from .desk_common import tehran_parts
    tp = tehran_parts(int(T))
    hour = tp["hour"]
    mod = tp["minute_of_day"]
    session = _herat_session_for_hour(hour)
    hour_frac = mod / 60.0
    ang = 2.0 * math.pi * hour_frac / 24.0
    return {
        "session_phase": session, "tehran_hour": hour, "tehran_date": tp["date"],
        "jalali_weekday": tp["jalali_weekday"], "minute_of_day": mod,
        "is_open_30m": bool(hour == 9 and tp["minute"] < 30),
        "is_hour16_handoff": bool(hour == 16),
        "is_thursday": bool(tp["jalali_weekday"] == 5),
        "is_friday": bool(tp["jalali_weekday"] == 6),
        "sin_hour": math.sin(ang), "cos_hour": math.cos(ang),
        "hour_frac": hour_frac,
    }


class _HeratPriorEngine:
    """Bayesian-shrunk session/weekday vol multiplier + directional prior."""

    def __init__(self, vol_prior_weight: float = 40.0, prior_shrink_weight: float = 120.0) -> None:
        self.vol_w = float(vol_prior_weight)
        self.prior_w = float(prior_shrink_weight)
        self.vol_cells_session: dict[str, float] = {}
        self.vol_cells_session_wd: dict[str, float] = {}
        self.vol_cells_session_open: dict[str, float] = {}
        self.prior_sess: dict[str, float] = {}
        self.prior_sess_wd: dict[str, float] = {}
        self.prior_global = 0.0
        self.abs_baseline = 1.0
        self.baseline_sigma = MIN_SIGMA_BPS
        self.r_q10 = -30.0
        self.r_q90 = 30.0
        self.r_sigma = 15.0

    def fit(self, y: np.ndarray, sessions: Sequence[str], weekdays: Sequence[int],
            is_open30: Sequence[bool]) -> "_HeratPriorEngine":
        y = np.asarray(y, dtype=np.float64)
        ok = np.isfinite(y)
        y = y[ok]
        sess = [s for s, o in zip(sessions, ok) if o]
        wds = [int(w) for w, o in zip(weekdays, ok) if o]
        ops = [bool(v) for v, o in zip(is_open30, ok) if o]
        if len(y) == 0:
            y = np.zeros(1, dtype=np.float64)
            sess, wds, ops = [OFF], [0], [False]
        self.prior_global = float(np.mean(y))
        self.baseline_sigma = max(MIN_SIGMA_BPS, float(np.std(y)))
        abs_y = np.abs(y - self.prior_global)
        self.abs_baseline = float(np.median(abs_y))
        if not math.isfinite(self.abs_baseline) or self.abs_baseline <= 1e-9:
            self.abs_baseline = max(1.0, self.baseline_sigma)
        from collections import defaultdict
        by_s: dict[str, list[float]] = defaultdict(list)
        by_sw: dict[str, list[float]] = defaultdict(list)
        by_so: dict[str, list[float]] = defaultdict(list)
        y_s: dict[str, list[float]] = defaultdict(list)
        y_sw: dict[str, list[float]] = defaultdict(list)
        for yi, a, s, w, o in zip(y, abs_y, sess, wds, ops):
            by_s[s].append(float(a)); by_sw[f"{s}|{w}"].append(float(a))
            by_so[f"{s}|{int(bool(o))}"].append(float(a))
            y_s[s].append(float(yi)); y_sw[f"{s}|{w}"].append(float(yi))
        prior = self.abs_baseline
        for s, vals in by_s.items():
            arr = np.asarray(vals)
            self.vol_cells_session[s] = float((arr.sum() + self.vol_w * prior) / (len(arr) + self.vol_w) / prior)
        for key, vals in by_sw.items():
            arr = np.asarray(vals)
            s = key.split("|")[0]
            base = self.vol_cells_session.get(s, 1.0) * prior
            self.vol_cells_session_wd[key] = float((arr.sum() + self.vol_w * base) / (len(arr) + self.vol_w) / prior)
        for key, vals in by_so.items():
            arr = np.asarray(vals)
            s = key.split("|")[0]
            base = self.vol_cells_session.get(s, 1.0) * prior
            self.vol_cells_session_open[key] = float((arr.sum() + self.vol_w * base) / (len(arr) + self.vol_w) / prior)
        for s, vals in y_s.items():
            arr = np.asarray(vals)
            self.prior_sess[s] = float((arr.sum() + self.prior_w * self.prior_global) / (len(arr) + self.prior_w))
        for key, vals in y_sw.items():
            arr = np.asarray(vals)
            s = key.split("|")[0]
            base = self.prior_sess.get(s, self.prior_global)
            self.prior_sess_wd[key] = float((arr.sum() + self.prior_w * base) / (len(arr) + self.prior_w))
        resid = y - np.asarray([self.prior_sess_wd.get(f"{s}|{w}", self.prior_sess.get(s, self.prior_global))
                                for s, w in zip(sess, wds)])
        if len(resid) >= 5:
            self.r_q10 = float(np.quantile(resid, 0.10))
            self.r_q90 = float(np.quantile(resid, 0.90))
            self.r_sigma = max(MIN_SIGMA_BPS, float(np.std(resid)))
        else:
            self.r_q10, self.r_q90, self.r_sigma = -30.0, 30.0, max(MIN_SIGMA_BPS, self.baseline_sigma)
        return self



    def predict_one(self, session: str, weekday: int, is_open30: bool) -> dict[str, float]:
        vol = self.vol_cells_session.get(session, 1.0)
        vol = self.vol_cells_session_wd.get(f"{session}|{int(weekday)}", vol)
        vol = self.vol_cells_session_open.get(f"{session}|{int(bool(is_open30))}", vol)
        vol = float(clip(vol, 0.35, 2.5))
        prior = self.prior_sess.get(session, self.prior_global)
        prior = self.prior_sess_wd.get(f"{session}|{int(weekday)}", prior)
        sigma = max(MIN_SIGMA_BPS, self.baseline_sigma * vol)
        return {
            "vol_mult": vol, "prior_bps": float(prior), "sigma_bps": float(sigma),
            "q10_prior_bps": float(prior + self.r_q10 * vol),
            "q90_prior_bps": float(prior + self.r_q90 * vol),
        }

    def to_state(self) -> dict[str, Any]:
        return {
            "vol_w": self.vol_w, "prior_w": self.prior_w,
            "vol_cells_session": dict(self.vol_cells_session),
            "vol_cells_session_wd": dict(self.vol_cells_session_wd),
            "vol_cells_session_open": dict(self.vol_cells_session_open),
            "prior_sess": dict(self.prior_sess),
            "prior_sess_wd": dict(self.prior_sess_wd),
            "prior_global": self.prior_global, "abs_baseline": self.abs_baseline,
            "baseline_sigma": self.baseline_sigma,
            "r_q10": self.r_q10, "r_q90": self.r_q90, "r_sigma": self.r_sigma,
        }

    @classmethod
    def from_state(cls, state: Mapping[str, Any]) -> "_HeratPriorEngine":
        obj = cls(vol_prior_weight=safe_float(state.get("vol_w"), 40.0),
                  prior_shrink_weight=safe_float(state.get("prior_w"), 120.0))
        obj.vol_cells_session = {str(k): safe_float(v) for k, v in (state.get("vol_cells_session") or {}).items()}
        obj.vol_cells_session_wd = {str(k): safe_float(v) for k, v in (state.get("vol_cells_session_wd") or {}).items()}
        obj.vol_cells_session_open = {str(k): safe_float(v) for k, v in (state.get("vol_cells_session_open") or {}).items()}
        obj.prior_sess = {str(k): safe_float(v) for k, v in (state.get("prior_sess") or {}).items()}
        obj.prior_sess_wd = {str(k): safe_float(v) for k, v in (state.get("prior_sess_wd") or {}).items()}
        obj.prior_global = safe_float(state.get("prior_global"), 0.0)
        obj.abs_baseline = safe_float(state.get("abs_baseline"), 1.0)
        obj.baseline_sigma = max(MIN_SIGMA_BPS, safe_float(state.get("baseline_sigma"), MIN_SIGMA_BPS))
        obj.r_q10 = safe_float(state.get("r_q10"), -30.0)
        obj.r_q90 = safe_float(state.get("r_q90"), 30.0)
        obj.r_sigma = max(MIN_SIGMA_BPS, safe_float(state.get("r_sigma"), 15.0))
        return obj


def _pod4_interaction_features(
    prior_bps: float, vol_mult: float, pod1_pred: float, pod2_pred: float,
    session: str, is_hour16: bool, is_open30: bool,
) -> np.ndarray:
    s1 = 1.0 if session == S1 else 0.0
    s2 = 1.0 if session == S2 else 0.0
    s3 = 1.0 if session == S3 else 0.0
    p1n = safe_div(pod1_pred, MIN_SIGMA_BPS)
    p2n = safe_div(pod2_pred, MIN_SIGMA_BPS)
    return np.asarray([
        prior_bps, pod1_pred, pod2_pred, p1n, p2n, vol_mult,
        s1, s2, s3, float(is_hour16), float(is_open30),
        pod1_pred * s1, pod1_pred * s2, pod1_pred * s3,
        pod2_pred * s1, pod2_pred * s2, pod2_pred * s3,
        p1n * vol_mult, p2n * vol_mult,
    ], dtype=np.float64)



B0_FEATURE_NAMES = [
    "pod1_pred", "pod1_norm", "pod1_conf", "pod2_pred", "pod2_norm",
    "pod3_pred", "pod3_norm", "pod3_active", "pod3_l3", "pod3_l4",
    "pod4_pred", "pod4_norm", "pod4_vol_mult", "pod4_prior_bps",
    "sess_s1", "sess_s2", "sess_s3", "is_hour16_handoff", "is_open_30m",
    "conflict_abs", "conflict_norm", "agreement_sign",
    "p1_x_s1", "p1_x_s2", "p1_x_s3", "p2_x_s1", "p2_x_s2", "p2_x_s3",
    "p1norm_x_vol", "p2norm_x_vol",
    "mae_w_p1", "mae_w_p2", "mae_w_p3", "mae_w_p4",
    "hit_w_p1", "hit_w_p2", "hit_w_p3", "hit_w_p4",
]


def _herat_b0_features(pods: Mapping[str, Mapping[str, Any]], clock: Mapping[str, Any],
                       weights: Sequence[float], hit_weights: Sequence[float]) -> np.ndarray:
    def g(pod: str, key: str, default: float = 0.0) -> float:
        return safe_float((pods.get(pod) or {}).get(key), default)
    p1p, p1s, p1c = g("pod1", "pred_bps"), max(MIN_SIGMA_BPS, g("pod1", "sigma_bps", 15)), g("pod1", "confidence")
    p2p, p2s = g("pod2", "pred_bps"), max(MIN_SIGMA_BPS, g("pod2", "sigma_bps", 15))
    p3p, p3s = g("pod3", "pred_bps"), max(MIN_SIGMA_BPS, g("pod3", "sigma_bps", 15))
    p4p, p4s = g("pod4", "pred_bps"), max(MIN_SIGMA_BPS, g("pod4", "sigma_bps", 15))
    p3_pl = pods.get("pod3") or {}
    tier_dir = p3_pl.get("tier_dir") if isinstance(p3_pl.get("tier_dir"), Mapping) else {}
    sess = str(clock.get("session_phase") or OFF)
    s1, s2, s3 = (1.0 if sess == s else 0.0 for s in (S1, S2, S3))
    vol = max(0.05, g("pod4", "vol_mult", 1.0))
    p1n, p2n = p1p / p1s, p2p / p2s
    p3n, p4n = p3p / p3s, p4p / p4s
    conflict_abs = abs(p1p - p2p)
    conflict_norm = conflict_abs / max(MIN_SIGMA_BPS, math.hypot(p1s, p2s))
    if p1p == 0 or p2p == 0:
        agreement = 0.0
    else:
        agreement = 1.0 if (p1p > 0) == (p2p > 0) else -1.0
    w = list(weights) + [0.25] * max(0, 4 - len(weights))
    hw = list(hit_weights) + [0.0] * max(0, 4 - len(hit_weights))
    feat = [
        p1p, p1n, p1c, p2p, p2n,
        p3p, p3n, 1.0 if g("pod3", "active_count") > 0 else 0.0,
        safe_float(tier_dir.get(NEWS_TIER_L3), 0.0), safe_float(tier_dir.get(NEWS_TIER_L4), 0.0),
        p4p, p4n, vol, g("pod4", "prior_bps"),
        s1, s2, s3, 1.0 if clock.get("is_hour16_handoff") else 0.0,
        1.0 if clock.get("is_open_30m") else 0.0,
        conflict_abs, conflict_norm, agreement,
        p1p * s1, p1p * s2, p1p * s3, p2p * s1, p2p * s2, p2p * s3,
        p1n * vol, p2n * vol,
        w[0], w[1], w[2], w[3], hw[0], hw[1], hw[2], hw[3],
    ]
    arr = np.asarray(feat, dtype=np.float64)
    return np.clip(np.where(np.isfinite(arr), arr, 0.0), -1e7, 1e7)



# ---------------------------------------------------------------------------
# Data resolution helpers
# ---------------------------------------------------------------------------
def _close_at(bars: Mapping[str, np.ndarray] | None, target_epoch: int) -> float:
    if not bars or len(bars.get("bar_epoch", [])) == 0:
        return float("nan")
    ep = np.asarray(bars["bar_epoch"], dtype=np.int64)
    idx = int(np.searchsorted(ep, int(target_epoch) - 60, side="right")) - 1
    if idx < 0:
        return float("nan")
    px = float(bars["close"][idx])
    return px if math.isfinite(px) and px > 0 else float("nan")


def _resolve_origins_from_db(desk_db: Path | str | None) -> tuple[list[int], list[float]]:
    if desk_db is None:
        return [], []
    p = Path(desk_db)
    if not p.exists():
        return [], []
    try:
        conn = sqlite3.connect(f"file:{p.resolve()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT origin_epoch, spot_price_toman FROM decision_grid ORDER BY origin_epoch ASC"
            ).fetchall()
        finally:
            conn.close()
        return [int(r[0]) for r in rows], [safe_float(r[1]) for r in rows]
    except sqlite3.Error:
        return [], []


def _close_and_age_at(bars: Mapping[str, np.ndarray] | None, target_epoch: int) -> tuple[float, float, int]:
    if not bars or len(bars.get("bar_epoch", [])) == 0:
        return float("nan"), 1e9, -1
    ep = np.asarray(bars["bar_epoch"], dtype=np.int64)
    idx = int(np.searchsorted(ep, int(target_epoch) - 60, side="right")) - 1
    if idx < 0:
        return float("nan"), 1e9, -1
    px = float(bars["close"][idx])
    bar_ep = int(ep[idx])
    age = float(max(0, int(target_epoch) - (bar_ep + 60)))
    if not (math.isfinite(px) and px > 0):
        return float("nan"), 1e9, -1
    return px, age, bar_ep


def _resolve_outcomes_matrix(
    outcomes: Any, origins: Sequence[int], spots: Sequence[float],
    bars: Mapping[str, np.ndarray] | None,
    desk_db: Path | str | None = None,
) -> np.ndarray:
    origins_arr = np.asarray(origins, dtype=np.int64)
    spots_arr = np.asarray(spots, dtype=np.float64)
    n = len(origins_arr)
    Y = np.full((n, len(contracts.HORIZONS_MINUTES)), np.nan, dtype=np.float64)
    if isinstance(outcomes, Mapping):
        for hi, h in enumerate(contracts.HORIZONS_MINUTES):
            arr = outcomes.get(h, outcomes.get(str(h)))
            if arr is not None:
                vals = np.asarray(arr, dtype=np.float64).reshape(-1)
                if len(vals) == n:
                    Y[:, hi] = vals
                continue
            col = []
            any_key = False
            for T in origins_arr:
                item = outcomes.get((int(T), int(h)))
                if item is not None:
                    any_key = True
                    col.append(safe_float(item, float("nan")))
                else:
                    col.append(float("nan"))
            if any_key:
                Y[:, hi] = np.asarray(col, dtype=np.float64)
        if np.isfinite(Y).any():
            return Y
    if outcomes is not None:
        try:
            arr = np.asarray(outcomes, dtype=np.float64)
            if arr.ndim == 2 and arr.shape[1] == len(contracts.HORIZONS_MINUTES):
                if len(arr) == n:
                    return arr
            elif arr.ndim == 2 and arr.shape[0] == len(contracts.HORIZONS_MINUTES):
                if arr.shape[1] == n:
                    return arr.T
        except (TypeError, ValueError):
            pass
    db_settled: dict[tuple[int, int], float] = {}
    if desk_db is not None:
        p = Path(desk_db)
        if p.exists():
            try:
                conn = sqlite3.connect(f"file:{p.resolve()}?mode=ro", uri=True)
                try:
                    rows = conn.execute(
                        "SELECT origin_epoch, horizon_min, actual_return_bps, is_valid "
                        "FROM settled_outcomes WHERE is_valid = 1 AND actual_return_bps IS NOT NULL"
                    ).fetchall()
                    for o_ep, hm, val, valid in rows:
                        if int(valid or 0) == 1 and val is not None and math.isfinite(float(val)):
                            db_settled[(int(o_ep), int(hm))] = float(val)
                finally:
                    conn.close()
            except sqlite3.Error:
                db_settled = {}
    from .desk_common import tehran_parts
    for i, T in enumerate(origins_arr):
        Ti = int(T)
        t_date = tehran_parts(Ti)["date"]
        sp0, age0, ep0 = _close_and_age_at(bars, Ti)
        sp_use = float(spots_arr[i]) if i < len(spots_arr) and math.isfinite(spots_arr[i]) and spots_arr[i] > 0 else sp0
        for hi, h in enumerate(contracts.HORIZONS_MINUTES):
            key = (Ti, int(h))
            if key in db_settled:
                ret = db_settled[key]
                if math.isfinite(ret) and abs(ret) <= 1500.0:
                    Y[i, hi] = ret
                continue
            if not (math.isfinite(sp_use) and sp_use > 0 and age0 <= 300.0):
                continue
            T1 = Ti + int(h) * 60
            if tehran_parts(T1)["date"] != t_date:
                continue
            tgt, age1, ep1 = _close_and_age_at(bars, T1)
            if math.isfinite(tgt) and tgt > 0 and age1 <= 300.0 and ep1 > ep0:
                ret = 10000.0 * math.log(tgt / sp_use)
                if math.isfinite(ret) and abs(ret) <= 1500.0:
                    Y[i, hi] = ret
    return Y



# ---------------------------------------------------------------------------
# Engine class
# ---------------------------------------------------------------------------
class HeratDeskEngine:
    """V3.3 Herat desk runtime with clean fit/predict API."""

    def __init__(self, bundle_state: Mapping[str, Any] | None = None) -> None:
        self.bundle_state: dict[str, Any] | None = (
            dict(bundle_state) if bundle_state is not None else None
        )

    @classmethod
    def from_state(cls, bundle_state: Mapping[str, Any]) -> "HeratDeskEngine":
        return cls(bundle_state)

    def fit(
        self, *, bars: Any = None, offers: Any = None, news: Any = None,
        macro: Any = None, origins: Sequence[int] | None = None,
        outcomes: Any = None, desk_db: Path | str | None = None,
        ohlcv_db: Path | str | None = None,
        market_store_db: Path | str | None = None,
        news_db: Path | str | None = None,
        since_epoch: int | None = None, until_epoch: int | None = None,
        max_train_origins: int | None = None, **kwargs: Any,
    ) -> dict[str, Any]:
        bar_coll = _resolve_fit_bars(bars, ohlcv_db, since_epoch, until_epoch)
        offer_coll = _resolve_fit_offers(offers, market_store_db, since_epoch, until_epoch)
        news_items = _resolve_fit_news(news, news_db, since_epoch, until_epoch)
        db_origins, db_spots = _resolve_origins_from_db(desk_db)
        bar_main = bar_coll.get(VALID_SERIES)
        if origins is not None and len(origins) > 0:
            origins_arr = np.sort(np.asarray(origins, dtype=np.int64))
            spots = [
                db_spots[db_origins.index(int(t))] if int(t) in db_origins
                else _close_at(bar_main, int(t))
                for t in origins_arr
            ]
        elif db_origins:
            origins_arr = np.asarray(db_origins, dtype=np.int64)
            spots = list(db_spots)
        elif bar_main and len(bar_main.get("bar_epoch", [])) > 0:
            ep = np.asarray(bar_main["bar_epoch"], dtype=np.int64)
            t0 = int(ep[0]) + 3600
            t_last = int(ep[-1]) - 240 * 60
            if t_last <= t0:
                origins_arr = np.asarray([int(ep[-1])], dtype=np.int64)
            else:
                origins_arr = np.arange(t0, t_last + 1, 900, dtype=np.int64)
            spots = []
        else:
            origins_arr = np.asarray([], dtype=np.int64)
            spots = []
        if max_train_origins is not None and len(origins_arr) > max(1, int(max_train_origins)):
            sel = np.linspace(0, len(origins_arr) - 1, int(max_train_origins)).astype(np.int64)
            sel = np.unique(sel)
            origins_arr = origins_arr[sel]
        spots_arr = np.asarray([
            spot if math.isfinite(spot) and spot > 0 else _close_at(bar_main, int(t))
            for t, spot in zip(origins_arr, spots if len(spots) == len(origins_arr) else [float("nan")] * len(origins_arr))
        ], dtype=np.float64)
        spots_arr = np.where(np.isfinite(spots_arr) & (spots_arr > 0), spots_arr, 0.0)
        Y = _resolve_outcomes_matrix(outcomes, origins_arr, spots_arr, bar_main, desk_db=desk_db)
        state = _fit_herat_state(
            origins_arr, spots_arr, Y, bar_coll, offer_coll, news_items,
            desk_db=str(desk_db) if desk_db is not None else None,
        )
        self.bundle_state = state
        return state

    def predict_origin(
        self, T: int, bundle_state: Mapping[str, Any] | None = None,
        live_data: Mapping[str, Any] | None = None, desk_conn: sqlite3.Connection | None = None,
        *, use_llm: bool = False, **kwargs: Any,
    ) -> dict[str, Any]:
        state = bundle_state if bundle_state is not None else self.bundle_state
        if state is None:
            raise ValueError("HeratDeskEngine has no fitted bundle_state")
        return _predict_herat(int(T), state, live_data or {}, desk_conn, use_llm=bool(use_llm), **kwargs)

    def build_pod_features(self, T: int, live_data: Mapping[str, Any] | None = None,
                           bundle_state: Mapping[str, Any] | None = None) -> dict[str, Any]:
        state = bundle_state if bundle_state is not None else self.bundle_state
        if state is None:
            raise ValueError("HeratDeskEngine has no fitted bundle_state")
        return _herat_pod_features(int(T), state, live_data or {})



# ---------------------------------------------------------------------------
# Fit input resolution
# ---------------------------------------------------------------------------
def _resolve_fit_bars(bars: Any, ohlcv_db: Path | str | None, since: int | None, until: int | None) -> dict[str, dict[str, np.ndarray]]:
    if bars is not None:
        return normalize_bars_collection({"bars": bars}, default_code=VALID_SERIES)
    if ohlcv_db is not None:
        try:
            p = Path(ohlcv_db)
            if p.exists():
                loaded = live_feeds.load_ohlcv_bars(
                    [VALID_SERIES, "ABSHODEH_PAPER_TOMORROW", "XAUUSD", "USDT_IRT"],
                    int(since or 0), until_epoch=until, ohlcv_db=p,
                )
                return {
                    code: {
                        "bar_epoch": np.asarray(arr["bar_epoch"], dtype=np.int64),
                        "open": np.asarray(arr["open"], dtype=np.float64),
                        "high": np.asarray(arr["high"], dtype=np.float64),
                        "low": np.asarray(arr["low"], dtype=np.float64),
                        "close": np.asarray(arr["close"], dtype=np.float64),
                        "tick_count": np.asarray(arr["tick_count"], dtype=np.int64),
                        "trade_count": np.asarray(arr["trade_count"], dtype=np.int64),
                        "buy_count": np.asarray(arr["buy_count"], dtype=np.int64),
                        "sell_count": np.asarray(arr["sell_count"], dtype=np.int64),
                    }
                    for code, arr in loaded.items() if len(arr["bar_epoch"]) > 0
                }
        except Exception:
            pass
    return {}


def _resolve_fit_offers(offers: Any, market_store_db: Path | str | None, since: int | None, until: int | None) -> dict[str, dict[str, np.ndarray]]:
    if offers is not None:
        return normalize_offers_collection({"offers": offers})
    if market_store_db is not None:
        try:
            p = Path(market_store_db)
            if p.exists():
                out: dict[str, dict[str, np.ndarray]] = {}
                for code in ("USD_HERAT", "WALLEX_PUBLIC_API", "PRIVATE_GOLD_CHANNEL",
                             "BINANCE_PAXG_PUBLIC_API", "XAUUSD"):
                    try:
                        raw = live_feeds.load_recent_offers(
                            code, int(since or 0), until_epoch=until,
                            market_store_db=p, limit=None,
                        )
                        if len(raw.get("epoch_s", [])) > 0:
                            out[code] = normalize_offer_stream(raw, source_code=code)
                    except Exception:
                        continue
                return out
        except Exception:
            pass
    return {}


def _resolve_fit_news(news: Any, news_db: Path | str | None, since: int | None, until: int | None) -> list[dict[str, Any]]:
    if news is not None:
        return normalize_news_items(news)
    if news_db is not None:
        try:
            p = Path(news_db)
            if p.exists():
                loaded = live_feeds.load_recent_news(int(since or 0), until_epoch=until, news_db=p)
                return normalize_news_items(loaded)
        except Exception:
            pass
    return []



# ---------------------------------------------------------------------------
# Fit implementation
# ---------------------------------------------------------------------------
def _fit_herat_state(
    origins: np.ndarray, spots: np.ndarray, Y: np.ndarray,
    bar_coll: Mapping[str, Mapping[str, np.ndarray]],
    offer_coll: Mapping[str, Mapping[str, np.ndarray]],
    news_items: Sequence[Mapping[str, Any]],
    desk_db: str | None = None,
) -> dict[str, Any]:
    origins = np.asarray(origins, dtype=np.int64)
    spots = np.asarray(spots, dtype=np.float64)
    Y = np.asarray(Y, dtype=np.float64)
    n = len(origins)
    if Y.ndim != 2 or Y.shape[0] != n:
        Y = np.full((n, len(contracts.HORIZONS_MINUTES)), np.nan, dtype=np.float64)
        if len(origins) == 0:
            Y = np.zeros((0, len(contracts.HORIZONS_MINUTES)), dtype=np.float64)
    horizons = list(contracts.HORIZONS_MINUTES)
    k_h = len(horizons)
    bars_main = bar_coll.get(VALID_SERIES)

    # ---------------- Pod 1: multi-scale TCN / ridge fallback ----------------
    bf = _bar_features_for_origins(bars_main, origins, spot=spots)
    X1, seq1, feat1_names = bf["X_tab"], bf["X_seq"], bf["feature_names"]
    m1 = PyTorchSequenceRegressor(
        backend="tcn", seq_channels=SEQ_CHANNELS, tab_dim=int(X1.shape[1]),
        n_targets=k_h, seq_len=SEQ_LEN, hidden=20, epochs=8, batch_size=128, seed=42,
    )
    m1.fit(seq1, X1, Y)
    pq1 = m1.predict_quantiles(seq1, X1)  # (N, K, 3)
    p1_pred = pq1[:, :, 1]
    p1_sigma = np.maximum(MIN_SIGMA_BPS, (pq1[:, :, 2] - pq1[:, :, 0]) / 2.5631)

    # ---------------- Pod 2: causal offer stream PrunedLGBM ------------------
    usd_all = offer_coll.get("USD_HERAT")
    usdt_all = offer_coll.get("WALLEX_PUBLIC_API") or offer_coll.get("USDT_IRT")
    X2_rows: list[np.ndarray] = []
    vol_scale = np.full(n, 22.0, dtype=np.float64)
    pod2_names: list[str] = []
    for i, T in enumerate(origins):
        usd_c = filter_offers_causal(usd_all, int(T))
        usdt_c = filter_offers_causal(usdt_all, int(T))
        vec, nm, diag = _herat_offer_features(usd_c, usdt_c, int(T))
        X2_rows.append(vec)
        vol_scale[i] = safe_float(diag.get("vol_scale_bps"), 22.0)
        if not pod2_names:
            pod2_names = list(nm)
    X2 = np.vstack(X2_rows) if X2_rows else np.zeros((0, len(pod2_names)), dtype=np.float64)
    age_col = pod2_names.index("last_offer_age_sec") if "last_offer_age_sec" in pod2_names else -1
    p2_active_mask = (X2[:, age_col] < 7200.0) if (X2.ndim == 2 and X2.shape[0] == n and age_col >= 0) else np.ones(n, dtype=bool)
    p2_models: list[dict[str, Any]] = []
    p2_zq10: list[float] = []
    p2_zq90: list[float] = []
    p2_pred = np.zeros((n, k_h), dtype=np.float64)
    p2_vol = np.zeros((n, k_h), dtype=np.float64)
    for hi, h in enumerate(horizons):
        floor_h, cap_h = VOL_BOUNDS[int(h)]
        vh = np.clip(vol_scale * math.sqrt(float(h) / 60.0), floor_h, cap_h)
        p2_vol[:, hi] = vh
        valid = np.isfinite(Y[:, hi])
        if int(valid.sum()) >= 2 and X2.shape[0] == n:
            mod = PrunedVolNormLGBM(top_k=24, n_estimators=60, seed=42).fit(
                X2[valid], Y[valid, hi], vol=vh[valid], row_mask=p2_active_mask[valid]
            )
            pred = mod.predict_bps(X2, vh) if X2.shape[1] else np.zeros(n)
            act_v = np.where(valid & p2_active_mask)[0]
            if len(act_v) >= 60:
                cut_a = int(len(act_v) * 0.65)
                tr_i, va_i = act_v[:cut_a], act_v[cut_a:]
                m_oof2 = PrunedVolNormLGBM(top_k=24, n_estimators=60, seed=42).fit(
                    X2[tr_i], Y[tr_i, hi], vol=vh[tr_i]
                )
                p_va2 = m_oof2.predict_bps(X2[va_i], vh[va_i])
                zres = (Y[va_i, hi] - p_va2) / np.maximum(vh[va_i], 1e-6)
                z10_raw, z90_raw = float(np.quantile(zres, 0.10)), float(np.quantile(zres, 0.90))
                w_s = min(1.0, float(len(va_i)) / 300.0)
                zq10 = w_s * z10_raw + (1.0 - w_s) * (-1.2816)
                zq90 = w_s * z90_raw + (1.0 - w_s) * 1.2816
            else:
                zres = (Y[valid, hi] - pred[valid]) / np.maximum(vh[valid], 1e-6)
                if len(zres) >= 5:
                    zq10, zq90 = float(np.quantile(zres, 0.10)), float(np.quantile(zres, 0.90))
                else:
                    sd = max(float(np.std(zres)) if len(zres) else 1.0, 0.5)
                    zq10, zq90 = -1.2816 * sd, 1.2816 * sd
            p2_models.append(mod.to_state())
        else:
            mod = PrunedVolNormLGBM(top_k=24, n_estimators=30, seed=42)
            mod.fit(np.zeros((1, max(1, X2.shape[1]))), np.zeros(1))
            pred = np.zeros(n)
            zq10, zq90 = -1.2816, 1.2816
            p2_models.append(mod.to_state())
        p2_zq10.append(float(zq10)); p2_zq90.append(float(zq90))
        p2_pred[:, hi] = pred

    # ---------------- Pod 3: news hygiene + calibrated Ridge ----------------
    kept_news = _prepare_herat_news(news_items)
    usdt_bars = bar_coll.get("USDT_IRT")
    X3_rows: list[np.ndarray] = []
    news_states: list[dict[str, Any]] = []
    for T in origins:
        st = _herat_news_state_at(kept_news, int(T), usdt_bars=usdt_bars)
        X3_rows.append(st["feature_vector"])
        news_states.append(st)
    X3 = np.vstack(X3_rows) if X3_rows else np.zeros((0, 8), dtype=np.float64)
    p3_active_mask = np.asarray(
        [int(s.get("active_count", 0)) > 0 for s in news_states], dtype=bool
    ) if len(news_states) == n else np.zeros(n, dtype=bool)
    p3_nonneg = (0, 1, 2, 3)
    p3_zero = (4, 5, 7)
    p3_models: list[dict[str, Any]] = []
    p3_resid_q10: list[float] = []
    p3_resid_q90: list[float] = []
    p3_baseline_sigma: list[float] = []
    p3_pred = np.zeros((n, k_h), dtype=np.float64)
    for hi, h in enumerate(horizons):
        valid = np.isfinite(Y[:, hi])
        fit_mask = valid & p3_active_mask
        if int(fit_mask.sum()) < 8:
            fit_mask = valid
        if int(fit_mask.sum()) >= 2 and X3.shape[0] == n:
            mod3 = TabularRidgeModel(
                alpha=400.0, fit_intercept=False, clip_scale=2.5, zero_row_preserve=True,
                nonneg_indices=p3_nonneg, zero_indices=p3_zero,
            )
            mod3.fit(X3[fit_mask], Y[fit_mask, hi])
            pred = mod3.predict(X3)
            resid = Y[fit_mask, hi] - pred[fit_mask]
        else:
            mod3 = TabularRidgeModel(
                alpha=400.0, fit_intercept=False, clip_scale=2.5, zero_row_preserve=True,
                nonneg_indices=p3_nonneg, zero_indices=p3_zero,
            )
            mod3.fit(np.zeros((1, 8)), np.zeros(1))
            pred = np.zeros(n)
            resid = np.asarray([], dtype=np.float64)
        p3_models.append(mod3.to_state())
        if len(resid) >= 5:
            q10, q90 = float(np.quantile(resid, 0.10)), float(np.quantile(resid, 0.90))
            base_sig = max(MIN_SIGMA_BPS, float(np.std(resid)))
        else:
            base_sig = max(MIN_SIGMA_BPS, float(np.std(Y[valid, hi])) if int(valid.sum()) >= 2 else 15.0)
            q10, q90 = -1.2816 * base_sig, 1.2816 * base_sig
        p3_resid_q10.append(float(q10)); p3_resid_q90.append(float(q90))
        p3_baseline_sigma.append(float(base_sig))
        p3_pred[:, hi] = pred

    # ---------------- Chronological expanding OOF for Pod 4 & Pod 5 (B0) ----
    clocks = [_herat_clock_features(int(T)) for T in origins]
    sessions = [c["session_phase"] for c in clocks]
    weekdays = [int(c["jalali_weekday"]) for c in clocks]
    opens = [bool(c["is_open_30m"]) for c in clocks]
    p2_sigma = np.maximum(
        MIN_SIGMA_BPS,
        (np.asarray(p2_zq90) - np.asarray(p2_zq10))[None, :] / 2.5631 * p2_vol,
    ) if k_h else np.zeros((n, 0))

    oof_p1 = p1_pred.copy()
    oof_p1_sig = p1_sigma.copy()
    oof_p2 = np.zeros((n, k_h), dtype=np.float64)
    oof_p2_filled = np.zeros((n, k_h), dtype=bool)
    oof_p2_sig = p2_sigma.copy()
    oof_p3 = p3_pred.copy()
    oof_mask = np.zeros(n, dtype=bool)
    if n >= 240:
        oof_blocks = [(int(n * 0.35), int(n * 0.55)), (int(n * 0.55), int(n * 0.78)), (int(n * 0.78), n)]
    elif n >= 160:
        oof_blocks = [(int(n * 0.50), int(n * 0.75)), (int(n * 0.75), n)]
    elif n >= 80:
        oof_blocks = [(int(n * 0.60), n)]
    else:
        oof_blocks = []
    for b_tr, b_va in oof_blocks:
        if b_tr < 24 or b_va <= b_tr:
            continue
        oof_mask[b_tr:b_va] = True
        try:
            m1_b = PyTorchSequenceRegressor(
                backend="tcn", seq_channels=SEQ_CHANNELS, tab_dim=int(X1.shape[1]),
                n_targets=k_h, seq_len=SEQ_LEN, hidden=20, epochs=4, batch_size=128, seed=42,
            )
            m1_b.fit(seq1[:b_tr], X1[:b_tr], Y[:b_tr])
            pq_b = m1_b.predict_quantiles(seq1[b_tr:b_va], X1[b_tr:b_va])
            oof_p1[b_tr:b_va, :] = np.clip(pq_b[:, :, 1], pq_b[:, :, 0], pq_b[:, :, 2])
            oof_p1_sig[b_tr:b_va, :] = np.maximum(MIN_SIGMA_BPS, (pq_b[:, :, 2] - pq_b[:, :, 0]) / 2.5631)
        except Exception:
            pass
        for hi, h in enumerate(horizons):
            floor_h, cap_h = VOL_BOUNDS[int(h)]
            vh_all = np.clip(vol_scale * math.sqrt(float(h) / 60.0), floor_h, cap_h)
            v_tr = np.isfinite(Y[:b_tr, hi])
            if int((v_tr & p2_active_mask[:b_tr]).sum()) >= 40 and X2.shape[0] == n:
                m2_b = PrunedVolNormLGBM(top_k=24, n_estimators=60, seed=42).fit(
                    X2[:b_tr][v_tr], Y[:b_tr, hi][v_tr], vol=vh_all[:b_tr][v_tr],
                    row_mask=p2_active_mask[:b_tr][v_tr],
                )
                va_act = p2_active_mask[b_tr:b_va]
                if np.any(va_act):
                    p_va = m2_b.predict_bps(X2[b_tr:b_va][va_act], vh_all[b_tr:b_va][va_act])
                    slice_p2 = oof_p2[b_tr:b_va, hi]
                    slice_p2[va_act] = p_va
                    slice_f = oof_p2_filled[b_tr:b_va, hi]
                    slice_f[va_act] = True
            fm3 = v_tr & p3_active_mask[:b_tr]
            if int(fm3.sum()) < 8:
                fm3 = v_tr
            if int(fm3.sum()) >= 2 and X3.shape[0] == n:
                m3_b = TabularRidgeModel(
                    alpha=400.0, fit_intercept=False, clip_scale=2.5, zero_row_preserve=True,
                    nonneg_indices=p3_nonneg, zero_indices=p3_zero,
                )
                m3_b.fit(X3[:b_tr][fm3], Y[:b_tr, hi][fm3])
                oof_p3[b_tr:b_va, hi] = m3_b.predict(X3[b_tr:b_va])
    # Active-tail 2-block expanding OOF for Pod 2 when market_store only covers the tail.
    for hi, h in enumerate(horizons):
        if int(oof_p2_filled[:, hi].sum()) < 40 and X2.shape[0] == n:
            floor_h, cap_h = VOL_BOUNDS[int(h)]
            vh_all = np.clip(vol_scale * math.sqrt(float(h) / 60.0), floor_h, cap_h)
            act_v = np.where(np.isfinite(Y[:, hi]) & p2_active_mask)[0]
            m_a = len(act_v)
            if m_a >= 60:
                for a_tr, a_va in ((int(m_a * 0.45), int(m_a * 0.72)), (int(m_a * 0.72), m_a)):
                    if a_tr >= 20 and a_va > a_tr:
                        tr_i, va_i = act_v[:a_tr], act_v[a_tr:a_va]
                        m2_a = PrunedVolNormLGBM(top_k=24, n_estimators=60, seed=42).fit(
                            X2[tr_i], Y[tr_i, hi], vol=vh_all[tr_i]
                        )
                        oof_p2[va_i, hi] = m2_a.predict_bps(X2[va_i], vh_all[va_i])
                        oof_p2_filled[va_i, hi] = True
    meta_idx = np.where(oof_mask)[0] if int(oof_mask.sum()) >= 20 else np.arange(n)

    # ---------------- Pod 4: clock prior + Pod1/Pod2 interactions ------------
    p4_prior_states: list[dict[str, Any]] = []
    p4_inter_states: list[dict[str, Any]] = []
    p4_resid_q10: list[float] = []
    p4_resid_q90: list[float] = []
    p4_sigma_train: list[float] = []
    p4_pred = np.zeros((n, k_h), dtype=np.float64)
    p4_sigma = np.full((n, k_h), MIN_SIGMA_BPS, dtype=np.float64)
    p4_vol_mult = np.ones((n, k_h), dtype=np.float64)
    p4_prior_bps = np.zeros((n, k_h), dtype=np.float64)
    for hi, h in enumerate(horizons):
        valid = np.isfinite(Y[:, hi])
        prior = _HeratPriorEngine().fit(
            Y[valid, hi] if int(valid.sum()) else np.zeros(1),
            [sessions[i] for i in np.where(valid)[0]] or [OFF],
            [weekdays[i] for i in np.where(valid)[0]] or [0],
            [opens[i] for i in np.where(valid)[0]] or [False],
        )
        pouts = [prior.predict_one(sessions[i], weekdays[i], opens[i]) for i in range(n)]
        for i in range(n):
            p4_vol_mult[i, hi] = pouts[i]["vol_mult"]
            p4_prior_bps[i, hi] = pouts[i]["prior_bps"]
        X4 = np.vstack([
            _pod4_interaction_features(
                pouts[i]["prior_bps"], pouts[i]["vol_mult"],
                float(oof_p1[i, hi]), float(oof_p2[i, hi]),
                sessions[i], clocks[i]["is_hour16_handoff"], opens[i],
            ) for i in range(n)
        ]) if n else np.zeros((0, 19), dtype=np.float64)
        X4_fit_mask = np.zeros(n, dtype=bool)
        X4_fit_mask[meta_idx] = True
        X4_fit_mask &= valid
        if int(X4_fit_mask.sum()) < 8:
            X4_fit_mask = valid
        inter = B0HuberCombiner(alpha=150.0, epsilon=1.35)
        if int(X4_fit_mask.sum()) >= 5 and n:
            inter.fit(X4[X4_fit_mask], Y[X4_fit_mask, hi])
            pred4 = inter.predict(X4) if n else np.zeros(0)
            resid = Y[X4_fit_mask, hi] - pred4[X4_fit_mask]
        else:
            inter.fit(np.zeros((1, X4.shape[1] if X4.ndim == 2 else 1)), np.zeros(1))
            pred4 = np.asarray([pouts[i]["prior_bps"] for i in range(n)], dtype=np.float64)
            resid = Y[valid, hi] - pred4[valid] if int(valid.sum()) else np.asarray([])
        if len(resid) >= 5:
            q10, q90 = float(np.quantile(resid, 0.10)), float(np.quantile(resid, 0.90))
            sig4 = max(MIN_SIGMA_BPS, float(np.std(resid)))
        else:
            sig4 = max(MIN_SIGMA_BPS, prior.r_sigma)
            q10, q90 = prior.r_q10, prior.r_q90
        p4_prior_states.append(prior.to_state())
        p4_inter_states.append(inter.to_state())
        p4_resid_q10.append(float(q10)); p4_resid_q90.append(float(q90))
        p4_sigma_train.append(float(sig4))
        p4_pred[:, hi] = np.clip(pred4, -3.0 * sig4, 3.0 * sig4)
        p4_sigma[:, hi] = np.maximum(MIN_SIGMA_BPS, sig4 * p4_vol_mult[:, hi])

    # ---------------- Pod 5: B0 Huber combiner + conformal bands -------------
    p5_models: list[dict[str, Any]] = []
    p5_conformal: list[dict[str, Any]] = []
    for hi, h in enumerate(horizons):
        valid = np.isfinite(Y[:, hi])
        oof_valid_idx = np.intersect1d(meta_idx, np.where(valid)[0])
        if len(oof_valid_idx) >= 10:
            inv_m = np.zeros(4, dtype=np.float64)
            hit_m = np.zeros(4, dtype=np.float64)
            y_m = Y[oof_valid_idx, hi]
            for pk, pmat in enumerate((oof_p1, oof_p2, oof_p3, p4_pred)):
                pm = pmat[oof_valid_idx, hi]
                inv_m[pk] = 1.0 / max(float(np.mean(np.abs(pm - y_m))), 1.0)
                dm = np.abs(pm) >= 10.0
                nd = int(dm.sum())
                if nd >= 10:
                    hr = float(np.mean(np.sign(pm[dm]) == np.sign(y_m[dm])))
                    shr = (nd * hr + 20.0 * 0.5) / (nd + 20.0)
                    hit_m[pk] = max(0.0, shr - 0.5)
            w_oof = (inv_m / inv_m.sum()).tolist() if inv_m.sum() > 1e-9 else [0.25] * 4
            hw_oof = (hit_m / hit_m.sum()).tolist() if hit_m.sum() > 1e-9 else [0.0] * 4
        else:
            w_oof, hw_oof = [0.25] * 4, [0.0] * 4
        rows: list[np.ndarray] = []
        for i in range(n):
            pods_i = {
                "pod1": {"pred_bps": float(oof_p1[i, hi]), "sigma_bps": float(oof_p1_sig[i, hi]),
                         "confidence": float(1.0 - math.exp(-abs(float(oof_p1[i, hi])) / max(MIN_SIGMA_BPS, float(oof_p1_sig[i, hi]))))},
                "pod2": {"pred_bps": float(oof_p2[i, hi]), "sigma_bps": float(oof_p2_sig[i, hi])},
                "pod3": {"pred_bps": float(oof_p3[i, hi]), "sigma_bps": float(p3_baseline_sigma[hi]),
                         "active_count": int(news_states[i].get("active_count", 0)),
                         "tier_dir": news_states[i].get("tier_dir", {})},
                "pod4": {"pred_bps": float(p4_pred[i, hi]), "sigma_bps": float(p4_sigma[i, hi]),
                         "vol_mult": float(p4_vol_mult[i, hi]), "prior_bps": float(p4_prior_bps[i, hi])},
            }
            rows.append(_herat_b0_features(pods_i, clocks[i], w_oof, hw_oof))
        X5 = np.vstack(rows) if rows else np.zeros((0, len(B0_FEATURE_NAMES)), dtype=np.float64)
        ev = np.maximum(MIN_SIGMA_BPS, p4_sigma[:, hi] if n else np.asarray([]))
        max_abs = CLAMP_VOL_MULT * ev
        fit5_idx = oof_valid_idx if len(oof_valid_idx) >= 20 else np.where(valid)[0]
        m5 = B0HuberCombiner(alpha=250.0, epsilon=1.35)
        if len(fit5_idx) >= 5 and n:
            m5.fit(X5[fit5_idx], Y[fit5_idx, hi])
            if len(fit5_idx) >= 80:
                c1 = int(len(fit5_idx) * 0.40)
                c2 = int(len(fit5_idx) * 0.70)
                m5_a = B0HuberCombiner(alpha=250.0, epsilon=1.35).fit(
                    X5[fit5_idx[:c1]], Y[fit5_idx[:c1], hi]
                )
                m5_b = B0HuberCombiner(alpha=250.0, epsilon=1.35).fit(
                    X5[fit5_idx[:c2]], Y[fit5_idx[:c2], hi]
                )
                idx_a = fit5_idx[c1:c2]
                idx_b = fit5_idx[c2:]
                p_a = np.clip(m5_a.predict(X5[idx_a]), -max_abs[idx_a], max_abs[idx_a])
                p_b = np.clip(m5_b.predict(X5[idx_b]), -max_abs[idx_b], max_abs[idx_b])
                cal_idx = np.concatenate([idx_a, idx_b])
                p_cal = np.concatenate([p_a, p_b])
                resid_cal = Y[cal_idx, hi] - p_cal
                ev_cal = ev[cal_idx]
                vm_cal = p4_vol_mult[cal_idx, hi]
            elif len(fit5_idx) >= 40:
                cut5 = int(len(fit5_idx) * 0.65)
                m5_cal = B0HuberCombiner(alpha=250.0, epsilon=1.35).fit(
                    X5[fit5_idx[:cut5]], Y[fit5_idx[:cut5], hi]
                )
                cal_idx = fit5_idx[cut5:]
                p_cal = np.clip(m5_cal.predict(X5[cal_idx]), -max_abs[cal_idx], max_abs[cal_idx])
                resid_cal = Y[cal_idx, hi] - p_cal
                ev_cal = ev[cal_idx]
                vm_cal = p4_vol_mult[cal_idx, hi]
            else:
                p_cal = np.clip(m5.predict(X5[fit5_idx]), -max_abs[fit5_idx], max_abs[fit5_idx])
                resid_cal = Y[fit5_idx, hi] - p_cal
                ev_cal = ev[fit5_idx]
                vm_cal = p4_vol_mult[fit5_idx, hi]
        else:
            m5.fit(np.zeros((1, X5.shape[1] if X5.ndim == 2 else 1)), np.zeros(1))
            resid_cal = np.asarray([-30.0, 30.0], dtype=np.float64)
            ev_cal = np.asarray([15.0, 15.0], dtype=np.float64)
            vm_cal = np.asarray([1.0, 1.0], dtype=np.float64)
        ok_r = np.isfinite(resid_cal) & np.isfinite(ev_cal)
        p5_models.append(m5.to_state())
        p5_conformal.append({
            "resid": [float(v) for v in (resid_cal[ok_r] if np.any(ok_r) else np.asarray([-30.0, 30.0]))],
            "vol": [float(v) for v in (ev_cal[ok_r] if np.any(ok_r) else np.asarray([15.0, 15.0]))],
            "vm": [float(v) for v in (vm_cal[ok_r] if np.any(ok_r) else np.asarray([1.0, 1.0]))],
        })
    state = {
        "schema_version": contracts.SCHEMA_VERSION,
        "desk_key": DESK_KEY,
        "horizons": horizons,
        "pod1": {
            "model": m1.to_state(), "feature_names": list(feat1_names),
            "seq_len": SEQ_LEN, "seq_channels": SEQ_CHANNELS,
        },
        "pod2": {
            "models": p2_models, "feature_names": list(pod2_names),
            "resid_z10": p2_zq10, "resid_z90": p2_zq90,
        },
        "pod3": {
            "models": p3_models, "resid_q10": p3_resid_q10,
            "resid_q90": p3_resid_q90, "baseline_sigma": p3_baseline_sigma,
        },
        "pod4": {
            "prior": p4_prior_states, "interaction": p4_inter_states,
            "resid_q10": p4_resid_q10, "resid_q90": p4_resid_q90,
            "sigma_train": p4_sigma_train,
        },
        "pod5": {
            "models": p5_models, "conformal": p5_conformal,
            "feature_names": list(B0_FEATURE_NAMES),
        },
        "last_spot": float(spots[-1]) if len(spots) else 0.0,
        "desk_db": desk_db,
        "meta": {
            "engine_version": contracts.ENGINE_VERSION,
            "n_origins_train": int(n),
            "n_oof_meta_rows": int(len(meta_idx)),
            "n_pod2_features": int(X2.shape[1]) if X2.ndim == 2 else 0,
            "n_pod1_features": int(X1.shape[1]) if X1.ndim == 2 else 0,
            "n_news_kept": int(len(kept_news)),
            "model_names": [POD1_MODEL, POD2_MODEL, POD3_MODEL, POD4_MODEL, BRAIN_B0_MODEL],
        },
    }
    return state



# ---------------------------------------------------------------------------
# Live feature computation + prediction
# ---------------------------------------------------------------------------
def _herat_normalize_live(
    live_data: Mapping[str, Any] | None, *, T_cut: int | None = None
) -> dict[str, Any]:
    ld = live_data or {}
    bars_coll = normalize_bars_collection(ld, default_code=VALID_SERIES)
    offers_coll = normalize_offers_collection(ld)
    raw_news = None
    for key in ("news", "news_items", "raw_news"):
        if key in ld:
            raw_news = ld.get(key)
            break
    news_items = (
        normalize_news_items(raw_news, max_analyzed_epoch=T_cut)
        if raw_news is not None
        else []
    )
    return {"bars": bars_coll, "offers": offers_coll, "news": news_items, "raw": ld}


def _herat_compute_features(T: int, state: Mapping[str, Any], live_data: Mapping[str, Any] | None) -> dict[str, Any]:
    T_int = int(T)
    norm = _herat_normalize_live(live_data, T_cut=T_int)
    bars_coll = norm["bars"]
    bars_main_raw = bars_coll.get(VALID_SERIES)
    bars_main = filter_bars_causal(bars_main_raw, T_int)
    spot = safe_float(
        (live_data or {}).get("spot_price_toman", (live_data or {}).get("spot", 0.0)), 0.0
    )
    if spot <= 0:
        ep_last, px_last, _ = latest_bar_at(bars_main, T_int)
        spot = safe_float(px_last, 0.0)
    if spot <= 0:
        spot = safe_float(state.get("last_spot"), 0.0)
    bf = _bar_features_for_origins(bars_main, [T_int], spot=[spot])
    X1, seq1 = bf["X_tab"], bf["X_seq"]
    usd_all = norm["offers"].get("USD_HERAT")
    usdt_all = norm["offers"].get("WALLEX_PUBLIC_API") or norm["offers"].get("USDT_IRT")
    usd_c = filter_offers_causal(usd_all, T_int)
    usdt_c = filter_offers_causal(usdt_all, T_int)
    vec2, names2, diag2 = _herat_offer_features(usd_c, usdt_c, T_int)
    kept_news = _prepare_herat_news(norm["news"], T_cut=T_int)
    usdt_bars = filter_bars_causal(bars_coll.get("USDT_IRT"), T_int)
    news_state = _herat_news_state_at(kept_news, T_int, usdt_bars=usdt_bars)
    clock = _herat_clock_features(T_int)
    return {
        "T": T_int, "spot": spot, "bars_main": bars_main,
        "X1": X1, "seq1": seq1, "pod1_feature_names": bf["feature_names"],
        "pod2_vec": vec2, "pod2_names": names2, "pod2_diag": diag2,
        "pod3_vec": news_state["feature_vector"], "news_state": news_state,
        "clock": clock, "kept_news": kept_news,
    }


def _herat_pod_features(T: int, state: Mapping[str, Any], live_data: Mapping[str, Any] | None) -> dict[str, Any]:
    f = _herat_compute_features(T, state, live_data)
    return {
        "pod1": {"features": f["X1"][0].tolist(), "seq_shape": list(f["seq1"].shape),
                 "feature_names": list(f["pod1_feature_names"])},
        "pod2": {"features": f["pod2_vec"].tolist(), "feature_names": list(f["pod2_names"])},
        "pod3": {"features": f["pod3_vec"].tolist(), "active_count": f["news_state"]["active_count"]},
        "pod4": {"clock": {k: sanitize_json(v) for k, v in f["clock"].items()}},
    }



def _predict_herat(
    T: int, state: Mapping[str, Any], live_data: Mapping[str, Any] | None,
    desk_conn: sqlite3.Connection | None = None, *, use_llm: bool = False,
    runtime_db_path: Path | str | None = None, **kwargs: Any,
) -> dict[str, Any]:
    f = _herat_compute_features(T, state, live_data)
    T_int = int(f["T"])
    spot = float(f["spot"])
    horizons = [int(h) for h in state.get("horizons", contracts.HORIZONS_MINUTES)]
    k_h = len(horizons)
    split = split_tag_for_epoch(T_int)
    clock = f["clock"]
    sessions = str(clock["session_phase"])
    weekday = int(clock["jalali_weekday"])
    is_open30 = bool(clock["is_open_30m"])

    # Pod 1
    m1 = PyTorchSequenceRegressor.from_state(state["pod1"]["model"])
    pq1 = m1.predict_quantiles(f["seq1"], f["X1"])
    pod1_vals: list[dict[str, Any]] = []
    for hi, h in enumerate(horizons):
        q10, q50, q90 = (float(pq1[0, hi, j]) for j in range(3))
        sig = max(MIN_SIGMA_BPS, (q90 - q10) / 2.5631)
        pred = clip(q50, q10, q90)
        pod1_vals.append({
            "pred_bps": pred, "q10_bps": q10, "q50_bps": q50, "q90_bps": q90,
            "sigma_bps": sig, "confidence": confidence_from_q(p10=q10, p90=q90, pred=pred),
            "regime_tag": "TCN_CALIBRATED",
            "payload": {"pod": "pod1", "arch": "TA_4_PyTorch_MultiScale_TCN",
                        "seq_len": SEQ_LEN, "n_features": int(f["X1"].shape[1])},
        })
    # Pod 2
    p2_state = state["pod2"]
    vec2 = np.asarray(f["pod2_vec"], dtype=np.float64).reshape(1, -1)
    vol_scale = safe_float(f["pod2_diag"].get("vol_scale_bps"), 22.0)
    pod2_vals: list[dict[str, Any]] = []
    for hi, h in enumerate(horizons):
        floor_h, cap_h = VOL_BOUNDS[int(h)]
        vh = float(clip(vol_scale * math.sqrt(float(h) / 60.0), floor_h, cap_h))
        try:
            mod2 = PrunedVolNormLGBM.from_state(p2_state["models"][hi])
            if vec2.shape[1] > 0 and mod2.median is not None and len(mod2.median) == vec2.shape[1]:
                z = float(mod2.predict_z(vec2)[0])
            else:
                z = 0.0
        except Exception:
            z = 0.0
        rz10 = safe_float((p2_state.get("resid_z10") or [0.0] * k_h)[hi], -1.2816)
        rz90 = safe_float((p2_state.get("resid_z90") or [0.0] * k_h)[hi], 1.2816)
        pred = z * vh
        q10 = min(pred, (z + rz10) * vh)
        q90 = max(pred, (z + rz90) * vh)
        sig = max(MIN_SIGMA_BPS, (q90 - q10) / 2.5631)
        pod2_vals.append({
            "pred_bps": float(pred), "q10_bps": float(q10), "q50_bps": float(pred),
            "q90_bps": float(q90), "sigma_bps": sig,
            "confidence": confidence_from_q(p10=q10, p90=q90, pred=pred),
            "regime_tag": f"VOL={vh:.1f}",
            "payload": {"pod": "pod2", "arch": "V2_2_VolNorm_PrunedLGBM",
                        "vol_scale_bps": round(vol_scale, 3), "vol_h_bps": round(vh, 3),
                        "n_features": int(vec2.shape[1])},
        })
    # Pod 3
    p3_state = state["pod3"]
    feat3 = np.asarray(f["pod3_vec"], dtype=np.float64).reshape(1, -1)
    news_state = f["news_state"]
    pod3_vals: list[dict[str, Any]] = []
    for hi, h in enumerate(horizons):
        try:
            mod3 = TabularRidgeModel.from_state(p3_state["models"][hi])
            pred3 = float(mod3.predict(feat3)[0]) if feat3.shape[1] > 0 else 0.0
        except Exception:
            pred3 = 0.0
        has_news = bool(np.any(np.abs(feat3) > 1e-9))
        base_sig = max(MIN_SIGMA_BPS, safe_float((p3_state.get("baseline_sigma") or [15.0] * k_h)[hi], 15.0))
        if not has_news:
            pred3 = 0.0
            q10 = -1.2816 * base_sig
            q90 = 1.2816 * base_sig
        else:
            rq10 = safe_float((p3_state.get("resid_q10") or [-30.0] * k_h)[hi], -30.0)
            rq90 = safe_float((p3_state.get("resid_q90") or [30.0] * k_h)[hi], 30.0)
            q10 = min(pred3, pred3 + rq10)
            q90 = max(pred3, pred3 + rq90)
        sig = max(MIN_SIGMA_BPS, (q90 - q10) / 2.5631) if has_news else base_sig
        pod3_vals.append({
            "pred_bps": float(pred3), "q10_bps": float(q10), "q50_bps": float(pred3),
            "q90_bps": float(q90), "sigma_bps": float(sig),
            "confidence": confidence_from_q(p10=q10, p90=q90, pred=pred3) if has_news else 0.0,
            "regime_tag": f"NEWS_ACTIVE_{news_state['active_count']}" if has_news else "NO_NEWS_ARCHIVE",
            "active_count": int(news_state["active_count"]),
            "tier_dir": dict(news_state["tier_dir"]),
            "payload": {"pod": "pod3", "arch": "NEWS_2_Calibrated_Ridge",
                        "active_count": int(news_state["active_count"]),
                        "tier_dir": dict(news_state["tier_dir"]),
                        "novelty": int(news_state["novelty"]),
                        "tape_bps_signed": round(safe_float(news_state["tape_bps_signed"]), 3),
                        "ai_analyzed_news": int(news_state.get("ai_analyzed_news", 0)),
                        "top_active_news": list(news_state.get("top_active_news") or [])},
        })


    # Pod 4
    p4_state = state["pod4"]
    pod4_vals: list[dict[str, Any]] = []
    for hi, h in enumerate(horizons):
        try:
            prior = _HeratPriorEngine.from_state(p4_state["prior"][hi])
        except Exception:
            prior = _HeratPriorEngine()
        pout = prior.predict_one(sessions, weekday, is_open30)
        p1_pred = pod1_vals[hi]["pred_bps"]
        p2_pred = pod2_vals[hi]["pred_bps"]
        x4 = _pod4_interaction_features(
            pout["prior_bps"], pout["vol_mult"], p1_pred, p2_pred,
            sessions, bool(clock["is_hour16_handoff"]), is_open30,
        ).reshape(1, -1)
        try:
            inter = B0HuberCombiner.from_state(p4_state["interaction"][hi])
            pred4 = float(inter.predict(x4)[0]) if inter.coef_ is not None else pout["prior_bps"]
        except Exception:
            pred4 = pout["prior_bps"]
        vm = max(0.05, pout["vol_mult"])
        rq10 = safe_float((p4_state.get("resid_q10") or [-30.0] * k_h)[hi], -30.0)
        rq90 = safe_float((p4_state.get("resid_q90") or [30.0] * k_h)[hi], 30.0)
        sig_train = max(MIN_SIGMA_BPS, safe_float((p4_state.get("sigma_train") or [15.0] * k_h)[hi], 15.0))
        q10 = min(pred4, pred4 + rq10 * vm)
        q90 = max(pred4, pred4 + rq90 * vm)
        sig = max(MIN_SIGMA_BPS, sig_train * vm)
        pod4_vals.append({
            "pred_bps": float(pred4), "q10_bps": float(q10), "q50_bps": float(pred4),
            "q90_bps": float(q90), "sigma_bps": float(sig), "vol_mult": float(vm),
            "prior_bps": float(pout["prior_bps"]),
            "confidence": confidence_from_q(p10=q10, p90=q90, pred=pred4),
            "regime_tag": f"{sessions}|WD{weekday}",
            "payload": {"pod": "pod4", "arch": "POD4_SESSION_REGIME_V1",
                        "session_phase": sessions, "vol_mult": round(vm, 4),
                        "prior_bps": round(float(pout["prior_bps"]), 4),
                        "is_open_30m": bool(is_open30),
                        "is_hour16_handoff": bool(clock["is_hour16_handoff"])},
        })

    # Pod 5: B0 numeric desk brain
    p5_state = state["pod5"]
    try:
        sc = CausalPodScorecard(
            DESK_KEY,
            desk_db_path=state.get("desk_db") or runtime_db_path,
            desk_conn=desk_conn,
        )
        wv = sc.weight_vectors(T_int, conn=desk_conn)
    except Exception:
        wv = {"mae_w": {h: np.full(4, 0.25) for h in horizons},
              "hit_w": {h: np.zeros(4) for h in horizons}}
    poddict_base = {
        "pod1": {"pred_bps": pod1_vals, "sigma_bps": pod1_vals, "confidence": pod1_vals},
    }
    b0_predictions: dict[int, HorizonPrediction] = {}
    b0_rows: list[dict[str, Any]] = []
    b0_numeric: dict[str, dict[str, Any]] = {}
    for hi, h in enumerate(horizons):
        p1v, p2v, p3v, p4v = pod1_vals[hi], pod2_vals[hi], pod3_vals[hi], pod4_vals[hi]
        pods_dict = {"pod1": p1v, "pod2": p2v, "pod3": {**p3v, "active_count": p3v.get("active_count", 0)},
                     "pod4": p4v}
        w = wv["mae_w"].get(int(h), np.full(4, 0.25))
        hw = wv["hit_w"].get(int(h), np.zeros(4))
        x5 = _herat_b0_features(pods_dict, clock, w, hw).reshape(1, -1)
        try:
            m5 = B0HuberCombiner.from_state(p5_state["models"][hi])
            pred5_raw = float(m5.predict(x5)[0]) if m5.coef_ is not None else 0.0
        except Exception:
            pred5_raw = 0.0
        ev = max(MIN_SIGMA_BPS, float(p4v["sigma_bps"]))
        max_abs = CLAMP_VOL_MULT * ev
        pred5 = clip(pred5_raw, -max_abs, max_abs)
        conf_st = (p5_state.get("conformal") or [{}] * k_h)[hi] or {}
        resid_tr = np.asarray(conf_st.get("resid", [-30.0, 30.0]), dtype=np.float64)
        vol_tr = np.asarray(conf_st.get("vol", [15.0, 15.0]), dtype=np.float64)
        vm_tr = np.asarray(conf_st.get("vm", [1.0, 1.0]), dtype=np.float64)
        q10a, q50a, q90a, sig5 = vol_stratified_conformal(
            resid_tr, vol_tr, vm_tr, np.asarray([pred5]), np.asarray([ev]),
            np.asarray([float(p4v["vol_mult"])]),
        )
        q10 = clip(float(q10a[0]), -3.5 * ev, 3.5 * ev)
        q90 = clip(float(q90a[0]), -3.5 * ev, 3.5 * ev)
        q50 = clip(float(q50a[0]), q10, q90)
        q10 = min(q10, q50); q90 = max(q90, q50)
        sig5 = max(MIN_SIGMA_BPS, (q90 - q10) / 2.5631)
        payload = {
            "model_family": BRAIN_B0_MODEL, "pod1_pred_bps": round(p1v["pred_bps"], 4),
            "pod1_sigma_bps": round(p1v["sigma_bps"], 4), "pod1_model": POD1_MODEL,
            "pod2_pred_bps": round(p2v["pred_bps"], 4), "pod2_sigma_bps": round(p2v["sigma_bps"], 4),
            "pod2_model": POD2_MODEL, "pod3_pred_bps": round(p3v["pred_bps"], 4),
            "pod3_sigma_bps": round(p3v["sigma_bps"], 4), "pod3_model": POD3_MODEL,
            "pod4_pred_bps": round(p4v["pred_bps"], 4), "pod4_sigma_bps": round(p4v["sigma_bps"], 4),
            "pod4_model": POD4_MODEL, "expected_vol_bps": round(ev, 4),
            "max_abs_bps": round(max_abs, 4),
            "weights_mae": [round(float(v), 5) for v in w],
            "weights_hit": [round(float(v), 5) for v in hw],
        }
        hp = make_horizon_prediction(
            desk_key=DESK_KEY, origin_epoch=T_int, spot_price=spot, horizon_min=h,
            model_name=BRAIN_B0_MODEL, pred_bps=pred5, sigma_bps=sig5,
            q10_bps=q10, q50_bps=q50, q90_bps=q90, payload=payload,
            regime_tag="B0_NUMERIC",
            confidence=confidence_from_q(p10=q10, p90=q90, pred=pred5),
        )
        b0_predictions[h] = hp
        b0_rows.append(hp.to_row(DESK_KEY))
        b0_numeric[str(h)] = {
            "pred_bps": hp.pred_return_bps, "q10_bps": hp.q10_bps,
            "q50_bps": hp.q50_bps, "q90_bps": hp.q90_bps,
            "sigma_bps": hp.sigma_bps, "max_abs_bps": max_abs,
        }


    # LLM desk head (gated; fail-open to deterministic B0)
    p2_names_list = list(f.get("pod2_names") or [])
    _p2_raw = f.get("pod2_vec")
    p2_vec_arr = np.asarray(_p2_raw if _p2_raw is not None else [], dtype=np.float64)
    def _p2_get(nm: str) -> float:
        if nm in p2_names_list:
            i_ = p2_names_list.index(nm)
            if i_ < len(p2_vec_arr):
                return round(float(p2_vec_arr[i_]), 3)
        return 0.0
    dossier = {
        "clock": {k: sanitize_json(v) for k, v in clock.items()},
        "pod_anchor": {
            str(h): {
                "pod1": round(pod1_vals[hi]["pred_bps"], 3),
                "pod1_sig": round(pod1_vals[hi]["sigma_bps"], 3),
                "pod2": round(pod2_vals[hi]["pred_bps"], 3),
                "pod2_sig": round(pod2_vals[hi]["sigma_bps"], 3),
                "pod3": round(pod3_vals[hi]["pred_bps"], 3),
                "pod3_sig": round(pod3_vals[hi]["sigma_bps"], 3),
                "pod4": round(pod4_vals[hi]["pred_bps"], 3),
                "pod4_sig": round(pod4_vals[hi]["sigma_bps"], 3),
            } for hi, h in enumerate(horizons)
        },
        "spread_tom_today_bps": _p2_get("spread_tom_today_bps"),
        "usdt_minus_tom_bps": _p2_get("usdt_minus_tom_bps"),
        "news_active": int(news_state.get("active_count", 0)),
        "ai_analyzed_news": int(news_state.get("ai_analyzed_news", 0)),
        "top_active_news": list(news_state.get("top_active_news") or []),
    }
    llm_call_kwargs: dict[str, Any] = {
        "use_llm": bool(use_llm),
        "runtime_conn": desk_conn,
        "runtime_db_path": runtime_db_path,
    }
    for opt_key in ("api_key", "env_path", "model_id", "daily_budget_usd", "http_call", "utc_date"):
        if opt_key in kwargs and kwargs[opt_key] is not None:
            llm_call_kwargs[opt_key] = kwargs[opt_key]
    llm_out = call_desk_head_llm(DESK_KEY, T_int, b0_numeric, dossier, **llm_call_kwargs)
    desk_rows = list(b0_rows)
    combo_preds: dict[int, HorizonPrediction] = {}
    if llm_out.get("used"):
        llm_preds = llm_out.get("predictions") or {}
        for hi, h in enumerate(horizons):
            lp = llm_preds.get(str(h))
            if not isinstance(lp, Mapping):
                continue
            lp_q10 = safe_float(lp.get("q10_bps"), 0.0)
            lp_q90 = safe_float(lp.get("q90_bps"), 0.0)
            lp_pred = safe_float(lp.get("pred_bps"), 0.0)
            hp2 = make_horizon_prediction(
                desk_key=DESK_KEY, origin_epoch=T_int, spot_price=spot, horizon_min=h,
                model_name=BRAIN_COMBO_B_MODEL, pred_bps=lp_pred,
                sigma_bps=safe_float(lp.get("sigma_bps"), MIN_SIGMA_BPS),
                q10_bps=lp_q10,
                q50_bps=safe_float(lp.get("q50_bps"), lp_pred),
                q90_bps=lp_q90,
                payload={
                    "model_family": BRAIN_COMBO_B_MODEL,
                    "llm_used": True, "llm_model": llm_out.get("model_id"),
                    "adj_bps": round(safe_float(lp.get("adj_bps")), 4),
                    "veto_neutral": bool(lp.get("veto_neutral", False)),
                    "clamp_activated": bool(llm_out.get("clamp_activated")),
                    "confidence_mult": safe_float(llm_out.get("confidence_mult"), 1.0),
                    "reason_fa": llm_out.get("reason_fa") or "",
                },
                regime_tag="DESK_HEAD_LIVE",
                confidence=confidence_from_q(p10=lp_q10, p90=lp_q90, pred=lp_pred),
            )
            combo_preds[h] = hp2
            desk_rows.append(hp2.to_row(DESK_KEY))

    ai_active = bool(llm_out.get("used")) and len(combo_preds) == len(horizons)
    active_preds = combo_preds if ai_active else b0_predictions
    active_tier = "DESK_HEAD_LIVE" if ai_active else "B0_NUMERIC"
    active_model_name = BRAIN_COMBO_B_MODEL if ai_active else BRAIN_B0_MODEL

    # Pod rows ready for db_store.upsert_desk_signal
    def _pod_rows(vals: list[dict[str, Any]], model_name: str) -> list[dict[str, Any]]:
        out_rows = []
        for hi, h in enumerate(horizons):
            v = vals[hi]
            hp = make_horizon_prediction(
                desk_key=DESK_KEY, origin_epoch=T_int, spot_price=spot, horizon_min=h,
                model_name=model_name, pred_bps=v["pred_bps"], sigma_bps=v["sigma_bps"],
                q10_bps=v["q10_bps"], q50_bps=v["q50_bps"], q90_bps=v["q90_bps"],
                payload=v.get("payload") or {}, regime_tag=v.get("regime_tag") or "",
                confidence=safe_float(v.get("confidence"), 0.0),
            )
            out_rows.append(hp.to_row(DESK_KEY))
        return out_rows

    pod_tables = {
        "pod1_tech_signals": _pod_rows(pod1_vals, POD1_MODEL),
        "pod2_pattern_signals": _pod_rows(pod2_vals, POD2_MODEL),
        "pod3_news_signals": _pod_rows(pod3_vals, POD3_MODEL),
        "pod4_time_signals": _pod_rows(pod4_vals, POD4_MODEL),
    }
    relay: dict[str, dict[str, Any]] = {}
    for h, hp in active_preds.items():
        relay[str(h)] = compact_relay_summary(
            desk_key=DESK_KEY, origin_epoch=T_int, split_tag=split, horizon_min=h,
            tier=active_tier, desk_model_name=active_model_name,
            expires_epoch=hp.expires_epoch, ttl_sec=hp.ttl_sec,
            pred_bps=hp.pred_return_bps, sigma_bps=hp.sigma_bps,
            direction=hp.direction, confidence=hp.confidence,
            q10_bps=hp.q10_bps, q50_bps=hp.q50_bps, q90_bps=hp.q90_bps,
            is_weekend_closed=0, news_active=int(news_state.get("active_count", 0)),
            macro_active=0,
        )
    result = DeskTickResult(
        desk_key=DESK_KEY, origin_epoch=T_int, split_tag=split, spot_price=spot,
        is_weekend_closed=0, pod_signals=pod_tables,
        desk_brain_signals=desk_rows, predictions=active_preds,
        relay_summary=relay,
        meta={
            "llm": {
                "used": bool(llm_out.get("used")),
                "tier": llm_out.get("tier"),
                "model_id": llm_out.get("model_id"),
                "error": llm_out.get("error"),
                "llm_calls": int(llm_out.get("llm_calls", 0)),
                "spend_usd_today": safe_float(llm_out.get("spend_usd_today")),
                "budget_exceeded": bool(llm_out.get("budget_exceeded")),
                "clamp_activated": bool(llm_out.get("clamp_activated")),
                "confidence_mult": safe_float(llm_out.get("confidence_mult"), 1.0),
                "reason_fa": str(llm_out.get("reason_fa") or ""),
            },
            "combo_b_rows": int(len(combo_preds)),
            "clock": {k: sanitize_json(v) for k, v in clock.items()},
            "news_active": int(news_state.get("active_count", 0)),
        },
    )
    return result.to_dict()


def confidence_from_q(*, p10: float, p90: float, pred: float) -> float:
    sig = max(MIN_SIGMA_BPS, (safe_float(p90) - safe_float(p10)) / 2.5631)
    return float(clip(1.0 - math.exp(-abs(safe_float(pred)) / sig), 0.0, 1.0))


def fit(**kwargs: Any) -> dict[str, Any]:
    return HeratDeskEngine().fit(**kwargs)


def predict_origin(
    T: int, bundle_state: Mapping[str, Any], live_data: Mapping[str, Any] | None,
    desk_conn: sqlite3.Connection | None = None, *, use_llm: bool = False, **kwargs: Any,
) -> dict[str, Any]:
    return HeratDeskEngine(bundle_state).predict_origin(
        T, bundle_state, live_data, desk_conn, use_llm=use_llm, **kwargs
    )

