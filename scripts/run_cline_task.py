#!/usr/bin/env python3
"""Headless CLI orchestrator bridge from Gemini (Architect/Reviewer) to Cline.

Invokes Cline CLI in structured JSON mode with the configured model
(default: ``cline-pass/deepseek-v4.1-flash-1214``), records the full JSONL event
trace, and produces a compact machine-readable completion report including git
status/diff summary for Phase 3 Gemini code review.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any


DEFAULT_PROVIDER = "cline-pass"
DEFAULT_MODEL = "cline-pass/deepseek-v4.1-flash-1214"


def run_cline_headless(
    *,
    cwd: Path,
    prompt: str,
    provider: str = DEFAULT_PROVIDER,
    model: str = DEFAULT_MODEL,
    timeout_seconds: int = 900,
    log_dir: Path | None = None,
) -> dict[str, Any]:
    cwd_resolved = cwd.resolve()
    if not cwd_resolved.is_dir():
        raise RuntimeError(f"Working directory does not exist: {cwd_resolved}")

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_dir = (log_dir or (cwd_resolved / ".cline-runs")).resolve()
    out_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    events_log = out_dir / f"cline-{stamp}.jsonl"
    report_file = out_dir / f"cline-{stamp}.report.json"

    cmd = [
        "cline",
        "-P",
        provider,
        "-m",
        model,
        "-c",
        str(cwd_resolved),
        "--auto-approve",
        "true",
        "--json",
        "-t",
        str(timeout_seconds),
        prompt,
    ]

    t0 = time.perf_counter()
    tool_calls: list[dict[str, Any]] = []
    run_result: dict[str, Any] | None = None
    last_text = ""

    with events_log.open("w", encoding="utf-8") as log_fh:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd_resolved),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            log_fh.write(raw_line)
            log_fh.flush()
            line = raw_line.strip()
            if not line.startswith("{"):
                continue
            try:
                evt = json.loads(line)
            except json.JSONDecodeError:
                continue
            if evt.get("type") == "agent_event":
                inner = evt.get("event") or {}
                etype = inner.get("type")
                if etype == "content_start" and inner.get("contentType") == "tool":
                    tname = inner.get("toolName", "unknown")
                    tool_calls.append({"tool": tname, "ts": evt.get("ts")})
                    print(f"[cline-tool] {tname}", flush=True)
                elif etype == "done":
                    last_text = str(inner.get("text") or last_text)
            elif evt.get("type") == "run_result":
                run_result = evt
                last_text = str(evt.get("text") or last_text)

        rc = proc.wait()

    elapsed = round(time.perf_counter() - t0, 2)
    git_status = subprocess.run(
        ["git", "-C", str(cwd_resolved), "status", "-sb"],
        text=True,
        capture_output=True,
        check=False,
    ).stdout.strip()
    git_diff_stat = subprocess.run(
        ["git", "-C", str(cwd_resolved), "diff", "--stat"],
        text=True,
        capture_output=True,
        check=False,
    ).stdout.strip()

    report = {
        "exit_code": rc,
        "finish_reason": (run_result or {}).get("finishReason"),
        "duration_seconds": elapsed,
        "provider": provider,
        "model": model,
        "iterations": (run_result or {}).get("iterations"),
        "usage": (run_result or {}).get("aggregateUsage") or (run_result or {}).get("usage"),
        "tool_call_count": len(tool_calls),
        "tools_used": [t["tool"] for t in tool_calls[-40:]],
        "final_submission": last_text,
        "git_status": git_status,
        "git_diff_stat": git_diff_stat,
        "events_log": str(events_log),
        "report_file": str(report_file),
    }
    report_file.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cwd", type=Path, required=True)
    parser.add_argument("--prompt", type=str, default=None)
    parser.add_argument("--prompt-file", type=Path, default=None)
    parser.add_argument("--provider", type=str, default=DEFAULT_PROVIDER)
    parser.add_argument("--model", type=str, default=DEFAULT_MODEL)
    parser.add_argument("--timeout", type=int, default=900)
    parser.add_argument("--log-dir", type=Path, default=None)
    args = parser.parse_args()

    if bool(args.prompt) == bool(args.prompt_file):
        raise SystemExit("Provide exactly one of --prompt or --prompt-file")
    prompt_text = args.prompt if args.prompt else args.prompt_file.read_text(encoding="utf-8")

    report = run_cline_headless(
        cwd=args.cwd,
        prompt=prompt_text,
        provider=args.provider,
        model=args.model,
        timeout_seconds=args.timeout,
        log_dir=args.log_dir,
    )
    print("\n=== CLINE COMPLETION REPORT ===")
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if report["exit_code"] == 0 else report["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
