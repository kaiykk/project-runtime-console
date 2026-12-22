"""Manual historical importer for Codex rollout JSONL (+ optional child rollouts).

Hard invariants:
- Control-field priority extraction BEFORE full-record sanitization so huge tool output payloads
  never starve/truncate `is_error`, `exit_code`, or `status` (R3-P0-10).
- Pre-truncation machine `call_id` hashing prevents >8000-char calls sharing a prefix from colliding (R3-P1-03).
- Full-stream `session_meta` verification: conflicting native session IDs disable confirmation;
  NEVER falls back to filename; child confirmation requires child's own verified native ID != root ID (R3-P0-06).
- Order-independent call-group aggregation per (turn_seq, machine_call_id): conflicting senders,
  receiver sets, tools, or prompts across mirrors downgrade the entire call group to UNRESOLVED!
- Exact single-field verbatim eligibility (zero .strip() mutation).
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from .canonical import (
    SanitizeStats,
    as_clean_str,
    as_strict_bool,
    as_strict_int,
    build_event,
    is_hidden_token,
    iter_jsonl_bytes,
    machine_identity_key,
    make_stable_id,
    read_file_snapshot,
    sanitize_field_str,
    sanitize_identifier,
    sanitize_project_id,
    sanitize_raw_record,
    sanitize_value,
    sha256_canonical,
)
from .project_identity import resolve_project_identity


def _is_codex_reasoning_raw(rec: dict[str, Any]) -> bool:
    rt = as_clean_str(rec.get("type"))
    if rt and is_hidden_token(rt):
        return True
    pl = rec.get("payload")
    if not isinstance(pl, dict):
        return False
    pt = as_clean_str(pl.get("type"))
    if pt and is_hidden_token(pt):
        return True
    if rt == "response_item" and pt == "reasoning":
        return True
    if rt == "event_msg" and pt == "agent_reasoning":
        return True
    if rt == "event_msg" and pt == "item_completed":
        it = pl.get("item")
        if isinstance(it, dict):
            itt = as_clean_str(it.get("type"))
            if itt and is_hidden_token(itt):
                return True
    return False


def _nested_collab_item(rec: dict[str, Any]) -> dict[str, Any] | None:
    pl = rec.get("payload")
    if not isinstance(pl, dict):
        return None
    pt = as_clean_str(pl.get("type"))
    if pt and is_hidden_token(pt):
        return None
    item = pl.get("item")
    if isinstance(item, dict) and as_clean_str(item.get("type")) == "CollabAgentToolCall":
        return item
    if pt == "CollabAgentToolCall":
        return pl
    return None


def _has_encrypted_field(obj: Any) -> bool:
    """Iterative non-hidden `encrypted_content` detector: skips hidden-reasoning blocks/keys & immune to deep-nesting RecursionError! (R9-P1-01 / R10-P1-03)"""
    stack: list[Any] = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            if is_hidden_token(cur.get("type")):
                continue
            for k, v in cur.items():
                kl = str(k).strip().lower()
                if kl == "encrypted_content" and isinstance(v, str) and v:
                    return True
                if is_hidden_token(kl):
                    continue
                if isinstance(v, (dict, list)):
                    stack.append(v)
        elif isinstance(cur, list):
            for x in cur:
                if isinstance(x, (dict, list)):
                    stack.append(x)
    return False


def _decode_json_if_str(raw: Any) -> Any:
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except Exception:
            return raw
    return raw


def _machine_call_key(raw_call_id: Any) -> str:
    """Hash raw call_id BEFORE 8000-char string sanitization so >8000-char or control-char distinct calls NEVER merge! (R3-P1-03)"""
    return machine_identity_key(raw_call_id, max_len=160) or ""


def _extract_codex_text_parts(
    raw_pl: dict[str, Any],
    clean_pl: dict[str, Any],
    stats: SanitizeStats,
) -> tuple[str, list[str], bool]:
    """Return (text, segments, verbatim_eligible) WITHOUT mutating single-field whitespace via .strip() (R3-P1-09)."""
    raw_content = raw_pl.get("content")
    clean_content = clean_pl.get("content")
    if isinstance(raw_content, str) and isinstance(clean_content, str):
        non_empty = bool(clean_content.strip())
        unmodified = (clean_content == raw_content) and (not stats.redacted) and (not stats.truncated) and (stats.omitted_hidden_reasoning == 0)
        return (clean_content if non_empty else ""), ([clean_content] if non_empty else []), bool(non_empty and unmodified)
    if isinstance(clean_content, list):
        segs = [
            p["text"]
            for p in clean_content
            if isinstance(p, dict) and isinstance(p.get("text"), str) and p["text"].strip()
        ]
        if len(segs) == 1:
            raw_texts = (
                [p.get("text") for p in raw_content if isinstance(p, dict) and isinstance(p.get("text"), str) and p.get("text").strip()]
                if isinstance(raw_content, list)
                else []
            )
            unmodified = (
                len(raw_texts) == 1
                and segs[0] == raw_texts[0]
                and (not stats.redacted)
                and (not stats.truncated)
                and (stats.omitted_hidden_reasoning == 0)
            )
            return segs[0], segs, unmodified
        joined = "\n".join(segs)
        return (joined if joined.strip() else ""), segs, False
    raw_txt = raw_pl.get("text")
    clean_txt = clean_pl.get("text")
    if isinstance(raw_txt, str) and isinstance(clean_txt, str):
        non_empty = bool(clean_txt.strip())
        unmodified = (clean_txt == raw_txt) and (not stats.redacted) and (not stats.truncated) and (stats.omitted_hidden_reasoning == 0)
        return (clean_txt if non_empty else ""), ([clean_txt] if non_empty else []), bool(non_empty and unmodified)
    return "", [], False


def _non_hidden_dict(val: Any) -> dict[str, Any]:
    """Return dict ONLY if it is NOT a hidden-reasoning block (uniform hidden-ancestor boundary! R8-P0-01)."""
    if isinstance(val, dict) and not is_hidden_token(val.get("type")):
        return val
    return {}


def _inspect_all_codex_metas(rows: list[tuple[int, int, dict[str, Any]]]) -> dict[str, Any]:
    """Pre-sanitization scan of ALL non-hidden session_meta rows: checks id/session_id, parent_thread_id, self-loop, and raw agent_path! (R5-P0-05 / R8-P0-01)"""
    stats = SanitizeStats()
    sids: set[str] = set()
    sid_displays: set[str] = set()
    parent_tids: set[str] = set()
    parent_displays: set[str] = set()
    agent_paths: list[str] = []
    for _, _, raw_rec in rows:
        if _is_codex_reasoning_raw(raw_rec):
            continue
        if as_clean_str(raw_rec.get("type")) != "session_meta":
            continue
        pl = _non_hidden_dict(raw_rec.get("payload"))
        if not pl:
            continue
        for sid_field in ("session_id", "id"):
            sid = as_clean_str(pl.get(sid_field))
            if sid and sid.strip():
                norm_sid = machine_identity_key(sid, stats, max_len=160)
                disp_sid = sanitize_identifier(sid, SanitizeStats())
                if norm_sid:
                    sids.add(norm_sid)
                if disp_sid:
                    sid_displays.add(disp_sid)
        # Respect hidden ancestors (`source` / `subagent` / `thread_spawn` with type="thinking")! (R8-P0-01)
        src_meta = _non_hidden_dict(pl.get("source"))
        sub_meta = _non_hidden_dict(src_meta.get("subagent"))
        ts_spawn = _non_hidden_dict(sub_meta.get("thread_spawn"))
        ap = as_clean_str(ts_spawn.get("agent_path"))
        if ap and ap.strip():
            clean_ap = sanitize_identifier(ap, stats)
            if clean_ap and clean_ap.strip().lower() != "root":
                agent_paths.append(clean_ap)
        for ptid in (as_clean_str(ts_spawn.get("parent_thread_id")), as_clean_str(pl.get("parent_thread_id"))):
            if ptid and ptid.strip():
                norm_ptid = machine_identity_key(ptid, stats, max_len=160)
                disp_ptid = sanitize_identifier(ptid, SanitizeStats())
                if norm_ptid:
                    parent_tids.add(norm_ptid)
                if disp_ptid:
                    parent_displays.add(disp_ptid)
    verified_sid = next(iter(sids)) if len(sids) == 1 else None
    verified_parent = next(iter(parent_tids)) if len(parent_tids) == 1 else None
    ap_set = set(agent_paths)
    native_self_loop = bool(verified_sid and verified_parent and verified_sid == verified_parent)
    disp_self_loop = bool(sid_displays and parent_displays and bool(sid_displays & parent_displays))
    ap_equals_parent = bool(ap_set and (bool(ap_set & parent_tids) or bool(ap_set & parent_displays)))
    meta_self_loop = native_self_loop or disp_self_loop or ap_equals_parent
    if native_self_loop:
        conflict_detail = "NATIVE_SELF_LOOP"
    elif ap_equals_parent:
        conflict_detail = "AGENT_PATH_EQUALS_PARENT"
    elif disp_self_loop:
        conflict_detail = "CLEANED_ID_COLLISION"
    elif len(sids) > 1:
        conflict_detail = "MULTI_META_SESSION_COLLISION"
    elif len(parent_tids) > 1:
        conflict_detail = "MULTI_META_PARENT_COLLISION"
    else:
        conflict_detail = None
    meta_valid = bool(verified_sid and len(sids) == 1 and len(parent_tids) <= 1 and not meta_self_loop)
    return {
        "verified_session_id": verified_sid,
        "meta_sid_conflict": len(sids) > 1,
        "verified_parent_thread_id": verified_parent,
        "meta_parent_conflict": len(parent_tids) > 1,
        "meta_self_loop": meta_self_loop,
        "meta_conflict_detail": conflict_detail,
        "meta_valid": meta_valid,
        "raw_agent_path": agent_paths[0] if agent_paths else None,
        "has_parent_claim": bool(parent_tids),
    }


def _parse_codex_stream(
    raw_bytes: bytes,
    *,
    source_id: str,
    run_id_hint: str,
    start_ordinal: int,
    source_sha: str,
    foreign_mismatch: bool = False,
    is_child_file: bool = False,
) -> tuple[list[dict[str, Any]], str, dict[str, Any]]:
    rows, integrity, _ = iter_jsonl_bytes(raw_bytes)
    events: list[dict[str, Any]] = []
    ordinal = start_ordinal

    meta_summary = _inspect_all_codex_metas(rows)
    fallback_session_id = f"codex_{source_sha[:16]}"
    resolved_session_id = meta_summary["verified_session_id"] or fallback_session_id
    # Explicit child files NEVER merge into `"root"` even if `parent_thread_id` is absent or budget-truncated! (R6-P0-05 / R7-P0-05)
    is_child_role = is_child_file or meta_summary["has_parent_claim"]
    initial_agent_id = (
        (meta_summary["raw_agent_path"] or resolved_session_id)
        if is_child_role
        else "root"
    )
    if is_child_role and initial_agent_id.strip().lower() == "root":
        initial_agent_id = f"child_{source_sha[:12]}"
    meta: dict[str, Any] = {
        "session_id": resolved_session_id,
        "verified_native_session_id": meta_summary["verified_session_id"] if meta_summary["meta_valid"] else None,
        "meta_valid": meta_summary["meta_valid"],
        "meta_sid_conflict": meta_summary["meta_sid_conflict"],
        "parent_thread_id": meta_summary["verified_parent_thread_id"],
        "meta_parent_conflict": meta_summary["meta_parent_conflict"],
        "meta_self_loop": meta_summary["meta_self_loop"],
        "meta_conflict_detail": meta_summary["meta_conflict_detail"],
        "raw_agent_path": meta_summary["raw_agent_path"],
        "agent_id": initial_agent_id,
        "project_id": None,
        "project_key": "UNSCOPED",
        "project_label": None,
        "project_source": "unscoped",
        "reasoning_skipped": 0,
    }

    # Phase 1: Extract ALL control, identity, tool, and RAW prompt hashes BEFORE budget-bounded record sanitization! (R5-P0-05 / R5-P1-06)
    sanitized_rows: list[tuple[int, int, dict[str, Any], dict[str, Any], SanitizeStats, bool, str, dict[str, Any], dict[str, Any] | None]] = []
    pre_turn_seq = 0
    call_agg: dict[tuple[int, str], dict[str, Any]] = {}

    for lineno, byte_offset, raw_rec in rows:
        if _is_codex_reasoning_raw(raw_rec):
            meta["reasoning_skipped"] += 1
            continue

        raw_pl_pre = _non_hidden_dict(raw_rec.get("payload"))
        raw_nested_cand = _nested_collab_item(raw_rec)
        raw_nested_pre = raw_nested_cand if (raw_nested_cand is not None and not is_hidden_token(raw_nested_cand.get("type"))) else None
        raw_call_id = (
            as_clean_str(raw_nested_pre.get("id")) if raw_nested_pre is not None else None
        ) or as_clean_str(raw_pl_pre.get("call_id")) or ""
        m_call_key = _machine_call_key(raw_call_id)

        raw_rt_pre = as_clean_str(raw_rec.get("type")) or ""
        raw_pt_pre = as_clean_str(raw_pl_pre.get("type")) or ""
        ctrl_fields = {
            "raw_rt": raw_rt_pre,
            "raw_pt": raw_pt_pre,
            "raw_name": as_clean_str(raw_pl_pre.get("name")) or "",
            "raw_status": as_clean_str(raw_pl_pre.get("status")),
            "raw_exit_code": as_strict_int(raw_pl_pre.get("exit_code")),
            "raw_is_error": as_strict_bool(raw_pl_pre.get("is_error")),
            "raw_call_id_clean": m_call_key or None,
        }

        raw_encrypted = _has_encrypted_field(raw_rec)
        if not raw_encrypted and isinstance(raw_pl_pre.get("arguments"), str):
            raw_encrypted = _has_encrypted_field(_decode_json_if_str(raw_pl_pre.get("arguments")))

        clean_rec, rec_stats = sanitize_raw_record(raw_rec)
        if clean_rec is None:
            meta["reasoning_skipped"] += 1
            continue

        rt = as_clean_str(clean_rec.get("type")) or raw_rt_pre
        if rt == "turn_context":
            pre_turn_seq += 1

        clean_pl = clean_rec.get("payload") if isinstance(clean_rec.get("payload"), dict) else {}
        pt = as_clean_str(clean_pl.get("type")) or raw_pt_pre
        nested_pre = _nested_collab_item(clean_rec)

        def _get_slot() -> dict[str, Any]:
            return call_agg.setdefault(
                (pre_turn_seq, m_call_key),
                {
                    "has_collab": False,
                    "encrypted": False,
                    "locators": [],
                    "prompts": set(),
                    "fc_prompts": set(),
                    "raw_prompt_hashes": set(),
                    "senders": set(),
                    "receiver_sets": set(),
                    "self_loop_receivers": set(),
                    "tools": set(),
                    "fc_names": set(),
                    "fc_missing_name": False,
                    "fc_nicknames": set(),
                    "raw_nick_hashes": set(),
                },
            )

        if (nested_pre is not None or raw_nested_pre is not None) and m_call_key:
            slot = _get_slot()
            slot["has_collab"] = True
            if raw_encrypted:
                slot["encrypted"] = True
            slot["locators"].append({"line": lineno, "byte_offset": byte_offset, "kind": "nested_native_item"})
            # Hash RAW UNTRUNCATED prompt BEFORE budget sanitization so >8000-char or post-2200-node conflicts NEVER converge! (R5-P0-05)
            raw_cp = as_clean_str((raw_nested_pre or {}).get("prompt"))
            if raw_cp and raw_cp.strip():
                slot["raw_prompt_hashes"].add(hashlib.sha256(raw_cp.encode("utf-8", errors="replace")).hexdigest())
                p_stats = SanitizeStats()
                clean_cp, _ = sanitize_field_str(raw_cp, p_stats)
                if clean_cp and clean_cp.strip():
                    slot["prompts"].add(clean_cp)
            t_nm = as_clean_str((raw_nested_pre or {}).get("tool")) or as_clean_str((nested_pre or {}).get("tool"))
            if t_nm:
                slot["tools"].add(t_nm)
            s_raw = as_clean_str((raw_nested_pre or {}).get("sender_thread_id")) or as_clean_str((nested_pre or {}).get("sender_thread_id"))
            s_norm = machine_identity_key(s_raw, SanitizeStats(), max_len=160) if (s_raw and s_raw.strip()) else None
            slot["senders"].add(s_norm or "")
            raw_recvs = (raw_nested_pre or {}).get("receiver_agents") if isinstance((raw_nested_pre or {}).get("receiver_agents"), list) else []
            norm_recvs: list[str] = []
            verified_sid_pre = meta["verified_native_session_id"]
            verified_clean_pre = sanitize_identifier(verified_sid_pre, SanitizeStats()) if verified_sid_pre else None
            for r in raw_recvs:
                r_ok = _non_hidden_dict(r)
                if r_ok:
                    rtid = as_clean_str(r_ok.get("thread_id"))
                    if rtid and rtid.strip():
                        r_norm = machine_identity_key(rtid, SanitizeStats(), max_len=160)
                        r_disp = sanitize_identifier(rtid, SanitizeStats())
                        if r_norm:
                            norm_recvs.append(r_norm)
                            if verified_sid_pre and (r_norm == verified_sid_pre or (r_disp and r_disp == verified_clean_pre)):
                                slot["self_loop_receivers"].add(r_norm)
            slot["receiver_sets"].add(tuple(sorted(set(norm_recvs))))
        elif rt == "response_item" and pt in ("function_call", "custom_tool_call") and m_call_key:
            slot = _get_slot()
            if raw_encrypted:
                slot["encrypted"] = True
            slot["locators"].append({"line": lineno, "byte_offset": byte_offset, "kind": "response_item"})
            fn_name = ctrl_fields["raw_name"] or as_clean_str(clean_pl.get("name")) or ""
            if fn_name:
                slot["fc_names"].add(fn_name)
            else:
                slot["fc_missing_name"] = True
            if fn_name == "spawn_agent":
                dec_raw = _decode_json_if_str(raw_pl_pre.get("arguments"))
                dec = _non_hidden_dict(dec_raw)
                if dec:
                    raw_msg_p = as_clean_str(dec.get("message"))
                    if raw_msg_p and raw_msg_p.strip():
                        slot["raw_prompt_hashes"].add(hashlib.sha256(raw_msg_p.encode("utf-8", errors="replace")).hexdigest())
                    # Extract raw pre-budget nickname ONLY from non-hidden arguments object! (R7-P1-03 / R8-P0-01)
                    raw_nick_p = as_clean_str(dec.get("nickname"))
                    if raw_nick_p and raw_nick_p.strip():
                        slot["raw_nick_hashes"].add(hashlib.sha256(raw_nick_p.encode("utf-8", errors="replace")).hexdigest())
                        clean_nick_p = sanitize_identifier(raw_nick_p, SanitizeStats())
                        if clean_nick_p:
                            slot["fc_nicknames"].add(clean_nick_p)
                fc_s = SanitizeStats()
                c_dec = sanitize_value(dec_raw, fc_s)
                if isinstance(c_dec, dict):
                    msg_p = as_clean_str(c_dec.get("message"))
                    if msg_p and msg_p.strip():
                        slot["fc_prompts"].add(msg_p)
                    nick_p = sanitize_identifier(c_dec.get("nickname"), fc_s)
                    if nick_p:
                        slot["fc_nicknames"].add(nick_p)

        sanitized_rows.append((lineno, byte_offset, raw_rec, clean_rec, rec_stats, raw_encrypted, m_call_key, ctrl_fields, raw_nested_pre))

    turn_occ_seq = 0
    current_turn_id: str | None = None
    current_turn_occ_id: str | None = None
    seen_calls_in_turn: set[tuple[int, str]] = set()
    seen_collabs_in_turn: set[tuple[int, str]] = set()
    tool_name_by_turn_call: dict[tuple[int, str], str] = {}

    for lineno, byte_offset, raw_rec, clean_rec, rec_stats, raw_encrypted, m_call_key, ctrl_fields, raw_nested_pre in sanitized_rows:
        rt = as_clean_str(clean_rec.get("type")) or ctrl_fields["raw_rt"]
        raw_pl = raw_rec.get("payload") if isinstance(raw_rec.get("payload"), dict) else {}
        pl = clean_rec.get("payload") if isinstance(clean_rec.get("payload"), dict) else {}
        pt = as_clean_str(pl.get("type")) or ctrl_fields["raw_pt"]
        raw_ts = clean_rec.get("timestamp")

        if rt == "session_meta":
            raw_cwd_val = as_clean_str(raw_pl.get("cwd"))
            cwd_val = raw_cwd_val or as_clean_str(pl.get("cwd"))
            if cwd_val:
                p_ident = resolve_project_identity(raw_cwd=cwd_val)
                meta["project_key"] = p_ident["project_key"]
                meta["project_label"] = p_ident["project_label"]
                meta["project_source"] = p_ident["project_source"]
                meta["project_id"] = p_ident["project_label"] or sanitize_project_id(cwd_val, rec_stats)
            src_meta = pl.get("source") if isinstance(pl.get("source"), dict) else {}
            sub_meta = src_meta.get("subagent") if isinstance(src_meta.get("subagent"), dict) else {}
            ts_spawn = sub_meta.get("thread_spawn") if isinstance(sub_meta.get("thread_spawn"), dict) else {}
            parent_tid = as_clean_str(ts_spawn.get("parent_thread_id")) or as_clean_str(pl.get("parent_thread_id")) or meta["parent_thread_id"]
            if parent_tid and parent_tid.strip() and meta["agent_id"] == "root":
                cand_aid = sanitize_identifier(ts_spawn.get("agent_path"), rec_stats) or meta["session_id"]
                meta["agent_id"] = f"child_{source_sha[:12]}" if cand_aid.strip().lower() == "root" else cand_aid

            if meta["parent_thread_id"] or meta["meta_parent_conflict"]:
                is_agent_self_loop = bool(meta["meta_self_loop"] or (meta["parent_thread_id"] and meta["agent_id"] == meta["parent_thread_id"]))
                if foreign_mismatch or meta["meta_sid_conflict"] or meta["meta_parent_conflict"] or is_agent_self_loop or not meta["verified_native_session_id"]:
                    lineage = {
                        "parent_run_id": meta["parent_thread_id"],
                        "parent_agent_id": None,
                        "child_agent_id": meta["agent_id"],
                        "dispatch_id": as_clean_str(ts_spawn.get("spawn_call_id")),
                        "link_basis": "UNRESOLVED",
                        "link_strength": "UNRESOLVED",
                    }
                    unavail = (
                        "SELF_PARENT_THREAD_LOOP" if is_agent_self_loop
                        else ("CONFLICTING_SESSION_META" if (meta["meta_sid_conflict"] or meta["meta_parent_conflict"])
                              else ("MISSING_CHILD_NATIVE_SESSION_ID" if not meta["verified_native_session_id"] else "FOREIGN_PARENT_THREAD_MISMATCH"))
                    )
                else:
                    lineage = {
                        "parent_run_id": run_id_hint or meta["parent_thread_id"],
                        "parent_agent_id": meta["parent_thread_id"],
                        "child_agent_id": meta["agent_id"],
                        "dispatch_id": as_clean_str(ts_spawn.get("spawn_call_id")),
                        "link_basis": "NATIVE_SPAWN_ENVELOPE",
                        "link_strength": "CONFIRMED",
                    }
                    unavail = None
            else:
                if is_child_file:
                    lineage = {
                        "parent_run_id": None,
                        "parent_agent_id": None,
                        "child_agent_id": meta["agent_id"],
                        "dispatch_id": as_clean_str(ts_spawn.get("spawn_call_id")),
                        "link_basis": "UNRESOLVED",
                        "link_strength": "UNRESOLVED",
                    }
                    unavail = "CONFLICTING_SESSION_META" if meta["meta_sid_conflict"] else "MISSING_CHILD_PARENT_THREAD_ID"
                else:
                    lineage = {
                        "parent_run_id": None,
                        "parent_agent_id": None,
                        "child_agent_id": None,
                        "dispatch_id": None,
                        "link_basis": "NONE",
                        "link_strength": "NONE",
                    }
                    unavail = "CONFLICTING_SESSION_META" if meta["meta_sid_conflict"] else None

            events.append(build_event(
                source_id=source_id,
                provider="codex",
                ingest_mode="manual_import",
                integrity=integrity,
                record_ordinal=ordinal,
                event_id=f"{source_id}:L{lineno}:meta",
                run_id=run_id_hint or meta["session_id"],
                session_id=meta["session_id"],
                project_id=meta["project_id"],
                agent_id=meta["agent_id"],
                raw_ts=raw_ts,
                ev_type="session_start",
                payload={
                    "is_subagent": bool(is_child_role),
                    "import_role": "child_file" if is_child_file else "root_file",
                    "native_parent_thread_id": meta["parent_thread_id"],
                    "native_child_thread_id": meta["verified_native_session_id"] if is_child_role else None,
                    "agent_path_alias": meta["raw_agent_path"] if is_child_role else None,
                    "meta_conflict_detail": meta["meta_conflict_detail"],
                    "project_key": meta["project_key"],
                    "project_label": meta["project_label"],
                    "project_source": meta["project_source"],
                },
                lineage=lineage,
                line=lineno,
                byte_offset=byte_offset,
                unavailable_reason=unavail,
                extra_stats=rec_stats,
                source_sha256=source_sha,
            ))
            ordinal += 1
            continue

        if rt == "turn_context":
            raw_tid = as_clean_str(pl.get("turn_id")) or str(turn_occ_seq + 1)
            turn_occ_seq += 1
            current_turn_id = raw_tid
            current_turn_occ_id = make_stable_id("t", raw_tid, f":occ{turn_occ_seq}", max_len=120)
            events.append(build_event(
                source_id=source_id,
                provider="codex",
                ingest_mode="manual_import",
                integrity=integrity,
                record_ordinal=ordinal,
                event_id=make_stable_id(f"{source_id}:L{lineno}:turn:", raw_tid, f":occ{turn_occ_seq}", max_len=200),
                run_id=run_id_hint or meta["session_id"],
                session_id=meta["session_id"],
                project_id=meta["project_id"],
                agent_id=meta["agent_id"],
                turn_id=current_turn_id,
                turn_occurrence_id=current_turn_occ_id,
                raw_ts=raw_ts,
                ev_type="turn_start",
                payload={"turn_id": current_turn_id},
                line=lineno,
                byte_offset=byte_offset,
                extra_stats=rec_stats,
                source_sha256=source_sha,
            ))
            ordinal += 1
            continue

        if rt == "response_item" and pt == "message":
            role = as_clean_str(pl.get("role")) or ""
            text, segs, verbatim_ok = _extract_codex_text_parts(raw_pl, pl, rec_stats)
            if role == "user" and text:
                is_env_or_notif = text.lstrip().startswith((
                    "<environment_context>",
                    "<subagent_notification>",
                    "<permissions",
                    "<INSTRUCTIONS",
                    "# AGENTS.md",
                    "# Files mentioned by the user:",
                ))
                u_payload: dict[str, Any] = {"text": text}
                if len(segs) > 1:
                    u_payload["text_segments"] = segs
                events.append(build_event(
                    source_id=source_id,
                    provider="codex",
                    ingest_mode="manual_import",
                    integrity=integrity,
                    record_ordinal=ordinal,
                    event_id=f"{source_id}:L{lineno}:u",
                    run_id=run_id_hint or meta["session_id"],
                    session_id=meta["session_id"],
                    project_id=meta["project_id"],
                    agent_id=meta["agent_id"],
                    turn_id=current_turn_id,
                    turn_occurrence_id=current_turn_occ_id,
                    raw_ts=raw_ts,
                    ev_type="user_input",
                    payload=u_payload,
                    provenance={
                        "channel": "imported_log",
                        "actor": "system" if is_env_or_notif else "human",
                        "trust_level": "OBSERVED_RUNTIME",
                        "is_machine_relay": is_env_or_notif,
                        "relay_reason": "codex_system_wrapper" if is_env_or_notif else None,
                    },
                    line=lineno,
                    byte_offset=byte_offset,
                    verbatim_fields=["text"] if verbatim_ok else [],
                    extra_stats=rec_stats,
                    source_sha256=source_sha,
                ))
                ordinal += 1
            elif role == "assistant" and (text or rec_stats.omitted_hidden_reasoning > 0):
                a_payload: dict[str, Any] = {"text": text or None, "phase": as_clean_str(pl.get("phase"))}
                if len(segs) > 1:
                    a_payload["text_segments"] = segs
                events.append(build_event(
                    source_id=source_id,
                    provider="codex",
                    ingest_mode="manual_import",
                    integrity=integrity,
                    record_ordinal=ordinal,
                    event_id=f"{source_id}:L{lineno}:a",
                    run_id=run_id_hint or meta["session_id"],
                    session_id=meta["session_id"],
                    project_id=meta["project_id"],
                    agent_id=meta["agent_id"],
                    turn_id=current_turn_id,
                    turn_occurrence_id=current_turn_occ_id,
                    raw_ts=raw_ts,
                    ev_type="assistant_message",
                    payload=a_payload,
                    provenance={"channel": "imported_log", "actor": "assistant", "trust_level": "OBSERVED_RUNTIME", "is_machine_relay": False, "relay_reason": None},
                    epistemic_origin="AGENT_SELF_REPORT",
                    verification_status="UNVERIFIED",
                    line=lineno,
                    byte_offset=byte_offset,
                    verbatim_fields=["text"] if (verbatim_ok and text) else [],
                    extra_stats=rec_stats,
                    source_sha256=source_sha,
                ))
                ordinal += 1
            else:
                events.append(build_event(
                    source_id=source_id,
                    provider="codex",
                    ingest_mode="manual_import",
                    integrity=integrity,
                    record_ordinal=ordinal,
                    event_id=f"{source_id}:L{lineno}:unk_msg",
                    run_id=run_id_hint or meta["session_id"],
                    session_id=meta["session_id"],
                    project_id=meta["project_id"],
                    agent_id=meta["agent_id"],
                    turn_id=current_turn_id,
                    turn_occurrence_id=current_turn_occ_id,
                    raw_ts=raw_ts,
                    ev_type="unknown_event",
                    payload={"raw_record_type": rt, "raw_payload_type": pt, "role": role or None},
                    line=lineno,
                    byte_offset=byte_offset,
                    extra_stats=rec_stats,
                    source_sha256=source_sha,
                ))
                ordinal += 1
            continue

        nested_collab = _nested_collab_item(clean_rec)
        if nested_collab is not None or raw_nested_pre is not None:
            key = (turn_occ_seq, m_call_key)
            if m_call_key and key in seen_collabs_in_turn:
                continue
            if m_call_key:
                seen_collabs_in_turn.add(key)

            agg = call_agg.get(
                key,
                {
                    "encrypted": raw_encrypted,
                    "locators": [{"line": lineno, "byte_offset": byte_offset, "kind": "nested_native_item"}],
                    "prompts": set(),
                    "fc_prompts": set(),
                    "raw_prompt_hashes": set(),
                    "senders": set(),
                    "receiver_sets": set(),
                    "self_loop_receivers": set(),
                    "tools": set(),
                    "fc_names": set(),
                    "fc_missing_name": False,
                    "fc_nicknames": set(),
                    "raw_nick_hashes": set(),
                },
            )
            is_encrypted = bool(agg["encrypted"]) or raw_encrypted
            all_tools = set(agg.get("tools", set())) | set(agg.get("fc_names", set()))
            tool_conflict = len(all_tools) > 1
            mirror_conflict = (
                len(agg["senders"]) > 1
                or len(agg["receiver_sets"]) > 1
                or tool_conflict
            )
            tool_name = next(iter(all_tools)) if len(all_tools) == 1 else (None if tool_conflict else (as_clean_str((raw_nested_pre or {}).get("tool")) or as_clean_str((nested_collab or {}).get("tool")) or ""))
            if m_call_key:
                tool_name_by_turn_call[key] = tool_name if tool_name else "unknown"

            all_prompts = agg["prompts"] | agg["fc_prompts"]
            # Check RAW untruncated prompt hashes BEFORE sanitization so truncated/starved conflicting prompts NEVER converge! (R5-P0-05)
            prompt_conflict = len(all_prompts) > 1 or len(agg.get("raw_prompt_hashes", set())) > 1
            if is_encrypted or prompt_conflict:
                resolved_prompt = None
                prompt_verbatim = False
            elif len(all_prompts) == 1:
                resolved_prompt = next(iter(all_prompts))
                raw_nested = _nested_collab_item(raw_rec) or {}
                raw_p = raw_nested.get("prompt")
                prompt_verbatim = isinstance(raw_p, str) and raw_p == resolved_prompt and (not rec_stats.redacted) and (not rec_stats.truncated) and (rec_stats.omitted_hidden_reasoning == 0)
            else:
                resolved_prompt = None
                prompt_verbatim = False

            verified_sid = meta["verified_native_session_id"]
            sole_sender = next(iter(agg["senders"])) if len(agg["senders"]) == 1 else None
            # Unconfirmed/foreign child streams NEVER elevate downstream dispatches to bundle-level CONFIRMED! (R7-P0-05)
            sender_verified = bool((not foreign_mismatch) and (not mirror_conflict) and (not prompt_conflict) and verified_sid and sole_sender and sole_sender == verified_sid)

            if tool_name == "spawn_agent" and not tool_conflict:
                sole_recvs = list(next(iter(agg["receiver_sets"]))) if len(agg["receiver_sets"]) == 1 else []
                targets: list[str | None] = sole_recvs if (sole_recvs and not mirror_conflict) else [None]
                dispatch_status = "PROVIDER_ENCRYPTED" if is_encrypted else ("PLAINTEXT" if resolved_prompt else "UNAVAILABLE")
                unavail_reason = (
                    "CODEX_OFFLINE_PAYLOAD_ENCRYPTED" if is_encrypted
                    else ("MIRROR_METADATA_CONFLICT" if mirror_conflict
                          else ("MIRROR_PROMPT_CONFLICT" if prompt_conflict
                                else ("UNCONFIRMED_PARENT_CHAIN" if foreign_mismatch else None)))
                )
                for r_idx, child_tid in enumerate(targets):
                    # Self-loop check on BOTH machine key AND pre-hash sanitized display ID (catches r + control chars! R4-P0-05)
                    is_self_loop = bool(
                        child_tid
                        and (
                            (verified_sid and child_tid == verified_sid)
                            or child_tid in agg.get("self_loop_receivers", set())
                        )
                    )
                    confirmed = bool((not mirror_conflict) and (not prompt_conflict) and sender_verified and child_tid and not is_self_loop)
                    events.append(build_event(
                        source_id=source_id,
                        provider="codex",
                        ingest_mode="manual_import",
                        integrity=integrity,
                        record_ordinal=ordinal,
                        event_id=make_stable_id(f"{source_id}:L{lineno}:collab:", m_call_key or str(ordinal), f":{r_idx}", max_len=200),
                        run_id=run_id_hint or meta["session_id"],
                        session_id=meta["session_id"],
                        project_id=meta["project_id"],
                        agent_id=meta["agent_id"],
                        turn_id=current_turn_id,
                        turn_occurrence_id=current_turn_occ_id,
                        raw_ts=raw_ts,
                        ev_type="subagent_dispatch",
                        payload={
                            "tool_call_id": ctrl_fields["raw_call_id_clean"],
                            "tool_name": tool_name,
                            "dispatch_prompt": resolved_prompt,
                            "dispatch_status": dispatch_status,
                            "source_locators": agg["locators"],
                        },
                        lineage={
                            "parent_run_id": run_id_hint or meta["session_id"],
                            "parent_agent_id": sole_sender if sender_verified else None,
                            "child_agent_id": child_tid if (not is_self_loop and not mirror_conflict and not prompt_conflict) else None,
                            "dispatch_id": ctrl_fields["raw_call_id_clean"],
                            "link_basis": "NATIVE_SPAWN_ENVELOPE" if confirmed else "UNRESOLVED",
                            "link_strength": "CONFIRMED" if confirmed else "UNRESOLVED",
                        },
                        line=lineno,
                        byte_offset=byte_offset,
                        verbatim_fields=["dispatch_prompt"] if prompt_verbatim else [],
                        encrypted_payload=is_encrypted,
                        unavailable_reason=unavail_reason,
                        extra_stats=rec_stats,
                        source_sha256=source_sha,
                    ))
                    ordinal += 1
            else:
                events.append(build_event(
                    source_id=source_id,
                    provider="codex",
                    ingest_mode="manual_import",
                    integrity=integrity,
                    record_ordinal=ordinal,
                    event_id=make_stable_id(f"{source_id}:L{lineno}:collab_op:", m_call_key or str(ordinal), "", max_len=200),
                    run_id=run_id_hint or meta["session_id"],
                    session_id=meta["session_id"],
                    project_id=meta["project_id"],
                    agent_id=meta["agent_id"],
                    turn_id=current_turn_id,
                    turn_occurrence_id=current_turn_occ_id,
                    raw_ts=raw_ts,
                    ev_type="tool_start",
                    payload={
                        "tool_call_id": ctrl_fields["raw_call_id_clean"],
                        "tool_name": "CONFLICTING_TOOL_MIRRORS" if tool_conflict else (tool_name or "collab"),
                        "conflicting_tools": sorted(all_tools) if tool_conflict else None,
                        "args": None if tool_conflict else nested_collab,
                        "source_locators": sorted(agg["locators"], key=lambda x: (x["line"], x["byte_offset"])),
                    },
                    line=lineno,
                    byte_offset=byte_offset,
                    encrypted_payload=is_encrypted,
                    unavailable_reason="MIRROR_TOOL_CONFLICT" if tool_conflict else ("MIRROR_METADATA_CONFLICT" if mirror_conflict else None),
                    extra_stats=rec_stats,
                    source_sha256=source_sha,
                ))
                ordinal += 1
            continue

        if rt == "response_item" and pt in ("function_call", "custom_tool_call"):
            name = ctrl_fields["raw_name"] or as_clean_str(pl.get("name")) or ""
            key = (turn_occ_seq, m_call_key)
            agg = call_agg.get(key, {"has_collab": False, "encrypted": raw_encrypted, "locators": [{"line": lineno, "byte_offset": byte_offset, "kind": "response_item"}], "fc_names": {name} if name else set(), "raw_prompt_hashes": set()})

            if m_call_key and (agg["has_collab"] or key in seen_calls_in_turn):
                if key not in tool_name_by_turn_call and name:
                    tool_name_by_turn_call[key] = name
                continue
            if m_call_key:
                seen_calls_in_turn.add(key)

            fc_names = set(agg.get("fc_names", set()))
            if name:
                fc_names.add(name)
            fc_missing_name = bool(agg.get("fc_missing_name", False)) or (not bool(name))
            # Order-independent mirror conflict: multiple tool names OR named + missing-name mirror on same call_id! (R6-P1-04)
            fc_tool_conflict = len(fc_names) > 1 or (len(fc_names) >= 1 and fc_missing_name)
            resolved_fc_name = "" if fc_tool_conflict else (next(iter(fc_names)) if len(fc_names) == 1 else "")
            if m_call_key:
                tool_name_by_turn_call[key] = "unknown" if (fc_tool_conflict or not resolved_fc_name) else resolved_fc_name

            fc_stats = SanitizeStats()
            fc_stats.merge_from(rec_stats)
            decoded_args = _decode_json_if_str(raw_pl.get("arguments"))
            is_encrypted = bool(agg["encrypted"]) or raw_encrypted or _has_encrypted_field(decoded_args)
            clean_args = sanitize_value(decoded_args, fc_stats)

            # Pure function_call mirror conflict (e.g. spawn_agent vs bash on same call_id) is 100% order-independent! (R5-P1-05)
            if fc_tool_conflict:
                events.append(build_event(
                    source_id=source_id,
                    provider="codex",
                    ingest_mode="manual_import",
                    integrity=integrity,
                    record_ordinal=ordinal,
                    event_id=make_stable_id(f"{source_id}:L{lineno}:tc:", m_call_key or str(ordinal), "", max_len=200),
                    run_id=run_id_hint or meta["session_id"],
                    session_id=meta["session_id"],
                    project_id=meta["project_id"],
                    agent_id=meta["agent_id"],
                    turn_id=current_turn_id,
                    turn_occurrence_id=current_turn_occ_id,
                    raw_ts=raw_ts,
                    ev_type="tool_start",
                    payload={
                        "tool_call_id": ctrl_fields["raw_call_id_clean"],
                        "tool_name": "CONFLICTING_TOOL_MIRRORS",
                        "conflicting_tools": sorted(fc_names),
                        "args": None,
                        "source_locators": sorted(agg["locators"], key=lambda x: (x["line"], x["byte_offset"])),
                    },
                    line=lineno,
                    byte_offset=byte_offset,
                    encrypted_payload=is_encrypted,
                    unavailable_reason="MIRROR_TOOL_CONFLICT",
                    extra_stats=fc_stats,
                    source_sha256=source_sha,
                ))
                ordinal += 1
                continue

            if resolved_fc_name == "spawn_agent":
                fc_prompt_conflict = len(agg.get("raw_prompt_hashes", set())) > 1 or len(agg.get("fc_prompts", set())) > 1
                raw_msg = decoded_args.get("message") if (isinstance(decoded_args, dict) and not is_hidden_token(decoded_args.get("type"))) else None
                prompt_txt = None if fc_prompt_conflict else (
                    next(iter(agg["fc_prompts"])) if len(agg.get("fc_prompts", set())) == 1
                    else (as_clean_str(clean_args.get("message")) if isinstance(clean_args, dict) else None)
                )
                prompt_verbatim = (
                    not fc_prompt_conflict
                    and isinstance(raw_msg, str)
                    and isinstance(prompt_txt, str)
                    and raw_msg == prompt_txt
                    and not is_encrypted
                    and not fc_stats.redacted
                    and not fc_stats.truncated
                )
                fc_nicks = agg.get("fc_nicknames", set())
                raw_nicks = agg.get("raw_nick_hashes", set())
                req_nick = None if (fc_prompt_conflict or len(raw_nicks) > 1 or len(fc_nicks) != 1) else next(iter(fc_nicks))
                dispatch_status = "PROVIDER_ENCRYPTED" if is_encrypted else ("PLAINTEXT" if prompt_txt else "UNAVAILABLE")
                fc_unavail = "CODEX_OFFLINE_PAYLOAD_ENCRYPTED" if is_encrypted else ("MIRROR_PROMPT_CONFLICT" if fc_prompt_conflict else None)
                events.append(build_event(
                    source_id=source_id,
                    provider="codex",
                    ingest_mode="manual_import",
                    integrity=integrity,
                    record_ordinal=ordinal,
                    event_id=make_stable_id(f"{source_id}:L{lineno}:spawn:", m_call_key or str(ordinal), "", max_len=200),
                    run_id=run_id_hint or meta["session_id"],
                    session_id=meta["session_id"],
                    project_id=meta["project_id"],
                    agent_id=meta["agent_id"],
                    turn_id=current_turn_id,
                    turn_occurrence_id=current_turn_occ_id,
                    raw_ts=raw_ts,
                    ev_type="subagent_dispatch",
                    payload={
                        "tool_call_id": ctrl_fields["raw_call_id_clean"],
                        "tool_name": name,
                        "dispatch_prompt": None if is_encrypted else prompt_txt,
                        "dispatch_status": dispatch_status,
                        "requested_nickname": req_nick,
                        "source_locators": agg["locators"],
                    },
                    lineage={
                        "parent_run_id": run_id_hint or meta["session_id"],
                        "parent_agent_id": None,
                        "child_agent_id": None,
                        "dispatch_id": ctrl_fields["raw_call_id_clean"],
                        "link_basis": "UNRESOLVED",
                        "link_strength": "UNRESOLVED",
                    },
                    line=lineno,
                    byte_offset=byte_offset,
                    verbatim_fields=["dispatch_prompt"] if prompt_verbatim else [],
                    encrypted_payload=is_encrypted,
                    unavailable_reason=fc_unavail,
                    extra_stats=fc_stats,
                    source_sha256=source_sha,
                ))
                ordinal += 1
            else:
                events.append(build_event(
                    source_id=source_id,
                    provider="codex",
                    ingest_mode="manual_import",
                    integrity=integrity,
                    record_ordinal=ordinal,
                    event_id=make_stable_id(f"{source_id}:L{lineno}:tc:", m_call_key or str(ordinal), "", max_len=200),
                    run_id=run_id_hint or meta["session_id"],
                    session_id=meta["session_id"],
                    project_id=meta["project_id"],
                    agent_id=meta["agent_id"],
                    turn_id=current_turn_id,
                    turn_occurrence_id=current_turn_occ_id,
                    raw_ts=raw_ts,
                    ev_type="tool_start",
                    payload={
                        "tool_call_id": ctrl_fields["raw_call_id_clean"],
                        "tool_name": name or None,
                        "args": clean_args,
                        "source_locators": agg["locators"],
                    },
                    line=lineno,
                    byte_offset=byte_offset,
                    encrypted_payload=is_encrypted,
                    extra_stats=fc_stats,
                    source_sha256=source_sha,
                ))
                ordinal += 1
            continue

        if rt == "response_item" and pt in ("function_call_output", "custom_tool_call_output"):
            out_stats = SanitizeStats()
            out_stats.merge_from(rec_stats)
            raw_out = raw_pl.get("output")
            if isinstance(raw_out, str):
                out_txt, out_verbatim = sanitize_field_str(raw_out, out_stats)
                out_structured = None
            else:
                out_txt = None
                out_verbatim = False
                out_structured = pl.get("output")

            # Use dedicated pre-truncation control fields so huge `output: [0]*2200` NEVER hides `is_error=True` or `exit_code=5`! (R3-P0-10)
            status_val = (ctrl_fields["raw_status"] or "").strip().lower()
            exit_code = ctrl_fields["raw_exit_code"]
            explicit_err_flag = ctrl_fields["raw_is_error"]

            has_err_evidence = (
                explicit_err_flag is True
                or status_val in ("failed", "error", "cancelled", "interrupted")
                or (exit_code is not None and exit_code != 0)
            )
            has_ok_evidence = (
                explicit_err_flag is False
                or status_val in ("completed", "ok", "success", "succeeded")
                or exit_code == 0
            )
            if has_err_evidence:
                is_err: bool | None = True
                verif = "UNVERIFIED"
            elif has_ok_evidence:
                is_err = False
                verif = "TOOL_REPORTED_OK"
            else:
                is_err = None
                verif = "UNVERIFIED"

            tr_payload: dict[str, Any] = {
                "tool_call_id": ctrl_fields["raw_call_id_clean"],
                "tool_name": tool_name_by_turn_call.get((turn_occ_seq, m_call_key), "unknown"),
                "is_error": is_err,
                "exit_code": exit_code,
                "result_text": out_txt,
            }
            if out_structured is not None:
                tr_payload["result_structured"] = out_structured

            events.append(build_event(
                source_id=source_id,
                provider="codex",
                ingest_mode="manual_import",
                integrity=integrity,
                record_ordinal=ordinal,
                event_id=make_stable_id(f"{source_id}:L{lineno}:tr:", m_call_key or str(ordinal), "", max_len=200),
                run_id=run_id_hint or meta["session_id"],
                session_id=meta["session_id"],
                project_id=meta["project_id"],
                agent_id=meta["agent_id"],
                turn_id=current_turn_id,
                turn_occurrence_id=current_turn_occ_id,
                raw_ts=raw_ts,
                ev_type="tool_end",
                payload=tr_payload,
                verification_status=verif,
                line=lineno,
                byte_offset=byte_offset,
                verbatim_fields=["result_text"] if out_verbatim else [],
                extra_stats=out_stats,
                source_sha256=source_sha,
            ))
            ordinal += 1
            continue

        events.append(build_event(
            source_id=source_id,
            provider="codex",
            ingest_mode="manual_import",
            integrity=integrity,
            record_ordinal=ordinal,
            event_id=f"{source_id}:L{lineno}:unk",
            run_id=run_id_hint or meta["session_id"],
            session_id=meta["session_id"],
            project_id=meta["project_id"],
            agent_id=meta["agent_id"],
            turn_id=current_turn_id,
            turn_occurrence_id=current_turn_occ_id,
            raw_ts=raw_ts,
            ev_type="unknown_event",
            payload={"raw_record_type": rt or None, "raw_payload_type": pt or None},
            line=lineno,
            byte_offset=byte_offset,
            extra_stats=rec_stats,
            source_sha256=source_sha,
        ))
        ordinal += 1

    return events, integrity, meta


def import_codex(root_jsonl: Path, child_paths: list[Path] | None = None) -> dict[str, Any]:
    """Single-snapshot order-independent import of Codex rollout JSONL + optional child rollouts (dedupes duplicate input paths! R5-P0-09 / R6-P0-08)."""
    root_path = Path(root_jsonl).expanduser().resolve()
    root_bytes, root_sha = read_file_snapshot(root_path)
    # Bundle-level canonical path deduplication BEFORE reading: each distinct physical file is read AT MOST ONCE! (R6-P0-08)
    seen_child_paths: set[Path] = set()
    unique_children: list[Path] = []
    for raw_cp in (child_paths or []):
        cp = Path(raw_cp).expanduser().resolve()
        if cp == root_path:
            raise ValueError(f"Duplicate input path: child matches root ({cp.name})")
        if cp in seen_child_paths:
            continue
        seen_child_paths.add(cp)
        unique_children.append(cp)
    child_snaps = [(cp, *read_file_snapshot(cp)) for cp in unique_children]
    sorted_children = sorted(child_snaps, key=lambda tup: (tup[2], tup[0].name))

    manifest = [
        {"role": "root", "name": root_path.name, "sha256": root_sha},
        *[{"role": "child", "name": cp.name, "sha256": c_sha} for cp, _, c_sha in sorted_children],
    ]
    bundle_sha = root_sha if not sorted_children else sha256_canonical(manifest)
    source_id = f"codex:{bundle_sha[:24]}"

    root_events, integrity, root_meta = _parse_codex_stream(
        root_bytes,
        source_id=source_id,
        run_id_hint="",
        start_ordinal=0,
        source_sha=root_sha,
    )
    run_id = root_meta["session_id"]
    verified_root_sid = root_meta["verified_native_session_id"] if root_meta["meta_valid"] else None
    all_events = list(root_events)
    ordinal = len(all_events)

    # Iterative cycle-free bundle lineage resolution so verified grandchildren linked to verified children are NOT dropped! (P1-07)
    child_metas: list[dict[str, Any]] = []
    for _, c_bytes, _ in sorted_children:
        c_rows, _, _ = iter_jsonl_bytes(c_bytes)
        child_metas.append(_inspect_all_codex_metas(c_rows))

    verified_bundle_sids: set[str] = {verified_root_sid} if verified_root_sid else set()
    valid_child_indices: set[int] = set()
    changed = True
    while changed and verified_bundle_sids:
        changed = False
        for idx0, c_meta in enumerate(child_metas):
            if idx0 in valid_child_indices:
                continue
            csid = c_meta["verified_session_id"]
            ptid = c_meta["verified_parent_thread_id"]
            if (
                c_meta["meta_valid"]
                and csid
                and csid not in verified_bundle_sids
                and ptid in verified_bundle_sids
            ):
                valid_child_indices.add(idx0)
                verified_bundle_sids.add(csid)
                changed = True

    for c_idx, ((cp, c_bytes, c_sha), c_meta) in enumerate(zip(sorted_children, child_metas), start=1):
        child_valid_link = (c_idx - 1) in valid_child_indices
        child_source_id = f"{source_id}:child:{c_idx}:{c_sha[:12]}"
        child_evs, c_int, _ = _parse_codex_stream(
            c_bytes,
            source_id=child_source_id,
            run_id_hint=run_id if child_valid_link else "",
            start_ordinal=ordinal,
            source_sha=c_sha,
            foreign_mismatch=not child_valid_link,
            is_child_file=True,
        )
        all_events.extend(child_evs)
        ordinal += len(child_evs)
        if c_int != "COMPLETE":
            integrity = "PARTIAL"

    return {
        "source_id": source_id,
        "run_id": run_id,
        "provider": "codex",
        "project_id": root_meta["project_id"],
        "project_key": root_meta["project_key"],
        "project_label": root_meta["project_label"],
        "project_source": root_meta["project_source"],
        "source_sha256": bundle_sha,
        "root_sha256": root_sha,
        "child_sha256s": {str(cp.resolve()): c_sha for cp, _, c_sha in sorted_children},
        "integrity": integrity,
        "events": all_events,
    }
