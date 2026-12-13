"""Dual-reference 3x3 offer relation state machine (Stage 1).

Reference 1 is the latest fresh valid quote per side.  Reference 2 is an
independent monotone max-deque over signed price that reproduces the window
extrema calculation of ``pod_v32_rev3_design_probes_20261213.py``.  The two
references never mask each other: an extrema ``STATIC`` can coexist with a
latest-reference ``RETREAT``.

Expiry happens before reference resolution by default.  Every event keeps the
raw trigger side separate from the inferred driver.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
import math
from types import MappingProxyType
from typing import Any

STATE_OPEN = "OPEN"
STATE_LOCK = "LOCK"
STATE_CROSS = "CROSS"
GAP_STATES: tuple[str, ...] = (STATE_OPEN, STATE_LOCK, STATE_CROSS)

MOTION_ADVANCE = "ADVANCE"
MOTION_STATIC = "STATIC"
MOTION_RETREAT = "RETREAT"
GAP_MOTIONS: tuple[str, ...] = (MOTION_ADVANCE, MOTION_STATIC, MOTION_RETREAT)

DRIVER_BID_LED = "BID_LED"
DRIVER_ASK_LED = "ASK_LED"
DRIVER_BALANCED = "BALANCED"
DRIVER_UNKNOWN = "UNKNOWN"
INFERRED_DRIVERS: tuple[str, ...] = (
    DRIVER_BID_LED,
    DRIVER_ASK_LED,
    DRIVER_BALANCED,
    DRIVER_UNKNOWN,
)

REFERENCE_BOTH = "BOTH"
REFERENCE_NO_PRIOR_SAME = "NO_PRIOR_SAME"
REFERENCE_NO_OPPOSITE = "NO_OPPOSITE"
REFERENCE_NEITHER = "NEITHER"

SIDE_SIGN = {"BUY": 1, "SELL": -1}


def classify_gap_state(gap: float, eps: float = 1.0) -> str:
    """``OPEN`` (g < -eps), ``LOCK`` (|g| <= eps), ``CROSS`` (g > eps)."""

    if gap < -eps:
        return STATE_OPEN
    if gap > eps:
        return STATE_CROSS
    return STATE_LOCK


def classify_gap_motion(change: float, eps: float = 1.0) -> str:
    """``ADVANCE`` / ``STATIC`` / ``RETREAT`` over one gap transition."""

    if change > eps:
        return MOTION_ADVANCE
    if change < -eps:
        return MOTION_RETREAT
    return MOTION_STATIC


@dataclass(frozen=True)
class OfferRelationConfig:
    """Explicit Rev 3 reference configuration with fail-closed validation."""

    ttl_seconds: int = 300
    contact_ttl_seconds: int = 180
    tolerance_toman: float = 1.0
    expiry_before_reference: bool = True

    def __post_init__(self) -> None:
        for name in ("ttl_seconds", "contact_ttl_seconds"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{name} must be an int")
            if value < 0:
                raise ValueError(f"{name} must be >= 0")
        if isinstance(self.tolerance_toman, bool) or not isinstance(
            self.tolerance_toman, (int, float)
        ):
            raise TypeError("tolerance_toman must be numeric")
        if not math.isfinite(float(self.tolerance_toman)):
            raise ValueError("tolerance_toman must be finite")
        if float(self.tolerance_toman) < 0.0:
            raise ValueError("tolerance_toman must be >= 0")
        if not isinstance(self.expiry_before_reference, bool):
            raise TypeError("expiry_before_reference must be a bool")

    @property
    def eps(self) -> float:
        return float(self.tolerance_toman)


@dataclass(frozen=True)
class OfferRelationQuote:
    """One known-set offer input in the dual-reference stream."""

    occurred_epoch: int
    side: str
    price_toman: float
    effective_known_epoch: int
    source_sequence: int = 0
    event_id: str = ""
    quantity: float = 1.0
    submarket: str = "SPOT"
    paper_kind: str = "PAPER_NORMAL"
    conditional: bool = False

    def __post_init__(self) -> None:
        for name in ("occurred_epoch", "effective_known_epoch", "source_sequence"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{name} must be an int")
            if value < 0:
                raise ValueError(f"{name} must be >= 0")
        if not isinstance(self.side, str):
            raise TypeError("side must be a string")
        if isinstance(self.price_toman, bool) or not isinstance(
            self.price_toman, (int, float)
        ):
            raise TypeError("price_toman must be numeric")
        if not isinstance(self.event_id, str):
            raise TypeError("event_id must be a string")
        # ``P1-04``: quantity, submarket, paper kind and conditionality are
        # carried losslessly through to the engine adapter.
        if isinstance(self.quantity, bool) or not isinstance(
            self.quantity, (int, float)
        ):
            raise TypeError("quantity must be numeric")
        quantity = float(self.quantity)
        if not math.isfinite(quantity):
            raise ValueError("quantity must be finite")
        if quantity < 0.0:
            raise ValueError("quantity must be >= 0")
        object.__setattr__(self, "quantity", quantity)
        if not isinstance(self.submarket, str):
            raise TypeError("submarket must be a string")
        if not isinstance(self.paper_kind, str):
            raise TypeError("paper_kind must be a string")
        if not isinstance(self.conditional, bool):
            raise TypeError("conditional must be a bool")


@dataclass(frozen=True)
class OfferTransitionEvent:
    """One append-only dual-reference relation event."""

    occurred_epoch: int
    trigger_side: str
    price_toman: float
    reference_availability: str
    state_previous: str | None
    state_current: str | None
    state_pair: str | None
    motion: str | None
    inferred_driver: str
    exact_eq: bool
    gap_depth: float | None
    actual_spread_change: float | None
    causal_age_of_opposing_sec: int | None
    repeat_contact_count_at_level: int
    distinct_opposing_updates: int
    inverted_elapsed_sec: int
    inverted_event_share: float
    extrema_state_prev: str | None
    extrema_state_curr: str | None
    extrema_pair: str | None
    extrema_motion: str | None
    observed_extrema_gap: float | None
    invalid_price: bool = False
    # ``P1-04``: lossless provenance fields appended after ``invalid_price`` so
    # every existing positional construction stays byte-compatible.
    event_id: str = ""
    effective_known_epoch: int | None = None
    source_sequence: int = 0
    quantity: float = 1.0
    submarket: str = "SPOT"
    paper_kind: str = "PAPER_NORMAL"
    conditional: bool = False
    gap_previous: float | None = None
    opposite_event_id: str | None = None
    prior_same_event_id: str | None = None


@dataclass(frozen=True)
class _QuotePoint:
    occurred_epoch: int
    price_toman: float
    sequence: int
    event_id: str


def _coerce_relation_quote(quote: Any) -> OfferRelationQuote:
    """Accept the typed quote, a mapping, or any object with the core fields.

    ``P1-04``: ``offer_intake.IntakeApplication`` / ``QuoteDelivery`` expose
    ``occurred_epoch``, ``side`` and ``price_toman`` but nothing else, so the
    adapter fills submarket (``market_class`` fallback), quantity, paper kind,
    conditionality and knowledge/sequence/event metadata with safe defaults.
    """

    if isinstance(quote, OfferRelationQuote):
        return quote
    if isinstance(quote, Mapping):
        occurred = quote["occurred_epoch"]
        return OfferRelationQuote(
            occurred_epoch=occurred,
            side=quote["side"],
            price_toman=quote.get("price_toman", quote.get("price")),
            effective_known_epoch=quote.get("effective_known_epoch", occurred),
            source_sequence=quote.get("source_sequence", 0),
            event_id=str(quote.get("event_id", "")),
            quantity=quote.get("quantity", 1.0),
            submarket=quote.get("submarket")
            or quote.get("market_class")
            or "SPOT",
            paper_kind=quote.get("paper_kind") or "PAPER_NORMAL",
            conditional=(
                False
                if quote.get("conditional") is None
                else quote.get("conditional")
            ),
        )
    occurred = getattr(quote, "occurred_epoch", None)
    if occurred is None:
        raise TypeError(
            "quote must be an OfferRelationQuote, mapping or object with "
            "occurred_epoch/side/price_toman"
        )
    price = getattr(quote, "price_toman", None)
    if price is None:
        price = getattr(quote, "price", None)
    quantity = getattr(quote, "quantity", None)
    return OfferRelationQuote(
        occurred_epoch=occurred,
        side=getattr(quote, "side"),
        price_toman=price,
        effective_known_epoch=getattr(quote, "effective_known_epoch", occurred)
        if getattr(quote, "effective_known_epoch", None) is not None
        else occurred,
        source_sequence=getattr(quote, "source_sequence", 0) or 0,
        event_id=str(getattr(quote, "event_id", "") or ""),
        quantity=quantity if quantity is not None else 1.0,
        submarket=str(
            getattr(quote, "submarket", None)
            or getattr(quote, "market_class", None)
            or "SPOT"
        ),
        paper_kind=str(getattr(quote, "paper_kind", "PAPER_NORMAL") or "PAPER_NORMAL"),
        conditional=getattr(quote, "conditional", False),
    )


class OfferRelationTracker:
    """Stateful dual-reference tracker; every event is an immutable snapshot."""

    def __init__(
        self,
        config: OfferRelationConfig | None = None,
        *,
        eps: float | None = None,
        ttl_seconds: int | None = None,
        contact_ttl_seconds: int | None = None,
        tolerance_toman: float | None = None,
        expiry_before_reference: bool | None = None,
    ) -> None:
        overrides = {
            name: value
            for name, value in (
                ("ttl_seconds", ttl_seconds),
                ("contact_ttl_seconds", contact_ttl_seconds),
                ("tolerance_toman", tolerance_toman),
                ("expiry_before_reference", expiry_before_reference),
            )
            if value is not None
        }
        if config is not None and overrides:
            raise ValueError(
                "pass either a config object or explicit overrides, not both"
            )
        self.config = config or OfferRelationConfig(**overrides)
        self.eps = self.config.eps if eps is None else float(eps)
        if not math.isfinite(self.eps) or self.eps < 0.0:
            raise ValueError("eps must be a finite value >= 0")
        self.reset()

    # -- session / reset ---------------------------------------------------
    def reset(self) -> None:
        """Clear every reference, deque, counter and session marker."""

        self._latest: dict[int, _QuotePoint | None] = {1: None, -1: None}
        self._book: dict[int, deque[_QuotePoint]] = {
            1: deque(),
            -1: deque(),
        }
        # ``P1-04``: every window accumulator is a bounded deque pruned in
        # ``_expire`` so long-lived trackers cannot grow without limit.
        self._history: dict[int, deque[tuple[int, float]]] = {
            1: deque(),
            -1: deque(),
        }
        self._side_epochs: dict[int, deque[int]] = {1: deque(), -1: deque()}
        self._inverted_window: deque[tuple[int, bool]] = deque()
        self._events = 0
        self._inverted_events = 0
        self._inverted_elapsed = 0
        self._inverted_state = False
        self._previous_epoch: int | None = None
        self._session_id: str | None = None

    def begin_session(self, session_id: str) -> None:
        """Explicit session boundary: a new id resets all references."""

        if not isinstance(session_id, str) or not session_id:
            raise ValueError("session_id must be a non-empty string")
        if self._session_id is not None and self._session_id != session_id:
            self.reset()
        self._session_id = session_id

    # -- expiry ------------------------------------------------------------
    def _expire(self, now: int) -> None:
        ttl = self.config.ttl_seconds
        for side in (1, -1):
            queue = self._book[side]
            while queue and now - queue[0].occurred_epoch > ttl:
                queue.popleft()
            point = self._latest[side]
            if point is not None and now - point.occurred_epoch > ttl:
                self._latest[side] = None
        # Contact history outlives the reference TTL by ``contact_ttl_seconds``.
        history_ttl = max(self.config.contact_ttl_seconds, ttl)
        for side in (1, -1):
            history = self._history[side]
            while history and now - history[0][0] > history_ttl:
                history.popleft()
            epochs = self._side_epochs[side]
            while epochs and now - epochs[0] > ttl:
                epochs.popleft()
        inverted_ttl = max(300, ttl)
        while self._inverted_window and now - self._inverted_window[0][0] > inverted_ttl:
            self._inverted_window.popleft()


    # -- reference 1: latest fresh quote per side --------------------------
    def _reference(
        self, sign: int, price: float
    ) -> dict[str, Any]:
        opposite = self._latest[-sign]
        prior_same = self._latest[sign]
        result: dict[str, Any] = {
            "availability": REFERENCE_NEITHER,
            "g0": None,
            "g": None,
            "state_previous": None,
            "state_current": None,
            "motion": None,
            "exact_eq": False,
            "gap_depth": None,
            "opposite": opposite,
            "prior_same": prior_same,
        }
        if prior_same is not None and opposite is not None:
            g0 = sign * (prior_same.price_toman - opposite.price_toman)
            g = sign * (price - opposite.price_toman)
            state_previous = classify_gap_state(g0, self.eps)
            state_current = classify_gap_state(g, self.eps)
            result.update(
                availability=REFERENCE_BOTH,
                g0=g0,
                g=g,
                state_previous=state_previous,
                state_current=state_current,
                motion=classify_gap_motion(g - g0, self.eps),
                exact_eq=price == opposite.price_toman,
                gap_depth=g,
            )
        elif opposite is not None:
            g = sign * (price - opposite.price_toman)
            result.update(
                availability=REFERENCE_NO_PRIOR_SAME,
                g=g,
                state_current=classify_gap_state(g, self.eps),
                exact_eq=price == opposite.price_toman,
                gap_depth=g,
            )
        elif prior_same is not None:
            result.update(availability=REFERENCE_NO_OPPOSITE)
        return result

    # -- reference 2: independent window extrema ---------------------------
    def _extrema(self, sign: int, price: float) -> dict[str, Any]:
        same_queue = self._book[sign]
        opposite_queue = self._book[-sign]
        result: dict[str, Any] = {
            "prev": None,
            "curr": None,
            "pair": None,
            "motion": None,
            "observed_extrema_gap": None,
        }
        if not same_queue or not opposite_queue:
            return result
        best_same = same_queue[0].price_toman
        best_opposite = opposite_queue[0].price_toman
        a_best = sign * (best_same - best_opposite)
        b_best = max(a_best, sign * (price - best_opposite))
        state_prev = classify_gap_state(a_best, self.eps)
        state_curr = classify_gap_state(b_best, self.eps)
        result.update(
            prev=state_prev,
            curr=state_curr,
            pair=f"{state_prev}->{state_curr}",
            motion=classify_gap_motion(b_best - a_best, self.eps),
            observed_extrema_gap=b_best,
        )
        return result

    def _spread_change(
        self, sign: int, price: float
    ) -> tuple[float | None, float | None]:
        bid_point = self._latest[1]
        ask_point = self._latest[-1]
        bid = bid_point.price_toman if bid_point is not None else None
        ask = ask_point.price_toman if ask_point is not None else None
        before = (bid - ask) if bid is not None and ask is not None else None
        if sign == 1:
            after = (price - ask) if ask is not None else None
        else:
            after = (bid - price) if bid is not None else None
        change = (
            after - before
            if after is not None and before is not None
            else None
        )
        return change, after

    def _infer_driver(
        self,
        sign: int,
        reference: Mapping[str, Any],
    ) -> str:
        state_current = reference["state_current"]
        state_previous = reference["state_previous"]
        motion = reference["motion"]
        if state_current is None:
            return DRIVER_UNKNOWN
        if reference["exact_eq"]:
            return DRIVER_BALANCED
        if reference["availability"] != REFERENCE_BOTH:
            # A one-sided or absent reference cannot attribute leadership.
            return DRIVER_UNKNOWN
        if state_current == STATE_CROSS:
            return DRIVER_BID_LED if sign == 1 else DRIVER_ASK_LED
        if state_previous == STATE_CROSS:
            return DRIVER_ASK_LED if sign == -1 else DRIVER_BID_LED
        if motion == MOTION_ADVANCE:
            return DRIVER_BID_LED if sign == 1 else DRIVER_ASK_LED
        if motion == MOTION_RETREAT:
            return DRIVER_ASK_LED if sign == 1 else DRIVER_BID_LED
        return DRIVER_BALANCED


    # -- event processing --------------------------------------------------
    def process(
        self, quote: OfferRelationQuote | Mapping[str, Any]
    ) -> OfferTransitionEvent:
        quote = _coerce_relation_quote(quote)
        now = quote.occurred_epoch
        price = float(quote.price_toman)
        if not math.isfinite(price) or price <= 0.0 or quote.side not in SIDE_SIGN:
            self.reset()
            return OfferTransitionEvent(
                occurred_epoch=now,
                trigger_side=quote.side,
                price_toman=price,
                reference_availability=REFERENCE_NEITHER,
                state_previous=None,
                state_current=None,
                state_pair=None,
                motion=None,
                inferred_driver=DRIVER_UNKNOWN,
                exact_eq=False,
                gap_depth=None,
                actual_spread_change=None,
                causal_age_of_opposing_sec=None,
                repeat_contact_count_at_level=0,
                distinct_opposing_updates=0,
                inverted_elapsed_sec=0,
                inverted_event_share=0.0,
                extrema_state_prev=None,
                extrema_state_curr=None,
                extrema_pair=None,
                extrema_motion=None,
                observed_extrema_gap=None,
                invalid_price=True,
                event_id=quote.event_id,
                effective_known_epoch=quote.effective_known_epoch,
                source_sequence=quote.source_sequence,
                quantity=quote.quantity,
                submarket=quote.submarket,
                paper_kind=quote.paper_kind,
                conditional=quote.conditional,
            )
        sign = SIDE_SIGN[quote.side]
        if self.config.expiry_before_reference:
            self._expire(now)
            reference = self._reference(sign, price)
        else:
            reference = self._reference(sign, price)
            self._expire(now)
        extrema = self._extrema(sign, price)
        spread_change, spread_after = self._spread_change(sign, price)
        opposite = reference["opposite"]
        prior_same = reference["prior_same"]
        contact_count = sum(
            1
            for contact_epoch, contact_price in self._history[sign]
            if now - contact_epoch <= self.config.contact_ttl_seconds
            and abs(contact_price - price) <= self.eps
        )
        distinct_opposing = len(self._side_epochs[-sign])
        causal_age = (
            now - opposite.occurred_epoch if opposite is not None else None
        )
        # Inverted-time and inverted-event share stay separate accumulators.
        if self._previous_epoch is not None and self._inverted_state:
            elapsed = max(0, now - self._previous_epoch)
            if spread_after is None:
                elapsed = min(elapsed, self.config.ttl_seconds)
            self._inverted_elapsed += elapsed
        if spread_after is not None:
            self._events += 1
            # Raw bid-minus-ask: a positive value means the book is inverted.
            self._inverted_state = spread_after > 0.0
            # ``P1-04``: the bounded window keeps only evaluated observations.
            self._inverted_window.append((now, self._inverted_state))
            if self._inverted_state:
                self._inverted_events += 1
        else:
            self._inverted_state = False
        self._previous_epoch = now
        state_previous = reference["state_previous"]
        state_current = reference["state_current"]
        pair = (
            f"{state_previous}->{state_current}"
            if state_previous is not None and state_current is not None
            else None
        )
        event = OfferTransitionEvent(
            occurred_epoch=now,
            trigger_side=quote.side,
            price_toman=price,
            reference_availability=reference["availability"],
            state_previous=state_previous,
            state_current=state_current,
            state_pair=pair,
            motion=reference["motion"],
            inferred_driver=self._infer_driver(sign, reference),
            exact_eq=bool(reference["exact_eq"]),
            gap_depth=reference["gap_depth"],
            actual_spread_change=spread_change,
            causal_age_of_opposing_sec=causal_age,
            repeat_contact_count_at_level=contact_count,
            distinct_opposing_updates=distinct_opposing,
            inverted_elapsed_sec=self._inverted_elapsed,
            inverted_event_share=(
                sum(1 for _, inverted in self._inverted_window if inverted)
                / len(self._inverted_window)
                if self._inverted_window
                else 0.0
            ),
            extrema_state_prev=extrema["prev"],
            extrema_state_curr=extrema["curr"],
            extrema_pair=extrema["pair"],
            extrema_motion=extrema["motion"],
            observed_extrema_gap=extrema["observed_extrema_gap"],
            invalid_price=False,
            event_id=quote.event_id,
            effective_known_epoch=quote.effective_known_epoch,
            source_sequence=quote.source_sequence,
            quantity=quote.quantity,
            submarket=quote.submarket,
            paper_kind=quote.paper_kind,
            conditional=quote.conditional,
            gap_previous=reference["g0"],
            opposite_event_id=(
                opposite.event_id if opposite is not None else None
            ),
            prior_same_event_id=(
                prior_same.event_id if prior_same is not None else None
            ),
        )
        point = _QuotePoint(
            occurred_epoch=now,
            price_toman=price,
            sequence=quote.source_sequence,
            event_id=quote.event_id,
        )
        self._latest[sign] = point
        self._history[sign].append((now, price))
        self._side_epochs[sign].append(now)
        queue = self._book[sign]
        while queue and sign * queue[-1].price_toman <= sign * price:
            queue.pop()
        queue.append(point)
        return event

    def process_batch(
        self, quotes: Iterable[OfferRelationQuote | Mapping[str, Any]]
    ) -> tuple[OfferTransitionEvent, ...]:
        ordered = sorted(
            (_coerce_relation_quote(quote) for quote in quotes),
            key=lambda quote: (
                quote.occurred_epoch,
                quote.effective_known_epoch,
                quote.source_sequence,
                quote.event_id,
            ),
        )
        return tuple(self.process(quote) for quote in ordered)

    def update(self, quote: OfferRelationQuote) -> OfferTransitionEvent:
        """Alias for :meth:`process` for streaming call sites."""

        return self.process(quote)



@dataclass(frozen=True)
class TransitionGridResult:
    """Completeness evidence for the 3x3 state and 3-bin motion grid."""

    total: int
    pairs: Mapping[str, int]
    missing_pairs: tuple[str, ...]
    motion_bins: tuple[str, ...]
    unclassified: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "pairs", MappingProxyType(dict(self.pairs)))

    @property
    def state_pair_count(self) -> int:
        return len(self.pairs)

    @property
    def missing_count(self) -> int:
        return len(self.missing_pairs)

    @property
    def motion_count(self) -> int:
        return len(self.motion_bins)


def evaluate_transition_grid(
    lo: int = -5, hi: int = 5, eps: float = 1.0
) -> TransitionGridResult:
    """Map every integer ``(g0, g)`` pair to one of the nine ordered pairs."""

    if isinstance(lo, bool) or not isinstance(lo, int):
        raise TypeError("lo must be an int")
    if isinstance(hi, bool) or not isinstance(hi, int):
        raise TypeError("hi must be an int")
    if hi < lo:
        raise ValueError("hi must be >= lo")
    if isinstance(eps, bool) or not isinstance(eps, (int, float)):
        raise TypeError("eps must be numeric")
    if not math.isfinite(float(eps)) or float(eps) < 0.0:
        raise ValueError("eps must be a finite value >= 0")
    counts: dict[str, int] = {}
    motions: set[str] = set()
    total = 0
    for g0 in range(lo, hi + 1):
        state_previous = classify_gap_state(float(g0), float(eps))
        for g in range(lo, hi + 1):
            state_current = classify_gap_state(float(g), float(eps))
            key = f"{state_previous}->{state_current}"
            counts[key] = counts.get(key, 0) + 1
            motions.add(classify_gap_motion(float(g - g0), float(eps)))
            total += 1
    expected = {
        f"{previous}->{current}"
        for previous in GAP_STATES
        for current in GAP_STATES
    }
    missing = tuple(sorted(expected - set(counts)))
    unclassified = total - sum(counts.values())
    return TransitionGridResult(
        total=total,
        pairs={key: counts[key] for key in sorted(counts)},
        missing_pairs=missing,
        motion_bins=tuple(
            motion for motion in GAP_MOTIONS if motion in motions
        ),
        unclassified=unclassified,
    )

