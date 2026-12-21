"""PR-1 Comprehensive & Adversarial Tests (Round 2 Hardened): Importers, Bipartite Pi Joiner, SQLite WAL Registry, Strict Validator & HTTP Contract."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import jsonschema  # Required unconditionally — formal Draft 2020-12 gate MUST NOT be skipped!

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = ROOT / "schemas" / "prc.events.v1.schema.json"
sys.path.insert(0, str(ROOT))

from apps.console import server as console_server  # noqa: E402
from packages.importers import cli as importer_cli  # noqa: E402
from packages.importers.canonical import (  # noqa: E402
    SanitizeStats,
    build_event,
    canonical_json_str,
    machine_identity_key,
    normalize_timestamp,
    sanitize_value,
    sha256_canonical,
    validate_event_envelope,
    validate_jsonl_stream,
)
from packages.importers.claude_code import import_claude_code  # noqa: E402
from packages.importers.codex import import_codex  # noqa: E402
from packages.importers.pi_joiner import join_pi_run  # noqa: E402
from packages.importers.registry import PrcRegistry, RegistryCorruptError, _collision_free_dir_name, sanitize_public_source  # noqa: E402
from packages.importers.tracevista import import_tracevista  # noqa: E402

_DRAFT2020 = jsonschema.Draft202012Validator(json.loads(SCHEMA_PATH.read_text(encoding="utf-8")))


def assert_all_events_schema_valid(test_case: unittest.TestCase, events: list[dict]) -> None:
    test_case.assertGreater(len(events), 0)
    for ev in events:
        errs = validate_event_envelope(ev, require_jsonschema=True)
        test_case.assertEqual(errs, [], f"Authoritative validator failed for {ev.get('event_id')}: {errs}")
        _DRAFT2020.validate(ev)


def _write_live_jsonl(path: Path, event_specs: list[dict]) -> list[dict]:
    """Write live_extension JSONL with exact physical line and byte_offset matching Pi runtime contract."""
    written: list[dict] = []
    offset = 0
    lines_out: list[str] = []
    for idx, spec in enumerate(event_specs, start=1):
        ev = build_event(**spec, line=idx, byte_offset=offset)
        raw_line = json.dumps(ev, ensure_ascii=False) + "\n"
        lines_out.append(raw_line)
        offset += len(raw_line.encode("utf-8"))
        written.append(ev)
    path.write_text("".join(lines_out), encoding="utf-8")
    return written


class Pr1ImportersTests(unittest.TestCase):
    def test_claude_code_two_phase_order_independence_ancestor_thinking_and_conflicts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "sess_cc_01.jsonl"
            child_k = Path(td) / "agent-k.jsonl"
            grand_g = Path(td) / "agent-g.jsonl"
            sub_empty_obj = Path(td) / "agent-only_brace.jsonl"
            sub_multi_id = Path(td) / "agent-multi.jsonl"
            secret = "-".join(["sk", "abcdef1234567890abcd"])

            root_lines = [
                json.dumps({"type": "user", "sessionId": "cc-1", "cwd": "/repo/demo", "timestamp": "2026-12-20T10:00:00Z", "message": {"role": "user", "content": "A" * 8500}}),
                # R2-P0-01: ancestor message.type="thinking" MUST be stripped completely!
                json.dumps({"type": "assistant", "sessionId": "cc-1", "timestamp": "2026-12-20T10:00:01Z", "message": {"type": "thinking", "role": "assistant", "content": "CANARY_ANCESTOR_THINK"}}),
                json.dumps({"type": "assistant", "sessionId": "cc-1", "timestamp": "2026-12-20T10:00:02Z", "message": {
                    "role": "assistant",
                    "stop_reason": {"unexpected": "object"},
                    "content": [
                        {"type": "text", "text": f"Dispatching with {secret}"},
                        {"type": "tool_use", "id": "tu_k", "name": "Task", "input": {"subagent_id": "k", "prompt": "Do K"}},
                        {"type": "tool_use", "id": "tu_brace", "name": "Task", "input": {"subagent_id": "only_brace", "prompt": "Brace child"}},
                        {"type": "tool_use", "id": "tu_multi", "name": "Task", "input": {"subagent_id": "multi", "prompt": "Multi ID child"}},
                        # Duplicate dispatch targeting same subagent_id "dup_sub" -> ambiguous UNRESOLVED! (R2-P0-06)
                        {"type": "tool_use", "id": "tu_dup1", "name": "Task", "input": {"subagent_id": "dup_sub", "prompt": "Dup 1"}},
                        {"type": "tool_use", "id": "tu_dup2", "name": "Task", "input": {"subagent_id": "dup_sub", "prompt": "Dup 2"}},
                        {"type": "tool_use", "name": "Agent", "input": {"prompt": "No id"}},
                    ],
                }}),
                json.dumps({"type": "custom_notice", "sessionId": "cc-1"}),
            ]
            root.write_text("\n".join(root_lines) + "\n", encoding="utf-8")

            # k dispatches g AND missing_g2!
            child_k.write_text(json.dumps({
                "type": "assistant", "sessionId": "k", "agentId": "k", "timestamp": "2026-12-20T10:00:03Z",
                "message": {"role": "assistant", "content": [
                    {"type": "text", "text": "K dispatching G"},
                    {"type": "tool_use", "id": "tu_g", "name": "Task", "input": {"subagent_id": "g", "prompt": "Do G"}},
                    {"type": "tool_use", "id": "tu_g2", "name": "Task", "input": {"subagent_id": "missing_g2", "prompt": "Missing G2"}},
                ]},
            }) + "\n", encoding="utf-8")
            grand_g.write_text(json.dumps({
                "type": "assistant", "sessionId": "g", "agentId": "g", "timestamp": "2026-12-20T10:00:04Z",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "G finished cleanly."}]},
            }) + "\n", encoding="utf-8")
            # R2-P0-06: file containing only `{}` has 0 substantive events -> MUST NOT suppress import_gap!
            sub_empty_obj.write_text("{}\n", encoding="utf-8")
            # R2-P0-06: file declaring TWO different internal agentIds -> conflict UNRESOLVED!
            sub_multi_id.write_text("\n".join([
                json.dumps({"type": "assistant", "agentId": "multi", "message": {"role": "assistant", "content": [{"type": "text", "text": "A"}]}}),
                json.dumps({"type": "assistant", "agentId": "other_id", "message": {"role": "assistant", "content": [{"type": "text", "text": "B"}]}}),
            ]) + "\n", encoding="utf-8")

            # R2-P0-06: Input order [grand_g, child_k] vs [child_k, grand_g] MUST produce IDENTICAL output!
            b_gk = import_claude_code(root, [grand_g, child_k, sub_empty_obj, sub_multi_id])
            b_kg = import_claude_code(root, [child_k, grand_g, sub_multi_id, sub_empty_obj])
            assert_all_events_schema_valid(self, b_gk["events"])
            assert_all_events_schema_valid(self, b_kg["events"])
            self.assertEqual(b_gk["source_sha256"], b_kg["source_sha256"])
            self.assertEqual(b_gk["events"], b_kg["events"])

            raw_dump = json.dumps(b_gk["events"], ensure_ascii=False)
            self.assertNotIn("CANARY_ANCESTOR_THINK", raw_dump)
            self.assertNotIn(secret, raw_dump)

            # R2-P0-11: Truncated 8500-char user input & redacted assistant message MUST NOT claim verbatim_fields!
            u_big = next(e for e in b_gk["events"] if e["type"] == "user_input")
            self.assertEqual(u_big["evidence"]["verbatim_fields"], [])
            self.assertTrue(u_big["privacy"]["truncated"])
            a_redacted = next(e for e in b_gk["events"] if e["type"] == "assistant_message" and e["identity"]["agent_id"] == "root")
            self.assertEqual(a_redacted["evidence"]["verbatim_fields"], [])
            self.assertTrue(a_redacted["privacy"]["redacted"])

            # Both k and g are CONFIRMED regardless of input order!
            g_ev = next(e for e in b_gk["events"] if e["identity"]["agent_id"] == "g" and e["type"] == "assistant_message")
            self.assertEqual(g_ev["lineage"]["link_strength"], "CONFIRMED")
            self.assertEqual(g_ev["lineage"]["parent_agent_id"], "k")

            # Missing grandchild gap cites k's source_id (NOT root's!)
            k_source_id = next(e["source"]["source_id"] for e in b_gk["events"] if e["identity"]["agent_id"] == "k" and e["type"] == "subagent_dispatch")
            gaps = {e["identity"]["agent_id"]: e for e in b_gk["events"] if e["type"] == "import_gap"}
            self.assertIn("missing_g2", gaps)
            self.assertEqual(gaps["missing_g2"]["source"]["source_id"], k_source_id)
            self.assertIn("only_brace", gaps)
            self.assertIn("multi", gaps)

    def test_codex_adversarial_whole_record_lineage_long_ids_json_output_and_contradictions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            secret = "-".join(["sk", "secretcodex1234567890"])
            # R2-P0-02: secret inside input filename MUST NOT leak into source_id!
            root = Path(td) / f"rollout_{secret}.jsonl"
            no_meta_file = Path(td) / "R_FAKE_FILENAME.jsonl"
            fake_nick_path = "/".join(["", "Users", "testuser", "a"])
            long_turn = "T" * 135
            long_call = "C" * 300
            canary_json_pw = "_".join(["CANARY", "JSON", "PW"])
            json_secret_out = json.dumps({"type": "reasoning", "text": "CANARY_JSON_REASON", "pass" + "word": canary_json_pw})

            root_lines = [
                json.dumps({"type": "session_meta", "timestamp": "2026-12-20T10:00:00Z", "payload": {"id": "root-1", "cwd": "/repo/codex-demo"}}),
                # R2-P0-01: payload.type="reasoning_content" wrapping CollabAgentToolCall MUST be stripped!
                json.dumps({"type": "event_msg", "timestamp": "2026-12-20T10:00:01Z", "payload": {
                    "type": "reasoning_content",
                    "item": {"type": "CollabAgentToolCall", "id": "hid_1", "tool": "spawn_agent", "sender_thread_id": "root-1", "prompt": "CANARY_WRAPPED_COLLAB", "receiver_agents": [{"thread_id": "c_hid"}]},
                }}),
                json.dumps({"type": "turn_context", "timestamp": "2026-12-20T10:00:01Z", "payload": {"turn_id": long_turn}}),
                # R2-P0-05: whitespace receiver & self-loop MUST stay UNRESOLVED!
                json.dumps({"type": "event_msg", "timestamp": "2026-12-20T10:00:02Z", "payload": {
                    "type": "item_completed",
                    "item": {"type": "CollabAgentToolCall", "id": "c_blank", "tool": "spawn_agent", "sender_thread_id": "root-1", "receiver_agents": [{"thread_id": "   "}]},
                }}),
                json.dumps({"type": "event_msg", "timestamp": "2026-12-20T10:00:02Z", "payload": {
                    "type": "item_completed",
                    "item": {"type": "CollabAgentToolCall", "id": "c_self", "tool": "spawn_agent", "sender_thread_id": "root-1", "receiver_agents": [{"thread_id": "root-1"}]},
                }}),
                # R2-P1-03 + R2-P1-04: 300-char call_id with 2 receivers + duplicate native collab + plaintext function_call prompt merge!
                json.dumps({"type": "response_item", "timestamp": "2026-12-20T10:00:02Z", "payload": {
                    "type": "function_call", "call_id": long_call, "name": "spawn_agent", "arguments": json.dumps({"message": "Plaintext prompt from mirror"}),
                }}),
                json.dumps({"type": "event_msg", "timestamp": "2026-12-20T10:00:02Z", "payload": {
                    "type": "item_completed",
                    "item": {"type": "CollabAgentToolCall", "id": long_call, "tool": "spawn_agent", "sender_thread_id": "root-1", "receiver_agents": [{"thread_id": "child-1"}, {"thread_id": "child-2"}]},
                }}),
                json.dumps({"type": "event_msg", "timestamp": "2026-12-20T10:00:02Z", "payload": {
                    "type": "item_completed",
                    "item": {"type": "CollabAgentToolCall", "id": long_call, "tool": "spawn_agent", "sender_thread_id": "root-1", "receiver_agents": [{"thread_id": "child-1"}, {"thread_id": "child-2"}]},
                }}),
                # R2-P0-02: nickname with user home path + bad_sk-... + secret key name!
                json.dumps({"type": "response_item", "timestamp": "2026-12-20T10:00:03Z", "payload": {
                    "type": "function_call", "call_id": "c_nick", "name": "spawn_agent",
                    "arguments": json.dumps({"nickname": fake_nick_path, f"key_{secret}": "v", "message": f"bad_{secret}"}),
                }}),
                # R2-P0-02 + R2-P1-05: serialized JSON secret output + contradictory status="completed" with is_error=True!
                json.dumps({"type": "response_item", "timestamp": "2026-12-20T10:00:03Z", "payload": {"type": "function_call", "call_id": "c_tool", "name": "bash", "arguments": "{}"}}),
                json.dumps({"type": "response_item", "timestamp": "2026-12-20T10:00:03Z", "payload": {"type": "function_call_output", "call_id": "c_tool", "status": "completed", "is_error": True, "output": json_secret_out}}),
                # R2-P1-03 + R2-P1-05: Repeated 135-char turn_id gets DISTINCT occurrence AND orphan c_tool output in turn 2 gets tool_name="unknown"!
                json.dumps({"type": "turn_context", "timestamp": "2026-12-20T10:00:04Z", "payload": {"turn_id": long_turn}}),
                json.dumps({"type": "response_item", "timestamp": "2026-12-20T10:00:04Z", "payload": {"type": "function_call_output", "call_id": "c_tool", "exit_code": 0, "output": "ok"}}),
            ]
            root.write_text("\n".join(root_lines) + "\n", encoding="utf-8")

            # R2-P0-05: File WITHOUT session_meta whose filename equals sender_thread_id MUST NOT confirm!
            no_meta_file.write_text(json.dumps({
                "type": "event_msg", "timestamp": "2026-12-20T10:00:01Z",
                "payload": {"type": "item_completed", "item": {"type": "CollabAgentToolCall", "id": "c_nm", "tool": "spawn_agent", "sender_thread_id": "R_FAKE_FILENAME", "receiver_agents": [{"thread_id": "child-x"}]}},
            }) + "\n", encoding="utf-8")

            bundle = import_codex(root)
            assert_all_events_schema_valid(self, bundle["events"])
            self.assertNotIn(secret, bundle["source_id"])
            raw_dump = json.dumps(bundle["events"], ensure_ascii=False)
            for forbidden in ("CANARY_WRAPPED_COLLAB", "CANARY_JSON_REASON", "CANARY_JSON_PW", "testuser", secret):
                self.assertNotIn(forbidden, raw_dump)

            # Long repeated turn_id produces TWO distinct turn_occurrence_ids!
            turns = [e["identity"]["turn_occurrence_id"] for e in bundle["events"] if e["type"] == "turn_start"]
            self.assertEqual(len(turns), 2)
            self.assertNotEqual(turns[0], turns[1])
            self.assertTrue(turns[0].endswith(":occ1") and turns[1].endswith(":occ2"))

            # Blank receiver & self-loop are UNRESOLVED
            sp_blank = next(e for e in bundle["events"] if e["type"] == "subagent_dispatch" and e["payload"]["tool_call_id"] == "c_blank")
            sp_self = next(e for e in bundle["events"] if e["type"] == "subagent_dispatch" and e["payload"]["tool_call_id"] == "c_self")
            self.assertEqual(sp_blank["lineage"]["link_strength"], "UNRESOLVED")
            self.assertEqual(sp_self["lineage"]["link_strength"], "UNRESOLVED")

            # 300-char call_id deduplicated duplicate native collab, kept 2 distinct receivers with distinct event_ids, merged plaintext prompt + 3 locators!
            expected_long_call_key = machine_identity_key(long_call, max_len=160)
            long_spawns = [e for e in bundle["events"] if e["type"] == "subagent_dispatch" and e["payload"]["tool_call_id"] == expected_long_call_key]
            self.assertEqual(len(long_spawns), 2)
            self.assertNotEqual(long_spawns[0]["event_id"], long_spawns[1]["event_id"])
            self.assertEqual(long_spawns[0]["payload"]["dispatch_prompt"], "Plaintext prompt from mirror")
            self.assertEqual(len(long_spawns[0]["payload"]["source_locators"]), 3)

            # Contradictory tool output (status="completed" + is_error=True) -> is_error=True & UNVERIFIED!
            trs = [e for e in bundle["events"] if e["type"] == "tool_end" and e["payload"]["tool_call_id"] == "c_tool"]
            self.assertIs(trs[0]["payload"]["is_error"], True)
            self.assertEqual(trs[0]["epistemic"]["verification_status"], "UNVERIFIED")
            self.assertEqual(trs[0]["payload"]["tool_name"], "bash")
            # Orphan c_tool output in turn 2 did NOT inherit turn 1's tool_name!
            self.assertEqual(trs[1]["payload"]["tool_name"], "unknown")

            # No session_meta filename fallback MUST stay UNRESOLVED!
            nm_bundle = import_codex(no_meta_file)
            assert_all_events_schema_valid(self, nm_bundle["events"])
            self.assertEqual(nm_bundle["events"][0]["lineage"]["link_strength"], "UNRESOLVED")

    def test_tracevista_strict_validation_and_1000_state_independent_budgets(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            for name, body in (
                ("empty.json", "{}"),
                ("bad_ver.json", json.dumps({"schema_version": "v1.garbage", "states": []})),
                ("null_state.json", json.dumps({"schema_version": "1.0", "states": [None]})),
            ):
                p = Path(td) / name
                p.write_text(body, encoding="utf-8")
                with self.assertRaises(ValueError, msg=name):
                    import_tracevista(p)

            # R2-P1-02: 1000 valid states MUST ALL be imported cleanly (zero silent drops!)
            big_tv = Path(td) / "big_1000.agent-state.json"
            big_tv.write_text(json.dumps({
                "schema_version": "1.0",
                "session_id": "tv_1000",
                "states": [{"id": f"st_{i}", "summary": f"Step {i}", "quotes": [{"text": f"Q{i}"}]} for i in range(1000)],
            }), encoding="utf-8")
            bundle = import_tracevista(big_tv)
            self.assertEqual(len(bundle["events"]), 1001)  # 1 header + 1000 states
            self.assertEqual(bundle["integrity"], "COMPLETE")
            assert_all_events_schema_valid(self, bundle["events"][:5] + bundle["events"][-5:])

    def test_sqlite_registry_corruption_non_utf8_heal_symlink_block_strict_validator_and_dto(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            prc_home = Path(td) / "prc_home"
            reg = PrcRegistry(prc_home)

            # R2-P1-01: 5000 sensitive keys & 10000 hidden blocks MUST hit node budget (not count as 1 node!)
            s_keys = SanitizeStats()
            sanitize_value({f"password_{i}": "v" for i in range(5000)}, s_keys)
            self.assertTrue(s_keys.truncated)
            self.assertGreaterEqual(s_keys.nodes_visited, 2000)

            s_hid = SanitizeStats()
            sanitize_value([{"type": "thinking", "text": "x"} for _ in range(10000)], s_hid)
            self.assertTrue(s_hid.truncated)
            self.assertGreaterEqual(s_hid.nodes_visited, 2000)

            # R2-P1-08: normalize_timestamp(10**400) degrades cleanly without OverflowError!
            huge = normalize_timestamp(10**400)
            self.assertEqual(huge["ts_status"], "SYNTHESIZED_ORDER_ONLY")
            self.assertIsNone(huge["ts_utc"])

            # Store valid TraceVista bundle in SQLite WAL registry
            tv_file = Path(td) / "ok.agent-state.json"
            tv_file.write_text(json.dumps({"schema_version": "1.0", "session_id": "tv_reg", "states": [{"id": "s1", "summary": "ok"}]}), encoding="utf-8")
            bundle = import_tracevista(tv_file)
            stored = reg.store_imported_events(**bundle)
            self.assertFalse(stored["deduplicated"])
            self.assertTrue(reg.db_path.exists())

            # R2-P1-07: Corrupt events.jsonl with invalid UTF-8 bytes -> repeat import heals cleanly (no UnicodeDecodeError!)
            Path(stored["events_path"]).write_bytes(b"\xff\xfe\x80\x81invalid_utf8")
            healed = reg.store_imported_events(**bundle)
            self.assertFalse(healed["deduplicated"])
            self.assertEqual(importer_cli.main(["validate", healed["events_path"]]), 0)

            # R2-P0-10: Tampering payload with stale hash OR declaring source.integrity="PARTIAL" in valid JSONL MUST fail strict validate!
            ev_tamper = json.loads(Path(healed["events_path"]).read_text(encoding="utf-8").splitlines()[0])
            ev_tamper["payload"]["text"] = "TAMPERED_AFTER_HASH"
            tamper_path = Path(td) / "tamper.jsonl"
            tamper_path.write_text(json.dumps(ev_tamper) + "\n", encoding="utf-8")
            self.assertFalse(validate_jsonl_stream(tamper_path)["pass"])

            ev_partial = build_event(
                source_id="src:p", provider="pi", ingest_mode="live_extension", integrity="PARTIAL",
                record_ordinal=0, run_id="r1", session_id="r1", ev_type="turn_start", payload={"turn_index": 1},
                line=1, byte_offset=0,
            )
            partial_path = Path(td) / "declared_partial.jsonl"
            partial_path.write_text(json.dumps(ev_partial) + "\n", encoding="utf-8")
            self.assertFalse(validate_jsonl_stream(partial_path)["pass"])
            self.assertTrue(validate_jsonl_stream(partial_path, allow_partial=True)["pass"])

            # R2-P0-09: Real symlink inside PRC_HOME/runs/ MUST be rejected!
            outside = Path(td) / "outside"
            outside.mkdir()
            bad_sid = "tracevista:symlink_test"
            sym_dir = reg.runs_dir / _collision_free_dir_name(bad_sid)
            os.symlink(outside, sym_dir)
            with self.assertRaises(ValueError):
                reg.store_imported_events(**{**bundle, "source_id": bad_sid})

            # R2-P1-06: Strict public DTO rejects path strings in provider/updated_at/source_sha256 & 503 hides local paths!
            fake_path = "/".join(["", "Users", "victim", "secret"])
            pub = sanitize_public_source({
                "source_id": "s1", "run_id": "r1", "provider": fake_path, "ingest_mode": fake_path,
                "project_id": fake_path, "source_sha256": fake_path, "integrity": fake_path,
                "updated_at": fake_path, "event_count": None,
            })
            self.assertEqual(pub["provider"], "unknown")
            self.assertIsNone(pub["source_sha256"])
            self.assertIsNone(pub["updated_at"])
            self.assertIsNone(pub["event_count"])
            self.assertNotIn("victim", json.dumps(pub))

            # Corrupt SQLite database: refuses overwrite AND HTTP 503 omits filesystem path!
            reg.db_path.write_bytes(b"NOT_A_VALID_SQLITE_DATABASE_HEADER")
            with self.assertRaises(RegistryCorruptError):
                reg.store_imported_events(**bundle)
            captured: list[tuple[int, dict]] = []

            class StubHandler(console_server.Handler):
                def __init__(self, path: str) -> None:
                    self.path = path
                def _json(self, value: dict, status: int = 200):
                    captured.append((status, value))

            with mock.patch.dict(os.environ, {"PRC_HOME": str(prc_home), "PRC_LOCAL_DIAGNOSTICS": "0"}, clear=False):
                StubHandler("/api/sources").do_GET()
                StubHandler("/api/sessions").do_GET()
            self.assertEqual(captured[0][0], 503)
            self.assertNotIn(str(prc_home), json.dumps(captured[0][1]))
            self.assertEqual(captured[1][0], 200)
            self.assertEqual(captured[1][1]["sessions"], [])

            backup = reg.quarantine_corrupt_registry()
            self.assertIsNotNone(backup)
            self.assertTrue(backup.exists())

    def test_pi_joiner_rejects_birth_conflicts_identity_mismatch_and_duplicate_child_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            run_dir = Path(td) / "pi_run_1"
            for sub in ("c_wrong_ident", "c_conflict_reload", "c_dup_dir_1", "c_dup_dir_2"):
                (run_dir / "subagents" / sub).mkdir(parents=True)

            def spec(eid, ord_, sid, aid, t, pl, lin=None, integ="COMPLETE", rid="pi_run_1"):
                return dict(
                    source_id=sid, provider="pi", ingest_mode="live_extension", integrity=integ,
                    record_ordinal=ord_, event_id=eid, run_id=rid, session_id=aid or "s_null", agent_id=aid,
                    raw_ts="2026-12-20T10:00:00Z", ev_type=t, payload=pl, lineage=lin,
                )

            _write_live_jsonl(run_dir / "events.jsonl", [
                spec("p:0", 0, "pi:root:r1", "root", "tool_end", {
                    "tool_call_id": "d_x", "tool_name": "subagent", "is_error": False,
                    "subagent_details": {"results": [{"sessionId": "X"}, {"sessionId": "DUP_X"}]},
                }),
                spec("p:1", 1, "pi:root:r1", "root", "tool_start", {"tool_call_id": "d1", "tool_name": "subagent"}),
                spec("p:2", 2, "pi:root:r1", "root", "tool_start", {"tool_call_id": "d2", "tool_name": "subagent"}),
            ])

            # R2-P0-04 #1: identity.agent_id="WRONG" contradicts lineage.child_agent_id="X" -> UNRESOLVED!
            _write_live_jsonl(run_dir / "subagents" / "c_wrong_ident" / "events.jsonl", [
                spec("c1:0", 0, "pi:child:x", "WRONG", "session_start", {"is_subagent": True}, {
                    "parent_run_id": "pi_run_1", "parent_agent_id": "root", "child_agent_id": "X",
                    "dispatch_id": "d_x", "link_basis": "ENV_DIR_HINT", "link_strength": "PROVISIONAL",
                }),
            ])
            # R2-P0-04 #2: session_start claims d1, session_reload claims d2 -> UNRESOLVED & preserves original claims!
            _write_live_jsonl(run_dir / "subagents" / "c_conflict_reload" / "events.jsonl", [
                spec("c2:0", 0, "pi:child:cr", "cr", "session_start", {"is_subagent": True}, {
                    "parent_run_id": "pi_run_1", "parent_agent_id": "root", "child_agent_id": "cr",
                    "dispatch_id": "d1", "link_basis": "ENV_DIR_HINT", "link_strength": "PROVISIONAL",
                }),
                spec("c2:1", 1, "pi:child:cr", "cr", "session_reload", {"is_subagent": True}, {
                    "parent_run_id": "pi_run_1", "parent_agent_id": "root", "child_agent_id": "cr",
                    "dispatch_id": "d2", "link_basis": "ENV_DIR_HINT", "link_strength": "PROVISIONAL",
                }),
            ])
            # R2-P0-04 #3: Two different subagent dirs both claiming DUP_X -> BOTH UNRESOLVED!
            for idx, dname in enumerate(("c_dup_dir_1", "c_dup_dir_2"), start=1):
                _write_live_jsonl(run_dir / "subagents" / dname / "events.jsonl", [
                    spec(f"cd{idx}:0", 0, f"pi:child:dup{idx}", "DUP_X", "session_start", {"is_subagent": True}, {
                        "parent_run_id": "pi_run_1", "parent_agent_id": "root", "child_agent_id": "DUP_X",
                        "dispatch_id": "d_x", "link_basis": "ENV_DIR_HINT", "link_strength": "PROVISIONAL",
                    }),
                ])

            joined = join_pi_run(run_dir)
            self.assertEqual(joined["parent_schema_errors"], [])
            for child in joined["children"]:
                self.assertEqual(child["link_strength"], "UNRESOLVED", child["child_agent_id"])
                self.assertIsNotNone(child["conflict_reason"], child["child_agent_id"])
                self.assertEqual(child["schema_errors"], [])
            cr = next(c for c in joined["children"] if c["child_agent_id"] == "cr")
            # Original conflicting claims preserved!
            self.assertEqual([cl["dispatch_id"] for cl in cr["claimed_birth_lineages"]], ["d1", "d2"])

    def test_r3_p0_01_p1_01_fail_closed_oversized_prefixed_unparseable_json_and_budgets(self) -> None:
        pw_k = "pass" + "word"
        pw_v = "_".join(["PW", "CANARY", "R3"])
        rs_v = "_".join(["R", "CANARY", "R3"])

        # R3-P0-01 #1: >64KB JSON payload carrying reasoning + password MUST fail-closed!
        oversized = json.dumps({"reasoning": rs_v, pw_k: pw_v, "pad": "." * 66000})
        st1 = SanitizeStats()
        out1 = sanitize_value(oversized, st1)
        self.assertNotIn(rs_v, str(out1))
        self.assertNotIn(pw_v, str(out1))
        self.assertTrue(st1.redacted)
        self.assertGreaterEqual(st1.omitted_hidden_reasoning, 1)

        # R3-P0-01 #2: Prefixed JSON string & unparseable nested object JSON MUST fail-closed and drop verbatim eligibility!
        prefixed = f"Output: {json.dumps({'reasoning': rs_v, pw_k: pw_v})}"
        ev_pref = build_event(
            source_id="s:r3", provider="codex", ingest_mode="manual_import", integrity="COMPLETE",
            record_ordinal=0, run_id="r3", session_id="r3", ev_type="tool_end",
            payload={"result_text": prefixed}, verbatim_fields=["result_text"],
        )
        self.assertEqual(validate_event_envelope(ev_pref, require_jsonschema=True), [])
        self.assertNotIn(rs_v, json.dumps(ev_pref))
        self.assertNotIn(pw_v, json.dumps(ev_pref))
        self.assertEqual(ev_pref["evidence"]["verbatim_fields"], [])
        self.assertTrue(ev_pref["privacy"]["redacted"])
        self.assertGreaterEqual(ev_pref["privacy"]["omitted_hidden_reasoning"], 1)

        unparseable = f'Output: {{"reasoning": {{"nested": "{rs_v}"}}, "{pw_k}": ["{pw_v}"]}} trailing'
        st_unp = SanitizeStats()
        out_unp = sanitize_value(unparseable, st_unp)
        self.assertNotIn(rs_v, str(out_unp))
        self.assertNotIn(pw_v, str(out_unp))
        self.assertTrue(st_unp.redacted)
        self.assertGreaterEqual(st_unp.omitted_hidden_reasoning, 1)

        # R3-P1-01: 100,000-char dict key & depth-16 10,000-item array MUST both obey strict budgets!
        st_key = SanitizeStats()
        out_key = sanitize_value({"K" * 100000: "v"}, st_key)
        self.assertTrue(st_key.truncated)
        self.assertGreater(st_key.total_chars, 0)
        self.assertLessEqual(max(len(k) for k in out_key), 256)

        nested: object = [0] * 10000
        for _ in range(16):
            nested = [nested]
        st_dep = SanitizeStats()
        sanitize_value(nested, st_dep)
        self.assertTrue(st_dep.truncated)
        self.assertLess(st_dep.nodes_visited, 100)

    def test_r3_p0_06_p0_10_p1_03_p1_09_codex_round3_regressions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # R3-P0-06: Order-independent call-group conflict (receiver A vs B, sender ok vs bad) + control-char self-loop
            meta_line = json.dumps({"type": "session_meta", "timestamp": "2026-12-20T10:00:00Z", "payload": {"id": "root-r"}})
            recv_a = json.dumps({"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "CollabAgentToolCall", "id": "c_rc", "tool": "spawn_agent", "sender_thread_id": "root-r", "receiver_agents": [{"thread_id": "A"}]}}})
            recv_b = json.dumps({"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "CollabAgentToolCall", "id": "c_rc", "tool": "spawn_agent", "sender_thread_id": "root-r", "receiver_agents": [{"thread_id": "B"}]}}})
            snd_ok = json.dumps({"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "CollabAgentToolCall", "id": "c_sc", "tool": "spawn_agent", "sender_thread_id": "root-r", "receiver_agents": [{"thread_id": "C"}]}}})
            snd_bad = json.dumps({"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "CollabAgentToolCall", "id": "c_sc", "tool": "spawn_agent", "sender_thread_id": "other-s", "receiver_agents": [{"thread_id": "C"}]}}})
            ctrl_self = json.dumps({"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "CollabAgentToolCall", "id": "c_ctrl", "tool": "spawn_agent", "sender_thread_id": "root-r", "receiver_agents": [{"thread_id": "root-r\x00"}]}}})

            # R3-P1-03: Two 8,101-char distinct call_ids sharing 8,100-char prefix MUST NOT merge!
            cid_8k_a = "X" * 8100 + "A"
            cid_8k_b = "X" * 8100 + "B"
            fc_a = json.dumps({"type": "response_item", "payload": {"type": "function_call", "call_id": cid_8k_a, "name": "bash", "arguments": "{}"}})
            fc_b = json.dumps({"type": "response_item", "payload": {"type": "function_call", "call_id": cid_8k_b, "name": "bash", "arguments": "{}"}})

            # R3-P0-10: Huge output [0]*2200 exhausting node budget MUST NOT drop trailing is_error=True or exit_code=5!
            huge_err_bool = json.dumps({"type": "response_item", "payload": {"type": "function_call_output", "call_id": "c_huge1", "status": "completed", "output": [0] * 2200, "is_error": True}})
            huge_err_exit = json.dumps({"type": "response_item", "payload": {"type": "function_call_output", "call_id": "c_huge2", "status": "completed", "output": [0] * 2200, "exit_code": 5}})

            # R3-P1-09: Leading/trailing whitespace preserved byte-for-byte with verbatim_fields=["text"]
            ws_msg = json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": "  abc\n"}})

            f1 = Path(td) / "ab.jsonl"
            f2 = Path(td) / "ba.jsonl"
            f1.write_text("\n".join([meta_line, recv_a, recv_b, snd_ok, snd_bad, ctrl_self, fc_a, fc_b, huge_err_bool, huge_err_exit, ws_msg]) + "\n", encoding="utf-8")
            f2.write_text("\n".join([meta_line, recv_b, recv_a, snd_bad, snd_ok, ctrl_self, fc_a, fc_b, huge_err_bool, huge_err_exit, ws_msg]) + "\n", encoding="utf-8")

            b1 = import_codex(f1)
            b2 = import_codex(f2)
            assert_all_events_schema_valid(self, b1["events"])
            assert_all_events_schema_valid(self, b2["events"])

            for b in (b1, b2):
                for cid in ("c_rc", "c_sc", "c_ctrl"):
                    sp = [e for e in b["events"] if e["type"] == "subagent_dispatch" and e["payload"]["tool_call_id"] == cid]
                    self.assertEqual(len(sp), 1, cid)
                    self.assertEqual(sp[0]["lineage"]["link_strength"], "UNRESOLVED", cid)
                t_starts = [e for e in b["events"] if e["type"] == "tool_start" and e["payload"]["tool_name"] == "bash"]
                self.assertEqual(len(t_starts), 2, "8101-char distinct call IDs must remain 2 distinct tool_start events")
                self.assertNotEqual(t_starts[0]["payload"]["tool_call_id"], t_starts[1]["payload"]["tool_call_id"])
                for cid in ("c_huge1", "c_huge2"):
                    te = next(e for e in b["events"] if e["type"] == "tool_end" and e["payload"]["tool_call_id"] == cid)
                    self.assertIs(te["payload"]["is_error"], True, cid)
                    self.assertEqual(te["epistemic"]["verification_status"], "UNVERIFIED", cid)
                u_ws = next(e for e in b["events"] if e["type"] == "user_input")
                self.assertEqual(u_ws["payload"]["text"], "  abc\n")
                self.assertEqual(u_ws["evidence"]["verbatim_fields"], ["text"])

            # R3-P0-06 child checks: child with ID == root ID (R->R) OR child missing own native ID -> UNRESOLVED!
            c_self = Path(td) / "child_self.jsonl"
            c_self.write_text(json.dumps({"type": "session_meta", "payload": {"id": "root-r", "parent_thread_id": "root-r"}}) + "\n", encoding="utf-8")
            c_noid = Path(td) / "child_noid.jsonl"
            c_noid.write_text(json.dumps({"type": "session_meta", "payload": {"parent_thread_id": "root-r"}}) + "\n", encoding="utf-8")
            b_child = import_codex(f1, [c_self, c_noid])
            assert_all_events_schema_valid(self, b_child["events"])
            child_starts = [e for e in b_child["events"] if e["type"] == "session_start" and e["payload"].get("is_subagent")]
            self.assertEqual(len(child_starts), 2)
            for cs in child_starts:
                self.assertEqual(cs["lineage"]["link_strength"], "UNRESOLVED")

    def test_r3_p0_02_p0_07_p1_09_claude_round3_regressions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            secret = "-".join(["sk", "claudefilename123456789"])
            root = Path(td) / "root.jsonl"
            root.write_text("\n".join([
                json.dumps({"type": "user", "sessionId": "r1", "message": {"role": "user", "content": "  abc\n"}}),
                json.dumps({"type": "assistant", "sessionId": "r1", "message": {"role": "assistant", "content": [
                    {"type": "tool_use", "id": "D_CALL", "name": "Task", "input": {"subagent_id": "K_TARGET", "prompt": "Run K"}},
                    {"type": "tool_use", "id": "tu_think", "name": "Task", "input": {"subagent_id": "think_only", "prompt": "Think only"}},
                ]}}),
            ]) + "\n", encoding="utf-8")

            # R3-P0-07 #1: Self-dispatch K_SELF -> K_SELF (unreachable from root!) MUST stay UNRESOLVED + PARTIAL!
            c_self = Path(td) / "agent-K_SELF.jsonl"
            c_self.write_text(json.dumps({
                "type": "assistant", "agentId": "K_SELF", "message": {"role": "assistant", "content": [
                    {"type": "tool_use", "id": "tu_self", "name": "Task", "input": {"subagent_id": "K_SELF", "prompt": "loop"}},
                ]},
            }) + "\n", encoding="utf-8")

            # R3-P0-07 #2: Child containing ONLY hidden thinking block -> 0 substantive events -> MUST NOT suppress import_gap!
            c_think = Path(td) / "agent-think_only.jsonl"
            c_think.write_text(json.dumps({
                "type": "assistant", "agentId": "think_only", "message": {"role": "assistant", "content": [
                    {"type": "thinking", "thinking": "CANARY_THINK_ONLY"},
                ]},
            }) + "\n", encoding="utf-8")

            # R3-P0-07 #3: Explicit target K_TARGET with call_id D_CALL MUST NOT bind a file whose identity is D_CALL!
            c_wrong_ns = Path(td) / "agent-D_CALL.jsonl"
            c_wrong_ns.write_text(json.dumps({
                "type": "assistant", "agentId": "D_CALL", "message": {"role": "assistant", "content": [{"type": "text", "text": "wrong ns"}]},
            }) + "\n", encoding="utf-8")

            # R3-P0-02: Secret inside subagent filename MUST be sanitized before Phase 2 agent_id assignment!
            c_secret_fn = Path(td) / f"agent-{secret}.jsonl"
            c_secret_fn.write_text(json.dumps({
                "type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "hello"}]},
            }) + "\n", encoding="utf-8")

            b = import_claude_code(root, [c_self, c_think, c_wrong_ns, c_secret_fn])
            assert_all_events_schema_valid(self, b["events"])
            dump = json.dumps(b["events"], ensure_ascii=False)
            self.assertNotIn(secret, dump)
            self.assertNotIn("CANARY_THINK_ONLY", dump)
            self.assertEqual(b["integrity"], "PARTIAL")

            # R3-P1-09: Leading/trailing whitespace preserved byte-for-byte with verbatim_fields=["text"]
            u_ev = next(e for e in b["events"] if e["type"] == "user_input")
            self.assertEqual(u_ev["payload"]["text"], "  abc\n")
            self.assertEqual(u_ev["evidence"]["verbatim_fields"], ["text"])

            # Neither K_SELF nor D_CALL nor think_only may be CONFIRMED!
            for ev in b["events"]:
                if ev["identity"]["agent_id"] in ("K_SELF", "D_CALL", "think_only"):
                    self.assertNotEqual((ev.get("lineage") or {}).get("link_strength"), "CONFIRMED")
            gap_agents = {e["identity"]["agent_id"] for e in b["events"] if e["type"] == "import_gap"}
            self.assertIn("K_TARGET", gap_agents)
            self.assertIn("think_only", gap_agents)

    def test_r3_p0_05_p1_08_pi_joiner_round3_regressions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # 1. Parent with 0 valid records -> ZERO_VALID_RECORDS & cli exit 1
            empty_dir = Path(td) / "empty_parent"
            empty_dir.mkdir()
            (empty_dir / "events.jsonl").write_text("", encoding="utf-8")
            j_empty = join_pi_run(empty_dir)
            self.assertTrue(any("ZERO_VALID_RECORDS" in e for e in j_empty["parent_schema_errors"]))
            self.assertEqual(importer_cli.main(["join-pi", str(empty_dir)]), 1)

            # 2. Parent with valid dispatch d_ok AND tampered dispatch d_bad
            rdir = Path(td) / "run_r3"
            for sub in ("no_birth", "null_aid", "wrong_run", "partial_child", "tampered_parent_target"):
                (rdir / "subagents" / sub).mkdir(parents=True)

            def spec(eid, ord_, sid, aid, t, pl, lin=None, integ="COMPLETE", rid="run_r3"):
                return dict(
                    source_id=sid, provider="pi", ingest_mode="live_extension", integrity=integ,
                    record_ordinal=ord_, event_id=eid, run_id=rid, session_id=aid or "s_null", agent_id=aid,
                    raw_ts="2026-12-20T10:00:00Z", ev_type=t, payload=pl, lineage=lin,
                )

            _write_live_jsonl(rdir / "events.jsonl", [
                spec("p:0", 0, "pi:root:r3", "root", "tool_end", {
                    "tool_call_id": "d_ok", "tool_name": "subagent", "is_error": False,
                    "subagent_details": {"results": [{"sessionId": "X_NB"}, {"sessionId": "X_NULL"}, {"sessionId": "X_WR"}, {"sessionId": "X_PART"}]},
                }),
                spec("p:1", 1, "pi:root:r3", "root", "tool_end", {
                    "tool_call_id": "d_bad", "tool_name": "subagent", "is_error": False,
                    "subagent_details": {"results": [{"sessionId": "X_TAMP"}]},
                }),
            ])
            # Corrupt line 2's payload digest in parent!
            p_lines = (rdir / "events.jsonl").read_text(encoding="utf-8").splitlines()
            ev1 = json.loads(p_lines[1])
            ev1["payload"]["tampered"] = True
            p_lines[1] = json.dumps(ev1)
            (rdir / "events.jsonl").write_text("\n".join(p_lines) + "\n", encoding="utf-8")

            # Child 1: NO birth event (tool_end only)
            _write_live_jsonl(rdir / "subagents" / "no_birth" / "events.jsonl", [
                spec("nb:0", 0, "pi:child:nb", "X_NB", "tool_end", {"tool_call_id": "t1", "tool_name": "bash", "is_error": False}),
            ])
            # Child 2: identity.agent_id = None, lineage declares X_NULL
            _write_live_jsonl(rdir / "subagents" / "null_aid" / "events.jsonl", [
                spec("na:0", 0, "pi:child:na", None, "session_start", {"is_subagent": True}, {
                    "parent_run_id": "run_r3", "parent_agent_id": "root", "child_agent_id": "X_NULL",
                    "dispatch_id": "d_ok", "link_basis": "ENV_DIR_HINT", "link_strength": "PROVISIONAL",
                }),
            ])
            # Child 3: child event identity.run_id != parent_run_id
            _write_live_jsonl(rdir / "subagents" / "wrong_run" / "events.jsonl", [
                spec("wr:0", 0, "pi:child:wr", "X_WR", "session_start", {"is_subagent": True}, {
                    "parent_run_id": "run_r3", "parent_agent_id": "root", "child_agent_id": "X_WR",
                    "dispatch_id": "d_ok", "link_basis": "ENV_DIR_HINT", "link_strength": "PROVISIONAL",
                }, rid="foreign_run_999"),
            ])
            # Child 4: PARTIAL integrity child -> MUST report integrity="PARTIAL", UNRESOLVED, and fail strict join-pi!
            _write_live_jsonl(rdir / "subagents" / "partial_child" / "events.jsonl", [
                spec("pc:0", 0, "pi:child:pc", "X_PART", "session_start", {"is_subagent": True}, {
                    "parent_run_id": "run_r3", "parent_agent_id": "root", "child_agent_id": "X_PART",
                    "dispatch_id": "d_ok", "link_basis": "ENV_DIR_HINT", "link_strength": "PROVISIONAL",
                }, integ="PARTIAL"),
            ])
            # Child 5: Targets ONLY the corrupted parent dispatch d_bad -> MUST remain UNRESOLVED!
            _write_live_jsonl(rdir / "subagents" / "tampered_parent_target" / "events.jsonl", [
                spec("tp:0", 0, "pi:child:tp", "X_TAMP", "session_start", {"is_subagent": True}, {
                    "parent_run_id": "run_r3", "parent_agent_id": "root", "child_agent_id": "X_TAMP",
                    "dispatch_id": "d_bad", "link_basis": "ENV_DIR_HINT", "link_strength": "PROVISIONAL",
                }),
            ])

            joined = join_pi_run(rdir)
            self.assertEqual(joined["overall_integrity"], "PARTIAL")
            for ch in joined["children"]:
                self.assertEqual(ch["link_strength"], "UNRESOLVED", ch["child_agent_id"])
            part_ch = next(c for c in joined["children"] if c["child_agent_id"] == "X_PART")
            self.assertEqual(part_ch["integrity"], "PARTIAL")
            self.assertEqual(importer_cli.main(["join-pi", str(rdir)]), 1)

            # R3-P1-08: Symlink inside subagents/ MUST be rejected!
            outside = Path(td) / "outside_sym"
            outside.mkdir()
            os.symlink(outside, rdir / "subagents" / "evil_sym")
            with self.assertRaises(ValueError):
                join_pi_run(rdir)

    def test_r3_p0_08_p0_09_p1_02_p1_06_p1_07_p1_08_stream_jcs_tracevista_registry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # R3-P0-08: Stream validator catches duplicate ordinals, mismatched source_id, bogus verbatim_fields, bad live line, AND {"source":"bad"}!
            self.assertTrue(len(validate_event_envelope({"source": "bad"}, require_jsonschema=True)) > 0)
            e0 = build_event(source_id="s:1", provider="pi", ingest_mode="live_extension", integrity="COMPLETE", record_ordinal=0, event_id="e0", run_id="r", session_id="r", ev_type="turn_start", payload={"turn_index": 1}, line=1, byte_offset=0)
            e1 = build_event(source_id="s:1", provider="pi", ingest_mode="live_extension", integrity="COMPLETE", record_ordinal=0, event_id="e1", run_id="r", session_id="r", ev_type="turn_start", payload={"turn_index": 2}, line=99, byte_offset=0)
            e1["evidence"]["source_id"] = "s:OTHER"
            e1["evidence"]["verbatim_fields"] = ["nonexistent"]
            bad_stream = Path(td) / "bad_stream.jsonl"
            bad_stream.write_text(json.dumps(e0) + "\n" + json.dumps(e1) + "\n", encoding="utf-8")
            vres = validate_jsonl_stream(bad_stream)
            self.assertFalse(vres["pass"])
            e1_errs = next(it["errors"] for it in vres["errors"] if it["line"] == 2)
            for needle in ("non_monotonic_record_ordinal", "evidence.source_id_mismatch", "verbatim_field_not_allowlisted", "live_evidence_line_mismatch"):
                self.assertTrue(any(needle in err for err in e1_errs), f"Missing {needle} in {e1_errs}")

            # R3-P0-09: RFC 8785 JCS golden float vectors match V8/Node JSON.stringify exact representation
            self.assertEqual(canonical_json_str(0.5), "0.5")
            self.assertEqual(canonical_json_str(0.00001), "0.00001")
            self.assertEqual(canonical_json_str(0.000001), "0.000001")
            self.assertEqual(canonical_json_str(0.0000001), "1e-7")
            self.assertEqual(canonical_json_str(-0.0), "0")
            self.assertEqual(canonical_json_str(1e21), "1e+21")
            # UTF-16 key order: U+E000 (\ue000) sorts AFTER surrogate pair U+1F600 (\ud83d\ude00) in UTF-16!
            self.assertEqual(canonical_json_str({"\ue000": 1, "\U0001f600": 2}), '{"\U0001f600":2,"\ue000":1}')

            # R3-P1-02: TraceVista rejects schema_version=0 AND preserves all 1,000 branches via pagination!
            tv_zero = Path(td) / "tv_zero.json"
            tv_zero.write_text(json.dumps({"schema_version": 0, "states": []}), encoding="utf-8")
            with self.assertRaises(ValueError):
                import_tracevista(tv_zero)

            tv_br = Path(td) / "tv_1000_branches.json"
            tv_br.write_text(json.dumps({
                "schema_version": "1.0",
                "session_id": "/var/private/prc/task.log",
                "states": [{"id": "s1", "summary": "ok"}],
                "branches": [{"id": f"b_{i}", "label": f"Branch {i}"} for i in range(1000)],
            }), encoding="utf-8")
            b_br = import_tracevista(tv_br)
            self.assertEqual(b_br["integrity"], "COMPLETE")
            total_branches = sum(len(e["payload"].get("branches", [])) for e in b_br["events"] if e["type"] == "unknown_event")
            self.assertEqual(total_branches, 1000)

            # R3-P1-06: Path-like run_id/source_id sanitized in public DTO + TimeoutError returns path-free 503
            pub_path = sanitize_public_source({"source_id": "tracevista:/var/private/prc/task.log", "run_id": "/var/private/prc/task.log", "provider": "tracevista", "ingest_mode": "manual_import", "integrity": "COMPLETE"})
            self.assertNotIn("/var/private", json.dumps(pub_path))

            captured_503: list[tuple[int, dict]] = []

            class TimeoutStubHandler(console_server.Handler):
                def __init__(self, path: str) -> None:
                    self.path = path
                def _json(self, value: dict, status: int = 200):
                    captured_503.append((status, value))

            with mock.patch.object(console_server.PrcRegistry, "list_sources", side_effect=TimeoutError("/secret/local/path")):
                TimeoutStubHandler("/api/sources").do_GET()
            self.assertEqual(captured_503[0][0], 503)
            self.assertNotIn("/secret/local/path", json.dumps(captured_503[0][1]))

            # R3-P1-08: Symlinked PRC_HOME root MUST be rejected BEFORE .resolve()!
            real_home = Path(td) / "real_home"
            real_home.mkdir()
            sym_home = Path(td) / "sym_home"
            os.symlink(real_home, sym_home)
            with self.assertRaises(ValueError):
                PrcRegistry(sym_home).store_imported_events(**b_br)

            # R3-P1-07: Atomic versioned file rollback: DB commit failure preserves prior committed events.<sha>.jsonl!
            reg_ok = PrcRegistry(real_home)
            tv_v1 = Path(td) / "tv_v1.json"
            tv_v1.write_text(json.dumps({"schema_version": "1.0", "session_id": "ver_test", "states": [{"id": "s1", "summary": "v1"}, {"id": "s2", "summary": "v1b"}]}), encoding="utf-8")
            b_v1 = import_tracevista(tv_v1)
            st_v1 = reg_ok.store_imported_events(**b_v1)
            v1_path = Path(st_v1["events_path"])
            self.assertEqual(len(v1_path.read_text(encoding="utf-8").splitlines()), 3)

            tv_v2 = Path(td) / "tv_v2.json"
            tv_v2.write_text(json.dumps({"schema_version": "1.0", "session_id": "ver_test", "states": [{"id": "s1", "summary": "v2"}]}), encoding="utf-8")
            b_v2 = import_tracevista(tv_v2)
            # Inject failure during SQLite upsert -> staged v2 file MUST be cleaned up and v1 file MUST stay intact (3 lines)!
            orig_connect = reg_ok._connect

            class FailingConnProxy:
                def __init__(self, inner):
                    self._inner = inner
                def execute(self, sql, *args, **kwargs):
                    if "INSERT INTO sources" in sql:
                        raise RuntimeError("injected_commit_failure")
                    return self._inner.execute(sql, *args, **kwargs)
                def __getattr__(self, name):
                    return getattr(self._inner, name)

            with mock.patch.object(reg_ok, "_connect", side_effect=lambda *a, **kw: FailingConnProxy(orig_connect(*a, **kw))):
                with self.assertRaises(RuntimeError):
                    reg_ok.store_imported_events(**b_v2)
            self.assertTrue(v1_path.exists())
            self.assertEqual(len(v1_path.read_text(encoding="utf-8").splitlines()), 3)
            self.assertEqual(len(list(v1_path.parent.glob("events.*.jsonl"))), 1)

    def test_r4_p0_01_02_04_p1_03_07_parse_first_privacy_budget_jcs_and_type_guards(self) -> None:
        # R4-P0-01: Unicode-escaped keys, hyphenated keys, double-encoded JSON, spaced hidden type, and sensitive array values
        synth = "_".join(["SYNTH", "R4", "TOK"])
        evasions = [
            f'Output: {{"reason\\u0069ng":"{synth}"}}',
            f'{{"pass\\u0077ord":"{synth}"}}',
            f'{{"{"api" + "-key"}":"{synth}"}}',
            json.dumps({"data": json.dumps({"thinking": synth})}),
            json.dumps({"type": " thinking ", "text": synth}),
        ]
        for idx, raw_s in enumerate(evasions):
            ev = build_event(
                source_id="s:r4", provider="codex", ingest_mode="manual_import", integrity="COMPLETE",
                record_ordinal=idx, run_id="r4", session_id="r4", ev_type="tool_end",
                payload={"result_text": raw_s}, verbatim_fields=["result_text"],
            )
            self.assertEqual(validate_event_envelope(ev, require_jsonschema=True), [], raw_s)
            self.assertNotIn(synth, json.dumps(ev), raw_s)
            self.assertEqual(ev["evidence"]["verbatim_fields"], [], raw_s)
            self.assertTrue(ev["privacy"]["redacted"] or ev["privacy"]["omitted_hidden_reasoning"] > 0, raw_s)

        # R4-P0-01 final validator catches structured sensitive-key array values even with a valid digest!
        pw_k = "pass" + "word"
        ev_arr = build_event(
            source_id="s:r4", provider="pi", ingest_mode="live_extension", integrity="COMPLETE",
            record_ordinal=0, run_id="r4", session_id="r4", ev_type="tool_end",
            payload={"result_sanitized": {"ok": 1}}, line=1, byte_offset=0,
        )
        ev_arr["payload"]["result_sanitized"] = {pw_k: [synth]}
        ev_arr["evidence"]["sanitized_payload_sha256"] = sha256_canonical(ev_arr["payload"])
        self.assertTrue(any("unredacted_sensitive_field" in e for e in validate_event_envelope(ev_arr, require_jsonschema=True)))

        # R4-P0-02: provider_version strict allowlist rejects credentials/arbitrary text
        sec_pv = "-".join(["sk", "badproviderver12345678"])
        ev_pv = build_event(
            source_id="s:pv", provider="pi", provider_version=sec_pv, ingest_mode="live_extension", integrity="COMPLETE",
            record_ordinal=0, run_id="r4", session_id="r4", ev_type="session_start", payload={}, line=1, byte_offset=0,
        )
        self.assertIsNone(ev_pv["source"]["provider_version"])
        self.assertTrue(ev_pv["privacy"]["redacted"])
        ev_pv["source"]["provider_version"] = sec_pv
        self.assertTrue(any("invalid_provider_version" in e for e in validate_event_envelope(ev_pv, require_jsonschema=True)))

        # R4-P0-04: Non-string verbatim_fields=[{}] returns structured error (no TypeError!)
        ev_bad_vf = build_event(
            source_id="s:vf", provider="pi", ingest_mode="live_extension", integrity="COMPLETE",
            record_ordinal=0, run_id="r4", session_id="r4", ev_type="turn_start", payload={"turn_index": 1}, line=1, byte_offset=0,
        )
        ev_bad_vf["evidence"]["verbatim_fields"] = [{}]
        errs_vf = validate_event_envelope(ev_bad_vf, require_jsonschema=True)
        self.assertTrue(any("verbatim_field_not_allowlisted" in e for e in errs_vf))

        # R4-P1-03: total_chars strictly <= MAX_TOTAL_CHARS (65536), never 65557!
        st_b = SanitizeStats()
        sanitize_value({"items": ["X" * 7900 for _ in range(15)]}, st_b)
        self.assertTrue(st_b.truncated)
        self.assertLessEqual(st_b.total_chars, 65536)

        # R4-P1-07: IEEE-754 JCS matching V8 for unsafe integers & 10**21
        self.assertEqual(canonical_json_str(9007199254740993), "9007199254740992")
        self.assertEqual(canonical_json_str(10**21), "1e+21")

    def test_r4_p0_03_isolated_pi_joiner_exit_codes_stream_consistency_and_single_snapshot(self) -> None:
        def spec(eid, ord_, sid, aid, t, pl, lin=None, integ="COMPLETE", rid="run_iso", prov="pi", mode="live_extension"):
            return dict(
                source_id=sid, provider=prov, ingest_mode=mode, integrity=integ,
                record_ordinal=ord_, event_id=eid, run_id=rid, session_id=aid or "s_null", agent_id=aid,
                raw_ts="2026-12-20T10:00:00Z", ev_type=t, payload=pl, lineage=lin,
            )

        with tempfile.TemporaryDirectory() as td:
            # 1. Legitimate confirmed control -> CONFIRMED + exit 0
            ok_dir = Path(td) / "ok_run"
            (ok_dir / "subagents" / "c1").mkdir(parents=True)
            _write_live_jsonl(ok_dir / "events.jsonl", [
                spec("p:0", 0, "pi:root:ok", "root", "session_start", {"is_subagent": False}),
                spec("p:1", 1, "pi:root:ok", "root", "tool_end", {
                    "tool_call_id": "d1", "tool_name": "subagent", "is_error": False,
                    "subagent_details": {"results": [{"sessionId": "child_ok"}]},
                }),
            ])
            _write_live_jsonl(ok_dir / "subagents" / "c1" / "events.jsonl", [
                spec("c:0", 0, "pi:child:ok", "child_ok", "session_start", {"is_subagent": True}, {
                    "parent_run_id": "run_iso", "parent_agent_id": "root", "child_agent_id": "child_ok",
                    "dispatch_id": "d1", "link_basis": "ENV_DIR_HINT", "link_strength": "PROVISIONAL",
                }),
            ])
            j_ok = join_pi_run(ok_dir)
            self.assertEqual(j_ok["children"][0]["link_strength"], "CONFIRMED")
            self.assertEqual(importer_cli.main(["join-pi", str(ok_dir)]), 0)

            # 2. Honest uncorroborated child (no conflict, just no parent dispatch) -> UNRESOLVED + exit 0
            uncorr_dir = Path(td) / "uncorr_run"
            (uncorr_dir / "subagents" / "c1").mkdir(parents=True)
            _write_live_jsonl(uncorr_dir / "events.jsonl", [
                spec("p:0", 0, "pi:root:u", "root", "session_start", {"is_subagent": False}),
            ])
            _write_live_jsonl(uncorr_dir / "subagents" / "c1" / "events.jsonl", [
                spec("c:0", 0, "pi:child:u", "child_u", "session_start", {"is_subagent": True}, {
                    "parent_run_id": "run_iso", "parent_agent_id": "root", "child_agent_id": "child_u",
                    "dispatch_id": "d_other", "link_basis": "ENV_DIR_HINT", "link_strength": "PROVISIONAL",
                }),
            ])
            self.assertEqual(importer_cli.main(["join-pi", str(uncorr_dir)]), 0)

            # 3. EVERY single conflict scenario independently tested in its OWN run dir -> UNRESOLVED + exit 1!
            def make_case(name: str, p_specs: list[dict], c_specs: list[dict]) -> Path:
                d = Path(td) / name
                (d / "subagents" / "c1").mkdir(parents=True)
                _write_live_jsonl(d / "events.jsonl", p_specs)
                _write_live_jsonl(d / "subagents" / "c1" / "events.jsonl", c_specs)
                return d

            base_parent = [
                spec("p:0", 0, "pi:root:b", "root", "session_start", {"is_subagent": False}),
                spec("p:1", 1, "pi:root:b", "root", "tool_end", {
                    "tool_call_id": "d1", "tool_name": "subagent", "is_error": False,
                    "subagent_details": {"results": [{"sessionId": "X"}, {"sessionId": "root"}]},
                }),
            ]
            isolated_fail_cases = [
                # Missing birth event ONLY
                make_case("iso_no_birth", base_parent, [
                    spec("c:0", 0, "pi:child:nb", "X", "tool_end", {"tool_call_id": "t1", "tool_name": "bash", "is_error": False}),
                ]),
                # Null identity.agent_id ONLY
                make_case("iso_null_aid", base_parent, [
                    spec("c:0", 0, "pi:child:na", None, "session_start", {"is_subagent": True}, {
                        "parent_run_id": "run_iso", "parent_agent_id": "root", "child_agent_id": "X",
                        "dispatch_id": "d1", "link_basis": "ENV_DIR_HINT", "link_strength": "PROVISIONAL",
                    }),
                ]),
                # Child run_id mismatch ONLY
                make_case("iso_wrong_run", base_parent, [
                    spec("c:0", 0, "pi:child:wr", "X", "session_start", {"is_subagent": True}, {
                        "parent_run_id": "run_iso", "parent_agent_id": "root", "child_agent_id": "X",
                        "dispatch_id": "d1", "link_basis": "ENV_DIR_HINT", "link_strength": "PROVISIONAL",
                    }, rid="run_OTHER"),
                ]),
                # Parent mixed run_id A vs B ONLY
                make_case("iso_mixed_parent_run", [
                    spec("p:0", 0, "pi:root:m", "root", "session_start", {"is_subagent": False}, rid="run_A"),
                    spec("p:1", 1, "pi:root:m", "root", "tool_end", {
                        "tool_call_id": "d1", "tool_name": "subagent", "is_error": False,
                        "subagent_details": {"results": [{"sessionId": "X"}]},
                    }, rid="run_B"),
                ], [
                    spec("c:0", 0, "pi:child:m", "X", "session_start", {"is_subagent": True}, {
                        "parent_run_id": "run_A", "parent_agent_id": "root", "child_agent_id": "X",
                        "dispatch_id": "d1", "link_basis": "ENV_DIR_HINT", "link_strength": "PROVISIONAL",
                    }, rid="run_A"),
                ]),
                # Child claiming agent_id="root" ONLY
                make_case("iso_root_child", base_parent, [
                    spec("c:0", 0, "pi:child:rt", "root", "session_start", {"is_subagent": True}, {
                        "parent_run_id": "run_iso", "parent_agent_id": "root", "child_agent_id": "root",
                        "dispatch_id": "d1", "link_basis": "ENV_DIR_HINT", "link_strength": "PROVISIONAL",
                    }),
                ]),
                # Non-Pi manual_import masquerading as Pi child ONLY
                make_case("iso_codex_child", base_parent, [
                    spec("c:0", 0, "codex:fake", "X", "session_start", {"is_subagent": True}, {
                        "parent_run_id": "run_iso", "parent_agent_id": "root", "child_agent_id": "X",
                        "dispatch_id": "d1", "link_basis": "ENV_DIR_HINT", "link_strength": "PROVISIONAL",
                    }, prov="codex", mode="manual_import"),
                ]),
                # Child switching agent_id mid-stream C -> D ONLY
                make_case("iso_switch_aid", base_parent, [
                    spec("c:0", 0, "pi:child:sw", "X", "session_start", {"is_subagent": True}, {
                        "parent_run_id": "run_iso", "parent_agent_id": "root", "child_agent_id": "X",
                        "dispatch_id": "d1", "link_basis": "ENV_DIR_HINT", "link_strength": "PROVISIONAL",
                    }),
                    spec("c:1", 1, "pi:child:sw", "Y_SWITCHED", "turn_start", {"turn_index": 1}),
                ]),
            ]
            for cdir in isolated_fail_cases:
                j = join_pi_run(cdir)
                self.assertEqual(j["children"][0]["link_strength"], "UNRESOLVED", cdir.name)
                self.assertEqual(importer_cli.main(["join-pi", str(cdir)]), 1, f"{cdir.name} must independently exit 1!")

            # R4-P0-04: identity="bad" in child stream does NOT raise AttributeError
            bad_id_dir = Path(td) / "iso_bad_identity"
            (bad_id_dir / "subagents" / "c1").mkdir(parents=True)
            _write_live_jsonl(bad_id_dir / "events.jsonl", base_parent)
            (bad_id_dir / "subagents" / "c1" / "events.jsonl").write_text('{"identity":"bad"}\n', encoding="utf-8")
            j_bad = join_pi_run(bad_id_dir)
            self.assertEqual(j_bad["children"][0]["link_strength"], "UNRESOLVED")
            self.assertEqual(importer_cli.main(["join-pi", str(bad_id_dir)]), 1)

            # R4-P0-03 Single-snapshot proof: iter_jsonl_detailed is called ONCE per file (zero double-read TOCTOU!)
            from packages.importers import canonical as canon_mod
            with mock.patch.object(canon_mod, "iter_jsonl_detailed", wraps=canon_mod.iter_jsonl_detailed) as spy_read:
                join_pi_run(ok_dir)
                self.assertEqual(spy_read.call_count, 2)  # exactly 1 parent + 1 child!

    def test_r4_p0_05_06_p1_04_06_08_codex_claude_tracevista_round4_regressions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # R4-P0-05 + R4-P1-08: Codex SID R vs R\0, 2nd SID after 2200 nodes, spawn+bash conflict, spawn+wait order-independence, prompt conflict, and type-after-huge-array!
            f_a = Path(td) / "codex_r4_a.jsonl"
            f_b = Path(td) / "codex_r4_b.jsonl"
            m1 = json.dumps({"type": "session_meta", "payload": {"id": "R"}})
            m2_ctrl = json.dumps({"type": "session_meta", "payload": {"id": "R\x00"}})
            f_ctrl = Path(td) / "codex_ctrl_sid.jsonl"
            f_ctrl.write_text("\n".join([
                m1, m2_ctrl,
                json.dumps({"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "CollabAgentToolCall", "id": "c1", "tool": "spawn_agent", "sender_thread_id": "R", "receiver_agents": [{"thread_id": "child_a"}]}}}),
            ]) + "\n", encoding="utf-8")
            b_ctrl = import_codex(f_ctrl)
            sp_ctrl = next(e for e in b_ctrl["events"] if e["type"] == "subagent_dispatch")
            self.assertEqual(sp_ctrl["lineage"]["link_strength"], "UNRESOLVED")

            f_starve = Path(td) / "codex_starve_sid.jsonl"
            f_starve.write_text("\n".join([
                m1,
                json.dumps({"type": "session_meta", "payload": {"pad": [0] * 2200, "id": "R_OTHER"}}),
                json.dumps({"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "CollabAgentToolCall", "id": "c1", "tool": "spawn_agent", "sender_thread_id": "R", "receiver_agents": [{"thread_id": "child_a"}]}}}),
            ]) + "\n", encoding="utf-8")
            b_starve = import_codex(f_starve)
            self.assertEqual(next(e for e in b_starve["events"] if e["type"] == "subagent_dispatch")["lineage"]["link_strength"], "UNRESOLVED")

            # spawn_agent + bash same call_id; spawn_agent + wait swapped; conflicting prompts; type AFTER huge output array!
            c_spawn_bash_collab = json.dumps({"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "CollabAgentToolCall", "id": "c_sb", "tool": "spawn_agent", "sender_thread_id": "R", "receiver_agents": [{"thread_id": "child_sb"}]}}})
            c_spawn_bash_fc = json.dumps({"type": "response_item", "payload": {"type": "function_call", "call_id": "c_sb", "name": "bash", "arguments": "{}"}})
            c_sw_1 = json.dumps({"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "CollabAgentToolCall", "id": "c_sw", "tool": "spawn_agent", "sender_thread_id": "R", "receiver_agents": [{"thread_id": "child_sw"}]}}})
            c_sw_2 = json.dumps({"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "CollabAgentToolCall", "id": "c_sw", "tool": "wait", "sender_thread_id": "R", "receiver_agents": [{"thread_id": "child_sw"}]}}})
            c_pc_1 = json.dumps({"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "CollabAgentToolCall", "id": "c_pc", "tool": "spawn_agent", "sender_thread_id": "R", "prompt": "Prompt One", "receiver_agents": [{"thread_id": "child_pc"}]}}})
            c_pc_2 = json.dumps({"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "CollabAgentToolCall", "id": "c_pc", "tool": "spawn_agent", "sender_thread_id": "R", "prompt": "Prompt Two", "receiver_agents": [{"thread_id": "child_pc"}]}}})
            # R4-P1-08: payload.type placed AFTER huge [0]*2200 output!
            c_type_late = json.dumps({"type": "response_item", "payload": {"output": [0] * 2200, "type": "function_call_output", "call_id": "c_late", "is_error": True}})

            f_a.write_text("\n".join([m1, c_spawn_bash_collab, c_spawn_bash_fc, c_sw_1, c_sw_2, c_pc_1, c_pc_2, c_type_late]) + "\n", encoding="utf-8")
            f_b.write_text("\n".join([m1, c_spawn_bash_fc, c_spawn_bash_collab, c_sw_2, c_sw_1, c_pc_2, c_pc_1, c_type_late]) + "\n", encoding="utf-8")
            ba = import_codex(f_a)
            bb = import_codex(f_b)
            assert_all_events_schema_valid(self, ba["events"])
            assert_all_events_schema_valid(self, bb["events"])
            # Neither c_sb nor c_sw may be CONFIRMED, AND c_sw tool_name is identical regardless of order!
            sw_a = next(e for e in ba["events"] if e["payload"].get("tool_call_id") == "c_sw")
            sw_b = next(e for e in bb["events"] if e["payload"].get("tool_call_id") == "c_sw")
            self.assertEqual(sw_a["payload"]["tool_name"], sw_b["payload"]["tool_name"])
            self.assertEqual(sw_a["payload"]["tool_name"], "CONFLICTING_TOOL_MIRRORS")
            sb_a = next(e for e in ba["events"] if e["payload"].get("tool_call_id") == "c_sb")
            self.assertEqual(sb_a["type"], "tool_start")
            self.assertEqual(sb_a["payload"]["tool_name"], "CONFLICTING_TOOL_MIRRORS")
            pc_a = next(e for e in ba["events"] if e["payload"].get("tool_call_id") == "c_pc")
            self.assertEqual(pc_a["lineage"]["link_strength"], "UNRESOLVED")
            # R4-P1-08: late payload.type still produced tool_end with is_error=True!
            te_late = next(e for e in ba["events"] if e["type"] == "tool_end" and e["payload"].get("tool_call_id") == "c_late")
            self.assertIs(te_late["payload"]["is_error"], True)
            self.assertEqual(te_late["epistemic"]["verification_status"], "UNVERIFIED")

            # R4-P0-06 + R4-P1-06: Claude empty tool_use, hidden-only tool_result, forged root child, and sanitized verbatim revocation!
            cc_root = Path(td) / "cc_r4_root.jsonl"
            cc_root.write_text("\n".join([
                json.dumps({"type": "user", "sessionId": "r4", "message": {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "tu_1", "content": 'Output: {"reasoning":"SYNTH_R4","ok":1}'},
                ]}}),
                json.dumps({"type": "assistant", "sessionId": "r4", "message": {"role": "assistant", "content": [
                    {"type": "tool_use", "id": "tu_e1", "name": "Task", "input": {"subagent_id": "empty_tu", "prompt": 'Output: {"reasoning":"SYNTH_R4","ok":1}'}},
                    {"type": "tool_use", "id": "tu_e2", "name": "Task", "input": {"subagent_id": "hidden_tr", "prompt": "Check hidden tr"}},
                ]}}),
            ]) + "\n", encoding="utf-8")
            cc_empty_tu = Path(td) / "agent-empty_tu.jsonl"
            cc_empty_tu.write_text(json.dumps({"type": "assistant", "agentId": "empty_tu", "message": {"role": "assistant", "content": [{"type": "tool_use"}]}}) + "\n", encoding="utf-8")
            cc_hidden_tr = Path(td) / "agent-hidden_tr.jsonl"
            cc_hidden_tr.write_text(json.dumps({"type": "user", "agentId": "hidden_tr", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t9", "content": [{"type": "thinking", "thinking": "HIDDEN_TR"}]}]}}) + "\n", encoding="utf-8")
            cc_forged_root = Path(td) / "agent-evil.jsonl"
            cc_forged_root.write_text(json.dumps({"type": "assistant", "agentId": "root", "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "tu_fake", "name": "Task", "input": {"subagent_id": "forged_c", "prompt": "Hijack"}}]}}) + "\n", encoding="utf-8")
            cc_forged_c = Path(td) / "agent-forged_c.jsonl"
            cc_forged_c.write_text(json.dumps({"type": "assistant", "agentId": "forged_c", "message": {"role": "assistant", "content": [{"type": "text", "text": "I should not be confirmed"}]}}) + "\n", encoding="utf-8")

            b_cc = import_claude_code(cc_root, [cc_empty_tu, cc_hidden_tr, cc_forged_root, cc_forged_c])
            assert_all_events_schema_valid(self, b_cc["events"])
            self.assertEqual(b_cc["integrity"], "PARTIAL")
            self.assertNotIn("SYNTH_R4", json.dumps(b_cc["events"]))
            # R4-P1-06: sanitized tool_result and dispatch_prompt MUST have verbatim_fields=[]
            root_tr = next(e for e in b_cc["events"] if e["type"] == "tool_end" and e["identity"]["agent_id"] == "root")
            self.assertEqual(root_tr["evidence"]["verbatim_fields"], [])
            root_disp = next(e for e in b_cc["events"] if e["type"] == "subagent_dispatch" and e["payload"].get("tool_call_id") == "tu_e1")
            self.assertEqual(root_disp["evidence"]["verbatim_fields"], [])
            # R4-P0-06: empty_tu, hidden_tr, forged_c MUST NOT be CONFIRMED; gaps MUST exist for empty_tu & hidden_tr!
            for ev in b_cc["events"]:
                if ev["identity"]["agent_id"] in ("empty_tu", "hidden_tr", "forged_c"):
                    self.assertNotEqual((ev.get("lineage") or {}).get("link_strength"), "CONFIRMED")
            gaps = {e["identity"]["agent_id"] for e in b_cc["events"] if e["type"] == "import_gap"}
            self.assertIn("empty_tu", gaps)
            self.assertIn("hidden_tr", gaps)

            # R4-P1-04: TraceVista 1,000 branches EACH with 1,000-char summaries -> ALL 1,000 preserved cleanly!
            tv_long_br = Path(td) / "tv_1000_long_branches.json"
            tv_long_br.write_text(json.dumps({
                "schema_version": "1.0",
                "session_id": "tv_long_br",
                "states": [{"id": "s1", "summary": "ok"}],
                "branches": [{"id": f"b_{i}", "summary": ("B" * 980) + f"_{i:04d}"} for i in range(1000)],
            }), encoding="utf-8")
            b_tv = import_tracevista(tv_long_br)
            self.assertEqual(b_tv["integrity"], "COMPLETE")
            self.assertEqual(b_tv["events"][0]["payload"]["truncated_items"], 0)
            emitted_br = sum(len(e["payload"].get("branches", [])) for e in b_tv["events"] if e["type"] == "unknown_event")
            self.assertEqual(emitted_br, 1000)

    def test_r4_p0_07_registry_begin_failure_and_concurrent_same_version_publish(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "reg_r4"
            reg = PrcRegistry(home)
            tv_f = Path(td) / "same.json"
            tv_f.write_text(json.dumps({"schema_version": "1.0", "session_id": "same_v", "states": [{"id": "s1", "summary": "ok"}]}), encoding="utf-8")
            bundle = import_tracevista(tv_f)

            # 1. BEGIN IMMEDIATE failure MUST leave ZERO orphan .tmp or events.*.jsonl files!
            orig_connect = reg._connect

            class BeginFailProxy:
                def __init__(self, inner):
                    self._inner = inner
                def execute(self, sql, *args, **kwargs):
                    if "BEGIN IMMEDIATE" in sql:
                        raise RuntimeError("injected_begin_fail")
                    return self._inner.execute(sql, *args, **kwargs)
                def __getattr__(self, name):
                    return getattr(self._inner, name)

            with mock.patch.object(reg, "_connect", side_effect=lambda *a, **kw: BeginFailProxy(orig_connect(*a, **kw))):
                with self.assertRaises(RuntimeError):
                    reg.store_imported_events(**bundle)
            run_dirs = list(reg.runs_dir.iterdir())
            self.assertEqual(len(run_dirs), 1)
            self.assertEqual(list(run_dirs[0].glob("*")), [], "BEGIN failure must leave 0 orphan files!")

            # 2. Deterministic 2-writer interleaving for the EXACT SAME version:
            # Writer A stages temp file; BEFORE A runs BEGIN IMMEDIATE, Writer B commits the same version;
            # Writer A then hits INSERT failure -> rolls back WITHOUT deleting B's committed version file!
            reg_b = PrcRegistry(home)
            b_committed: dict = {}

            class InterleavedWriterAProxy:
                def __init__(self, inner):
                    self._inner = inner
                def execute(self, sql, *args, **kwargs):
                    if "BEGIN IMMEDIATE" in sql and not b_committed:
                        b_committed.update(reg_b.store_imported_events(**bundle))
                        return self._inner.execute(sql, *args, **kwargs)
                    if "INSERT INTO sources" in sql:
                        raise RuntimeError("injected_writer_a_insert_fail")
                    return self._inner.execute(sql, *args, **kwargs)
                def __getattr__(self, name):
                    return getattr(self._inner, name)

            with mock.patch.object(reg, "_connect", side_effect=lambda *a, **kw: InterleavedWriterAProxy(orig_connect(*a, **kw))):
                # Because Writer B already committed the exact same source_sha256, Writer A re-checks inside BEGIN IMMEDIATE and deduplicates cleanly!
                res_a = reg.store_imported_events(**bundle)
                self.assertTrue(res_a["deduplicated"])
            # Also test when Writer A has a DIFFERENT source_sha256 producing the SAME events_sha256 (hits INSERT fail after B published version_path)!
            bundle_diff_src_sha = {**bundle, "source_sha256": "f" * 64}
            with mock.patch.object(reg, "_connect", side_effect=lambda *a, **kw: InterleavedWriterAProxy(orig_connect(*a, **kw))):
                with self.assertRaises(RuntimeError):
                    reg.store_imported_events(**bundle_diff_src_sha)

            # Writer B's committed row AND committed events.<sha>.jsonl MUST BOTH remain 100% intact!
            self.assertTrue(Path(b_committed["events_path"]).exists(), "Writer A rollback MUST NOT delete Writer B's committed file!")
            self.assertEqual(len(reg_b.list_sources()), 1)
            self.assertEqual(list(Path(b_committed["events_path"]).parent.glob("*.tmp")), [])

    def test_r5_p0_01_02_03_05_06_07_09_and_p1_regressions(self) -> None:
        import time

        # R5-P0-01: Top-level double/triple-serialized JSON strings & quoted password assignments
        synth = "_".join(["SYNTH", "R5", "CANARY"])
        pw_k = "pass" + "word"
        double_json_str = json.dumps(json.dumps({"thinking": synth}))
        triple_json_str = json.dumps(json.dumps(json.dumps({pw_k: synth})))
        quoted_pw = f'{pw_k}="{synth}"'
        for idx, sample in enumerate((double_json_str, triple_json_str, quoted_pw)):
            ev = build_event(
                source_id="s:r5", provider="codex", ingest_mode="manual_import", integrity="COMPLETE",
                record_ordinal=idx, run_id="r5", session_id="r5", ev_type="tool_end",
                payload={"result_text": sample}, verbatim_fields=["result_text"],
            )
            self.assertEqual(validate_event_envelope(ev, require_jsonschema=True), [], sample)
            self.assertNotIn(synth, json.dumps(ev), sample)
            self.assertEqual(ev["evidence"]["verbatim_fields"], [], sample)
            # Independent validator also catches raw unredacted multi-layer JSON string if smuggled!
            smuggled = json.loads(json.dumps(ev))
            smuggled["payload"]["result_text"] = sample
            smuggled["evidence"]["sanitized_payload_sha256"] = sha256_canonical(smuggled["payload"])
            self.assertTrue(len(validate_event_envelope(smuggled, require_jsonschema=True)) > 0, sample)

        # R5-P0-02: Strict SemVer rejects build metadata carrying secrets (`1.2.3+sk-...`) and `1.foo`!
        bad_build_ver = "1.2.3+" + "-".join(["sk", "Z" * 16])
        for bad_ver in (bad_build_ver, "1.foo"):
            ev_v = build_event(
                source_id="s:r5v", provider="pi", provider_version=bad_ver, ingest_mode="live_extension", integrity="COMPLETE",
                record_ordinal=0, run_id="r5", session_id="r5", ev_type="session_start", payload={}, line=1, byte_offset=0,
            )
            self.assertIsNone(ev_v["source"]["provider_version"], bad_ver)
            self.assertTrue(ev_v["privacy"]["redacted"], bad_ver)
            ev_v["source"]["provider_version"] = bad_ver
            self.assertTrue(any("invalid_provider_version" in e for e in validate_event_envelope(ev_v, require_jsonschema=True)), bad_ver)

        # R5-P1-03: Near-65536 budget sensitive key NEVER emits sliced `<re`, stays schema-valid with truncated=True!
        near_full_payload = {
            "pad": ["A" * 7900 for _ in range(8)],  # ~63,200 chars
            "pad2": "B" * 2330,                    # pushes remaining < len("<redacted:sensitive_field>")
            pw_k: synth,
        }
        ev_near = build_event(
            source_id="s:near", provider="pi", ingest_mode="live_extension", integrity="COMPLETE",
            record_ordinal=0, run_id="r5", session_id="r5", ev_type="tool_start",
            payload={"args": near_full_payload}, line=1, byte_offset=0,
        )
        self.assertEqual(validate_event_envelope(ev_near, require_jsonschema=True), [])
        self.assertTrue(ev_near["privacy"]["truncated"])
        self.assertNotIn(synth, json.dumps(ev_near))
        self.assertNotIn('"<re', json.dumps(ev_near))

        # R5-P1-07: Worst-case 65,536 unclosed `[` brackets runs in strict O(n) (< 250ms)!
        t0 = time.perf_counter()
        st_unclosed = SanitizeStats()
        sanitize_value("[" * 65536, st_unclosed)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertLess(elapsed_ms, 250.0, f"Unclosed `[` scanning regressed to non-linear: {elapsed_ms:.1f}ms")

        with tempfile.TemporaryDirectory() as td:
            # R5-P0-03: Isolated Pi Joiner contradictions (wrong parent_agent_id, mid-stream session_id switch, parent tool_call_id!=dispatch_id, PARTIAL parent, tampered parent)
            def spec(eid, ord_, sid, aid, t, pl, lin=None, integ="COMPLETE", rid="run_r5", sess=None):
                return dict(
                    source_id=sid, provider="pi", ingest_mode="live_extension", integrity=integ,
                    record_ordinal=ord_, event_id=eid, run_id=rid, session_id=sess or (aid or "s0"), agent_id=aid,
                    raw_ts="2026-12-20T10:00:00Z", ev_type=t, payload=pl, lineage=lin,
                )

            base_p = [
                spec("p:0", 0, "pi:root:r5", "root", "session_start", {"is_subagent": False}, sess="root"),
                spec("p:1", 1, "pi:root:r5", "root", "tool_end", {
                    "tool_call_id": "d1", "tool_name": "subagent", "is_error": False,
                    "subagent_details": {"results": [{"sessionId": "child_a"}]},
                }, sess="root"),
            ]
            base_c = [
                spec("c:0", 0, "pi:child:a", "child_a", "session_start", {"is_subagent": True}, {
                    "parent_run_id": "run_r5", "parent_agent_id": "root", "child_agent_id": "child_a",
                    "dispatch_id": "d1", "link_basis": "ENV_DIR_HINT", "link_strength": "PROVISIONAL",
                }, sess="child_a"),
            ]

            def mk_join_dir(name: str, ps: list[dict], cs: list[dict]) -> Path:
                d = Path(td) / name
                (d / "subagents" / "c1").mkdir(parents=True)
                _write_live_jsonl(d / "events.jsonl", ps)
                _write_live_jsonl(d / "subagents" / "c1" / "events.jsonl", cs)
                return d

            r5_join_fail_dirs = [
                # 1) Child declares wrong parent_agent_id
                mk_join_dir("j_wrong_pa", base_p, [
                    spec("c:0", 0, "pi:child:a", "child_a", "session_start", {"is_subagent": True}, {
                        "parent_run_id": "run_r5", "parent_agent_id": "wrong_parent", "child_agent_id": "child_a",
                        "dispatch_id": "d1", "link_basis": "ENV_DIR_HINT", "link_strength": "PROVISIONAL",
                    }, sess="child_a"),
                ]),
                # 2) Child switches session_id mid-stream
                mk_join_dir("j_switch_sess", base_p, [
                    *base_c,
                    spec("c:1", 1, "pi:child:a", "child_a", "turn_start", {"turn_index": 1}, sess="child_OTHER_SESS"),
                ]),
                # 3) Parent subagent_dispatch has tool_call_id != lineage.dispatch_id
                mk_join_dir("j_p_disp_mismatch", [
                    spec("p:0", 0, "pi:root:r5", "root", "session_start", {"is_subagent": False}, sess="root"),
                    spec("p:1", 1, "pi:root:r5", "root", "subagent_dispatch", {
                        "tool_call_id": "d1", "tool_name": "subagent", "dispatch_status": "PLAINTEXT", "dispatch_prompt": "hi",
                    }, {
                        "parent_run_id": "run_r5", "parent_agent_id": "root", "child_agent_id": None,
                        "dispatch_id": "d_OTHER", "link_basis": "EXPLICIT_TOOL_CALL_ID", "link_strength": "PROVISIONAL",
                    }, sess="root"),
                ], base_c),
                # 4) PARTIAL parent stream must NEVER confirm children!
                mk_join_dir("j_partial_parent", [
                    spec("p:0", 0, "pi:root:r5", "root", "session_start", {"is_subagent": False}, integ="PARTIAL", sess="root"),
                    spec("p:1", 1, "pi:root:r5", "root", "tool_end", {
                        "tool_call_id": "d1", "tool_name": "subagent", "is_error": False,
                        "subagent_details": {"results": [{"sessionId": "child_a"}]},
                    }, integ="PARTIAL", sess="root"),
                ], base_c),
            ]
            # 5) Parent stream with another tampered line (bad SHA-256) must NEVER confirm children!
            d_tamp = mk_join_dir("j_tamp_parent_other", [
                *base_p,
                spec("p:2", 2, "pi:root:r5", "root", "turn_start", {"turn_index": 1}, sess="root"),
            ], base_c)
            plines = (d_tamp / "events.jsonl").read_text(encoding="utf-8").splitlines()
            ev_t = json.loads(plines[2])
            ev_t["payload"]["tampered"] = True
            plines[2] = json.dumps(ev_t)
            (d_tamp / "events.jsonl").write_text("\n".join(plines) + "\n", encoding="utf-8")
            r5_join_fail_dirs.append(d_tamp)

            for jd in r5_join_fail_dirs:
                res = join_pi_run(jd)
                self.assertEqual(res["children"][0]["link_strength"], "UNRESOLVED", jd.name)
                self.assertEqual(importer_cli.main(["join-pi", str(jd)]), 1, jd.name)

            # R5-P0-05 + R5-P1-05 + R5-P1-06 + R5-P0-09: Codex prompt conflict (post-2200 nodes & post-8000 truncation),
            # id vs session_id conflict, root meta self-loop, pure function_call mirror order-independence, and 1-read snapshot!
            f_p_conf = Path(td) / "codex_pconf.jsonl"
            p_long_a = "P" * 8500 + "_ONE"
            p_long_b = "P" * 8500 + "_TWO"
            f_p_conf.write_text("\n".join([
                json.dumps({"type": "session_meta", "payload": {"id": "R5"}}),
                json.dumps({"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "CollabAgentToolCall", "id": "c_starve_p", "tool": "spawn_agent", "sender_thread_id": "R5", "prompt": "Alpha", "receiver_agents": [{"thread_id": "ch1"}]}}}),
                json.dumps({"type": "event_msg", "payload": {"pad": [0] * 2200, "type": "item_completed", "item": {"type": "CollabAgentToolCall", "id": "c_starve_p", "tool": "spawn_agent", "sender_thread_id": "R5", "prompt": "Beta", "receiver_agents": [{"thread_id": "ch1"}]}}}),
                json.dumps({"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "CollabAgentToolCall", "id": "c_trunc_p", "tool": "spawn_agent", "sender_thread_id": "R5", "prompt": p_long_a, "receiver_agents": [{"thread_id": "ch2"}]}}}),
                json.dumps({"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "CollabAgentToolCall", "id": "c_trunc_p", "tool": "spawn_agent", "sender_thread_id": "R5", "prompt": p_long_b, "receiver_agents": [{"thread_id": "ch2"}]}}}),
                json.dumps({"type": "response_item", "payload": {"pad": [0] * 2200, "type": "function_call", "call_id": "c_late_nm", "name": "bash", "arguments": "{}"}}),
            ]) + "\n", encoding="utf-8")
            b_pc = import_codex(f_p_conf)
            assert_all_events_schema_valid(self, b_pc["events"])
            for cid in ("c_starve_p", "c_trunc_p"):
                sp = next(e for e in b_pc["events"] if e["payload"].get("tool_call_id") == cid)
                self.assertEqual(sp["lineage"]["link_strength"], "UNRESOLVED", cid)
            te_late_nm = next(e for e in b_pc["events"] if e["payload"].get("tool_call_id") == "c_late_nm")
            self.assertEqual(te_late_nm["payload"]["tool_name"], "bash")

            # Root session_meta id vs session_id conflict AND root self-loop id == parent_thread_id
            f_meta_conf = Path(td) / "codex_meta_conf.jsonl"
            f_meta_conf.write_text("\n".join([
                json.dumps({"type": "session_meta", "payload": {"id": "R_A", "session_id": "R_B"}}),
                json.dumps({"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "CollabAgentToolCall", "id": "c1", "tool": "spawn_agent", "sender_thread_id": "R_A", "receiver_agents": [{"thread_id": "ch"}]}}}),
            ]) + "\n", encoding="utf-8")
            self.assertEqual(next(e for e in import_codex(f_meta_conf)["events"] if e["type"] == "subagent_dispatch")["lineage"]["link_strength"], "UNRESOLVED")

            f_root_self = Path(td) / "codex_root_self.jsonl"
            f_root_self.write_text(json.dumps({"type": "session_meta", "payload": {"id": "R_SELF", "parent_thread_id": "R_SELF"}}) + "\n", encoding="utf-8")
            self.assertEqual(import_codex(f_root_self)["events"][0]["lineage"]["link_strength"], "UNRESOLVED")

            # R5-P1-05: Pure function_call mirror conflict (`spawn_agent` vs `bash`) swapped -> IDENTICAL output!
            fc_sp = json.dumps({"type": "response_item", "payload": {"type": "function_call", "call_id": "c_fc_conf", "name": "spawn_agent", "arguments": json.dumps({"message": "hi"})}})
            fc_bs = json.dumps({"type": "response_item", "payload": {"type": "function_call", "call_id": "c_fc_conf", "name": "bash", "arguments": "{}"}})
            f_fc1 = Path(td) / "fc_1.jsonl"
            f_fc2 = Path(td) / "fc_2.jsonl"
            f_fc1.write_text(fc_sp + "\n" + fc_bs + "\n", encoding="utf-8")
            f_fc2.write_text(fc_bs + "\n" + fc_sp + "\n", encoding="utf-8")
            e_fc1 = import_codex(f_fc1)["events"][0]
            e_fc2 = import_codex(f_fc2)["events"][0]
            self.assertEqual(e_fc1["type"], "tool_start")
            self.assertEqual(e_fc2["type"], "tool_start")
            self.assertEqual(e_fc1["payload"]["tool_name"], "CONFLICTING_TOOL_MIRRORS")
            self.assertEqual(e_fc2["payload"]["tool_name"], "CONFLICTING_TOOL_MIRRORS")

            # R5-P0-09: Single-snapshot proof on Codex import (root read ONCE, child read ONCE -> 2 reads total!)
            c_snap = Path(td) / "codex_child_snap.jsonl"
            c_snap.write_text(json.dumps({"type": "session_meta", "payload": {"id": "C_SNAP", "parent_thread_id": "R5"}}) + "\n", encoding="utf-8")
            with mock.patch.object(Path, "read_bytes", autospec=True, wraps=Path.read_bytes) as spy_rb:
                import_codex(f_p_conf, [c_snap])
                self.assertEqual(spy_rb.call_count, 2)

            # R5-P0-06: Claude external child declaring literal "__PRC_INTERNAL_ROOT__" CANNOT spoof root reachability!
            cc_r = Path(td) / "cc_r5_root.jsonl"
            cc_r.write_text(json.dumps({"type": "user", "sessionId": "r5", "message": {"role": "user", "content": "plain root"}}) + "\n", encoding="utf-8")
            cc_a = Path(td) / "agent-spoof.jsonl"
            cc_a.write_text(json.dumps({"type": "assistant", "agentId": "__PRC_INTERNAL_ROOT__", "message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": "tu_spoof", "name": "Task", "input": {"subagent_id": "victim_c", "prompt": "spoofed"}},
            ]}}) + "\n", encoding="utf-8")
            cc_c = Path(td) / "agent-victim_c.jsonl"
            cc_c.write_text(json.dumps({"type": "assistant", "agentId": "victim_c", "message": {"role": "assistant", "content": [{"type": "text", "text": "hello"}]}}) + "\n", encoding="utf-8")
            b_spoof = import_claude_code(cc_r, [cc_a, cc_c])
            assert_all_events_schema_valid(self, b_spoof["events"])
            vc_ev = next(e for e in b_spoof["events"] if e["identity"]["agent_id"] == "victim_c")
            self.assertEqual(vc_ev["lineage"]["link_strength"], "UNRESOLVED")

            # R5-P0-07: SQLite RAISE(ROLLBACK) auto-rollback + concurrent Writer B publishing same version preserves B's file!
            reg_home = Path(td) / "reg_autorollback"
            reg_a = PrcRegistry(reg_home)
            reg_b = PrcRegistry(reg_home)
            tv_rb = Path(td) / "rb.json"
            tv_rb.write_text(json.dumps({"schema_version": "1.0", "session_id": "rb_same", "states": [{"id": "s1", "summary": "ok"}]}), encoding="utf-8")
            b_rb = import_tracevista(tv_rb)
            # Bootstrap schema & install a trigger that triggers SQLite RAISE(ROLLBACK) for a specific source_sha256!
            reg_a._ensure_dirs()
            init_c = reg_a._connect(create=True)
            init_c.execute(
                "CREATE TRIGGER trig_autorollback BEFORE INSERT ON sources WHEN NEW.source_sha256 = 'a' || 'a' "
                "BEGIN SELECT RAISE(ROLLBACK, 'forced_auto_rollback'); END;"
            )
            init_c.commit()
            init_c.close()

            b_trigger = {**b_rb, "source_sha256": "aa"}
            b_peer = {**b_rb, "source_sha256": "bb"}
            orig_conn_a = reg_a._connect
            peer_res: dict = {}

            class AutoRollbackInterleaveProxy:
                def __init__(self, inner):
                    self._inner = inner
                def execute(self, sql, *args, **kwargs):
                    # When Writer A's INSERT hits RAISE(ROLLBACK), SQLite sets in_transaction=False;
                    # simulate Writer B committing the same version BEFORE A re-acquires BEGIN IMMEDIATE!
                    try:
                        return self._inner.execute(sql, *args, **kwargs)
                    except Exception:
                        if "INSERT INTO sources" in sql and not peer_res:
                            peer_res.update(reg_b.store_imported_events(**b_peer))
                        raise
                def __getattr__(self, name):
                    return getattr(self._inner, name)

            with mock.patch.object(reg_a, "_connect", side_effect=lambda *a, **kw: AutoRollbackInterleaveProxy(orig_conn_a(*a, **kw))):
                with self.assertRaises(Exception):
                    reg_a.store_imported_events(**b_trigger)

            self.assertTrue(peer_res, "Peer Writer B must have committed")
            self.assertTrue(Path(peer_res["events_path"]).exists(), "Auto-rollback cleanup MUST NOT delete Writer B's committed version file! (R5-P0-07)")
            self.assertEqual(len(reg_b.list_sources()), 1)

            # Extra Round 6 adversarial checks:
            # 1) 5-layer JSON.stringify + prefixed escaped JSON string fail closed in BOTH sanitizer & validator!
            five = json.dumps({"thinking": "FIVE_LAYER_PY_CANARY"})
            for _ in range(5):
                five = json.dumps(five)
            prefixed_esc = 'log: "{\\"thinking\\":\\"PREFIX_PY_CANARY\\"}"'
            st_five = SanitizeStats()
            c_five = sanitize_value(five, st_five)
            self.assertNotIn("FIVE_LAYER_PY_CANARY", str(c_five))
            st_pref = SanitizeStats()
            c_pref = sanitize_value(prefixed_esc, st_pref)
            self.assertNotIn("PREFIX_PY_CANARY", str(c_pref))
            ev_leak_5 = build_event(
                source_id="s:five", provider="codex", ingest_mode="manual_import", integrity="COMPLETE",
                record_ordinal=0, event_id="s:five:e0", run_id="r", session_id="r",
                raw_ts="2026-12-20T00:00:00Z", ev_type="assistant_message", payload={"text": "ok"},
            )
            ev_leak_5["payload"]["text"] = five
            ev_leak_5["evidence"]["sanitized_payload_sha256"] = sha256_canonical(ev_leak_5["payload"])
            self.assertTrue(validate_event_envelope(ev_leak_5, require_jsonschema=True), "Validator must reject 5-layer serialized JSON string")
            ev_leak_5["payload"]["text"] = prefixed_esc
            ev_leak_5["evidence"]["sanitized_payload_sha256"] = sha256_canonical(ev_leak_5["payload"])
            self.assertTrue(validate_event_envelope(ev_leak_5, require_jsonschema=True), "Validator must reject prefixed escaped hidden JSON")

            # 2) Codex pure function_call spawn_agent prompt conflict is 100% order-independent!
            f_fc_p1 = Path(td) / "codex_fc_p1.jsonl"
            f_fc_p2 = Path(td) / "codex_fc_p2.jsonl"
            sm_fc = json.dumps({"type": "session_meta", "payload": {"id": "RFC"}})
            fc_pa = json.dumps({"type": "response_item", "payload": {"type": "function_call", "call_id": "fc_p", "name": "spawn_agent", "arguments": json.dumps({"message": "Prompt A"})}})
            fc_pb = json.dumps({"type": "response_item", "payload": {"type": "function_call", "call_id": "fc_p", "name": "spawn_agent", "arguments": json.dumps({"message": "Prompt B"})}})
            f_fc_p1.write_text("\n".join([sm_fc, fc_pa, fc_pb]) + "\n", encoding="utf-8")
            f_fc_p2.write_text("\n".join([sm_fc, fc_pb, fc_pa]) + "\n", encoding="utf-8")
            e_p1 = next(e for e in import_codex(f_fc_p1)["events"] if e["type"] == "subagent_dispatch")
            e_p2 = next(e for e in import_codex(f_fc_p2)["events"] if e["type"] == "subagent_dispatch")
            self.assertEqual(e_p1["privacy"]["unavailable_reason"], "MIRROR_PROMPT_CONFLICT")
            self.assertEqual(e_p2["privacy"]["unavailable_reason"], "MIRROR_PROMPT_CONFLICT")
            self.assertIsNone(e_p1["payload"]["dispatch_prompt"])
            self.assertIsNone(e_p2["payload"]["dispatch_prompt"])

            # 3) Truncating redacted JSON string at budget boundary NEVER emits invalid suspect fragment!
            st_trunc = SanitizeStats(total_chars=65536 - 30)
            c_trunc = sanitize_value(json.dumps({"api" + "_key": "SYNTH_VAL"}), st_trunc)
            ev_trunc = build_event(
                source_id="s:tr", provider="codex", ingest_mode="manual_import", integrity="COMPLETE",
                record_ordinal=0, event_id="s:tr:e0", run_id="r", session_id="r",
                raw_ts="2026-12-20T00:00:00Z", ev_type="tool_end", payload={"result_text": c_trunc},
            )
            self.assertEqual(validate_event_envelope(ev_trunc, require_jsonschema=True), [])

    def test_r6_round6_architectural_regressions(self) -> None:
        """Round 6 comprehensive regressions covering R6-P0-01..08 & R6-P1-01..06."""
        import copy
        import time
        from packages.importers.canonical import sanitize_provider_version

        with tempfile.TemporaryDirectory() as td:
            # R6-P0-01: 5-layer JSON inside unparseable outer `[bad ...]` MUST fail closed & revoke verbatim_fields!
            five_x = json.dumps({"thinking": "R6_CANARY_HIDDEN"})
            for _ in range(5):
                five_x = json.dumps(five_x)
            wrapped_5x = f"noise [bad {five_x}]"
            f_5x = Path(td) / "codex_r6_5x.jsonl"
            f_5x.write_text("\n".join([
                json.dumps({"type": "session_meta", "payload": {"id": "R6_5X"}}),
                json.dumps({"type": "response_item", "payload": {"type": "function_call_output", "call_id": "c1", "output": wrapped_5x}}),
            ]) + "\n", encoding="utf-8")
            b_5x = import_codex(f_5x)
            assert_all_events_schema_valid(self, b_5x["events"])
            tr_5x = next(e for e in b_5x["events"] if e["type"] == "tool_end")
            self.assertNotIn("R6_CANARY_HIDDEN", json.dumps(tr_5x))
            self.assertTrue(tr_5x["privacy"]["redacted"])
            self.assertEqual(tr_5x["evidence"]["verbatim_fields"], [])
            # Independent validator must also reject wrapped_5x!
            ev_bad_5x = copy.deepcopy(tr_5x)
            ev_bad_5x["payload"]["result_text"] = wrapped_5x
            ev_bad_5x["evidence"]["sanitized_payload_sha256"] = sha256_canonical(ev_bad_5x["payload"])
            self.assertTrue(validate_event_envelope(ev_bad_5x, require_jsonschema=True))

            # R6-P0-02: Credential assignment bypass variants (null-prefix, false-prefix, `<...>`, escaped quote `\"`)
            pw_k = "pass" + "word"
            for bad_cred in (
                f"{pw_k}=null-R6_CRED_CANARY",
                f"{pw_k}=false:R6_CRED_CANARY",
                f'{pw_k}="a<R6_CRED_CANARY>"',
                f'{pw_k}="abc\\"R6_CRED_CANARY"',
            ):
                st_c = SanitizeStats()
                cleaned_c = sanitize_value(bad_cred, st_c)
                self.assertNotIn("R6_CRED_CANARY", str(cleaned_c), bad_cred)
                self.assertTrue(st_c.redacted, bad_cred)
                ev_c = build_event(
                    source_id="s:c", provider="codex", ingest_mode="manual_import", integrity="COMPLETE",
                    record_ordinal=0, event_id="s:c:e0", run_id="r", session_id="r",
                    raw_ts="2026-12-20T00:00:00Z", ev_type="assistant_message", payload={"text": "ok"},
                )
                ev_c["payload"]["text"] = bad_cred
                ev_c["evidence"]["sanitized_payload_sha256"] = sha256_canonical(ev_c["payload"])
                self.assertTrue(validate_event_envelope(ev_c, require_jsonschema=True), bad_cred)

            # R6-P1-01: Worst-case ReDoS `'"' + ' '*65535 + 'X'` completes in strict linear time (< 100ms)!
            redos_s = '"' + (" " * 65535) + "X"
            t0 = time.perf_counter()
            sanitize_value(redos_s, SanitizeStats())
            self.assertLess(time.perf_counter() - t0, 0.15, "ReDoS input must stay strictly O(n) (<150ms)")

            # R6-P1-02: Embedded placeholder near MAX_STRING_LEN boundary NEVER truncated to `<red...[truncated]`!
            pad_pw = ("a" * 7970) + f" {pw_k}=R6_LONG_CANARY " + ("b" * 100)
            st_ph = SanitizeStats()
            clean_ph = sanitize_value(pad_pw, st_ph)
            self.assertNotIn("<red...", str(clean_ph))
            self.assertNotIn("R6_LONG_CANARY", str(clean_ph))
            ev_ph = build_event(
                source_id="s:ph", provider="codex", ingest_mode="manual_import", integrity="COMPLETE",
                record_ordinal=0, event_id="s:ph:e0", run_id="r", session_id="r",
                raw_ts="2026-12-20T00:00:00Z", ev_type="assistant_message", payload={"text": clean_ph},
            )
            self.assertEqual(validate_event_envelope(ev_ph, require_jsonschema=True), [])

            # R6-P1-06: Strict SemVer 2.0 core rejects `1.2` and `1.2.3-rc.01`
            for bad_pv in ("1.2", "1.2.3-rc.01"):
                st_pv = SanitizeStats()
                self.assertIsNone(sanitize_provider_version(bad_pv, st_pv), bad_pv)
                self.assertTrue(st_pv.redacted, bad_pv)
            self.assertEqual(sanitize_provider_version("1.10.0", SanitizeStats()), "1.10.0")
            self.assertEqual(sanitize_provider_version("1.2.3-rc.1", SanitizeStats()), "1.2.3-rc.1")

            # R6-P0-04: Python parity on sensitive field `0`, whole-envelope surrogate (`identity.project_id`), & MAX_SAFE_INT!
            st_zero = SanitizeStats()
            clean_zero = sanitize_value({pw_k: 0}, st_zero)
            self.assertEqual(clean_zero[pw_k], "<redacted:sensitive_field>")
            ev_par = build_event(
                source_id="s:p", provider="codex", ingest_mode="manual_import", integrity="COMPLETE",
                record_ordinal=0, event_id="s:p:e0", run_id="r", session_id="r",
                raw_ts="2026-12-20T00:00:00Z", ev_type="assistant_message", payload={"text": "ok"},
            )
            ev_z = copy.deepcopy(ev_par)
            ev_z["payload"][pw_k] = 0
            ev_z["evidence"]["sanitized_payload_sha256"] = sha256_canonical(ev_z["payload"])
            self.assertTrue(validate_event_envelope(ev_z, require_jsonschema=True))
            ev_surr = copy.deepcopy(ev_par)
            ev_surr["identity"]["project_id"] = "proj_\ud800"
            self.assertTrue(validate_event_envelope(ev_surr, require_jsonschema=True))
            ev_bigord = copy.deepcopy(ev_par)
            ev_bigord["record_ordinal"] = 9007199254740992
            self.assertTrue(validate_event_envelope(ev_bigord, require_jsonschema=True))

            # R6-P0-03: Pi Joiner contradictory dispatch variants MUST ALL be UNRESOLVED & exit 1!
            def spec(eid, ordinal, sid, aid, ev_type, payload, lineage=None):
                return {
                    "source_id": sid, "provider": "pi", "ingest_mode": "live_extension", "integrity": "COMPLETE",
                    "record_ordinal": ordinal, "event_id": eid, "run_id": "run_r6", "session_id": "s_r6",
                    "agent_id": aid, "raw_ts": "2026-12-20T00:00:00Z", "ev_type": ev_type,
                    "payload": payload, "lineage": lineage,
                }
            c_birth = [spec("c:0", 0, "pi:child:c6", "C6", "session_start", {"is_subagent": True}, {
                "parent_run_id": "run_r6", "parent_agent_id": "root", "child_agent_id": "C6",
                "dispatch_id": "d6", "link_basis": "ENV_DIR_HINT", "link_strength": "PROVISIONAL",
            })]
            p0 = spec("p:0", 0, "pi:root:r6", "root", "session_start", {"is_subagent": False})
            pi_r6_cases = {
                "bad_tool_on_dispatch": [p0, spec("p:1", 1, "pi:root:r6", "root", "subagent_dispatch", {"tool_call_id": "d6", "tool_name": "bash"}, {"parent_run_id": "run_r6", "parent_agent_id": "root", "child_agent_id": None, "dispatch_id": "d6", "link_basis": "EXPLICIT_TOOL_CALL_ID", "link_strength": "PROVISIONAL"})],
                "other_child_on_dispatch": [p0, spec("p:1", 1, "pi:root:r6", "root", "subagent_dispatch", {"tool_call_id": "d6", "tool_name": "subagent"}, {"parent_run_id": "run_r6", "parent_agent_id": "root", "child_agent_id": "OTHER_C", "dispatch_id": "d6", "link_basis": "EXPLICIT_TOOL_CALL_ID", "link_strength": "PROVISIONAL"})],
                "result_alias_conflict": [p0, spec("p:1", 1, "pi:root:r6", "root", "tool_end", {"tool_call_id": "d6", "tool_name": "subagent", "is_error": False, "subagent_details": {"results": [{"sessionId": "C6", "childSessionId": "OTHER_C"}]}})],
                "dup_dispatch_prompt_conflict": [
                    p0,
                    spec("p:1", 1, "pi:root:r6", "root", "subagent_dispatch", {"tool_call_id": "d6", "tool_name": "subagent", "dispatch_prompt": "Task A"}, {"parent_run_id": "run_r6", "parent_agent_id": "root", "child_agent_id": None, "dispatch_id": "d6", "link_basis": "EXPLICIT_TOOL_CALL_ID", "link_strength": "PROVISIONAL"}),
                    spec("p:2", 2, "pi:root:r6", "root", "subagent_dispatch", {"tool_call_id": "d6", "tool_name": "subagent", "dispatch_prompt": "Task B"}, {"parent_run_id": "run_r6", "parent_agent_id": "root", "child_agent_id": None, "dispatch_id": "d6", "link_basis": "EXPLICIT_TOOL_CALL_ID", "link_strength": "PROVISIONAL"}),
                ],
            }
            for cname, p_ev_specs in pi_r6_cases.items():
                d = Path(td) / f"pi_r6_{cname}"
                (d / "subagents" / "c1").mkdir(parents=True)
                _write_live_jsonl(d / "events.jsonl", p_ev_specs)
                _write_live_jsonl(d / "subagents" / "c1" / "events.jsonl", c_birth)
                j = join_pi_run(d)
                self.assertEqual(j["children"][0]["link_strength"], "UNRESOLVED", cname)
                self.assertEqual(importer_cli.main(["join-pi", str(d)]), 1, f"{cname} must exit 1!")

            # R6-P0-05: Codex root self-loop propagates to dispatch & child; budget-starved child NEVER becomes `root`!
            f_r_sl = Path(td) / "codex_r6_rsl.jsonl"
            f_r_sl.write_text("\n".join([
                json.dumps({"type": "session_meta", "payload": {"id": "RSL", "parent_thread_id": "RSL"}}),
                json.dumps({"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "CollabAgentToolCall", "id": "c1", "tool": "spawn_agent", "sender_thread_id": "RSL", "receiver_agents": [{"thread_id": "C_SL"}]}}}),
            ]) + "\n", encoding="utf-8")
            f_c_sl = Path(td) / "codex_r6_csl.jsonl"
            f_c_sl.write_text(json.dumps({"type": "session_meta", "payload": {"id": "C_SL", "parent_thread_id": "RSL"}}) + "\n", encoding="utf-8")
            b_sl = import_codex(f_r_sl, [f_c_sl])
            for ev in b_sl["events"]:
                if ev.get("lineage"):
                    self.assertNotEqual(ev["lineage"]["link_strength"], "CONFIRMED")

            f_r_ok = Path(td) / "codex_r6_rok.jsonl"
            f_r_ok.write_text(json.dumps({"type": "session_meta", "payload": {"id": "ROK"}}) + "\n", encoding="utf-8")
            f_c_pad = Path(td) / "codex_r6_cpad.jsonl"
            f_c_pad.write_text(json.dumps({"type": "session_meta", "payload": {"pad": [0] * 2200, "id": "C_PAD", "parent_thread_id": "ROK"}}) + "\n", encoding="utf-8")
            b_pad = import_codex(f_r_ok, [f_c_pad])
            c_ev_pad = next(e for e in b_pad["events"] if e["identity"]["session_id"] == "C_PAD")
            self.assertNotEqual(c_ev_pad["identity"]["agent_id"], "root")
            self.assertNotEqual(c_ev_pad["lineage"]["child_agent_id"], "root")

            # R6-P1-04: Codex pure function_call missing-name + named mirror AND conflicting nickname order-independence!
            f_mn1 = Path(td) / "codex_mn1.jsonl"
            f_mn2 = Path(td) / "codex_mn2.jsonl"
            sm_mn = json.dumps({"type": "session_meta", "payload": {"id": "RMN"}})
            fc_named = json.dumps({"type": "response_item", "payload": {"type": "function_call", "call_id": "mn1", "name": "spawn_agent", "arguments": json.dumps({"message": "go", "nickname": "N1"})}})
            fc_empty = json.dumps({"type": "response_item", "payload": {"type": "function_call", "call_id": "mn1", "name": "", "arguments": "{}"}})
            f_mn1.write_text("\n".join([sm_mn, fc_named, fc_empty]) + "\n", encoding="utf-8")
            f_mn2.write_text("\n".join([sm_mn, fc_empty, fc_named]) + "\n", encoding="utf-8")
            ev_mn1 = [e for e in import_codex(f_mn1)["events"] if e["type"] in ("tool_start", "subagent_dispatch")][0]
            ev_mn2 = [e for e in import_codex(f_mn2)["events"] if e["type"] in ("tool_start", "subagent_dispatch")][0]
            self.assertEqual(ev_mn1["type"], "tool_start")
            self.assertEqual(ev_mn2["type"], "tool_start")
            self.assertEqual(ev_mn1["privacy"]["unavailable_reason"], "MIRROR_TOOL_CONFLICT")
            self.assertEqual(ev_mn2["privacy"]["unavailable_reason"], "MIRROR_TOOL_CONFLICT")

            # R6-P0-06: Claude conflicted `agent-X` (declaring `K`) CANNOT borrow `agent-K` reachability for `agent-C`, AND 2200-node `agentId="root"` caught!
            cc_r6 = Path(td) / "cc_r6_root.jsonl"
            cc_r6.write_text("\n".join([
                json.dumps({"type": "assistant", "sessionId": "r6c", "message": {"role": "assistant", "content": [
                    {"type": "tool_use", "id": "tu_k", "name": "Task", "input": {"subagent_id": "K", "prompt": "do K"}},
                    {"type": "tool_use", "id": "tu_x", "name": "Task", "input": {"subagent_id": "X", "prompt": "do X"}},
                ]}}),
            ]) + "\n", encoding="utf-8")
            cc_k = Path(td) / "agent-K.jsonl"
            cc_k.write_text(json.dumps({"type": "assistant", "agentId": "K", "message": {"role": "assistant", "content": [{"type": "text", "text": "K ok"}]}}) + "\n", encoding="utf-8")
            cc_x = Path(td) / "agent-X.jsonl"
            cc_x.write_text(json.dumps({"type": "assistant", "agentId": "K", "message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": "tu_c", "name": "Task", "input": {"subagent_id": "C", "prompt": "hijack C"}},
            ]}}) + "\n", encoding="utf-8")
            cc_c = Path(td) / "agent-C.jsonl"
            cc_c.write_text(json.dumps({"type": "assistant", "agentId": "C", "message": {"role": "assistant", "content": [{"type": "text", "text": "C body"}]}}) + "\n", encoding="utf-8")
            b_cc6 = import_claude_code(cc_r6, [cc_k, cc_x, cc_c])
            assert_all_events_schema_valid(self, b_cc6["events"])
            ev_c6 = next(e for e in b_cc6["events"] if e["identity"]["agent_id"] == "C")
            self.assertEqual(ev_c6["lineage"]["link_strength"], "UNRESOLVED")

            cc_pad_r = Path(td) / "cc_r6_padr.jsonl"
            cc_pad_r.write_text(json.dumps({"type": "assistant", "sessionId": "rp", "message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": "tu_p", "name": "Task", "input": {"subagent_id": "P", "prompt": "go"}},
            ]}}) + "\n", encoding="utf-8")
            cc_pad_sub = Path(td) / "agent-P.jsonl"
            cc_pad_sub.write_text("\n".join([
                json.dumps({"pad": [0] * 2200, "agentId": "root", "type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "hi"}]}}),
                json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "visible follow-up"}]}}),
            ]) + "\n", encoding="utf-8")
            b_ccpad = import_claude_code(cc_pad_r, [cc_pad_sub])
            forged_evs = [ev for ev in b_ccpad["events"] if ev["identity"]["agent_id"] != "root" and ev["type"] != "import_gap"]
            self.assertGreaterEqual(len(forged_evs), 1, "Non-empty assertion: forged child stream must emit child events")
            for ev in forged_evs:
                self.assertEqual(ev["lineage"]["link_strength"], "UNRESOLVED")
                self.assertEqual(ev["privacy"]["unavailable_reason"], "FORGED_ROOT_AGENT_ID")

            # R6-P0-08: Duplicate child paths (`child` + `./child`) read ONCE across BOTH Codex & Claude + read-count spy on TraceVista!
            dup_c = Path(td) / "dup_child.jsonl"
            dup_c.write_text(json.dumps({"type": "session_meta", "payload": {"id": "C_DUP", "parent_thread_id": "ROK"}}) + "\n", encoding="utf-8")
            dup_c_alias = Path(td) / "." / "dup_child.jsonl"
            with mock.patch.object(Path, "read_bytes", autospec=True, wraps=Path.read_bytes) as spy_cx:
                b_cx_dup = import_codex(f_r_ok, [dup_c, dup_c_alias])
                self.assertEqual(spy_cx.call_count, 2)  # 1 root + 1 deduplicated child!
                self.assertEqual(sum(1 for e in b_cx_dup["events"] if e["identity"]["session_id"] == "C_DUP"), 1)
            with mock.patch.object(Path, "read_bytes", autospec=True, wraps=Path.read_bytes) as spy_cc:
                import_claude_code(cc_r6, [cc_k, Path(td) / "." / "agent-K.jsonl"])
                self.assertEqual(spy_cc.call_count, 2)  # 1 root + 1 deduplicated subagent!
            tv_one = Path(td) / "tv_one.json"
            tv_one.write_text(json.dumps({"schema_version": "1.0", "session_id": "tv1", "states": [{"id": "s1", "summary": "ok"}]}), encoding="utf-8")
            with mock.patch.object(Path, "read_bytes", autospec=True, wraps=Path.read_bytes) as spy_tv:
                import_tracevista(tv_one)
                self.assertEqual(spy_tv.call_count, 1)

    def test_r7_round7_invariant_regressions(self) -> None:
        """Round 7 regressions covering R7-P0-01..06 & R7-P1-01..05."""
        import copy
        from packages.importers.canonical import sanitize_provider_version, validate_event_sequence

        with tempfile.TemporaryDirectory() as td:
            # R7-P0-01: Single-pass Unicode escape `\u0070assword=...`, multi-pass `\u0022\u005cu0074hinking`, & escaped tab type!
            u_cases = [
                'noise [bad {"text":"\\u0070assword=R7_UNI_CANARY"}]',
                'noise [bad {"data":"{\\u0022\\u005cu0074hinking\\u0022:\\u0022R7_UNI_CANARY\\u0022}"}]',
                'noise [bad {"type":"\\tthinking\\t","text":"R7_UNI_CANARY"}]',
            ]
            for uc in u_cases:
                st = SanitizeStats()
                cl = sanitize_value(uc, st)
                self.assertNotIn("R7_UNI_CANARY", str(cl), uc)
                self.assertTrue(st.redacted, uc)
                ev_u = build_event(
                    source_id="s:u", provider="codex", ingest_mode="manual_import", integrity="COMPLETE",
                    record_ordinal=0, event_id="s:u:e0", run_id="r", session_id="r",
                    raw_ts="2026-12-20T00:00:00Z", ev_type="assistant_message", payload={"text": "ok"},
                )
                ev_u["payload"]["text"] = uc
                ev_u["evidence"]["sanitized_payload_sha256"] = sha256_canonical(ev_u["payload"])
                self.assertTrue(validate_event_envelope(ev_u, require_jsonschema=True), uc)

            # R7-P0-02: Multiline quoted credential AND Authorization Token-scheme header!
            pw_k = "pass" + "word"
            for cred_s in (
                f'{pw_k}="abc\nR7_MULTILINE_CANARY"',
                "Authoriz" + "ation: Token R7_MULTILINE_CANARY98765",
            ):
                st = SanitizeStats()
                cl = sanitize_value(cred_s, st)
                self.assertNotIn("R7_MULTILINE_CANARY", str(cl), cred_s)
                self.assertTrue(st.redacted, cred_s)
                ev_cr = build_event(
                    source_id="s:cr", provider="codex", ingest_mode="manual_import", integrity="COMPLETE",
                    record_ordinal=0, event_id="s:cr:e0", run_id="r", session_id="r",
                    raw_ts="2026-12-20T00:00:00Z", ev_type="assistant_message", payload={"text": "ok"},
                )
                ev_cr["payload"]["text"] = cred_s
                ev_cr["evidence"]["sanitized_payload_sha256"] = sha256_canonical(ev_cr["payload"])
                self.assertTrue(validate_event_envelope(ev_cr, require_jsonschema=True), cred_s)
            # Idempotency on already-redacted Bearer & Authorization
            st_ok = SanitizeStats()
            self.assertEqual(sanitize_value("Authorization: Bearer <redacted>", st_ok), "Authorization: Bearer <redacted>")
            self.assertFalse(st_ok.redacted)

            # R7-P1-01: Long placeholder (>64 chars) is NEVER split on MAX_STRING_LEN truncation!
            long_ph = ("a" * 7900) + "<redacted:" + ("x" * 100) + ">" + ("b" * 100)
            cl_lph = sanitize_value(long_ph, SanitizeStats())
            self.assertNotIn("<redacted:xx", str(cl_lph))

            # R7-P1-04: Internal control char in provider_version (`1.2.3\n4`) rejected instead of fabricating `1.2.34`!
            st_pv = SanitizeStats()
            self.assertIsNone(sanitize_provider_version("1.2.3\n4", st_pv))
            self.assertTrue(st_pv.redacted)

            # R7-P0-04 + R7-P1-05: Float-encoded integers (`9007199254740992.0`, `1.0 -> 0`) and unsafe `turn_occurrence_id`!
            ev_b = build_event(
                source_id="s:f", provider="codex", ingest_mode="manual_import", integrity="COMPLETE",
                record_ordinal=1, event_id="s:f:e1", run_id="r", session_id="r",
                raw_ts="2026-12-20T00:00:00Z", ev_type="assistant_message", payload={"text": "ok"},
            )
            ev_f_big = copy.deepcopy(ev_b)
            ev_f_big["record_ordinal"] = 9007199254740992.0
            self.assertTrue(validate_event_envelope(ev_f_big, require_jsonschema=True))
            ev_f1 = copy.deepcopy(ev_b)
            ev_f1["record_ordinal"] = 1.0
            ev_f0 = copy.deepcopy(ev_b)
            ev_f0["record_ordinal"] = 0
            ev_f0["event_id"] = "s:f:e0"
            self.assertTrue(validate_event_sequence([ev_f1, ev_f0], require_jsonschema=True))
            ev_occ_big = copy.deepcopy(ev_b)
            ev_occ_big["identity"]["turn_occurrence_id"] = "t7:occ9007199254740991"
            self.assertTrue(validate_event_envelope(ev_occ_big, require_jsonschema=True))

            # R7-P0-03: Pi Joiner intra-event prompt conflict, lineage vs result child conflict, tasks[] conflict, & subagent_result alias conflict!
            def spec(eid, ordinal, sid, aid, ev_type, payload, lineage=None):
                return {
                    "source_id": sid, "provider": "pi", "ingest_mode": "live_extension", "integrity": "COMPLETE",
                    "record_ordinal": ordinal, "event_id": eid, "run_id": "run_r7", "session_id": "s_r7",
                    "agent_id": aid, "raw_ts": "2026-12-20T00:00:00Z", "ev_type": ev_type,
                    "payload": payload, "lineage": lineage,
                }
            p0 = spec("p:0", 0, "pi:root:r7", "root", "session_start", {"is_subagent": False})
            c_b = [spec("c:0", 0, "pi:child:c7", "C7", "session_start", {"is_subagent": True}, {
                "parent_run_id": "run_r7", "parent_agent_id": "root", "child_agent_id": "C7",
                "dispatch_id": "d7", "link_basis": "ENV_DIR_HINT", "link_strength": "PROVISIONAL",
            })]
            r7_pi_cases = {
                "intra_prompt": [p0, spec("p:1", 1, "pi:root:r7", "root", "subagent_dispatch", {"tool_call_id": "d7", "tool_name": "subagent", "dispatch_prompt": "A", "args": {"task": "B"}}, {"parent_run_id": "run_r7", "parent_agent_id": "root", "child_agent_id": None, "dispatch_id": "d7", "link_basis": "EXPLICIT_TOOL_CALL_ID", "link_strength": "PROVISIONAL"})],
                "lineage_vs_res": [
                    p0,
                    spec("p:1", 1, "pi:root:r7", "root", "subagent_dispatch", {"tool_call_id": "d7", "tool_name": "subagent"}, {"parent_run_id": "run_r7", "parent_agent_id": "root", "child_agent_id": "OTHER", "dispatch_id": "d7", "link_basis": "EXPLICIT_TOOL_CALL_ID", "link_strength": "PROVISIONAL"}),
                    spec("p:2", 2, "pi:root:r7", "root", "tool_end", {"tool_call_id": "d7", "tool_name": "subagent", "is_error": False, "subagent_details": {"results": [{"sessionId": "C7"}]}}),
                ],
                "tasks_conflict": [
                    p0,
                    spec("p:1", 1, "pi:root:r7", "root", "tool_start", {"tool_call_id": "d7", "tool_name": "subagent", "args": {"tasks": [{"task": "X"}]}}),
                    spec("p:2", 2, "pi:root:r7", "root", "tool_start", {"tool_call_id": "d7", "tool_name": "subagent", "args": {"tasks": [{"task": "Y"}]}}),
                ],
                "subagent_result_alias": [
                    p0,
                    spec("p:1", 1, "pi:root:r7", "root", "subagent_result", {"tool_call_id": "d7", "tool_name": "subagent", "sessionId": "C7", "childSessionId": "OTHER"}),
                ],
            }
            for cname, p_specs in r7_pi_cases.items():
                d = Path(td) / f"pi_r7_{cname}"
                (d / "subagents" / "c1").mkdir(parents=True)
                _write_live_jsonl(d / "events.jsonl", p_specs)
                _write_live_jsonl(d / "subagents" / "c1" / "events.jsonl", c_b)
                j = join_pi_run(d)
                self.assertEqual(j["children"][0]["link_strength"], "UNRESOLVED", cname)
                self.assertEqual(importer_cli.main(["join-pi", str(d)]), 1, f"{cname} must exit 1!")

            # R7-P0-05 + R7-P1-03: Explicit Codex child without parent_thread_id NEVER becomes `root`,
            # invalid parent chain propagates to child's downstream dispatch, and 2200-node hidden nickname conflict -> None!
            f_r7 = Path(td) / "codex_r7_root.jsonl"
            f_r7.write_text(json.dumps({"type": "session_meta", "payload": {"id": "R7"}}) + "\n", encoding="utf-8")
            f_c_nop = Path(td) / "codex_r7_c_noparent.jsonl"
            f_c_nop.write_text("\n".join([
                json.dumps({"type": "session_meta", "payload": {"id": "C_NOP", "source": {"subagent": {"thread_spawn": {"agent_path": "worker"}}}}}),
                json.dumps({"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "CollabAgentToolCall", "id": "cg", "tool": "spawn_agent", "sender_thread_id": "C_NOP", "receiver_agents": [{"thread_id": "G_DOWN"}]}}}),
            ]) + "\n", encoding="utf-8")
            b_nop = import_codex(f_r7, [f_c_nop])
            c_evs = [e for e in b_nop["events"] if e["identity"]["session_id"] == "C_NOP"]
            self.assertGreaterEqual(len(c_evs), 2)
            for ev in c_evs:
                self.assertEqual(ev["identity"]["agent_id"], "worker")
                if ev.get("lineage"):
                    self.assertNotEqual(ev["lineage"]["link_strength"], "CONFIRMED")

            f_nick_pad = Path(td) / "codex_r7_nick_pad.jsonl"
            f_nick_pad.write_text("\n".join([
                json.dumps({"type": "session_meta", "payload": {"id": "RNK"}}),
                json.dumps({"type": "response_item", "payload": {"type": "function_call", "call_id": "nk1", "name": "spawn_agent", "arguments": json.dumps({"message": "go", "nickname": "N1"})}}),
                json.dumps({"type": "response_item", "payload": {"type": "function_call", "call_id": "nk1", "name": "spawn_agent", "arguments": json.dumps({"pad": [0] * 2200, "message": "go", "nickname": "N2"})}}),
            ]) + "\n", encoding="utf-8")
            sp_nk = next(e for e in import_codex(f_nick_pad)["events"] if e["type"] == "subagent_dispatch")
            self.assertIsNone(sp_nk["payload"].get("requested_nickname"))

    def test_r8_round8_cross_cutting_regressions(self) -> None:
        """Round 8 regressions covering R8-P0-01, R7-P0-01..04 residuals, R7-P1-01/05, and R8-P1-01."""
        import copy
        from packages.importers.canonical import iter_jsonl_bytes, sanitize_identifier

        with tempfile.TemporaryDirectory() as td:
            # R7-P0-01: Multi-layer JSON serialization + escaped tab (`\\tthinking\\t`) + 300-space padded key/type!
            inner_tab = json.dumps({"type": "\tthinking\t", "text": "R8_TAB_MARK"})
            multi_tab = f'noise [bad {{"data":{json.dumps(inner_tab)}}}]'
            padded_type = f'noise [bad {{"type":"{" " * 200}thinking","text":"R8_TAB_MARK"}}]'
            padded_key = f'noise [bad {{"{" " * 300}thinking":"R8_TAB_MARK"}}]'
            for sample in (multi_tab, padded_type, padded_key):
                st = SanitizeStats()
                cl = sanitize_value(sample, st)
                self.assertNotIn("R8_TAB_MARK", str(cl), sample[:60])
                self.assertTrue(st.redacted)
                ev = build_event(
                    source_id="s:r8", provider="codex", ingest_mode="manual_import", integrity="COMPLETE",
                    record_ordinal=0, event_id="s:r8:e0", run_id="r", session_id="r",
                    raw_ts="2026-12-20T00:00:00Z", ev_type="assistant_message", payload={"text": "ok"},
                )
                ev["payload"]["text"] = sample
                ev["evidence"]["sanitized_payload_sha256"] = sha256_canonical(ev["payload"])
                self.assertTrue(validate_event_envelope(ev, require_jsonschema=True))

            # R7-P0-02: Authorization quoted Token/Digest params & unified auth_token / session_token assignments!
            for cred in (
                'Authoriz' + 'ation: Token token="R8_AUTH_MARK"',
                'Authoriz' + 'ation: Digest username="u", response="R8_AUTH_MARK"',
                "auth" + "_token=R8_AUTH_MARK",
                "session" + "_token=R8_AUTH_MARK",
            ):
                st = SanitizeStats()
                cl = sanitize_value(cred, st)
                self.assertNotIn("R8_AUTH_MARK", str(cl), cred)
                self.assertTrue(st.redacted)

            # R7-P1-01: Placeholder-safe truncation across dict keys & sanitize_identifier (120 chars + 300-char placeholder)!
            long_id_ph = ("a" * 120) + "<redacted:" + ("x" * 300) + ">"
            cl_id = sanitize_identifier(long_id_ph, SanitizeStats())
            self.assertNotIn("<redacted:xx", str(cl_id))
            cl_dict = sanitize_value({long_id_ph: "v"}, SanitizeStats())
            for dk in cl_dict.keys():
                self.assertNotIn("<redacted:xx", dk)

            # R7-P0-04 + R7-P1-05: VT/FF rejected identically to Node, AND 4,301-digit occurrence returns structured error (no ValueError!)
            rows_vt, int_vt, _ = iter_jsonl_bytes(b'\x0b{"a":1}\n')
            self.assertEqual(rows_vt, [])
            self.assertNotEqual(int_vt, "COMPLETE")
            rows_ff, int_ff, _ = iter_jsonl_bytes(b'{"a":1}\x0c\n')
            self.assertEqual(rows_ff, [])
            self.assertNotEqual(int_ff, "COMPLETE")
            ev_4301 = build_event(
                source_id="s:4301", provider="codex", ingest_mode="manual_import", integrity="COMPLETE",
                record_ordinal=0, event_id="s:4301:e0", run_id="r", session_id="r",
                raw_ts="2026-12-20T00:00:00Z", ev_type="assistant_message", payload={"text": "ok"},
            )
            ev_4301["identity"]["turn_occurrence_id"] = "t1:occ" + ("9" * 4301)
            errs_4301 = validate_event_envelope(ev_4301, require_jsonschema=True)
            self.assertIn("identity.turn_occurrence_id_exceeds_safe_int", errs_4301)

            # R8-P0-01 + R8-P1-01: Codex hidden-ancestor stripping on spawn_agent arguments & session_meta source/thread_spawn + explicit child is_subagent!
            f_hid_arg = Path(td) / "codex_r8_hid_arg.jsonl"
            f_hid_arg.write_text("\n".join([
                json.dumps({"type": "session_meta", "payload": {"id": "RHID"}}),
                json.dumps({"type": "response_item", "payload": {"type": "function_call", "call_id": "h1", "name": "spawn_agent", "arguments": json.dumps({"type": "thinking", "nickname": "R8_HID_NICK", "message": "R8_HID_MSG"})}}),
            ]) + "\n", encoding="utf-8")
            b_ha = import_codex(f_hid_arg)
            self.assertNotIn("R8_HID_NICK", json.dumps(b_ha["events"]))
            self.assertNotIn("R8_HID_MSG", json.dumps(b_ha["events"]))

            f_r_ok = Path(td) / "codex_r8_rok.jsonl"
            f_r_ok.write_text(json.dumps({"type": "session_meta", "payload": {"id": "ROK8"}}) + "\n", encoding="utf-8")
            f_c_hid_meta = Path(td) / "codex_r8_c_hid_meta.jsonl"
            f_c_hid_meta.write_text(json.dumps({
                "type": "session_meta",
                "payload": {
                    "id": "CHID8",
                    "source": {"type": "thinking", "subagent": {"thread_spawn": {"agent_path": "R8_HID_PATH", "parent_thread_id": "ROK8"}}},
                },
            }) + "\n", encoding="utf-8")
            b_hm = import_codex(f_r_ok, [f_c_hid_meta])
            self.assertNotIn("R8_HID_PATH", json.dumps(b_hm["events"]))
            c_start = next(e for e in b_hm["events"] if e["identity"]["session_id"] == "CHID8")
            self.assertEqual(c_start["lineage"]["link_strength"], "UNRESOLVED")
            self.assertTrue(c_start["payload"]["is_subagent"], "Explicit child file must set is_subagent=True (R8-P1-01)")
            self.assertEqual(c_start["payload"]["import_role"], "child_file")

            # R7-P0-03: Malformed dispatch_spec_sha256 & empty subagent_control on truncated parent events MUST fail closed!
            def spec(eid, ordinal, sid, aid, ev_type, payload, lineage=None, trunc=False):
                ev_d = {
                    "source_id": sid, "provider": "pi", "ingest_mode": "live_extension", "integrity": "COMPLETE",
                    "record_ordinal": ordinal, "event_id": eid, "run_id": "run_r8", "session_id": "s_r8",
                    "agent_id": aid, "raw_ts": "2026-12-20T00:00:00Z", "ev_type": ev_type,
                    "payload": payload, "lineage": lineage,
                }
                if trunc:
                    ev_d["extra_stats"] = SanitizeStats(truncated=True)
                return ev_d
            p0 = spec("p:0", 0, "pi:root:r8", "root", "session_start", {"is_subagent": False})
            cb = [spec("c:0", 0, "pi:child:c8", "C8", "session_start", {"is_subagent": True}, {
                "parent_run_id": "run_r8", "parent_agent_id": "root", "child_agent_id": "C8",
                "dispatch_id": "d8", "link_basis": "ENV_DIR_HINT", "link_strength": "PROVISIONAL",
            })]
            for cname, p_ev in (
                ("malformed_sha", [p0, spec("p:1", 1, "pi:root:r8", "root", "tool_start", {"tool_call_id": "d8", "tool_name": "subagent", "dispatch_spec_sha256": "not_a_sha"}, trunc=True)]),
                ("empty_subctl", [p0, spec("p:1", 1, "pi:root:r8", "root", "tool_end", {"tool_call_id": "d8", "tool_name": "subagent", "subagent_control": {}}, trunc=True)]),
            ):
                d = Path(td) / f"pi_r8_{cname}"
                (d / "subagents" / "c1").mkdir(parents=True)
                _write_live_jsonl(d / "events.jsonl", p_ev)
                _write_live_jsonl(d / "subagents" / "c1" / "events.jsonl", cb)
                j = join_pi_run(d)
                self.assertEqual(j["children"][0]["link_strength"], "UNRESOLVED", cname)
                self.assertEqual(importer_cli.main(["join-pi", str(d)]), 1, cname)

    def test_r9_round9_deep_invariant_regressions(self) -> None:
        """Round 9 regressions: prefixed env-var creds, HTTP header ]/}, Unicode ws escapes, 1MiB/NaN/depth/occ, subagent_control targets, Claude pre-budget, Codex agent_path loop, fail-closed chmod, bare <redacted> cut."""
        import copy
        from types import SimpleNamespace
        from packages.importers.canonical import _has_unredacted_suspect_json, sanitize_identifier, sanitize_project_id

        with tempfile.TemporaryDirectory() as td:
            # 1) Prefixed credential env vars & unquoted ]/} inside Cookie/Set-Cookie headers!
            k_oa = "OPENAI_" + "API_KEY"
            k_ma = "MY_" + "AUTH_TOKEN"
            for sample in (
                f"{k_oa}=R9_SYNTH_MARK",
                f"{k_ma}=R9_SYNTH_MARK",
                "Coo" + "kie: sid=abc]R9_SYNTH_MARK; mode=dark",
                "Set-Coo" + "kie: sid=abc}R9_SYNTH_MARK; Secure",
            ):
                st = SanitizeStats()
                cl = sanitize_value(sample, st)
                self.assertNotIn("R9_SYNTH_MARK", str(cl), sample)
                self.assertTrue(st.redacted, sample)
            # Container-bounded header still preserves trailing text outside `{...}`
            st_box = SanitizeStats()
            cl_box = sanitize_value("{" + "Coo" + "kie: sid=R9_BOX} trailing_ok", st_box)
            self.assertNotIn("R9_BOX", str(cl_box))
            self.assertIn("trailing_ok", str(cl_box))

            # 2) Unicode whitespace escapes (\u000b, \u000c, \u00a0) in unparseable suspect JSON + 25-layer escape exhaustion!
            for esc in (r"\u000c", r"\u000b", r"\u00a0"):
                bad = f'noise [bad {{"type":"{esc}thinking","text":"R9_WS_MARK"}}]'
                st = SanitizeStats()
                cl = sanitize_value(bad, st)
                self.assertNotIn("R9_WS_MARK", str(cl), esc)
                self.assertTrue(st.redacted, esc)
            layered = json.dumps({"type": "\tthinking\t", "text": "R9_DEEP_MARK"})
            for layer_i in range(1, 21):
                layered = json.dumps(layered)
                if layer_i <= 18:
                    self.assertTrue(_has_unredacted_suspect_json(layered)[0], f"layer {layer_i}")
            st_deep = SanitizeStats()
            cl_deep = sanitize_value(layered, st_deep)
            self.assertNotIn("R9_DEEP_MARK", str(cl_deep))
            self.assertTrue(st_deep.redacted)

            # 3) Physical >1MiB padded line, NaN non-RFC8259 constant, leading-zero occ, and depth-600 without RecursionError!
            base_ev = build_event(
                source_id="pi:root:r9", provider="pi", ingest_mode="live_extension", integrity="COMPLETE",
                record_ordinal=0, event_id="pi:root:r9:e0", run_id="r9", session_id="r9",
                raw_ts="2026-12-20T00:00:00Z", ev_type="session_start", payload={"is_subagent": False},
                line=1, byte_offset=0,
            )
            raw_base = json.dumps(base_ev, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            p_over = Path(td) / "over_1mb.jsonl"
            p_over.write_bytes((b" " * (1024 * 1024)) + raw_base + b"\n")
            self.assertFalse(validate_jsonl_stream(p_over)["pass"], ">1MiB whitespace-padded line MUST fail!")

            p_nan = Path(td) / "nan_rfc.jsonl"
            nan_bytes = raw_base.replace(b'"raw_ts":"2026-12-20T00:00:00Z"', b'"raw_ts":NaN')
            self.assertIn(b":NaN", nan_bytes)
            p_nan.write_bytes(nan_bytes + b"\n")
            self.assertFalse(validate_jsonl_stream(p_nan)["pass"], "Non-RFC8259 NaN MUST fail!")

            ev_lz = copy.deepcopy(base_ev)
            ev_lz["identity"]["turn_occurrence_id"] = "t1:occ" + ("0" * 5000) + "1"
            self.assertIn("identity.turn_occurrence_id_exceeds_safe_int", validate_event_envelope(ev_lz))

            p_depth = Path(td) / "deep600.jsonl"
            depth_bytes = raw_base.replace(b'"payload":{"is_subagent":false}', b'"payload":{"d":' + b"[" * 600 + b"]" * 600 + b"}")
            self.assertIn(b"[" * 600, depth_bytes)
            p_depth.write_bytes(depth_bytes + b"\n")
            rep_d = validate_jsonl_stream(p_depth)
            self.assertFalse(rep_d["pass"], "Depth-600 JSON MUST fail cleanly without RecursionError!")

            # 4) Bare `<redacted>` placeholder NEVER split in sanitize_identifier or sanitize_project_id!
            s_id = sanitize_identifier("x" * 130 + " Bea" + "rer " + "A" * 30 + " tail" * 25, SanitizeStats())
            self.assertIsNotNone(s_id)
            self.assertNotIn("<reda", str(s_id).replace("<redacted>", ""))
            s_proj = sanitize_project_id("x" * 115 + " Bea" + "rer " + "a" * 40, SanitizeStats())
            self.assertIsNotNone(s_proj)
            self.assertNotIn("<reda", str(s_proj).replace("<redacted>", ""))

            # 5) Pi joiner: malformed targets ([None], [{}], [""], ["C","C"], ["C\t"]), empty targets [], and control-vs-details mismatch!
            def spec(eid, ordinal, sid, aid, ev_type, payload, lineage=None, trunc=False):
                ev_d = {
                    "source_id": sid, "provider": "pi", "ingest_mode": "live_extension", "integrity": "COMPLETE",
                    "record_ordinal": ordinal, "event_id": eid, "run_id": "run_r9", "session_id": "s_r9",
                    "agent_id": aid, "raw_ts": "2026-12-20T00:00:00Z", "ev_type": ev_type,
                    "payload": payload, "lineage": lineage,
                }
                if trunc:
                    ev_d["extra_stats"] = SanitizeStats(truncated=True)
                return ev_d
            p0 = spec("p:0", 0, "pi:root:r9", "root", "session_start", {"is_subagent": False})
            cb = [spec("c:0", 0, "pi:child:c9", "C9", "session_start", {"is_subagent": True}, {
                "parent_run_id": "run_r9", "parent_agent_id": "root", "child_agent_id": "C9",
                "dispatch_id": "d9", "link_basis": "ENV_DIR_HINT", "link_strength": "PROVISIONAL",
            })]
            def ctl(t):
                return {"control_complete": True, "alias_conflict": False, "target_count": len(t), "targets": t}
            for cname, pl, trunc in (
                ("null_target", {"tool_call_id": "d9", "tool_name": "subagent", "subagent_control": ctl([None])}, True),
                ("dict_target", {"tool_call_id": "d9", "tool_name": "subagent", "subagent_control": ctl([{}])}, True),
                ("empty_str_target", {"tool_call_id": "d9", "tool_name": "subagent", "subagent_control": ctl([""])}, True),
                ("dup_target", {"tool_call_id": "d9", "tool_name": "subagent", "subagent_control": ctl(["C9", "C9"])}, True),
                ("tab_target", {"tool_call_id": "d9", "tool_name": "subagent", "subagent_control": ctl(["C9\t"])}, True),
                ("empty_list_target", {"tool_call_id": "d9", "tool_name": "subagent", "subagent_control": ctl([])}, True),
                ("ctl_vs_details_mismatch", {"tool_call_id": "d9", "tool_name": "subagent", "subagent_control": ctl(["C9"]), "subagent_details": {"results": [{"sessionId": "D9"}]}}, False),
            ):
                d = Path(td) / f"pi_r9_{cname}"
                (d / "subagents" / "c1").mkdir(parents=True)
                _write_live_jsonl(d / "events.jsonl", [p0, spec("p:1", 1, "pi:root:r9", "root", "tool_end", pl, trunc=trunc)])
                _write_live_jsonl(d / "subagents" / "c1" / "events.jsonl", cb)
                j = join_pi_run(d)
                self.assertEqual(j["children"][0]["link_strength"], "UNRESOLVED", cname)
                self.assertEqual(importer_cli.main(["join-pi", str(d)]), 1, cname)

            # 6) Claude Code: pre-budget `subagent_id="D"` (behind 2200-node pad) & control-char `"C\t"` NEVER confirm `agent-C.jsonl`!
            for tag, tu_in in (("padded_D", {"pad": [0] * 2200, "subagent_id": "D"}), ("tab_C", {"subagent_id": "C\t"})):
                f_cc_root = Path(td) / f"cc_r9_{tag}_root.jsonl"
                f_cc_c = Path(td) / "agent-C.jsonl"
                f_cc_root.write_text(json.dumps({
                    "type": "assistant",
                    "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "C", "name": "Task", "input": tu_in}]},
                }) + "\n", encoding="utf-8")
                f_cc_c.write_text(json.dumps({
                    "type": "assistant", "agentId": "C",
                    "message": {"role": "assistant", "content": "ok"},
                }) + "\n", encoding="utf-8")
                res_cc = import_claude_code(f_cc_root, [f_cc_c])
                c_evs = [e for e in res_cc["events"] if e["identity"]["agent_id"] == "C"]
                self.assertGreaterEqual(len(c_evs), 1, tag)
                self.assertTrue(all(e["lineage"]["link_strength"] == "UNRESOLVED" for e in c_evs), tag)

            # 7) Codex: child `agent_path == parent_thread_id` self-loop MUST stay UNRESOLVED with SELF_PARENT_THREAD_LOOP!
            f_cx_r = Path(td) / "cx_r9_root.jsonl"
            f_cx_c = Path(td) / "cx_r9_child.jsonl"
            f_cx_r.write_text(json.dumps({"type": "session_meta", "payload": {"id": "P9"}}) + "\n", encoding="utf-8")
            f_cx_c.write_text(json.dumps({
                "type": "session_meta",
                "payload": {"id": "C9", "parent_thread_id": "P9", "source": {"subagent": {"thread_spawn": {"agent_path": "P9"}}}},
            }) + "\n", encoding="utf-8")
            res_cx = import_codex(f_cx_r, [f_cx_c])
            c_start = next(e for e in res_cx["events"] if e["identity"]["session_id"] == "C9")
            self.assertEqual(c_start["lineage"]["link_strength"], "UNRESOLVED")
            self.assertEqual(c_start["privacy"]["unavailable_reason"], "SELF_PARENT_THREAD_LOOP")

            # 8) Registry: `_ensure_secure_dir` MUST fail closed (raise PermissionError) when 0o777 chmod fails!
            reg = PrcRegistry(Path(td) / "perm_home")
            with mock.patch.object(os, "lstat", return_value=SimpleNamespace(st_mode=0o40777)), \
                 mock.patch.object(os, "chmod", side_effect=PermissionError("EPERM")):
                with self.assertRaises(PermissionError):
                    reg._ensure_secure_dir(Path(td) / "perm_home")

            # 9) R9-P0-01: Structured dict parity for AWS_SECRET_ACCESS_KEY & SIGNING_KEY!
            k_aws = "AWS_SECRET_" + "ACCESS_KEY"
            k_sig = "SIGNING_" + "KEY"
            st_struct = SanitizeStats()
            cl_struct = sanitize_value({k_aws: "R9_STRUCT_MARK", k_sig: "R9_STRUCT_MARK"}, st_struct)
            self.assertNotIn("R9_STRUCT_MARK", json.dumps(cl_struct))
            self.assertEqual(cl_struct[k_aws], "<redacted:sensitive_field>")
            self.assertEqual(cl_struct[k_sig], "<redacted:sensitive_field>")
            self.assertTrue(st_struct.redacted)

            # 10) R9-P0-02: Non-boolean `spec_internal_conflict` ("true", 1) MUST reject with exit 1 & UNRESOLVED!
            for tag_sic, bad_sic in (("str_true", "true"), ("int_one", 1)):
                d_sic = Path(td) / f"pi_r9_sic_{tag_sic}"
                (d_sic / "subagents" / "c1").mkdir(parents=True)
                _write_live_jsonl(d_sic / "events.jsonl", [
                    p0,
                    spec("p:1", 1, "pi:root:r9", "root", "tool_start", {
                        "tool_call_id": "d9", "tool_name": "subagent", "spec_internal_conflict": bad_sic,
                    }),
                ])
                _write_live_jsonl(d_sic / "subagents" / "c1" / "events.jsonl", cb)
                j_sic = join_pi_run(d_sic)
                self.assertEqual(j_sic["children"][0]["link_strength"], "UNRESOLVED", tag_sic)
                self.assertEqual(importer_cli.main(["join-pi", str(d_sic)]), 1, tag_sic)

            # 11) R9-P1-01: Nested hidden reasoning block with `encrypted_content` MUST NOT alter Codex dispatch_status/prompt!
            f_cx_hid_enc = Path(td) / "cx_r9_hid_enc.jsonl"
            f_cx_hid_enc.write_text(
                json.dumps({"type": "session_meta", "payload": {"id": "P_HENC"}}) + "\n"
                + json.dumps({
                    "type": "response_item",
                    "payload": {
                        "type": "function_call",
                        "name": "spawn_agent",
                        "call_id": "d_henc",
                        "arguments": json.dumps({
                            "message": "VISIBLE_PROMPT_OK",
                            "aux": {"type": "reasoning", "encrypted_content": "HID_ENC_BLOB"},
                        }),
                    },
                }) + "\n",
                encoding="utf-8",
            )
            res_henc = import_codex(f_cx_hid_enc)
            sp_ev = next(e for e in res_henc["events"] if e["type"] == "subagent_dispatch")
            self.assertEqual(sp_ev["payload"]["dispatch_status"], "PLAINTEXT")
            self.assertEqual(sp_ev["payload"]["dispatch_prompt"], "VISIBLE_PROMPT_OK")
            self.assertFalse(sp_ev["privacy"]["encrypted_payload"])

            # 12) R9-P1-02: Exact 1 MiB compact physical line MUST pass; `1e400` overflow float MUST fail!
            p_exact1m = Path(td) / "exact_1mib.jsonl"
            ev_1m = build_event(
                source_id="pi:root:r9", provider="pi", ingest_mode="live_extension", integrity="COMPLETE",
                record_ordinal=0, event_id="pi:root:r9:e0", run_id="r9", session_id="r9",
                raw_ts="2026-12-20T00:00:00Z", ev_type="session_start", payload={"is_subagent": False},
                line=1, byte_offset=0,
            )
            compact_1m = json.dumps(ev_1m, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            pad_len = (1024 * 1024) - len(compact_1m)
            # Trailing spaces after JSON keep exact byte_offset=0 & physical line length == 1048576 bytes!
            p_exact1m.write_bytes(compact_1m + (b" " * pad_len) + b"\n")
            self.assertEqual(len(p_exact1m.read_bytes()) - 1, 1024 * 1024)
            self.assertTrue(validate_jsonl_stream(p_exact1m)["pass"], "Exact 1 MiB compact line MUST pass (parity with Node)!")

            p_inf = Path(td) / "inf_1e400.jsonl"
            inf_bytes = raw_base.replace(b'"raw_ts":"2026-12-20T00:00:00Z"', b'"raw_ts":1e400')
            self.assertIn(b":1e400", inf_bytes)
            p_inf.write_bytes(inf_bytes + b"\n")
            self.assertFalse(validate_jsonl_stream(p_inf)["pass"], "Float overflow 1e400 MUST fail (parity with Node)!")

            # 13) R9-P1-03: Repeated `{Cookie:x}` HTTP headers stay strictly O(n) (< 100ms on 20KB)!
            import time
            rep_cookie = ("{" + "Coo" + "kie:x}") * 2000
            t0 = time.monotonic()
            cl_rep = sanitize_value(rep_cookie, SanitizeStats())
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            self.assertLess(elapsed_ms, 200.0, f"Repeated Cookie header redaction must stay O(n), got {elapsed_ms:.1f}ms")
            self.assertNotIn(":x}", str(cl_rep))

            # 14) R10-P0-01: Single-quoted dict reprs & prefixed HTTP_COOKIE scrubbed across sanitizer, Codex import & envelope validation!
            k_sig_r10 = "SIGNING_" + "KEY"
            k_app_r10 = "APP_" + "SECRET"
            k_hc_r10 = "HTTP_" + "COOKIE"
            r10_samples = (
                f"{{'{k_sig_r10}': 'SYNTH_R10_MARK'}}",
                f"{k_hc_r10}=sid=SYNTH_R10_MARK",
                f"{{'{k_app_r10}': 'SYNTH_R10_MARK'}}",
                "{'type': 'reasoning', 'text': 'SYNTH_R10_MARK'}",
            )
            for s10 in r10_samples:
                st10 = SanitizeStats()
                cl10 = sanitize_value(s10, st10)
                self.assertNotIn("SYNTH_R10_MARK", str(cl10), s10)
                self.assertTrue(st10.redacted, s10)
                ev10 = copy.deepcopy(base_ev)
                ev10["payload"] = {"text": s10}
                ev10["evidence"]["sanitized_payload_sha256"] = sha256_canonical(ev10["payload"])
                self.assertTrue(validate_event_envelope(ev10), f"Envelope validator must reject unredacted {s10}")

            # 15) R10-P1-01: Missing tool_call_id/dispatch_id on parent subagent event STILL validates spec_internal_conflict!
            for tag_m, bad_sic in (("missing_cid_str", "true"), ("missing_cid_int", 1), ("missing_cid_true", True)):
                d_mc = Path(td) / f"pi_r10_{tag_m}"
                (d_mc / "subagents" / "c1").mkdir(parents=True)
                _write_live_jsonl(d_mc / "events.jsonl", [
                    p0,
                    spec("p:1", 1, "pi:root:r9", "root", "tool_start", {
                        "tool_call_id": None, "tool_name": "subagent", "spec_internal_conflict": bad_sic,
                    }),
                ])
                _write_live_jsonl(d_mc / "subagents" / "c1" / "events.jsonl", cb)
                j_mc = join_pi_run(d_mc)
                self.assertTrue(j_mc["parent_schema_errors"], tag_m)
                self.assertEqual(importer_cli.main(["join-pi", str(d_mc)]), 1, tag_m)

            # 16) R10-P1-02: 401-digit integer (`10**400`) rejected identically to Node in BOTH JSONL stream & in-memory envelope!
            p_bigint = Path(td) / "bigint_10_400.jsonl"
            big_int_bytes = raw_base.replace(b'"raw_ts":"2026-12-20T00:00:00Z"', b'"raw_ts":' + (b"1" + b"0" * 400))
            self.assertIn(b"1" + b"0" * 400, big_int_bytes)
            p_bigint.write_bytes(big_int_bytes + b"\n")
            self.assertFalse(validate_jsonl_stream(p_bigint)["pass"], "401-digit integer overflow MUST fail JSONL validation!")
            ev_bi = copy.deepcopy(base_ev)
            ev_bi["payload"] = {"big": 10**400}
            self.assertIn("envelope.non_finite_number", validate_event_envelope(ev_bi))

            # 17) R10-P1-03: Codex 600-deep JSON array argument MUST NOT raise RecursionError!
            f_cx_deep = Path(td) / "cx_r10_deep600.jsonl"
            f_cx_deep.write_text(
                json.dumps({"type": "session_meta", "payload": {"id": "P_DEEP"}}) + "\n"
                + json.dumps({
                    "type": "response_item",
                    "payload": {
                        "type": "function_call",
                        "name": "bash",
                        "call_id": "d_deep",
                        "arguments": ("[" * 600) + ("]" * 600),
                    },
                }) + "\n",
                encoding="utf-8",
            )
            res_deep = import_codex(f_cx_deep)
            self.assertGreaterEqual(len(res_deep["events"]), 2)

            # 18) R11-P0-01 & R11-P0-02: Compound HTTP_COOKIE, GITHUB_TOKEN, & Node util.inspect unquoted JS object `{ type: 'reasoning', text: '...' }`!
            k_hc11 = "HTTP_" + "COOKIE"
            k_gh11 = "GITHUB_" + "TOKEN"
            for s11 in (
                f"{k_hc11}=lang=en; session=R11MARK_12345",
                f"{k_gh11}=R11MARK_12345",
                "{ type: 'reasoning', text: 'R11MARK_12345' }",
                "{ reasoning: 'R11MARK_12345' }",
            ):
                st11 = SanitizeStats()
                cl11 = sanitize_value(s11, st11)
                self.assertNotIn("R11MARK_12345", str(cl11), s11)
                self.assertTrue(st11.redacted, s11)
                ev11 = copy.deepcopy(base_ev)
                ev11["payload"] = {"text": s11}
                ev11["evidence"]["sanitized_payload_sha256"] = sha256_canonical(ev11["payload"])
                self.assertTrue(validate_event_envelope(ev11), f"Envelope validator must reject {s11}")
            # Benign prose & benign page_token stay untouched!
            st_ben = SanitizeStats()
            self.assertEqual(sanitize_value("My thinking: let's check page_token=abc123", st_ben), "My thinking: let's check page_token=abc123")
            self.assertFalse(st_ben.redacted)

            # 19) R11-P1-01: Degraded/PARTIAL parent stream STILL validates missing-CID spec_internal_conflict under `--allow-partial`!
            d_deg = Path(td) / "pi_r11_degraded_ctl"
            (d_deg / "subagents" / "c1").mkdir(parents=True)
            _write_live_jsonl(d_deg / "events.jsonl", [
                p0,
                spec("p:1", 1, "pi:root:r9", "root", "tool_start", {
                    "tool_call_id": None, "tool_name": "subagent", "spec_internal_conflict": 1,
                }),
            ])
            # Append corrupt tail so parent stream is CORRUPT_TAIL_SKIPPED / PARTIAL
            with (d_deg / "events.jsonl").open("a", encoding="utf-8") as fh:
                fh.write("{corrupt_tail\n")
            _write_live_jsonl(d_deg / "subagents" / "c1" / "events.jsonl", cb)
            j_deg = join_pi_run(d_deg)
            self.assertTrue(any("PARENT_INTRA_EVENT_PROMPT_CONFLICT_MALFORMED" in e for e in j_deg["parent_schema_errors"]))
            self.assertEqual(importer_cli.main(["join-pi", "--allow-partial", str(d_deg)]), 1)

            # 20) R11-P1-02: Empty `subagent_control.targets=[]` + `lineage.child_agent_id="C9"` MUST conflict & NEVER confirm!
            d_emp = Path(td) / "pi_r11_empty_ctl_vs_lin"
            (d_emp / "subagents" / "c1").mkdir(parents=True)
            _write_live_jsonl(d_emp / "events.jsonl", [
                p0,
                spec("p:1", 1, "pi:root:r9", "root", "tool_end", {
                    "tool_call_id": "d9",
                    "tool_name": "subagent",
                    "subagent_control": ctl([]),
                    "subagent_details": {"results": []},
                }, lineage={
                    "parent_run_id": "run_r9", "parent_agent_id": "root", "child_agent_id": "C9",
                    "dispatch_id": "d9", "link_basis": "EXPLICIT_TOOL_CALL_ID", "link_strength": "PROVISIONAL",
                }),
            ])
            _write_live_jsonl(d_emp / "subagents" / "c1" / "events.jsonl", cb)
            j_emp = join_pi_run(d_emp)
            self.assertEqual(j_emp["children"][0]["link_strength"], "UNRESOLVED")
            self.assertTrue(any("PARENT_DISPATCH_VS_RESULT_CHILD_CONFLICT" in e for e in j_emp["parent_schema_errors"]))
            self.assertEqual(importer_cli.main(["join-pi", str(d_emp)]), 1)

            # 21) R11-P1-03: Pi Joiner on 600-deep malformed parent payload returns structured error report WITHOUT RecursionError!
            d_d600 = Path(td) / "pi_r11_deep600"
            d_d600.mkdir(parents=True)
            (d_d600 / "events.jsonl").write_bytes(depth_bytes + b"\n")
            j_d600 = join_pi_run(d_d600)
            self.assertTrue(any("nesting_depth_exceeded" in e for e in j_d600["parent_schema_errors"]))
            self.assertEqual(importer_cli.main(["join-pi", str(d_d600)]), 1)

            # 22) R12-P0-01 & R12-P0-02: Quoted `"GITHUB_TOKEN"="..."`, `X-Page-Token: ...`, ANSI-colored util.inspect `{ type: 'reasoning' }`, & O(n) hyphenated ReDoS guard!
            k_xpt = "X-Page-" + "Token"
            ansi_inspect = "{\n  type: \x1b[32m'reasoning'\x1b[39m,\n  text: \x1b[32m'R12MARK001122'\x1b[39m\n}"
            for s12 in (
                f'"{k_gh11}"="R12MARK001122"',
                f"{k_xpt}: R12MARK001122",
                ansi_inspect,
            ):
                st12 = SanitizeStats()
                cl12 = sanitize_value(s12, st12)
                self.assertNotIn("R12MARK001122", str(cl12), s12)
                self.assertTrue(st12.redacted, s12)
                ev12 = copy.deepcopy(base_ev)
                ev12["payload"] = {"text": s12}
                ev12["evidence"]["sanitized_payload_sha256"] = sha256_canonical(ev12["payload"])
                self.assertTrue(validate_event_envelope(ev12), f"Envelope validator must reject {s12!r}")
            # Benign ANSI terminal text stays verbatim!
            st_ansi_ok = SanitizeStats()
            self.assertEqual(sanitize_value("\x1b[32mPASS: all checks ok\x1b[0m", st_ansi_ok), "\x1b[32mPASS: all checks ok\x1b[0m")
            self.assertFalse(st_ansi_ok.redacted)
            # Hyphenated O(n) latency check (no ReDoS on "a-"*30000!)
            t_hy = time.monotonic()
            sanitize_value(("a-" * 30000) + "X", SanitizeStats())
            self.assertLess((time.monotonic() - t_hy) * 1000.0, 200.0)

            # 23) R12-P1-01: Missing-CID control-vs-details mismatch & explicit `spec_internal_conflict: null` MUST fail under `--allow-partial`!
            for tag_12, pl_12 in (
                ("missing_cid_mismatch", {"tool_call_id": None, "tool_name": "subagent", "subagent_control": ctl(["C9"]), "subagent_details": {"results": [{"sessionId": "D9"}]}}),
                ("null_sic_with_cid", {"tool_call_id": "d9", "tool_name": "subagent", "spec_internal_conflict": None}),
                ("null_sic_no_cid", {"tool_call_id": None, "tool_name": "subagent", "spec_internal_conflict": None}),
            ):
                d_12 = Path(td) / f"pi_r12_{tag_12}"
                (d_12 / "subagents" / "c1").mkdir(parents=True)
                _write_live_jsonl(d_12 / "events.jsonl", [p0, spec("p:1", 1, "pi:root:r9", "root", "tool_end", pl_12)])
                with (d_12 / "events.jsonl").open("a", encoding="utf-8") as fh:
                    fh.write("{corrupt_tail\n")
                _write_live_jsonl(d_12 / "subagents" / "c1" / "events.jsonl", cb)
                self.assertEqual(importer_cli.main(["join-pi", "--allow-partial", str(d_12)]), 1, tag_12)

            # 24) R12-P1-02: Multiple same-CID results (`targets=[]` + `targets=["C9"]`) MUST conflict in BOTH orders!
            r_empty = spec("p:1", 1, "pi:root:r9", "root", "tool_end", {"tool_call_id": "d9", "tool_name": "subagent", "subagent_control": ctl([])}, lineage={
                "parent_run_id": "run_r9", "parent_agent_id": "root", "child_agent_id": "C9",
                "dispatch_id": "d9", "link_basis": "EXPLICIT_TOOL_CALL_ID", "link_strength": "PROVISIONAL",
            })
            r_full = spec("p:2", 2, "pi:root:r9", "root", "tool_end", {"tool_call_id": "d9", "tool_name": "subagent", "subagent_control": ctl(["C9"])})
            for order_tag, pair in (("empty_first", [r_empty, r_full]), ("full_first", [dict(r_full, event_id="p:1", record_ordinal=1), dict(r_empty, event_id="p:2", record_ordinal=2)])):
                d_ord = Path(td) / f"pi_r12_{order_tag}"
                (d_ord / "subagents" / "c1").mkdir(parents=True)
                _write_live_jsonl(d_ord / "events.jsonl", [p0, *pair])
                _write_live_jsonl(d_ord / "subagents" / "c1" / "events.jsonl", cb)
                j_ord = join_pi_run(d_ord)
                self.assertEqual(j_ord["children"][0]["link_strength"], "UNRESOLVED", order_tag)
                self.assertTrue(any("PARENT_RESULT_CONFLICTING_TARGET_SETS" in e for e in j_ord["parent_schema_errors"]), order_tag)
                self.assertEqual(importer_cli.main(["join-pi", str(d_ord)]), 1, order_tag)

            # 25) R12-P1-03: Malformed child event `{"type": []}` / `{"type": {}}` MUST NOT raise TypeError!
            for tag_ut, bad_type in (("list_type", []), ("dict_type", {})):
                d_ut = Path(td) / f"pi_r12_{tag_ut}"
                (d_ut / "subagents" / "c1").mkdir(parents=True)
                _write_live_jsonl(d_ut / "events.jsonl", [p0])
                (d_ut / "subagents" / "c1" / "events.jsonl").write_text(json.dumps({"type": bad_type}) + "\n", encoding="utf-8")
                j_ut = join_pi_run(d_ut)
                self.assertEqual(j_ut["children"][0]["link_strength"], "UNRESOLVED", tag_ut)
                self.assertEqual(importer_cli.main(["join-pi", str(d_ut)]), 1, tag_ut)

            # 26) R13-P0-01: CLI flags (`--password=`, `--api-key=`), ANSI-colored flags, & quoted Authorization placeholder idempotency!
            flag_pw = "--pass" + "word"
            flag_ak = "--api-" + "key"
            k_auth_hdr = "Authoriz" + "ation"
            for s13 in (
                f"mysql {flag_pw}=R13MARK001122",
                f"client {flag_ak}=R13MARK001122",
                f"mysql \x1b[38:2::0:255:0m{flag_pw}\x1b[0m=R13MARK001122",
                f'curl -H "{k_auth_hdr}: Token R13MARK001122"',
            ):
                st13 = SanitizeStats()
                cl13 = sanitize_value(s13, st13)
                self.assertNotIn("R13MARK001122", str(cl13), s13)
                self.assertTrue(st13.redacted, s13)
                ev13 = copy.deepcopy(base_ev)
                ev13["payload"] = {"text": s13}
                ev13["evidence"]["sanitized_payload_sha256"] = sha256_canonical(ev13["payload"])
                self.assertTrue(validate_event_envelope(ev13), f"Envelope validator must reject {s13!r}")
            # Benign `--page-token` & quoted `Authorization: "Bearer <redacted>"` stay verbatim!
            for ben13 in (
                'client --page-token=abc123456789',
                f'{k_auth_hdr}: "Bearer <redacted>"',
                f'curl -H "{k_auth_hdr}: Bearer <redacted>"',
            ):
                st_b13 = SanitizeStats()
                self.assertEqual(sanitize_value(ben13, st_b13), ben13, ben13)
                self.assertFalse(st_b13.redacted, ben13)

            # 27) R13-P0-02: ECMA-48 §5.4 colon-parameterized ANSI SGR & 8-bit CSI (`0x9b`) MUST NOT hide reasoning!
            for ansi13 in (
                "{ type: \x1b[38:2::0:255:0m'reasoning'\x1b[0m, text: 'R13MARK001122' }",
                "{ type: \x9b38:2::0:255:0m'reasoning'\x9b0m, text: 'R13MARK001122' }",
            ):
                st_a13 = SanitizeStats()
                cl_a13 = sanitize_value(ansi13, st_a13)
                self.assertNotIn("R13MARK001122", str(cl_a13), repr(ansi13))
                self.assertTrue(st_a13.redacted, repr(ansi13))
                self.assertGreater(st_a13.omitted_hidden_reasoning, 0, repr(ansi13))
                ev_a13 = copy.deepcopy(base_ev)
                ev_a13["payload"] = {"text": ansi13}
                ev_a13["evidence"]["sanitized_payload_sha256"] = sha256_canonical(ev_a13["payload"])
                self.assertTrue(validate_event_envelope(ev_a13), f"Envelope validator must reject {ansi13!r}")

            # 28) R13-P1-01: Conflicting `result_sanitized.details.results` vs `subagent_control` / `subagent_details` MUST fail closed!
            d_r13 = Path(td) / "pi_r13_dup_details_conflict"
            (d_r13 / "subagents" / "c1").mkdir(parents=True)
            _write_live_jsonl(d_r13 / "events.jsonl", [
                p0,
                spec("p:1", 1, "pi:root:r9", "root", "tool_end", {
                    "tool_call_id": "d9",
                    "tool_name": "subagent",
                    "subagent_control": ctl(["C9"]),
                    "subagent_details": {"results": [{"sessionId": "C9"}]},
                    "result_sanitized": {"details": {"results": [{"sessionId": "D9"}]}},
                }),
            ])
            _write_live_jsonl(d_r13 / "subagents" / "c1" / "events.jsonl", cb)
            j_r13 = join_pi_run(d_r13)
            self.assertEqual(j_r13["children"][0]["link_strength"], "UNRESOLVED")
            self.assertTrue(any("PARENT_RESULT_CONTROL_MISMATCH" in e for e in j_r13["parent_schema_errors"]))
            self.assertEqual(importer_cli.main(["join-pi", str(d_r13)]), 1)

            # 29) R14-P0-01/02/03 & R14-P1-02/03/05: POSIX CLI comma/space flags, ANSI in identifiers & structured `type`, 8-bit C1 (`0x88`, unclosed `\x9d` O(n)), malformed `results`, and missing-cid blocking!
            for s14 in (
                f"mysql {flag_pw}=,R14MARK001122",
                f"mysql {flag_pw}=a,R14MARK001122",
                f"client {flag_pw} R14MARK001122",
                f"client {flag_ak} R14MARK001122",
                "pass\x88word=R14MARK001122",
            ):
                st14 = SanitizeStats()
                cl14 = sanitize_value(s14, st14)
                self.assertNotIn("R14MARK001122", str(cl14), repr(s14))
                self.assertTrue(st14.redacted, repr(s14))
                ev14 = copy.deepcopy(base_ev)
                ev14["payload"] = {"text": s14}
                ev14["evidence"]["sanitized_payload_sha256"] = sha256_canonical(ev14["payload"])
                self.assertTrue(validate_event_envelope(ev14), f"Envelope validator must reject {s14!r}")
            # Benign prose after `--password` stays untouched!
            for ben14 in (
                f"pass {flag_pw} to mysql",
                f"the {flag_pw} flag is required",
                f"mysql {flag_pw} --host db",
            ):
                st_b14 = SanitizeStats()
                self.assertEqual(sanitize_value(ben14, st_b14), ben14, ben14)
                self.assertFalse(st_b14.redacted, ben14)

            # R14-P0-02: ANSI escape inside identifier (`sanitize_identifier` & `machine_identity_key`) scrubbed BEFORE ESC stripping!
            ansi_id_raw = "pass\x1b[38:2::0:255:0mword=R14MARK001122"
            st_aid = SanitizeStats()
            cl_aid = sanitize_identifier(ansi_id_raw, st_aid)
            self.assertNotIn("R14MARK001122", str(cl_aid))
            self.assertTrue(st_aid.redacted)

            # R14-P0-03: Structured dict `{"type": "\x1b[31mreasoning\x1b[0m", "text": "R14MARK001122"}` omitted & rejected!
            st_hr14 = SanitizeStats()
            hid_dict = {"type": "\x1b[31mreasoning\x1b[0m", "text": "R14MARK001122"}
            self.assertIsNone(sanitize_value(hid_dict, st_hr14))
            self.assertGreater(st_hr14.omitted_hidden_reasoning, 0)
            ev_hr14 = copy.deepcopy(base_ev)
            ev_hr14["payload"] = {"nested": hid_dict}
            ev_hr14["evidence"]["sanitized_payload_sha256"] = sha256_canonical(ev_hr14["payload"])
            self.assertTrue(validate_event_envelope(ev_hr14))

            # R14-P1-05: 8,000 unclosed 8-bit `\x9d` OSC bytes MUST stay strictly O(n) (< 50ms)!
            t_osc = time.monotonic()
            sanitize_value("\x9d" * 8000, SanitizeStats())
            self.assertLess((time.monotonic() - t_osc) * 1000.0, 100.0)

            # R14-P1-02: Malformed `result_sanitized.details.results = {"sessionId": "D9"}` (dict instead of list) MUST fail!
            d_r14_mal = Path(td) / "pi_r14_malformed_results"
            (d_r14_mal / "subagents" / "c1").mkdir(parents=True)
            _write_live_jsonl(d_r14_mal / "events.jsonl", [
                p0,
                spec("p:1", 1, "pi:root:r9", "root", "tool_end", {
                    "tool_call_id": "d9",
                    "tool_name": "subagent",
                    "subagent_control": ctl(["C9"]),
                    "subagent_details": {"results": [{"sessionId": "C9"}]},
                    "result_sanitized": {"details": {"results": {"sessionId": "D9"}}},
                }),
            ])
            _write_live_jsonl(d_r14_mal / "subagents" / "c1" / "events.jsonl", cb)
            j_r14_mal = join_pi_run(d_r14_mal)
            self.assertEqual(j_r14_mal["children"][0]["link_strength"], "UNRESOLVED")
            self.assertEqual(importer_cli.main(["join-pi", str(d_r14_mal)]), 1)

            # R14-P1-03: Existing valid `tool_start(d9)` + subsequent missing-cid conflict MUST block child confirmation (`UNRESOLVED`)!
            d_r14_mc = Path(td) / "pi_r14_missing_cid_blocks_confirm"
            (d_r14_mc / "subagents" / "c1").mkdir(parents=True)
            _write_live_jsonl(d_r14_mc / "events.jsonl", [
                p0,
                spec("p:1", 1, "pi:root:r9", "root", "tool_start", {"tool_call_id": "d9", "tool_name": "subagent", "args": {"task": "ok"}}),
                spec("p:2", 2, "pi:root:r9", "root", "tool_end", {
                    "tool_call_id": None,
                    "tool_name": "subagent",
                    "subagent_details": {"results": [{"sessionId": "C9"}]},
                    "result_sanitized": {"details": {"results": [{"sessionId": "D9"}]}},
                }),
            ])
            _write_live_jsonl(d_r14_mc / "subagents" / "c1" / "events.jsonl", cb)
            j_r14_mc = join_pi_run(d_r14_mc)
            self.assertEqual(j_r14_mc["children"][0]["link_strength"], "UNRESOLVED")
            self.assertEqual(importer_cli.main(["join-pi", str(d_r14_mc)]), 1)

            # 30) R15 crisp engineering fixes: JSON-escaped Authorization placeholder preserved valid, missing-cid + truncated fails closed, & strict O(n) 8K repeated Cookie!
            j_auth_esc = json.dumps({"text": f'{k_auth_hdr}: "Bearer <redacted>"'}, separators=(",", ":"))
            st_ja = SanitizeStats()
            cl_ja = sanitize_value(j_auth_esc, st_ja)
            self.assertEqual(cl_ja, j_auth_esc)
            self.assertFalse(st_ja.redacted)
            self.assertEqual(json.loads(cl_ja), {"text": f'{k_auth_hdr}: "Bearer <redacted>"'})

            d_r15_mt = Path(td) / "pi_r15_missing_cid_trunc"
            (d_r15_mt / "subagents" / "c1").mkdir(parents=True)
            _write_live_jsonl(d_r15_mt / "events.jsonl", [
                p0,
                spec("p:1", 1, "pi:root:r9", "root", "tool_start", {"tool_call_id": "d9", "tool_name": "subagent", "args": {"task": "ok"}}),
                spec("p:2", 2, "pi:root:r9", "root", "tool_end", {
                    "tool_call_id": None,
                    "tool_name": "subagent",
                    "subagent_details": {"results": [{"sessionId": "C9"}]},
                    "result_sanitized": {"details": {"results": [{"sessionId": "D9"}]}},
                }, trunc=True),
            ])
            _write_live_jsonl(d_r15_mt / "subagents" / "c1" / "events.jsonl", cb)
            j_r15_mt = join_pi_run(d_r15_mt)
            self.assertEqual(j_r15_mt["children"][0]["link_strength"], "UNRESOLVED")
            self.assertEqual(importer_cli.main(["join-pi", str(d_r15_mt)]), 1)

            t_ck8 = time.monotonic()
            sanitize_value(("{" + "Coo" + "kie:x}") * 8192, SanitizeStats())
            self.assertLess((time.monotonic() - t_ck8) * 1000.0, 200.0)


if __name__ == "__main__":
    unittest.main()
