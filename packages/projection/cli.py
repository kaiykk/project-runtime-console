"""CLI entry point for PRC v1 Two-Stage Projections (Work + Agents + Trace).

Usage:
  python3 -m packages.projection.cli <canonical_events.jsonl> [--semantic --allow-remote-cli] [--out projection.json]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from packages.importers.canonical import validate_jsonl_snapshot
from . import project_run_bundle


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Project canonical prc.events.v1 JSONL into Work + Agents + Trace views.")
    ap.add_argument("events_jsonl", help="Path to canonical prc.events.v1 events.jsonl")
    ap.add_argument("--allow-partial", action="store_true", help="Allow projecting PARTIAL/CORRUPT_TAIL_SKIPPED streams.")
    ap.add_argument("--semantic", action="store_true", help="Enable optional Stage 2 semantic refinement via codex exec.")
    ap.add_argument("--allow-remote-cli", action="store_true", help="Explicit opt-in required with --semantic.")
    ap.add_argument("--out", help="Optional path to write JSON projection output.")
    args = ap.parse_args(argv)

    p = Path(args.events_jsonl)
    snap = validate_jsonl_snapshot(p, allow_partial=args.allow_partial)
    rep = snap["report"]
    if not rep["pass"]:
        print(json.dumps({"pass": False, "validation_report": rep}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1

    events = [row[2] for row in snap["rows"]]
    work_runner = None
    agents_runner = None
    if args.semantic:
        if not args.allow_remote_cli:
            print(json.dumps({"pass": False, "error": "REMOTE_CLI_CONSENT_REQUIRED_PASS_--allow-remote-cli"}), file=sys.stderr)
            return 2
        from eval.golden_v1.judge import run_agents_semantic_grouper, run_work_semantic_projector

        work_runner = lambda req: run_work_semantic_projector(req, allow_remote_cli=True)  # noqa: E731
        agents_runner = lambda cands: run_agents_semantic_grouper(cands, allow_remote_cli=True)  # noqa: E731

    bundle = project_run_bundle(
        events,
        work_semantic_runner=work_runner,
        agents_semantic_runner=agents_runner,
        allow_remote_cli=args.allow_remote_cli,
    )
    rendered = json.dumps(bundle, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(rendered + "\n", encoding="utf-8")
    else:
        print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
