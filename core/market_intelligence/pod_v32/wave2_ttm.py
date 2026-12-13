"""Stage 4 ``granite_ttm`` 240m challenger with a hard 12-step prefix freeze.

Pure Python standard library only.  The challenger is strictly intraday: it may
never touch ``30m``/``60m`` and may never mutate the first twelve ``5m`` steps
(``0..60m``) of a ``4A`` trajectory.  It reuses the Stage 3 ``4A`` simulator
(:mod:`sim_4a`) and the factor-only ``4B`` committee (:mod:`arb_4b`) instead of
re-deriving any physics.

Four matched cells are compared on one shared latent grid:

* ``A`` -- base, no TTM, no 4B
* ``B`` -- base, no TTM, +4B
* ``C`` -- 240m TTM, no 4B
* ``D`` -- 240m TTM, +4B

``INTRADAY`` freezes ``steps 0..11``/``30m``/``60m`` while ``OVERNIGHT`` zeroes
TTM entirely so ``A == C`` and ``B == D`` bit-for-bit across all 48 steps.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
import dataclasses
from dataclasses import dataclass
import math
from types import MappingProxyType
from typing import Any

from .arb_4b import (
    BRANCH_FINAL,
    Committee4BResult,
    FactorShiftProposal,
    recompose_4b_factor_only,
    run_4b_committee,
    validate_4b_proposal,
)
from .contracts import (
    AuthorityKey,
    CapabilityGrant,
    ContractViolation,
    CycleSnapshot,
    DecisionSpec,
    HORIZONS_MINUTES,
    PodMessage,
    QUANTILE_KEYS,
    TOTAL_TARGET,
    resolve_capability_grant,
    validate_quantiles,
)
from .sim_4a import (
    HORIZON_STEP_INDEX,
    STEP_SECONDS,
    STEPS_PER_TRAJECTORY,
    FactorShift,
    LatentInnovations,
    Trajectory4AResult,
    TrajectoryEnsemble,
    VenueStepMasks,
    run_4a_trajectory_cycle,
    simulate_trajectory_ensemble,
    validate_trajectory_ensemble,
)

TTM_ALLOWED_HORIZON = 240
TTM_FROZEN_PREFIX_STEPS = 12
TTM_FROZEN_PREFIX_MINUTES = 60
TTM_CONTINUATION_START_STEP = TTM_FROZEN_PREFIX_STEPS

TTM_MODE_TERMINAL_STANDALONE = "TERMINAL_STANDALONE"
TTM_MODE_POST60_CONTINUATION = "POST60_CONTINUATION"
TTM_MODES = (TTM_MODE_TERMINAL_STANDALONE, TTM_MODE_POST60_CONTINUATION)

TTM_SESSION_INTRADAY = "INTRADAY"
TTM_SESSION_OVERNIGHT = "OVERNIGHT"
TTM_SESSION_STATES = (TTM_SESSION_INTRADAY, TTM_SESSION_OVERNIGHT)

TTM_FORBIDDEN_SHORT_HORIZONS = (30, 60)
TTM_LOCAL_FACTOR_CHANNELS = ("BUBBLE", "HERAT", "XAU")

PREFIX_FORBIDDEN_REASON = "TTM_PREFIX_LEAKAGE"
FORBIDDEN_LIFT_BENCHMARK = "LEGACY_VS_ZERO_CHANGE"
MATCHED_LIFT_BASELINE = "MATCHED_NO_CAPABILITY"
# ``P1-23``: only a real matched ablation may be reported as incremental lift.
ALLOWED_LIFT_BASELINES = frozenset(
    {MATCHED_LIFT_BASELINE, "CELL_A_VS_CELL_C", "CELL_B_VS_CELL_D"}
)
POLICY_VERSION = "policy-v32-stage4"

_STEP_GRID_FIELDS = (
    "r_x_bps",
    "r_h_bps",
    "eps_b_bps",
    "delta_b_bps",
    "r_a_bps",
    "cumulative_r_x_bps",
    "cumulative_r_h_bps",
    "cumulative_bubble_bps",
    "cumulative_r_a_bps",
    "a_direct_toman",
    "a_independent_toman",
)
_STEP_ARRAY_FIELDS = (
    "jensen_centering_bps",
    "step_variance_bps2",
    "prob_max_up_hit",
    "prob_max_down_hit",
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


@dataclass(frozen=True)
class TtmChallengerConfig:
    """Frozen ``granite_ttm`` request: intraday-only, 240m-only, prefix-frozen."""

    enabled: bool
    session_state: str
    mode: str
    horizon_minutes: int
    shift_240m_bps: float
    horizon_30m_bps: float = 0.0
    horizon_60m_bps: float = 0.0
    nested_legacy_ttm_active: bool = False
    early_scale_delta: float = 0.0
    early_policy_override: str | None = None
    early_committee_shift_bps: float = 0.0
    target_factor: str = "BUBBLE"

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise TypeError("enabled must be a bool")
        if self.session_state not in TTM_SESSION_STATES:
            raise ValueError(f"session_state must be one of {TTM_SESSION_STATES}")
        if self.mode not in TTM_MODES:
            raise ValueError(f"mode must be one of {TTM_MODES}")
        _require_int(self.horizon_minutes, "horizon_minutes")
        if self.horizon_minutes not in (30, 60, 240):
            raise ValueError("horizon_minutes must be 30, 60 or 240")
        object.__setattr__(
            self, "shift_240m_bps", _require_finite(self.shift_240m_bps, "shift_240m_bps")
        )
        for name in (
            "horizon_30m_bps",
            "horizon_60m_bps",
            "early_scale_delta",
            "early_committee_shift_bps",
        ):
            object.__setattr__(
                self, name, _require_finite(getattr(self, name), name)
            )
        if not isinstance(self.nested_legacy_ttm_active, bool):
            raise TypeError("nested_legacy_ttm_active must be a bool")
        if self.early_policy_override is not None and (
            not isinstance(self.early_policy_override, str)
            or not self.early_policy_override
        ):
            raise ValueError("early_policy_override must be None or a non-empty string")
        target = self.target_factor.upper()
        if target not in TTM_LOCAL_FACTOR_CHANNELS:
            raise ValueError(f"target_factor must be one of {TTM_LOCAL_FACTOR_CHANNELS}")
        object.__setattr__(self, "target_factor", target)


def validate_ttm_request(config: TtmChallengerConfig) -> TtmChallengerConfig:
    """Fail-closed ban on short horizons and early-parameter mutation."""

    if not isinstance(config, TtmChallengerConfig):
        raise TypeError("config must be a TtmChallengerConfig")
    if (
        config.horizon_30m_bps != 0.0
        or config.horizon_60m_bps != 0.0
        or config.horizon_minutes in TTM_FORBIDDEN_SHORT_HORIZONS
        or config.nested_legacy_ttm_active is True
    ):
        raise ContractViolation(
            "TTM_FORBIDDEN_SHORT_HORIZON",
            "granite_ttm is 240m-intraday only; 30m/60m and legacy nesting are banned",
        )
    if (
        config.early_scale_delta != 0.0
        or config.early_policy_override is not None
        or config.early_committee_shift_bps != 0.0
    ):
        raise ContractViolation(
            "TTM_EARLY_PARAMETER_MUTATION",
            "TTM may not mutate early scale/policy/committee parameters",
        )
    return config


def _channel_innovations(
    innovations: LatentInnovations, factor: str
) -> tuple[tuple[float, ...], ...]:
    if factor == "BUBBLE":
        return innovations.eps_b_bps
    if factor == "HERAT":
        return innovations.r_h_bps
    if factor == "XAU":
        return innovations.r_x_bps
    raise ValueError(f"unknown factor {factor!r}")


def _channel_mask(masks: VenueStepMasks, factor: str) -> tuple[bool, ...]:
    if factor == "BUBBLE":
        return masks.tehran_open
    if factor == "HERAT":
        return masks.herat_open
    if factor == "XAU":
        return masks.xau_open
    raise ValueError(f"unknown factor {factor!r}")

def build_post60_continuation_innovations(
    baseline_innovations: LatentInnovations,
    *,
    config: TtmChallengerConfig,
    masks: VenueStepMasks,
) -> LatentInnovations:
    """Add the 240m TTM shift only on open post-60 continuation steps."""

    if not isinstance(baseline_innovations, LatentInnovations):
        raise TypeError("baseline_innovations must be LatentInnovations")
    if not isinstance(masks, VenueStepMasks):
        raise TypeError("masks must be VenueStepMasks")
    validate_ttm_request(config)
    if not config.enabled or config.session_state == TTM_SESSION_OVERNIGHT:
        # TTM is strictly zeroed outside the intraday session.
        return baseline_innovations
    factor = config.target_factor
    open_mask = _channel_mask(masks, factor)
    open_steps = [
        step
        for step in range(TTM_CONTINUATION_START_STEP, STEPS_PER_TRAJECTORY)
        if open_mask[step]
    ]
    if not open_steps:
        # No open continuation step -> the shift is exactly zero.
        return baseline_innovations
    channel = _channel_innovations(baseline_innovations, factor)
    # ``P2-12``: the two modes are numerically distinct, not aliases.
    if config.mode == TTM_MODE_POST60_CONTINUATION:
        rate = config.shift_240m_bps / float(len(open_steps))
        applied_steps: tuple[int, ...] = tuple(open_steps)
        shifted_rows: list[tuple[float, ...]] = []
        for row in channel:
            new_row = list(row[:TTM_FROZEN_PREFIX_STEPS])
            for step in range(TTM_FROZEN_PREFIX_STEPS, STEPS_PER_TRAJECTORY):
                value = row[step]
                if open_mask[step]:
                    value = value + rate
                new_row.append(value)
            shifted_rows.append(tuple(new_row))
        per_step_bps = rate
    elif config.mode == TTM_MODE_TERMINAL_STANDALONE:
        # Leave intermediate steps ``0..terminal-1`` bit-for-bit identical to the
        # baseline and apply the full shift only on the terminal open bar.
        terminal_step = open_steps[-1]
        applied_steps = (terminal_step,)
        shifted_rows = []
        for row in channel:
            new_row = list(row)
            new_row[terminal_step] = row[terminal_step] + config.shift_240m_bps
            shifted_rows.append(tuple(new_row))
        per_step_bps = config.shift_240m_bps
    else:  # pragma: no cover - validate_ttm_request already enforces the mode set
        raise ValueError(f"unknown TTM mode {config.mode!r}")
    shifted = tuple(shifted_rows)
    payload = {
        "r_x_bps": baseline_innovations.r_x_bps,
        "r_h_bps": baseline_innovations.r_h_bps,
        "eps_b_bps": baseline_innovations.eps_b_bps,
    }
    payload[{"BUBBLE": "eps_b_bps", "HERAT": "r_h_bps", "XAU": "r_x_bps"}[factor]] = (
        shifted
    )
    provenance = dict(baseline_innovations.provenance)
    provenance.update(
        {
            "ttm_factor": factor,
            "ttm_mode": config.mode,
            "ttm_session_state": config.session_state,
            "ttm_applied_steps": applied_steps,
            "ttm_open_continuation_steps": len(applied_steps),
            "ttm_per_step_bps": per_step_bps,
        }
    )
    return LatentInnovations(
        r_x_bps=payload["r_x_bps"],
        r_h_bps=payload["r_h_bps"],
        eps_b_bps=payload["eps_b_bps"],
        generator_mode=baseline_innovations.generator_mode,
        provenance=provenance,
    )


# Backwards/forwards friendly alias used by the Wave-2 challenger family.
build_ttm_innovations = build_post60_continuation_innovations


def simulate_ttm_continuation(
    *,
    origin,
    masks: VenueStepMasks,
    curve,
    baseline_innovations: LatentInnovations,
    config: TtmChallengerConfig,
    cycle_id: str,
    factor_shift: FactorShift | None = None,
    barrier_upper_bps: float = 50.0,
    barrier_lower_bps: float = -50.0,
) -> TrajectoryEnsemble:
    """Simulate the TTM continuation ensemble and validate it fail-closed."""

    innovations = build_post60_continuation_innovations(
        baseline_innovations, config=config, masks=masks
    )
    ensemble = simulate_trajectory_ensemble(
        origin,
        masks,
        curve,
        innovations,
        cycle_id=cycle_id,
        factor_shift=factor_shift,
        barrier_upper_bps=barrier_upper_bps,
        barrier_lower_bps=barrier_lower_bps,
    )
    validate_trajectory_ensemble(ensemble)
    return ensemble


def apply_naive_backward_spread(
    baseline_innovations: LatentInnovations, shift_48m_bps: float
) -> LatentInnovations:
    """Deliberately wrong ``+6/+12/+48`` backward spread used to prove the freeze."""

    if not isinstance(baseline_innovations, LatentInnovations):
        raise TypeError("baseline_innovations must be LatentInnovations")
    shift = _require_finite(shift_48m_bps, "shift_48m_bps")
    per_step = shift / float(STEPS_PER_TRAJECTORY)
    rows: list[tuple[float, ...]] = []
    for row in baseline_innovations.eps_b_bps:
        spread = [row[step] + per_step for step in range(STEPS_PER_TRAJECTORY)]
        rows.append(tuple(spread))
    return LatentInnovations(
        r_x_bps=baseline_innovations.r_x_bps,
        r_h_bps=baseline_innovations.r_h_bps,
        eps_b_bps=tuple(rows),
        generator_mode=baseline_innovations.generator_mode,
        provenance=dict(baseline_innovations.provenance),
    )


def _prefix_mismatches(
    baseline: TrajectoryEnsemble,
    candidate: TrajectoryEnsemble,
    *,
    steps: int,
    check_horizons: bool = True,
) -> list[str]:
    problems: list[str] = []
    if not isinstance(baseline, TrajectoryEnsemble):
        raise TypeError("baseline must be a TrajectoryEnsemble")
    if not isinstance(candidate, TrajectoryEnsemble):
        raise TypeError("candidate must be a TrajectoryEnsemble")
    if baseline.n_paths != candidate.n_paths:
        problems.append(f"path_count {baseline.n_paths}!={candidate.n_paths}")
    if baseline.n_steps != candidate.n_steps:
        problems.append(f"step_count {baseline.n_steps}!={candidate.n_steps}")
    n_paths = min(baseline.n_paths, candidate.n_paths)
    for name in _STEP_GRID_FIELDS:
        grid_a = getattr(baseline, name)
        grid_b = getattr(candidate, name)
        for path in range(n_paths):
            for step in range(steps):
                if grid_a[path][step] != grid_b[path][step]:
                    problems.append(
                        f"{name}[{path}][{step}] "
                        f"{grid_a[path][step]!r}!={grid_b[path][step]!r}"
                    )
                    return problems
    for name in _STEP_ARRAY_FIELDS:
        array_a = getattr(baseline, name)
        array_b = getattr(candidate, name)
        for step in range(steps):
            if array_a[step] != array_b[step]:
                problems.append(
                    f"{name}[{step}] {array_a[step]!r}!={array_b[step]!r}"
                )
                return problems
    for step in range(steps):
        qa = baseline.step_quantiles_bps[step]
        qb = candidate.step_quantiles_bps[step]
        for key in QUANTILE_KEYS:
            if qa[key] != qb[key]:
                problems.append(
                    f"step_quantiles_bps[{step}][{key}] {qa[key]!r}!={qb[key]!r}"
                )
                return problems
    if check_horizons:
        for horizon in (30, 60):
            summary_a = baseline.horizon(horizon)
            summary_b = candidate.horizon(horizon)
            for attr in ("p50_bps", "sigma_bps", "variance_bps2"):
                value_a = getattr(summary_a, attr)
                value_b = getattr(summary_b, attr)
                if value_a != value_b:
                    problems.append(
                        f"horizon({horizon}).{attr} {value_a!r}!={value_b!r}"
                    )
                    return problems
            for key in QUANTILE_KEYS:
                if summary_a.quantiles_bps[key] != summary_b.quantiles_bps[key]:
                    problems.append(
                        f"horizon({horizon}).{key} mismatch"
                    )
                    return problems
    return problems


def assert_ttm_prefix_frozen(
    baseline_ensemble: TrajectoryEnsemble,
    candidate_ensemble: TrajectoryEnsemble,
) -> None:
    """Bit-for-bit freeze of ``steps 0..11``, ``30m`` and ``60m``."""

    problems = _prefix_mismatches(
        baseline_ensemble,
        candidate_ensemble,
        steps=TTM_FROZEN_PREFIX_STEPS,
        check_horizons=True,
    )
    if problems:
        raise ContractViolation(PREFIX_FORBIDDEN_REASON, problems[0])


def assert_ensembles_identical(
    baseline_ensemble: TrajectoryEnsemble, candidate_ensemble: TrajectoryEnsemble
) -> None:
    """Bit-for-bit equality across all 48 steps and all horizons."""

    problems = _prefix_mismatches(
        baseline_ensemble,
        candidate_ensemble,
        steps=STEPS_PER_TRAJECTORY,
        check_horizons=True,
    )
    if problems:
        raise ContractViolation(PREFIX_FORBIDDEN_REASON, problems[0])
    for horizon in HORIZONS_MINUTES:
        summary_a = baseline_ensemble.horizon(horizon)
        summary_b = candidate_ensemble.horizon(horizon)
        for attr in ("p50_bps", "sigma_bps", "variance_bps2"):
            if getattr(summary_a, attr) != getattr(summary_b, attr):
                raise ContractViolation(
                    PREFIX_FORBIDDEN_REASON, f"horizon({horizon}).{attr} mismatch"
                )
        if dict(summary_a.quantiles_bps) != dict(summary_b.quantiles_bps):
            raise ContractViolation(
                PREFIX_FORBIDDEN_REASON, f"horizon({horizon}) quantiles mismatch"
            )

@dataclass(frozen=True)
class TtmCellResult:
    """One matched four-cell result (ensemble, quantiles, optional committee)."""

    name: str
    ensemble: TrajectoryEnsemble
    quantiles_bps: Mapping[int, Mapping[str, float]]
    committee: Committee4BResult | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name:
            raise ValueError("name must be a non-empty string")
        if not isinstance(self.ensemble, TrajectoryEnsemble):
            raise TypeError("ensemble must be a TrajectoryEnsemble")
        frozen: dict[int, Mapping[str, float]] = {}
        for horizon, values in dict(self.quantiles_bps).items():
            validated = validate_quantiles(values)
            if validated is None:
                raise ValueError("cell quantiles may not be None")
            frozen[int(horizon)] = MappingProxyType(dict(validated))
        object.__setattr__(
            self, "quantiles_bps", MappingProxyType(dict(sorted(frozen.items())))
        )
        if self.committee is not None:
            # ``P1-22``: one cell has one canonical result; the attached
            # committee must agree at every horizon or the cell is invalid.
            for horizon, values in self.quantiles_bps.items():
                committee_values = self.committee.final_quantiles_bps.get(horizon)
                if committee_values is None or dict(committee_values) != dict(values):
                    raise ContractViolation(
                        "CELL_COMMITTEE_MISMATCH",
                        f"cell {self.name!r} horizon {horizon}m committee quantiles "
                        "diverge from the canonical cell result",
                    )


@dataclass(frozen=True)
class TtmFourCellResult:
    """Frozen four-cell comparison plus its performed freeze assertions."""

    session_state: str
    cell_a: TtmCellResult
    cell_b: TtmCellResult
    cell_c: TtmCellResult
    cell_d: TtmCellResult
    prefix_frozen_a_vs_c: bool
    prefix_frozen_b_vs_d: bool
    overnight_exact: bool

    def cell(self, name: str) -> TtmCellResult:
        mapping = {"A": self.cell_a, "B": self.cell_b, "C": self.cell_c, "D": self.cell_d}
        try:
            return mapping[name.upper()]
        except KeyError as exc:
            raise KeyError(f"unknown cell {name!r}") from exc


def _factor_message(venue: str, horizon: int, decision: DecisionSpec) -> PodMessage:
    target = {
        "XAU": "xau_ret",
        "HERAT": "herat_ret",
        "BUBBLE": "bubble_delta",
    }[venue]
    authority = AuthorityKey(
        source=venue,
        variant="stage4-ttm",
        model_version="factor",
        feature_version="stage4",
        output_kind="FACT",
        target=target,
        horizon=str(horizon),
        three_venue_state="TEHRAN_OPEN|HERAT_OPEN|XAU_OPEN",
        availability_mask="111",
        policy_version=POLICY_VERSION,
    )
    return PodMessage(
        artifact_id=f"ttm-{venue}-{horizon}",
        cycle_id=decision.cycle_id,
        decision_id=decision.decision_id,
        authority_key=authority,
        emitted_epoch=decision.origin_close_epoch,
        first_readable_epoch=decision.origin_close_epoch,
        expiry_epoch=decision.target_close_epoch + 60,
        model_available=True,
        units="bps",
        validity="VALID",
        support=6,
        output_kind="FACT",
        target=target,
        predicts_abshodeh_return=False,
        capabilities=resolve_capability_grant(
            ("center",), declared_capabilities=("center",)
        ),
        quantiles_bps=None,
    )


def _factor_messages(
    cycle: CycleSnapshot, decisions: Mapping[int, DecisionSpec]
) -> dict[tuple[str, int], PodMessage]:
    return {
        (venue, horizon): _factor_message(venue, horizon, decisions[horizon])
        for venue in ("XAU", "HERAT", "BUBBLE")
        for horizon in decisions
    }


def _aggregate_4b_shift(
    proposals: Sequence[FactorShiftProposal],
    *,
    cycle: CycleSnapshot,
    decisions: Mapping[int, DecisionSpec],
    registry: Mapping[str, Any],
) -> tuple[dict[str, float], tuple[str, ...]]:
    totals = {key: 0.0 for key in ("XAU", "HERAT", "BUBBLE")}
    evidence: set[str] = set()
    for proposal in proposals:
        validated = validate_4b_proposal(
            proposal,
            cycle=cycle,
            decisions=decisions,
            verified_evidence_registry=registry,
        )
        for key in totals:
            totals[key] += validated.shifts_bps[key] * validated.committee_weight
        evidence.update(validated.incremental_evidence_ids)
    return totals, tuple(sorted(evidence))


def run_ttm_four_cell_comparison(
    *,
    cycle: CycleSnapshot,
    decisions: Mapping[int, DecisionSpec],
    origin,
    masks: VenueStepMasks,
    curve,
    baseline_innovations: LatentInnovations,
    config: TtmChallengerConfig,
    capabilities: CapabilityGrant | None = None,
    verified_evidence_registry: Mapping[str, Any] | None = None,
    proposals: Sequence[FactorShiftProposal] = (),
    barrier_upper_bps: float = 50.0,
    barrier_lower_bps: float = -50.0,
) -> TtmFourCellResult:
    """Run matched cells ``A``/``B``/``C``/``D`` on one shared latent grid."""

    validate_ttm_request(config)
    if capabilities is None:
        capabilities = resolve_capability_grant((), declared_capabilities=())
    if not isinstance(capabilities, CapabilityGrant):
        raise TypeError("capabilities must be a CapabilityGrant")
    registry = dict(verified_evidence_registry or {})
    messages = _factor_messages(cycle, decisions)

    def run_cell(
        innovations: LatentInnovations, suffix: str
    ) -> Trajectory4AResult:
        return run_4a_trajectory_cycle(
            cycle=cycle,
            decisions=decisions,
            origin=origin,
            masks=masks,
            curve=curve,
            innovations=innovations,
            messages=messages,
            barrier_upper_bps=barrier_upper_bps,
            barrier_lower_bps=barrier_lower_bps,
        )

    result_a = run_cell(baseline_innovations, "a")
    ttm_innovations = build_post60_continuation_innovations(
        baseline_innovations, config=config, masks=masks
    )
    result_c = run_cell(ttm_innovations, "c")
    if result_a.ensemble is None or result_c.ensemble is None:
        raise ContractViolation("EMPTY_TRAJECTORY", "4A produced no ensemble")

    has_committee = capabilities.has("committee_exposure")
    active_proposals = tuple(proposals) if has_committee else ()
    # ``P1-22``: run the base committee first, then fold only the accepted
    # proposals into the canonical cell B so B and its committee cannot diverge.
    committee_b_raw = run_4b_committee(
        result_4a=result_a,
        cycle=cycle,
        decisions=decisions,
        proposals=active_proposals,
        capabilities=capabilities,
        verified_evidence_registry=registry,
    )
    rejected_ids = {
        item.proposal_id for item in committee_b_raw.rejected_proposals
    }
    accepted_proposals: list[FactorShiftProposal] = []
    seen_proposal_ids: set[str] = set()
    for proposal in active_proposals:
        if (
            proposal.proposal_id in rejected_ids
            or proposal.proposal_id in seen_proposal_ids
        ):
            continue
        seen_proposal_ids.add(proposal.proposal_id)
        accepted_proposals.append(proposal)
    totals, evidence = _aggregate_4b_shift(
        accepted_proposals, cycle=cycle, decisions=decisions, registry=registry
    )
    nonzero = any(abs(value) > 0.0 for value in totals.values())
    anchor = decisions[sorted(decisions)[0]]
    aggregate = FactorShiftProposal(
        proposal_id="ttm:aggregate",
        cycle_id=cycle.cycle_id,
        decision_id=anchor.decision_id,
        emitted_epoch=anchor.origin_close_epoch,
        consumed_epoch=anchor.origin_close_epoch,
        target_factor="MULTI",
        factor_shifts_bps=dict(totals) if nonzero else {},
        incremental_evidence_ids=evidence if nonzero else (),
        branch="catalyst",
        committee_weight=1.0,
    )
    recomposed_b = recompose_4b_factor_only(
        result_a,
        aggregate,
        cycle=cycle,
        decisions=decisions,
        verified_evidence_registry=registry,
        enforce_collective_caps=True,
    )
    if recomposed_b.ensemble is None:
        raise ContractViolation("EMPTY_TRAJECTORY", "4B recomposition lost the ensemble")
    base_eff = recomposed_b.effective_shift_bps
    late_only_cap = 45.0
    p50_c_240 = result_c.ensemble.horizon(240).p50_bps

    def _d_ensemble_for(late_scale: float) -> TrajectoryEnsemble:
        rate_x_early = base_eff["XAU"] / float(STEPS_PER_TRAJECTORY)
        rate_h_early = base_eff["HERAT"] / float(STEPS_PER_TRAJECTORY)
        rate_b_early = base_eff["BUBBLE"] / float(STEPS_PER_TRAJECTORY)
        rate_x_late = rate_x_early * late_scale
        rate_h_late = rate_h_early * late_scale
        rate_b_late = rate_b_early * late_scale

        def _apply(rows, early_r, late_r):
            out = []
            for row in rows:
                new_row = [row[s] + early_r for s in range(TTM_FROZEN_PREFIX_STEPS)]
                new_row.extend(
                    row[s] + late_r
                    for s in range(TTM_FROZEN_PREFIX_STEPS, STEPS_PER_TRAJECTORY)
                )
                out.append(tuple(new_row))
            return tuple(out)

        shifted_d_inn = LatentInnovations(
            r_x_bps=_apply(ttm_innovations.r_x_bps, rate_x_early, rate_x_late),
            r_h_bps=_apply(ttm_innovations.r_h_bps, rate_h_early, rate_h_late),
            eps_b_bps=_apply(ttm_innovations.eps_b_bps, rate_b_early, rate_b_late),
            generator_mode=ttm_innovations.generator_mode,
            provenance=dict(ttm_innovations.provenance),
        )
        ens = simulate_trajectory_ensemble(
            origin,
            masks,
            curve,
            shifted_d_inn,
            cycle_id=cycle.cycle_id,
            factor_shift=FactorShift(),
            barrier_upper_bps=barrier_upper_bps,
            barrier_lower_bps=barrier_lower_bps,
        )
        validate_trajectory_ensemble(ens)
        return ens

    if all(abs(base_eff[k]) == 0.0 for k in ("XAU", "HERAT", "BUBBLE")):
        d_ensemble = result_c.ensemble
    else:
        d_ensemble = _d_ensemble_for(1.0)
        if abs(d_ensemble.horizon(240).p50_bps - p50_c_240) > late_only_cap + 1e-9:
            low, high = 0.0, 1.0
            for _ in range(48):
                mid = 0.5 * (low + high)
                cand = _d_ensemble_for(mid)
                if abs(cand.horizon(240).p50_bps - p50_c_240) > late_only_cap + 1e-9:
                    high = mid
                else:
                    low = mid
            d_ensemble = _d_ensemble_for(low)
    def _widen(raw_q: Mapping[str, float]) -> dict[str, float]:
        widen = result_c.widening_factor
        if widen == 1.0:
            return dict(raw_q)
        center = float(raw_q["P50"])
        return {
            key: center + widen * (float(raw_q[key]) - center)
            for key in QUANTILE_KEYS
        }

    exact_b = {
        horizon: dict(values)
        for horizon, values in recomposed_b.horizon_quantiles_bps.items()
    }
    d_quantiles: dict[int, Mapping[str, float]] = {}
    for horizon in sorted(decisions):
        if horizon in (30, 60):
            # ``P1-22``: the frozen prefix makes D's short horizons identical
            # to the canonical cell B, never a re-derived approximation.
            d_quantiles[horizon] = dict(exact_b[horizon])
        elif result_c.is_abstained:
            d_quantiles[horizon] = dict(
                result_c.horizon_quantiles_bps[horizon]
            )
        else:
            d_quantiles[horizon] = _widen(
                d_ensemble.horizon(horizon).quantiles_bps
            )

    def _committee_with_quantiles(
        committee: Committee4BResult,
        quantiles: Mapping[int, Mapping[str, float]],
    ) -> Committee4BResult:
        frozen_quantiles = MappingProxyType(
            {h: MappingProxyType(dict(q)) for h, q in sorted(quantiles.items())}
        )
        return dataclasses.replace(
            committee,
            final_quantiles_bps=frozen_quantiles,
            branches=MappingProxyType(
                {**dict(committee.branches), BRANCH_FINAL: frozen_quantiles}
            ),
            messages=MappingProxyType(
                {
                    h: dataclasses.replace(
                        message,
                        quantiles_bps=MappingProxyType(dict(quantiles[h])),
                    )
                    for h, message in sorted(committee.messages.items())
                }
            ),
        )

    committee_b = committee_b_raw
    if any(
        dict(committee_b_raw.final_quantiles_bps.get(horizon, {}))
        != dict(exact_b[horizon])
        for horizon in exact_b
    ):
        committee_b = _committee_with_quantiles(committee_b_raw, exact_b)
    committee_d_raw = run_4b_committee(
        result_4a=result_c,
        cycle=cycle,
        decisions=decisions,
        proposals=active_proposals,
        capabilities=capabilities,
        verified_evidence_registry=registry,
    )
    committee_d = _committee_with_quantiles(committee_d_raw, d_quantiles)

    def cell(
        name: str,
        ensemble: TrajectoryEnsemble,
        quantiles: Mapping[int, Mapping[str, float]],
        committee: Committee4BResult | None,
    ) -> TtmCellResult:
        return TtmCellResult(
            name=name,
            ensemble=ensemble,
            quantiles_bps=quantiles,
            committee=committee,
        )

    cell_a = cell("A", result_a.ensemble, result_a.horizon_quantiles_bps, None)
    cell_b = cell(
        "B",
        recomposed_b.ensemble,
        recomposed_b.horizon_quantiles_bps,
        committee_b,
    )
    cell_c = cell("C", result_c.ensemble, result_c.horizon_quantiles_bps, None)
    cell_d = cell(
        "D",
        d_ensemble,
        d_quantiles,
        committee_d,
    )

    if config.session_state == TTM_SESSION_INTRADAY:
        assert_ttm_prefix_frozen(cell_a.ensemble, cell_c.ensemble)
        assert_ttm_prefix_frozen(cell_b.ensemble, cell_d.ensemble)
        for horizon in (30, 60):
            if dict(cell_b.quantiles_bps[horizon]) != dict(
                cell_d.quantiles_bps[horizon]
            ):
                raise ContractViolation(
                    PREFIX_FORBIDDEN_REASON,
                    f"4B cells B/D diverged at {horizon}m under TTM",
                )
        prefix_frozen = True
        overnight_exact = False
    else:
        assert_ensembles_identical(cell_a.ensemble, cell_c.ensemble)
        assert_ensembles_identical(cell_b.ensemble, cell_d.ensemble)
        for horizon in HORIZONS_MINUTES:
            if dict(cell_a.quantiles_bps[horizon]) != dict(
                cell_c.quantiles_bps[horizon]
            ):
                raise ContractViolation(
                    PREFIX_FORBIDDEN_REASON,
                    f"overnight A/C diverged at {horizon}m",
                )
            if dict(cell_b.quantiles_bps[horizon]) != dict(
                cell_d.quantiles_bps[horizon]
            ):
                raise ContractViolation(
                    PREFIX_FORBIDDEN_REASON,
                    f"overnight B/D diverged at {horizon}m",
                )
        prefix_frozen = True
        overnight_exact = True

    return TtmFourCellResult(
        session_state=config.session_state,
        cell_a=cell_a,
        cell_b=cell_b,
        cell_c=cell_c,
        cell_d=cell_d,
        prefix_frozen_a_vs_c=prefix_frozen,
        prefix_frozen_b_vs_d=prefix_frozen,
        overnight_exact=overnight_exact,
    )

@dataclass(frozen=True)
class HorizonScoreSample:
    """One matched candidate/control score sample for incremental lift."""

    sample_id: str
    toman_mae: float
    bps_mae: float
    energy_score: float
    winkler: float
    origin_epoch: int | None = None
    horizon_minutes: int | None = None
    model_version: str | None = None
    capability_tag: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.sample_id, str) or not self.sample_id:
            raise ValueError("sample_id must be a non-empty string")
        # ``P1-23``: a loss can never be negative; a sign flip must fail closed.
        for name in ("toman_mae", "bps_mae", "winkler"):
            value = _require_finite(getattr(self, name), name)
            if value < 0.0:
                raise ValueError(f"{name} must be >= 0")
            object.__setattr__(self, name, value)
        object.__setattr__(
            self, "energy_score", _require_finite(self.energy_score, "energy_score")
        )
        for name in ("origin_epoch", "horizon_minutes"):
            value = getattr(self, name)
            if value is not None:
                _require_int(value, name, min_value=0)
        for name in ("model_version", "capability_tag"):
            value = getattr(self, name)
            if value is not None and (not isinstance(value, str) or not value):
                raise ValueError(f"{name} must be None or a non-empty string")


@dataclass(frozen=True)
class IncrementalLiftResult:
    """Paired candidate-minus-control deltas (negative is better for losses)."""

    baseline: str
    n_pairs: int
    toman_mae_delta: float
    bps_mae_delta: float
    energy_score_delta: float
    winkler_delta: float

    def __post_init__(self) -> None:
        if not isinstance(self.baseline, str) or not self.baseline:
            raise ValueError("baseline must be a non-empty string")
        _require_int(self.n_pairs, "n_pairs", min_value=1)
        for name in (
            "toman_mae_delta",
            "bps_mae_delta",
            "energy_score_delta",
            "winkler_delta",
        ):
            object.__setattr__(
                self, name, _require_finite(getattr(self, name), name)
            )


def evaluate_challenger_incremental_lift(
    candidate: Sequence[HorizonScoreSample],
    control: Sequence[HorizonScoreSample] | None,
    *,
    baseline: str = MATCHED_LIFT_BASELINE,
) -> IncrementalLiftResult:
    """Strictly paired lift versus a matched no-capability control."""

    if not isinstance(baseline, str) or not baseline:
        raise ValueError("baseline must be a non-empty string")
    normalized_baseline = baseline.strip().upper()
    if normalized_baseline == FORBIDDEN_LIFT_BENCHMARK:
        raise ContractViolation(
            "INVALID_LIFT_BENCHMARK",
            "legacy-vs-zero-change is not a matched capability ablation",
        )
    if normalized_baseline not in ALLOWED_LIFT_BASELINES:
        raise ContractViolation(
            "INVALID_LIFT_BENCHMARK",
            f"{baseline!r} is not a registered matched lift baseline "
            f"{sorted(ALLOWED_LIFT_BASELINES)}",
        )
    candidate_rows = tuple(candidate)
    if not candidate_rows:
        raise ContractViolation(
            "INVALID_LIFT_BENCHMARK", "empty candidate sample set"
        )
    if control is None:
        raise ContractViolation(
            "INVALID_LIFT_BENCHMARK", "unpaired sample counts (missing control)"
        )
    control_rows = tuple(control)
    if len(candidate_rows) != len(control_rows):
        raise ContractViolation(
            "INVALID_LIFT_BENCHMARK",
            f"unpaired sample counts {len(candidate_rows)}!={len(control_rows)}",
        )
    for rows, label in ((candidate_rows, "candidate"), (control_rows, "control")):
        seen_ids: set[str] = set()
        for row in rows:
            if not isinstance(row, HorizonScoreSample):
                raise TypeError("samples must be HorizonScoreSample instances")
            if row.sample_id in seen_ids:
                raise ContractViolation(
                    "DUPLICATE_SAMPLE_ID",
                    f"{label} sample id {row.sample_id!r} is duplicated",
                )
            seen_ids.add(row.sample_id)
    toman: list[float] = []
    bps: list[float] = []
    energy: list[float] = []
    winkler: list[float] = []
    for cand, ctrl in zip(candidate_rows, control_rows):
        if cand.sample_id != ctrl.sample_id:
            raise ContractViolation(
                "INVALID_LIFT_BENCHMARK",
                f"unpaired sample ids {cand.sample_id!r}!={ctrl.sample_id!r}",
            )
        if (
            cand.origin_epoch is not None
            and ctrl.origin_epoch is not None
            and cand.origin_epoch != ctrl.origin_epoch
        ):
            raise ContractViolation(
                "INVALID_LIFT_BENCHMARK",
                f"sample {cand.sample_id!r} origin mismatch "
                f"{cand.origin_epoch}!={ctrl.origin_epoch}",
            )
        if (
            cand.horizon_minutes is not None
            and ctrl.horizon_minutes is not None
            and cand.horizon_minutes != ctrl.horizon_minutes
        ):
            raise ContractViolation(
                "INVALID_LIFT_BENCHMARK",
                f"sample {cand.sample_id!r} horizon mismatch "
                f"{cand.horizon_minutes}!={ctrl.horizon_minutes}",
            )
        if (
            cand.capability_tag is not None
            and ctrl.capability_tag is not None
            and cand.capability_tag == ctrl.capability_tag
        ):
            raise ContractViolation(
                "INVALID_LIFT_BENCHMARK",
                f"sample {cand.sample_id!r} pairs identical capability "
                f"{cand.capability_tag!r} (not an ablation)",
            )
        toman.append(cand.toman_mae - ctrl.toman_mae)
        bps.append(cand.bps_mae - ctrl.bps_mae)
        energy.append(cand.energy_score - ctrl.energy_score)
        winkler.append(cand.winkler - ctrl.winkler)
    n = float(len(toman))
    return IncrementalLiftResult(
        baseline=baseline,
        n_pairs=len(toman),
        toman_mae_delta=math.fsum(toman) / n,
        bps_mae_delta=math.fsum(bps) / n,
        energy_score_delta=math.fsum(energy) / n,
        winkler_delta=math.fsum(winkler) / n,
    )


__all__ = [
    "FORBIDDEN_LIFT_BENCHMARK",
    "HorizonScoreSample",
    "IncrementalLiftResult",
    "MATCHED_LIFT_BASELINE",
    "PREFIX_FORBIDDEN_REASON",
    "TTM_ALLOWED_HORIZON",
    "TTM_CONTINUATION_START_STEP",
    "TTM_FORBIDDEN_SHORT_HORIZONS",
    "TTM_FROZEN_PREFIX_MINUTES",
    "TTM_FROZEN_PREFIX_STEPS",
    "TTM_MODES",
    "TTM_MODE_POST60_CONTINUATION",
    "TTM_MODE_TERMINAL_STANDALONE",
    "TTM_SESSION_INTRADAY",
    "TTM_SESSION_OVERNIGHT",
    "TTM_SESSION_STATES",
    "TtmCellResult",
    "TtmChallengerConfig",
    "TtmFourCellResult",
    "apply_naive_backward_spread",
    "assert_ensembles_identical",
    "assert_ttm_prefix_frozen",
    "build_post60_continuation_innovations",
    "build_ttm_innovations",
    "evaluate_challenger_incremental_lift",
    "run_ttm_four_cell_comparison",
    "simulate_ttm_continuation",
    "validate_ttm_request",
]
