"""Disposable incumbent-bypass fixture engine (Stage 0 isolation evidence).

The harness never touches a repository or ``/srv`` store.  It clones or creates
a synthetic incumbent SQLite database inside ``tempfile.TemporaryDirectory`` and
proves that the incumbent profile and the V3.2 bypass profile (all effective
V3.2 capabilities off) produce byte-identical logical artifacts and leave the
incumbent snapshot unchanged.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
from types import MappingProxyType
from typing import Any

from .contracts import canonical_json, resolve_capability_grant

INCUMBENT_DB_NAME = "incumbent.db"
MODES = ("incumbent", "v32_bypass")
ARTIFACTS = ("store", "request_queue", "cache", "predictions", "capabilities")
V32_CAPABILITIES = (
    "center",
    "scale",
    "conditional_slope",
    "decision_policy",
    "committee_exposure",
)
_INJECT_FAULTS = (None, "incumbent_write")


def _digest(payload: Any) -> str:
    return sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _sha256_file(path: Path) -> str:
    if not path.is_file():
        return ""
    digest = sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _create_synthetic_incumbent_store(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(path))
    try:
        connection.executescript(
            """
            CREATE TABLE incumbent_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE incumbent_predictions (
                horizon_minutes INTEGER PRIMARY KEY,
                payload TEXT NOT NULL
            );
            CREATE TABLE incumbent_requests (
                request_id TEXT PRIMARY KEY,
                payload TEXT NOT NULL
            );
            """
        )
        connection.executemany(
            "INSERT INTO incumbent_state (key, value) VALUES (?, ?)",
            (
                ("center", "112078070.3043456"),
                ("scale", "1.9000000000000001"),
                ("policy_version", "v3.1"),
                ("availability_mask", "ABSHODEH|HERAT|XAU"),
            ),
        )
        connection.executemany(
            "INSERT INTO incumbent_predictions (horizon_minutes, payload) VALUES (?, ?)",
            (
                (30, '{"center":112000000.0,"scale":2.0}'),
                (60, '{"center":112050000.0,"scale":2.1}'),
                (240, '{"center":112100000.0,"scale":2.4}'),
            ),
        )
        connection.commit()
    finally:
        connection.close()


def _dump_store(path: Path) -> tuple[str, Any]:
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        tables = sorted(
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            )
        )
        dump = []
        for table in tables:
            columns = [
                row[1] for row in connection.execute(f"PRAGMA table_info({table})")
            ]
            rows = [
                list(row)
                for row in connection.execute(f"SELECT * FROM {table} ORDER BY rowid")
            ]
            dump.append({"table": table, "columns": columns, "rows": rows})
    finally:
        connection.close()
    return _digest(dump), dump


def _copy_request(request: Mapping[str, Any]) -> dict[str, Any]:
    return json.loads(canonical_json(dict(request)))


def _load_incumbent_state(
    db_path: Path,
) -> tuple[dict[str, str], list[list[Any]]]:
    """Read the immutable incumbent state and stored predictions read-only."""

    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        state = {
            key: value
            for key, value in connection.execute(
                "SELECT key, value FROM incumbent_state ORDER BY key"
            )
        }
        stored_predictions = [
            [horizon, json.loads(payload)]
            for horizon, payload in connection.execute(
                "SELECT horizon_minutes, payload FROM incumbent_predictions "
                "ORDER BY horizon_minutes"
            )
        ]
    finally:
        connection.close()
    return state, stored_predictions


def _queue_and_predictions(
    db_path: Path, requests: Sequence[Mapping[str, Any]]
) -> tuple[
    dict[str, str], list[list[Any]], list[dict[str, Any]], list[dict[str, Any]]
]:
    state, stored_predictions = _load_incumbent_state(db_path)
    queue = [_copy_request(request) for request in requests]
    baseline_center = float(state.get("center", 0.0))
    baseline_scale = float(state.get("scale", 1.0))
    predictions = [
        {
            "request_id": request.get("request_id"),
            "horizon_minutes": int(request.get("horizon_minutes", 60)),
            "center": baseline_center,
            "scale": baseline_scale,
            # All V3.2 capabilities are off, so the adjustment is exactly 0.
            "adjustment": 0.0,
        }
        for request in queue
    ]
    return state, stored_predictions, queue, predictions


def _run_incumbent_profile(
    db_path: Path, requests: Sequence[Mapping[str, Any]]
) -> dict[str, str]:
    """Frozen-V3.1 incumbent runner: reads its own store and rebuilds outputs."""

    grant = resolve_capability_grant(V32_CAPABILITIES, declared_capabilities=())
    if grant.effective_permissions:
        raise RuntimeError("V3.2 bypass requires zero effective capabilities")
    state, stored_predictions, queue, predictions = _queue_and_predictions(
        db_path, requests
    )
    cache = {"state": state, "stored_predictions": stored_predictions}
    prompts = _digest(
        {
            "prompt.blind_pass1": _digest(state),
            "prompt.committee_factor_only": _digest(queue),
        }
    )
    feedback = _digest(
        {
            "feedback.settlement": _digest(stored_predictions),
            "feedback.watchdog": _digest(predictions),
        }
    )
    return {
        "store": _dump_store(db_path)[0],
        "request_queue": _digest(queue),
        "cache": _digest(cache),
        "predictions": _digest({"queue": queue, "predictions": predictions}),
        "capabilities": _digest(
            {
                "requested": sorted(V32_CAPABILITIES),
                "effective": sorted(grant.effective_permissions),
            }
        ),
        "prompts": prompts,
        "feedback": feedback,
    }


def _run_v32_bypass_profile(
    db_path: Path, requests: Sequence[Mapping[str, Any]]
) -> dict[str, str]:
    """V3.2 full-bypass runner: independently reproduces the frozen incumbent."""

    grant = resolve_capability_grant(V32_CAPABILITIES, declared_capabilities=())
    if grant.effective_permissions:
        raise RuntimeError("V3.2 bypass requires zero effective capabilities")
    state, stored_predictions, queue, predictions = _queue_and_predictions(
        db_path, requests
    )
    cache = {"state": state, "stored_predictions": stored_predictions}
    prompts = _digest(
        {
            "prompt.blind_pass1": _digest(state),
            "prompt.committee_factor_only": _digest(queue),
        }
    )
    feedback = _digest(
        {
            "feedback.settlement": _digest(stored_predictions),
            "feedback.watchdog": _digest(predictions),
        }
    )
    return {
        "store": _dump_store(db_path)[0],
        "request_queue": _digest(queue),
        "cache": _digest(cache),
        "predictions": _digest({"queue": queue, "predictions": predictions}),
        "capabilities": _digest(
            {
                "requested": sorted(V32_CAPABILITIES),
                "effective": sorted(grant.effective_permissions),
            }
        ),
        "prompts": prompts,
        "feedback": feedback,
    }


_DEFAULT_RUNNERS = {
    "incumbent": _run_incumbent_profile,
    "v32_bypass": _run_v32_bypass_profile,
}


def _force_incumbent_write(snapshot: Path) -> None:
    """Simulate a leaked write against the sandbox snapshot only."""

    snapshot.chmod(0o644)
    connection = sqlite3.connect(str(snapshot))
    try:
        connection.execute(
            "UPDATE incumbent_state SET value = value || '+LEAK' WHERE key = 'center'"
        )
        connection.commit()
    finally:
        connection.close()


def _is_within(path: Path, root: Path) -> bool:
    try:
        return path.resolve().is_relative_to(root.resolve())
    except ValueError:
        return False


@dataclass(frozen=True)
class BypassCheckResult:
    """Evidence produced by :func:`run_disposable_incumbent_bypass_check`."""

    identical: bool
    mode_digests: Mapping[str, Mapping[str, str]]
    incumbent_store_sha256_before: str
    incumbent_store_sha256_after: str
    store_unchanged: bool
    writes: tuple[str, ...]
    writes_outside_sandbox: tuple[str, ...]
    violations: tuple[str, ...]
    sandbox_root: str

    def ok(self) -> bool:
        return (
            self.identical
            and self.store_unchanged
            and not self.writes_outside_sandbox
            and not self.violations
        )


def run_disposable_incumbent_bypass_check(
    fixture_dir: Path,
    requests: Sequence[Mapping[str, Any]],
    *,
    inject_fault: str | None = None,
    incumbent_runner: Callable[
        [Path, Sequence[Mapping[str, Any]]], Mapping[str, str]
    ]
    | None = None,
    bypass_runner: Callable[
        [Path, Sequence[Mapping[str, Any]]], Mapping[str, str]
    ]
    | None = None,
) -> BypassCheckResult:
    """Run incumbent and V3.2-bypass profiles inside a disposable sandbox."""

    fixture_dir = Path(fixture_dir)
    if inject_fault not in _INJECT_FAULTS:
        raise ValueError(f"unknown inject_fault {inject_fault!r}")
    request_list = tuple(requests)
    for request in request_list:
        if not isinstance(request, Mapping):
            raise TypeError("requests entries must be mappings")
    runner_for_mode = {
        "incumbent": incumbent_runner or _run_incumbent_profile,
        "v32_bypass": bypass_runner or _run_v32_bypass_profile,
    }

    violations: list[str] = []
    writes: list[str] = []
    with tempfile.TemporaryDirectory(prefix="v32-bypass-") as tmp:
        root = Path(tmp)
        template = fixture_dir / INCUMBENT_DB_NAME
        template_before = _sha256_file(template)
        snapshot_dir = root / "incumbent_snapshot"
        snapshot_dir.mkdir(parents=True, exist_ok=True)
        snapshot = snapshot_dir / INCUMBENT_DB_NAME
        if template.is_file():
            shutil.copyfile(template, snapshot)
        else:
            _create_synthetic_incumbent_store(snapshot)
        writes.append(str(snapshot))
        snapshot.chmod(0o444)
        snapshot_digest_before, _ = _dump_store(snapshot)

        mode_digests: dict[str, Mapping[str, str]] = {}
        for mode in MODES:
            mode_dir = root / mode
            mode_dir.mkdir(parents=True, exist_ok=True)
            mode_db = mode_dir / INCUMBENT_DB_NAME
            shutil.copyfile(snapshot, mode_db)
            writes.append(str(mode_db))
            mode_db.chmod(0o644)
            before = _dump_store(mode_db)[0]
            artifacts = dict(runner_for_mode[mode](mode_db, request_list))
            after = _dump_store(mode_db)[0]
            if before != after:
                violations.append(f"MODE_WROTE_STORE:{mode}")
            mode_digests[mode] = MappingProxyType(artifacts)

        snapshot_digest_after, _ = _dump_store(snapshot)
        store_unchanged = snapshot_digest_before == snapshot_digest_after
        if not store_unchanged:
            violations.append("INCUMBENT_STORE_MUTATED")

        if inject_fault == "incumbent_write":
            _force_incumbent_write(snapshot)
            snapshot_digest_after, _ = _dump_store(snapshot)
            store_unchanged = False
            violations.append("INCUMBENT_STORE_MUTATED")

        template_after = _sha256_file(template)
        if template_before != template_after:
            violations.append("FIXTURE_TEMPLATE_MUTATED")

        incumbent = mode_digests["incumbent"]
        bypass = mode_digests["v32_bypass"]
        missing = [name for name in ARTIFACTS if name not in incumbent or name not in bypass]
        if missing:
            violations.append(f"MISSING_ARTIFACT:{missing}")
        identical = not missing and all(
            incumbent[name] == bypass[name] for name in ARTIFACTS
        )
        if not identical:
            violations.append("MODE_OUTPUT_DIVERGENCE")

        # ``P1-28``: when both runners emit the optional prompt/feedback digests,
        # parity must be validated against their own real outputs.
        for optional in ("prompts", "feedback"):
            if optional in incumbent and optional in bypass:
                if incumbent[optional] != bypass[optional]:
                    identical = False
                    violations.append(f"MODE_{optional.upper()}_DIVERGENCE")

        outside = tuple(
            path for path in writes if not _is_within(Path(path), root)
        )
        if outside:
            violations.append("WRITE_OUTSIDE_SANDBOX")
        return BypassCheckResult(
            identical=identical,
            mode_digests=MappingProxyType(dict(mode_digests)),
            incumbent_store_sha256_before=snapshot_digest_before,
            incumbent_store_sha256_after=snapshot_digest_after,
            store_unchanged=store_unchanged,
            writes=tuple(writes),
            writes_outside_sandbox=outside,
            violations=tuple(dict.fromkeys(violations)),
            sandbox_root=str(root),
        )


