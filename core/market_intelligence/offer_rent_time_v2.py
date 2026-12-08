"""Fast offer-by-offer coded-rent (``رانت``) + ``Asia/Tehran`` V2 research stack.

This module is the isolated **V2** replacement of the V1 offer-rent-time study
(:mod:`core.market_intelligence.offer_rent_time_models`).  It never touches the
live runtime, the live shadow bundles or any production database: it only reads
the frozen research exports (or pre-built in-memory synthetic objects) and writes
its own research artefacts.

Why V2 replaces V1
------------------
* V1's third arm was ``SmolLM2-135M + LoRA`` (~103 min on CPU and weaker once
  fused with TA) plus **un-shrunk** ``% 100k`` target-mean lookup tables that
  overfit whenever the market trended down.
* V1 aligned on noisy single-offer minute anchors rather than the clean 5m
  ``bubble_ta_finetune_v2`` bar grid.

V2 keeps **100% raw offer-by-offer & second-by-second causal resolution** (all
``quality_state != "REJECTED"`` rows, so ``is_conditional`` and every
``PHYSICAL`` / ``PAPER_SWIM`` / ``PAPER_REVERSE`` / ``TODAY`` form stays visible
as a coded signal), extracts **regime-invariant behavioural coded-rent features**
(streaks, duplicate bursts, same-second clusters, ``lot=1/2/3`` behaviour,
non-round price-ending shares plus a *frequency-only* pre-cutoff rare-ending
rate, conditional bursts, non-spot spreads/flows, inter-offer second gaps) plus
**Tehran calendar & heavily shrunk priors** (``prior_weight=100.0``,
``half_life_days=30.0``), and aligns cleanly to
:func:`core.market_intelligence.bubble_ta_finetune_v2.build_clean_tape_and_dataset`
(``ds_clean.bar_end_epoch``) and
:func:`core.market_intelligence.bubble_lab_calendar.label_trading_time_horizons`.

Causality contract
------------------
* ``cutoff_epoch = int(bar_epochs[-1]) - int(test_days) * 86_400``.
* Every learned artefact (rare-ending frequency thresholds, Tehran priors,
  snapshot scalers, LightGBM trees, neural weights, intraday/overnight
  shrinkage scalars, consensus blend weights and every comparison baseline) is
  fitted **strictly before ``cutoff_epoch``** on labels whose ``maturity_epoch``
  also landed before the cutoff.
* Every bar-level rolling window / streak / burst reads only raw offers with
  ``occurred_epoch <= bar_end_epoch[t]`` (``source_sequence`` breaks same-second
  ties, so a snapshot replay is deterministic).
"""

from __future__ import annotations

from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import time
from typing import Any, Callable, Mapping, Sequence

import numpy as np

from core.market_intelligence.bubble_lab_calendar import (
    BPS,
    TEHRAN_TZ,
    horizon_spec,
    label_trading_time_horizons,
    nonoverlapping_indices,
)
from core.market_intelligence.bubble_lab_models import _solve_shrunk_mae_weights
from core.market_intelligence.bubble_lab_patterns import (
    bar_event_aggregates,
    build_token_streams,
    iso_weeks,
)
from core.market_intelligence.bubble_lab_tape import (
    OTHER_SUBMARKET,
    SUBMARKET_CODES,
    LabBarDataset,
    load_offer_frame,
)
from core.market_intelligence.bubble_offer_seq_shadow import (
    _causal_cutoff_split,
    extract_causal_offer_windows,
    predict_offer_seq_model,
    train_offer_seq_model,
)
from core.market_intelligence.bubble_ta_finetune_v2 import (
    _train_and_predict_v1_arm,
    _train_and_predict_v2_arm,
    build_causal_oof_ta_signals,
    build_clean_tape_and_dataset,
    compute_causal_clock_prior,
    compute_stationary_bubble_features,
    fit_lightgbm_l1,
)
from core.market_intelligence.offer_rent_time_stream import (
    COND_VOCAB,
    DEFAULT_CUTOFF_DAYS,
    ENDING_VOCAB,
    GAP_VOCAB,
    PAD_COND_ID,
    PAD_ENDING_ID,
    PAD_GAP_ID,
    PAD_QTY_ID,
    PAD_SIDE_ID,
    PAD_SUBMARKET_ID,
    QTY_VOCAB,
    RENT_MODS,
    SEQ_ID_NAMES,
    SIDE_VOCAB,
    SUBMARKET_VOCAB,
    WEEKDAY_NAMES_FA,
    OfferRentStream,
    _gap_bucket,
    _prefix_sum,
    _streak,
    _window_sum,
    build_offer_state_features,
    horizon_key,
    horizon_labels,
    load_offer_stream,
    tehran_calendar_fields,
)
from core.market_intelligence.ta_lab_ai import (
    REGIME_ENSEMBLE,
    REGIME_NAMES,
    TA_RULE,
)
from core.market_intelligence.ta_lab_data import (
    ALL_ASSETS,
    DEFAULT_OHLCV_DB,
    TIMEFRAME_SECONDS,
    load_asset_bars,
)
from core.market_intelligence.ta_lab_shadow import (
    JOINT_HORIZON_PAIRS,
    assemble_asset_base,
    compute_complementary_joint_forecast,
    predict_from_frozen_entry,
    train_ta_shadow_bundle,
    with_horizon_analogs,
)

try:  # pragma: no cover - torch is optional at import time, required at runtime
    import torch
    import torch.nn as nn
    from torch.nn import functional as F

    _TORCH_AVAILABLE = True
except ImportError:  # pragma: no cover - defensive for non-lab interpreters
    torch = None  # type: ignore[assignment]
    nn = None  # type: ignore[assignment]
    F = None  # type: ignore[assignment]
    _TORCH_AVAILABLE = False

STUDY = "offer-rent-time-v2-10d"
SEQ_LEN = 64
SEQ_CONT_CHANNELS_V2 = 14
DEFAULT_HORIZONS: tuple[str, ...] = ("30m", "60m", "240m")
DEFAULT_PRICE_HORIZONS: tuple[str, ...] = ("60m", "240m")
RENT_TIME_MODELS: tuple[str, ...] = (
    "rent_time_ml_v2",
    "rent_time_neural_v2",
    "rent_time_consensus_v2",
)
#: Heavily shrunk causal Tehran priors (V2 trusts the prior far less than V1's
#: ``25.0`` so one trending week can never dominate the feature block).
PRIOR_WEIGHT = 100.0
HALF_LIFE_DAYS = 30.0
#: Recency half-life of the training sample weights.
RECENCY_HALF_LIFE_DAYS = 30.0
#: Purely frequency-based "rare price ending" definition (no target access).
RARE_ENDING_RATIO = 0.0015
RARE_ENDING_MIN_SUPPORT = 3
DEFAULT_EMBARGO_SECONDS = 86_400
RUNTIME_BUDGET_SECONDS = 360.0

NONSPOT_SUBMARKETS: tuple[tuple[str, int], ...] = (
    ("phys_tmr", int(SUBMARKET_CODES[("PHYSICAL", "TOMORROW")])),
    ("pn_tdy", int(SUBMARKET_CODES[("PAPER_NORMAL", "TODAY")])),
    ("swim_tmr", int(SUBMARKET_CODES[("PAPER_SWIM", "TOMORROW")])),
    ("rev_tmr", int(SUBMARKET_CODES[("PAPER_REVERSE", "TOMORROW")])),
    ("phys_tdy", int(SUBMARKET_CODES[("PHYSICAL", "TODAY")])),
)

#: Persian labels shared by the report, the JSON summary and the dashboard pills.
MODEL_LABELS_FA: dict[str, str] = {
    "actual": "واقعی / قیمت زنده",
    "rent_time_consensus_v2": "اجماع رانت‌وزمان V2",
    "rent_time_neural_v2": "فقط شبکه عصبی رانت‌وزمان V2",
    "rent_time_ml_v2": "فقط ML رانت‌وزمان V2",
    "blend_bubble_v2_rent_cons": "نصف حباب V2 + نصف رانت‌وزمان V2 (اجماع)",
    "blend_bubble_v2_rent_neural": "نصف حباب V2 + نصف رانت‌وزمان V2 (عصبی)",
    "bubble_v2": "حباب V2",
    "bubble_v1_live": "حباب V1 زنده",
    "offer_seq_hybrid": "توالی آفرها + بستر (Hybrid)",
    "offer_seq_pure": "توالی آفرها (Pure)",
    "stationary_lgbm": "LightGBM سکون حباب",
    "rent_consensus_ta": "اجماع رانت‌وزمان V2 + تکنیکال",
    "rent_neural_ta": "فقط شبکه عصبی رانت‌وزمان V2 + تکنیکال",
    "rent_ml_ta": "فقط ML رانت‌وزمان V2 + تکنیکال",
    "bubble_v2_ta": "حباب V2 + تکنیکال",
    "offer_seq_hybrid_ta": "توالی آفرها + بستر + تکنیکال",
    "bubble_v1_live_ta": "حباب V1 زنده + تکنیکال",
    "joint_v1": "Joint V1 (حباب + تکنیکال)",
    "joint_v2_meta": "Joint V2 Meta",
    "ta_only": "فقط تکنیکال (TA-Only)",
    "val_l1_oof_ta": "Val-L1 OOF TA",
    "blend_bubble_v2_rent_cons_ta": "نصف حباب V2 + نصف رانت‌وزمان V2 + تکنیکال",
    "blend_bubble_v2_rent_neural_ta": "نصف حباب V2 + نصف رانت‌وزمان عصبی + تکنیکال",
}
#: ``combined`` models fuse TA into the final price, ``single`` stay pure bubble.
MODEL_KINDS: dict[str, str] = {
    "actual": "actual",
    "rent_time_consensus_v2": "single",
    "rent_time_neural_v2": "single",
    "rent_time_ml_v2": "single",
    "blend_bubble_v2_rent_cons": "single",
    "blend_bubble_v2_rent_neural": "single",
    "bubble_v2": "single",
    "bubble_v1_live": "single",
    "offer_seq_hybrid": "single",
    "offer_seq_pure": "single",
    "stationary_lgbm": "single",
    "rent_consensus_ta": "combined",
    "rent_neural_ta": "combined",
    "rent_ml_ta": "combined",
    "bubble_v2_ta": "combined",
    "offer_seq_hybrid_ta": "combined",
    "bubble_v1_live_ta": "combined",
    "joint_v1": "combined",
    "joint_v2_meta": "combined",
    "ta_only": "combined",
    "val_l1_oof_ta": "combined",
    "blend_bubble_v2_rent_cons_ta": "combined",
    "blend_bubble_v2_rent_neural_ta": "combined",
}
#: Pure-bubble (single-mode) model order used by the bubble leaderboards.
BUBBLE_MODEL_ORDER: tuple[str, ...] = (
    "rent_time_consensus_v2",
    "rent_time_neural_v2",
    "rent_time_ml_v2",
    "blend_bubble_v2_rent_cons",
    "blend_bubble_v2_rent_neural",
    "bubble_v2",
    "bubble_v1_live",
    "offer_seq_hybrid",
    "offer_seq_pure",
    "stationary_lgbm",
)
#: Final-price model order used by the price leaderboards (combined + single).
PRICE_MODEL_ORDER: tuple[str, ...] = (
    "rent_consensus_ta",
    "rent_neural_ta",
    "rent_ml_ta",
    "blend_bubble_v2_rent_cons_ta",
    "blend_bubble_v2_rent_neural_ta",
    "bubble_v2_ta",
    "offer_seq_hybrid_ta",
    "bubble_v1_live_ta",
    "joint_v1",
    "joint_v2_meta",
    "val_l1_oof_ta",
    "ta_only",
    "rent_time_consensus_v2",
    "rent_time_neural_v2",
    "rent_time_ml_v2",
    "blend_bubble_v2_rent_cons",
    "blend_bubble_v2_rent_neural",
    "bubble_v2",
    "bubble_v1_live",
    "offer_seq_hybrid",
    "offer_seq_pure",
    "stationary_lgbm",
)


def _as_float(values: Any) -> np.ndarray:
    return np.asarray(values, dtype=np.float64).reshape(-1)


def _matrix(values: Any) -> np.ndarray:
    """2-D float view of a ``(rows, horizons)`` prediction block."""

    array = np.asarray(values, dtype=np.float64)
    if array.ndim == 1:
        return array.reshape(array.shape[0], 1)
    return array


def _safe_div(numerator: np.ndarray, denominator: np.ndarray) -> np.ndarray:
    num = np.asarray(numerator, dtype=np.float64)
    den = np.asarray(denominator, dtype=np.float64)
    return np.divide(num, den, out=np.zeros_like(num), where=den != 0.0)


def _window_max(
    offer_times: np.ndarray,
    values: np.ndarray,
    query_times: np.ndarray,
    window_seconds: float,
) -> np.ndarray:
    """Max of an offer-level series over ``(q - window, q]`` (monotone deque).

    ``query_times`` is ascending (the bar grid), so a single forward sweep serves
    every bar in ``O(offers + bars)``.
    """

    times = np.asarray(offer_times, dtype=np.float64)
    vals = np.nan_to_num(np.asarray(values, dtype=np.float64), nan=-np.inf)
    query = np.asarray(query_times, dtype=np.float64)
    out = np.zeros(query.size, dtype=np.float64)
    if times.size == 0 or query.size == 0:
        return out
    lo = np.searchsorted(times, query - float(window_seconds), side="right")
    hi = np.searchsorted(times, query, side="right")
    dq: deque[int] = deque()
    head = 0
    for k in range(int(query.size)):
        lower, upper = int(lo[k]), int(hi[k])
        if upper <= lower:
            continue
        while head < upper:
            while dq and vals[dq[-1]] <= vals[head]:
                dq.pop()
            dq.append(head)
            head += 1
        while dq and dq[0] < lower:
            dq.popleft()
        if dq:
            out[k] = vals[dq[0]]
    return np.where(np.isfinite(out), out, 0.0)


def _last_offer_values(
    offer_times: np.ndarray, values: np.ndarray, query_times: np.ndarray
) -> np.ndarray:
    """Value of the freshest offer at or before every query (``0.0`` if none)."""

    times = np.asarray(offer_times, dtype=np.float64)
    query = np.asarray(query_times, dtype=np.float64)
    if times.size == 0:
        return np.zeros(query.size, dtype=np.float64)
    vals = np.nan_to_num(np.asarray(values, dtype=np.float64), nan=0.0)
    idx = np.searchsorted(times, query, side="right") - 1
    valid = idx >= 0
    safe = np.clip(idx, 0, times.size - 1)
    return np.where(valid, vals[safe], 0.0)


def _spot_price_per_offer(stream: OfferRentStream) -> np.ndarray:
    """Causal clean-spot Toman price known at every single offer."""

    spot = stream.spot_mask
    spot_times = np.asarray(stream.occurred_epoch[spot], dtype=np.float64)
    spot_price = np.asarray(stream.clean_price_toman[spot], dtype=np.float64)
    out = np.full(len(stream), np.nan, dtype=np.float64)
    if spot_times.size == 0:
        return out
    idx = np.searchsorted(spot_times, np.asarray(stream.occurred_epoch), side="right") - 1
    valid = idx >= 0
    safe = np.clip(idx, 0, spot_times.size - 1)
    out[valid] = spot_price[safe][valid]
    return out


def fit_rare_ending_threshold(
    stream: OfferRentStream, *, fit_epoch: float
) -> dict[str, Any]:
    """Frequency-only "rare price ending" rule fitted before ``fit_epoch``.

    Only the **occurrence counts** of ``price % 1_000`` on offers strictly older
    than ``fit_epoch`` are used; no forward label, bubble or target is read, so
    the rule cannot leak.
    """

    endings = np.asarray(stream.rent_mods["1k"], dtype=np.int64)
    times = np.asarray(stream.occurred_epoch, dtype=np.float64)
    price = np.asarray(stream.clean_price_toman, dtype=np.float64)
    finite = np.isfinite(price) & (price > 0.0) & (endings >= 0)
    pre = finite & (times < float(fit_epoch))
    n_pre = int(np.count_nonzero(pre))
    if n_pre <= 0:
        return {
            "threshold": int(RARE_ENDING_MIN_SUPPORT),
            "rare_values": np.empty(0, dtype=np.int64),
            "n_pre_offers": 0,
            "rare_share_pre": 0.0,
            "fit_epoch": int(fit_epoch),
        }
    counts = np.bincount(endings[pre], minlength=1_000)
    threshold = max(
        int(RARE_ENDING_MIN_SUPPORT), int(math.ceil(RARE_ENDING_RATIO * float(n_pre)))
    )
    rare_values = np.flatnonzero(counts <= threshold).astype(np.int64)
    mask = np.isin(endings, rare_values) & pre
    return {
        "threshold": int(threshold),
        "rare_values": rare_values,
        "n_pre_offers": n_pre,
        "rare_share_pre": float(np.count_nonzero(mask) / max(n_pre, 1)),
        "fit_epoch": int(fit_epoch),
    }


# ---------------------------------------------------------------------------
# Behavioural coded-rent snapshot (bar-aligned, strictly causal)
# ---------------------------------------------------------------------------


def build_offer_bar_features(
    stream: OfferRentStream,
    bar_end_epoch: np.ndarray,
    *,
    rare_ending: Mapping[str, Any] | None = None,
    stationary: Mapping[str, np.ndarray] | None = None,
) -> dict[str, np.ndarray]:
    """Bar-aligned behavioural coded-rent snapshot over the raw offer stream.

    Every value at ``bar_end_epoch[t]`` is computed from offers with
    ``occurred_epoch <= bar_end_epoch[t]`` only (``source_sequence`` tie-break is
    already baked into the stream order), so mutating any later offer can never
    change an earlier row.
    """

    if not stream.features:
        stream.features = build_offer_state_features(stream)
    times = np.asarray(stream.occurred_epoch, dtype=np.float64)
    query = np.asarray(bar_end_epoch, dtype=np.float64)
    n_offers = int(times.size)
    price = np.asarray(stream.clean_price_toman, dtype=np.float64)
    finite_price = np.isfinite(price) & (price > 0.0)
    side = np.asarray(stream.side_sign, dtype=np.int64)
    qty = np.nan_to_num(np.asarray(stream.quantity, dtype=np.float64), nan=0.0)
    lot = np.rint(qty).astype(np.int64)
    submarket = np.asarray(stream.submarket_code, dtype=np.int64)
    cond = np.asarray(stream.is_conditional, dtype=bool)

    feats: dict[str, np.ndarray] = {}
    if n_offers == 0 or query.size == 0:
        return feats

    # --- inter-offer gaps, same-second clusters and streaks -----------------
    feats["dt_prev_s"] = _last_offer_values(
        times, stream.features["dt_prev_s"], query
    ).astype(np.float32)
    feats["same_sec_cluster_size"] = _last_offer_values(
        times, stream.features["same_sec_cluster_size"], query
    ).astype(np.float32)

    # --- signed side flips inside the window --------------------------------
    flip = np.zeros(n_offers, dtype=np.float64)
    if n_offers > 1:
        both = (side[1:] != 0) & (side[:-1] != 0)
        flip[1:] = (both & (side[1:] != side[:-1])).astype(np.float64)
    flip_prefix = _prefix_sum(flip)
    total_prefix = _prefix_sum(np.ones(n_offers, dtype=np.float64))

    counts: dict[int, np.ndarray] = {}
    for window in (10, 15, 60, 300, 900):
        counts[window] = _window_sum(times, total_prefix, query, float(window))
    for window in (60, 300):
        flips = _window_sum(times, flip_prefix, query, float(window))
        feats[f"side_flip_rate_{window}s"] = _safe_div(
            flips, np.maximum(counts[window] - 1.0, 1.0)
        ).astype(np.float32)

    # --- consecutive identical-offer streaks: last & trailing max -----------
    for name in (
        "same_side_streak",
        "same_qty_streak",
        "same_price_streak",
        "same_ending_streak",
        "same_submarket_streak",
    ):
        values = np.asarray(stream.features[name], dtype=np.float64)
        feats[f"{name}_last"] = _last_offer_values(times, values, query).astype(
            np.float32
        )
        for window in (60, 300):
            feats[f"{name}_max_{window}s"] = _window_max(
                times, values, query, float(window)
            ).astype(np.float32)

    # --- duplicate bursts (freshest offer fingerprint) ----------------------
    for window in (1, 5, 15, 60, 300):
        feats[f"dup_{window}s"] = _last_offer_values(
            times, stream.features[f"dup_{window}s"], query
        ).astype(np.float32)

    # --- offer velocity -----------------------------------------------------
    for window in (10, 60, 300):
        feats[f"velocity_{window}s"] = counts[window].astype(np.float32)

    # --- order-flow imbalance by count and by quantity ----------------------
    side_prefix = _prefix_sum(side.astype(np.float64))
    side_qty_prefix = _prefix_sum(side.astype(np.float64) * qty)
    for window in (15, 60, 300, 900):
        signed = _window_sum(times, side_prefix, query, float(window))
        signed_qty = _window_sum(times, side_qty_prefix, query, float(window))
        denom = np.maximum(counts[window], 1.0)
        feats[f"ofi_count_{window}s"] = _safe_div(signed, denom).astype(np.float32)
        feats[f"ofi_qty_{window}s"] = _safe_div(signed_qty, denom).astype(np.float32)

    # --- lot-size coded structure ------------------------------------------
    lot_masks = {
        "lot1": (lot == 1) & (qty > 0.0),
        "lot2": (lot == 2) & (qty > 0.0),
        "lot3": (lot == 3) & (qty > 0.0),
        "lot_gt3": (lot > 3) & (qty > 0.0),
    }
    for window in (60, 300):
        denom = np.maximum(counts[window], 1.0)
        for label, mask in lot_masks.items():
            if label == "lot_gt3":
                continue
            sums = _window_sum(
                times, _prefix_sum(mask.astype(np.float64)), query, float(window)
            )
            feats[f"share_{label}_{window}s"] = _safe_div(sums, denom).astype(
                np.float32
            )
        lot3_signed = _window_sum(
            times,
            _prefix_sum(side.astype(np.float64) * lot_masks["lot3"].astype(np.float64)),
            query,
            float(window),
        )
        feats[f"ofi_lot3_{window}s"] = _safe_div(lot3_signed, denom).astype(np.float32)
    for label in ("lot1", "lot2", "lot3", "lot_gt3"):
        feats[f"last_{label}"] = _last_offer_values(
            times, lot_masks[label].astype(np.float64), query
        ).astype(np.float32)
    lot3_streak = _streak(lot_masks["lot3"].astype(np.int64))
    feats["consec_lot3_max_300s"] = _window_max(
        times, lot3_streak, query, 300.0
    ).astype(np.float32)

    # --- behavioural price-ending (coded-rent) rates ------------------------
    for name in ("100k", "50k", "10k", "5k"):
        mods = np.asarray(stream.rent_mods[name], dtype=np.int64)
        nonround = (finite_price & (mods > 0)).astype(np.float64)
        prefix = _prefix_sum(nonround)
        for window in (60, 300):
            sums = _window_sum(times, prefix, query, float(window))
            feats[f"share_nonround_{name}_{window}s"] = _safe_div(
                sums, np.maximum(counts[window], 1.0)
            ).astype(np.float32)

    # --- frequency-only pre-cutoff rare ending rate ------------------------
    rare_values = (
        np.asarray(rare_ending.get("rare_values", np.empty(0)), dtype=np.int64)
        if rare_ending
        else np.empty(0, dtype=np.int64)
    )
    endings_1k = np.asarray(stream.rent_mods["1k"], dtype=np.int64)
    rare_mask = (
        np.isin(endings_1k, rare_values) & finite_price
        if rare_values.size
        else np.zeros(n_offers, dtype=bool)
    ).astype(np.float64)
    rare_prefix = _prefix_sum(rare_mask)
    for window in (60, 300):
        sums = _window_sum(times, rare_prefix, query, float(window))
        feats[f"rare_ending_freq_{window}s"] = _safe_div(
            sums, np.maximum(counts[window], 1.0)
        ).astype(np.float32)

    # --- conditional (is_conditional) bursts -------------------------------
    cond_mask = cond.astype(np.float64)
    cond_prefix = _prefix_sum(cond_mask)
    cond_side_prefix = _prefix_sum(side.astype(np.float64) * cond_mask)
    for window in (60, 300, 900):
        denom = np.maximum(counts[window], 1.0)
        cond_counts = _window_sum(times, cond_prefix, query, float(window))
        feats[f"cond_count_{window}s"] = cond_counts.astype(np.float32)
        feats[f"cond_share_{window}s"] = _safe_div(cond_counts, denom).astype(np.float32)
        if window in (60, 300):
            signed = _window_sum(times, cond_side_prefix, query, float(window))
            feats[f"cond_ofi_{window}s"] = _safe_div(signed, denom).astype(np.float32)

    # --- log-price spread against the causally known clean spot ------------
    spot_price = _spot_price_per_offer(stream)
    both = finite_price & np.isfinite(spot_price) & (spot_price > 0.0)
    spread = np.zeros(n_offers, dtype=np.float64)
    spread[both] = np.clip(BPS * np.log(price[both] / spot_price[both]), -3_000.0, 3_000.0)
    cond_spread = np.where(cond & both, spread, 0.0)
    cond_spread_prefix = _prefix_sum(cond_spread)
    for window in (60, 300, 900):
        sums = _window_sum(times, cond_spread_prefix, query, float(window))
        feats[f"cond_spread_vs_spot_bps_{window}s"] = _safe_div(
            sums, np.maximum(counts[window], 1.0)
        ).astype(np.float32)

    for label, code in NONSPOT_SUBMARKETS:
        in_book = ((submarket == code) & both).astype(np.float64)
        book_prefix = _prefix_sum(in_book)
        spread_prefix = _prefix_sum(np.where(in_book > 0.0, spread, 0.0))
        for window in (300, 900):
            sums = _window_sum(times, book_prefix, query, float(window))
            feats[f"share_{label}_{window}s"] = _safe_div(
                sums, np.maximum(counts[window], 1.0)
            ).astype(np.float32)
        sums = _window_sum(times, spread_prefix, query, 300.0)
        counts_book = _window_sum(times, book_prefix, query, 300.0)
        feats[f"spread_{label}_vs_spot_bps"] = _safe_div(
            sums, np.maximum(counts_book, 1.0)
        ).astype(np.float32)

    feats["bubble_vs_spot_bps"] = _last_offer_values(
        times, stream.features["bubble_vs_spot_bps"], query
    ).astype(np.float32)

    # --- stationary bubble stretch from the clean 5m bar dataset -----------
    if stationary:
        for name, values in stationary.items():
            arr = np.nan_to_num(np.asarray(values, dtype=np.float64), nan=0.0)
            if arr.size == query.size:
                feats[name] = arr.astype(np.float32)
    return feats


# ---------------------------------------------------------------------------
# Asia/Tehran calendar block + heavily shrunk causal priors
# ---------------------------------------------------------------------------

TEHRAN_FEATURE_NAMES_V2: tuple[str, ...] = (
    "tehran_hour",
    "tehran_minute",
    "tehran_sec_of_day",
    "hour_sin",
    "hour_cos",
    "weekday_sin",
    "weekday_cos",
    "tehran_weekday",
    "jalali_day",
    "jalali_month",
    "month_phase_early",
    "month_phase_mid",
    "month_phase_late",
    "tehran_session_progress",
    "tehran_minutes_to_close",
    "crosses_overnight",
    "tehran_hour_prior_bps",
    "tehran_weekday_prior_bps",
    "tehran_jalali_day_prior_bps",
)


def compute_shrunk_calendar_prior(
    bar_epochs: np.ndarray,
    target_bps: np.ndarray,
    maturity_epochs: np.ndarray,
    keys: np.ndarray,
    *,
    key_size: int,
    prior_weight: float = PRIOR_WEIGHT,
    half_life_days: float = HALF_LIFE_DAYS,
) -> np.ndarray:
    """Exponentially decayed causal prior per calendar key.

    Identical semantics to
    :func:`core.market_intelligence.bubble_ta_finetune_v2.compute_causal_clock_prior`
    (only labels whose ``maturity_epoch <= bar_epoch`` enter the running sums and
    the support mass is shrunk by ``prior_weight``) but keyed on any integer
    calendar family instead of only the hour of day.
    """

    epochs = np.asarray(bar_epochs, dtype=np.int64)
    y = np.asarray(target_bps, dtype=np.float64)
    mature = np.asarray(maturity_epochs, dtype=np.int64)
    kl = np.asarray(keys, dtype=np.int64)
    n = int(epochs.size)
    out = np.zeros(n, dtype=np.float64)
    size = int(key_size)
    if n == 0 or size <= 0:
        return out
    order = np.argsort(mature, kind="mergesort")
    ptr = 0
    sw = np.zeros(size, dtype=np.float64)
    swx = np.zeros(size, dtype=np.float64)
    last_t = np.full(size, -1.0, dtype=np.float64)
    lam = math.log(2.0) / (max(float(half_life_days), 1e-6) * 86_400.0)
    pw = max(float(prior_weight), 1e-6)
    for i in range(n):
        now = float(epochs[i])
        while ptr < n:
            j = int(order[ptr])
            mep = float(mature[j])
            if mep > now:
                break
            ptr += 1
            if mep <= 0.0 or not np.isfinite(y[j]):
                continue
            slot = int(kl[j])
            if slot < 0 or slot >= size:
                continue
            if last_t[slot] >= 0.0:
                dec = math.exp(-lam * max(0.0, mep - last_t[slot]))
                sw[slot] *= dec
                swx[slot] *= dec
            sw[slot] += 1.0
            swx[slot] += float(y[j])
            last_t[slot] = mep
        slot_i = int(kl[i])
        if slot_i < 0 or slot_i >= size:
            continue
        if last_t[slot_i] >= 0.0 and sw[slot_i] > 0.0:
            dec = math.exp(-lam * max(0.0, now - last_t[slot_i]))
            w_eff = sw[slot_i] * dec
            out[i] = (swx[slot_i] * dec) / (w_eff + pw)
    return out


def build_tehran_calendar_block(
    bar_end_epoch: np.ndarray,
    priors: Mapping[str, np.ndarray] | None = None,
    *,
    horizon_minutes: int = 30,
) -> dict[str, np.ndarray]:
    """``Asia/Tehran`` clock / Jalali calendar columns for every bar."""

    epochs = np.asarray(bar_end_epoch, dtype=np.int64)
    calendar = tehran_calendar_fields(epochs)
    minute_of_day = np.asarray(calendar["tehran_minute_of_day"], dtype=np.float64)
    minutes_to_close = np.asarray(calendar["minutes_to_close"], dtype=np.float64)
    block: dict[str, np.ndarray] = {
        "tehran_hour": np.asarray(calendar["tehran_hour"], dtype=np.float64),
        "tehran_minute": np.asarray(calendar["tehran_minute"], dtype=np.float64),
        "tehran_sec_of_day": np.asarray(calendar["tehran_sec_of_day"], dtype=np.float64),
        "hour_sin": np.sin(2.0 * math.pi * minute_of_day / 1_440.0),
        "hour_cos": np.cos(2.0 * math.pi * minute_of_day / 1_440.0),
        "weekday_sin": np.asarray(calendar["weekday_sin"], dtype=np.float64),
        "weekday_cos": np.asarray(calendar["weekday_cos"], dtype=np.float64),
        "tehran_weekday": np.asarray(calendar["tehran_weekday"], dtype=np.float64),
        "jalali_day": np.asarray(calendar["jalali_day"], dtype=np.float64),
        "jalali_month": np.asarray(calendar["jalali_month"], dtype=np.float64),
        "month_phase_early": np.asarray(calendar["month_phase_early"], dtype=np.float64),
        "month_phase_mid": np.asarray(calendar["month_phase_mid"], dtype=np.float64),
        "month_phase_late": np.asarray(calendar["month_phase_late"], dtype=np.float64),
        "tehran_session_progress": np.asarray(
            calendar["session_progress"], dtype=np.float64
        ),
        "tehran_minutes_to_close": minutes_to_close,
        "crosses_overnight": (minutes_to_close < float(horizon_minutes)).astype(
            np.float64
        ),
    }
    zeros = np.zeros(epochs.size, dtype=np.float64)
    block["tehran_hour_prior_bps"] = np.nan_to_num(
        _as_float(priors.get("hour", zeros)) if priors else zeros, nan=0.0
    )
    block["tehran_weekday_prior_bps"] = np.nan_to_num(
        _as_float(priors.get("weekday", zeros)) if priors else zeros, nan=0.0
    )
    block["tehran_jalali_day_prior_bps"] = np.nan_to_num(
        _as_float(priors.get("jalali_day", zeros)) if priors else zeros, nan=0.0
    )
    return block


def compute_tehran_priors(
    bar_end_epoch: np.ndarray,
    target_bps: np.ndarray,
    maturity_epochs: np.ndarray,
    *,
    cutoff_epoch: int,
    prior_weight: float = PRIOR_WEIGHT,
    half_life_days: float = HALF_LIFE_DAYS,
) -> dict[str, np.ndarray]:
    """Heavily shrunk causal hour / weekday / Jalali-day priors.

    The hour family reuses
    :func:`core.market_intelligence.bubble_ta_finetune_v2.compute_causal_clock_prior`
    verbatim; the weekday and Jalali-day families use the same decay kinematics.
    Only labels matured before the frozen cutoff can contribute.
    """

    epochs = np.asarray(bar_end_epoch, dtype=np.int64)
    y = np.asarray(target_bps, dtype=np.float64)
    mature = np.asarray(maturity_epochs, dtype=np.int64)
    finite = np.isfinite(y)
    masked = np.where(finite, y, 0.0)
    valid_maturity = np.where((mature > 0), mature, np.iinfo(np.int64).max)
    safe_maturity = np.where(valid_maturity <= int(cutoff_epoch), valid_maturity, np.iinfo(np.int64).max)
    calendar = tehran_calendar_fields(epochs)
    hour = compute_causal_clock_prior(
        epochs,
        masked,
        safe_maturity,
        half_life_days=float(half_life_days),
        prior_weight=float(prior_weight),
    )
    weekday = compute_shrunk_calendar_prior(
        epochs,
        masked,
        safe_maturity,
        np.asarray(calendar["tehran_weekday"], dtype=np.int64),
        key_size=7,
        prior_weight=prior_weight,
        half_life_days=half_life_days,
    )
    jalali_day = compute_shrunk_calendar_prior(
        epochs,
        masked,
        safe_maturity,
        np.asarray(calendar["jalali_day"], dtype=np.int64),
        key_size=32,
        prior_weight=prior_weight,
        half_life_days=half_life_days,
    )
    return {"hour": hour, "weekday": weekday, "jalali_day": jalali_day}


# ---------------------------------------------------------------------------
# Causal offer-sequence tensor (L = 64 raw offers per bar)
# ---------------------------------------------------------------------------

SEQUENCE_CHANNEL_NAMES_V2: tuple[str, ...] = (
    "log1p_dt_prev_s",
    "log1p_age_s",
    "side",
    "log1p_qty",
    "submarket_scaled",
    "conditional",
    "spot",
    "bubble_vs_spot_scaled",
    "rel_price_scaled",
    "is_nonround_100k",
    "is_nonround_10k",
    "log1p_dup_5s",
    "log1p_same_qty_streak",
    "log1p_same_sec_cluster",
)

_PAD_IDS: dict[str, int] = {
    "submarket": PAD_SUBMARKET_ID,
    "side": PAD_SIDE_ID,
    "quantity": PAD_QTY_ID,
    "conditional": PAD_COND_ID,
    "coded_ending": PAD_ENDING_ID,
    "time_gap": PAD_GAP_ID,
}


def stream_pad_id(name: str) -> int:
    """Padding id of one categorical offer vocabulary."""

    return _PAD_IDS[name]


def _per_offer_sequence_fields(stream: OfferRentStream) -> dict[str, Any]:
    """Stationary per-offer channels + categorical ids (causal, offer order)."""

    if not stream.features:
        stream.features = build_offer_state_features(stream)
    price = np.asarray(stream.clean_price_toman, dtype=np.float64)
    finite_price = np.isfinite(price) & (price > 0.0)
    qty = np.nan_to_num(np.asarray(stream.quantity, dtype=np.float64), nan=0.0)
    side = np.asarray(stream.side_sign, dtype=np.int64)
    submarket = np.asarray(stream.submarket_code, dtype=np.int64)
    cond = np.asarray(stream.is_conditional, dtype=bool)
    spot = np.asarray(stream.spot_mask, dtype=bool)
    spot_price = _spot_price_per_offer(stream)
    both = finite_price & np.isfinite(spot_price) & (spot_price > 0.0)
    rel = np.zeros(price.size, dtype=np.float64)
    rel[both] = np.clip(BPS * np.log(price[both] / spot_price[both]), -3_000.0, 3_000.0)

    mod_100k = np.asarray(stream.rent_mods["100k"], dtype=np.int64)
    mod_10k = np.asarray(stream.rent_mods["10k"], dtype=np.int64)
    lot = np.rint(qty).astype(np.int64)
    dt_prev = np.nan_to_num(
        np.asarray(stream.features["dt_prev_s"], dtype=np.float64), nan=0.0
    )

    gap_ids = np.clip(_gap_bucket(dt_prev), 0, GAP_VOCAB - 1).astype(np.int64)
    ending_ids = np.where(
        mod_10k >= 0, np.clip(mod_10k // 1_000, 0, 9), PAD_ENDING_ID
    ).astype(np.int64)
    side_ids = np.where(side > 0, 2, np.where(side < 0, 1, PAD_SIDE_ID)).astype(np.int64)
    qty_ids = np.select(
        [lot == 1, lot == 2, lot == 3], [1, 2, 3], default=QTY_VOCAB - 1
    ).astype(np.int64)
    cond_ids = np.where(cond, 2, 1).astype(np.int64)
    sub_ids = np.where(
        submarket >= 0, np.clip(submarket, 0, PAD_SUBMARKET_ID - 1), PAD_SUBMARKET_ID
    ).astype(np.int64)

    return {
        "dt_prev": np.clip(dt_prev, 0.0, 3_600.0),
        "side": side.astype(np.float64),
        "qty": np.clip(qty, 0.0, 500.0),
        "submarket_scaled": np.where(submarket >= 0, submarket, 0) / 6.0,
        "conditional": cond.astype(np.float64),
        "spot": spot.astype(np.float64),
        "bubble_vs_spot": np.clip(
            np.asarray(stream.features["bubble_vs_spot_bps"], dtype=np.float64),
            -2_000.0,
            2_000.0,
        )
        / 50.0,
        "rel_price": rel / 50.0,
        "is_nonround_100k": (finite_price & (mod_100k > 0)).astype(np.float64),
        "is_nonround_10k": (finite_price & (mod_10k > 0)).astype(np.float64),
        "dup_5s": np.clip(
            np.asarray(stream.features["dup_5s"], dtype=np.float64), 0.0, 500.0
        ),
        "same_qty_streak": np.asarray(stream.features["same_qty_streak"], np.float64),
        "same_sec_cluster": np.asarray(
            stream.features["same_sec_cluster_size"], np.float64
        ),
        "ids": {
            "submarket": sub_ids,
            "side": side_ids,
            "quantity": qty_ids,
            "conditional": cond_ids,
            "coded_ending": ending_ids,
            "time_gap": gap_ids,
        },
    }


def build_causal_offer_sequence_tensor(
    stream: OfferRentStream,
    bar_end_epoch: np.ndarray,
    *,
    seq_len: int = SEQ_LEN,
) -> dict[str, Any]:
    """Right-aligned strictly causal raw-offer windows for every bar.

    Slot ``seq_len - 1`` always holds the freshest offer whose
    ``occurred_epoch <= bar_end_epoch[t]``; the leading slots stay padding
    (``valid=False``, zero continuous channels and the padding id of every
    categorical vocabulary).
    """

    epochs = np.asarray(bar_end_epoch, dtype=np.float64)
    length = max(int(seq_len), 1)
    n = int(epochs.size)
    cont = np.zeros((n, length, SEQ_CONT_CHANNELS_V2), dtype=np.float32)
    ids = {
        name: np.full((n, length), int(_PAD_IDS[name]), dtype=np.int64)
        for name in SEQ_ID_NAMES
    }
    valid = np.zeros((n, length), dtype=bool)
    times = np.asarray(stream.occurred_epoch, dtype=np.float64)
    out: dict[str, Any] = {
        "cont": cont,
        "ids": ids,
        "valid": valid,
        "bar_end_epoch": np.asarray(bar_end_epoch, dtype=np.int64),
    }
    if n == 0 or times.size == 0:
        return out

    fields = _per_offer_sequence_fields(stream)
    stop = np.searchsorted(times, epochs, side="right")
    channels = (
        "side",
        "qty",
        "submarket_scaled",
        "conditional",
        "spot",
        "bubble_vs_spot",
        "rel_price",
        "is_nonround_100k",
        "is_nonround_10k",
        "dup_5s",
        "same_qty_streak",
        "same_sec_cluster",
    )
    for i in range(n):
        b = int(stop[i])
        if b <= 0:
            continue
        a = max(0, b - length)
        m = b - a
        offset = length - m
        sl = slice(a, b)
        block = np.empty((m, SEQ_CONT_CHANNELS_V2), dtype=np.float64)
        block[:, 0] = np.log1p(fields["dt_prev"][sl])
        block[:, 1] = np.log1p(np.clip(float(epochs[i]) - times[sl], 0.0, 14_400.0))
        for column, name in enumerate(channels, start=2):
            block[:, column] = fields[name][sl]
        cont[i, offset:, :] = np.nan_to_num(
            block, nan=0.0, posinf=0.0, neginf=0.0
        ).astype(np.float32)
        for name in SEQ_ID_NAMES:
            ids[name][i, offset:] = fields["ids"][name][sl]
        valid[i, offset:] = True
    return out


# ---------------------------------------------------------------------------
# Dataset assembly
# ---------------------------------------------------------------------------

STATIONARY_BUBBLE_FEATURES: tuple[str, ...] = (
    "bubble_vs_recent_center_bps",
    "bubble_ret_15m_bps",
    "bubble_ret_60m_bps",
    "bubble_ret_240m_bps",
    "bubble_z_48",
    "bubble_z_288",
)


@dataclass
class RentTimeV2Dataset:
    """Causal 5m decision dataset of coded-rent + Tehran-time V2 features."""

    bar_end_epoch: np.ndarray
    X: np.ndarray
    feature_names: tuple[str, ...]
    calendar: dict[str, np.ndarray]
    priors: dict[str, np.ndarray]
    sequences: dict[str, Any]
    labels: dict[str, Any]
    horizons: tuple[str, ...]
    horizon_minutes: dict[str, int]
    ds_clean: Any
    stream: OfferRentStream
    cutoff_epoch: int
    rare_ending: dict[str, Any]
    step_seconds: int = 300
    meta: dict[str, Any] = field(default_factory=dict)

    def __len__(self) -> int:
        return int(self.bar_end_epoch.size)

    @property
    def n_bars(self) -> int:
        return int(self.bar_end_epoch.size)

    @property
    def n_features(self) -> int:
        return int(self.X.shape[1])

    @property
    def targets(self) -> dict[str, np.ndarray]:
        return {
            key: np.asarray(self.labels[key].target_change_bps, dtype=np.float64)
            for key in self.horizons
        }

    @property
    def maturity(self) -> dict[str, np.ndarray]:
        return {
            key: np.asarray(self.labels[key].maturity_epoch, dtype=np.int64)
            for key in self.horizons
        }

    @property
    def crosses_overnight(self) -> np.ndarray:
        """Deterministic calendar fact for the shortest horizon (causal)."""

        key = self.horizons[0]
        return np.asarray(self.labels[key].crosses_overnight, dtype=bool)

    def matured_mask(self, key: str, cutoff_epoch: int) -> np.ndarray:
        """Rows whose ``key`` label matured before ``cutoff_epoch``."""

        mature = np.asarray(self.labels[key].maturity_epoch, dtype=np.int64)
        target = np.asarray(self.labels[key].target_change_bps, dtype=np.float64)
        return (mature > 0) & (mature <= int(cutoff_epoch)) & np.isfinite(target)

    def train_mask(
        self, cutoff_epoch: int, embargo_seconds: int = DEFAULT_EMBARGO_SECONDS
    ) -> np.ndarray:
        """Pre-cutoff (and pre-embargo) rows with an already matured label."""

        epochs = np.asarray(self.bar_end_epoch, dtype=np.int64)
        mask = epochs < (int(cutoff_epoch) - int(embargo_seconds))
        for key in self.horizons:
            mask &= self.matured_mask(key, cutoff_epoch)
        return mask

    def eval_mask(self, cutoff_epoch: int) -> np.ndarray:
        epochs = np.asarray(self.bar_end_epoch, dtype=np.int64)
        return epochs > int(cutoff_epoch)


def _resolve_dataset_inputs(
    offers_parquet: str | Path | None,
    quotes_parquet: str | Path | None,
    stream: OfferRentStream | None,
    ds_clean: LabBarDataset | None,
) -> tuple[OfferRentStream, LabBarDataset, Any, dict[str, dict[str, int]]]:
    """Return ``(stream, ds_clean, tape_clean, quote_filter_stats)``."""

    if stream is not None and ds_clean is not None:
        return stream, ds_clean, None, {}
    if offers_parquet is None or quotes_parquet is None:
        raise ValueError(
            "provide (stream, ds_clean) or (offers_parquet, quotes_parquet)"
        )
    tape, dataset, stats = build_clean_tape_and_dataset(offers_parquet, quotes_parquet)
    loaded = load_offer_stream(offers_parquet, quotes_parquet)
    return loaded, dataset, tape, stats


def build_rent_time_v2_dataset(
    offers_parquet: str | Path | None = None,
    quotes_parquet: str | Path | None = None,
    *,
    stream: OfferRentStream | None = None,
    ds_clean: LabBarDataset | None = None,
    horizons: Sequence[str] = DEFAULT_HORIZONS,
    seq_len: int = SEQ_LEN,
    test_days: int = DEFAULT_CUTOFF_DAYS,
    cutoff_epoch: int | None = None,
    rare_fit_epoch: float | None = None,
    prior_weight: float = PRIOR_WEIGHT,
    half_life_days: float = HALF_LIFE_DAYS,
) -> RentTimeV2Dataset:
    """Align the raw offer stream causally onto ``ds_clean.bar_end_epoch``."""

    offers, ds, _tape, stats = _resolve_dataset_inputs(
        offers_parquet, quotes_parquet, stream, ds_clean
    )
    bar_epochs = np.ascontiguousarray(np.asarray(ds.bar_end_epoch, dtype=np.int64))
    if bar_epochs.size < 8:
        raise ValueError(f"need at least 8 clean bars, got {bar_epochs.size}")
    keys = tuple(str(key) for key in horizons)
    if not keys:
        raise ValueError("at least one horizon is required")
    cutoff = (
        int(cutoff_epoch)
        if cutoff_epoch is not None
        else int(bar_epochs[-1]) - int(test_days) * 86_400
    )
    specs = tuple(horizon_spec(key) for key in keys)
    labels = label_trading_time_horizons(bar_epochs, np.asarray(ds.bubble_bps, np.float64), specs)

    # --- stationary bubble stretch from the clean 5m bar dataset -----------
    stat_names, stat_mat = compute_stationary_bubble_features(ds)
    stat_lookup = {name: np.asarray(stat_mat[:, idx], np.float64) for idx, name in enumerate(stat_names)}
    stationary = {
        name: stat_lookup[name]
        for name in STATIONARY_BUBBLE_FEATURES
        if name in stat_lookup
    }

    # --- frequency-only pre-cutoff rare endings ----------------------------
    rare = fit_rare_ending_threshold(
        offers, fit_epoch=float(rare_fit_epoch if rare_fit_epoch is not None else cutoff)
    )

    feats = build_offer_bar_features(
        offers, bar_epochs, rare_ending=rare, stationary=stationary
    )

    # --- Tehran priors on the shortest horizon (strictly causal) -----------
    prior_key = keys[0] if keys[0] in labels else keys[-1]
    priors = compute_tehran_priors(
        bar_epochs,
        np.asarray(labels[prior_key].target_change_bps, dtype=np.float64),
        np.asarray(labels[prior_key].maturity_epoch, dtype=np.int64),
        cutoff_epoch=cutoff,
        prior_weight=prior_weight,
        half_life_days=half_life_days,
    )
    calendar = build_tehran_calendar_block(
        bar_epochs,
        priors,
        horizon_minutes=int(horizon_spec(prior_key)[1]),
    )

    columns: list[np.ndarray] = []
    names: list[str] = []
    for name, values in feats.items():
        arr = np.nan_to_num(np.asarray(values, dtype=np.float64), nan=0.0, posinf=0.0, neginf=0.0)
        if arr.size != bar_epochs.size:
            continue
        names.append(name)
        columns.append(arr)
    for name in TEHRAN_FEATURE_NAMES_V2:
        if name in calendar:
            arr = np.nan_to_num(
                _as_float(calendar[name]), nan=0.0, posinf=0.0, neginf=0.0
            )
            names.append(name)
            columns.append(arr)
    if not columns:
        raise ValueError("no causal feature column could be built")
    X = np.column_stack(columns).astype(np.float32)

    sequences = build_causal_offer_sequence_tensor(
        offers, bar_epochs, seq_len=int(seq_len)
    )
    return RentTimeV2Dataset(
        bar_end_epoch=bar_epochs,
        X=X,
        feature_names=tuple(names),
        calendar=calendar,
        priors=priors,
        sequences=sequences,
        labels=labels,
        horizons=keys,
        horizon_minutes={key: int(horizon_spec(key)[1]) for key in keys},
        ds_clean=ds,
        stream=offers,
        cutoff_epoch=cutoff,
        rare_ending=rare,
        step_seconds=int(getattr(ds, "bar_seconds", 300) or 300),
        meta={
            "quote_filter_stats": stats,
            "sequence_len": int(seq_len),
            "sequence_channels": list(SEQUENCE_CHANNEL_NAMES_V2),
            "stationary_features": list(stationary.keys()),
            "offers": dict(offers.meta),
            "rare_ending_threshold": int(rare.get("threshold", 0)),
            "rare_ending_values": int(np.asarray(rare.get("rare_values", [])).size),
            "prior_weight": float(prior_weight),
            "half_life_days": float(half_life_days),
        },
    )


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------


def price_from_bubble(parity_toman: np.ndarray, bubble_bps: np.ndarray) -> np.ndarray:
    """Reconstruct the Toman price through the frozen quote parity."""

    parity = _as_float(parity_toman)
    bubble = _as_float(bubble_bps)
    out = np.full(parity.shape, np.nan, dtype=np.float64)
    ok = np.isfinite(parity) & (parity > 0.0) & np.isfinite(bubble)
    out[ok] = parity[ok] * np.exp(bubble[ok] / BPS)
    return out


def bubble_slice_metrics(
    actual_bps: np.ndarray, predicted_bps: np.ndarray, parity: np.ndarray
) -> dict[str, Any]:
    """``MAE`` / zero-baseline skill / direction / Toman error of one arm."""

    actual = _as_float(actual_bps)
    forecast = _as_float(predicted_bps)
    par = _as_float(parity)
    ok = np.isfinite(actual) & np.isfinite(forecast)
    n = int(np.count_nonzero(ok))
    if n == 0:
        return {
            "n": 0,
            "mae_bps": None,
            "rmse_bps": None,
            "zero_mae_bps": None,
            "skill_pct": None,
            "dir_acc": None,
            "mae_toman": None,
        }
    yv = actual[ok]
    pv = forecast[ok]
    par_v = par[ok] if par.size == actual.size else np.full(yv.shape, np.nan)
    error = pv - yv
    mae = float(np.mean(np.abs(error)))
    rmse = float(math.sqrt(float(np.mean(error * error))))
    zero = float(np.mean(np.abs(yv)))
    skill = 100.0 * (1.0 - mae / zero) if zero > 1e-12 else 0.0
    directional = np.abs(yv) >= 5.0
    dir_acc = (
        float(np.mean(np.sign(yv[directional]) == np.sign(pv[directional])))
        if bool(np.any(directional))
        else None
    )
    tradable = np.isfinite(par_v) & (par_v > 0.0)
    mae_toman = (
        float(np.mean(np.abs(error[tradable]) / BPS * par_v[tradable]))
        if bool(np.any(tradable))
        else None
    )
    return {
        "n": n,
        "mae_bps": round(mae, 3),
        "rmse_bps": round(rmse, 3),
        "zero_mae_bps": round(zero, 3),
        "skill_pct": round(skill, 2),
        "dir_acc": None if dir_acc is None else round(dir_acc, 4),
        "mae_toman": None if mae_toman is None else int(round(mae_toman)),
    }


def price_slice_metrics(
    actual_price: np.ndarray,
    predicted_price: np.ndarray,
    origin_price: np.ndarray,
) -> dict[str, Any]:
    """``MAE`` (Toman) / zero-change skill / direction of one final price arm."""

    actual = _as_float(actual_price)
    forecast = _as_float(predicted_price)
    origin = _as_float(origin_price)
    ok = np.isfinite(actual) & np.isfinite(forecast) & np.isfinite(origin)
    n = int(np.count_nonzero(ok))
    if n == 0:
        return {
            "n": 0,
            "mae_toman": None,
            "rmse_toman": None,
            "zero_mae_toman": None,
            "skill_pct": None,
            "dir_acc": None,
        }
    av, fv, ov = actual[ok], forecast[ok], origin[ok]
    error = fv - av
    mae = float(np.mean(np.abs(error)))
    rmse = float(math.sqrt(float(np.mean(error * error))))
    zero = float(np.mean(np.abs(ov - av)))
    skill = 100.0 * (1.0 - mae / zero) if zero > 1e-12 else 0.0
    act_dir = av - ov
    pred_dir = fv - ov
    moving = np.abs(act_dir) > 1e-9
    hits = (np.sign(act_dir[moving]) == np.sign(pred_dir[moving])) & (
        np.abs(pred_dir[moving]) > 1e-9
    )
    dir_acc = float(np.mean(hits)) if bool(np.any(moving)) else None
    return {
        "n": n,
        "mae_toman": int(round(mae)),
        "rmse_toman": int(round(rmse)),
        "zero_mae_toman": int(round(zero)),
        "skill_pct": round(skill, 2),
        "dir_acc": None if dir_acc is None else round(dir_acc, 4),
    }


def recency_weights(
    epochs: np.ndarray,
    reference_epoch: float,
    *,
    half_life_days: float = RECENCY_HALF_LIFE_DAYS,
) -> np.ndarray:
    """Exponential recency weights (``1.0`` at ``reference_epoch``)."""

    values = np.asarray(epochs, dtype=np.float64)
    decay = math.log(2.0) / (max(float(half_life_days), 1e-6) * 86_400.0)
    age = np.clip(float(reference_epoch) - values, 0.0, None)
    return np.exp(-decay * age)


def _fit_shrinkage(
    prediction: np.ndarray, target: np.ndarray, rows: np.ndarray
) -> float:
    """Validation-fitted ``alpha in [0, 1]`` shrinking a raw arm toward zero."""

    pred = _as_float(prediction)
    y = _as_float(target)
    idx = np.asarray(rows, dtype=np.int64)
    if idx.size == 0:
        return 1.0
    ok = idx[np.isfinite(pred[idx]) & np.isfinite(y[idx])]
    if ok.size < 8:
        return 1.0
    best_alpha, best_mae = 1.0, math.inf
    for alpha in np.linspace(0.0, 1.0, 21):
        mae = float(np.mean(np.abs(alpha * pred[ok] - y[ok])))
        if mae < best_mae - 1e-12:
            best_alpha, best_mae = float(alpha), mae
    return float(np.clip(best_alpha, 0.0, 1.0))


# ---------------------------------------------------------------------------
# Arm 1: regularized multi-horizon LightGBM + session shrinkage
# ---------------------------------------------------------------------------


@dataclass
class RentTimeMLV2:
    """Multi-horizon ``regression_l1`` LightGBM over the coded-rent snapshot."""

    keys: tuple[str, ...] = ()
    num_leaves: int = 7
    max_depth: int = 3
    min_child_samples: int = 80
    reg_lambda: float = 25.0
    reg_alpha: float = 2.0
    learning_rate: float = 0.02
    colsample_bytree: float = 0.7
    n_estimators: int = 400
    half_life_days: float = RECENCY_HALF_LIFE_DAYS
    n_jobs: int = 4
    seed: int = 0
    name: str = "RentTime-ML-V2"
    models: dict[str, Any] = field(default_factory=dict)
    alphas: dict[str, dict[str, float]] = field(default_factory=dict)
    diagnostics: dict[str, Any] = field(default_factory=dict)

    def fit(
        self,
        X: np.ndarray,
        targets: Mapping[str, np.ndarray],
        train_rows: np.ndarray,
        val_rows: np.ndarray | None = None,
        *,
        sample_weight: np.ndarray | None = None,
        crosses_overnight: np.ndarray | None = None,
        n_jobs: int | None = None,
        seed: int | None = None,
    ) -> "RentTimeMLV2":
        self.keys = tuple(targets.keys())
        jobs = max(int(n_jobs if n_jobs is not None else self.n_jobs), 1)
        base_seed = int(seed if seed is not None else self.seed)
        matrix = np.asarray(X, dtype=np.float64)
        rows = np.asarray(train_rows, dtype=np.int64)
        if isinstance(crosses_overnight, Mapping):
            overnight_map: dict[str, np.ndarray] = {
                key: np.asarray(crosses_overnight[key], dtype=bool)
                for key in self.keys
            }
        else:
            base_ov = (
                np.zeros(matrix.shape[0], dtype=bool)
                if crosses_overnight is None
                else np.asarray(crosses_overnight, dtype=bool)
            )
            overnight_map = {key: base_ov for key in self.keys}
        for key in self.keys:
            y = _as_float(targets[key])
            usable = rows[np.isfinite(y[rows])]
            diag: dict[str, Any] = {"n_train": int(usable.size), "n_val": 0}
            self.alphas[key] = {"intraday": 1.0, "overnight": 1.0}
            if usable.size < 8:
                diag["status"] = "INSUFFICIENT_ROWS"
                self.diagnostics[key] = diag
                continue
            x_val = None
            y_val = None
            val = np.empty(0, dtype=np.int64)
            if val_rows is not None:
                candidates = np.asarray(val_rows, dtype=np.int64)
                candidates = candidates[np.isfinite(y[candidates])]
                if candidates.size >= 20:
                    x_val = matrix[candidates]
                    y_val = y[candidates]
                    val = candidates
                    diag["n_val"] = int(candidates.size)
            weight = (
                None
                if sample_weight is None
                else np.asarray(sample_weight, dtype=np.float64)[usable]
            )
            model = fit_lightgbm_l1(
                matrix[usable],
                y[usable],
                X_val=x_val,
                y_val=y_val,
                sample_weight=weight,
                num_leaves=int(self.num_leaves),
                max_depth=int(self.max_depth),
                min_child_samples=int(self.min_child_samples),
                colsample_bytree=float(self.colsample_bytree),
                reg_lambda=float(self.reg_lambda),
                reg_alpha=float(self.reg_alpha),
                learning_rate=float(self.learning_rate),
                n_estimators=int(self.n_estimators),
                seed=base_seed,
                n_jobs=jobs,
            )
            self.models[key] = model
            diag["status"] = "OK"
            if val.size:
                raw = np.asarray(model.predict(matrix[val]), dtype=np.float64)
                ov_val = overnight_map[key][val]
                for session, selector in (("intraday", ~ov_val), ("overnight", ov_val)):
                    selected = val[selector]
                    alpha = _fit_shrinkage(
                        raw[selector], y[selected], np.arange(selected.size)
                    )
                    self.alphas[key][session] = round(float(alpha), 4)
                    diag[f"alpha_{session}"] = self.alphas[key][session]
            self.diagnostics[key] = diag
        return self

    def predict(
        self,
        X: np.ndarray,
        crosses_overnight: np.ndarray | Mapping[str, np.ndarray] | None = None,
    ) -> np.ndarray:
        """Session-shrunk multi-horizon predictions (bps) for every row of ``X``."""

        matrix = np.asarray(X, dtype=np.float64)
        out = np.zeros((matrix.shape[0], len(self.keys)), dtype=np.float64)
        for index, key in enumerate(self.keys):
            model = self.models.get(key)
            if model is None:
                continue
            raw = np.asarray(model.predict(matrix), dtype=np.float64)
            alpha_in = float(self.alphas.get(key, {}).get("intraday", 1.0))
            alpha_ov = float(self.alphas.get(key, {}).get("overnight", 1.0))
            if crosses_overnight is None:
                ov = np.zeros(matrix.shape[0], dtype=bool)
            elif isinstance(crosses_overnight, Mapping):
                ov = np.asarray(crosses_overnight[key], dtype=bool)
            else:
                ov = np.asarray(crosses_overnight, dtype=bool)
            alpha = np.where(ov, alpha_ov, alpha_in)
            out[:, index] = np.nan_to_num(alpha * raw, nan=0.0, posinf=0.0, neginf=0.0)
        return out


# ---------------------------------------------------------------------------
# Arm 2: causal offer-sequence transformer + Tehran embeddings + snapshot MLP
# ---------------------------------------------------------------------------

_NetBase = nn.Module if _TORCH_AVAILABLE else object


class OfferRentTimeV2Net(_NetBase):  # type: ignore[misc]
    """Multi-scale causal offer net with Tehran embeddings and dual heads.

    The attention mask is built explicitly as ``~((tril) & (valid | eye))`` with
    shape ``(B * nhead, L, L)`` so every padded query still attends to its own
    slot; a bare upper-triangular mask over left-padded rows would create an
    all-masked softmax row and ``NaN`` gradients.  Hidden states are additionally
    zeroed on padded slots before pooling.
    """

    def __init__(
        self,
        *,
        num_horizons: int,
        snapshot_dim: int,
        d_model: int = 48,
        nhead: int = 4,
        num_layers: int = 2,
        dropout: float = 0.1,
    ) -> None:
        if not _TORCH_AVAILABLE:  # pragma: no cover - defensive
            raise RuntimeError("torch is required for OfferRentTimeV2Net")
        super().__init__()
        self.num_horizons = int(num_horizons)
        self.d_model = int(d_model)
        self.nhead = int(nhead)
        self.snapshot_dim = max(int(snapshot_dim), 1)

        self.submarket_embed = nn.Embedding(
            SUBMARKET_VOCAB, 8, padding_idx=SUBMARKET_VOCAB - 1
        )
        self.side_embed = nn.Embedding(SIDE_VOCAB, 4, padding_idx=PAD_SIDE_ID)
        self.quantity_embed = nn.Embedding(QTY_VOCAB, 4, padding_idx=PAD_QTY_ID)
        self.conditional_embed = nn.Embedding(COND_VOCAB, 4, padding_idx=PAD_COND_ID)
        self.ending_embed = nn.Embedding(
            ENDING_VOCAB, 6, padding_idx=ENDING_VOCAB - 1
        )
        self.gap_embed = nn.Embedding(GAP_VOCAB, 4, padding_idx=GAP_VOCAB - 1)

        in_dim = SEQ_CONT_CHANNELS_V2 + 8 + 4 + 4 + 4 + 6 + 4
        self.input_proj = nn.Linear(in_dim, self.d_model)
        self.input_norm = nn.LayerNorm(self.d_model)
        self.input_act = nn.GELU()
        self.input_dropout = nn.Dropout(float(dropout))
        self.conv3 = nn.Conv1d(self.d_model, self.d_model, 3, groups=self.d_model)
        self.conv7 = nn.Conv1d(self.d_model, self.d_model, 7, groups=self.d_model)
        self.conv_mix = nn.Sequential(
            nn.Linear(2 * self.d_model, self.d_model),
            nn.GELU(),
            nn.Dropout(float(dropout)),
        )
        self.conv_norm = nn.LayerNorm(self.d_model)
        layer = nn.TransformerEncoderLayer(
            d_model=self.d_model,
            nhead=self.nhead,
            dim_feedforward=2 * self.d_model,
            dropout=float(dropout),
            activation="gelu",
            batch_first=True,
            norm_first=True,
        )
        self.encoder = nn.TransformerEncoder(
            layer, num_layers=int(num_layers), enable_nested_tensor=False
        )
        self.pool_score = nn.Linear(self.d_model, 1)
        self.time_hour = nn.Embedding(24, 6)
        self.time_weekday = nn.Embedding(7, 4)
        self.time_jalali_day = nn.Embedding(32, 4)
        self.snapshot_proj = nn.Sequential(
            nn.Linear(self.snapshot_dim, 32),
            nn.LayerNorm(32),
            nn.GELU(),
            nn.Dropout(float(dropout)),
        )
        rep_dim = self.d_model + 14 + 32
        self.fuse = nn.Sequential(
            nn.Linear(rep_dim, self.d_model),
            nn.LayerNorm(self.d_model),
            nn.GELU(),
            nn.Dropout(float(dropout)),
        )
        # Two heads per horizon: column 0 = intraday, column 1 = overnight.
        self.head = nn.Linear(self.d_model, 2 * self.num_horizons)

    def forward(
        self,
        cont: "torch.Tensor",
        ids: Mapping[str, "torch.Tensor"],
        valid: "torch.Tensor",
        time_ids: Mapping[str, "torch.Tensor"],
        snapshot: "torch.Tensor",
    ) -> "torch.Tensor":
        """Return ``(B, num_horizons, 2)`` intraday / overnight predictions."""

        cont = cont.float()
        mask_valid = valid.bool()
        x = torch.cat(
            [
                cont,
                self.submarket_embed(
                    torch.clamp(ids["submarket"].long(), 0, SUBMARKET_VOCAB - 1)
                ),
                self.side_embed(torch.clamp(ids["side"].long(), 0, SIDE_VOCAB - 1)),
                self.quantity_embed(
                    torch.clamp(ids["quantity"].long(), 0, QTY_VOCAB - 1)
                ),
                self.conditional_embed(
                    torch.clamp(ids["conditional"].long(), 0, COND_VOCAB - 1)
                ),
                self.ending_embed(
                    torch.clamp(ids["coded_ending"].long(), 0, ENDING_VOCAB - 1)
                ),
                self.gap_embed(torch.clamp(ids["time_gap"].long(), 0, GAP_VOCAB - 1)),
            ],
            dim=-1,
        )
        x = self.input_dropout(self.input_act(self.input_norm(self.input_proj(x))))
        pad_3d = ~mask_valid.unsqueeze(-1)
        x = x.masked_fill(pad_3d, 0.0)
        h = x.transpose(1, 2)
        wide3 = self.conv3(F.pad(h, (2, 0)))
        wide7 = self.conv7(F.pad(h, (6, 0)))
        mixed = self.conv_mix(torch.cat([wide3, wide7], dim=1).transpose(1, 2))
        x = self.conv_norm(x + mixed).masked_fill(pad_3d, 0.0)

        bsz, seq_len = x.shape[0], x.shape[1]
        causal = torch.tril(
            torch.ones(seq_len, seq_len, device=x.device, dtype=torch.bool)
        )
        eye = torch.eye(seq_len, device=x.device, dtype=torch.bool).unsqueeze(0)
        key_ok = mask_valid.unsqueeze(1) | eye
        block = ~(causal.unsqueeze(0) & key_ok)
        block_mh = (
            block.unsqueeze(1)
            .expand(bsz, self.nhead, seq_len, seq_len)
            .reshape(bsz * self.nhead, seq_len, seq_len)
        )
        encoded = self.encoder(x, mask=block_mh)
        encoded = encoded.masked_fill(pad_3d, 0.0)

        has_any = mask_valid.any(dim=1)
        safe_valid = mask_valid.clone()
        if torch.any(~has_any):
            safe_valid[~has_any, -1] = True
        scores = self.pool_score(encoded).masked_fill(~safe_valid.unsqueeze(-1), -1e4)
        weights = torch.softmax(scores, dim=1) * has_any.float().view(-1, 1, 1)
        pooled = torch.einsum("blk,bld->bkd", weights, encoded).flatten(1)
        clock = torch.cat(
            [
                self.time_hour(torch.clamp(time_ids["hour"].long(), 0, 23)),
                self.time_weekday(torch.clamp(time_ids["weekday"].long(), 0, 6)),
                self.time_jalali_day(
                    torch.clamp(time_ids["jalali_day"].long(), 0, 31)
                ),
            ],
            dim=-1,
        )
        snapshot = snapshot.float()
        if snapshot.shape[1] != self.snapshot_dim:
            fixed = snapshot.new_zeros((snapshot.shape[0], self.snapshot_dim))
            width = min(snapshot.shape[1], self.snapshot_dim)
            fixed[:, :width] = snapshot[:, :width]
            snapshot = fixed
        rep = torch.cat([pooled, clock, self.snapshot_proj(snapshot)], dim=-1)
        return self.head(self.fuse(rep)).view(-1, self.num_horizons, 2)



@dataclass
class RentTimeNeuralV2:
    """CPU trainer / inference wrapper of :class:`OfferRentTimeV2Net`."""

    epochs: int = 8
    batch_size: int = 128
    learning_rate: float = 2e-3
    weight_decay: float = 1e-4
    d_model: int = 48
    nhead: int = 4
    num_layers: int = 2
    dropout: float = 0.1
    patience: int = 3
    threads: int = 4
    seed: int = 0
    keys: tuple[str, ...] = ()
    net: Any = None
    snapshot_mean: np.ndarray | None = None
    snapshot_std: np.ndarray | None = None
    target_scale: dict[str, float] = field(default_factory=dict)
    alphas: dict[str, dict[str, float]] = field(default_factory=dict)
    history: list[dict[str, Any]] = field(default_factory=list)
    name: str = "RentTime-Neural-V2"

    # -- helpers -----------------------------------------------------------
    def _scale(self, X: np.ndarray) -> np.ndarray:
        mean = self.snapshot_mean if self.snapshot_mean is not None else 0.0
        std = self.snapshot_std if self.snapshot_std is not None else 1.0
        return ((np.asarray(X, dtype=np.float64) - mean) / std).astype(np.float32)

    def _scaled_targets(self, targets: Mapping[str, np.ndarray]) -> np.ndarray:
        matrix = np.column_stack([_as_float(targets[key]) for key in self.keys])
        scale = np.asarray([self.target_scale.get(key, 1.0) for key in self.keys])
        return matrix / np.maximum(scale, 1e-6)[None, :]

    def _batch(
        self,
        dataset: RentTimeV2Dataset,
        X: np.ndarray,
        rows: np.ndarray,
    ) -> tuple[Any, dict[str, Any], Any, dict[str, Any], Any]:
        sequences = dataset.sequences
        index = np.asarray(rows, dtype=np.int64)
        cont = torch.from_numpy(
            np.ascontiguousarray(sequences["cont"][index], dtype=np.float32)
        )
        ids = {
            name: torch.from_numpy(
                np.ascontiguousarray(values[index], dtype=np.int64)
            )
            for name, values in sequences["ids"].items()
        }
        valid = torch.from_numpy(
            np.ascontiguousarray(sequences["valid"][index], dtype=bool)
        )
        time_ids = {
            "hour": torch.from_numpy(
                np.asarray(dataset.calendar["tehran_hour"], dtype=np.int64)[index]
            ),
            "weekday": torch.from_numpy(
                np.asarray(dataset.calendar["tehran_weekday"], dtype=np.int64)[index]
            ),
            "jalali_day": torch.from_numpy(
                np.asarray(dataset.calendar["jalali_day"], dtype=np.int64)[index]
            ),
        }
        snapshot = torch.from_numpy(self._scale(np.asarray(X)[index]))
        return cont, ids, valid, time_ids, snapshot

    @staticmethod
    def _pick(prediction: Any, overnight: Any) -> Any:
        """Select the intraday (0) or overnight (1) head per row and horizon."""

        if overnight.ndim == 1:
            session = overnight.long().view(-1, 1, 1).expand(-1, prediction.shape[1], 1)
        else:
            session = overnight.long().unsqueeze(-1)
        return prediction.gather(2, session).squeeze(-1)

    def _overnight_matrix(self, dataset: RentTimeV2Dataset, rows: np.ndarray) -> np.ndarray:
        idx = np.asarray(rows, dtype=np.int64)
        cols = [
            np.asarray(dataset.labels[key].crosses_overnight, dtype=bool)[idx]
            for key in self.keys
        ]
        return np.column_stack(cols)

    def _forward(
        self,
        dataset: RentTimeV2Dataset,
        X: np.ndarray,
        rows: np.ndarray,
    ) -> tuple[Any, np.ndarray]:
        cont, ids, valid, time_ids, snapshot = self._batch(dataset, X, rows)
        ov_mat = self._overnight_matrix(dataset, rows)
        overnight = torch.from_numpy(np.ascontiguousarray(ov_mat, dtype=bool))
        prediction = self.net(cont, ids, valid, time_ids, snapshot)
        return self._pick(prediction, overnight), ov_mat

    # -- training ----------------------------------------------------------
    def fit(
        self,
        dataset: RentTimeV2Dataset,
        X: np.ndarray,
        targets: Mapping[str, np.ndarray],
        train_rows: np.ndarray,
        val_rows: np.ndarray | None = None,
        *,
        sample_weight: np.ndarray | None = None,
        threads: int | None = None,
        seed: int | None = None,
    ) -> "RentTimeNeuralV2":
        if not _TORCH_AVAILABLE:  # pragma: no cover - defensive
            raise RuntimeError("torch is required for RentTimeNeuralV2")
        self.keys = tuple(targets.keys())
        base_seed = int(seed if seed is not None else self.seed)
        torch.set_num_threads(
            max(int(threads if threads is not None else self.threads), 1)
        )
        torch.manual_seed(base_seed)
        rng = np.random.default_rng(base_seed)

        matrix = np.asarray(X, dtype=np.float64)
        raw = np.column_stack([_as_float(targets[key]) for key in self.keys])
        train = np.asarray(train_rows, dtype=np.int64)
        train = train[np.any(np.isfinite(raw[train]), axis=1)]
        if train.size == 0:
            raise ValueError("no training row with a finite rent-time target")
        val = np.empty(0, dtype=np.int64)
        if val_rows is not None:
            candidate = np.asarray(val_rows, dtype=np.int64)
            val = candidate[np.any(np.isfinite(raw[candidate]), axis=1)]

        # --- scalers & target scaling fitted strictly on the fit fold ------
        self.snapshot_mean = np.mean(matrix[train], axis=0)
        self.snapshot_std = np.maximum(np.std(matrix[train], axis=0), 1e-6)
        self.target_scale = {}
        for index, key in enumerate(self.keys):
            column = raw[train, index]
            column = column[np.isfinite(column)]
            self.target_scale[key] = float(
                max(float(np.median(np.abs(column))) if column.size else 5.0, 5.0)
            )
        scaled = np.column_stack(
            [
                raw[:, index] / max(self.target_scale[key], 1e-6)
                for index, key in enumerate(self.keys)
            ]
        )
        valid_cell = np.isfinite(scaled)
        scaled = np.where(valid_cell, scaled, 0.0)
        scale_vec = np.asarray([self.target_scale[key] for key in self.keys])

        self.net = OfferRentTimeV2Net(
            num_horizons=len(self.keys),
            snapshot_dim=matrix.shape[1],
            d_model=self.d_model,
            nhead=self.nhead,
            num_layers=self.num_layers,
            dropout=self.dropout,
        )
        optimizer = torch.optim.AdamW(
            self.net.parameters(),
            lr=float(self.learning_rate),
            weight_decay=float(self.weight_decay),
        )
        weight_all = (
            None
            if sample_weight is None
            else np.asarray(sample_weight, dtype=np.float64).reshape(-1)
        )
        best_state: dict[str, Any] | None = None
        best_val = math.inf
        stale = 0
        for epoch in range(int(self.epochs)):
            self.net.train()
            permutation = rng.permutation(train.size)
            total, seen = 0.0, 0
            for start in range(0, train.size, int(self.batch_size)):
                block = permutation[start : start + int(self.batch_size)]
                rows = train[block]
                prediction, _sess = self._forward(dataset, matrix, rows)
                y = torch.from_numpy(np.ascontiguousarray(scaled[rows])).float()
                mask = torch.from_numpy(np.ascontiguousarray(valid_cell[rows])).float()
                error = F.smooth_l1_loss(prediction, y, reduction="none", beta=1.0)
                # Row weights follow the permutation block they belong to; they
                # are never sliced by the sequential batch offset.
                if weight_all is not None:
                    w_idx = rows if weight_all.size == dataset.n_bars else block
                    weights = torch.from_numpy(weight_all[w_idx]).float().view(-1, 1)
                else:
                    weights = torch.ones_like(mask)
                weighted = mask * weights
                denominator = weighted.sum()
                if float(denominator) <= 0.0:
                    continue
                loss = (error * weighted).sum() / denominator
                optimizer.zero_grad()
                loss.backward()
                torch.nn.utils.clip_grad_norm_(self.net.parameters(), 1.0)
                optimizer.step()
                total += float(loss.detach()) * int(rows.size)
                seen += int(rows.size)
            train_loss = total / max(seen, 1)
            val_loss = None
            if val.size:
                val_loss = self._validation_loss(
                    dataset, matrix, val, scaled, valid_cell, scale_vec
                )
                if val_loss is not None and val_loss < best_val:
                    best_val = float(val_loss)
                    best_state = {
                        key: value.detach().clone()
                        for key, value in self.net.state_dict().items()
                    }
                    stale = 0
                else:
                    stale += 1
            self.history.append(
                {"epoch": epoch + 1, "train_loss": train_loss, "val_loss": val_loss}
            )
            if val.size and stale >= int(self.patience):
                break
        if best_state is not None:
            self.net.load_state_dict(best_state)
        self._fit_alphas(dataset, matrix, raw, val)
        return self


    # -- validation / shrinkage -------------------------------------------
    def _validation_loss(
        self,
        dataset: RentTimeV2Dataset,
        X: np.ndarray,
        rows: np.ndarray,
        scaled: np.ndarray,
        valid_cell: np.ndarray,
        scale_vec: np.ndarray,
    ) -> float | None:
        self.net.eval()
        total, seen = 0.0, 0
        with torch.inference_mode():
            for start in range(0, rows.size, 512):
                chunk = rows[start : start + 512]
                prediction, _sess = self._forward(dataset, X, chunk)
                y = torch.from_numpy(np.ascontiguousarray(scaled[chunk])).float()
                mask = torch.from_numpy(np.ascontiguousarray(valid_cell[chunk])).float()
                error = torch.abs(prediction - y) * mask
                denominator = float(mask.sum())
                if denominator <= 0.0:
                    continue
                total += float(error.sum()) * float(np.mean(scale_vec))
                seen += int(denominator)
        self.net.train()
        return total / seen if seen else None

    def _predict_raw(
        self, dataset: RentTimeV2Dataset, X: np.ndarray, rows: np.ndarray
    ) -> np.ndarray:
        """Session-selected predictions in bps, before the shrinkage scalars."""

        index = np.asarray(rows, dtype=np.int64)
        out = np.zeros((index.size, len(self.keys)), dtype=np.float64)
        self.net.eval()
        with torch.inference_mode():
            for start in range(0, index.size, 512):
                chunk = index[start : start + 512]
                prediction, _sess = self._forward(dataset, X, chunk)
                scale = np.asarray([self.target_scale[key] for key in self.keys])
                out[start : start + chunk.size, :] = (
                    prediction.detach().cpu().numpy().astype(np.float64)
                    * scale[None, :]
                )
        return out

    def _fit_alphas(
        self,
        dataset: RentTimeV2Dataset,
        X: np.ndarray,
        raw_targets: np.ndarray,
        val: np.ndarray,
    ) -> None:
        """Validation-fitted ``alpha in [0, 1]`` per horizon and session."""

        self.alphas = {key: {"intraday": 1.0, "overnight": 1.0} for key in self.keys}
        if val.size == 0:
            return
        raw_val = self._predict_raw(dataset, X, val)
        ov_mat = self._overnight_matrix(dataset, val)
        for index, key in enumerate(self.keys):
            overnight = ov_mat[:, index]
            for session, selector in (
                ("intraday", ~overnight),
                ("overnight", overnight),
            ):
                chosen = val[selector]
                if chosen.size == 0:
                    continue
                subset = raw_val[selector, index]
                target_subset = raw_targets[chosen, index]
                ok = np.isfinite(target_subset) & np.isfinite(subset)
                if int(np.count_nonzero(ok)) < 8:
                    continue
                alpha = _fit_shrinkage(
                    subset[ok],
                    target_subset[ok],
                    np.arange(int(np.count_nonzero(ok))),
                )
                self.alphas[key][session] = round(float(alpha), 4)

    # -- inference ---------------------------------------------------------
    def predict(
        self,
        dataset: RentTimeV2Dataset,
        X: np.ndarray,
        rows: np.ndarray | None = None,
    ) -> np.ndarray:
        if self.net is None:  # pragma: no cover - defensive
            raise RuntimeError("RentTimeNeuralV2.predict called before fit")
        matrix = np.asarray(X, dtype=np.float64)
        index = (
            np.arange(matrix.shape[0], dtype=np.int64)
            if rows is None
            else np.asarray(rows, dtype=np.int64)
        )
        raw = self._predict_raw(dataset, matrix, index)
        ov_mat = self._overnight_matrix(dataset, index)
        out = np.zeros_like(raw)
        for column, key in enumerate(self.keys):
            alpha_in = float(self.alphas.get(key, {}).get("intraday", 1.0))
            alpha_ov = float(self.alphas.get(key, {}).get("overnight", 1.0))
            alpha = np.where(ov_mat[:, column], alpha_ov, alpha_in)
            out[:, column] = alpha * raw[:, column]
        return np.nan_to_num(out, nan=0.0, posinf=0.0, neginf=0.0)


# ---------------------------------------------------------------------------
# Consensus: validation-fitted shrunk nonnegative intraday / overnight blend
# ---------------------------------------------------------------------------


@dataclass
class RentTimeConsensusV2:
    """Shrunk nonnegative blend of ``[RentTime-ML V2, RentTime-Neural V2]``."""

    keys: tuple[str, ...] = ()
    weights: dict[str, dict[str, list[float]]] = field(default_factory=dict)
    diagnostics: dict[str, Any] = field(default_factory=dict)
    name: str = "RentTime-Consensus-V2"

    def fit(
        self,
        predictions: Mapping[str, np.ndarray],
        targets: Mapping[str, np.ndarray],
        val_rows: np.ndarray,
        *,
        crosses_overnight: np.ndarray | Mapping[str, np.ndarray] | None = None,
        arms: Sequence[str] = ("ml", "neural"),
    ) -> "RentTimeConsensusV2":
        self.keys = tuple(targets.keys())
        n_rows = int(np.asarray(predictions[arms[0]]).shape[0])
        val = np.asarray(val_rows, dtype=np.int64)
        for column, key in enumerate(self.keys):
            y = _as_float(targets[key])
            if crosses_overnight is None:
                overnight = np.zeros(n_rows, dtype=bool)
            elif isinstance(crosses_overnight, Mapping):
                overnight = np.asarray(crosses_overnight[key], dtype=bool)
            else:
                overnight = np.asarray(crosses_overnight, dtype=bool)
            entry = {"intraday": [0.5, 0.5], "overnight": [0.5, 0.5]}
            diag: dict[str, Any] = {}
            for session, selector in (
                ("intraday", ~overnight[val] if val.size else val),
                ("overnight", overnight[val] if val.size else val),
            ):
                rows = val[selector] if val.size else val
                usable = rows[np.isfinite(y[rows])] if rows.size else rows
                diag[f"n_val_{session}"] = int(usable.size)
                if usable.size < 8:
                    continue
                stacked = np.column_stack(
                    [_matrix(predictions[arm])[usable, column] for arm in arms]
                )
                ok = np.all(np.isfinite(stacked), axis=1)
                if int(np.count_nonzero(ok)) < 8:
                    continue
                weight = _solve_shrunk_mae_weights(
                    stacked[ok], y[usable][ok], min_weight_sum=0.0
                )
                entry[session] = [round(float(value), 4) for value in weight]
                diag[f"val_mae_{session}"] = round(
                    float(np.mean(np.abs(stacked[ok] @ weight - y[usable][ok]))), 3
                )
            self.weights[key] = entry
            self.diagnostics[key] = diag
        return self

    def predict(
        self,
        predictions: Mapping[str, np.ndarray],
        *,
        crosses_overnight: np.ndarray | Mapping[str, np.ndarray] | None = None,
        arms: Sequence[str] = ("ml", "neural"),
    ) -> np.ndarray:
        n = int(_matrix(predictions[arms[0]]).shape[0])
        out = np.zeros((n, len(self.keys)), dtype=np.float64)
        for column, key in enumerate(self.keys):
            if crosses_overnight is None:
                overnight = np.zeros(n, dtype=bool)
            elif isinstance(crosses_overnight, Mapping):
                overnight = np.asarray(crosses_overnight[key], dtype=bool)
            else:
                overnight = np.asarray(crosses_overnight, dtype=bool)
            entry = self.weights.get(
                key, {"intraday": [0.5, 0.5], "overnight": [0.5, 0.5]}
            )
            w_in = np.asarray(entry["intraday"], dtype=np.float64)
            w_ov = np.asarray(entry["overnight"], dtype=np.float64)
            stacked = np.column_stack(
                [_matrix(predictions[arm])[:, column] for arm in arms]
            )
            out[:, column] = np.where(overnight, stacked @ w_ov, stacked @ w_in)
        return np.nan_to_num(out, nan=0.0, posinf=0.0, neginf=0.0)



def fit_parallel_rent_time_v2(
    dataset: RentTimeV2Dataset,
    *,
    keys: Sequence[str] | None = None,
    fit_rows: np.ndarray,
    val_rows: np.ndarray,
    n_jobs: int = 12,
    seed: int = 0,
    neural_epochs: int = 8,
    neural_d_model: int = 48,
    neural_layers: int = 2,
    neural_nhead: int = 4,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Fit ``RentTimeMLV2`` and ``RentTimeNeuralV2`` in parallel, then blend.

    Both arms only ever see ``fit_rows``/``val_rows`` whose labels matured before
    the frozen cutoff, and the consensus weights are solved on ``val_rows`` only.
    """

    def _log(message: str) -> None:
        if progress is not None:
            progress(message)

    horizon_keys = tuple(
        key for key in dataset.horizons if keys is None or key in set(keys)
    )
    if not horizon_keys:
        raise ValueError("no matching horizon in the dataset")
    targets = {key: dataset.targets[key] for key in horizon_keys}
    fit = np.asarray(fit_rows, dtype=np.int64)
    val = np.asarray(val_rows, dtype=np.int64)
    if fit.size == 0:
        raise ValueError("no eligible pre-cutoff training rows")
    overnight_by_key = {
        key: np.asarray(dataset.labels[key].crosses_overnight, dtype=bool)
        for key in horizon_keys
    }
    reference_epoch = (
        float(np.max(dataset.bar_end_epoch[val]))
        if val.size
        else float(np.max(dataset.bar_end_epoch[fit]))
    )
    weights = recency_weights(dataset.bar_end_epoch, reference_epoch)
    threads_per_arm = max(int(n_jobs) // 2, 1)
    started = time.perf_counter()
    predictions: dict[str, np.ndarray] = {}
    models: dict[str, Any] = {}
    timing: dict[str, float] = {}
    failures: dict[str, str] = {}

    def _run_ml() -> np.ndarray:
        arm = RentTimeMLV2(n_jobs=threads_per_arm, seed=seed)
        arm.fit(
            dataset.X,
            targets,
            fit,
            val,
            sample_weight=None,
            crosses_overnight=overnight_by_key,
            n_jobs=threads_per_arm,
            seed=seed,
        )
        models["ml"] = arm
        return arm.predict(dataset.X, overnight_by_key)

    def _run_neural() -> np.ndarray:
        arm = RentTimeNeuralV2(
            epochs=int(neural_epochs),
            d_model=int(neural_d_model),
            num_layers=int(neural_layers),
            nhead=int(neural_nhead),
            threads=threads_per_arm,
            seed=seed,
        )
        arm.fit(
            dataset,
            dataset.X,
            targets,
            fit,
            val,
            sample_weight=weights,
            threads=threads_per_arm,
            seed=seed,
        )
        models["neural"] = arm
        return arm.predict(dataset, dataset.X)

    def _timed(name: str, worker: Callable[[], np.ndarray]) -> None:
        begin = time.perf_counter()
        try:
            predictions[name] = np.asarray(worker(), dtype=np.float64)
        except Exception as exc:  # noqa: BLE001 - reported, never silently dropped
            failures[name] = f"{type(exc).__name__}: {exc}"
            predictions[name] = np.zeros((dataset.n_bars, len(horizon_keys)))
        timing[name] = time.perf_counter() - begin

    _log(
        f"fitting RentTime V2 arms in parallel (threads/arm={threads_per_arm}, "
        f"fit={fit.size}, val={val.size})"
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = {
            pool.submit(_timed, "ml", _run_ml): "ml",
            pool.submit(_timed, "neural", _run_neural): "neural",
        }
        for future in as_completed(futures):
            name = futures[future]
            future.result()
            _log(f"RentTime {name} arm finished in {timing.get(name, 0.0):.1f}s")
    if failures:
        _log(f"arm failures: {json.dumps(failures, ensure_ascii=False)}")
    timing["train_total"] = time.perf_counter() - started

    blend_start = time.perf_counter()
    consensus = RentTimeConsensusV2().fit(
        predictions,
        targets,
        val,
        crosses_overnight=overnight_by_key,
        arms=("ml", "neural"),
    )
    predictions["consensus"] = consensus.predict(
        predictions, crosses_overnight=overnight_by_key, arms=("ml", "neural")
    )
    timing["consensus"] = time.perf_counter() - blend_start
    timing["infer_total"] = time.perf_counter() - started
    return {
        "keys": horizon_keys,
        "predictions": predictions,
        "models": models,
        "consensus": consensus,
        "timing": timing,
        "failures": failures,
        "sample_weights": weights,
    }



# ---------------------------------------------------------------------------
# Comparison baselines (Bubble V2 / V1 Live / Offer-Seq / Stationary LGBM)
# ---------------------------------------------------------------------------


def _fold_rows(
    labels: Mapping[str, Any], key: str, cutoff_epoch: int, idx: np.ndarray
) -> np.ndarray:
    """Rows of ``idx`` whose ``key`` label matured (and resolved) pre-cutoff."""

    rows = np.asarray(idx, dtype=np.int64)
    if rows.size == 0:
        return rows
    label = labels[key]
    mature = np.asarray(label.maturity_epoch, dtype=np.int64)[rows]
    target = np.asarray(label.target_change_bps, dtype=np.float64)[rows]
    ok = (mature > 0) & (mature <= int(cutoff_epoch)) & np.isfinite(target)
    return rows[ok]


def _fit_session_blend(
    pred_a: np.ndarray,
    pred_b: np.ndarray,
    target: np.ndarray,
    rows: np.ndarray,
    overnight: np.ndarray,
    *,
    min_weight_sum: float = 0.0,
) -> dict[str, list[float]]:
    """Validation-fitted shrunk 2-arm blend, split intraday vs overnight."""

    weights: dict[str, list[float]] = {"intraday": [1.0, 0.0], "overnight": [1.0, 0.0]}
    idx = np.asarray(rows, dtype=np.int64)
    if idx.size == 0:
        return weights
    y = _as_float(target)
    stacked = np.column_stack([_as_float(pred_a)[idx], _as_float(pred_b)[idx]])
    usable = np.all(np.isfinite(stacked), axis=1) & np.isfinite(y[idx])
    if int(np.count_nonzero(usable)) < 8:
        return weights
    for session, selector in (
        ("intraday", ~overnight[idx]),
        ("overnight", overnight[idx]),
    ):
        mask = usable & selector
        if int(np.count_nonzero(mask)) < 8:
            continue
        solved = _solve_shrunk_mae_weights(
            stacked[mask], y[idx][mask], min_weight_sum=float(min_weight_sum)
        )
        weights[session] = [round(float(value), 4) for value in solved]
    return weights


def _apply_session_blend(
    pred_a: np.ndarray,
    pred_b: np.ndarray,
    weights: Mapping[str, Sequence[float]],
    overnight: np.ndarray,
) -> np.ndarray:
    """Apply the validation-fitted per-session 2-arm blend to every row."""

    w_in = np.asarray(weights.get("intraday", [1.0, 0.0]), dtype=np.float64)
    w_ov = np.asarray(weights.get("overnight", [1.0, 0.0]), dtype=np.float64)
    stacked = np.column_stack([_as_float(pred_a), _as_float(pred_b)])
    return np.where(
        np.asarray(overnight, dtype=bool), stacked @ w_ov, stacked @ w_in
    )


def _stationary_matrix(ds_clean: LabBarDataset) -> np.ndarray:
    _names, matrix = compute_stationary_bubble_features(ds_clean)
    return np.nan_to_num(np.asarray(matrix, dtype=np.float64), nan=0.0)


def _fit_stationary_lgbm(
    stat_mat: np.ndarray,
    labels: Mapping[str, Any],
    keys: Sequence[str],
    *,
    cutoff_epoch: int,
    train_idx: np.ndarray,
    val_idx: np.ndarray,
    seed: int,
    n_jobs: int,
) -> np.ndarray:
    """Stationary Bubble LightGBM baseline (train < cutoff, purged validation)."""

    n_bars = int(stat_mat.shape[0])
    out = np.zeros((n_bars, len(keys)), dtype=np.float64)
    for column, key in enumerate(keys):
        target = np.asarray(labels[key].target_change_bps, dtype=np.float64)
        fold_train = _fold_rows(labels, key, cutoff_epoch, train_idx)
        fold_val = _fold_rows(labels, key, cutoff_epoch, val_idx)
        if fold_train.size < 8:
            continue
        model = fit_lightgbm_l1(
            stat_mat[fold_train],
            target[fold_train],
            X_val=stat_mat[fold_val] if fold_val.size >= 20 else None,
            y_val=target[fold_val] if fold_val.size >= 20 else None,
            seed=int(seed),
            n_jobs=int(n_jobs),
        )
        out[:, column] = np.asarray(model.predict(stat_mat), dtype=np.float64)
    return np.nan_to_num(out, nan=0.0, posinf=0.0, neginf=0.0)



def _fit_bubble_pattern_arms(
    dataset: RentTimeV2Dataset,
    *,
    tape_clean: Any,
    tape_raw: Any,
    ds_clean: LabBarDataset,
    ds_raw: LabBarDataset,
    train_idx: np.ndarray,
    val_idx: np.ndarray,
    n_jobs: int,
    seed: int,
    progress: Callable[[str], None] | None = None,
) -> tuple[dict[str, np.ndarray], dict[str, Any]]:
    """Fit ``Bubble V2`` / ``Bubble V1 Live`` baselines on the identical split."""

    def _log(message: str) -> None:
        if progress is not None:
            progress(message)

    keys = dataset.horizons
    bar_epochs = dataset.bar_end_epoch
    n_bars = int(bar_epochs.size)
    cutoff = int(dataset.cutoff_epoch)
    out: dict[str, np.ndarray] = {
        "bubble_v2": np.zeros((n_bars, len(keys)), dtype=np.float64),
        "bubble_v1_live": np.zeros((n_bars, len(keys)), dtype=np.float64),
    }
    notes: dict[str, Any] = {}
    specs = tuple(horizon_spec(key) for key in keys)

    stat_mat = _stationary_matrix(ds_clean)
    try:
        aggregates_clean = bar_event_aggregates(tape_clean, ds_clean)
        streams_clean = build_token_streams(
            tape_clean, ds_clean, np.arange(n_bars, dtype=np.int64)
        )
        weeks = iso_weeks(bar_epochs)
        if ds_raw is ds_clean:
            raw_labels = dataset.labels
            aggregates_raw = aggregates_clean
            streams_raw = streams_clean
            tape_for_v1 = tape_clean
        else:
            raw_labels = label_trading_time_horizons(
                bar_epochs, np.asarray(ds_raw.bubble_bps, dtype=np.float64), specs
            )
            aggregates_raw = bar_event_aggregates(tape_raw, ds_raw)
            streams_raw = build_token_streams(
                tape_raw, ds_raw, np.arange(int(ds_raw.n_bars), dtype=np.int64)
            )
            tape_for_v1 = tape_raw
    except Exception as exc:  # noqa: BLE001 - reported, never silently dropped
        notes["pattern_setup"] = f"{type(exc).__name__}: {exc}"
        return out, notes

    for column, key in enumerate(keys):
        fold_train = _fold_rows(dataset.labels, key, cutoff, train_idx)
        fold_val = _fold_rows(dataset.labels, key, cutoff, val_idx)
        if fold_train.size < 30:
            notes[f"bubble_v2:{key}"] = f"insufficient purged rows ({fold_train.size})"
            continue
        try:
            out["bubble_v2"][:, column] = _train_and_predict_v2_arm(
                ds_clean,
                tape_clean,
                stat_mat,
                dataset.labels[key],
                key,
                aggregates_clean,
                streams_clean,
                weeks,
                fold_train,
                fold_val,
                min_support=30,
                min_weeks=3,
                min_t_stat=2.0,
                seed=int(seed),
                n_jobs=int(n_jobs),
            )
        except Exception as exc:  # noqa: BLE001 - reported, never silently dropped
            notes[f"bubble_v2:{key}"] = f"{type(exc).__name__}: {exc}"
        try:
            v1_train = _fold_rows(raw_labels, key, cutoff, train_idx)
            v1_val = _fold_rows(raw_labels, key, cutoff, val_idx)
            if v1_train.size >= 30:
                out["bubble_v1_live"][:, column] = _train_and_predict_v1_arm(
                    ds_raw,
                    tape_for_v1,
                    raw_labels[key],
                    key,
                    aggregates_raw,
                    streams_raw,
                    weeks,
                    v1_train,
                    v1_val,
                    min_support=30,
                    min_weeks=3,
                    min_t_stat=2.0,
                    seed=int(seed),
                    n_jobs=int(n_jobs),
                )
        except Exception as exc:  # noqa: BLE001 - reported, never silently dropped
            notes[f"bubble_v1_live:{key}"] = f"{type(exc).__name__}: {exc}"
        _log(f"bubble pattern baselines fitted for {key}")
    return out, notes


def _fit_offer_seq_arms(
    dataset: RentTimeV2Dataset,
    *,
    tape_clean: Any,
    train_idx: np.ndarray,
    val_idx: np.ndarray,
    cutoff_epoch: int,
    n_jobs: int,
    seed: int,
    seq_len: int = 128,
    progress: Callable[[str], None] | None = None,
) -> tuple[dict[str, np.ndarray], dict[str, Any]]:
    """Fit ``Offer-Seq Pure`` / ``Offer-Seq Hybrid`` baselines (identical split)."""

    def _log(message: str) -> None:
        if progress is not None:
            progress(message)

    keys = dataset.horizons
    n_bars = int(dataset.n_bars)
    out: dict[str, np.ndarray] = {
        "offer_seq_pure": np.zeros((n_bars, len(keys)), dtype=np.float64),
        "offer_seq_hybrid": np.zeros((n_bars, len(keys)), dtype=np.float64),
    }
    notes: dict[str, Any] = {}
    if tape_clean is None:
        notes["offer_seq"] = "no clean tape available"
        return out, notes
    try:
        bubbles = np.asarray(dataset.ds_clean.bubble_bps, dtype=np.float64)
        windows = extract_causal_offer_windows(
            tape_clean, dataset.bar_end_epoch, bubbles, seq_len=int(seq_len)
        )
    except Exception as exc:  # noqa: BLE001 - reported, never silently dropped
        notes["offer_seq_windows"] = f"{type(exc).__name__}: {exc}"
        return out, notes

    train_targets: dict[str, np.ndarray] = {}
    overnight: dict[str, np.ndarray] = {}
    for key in keys:
        label = dataset.labels[key]
        target_epoch = np.asarray(label.target_epoch, dtype=np.int64)
        mature = np.asarray(label.maturity_epoch, dtype=np.int64)
        vec = np.array(dataset.targets[key], dtype=np.float64, copy=True)
        unsafe = (
            (mature <= 0) | (target_epoch <= 0) | (target_epoch > int(cutoff_epoch))
        )
        vec[unsafe] = np.nan
        train_targets[key] = vec
        overnight[key] = np.asarray(label.crosses_overnight, dtype=bool)

    stat_mat = _stationary_matrix(dataset.ds_clean)
    for name, use_context, context in (
        ("offer_seq_pure", False, None),
        ("offer_seq_hybrid", True, stat_mat),
    ):
        try:
            bundle = train_offer_seq_model(
                windows,
                context,
                train_targets,
                overnight,
                np.asarray(train_idx, dtype=np.int64),
                np.asarray(val_idx, dtype=np.int64),
                horizons=tuple(keys),
                use_context=bool(use_context),
                n_jobs=int(n_jobs),
                seed=int(seed),
            )
            predictions = predict_offer_seq_model(
                bundle,
                windows,
                context,
                overnight,
                np.arange(n_bars, dtype=np.int64),
            )
            for column, key in enumerate(keys):
                out[name][:, column] = np.asarray(predictions[key], dtype=np.float64)
            notes[name] = "OK"
        except Exception as exc:  # noqa: BLE001 - reported, never silently dropped
            notes[name] = f"{type(exc).__name__}: {exc}"
        _log(f"{name} baseline fitted")
    return out, notes


def _frozen_ta_signals(
    ohlcv_db_path: str | Path,
    bar_epochs: np.ndarray,
    price_horizons: Sequence[str],
    *,
    cutoff_epoch: int,
    train_idx: np.ndarray,
    val_idx: np.ndarray,
    seed: int,
    n_jobs: int,
    progress: Callable[[str], None] | None = None,
) -> tuple[dict[str, dict[str, np.ndarray]], dict[str, Any]]:
    """Frozen TA bundle + strictly causal OOF TA signals for the price arms.

    Everything is trained with ``cutoff_epoch`` as the frozen boundary, so no
    post-cutoff bar can ever reach a fitted TA parameter.
    """

    def _log(message: str) -> None:
        if progress is not None:
            progress(message)

    import tempfile

    epochs = np.asarray(bar_epochs, dtype=np.int64)
    signals: dict[str, dict[str, np.ndarray]] = {}
    notes: dict[str, Any] = {}
    if not price_horizons:
        return signals, notes
    try:
        with tempfile.TemporaryDirectory(prefix="rent-time-v2-ta-") as tmp_dir:
            bundle = train_ta_shadow_bundle(
                ohlcv_db_path,
                tmp_dir,
                cutoff_epoch=int(cutoff_epoch),
                n_jobs=int(n_jobs),
                seed=int(seed),
                save=False,
            )
    except Exception as exc:  # noqa: BLE001 - reported, never silently dropped
        notes["ta_bundle"] = f"{type(exc).__name__}: {exc}"
        return signals, notes

    try:
        bars_by_tf = {
            tf: {
                asset: load_asset_bars(ohlcv_db_path, tf, asset) for asset in ALL_ASSETS
            }
            for tf in sorted({spec[0] for spec in JOINT_HORIZON_PAIRS.values()})
        }
        ta_bases = {
            (asset, tf): assemble_asset_base(
                asset, tf, bars_by_tf[tf][asset], bars_by_tf[tf]
            )
            for tf in bars_by_tf
            for asset in ("HERAT_PAPER_TOMORROW", "XAUUSD", "ABSHODEH_PAPER_TOMORROW")
            if bars_by_tf[tf][asset].n_bars > 0
        }
    except Exception as exc:  # noqa: BLE001 - reported, never silently dropped
        notes["ta_bases"] = f"{type(exc).__name__}: {exc}"
        return signals, notes

    train_rows = np.asarray(train_idx, dtype=np.int64)
    val_rows = np.asarray(val_idx, dtype=np.int64)
    if train_rows.size:
        probe = train_rows[
            min(max(int(0.35 * train_rows.size), 0), max(train_rows.size - 1, 0))
        ]
        train_mid_epoch = int(epochs[int(probe)])
    else:
        train_mid_epoch = int(cutoff_epoch - 30 * 86_400)
    val_start_epoch = int(epochs[val_rows[0]]) if val_rows.size else int(cutoff_epoch)
    _fill_ta_horizons(
        signals,
        notes,
        bundle=bundle,
        bars_by_tf=bars_by_tf,
        ta_bases=ta_bases,
        epochs=epochs,
        price_horizons=price_horizons,
        train_mid_epoch=train_mid_epoch,
        val_start_epoch=val_start_epoch,
        cutoff_epoch=int(cutoff_epoch),
        seed=int(seed),
        n_jobs=int(n_jobs),
        log=_log,
    )
    return signals, notes



def _fill_ta_horizons(
    signals: dict[str, dict[str, np.ndarray]],
    notes: dict[str, Any],
    *,
    bundle: Mapping[str, Any],
    bars_by_tf: Mapping[str, Mapping[str, Any]],
    ta_bases: Mapping[tuple[str, str], dict[str, Any]],
    epochs: np.ndarray,
    price_horizons: Sequence[str],
    train_mid_epoch: int,
    val_start_epoch: int,
    cutoff_epoch: int,
    seed: int,
    n_jobs: int,
    log: Callable[[str], None],
) -> None:
    """Stitch frozen-bundle TA predictions and the causal OOF TA signals."""

    n_bars = int(epochs.size)
    for horizon in price_horizons:
        ta_tf, ta_h = JOINT_HORIZON_PAIRS[horizon]
        tf_sec = int(TIMEFRAME_SECONDS[ta_tf])
        max_stale = 7_200 if ta_tf == "15m" else 14_400
        herat_rule = np.zeros(n_bars, dtype=np.float64)
        herat_ens = np.zeros(n_bars, dtype=np.float64)
        herat_regime = np.ones(n_bars, dtype=np.int64)
        recent_break = np.zeros(n_bars, dtype=bool)
        try:
            for asset_name in ("HERAT_PAPER_TOMORROW", "ABSHODEH_PAPER_TOMORROW"):
                entry = bundle.get("entries", {}).get(f"{asset_name}|{ta_tf}|H{ta_h}")
                bars_a = bars_by_tf.get(ta_tf, {}).get(asset_name)
                base_a = ta_bases.get((asset_name, ta_tf))
                if (
                    entry is None
                    or bars_a is None
                    or base_a is None
                    or bars_a.n_bars == 0
                ):
                    continue
                names_a, mat_a, _ = with_horizon_analogs(base_a, bars_a, ta_h)
                all_ta_idx = np.arange(bars_a.n_bars, dtype=np.int64)
                preds_a, regs_a, _ = predict_from_frozen_entry(
                    entry, names_a, mat_a, base_a["regime_matrix"], all_ta_idx
                )
                close_ep_a = np.asarray(bars_a.bar_epoch, dtype=np.int64) + tf_sec
                pos_a = np.searchsorted(close_ep_a, epochs, side="right") - 1
                valid_a = pos_a >= 0
                safe_a = np.where(valid_a, pos_a, 0)
                fresh_a = valid_a & ((epochs - close_ep_a[safe_a]) <= max_stale)
                if asset_name == "HERAT_PAPER_TOMORROW":
                    herat_rule = np.where(fresh_a, preds_a[TA_RULE][1][safe_a], 0.0)
                    herat_ens = np.where(
                        fresh_a, preds_a[REGIME_ENSEMBLE][1][safe_a], 0.0
                    )
                    herat_regime = np.where(valid_a, regs_a[safe_a], 1)
                    recent_break = np.where(
                        fresh_a, base_a["break_features"][safe_a, 1] > 0.0, False
                    )
        except Exception as exc:  # noqa: BLE001 - reported, never silently dropped
            notes[f"ta_frozen:{horizon}"] = f"{type(exc).__name__}: {exc}"

        her_lgb = np.zeros(n_bars, dtype=np.float64)
        xau_lgb = np.zeros(n_bars, dtype=np.float64)
        try:
            oof = build_causal_oof_ta_signals(
                bars_by_tf,
                ta_bases,
                ta_tf,
                ta_h,
                epochs,
                train_mid_epoch=int(train_mid_epoch),
                val_start_epoch=int(val_start_epoch),
                cutoff_epoch=int(cutoff_epoch),
                half_life_days=HALF_LIFE_DAYS,
                seed=int(seed),
                n_jobs=int(n_jobs),
            )
            her_lgb = np.asarray(oof["HERAT_PAPER_TOMORROW"]["lgb"], dtype=np.float64)
            xau_lgb = np.asarray(oof["XAUUSD"]["lgb"], dtype=np.float64)
        except Exception as exc:  # noqa: BLE001 - reported, never silently dropped
            notes[f"ta_oof:{horizon}"] = f"{type(exc).__name__}: {exc}"

        signals[horizon] = {
            "herat_rule": np.nan_to_num(herat_rule),
            "herat_ens": np.nan_to_num(herat_ens),
            "herat_regime": herat_regime,
            "recent_break": recent_break,
            "her_lgb": np.nan_to_num(her_lgb),
            "xau_lgb": np.nan_to_num(xau_lgb),
        }
        log(f"frozen TA signals ready for {horizon} ({ta_tf}/H{ta_h})")


# ---------------------------------------------------------------------------
# Unified apples-to-apples benchmark + promotion gate
# ---------------------------------------------------------------------------

COMBINED_IDS: dict[str, str] = {
    "rent_time_consensus_v2": "rent_consensus_ta",
    "rent_time_neural_v2": "rent_neural_ta",
    "rent_time_ml_v2": "rent_ml_ta",
    "blend_bubble_v2_rent_cons": "blend_bubble_v2_rent_cons_ta",
    "blend_bubble_v2_rent_neural": "blend_bubble_v2_rent_neural_ta",
    "bubble_v2": "bubble_v2_ta",
    "offer_seq_hybrid": "offer_seq_hybrid_ta",
    "bubble_v1_live": "bubble_v1_live_ta",
}


def _jsonable(value: Any) -> Any:
    """Recursively convert numpy scalars / arrays into plain JSON types."""

    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, np.ndarray):
        return [_jsonable(item) for item in value.tolist()]
    if isinstance(value, np.integer):
        return int(value)
    if isinstance(value, np.floating):
        return float(value)
    if isinstance(value, np.bool_):
        return bool(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    return value


def _sorted_leaderboard(
    rows: Sequence[Mapping[str, Any]], *, key: str = "mae"
) -> list[dict[str, Any]]:
    """Best -> worst rows (missing values always sink to the bottom)."""

    def _order(row: Mapping[str, Any]) -> tuple[int, float]:
        value = row.get(key)
        return (1, 0.0) if value is None else (0, float(value))

    ordered = sorted(rows, key=_order)
    out: list[dict[str, Any]] = []
    for rank, row in enumerate(ordered, start=1):
        entry = dict(row)
        entry["rank"] = rank
        entry["label_fa"] = MODEL_LABELS_FA.get(str(entry.get("model")), str(entry.get("model")))
        entry["kind"] = MODEL_KINDS.get(str(entry.get("model")), "single")
        out.append(entry)
    return out



def _resolve_split(
    dataset: RentTimeV2Dataset,
    *,
    cutoff_epoch: int,
    embargo_seconds: int,
    val_fraction: float,
) -> tuple[np.ndarray, np.ndarray, int]:
    """Chronological purged split: ``(fit_rows, val_rows, max_embargo)``."""

    epochs = np.asarray(dataset.bar_end_epoch, dtype=np.int64)
    horizon_seconds = max(
        int(dataset.horizon_minutes.get(key, 30)) * 60 for key in dataset.horizons
    )
    max_embargo = max(int(embargo_seconds), int(horizon_seconds))
    pooled, held = _causal_cutoff_split(epochs, int(cutoff_epoch), max_embargo)
    matured_any = np.zeros(epochs.size, dtype=bool)
    for key in dataset.horizons:
        matured_any |= dataset.matured_mask(key, int(cutoff_epoch))
    fit_rows = np.asarray(pooled, dtype=np.int64)
    val_rows = np.asarray(held, dtype=np.int64)
    fit_rows = fit_rows[matured_any[fit_rows]]
    val_rows = val_rows[matured_any[val_rows]]
    if fit_rows.size < 20:
        fallback = np.flatnonzero(matured_any)
        fallback = fallback[
            epochs[fallback] < int(cutoff_epoch) - int(max_embargo)
        ]
        if fallback.size < 20:
            fallback = np.flatnonzero(matured_any)
        n_val = min(
            max(int(round(fallback.size * float(val_fraction))), 5),
            max(fallback.size // 3, 1),
        )
        fit_rows = fallback[: fallback.size - n_val]
        val_rows = fallback[fallback.size - n_val :]
    if val_rows.size < 10 and fit_rows.size >= 40:
        n_val = max(int(round(fit_rows.size * float(val_fraction))), 10)
        val_rows = fit_rows[fit_rows.size - n_val :]
        fit_rows = fit_rows[: fit_rows.size - n_val]
    if fit_rows.size == 0:
        raise ValueError("no eligible pre-cutoff training rows for RentTime V2")
    return fit_rows, val_rows, int(max_embargo)


def _abshodeh_target_prices(
    dataset: RentTimeV2Dataset, key: str
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """``(target_index, target_price, return_bps)`` per origin bar for ``key``."""

    ds = dataset.ds_clean
    absh = np.asarray(ds.channel_price_toman, dtype=np.float64)
    n_bars = int(dataset.n_bars)
    # ``maturity_epoch`` is the causal *availability* stamp (target bar plus the
    # tolerance guard); ``target_epoch`` is the exact matched observed bar that
    # carries the realised price, so the price join must use it.
    target_epoch = np.asarray(dataset.labels[key].target_epoch, dtype=np.int64)
    idx = np.searchsorted(dataset.bar_end_epoch, target_epoch, side="left")
    safe = np.clip(idx, 0, max(n_bars - 1, 0))
    matched = (target_epoch >= 0) & (idx < n_bars) & (
        np.asarray(dataset.bar_end_epoch, dtype=np.int64)[safe] == target_epoch
    )
    target_price = np.full(n_bars, np.nan, dtype=np.float64)
    origin_price = np.where(np.isfinite(absh) & (absh > 0.0), absh, np.nan)
    usable = matched & np.isfinite(origin_price) & np.isfinite(absh[safe]) & (
        absh[safe] > 0.0
    )
    target_price[usable] = absh[safe][usable]
    returns = np.full(n_bars, np.nan, dtype=np.float64)
    returns[usable] = BPS * np.log(target_price[usable] / origin_price[usable])
    target_index = np.where(usable, safe, -1).astype(np.int64)
    return target_index, target_price, returns


def run_rent_time_v2_10d_benchmark(
    offers_parquet: str | Path | None = None,
    quotes_parquet: str | Path | None = None,
    ohlcv_db_path: str | Path = DEFAULT_OHLCV_DB,
    *,
    stream: OfferRentStream | None = None,
    ds_clean: LabBarDataset | None = None,
    ds_raw: LabBarDataset | None = None,
    tape_clean: Any = None,
    tape_raw: Any = None,
    ohlcv_fixture: Mapping[str, Any] | None = None,
    horizons: Sequence[str] = DEFAULT_HORIZONS,
    price_horizons: Sequence[str] = DEFAULT_PRICE_HORIZONS,
    test_days: int = DEFAULT_CUTOFF_DAYS,
    embargo_seconds: int = DEFAULT_EMBARGO_SECONDS,
    n_jobs: int = 12,
    seed: int = 0,
    include_baselines: bool = True,
    val_fraction: float = 0.15,
    neural_epochs: int = 8,
    neural_d_model: int = 48,
    neural_layers: int = 2,
    neural_nhead: int = 4,
    seq_len: int = SEQ_LEN,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Strict 10-day frozen-cutoff benchmark of RentTime V2 vs every baseline.

    ``(stream, ds_clean, ds_raw, ohlcv_fixture)`` may be supplied directly for
    fast synthetic unit tests; otherwise the frozen parquet exports are rebuilt
    through :func:`build_clean_tape_and_dataset`.  ``ohlcv_fixture`` signals that
    the TA/price baselines are unavailable (synthetic runs), so they are skipped
    and recorded in ``baseline_notes`` instead of being silently dropped.
    """

    def _log(message: str) -> None:
        if progress is not None:
            progress(message)

    started = time.perf_counter()
    keys = tuple(str(key) for key in horizons)
    price_keys = tuple(str(key) for key in price_horizons if str(key) in set(keys))
    quote_stats: dict[str, dict[str, int]] = {}
    if stream is not None and ds_clean is not None:
        offers, clean = stream, ds_clean
    else:
        if offers_parquet is None or quotes_parquet is None:
            raise ValueError(
                "provide (stream, ds_clean) or (offers_parquet, quotes_parquet)"
            )
        _log("building clean tape + dataset from the frozen parquet exports…")
        tape_built, clean, quote_stats = build_clean_tape_and_dataset(
            offers_parquet, quotes_parquet
        )
        tape_clean = tape_clean if tape_clean is not None else tape_built
        offers = load_offer_stream(offers_parquet, quotes_parquet)
    raw_ds = ds_raw if ds_raw is not None else clean
    bar_epochs = np.ascontiguousarray(np.asarray(clean.bar_end_epoch, dtype=np.int64))
    cutoff_epoch = int(bar_epochs[-1]) - int(test_days) * 86_400
    _log(
        f"bars={bar_epochs.size}, cutoff_epoch={cutoff_epoch}, "
        f"last_bar={int(bar_epochs[-1])}, horizons={','.join(keys)}"
    )

    dataset = build_rent_time_v2_dataset(
        stream=offers,
        ds_clean=clean,
        horizons=keys,
        seq_len=int(seq_len),
        cutoff_epoch=cutoff_epoch,
    )
    dataset.meta["quote_filter_stats"] = quote_stats
    _log(
        f"coded-rent snapshot: features={dataset.n_features} "
        f"seq_len={int(seq_len)} rare_values={dataset.meta['rare_ending_values']}"
    )

    fit_rows, val_rows, max_embargo = _resolve_split(
        dataset,
        cutoff_epoch=cutoff_epoch,
        embargo_seconds=embargo_seconds,
        val_fraction=val_fraction,
    )
    _log(f"split: fit={fit_rows.size} val={val_rows.size} embargo={max_embargo}s")

    fitted = fit_parallel_rent_time_v2(
        dataset,
        keys=keys,
        fit_rows=fit_rows,
        val_rows=val_rows,
        n_jobs=int(n_jobs),
        seed=int(seed),
        neural_epochs=int(neural_epochs),
        neural_d_model=int(neural_d_model),
        neural_layers=int(neural_layers),
        neural_nhead=int(neural_nhead),
        progress=progress,
    )
    rent_predictions: dict[str, np.ndarray] = fitted["predictions"]
    rent_seconds = float(
        fitted["timing"].get("train_total", 0.0) + fitted["timing"].get("consensus", 0.0)
    )
    _log(f"RentTime V2 train+consensus wall clock {rent_seconds:.1f}s")

    # --- comparison baselines on the identical purged split ----------------
    baseline_notes: dict[str, Any] = {}
    bubble_preds: dict[str, np.ndarray] = {
        "rent_time_ml_v2": np.asarray(rent_predictions.get("ml"), dtype=np.float64),
        "rent_time_neural_v2": np.asarray(
            rent_predictions.get("neural"), dtype=np.float64
        ),
        "rent_time_consensus_v2": np.asarray(
            rent_predictions.get("consensus"), dtype=np.float64
        ),
    }
    expected_shape = (dataset.n_bars, len(keys))
    for model, block in list(bubble_preds.items()):
        if np.asarray(block).shape != expected_shape:
            bubble_preds[model] = np.zeros(expected_shape, dtype=np.float64)
    baseline_seconds = 0.0
    if include_baselines:
        baseline_started = time.perf_counter()
        try:
            bubble_preds["stationary_lgbm"] = _fit_stationary_lgbm(
                _stationary_matrix(clean),
                dataset.labels,
                keys,
                cutoff_epoch=cutoff_epoch,
                train_idx=fit_rows,
                val_idx=val_rows,
                seed=int(seed),
                n_jobs=int(n_jobs),
            )
        except Exception as exc:  # noqa: BLE001 - reported, never silently dropped
            baseline_notes["stationary_lgbm"] = f"{type(exc).__name__}: {exc}"
        if tape_clean is not None:
            pattern_preds, pattern_notes = _fit_bubble_pattern_arms(
                dataset,
                tape_clean=tape_clean,
                tape_raw=tape_raw if tape_raw is not None else tape_clean,
                ds_clean=clean,
                ds_raw=raw_ds,
                train_idx=fit_rows,
                val_idx=val_rows,
                n_jobs=int(n_jobs),
                seed=int(seed),
                progress=progress,
            )
            bubble_preds.update(pattern_preds)
            baseline_notes.update(pattern_notes)
            seq_preds, seq_notes = _fit_offer_seq_arms(
                dataset,
                tape_clean=tape_clean,
                train_idx=fit_rows,
                val_idx=val_rows,
                cutoff_epoch=cutoff_epoch,
                n_jobs=int(n_jobs),
                seed=int(seed),
                progress=progress,
            )
            bubble_preds.update(seq_preds)
            baseline_notes.update(seq_notes)
        else:
            baseline_notes["tape_baselines"] = "no clean tape supplied"
        baseline_seconds = time.perf_counter() - baseline_started
        _log(f"baselines trained in {baseline_seconds:.1f}s")
    else:
        baseline_notes["baselines"] = "include_baselines=False"

    # --- fixed 50/50 bubble blends (no fitting, chart + leaderboard only) --
    if "bubble_v2" in bubble_preds:
        for source, target in (
            ("rent_time_consensus_v2", "blend_bubble_v2_rent_cons"),
            ("rent_time_neural_v2", "blend_bubble_v2_rent_neural"),
        ):
            bubble_preds[target] = 0.5 * bubble_preds["bubble_v2"] + 0.5 * bubble_preds[source]
    bubble_models = tuple(
        model for model in BUBBLE_MODEL_ORDER if model in bubble_preds
    )




    # --- bubble leaderboards (pure single-mode, 30m + 60m + 240m) ----------
    columns = {key: index for index, key in enumerate(keys)}
    parity = np.nan_to_num(
        np.asarray(clean.parity_price_toman, dtype=np.float64), nan=0.0
    )
    bubble_targets = {key: dataset.targets[key] for key in keys}
    post = np.flatnonzero(
        np.asarray(dataset.bar_end_epoch, dtype=np.int64) > cutoff_epoch
    )
    resolved = {key: post[np.isfinite(bubble_targets[key][post])] for key in keys}
    nonoverlap = {
        key: nonoverlapping_indices(
            dataset.bar_end_epoch, dataset.maturity[key], resolved[key]
        )
        for key in keys
    }
    bubble_groups: dict[str, dict[str, np.ndarray]] = {
        f"all ({'+'.join(keys)})": resolved,
    }
    for key in keys:
        bubble_groups[key] = {key: resolved[key]}
    bubble_groups["nonoverlapping"] = nonoverlap
    bubble_leaderboards: dict[str, Any] = {}
    for group, rows_by_key in bubble_groups.items():
        keys_used = tuple(rows_by_key.keys())
        bubble_leaderboards[group] = _evaluate_bubble_group(
            keys_used,
            columns,
            rows_by_key,
            bubble_targets,
            parity,
            bubble_preds,
            bubble_models,
        )
    for group, rows in bubble_leaderboards.items():
        leader = rows[0] if rows else {}
        _log(
            f"bubble leaderboard [{group}]: {leader.get('model')} "
            f"MAE={leader.get('mae_bps')} bps skill={leader.get('skill_pct')}%"
        )


    # --- frozen TA signals for the combined price arms ---------------------
    ta_signals: dict[str, dict[str, np.ndarray]] = {}
    ta_notes: dict[str, Any] = {}
    if price_keys and include_baselines and ohlcv_fixture is None:
        try:
            ta_signals, ta_notes = _frozen_ta_signals(
                ohlcv_db_path,
                dataset.bar_end_epoch,
                price_keys,
                cutoff_epoch=cutoff_epoch,
                train_idx=fit_rows,
                val_idx=val_rows,
                seed=int(seed),
                n_jobs=int(n_jobs),
                progress=progress,
            )
        except Exception as exc:  # noqa: BLE001 - reported, never silently dropped
            ta_notes["ta"] = f"{type(exc).__name__}: {exc}"
    elif ohlcv_fixture is not None:
        ta_notes["ta"] = "synthetic ohlcv_fixture: TA price baselines skipped"
    elif not include_baselines:
        ta_notes["ta"] = "include_baselines=False: TA price baselines skipped"
    for name, note in ta_notes.items():
        baseline_notes[f"ta:{name}"] = note

    # --- per horizon final-price frames (60m / 240m) ----------------------
    absh = np.asarray(clean.channel_price_toman, dtype=np.float64)
    origin_price = np.where(np.isfinite(absh) & (absh > 0.0), absh, np.nan)
    parity_key = np.asarray(clean.parity_price_toman, dtype=np.float64)
    bubble_key = np.asarray(clean.bubble_bps, dtype=np.float64)
    price_frames: dict[str, dict[str, Any]] = {}
    for key in price_keys:
        column = columns[key]
        ov_key = np.asarray(dataset.labels[key].crosses_overnight, dtype=bool)
        _target_idx, target_price, returns = _abshodeh_target_prices(dataset, key)
        prices: dict[str, np.ndarray] = {}
        for model in bubble_models:
            delta = np.nan_to_num(bubble_preds[model][:, column], nan=0.0)
            prices[model] = parity_key * np.exp((bubble_key + delta) / BPS)
        ta = ta_signals.get(key)
        if ta:
            ta_ens = np.asarray(ta["herat_ens"], dtype=np.float64)
            val_ok = val_rows[np.isfinite(returns[val_rows])]
            for base, combined in COMBINED_IDS.items():
                if base not in bubble_preds:
                    continue
                weights = _fit_session_blend(
                    bubble_preds[base][:, column],
                    ta_ens,
                    returns,
                    val_ok,
                    ov_key,
                )
                predicted_return = _apply_session_blend(
                    bubble_preds[base][:, column], ta_ens, weights, ov_key
                )
                prices[combined] = origin_price * np.exp(predicted_return / BPS)
            prices["ta_only"] = origin_price * np.exp(ta_ens / BPS)
            prices["val_l1_oof_ta"] = origin_price * np.exp(
                np.asarray(ta["her_lgb"], dtype=np.float64) / BPS
            )
            v1_source = (
                "bubble_v1_live" if "bubble_v1_live" in bubble_preds else "bubble_v2"
            )
            if v1_source in bubble_preds:
                prices["joint_v1"] = _joint_v1_prices(
                    key,
                    post=post,
                    origin_price=origin_price,
                    parity=parity_key,
                    bubble=bubble_key,
                    bubble_delta=np.nan_to_num(
                        bubble_preds[v1_source][:, column], nan=0.0
                    ),
                    overnight=ov_key,
                    ta=ta,
                )
            v2_source = (
                "bubble_v2" if "bubble_v2" in bubble_preds else "rent_time_consensus_v2"
            )
            prices["joint_v2_meta"] = _joint_v2_meta_prices(
                dataset,
                key,
                origin_price=origin_price,
                returns=returns,
                val_rows=val_ok,
                overnight=ov_key,
                bubble_delta=np.nan_to_num(
                    bubble_preds[v2_source][:, column], nan=0.0
                ),
                ta=ta,
            )
        resolved_rows = post[np.isfinite(target_price[post])]
        price_frames[key] = {
            "prices": prices,
            "actual": target_price,
            "origin": origin_price,
            "returns": returns,
            "overnight": ov_key,
            "resolved": resolved_rows,
            "nonoverlap": nonoverlapping_indices(
                dataset.bar_end_epoch, dataset.maturity[key], resolved_rows
            ),
        }
        _log(f"price frame {key}: {len(prices)} models, resolved={resolved_rows.size}")


    # --- price leaderboards (combined + single, 60m + 240m) --------------
    price_models = tuple(
        model
        for model in PRICE_MODEL_ORDER
        if all(model in frame["prices"] for frame in price_frames.values())
    ) if price_frames else ()
    price_leaderboards: dict[str, Any] = {}
    if price_frames:
        group_rows: dict[str, dict[str, tuple[np.ndarray, np.ndarray]]] = {}
        pooled_all = {
            key: frame["resolved"] for key, frame in price_frames.items()
        }
        pooled_nonov = {
            key: frame["nonoverlap"] for key, frame in price_frames.items()
        }
        group_rows[f"all ({'+'.join(price_frames)})"] = {
            key: (rows, np.ones(rows.size, dtype=bool))
            for key, rows in pooled_all.items()
        }
        for key, frame in price_frames.items():
            rows = frame["resolved"]
            group_rows[key] = {key: (rows, np.ones(rows.size, dtype=bool))}
        group_rows["intraday"] = {
            key: (
                frame["resolved"][~frame["overnight"][frame["resolved"]]],
                np.ones(
                    int(np.count_nonzero(~frame["overnight"][frame["resolved"]])),
                    bool,
                ),
            )
            for key, frame in price_frames.items()
        }
        group_rows["overnight"] = {
            key: (
                frame["resolved"][frame["overnight"][frame["resolved"]]],
                np.ones(
                    int(np.count_nonzero(frame["overnight"][frame["resolved"]])),
                    bool,
                ),
            )
            for key, frame in price_frames.items()
        }
        group_rows["nonoverlapping"] = {
            key: (rows, np.ones(rows.size, dtype=bool))
            for key, rows in pooled_nonov.items()
        }
        for group, per_key in group_rows.items():
            price_leaderboards[group] = _evaluate_price_group(
                tuple(per_key.keys()),
                per_key,
                price_frames,
                price_models,
            )
        for group, rows in price_leaderboards.items():
            leader = rows[0] if rows else {}
            _log(
                f"price leaderboard [{group}]: {leader.get('model')} "
                f"MAE={leader.get('mae_toman')} T skill={leader.get('skill_pct')}%"
            )


    # --- explicit promotion gate ------------------------------------------
    bubble_pooled_key = f"all ({'+'.join(keys)})"
    price_pooled_key = f"all ({'+'.join(price_frames)})" if price_frames else "all ()"
    bubble_pooled = bubble_leaderboards.get(bubble_pooled_key, [])
    price_pooled = price_leaderboards.get(price_pooled_key, [])
    rent_rows = [
        row for row in bubble_pooled if row.get("model") in set(RENT_TIME_MODELS)
    ]
    single_mode_positive = any(
        (row.get("skill_pct") is not None and float(row["skill_pct"]) > 0.0)
        for row in rent_rows
    )
    combined_candidates = (
        "rent_consensus_ta",
        "rent_neural_ta",
        "rent_ml_ta",
        "blend_bubble_v2_rent_cons_ta",
        "blend_bubble_v2_rent_neural_ta",
    )
    by_model = {row.get("model"): row for row in price_pooled}
    best_combined = None
    best_combined_model = None
    for model in combined_candidates:
        row = by_model.get(model)
        if row is None or row.get("mae_toman") is None:
            continue
        if best_combined is None or float(row["mae_toman"]) < best_combined:
            best_combined = float(row["mae_toman"])
            best_combined_model = model
    bubble_v2_ta_mae = (by_model.get("bubble_v2_ta") or {}).get("mae_toman")
    combined_beats_bubble_v2_ta = bool(
        best_combined is not None
        and bubble_v2_ta_mae is not None
        and best_combined < float(bubble_v2_ta_mae)
    )
    fast_cpu_runtime = bool(rent_seconds < RUNTIME_BUDGET_SECONDS)
    if single_mode_positive and combined_beats_bubble_v2_ta and fast_cpu_runtime:
        verdict = "PASS_PROMOTE_CANDIDATE"
    elif combined_beats_bubble_v2_ta and not single_mode_positive:
        verdict = "RESEARCH_COMPLEMENTARY_ONLY"
    else:
        verdict = "HOLD"
    promotion_gate = {
        "single_mode_bubble_positive": bool(single_mode_positive),
        "combined_price_beats_bubble_v2_ta": combined_beats_bubble_v2_ta,
        "fast_cpu_runtime": fast_cpu_runtime,
        "verdict": verdict,
        "best_combined_model": best_combined_model,
        "best_combined_mae_toman": best_combined,
        "bubble_v2_ta_mae_toman": bubble_v2_ta_mae,
        "rent_time_seconds": round(float(rent_seconds), 1),
        "runtime_budget_seconds": float(RUNTIME_BUDGET_SECONDS),
        "single_mode_skills": {
            row.get("model"): row.get("skill_pct") for row in rent_rows
        },
    }
    _log(
        "promotion gate: "
        f"single={single_mode_positive} combined={combined_beats_bubble_v2_ta} "
        f"fast={fast_cpu_runtime} -> {verdict}"
    )

    chart_series = _chart_series(
        dataset,
        price_frames=price_frames,
        bubble_preds=bubble_preds,
        bubble_models=bubble_models,
        price_models=price_models,
        keys=keys,
        price_keys=price_keys,
        post=post,
        bubble_leaderboards=bubble_leaderboards,
        price_leaderboards=price_leaderboards,
        bubble_pooled_key=bubble_pooled_key,
        price_pooled_key=price_pooled_key,
    )


    timing = dict(fitted["timing"])
    timing["baselines"] = baseline_seconds
    timing["total"] = time.perf_counter() - started
    result = {
        "study": STUDY,
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "generated_at_epoch": int(time.time()),
        "test_days": int(test_days),
        "cutoff_epoch": int(cutoff_epoch),
        "last_bar_epoch": int(bar_epochs[-1]),
        "embargo_seconds": int(max_embargo),
        "horizons": list(keys),
        "horizon_minutes": dict(dataset.horizon_minutes),
        "price_horizons": list(price_keys),
        "include_baselines": bool(include_baselines),
        "n_bars": int(dataset.n_bars),
        "feature_count": int(dataset.n_features),
        "feature_names": list(dataset.feature_names),
        "sequence_len": int(seq_len),
        "sequence_channels": list(SEQUENCE_CHANNEL_NAMES_V2),
        "quote_filter_stats": quote_stats,
        "splits": {
            "n_fit": int(fit_rows.size),
            "n_val": int(val_rows.size),
            "fit_start_epoch": int(bar_epochs[fit_rows[0]]),
            "fit_end_epoch": int(bar_epochs[fit_rows[-1]]),
            "val_start_epoch": int(bar_epochs[val_rows[0]]) if val_rows.size else None,
            "val_end_epoch": int(bar_epochs[val_rows[-1]]) if val_rows.size else None,
        },
        "rent_time": {
            "models": list(RENT_TIME_MODELS),
            "consensus_weights": fitted["consensus"].weights,
            "consensus_diagnostics": fitted["consensus"].diagnostics,
            "ml_alphas": getattr(fitted["models"].get("ml"), "alphas", {}),
            "ml_diagnostics": getattr(fitted["models"].get("ml"), "diagnostics", {}),
            "neural_alphas": getattr(fitted["models"].get("neural"), "alphas", {}),
            "neural_target_scale": getattr(
                fitted["models"].get("neural"), "target_scale", {}
            ),
            "neural_history": getattr(fitted["models"].get("neural"), "history", []),
            "arm_failures": fitted["failures"],
        },
        "coded_rent": {
            "rare_ending_threshold": int(dataset.meta.get("rare_ending_threshold", 0)),
            "rare_ending_values": int(dataset.meta.get("rare_ending_values", 0)),
            "prior_weight": float(PRIOR_WEIGHT),
            "half_life_days": float(HALF_LIFE_DAYS),
        },
        "baseline_notes": baseline_notes,
        "bubble_leaderboards": bubble_leaderboards,
        "price_leaderboards": price_leaderboards,
        "promotion_gate": promotion_gate,
        "chart_series": chart_series,
        "model_labels": MODEL_LABELS_FA,
        "model_kinds": MODEL_KINDS,
        "timing_seconds": timing,
        "dataset": {
            "offers": dict(offers.meta),
            "rare_ending": {
                "threshold": int(dataset.rare_ending.get("threshold", 0)),
                "n_pre_offers": int(dataset.rare_ending.get("n_pre_offers", 0)),
                "rare_share_pre": dataset.rare_ending.get("rare_share_pre"),
                "fit_epoch": int(dataset.rare_ending.get("fit_epoch", 0)),
            },
        },
    }
    _log(f"benchmark complete in {timing['total']:.1f}s")
    return _jsonable(result)



# ---------------------------------------------------------------------------
# Leaderboard / price / chart helpers
# ---------------------------------------------------------------------------


def _evaluate_bubble_group(
    keys: Sequence[str],
    columns: Mapping[str, int],
    rows_by_key: Mapping[str, np.ndarray],
    targets: Mapping[str, np.ndarray],
    parity: np.ndarray,
    predictions: Mapping[str, np.ndarray],
    models: Sequence[str],
) -> list[dict[str, Any]]:
    """Pooled / per-horizon bubble leaderboard rows (best -> worst)."""

    if not keys:
        return []
    actual = np.concatenate(
        [np.asarray(targets[key])[rows_by_key[key]] for key in keys]
    )
    par = np.concatenate([np.asarray(parity)[rows_by_key[key]] for key in keys])
    rows: list[dict[str, Any]] = []
    for model in models:
        block = np.asarray(predictions[model], dtype=np.float64)
        predicted = np.concatenate(
            [block[rows_by_key[key], columns[key]] for key in keys]
        )
        rows.append({"model": model, **bubble_slice_metrics(actual, predicted, par)})
    return _sorted_leaderboard(rows, key="mae_bps")


def _rows_of(entry: Any) -> np.ndarray:
    """Accept either a bare row array or an ``(rows, mask)`` pair."""

    if isinstance(entry, tuple):
        return np.asarray(entry[0], dtype=np.int64)
    return np.asarray(entry, dtype=np.int64)


def _evaluate_price_group(
    keys: Sequence[str],
    per_key: Mapping[str, Any],
    price_frames: Mapping[str, Mapping[str, Any]],
    models: Sequence[str],
) -> list[dict[str, Any]]:
    """Pooled / per-horizon final price leaderboard rows (best -> worst)."""

    if not keys:
        return []
    rows_by_key = {key: _rows_of(per_key[key]) for key in keys}
    actual = np.concatenate(
        [
            np.asarray(price_frames[key]["actual"], dtype=np.float64)[rows_by_key[key]]
            for key in keys
        ]
    )
    origin = np.concatenate(
        [
            np.asarray(price_frames[key]["origin"], dtype=np.float64)[rows_by_key[key]]
            for key in keys
        ]
    )
    rows: list[dict[str, Any]] = []
    for model in models:
        predicted = np.concatenate(
            [
                np.asarray(price_frames[key]["prices"][model], dtype=np.float64)[
                    rows_by_key[key]
                ]
                for key in keys
            ]
        )
        rows.append({"model": model, **price_slice_metrics(actual, predicted, origin)})
    return _sorted_leaderboard(rows, key="mae_toman")


def _joint_v1_prices(
    horizon: str,
    *,
    post: np.ndarray,
    origin_price: np.ndarray,
    parity: np.ndarray,
    bubble: np.ndarray,
    bubble_delta: np.ndarray,
    overnight: np.ndarray,
    ta: Mapping[str, np.ndarray],
) -> np.ndarray:
    """``Joint V1`` complementary Bubble + TA forecaster (frozen, per row)."""

    out = np.full(origin_price.shape, np.nan, dtype=np.float64)
    regimes = np.asarray(ta["herat_regime"], dtype=np.int64)
    rule = np.asarray(ta["herat_rule"], dtype=np.float64)
    ens = np.asarray(ta["herat_ens"], dtype=np.float64)
    her_lgb = np.asarray(ta["her_lgb"], dtype=np.float64)
    xau_lgb = np.asarray(ta["xau_lgb"], dtype=np.float64)
    breaks = np.asarray(ta["recent_break"], dtype=bool)
    for row in np.asarray(post, dtype=np.int64).tolist():
        if (
            not np.isfinite(origin_price[row])
            or not np.isfinite(parity[row])
            or not np.isfinite(bubble[row])
        ):
            continue
        forecast = compute_complementary_joint_forecast(
            horizon=horizon,
            origin_abshodeh_toman=float(origin_price[row]),
            origin_parity_toman=float(parity[row]),
            start_bubble_bps=float(bubble[row]),
            bubble_pred_change_bps=float(bubble_delta[row]),
            crosses_overnight=bool(overnight[row]),
            herat_rule_bps=float(rule[row]),
            herat_ens_bps=float(ens[row]),
            herat_regime_name=REGIME_NAMES[int(np.clip(regimes[row], 0, 2))],
            recent_break=bool(breaks[row]),
            herat_lgbm_bps=float(her_lgb[row]),
            xau_lgbm_bps=float(xau_lgb[row]),
        )
        out[row] = float(forecast["joint_pred_toman"])
    return out


def _joint_v2_meta_prices(
    dataset: RentTimeV2Dataset,
    key: str,
    *,
    origin_price: np.ndarray,
    returns: np.ndarray,
    val_rows: np.ndarray,
    overnight: np.ndarray,
    bubble_delta: np.ndarray,
    ta: Mapping[str, np.ndarray],
) -> np.ndarray:
    """``Joint V2 Meta``: validation-fitted shrunk linear meta combiner."""

    epochs = np.asarray(dataset.bar_end_epoch, dtype=np.int64)
    maturity = np.asarray(dataset.labels[key].maturity_epoch, dtype=np.int64)
    clock = compute_causal_clock_prior(
        epochs,
        np.nan_to_num(np.asarray(returns, dtype=np.float64), nan=0.0),
        np.where(maturity > 0, maturity, np.iinfo(np.int64).max),
        half_life_days=float(HALF_LIFE_DAYS),
        prior_weight=float(PRIOR_WEIGHT),
    )
    matrix = np.nan_to_num(
        np.column_stack(
            [
                np.asarray(bubble_delta, dtype=np.float64),
                np.asarray(ta["herat_rule"], dtype=np.float64),
                np.asarray(ta["her_lgb"], dtype=np.float64),
                np.asarray(ta["xau_lgb"], dtype=np.float64),
                clock,
            ]
        ),
        nan=0.0,
        posinf=0.0,
        neginf=0.0,
    )
    weights: dict[str, list[float]] = {
        "intraday": [1.0, 0.0, 0.0, 0.0, 0.0],
        "overnight": [1.0, 0.0, 0.0, 0.0, 0.0],
    }
    idx = np.asarray(val_rows, dtype=np.int64)
    y = np.asarray(returns, dtype=np.float64)
    usable = idx[np.isfinite(y[idx])] if idx.size else idx
    if usable.size:
        for session, selector in (
            ("intraday", ~overnight[usable]),
            ("overnight", overnight[usable]),
        ):
            chosen = usable[selector]
            if chosen.size < 15:
                continue
            solved = _solve_shrunk_mae_weights(
                matrix[chosen], y[chosen], min_weight_sum=0.0
            )
            weights[session] = [float(value) for value in solved]
    w_in = np.asarray(weights["intraday"], dtype=np.float64)
    w_ov = np.asarray(weights["overnight"], dtype=np.float64)
    predicted_return = np.where(
        np.asarray(overnight, dtype=bool), matrix @ w_ov, matrix @ w_in
    )
    return origin_price * np.exp(predicted_return / BPS)


def _chart_series(
    dataset: RentTimeV2Dataset,
    *,
    price_frames: Mapping[str, Mapping[str, Any]],
    bubble_preds: Mapping[str, np.ndarray],
    bubble_models: Sequence[str],
    price_models: Sequence[str],
    keys: Sequence[str],
    price_keys: Sequence[str],
    post: np.ndarray,
    bubble_leaderboards: Mapping[str, Any],
    price_leaderboards: Mapping[str, Any],
    bubble_pooled_key: str,
    price_pooled_key: str,
) -> dict[str, Any]:
    """Compact aligned OOS series for the 10-day dashboard (every model)."""

    rows = np.asarray(post, dtype=np.int64)
    epochs = np.asarray(dataset.bar_end_epoch, dtype=np.int64)
    calendar = tehran_calendar_fields(epochs)
    bubble_skill = {
        row.get("model"): row.get("skill_pct")
        for row in (bubble_leaderboards.get(bubble_pooled_key) or [])
    }
    price_skill = {
        row.get("model"): row.get("skill_pct")
        for row in (price_leaderboards.get(price_pooled_key) or [])
    }
    model_meta: dict[str, Any] = {}
    for model in bubble_models:
        model_meta[model] = {
            "label_fa": MODEL_LABELS_FA.get(model, model),
            "kind": MODEL_KINDS.get(model, "single"),
            "skill_pct": bubble_skill.get(model),
            "bubble_skill_pct": bubble_skill.get(model),
            "price_skill_pct": price_skill.get(model),
            "skill_scope": "bubble",
            "bubble_horizons": list(keys),
            "price_horizons": [key for key in price_keys if key in price_frames],
        }
    for model in price_models:
        entry = model_meta.setdefault(
            model,
            {
                "label_fa": MODEL_LABELS_FA.get(model, model),
                "kind": MODEL_KINDS.get(model, "combined"),
                "skill_pct": price_skill.get(model),
                "bubble_skill_pct": None,
                "price_skill_pct": price_skill.get(model),
                "skill_scope": "price",
                "bubble_horizons": [],
                "price_horizons": [],
            },
        )
        entry["price_horizons"] = [key for key in price_keys if key in price_frames]
        if model in price_skill:
            entry["price_skill_pct"] = price_skill.get(model)
            if entry.get("skill_pct") is None:
                entry["skill_pct"] = price_skill.get(model)
                entry["skill_scope"] = "price"

    bubble_block: dict[str, Any] = {}
    for key in keys:
        column = dataset.horizons.index(key)
        bubble_block[key] = {
            "minutes": int(dataset.horizon_minutes.get(key, 30)),
            "actual": np.asarray(dataset.targets[key], dtype=np.float64)[rows].tolist(),
            "models": {
                model: np.asarray(bubble_preds[model], dtype=np.float64)[rows, column]
                .astype(float)
                .tolist()
                for model in bubble_models
            },
        }
    price_block: dict[str, Any] = {}
    for key in price_keys:
        frame = price_frames.get(key)
        if not frame:
            continue
        price_block[key] = {
            "minutes": int(dataset.horizon_minutes.get(key, 60)),
            "actual": np.asarray(frame["actual"], dtype=np.float64)[rows].tolist(),
            "models": {
                model: np.asarray(frame["prices"][model], dtype=np.float64)[rows].tolist()
                for model in price_models
                if model in frame["prices"]
            },
        }
    return {
        "epochs": epochs[rows].astype(int).tolist(),
        "jalali_dates": [str(value) for value in calendar["jalali_date"][rows]],
        "times": [str(value) for value in calendar["tehran_time"][rows]],
        "weekdays": np.asarray(calendar["tehran_weekday"], dtype=np.int64)[rows].tolist(),
        "hours": np.asarray(calendar["tehran_hour"], dtype=np.int64)[rows].tolist(),
        "jalali_day": np.asarray(calendar["jalali_day"], dtype=np.int64)[rows].tolist(),
        "bubble": bubble_block,
        "price": price_block,
        "model_meta": model_meta,
        "bubble_horizons": list(keys),
        "price_horizons": [key for key in price_keys if key in price_block],
        "model_labels": MODEL_LABELS_FA,
        "model_kinds": MODEL_KINDS,
        "weekday_labels": list(WEEKDAY_NAMES_FA),
    }

