"""CLI entry point for PRC PR-3 Dreaming, Controlled Apply/Undo, Ignore & Recurrence Audit."""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from packages.importers.canonical import sha256_file
from packages.importers.registry import PrcRegistry
from .engine import run_dreaming_cycle
from .ledger import EvolveLedgerStore, IGNORE_REASONS_ALL, read_jsonl
from .recurrence import audit_rule_recurrence


def _load_registry_runs(prc_home: Path | None) -> list[dict[str, Any]]:
    reg = PrcRegistry(prc_home=prc_home)
    runs: list[dict[str, Any]] = []
    for src in reg.list_sources(include_local_paths=True):
        ev_path_str = src.get("events_path")
        if not isinstance(ev_path_str, str) or not ev_path_str:
            continue
        ev_path = Path(ev_path_str)
        if not ev_path.exists() or ev_path.is_symlink():
            continue
        exp_sha = src.get("events_sha256")
        if isinstance(exp_sha, str) and exp_sha and sha256_file(ev_path) != exp_sha:
            continue
        evs = read_jsonl(ev_path)
        sess_id = src.get("run_id") or src.get("source_id")
        root_sess_id: str | None = None
        fallback_sess_id: str | None = None
        event_ts: str | None = None
        max_ts_dt: datetime | None = None
        run_project_key = str(src.get("project_key") or "").strip() or None
        run_project_source = str(src.get("project_source") or "").strip() or None
        for e in evs:
            ident = e.get("identity")
            if isinstance(ident, dict) and isinstance(ident.get("session_id"), str) and ident["session_id"].strip():
                cand_sid = ident["session_id"].strip()
                if fallback_sess_id is None:
                    fallback_sess_id = cand_sid
                if root_sess_id is None and ident.get("agent_id") == "root":
                    root_sess_id = cand_sid
            if e.get("type") == "session_start" and isinstance(e.get("payload"), dict):
                pl = e["payload"]
                if run_project_key is None and isinstance(pl.get("project_key"), str) and pl["project_key"].strip():
                    run_project_key = pl["project_key"].strip()
                if run_project_source is None and isinstance(pl.get("project_source"), str) and pl["project_source"].strip():
                    run_project_source = pl["project_source"].strip()
            timing = e.get("timing")
            if isinstance(timing, dict) and isinstance(timing.get("ts_utc"), str) and timing["ts_utc"].strip():
                cand_ts = timing["ts_utc"].strip()
                try:
                    cand_dt = datetime.fromisoformat(cand_ts.replace("Z", "+00:00"))
                    if cand_dt.tzinfo is None:
                        cand_dt = cand_dt.replace(tzinfo=timezone.utc)
                    if max_ts_dt is None or cand_dt > max_ts_dt:
                        max_ts_dt = cand_dt
                        event_ts = cand_ts
                except ValueError:
                    if event_ts is None:
                        event_ts = cand_ts
        if root_sess_id:
            sess_id = root_sess_id
        elif fallback_sess_id:
            sess_id = fallback_sess_id
        runs.append({
            "source_id": src["source_id"],
            "source_sha256": src.get("source_sha256"),
            "run_id": src["run_id"],
            "session_id": sess_id,
            "project_id": src.get("project_id"),
            "project_key": run_project_key,
            "project_source": run_project_source,
            "integrity": src.get("integrity", "COMPLETE"),
            # Use real canonical event timestamp (NEVER import updated_at!) so historical imports cannot pose as post-apply sessions! (PR3-R1-P1-04)
            "ts": event_ts,
            "captured_at": event_ts or src.get("updated_at"),
            "events": evs,
        })
    return runs


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="PRC PR-3 Dreaming & Evolve CLI")
    ap.add_argument("--prc-home", help="Override PRC_HOME directory (default: ~/.prc)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_dream = sub.add_parser("dream", help="Run 4-phase offline Dreaming cycle")
    p_dream.add_argument("--repo-root", help="Repo root for reading existing instruction files")
    p_dream.add_argument("--semantic", action="store_true", help="Enable opt-in Stage-2 proposal synthesis")
    p_dream.add_argument("--allow-remote-cli", action="store_true", help="Explicit consent for remote CLI")
    p_dream.add_argument("--respect-schedule", action="store_true", help="Wake only if idle/session threshold met")

    p_apply = sub.add_parser("apply", help="Apply an approved proposal by proposal_hash")
    p_apply.add_argument("--proposal-hash", required=True)
    p_apply.add_argument("--expected-sha256", required=True)
    p_apply.add_argument("--repo-root", required=True)

    p_undo = sub.add_parser("undo", help="Safely undo an applied rule by rule_id")
    p_undo.add_argument("--rule-id", required=True)
    p_undo.add_argument("--repo-root", required=True)

    p_ign = sub.add_parser("ignore", help="Record an Ignore reason tag for a proposal")
    p_ign.add_argument("--proposal-hash", required=True)
    p_ign.add_argument("--reason", required=True, choices=sorted(IGNORE_REASONS_ALL))
    p_ign.add_argument("--note", default="")

    sub.add_parser("audit", help="Run post-apply recurrence audit for all ledger rules")

    args = ap.parse_args(argv)
    prc_home = Path(args.prc_home) if args.prc_home else None
    store = EvolveLedgerStore(prc_home=prc_home)

    if args.cmd == "dream":
        if args.semantic and not args.allow_remote_cli:
            print(json.dumps({"pass": False, "error": "REMOTE_CLI_CONSENT_REQUIRED_PASS_--allow-remote-cli"}))
            return 2
        runs = _load_registry_runs(prc_home)
        repo_root = Path(args.repo_root) if args.repo_root else None
        synth = None
        if args.semantic and args.allow_remote_cli:
            eval_dir = Path(__file__).resolve().parents[2] / "eval" / "golden_v1"
            if str(eval_dir) not in sys.path:
                sys.path.insert(0, str(eval_dir))
            import judge as eval_judge
            synth = lambda skels: eval_judge.run_evolve_semantic_batch(skels, allow_remote_cli=True)  # noqa: E731
        res = run_dreaming_cycle(
            runs=runs,
            store=store,
            repo_root=repo_root,
            semantic_synthesizer=synth,
            allow_remote_cli=bool(args.semantic and args.allow_remote_cli),
            manual_trigger=not args.respect_schedule,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "apply":
        if not store.proposals_path.exists():
            print(json.dumps({"pass": False, "error": "NO_PROPOSALS_STORE"}))
            return 2
        doc = json.loads(store.proposals_path.read_text(encoding="utf-8"))
        prop = next((p for p in (doc.get("proposals") or []) if p.get("proposal_hash") == args.proposal_hash), None)
        if prop is None:
            print(json.dumps({"pass": False, "error": f"PROPOSAL_NOT_FOUND:{args.proposal_hash}"}))
            return 2
        entry = store.apply_proposal(
            proposal=prop,
            repo_root=Path(args.repo_root),
            expected_pre_sha256=args.expected_sha256,
        )
        print(json.dumps({"pass": True, "ledger_entry": entry}, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "undo":
        ev = store.undo_rule(rule_id=args.rule_id, repo_root=Path(args.repo_root))
        print(json.dumps({"pass": True, "revert_event": ev}, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "ignore":
        rec = store.record_ignore(proposal_hash=args.proposal_hash, reason=args.reason, note=args.note)
        print(json.dumps({"pass": True, "ignore_record": rec}, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "audit":
        runs = _load_registry_runs(prc_home)
        sessions = [
            {
                "session_id": r["session_id"],
                "ts": r.get("ts"),
                "project_id": r.get("project_id"),
                "project_key": r.get("project_key"),
                "integrity": r.get("integrity", "COMPLETE"),
                "events": r["events"],
            }
            for r in runs
        ]
        eff = store.load_effective_rules()
        reports = [audit_rule_recurrence(rule, sessions) for _, rule in sorted(eff.items())]
        print(json.dumps({"pass": True, "audited_rules": reports}, ensure_ascii=False, indent=2))
        return 0

    return 2


if __name__ == "__main__":
    sys.exit(main())
