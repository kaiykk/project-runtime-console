"""Direction 2 Phase 1 Counterexample & Regression Tests (P0-01, P0-02, P0-03, P1-06, P1-07, P1-08).

Every test encodes a concrete counterexample reproduced during the independent gpt-6.3-astra (xhigh) review.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apps.console.v1_api import PrcV1Api  # noqa: E402
from packages.importers.canonical import (  # noqa: E402
    _find_privacy_leaks,
    build_event,
    validate_event_sequence,
)
from packages.importers.codex import import_codex  # noqa: E402
from packages.importers.multi_agent import (  # noqa: E402
    import_antigravity,
    import_dsh,
    import_gemini_cli,
    import_pi_session,
)
from packages.importers.project_identity import (  # noqa: E402
    UNSCOPED_PROJECT_KEY,
    disambiguate_project_labels,
    resolve_project_identity,
)
from packages.projection import project_agents, project_run_bundle, project_work  # noqa: E402
from packages.projection.work import _detect_all_l1_strategy_loops  # noqa: E402


def _ev(ordinal: int, ev_type: str, payload: dict, **kw) -> dict:
    return build_event(
        source_id=kw.pop("source_id", "test:p1"),
        provider=kw.pop("provider", "codex"),
        ingest_mode="manual_import",
        integrity="COMPLETE",
        record_ordinal=ordinal,
        event_id=f"test:p1:{ordinal}",
        run_id="r_p1",
        session_id="s_p1",
        ev_type=ev_type,
        payload=payload,
        line=ordinal + 1,
        verbatim_fields=kw.pop("verbatim_fields", ["text", "result_text", "dispatch_prompt"]),
        **kw,
    )


class Direction2Phase1FoundationTests(unittest.TestCase):
    def test_p0_01_multi_agent_integrity_exact_complete_corrupt_tail_and_partial(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            # 1) Antigravity: COMPLETE / CORRUPT_TAIL_SKIPPED / PARTIAL
            agy_ok = base / "agy_ok.jsonl"
            agy_ok.write_text(
                json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "Check tests", "created_at": "2026-12-20T10:00:00Z"}) + "\n"
                + json.dumps({"type": "PLANNER_RESPONSE", "source": "MODEL", "content": "Done", "created_at": "2026-12-20T10:01:00Z"}) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(import_antigravity(agy_ok)["integrity"], "COMPLETE")

            agy_tail = base / "agy_tail.jsonl"
            agy_tail.write_text(agy_ok.read_text(encoding="utf-8") + "{truncated_tail\n", encoding="utf-8")
            self.assertEqual(import_antigravity(agy_tail)["integrity"], "CORRUPT_TAIL_SKIPPED")

            agy_mid = base / "agy_mid.jsonl"
            agy_mid.write_text("{corrupt_mid\n" + agy_ok.read_text(encoding="utf-8"), encoding="utf-8")
            self.assertEqual(import_antigravity(agy_mid)["integrity"], "PARTIAL")

            # 2) DSH: COMPLETE / CORRUPT_TAIL_SKIPPED / PARTIAL
            dsh_ok = base / "dsh_ok.jsonl"
            dsh_ok.write_text(
                json.dumps({"type": "session", "id": "dsh1", "version": 4, "time": "2026-12-20T10:00:00Z"}) + "\n"
                + json.dumps({"type": "user/message", "time": "2026-12-20T10:00:05Z", "data": {"source": {"kind": "user"}, "content": "Run unit tests"}}) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(import_dsh(dsh_ok)["integrity"], "COMPLETE")

            dsh_tail = base / "dsh_tail.jsonl"
            dsh_tail.write_text(dsh_ok.read_text(encoding="utf-8") + "{corrupt\n", encoding="utf-8")
            self.assertEqual(import_dsh(dsh_tail)["integrity"], "CORRUPT_TAIL_SKIPPED")

            dsh_mid = base / "dsh_mid.jsonl"
            dsh_mid.write_text("{bad_first\n" + dsh_ok.read_text(encoding="utf-8"), encoding="utf-8")
            self.assertEqual(import_dsh(dsh_mid)["integrity"], "PARTIAL")

            # 3) Pi historical: COMPLETE / CORRUPT_TAIL_SKIPPED / PARTIAL
            pi_ok = base / "pi_ok.jsonl"
            pi_ok.write_text(
                json.dumps({"type": "session", "id": "pi1", "timestamp": "2026-12-20T10:00:00Z"}) + "\n"
                + json.dumps({"type": "message", "timestamp": "2026-12-20T10:00:05Z", "message": {"role": "user", "content": "Hello"}}) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(import_pi_session(pi_ok)["integrity"], "COMPLETE")

            pi_tail = base / "pi_tail.jsonl"
            pi_tail.write_text(pi_ok.read_text(encoding="utf-8") + "{tail\n", encoding="utf-8")
            self.assertEqual(import_pi_session(pi_tail)["integrity"], "CORRUPT_TAIL_SKIPPED")

            pi_mid = base / "pi_mid.jsonl"
            pi_mid.write_text("{mid_bad\n" + pi_ok.read_text(encoding="utf-8"), encoding="utf-8")
            self.assertEqual(import_pi_session(pi_mid)["integrity"], "PARTIAL")

    def test_p0_02_nested_thoughts_and_body_home_paths_stripped_and_validated(self) -> None:
        mac_home = "/" + "Users" + "/demo_tester/workspace/secret_proj/app.py"
        win_home = "C:\\" + "Users" + "\\demo_tester\\repo\\main.py"
        with tempfile.TemporaryDirectory() as td:
            gem = Path(td) / "chats" / "session-1.json"
            gem.parent.mkdir(parents=True)
            gem.write_text(json.dumps({
                "sessionId": "g1",
                "startTime": "2026-12-20T10:00:00Z",
                "messages": [
                    {"type": "user", "timestamp": "2026-12-20T10:00:01Z", "content": f"Check {mac_home}"},
                    {
                        "type": "gemini",
                        "timestamp": "2026-12-20T10:00:05Z",
                        "content": "Checked file.",
                        "toolCalls": [
                            {
                                "id": "tc1",
                                "name": "read_file",
                                "args": {"path": mac_home, "nested": {"thoughts": "SECRET_NESTED_THOUGHT_99"}},
                                "status": "ok",
                                "result": {"output": f"Path was {win_home}", "thoughts": "SECRET_RESULT_THOUGHT_88"},
                            },
                            {
                                # P1-06 counterexample: missing result + no terminal status -> MUST be is_error=None / UNVERIFIED!
                                "id": "tc2",
                                "name": "run_cmd",
                                "args": {"cmd": "pytest"},
                            },
                        ],
                    },
                ],
            }), encoding="utf-8")
            res = import_gemini_cli(gem)
            blob = json.dumps(res["events"], ensure_ascii=False)
            self.assertNotIn("SECRET_NESTED_THOUGHT_99", blob)
            self.assertNotIn("SECRET_RESULT_THOUGHT_88", blob)
            self.assertNotIn("demo_tester", blob)
            self.assertEqual(validate_event_sequence(res["events"], require_jsonschema=True), [])

            tc2_end = [e for e in res["events"] if e["type"] == "tool_end" and e["payload"].get("tool_call_id") == "tc2"][0]
            self.assertIsNone(tc2_end["payload"]["is_error"])
            self.assertEqual(tc2_end["epistemic"]["verification_status"], "UNVERIFIED")

        # Raw unredacted user home path or nested thoughts MUST be caught by _find_privacy_leaks!
        self.assertTrue(_find_privacy_leaks({"text": f"See {mac_home}"}))
        self.assertTrue(_find_privacy_leaks({"args": {"thoughts": "HIDDEN_COT"}}))

    def test_p0_03_worktree_unification_same_basename_disambiguation_and_override_parity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            prc_home = base / "prc_home"
            # Two distinct repos sharing basename "alpha"
            r1 = base / "org_a" / "alpha"
            r2 = base / "org_b" / "alpha"
            (r1 / ".git" / "worktrees" / "wt1").mkdir(parents=True)
            (r2 / ".git").mkdir(parents=True)
            # Linked worktree pointing back to r1/.git
            wt1 = base / "worktrees" / "alpha-wt1"
            wt1.mkdir(parents=True)
            gitdir_wt1 = r1 / ".git" / "worktrees" / "wt1"
            (gitdir_wt1 / "commondir").write_text("../..\n", encoding="utf-8")
            (wt1 / ".git").write_text(f"gitdir: {gitdir_wt1}\n", encoding="utf-8")

            id_main = resolve_project_identity(raw_cwd=str(r1), prc_home=prc_home)
            id_wt = resolve_project_identity(raw_cwd=str(wt1), prc_home=prc_home)
            id_other = resolve_project_identity(raw_cwd=str(r2), prc_home=prc_home)
            id_none = resolve_project_identity(raw_cwd=None, prc_home=prc_home)

            # Main repo & its Git worktree unify onto the EXACT same project_key!
            self.assertEqual(id_main["project_source"], "git_common_dir")
            self.assertEqual(id_wt["project_source"], "git_common_dir")
            self.assertEqual(id_main["project_key"], id_wt["project_key"])
            self.assertEqual(id_main["project_label"], "alpha")
            self.assertEqual(id_wt["project_label"], "alpha")

            # Same-basename different repo gets a DISTINCT project_key & disambiguated label!
            self.assertNotEqual(id_main["project_key"], id_other["project_key"])
            labels = disambiguate_project_labels([id_main, id_other])
            self.assertNotEqual(labels[id_main["project_key"]], labels[id_other["project_key"]])
            self.assertTrue(labels[id_main["project_key"]].startswith("alpha ("))

            # Unscoped stays strictly UNSCOPED; macOS Library / hex scratch / Chinese punctuation noise rejected!
            self.assertEqual(id_none["project_key"], UNSCOPED_PROJECT_KEY)
            self.assertIsNone(id_none["project_label"])
            mac_lib = "/" + "Users" + "/demo/Library/Application Support/orca/foo"
            self.assertEqual(resolve_project_identity(raw_cwd=mac_lib, prc_home=prc_home)["project_key"], UNSCOPED_PROJECT_KEY)
            hex_dir = "/" + "Users" + "/demo/workspace/3ff933e"
            self.assertEqual(resolve_project_identity(raw_cwd=hex_dir, prc_home=prc_home)["project_key"], UNSCOPED_PROJECT_KEY)
            codex_wt = "/" + "Users" + "/demo/.codex/worktrees/3ff933e/sample-repo-alpha"
            wt_res = resolve_project_identity(raw_cwd=codex_wt, prc_home=prc_home)
            self.assertEqual(wt_res["project_label"], "sample-repo-alpha")

            # Antigravity without workspace path is honestly UNSCOPED (never hardcoded "antigravity"!)
            agy = base / "agy_unscoped.jsonl"
            agy.write_text(
                json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "General Q&A", "created_at": "2026-12-20T10:00:00Z"}) + "\n",
                encoding="utf-8",
            )
            agy_res = import_antigravity(agy)
            self.assertEqual(agy_res["project_key"], UNSCOPED_PROJECT_KEY)
            self.assertIsNone(agy_res["project_id"])

            # Manual upload project_id override synchronizes Registry, Canonical Events, and Projection!
            api = PrcV1Api(prc_home=prc_home, csrf_nonce="tok123")
            codex_content = (
                json.dumps({"type": "session_meta", "timestamp": "2026-12-20T10:00:00Z", "payload": {"id": "s_ov_1", "cwd": "/tmp/nonexistent"}}) + "\n"
                + json.dumps({"type": "response_item", "timestamp": "2026-12-20T10:00:05Z", "payload": {"type": "message", "role": "user", "content": "Hello"}}) + "\n"
            )
            st, body = api.handle_post(
                "/api/v1/import",
                headers={"Host": "127.0.0.1:4173", "Origin": "http://127.0.0.1:4173", "X-PRC-CSRF": "tok123"},
                body_bytes=json.dumps({
                    "provider": "codex",
                    "filename": "rollout.jsonl",
                    "content": codex_content,
                    "project_id": "custom_proj_name",
                }).encode("utf-8"),
            )
            self.assertEqual(st, 200, body)
            sid = body["source"]["source_id"]
            self.assertEqual(body["source"]["project_id"], "custom_proj_name")
            st_p, proj = api.handle_get(f"/api/v1/runs/{sid}/projection", host_header="127.0.0.1:4173")
            self.assertEqual(st_p, 200)
            self.assertEqual(proj["project_id"], "custom_proj_name")
            self.assertEqual(proj["project_label"], "custom_proj_name")

    def test_p1_06_detector_precision_negations_exit_code_auth_args_and_multi_loop(self) -> None:
        # 1) "not verified" / "未验证" MUST NOT trigger SELF_REPORT_CONTRADICTS_EXIT, and missing exit_code MUST stay None!
        evs_neg = [
            _ev(0, "user_input", {"text": "Run check"}),
            _ev(1, "tool_end", {"tool_call_id": "c1", "tool_name": "bash", "is_error": True, "result_text": "failed"}),
            _ev(2, "assistant_message", {"text": "Tests failed and are not verified yet; 尚未修复。"}),
            _ev(3, "agent_settled", {"aborted": False}),
        ]
        ag_neg = project_agents(evs_neg)
        sa = ag_neg["single_agent_inspector"]
        self.assertEqual(sa["deviation"], "NONE")
        self.assertIsNone(sa["stage_02_observed_actions"]["last_cmd_exit"])
        self.assertFalse(sa["stage_02_observed_actions"]["exit_code_observed"])

        # 2) Ordinary tool_start.args.sandbox_mode="read_only" MUST NOT fabricate UNAUTHORIZED_WRITE!
        evs_tool_arg = [
            _ev(0, "user_input", {"text": "Update config"}),
            _ev(1, "tool_start", {"tool_call_id": "c1", "tool_name": "run", "args": {"sandbox_mode": "read_only"}}),
            _ev(2, "file_change", {"file_path": "cfg.json", "file_op": "edit", "file_evidence_level": "TOOL_REPORTED_OK"}),
            _ev(3, "agent_settled", {"aborted": False}),
        ]
        ag_arg = project_agents(evs_tool_arg)
        self.assertEqual(ag_arg["single_agent_inspector"]["stage_01_request_and_constraints"]["authorization_boundary"], "unknown")
        self.assertEqual(ag_arg["single_agent_inspector"]["deviation"], "NONE")

        # 3) Strategy loops: cross-path vs same-target annotation AND collecting ALL distinct loops!
        evs_multi = [
            _ev(0, "user_input", {"text": "Debug"}),
            _ev(1, "tool_start", {"tool_call_id": "a1", "tool_name": "read", "args": {"path": "/a.py"}}),
            _ev(2, "tool_end", {"tool_call_id": "a1", "tool_name": "read", "is_error": True, "result_text": "No such file /a.py"}),
            _ev(3, "tool_start", {"tool_call_id": "a2", "tool_name": "read", "args": {"path": "/b.py"}}),
            _ev(4, "tool_end", {"tool_call_id": "a2", "tool_name": "read", "is_error": True, "result_text": "No such file /b.py"}),
            _ev(5, "tool_start", {"tool_call_id": "a3", "tool_name": "read", "args": {"path": "/c.py"}}),
            _ev(6, "tool_end", {"tool_call_id": "a3", "tool_name": "read", "is_error": True, "result_text": "No such file /c.py"}),
            _ev(7, "tool_end", {"tool_call_id": "ok1", "tool_name": "read", "is_error": False, "result_text": "ok"}),
            _ev(8, "tool_start", {"tool_call_id": "b1", "tool_name": "bash", "args": {"cmd": "pytest tests/x.py"}}),
            _ev(9, "tool_end", {"tool_call_id": "b1", "tool_name": "bash", "is_error": True, "result_text": "AssertionError: boom"}),
            _ev(10, "tool_start", {"tool_call_id": "b2", "tool_name": "bash", "args": {"cmd": "pytest tests/x.py"}}),
            _ev(11, "tool_end", {"tool_call_id": "b2", "tool_name": "bash", "is_error": True, "result_text": "AssertionError: boom"}),
            _ev(12, "tool_start", {"tool_call_id": "b3", "tool_name": "bash", "args": {"cmd": "pytest tests/x.py"}}),
            _ev(13, "tool_end", {"tool_call_id": "b3", "tool_name": "bash", "is_error": True, "result_text": "AssertionError: boom"}),
        ]
        loops = _detect_all_l1_strategy_loops(evs_multi)
        self.assertEqual(len(loops), 2)
        self.assertFalse(loops[0]["same_target_confirmed"])
        self.assertTrue(loops[1]["same_target_confirmed"])

    def test_p1_07_codex_child_dedup_no_conflict_upgrade_and_grandchild_lineage(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            # 1) Child with agent_path=/root/mcp_check + thread_id=child_t1 -> MUST produce ONE card (no duplicate!)
            root_f = base / "root.jsonl"
            child_f = base / "child.jsonl"
            grand_f = base / "grandchild.jsonl"
            root_f.write_text(
                json.dumps({"type": "session_meta", "timestamp": "2026-12-20T10:00:00Z", "payload": {"id": "root_t0", "cwd": str(base)}}) + "\n"
                + json.dumps({
                    "type": "event_msg",
                    "timestamp": "2026-12-20T10:00:02Z",
                    "payload": {
                        "type": "CollabAgentToolCall",
                        "id": "call_sp1",
                        "tool": "spawn_agent",
                        "sender_thread_id": "root_t0",
                        "prompt": "Check MCP installation",
                        "receiver_agents": [{"thread_id": "child_t1"}],
                    },
                }) + "\n",
                encoding="utf-8",
            )
            child_f.write_text(
                json.dumps({
                    "type": "session_meta",
                    "timestamp": "2026-12-20T10:00:03Z",
                    "payload": {
                        "id": "child_t1",
                        "cwd": str(base),
                        "source": {"subagent": {"thread_spawn": {"parent_thread_id": "root_t0", "agent_path": "/root/mcp_check", "spawn_call_id": "call_sp1"}}},
                    },
                }) + "\n"
                + json.dumps({"type": "response_item", "timestamp": "2026-12-20T10:00:04Z", "payload": {"type": "message", "role": "assistant", "content": "Checking MCP"}}) + "\n",
                encoding="utf-8",
            )
            grand_f.write_text(
                json.dumps({
                    "type": "session_meta",
                    "timestamp": "2026-12-20T10:00:05Z",
                    "payload": {
                        "id": "grand_t2",
                        "cwd": str(base),
                        "source": {"subagent": {"thread_spawn": {"parent_thread_id": "child_t1", "agent_path": "/root/mcp_check/sub"}}},
                    },
                }) + "\n"
                + json.dumps({"type": "response_item", "timestamp": "2026-12-20T10:00:06Z", "payload": {"type": "message", "role": "assistant", "content": "Grandchild ok"}}) + "\n",
                encoding="utf-8",
            )
            bundle = import_codex(root_f, [child_f, grand_f])
            proj = project_run_bundle(bundle["events"])
            agents = proj["agents"]["agents"]
            # Exactly 2 children (/root/mcp_check and /root/mcp_check/sub), NOT 3 with a duplicate `child_t1`!
            aids = [a["agent_id"] for a in agents]
            self.assertEqual(len(aids), 2, aids)
            self.assertIn("/root/mcp_check", aids)
            self.assertIn("/root/mcp_check/sub", aids)
            by_aid = {a["agent_id"]: a for a in agents}
            self.assertEqual(by_aid["/root/mcp_check"]["link_strength"], "CONFIRMED")
            self.assertEqual(by_aid["/root/mcp_check/sub"]["link_strength"], "CONFIRMED")

            # 2) Child with SELF_PARENT_THREAD_LOOP MUST NOT be upgraded back to CONFIRMED by parent dispatch!
            bad_child = base / "bad_child.jsonl"
            bad_child.write_text(
                json.dumps({
                    "type": "session_meta",
                    "timestamp": "2026-12-20T10:00:03Z",
                    "payload": {
                        "id": "child_t1",
                        "cwd": str(base),
                        "source": {"subagent": {"thread_spawn": {"parent_thread_id": "child_t1", "agent_path": "/root/loop_child", "spawn_call_id": "call_sp1"}}},
                    },
                }) + "\n"
                + json.dumps({"type": "response_item", "timestamp": "2026-12-20T10:00:04Z", "payload": {"type": "message", "role": "assistant", "content": "Ran loop"}}) + "\n",
                encoding="utf-8",
            )
            bad_bundle = import_codex(root_f, [bad_child])
            bad_proj = project_agents(bad_bundle["events"])
            lc = [a for a in bad_proj["agents"] if a["agent_id"] == "/root/loop_child"][0]
            self.assertTrue(lc["has_native_conflict"])
            self.assertEqual(lc["link_strength"], "UNRESOLVED")
            self.assertFalse(lc["child_link_confirmed"])


if __name__ == "__main__":
    unittest.main()
