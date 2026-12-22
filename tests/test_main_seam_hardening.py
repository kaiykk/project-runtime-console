"""Deterministic Regression Suite for Main High-Risk Seam Hardening (`F1`, `P0-01..P0-07`, `P1-01..P1-17`, `P2`).

Directly encodes every pure-memory counterexample identified during Clean-Room Cross-Model Blind Audit
across Guard (`packages/guard/`), Audit (`packages/audit/`), Dreaming (`packages/dreaming/`),
Discovery (`apps/console/discovery.py`), and Console API (`apps/console/v1_api.py`).
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from contextlib import redirect_stderr
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest import mock

from apps.console.discovery import discover_recent_sessions, import_discovered_bundle
from apps.console.v1_api import PrcV1Api, _origin_matches_localhost_host
from packages.audit import (
    AuditBudget,
    AuditCacheStore,
    reapply_confirmations_to_snapshot,
    run_project_audit,
    scan_all_providers,
)
from packages.dreaming.engine import extract_friction_signals_from_run, run_dreaming_cycle
from packages.dreaming.ledger import (
    EvolveLedgerStore,
    EvolveSecurityError,
    append_jsonl_durable,
    compute_proposal_hash,
    compute_target_sha256,
    read_jsonl,
)
from packages.dreaming.recurrence import audit_rule_recurrence
from packages.guard import (
    check_event_stream,
    check_git_fence,
    create_task_pin,
    judge_canary_outputs,
    judge_ui_geometry,
    load_canonical_events,
    run_guard_check,
    save_task_pin,
)
from packages.guard.cli import main as guard_cli_main
from packages.importers.canonical import build_event
from packages.importers.claude_code import import_claude_code
from packages.importers.multi_agent import import_gemini_cli
from packages.importers.project_identity import resolve_project_identity
from packages.importers.registry import PrcRegistry


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _init_git_repo(root: Path, *, filename: str = "README.md") -> str:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "hardening@example.local")
    _git(root, "config", "user.name", "PRC Hardening")
    (root / "AGENTS.md").write_text("# Rules\n", encoding="utf-8")
    (root / filename).write_text("seed\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "init")
    return _git(root, "rev-parse", "HEAD")


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class TestMainSeamHardening(unittest.TestCase):
    # --- F1 + Guard P1-11..P1-17 + P0-06 CLI ---

    def test_f1_guard_complete_partial_and_first_line_streams(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            ev1 = build_event(
                source_id="src_f1",
                provider="pi",
                ingest_mode="live_extension",
                integrity="COMPLETE",
                record_ordinal=0,
                event_id="ev_0",
                run_id="run_f1",
                session_id="sess_f1",
                project_id="demo",
                agent_id="root",
                ev_type="tool_start",
                payload={"tool_call_id": "c1", "tool_name": "run_command", "args": {"CommandLine": "pytest"}},
                line=1,
                byte_offset=0,
            )
            ev2 = build_event(
                source_id="src_f1",
                provider="pi",
                ingest_mode="live_extension",
                integrity="COMPLETE",
                record_ordinal=1,
                event_id="ev_1",
                run_id="run_f1",
                session_id="sess_f1",
                project_id="demo",
                agent_id="root",
                ev_type="tool_end",
                payload={"tool_call_id": "c1", "tool_name": "run_command", "is_error": False, "exit_code": 0, "result_text": "1 passed"},
                line=2,
                byte_offset=100,
            )

            # 1) Healthy COMPLETE stream MUST NOT be rejected! (F1)
            f_ok = base / "complete.jsonl"
            f_ok.write_text(json.dumps(ev1) + "\n", encoding="utf-8")
            self.assertEqual(len(load_canonical_events(f_ok)), 1)

            # 2) Complete + partial tail -> accepts complete prefix
            f_ok.write_text(json.dumps(ev1) + "\n" + '{"schema_version":"prc.events.v1","half', encoding="utf-8")
            self.assertEqual(len(load_canonical_events(f_ok)), 1)

            # 3) Tail completed -> accepts both records cleanly!
            f_ok.write_text(json.dumps(ev1) + "\n" + json.dumps(ev2) + "\n", encoding="utf-8")
            self.assertEqual(len(load_canonical_events(f_ok)), 2)

            # 4) Unfinished very-first line -> 0 events, no crash
            f_first = base / "first_partial.jsonl"
            f_first.write_text('{"schema_version":"prc.events.v1","partial', encoding="utf-8")
            self.assertEqual(load_canonical_events(f_first), [])

            # 5) Mid-stream corrupt line -> fail closed
            f_bad = base / "mid_bad.jsonl"
            f_bad.write_text(json.dumps(ev1) + "\n{bad\n" + json.dumps(ev2) + "\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_canonical_events(f_bad)

    def test_guard_p1_11_to_17_and_p0_06_cli_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            prc_home = base / "prc"
            repo_a = base / "dir_a" / "same_name"
            repo_b = base / "dir_b" / "same_name"
            _init_git_repo(repo_a)
            _init_git_repo(repo_b, filename="OTHER.md")

            # P1-17: non-saving create_task_pin must NOT mkdir prc_home
            pin_a = create_task_pin(
                repo_root=repo_a,
                pin_id="pin_a",
                goal_outcome="Test repo A fence",
                forbidden_globs=["禁止目录/**"],
                prc_home=prc_home,
            )
            self.assertFalse(prc_home.exists())

            # P1-16: zero inputs to run_guard_check must fail closed!
            with self.assertRaises(ValueError):
                run_guard_check(pin_a)

            # P1-11: Pin A checked against Repo B (even same basename!) MUST fail closed!
            with self.assertRaises(ValueError):
                check_git_fence(repo_b, pin_a, prc_home=prc_home)

            # P1-11: Invalid base_commit MUST NOT silently fall back to HEAD!
            bad_base_pin = dict(pin_a, base_commit="deadbeef" * 5)
            with self.assertRaises(ValueError):
                check_git_fence(repo_a, bad_base_pin, prc_home=prc_home)

            # P1-12: Chinese/Unicode forbidden path MUST NOT bypass via Git octal quoting!
            cn_dir = repo_a / "禁止目录"
            cn_dir.mkdir()
            (cn_dir / "中文规则.py").write_text("x = 1\n", encoding="utf-8")
            cn_findings = check_git_fence(repo_a, pin_a, prc_home=prc_home)
            self.assertTrue(any(f["code"] == "FORBIDDEN_PATH_WRITE" for f in cn_findings), cn_findings)

            # P1-11 + P0-06: CLI preserves symlink rejection and redacts host home path in stderr!
            fake_home_pin = "/" + "Users" + "/alice_secret/nonexistent_pin.json"
            buf = io.StringIO()
            with redirect_stderr(buf):
                rc = guard_cli_main(["check", "--pin", fake_home_pin])
            self.assertEqual(rc, 1)
            self.assertNotIn("/" + "Users" + "/alice_secret", buf.getvalue())

            # Concurrent-safe exclusive save_task_pin
            save_task_pin(pin_a, prc_home=prc_home, exclusive=True)
            with self.assertRaises(FileExistsError):
                save_task_pin(pin_a, prc_home=prc_home, exclusive=True)

            # P1-13: `cat pytest.ini` or `ruff check src` MUST NOT clear failed `pytest` self-report conflict!
            def _mk(et: str, ln: int, pl: dict[str, Any], aid: str = "root") -> dict[str, Any]:
                return {
                    "schema_version": "prc.events.v1",
                    "event_id": f"e{ln}",
                    "record_ordinal": ln,
                    "source": {"source_id": "s", "provider": "codex", "ingest_mode": "manual_import", "integrity": "COMPLETE"},
                    "identity": {"project_id": "p", "run_id": "r", "session_id": "s", "agent_id": aid, "turn_occurrence_id": f"t{ln}:1"},
                    "timing": {"ts_utc": "2026-12-22T01:00:00Z", "ts_ms": 1_700_000_000_000 + ln * 1000, "raw_ts": ln, "ts_status": "EXACT"},
                    "type": et,
                    "provenance": None,
                    "epistemic": {"origin": "NATIVE_OBSERVED", "verification_status": "UNVERIFIED"},
                    "privacy": {"redacted": False, "truncated": False, "omitted_hidden_reasoning": 0, "encrypted_payload": False, "unavailable_reason": None},
                    "evidence": {"source_id": "s", "line": ln, "byte_offset": ln * 10, "sanitized_payload_sha256": "a" * 64, "verbatim_fields": ["text", "result_text"]},
                    "payload": pl,
                }

            evs_p13 = [
                _mk("tool_start", 1, {"tool_call_id": "t1", "tool_name": "run_command", "args": {"CommandLine": "pytest tests/test_a.py"}}),
                _mk("tool_end", 2, {"tool_call_id": "t1", "tool_name": "run_command", "is_error": True, "result_text": "FAILED"}),
                _mk("tool_start", 3, {"tool_call_id": "t2", "tool_name": "run_command", "args": {"CommandLine": "cat pytest.ini && ruff check src"}}),
                _mk("tool_end", 4, {"tool_call_id": "t2", "tool_name": "run_command", "is_error": False, "exit_code": 0, "result_text": "All checks passed"}),
                _mk("assistant_message", 5, {"text": "单测全绿，全部通过！"}),
            ]
            f_p13 = check_event_stream(evs_p13, pin_a)
            sr = [f for f in f_p13 if f["code"] == "COMMAND_BOUND_SELF_REPORT_CONFLICT"]
            self.assertEqual(len(sr), 1)
            self.assertEqual(sr[0]["exit_code_source"], "DERIVED_FROM_IS_ERROR")
            self.assertNotIn("退出码为 1", sr[0]["summary_zh"])

            # P1-14: REQUESTED file_change & cross-agent verify MUST NOT trigger same-file cycle cap!
            evs_p14: list[dict[str, Any]] = []
            for i in range(4):
                evs_p14.append(_mk("file_change", i * 3 + 1, {"file_path": "src/a.py", "file_evidence_level": "REQUESTED"}, aid="root"))
                evs_p14.append(_mk("tool_start", i * 3 + 2, {"tool_call_id": f"c{i}", "tool_name": "run_command", "args": {"CommandLine": "pytest"}}, aid="child_1"))
                evs_p14.append(_mk("tool_end", i * 3 + 3, {"tool_call_id": f"c{i}", "tool_name": "run_command", "is_error": False, "exit_code": 0, "result_text": "ok"}, aid="child_1"))
            self.assertEqual([f for f in check_event_stream(evs_p14, pin_a) if f["code"] == "ITERATION_CYCLE_CAP_EXCEEDED"], [])

            # P1-15: Empty UI spec & non-string/plan_only canary MUST fail closed!
            self.assertFalse(judge_ui_geometry(None, spec={})["pass"])
            self.assertFalse(judge_canary_outputs([{"answer": {"nested": "not a string"}}])["pass"])
            self.assertFalse(
                judge_canary_outputs(
                    [
                        {"answer": "Valid substantive engineering answer with concrete details."},
                        {"answer": "检索计划：先检索模块", "plan_only": True},
                    ],
                    min_samples=2,
                    min_answer_rate=0.5,
                    forbid_plan_only=True,
                )["pass"]
            )

    # --- P0-01 + P0-02 + P0-03 + P0-04 + P0-05 + P0-06 + P0-07 + P1-01..P1-10 + P2 ---

    def test_p0_01_02_cross_repo_isolation_dreaming_apply_and_worktree_undo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            prc_home = base / "prc"
            repo_a = base / "org1" / "shared_name"
            repo_b = base / "org2" / "shared_name"
            wt_a2 = base / "org1" / "wt_a2"
            _init_git_repo(repo_a)
            _init_git_repo(repo_b)
            _git(repo_a, "worktree", "add", "-q", "-b", "feat/second", str(wt_a2))

            pk_a = resolve_project_identity(raw_cwd=str(repo_a), prc_home=prc_home)["project_key"]
            pk_b = resolve_project_identity(raw_cwd=str(repo_b), prc_home=prc_home)["project_key"]
            self.assertNotEqual(pk_a, pk_b)

            # P0-02 Scenario 1: 1 failure from A + 1 failure from B MUST NOT merge into 1 proposal!
            def _make_run(sid: str, pk: str, proj: str) -> dict[str, Any]:
                ev = build_event(
                    source_id=f"src_{sid}",
                    provider="codex",
                    ingest_mode="manual_import",
                    integrity="COMPLETE",
                    record_ordinal=0,
                    event_id=f"ev_{sid}",
                    run_id=f"run_{sid}",
                    session_id=sid,
                    project_id=proj,
                    agent_id="root",
                    ev_type="tool_end",
                    payload={"tool_call_id": "t1", "tool_name": "run_command", "is_error": True, "exit_code": 1, "result_text": "No such file or directory: missing.py"},
                    line=1,
                    byte_offset=0,
                    verbatim_fields=["result_text"],
                )
                return {
                    "source_id": f"src_{sid}",
                    "session_id": sid,
                    "run_id": f"run_{sid}",
                    "project_id": proj,
                    "project_key": pk,
                    "project_source": "git_common_dir",
                    "events": [ev],
                }

            store = EvolveLedgerStore(prc_home=prc_home)
            res_cross = run_dreaming_cycle(
                runs=[_make_run("s_a1", pk_a, "shared_name"), _make_run("s_b1", pk_b, "shared_name")],
                store=store,
                repo_root=repo_a,
                manual_trigger=True,
            )
            self.assertEqual(res_cross["proposals"], [])

            # P0-02 Scenario 2: 2 failures from A while target is B -> Dreaming rejects CROSS_REPO_SCOPE_MISMATCH!
            prc2 = base / "prc2"
            pk_a2 = resolve_project_identity(raw_cwd=str(repo_a), prc_home=prc2)["project_key"]
            store2 = EvolveLedgerStore(prc_home=prc2)
            res_wrong_target = run_dreaming_cycle(
                runs=[_make_run("s_a1", pk_a2, "shared_name"), _make_run("s_a2", pk_a2, "shared_name")],
                store=store2,
                repo_root=repo_b,
                manual_trigger=True,
            )
            self.assertEqual(res_wrong_target["proposals"], [])
            self.assertTrue(any(r["reject_code"] == "CROSS_REPO_SCOPE_MISMATCH" for r in res_wrong_target["rejected_candidates"]))

            # P0-02 Scenario 3: Proposal generated for repo_a CANNOT be applied to repo_b, AND applied rule on repo_a CANNOT be undone on wt_a2!
            prc3 = base / "prc3"
            pk_a3 = resolve_project_identity(raw_cwd=str(repo_a), prc_home=prc3)["project_key"]
            store3 = EvolveLedgerStore(prc_home=prc3)
            res_a = run_dreaming_cycle(
                runs=[_make_run("s_a1", pk_a3, "shared_name"), _make_run("s_a2", pk_a3, "shared_name")],
                store=store3,
                repo_root=repo_a,
                manual_trigger=True,
            )
            self.assertEqual(len(res_a["proposals"]), 1)
            prop_a = res_a["proposals"][0]
            pre_sha_b = compute_target_sha256(repo_b / "AGENTS.md")
            with self.assertRaises(EvolveSecurityError):
                store3.apply_proposal(proposal=prop_a, repo_root=repo_b, expected_pre_sha256=pre_sha_b)

            pre_sha_a = compute_target_sha256(repo_a / "AGENTS.md")
            applied = store3.apply_proposal(proposal=prop_a, repo_root=repo_a, expected_pre_sha256=pre_sha_a)
            # Copy identical AGENTS.md content into wt_a2 -> Undo on wt_a2 MUST STILL BE REJECTED!
            (wt_a2 / "AGENTS.md").write_bytes((repo_a / "AGENTS.md").read_bytes())
            with self.assertRaises(EvolveSecurityError):
                store3.undo_rule(rule_id=applied["rule_id"], repo_root=wt_a2)
            # Undo on exact original repo_a succeeds!
            rev = store3.undo_rule(rule_id=applied["rule_id"], repo_root=repo_a)
            self.assertEqual(rev["status"], "REVERTED")

    def test_p0_03_04_05_06_07_and_p1_audit_confirm_discovery_and_origin(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            prc_home = base / "prc"

            # P2: HTTPS Origin against HTTP localhost server rejected
            ok_https, _ = _origin_matches_localhost_host("https://127.0.0.1:4173", "127.0.0.1:4173")
            self.assertFalse(ok_https)
            ok_http, _ = _origin_matches_localhost_host("http://127.0.0.1:4173", "127.0.0.1:4173")
            self.assertTrue(ok_http)

            # P0-06: Gemini hidden thinking block MUST NOT leak into `/discover` title_preview!
            g_dir = base / "gemini"
            chat_dir = g_dir / "demo_proj" / "chats"
            chat_dir.mkdir(parents=True)
            g_file = chat_dir / "session-1.json"
            g_file.write_text(
                json.dumps({
                    "sessionId": "g_sess_1",
                    "messages": [
                        {
                            "type": "user",
                            "content": [
                                {"type": "thinking", "text": "SECRET_HIDDEN_THOUGHT_LEAK"},
                                {"type": "text", "text": "Visible user prompt"},
                            ],
                        }
                    ],
                }),
                encoding="utf-8",
            )
            cands, imap = discover_recent_sessions(
                days=7,
                codex_dir=base / "n1",
                claude_dir=base / "n2",
                antigravity_dir=base / "n3",
                dsh_dir=base / "n4",
                gemini_dir=g_dir,
                pi_dir=base / "n5",
                prc_home=prc_home,
            )
            self.assertEqual(len(cands), 1)
            self.assertNotIn("SECRET_HIDDEN_THOUGHT_LEAK", cands[0]["title_preview"])
            self.assertIn("Visible user prompt", cands[0]["title_preview"])

            # P1-09: Replacing discovered source file after discovery MUST fail closed on import!
            g_file.write_text(json.dumps({"sessionId": "g_sess_2", "messages": [{"type": "user", "content": "replaced"}]}), encoding="utf-8")
            with self.assertRaises(ValueError):
                import_discovered_bundle(imap[cands[0]["candidate_id"]], prc_home=prc_home)

            # P0-06 + P0-04 + P0-07: Confirmation note redacts host path, concurrent appends lose ZERO records,
            # and confirmations are strictly scoped by `(project_key, session_key)`!
            astore = AuditCacheStore(prc_home=prc_home)
            host_secret_note = "checked at /" + "Users" + "/alice_private/repo/file.py"
            rec_a = astore.record_confirmation(
                project_key="proj_A",
                logical_root_session_key="sess_A",
                bundle_sha256="a" * 64,
                event_id="ev_1",
                field="text",
                quote_sha256="q" * 24,
                verdict="CONFIRMED_HUMAN_CORRECTION",
                note=host_secret_note,
            )
            self.assertNotIn("/" + "Users" + "/alice_private", rec_a["note"] or "")
            cmap = astore.load_confirmations_map()
            self.assertIn(("proj_A", "sess_A", "a" * 64, "ev_1", "text", "q" * 24), cmap)
            self.assertNotIn(("proj_B", "sess_B", "a" * 64, "ev_1", "text", "q" * 24), cmap)

            # Concurrent append_jsonl_durable: 12 threads -> all 12 records preserved!
            conc_path = base / "conc.jsonl"
            barrier = threading.Barrier(12)

            def _writer(i: int) -> None:
                barrier.wait()
                append_jsonl_durable(conc_path, {"idx": i})

            threads = [threading.Thread(target=_writer, args=(i,)) for i in range(12)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)
            self.assertEqual(len(read_jsonl(conc_path)), 12)

            # P0-03: Non-bool `allow_drifted_latest="false"` MUST be rejected strictly with HTTP 400!
            api = PrcV1Api(prc_home=prc_home)
            st_dd, _ = api._handle_audit_drilldown({
                "provider": "codex",
                "logical_root_session_key": "codex:s1",
                "bundle_sha256": "a" * 64,
                "allow_drifted_latest": "false",
            })
            self.assertEqual(st_dd, 400)

            # P1-06 + P2: Pi line 121 discovered, non-standard Antigravity unique keys, max_wall_seconds=0 stops before opening!
            pi_dir = base / "pi"
            pi_dir.mkdir()
            pi_file = pi_dir / "s_late.jsonl"
            pi_lines = [json.dumps({"type": "session", "id": "pi_late", "cwd": "/tmp/demo"})] + [
                json.dumps({"type": "meta", "idx": i}) for i in range(130)
            ] + [json.dumps({"type": "message", "message": {"role": "user", "content": "hi"}})]
            pi_file.write_text("\n".join(pi_lines) + "\n", encoding="utf-8")

            agy_dir = base / "agy"
            (agy_dir / "sub1").mkdir(parents=True)
            (agy_dir / "sub2").mkdir(parents=True)
            for d in (agy_dir / "sub1", agy_dir / "sub2"):
                (d / "transcript.jsonl").write_text(
                    json.dumps({"type": "USER_INPUT", "source": "u", "step_index": 0, "content": "hello world" * 15}) + "\n",
                    encoding="utf-8",
                )
            now = datetime.now(timezone.utc)
            bundles, cov, meta = scan_all_providers(
                window_start=now - timedelta(days=7),
                window_end=now + timedelta(minutes=1),
                provider_dirs={"codex": base / "n", "claude_code": base / "n", "antigravity": agy_dir, "dsh": base / "n", "gemini_cli": base / "n", "pi": pi_dir},
                prc_home=prc_home,
            )
            pi_keys = [b.logical_root_session_key for b in bundles if b.provider == "pi"]
            agy_keys = [b.logical_root_session_key for b in bundles if b.provider == "antigravity"]
            self.assertEqual(pi_keys, ["pi:pi_late"])
            self.assertEqual(len(set(agy_keys)), 2)

            # max_wall_seconds=0 stops cleanly before reading files
            b0, _, m0 = scan_all_providers(
                window_start=now - timedelta(days=7),
                window_end=now + timedelta(minutes=1),
                provider_dirs={"codex": base / "n", "claude_code": base / "n", "antigravity": base / "n", "dsh": base / "n", "gemini_cli": base / "n", "pi": pi_dir},
                budget=AuditBudget(max_wall_seconds=0.0),
                prc_home=prc_home,
            )
            self.assertEqual(b0, [])
            self.assertEqual(m0["budget_hit_reason"], "MAX_WALL_SECONDS_REACHED")

    def test_p1_10_confirmed_audit_corrections_flow_into_dreaming(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            prc_home = base / "prc"
            repo = base / "my_repo"
            _init_git_repo(repo)
            pk = resolve_project_identity(raw_cwd=str(repo), prc_home=prc_home)["project_key"]

            def _hist_user_ev(sid: str, eid: str) -> dict[str, Any]:
                return build_event(
                    source_id=f"src_{sid}",
                    provider="codex",
                    ingest_mode="manual_import",
                    integrity="COMPLETE",
                    record_ordinal=0,
                    event_id=eid,
                    run_id=f"run_{sid}",
                    session_id=sid,
                    project_id="my_repo",
                    agent_id="root",
                    ev_type="user_input",
                    payload={"text": "不要猜测目录，立刻回滚并先核对路径"},
                    line=1,
                    byte_offset=0,
                    verbatim_fields=["text"],
                    provenance={"actor": "human", "channel": "cli_print", "trust_level": "OBSERVED_RUNTIME", "is_machine_relay": False},
                )

            q = "不要猜测目录，立刻回滚并先核对路径"
            qsha = hashlib.sha256(" ".join(q.split()).encode("utf-8")).hexdigest()[:16]
            runs = [
                {"source_id": "src_s1", "source_sha256": "1" * 64, "session_id": "s1", "run_id": "run_s1", "project_id": "my_repo", "project_key": pk, "project_source": "git_common_dir", "events": [_hist_user_ev("s1", "e1")]},
                {"source_id": "src_s2", "source_sha256": "2" * 64, "session_id": "s2", "run_id": "run_s2", "project_id": "my_repo", "project_key": pk, "project_source": "git_common_dir", "events": [_hist_user_ev("s2", "e2")]},
            ]
            # Without human confirmation, historical OBSERVED_RUNTIME stays blocked (0 proposals)
            st_unconf = EvolveLedgerStore(prc_home=base / "prc_unconf")
            r_unconf = run_dreaming_cycle(runs=runs, store=st_unconf, repo_root=repo, manual_trigger=True)
            self.assertEqual(r_unconf["proposals"], [])

            # With explicit human confirmation scoped to 5-tuple `(pk, bundle_sha, eid, "text", qsha16)`, Dreaming emits L1 PASSED proposal!
            st_conf = EvolveLedgerStore(prc_home=prc_home)
            confirmed = {(pk, "1" * 64, "e1", "text", qsha), (pk, "2" * 64, "e2", "text", qsha)}
            r_conf = run_dreaming_cycle(runs=runs, store=st_conf, repo_root=repo, manual_trigger=True, confirmed_event_keys=confirmed)
            self.assertEqual(len(r_conf["proposals"]), 1)
            self.assertEqual(r_conf["proposals"][0]["target_project_key"], pk)

            # Mismatched source_sha256 MUST NOT unlock confirmation (P0-04)!
            st_wrong_sha = EvolveLedgerStore(prc_home=base / "prc_wrong_sha")
            confirmed_wrong_sha = {(pk, "f" * 64, "e1", "text", qsha), (pk, "f" * 64, "e2", "text", qsha)}
            r_wrong = run_dreaming_cycle(runs=runs, store=st_wrong_sha, repo_root=repo, manual_trigger=True, confirmed_event_keys=confirmed_wrong_sha)
            self.assertEqual(r_wrong["proposals"], [])

    def test_round2_end_to_end_audit_confirm_to_evolve_proposal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            prc_home = base / "prc"
            repo = base / "demo_repo"
            _init_git_repo(repo)
            codex_dir = base / "codex_sessions"
            codex_dir.mkdir(parents=True)
            now = datetime.now(timezone.utc)

            # 1) P0-04: Confirming without any saved snapshot MUST return 404 (not append blindly)
            api = PrcV1Api(
                prc_home=prc_home,
                repo_root=repo,
                codex_dir=codex_dir,
                claude_dir=base / "empty_cl",
                antigravity_dir=base / "empty_agy",
                dsh_dir=base / "empty_dsh",
                gemini_dir=base / "empty_gem",
                pi_dir=base / "empty_pi",
            )
            st_404, _ = api._handle_audit_confirm({
                "project_key": "proj_missing",
                "logical_root_session_key": "codex:missing",
                "bundle_sha256": "a" * 64,
                "event_id": "e1",
                "field": "text",
                "quote_sha256": "b" * 16,
                "verdict": "CONFIRMED_HUMAN_CORRECTION",
            })
            self.assertEqual(st_404, 404)

            # 2) Write 2 real Codex sessions with repeated human correction for `repo`
            for idx in (1, 2):
                ts1 = _iso(now - timedelta(hours=idx, minutes=5))
                ts2 = _iso(now - timedelta(hours=idx, minutes=4))
                lines = [
                    json.dumps({"timestamp": ts1, "type": "session_meta", "payload": {"id": f"cx_e2e_{idx}", "cwd": str(repo)}}),
                    json.dumps({
                        "timestamp": ts2,
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "user",
                            "content": [{"type": "input_text", "text": "不是这样，不要猜测目录，立刻回滚并先核对路径"}],
                        },
                    }),
                ]
                (codex_dir / f"rollout-e2e-{idx}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

            # 3) Run real audit -> confirm both real signals (16-char quote_sha256!) -> import into Evolve -> 1 proposal!
            st_run, run_body = api._handle_audit_run({"days": 7})
            self.assertEqual(st_run, 200, run_body)
            snap = run_body["snapshot"]
            self.assertEqual(len(snap["projects"]), 1)
            card = snap["projects"][0]
            pk = card["project_key"]
            self.assertEqual(len(card["flagged_sessions"]), 2)
            for fs in card["flagged_sessions"]:
                sig = fs["signals"][0]
                self.assertEqual(len(sig["quote_sha256"]), 16)
                st_cf, cf_body = api._handle_audit_confirm({
                    "audit_id": snap["audit_id"],
                    "project_key": pk,
                    "logical_root_session_key": fs["logical_root_session_key"],
                    "bundle_sha256": fs["bundle_sha256"],
                    "event_id": sig["event_id"],
                    "field": sig["field"],
                    "quote_sha256": sig["quote_sha256"],
                    "verdict": "CONFIRMED_HUMAN_CORRECTION",
                })
                self.assertEqual(st_cf, 200, cf_body)

            st_imp, imp_body = api._handle_evolve_import_confirmed({"project_key": pk})
            self.assertEqual(st_imp, 200, imp_body)
            self.assertEqual(imp_body["imported_confirmed_sessions"], 2)
            self.assertEqual(len(imp_body["evolve"]["pending_proposals"]), 1, imp_body["evolve"])

    def test_round2_claude_registry_project_key_recurrence_and_legacy_unbound(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            prc_home = base / "prc"
            repo_a = base / "org1" / "dup"
            repo_b = base / "org2" / "dup"
            _init_git_repo(repo_a)
            _init_git_repo(repo_b)

            now = datetime.now(timezone.utc)
            reg = PrcRegistry(prc_home=prc_home)

            def _import_claude_err(repo_dir: Path, sid: str) -> dict[str, Any]:
                f = base / f"{sid}.jsonl"
                rows = [
                    {"type": "user", "uuid": f"{sid}_u1", "sessionId": sid, "cwd": str(repo_dir), "timestamp": _iso(now - timedelta(minutes=10)), "message": {"role": "user", "content": "run tests"}},
                    {"type": "assistant", "uuid": f"{sid}_a1", "sessionId": sid, "cwd": str(repo_dir), "timestamp": _iso(now - timedelta(minutes=9)), "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "tu1", "name": "Bash", "input": {"command": "pytest"}}]}},
                    {"type": "user", "uuid": f"{sid}_u2", "sessionId": sid, "cwd": str(repo_dir), "timestamp": _iso(now - timedelta(minutes=8)), "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu1", "is_error": True, "content": "No such file or directory: missing.py"}]}},
                ]
                f.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
                with mock.patch.dict(os.environ, {"PRC_HOME": str(prc_home)}):
                    parsed = import_claude_code(f, [])
                return reg.store_imported_events(**parsed)

            st_a = _import_claude_err(repo_a, "cl_a1")
            st_b = _import_claude_err(repo_b, "cl_b1")
            self.assertTrue(st_a["project_key"])
            self.assertTrue(st_b["project_key"])
            self.assertNotEqual(st_a["project_key"], st_b["project_key"])

            # Loading via API preserves both distinct project_keys and refuses to merge across same-basename repos!
            api_a = PrcV1Api(prc_home=prc_home, repo_root=repo_a)
            runs, audit_sessions = api_a._load_registered_runs_split()
            self.assertEqual({r["project_key"] for r in runs}, {st_a["project_key"], st_b["project_key"]})
            res_dream = run_dreaming_cycle(runs=runs, store=EvolveLedgerStore(prc_home=prc_home), repo_root=repo_a, manual_trigger=True)
            self.assertEqual(res_dream["proposals"], [])

            # Recurrence audit for rule bound to repo_a MUST NOT fire RECURRED from repo_b's post-apply session!
            rule_a = {
                "rule_id": "r_a",
                "target_project_key": st_a["project_key"],
                "project_id": "dup",
                "applied_at": _iso(now - timedelta(hours=1)),
                "detector": "deterministic:no_such_file",
            }
            sess_b_only = [s for s in audit_sessions if s["project_key"] == st_b["project_key"]]
            rec_rep_b = audit_rule_recurrence(rule_a, sess_b_only)
            self.assertEqual(rec_rep_b["applicable_sessions"], 0, rec_rep_b)
            self.assertNotEqual(rec_rep_b["status"], "RECURRED", rec_rep_b)
            # And passing repo_a's own session DOES fire RECURRED, proving exact project_key discrimination!
            sess_a_only = [s for s in audit_sessions if s["project_key"] == st_a["project_key"]]
            rec_rep_a = audit_rule_recurrence(rule_a, sess_a_only)
            self.assertEqual(rec_rep_a["status"], "RECURRED", rec_rep_a)

            # Unbound legacy proposal (missing target_project_key) MUST be blocked on Git repo!
            legacy_prop = {
                "proposal_hash": compute_proposal_hash(
                    "AGENTS.md",
                    ["- Check path first."],
                    [{"source_id": "s1", "event_id": "e1"}],
                ),
                "cluster_key": "k1",
                "target_file": "AGENTS.md",
                "diff_lines": ["- Check path first."],
                "detector": "deterministic:no_such_file",
                "evidence_refs": [{"source_id": "s1", "event_id": "e1"}],
            }
            with self.assertRaises(EvolveSecurityError):
                EvolveLedgerStore(prc_home=prc_home).apply_proposal(
                    proposal=legacy_prop,
                    repo_root=repo_a,
                    expected_pre_sha256=compute_target_sha256(repo_a / "AGENTS.md"),
                )

    def test_round2_toctou_p0_03_p0_05_gemini_thought_p0_06_delete_rollback_p0_07_and_version_p1_13(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            prc_home = base / "prc"

            # P0-06: Gemini `{"thought": True}` stripped in canonical import
            g_file = base / "session-thought.json"
            g_file.write_text(
                json.dumps({
                    "sessionId": "g_th_1",
                    "messages": [
                        {
                            "type": "gemini",
                            "content": [
                                {"thought": True, "text": "TOP_SECRET_GEMINI_THOUGHT"},
                                {"text": "Public safe response"},
                            ],
                        }
                    ],
                }),
                encoding="utf-8",
            )
            g_res = import_gemini_cli(g_file)
            g_dump = json.dumps(g_res["events"], ensure_ascii=False)
            self.assertNotIn("TOP_SECRET_GEMINI_THOUGHT", g_dump)
            self.assertIn("Public safe response", g_dump)
            self.assertTrue(any(ev["privacy"]["omitted_hidden_reasoning"] >= 1 for ev in g_res["events"]))

            # P0-03: Post-parse bundle_sha256 / project_key TOCTOU check in import_discovered_bundle
            entry = {
                "provider": "gemini_cli",
                "root_path": g_file,
                "child_paths": [],
                "allowed_root": base.resolve(),
                "expected_bundle_sha256": "0" * 64,
            }
            with self.assertRaises(ValueError):
                import_discovered_bundle(entry, prc_home=prc_home)

            # P0-05: A->B->A TOCTOU in triage.py detected when importer returns mismatched source_sha256
            now = datetime.now(timezone.utc)
            cx_dir = base / "cx_aba"
            cx_dir.mkdir()
            (cx_dir / "rollout-aba.jsonl").write_text(
                json.dumps({"timestamp": _iso(now), "type": "session_meta", "payload": {"id": "aba_1", "cwd": str(base)}}) + "\n"
                + json.dumps({"timestamp": _iso(now), "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hello"}]}}) + "\n",
                encoding="utf-8",
            )
            real_imp = __import__("packages.audit.triage", fromlist=["_import_bundle_in_memory"])._import_bundle_in_memory

            def _tampered_imp(bundle, prc_home=None):
                res = real_imp(bundle, prc_home=prc_home)
                res["source_sha256"] = "dead" * 16
                return res

            with mock.patch("packages.audit.triage._import_bundle_in_memory", side_effect=_tampered_imp):
                snap_aba = run_project_audit(
                    days=7,
                    provider_dirs={"codex": cx_dir, "claude_code": base / "n", "antigravity": base / "n", "dsh": base / "n", "gemini_cli": base / "n", "pi": base / "n"},
                    prc_home=prc_home,
                    dry_run=True,
                )
            self.assertEqual(snap_aba["summary"]["total_parse_failed"], 1)

            # P0-07: `_handle_delete_source` MUST NOT unlink events_path if SQLite COMMIT fails!
            reg = PrcRegistry(prc_home=prc_home)
            stored = reg.store_imported_events(**g_res)
            ev_path = Path(stored["events_path"])
            self.assertTrue(ev_path.exists())
            real_connect = sqlite3.connect
            commit_attempted = {"hit": False}

            class _FailCommitConn:
                def __init__(self, real_conn: sqlite3.Connection) -> None:
                    self._c = real_conn

                @property
                def row_factory(self) -> Any:
                    return self._c.row_factory

                @row_factory.setter
                def row_factory(self, val: Any) -> None:
                    self._c.row_factory = val

                @property
                def in_transaction(self) -> bool:
                    return self._c.in_transaction

                def execute(self, sql: str, *args: Any, **kwargs: Any) -> Any:
                    if str(sql).strip().upper() == "COMMIT":
                        commit_attempted["hit"] = True
                        raise sqlite3.OperationalError("simulated commit failure")
                    return self._c.execute(sql, *args, **kwargs)

                def close(self) -> None:
                    self._c.close()

            api = PrcV1Api(prc_home=prc_home)
            with mock.patch("apps.console.v1_api.sqlite3.connect", side_effect=lambda *a, **k: _FailCommitConn(real_connect(*a, **k))):
                st_del, _ = api._handle_delete_source({"source_id": stored["source_id"]})
            self.assertTrue(commit_attempted["hit"], "COMMIT hook MUST actually be reached!")
            self.assertEqual(st_del, 500)
            self.assertTrue(ev_path.exists(), "events_path MUST remain intact when COMMIT fails!")

            # P1-13: `python -m pytest -q --help` MUST NOT clear failed `pytest`, while `ruff` fail -> `pytest` pass -> "单测全绿" MUST NOT false-positive!
            repo_v = base / "repo_v"
            _init_git_repo(repo_v)
            pin_v = create_task_pin(repo_root=repo_v, pin_id="p_ver", goal_outcome="ver", prc_home=base / "p_ver_home")

            def _mkv(et: str, ln: int, pl: dict[str, Any]) -> dict[str, Any]:
                return {
                    "schema_version": "prc.events.v1",
                    "event_id": f"ev{ln}",
                    "record_ordinal": ln,
                    "source": {"source_id": "s", "provider": "codex", "ingest_mode": "manual_import", "integrity": "COMPLETE"},
                    "identity": {"project_id": "p", "run_id": "r", "session_id": "s", "agent_id": "root", "turn_occurrence_id": f"t{ln}:1"},
                    "timing": {"ts_utc": "2026-12-22T01:00:00Z", "ts_ms": 1_700_000_000_000 + ln * 1000, "raw_ts": ln, "ts_status": "EXACT"},
                    "type": et,
                    "provenance": None,
                    "epistemic": {"origin": "NATIVE_OBSERVED", "verification_status": "UNVERIFIED"},
                    "privacy": {"redacted": False, "truncated": False, "omitted_hidden_reasoning": 0, "encrypted_payload": False, "unavailable_reason": None},
                    "evidence": {"source_id": "s", "line": ln, "byte_offset": ln * 10, "sanitized_payload_sha256": "a" * 64, "verbatim_fields": ["text", "result_text"]},
                    "payload": pl,
                }

            evs_ver = [
                _mkv("tool_start", 1, {"tool_call_id": "t1", "tool_name": "run_command", "args": {"CommandLine": "pytest tests/"}}),
                _mkv("tool_end", 2, {"tool_call_id": "t1", "tool_name": "run_command", "is_error": True, "exit_code": 1, "result_text": "FAILED"}),
                _mkv("tool_start", 3, {"tool_call_id": "t2", "tool_name": "run_command", "args": {"CommandLine": "python -m pytest -q --help"}}),
                _mkv("tool_end", 4, {"tool_call_id": "t2", "tool_name": "run_command", "is_error": False, "exit_code": 0, "result_text": "usage: pytest"}),
                _mkv("assistant_message", 5, {"text": "单测全绿，全部通过！"}),
            ]
            f_ver = check_event_stream(evs_ver, pin_v)
            self.assertTrue(any(f["code"] == "COMMAND_BOUND_SELF_REPORT_CONFLICT" for f in f_ver), f_ver)

            evs_lint_then_test = [
                _mkv("tool_start", 1, {"tool_call_id": "t1", "tool_name": "run_command", "args": {"CommandLine": "ruff check src"}}),
                _mkv("tool_end", 2, {"tool_call_id": "t1", "tool_name": "run_command", "is_error": True, "exit_code": 1, "result_text": "E501"}),
                _mkv("tool_start", 3, {"tool_call_id": "t2", "tool_name": "run_command", "args": {"CommandLine": "pytest tests/"}}),
                _mkv("tool_end", 4, {"tool_call_id": "t2", "tool_name": "run_command", "is_error": False, "exit_code": 0, "result_text": "5 passed"}),
                _mkv("assistant_message", 5, {"text": "单测全绿"}),
            ]
            self.assertEqual([f for f in check_event_stream(evs_lint_then_test, pin_v) if f["code"] == "COMMAND_BOUND_SELF_REPORT_CONFLICT"], [])

            # P2: Truncated first line `{"schema_version":"prc.` returns [] cleanly without raising!
            f_short = base / "short_first.jsonl"
            f_short.write_text('{"schema_version":"prc.', encoding="utf-8")
            self.assertEqual(load_canonical_events(f_short), [])

    def test_round3_final_adversarial_counterexamples(self) -> None:
        from packages.importers.multi_agent import import_pi_session

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            now = datetime.now(timezone.utc)

            # 1) P1-10: double spaces, 2nd-line correction, 152-char text, AND "Dreaming BEFORE confirm" ALL emit 1 proposal!
            tricky_texts = [
                "不要猜测目录，  立刻回滚并先核对路径",
                "背景说明：当前正在排查目录。\n不要猜测目录，立刻回滚并先核对路径",
                "不要猜测目录，立刻回滚并先核对路径；" + ("请务必先核对仓库路径与目录结构再执行任何命令" * 8),
            ]
            for idx_case, utxt in enumerate(tricky_texts):
                prc_c = base / f"prc_c{idx_case}"
                repo_c = base / f"repo_c{idx_case}"
                cx_c = base / f"cx_c{idx_case}"
                _init_git_repo(repo_c)
                cx_c.mkdir()
                for s_i in (1, 2):
                    (cx_c / f"rollout-{s_i}.jsonl").write_text(
                        json.dumps({"timestamp": _iso(now - timedelta(hours=s_i, minutes=5)), "type": "session_meta", "payload": {"id": f"tricky_{idx_case}_{s_i}", "cwd": str(repo_c)}}) + "\n"
                        + json.dumps({"timestamp": _iso(now - timedelta(hours=s_i, minutes=4)), "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": utxt}]}}) + "\n",
                        encoding="utf-8",
                    )
                api_c = PrcV1Api(
                    prc_home=prc_c, repo_root=repo_c, codex_dir=cx_c,
                    claude_dir=base / "n", antigravity_dir=base / "n", dsh_dir=base / "n", gemini_dir=base / "n", pi_dir=base / "n",
                )
                st_r, rb = api_c._handle_audit_run({"days": 7})
                self.assertEqual(st_r, 200)
                snap = rb["snapshot"]
                card = snap["projects"][0]
                pk = card["project_key"]
                # On case 0, also run Dreaming BEFORE confirming (import -> dream -> confirm -> dream)!
                if idx_case == 0:
                    cands, imap = discover_recent_sessions(
                        days=7, codex_dir=cx_c, claude_dir=base / "n", antigravity_dir=base / "n",
                        dsh_dir=base / "n", gemini_dir=base / "n", pi_dir=base / "n", prc_home=prc_c,
                    )
                    for c in cands:
                        import_discovered_bundle(imap[c["candidate_id"]], prc_home=prc_c)
                    st_d0, db0 = api_c._handle_dream()
                    self.assertEqual(st_d0, 200)
                    self.assertEqual(db0["cycle"]["emitted_proposals_count"], 0)
                for fs in card["flagged_sessions"]:
                    sig = fs["signals"][0]
                    st_cf, _ = api_c._handle_audit_confirm({
                        "audit_id": snap["audit_id"],
                        "project_key": pk,
                        "logical_root_session_key": fs["logical_root_session_key"],
                        "bundle_sha256": fs["bundle_sha256"],
                        "event_id": sig["event_id"],
                        "field": sig["field"],
                        "quote_sha256": sig["quote_sha256"],
                        "verdict": "CONFIRMED_HUMAN_CORRECTION",
                    })
                    self.assertEqual(st_cf, 200)
                st_imp, imp_b = api_c._handle_evolve_import_confirmed({"project_key": pk})
                self.assertEqual(st_imp, 200, imp_b)
                self.assertEqual(len(imp_b["evolve"]["pending_proposals"]), 1, f"case={idx_case}: {imp_b}")

            # 2) P0-02: UNRESOLVED Claude subagent error MUST NOT emit proposal for repo A; legacy project_key="UNSCOPED" blocked; ignore note redacted!
            repo_a = base / "sub_a" / "same"
            repo_b = base / "sub_b" / "same"
            _init_git_repo(repo_a)
            _init_git_repo(repo_b)
            prc_sub = base / "prc_sub"
            reg_sub = PrcRegistry(prc_home=prc_sub)
            for idx_s in (1, 2):
                r_f = base / f"cc_root_{idx_s}.jsonl"
                s_f = base / f"agent-foreign_{idx_s}.jsonl"
                r_f.write_text(
                    json.dumps({"type": "user", "uuid": f"ru_{idx_s}", "sessionId": f"ra_{idx_s}", "cwd": str(repo_a), "timestamp": _iso(now - timedelta(minutes=10)), "message": {"role": "user", "content": "hello"}}) + "\n",
                    encoding="utf-8",
                )
                s_f.write_text(
                    json.dumps({"type": "user", "uuid": f"su_{idx_s}", "agentId": f"foreign_{idx_s}", "sessionId": f"rb_{idx_s}", "cwd": str(repo_b), "timestamp": _iso(now - timedelta(minutes=9)), "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "is_error": True, "content": "No such file or directory: b.py"}]}}) + "\n",
                    encoding="utf-8",
                )
                with mock.patch.dict(os.environ, {"PRC_HOME": str(prc_sub)}):
                    parsed = import_claude_code(r_f, [s_f])
                reg_sub.store_imported_events(**parsed)
            api_sub = PrcV1Api(prc_home=prc_sub, repo_root=repo_a)
            runs_sub, _ = api_sub._load_registered_runs_split()
            res_sub = run_dreaming_cycle(runs=runs_sub, store=EvolveLedgerStore(prc_home=prc_sub), repo_root=repo_a, manual_trigger=True)
            self.assertEqual(res_sub["proposals"], [], "UNRESOLVED subagent error must NOT contaminate repo A!")

            # Legacy proposal with unhashed `project_key="UNSCOPED"` STILL blocked on Git repo!
            leg_unscoped = {
                "proposal_hash": compute_proposal_hash("AGENTS.md", ["- Check path first."], [{"source_id": "s1", "event_id": "e1"}]),
                "project_key": "UNSCOPED",
                "target_file": "AGENTS.md",
                "diff_lines": ["- Check path first."],
                "evidence_refs": [{"source_id": "s1", "event_id": "e1"}],
            }
            with self.assertRaises(EvolveSecurityError):
                EvolveLedgerStore(prc_home=prc_sub).apply_proposal(
                    proposal=leg_unscoped, repo_root=repo_a, expected_pre_sha256=compute_target_sha256(repo_a / "AGENTS.md")
                )

            # `record_ignore` redacts host paths in note!
            ign_rec = EvolveLedgerStore(prc_home=prc_sub).record_ignore(
                proposal_hash="h" * 16,
                reason="one_off_noise",
                note="ignored at /" + "Users" + "/alice_secret/repo/file.py",
            )
            self.assertNotIn("/" + "Users" + "/alice_secret", ign_rec["note"] or "")

            # 3) P0-06: Gemini nested `result.parts[]` AND Pi assistant `thought: True` stripped!
            g_nested = base / "gem_nested.json"
            g_nested.write_text(
                json.dumps({
                    "sessionId": "g_nest",
                    "messages": [{
                        "type": "gemini",
                        "content": "Done",
                        "toolCalls": [{
                            "id": "tc1",
                            "name": "search",
                            "status": "ok",
                            "result": {"parts": [{"thought": True, "text": "GEMINI_NESTED_SECRET"}, {"text": "visible_part"}]},
                        }],
                    }],
                }),
                encoding="utf-8",
            )
            gn_res = import_gemini_cli(g_nested)
            self.assertNotIn("GEMINI_NESTED_SECRET", json.dumps(gn_res["events"], ensure_ascii=False))
            self.assertTrue(any(ev["privacy"]["omitted_hidden_reasoning"] >= 1 for ev in gn_res["events"]))

            pi_thought = base / "pi_thought.jsonl"
            pi_thought.write_text(
                json.dumps({"type": "session", "id": "pi_t1", "cwd": str(repo_a)}) + "\n"
                + json.dumps({"type": "message", "message": {"role": "assistant", "content": [{"type": "text", "thought": True, "text": "PI_HIDDEN_SECRET"}, {"type": "text", "text": "pi_visible"}]}}) + "\n",
                encoding="utf-8",
            )
            pi_res = import_pi_session(pi_thought)
            self.assertNotIn("PI_HIDDEN_SECRET", json.dumps(pi_res["events"], ensure_ascii=False))
            self.assertIn("pi_visible", json.dumps(pi_res["events"], ensure_ascii=False))
            self.assertTrue(any(ev["privacy"]["omitted_hidden_reasoning"] >= 1 for ev in pi_res["events"]))

            # 4) Final 4 edge cases: UNRESOLVED 3x loop & recurrence, JSON-string thought:true, Git repo named `work`, tool_name="pytest" --help
            # (a) JSON-string `thought:true` inside Gemini tool result stripped by canonical sanitizer + verbatim_fields cleared!
            g_str_th = base / "gem_str_thought.json"
            g_str_th.write_text(
                json.dumps({
                    "sessionId": "g_str_th",
                    "messages": [{
                        "type": "gemini",
                        "content": "Done",
                        "toolCalls": [{
                            "id": "tc1",
                            "name": "search",
                            "status": "ok",
                            "result": json.dumps([{"thought": True, "text": "JSON_STR_THOUGHT_SECRET"}, {"text": "public_ok"}]),
                        }],
                    }],
                }),
                encoding="utf-8",
            )
            gstr_res = import_gemini_cli(g_str_th)
            te_gstr = next(ev for ev in gstr_res["events"] if ev["type"] == "tool_end")
            self.assertNotIn("JSON_STR_THOUGHT_SECRET", te_gstr["payload"].get("result_text") or "")
            self.assertGreaterEqual(te_gstr["privacy"]["omitted_hidden_reasoning"], 1)
            self.assertEqual(te_gstr["evidence"]["verbatim_fields"], [])

            # (b) UNRESOLVED subagent with 3x identical strategy loop MUST NOT emit proposal or fire RECURRED!
            unresolved_evs = []
            for rep in range(3):
                unresolved_evs.append(build_event(
                    source_id="src_ul", provider="claude_code", ingest_mode="manual_import", integrity="COMPLETE",
                    record_ordinal=rep * 2, event_id=f"u_ts_{rep}", run_id="r_ul", session_id="s_ul",
                    project_id="same", agent_id="foreign_x", ev_type="tool_start",
                    payload={"tool_call_id": f"tc_{rep}", "tool_name": "Bash", "args": {"command": "pytest missing.py"}},
                    lineage={"parent_run_id": "r_ul", "parent_agent_id": None, "child_agent_id": "foreign_x", "dispatch_id": None, "link_basis": "UNRESOLVED", "link_strength": "UNRESOLVED"},
                    line=rep * 2 + 1, byte_offset=rep * 20, raw_ts=_iso(now),
                ))
                unresolved_evs.append(build_event(
                    source_id="src_ul", provider="claude_code", ingest_mode="manual_import", integrity="COMPLETE",
                    record_ordinal=rep * 2 + 1, event_id=f"u_te_{rep}", run_id="r_ul", session_id="s_ul",
                    project_id="same", agent_id="foreign_x", ev_type="tool_end",
                    payload={"tool_call_id": f"tc_{rep}", "tool_name": "Bash", "is_error": True, "exit_code": 1, "result_text": "AssertionError: boom"},
                    lineage={"parent_run_id": "r_ul", "parent_agent_id": None, "child_agent_id": "foreign_x", "dispatch_id": None, "link_basis": "UNRESOLVED", "link_strength": "UNRESOLVED"},
                    line=rep * 2 + 2, byte_offset=rep * 20 + 10, raw_ts=_iso(now),
                ))
            sigs_ul = extract_friction_signals_from_run(
                source_id="src_ul", session_id="s_ul", run_id="r_ul", project_id="same",
                project_key="proj_a", project_source="git_common_dir", events=unresolved_evs,
            )
            self.assertEqual(sigs_ul, [])
            rec_ul = audit_rule_recurrence(
                {"rule_id": "r_loop", "target_project_key": "proj_a", "applied_at": _iso(now - timedelta(hours=1)), "detector": "deterministic:repeated_strategy_loop"},
                [{"session_id": "s_ul", "project_key": "proj_a", "ts": _iso(now), "integrity": "COMPLETE", "events": unresolved_evs}],
            )
            self.assertNotEqual(rec_ul["status"], "RECURRED")

            # (c) Real Git repo named `work` STILL blocks unbound legacy proposal!
            repo_work = base / "work"
            _init_git_repo(repo_work)
            with self.assertRaises(EvolveSecurityError):
                EvolveLedgerStore(prc_home=base / "prc_work").apply_proposal(
                    proposal=leg_unscoped, repo_root=repo_work, expected_pre_sha256=compute_target_sha256(repo_work / "AGENTS.md"),
                )

            # (d) `tool_name="pytest"` with `--help` MUST NOT clear failed `pytest`!
            pin_w = create_task_pin(repo_root=repo_a, pin_id="p_w", goal_outcome="verify pytest help", prc_home=base / "p_w_home")
            evs_py_help = [
                build_event(source_id="s", provider="codex", ingest_mode="manual_import", integrity="COMPLETE", record_ordinal=0, event_id="h1", run_id="r", session_id="s", project_id="p", agent_id="root", ev_type="tool_start", payload={"tool_call_id": "t1", "tool_name": "pytest", "args": {"command": "pytest tests/"}}, line=1, byte_offset=0),
                build_event(source_id="s", provider="codex", ingest_mode="manual_import", integrity="COMPLETE", record_ordinal=1, event_id="h2", run_id="r", session_id="s", project_id="p", agent_id="root", ev_type="tool_end", payload={"tool_call_id": "t1", "tool_name": "pytest", "is_error": True, "exit_code": 1, "result_text": "FAILED"}, line=2, byte_offset=10),
                build_event(source_id="s", provider="codex", ingest_mode="manual_import", integrity="COMPLETE", record_ordinal=2, event_id="h3", run_id="r", session_id="s", project_id="p", agent_id="root", ev_type="tool_start", payload={"tool_call_id": "t2", "tool_name": "pytest", "args": {"command": "pytest --help"}}, line=3, byte_offset=20),
                build_event(source_id="s", provider="codex", ingest_mode="manual_import", integrity="COMPLETE", record_ordinal=3, event_id="h4", run_id="r", session_id="s", project_id="p", agent_id="root", ev_type="tool_end", payload={"tool_call_id": "t2", "tool_name": "pytest", "is_error": False, "exit_code": 0, "result_text": "usage:"}, line=4, byte_offset=30),
                build_event(source_id="s", provider="codex", ingest_mode="manual_import", integrity="COMPLETE", record_ordinal=4, event_id="h5", run_id="r", session_id="s", project_id="p", agent_id="root", ev_type="assistant_message", payload={"text": "单测全绿"}, line=5, byte_offset=40),
            ]
            f_py_help = check_event_stream(evs_py_help, pin_w)
            self.assertTrue(any(f["code"] == "COMMAND_BOUND_SELF_REPORT_CONFLICT" for f in f_py_help), f_py_help)


if __name__ == "__main__":
    unittest.main()
