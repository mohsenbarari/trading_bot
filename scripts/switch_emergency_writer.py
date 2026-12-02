#!/usr/bin/env python3
"""Human-controlled emergency site fence/activation switch (zero auto-failover).

Atomically updates ONLY ``WEB_WRITE_FENCED`` and ``TRADING_WRITE_FENCED`` in the
target ``.env`` file while preserving file permissions and never printing secret
values.

Commands:
  - status           : Read current fence flags (redacted; never prints secrets)
  - fence-finland    : Lock Web + Bot trading writes on Finland before Iran cutover
  - activate-iran    : Unlock Web + trading writes on Iran Standby during outage
  - fence-iran       : Lock Web + trading writes on Iran before failback dump
  - unfence-finland  : Unlock Web + Bot trading writes on Finland after failback
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import stat
import tempfile

_FENCE_KEYS = ("WEB_WRITE_FENCED", "TRADING_WRITE_FENCED")

_COMMAND_TARGETS: dict[str, dict[str, str]] = {
    "fence-finland": {"WEB_WRITE_FENCED": "true", "TRADING_WRITE_FENCED": "true"},
    "activate-iran": {"WEB_WRITE_FENCED": "false", "TRADING_WRITE_FENCED": "false"},
    "fence-iran": {"WEB_WRITE_FENCED": "true", "TRADING_WRITE_FENCED": "true"},
    "unfence-finland": {"WEB_WRITE_FENCED": "false", "TRADING_WRITE_FENCED": "false"},
}


def read_fence_state(env_file: Path) -> dict[str, str | None]:
    resolved = env_file.resolve()
    state: dict[str, str | None] = {k: None for k in _FENCE_KEYS}
    if not resolved.is_file():
        return state
    for raw_line in resolved.read_text(encoding="utf-8").splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, val = stripped.partition("=")
        key = key.strip()
        if key in state:
            state[key] = val.strip().strip('"').strip("'")
    return state


def apply_fence_transition(env_file: Path, transition: str) -> dict[str, object]:
    if transition not in _COMMAND_TARGETS:
        raise ValueError(f"Unsupported transition: {transition}")
    desired = _COMMAND_TARGETS[transition]
    resolved = env_file.resolve()

    existing_lines: list[str] = []
    mode = 0o600
    if resolved.is_file():
        existing_lines = resolved.read_text(encoding="utf-8").splitlines()
        mode = stat.S_IMODE(resolved.stat().st_mode) or 0o600
    else:
        resolved.parent.mkdir(parents=True, exist_ok=True)

    seen: set[str] = set()
    updated_lines: list[str] = []
    for line in existing_lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key, _, _ = stripped.partition("=")
            clean_key = key.strip()
            if clean_key in desired:
                updated_lines.append(f"{clean_key}={desired[clean_key]}")
                seen.add(clean_key)
                continue
        updated_lines.append(line)

    for key in _FENCE_KEYS:
        if key not in seen:
            updated_lines.append(f"{key}={desired[key]}")

    payload = ("\n".join(updated_lines) + "\n").encode("utf-8")
    fd, tmp_path = tempfile.mkstemp(dir=str(resolved.parent), prefix=f".{resolved.name}.fence-")
    try:
        os.chmod(fd, mode)
        os.write(fd, payload)
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.replace(tmp_path, resolved)
    except Exception:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise

    return {
        "transition": transition,
        "env_file": str(resolved),
        "applied": dict(desired),
        "next_step_hint": "Recreate/reload app (and bot on Finland) containers to apply updated env.",
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=("status", "fence-finland", "activate-iran", "fence-iran", "unfence-finland"),
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=Path(".env"),
        help="Path to the target runtime .env file",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.action == "status":
        print(
            json.dumps(
                {
                    "env_file": str(args.env_file.resolve()),
                    "fence_state": read_fence_state(args.env_file),
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0

    result = apply_fence_transition(args.env_file, args.action)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
