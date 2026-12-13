"""Coherent 48-step ``5m`` trajectory simulator for the V3.2 ``4A`` brain.

Pure Python standard library only: no numpy, pandas, scipy, torch, requests,
store, network, model training or incumbent import.  Every number is produced by
the closed-form three-factor identity

    r_A[m] = r_X[m] + r_H[m] + delta_B[m]              (bps, per step)

with a telescoping conditional bubble-absorption curve, a per-step Jensen
centering term, venue step masks (closed venues force zero innovation) and a
strictly once-only reopen jump draw.

The module exposes the immutable primitives consumed by Stage 3 ``4B``
(:mod:`core.market_intelligence.pod_v32.arb_4b`) so nonlinear factor
recomposition reuses *exactly* this physics instead of re-deriving a flat shift.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import lru_cache
from hashlib import sha256
import math
import random
from types import MappingProxyType
from typing import Any

from .clock_calendar import (
    VENUE_GLOBAL_XAU,
    VENUE_HERAT_FX,
    VENUE_TEHRAN_ABSHODEH,
    CalendarConfig,
    classify_venue_instant,
)
from .contracts import (
    ConsumptionRecord,
    ContractViolation,
    CycleSnapshot,
    DecisionSpec,
    HORIZONS_MINUTES,
    PodMessage,
    QUANTILE_KEYS,
    TOTAL_TARGET,
    compute_official_parity_toman,
    resolve_capability_grant,
    validate_message_for_decision,
    validate_quantiles,
)

STEPS_PER_TRAJECTORY = 48
STEP_SECONDS = 300
HORIZON_STEP_INDEX: Mapping[int, int] = MappingProxyType({30: 6, 60: 12, 240: 48})
_DESK_TO_TARGET: Mapping[str, str] = MappingProxyType(
    {"XAU": "xau_ret", "HERAT": "herat_ret", "BUBBLE": "bubble_delta"}
)
_FACTOR_MESSAGE_OUTPUT_KINDS = ("FULL_DISTRIBUTION", "FACT", "RESIDUAL_SHIFT")

GENERATOR_HISTORICAL_BLOCK = "HISTORICAL_BLOCK"
GENERATOR_GAUSSIAN_FALLBACK = "GAUSSIAN_FALLBACK"

LOCK_CLOSED_ZERO = "CLOSED_ZERO"
LOCK_REOPEN_GAP_GUARD = "REOPEN_GAP_GUARD"
LOCK_SHIELD_ABSTAIN = "SHIELD_ABSTAIN"
LOCK_BAZAAR_CLOSURE_ABSTAIN = "BAZAAR_CLOSURE_ABSTAIN"
LOCK_DEGRADED_OPEN_DESK_ABSTAIN = "DEGRADED_OPEN_DESK_ABSTAIN"
LOCK_CONFLICT_ABSTAIN = "CONFLICT_ABSTAIN"
SAFETY_LOCKS = (
    LOCK_CLOSED_ZERO,
    LOCK_REOPEN_GAP_GUARD,
    LOCK_SHIELD_ABSTAIN,
    LOCK_BAZAAR_CLOSURE_ABSTAIN,
    LOCK_DEGRADED_OPEN_DESK_ABSTAIN,
    LOCK_CONFLICT_ABSTAIN,
)
ABSTAIN_LOCKS = frozenset(
    {
        LOCK_CLOSED_ZERO,
        LOCK_SHIELD_ABSTAIN,
        LOCK_BAZAAR_CLOSURE_ABSTAIN,
        LOCK_DEGRADED_OPEN_DESK_ABSTAIN,
        LOCK_CONFLICT_ABSTAIN,
    }
)

BARRIER_OUTCOME_CLOSE_ONLY = "CLOSE_ONLY"
BARRIER_OUTCOME_INTRABAR_UP = "INTRABAR_UP"
BARRIER_OUTCOME_INTRABAR_DOWN = "INTRABAR_DOWN"
BARRIER_OUTCOME_INTRABAR_NONE = "INTRABAR_NONE"
BARRIER_OUTCOME_AMBIGUOUS = "AMBIGUOUS_INTRABAR_ORDER"
BARRIER_OUTCOMES = (
    BARRIER_OUTCOME_CLOSE_ONLY,
    BARRIER_OUTCOME_INTRABAR_UP,
    BARRIER_OUTCOME_INTRABAR_DOWN,
    BARRIER_OUTCOME_INTRABAR_NONE,
    BARRIER_OUTCOME_AMBIGUOUS,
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


def _require_positive(value: Any, name: str) -> float:
    result = _require_finite(value, name)
    if result <= 0.0:
        raise ValueError(f"{name} must be > 0")
    return result


def _freeze_str_tuple(values: Any, name: str) -> tuple[str, ...]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Iterable):
        raise TypeError(f"{name} must be an iterable of strings")
    frozen = tuple(values)
    for item in frozen:
        if not isinstance(item, str) or not item:
            raise ValueError(f"{name} entries must be non-empty strings")
    return frozen


def _freeze_step_index_tuple(values: Any, name: str) -> tuple[int, ...]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Iterable):
        raise TypeError(f"{name} must be an iterable of step indices")
    frozen = tuple(sorted(set(values)))
    for step in frozen:
        _require_int(step, f"{name} entry", min_value=0)
        if step >= STEPS_PER_TRAJECTORY:
            raise ValueError(f"{name} entry {step} outside 0..47")
    return frozen


def _bool_mask(values: Any, name: str) -> tuple[bool, ...]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Iterable):
        raise TypeError(f"{name} must be an iterable of bools")
    frozen = tuple(values)
    if len(frozen) != STEPS_PER_TRAJECTORY:
        raise ValueError(
            f"{name} must have {STEPS_PER_TRAJECTORY} entries, got {len(frozen)}"
        )
    for item in frozen:
        if not isinstance(item, bool):
            raise TypeError(f"{name} entries must be bools")
    return frozen


def _float_grid(
    values: Any, name: str, *, rows: int, cols: int
) -> tuple[tuple[float, ...], ...]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Iterable):
        raise TypeError(f"{name} must be an iterable of rows")
    frozen_rows = tuple(tuple(row) for row in values)
    if len(frozen_rows) != rows:
        raise ValueError(f"{name} must have {rows} rows, got {len(frozen_rows)}")
    cleaned: list[tuple[float, ...]] = []
    for index, row in enumerate(frozen_rows):
        if len(row) != cols:
            raise ValueError(f"{name}[{index}] must have {cols} entries")
        cleaned.append(tuple(_require_finite(v, f"{name}[{index}]") for v in row))
    return tuple(cleaned)


def _mean(values: Sequence[float]) -> float:
    if not values:
        raise ValueError("mean of empty sequence")
    return math.fsum(values) / float(len(values))


def _variance(values: Sequence[float]) -> float:
    if not values:
        raise ValueError("variance of empty sequence")
    center = _mean(values)
    return math.fsum((v - center) ** 2 for v in values) / float(len(values))


def _quantile(values: Sequence[float], q: float) -> float:
    """Deterministic linear-interpolation quantile (``numpy`` 'linear')."""

    if not 0.0 <= q <= 1.0:
        raise ValueError("quantile q must be within [0, 1]")
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * q
    lower = int(math.floor(position))
    upper = min(lower + 1, len(ordered) - 1)
    weight = position - lower
    return ordered[lower] * (1.0 - weight) + ordered[upper] * weight


def _quantiles(values: Sequence[float]) -> Mapping[str, float]:
    mapping = {
        "P10": _quantile(values, 0.10),
        "P25": _quantile(values, 0.25),
        "P50": _quantile(values, 0.50),
        "P75": _quantile(values, 0.75),
        "P90": _quantile(values, 0.90),
    }
    # Interpolated floating-point quantiles of near-identical populations can
    # invert by one ulp; enforce the contract ordering without moving the median
    # or any interior quantile down.
    previous = -math.inf
    ordered: dict[str, float] = {}
    for key in QUANTILE_KEYS:
        value = max(mapping[key], previous)
        ordered[key] = value
        previous = value
    return MappingProxyType(ordered)


def _cholesky(matrix: Sequence[Sequence[float]]) -> tuple[tuple[float, ...], ...]:
    """Lower-triangular Cholesky factor or ``COVARIANCE_NOT_PSD``."""

    size = len(matrix)
    scale = max(
        1.0,
        max((abs(value) for row in matrix for value in row), default=0.0),
    )
    lower: list[list[float]] = [[0.0] * size for _ in range(size)]
    for row in range(size):
        for col in range(row + 1):
            total = math.fsum(lower[row][k] * lower[col][k] for k in range(col))
            if row == col:
                diag = _require_finite(matrix[row][col], "covariance diagonal") - total
                # ``P1-15``: a numerically singular (but valid) PSD diagonal is
                # zeroed after scaling, never rejected for floating-point noise.
                if diag < -1e-9 * scale:
                    raise ContractViolation(
                        "COVARIANCE_NOT_PSD",
                        f"negative pivot {diag} at index {row}",
                    )
                lower[row][col] = math.sqrt(max(diag, 0.0))
            else:
                pivot = lower[col][col]
                remainder = matrix[row][col] - total
                if pivot <= 1e-12 * math.sqrt(scale):
                    if abs(remainder) > 1e-9 * scale:
                        raise ContractViolation(
                            "COVARIANCE_NOT_PSD",
                            f"inconsistent singular row {row} at column {col}",
                        )
                    lower[row][col] = 0.0
                else:
                    lower[row][col] = remainder / pivot
    return tuple(tuple(row) for row in lower)


def _is_psd_covariance(
    matrix: Sequence[Sequence[float]], *, tol: float = 1e-9
) -> bool:
    height = len(matrix)
    if height == 0:
        return True
    width = len(matrix[0])
    if width != height:
        return False
    scale = max(
        1.0,
        max(
            (abs(matrix[i][j]) for i in range(height) for j in range(width)),
            default=0.0,
        ),
    )
    for i in range(height):
        for j in range(width):
            if abs(matrix[i][j] - matrix[j][i]) > tol * scale:
                return False
        if matrix[i][i] < -tol * scale:
            return False
    work = [[float(matrix[i][j]) for j in range(width)] for i in range(height)]
    for pivot in range(height):
        if abs(work[pivot][pivot]) < tol * scale:
            if any(abs(work[pivot][j]) > tol * scale for j in range(pivot, width)):
                return False
            continue
        for row in range(pivot + 1, height):
            factor = work[row][pivot] / work[pivot][pivot]
            for col in range(pivot, width):
                work[row][col] -= factor * work[pivot][col]
    for i in range(height):
        if work[i][i] < -tol * scale:
            return False
    return True


@dataclass(frozen=True)
class OriginPrices:
    """Origin (``close``-aligned) prices for the three venues."""

    xau_usd: float
    herat_toman: float
    abshodeh_toman: float
    parity_toman: float = field(init=False)
    bubble_log_0_bps: float = field(init=False)

    def __post_init__(self) -> None:
        xau = _require_positive(self.xau_usd, "xau_usd")
        herat = _require_positive(self.herat_toman, "herat_toman")
        abshodeh = _require_positive(self.abshodeh_toman, "abshodeh_toman")
        parity = compute_official_parity_toman(xau, herat)
        object.__setattr__(self, "xau_usd", xau)
        object.__setattr__(self, "herat_toman", herat)
        object.__setattr__(self, "abshodeh_toman", abshodeh)
        object.__setattr__(self, "parity_toman", parity)
        object.__setattr__(
            self, "bubble_log_0_bps", 10000.0 * math.log(abshodeh / parity)
        )


@dataclass(frozen=True)
class ConditionalBubbleCurve:
    """Piecewise-linear conditional bubble absorption ``C(r_par)``.

    ``expected_delta_bps`` keeps ``flat_p50_bps`` as the central curve anchor so a
    slope ablation (``beta_up = beta_down = 0.0``) preserves the calibrated flat
    absorption instead of silently zeroing the whole bubble component.
    """

    flat_p50_bps: float
    beta_up: float
    beta_down: float
    clip_min_bps: float | None = None
    clip_max_bps: float | None = None
    excluded_evidence_ids: tuple[str, ...] = ()
    fitted_evidence_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "flat_p50_bps", _require_finite(self.flat_p50_bps, "flat_p50_bps")
        )
        object.__setattr__(self, "beta_up", _require_finite(self.beta_up, "beta_up"))
        object.__setattr__(
            self, "beta_down", _require_finite(self.beta_down, "beta_down")
        )
        for name in ("clip_min_bps", "clip_max_bps"):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, _require_finite(value, name))
        if (
            self.clip_min_bps is not None
            and self.clip_max_bps is not None
            and self.clip_min_bps > self.clip_max_bps
        ):
            raise ValueError("clip_min_bps must be <= clip_max_bps")
        object.__setattr__(
            self,
            "excluded_evidence_ids",
            _freeze_str_tuple(self.excluded_evidence_ids, "excluded_evidence_ids"),
        )
        object.__setattr__(
            self,
            "fitted_evidence_ids",
            _freeze_str_tuple(self.fitted_evidence_ids, "fitted_evidence_ids"),
        )

    def absorption_only(self, r_par_bps: float) -> float:
        r = _require_finite(r_par_bps, "r_par_bps")
        raw = self.beta_up * r if r >= 0.0 else self.beta_down * r
        if self.clip_min_bps is not None:
            raw = max(raw, self.clip_min_bps)
        if self.clip_max_bps is not None:
            raw = min(raw, self.clip_max_bps)
        return raw

    def expected_delta_bps(self, r_par_bps: float) -> float:
        return self.flat_p50_bps + self.absorption_only(r_par_bps)


@dataclass(frozen=True)
class VenueStepMasks:
    """Per-step venue openness plus explicit once-only reopen jump steps."""

    xau_open: tuple[bool, ...]
    herat_open: tuple[bool, ...]
    tehran_open: tuple[bool, ...]
    xau_reopen_jump_steps: tuple[int, ...] = ()
    herat_reopen_jump_steps: tuple[int, ...] = ()
    tehran_reopen_jump_steps: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "xau_open", _bool_mask(self.xau_open, "xau_open"))
        object.__setattr__(
            self, "herat_open", _bool_mask(self.herat_open, "herat_open")
        )
        object.__setattr__(
            self, "tehran_open", _bool_mask(self.tehran_open, "tehran_open")
        )
        for venue, open_mask in (
            ("xau", self.xau_open),
            ("herat", self.herat_open),
            ("tehran", self.tehran_open),
        ):
            name = f"{venue}_reopen_jump_steps"
            steps = _freeze_step_index_tuple(getattr(self, name), name)
            for step in steps:
                if not open_mask[step]:
                    raise ContractViolation(
                        "REOPEN_JUMP_ON_CLOSED_STEP",
                        f"{venue} reopen jump step {step} is not open",
                    )
            object.__setattr__(self, name, steps)

    @classmethod
    def from_calendar(
        cls,
        origin_close_epoch: int,
        config: CalendarConfig | None = None,
    ) -> "VenueStepMasks":
        _require_int(origin_close_epoch, "origin_close_epoch", min_value=0)
        epochs = [
            origin_close_epoch + step * STEP_SECONDS
            for step in range(STEPS_PER_TRAJECTORY)
        ]
        xau = tuple(
            classify_venue_instant(VENUE_GLOBAL_XAU, epoch, config).is_open
            for epoch in epochs
        )
        herat = tuple(
            classify_venue_instant(VENUE_HERAT_FX, epoch, config).is_open
            for epoch in epochs
        )
        tehran = tuple(
            classify_venue_instant(VENUE_TEHRAN_ABSHODEH, epoch, config).is_open
            for epoch in epochs
        )
        return cls(xau_open=xau, herat_open=herat, tehran_open=tehran)

    def reopen_steps(self, venue: str) -> tuple[int, ...]:
        key = venue.strip().upper()
        if key in ("XAU", "XAUUSD", "GLOBAL_XAU"):
            open_mask, explicit = self.xau_open, self.xau_reopen_jump_steps
        elif key in ("HERAT", "HERAT_FX"):
            open_mask, explicit = self.herat_open, self.herat_reopen_jump_steps
        elif key in ("TEHRAN", "ABSHODEH", "TEHRAN_ABSHODEH"):
            open_mask, explicit = self.tehran_open, self.tehran_reopen_jump_steps
        else:
            raise ValueError(f"unknown venue {venue!r}")
        steps = set(explicit)
        for step in range(1, STEPS_PER_TRAJECTORY):
            if open_mask[step] and not open_mask[step - 1]:
                steps.add(step)
        return tuple(sorted(steps))

    @property
    def any_reopen(self) -> bool:
        return any(self.reopen_steps(venue) for venue in ("XAU", "HERAT", "TEHRAN"))

    @property
    def all_tehran_closed(self) -> bool:
        return not any(self.tehran_open)


@lru_cache(maxsize=262144)
def _standard_normal(seed_hex: str, path_index: int, stream_index: int) -> float:
    """Stable standard-normal draw keyed by ``(seed, path, stream)``."""

    material = f"{seed_hex}|{path_index}|{stream_index}".encode("utf-8")
    digest = sha256(material).digest()
    rng = random.Random(int.from_bytes(digest[:16], "big"))
    return rng.gauss(0.0, 1.0)


@dataclass(frozen=True)
class SharedLatentGrid:
    """Deterministic SHA-256 seeded latent draw grid shared by all factors."""

    cycle_id: str
    origin_close_epoch: int
    n_paths: int
    seed_tag: str = "latent-v1"

    def __post_init__(self) -> None:
        if not isinstance(self.cycle_id, str) or not self.cycle_id:
            raise ValueError("cycle_id must be a non-empty string")
        _require_int(self.origin_close_epoch, "origin_close_epoch", min_value=0)
        _require_int(self.n_paths, "n_paths", min_value=1)
        if not isinstance(self.seed_tag, str) or not self.seed_tag:
            raise ValueError("seed_tag must be a non-empty string")

    @property
    def seed_material(self) -> str:
        return (
            f"{self.cycle_id}|{self.origin_close_epoch}|"
            f"{self.n_paths}|{self.seed_tag}"
        )

    @property
    def seed_hex(self) -> str:
        return sha256(self.seed_material.encode("utf-8")).hexdigest()

    @property
    def latent_ids(self) -> tuple[str, ...]:
        return tuple(f"z:{index:04d}" for index in range(self.n_paths))

    def normal(self, path_index: int, stream_index: int) -> float:
        _require_int(path_index, "path_index", min_value=0)
        _require_int(stream_index, "stream_index", min_value=0)
        if path_index >= self.n_paths:
            raise ValueError("path_index outside the latent grid")
        return _standard_normal(self.seed_hex, path_index, stream_index)

    def uniform(self, path_index: int, stream_index: int) -> float:
        _require_int(path_index, "path_index", min_value=0)
        _require_int(stream_index, "stream_index", min_value=0)
        if path_index >= self.n_paths:
            raise ValueError("path_index outside the latent grid")
        material = f"u|{self.seed_hex}|{path_index}|{stream_index}".encode("utf-8")
        digest = sha256(material).digest()
        return int.from_bytes(digest[:8], "big") / float(2**64)


@dataclass(frozen=True)
class LatentInnovations:
    """Raw per-path 48-step innovations before venue masking."""

    r_x_bps: tuple[tuple[float, ...], ...]
    r_h_bps: tuple[tuple[float, ...], ...]
    eps_b_bps: tuple[tuple[float, ...], ...]
    generator_mode: str
    provenance: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        rows = len(self.r_x_bps)
        if rows <= 0:
            raise ValueError("innovations must contain at least one path")
        object.__setattr__(
            self,
            "r_x_bps",
            _float_grid(self.r_x_bps, "r_x_bps", rows=rows, cols=STEPS_PER_TRAJECTORY),
        )
        object.__setattr__(
            self,
            "r_h_bps",
            _float_grid(self.r_h_bps, "r_h_bps", rows=rows, cols=STEPS_PER_TRAJECTORY),
        )
        object.__setattr__(
            self,
            "eps_b_bps",
            _float_grid(
                self.eps_b_bps, "eps_b_bps", rows=rows, cols=STEPS_PER_TRAJECTORY
            ),
        )
        if self.generator_mode not in (
            GENERATOR_HISTORICAL_BLOCK,
            GENERATOR_GAUSSIAN_FALLBACK,
        ):
            raise ValueError(f"unknown generator_mode {self.generator_mode!r}")
        if not isinstance(self.provenance, Mapping):
            raise TypeError("provenance must be a mapping")
        object.__setattr__(self, "provenance", MappingProxyType(dict(self.provenance)))

    @property
    def n_paths(self) -> int:
        return len(self.r_x_bps)


def gaussian_fallback(
    grid: SharedLatentGrid,
    covariance: Sequence[Sequence[float]],
) -> LatentInnovations:
    """Cholesky 3x3 PSD transform of standard-normal latent draws.

    ``eps_b_bps`` is the *conditional* bubble error only; the parity move is never
    folded into the error channel, preventing double counting.
    """

    if not isinstance(grid, SharedLatentGrid):
        raise TypeError("grid must be a SharedLatentGrid")
    matrix = tuple(tuple(row) for row in covariance)
    if len(matrix) != 3 or any(len(row) != 3 for row in matrix):
        raise ContractViolation("COVARIANCE_SHAPE", "covariance must be 3x3")
    for row in matrix:
        for value in row:
            _require_finite(value, "covariance entry")
    if not _is_psd_covariance(matrix):
        raise ContractViolation("COVARIANCE_NOT_PSD", "gaussian fallback requires PSD")
    lower = _cholesky(matrix)
    r_x: list[tuple[float, ...]] = []
    r_h: list[tuple[float, ...]] = []
    eps: list[tuple[float, ...]] = []
    for path in range(grid.n_paths):
        xs: list[float] = []
        hs: list[float] = []
        es: list[float] = []
        for step in range(STEPS_PER_TRAJECTORY):
            z0 = grid.normal(path, step * 3 + 0)
            z1 = grid.normal(path, step * 3 + 1)
            z2 = grid.normal(path, step * 3 + 2)
            xs.append(lower[0][0] * z0)
            hs.append(lower[1][0] * z0 + lower[1][1] * z1)
            es.append(lower[2][0] * z0 + lower[2][1] * z1 + lower[2][2] * z2)
        r_x.append(tuple(xs))
        r_h.append(tuple(hs))
        eps.append(tuple(es))
    return LatentInnovations(
        r_x_bps=tuple(r_x),
        r_h_bps=tuple(r_h),
        eps_b_bps=tuple(eps),
        generator_mode=GENERATOR_GAUSSIAN_FALLBACK,
        provenance={
            "seed_hex": grid.seed_hex,
            "n_paths": grid.n_paths,
            "block_steps": 0,
            "historical_blocks_eligible": 0,
            "generator_mode": GENERATOR_GAUSSIAN_FALLBACK,
            "missing_coverage_ratio": 0.0,
        },
    )


@dataclass(frozen=True)
class HistoricalFactorBlock:
    """One causal historical 5m ``(r_X, r_H, eps_B)`` block."""

    block_id: str
    block_end_epoch: int
    label_available_epoch: int
    regime_tag: str
    r_x_bps: tuple[float, ...]
    r_h_bps: tuple[float, ...]
    eps_b_bps: tuple[float, ...]
    xau_open: tuple[bool, ...] | None = None
    herat_open: tuple[bool, ...] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.block_id, str) or not self.block_id:
            raise ValueError("block_id must be a non-empty string")
        _require_int(self.block_end_epoch, "block_end_epoch", min_value=0)
        _require_int(self.label_available_epoch, "label_available_epoch", min_value=0)
        if not isinstance(self.regime_tag, str) or not self.regime_tag:
            raise ValueError("regime_tag must be a non-empty string")
        for name in ("r_x_bps", "r_h_bps", "eps_b_bps"):
            values = tuple(getattr(self, name))
            if len(values) != STEPS_PER_TRAJECTORY:
                raise ValueError(f"{name} must have {STEPS_PER_TRAJECTORY} steps")
            object.__setattr__(
                self, name, tuple(_require_finite(v, f"{name}") for v in values)
            )
        for name in ("xau_open", "herat_open"):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, _bool_mask(value, name))

    def matches_masks(self, masks: VenueStepMasks | None) -> bool:
        if masks is None:
            return True
        if self.xau_open is not None and self.xau_open != masks.xau_open:
            return False
        if self.herat_open is not None and self.herat_open != masks.herat_open:
            return False
        return True


class HistoricalBlockGenerator:
    """Causal historical block resampler conditioned on regime and venue masks."""

    def __init__(self, blocks: Sequence[HistoricalFactorBlock]) -> None:
        frozen = tuple(blocks)
        for block in frozen:
            if not isinstance(block, HistoricalFactorBlock):
                raise TypeError("blocks must be HistoricalFactorBlock instances")
        self._blocks = frozen

    @property
    def blocks(self) -> tuple[HistoricalFactorBlock, ...]:
        return self._blocks

    def eligible_blocks(
        self,
        information_cutoff_epoch: int,
        *,
        strict: bool = False,
        regime_tag: str | None = None,
        masks: VenueStepMasks | None = None,
    ) -> tuple[HistoricalFactorBlock, ...]:
        _require_int(information_cutoff_epoch, "information_cutoff_epoch", min_value=0)
        leaked = [
            block.block_id
            for block in self._blocks
            if block.block_end_epoch > information_cutoff_epoch
            or block.label_available_epoch > information_cutoff_epoch
        ]
        if strict and leaked:
            raise ContractViolation(
                "FUTURE_BLOCK_LEAK",
                f"blocks beyond cutoff {information_cutoff_epoch}: {sorted(leaked)}",
            )
        return tuple(
            block
            for block in self._blocks
            if block.block_end_epoch <= information_cutoff_epoch
            and block.label_available_epoch <= information_cutoff_epoch
            and (regime_tag is None or block.regime_tag == regime_tag)
            and block.matches_masks(masks)
        )

    def generate(
        self,
        grid: SharedLatentGrid,
        *,
        information_cutoff_epoch: int,
        strict: bool = False,
        regime_tag: str | None = None,
        masks: VenueStepMasks | None = None,
    ) -> LatentInnovations:
        eligible = self.eligible_blocks(
            information_cutoff_epoch,
            strict=strict,
            regime_tag=regime_tag,
            masks=masks,
        )
        if not eligible:
            raise ContractViolation(
                "NO_ELIGIBLE_BLOCKS",
                "no causal historical block matches the requested regime/masks",
            )
        r_x: list[tuple[float, ...]] = []
        r_h: list[tuple[float, ...]] = []
        eps: list[tuple[float, ...]] = []
        for path in range(grid.n_paths):
            draw = grid.uniform(path, 0)
            index = min(int(draw * len(eligible)), len(eligible) - 1)
            block = eligible[index]
            r_x.append(block.r_x_bps)
            r_h.append(block.r_h_bps)
            eps.append(block.eps_b_bps)
        return LatentInnovations(
            r_x_bps=tuple(r_x),
            r_h_bps=tuple(r_h),
            eps_b_bps=tuple(eps),
            generator_mode=GENERATOR_HISTORICAL_BLOCK,
            provenance={
                "seed_hex": grid.seed_hex,
                "n_paths": grid.n_paths,
                "block_steps": STEPS_PER_TRAJECTORY,
                "historical_blocks_eligible": len(eligible),
                "generator_mode": GENERATOR_HISTORICAL_BLOCK,
                "missing_coverage_ratio": 0.0,
                "regime_tag": regime_tag or "",
            },
        )


@dataclass(frozen=True)
class FactorShift:
    """Deterministic 48-step factor shift totals (bps) applied before absorption."""

    xau_total_bps: float = 0.0
    herat_total_bps: float = 0.0
    bubble_total_bps: float = 0.0

    def __post_init__(self) -> None:
        for name in ("xau_total_bps", "herat_total_bps", "bubble_total_bps"):
            object.__setattr__(self, name, _require_finite(getattr(self, name), name))

    def scaled(self, alpha: float) -> "FactorShift":
        factor = _require_finite(alpha, "alpha")
        return FactorShift(
            xau_total_bps=self.xau_total_bps * factor,
            herat_total_bps=self.herat_total_bps * factor,
            bubble_total_bps=self.bubble_total_bps * factor,
        )

    def is_zero(self) -> bool:
        return (
            self.xau_total_bps == 0.0
            and self.herat_total_bps == 0.0
            and self.bubble_total_bps == 0.0
        )


@dataclass(frozen=True)
class HorizonSummary:
    """One horizon prefix of the coherent trajectory ensemble."""

    horizon_minutes: int
    step_index: int
    quantiles_bps: Mapping[str, float]
    p50_bps: float
    sigma_bps: float
    variance_bps2: float
    prob_up: float
    prob_down: float
    prob_max_up_hit: float
    prob_max_down_hit: float
    barrier_upper_bps: float
    barrier_lower_bps: float

    def __post_init__(self) -> None:
        _require_int(self.horizon_minutes, "horizon_minutes")
        if HORIZON_STEP_INDEX.get(self.horizon_minutes) != self.step_index + 1:
            raise ValueError("step_index must be the zero-based HORIZON_STEP_INDEX")
        object.__setattr__(
            self, "quantiles_bps", validate_quantiles(self.quantiles_bps) or {}
        )
        object.__setattr__(self, "p50_bps", _require_finite(self.p50_bps, "p50_bps"))
        object.__setattr__(
            self, "sigma_bps", _require_positive_or_zero(self.sigma_bps, "sigma_bps")
        )
        object.__setattr__(
            self,
            "variance_bps2",
            _require_positive_or_zero(self.variance_bps2, "variance_bps2"),
        )
        for name in (
            "prob_up",
            "prob_down",
            "prob_max_up_hit",
            "prob_max_down_hit",
        ):
            value = _require_finite(getattr(self, name), name)
            if not 0.0 <= value <= 1.0:
                raise ValueError(f"{name} must be within [0, 1]")
            object.__setattr__(self, name, value)
        object.__setattr__(
            self,
            "barrier_upper_bps",
            _require_finite(self.barrier_upper_bps, "barrier_upper_bps"),
        )
        object.__setattr__(
            self,
            "barrier_lower_bps",
            _require_finite(self.barrier_lower_bps, "barrier_lower_bps"),
        )


def _require_positive_or_zero(value: Any, name: str) -> float:
    result = _require_finite(value, name)
    if result < 0.0:
        raise ValueError(f"{name} must be >= 0")
    return result


DESK_DRIFT_VENUES: tuple[str, ...] = ("XAU", "HERAT", "BUBBLE")


def _freeze_desk_step_drifts(
    values: Mapping[str, Sequence[float]] | None,
    *,
    name: str = "desk_step_drifts",
) -> Mapping[str, tuple[float, ...]]:
    """Validate the 48-step per-desk drift mapping (``P0-02``).

    ``None`` or an empty mapping resolves to the canonical zero curve so the
    physics is unchanged unless a real desk message is consumed.
    """

    if values is None or (isinstance(values, Mapping) and not values):
        return MappingProxyType(
            {venue: (0.0,) * STEPS_PER_TRAJECTORY for venue in DESK_DRIFT_VENUES}
        )
    if not isinstance(values, Mapping):
        raise TypeError(f"{name} must be a mapping")
    unknown = sorted(set(values) - set(DESK_DRIFT_VENUES))
    if unknown:
        raise ValueError(f"{name} has unknown venues {unknown}")
    missing = sorted(set(DESK_DRIFT_VENUES) - set(values))
    if missing:
        raise ValueError(f"{name} is missing venues {missing}")
    frozen: dict[str, tuple[float, ...]] = {}
    for venue in DESK_DRIFT_VENUES:
        row = tuple(_require_finite(value, f"{name}[{venue}]") for value in values[venue])
        if len(row) != STEPS_PER_TRAJECTORY:
            raise ValueError(
                f"{name}[{venue}] must have {STEPS_PER_TRAJECTORY} entries"
            )
        frozen[venue] = row
    return MappingProxyType(frozen)


@dataclass(frozen=True)
class TrajectoryEnsemble:
    """Immutable coherent 48-step ensemble with dual price reconstruction."""
    cycle_id: str
    origin: OriginPrices
    masks: VenueStepMasks
    curve: ConditionalBubbleCurve
    latent_ids: tuple[str, ...]
    r_x_bps: tuple[tuple[float, ...], ...]
    r_h_bps: tuple[tuple[float, ...], ...]
    eps_b_bps: tuple[tuple[float, ...], ...]
    delta_b_bps: tuple[tuple[float, ...], ...]
    r_a_bps: tuple[tuple[float, ...], ...]
    cumulative_r_x_bps: tuple[tuple[float, ...], ...]
    cumulative_r_h_bps: tuple[tuple[float, ...], ...]
    cumulative_bubble_bps: tuple[tuple[float, ...], ...]
    cumulative_r_a_bps: tuple[tuple[float, ...], ...]
    a_direct_toman: tuple[tuple[float, ...], ...]
    a_independent_toman: tuple[tuple[float, ...], ...]
    jensen_centering_bps: tuple[float, ...]
    step_variance_bps2: tuple[float, ...]
    step_quantiles_bps: tuple[Mapping[str, float], ...]
    prob_max_up_hit: tuple[float, ...]
    prob_max_down_hit: tuple[float, ...]
    horizon_summaries: Mapping[int, HorizonSummary]
    barrier_upper_bps: float
    barrier_lower_bps: float
    is_tehran_closed_steps: tuple[bool, ...]
    missing_step_flags: tuple[bool, ...]
    reopen_jump_applied_steps: tuple[int, ...]
    max_bps_identity_err: float
    max_rel_price_recon_err: float
    generator_mode: str
    generator_metadata: Mapping[str, Any]
    factor_shift: FactorShift = FactorShift()
    desk_step_drifts: Mapping[str, tuple[float, ...]] = MappingProxyType({})

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "desk_step_drifts",
            _freeze_desk_step_drifts(self.desk_step_drifts),
        )

    @property
    def n_paths(self) -> int:
        return len(self.latent_ids)

    @property
    def n_steps(self) -> int:
        return len(self.step_variance_bps2)

    def horizon(self, horizon_minutes: int) -> HorizonSummary:
        try:
            return self.horizon_summaries[horizon_minutes]
        except KeyError as exc:
            raise KeyError(f"no horizon {horizon_minutes} in ensemble") from exc


def _jensen_linear(curve: ConditionalBubbleCurve) -> bool:
    return (
        curve.beta_up == curve.beta_down
        and curve.clip_min_bps is None
        and curve.clip_max_bps is None
    )


def simulate_trajectory_ensemble(
    origin: OriginPrices,
    masks: VenueStepMasks,
    curve: ConditionalBubbleCurve,
    innovations: LatentInnovations,
    *,
    cycle_id: str = "",
    factor_shift: FactorShift | None = None,
    barrier_upper_bps: float = 50.0,
    barrier_lower_bps: float = -50.0,
    missing_step_flags: Sequence[bool] = (),
    generator_metadata: Mapping[str, Any] | None = None,
    desk_step_drifts: Mapping[str, Sequence[float]] | None = None,
) -> TrajectoryEnsemble:
    """Simulate the coherent 48-step three-factor ensemble."""

    if not isinstance(origin, OriginPrices):
        raise TypeError("origin must be OriginPrices")
    if not isinstance(masks, VenueStepMasks):
        raise TypeError("masks must be VenueStepMasks")
    if not isinstance(curve, ConditionalBubbleCurve):
        raise TypeError("curve must be ConditionalBubbleCurve")
    if not isinstance(innovations, LatentInnovations):
        raise TypeError("innovations must be LatentInnovations")
    if not isinstance(cycle_id, str) or not cycle_id:
        raise ValueError("cycle_id must be a non-empty string")
    upper = _require_finite(barrier_upper_bps, "barrier_upper_bps")
    lower = _require_finite(barrier_lower_bps, "barrier_lower_bps")
    if upper <= 0.0 or lower >= 0.0:
        raise ValueError("barrier_upper_bps must be > 0 and barrier_lower_bps < 0")
    shift = factor_shift or FactorShift()
    if not isinstance(shift, FactorShift):
        raise TypeError("factor_shift must be a FactorShift")
    if missing_step_flags:
        missing = _bool_mask(missing_step_flags, "missing_step_flags")
    else:
        missing = (False,) * STEPS_PER_TRAJECTORY

    n_paths = innovations.n_paths
    rate_x = shift.xau_total_bps / float(STEPS_PER_TRAJECTORY)
    rate_h = shift.herat_total_bps / float(STEPS_PER_TRAJECTORY)
    rate_b = shift.bubble_total_bps / float(STEPS_PER_TRAJECTORY)
    drift = _freeze_desk_step_drifts(desk_step_drifts)
    drift_x = drift["XAU"]
    drift_h = drift["HERAT"]
    drift_b = drift["BUBBLE"]
    # ``P0-02``: the conditional flat curve is spread only across open Tehran
    # steps so a closed venue never receives an unconditional bubble drift.
    open_tehran_count = sum(1 for flag in masks.tehran_open if flag)
    flat_step = (
        curve.flat_p50_bps / float(open_tehran_count)
        if open_tehran_count > 0
        else 0.0
    )

    jumps_x = set(masks.reopen_steps("XAU"))
    jumps_h = set(masks.reopen_steps("HERAT"))
    applied_jumps = tuple(sorted(jumps_x | jumps_h | set(masks.reopen_steps("TEHRAN"))))

    r_x: list[list[float]] = []
    r_h: list[list[float]] = []
    eps_b: list[list[float]] = []
    r_par: list[list[float]] = []
    for path in range(n_paths):
        row_x: list[float] = []
        row_h: list[float] = []
        row_e: list[float] = []
        row_p: list[float] = []
        running = 0.0
        for step in range(STEPS_PER_TRAJECTORY):
            raw_x = innovations.r_x_bps[path][step] + rate_x + drift_x[step]
            raw_h = innovations.r_h_bps[path][step] + rate_h + drift_h[step]
            if not masks.xau_open[step] and step not in jumps_x:
                raw_x = 0.0
            if not masks.herat_open[step] and step not in jumps_h:
                raw_h = 0.0
            raw_e = innovations.eps_b_bps[path][step] + rate_b + drift_b[step]
            row_x.append(raw_x)
            row_h.append(raw_h)
            row_e.append(raw_e)
            if masks.tehran_open[step]:
                running += raw_x + raw_h
            row_p.append(running)
        r_x.append(row_x)
        r_h.append(row_h)
        eps_b.append(row_e)
        r_par.append(row_p)

    jensen: list[float] = [0.0] * STEPS_PER_TRAJECTORY
    if not _jensen_linear(curve):
        for step in range(STEPS_PER_TRAJECTORY):
            if not masks.tehran_open[step]:
                continue
            increments: list[float] = []
            for path in range(n_paths):
                prev = r_par[path][step - 1] if step > 0 else 0.0
                increments.append(
                    curve.absorption_only(r_par[path][step])
                    - curve.absorption_only(prev)
                )
            mean_increment = _mean(increments)
            prev_means = _mean(
                [
                    r_par[path][step - 1] if step > 0 else 0.0
                    for path in range(n_paths)
                ]
            )
            mean_par = _mean([r_par[path][step] for path in range(n_paths)])
            center = curve.absorption_only(mean_par) - curve.absorption_only(
                prev_means
            )
            jensen[step] = mean_increment - center

    delta_b: list[list[float]] = []
    r_a: list[list[float]] = []
    cum_x: list[list[float]] = []
    cum_h: list[list[float]] = []
    cum_b: list[list[float]] = []
    cum_a: list[list[float]] = []
    a_direct: list[list[float]] = []
    a_indep: list[list[float]] = []
    identity_err = 0.0
    recon_err = 0.0
    for path in range(n_paths):
        row_db: list[float] = []
        row_ra: list[float] = []
        row_cx: list[float] = []
        row_ch: list[float] = []
        row_cb: list[float] = []
        row_ca: list[float] = []
        row_ad: list[float] = []
        row_ai: list[float] = []
        acc_x = acc_h = acc_b = acc_a = 0.0
        for step in range(STEPS_PER_TRAJECTORY):
            rx = r_x[path][step]
            rh = r_h[path][step]
            if masks.tehran_open[step]:
                prev_par = r_par[path][step - 1] if step > 0 else 0.0
                absorption = curve.absorption_only(
                    r_par[path][step]
                ) - curve.absorption_only(prev_par)
                db = flat_step + absorption + eps_b[path][step] - jensen[step]
            else:
                db = -(rx + rh)
            ra = rx + rh + db
            acc_x += rx
            acc_h += rh
            acc_b += db
            acc_a += ra
            row_db.append(db)
            row_ra.append(ra)
            row_cx.append(acc_x)
            row_ch.append(acc_h)
            row_cb.append(acc_b)
            row_ca.append(acc_a)
            identity_err = max(identity_err, abs(acc_a - (acc_x + acc_h + acc_b)))
            direct = origin.abshodeh_toman * math.exp(acc_a / 10000.0)
            x_price = origin.xau_usd * math.exp(acc_x / 10000.0)
            h_price = origin.herat_toman * math.exp(acc_h / 10000.0)
            indep = compute_official_parity_toman(x_price, h_price) * math.exp(
                (origin.bubble_log_0_bps + acc_b) / 10000.0
            )
            row_ad.append(direct)
            row_ai.append(indep)
            recon_err = max(recon_err, abs(direct - indep) / max(abs(direct), 1e-300))
        delta_b.append(row_db)
        r_a.append(row_ra)
        cum_x.append(row_cx)
        cum_h.append(row_ch)
        cum_b.append(row_cb)
        cum_a.append(row_ca)
        a_direct.append(row_ad)
        a_indep.append(row_ai)

    step_variance = tuple(
        _variance([cum_a[i][step] for i in range(n_paths)])
        for step in range(STEPS_PER_TRAJECTORY)
    )
    step_quantiles = tuple(
        _quantiles([cum_a[i][step] for i in range(n_paths)])
        for step in range(STEPS_PER_TRAJECTORY)
    )
    hit_up: list[float] = []
    hit_down: list[float] = []
    for step in range(STEPS_PER_TRAJECTORY):
        ups = 0
        downs = 0
        for path in range(n_paths):
            running_max = max(cum_a[path][: step + 1])
            running_min = min(cum_a[path][: step + 1])
            if running_max >= upper:
                ups += 1
            if running_min <= lower:
                downs += 1
        hit_up.append(ups / float(n_paths))
        hit_down.append(downs / float(n_paths))

    summaries: dict[int, HorizonSummary] = {}
    for horizon in HORIZONS_MINUTES:
        index = HORIZON_STEP_INDEX[horizon] - 1
        values = [cum_a[path][index] for path in range(n_paths)]
        variance = _variance(values)
        summaries[horizon] = HorizonSummary(
            horizon_minutes=horizon,
            step_index=index,
            quantiles_bps=step_quantiles[index],
            p50_bps=_quantile(values, 0.5),
            sigma_bps=math.sqrt(max(variance, 0.0)),
            variance_bps2=variance,
            prob_up=sum(1 for value in values if value > 0.0) / float(n_paths),
            prob_down=sum(1 for value in values if value < 0.0) / float(n_paths),
            prob_max_up_hit=hit_up[index],
            prob_max_down_hit=hit_down[index],
            barrier_upper_bps=upper,
            barrier_lower_bps=lower,
        )

    metadata = dict(generator_metadata or innovations.provenance)
    metadata.setdefault("generator_mode", innovations.generator_mode)
    metadata.setdefault("n_paths", n_paths)
    return TrajectoryEnsemble(
        cycle_id=cycle_id,
        origin=origin,
        masks=masks,
        curve=curve,
        latent_ids=tuple(f"z:{index:04d}" for index in range(n_paths)),
        r_x_bps=tuple(tuple(row) for row in r_x),
        r_h_bps=tuple(tuple(row) for row in r_h),
        eps_b_bps=tuple(tuple(row) for row in eps_b),
        delta_b_bps=tuple(tuple(row) for row in delta_b),
        r_a_bps=tuple(tuple(row) for row in r_a),
        cumulative_r_x_bps=tuple(tuple(row) for row in cum_x),
        cumulative_r_h_bps=tuple(tuple(row) for row in cum_h),
        cumulative_bubble_bps=tuple(tuple(row) for row in cum_b),
        cumulative_r_a_bps=tuple(tuple(row) for row in cum_a),
        a_direct_toman=tuple(tuple(row) for row in a_direct),
        a_independent_toman=tuple(tuple(row) for row in a_indep),
        jensen_centering_bps=tuple(jensen),
        step_variance_bps2=step_variance,
        step_quantiles_bps=step_quantiles,
        prob_max_up_hit=tuple(hit_up),
        prob_max_down_hit=tuple(hit_down),
        horizon_summaries=MappingProxyType(dict(sorted(summaries.items()))),
        barrier_upper_bps=upper,
        barrier_lower_bps=lower,
        is_tehran_closed_steps=tuple(not open_ for open_ in masks.tehran_open),
        missing_step_flags=missing,
        reopen_jump_applied_steps=applied_jumps,
        max_bps_identity_err=identity_err,
        max_rel_price_recon_err=recon_err,
        generator_mode=innovations.generator_mode,
        generator_metadata=MappingProxyType(metadata),
        factor_shift=shift,
        desk_step_drifts=drift,
    )


def validate_trajectory_ensemble(
    ensemble: TrajectoryEnsemble,
    *,
    identity_tolerance: float = 1e-9,
    price_tolerance: float = 1e-10,
) -> TrajectoryEnsemble:
    """Fail-closed validation that explicitly allows non-monotonic variance."""

    if not isinstance(ensemble, TrajectoryEnsemble):
        raise TypeError("ensemble must be a TrajectoryEnsemble")
    n_paths = ensemble.n_paths
    if n_paths <= 0:
        raise ContractViolation("EMPTY_TRAJECTORY", "ensemble has no paths")
    if ensemble.n_steps != STEPS_PER_TRAJECTORY:
        raise ContractViolation(
            "STEP_COUNT",
            f"expected {STEPS_PER_TRAJECTORY} steps, got {ensemble.n_steps}",
        )
    for name in (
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
    ):
        grid = getattr(ensemble, name)
        if len(grid) != n_paths:
            raise ContractViolation("PATH_COUNT", f"{name} has {len(grid)} paths")
        for row in grid:
            if len(row) != STEPS_PER_TRAJECTORY:
                raise ContractViolation("STEP_COUNT", f"{name} row has {len(row)} steps")
            for value in row:
                if not math.isfinite(value):
                    raise ContractViolation("NONFINITE_TRAJECTORY", f"{name} value")
    if (
        len(ensemble.step_variance_bps2) != STEPS_PER_TRAJECTORY
        or len(ensemble.step_quantiles_bps) != STEPS_PER_TRAJECTORY
        or len(ensemble.prob_max_up_hit) != STEPS_PER_TRAJECTORY
        or len(ensemble.prob_max_down_hit) != STEPS_PER_TRAJECTORY
    ):
        raise ContractViolation(
            "STEP_COUNT", "step arrays must have 48 steps"
        )
    if set(ensemble.horizon_summaries) != set(HORIZONS_MINUTES):
        raise ContractViolation(
            "HORIZON_PREFIX_MISMATCH",
            f"expected horizons {HORIZONS_MINUTES}, got "
            f"{sorted(ensemble.horizon_summaries)}",
        )
    for step in range(STEPS_PER_TRAJECTORY):
        variance = ensemble.step_variance_bps2[step]
        if not math.isfinite(variance) or variance < 0.0:
            raise ContractViolation(
                "NEGATIVE_VARIANCE", f"step {step} variance {variance}"
            )
        for key in QUANTILE_KEYS:
            value = ensemble.step_quantiles_bps[step][key]
            if not math.isfinite(value):
                raise ContractViolation("NONFINITE_QUANTILES", f"step {step} {key}")
    for step in range(STEPS_PER_TRAJECTORY):
        validate_quantiles(ensemble.step_quantiles_bps[step])

    if n_paths >= 2:
        columns = [
            [ensemble.cumulative_r_a_bps[path][step] for path in range(n_paths)]
            for step in range(STEPS_PER_TRAJECTORY)
        ]
        centers = [_mean(column) for column in columns]
        covariance = [
            [0.0] * STEPS_PER_TRAJECTORY for _ in range(STEPS_PER_TRAJECTORY)
        ]
        for a in range(STEPS_PER_TRAJECTORY):
            for b in range(a, STEPS_PER_TRAJECTORY):
                value = math.fsum(
                    (columns[a][i] - centers[a]) * (columns[b][i] - centers[b])
                    for i in range(n_paths)
                ) / float(n_paths - 1)
                covariance[a][b] = value
                covariance[b][a] = value
        if not _is_psd_covariance(covariance):
            raise ContractViolation(
                "COVARIANCE_NOT_PSD", "cumulative step covariance is not PSD"
            )

    for horizon, summary in ensemble.horizon_summaries.items():
        index = HORIZON_STEP_INDEX.get(horizon)
        if index is None:
            raise ContractViolation("UNKNOWN_HORIZON", f"horizon {horizon}")
        if summary.step_index != index - 1:
            raise ContractViolation(
                "HORIZON_PREFIX_MISMATCH", f"horizon {horizon} index mismatch"
            )
        values = [
            ensemble.cumulative_r_a_bps[path][index - 1] for path in range(n_paths)
        ]
        expected_quantiles = _quantiles(values)
        for key in QUANTILE_KEYS:
            if abs(summary.quantiles_bps[key] - expected_quantiles[key]) > 1e-9:
                raise ContractViolation(
                    "HORIZON_PREFIX_MISMATCH",
                    f"horizon {horizon} {key} does not match steps[{index - 1}]",
                )
            if (
                abs(
                    ensemble.step_quantiles_bps[index - 1][key]
                    - expected_quantiles[key]
                )
                > 1e-9
            ):
                raise ContractViolation(
                    "HORIZON_PREFIX_MISMATCH",
                    f"step quantiles[{index - 1}] {key} mismatch",
                )
        expected_variance = _variance(values)
        if abs(summary.variance_bps2 - expected_variance) > 1e-9:
            raise ContractViolation(
                "HORIZON_PREFIX_MISMATCH", f"horizon {horizon} variance mismatch"
            )
        if abs(summary.prob_max_up_hit - ensemble.prob_max_up_hit[index - 1]) > 1e-12:
            raise ContractViolation(
                "HIT_PROBABILITY", f"horizon {horizon} up hit mismatch"
            )
        if (
            abs(summary.prob_max_down_hit - ensemble.prob_max_down_hit[index - 1])
            > 1e-12
        ):
            raise ContractViolation(
                "HIT_PROBABILITY", f"horizon {horizon} down hit mismatch"
            )
        validate_quantiles(summary.quantiles_bps)

    for step in range(1, STEPS_PER_TRAJECTORY):
        if ensemble.prob_max_up_hit[step] + 1e-12 < ensemble.prob_max_up_hit[step - 1]:
            raise ContractViolation(
                "HIT_PROBABILITY_MONOTONICITY",
                f"up hit probability fell at step {step}",
            )
        if (
            ensemble.prob_max_down_hit[step] + 1e-12
            < ensemble.prob_max_down_hit[step - 1]
        ):
            raise ContractViolation(
                "HIT_PROBABILITY_MONOTONICITY",
                f"down hit probability fell at step {step}",
            )

    if len(ensemble.jensen_centering_bps) != STEPS_PER_TRAJECTORY:
        raise ContractViolation("STEP_COUNT", "jensen centering length mismatch")
    if len(ensemble.is_tehran_closed_steps) != STEPS_PER_TRAJECTORY:
        raise ContractViolation("STEP_COUNT", "tehran close flags length mismatch")
    if len(ensemble.missing_step_flags) != STEPS_PER_TRAJECTORY:
        raise ContractViolation("STEP_COUNT", "missing flags length mismatch")
    if any(
        a and b
        for a, b in zip(ensemble.is_tehran_closed_steps, ensemble.missing_step_flags)
    ):
        raise ContractViolation(
            "CLOSED_MISSING_FLAG_COLLISION",
            "modeled Tehran close must be recorded separately from missing data",
        )

    recomputed_identity = 0.0
    recomputed_price = 0.0
    for path in range(n_paths):
        for step in range(STEPS_PER_TRAJECTORY):
            total = (
                ensemble.cumulative_r_x_bps[path][step]
                + ensemble.cumulative_r_h_bps[path][step]
                + ensemble.cumulative_bubble_bps[path][step]
            )
            recomputed_identity = max(
                recomputed_identity,
                abs(ensemble.cumulative_r_a_bps[path][step] - total),
            )
            direct = ensemble.a_direct_toman[path][step]
            indep = ensemble.a_independent_toman[path][step]
            recomputed_price = max(
                recomputed_price, abs(direct - indep) / max(abs(direct), 1e-300)
            )
    if (
        recomputed_identity > identity_tolerance
        or ensemble.max_bps_identity_err > identity_tolerance
    ):
        raise ContractViolation(
            "BPS_IDENTITY_ERROR",
            f"identity error {max(recomputed_identity, ensemble.max_bps_identity_err)}",
        )
    if (
        recomputed_price > price_tolerance
        or ensemble.max_rel_price_recon_err > price_tolerance
    ):
        raise ContractViolation(
            "PRICE_RECONSTRUCTION_ERROR",
            "price reconstruction error "
            f"{max(recomputed_price, ensemble.max_rel_price_recon_err)}",
        )
    return ensemble


def classify_barrier_outcome(
    high_bps: float,
    low_bps: float,
    close_bps: float,
    *,
    upper_barrier_bps: float,
    lower_barrier_bps: float,
) -> str:
    """Classify one 5m bar against both barriers without inventing order."""

    high = _require_finite(high_bps, "high_bps")
    low = _require_finite(low_bps, "low_bps")
    close = _require_finite(close_bps, "close_bps")
    upper = _require_finite(upper_barrier_bps, "upper_barrier_bps")
    lower = _require_finite(lower_barrier_bps, "lower_barrier_bps")
    if high < low:
        raise ValueError("high_bps must be >= low_bps")
    if upper <= lower:
        raise ValueError("upper_barrier_bps must be > lower_barrier_bps")
    hit_up = high >= upper
    hit_down = low <= lower
    if hit_up and hit_down:
        return BARRIER_OUTCOME_AMBIGUOUS
    if hit_up:
        return BARRIER_OUTCOME_INTRABAR_UP
    if hit_down:
        return BARRIER_OUTCOME_INTRABAR_DOWN
    if close >= upper or close <= lower:
        return BARRIER_OUTCOME_CLOSE_ONLY
    return BARRIER_OUTCOME_INTRABAR_NONE


@dataclass(frozen=True)
class TrajectoryPathScore:
    path_index: int
    energy_score: float
    max_up_excursion_bps: float
    max_down_excursion_bps: float
    first_passage_step: int | None
    reversal_detected: bool
    time_to_threshold_minutes: float | None


@dataclass(frozen=True)
class TrajectoryScoreSet:
    energy_score: float
    n_paths: int
    path_scores: tuple[TrajectoryPathScore, ...]
    barrier_upper_bps: float
    barrier_lower_bps: float


def _validate_paths(
    paths: Sequence[Sequence[float]], name: str = "paths"
) -> tuple[tuple[float, ...], ...]:
    if isinstance(paths, (str, bytes)) or not isinstance(paths, Sequence):
        raise TypeError(f"{name} must be a sequence of path vectors")
    rows = tuple(tuple(row) for row in paths)
    if not rows:
        raise ContractViolation("EMPTY_TRAJECTORY", f"{name} is empty")
    for row in rows:
        if len(row) != STEPS_PER_TRAJECTORY:
            raise ContractViolation(
                "STEP_COUNT", f"{name} rows must have {STEPS_PER_TRAJECTORY} steps"
            )
        for value in row:
            if not math.isfinite(_require_finite(value, f"{name} value")):
                raise ContractViolation("NONFINITE_TRAJECTORY", f"{name} value")
    return rows


def score_trajectory_paths(
    paths: Sequence[Sequence[float]],
    realized_returns_bps: Sequence[float],
    *,
    barrier_upper_bps: float = 50.0,
    barrier_lower_bps: float = -50.0,
) -> TrajectoryScoreSet:
    """Strictly proper Euclidean Energy Score plus pathwise excursion metrics."""

    rows = _validate_paths(paths)
    realized = tuple(
        _require_finite(value, "realized_returns_bps")
        for value in realized_returns_bps
    )
    if len(realized) != STEPS_PER_TRAJECTORY:
        raise ContractViolation(
            "STEP_COUNT",
            f"realized vector must have {STEPS_PER_TRAJECTORY} steps",
        )
    upper = _require_finite(barrier_upper_bps, "barrier_upper_bps")
    lower = _require_finite(barrier_lower_bps, "barrier_lower_bps")

    distances_to_realized = [
        math.sqrt(math.fsum((a - b) ** 2 for a, b in zip(row, realized)))
        for row in rows
    ]
    pairwise = 0.0
    for i in range(len(rows)):
        for j in range(len(rows)):
            pairwise += math.sqrt(
                math.fsum((a - b) ** 2 for a, b in zip(rows[i], rows[j]))
            )
    pairwise /= float(len(rows) * len(rows))
    energy = _mean(distances_to_realized) - 0.5 * pairwise

    path_scores: list[TrajectoryPathScore] = []
    for index, row in enumerate(rows):
        cumulative = 0.0
        maximum = -math.inf
        minimum = math.inf
        first_passage: int | None = None
        direction = 0
        reversal = False
        for step, value in enumerate(row):
            cumulative += value
            maximum = max(maximum, cumulative)
            minimum = min(minimum, cumulative)
            if first_passage is None and (
                cumulative >= upper or cumulative <= lower
            ):
                first_passage = step + 1
                direction = 1 if cumulative >= upper else -1
            elif first_passage is not None and direction != 0:
                if cumulative * direction < 0.0:
                    reversal = True
        path_scores.append(
            TrajectoryPathScore(
                path_index=index,
                energy_score=distances_to_realized[index] - 0.5 * pairwise,
                max_up_excursion_bps=max(maximum, 0.0),
                max_down_excursion_bps=min(minimum, 0.0),
                first_passage_step=first_passage,
                reversal_detected=reversal,
                time_to_threshold_minutes=(
                    None if first_passage is None else 5.0 * first_passage
                ),
            )
        )
    return TrajectoryScoreSet(
        energy_score=energy,
        n_paths=len(rows),
        path_scores=tuple(path_scores),
        barrier_upper_bps=upper,
        barrier_lower_bps=lower,
    )


@dataclass(frozen=True)
class MatchedAnchor:
    """One settled anchor with its raw (possibly abstained) path set."""

    anchor_id: str
    paths: tuple[tuple[float, ...], ...] | None
    abstained: bool = False
    realized_returns_bps: tuple[float, ...] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.anchor_id, str) or not self.anchor_id:
            raise ValueError("anchor_id must be a non-empty string")
        if not isinstance(self.abstained, bool):
            raise TypeError("abstained must be a bool")
        if self.paths is not None:
            object.__setattr__(self, "paths", _validate_paths(self.paths, "anchor paths"))
        if self.realized_returns_bps is not None:
            realized = tuple(
                _require_finite(value, "realized_returns_bps")
                for value in self.realized_returns_bps
            )
            if len(realized) != STEPS_PER_TRAJECTORY:
                raise ValueError(
                    "realized_returns_bps must have "
                    f"{STEPS_PER_TRAJECTORY} entries"
                )
            object.__setattr__(self, "realized_returns_bps", realized)


@dataclass(frozen=True)
class MatchedAbstentionSummary:
    raw_forecast_score: float
    deployed_fallback_score: float
    active_call_coverage: float
    n_total: int
    n_active: int
    n_abstained: int
    deployed_policy_score: float = 0.0
    active_only_score: float | None = None


def summarize_matched_abstention_scores(
    anchors: Sequence[MatchedAnchor],
    realized_returns_bps: Sequence[float],
    fallback_paths: Sequence[Sequence[float]],
    *,
    barrier_upper_bps: float = 50.0,
    barrier_lower_bps: float = -50.0,
) -> MatchedAbstentionSummary:
    """Score every anchor including abstentions against the deployed fallback."""

    anchors = tuple(anchors)
    if not anchors:
        raise ContractViolation("EMPTY_ANCHOR_SET", "no matched anchors supplied")
    fallback = _validate_paths(fallback_paths, "fallback_paths")
    raw_scores: list[float] = []
    fallback_scores: list[float] = []
    deployed_policy_scores: list[float] = []
    active_scores: list[float] = []
    n_active = 0
    n_abstained = 0
    for anchor in anchors:
        if not isinstance(anchor, MatchedAnchor):
            raise TypeError("anchors must be MatchedAnchor instances")
        # ``P1-17``: each anchor may own its realized return path.
        anchor_realized = (
            anchor.realized_returns_bps
            if anchor.realized_returns_bps is not None
            else realized_returns_bps
        )
        fb_score = score_trajectory_paths(
            fallback,
            anchor_realized,
            barrier_upper_bps=barrier_upper_bps,
            barrier_lower_bps=barrier_lower_bps,
        ).energy_score
        fallback_scores.append(fb_score)
        path_score = (
            score_trajectory_paths(
                anchor.paths,
                anchor_realized,
                barrier_upper_bps=barrier_upper_bps,
                barrier_lower_bps=barrier_lower_bps,
            ).energy_score
            if anchor.paths is not None
            else None
        )
        # The raw 3-view comparison always keeps the anchor's own path score
        # (even for abstained anchors) so the views never collapse into one.
        raw_scores.append(path_score if path_score is not None else fb_score)
        if anchor.abstained:
            n_abstained += 1
            deployed_policy_scores.append(fb_score)
            continue
        if path_score is None:
            raise ContractViolation(
                "MISSING_ACTIVE_PATHS", f"active anchor {anchor.anchor_id} has no paths"
            )
        n_active += 1
        deployed_policy_scores.append(path_score)
        active_scores.append(path_score)
    return MatchedAbstentionSummary(
        raw_forecast_score=_mean(raw_scores),
        deployed_fallback_score=_mean(fallback_scores),
        active_call_coverage=n_active / float(len(anchors)),
        n_total=len(anchors),
        n_active=n_active,
        n_abstained=n_abstained,
        deployed_policy_score=_mean(deployed_policy_scores),
        active_only_score=(
            _mean(active_scores) if active_scores else None
        ),
    )


@dataclass(frozen=True)
class ConflictAssessment:
    tested_evidence_id: str
    expected_bubble_bps: float
    expected_total_bps: float
    signed_residual_bps: float
    severity_bps: float
    abstain_triggered: bool
    conflict_threshold_bps: float
    min_calibrated_edge_bps: float
    remaining_edge_bps: float


def evaluate_post_absorption_conflict(
    *,
    tested_evidence_id: str,
    reference_curve: ConditionalBubbleCurve,
    tested_bubble_observation_bps: float,
    parity_forecast_bps: float,
    remaining_edge_bps: float,
    conflict_threshold_bps: float,
    min_calibrated_edge_bps: float,
    is_realized_outcome: bool = False,
    observed_epoch: int | None = None,
    information_cutoff_epoch: int | None = None,
) -> ConflictAssessment:
    """Strictly ex-ante post-absorption conflict gate (runs before 4B)."""

    if not isinstance(tested_evidence_id, str) or not tested_evidence_id:
        raise ValueError("tested_evidence_id must be a non-empty string")
    if not isinstance(reference_curve, ConditionalBubbleCurve):
        raise TypeError("reference_curve must be a ConditionalBubbleCurve")
    if tested_evidence_id in reference_curve.fitted_evidence_ids:
        raise ContractViolation(
            "CONFLICT_SELF_CONTAMINATION",
            f"evidence {tested_evidence_id!r} was used to fit the reference curve",
        )
    if is_realized_outcome:
        raise ContractViolation(
            "REALIZED_MOVE_IN_EX_ANTE_CONFLICT",
            "realized outcome cannot be evaluated as an ex-ante conflict",
        )
    if observed_epoch is not None:
        _require_int(observed_epoch, "observed_epoch", min_value=0)
        if information_cutoff_epoch is None:
            raise ValueError(
                "information_cutoff_epoch is required when observed_epoch is given"
            )
        _require_int(
            information_cutoff_epoch, "information_cutoff_epoch", min_value=0
        )
        if observed_epoch > information_cutoff_epoch:
            raise ContractViolation(
                "REALIZED_MOVE_IN_EX_ANTE_CONFLICT",
                f"observed_epoch {observed_epoch} > cutoff {information_cutoff_epoch}",
            )
    elif information_cutoff_epoch is not None:
        _require_int(
            information_cutoff_epoch, "information_cutoff_epoch", min_value=0
        )

    observation = _require_finite(
        tested_bubble_observation_bps, "tested_bubble_observation_bps"
    )
    parity = _require_finite(parity_forecast_bps, "parity_forecast_bps")
    remaining = _require_finite(remaining_edge_bps, "remaining_edge_bps")
    threshold = _require_positive(conflict_threshold_bps, "conflict_threshold_bps")
    min_edge = _require_positive(
        min_calibrated_edge_bps, "min_calibrated_edge_bps"
    )
    expected_bubble = reference_curve.expected_delta_bps(parity)
    expected_total = parity + expected_bubble
    residual = observation - expected_bubble
    severity = abs(residual)
    abstain = severity >= threshold and remaining < min_edge
    return ConflictAssessment(
        tested_evidence_id=tested_evidence_id,
        expected_bubble_bps=expected_bubble,
        expected_total_bps=expected_total,
        signed_residual_bps=residual,
        severity_bps=severity,
        abstain_triggered=abstain,
        conflict_threshold_bps=threshold,
        min_calibrated_edge_bps=min_edge,
        remaining_edge_bps=remaining,
    )


@dataclass(frozen=True)
class SeedSensitivityReport:
    seed_p50_bps: Mapping[str, Mapping[int, float]]
    max_abs_drift_bps: float
    n_seeds: int


def evaluate_seed_sensitivity(
    *,
    origin: OriginPrices,
    masks: VenueStepMasks,
    curve: ConditionalBubbleCurve,
    cycle_id: str,
    n_paths: int,
    seed_tags: Sequence[str],
    covariance: Sequence[Sequence[float]],
    origin_close_epoch: int = 0,
    barrier_upper_bps: float = 50.0,
    barrier_lower_bps: float = -50.0,
) -> SeedSensitivityReport:
    """Quantile drift across independent clean seeds for one covariance."""

    tags = tuple(seed_tags)
    if len(tags) < 2:
        raise ValueError("seed sensitivity requires at least two seed tags")
    result: dict[str, Mapping[int, float]] = {}
    medians: dict[int, list[float]] = {horizon: [] for horizon in HORIZONS_MINUTES}
    for tag in tags:
        if not isinstance(tag, str) or not tag:
            raise ValueError("seed tags must be non-empty strings")
        grid = SharedLatentGrid(
            cycle_id=cycle_id,
            origin_close_epoch=origin_close_epoch,
            n_paths=n_paths,
            seed_tag=tag,
        )
        innovations = gaussian_fallback(grid, covariance)
        ensemble = simulate_trajectory_ensemble(
            origin,
            masks,
            curve,
            innovations,
            cycle_id=cycle_id,
            barrier_upper_bps=barrier_upper_bps,
            barrier_lower_bps=barrier_lower_bps,
        )
        per_horizon = {
            horizon: ensemble.horizon(horizon).p50_bps
            for horizon in HORIZONS_MINUTES
        }
        result[tag] = MappingProxyType(per_horizon)
        for horizon, value in per_horizon.items():
            medians[horizon].append(value)
    drift = 0.0
    for horizon, values in medians.items():
        drift = max(drift, max(values) - min(values))
    return SeedSensitivityReport(
        seed_p50_bps=MappingProxyType(result),
        max_abs_drift_bps=drift,
        n_seeds=len(tags),
    )


_FACTOR_TARGETS = ("XAU", "HERAT", "BUBBLE")
_CONSUMER_NODE_PREFIX = "pod_v32.4a"


def _venue_state_token(open_: bool) -> str:
    return "OPEN" if open_ else "CLOSED"


@dataclass(frozen=True)
class PillarInput:
    """One consumed pillar contribution (residual-only, typed)."""

    pillar_id: str
    desk: str
    target_factor: str
    delta_bps: float = 0.0
    common_cause_id: str | None = None
    sigma_multiplier: float = 1.0
    evidence_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name in ("pillar_id", "desk"):
            if not isinstance(getattr(self, name), str) or not getattr(self, name):
                raise ValueError(f"{name} must be a non-empty string")
        target = self.target_factor.upper()
        if target not in _FACTOR_TARGETS:
            raise ValueError(f"target_factor must be one of {_FACTOR_TARGETS}")
        object.__setattr__(self, "target_factor", target)
        object.__setattr__(
            self, "delta_bps", _require_finite(self.delta_bps, "delta_bps")
        )
        multiplier = _require_positive(self.sigma_multiplier, "sigma_multiplier")
        if multiplier < 1.0:
            raise ValueError("sigma_multiplier must be >= 1.0 (never shrink)")
        object.__setattr__(self, "sigma_multiplier", multiplier)
        if self.common_cause_id is not None and (
            not isinstance(self.common_cause_id, str) or not self.common_cause_id
        ):
            raise ValueError("common_cause_id must be None or a non-empty string")
        object.__setattr__(
            self, "evidence_ids", _freeze_str_tuple(self.evidence_ids, "evidence_ids")
        )


@dataclass(frozen=True)
class PillarLedgerEntry:
    pillar_id: str
    desk: str
    target_factor: str
    delta_bps: float
    common_cause_id: str | None
    sigma_multiplier: float
    widening_applied: bool
    evidence_ids: tuple[str, ...]


@dataclass(frozen=True)
class SafetyEvent:
    code: str
    detail: str = ""


@dataclass(frozen=True)
class Trajectory4AResult:
    cycle_id: str
    origin: OriginPrices
    decisions: Mapping[int, DecisionSpec]
    ensemble: TrajectoryEnsemble | None
    innovations: LatentInnovations | None
    horizon_quantiles_bps: Mapping[int, Mapping[str, float]]
    messages: Mapping[int, PodMessage]
    consumption_records: tuple[ConsumptionRecord, ...]
    pillar_ledger: tuple[PillarLedgerEntry, ...]
    applied_common_cause_ids: tuple[str, ...]
    common_cause_sigma_multipliers: Mapping[str, float]
    duplicate_widening_suppressed: tuple[str, ...]
    safety_events: tuple[SafetyEvent, ...]
    abstain_reason: str | None
    widening_factor: float
    generator_mode: str

    @property
    def has_factor_paths(self) -> bool:
        return self.ensemble is not None and self.innovations is not None

    @property
    def is_abstained(self) -> bool:
        return self.abstain_reason is not None

    def quantiles(self, horizon_minutes: int) -> Mapping[str, float] | None:
        return self.horizon_quantiles_bps.get(horizon_minutes)

    def message(self, horizon_minutes: int) -> PodMessage | None:
        return self.messages.get(horizon_minutes)


def _build_horizon_message(
    *,
    cycle: CycleSnapshot,
    decision: DecisionSpec,
    quantiles: Mapping[str, float],
    common_cause_ids: Sequence[str],
    abstained: bool,
    masks: VenueStepMasks | None = None,
    emitted_epoch: int | None = None,
    first_readable_epoch: int | None = None,
    parent_ids: Sequence[str] = (),
    evidence_ids: Sequence[str] = (),
    abstain_reason: str | None = None,
) -> PodMessage:
    from .contracts import AuthorityKey

    tehran_open = masks.tehran_open[0] if masks is not None else True
    herat_open = masks.herat_open[0] if masks is not None else True
    xau_open = masks.xau_open[0] if masks is not None else True
    availability_mask = f"{int(xau_open)}{int(herat_open)}{int(tehran_open)}"
    emitted = decision.origin_close_epoch if emitted_epoch is None else emitted_epoch
    first_readable = emitted if first_readable_epoch is None else first_readable_epoch
    # ``P1-16``: abstention is a distinct, policy-only variant.  ``PodMessage``
    # only admits numeric kinds for a derived total, so the payload stays
    # ``FULL_DISTRIBUTION`` (zero quantiles) while authority is policy-only.
    if abstained:
        variant = f"abstain:{abstain_reason or 'ABSTAIN'}"
        capabilities = resolve_capability_grant(
            ("decision_policy",), declared_capabilities=("decision_policy",)
        )
    else:
        variant = "trajectory"
        capabilities = resolve_capability_grant(
            ("center",), declared_capabilities=("center",)
        )
    authority = AuthorityKey(
        source="POD_4A",
        variant=variant,
        model_version="4a-coherent-48step",
        feature_version="stage3",
        output_kind="FULL_DISTRIBUTION",
        target=TOTAL_TARGET,
        horizon=str(decision.horizon_minutes),
        three_venue_state=(
            f"TEHRAN_{_venue_state_token(tehran_open)}|"
            f"HERAT_{_venue_state_token(herat_open)}|"
            f"XAU_{_venue_state_token(xau_open)}"
        ),
        availability_mask=availability_mask,
        policy_version="policy-v32-stage3",
    )
    return PodMessage(
        artifact_id=f"4a:{cycle.cycle_id}:{decision.decision_id}",
        cycle_id=cycle.cycle_id,
        decision_id=decision.decision_id,
        authority_key=authority,
        emitted_epoch=emitted,
        first_readable_epoch=first_readable,
        expiry_epoch=decision.target_close_epoch,
        model_available=True,
        units="bps",
        validity="VALID",
        support=48,
        output_kind="FULL_DISTRIBUTION",
        target=TOTAL_TARGET,
        predicts_abshodeh_return=True,
        capabilities=capabilities,
        quantiles_bps=dict(quantiles),
        parent_ids=tuple(parent_ids),
        evidence_ids=tuple(evidence_ids),
        common_cause_ids=tuple(common_cause_ids),
    )


def run_4a_trajectory_cycle(
    *,
    cycle: CycleSnapshot,
    decisions: Mapping[int, DecisionSpec],
    origin: OriginPrices,
    masks: VenueStepMasks,
    curve: ConditionalBubbleCurve,
    innovations: LatentInnovations,
    messages: Mapping[tuple[str, int], PodMessage] | None = None,
    pillar_inputs: Sequence[PillarInput] = (),
    conflicts: Sequence[ConflictAssessment] = (),
    shield_active: bool = False,
    bazaar_closure: bool = False,
    consumed_epoch_by_horizon: Mapping[int, int] | None = None,
    consumer_node_prefix: str = _CONSUMER_NODE_PREFIX,
    barrier_upper_bps: float = 50.0,
    barrier_lower_bps: float = -50.0,
    reopen_gap_floor_bps: float | None = None,
    strict_reopen_gap_guard: bool = False,
) -> Trajectory4AResult:
    """Run one coherent ``4A`` cycle and emit derived horizon messages."""

    if not isinstance(cycle, CycleSnapshot):
        raise TypeError("cycle must be a CycleSnapshot")
    if not isinstance(origin, OriginPrices):
        raise TypeError("origin must be OriginPrices")
    if not isinstance(masks, VenueStepMasks):
        raise TypeError("masks must be VenueStepMasks")
    if not isinstance(curve, ConditionalBubbleCurve):
        raise TypeError("curve must be ConditionalBubbleCurve")
    if not isinstance(innovations, LatentInnovations):
        raise TypeError("innovations must be LatentInnovations")
    for name, value in (
        ("shield_active", shield_active),
        ("bazaar_closure", bazaar_closure),
    ):
        if not isinstance(value, bool):
            raise TypeError(f"{name} must be a bool")

    decision_map: dict[int, DecisionSpec] = {}
    for horizon, decision in dict(decisions).items():
        _require_int(horizon, "decision horizon")
        if horizon not in HORIZON_STEP_INDEX:
            raise ValueError(f"unsupported horizon {horizon}")
        if not isinstance(decision, DecisionSpec):
            raise TypeError("decisions must map to DecisionSpec instances")
        if decision.horizon_minutes != horizon:
            raise ContractViolation(
                "DECISION_HORIZON_MISMATCH",
                f"key {horizon} != spec horizon {decision.horizon_minutes}",
            )
        decision.validate_against_cycle(cycle)
        decision_map[horizon] = decision
    if not decision_map:
        raise ValueError("at least one decision is required")
    for conflict in conflicts:
        if not isinstance(conflict, ConflictAssessment):
            raise TypeError("conflicts must be ConflictAssessment instances")

    consumed_map = dict(consumed_epoch_by_horizon or {})
    consumption: list[ConsumptionRecord] = []
    events: list[SafetyEvent] = []
    missing_steps: set[int] = set()
    degraded = False
    horizon_records: dict[int, list[tuple[str, PodMessage, ConsumptionRecord]]] = {}
    for horizon in sorted(decision_map):
        decision = decision_map[horizon]
        index = HORIZON_STEP_INDEX[horizon]
        required = ["BUBBLE"]
        if any(masks.xau_open[:index]):
            required.append("XAU")
        if any(masks.herat_open[:index]):
            required.append("HERAT")
        if horizon in consumed_map:
            consumed_epoch = _require_int(
                consumed_map[horizon], "consumed_epoch", min_value=0
            )
        else:
            # ``P1-16``: consumption must follow the actual message readability.
            readable = [decision.origin_close_epoch]
            for venue in required:
                candidate = (messages or {}).get((venue, horizon))
                if candidate is not None:
                    readable.append(candidate.first_readable_epoch)
            consumed_epoch = min(
                decision.decision_deadline_epoch, max(readable)
            )
        for venue in required:
            message = (messages or {}).get((venue, horizon))
            if message is None:
                degraded = True
                missing_steps.update(
                    step for step in range(index) if masks.tehran_open[step]
                )
                events.append(
                    SafetyEvent(
                        LOCK_DEGRADED_OPEN_DESK_ABSTAIN,
                        f"missing {venue} message for {horizon}m",
                    )
                )
                continue
            try:
                record = validate_message_for_decision(
                    message,
                    decision,
                    cycle,
                    consumed_epoch=consumed_epoch,
                    consumer_node=f"{consumer_node_prefix}_{venue.lower()}",
                    expected_target=_DESK_TO_TARGET[venue],
                    expected_output_kinds=_FACTOR_MESSAGE_OUTPUT_KINDS,
                    require_numeric_capability=True,
                )
            except (ContractViolation, ValueError, TypeError) as exc:
                code = getattr(exc, "code", type(exc).__name__)
                degraded = True
                missing_steps.update(
                    step for step in range(index) if masks.tehran_open[step]
                )
                events.append(
                    SafetyEvent(
                        LOCK_DEGRADED_OPEN_DESK_ABSTAIN,
                        f"invalid {venue} message for {horizon}m: {code}",
                    )
                )
                continue
            consumption.append(record)
            horizon_records.setdefault(horizon, []).append((venue, message, record))

    ledger: list[PillarLedgerEntry] = []
    applied_causes: dict[str, float] = {}
    duplicates: list[str] = []
    aggregates = {target: 0.0 for target in _FACTOR_TARGETS}
    for pillar in pillar_inputs:
        if not isinstance(pillar, PillarInput):
            raise TypeError("pillar_inputs must be PillarInput instances")
        widening = False
        if pillar.common_cause_id is not None:
            if pillar.common_cause_id in applied_causes:
                duplicates.append(pillar.common_cause_id)
            else:
                applied_causes[pillar.common_cause_id] = pillar.sigma_multiplier
                widening = True
        aggregates[pillar.target_factor] += pillar.delta_bps
        ledger.append(
            PillarLedgerEntry(
                pillar_id=pillar.pillar_id,
                desk=pillar.desk,
                target_factor=pillar.target_factor,
                delta_bps=pillar.delta_bps,
                common_cause_id=pillar.common_cause_id,
                sigma_multiplier=pillar.sigma_multiplier,
                widening_applied=widening,
                evidence_ids=pillar.evidence_ids,
            )
        )

    abstain_reason: str | None = None
    if degraded:
        abstain_reason = LOCK_DEGRADED_OPEN_DESK_ABSTAIN
        events.append(SafetyEvent(abstain_reason, "required open-desk input degraded"))
    elif bazaar_closure:
        abstain_reason = LOCK_BAZAAR_CLOSURE_ABSTAIN
        events.append(SafetyEvent(abstain_reason, "bazaar closure declared"))
    elif shield_active:
        abstain_reason = LOCK_SHIELD_ABSTAIN
        events.append(SafetyEvent(abstain_reason, "shield active"))
    elif masks.all_tehran_closed:
        abstain_reason = LOCK_CLOSED_ZERO
        events.append(SafetyEvent(abstain_reason, "Tehran closed for the window"))
    else:
        triggered = [item for item in conflicts if item.abstain_triggered]
        if triggered:
            abstain_reason = LOCK_CONFLICT_ABSTAIN
            events.append(
                SafetyEvent(
                    abstain_reason,
                    "post-absorption conflict: "
                    + ",".join(item.tested_evidence_id for item in triggered),
                )
            )

    widening_factor = 1.0
    for multiplier in applied_causes.values():
        widening_factor *= multiplier
    if abstain_reason is not None:
        widening_factor = 1.0

    # ``P0-02``: only validated desk messages that actually grant numeric
    # ``center`` authority may shape the factor drift.  A ``FACT`` message with
    # no quantiles, or an abstained 4A, contributes exactly zero.
    desk_curves: dict[str, dict[int, float]] = {
        venue: {} for venue in DESK_DRIFT_VENUES
    }
    consumed_causes: set[str] = set()
    desk_parents: dict[int, set[str]] = {}
    desk_evidence: dict[int, set[str]] = {}
    if abstain_reason is None:
        for horizon in sorted(horizon_records):
            for venue, message, record in horizon_records[horizon]:
                desk_parents.setdefault(horizon, set()).add(message.artifact_id)
                desk_evidence.setdefault(horizon, set()).update(message.evidence_ids)
                consumed_causes.update(message.common_cause_ids)
                if (
                    "center" in record.consumed_capabilities
                    and message.quantiles_bps is not None
                ):
                    desk_curves[venue][horizon] = float(
                        message.quantiles_bps["P50"]
                    )

    def _curve_to_step_drifts(
        curve_map: Mapping[int, float], open_mask: Sequence[bool]
    ) -> tuple[float, ...]:
        drifts = [0.0] * STEPS_PER_TRAJECTORY
        previous_end = 0
        previous_target = 0.0
        for horizon in sorted(curve_map):
            end = HORIZON_STEP_INDEX[horizon]
            target = curve_map[horizon]
            open_steps = [
                step for step in range(previous_end, end) if open_mask[step]
            ]
            if open_steps:
                increment = (target - previous_target) / float(len(open_steps))
                for step in open_steps:
                    drifts[step] = increment
            previous_end = end
            previous_target = target
        return tuple(drifts)

    if abstain_reason is None:
        desk_drifts: Mapping[str, tuple[float, ...]] | None = MappingProxyType(
            {
                "XAU": _curve_to_step_drifts(desk_curves["XAU"], masks.xau_open),
                "HERAT": _curve_to_step_drifts(
                    desk_curves["HERAT"], masks.herat_open
                ),
                "BUBBLE": _curve_to_step_drifts(
                    desk_curves["BUBBLE"], masks.tehran_open
                ),
            }
        )
    else:
        desk_drifts = None

    if abstain_reason is None:
        shift = FactorShift(
            xau_total_bps=aggregates["XAU"],
            herat_total_bps=aggregates["HERAT"],
            bubble_total_bps=aggregates["BUBBLE"],
        )
    else:
        shift = FactorShift()
    ensemble = simulate_trajectory_ensemble(
        origin,
        masks,
        curve,
        innovations,
        cycle_id=cycle.cycle_id,
        factor_shift=shift,
        barrier_upper_bps=barrier_upper_bps,
        barrier_lower_bps=barrier_lower_bps,
        missing_step_flags=tuple(
            step in missing_steps for step in range(STEPS_PER_TRAJECTORY)
        ),
        desk_step_drifts=desk_drifts,
    )
    validate_trajectory_ensemble(ensemble)

    horizon_quantiles: dict[int, Mapping[str, float]] = {}
    messages_out: dict[int, PodMessage] = {}
    shared_causes = tuple(sorted(set(applied_causes) | consumed_causes))
    horizon_meta: dict[int, tuple[int, tuple[str, ...], tuple[str, ...]]] = {}
    for horizon in sorted(decision_map):
        decision = decision_map[horizon]
        records = horizon_records.get(horizon, ())
        # ``P1-16``: emission is gated on the latest actually consumed input.
        readable = [decision.origin_close_epoch] + [
            record.consumed_epoch for _, _, record in records
        ]
        emitted = min(decision.decision_deadline_epoch, max(readable))
        horizon_meta[horizon] = (
            emitted,
            tuple(sorted(desk_parents.get(horizon, set()))),
            tuple(sorted(desk_evidence.get(horizon, set()))),
        )
        if abstain_reason is None:
            base = ensemble.horizon(horizon).quantiles_bps
            if widening_factor == 1.0:
                requested = dict(base)
            else:
                center = float(base["P50"])
                requested = {
                    key: center + widening_factor * (float(base[key]) - center)
                    for key in QUANTILE_KEYS
                }
        else:
            requested = {key: 0.0 for key in QUANTILE_KEYS}
        quantiles = validate_quantiles(requested) or {}
        horizon_quantiles[horizon] = quantiles
        emitted, parents, evidence = horizon_meta[horizon]
        messages_out[horizon] = _build_horizon_message(
            cycle=cycle,
            decision=decision,
            quantiles=quantiles,
            common_cause_ids=shared_causes,
            abstained=abstain_reason is not None,
            masks=masks,
            emitted_epoch=emitted,
            first_readable_epoch=emitted,
            parent_ids=parents,
            evidence_ids=evidence,
            abstain_reason=abstain_reason,
        )

    if reopen_gap_floor_bps is not None:
        floor = _require_positive(reopen_gap_floor_bps, "reopen_gap_floor_bps")
        if masks.any_reopen:
            worst = min(
                abs(horizon_quantiles[horizon]["P50"])
                for horizon in horizon_quantiles
            )
            if worst < floor:
                events.append(
                    SafetyEvent(
                        LOCK_REOPEN_GAP_GUARD,
                        f"median magnitude {worst} < guard {floor}",
                    )
                )
                if strict_reopen_gap_guard and abstain_reason is None:
                    abstain_reason = LOCK_REOPEN_GAP_GUARD
                    flat = validate_quantiles({key: 0.0 for key in QUANTILE_KEYS}) or {}
                    for horizon in sorted(decision_map):
                        horizon_quantiles[horizon] = flat
                        emitted, parents, evidence = horizon_meta[horizon]
                        messages_out[horizon] = _build_horizon_message(
                            cycle=cycle,
                            decision=decision_map[horizon],
                            quantiles=flat,
                            common_cause_ids=shared_causes,
                            abstained=True,
                            masks=masks,
                            emitted_epoch=emitted,
                            first_readable_epoch=emitted,
                            parent_ids=parents,
                            evidence_ids=evidence,
                            abstain_reason=abstain_reason,
                        )

    return Trajectory4AResult(
        cycle_id=cycle.cycle_id,
        origin=origin,
        decisions=MappingProxyType(dict(sorted(decision_map.items()))),
        ensemble=ensemble,
        innovations=innovations,
        horizon_quantiles_bps=MappingProxyType(dict(sorted(horizon_quantiles.items()))),
        messages=MappingProxyType(dict(sorted(messages_out.items()))),
        consumption_records=tuple(consumption),
        pillar_ledger=tuple(ledger),
        applied_common_cause_ids=tuple(
            sorted(set(applied_causes) | consumed_causes)
        ),
        common_cause_sigma_multipliers=MappingProxyType(
            dict(sorted(applied_causes.items()))
        ),
        duplicate_widening_suppressed=tuple(sorted(set(duplicates))),
        safety_events=tuple(events),
        abstain_reason=abstain_reason,
        widening_factor=widening_factor,
        generator_mode=innovations.generator_mode,
    )
