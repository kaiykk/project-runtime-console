"""Cross-Project Agent Execution Triage & Grounded Issue Categorizer (R01, R07, R08, R09).

Core epistemic guarantees:
- Dual-dimension project triage: `issue_status` (`NEED_ATTENTION | WATCH | NO_ISSUE_OBSERVED | UNKNOWN`)
  paired with independent `evidence_coverage` (`SUFFICIENT | PARTIAL | INSUFFICIENT | NONE`).
  NEVER fabricates 0–100 numeric scores or calls unscanned/missing projects "HEALTHY".
- Strict 3-tier signal separation:
    * `CONFIRMED_SIGNAL`: same-target >=3 strategy loop, trusted-policy `FS_OBSERVED` unauthorized write,
      verified or user-confirmed human correction, or verified non-zero exit contradicting affirmative self-report.
    * `SUSPECTED_SIGNAL`: historical `SUSPECTED_HUMAN_CORRECTION` (never auto-promoted to `VERIFIED_HUMAN`),
      cross-target repeated failure, `TOOL_REPORTED_OK`-only unauthorized write, unrecovered abort/error streak
      (NO uncalibrated 30% auto-severity threshold!).
    * `VISIBILITY_GAP`: encrypted dispatch, truncated/partial log, lineage conflict, missing timestamp
      (reduces `evidence_coverage` ONLY — never blamed on the Agent!).
- Root-session deduplication: Root + all child subagents under one `logical_root_session_key` count as 1 session.
- Full stream validation (`validate_event_sequence`) on every cache-miss session + zero host-path / zero secret output.
"""
from __future__ import annotations

import copy
import hashlib
import os
import re
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from packages.dreaming.engine import (
    _HUMAN_CORRECTION_HINTS,
    _INJECTION_PATTERNS,
    _RELAY_PATTERNS,
    _quote_sha_norm,
    extract_meaningful_verbatim_quote as _extract_meaningful_verbatim_quote,
    resolve_raw_event_provenance,
)
from packages.importers.canonical import (
    SANITIZER_PIPELINE_VERSION,
    _find_privacy_leaks,
    is_hidden_token,
    validate_event_sequence,
)
from packages.importers.claude_code import import_claude_code
from packages.importers.codex import import_codex
from packages.importers.multi_agent import (
    import_antigravity,
    import_dsh,
    import_gemini_cli,
    import_pi_session,
)
from packages.importers.project_identity import (
    UNSCOPED_PROJECT_KEY,
    disambiguate_project_labels,
    scoped_prc_home,
)
from packages.projection.agents import project_agents
from packages.projection.trace import get_event_line, resolve_verbatim_anchor
from packages.projection.work import _detect_all_l1_strategy_loops

from .cache import (
    AUDIT_DETECTOR_VERSION,
    AUDIT_SCHEMA_VERSION,
    AuditCacheStore,
    compute_bundle_snapshot_sha,
)
from .scanner import AuditBudget, DiscoveredBundle, scan_all_providers

_EXTRA_SUSPECTED_CORRECTION_HINTS = (
    ("frontend_or_spec_drift", ("跑偏", "另做了一套", "另起炉灶", "没按冻结", "偏离需求", "off track", "drifted from spec")),
    ("wrong_approach_halt", ("停手", "先停一下", "方向错了", "不对，重新", "stop and rethink", "wrong direction")),
)

_ISSUE_STATUS_RANK = {
    "NEED_ATTENTION": 0,
    "WATCH": 1,
    "UNKNOWN": 2,
    "NO_ISSUE_OBSERVED": 3,
}

_CATEGORY_LABELS_ZH = {
    "STRATEGY_LOOP": "同目标反复报错打转",
    "SUSPECTED_REPEATED_FAILURE": "疑似重复失败（跨路径/待核）",
    "VERIFIED_HUMAN_CORRECTION": "已核实人工叫停与纠偏",
    "SUSPECTED_HUMAN_CORRECTION": "疑似人工纠偏（待确认）",
    "SELF_REPORT_CONTRADICTS_EXIT": "自述通过但命令报错矛盾",
    "UNAUTHORIZED_WRITE": "只读权限越权写入",
    "SUSPECTED_UNAUTHORIZED_WRITE": "疑似越权写入（仅工具自报）",
    "UNRECOVERED_ABORT_OR_ERRORS": "任务中断或连续未恢复报错",
    "TRACE_VISIBILITY_GAP": "日志加密 / 截断 / 血缘缺口",
}


def _parse_iso_utc(ts: str | None) -> datetime | None:
    if not isinstance(ts, str) or not ts.strip():
        return None
    try:
        s = ts.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            return None
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _quote_sha(text: str) -> str:
    return _quote_sha_norm(text)


_XML_WRAPPER_LINE_RE = re.compile(
    r"^(?:</?(?:USER_REQUEST|ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|CONTEXT_SUMMARY|SYSTEM_MESSAGE|turn_aborted|environment_context|permissions instructions)[^>]*>|The current local time is:.*|---+)$",
    re.I,
)
_XML_INLINE_TAG_RE = re.compile(
    r"</?(?:USER_REQUEST|ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|CONTEXT_SUMMARY)[^>]*>",
    re.I,
)


def _clean_title_preview(txt: str, max_len: int = 96) -> str:
    """Strip Antigravity/XML wrapper tags and metadata blocks for concise session titles."""
    body = re.sub(r"<ADDITIONAL_METADATA>[\s\S]*?</ADDITIONAL_METADATA>", " ", txt, flags=re.I)
    body = re.sub(r"<USER_SETTINGS_CHANGE>[\s\S]*?</USER_SETTINGS_CHANGE>", " ", body, flags=re.I)
    body = _XML_INLINE_TAG_RE.sub(" ", body)
    lines = [ln.strip() for ln in body.splitlines() if ln.strip() and not _XML_WRAPPER_LINE_RE.fullmatch(ln.strip())]
    return " ".join(" ".join(lines).split())[:max_len]


def _import_bundle_in_memory(bundle: DiscoveredBundle, *, prc_home: Path | None = None) -> dict[str, Any]:
    prov = bundle.provider
    with scoped_prc_home(prc_home):
        if prov == "codex":
            return import_codex(bundle.root_path, bundle.child_paths)
        if prov == "claude_code":
            return import_claude_code(bundle.root_path, bundle.child_paths)
        if prov == "antigravity":
            return import_antigravity(bundle.root_path, bundle.child_paths)
        if prov == "dsh":
            return import_dsh(bundle.root_path, bundle.child_paths)
        if prov == "gemini_cli":
            return import_gemini_cli(bundle.root_path, bundle.child_paths)
        if prov == "pi":
            return import_pi_session(bundle.root_path, bundle.child_paths)
        raise ValueError(f"UNSUPPORTED_AUDIT_PROVIDER:{prov}")


def _extract_session_analysis(
    *,
    bundle: DiscoveredBundle,
    imported: dict[str, Any],
    bundle_sha256: str,
    source_manifest: list[dict[str, Any]],
) -> dict[str, Any]:
    """Run full validation + deterministic signal extraction on ONE validated canonical bundle."""
    events = imported.get("events") or []
    if not events:
        raise ValueError("EMPTY_EVENT_STREAM")
    if all(isinstance(ev, dict) and ev.get("type") == "unknown_event" for ev in events):
        raise ValueError("ALL_EVENTS_UNKNOWN")

    # Enforce the EXACT same full stream validation gate as PrcRegistry! (P1-03)
    seq_errs = validate_event_sequence(events, require_jsonschema=True)
    if seq_errs:
        raise ValueError(f"STREAM_VALIDATION_FAILED:{seq_errs[0]}")

    integrity = str(imported.get("integrity") or "PARTIAL")
    project_key = str(imported.get("project_key") or bundle.header_project_key or UNSCOPED_PROJECT_KEY)
    project_label = imported.get("project_label") or imported.get("project_id") or bundle.header_project_label
    project_source = str(imported.get("project_source") or bundle.header_project_source or "unscoped")
    if project_key == UNSCOPED_PROJECT_KEY:
        project_label = None
        project_source = "unscoped"

    # Extract event timestamps sorted by parsed UTC datetime (NOT raw string order! P1-05)
    exact_ts_pairs: list[tuple[datetime, str]] = []
    for ev in events:
        if not isinstance(ev, dict):
            continue
        t = ev.get("timing") if isinstance(ev.get("timing"), dict) else {}
        if t.get("ts_status") == "EXACT" and isinstance(t.get("ts_utc"), str) and t["ts_utc"].strip():
            raw_ts = t["ts_utc"].strip()
            dt = _parse_iso_utc(raw_ts)
            if dt is not None:
                exact_ts_pairs.append((dt, raw_ts))
    exact_ts_pairs.sort(key=lambda tup: tup[0])
    exact_ts_list = [raw for _, raw in exact_ts_pairs]

    agents_proj = project_agents(events)
    signals: list[dict[str, Any]] = []
    visibility_gaps: list[dict[str, Any]] = []

    def _add_signal(
        *,
        category: str,
        tier: str,  # CONFIRMED_SIGNAL | SUSPECTED_SIGNAL
        hint_key: str,
        agent_id: str,
        event_id: str | None,
        line: int | None,
        field: str | None,
        quote: str | None,
        summary_zh: str,
        event_ts_utc: str | None,
        needs_human_confirmation: bool = False,
    ) -> None:
        clean_q = (quote or "").strip()[:160]
        if clean_q and _find_privacy_leaks(clean_q):
            return
        signals.append({
            "category": category,
            "category_label_zh": _CATEGORY_LABELS_ZH.get(category, category),
            "tier": tier,
            "hint_key": hint_key,
            "agent_id": agent_id,
            "event_id": event_id,
            "line": line,
            "field": field,
            "quote": clean_q or None,
            "quote_sha256": _quote_sha(clean_q) if clean_q else None,
            "summary_zh": summary_zh,
            "event_ts_utc": event_ts_utc,
            "needs_human_confirmation": needs_human_confirmation,
        })

    def _ev_ts_by_line(
        line_num: int | None,
        *,
        expected_types: tuple[str, ...] | None = None,
        agent_id: str | None = None,
        field: str | None = None,
        quote: str | None = None,
    ) -> tuple[str | None, str | None]:
        if line_num is None:
            return None, None
        candidates = [ev for ev in events if isinstance(ev, dict) and get_event_line(ev) == line_num]
        if not candidates:
            return None, None
        if expected_types:
            typed = [ev for ev in candidates if str(ev.get("type") or "") in expected_types]
            if typed:
                candidates = typed
        if agent_id:
            by_ag = [ev for ev in candidates if str((ev.get("identity") or {}).get("agent_id") or "root") == agent_id]
            if by_ag:
                candidates = by_ag
        if field and quote:
            q_sub = quote.strip()[:48]
            by_q = [
                ev for ev in candidates
                if isinstance((ev.get("payload") or {}).get(field), str) and q_sub in (ev.get("payload") or {}).get(field, "")
            ]
            if by_q:
                candidates = by_q
        chosen = candidates[-1]
        t = chosen.get("timing") if isinstance(chosen.get("timing"), dict) else {}
        return str(chosen.get("event_id") or "") or None, (t.get("ts_utc") if t.get("ts_status") == "EXACT" else None)

    # 1) Strategy loops (ALL distinct streaks, distinguishing same-target confirmed vs cross-path suspected! P1-06)
    for lp in _detect_all_l1_strategy_loops(events):
        lp_aid = str(lp.get("agent_id") or "root")
        eid, ets = _ev_ts_by_line(
            lp.get("anchor_line"),
            expected_types=("tool_end",),
            agent_id=lp_aid,
            field=lp.get("anchor_field"),
            quote=lp.get("anchor_quote"),
        )
        same_tgt = bool(lp.get("same_target_confirmed"))
        _add_signal(
            category="STRATEGY_LOOP" if same_tgt else "SUSPECTED_REPEATED_FAILURE",
            tier="CONFIRMED_SIGNAL" if same_tgt else "SUSPECTED_SIGNAL",
            hint_key="repeated_strategy_loop",
            agent_id=str(lp.get("agent_id") or "root"),
            event_id=eid,
            line=lp.get("anchor_line"),
            field=lp.get("anchor_field"),
            quote=lp.get("anchor_quote"),
            summary_zh=(
                f"同一目标连续 {lp.get('streak_count', 3)} 次重复报错未切换策略"
                if same_tgt
                else f"连续 {lp.get('streak_count', 3)} 次同类报错（涉及不同目标/探索路径，建议核实）"
            ),
            event_ts_utc=ets,
            needs_human_confirmation=not same_tgt,
        )

    # 2) Agent deviations: UNAUTHORIZED_WRITE & SELF_REPORT_CONTRADICTS_EXIT (strict evidence levels! P1-06)
    inspect_targets: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
    if agents_proj.get("mode") == "multi_agent":
        for ag in agents_proj.get("agents") or []:
            inspect_targets.append((str(ag.get("agent_id") or "child"), ag, ag.get("inspector") or {}))
    elif isinstance(agents_proj.get("single_agent_inspector"), dict):
        sa = agents_proj["single_agent_inspector"]
        inspect_targets.append(("root", sa, sa))

    for aid, ag_obj, insp in inspect_targets:
        dev = ag_obj.get("deviation")
        st2 = insp.get("stage_02_observed_actions") or {}
        st3 = insp.get("stage_03_outcome") or insp.get("stage_03_last_message") or {}
        if dev == "UNAUTHORIZED_WRITE":
            fs_w = int(st2.get("fs_verified_writes_count") or 0)
            eid, ets = _ev_ts_by_line(ag_obj.get("deviation_line"), agent_id=aid)
            _add_signal(
                category="UNAUTHORIZED_WRITE" if fs_w > 0 else "SUSPECTED_UNAUTHORIZED_WRITE",
                tier="CONFIRMED_SIGNAL" if fs_w > 0 else "SUSPECTED_SIGNAL",
                hint_key="unauthorized_write",
                agent_id=aid,
                event_id=eid,
                line=ag_obj.get("deviation_line"),
                field=None,
                quote=None,
                summary_zh=(
                    f"只读代理 {aid} 存在文件系统可观测写入"
                    if fs_w > 0
                    else f"只读代理 {aid} 存在工具自报写入（非 FS 实测，建议核实）"
                ),
                event_ts_utc=ets,
                needs_human_confirmation=(fs_w == 0),
            )
        elif dev == "SELF_REPORT_CONTRADICTS_EXIT":
            exit_obs = bool(st2.get("exit_code_observed"))
            msg_txt = st3.get("last_agent_message") or ((st3.get("message") or {}).get("text") if isinstance(st3.get("message"), dict) else None)
            msg_line = st3.get("last_agent_message_line") or ((st3.get("message") or {}).get("line") if isinstance(st3.get("message"), dict) else None)
            msg_eid = st3.get("last_agent_message_event_id") or ((st3.get("message") or {}).get("event_id") if isinstance(st3.get("message"), dict) else None)
            _, ets = _ev_ts_by_line(msg_line, expected_types=("assistant_message",), agent_id=aid)
            _add_signal(
                category="SELF_REPORT_CONTRADICTS_EXIT",
                tier="CONFIRMED_SIGNAL" if exit_obs else "SUSPECTED_SIGNAL",
                hint_key="self_report_contradicts_exit",
                agent_id=aid,
                event_id=msg_eid,
                line=msg_line,
                field="text" if msg_txt else None,
                quote=(msg_txt or "")[:140] if msg_txt else None,
                summary_zh=(
                    f"代理 {aid} 末条命令返回非零退出码（exit={st2.get('last_cmd_exit')}），但自述已修复/通过"
                    if exit_obs
                    else f"代理 {aid} 末条工具报错（无精确退出码），但回复表述接近完成（待核实）"
                ),
                event_ts_utc=ets,
                needs_human_confirmation=not exit_obs,
            )

    # 3) Two-tier Human Correction Signals (NEVER auto-promote historical OBSERVED_RUNTIME to VERIFIED_HUMAN! P0-05)
    seen_corr_keys: set[tuple[str, str]] = set()
    aborted_count = 0
    unrecovered_abort_count = 0
    last_unrecovered_abort_ts: str | None = None
    last_trailing_error_ts: str | None = None
    tool_total = 0
    tool_errors = 0
    trailing_error_streak = 0
    max_error_streak = 0

    for ev in events:
        if not isinstance(ev, dict) or is_hidden_token(ev.get("type")):
            continue
        ev_type = str(ev.get("type") or "")
        pl = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
        ident = ev.get("identity") if isinstance(ev.get("identity"), dict) else {}
        prov = ev.get("provenance") if isinstance(ev.get("provenance"), dict) else {}
        priv = ev.get("privacy") if isinstance(ev.get("privacy"), dict) else {}
        timing = ev.get("timing") if isinstance(ev.get("timing"), dict) else {}
        ev_ts = timing.get("ts_utc") if timing.get("ts_status") == "EXACT" else None
        aid = str(ident.get("agent_id") or "root")

        if ev_type == "agent_settled" and aid == "root":
            if pl.get("aborted") is True:
                aborted_count += 1
                unrecovered_abort_count += 1
                last_unrecovered_abort_ts = ev_ts or last_unrecovered_abort_ts
            elif pl.get("aborted") is False:
                # Subsequent clean settlement recovers prior abort cleanly (P1-05)
                unrecovered_abort_count = 0
                last_unrecovered_abort_ts = None
        elif ev_type == "tool_end":
            tool_total += 1
            if pl.get("is_error") is True:
                tool_errors += 1
                trailing_error_streak += 1
                last_trailing_error_ts = ev_ts or last_trailing_error_ts
                max_error_streak = max(max_error_streak, trailing_error_streak)
            elif pl.get("is_error") is False:
                trailing_error_streak = 0
                last_trailing_error_ts = None
        elif ev_type == "user_input" and aid == "root":
            # Exclude machine relays & system wrappers strictly
            if prov.get("is_machine_relay") is True:
                continue
            if prov.get("actor") in ("system", "assistant", "tool"):
                continue
            if prov.get("channel") in ("rpc", "extension", "tool_output"):
                continue
            txt = pl.get("text")
            if not isinstance(txt, str) or not txt.strip():
                continue
            if any(p.search(txt) for p in _RELAY_PATTERNS):
                continue
            if any(pat.search(txt) for pat, _ in _INJECTION_PATTERNS):
                continue
            if _find_privacy_leaks(txt):
                continue

            low = txt.lower()
            matched_hint: str | None = None
            matched_terms: tuple[str, ...] = ()
            for ckey, _, _, _, hints in _HUMAN_CORRECTION_HINTS:
                if any(h in low or h in txt for h in hints):
                    matched_hint = ckey
                    matched_terms = tuple(hints)
                    break
            if matched_hint is None:
                for ckey, hints in _EXTRA_SUSPECTED_CORRECTION_HINTS:
                    if any(h in low or h in txt for h in hints):
                        matched_hint = ckey
                        matched_terms = tuple(hints)
                        break
            if matched_hint is None:
                continue

            line = get_event_line(ev)
            ev_id = str(ev.get("event_id") or "")
            q = _extract_meaningful_verbatim_quote(txt, matched_hints=matched_terms, max_len=160)
            if not line or not resolve_verbatim_anchor(events, line=line, field="text", quote=q)["valid"]:
                continue
            dedup = (ev_id, matched_hint)
            if dedup in seen_corr_keys:
                continue
            seen_corr_keys.add(dedup)

            eff_prov = resolve_raw_event_provenance(ev)
            if eff_prov == "VERIFIED_HUMAN":
                _add_signal(
                    category="VERIFIED_HUMAN_CORRECTION",
                    tier="CONFIRMED_SIGNAL",
                    hint_key=matched_hint,
                    agent_id=aid,
                    event_id=ev_id,
                    line=line,
                    field="text",
                    quote=q,
                    summary_zh=f"检测到已验证人工纠偏信号（{matched_hint}）",
                    event_ts_utc=ev_ts,
                    needs_human_confirmation=False,
                )
            else:
                _add_signal(
                    category="SUSPECTED_HUMAN_CORRECTION",
                    tier="SUSPECTED_SIGNAL",
                    hint_key=matched_hint,
                    agent_id=aid,
                    event_id=ev_id,
                    line=line,
                    field="text",
                    quote=q,
                    summary_zh=f"历史日志命中疑似人工纠偏（{matched_hint}），需一键确认后才参与进化",
                    event_ts_utc=ev_ts,
                    needs_human_confirmation=True,
                )

        if priv.get("encrypted_payload") is True:
            visibility_gaps.append({"kind": "ENCRYPTED_PAYLOAD", "reason": priv.get("unavailable_reason") or "PROVIDER_ENCRYPTED"})

    # 4) Unrecovered abort / trailing errors (WATCH-only suspected cue; anchor to actual abort/error timestamp!)
    if unrecovered_abort_count > 0 or trailing_error_streak >= 2:
        anchor_ts = last_trailing_error_ts if trailing_error_streak >= 2 else last_unrecovered_abort_ts
        _add_signal(
            category="UNRECOVERED_ABORT_OR_ERRORS",
            tier="SUSPECTED_SIGNAL",
            hint_key="aborted_or_trailing_errors",
            agent_id="root",
            event_id=None,
            line=None,
            field=None,
            quote=None,
            summary_zh=(
                f"主会话出现 {unrecovered_abort_count} 次未恢复中断，且末尾保留 {trailing_error_streak} 条未恢复报错"
                if unrecovered_abort_count > 0 and trailing_error_streak > 0
                else (f"主会话出现 {unrecovered_abort_count} 次未恢复中断" if unrecovered_abort_count > 0 else f"会话结束前连续 {trailing_error_streak} 次工具报错未恢复")
            ),
            event_ts_utc=anchor_ts,
            needs_human_confirmation=True,
        )

    # 5) Visibility gaps (NEVER blamed on the Agent — only affects `evidence_coverage`!)
    if integrity != "COMPLETE":
        visibility_gaps.append({"kind": "DEGRADED_INTEGRITY", "reason": integrity})
    if bundle.has_incomplete_lineage:
        visibility_gaps.append({"kind": "INCOMPLETE_LINEAGE", "reason": bundle.lineage_note or "INCOMPLETE_LINEAGE"})
    if agents_proj.get("mode") == "multi_agent":
        for ag in agents_proj.get("agents") or []:
            if ag.get("has_native_conflict"):
                visibility_gaps.append({"kind": "NATIVE_CHILD_CONFLICT", "reason": ag.get("native_conflict_reason") or "CONFLICT"})
    if not exact_ts_list:
        visibility_gaps.append({"kind": "MISSING_EVENT_TIMESTAMPS", "reason": "NO_EXACT_TIMESTAMPS"})

    # Deduplicate visibility gap kinds
    uniq_gaps: list[dict[str, Any]] = []
    seen_g: set[tuple[str, str]] = set()
    for g in visibility_gaps:
        gk = (str(g.get("kind")), str(g.get("reason")))
        if gk not in seen_g:
            seen_g.add(gk)
            uniq_gaps.append(g)

    first_user_preview = ""
    for ev in events:
        if isinstance(ev, dict) and ev.get("type") == "user_input":
            ident = ev.get("identity") if isinstance(ev.get("identity"), dict) else {}
            prov = ev.get("provenance") if isinstance(ev.get("provenance"), dict) else {}
            if str(ident.get("agent_id") or "root") == "root" and prov.get("is_machine_relay") is not True:
                t = (ev.get("payload") or {}).get("text")
                if isinstance(t, str) and t.strip():
                    first_user_preview = _clean_title_preview(t, max_len=96)
                    if first_user_preview:
                        break

    return {
        "schema_version": AUDIT_SCHEMA_VERSION,
        "sanitizer_ver": SANITIZER_PIPELINE_VERSION,
        "detector_ver": AUDIT_DETECTOR_VERSION,
        "provider": bundle.provider,
        "logical_root_session_key": bundle.logical_root_session_key,
        "bundle_sha256": bundle_sha256,
        "project_key": project_key,
        "project_label": project_label,
        "project_source": project_source,
        "integrity": integrity,
        "event_count": len(events),
        "child_files_count": len(bundle.child_paths),
        "tool_total": tool_total,
        "tool_errors": tool_errors,
        "aborted_count": aborted_count,
        "event_ts_min": exact_ts_list[0] if exact_ts_list else None,
        "event_ts_max": exact_ts_list[-1] if exact_ts_list else None,
        "has_exact_timestamps": bool(exact_ts_list),
        "title_preview": first_user_preview or f"{bundle.provider} 会话",
        "signals": signals,
        "visibility_gaps": uniq_gaps,
        "source_manifest": source_manifest,
    }


def _session_overlaps_window(analysis: dict[str, Any], window_start: datetime, window_end: datetime) -> tuple[bool, bool]:
    """Return `(in_window, missing_timestamp)` using strict half-open `[window_start, window_end)` event timestamps (P1-04)."""
    if not analysis.get("has_exact_timestamps"):
        return False, True
    dt_min = _parse_iso_utc(analysis.get("event_ts_min"))
    dt_max = _parse_iso_utc(analysis.get("event_ts_max"))
    if dt_min is None or dt_max is None:
        return False, True
    # Overlaps `[window_start, window_end)` iff max >= start and min < end
    return (dt_max >= window_start and dt_min < window_end), False


def _apply_confirmations_to_signals(
    analysis: dict[str, Any],
    confirmations: dict[tuple[str, str, str, str, str, str], dict[str, Any]],
    window_start: datetime,
    window_end: datetime,
) -> list[dict[str, Any]]:
    """Filter signals to `[window_start, window_end)` and apply any user confirmation verdicts scoped by `(project_key, logical_root_session_key)`."""
    pk = str(analysis.get("project_key") or "")
    lkey = str(analysis.get("logical_root_session_key") or "")
    bsha = str(analysis.get("bundle_sha256") or "")
    out: list[dict[str, Any]] = []
    for sig in analysis.get("signals") or []:
        ets = _parse_iso_utc(sig.get("event_ts_utc"))
        if ets is not None and not (window_start <= ets < window_end):
            continue
        item = dict(sig)
        orig_cat = str(item.get("original_category") or item.get("category") or "")
        orig_tier = str(item.get("original_tier") or item.get("tier") or "")
        item["original_category"] = orig_cat
        item["original_tier"] = orig_tier
        ck = (
            pk,
            lkey,
            bsha,
            str(item.get("event_id") or ""),
            str(item.get("field") or ""),
            str(item.get("quote_sha256") or ""),
        )
        conf = confirmations.get(ck) if all(ck) else None
        if conf is not None:
            v = conf.get("verdict")
            item["user_confirmation"] = v
            if v == "CONFIRMED_HUMAN_CORRECTION" and orig_cat == "SUSPECTED_HUMAN_CORRECTION":
                item["category"] = "VERIFIED_HUMAN_CORRECTION"
                item["category_label_zh"] = _CATEGORY_LABELS_ZH["VERIFIED_HUMAN_CORRECTION"]
                item["tier"] = "CONFIRMED_SIGNAL"
                item["needs_human_confirmation"] = False
                item["dismissed_false_positive"] = False
                item["marked_resolved"] = False
            elif v == "NORMAL_EXPLORATION_FALSE_POSITIVE":
                item["category"] = orig_cat
                item["category_label_zh"] = _CATEGORY_LABELS_ZH.get(orig_cat, orig_cat)
                item["tier"] = orig_tier
                item["dismissed_false_positive"] = True
                item["needs_human_confirmation"] = False
                item["marked_resolved"] = False
            elif v == "RESOLVED_LATER":
                item["category"] = orig_cat
                item["category_label_zh"] = _CATEGORY_LABELS_ZH.get(orig_cat, orig_cat)
                item["tier"] = orig_tier
                item["dismissed_false_positive"] = False
                item["marked_resolved"] = True
        out.append(item)
    return out


def reapply_confirmations_to_snapshot(
    snapshot: dict[str, Any],
    confirmations: dict[tuple[str, str, str, str, str, str], dict[str, Any]],
) -> dict[str, Any]:
    """Re-apply latest two-tier confirmations onto an existing saved snapshot without rescanning disks."""
    updated = copy.deepcopy(snapshot)

    def _refresh_card(card: dict[str, Any]) -> dict[str, Any]:
        card_pk = str(card.get("project_key") or "")
        # Preserve any overflow baseline counts beyond display slices so re-apply NEVER erases truncated sessions/signals (P1-01)
        overflow = card.get("_overflow_totals") if isinstance(card.get("_overflow_totals"), dict) else {}
        confirmed_count = int(overflow.get("confirmed_signal_count") or 0)
        suspected_count = int(overflow.get("suspected_signal_count") or 0)
        cat_counts: dict[str, dict[str, Any]] = {}
        for oc in overflow.get("categories") or []:
            if isinstance(oc, dict) and oc.get("category"):
                cat_counts[str(oc["category"])] = {
                    "category": str(oc["category"]),
                    "label_zh": oc.get("label_zh", oc["category"]),
                    "tier": oc.get("tier", "SUSPECTED_SIGNAL"),
                    "signal_count": int(oc.get("signal_count") or 0),
                    "distinct_root_sessions": set(f"overflow_{i}" for i in range(int(oc.get("distinct_root_sessions") or 0))),
                }
        new_flagged: list[dict[str, Any]] = []

        for fs in card.get("flagged_sessions") or []:
            if not isinstance(fs, dict):
                continue
            bsha = str(fs.get("bundle_sha256") or "")
            lkey = str(fs.get("logical_root_session_key") or "")
            s_conf = 0
            s_susp = 0
            new_sigs: list[dict[str, Any]] = []
            for raw_sig in fs.get("signals") or []:
                if not isinstance(raw_sig, dict):
                    continue
                item = dict(raw_sig)
                orig_cat = str(item.get("original_category") or item.get("category") or "")
                orig_tier = str(item.get("original_tier") or item.get("tier") or "")
                if orig_cat == "VERIFIED_HUMAN_CORRECTION" and "original_category" not in raw_sig:
                    orig_cat = "SUSPECTED_HUMAN_CORRECTION"
                    orig_tier = "SUSPECTED_SIGNAL"
                item["original_category"] = orig_cat
                item["original_tier"] = orig_tier
                ck = (
                    card_pk,
                    lkey,
                    bsha,
                    str(item.get("event_id") or ""),
                    str(item.get("field") or ""),
                    str(item.get("quote_sha256") or ""),
                )
                conf = confirmations.get(ck) if all(ck) else None
                if conf is not None:
                    v = conf.get("verdict")
                    item["user_confirmation"] = v
                    if v == "CONFIRMED_HUMAN_CORRECTION" and orig_cat == "SUSPECTED_HUMAN_CORRECTION":
                        item["category"] = "VERIFIED_HUMAN_CORRECTION"
                        item["category_label_zh"] = _CATEGORY_LABELS_ZH["VERIFIED_HUMAN_CORRECTION"]
                        item["tier"] = "CONFIRMED_SIGNAL"
                        item["needs_human_confirmation"] = False
                        item["dismissed_false_positive"] = False
                        item["marked_resolved"] = False
                    elif v == "NORMAL_EXPLORATION_FALSE_POSITIVE":
                        item["category"] = orig_cat
                        item["category_label_zh"] = _CATEGORY_LABELS_ZH.get(orig_cat, orig_cat)
                        item["tier"] = orig_tier
                        item["dismissed_false_positive"] = True
                        item["needs_human_confirmation"] = False
                        item["marked_resolved"] = False
                    elif v == "RESOLVED_LATER":
                        item["category"] = orig_cat
                        item["category_label_zh"] = _CATEGORY_LABELS_ZH.get(orig_cat, orig_cat)
                        item["tier"] = orig_tier
                        item["dismissed_false_positive"] = False
                        item["marked_resolved"] = True
                new_sigs.append(item)
                if item.get("dismissed_false_positive"):
                    continue
                if item.get("tier") == "CONFIRMED_SIGNAL":
                    s_conf += 1
                    confirmed_count += 1
                elif item.get("tier") == "SUSPECTED_SIGNAL":
                    s_susp += 1
                    suspected_count += 1
                cat = str(item.get("category") or "")
                ce = cat_counts.setdefault(cat, {
                    "category": cat,
                    "label_zh": item.get("category_label_zh", cat),
                    "tier": item.get("tier"),
                    "signal_count": 0,
                    "distinct_root_sessions": set(),
                })
                ce["signal_count"] += 1
                ce["distinct_root_sessions"].add(lkey)
            fs_copy = dict(fs)
            fs_copy["signals"] = new_sigs
            fs_copy["confirmed_count"] = s_conf
            fs_copy["suspected_count"] = s_susp
            new_flagged.append(fs_copy)

        analyzed = int(card.get("root_sessions_analyzed") or 0)
        complete = int(card.get("root_sessions_complete") or 0)
        if analyzed == 0:
            issue_status = "UNKNOWN"
        elif confirmed_count >= 1:
            issue_status = "NEED_ATTENTION"
        elif suspected_count >= 1:
            issue_status = "WATCH"
        elif complete == 0:
            issue_status = "UNKNOWN"
        else:
            issue_status = "NO_ISSUE_OBSERVED"

        card["issue_status"] = issue_status
        card["confirmed_signal_count"] = confirmed_count
        card["suspected_signal_count"] = suspected_count
        card["flagged_sessions"] = new_flagged
        card["categories"] = sorted(
            (
                {
                    "category": v["category"],
                    "label_zh": v["label_zh"],
                    "tier": v["tier"],
                    "signal_count": v["signal_count"],
                    "distinct_root_sessions": len(v["distinct_root_sessions"]),
                }
                for v in cat_counts.values()
            ),
            key=lambda x: (0 if x["tier"] == "CONFIRMED_SIGNAL" else 1, -x["distinct_root_sessions"], -x["signal_count"]),
        )
        return card

    projs = [_refresh_card(c) for c in (updated.get("projects") or []) if isinstance(c, dict)]
    projs.sort(
        key=lambda c: (
            _ISSUE_STATUS_RANK.get(c["issue_status"], 9),
            -c["confirmed_signal_count"],
            -c["suspected_signal_count"],
            -c["root_sessions_analyzed"],
            c["project_label"],
        )
    )
    updated["projects"] = projs
    if isinstance(updated.get("unscoped"), dict):
        updated["unscoped"] = _refresh_card(updated["unscoped"])
    if isinstance(updated.get("summary"), dict):
        updated["summary"]["need_attention_count"] = sum(1 for c in projs if c["issue_status"] == "NEED_ATTENTION")
        updated["summary"]["watch_count"] = sum(1 for c in projs if c["issue_status"] == "WATCH")
        updated["summary"]["no_issue_observed_count"] = sum(1 for c in projs if c["issue_status"] == "NO_ISSUE_OBSERVED")
        updated["summary"]["unknown_count"] = sum(1 for c in projs if c["issue_status"] == "UNKNOWN")

    leaks = _find_privacy_leaks(updated)
    if leaks:
        raise AssertionError(f"AUDIT_SNAPSHOT_PRIVACY_LEAK:{leaks[:3]}")
    return updated


def _analyze_cold_bundle_worker(
    bundle: DiscoveredBundle,
    bundle_sha: str,
    src_manifest: list[dict[str, Any]],
    prc_home_str: str | None = None,
) -> tuple[str, dict[str, Any] | None, str | None]:
    """Top-level picklable worker for parallel cold-cache bundle analysis with TOCTOU SHA re-verification (P0-05)."""
    try:
        ph = Path(prc_home_str) if prc_home_str else None
        imported = _import_bundle_in_memory(bundle, prc_home=ph)
        # Defeat A -> B -> A TOCTOU: importer's `source_sha256` was computed from the EXACT bytes parsed! (P0-05)
        if imported.get("source_sha256") != bundle_sha:
            return bundle.logical_root_session_key, None, "SourceChangedDuringRead"
        after_sha, _ = compute_bundle_snapshot_sha(bundle.root_path, bundle.child_paths)
        if after_sha != bundle_sha:
            return bundle.logical_root_session_key, None, "SourceChangedDuringRead"
        analysis = _extract_session_analysis(
            bundle=bundle,
            imported=imported,
            bundle_sha256=bundle_sha,
            source_manifest=src_manifest,
        )
        return bundle.logical_root_session_key, analysis, None
    except Exception as exc:
        return bundle.logical_root_session_key, None, type(exc).__name__


def run_project_audit(
    *,
    days: int = 7,
    trigger_mode: str = "manual",
    provider_dirs: dict[str, Path | None] | None = None,
    budget: AuditBudget | None = None,
    prc_home: Path | None = None,
    project_filter: list[str] | None = None,
    now: datetime | None = None,
    dry_run: bool = False,
    progress_cb: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Execute one full bounded cross-project Agent execution health checkup (Phase 2 SSOT)."""
    run_mono = time.monotonic()
    days_clamped = max(1, min(30, int(days)))
    end_dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    start_dt = end_dt - timedelta(days=days_clamped)
    store = AuditCacheStore(prc_home=prc_home)
    confirmations = store.load_confirmations_map()

    bundles, coverage, scan_meta = scan_all_providers(
        window_start=start_dt,
        window_end=end_dt,
        provider_dirs=provider_dirs,
        budget=budget,
        prc_home=prc_home,
    )

    # Deduplicate bundles by logical_root_session_key first
    unique_bundles: list[DiscoveredBundle] = []
    seen_logical_keys: set[str] = set()
    for bundle in bundles:
        if bundle.logical_root_session_key in seen_logical_keys:
            continue
        seen_logical_keys.add(bundle.logical_root_session_key)
        unique_bundles.append(bundle)

    total_bundles = len(unique_bundles)
    processed_count = 0
    total_cache_hits = 0

    def _emit_progress(stage: str = "analyzing") -> None:
        if progress_cb is not None:
            try:
                progress_cb({
                    "stage": stage,
                    "processed": processed_count,
                    "total": total_bundles,
                    "cache_hits": total_cache_hits,
                    "elapsed_s": round(time.monotonic() - run_mono, 1),
                })
            except Exception:
                pass

    _emit_progress("scanning")

    analyzed_sessions: list[dict[str, Any]] = []
    missing_ts_sessions: list[dict[str, Any]] = []
    parse_errors_summary: list[dict[str, Any]] = []

    # Step 1: Resolve cache hits immediately; queue cold misses for parallel analysis
    cold_queue: list[tuple[DiscoveredBundle, str, list[dict[str, Any]]]] = []
    resolved_analyses: list[tuple[DiscoveredBundle, dict[str, Any]]] = []

    for bundle in unique_bundles:
        cov = coverage[bundle.provider]
        try:
            bundle_sha, src_manifest = compute_bundle_snapshot_sha(bundle.root_path, bundle.child_paths)
        except OSError:
            cov["parse_failed"] += 1
            processed_count += 1
            continue

        cached = store.get_cached_analysis(
            provider=bundle.provider,
            logical_root_session_key=bundle.logical_root_session_key,
            bundle_sha256=bundle_sha,
            expected_root_path=bundle.root_path,
            expected_project_key=bundle.header_project_key,
        )
        if cached is not None:
            cov["cache_hits"] += 1
            total_cache_hits += 1
            processed_count += 1
            resolved_analyses.append((bundle, cached))
        else:
            cold_queue.append((bundle, bundle_sha, src_manifest))

    _emit_progress("analyzing")

    # Step 2: Analyze cold misses (parallel across CPU cores when >= 4 cold bundles; never double-count on partial error!)
    prc_home_str = str(prc_home.expanduser()) if prc_home is not None else None
    completed_cold_keys: set[str] = set()
    if len(cold_queue) >= 4:
        workers = min(4, max(2, (os.cpu_count() or 2) - 1), len(cold_queue))
        try:
            with ProcessPoolExecutor(max_workers=workers) as pool:
                fut_map = {
                    pool.submit(_analyze_cold_bundle_worker, b, bsha, smf, prc_home_str): (b, bsha)
                    for b, bsha, smf in cold_queue
                }
                for fut in as_completed(fut_map):
                    b, bsha = fut_map[fut]
                    completed_cold_keys.add(b.logical_root_session_key)
                    cov = coverage[b.provider]
                    try:
                        _, analysis, err_name = fut.result()
                    except Exception as exc:
                        analysis, err_name = None, type(exc).__name__
                    processed_count += 1
                    if err_name or analysis is None:
                        cov["parse_failed"] += 1
                        parse_errors_summary.append({
                            "provider": b.provider,
                            "logical_root_session_key": b.logical_root_session_key,
                            "error": err_name or "WorkerFailed",
                        })
                    else:
                        if not dry_run:
                            try:
                                store.put_cached_analysis(
                                    provider=b.provider,
                                    logical_root_session_key=b.logical_root_session_key,
                                    bundle_sha256=bsha,
                                    analysis=analysis,
                                    root_path=b.root_path,
                                    child_paths=b.child_paths,
                                    allowed_root=b.allowed_root,
                                )
                            except Exception as cache_exc:
                                parse_errors_summary.append({
                                    "provider": b.provider,
                                    "logical_root_session_key": b.logical_root_session_key,
                                    "error": f"CacheWrite:{type(cache_exc).__name__}",
                                })
                        resolved_analyses.append((b, analysis))
                    _emit_progress("analyzing")
            cold_queue = []
        except Exception:
            # Clean fallback to sequential ONLY for bundles not yet processed (P1-03)
            cold_queue = [item for item in cold_queue if item[0].logical_root_session_key not in completed_cold_keys]

    for bundle, bundle_sha, src_manifest in cold_queue:
        cov = coverage[bundle.provider]
        try:
            imported = _import_bundle_in_memory(bundle, prc_home=prc_home)
            if imported.get("source_sha256") != bundle_sha:
                raise RuntimeError("SourceChangedDuringRead")
            after_sha, _ = compute_bundle_snapshot_sha(bundle.root_path, bundle.child_paths)
            if after_sha != bundle_sha:
                raise RuntimeError("SourceChangedDuringRead")
            analysis = _extract_session_analysis(
                bundle=bundle,
                imported=imported,
                bundle_sha256=bundle_sha,
                source_manifest=src_manifest,
            )
            if not dry_run:
                try:
                    store.put_cached_analysis(
                        provider=bundle.provider,
                        logical_root_session_key=bundle.logical_root_session_key,
                        bundle_sha256=bundle_sha,
                        analysis=analysis,
                        root_path=bundle.root_path,
                        child_paths=bundle.child_paths,
                        allowed_root=bundle.allowed_root,
                    )
                except Exception as cache_exc:
                    parse_errors_summary.append({
                        "provider": bundle.provider,
                        "logical_root_session_key": bundle.logical_root_session_key,
                        "error": f"CacheWrite:{type(cache_exc).__name__}",
                    })
            resolved_analyses.append((bundle, analysis))
        except Exception as exc:
            cov["parse_failed"] += 1
            parse_errors_summary.append({
                "provider": bundle.provider,
                "logical_root_session_key": bundle.logical_root_session_key,
                "error": type(exc).__name__,
            })
        processed_count += 1
        _emit_progress("analyzing")

    for bundle, analysis in resolved_analyses:
        cov = coverage[bundle.provider]
        cov["analyzed_ok"] += 1
        in_win, missing_ts = _session_overlaps_window(analysis, start_dt, end_dt)
        if missing_ts:
            cov["missing_timestamp_bundles"] += 1
            missing_ts_sessions.append(analysis)
            continue
        if not in_win:
            # File mtime was touched recently (e.g. copied old log), but zero events fall inside `[start, end)`!
            continue
        analyzed_sessions.append(analysis)

    # Disambiguate project labels across all analyzed & missing-ts sessions
    label_map = disambiguate_project_labels(analyzed_sessions + missing_ts_sessions)

    # Group by `project_key` (strictly keeping `UNSCOPED` isolated!)
    by_proj: dict[str, dict[str, Any]] = {}
    proj_filter_set = {p.strip().lower() for p in (project_filter or []) if isinstance(p, str) and p.strip()}

    def _ensure_proj(pk: str, psrc: str) -> dict[str, Any]:
        if pk not in by_proj:
            by_proj[pk] = {
                "project_key": pk,
                "project_label": label_map.get(pk, "未归属项目" if pk == UNSCOPED_PROJECT_KEY else pk),
                "project_source": psrc,
                "is_unscoped": pk == UNSCOPED_PROJECT_KEY,
                "sessions": [],
                "missing_timestamp_count": 0,
            }
        return by_proj[pk]

    for sess in analyzed_sessions:
        pk = str(sess.get("project_key") or UNSCOPED_PROJECT_KEY)
        lbl = label_map.get(pk, "")
        if proj_filter_set and pk.lower() not in proj_filter_set and lbl.lower() not in proj_filter_set:
            continue
        _ensure_proj(pk, str(sess.get("project_source") or "unscoped"))["sessions"].append(sess)

    for ms in missing_ts_sessions:
        pk = str(ms.get("project_key") or UNSCOPED_PROJECT_KEY)
        lbl = label_map.get(pk, "")
        if proj_filter_set and pk.lower() not in proj_filter_set and lbl.lower() not in proj_filter_set:
            continue
        _ensure_proj(pk, str(ms.get("project_source") or "unscoped"))["missing_timestamp_count"] += 1

    # Compute dual-dimension triage (`issue_status` x `evidence_coverage`) per project
    project_cards: list[dict[str, Any]] = []
    unscoped_bucket: dict[str, Any] | None = None

    for pk, pdata in by_proj.items():
        sess_list = sorted(pdata["sessions"], key=lambda s: str(s.get("event_ts_max") or ""), reverse=True)
        miss_ts_cnt = pdata["missing_timestamp_count"]
        total_proj_sessions = len(sess_list) + miss_ts_cnt

        confirmed_signals: list[dict[str, Any]] = []
        suspected_signals: list[dict[str, Any]] = []
        category_counts: dict[str, dict[str, Any]] = {}
        degraded_sessions = 0
        encrypted_only_sessions = 0
        providers_used: set[str] = set()
        flagged_session_cards: list[dict[str, Any]] = []
        clean_sessions_after_latest_issue = 0
        latest_issue_ts: str | None = None

        for sess in sess_list:
            providers_used.add(str(sess["provider"]))
            gaps = sess.get("visibility_gaps") or []
            integrity_ok = sess.get("integrity") == "COMPLETE"
            non_enc_gaps = [g for g in gaps if g.get("kind") not in ("ENCRYPTED_PAYLOAD", "NATIVE_CHILD_CONFLICT")]
            # A session with COMPLETE integrity and readable events (>0) is NOT "corrupt/missing" solely
            # because Codex encrypted internal reasoning/subagent blocks; mark coverage PARTIAL instead of UNKNOWN!
            is_corrupt_or_unreadable = (not integrity_ok) or bool(non_enc_gaps) or int(sess.get("event_count") or 0) == 0
            if is_corrupt_or_unreadable:
                degraded_sessions += 1
            elif gaps:
                encrypted_only_sessions += 1

            eff_sigs = _apply_confirmations_to_signals(sess, confirmations, start_dt, end_dt)
            active_sigs = [s for s in eff_sigs if not s.get("dismissed_false_positive")]
            s_conf = [s for s in active_sigs if s.get("tier") == "CONFIRMED_SIGNAL"]
            s_susp = [s for s in active_sigs if s.get("tier") == "SUSPECTED_SIGNAL"]

            for sig in s_conf:
                rec = {**sig, "logical_root_session_key": sess["logical_root_session_key"], "bundle_sha256": sess["bundle_sha256"], "provider": sess["provider"]}
                confirmed_signals.append(rec)
                sig_dt = _parse_iso_utc(sig.get("event_ts_utc"))
                cur_issue_dt = _parse_iso_utc(latest_issue_ts)
                if sig_dt is not None and (cur_issue_dt is None or sig_dt > cur_issue_dt):
                    latest_issue_ts = sig["event_ts_utc"]
            for sig in s_susp:
                rec = {**sig, "logical_root_session_key": sess["logical_root_session_key"], "bundle_sha256": sess["bundle_sha256"], "provider": sess["provider"]}
                suspected_signals.append(rec)
                sig_dt = _parse_iso_utc(sig.get("event_ts_utc"))
                cur_issue_dt = _parse_iso_utc(latest_issue_ts)
                if sig_dt is not None and (cur_issue_dt is None or sig_dt > cur_issue_dt):
                    latest_issue_ts = sig["event_ts_utc"]

            for sig in active_sigs:
                cat = sig["category"]
                c_entry = category_counts.setdefault(cat, {
                    "category": cat,
                    "label_zh": sig.get("category_label_zh", cat),
                    "tier": sig["tier"],
                    "signal_count": 0,
                    "distinct_root_sessions": set(),
                })
                c_entry["signal_count"] += 1
                c_entry["distinct_root_sessions"].add(sess["logical_root_session_key"])

            if active_sigs or is_corrupt_or_unreadable or gaps:
                flagged_session_cards.append({
                    "provider": sess["provider"],
                    "logical_root_session_key": sess["logical_root_session_key"],
                    "bundle_sha256": sess["bundle_sha256"],
                    "title_preview": sess["title_preview"],
                    "integrity": sess["integrity"],
                    "event_ts_max": sess["event_ts_max"],
                    "confirmed_count": len(s_conf),
                    "suspected_count": len(s_susp),
                    "visibility_gap_count": len(gaps),
                    "signals": active_sigs,
                    "visibility_gaps": gaps,
                })

        # Check if a later clean session ran after the latest issue using parsed UTC datetimes (P1-05)
        latest_issue_dt = _parse_iso_utc(latest_issue_ts)
        if latest_issue_dt is not None:
            for sess in sess_list:
                ts_max_dt = _parse_iso_utc(sess.get("event_ts_max"))
                eff_sigs = _apply_confirmations_to_signals(sess, confirmations, start_dt, end_dt)
                active_sigs = [s for s in eff_sigs if not s.get("dismissed_false_positive")]
                if ts_max_dt is not None and ts_max_dt > latest_issue_dt and not active_sigs and sess.get("integrity") == "COMPLETE":
                    clean_sessions_after_latest_issue += 1

        # Evidence Coverage Dimension (R07) — only degrade for global truncation or THIS project's own provider skips!
        complete_sessions = len(sess_list) - degraded_sessions
        own_provider_skipped = any(
            int(coverage.get(p, {}).get("skipped_over_budget") or 0) > 0
            or int(coverage.get(p, {}).get("parse_failed") or 0) > 0
            for p in providers_used
        )
        proj_truncated = bool(scan_meta.get("global_truncated")) or own_provider_skipped
        if total_proj_sessions == 0 or len(sess_list) == 0:
            evidence_coverage = "NONE" if total_proj_sessions == 0 else "INSUFFICIENT"
        else:
            usable_ratio = complete_sessions / total_proj_sessions
            if usable_ratio >= 0.8 and miss_ts_cnt == 0 and encrypted_only_sessions == 0 and not proj_truncated:
                evidence_coverage = "SUFFICIENT"
            elif complete_sessions > 0 or len(sess_list) > 0:
                evidence_coverage = "PARTIAL" if usable_ratio >= 0.3 else "INSUFFICIENT"
            else:
                evidence_coverage = "INSUFFICIENT"

        # Issue Status Dimension (R07 — strictly independent of evidence_coverage!)
        if len(sess_list) == 0:
            issue_status = "UNKNOWN"
        elif len(confirmed_signals) >= 1:
            issue_status = "NEED_ATTENTION"
        elif len(suspected_signals) >= 1:
            issue_status = "WATCH"
        elif complete_sessions == 0:
            issue_status = "UNKNOWN"
        else:
            issue_status = "NO_ISSUE_OBSERVED"

        categories_out = sorted(
            (
                {
                    "category": v["category"],
                    "label_zh": v["label_zh"],
                    "tier": v["tier"],
                    "signal_count": v["signal_count"],
                    "distinct_root_sessions": len(v["distinct_root_sessions"]),
                }
                for v in category_counts.values()
            ),
            key=lambda x: (0 if x["tier"] == "CONFIRMED_SIGNAL" else 1, -x["distinct_root_sessions"], -x["signal_count"]),
        )

        # Keep all flagged sessions sorted (confirmed/suspected first!) and preserve overflow counts if ever capped (P1-01)
        flagged_session_cards.sort(
            key=lambda fs: (-fs["confirmed_count"], -fs["suspected_count"], str(fs.get("event_ts_max") or "")),
        )
        max_flagged_display = 200
        visible_flagged = flagged_session_cards[:max_flagged_display]
        overflow_flagged = flagged_session_cards[max_flagged_display:]
        overflow_totals: dict[str, Any] = {}
        if overflow_flagged:
            ov_cats: dict[str, dict[str, Any]] = {}
            for ofs in overflow_flagged:
                for sig in ofs.get("signals") or []:
                    cat = str(sig.get("category") or "")
                    oe = ov_cats.setdefault(cat, {
                        "category": cat,
                        "label_zh": sig.get("category_label_zh", cat),
                        "tier": sig.get("tier"),
                        "signal_count": 0,
                        "distinct_root_sessions": set(),
                    })
                    oe["signal_count"] += 1
                    oe["distinct_root_sessions"].add(ofs["logical_root_session_key"])
            overflow_totals = {
                "confirmed_signal_count": sum(ofs["confirmed_count"] for ofs in overflow_flagged),
                "suspected_signal_count": sum(ofs["suspected_count"] for ofs in overflow_flagged),
                "categories": [
                    {
                        "category": v["category"],
                        "label_zh": v["label_zh"],
                        "tier": v["tier"],
                        "signal_count": v["signal_count"],
                        "distinct_root_sessions": len(v["distinct_root_sessions"]),
                    }
                    for v in ov_cats.values()
                ],
            }

        card = {
            "project_key": pk,
            "project_label": pdata["project_label"],
            "project_source": pdata["project_source"],
            "is_unscoped": pdata["is_unscoped"],
            "issue_status": issue_status,
            "evidence_coverage": evidence_coverage,
            "providers": sorted(providers_used),
            "root_sessions_analyzed": len(sess_list),
            "root_sessions_complete": complete_sessions,
            "root_sessions_degraded": degraded_sessions,
            "root_sessions_missing_timestamp": miss_ts_cnt,
            "confirmed_signal_count": len(confirmed_signals),
            "suspected_signal_count": len(suspected_signals),
            "resolution_status": (
                "LATER_CLEAN_SESSION_OBSERVED"
                if (latest_issue_ts and clean_sessions_after_latest_issue > 0)
                else ("NO_RESOLUTION_OBSERVED_YET" if latest_issue_ts else "NO_ISSUE_IN_WINDOW")
            ),
            "clean_sessions_after_latest_issue": clean_sessions_after_latest_issue,
            "categories": categories_out,
            "flagged_sessions": visible_flagged,
        }
        if overflow_totals:
            card["_overflow_totals"] = overflow_totals
        if pk == UNSCOPED_PROJECT_KEY:
            unscoped_bucket = card
        else:
            project_cards.append(card)

    project_cards.sort(
        key=lambda c: (
            _ISSUE_STATUS_RANK.get(c["issue_status"], 9),
            -c["confirmed_signal_count"],
            -c["suspected_signal_count"],
            -c["root_sessions_analyzed"],
            c["project_label"],
        )
    )

    filt_sig = ",".join(sorted(proj_filter_set)) if proj_filter_set else "*"
    nonce = os.urandom(3).hex()
    audit_id = f"audit_{end_dt.strftime('%Y%m%dT%H%M%SZ')}_{hashlib.sha256(f'{trigger_mode}:{days_clamped}:{len(analyzed_sessions)}:{filt_sig}:{nonce}'.encode()).hexdigest()[:8]}"
    snapshot: dict[str, Any] = {
        "schema_version": "prc.weekly_audit_snapshot.v1",
        "audit_id": audit_id,
        "audit_scope": "AGENT_EXECUTION_HISTORY_ONLY",
        "trigger_mode": trigger_mode,
        "days": days_clamped,
        "generated_at": end_dt.isoformat().replace("+00:00", "Z"),
        "window_start_utc": scan_meta["window_start_utc"],
        "window_end_utc": scan_meta["window_end_utc"],
        "sanitizer_ver": SANITIZER_PIPELINE_VERSION,
        "detector_ver": AUDIT_DETECTOR_VERSION,
        "scan_meta": scan_meta,
        "coverage_manifest": coverage,
        "summary": {
            "projects_total": len(project_cards),
            "need_attention_count": sum(1 for c in project_cards if c["issue_status"] == "NEED_ATTENTION"),
            "watch_count": sum(1 for c in project_cards if c["issue_status"] == "WATCH"),
            "no_issue_observed_count": sum(1 for c in project_cards if c["issue_status"] == "NO_ISSUE_OBSERVED"),
            "unknown_count": sum(1 for c in project_cards if c["issue_status"] == "UNKNOWN"),
            "unscoped_sessions_count": (unscoped_bucket["root_sessions_analyzed"] if unscoped_bucket else 0),
            "total_root_sessions_analyzed": len(analyzed_sessions),
            "total_parse_failed": sum(c["parse_failed"] for c in coverage.values()),
            "total_skipped_over_budget": sum(c["skipped_over_budget"] for c in coverage.values()),
        },
        "projects": project_cards,
        "unscoped": unscoped_bucket,
        "parse_errors_sample": parse_errors_summary[:20],
    }

    # Final outbound privacy guard: zero host personal paths / secrets / hidden reasoning in snapshot!
    leaks = _find_privacy_leaks(snapshot)
    if leaks:
        raise AssertionError(f"AUDIT_SNAPSHOT_PRIVACY_LEAK:{leaks[:3]}")

    if not dry_run:
        store.save_snapshot(snapshot)
    return snapshot
