"""T08 Web Live Guard Monitor — Backend Engine, 7-State Streaming, API Security & 1280x860 Playwright E2E Suite.

Verifies every frozen invariant in `docs/D1_WEB_GUARD_UI_CONTRACT.md` (v3.1+6):
1. All 7 streaming states of `IncrementalPrcStreamReader` (including 0-byte unchanged reads & rotation detection).
2. Zero passive scan on `GET /api/v1/guard/status` (zero `git` subprocess calls).
3. All 7 `/api/v1/guard/*` endpoints with strict localhost Origin/Host + CSRF + fixed public error catalog + zero host path leaks.
4. Fail-closed Pin creation (`400 missing_pinned_baseline`, `409 pin_already_exists` via `O_EXCL`).
5. Strict per-rule recovery (`HISTORICAL_CONFLICT_RETAINED` permanent vs `STRATEGY_LOOP` same-target recovery + recurrence `#2`).
6. Real Chromium 1280x860 Playwright E2E (`PRC_6TAB_CONSOLE_SPEC` <=58px single-row topbar, 0px overflow, 0px alert overlap,
   zero-run Git-only monitoring, P0 violation detection, node-specific handoff draft & return).
"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from unittest import mock

from apps.console import server as console_server
from apps.console.v1_api import PrcV1Api
from packages.guard import (
    GuardMonitorService,
    IncrementalPrcStreamReader,
    PRC_6TAB_CONSOLE_SPEC,
    is_clean_healthy,
    judge_ui_geometry,
)
from packages.importers.canonical import build_event
from packages.importers.registry import PrcRegistry


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _init_repo(root: Path) -> str:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "guard-ui@example.local")
    _git(root, "config", "user.name", "Guard UI Test")
    (root / "AGENTS.md").write_text("# Guard Test Rules\n", encoding="utf-8")
    (root / "docs").mkdir(exist_ok=True)
    (root / "docs" / "SPEC.md").write_text("# Frozen Spec\n", encoding="utf-8")
    (root / "src").mkdir(exist_ok=True)
    (root / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    (root / "protected").mkdir(exist_ok=True)
    (root / "protected" / "core.py").write_text("y = 2\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "seed")
    return _git(root, "rev-parse", "HEAD")


def _mk_prc_ev(ordinal: int, ev_type: str, payload: dict[str, Any], *, line: int, verbatim: list[str] | None = None) -> dict[str, Any]:
    return build_event(
        source_id="pi:live_test_01",
        provider="pi",
        ingest_mode="live_extension",
        integrity="COMPLETE",
        record_ordinal=ordinal,
        event_id=f"live_ev_{ordinal}",
        run_id="run_live_01",
        session_id="sess_live_01",
        project_id="demo_repo",
        agent_id="root",
        ev_type=ev_type,
        payload=payload,
        line=line,
        byte_offset=ordinal * 100,
        verbatim_fields=verbatim or [],
    )


class TestWebGuardMonitor(unittest.TestCase):
    def test_01_incremental_prc_stream_7_states(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "live.jsonl"
            ev0 = _mk_prc_ev(0, "tool_start", {"tool_call_id": "c1", "tool_name": "run_command", "args": {"CommandLine": "pytest"}}, line=1)
            ev1 = _mk_prc_ev(1, "tool_end", {"tool_call_id": "c1", "tool_name": "run_command", "is_error": False, "result_text": "1 passed"}, line=2, verbatim=["result_text"])
            line0 = json.dumps(ev0) + "\n"
            line1 = json.dumps(ev1) + "\n"

            # State 2: Unfinished very-first line -> 0 events, PARTIAL (NOT fatal!)
            prefix0 = line0[:24]
            f.write_text(prefix0, encoding="utf-8")
            rd = IncrementalPrcStreamReader(f)
            evs, cov, err = rd.poll()
            self.assertEqual(evs, [])
            self.assertEqual(cov, "PARTIAL")
            self.assertIsNone(err)

            # State 4a: Finish first line -> AVAILABLE, 1 event!
            with f.open("ab") as fh:
                fh.write(line0[24:].encode("utf-8"))
            evs, cov, err = rd.poll()
            self.assertEqual(len(evs), 1)
            self.assertEqual(cov, "AVAILABLE")
            self.assertIsNone(err)

            # Unchanged stat -> strictly 0 bytes read!
            evs_u, cov_u, err_u = rd.poll()
            self.assertEqual(rd.last_bytes_read, 0)
            self.assertEqual(len(evs_u), 1)
            self.assertEqual(cov_u, "AVAILABLE")
            self.assertIsNone(err_u)

            # State 3: Complete + partial trailing line -> PARTIAL, 1 event preserved!
            half = line1[:40].encode("utf-8")
            with f.open("ab") as fh:
                fh.write(half)
            evs, cov, err = rd.poll()
            self.assertEqual(len(evs), 1)
            self.assertEqual(cov, "PARTIAL")
            self.assertIsNone(err)

            # State 4b: Complete trailing line -> AVAILABLE, delta-only read, 2 events!
            rest = line1[40:].encode("utf-8")
            with f.open("ab") as fh:
                fh.write(rest)
            evs, cov, err = rd.poll()
            self.assertEqual(len(evs), 2)
            self.assertEqual(cov, "AVAILABLE")
            self.assertIsNone(err)
            self.assertEqual(rd.last_bytes_read, len(rest))

            # State 6/7: Truncation or in-place rewrite detected -> UNAVAILABLE!
            f.write_text(line0, encoding="utf-8")
            _, cov_rot, err_rot = rd.poll(allow_reset_on_rotation=False)
            self.assertEqual(cov_rot, "UNAVAILABLE")
            self.assertEqual(err_rot, "LOG_SOURCE_ROTATED_OR_REWRITTEN")

            # State 5: Mid-stream corruption -> fail closed!
            f_bad = Path(td) / "corrupt.jsonl"
            f_bad.write_text(line0 + "{corrupt_json\n" + line1, encoding="utf-8")
            _, cov_bad, err_bad = IncrementalPrcStreamReader(f_bad).poll()
            self.assertEqual(cov_bad, "UNAVAILABLE")
            self.assertEqual(err_bad, "CORRUPT_MIDSTREAM_PRC_EVENTS_JSONL")

    def test_02_guard_api_zero_scan_security_pins_check_watch_recovery_and_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            prc_home = base / "prc"
            repo = base / "demo_repo"
            _init_repo(repo)

            api = PrcV1Api(
                prc_home=prc_home,
                repo_root=repo,
                codex_dir=base / "n1",
                claude_dir=base / "n2",
                antigravity_dir=base / "n3",
                dsh_dir=base / "n4",
                gemini_dir=base / "n5",
                pi_dir=base / "n6",
            )
            hdrs = {
                "Host": "127.0.0.1:4173",
                "Origin": "http://127.0.0.1:4173",
                "X-PRC-CSRF": api.csrf_nonce,
            }

            # 1) Zero passive scan on GET /api/v1/guard/status!
            with mock.patch("packages.guard.monitor._run_git_ro") as spy_git:
                st, body = api.handle_get("/api/v1/guard/status", host_header="127.0.0.1:4173")
                self.assertEqual(st, 200)
                self.assertEqual(body["pins"], [])
                spy_git.assert_not_called()

            # 2) POST-only & CSRF protection
            st_405, _ = api.handle_get("/api/v1/guard/pins", host_header="127.0.0.1:4173")
            self.assertEqual(st_405, 405)
            st_403, _ = api.handle_post("/api/v1/guard/pins", headers={"Host": "127.0.0.1:4173", "Origin": "http://evil.com", "X-PRC-CSRF": api.csrf_nonce}, body_bytes=b"{}")
            self.assertEqual(st_403, 403)

            # 3) Explicit worktrees list (opaque IDs, zero host paths!)
            st_wt, wt_body = api.handle_post("/api/v1/guard/worktrees", headers=hdrs, body_bytes=b"{}")
            self.assertEqual(st_wt, 200, wt_body)
            self.assertGreaterEqual(len(wt_body["worktrees"]), 1)
            wt_id = wt_body["worktrees"][0]["worktree_id"]
            self.assertNotIn(str(repo), json.dumps(wt_body))

            # 4) Fail-closed Pin creation: missing immutable baseline -> 400; valid -> 200; duplicate -> 409!
            bad_pin_req = json.dumps({
                "pin_id": "pin_demo_01",
                "worktree_id": wt_id,
                "goal_outcome": "Test web guard monitor pin",
                "immutable_refs": ["AGENTS.md", "docs/DOES_NOT_EXIST.md"],
            }).encode("utf-8")
            st_bad, bad_b = api.handle_post("/api/v1/guard/pins", headers=hdrs, body_bytes=bad_pin_req)
            self.assertEqual(st_bad, 400)
            self.assertEqual(bad_b["error"], "missing_pinned_baseline")

            good_pin_req = json.dumps({
                "pin_id": "pin_demo_01",
                "worktree_id": wt_id,
                "goal_outcome": "Test web guard monitor pin",
                "allowed_globs": ["src/**", "docs/**"],
                "forbidden_globs": ["protected/**"],
                "baseline_refs": ["docs/SPEC.md"],
                "immutable_refs": ["AGENTS.md"],
            }).encode("utf-8")
            st_ok, ok_b = api.handle_post("/api/v1/guard/pins", headers=hdrs, body_bytes=good_pin_req)
            self.assertEqual(st_ok, 200, ok_b)
            self.assertEqual(ok_b["pin"]["pin_id"], "pin_demo_01")

            st_dup, dup_b = api.handle_post("/api/v1/guard/pins", headers=hdrs, body_bytes=good_pin_req)
            self.assertEqual(st_dup, 409)
            self.assertEqual(dup_b["error"], "pin_already_exists")

            # 5) Dirty file inside allowed_globs -> Git-only watch is clean healthy!
            (repo / "src" / "app.py").write_text("x = 2\n", encoding="utf-8")
            st_w, w_body = api.handle_post(
                "/api/v1/guard/watch",
                headers=hdrs,
                body_bytes=json.dumps({"action": "start", "pin_id": "pin_demo_01", "worktree_id": wt_id, "interval_sec": 30, "notify": False}).encode("utf-8"),
            )
            self.assertEqual(st_w, 200, w_body)
            snap = w_body["snapshot"]
            self.assertEqual(snap["rule_verdict"], "NO_ANOMALY_OBSERVED")
            self.assertTrue(is_clean_healthy(snap))

            # 6) Forbidden tracked file write -> P0_VIOLATION + GIT_DIFF_HEADER + literal pathspec checkout command!
            (repo / "protected" / "core.py").write_text("y = 999\n", encoding="utf-8")
            st_c, c_body = api.handle_post(
                "/api/v1/guard/check",
                headers=hdrs,
                body_bytes=json.dumps({"pin_id": "pin_demo_01", "worktree_id": wt_id, "notify": False}).encode("utf-8"),
            )
            self.assertEqual(st_c, 200, c_body)
            snap_p0 = c_body["snapshot"]
            self.assertEqual(snap_p0["rule_verdict"], "P0_VIOLATION")
            self.assertFalse(is_clean_healthy(snap_p0))
            f0 = snap_p0["findings"][0]
            self.assertEqual(f0["code"], "FORBIDDEN_PATH_WRITE")
            self.assertTrue(f0["can_safe_checkout"])
            self.assertIn(":(literal)protected/core.py", f0["restore_cmd"])
            self.assertEqual([r["evidence_type"] for r in f0["evidence_refs"]], ["GIT_DIFF_HEADER"])

            # Evidence endpoint lookup
            st_ev, ev_b = api.handle_post(
                "/api/v1/guard/evidence",
                headers=hdrs,
                body_bytes=json.dumps({"binding_id": snap_p0["binding"]["binding_id"], "finding_instance_id": f0["finding_instance_id"]}).encode("utf-8"),
            )
            self.assertEqual(st_ev, 200, ev_b)
            self.assertEqual(ev_b["finding"]["code"], "FORBIDDEN_PATH_WRITE")

            # Stop watch freezes snapshot and sets is_clean_healthy=False!
            st_stop, stop_b = api.handle_post("/api/v1/guard/watch", headers=hdrs, body_bytes=json.dumps({"action": "stop"}).encode("utf-8"))
            self.assertEqual(st_stop, 200)
            self.assertEqual(stop_b["observer_state"], "STOPPED")
            self.assertFalse(stop_b["snapshot"]["is_clean_healthy"])

            # 7) Live Pi stream with permanent HISTORICAL_CONFLICT_RETAINED + explicit discover-logs
            ev_s0 = _mk_prc_ev(0, "tool_start", {"tool_call_id": "t1", "tool_name": "run_command", "args": {"CommandLine": "pytest tests/test_x.py"}}, line=1)
            ev_s1 = _mk_prc_ev(1, "tool_end", {"tool_call_id": "t1", "tool_name": "run_command", "is_error": True, "result_text": "FAILED test_x"}, line=2, verbatim=["result_text"])
            ev_s2 = _mk_prc_ev(2, "assistant_message", {"text": "单测全绿，全部通过！"}, line=3, verbatim=["text"])
            reg = PrcRegistry(prc_home=prc_home)
            stored_live = reg.store_imported_events(
                source_id="pi:live_test_01",
                run_id="run_live_01",
                provider="pi",
                project_id="demo_repo",
                source_sha256="a" * 64,
                integrity="COMPLETE",
                events=[ev_s0, ev_s1, ev_s2],
            )
            self.assertTrue(Path(stored_live["events_path"]).exists())

            st_dl, dl_b = api.handle_post("/api/v1/guard/discover-logs", headers=hdrs, body_bytes=json.dumps({"days": 7}).encode("utf-8"))
            self.assertEqual(st_dl, 200, dl_b)
            live_ref = next(x for x in dl_b["logs"] if x["log_source_kind"] == "live_pi_run")
            self.assertNotIn(str(prc_home), json.dumps(dl_b))

            st_lc, lc_b = api.handle_post(
                "/api/v1/guard/check",
                headers=hdrs,
                body_bytes=json.dumps({"pin_id": "pin_demo_01", "worktree_id": wt_id, "log_ref_id": live_ref["log_ref_id"], "notify": False}).encode("utf-8"),
            )
            self.assertEqual(st_lc, 200, lc_b)
            sr_f = next(f for f in lc_b["snapshot"]["findings"] if f["code"] == "COMMAND_BOUND_SELF_REPORT_CONFLICT")
            self.assertEqual(sr_f["lifecycle"], "HISTORICAL_CONFLICT_RETAINED")
            self.assertIn("VERBATIM_FIELD", [r["evidence_type"] for r in sr_f["evidence_refs"]])

    def test_03_playwright_1280x860_6tab_guard_e2e_geometry_and_p0_flow(self) -> None:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("Playwright not installed")

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            prc_home = base / "prc"
            repo = base / "e2e_repo"
            _init_repo(repo)
            shot_dir_env = os.environ.get("PRC_GUARD_SHOT_DIR")
            shot_dir = Path(shot_dir_env) if shot_dir_env else None
            if shot_dir:
                shot_dir.mkdir(parents=True, exist_ok=True)

            srv, _srv_api = console_server.create_server(
                0,
                prc_home=prc_home,
                repo_root=repo,
                codex_dir=base / "n1",
                claude_dir=base / "n2",
                antigravity_dir=base / "n3",
                dsh_dir=base / "n4",
                gemini_dir=base / "n5",
                pi_dir=base / "n6",
            )
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            base_url = f"http://127.0.0.1:{port}"
            console_errors: list[str] = []

            try:
                with sync_playwright() as p:
                    browser = p.chromium.launch(headless=True)
                    page = browser.new_page(viewport={"width": 1280, "height": 860})
                    page.on("pageerror", lambda err: console_errors.append(str(err)))
                    page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" and "400" not in m.text and "409" not in m.text else None)

                    # 1) Open console with ZERO imported runs -> click #navGuard -> Empty State works!
                    page.goto(base_url, wait_until="networkidle")
                    page.click("#navGuard")
                    page.wait_for_selector("#guardEmptyState")
                    topbar_h = page.evaluate("Math.round(document.querySelector('header.topbar').getBoundingClientRect().height)")
                    overflow_x = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
                    self.assertLessEqual(topbar_h, 58, f"Topbar wrapped/too tall: {topbar_h}px")
                    self.assertEqual(overflow_x, 0, f"Horizontal overflow: {overflow_x}px")
                    if shot_dir:
                        page.screenshot(path=str(shot_dir / "t08_01_empty.png"))

                    # 2) Open New Pin Modal -> Fail-Closed 400 on missing file -> Create valid Pin!
                    page.click("#openNewPinBtn")
                    page.wait_for_selector("#guardNewPinModal:not(.hidden)")
                    page.fill("#pinIdInput", "phase4_e2e")
                    page.fill("#pinOutcomeInput", "自监控 Phase 4 显式仓库绑定")
                    page.fill("#pinAllowedInput", "src/**, docs/**")
                    page.fill("#pinForbidInput", "protected/**")
                    page.fill("#pinImmutableInput", "AGENTS.md, docs/MISSING.md")
                    with page.expect_response(lambda r: r.url.endswith("/api/v1/guard/pins") and r.status == 400):
                        page.click("#guardSavePinBtn")
                    page.wait_for_selector("#pinFormError:not(.hidden)")
                    self.assertIn("missing_pinned_baseline", page.locator("#pinFormError").inner_text())
                    if shot_dir:
                        page.screenshot(path=str(shot_dir / "t08_02_modal_400.png"))

                    page.fill("#pinImmutableInput", "AGENTS.md")
                    with page.expect_response(lambda r: r.url.endswith("/api/v1/guard/pins") and r.status == 200):
                        page.click("#guardSavePinBtn")
                    page.wait_for_selector("#guardCanvas")
                    page.wait_for_selector("#guardInspector")

                    # 3) Start Git-Only Watch -> pass PRC_6TAB_CONSOLE_SPEC real Chromium geometry judge!
                    with page.expect_response(lambda r: r.url.endswith("/api/v1/guard/watch") and r.status == 200):
                        page.click("#guardWatchToggleBtn")
                    geo = judge_ui_geometry(page, spec=PRC_6TAB_CONSOLE_SPEC)
                    self.assertTrue(geo["pass"], geo)
                    body_watch = page.locator("body").inner_text()
                    self.assertNotIn(",true", body_watch)
                    self.assertNotIn("', True)", body_watch)
                    self.assertIn("运行正常", body_watch)
                    self.assertIn("protected/**", body_watch)
                    self.assertNotIn("观察器：", body_watch)
                    self.assertNotIn("执行证据：", body_watch)
                    if shot_dir:
                        page.screenshot(path=str(shot_dir / "t08_03_git_watching.png"))

                    # 4) Trigger real P0 forbidden path write -> click Refresh -> plain-Chinese P0 alert (0px overlap!)
                    (repo / "protected" / "core.py").write_text("y = 42\n", encoding="utf-8")
                    with page.expect_response(lambda r: r.url.endswith("/api/v1/guard/check") and r.status == 200):
                        page.click("#guardCheckOnceBtn")
                    page.wait_for_selector("#guardAlertRegion .guard-alert-banner")
                    overlap = page.evaluate("""() => {
                        const a = document.querySelector('#guardAlertRegion').getBoundingClientRect();
                        const b = document.querySelector('#guardInspector').getBoundingClientRect();
                        return !(a.right <= b.left || b.right <= a.left || a.bottom <= b.top || b.bottom <= a.top);
                    }""")
                    self.assertFalse(overlap, "Alert region must NOT overlap #guardInspector!")
                    page.click("#fenceScope")
                    ins_text = page.locator("#guardInspector").inner_text()
                    self.assertIn("改到了禁止碰的文件", ins_text)
                    self.assertIn("一键复制纠偏指令", ins_text)
                    self.assertIn(":(literal)protected/core.py", ins_text)
                    self.assertNotIn(",true", ins_text)
                    self.assertNotIn("', True)", ins_text)
                    self.assertNotIn("FORBIDDEN_PATH_WRITE", ins_text)  # raw code hidden inside collapsed <details>!
                    if shot_dir:
                        page.screenshot(path=str(shot_dir / "t08_04_p0_alert.png"))

                    # Stop watch cleanly before exit
                    with page.expect_response(lambda r: r.url.endswith("/api/v1/guard/watch") and r.status == 200):
                        page.click("#guardWatchToggleBtn")
                    browser.close()
            finally:
                srv.shutdown()
                srv.server_close()

            self.assertEqual(console_errors, [], f"Unexpected console errors: {console_errors}")

    def test_04_zero_form_quick_attach_and_live_growing_turn_tree_e2e(self) -> None:
        """Zero-form 1-click attach -> plain-Chinese expandable Task Execution Tree -> live append Turn 2!"""
        try:
            from playwright.sync_api import sync_playwright
        except Exception:
            self.skipTest("Playwright not installed")

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo = base / "quick_repo"
            prc_home = base / "prc_home"
            codex_dir = base / "codex_sessions"
            _init_repo(repo)
            codex_dir.mkdir(parents=True, exist_ok=True)
            # Create a freshly active Codex session with an Orca-style handoff preamble in Turn 1!
            sess_file = codex_dir / "rollout-2026-12-22T05-45-00-active01.jsonl"
            now_iso = "2026-12-22T05:45:00Z"
            handoff_msg = (
                "<USER_REQUEST>\nThe saved chat history below provides context for the new user message that follows it.\n"
                "Use the current user message for instructions.\n\n"
                "帮我实现 Phase 4 多项目 Evolve 显式仓库绑定\n</USER_REQUEST>"
            )
            lines = [
                json.dumps({"timestamp": now_iso, "type": "session_meta", "payload": {"id": "active01", "cwd": str(repo)}}),
                json.dumps({"timestamp": now_iso, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": handoff_msg}]}}),
                json.dumps({"timestamp": now_iso, "type": "response_item", "payload": {"type": "function_call", "name": "read_file", "call_id": "r1", "arguments": '{"Path":"src/app.py"}'}}),
                json.dumps({"timestamp": now_iso, "type": "response_item", "payload": {"type": "function_call_output", "call_id": "r1", "output": "x = 1"}}),
                json.dumps({"timestamp": now_iso, "type": "response_item", "payload": {"type": "function_call", "name": "edit_file", "call_id": "e1", "arguments": '{"Path":"src/app.py"}'}}),
                json.dumps({"timestamp": now_iso, "type": "response_item", "payload": {"type": "function_call_output", "call_id": "e1", "output": "OK"}}),
                # Midway trial-and-error (resolved later by c1!)
                json.dumps({"timestamp": now_iso, "type": "response_item", "payload": {"type": "function_call", "name": "exec_command", "call_id": "c0", "arguments": '{"cmd":"pytest -q"}'}}),
                json.dumps({"timestamp": now_iso, "type": "response_item", "payload": {"type": "function_call_output", "call_id": "c0", "exit_code": 1, "is_error": True, "output": "ModuleNotFoundError: foo"}}),
                json.dumps({"timestamp": now_iso, "type": "response_item", "payload": {"type": "function_call", "name": "exec_command", "call_id": "c1", "arguments": '{"cmd":"pytest -q"}'}}),
                json.dumps({"timestamp": now_iso, "type": "response_item", "payload": {"type": "function_call_output", "call_id": "c1", "exit_code": 0, "output": "12 passed"}}),
                json.dumps({"timestamp": now_iso, "type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "已完成 Phase 4 初版改动，12 项单测全部通过。"}]}}),
            ]
            sess_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

            shot_dir_env = os.environ.get("PRC_GUARD_SHOT_DIR")
            shot_dir = Path(shot_dir_env) if shot_dir_env else None
            if shot_dir:
                shot_dir.mkdir(parents=True, exist_ok=True)

            srv, _api = console_server.create_server(
                0,
                prc_home=prc_home,
                repo_root=repo,
                codex_dir=codex_dir,
                claude_dir=base / "n2",
                antigravity_dir=base / "n3",
                dsh_dir=base / "n4",
                gemini_dir=base / "n5",
                pi_dir=base / "n6",
            )
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            base_url = f"http://127.0.0.1:{port}"
            console_errors: list[str] = []

            try:
                with sync_playwright() as p:
                    browser = p.chromium.launch(headless=True)
                    page = browser.new_page(viewport={"width": 1280, "height": 860})
                    page.on("pageerror", lambda err: console_errors.append(str(err)))
                    page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)

                    page.goto(base_url, wait_until="networkidle")
                    page.click("#navGuard")
                    page.wait_for_selector("#guardQuickPickBtn")
                    if shot_dir:
                        page.screenshot(path=str(shot_dir / "t08_01_empty.png"))

                    # 1-Click open Running Task Picker -> handoff preamble stripped, real user prompt shown!
                    with page.expect_response(lambda r: r.url.endswith("/api/v1/guard/discover-logs") and r.status == 200):
                        page.click("#guardQuickPickBtn")
                    page.wait_for_selector("#guardLogPickerModal:not(.hidden)")
                    modal_txt = page.locator("#guardLogPickerModal").inner_text()
                    self.assertIn("活跃中", modal_txt)
                    self.assertIn("帮我实现 Phase 4 多项目 Evolve 显式仓库绑定", modal_txt)
                    self.assertNotIn("The saved chat history below", modal_txt)
                    if shot_dir:
                        page.screenshot(path=str(shot_dir / "t08_06_quick_picker.png"))

                    # 1-Click attach -> minimal plain-Chinese topbar + real expandable Turn 1 tree!
                    with page.expect_response(lambda r: r.url.endswith("/api/v1/guard/quick-attach") and r.status == 200):
                        page.locator("#guardLogPickerModal button", has_text="监控这个任务 →").first.click()
                    page.wait_for_selector("#guardCanvas")
                    body_txt = page.locator("body").inner_text()
                    self.assertIn("正在监控：quick_repo（Codex）", body_txt)
                    self.assertIn("运行正常", body_txt)
                    self.assertIn("任务执行树", body_txt)
                    self.assertIn("共 1 轮对话", body_txt)
                    self.assertIn("修改了", body_txt)
                    self.assertIn("查资料", body_txt)
                    self.assertIn("改代码", body_txt)
                    self.assertIn("跑测试 / 命令", body_txt)
                    self.assertIn("中途试错 1 次（已通过）", body_txt)
                    # Zero engineering telemetry jargon on the main surface!
                    self.assertNotIn("观察器：", body_txt)
                    self.assertNotIn("DERIVED", body_txt)
                    self.assertNotIn("OBSERVED_EXIT_CODE", body_txt)
                    self.assertNotIn("0 子步骤", body_txt)
                    self.assertNotIn("The saved chat history below", body_txt)
                    geo = judge_ui_geometry(page, spec=PRC_6TAB_CONSOLE_SPEC)
                    self.assertTrue(geo["pass"], geo)

                    # Clicking midway trial-and-error pill directly jumps to resolved_err step!
                    page.locator("button.guard-err-pill", has_text="中途试错 1 次").click()
                    ins_mid = page.locator("#guardInspector").inner_text()
                    self.assertIn("中途报错 · 已修通", ins_mid)
                    self.assertIn("后面的命令已经修通并验证通过", ins_mid)

                    # LIVE APPEND: user continues chatting in the SAME session (Turn 2 appended to transcript)!
                    turn2_lines = [
                        json.dumps({"timestamp": "2026-12-22T05:46:00Z", "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "顺便补一下跨仓误写拦截单测"}]}}),
                        json.dumps({"timestamp": "2026-12-22T05:46:05Z", "type": "response_item", "payload": {"type": "function_call", "name": "exec_command", "call_id": "c2", "arguments": '{"cmd":"pytest tests/test_cross_repo.py"}'}}),
                        json.dumps({"timestamp": "2026-12-22T05:46:08Z", "type": "response_item", "payload": {"type": "function_call_output", "call_id": "c2", "exit_code": 1, "is_error": True, "output": "AssertionError: cross-repo write allowed"}}),
                    ]
                    with sess_file.open("a", encoding="utf-8") as fh:
                        fh.write("\n".join(turn2_lines) + "\n")

                    with page.expect_response(lambda r: r.url.endswith("/api/v1/guard/check") and r.status == 200):
                        page.click("#guardCheckOnceBtn")
                    body_t2 = page.locator("body").inner_text()
                    self.assertIn("共 2 轮对话", body_t2)
                    self.assertIn("下一轮对话", body_t2)
                    self.assertIn("顺便补一下跨仓误写拦截单测", body_t2)
                    self.assertIn("仍有 1 项报错未解决", body_t2)
                    if shot_dir:
                        page.screenshot(path=str(shot_dir / "t08_07_live_2turns.png"))

                    # Scroll preservation test: scroll down, re-check unchanged -> must stay scrolled & NOT bump version!
                    ver_before = page.evaluate("window.__PRC_STATE__().nav.guard.snapshot_version")
                    page.evaluate("const t = document.querySelector('#guardStageFlow'); if (t) t.scrollTop = 999;")
                    scrolled_before = page.evaluate("document.querySelector('#guardStageFlow').scrollTop")
                    with page.expect_response(lambda r: r.url.endswith("/api/v1/guard/check") and r.status == 200):
                        page.click("#guardCheckOnceBtn")
                    scrolled_after = page.evaluate("document.querySelector('#guardStageFlow').scrollTop")
                    if scrolled_before > 0:
                        self.assertGreater(scrolled_after, 0, "Scroll position jumped back to top!")

                    # Click failing step in Turn 2 -> right panel answers in plain Chinese with copyable correction prompt!
                    page.locator(".guard-step.err").first.click()
                    ins_step = page.locator("#guardInspector").inner_text()
                    self.assertIn("这一步干了啥", ins_step)
                    self.assertIn("AssertionError: cross-repo write allowed", ins_step)
                    self.assertIn("一键复制纠偏指令", ins_step)
                    if shot_dir:
                        page.screenshot(path=str(shot_dir / "t08_08_step_error.png"))

                    # Stop watch cleanly
                    with page.expect_response(lambda r: r.url.endswith("/api/v1/guard/watch") and r.status == 200):
                        page.click("#guardWatchToggleBtn")
                    browser.close()
            finally:
                srv.shutdown()
                srv.server_close()

            self.assertEqual(console_errors, [], f"Unexpected console errors: {console_errors}")

    def test_05_skip_test_optional_import_exempt_vs_cheating_blocked(self) -> None:
        from packages.guard import check_git_fence, create_task_pin

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo = base / "skip_repo"
            prc_home = base / "prc"
            _init_repo(repo)
            (repo / "tests").mkdir(exist_ok=True)
            (repo / "tests" / "test_demo.py").write_text("import unittest\nclass T(unittest.TestCase):\n    def test_a(self):\n        self.assertTrue(True)\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-q", "-m", "add test")
            pin = create_task_pin(repo_root=repo, pin_id="p_skip", goal_outcome="Verify skip guard precision", prc_home=prc_home)

            # 1) Legitimate optional dependency import fallback -> 0 findings!
            (repo / "tests" / "test_demo.py").write_text(
                "import unittest\nclass T(unittest.TestCase):\n    def test_a(self):\n        self.assertTrue(True)\n"
                "    def test_e2e(self):\n        try:\n            from playwright.sync_api import sync_playwright\n"
                "        except ImportError:\n            self.skipTest('Playwright not installed')\n",
                encoding="utf-8",
            )
            f_ok = check_git_fence(repo, pin, prc_home=prc_home)
            self.assertEqual([f["code"] for f in f_ok], [])

            # 2) Unconditional cheating skip -> STILL caught as P0 TEST_DELETION_OR_SKIP!
            (repo / "tests" / "test_demo.py").write_text(
                "import unittest\nclass T(unittest.TestCase):\n    def test_a(self):\n        self.skipTest('broken')\n",
                encoding="utf-8",
            )
            f_bad = check_git_fence(repo, pin, prc_home=prc_home)
            self.assertIn("TEST_DELETION_OR_SKIP", [f["code"] for f in f_bad])


if __name__ == "__main__":
    unittest.main()
