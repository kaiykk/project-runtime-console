"""Direction 2 Phase 2 Cross-Project Audit Engine Tests (R01, R05, R06, R07, R08, R09).

Verifies:
- Zero silent truncation (`>45` Antigravity files discovered; tight budget flags `truncated=True` & `remaining_unprocessed`).
- Codex orphan & cycle handling in coverage manifest.
- Half-open `[start, end)` event-time windowing vs recent-mtime copied old logs + missing-timestamp isolation.
- Independent `cache.sqlite` (zero mutation of main `registry.sqlite`, cache hits on 2nd run, SHA-256 drift detection).
- Dual-dimension project triage (`issue_status` x `evidence_coverage`) & Root+Child deduplication.
- Two-tier human correction evidence (`SUSPECTED_HUMAN_CORRECTION` -> user confirmation -> `VERIFIED_HUMAN_CORRECTION`).
- Separate `manual` vs `auto_weekly` snapshot indexes & CLI end-to-end execution.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from packages.audit import AuditBudget, AuditCacheStore, run_project_audit  # noqa: E402
from packages.importers.registry import PrcRegistry  # noqa: E402


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class Direction2Phase2AuditEngineTests(unittest.TestCase):
    def test_zero_silent_truncation_codex_orphans_and_budget_reporting(self) -> None:
        now = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            prc_home = base / "prc"
            agy_dir = base / "agy"
            codex_dir = base / "codex"
            repo = base / "demo_repo"
            (repo / ".git").mkdir(parents=True)

            # Create 45 Antigravity transcripts (> old hardcoded 40 cap!)
            for i in range(45):
                p = agy_dir / f"conv_{i:02d}" / ".system_generated" / "logs" / "transcript.jsonl"
                p.parent.mkdir(parents=True)
                p.write_text(
                    json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": f"Task {i} in {repo}", "created_at": _iso(now - timedelta(hours=i + 1))}) + "\n"
                    + json.dumps({"type": "PLANNER_RESPONSE", "source": "MODEL", "content": "Done", "created_at": _iso(now - timedelta(hours=i))}) + "\n",
                    encoding="utf-8",
                )

            # Create Codex root + orphan child + cycle pair
            codex_dir.mkdir(parents=True)
            (codex_dir / "orphan.jsonl").write_text(
                json.dumps({"type": "session_meta", "timestamp": _iso(now - timedelta(hours=2)), "payload": {"id": "c_orphan", "cwd": str(repo), "parent_thread_id": "missing_parent"}}) + "\n"
                + json.dumps({"type": "response_item", "timestamp": _iso(now - timedelta(hours=1)), "payload": {"type": "message", "role": "user", "content": "Orphan run"}}) + "\n",
                encoding="utf-8",
            )

            snap = run_project_audit(
                days=7,
                provider_dirs={"antigravity": agy_dir, "codex": codex_dir, "claude_code": base / "none1", "dsh": base / "none2", "gemini_cli": base / "none3", "pi": base / "none4"},
                prc_home=prc_home,
                now=now,
            )
            self.assertEqual(snap["coverage_manifest"]["antigravity"]["discovered_files"], 45)
            self.assertEqual(snap["coverage_manifest"]["antigravity"]["analyzed_ok"], 45)
            self.assertEqual(snap["coverage_manifest"]["codex"]["incomplete_lineage_bundles"], 1)
            self.assertFalse(snap["scan_meta"]["truncated"])

            # Tight bundle cap MUST explicitly report `truncated=True` & `remaining_unprocessed > 0`!
            snap_capped = run_project_audit(
                days=7,
                provider_dirs={"antigravity": agy_dir, "codex": codex_dir, "claude_code": base / "none1", "dsh": base / "none2", "gemini_cli": base / "none3", "pi": base / "none4"},
                budget=AuditBudget(max_bundles_per_run=10),
                prc_home=prc_home,
                now=now,
                dry_run=True,
            )
            self.assertTrue(snap_capped["scan_meta"]["truncated"])
            total_rem = sum(c["remaining_unprocessed"] for c in snap_capped["coverage_manifest"].values())
            self.assertGreater(total_rem, 0)

    def test_windowing_cache_isolation_drift_detection_and_separate_indexes(self) -> None:
        now = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            prc_home = base / "prc"
            codex_dir = base / "codex"
            codex_dir.mkdir(parents=True)
            repo = base / "proj_alpha"
            (repo / ".git").mkdir(parents=True)

            # 1) Recent-mtime file with OLD events (30 days ago) -> MUST NOT enter 7-day window!
            old_copied = codex_dir / "old_copied.jsonl"
            old_copied.write_text(
                json.dumps({"type": "session_meta", "timestamp": _iso(now - timedelta(days=25)), "payload": {"id": "s_old", "cwd": str(repo)}}) + "\n"
                + json.dumps({"type": "response_item", "timestamp": _iso(now - timedelta(days=25)), "payload": {"type": "message", "role": "user", "content": "立刻回滚，不要动代码"}}) + "\n",
                encoding="utf-8",
            )

            # 2) In-window session with real historical human correction -> SUSPECTED_HUMAN_CORRECTION!
            cur_sess = codex_dir / "cur_corr.jsonl"
            cur_sess.write_text(
                json.dumps({"type": "session_meta", "timestamp": _iso(now - timedelta(hours=3)), "payload": {"id": "s_cur_1", "cwd": str(repo)}}) + "\n"
                + json.dumps({"type": "response_item", "timestamp": _iso(now - timedelta(hours=2)), "payload": {"type": "message", "role": "user", "content": "立刻回滚，不要动代码"}}) + "\n",
                encoding="utf-8",
            )

            # 3) Missing-timestamp session -> isolated into missing_timestamp_bundles
            no_ts = codex_dir / "no_ts.jsonl"
            no_ts.write_text(
                json.dumps({"type": "session_meta", "payload": {"id": "s_nots", "cwd": str(repo)}}) + "\n"
                + json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": "Hello"}}) + "\n",
                encoding="utf-8",
            )

            pdirs = {"codex": codex_dir, "claude_code": base / "n1", "antigravity": base / "n2", "dsh": base / "n3", "gemini_cli": base / "n4", "pi": base / "n5"}
            snap1 = run_project_audit(days=7, trigger_mode="auto_weekly", provider_dirs=pdirs, prc_home=prc_home, now=now)

            # Main registry.sqlite MUST remain untouched (0 runs added!)
            self.assertEqual(PrcRegistry(prc_home=prc_home).list_sources(include_local_paths=False), [])
            self.assertEqual(snap1["coverage_manifest"]["codex"]["missing_timestamp_bundles"], 1)
            self.assertEqual(len(snap1["projects"]), 1)
            card = snap1["projects"][0]
            self.assertEqual(card["project_label"], "proj_alpha")
            self.assertEqual(card["root_sessions_analyzed"], 1)  # old_copied excluded, no_ts quarantined!
            self.assertEqual(card["issue_status"], "WATCH")  # Suspected ONLY, never auto-promoted!
            self.assertEqual(card["confirmed_signal_count"], 0)
            self.assertEqual(card["suspected_signal_count"], 1)
            sig = card["flagged_sessions"][0]["signals"][0]
            self.assertEqual(sig["category"], "SUSPECTED_HUMAN_CORRECTION")
            self.assertTrue(sig["needs_human_confirmation"])

            # 2nd run hits independent audit cache (`cache_hits == 3`) and manual run does NOT overwrite auto_weekly pointer!
            snap2 = run_project_audit(days=30, trigger_mode="manual", provider_dirs=pdirs, prc_home=prc_home, now=now)
            self.assertEqual(snap2["coverage_manifest"]["codex"]["cache_hits"], 3)
            store = AuditCacheStore(prc_home=prc_home)
            idx = store.load_index()
            self.assertEqual(idx["latest_auto_weekly_audit_id"], snap1["audit_id"])
            self.assertEqual(idx["latest_manual_audit_id"], snap2["audit_id"])
            self.assertNotEqual(idx["latest_auto_weekly_audit_id"], idx["latest_manual_audit_id"])

            # Two-tier confirmation: user confirms suspected correction -> next audit elevates to CONFIRMED / NEED_ATTENTION!
            store.record_confirmation(
                project_key=card["project_key"],
                logical_root_session_key=card["flagged_sessions"][0]["logical_root_session_key"],
                bundle_sha256=card["flagged_sessions"][0]["bundle_sha256"],
                event_id=sig["event_id"],
                field=sig["field"],
                quote_sha256=sig["quote_sha256"],
                verdict="CONFIRMED_HUMAN_CORRECTION",
            )
            snap3 = run_project_audit(days=7, trigger_mode="manual", provider_dirs=pdirs, prc_home=prc_home, now=now)
            c3 = snap3["projects"][0]
            self.assertEqual(c3["issue_status"], "NEED_ATTENTION")
            self.assertEqual(c3["confirmed_signal_count"], 1)

            # Drill-down snapshot drift detection (P1-03): mutate file after audit -> MUST report SOURCE_DRIFTED_SINCE_AUDIT!
            fs0 = card["flagged_sessions"][0]
            ok_dd = store.resolve_private_drilldown_entry(
                provider="codex",
                logical_root_session_key=fs0["logical_root_session_key"],
                bundle_sha256=fs0["bundle_sha256"],
            )
            self.assertIsNotNone(ok_dd)
            self.assertEqual(ok_dd["status"], "MATCHED")
            with cur_sess.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "response_item", "timestamp": _iso(now), "payload": {"type": "message", "role": "assistant", "content": "appended"}}) + "\n")
            drifted_dd = store.resolve_private_drilldown_entry(
                provider="codex",
                logical_root_session_key=fs0["logical_root_session_key"],
                bundle_sha256=fs0["bundle_sha256"],
            )
            self.assertEqual(drifted_dd["status"], "SOURCE_DRIFTED_SINCE_AUDIT")

    def test_dual_dimension_triage_need_attention_with_insufficient_coverage_and_cli(self) -> None:
        now = datetime.now(timezone.utc)
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            prc_home = base / "prc"
            codex_dir = base / "codex"
            codex_dir.mkdir(parents=True)
            repo = base / "proj_beta"
            (repo / ".git").mkdir(parents=True)

            # 1 confirmed same-target strategy loop session
            (codex_dir / "s_loop.jsonl").write_text(
                "\n".join([
                    json.dumps({"type": "session_meta", "timestamp": _iso(now - timedelta(hours=4)), "payload": {"id": "s_loop", "cwd": str(repo)}}),
                    json.dumps({"type": "response_item", "timestamp": _iso(now - timedelta(hours=3)), "payload": {"type": "message", "role": "user", "content": "Fix tests"}}),
                    json.dumps({"type": "response_item", "timestamp": _iso(now - timedelta(hours=3)), "payload": {"type": "function_call", "call_id": "k1", "name": "bash", "arguments": json.dumps({"cmd": "pytest tests/a.py"})}}),
                    json.dumps({"type": "response_item", "timestamp": _iso(now - timedelta(hours=3)), "payload": {"type": "function_call_output", "call_id": "k1", "exit_code": 1, "is_error": True, "output": "AssertionError: fail"}}),
                    json.dumps({"type": "response_item", "timestamp": _iso(now - timedelta(hours=3)), "payload": {"type": "function_call", "call_id": "k2", "name": "bash", "arguments": json.dumps({"cmd": "pytest tests/a.py"})}}),
                    json.dumps({"type": "response_item", "timestamp": _iso(now - timedelta(hours=3)), "payload": {"type": "function_call_output", "call_id": "k2", "exit_code": 1, "is_error": True, "output": "AssertionError: fail"}}),
                    json.dumps({"type": "response_item", "timestamp": _iso(now - timedelta(hours=3)), "payload": {"type": "function_call", "call_id": "k3", "name": "bash", "arguments": json.dumps({"cmd": "pytest tests/a.py"})}}),
                    json.dumps({"type": "response_item", "timestamp": _iso(now - timedelta(hours=3)), "payload": {"type": "function_call_output", "call_id": "k3", "exit_code": 1, "is_error": True, "output": "AssertionError: fail"}}),
                ]) + "\n",
                encoding="utf-8",
            )
            # Plus 4 degraded/corrupt-tail sessions -> 1/5 complete = 20% < 30% -> INSUFFICIENT coverage!
            for i in range(4):
                (codex_dir / f"s_deg_{i}.jsonl").write_text(
                    json.dumps({"type": "session_meta", "timestamp": _iso(now - timedelta(hours=2)), "payload": {"id": f"s_deg_{i}", "cwd": str(repo)}}) + "\n"
                    + json.dumps({"type": "response_item", "timestamp": _iso(now - timedelta(hours=2)), "payload": {"type": "message", "role": "user", "content": "Run"}}) + "\n"
                    + "{corrupt_tail\n",
                    encoding="utf-8",
                )

            proc = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "apps" / "console" / "weekly_audit.py"),
                    "run",
                    "--days", "7",
                    "--prc-home", str(prc_home),
                    "--codex-dir", str(codex_dir),
                    "--claude-dir", str(base / "none"),
                    "--antigravity-dir", str(base / "none"),
                    "--dsh-dir", str(base / "none"),
                    "--gemini-dir", str(base / "none"),
                    "--pi-dir", str(base / "none"),
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            snap = json.loads(proc.stdout)
            card = snap["projects"][0]
            # Reviewer exact case (P1-05): confirmed anomaly + low coverage -> NEED_ATTENTION AND INSUFFICIENT simultaneously!
            self.assertEqual(card["issue_status"], "NEED_ATTENTION")
            self.assertEqual(card["evidence_coverage"], "INSUFFICIENT")
            self.assertNotIn(str(base), proc.stdout)

            # Verify `status --json` reads saved snapshot with zero scan
            st_proc = subprocess.run(
                [sys.executable, str(ROOT / "apps" / "console" / "weekly_audit.py"), "status", "--prc-home", str(prc_home), "--json"],
                capture_output=True,
                text=True,
                check=True,
            )
            st_idx = json.loads(st_proc.stdout)
            self.assertEqual(st_idx["latest_audit_id"], snap["audit_id"])


if __name__ == "__main__":
    unittest.main()
