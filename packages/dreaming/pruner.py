"""Phase 4b — Lightweight Rule Pruning & Garbage Collection (`packages/dreaming/pruner.py`).

Inspired by AutoDream + Hermes GC: keeps `~/.prc/rules/` and `AGENTS.md` lean and high-signal
without ever silently deleting or mutating rules behind the user's back.

Detects 3 concrete bloat classes (100% offline deterministic, zero host-path leakage):
1. `DUPLICATE_RULE_PAIR`: two ACTIVE rules in the same project/global scope that overlap strongly
   (token Jaccard >= 0.55, subset containment, or identical non-generic detector) -> recommends
   keeping the stronger/newer rule and retiring the redundant one via Safe Undo (`reason="superseded"`).
2. `INEFFECTIVE_RECURRED_RULE`: an ACTIVE rule whose recurrence audit status is `RECURRED` ->
   recommends retiring via Safe Undo (`reason="recurred_ineffective"`).
3. `STALE_OR_COVERED_BUFFER`: buffered cross-cycle candidates older than TTL (30d) or already
   covered by an existing ACTIVE rule -> recommends safe atomic buffer trim.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from packages.importers.canonical import _find_privacy_leaks

from .engine import BUFFER_TTL_DAYS, _extract_grounding_tokens, _parse_iso
from .ledger import EvolveLedgerStore, EvolveSecurityError, atomic_write_bytes, read_jsonl

DUPLICATE_JACCARD_THRESHOLD = 0.55
_GENERIC_DETECTORS = frozenset({"", "unregistered:manual", "unregistered:user_confirmed_general"})


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _rule_tokens(rule: dict[str, Any]) -> set[str]:
    joined = " ".join(str(x or "") for x in (rule.get("rule_lines") or []))
    return _extract_grounding_tokens(joined)


def _token_overlap(a: set[str], b: set[str]) -> tuple[float, bool]:
    if not a or not b:
        return 0.0, False
    inter = len(a & b)
    union = len(a | b)
    jacc = inter / union if union else 0.0
    smaller = min(len(a), len(b))
    containment = smaller >= 3 and (inter / smaller) >= 0.85
    return jacc, containment


def _rule_strength_sort_key(rule: dict[str, Any]) -> tuple[int, int, str, str]:
    """Higher tuple = better rule to KEEP during duplicate retirement."""
    ev_cnt = len(rule.get("evidence_refs") or [])
    synced = 1 if rule.get("synced_to_repo") else 0
    applied_at = str(rule.get("applied_at") or "")
    rid = str(rule.get("rule_id") or "")
    return (ev_cnt, synced, applied_at, rid)


def _scope_key(rule: dict[str, Any]) -> str:
    if rule.get("scope_mode") == "global":
        return "__global__"
    pk = str(rule.get("project_key") or rule.get("target_project_key") or "").strip()
    if not pk or pk == "UNSCOPED":
        return "__global__"
    return pk


def _is_buffer_covered_by_rules(buf_item: dict[str, Any], active_rule_toks: list[tuple[str, set[str]]]) -> bool:
    b_scope = str(buf_item.get("project_key") or "").strip() or "__global__"
    if b_scope == "UNSCOPED":
        b_scope = "__global__"
    dlines = " ".join(str(x or "") for x in (buf_item.get("default_diff_lines") or []))
    btoks = _extract_grounding_tokens(dlines)
    if not btoks:
        return False
    for r_scope, rtoks in active_rule_toks:
        if r_scope != "__global__" and r_scope != b_scope:
            continue
        jacc, contained = _token_overlap(btoks, rtoks)
        if jacc >= 0.60 or contained:
            return True
    return False


def analyze_rule_gc(
    *,
    store: EvolveLedgerStore,
    rules_view: list[dict[str, Any]],
    project_key: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Read-only GC analysis returning human-readable pruning suggestions (ZERO disk mutations!)."""
    cur_now = now or _utc_now()
    cutoff = cur_now - timedelta(days=BUFFER_TTL_DAYS)
    sel_pk = str(project_key or "").strip() or None
    if sel_pk == "__all__":
        sel_pk = None

    active_rules = [
        r for r in (rules_view or [])
        if isinstance(r, dict)
        and r.get("status") == "ACTIVE"
        and (not sel_pk or str(r.get("project_key") or "") == sel_pk)
    ]

    candidates: list[dict[str, Any]] = []
    retired_ids: set[str] = set()

    # 1) Duplicate / strongly overlapping active rules within the same scope
    by_scope: dict[str, list[dict[str, Any]]] = {}
    for r in active_rules:
        by_scope.setdefault(_scope_key(r), []).append(r)

    for scope, group in sorted(by_scope.items()):
        if len(group) < 2:
            continue
        ordered = sorted(group, key=_rule_strength_sort_key, reverse=True)
        tok_cache = {str(r["rule_id"]): _rule_tokens(r) for r in ordered}
        for i in range(len(ordered)):
            keep_r = ordered[i]
            keep_id = str(keep_r["rule_id"])
            if keep_id in retired_ids:
                continue
            keep_det = str(keep_r.get("detector") or "")
            for j in range(i + 1, len(ordered)):
                dup_r = ordered[j]
                dup_id = str(dup_r["rule_id"])
                if dup_id in retired_ids:
                    continue
                dup_det = str(dup_r.get("detector") or "")
                jacc, contained = _token_overlap(tok_cache[keep_id], tok_cache[dup_id])
                same_det = bool(keep_det and keep_det == dup_det and keep_det not in _GENERIC_DETECTORS)
                if same_det or jacc >= DUPLICATE_JACCARD_THRESHOLD or contained:
                    retired_ids.add(dup_id)
                    keep_text = str((keep_r.get("rule_lines") or [keep_id])[0])[:140]
                    dup_text = str((dup_r.get("rule_lines") or [dup_id])[0])[:140]
                    reason_zh = (
                        "这两条规则属于同一类问题且语义高度重叠，保留证据更充分的一条即可，避免重复占用上下文。"
                        if same_det or jacc >= 0.75
                        else "这两条规则含义相近，建议淘汰冗余的一条保持规则库精简。"
                    )
                    candidates.append({
                        "gc_id": f"gc_dup_{dup_id}",
                        "kind": "DUPLICATE_RULE_PAIR",
                        "action": "retire_rule",
                        "retire_reason": "superseded",
                        "project_key": dup_r.get("project_key"),
                        "project_label": dup_r.get("project_label") or dup_r.get("project_id") or "全局规则",
                        "keep_rule_id": keep_id,
                        "keep_rule_text": keep_text,
                        "retire_rule_id": dup_id,
                        "retire_rule_text": dup_text,
                        "similarity": round(jacc, 2),
                        "can_auto_execute": bool(dup_r.get("storage_mode") == "prc_library" or dup_r.get("repo_bound")),
                        "summary_zh": reason_zh,
                    })

    # 2) Active rules that recurred post-apply (chronic ineffective rules)
    for r in active_rules:
        rid = str(r.get("rule_id") or "")
        if not rid or rid in retired_ids:
            continue
        aud = r.get("audit") if isinstance(r.get("audit"), dict) else {}
        if aud.get("status") == "RECURRED" or r.get("needs_revision"):
            r_text = str((r.get("rule_lines") or [rid])[0])[:140]
            hits = int(aud.get("post_hits") or 1)
            candidates.append({
                "gc_id": f"gc_rec_{rid}",
                "kind": "INEFFECTIVE_RECURRED_RULE",
                "action": "retire_rule",
                "retire_reason": "recurred_ineffective",
                "project_key": r.get("project_key"),
                "project_label": r.get("project_label") or r.get("project_id") or "全局规则",
                "retire_rule_id": rid,
                "retire_rule_text": r_text,
                "post_hits": hits,
                "can_auto_execute": bool(r.get("storage_mode") == "prc_library" or r.get("repo_bound")),
                "summary_zh": f"生效后同类问题仍复发了 {hits} 次，说明当前写法没防住根因，建议安全撤回。",
            })

    # 3) Stale (>30d) or already-covered cross-cycle buffer items
    active_rule_toks = [(_scope_key(r), _rule_tokens(r)) for r in active_rules]
    buf_items = read_jsonl(store.buffer_path)
    stale_buf_keys: list[dict[str, str]] = []
    for bi in buf_items:
        if not isinstance(bi, dict):
            continue
        bpk = str(bi.get("project_key") or "").strip()
        if sel_pk and bpk != sel_pk:
            continue
        cap_dt = _parse_iso(bi.get("captured_at"))
        is_expired = cap_dt is not None and cap_dt < cutoff
        is_covered = _is_buffer_covered_by_rules(bi, active_rule_toks)
        if is_expired or is_covered:
            stale_buf_keys.append({
                "source_id": str(bi.get("source_id") or ""),
                "event_id": str(bi.get("event_id") or ""),
                "reason": "expired_ttl" if is_expired else "covered_by_active_rule",
            })

    if stale_buf_keys:
        candidates.append({
            "gc_id": "gc_buf_cleanup",
            "kind": "STALE_OR_COVERED_BUFFER",
            "action": "prune_buffer",
            "project_key": sel_pk,
            "project_label": "跨周期观察缓冲",
            "stale_count": len(stale_buf_keys),
            "can_auto_execute": True,
            "summary_zh": f"跨周期缓冲中有 {len(stale_buf_keys)} 条已超过 30 天或已被现有生效规则覆盖的旧线索，可安全清空。",
        })

    out = {
        "schema_version": "prc.evolve_gc_report.v1",
        "status": "NEEDS_GC" if candidates else "CLEAN",
        "active_rules_scanned": len(active_rules),
        "candidates_count": len(candidates),
        "duplicate_count": sum(1 for c in candidates if c["kind"] == "DUPLICATE_RULE_PAIR"),
        "recurred_count": sum(1 for c in candidates if c["kind"] == "INEFFECTIVE_RECURRED_RULE"),
        "stale_buffer_count": len(stale_buf_keys),
        "candidates": candidates,
    }
    if _find_privacy_leaks(out):
        raise EvolveSecurityError("PRIVACY_LEAK_IN_GC_REPORT")
    return out


def prune_stale_or_covered_buffer(
    *,
    store: EvolveLedgerStore,
    rules_view: list[dict[str, Any]],
    project_key: str | None = None,
    now: datetime | None = None,
) -> int:
    """Atomically remove ONLY expired (>30d) or already-covered buffer entries, preserving active clues."""
    cur_now = now or _utc_now()
    cutoff = cur_now - timedelta(days=BUFFER_TTL_DAYS)
    sel_pk = str(project_key or "").strip() or None
    if sel_pk == "__all__":
        sel_pk = None

    active_rules = [
        r for r in (rules_view or [])
        if isinstance(r, dict) and r.get("status") == "ACTIVE"
    ]
    active_rule_toks = [(_scope_key(r), _rule_tokens(r)) for r in active_rules]
    buf_items = read_jsonl(store.buffer_path)
    kept: list[dict[str, Any]] = []
    removed = 0
    for bi in buf_items:
        if not isinstance(bi, dict):
            continue
        bpk = str(bi.get("project_key") or "").strip()
        if sel_pk and bpk != sel_pk:
            kept.append(bi)
            continue
        cap_dt = _parse_iso(bi.get("captured_at"))
        is_expired = cap_dt is not None and cap_dt < cutoff
        is_covered = _is_buffer_covered_by_rules(bi, active_rule_toks)
        if is_expired or is_covered:
            removed += 1
        else:
            kept.append(bi)

    if removed > 0:
        import json
        data = "".join(json.dumps(x, ensure_ascii=False) + "\n" for x in kept).encode("utf-8")
        atomic_write_bytes(store.buffer_path, data, mode=0o600)
    return removed
