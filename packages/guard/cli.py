#!/usr/bin/env python3
"""PRC Guard CLI (`python3 -m packages.guard.cli pin | check-slice | check`).

Read-only, offline-first, and hook-compatible:
- Exit `0`: clean
- Exit `2`: P0 fence / self-report violation (or check-slice failure)
- Exit `3`: P1 cycle-cap / OpenHands stuck / strategy-loop drift
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from packages.guard.checker import notify_macos_finding, run_guard_check  # noqa: E402
from packages.guard.pin import (  # noqa: E402
    _HOST_HOME_PATH_RE,
    create_task_pin,
    load_task_pin,
    render_pin_summary,
    save_task_pin,
)
from packages.importers.canonical import SanitizeStats, sanitize_field_str  # noqa: E402
from packages.guard.slice_judge import (  # noqa: E402
    judge_canary_file,
    run_command_slice_check,
    run_ui_slice_check,
)


def _cmd_pin(args: argparse.Namespace) -> int:
    prc_home = Path(args.prc_home) if args.prc_home else None
    pin = create_task_pin(
        repo_root=Path(args.repo),
        pin_id=args.pin_id,
        goal_outcome=args.outcome,
        baseline_refs=list(args.ref or []),
        immutable_refs=list(args.immutable_ref or []),
        allowed_globs=list(args.allow or []),
        forbidden_globs=list(args.forbid or []),
        tests_preserved=not bool(args.no_test_guard),
        max_review_rounds=int(args.max_review_rounds),
        max_same_file_cycles=int(args.max_same_file_cycles),
        prc_home=prc_home,
    )
    if args.save:
        saved = save_task_pin(pin, prc_home=prc_home)
        print(render_pin_summary(pin))
        print(f"\n[SAVED 0600] {saved.name}")
    else:
        print(json.dumps(pin, ensure_ascii=False, indent=2))
    return 0


def _cmd_check_slice(args: argparse.Namespace) -> int:
    if args.kind == "ui_geometry":
        if not args.url:
            print(json.dumps({"pass": False, "failures": ["MISSING_URL"]}, ensure_ascii=False), file=sys.stderr)
            return 2
        spec = json.loads(Path(args.spec_json).read_text(encoding="utf-8")) if args.spec_json else None
        res = run_ui_slice_check(
            args.url,
            click_selector=args.click or None,
            wait_selector=args.wait or None,
            spec=spec,
            screenshot_path=Path(args.screenshot) if args.screenshot else None,
        )
    elif args.kind == "canary_json":
        if not args.canary_file:
            print(json.dumps({"pass": False, "failures": ["MISSING_CANARY_FILE"]}, ensure_ascii=False), file=sys.stderr)
            return 2
        res = judge_canary_file(
            Path(args.canary_file),
            min_samples=int(args.min_samples),
            max_refusal_rate=float(args.max_refusal_rate),
            min_answer_rate=float(args.min_answer_rate),
        )
    elif args.kind == "command":
        if not args.cmd:
            print(json.dumps({"pass": False, "failures": ["MISSING_CMD"]}, ensure_ascii=False), file=sys.stderr)
            return 2
        res = run_command_slice_check(args.cmd, cwd=Path(args.repo).expanduser().resolve())
    else:
        return 2

    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("pass") else 2


def _cmd_check(args: argparse.Namespace) -> int:
    pin = load_task_pin(Path(args.pin))
    # Preserve raw symlink path (do NOT pre-resolve!) so `check_git_fence` rejects symlinked worktrees
    worktree = Path(args.worktree).expanduser() if args.worktree else None
    log_path = Path(args.log).expanduser() if args.log else None

    if not args.watch:
        res = run_guard_check(pin, repo_root=worktree, log_path=log_path, provider=args.provider)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        if args.notify:
            for f in res["findings"]:
                notify_macos_finding(f, enabled=True)
        return int(res["exit_code"])

    interval = max(2.0, float(args.interval))
    seen_alerts: set[str] = set()
    print(f"[PRC Guard] Read-only watch started · pin={pin['pin_id']} · notify={bool(args.notify)}", flush=True)
    try:
        while True:
            res = run_guard_check(pin, repo_root=worktree, log_path=log_path, provider=args.provider)
            for f in res["findings"]:
                key = f"{f.get('severity')}:{f.get('code')}:{f.get('file_path')}:{f.get('line')}:{f.get('evidence', '')[:40]}"
                if key in seen_alerts:
                    continue
                seen_alerts.add(key)
                print(json.dumps(f, ensure_ascii=False), flush=True)
                if args.notify:
                    notify_macos_finding(f, enabled=True)
            time.sleep(interval)
    except KeyboardInterrupt:
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PRC v2 Direction 1 — Read-Only Anti-Drift Guard CLI")
    sub = parser.add_subparsers(dest="subcmd", required=True)

    p_pin = sub.add_parser("pin", help="Create a fail-closed Task Pin anchored to in-repo baseline files")
    p_pin.add_argument("--repo", default=".")
    p_pin.add_argument("--prc-home", default=None)
    p_pin.add_argument("--pin-id", required=True)
    p_pin.add_argument("--outcome", required=True)
    p_pin.add_argument("--ref", action="append", default=[])
    p_pin.add_argument("--immutable-ref", action="append", default=[])
    p_pin.add_argument("--allow", action="append", default=[])
    p_pin.add_argument("--forbid", action="append", default=[])
    p_pin.add_argument("--max-review-rounds", type=int, default=2)
    p_pin.add_argument("--max-same-file-cycles", type=int, default=3)
    p_pin.add_argument("--no-test-guard", action="store_true")
    p_pin.add_argument("--save", action="store_true")
    p_pin.set_defaults(func=_cmd_pin)

    p_sl = sub.add_parser("check-slice", help="Run a 5-minute early artifact Outside Judge")
    p_sl.add_argument("--kind", choices=["ui_geometry", "canary_json", "command"], required=True)
    p_sl.add_argument("--repo", default=".")
    p_sl.add_argument("--url", default=None)
    p_sl.add_argument("--click", default="#navAgents")
    p_sl.add_argument("--wait", default="#agentsMapViewport")
    p_sl.add_argument("--spec-json", default=None)
    p_sl.add_argument("--screenshot", default=None)
    p_sl.add_argument("--canary-file", default=None)
    p_sl.add_argument("--min-samples", type=int, default=1)
    p_sl.add_argument("--max-refusal-rate", type=float, default=0.50)
    p_sl.add_argument("--min-answer-rate", type=float, default=0.50)
    p_sl.add_argument("--cmd", default=None)
    p_sl.set_defaults(func=_cmd_check_slice)

    p_chk = sub.add_parser("check", help="Run read-only Git fence + cycle-cap + self-report check (Hook-ready)")
    p_chk.add_argument("--pin", required=True)
    p_chk.add_argument("--worktree", default=None)
    p_chk.add_argument("--log", default=None)
    p_chk.add_argument("--provider", default="auto")
    p_chk.add_argument("--watch", action="store_true")
    p_chk.add_argument("--interval", type=float, default=5.0)
    p_chk.add_argument("--notify", action="store_true")
    p_chk.set_defaults(func=_cmd_check)

    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except Exception as exc:
        clean_msg, _ = sanitize_field_str(str(exc)[:320], SanitizeStats())
        clean_msg = _HOST_HOME_PATH_RE.sub("~", clean_msg or "")[:240]
        print(
            json.dumps(
                {"status": "ERROR", "exit_code": 1, "error_type": type(exc).__name__, "message": clean_msg},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
