"""Blind pass-1 wall and factor-only ``4B`` committee for the V3.2 POD.

Pure Python standard library only.  The committee never sees ``4A`` quantiles in
its blind request, never applies a direct ``dabshodeh_bps`` shift or a flat-shift
fallback, and recomposes factors through :mod:`sim_4a` so the exact three-factor
identity and telescoping absorption survive every nonlinear shift.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from hashlib import sha256
import math
from types import MappingProxyType
from typing import Any

from .contracts import (
    CapabilityGrant,
    ConsumptionRecord,
    ContractViolation,
    CycleSnapshot,
    DecisionSpec,
    HORIZONS_MINUTES,
    PodMessage,
    QUANTILE_KEYS,
    TOTAL_TARGET,
    canonical_json,
    resolve_capability_grant,
    validate_message_for_decision,
    validate_quantiles,
)
from .sim_4a import (
    LOCK_BAZAAR_CLOSURE_ABSTAIN,
    LOCK_CLOSED_ZERO,
    LOCK_CONFLICT_ABSTAIN,
    LOCK_DEGRADED_OPEN_DESK_ABSTAIN,
    LOCK_REOPEN_GAP_GUARD,
    LOCK_SHIELD_ABSTAIN,
    FactorShift,
    SafetyEvent,
    Trajectory4AResult,
    TrajectoryEnsemble,
    VenueStepMasks,
    simulate_trajectory_ensemble,
    validate_trajectory_ensemble,
)

ALLOWED_4B_FACTOR_TARGETS = ("XAU", "HERAT", "BUBBLE")
COLLECTIVE_CAPS_BPS: Mapping[int, float] = MappingProxyType(
    {30: 15.0, 60: 25.0, 240: 45.0}
)
COLLECTIVE_CAP_HORIZONS = (30, 60, 240)

PASSIVE_FAMILY_ID = "p2_shadow_price_anchor"
PASSIVE_FAMILY_MEMBERS = ("p2_shadow", "price_anchor")
COMMITTEE_CAPABILITY = "committee_exposure"
BLIND_PROMPT_VERSION = "v32-blind-1"
# ``P1-18``: the only venue states a blind pass-1 packet may carry.
ALLOWED_BLIND_VENUE_STATES = frozenset(
    {"OPEN", "CLOSED", "EARLY_CLOSE", "REOPEN_TRANSITION", "PRE_OPEN", "UNKNOWN"}
)

BLIND_FORBIDDEN_TOKENS: tuple[str, ...] = (
    "quant_core_4a",
    "p10_bps",
    "p25_bps",
    "p50_bps",
    "p75_bps",
    "p90_bps",
    "prob_up",
    "prob_down",
    "desk_xau",
    "desk_herat",
    "desk_bubble",
    "luna",
    "SCENARIO_A",
    "SCENARIO_B",
    "SCENARIO_C",
    "layer1_baseline",
    "pred_bps",
    "support_wall",
    "resistance_wall",
    "trap_flags",
)

FALLBACK_MISSING_FACTOR_PATHS = "MISSING_FACTOR_PATHS_PRESERVED_4A"
BRANCH_QUANT_CORE_4A = "quant_core_4a"
BRANCH_CATALYST = "committee_plus_catalyst"
BRANCH_CRITIC = "committee_plus_critic"
BRANCH_NO_ARBITER = "committee_no_arbiter_escalated"
BRANCH_FINAL = "committee_final_4b"
COMMITTEE_BRANCHES = (
    BRANCH_QUANT_CORE_4A,
    BRANCH_CATALYST,
    BRANCH_CRITIC,
    BRANCH_NO_ARBITER,
    BRANCH_FINAL,
)

LOCK_HARD_SAFETY = (
    LOCK_CLOSED_ZERO,
    LOCK_SHIELD_ABSTAIN,
    LOCK_BAZAAR_CLOSURE_ABSTAIN,
    LOCK_DEGRADED_OPEN_DESK_ABSTAIN,
    LOCK_CONFLICT_ABSTAIN,
)

_FACTOR_KEYS = frozenset(ALLOWED_4B_FACTOR_TARGETS)
_DIRECT_ABSHODEH_TOKENS = frozenset(
    {
        "ABSHODEH",
        "DABSHODEH",
        "ABSHODEH_TOTAL",
        "DABSHODEH_BPS",
        "ABSHODEH_BPS",
        "ABSHODEH_RET",
    }
)


def _require_int(value: Any, name: str, *, min_value: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int, got {type(value).__name__}")
    if min_value is not None and value < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {value}")
    return value


def _require_finite(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite")
    return result


def _freeze_str_tuple(values: Any, name: str) -> tuple[str, ...]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise TypeError(f"{name} must be a sequence of strings")
    frozen = tuple(values)
    for item in frozen:
        if not isinstance(item, str) or not item:
            raise ValueError(f"{name} entries must be non-empty strings")
    return frozen


def _freeze_bool_mask(values: Any, name: str) -> tuple[bool, ...]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise TypeError(f"{name} must be a sequence of bools")
    frozen = tuple(values)
    for item in frozen:
        if not isinstance(item, bool):
            raise TypeError(f"{name} entries must be bools")
    return frozen


def _freeze_int_tuple(values: Any, name: str, *, min_value: int = 0) -> tuple[int, ...]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise TypeError(f"{name} must be a sequence of ints")
    frozen = tuple(values)
    for item in frozen:
        _require_int(item, name, min_value=min_value)
    return frozen


def _scan_forbidden_tokens(
    text: str, tokens: Sequence[str] = BLIND_FORBIDDEN_TOKENS
) -> tuple[str, ...]:
    lowered = text.lower()
    return tuple(token for token in tokens if token.lower() in lowered)


@dataclass(frozen=True)
class BlindHeadline:
    headline_id: str
    source: str
    title: str
    published_epoch: int

    def __post_init__(self) -> None:
        for name in ("headline_id", "source", "title"):
            if not isinstance(getattr(self, name), str) or not getattr(self, name):
                raise ValueError(f"{name} must be a non-empty string")
        _require_int(self.published_epoch, "published_epoch", min_value=0)


@dataclass(frozen=True)
class BlindMacroEvent:
    event_id: str
    title: str
    scheduled_epoch: int

    def __post_init__(self) -> None:
        for name in ("event_id", "title"):
            if not isinstance(getattr(self, name), str) or not getattr(self, name):
                raise ValueError(f"{name} must be a non-empty string")
        _require_int(self.scheduled_epoch, "scheduled_epoch", min_value=0)


_PACKET_FIELDS = frozenset(
    {
        "cycle_id",
        "as_of_epoch",
        "xau_spot",
        "herat_toman",
        "abshodeh_toman",
        "venue_states",
        "buy_count_5m",
        "sell_count_5m",
        "opposing_age_sec",
        "has_opposing_mask",
        "valid_elapsed_mask",
        "headlines",
        "macro_events",
        "cap_bps",
    }
)


@dataclass(frozen=True)
class BlindObservationPacket:
    """Raw observations only; structurally incapable of carrying 4A forecasts."""

    cycle_id: str
    as_of_epoch: int
    xau_spot: float
    herat_toman: float
    abshodeh_toman: float
    venue_states: Mapping[str, str]
    buy_count_5m: int
    sell_count_5m: int
    opposing_age_sec: tuple[int, ...]
    has_opposing_mask: tuple[bool, ...]
    valid_elapsed_mask: tuple[bool, ...]
    headlines: tuple[BlindHeadline, ...] = ()
    macro_events: tuple[BlindMacroEvent, ...] = ()
    cap_bps: float = 0.0

    def __post_init__(self) -> None:
        if not isinstance(self.cycle_id, str) or not self.cycle_id:
            raise ValueError("cycle_id must be a non-empty string")
        _require_int(self.as_of_epoch, "as_of_epoch", min_value=0)
        for name in ("xau_spot", "herat_toman", "abshodeh_toman"):
            value = _require_finite(getattr(self, name), name)
            if value <= 0.0:
                raise ValueError(f"{name} must be > 0")
            object.__setattr__(self, name, value)
        states = dict(self.venue_states)
        for venue, state in states.items():
            if not isinstance(venue, str) or venue not in _FACTOR_KEYS:
                raise ContractViolation(
                    "BLIND_UNKNOWN_VENUE", f"venue {venue!r} outside factor allowlist"
                )
            if not isinstance(state, str) or not state:
                raise ValueError("venue state must be a non-empty string")
            if state not in ALLOWED_BLIND_VENUE_STATES:
                raise ContractViolation(
                    "BLIND_INVALID_VENUE_STATE",
                    f"venue {venue!r} state {state!r} is not in "
                    f"{sorted(ALLOWED_BLIND_VENUE_STATES)}",
                )
        object.__setattr__(
            self, "venue_states", MappingProxyType(dict(sorted(states.items())))
        )
        _require_int(self.buy_count_5m, "buy_count_5m", min_value=0)
        _require_int(self.sell_count_5m, "sell_count_5m", min_value=0)
        ages = _freeze_int_tuple(self.opposing_age_sec, "opposing_age_sec")
        object.__setattr__(self, "opposing_age_sec", ages)
        opposing = _freeze_bool_mask(self.has_opposing_mask, "has_opposing_mask")
        elapsed = _freeze_bool_mask(self.valid_elapsed_mask, "valid_elapsed_mask")
        if len(opposing) != len(elapsed):
            raise ValueError("has_opposing_mask and valid_elapsed_mask must align")
        object.__setattr__(self, "has_opposing_mask", opposing)
        object.__setattr__(self, "valid_elapsed_mask", elapsed)
        headlines = tuple(self.headlines)
        for item in headlines:
            if not isinstance(item, BlindHeadline):
                raise TypeError("headlines must be BlindHeadline instances")
            if item.published_epoch > self.as_of_epoch:
                raise ContractViolation(
                    "BLIND_FUTURE_HEADLINE", f"headline {item.headline_id!r} is future"
                )
        object.__setattr__(self, "headlines", headlines)
        events = tuple(self.macro_events)
        for item in events:
            if not isinstance(item, BlindMacroEvent):
                raise TypeError("macro_events must be BlindMacroEvent instances")
        object.__setattr__(self, "macro_events", events)
        object.__setattr__(self, "cap_bps", _require_finite(self.cap_bps, "cap_bps"))

    @classmethod
    def from_observation_mapping(
        cls, values: Mapping[str, Any]
    ) -> "BlindObservationPacket":
        unknown = sorted(set(values) - _PACKET_FIELDS)
        if unknown:
            raise ContractViolation(
                "BLIND_UNKNOWN_FIELD",
                f"upstream/forecast fields are forbidden in blind pass-1: {unknown}",
            )
        return cls(**dict(values))


@dataclass(frozen=True)
class BlindPass1Request:
    """Deterministic canonical prompt bytes for one blind pass-1 call."""

    cycle_id: str
    prompt_version: str
    payload: Mapping[str, Any]
    prompt_bytes: bytes
    cache_key: str

    @property
    def prompt_bytes_hex(self) -> str:
        return self.prompt_bytes.hex()


def build_blind_pass1_request(
    packet: BlindObservationPacket,
    *,
    prompt_version: str = BLIND_PROMPT_VERSION,
) -> BlindPass1Request:
    """Canonical prompt with a hard token wall against upstream forecasts."""

    if not isinstance(packet, BlindObservationPacket):
        raise TypeError("packet must be a BlindObservationPacket")
    if not isinstance(prompt_version, str) or not prompt_version:
        raise ValueError("prompt_version must be a non-empty string")
    headlines = sorted(
        (
            item
            for item in packet.headlines
            if item.published_epoch <= packet.as_of_epoch
        ),
        key=lambda item: (item.published_epoch, item.headline_id),
    )
    macro_events = sorted(
        packet.macro_events, key=lambda item: (item.scheduled_epoch, item.event_id)
    )
    payload = {
        "as_of_epoch": packet.as_of_epoch,
        "cap_bps": packet.cap_bps,
        "cycle_id": packet.cycle_id,
        "macro_events": [
            {
                "event_id": item.event_id,
                "scheduled_epoch": item.scheduled_epoch,
                "title": item.title,
            }
            for item in macro_events
        ],
        "headlines": [
            {
                "id": item.headline_id,
                "published_epoch": item.published_epoch,
                "source": item.source,
                "title": item.title,
            }
            for item in headlines
        ],
        "offers": {
            "buy_count_5m": packet.buy_count_5m,
            "has_opposing_mask": list(packet.has_opposing_mask),
            "opposing_age_sec": list(packet.opposing_age_sec),
            "sell_count_5m": packet.sell_count_5m,
            "valid_elapsed_mask": list(packet.valid_elapsed_mask),
        },
        "prompt_version": prompt_version,
        "prices": {
            "abshodeh_toman": packet.abshodeh_toman,
            "herat_toman": packet.herat_toman,
            "xau_spot": packet.xau_spot,
        },
        "venue_states": dict(sorted(packet.venue_states.items())),
    }
    prompt_bytes = canonical_json(payload).encode("utf-8")
    hits = _scan_forbidden_tokens(prompt_bytes.decode("utf-8"))
    if hits:
        raise ContractViolation(
            "BLIND_WALL_BREACH",
            f"forbidden forecast tokens leaked into blind pass-1: {list(hits)}",
        )
    cache_key = sha256(
        f"{prompt_version}|{prompt_bytes.hex()}".encode("utf-8")
    ).hexdigest()
    return BlindPass1Request(
        cycle_id=packet.cycle_id,
        prompt_version=prompt_version,
        payload=MappingProxyType(dict(payload)),
        prompt_bytes=prompt_bytes,
        cache_key=cache_key,
    )


class IsolatedCacheStore:
    """In-memory prompt cache with exact-byte collision detection."""

    def __init__(self) -> None:
        self._entries: dict[str, tuple[bytes, str]] = {}

    def record(self, request: BlindPass1Request, response: str) -> None:
        if not isinstance(request, BlindPass1Request):
            raise TypeError("request must be a BlindPass1Request")
        if not isinstance(response, str):
            raise TypeError("response must be a string")
        self._store(request.cache_key, request.prompt_bytes, response)

    def record_raw(self, cache_key: str, prompt_bytes: bytes, response: str) -> None:
        if not isinstance(cache_key, str) or not cache_key:
            raise ValueError("cache_key must be a non-empty string")
        if not isinstance(prompt_bytes, bytes):
            raise TypeError("prompt_bytes must be bytes")
        if not isinstance(response, str):
            raise TypeError("response must be a string")
        self._store(cache_key, prompt_bytes, response)

    def _store(self, cache_key: str, prompt_bytes: bytes, response: str) -> None:
        # ``P2-05``: never allow a silent overwrite.  A repeated key must carry
        # byte-identical prompt bytes AND the byte-identical response, otherwise
        # the write is a fail-closed contract violation.
        entry = self._entries.get(cache_key)
        if entry is not None:
            stored_bytes, stored_response = entry
            if stored_bytes != prompt_bytes:
                raise ContractViolation(
                    "CACHE_CONTENT_COLLISION",
                    f"cache key {cache_key[:12]} already holds different prompt bytes",
                )
            if stored_response != response:
                raise ContractViolation(
                    "CACHE_RESPONSE_CONFLICT",
                    f"cache key {cache_key[:12]} already holds a different response",
                )
            return
        self._entries[cache_key] = (prompt_bytes, response)

    def lookup(self, request: BlindPass1Request) -> str | None:
        entry = self._entries.get(request.cache_key)
        if entry is None:
            return None
        stored_bytes, response = entry
        if stored_bytes != request.prompt_bytes:
            raise ContractViolation(
                "CACHE_CONTENT_COLLISION",
                f"cache key {request.cache_key[:12]} holds different prompt bytes",
            )
        return response

    def __len__(self) -> int:
        return len(self._entries)


@dataclass(frozen=True)
class FactorShiftProposal:
    """One factor-only 4B proposal (never a direct Abshodeh shift)."""

    proposal_id: str
    cycle_id: str
    decision_id: str
    emitted_epoch: int
    consumed_epoch: int
    target_factor: str
    factor_shifts_bps: Mapping[str, float]
    incremental_evidence_ids: tuple[str, ...] = ()
    common_cause_id: str | None = None
    branch: str = "catalyst"
    committee_weight: float = 1.0
    dabshodeh_bps: float = 0.0

    def __post_init__(self) -> None:
        for name in ("proposal_id", "cycle_id", "decision_id"):
            if not isinstance(getattr(self, name), str) or not getattr(self, name):
                raise ValueError(f"{name} must be a non-empty string")
        _require_int(self.emitted_epoch, "emitted_epoch", min_value=0)
        _require_int(self.consumed_epoch, "consumed_epoch", min_value=0)
        target = self.target_factor.upper()
        if (
            target not in _FACTOR_KEYS
            and target not in _DIRECT_ABSHODEH_TOKENS
            and target != "MULTI"
        ):
            raise ContractViolation(
                "UNKNOWN_FACTOR_TARGET", f"target_factor {target!r} is not a factor"
            )
        object.__setattr__(self, "target_factor", target)
        shifts = dict(self.factor_shifts_bps)
        for key, value in shifts.items():
            if not isinstance(key, str) or not key:
                raise ValueError("factor_shifts_bps keys must be non-empty strings")
            shifts[key] = _require_finite(value, f"factor_shifts_bps[{key}]")
        object.__setattr__(
            self, "factor_shifts_bps", MappingProxyType(dict(sorted(shifts.items())))
        )
        object.__setattr__(
            self,
            "incremental_evidence_ids",
            _freeze_str_tuple(self.incremental_evidence_ids, "incremental_evidence_ids"),
        )
        if self.common_cause_id is not None and (
            not isinstance(self.common_cause_id, str) or not self.common_cause_id
        ):
            raise ValueError("common_cause_id must be None or a non-empty string")
        if self.branch not in ("catalyst", "critic"):
            raise ValueError("branch must be 'catalyst' or 'critic'")
        weight = _require_finite(self.committee_weight, "committee_weight")
        if not 0.0 <= weight <= 1.0:
            raise ValueError("committee_weight must be within [0, 1]")
        object.__setattr__(self, "committee_weight", weight)
        object.__setattr__(
            self, "dabshodeh_bps", _require_finite(self.dabshodeh_bps, "dabshodeh_bps")
        )

    @property
    def factor_shifts(self) -> Mapping[str, float]:
        return self.factor_shifts_bps

    def normalized_shifts(self) -> Mapping[str, float]:
        shifts = {key: 0.0 for key in ALLOWED_4B_FACTOR_TARGETS}
        for key, value in self.factor_shifts_bps.items():
            if key in shifts:
                shifts[key] = value
        return MappingProxyType(shifts)

    def is_nonzero(self) -> bool:
        return any(abs(value) > 0.0 for value in self.normalized_shifts().values())

    def directs_abshodeh(self) -> bool:
        if self.dabshodeh_bps != 0.0:
            return True
        if self.target_factor in _DIRECT_ABSHODEH_TOKENS or "ABSHODEH" in self.target_factor:
            return True
        for key in self.factor_shifts_bps:
            upper = key.upper()
            if upper in _DIRECT_ABSHODEH_TOKENS or "ABSHODEH" in upper:
                return True
        return False


@dataclass(frozen=True)
class Validated4BProposal:
    proposal_id: str
    shifts_bps: Mapping[str, float]
    incremental_evidence_ids: tuple[str, ...]
    common_cause_id: str | None
    branch: str
    committee_weight: float
    is_nonzero: bool


def _evidence_observed_epoch(entry: Any) -> int:
    """Fail-closed proof that incremental evidence was observed in time."""

    if entry is None:
        raise ContractViolation(
            "UNVERIFIED_INCREMENTAL_EVIDENCE", "evidence entry is missing"
        )
    if isinstance(entry, bool):
        raise ContractViolation(
            "UNVERIFIED_INCREMENTAL_EVIDENCE", "evidence entry is a bool"
        )
    if isinstance(entry, int):
        return entry
    if isinstance(entry, Mapping):
        value = entry.get("observed_epoch")
    else:
        value = getattr(entry, "observed_epoch", None)
    if value is None:
        raise ContractViolation(
            "UNVERIFIED_INCREMENTAL_EVIDENCE",
            "evidence entry has no observed_epoch proof",
        )
    return _require_int(value, "observed_epoch", min_value=0)


def validate_4b_proposal(
    proposal: FactorShiftProposal,
    *,
    cycle: CycleSnapshot,
    decisions: Mapping[int, DecisionSpec],
    verified_evidence_registry: Mapping[str, Any],
) -> Validated4BProposal:
    """Strict validator: identity, timing, direct-Abshodeh ban, evidence proof."""

    if not isinstance(proposal, FactorShiftProposal):
        raise TypeError("proposal must be a FactorShiftProposal")
    if not isinstance(cycle, CycleSnapshot):
        raise TypeError("cycle must be a CycleSnapshot")
    if proposal.cycle_id != cycle.cycle_id:
        raise ContractViolation(
            "WRONG_CYCLE_REPLAY",
            f"proposal cycle {proposal.cycle_id!r} != {cycle.cycle_id!r}",
        )
    decision = None
    for spec in decisions.values():
        if spec.decision_id == proposal.decision_id:
            decision = spec
            break
    if decision is None:
        raise ContractViolation(
            "WRONG_DECISION_REPLAY", f"unknown decision {proposal.decision_id!r}"
        )
    if proposal.emitted_epoch > decision.decision_deadline_epoch:
        raise ContractViolation(
            "LATE_4B_RESPONSE",
            f"emitted {proposal.emitted_epoch} > deadline {decision.decision_deadline_epoch}",
        )
    if proposal.consumed_epoch > decision.decision_deadline_epoch:
        raise ContractViolation(
            "LATE_4B_RESPONSE",
            f"consumed {proposal.consumed_epoch} > deadline {decision.decision_deadline_epoch}",
        )
    if proposal.consumed_epoch < decision.origin_close_epoch:
        raise ContractViolation(
            "PREMATURE_READ",
            f"consumed {proposal.consumed_epoch} < origin {decision.origin_close_epoch}",
        )
    if proposal.consumed_epoch < proposal.emitted_epoch:
        raise ContractViolation(
            "PREMATURE_READ",
            f"consumed {proposal.consumed_epoch} < emitted {proposal.emitted_epoch}",
        )
    if proposal.directs_abshodeh():
        raise ContractViolation(
            "DIRECT_ABSHODEH_SHIFT_FORBIDDEN",
            "4B may only shift XAU/HERAT/BUBBLE factors",
        )
    for key in proposal.factor_shifts_bps:
        if key not in _FACTOR_KEYS:
            raise ContractViolation(
                "UNKNOWN_FACTOR_TARGET", f"factor key {key!r} is not allowlisted"
            )
    if proposal.target_factor != "MULTI":
        for key, value in proposal.factor_shifts_bps.items():
            if abs(value) > 0.0 and key != proposal.target_factor:
                raise ContractViolation(
                    "FACTOR_TARGET_MISMATCH",
                    f"shift key {key!r} does not match target "
                    f"{proposal.target_factor!r}",
                )
    shifts = proposal.normalized_shifts()
    is_nonzero = any(abs(value) > 0.0 for value in shifts.values())
    if is_nonzero:
        if not proposal.incremental_evidence_ids:
            raise ContractViolation(
                "UNVERIFIED_INCREMENTAL_EVIDENCE",
                "non-zero factor shift requires incremental evidence ids",
            )
        for evidence_id in proposal.incremental_evidence_ids:
            if evidence_id not in verified_evidence_registry:
                raise ContractViolation(
                    "UNVERIFIED_INCREMENTAL_EVIDENCE",
                    f"evidence {evidence_id!r} is not in the verified registry",
                )
            observed = _evidence_observed_epoch(
                verified_evidence_registry[evidence_id]
            )
            if observed > cycle.information_cutoff_epoch:
                raise ContractViolation(
                    "UNVERIFIED_INCREMENTAL_EVIDENCE",
                    f"evidence {evidence_id!r} observed {observed} > cutoff "
                    f"{cycle.information_cutoff_epoch}",
                )
    return Validated4BProposal(
        proposal_id=proposal.proposal_id,
        shifts_bps=shifts,
        incremental_evidence_ids=proposal.incremental_evidence_ids,
        common_cause_id=proposal.common_cause_id,
        branch=proposal.branch,
        committee_weight=proposal.committee_weight,
        is_nonzero=is_nonzero,
    )


@dataclass(frozen=True)
class CompatibleCalibrator:
    """Post-recomposition calibration confined to ordering + probability mass."""

    enforce_ordering: bool = True

    def apply(self, quantiles_bps: Mapping[str, float]) -> Mapping[str, float]:
        validated = validate_quantiles(quantiles_bps)
        if validated is None:
            raise ContractViolation("MISSING_QUANTILES", "calibrator needs quantiles")
        if not self.enforce_ordering:
            return validated
        ordered = sorted(validated[key] for key in QUANTILE_KEYS)
        return validate_quantiles(dict(zip(QUANTILE_KEYS, ordered))) or {}

    def validate_probabilities(
        self, prob_up: float, prob_flat: float, prob_down: float
    ) -> Mapping[str, float]:
        values = {
            "prob_up": _require_finite(prob_up, "prob_up"),
            "prob_flat": _require_finite(prob_flat, "prob_flat"),
            "prob_down": _require_finite(prob_down, "prob_down"),
        }
        for name, value in values.items():
            if not 0.0 <= value <= 1.0:
                raise ContractViolation(
                    "INVALID_PROBABILITY", f"{name}={value} outside [0, 1]"
                )
        total = math.fsum(values.values())
        if abs(total - 1.0) > 1e-9:
            raise ContractViolation(
                "PROBABILITY_SUM", f"outcome probabilities sum to {total}, expected 1"
            )
        return MappingProxyType(values)


@dataclass(frozen=True)
class RecompositionResult:
    proposal_id: str
    alpha: float
    horizon_quantiles_bps: Mapping[int, Mapping[str, float]]
    p50_after_bps: Mapping[int, float]
    p50_4a_bps: Mapping[int, float]
    cap_violations_bps: Mapping[int, float]
    effective_shift_bps: Mapping[str, float]
    factor_identity_error: float
    flat_shift_fallback_used: bool
    fallback_reason: str | None
    preserved_4a: bool
    calibrator_applied: bool
    already_applied_common_cause: bool
    ensemble: TrajectoryEnsemble | None


def _simulate_with_shift(
    result_4a: Trajectory4AResult, shift: FactorShift
) -> TrajectoryEnsemble:
    ensemble = result_4a.ensemble
    innovations = result_4a.innovations
    if ensemble is None or innovations is None:
        raise ContractViolation(
            "MISSING_FACTOR_PATHS", "4A result has no retained factor paths"
        )
    # ``P0-07``: the explicit 4B shift is additive on top of the factor shift
    # the consumed 4A ensemble already carried.
    base = ensemble.factor_shift
    combined = FactorShift(
        xau_total_bps=base.xau_total_bps + shift.xau_total_bps,
        herat_total_bps=base.herat_total_bps + shift.herat_total_bps,
        bubble_total_bps=base.bubble_total_bps + shift.bubble_total_bps,
    )
    return simulate_trajectory_ensemble(
        result_4a.origin,
        ensemble.masks,
        ensemble.curve,
        innovations,
        cycle_id=result_4a.cycle_id,
        factor_shift=combined,
        barrier_upper_bps=ensemble.barrier_upper_bps,
        barrier_lower_bps=ensemble.barrier_lower_bps,
        desk_step_drifts=ensemble.desk_step_drifts,
    )


def _copy_quantiles(
    source: Mapping[int, Mapping[str, float]]
) -> Mapping[int, Mapping[str, float]]:
    return MappingProxyType(
        {horizon: dict(values) for horizon, values in sorted(source.items())}
    )


def _preserved_recomposition(
    result_4a: Trajectory4AResult,
    proposal: FactorShiftProposal,
    *,
    reason: str,
    already_applied: bool,
) -> RecompositionResult:
    p50 = {
        horizon: values["P50"]
        for horizon, values in result_4a.horizon_quantiles_bps.items()
    }
    return RecompositionResult(
        proposal_id=proposal.proposal_id,
        alpha=0.0,
        horizon_quantiles_bps=_copy_quantiles(result_4a.horizon_quantiles_bps),
        p50_after_bps=MappingProxyType(dict(sorted(p50.items()))),
        p50_4a_bps=MappingProxyType(dict(sorted(p50.items()))),
        cap_violations_bps=MappingProxyType(
            {horizon: 0.0 for horizon in result_4a.horizon_quantiles_bps}
        ),
        effective_shift_bps=MappingProxyType(
            {key: 0.0 for key in ALLOWED_4B_FACTOR_TARGETS}
        ),
        factor_identity_error=0.0,
        flat_shift_fallback_used=False,
        fallback_reason=reason,
        preserved_4a=True,
        calibrator_applied=False,
        already_applied_common_cause=already_applied,
        ensemble=result_4a.ensemble,
    )


def recompose_4b_factor_only(
    result_4a: Trajectory4AResult,
    proposal: FactorShiftProposal,
    *,
    cycle: CycleSnapshot,
    decisions: Mapping[int, DecisionSpec],
    verified_evidence_registry: Mapping[str, Any],
    calibrator: CompatibleCalibrator | None = None,
    enforce_collective_caps: bool = True,
) -> RecompositionResult:
    """Nonlinear pathwise recomposition with cap bisection and calibration."""

    if not isinstance(result_4a, Trajectory4AResult):
        raise TypeError("result_4a must be a Trajectory4AResult")
    if result_4a.cycle_id != cycle.cycle_id:
        raise ContractViolation(
            "WRONG_CYCLE_REPLAY",
            f"4A cycle {result_4a.cycle_id!r} != {cycle.cycle_id!r}",
        )
    validated = validate_4b_proposal(
        proposal,
        cycle=cycle,
        decisions=decisions,
        verified_evidence_registry=verified_evidence_registry,
    )
    already_applied = (
        validated.common_cause_id is not None
        and validated.common_cause_id in result_4a.applied_common_cause_ids
    )
    # ``P0-08``: direct recomposition may never resurrect a locked abstention.
    if result_4a.is_abstained:
        return _preserved_recomposition(
            result_4a,
            proposal,
            reason=result_4a.abstain_reason or LOCK_CONFLICT_ABSTAIN,
            already_applied=already_applied,
        )
    if not result_4a.has_factor_paths:
        return _preserved_recomposition(
            result_4a,
            proposal,
            reason=FALLBACK_MISSING_FACTOR_PATHS,
            already_applied=already_applied,
        )
    ensemble = result_4a.ensemble
    assert ensemble is not None
    p50_4a = {
        horizon: ensemble.horizon(horizon).p50_bps
        for horizon in ensemble.horizon_summaries
    }
    shifted = {
        key: validated.shifts_bps[key] * validated.committee_weight
        for key in ALLOWED_4B_FACTOR_TARGETS
    }
    if ensemble.masks.all_tehran_closed:
        shifted = {key: 0.0 for key in ALLOWED_4B_FACTOR_TARGETS}
    base_shift = FactorShift(
        xau_total_bps=shifted["XAU"],
        herat_total_bps=shifted["HERAT"],
        bubble_total_bps=shifted["BUBBLE"],
    )
    horizons = tuple(sorted(result_4a.horizon_quantiles_bps))

    def p50_map(shift: FactorShift) -> tuple[TrajectoryEnsemble, dict[int, float]]:
        simulated = _simulate_with_shift(result_4a, shift)
        return simulated, {
            horizon: simulated.horizon(horizon).p50_bps for horizon in horizons
        }

    def violations(shift: FactorShift) -> dict[int, float]:
        _, medians = p50_map(shift)
        return {
            horizon: abs(medians[horizon] - p50_4a[horizon])
            - COLLECTIVE_CAPS_BPS[horizon]
            for horizon in horizons
        }

    alpha = 1.0
    if base_shift.is_zero():
        alpha = 0.0
        final_ensemble = ensemble
    elif not enforce_collective_caps:
        final_ensemble, _ = p50_map(base_shift.scaled(1.0))
    else:
        over = violations(base_shift.scaled(1.0))
        if any(value > 1e-9 for value in over.values()):
            low = 0.0
            high = 1.0
            for _ in range(48):
                mid = 0.5 * (low + high)
                check = violations(base_shift.scaled(mid))
                if any(value > 1e-9 for value in check.values()):
                    high = mid
                else:
                    low = mid
            alpha = low
        final_ensemble, _ = p50_map(base_shift.scaled(alpha))
    if alpha > 0.0:
        validate_trajectory_ensemble(final_ensemble)

    calibrated = calibrator or CompatibleCalibrator()
    horizon_quantiles: dict[int, Mapping[str, float]] = {}
    for horizon in horizons:
        if alpha == 0.0:
            base = result_4a.horizon_quantiles_bps.get(horizon)
            if base is None:
                base = ensemble.horizon(horizon).quantiles_bps
            horizon_quantiles[horizon] = dict(base)
        else:
            raw_q = final_ensemble.horizon(horizon).quantiles_bps
            widen = result_4a.widening_factor
            if widen != 1.0:
                center = float(raw_q["P50"])
                raw_q = {
                    key: center + widen * (float(raw_q[key]) - center)
                    for key in QUANTILE_KEYS
                }
            horizon_quantiles[horizon] = calibrated.apply(raw_q)
        # ``P0-08``: a calibrator must never push the median past the
        # collective horizon cap relative to the consumed 4A median.
        if (
            enforce_collective_caps
            and abs(
                horizon_quantiles[horizon]["P50"] - p50_4a[horizon]
            )
            > COLLECTIVE_CAPS_BPS[horizon] + 1e-9
        ):
            raise ContractViolation(
                "POST_CALIBRATION_CAP_BREACH",
                f"{horizon}m median drift "
                f"{abs(horizon_quantiles[horizon]['P50'] - p50_4a[horizon])} "
                f"> cap {COLLECTIVE_CAPS_BPS[horizon]}",
            )
    p50_after = {horizon: horizon_quantiles[horizon]["P50"] for horizon in horizons}
    cap_violations = {
        horizon: abs(p50_after[horizon] - p50_4a[horizon]) for horizon in horizons
    }
    return RecompositionResult(
        proposal_id=proposal.proposal_id,
        alpha=alpha,
        horizon_quantiles_bps=MappingProxyType(
            dict(sorted(horizon_quantiles.items()))
        ),
        p50_after_bps=MappingProxyType(dict(sorted(p50_after.items()))),
        p50_4a_bps=MappingProxyType(dict(sorted(p50_4a.items()))),
        cap_violations_bps=MappingProxyType(dict(sorted(cap_violations.items()))),
        effective_shift_bps=MappingProxyType(
            {key: shifted[key] * alpha for key in ALLOWED_4B_FACTOR_TARGETS}
        ),
        factor_identity_error=final_ensemble.max_bps_identity_err,
        flat_shift_fallback_used=False,
        fallback_reason=None,
        preserved_4a=alpha == 0.0,
        calibrator_applied=alpha > 0.0,
        already_applied_common_cause=already_applied,
        ensemble=final_ensemble,
    )


@dataclass(frozen=True)
class WorkspaceSnapshot:
    daily_calls_used: int
    daily_calls_cap: int
    usd_used: float
    usd_cap: float
    provider_recordings: tuple[str, ...]
    retry_keys: tuple[str, ...]
    trust_weights: Mapping[str, float]
    prompt_keys: tuple[str, ...]
    cache_size: int


class IsolatedCommitteeWorkspace:
    """In-memory 4B workspace: budget, retries, trust, prompts and cache."""

    def __init__(self, *, max_calls: int = 8, max_usd: float = 0.05) -> None:
        _require_int(max_calls, "max_calls", min_value=0)
        max_usd_value = _require_finite(max_usd, "max_usd")
        if max_usd_value < 0.0:
            raise ValueError("max_usd must be >= 0")
        self._max_calls = max_calls
        self._max_usd = max_usd_value
        self._calls = 0
        self._usd = 0.0
        self._provider_recordings: list[str] = []
        self._retry_ledger: set[str] = set()
        self._trust_caps: dict[str, float] = {}
        self._trust_weights: dict[str, float] = {}
        self._prompt_registry: dict[str, bytes] = {}
        # ``P0-08``: accepted proposals survive a repeated committee invocation
        # on the same workspace (idempotent replay without double charging).
        self._accepted_proposals: dict[
            tuple[str, str], tuple[FactorShiftProposal, Validated4BProposal]
        ] = {}
        self._consumed_evidence: dict[str, set[str]] = {}
        self.cache_store = IsolatedCacheStore()

    @property
    def call_count(self) -> int:
        return self._calls

    @property
    def budget_ledger(self) -> Mapping[str, float]:
        return MappingProxyType(
            {
                "calls_used": float(self._calls),
                "calls_cap": float(self._max_calls),
                "usd_used": self._usd,
                "usd_cap": self._max_usd,
            }
        )

    def charge_call(self, cost_usd: float = 0.0) -> None:
        cost = _require_finite(cost_usd, "cost_usd")
        if cost < 0.0:
            raise ValueError("cost_usd must be >= 0")
        if (
            self._calls + 1 > self._max_calls
            or self._usd + cost > self._max_usd + 1e-12
        ):
            raise ContractViolation(
                "BUDGET_EXHAUSTED",
                f"call {self._calls + 1} would exceed cap "
                f"({self._max_calls} calls / {self._max_usd} USD)",
            )
        self._calls += 1
        self._usd += cost

    def record_provider_recording(self, recording_id: str) -> None:
        if not isinstance(recording_id, str) or not recording_id:
            raise ValueError("recording_id must be a non-empty string")
        self._provider_recordings.append(recording_id)

    @property
    def provider_recordings(self) -> tuple[str, ...]:
        return tuple(self._provider_recordings)

    def register_retry(self, key: str) -> bool:
        """Idempotent retry tracking; ``True`` only on the first use."""

        if not isinstance(key, str) or not key:
            raise ValueError("retry key must be a non-empty string")
        if key in self._retry_ledger:
            return False
        self._retry_ledger.add(key)
        return True

    def register_prompt(self, request: BlindPass1Request) -> None:
        if not isinstance(request, BlindPass1Request):
            raise TypeError("request must be a BlindPass1Request")
        self._prompt_registry[request.cache_key] = request.prompt_bytes

    @property
    def prompt_registry(self) -> Mapping[str, bytes]:
        return MappingProxyType(dict(sorted(self._prompt_registry.items())))

    def register_trust(self, node: str, cap: float) -> None:
        if not isinstance(node, str) or not node:
            raise ValueError("node must be a non-empty string")
        value = _require_finite(cap, "trust cap")
        if not 0.0 <= value <= 1.0:
            raise ValueError("trust cap must be within [0, 1]")
        # ``P0-08``: a tighter later cap overwrites a looser earlier one and
        # clamps any already-set weight so trust can only decay.
        self._trust_caps[node] = value
        if node in self._trust_weights:
            self._trust_weights[node] = min(self._trust_weights[node], value)

    def remember_accepted(
        self,
        cycle_id: str,
        proposal: "FactorShiftProposal",
        validated: "Validated4BProposal",
    ) -> None:
        self._accepted_proposals[(cycle_id, proposal.proposal_id)] = (
            proposal,
            validated,
        )

    def accepted_proposal(
        self, cycle_id: str, proposal_id: str
    ) -> tuple["FactorShiftProposal", "Validated4BProposal"] | None:
        return self._accepted_proposals.get((cycle_id, proposal_id))

    def record_consumed_evidence(
        self, cycle_id: str, evidence_ids: Iterable[str]
    ) -> None:
        bucket = self._consumed_evidence.setdefault(cycle_id, set())
        bucket.update(evidence_ids)

    def consumed_evidence(self, cycle_id: str) -> frozenset[str]:
        return frozenset(self._consumed_evidence.get(cycle_id, ()))

    def set_weight(self, node: str, weight: float) -> float:
        if not isinstance(node, str) or not node:
            raise ValueError("node must be a non-empty string")
        value = _require_finite(weight, "trust weight")
        cap = self._trust_caps.get(node, 1.0)
        effective = min(max(value, 0.0), cap)
        self._trust_weights[node] = effective
        return effective

    def trust_weight(self, node: str) -> float:
        return self._trust_weights.get(node, 0.0)

    def effective_weight_for(self, proposal_id: str, branch: str) -> float:
        for key in (proposal_id, branch):
            if key in self._trust_weights:
                return self._trust_weights[key]
            if key in self._trust_caps:
                return self._trust_caps[key]
        return 1.0

    def snapshot(self) -> WorkspaceSnapshot:
        return WorkspaceSnapshot(
            daily_calls_used=self._calls,
            daily_calls_cap=self._max_calls,
            usd_used=self._usd,
            usd_cap=self._max_usd,
            provider_recordings=tuple(self._provider_recordings),
            retry_keys=tuple(sorted(self._retry_ledger)),
            trust_weights=MappingProxyType(dict(sorted(self._trust_weights.items()))),
            prompt_keys=tuple(sorted(self._prompt_registry)),
            cache_size=len(self.cache_store),
        )


@dataclass(frozen=True)
class PassiveFamilyObservation:
    family_id: str
    observed_count: int
    applied_weight: float
    ignored: bool


class PassiveFamilyGuard:
    """Passive ``p2_shadow``/``price_anchor`` wrapper with zero numeric authority."""

    def __init__(self, effective_permissions: Sequence[str] | None = None) -> None:
        self._permissions = frozenset(effective_permissions or ())
        self.family_id = PASSIVE_FAMILY_ID

    @property
    def members(self) -> tuple[str, ...]:
        return PASSIVE_FAMILY_MEMBERS

    def observe(
        self, forecasts: Mapping[str, float] | None
    ) -> PassiveFamilyObservation:
        signals = dict(forecasts or {})
        for name, value in signals.items():
            if not isinstance(name, str) or not name:
                raise ValueError("passive family forecast keys must be strings")
            _require_finite(value, f"passive forecast[{name}]")
        return PassiveFamilyObservation(
            family_id=PASSIVE_FAMILY_ID,
            observed_count=len(signals),
            applied_weight=0.0,
            ignored=True,
        )

    def authorize_numeric_weight(self, weight: float) -> float:
        value = _require_finite(weight, "passive numeric weight")
        if value != 0.0 and COMMITTEE_CAPABILITY not in self._permissions:
            raise ContractViolation(
                "PASSIVE_FAMILY_UNAUTHORIZED",
                "passive family cannot carry numeric committee influence",
            )
        return 0.0


@dataclass(frozen=True)
class ProposalRejection:
    proposal_id: str
    code: str
    detail: str = ""


@dataclass(frozen=True)
class Committee4BResult:
    cycle_id: str
    final_quantiles_bps: Mapping[int, Mapping[str, float]]
    branches: Mapping[str, Mapping[int, Mapping[str, float]]]
    messages: Mapping[int, PodMessage]
    consumption_records: tuple[ConsumptionRecord, ...]
    rejected_proposals: tuple[ProposalRejection, ...]
    applied_common_cause_ids: tuple[str, ...]
    already_applied_common_causes: tuple[str, ...]
    lock_events: tuple[SafetyEvent, ...]
    workspace_snapshot: WorkspaceSnapshot
    permission_applied: bool
    passive_observation: PassiveFamilyObservation | None
    blind_requests: tuple[BlindPass1Request, ...]
    abstain_reason: str | None

    def quantiles(self, horizon_minutes: int) -> Mapping[str, float] | None:
        return self.final_quantiles_bps.get(horizon_minutes)

    def branch(self, name: str, horizon_minutes: int) -> Mapping[str, float] | None:
        return self.branches.get(name, {}).get(horizon_minutes)

    def message(self, horizon_minutes: int) -> PodMessage | None:
        return self.messages.get(horizon_minutes)


def _aggregate_proposals(
    selected: Sequence[tuple[FactorShiftProposal, Validated4BProposal]],
    *,
    branch: str,
    cycle: CycleSnapshot,
    decision_id: str,
) -> FactorShiftProposal:
    totals = {key: 0.0 for key in ALLOWED_4B_FACTOR_TARGETS}
    evidence: set[str] = set()
    emitted = 0
    consumed = 0
    for proposal, validated in selected:
        emitted = max(emitted, proposal.emitted_epoch)
        consumed = max(consumed, proposal.consumed_epoch)
        evidence.update(validated.incremental_evidence_ids)
        for key in ALLOWED_4B_FACTOR_TARGETS:
            totals[key] += validated.shifts_bps[key] * validated.committee_weight
    nonzero = any(abs(value) > 0.0 for value in totals.values())
    return FactorShiftProposal(
        proposal_id=f"aggregate:{branch}",
        cycle_id=cycle.cycle_id,
        decision_id=decision_id,
        emitted_epoch=emitted,
        consumed_epoch=consumed,
        target_factor="MULTI",
        factor_shifts_bps=totals,
        incremental_evidence_ids=tuple(sorted(evidence)) if nonzero else (),
        branch="catalyst" if branch != BRANCH_CRITIC else "critic",
        committee_weight=1.0,
    )


def _copy_branch(
    result_4a: Trajectory4AResult,
) -> Mapping[int, Mapping[str, float]]:
    return MappingProxyType(
        {
            horizon: dict(values)
            for horizon, values in sorted(result_4a.horizon_quantiles_bps.items())
        }
    )


def _preserved_committee(
    result_4a: Trajectory4AResult,
    cycle: CycleSnapshot,
    workspace: IsolatedCommitteeWorkspace,
    *,
    permission_applied: bool,
    rejected: Sequence[ProposalRejection],
    lock_events: Sequence[SafetyEvent],
    passive: PassiveFamilyObservation | None,
    blind_requests: Sequence[BlindPass1Request],
) -> Committee4BResult:
    quantiles = _copy_branch(result_4a)
    branches = MappingProxyType(
        {name: quantiles for name in COMMITTEE_BRANCHES}
    )
    return Committee4BResult(
        cycle_id=cycle.cycle_id,
        final_quantiles_bps=quantiles,
        branches=branches,
        messages=MappingProxyType(dict(result_4a.messages)),
        consumption_records=tuple(result_4a.consumption_records),
        rejected_proposals=tuple(rejected),
        applied_common_cause_ids=result_4a.applied_common_cause_ids,
        already_applied_common_causes=result_4a.applied_common_cause_ids,
        lock_events=tuple(lock_events),
        workspace_snapshot=workspace.snapshot(),
        permission_applied=permission_applied,
        passive_observation=passive,
        blind_requests=tuple(blind_requests),
        abstain_reason=result_4a.abstain_reason,
    )


def _build_committee_message(
    *,
    cycle: CycleSnapshot,
    decision: DecisionSpec,
    quantiles: Mapping[str, float],
    common_cause_ids: Sequence[str],
    masks: VenueStepMasks | None = None,
    emitted_epoch: int | None = None,
    parent_ids: Sequence[str] = (),
) -> PodMessage:
    from .contracts import AuthorityKey

    tehran_open = masks.tehran_open[0] if masks is not None else True
    herat_open = masks.herat_open[0] if masks is not None else True
    xau_open = masks.xau_open[0] if masks is not None else True
    emitted = decision.origin_close_epoch if emitted_epoch is None else emitted_epoch
    venue_token = lambda open_: "OPEN" if open_ else "CLOSED"
    authority = AuthorityKey(
        source="POD_4B",
        variant="committee",
        model_version="4b-factor-only",
        feature_version="stage3",
        output_kind="FULL_DISTRIBUTION",
        target=TOTAL_TARGET,
        horizon=str(decision.horizon_minutes),
        three_venue_state=(
            f"TEHRAN_{venue_token(tehran_open)}|"
            f"HERAT_{venue_token(herat_open)}|"
            f"XAU_{venue_token(xau_open)}"
        ),
        availability_mask=f"{int(xau_open)}{int(herat_open)}{int(tehran_open)}",
        policy_version="policy-v32-stage3",
    )
    return PodMessage(
        artifact_id=f"4b:{cycle.cycle_id}:{decision.decision_id}",
        cycle_id=cycle.cycle_id,
        decision_id=decision.decision_id,
        authority_key=authority,
        emitted_epoch=emitted,
        first_readable_epoch=emitted,
        expiry_epoch=decision.target_close_epoch,
        model_available=True,
        units="bps",
        validity="VALID",
        support=48,
        output_kind="FULL_DISTRIBUTION",
        target=TOTAL_TARGET,
        predicts_abshodeh_return=True,
        capabilities=resolve_capability_grant(
            ("center",), declared_capabilities=("center",)
        ),
        quantiles_bps=dict(quantiles),
        parent_ids=tuple(parent_ids),
        common_cause_ids=tuple(common_cause_ids),
    )


def _zero_proposal(cycle: CycleSnapshot, decision: DecisionSpec) -> FactorShiftProposal:
    return FactorShiftProposal(
        proposal_id="aggregate:zero",
        cycle_id=cycle.cycle_id,
        decision_id=decision.decision_id,
        emitted_epoch=decision.origin_close_epoch,
        consumed_epoch=decision.origin_close_epoch,
        target_factor="XAU",
        factor_shifts_bps={},
        incremental_evidence_ids=(),
    )


def run_4b_committee(
    *,
    result_4a: Trajectory4AResult,
    cycle: CycleSnapshot,
    decisions: Mapping[int, DecisionSpec],
    proposals: Sequence[FactorShiftProposal] = (),
    capabilities: CapabilityGrant | None = None,
    verified_evidence_registry: Mapping[str, Any] | None = None,
    blind_packets: Sequence[BlindObservationPacket] = (),
    blind_response_fn: Callable[[BlindPass1Request], str] | None = None,
    workspace: IsolatedCommitteeWorkspace | None = None,
    calibrator: CompatibleCalibrator | None = None,
    passive_family_forecasts: Mapping[str, float] | None = None,
    trust_caps: Mapping[str, float] | None = None,
    reopen_z: float | None = None,
    consumer_node: str = "pod_v32.4b",
) -> Committee4BResult:
    """Isolated factor-only committee with paired counterfactual branches."""

    if not isinstance(result_4a, Trajectory4AResult):
        raise TypeError("result_4a must be a Trajectory4AResult")
    if not isinstance(cycle, CycleSnapshot):
        raise TypeError("cycle must be a CycleSnapshot")
    if result_4a.cycle_id != cycle.cycle_id:
        raise ContractViolation(
            "WRONG_CYCLE_REPLAY",
            f"4A cycle {result_4a.cycle_id!r} != {cycle.cycle_id!r}",
        )
    if capabilities is None:
        capabilities = resolve_capability_grant((), declared_capabilities=())
    if not isinstance(capabilities, CapabilityGrant):
        raise TypeError("capabilities must be a CapabilityGrant")
    if verified_evidence_registry is None:
        verified_evidence_registry = {}
    decision_map: dict[int, DecisionSpec] = {}
    for horizon, decision in dict(decisions).items():
        if not isinstance(decision, DecisionSpec):
            raise TypeError("decisions must map to DecisionSpec instances")
        decision.validate_against_cycle(cycle)
        if decision.horizon_minutes != horizon:
            raise ContractViolation(
                "DECISION_HORIZON_MISMATCH", f"key {horizon} != spec horizon"
            )
        decision_map[horizon] = decision
    if not decision_map:
        raise ValueError("at least one decision is required")
    for horizon in result_4a.horizon_quantiles_bps:
        if horizon not in decision_map:
            raise ValueError(f"missing decision for 4A horizon {horizon}")
    if reopen_z is not None:
        reopen_z = _require_finite(reopen_z, "reopen_z")
        if reopen_z < 0.0:
            raise ValueError("reopen_z must be >= 0")

    workspace = workspace or IsolatedCommitteeWorkspace()
    if not isinstance(workspace, IsolatedCommitteeWorkspace):
        raise TypeError("workspace must be an IsolatedCommitteeWorkspace")
    calibrator = calibrator or CompatibleCalibrator()

    if not capabilities.has(COMMITTEE_CAPABILITY):
        rejected = tuple(
            ProposalRejection(item.proposal_id, "COMMITTEE_EXPOSURE_MISSING")
            for item in proposals
        )
        return _preserved_committee(
            result_4a,
            cycle,
            workspace,
            permission_applied=False,
            rejected=rejected,
            lock_events=(),
            passive=None,
            blind_requests=(),
        )

    # ``P0-08``: committee exposure alone can never move a numeric distribution.
    if not capabilities.has("center"):
        rejected = tuple(
            ProposalRejection(item.proposal_id, "CENTER_CAPABILITY_MISSING")
            for item in proposals
        )
        return _preserved_committee(
            result_4a,
            cycle,
            workspace,
            permission_applied=False,
            rejected=rejected,
            lock_events=(),
            passive=None,
            blind_requests=(),
        )

    guard = PassiveFamilyGuard(tuple(sorted(capabilities.effective_permissions)))
    passive = (
        guard.observe(passive_family_forecasts)
        if passive_family_forecasts is not None
        else None
    )

    if result_4a.is_abstained:
        absten_reason = result_4a.abstain_reason or LOCK_CONFLICT_ABSTAIN
        return _preserved_committee(
            result_4a,
            cycle,
            workspace,
            permission_applied=True,
            rejected=tuple(
                ProposalRejection(item.proposal_id, "ABSTAIN_LOCK", absten_reason)
                for item in proposals
            ),
            lock_events=(SafetyEvent(absten_reason, "4A abstain preserved"),),
            passive=passive,
            blind_requests=(),
        )

    for node, cap in dict(trust_caps or {}).items():
        workspace.register_trust(node, cap)

    blind_requests: list[BlindPass1Request] = []
    for packet in blind_packets:
        if not isinstance(packet, BlindObservationPacket):
            raise TypeError("blind_packets must be BlindObservationPacket instances")
        if packet.cycle_id != cycle.cycle_id:
            raise ContractViolation(
                "WRONG_CYCLE_REPLAY",
                f"blind packet cycle {packet.cycle_id!r} != {cycle.cycle_id!r}",
            )
        # ``P1-18``: a blind packet stamped after the information cutoff is a
        # direct future leak into pass-1.
        if packet.as_of_epoch > cycle.information_cutoff_epoch:
            raise ContractViolation(
                "BLIND_FUTURE_PACKET",
                f"packet as_of {packet.as_of_epoch} > cutoff "
                f"{cycle.information_cutoff_epoch}",
            )
        request = build_blind_pass1_request(packet)
        workspace.register_prompt(request)
        blind_requests.append(request)
        first_attempt = workspace.register_retry(f"blind:{request.cache_key}")
        if first_attempt:
            workspace.charge_call()
        cached = workspace.cache_store.lookup(request)
        if cached is None:
            if not first_attempt:
                raise ContractViolation(
                    "CACHE_MISS_ON_RETRY", "retry lost the cached blind response"
                )
            if blind_response_fn is None:
                raise ContractViolation(
                    "BLIND_PROVIDER_MISSING",
                    "no injected blind pass-1 provider (zero real HTTP calls)",
                )
            response = blind_response_fn(request)
            if not isinstance(response, str):
                raise TypeError("blind_response_fn must return a string")
            workspace.record_provider_recording(request.cache_key)
            workspace.cache_store.record(request, response)

    consumption: list[ConsumptionRecord] = []
    for horizon, message in result_4a.messages.items():
        decision = decision_map[horizon]
        consumption.append(
            validate_message_for_decision(
                message,
                decision,
                cycle,
                # ``P0-08``: validation must follow the real readability time.
                consumed_epoch=max(
                    decision.origin_close_epoch, message.first_readable_epoch
                ),
                consumer_node=f"{consumer_node}_input",
            )
        )

    validated_pairs: list[tuple[FactorShiftProposal, Validated4BProposal]] = []
    rejected: list[ProposalRejection] = []
    already_applied: set[str] = set()
    applied_causes: set[str] = set(result_4a.applied_common_cause_ids)
    used_evidence: set[str] = set()
    seen_in_call: set[str] = set()

    def _with_live_trust(
        proposal: FactorShiftProposal, raw: Validated4BProposal
    ) -> Validated4BProposal:
        # ``P0-08``: re-evaluate the live workspace weight on every replay so a
        # decayed-trust node can never keep a stale committee multiplier.
        trust_mult = workspace.effective_weight_for(
            proposal.proposal_id, proposal.branch
        )
        effective_weight = raw.committee_weight * trust_mult
        return Validated4BProposal(
            proposal_id=raw.proposal_id,
            shifts_bps=raw.shifts_bps,
            incremental_evidence_ids=raw.incremental_evidence_ids,
            common_cause_id=raw.common_cause_id,
            branch=raw.branch,
            committee_weight=effective_weight,
            is_nonzero=raw.is_nonzero and effective_weight > 0.0,
        )

    def _record_acceptance(
        proposal: FactorShiftProposal, validated: Validated4BProposal
    ) -> None:
        validated_pairs.append((proposal, validated))
        if validated.common_cause_id is not None:
            if validated.common_cause_id in result_4a.applied_common_cause_ids:
                already_applied.add(validated.common_cause_id)
            applied_causes.add(validated.common_cause_id)
        consumption.append(
            ConsumptionRecord(
                consumer_node=consumer_node,
                artifact_id=proposal.proposal_id,
                cycle_id=cycle.cycle_id,
                decision_id=proposal.decision_id,
                consumed_epoch=proposal.consumed_epoch,
                consumed_capabilities=frozenset({COMMITTEE_CAPABILITY}),
                effect_summary={
                    "branch": proposal.branch,
                    "committee_weight": proposal.committee_weight,
                    "factor_shifts_bps": dict(proposal.normalized_shifts()),
                },
            )
        )

    for proposal in proposals:
        if not isinstance(proposal, FactorShiftProposal):
            raise TypeError("proposals must be FactorShiftProposal instances")
        if proposal.proposal_id in seen_in_call:
            # Duplicate occurrence inside one call: keep only the first.
            continue
        seen_in_call.add(proposal.proposal_id)
        if not workspace.register_retry(
            f"proposal:{cycle.cycle_id}:{proposal.proposal_id}"
        ):
            stored = workspace.accepted_proposal(cycle.cycle_id, proposal.proposal_id)
            if stored is None:
                continue
            stored_proposal, raw_validated = stored
            used_evidence.update(raw_validated.incremental_evidence_ids)
            _record_acceptance(
                stored_proposal, _with_live_trust(stored_proposal, raw_validated)
            )
            continue
        workspace.charge_call()
        try:
            raw_validated = validate_4b_proposal(
                proposal,
                cycle=cycle,
                decisions=decision_map,
                verified_evidence_registry=verified_evidence_registry,
            )
        except ContractViolation as exc:
            rejected.append(
                ProposalRejection(proposal.proposal_id, exc.code, exc.detail)
            )
            continue
        validated = _with_live_trust(proposal, raw_validated)
        if validated.is_nonzero:
            # ``P0-08``: incremental evidence may fund exactly one accepted
            # proposal per cycle (including across separate committee calls); a
            # later proposal reusing only consumed evidence is rejected.
            prior_consumed = workspace.consumed_evidence(cycle.cycle_id)
            fresh = [
                evidence_id
                for evidence_id in validated.incremental_evidence_ids
                if evidence_id not in used_evidence
                and evidence_id not in prior_consumed
            ]
            if not fresh:
                rejected.append(
                    ProposalRejection(
                        proposal.proposal_id, "DUPLICATE_INCREMENTAL_EVIDENCE"
                    )
                )
                continue
            used_evidence.update(validated.incremental_evidence_ids)
            workspace.record_consumed_evidence(
                cycle.cycle_id, validated.incremental_evidence_ids
            )
        workspace.remember_accepted(cycle.cycle_id, proposal, raw_validated)
        _record_acceptance(proposal, validated)

    decision_list = sorted(decision_map)
    anchor_decision = decision_map[decision_list[0]]

    def branch_quantiles(
        selected: Sequence[tuple[FactorShiftProposal, Validated4BProposal]],
        branch: str,
        *,
        enforce_caps: bool = True,
    ):
        if not selected:
            synthetic = _zero_proposal(cycle, anchor_decision)
        else:
            synthetic = _aggregate_proposals(
                selected,
                branch=branch,
                cycle=cycle,
                decision_id=selected[0][0].decision_id,
            )
        return recompose_4b_factor_only(
            result_4a,
            synthetic,
            cycle=cycle,
            decisions=decision_map,
            verified_evidence_registry=verified_evidence_registry,
            calibrator=calibrator,
            enforce_collective_caps=enforce_caps,
        )

    catalyst_selected = [
        pair for pair in validated_pairs if pair[1].branch == "catalyst"
    ]
    critic_selected = [pair for pair in validated_pairs if pair[1].branch == "critic"]
    base_quantiles = _copy_branch(result_4a)
    catalyst_result = branch_quantiles(catalyst_selected, BRANCH_CATALYST)
    critic_result = branch_quantiles(critic_selected, BRANCH_CRITIC)
    no_arbiter_result = branch_quantiles(
        validated_pairs, BRANCH_NO_ARBITER, enforce_caps=False
    )
    final_result = branch_quantiles(validated_pairs, BRANCH_FINAL)
    branches: dict[str, Mapping[int, Mapping[str, float]]] = {
        BRANCH_QUANT_CORE_4A: base_quantiles,
        BRANCH_CATALYST: catalyst_result.horizon_quantiles_bps,
        BRANCH_CRITIC: critic_result.horizon_quantiles_bps,
        BRANCH_NO_ARBITER: no_arbiter_result.horizon_quantiles_bps,
        BRANCH_FINAL: final_result.horizon_quantiles_bps,
    }

    final_quantiles: dict[int, Mapping[str, float]] = {
        horizon: dict(values)
        for horizon, values in final_result.horizon_quantiles_bps.items()
    }
    lock_events: list[SafetyEvent] = []
    if reopen_z is not None and result_4a.ensemble is not None:
        if result_4a.ensemble.masks.any_reopen:
            recomp_ensemble = final_result.ensemble or result_4a.ensemble
            for horizon in sorted(final_quantiles):
                sigma = (
                    recomp_ensemble.horizon(horizon).sigma_bps
                    * result_4a.widening_factor
                )
                if abs(final_quantiles[horizon]["P50"]) < reopen_z * sigma:
                    final_quantiles[horizon] = dict(
                        result_4a.horizon_quantiles_bps[horizon]
                    )
                    lock_events.append(
                        SafetyEvent(
                            LOCK_REOPEN_GAP_GUARD,
                            f"{horizon}m median below {reopen_z} sigma; 4A preserved",
                        )
                    )
            branches[BRANCH_FINAL] = MappingProxyType(
                {horizon: dict(values) for horizon, values in final_quantiles.items()}
            )
    branches = MappingProxyType(dict(branches))

    messages: dict[int, PodMessage] = {}
    ensemble_masks = result_4a.ensemble.masks if result_4a.ensemble is not None else None
    input_readables = [
        message.first_readable_epoch for message in result_4a.messages.values()
    ]
    proposal_consumed = [
        proposal.consumed_epoch for proposal, _ in validated_pairs
    ]
    for horizon in sorted(final_quantiles):
        decision = decision_map[horizon]
        # ``P0-08``: the 4B message may not be readable before any input it
        # actually consumed, and never after the decision deadline.
        emitted = min(
            decision.decision_deadline_epoch,
            max([decision.origin_close_epoch, *input_readables, *proposal_consumed]),
        )
        parent = (
            (result_4a.messages[horizon].artifact_id,)
            if horizon in result_4a.messages
            else ()
        )
        message = _build_committee_message(
            cycle=cycle,
            decision=decision,
            quantiles=final_quantiles[horizon],
            common_cause_ids=tuple(sorted(applied_causes)),
            masks=ensemble_masks,
            emitted_epoch=emitted,
            parent_ids=parent,
        )
        consumption.append(
            validate_message_for_decision(
                message,
                decision,
                cycle,
                consumed_epoch=max(
                    decision.origin_close_epoch, message.first_readable_epoch
                ),
                consumer_node=f"{consumer_node}_selfcheck",
            )
        )
        messages[horizon] = message

    return Committee4BResult(
        cycle_id=cycle.cycle_id,
        final_quantiles_bps=MappingProxyType(
            dict(sorted(final_quantiles.items()))
        ),
        branches=branches,
        messages=MappingProxyType(dict(sorted(messages.items()))),
        consumption_records=tuple(consumption),
        rejected_proposals=tuple(rejected),
        applied_common_cause_ids=tuple(sorted(applied_causes)),
        already_applied_common_causes=tuple(sorted(already_applied)),
        lock_events=tuple(lock_events),
        workspace_snapshot=workspace.snapshot(),
        permission_applied=True,
        passive_observation=passive,
        blind_requests=tuple(blind_requests),
        abstain_reason=result_4a.abstain_reason,
    )
