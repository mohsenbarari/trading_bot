"""Causal offer-by-offer coded-rent (``رانت``) and Tehran-time stream dataset.

This module is a *pure research helper* for the isolated 10-day offer-rent-time
study.  It mirrors the causality contract of
:mod:`core.market_intelligence.bubble_lab_tape` and never touches the live
pipeline, the Shadow bundles or any production database.

Design contract
---------------
* **Offer-by-offer.**  Every rolling count, streak, duplicate burst and
  inter-offer delta only looks at offers with ``occurred_epoch <= t``;
  ``source_sequence`` breaks same-second ties, so a snapshot replay of the same
  slice always yields the same rows.
* **Raw offer preservation.**  ``quality_state == "REJECTED"`` rows are dropped
  from the feature stream, but ``is_conditional`` offers and the physical /
  swim / reverse / today bursts stay visible as coded-rent signals.
* **Clean spot labelling.**  The bubble reference and the forward ``H30`` /
  ``H60`` / ``H240`` trading-minute targets are anchored exclusively on
  causally despiked ``is_spot`` offers (``PAPER_NORMAL`` + ``TOMORROW``).
* **Frozen mining.**  :func:`fit_rent_time_mining` learns the coded-rent
  fingerprints and the empirical Tehran-time priors strictly on a pre-cutoff
  training fold; :func:`apply_rent_time_mining` then applies them frozen.

Coded-rent definition used everywhere below: the exact Toman leftover of the
offer price modulo ``100_000``, ``50_000``, ``10_000``, ``5_000``, ``1_000`` and
``100``, plus the streak / duplicate / burst structure of the offer tape.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
import math
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np

from core.market_intelligence.bubble_lab_calendar import (
    BPS,
    SESSION_CLOSE_HOUR,
    SESSION_OPEN_HOUR,
    TEHRAN_TZ,
    TRADING_MINUTES_PER_DAY,
    advance_trading_time,
)
from core.market_intelligence.bubble_lab_tape import (
    OTHER_SUBMARKET,
    SUBMARKET_CODES,
    asof_quote,
    causal_despike_offers,
    load_offer_frame,
    load_quote_grids,
    parity_price_toman,
)
from core.market_intelligence.bubble_shadow_dashboard_reader import (
    _gregorian_to_jalali,
)

RENT_MODS: tuple[tuple[str, int], ...] = (
    ("100k", 100_000),
    ("50k", 50_000),
    ("10k", 10_000),
    ("5k", 5_000),
    ("1k", 1_000),
    ("100", 100),
)
RENT_MOD_NAMES: tuple[str, ...] = tuple(name for name, _ in RENT_MODS)

DEFAULT_SEQ_LEN = 48
DEFAULT_HORIZON_MINUTES: tuple[int, ...] = (30, 60, 240)
DEFAULT_STEP_MINUTES = 1
DEFAULT_MAX_IDLE_SECONDS = 1_800
DEFAULT_EMBARGO_SECONDS = 4 * 3_600
DEFAULT_CUTOFF_DAYS = 10

# --- sequence vocabularies (the padding id is always the last entry) --------
SUBMARKET_VOCAB = 8
PAD_SUBMARKET_ID = 7
SIDE_VOCAB = 3
PAD_SIDE_ID = 0
QTY_VOCAB = 5
PAD_QTY_ID = 0
COND_VOCAB = 3
PAD_COND_ID = 0
ENDING_VOCAB = 11
PAD_ENDING_ID = 10
GAP_VOCAB = 7
PAD_GAP_ID = 6
SEQ_CONT_CHANNELS = 12
SEQ_ID_NAMES: tuple[str, ...] = (
    "submarket",
    "side",
    "quantity",
    "conditional",
    "coded_ending",
    "time_gap",
)


def horizon_key(minutes: int | float) -> str:
    """Canonical horizon label (``30 -> "H30"``)."""

    return f"H{int(minutes)}"


def horizon_labels(minutes: Sequence[int] | Sequence[str]) -> tuple[str, ...]:
    return tuple(horizon_key(m) for m in minutes)


def _column(table: Any, name: str) -> np.ndarray:
    return table.column(name).to_numpy(zero_copy_only=False)


def _prefix_sum(values: np.ndarray) -> np.ndarray:
    arr = np.nan_to_num(np.asarray(values, dtype=np.float64), nan=0.0)
    return np.concatenate([[0.0], np.cumsum(arr)])


def _window_sum(
    offer_times: np.ndarray,
    prefix: np.ndarray,
    query_times: np.ndarray,
    window_seconds: float,
) -> np.ndarray:
    """Sum of an offer-level series over ``(q - window, q]`` for every query."""

    times = np.asarray(offer_times, dtype=np.float64)
    query = np.asarray(query_times, dtype=np.float64)
    if times.size == 0:
        return np.zeros(query.size, dtype=np.float64)
    lo = np.searchsorted(times, query - float(window_seconds), side="right")
    hi = np.searchsorted(times, query, side="right")
    return prefix[hi] - prefix[lo]


def _streak(values: np.ndarray) -> np.ndarray:
    """Consecutive run length of an identical value in arrival order."""

    arr = np.asarray(values)
    n = int(arr.size)
    if n == 0:
        return np.zeros(0, dtype=np.float32)
    change = np.ones(n, dtype=bool)
    change[1:] = arr[1:] != arr[:-1]
    group = np.cumsum(change) - 1
    starts = np.searchsorted(group, group, side="left")
    return (np.arange(n, dtype=np.int64) - starts + 1).astype(np.float32)


def _duplicate_window_counts(
    times: np.ndarray,
    keys: np.ndarray,
    windows: Sequence[int],
) -> dict[str, np.ndarray]:
    """Count of identical offers (same key) inside ``(t - window, t]``."""

    n = int(times.size)
    out = {f"dup_{int(w)}s": np.zeros(n, dtype=np.float32) for w in windows}
    if n == 0:
        return out
    _, inverse = np.unique(np.asarray(keys), axis=0, return_inverse=True)
    inverse = np.asarray(inverse, dtype=np.int64).reshape(-1)
    t_min = float(np.min(times))
    t_off = (np.asarray(times, dtype=np.float64) - t_min).astype(np.int64)
    order = np.lexsort((t_off, inverse))
    grp = inverse[order]
    toff = t_off[order]
    composite = (grp << 41) | toff.astype(np.int64)
    positions = np.arange(n, dtype=np.int64)
    group_start = np.searchsorted(grp, grp, side="left")
    for window in windows:
        # First index in the group whose arrival is strictly newer than t - window.
        lower = np.searchsorted(
            composite, composite - int(window), side="right"
        )
        lower = np.clip(lower, group_start, positions + 1)
        counts = positions - lower + 1
        np.clip(counts, 0, None, out=counts)
        bucket = np.zeros(n, dtype=np.float32)
        bucket[order] = counts.astype(np.float32)
        out[f"dup_{int(window)}s"] = bucket
    return out


@dataclass
class OfferRentStream:
    """Chronological raw offer stream with the clean spot reference resolved."""

    occurred_epoch: np.ndarray
    effective_known_epoch: np.ndarray
    source_sequence: np.ndarray
    submarket_code: np.ndarray
    side_sign: np.ndarray
    clean_price_toman: np.ndarray
    quantity: np.ndarray
    is_spot: np.ndarray
    is_conditional: np.ndarray
    despike_status: np.ndarray
    trade_form: np.ndarray
    settlement: np.ndarray
    parity_toman: np.ndarray
    offer_bubble_bps: np.ndarray
    rent_mods: dict[str, np.ndarray]
    features: dict[str, np.ndarray] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)

    def __len__(self) -> int:
        return int(self.occurred_epoch.size)

    @property
    def spot_mask(self) -> np.ndarray:
        return self.is_spot & np.isfinite(self.offer_bubble_bps)

    @property
    def spot_times(self) -> np.ndarray:
        return np.asarray(self.occurred_epoch[self.spot_mask], dtype=np.float64)

    @property
    def spot_bubble_bps(self) -> np.ndarray:
        return np.asarray(self.offer_bubble_bps[self.spot_mask], dtype=np.float64)

    @property
    def spot_price_toman(self) -> np.ndarray:
        return np.asarray(self.clean_price_toman[self.spot_mask], dtype=np.float64)


def load_offer_stream(
    offers_parquet: str | Path,
    quotes_parquet: str | Path,
    *,
    start_epoch: float | None = None,
    max_offers: int | None = None,
) -> OfferRentStream:
    """Load the merged archive+tail offers as one causal offer stream.

    ``quality_state == "REJECTED"`` rows are dropped, the remaining rows are put
    in strict ``(occurred_epoch, source_sequence)`` arrival order, the spot book
    is causally despiked and the melted-gold parity is joined with a strict
    ``ASOF`` on ``max(occurred, available, persisted)``.
    """

    table = load_offer_frame(
        offers_parquet, start_epoch=start_epoch, max_offers=max_offers
    )
    if table.num_rows == 0:
        raise ValueError("no offers matched the requested window")

    occurred = _column(table, "occurred_epoch").astype(np.float64)
    available = _column(table, "available_epoch").astype(np.float64)
    persisted = _column(table, "persisted_epoch").astype(np.float64)
    sequence = _column(table, "source_sequence").astype(np.int64)
    trade_form = _column(table, "trade_form").astype(object)
    settlement = _column(table, "settlement").astype(object)
    side = _column(table, "side").astype(object)
    raw_price = _column(table, "raw_price_toman").astype(np.float64)
    quantity = _column(table, "quantity").astype(np.float64)
    eligible = _column(table, "is_ml_spot_eligible").astype(bool)
    conditional = _column(table, "is_conditional").astype(bool)
    quality = _column(table, "quality_state").astype(object)

    rejected = np.asarray(
        [str(q or "").strip().upper() == "REJECTED" for q in quality], dtype=bool
    )
    keep = ~rejected
    occurred = occurred[keep]
    available = available[keep]
    persisted = persisted[keep]
    sequence = sequence[keep]
    trade_form = trade_form[keep]
    settlement = settlement[keep]
    side = side[keep]
    raw_price = raw_price[keep]
    quantity = quantity[keep]
    eligible = eligible[keep]
    conditional = conditional[keep]

    order = np.lexsort((sequence, occurred))
    occurred = occurred[order]
    available = available[order]
    persisted = persisted[order]
    sequence = sequence[order]
    trade_form = trade_form[order]
    settlement = settlement[order]
    side = side[order]
    raw_price = raw_price[order]
    quantity = quantity[order]
    eligible = eligible[order]
    conditional = conditional[order]

    known = np.maximum(np.maximum(occurred, available), persisted)
    submarket = np.full(occurred.size, OTHER_SUBMARKET, dtype=np.int8)
    for key, code in SUBMARKET_CODES.items():
        submarket[(trade_form == key[0]) & (settlement == key[1])] = code
    side_sign = np.where(side == "BUY", 1, np.where(side == "SELL", -1, 0)).astype(
        np.int8
    )

    clean_in = raw_price.copy()
    clean_in[~np.isfinite(clean_in) | (clean_in <= 0.0)] = np.nan
    spot_mask_in = (
        eligible
        & (~conditional)
        & (trade_form == "PAPER_NORMAL")
        & (settlement == "TOMORROW")
        & np.isfinite(clean_in)
    )
    price_after, despike_status = causal_despike_offers(
        occurred, submarket, clean_in, spot_mask_in
    )
    price_after = np.where(
        np.isfinite(price_after) & (price_after > 0.0), price_after, np.nan
    )

    quote_grid, _ = load_quote_grids(
        quotes_parquet,
        start_epoch=(float(occurred[0]) - 2 * 86_400.0) if occurred.size else None,
    )
    xau, _ = asof_quote(quote_grid["XAUUSD"], known)
    paxg, _ = asof_quote(quote_grid["PAXG"], known)
    gold_usd = np.where(np.isfinite(xau), xau, paxg)
    today, _ = asof_quote(quote_grid["HERAT_TODAY"], known)
    tomorrow, _ = asof_quote(quote_grid["HERAT_TOMORROW"], known)
    unspecified, _ = asof_quote(quote_grid["HERAT_UNSPECIFIED"], known)
    herat = np.where(
        np.isfinite(today) & (~np.isfinite(tomorrow) | (today > tomorrow)),
        today,
        np.where(np.isfinite(tomorrow), tomorrow, unspecified),
    )
    parity = np.asarray(
        [parity_price_toman(float(g), float(h)) for g, h in zip(gold_usd, herat)],
        dtype=np.float64,
    )
    bubble = np.full(occurred.size, np.nan, dtype=np.float64)
    ok = np.isfinite(parity) & (parity > 0.0) & np.isfinite(price_after)
    bubble[ok] = BPS * np.log(price_after[ok] / parity[ok])
    is_spot = spot_mask_in & np.isfinite(price_after) & np.isfinite(bubble)

    price_int = np.where(np.isfinite(price_after), np.rint(price_after), 0.0).astype(
        np.int64
    )
    rent_mods: dict[str, np.ndarray] = {}
    for name, modulus in RENT_MODS:
        rent_mods[name] = np.where(price_int > 0, price_int % modulus, -1).astype(
            np.int64
        )

    stream = OfferRentStream(
        occurred_epoch=occurred,
        effective_known_epoch=known,
        source_sequence=sequence,
        submarket_code=submarket,
        side_sign=side_sign,
        clean_price_toman=price_after,
        quantity=quantity,
        is_spot=is_spot,
        is_conditional=conditional,
        despike_status=despike_status,
        trade_form=trade_form,
        settlement=settlement,
        parity_toman=parity,
        offer_bubble_bps=bubble,
        rent_mods=rent_mods,
        meta={
            "rows_in_parquet": int(table.num_rows),
            "rows_after_quality_filter": int(occurred.size),
            "rejected_rows": int(np.count_nonzero(rejected)),
            "conditional_rows": int(np.count_nonzero(conditional)),
            "spot_rows": int(np.count_nonzero(is_spot)),
            "despike_corrected": int(np.count_nonzero(despike_status == 1)),
            "despike_quarantined": int(np.count_nonzero(despike_status == 2)),
            "first_occurred_epoch": int(occurred[0]) if occurred.size else 0,
            "last_occurred_epoch": int(occurred[-1]) if occurred.size else 0,
        },
    )
    stream.features = build_offer_state_features(stream)
    return stream


OFFER_FEATURE_NAMES: tuple[str, ...] = (
    "dt_prev_s",
    "price_gap_bps",
    "same_sec_cluster_size",
    "velocity_10s",
    "velocity_60s",
    "velocity_300s",
    "ofi_count_15s",
    "ofi_count_60s",
    "ofi_count_300s",
    "ofi_count_900s",
    "ofi_qty_15s",
    "ofi_qty_60s",
    "ofi_qty_300s",
    "ofi_qty_900s",
    "same_side_streak",
    "same_price_streak",
    "same_qty_streak",
    "same_ending_streak",
    "same_submarket_streak",
    "dup_1s",
    "dup_5s",
    "dup_15s",
    "dup_60s",
    "dup_300s",
    "bubble_vs_spot_bps",
    "is_round_100k",
    "is_round_50k",
    "is_round_10k",
    "is_round_5k",
    "is_round_1k",
    "is_round_100",
)
DUP_WINDOWS: tuple[int, ...] = (1, 5, 15, 60, 300)
FLOW_WINDOWS: tuple[int, ...] = (10, 60, 300, 900)


def build_offer_state_features(stream: OfferRentStream) -> dict[str, np.ndarray]:
    """Second-by-second micro-state, streak and coded-ending offer features.

    Every value at offer ``i`` depends only on offers ``0..i`` in strict
    ``(occurred_epoch, source_sequence)`` order, so mutating any later offer can
    never change an earlier row.
    """

    times = np.asarray(stream.occurred_epoch, dtype=np.float64)
    n = int(times.size)
    price = np.asarray(stream.clean_price_toman, dtype=np.float64)
    submarket = np.asarray(stream.submarket_code, dtype=np.int64)
    side = np.asarray(stream.side_sign, dtype=np.int64)
    quantity = np.asarray(stream.quantity, dtype=np.float64)
    price_int = np.where(np.isfinite(price), np.rint(price), 0.0).astype(np.int64)
    finite_price = np.isfinite(price) & (price > 0.0)

    feats: dict[str, np.ndarray] = {}

    # --- inter-arrival gap and price gap inside the same submarket ----------
    dt_prev = np.full(n, np.nan, dtype=np.float32)
    gap_bps = np.zeros(n, dtype=np.float32)
    if n:
        order = np.lexsort((times, submarket))
        t_sorted = times[order]
        p_sorted = price[order]
        sub_sorted = submarket[order]
        delta = np.diff(t_sorted)
        new_group = sub_sorted[1:] != sub_sorted[:-1]
        gaps = np.where(new_group, np.nan, delta)
        dt_prev[order[1:]] = gaps.astype(np.float32)
        both = (
            np.isfinite(p_sorted[1:])
            & np.isfinite(p_sorted[:-1])
            & (p_sorted[1:] > 0.0)
            & (p_sorted[:-1] > 0.0)
            & (~new_group)
        )
        rel = np.zeros(max(n - 1, 0), dtype=np.float64)
        rel[both] = BPS * np.log(p_sorted[1:][both] / p_sorted[:-1][both])
        gap_bps[order[1:]] = np.clip(rel, -2_000.0, 2_000.0).astype(np.float32)
    feats["dt_prev_s"] = dt_prev
    feats["price_gap_bps"] = gap_bps

    # --- same-second cluster size ------------------------------------------
    cluster = np.zeros(n, dtype=np.float32)
    if n:
        occurred_sec = np.rint(times).astype(np.int64)
        change = np.ones(n, dtype=bool)
        change[1:] = occurred_sec[1:] != occurred_sec[:-1]
        group = np.cumsum(change) - 1
        counts = np.bincount(group).astype(np.float32)
        cluster = counts[group]
    feats["same_sec_cluster_size"] = cluster

    # --- offer velocity ----------------------------------------------------
    total_prefix = _prefix_sum(np.ones(n, dtype=np.float64))
    for window in (10, 60, 300):
        feats[f"velocity_{window}s"] = _window_sum(
            times, total_prefix, times, float(window)
        ).astype(np.float32)

    # --- signed flow imbalance (count and quantity) ------------------------
    count_prefix = _prefix_sum(side)
    qty_prefix = _prefix_sum(side * np.nan_to_num(quantity, nan=0.0))
    for window in FLOW_WINDOWS:
        counts = _window_sum(times, total_prefix, times, float(window))
        signed = _window_sum(times, count_prefix, times, float(window))
        signed_qty = _window_sum(times, qty_prefix, times, float(window))
        safe = np.maximum(counts, 1.0)
        feats[f"ofi_count_{window}s"] = np.where(
            counts > 0.0, signed / safe, 0.0
        ).astype(np.float32)
        feats[f"ofi_qty_{window}s"] = np.where(
            counts > 0.0, signed_qty / safe, 0.0
        ).astype(np.float32)

    # --- consecutive identical-offer streaks -------------------------------
    feats["same_side_streak"] = _streak(side)
    feats["same_price_streak"] = _streak(price_int)
    feats["same_qty_streak"] = _streak(
        np.rint(np.nan_to_num(quantity)).astype(np.int64)
    )
    feats["same_ending_streak"] = _streak(
        np.asarray(stream.rent_mods["10k"], dtype=np.int64)
    )
    feats["same_submarket_streak"] = _streak(submarket)

    # --- exact duplicate offer bursts --------------------------------------
    dup_keys = np.column_stack(
        [
            submarket,
            side,
            price_int,
            np.rint(np.nan_to_num(quantity)).astype(np.int64),
        ]
    )
    feats.update(_duplicate_window_counts(times, dup_keys, DUP_WINDOWS))

    # --- bubble distance against the clean spot anchor ---------------------
    bubble = np.asarray(stream.offer_bubble_bps, dtype=np.float64)
    spot_times = times[stream.spot_mask]
    spot_bubble = bubble[stream.spot_mask]
    bubble_vs_spot = np.zeros(n, dtype=np.float32)
    if spot_times.size:
        idx = np.searchsorted(spot_times, times, side="right") - 1
        valid = idx >= 0
        safe = np.clip(idx, 0, spot_times.size - 1)
        diff = bubble - spot_bubble[safe]
        bubble_vs_spot = np.where(
            valid & np.isfinite(diff), np.clip(diff, -2_000.0, 2_000.0), 0.0
        ).astype(np.float32)
    feats["bubble_vs_spot_bps"] = bubble_vs_spot

    # --- coded (rent) round-ending flags -----------------------------------
    for name, _modulus in RENT_MODS:
        values = np.asarray(stream.rent_mods[name], dtype=np.int64)
        feats[f"is_round_{name}"] = ((values == 0) & finite_price).astype(np.float32)

    return feats


TEHRAN_FEATURE_NAMES: tuple[str, ...] = (
    "tehran_hour",
    "tehran_minute",
    "tehran_sec_of_day",
    "tehran_hour_sin",
    "tehran_hour_cos",
    "tehran_minute_sin",
    "tehran_minute_cos",
    "tehran_weekday",
    "tehran_weekday_sin",
    "tehran_weekday_cos",
    "jalali_month",
    "jalali_day",
    "month_phase_early",
    "month_phase_mid",
    "month_phase_late",
    "tehran_session_progress",
    "tehran_minutes_to_close",
)


def tehran_calendar_fields(epochs: np.ndarray) -> dict[str, np.ndarray]:
    """Exact ``Asia/Tehran`` clock, weekday and Jalali calendar arrays."""

    epoch_arr = np.asarray(epochs, dtype=np.int64)
    n = int(epoch_arr.size)
    hour = np.zeros(n, dtype=np.int64)
    minute = np.zeros(n, dtype=np.int64)
    second = np.zeros(n, dtype=np.int64)
    weekday = np.zeros(n, dtype=np.int64)
    jy = np.zeros(n, dtype=np.int64)
    jm = np.zeros(n, dtype=np.int64)
    jd = np.zeros(n, dtype=np.int64)
    iso_date: list[str] = []
    time_str: list[str] = []
    jalali_str: list[str] = []
    for i, epoch in enumerate(epoch_arr.tolist()):
        dt = datetime.fromtimestamp(int(epoch), tz=TEHRAN_TZ)
        hour[i] = dt.hour
        minute[i] = dt.minute
        second[i] = dt.second
        # Saturday == 0 .. Friday == 6 (Iranian week start).
        weekday[i] = (dt.weekday() + 2) % 7
        gy, gm, gd = _gregorian_to_jalali(dt.year, dt.month, dt.day)
        jy[i], jm[i], jd[i] = gy, gm, gd
        iso_date.append(dt.strftime("%Y-%m-%d"))
        time_str.append(dt.strftime("%H:%M:%S"))
        jalali_str.append(f"{gy:04d}/{gm:02d}/{gd:02d}")
    hour_f = hour.astype(np.float64)
    minute_f = minute.astype(np.float64)
    weekday_f = weekday.astype(np.float64)
    minute_of_day = hour_f * 60.0 + minute_f + second / 60.0
    day_frac = minute_of_day / 1440.0
    week_frac = (weekday_f + day_frac) / 7.0
    phase_early = (jd <= 10).astype(np.float64)
    phase_mid = ((jd > 10) & (jd <= 20)).astype(np.float64)
    phase_late = (jd > 20).astype(np.float64)
    session_progress = np.clip(
        (minute_of_day - SESSION_OPEN_HOUR * 60.0)
        / float(TRADING_MINUTES_PER_DAY),
        0.0,
        1.0,
    )
    minutes_to_close = np.clip(
        SESSION_CLOSE_HOUR * 60.0 - minute_of_day, 0.0, float(TRADING_MINUTES_PER_DAY)
    )
    return {
        "epoch": epoch_arr,
        "tehran_hour": hour,
        "tehran_minute": minute,
        "tehran_second": second,
        "tehran_sec_of_day": hour * 3_600 + minute * 60 + second,
        "tehran_minute_of_day": minute_of_day,
        "tehran_weekday": weekday,
        "jalali_year": jy,
        "jalali_month": jm,
        "jalali_day": jd,
        "hour_sin": np.sin(2.0 * math.pi * minute_of_day / 1440.0),
        "hour_cos": np.cos(2.0 * math.pi * minute_of_day / 1440.0),
        "weekday_sin": np.sin(2.0 * math.pi * week_frac),
        "weekday_cos": np.cos(2.0 * math.pi * week_frac),
        "month_phase_early": phase_early,
        "month_phase_mid": phase_mid,
        "month_phase_late": phase_late,
        "session_progress": session_progress,
        "minutes_to_close": minutes_to_close,
        "iso_date": np.asarray(iso_date, dtype=object),
        "tehran_time": np.asarray(time_str, dtype=object),
        "jalali_date": np.asarray(jalali_str, dtype=object),
    }


def build_session_grid(
    start_epoch: float,
    end_epoch: float,
    *,
    step_minutes: int = DEFAULT_STEP_MINUTES,
) -> np.ndarray:
    """Every ``step_minutes`` boundary of the Tehran ``[09:00, 22:00)`` session."""

    step = max(int(step_minutes), 1)
    start = int(start_epoch)
    end = int(end_epoch)
    if end <= start:
        return np.empty(0, dtype=np.int64)
    cursor = datetime.fromtimestamp(start, tz=TEHRAN_TZ).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    last_day = datetime.fromtimestamp(end, tz=TEHRAN_TZ).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    stamps: list[int] = []
    while cursor <= last_day:
        open_dt = cursor.replace(hour=SESSION_OPEN_HOUR)
        for offset in range(0, TRADING_MINUTES_PER_DAY, step):
            moment = int((open_dt + timedelta(minutes=offset)).timestamp())
            if start <= moment <= end:
                stamps.append(moment)
        cursor = cursor + timedelta(days=1)
    return np.asarray(stamps, dtype=np.int64)


def _rolling_mean_std(values: np.ndarray, window: int) -> tuple[np.ndarray, np.ndarray]:
    """Trailing mean / std over the previous ``window`` grid rows (causal)."""

    arr = np.nan_to_num(np.asarray(values, dtype=np.float64), nan=0.0)
    n = int(arr.size)
    if n == 0:
        return np.zeros(0), np.zeros(0)
    width = max(int(window), 1)
    index = np.arange(n, dtype=np.int64)
    lower = np.maximum(0, index - width + 1)
    count = (index - lower + 1).astype(np.float64)
    csum = np.concatenate([[0.0], np.cumsum(arr)])
    csum2 = np.concatenate([[0.0], np.cumsum(arr * arr)])
    total = csum[index + 1] - csum[lower]
    total2 = csum2[index + 1] - csum2[lower]
    mean = total / count
    variance = (total2 - total * mean) / np.maximum(count - 1.0, 1.0)
    return mean, np.sqrt(np.clip(variance, 0.0, None))


def _lag(values: np.ndarray, rows: int) -> np.ndarray:
    """``values[i - rows]`` with ``values[0]`` carried for the warm-up prefix."""

    arr = np.asarray(values, dtype=np.float64)
    n = int(arr.size)
    lag = max(int(rows), 1)
    out = np.empty(n, dtype=np.float64)
    if n == 0:
        return out
    out[:lag] = arr[0]
    if n > lag:
        out[lag:] = arr[:-lag]
    return out


@dataclass
class OfferRentTimeDataset:
    """Minute-by-minute causal decision dataset over the raw offer stream."""

    grid_epoch: np.ndarray
    X: np.ndarray
    feature_names: tuple[str, ...]
    tehran: dict[str, np.ndarray]
    spot_bubble_bps: np.ndarray
    spot_price_toman: np.ndarray
    parity_toman: np.ndarray
    horizon_minutes: tuple[int, ...]
    horizons: tuple[str, ...]
    targets: dict[str, dict[str, np.ndarray]]
    seq_index: np.ndarray
    last_offer_index: np.ndarray
    stream: OfferRentStream
    offer_features: dict[str, np.ndarray]
    step_minutes: int = DEFAULT_STEP_MINUTES
    sequence_len: int = DEFAULT_SEQ_LEN
    meta: dict[str, Any] = field(default_factory=dict)
    mining: Any = None

    def __len__(self) -> int:
        return int(self.grid_epoch.size)

    @property
    def n_rows(self) -> int:
        return int(self.grid_epoch.size)

    @property
    def n_features(self) -> int:
        return int(self.X.shape[1])

    # -- causal masks ------------------------------------------------------
    def eligible_mask(self, cutoff_epoch: int, embargo_seconds: int) -> np.ndarray:
        """Rows strictly before ``cutoff - embargo`` (no forward-maturity check)."""

        limit = int(cutoff_epoch) - int(embargo_seconds)
        return np.asarray(self.grid_epoch, dtype=np.int64) < limit

    def train_mask(
        self,
        cutoff_epoch: int,
        embargo_seconds: int = DEFAULT_EMBARGO_SECONDS,
        horizon: str | None = None,
    ) -> np.ndarray:
        """Pre-cutoff rows whose forward label matured before the cutoff."""

        mask = self.eligible_mask(cutoff_epoch, embargo_seconds)
        keys = (horizon,) if horizon is not None else self.horizons
        for key in keys:
            maturity = self.targets[key]["maturity_epoch"]
            valid = (maturity > 0) & (maturity <= int(cutoff_epoch))
            mask = mask & valid
        return mask

    def eval_mask(self, cutoff_epoch: int, horizon: str | None = None) -> np.ndarray:
        """Strictly post-cutoff rows with a resolved forward label."""

        after = np.asarray(self.grid_epoch, dtype=np.int64) > int(cutoff_epoch)
        keys = (horizon,) if horizon is not None else self.horizons
        mask = after
        for key in keys:
            maturity = self.targets[key]["maturity_epoch"]
            mask = mask & (maturity > 0)
        return mask


def _spot_anchor(
    spot_times: np.ndarray, query: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """Index of the last spot anchor at or before each query (``-1`` = none)."""

    if spot_times.size == 0:
        return np.full(query.size, -1, dtype=np.int64), np.zeros(query.size, dtype=bool)
    idx = np.searchsorted(spot_times, query, side="right") - 1
    return idx.astype(np.int64), idx >= 0


def build_offer_rent_time_dataset(
    stream: OfferRentStream,
    *,
    step_minutes: int = DEFAULT_STEP_MINUTES,
    horizons: Sequence[int] = DEFAULT_HORIZON_MINUTES,
    seq_len: int = DEFAULT_SEQ_LEN,
    start_epoch: float | None = None,
    end_epoch: float | None = None,
    max_idle_seconds: int = DEFAULT_MAX_IDLE_SECONDS,
) -> OfferRentTimeDataset:
    """Build the minute grid, causal features, offer windows and H-labels."""

    times = np.asarray(stream.occurred_epoch, dtype=np.float64)
    n_offers = int(times.size)
    if n_offers < 2:
        raise ValueError("the offer stream needs at least two rows")
    horizon_minutes = tuple(int(m) for m in horizons)
    if not horizon_minutes:
        raise ValueError("at least one horizon is required")
    keys = horizon_labels(horizon_minutes)
    step = max(int(step_minutes), 1)
    seq_length = max(int(seq_len), 1)

    start = float(start_epoch) if start_epoch is not None else float(times[0])
    end = float(end_epoch) if end_epoch is not None else float(times[-1])
    grid = build_session_grid(start, end, step_minutes=step)
    if grid.size == 0:
        raise ValueError("empty trading-minute grid for the requested window")
    n_grid_raw = int(grid.size)
    grid_f = grid.astype(np.float64)
    stop = np.searchsorted(times, grid_f, side="right")
    last = stop - 1
    alive = last >= 0
    safe_last = np.clip(last, 0, n_offers - 1)
    fresh = alive & ((grid_f - times[safe_last]) <= float(max_idle_seconds))
    keep = alive & fresh
    if not np.any(keep):
        raise ValueError("no grid row has a fresh offer")
    grid = np.ascontiguousarray(grid[keep])
    grid_f = grid.astype(np.float64)
    stop = np.ascontiguousarray(stop[keep])
    last = np.ascontiguousarray(last[keep])
    n = int(grid.size)

    tehran = tehran_calendar_fields(grid)

    bubble = np.asarray(stream.offer_bubble_bps, dtype=np.float64)
    price = np.asarray(stream.clean_price_toman, dtype=np.float64)
    parity = np.asarray(stream.parity_toman, dtype=np.float64)
    spot_times = times[stream.spot_mask]
    spot_bubble = bubble[stream.spot_mask]
    spot_price = price[stream.spot_mask]
    spot_parity = parity[stream.spot_mask]
    anchor_idx, anchor_ok = _spot_anchor(spot_times, grid_f)
    anchor_safe = np.clip(anchor_idx, 0, max(spot_times.size - 1, 0))
    anchor_bubble = np.where(
        anchor_ok, spot_bubble[anchor_safe] if spot_times.size else 0.0, np.nan
    ).astype(np.float64)
    anchor_price = np.where(
        anchor_ok, spot_price[anchor_safe] if spot_times.size else 0.0, np.nan
    ).astype(np.float64)
    anchor_parity = np.where(
        anchor_ok, spot_parity[anchor_safe] if spot_times.size else 0.0, np.nan
    ).astype(np.float64)

    targets: dict[str, dict[str, np.ndarray]] = {}
    h = len(horizon_minutes)
    target_epoch_matrix = np.zeros((n, h), dtype=np.int64)
    for i in range(n):
        moment = int(grid[i])
        for j, minutes in enumerate(horizon_minutes):
            target_epoch_matrix[i, j], _ = advance_trading_time(moment, minutes)
    for j, minutes in enumerate(horizon_minutes):
        key = keys[j]
        tolerance = float(min(600, max(300, minutes * 20)))
        wanted = target_epoch_matrix[:, j].astype(np.float64)
        delta_bps = np.full(n, np.nan, dtype=np.float64)
        final_bps = np.full(n, np.nan, dtype=np.float64)
        price_toman = np.full(n, np.nan, dtype=np.float64)
        tgt_epoch = np.full(n, -1, dtype=np.int64)
        maturity = np.full(n, -1, dtype=np.int64)
        if spot_times.size:
            pos = np.searchsorted(spot_times, wanted)
            lower_i = np.clip(pos - 1, 0, spot_times.size - 1)
            upper_i = np.clip(pos, 0, spot_times.size - 1)
            d_low = np.abs(spot_times[lower_i] - wanted)
            d_high = np.abs(spot_times[upper_i] - wanted)
            take_upper = d_high < d_low
            pick = np.where(take_upper, upper_i, lower_i)
            distance = np.where(take_upper, d_high, d_low)
            matched = distance <= tolerance
            final = np.where(matched, spot_bubble[pick], np.nan)
            valid = matched & np.isfinite(final) & np.isfinite(anchor_bubble)
            delta_bps[valid] = final[valid] - anchor_bubble[valid]
            final_bps[valid] = final[valid]
            price_toman[valid] = np.where(
                np.isfinite(anchor_parity[valid]) & (anchor_parity[valid] > 0.0),
                anchor_parity[valid] * np.exp(final[valid] / BPS),
                spot_price[pick][valid],
            )
            tgt_epoch[valid] = spot_times[pick][valid].astype(np.int64)
            maturity[valid] = (spot_times[pick][valid] + tolerance).astype(np.int64)
        targets[key] = {
            "delta_bps": delta_bps,
            "final_bubble_bps": final_bps,
            "price_toman": price_toman,
            "target_epoch": tgt_epoch,
            "maturity_epoch": maturity,
            "minutes": np.full(n, int(minutes), dtype=np.int64),
        }

    def add(name: str, values: Any) -> None:
        arr = np.asarray(values, dtype=np.float64).reshape(-1)
        if arr.size != n:
            raise ValueError(f"feature {name} has {arr.size} rows, expected {n}")
        feats[name] = np.nan_to_num(arr, nan=0.0, posinf=0.0, neginf=0.0)

    feats: dict[str, np.ndarray] = {}
    lag = {
        int(minutes): max(1, int(round(minutes / step)))
        for minutes in (15, 60, 240)
    }

    # ---- clean spot bubble state -----------------------------------------
    anchor_valid = np.isfinite(anchor_bubble)
    fill_index = np.where(anchor_valid, np.arange(n, dtype=np.int64), 0)
    np.maximum.accumulate(fill_index, out=fill_index)
    bubble_filled = np.where(
        anchor_valid, anchor_bubble, anchor_bubble[fill_index]
    )
    bubble_filled = np.nan_to_num(bubble_filled, nan=0.0)
    mean60, std60 = _rolling_mean_std(bubble_filled, 60)
    add("spot_bubble_bps", bubble_filled)
    add("spot_bubble_z60", (bubble_filled - mean60) / np.maximum(std60, 1.0))
    add("spot_bubble_std_60m_bps", std60)
    for minutes in (15, 60, 240):
        add(
            f"spot_bubble_chg_{minutes}m_bps",
            bubble_filled - _lag(bubble_filled, lag[minutes]),
        )
    add("spot_bubble_vs_240m_mean_bps", bubble_filled - _lag(mean60, lag[240]))
    parity_filled = np.nan_to_num(anchor_parity, nan=0.0)
    parity_idx = np.where(parity_filled > 0.0, np.arange(n, dtype=np.int64), 0)
    np.maximum.accumulate(parity_idx, out=parity_idx)
    parity_filled = np.where(parity_filled > 0.0, parity_filled, parity_filled[parity_idx])
    add("parity_level_norm", parity_filled / 1e8)

    # ---- last-offer micro state ------------------------------------------
    of = stream.features
    offer_times = times

    def offer_gather(name: str) -> np.ndarray:
        return np.asarray(of[name], dtype=np.float64)[last]

    side_last = np.asarray(stream.side_sign, dtype=np.float64)[last]
    qty_last = np.asarray(stream.quantity, dtype=np.float64)[last]
    add("last_dt_sec", np.log1p(np.clip(offer_gather("dt_prev_s"), 0.0, 3_600.0)))
    add("last_side", side_last)
    add("last_qty_log", np.log1p(np.clip(qty_last, 0.0, 500.0)))
    for lot in (1.0, 2.0, 3.0):
        add(f"last_qty_is_{int(lot)}", (np.rint(qty_last) == lot) * 1.0)
    add("last_conditional", np.asarray(stream.is_conditional, dtype=np.float64)[last])
    add(
        "last_submarket_norm",
        np.asarray(stream.submarket_code, dtype=np.float64)[last] / 6.0,
    )
    add("last_is_spot", np.asarray(stream.is_spot, dtype=np.float64)[last])
    add("last_bubble_vs_spot_bps", offer_gather("bubble_vs_spot_bps") / 50.0)
    add("last_price_gap_bps", offer_gather("price_gap_bps") / 50.0)
    for label in ("side", "price", "qty", "ending", "submarket"):
        add(
            f"last_same_{label}_streak",
            np.log1p(np.clip(offer_gather(f"same_{label}_streak"), 0.0, 500.0)),
        )
    for window in DUP_WINDOWS:
        add(
            f"last_dup_{window}s",
            np.log1p(np.clip(offer_gather(f"dup_{window}s"), 0.0, 500.0)),
        )
    add(
        "last_same_sec_cluster",
        np.log1p(np.clip(offer_gather("same_sec_cluster_size"), 0.0, 500.0)),
    )
    for window in (10, 60, 300):
        add(
            f"last_velocity_{window}s",
            np.log1p(np.clip(offer_gather(f"velocity_{window}s"), 0.0, 5_000.0)),
        )
    for name, modulus in RENT_MODS:
        values = np.asarray(stream.rent_mods[name], dtype=np.float64)[last]
        add(f"last_mod_{name}_norm", np.where(values >= 0.0, values / modulus, -1.0))
        add(f"last_is_round_{name}", offer_gather(f"is_round_{name}"))

    # ---- offer flow / burst aggregates ------------------------------------
    side_all = np.asarray(stream.side_sign, dtype=np.float64)
    qty_all = np.nan_to_num(np.asarray(stream.quantity, dtype=np.float64), nan=0.0)
    sub_all = np.asarray(stream.submarket_code, dtype=np.int64)
    cond_all = np.asarray(stream.is_conditional, dtype=np.float64)
    spot_all = np.asarray(stream.spot_mask, dtype=np.float64)
    total_prefix = _prefix_sum(np.ones(n_offers, dtype=np.float64))
    count_prefix = _prefix_sum(side_all)
    qty_prefix = _prefix_sum(side_all * qty_all)
    cond_prefix = _prefix_sum(cond_all)
    spot_prefix = _prefix_sum(spot_all)
    submarket_labels = {
        1: "physical_tmr",
        2: "pn_tdy",
        3: "swim_tmr",
        4: "reverse_tmr",
        5: "physical_tdy",
    }
    sub_prefix = {
        code: _prefix_sum((sub_all == code).astype(np.float64))
        for code in submarket_labels
    }
    for window in (15, 60, 300, 900):
        counts = _window_sum(offer_times, total_prefix, grid_f, float(window))
        signed = _window_sum(offer_times, count_prefix, grid_f, float(window))
        signed_qty = _window_sum(offer_times, qty_prefix, grid_f, float(window))
        safe = np.maximum(counts, 1.0)
        add(f"flow_count_{window}s", np.log1p(counts))
        add(f"flow_ofi_count_{window}s", np.where(counts > 0.0, signed / safe, 0.0))
        add(f"flow_ofi_qty_{window}s", np.where(counts > 0.0, signed_qty / safe, 0.0))
    for window in (300, 900):
        counts = _window_sum(offer_times, total_prefix, grid_f, float(window))
        safe = np.maximum(counts, 1.0)
        conditional = _window_sum(offer_times, cond_prefix, grid_f, float(window))
        spot_count = _window_sum(offer_times, spot_prefix, grid_f, float(window))
        add(f"conditional_count_{window}s", np.log1p(conditional))
        add(f"conditional_share_{window}s", conditional / safe)
        add(f"spot_share_{window}s", spot_count / safe)
        for code, label in submarket_labels.items():
            share = _window_sum(offer_times, sub_prefix[code], grid_f, float(window))
            add(f"submarket_{label}_share_{window}s", share / safe)
    # ---- non-spot form spreads against the clean spot price ---------------
    spot_price_filled = np.nan_to_num(anchor_price, nan=0.0)
    price_idx = np.where(spot_price_filled > 0.0, np.arange(n, dtype=np.int64), 0)
    np.maximum.accumulate(price_idx, out=price_idx)
    spot_price_filled = np.where(
        spot_price_filled > 0.0, spot_price_filled, spot_price_filled[price_idx]
    )
    add("spot_price_rel_parity_bps", bubble_filled)
    for code, label in submarket_labels.items():
        mask = sub_all == code
        if not np.any(mask):
            add(f"spread_{label}_vs_spot_bps", np.zeros(n))
            continue
        form_times = offer_times[mask]
        form_price = np.nan_to_num(price[mask], nan=0.0)
        idx = np.searchsorted(form_times, grid_f, side="right") - 1
        ok = (idx >= 0) & (spot_price_filled > 0.0)
        safe = np.clip(idx, 0, form_times.size - 1)
        form_last = np.where(ok, form_price[safe], 0.0)
        ratio = np.where(ok & (form_last > 0.0), form_last / np.maximum(spot_price_filled, 1e-9), 1.0)
        add(f"spread_{label}_vs_spot_bps", BPS * np.log(np.clip(ratio, 0.5, 2.0)))

    # ---- Tehran calendar ---------------------------------------------------
    add("tehran_hour", tehran["tehran_hour"])
    add("tehran_minute", tehran["tehran_minute"])
    add("tehran_sec_of_day", np.asarray(tehran["tehran_sec_of_day"], np.float64) / 86_400.0)
    add("tehran_hour_sin", tehran["hour_sin"])
    add("tehran_hour_cos", tehran["hour_cos"])
    add(
        "tehran_minute_sin",
        np.sin(2.0 * math.pi * np.asarray(tehran["tehran_minute"], np.float64) / 60.0),
    )
    add(
        "tehran_minute_cos",
        np.cos(2.0 * math.pi * np.asarray(tehran["tehran_minute"], np.float64) / 60.0),
    )
    add("tehran_weekday", tehran["tehran_weekday"])
    add("tehran_weekday_sin", tehran["weekday_sin"])
    add("tehran_weekday_cos", tehran["weekday_cos"])
    add("jalali_month", tehran["jalali_month"])
    add("jalali_day", tehran["jalali_day"])
    add("month_phase_early", tehran["month_phase_early"])
    add("month_phase_mid", tehran["month_phase_mid"])
    add("month_phase_late", tehran["month_phase_late"])
    add("tehran_session_progress", tehran["session_progress"])
    add("tehran_minutes_to_close", np.asarray(tehran["minutes_to_close"]) / 780.0)

    feature_names = tuple(feats.keys())
    X = np.column_stack([feats[name] for name in feature_names]).astype(np.float32)

    # ---- last ``seq_len`` raw offers ending at every grid timestamp --------
    width = seq_length
    offsets = np.arange(width, dtype=np.int64)[None, :]
    positions = stop[:, None] - width + offsets
    seq_index = np.where(positions >= 0, positions, -1).astype(np.int32)

    dataset = OfferRentTimeDataset(
        grid_epoch=grid,
        X=np.ascontiguousarray(X),
        feature_names=feature_names,
        tehran=tehran,
        spot_bubble_bps=bubble_filled,
        spot_price_toman=spot_price_filled,
        parity_toman=parity_filled,
        horizon_minutes=horizon_minutes,
        horizons=keys,
        targets=targets,
        seq_index=np.ascontiguousarray(seq_index),
        last_offer_index=last.astype(np.int64),
        stream=stream,
        offer_features=of,
        step_minutes=step,
        sequence_len=seq_length,
        meta={
            "grid_rows": n,
            "grid_dropped_idle": int(n_grid_raw - n),
            "offers": int(n_offers),
            "offers_conditional": int(np.count_nonzero(stream.is_conditional)),
            "offers_spot": int(np.count_nonzero(stream.spot_mask)),
            "step_minutes": int(step),
            "sequence_len": int(seq_length),
            "horizons": list(keys),
            "first_grid_epoch": int(grid[0]),
            "last_grid_epoch": int(grid[-1]),
            "feature_count": int(X.shape[1]),
        },
    )
    return dataset


RENT_WINDOW_SECONDS = 60.0
RENT_MIN_SUPPORT = 25
RARE_SUPPORT_RATIO = 0.0015
RARE_MIN_SUPPORT = 3
PRIOR_WEIGHT = 25.0


@dataclass
class RentTimeMining:
    """Frozen coded-rent fingerprints and empirical Tehran-time priors."""

    cutoff_epoch: int
    embargo_seconds: int
    horizons: tuple[str, ...]
    train_rows: int
    rent_table: dict[str, dict[str, dict[int, tuple[float, float, int]]]]
    rent_rare: dict[str, np.ndarray]
    priors: dict[str, dict[str, dict[int, float]]]
    prior_support: dict[str, dict[str, dict[int, int]]]
    top_signatures: list[dict[str, Any]] = field(default_factory=list)
    offer_rent_mean: dict[str, np.ndarray] = field(default_factory=dict)
    offer_rent_hit: dict[str, np.ndarray] = field(default_factory=dict)
    offer_rent_weight: dict[str, np.ndarray] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)

    def as_summary(self) -> dict[str, Any]:
        return {
            "cutoff_epoch": int(self.cutoff_epoch),
            "embargo_seconds": int(self.embargo_seconds),
            "horizons": list(self.horizons),
            "train_rows": int(self.train_rows),
            "rare_ending_counts": {
                name: int(np.count_nonzero(flags))
                for name, flags in self.rent_rare.items()
            },
            "signatures": list(self.top_signatures),
            **self.meta,
        }


def _smoothed_prior(
    keys: np.ndarray,
    values: np.ndarray,
    n_keys: int,
    *,
    prior_weight: float = PRIOR_WEIGHT,
) -> tuple[np.ndarray, np.ndarray]:
    """Hierarchically shrunk empirical mean per key (frozen, pre-cutoff only)."""

    keys = np.asarray(keys, dtype=np.int64).reshape(-1)
    values = np.asarray(values, dtype=np.float64).reshape(-1)
    ok = np.isfinite(values) & (keys >= 0) & (keys < n_keys)
    counts = np.bincount(keys[ok], minlength=n_keys).astype(np.float64)
    totals = np.bincount(keys[ok], weights=values[ok], minlength=n_keys)
    global_mean = float(np.mean(values[ok])) if np.any(ok) else 0.0
    smoothed = (totals + float(prior_weight) * global_mean) / (
        counts + float(prior_weight)
    )
    return smoothed, counts.astype(np.int64)


def fit_rent_time_mining(
    dataset: OfferRentTimeDataset,
    *,
    cutoff_epoch: int,
    embargo_seconds: int = DEFAULT_EMBARGO_SECONDS,
    min_support: int = RENT_MIN_SUPPORT,
    prior_weight: float = PRIOR_WEIGHT,
    rare_support_ratio: float = RARE_SUPPORT_RATIO,
    rare_min_support: int = RARE_MIN_SUPPORT,
    max_signatures: int = 24,
) -> RentTimeMining:
    """Mine coded-rent fingerprints + Tehran-time priors on the pre-cutoff fold.

    Only rows with ``epoch < cutoff - embargo`` whose forward label matured
    before ``cutoff`` participate, so nothing from the frozen 10-day test window
    can reach any mined statistic.
    """

    cutoff = int(cutoff_epoch)
    train = dataset.train_mask(cutoff, embargo_seconds)
    n_train = int(np.count_nonzero(train))
    if n_train == 0:
        raise ValueError("no eligible pre-cutoff rows for the rent-time miners")
    stream = dataset.stream
    last = np.asarray(dataset.last_offer_index, dtype=np.int64)
    rows = np.flatnonzero(train)

    rent_table: dict[str, dict[str, dict[int, tuple[float, float, int]]]] = {}
    rent_rare: dict[str, np.ndarray] = {}
    signatures: list[dict[str, Any]] = []
    for name, modulus in RENT_MODS:
        values_all = np.asarray(stream.rent_mods[name], dtype=np.int64)[last]
        rent_table[name] = {}
        rare_threshold = max(int(rare_min_support), int(rare_support_ratio * n_train))
        family_counts: np.ndarray | None = None
        for key in dataset.horizons:
            target = np.asarray(dataset.targets[key]["delta_bps"], dtype=np.float64)
            vals = values_all[rows]
            y = target[rows]
            ok = (vals >= 0) & np.isfinite(y)
            if not np.any(ok):
                rent_table[name][key] = {}
                continue
            counts = np.bincount(vals[ok], minlength=int(modulus)).astype(np.float64)
            totals = np.bincount(
                vals[ok], weights=y[ok], minlength=int(modulus)
            ).astype(np.float64)
            mean = np.divide(
                totals, counts, out=np.zeros_like(totals), where=counts > 0.0
            )
            direction = np.sign(mean[vals[ok]])
            agree = (np.sign(y[ok]) == direction) & (direction != 0.0)
            hits = np.bincount(
                vals[ok], weights=agree.astype(np.float64), minlength=int(modulus)
            )
            hit_rate = np.divide(
                hits, counts, out=np.zeros_like(hits), where=counts > 0.0
            )
            table: dict[int, tuple[float, float, int]] = {}
            support_values = np.flatnonzero(counts > 0.0)
            for value in support_values.tolist():
                table[int(value)] = (
                    float(mean[value]),
                    float(hit_rate[value]),
                    int(counts[value]),
                )
            rent_table[name][key] = table
            if family_counts is None:
                family_counts = counts
            for value in support_values.tolist():
                if counts[value] < min_support:
                    continue
                shift = float(mean[value])
                signatures.append(
                    {
                        "mod": name,
                        "modulus": int(modulus),
                        "horizon": key,
                        "value": int(value),
                        "mean_bps": shift,
                        "hit_rate": float(hit_rate[value]),
                        "support": int(counts[value]),
                        "sign": "UP" if shift > 0.0 else "DOWN" if shift < 0.0 else "FLAT",
                    }
                )
        rent_rare[name] = (
            np.zeros(int(modulus), dtype=bool)
            if family_counts is None
            else ((family_counts > 0.0) & (family_counts <= rare_threshold))
        )

    signatures.sort(
        key=lambda item: abs(item["mean_bps"]) * math.sqrt(item["support"]),
        reverse=True,
    )

    # --- empirical Tehran-time priors -------------------------------------
    hour = np.asarray(dataset.tehran["tehran_hour"], dtype=np.int64)
    weekday = np.asarray(dataset.tehran["tehran_weekday"], dtype=np.int64)
    jalali_day = np.asarray(dataset.tehran["jalali_day"], dtype=np.int64)
    weekday_hour = weekday * 24 + hour
    priors: dict[str, dict[str, dict[int, float]]] = {}
    prior_support: dict[str, dict[str, dict[int, int]]] = {}
    for key in dataset.horizons:
        target = np.asarray(dataset.targets[key]["delta_bps"], dtype=np.float64)
        priors[key] = {}
        prior_support[key] = {}
        for family, keys, size in (
            ("hour", hour, 24),
            ("weekday", weekday, 7),
            ("jalali_day", jalali_day, 32),
            ("weekday_hour", weekday_hour, 168),
        ):
            smoothed, counts = _smoothed_prior(
                keys[rows], target[rows], size, prior_weight=prior_weight
            )
            priors[key][family] = {int(i): float(smoothed[i]) for i in range(size)}
            prior_support[key][family] = {int(i): int(counts[i]) for i in range(size)}

    mining = RentTimeMining(
        cutoff_epoch=cutoff,
        embargo_seconds=int(embargo_seconds),
        horizons=dataset.horizons,
        train_rows=n_train,
        rent_table=rent_table,
        rent_rare=rent_rare,
        priors=priors,
        prior_support=prior_support,
        top_signatures=signatures[: int(max_signatures)],
        meta={
            "signatures_total": int(len(signatures)),
            "min_support": int(min_support),
            "prior_weight": float(prior_weight),
            "rare_threshold_ratio": float(rare_support_ratio),
        },
    )
    means, hits, weights = _map_offer_rent_stats(mining, dataset)
    mining.offer_rent_mean = means
    mining.offer_rent_hit = hits
    mining.offer_rent_weight = weights
    return mining


def _map_offer_rent_stats(
    mining: RentTimeMining, dataset: OfferRentTimeDataset
) -> tuple[dict[str, np.ndarray], dict[str, np.ndarray], dict[str, np.ndarray]]:
    """Map every raw offer to the frozen support-weighted coded-rent statistics."""

    stream = dataset.stream
    n = len(stream)
    means: dict[str, np.ndarray] = {}
    hits: dict[str, np.ndarray] = {}
    weights: dict[str, np.ndarray] = {}
    for key in dataset.horizons:
        numerator = np.zeros(n, dtype=np.float64)
        hit_numerator = np.zeros(n, dtype=np.float64)
        weight = np.zeros(n, dtype=np.float64)
        for name, modulus in RENT_MODS:
            table = mining.rent_table.get(name, {}).get(key, {})
            if not table:
                continue
            mean_arr = np.zeros(int(modulus), dtype=np.float64)
            hit_arr = np.zeros(int(modulus), dtype=np.float64)
            support_arr = np.zeros(int(modulus), dtype=np.float64)
            keys = np.fromiter(table.keys(), dtype=np.int64, count=len(table))
            stats = np.asarray(list(table.values()), dtype=np.float64)
            mean_arr[keys] = stats[:, 0]
            hit_arr[keys] = stats[:, 1]
            support_arr[keys] = stats[:, 2]
            values = np.asarray(stream.rent_mods[name], dtype=np.int64)
            ok = values >= 0
            safe = np.clip(values, 0, int(modulus) - 1)
            w = np.where(ok, support_arr[safe], 0.0)
            numerator += w * np.where(ok, mean_arr[safe], 0.0)
            hit_numerator += w * np.where(ok, hit_arr[safe], 0.0)
            weight += w
        safe_weight = np.maximum(weight, 1e-9)
        means[key] = numerator / safe_weight
        hits[key] = hit_numerator / safe_weight
        weights[key] = weight
    return means, hits, weights


def mined_feature_names(dataset: OfferRentTimeDataset) -> tuple[str, ...]:
    """Column names appended by :func:`apply_rent_time_mining` (exact order)."""

    extra: list[str] = []
    for key in dataset.horizons:
        extra.extend([f"rent_mean_{key}", f"rent_hit_{key}", f"rent_last_mean_{key}"])
    extra.append("rent_coverage_60s")
    extra.append("rent_support_last")
    for name, _modulus in RENT_MODS:
        extra.append(f"rent_rare_{name}")
    for key in dataset.horizons:
        extra.extend(
            [
                f"prior_hour_{key}",
                f"prior_weekday_{key}",
                f"prior_jalali_day_{key}",
                f"prior_weekday_hour_{key}",
            ]
        )
    extra.extend(["prior_support_hour", "prior_support_weekday"])
    return tuple(extra)


def _prior_vector(mapping: Mapping[int, float], size: int) -> np.ndarray:
    out = np.zeros(int(size), dtype=np.float64)
    for key, value in mapping.items():
        k = int(key)
        if 0 <= k < int(size):
            out[k] = float(value)
    return out


def apply_rent_time_mining(
    dataset: OfferRentTimeDataset, mining: RentTimeMining
) -> tuple[np.ndarray, tuple[str, ...]]:
    """Frozen application of the mined coded-rent + Tehran-time priors."""

    stream = dataset.stream
    times = np.asarray(stream.occurred_epoch, dtype=np.float64)
    grid = np.asarray(dataset.grid_epoch, dtype=np.float64)
    last = np.asarray(dataset.last_offer_index, dtype=np.int64)
    total_prefix = _prefix_sum(np.ones(times.size, dtype=np.float64))
    counts = np.maximum(
        _window_sum(times, total_prefix, grid, RENT_WINDOW_SECONDS), 1.0
    )
    extra: dict[str, np.ndarray] = {}
    coverage_prefix: np.ndarray | None = None
    for key in dataset.horizons:
        weight_offer = np.asarray(
            mining.offer_rent_weight.get(key, np.zeros(times.size)), dtype=np.float64
        )
        mean_offer = np.asarray(
            mining.offer_rent_mean.get(key, np.zeros(times.size)), dtype=np.float64
        )
        hit_offer = np.asarray(
            mining.offer_rent_hit.get(key, np.zeros(times.size)), dtype=np.float64
        )
        denominator = _window_sum(
            times, _prefix_sum(weight_offer), grid, RENT_WINDOW_SECONDS
        )
        safe = np.maximum(denominator, 1e-9)
        extra[f"rent_mean_{key}"] = (
            _window_sum(
                times,
                _prefix_sum(weight_offer * mean_offer),
                grid,
                RENT_WINDOW_SECONDS,
            )
            / safe
        )
        extra[f"rent_hit_{key}"] = (
            _window_sum(
                times,
                _prefix_sum(weight_offer * hit_offer),
                grid,
                RENT_WINDOW_SECONDS,
            )
            / safe
        )
        extra[f"rent_last_mean_{key}"] = mean_offer[last]
        if coverage_prefix is None:
            coverage_prefix = _prefix_sum((weight_offer > 0.0).astype(np.float64))
            first_weight_offer = weight_offer
    extra["rent_coverage_60s"] = (
        _window_sum(times, coverage_prefix, grid, RENT_WINDOW_SECONDS) / counts
    )
    extra["rent_support_last"] = np.log1p(first_weight_offer[last])
    for name, _modulus in RENT_MODS:
        values = np.asarray(stream.rent_mods[name], dtype=np.int64)[last]
        lookup = np.asarray(mining.rent_rare[name], dtype=bool)
        clipped = np.clip(values, 0, max(lookup.size - 1, 0))
        extra[f"rent_rare_{name}"] = np.where(
            (values >= 0) & (values < lookup.size), lookup[clipped], False
        ).astype(np.float64)

    hour = np.asarray(dataset.tehran["tehran_hour"], dtype=np.int64)
    weekday = np.asarray(dataset.tehran["tehran_weekday"], dtype=np.int64)
    jalali_day = np.asarray(dataset.tehran["jalali_day"], dtype=np.int64)
    weekday_hour = weekday * 24 + hour
    for key in dataset.horizons:
        priors = mining.priors.get(key, {})
        extra[f"prior_hour_{key}"] = _prior_vector(priors.get("hour", {}), 24)[hour]
        extra[f"prior_weekday_{key}"] = _prior_vector(
            priors.get("weekday", {}), 7
        )[weekday]
        extra[f"prior_jalali_day_{key}"] = _prior_vector(
            priors.get("jalali_day", {}), 32
        )[np.clip(jalali_day, 0, 31)]
        extra[f"prior_weekday_hour_{key}"] = _prior_vector(
            priors.get("weekday_hour", {}), 168
        )[weekday_hour]
    first_key = dataset.horizons[0]
    support = mining.prior_support.get(first_key, {})
    extra["prior_support_hour"] = np.log1p(
        _prior_vector(support.get("hour", {}), 24)[hour]
    )
    extra["prior_support_weekday"] = np.log1p(
        _prior_vector(support.get("weekday", {}), 7)[weekday]
    )

    names = mined_feature_names(dataset)
    if tuple(extra.keys()) != names:
        raise RuntimeError("mined feature ordering mismatch")
    matrix = np.column_stack(
        [
            np.nan_to_num(extra[name], nan=0.0, posinf=0.0, neginf=0.0)
            for name in names
        ]
    ).astype(np.float32)
    X = np.ascontiguousarray(np.hstack([dataset.X, matrix]).astype(np.float32))
    dataset.mining = mining
    return X, tuple(dataset.feature_names) + names


WEEKDAY_NAMES_FA: tuple[str, ...] = (
    "شنبه",
    "یکشنبه",
    "دوشنبه",
    "سه‌شنبه",
    "چهارشنبه",
    "پنجشنبه",
    "جمعه",
)
SUBMARKET_TOKENS: tuple[str, ...] = (
    "PN_TMR",
    "PHYS_TMR",
    "PN_TDY",
    "SWIM_TMR",
    "REV_TMR",
    "PHYS_TDY",
    "OTHER",
    "PAD",
)
_GAP_EDGES: tuple[float, ...] = (1.0, 2.0, 5.0, 30.0, 300.0)


def _gap_bucket(dt_prev: np.ndarray) -> np.ndarray:
    """``0..5`` arrival-gap bucket (``<1s .. >=300s``)."""

    values = np.asarray(dt_prev, dtype=np.float64)
    bucket = np.full(values.shape, len(_GAP_EDGES), dtype=np.int64)
    finite = np.isfinite(values)
    for index, edge in enumerate(_GAP_EDGES):
        bucket[finite & (values < edge)] = index
    return bucket


def sequence_arrays(
    dataset: OfferRentTimeDataset, rows: Sequence[int] | np.ndarray
) -> dict[str, Any]:
    """Gather the last ``L`` raw offers of the given grid rows.

    Returns continuous channels ``(B, L, SEQ_CONT_CHANNELS)``, the categorical id
    tensors, and the raw per-slot offer fields used by the LLM prompt builder.
    Padding slots carry ``valid=False``, zero continuous values and the padding
    id of every categorical vocabulary.
    """

    stream = dataset.stream
    idx = np.asarray(rows, dtype=np.int64).reshape(-1)
    sel = np.asarray(dataset.seq_index, dtype=np.int64)[idx]
    valid = sel >= 0
    n_offers = len(stream)
    safe = np.clip(sel, 0, max(n_offers - 1, 0))

    occurred = np.where(valid, np.asarray(stream.occurred_epoch, np.float64)[safe], 0.0)
    price = np.where(valid, np.asarray(stream.clean_price_toman, np.float64)[safe], 0.0)
    quantity = np.where(valid, np.asarray(stream.quantity, np.float64)[safe], 0.0)
    side = np.where(valid, np.asarray(stream.side_sign, np.int64)[safe], 0)
    submarket = np.where(valid, np.asarray(stream.submarket_code, np.int64)[safe], -1)
    conditional = np.where(valid, np.asarray(stream.is_conditional, np.bool_)[safe], False)
    spot = np.where(valid, np.asarray(stream.spot_mask, np.bool_)[safe], False)
    dt_prev = np.where(
        valid, np.asarray(stream.features["dt_prev_s"], np.float64)[safe], np.nan
    )
    dup1 = np.where(valid, np.asarray(stream.features["dup_1s"], np.float64)[safe], 0.0)
    bubble_vs_spot = np.where(
        valid, np.asarray(stream.features["bubble_vs_spot_bps"], np.float64)[safe], 0.0
    )
    mod_100k = np.where(valid, np.asarray(stream.rent_mods["100k"], np.int64)[safe], -1)
    mod_10k = np.where(valid, np.asarray(stream.rent_mods["10k"], np.int64)[safe], -1)
    anchor_time = np.broadcast_to(
        np.asarray(dataset.grid_epoch, np.float64)[idx][:, None], occurred.shape
    )
    anchor_price = np.broadcast_to(
        np.asarray(dataset.spot_price_toman, np.float64)[idx][:, None], price.shape
    )

    cont = np.zeros(
        (idx.size, dataset.sequence_len, SEQ_CONT_CHANNELS), dtype=np.float32
    )
    cont[:, :, 0] = np.log1p(np.clip(np.nan_to_num(dt_prev, nan=0.0), 0.0, 3_600.0))
    cont[:, :, 1] = np.log1p(np.clip(anchor_time - occurred, 0.0, 14_400.0))
    cont[:, :, 2] = side.astype(np.float32)
    cont[:, :, 3] = np.log1p(np.clip(quantity, 0.0, 500.0))
    cont[:, :, 4] = np.where(submarket >= 0, submarket, 0) / 6.0
    cont[:, :, 5] = conditional.astype(np.float32)
    cont[:, :, 6] = spot.astype(np.float32)
    cont[:, :, 7] = np.clip(bubble_vs_spot, -2_000.0, 2_000.0) / 50.0
    both = (price > 0.0) & (anchor_price > 0.0)
    rel = np.zeros_like(price)
    rel[both] = BPS * np.log(price[both] / anchor_price[both])
    cont[:, :, 8] = np.clip(rel, -3_000.0, 3_000.0) / 50.0
    cont[:, :, 9] = np.where(mod_100k >= 0, mod_100k / 100_000.0, -1.0)
    cont[:, :, 10] = np.where(mod_10k >= 0, mod_10k / 10_000.0, -1.0)
    cont[:, :, 11] = np.log1p(np.clip(dup1, 0.0, 500.0))
    cont[~valid] = 0.0

    submarket_ids = np.where(valid, np.clip(submarket, 0, PAD_SUBMARKET_ID - 1), PAD_SUBMARKET_ID)
    side_ids = np.where(
        valid, np.where(side > 0, 2, np.where(side < 0, 1, PAD_SIDE_ID)), PAD_SIDE_ID
    )
    lot = np.rint(np.nan_to_num(quantity, nan=0.0))
    qty_ids = np.select(
        [lot == 1.0, lot == 2.0, lot == 3.0],
        [1, 2, 3],
        default=QTY_VOCAB - 1,
    )
    qty_ids = np.where(valid, qty_ids, PAD_QTY_ID)
    cond_ids = np.where(valid, np.where(conditional, 2, 1), PAD_COND_ID)
    ending_ids = np.where(
        valid & (mod_10k >= 0), np.clip(mod_10k // 1_000, 0, 9), PAD_ENDING_ID
    )
    gap_ids = np.where(valid, np.clip(_gap_bucket(dt_prev), 0, GAP_VOCAB - 1), PAD_GAP_ID)

    return {
        "valid": valid,
        "cont": cont,
        "ids": {
            "submarket": submarket_ids.astype(np.int64),
            "side": side_ids.astype(np.int64),
            "quantity": qty_ids.astype(np.int64),
            "conditional": cond_ids.astype(np.int64),
            "coded_ending": ending_ids.astype(np.int64),
            "time_gap": gap_ids.astype(np.int64),
        },
        "occurred": occurred,
        "price": price,
        "quantity": quantity,
        "side": side,
        "submarket": submarket,
        "conditional": conditional,
        "spot": spot,
        "row_index": idx,
    }


MAX_PROMPT_OFFERS = 6
SUBMARKET_SHORT: tuple[str, ...] = ("PN", "PH", "TD", "SW", "RV", "PY", "OT", "PD")


def rent_signature_tokens(
    dataset: OfferRentTimeDataset,
    row: int,
    mining: RentTimeMining | None = None,
    *,
    limit: int = 2,
) -> list[str]:
    """Compact mined coded-rent tokens of the last offer at one grid row."""

    active = mining if mining is not None else dataset.mining
    stream = dataset.stream
    last = int(dataset.last_offer_index[int(row)])
    tokens: list[str] = []
    if active is None:
        return tokens
    horizon = dataset.horizons[0]
    for name, modulus in RENT_MODS:
        value = int(stream.rent_mods[name][last])
        if value < 0:
            continue
        stats = active.rent_table.get(name, {}).get(horizon, {}).get(value)
        if stats is None:
            continue
        mean, hit, support = stats
        if support < 20:
            continue
        sign = "+" if mean >= 0.0 else "-"
        tokens.append(
            f"%{modulus}={value}:{sign}{abs(mean):.1f}bps,h{hit:.2f},s{int(support)}"
        )
        if len(tokens) >= int(limit):
            break
    return tokens


def format_offer_sequence_prompt(
    dataset: OfferRentTimeDataset,
    row: int,
    mining: RentTimeMining | None = None,
    *,
    max_offers: int = MAX_PROMPT_OFFERS,
) -> str:
    """Structured causal prompt: coded rent + Tehran Jalali clock + raw offers."""

    index = int(row)
    stream = dataset.stream
    hour = int(dataset.tehran["tehran_hour"][index])
    minute = int(dataset.tehran["tehran_minute"][index])
    second = int(dataset.tehran["tehran_second"][index])
    weekday = int(dataset.tehran["tehran_weekday"][index])
    jalali = str(dataset.tehran["jalali_date"][index])
    jalali_day = int(dataset.tehran["jalali_day"][index])
    phase = "early" if jalali_day <= 10 else "mid" if jalali_day <= 20 else "late"
    session_progress = float(dataset.tehran["session_progress"][index])
    minutes_to_close = float(dataset.tehran["minutes_to_close"][index])
    spot_bubble = float(dataset.spot_bubble_bps[index])
    parity = float(dataset.parity_toman[index])
    spot_price = float(dataset.spot_price_toman[index])
    signatures = rent_signature_tokens(dataset, index, mining, limit=1)

    active = mining if mining is not None else dataset.mining
    rent_window = "rw none"
    if active is not None:
        key = dataset.horizons[0]
        mean_offer = np.asarray(active.offer_rent_mean.get(key), dtype=np.float64)
        weight_offer = np.asarray(active.offer_rent_weight.get(key), np.float64)
        offer_times = np.asarray(stream.occurred_epoch, np.float64)
        moment = float(dataset.grid_epoch[index])
        end = int(np.searchsorted(offer_times, moment, side="right"))
        start = int(
            np.searchsorted(offer_times, moment - RENT_WINDOW_SECONDS, side="right")
        )
        if mean_offer.size and end > start:
            weights = weight_offer[start:end]
            total = float(weights.sum())
            if total > 0.0:
                value = float((weights * mean_offer[start:end]).sum() / total)
                coverage = float(np.count_nonzero(weights) / max(end - start, 1))
                rent_window = f"rw {value:+.1f} c{coverage:.1f} n{end - start}"

    window = sequence_arrays(dataset, [index])
    valid = np.asarray(window["valid"][0], dtype=bool)
    slots = np.flatnonzero(valid)
    if slots.size > int(max_offers):
        slots = slots[-int(max_offers):]
    lines = [
        "offer-rent-tehran",
        f"w{weekday} {hour:02d}:{minute:02d} j{jalali_day} {phase} rem{minutes_to_close:.0f} sb{spot_bubble:+.0f}",
    ]
    if signatures:
        lines.append("rt " + signatures[0])
    lines.append(rent_window)
    occurred = np.asarray(window["occurred"][0], np.float64)
    price = np.asarray(window["price"][0], np.float64)
    quantity = np.asarray(window["quantity"][0], np.float64)
    side = np.asarray(window["side"][0], np.int64)
    submarket = np.asarray(window["submarket"][0], np.int64)
    conditional = np.asarray(window["conditional"][0], bool)
    spot_base = max(float(spot_price), 1.0)
    for slot in slots.tolist():
        gap = (
            float(occurred[slot] - occurred[slot - 1])
            if slot > 0 and occurred[slot - 1] > 0.0
            else 0.0
        )
        side_token = "B" if side[slot] > 0 else "S" if side[slot] < 0 else "?"
        form_index = int(submarket[slot])
        form = (
            SUBMARKET_SHORT[form_index]
            if 0 <= form_index < len(SUBMARKET_SHORT)
            else "OT"
        )
        raw_p = float(price[slot])
        rel_bps = BPS * math.log(raw_p / spot_base) if raw_p > 0.0 else 0.0
        mod_100k = int(round(raw_p)) % 100_000 if raw_p > 0.0 else 0
        lines.append(
            f"{side_token}{int(round(quantity[slot]))} {rel_bps:+.0f} m{mod_100k:05d} "
            f"{form} c{int(bool(conditional[slot]))} d{gap:.0f}"
        )
    return "\n".join(lines)


def load_and_build_dataset(
    offers_parquet: str | Path,
    quotes_parquet: str | Path,
    **kwargs: Any,
) -> tuple[OfferRentStream, OfferRentTimeDataset]:
    """Convenience loader: raw stream + minute decision dataset in one call."""

    dataset_kwargs = {
        key: kwargs.pop(key)
        for key in (
            "step_minutes",
            "horizons",
            "seq_len",
            "start_epoch",
            "end_epoch",
            "max_idle_seconds",
        )
        if key in kwargs
    }
    stream = load_offer_stream(offers_parquet, quotes_parquet, **kwargs)
    dataset = build_offer_rent_time_dataset(stream, **dataset_kwargs)
    return stream, dataset


def dataset_summary(dataset: OfferRentTimeDataset) -> dict[str, Any]:
    """Small JSON-safe summary of a built dataset (for logs and reports)."""

    rows = int(dataset.n_rows)
    return {
        "rows": rows,
        "features": int(dataset.n_features),
        "sequence_len": int(dataset.sequence_len),
        "horizons": list(dataset.horizons),
        "horizon_minutes": list(dataset.horizon_minutes),
        "offers": dict(dataset.stream.meta),
        "grid": dict(dataset.meta),
        "first_jalali": str(dataset.tehran["jalali_date"][0]) if rows else "",
        "last_jalali": str(dataset.tehran["jalali_date"][-1]) if rows else "",
    }
