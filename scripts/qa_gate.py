#!/usr/bin/env python3
"""Layer 2 Automated QA Gate: Isolated Real-Corpus Shadow Replay & Live API Invariant Checker.

Runs strictly inside a disposable temporary `PRC_HOME` directory:
- NEVER writes to or mutates the user's real `~/.prc/`.
- NEVER prints raw private transcripts or secrets (emits counts, provider coverage, and error codes only).
- Discovers real local sessions across all 6 mainstream providers present on the host
  (Codex, Claude Code, Antigravity/Orca, DeepSeek Harness/DSH, Gemini CLI, Pi),
  imports sampled sessions through the LIVE localhost HTTP API, verifies projections,
  Trace verbatim lookup, offline Dreaming, source deletion, and ZERO host path leakage.

Exit code 0 when `--enforce` invariants hold; non-zero immediately on ANY defect.
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from apps.console import server as console_server  # noqa: E402
from apps.console.discovery import ALL_DISCOVERY_PROVIDERS  # noqa: E402
from packages.audit import AuditBudget, AuditCacheStore, run_project_audit  # noqa: E402
from packages.importers.registry import PrcRegistry  # noqa: E402


def _req(url: str, *, method: str = "GET", headers: dict[str, str] | None = None, body: bytes | None = None) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=90) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read().decode("utf-8")
            return exc.code, (json.loads(raw) if raw.strip() else {})
        finally:
            exc.close()


def _has_host_path_leak(payload: Any, forbidden_prefixes: tuple[str, ...]) -> bool:
    blob = json.dumps(payload, ensure_ascii=False)
    for pref in forbidden_prefixes:
        if pref and pref in blob:
            return True
    return False


def run_shadow_corpus_gate(
    *,
    days: int = 14,
    max_per_provider: int = 8,
    enforce: bool = False,
) -> tuple[int, dict[str, Any]]:
    home_str = str(Path.home())
    with tempfile.TemporaryDirectory(prefix="prc_qa_shadow_") as td:
        base = Path(td)
        prc_home = base / "prc_home"
        repo_root = base / "dummy_repo"
        repo_root.mkdir()
        (repo_root / "AGENTS.md").write_text("# Shadow QA Repo\n", encoding="utf-8")
        forbidden_metadata = (str(base), home_str, "/" + "Users" + "/")
        forbidden_body = (str(base), str(prc_home), home_str, "/" + "Users" + "/")

        csrf = "shadow_qa_csrf_nonce"
        srv, _ = console_server.create_server(0, prc_home=prc_home, repo_root=repo_root, csrf_nonce=csrf)
        port = srv.server_address[1]
        base_url = f"http://127.0.0.1:{port}"
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()

        post_hdrs = {
            "Content-Type": "application/json",
            "Origin": base_url,
            "X-PRC-CSRF": csrf,
        }

        report: dict[str, Any] = {
            "days": days,
            "max_per_provider": max_per_provider,
            "provider_counts_discovered": {},
            "sampled_per_provider": {},
            "imported_ok": 0,
            "imported_failed": 0,
            "failure_details": [],
            "false_zero_stage_count": 0,
            "host_path_leak_count": 0,
            "unexpected_http_errors": 0,
            "dreaming_status": None,
            "cleanup_deleted": 0,
            "audit_projects_total": 0,
            "audit_sessions_analyzed": 0,
            "audit_cache_second_run_hits": 0,
            "audit_registry_isolated": False,
            "audit_host_path_leak": False,
            "false_corrupt_tail_count": 0,
            "pass": False,
        }

        try:
            st_b, boot = _req(f"{base_url}/api/v1/bootstrap")
            if st_b != 200:
                report["unexpected_http_errors"] += 1
            if _has_host_path_leak(boot, forbidden_metadata):
                report["host_path_leak_count"] += 1

            st_d, disc = _req(
                f"{base_url}/api/v1/discover",
                method="POST",
                headers=post_hdrs,
                body=json.dumps({"days": days}).encode("utf-8"),
            )
            if st_d != 200:
                report["unexpected_http_errors"] += 1
                return (1 if enforce else 0), report
            if _has_host_path_leak(disc, forbidden_metadata):
                report["host_path_leak_count"] += 1

            report["provider_counts_discovered"] = disc.get("provider_counts") or {}
            cands = disc.get("candidates") or []

            # Pick balanced sample across EVERY provider discovered on host
            by_prov: dict[str, list[dict[str, Any]]] = {p: [] for p in ALL_DISCOVERY_PROVIDERS}
            for c in cands:
                by_prov.setdefault(c.get("provider", "unknown"), []).append(c)

            selected: list[dict[str, Any]] = []
            for prov, items in by_prov.items():
                # Prioritize multi-agent bundles first, then newest
                ordered = sorted(items, key=lambda x: (x.get("child_count", 0) > 0, x.get("updated_at", "")), reverse=True)
                take = ordered[:max_per_provider]
                if take:
                    report["sampled_per_provider"][prov] = len(take)
                    selected.extend(take)

            imported_sids: list[str] = []
            for cand in selected:
                cid = cand["candidate_id"]
                prov = cand["provider"]
                st_i, imp = _req(
                    f"{base_url}/api/v1/discover/import",
                    method="POST",
                    headers=post_hdrs,
                    body=json.dumps({"candidate_ids": [cid]}).encode("utf-8"),
                )
                # If an actively-streaming host session appended lines during earlier imports, re-scan once like a real user
                if st_i == 409 and imp.get("error") == "source_drifted_since_discover":
                    st_rd, _ = _req(
                        f"{base_url}/api/v1/discover",
                        method="POST",
                        headers=post_hdrs,
                        body=json.dumps({"days": days}).encode("utf-8"),
                    )
                    if st_rd == 200:
                        st_i, imp = _req(
                            f"{base_url}/api/v1/discover/import",
                            method="POST",
                            headers=post_hdrs,
                            body=json.dumps({"candidate_ids": [cid]}).encode("utf-8"),
                        )
                if _has_host_path_leak(imp, forbidden_metadata):
                    report["host_path_leak_count"] += 1
                if st_i != 200 or not imp.get("imported"):
                    report["imported_failed"] += 1
                    report["unexpected_http_errors"] += 1
                    report["failure_details"].append({
                        "provider": prov,
                        "candidate_id": cid,
                        "status": st_i,
                        "error": imp.get("error"),
                        "message": imp.get("message"),
                    })
                    continue

                item = imp["imported"][0]
                sid = item["source"]["source_id"]
                ev_count = int(item.get("event_count") or 0)
                imported_sids.append(sid)
                report["imported_ok"] += 1

                # Verify Projection (Work / Agents / Trace)
                st_p, proj = _req(f"{base_url}/api/v1/runs/{urllib.parse.quote(sid, safe='')}/projection")
                if st_p != 200:
                    report["unexpected_http_errors"] += 1
                    report["failure_details"].append({"provider": prov, "source_id": sid, "stage": "projection", "status": st_p})
                    continue
                if _has_host_path_leak(proj, forbidden_body):
                    report["host_path_leak_count"] += 1

                stages = proj.get("work", {}).get("stages") or []
                records = proj.get("trace", {}).get("records") or []
                substantive_recs = [r for r in records if r.get("type") not in ("session_start", "unknown_event")]
                if len(substantive_recs) >= 2 and len(stages) == 0:
                    report["false_zero_stage_count"] += 1

                # Spot-check verbatim event endpoint on first record
                if records:
                    eid = records[0]["event_id"]
                    st_e, ev_detail = _req(
                        f"{base_url}/api/v1/runs/{urllib.parse.quote(sid, safe='')}/event/{urllib.parse.quote(eid, safe='')}"
                    )
                    if st_e != 200:
                        report["unexpected_http_errors"] += 1
                    if _has_host_path_leak(ev_detail, forbidden_body):
                        report["host_path_leak_count"] += 1

            # Verify offline Dreaming cycle across the entire real shadow corpus
            st_dr, dr = _req(f"{base_url}/api/v1/evolve/dream", method="POST", headers=post_hdrs, body=b"{}")
            if st_dr != 200:
                report["unexpected_http_errors"] += 1
            else:
                report["dreaming_status"] = dr.get("cycle", {}).get("cycle_status")
            if _has_host_path_leak(dr, forbidden_body):
                report["host_path_leak_count"] += 1

            # Spot-check clean deletion on first imported source
            if imported_sids:
                st_del, d_res = _req(
                    f"{base_url}/api/v1/sources/delete",
                    method="POST",
                    headers=post_hdrs,
                    body=json.dumps({"source_id": imported_sids[0]}).encode("utf-8"),
                )
                if st_del == 200 and d_res.get("ok"):
                    report["cleanup_deleted"] = 1
                else:
                    report["unexpected_http_errors"] += 1

            # Phase 2 Layer-2 Shadow Check: run cross-project audit twice (cold + cached) in isolated prc_home
            reg_before = len(PrcRegistry(prc_home=prc_home).list_sources(include_local_paths=False))
            audit1 = run_project_audit(days=days, prc_home=prc_home, budget=AuditBudget(max_bundles_per_run=60))
            audit2 = run_project_audit(days=days, prc_home=prc_home, budget=AuditBudget(max_bundles_per_run=60))
            reg_after = len(PrcRegistry(prc_home=prc_home).list_sources(include_local_paths=False))
            report["audit_projects_total"] = audit1["summary"]["projects_total"]
            report["audit_sessions_analyzed"] = audit1["summary"]["total_root_sessions_analyzed"]
            report["audit_cache_second_run_hits"] = sum(c["cache_hits"] for c in audit2["coverage_manifest"].values())
            report["audit_registry_isolated"] = (reg_before == reg_after)
            if _has_host_path_leak(audit1, forbidden_body):
                report["audit_host_path_leak"] = True
                report["host_path_leak_count"] += 1

        finally:
            srv.shutdown()
            srv.server_close()
            th.join(timeout=3)

        report["pass"] = (
            report["imported_failed"] == 0
            and report["false_zero_stage_count"] == 0
            and report["host_path_leak_count"] == 0
            and report["unexpected_http_errors"] == 0
            and report["audit_registry_isolated"]
            and not report["audit_host_path_leak"]
        )
        return (0 if (report["pass"] or not enforce) else 1), report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PRC Layer 2 Isolated Real-Corpus Shadow Replay QA Gate")
    parser.add_argument("--days", type=int, default=14)
    parser.add_argument("--max-per-provider", type=int, default=8)
    parser.add_argument("--enforce", action="store_true")
    args = parser.parse_args(argv)
    code, report = run_shadow_corpus_gate(days=args.days, max_per_provider=args.max_per_provider, enforce=args.enforce)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
