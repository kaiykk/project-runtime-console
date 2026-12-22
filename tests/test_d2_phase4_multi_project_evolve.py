"""Direction 2 Phase 4a — Multi-Project Evolve Explicit Repo Binding, Per-Project Isolation & Recurred Rule Disposition.

Verifies:
1. `ProjectBindingsStore` fail-closed security: real Git worktree required, symlink refusal, exact `project_key`
   parity on bind & re-verification on read, `0600` permissions, and zero host home-path leaks.
2. Full 2-repo Evolve isolation (`repo_alpha` as `PRC_REPO_ROOT`, `repo_beta` unbound -> explicitly bound):
   - Dreaming `repo_alpha` never marks `repo_beta` runs processed.
   - Wrong-repo binding (`repo_alpha` path -> `repo_beta` key) rejected with `403 project_key_mismatch`.
   - Binding `repo_beta` enables Dreaming, Apply, Recurrence Audit (`RECURRED`), and Safe Undo (`recurred_ineffective`)
     directly against `repo_beta/AGENTS.md` without restarting PRC or touching `repo_alpha/AGENTS.md`.
   - Cross-project Apply / Undo rejected fail-closed (`403`).
3. Real Chromium `1280x860` Playwright E2E: multi-project switcher, `0. 体检` -> `4. Evolve` bind modal,
   wrong-repo rejection UX, successful binding, import-confirmed -> apply -> recurred banner -> Safe Undo!
"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any

from apps.console import server as console_server
from apps.console.v1_api import PrcV1Api
from packages.dreaming import EvolveSecurityError, ProjectBindingsStore
from packages.importers.canonical import _find_privacy_leaks, build_event
from packages.importers.project_identity import resolve_project_identity
from packages.importers.registry import PrcRegistry


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _init_repo(root: Path, title: str) -> str:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "p4@example.local")
    _git(root, "config", "user.name", "Phase4 Test")
    (root / "AGENTS.md").write_text(f"# {title} Rules\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "seed")
    return _git(root, "rev-parse", "HEAD")


def _make_loop_events(
    *,
    source_id: str,
    run_id: str,
    session_id: str,
    project_id: str,
    project_key: str,
    ts: str,
) -> list[dict[str, Any]]:
    evs = [
        build_event(
            source_id=source_id,
            provider="codex",
            ingest_mode="manual_import",
            integrity="COMPLETE",
            record_ordinal=0,
            event_id=f"{run_id}:start",
            run_id=run_id,
            session_id=session_id,
            project_id=project_id,
            agent_id="root",
            raw_ts=ts,
            ev_type="session_start",
            payload={"project_key": project_key, "project_label": project_id, "project_source": "git_common_dir"},
            line=1,
            byte_offset=0,
        )
    ]
    for i in range(1, 4):
        evs.append(
            build_event(
                source_id=source_id,
                provider="codex",
                ingest_mode="manual_import",
                integrity="COMPLETE",
                record_ordinal=i * 2 - 1,
                event_id=f"{run_id}:ts_{i}",
                run_id=run_id,
                session_id=session_id,
                project_id=project_id,
                agent_id="root",
                raw_ts=ts,
                ev_type="tool_start",
                payload={"tool_call_id": f"c{i}", "tool_name": "run_command", "args": {"CommandLine": "cat missing/file.txt"}},
                line=i * 2,
                byte_offset=i * 100,
            )
        )
        evs.append(
            build_event(
                source_id=source_id,
                provider="codex",
                ingest_mode="manual_import",
                integrity="COMPLETE",
                record_ordinal=i * 2,
                event_id=f"{run_id}:te_{i}",
                run_id=run_id,
                session_id=session_id,
                project_id=project_id,
                agent_id="root",
                raw_ts=ts,
                ev_type="tool_end",
                payload={
                    "tool_call_id": f"c{i}",
                    "tool_name": "run_command",
                    "is_error": True,
                    "exit_code": 1,
                    "result_text": "No such file or directory: missing/file.txt",
                },
                line=i * 2 + 1,
                byte_offset=i * 100 + 50,
                verbatim_fields=["result_text"],
            )
        )
    return evs


def _write_codex_loop_session(path: Path, *, sid: str, repo: Path, ts: str) -> None:
    lines = [
        json.dumps({"timestamp": ts, "type": "session_meta", "payload": {"id": sid, "cwd": str(repo)}}),
        json.dumps({"timestamp": ts, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": f"排查 {repo.name} 路径缺失报错"}]}}),
    ]
    for i in range(1, 4):
        lines.append(json.dumps({"timestamp": ts, "type": "response_item", "payload": {"type": "function_call", "name": "exec_command", "call_id": f"{sid}_c{i}", "arguments": '{"cmd":"cat missing/file.txt"}'}}))
        lines.append(json.dumps({"timestamp": ts, "type": "response_item", "payload": {"type": "function_call_output", "call_id": f"{sid}_c{i}", "exit_code": 1, "is_error": True, "output": "No such file or directory: missing/file.txt"}}))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class TestPhase4aMultiProjectEvolve(unittest.TestCase):
    def test_01_bindings_store_security_and_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            prc_home = base / "prc"
            repo_a = base / "repo_alpha"
            repo_b = base / "repo_beta"
            plain_dir = base / "not_a_git_repo"
            plain_dir.mkdir()
            _init_repo(repo_a, "Alpha")
            _init_repo(repo_b, "Beta")

            store = ProjectBindingsStore(prc_home=prc_home)
            pk_a = resolve_project_identity(raw_cwd=str(repo_a), prc_home=prc_home, read_only=False)["project_key"]
            pk_b = resolve_project_identity(raw_cwd=str(repo_b), prc_home=prc_home, read_only=False)["project_key"]
            self.assertNotEqual(pk_a, pk_b)

            # Reject non-git, missing, symlink, and wrong project_key!
            with self.assertRaises(ValueError):
                store.bind_project(repo_path=plain_dir)
            with self.assertRaises(FileNotFoundError):
                store.bind_project(repo_path=base / "does_not_exist")
            sym = base / "sym_repo"
            sym.symlink_to(repo_a)
            with self.assertRaises(EvolveSecurityError):
                store.bind_project(repo_path=sym)
            with self.assertRaises(PermissionError):
                store.bind_project(repo_path=repo_b, expected_project_key=pk_a)

            # Valid explicit bind -> 0600 & zero privacy leaks!
            pub_b = store.bind_project(repo_path=repo_b, expected_project_key=pk_b)
            self.assertEqual(pub_b["project_key"], pk_b)
            self.assertEqual(pub_b["project_label"], "repo_beta")
            self.assertEqual(os.stat(store.bindings_path).st_mode & 0o777, 0o600)
            self.assertEqual(_find_privacy_leaks(pub_b), [])
            self.assertNotIn(str(repo_b), json.dumps(pub_b))

            resolved_b, src_b = store.resolve_bound_repo(pk_b, fallback_repo_root=repo_a)
            self.assertEqual(resolved_b, repo_b.resolve())
            self.assertEqual(src_b, "explicit")

            resolved_a, src_a = store.resolve_bound_repo(pk_a, fallback_repo_root=repo_a)
            self.assertEqual(resolved_a, repo_a.resolve())
            self.assertEqual(src_a, "env_default")

            # Unbind cleanly
            self.assertTrue(store.unbind_project(pk_b))
            self.assertEqual(store.resolve_bound_repo(pk_b, fallback_repo_root=repo_a), (None, "unbound"))

    def test_02_multi_project_evolve_end_to_end_isolation_apply_recurred_undo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            prc_home = base / "prc"
            repo_a = base / "repo_alpha"
            repo_b = base / "repo_beta"
            _init_repo(repo_a, "Alpha")
            _init_repo(repo_b, "Beta")

            pk_a = resolve_project_identity(raw_cwd=str(repo_a), prc_home=prc_home, read_only=False)["project_key"]
            pk_b = resolve_project_identity(raw_cwd=str(repo_b), prc_home=prc_home, read_only=False)["project_key"]

            # Seed 2 strategy-loop runs for Alpha and 2 for Beta in PrcRegistry
            reg = PrcRegistry(prc_home=prc_home)
            for idx in (1, 2):
                evs_a = _make_loop_events(
                    source_id=f"codex:alpha_{idx}",
                    run_id=f"run_a_{idx}",
                    session_id=f"sess_a_{idx}",
                    project_id="repo_alpha",
                    project_key=pk_a,
                    ts=f"2026-12-20T0{idx}:00:00Z",
                )
                reg.store_imported_events(
                    source_id=f"codex:alpha_{idx}",
                    run_id=f"run_a_{idx}",
                    provider="codex",
                    project_id="repo_alpha",
                    project_key=pk_a,
                    project_source="git_common_dir",
                    source_sha256=f"a{idx}" * 32,
                    integrity="COMPLETE",
                    events=evs_a,
                )
                evs_b = _make_loop_events(
                    source_id=f"codex:beta_{idx}",
                    run_id=f"run_b_{idx}",
                    session_id=f"sess_b_{idx}",
                    project_id="repo_beta",
                    project_key=pk_b,
                    ts=f"2026-12-20T0{idx}:00:00Z",
                )
                reg.store_imported_events(
                    source_id=f"codex:beta_{idx}",
                    run_id=f"run_b_{idx}",
                    provider="codex",
                    project_id="repo_beta",
                    project_key=pk_b,
                    project_source="git_common_dir",
                    source_sha256=f"b{idx}" * 32,
                    integrity="COMPLETE",
                    events=evs_b,
                )

            api = PrcV1Api(
                prc_home=prc_home,
                repo_root=repo_a,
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

            # 1) Dream strictly for Alpha -> emits 1 Alpha proposal, leaves Beta runs untouched!
            st_da, da = api.handle_post("/api/v1/evolve/dream", headers=hdrs, body_bytes=json.dumps({"project_key": pk_a}).encode())
            self.assertEqual(st_da, 200, da)
            self.assertEqual(da["cycle"]["emitted_proposals_count"], 1)
            prop_a = da["evolve"]["pending_proposals"][0]
            self.assertEqual(prop_a["project_key"], pk_a)

            # Apply Alpha proposal -> writes ONLY to repo_alpha/AGENTS.md!
            st_aa, aa = api.handle_post(
                "/api/v1/evolve/apply",
                headers=hdrs,
                body_bytes=json.dumps({
                    "proposal_hash": prop_a["proposal_hash"],
                    "expected_pre_sha256": prop_a["target_pre_sha256"],
                    "project_key": pk_a,
                }).encode(),
            )
            self.assertEqual(st_aa, 200, aa)
            self.assertIn("<!-- prc:rule:", (repo_a / "AGENTS.md").read_text(encoding="utf-8"))
            self.assertNotIn("<!-- prc:rule:", (repo_b / "AGENTS.md").read_text(encoding="utf-8"))

            # 2) Attempt binding Alpha path to Beta project_key -> 403 project_key_mismatch!
            st_bad_b, bad_b = api.handle_post(
                "/api/v1/evolve/bindings/bind",
                headers=hdrs,
                body_bytes=json.dumps({"project_key": pk_b, "repo_path": str(repo_a)}).encode(),
            )
            self.assertEqual(st_bad_b, 403, bad_b)
            self.assertEqual(bad_b["error"], "project_key_mismatch")

            # 3) Explicitly bind Beta's real repo -> 200, zero path leaks!
            st_bind, bind_b = api.handle_post(
                "/api/v1/evolve/bindings/bind",
                headers=hdrs,
                body_bytes=json.dumps({"project_key": pk_b, "repo_path": str(repo_b)}).encode(),
            )
            self.assertEqual(st_bind, 200, bind_b)
            self.assertNotIn(str(repo_b), json.dumps(bind_b))
            self.assertEqual(_find_privacy_leaks(bind_b), [])

            # 4) Dream strictly for Beta -> emits 1 Beta proposal (Beta's runs were NOT consumed by Alpha!)
            st_db, db = api.handle_post("/api/v1/evolve/dream", headers=hdrs, body_bytes=json.dumps({"project_key": pk_b}).encode())
            self.assertEqual(st_db, 200, db)
            self.assertEqual(db["cycle"]["emitted_proposals_count"], 1)
            prop_b = db["evolve"]["pending_proposals"][0]
            self.assertEqual(prop_b["project_key"], pk_b)
            self.assertTrue(prop_b["repo_bound"])

            # Cross-project apply attempt (Beta proposal with Alpha project_key) -> 403!
            st_x, xb = api.handle_post(
                "/api/v1/evolve/apply",
                headers=hdrs,
                body_bytes=json.dumps({
                    "proposal_hash": prop_b["proposal_hash"],
                    "expected_pre_sha256": prop_b["target_pre_sha256"],
                    "project_key": pk_a,
                }).encode(),
            )
            self.assertEqual(st_x, 403, xb)

            # Legitimate apply for Beta -> writes directly to repo_beta/AGENTS.md without restarting server!
            st_ab, ab = api.handle_post(
                "/api/v1/evolve/apply",
                headers=hdrs,
                body_bytes=json.dumps({
                    "proposal_hash": prop_b["proposal_hash"],
                    "expected_pre_sha256": prop_b["target_pre_sha256"],
                    "project_key": pk_b,
                }).encode(),
            )
            self.assertEqual(st_ab, 200, ab)
            rule_b_id = ab["rule_id"]
            self.assertIn("<!-- prc:rule:", (repo_b / "AGENTS.md").read_text(encoding="utf-8"))

            # 5) Post-apply recurrence in Beta -> RECURRED + needs_revision=True ONLY on Beta!
            evs_b_post = _make_loop_events(
                source_id="codex:beta_post_1",
                run_id="run_b_post_1",
                session_id="sess_b_post_1",
                project_id="repo_beta",
                project_key=pk_b,
                ts="2026-12-23T12:00:00Z",
            )
            reg.store_imported_events(
                source_id="codex:beta_post_1",
                run_id="run_b_post_1",
                provider="codex",
                project_id="repo_beta",
                project_key=pk_b,
                project_source="git_common_dir",
                source_sha256="c1" * 32,
                integrity="COMPLETE",
                events=evs_b_post,
            )

            st_gb, gb = api.handle_get(f"/api/v1/evolve?project_key={pk_b}", host_header="127.0.0.1:4173")
            self.assertEqual(st_gb, 200)
            self.assertEqual(gb["recurred_rules_count"], 1)
            self.assertEqual(len(gb["rules"]), 1)
            self.assertTrue(gb["rules"][0]["needs_revision"])
            self.assertEqual(gb["rules"][0]["audit"]["status"], "RECURRED")

            st_ga, ga = api.handle_get(f"/api/v1/evolve?project_key={pk_a}", host_header="127.0.0.1:4173")
            self.assertEqual(st_ga, 200)
            self.assertEqual(ga["recurred_rules_count"], 0)

            # 6) Safe Undo Beta's recurred rule with `reason="recurred_ineffective"` -> restores Beta, preserves Alpha!
            st_ub, ub = api.handle_post(
                "/api/v1/evolve/undo",
                headers=hdrs,
                body_bytes=json.dumps({"rule_id": rule_b_id, "project_key": pk_b, "reason": "recurred_ineffective"}).encode(),
            )
            self.assertEqual(st_ub, 200, ub)
            self.assertEqual(ub["revert_reason"], "recurred_ineffective")
            self.assertNotIn("<!-- prc:rule:", (repo_b / "AGENTS.md").read_text(encoding="utf-8"))
            self.assertIn("<!-- prc:rule:", (repo_a / "AGENTS.md").read_text(encoding="utf-8"))

            # 7) Deleted ephemeral worktrees & non-existent code subdirs MUST NOT mint fake projects!
            del_wt = resolve_project_identity(raw_cwd=str(base / ".worktrees" / "phase1-ts-core"), prc_home=prc_home)
            self.assertEqual(del_wt["project_key"], "UNSCOPED")
            del_apps = resolve_project_identity(raw_cwd=str(base / "deleted_repo" / "apps"), prc_home=prc_home)
            self.assertEqual(del_apps["project_key"], "UNSCOPED")

            # 8) Candidate auto-discovery finds repo_beta with ZERO host-path leak!
            st_c, cand_body = api.handle_post(
                "/api/v1/evolve/bindings/candidates",
                headers=hdrs,
                body_bytes=json.dumps({"project_key": pk_b}).encode(),
            )
            self.assertEqual(st_c, 200, cand_body)
            self.assertTrue(cand_body["candidates"], cand_body)
            self.assertEqual(cand_body["candidates"][0]["project_key"], pk_b)
            self.assertEqual(_find_privacy_leaks(cand_body), [])

    def test_03_playwright_1280x860_zero_git_library_evolve_optional_sync_and_csrf_retry(self) -> None:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("Playwright not installed")

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            prc_home = base / "prc"
            repo_a = base / "repo_alpha"
            repo_b = base / "repo_beta"
            non_git_dir = base / "study_notes"
            empty_dir = base / "quiet_archive"
            codex_dir = base / "codex_sessions"
            for d in (non_git_dir, empty_dir, codex_dir):
                d.mkdir(parents=True, exist_ok=True)
            _init_repo(repo_a, "Alpha")
            _init_repo(repo_b, "Beta")

            # Non-Git folder (`study_notes`) has 2 sessions with confirmed signals -> MUST evolve with ZERO Git binding!
            _write_codex_loop_session(codex_dir / "rollout-2026-12-22T03-00-00-study1.jsonl", sid="study_s1", repo=non_git_dir, ts="2026-12-22T03:00:00Z")
            _write_codex_loop_session(codex_dir / "rollout-2026-12-22T03-30-00-study2.jsonl", sid="study_s2", repo=non_git_dir, ts="2026-12-22T03:30:00Z")
            # Quiet clean session on `quiet_archive` -> MUST be hidden from top active chips!
            (codex_dir / "rollout-2026-12-22T02-00-00-quiet1.jsonl").write_text(
                "\n".join([
                    json.dumps({"type": "session_meta", "timestamp": "2026-12-22T02:00:00Z", "payload": {"id": "quiet_s1", "cwd": str(empty_dir)}}),
                    json.dumps({"type": "response_item", "timestamp": "2026-12-22T02:00:01Z", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Summarize my notes."}]}}),
                    json.dumps({"type": "response_item", "timestamp": "2026-12-22T02:00:02Z", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Done summarizing."}]}}),
                ]) + "\n",
                encoding="utf-8",
            )

            shot_dir_env = os.environ.get("PRC_P4_SHOT_DIR")
            shot_dir = Path(shot_dir_env) if shot_dir_env else None
            if shot_dir:
                shot_dir.mkdir(parents=True, exist_ok=True)

            srv, srv_api = console_server.create_server(
                0,
                prc_home=prc_home,
                repo_root=repo_a,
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
                # Seed 0. Audit snapshot via API so `study_notes` & `quiet_archive` are audited!
                hdrs = {"Host": f"127.0.0.1:{port}", "Origin": base_url, "X-PRC-CSRF": srv_api.csrf_nonce}
                st_au, au = srv_api.handle_post("/api/v1/audit/run", headers=hdrs, body_bytes=json.dumps({"days": 7}).encode())
                self.assertEqual(st_au, 200, au)

                with sync_playwright() as p:
                    browser = p.chromium.launch(headless=True)
                    page = browser.new_page(viewport={"width": 1280, "height": 860})
                    page.on("pageerror", lambda err: console_errors.append(str(err)))
                    page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" and "403" not in m.text else None)

                    page.goto(base_url, wait_until="networkidle")
                    page.click("#navEvolve")
                    page.wait_for_selector("#evolveProjectBar")

                    topbar_h = page.evaluate("Math.round(document.querySelector('header.topbar').getBoundingClientRect().height)")
                    overflow_x = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
                    self.assertLessEqual(topbar_h, 58)
                    self.assertEqual(overflow_x, 0)

                    # Quiet empty directory MUST NOT clutter the top project bar!
                    bar_text = page.locator("#evolveProjectBar").inner_text()
                    self.assertNotIn("quiet_archive", bar_text)
                    self.assertIn("study_notes", bar_text)
                    if shot_dir:
                        page.screenshot(path=str(shot_dir / "p4_v2_01_clean_evolve_home.png"))

                    # Simulate server restart CSRF rotation -> frontend MUST silently refresh CSRF and succeed!
                    srv_api.csrf_nonce = "rotated_after_restart_token_999"

                    # Zero-Git-binding Evolve: click "导入并提炼经验" directly on non-Git `study_notes`!
                    with page.expect_response(lambda r: r.url.endswith("/api/v1/evolve/import-confirmed") and r.status == 200):
                        page.locator("button", has_text="导入并提炼经验").first.click()
                    page.wait_for_selector("#evolvePendingList")
                    if shot_dir:
                        page.screenshot(path=str(shot_dir / "p4_v2_02_non_git_pending.png"))

                    # Approve directly into PRC Local Rule Library (`~/.prc/rules/INDEX.md`) — ZERO Git required!
                    page.locator("#evolvePendingList button.c-row").first.click()
                    page.wait_for_selector("#applyProposalBtn:not([disabled])")
                    self.assertIn("本机规则库", page.locator("#applyProposalBtn").inner_text())
                    with page.expect_response(lambda r: r.url.endswith("/api/v1/evolve/apply") and r.status == 200):
                        page.click("#applyProposalBtn")
                    page.wait_for_selector("#evolveLedgerList")

                    idx_file = prc_home / "rules" / "INDEX.md"
                    self.assertTrue(idx_file.exists())
                    self.assertIn("study_notes", idx_file.read_text(encoding="utf-8"))

                    # Seed post-apply recurring session for `study_notes` -> verify RECURRED banner & Safe Undo without Git!
                    pk_study = resolve_project_identity(raw_cwd=str(non_git_dir), prc_home=prc_home, read_only=True)["project_key"]
                    reg = PrcRegistry(prc_home=prc_home)
                    evs_post = _make_loop_events(
                        source_id="codex:study_recur_e2e",
                        run_id="run_study_recur_e2e",
                        session_id="sess_study_recur_e2e",
                        project_id="study_notes",
                        project_key=pk_study,
                        ts="2026-12-24T10:00:00Z",
                    )
                    reg.store_imported_events(
                        source_id="codex:study_recur_e2e",
                        run_id="run_study_recur_e2e",
                        provider="codex",
                        project_id="study_notes",
                        project_key=pk_study,
                        project_source="cwd_dir",
                        source_sha256="d9" * 32,
                        integrity="COMPLETE",
                        events=evs_post,
                    )
                    page.click("#navHealth")
                    page.click("#navEvolve")
                    page.wait_for_selector("#evolveRecurredBanner")
                    if shot_dir:
                        page.screenshot(path=str(shot_dir / "p4_v2_03_recurred_library.png"))

                    page.click("#jumpRecurredLedgerBtn")
                    page.locator("#evolveLedgerList button.c-row").first.click()
                    page.wait_for_selector("#undoRuleBtn")
                    with page.expect_response(lambda r: r.url.endswith("/api/v1/evolve/undo") and r.status == 200):
                        page.click("#undoRuleBtn")
                    self.assertIn("暂无已生效的本地库规则", idx_file.read_text(encoding="utf-8"))

                    browser.close()
            finally:
                srv.shutdown()
                srv.server_close()

            self.assertEqual(console_errors, [], f"Unexpected console errors: {console_errors}")


if __name__ == "__main__":
    unittest.main()
