"""Atomic quote intake and common causal cleaner (Stage 1).

Every physical delivery is recorded once and classified into exactly one of the
ten dispositions, so ``total_received == sum(disposition_counts.values())`` is a
structural invariant independent of any downstream tensor truncation.

The cleaner never merges a physical/swim/today quote into the primary
``PAPER_NORMAL`` ``TOMORROW`` stream; a corroborating physical move is attached
as a boolean flag on the primary application only.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math
from types import MappingProxyType
from typing import Any

from .contracts import canonical_json
from .provenance import EventDeliveryLedger

DISPOSITIONS: tuple[str, ...] = (
    "PRIMARY",
    "SECONDARY",
    "CONDITIONAL",
    "INVALID",
    "REJECTED",
    "DUPLICATE",
    "BALANCE",
    "EXECUTION",
    "QUARANTINE",
    "PENDING",
)

MESSAGE_TYPES = ("QUOTE", "BALANCE", "EXECUTION")
MARKET_CLASSES = ("TOMORROW", "TODAY", "PHYSICAL", "SWIM", "OTHER")
PAPER_KINDS = ("PAPER_NORMAL", "PAPER_ODD", "OTHER")


class IntakeAccountingError(ValueError):
    """The disposition totals do not reconcile with received deliveries."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


def validate_disposition_accounting(
    total_received: int, disposition_counts: Mapping[str, int]
) -> None:
    """Fail closed unless the ten dispositions partition every delivery."""

    if isinstance(total_received, bool) or not isinstance(total_received, int):
        raise TypeError("total_received must be an int")
    if total_received < 0:
        raise IntakeAccountingError("NEGATIVE_TOTAL", str(total_received))
    unknown = sorted(set(disposition_counts) - set(DISPOSITIONS))
    if unknown:
        raise IntakeAccountingError(
            "UNKNOWN_DISPOSITION", f"unknown keys {unknown}"
        )
    for name, value in disposition_counts.items():
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise IntakeAccountingError(
                "INVALID_DISPOSITION_COUNT", f"{name}={value}"
            )
    total = sum(int(disposition_counts.get(name, 0)) for name in DISPOSITIONS)
    if total != total_received:
        raise IntakeAccountingError(
            "DISPOSITION_SUM_MISMATCH",
            f"total_received={total_received} != sum(counts)={total}",
        )


def _require_int(value: Any, name: str, *, min_value: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int")
    if min_value is not None and value < min_value:
        raise ValueError(f"{name} must be >= {min_value}")
    return value


def _require_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _is_finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _json_safe(value: Any) -> Any:
    """Keep fingerprints canonical even for malformed non-finite payloads."""

    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else repr(value)
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return repr(value)


@dataclass(frozen=True)
class QuoteDelivery:
    """One physical transport delivery of an offer or control message."""

    source: str
    event_id: str
    revision_seq: int
    delivery_id: str
    occurred_epoch: int
    effective_known_epoch: int
    source_sequence: int = 0
    message_type: str = "QUOTE"
    side: str = ""
    price_toman: float | None = None
    quantity: float | None = None
    market_class: str = "TOMORROW"
    paper_kind: str = "PAPER_NORMAL"
    conditional: bool = False

    def __post_init__(self) -> None:
        _require_str(self.source, "source")
        _require_str(self.event_id, "event_id")
        _require_str(self.delivery_id, "delivery_id")
        _require_int(self.revision_seq, "revision_seq", min_value=1)
        _require_int(self.occurred_epoch, "occurred_epoch", min_value=0)
        _require_int(
            self.effective_known_epoch, "effective_known_epoch", min_value=0
        )
        _require_int(self.source_sequence, "source_sequence")
        if self.effective_known_epoch < self.occurred_epoch:
            raise ValueError("effective_known_epoch cannot precede occurred_epoch")
        if not isinstance(self.message_type, str) or not self.message_type:
            raise ValueError("message_type must be a non-empty string")
        if not isinstance(self.side, str):
            raise TypeError("side must be a string")
        if not isinstance(self.market_class, str) or not self.market_class:
            raise ValueError("market_class must be a non-empty string")
        if not isinstance(self.paper_kind, str) or not self.paper_kind:
            raise ValueError("paper_kind must be a non-empty string")
        if not isinstance(self.conditional, bool):
            raise TypeError("conditional must be a bool")

    @property
    def economic_key(self) -> tuple[str, str, int]:
        return (self.source, self.event_id, self.revision_seq)

    @property
    def delivery_key(self) -> tuple[str, str, int, str]:
        return (self.source, self.event_id, self.revision_seq, self.delivery_id)

    def payload(self) -> dict[str, Any]:
        # ``P0-04``: payload identity is strictly *economic*.  Transport timing
        # (``effective_known_epoch``/``source_sequence``) may differ between two
        # deliveries of the same revision without making them conflicting.
        return _json_safe(
            {
                "message_type": self.message_type,
                "side": self.side,
                "price_toman": self.price_toman,
                "quantity": self.quantity,
                "market_class": self.market_class,
                "paper_kind": self.paper_kind,
                "conditional": self.conditional,
                "occurred_epoch": self.occurred_epoch,
            }
        )


def _coerce_delivery(quote: "QuoteDelivery | Mapping[str, Any]") -> QuoteDelivery:
    if isinstance(quote, QuoteDelivery):
        return quote
    if not isinstance(quote, Mapping):
        raise TypeError("quote must be a QuoteDelivery or mapping")
    return QuoteDelivery(
        source=quote["source"],
        event_id=quote["event_id"],
        revision_seq=quote["revision_seq"],
        delivery_id=quote["delivery_id"],
        occurred_epoch=quote["occurred_epoch"],
        effective_known_epoch=quote["effective_known_epoch"],
        source_sequence=quote.get("source_sequence", 0),
        message_type=quote.get("message_type", "QUOTE"),
        side=quote.get("side", ""),
        price_toman=quote.get("price_toman", quote.get("price")),
        quantity=quote.get("quantity", quote.get("qty")),
        market_class=quote.get("market_class", "TOMORROW"),
        paper_kind=quote.get("paper_kind", "PAPER_NORMAL"),
        conditional=quote.get("conditional", False),
    )


@dataclass(frozen=True)
class RecordedDelivery:
    """An immutable audit row for one received transport delivery."""

    delivery: QuoteDelivery
    transport_disposition: str | None

    @property
    def is_primary_candidate(self) -> bool:
        return self.transport_disposition is None


@dataclass(frozen=True)
class IntakeOutcome:
    """Result of ingesting one delivery (temporal state is decided on replay)."""

    transport_disposition: str | None
    primary_candidate: bool
    duplicate: bool
    quarantined: bool


@dataclass(frozen=True)
class IntakeApplication:
    """One primary economic application with its causal cursors."""

    source: str
    event_id: str
    revision_seq: int
    delivery_id: str
    side: str
    price_toman: float
    quantity: float
    occurred_epoch: int
    effective_known_epoch: int
    source_sequence: int
    insertion_cursor: int
    checkpoint_cursor: int
    corroborated_physical_move: bool
    primary_move_bps: float | None

    @property
    def economic_key(self) -> tuple[str, str, int]:
        return (self.source, self.event_id, self.revision_seq)


@dataclass(frozen=True)
class IntakeSnapshot:
    """An immutable, cutoff-specific primary stream and disposition ledger."""

    cutoff_epoch: int
    total_received: int
    disposition_counts: Mapping[str, int]
    applications: tuple[IntakeApplication, ...]
    checkpoint_cursor: int
    insertion_cursor: int

    def __post_init__(self) -> None:
        validate_disposition_accounting(self.total_received, self.disposition_counts)
        object.__setattr__(
            self,
            "disposition_counts",
            MappingProxyType(
                {
                    name: int(self.disposition_counts.get(name, 0))
                    for name in DISPOSITIONS
                }
            ),
        )

    @property
    def offers(self) -> tuple[IntakeApplication, ...]:
        return self.applications



class OfferIntake:
    """Atomic ten-disposition quote intake with immutable cutoff replays."""

    def __init__(
        self,
        *,
        corroboration_threshold_bps: float = 25.0,
        corroboration_window_seconds: int = 300,
    ) -> None:
        if not _is_finite_number(corroboration_threshold_bps):
            raise TypeError("corroboration_threshold_bps must be finite numeric")
        if float(corroboration_threshold_bps) < 0.0:
            raise ValueError("corroboration_threshold_bps must be >= 0")
        _require_int(
            corroboration_window_seconds,
            "corroboration_window_seconds",
            min_value=0,
        )
        self.corroboration_threshold_bps = float(corroboration_threshold_bps)
        self.corroboration_window_seconds = corroboration_window_seconds
        self._ledger = EventDeliveryLedger()
        self._deliveries: list[RecordedDelivery] = []
        self._delivery_keys: set[tuple[str, str, int, str]] = set()
        self._quarantined_economic_keys: set[tuple[str, str, int]] = set()
        # ``P0-04``: earliest effective-known epoch at which an economic key was
        # quarantined (both conflicting deliveries must be known by that epoch).
        self._first_known_by_key: dict[tuple[str, str, int], int] = {}
        self._quarantine_effective_epoch: dict[tuple[str, str, int], int] = {}

    def _quarantined_as_of(
        self, economic_key: tuple[str, str, int], cutoff_epoch: int | None
    ) -> bool:
        epoch = self._quarantine_effective_epoch.get(economic_key)
        if epoch is None:
            return False
        return cutoff_epoch is None or epoch <= cutoff_epoch

    @property
    def total_received(self) -> int:
        return len(self._deliveries)

    def deliveries(self) -> tuple[RecordedDelivery, ...]:
        return tuple(self._deliveries)

    def ingest(self, quote: QuoteDelivery | Mapping[str, Any]) -> IntakeOutcome:
        quote = _coerce_delivery(quote)
        key = quote.delivery_key
        seen_before = key in self._delivery_keys
        outcome = self._ledger.ingest(
            {
                "source": quote.source,
                "event_id": quote.event_id,
                "revision_seq": quote.revision_seq,
                "delivery_id": quote.delivery_id,
                "payload": quote.payload(),
            }
        )
        self._delivery_keys.add(key)
        disposition: str | None
        quarantine = False
        duplicate = False
        if outcome.disposition in (
            "QUARANTINED_IGNORED",
            "CONFLICTING_PAYLOAD_QUARANTINE",
        ):
            disposition = "QUARANTINE"
            quarantine = True
            self._quarantined_economic_keys.add(outcome.economic_key)
            first_known = self._first_known_by_key.get(
                outcome.economic_key, quote.effective_known_epoch
            )
            conflict_known = max(first_known, quote.effective_known_epoch)
            previous = self._quarantine_effective_epoch.get(outcome.economic_key)
            if previous is None or conflict_known < previous:
                self._quarantine_effective_epoch[outcome.economic_key] = conflict_known
        elif seen_before or outcome.disposition in (
            "REDELIVERY_DEDUPED",
            "STALE_REVISION_REJECTED",
        ):
            disposition = "DUPLICATE"
            duplicate = True
        else:
            disposition = self._classify(quote)
            self._first_known_by_key.setdefault(
                outcome.economic_key, quote.effective_known_epoch
            )
        self._deliveries.append(
            RecordedDelivery(delivery=quote, transport_disposition=disposition)
        )
        return IntakeOutcome(
            transport_disposition=disposition,
            primary_candidate=disposition is None,
            duplicate=duplicate,
            quarantined=quarantine,
        )

    def _classify(self, quote: QuoteDelivery) -> str | None:
        if quote.message_type not in MESSAGE_TYPES:
            return "REJECTED"
        if quote.message_type == "BALANCE":
            return "BALANCE"
        if quote.message_type == "EXECUTION":
            return "EXECUTION"
        if quote.side not in ("BUY", "SELL"):
            return "REJECTED"
        if not _is_finite_number(quote.price_toman) or float(
            quote.price_toman
        ) <= 0.0:
            return "INVALID"
        if not _is_finite_number(quote.quantity) or float(quote.quantity) <= 0.0:
            return "INVALID"
        if quote.conditional:
            return "CONDITIONAL"
        if (
            quote.market_class != "TOMORROW"
            or quote.paper_kind != "PAPER_NORMAL"
        ):
            return "SECONDARY"
        return None


    def reconcile_counts(
        self, as_of_cutoff_epoch: int | None = None
    ) -> Mapping[str, int]:
        """Count every received delivery exactly once, including PENDING."""

        if as_of_cutoff_epoch is not None:
            _require_int(as_of_cutoff_epoch, "as_of_cutoff_epoch", min_value=0)
        counts = {name: 0 for name in DISPOSITIONS}
        for record in self._deliveries:
            if (
                as_of_cutoff_epoch is not None
                and record.delivery.effective_known_epoch > as_of_cutoff_epoch
            ):
                counts["PENDING"] += 1
                continue
            disposition = record.transport_disposition
            if disposition is None:
                if self._quarantined_as_of(
                    record.delivery.economic_key, as_of_cutoff_epoch
                ):
                    counts["QUARANTINE"] += 1
                else:
                    counts["PRIMARY"] += 1
            else:
                counts[disposition] += 1
        validate_disposition_accounting(self.total_received, counts)
        return MappingProxyType(counts)

    def _physical_moves(
        self,
        records: Sequence[RecordedDelivery],
        cutoff_epoch: int | None = None,
    ) -> tuple[tuple[int, float], ...]:
        latest_secondary: dict[tuple[str, str], RecordedDelivery] = {}
        for record in records:
            if (
                record.transport_disposition != "SECONDARY"
                or self._quarantined_as_of(
                    record.delivery.economic_key, cutoff_epoch
                )
            ):
                continue
            quote = record.delivery
            if quote.message_type != "QUOTE" or quote.market_class != "PHYSICAL":
                continue
            if not _is_finite_number(quote.price_toman) or float(
                quote.price_toman
            ) <= 0.0:
                continue
            key = (quote.source, quote.event_id)
            current = latest_secondary.get(key)
            if current is None or quote.revision_seq > current.delivery.revision_seq:
                latest_secondary[key] = record
        last_price: dict[str, float] = {}
        moves: list[tuple[int, float]] = []
        for record in sorted(
            latest_secondary.values(),
            key=lambda item: (
                item.delivery.occurred_epoch,
                item.delivery.effective_known_epoch,
                item.delivery.source_sequence,
                item.delivery.event_id,
            ),
        ):
            quote = record.delivery
            price = float(quote.price_toman)
            previous = last_price.get(quote.side)
            if previous is not None and previous != price:
                moves.append(
                    (quote.occurred_epoch, (price - previous) / previous * 10000.0)
                )
            last_price[quote.side] = price
        return tuple(moves)

    def as_of(self, cutoff_epoch: int) -> IntakeSnapshot:
        """Deterministic known-set replay; prior snapshots never mutate."""

        _require_int(cutoff_epoch, "cutoff_epoch", min_value=0)
        counts = self.reconcile_counts(cutoff_epoch)
        known = tuple(
            record
            for record in self._deliveries
            if record.delivery.effective_known_epoch <= cutoff_epoch
        )
        # ``P0-04``: duplicates and *as-of-known* quarantines never participate;
        # revision supersession is decided across ALL remaining revisions before
        # only the latest ``PRIMARY`` revision is retained.
        eligible = tuple(
            record
            for record in known
            if record.transport_disposition != "DUPLICATE"
            and not self._quarantined_as_of(
                record.delivery.economic_key, cutoff_epoch
            )
        )
        latest: dict[tuple[str, str], RecordedDelivery] = {}
        for record in eligible:
            key = (record.delivery.source, record.delivery.event_id)
            current = latest.get(key)
            if (
                current is None
                or record.delivery.revision_seq
                > current.delivery.revision_seq
            ):
                latest[key] = record
        ordered = sorted(
            (
                record
                for record in latest.values()
                if record.transport_disposition is None
            ),
            key=lambda item: (
                item.delivery.occurred_epoch,
                item.delivery.effective_known_epoch,
                item.delivery.source_sequence,
                item.delivery.event_id,
            ),
        )
        physical_moves = self._physical_moves(known, cutoff_epoch)
        last_primary_price: dict[str, float] = {}
        applications: list[IntakeApplication] = []
        for cursor, record in enumerate(ordered, start=1):
            quote = record.delivery
            price = float(quote.price_toman)
            previous = last_primary_price.get(quote.side)
            move_bps: float | None = None
            if previous is not None and previous != 0.0:
                move_bps = (price - previous) / previous * 10000.0
            corroborated = False
            if (
                move_bps is not None
                and abs(move_bps) >= self.corroboration_threshold_bps
            ):
                direction = 1 if move_bps > 0.0 else -1
                corroborated = any(
                    (1 if physical_move > 0.0 else -1) == direction
                    and abs(physical_epoch - quote.occurred_epoch)
                    <= self.corroboration_window_seconds
                    and abs(physical_move) >= self.corroboration_threshold_bps
                    for physical_epoch, physical_move in physical_moves
                )
            last_primary_price[quote.side] = price
            applications.append(
                IntakeApplication(
                    source=quote.source,
                    event_id=quote.event_id,
                    revision_seq=quote.revision_seq,
                    delivery_id=quote.delivery_id,
                    side=quote.side,
                    price_toman=price,
                    quantity=float(quote.quantity),
                    occurred_epoch=quote.occurred_epoch,
                    effective_known_epoch=quote.effective_known_epoch,
                    source_sequence=quote.source_sequence,
                    insertion_cursor=cursor,
                    checkpoint_cursor=len(known),
                    corroborated_physical_move=corroborated,
                    primary_move_bps=move_bps,
                )
            )
        return IntakeSnapshot(
            cutoff_epoch=cutoff_epoch,
            total_received=self.total_received,
            disposition_counts=counts,
            applications=tuple(applications),
            checkpoint_cursor=len(known),
            insertion_cursor=len(applications),
        )

