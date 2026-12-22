#!/usr/bin/env python3
"""PRC v2 Cross-Project Agent Execution Health Checkup CLI (Phase 2).

Usage:
  python3 apps/console/weekly_audit.py run --days 7 [--projects ...] [--dry-run] [--json]
  python3 apps/console/weekly_audit.py status [--json]
  python3 apps/console/weekly_audit.py confirm --project-key ... --session-key ... --bundle-sha ... --event-id ... --field ... --quote-sha ... --verdict ...
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from packages.audit import (  # noqa: E402
    AuditBudget,
    AuditCacheStore,
    VALID_CONFIRMATION_VERDICTS,
    run_project_audit,
)

_STATUS_ZH = {
    "NEED_ATTENTION": "需处理",
    "WATCH": "值得关注",
    "NO_ISSUE_OBSERVED": "近期未发现明确问题",
    "UNKNOWN": "尚无法判断",
}
_COV_ZH = {
    "SUFFICIENT": "覆盖充分",
    "PARTIAL": "部分覆盖",
    "INSUFFICIENT": "覆盖不足",
    "NONE": "无可用证据",
}


def _print_human_report(snap: dict[str, Any]) -> None:
    s = snap["summary"]
    print(f"=== PRC 项目 Agent 执行体检 ({snap['days']} 天 · {snap['audit_id']}) ===")
    print(f"时间窗: {snap['window_start_utc']} ~ {snap['window_end_utc']}")
    print(
        f"汇总: {s['projects_total']} 个项目 "
        f"(需处理 {s['need_attention_count']} · 值得关注 {s['watch_count']} · "
        f"未发现明确问题 {s['no_issue_observed_count']} · 无法判断 {s['unknown_count']}) · "
        f"已分析 {s['total_root_sessions_analyzed']} 个根会话 · 未归属 {s['unscoped_sessions_count']}"
    )
    if snap.get("scan_meta", {}).get("truncated"):
        print(f"⚠ 覆盖受限: {snap['scan_meta'].get('budget_hit_reason') or 'PARTIAL_COVERAGE'}")
    print("\n--- Provider 覆盖清单 ---")
    for prov, cov in snap.get("coverage_manifest", {}).items():
        if cov.get("dir_present") or cov.get("discovered_files"):
            print(
                f"  - {prov:12s}: 发现={cov['discovered_files']} 窗内={cov['in_window_bundles']} "
                f"分析={cov['analyzed_ok']} 缓存命中={cov['cache_hits']} "
                f"跳过={cov['skipped_over_budget']} 失败={cov['parse_failed']} "
                f"缺时间={cov['missing_timestamp_bundles']} 残缺血缘={cov['incomplete_lineage_bundles']}"
            )
    print("\n--- 项目分诊榜 ---")
    for card in snap.get("projects") or []:
        st_zh = _STATUS_ZH.get(card["issue_status"], card["issue_status"])
        cov_zh = _COV_ZH.get(card["evidence_coverage"], card["evidence_coverage"])
        cats = ", ".join(f"{c['label_zh']}({c['distinct_root_sessions']}会话)" for c in (card.get("categories") or [])[:3]) or "无命中异常"
        print(
            f"  [{st_zh} | {cov_zh}] {card['project_label']} ({card['project_key']}) "
            f"· 会话 {card['root_sessions_complete']}/{card['root_sessions_analyzed']} 完整 "
            f"· 确认={card['confirmed_signal_count']} 疑似={card['suspected_signal_count']} · {cats}"
        )


def _cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PRC v2 Cross-Project Agent Execution Health Checkup CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="Run an explicit on-demand cross-project Agent execution health checkup")
    p_run.add_argument("--days", type=int, default=7)
    p_run.add_argument("--trigger", choices=("manual", "auto_weekly"), default="manual")
    p_run.add_argument("--projects", type=str, default=None, help="Comma-separated project keys or labels")
    p_run.add_argument("--max-bundles", type=int, default=500)
    p_run.add_argument("--prc-home", type=Path, default=None)
    p_run.add_argument("--codex-dir", type=Path, default=None)
    p_run.add_argument("--claude-dir", type=Path, default=None)
    p_run.add_argument("--antigravity-dir", type=Path, default=None)
    p_run.add_argument("--dsh-dir", type=Path, default=None)
    p_run.add_argument("--gemini-dir", type=Path, default=None)
    p_run.add_argument("--pi-dir", type=Path, default=None)
    p_run.add_argument("--dry-run", action="store_true")
    p_run.add_argument("--json", action="store_true", dest="as_json")

    p_st = sub.add_parser("status", help="Show latest saved audit snapshots & history (zero scan)")
    p_st.add_argument("--prc-home", type=Path, default=None)
    p_st.add_argument("--json", action="store_true", dest="as_json")

    p_cf = sub.add_parser("confirm", help="Confirm or dismiss a suspected issue signal (two-tier evidence)")
    p_cf.add_argument("--prc-home", type=Path, default=None)
    p_cf.add_argument("--project-key", required=True)
    p_cf.add_argument("--session-key", required=True)
    p_cf.add_argument("--bundle-sha", required=True)
    p_cf.add_argument("--event-id", required=True)
    p_cf.add_argument("--field", required=True)
    p_cf.add_argument("--quote-sha", required=True)
    p_cf.add_argument("--verdict", required=True, choices=sorted(VALID_CONFIRMATION_VERDICTS))
    p_cf.add_argument("--note", default=None)

    args = parser.parse_args(argv)

    if args.cmd == "status":
        store = AuditCacheStore(prc_home=args.prc_home)
        idx = store.load_index()
        if args.as_json:
            print(json.dumps(idx, ensure_ascii=False, indent=2))
        else:
            print(f"Latest audit: {idx.get('latest_audit_id') or 'NONE'} (manual={idx.get('latest_manual_audit_id')}, auto_weekly={idx.get('latest_auto_weekly_audit_id')})")
            for h in (idx.get("history") or [])[:10]:
                print(f"  - {h['audit_id']} [{h['trigger_mode']}, {h['days']}d] {h['generated_at']} projects={h['projects_count']} truncated={h['truncated']}")
        return 0

    if args.cmd == "confirm":
        store = AuditCacheStore(prc_home=args.prc_home)
        rec = store.record_confirmation(
            project_key=args.project_key,
            logical_root_session_key=args.session_key,
            bundle_sha256=args.bundle_sha,
            event_id=args.event_id,
            field=args.field,
            quote_sha256=args.quote_sha,
            verdict=args.verdict,
            note=args.note,
        )
        print(json.dumps(rec, ensure_ascii=False, indent=2))
        return 0

    pdirs: dict[str, Path | None] = {
        "codex": args.codex_dir,
        "claude_code": args.claude_dir,
        "antigravity": args.antigravity_dir,
        "dsh": args.dsh_dir,
        "gemini_cli": args.gemini_dir,
        "pi": args.pi_dir,
    }
    proj_list = [x.strip() for x in args.projects.split(",") if x.strip()] if args.projects else None
    snap = run_project_audit(
        days=args.days,
        trigger_mode=args.trigger,
        provider_dirs=pdirs,
        budget=AuditBudget(max_bundles_per_run=max(1, int(args.max_bundles))),
        prc_home=args.prc_home,
        project_filter=proj_list,
        dry_run=args.dry_run,
    )
    if args.as_json:
        print(json.dumps(snap, ensure_ascii=False, indent=2))
    else:
        _print_human_report(snap)
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli_main())
