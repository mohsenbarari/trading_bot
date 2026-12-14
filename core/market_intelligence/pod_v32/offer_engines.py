"""Exact dual-engine offer schema (Engine A ``158`` and Engine B ``128x26``).

This module is pure Python standard library.  It never imports ``numpy``,
``pandas``, ``scipy``, ``torch`` or ``requests`` and performs no I/O, network,
model or feature-flag side effect, so it runs under both ``/usr/bin/python3``
and the research virtualenv.

Engine A copies the 158 ordered column names of
``docs/architecture/POD_V32_REV3_OFFER_SCHEMA_PROPOSAL_20261213.json`` verbatim
and keeps the extra diagnostics strictly outside the 158-element model vector.
Engine B keeps the 26 named channels (``[128, 26]``), four external masks and
the separate six-value ``skipped_burst`` summary, processing every accepted
primary event *before* right-aligning the trailing 128 selected ids.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
import math
from types import MappingProxyType
from typing import Any

# ---------------------------------------------------------------------------
# Engine A - exact 158 ordered columns (verbatim from the Rev 3 proposal)
# ---------------------------------------------------------------------------

ENGINE_A_COLUMNS: tuple[str, ...] = (
    "dt_prev_s",
    "same_sec_cluster_size",
    "side_flip_rate_60s",
    "side_flip_rate_300s",
    "same_side_streak_last",
    "same_side_streak_max_60s",
    "same_side_streak_max_300s",
    "same_qty_streak_last",
    "same_qty_streak_max_60s",
    "same_qty_streak_max_300s",
    "same_price_streak_last",
    "same_price_streak_max_60s",
    "same_price_streak_max_300s",
    "same_ending_streak_last",
    "same_ending_streak_max_60s",
    "same_ending_streak_max_300s",
    "same_submarket_streak_last",
    "same_submarket_streak_max_60s",
    "same_submarket_streak_max_300s",
    "dup_1s",
    "dup_5s",
    "dup_15s",
    "dup_60s",
    "dup_300s",
    "velocity_10s",
    "velocity_60s",
    "velocity_300s",
    "ofi_count_15s",
    "ofi_qty_15s",
    "ofi_count_60s",
    "ofi_qty_60s",
    "ofi_count_300s",
    "ofi_qty_300s",
    "ofi_count_900s",
    "ofi_qty_900s",
    "share_lot1_60s",
    "share_lot2_60s",
    "share_lot3_60s",
    "ofi_lot3_60s",
    "share_lot1_300s",
    "share_lot2_300s",
    "share_lot3_300s",
    "ofi_lot3_300s",
    "last_lot1",
    "last_lot2",
    "last_lot3",
    "last_lot_gt3",
    "consec_lot3_max_300s",
    "share_nonround_100k_60s",
    "share_nonround_100k_300s",
    "share_nonround_50k_60s",
    "share_nonround_50k_300s",
    "share_nonround_10k_60s",
    "share_nonround_10k_300s",
    "share_nonround_5k_60s",
    "share_nonround_5k_300s",
    "rare_ending_freq_60s",
    "rare_ending_freq_300s",
    "cond_count_60s",
    "cond_share_60s",
    "cond_ofi_60s",
    "cond_count_300s",
    "cond_share_300s",
    "cond_ofi_300s",
    "cond_count_900s",
    "cond_share_900s",
    "cond_spread_vs_spot_bps_60s",
    "cond_spread_vs_spot_bps_300s",
    "cond_spread_vs_spot_bps_900s",
    "share_phys_tmr_300s",
    "share_phys_tmr_900s",
    "spread_phys_tmr_vs_spot_bps",
    "share_pn_tdy_300s",
    "share_pn_tdy_900s",
    "spread_pn_tdy_vs_spot_bps",
    "share_swim_tmr_300s",
    "share_swim_tmr_900s",
    "spread_swim_tmr_vs_spot_bps",
    "share_rev_tmr_300s",
    "share_rev_tmr_900s",
    "spread_rev_tmr_vs_spot_bps",
    "share_phys_tdy_300s",
    "share_phys_tdy_900s",
    "spread_phys_tdy_vs_spot_bps",
    "buy_price_chase_32",
    "sell_undercut_pressure_32",
    "net_quote_step_16",
    "net_quote_step_32",
    "net_quote_step_64",
    "step_accel_16_vs_64",
    "rel_price_mean_64",
    "rel_price_std_64",
    "dt_accel_16_vs_128",
    "arrival_rate_16_vs_64",
    "signed_burst_accel_32",
    "same_sec_signed_pressure_32",
    "buy_absorption_32",
    "sell_absorption_32",
    "price_impact_per_lot_32",
    "qty_ratio_16_vs_128",
    "qty_ratio_32_vs_64",
    "buy_large_lot_share_64",
    "sell_large_lot_share_64",
    "same_qty_signed_32",
    "coded_10k_signed_64",
    "coded_100k_signed_64",
    "dup5s_signed_32",
    "rare_ending_signed_64",
    "cond_signed_32",
    "cond_rel_price_bias_64",
    "non_spot_vs_spot_ofi_64",
    "p_buy_given_buy_64",
    "p_sell_given_sell_64",
    "side_autocorr_64",
    "flip_accel_16_vs_64",
    "buy_above_sell_rate_60s",
    "buy_above_sell_rate_300s",
    "buy_above_sell_rate_900s",
    "sell_below_buy_rate_60s",
    "sell_below_buy_rate_300s",
    "sell_below_buy_rate_900s",
    "crossed_net_imb_60s",
    "crossed_net_imb_300s",
    "crossed_net_imb_900s",
    "crossed_depth_net_bps_300s",
    "crossed_depth_net_bps_900s",
    "crossed_qty_imb_300s",
    "virtual_spread_bps_last",
    "virtual_spread_mean_300s",
    "virtual_spread_z_900s",
    "inverted_time_share_300s",
    "buy_eq_sell_rate_60s",
    "buy_eq_sell_rate_300s",
    "buy_eq_sell_rate_900s",
    "sell_eq_buy_rate_60s",
    "sell_eq_buy_rate_300s",
    "sell_eq_buy_rate_900s",
    "locked_net_imb_300s",
    "locked_net_imb_900s",
    "exact_lock_rate_300s",
    "repeat_sell_contact_rate_300s",
    "repeat_buy_contact_rate_300s",
    "locked_to_crossed_ratio_300s",
    "sell_open_approach_rate_60s",
    "sell_open_approach_rate_300s",
    "sell_open_approach_rate_900s",
    "buy_open_approach_rate_60s",
    "buy_open_approach_rate_300s",
    "buy_open_approach_rate_900s",
    "sell_approach_minus_retreat_300s",
    "buy_approach_minus_retreat_300s",
    "approach_net_imb_300s",
    "approach_net_imb_900s",
    "approach_to_lock_net_300s",
    "approach_to_cross_net_300s",
    "net_spread_compression_bps_300s",
    "spread_collapse_asymmetry_300s",
    "crossed_vs_approach_divergence_300s",
)

ENGINE_A_SHAPE: tuple[int, ...] = (158,)
ENGINE_A_BLOCK_SLICES: Mapping[str, tuple[int, int]] = MappingProxyType(
    {
        "base": (0, 84),
        "relational": (84, 115),
        "cross": (115, 127),
        "spread": (127, 131),
        "locks": (131, 143),
        "approach": (143, 156),
        "interactions": (156, 158),
    }
)

ENGINE_A_DIAGNOSTIC_NAMES: tuple[str, ...] = (
    "exact_eq",
    "inverted_event_share_300s",
    "valid_reference_time_fraction_300s",
    "distinct_opposing_updates",
    "repeat_contact_count_at_level",
    "actual_spread_change",
    "observed_extrema_gap",
    "causal_age_of_opposing_sec",
)

# Tokens that may never appear in a pure-mode feature vector, manifest or
# diagnostic payload: they are realized/future availability targets.
FORBIDDEN_PURE_MODE_TOKENS: tuple[str, ...] = (
    "ret_par",
    "ret_bub",
    "realized_",
    "_realized",
    "future_label",
    "future_target",
    "label_available",
    "abshodeh_total",
)


def assert_pure_mode_clean(columns_or_ast: Any) -> None:
    """Raise immediately if a realized/future target name leaks into outputs.

    Accepts a string, an iterable of strings, a mapping (keys are inspected),
    or a parsed :mod:`ast` node (every string constant is inspected).  This is
    deliberately schema-agnostic so it can guard columns, feature names,
    manifest blocks, diagnostics keys and replay surfaces alike.
    """

    import ast  # local import keeps the module import surface tiny

    if isinstance(columns_or_ast, str):
        candidates: Iterable[Any] = (columns_or_ast,)
    elif isinstance(columns_or_ast, Mapping):
        candidates = columns_or_ast.keys()
    elif isinstance(columns_or_ast, ast.AST):
        candidates = (
            node.value
            for node in ast.walk(columns_or_ast)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        )
    elif isinstance(columns_or_ast, Iterable):
        candidates = columns_or_ast
    else:
        raise TypeError("columns_or_ast must be a string, iterable, mapping or AST")

    for candidate in candidates:
        if not isinstance(candidate, str):
            continue
        lowered = candidate.lower()
        for token in FORBIDDEN_PURE_MODE_TOKENS:
            if token in lowered:
                raise ValueError(
                    f"PURE_MODE_LEAK: forbidden token {token!r} in {candidate!r}"
                )


def _clip(value: float, lower: float, upper: float) -> float:
    if not math.isfinite(value):
        return 0.0
    return max(lower, min(upper, value))


def _safe_div(numerator: float, denominator: float, fill: float = 0.0) -> float:
    if denominator == 0.0 or not math.isfinite(denominator):
        return fill
    result = numerator / denominator
    return result if math.isfinite(result) else fill


def _mean(values: Sequence[float]) -> float:
    return math.fsum(values) / len(values) if values else 0.0


def _std(values: Sequence[float]) -> float:
    if len(values) < 2:
        return 0.0
    center = _mean(values)
    variance = math.fsum((value - center) ** 2 for value in values) / len(values)
    return math.sqrt(max(0.0, variance))


def _column_clip_bounds(name: str) -> tuple[float, float]:
    """Deterministic, documented clip bounds per column family."""

    # ``P1-01``: signed order-flow imbalance counts must never be clipped to
    # zero, so the sell-side negative tail (``-8``) survives intact.
    if name.startswith("ofi_count_"):
        return (-128.0, 128.0)
    # ``P1-01``: the arrival-rate acceleration ratio already lives in
    # ``[-1.0, 3.0]`` inside ``_relational_features``; deceleration (``< 0``)
    # and high acceleration (``> 1``) must not be truncated to ``[0, 1]``.
    if name == "arrival_rate_16_vs_64":
        return (-1.0, 3.0)
    if name.startswith("is_") or name.startswith("last_lot"):
        return (0.0, 1.0)
    if "share" in name or "_rate" in name or "freq" in name or "fraction" in name:
        return (0.0, 1.0)
    if name.startswith("p_buy") or name.startswith("p_sell"):
        return (0.0, 1.0)
    if "side_autocorr" in name or "signed" in name or "net_imb" in name:
        return (-1.0, 1.0)
    if name in ("inverted_time_share_300s", "exact_lock_rate_300s"):
        return (0.0, 1.0)
    if "count" in name or "streak" in name or "cluster_size" in name:
        return (0.0, 128.0)
    if "log1p" in name and "qty" in name:
        return (0.0, 1.0)
    if "ratio" in name:
        return (0.0, 8.0)
    if "z_900s" in name:
        return (-6.0, 6.0)
    if "dt_" in name:
        return (-900.0, 900.0)
    if "bps" in name:
        return (-250.0, 250.0)
    return (-250.0, 250.0)


def _column_unit(name: str) -> str:
    if "bps" in name:
        return "basis_points"
    if name.endswith("_s"):
        return "seconds"
    if "share" in name or "_rate" in name or "freq" in name or "fraction" in name:
        return "share_0_1"
    if "count" in name or "streak" in name or "cluster_size" in name:
        return "count"
    if "ratio" in name:
        return "ratio"
    return "index"


def _column_missing_fill(name: str) -> float:
    if name.startswith("p_buy") or name.startswith("p_sell"):
        return 0.5
    return 0.0


@dataclass(frozen=True)
class OfferFeatureManifestEntry:
    """One machine-readable Engine A column definition."""

    index: int
    name: str
    block: str
    unit: str
    missing_fill: float
    clip_bounds: tuple[float, float]


def _build_manifest() -> tuple[OfferFeatureManifestEntry, ...]:
    block_of: dict[int, str] = {}
    for block, (start, stop) in ENGINE_A_BLOCK_SLICES.items():
        for index in range(start, stop):
            block_of[index] = block
    entries = []
    for index, name in enumerate(ENGINE_A_COLUMNS):
        entries.append(
            OfferFeatureManifestEntry(
                index=index,
                name=name,
                block=block_of[index],
                unit=_column_unit(name),
                missing_fill=_column_missing_fill(name),
                clip_bounds=_column_clip_bounds(name),
            )
        )
    return tuple(entries)


OFFER_FEATURE_MANIFEST: tuple[OfferFeatureManifestEntry, ...] = _build_manifest()
OFFER_FEATURE_MANIFEST_BY_NAME: Mapping[str, OfferFeatureManifestEntry] = (
    MappingProxyType({entry.name: entry for entry in OFFER_FEATURE_MANIFEST})
)

assert len(ENGINE_A_COLUMNS) == 158, "Engine A must contain exactly 158 columns"
assert len(set(ENGINE_A_COLUMNS)) == 158, "Engine A columns must be unique"
assert ENGINE_A_BLOCK_SLICES["interactions"] == (156, 158)
assert len(OFFER_FEATURE_MANIFEST) == 158
assert_pure_mode_clean(ENGINE_A_COLUMNS)
assert_pure_mode_clean(ENGINE_A_DIAGNOSTIC_NAMES)
assert_pure_mode_clean({entry.name: entry for entry in OFFER_FEATURE_MANIFEST})

# ---------------------------------------------------------------------------
# Engine B - exact 26 channels, 4 masks, 6-value skipped summary, legacy map
# ---------------------------------------------------------------------------

ENGINE_B_CHANNELS: tuple[str, ...] = (
    "log1p_interarrival_s",
    "log1p_age_s",
    "reserved_zero_02",
    "own_offer_log_return_bps_div25",
    "reserved_zero_04",
    "reserved_zero_05",
    "signed_side",
    "signed_log1p_qty",
    "log1p_qty",
    "is_target_submarket",
    "is_burst",
    "is_odd_digit",
    "is_high8090_sell",
    "is_mid3060_buy",
    "is_rare5k",
    "is_crossed",
    "is_jump_up",
    "is_jump_dn",
    "is_cross_buy",
    "is_cross_sell",
    "is_lock",
    "is_open_approach",
    "signed_g_bps_div25",
    "signed_delta_g_bps_div25",
    "is_repeat_contact",
    "inverted_elapsed_frac",
)

ENGINE_B_SHAPE: tuple[int, ...] = (128, 26)
ENGINE_B_SEQUENCE_LENGTH = 128
ENGINE_B_RESERVED_ZERO_INDICES: tuple[int, ...] = (2, 4, 5)
ENGINE_B_SUBSLICES: Mapping[str, tuple[int, int]] = MappingProxyType(
    {
        # Microstructure / aggressor flag block.
        "microstructure_flags": (10, 18),
        # Relation state block (cross/lock/approach/gap/contact).
        "relation_state": (18, 26),
    }
)

MASK_NAMES: tuple[str, ...] = (
    "valid_token",
    "has_opposing",
    "has_previous_same",
    "valid_elapsed_window",
)

SKIPPED_BURST_FIELDS: tuple[str, ...] = (
    "skipped_burst_count_5m",
    "skipped_burst_share_5m",
    "skipped_burst_max_run_len",
    "skipped_burst_net_bid_ask_skew",
    "skipped_burst_max_gap_delta",
    "skipped_burst_last_age_sec",
)

LEGACY_18CH_CHANNELS: tuple[str, ...] = ENGINE_B_CHANNELS[:18]
EXTENSION_18_26_CHANNELS: tuple[str, ...] = ENGINE_B_CHANNELS[18:26]
LEGACY_18CH_MAPPING: Mapping[int, tuple[str, str]] = MappingProxyType(
    {
        # value: (channel_name, block) where block is "legacy_18ch" or "extension_18_26"
        **{
            index: (ENGINE_B_CHANNELS[index], "legacy_18ch")
            for index in range(18)
        },
        **{
            index: (ENGINE_B_CHANNELS[index], "extension_18_26")
            for index in range(18, 26)
        },
    }
)

assert len(ENGINE_B_CHANNELS) == 26
assert len(set(ENGINE_B_CHANNELS)) == 26
assert ENGINE_B_RESERVED_ZERO_INDICES == (2, 4, 5)
assert ENGINE_B_CHANNELS[2] == "reserved_zero_02"
assert ENGINE_B_CHANNELS[4] == "reserved_zero_04"
assert ENGINE_B_CHANNELS[5] == "reserved_zero_05"
assert ENGINE_B_SUBSLICES["microstructure_flags"] == (10, 18)
assert ENGINE_B_SUBSLICES["relation_state"] == (18, 26)
assert len(MASK_NAMES) == 4
assert len(SKIPPED_BURST_FIELDS) == 6
assert_pure_mode_clean(ENGINE_B_CHANNELS)
assert_pure_mode_clean(("skipped_burst",) + SKIPPED_BURST_FIELDS)


# ---------------------------------------------------------------------------
# Coerced offer event shared by both engines
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OfferEngineEvent:
    """One accepted primary offer event in deterministic chronological form.

    ``OfferRelationQuote`` / ``OfferTransitionEvent`` instances from Stage 1 are
    accepted directly by :func:`_coerce_engine_event`; quantity, submarket and
    paper kind default to ``1.0`` / ``"SPOT"`` / ``"PAPER_NORMAL"`` when the
    upstream object does not carry them.
    """

    occurred_epoch: int
    effective_known_epoch: int
    source_sequence: int
    event_id: str
    side: str
    price_toman: float
    quantity: float = 1.0
    submarket: str = "SPOT"
    paper_kind: str = "PAPER_NORMAL"
    gap: float | None = None
    gap_previous: float | None = None
    state_current: str | None = None
    state_previous: str | None = None
    motion: str | None = None
    exact_eq: bool = False
    availability: str = "NEITHER"
    invalid_price: bool = False
    actual_spread_change: float | None = None
    repeat_contact_count_at_level: int = 0
    distinct_opposing_updates: int = 0
    causal_age_of_opposing_sec: int | None = None
    inverted_event_share: float = 0.0
    observed_extrema_gap: float | None = None
    conditional: bool = False

    def __post_init__(self) -> None:
        # ``P1-02``: conditionality is explicit input, never inferred from the
        # availability mask or the paper kind.
        if not isinstance(self.conditional, bool):
            raise TypeError("conditional must be a bool")


_ENGINE_EVENT_ATTRS = (
    "occurred_epoch",
    "effective_known_epoch",
    "source_sequence",
    "event_id",
    "side",
    "price_toman",
    "quantity",
    "submarket",
    "paper_kind",
    "gap",
    "gap_previous",
    "state_current",
    "state_previous",
    "motion",
    "exact_eq",
    "availability",
    "invalid_price",
    "actual_spread_change",
    "repeat_contact_count_at_level",
    "distinct_opposing_updates",
    "causal_age_of_opposing_sec",
    "inverted_event_share",
    "observed_extrema_gap",
    "conditional",
)

# ``P1-04``: Stage 1 relation objects use a different spelling for the same
# economic field.  Mapping the alias losslessly keeps event ids, knowledge
# epochs, quantity, submarket, paper kind and conditionality intact.
_ENGINE_EVENT_ALIASES = (
    ("reference_availability", "availability"),
    ("gap_depth", "gap"),
    ("trigger_side", "side"),
)


def _coerce_engine_event(event: Any) -> OfferEngineEvent:
    if isinstance(event, OfferEngineEvent):
        return event
    values: dict[str, Any] = {}
    if isinstance(event, Mapping):
        for name in _ENGINE_EVENT_ATTRS:
            if name in event and event[name] is not None:
                values[name] = event[name]
        for alias, target in _ENGINE_EVENT_ALIASES:
            if target not in values and alias in event and event[alias] is not None:
                values[target] = event[alias]
        values.setdefault("occurred_epoch", event.get("occurred_epoch"))
    else:
        values["occurred_epoch"] = getattr(event, "occurred_epoch", None)
        for name in _ENGINE_EVENT_ATTRS[1:]:
            if hasattr(event, name):
                candidate = getattr(event, name)
                if candidate is not None:
                    values[name] = candidate
        for alias, target in _ENGINE_EVENT_ALIASES:
            if target not in values and hasattr(event, alias):
                candidate = getattr(event, alias)
                if candidate is not None:
                    values[target] = candidate
    if values.get("occurred_epoch") is None:
        raise TypeError("event must expose occurred_epoch")
    occurred = int(values["occurred_epoch"])
    values["occurred_epoch"] = occurred
    # ``P1-04``: only coalesce a *missing* or ``None`` effective known epoch to
    # ``occurred``; a numeric knowledge time must survive untouched.
    if values.get("effective_known_epoch") is None:
        values["effective_known_epoch"] = occurred
    for name, default in (
        ("source_sequence", 0),
        ("event_id", ""),
        ("availability", "NEITHER"),
        ("submarket", "SPOT"),
        ("paper_kind", "PAPER_NORMAL"),
        ("conditional", False),
    ):
        if values.get(name) is None:
            values[name] = default
    values["event_id"] = str(values["event_id"])
    values.setdefault("side", "BUY")
    values["side"] = str(values["side"]).upper()
    values["price_toman"] = float(values.get("price_toman") or 0.0)
    quantity = values.get("quantity")
    values["quantity"] = 1.0 if quantity is None else float(quantity)
    values.setdefault("repeat_contact_count_at_level", 0)
    values.setdefault("distinct_opposing_updates", 0)
    values.setdefault("inverted_event_share", 0.0)
    return OfferEngineEvent(**values)


def _chronological_key(event: OfferEngineEvent) -> tuple[int, int, int, str]:
    return (
        event.occurred_epoch,
        event.effective_known_epoch,
        event.source_sequence,
        event.event_id,
    )


def _ordered_accepted_events(
    events: Sequence[Any], cutoff_epoch: int
) -> tuple[OfferEngineEvent, ...]:
    accepted = []
    for raw in events:
        event = _coerce_engine_event(raw)
        if event.occurred_epoch > cutoff_epoch:
            continue
        # ``P0-03``: an offer that only *became known* after the cutoff is a
        # future offer and must never enter Engine A or Engine B.
        if event.effective_known_epoch > cutoff_epoch:
            continue
        if event.invalid_price:
            # Invalid deliveries are rejected at intake, never modelled.
            continue
        if event.side not in ("BUY", "SELL"):
            continue
        if not math.isfinite(event.price_toman) or event.price_toman <= 0.0:
            continue
        accepted.append(event)
    accepted.sort(key=_chronological_key)
    return tuple(accepted)


# ---------------------------------------------------------------------------
# Engine A - deterministic streaming feature extraction
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _EngineARow:
    epoch: int
    sign: int
    price: float
    qty: float
    qty_code: int
    event_id: str
    submarket: str
    paper_kind: str
    ending: int
    gap: float | None
    g0: float | None
    state_prev: str | None
    state_curr: str | None
    motion: str | None
    exact_eq: bool
    availability: str
    inverted: bool
    spread_bps: float
    dt: int
    same_sec: int
    streak_side: int
    streak_qty: int
    streak_price: int
    streak_ending: int
    streak_submarket: int
    repeat: int
    distinct_opp: int
    causal_age: int | None
    inverted_share: float
    extrema_gap: float | None
    spread_change: float | None
    burst: bool
    conditional: bool


def _prepare_engine_a_rows(
    events: Sequence[OfferEngineEvent],
) -> tuple[_EngineARow, ...]:
    rows: list[_EngineARow] = []
    last_epoch: int | None = None
    last_buy: float | None = None
    last_sell: float | None = None
    second_counts: dict[int, int] = {}
    streaks: dict[str, tuple[Any, int]] = {}

    def streak(key: str, value: Any) -> int:
        previous = streaks.get(key)
        if previous is not None and previous[0] == value:
            length = previous[1] + 1
        else:
            length = 1
        streaks[key] = (value, length)
        return length

    for event in events:
        sign = 1 if event.side == "BUY" else -1
        price = float(event.price_toman)
        qty = max(0.0, float(event.quantity))
        qty_code = max(1, int(round(qty)))
        seconds = event.occurred_epoch
        dt = 0 if last_epoch is None else max(0, seconds - last_epoch)
        second_counts[seconds] = second_counts.get(seconds, 0) + 1
        same_sec = second_counts[seconds]
        is_primary_spot = (
            event.paper_kind == "PAPER_NORMAL"
            and event.submarket in ("SPOT", "TOMMORROW", "TOMORROW")
            and not event.conditional
        )
        if is_primary_spot:
            if sign == 1:
                last_buy = price
            else:
                last_sell = price
        if last_buy is not None and last_sell is not None:
            ref_px = max(last_buy, last_sell, 1.0)
            spread_bps = (last_buy - last_sell) / ref_px * 1.0e4
            inverted = spread_bps > 0.0
        else:
            spread_bps = 0.0
            inverted = False
        # ``P0-03``: parity with ``bubble_lab_tape.digit_bucket`` -- the coded
        # ending is the Toman *thousands* digit ``0..9`` of the rounded price,
        # never the raw Toman unit digit.
        rounded_price = int(round(price))
        digit_bucket = (rounded_price % 100_000) // 1_000
        ending = digit_bucket % 10
        rows.append(
            _EngineARow(
                epoch=seconds,
                sign=sign,
                price=price,
                qty=qty,
                qty_code=qty_code,
                event_id=str(event.event_id),
                submarket=str(event.submarket),
                paper_kind=str(event.paper_kind),
                ending=ending,
                gap=event.gap,
                g0=event.gap_previous,
                state_prev=event.state_previous,
                state_curr=event.state_current,
                motion=event.motion,
                exact_eq=bool(event.exact_eq),
                availability=str(event.availability),
                inverted=inverted,
                spread_bps=spread_bps,
                dt=dt,
                same_sec=same_sec,
                streak_side=streak("side", sign),
                streak_qty=streak("qty", qty_code),
                streak_price=streak("price", round(price, 4)),
                streak_ending=streak("ending", ending),
                streak_submarket=streak("submarket", event.submarket),
                repeat=int(event.repeat_contact_count_at_level),
                distinct_opp=int(event.distinct_opposing_updates),
                causal_age=event.causal_age_of_opposing_sec,
                inverted_share=float(event.inverted_event_share),
                extrema_gap=event.observed_extrema_gap,
                spread_change=event.actual_spread_change,
                burst=same_sec > 1 or dt <= 1,
                conditional=bool(event.conditional),
            )
        )
        last_epoch = seconds
    return tuple(rows)


def _suffix(
    rows: Sequence[_EngineARow],
    seconds: int,
    cutoff_epoch: int | None = None,
) -> tuple[_EngineARow, ...]:
    """Trailing window anchored at ``cutoff_epoch`` (or the last row).

    ``P1-03``: anchoring at the information cutoff makes windows decay when the
    feed goes silent instead of pinning a stale tail to the last delivered row.
    """

    if not rows:
        return ()
    anchor = rows[-1].epoch if cutoff_epoch is None else cutoff_epoch
    selected = [
        row for row in rows if 0 <= anchor - row.epoch <= seconds
    ]
    return tuple(selected)


def _tail(rows: Sequence[_EngineARow], limit: int) -> tuple[_EngineARow, ...]:
    if not rows:
        return ()
    return tuple(rows[-limit:]) if len(rows) > limit else tuple(rows)


def _share(rows: Sequence[_EngineARow], predicate: Any) -> float:
    if not rows:
        return 0.0
    return sum(1 for row in rows if predicate(row)) / len(rows)


def _flip_rate(rows: Sequence[_EngineARow]) -> float:
    if len(rows) < 2:
        return 0.0
    flips = sum(
        1
        for previous, current in zip(rows, rows[1:])
        if previous.sign != current.sign
    )
    return flips / (len(rows) - 1)


def _max_run(rows: Sequence[_EngineARow], attr: str) -> int:
    best = current = 0
    previous: Any = object()
    for row in rows:
        value = getattr(row, attr)
        if value == previous:
            current += 1
        else:
            current = 1
            previous = value
        best = max(best, current)
    return best


def _ofi_counts(rows: Sequence[_EngineARow]) -> tuple[float, float]:
    if not rows:
        return 0.0, 0.0
    buys = [row for row in rows if row.sign == 1]
    sells = [row for row in rows if row.sign == -1]
    count_imb = float(len(buys) - len(sells))
    total_qty = math.fsum(row.qty for row in rows)
    qty_imb = _safe_div(
        math.fsum(row.qty for row in buys) - math.fsum(row.qty for row in sells),
        total_qty,
    )
    return count_imb, max(-1.0, min(1.0, qty_imb))


def _lot_bucket(qty_code: int) -> int:
    return qty_code if qty_code <= 3 else 4


def _spot_price(rows: Sequence[_EngineARow]) -> float:
    for row in reversed(rows):
        if row.paper_kind == "PAPER_NORMAL" and row.submarket in (
            "SPOT",
            "TOMMORROW",
            "TOMORROW",
        ):
            return row.price
    return rows[-1].price if rows else 1.0


def _signed_steps(rows: Sequence[_EngineARow]) -> list[float]:
    steps: list[float] = []
    for previous, current in zip(rows, rows[1:]):
        steps.append(
            current.sign
            * (current.price - previous.price)
            / max(previous.price, 1.0)
            * 1.0e4
        )
    return steps


def _max_consecutive(rows: Sequence[_EngineARow], key: Any) -> int:
    best = current = 0
    previous: Any = object()
    for row in rows:
        value = key(row)
        if value == previous:
            current += 1
        else:
            current = 1
            previous = value
        best = max(best, current)
    return best


def _dup_share(rows: Sequence[_EngineARow], last: _EngineARow) -> float:
    if not rows:
        return 0.0
    matches = sum(
        1
        for row in rows
        if row.sign == last.sign
        and row.qty_code == last.qty_code
        and abs(row.price - last.price) < 1e-9
    )
    return min(1.0, matches / len(rows))


def _velocity(rows: Sequence[_EngineARow]) -> float:
    if len(rows) < 2:
        return 0.0
    first, last = rows[0], rows[-1]
    seconds = max(1, last.epoch - first.epoch)
    change_bps = (last.price - first.price) / max(first.price, 1.0) * 1.0e4
    return change_bps / seconds


def _bucket_share(rows: Sequence[_EngineARow], bucket: int) -> float:
    return _share(rows, lambda row: _lot_bucket(row.qty_code) == bucket)


def _nonround_share(rows: Sequence[_EngineARow], threshold: int) -> float:
    # ``P0-03``: ``threshold`` is expressed in *thousands of Toman* (100/50/10/5
    # -> 100k/50k/10k/5k) and rewarded against the rounded price, not the qty.
    step = int(threshold) * 1_000
    return _share(rows, lambda row: (int(round(row.price)) % step) != 0)


def _submarket_share(rows: Sequence[_EngineARow], names: tuple[str, ...]) -> float:
    return _share(rows, lambda row: row.submarket in names)


def _submarket_spread_bps(
    rows: Sequence[_EngineARow], names: tuple[str, ...], spot: float
) -> float:
    subset = [row for row in rows if row.submarket in names]
    if not subset:
        return 0.0
    return _mean(
        [(row.price - spot) / max(spot, 1.0) * 1.0e4 for row in subset]
    )


def _base_features(
    rows: Sequence[_EngineARow], cutoff_epoch: int
) -> dict[str, float]:
    last = rows[-1]
    window60 = _suffix(rows, 60, cutoff_epoch)
    window300 = _suffix(rows, 300, cutoff_epoch)
    values: dict[str, float] = {
        "dt_prev_s": float(last.dt),
        "same_sec_cluster_size": float(last.same_sec),
        "side_flip_rate_60s": _flip_rate(window60),
        "side_flip_rate_300s": _flip_rate(window300),
        "same_side_streak_last": float(last.streak_side),
        "same_side_streak_max_60s": float(
            _max_consecutive(window60, lambda row: row.sign)
        ),
        "same_side_streak_max_300s": float(
            _max_consecutive(window300, lambda row: row.sign)
        ),
        "same_qty_streak_last": float(last.streak_qty),
        "same_qty_streak_max_60s": float(
            _max_consecutive(window60, lambda row: row.qty_code)
        ),
        "same_qty_streak_max_300s": float(
            _max_consecutive(window300, lambda row: row.qty_code)
        ),
        "same_price_streak_last": float(last.streak_price),
        "same_price_streak_max_60s": float(
            _max_consecutive(window60, lambda row: row.price)
        ),
        "same_price_streak_max_300s": float(
            _max_consecutive(window300, lambda row: row.price)
        ),
        "same_ending_streak_last": float(last.streak_ending),
        "same_ending_streak_max_60s": float(
            _max_consecutive(window60, lambda row: row.ending)
        ),
        "same_ending_streak_max_300s": float(
            _max_consecutive(window300, lambda row: row.ending)
        ),
        "same_submarket_streak_last": float(last.streak_submarket),
        "same_submarket_streak_max_60s": float(
            _max_consecutive(window60, lambda row: row.submarket)
        ),
        "same_submarket_streak_max_300s": float(
            _max_consecutive(window300, lambda row: row.submarket)
        ),
    }
    for seconds, label in (
        (1, "1s"),
        (5, "5s"),
        (15, "15s"),
        (60, "60s"),
        (300, "300s"),
    ):
        values[f"dup_{label}"] = _dup_share(_suffix(rows, seconds, cutoff_epoch), last)
    for seconds, label in ((10, "10s"), (60, "60s"), (300, "300s")):
        values[f"velocity_{label}"] = _velocity(_suffix(rows, seconds, cutoff_epoch))
    for seconds, label in ((15, "15s"), (60, "60s"), (300, "300s"), (900, "900s")):
        count_imb, qty_imb = _ofi_counts(_suffix(rows, seconds, cutoff_epoch))
        values[f"ofi_count_{label}"] = count_imb
        values[f"ofi_qty_{label}"] = qty_imb
    for seconds, label in ((60, "60s"), (300, "300s")):
        window = _suffix(rows, seconds, cutoff_epoch)
        for bucket in (1, 2, 3):
            values[f"share_lot{bucket}_{label}"] = _bucket_share(window, bucket)
        buys = [row for row in window if row.sign == 1]
        sells = [row for row in window if row.sign == -1]
        lot3_buy = _share(buys, lambda row: _lot_bucket(row.qty_code) == 3)
        lot3_sell = _share(sells, lambda row: _lot_bucket(row.qty_code) == 3)
        values[f"ofi_lot3_{label}"] = max(
            -1.0,
            min(
                1.0,
                (lot3_buy * len(buys) - lot3_sell * len(sells))
                / max(1, len(window)),
            ),
        )
    bucket = _lot_bucket(last.qty_code)
    values["last_lot1"] = 1.0 if bucket == 1 else 0.0
    values["last_lot2"] = 1.0 if bucket == 2 else 0.0
    values["last_lot3"] = 1.0 if bucket == 3 else 0.0
    values["last_lot_gt3"] = 1.0 if bucket == 4 else 0.0
    values["consec_lot3_max_300s"] = float(
        _max_consecutive(window300, lambda row: _lot_bucket(row.qty_code) == 3)
    )
    for seconds, label in ((60, "60s"), (300, "300s")):
        window = _suffix(rows, seconds, cutoff_epoch)
        for threshold, tag in ((100, "100k"), (50, "50k"), (10, "10k"), (5, "5k")):
            values[f"share_nonround_{tag}_{label}"] = _nonround_share(
                window, threshold
            )
        values[f"rare_ending_freq_{label}"] = _share(
            window, lambda row: row.ending in (3, 7, 9)
        )
    spot = _spot_price(rows)
    for seconds, label in ((60, "60s"), (300, "300s"), (900, "900s")):
        window = _suffix(rows, seconds, cutoff_epoch)
        conditional = [row for row in window if row.conditional]
        values[f"cond_count_{label}"] = float(len(conditional))
        values[f"cond_share_{label}"] = _share(window, lambda row: row.conditional)
        buys = sum(1 for row in conditional if row.sign == 1)
        sells = sum(1 for row in conditional if row.sign == -1)
        if label != "900s":
            values[f"cond_ofi_{label}"] = _safe_div(buys - sells, len(conditional))
        values[f"cond_spread_vs_spot_bps_{label}"] = _mean(
            [(row.price - spot) / max(spot, 1.0) * 1.0e4 for row in conditional]
        )
    for seconds, label in ((300, "300s"), (900, "900s")):
        window = _suffix(rows, seconds, cutoff_epoch)
        for names, tag in (
            (("PHYS_TMR", "PHYSICAL_TOMORROW"), "phys_tmr"),
            (("PN_TDY", "PAPER_TOMORROW_TODAY"), "pn_tdy"),
            (("SWIM_TMR", "SWIM_TOMORROW"), "swim_tmr"),
            (("REV_TMR", "REVERSED_TOMORROW"), "rev_tmr"),
            (("PHYS_TDY", "PHYSICAL_TODAY"), "phys_tdy"),
        ):
            values[f"share_{tag}_{label}"] = _submarket_share(window, names)
    for names, tag in (
        (("PHYS_TMR", "PHYSICAL_TOMORROW"), "phys_tmr"),
        (("PN_TDY", "PAPER_TOMORROW_TODAY"), "pn_tdy"),
        (("SWIM_TMR", "SWIM_TOMORROW"), "swim_tmr"),
        (("REV_TMR", "REVERSED_TOMORROW"), "rev_tmr"),
        (("PHYS_TDY", "PHYSICAL_TODAY"), "phys_tdy"),
    ):
        values[f"spread_{tag}_vs_spot_bps"] = _submarket_spread_bps(rows, names, spot)
    return values


def _row_steps(rows: Sequence[_EngineARow]) -> list[tuple[_EngineARow, float]]:
    steps: list[tuple[_EngineARow, float]] = []
    for previous, current in zip(rows, rows[1:]):
        step = (
            current.sign
            * (current.price - previous.price)
            / max(previous.price, 1.0)
            * 1.0e4
        )
        steps.append((current, step))
    return steps


def _relational_features(rows: Sequence[_EngineARow]) -> dict[str, float]:
    spot = _spot_price(rows)
    steps = _row_steps(rows)
    tail_steps_32 = steps[-32:]
    chase = _mean([max(0.0, step) for _, step in tail_steps_32])
    undercut = _mean(
        [max(0.0, step) for row, step in tail_steps_32 if row.sign == -1]
    )

    def net_step(limit: int) -> float:
        window = steps[-limit:]
        return _mean([step for _, step in window])

    values: dict[str, float] = {
        "buy_price_chase_32": chase,
        "sell_undercut_pressure_32": undercut,
        "net_quote_step_16": net_step(16),
        "net_quote_step_32": net_step(32),
        "net_quote_step_64": net_step(64),
        "step_accel_16_vs_64": net_step(16) - net_step(64),
    }
    tail64 = _tail(rows, 64)
    relative = [
        (row.price - spot) / max(spot, 1.0) * 1.0e4 for row in tail64
    ]
    values["rel_price_mean_64"] = _mean(relative)
    values["rel_price_std_64"] = _std(relative)
    tail16 = _tail(rows, 16)
    tail128 = _tail(rows, 128)
    mean_dt_16 = _mean([float(row.dt) for row in tail16])
    mean_dt_128 = _mean([float(row.dt) for row in tail128])
    values["dt_accel_16_vs_128"] = mean_dt_16 - mean_dt_128
    span_16 = max(1, tail16[-1].epoch - tail16[0].epoch) if len(tail16) > 1 else 1
    span_64 = max(1, tail64[-1].epoch - tail64[0].epoch) if len(tail64) > 1 else 1
    rate_16 = _safe_div(len(tail16), float(span_16))
    rate_64 = _safe_div(len(tail64), float(span_64))
    values["arrival_rate_16_vs_64"] = max(
        -1.0, min(3.0, _safe_div(rate_16, rate_64) - 1.0)
    )
    burst_16 = _mean([row.sign * (1.0 if row.burst else 0.0) for row in tail16])
    burst_32 = _mean(
        [row.sign * (1.0 if row.burst else 0.0) for row in _tail(rows, 32)]
    )
    values["signed_burst_accel_32"] = burst_16 - burst_32
    values["same_sec_signed_pressure_32"] = _mean(
        [row.sign * (1.0 if row.same_sec > 1 else 0.0) for row in _tail(rows, 32)]
    )
    buy_steps = [step for row, step in tail_steps_32 if row.sign == 1]
    sell_steps = [step for row, step in tail_steps_32 if row.sign == -1]
    values["buy_absorption_32"] = _mean(
        [1.0 if step <= 0.0 else 0.0 for step in buy_steps]
    )
    values["sell_absorption_32"] = _mean(
        [1.0 if step <= 0.0 else 0.0 for step in sell_steps]
    )
    mean_abs_step = _mean([abs(step) for _, step in tail_steps_32])
    mean_qty_32 = _mean([row.qty for row in _tail(rows, 32)])
    values["price_impact_per_lot_32"] = _safe_div(
        mean_abs_step, 1.0 + mean_qty_32
    )
    mean_qty_16 = _mean([row.qty for row in tail16])
    mean_qty_128 = _mean([row.qty for row in tail128])
    values["qty_ratio_16_vs_128"] = min(
        8.0, _safe_div(mean_qty_16, mean_qty_128)
    )
    values["qty_ratio_32_vs_64"] = min(
        8.0, _safe_div(mean_qty_32, _mean([row.qty for row in tail64]))
    )
    buys64 = [row for row in tail64 if row.sign == 1]
    sells64 = [row for row in tail64 if row.sign == -1]
    values["buy_large_lot_share_64"] = _share(
        buys64, lambda row: _lot_bucket(row.qty_code) >= 3
    )
    values["sell_large_lot_share_64"] = _share(
        sells64, lambda row: _lot_bucket(row.qty_code) >= 3
    )
    tail32 = _tail(rows, 32)
    values["same_qty_signed_32"] = _mean(
        [
            current.sign
            * (1.0 if current.qty_code == previous.qty_code else 0.0)
            for previous, current in zip(tail32, tail32[1:])
        ]
    )
    values["coded_10k_signed_64"] = _mean(
        [
            row.sign * (1.0 if int(round(row.price)) % 10_000 != 0 else 0.0)
            for row in tail64
        ]
    )
    values["coded_100k_signed_64"] = _mean(
        [
            row.sign * (1.0 if int(round(row.price)) % 100_000 != 0 else 0.0)
            for row in tail64
        ]
    )
    values["dup5s_signed_32"] = _mean(
        [row.sign * (1.0 if row.dt <= 5 else 0.0) for row in tail32]
    )
    values["rare_ending_signed_64"] = _mean(
        [row.sign * (1.0 if row.ending in (3, 7, 9) else 0.0) for row in tail64]
    )
    values["cond_signed_32"] = _mean(
        [row.sign * (1.0 if row.conditional else 0.0) for row in tail32]
    )
    conditional64 = [row for row in tail64 if row.conditional]
    values["cond_rel_price_bias_64"] = _mean(
        [(row.price - spot) / max(spot, 1.0) * 1.0e4 for row in conditional64]
    )
    non_spot = [
        row
        for row in tail64
        if row.submarket not in ("SPOT", "TOMMORROW", "TOMORROW")
    ]
    spot_rows = [row for row in tail64 if row not in non_spot]
    non_spot_ofi = _safe_div(sum(row.sign for row in non_spot), len(non_spot))
    spot_ofi = _safe_div(sum(row.sign for row in spot_rows), len(spot_rows))
    values["non_spot_vs_spot_ofi_64"] = max(
        -2.0, min(2.0, non_spot_ofi - spot_ofi)
    )
    buys_prev = buys_next = sells_prev = sells_next = 0
    for previous, current in zip(tail64, tail64[1:]):
        if previous.sign == 1:
            buys_prev += 1
            if current.sign == 1:
                buys_next += 1
        else:
            sells_prev += 1
            if current.sign == -1:
                sells_next += 1
    p_buy_given_buy = _safe_div(float(buys_next), float(buys_prev), fill=0.5)
    p_sell_given_sell = _safe_div(float(sells_next), float(sells_prev), fill=0.5)
    values["p_buy_given_buy_64"] = p_buy_given_buy
    values["p_sell_given_sell_64"] = p_sell_given_sell
    values["side_autocorr_64"] = max(
        -1.0, min(1.0, p_buy_given_buy + p_sell_given_sell - 1.0)
    )
    values["flip_accel_16_vs_64"] = _flip_rate(tail16) - _flip_rate(tail64)
    return values


def _cross_features(
    rows: Sequence[_EngineARow], cutoff_epoch: int
) -> dict[str, float]:
    spot = _spot_price(rows)
    values: dict[str, float] = {}
    for seconds, label in ((60, "60s"), (300, "300s"), (900, "900s")):
        window = _suffix(rows, seconds, cutoff_epoch)
        buys = [row for row in window if row.sign == 1]
        sells = [row for row in window if row.sign == -1]
        values[f"buy_above_sell_rate_{label}"] = _share(
            buys, lambda row: row.state_curr == "CROSS"
        )
        values[f"sell_below_buy_rate_{label}"] = _share(
            sells, lambda row: row.state_curr == "CROSS"
        )
        crossed = [row for row in window if row.state_curr == "CROSS"]
        cross_buys = sum(1 for row in crossed if row.sign == 1)
        cross_sells = sum(1 for row in crossed if row.sign == -1)
        values[f"crossed_net_imb_{label}"] = _safe_div(
            float(cross_buys - cross_sells), float(len(crossed))
        )
        if label in ("300s", "900s"):
            values[f"crossed_depth_net_bps_{label}"] = _mean(
                [
                    (row.gap if row.gap is not None else 0.0)
                    / max(spot, 1.0)
                    * 1.0e4
                    for row in crossed
                ]
            )
        if label == "300s":
            qty_total = math.fsum(row.qty for row in crossed)
            values["crossed_qty_imb_300s"] = _safe_div(
                math.fsum(row.qty for row in crossed if row.sign == 1)
                - math.fsum(row.qty for row in crossed if row.sign == -1),
                qty_total,
            )
    return values


def _is_primary_spot_row(row: _EngineARow) -> bool:
    return (
        row.paper_kind == "PAPER_NORMAL"
        and row.submarket in ("SPOT", "TOMMORROW", "TOMORROW")
        and not row.conditional
    )


def _spread_features(
    rows: Sequence[_EngineARow], cutoff_epoch: int
) -> dict[str, float]:
    """Virtual spread level, z-score and cutoff-anchored inverted time.

    ``P1-03``: when the feed stalls every window is empty; every branch returns
    a clean zero instead of raising ``IndexError``.
    """

    spot_rows = [row for row in rows if _is_primary_spot_row(row)]
    window300 = _suffix(spot_rows, 300, cutoff_epoch)
    window900 = _suffix(spot_rows, 900, cutoff_epoch)
    if not window300:
        virtual_last = 0.0
        virtual_mean = 0.0
        inverted_share = 0.0
    else:
        virtual_last = window300[-1].spread_bps
        virtual_mean = _mean([row.spread_bps for row in window300])
        span_seconds = max(1, cutoff_epoch - window300[0].epoch)
        inverted_time = math.fsum(
            float(max(0, curr.epoch - prev.epoch))
            for prev, curr in zip(window300, window300[1:])
            if prev.inverted
        )
        if window300[-1].inverted:
            inverted_time += max(0, cutoff_epoch - window300[-1].epoch)
        inverted_share = min(1.0, max(0.0, inverted_time / float(span_seconds)))
    if not window900 or not spot_rows:
        virtual_z = 0.0
    else:
        spreads900 = [row.spread_bps for row in window900]
        sigma = _std(spreads900)
        virtual_z = _safe_div(
            spot_rows[-1].spread_bps - _mean(spreads900), sigma
        )
    return {
        "virtual_spread_bps_last": virtual_last,
        "virtual_spread_mean_300s": virtual_mean,
        "virtual_spread_z_900s": virtual_z,
        "inverted_time_share_300s": inverted_share,
    }


def _lock_features(
    rows: Sequence[_EngineARow], cutoff_epoch: int
) -> dict[str, float]:
    values: dict[str, float] = {}
    for seconds, label in ((60, "60s"), (300, "300s"), (900, "900s")):
        window = _suffix(rows, seconds, cutoff_epoch)
        buys = [row for row in window if row.sign == 1]
        sells = [row for row in window if row.sign == -1]
        values[f"buy_eq_sell_rate_{label}"] = _share(buys, lambda row: row.exact_eq)
        values[f"sell_eq_buy_rate_{label}"] = _share(sells, lambda row: row.exact_eq)
        if label in ("300s", "900s"):
            locked = [row for row in window if row.state_curr == "LOCK"]
            lock_buys = sum(1 for row in locked if row.sign == 1)
            lock_sells = sum(1 for row in locked if row.sign == -1)
            values[f"locked_net_imb_{label}"] = _safe_div(
                float(lock_buys - lock_sells), float(len(locked))
            )
    window300 = _suffix(rows, 300, cutoff_epoch)
    values["exact_lock_rate_300s"] = _share(window300, lambda row: row.exact_eq)
    values["repeat_sell_contact_rate_300s"] = _share(
        [row for row in window300 if row.sign == -1],
        lambda row: row.repeat >= 2,
    )
    values["repeat_buy_contact_rate_300s"] = _share(
        [row for row in window300 if row.sign == 1],
        lambda row: row.repeat >= 2,
    )
    locks = sum(1 for row in window300 if row.state_curr == "LOCK")
    crosses = sum(1 for row in window300 if row.state_curr == "CROSS")
    values["locked_to_crossed_ratio_300s"] = min(
        8.0, _safe_div(float(locks), float(max(1, crosses)))
    )
    return values


def _approach_features(
    rows: Sequence[_EngineARow], cutoff_epoch: int
) -> dict[str, float]:
    values: dict[str, float] = {}
    for seconds, label in ((60, "60s"), (300, "300s"), (900, "900s")):
        window = _suffix(rows, seconds, cutoff_epoch)
        sells = [row for row in window if row.sign == -1]
        buys = [row for row in window if row.sign == 1]

        def approaching(row: _EngineARow) -> bool:
            return row.state_curr == "OPEN" and row.motion == "ADVANCE"

        values[f"sell_open_approach_rate_{label}"] = _share(sells, approaching)
        values[f"buy_open_approach_rate_{label}"] = _share(buys, approaching)
        if label == "300s":
            values["sell_approach_minus_retreat_300s"] = _share(
                sells, approaching
            ) - _share(sells, lambda row: row.motion == "RETREAT")
            values["buy_approach_minus_retreat_300s"] = _share(
                buys, approaching
            ) - _share(buys, lambda row: row.motion == "RETREAT")
            values["approach_net_imb_300s"] = _safe_div(
                sum(1 for row in window if row.sign == 1 and approaching(row))
                - sum(1 for row in window if row.sign == -1 and approaching(row)),
                float(len(window)),
            )
            lock_transitions = [
                row
                for row in window
                if row.state_prev == "OPEN" and row.state_curr == "LOCK"
            ]
            values["approach_to_lock_net_300s"] = _safe_div(
                float(sum(row.sign for row in lock_transitions)),
                float(max(1, len(lock_transitions))),
            )
            cross_transitions = [
                row
                for row in window
                if row.state_prev == "OPEN" and row.state_curr == "CROSS"
            ]
            values["approach_to_cross_net_300s"] = _safe_div(
                float(sum(row.sign for row in cross_transitions)),
                float(max(1, len(cross_transitions))),
            )
    window900 = _suffix(rows, 900, cutoff_epoch)
    values["approach_net_imb_900s"] = _safe_div(
        sum(
            1
            for row in window900
            if row.sign == 1
            and row.state_curr == "OPEN"
            and row.motion == "ADVANCE"
        )
        - sum(
            1
            for row in window900
            if row.sign == -1
            and row.state_curr == "OPEN"
            and row.motion == "ADVANCE"
        ),
        float(len(window900)),
    )
    return values


def _interaction_features(
    rows: Sequence[_EngineARow], cutoff_epoch: int
) -> dict[str, float]:
    window300 = _suffix(rows, 300, cutoff_epoch)
    if not window300:
        # ``P1-03``: a silent feed yields no interaction evidence at all.
        return {
            "net_spread_compression_bps_300s": 0.0,
            "spread_collapse_asymmetry_300s": 0.0,
            "crossed_vs_approach_divergence_300s": 0.0,
        }
    first_spread = window300[0].spread_bps
    last_spread = window300[-1].spread_bps
    compression = first_spread - last_spread
    buys = sum(1 for row in window300 if row.sign == 1)
    sells = len(window300) - buys
    asymmetry = compression * _safe_div(
        float(buys - sells), float(len(window300))
    )
    crossed_imb = _safe_div(
        sum(1 for row in window300 if row.state_curr == "CROSS" and row.sign == 1)
        - sum(1 for row in window300 if row.state_curr == "CROSS" and row.sign == -1),
        float(max(1, sum(1 for row in window300 if row.state_curr == "CROSS"))),
    )
    approach_imb = _safe_div(
        sum(
            1
            for row in window300
            if row.sign == 1
            and row.state_curr == "OPEN"
            and row.motion == "ADVANCE"
        )
        - sum(
            1
            for row in window300
            if row.sign == -1
            and row.state_curr == "OPEN"
            and row.motion == "ADVANCE"
        ),
        float(len(window300)),
    )
    return {
        "net_spread_compression_bps_300s": compression,
        "spread_collapse_asymmetry_300s": asymmetry,
        "crossed_vs_approach_divergence_300s": crossed_imb - approach_imb,
    }


def _valid_reference_time_fraction_300s(
    rows: Sequence[_EngineARow], cutoff_epoch: int
) -> float:
    """True elapsed fraction of [cutoff-300, cutoff] with a two-sided reference.

    ``P1-03``: a state observed at ``row.epoch`` stays active until the next
    observation, the cutoff, or 300 seconds after it started, whichever comes
    first.  Expired rows contribute nothing, so a silent feed returns ``0.0``.
    """

    if not rows:
        return 0.0
    window_start = max(0, cutoff_epoch - 300)
    covered = 0.0
    for index, row in enumerate(rows):
        if row.availability != "BOTH":
            continue
        if cutoff_epoch - row.epoch >= 600:
            # Even with the 300s TTL, the state expired at or before window_start.
            continue
        next_epoch = rows[index + 1].epoch if index + 1 < len(rows) else cutoff_epoch
        start = max(row.epoch, window_start)
        stop = min(next_epoch, cutoff_epoch, row.epoch + 300)
        if stop > start:
            covered += float(stop - start)
    return _clip(covered / 300.0, 0.0, 1.0)


def _engine_a_diagnostics(
    rows: Sequence[_EngineARow], cutoff_epoch: int
) -> dict[str, float]:
    last = rows[-1]
    window300 = _suffix(rows, 300, cutoff_epoch)
    return {
        "exact_eq": 1.0 if last.exact_eq else 0.0,
        "inverted_event_share_300s": _share(window300, lambda row: row.inverted),
        "valid_reference_time_fraction_300s": _valid_reference_time_fraction_300s(
            rows, cutoff_epoch
        ),
        "distinct_opposing_updates": float(last.distinct_opp),
        "repeat_contact_count_at_level": float(last.repeat),
        "actual_spread_change": float(last.spread_change or 0.0),
        "observed_extrema_gap": float(last.extrema_gap or 0.0),
        "causal_age_of_opposing_sec": float(
            last.causal_age if last.causal_age is not None else -1
        ),
    }


def _compute_engine_a_values(
    rows: Sequence[_EngineARow], cutoff_epoch: int
) -> dict[str, float]:
    if not rows:
        return {
            name: _column_missing_fill(name) for name in ENGINE_A_COLUMNS
        }
    merged: dict[str, float] = {}
    for block in (
        _base_features,
        _cross_features,
        _spread_features,
        _lock_features,
        _approach_features,
        _interaction_features,
    ):
        merged.update(block(rows, cutoff_epoch))
    merged.update(_relational_features(rows))
    missing = set(ENGINE_A_COLUMNS) - set(merged)
    extra = set(merged) - set(ENGINE_A_COLUMNS)
    if missing or extra:
        raise AssertionError(
            f"Engine A feature mismatch: missing={sorted(missing)} extra={sorted(extra)}"
        )
    clipped: dict[str, float] = {}
    for name in ENGINE_A_COLUMNS:
        entry = OFFER_FEATURE_MANIFEST_BY_NAME[name]
        clipped[name] = _clip(
            float(merged[name]), entry.clip_bounds[0], entry.clip_bounds[1]
        )
    return clipped


@dataclass(frozen=True)
class EngineAFeatures:
    """The exact 158-element Engine A model vector plus separated diagnostics."""

    values: tuple[float, ...]
    diagnostics: Mapping[str, float]
    columns: tuple[str, ...] = ENGINE_A_COLUMNS

    def __post_init__(self) -> None:
        values = tuple(float(value) for value in self.values)
        if len(values) != 158:
            raise ValueError(f"Engine A must contain 158 values, got {len(values)}")
        if self.columns != ENGINE_A_COLUMNS:
            raise ValueError("Engine A columns must equal ENGINE_A_COLUMNS exactly")
        for index, value in enumerate(values):
            if not math.isfinite(value):
                raise ValueError(
                    f"Engine A value at index {index} ({self.columns[index]}) "
                    "must be finite"
                )
        diagnostics = {str(key): float(value) for key, value in self.diagnostics.items()}
        missing = set(ENGINE_A_DIAGNOSTIC_NAMES) - set(diagnostics)
        if missing:
            raise ValueError(f"Engine A diagnostics missing {sorted(missing)}")
        for key, value in diagnostics.items():
            if not math.isfinite(value):
                raise ValueError(f"Engine A diagnostic {key} must be finite")
        assert_pure_mode_clean(self.columns)
        object.__setattr__(self, "values", values)
        object.__setattr__(
            self, "diagnostics", MappingProxyType(dict(sorted(diagnostics.items())))
        )

    def as_dict(self) -> dict[str, float]:
        return dict(zip(self.columns, self.values))

    def value(self, name: str) -> float:
        return self.values[self.columns.index(name)]

    def block(self, block: str) -> tuple[float, ...]:
        start, stop = ENGINE_A_BLOCK_SLICES[block]
        return self.values[start:stop]


@dataclass(frozen=True)
class EngineAOutput:
    """One Engine A extraction result for a single information cutoff."""

    features: EngineAFeatures
    cutoff_epoch: int
    event_count: int
    pure_mode: bool = True
    last_event_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.features, EngineAFeatures):
            raise TypeError("features must be an EngineAFeatures instance")
        if isinstance(self.cutoff_epoch, bool) or not isinstance(self.cutoff_epoch, int):
            raise TypeError("cutoff_epoch must be an int")
        if self.cutoff_epoch < 0:
            raise ValueError("cutoff_epoch must be >= 0")
        if self.event_count < 0:
            raise ValueError("event_count must be >= 0")
        if not isinstance(self.pure_mode, bool):
            raise TypeError("pure_mode must be a bool")

    @property
    def values(self) -> tuple[float, ...]:
        return self.features.values

    @property
    def diagnostics(self) -> Mapping[str, float]:
        return self.features.diagnostics


def extract_engine_a_features(
    events: Sequence[Any],
    *,
    cutoff_epoch: int,
    pure_mode: bool = True,
    extra_diagnostics: Mapping[str, float] | None = None,
) -> EngineAOutput:
    """Compute the exact bounded 158-element Engine A vector at ``cutoff_epoch``.

    Only accepted primary events with ``occurred_epoch <= cutoff_epoch`` are
    processed, in deterministic ``(occurred, known, sequence, id)`` order.
    ``extra_diagnostics`` is never merged into the model vector and, in pure
    mode, any realized/future target token raises immediately.
    """

    if isinstance(cutoff_epoch, bool) or not isinstance(cutoff_epoch, int):
        raise TypeError("cutoff_epoch must be an int")
    if cutoff_epoch < 0:
        raise ValueError("cutoff_epoch must be >= 0")
    if not isinstance(pure_mode, bool):
        raise TypeError("pure_mode must be a bool")
    if extra_diagnostics is not None and not isinstance(extra_diagnostics, Mapping):
        raise TypeError("extra_diagnostics must be a mapping or None")
    if pure_mode and extra_diagnostics:
        assert_pure_mode_clean(extra_diagnostics)

    accepted = _ordered_accepted_events(events, cutoff_epoch)
    rows = _prepare_engine_a_rows(accepted)
    values_map = _compute_engine_a_values(rows, cutoff_epoch)
    values = tuple(values_map[name] for name in ENGINE_A_COLUMNS)
    if rows:
        diagnostics = dict(_engine_a_diagnostics(rows, cutoff_epoch))
    else:
        diagnostics = {name: 0.0 for name in ENGINE_A_DIAGNOSTIC_NAMES}
    if extra_diagnostics:
        for key, value in extra_diagnostics.items():
            number = float(value)
            diagnostics[str(key)] = number if math.isfinite(number) else 0.0
    features = EngineAFeatures(
        values=values, diagnostics=diagnostics, columns=ENGINE_A_COLUMNS
    )
    return EngineAOutput(
        features=features,
        cutoff_epoch=cutoff_epoch,
        event_count=len(accepted),
        pure_mode=pure_mode,
        last_event_id=accepted[-1].event_id if accepted else None,
    )


# ---------------------------------------------------------------------------
# Engine B - 128x26 online-before-truncation sequence windows
# ---------------------------------------------------------------------------

_LOG_INTERARRIVAL_SCALE = math.log1p(900.0)
_LOG_AGE_SCALE = math.log1p(86400.0)
_LOG_QTY_SCALE = math.log1p(1000.0)


@dataclass(frozen=True)
class SkippedBurstSummary:
    """Six-value summary of accepted burst events left outside selected ids."""

    skipped_burst_count_5m: int
    skipped_burst_share_5m: float
    skipped_burst_max_run_len: int
    skipped_burst_net_bid_ask_skew: float
    skipped_burst_max_gap_delta: float
    skipped_burst_last_age_sec: int
    is_empty: bool

    def as_dict(self) -> dict[str, Any]:
        return {name: getattr(self, name) for name in SKIPPED_BURST_FIELDS}

    @classmethod
    def empty(cls) -> "SkippedBurstSummary":
        return cls(0, 0.0, 0, 0.0, 0.0, 0, True)


def _causal_inverted_time_share(
    rows: Sequence[_EngineARow], index: int, cutoff_epoch: int
) -> float:
    """Causal time-weighted fraction of the last <=300s spent inverted."""

    row = rows[index]
    is_final = index == len(rows) - 1
    ref_epoch = max(row.epoch, cutoff_epoch) if is_final else row.epoch
    window_start = ref_epoch - 300
    in_win = [
        item for item in rows[: index + 1] if window_start <= item.epoch <= ref_epoch
    ]
    if not in_win:
        return 0.0
    span_start = in_win[0].epoch
    prior = [item for item in rows[: index + 1] if item.epoch < window_start]
    if prior and prior[-1].inverted:
        span_start = window_start
    span = max(1, ref_epoch - span_start)
    inv_time = 0.0
    if prior and prior[-1].inverted:
        inv_time += float(max(0, in_win[0].epoch - window_start))
    for prev, curr in zip(in_win, in_win[1:]):
        if prev.inverted:
            inv_time += float(max(0, curr.epoch - prev.epoch))
    if is_final and row.inverted:
        inv_time += float(max(0, cutoff_epoch - row.epoch))
    elif not is_final and span <= 1 and row.inverted:
        return 1.0
    return _clip(inv_time / float(span), 0.0, 1.0)


def _engine_b_channel_row(
    rows: Sequence[_EngineARow], index: int, cutoff_epoch: int
) -> tuple[float, ...]:
    row = rows[index]
    previous_price = rows[index - 1].price if index > 0 else row.price
    dt = row.dt if index > 0 else 0
    log_return_bps = (
        math.log(row.price / previous_price) * 1.0e4
        if index > 0 and previous_price > 0.0 and row.price > 0.0
        else 0.0
    )
    gap = row.gap if row.gap is not None else 0.0
    g0 = row.g0 if row.g0 is not None else gap
    # ``P0-03``: exact parity with ``bubble_lab_tape.digit_bucket``.
    rounded_price = int(round(row.price))
    digit_bucket = (rounded_price % 100_000) // 1_000
    inverted_time_frac = _causal_inverted_time_share(rows, index, cutoff_epoch)
    return (
        _clip(math.log1p(max(0, dt)) / _LOG_INTERARRIVAL_SCALE, 0.0, 1.0),
        _clip(
            math.log1p(max(0, cutoff_epoch - row.epoch)) / _LOG_AGE_SCALE, 0.0, 1.0
        ),
        0.0,  # reserved_zero_02
        _clip(log_return_bps / 25.0, -25.0, 25.0),
        0.0,  # reserved_zero_04
        0.0,  # reserved_zero_05
        float(row.sign),
        _clip(row.sign * math.log1p(row.qty) / _LOG_QTY_SCALE, -1.0, 1.0),
        _clip(math.log1p(row.qty) / _LOG_QTY_SCALE, 0.0, 1.0),
        1.0
        if row.submarket in ("TOMMORROW", "TOMORROW") and row.paper_kind == "PAPER_NORMAL"
        else 0.0,
        1.0 if (row.burst and index > 0) else 0.0,
        1.0 if (rounded_price % 50_000) != 0 else 0.0,
        1.0 if (row.sign == -1 and 80 <= digit_bucket < 100) else 0.0,
        1.0
        if (row.sign == 1 and 30 <= digit_bucket < 70 and digit_bucket != 50)
        else 0.0,
        1.0 if (rounded_price % 10_000) == 5_000 else 0.0,
        1.0 if row.state_curr == "CROSS" else 0.0,
        1.0 if log_return_bps > 5.0 else 0.0,
        1.0 if log_return_bps < -5.0 else 0.0,
        1.0 if (row.sign == 1 and row.state_curr == "CROSS") else 0.0,
        1.0 if (row.sign == -1 and row.state_curr == "CROSS") else 0.0,
        1.0 if row.state_curr == "LOCK" else 0.0,
        1.0
        if (row.state_curr == "OPEN" and row.motion == "ADVANCE")
        else 0.0,
        _clip(
            row.sign * gap / max(row.price, 1.0) * 1.0e4 / 25.0, -25.0, 25.0
        ),
        _clip(
            row.sign
            * (gap - g0)
            / max(row.price, 1.0)
            * 1.0e4
            / 25.0,
            -25.0,
            25.0,
        ),
        1.0 if row.repeat >= 2 else 0.0,
        inverted_time_frac,
    )


def _engine_b_row_masks(
    rows: Sequence[_EngineARow], index: int
) -> tuple[bool, bool, bool, bool]:
    row = rows[index]
    dt = row.dt if index > 0 else None
    return (
        True,
        row.availability in ("BOTH", "NO_PRIOR_SAME"),
        row.availability in ("BOTH", "NO_OPPOSITE"),
        bool(dt is not None and 0 <= dt <= 900),
    )


def _skipped_burst_summary(
    rows: Sequence[_EngineARow], selected_start: int, cutoff_epoch: int
) -> SkippedBurstSummary:
    window = [
        (index, row)
        for index, row in enumerate(rows)
        if cutoff_epoch - 300 < row.epoch <= cutoff_epoch
    ]
    omitted = [(index, row) for index, row in window if index < selected_start]
    if not omitted:
        return SkippedBurstSummary.empty()
    count = len(omitted)
    buys = sum(1 for _, row in omitted if row.sign == 1)
    sells = count - buys
    max_run = 0
    current_run = 0
    previous_sign: int | None = None
    for _, row in omitted:
        if row.sign == previous_sign:
            current_run += 1
        else:
            current_run = 1
            previous_sign = row.sign
        max_run = max(max_run, current_run)
    max_gap_delta = 0.0
    for _, row in omitted:
        # ``P1-05``: a skipped burst without an original gap has no measurable
        # gap delta; the raw gap alone is *not* a delta.
        if row.gap is not None and row.g0 is not None:
            delta = abs(row.gap - row.g0)
        else:
            delta = 0.0
        max_gap_delta = max(max_gap_delta, delta)
    last_age = max(0, cutoff_epoch - omitted[-1][1].epoch)
    return SkippedBurstSummary(
        skipped_burst_count_5m=count,
        skipped_burst_share_5m=min(1.0, count / len(window)) if window else 0.0,
        skipped_burst_max_run_len=max_run,
        skipped_burst_net_bid_ask_skew=(buys - sells) / count,
        skipped_burst_max_gap_delta=max_gap_delta,
        skipped_burst_last_age_sec=last_age,
        is_empty=False,
    )


@dataclass(frozen=True)
class EngineBFeatures:
    """Right-aligned ``(128, 26)`` window with identically indexed masks."""

    matrix: tuple[tuple[float, ...], ...]
    masks: Mapping[str, tuple[bool, ...]]
    selected_event_ids: tuple[str, ...]
    skipped_burst: SkippedBurstSummary
    channels: tuple[str, ...] = ENGINE_B_CHANNELS

    def __post_init__(self) -> None:
        if self.channels != ENGINE_B_CHANNELS:
            raise ValueError("Engine B channels must equal ENGINE_B_CHANNELS")
        matrix = tuple(tuple(float(value) for value in row) for row in self.matrix)
        if len(matrix) != ENGINE_B_SEQUENCE_LENGTH:
            raise ValueError(
                f"Engine B matrix must be {ENGINE_B_SEQUENCE_LENGTH} rows, "
                f"got {len(matrix)}"
            )
        for row_index, row in enumerate(matrix):
            if len(row) != 26:
                raise ValueError(
                    f"Engine B row {row_index} must have 26 channels, got {len(row)}"
                )
            for value in row:
                if not math.isfinite(value):
                    raise ValueError(
                        f"Engine B row {row_index} contains a non-finite value"
                    )
            for reserved in ENGINE_B_RESERVED_ZERO_INDICES:
                if row[reserved] != 0.0:
                    raise ValueError(
                        f"reserved channel {ENGINE_B_CHANNELS[reserved]} must be 0.0"
                    )
        masks = {str(name): tuple(bool(flag) for flag in flags) for name, flags in self.masks.items()}
        if set(masks) != set(MASK_NAMES):
            raise ValueError(
                f"Engine B masks must be exactly {MASK_NAMES}, got {sorted(masks)}"
            )
        for name, flags in masks.items():
            if len(flags) != ENGINE_B_SEQUENCE_LENGTH:
                raise ValueError(f"mask {name} must have {ENGINE_B_SEQUENCE_LENGTH} rows")
        ids = tuple(str(event_id) for event_id in self.selected_event_ids)
        if len(ids) != ENGINE_B_SEQUENCE_LENGTH:
            raise ValueError(
                f"selected_event_ids must have {ENGINE_B_SEQUENCE_LENGTH} entries"
            )
        if not isinstance(self.skipped_burst, SkippedBurstSummary):
            raise TypeError("skipped_burst must be a SkippedBurstSummary")
        for start, stop in ENGINE_B_SUBSLICES.values():
            if not (0 <= start < stop <= len(ENGINE_B_CHANNELS)):
                raise ValueError("Engine B sub-slice bounds are invalid")
        object.__setattr__(self, "matrix", matrix)
        object.__setattr__(self, "masks", MappingProxyType(dict(sorted(masks.items()))))
        object.__setattr__(self, "selected_event_ids", ids)

    @property
    def shape(self) -> tuple[int, int]:
        return (len(self.matrix), len(self.matrix[0]))

    def column(self, name: str) -> tuple[float, ...]:
        index = self.channels.index(name)
        return tuple(row[index] for row in self.matrix)

    def selected_rows(self) -> tuple[tuple[float, ...], ...]:
        return tuple(
            row
            for row, event_id in zip(self.matrix, self.selected_event_ids)
            if event_id
        )


@dataclass(frozen=True)
class EngineBOutput:
    """One Engine B extraction result for a single information cutoff."""

    features: EngineBFeatures
    cutoff_epoch: int
    event_count: int
    processed_event_ids: tuple[str, ...]
    selected_index_start: int
    pure_mode: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.features, EngineBFeatures):
            raise TypeError("features must be an EngineBFeatures instance")
        if isinstance(self.cutoff_epoch, bool) or not isinstance(self.cutoff_epoch, int):
            raise TypeError("cutoff_epoch must be an int")
        if self.cutoff_epoch < 0:
            raise ValueError("cutoff_epoch must be >= 0")
        if self.event_count != len(self.processed_event_ids):
            raise ValueError("event_count must equal len(processed_event_ids)")
        if not isinstance(self.pure_mode, bool):
            raise TypeError("pure_mode must be a bool")

    @property
    def matrix(self) -> tuple[tuple[float, ...], ...]:
        return self.features.matrix

    @property
    def masks(self) -> Mapping[str, tuple[bool, ...]]:
        return self.features.masks

    @property
    def selected_event_ids(self) -> tuple[str, ...]:
        return self.features.selected_event_ids

    @property
    def skipped_burst(self) -> SkippedBurstSummary:
        return self.features.skipped_burst


def _event_identifier(row: "_EngineARow", index: int) -> str:
    event_id = getattr(row, "event_id", "")
    if event_id:
        return str(event_id)
    return f"evt:{row.epoch}:{index}"


def extract_engine_b_features(
    events: Sequence[Any], *, cutoff_epoch: int, pure_mode: bool = True
) -> EngineBOutput:
    """Process every accepted event, then right-align the trailing 128 ids."""

    if isinstance(cutoff_epoch, bool) or not isinstance(cutoff_epoch, int):
        raise TypeError("cutoff_epoch must be an int")
    if cutoff_epoch < 0:
        raise ValueError("cutoff_epoch must be >= 0")
    if not isinstance(pure_mode, bool):
        raise TypeError("pure_mode must be a bool")

    accepted = _ordered_accepted_events(events, cutoff_epoch)
    rows = _prepare_engine_a_rows(accepted)
    count = len(rows)
    tail = min(ENGINE_B_SEQUENCE_LENGTH, count)
    selected_start = count - tail
    padding = ENGINE_B_SEQUENCE_LENGTH - tail
    matrix_rows: list[tuple[float, ...]] = [(0.0,) * 26 for _ in range(padding)]
    mask_rows: dict[str, list[bool]] = {
        name: [False] * padding for name in MASK_NAMES
    }
    ids: list[str] = [""] * padding
    identifiers = [_event_identifier(row, index) for index, row in enumerate(rows)]
    for offset in range(tail):
        index = selected_start + offset
        channels = list(_engine_b_channel_row(rows, index, cutoff_epoch))
        if pure_mode:
            for reserved in ENGINE_B_RESERVED_ZERO_INDICES:
                channels[reserved] = 0.0
        matrix_rows.append(tuple(channels))
        for name, flag in zip(MASK_NAMES, _engine_b_row_masks(rows, index)):
            mask_rows[name].append(bool(flag))
        ids.append(identifiers[index])

    skipped = _skipped_burst_summary(rows, selected_start, cutoff_epoch)
    feature = EngineBFeatures(
        matrix=tuple(matrix_rows),
        masks={name: tuple(flags) for name, flags in mask_rows.items()},
        selected_event_ids=tuple(ids),
        skipped_burst=skipped,
        channels=ENGINE_B_CHANNELS,
    )
    return EngineBOutput(
        features=feature,
        cutoff_epoch=cutoff_epoch,
        event_count=count,
        processed_event_ids=tuple(identifiers),
        selected_index_start=selected_start,
        pure_mode=pure_mode,
    )


def project_legacy_18ch(
    matrix: Sequence[Sequence[float]],
) -> tuple[tuple[float, ...], ...]:
    """Project a ``128x26`` window onto the isolated legacy 18-channel slice."""

    projection = []
    for row in matrix:
        if len(row) != 26:
            raise ValueError("matrix rows must contain 26 channels")
        projection.append(tuple(float(value) for value in row[:18]))
    return tuple(projection)


@dataclass(frozen=True)
class OfferEvidenceGroup:
    """Engine A + Engine B + pattern evidence on matched origins."""

    engine_a: EngineAOutput
    engine_b: EngineBOutput
    matched_origin_ids: tuple[str, ...]
    group_p50_bps: float
    group_sigma_bps: float
    group_id: str = "abshodeh_offer_patterns"
    target: str = "bubble_delta"
    predicts_abshodeh_return: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.engine_a, EngineAOutput):
            raise TypeError("engine_a must be an EngineAOutput")
        if not isinstance(self.engine_b, EngineBOutput):
            raise TypeError("engine_b must be an EngineBOutput")
        if self.group_id != "abshodeh_offer_patterns":
            raise ValueError("group_id is fixed to 'abshodeh_offer_patterns'")
        if self.target != "bubble_delta":
            raise ValueError("OfferEvidenceGroup target must be 'bubble_delta'")
        if self.predicts_abshodeh_return:
            raise ValueError(
                "OfferEvidenceGroup is a factor signal and cannot predict "
                "abshodeh_total"
            )
        for name in ("group_p50_bps", "group_sigma_bps"):
            value = float(getattr(self, name))
            if not math.isfinite(value):
                raise ValueError(f"{name} must be finite")
            object.__setattr__(self, name, value)
        if self.group_sigma_bps < 0.0:
            raise ValueError("group_sigma_bps must be >= 0")
        object.__setattr__(
            self,
            "matched_origin_ids",
            tuple(str(item) for item in self.matched_origin_ids),
        )

    @property
    def combined_signal(self) -> tuple[float, float]:
        return (self.group_p50_bps, self.group_sigma_bps)















