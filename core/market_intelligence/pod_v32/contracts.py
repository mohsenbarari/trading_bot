"""Immutable Stage 0 contracts for the V3.2 POD candidate namespace.

Nothing in this module reads environment variables, touches a store, calls a
provider or imports an incumbent module.  Every object is frozen; mappings are
exposed through ``MappingProxyType`` so historical manifests cannot be mutated
after creation.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from hashlib import sha256
import json
import math
from types import MappingProxyType
from typing import Any

# Exactly ``XAUUSD * HERAT_PAPER_TOMORROW * (4.6083 * 0.705 / 31.1034768)``.
PARITY_FACTOR = 4.6083 * 0.705 / 31.1034768

OUTPUT_KINDS = (
    "FACT",
    "CONTEXT",
    "FULL_DISTRIBUTION",
    "RESIDUAL_SHIFT",
    "SCALE",
    "SLOPE",
    "WATCHDOG",
)
COMPONENT_TARGETS = ("xau_ret", "herat_ret", "bubble_delta")
TOTAL_TARGET = "abshodeh_total"
ALLOWED_TARGETS = COMPONENT_TARGETS + (TOTAL_TARGET,)
# Only derived outputs (and matched controls carried by the same derived kind)
# may assert a total Abshodeh prediction.
DERIVED_OUTPUT_KINDS = ("FULL_DISTRIBUTION",)
CAPABILITY_NAMES = (
    "center",
    "scale",
    "conditional_slope",
    "decision_policy",
    "committee_exposure",
)
# Capabilities that can move a numeric distribution.  Policy-only messages
# (``WATCHDOG`` / ``CONTEXT``) must never carry any of them.
NUMERIC_CAPABILITIES = frozenset(
    {"center", "scale", "conditional_slope", "committee_exposure"}
)
POLICY_ONLY_OUTPUT_KINDS = frozenset({"WATCHDOG", "CONTEXT"})
HORIZONS_MINUTES = (30, 60, 240)
QUANTILE_KEYS = ("P10", "P25", "P50", "P75", "P90")
VALID_VALIDITY = "VALID"


class ContractViolation(ValueError):
    """A typed, fail-closed contract rejection with a stable machine code."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


def _require_int(value: Any, name: str, *, min_value: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int, got {type(value).__name__}")
    if min_value is not None and value < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {value}")
    return value


def _require_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _require_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise TypeError(f"{name} must be a bool")
    return value


def _require_finite(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite")
    return number


def _freeze_str_tuple(values: Any, name: str) -> tuple[str, ...]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Iterable):
        raise TypeError(f"{name} must be an iterable of strings")
    frozen = tuple(values)
    for item in frozen:
        if not isinstance(item, str) or not item:
            raise ValueError(f"{name} entries must be non-empty strings")
    return frozen


def _deep_freeze(value: Any) -> Any:
    """Recursively freeze mappings and sequences into immutable containers.

    ``P2-04``: a consumption ``effect_summary`` must never retain a mutable
    inner ``list``/``dict``/``set`` that a downstream consumer could rewrite.
    """

    if isinstance(value, Mapping):
        return MappingProxyType(
            {_deep_freeze(key): _deep_freeze(item) for key, item in value.items()}
        )
    if isinstance(value, (list, tuple)):
        return tuple(_deep_freeze(item) for item in value)
    if isinstance(value, (set, frozenset)):
        items = [_deep_freeze(item) for item in value]
        try:
            return tuple(sorted(items))
        except TypeError:
            return tuple(items)
    return value


def _json_default(value: Any) -> Any:
    if isinstance(value, (frozenset, set)):
        return sorted(value)
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, tuple):
        return list(value)
    raise TypeError(f"value of type {type(value).__name__} is not JSON serializable")


def canonical_json(payload: Any) -> str:
    """Canonical JSON used for stable SHA-256 identity and parity fixtures."""

    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
        default=_json_default,
    )


def canonical_input_hash(
    source_inputs: Mapping[str, Any] | None = None,
    source_revisions: Mapping[str, str] | None = None,
) -> str:
    """SHA-256 over the frozen source inputs and their revision map."""

    payload = {
        "source_inputs": dict(source_inputs or {}),
        "source_revisions": dict(source_revisions or {}),
    }
    return sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def compute_official_parity_toman(
    xauusd: float, herat_paper_tomorrow_toman: float
) -> float:
    """Official parity with no ``abs``, rounding or unit reinterpretation."""

    for name, value in (
        ("xauusd", xauusd),
        ("herat_paper_tomorrow_toman", herat_paper_tomorrow_toman),
    ):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{name} must be a finite positive number")
        if not math.isfinite(float(value)) or float(value) <= 0.0:
            raise ValueError(f"{name} must be a finite positive number")
    return float(xauusd) * float(herat_paper_tomorrow_toman) * PARITY_FACTOR


def validate_quantiles(
    quantiles_bps: Mapping[str, float] | None,
) -> Mapping[str, float] | None:
    """Validate finiteness and ``P10 <= P25 <= P50 <= P75 <= P90`` ordering."""

    if quantiles_bps is None:
        return None
    if not isinstance(quantiles_bps, Mapping):
        raise TypeError("quantiles_bps must be a mapping")
    if set(quantiles_bps) != set(QUANTILE_KEYS):
        raise ContractViolation(
            "QUANTILE_KEYS", f"expected {QUANTILE_KEYS}, got {sorted(quantiles_bps)}"
        )
    values: dict[str, float] = {}
    for key in QUANTILE_KEYS:
        raw = quantiles_bps[key]
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise ContractViolation("NONFINITE_QUANTILES", f"{key} is not numeric")
        value = float(raw)
        if not math.isfinite(value):
            raise ContractViolation("NONFINITE_QUANTILES", f"{key} is not finite")
        values[key] = value
    for lower, upper in zip(QUANTILE_KEYS, QUANTILE_KEYS[1:]):
        if values[lower] > values[upper]:
            raise ContractViolation(
                "QUANTILE_ORDER", f"{lower}={values[lower]} > {upper}={values[upper]}"
            )
    return MappingProxyType(values)


@dataclass(frozen=True)
class CycleSnapshot:
    """One immutable observation snapshot (``cycle_id``)."""

    cycle_id: str
    input_hash: str
    source_revisions: Mapping[str, str]
    clock_basis: str
    calendar_version: str
    information_cutoff_epoch: int

    def __post_init__(self) -> None:
        _require_str(self.cycle_id, "cycle_id")
        if not isinstance(self.input_hash, str):
            raise ValueError("input_hash must be a 64-character SHA-256 hex digest")
        digest = self.input_hash.lower()
        if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
            raise ValueError("input_hash must be a 64-character SHA-256 hex digest")
        _require_str(self.clock_basis, "clock_basis")
        _require_str(self.calendar_version, "calendar_version")
        _require_int(
            self.information_cutoff_epoch, "information_cutoff_epoch", min_value=0
        )
        revisions = dict(self.source_revisions)
        for source, revision in revisions.items():
            _require_str(source, "source_revisions key")
            _require_str(revision, f"source_revisions[{source}]")
        object.__setattr__(
            self, "source_revisions", MappingProxyType(dict(sorted(revisions.items())))
        )

    @classmethod
    def build(
        cls,
        cycle_id: str,
        source_revisions: Mapping[str, str],
        *,
        clock_basis: str,
        calendar_version: str,
        information_cutoff_epoch: int,
        source_inputs: Mapping[str, Any] | None = None,
    ) -> "CycleSnapshot":
        return cls(
            cycle_id=cycle_id,
            input_hash=canonical_input_hash(source_inputs, source_revisions),
            source_revisions=source_revisions,
            clock_basis=clock_basis,
            calendar_version=calendar_version,
            information_cutoff_epoch=information_cutoff_epoch,
        )


@dataclass(frozen=True)
class DecisionSpec:
    """One horizon of one cycle (``decision_id``)."""

    decision_id: str
    cycle_id: str
    horizon_minutes: int
    origin_close_epoch: int
    target_close_epoch: int
    decision_deadline_epoch: int

    def __post_init__(self) -> None:
        _require_str(self.decision_id, "decision_id")
        _require_str(self.cycle_id, "cycle_id")
        _require_int(self.horizon_minutes, "horizon_minutes")
        if self.horizon_minutes not in HORIZONS_MINUTES:
            raise ValueError(
                f"horizon_minutes must be one of {HORIZONS_MINUTES}, "
                f"got {self.horizon_minutes}"
            )
        _require_int(self.origin_close_epoch, "origin_close_epoch", min_value=0)
        _require_int(self.target_close_epoch, "target_close_epoch", min_value=0)
        _require_int(
            self.decision_deadline_epoch, "decision_deadline_epoch", min_value=0
        )
        expected_target = self.origin_close_epoch + 60 * self.horizon_minutes
        if self.target_close_epoch != expected_target:
            raise ValueError(
                "target_close_epoch must equal "
                f"origin_close_epoch + 60 * horizon_minutes ({expected_target}), "
                f"got {self.target_close_epoch}"
            )
        if not (
            self.origin_close_epoch
            <= self.decision_deadline_epoch
            < self.target_close_epoch
        ):
            raise ValueError(
                "require origin_close_epoch <= decision_deadline_epoch "
                "< target_close_epoch"
            )

    def validate_against_cycle(self, cycle: CycleSnapshot) -> "DecisionSpec":
        if not isinstance(cycle, CycleSnapshot):
            raise TypeError("cycle must be a CycleSnapshot")
        if self.cycle_id != cycle.cycle_id:
            raise ContractViolation(
                "WRONG_CYCLE_REPLAY",
                f"decision cycle {self.cycle_id!r} != cycle {cycle.cycle_id!r}",
            )
        if not (
            cycle.information_cutoff_epoch
            <= self.origin_close_epoch
            <= self.decision_deadline_epoch
            < self.target_close_epoch
        ):
            raise ContractViolation(
                "TEMPORAL_CHAIN",
                "require information_cutoff_epoch <= origin_close_epoch <= "
                "decision_deadline_epoch < target_close_epoch",
            )
        return self


@dataclass(frozen=True)
class AuthorityKey:
    """Ten-field Rev 3 authority key used for *policy lookup only*.

    Two identical authority keys never authorize a cross-cycle replay: the
    ``cycle_id``/``decision_id`` identity check in
    :func:`validate_message_for_decision` rejects that separately.
    """

    source: str
    variant: str
    model_version: str
    feature_version: str
    output_kind: str
    target: str
    horizon: str
    three_venue_state: str
    availability_mask: str
    policy_version: str

    def __post_init__(self) -> None:
        for name in (
            "source",
            "variant",
            "model_version",
            "feature_version",
            "output_kind",
            "target",
            "horizon",
            "three_venue_state",
            "availability_mask",
            "policy_version",
        ):
            _require_str(getattr(self, name), name)

    def as_tuple(self) -> tuple[str, ...]:
        return (
            self.source,
            self.variant,
            self.model_version,
            self.feature_version,
            self.output_kind,
            self.target,
            self.horizon,
            self.three_venue_state,
            self.availability_mask,
            self.policy_version,
        )


@dataclass(frozen=True)
class CapabilityGrant:
    """Requested vs effective permissions recorded at validation time."""

    requested_permissions: frozenset[str]
    effective_permissions: frozenset[str]
    legacy_allowlist_version: str | None = None

    def __post_init__(self) -> None:
        requested = frozenset(self.requested_permissions)
        effective = frozenset(self.effective_permissions)
        known = frozenset(CAPABILITY_NAMES)
        for name in requested:
            if not isinstance(name, str) or not name:
                raise ValueError(
                    "requested_permissions entries must be non-empty strings"
                )
        # Unknown, unrequested or unsupported permissions can never carry authority.
        if not effective <= requested or not effective <= known:
            effective = frozenset()
        object.__setattr__(self, "requested_permissions", requested)
        object.__setattr__(self, "effective_permissions", effective)
        if self.legacy_allowlist_version is not None:
            _require_str(self.legacy_allowlist_version, "legacy_allowlist_version")

    def has(self, permission: str) -> bool:
        return permission in self.effective_permissions


def resolve_capability_grant(
    requested_permissions: Iterable[str],
    *,
    declared_capabilities: Iterable[str],
    payload_known: bool = True,
    payload_supported: bool = True,
    payload_expired: bool = False,
    payload_premature: bool = False,
    policy_stale: bool = False,
    legacy_allowlist_version: str | None = None,
    legacy_allowlist: Mapping[str, Iterable[str]] | None = None,
    legacy_allowlist_current: bool = True,
    adapter_id: str | None = None,
) -> CapabilityGrant:
    """Resolve a grant; any unknown/stale/premature/expired input has zero authority."""

    requested = frozenset(requested_permissions)
    effective = requested & frozenset(declared_capabilities) & frozenset(CAPABILITY_NAMES)
    if (
        not payload_known
        or not payload_supported
        or payload_expired
        or payload_premature
        or policy_stale
    ):
        effective = frozenset()
    if adapter_id is not None:
        allowlist = legacy_allowlist or {}
        if (
            legacy_allowlist_version is None
            or not legacy_allowlist_current
            or adapter_id not in allowlist
        ):
            effective = frozenset()
        else:
            effective = (
                effective
                & frozenset(allowlist[adapter_id])
                & frozenset(CAPABILITY_NAMES)
            )
    return CapabilityGrant(
        requested_permissions=requested,
        effective_permissions=effective,
        legacy_allowlist_version=legacy_allowlist_version,
    )


@dataclass(frozen=True)
class PodMessage:
    """A typed, self-describing message handed between POD nodes."""

    artifact_id: str
    cycle_id: str
    decision_id: str
    authority_key: AuthorityKey
    emitted_epoch: int
    first_readable_epoch: int
    expiry_epoch: int
    model_available: bool
    units: str
    validity: str
    support: int
    output_kind: str
    target: str
    predicts_abshodeh_return: bool
    capabilities: CapabilityGrant
    quantiles_bps: Mapping[str, float] | None = None
    parent_ids: tuple[str, ...] = ()
    evidence_ids: tuple[str, ...] = ()
    common_cause_ids: tuple[str, ...] = ()
    delta_bps: float | None = None

    def __post_init__(self) -> None:
        _require_str(self.artifact_id, "artifact_id")
        _require_str(self.cycle_id, "cycle_id")
        _require_str(self.decision_id, "decision_id")
        if not isinstance(self.authority_key, AuthorityKey):
            raise TypeError("authority_key must be an AuthorityKey")
        _require_int(self.emitted_epoch, "emitted_epoch", min_value=0)
        _require_int(self.first_readable_epoch, "first_readable_epoch", min_value=0)
        _require_int(self.expiry_epoch, "expiry_epoch", min_value=0)
        if not self.emitted_epoch <= self.first_readable_epoch <= self.expiry_epoch:
            raise ContractViolation(
                "TEMPORAL_CHAIN",
                "require emitted_epoch <= first_readable_epoch <= expiry_epoch",
            )
        _require_bool(self.model_available, "model_available")
        _require_str(self.units, "units")
        _require_str(self.validity, "validity")
        _require_int(self.support, "support", min_value=0)
        if self.output_kind not in OUTPUT_KINDS:
            raise ContractViolation(
                "UNKNOWN_OUTPUT_KIND",
                f"{self.output_kind!r} not in {OUTPUT_KINDS}",
            )
        if self.target not in ALLOWED_TARGETS:
            raise ContractViolation(
                "UNKNOWN_TARGET", f"{self.target!r} not in {ALLOWED_TARGETS}"
            )
        if self.authority_key.output_kind != self.output_kind:
            raise ContractViolation(
                "AUTHORITY_KIND_MISMATCH",
                f"authority kind {self.authority_key.output_kind!r} != "
                f"output_kind {self.output_kind!r}",
            )
        if self.authority_key.target != self.target:
            raise ContractViolation(
                "AUTHORITY_TARGET_MISMATCH",
                f"authority target {self.authority_key.target!r} != "
                f"target {self.target!r}",
            )
        if self.delta_bps is not None:
            object.__setattr__(
                self, "delta_bps", _require_finite(self.delta_bps, "delta_bps")
            )
        _require_bool(self.predicts_abshodeh_return, "predicts_abshodeh_return")
        if self.target in COMPONENT_TARGETS and self.predicts_abshodeh_return:
            raise ContractViolation(
                "TARGET_ASSERTION",
                f"factor target {self.target!r} cannot predict abshodeh_total",
            )
        if self.predicts_abshodeh_return:
            if self.target != TOTAL_TARGET:
                raise ContractViolation(
                    "TARGET_ASSERTION",
                    f"predicts_abshodeh_return requires target {TOTAL_TARGET!r}",
                )
            if self.output_kind not in DERIVED_OUTPUT_KINDS:
                raise ContractViolation(
                    "TARGET_ASSERTION",
                    "total predictions are confined to derived outputs "
                    f"{DERIVED_OUTPUT_KINDS}",
                )
        if not isinstance(self.capabilities, CapabilityGrant):
            raise TypeError("capabilities must be a CapabilityGrant")
        object.__setattr__(
            self, "parent_ids", _freeze_str_tuple(self.parent_ids, "parent_ids")
        )
        object.__setattr__(
            self, "evidence_ids", _freeze_str_tuple(self.evidence_ids, "evidence_ids")
        )
        # An empty tuple is explicitly valid: no common cause is a real answer.
        object.__setattr__(
            self,
            "common_cause_ids",
            _freeze_str_tuple(self.common_cause_ids, "common_cause_ids"),
        )
        if self.artifact_id in self.parent_ids:
            raise ContractViolation(
                "SELF_PARENT_FORBIDDEN",
                f"{self.artifact_id!r} cannot be its own parent",
            )
        effective = frozenset(self.capabilities.effective_permissions)
        if self.output_kind in POLICY_ONLY_OUTPUT_KINDS and (
            effective & NUMERIC_CAPABILITIES
        ):
            raise ContractViolation(
                "NON_NUMERIC_MESSAGE_CAPABILITY",
                f"{self.output_kind} must not carry numeric authority "
                f"{sorted(effective & NUMERIC_CAPABILITIES)}",
            )
        if self.output_kind in POLICY_ONLY_OUTPUT_KINDS and (
            self.quantiles_bps is not None or self.delta_bps is not None
        ):
            raise ContractViolation(
                "NON_NUMERIC_MESSAGE_PAYLOAD",
                f"{self.output_kind} must not carry numeric quantiles or delta_bps",
            )
        object.__setattr__(
            self, "quantiles_bps", validate_quantiles(self.quantiles_bps)
        )


@dataclass(frozen=True)
class DecisionManifest:
    """Frozen upstream manifest holding the cycle and its horizon decisions."""

    cycle: CycleSnapshot
    decisions: Mapping[int, DecisionSpec]
    raw_latest_first_readable_epoch: int
    allowed_legacy_adapters: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.cycle, CycleSnapshot):
            raise TypeError("cycle must be a CycleSnapshot")
        _require_int(
            self.raw_latest_first_readable_epoch,
            "raw_latest_first_readable_epoch",
            min_value=0,
        )
        if self.raw_latest_first_readable_epoch > self.cycle.information_cutoff_epoch:
            raise ContractViolation(
                "FUTURE_RAW_LEAK",
                "raw_latest_first_readable_epoch must be <= "
                "cycle.information_cutoff_epoch",
            )
        frozen: dict[int, DecisionSpec] = {}
        seen_decision_ids: set[str] = set()
        for horizon, decision in dict(self.decisions).items():
            if isinstance(horizon, bool) or not isinstance(horizon, int):
                raise ValueError("decision horizons must be integers")
            if horizon not in HORIZONS_MINUTES:
                raise ValueError(
                    f"decision horizon {horizon} not in {HORIZONS_MINUTES}"
                )
            if not isinstance(decision, DecisionSpec):
                raise TypeError("decisions must map to DecisionSpec instances")
            if decision.horizon_minutes != horizon:
                raise ContractViolation(
                    "DECISION_HORIZON_MISMATCH",
                    f"key {horizon} != spec horizon {decision.horizon_minutes}",
                )
            if decision.decision_id in seen_decision_ids:
                raise ContractViolation(
                    "DUPLICATE_DECISION_ID",
                    f"decision_id {decision.decision_id!r} reused across horizons",
                )
            seen_decision_ids.add(decision.decision_id)
            decision.validate_against_cycle(self.cycle)
            frozen[horizon] = decision
        if not frozen:
            raise ValueError("decision manifest must contain at least one horizon")
        object.__setattr__(
            self,
            "decisions",
            MappingProxyType(dict(sorted(frozen.items()))),
        )
        adapters = dict(self.allowed_legacy_adapters)
        for name, version in adapters.items():
            _require_str(name, "allowed_legacy_adapters key")
            _require_str(version, f"allowed_legacy_adapters[{name}]")
        object.__setattr__(
            self,
            "allowed_legacy_adapters",
            MappingProxyType(dict(sorted(adapters.items()))),
        )

    def decision(self, horizon_minutes: int) -> DecisionSpec:
        try:
            return self.decisions[horizon_minutes]
        except KeyError as exc:
            raise KeyError(
                f"no decision for horizon {horizon_minutes} in manifest"
            ) from exc

    def horizons(self) -> tuple[int, ...]:
        return tuple(self.decisions)


@dataclass(frozen=True)
class ConsumptionRecord:
    """Append-only receipt of what a downstream node actually consumed."""

    consumer_node: str
    artifact_id: str
    cycle_id: str
    decision_id: str
    consumed_epoch: int
    consumed_capabilities: frozenset[str]
    effect_summary: Mapping[str, Any]

    def __post_init__(self) -> None:
        for name in ("consumer_node", "artifact_id", "cycle_id", "decision_id"):
            _require_str(getattr(self, name), name)
        _require_int(self.consumed_epoch, "consumed_epoch", min_value=0)
        capabilities = frozenset(self.consumed_capabilities)
        if not capabilities <= frozenset(CAPABILITY_NAMES):
            raise ContractViolation(
                "UNKNOWN_CAPABILITY",
                f"consumed capabilities must be a subset of {CAPABILITY_NAMES}",
            )
        object.__setattr__(self, "consumed_capabilities", capabilities)
        if not isinstance(self.effect_summary, Mapping):
            raise TypeError("effect_summary must be a mapping")
        object.__setattr__(self, "effect_summary", _deep_freeze(self.effect_summary))


def validate_message_for_decision(
    message: PodMessage,
    decision: DecisionSpec,
    cycle: CycleSnapshot,
    *,
    consumed_epoch: int,
    consumer_node: str = "validation",
    expected_target: str | None = None,
    expected_output_kinds: Sequence[str] | None = None,
    require_numeric_capability: bool = False,
) -> ConsumptionRecord:
    """Strict identity, temporal-chain, payload and capability validation.

    Raises :class:`ContractViolation` with a stable code; returns the append-only
    :class:`ConsumptionRecord` only when every gate passes.
    """

    if not isinstance(message, PodMessage):
        raise TypeError("message must be a PodMessage")
    if not isinstance(decision, DecisionSpec):
        raise TypeError("decision must be a DecisionSpec")
    if not isinstance(cycle, CycleSnapshot):
        raise TypeError("cycle must be a CycleSnapshot")
    _require_int(consumed_epoch, "consumed_epoch", min_value=0)
    decision.validate_against_cycle(cycle)

    # 1. Exact dual identity: a matching 10-field AuthorityKey cannot replay
    #    a different cycle or a different decision.
    if message.cycle_id != cycle.cycle_id:
        raise ContractViolation(
            "WRONG_CYCLE_REPLAY",
            f"message cycle {message.cycle_id!r} != cycle {cycle.cycle_id!r}",
        )
    if message.decision_id != decision.decision_id:
        raise ContractViolation(
            "WRONG_DECISION_REPLAY",
            f"message decision {message.decision_id!r} != "
            f"decision {decision.decision_id!r}",
        )

    # 2. Late 4B responses cannot revise an already locked decision.
    if message.emitted_epoch > decision.decision_deadline_epoch:
        raise ContractViolation(
            "LATE_4B_RESPONSE",
            f"emitted_epoch {message.emitted_epoch} > deadline "
            f"{decision.decision_deadline_epoch}",
        )
    if consumed_epoch > decision.decision_deadline_epoch:
        raise ContractViolation(
            "LATE_4B_RESPONSE",
            f"consumed_epoch {consumed_epoch} > deadline "
            f"{decision.decision_deadline_epoch}",
        )
    if consumed_epoch < message.first_readable_epoch:
        raise ContractViolation(
            "PREMATURE_READ",
            f"consumed_epoch {consumed_epoch} < first_readable_epoch "
            f"{message.first_readable_epoch}",
        )
    if consumed_epoch > message.expiry_epoch:
        raise ContractViolation(
            "EXPIRED_AT_CONSUMPTION",
            f"consumed_epoch {consumed_epoch} > expiry_epoch "
            f"{message.expiry_epoch}",
        )
    if not (
        cycle.information_cutoff_epoch
        <= decision.origin_close_epoch
        <= message.emitted_epoch
        <= message.first_readable_epoch
        <= consumed_epoch
        <= decision.decision_deadline_epoch
        < decision.target_close_epoch
    ):
        raise ContractViolation(
            "TEMPORAL_CHAIN",
            "require information_cutoff_epoch <= origin_close_epoch <= "
            "emitted_epoch <= first_readable_epoch <= consumed_epoch <= "
            "decision_deadline_epoch < target_close_epoch",
        )

    # 3. Payload gates.
    if not message.model_available:
        raise ContractViolation("MODEL_UNAVAILABLE", "model_available must be True")
    if message.validity != VALID_VALIDITY:
        raise ContractViolation(
            "INVALID_VALIDITY", f"validity {message.validity!r} != VALID"
        )
    if message.target in COMPONENT_TARGETS and message.predicts_abshodeh_return:
        raise ContractViolation(
            "TARGET_ASSERTION",
            f"factor target {message.target!r} cannot predict abshodeh_total",
        )
    validate_quantiles(message.quantiles_bps)
    if message.authority_key.horizon != str(decision.horizon_minutes):
        raise ContractViolation(
            "AUTHORITY_HORIZON_MISMATCH",
            f"authority horizon {message.authority_key.horizon!r} != "
            f"decision horizon {decision.horizon_minutes}",
        )
    if (
        message.quantiles_bps is not None
        or message.delta_bps is not None
        or message.output_kind in ("FULL_DISTRIBUTION", "RESIDUAL_SHIFT", "SCALE", "SLOPE")
    ) and message.units != "bps":
        raise ContractViolation(
            "INVALID_UNITS", f"numeric payload requires units 'bps', got {message.units!r}"
        )
    if expected_target is not None and message.target != expected_target:
        raise ContractViolation(
            "TARGET_MISMATCH",
            f"message target {message.target!r} != expected {expected_target!r}",
        )
    if expected_output_kinds is not None and message.output_kind not in tuple(
        expected_output_kinds
    ):
        raise ContractViolation(
            "OUTPUT_KIND_MISMATCH",
            f"message output_kind {message.output_kind!r} not in "
            f"{tuple(expected_output_kinds)}",
        )

    grant = message.capabilities
    effective = frozenset(grant.effective_permissions)
    requested = frozenset(grant.requested_permissions)
    if not (requested & effective):
        raise ContractViolation(
            "NO_EFFECTIVE_CAPABILITY",
            "requested and effective capability intersection must be non-empty",
        )
    numeric = effective & NUMERIC_CAPABILITIES
    if numeric and message.support <= 0:
        raise ContractViolation(
            "ZERO_SUPPORT_NUMERIC_AUTHORITY",
            f"support {message.support} cannot carry numeric authority "
            f"{sorted(numeric)}",
        )
    if require_numeric_capability and not numeric:
        raise ContractViolation(
            "NUMERIC_CAPABILITY_REQUIRED",
            "message must carry a numeric capability for this consumer",
        )

    return ConsumptionRecord(
        consumer_node=consumer_node,
        artifact_id=message.artifact_id,
        cycle_id=message.cycle_id,
        decision_id=message.decision_id,
        consumed_epoch=consumed_epoch,
        consumed_capabilities=effective,
        effect_summary={
            "horizon_minutes": decision.horizon_minutes,
            "output_kind": message.output_kind,
            "target": message.target,
            "exact_capabilities": sorted(effective),
        },
    )





