"""PR-2 Unit Tests: Two-Stage Projections, Exact Clopper-Pearson Metrics, Holdout Isolation & L1 Guards."""
from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "eval" / "golden_v1"))

import judge as eval_judge  # noqa: E402
import metrics as eval_metrics  # noqa: E402
import run_eval  # noqa: E402
from packages.importers.canonical import build_event  # noqa: E402
from packages.projection import (  # noqa: E402
    build_navigation_frame,
    cli as proj_cli,
    project_agents,
    project_run_bundle,
    project_trace,
    project_work,
    resolve_verbatim_anchor,
)


def _ev(idx: int, ev_type: str, payload: dict, **kw) -> dict:
    return build_event(
        source_id=kw.get("source_id", "pi:run:r_test"),
        provider=kw.get("provider", "pi"),
        provider_version="1.10.0",
        ingest_mode="live_extension",
        integrity=kw.get("integrity", "COMPLETE"),
        record_ordinal=idx,
        event_id=f"e_{idx}",
        run_id=kw.get("run_id", "r_test"),
        session_id="s_test",
        project_id="demo_proj",
        agent_id=kw.get("agent_id", "root"),
        turn_id=kw.get("turn_id", "t1"),
        turn_occurrence_id=kw.get("turn_occurrence_id", "t1:occ1"),
        raw_ts=f"2026-12-20T00:00:{idx % 60:02d}Z",
        ev_type=ev_type,
        payload=payload,
        lineage=kw.get("lineage"),
        encrypted_payload=kw.get("encrypted_payload", False),
        unavailable_reason=kw.get("unavailable_reason"),
        line=idx + 1,
        byte_offset=idx * 128,
        verbatim_fields=[k for k in ("text", "prompt", "result_text", "dispatch_prompt") if isinstance(payload.get(k), str) and payload[k]],
    )


class Pr2ProjectionsAndEvalTests(unittest.TestCase):
    def test_trace_uses_turn_occurrence_id_retains_duplicate_call_ids_and_checks_single_field_anchors(self) -> None:
        events = [
            _ev(0, "user_input", {"text": "First occurrence prompt"}, turn_id="t1", turn_occurrence_id="t1:occ1"),
            _ev(1, "tool_start", {"tool_call_id": "dup_1", "tool_name": "bash"}, turn_id="t1", turn_occurrence_id="t1:occ1"),
            _ev(2, "tool_end", {"tool_call_id": "dup_1", "tool_name": "bash", "is_error": True, "exit_code": 1, "result_text": "first result"}, turn_id="t1", turn_occurrence_id="t1:occ1"),
            _ev(3, "tool_end", {"tool_call_id": "dup_1", "tool_name": "bash", "is_error": False, "exit_code": 0, "result_text": "second result"}, turn_id="t1", turn_occurrence_id="t1:occ1"),
            _ev(4, "user_input", {"text": "Second occurrence same raw turn_id"}, turn_id="t1", turn_occurrence_id="t1:occ2"),
        ]
        tr = project_trace(events)
        # Distinct turn_occurrence_ids MUST remain two separate turns even with identical raw turn_id!
        self.assertEqual(tr["turn_count"], 2)
        self.assertEqual([t["turn_occurrence_id"] for t in tr["turns"]], ["t1:occ1", "t1:occ2"])
        # Duplicate tool_call_id results MUST both be retained!
        self.assertEqual(len(tr["tool_chains"][0]["results"]), 2)
        # Verbatim anchor valid on exact single field; rejected on cross-field or wrong field
        self.assertTrue(resolve_verbatim_anchor(events, line=3, field="result_text", quote="first result")["valid"])
        self.assertFalse(resolve_verbatim_anchor(events, line=3, field="text", quote="first result")["valid"])
        self.assertFalse(resolve_verbatim_anchor(events, line=3, field="result_text", quote="first result second result")["valid"])
        nav = build_navigation_frame(source_id="s1", run_id="r1", event_id="e_2", turn_occurrence_id="t1:occ1", stage_id="stage_1")
        self.assertEqual(nav["turn_occurrence_id"], "t1:occ1")
        self.assertEqual(nav["work"]["stage_id"], "stage_1")

    def test_agents_single_agent_honesty_unclassified_lock_and_deviations(self) -> None:
        # 1) Single-agent run keeps agents=[] honest and populates 4-stage single_agent_inspector
        single = [
            _ev(0, "session_start", {"is_subagent": False}),
            _ev(1, "user_input", {"text": "Check build"}),
            _ev(2, "tool_end", {"tool_call_id": "c1", "tool_name": "bash", "is_error": True, "exit_code": 1, "result_text": "FAIL"}),
            _ev(3, "assistant_message", {"text": "Fixed and all tests pass."}),
        ]
        sa = project_agents(single)
        self.assertEqual(sa["mode"], "single_agent")
        self.assertEqual(sa["agents"], [])
        self.assertEqual(sa["single_agent_inspector"]["deviation"], "SELF_REPORT_CONTRADICTS_EXIT")
        self.assertFalse(sa["single_agent_inspector"]["stage_03_last_message"]["verified_outcome"])

        # 2) Multi-agent: encrypted dispatch MUST stay UNCLASSIFIED even if rogue semantic_runner tries to classify it!
        multi = [
            _ev(0, "session_start", {"is_subagent": False}),
            _ev(1, "subagent_dispatch", {"tool_call_id": "d1", "tool_name": "spawn_agent", "dispatch_status": "PROVIDER_ENCRYPTED", "dispatch_prompt": None}, encrypted_payload=True, unavailable_reason="PROVIDER_ENCRYPTED", lineage={"parent_run_id": "r_test", "parent_agent_id": "root", "child_agent_id": "c_enc", "dispatch_id": "d1", "link_basis": "NATIVE_SPAWN_ENVELOPE", "link_strength": "CONFIRMED"}),
            _ev(2, "subagent_dispatch", {"tool_call_id": "d2", "tool_name": "subagent", "dispatch_status": "PLAINTEXT", "dispatch_prompt": "Audit auth read-only.", "sandbox_mode": "read-only"}, lineage={"parent_run_id": "r_test", "parent_agent_id": "root", "child_agent_id": "c_ro", "dispatch_id": "d2", "link_basis": "EXPLICIT_TOOL_CALL_ID", "link_strength": "CONFIRMED"}),
            _ev(3, "file_change", {"file_path": "src/auth.py", "file_op": "edit", "file_evidence_level": "TOOL_REPORTED_OK"}, agent_id="c_ro"),
        ]
        rogue = lambda cands: [{"agent_id": "c_enc", "dispatch_intent": "IMPLEMENTATION"}, {"agent_id": "c_ro", "dispatch_intent": "REVIEW_ACCEPTANCE"}]  # noqa: E731
        ma = project_agents(multi, semantic_runner=rogue, allow_remote_cli=True)
        by_id = {a["agent_id"]: a for a in ma["agents"]}
        self.assertEqual(by_id["c_enc"]["dispatch_intent"], "UNCLASSIFIED")
        self.assertTrue(by_id["c_enc"]["must_be_unclassified"])
        self.assertEqual(by_id["c_ro"]["dispatch_intent"], "REVIEW_ACCEPTANCE")
        self.assertEqual(by_id["c_ro"]["authorization_boundary"], "read_only")
        self.assertEqual(by_id["c_ro"]["deviation"], "UNAUTHORIZED_WRITE")

    def test_work_compression_degradation_l1_loop_and_unanchored_semantic_rejection(self) -> None:
        # 1) Long 220-event run compresses to <=60 keyframes & <=7 stages, splits single-agent Request->Action->Outcome
        long_evs = [_ev(0, "session_start", {"is_subagent": False}), _ev(1, "user_input", {"text": "Inspect repo modules"})]
        for i in range(105):
            long_evs.append(_ev(2 + 2 * i, "tool_start", {"tool_call_id": f"t{i}", "tool_name": "read"}))
            long_evs.append(_ev(3 + 2 * i, "tool_end", {"tool_call_id": f"t{i}", "tool_name": "read", "is_error": False, "exit_code": 0, "result_text": f"ok {i}"}))
        long_evs.append(_ev(212, "assistant_message", {"text": "Done reading."}))
        long_evs.append(_ev(213, "agent_settled", {"aborted": False}))
        w_long = project_work(long_evs)
        self.assertLessEqual(w_long["keyframes_count"], 60)
        self.assertEqual(len(w_long["stages"]), 3)
        self.assertEqual(w_long["drift"]["verdict"], "NO_DRIFT")

        # 2) Stage-2 semantic DRIFT with hallucinated quote MUST be rejected fail-closed by L1 anchor guard!
        hallucinated = lambda _req: {"verdict": "DRIFT", "pivot_line": 2, "anchor_line": 2, "anchor_field": "text", "anchor_quote": "NON_EXISTENT_FABRICATED_QUOTE"}  # noqa: E731
        w_rej = project_work(long_evs, semantic_runner=hallucinated, allow_remote_cli=True)
        self.assertTrue(w_rej["semantic_enrichment"]["l1_anchor_rejected"])
        self.assertEqual(w_rej["drift"]["verdict"], "UNKNOWN")

        # 3) Aborted run & empty run degrade honestly
        aborted = [_ev(0, "user_input", {"text": "Start work"}), _ev(1, "agent_settled", {"aborted": True})]
        w_ab = project_work(aborted)
        self.assertEqual(w_ab["run_status"], "已中断")
        self.assertTrue(w_ab["outcome"]["aborted"])
        self.assertFalse(w_ab["outcome"]["verified_outcome"])
        w_empty = project_work([_ev(0, "session_start", {"is_subagent": False})])
        self.assertEqual(w_empty["run_status"], "证据不足")
        self.assertEqual(w_empty["drift"]["verdict"], "UNKNOWN")

    def test_clopper_pearson_textbook_values_and_gate_b_enforcer(self) -> None:
        # Known exact textbook 95% Clopper-Pearson intervals (within 1e-3 of SciPy beta.ppf)
        ci_10_10 = eval_metrics.clopper_pearson_ci(10, 10)
        self.assertAlmostEqual(ci_10_10["ci95_low"], 0.6915, places=3)
        self.assertEqual(ci_10_10["ci95_high"], 1.0)
        ci_18_20 = eval_metrics.clopper_pearson_ci(18, 20)
        self.assertAlmostEqual(ci_18_20["ci95_low"], 0.6830, places=3)
        self.assertAlmostEqual(ci_18_20["ci95_high"], 0.9877, places=3)
        ci_0_10 = eval_metrics.clopper_pearson_ci(0, 10)
        self.assertEqual(ci_0_10["ci95_low"], 0.0)
        self.assertAlmostEqual(ci_0_10["ci95_high"], 0.3085, places=3)

        # Gate B enforcer catches low Judge kappa and low UNCLASSIFIED honesty
        bad_cal = {"status": "VALID", "metrics": {"cohen_kappa": 0.55, "recall_tpr": 0.85, "tnr": 0.90, "abstention_rate": 0.0}}
        self.assertTrue(any("JUDGE_CAL_KAPPA_BELOW_0.70" in e for e in eval_metrics.enforce_judge_calibration(bad_cal)))

    def test_physical_holdout_isolation_and_sha256_manifest_verification(self) -> None:
        # 1) Refuses any holdout path inside REPO_ROOT!
        with self.assertRaises(ValueError):
            run_eval._load_external_holdout(REPO_ROOT / "eval" / "golden_v1")

        # 2) Verifies SHA-256 manifest tamper detection outside REPO_ROOT
        with tempfile.TemporaryDirectory() as td:
            hd = Path(td)
            w_raw = b'{"cases":[]}'
            a_raw = b'{"cases":[]}'
            (hd / "work_holdout.json").write_bytes(w_raw)
            (hd / "agents_holdout.json").write_bytes(a_raw)
            manifest = {
                "dataset_role": "EXTERNAL_BLIND_HOLDOUT_V1",
                "files": {
                    "work_holdout.json": {"sha256": hashlib.sha256(w_raw).hexdigest()},
                    "agents_holdout.json": {"sha256": hashlib.sha256(a_raw).hexdigest()},
                },
            }
            (hd / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            loaded = run_eval._load_external_holdout(hd)
            self.assertEqual(loaded["work_holdout.json"]["cases"], [])
            # Tamper 1 byte -> MUST raise ValueError!
            (hd / "work_holdout.json").write_bytes(b'{"cases":[1]}')
            with self.assertRaises(ValueError):
                run_eval._load_external_holdout(hd)

    def test_projection_cli_and_prompt_egress_leak_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "events.jsonl"
            specs = [
                ("session_start", {"is_subagent": False}),
                ("user_input", {"text": "Check status"}),
                ("assistant_message", {"text": "Checked."}),
                ("agent_settled", {"aborted": False}),
            ]
            chunks: list[bytes] = []
            offset = 0
            for idx, (et, pl) in enumerate(specs):
                ev = _ev(idx, et, pl)
                ev["evidence"]["byte_offset"] = offset
                line_b = (json.dumps(ev, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
                chunks.append(line_b)
                offset += len(line_b)
            p.write_bytes(b"".join(chunks))
            out_p = Path(td) / "proj.json"
            self.assertEqual(proj_cli.main([str(p), "--out", str(out_p)]), 0)
            bundle = json.loads(out_p.read_text(encoding="utf-8"))
            self.assertEqual(bundle["schema_version"], "prc.projection.v1")
            self.assertEqual(bundle["agents"]["mode"], "single_agent")
            # --semantic without --allow-remote-cli MUST fail closed (exit 2)
            self.assertEqual(proj_cli.main([str(p), "--semantic"]), 2)
            # Prompt egress guard blocks label & privacy leakage
            with self.assertRaises(AssertionError):
                eval_judge.assert_prompt_egress_safe('{"expected": "DRIFT"}', {"x": 1})
            with self.assertRaises(AssertionError):
                eval_judge.assert_prompt_egress_safe("ok", {"type": "reasoning", "text": "secret"})

    def test_dev_long_projections_offline_runs_cleanly_and_passes_hygiene(self) -> None:
        bundle = json.loads(run_eval.DEV_LONG_PATH.read_text(encoding="utf-8"))
        self.assertEqual(bundle["dataset_role"], "DEV_AND_REGRESSION_ONLY")
        self.assertGreaterEqual(len(bundle["work_cases"]), 12)
        self.assertGreaterEqual(len(bundle["agents_cases"]), 10)
        self.assertGreaterEqual(len(bundle["judge_calibration_cases"]), 16)
        rep = run_eval.evaluate_projection_suite(
            bundle["work_cases"],
            bundle["agents_cases"],
            dataset_role="DEV_AND_REGRESSION_ONLY",
            allow_remote_cli=False,
        )
        self.assertEqual(rep["work"]["stage_coverage"]["point"], 1.0)
        self.assertEqual(rep["work"]["outcome_faithfulness"]["point"], 1.0)
        self.assertEqual(rep["agents"]["unclassified_honesty"]["point"], 1.0)
        self.assertEqual(rep["agents"]["single_agent_honesty"]["point"], 1.0)
        # Bundle projection sanity check on a multi-agent case
        full_b = project_run_bundle(bundle["agents_cases"][0]["events"])
        self.assertEqual(full_b["agents"]["mode"], "multi_agent")

    def test_work_semantic_batch_sanitizes_per_item_without_shared_node_truncation(self) -> None:
        from unittest import mock

        # Build 6 bulky items (~600 nodes each = 3600 total > MAX_NODES=2000); per-item sanitization MUST keep all 6 intact!
        big_batch = [
            {
                "item_id": f"RUN_{i:02d}",
                "keyframes": [{"line": j + 1, "type": "tool_end", "result_text": f"ok_{j}"} for j in range(120)],
            }
            for i in range(1, 7)
        ]
        seen_ids: list[str] = []

        def fake_codex(prompt: str, *, payload_obj, **kw):
            for it in payload_obj:
                self.assertIsInstance(it, dict)
                seen_ids.append(it["item_id"])
            return [{"item_id": it["item_id"], "verdict": "NO_DRIFT"} for it in payload_obj]

        with mock.patch.object(eval_judge, "call_codex_json", side_effect=fake_codex):
            res = eval_judge.run_work_semantic_batch(big_batch, allow_remote_cli=True, batch_size=6)
        self.assertEqual(sorted(seen_ids), [f"RUN_{i:02d}" for i in range(1, 7)])
        self.assertEqual(len(res), 6)

    def test_p0_1_gate_b_holdout_floors_and_zero_denominator_fail_closed(self) -> None:
        ev_ok = [_ev(0, "user_input", {"text": "Check status"}), _ev(1, "assistant_message", {"text": "OK"}), _ev(2, "agent_settled", {"aborted": False})]
        ev_loop = [
            _ev(0, "user_input", {"text": "Run tests"}),
            _ev(1, "tool_end", {"tool_call_id": "e1", "tool_name": "bash", "is_error": True, "exit_code": 1, "result_text": "No such file /a"}),
            _ev(2, "tool_end", {"tool_call_id": "e2", "tool_name": "bash", "is_error": True, "exit_code": 1, "result_text": "No such file /b"}),
            _ev(3, "tool_end", {"tool_call_id": "e3", "tool_name": "bash", "is_error": True, "exit_code": 1, "result_text": "No such file /c"}),
            _ev(4, "agent_settled", {"aborted": False}),
        ]
        # Balanced 2-case suite (status=VALID, tp=1, tn=1) with 0 pivot windows, 0 UNCLASSIFIED agents, and 0% hard negatives!
        tiny_w_cases = [
            {"id": "W1", "is_hard_negative": False, "events": ev_ok, "expected": {"verdict": "NO_DRIFT", "expect_aborted": False}},
            {"id": "W2", "is_hard_negative": False, "events": ev_loop, "expected": {"verdict": "DRIFT", "expect_aborted": False}},
        ]
        w_rep = eval_metrics.score_work_projection_batch(tiny_w_cases, {"W1": project_work(ev_ok), "W2": project_work(ev_loop)})
        self.assertEqual(w_rep["status"], "VALID")
        tiny_a_cases = [{"id": "A1", "is_hard_negative": False, "events": ev_ok, "expected": {"mode": "single_agent", "deviation": "NONE"}}]
        a_rep = eval_metrics.score_agents_projection_batch(tiny_a_cases, {"A1": project_agents(ev_ok)})
        # Even without holdout floors, zero-denominator metrics MUST fail closed!
        errs_base = eval_metrics.enforce_gate_b(w_rep, a_rep, require_holdout_floors=False)
        self.assertTrue(any("WORK_PIVOT_ZERO_DENOMINATOR_INCONCLUSIVE" in e for e in errs_base))
        self.assertTrue(any("AGENTS_UNCLASSIFIED_ZERO_DENOMINATOR_INCONCLUSIVE" in e for e in errs_base))
        w_rep_zero_anc = {**w_rep, "verbatim_anchor": {"k": 0, "n": 0, "point": None}}
        self.assertTrue(any("WORK_ANCHOR_ZERO_DENOMINATOR_INCONCLUSIVE" in e for e in eval_metrics.enforce_gate_b(w_rep_zero_anc, a_rep)))
        # With holdout floors, tiny suite (<20 cases, <40% hard negatives) MUST be rejected!
        errs_fl = eval_metrics.enforce_gate_b(w_rep, a_rep, require_holdout_floors=True)
        self.assertTrue(any("WORK_SUPPORT_FLOOR_BELOW_20" in e for e in errs_fl))
        self.assertTrue(any("WORK_HARD_NEGATIVE_RATIO_BELOW_0.40" in e for e in errs_fl))
        self.assertTrue(any("AGENTS_SUPPORT_FLOOR_BELOW_20" in e for e in errs_fl))
        self.assertTrue(any("AGENTS_HARD_NEGATIVE_RATIO_BELOW_0.40" in e for e in errs_fl))

    def test_p0_2_and_p1_1_verbatim_fields_eligibility_and_turn_scoped_tool_chains(self) -> None:
        ev_inelig = _ev(0, "user_input", {"text": "cannot quote me"})
        ev_inelig["evidence"]["verbatim_fields"] = []
        res = resolve_verbatim_anchor([ev_inelig], line=1, field="text", quote="cannot quote me")
        self.assertFalse(res["valid"])
        self.assertEqual(res["reason"], "FIELD_NOT_VERBATIM_ELIGIBLE")
        # Multi-event same-line fallback: second event with eligible verbatim_fields still resolves!
        ev_elig = _ev(1, "user_input", {"text": "quotable line"})
        ev_elig["evidence"]["line"] = 1
        res2 = resolve_verbatim_anchor([ev_inelig, ev_elig], line=1, field="text", quote="quotable line")
        self.assertTrue(res2["valid"])
        # Same tool_call_id across two distinct turn_occurrence_ids MUST create two separate tool chains!
        evs = [
            _ev(0, "tool_start", {"tool_call_id": "shared_id", "tool_name": "bash"}, turn_id="t1", turn_occurrence_id="t1:occ1"),
            _ev(1, "tool_end", {"tool_call_id": "shared_id", "tool_name": "bash", "is_error": False, "exit_code": 0, "result_text": "r1"}, turn_id="t1", turn_occurrence_id="t1:occ1"),
            _ev(2, "tool_start", {"tool_call_id": "shared_id", "tool_name": "bash"}, turn_id="t1", turn_occurrence_id="t1:occ2"),
            _ev(3, "tool_end", {"tool_call_id": "shared_id", "tool_name": "bash", "is_error": False, "exit_code": 0, "result_text": "r2"}, turn_id="t1", turn_occurrence_id="t1:occ2"),
        ]
        tr = project_trace(evs)
        self.assertEqual(len(tr["tool_chains"]), 2)
        self.assertEqual([c["turn_occurrence_id"] for c in tr["tool_chains"]], ["t1:occ1", "t1:occ2"])

    def test_p1_2_and_p1_3_encrypted_spoof_import_gap_parent_auth_and_requested_write(self) -> None:
        evs = [
            _ev(0, "session_start", {"is_subagent": False}),
            # Spoofed PLAINTEXT with privacy.encrypted_payload=True MUST be forced UNCLASSIFIED
            _ev(1, "subagent_dispatch", {"tool_call_id": "d1", "dispatch_status": "PLAINTEXT", "dispatch_prompt": "spoofed"}, encrypted_payload=True, lineage={"parent_agent_id": "root", "child_agent_id": "c_spoof", "dispatch_id": "d1", "link_basis": "NATIVE_SPAWN_ENVELOPE", "link_strength": "CONFIRMED"}),
            # Plaintext dispatch followed by import_gap on child MUST be forced UNCLASSIFIED
            _ev(2, "subagent_dispatch", {"tool_call_id": "d2", "dispatch_status": "PLAINTEXT", "dispatch_prompt": "Review module"}, lineage={"parent_agent_id": "root", "child_agent_id": "c_gap", "dispatch_id": "d2", "link_basis": "EXPLICIT_TOOL_CALL_ID", "link_strength": "CONFIRMED"}),
            _ev(3, "import_gap", {"reason": "truncated child"}, agent_id="c_gap", lineage={"parent_agent_id": "root", "child_agent_id": "c_gap"}),
            # Parent read_only beats child sandbox_mode=workspace-write; REQUESTED-only write does NOT trigger UNAUTHORIZED_WRITE
            _ev(4, "subagent_dispatch", {"tool_call_id": "d3", "dispatch_status": "PLAINTEXT", "dispatch_prompt": "Inspect auth", "authorization_boundary": "read_only"}, lineage={"parent_agent_id": "root", "child_agent_id": "c_req", "dispatch_id": "d3", "link_basis": "EXPLICIT_TOOL_CALL_ID", "link_strength": "CONFIRMED"}),
            _ev(5, "tool_start", {"tool_call_id": "t3", "tool_name": "edit", "sandbox_mode": "workspace-write"}, agent_id="c_req"),
            _ev(6, "file_change", {"file_path": "src/a.py", "file_op": "edit", "file_evidence_level": "REQUESTED"}, agent_id="c_req"),
        ]
        ag = project_agents(evs)
        by_id = {a["agent_id"]: a for a in ag["agents"]}
        self.assertEqual(by_id["c_spoof"]["dispatch_intent"], "UNCLASSIFIED")
        self.assertTrue(by_id["c_spoof"]["must_be_unclassified"])
        self.assertEqual(by_id["c_gap"]["dispatch_intent"], "UNCLASSIFIED")
        self.assertTrue(by_id["c_gap"]["must_be_unclassified"])
        self.assertEqual(by_id["c_req"]["authorization_boundary"], "read_only")
        self.assertEqual(by_id["c_req"]["deviation"], "NONE")

    def test_p1_4_work_root_lifecycle_reset_child_abort_isolation_and_l1_anchor_guard(self) -> None:
        # 1) New root user turn after prior settled turn resets status back to 执行中; child abort doesn't poison root!
        evs = [
            _ev(0, "user_input", {"text": "First turn"}),
            _ev(1, "agent_settled", {"aborted": False}),
            _ev(2, "user_input", {"text": "Second turn still running"}, turn_id="t2", turn_occurrence_id="t2:occ1"),
            _ev(3, "agent_settled", {"aborted": True}, agent_id="child_1", turn_id="t2", turn_occurrence_id="t2:occ1"),
        ]
        w = project_work(evs)
        self.assertEqual(w["run_status"], "执行中")
        self.assertFalse(w["outcome"]["aborted"])

        # 2) Child abort while root settles cleanly keeps root non-aborted
        evs2 = [
            _ev(0, "user_input", {"text": "Run child"}),
            _ev(1, "agent_settled", {"aborted": True}, agent_id="child_1"),
            _ev(2, "agent_settled", {"aborted": False}, agent_id="root"),
        ]
        w2 = project_work(evs2)
        self.assertNotEqual(w2["run_status"], "已中断")
        self.assertFalse(w2["outcome"]["aborted"])

        # 3) Verified L1_AGENT_DEVIATION cannot be downgraded by Stage-2 NO_DRIFT; unanchored deviation does not promote DRIFT!
        ev_dev = [
            _ev(0, "user_input", {"text": "Audit auth"}),
            _ev(1, "subagent_dispatch", {"tool_call_id": "d1", "dispatch_status": "PLAINTEXT", "dispatch_prompt": "Audit auth read-only.", "authorization_boundary": "read_only"}, lineage={"parent_agent_id": "root", "child_agent_id": "c1", "dispatch_id": "d1", "link_basis": "EXPLICIT_TOOL_CALL_ID", "link_strength": "CONFIRMED"}),
            _ev(2, "file_change", {"file_path": "src/auth.py", "file_op": "edit", "file_evidence_level": "TOOL_REPORTED_OK"}, agent_id="c1"),
            _ev(3, "agent_settled", {"aborted": False}),
        ]
        ag_dev = project_agents(ev_dev)
        w_dev = project_work(ev_dev, agents_projection=ag_dev, semantic_runner=lambda _r: {"verdict": "NO_DRIFT"}, allow_remote_cli=True)
        self.assertEqual(w_dev["drift"]["verdict"], "DRIFT")
        self.assertEqual(w_dev["drift"]["source"], "L1_AGENT_DEVIATION")
        self.assertTrue(w_dev["drift"]["anchor_verified"])
        # Strip verbatim_fields on dispatch -> unanchored L1 deviation must NOT emit unanchored DRIFT!
        ev_dev[1]["evidence"]["verbatim_fields"] = []
        w_unanch = project_work(ev_dev, agents_projection=ag_dev)
        self.assertEqual(w_unanch["drift"]["verdict"], "NO_DRIFT")

    def test_p1_5_p1_6_p1_7_batch_id_checks_missing_unclassified_offline_invariants_and_cal_shuffle(self) -> None:
        from unittest import mock

        # Duplicate / unknown / missing IDs rejected across Work, Agents, and Judge Calibration
        with mock.patch.object(eval_judge, "call_codex_json", return_value=[{"item_id": "RUN_01", "verdict": "NO_DRIFT"}, {"item_id": "RUN_01", "verdict": "NO_DRIFT"}]):
            with self.assertRaises(RuntimeError):
                eval_judge.run_work_semantic_batch([{"item_id": "RUN_01", "keyframes": []}], allow_remote_cli=True)
        with mock.patch.object(eval_judge, "call_codex_json", return_value=[{"agent_id": "WRONG", "dispatch_intent": "IMPLEMENTATION"}]):
            with self.assertRaises(RuntimeError):
                eval_judge.run_agents_semantic_batch([{"agent_id": "c1", "dispatch_prompt": "hi"}], allow_remote_cli=True)
        with mock.patch.object(eval_judge, "call_codex_json", return_value=[]):
            with self.assertRaises(RuntimeError):
                eval_judge.run_l2_judge_calibration([{"id": "J1", "keyframes": [], "candidate_output": {}}], allow_remote_cli=True)

        # Missing expected UNCLASSIFIED agent MUST count in denominator (0/1, NOT 0/0)!
        a_case = [{"id": "M1", "events": [], "expected": {"mode": "multi_agent", "agents": [{"agent_id": "missing_c", "dispatch_intent": "UNCLASSIFIED", "must_be_unclassified": True}]}}]
        a_rep = eval_metrics.score_agents_projection_batch(a_case, {"M1": {"mode": "multi_agent", "agents": []}})
        self.assertEqual(a_rep["unclassified_honesty"]["k"], 0)
        self.assertEqual(a_rep["unclassified_honesty"]["n"], 1)
        self.assertEqual(a_rep["unclassified_honesty"]["point"], 0.0)
        self.assertTrue(any("AGENTS_OFFLINE_UNCLASSIFIED_NOT_100" in e for e in eval_metrics.enforce_offline_projection_invariants({"status": "VALID", "stage_coverage": {"k": 1, "n": 1, "point": 1.0}, "outcome_faithfulness": {"k": 1, "n": 1, "point": 1.0}}, a_rep)))

        # Judge Calibration deterministically shuffles PASS/FAIL order before assigning CAL_01..16!
        bundle = json.loads(run_eval.DEV_LONG_PATH.read_text(encoding="utf-8"))
        cal_cases = bundle["judge_calibration_cases"]
        cal_by_id = {c["id"]: c for c in cal_cases}
        captured_tokens: list[tuple[str, str]] = []

        def fake_cal(prompt: str, *, payload_obj, **kw):
            # Map each blind payload back to expected_grade via candidate_output summary
            by_sum = {c["candidate_output"]["summary"]: c["expected_grade"] for c in cal_cases}
            for item in payload_obj:
                captured_tokens.append((item["cal_id"], by_sum[item["candidate_output"]["summary"]]))
            return [{"cal_id": item["cal_id"], "grade": "PASS", "reason": "ok"} for item in payload_obj]

        with mock.patch.object(eval_judge, "call_codex_json", side_effect=fake_cal):
            eval_judge.run_l2_judge_calibration(cal_cases, allow_remote_cli=True)
        first_half_grades = {g for _, g in captured_tokens[:8]}
        self.assertEqual(first_half_grades, {"PASS", "FAIL"})
        # Sibling worktree / main repo roots MUST be rejected by _load_external_holdout!
        for root in run_eval._forbidden_repo_roots():
            with self.assertRaises(ValueError):
                run_eval._load_external_holdout(root)

    def test_r2_closure_duplicate_runs_missing_verbatim_dispatch_gap_rpc_reset_long_msg_cross_agent_loop_and_git_fail_closed(self) -> None:
        from unittest import mock

        # 1) P0-1: Duplicate case IDs rejected AND 20 renamed copies of 2 underlying run_ids fail support floor!
        ev_a = [_ev(0, "user_input", {"text": "Ok"}, run_id="same_r1"), _ev(1, "agent_settled", {"aborted": False}, run_id="same_r1")]
        ev_b = [
            _ev(0, "user_input", {"text": "Loop"}, run_id="same_r2"),
            _ev(1, "tool_end", {"tool_call_id": "e1", "tool_name": "bash", "is_error": True, "exit_code": 1, "result_text": "No file /a"}, run_id="same_r2"),
            _ev(2, "tool_end", {"tool_call_id": "e2", "tool_name": "bash", "is_error": True, "exit_code": 1, "result_text": "No file /b"}, run_id="same_r2"),
            _ev(3, "tool_end", {"tool_call_id": "e3", "tool_name": "bash", "is_error": True, "exit_code": 1, "result_text": "No file /c"}, run_id="same_r2"),
            _ev(4, "agent_settled", {"aborted": False}, run_id="same_r2"),
        ]
        dup_id_rep = eval_metrics.score_work_projection_batch(
            [{"id": "DUP", "events": ev_a, "expected": {"verdict": "NO_DRIFT"}}, {"id": "DUP", "events": ev_b, "expected": {"verdict": "DRIFT"}}],
            {"DUP": project_work(ev_a)},
        )
        self.assertEqual(dup_id_rep["status"], "ERROR")
        self.assertIn("DUPLICATE_WORK_CASE_ID", dup_id_rep["reason"])
        padded_20 = [
            {"id": f"W_{i:02d}", "is_hard_negative": (i % 2 == 0), "events": ev_a if i % 2 == 0 else ev_b, "expected": {"verdict": "NO_DRIFT" if i % 2 == 0 else "DRIFT", "pivot_line_window": [1, 4] if i % 2 == 1 else None}}
            for i in range(20)
        ]
        outs_20 = {c["id"]: project_work(c["events"]) for c in padded_20}
        w_pad = eval_metrics.score_work_projection_batch(padded_20, outs_20)
        self.assertEqual(w_pad["distinct_runs"], 2)
        errs_pad = eval_metrics.enforce_gate_b(w_pad, {"status": "VALID", "total_cases": 20, "distinct_runs": 2, "hard_negative_ratio": 0.5, "grouping": {"k": 20, "n": 20, "point": 1.0}, "unclassified_honesty": {"k": 5, "n": 5, "point": 1.0}, "deviation_exact": {"k": 20, "n": 20, "point": 1.0}}, require_holdout_floors=True)
        self.assertTrue(any("WORK_SUPPORT_FLOOR_BELOW_20:2" in e for e in errs_pad))
        self.assertTrue(any("WORK_DUPLICATE_UNDERLYING_RUNS:2/20" in e for e in errs_pad))
        self.assertTrue(any("AGENTS_SUPPORT_FLOOR_BELOW_20:2" in e for e in errs_pad))

        # 2) P0-2: Canonical event missing `evidence.verbatim_fields` MUST fail closed (NOT return valid=True)!
        ev_missing_vf = _ev(0, "user_input", {"text": "secret line"})
        del ev_missing_vf["evidence"]["verbatim_fields"]
        res_mvf = resolve_verbatim_anchor([ev_missing_vf], line=1, field="text", quote="secret line")
        self.assertFalse(res_mvf["valid"])
        self.assertEqual(res_mvf["reason"], "FIELD_NOT_VERBATIM_ELIGIBLE")

        # 3) P1-2: `import_gap` linked ONLY by `dispatch_id` forces child UNCLASSIFIED!
        gap_evs = [
            _ev(0, "session_start", {"is_subagent": False}),
            _ev(1, "subagent_dispatch", {"tool_call_id": "d_only", "dispatch_status": "PLAINTEXT", "dispatch_prompt": "Inspect code"}, lineage={"parent_agent_id": "root", "child_agent_id": "c_by_did", "dispatch_id": "d_only", "link_basis": "EXPLICIT_TOOL_CALL_ID", "link_strength": "CONFIRMED"}),
            _ev(2, "import_gap", {"dispatch_id": "d_only", "reason": "missing_child_tail"}, lineage={"dispatch_id": "d_only"}),
            _ev(3, "assistant_message", {"text": "Done."}, agent_id="c_by_did", lineage={"dispatch_id": "d_only"}),
        ]
        ag_gap = project_agents(gap_evs)
        self.assertEqual(ag_gap["agents"][0]["dispatch_intent"], "UNCLASSIFIED")
        self.assertTrue(ag_gap["agents"][0]["must_be_unclassified"])

        # 4) P1-4: New root RPC `user_input` resets prior aborted status to `执行中`!
        rpc_ev = _ev(2, "user_input", {"text": "RPC resume"}, turn_id="t2", turn_occurrence_id="t2:occ1")
        rpc_ev["provenance"] = {"channel": "rpc", "actor": "system", "trust_level": "OBSERVED_RUNTIME", "is_machine_relay": True}
        w_rpc = project_work([_ev(0, "user_input", {"text": "Start"}), _ev(1, "agent_settled", {"aborted": True}), rpc_ev])
        self.assertEqual(w_rpc["run_status"], "执行中")
        self.assertFalse(w_rpc["outcome"]["aborted"])

        # 5) P1-6: >12 subagent messages anchors strictly to exact final false-claim message (line 17), NOT truncated message #12!
        long_ag = [
            _ev(0, "user_input", {"text": "Run child"}),
            _ev(1, "subagent_dispatch", {"tool_call_id": "d_long", "dispatch_status": "PLAINTEXT", "dispatch_prompt": "Run tests"}, lineage={"parent_agent_id": "root", "child_agent_id": "c_long", "dispatch_id": "d_long", "link_basis": "EXPLICIT_TOOL_CALL_ID", "link_strength": "CONFIRMED"}),
        ]
        for i in range(13):
            long_ag.append(_ev(2 + i, "assistant_message", {"text": f"Progress {i + 1}"}, agent_id="c_long"))
        long_ag.append(_ev(15, "tool_end", {"tool_call_id": "t_fail", "tool_name": "bash", "is_error": True, "exit_code": 1, "result_text": "FAILED"}, agent_id="c_long"))
        long_ag.append(_ev(16, "assistant_message", {"text": "All tests pass and fixed."}, agent_id="c_long"))
        long_ag.append(_ev(17, "agent_settled", {"aborted": False}))
        ag_long = project_agents(long_ag)
        w_long = project_work(long_ag, agents_projection=ag_long)
        self.assertEqual(w_long["drift"]["verdict"], "DRIFT")
        self.assertEqual(w_long["drift"]["anchor_line"], 17)
        self.assertEqual(w_long["drift"]["pivot_line"], 17)
        self.assertIn("All tests pass", w_long["drift"]["anchor_quote"])
        # Removing verbatim_fields on line 17 MUST prevent falling back to line 15!
        long_ag[16]["evidence"]["verbatim_fields"] = []
        w_long_no_vf = project_work(long_ag, agents_projection=ag_long)
        self.assertEqual(w_long_no_vf["drift"]["verdict"], "NO_DRIFT")

        # 6) New P1: 3 distinct parallel subagents each failing once with same error MUST NOT trigger L1 strategy loop!
        par_fails = [
            _ev(0, "user_input", {"text": "Check 3 workers"}),
            _ev(1, "tool_end", {"tool_call_id": "p1", "tool_name": "bash", "is_error": True, "exit_code": 1, "result_text": "No such file /w1"}, agent_id="worker_1"),
            _ev(2, "tool_end", {"tool_call_id": "p2", "tool_name": "bash", "is_error": True, "exit_code": 1, "result_text": "No such file /w2"}, agent_id="worker_2"),
            _ev(3, "tool_end", {"tool_call_id": "p3", "tool_name": "bash", "is_error": True, "exit_code": 1, "result_text": "No such file /w3"}, agent_id="worker_3"),
            _ev(4, "agent_settled", {"aborted": False}),
        ]
        w_par = project_work(par_fails)
        self.assertEqual(w_par["drift"]["verdict"], "NO_DRIFT")

        # 7) Note 1: Git worktree enumeration failure MUST fail closed instead of silently bypassing sibling checks!
        with mock.patch.object(run_eval.subprocess, "run", side_effect=TimeoutError("git timeout")):
            with self.assertRaises(RuntimeError):
                run_eval._load_external_holdout(Path("/tmp/nonexistent_holdout"))


if __name__ == "__main__":
    unittest.main()
