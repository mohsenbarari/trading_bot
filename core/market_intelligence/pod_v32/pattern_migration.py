"""Read-only pattern registry reconciliation for the V3.2 migration (Stage 1).

Source registries are opened strictly read-only.  When a ``-wal`` companion
exists the URI is ``?mode=ro`` (so committed WAL pages are visible); otherwise
``?mode=ro&immutable=1`` is used so nothing is locked or created.  Source
``.sqlite3`` bytes are never modified.

Every migrated entry is hard-wired to ``numerical_authority=False``: migration
is an audit trail, never a source of live numeric output.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from types import MappingProxyType
from typing import Any
from urllib.parse import quote

from .contracts import canonical_json

DISPOSITION_ACTIVE_MAPPED = "ACTIVE_MAPPED"
DISPOSITION_MERGED_ALIAS = "MERGED_ALIAS"
DISPOSITION_RETIRED_WITH_AUDIT_TRAIL = "RETIRED_WITH_AUDIT_TRAIL"
ALLOWED_MIGRATION_DISPOSITIONS: tuple[str, ...] = (
    DISPOSITION_ACTIVE_MAPPED,
    DISPOSITION_MERGED_ALIAS,
    DISPOSITION_RETIRED_WITH_AUDIT_TRAIL,
)

RULE_FAMILY_ATOMIC = "atomic"
RULE_FAMILY_GAPPED_SEQUENCE = "gapped-sequence"
RULE_FAMILY_MOTIF = "motif"
RULE_FAMILY_COMPOSITE = "composite"
RULE_FAMILIES: tuple[str, ...] = (
    RULE_FAMILY_ATOMIC,
    RULE_FAMILY_GAPPED_SEQUENCE,
    RULE_FAMILY_MOTIF,
    RULE_FAMILY_COMPOSITE,
)

HORIZON_BUCKETS: tuple[str, ...] = ("30m", "60m", "240m")
_ACTIVE_STATES = frozenset({"ACTIVE", "LIVE", "PRODUCTION"})
_NEWLY_MINED_STATES = frozenset(
    {"NEWLY_MINED", "NEW", "INSIDE_FOLD", "NEWLY_MINED_INSIDE_FOLD"}
)

_REQUIRED_COLUMNS = ("pattern_id", "horizon", "rule_json", "lifecycle_state")
_OPTIONAL_COLUMNS = (
    "rule_hash",
    "parent_lineage",
    "availability_date",
    "level",
    "first_fold_discovered",
    "folds_validated",
    "created_at_utc",
)
_RETIRED_STATES = frozenset({"RETIRED", "ARCHIVED", "DELETED", "DEPRECATED", "DEAD"})


class PatternMigrationError(ValueError):
    """A fail-closed migration rejection with a stable machine code."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


class NumericalAuthorityForbidden(PatternMigrationError):
    """Migration entries can never carry live numerical authority."""

    def __init__(self, detail: str = "numerical_authority must remain False") -> None:
        super().__init__("NUMERICAL_AUTHORITY_FORBIDDEN", detail)


@dataclass(frozen=True)
class PatternMigrationKey:
    """Exact identity of a migrated pattern definition."""

    pattern_id: str
    rule_hash: str
    horizon: str
    parent_lineage: str | None = None
    availability_date: str | None = None

    def __post_init__(self) -> None:
        for name in ("pattern_id", "rule_hash", "horizon"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value:
                raise ValueError(f"{name} must be a non-empty string")
        for name in ("parent_lineage", "availability_date"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, str):
                raise TypeError(f"{name} must be a string or None")

    def as_dict(self) -> dict[str, Any]:
        return {
            "pattern_id": self.pattern_id,
            "rule_hash": self.rule_hash,
            "horizon": self.horizon,
            "parent_lineage": self.parent_lineage,
            "availability_date": self.availability_date,
        }


@dataclass(frozen=True)
class MigratedPatternEntry:
    """One reconciled pattern key with an explicit non-numeric disposition."""

    key: PatternMigrationKey
    sources: tuple[str, ...]
    lifecycle_states: tuple[str, ...]
    disposition: str
    rule_family: str
    numerical_authority: bool = False

    def __post_init__(self) -> None:
        if self.numerical_authority is not False:
            raise NumericalAuthorityForbidden(
                f"{self.key.pattern_id}: {self.numerical_authority!r}"
            )
        if self.disposition not in ALLOWED_MIGRATION_DISPOSITIONS:
            raise PatternMigrationError(
                "INVALID_MIGRATION_DISPOSITION", self.disposition
            )
        if self.rule_family not in RULE_FAMILIES:
            raise PatternMigrationError("INVALID_RULE_FAMILY", self.rule_family)
        if not self.sources:
            raise PatternMigrationError(
                "MISSING_SOURCE", self.key.pattern_id
            )
        for source in self.sources:
            if not isinstance(source, str) or not source:
                raise ValueError("sources entries must be non-empty strings")
        for state in self.lifecycle_states:
            if not isinstance(state, str) or not state:
                raise ValueError(
                    "lifecycle_states entries must be non-empty strings"
                )


@dataclass(frozen=True)
class PatternMigrationReport:
    """Reconciled union report over two or more read-only registries."""

    sources: tuple[str, ...]
    entries: tuple[MigratedPatternEntry, ...]
    union_total: int
    by_horizon: Mapping[str, int]
    shared_common: int
    unique_per_source: Mapping[str, tuple[PatternMigrationKey, ...]]
    active_extras_count: int
    newly_mined_count: int
    orphan_count: int

    @property
    def core_horizon_union_total(self) -> int:
        """Total unique pattern keys across the canonical 30m/60m/240m horizons."""

        return sum(self.by_horizon[bucket] for bucket in HORIZON_BUCKETS)

    @property
    def economic_union_total(self) -> int:
        """Distinct economic patterns keyed by (pattern_id, horizon)."""

        return len({(entry.key.pattern_id, entry.key.horizon) for entry in self.entries})

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "by_horizon",
            MappingProxyType(
                {name: int(self.by_horizon.get(name, 0)) for name in HORIZON_BUCKETS + ("all",)}
            ),
        )
        object.__setattr__(
            self,
            "unique_per_source",
            MappingProxyType(
                {
                    name: tuple(keys)
                    for name, keys in sorted(self.unique_per_source.items())
                }
            ),
        )
        if self.union_total != len(self.entries):
            raise PatternMigrationError(
                "UNION_TOTAL_MISMATCH",
                f"{self.union_total} != {len(self.entries)}",
            )


@dataclass(frozen=True)
class _RegistryRecord:
    key: PatternMigrationKey
    lifecycle: str
    level: str
    rule: Any


def _read_only_uri(path: Path) -> str:
    wal = path.with_name(path.name + "-wal")
    encoded = quote(str(path))
    if wal.exists():
        return f"file:{encoded}?mode=ro"
    return f"file:{encoded}?mode=ro&immutable=1"


def _normalize_horizon(value: Any) -> str:
    text = str(value).strip().lower()
    if text in ("30", "30m", "30min", "30mins", "30minute"):
        return "30m"
    if text in ("60", "60m", "60min", "60mins", "60minute", "1h"):
        return "60m"
    if text in ("240", "240m", "240min", "4h"):
        return "240m"
    return text


def _rule_family(level: Any, rule: Any) -> str:
    token = str(level or "").strip().upper()
    mapping = {
        "ATOMIC": RULE_FAMILY_ATOMIC,
        "SEQUENCE": RULE_FAMILY_GAPPED_SEQUENCE,
        "GAPPED_SEQUENCE": RULE_FAMILY_GAPPED_SEQUENCE,
        "GAPPED-SEQUENCE": RULE_FAMILY_GAPPED_SEQUENCE,
        "MOTIF": RULE_FAMILY_MOTIF,
        "COMPOSITE": RULE_FAMILY_COMPOSITE,
    }
    if token in mapping:
        return mapping[token]
    if isinstance(rule, Mapping):
        keys = {str(key).lower() for key in rule}
        if "motif" in keys or "motifs" in keys:
            return RULE_FAMILY_MOTIF
        if keys & {"steps", "sequence", "gapped_steps", "gaps"}:
            return RULE_FAMILY_GAPPED_SEQUENCE
        if keys & {"components", "rules", "parts", "legs", "children"}:
            return RULE_FAMILY_COMPOSITE
    return RULE_FAMILY_ATOMIC


def _load_registry(path: Path) -> tuple[dict[PatternMigrationKey, _RegistryRecord], int]:
    if not path.is_file():
        raise FileNotFoundError(str(path))
    connection = sqlite3.connect(_read_only_uri(path), uri=True)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA query_only = ON")
        table = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name = 'pattern_definitions'"
        ).fetchone()
        if table is None:
            raise PatternMigrationError(
                "MISSING_TABLE", f"{path} has no pattern_definitions"
            )
        columns = {
            row[1]
            for row in connection.execute("PRAGMA table_info(pattern_definitions)")
        }
        missing = [name for name in _REQUIRED_COLUMNS if name not in columns]
        if missing:
            raise PatternMigrationError(
                "MISSING_COLUMNS", f"{path} lacks {missing}"
            )
        # ``P1-07``: optional real lineage table.  When present the parent
        # relationship is read deterministically instead of guessed.
        lineage_by_child: dict[str, str] = {}
        lineage_table = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name = 'pattern_lineage'"
        ).fetchone()
        if lineage_table is not None:
            lineage_columns = {
                row[1]
                for row in connection.execute("PRAGMA table_info(pattern_lineage)")
            }
            if "child_pattern_id" in lineage_columns and (
                "parent_pattern_id" in lineage_columns
            ):
                role_candidates = [
                    candidate
                    for candidate in ("role", "relation_type", "relation", "rel")
                    if candidate in lineage_columns
                ]
                selected_lineage = ["child_pattern_id", "parent_pattern_id"] + role_candidates
                lineage_rows = connection.execute(
                    f"SELECT {', '.join(selected_lineage)} FROM pattern_lineage"
                ).fetchall()
                ordered_rows: list[tuple[str, str, str]] = []
                for raw in lineage_rows:
                    child_val = str(raw[0]).strip() if raw[0] is not None else ""
                    parent_val = str(raw[1]).strip() if raw[1] is not None else ""
                    role_val = ""
                    for extra_val in raw[2:]:
                        if extra_val is not None and str(extra_val).strip():
                            role_val = str(extra_val).strip()
                            break
                    ordered_rows.append((child_val, parent_val, role_val))
                ordered_lineage = sorted(ordered_rows)
                tokens_by_child: dict[str, list[str]] = {}
                for child, parent, role in ordered_lineage:
                    if not child or not parent:
                        continue
                    token = f"{role}:{parent}" if role else parent
                    values_for_child = tokens_by_child.setdefault(child, [])
                    if token not in values_for_child:
                        values_for_child.append(token)
                lineage_by_child = {
                    child: "|".join(sorted(tokens))
                    for child, tokens in tokens_by_child.items()
                    if tokens
                }
        selected = list(_REQUIRED_COLUMNS) + [
            name for name in _OPTIONAL_COLUMNS if name in columns
        ]
        sql = (
            f"SELECT {', '.join(selected)} FROM pattern_definitions "
            "ORDER BY pattern_id"
        )
        records: dict[PatternMigrationKey, _RegistryRecord] = {}
        orphans = 0
        for row in connection.execute(sql):
            pattern_id = row["pattern_id"]
            horizon = row["horizon"]
            lifecycle = row["lifecycle_state"]
            rule_json = row["rule_json"]
            if not all(
                isinstance(value, str) and value.strip()
                for value in (pattern_id, horizon, lifecycle, rule_json)
            ):
                orphans += 1
                continue
            try:
                rule = json.loads(rule_json)
            except (TypeError, ValueError):
                rule = rule_json
            raw_hash = row["rule_hash"] if "rule_hash" in columns else None
            if isinstance(raw_hash, str) and raw_hash.strip():
                rule_hash = raw_hash.strip()
            else:
                rule_hash = sha256(
                    canonical_json(rule).encode("utf-8")
                ).hexdigest()
            parent: Any = None
            if "parent_lineage" in columns and row["parent_lineage"] not in (None, ""):
                parent = row["parent_lineage"]
            else:
                parent = lineage_by_child.get(pattern_id.strip())
            availability: Any = None
            if "availability_date" in columns and row["availability_date"] not in (
                None,
                "",
            ):
                availability = row["availability_date"]
            elif "created_at_utc" in columns and row["created_at_utc"] not in (
                None,
                "",
            ):
                availability = row["created_at_utc"]
            elif (
                "first_fold_discovered" in columns
                and row["first_fold_discovered"] is not None
            ):
                availability = f"fold:{row['first_fold_discovered']}"
            level = row["level"] if "level" in columns else None
            key = PatternMigrationKey(
                pattern_id=pattern_id.strip(),
                rule_hash=rule_hash,
                horizon=_normalize_horizon(horizon),
                parent_lineage=(
                    str(parent) if parent not in (None, "") else None
                ),
                availability_date=(
                    str(availability) if availability not in (None, "") else None
                ),
            )
            records[key] = _RegistryRecord(
                key=key,
                lifecycle=lifecycle.strip().upper(),
                level=str(level or ""),
                rule=rule,
            )
    finally:
        connection.close()
    return records, orphans



def _key_sort(key: PatternMigrationKey) -> tuple[str, str, str, str, str]:
    return (
        key.horizon,
        key.pattern_id,
        key.rule_hash,
        key.parent_lineage or "",
        key.availability_date or "",
    )


def _resolve_sources(
    sources: Mapping[str, Path | str] | Sequence[Path | str],
) -> tuple[tuple[str, Path], ...]:
    if isinstance(sources, Mapping):
        items = tuple(
            (str(name), Path(path)) for name, path in sorted(sources.items())
        )
    elif isinstance(sources, Sequence) and not isinstance(sources, (str, bytes)):
        items = tuple(
            (f"source{index}", Path(path))
            for index, path in enumerate(sources)
        )
    else:
        raise TypeError("sources must be a mapping or sequence of paths")
    if not items:
        raise PatternMigrationError("EMPTY_SOURCES", "no registries supplied")
    for name, path in items:
        if not name:
            raise ValueError("source names must be non-empty")
        if not isinstance(path, Path):
            raise TypeError("source paths must be Path-like")
    return items


def reconcile_pattern_registries(
    sources: Mapping[str, Path | str] | Sequence[Path | str],
) -> PatternMigrationReport:
    """Reconcile two or more read-only registries into one audited union."""

    resolved = _resolve_sources(sources)
    loaded: dict[str, dict[PatternMigrationKey, _RegistryRecord]] = {}
    orphan_count = 0
    for name, path in resolved:
        records, orphans = _load_registry(path)
        loaded[name] = records
        orphan_count += orphans
    names = tuple(name for name, _ in resolved)
    keysets = {name: set(records) for name, records in loaded.items()}
    union = set().union(*keysets.values())
    shared = set.intersection(*keysets.values())
    unique_per_source: dict[str, tuple[PatternMigrationKey, ...]] = {}
    for name in names:
        others = set().union(
            *(keysets[other] for other in names if other != name)
        ) if len(names) > 1 else set()
        unique_per_source[name] = tuple(
            sorted(keysets[name] - others, key=_key_sort)
        )
    alias_index: dict[tuple[str, str], set[str]] = {}
    for records in loaded.values():
        for key in records:
            alias_index.setdefault(
                (key.pattern_id, key.horizon), set()
            ).add(key.rule_hash)
    entries: list[MigratedPatternEntry] = []
    active_extras = 0
    newly_mined = 0
    for key in sorted(union, key=_key_sort):
        containing = tuple(
            sorted(name for name in names if key in loaded[name])
        )
        states = tuple(
            sorted(
                {
                    loaded[name][key].lifecycle
                    for name in containing
                }
            )
        )
        level = next(
            (
                loaded[name][key].level
                for name in containing
                if loaded[name][key].level
            ),
            "",
        )
        rule = next(
            (
                loaded[name][key].rule
                for name in containing
            ),
            None,
        )
        rule_family = _rule_family(level, rule)
        is_shared = key in shared
        aliased = len(alias_index[(key.pattern_id, key.horizon)]) > 1
        # ``P1-07``: a key that is retired in *every* containing source keeps a
        # retired audit trail even when it is also shared between registries.
        has_active = any(state in _ACTIVE_STATES for state in states)
        all_retired = bool(states) and all(
            state in _RETIRED_STATES for state in states
        )
        if aliased and not all_retired:
            disposition = DISPOSITION_MERGED_ALIAS
        elif has_active:
            disposition = DISPOSITION_ACTIVE_MAPPED
        else:
            disposition = DISPOSITION_RETIRED_WITH_AUDIT_TRAIL
        if not is_shared and any(
            state in _ACTIVE_STATES for state in states
        ):
            active_extras += 1
        if any(state in _NEWLY_MINED_STATES for state in states):
            newly_mined += 1
        entries.append(
            MigratedPatternEntry(
                key=key,
                sources=containing,
                lifecycle_states=states,
                disposition=disposition,
                rule_family=rule_family,
                numerical_authority=False,
            )
        )
    by_horizon: dict[str, int] = {
        bucket: 0 for bucket in HORIZON_BUCKETS
    }
    by_horizon["all"] = len(union)
    for key in union:
        if key.horizon in by_horizon:
            by_horizon[key.horizon] += 1
    return PatternMigrationReport(
        sources=names,
        entries=tuple(entries),
        union_total=len(union),
        by_horizon=by_horizon,
        shared_common=len(shared),
        unique_per_source=unique_per_source,
        active_extras_count=active_extras,
        newly_mined_count=newly_mined,
        orphan_count=orphan_count,
    )

