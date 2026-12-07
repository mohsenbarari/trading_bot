"""Causal unified event tape and bar dataset for the offline bubble pattern lab.

The module turns the two frozen research parquet exports into

* :class:`EventTape` - one compact row per private offer (repair/quarantine
  status, submarket code, side sign, digit/geometry event codes and bitflags,
  the eight macro quote grids, and the bucket/known ordering), and
* :class:`LabBarDataset` - causal 5m bars on the Tehran trading clock with quote
  features, lagged ``(t - 600, t - 300]`` private microstructure features, and
  the two sequence tensors used by the Rocket / Granite targets.

Causality contract (identical to the live factor features):

* macro quotes contribute to bar ``t`` only when
  ``max(occurred, available, persisted) <= t``;
* private-channel offers, intra-bar geometry and every offer-sequence window of
  bar ``t`` contribute only when ``max(occurred, available, persisted) <= t - 300``;
* the despiker only ever looks backwards in time.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from pathlib import Path
from statistics import median

import duckdb
import numpy as np

from core.market_intelligence.bubble_lab_calendar import (
    BPS,
    BAR_SECONDS,
    is_bar_close_in_session,
    tehran_session_features,
)

SUBMARKET_CODES: dict[tuple[str, str], int] = {
    ("PAPER_NORMAL", "TOMORROW"): 0,
    ("PHYSICAL", "TOMORROW"): 1,
    ("PAPER_NORMAL", "TODAY"): 2,
    ("PAPER_SWIM", "TOMORROW"): 3,
    ("PAPER_REVERSE", "TOMORROW"): 4,
    ("PHYSICAL", "TODAY"): 5,
}
OTHER_SUBMARKET = 6
SUBMARKET_NAMES: tuple[str, ...] = (
    "PN_TMR",
    "PHYS_TMR",
    "PN_TDY",
    "SWIM_TMR",
    "REV_TMR",
    "PHYS_TDY",
    "OTHER",
)
TARGET_SUBMARKET = 0  # PAPER_NORMAL / TOMORROW bubble book
PHYSICAL_TOMORROW_SUBMARKET = 1
SWIM_SUBMARKET = 3
REVERSE_SUBMARKET = 4

MICRO_TOKEN_DEFS: tuple[str, ...] = (
    "NONE",
    "PN_TMR_BUY_L1",
    "PN_TMR_BUY_L23",
    "PN_TMR_SELL_L1",
    "PN_TMR_SELL_L23",
    "PHYS_TDY_BUY",
    "PHYS_TDY_SELL_L1",
    "PHYS_TDY_SELL_L23",
    "PHYS_TMR_BUY",
    "PHYS_TMR_SELL",
    "SWIM_BUY",
    "SWIM_SELL_L23",
    "REV_BUY_L23",
    "REV_SELL",
    "BURST_LT2S",
    "ODD_DIGIT_10K",
    "HIGH_DIGIT_80_90K_SELL",
    "MID_DIGIT_30_60K_BUY",
    "RARE_5K_DIGIT",
    "CROSSED_BOOK",
    "JUMP_UP_BOOK",
    "JUMP_DN_BOOK",
    "MACRO_XAU_UP",
    "MACRO_XAU_DN",
    "MACRO_HERAT_UP",
    "MACRO_HERAT_DN",
    "MACRO_UNION_ABOVE_PARITY",
    "MACRO_UNION_BELOW_PARITY",
    "PN_TMR_LARGE_BUY",
    "PN_TMR_LARGE_SELL",
    "PHYS_TDY_LARGE_SELL",
    "MACRO_USDT_SHOCK",
)
TOKEN_CODES: dict[str, int] = {name: code for code, name in enumerate(MICRO_TOKEN_DEFS)}
assert len(MICRO_TOKEN_DEFS) <= 32

FLAG_BURST = 1 << 0
FLAG_ODD_DIGIT = 1 << 1
FLAG_HIGH8090_SELL = 1 << 2
FLAG_MID3060_BUY = 1 << 3
FLAG_RARE5K = 1 << 4
FLAG_CROSSED = 1 << 5
FLAG_JUMP_UP = 1 << 6
FLAG_JUMP_DN = 1 << 7
EVENT_FLAG_NAMES: tuple[str, ...] = (
    "is_burst",
    "is_odd_digit",
    "is_high8090_sell",
    "is_mid3060_buy",
    "is_rare5k",
    "is_crossed",
    "is_jump_up",
    "is_jump_dn",
)

# Causal ``+-1M`` despiker (mirrors ``private_gold_live_intelligence``).
DESPIKE_WINDOW_MAXLEN = 25
DESPIKE_WINDOW_SECONDS = 14_400
DESPIKE_MIN_SAMPLES = 5
MILLION_OFFSET_TOMAN = 1_000_000
MILLION_OFFSET_SPIKE_TOMAN = 620_000
MILLION_OFFSET_TOLERANCE_TOMAN = 260_000
MILLION_OFFSET_STEPS: tuple[int, ...] = (-2, -1, 1, 2)
MILLION_OFFSET_ACTIVE_GAP_SECONDS = 3_600
MILLION_OFFSET_REJECT_GAP_SECONDS = 1_800
MILLION_OFFSET_REJECT_TOMAN = 850_000
PHYSICAL_MOVE_WINDOW_SECONDS = 300
PHYSICAL_MOVE_TOMAN = 550_000
DESPIKE_CLEAN = 0
DESPIKE_CORRECTED = 1
DESPIKE_QUARANTINED = 2
DESPIKE_STATUS_NAMES: tuple[str, ...] = ("CLEAN", "CORRECTED_MILLION_OFFSET", "QUARANTINED_OUTLIER")

QUOTE_SERIES: tuple[str, ...] = (
    "XAUUSD",
    "PAXG",
    "HERAT_TODAY",
    "HERAT_TOMORROW",
    "HERAT_UNSPECIFIED",
    "USDT_TOMAN",
    "GOLD_UNION",
    "GOLD_AGGREGATE",
)
EXTERNAL_PRICE_BOUNDS: dict[str, tuple[float, float]] = {
    "XAUUSD": (1_500.0, 10_000.0),
    "PAXG": (1_500.0, 10_000.0),
    "HERAT_TOMORROW": (40_000.0, 1_000_000.0),
    "HERAT_TODAY": (40_000.0, 1_000_000.0),
    "HERAT_UNSPECIFIED": (40_000.0, 1_000_000.0),
    "USDT_TOMAN": (40_000.0, 1_000_000.0),
    "GOLD_UNION": (30_000_000.0, 250_000_000.0),
    "GOLD_AGGREGATE": (30_000_000.0, 250_000_000.0),
}
MESGHAL_705_FINE_GRAMS = 4.6083 * 0.705
TROY_OUNCE_GRAMS = 31.1034768
OUNCE_TO_MESGHAL_705 = TROY_OUNCE_GRAMS / MESGHAL_705_FINE_GRAMS
PARITY_POLICY = "last_xau_max_last_herat_today_tomorrow"


def parity_price_toman(xau_eff_usd: float, fx_eff_toman: float) -> float:
    """Melted-gold parity in Toman for one XAU/USD and one Herat/USD mark."""

    if not (math.isfinite(xau_eff_usd) and math.isfinite(fx_eff_toman)):
        return 0.0
    if xau_eff_usd <= 0.0 or fx_eff_toman <= 0.0:
        return 0.0
    return (xau_eff_usd * fx_eff_toman) / OUNCE_TO_MESGHAL_705


def event_code_for_offer(submarket: int, side_sign: int, large: bool) -> int:
    """Primary microstructure token for one offer (``MICRO_TOKEN_DEFS`` index)."""

    buy = side_sign > 0
    if submarket == 0:  # PAPER_NORMAL / TOMORROW
        if buy:
            return TOKEN_CODES["PN_TMR_LARGE_BUY" if large else "PN_TMR_BUY_L1"]
        return TOKEN_CODES["PN_TMR_LARGE_SELL" if large else "PN_TMR_SELL_L23"]
    if submarket == 1:  # PHYSICAL / TOMORROW
        return TOKEN_CODES["PHYS_TMR_BUY"] if buy else TOKEN_CODES["PHYS_TMR_SELL"]
    if submarket == 2:  # PAPER_NORMAL / TODAY
        return TOKEN_CODES["PHYS_TDY_BUY"] if buy else TOKEN_CODES["PHYS_TDY_SELL_L23"]
    if submarket == 3:
        return TOKEN_CODES["SWIM_BUY"] if buy else TOKEN_CODES["SWIM_SELL_L23"]
    if submarket == 4:
        return TOKEN_CODES["REV_BUY_L23"] if buy else TOKEN_CODES["REV_SELL"]
    if submarket == 5:
        if buy:
            return TOKEN_CODES["PHYS_TDY_BUY"]
        return (
            TOKEN_CODES["PHYS_TDY_LARGE_SELL"]
            if large
            else TOKEN_CODES["PHYS_TDY_SELL_L23"]
        )
    return TOKEN_CODES["NONE"]


def digit_bucket(price: float) -> int:
    """Thousands remainder inside each 100k-Toman bracket (``0..99``)."""

    if not math.isfinite(price) or price <= 0.0:
        return -1
    return (int(round(price)) % 100_000) // 1_000


def _is_odd_digit(price: float) -> bool:
    """True when price ends off round ``00k`` / ``50k`` Toman increments."""

    if not math.isfinite(price) or price <= 0.0:
        return False
    return (int(round(price)) % 50_000) != 0


def _million_offset_candidate(price: float, center: float) -> float | None:
    """The unique whole-Toman ``+-1M`` repair of ``price`` nearest ``center``."""

    candidates: list[float] = []
    for step in MILLION_OFFSET_STEPS:
        candidate = float(price) - step * MILLION_OFFSET_TOMAN
        if abs(candidate - center) <= MILLION_OFFSET_TOLERANCE_TOMAN:
            candidates.append(candidate)
    return candidates[0] if len(candidates) == 1 else None


def _physical_tomorrow_moved(
    window: list[tuple[float, float]], moment: float, direction: int
) -> bool:
    """True when ``PHYSICAL TOMORROW`` moved the same way within five minutes."""

    if direction == 0 or not window:
        return False
    cutoff = moment - PHYSICAL_MOVE_WINDOW_SECONDS
    recent = [price for epoch, price in window if epoch >= cutoff]
    older = [price for epoch, price in window if epoch < cutoff]
    if not recent or not older:
        return False
    jump = float(median(recent)) - float(median(older))
    if direction > 0 and jump >= PHYSICAL_MOVE_TOMAN:
        return True
    if direction < 0 and jump <= -PHYSICAL_MOVE_TOMAN:
        return True
    return False



def causal_despike_offers(
    occurred_epoch: np.ndarray,
    submarket_code: np.ndarray,
    clean_price_toman: np.ndarray,
    is_eligible: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Repair or quarantine single-submarket ``+-1M`` bursts, causally.

    The walk is strictly chronological and only keeps a small per-submarket
    rolling window of accepted prices, so replaying the same slice always yields
    the same bars.  Returns ``(price_after, status_code)`` with ``0 CLEAN``,
    ``1 CORRECTED_MILLION_OFFSET`` and ``2 QUARANTINED_OUTLIER``.
    """

    occurred = np.asarray(occurred_epoch, dtype=np.float64)
    submarket = np.asarray(submarket_code, dtype=np.int8)
    price_in = np.asarray(clean_price_toman, dtype=np.float64)
    eligible = np.asarray(is_eligible, dtype=bool)
    n = occurred.size
    price_out = price_in.astype(np.float64, copy=True)
    status = np.zeros(n, dtype=np.int8)
    windows: dict[int, list[tuple[float, float]]] = {}
    physical: list[tuple[float, float]] = []
    occurred_list = occurred.tolist()
    submarket_list = submarket.tolist()
    price_list = price_in.tolist()
    eligible_list = eligible.tolist()
    for i in range(n):
        if not eligible_list[i]:
            continue
        moment = float(occurred_list[i])
        price = price_list[i]
        if not math.isfinite(price) or price <= 0.0:
            continue
        key = int(submarket_list[i])
        window = windows.setdefault(key, [])
        cutoff = moment - DESPIKE_WINDOW_SECONDS
        while window and window[0][0] < cutoff:
            window.pop(0)
        if len(window) >= DESPIKE_MIN_SAMPLES:
            center = float(median(entry[1] for entry in window))
            offset = price - center
            active_gap = moment - window[-1][0]
            if (
                center > 0.0
                and active_gap <= MILLION_OFFSET_ACTIVE_GAP_SECONDS
                and abs(offset) >= MILLION_OFFSET_SPIKE_TOMAN
                and not _physical_tomorrow_moved(
                    physical, moment, 1 if offset > 0 else -1
                )
            ):
                repaired = _million_offset_candidate(price, center)
                if repaired is not None:
                    window.append((moment, repaired))
                    price_out[i] = repaired
                    status[i] = DESPIKE_CORRECTED
                    if key == PHYSICAL_TOMORROW_SUBMARKET:
                        physical.append((moment, repaired))
                        if len(physical) > DESPIKE_WINDOW_MAXLEN:
                            del physical[0 : len(physical) - DESPIKE_WINDOW_MAXLEN]
                    continue
                if (
                    active_gap <= MILLION_OFFSET_REJECT_GAP_SECONDS
                    and abs(offset) >= MILLION_OFFSET_REJECT_TOMAN
                ):
                    price_out[i] = math.nan
                    status[i] = DESPIKE_QUARANTINED
                    continue
        window.append((moment, price))
        if len(window) > DESPIKE_WINDOW_MAXLEN:
            del window[0 : len(window) - DESPIKE_WINDOW_MAXLEN]
        if key == PHYSICAL_TOMORROW_SUBMARKET:
            physical.append((moment, price))
            if len(physical) > DESPIKE_WINDOW_MAXLEN:
                del physical[0 : len(physical) - DESPIKE_WINDOW_MAXLEN]
    return price_out, status



@dataclass
class EventTape:
    """Compact, causally ordered offer tape plus the eight macro quote grids."""

    occurred_epoch: np.ndarray
    effective_known_epoch: np.ndarray
    source_sequence: np.ndarray
    submarket_code: np.ndarray
    side_sign: np.ndarray
    clean_price_toman: np.ndarray
    quantity: np.ndarray
    is_ml_spot_eligible: np.ndarray
    is_paper_normal_tomorrow: np.ndarray
    event_code: np.ndarray
    event_flags: np.ndarray
    offer_bubble_bps: np.ndarray
    parity_toman: np.ndarray
    dt_prev_s: np.ndarray
    bar_bucket_id: np.ndarray
    quote_grid: dict[str, tuple[np.ndarray, np.ndarray]]
    event_names: tuple[str, ...] = MICRO_TOKEN_DEFS
    known_order: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=np.int64))
    despike_status: np.ndarray = field(
        default_factory=lambda: np.empty(0, dtype=np.int8)
    )
    quote_occurred: dict[str, np.ndarray] = field(default_factory=dict)

    def __len__(self) -> int:
        return int(self.occurred_epoch.size)

    @property
    def known_occurred(self) -> np.ndarray:
        """Offers visited in ``effective_known`` order (the causal order)."""

        return self.occurred_epoch[self.known_order]

    @property
    def known_effective(self) -> np.ndarray:
        return self.effective_known_epoch[self.known_order]

    def quote_at(self, series: str, epoch: float) -> tuple[float, float]:
        """Last quote ``(price, occurred)`` for ``series`` known at ``epoch``."""

        grid = self.quote_grid.get(series)
        if grid is None:
            return math.nan, math.nan
        times, prices = grid
        if times.size == 0:
            return math.nan, math.nan
        idx = int(np.searchsorted(times, epoch, side="right")) - 1
        if idx < 0:
            return math.nan, math.nan
        occurred = self.quote_occurred.get(series)
        stamp = float(occurred[idx]) if occurred is not None else float(times[idx])
        return float(prices[idx]), stamp

    def tail(self, max_offers: int) -> "EventTape":
        """The most recent ``max_offers`` offers (deterministic, snapshot-safe)."""

        if max_offers is None or max_offers >= len(self):
            return self
        start = len(self) - int(max_offers)
        return self.slice_offers(start, len(self))

    def slice_offers(self, start: int, end: int) -> "EventTape":
        start = max(int(start), 0)
        end = min(int(end), len(self))
        keep = np.arange(start, end, dtype=np.int64)
        known = self.known_order[
            (self.known_order >= start) & (self.known_order < end)
        ]
        remap = np.full(len(self), -1, dtype=np.int64)
        remap[keep] = np.arange(keep.size, dtype=np.int64)
        return EventTape(
            occurred_epoch=self.occurred_epoch[keep],
            effective_known_epoch=self.effective_known_epoch[keep],
            source_sequence=self.source_sequence[keep],
            submarket_code=self.submarket_code[keep],
            side_sign=self.side_sign[keep],
            clean_price_toman=self.clean_price_toman[keep],
            quantity=self.quantity[keep],
            is_ml_spot_eligible=self.is_ml_spot_eligible[keep],
            is_paper_normal_tomorrow=self.is_paper_normal_tomorrow[keep],
            event_code=self.event_code[keep],
            event_flags=self.event_flags[keep],
            offer_bubble_bps=self.offer_bubble_bps[keep],
            parity_toman=self.parity_toman[keep],
            dt_prev_s=self.dt_prev_s[keep],
            bar_bucket_id=self.bar_bucket_id[keep],
            quote_grid=self.quote_grid,
            event_names=self.event_names,
            known_order=remap[known].astype(np.int64),
            despike_status=self.despike_status[keep]
            if self.despike_status.size
            else np.zeros(keep.size, dtype=np.int8),
            quote_occurred=self.quote_occurred,
        )

    def token_counts(self) -> np.ndarray:
        """``(n_tokens,)`` histogram over the tape's primary event codes."""

        return np.bincount(
            self.event_code.astype(np.int64), minlength=len(self.event_names)
        )



_OFFER_COLUMNS = (
    "occurred_epoch, available_epoch, persisted_epoch, source_sequence, "
    "trade_form, settlement, side, raw_price_toman, quantity, "
    "is_ml_spot_eligible, is_conditional, quality_state"
)


def _connect() -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    con.execute("PRAGMA threads=8")
    return con


def _arrow(con: duckdb.DuckDBPyConnection, sql: str, params: list[object]):
    """Run one parameterized query and return its Arrow table quietly."""

    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        return con.execute(sql, params).to_arrow_table()


def _arrow_column(table, name: str) -> np.ndarray:
    return table.column(name).to_numpy(zero_copy_only=False)


def load_offer_frame(
    offers_parquet: str | Path,
    *,
    start_epoch: float | None = None,
    max_offers: int | None = None,
):
    """Read the frozen offer parquet in deterministic causal order."""

    sql = (
        f"SELECT {_OFFER_COLUMNS}, "
        "GREATEST(occurred_epoch, available_epoch, persisted_epoch) AS known_epoch "
        "FROM read_parquet(?)"
    )
    params: list[object] = [str(offers_parquet)]
    if start_epoch is not None:
        sql += " WHERE occurred_epoch >= ?"
        params.append(float(start_epoch))
    sql += " ORDER BY occurred_epoch, available_epoch, source_sequence"
    if max_offers is not None:
        sql = (
            f"SELECT * FROM ({sql}) ORDER BY occurred_epoch DESC, available_epoch "
            "DESC, source_sequence DESC LIMIT ?"
        )
        params.append(int(max_offers))
        sql = (
            f"SELECT * FROM ({sql}) ORDER BY occurred_epoch, available_epoch, "
            "source_sequence"
        )
    con = _connect()
    try:
        return _arrow(con, sql, params)
    finally:
        con.close()


def load_quote_grids(
    quotes_parquet: str | Path, *, start_epoch: float | None = None
) -> tuple[dict[str, tuple[np.ndarray, np.ndarray]], dict[str, np.ndarray]]:
    """Load bounded macro quotes as ``series -> (times, prices)`` sorted grids."""

    sql = (
        "SELECT occurred_epoch, available_epoch, persisted_epoch, series, price "
        "FROM read_parquet(?) WHERE series IN ("
        + ", ".join("?" for _ in QUOTE_SERIES)
        + ")"
    )
    params: list[object] = [str(quotes_parquet), *QUOTE_SERIES]
    if start_epoch is not None:
        sql += " AND occurred_epoch >= ?"
        params.append(float(start_epoch))
    sql += " ORDER BY known_epoch, occurred_epoch, series"
    sql = sql.replace(
        "ORDER BY known_epoch",
        "ORDER BY GREATEST(occurred_epoch, available_epoch, persisted_epoch)",
    )
    con = _connect()
    try:
        table = _arrow(con, sql, params)
    finally:
        con.close()
    occurred = _arrow_column(table, "occurred_epoch").astype(np.float64)
    available = _arrow_column(table, "available_epoch").astype(np.float64)
    persisted = _arrow_column(table, "persisted_epoch").astype(np.float64)
    known = np.maximum(np.maximum(occurred, available), persisted)
    series = _arrow_column(table, "series").astype(object)
    price = _arrow_column(table, "price").astype(np.float64)
    grids: dict[str, tuple[np.ndarray, np.ndarray]] = {}
    occurred_grid: dict[str, np.ndarray] = {}
    for name in QUOTE_SERIES:
        mask = series == name
        if not np.any(mask):
            grids[name] = (np.empty(0), np.empty(0))
            occurred_grid[name] = np.empty(0)
            continue
        low, high = EXTERNAL_PRICE_BOUNDS[name]
        mask &= (price >= low) & (price <= high) & np.isfinite(price)
        mask &= np.isfinite(known) & np.isfinite(occurred)
        times = known[mask]
        values = price[mask]
        stamps = occurred[mask]
        order = np.lexsort((stamps, times))
        t_ord = times[order]
        v_ord = values[order]
        s_ord = stamps[order]
        if s_ord.size > 1:
            run_max = np.maximum.accumulate(s_ord)
            keep = np.ones(s_ord.size, dtype=bool)
            keep[1:] = s_ord[1:] >= run_max[:-1]
            t_ord = t_ord[keep]
            v_ord = v_ord[keep]
            s_ord = s_ord[keep]
        grids[name] = (np.ascontiguousarray(t_ord), np.ascontiguousarray(v_ord))
        occurred_grid[name] = np.ascontiguousarray(s_ord)
    return grids, occurred_grid


def asof_quote(
    grid: tuple[np.ndarray, np.ndarray], epochs: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """Vectorized ``ASOF JOIN``: last quote known at or before each epoch."""

    times, prices = grid
    epochs = np.asarray(epochs, dtype=np.float64)
    if times.size == 0:
        return np.full(epochs.shape, np.nan), np.zeros(epochs.shape, dtype=np.int64)
    idx = np.searchsorted(times, epochs, side="right") - 1
    valid = idx >= 0
    safe = np.where(valid, idx, 0)
    values = np.where(valid, prices[safe], np.nan)
    return values, np.where(valid, idx, -1)



def annotate_offer_events(
    occurred_epoch: np.ndarray,
    submarket_code: np.ndarray,
    side_sign: np.ndarray,
    price_toman: np.ndarray,
    quantity: np.ndarray,
    is_eligible: np.ndarray,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Single chronological pass: ``dt_prev_s``, bitflags and primary token.

    ``dt_prev_s`` is the gap to the previous *eligible* offer of the same
    submarket (``nan`` when there is none).  Book jumps and crossed quotes are
    measured against the last accepted same-submarket print only, so the pass is
    strictly backward-looking.
    """

    n = occurred_epoch.size
    dt_prev = np.full(n, np.nan, dtype=np.float32)
    flags = np.zeros(n, dtype=np.uint16)
    codes = np.zeros(n, dtype=np.int16)
    last_epoch: dict[int, float] = {}
    last_price: dict[int, float] = {}
    last_buy: dict[int, float] = {}
    last_sell: dict[int, float] = {}
    occurred_list = occurred_epoch.tolist()
    submarket_list = submarket_code.tolist()
    side_list = side_sign.tolist()
    price_list = price_toman.tolist()
    quantity_list = quantity.tolist()
    eligible_list = is_eligible.tolist()
    for i in range(n):
        sub = int(submarket_list[i])
        side = int(side_list[i])
        price = float(price_list[i])
        qty = float(quantity_list[i])
        finite_price = math.isfinite(price) and price > 0.0
        reference = last_price.get(sub)
        if eligible_list[i] and finite_price:
            previous = last_epoch.get(sub)
            if previous is not None:
                gap = float(occurred_list[i]) - previous
                dt_prev[i] = gap
            last_epoch[sub] = float(occurred_list[i])
            last_price[sub] = price
        else:
            previous = last_epoch.get(sub)
            if previous is not None:
                dt_prev[i] = float(occurred_list[i]) - previous
        bit = 0
        if math.isfinite(float(dt_prev[i])) and float(dt_prev[i]) < 2.0:
            bit |= FLAG_BURST
        if finite_price:
            bucket = digit_bucket(price)
            if _is_odd_digit(price):
                bit |= FLAG_ODD_DIGIT
            if side < 0 and 80 <= bucket < 100:
                bit |= FLAG_HIGH8090_SELL
            if side > 0 and 30 <= bucket < 70 and bucket != 50:
                bit |= FLAG_MID3060_BUY
            if int(round(price)) % 10_000 == 5_000:
                bit |= FLAG_RARE5K
            if reference is not None:
                move = price - reference
                if move >= 300_000.0:
                    bit |= FLAG_JUMP_UP
                elif move <= -300_000.0:
                    bit |= FLAG_JUMP_DN
            if side > 0:
                sell = last_sell.get(sub)
                if sell is not None and price >= sell:
                    bit |= FLAG_CROSSED
                last_buy[sub] = price
            elif side < 0:
                buy = last_buy.get(sub)
                if buy is not None and price <= buy:
                    bit |= FLAG_CROSSED
                last_sell[sub] = price
        flags[i] = bit
        codes[i] = event_code_for_offer(
            sub, side, qty >= 10.0 and finite_price
        )
    return dt_prev, flags, codes



def build_unified_event_tape(
    offers_parquet: str | Path,
    quotes_parquet: str | Path,
    *,
    max_offers: int | None = None,
    start_epoch: float | None = None,
) -> EventTape:
    """Build the causal unified event tape from the frozen research exports.

    Every quote join is a strict ``ASOF JOIN`` on
    ``effective_known_epoch = max(occurred, available, persisted)`` with
    deterministic ``(occurred, source_sequence)`` tie-breaking, so a quote that
    becomes known one second after an offer can never reach that offer.
    """

    table = load_offer_frame(
        offers_parquet, start_epoch=start_epoch, max_offers=max_offers
    )
    if table.num_rows == 0:
        raise ValueError("no offers matched the requested window")
    occurred = _arrow_column(table, "occurred_epoch").astype(np.float64)
    available = _arrow_column(table, "available_epoch").astype(np.float64)
    persisted = _arrow_column(table, "persisted_epoch").astype(np.float64)
    source_sequence = _arrow_column(table, "source_sequence").astype(np.int64)
    trade_form = _arrow_column(table, "trade_form").astype(object)
    settlement = _arrow_column(table, "settlement").astype(object)
    side = _arrow_column(table, "side").astype(object)
    raw_price = _arrow_column(table, "raw_price_toman").astype(np.float64)
    quantity = _arrow_column(table, "quantity").astype(np.float64)
    eligible = _arrow_column(table, "is_ml_spot_eligible").astype(bool)
    conditional = _arrow_column(table, "is_conditional").astype(bool)
    quality = _arrow_column(table, "quality_state").astype(object)
    known = np.maximum(np.maximum(occurred, available), persisted)

    submarket = np.full(occurred.size, OTHER_SUBMARKET, dtype=np.int8)
    for key, code in SUBMARKET_CODES.items():
        submarket[
            (trade_form == key[0]) & (settlement == key[1])
        ] = code
    side_sign = np.where(side == "BUY", 1, np.where(side == "SELL", -1, 0)).astype(
        np.int8
    )
    clean = raw_price.copy()
    rejected = np.asarray(
        [(str(q or "").strip().upper() == "REJECTED") for q in quality], dtype=bool
    )
    clean[rejected] = np.nan
    eligible = eligible & ~rejected & ~conditional & np.isfinite(clean) & (clean > 0.0)

    price_after, despike_status = causal_despike_offers(
        occurred, submarket, clean, eligible
    )
    eligible = eligible & np.isfinite(price_after) & (price_after > 0.0)
    dt_prev, flags, codes = annotate_offer_events(
        occurred, submarket, side_sign, price_after, quantity, eligible
    )

    quote_grid, quote_occurred = load_quote_grids(
        quotes_parquet,
        start_epoch=(start_epoch - 2 * 86_400) if start_epoch is not None else None,
    )
    xau, xau_idx = asof_quote(quote_grid["XAUUSD"], known)
    paxg, paxg_idx = asof_quote(quote_grid["PAXG"], known)
    gold_usd = np.where(np.isfinite(xau), xau, paxg)
    today, today_idx = asof_quote(quote_grid["HERAT_TODAY"], known)
    tomorrow, tomorrow_idx = asof_quote(quote_grid["HERAT_TOMORROW"], known)
    unspecified, unspecified_idx = asof_quote(quote_grid["HERAT_UNSPECIFIED"], known)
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
    valid = np.isfinite(parity) & (parity > 0.0) & np.isfinite(price_after)
    bubble[valid] = BPS * np.log(price_after[valid] / parity[valid])
    bar_bucket = (
        ((occurred.astype(np.int64) + BAR_SECONDS - 1) // BAR_SECONDS) * BAR_SECONDS
    )

    known_order = np.lexsort(
        (source_sequence, occurred, known)
    ).astype(np.int64)
    return EventTape(
        occurred_epoch=occurred,
        effective_known_epoch=known,
        source_sequence=source_sequence,
        submarket_code=submarket,
        side_sign=side_sign,
        clean_price_toman=price_after,
        quantity=quantity,
        is_ml_spot_eligible=eligible,
        is_paper_normal_tomorrow=submarket == TARGET_SUBMARKET,
        event_code=codes,
        event_flags=flags,
        offer_bubble_bps=bubble,
        parity_toman=parity,
        dt_prev_s=dt_prev,
        bar_bucket_id=bar_bucket,
        quote_grid=quote_grid,
        known_order=known_order,
        despike_status=despike_status,
        quote_occurred=quote_occurred,
    )



QUOTE_FEATURE_NAMES: tuple[str, ...] = (
    "union_to_parity_bps",
    "gold_aggregate_to_parity_bps",
    "paxg_xau_spread_bps",
    "usdt_herat_spread_bps",
    "herat_tomorrow_today_carry_bps",
    "xau_ret_15m_bps",
    "xau_ret_60m_bps",
    "xau_ret_240m_bps",
    "herat_ret_15m_bps",
    "herat_ret_60m_bps",
    "usdt_ret_60m_bps",
    "parity_ret_15m_bps",
    "parity_ret_60m_bps",
    "xau_up_shock_60m_bps",
    "xau_down_shock_60m_bps",
    "xau_vol_60m_bps",
    "herat_vol_60m_bps",
    "xau_age_seconds",
    "herat_age_seconds",
    "usdt_age_seconds",
    "xau_weekend_closed",
)
CONTROL_FEATURE_NAMES: tuple[str, ...] = (
    "bubble_level_bps",
    "bubble_vs_recent_center_bps",
)
SESSION_FEATURE_NAMES: tuple[str, ...] = (
    "tehran_hour_sin",
    "tehran_hour_cos",
    "tehran_session_progress",
)
INTRABAR_FEATURE_NAMES: tuple[str, ...] = (
    "intrabar_offer_count",
    "intrabar_ofi_qty_15m",
    "intrabar_slope_bps",
    "intrabar_range_bps",
    "intrabar_v_up_ratio",
    "intrabar_v_dn_ratio",
    "intrabar_crossed_count",
    "intrabar_odd_digit_share_15m",
    "intrabar_burst_share_15m",
    "intrabar_silent_ignition_15m_bps",
    "submarket_physical_tmr_spread_bps",
    "submarket_swim_spread_bps",
    "submarket_physical_tmr_share",
    "submarket_swim_share",
    "submarket_reverse_share",
)
FEATURE_NAMES: tuple[str, ...] = (
    CONTROL_FEATURE_NAMES
    + SESSION_FEATURE_NAMES
    + QUOTE_FEATURE_NAMES
    + INTRABAR_FEATURE_NAMES
)
BAR_SEQ_CHANNELS: tuple[str, ...] = (
    "bubble_lag_5m_bps",
    "union_to_parity_bps",
    "paxg_xau_spread_bps",
    "usdt_herat_spread_bps",
    "xau_ret_15m_bps",
    "herat_ret_15m_bps",
    "intrabar_ofi_qty_15m",
    "intrabar_slope_bps",
    "intrabar_range_bps",
)
OFFER_SEQ_CHANNELS: tuple[str, ...] = (
    "log1p_dt_prev_s",
    "offer_rel_to_bar_bps",
    "side_sign",
    "log1p_quantity",
    "submarket_norm",
    "is_odd_digit",
    "is_crossed",
    "burst_lt2s",
)
TTM_COVARIATES: tuple[str, ...] = (
    "union_to_parity_bps",
    "paxg_xau_spread_bps",
    "usdt_herat_spread_bps",
    "xau_ret_60m_bps",
    "herat_ret_60m_bps",
    "intrabar_ofi_qty_15m",
    "intrabar_slope_bps",
    "tehran_hour_sin",
)


@dataclass
class LabBarDataset:
    """Causal 5m bubble bars with quote, microstructure and sequence tensors."""

    bar_end_epoch: np.ndarray
    bubble_bps: np.ndarray
    channel_price_toman: np.ndarray
    parity_price_toman: np.ndarray
    feature_names: tuple[str, ...]
    quote_feature_names: tuple[str, ...]
    control_feature_names: tuple[str, ...]
    intrabar_feature_names: tuple[str, ...]
    X: np.ndarray
    crosses_xau_weekend: np.ndarray
    bar_seq_tensor: np.ndarray
    offer_seq_tensor: np.ndarray
    bar_offer_slices: np.ndarray
    sequences: dict[str, tuple[np.ndarray, ...]] = field(default_factory=dict)
    bar_seconds: int = BAR_SECONDS
    ttm_covariates: tuple[str, ...] = TTM_COVARIATES
    tape_size: int = 0

    def __len__(self) -> int:
        return int(self.bar_end_epoch.size)

    @property
    def n_bars(self) -> int:
        return int(self.bar_end_epoch.size)

    def column(self, name: str) -> np.ndarray:
        try:
            idx = self.feature_names.index(name)
        except ValueError as exc:  # pragma: no cover - defensive
            raise KeyError(f"unknown lab feature: {name}") from exc
        return self.X[:, idx]

    def column_index(self, name: str) -> int:
        return self.feature_names.index(name)

    def matrix(self, names: tuple[str, ...] | list[str]) -> np.ndarray:
        return np.column_stack([self.column(name) for name in names]).astype(
            np.float32
        )

    def ttm_context_tensor(self, context_length: int = 512) -> np.ndarray:
        """``(N, 1 + len(TTM_COVARIATES), context_length)`` causal context."""

        channels = [self.bubble_bps.astype(np.float32)]
        channels.extend(
            self.column(name).astype(np.float32) for name in self.ttm_covariates
        )
        return _window_matrix(channels, context_length)

    def tail(self, max_bars: int | None) -> "LabBarDataset":
        if max_bars is None or max_bars >= self.n_bars:
            return self
        keep = slice(self.n_bars - int(max_bars), self.n_bars)
        sequences = {
            name: tuple(block[keep] for block in blocks)
            for name, blocks in self.sequences.items()
        }
        return LabBarDataset(
            bar_end_epoch=self.bar_end_epoch[keep],
            bubble_bps=self.bubble_bps[keep],
            channel_price_toman=self.channel_price_toman[keep],
            parity_price_toman=self.parity_price_toman[keep],
            feature_names=self.feature_names,
            quote_feature_names=self.quote_feature_names,
            control_feature_names=self.control_feature_names,
            intrabar_feature_names=self.intrabar_feature_names,
            X=self.X[keep],
            crosses_xau_weekend=self.crosses_xau_weekend[keep],
            bar_seq_tensor=self.bar_seq_tensor[keep],
            offer_seq_tensor=self.offer_seq_tensor[keep],
            bar_offer_slices=self.bar_offer_slices[keep],
            sequences=sequences,
            bar_seconds=self.bar_seconds,
            ttm_covariates=self.ttm_covariates,
            tape_size=self.tape_size,
        )



def _window_matrix(channels: list[np.ndarray], length: int) -> np.ndarray:
    """Right-aligned ``(N, C, length)`` windows, zero padded before ``t=0``."""

    length = int(length)
    arr = np.stack([np.asarray(values, dtype=np.float32) for values in channels])
    arr = np.nan_to_num(arr, nan=0.0, posinf=0.0, neginf=0.0)
    n_channels, n = arr.shape
    out = np.zeros((n, n_channels, length), dtype=np.float32)
    for i in range(n):
        start = max(0, i - length + 1)
        block = arr[:, start : i + 1]
        out[i, :, length - block.shape[1] :] = block
    return out


def _rolling_std(values: np.ndarray, window: int) -> np.ndarray:
    """Trailing standard deviation with a zero fallback for short windows."""

    values = np.nan_to_num(np.asarray(values, dtype=np.float64), nan=0.0)
    out = np.zeros(values.size, dtype=np.float64)
    if values.size == 0:
        return out
    csum = np.concatenate([[0.0], np.cumsum(values)])
    csum2 = np.concatenate([[0.0], np.cumsum(values * values)])
    for i in range(values.size):
        start = max(0, i - window + 1)
        count = i + 1 - start
        if count < 2:
            continue
        total = csum[i + 1] - csum[start]
        total2 = csum2[i + 1] - csum2[start]
        variance = (total2 - total * total / count) / (count - 1)
        out[i] = math.sqrt(max(variance, 0.0))
    return out


def _log_return_bps(current: np.ndarray, previous: np.ndarray) -> np.ndarray:
    current = np.asarray(current, dtype=np.float64)
    previous = np.asarray(previous, dtype=np.float64)
    out = np.zeros(current.size, dtype=np.float64)
    valid = (
        np.isfinite(current)
        & np.isfinite(previous)
        & (current > 0.0)
        & (previous > 0.0)
    )
    out[valid] = BPS * np.log(current[valid] / previous[valid])
    return out



def _quote_block(
    tape: EventTape, bar_epochs: np.ndarray
) -> tuple[dict[str, np.ndarray], np.ndarray, np.ndarray, np.ndarray]:
    """Vectorized quote features / parity / gold / Herat support for the bars."""

    grid = tape.quote_grid
    occurred_grid = tape.quote_occurred
    stamps = np.asarray(bar_epochs, dtype=np.float64)

    def series(name: str) -> tuple[np.ndarray, np.ndarray]:
        values, idx = asof_quote(grid[name], stamps)
        occurred = occurred_grid.get(name)
        if occurred is None or occurred.size == 0:
            return values, np.full(stamps.shape, np.nan)
        return values, np.where(idx >= 0, occurred[np.clip(idx, 0, None)], np.nan)

    xau, xau_stamp = series("XAUUSD")
    paxg, paxg_stamp = series("PAXG")
    today, today_stamp = series("HERAT_TODAY")
    tomorrow, tomorrow_stamp = series("HERAT_TOMORROW")
    unspecified, unspecified_stamp = series("HERAT_UNSPECIFIED")
    usdt, usdt_stamp = series("USDT_TOMAN")
    union, _ = series("GOLD_UNION")
    aggregate, _ = series("GOLD_AGGREGATE")

    gold = np.where(np.isfinite(xau), xau, paxg)
    gold_stamp = np.where(np.isfinite(xau), xau_stamp, paxg_stamp)
    use_today = np.isfinite(today) & (~np.isfinite(tomorrow) | (today > tomorrow))
    herat = np.where(
        use_today, today, np.where(np.isfinite(tomorrow), tomorrow, unspecified)
    )
    herat_stamp = np.where(
        use_today,
        today_stamp,
        np.where(np.isfinite(tomorrow), tomorrow_stamp, unspecified_stamp),
    )
    parity = np.asarray(
        [parity_price_toman(float(g), float(h)) for g, h in zip(gold, herat)],
        dtype=np.float64,
    )

    def lagged(name: str, seconds: int) -> np.ndarray:
        values, _ = asof_quote(grid[name], stamps - float(seconds))
        return values

    def lagged_parity(seconds: int) -> np.ndarray:
        xau_lag = lagged("XAUUSD", seconds)
        paxg_lag = lagged("PAXG", seconds)
        g = np.where(np.isfinite(xau_lag), xau_lag, paxg_lag)
        td = lagged("HERAT_TODAY", seconds)
        tm = lagged("HERAT_TOMORROW", seconds)
        un = lagged("HERAT_UNSPECIFIED", seconds)
        use_td = np.isfinite(td) & (~np.isfinite(tm) | (td > tm))
        h = np.where(use_td, td, np.where(np.isfinite(tm), tm, un))
        return np.asarray(
            [parity_price_toman(float(a), float(b)) for a, b in zip(g, h)],
            dtype=np.float64,
        )

    def spread_bps(numerator: np.ndarray, denominator: np.ndarray) -> np.ndarray:
        out = np.zeros(numerator.size, dtype=np.float64)
        valid = (
            np.isfinite(numerator)
            & np.isfinite(denominator)
            & (numerator > 0.0)
            & (denominator > 0.0)
        )
        out[valid] = BPS * np.log(numerator[valid] / denominator[valid])
        return np.clip(out, -5_000.0, 5_000.0)

    features: dict[str, np.ndarray] = {}
    features["union_to_parity_bps"] = spread_bps(union, parity)
    features["gold_aggregate_to_parity_bps"] = spread_bps(aggregate, parity)
    features["paxg_xau_spread_bps"] = spread_bps(paxg, xau)
    features["usdt_herat_spread_bps"] = spread_bps(usdt, herat)
    features["herat_tomorrow_today_carry_bps"] = spread_bps(tomorrow, today)
    features["xau_ret_15m_bps"] = _log_return_bps(xau, lagged("XAUUSD", 900))
    features["xau_ret_60m_bps"] = _log_return_bps(xau, lagged("XAUUSD", 3_600))
    features["xau_ret_240m_bps"] = _log_return_bps(xau, lagged("XAUUSD", 14_400))
    features["herat_ret_15m_bps"] = _log_return_bps(
        herat, lagged("HERAT_TOMORROW", 900)
    )
    features["herat_ret_60m_bps"] = _log_return_bps(
        herat, lagged("HERAT_TOMORROW", 3_600)
    )
    features["usdt_ret_60m_bps"] = _log_return_bps(usdt, lagged("USDT_TOMAN", 3_600))
    parity_15 = lagged_parity(900)
    parity_60 = lagged_parity(3_600)
    features["parity_ret_15m_bps"] = _log_return_bps(parity, parity_15)
    features["parity_ret_60m_bps"] = _log_return_bps(parity, parity_60)
    features["xau_up_shock_60m_bps"] = np.maximum(features["xau_ret_60m_bps"], 0.0)
    features["xau_down_shock_60m_bps"] = np.minimum(features["xau_ret_60m_bps"], 0.0)
    features["xau_vol_60m_bps"] = _rolling_std(
        _log_return_bps(xau, lagged("XAUUSD", BAR_SECONDS)), 12
    )
    features["herat_vol_60m_bps"] = _rolling_std(
        _log_return_bps(herat, lagged("HERAT_TOMORROW", BAR_SECONDS)), 12
    )
    features["xau_age_seconds"] = np.nan_to_num(stamps - gold_stamp, nan=86_400.0)
    features["herat_age_seconds"] = np.nan_to_num(
        stamps - herat_stamp, nan=86_400.0
    )
    features["usdt_age_seconds"] = np.nan_to_num(stamps - usdt_stamp, nan=86_400.0)
    features["xau_weekend_closed"] = (
        features["xau_age_seconds"] > 12 * 3_600
    ).astype(np.float64)
    return features, parity, gold, herat



def _intrabar_row(
    occurred: np.ndarray,
    submarket: np.ndarray,
    side: np.ndarray,
    price: np.ndarray,
    quantity: np.ndarray,
    flags: np.ndarray,
    bar_price: float,
    parity_move_bps: float,
) -> list[float]:
    """One row of lagged ``(t - 600, t - 300]`` microstructure geometry."""

    count = int(occurred.size)
    if count == 0:
        return [0.0] * len(INTRABAR_FEATURE_NAMES)
    finite = np.isfinite(price) & (price > 0.0)
    if not np.any(finite):
        return [0.0] * len(INTRABAR_FEATURE_NAMES)
    occurred = occurred[finite]
    submarket = submarket[finite]
    side = side[finite]
    price = price[finite]
    quantity = quantity[finite]
    flags = flags[finite]
    log_price = BPS * np.log(price)
    x = (occurred - occurred[0]) / float(BAR_SECONDS)
    if x.size >= 3 and float(x[-1]) > 0.0:
        x_centered = x - x.mean()
        denominator = float((x_centered * x_centered).sum())
        slope = float((x_centered * (log_price - log_price.mean())).sum() / denominator) if denominator > 0 else 0.0
    else:
        slope = 0.0
    diffs = np.diff(log_price)
    ups = int(np.sum(diffs > 0.0))
    downs = int(np.sum(diffs < 0.0))
    target = submarket == TARGET_SUBMARKET
    last_target = float(price[np.flatnonzero(target)[-1]]) if np.any(target) else bar_price
    phys = np.flatnonzero(submarket == PHYSICAL_TOMORROW_SUBMARKET)
    swim = np.flatnonzero(submarket == SWIM_SUBMARKET)
    reverse = np.flatnonzero(submarket == REVERSE_SUBMARKET)

    def spread(rows: np.ndarray) -> float:
        if rows.size == 0 or last_target <= 0.0:
            return 0.0
        value = float(price[rows[-1]])
        if value <= 0.0:
            return 0.0
        return float(np.clip(BPS * math.log(value / last_target), -5_000.0, 5_000.0))

    channel_move = float(log_price[-1] - log_price[0])
    return [
        float(count),
        float(np.sum(side.astype(np.float64) * quantity)),
        slope,
        float(np.clip(log_price.max() - log_price.min(), 0.0, 10_000.0)),
        float((ups + 1.0) / (downs + 1.0)),
        float((downs + 1.0) / (ups + 1.0)),
        float(np.count_nonzero(flags & FLAG_CROSSED)),
        float(np.mean((flags & FLAG_ODD_DIGIT) != 0)),
        float(np.mean((flags & FLAG_BURST) != 0)),
        float(np.clip(channel_move - parity_move_bps, -5_000.0, 5_000.0)),
        spread(phys),
        spread(swim),
        float(phys.size / count),
        float(swim.size / count),
        float(reverse.size / count),
    ]



def build_lab_bar_dataset(
    tape: EventTape,
    *,
    bar_seconds: int = BAR_SECONDS,
    seq_offer_len: int = 128,
    seq_bar_len: int = 32,
    min_offers_per_bar: int = 2,
    start_epoch: float | None = None,
    end_epoch: float | None = None,
    max_bars: int | None = None,
) -> LabBarDataset:
    """Assemble the causal 5m bar dataset (quote + lagged microstructure).

    Bar ``t`` uses:

    * eligible ``PAPER_NORMAL/TOMORROW`` offers with ``occurred in (t-300, t]``
      and ``effective_known <= t`` for its own price (median, ``>=2`` offers);
    * macro quotes known at ``<= t``;
    * private microstructure strictly from ``effective_known in (t-600, t-300]``.
    """

    occurred = tape.occurred_epoch
    known = tape.effective_known_epoch
    price = tape.clean_price_toman
    eligible = (
        tape.is_ml_spot_eligible
        & tape.is_paper_normal_tomorrow
        & np.isfinite(price)
        & (price > 0.0)
    )
    if not np.any(eligible):
        raise ValueError("no eligible paper-normal offers in the tape")
    eligible_positions = np.flatnonzero(eligible)
    e_occurred = occurred[eligible_positions]
    e_known = known[eligible_positions]
    e_price = price[eligible_positions]

    first = int(math.floor(float(occurred.min()) / bar_seconds) * bar_seconds) + bar_seconds
    last = int(math.ceil(float(known.max()) / bar_seconds) * bar_seconds)
    if start_epoch is not None:
        first = max(
            first, int(math.ceil(float(start_epoch) / bar_seconds) * bar_seconds)
        )
    if end_epoch is not None:
        last = min(last, int(math.floor(float(end_epoch) / bar_seconds) * bar_seconds))

    bar_rows: list[tuple[int, float, int, int]] = []
    for t in range(first, last + 1, bar_seconds):
        if not is_bar_close_in_session(t):
            continue
        lo = int(np.searchsorted(e_occurred, t - bar_seconds, side="right"))
        hi = int(np.searchsorted(e_occurred, t, side="right"))
        if hi <= lo:
            continue
        window = np.arange(lo, hi)
        window = window[e_known[window] <= t]
        if window.size < min_offers_per_bar:
            continue
        bar_price = float(np.median(e_price[window]))
        if not (math.isfinite(bar_price) and bar_price > 0.0):
            continue
        bar_rows.append((t, bar_price, lo, hi))
    if not bar_rows:
        raise ValueError("no bars could be formed from the tape")

    bar_epochs = np.asarray([row[0] for row in bar_rows], dtype=np.int64)
    channel_price = np.asarray([row[1] for row in bar_rows], dtype=np.float64)
    quote_features, parity, _gold, _herat = _quote_block(tape, bar_epochs)
    bubble = np.zeros(bar_epochs.size, dtype=np.float64)
    valid = np.isfinite(parity) & (parity > 0.0)
    bubble[valid] = BPS * np.log(channel_price[valid] / parity[valid])

    # Trailing 60-bar centre for the control feature.
    center = _rolling_median(bubble, 60)
    intrabar = np.zeros((bar_epochs.size, len(INTRABAR_FEATURE_NAMES)), dtype=np.float64)
    slices = np.zeros((bar_epochs.size, 2), dtype=np.int64)

    known_eff = tape.known_effective
    known_order = tape.known_order
    eligible_in_known = eligible[known_order]
    eligible_positions_in_order = np.flatnonzero(eligible_in_known)
    eligible_prefix = np.concatenate([[0], np.cumsum(eligible_in_known)]).astype(np.int64)
    sub_known = tape.submarket_code[known_order]
    side_known = tape.side_sign[known_order]
    price_known = tape.clean_price_toman[known_order]
    qty_known = tape.quantity[known_order]
    flags_known = tape.event_flags[known_order]
    occurred_known = tape.occurred_epoch[known_order]
    parity_known = tape.parity_toman[known_order]

    offer_seq = np.zeros(
        (bar_epochs.size, len(OFFER_SEQ_CHANNELS), seq_offer_len), dtype=np.float32
    )
    for row, epoch in enumerate(bar_epochs.tolist()):
        lo = int(np.searchsorted(known_eff, epoch - 2 * bar_seconds, side="right"))
        hi = int(np.searchsorted(known_eff, epoch - bar_seconds, side="right"))
        slices[row] = (lo, hi)
        first_pos = eligible_prefix[lo]
        stop_pos = eligible_prefix[hi]
        rows = eligible_positions_in_order[first_pos:stop_pos]
        lagged_ref_price = (
            float(channel_price[row - 1])
            if row > 0
            else (float(parity[row]) if parity[row] > 0.0 else float("nan"))
        )
        if rows.size:
            window_parity = parity_known[rows]
            parity_move = _safe_return_bps(window_parity[-1], window_parity[0])
            target_mask = sub_known[rows] == TARGET_SUBMARKET
            fallback_price = (
                float(np.median(price_known[rows[target_mask]]))
                if np.any(target_mask)
                else float(np.median(price_known[rows]))
            )
            if not math.isfinite(fallback_price) or fallback_price <= 0.0:
                fallback_price = lagged_ref_price
            intrabar[row] = _intrabar_row(
                occurred_known[rows],
                sub_known[rows],
                side_known[rows],
                price_known[rows],
                qty_known[rows],
                flags_known[rows],
                float(fallback_price),
                float(parity_move),
            )
        if stop_pos > 0:
            seq_start = max(0, stop_pos - seq_offer_len)
            seq_order_rows = known_order[eligible_positions_in_order[seq_start:stop_pos]]
            seq_ref = (
                lagged_ref_price
                if math.isfinite(lagged_ref_price) and lagged_ref_price > 0.0
                else float(np.median(tape.clean_price_toman[seq_order_rows]))
            )
            channels = _offer_channels(seq_order_rows, tape, float(seq_ref))
            offer_seq[row, :, seq_offer_len - channels.shape[1] :] = channels


    intrabar = np.nan_to_num(intrabar, nan=0.0, posinf=0.0, neginf=0.0)
    feature_arrays: list[np.ndarray] = [
        np.nan_to_num(bubble, nan=0.0),
        np.nan_to_num(bubble - center, nan=0.0),
    ]
    session = tehran_session_features(bar_epochs)
    feature_arrays.extend(
        np.nan_to_num(session[name], nan=0.0) for name in SESSION_FEATURE_NAMES
    )
    feature_arrays.extend(
        np.nan_to_num(quote_features[name], nan=0.0) for name in QUOTE_FEATURE_NAMES
    )
    feature_arrays.extend(intrabar[:, column] for column in range(intrabar.shape[1]))
    X = np.column_stack(feature_arrays).astype(np.float32)
    X = np.clip(np.nan_to_num(X, nan=0.0, posinf=0.0, neginf=0.0), -1e6, 1e6)

    bar_index = {name: FEATURE_NAMES.index(name) for name in FEATURE_NAMES}
    lag_bubble = np.concatenate([[0.0], bubble[:-1]])
    seq_channels = [
        lag_bubble,
        X[:, bar_index["union_to_parity_bps"]],
        X[:, bar_index["paxg_xau_spread_bps"]],
        X[:, bar_index["usdt_herat_spread_bps"]],
        X[:, bar_index["xau_ret_15m_bps"]],
        X[:, bar_index["herat_ret_15m_bps"]],
        X[:, bar_index["intrabar_ofi_qty_15m"]],
        X[:, bar_index["intrabar_slope_bps"]],
        X[:, bar_index["intrabar_range_bps"]],
    ]
    bar_seq = _window_matrix(seq_channels, seq_bar_len)
    weekend = np.asarray(
        quote_features["xau_weekend_closed"] > 0.5, dtype=bool
    )

    dataset = LabBarDataset(
        bar_end_epoch=bar_epochs,
        bubble_bps=bubble,
        channel_price_toman=channel_price,
        parity_price_toman=parity,
        feature_names=FEATURE_NAMES,
        quote_feature_names=QUOTE_FEATURE_NAMES,
        control_feature_names=CONTROL_FEATURE_NAMES,
        intrabar_feature_names=INTRABAR_FEATURE_NAMES,
        X=X,
        crosses_xau_weekend=weekend,
        bar_seq_tensor=bar_seq,
        offer_seq_tensor=offer_seq,
        bar_offer_slices=slices,
        sequences={
            "offer_known_order": (
                known_order,
                known_eff,
                eligible_in_known.astype(bool),
            )
        },
        bar_seconds=int(bar_seconds),
        tape_size=len(tape),
    )
    return dataset.tail(max_bars)


def _safe_return_bps(numerator: float, denominator: float) -> float:
    try:
        numerator = float(numerator)
        denominator = float(denominator)
    except (TypeError, ValueError):
        return 0.0
    if not (
        math.isfinite(numerator)
        and math.isfinite(denominator)
        and numerator > 0.0
        and denominator > 0.0
    ):
        return 0.0
    return float(np.clip(BPS * math.log(numerator / denominator), -5_000.0, 5_000.0))


def _rolling_median(values: np.ndarray, window: int) -> np.ndarray:
    values = np.asarray(values, dtype=np.float64)
    out = np.zeros(values.size, dtype=np.float64)
    for i in range(values.size):
        start = max(0, i - window + 1)
        block = values[start : i + 1]
        block = block[np.isfinite(block)]
        out[i] = float(np.median(block)) if block.size else 0.0
    return out


def _offer_channels(
    offer_rows: np.ndarray, tape: EventTape, bar_price: float
) -> np.ndarray:
    """``(8, k)`` strictly causal offer-sequence channels for one bar."""

    rows = np.asarray(offer_rows, dtype=np.int64)
    if rows.size == 0:
        return np.zeros((len(OFFER_SEQ_CHANNELS), 0), dtype=np.float32)
    dt_prev = np.nan_to_num(
        tape.dt_prev_s[rows].astype(np.float64), nan=3_600.0, posinf=3_600.0
    )
    price = tape.clean_price_toman[rows]
    rel = np.zeros(price.size, dtype=np.float64)
    valid = np.isfinite(price) & (price > 0.0) & (bar_price > 0.0)
    rel[valid] = np.clip(BPS * np.log(price[valid] / bar_price), -5_000.0, 5_000.0)
    flags = tape.event_flags[rows]
    channels = np.vstack(
        [
            np.log1p(np.clip(dt_prev, 0.0, 86_400.0)),
            rel,
            tape.side_sign[rows].astype(np.float64),
            np.log1p(np.clip(tape.quantity[rows], 0.0, 1e6)),
            tape.submarket_code[rows].astype(np.float64) / 6.0,
            ((flags & FLAG_ODD_DIGIT) != 0).astype(np.float64),
            ((flags & FLAG_CROSSED) != 0).astype(np.float64),
            ((flags & FLAG_BURST) != 0).astype(np.float64),
        ]
    )
    return channels.astype(np.float32)

