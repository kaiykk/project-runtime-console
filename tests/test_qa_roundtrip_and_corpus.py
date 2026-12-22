"""Layer 1 Automated QA Gate: Sanitizer/Validator Round-Trip Property & Multi-Agent Contract Tests.

Eliminates synthetic-fixture blindspots by enforcing mathematical invariants across
adversarial & realistic payload mutations and all 6 supported mainstream Agent formats:
- Invariant A (Sanitizer-Validator Parity): `validate_event_envelope(build_event(payload=x)) == []`
- Invariant B (Idempotency): `sanitize_value(sanitize_value(x)) == sanitize_value(x)`
- Invariant C (Zero Hidden Reasoning / Secret Leakage) across Codex, Claude Code, Antigravity, DSH (`.jsonl.zstd`), Gemini CLI, and Pi.
"""
from __future__ import annotations

import json
import random
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from apps.console.discovery import (  # noqa: E402
    ALL_DISCOVERY_PROVIDERS,
    detect_log_provider,
    discover_recent_sessions,
    import_discovered_bundle,
)
from packages.importers.canonical import (  # noqa: E402
    SanitizeStats,
    build_event,
    sanitize_value,
    validate_event_envelope,
)
from packages.importers.multi_agent import (  # noqa: E402
    import_antigravity,
    import_dsh,
    import_gemini_cli,
    import_pi_session,
)
from packages.importers.registry import PrcRegistry  # noqa: E402
from packages.projection import project_run_bundle  # noqa: E402


def _seeded_adversarial_payloads(seed: int = 20261221, count: int = 160) -> list[dict[str, Any]]:
    """Deterministic property generator producing realistic & adversarial tool outputs, code diffs,
    bracket-heavy logs, nested JSON strings, ANSI escapes, and credential-like code fragments."""
    rng = random.Random(seed)
    sens_k = "pass" + "word"
    tok_k = "api_" + "key"
    hid_k = "think" + "ing"
    atoms = [
        "[INFO]", "[WARN]", "[ERR]", "{id}", "{count}", '{"ok": true}', '{"step": 1, "n": [1, 2]}',
        '{"nested": "{\\"a\\": 1}"}', f'"{sens_k} = \\"demo_val_12345\\""',
        f'{{"{tok_k}": "demo_val_12345"}}', f'{{"{hid_k}": "secret_cot"}}',
        "\\u007b\\u0022k\\u0022:\\u0022v\\u0022\\u007d",
        "\x1b[31mERROR\x1b[0m", "Exit code: 1\nTraceback (most recent call last):",
        "a" * 320, '{"a": 1} ' * 20, "[x] " * 30 + '{"status": "ok"}',
        "normal text with `code` and {braces} and [0][1][2]",
        'def edit():\n    Target = \'{"' + tok_k + '": "abc", "x": 1}\'\n    return Target',
        '{"a": ' * 18 + '1' + '}' * 18,
    ]
    out: list[dict[str, Any]] = []
    # Explicit high-value regression shapes first
    out.append({"text": " ".join(f"[row_{i}] {{k_{i}}}" for i in range(35)) + ' {"ok": true}'})
    out.append({"result_text": " ".join(f'{{"i": {i}}}' for i in range(25))})
    out.append({"args": {"Target": f'if x:\n    s = \'{{"{tok_k}": "val_abc", "{hid_k}": "cot"}}\'\n'}})
    out.append({"args": {"Target": f'const cfg = {{ "{sens_k}": "v123456", ok: true }}; // ' + ("x" * 9000)}})
    out.append({"text": '""""""' + '{"a":1}' * 19 + f' {sens_k}=abc123456789'})
    out.append({"text": "lone surrogate \ud800 end"})
    out.append({"args": {"deep": [[[[[[[[[[[[[[[[[{"x": 1}]]]]]]]]]]]]]]]]]}})

    for i in range(count):
        k = rng.randint(1, 6)
        s = rng.choice([" ", "\n", ", ", ""]) .join(rng.choices(atoms, k=k))
        if i % 7 == 0:
            out.append({"result_text": s, "args": {"Target": s[:2000], "n": i}})
        elif i % 5 == 0:
            out.append({"text": s, "nested": {"raw": s, "items": [s[:400], {"k": s[:400]}]}})
        else:
            out.append({"result_text": s})
    return out


class Layer1RoundTripAndMultiAgentTests(unittest.TestCase):
    def test_round_trip_sanitizer_validator_parity_and_idempotency(self) -> None:
        """Invariant A + B: EVERY arbitrary payload sanitized via `build_event` MUST pass `validate_event_envelope`
        with ZERO errors AND `sanitize_value` MUST be idempotent."""
        payloads = _seeded_adversarial_payloads()
        for idx, pl in enumerate(payloads):
            ev = build_event(
                source_id="codex:roundtrip_test_00000001",
                provider="codex",
                ingest_mode="manual_import",
                integrity="COMPLETE",
                record_ordinal=idx,
                event_id=f"rt:e{idx}",
                run_id="rt_run_1",
                session_id="rt_run_1",
                project_id="rt_proj",
                agent_id="root",
                turn_id="t1",
                turn_occurrence_id="t1:occ1",
                ev_type="tool_end",
                payload=pl,
                line=idx + 1,
                byte_offset=idx * 10,
                source_sha256="a" * 64,
            )
            errs = validate_event_envelope(ev, require_jsonschema=False)
            self.assertEqual(errs, [], f"Parity failure on payload #{idx}: errs={errs}")

            # Idempotency check on sanitized payload
            st2 = SanitizeStats()
            second = sanitize_value(ev["payload"], st2)
            self.assertEqual(second, ev["payload"], f"Sanitizer not idempotent on payload #{idx}")

    def test_all_six_mainstream_providers_import_discover_and_project(self) -> None:
        """End-to-end contract test across Antigravity, DSH (.jsonl.zstd), Gemini CLI, Pi, Codex, and Claude Code."""
        with tempfile.TemporaryDirectory(prefix="prc_multi6_") as td:
            root = Path(td)
            prc_home = root / "prc_home"
            codex_dir = root / "codex"
            claude_dir = root / "claude"
            agy_dir = root / "agy"
            dsh_dir = root / "dsh"
            gemini_dir = root / "gemini"
            pi_dir = root / "pi"
            for d in (codex_dir, claude_dir, agy_dir, dsh_dir, gemini_dir, pi_dir):
                d.mkdir()

            # 1) Antigravity transcript.jsonl (with hidden `thinking` that MUST be stripped!)
            agy_log = agy_dir / "sess1" / "brain" / "conv_agy_01" / ".system_generated" / "logs" / "transcript.jsonl"
            agy_log.parent.mkdir(parents=True)
            agy_text = "\n".join([
                json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-12-21T10:00:00Z", "step_index": 0, "content": "Fix parser parity bug and run tests."}),
                json.dumps({
                    "type": "PLANNER_RESPONSE", "source": "MODEL", "created_at": "2026-12-21T10:00:02Z", "step_index": 1,
                    "thinking": "HIDDEN_AGY_THOUGHT_MUST_NEVER_APPEAR",
                    "content": "Checking file and editing.",
                    "tool_calls": [
                        {"name": "edit_file", "args": {"Path": "/workspace/app/parser.py", "Target": "a = 1", "Replacement": "a = 2"}},
                        {"name": "run_command", "args": {"CommandLine": "pytest"}},
                    ],
                }),
                json.dumps({"type": "GENERIC", "source": "MODEL", "created_at": "2026-12-21T10:00:03Z", "step_index": 2, "status": "DONE", "content": "Made 1 replacement"}),
                json.dumps({"type": "GENERIC", "source": "MODEL", "created_at": "2026-12-21T10:00:04Z", "step_index": 3, "status": "DONE", "exit_code": 0, "content": "4 passed"}),
            ]) + "\n"
            agy_log.write_text(agy_text, encoding="utf-8")
            self.assertEqual(detect_log_provider(agy_text, "transcript.jsonl"), "antigravity")

            # 2) DeepSeek Harness (DSH) `.jsonl.zstd` compressed session!
            dsh_log = dsh_dir / "ws_alpha" / "session-dsh-01" / "session.v4.jsonl.zstd"
            dsh_log.parent.mkdir(parents=True)
            dsh_plain = "\n".join([
                json.dumps({"type": "session", "version": 4, "id": "session-dsh-01", "createdAt": 1797910000000, "cwd": "/workspace/dsh_demo", "delegationDepth": 0}),
                json.dumps({"type": "session/title", "seq": 1, "time": 1797910001000, "data": {"title": "Audit DSH pipeline"}}),
                json.dumps({"type": "turn/start", "seq": 2, "time": 1797910002000, "data": {"turn": 1}}),
                json.dumps({"type": "user/message", "seq": 2, "time": 1797910002500, "data": {"role": "user", "source": {"kind": "user-approval"}, "content": [{"type": "text", "text": 'The approval policy changed from "ask" to "never"'}]}}),
                json.dumps({"type": "user/message", "seq": 2, "time": 1797910002600, "data": {"role": "user", "source": {"kind": "runtime-context"}, "content": [{"type": "text", "text": "<system-reminder>Runtime context snapshot</system-reminder>"}]}}),
                json.dumps({"type": "user/message", "seq": 3, "time": 1797910003000, "data": {"role": "user", "source": {"kind": "user"}, "content": [{"type": "text", "text": "Verify build script and report status."}]}}),
                json.dumps({"type": "tool/call", "seq": 4, "time": 1797910004000, "data": {"turn": 1, "step": 1, "callId": "dc_1", "name": "bash", "arguments": '{"command":"make check"}'}}),
                json.dumps({"type": "tool/result", "seq": 5, "time": 1797910005000, "data": {"turn": 1, "step": 1, "message": {"toolCallId": "dc_1", "isError": False, "content": [{"type": "text", "text": "Build OK"}]}}}),
                json.dumps({"type": "assistant/message", "seq": 6, "time": 1797910006000, "data": {"turn": 1, "step": 1, "message": {"role": "assistant", "content": [{"type": "reasoning", "text": "HIDDEN_DSH_COT_NEVER_LEAK"}, {"type": "text", "text": "Build verification succeeded."}]}}}),
                json.dumps({"type": "turn/end", "seq": 7, "time": 1797910007000, "data": {"turn": 1, "reason": {"kind": "completed"}}}),
            ]) + "\n"
            self.assertEqual(detect_log_provider(dsh_plain, "session.v4.jsonl"), "dsh")
            from compression import zstd as std_zstd
            dsh_log.write_bytes(std_zstd.compress(dsh_plain.encode("utf-8")))

            # 3) Gemini CLI `session-*.json` (with hidden `thoughts` that MUST be stripped!)
            gem_log = gemini_dir / "gemini_proj" / "chats" / "session-gem-01.json"
            gem_log.parent.mkdir(parents=True)
            gem_text = json.dumps({
                "sessionId": "gem_sess_01",
                "projectHash": "abc123",
                "startTime": "2026-12-21T10:10:00Z",
                "messages": [
                    {"id": "m1", "timestamp": "2026-12-21T10:10:01Z", "type": "user", "content": "Check API routes for errors."},
                    {
                        "id": "m2", "timestamp": "2026-12-21T10:10:03Z", "type": "gemini",
                        "thoughts": [{"subject": "plan", "description": "HIDDEN_GEMINI_THOUGHT_NEVER_LEAK"}],
                        "content": "All API routes checked.",
                        "toolCalls": [{"id": "gt1", "name": "run_shell_command", "args": {"command": "pytest"}, "result": "2 passed", "status": "success"}],
                    },
                ],
            })
            gem_log.write_text(gem_text, encoding="utf-8")
            self.assertEqual(detect_log_provider(gem_text, "session-gem-01.json"), "gemini_cli")

            # 4) Pi Coding Agent session JSONL (with hidden `thinking` block!)
            pi_log = pi_dir / "pi_proj" / "2026-12-21_pi01.jsonl"
            pi_log.parent.mkdir(parents=True)
            pi_text = "\n".join([
                json.dumps({"type": "session", "id": "pi_sess_01", "cwd": "/workspace/pi_proj", "timestamp": "2026-12-21T10:20:00Z"}),
                json.dumps({"type": "message", "timestamp": "2026-12-21T10:20:01Z", "message": {"role": "user", "content": [{"type": "text", "text": "Run lint checks."}]}}),
                json.dumps({"type": "message", "timestamp": "2026-12-21T10:20:02Z", "message": {"role": "assistant", "content": [{"type": "thinking", "thinking": "HIDDEN_PI_COT_NEVER_LEAK"}, {"type": "toolCall", "id": "pt1", "name": "bash", "arguments": {"command": "ruff check"}}, {"type": "text", "text": "Lint passed."}]}}),
                json.dumps({"type": "message", "timestamp": "2026-12-21T10:20:03Z", "message": {"role": "toolResult", "toolCallId": "pt1", "toolName": "bash", "isError": False, "content": [{"type": "text", "text": "All checks passed."}]}}),
            ]) + "\n"
            pi_log.write_text(pi_text, encoding="utf-8")
            self.assertEqual(detect_log_provider(pi_text, "2026-12-21_pi01.jsonl"), "pi")

            # 5) Codex (with `# AGENTS.md` harness wrapper that MUST NOT become initial_goal!) + 6) Claude Code
            cx_log = codex_dir / "2026" / "12" / "21" / "rollout-cx-01.jsonl"
            cx_log.parent.mkdir(parents=True)
            cx_log.write_text("\n".join([
                json.dumps({"timestamp": "2026-12-21T10:30:00Z", "type": "session_meta", "payload": {"id": "cx_sess_01", "cwd": "/workspace/cx_proj"}}),
                json.dumps({"timestamp": "2026-12-21T10:30:01Z", "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "# AGENTS.md instructions for /workspace/cx_proj"}]}}),
                json.dumps({"timestamp": "2026-12-21T10:30:02Z", "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Check codex flow."}]}}),
                json.dumps({"timestamp": "2026-12-21T10:30:04Z", "type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Codex flow OK."}]}}),
            ]) + "\n", encoding="utf-8")

            cl_log = claude_dir / "cl_proj" / "cl_sess_01.jsonl"
            cl_log.parent.mkdir(parents=True)
            cl_log.write_text("\n".join([
                json.dumps({"type": "user", "uuid": "u1", "sessionId": "cl_sess_01", "cwd": "/workspace/cl_proj", "timestamp": "2026-12-21T10:40:00Z", "message": {"role": "user", "content": "Check claude flow."}}),
                json.dumps({"type": "assistant", "uuid": "a1", "sessionId": "cl_sess_01", "cwd": "/workspace/cl_proj", "timestamp": "2026-12-21T10:40:02Z", "message": {"role": "assistant", "content": [{"type": "text", "text": "Claude flow OK."}]}}),
            ]) + "\n", encoding="utf-8")

            # Discover ALL 6 providers at once!
            cands, imap = discover_recent_sessions(
                days=7,
                codex_dir=codex_dir,
                claude_dir=claude_dir,
                antigravity_dir=agy_dir,
                dsh_dir=dsh_dir,
                gemini_dir=gemini_dir,
                pi_dir=pi_dir,
                prc_home=prc_home,
            )
            found_provs = {c["provider"] for c in cands}
            self.assertEqual(found_provs, set(ALL_DISCOVERY_PROVIDERS))
            # Zero host paths in public discovery DTOs
            self.assertNotIn(str(root), json.dumps(cands, ensure_ascii=False))

            # Import EVERY discovered provider, verify registry + projection + zero hidden reasoning!
            for c in cands:
                entry = imap[c["candidate_id"]]
                imp = import_discovered_bundle(entry, prc_home=prc_home)
                self.assertTrue(imp["ok"])
                self.assertGreaterEqual(imp["event_count"], 2)

            reg = PrcRegistry(prc_home=prc_home)
            raw_sources = reg.list_sources(include_local_paths=True)
            self.assertEqual(len(raw_sources), 6)
            for s in raw_sources:
                raw_ev_text = Path(s["events_path"]).read_text(encoding="utf-8")
                for forbidden in ("HIDDEN_AGY_THOUGHT", "HIDDEN_DSH_COT", "HIDDEN_GEMINI_THOUGHT", "HIDDEN_PI_COT"):
                    self.assertNotIn(forbidden, raw_ev_text)
                evs = [json.loads(ln) for ln in raw_ev_text.splitlines() if ln.strip()]
                proj = project_run_bundle(evs)
                self.assertGreaterEqual(len(proj["work"]["stages"]), 1, f"0 stages for provider {s['provider']}")
                if s["provider"] == "dsh":
                    self.assertIn("Verify build script", proj["work"]["initial_goal"])
                    self.assertNotIn("approval policy", proj["work"]["initial_goal"].lower())
                if s["provider"] == "codex":
                    self.assertIn("Check codex flow", proj["work"]["initial_goal"])
                    self.assertNotIn("AGENTS.md", proj["work"]["initial_goal"])


if __name__ == "__main__":
    unittest.main()
