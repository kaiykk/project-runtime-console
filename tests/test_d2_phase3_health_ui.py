"""PRC v2 Direction 2 Phase 3 tests: `/api/v1/audit/*` APIs + `0. 体检` 5-State Playwright E2E."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apps.console.server import Handler  # noqa: E402
from apps.console.v1_api import PrcV1Api  # noqa: E402
from packages.audit import AuditCacheStore  # noqa: E402
from packages.importers.registry import PrcRegistry  # noqa: E402


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _build_phase3_fixtures(base: Path, now: datetime) -> dict[str, Path]:
    codex_dir = base / "codex"
    agy_dir = base / "agy"
    dsh_dir = base / "dsh"
    empty_dir = base / "empty"
    codex_dir.mkdir(parents=True)
    agy_dir.mkdir(parents=True)
    dsh_dir.mkdir(parents=True)
    empty_dir.mkdir(parents=True)

    repo_alpha = base / "repo_alpha"
    repo_beta = base / "repo_beta"
    repo_clean = base / "repo_clean"
    for r in (repo_alpha, repo_beta, repo_clean):
        (r / ".git").mkdir(parents=True)

    # 1) repo_alpha: Codex confirmed same-target strategy loop -> NEED_ATTENTION
    loop_file = codex_dir / "rollout-alpha-loop.jsonl"
    loop_file.write_text(
        "\n".join([
            json.dumps({"type": "session_meta", "timestamp": _iso(now - timedelta(hours=5)), "payload": {"id": "p3_alpha_loop", "cwd": str(repo_alpha)}}),
            json.dumps({"type": "response_item", "timestamp": _iso(now - timedelta(hours=5)), "payload": {"type": "message", "role": "user", "content": "Fix failing parser test"}}),
            json.dumps({"type": "response_item", "timestamp": _iso(now - timedelta(hours=4, minutes=50)), "payload": {"type": "function_call", "call_id": "c1", "name": "bash", "arguments": json.dumps({"cmd": "pytest tests/test_parser.py"})}}),
            json.dumps({"type": "response_item", "timestamp": _iso(now - timedelta(hours=4, minutes=49)), "payload": {"type": "function_call_output", "call_id": "c1", "exit_code": 1, "is_error": True, "output": "AssertionError: parser mismatch"}}),
            json.dumps({"type": "response_item", "timestamp": _iso(now - timedelta(hours=4, minutes=48)), "payload": {"type": "function_call", "call_id": "c2", "name": "bash", "arguments": json.dumps({"cmd": "pytest tests/test_parser.py"})}}),
            json.dumps({"type": "response_item", "timestamp": _iso(now - timedelta(hours=4, minutes=47)), "payload": {"type": "function_call_output", "call_id": "c2", "exit_code": 1, "is_error": True, "output": "AssertionError: parser mismatch"}}),
            json.dumps({"type": "response_item", "timestamp": _iso(now - timedelta(hours=4, minutes=46)), "payload": {"type": "function_call", "call_id": "c3", "name": "bash", "arguments": json.dumps({"cmd": "pytest tests/test_parser.py"})}}),
            json.dumps({"type": "response_item", "timestamp": _iso(now - timedelta(hours=4, minutes=45)), "payload": {"type": "function_call_output", "call_id": "c3", "exit_code": 1, "is_error": True, "output": "AssertionError: parser mismatch"}}),
        ]) + "\n",
        encoding="utf-8",
    )

    # 2) repo_beta: Codex suspected human correction -> WATCH (confirmable in drawer!)
    beta_file = codex_dir / "rollout-beta-watch.jsonl"
    beta_file.write_text(
        "\n".join([
            json.dumps({"type": "session_meta", "timestamp": _iso(now - timedelta(hours=3)), "payload": {"id": "p3_beta_watch", "cwd": str(repo_beta)}}),
            json.dumps({"type": "response_item", "timestamp": _iso(now - timedelta(hours=3)), "payload": {"type": "message", "role": "user", "content": "Update checkout helper"}}),
            json.dumps({"type": "response_item", "timestamp": _iso(now - timedelta(hours=2, minutes=50)), "payload": {"type": "message", "role": "assistant", "content": "Rewrote checkout flow"}}),
            json.dumps({"type": "response_item", "timestamp": _iso(now - timedelta(hours=2, minutes=40)), "payload": {"type": "message", "role": "user", "content": "先停一下，方向错了，你把边界条件改跑偏了，回退重做"}}),
        ]) + "\n",
        encoding="utf-8",
    )

    # 3) repo_clean: Codex clean completed session -> NO_ISSUE_OBSERVED
    clean_file = codex_dir / "rollout-clean-ok.jsonl"
    clean_file.write_text(
        "\n".join([
            json.dumps({"type": "session_meta", "timestamp": _iso(now - timedelta(hours=2)), "payload": {"id": "p3_clean_ok", "cwd": str(repo_clean)}}),
            json.dumps({"type": "response_item", "timestamp": _iso(now - timedelta(hours=2)), "payload": {"type": "message", "role": "user", "content": "Run formatting check"}}),
            json.dumps({"type": "response_item", "timestamp": _iso(now - timedelta(hours=1, minutes=55)), "payload": {"type": "message", "role": "assistant", "content": "All formatting checks passed."}}),
        ]) + "\n",
        encoding="utf-8",
    )

    # 4) UNSCOPED Antigravity general chat session with multi-line <USER_REQUEST> wrapper & correction hint!
    agy_sess = agy_dir / "s_agy_unscoped" / "brain" / "c1" / ".system_generated" / "logs"
    agy_sess.mkdir(parents=True)
    (agy_sess / "transcript.jsonl").write_text(
        json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "<USER_REQUEST>\nExplain CAP theorem briefly\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nThe current local time is: 2026-12-21\n</ADDITIONAL_METADATA>", "created_at": _iso(now - timedelta(hours=1))}) + "\n"
        + json.dumps({"type": "PLANNER_RESPONSE", "content": "Consistency, availability, partition tolerance.", "created_at": _iso(now - timedelta(minutes=58))}) + "\n"
        + json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "<USER_REQUEST>\n先停一下，方向错了，请按分布式系统教材定义重写\n</USER_REQUEST>", "created_at": _iso(now - timedelta(minutes=55))}) + "\n",
        encoding="utf-8",
    )

    return {
        "codex": codex_dir,
        "claude_code": empty_dir,
        "antigravity": agy_dir,
        "dsh": dsh_dir,
        "gemini_cli": empty_dir,
        "pi": empty_dir,
        "beta_file": beta_file,
    }


class Direction2Phase3HealthApiAndUiTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="prc_d2_p3_")
        self.base_dir = Path(self._td.name)
        self.prc_home = self.base_dir / "prc_home"
        self.repo_root = self.base_dir / "repo"
        self.repo_root.mkdir(parents=True)
        (self.repo_root / "AGENTS.md").write_text("# Agents\n", encoding="utf-8")

        self.now = datetime.now(timezone.utc)
        self.fixtures = _build_phase3_fixtures(self.base_dir, self.now)
        self.api = PrcV1Api(
            prc_home=self.prc_home,
            repo_root=self.repo_root,
            csrf_nonce="p3_test_csrf_nonce_12345",
            codex_dir=self.fixtures["codex"],
            claude_dir=self.fixtures["claude_code"],
            antigravity_dir=self.fixtures["antigravity"],
            dsh_dir=self.fixtures["dsh"],
            gemini_dir=self.fixtures["gemini_cli"],
            pi_dir=self.fixtures["pi"],
        )
        api_inst = self.api

        class _TestHandler(Handler):
            v1_api = api_inst

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _TestHandler)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._srv_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._srv_thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._td.cleanup()

    def _get(self, path: str) -> tuple[int, dict[str, Any]]:
        req = urllib.request.Request(f"{self.base_url}{path}", method="GET")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read().decode("utf-8"))

    def _post(self, path: str, payload: dict[str, Any], *, csrf: str | None = None, origin: str | None = None) -> tuple[int, dict[str, Any]]:
        data = json.dumps(payload).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Origin": origin if origin is not None else self.base_url,
            "X-PRC-CSRF": csrf if csrf is not None else self.api.csrf_nonce,
        }
        req = urllib.request.Request(f"{self.base_url}{path}", data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read().decode("utf-8"))

    def test_audit_api_endpoints_security_lock_confirm_and_drift(self) -> None:
        # 1) GET /api/v1/audit/latest before any run: zero scan, has_snapshot=False
        st, latest = self._get("/api/v1/audit/latest")
        self.assertEqual(st, 200)
        self.assertFalse(latest["has_snapshot"])
        self.assertIsNone(latest["snapshot"])
        self.assertEqual(PrcRegistry(prc_home=self.prc_home).list_sources(include_local_paths=False), [])

        # 2) Method & CSRF/Origin guards
        for p in ("/api/v1/audit/run", "/api/v1/audit/confirm", "/api/v1/audit/drilldown"):
            st_m, _ = self._get(p)
            self.assertEqual(st_m, 405, p)
        st_bad_csrf, _ = self._post("/api/v1/audit/run", {"days": 7}, csrf="wrong")
        self.assertEqual(st_bad_csrf, 403)
        st_bad_orig, _ = self._post("/api/v1/audit/run", {"days": 7}, origin="http://evil.example:9999")
        self.assertEqual(st_bad_orig, 403)

        # 3) Non-reentrant lock rejects concurrent run with 409
        self.api._audit_lock.acquire()
        try:
            st_busy, busy_body = self._post("/api/v1/audit/run", {"days": 7})
            self.assertEqual(st_busy, 409)
            self.assertEqual(busy_body["error"], "audit_run_in_progress")
        finally:
            self.api._audit_lock.release()

        # 4) Explicit POST /api/v1/audit/run succeeds, zero host path leaks, registry stays untouched!
        st_run, run_body = self._post("/api/v1/audit/run", {"days": 7})
        self.assertEqual(st_run, 200, run_body)
        self.assertNotIn(str(self.base_dir), json.dumps(run_body))
        self.assertEqual(PrcRegistry(prc_home=self.prc_home).list_sources(include_local_paths=False), [])

        snap = run_body["snapshot"]
        self.assertEqual(snap["summary"]["projects_total"], 3)
        self.assertEqual(snap["summary"]["need_attention_count"], 1)
        self.assertEqual(snap["summary"]["watch_count"], 1)
        self.assertEqual(snap["summary"]["no_issue_observed_count"], 1)
        self.assertEqual(snap["summary"]["unscoped_sessions_count"], 1)
        # QA R1 P1-1 regression: Antigravity multi-line <USER_REQUEST> wrapper MUST NEVER leak into quote or title_preview!
        unsc_fs = snap["unscoped"]["flagged_sessions"][0]
        self.assertNotIn("<USER_REQUEST>", unsc_fs["title_preview"])
        self.assertIn("Explain CAP theorem briefly", unsc_fs["title_preview"])
        self.assertNotIn("<USER_REQUEST>", unsc_fs["signals"][0]["quote"])
        self.assertIn("方向错了", unsc_fs["signals"][0]["quote"])

        # 5) Snapshot lookup by ID (valid 200, missing/traversal 404)
        st_snap, snap_resp = self._get(f"/api/v1/audit/snapshots/{snap['audit_id']}")
        self.assertEqual(st_snap, 200)
        self.assertEqual(snap_resp["snapshot"]["audit_id"], snap["audit_id"])
        st_404, _ = self._get("/api/v1/audit/snapshots/does_not_exist")
        self.assertEqual(st_404, 404)

        # 6) Two-tier live confirmation: WATCH (repo_beta) -> confirm -> NEED_ATTENTION; then dismiss -> NO_ISSUE_OBSERVED
        beta_card = next(p for p in snap["projects"] if p["project_label"] == "repo_beta")
        self.assertEqual(beta_card["issue_status"], "WATCH")
        fs = beta_card["flagged_sessions"][0]
        sig = fs["signals"][0]

        st_c1, c1 = self._post("/api/v1/audit/confirm", {
            "audit_id": snap["audit_id"],
            "project_key": beta_card["project_key"],
            "logical_root_session_key": fs["logical_root_session_key"],
            "bundle_sha256": fs["bundle_sha256"],
            "event_id": sig["event_id"],
            "field": sig["field"],
            "quote_sha256": sig["quote_sha256"],
            "verdict": "CONFIRMED_HUMAN_CORRECTION",
        })
        self.assertEqual(st_c1, 200, c1)
        beta_after_conf = next(p for p in c1["snapshot"]["projects"] if p["project_label"] == "repo_beta")
        self.assertEqual(beta_after_conf["issue_status"], "NEED_ATTENTION")
        self.assertEqual(c1["snapshot"]["summary"]["need_attention_count"], 2)

        # Evolve bridge surfaces confirmed audit projects & blocks cross-repo import into mismatched repo_root (`repo`)!
        st_ev, ev_state = self._get("/api/v1/evolve")
        self.assertEqual(st_ev, 200)
        conf_projs = ev_state.get("audit_confirmed_projects") or []
        beta_bridge = next((x for x in conf_projs if x["project_label"] == "repo_beta"), None)
        self.assertIsNotNone(beta_bridge)
        self.assertFalse(beta_bridge["matches_current_repo"])
        st_cross, cross_body = self._post("/api/v1/evolve/import-confirmed", {"project_key": beta_card["project_key"]})
        self.assertEqual(st_cross, 403, cross_body)
        self.assertEqual(cross_body["error"], "cross_repo_import_blocked")

        st_c2, c2 = self._post("/api/v1/audit/confirm", {
            "audit_id": snap["audit_id"],
            "project_key": beta_card["project_key"],
            "logical_root_session_key": fs["logical_root_session_key"],
            "bundle_sha256": fs["bundle_sha256"],
            "event_id": sig["event_id"],
            "field": sig["field"],
            "quote_sha256": sig["quote_sha256"],
            "verdict": "NORMAL_EXPLORATION_FALSE_POSITIVE",
        })
        self.assertEqual(st_c2, 200, c2)
        beta_after_fp = next(p for p in c2["snapshot"]["projects"] if p["project_label"] == "repo_beta")
        self.assertEqual(beta_after_fp["issue_status"], "NO_ISSUE_OBSERVED")
        self.assertEqual(c2["snapshot"]["summary"]["need_attention_count"], 1)

        # 7) Verified drilldown: MATCHED -> 200 READY; mutate file -> 409 DRIFT; explicit override -> 200 READY; delete -> 409 MISSING
        st_dd1, dd1 = self._post("/api/v1/audit/drilldown", {
            "provider": fs["provider"],
            "logical_root_session_key": fs["logical_root_session_key"],
            "bundle_sha256": fs["bundle_sha256"],
        })
        self.assertEqual(st_dd1, 200, dd1)
        self.assertEqual(dd1["status"], "READY")
        self.assertFalse(dd1["drifted_override"])
        self.assertNotIn(str(self.base_dir), json.dumps(dd1))

        # Mutate beta file -> MUST block with 409 SOURCE_DRIFTED_SINCE_AUDIT
        with self.fixtures["beta_file"].open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "response_item", "timestamp": _iso(self.now), "payload": {"type": "message", "role": "assistant", "content": "appended line"}}) + "\n")

        st_dd2, dd2 = self._post("/api/v1/audit/drilldown", {
            "provider": fs["provider"],
            "logical_root_session_key": fs["logical_root_session_key"],
            "bundle_sha256": fs["bundle_sha256"],
        })
        self.assertEqual(st_dd2, 409, dd2)
        self.assertEqual(dd2["status"], "SOURCE_DRIFTED_SINCE_AUDIT")
        self.assertNotIn(str(self.base_dir), json.dumps(dd2))

        # Explicit user override allows opening latest version cleanly
        st_dd3, dd3 = self._post("/api/v1/audit/drilldown", {
            "provider": fs["provider"],
            "logical_root_session_key": fs["logical_root_session_key"],
            "bundle_sha256": fs["bundle_sha256"],
            "allow_drifted_latest": True,
        })
        self.assertEqual(st_dd3, 200, dd3)
        self.assertTrue(dd3["drifted_override"])

        # Delete file -> 409 SOURCE_MISSING_OR_MOVED
        self.fixtures["beta_file"].unlink()
        st_dd4, dd4 = self._post("/api/v1/audit/drilldown", {
            "provider": fs["provider"],
            "logical_root_session_key": fs["logical_root_session_key"],
            "bundle_sha256": fs["bundle_sha256"],
        })
        self.assertEqual(st_dd4, 409, dd4)
        self.assertEqual(dd4["status"], "SOURCE_MISSING_OR_MOVED")

    def test_playwright_e2e_phase3_all_five_states_drawer_confirm_drift_and_return(self) -> None:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("playwright not installed in test Python environment")

        shot_dir_env = os.environ.get("PRC_P3_SHOT_DIR")
        shot_dir = Path(shot_dir_env) if shot_dir_env else None
        if shot_dir:
            shot_dir.mkdir(parents=True, exist_ok=True)

        console_errors: list[str] = []
        page_errors: list[str] = []
        unexpected_5xx: list[str] = []

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1280, "height": 860})
            page = context.new_page()
            page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            page.on("response", lambda r: unexpected_5xx.append(f"{r.status} {r.url}") if r.status >= 500 else None)

            # STATE 2: First-run honest empty state (0 registered runs, NOT blocked by !state.bundle!)
            page.goto(self.base_url, wait_until="networkidle")
            page.wait_for_selector("#navHealth.on")
            page.wait_for_selector("#healthEmptyState")
            topbar_box = page.locator("header.topbar").bounding_box()
            assert topbar_box is not None
            self.assertLessEqual(topbar_box["height"], 66.0, f"Topbar wrapped at 1280px: {topbar_box}")
            if shot_dir:
                page.screenshot(path=str(shot_dir / "01_health_empty.png"), full_page=True)

            # STATE 3 (Scanning in progress) -> STATE 1 (Populated Report)
            gate_event = threading.Event()

            def _slow_audit_route(route: Any) -> None:
                gate_event.wait(timeout=4.0)
                route.continue_()

            page.route("**/api/v1/audit/run", _slow_audit_route)
            page.click("#firstRunHealthAuditBtn")
            page.wait_for_selector("#healthRunningBanner")
            self.assertTrue(page.locator("#runHealthAuditBtn").is_disabled())
            if shot_dir:
                page.screenshot(path=str(shot_dir / "02_health_scanning.png"), full_page=True)
            gate_event.set()
            page.unroute("**/api/v1/audit/run", _slow_audit_route)

            # Wait for populated report anchors
            page.wait_for_selector("#healthCoverageBar")
            page.wait_for_selector("#healthGroupNeedAttention .health-card")
            page.wait_for_selector("#healthGroupWatch .health-card")
            page.wait_for_selector("#healthGroupClean .health-clean-row")
            page.wait_for_selector("#healthUnscopedRow")
            self.assertIn("repo_alpha", page.locator("#healthGroupNeedAttention").inner_text())
            self.assertIn("repo_beta", page.locator("#healthGroupWatch").inner_text())
            self.assertIn("repo_clean", page.locator("#healthGroupClean").inner_text())

            # Toggle 6-provider coverage manifest
            page.click("#toggleCoverageManifestBtn")
            page.wait_for_selector("#healthCoverageDetails:not(.hidden)")
            self.assertIn("Codex", page.locator("#healthCoverageDetails").inner_text())
            if shot_dir:
                page.screenshot(path=str(shot_dir / "03_health_populated.png"), full_page=True)

            # Open Project Evidence Drawer on repo_beta -> Live Two-Tier Confirmation -> Promotes to NEED_ATTENTION!
            beta_card_loc = page.locator("#healthGroupWatch .health-card", has_text="repo_beta")
            beta_card_loc.locator("button", has_text="查看关键证据").click()
            page.wait_for_selector("#healthDrawer:not(.hidden)")
            self.assertIn("方向错了", page.locator("#healthDrawerBody").inner_text())
            with page.expect_response(lambda r: r.url.endswith("/api/v1/audit/confirm") and r.status == 200):
                page.locator("#healthDrawerBody button", has_text="确认为纠偏").first.click()
            self.assertIn("需处理", page.locator("#healthDrawerTitle").inner_text())
            self.assertEqual(page.locator("#healthAttentionBadge").inner_text().strip(), "2")
            if shot_dir:
                page.screenshot(path=str(shot_dir / "04_health_drawer_confirmed.png"), full_page=False)

            # One-Click Drilldown -> Lands in 1. Work -> Sticky Return Bar restores 0. Health + same open drawer!
            with page.expect_response(lambda r: r.url.endswith("/api/v1/audit/drilldown") and r.status == 200):
                page.locator("#healthDrawerBody button", has_text="一键深挖进入 Work").first.click()
            page.wait_for_selector("#workTimeline svg")
            page.wait_for_selector("#returnBar:not(.hidden)")
            self.assertIn("0. 体检", page.locator("#returnBtn").inner_text())

            page.click("#returnBtn")
            page.wait_for_selector("#navHealth.on")
            page.wait_for_selector("#healthDrawer:not(.hidden)")
            self.assertIn("repo_beta", page.locator("#healthDrawerTitle").inner_text())
            # QA R1 P2-1 & P2-2 regressions: localized integrity pill & cleared drilldown toast after return
            self.assertIn("完整会话", page.locator("#healthDrawerBody").inner_text())
            self.assertNotIn("COMPLETE", page.locator("#healthDrawerBody").inner_text())
            page.wait_for_selector("#toastArea.hidden", state="attached")

            # Mutate beta file -> Click Drilldown -> Explicit 409 SHA-256 Drift Alert (never silently opens!)
            with self.fixtures["beta_file"].open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "response_item", "timestamp": _iso(self.now), "payload": {"type": "message", "role": "assistant", "content": "drifted tail"}}) + "\n")
            with page.expect_response(lambda r: r.url.endswith("/api/v1/audit/drilldown") and r.status == 409):
                page.locator("#healthDrawerBody button", has_text="一键深挖进入 Work").first.click()
            page.wait_for_selector("#healthDriftAlert")
            self.assertIn("SHA-256 漂移", page.locator("#healthDriftAlert").inner_text())
            if shot_dir:
                page.screenshot(path=str(shot_dir / "05_health_drift_alert.png"), full_page=False)
            page.keyboard.press("Escape")
            page.wait_for_selector("#healthDrawer", state="hidden")

            # STATE 4: Truncated / Partial Coverage Banner (run with max_bundles=1)
            st_tr, tr_body = self._post("/api/v1/audit/run", {"days": 7, "max_bundles": 1})
            self.assertEqual(st_tr, 200, tr_body)
            page.reload(wait_until="networkidle")
            page.wait_for_selector("#healthTruncatedBanner")
            if shot_dir:
                page.screenshot(path=str(shot_dir / "06_health_truncated.png"), full_page=True)

            # STATE 5: Stale Report (>7 Days Old) Banner
            astore = AuditCacheStore(prc_home=self.prc_home)
            idx = astore.load_index()
            snap_cur = astore.load_snapshot(idx["latest_audit_id"])
            assert snap_cur is not None
            snap_cur["generated_at"] = _iso(self.now - timedelta(days=10))
            astore.save_snapshot(snap_cur)
            page.reload(wait_until="networkidle")
            page.wait_for_selector("#healthStaleBanner")
            self.assertIn("10 天前", page.locator("#healthStaleBanner").inner_text())
            if shot_dir:
                page.screenshot(path=str(shot_dir / "07_health_stale.png"), full_page=True)

            browser.close()

        unexpected_console = [e for e in console_errors if "409 (Conflict)" not in e]
        self.assertEqual(unexpected_console, [], f"Unexpected console errors: {console_errors}")
        self.assertEqual(len(console_errors), 1, f"Expected exactly 1 intentional 409 drift console entry, got: {console_errors}")
        self.assertEqual(page_errors, [], f"Page errors: {page_errors}")
        self.assertEqual(unexpected_5xx, [], f"5xx errors: {unexpected_5xx}")


if __name__ == "__main__":
    unittest.main()
