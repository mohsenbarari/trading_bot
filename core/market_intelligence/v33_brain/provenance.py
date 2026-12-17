"""Knowledge-time provenance, delivery deduplication and revision replay.

Stage 0 separates *scheduled* event metadata from *actual* published values:

* ``schedule_known_epoch`` says when the schedule was learned;
* ``scheduled_event_epoch`` says when the event occurs;
* ``actual_published_epoch`` says when the actual value became knowable.

An ``as_of(cutoff)`` projection never exposes an actual value either before it
was published or before the scheduled event itself has occurred.

Delivery uniqueness is ``(source, event_id, revision_seq, delivery_id)`` while
economic application is keyed by ``(source, event_id, revision_seq)``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from hashlib import sha256
from types import MappingProxyType
from typing import Any

from .contracts import canonical_json


def payload_fingerprint(payload: Any) -> str:
    return sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _require_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _require_int(value: Any, name: str, *, min_value: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int")
    if min_value is not None and value < min_value:
        raise ValueError(f"{name} must be >= {min_value}")
    return value


@dataclass(frozen=True)
class ScheduledEventRecord:
    """An announced event with its schedule and actual publication times."""

    source: str
    event_id: str
    schedule_known_epoch: int
    scheduled_event_epoch: int
    actual_value: Any = None
    actual_published_epoch: int | None = None
    revision_seq: int = 0

    def __post_init__(self) -> None:
        _require_str(self.source, "source")
        _require_str(self.event_id, "event_id")
        _require_int(self.schedule_known_epoch, "schedule_known_epoch", min_value=0)
        _require_int(self.scheduled_event_epoch, "scheduled_event_epoch", min_value=0)
        if self.schedule_known_epoch > self.scheduled_event_epoch:
            raise ValueError(
                "schedule_known_epoch must be <= scheduled_event_epoch"
            )
        _require_int(self.revision_seq, "revision_seq", min_value=0)
        if self.actual_value is None and self.actual_published_epoch is not None:
            raise ValueError(
                "actual_published_epoch requires a non-None actual_value"
            )
        if self.actual_value is not None:
            _require_int(
                self.actual_published_epoch,
                "actual_published_epoch",
                min_value=self.scheduled_event_epoch,
            )

    def as_of(self, cutoff_epoch: int) -> "EventProjection":
        _require_int(cutoff_epoch, "cutoff_epoch", min_value=0)
        schedule_known = self.schedule_known_epoch <= cutoff_epoch
        scheduled_event_epoch = (
            self.scheduled_event_epoch if schedule_known else None
        )
        actual_visible = bool(
            schedule_known
            and self.actual_value is not None
            and self.actual_published_epoch is not None
            and self.actual_published_epoch <= cutoff_epoch
            and self.scheduled_event_epoch <= cutoff_epoch
        )
        return EventProjection(
            source=self.source,
            event_id=self.event_id,
            revision_seq=self.revision_seq,
            cutoff_epoch=cutoff_epoch,
            schedule_known=schedule_known,
            scheduled_event_epoch=scheduled_event_epoch,
            actual_value=self.actual_value if actual_visible else None,
            actual_published_epoch=(
                self.actual_published_epoch if actual_visible else None
            ),
            actual_known=actual_visible,
        )


@dataclass(frozen=True)
class EventProjection:
    """The only event view available at a specific knowledge cutoff."""

    source: str
    event_id: str
    revision_seq: int
    cutoff_epoch: int
    schedule_known: bool
    scheduled_event_epoch: int | None
    actual_value: Any
    actual_published_epoch: int | None
    actual_known: bool


@dataclass(frozen=True)
class DeliveredEvent:
    """One physical transport delivery of an economic event revision."""

    source: str
    event_id: str
    revision_seq: int
    delivery_id: str
    payload: Mapping[str, Any]

    def __post_init__(self) -> None:
        _require_str(self.source, "source")
        _require_str(self.event_id, "event_id")
        _require_str(self.delivery_id, "delivery_id")
        _require_int(self.revision_seq, "revision_seq", min_value=1)
        if not isinstance(self.payload, Mapping):
            raise TypeError("payload must be a mapping")
        object.__setattr__(self, "payload", MappingProxyType(dict(self.payload)))

    @property
    def economic_key(self) -> tuple[str, str, int]:
        return (self.source, self.event_id, self.revision_seq)

    @property
    def delivery_key(self) -> tuple[str, str, int, str]:
        return (self.source, self.event_id, self.revision_seq, self.delivery_id)


@dataclass(frozen=True)
class DeliveryOutcome:
    """Disposition of one transport delivery."""

    disposition: str
    economic_key: tuple[str, str, int]
    applied: bool
    insertion_cursor: int
    duplicate_of_delivery: str | None
    quarantined: bool
    delivery_id: str
    revision_seq: int


@dataclass(frozen=True)
class QuarantineRecord:
    economic_key: tuple[str, str, int]
    existing_fingerprint: str
    incoming_fingerprint: str
    delivery_id: str
    reason: str


@dataclass(frozen=True)
class DeliveryRecord:
    source: str
    event_id: str
    revision_seq: int
    delivery_id: str
    payload_fingerprint: str
    disposition: str

    @property
    def delivery_key(self) -> tuple[str, str, int, str]:
        return (self.source, self.event_id, self.revision_seq, self.delivery_id)
def _coerce_event(event: DeliveredEvent | Mapping[str, Any]) -> DeliveredEvent:
    if isinstance(event, DeliveredEvent):
        return event
    if not isinstance(event, Mapping):
        raise TypeError("event must be a DeliveredEvent or mapping")
    return DeliveredEvent(
        source=event["source"],
        event_id=event["event_id"],
        revision_seq=event["revision_seq"],
        delivery_id=event["delivery_id"],
        payload=event["payload"],
    )


class EventDeliveryLedger:
    """Append-only transport log with economic deduplication and replay."""

    def __init__(self) -> None:
        self._deliveries: list[DeliveryRecord] = []
        self._applied: dict[tuple[str, str, int], Mapping[str, Any]] = {}
        self._fingerprints: dict[tuple[str, str, int], str] = {}
        self._first_delivery: dict[tuple[str, str, int], str] = {}
        self._quarantine: dict[tuple[str, str, int], QuarantineRecord] = {}
        self._latest_revision: dict[tuple[str, str], int] = {}
        self._insertion_cursor = 0

    @property
    def total_deliveries(self) -> int:
        return len(self._deliveries)

    @property
    def applied_economic_count(self) -> int:
        return len(self._applied)

    @property
    def insertion_cursor(self) -> int:
        return self._insertion_cursor

    def deliveries(self) -> tuple[DeliveryRecord, ...]:
        return tuple(self._deliveries)

    def quarantine(self) -> Mapping[tuple[str, str, int], QuarantineRecord]:
        return MappingProxyType(dict(self._quarantine))

    def latest_revision(self) -> Mapping[tuple[str, str], int]:
        return MappingProxyType(dict(self._latest_revision))

    def state_snapshot(self) -> Mapping[tuple[str, str, int], Mapping[str, Any]]:
        """Immutable copy of the *present* known economic state.

        Previously returned snapshots are independent copies and never change
        when later revisions are applied.
        """

        return MappingProxyType(
            {
                key: MappingProxyType(dict(payload))
                for key, payload in sorted(self._applied.items())
            }
        )


    def ingest(self, event: DeliveredEvent | Mapping[str, Any]) -> DeliveryOutcome:
        delivered = _coerce_event(event)
        key = delivered.economic_key
        fingerprint = payload_fingerprint(dict(delivered.payload))

        disposition: str
        applied = False
        duplicate_of: str | None = None
        quarantined = False

        if key in self._quarantine:
            disposition = "QUARANTINED_IGNORED"
            quarantined = True
        elif key in self._fingerprints:
            if fingerprint == self._fingerprints[key]:
                disposition = "REDELIVERY_DEDUPED"
                duplicate_of = self._first_delivery.get(key)
            else:
                quarantined = True
                disposition = "CONFLICTING_PAYLOAD_QUARANTINE"
                duplicate_of = self._first_delivery.get(key)
                self._quarantine[key] = QuarantineRecord(
                    economic_key=key,
                    existing_fingerprint=self._fingerprints[key],
                    incoming_fingerprint=fingerprint,
                    delivery_id=delivered.delivery_id,
                    reason="CONFLICTING_PAYLOAD",
                )
                self._applied.pop(key, None)
                self._fingerprints.pop(key, None)
                self._first_delivery.pop(key, None)
        else:
            event_key = (delivered.source, delivered.event_id)
            latest = self._latest_revision.get(event_key, 0)
            if delivered.revision_seq < latest:
                disposition = "STALE_REVISION_REJECTED"
            else:
                # Replacing a prior revision updates only the present snapshot.
                for other in list(self._fingerprints):
                    if (
                        other[0] == delivered.source
                        and other[1] == delivered.event_id
                        and other[2] < delivered.revision_seq
                    ):
                        self._applied.pop(other, None)
                        self._fingerprints.pop(other, None)
                        self._first_delivery.pop(other, None)
                self._applied[key] = MappingProxyType(dict(delivered.payload))
                self._fingerprints[key] = fingerprint
                self._first_delivery[key] = delivered.delivery_id
                self._latest_revision[event_key] = delivered.revision_seq
                self._insertion_cursor += 1
                disposition = "REVISION_APPLIED"
                applied = True

        self._deliveries.append(
            DeliveryRecord(
                source=delivered.source,
                event_id=delivered.event_id,
                revision_seq=delivered.revision_seq,
                delivery_id=delivered.delivery_id,
                payload_fingerprint=fingerprint,
                disposition=disposition,
            )
        )
        return DeliveryOutcome(
            disposition=disposition,
            economic_key=key,
            applied=applied,
            insertion_cursor=self._insertion_cursor,
            duplicate_of_delivery=duplicate_of,
            quarantined=quarantined,
            delivery_id=delivered.delivery_id,
            revision_seq=delivered.revision_seq,
        )

