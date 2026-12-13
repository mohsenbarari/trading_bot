"""Immutable audit of every incumbent ``desk_bubble`` term (Stage 1).

The table classifies each term of the incumbent bubble desk exactly once so a
later stage can never silently re-introduce a double count or an implicit
authority.  Nothing here imports the incumbent module; every source location is
recorded as a string citation only.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import csv
import io

DISPOSITION_PROMOTED_TO_B0 = "PROMOTED_TO_B0"
DISPOSITION_MOVED_TO_SPECIALIST = "MOVED_TO_SPECIALIST"
DISPOSITION_REMOVED_AS_DOUBLE_COUNT = "REMOVED_AS_DOUBLE_COUNT"

ALLOWED_DISPOSITIONS: tuple[str, ...] = (
    DISPOSITION_PROMOTED_TO_B0,
    DISPOSITION_MOVED_TO_SPECIALIST,
    DISPOSITION_REMOVED_AS_DOUBLE_COUNT,
)

# The incumbent block at desk_bubble.py#L1701-1740 (``_absorption_betas``)
# plus the fused verdict block at desk_bubble.py#L1880-1965.
_ABSORPTION_LOCATION = (
    "core/market_intelligence/pod_orchestrator/desk_bubble.py"
    "#L1701-1740:_absorption_betas"
)
_FUSED_LOCATION = (
    "core/market_intelligence/pod_orchestrator/desk_bubble.py"
    "#L1880-1965:_fused_verdict_and_scenarios"
)


class DispositionAuditError(ValueError):
    """A fail-closed disposition audit rejection with a stable code."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


@dataclass(frozen=True)
class TermDisposition:
    """One incumbent term with its audited destination."""

    term_name: str
    source_location: str
    disposition: str
    target_owner: str
    rationale: str

    def __post_init__(self) -> None:
        for name in (
            "term_name",
            "source_location",
            "disposition",
            "target_owner",
            "rationale",
        ):
            value = getattr(self, name)
            if not isinstance(value, str) or not value:
                raise ValueError(f"{name} must be a non-empty string")
        if self.disposition not in ALLOWED_DISPOSITIONS:
            raise DispositionAuditError(
                "INVALID_DISPOSITION",
                f"{self.term_name}: {self.disposition!r} not in "
                f"{ALLOWED_DISPOSITIONS}",
            )

    def as_row(self) -> dict[str, str]:
        return {
            "term_name": self.term_name,
            "source_location": self.source_location,
            "disposition": self.disposition,
            "target_owner": self.target_owner,
            "rationale": self.rationale,
        }

INCUMBENT_TERM_DISPOSITION: tuple[TermDisposition, ...] = (
    TermDisposition(
        term_name="beta0",
        source_location=_ABSORPTION_LOCATION,
        disposition=DISPOSITION_PROMOTED_TO_B0,
        target_owner="bubble_baseline_mean_reversion",
        rationale=(
            "Empirical absorption level is the causal B0 mean-reversion "
            "coefficient base; it is fitted, not reused from incumbent weights."
        ),
    ),
    TermDisposition(
        term_name="z_gain",
        source_location=_ABSORPTION_LOCATION,
        disposition=DISPOSITION_MOVED_TO_SPECIALIST,
        target_owner="bubble_z_specialist",
        rationale=(
            "Bubble-z asymmetry belongs to the non-linear bubble specialist and "
            "must not shift the B0 center."
        ),
    ),
    TermDisposition(
        term_name="offer_gain",
        source_location=_ABSORPTION_LOCATION,
        disposition=DISPOSITION_MOVED_TO_SPECIALIST,
        target_owner="offer_engine",
        rationale=(
            "Offer-book asymmetry is a specialist offer feature; the B0 center "
            "stays offer-free."
        ),
    ),
    TermDisposition(
        term_name="auction_shift",
        source_location=_ABSORPTION_LOCATION,
        disposition=DISPOSITION_MOVED_TO_SPECIALIST,
        target_owner="auction_specialist",
        rationale=(
            "Iran auction compression is an explicit auction specialist input, "
            "not an implicit beta shift."
        ),
    ),
    TermDisposition(
        term_name="base_p50",
        source_location=_FUSED_LOCATION,
        disposition=DISPOSITION_PROMOTED_TO_B0,
        target_owner="bubble_baseline_zero",
        rationale=(
            "The unconditional base median is the zero-change / mean-reversion "
            "B0 origin; every other adjustment is a specialist residual."
        ),
    ),
    TermDisposition(
        term_name="log_bs",
        source_location=_FUSED_LOCATION,
        disposition=DISPOSITION_MOVED_TO_SPECIALIST,
        target_owner="offer_engine",
        rationale=(
            "Log bid-ask imbalance is re-computed by the offer engine from the "
            "canonical primary stream."
        ),
    ),
    TermDisposition(
        term_name="cvd_z",
        source_location=_FUSED_LOCATION,
        disposition=DISPOSITION_MOVED_TO_SPECIALIST,
        target_owner="offer_engine",
        rationale=(
            "CVD z-score is an offer-engine specialist column with its own "
            "causal fit."
        ),
    ),
    TermDisposition(
        term_name="pm_phys",
        source_location=_FUSED_LOCATION,
        disposition=DISPOSITION_REMOVED_AS_DOUBLE_COUNT,
        target_owner="offer_engine",
        rationale=(
            "Paper-minus-physical spread already enters through the physical "
            "reference; adding it again double-counts the same move."
        ),
    ),
    TermDisposition(
        term_name="pm_swim",
        source_location=_FUSED_LOCATION,
        disposition=DISPOSITION_REMOVED_AS_DOUBLE_COUNT,
        target_owner="offer_engine",
        rationale=(
            "Paper-minus-swim spread repeats swim information already carried "
            "by the secondary physical reference."
        ),
    ),
    TermDisposition(
        term_name="offer_adj",
        source_location=_FUSED_LOCATION,
        disposition=DISPOSITION_REMOVED_AS_DOUBLE_COUNT,
        target_owner="offer_engine",
        rationale=(
            "The aggregate offer adjustment is exactly the double count of "
            "log_bs, cvd_z and both paper-spread terms; specialists own it now."
        ),
    ),
    TermDisposition(
        term_name="session_adj",
        source_location=_FUSED_LOCATION,
        disposition=DISPOSITION_MOVED_TO_SPECIALIST,
        target_owner="session_calendar_specialist",
        rationale=(
            "Session mean shift is a calendar specialist quantity derived from "
            "Tehran session identity."
        ),
    ),
    TermDisposition(
        term_name="auction_adj",
        source_location=_FUSED_LOCATION,
        disposition=DISPOSITION_REMOVED_AS_DOUBLE_COUNT,
        target_owner="auction_specialist",
        rationale=(
            "Auction adjustment duplicates auction_shift in the beta block; "
            "one auction specialist term is authoritative."
        ),
    ),
    TermDisposition(
        term_name="exp_parity_bounded",
        source_location=_FUSED_LOCATION,
        disposition=DISPOSITION_MOVED_TO_SPECIALIST,
        target_owner="parity_4b_specialist",
        rationale=(
            "Bounded parity surprise is a 4B factor-only conditional input, not "
            "an unconditional B0 shift."
        ),
    ),
    TermDisposition(
        term_name="cond_sigma",
        source_location=_FUSED_LOCATION,
        disposition=DISPOSITION_PROMOTED_TO_B0,
        target_owner="bubble_baseline_mean_reversion",
        rationale=(
            "Residual scale is the B0_mr scale capability; it is refitted "
            "causally with a hard floor."
        ),
    ),
    TermDisposition(
        term_name="gate_widen",
        source_location=_FUSED_LOCATION,
        disposition=DISPOSITION_MOVED_TO_SPECIALIST,
        target_owner="watchdog_specialist",
        rationale=(
            "Shield/bazaar band widening is applied once by the watchdog, never "
            "inside the baseline distribution."
        ),
    ),
)

_TERMS = tuple(entry.term_name for entry in INCUMBENT_TERM_DISPOSITION)


def incumbent_terms() -> tuple[str, ...]:
    """The exact term order of the immutable audit table."""

    return _TERMS


def validate_disposition_completeness(
    expected_terms: Iterable[str],
) -> tuple[str, ...]:
    """Raise unless every expected term is classified exactly once."""

    if isinstance(expected_terms, (str, bytes)):
        raise TypeError("expected_terms must be an iterable of term names")
    expected = tuple(expected_terms)
    seen: dict[str, int] = {}
    for term in expected:
        if not isinstance(term, str) or not term:
            raise DispositionAuditError(
                "INVALID_EXPECTED_TERM", "expected terms must be non-empty strings"
            )
        seen[term] = seen.get(term, 0) + 1
    duplicates = sorted(term for term, count in seen.items() if count > 1)
    if duplicates:
        raise DispositionAuditError(
            "DUPLICATE_EXPECTED_TERM", f"expected terms repeated: {duplicates}"
        )
    audited: dict[str, int] = {}
    for entry in INCUMBENT_TERM_DISPOSITION:
        if entry.disposition not in ALLOWED_DISPOSITIONS:
            raise DispositionAuditError(
                "INVALID_DISPOSITION",
                f"{entry.term_name}: {entry.disposition!r}",
            )
        audited[entry.term_name] = audited.get(entry.term_name, 0) + 1
    audited_duplicates = sorted(
        term for term, count in audited.items() if count > 1
    )
    if audited_duplicates:
        raise DispositionAuditError(
            "DUPLICATE_AUDIT_TERM", f"audit repeats: {audited_duplicates}"
        )
    missing = sorted(set(expected) - set(audited))
    if missing:
        raise DispositionAuditError(
            "MISSING_TERM_DISPOSITION", f"no disposition for {missing}"
        )
    unexpected = sorted(set(audited) - set(expected))
    if unexpected:
        raise DispositionAuditError(
            "UNEXPECTED_TERM_DISPOSITION", f"unexpected audited terms {unexpected}"
        )
    return tuple(expected)


def export_disposition_rows() -> tuple[dict[str, str], ...]:
    """Deterministic row export (term order, never a live mapping)."""

    return tuple(entry.as_row() for entry in INCUMBENT_TERM_DISPOSITION)


def export_disposition_csv() -> str:
    """Canonical CSV export of the complete audit table."""

    buffer = io.StringIO()
    writer = csv.DictWriter(
        buffer,
        fieldnames=(
            "term_name",
            "source_location",
            "disposition",
            "target_owner",
            "rationale",
        ),
        lineterminator="\n",
    )
    writer.writeheader()
    for row in export_disposition_rows():
        writer.writerow(row)
    return buffer.getvalue()

