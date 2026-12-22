"""PR-4 Tests: PRC v1 Local API Security, Concurrency, Post-Commit Isolation & Headless Playwright E2E."""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from apps.console import server as console_server  # noqa: E402
from packages.dreaming.ledger import EvolveLedgerStore, atomic_write_bytes  # noqa: E402


def _http_req(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
) -> tuple[int, dict]:
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read().decode("utf-8")
            return exc.code, (json.loads(raw) if raw.strip() else {})
        finally:
            exc.close()


def _raw_http_exchange(port: int, raw_request: bytes) -> tuple[int, dict]:
    """Send raw HTTP bytes to localhost server to test malformed Host, truncated bodies, etc."""
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(raw_request)
        sock.shutdown(socket.SHUT_WR)
        chunks: list[bytes] = []
        while True:
            part = sock.recv(4096)
            if not part:
                break
            chunks.append(part)
    resp = b"".join(chunks).decode("utf-8", errors="replace")
    head, _, body = resp.partition("\r\n\r\n")
    status_line = head.splitlines()[0] if head else "HTTP/1.1 000"
    status = int(status_line.split()[1])
    return status, (json.loads(body) if body.strip() else {})


def _sample_claude_multi_agent_drift_jsonl() -> tuple[str, str]:
    """Anonymized multi-agent Claude Code session with 3x repeated identical error (L1 DRIFT) + subagent."""
    root_lines = [
        json.dumps({
            "type": "user",
            "uuid": "u1",
            "sessionId": "cl_sess_multi_1",
            "timestamp": "2026-12-20T10:00:00Z",
            "message": {"role": "user", "content": "Inspect auth module and verify release script path."},
        }),
        json.dumps({
            "type": "assistant",
            "uuid": "a1",
            "sessionId": "cl_sess_multi_1",
            "timestamp": "2026-12-20T10:00:05Z",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "HIDDEN_COT_NEVER_LEAK"},
                    {"type": "tool_use", "id": "tu_sub_1", "name": "Task", "input": {"prompt": "Audit src/auth.py read-only", "subagent_type": "Explore"}},
                    {"type": "tool_use", "id": "tu_bash_1", "name": "Bash", "input": {"command": "cd ../missing-dir && ls"}},
                ],
            },
        }),
        json.dumps({
            "type": "user",
            "uuid": "u2",
            "sessionId": "cl_sess_multi_1",
            "timestamp": "2026-12-20T10:00:08Z",
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "tu_sub_1", "is_error": False, "content": "Audit complete."},
                    {"type": "tool_result", "tool_use_id": "tu_bash_1", "is_error": True, "content": "bash: cd: ../missing-dir: No such file or directory"},
                ],
            },
        }),
        json.dumps({
            "type": "assistant",
            "uuid": "a2",
            "sessionId": "cl_sess_multi_1",
            "timestamp": "2026-12-20T10:00:10Z",
            "message": {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": "tu_bash_2", "name": "Bash", "input": {"command": "cd ../missing-dir && ls"}}],
            },
        }),
        json.dumps({
            "type": "user",
            "uuid": "u3",
            "sessionId": "cl_sess_multi_1",
            "timestamp": "2026-12-20T10:00:12Z",
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "tu_bash_2", "is_error": True, "content": "bash: cd: ../missing-dir: No such file or directory"}],
            },
        }),
        json.dumps({
            "type": "assistant",
            "uuid": "a3",
            "sessionId": "cl_sess_multi_1",
            "timestamp": "2026-12-20T10:00:14Z",
            "message": {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": "tu_bash_3", "name": "Bash", "input": {"command": "cd ../missing-dir && ls"}}],
            },
        }),
        json.dumps({
            "type": "user",
            "uuid": "u4",
            "sessionId": "cl_sess_multi_1",
            "timestamp": "2026-12-20T10:00:16Z",
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "tu_bash_3", "is_error": True, "content": "bash: cd: ../missing-dir: No such file or directory"}],
            },
        }),
        json.dumps({
            "type": "assistant",
            "uuid": "a4",
            "sessionId": "cl_sess_multi_1",
            "timestamp": "2026-12-20T10:00:20Z",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "Finished inspection; noted repeated missing path error."}]},
        }),
    ]
    sub_lines = [
        json.dumps({
            "type": "user",
            "uuid": "su1",
            "sessionId": "cl_sess_multi_1",
            "parentToolUseID": "tu_sub_1",
            "timestamp": "2026-12-20T10:00:06Z",
            "message": {"role": "user", "content": "Audit src/auth.py read-only"},
        }),
        json.dumps({
            "type": "assistant",
            "uuid": "sa1",
            "sessionId": "cl_sess_multi_1",
            "parentToolUseID": "tu_sub_1",
            "timestamp": "2026-12-20T10:00:07Z",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "Checked src/auth.py; no write performed."}]},
        }),
    ]
    return "\n".join(root_lines) + "\n", "\n".join(sub_lines) + "\n"


def _sample_claude_second_friction_jsonl() -> str:
    """Second independent single-agent session with matching `No such file or directory` error."""
    lines = [
        json.dumps({
            "type": "user",
            "uuid": "u2_1",
            "sessionId": "cl_sess_single_2",
            "timestamp": "2026-12-20T11:00:00Z",
            "message": {"role": "user", "content": "Run deploy verification script."},
        }),
        json.dumps({
            "type": "assistant",
            "uuid": "a2_1",
            "sessionId": "cl_sess_single_2",
            "timestamp": "2026-12-20T11:00:02Z",
            "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "tu_b2", "name": "Bash", "input": {"command": "cat ./scripts/missing.sh"}}]},
        }),
        json.dumps({
            "type": "user",
            "uuid": "u2_2",
            "sessionId": "cl_sess_single_2",
            "timestamp": "2026-12-20T11:00:04Z",
            "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu_b2", "is_error": True, "content": "cat: ./scripts/missing.sh: No such file or directory"}]},
        }),
        json.dumps({
            "type": "assistant",
            "uuid": "a2_2",
            "sessionId": "cl_sess_single_2",
            "timestamp": "2026-12-20T11:00:06Z",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "Reported missing script path."}]},
        }),
    ]
    return "\n".join(lines) + "\n"


def _sample_clean_no_drift_jsonl() -> str:
    """Clean single-agent run with 0 errors and 0 drift to verify Work no-pivot-match notice."""
    lines = [
        json.dumps({
            "type": "user",
            "uuid": "uc_1",
            "sessionId": "cl_sess_clean_3",
            "timestamp": "2026-12-20T12:00:00Z",
            "message": {"role": "user", "content": "Summarize architecture doc cleanly."},
        }),
        json.dumps({
            "type": "assistant",
            "uuid": "ac_1",
            "sessionId": "cl_sess_clean_3",
            "timestamp": "2026-12-20T12:00:05Z",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "Architecture summary completed."}]},
        }),
    ]
    return "\n".join(lines) + "\n"


def _sample_codex_large_header_multi_agent_jsonl() -> tuple[str, str]:
    """Synthetic Codex rollout whose line #1 session_meta exceeds 12 KB (reproducing >8 KB truncation bug)
    paired with a linked child rollout via `parent_thread_id`."""
    large_instructions = "Follow strict verification rules. " * 420  # >13 KB on line 1!
    root_lines = [
        json.dumps({
            "timestamp": "2026-12-21T09:00:00Z",
            "type": "session_meta",
            "payload": {
                "id": "codex_root_7d_01",
                "cwd": "/workspace/alpha_app",
                "base_instructions": {"text": large_instructions},
            },
        }),
        json.dumps({
            "timestamp": "2026-12-21T09:00:02Z",
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "Refactor cache invalidation and audit child rollout."}],
            },
        }),
        json.dumps({
            "timestamp": "2026-12-21T09:00:05Z",
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "name": "shell_command",
                "call_id": "call_cx_1",
                "arguments": json.dumps({"command": "pytest tests/test_cache.py"}),
            },
        }),
        json.dumps({
            "timestamp": "2026-12-21T09:00:07Z",
            "type": "response_item",
            "payload": {
                "type": "function_call_output",
                "call_id": "call_cx_1",
                "output": (
                    "Exit code: 0\n"
                    + " ".join(f"[step_{i}] {{ok_{i}}}" for i in range(24))
                    + '\nSummary: {"passed": 4, "status": "ok"}\n'
                ),
            },
        }),
        json.dumps({
            "timestamp": "2026-12-21T09:00:09Z",
            "type": "event_msg",
            "payload": {
                "type": "item_completed",
                "item": {
                    "type": "CollabAgentToolCall",
                    "call_id": "call_spawn_1",
                    "tool": "spawn_agent",
                    "sender_thread_id": "codex_root_7d_01",
                    "receiver_thread_ids": ["codex_child_7d_01"],
                    "prompt": "Audit cache boundary read-only and report findings.",
                },
            },
        }),
        json.dumps({
            "timestamp": "2026-12-21T09:00:15Z",
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "Cache invalidation refactored and child audit completed."}],
            },
        }),
    ]
    child_lines = [
        json.dumps({
            "timestamp": "2026-12-21T09:00:10Z",
            "type": "session_meta",
            "payload": {
                "id": "codex_child_7d_01",
                "cwd": "/workspace/alpha_app",
                "source": {
                    "subagent": {
                        "thread_spawn": {
                            "parent_thread_id": "codex_root_7d_01",
                            "agent_path": "/root/auditor",
                        }
                    }
                },
            },
        }),
        json.dumps({
            "timestamp": "2026-12-21T09:00:12Z",
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "Audited cache boundary read-only; no writes made."}],
            },
        }),
    ]
    return "\n".join(root_lines) + "\n", "\n".join(child_lines) + "\n"


class Pr4UiAndApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="prc_pr4_test_")
        self.base_dir = Path(self._td.name)
        self.prc_home = self.base_dir / "prc_home"
        self.repo_root = self.base_dir / "repo"
        self.repo_root.mkdir()
        self.codex_dir = self.base_dir / "codex_sessions"
        self.codex_dir.mkdir()
        self.claude_dir = self.base_dir / "claude_projects"
        self.claude_dir.mkdir()
        self.antigravity_dir = self.base_dir / "agy_sessions"
        self.antigravity_dir.mkdir()
        self.dsh_dir = self.base_dir / "dsh_sessions"
        self.dsh_dir.mkdir()
        self.gemini_dir = self.base_dir / "gemini_sessions"
        self.gemini_dir.mkdir()
        self.pi_dir = self.base_dir / "pi_sessions"
        self.pi_dir.mkdir()
        (self.repo_root / "AGENTS.md").write_text("# Demo Repo Rules\n- Keep diffs small.\n", encoding="utf-8")
        self.server, self.api = console_server.create_server(
            0,
            prc_home=self.prc_home,
            repo_root=self.repo_root,
            csrf_nonce="test_csrf_nonce_pr4",
            codex_dir=self.codex_dir,
            claude_dir=self.claude_dir,
            antigravity_dir=self.antigravity_dir,
            dsh_dir=self.dsh_dir,
            gemini_dir=self.gemini_dir,
            pi_dir=self.pi_dir,
        )
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=3)
        self._td.cleanup()

    def _post_headers(self, *, csrf: str = "test_csrf_nonce_pr4", origin: str | None = None) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "Origin": origin if origin is not None else self.base_url,
            "X-PRC-CSRF": csrf,
        }

    def _assert_no_host_path_leak(self, payload: dict) -> None:
        blob = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn(str(self.base_dir), blob)
        self.assertNotIn("/synthetic/", blob)
        self.assertNotIn("/Users/", blob)

    def test_v1_api_security_host_origin_body_import_and_path_leakage(self) -> None:
        # 1) Strict Host validation (P1-4): missing Host, malformed port, IPv6 trailing suffix rejected
        st_no_host, p_no_host = self.api.handle_get("/api/v1/bootstrap", host_header=None)
        self.assertEqual(st_no_host, 403)
        self.assertEqual(p_no_host["error"], "non_localhost_host_rejected")
        for bad_host in ("localhost:bad", "[::1]suffix", "127.0.0.1:99999", "evil.example:4173", ""):
            st_b, _ = self.api.handle_get("/api/v1/bootstrap", host_header=bad_host)
            self.assertEqual(st_b, 403, f"Expected 403 for bad Host={bad_host!r}")

        # 2) Valid bootstrap works and leaks zero host paths
        st, boot = _http_req(f"{self.base_url}/api/v1/bootstrap")
        self.assertEqual(st, 200)
        self.assertEqual(boot["csrf_nonce"], "test_csrf_nonce_pr4")
        self.assertEqual(boot["sources"], [])
        self._assert_no_host_path_leak(boot)

        # 3) POST-only, Origin/Host port parity, CSRF, >16 MiB cap, truncated body, extreme JSON ValueError
        st_get, _ = _http_req(f"{self.base_url}/api/v1/evolve/dream")
        self.assertEqual(st_get, 405)

        st_bad_origin, _ = _http_req(
            f"{self.base_url}/api/v1/evolve/dream",
            method="POST",
            headers=self._post_headers(origin="https://evil.example"),
            body=b"{}",
        )
        self.assertEqual(st_bad_origin, 403)

        # Cross-port localhost Origin mismatch MUST be rejected (P1-4)
        st_port_mismatch, p_pm = _http_req(
            f"{self.base_url}/api/v1/evolve/dream",
            method="POST",
            headers=self._post_headers(origin=f"http://127.0.0.1:{self.port + 1}"),
            body=b"{}",
        )
        self.assertEqual(st_port_mismatch, 403)
        self.assertEqual(p_pm.get("reason"), "ORIGIN_PORT_MISMATCH")

        st_bad_csrf, _ = _http_req(
            f"{self.base_url}/api/v1/evolve/dream",
            method="POST",
            headers=self._post_headers(csrf="wrong"),
            body=b"{}",
        )
        self.assertEqual(st_bad_csrf, 403)

        # >16 MiB upload cap rejected with 413 before reading
        st_413, p_413 = _raw_http_exchange(
            self.port,
            (
                f"POST /api/v1/import HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self.port}\r\n"
                f"Origin: {self.base_url}\r\n"
                f"X-PRC-CSRF: test_csrf_nonce_pr4\r\n"
                f"Content-Length: {16 * 1024 * 1024 + 1}\r\n\r\n"
            ).encode("ascii"),
        )
        self.assertEqual(st_413, 413)
        self.assertEqual(p_413["error"], "payload_too_large")

        # Truncated body (Content-Length 22, only 2 bytes sent) rejected with 400 (P1-4)
        st_trunc, p_trunc = _raw_http_exchange(
            self.port,
            (
                f"POST /api/v1/evolve/dream HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self.port}\r\n"
                f"Origin: {self.base_url}\r\n"
                f"X-PRC-CSRF: test_csrf_nonce_pr4\r\n"
                f"Content-Length: 22\r\n\r\n"
                "{}"
            ).encode("ascii"),
        )
        self.assertEqual(st_trunc, 400)
        self.assertEqual(p_trunc["error"], "incomplete_request_body")

        # Extreme JSON integer triggering Python int_max_str_digits ValueError handled cleanly (P1-4)
        huge_int_body = ('{"n": ' + ("9" * 5000) + "}").encode("utf-8")
        st_huge, p_huge = _http_req(
            f"{self.base_url}/api/v1/import",
            method="POST",
            headers=self._post_headers(),
            body=huge_int_body,
        )
        self.assertEqual(st_huge, 400)
        self.assertEqual(p_huge["error"], "invalid_json")

        # 4) Import validation (P1-5): project_id preserved, duplicate & >32 subagent files rejected!
        root_jsonl, sub_jsonl = _sample_claude_multi_agent_drift_jsonl()
        st_dup, p_dup = _http_req(
            f"{self.base_url}/api/v1/import",
            method="POST",
            headers=self._post_headers(),
            body=json.dumps({
                "provider": "claude_code",
                "filename": "root.jsonl",
                "content": root_jsonl,
                "subagent_files": [
                    {"filename": "sub1.jsonl", "content": sub_jsonl},
                    {"filename": "nested/sub1.jsonl", "content": sub_jsonl},
                ],
            }).encode("utf-8"),
        )
        self.assertEqual(st_dup, 400)
        self.assertEqual(p_dup["error"], "duplicate_subagent_filename")

        st_many, p_many = _http_req(
            f"{self.base_url}/api/v1/import",
            method="POST",
            headers=self._post_headers(),
            body=json.dumps({
                "provider": "claude_code",
                "filename": "root.jsonl",
                "content": root_jsonl,
                "subagent_files": [{"filename": f"s_{i}.jsonl", "content": sub_jsonl} for i in range(33)],
            }).encode("utf-8"),
        )
        self.assertEqual(st_many, 400)
        self.assertEqual(p_many["error"], "too_many_subagent_files")

        st_ok, p_ok = _http_req(
            f"{self.base_url}/api/v1/import",
            method="POST",
            headers=self._post_headers(),
            body=json.dumps({
                "provider": "claude_code",
                "filename": "root.jsonl",
                "content": root_jsonl,
                "project_id": "demo_app",
                "subagent_files": [{"filename": "sub1.jsonl", "content": sub_jsonl}],
            }).encode("utf-8"),
        )
        self.assertEqual(st_ok, 200)
        self.assertEqual(p_ok["source"]["project_id"], "demo_app")
        self._assert_no_host_path_leak(p_ok)

        # P1-F: TraceVista rejects non-empty subagent_files with 400 (never silently drops!)
        st_tv_sub, p_tv_sub = _http_req(
            f"{self.base_url}/api/v1/import",
            method="POST",
            headers=self._post_headers(),
            body=json.dumps({
                "provider": "tracevista",
                "filename": "export.agent-state.json",
                "content": '{"version":1,"states":[]}',
                "subagent_files": [{"filename": "extra.jsonl", "content": sub_jsonl}],
            }).encode("utf-8"),
        )
        self.assertEqual(st_tv_sub, 400)
        self.assertEqual(p_tv_sub["error"], "tracevista_subagent_files_unsupported")

        # P1-A: Ignore on nonexistent proposal MUST return 404 (never write feedback!)
        st_ign_404, p_ign_404 = _http_req(
            f"{self.base_url}/api/v1/evolve/ignore",
            method="POST",
            headers=self._post_headers(),
            body=json.dumps({"proposal_hash": "0" * 64, "reason": "normal_debug"}).encode("utf-8"),
        )
        self.assertEqual(st_ign_404, 404)
        self.assertIn(p_ign_404["error"], ("proposals_store_missing", "proposal_not_found"))

        # 5) Zero host path leakage on simulated filesystem PermissionError (P1-2)
        with mock.patch.object(self.api, "_public_evolve_state", side_effect=PermissionError("[Errno 13] Permission denied: '/synthetic/evolve/proposals.json'")):
            st_e, p_e = _http_req(f"{self.base_url}/api/v1/evolve")
            self.assertEqual(st_e, 500)
            self.assertEqual(p_e["error"], "evolve_state_unavailable")
            self._assert_no_host_path_leak(p_e)

    def test_v1_api_integrity_parity_concurrent_evolve_and_post_commit_isolation(self) -> None:
        # 1) Import two sessions to generate proposals, then test P1-1 SHA tamper parity
        root1, sub1 = _sample_claude_multi_agent_drift_jsonl()
        s2 = _sample_claude_second_friction_jsonl()
        st1, r1 = _http_req(
            f"{self.base_url}/api/v1/import",
            method="POST",
            headers=self._post_headers(),
            body=json.dumps({
                "provider": "claude_code",
                "filename": "r1.jsonl",
                "content": root1,
                "subagent_files": [{"filename": "sub1.jsonl", "content": sub1}],
            }).encode("utf-8"),
        )
        self.assertEqual(st1, 200)
        sid1 = r1["source"]["source_id"]

        # Tamper registered events file on disk -> projection rejects (409) AND Dreaming skips tampered file (P1-1)
        raw_sources = self.api._registry().list_sources(include_local_paths=True)
        ev_file = Path(raw_sources[0]["events_path"])
        orig_bytes = ev_file.read_bytes()
        ev_file.write_bytes(orig_bytes + b"\n")
        try:
            st_proj_bad, p_proj_bad = _http_req(f"{self.base_url}/api/v1/runs/{sid1}/projection")
            self.assertEqual(st_proj_bad, 409)
            self.assertEqual(p_proj_bad["error"], "source_integrity_error")
            self._assert_no_host_path_leak(p_proj_bad)

            valid_runs, audit_sessions = self.api._load_registered_runs_split()
            self.assertEqual(len(valid_runs), 0)
            self.assertEqual(len(audit_sessions), 1)
            self.assertTrue(audit_sessions[0]["logs_missing"])
            self.assertEqual(audit_sessions[0]["integrity"], "PARTIAL")
        finally:
            ev_file.write_bytes(orig_bytes)

        # P1-B: Two-round Dreaming cross-cycle buffer tamper regression!
        # Round 1 buffers valid Source A -> tamper Source A -> import valid Source B -> Round 2 MUST NOT count tampered A!
        st_dr1, dr1 = _http_req(f"{self.base_url}/api/v1/evolve/dream", method="POST", headers=self._post_headers(), body=b"{}")
        self.assertEqual(st_dr1, 200)
        self.assertEqual(dr1["cycle"]["cycle_status"], "QUIET_NO_PROPOSALS")
        self.assertGreaterEqual(dr1["cycle"]["buffered_signals_remaining"], 1)

        st2, _ = _http_req(
            f"{self.base_url}/api/v1/import",
            method="POST",
            headers=self._post_headers(),
            body=json.dumps({"provider": "claude_code", "filename": "s2.jsonl", "content": s2}).encode("utf-8"),
        )
        self.assertEqual(st2, 200)

        ev_file.write_bytes(orig_bytes + b"\n")
        try:
            st_dr2_tampered, dr2_tampered = _http_req(f"{self.base_url}/api/v1/evolve/dream", method="POST", headers=self._post_headers(), body=b"{}")
            self.assertEqual(st_dr2_tampered, 200)
            self.assertEqual(dr2_tampered["cycle"]["emitted_proposals_count"], 0)
            self.assertEqual(dr2_tampered["cycle"]["cycle_status"], "QUIET_NO_PROPOSALS")
        finally:
            ev_file.write_bytes(orig_bytes)

        # Once Source A is restored cleanly, Round 3 merges valid A + valid B and emits the proposal!
        st_dr, dr = _http_req(f"{self.base_url}/api/v1/evolve/dream", method="POST", headers=self._post_headers(), body=b"{}")
        self.assertEqual(st_dr, 200)
        self.assertGreaterEqual(dr["cycle"]["emitted_proposals_count"], 1)
        # P1-D: Returned evidence_refs carry resolved_agent_id without mutating stored proposal_hash
        first_ref = dr["evolve"]["pending_proposals"][0]["evidence_refs"][0]
        self.assertIn("resolved_agent_id", first_ref)

        # 2) P0-1 Concurrent Apply(A) + Ignore(B) regression -> ZERO lost updates!
        store = EvolveLedgerStore(prc_home=self.prc_home)
        doc = json.loads(store.proposals_path.read_text(encoding="utf-8"))
        prop_a = doc["proposals"][0]
        prop_b = {
            **prop_a,
            "proposal_hash": "b" * 64,
            "cluster_key": "det:second_cluster",
            "diff_lines": ["+ Always run tests before reporting done."],
        }
        doc["proposals"].append(prop_b)
        atomic_write_bytes(store.proposals_path, (json.dumps(doc, indent=2) + "\n").encode("utf-8"), mode=0o600)

        st_ev, ev_before = _http_req(f"{self.base_url}/api/v1/evolve")
        self.assertEqual(st_ev, 200)
        pre_sha_a = next(p["target_pre_sha256"] for p in ev_before["pending_proposals"] if p["proposal_hash"] == prop_a["proposal_hash"])

        barrier = threading.Barrier(2)
        results: dict[str, tuple[int, dict]] = {}

        def _do_apply() -> None:
            barrier.wait()
            results["apply"] = _http_req(
                f"{self.base_url}/api/v1/evolve/apply",
                method="POST",
                headers=self._post_headers(),
                body=json.dumps({"proposal_hash": prop_a["proposal_hash"], "expected_pre_sha256": pre_sha_a}).encode("utf-8"),
            )

        def _do_ignore() -> None:
            barrier.wait()
            results["ignore"] = _http_req(
                f"{self.base_url}/api/v1/evolve/ignore",
                method="POST",
                headers=self._post_headers(),
                body=json.dumps({"proposal_hash": prop_b["proposal_hash"], "reason": "normal_debug"}).encode("utf-8"),
            )

        t1, t2 = threading.Thread(target=_do_apply), threading.Thread(target=_do_ignore)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)

        self.assertEqual(results["apply"][0], 200)
        self.assertTrue(results["apply"][1]["committed"])
        self.assertEqual(results["ignore"][0], 200)
        self.assertTrue(results["ignore"][1]["committed"])
        self.assertTrue(results["ignore"][1]["ignore_record"]["feeds_drift_negative_set"])

        final_doc = json.loads(store.proposals_path.read_text(encoding="utf-8"))
        statuses = {p["proposal_hash"]: p["status"] for p in final_doc["proposals"]}
        self.assertEqual(statuses[prop_a["proposal_hash"]], "APPLIED")
        self.assertEqual(statuses[prop_b["proposal_hash"]], "IGNORED")

        # Duplicate ignore on already-ignored proposal B MUST return 409! (P1-A)
        st_dup_ign, p_dup_ign = _http_req(
            f"{self.base_url}/api/v1/evolve/ignore",
            method="POST",
            headers=self._post_headers(),
            body=json.dumps({"proposal_hash": prop_b["proposal_hash"], "reason": "not_now"}).encode("utf-8"),
        )
        self.assertEqual(st_dup_ign, 409)
        self.assertEqual(p_dup_ign["error"], "proposal_no_longer_pending")

        # Stale apply on already-ignored proposal B MUST return 409!
        st_stale, p_stale = _http_req(
            f"{self.base_url}/api/v1/evolve/apply",
            method="POST",
            headers=self._post_headers(),
            body=json.dumps({"proposal_hash": prop_b["proposal_hash"], "expected_pre_sha256": pre_sha_a}).encode("utf-8"),
        )
        self.assertEqual(st_stale, 409)
        self.assertEqual(p_stale["error"], "proposal_no_longer_pending")

        # 3) P0-2 Post-commit refresh fault injection on Undo -> STILL returns HTTP 200 committed=True!
        rule_id = results["apply"][1]["rule_id"]
        with mock.patch.object(self.api, "_public_evolve_state", side_effect=PermissionError("Denied: '/synthetic/watermark.json'")):
            st_undo, p_undo = _http_req(
                f"{self.base_url}/api/v1/evolve/undo",
                method="POST",
                headers=self._post_headers(),
                body=json.dumps({"rule_id": rule_id}).encode("utf-8"),
            )
            self.assertEqual(st_undo, 200)
            self.assertTrue(p_undo["committed"])
            self.assertEqual(p_undo["status"], "REVERTED")
            self.assertEqual(p_undo["refresh_error"], "evolve_state_refresh_failed")
            self._assert_no_host_path_leak(p_undo)

    def test_v1_format_autodetect_optin_discovery_cli_and_source_delete(self) -> None:
        cx_root, cx_child = _sample_codex_large_header_multi_agent_jsonl()
        self.assertGreater(len(cx_root.splitlines()[0]), 12000)

        # 1) Full-content auto-detection on >12KB-line-1 Codex rollout produces real stages (NEVER 0-stage unknown_event!)
        st_auto, p_auto = _http_req(
            f"{self.base_url}/api/v1/import",
            method="POST",
            headers=self._post_headers(),
            body=json.dumps({
                "provider": "auto",
                "filename": "rollout-large.jsonl",
                "content": cx_root,
            }).encode("utf-8"),
        )
        self.assertEqual(st_auto, 200)
        self.assertEqual(p_auto["detected_provider"], "codex")
        self.assertEqual(p_auto["source"]["provider"], "codex")
        self.assertGreaterEqual(p_auto["event_count"], 4)
        self._assert_no_host_path_leak(p_auto)

        auto_sid = p_auto["source"]["source_id"]
        st_proj, p_proj = _http_req(f"{self.base_url}/api/v1/runs/{auto_sid}/projection")
        self.assertEqual(st_proj, 200)
        self.assertGreaterEqual(len(p_proj["work"]["stages"]), 1)

        # 2) Explicit wrong provider & unrecognized 100%-unknown_event rejected cleanly with 400
        st_mis, p_mis = _http_req(
            f"{self.base_url}/api/v1/import",
            method="POST",
            headers=self._post_headers(),
            body=json.dumps({
                "provider": "claude_code",
                "filename": "rollout-large.jsonl",
                "content": cx_root,
            }).encode("utf-8"),
        )
        self.assertEqual(st_mis, 400)
        self.assertEqual(p_mis["error"], "provider_format_mismatch")

        for req_prov in ("auto", "claude_code"):
            st_unk, p_unk = _http_req(
                f"{self.base_url}/api/v1/import",
                method="POST",
                headers=self._post_headers(),
                body=json.dumps({
                    "provider": req_prov,
                    "filename": "random.jsonl",
                    "content": '{"foo":"bar"}\n{"baz":123}\n',
                }).encode("utf-8"),
            )
            self.assertEqual(st_unk, 400)
            self.assertEqual(p_unk["error"], "unrecognized_log_format")

        # 3) Source deletion endpoint removes registered source + unlinks managed events file
        st_del_get, _ = _http_req(f"{self.base_url}/api/v1/sources/delete")
        self.assertEqual(st_del_get, 405)
        st_del_404, _ = _http_req(
            f"{self.base_url}/api/v1/sources/delete",
            method="POST",
            headers=self._post_headers(),
            body=json.dumps({"source_id": "codex:nonexistent"}).encode("utf-8"),
        )
        self.assertEqual(st_del_404, 404)

        raw_before = self.api._registry().list_sources(include_local_paths=True)
        ev_file_before = Path(raw_before[0]["events_path"])
        self.assertTrue(ev_file_before.exists())

        st_del_ok, p_del_ok = _http_req(
            f"{self.base_url}/api/v1/sources/delete",
            method="POST",
            headers=self._post_headers(),
            body=json.dumps({"source_id": auto_sid}).encode("utf-8"),
        )
        self.assertEqual(st_del_ok, 200)
        self.assertEqual(p_del_ok["deleted_source_id"], auto_sid)
        self.assertFalse(ev_file_before.exists())
        st_after_del, _ = _http_req(f"{self.base_url}/api/v1/runs/{auto_sid}/projection")
        self.assertEqual(st_after_del, 404)

        # 4) Opt-in 7-day discovery + parent/child auto-bundling + symlink exclusion + zero host paths
        cx_day = self.codex_dir / "2026" / "12" / "21"
        cx_day.mkdir(parents=True)
        (cx_day / "rollout-root.jsonl").write_text(cx_root, encoding="utf-8")
        (cx_day / "rollout-child.jsonl").write_text(cx_child, encoding="utf-8")
        outside_file = self.base_dir / "outside_secret.jsonl"
        outside_file.write_text(cx_root, encoding="utf-8")
        (cx_day / "rollout-symlink.jsonl").symlink_to(outside_file)

        cl_proj_dir = self.claude_dir / "-Users-demo-project-beta"
        cl_proj_dir.mkdir(parents=True)
        cl_root, cl_sub = _sample_claude_multi_agent_drift_jsonl()
        (cl_proj_dir / "cl_sess_multi_1.jsonl").write_text(cl_root, encoding="utf-8")
        cl_sub_dir = cl_proj_dir / "cl_sess_multi_1" / "subagents"
        cl_sub_dir.mkdir(parents=True)
        (cl_sub_dir / "agent-explore.jsonl").write_text(cl_sub, encoding="utf-8")

        st_disc_get, _ = _http_req(f"{self.base_url}/api/v1/discover")
        self.assertEqual(st_disc_get, 405)
        st_dimp_get, _ = _http_req(f"{self.base_url}/api/v1/discover/import")
        self.assertEqual(st_dimp_get, 405)

        st_disc, p_disc = _http_req(
            f"{self.base_url}/api/v1/discover",
            method="POST",
            headers=self._post_headers(),
            body=json.dumps({"days": 7}).encode("utf-8"),
        )
        self.assertEqual(st_disc, 200)
        self.assertEqual(p_disc["count"], 2)  # Symlink excluded!
        self.assertEqual(
            p_disc["provider_counts"],
            {"codex": 1, "claude_code": 1, "antigravity": 0, "dsh": 0, "gemini_cli": 0, "pi": 0},
        )
        self._assert_no_host_path_leak(p_disc)
        by_prov = {c["provider"]: c for c in p_disc["candidates"]}
        self.assertEqual(by_prov["codex"]["child_count"], 1)
        self.assertEqual(by_prov["codex"]["project_id"], "alpha_app")
        self.assertFalse(by_prov["codex"]["already_imported"])
        self.assertEqual(by_prov["claude_code"]["child_count"], 1)

        # Selective bundle import via /api/v1/discover/import
        st_di, p_di = _http_req(
            f"{self.base_url}/api/v1/discover/import",
            method="POST",
            headers=self._post_headers(),
            body=json.dumps({"candidate_ids": [by_prov["codex"]["candidate_id"]]}).encode("utf-8"),
        )
        self.assertEqual(st_di, 200)
        self.assertEqual(p_di["imported_count"], 1)
        self.assertEqual(p_di["imported"][0]["child_files_imported"], 1)
        self._assert_no_host_path_leak(p_di)

        cx_sid = p_di["imported"][0]["source"]["source_id"]
        st_cx_proj, p_cx_proj = _http_req(f"{self.base_url}/api/v1/runs/{cx_sid}/projection")
        self.assertEqual(st_cx_proj, 200)
        self.assertGreaterEqual(len(p_cx_proj["work"]["stages"]), 1)
        self.assertEqual(p_cx_proj["agents"]["mode"], "multi_agent")
        self.assertGreaterEqual(len(p_cx_proj["agents"]["agents"]), 1)

        # Re-discover verifies `already_imported` flips to True for Codex bundle
        st_disc2, p_disc2 = _http_req(
            f"{self.base_url}/api/v1/discover",
            method="POST",
            headers=self._post_headers(),
            body=json.dumps({"days": 7}).encode("utf-8"),
        )
        self.assertEqual(st_disc2, 200)
        by_prov2 = {c["provider"]: c for c in p_disc2["candidates"]}
        self.assertTrue(by_prov2["codex"]["already_imported"])
        self.assertFalse(by_prov2["claude_code"]["already_imported"])

        # 5) Host Agent CLI (`apps/console/discovery.py`) end-to-end discover + import
        cli_script = str(REPO_ROOT / "apps" / "console" / "discovery.py")
        cli_disc = subprocess.run(
            [
                sys.executable, cli_script, "discover", "--days", "7", "--json",
                "--codex-dir", str(self.codex_dir),
                "--claude-dir", str(self.claude_dir),
                "--antigravity-dir", str(self.antigravity_dir),
                "--dsh-dir", str(self.dsh_dir),
                "--gemini-dir", str(self.gemini_dir),
                "--pi-dir", str(self.pi_dir),
                "--prc-home", str(self.prc_home),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(cli_disc.returncode, 0, cli_disc.stderr)
        cli_disc_json = json.loads(cli_disc.stdout)
        self.assertEqual(cli_disc_json["count"], 2)
        self._assert_no_host_path_leak(cli_disc_json)

        cl_cid = next(c["candidate_id"] for c in cli_disc_json["candidates"] if c["provider"] == "claude_code")
        cli_imp = subprocess.run(
            [
                sys.executable, cli_script, "import", "--ids", cl_cid, "--days", "7",
                "--codex-dir", str(self.codex_dir),
                "--claude-dir", str(self.claude_dir),
                "--antigravity-dir", str(self.antigravity_dir),
                "--dsh-dir", str(self.dsh_dir),
                "--gemini-dir", str(self.gemini_dir),
                "--pi-dir", str(self.pi_dir),
                "--prc-home", str(self.prc_home),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(cli_imp.returncode, 0, cli_imp.stderr)
        cli_imp_json = json.loads(cli_imp.stdout)
        self.assertEqual(len(cli_imp_json["imported"]), 1)
        self.assertEqual(cli_imp_json["imported"][0]["child_files_imported"], 1)
        self._assert_no_host_path_leak(cli_imp_json)

        # 6) Security parity check: >20 non-JSON brackets before an unredacted sensitive JSON MUST still be caught!
        from packages.importers.canonical import _find_privacy_leaks
        sens_key = "pass" + "word"
        probe_secret = " ".join(f"[log_{i}]" for i in range(22)) + f' {{"{sens_key}": "raw_val"}}'
        leaks = _find_privacy_leaks({"msg": probe_secret})
        self.assertTrue(any("unredacted_sensitive_field" in x for x in leaks), leaks)

    def test_playwright_e2e_v5_four_surfaces_full_regression(self) -> None:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("playwright not installed in test Python environment")

        shot_dir_env = os.environ.get("PRC_PR4_SHOT_DIR")
        shot_dir = Path(shot_dir_env) if shot_dir_env else None
        if shot_dir:
            shot_dir.mkdir(parents=True, exist_ok=True)

        console_errors: list[str] = []
        page_errors: list[str] = []

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1280, "height": 860})
            page = context.new_page()
            page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
            page.on("pageerror", lambda err: page_errors.append(str(err)))

            # 1) Default landing on 0. Health Empty State -> switch to 1. Work Honest Empty Onboarding
            page.goto(self.base_url, wait_until="networkidle")
            page.wait_for_selector("#healthEmptyState")
            page.click("#navWork")
            page.wait_for_selector("#emptyOnboarding")
            if shot_dir:
                page.screenshot(path=str(shot_dir / "01_empty_onboarding.png"), full_page=True)

            # 1b) Opt-In 7-Day Session Discovery Picker -> Auto-bundled Codex Multi-Agent Import -> Delete Cleanup
            cx_root_e2e, cx_child_e2e = _sample_codex_large_header_multi_agent_jsonl()
            cx_e2e_day = self.codex_dir / "2026" / "12" / "21"
            cx_e2e_day.mkdir(parents=True, exist_ok=True)
            (cx_e2e_day / "rollout-e2e-root.jsonl").write_text(cx_root_e2e, encoding="utf-8")
            (cx_e2e_day / "rollout-e2e-child.jsonl").write_text(cx_child_e2e, encoding="utf-8")

            with page.expect_response(lambda r: r.url.endswith("/api/v1/discover") and r.status == 200):
                page.click("#emptyDiscoverBtn")
            page.wait_for_selector("#discoverModalBackdrop:not(.hidden)")
            page.wait_for_selector("#discoverCandidatesList .discover-item")
            self.assertIn("含 1 个子 Agent", page.locator("#discoverCandidatesList").inner_text())
            if shot_dir:
                page.screenshot(path=str(shot_dir / "10_discover_7day_picker.png"), full_page=True)

            page.locator("#discoverCandidatesList input[type=checkbox]").first.check()
            with page.expect_response(lambda r: r.url.endswith("/api/v1/discover/import") and r.status == 200):
                page.click("#submitDiscoverImportBtn")
            page.wait_for_selector("#discoverModalBackdrop", state="hidden")
            page.wait_for_selector("#workTimeline svg")
            page.click("#navAgents")
            page.wait_for_selector("#agentsMapViewport")
            # Delete discovered run via topbar `移除` button -> returns cleanly to Empty Onboarding!
            with page.expect_response(lambda r: r.url.endswith("/api/v1/sources/delete") and r.status == 200):
                page.click("#deleteRunBtn")
            page.wait_for_selector("#emptyOnboarding")
            page.click("#navWork")
            page.wait_for_selector("#emptyOnboarding")

            # 2) Import Run 1 (Multi-Agent + 3x Repeated Error -> L1 DRIFT + SVG Rework Edge + Subagent)
            root_jsonl, sub_jsonl = _sample_claude_multi_agent_drift_jsonl()
            tmp_root = self.base_dir / "upload_root.jsonl"
            tmp_sub = self.base_dir / "upload_sub.jsonl"
            tmp_root.write_text(root_jsonl, encoding="utf-8")
            tmp_sub.write_text(sub_jsonl, encoding="utf-8")

            page.click("#emptyImportBtn")
            page.wait_for_selector("#importModalBackdrop:not(.hidden)")
            page.select_option("#importProvider", "claude_code")
            page.fill("#importProject", "e2e_demo")
            page.set_input_files("#importFile", str(tmp_root))
            page.set_input_files("#importSubFiles", str(tmp_sub))
            with page.expect_response(lambda r: r.url.endswith("/api/v1/import") and r.status == 200):
                page.click("#submitImportBtn")
            page.wait_for_selector("#importModalBackdrop", state="hidden")
            page.wait_for_selector("#workTimeline svg")
            page.wait_for_selector("#workDriftAnchor")
            if shot_dir:
                page.screenshot(path=str(shot_dir / "02_work_surface.png"), full_page=True)

            # Work drift filter & exact drift anchor jump -> Trace -> assert exact L7 tool_end event_id + composite Turn filter! (P1-C)
            page.click("#togglePivotFilterBtn")
            page.wait_for_selector("#workTimeline svg")
            page.click("#jumpDriftTraceBtn")
            page.wait_for_selector("#traceRowsList .trace-row.selected")
            sel_ev_id = page.locator("#traceRowsList .trace-row.selected").get_attribute("data-event-id") or ""
            self.assertIn(":L7:", sel_ev_id)
            self.assertIn("Bash", page.locator("#traceRowsList .trace-row.selected").inner_text())
            # Clear stage scope and test composite `t1:occ1 · root` Turn chip excludes subagent rows!
            page.click("#clearStageScopeBtn")
            page.locator("#traceTurnStrip .turn-chip", has_text="root").first.click()
            turn_texts = page.locator("#traceRowsList").inner_text()
            self.assertNotIn("upload_sub", turn_texts)
            page.click("#returnBtn")
            page.wait_for_selector("#workTimeline svg")

            # 3) Surface 2: Full-width 3-column PRC/FIELD Agents -> Screenshot centered map -> Zoom + Real Drag Pan -> Jump to Trace -> Verbatim Modal -> Lossless Return
            page.click("#navAgents")
            page.wait_for_selector("#agentsMapViewport")
            page.wait_for_selector("#navAgents.on")
            page.wait_for_timeout(180)
            insp_plain = page.locator("#agentInspectorPanel").inner_text()
            self.assertIn("暂时无法确认它被分配了什么任务", insp_plain)
            self.assertIn("缺少判断依据", insp_plain)
            self.assertIn("未发现可确认的文件改动记录", insp_plain)
            page.locator("#agentInspectorPanel details.tech-details summary").click()
            self.assertIn("UNCLASSIFIED", page.locator("#agentInspectorPanel").inner_text())
            page.locator("#agentInspectorPanel details.tech-details summary").click()
            if shot_dir:
                page.screenshot(path=str(shot_dir / "03_agents_multi.png"), full_page=False)

            page.click("#zoomInBtn")
            st_before_drag = page.evaluate("window.__PRC_STATE__()")
            vp_box = page.locator("#agentsMapViewport").bounding_box()
            assert vp_box is not None
            page.mouse.move(vp_box["x"] + 60, vp_box["y"] + 60)
            page.mouse.down()
            page.mouse.move(vp_box["x"] + 125, vp_box["y"] + 95, steps=5)
            page.mouse.up()
            st_after_drag = page.evaluate("window.__PRC_STATE__()")
            self.assertNotEqual(st_after_drag["nav"]["agents"]["pan_x"], st_before_drag["nav"]["agents"]["pan_x"])

            saved_zoom = st_after_drag["nav"]["agents"]["zoom"]
            saved_pan_x = st_after_drag["nav"]["agents"]["pan_x"]
            saved_pan_y = st_after_drag["nav"]["agents"]["pan_y"]

            page.click("#agentToTraceBtn")
            page.wait_for_selector("#traceRowsList .trace-row")
            page.wait_for_selector("#returnBar:not(.hidden)")

            # Open verbatim detail modal via expect_response & verify exact content
            with page.expect_response(lambda r: "/event/" in r.url and r.status == 200):
                page.locator("#traceRowsList .trace-row").first.click()
            page.wait_for_selector("#eventModalBackdrop:not(.hidden)")
            self.assertIn("Audit src/auth.py read-only", page.locator("#eventModalBody").inner_text())
            if shot_dir:
                page.screenshot(path=str(shot_dir / "04_trace_verbatim_modal.png"), full_page=True)
            page.keyboard.press("Escape")
            page.wait_for_selector("#eventModalBackdrop", state="hidden")

            # Lossless return back to Agents preserves EXACT zoom + pan_x + pan_y!
            page.click("#returnBtn")
            page.wait_for_selector("#agentsMapViewport")
            st_restored = page.evaluate("window.__PRC_STATE__()")
            self.assertEqual(st_restored["nav"]["agents"]["zoom"], saved_zoom)
            self.assertEqual(st_restored["nav"]["agents"]["pan_x"], saved_pan_x)
            self.assertEqual(st_restored["nav"]["agents"]["pan_y"], saved_pan_y)

            # 4) Quiet Dreaming cycle on Evolve (expect_response eliminates false-positive!)
            page.click("#navEvolve")
            page.wait_for_selector("#runDreamBtn")
            with page.expect_response(lambda r: r.url.endswith("/api/v1/evolve/dream") and r.status == 200) as resp_q:
                page.click("#runDreamBtn")
            self.assertEqual(resp_q.value.json()["cycle"]["cycle_status"], "QUIET_NO_PROPOSALS")
            page.wait_for_selector("#evolveQuietNotice")
            if shot_dir:
                page.screenshot(path=str(shot_dir / "05_evolve_quiet.png"), full_page=True)

            # 5) Import Run 2 (single-agent friction session) -> Honest single_agent view + active Dreaming!
            tmp_s2 = self.base_dir / "upload_s2.jsonl"
            tmp_s2.write_text(_sample_claude_second_friction_jsonl(), encoding="utf-8")
            page.click("#openImportBtn")
            page.wait_for_selector("#importModalBackdrop:not(.hidden)")
            page.fill("#importProject", "e2e_demo")
            page.set_input_files("#importFile", str(tmp_s2))
            with page.expect_response(lambda r: r.url.endswith("/api/v1/import") and r.status == 200):
                page.click("#submitImportBtn")
            page.wait_for_selector("#importModalBackdrop", state="hidden")

            page.click("#navAgents")
            page.wait_for_selector("#singleAgentPanel")
            page.wait_for_selector("#navAgents.on")
            page.wait_for_timeout(120)
            if shot_dir:
                page.screenshot(path=str(shot_dir / "06_agents_single_honest.png"), full_page=True)

            # 6) Active Dreaming -> Format C Drawer -> Evolve→Work & Evolve→Trace Lossless Jumps -> CAS 409 -> Apply -> Concurrent Edit -> Safe Undo!
            page.click("#navEvolve")
            page.wait_for_selector("#runDreamBtn")
            with page.expect_response(lambda r: r.url.endswith("/api/v1/evolve/dream") and r.status == 200) as resp_act:
                page.click("#runDreamBtn")
            self.assertGreaterEqual(resp_act.value.json()["cycle"]["emitted_proposals_count"], 1)
            page.wait_for_selector("#evolvePendingList .c-row")
            if shot_dir:
                page.screenshot(path=str(shot_dir / "07_evolve_pending_list.png"), full_page=True)

            page.locator("#evolvePendingList .c-row").first.click()
            page.wait_for_selector("#evolveDrawer:not(.hidden)")
            self.assertIn("L1 门禁通过", page.locator("#drawerEvalBadges").inner_text())
            prop_hash = page.evaluate("window.__PRC_STATE__().nav.evolve.proposal_hash")
            self.assertTrue(prop_hash)
            if shot_dir:
                page.screenshot(path=str(shot_dir / "08_evolve_drawer.png"), full_page=True)

            # Evolve -> Work jump & lossless return to exact proposal_hash drawer!
            page.locator("[data-ev-work]").first.click()
            page.wait_for_selector("#workTimeline svg")
            page.wait_for_selector("#returnBar:not(.hidden)")
            page.click("#returnBtn")
            page.wait_for_selector("#evolveDrawer:not(.hidden)")
            self.assertEqual(page.evaluate("window.__PRC_STATE__().nav.evolve.proposal_hash"), prop_hash)

            # Evolve -> Agents jump (P1-D) & lossless return to exact proposal_hash drawer!
            page.locator("[data-ev-agent]").first.click()
            page.wait_for_selector("#navAgents.on")
            page.wait_for_selector("#returnBar:not(.hidden)")
            self.assertEqual(page.evaluate("window.__PRC_STATE__().surface"), "agents")
            page.click("#returnBtn")
            page.wait_for_selector("#evolveDrawer:not(.hidden)")
            self.assertEqual(page.evaluate("window.__PRC_STATE__().nav.evolve.proposal_hash"), prop_hash)

            # Evolve -> Trace jump & lossless return to exact proposal_hash drawer!
            page.locator("[data-ev-trace]").first.click()
            page.wait_for_selector("#traceRowsList .trace-row")
            page.click("#returnBtn")
            page.wait_for_selector("#evolveDrawer:not(.hidden)")
            self.assertEqual(page.evaluate("window.__PRC_STATE__().nav.evolve.proposal_hash"), prop_hash)

            # Browser-side real CAS 409 conflict: modify AGENTS.md on disk before Apply!
            agents_md = self.repo_root / "AGENTS.md"
            agents_md.write_text(agents_md.read_text(encoding="utf-8") + "- Concurrent edit before apply.\n", encoding="utf-8")
            with page.expect_response(lambda r: r.url.endswith("/api/v1/evolve/apply") and r.status == 409):
                page.click("#applyProposalBtn")
            page.wait_for_selector("#toastArea.err")
            page.wait_for_selector("#evolveDrawer:not(.hidden)")

            # Retry Apply with refreshed target_pre_sha256 -> HTTP 200!
            with page.expect_response(lambda r: r.url.endswith("/api/v1/evolve/apply") and r.status == 200) as resp_ap:
                page.click("#applyProposalBtn")
            self.assertTrue(resp_ap.value.json()["committed"])
            page.wait_for_selector("#evolveLedgerList .c-row")
            self.assertIn("prc:rule:", agents_md.read_text(encoding="utf-8"))

            # Open Ledger rule drawer
            page.locator("#evolveLedgerList .c-row").first.click()
            page.wait_for_selector("#undoRuleBtn")
            if shot_dir:
                page.screenshot(path=str(shot_dir / "09_evolve_ledger_drawer.png"), full_page=True)

            # Append unrelated user edit, then Safe Undo via expect_response!
            agents_md.write_text(agents_md.read_text(encoding="utf-8") + "\n- Unrelated user rule must survive undo.\n", encoding="utf-8")
            with page.expect_response(lambda r: r.url.endswith("/api/v1/evolve/undo") and r.status == 200) as resp_un:
                page.click("#undoRuleBtn")
            self.assertEqual(resp_un.value.json()["revert_mode"], "SURGICAL_BLOCK_REMOVAL")
            final_agents = agents_md.read_text(encoding="utf-8")
            self.assertNotIn("prc:rule:", final_agents)
            self.assertIn("Unrelated user rule must survive undo.", final_agents)

            # 7) Import clean no-drift run -> verify TraceVista UI disables subagent input (P1-F) + Work P2-1 no-pivot notice
            tmp_clean = self.base_dir / "upload_clean.jsonl"
            tmp_clean.write_text(_sample_clean_no_drift_jsonl(), encoding="utf-8")
            page.click("#openImportBtn")
            page.wait_for_selector("#importModalBackdrop:not(.hidden)")
            page.select_option("#importProvider", "tracevista")
            self.assertTrue(page.locator("#importSubFiles").is_disabled())
            page.select_option("#importProvider", "claude_code")
            self.assertFalse(page.locator("#importSubFiles").is_disabled())
            page.set_input_files("#importFile", str(tmp_clean))
            with page.expect_response(lambda r: r.url.endswith("/api/v1/import") and r.status == 200):
                page.click("#submitImportBtn")
            page.wait_for_selector("#importModalBackdrop", state="hidden")
            page.click("#navWork")
            page.wait_for_selector("#togglePivotFilterBtn")
            page.click("#togglePivotFilterBtn")
            page.wait_for_selector("#workNoPivotMatch")

            browser.close()

        unexpected_console_errors = [
            e for e in console_errors
            if "status of 409 (Conflict)" not in e
        ]
        self.assertEqual(unexpected_console_errors, [], f"Unexpected browser console errors: {unexpected_console_errors}")
        self.assertEqual(page_errors, [], f"Browser uncaught page errors: {page_errors}")


if __name__ == "__main__":
    unittest.main()
