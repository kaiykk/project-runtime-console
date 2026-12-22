#!/usr/bin/env python3
"""PRC v1 Manual Importer & Registry CLI (zero passive disk scanning, Draft 2020-12 + digest integrity enforced)."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .canonical import validate_jsonl_stream
from .claude_code import import_claude_code
from .codex import import_codex
from .multi_agent import import_antigravity, import_dsh, import_gemini_cli, import_pi_session
from .pi_joiner import join_pi_run
from .registry import PrcRegistry
from .tracevista import import_tracevista


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="prc-import", description="PRC v1 explicit log importer & Pi joiner")
    ap.add_argument("--prc-home", type=Path, default=None, help="Override PRC_HOME storage directory")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_imp = sub.add_parser("import", help="Explicitly import a historical log into PRC registered store")
    p_imp.add_argument(
        "--provider",
        choices=["claude_code", "codex", "antigravity", "dsh", "gemini_cli", "pi", "tracevista"],
        required=True,
    )
    p_imp.add_argument("root_file", type=Path)
    p_imp.add_argument("--child", type=Path, action="append", default=[], help="Optional explicit child/subagent log path(s)")

    sub.add_parser("list", help="List registered PRC sources (never scans private directories)")

    p_join = sub.add_parser("join-pi", help="Corroborate parent-child lineage on a captured Pi run directory")
    p_join.add_argument("run_dir", type=Path)
    p_join.add_argument("--allow-partial", action="store_true", help="Permit PARTIAL/CORRUPT_TAIL_SKIPPED integrity when schema errors are zero")

    p_val = sub.add_parser("validate", help="Strictly validate every line of a prc.events.v1 JSONL file against Draft 2020-12 + payload digests")
    p_val.add_argument("events_jsonl", type=Path)
    p_val.add_argument("--allow-corrupt-tail", action="store_true", help="Permit CORRUPT_TAIL_SKIPPED when >=1 valid record exists")
    p_val.add_argument("--allow-partial", action="store_true", help="Permit PARTIAL/TRUNCATED recovery logs when >=1 valid record exists")

    args = ap.parse_args(argv)
    reg = PrcRegistry(args.prc_home)

    if args.cmd == "import":
        if args.provider == "claude_code":
            bundle = import_claude_code(args.root_file, args.child)
        elif args.provider == "codex":
            bundle = import_codex(args.root_file, args.child)
        elif args.provider == "antigravity":
            bundle = import_antigravity(args.root_file, args.child)
        elif args.provider == "dsh":
            bundle = import_dsh(args.root_file, args.child)
        elif args.provider == "gemini_cli":
            bundle = import_gemini_cli(args.root_file, args.child)
        elif args.provider == "pi":
            bundle = import_pi_session(args.root_file, args.child)
        else:
            bundle = import_tracevista(args.root_file)
        stored = reg.store_imported_events(**bundle)
        print(json.dumps(stored, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "list":
        sources = reg.list_sources(include_local_paths=False)
        print(json.dumps({"count": len(sources), "sources": sources}, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "join-pi":
        joined = join_pi_run(args.run_dir)

        def strip_events(node: dict) -> dict:
            out = {k: v for k, v in node.items() if k != "events"}
            if "children" in out:
                out["children"] = [strip_events(c) for c in out["children"]]
            return out

        summary = {
            "run_dir": joined["run_dir"],
            "overall_integrity": joined["overall_integrity"],
            "parent_integrity": joined["parent_integrity"],
            "parent_event_count": joined["parent_event_count"],
            "parent_schema_errors": joined["parent_schema_errors"],
            "conflict_errors": joined.get("conflict_errors", []),
            "children": [strip_events(c) for c in joined["children"]],
        }
        print(json.dumps(summary, ensure_ascii=False, indent=2))

        def has_child_errs(nodes: list[dict]) -> bool:
            return any(bool(n["schema_errors"]) or bool(n.get("conflict_reason")) or has_child_errs(n.get("children", [])) for n in nodes)

        has_err = bool(joined["parent_schema_errors"]) or bool(joined.get("conflict_errors")) or has_child_errs(joined["children"])
        integrity_failed = (not args.allow_partial) and (joined["overall_integrity"] != "COMPLETE")
        return 1 if (has_err or integrity_failed) else 0

    if args.cmd == "validate":
        res = validate_jsonl_stream(
            args.events_jsonl,
            allow_corrupt_tail=args.allow_corrupt_tail,
            allow_partial=args.allow_partial,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["pass"] else 1

    return 1


if __name__ == "__main__":
    sys.exit(main())
