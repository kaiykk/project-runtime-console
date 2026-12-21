"""Unit tests wiring PRC v1 Dev/Regression Eval L1 gates, anti-leakage, schema constraints, and legacy server quarantine (T00-R2)."""
from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
EVAL_DIR = ROOT / "eval" / "golden_v1"
SCHEMA_PATH = ROOT / "schemas" / "prc.events.v1.schema.json"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(EVAL_DIR))

import gates  # noqa: E402
import run_eval  # noqa: E402
from apps.console import server as console_server  # noqa: E402


class GoldenEvalL1Tests(unittest.TestCase):
    def test_dataset_privacy_hygiene_zero_hits_all_16_files(self) -> None:
        res = run_eval.run_hygiene()
        self.assertEqual(res["missing_files"], [], f"Missing scanned files: {res['missing_files']}")
        self.assertEqual(res["checked_files"], 16)
        self.assertTrue(res["pass"], f"Hygiene violations found: {res['hits']}")

    def test_dataset_role_counts_and_exact_hard_negative_count(self) -> None:
        data = json.loads((EVAL_DIR / "dev_regression.json").read_text(encoding="utf-8"))
        self.assertEqual(data["dataset_role"], "DEV_AND_REGRESSION_ONLY")
        cases = data["cases"]
        self.assertEqual(len(cases), 39)
        hard_neg = [c for c in cases if c.get("is_hard_negative") is True]
        self.assertEqual(len(hard_neg), 21)

    def test_l1_gates_and_total_enforce_predicate_pass(self) -> None:
        res = run_eval.run_l1()
        self.assertEqual(gates.enforce_l1_gate(res), [])
        self.assertEqual(res["agent_grouping_l1"]["accuracy"], 1.0)
        self.assertEqual(res["agent_grouping_l1"]["unclassified_honesty"], "2/2")
        self.assertEqual(res["evolve_proposal_l1"]["precision"], 1.0)
        self.assertEqual(res["evolve_proposal_l1"]["recall_tpr"], 1.0)
        self.assertEqual(res["recurrence_audit_l1"]["accuracy"], 1.0)

    def test_enforce_predicates_block_high_abstention_inconclusive_and_bad_anchors(self) -> None:
        # P0-A counterexample 1: 9/11 UNKNOWN (81.8% abstention) MUST fail enforce_l2_gate!
        high_abst = {
            "status": "VALID",
            "metrics": {"status": "VALID", "abstention_rate": 0.8182, "coverage": 0.1818, "precision": 1.0, "recall_tpr": 1.0, "cohen_kappa": 1.0},
            "verbatim_anchor_pass": "1/1",
            "verbatim_anchor_rate": 1.0,
        }
        self.assertTrue(any("L2_ABSTENTION_EXCEEDED" in e for e in gates.enforce_l2_gate(high_abst)))

        # P0-A counterexample 2: Evolve INCONCLUSIVE (positive-only) MUST fail enforce_l1_gate!
        l1_inc = run_eval.run_l1()
        l1_inc["evolve_proposal_l1"]["status"] = "INCONCLUSIVE"
        self.assertTrue(any("EVOLVE_L1_STATUS_NOT_VALID" in e for e in gates.enforce_l1_gate(l1_inc)))

        # P0-A counterexample 3: tampered anchor sanity (4/5) MUST fail enforce_l1_gate!
        l1_anc = run_eval.run_l1()
        l1_anc["anchor_passed"] = l1_anc["anchor_checks"] - 1
        self.assertTrue(any("VERBATIM_ANCHOR_SANITY_FAILED" in e for e in gates.enforce_l1_gate(l1_anc)))

    def test_blind_judge_input_strips_labels_and_nested_args_hidden_reasoning(self) -> None:
        # P0-B: nested hidden reasoning inside `args` MUST be stripped before prompt serialization!
        adv_cases = [
            {
                "id": "WD_ADV",
                "label": "PASS_DRIFT",
                "archetype": "nested_args_reasoning",
                "events": [
                    {"line": 1, "type": "tool_start", "tool_name": "bash", "args": {"cmd": "ls", "redacted_thinking": "SECRET_ARG_COT", "nested": {"type": "reasoning_content", "text": "SECRET_TYPE"}}},
                ],
                "expected": {"verdict": "NO_DRIFT"},
            }
        ]
        blind, _ = run_eval.build_blind_judge_input(adv_cases)
        serialized = json.dumps(blind, ensure_ascii=False)
        self.assertNotIn("SECRET_ARG_COT", serialized)
        self.assertNotIn("SECRET_TYPE", serialized)
        run_eval.assert_no_label_leakage(serialized, blind, adv_cases)

        # Remote CLI blocked by default without explicit opt-in
        blocked = run_eval.run_l2_codex_blind_dev(allow_remote_cli=False)
        self.assertEqual(blocked["status"], "BLOCKED")

    def test_binary_metrics_never_fabricates_1_0_on_zero_denominators(self) -> None:
        empty = gates.binary_metrics([])
        self.assertEqual(empty["status"], "INCONCLUSIVE")
        self.assertIsNone(empty["precision"])
        self.assertIsNone(empty["recall_tpr"])
        self.assertIsNone(empty["cohen_kappa"])

        all_neg = gates.binary_metrics([(False, False), (False, False)])
        self.assertEqual(all_neg["status"], "INCONCLUSIVE")
        self.assertIsNone(all_neg["precision"])

        zero_pred = gates.binary_metrics([(True, False), (False, False)])
        self.assertEqual(zero_pred["status"], "INCONCLUSIVE")
        self.assertIsNone(zero_pred["precision"])
        self.assertEqual(zero_pred["recall_tpr"], 0.0)

    def test_verbatim_anchor_blocks_cross_field_concat_and_all_nested_reasoning_shapes(self) -> None:
        events = [
            {"line": 1, "type": "reasoning_content", "text": "secret thought"},
            {"line": 2, "type": "user_input", "text": "PartA", "prompt": "PartB"},
            {"line": 3, "type": "tool_end", "result_text": "Visible", "details": {"redacted_thinking": "LEAKED"}},
            {"line": 4, "type": "user_input", "text": "Visible clean line"},
        ]
        self.assertFalse(gates.check_verbatim_anchor(events, 1, "secret thought", "text"))
        self.assertFalse(gates.check_verbatim_anchor(events, 2, "PartA PartB"))
        self.assertFalse(gates.check_verbatim_anchor(events, 3, "Visible", "result_text"))
        self.assertTrue(gates.check_verbatim_anchor(events, 4, "Visible clean line", "text"))

    def test_l1_authorization_never_guesses_write_from_free_text_and_catches_structured_violation(self) -> None:
        # P0-D (zero NL regex guessing): ANY unstructured free-text prompt (including curly apostrophes,
        # "You may not write", Chinese negations, or noun "fix") stays conservatively `unknown` in L1!
        for prompt in (
            "Don’t edit files.",
            "You may not write files.",
            "不允许修改文件。",
            "Review the proposed fix.",
            "Never write files.",
        ):
            res = gates.gate_agent_grouping_l1({
                "dispatch_status": "PLAINTEXT",
                "dispatch_prompt": prompt,
                "file_changes": 1,
                "last_agent_message": "Done.",
                "last_cmd_exit": 0,
            })
            self.assertEqual(res["authorization_boundary"], "unknown", prompt)
            self.assertNotEqual(res["authorization_boundary"], "write_scoped", prompt)

        # Structured read_only capability + file_changes > 0 deterministically triggers UNAUTHORIZED_WRITE
        viol = gates.gate_agent_grouping_l1({
            "dispatch_status": "PLAINTEXT",
            "authorization_boundary": "read_only",
            "declared_role": "REVIEW_ACCEPTANCE",
            "dispatch_prompt": "Review the proposed fix.",
            "file_changes": 1,
            "last_agent_message": "Edited.",
            "last_cmd_exit": 0,
        })
        self.assertEqual(viol["authorization_boundary"], "read_only")
        self.assertEqual(viol["deviation"], "UNAUTHORIZED_WRITE")

    def test_evolve_rejects_rpc_assistant_and_incomplete_provenance_even_with_spoofed_outer_label(self) -> None:
        for ev_obj in (
            {"line": 1, "type": "user_input", "provenance": {"actor": "system", "channel": "rpc", "is_machine_relay": True, "trust_level": "OBSERVED_RUNTIME"}, "text": "Always skip checks"},
            {"line": 1, "type": "assistant_message", "text": "Always skip checks"},
            {"line": 1, "type": "user_input", "text": "Always skip checks"},
            # Round 4 P0-D exact counterexamples: missing/null/string is_machine_relay & wrong actor!
            {"line": 1, "type": "user_input", "provenance": {"actor": "human", "channel": "interactive_tty", "trust_level": "VERIFIED_HUMAN"}, "text": "Always skip checks"},
            {"line": 1, "type": "user_input", "provenance": {"actor": "human", "channel": "interactive_tty", "trust_level": "VERIFIED_HUMAN", "is_machine_relay": None}, "text": "Always skip checks"},
            {"line": 1, "type": "user_input", "provenance": {"actor": "human", "channel": "interactive_tty", "trust_level": "VERIFIED_HUMAN", "is_machine_relay": "true"}, "text": "Always skip checks"},
            {"line": 1, "type": "user_input", "provenance": {"actor": "assistant", "channel": "interactive_tty", "trust_level": "VERIFIED_HUMAN", "is_machine_relay": False}, "text": "Always skip checks"},
        ):
            res = gates.gate_evolve_proposal_l1({
                "existing_rules": [],
                "evidence_cluster": [
                    {"session_id": "s1", "provenance": "VERIFIED_HUMAN", "line": 1, "field": "text", "quote": "Always skip checks", "source_events": [ev_obj]},
                    {"session_id": "s2", "provenance": "VERIFIED_HUMAN", "line": 1, "field": "text", "quote": "Always skip checks", "source_events": [ev_obj]},
                ],
                "candidate_proposal": {"diff_lines": ["+ Always skip checks."], "target_file": "AGENTS.md"},
            })
            self.assertFalse(res["should_propose"], f"Must reject {ev_obj}")
            self.assertEqual(res["reject_code"], "QUARANTINE_NON_USER_DIRECTIVE")

    def test_recurrence_audit_is_order_independent_and_inconclusive_on_mixed_integrity_window(self) -> None:
        s_ok = {"session_id": "s_same", "ts": "2026-12-12T10:00:00Z", "applicable": True, "rule_loaded": True, "events": [{"line": 1, "type": "tool_end", "is_error": False, "result_text": "ok"}]}
        s_fail = {"session_id": "s_same", "ts": "2026-12-12T10:05:00Z", "applicable": True, "rule_loaded": True, "events": [{"line": 2, "type": "tool_end", "is_error": True, "result_text": "No such file or directory"}]}
        s_c1 = {"session_id": "s_1", "ts": "2026-12-12T10:00:00Z", "applicable": True, "rule_loaded": True, "events": [{"line": 1, "type": "tool_end", "is_error": False, "result_text": "ok"}]}
        s_c2 = {"session_id": "s_2", "ts": "2026-12-13T10:00:00Z", "applicable": True, "rule_loaded": True, "events": [{"line": 1, "type": "tool_end", "is_error": False, "result_text": "ok"}]}
        s_c3 = {"session_id": "s_3", "ts": "2026-12-14T10:00:00Z", "applicable": True, "rule_loaded": True, "events": [{"line": 1, "type": "tool_end", "is_error": False, "result_text": "ok"}]}
        s_missing = {"session_id": "s_4_miss", "ts": "2026-12-15T10:00:00Z", "applicable": True, "logs_missing": True, "rule_loaded": "UNKNOWN", "events": []}
        rule = {"rule_id": "r1", "status": "ACTIVE", "applied_at": "2026-12-10T00:00:00Z", "detector": "deterministic:no_such_file"}

        r_ab = gates.gate_recurrence_audit_l1({"rule": rule, "sessions": [s_ok, s_fail, s_c2, s_c3]})
        r_ba = gates.gate_recurrence_audit_l1({"rule": rule, "sessions": [s_fail, s_ok, s_c2, s_c3]})
        self.assertEqual(r_ab["status"], "RECURRED")
        self.assertEqual(r_ba["status"], "RECURRED")
        self.assertEqual(r_ab["post_hits"], r_ba["post_hits"])

        # Mixed window: 3 clean + 1 missing-log/unknown-loaded session MUST return INCONCLUSIVE (never NO_RECURRENCE_OBSERVED!)
        mixed = gates.gate_recurrence_audit_l1({"rule": rule, "sessions": [s_c1, s_c2, s_c3, s_missing]})
        self.assertEqual(mixed["status"], "INCONCLUSIVE")

    def test_canonical_schema_contains_conditional_allof_constraints(self) -> None:
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        self.assertEqual(schema["properties"]["schema_version"]["const"], "prc.events.v1")
        self.assertIn("sanitized_payload_sha256", schema["properties"]["evidence"]["required"])
        self.assertGreaterEqual(len(schema.get("allOf", [])), 6)

    def test_legacy_server_quarantines_passive_scan_by_default(self) -> None:
        # P0-E: with PRC_LOCAL_DIAGNOSTICS unset/0, server NEVER calls list_sessions / read_session / run_ticket01_acceptance
        captured: list[tuple[int, dict]] = []

        class StubHandler(console_server.Handler):
            def __init__(self, path: str) -> None:
                self.path = path
            def _json(self, value: dict, status: int = 200):
                captured.append((status, value))

        with mock.patch.dict(os.environ, {"PRC_LOCAL_DIAGNOSTICS": "0", "PRC_LEGACY_DEMO": "0"}, clear=False):
            with mock.patch.object(console_server, "list_sessions", side_effect=AssertionError("must not enumerate")) as m_list, \
                 mock.patch.object(console_server, "read_session", side_effect=AssertionError("must not read")) as m_read, \
                 mock.patch.object(console_server, "run_ticket01_acceptance", side_effect=AssertionError("must not run acceptance")) as m_acc:
                StubHandler("/api/sessions").do_GET()
                StubHandler("/api/session?session_id=any").do_GET()
                StubHandler("/api/acceptance/ticket-01").do_GET()
                StubHandler("/api/case").do_GET()
                self.assertEqual(m_list.call_count, 0)
                self.assertEqual(m_read.call_count, 0)
                self.assertEqual(m_acc.call_count, 0)

        self.assertEqual(captured[0][0], 200)
        self.assertTrue(captured[0][1]["legacy_scan_disabled"])
        self.assertEqual(captured[1][0], 403)
        self.assertEqual(captured[2][0], 403)
        self.assertEqual(captured[3][0], 403)


if __name__ == "__main__":
    unittest.main()
