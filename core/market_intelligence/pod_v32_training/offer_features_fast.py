"""Fast, leak-free historical offer feature extraction for Pod V3.2 training.

Every value is produced by the real ``pod_v32.offer_relations.OfferRelationTracker``
and ``pod_v32.offer_engines`` functions; nothing here re-implements the engines.
Offers and 15m anchors are grouped by Tehran calendar date because the venue is
closed ``22:00..09:00`` (11h >> the 900s window), so a per-day slice is exact.
At every anchor only offers with ``max(occurred, available, persisted) <= cutoff``
enter the tracker or engines, so a future-known offer cannot move a single
feature.
"""

from __future__ import annotations

import bisect
import hashlib
import math
import os
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from core.market_intelligence.pod_v32.offer_engines import (
    ENGINE_A_COLUMNS,
    ENGINE_B_CHANNELS,
    ENGINE_B_SEQUENCE_LENGTH,
    MASK_NAMES,
    SKIPPED_BURST_FIELDS,
    OfferEngineEvent,
    extract_engine_a_features,
    extract_engine_b_features,
)
from core.market_intelligence.pod_v32.offer_relations import (
    OfferRelationQuote,
    OfferRelationTracker,
)

TEHRAN_TZ = ZoneInfo("Asia/Tehran")

DEFAULT_OFFERS_BASE = (
    "/srv/trading-bot/market-data/research-models/"
    "bubble-pattern-lab-10d-replay-phase2c/combined_offers.parquet"
)
DEFAULT_OFFERS_TAIL = (
    "/srv/trading-bot/market-data/research-models/"
    "bubble-pattern-lab-shadow/tail_cache/offers.parquet"
)

OFFER_COLUMNS: tuple[str, ...] = (
    "occurred_epoch",
    "available_epoch",
    "persisted_epoch",
    "source_sequence",
    "trade_form",
    "settlement",
    "side",
    "raw_price_toman",
    "quantity",
    "is_ml_spot_eligible",
    "is_conditional",
    "quality_state",
)

DEDUP_COLUMNS: tuple[str, ...] = (
    "occurred_epoch",
    "available_epoch",
    "source_sequence",
    "trade_form",
    "settlement",
    "side",
    "raw_price_toman",
    "quantity",
    "is_ml_spot_eligible",
    "is_conditional",
    "quality_state",
)

SUBMARKET_MAP: Mapping[tuple[str, str], tuple[str, str]] = {
    ("PAPER_NORMAL", "TOMORROW"): ("TOMORROW", "PAPER_NORMAL"),
    ("PHYSICAL", "TOMORROW"): ("PHYS_TMR", "PHYSICAL"),
    ("PAPER_NORMAL", "TODAY"): ("PN_TDY", "PAPER_NORMAL"),
    ("PAPER_SWIM", "TOMORROW"): ("SWIM_TMR", "PAPER_SWIM"),
    ("PAPER_REVERSE", "TOMORROW"): ("REV_TMR", "PAPER_REVERSE"),
    ("PHYSICAL", "TODAY"): ("PHYS_TDY", "PHYSICAL"),
}

PRIMARY_FORM = "PAPER_NORMAL"
PRIMARY_SETTLEMENT = "TOMORROW"

WINDOW_LOOKBACK_SECONDS = 900
# Legacy constant kept for backwards-compatible imports; ``P1-01`` removed the
# premature Engine B truncation so every primary offer in the 15m window is
# seen by ``extract_engine_b_features``.
TRAILING_EVENT_LIMIT = 400
DAY_LOOKBACK_SECONDS = 1800

OFFER_SORT_COLUMNS: tuple[str, ...] = (
    "occurred_epoch",
    "available_epoch",
    "persisted_epoch",
    "source_sequence",
)

ENGINE_A_DIM = len(ENGINE_A_COLUMNS)
assert ENGINE_A_DIM == 158
assert ENGINE_B_CHANNELS[2] == "reserved_zero_02"


def submarket_for(trade_form: str, settlement: str) -> tuple[str, str]:
    """Map ``(trade_form, settlement)`` exactly as ``pod_v32/offer_engines``."""

    key = (str(trade_form), str(settlement))
    if key in SUBMARKET_MAP:
        return SUBMARKET_MAP[key]
    return (f"{trade_form}_{settlement}", str(trade_form))


def tehran_date_of(epoch: int) -> str:
    return datetime.fromtimestamp(int(epoch), TEHRAN_TZ).date().isoformat()


def _event_id(
    occurred: int,
    available: int,
    source_sequence: int,
    side: str,
    trade_form: str,
    settlement: str,
) -> str:
    return (
        f"{occurred}-{available}-{source_sequence}-"
        f"{side}-{trade_form}-{settlement}"
    )


def load_offers_frame(
    offers_base: str | Path = DEFAULT_OFFERS_BASE,
    offers_tail: str | Path = DEFAULT_OFFERS_TAIL,
) -> pd.DataFrame:
    """Load and de-duplicate both read-only offer parquets, chronologically."""

    frames: list[pd.DataFrame] = []
    for path in (Path(offers_base), Path(offers_tail)):
        if not path.exists():
            raise FileNotFoundError(f"offer parquet not found: {path}")
        frame = pd.read_parquet(path, columns=list(OFFER_COLUMNS), engine="pyarrow")
        missing = set(OFFER_COLUMNS) - set(frame.columns)
        if missing:
            raise ValueError(f"{path} missing offer columns {sorted(missing)}")
        frames.append(frame)
    combined = pd.concat(frames, ignore_index=True)
    combined = combined.drop_duplicates(subset=list(DEDUP_COLUMNS), keep="first")
    combined = combined.sort_values(
        list(OFFER_SORT_COLUMNS),
        kind="mergesort",
    ).reset_index(drop=True)
    return combined


def _to_offer_quote(
    occurred: int,
    available: int,
    sequence: int,
    side: str,
    price: float,
    quantity: float,
    trade_form: str,
    settlement: str,
    conditional: bool,
    event_id: str,
) -> OfferRelationQuote:
    submarket, paper_kind = submarket_for(trade_form, settlement)
    return OfferRelationQuote(
        occurred_epoch=int(occurred),
        side=str(side),
        price_toman=float(price),
        effective_known_epoch=int(available),
        source_sequence=int(sequence),
        event_id=event_id,
        quantity=float(quantity),
        submarket=submarket,
        paper_kind=paper_kind,
        conditional=bool(conditional),
    )


def _to_engine_event(index: int, transition: Any) -> OfferEngineEvent:
    effective = (
        transition.occurred_epoch
        if transition.effective_known_epoch is None
        else int(transition.effective_known_epoch)
    )
    return OfferEngineEvent(
        occurred_epoch=transition.occurred_epoch,
        effective_known_epoch=effective,
        source_sequence=transition.source_sequence,
        event_id=transition.event_id or f"tr-{index:06d}",
        side=transition.trigger_side,
        price_toman=transition.price_toman,
        quantity=transition.quantity,
        submarket=transition.submarket,
        paper_kind=transition.paper_kind,
        gap=transition.gap_depth,
        gap_previous=transition.gap_previous,
        state_current=transition.state_current,
        state_previous=transition.state_previous,
        motion=transition.motion,
        exact_eq=transition.exact_eq,
        availability=transition.reference_availability,
        invalid_price=transition.invalid_price,
        actual_spread_change=transition.actual_spread_change,
        repeat_contact_count_at_level=transition.repeat_contact_count_at_level,
        distinct_opposing_updates=transition.distinct_opposing_updates,
        causal_age_of_opposing_sec=transition.causal_age_of_opposing_sec,
        inverted_event_share=transition.inverted_event_share,
        observed_extrema_gap=transition.observed_extrema_gap,
        conditional=transition.conditional,
    )


def _aux_engine_event(
    occurred: int,
    available: int,
    sequence: int,
    side: str,
    price: float,
    quantity: float,
    trade_form: str,
    settlement: str,
    conditional: bool,
    event_id: str,
) -> OfferEngineEvent:
    submarket, paper_kind = submarket_for(trade_form, settlement)
    return OfferEngineEvent(
        occurred_epoch=int(occurred),
        effective_known_epoch=int(available),
        source_sequence=int(sequence),
        event_id=event_id,
        side=str(side),
        price_toman=float(price),
        quantity=float(quantity),
        submarket=submarket,
        paper_kind=paper_kind,
        availability="NEITHER",
        conditional=bool(conditional),
    )


def _effective_known_epoch(
    occurred: Any, available: Any, persisted: Any
) -> int:
    """``max(occurred, available, persisted)`` with a safe persisted fallback.

    ``P0-01``: an offer is only *knowable* once all three clocks have passed, so
    a record with ``occurred``/``available`` in the past but a future
    ``persisted_epoch`` must stay invisible until persistence happens.
    """

    occurred_epoch = int(occurred)
    available_epoch = int(available)
    known = max(occurred_epoch, available_epoch)
    if persisted is None:
        return known
    try:
        persisted_value = float(persisted)
    except (TypeError, ValueError):
        return known
    if not math.isfinite(persisted_value):
        return known
    return max(known, int(persisted_value))


def _day_offer_rows(
    frame: pd.DataFrame, day_start: int, day_end: int
) -> list[dict[str, Any]]:
    """Slice one Tehran day plus a 1800s lookback; return chronological rows."""

    lo = int(day_start) - DAY_LOOKBACK_SECONDS
    hi = int(day_end)
    occurred = frame["occurred_epoch"].to_numpy(dtype=np.int64)
    left = int(np.searchsorted(occurred, lo, side="left"))
    right = int(np.searchsorted(occurred, hi, side="right"))
    sliced = frame.iloc[left:right]
    rows: list[dict[str, Any]] = []
    for record in sliced.itertuples(index=False):
        form = str(record.trade_form)
        settlement = str(record.settlement)
        side = str(record.side).upper()
        if side not in ("BUY", "SELL"):
            continue
        if str(record.quality_state) != "ELIGIBLE":
            continue
        price = float(record.raw_price_toman)
        if not math.isfinite(price) or price <= 0.0:
            continue
        known_ep = _effective_known_epoch(
            record.occurred_epoch,
            record.available_epoch,
            getattr(record, "persisted_epoch", record.available_epoch),
        )
        primary = (
            form == PRIMARY_FORM
            and settlement == PRIMARY_SETTLEMENT
            and bool(record.is_ml_spot_eligible)
            and not bool(record.is_conditional)
        )
        rows.append(
            {
                "occurred": int(record.occurred_epoch),
                # ``P0-01``: every downstream cutoff/sort check must inspect the
                # *effective known* epoch (max of occurred/available/persisted).
                "available": known_ep,
                "sequence": int(record.source_sequence),
                "side": side,
                "price": price,
                "quantity": (
                    float(record.quantity)
                    if math.isfinite(float(record.quantity))
                    else 1.0
                ),
                "form": form,
                "settlement": settlement,
                "conditional": bool(record.is_conditional),
                "primary": bool(primary),
                "event_id": _event_id(
                    int(record.occurred_epoch),
                    int(record.available_epoch),
                    int(record.source_sequence),
                    side,
                    form,
                    settlement,
                ),
            }
        )
    rows.sort(
        key=lambda row: (
            row["occurred"],
            row["available"],
            row["sequence"],
            row["event_id"],
        )
    )
    return rows


def _extract_at_cutoff(
    cutoff: int,
    primary_events: Sequence[OfferEngineEvent],
    aux_events: Sequence[OfferEngineEvent],
) -> dict[str, Any]:
    # Engine A still sees the merged primary + auxiliary submarket stream.
    merged = list(primary_events) + list(aux_events)
    engine_a = extract_engine_a_features(merged, cutoff_epoch=int(cutoff))
    # ``P0-02`` / ``P1-01``: Engine B is strictly the primary (spot) 128-token
    # sequence -- auxiliary submarkets must never dilute it -- and the premature
    # ``[:400]`` cap is gone so ``extract_engine_b_features`` sees every primary
    # offer inside the 15m window and computes an exact
    # ``skipped_burst_count_5m`` even above 400 events.
    b_events = [
        event
        for event in primary_events
        if int(cutoff) - WINDOW_LOOKBACK_SECONDS <= event.occurred_epoch <= int(cutoff)
    ]
    b_events.sort(
        key=lambda event: (
            event.occurred_epoch,
            event.effective_known_epoch,
            event.source_sequence,
            event.event_id,
        )
    )
    engine_b = extract_engine_b_features(b_events, cutoff_epoch=int(cutoff))
    matrix = np.asarray(engine_b.matrix, dtype=np.float64)
    masks = np.asarray(
        [engine_b.masks[name] for name in MASK_NAMES], dtype=np.uint8
    ).T.astype(np.float32)
    skipped = engine_b.skipped_burst.as_dict()
    return {
        "engine_a": np.asarray(list(engine_a.values), dtype=np.float64),
        "engine_b": matrix.astype(np.float32),
        "masks": masks,
        "skipped": np.asarray(
            [float(skipped[name]) for name in SKIPPED_BURST_FIELDS], dtype=np.float64
        ),
    }


def _process_day_offers(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Worker: one Tehran day -> exact Engine A/B tensors at its anchors."""

    rows = list(payload["rows"])
    anchors = sorted(int(epoch) for epoch in payload["anchors"])
    primary_rows = [row for row in rows if row["primary"]]
    aux_rows = [row for row in rows if not row["primary"]]

    tracker = OfferRelationTracker()
    primary_events: list[OfferEngineEvent] = []
    added_primary = [False] * len(primary_rows)
    max_added_primary = -1
    primary_occurred = [int(row["occurred"]) for row in primary_rows]
    aux_occurred = [int(row["occurred"]) for row in aux_rows]

    anchors_out = np.asarray(anchors, dtype=np.int64)
    matrix_a = np.zeros((len(anchors), ENGINE_A_DIM), dtype=np.float64)
    matrix_b = np.zeros(
        (len(anchors), ENGINE_B_SEQUENCE_LENGTH, len(ENGINE_B_CHANNELS)),
        dtype=np.float32,
    )
    matrix_mask = np.zeros(
        (len(anchors), ENGINE_B_SEQUENCE_LENGTH, len(MASK_NAMES)), dtype=np.float32
    )
    matrix_skipped = np.zeros(
        (len(anchors), len(SKIPPED_BURST_FIELDS)), dtype=np.float64
    )

    for position, cutoff in enumerate(anchors):
        limit_p = bisect.bisect_right(primary_occurred, cutoff)
        newly_ready = [
            idx
            for idx in range(limit_p)
            if not added_primary[idx] and int(primary_rows[idx]["available"]) <= cutoff
        ]
        if newly_ready:
            if newly_ready[0] < max_added_primary:
                for idx in newly_ready:
                    added_primary[idx] = True
                tracker = OfferRelationTracker()
                primary_events = []
                for idx in range(limit_p):
                    if not added_primary[idx]:
                        continue
                    row = primary_rows[idx]
                    transition = tracker.process(
                        _to_offer_quote(
                            occurred=row["occurred"],
                            available=row["available"],
                            sequence=row["sequence"],
                            side=row["side"],
                            price=row["price"],
                            quantity=row["quantity"],
                            trade_form=row["form"],
                            settlement=row["settlement"],
                            conditional=row["conditional"],
                            event_id=row["event_id"],
                        )
                    )
                    primary_events.append(_to_engine_event(len(primary_events), transition))
                max_added_primary = max(max_added_primary, newly_ready[-1])
            else:
                for idx in newly_ready:
                    row = primary_rows[idx]
                    transition = tracker.process(
                        _to_offer_quote(
                            occurred=row["occurred"],
                            available=row["available"],
                            sequence=row["sequence"],
                            side=row["side"],
                            price=row["price"],
                            quantity=row["quantity"],
                            trade_form=row["form"],
                            settlement=row["settlement"],
                            conditional=row["conditional"],
                            event_id=row["event_id"],
                        )
                    )
                    primary_events.append(_to_engine_event(len(primary_events), transition))
                    added_primary[idx] = True
                max_added_primary = newly_ready[-1]

        limit_a = bisect.bisect_right(aux_occurred, cutoff)
        aux_events = [
            _aux_engine_event(
                occurred=row["occurred"],
                available=row["available"],
                sequence=row["sequence"],
                side=row["side"],
                price=row["price"],
                quantity=row["quantity"],
                trade_form=row["form"],
                settlement=row["settlement"],
                conditional=row["conditional"],
                event_id=row["event_id"],
            )
            for row in aux_rows[:limit_a]
            if int(row["available"]) <= cutoff
        ]
        extracted = _extract_at_cutoff(cutoff, primary_events, aux_events)
        matrix_a[position] = extracted["engine_a"]
        matrix_b[position] = extracted["engine_b"]
        matrix_mask[position] = extracted["masks"]
        matrix_skipped[position] = extracted["skipped"]

    return {
        "anchor_epochs": anchors_out,
        "engine_a": matrix_a,
        "engine_b": matrix_b,
        "masks": matrix_mask,
        "skipped": matrix_skipped,
    }


@dataclass(frozen=True)
class OfferFeatureTensors:
    """Aligned offer features for a fixed, sorted anchor list."""

    anchor_epochs: np.ndarray
    engine_a: np.ndarray
    engine_b: np.ndarray
    masks: np.ndarray
    skipped: np.ndarray

    def __post_init__(self) -> None:
        if self.engine_a.ndim != 2 or self.engine_a.shape[1] != ENGINE_A_DIM:
            raise ValueError(f"engine_a must be (N, {ENGINE_A_DIM})")
        if self.engine_b.shape[1:] != (
            ENGINE_B_SEQUENCE_LENGTH,
            len(ENGINE_B_CHANNELS),
        ):
            raise ValueError("engine_b must be (N, 128, 26)")
        if self.masks.shape[1:] != (ENGINE_B_SEQUENCE_LENGTH, len(MASK_NAMES)):
            raise ValueError("masks must be (N, 128, 4)")
        if self.skipped.shape[1] != len(SKIPPED_BURST_FIELDS):
            raise ValueError("skipped must be (N, 6)")
        if not np.all(self.engine_b[:, :, [2, 4, 5]] == 0.0):
            raise ValueError("reserved Engine B channels 2/4/5 must stay 0.0")
        n = len(self.anchor_epochs)
        for name in ("engine_a", "engine_b", "masks", "skipped"):
            if getattr(self, name).shape[0] != n:
                raise ValueError(f"{name} row count must equal anchors")

    @property
    def n_anchors(self) -> int:
        return int(len(self.anchor_epochs))

    def subset(self, anchor_epochs: Iterable[int]) -> "OfferFeatureTensors":
        wanted = [int(epoch) for epoch in anchor_epochs]
        index = {int(epoch): i for i, epoch in enumerate(self.anchor_epochs.tolist())}
        missing = [epoch for epoch in wanted if epoch not in index]
        if missing:
            raise KeyError(f"anchors missing from tensor: {missing[:5]}")
        picked = [index[epoch] for epoch in wanted]
        return OfferFeatureTensors(
            anchor_epochs=np.asarray(wanted, dtype=np.int64),
            engine_a=self.engine_a[picked],
            engine_b=self.engine_b[picked],
            masks=self.masks[picked],
            skipped=self.skipped[picked],
        )


def _cache_digest(
    offers_base: str | Path,
    offers_tail: str | Path,
    anchors: np.ndarray,
) -> str:
    digest = hashlib.sha256()
    digest.update(b"pod-v32-training-offer-features-v3")
    for path in (Path(offers_base), Path(offers_tail)):
        stat = path.stat()
        digest.update(str(path).encode("utf-8"))
        digest.update(str(stat.st_size).encode("ascii"))
        digest.update(str(int(stat.st_mtime_ns)).encode("ascii"))
    digest.update(anchors.astype(np.int64).tobytes())
    return digest.hexdigest()


def _group_anchors_by_day(anchors: Sequence[int]) -> dict[str, list[int]]:
    grouped: dict[str, list[int]] = {}
    for epoch in sorted(int(value) for value in anchors):
        grouped.setdefault(tehran_date_of(epoch), []).append(epoch)
    return grouped


def _day_payload(
    offers: pd.DataFrame, day: str, day_anchors: Sequence[int]
) -> dict[str, Any]:
    day_start = int(
        datetime.fromisoformat(day + "T00:00:00").replace(tzinfo=TEHRAN_TZ).timestamp()
    )
    rows = _day_offer_rows(offers, day_start, day_start + 86400)
    return {"day": day, "rows": rows, "anchors": list(day_anchors)}


def build_offer_feature_tensors(
    anchors: Sequence[int],
    *,
    offers_base: str | Path = DEFAULT_OFFERS_BASE,
    offers_tail: str | Path = DEFAULT_OFFERS_TAIL,
    workers: int = 1,
    staging_dir: str | Path | None = None,
    use_cache: bool = True,
    frame: pd.DataFrame | None = None,
) -> OfferFeatureTensors:
    """Build the exact offer tensors for ``anchors`` (sorted ascending)."""

    anchor_array = np.asarray(sorted({int(value) for value in anchors}), dtype=np.int64)
    if anchor_array.size == 0:
        raise ValueError("at least one anchor is required")

    cache_path: Path | None = None
    if staging_dir is not None and use_cache:
        digest = _cache_digest(offers_base, offers_tail, anchor_array)
        cache_dir = Path(staging_dir) / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_path = cache_dir / f"offer_features_{digest}.npz"
        if cache_path.exists():
            with np.load(cache_path) as cached:
                return OfferFeatureTensors(
                    anchor_epochs=cached["anchor_epochs"],
                    engine_a=cached["engine_a"],
                    engine_b=cached["engine_b"],
                    masks=cached["masks"],
                    skipped=cached["skipped"],
                )

    offers = frame if frame is not None else load_offers_frame(offers_base, offers_tail)
    grouped = _group_anchors_by_day(anchor_array.tolist())

    worker_count = max(1, min(int(workers), max(1, len(grouped))))
    results: list[dict[str, Any]] = []
    days = list(grouped.items())
    if worker_count == 1:
        for day, day_anchors in days:
            results.append(_process_day_offers(_day_payload(offers, day, day_anchors)))
    else:
        # Bound peak memory: only ``2 * workers`` days are materialised at once.
        batch_size = max(worker_count, 2 * worker_count)
        with ProcessPoolExecutor(max_workers=worker_count) as pool:
            for start in range(0, len(days), batch_size):
                batch = days[start : start + batch_size]
                payloads = [
                    _day_payload(offers, day, day_anchors)
                    for day, day_anchors in batch
                ]
                results.extend(pool.map(_process_day_offers, payloads))
                del payloads

    anchors_cat = np.concatenate([result["anchor_epochs"] for result in results])
    a_cat = np.concatenate([result["engine_a"] for result in results])
    b_cat = np.concatenate([result["engine_b"] for result in results])
    mask_cat = np.concatenate([result["masks"] for result in results])
    skip_cat = np.concatenate([result["skipped"] for result in results])
    order = np.argsort(anchors_cat, kind="mergesort")
    tensors = OfferFeatureTensors(
        anchor_epochs=anchors_cat[order].astype(np.int64),
        engine_a=a_cat[order].astype(np.float64),
        engine_b=b_cat[order].astype(np.float32),
        masks=mask_cat[order].astype(np.float32),
        skipped=skip_cat[order].astype(np.float64),
    )

    if cache_path is not None:
        tmp = cache_path.with_suffix(".npz.tmp")
        with open(tmp, "wb") as handle:
            np.savez(
                handle,
                anchor_epochs=tensors.anchor_epochs,
                engine_a=tensors.engine_a,
                engine_b=tensors.engine_b,
                masks=tensors.masks,
                skipped=tensors.skipped,
            )
        os.replace(tmp, cache_path)
    return tensors


def extract_single_anchor_offer_features(
    origin_close_epoch: int,
    *,
    offers_tail: str | Path = DEFAULT_OFFERS_TAIL,
    offers_frame: pd.DataFrame | None = None,
) -> tuple[OfferFeatureTensors, int]:
    """Extract live single-anchor Engine A/B tensors from the offer tail cache.

    The slice is exactly ``[anchor - DAY_LOOKBACK_SECONDS, anchor]`` by
    ``occurred_epoch`` (the same window ``_day_offer_rows`` re-applies), and only
    offers with ``max(occurred, available) <= anchor`` can move a feature.  The
    tensors therefore match ``build_offer_feature_tensors`` bit-for-bit on the
    same window with zero future-offer leakage.
    """

    epoch = int(origin_close_epoch)
    window_start = epoch - DAY_LOOKBACK_SECONDS

    def empty() -> tuple[OfferFeatureTensors, int]:
        return (
            OfferFeatureTensors(
                anchor_epochs=np.array([epoch], dtype=np.int64),
                engine_a=np.zeros((1, ENGINE_A_DIM), dtype=np.float64),
                engine_b=np.zeros(
                    (1, ENGINE_B_SEQUENCE_LENGTH, len(ENGINE_B_CHANNELS)),
                    dtype=np.float32,
                ),
                masks=np.zeros(
                    (1, ENGINE_B_SEQUENCE_LENGTH, len(MASK_NAMES)), dtype=np.float32
                ),
                skipped=np.zeros((1, len(SKIPPED_BURST_FIELDS)), dtype=np.float64),
            ),
            0,
        )

    if offers_frame is not None:
        frame = offers_frame
    else:
        path = Path(offers_tail)
        if not path.exists():
            return empty()
        frame = pd.read_parquet(path, columns=list(OFFER_COLUMNS), engine="pyarrow")

    occurred = frame["occurred_epoch"].to_numpy(dtype=np.int64)
    mask = (occurred >= window_start) & (occurred <= epoch)
    sliced = frame.loc[mask].drop_duplicates(subset=list(DEDUP_COLUMNS), keep="first")
    sliced = sliced.sort_values(
        list(OFFER_SORT_COLUMNS),
        kind="mergesort",
    ).reset_index(drop=True)

    day_rows = _day_offer_rows(sliced, epoch, epoch)
    processed = _process_day_offers({"rows": day_rows, "anchors": [epoch]})
    tensors = OfferFeatureTensors(
        anchor_epochs=np.asarray(processed["anchor_epochs"], dtype=np.int64),
        engine_a=np.asarray(processed["engine_a"], dtype=np.float64),
        engine_b=np.asarray(processed["engine_b"], dtype=np.float32),
        masks=np.asarray(processed["masks"], dtype=np.float32),
        skipped=np.asarray(processed["skipped"], dtype=np.float64),
    )
    offer_count = sum(
        1 for row in day_rows if int(row["available"]) <= epoch
    )
    return tensors, offer_count


def _reference_extract_for_anchor(
    frame: pd.DataFrame, cutoff: int
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Standalone reference path: fresh tracker over the full day prefix."""

    day_start = int(
        datetime.fromisoformat(tehran_date_of(cutoff) + "T00:00:00")
        .replace(tzinfo=TEHRAN_TZ)
        .timestamp()
    )
    rows = _day_offer_rows(frame, day_start, day_start + 86400)
    primary = [row for row in rows if row["primary"]]
    aux = [row for row in rows if not row["primary"]]

    quotes = [
        _to_offer_quote(
            occurred=row["occurred"],
            available=row["available"],
            sequence=row["sequence"],
            side=row["side"],
            price=row["price"],
            quantity=row["quantity"],
            trade_form=row["form"],
            settlement=row["settlement"],
            conditional=row["conditional"],
            event_id=row["event_id"],
        )
        for row in primary
        if int(row["available"]) <= int(cutoff)
    ]
    tracker = OfferRelationTracker()
    transitions = tracker.process_batch(quotes)
    primary_events = [
        _to_engine_event(index, transition)
        for index, transition in enumerate(transitions)
    ]
    aux_events = [
        _aux_engine_event(
            occurred=row["occurred"],
            available=row["available"],
            sequence=row["sequence"],
            side=row["side"],
            price=row["price"],
            quantity=row["quantity"],
            trade_form=row["form"],
            settlement=row["settlement"],
            conditional=row["conditional"],
            event_id=row["event_id"],
        )
        for row in aux
        if int(row["available"]) <= int(cutoff)
    ]
    extracted = _extract_at_cutoff(int(cutoff), primary_events, aux_events)
    return (
        extracted["engine_a"],
        extracted["engine_b"],
        extracted["masks"],
        extracted["skipped"],
    )


def verify_engine_parity(
    offers_df: pd.DataFrame,
    anchor_epochs: Sequence[int],
    *,
    tolerance: float = 1e-5,
    future_offset_seconds: int = 60,
) -> dict[str, float]:
    """Prove exact engine parity and zero future-offer leakage.

    Returns ``max_abs_diff`` (fast vs standalone), the same metric per feature
    family, and ``future_max_abs_diff`` which must be exactly ``0.0`` after
    injecting a future-known offer.
    """

    anchors = sorted({int(value) for value in anchor_epochs})
    if not anchors:
        raise ValueError("anchor_epochs must be non-empty")
    fast = build_offer_feature_tensors(
        anchors, frame=offers_df, workers=1, use_cache=False
    )
    index = {int(epoch): position for position, epoch in enumerate(fast.anchor_epochs)}
    report: dict[str, float] = {
        "max_abs_diff": 0.0,
        "max_abs_diff_engine_a": 0.0,
        "max_abs_diff_engine_b": 0.0,
        "max_abs_diff_masks": 0.0,
        "max_abs_diff_skipped": 0.0,
    }
    for anchor in anchors:
        position = index[anchor]
        ref_a, ref_b, ref_masks, ref_skipped = _reference_extract_for_anchor(
            offers_df, anchor
        )
        diff_a = float(np.max(np.abs(fast.engine_a[position] - ref_a)))
        diff_b = float(np.max(np.abs(fast.engine_b[position] - ref_b)))
        diff_m = float(np.max(np.abs(fast.masks[position] - ref_masks)))
        diff_s = float(np.max(np.abs(fast.skipped[position] - ref_skipped)))
        report["max_abs_diff_engine_a"] = max(report["max_abs_diff_engine_a"], diff_a)
        report["max_abs_diff_engine_b"] = max(report["max_abs_diff_engine_b"], diff_b)
        report["max_abs_diff_masks"] = max(report["max_abs_diff_masks"], diff_m)
        report["max_abs_diff_skipped"] = max(report["max_abs_diff_skipped"], diff_s)
        report["max_abs_diff"] = max(
            report["max_abs_diff"], diff_a, diff_b, diff_m, diff_s
        )
    if report["max_abs_diff"] > tolerance:
        raise AssertionError(
            f"offer engine parity failed: {report['max_abs_diff']} > {tolerance}"
        )

    # A future-known offer must never move a value.
    last_anchor = anchors[-1]
    future_row = {
        "occurred_epoch": np.int64(last_anchor + 10),
        "available_epoch": np.int64(last_anchor + future_offset_seconds),
        "persisted_epoch": np.int64(last_anchor + future_offset_seconds),
        "source_sequence": np.int64(int(offers_df["source_sequence"].max()) + 1),
        "trade_form": "PAPER_NORMAL",
        "settlement": "TOMORROW",
        "side": "BUY",
        "raw_price_toman": np.float64(1.0e12),
        "quantity": np.float64(3.0),
        "is_ml_spot_eligible": True,
        "is_conditional": False,
        "quality_state": "ELIGIBLE",
    }
    mutated = pd.concat([offers_df, pd.DataFrame([future_row])], ignore_index=True)
    fast_future = build_offer_feature_tensors(
        anchors, frame=mutated, workers=1, use_cache=False
    )
    future_diff = max(
        float(np.max(np.abs(fast.engine_a - fast_future.engine_a))),
        float(np.max(np.abs(fast.engine_b - fast_future.engine_b))),
        float(np.max(np.abs(fast.masks - fast_future.masks))),
        float(np.max(np.abs(fast.skipped - fast_future.skipped))),
    )
    report["future_max_abs_diff"] = future_diff
    if future_diff != 0.0:
        raise AssertionError(f"future offer leaked into features: {future_diff} != 0.0")

    # ``P0-01``: a *past* occurred/available but *future*-persisted offer must
    # also never leak -- the effective known epoch is
    # ``max(occurred, available, persisted)``.
    persisted_row = {
        "occurred_epoch": np.int64(last_anchor - 20),
        "available_epoch": np.int64(last_anchor - 19),
        "persisted_epoch": np.int64(last_anchor + future_offset_seconds),
        "source_sequence": np.int64(int(offers_df["source_sequence"].max()) + 2),
        "trade_form": "PAPER_NORMAL",
        "settlement": "TOMORROW",
        "side": "BUY",
        "raw_price_toman": np.float64(1.0e12),
        "quantity": np.float64(10.0),
        "is_ml_spot_eligible": True,
        "is_conditional": False,
        "quality_state": "ELIGIBLE",
    }
    persisted_mutated = pd.concat(
        [offers_df, pd.DataFrame([persisted_row])], ignore_index=True
    )
    fast_persisted = build_offer_feature_tensors(
        anchors, frame=persisted_mutated, workers=1, use_cache=False
    )
    persisted_diff = max(
        float(np.max(np.abs(fast.engine_a - fast_persisted.engine_a))),
        float(np.max(np.abs(fast.engine_b - fast_persisted.engine_b))),
        float(np.max(np.abs(fast.masks - fast_persisted.masks))),
        float(np.max(np.abs(fast.skipped - fast_persisted.skipped))),
    )
    report["persisted_future_max_abs_diff"] = persisted_diff
    if persisted_diff != 0.0:
        raise AssertionError(
            f"future-persisted offer leaked into features: {persisted_diff} != 0.0"
        )
    return report


def anchor_epoch_bounds(anchors: Sequence[int]) -> tuple[int, int]:
    if not anchors:
        raise ValueError("anchors must be non-empty")
    return min(anchors), max(anchors)


def binary_search_cutoff(sorted_epochs: Sequence[int], cutoff: int) -> int:
    """Number of epochs ``<= cutoff`` (uses ``bisect_right``)."""

    return bisect.bisect_right(sorted_epochs, int(cutoff))

