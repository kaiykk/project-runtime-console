"""Manual historical importer for Claude Code JSONL (+ optional subagents/*.jsonl bundle).

Architecture (Two-Phase Cycle-Free Order-Independent Graph):
- Whole-record pre-sanitization (`sanitize_raw_record`) BEFORE dispatch.
- Separate subagent_id vs tool_use.id namespaces (when explicit subagent_id=K is given, NEVER bind file D!).
- Rejects self-loops (K -> K) and non-root-reachable cycles (BFS reachability from "root" required for CONFIRMED!).
- Substantive evidence gate: hidden-thinking-only assistant messages (`text=None`) do NOT count as substantive
  evidence and NEVER suppress `import_gap` (R3-P0-07).
- Sanitized agent_id / child_agent_id (never re-injects raw credential-bearing filenames in Phase 2! R3-P0-02).
- Exact single-field verbatim eligibility (no .strip() mutation! R3-P1-09).
"""
from __future__ import annotations

from collections import Counter, deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .canonical import (
    SanitizeStats,
    as_clean_str,
    as_strict_bool,
    build_event,
    is_hidden_token,
    iter_jsonl_bytes,
    machine_identity_key,
    make_stable_id,
    read_file_snapshot,
    sanitize_identifier,
    sanitize_project_id,
    sanitize_raw_record,
    sha256_canonical,
)
from .project_identity import resolve_project_identity

# Unforgeable per-FILE graph node key: (is_true_root, file_index).
# True root is (True, 0); every external child file has its own unique (False, s_idx) so TWO different files
# declaring the same `agentId` NEVER merge into the same reachability node! (R5-P0-06 / R6-P0-06)
_GraphNode = tuple[bool, int]
_ROOT_GRAPH_NODE: _GraphNode = (True, 0)


@dataclass
class _DispatchRecord:
    dispatch_key: str
    explicit_sub_id: str | None
    dispatch_id: str | None
    parent_agent_id: str
    parent_source_id: str
    parent_source_sha: str
    parent_session_id: str
    line: int
    byte_offset: int
    prompt: str | None
    parent_node: _GraphNode = _ROOT_GRAPH_NODE


def _extract_claude_text_and_tools(
    raw_content: Any,
    clean_content: Any,
    rec_stats: SanitizeStats,
) -> tuple[str, list[str], bool, list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract from pre-sanitized content WITHOUT mutating single-field whitespace via .strip() (R3-P1-09)."""
    if isinstance(raw_content, str) and isinstance(clean_content, str):
        non_empty = bool(clean_content.strip())
        unmodified = (clean_content == raw_content) and (not rec_stats.redacted) and (not rec_stats.truncated) and (rec_stats.omitted_hidden_reasoning == 0)
        return (clean_content if non_empty else ""), ([clean_content] if non_empty else []), bool(non_empty and unmodified), [], []
    if not isinstance(clean_content, list):
        return "", [], False, [], []

    texts: list[str] = []
    tool_uses: list[dict[str, Any]] = []
    tool_results: list[dict[str, Any]] = []
    raw_parts = raw_content if isinstance(raw_content, list) else []
    raw_tool_uses = [p for p in raw_parts if isinstance(p, dict) and as_clean_str(p.get("type")) == "tool_use"]
    raw_tool_results = [p for p in raw_parts if isinstance(p, dict) and as_clean_str(p.get("type")) == "tool_result"]
    tu_seen = 0
    tr_seen = 0
    for part in clean_content:
        if not isinstance(part, dict):
            continue
        pt = as_clean_str(part.get("type")) or ""
        if is_hidden_token(pt):
            continue
        if pt == "text" and isinstance(part.get("text"), str) and part["text"].strip():
            texts.append(part["text"])
        elif pt == "tool_use":
            raw_tu = raw_tool_uses[tu_seen] if tu_seen < len(raw_tool_uses) else {}
            tu_seen += 1
            raw_tu_in_cand = raw_tu.get("input")
            raw_tu_in = (
                raw_tu_in_cand
                if (isinstance(raw_tu_in_cand, dict) and not is_hidden_token(raw_tu_in_cand.get("type")))
                else {}
            )
            tool_uses.append({
                "id": as_clean_str(part.get("id")) or "",
                "raw_id": as_clean_str(raw_tu.get("id")) or "",
                "name": as_clean_str(part.get("name")) or "",
                "input": part.get("input"),
                "raw_prompt": raw_tu_in.get("prompt") if isinstance(raw_tu_in.get("prompt"), str) else None,
                "raw_subagent_id": raw_tu_in.get("subagent_id") if isinstance(raw_tu_in.get("subagent_id"), str) else None,
            })
        elif pt == "tool_result":
            raw_tr = raw_tool_results[tr_seen] if tr_seen < len(raw_tool_results) else {}
            tr_seen += 1
            raw_rc = raw_tr.get("content")
            rc = part.get("content")
            if isinstance(rc, str):
                r_segs = [rc] if rc else []
                r_single = (
                    isinstance(raw_rc, str)
                    and bool(rc)
                    and rc == raw_rc
                    and (not rec_stats.redacted)
                    and (not rec_stats.truncated)
                    and (rec_stats.omitted_hidden_reasoning == 0)
                )
                r_txt = rc
            elif isinstance(rc, list):
                r_segs = [
                    x["text"]
                    for x in rc
                    if isinstance(x, dict) and x.get("type") == "text" and isinstance(x.get("text"), str) and x["text"]
                ]
                raw_r_segs = (
                    [
                        x.get("text")
                        for x in raw_rc
                        if isinstance(x, dict) and x.get("type") == "text" and isinstance(x.get("text"), str) and x.get("text")
                    ]
                    if isinstance(raw_rc, list)
                    else []
                )
                r_single = (
                    len(r_segs) == 1
                    and len(raw_r_segs) == 1
                    and r_segs[0] == raw_r_segs[0]
                    and (not rec_stats.redacted)
                    and (not rec_stats.truncated)
                    and (rec_stats.omitted_hidden_reasoning == 0)
                )
                r_txt = "\n".join(r_segs)
            else:
                r_segs = []
                r_single = False
                r_txt = ""
            raw_err = part.get("is_error") if "is_error" in part else None
            tool_results.append({
                "tool_use_id": as_clean_str(part.get("tool_use_id")) or "",
                "is_error": as_strict_bool(raw_err),
                "result_text": r_txt,
                "result_segments": r_segs,
                "verbatim_ok": r_single,
            })

    if len(texts) == 1:
        raw_text_parts = (
            [p.get("text") for p in raw_content if isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str) and p.get("text").strip()]
            if isinstance(raw_content, list)
            else []
        )
        verbatim_ok = (
            len(raw_text_parts) == 1
            and texts[0] == raw_text_parts[0]
            and (not rec_stats.redacted)
            and (not rec_stats.truncated)
            and (rec_stats.omitted_hidden_reasoning == 0)
        )
        return texts[0], texts, verbatim_ok, tool_uses, tool_results

    joined = "\n".join(texts)
    return (joined if joined.strip() else ""), texts, False, tool_uses, tool_results


def _inspect_claude_stream(
    raw_bytes: bytes,
    *,
    source_id: str,
    run_id: str,
    default_agent_id: str,
    source_sha: str,
) -> dict[str, Any]:
    rows, integrity, _ = iter_jsonl_bytes(raw_bytes)
    events: list[dict[str, Any]] = []
    ordinal = 0
    turn_occ = 0
    project_id: str | None = None
    project_ident: dict[str, Any] = {
        "project_key": "UNSCOPED",
        "project_label": None,
        "project_source": "unscoped",
        "is_unscoped": True,
    }
    session_id = f"cc_{source_sha[:16]}"
    tool_name_by_id: dict[str, str] = {}
    dispatches: list[_DispatchRecord] = []
    declared_agent_ids: set[str] = set()
    substantive_count = 0

    for lineno, byte_offset, raw_rec in rows:
        # Extract raw declared agentId BEFORE budget sanitization so `pad: [0]*2200` CANNOT hide `agentId="root"` and control chars never alias! (R6-P0-06 / R9)
        pre_id_stats = SanitizeStats()
        if isinstance(raw_rec, dict) and not is_hidden_token(raw_rec.get("type")):
            for key in ("agentId", "subagentId", "agent_id"):
                raw_av = as_clean_str(raw_rec.get(key))
                if raw_av and raw_av.strip():
                    clean_aid = machine_identity_key(raw_av, pre_id_stats)
                    if clean_aid:
                        declared_agent_ids.add(clean_aid)

        raw_cwd_pre = as_clean_str(raw_rec.get("cwd")) if isinstance(raw_rec, dict) else None
        if raw_cwd_pre and project_ident["is_unscoped"]:
            project_ident = resolve_project_identity(raw_cwd=raw_cwd_pre)
            project_id = project_ident["project_label"] or sanitize_project_id(raw_cwd_pre, pre_id_stats)

        clean_rec, rec_stats = sanitize_raw_record(raw_rec)
        if clean_rec is None:
            continue

        for key in ("agentId", "subagentId", "agent_id"):
            av = as_clean_str(clean_rec.get(key))
            if av and av.strip():
                clean_aid = machine_identity_key(av, rec_stats)
                if clean_aid:
                    declared_agent_ids.add(clean_aid)

        rec_sid = as_clean_str(clean_rec.get("sessionId"))
        if rec_sid and rec_sid.strip():
            session_id = sanitize_identifier(rec_sid.strip(), rec_stats) or session_id
        rec_cwd = as_clean_str(clean_rec.get("cwd"))
        if rec_cwd and project_id is None:
            project_id = sanitize_project_id(rec_cwd, rec_stats)

        raw_ts = clean_rec.get("timestamp")
        rec_type = as_clean_str(clean_rec.get("type")) or ""
        raw_msg = raw_rec.get("message") if isinstance(raw_rec.get("message"), dict) else {}
        msg = clean_rec.get("message") if isinstance(clean_rec.get("message"), dict) else None
        if isinstance(raw_rec.get("message"), dict) and msg is None:
            continue

        msg_dict = msg or {}
        role = as_clean_str(msg_dict.get("role")) or rec_type
        text, text_segs, verbatim_ok, tool_uses, tool_results = _extract_claude_text_and_tools(
            raw_msg.get("content"),
            msg_dict.get("content"),
            rec_stats,
        )

        emitted_for_line = False

        if role == "user":
            if tool_results:
                for tr_idx, tr in enumerate(tool_results):
                    call_id = tr["tool_use_id"]
                    t_name = tool_name_by_id.get(call_id, "unknown")
                    is_err = tr["is_error"]
                    verif = "TOOL_REPORTED_OK" if is_err is False else "UNVERIFIED"
                    tr_payload: dict[str, Any] = {
                        "tool_call_id": call_id or None,
                        "tool_name": t_name,
                        "is_error": is_err,
                        "result_text": tr["result_text"] or None,
                    }
                    if len(tr["result_segments"]) > 1:
                        tr_payload["result_segments"] = tr["result_segments"]
                    events.append(build_event(
                        source_id=source_id,
                        provider="claude_code",
                        ingest_mode="manual_import",
                        integrity=integrity,
                        record_ordinal=ordinal,
                        event_id=make_stable_id(f"{source_id}:L{lineno}:tr{tr_idx}:", call_id or str(ordinal), "", max_len=200),
                        run_id=run_id,
                        session_id=session_id,
                        project_id=project_id,
                        agent_id=default_agent_id,
                        turn_id=str(turn_occ) if turn_occ else None,
                        turn_occurrence_id=f"t{turn_occ}:occ{turn_occ}" if turn_occ else None,
                        raw_ts=raw_ts,
                        ev_type="tool_end",
                        payload=tr_payload,
                        epistemic_origin="NATIVE_OBSERVED",
                        verification_status=verif,
                        line=lineno,
                        byte_offset=byte_offset,
                        verbatim_fields=["result_text"] if (tr["verbatim_ok"] and tr["result_text"]) else [],
                        extra_stats=rec_stats,
                        source_sha256=source_sha,
                    ))
                    ordinal += 1
                    # Hidden-only or empty tool_result without observable result_text MUST NOT count as substantive child evidence! (R4-P0-06)
                    if tr["result_text"] and tr["result_text"].strip():
                        substantive_count += 1
                    emitted_for_line = True
            if text:
                turn_occ += 1
                is_meta = bool(clean_rec.get("isMeta")) or bool(clean_rec.get("isSidechain"))
                u_payload: dict[str, Any] = {"text": text}
                if len(text_segs) > 1:
                    u_payload["text_segments"] = text_segs
                events.append(build_event(
                    source_id=source_id,
                    provider="claude_code",
                    ingest_mode="manual_import",
                    integrity=integrity,
                    record_ordinal=ordinal,
                    event_id=f"{source_id}:L{lineno}:u{turn_occ}",
                    run_id=run_id,
                    session_id=session_id,
                    project_id=project_id,
                    agent_id=default_agent_id,
                    turn_id=str(turn_occ),
                    turn_occurrence_id=f"t{turn_occ}:occ{turn_occ}",
                    raw_ts=raw_ts,
                    ev_type="user_input",
                    payload=u_payload,
                    provenance={
                        "channel": "imported_log",
                        "actor": "system" if is_meta else "human",
                        "trust_level": "OBSERVED_RUNTIME",
                        "is_machine_relay": is_meta,
                        "relay_reason": "claude_sidechain_or_meta" if is_meta else None,
                    },
                    epistemic_origin="NATIVE_OBSERVED",
                    verification_status="NOT_APPLICABLE",
                    line=lineno,
                    byte_offset=byte_offset,
                    verbatim_fields=["text"] if verbatim_ok else [],
                    extra_stats=rec_stats,
                    source_sha256=source_sha,
                ))
                ordinal += 1
                substantive_count += 1
                emitted_for_line = True
        elif role == "assistant":
            clean_stop = as_clean_str(msg_dict.get("stop_reason"))
            if text or rec_stats.omitted_hidden_reasoning > 0:
                a_payload: dict[str, Any] = {"text": text or None, "stop_reason": clean_stop}
                if len(text_segs) > 1:
                    a_payload["text_segments"] = text_segs
                events.append(build_event(
                    source_id=source_id,
                    provider="claude_code",
                    ingest_mode="manual_import",
                    integrity=integrity,
                    record_ordinal=ordinal,
                    event_id=f"{source_id}:L{lineno}:a{ordinal}",
                    run_id=run_id,
                    session_id=session_id,
                    project_id=project_id,
                    agent_id=default_agent_id,
                    turn_id=str(turn_occ) if turn_occ else None,
                    turn_occurrence_id=f"t{turn_occ}:occ{turn_occ}" if turn_occ else None,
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
                # Hidden-thinking-only assistant_message (text=None) MUST NOT count as substantive child evidence! (R3-P0-07)
                if text:
                    substantive_count += 1
                emitted_for_line = True
            for tu_idx, tu in enumerate(tool_uses):
                raw_cid = as_clean_str(tu.get("raw_id")) or tu["id"]
                cid = (machine_identity_key(raw_cid, rec_stats) or "") if raw_cid and raw_cid.strip() else ""
                t_name = tu["name"]
                if cid:
                    tool_name_by_id[cid] = t_name
                tu_input = tu.get("input") if isinstance(tu.get("input"), dict) else {}
                is_sub = t_name in ("Task", "Agent")
                if is_sub:
                    prompt_txt = as_clean_str(tu_input.get("prompt"))
                    # Extract explicit subagent_id from RAW non-hidden input BEFORE budget truncation & hash control-char variants! (R9)
                    explicit_sub_raw = tu.get("raw_subagent_id") or as_clean_str(tu_input.get("subagent_id"))
                    explicit_sub_id = (
                        machine_identity_key(explicit_sub_raw, rec_stats)
                        if (isinstance(explicit_sub_raw, str) and explicit_sub_raw.strip())
                        else None
                    )
                    has_explicit_call_id = bool(cid)
                    d_key = f"{source_id}:L{lineno}:sub{tu_idx}:{cid or ordinal}"
                    dispatches.append(_DispatchRecord(
                        dispatch_key=d_key,
                        explicit_sub_id=explicit_sub_id,
                        dispatch_id=cid or None,
                        parent_agent_id=default_agent_id,
                        parent_source_id=source_id,
                        parent_source_sha=source_sha,
                        parent_session_id=session_id,
                        line=lineno,
                        byte_offset=byte_offset,
                        prompt=prompt_txt,
                    ))
                    raw_prompt = tu.get("raw_prompt")
                    prompt_verbatim = bool(
                        prompt_txt
                        and isinstance(raw_prompt, str)
                        and prompt_txt == raw_prompt
                        and not rec_stats.redacted
                        and not rec_stats.truncated
                        and rec_stats.omitted_hidden_reasoning == 0
                    )
                    events.append(build_event(
                        source_id=source_id,
                        provider="claude_code",
                        ingest_mode="manual_import",
                        integrity=integrity,
                        record_ordinal=ordinal,
                        event_id=make_stable_id(f"{source_id}:L{lineno}:sub{tu_idx}:", cid or str(ordinal), "", max_len=200),
                        run_id=run_id,
                        session_id=session_id,
                        project_id=project_id,
                        agent_id=default_agent_id,
                        turn_id=str(turn_occ) if turn_occ else None,
                        turn_occurrence_id=f"t{turn_occ}:occ{turn_occ}" if turn_occ else None,
                        raw_ts=raw_ts,
                        ev_type="subagent_dispatch",
                        payload={
                            "tool_call_id": cid or None,
                            "tool_name": t_name,
                            "dispatch_prompt": prompt_txt,
                            "dispatch_status": "PLAINTEXT" if prompt_txt else "UNAVAILABLE",
                        },
                        lineage={
                            "parent_run_id": run_id,
                            "parent_agent_id": default_agent_id,
                            "child_agent_id": explicit_sub_id,
                            "dispatch_id": cid or None,
                            "link_basis": "EXPLICIT_TOOL_CALL_ID" if has_explicit_call_id else "UNRESOLVED",
                            "link_strength": "PROVISIONAL" if has_explicit_call_id else "UNRESOLVED",
                        },
                        epistemic_origin="NATIVE_OBSERVED",
                        verification_status="NOT_APPLICABLE",
                        line=lineno,
                        byte_offset=byte_offset,
                        verbatim_fields=["dispatch_prompt"] if prompt_verbatim else [],
                        extra_stats=SanitizeStats(
                            redacted=rec_stats.redacted,
                            truncated=rec_stats.truncated,
                            omitted_hidden_reasoning=rec_stats.omitted_hidden_reasoning,
                        ),
                        source_sha256=source_sha,
                    ))
                    ordinal += 1
                    substantive_count += 1
                    emitted_for_line = True
                else:
                    events.append(build_event(
                        source_id=source_id,
                        provider="claude_code",
                        ingest_mode="manual_import",
                        integrity=integrity,
                        record_ordinal=ordinal,
                        event_id=make_stable_id(f"{source_id}:L{lineno}:tc{tu_idx}:", cid or str(ordinal), "", max_len=200),
                        run_id=run_id,
                        session_id=session_id,
                        project_id=project_id,
                        agent_id=default_agent_id,
                        turn_id=str(turn_occ) if turn_occ else None,
                        turn_occurrence_id=f"t{turn_occ}:occ{turn_occ}" if turn_occ else None,
                        raw_ts=raw_ts,
                        ev_type="tool_start",
                        payload={"tool_call_id": cid or None, "tool_name": t_name or None, "args": tu.get("input")},
                        epistemic_origin="NATIVE_OBSERVED",
                        verification_status="NOT_APPLICABLE",
                        line=lineno,
                        byte_offset=byte_offset,
                        extra_stats=SanitizeStats(
                            redacted=rec_stats.redacted,
                            truncated=rec_stats.truncated,
                            omitted_hidden_reasoning=rec_stats.omitted_hidden_reasoning,
                        ),
                        source_sha256=source_sha,
                    ))
                    ordinal += 1
                    # Empty {"type":"tool_use"} with no tool_name MUST NOT count as substantive child evidence! (R4-P0-06)
                    if t_name:
                        substantive_count += 1
                    emitted_for_line = True
                    if t_name in ("Write", "Edit"):
                        fp = as_clean_str(tu_input.get("file_path")) or as_clean_str(tu_input.get("path"))
                        if fp:
                            events.append(build_event(
                                source_id=source_id,
                                provider="claude_code",
                                ingest_mode="manual_import",
                                integrity=integrity,
                                record_ordinal=ordinal,
                                event_id=make_stable_id(f"{source_id}:L{lineno}:fc{tu_idx}:", cid or str(ordinal), "", max_len=200),
                                run_id=run_id,
                                session_id=session_id,
                                project_id=project_id,
                                agent_id=default_agent_id,
                                turn_id=str(turn_occ) if turn_occ else None,
                                turn_occurrence_id=f"t{turn_occ}:occ{turn_occ}" if turn_occ else None,
                                raw_ts=raw_ts,
                                ev_type="file_change",
                                payload={
                                    "tool_call_id": cid or None,
                                    "tool_name": t_name,
                                    "file_path": fp,
                                    "file_op": "write" if t_name == "Write" else "edit",
                                    "file_evidence_level": "REQUESTED",
                                },
                                epistemic_origin="NATIVE_OBSERVED",
                                verification_status="UNVERIFIED",
                                line=lineno,
                                byte_offset=byte_offset,
                                source_sha256=source_sha,
                            ))
                            ordinal += 1

        if not emitted_for_line:
            events.append(build_event(
                source_id=source_id,
                provider="claude_code",
                ingest_mode="manual_import",
                integrity=integrity,
                record_ordinal=ordinal,
                event_id=f"{source_id}:L{lineno}:unk",
                run_id=run_id,
                session_id=session_id,
                project_id=project_id,
                agent_id=default_agent_id,
                turn_id=str(turn_occ) if turn_occ else None,
                turn_occurrence_id=f"t{turn_occ}:occ{turn_occ}" if turn_occ else None,
                raw_ts=raw_ts,
                ev_type="unknown_event",
                payload={"raw_record_type": rec_type or None, "role": role or None},
                epistemic_origin="NATIVE_OBSERVED",
                verification_status="NOT_APPLICABLE",
                line=lineno,
                byte_offset=byte_offset,
                extra_stats=rec_stats,
                source_sha256=source_sha,
            ))
            ordinal += 1

    return {
        "source_id": source_id,
        "source_sha": source_sha,
        "integrity": integrity,
        "project_id": project_id,
        "project_key": project_ident["project_key"],
        "project_label": project_ident["project_label"],
        "project_source": project_ident["project_source"],
        "session_id": session_id,
        "declared_agent_ids": declared_agent_ids,
        "substantive_count": substantive_count,
        "events": events,
        "dispatches": dispatches,
    }


def import_claude_code(root_jsonl: Path, subagent_paths: list[Path] | None = None) -> dict[str, Any]:
    """Single-snapshot two-phase cycle-free order-independent import of Claude Code root JSONL + optional subagent JSONL files."""
    root_path = Path(root_jsonl).expanduser().resolve()
    root_bytes, root_sha = read_file_snapshot(root_path)
    # Bundle-level canonical path deduplication BEFORE reading: each distinct physical file is read AT MOST ONCE! (R6-P0-08)
    seen_sub_paths: set[Path] = set()
    unique_subs: list[Path] = []
    for raw_sp in (subagent_paths or []):
        sp = Path(raw_sp).expanduser().resolve()
        if sp == root_path:
            raise ValueError(f"Duplicate input path: subagent matches root ({sp.name})")
        if sp in seen_sub_paths:
            continue
        seen_sub_paths.add(sp)
        unique_subs.append(sp)
    sub_snaps = [(sp, *read_file_snapshot(sp)) for sp in unique_subs]
    sorted_subs = sorted(sub_snaps, key=lambda tup: (tup[2], tup[0].name))

    manifest = [
        {"role": "root", "name": root_path.name, "sha256": root_sha},
        *[{"role": "child", "name": sp.name, "sha256": s_sha} for sp, _, s_sha in sorted_subs],
    ]
    bundle_sha = root_sha if not sorted_subs else sha256_canonical(manifest)
    source_id = f"claude_code:{bundle_sha[:24]}"
    run_id = f"cc_{root_sha[:16]}"

    root_parsed = _inspect_claude_stream(
        root_bytes,
        source_id=source_id,
        run_id=run_id,
        default_agent_id="root",
        source_sha=root_sha,
    )
    root_run_id = root_parsed["session_id"]
    for ev in root_parsed["events"]:
        ev["identity"]["run_id"] = root_run_id
        if ev["lineage"] is None:
            ev["lineage"] = {"parent_run_id": None, "parent_agent_id": None, "child_agent_id": None, "dispatch_id": None, "link_basis": "NONE", "link_strength": "NONE"}
        elif ev["lineage"].get("parent_run_id") == run_id:
            ev["lineage"]["parent_run_id"] = root_run_id

    for d in root_parsed["dispatches"]:
        d.parent_node = _ROOT_GRAPH_NODE
        d.parent_agent_id = "root"

    parsed_children: list[dict[str, Any]] = []
    for s_idx, (sp, sub_bytes, sub_sha) in enumerate(sorted_subs, start=1):
        fn_stats = SanitizeStats()
        safe_stem = sanitize_identifier(sp.stem.removeprefix("agent-"), fn_stats) or f"sub_{sub_sha[:12]}"
        safe_full_stem = sanitize_identifier(sp.stem, fn_stats) or safe_stem
        child_source_id = f"{source_id}:sub:{s_idx}:{sub_sha[:12]}"
        p_child = _inspect_claude_stream(
            sub_bytes,
            source_id=child_source_id,
            run_id=root_run_id,
            default_agent_id=safe_stem,
            source_sha=sub_sha,
        )
        p_child["stem_key"] = safe_stem
        p_child["full_stem"] = safe_full_stem
        p_child["fn_redacted"] = fn_stats.redacted
        decl_ids = p_child["declared_agent_ids"]
        forged_root = any(a.strip().lower() == "root" for a in decl_ids) or safe_stem.strip().lower() == "root"
        internal_conflict = len(decl_ids) > 1 or forged_root
        single_decl = next(iter(decl_ids)) if (len(decl_ids) == 1 and not forged_root) else None
        p_child["internal_conflict"] = internal_conflict
        p_child["forged_root"] = forged_root
        p_child["single_declared_id"] = single_decl
        p_child["resolved_agent_id"] = (f"forged_root_{sub_sha[:8]}" if forged_root else (single_decl or safe_stem))
        # Unique per-file unforgeable graph node (False, s_idx): conflicting file X NEVER merges with legitimate file K! (R6-P0-06)
        p_child["graph_node"] = (False, s_idx)
        for d in p_child["dispatches"]:
            d.parent_node = p_child["graph_node"]
            d.parent_agent_id = p_child["resolved_agent_id"]
        parsed_children.append(p_child)

    # Exclude dispatches originating from identity-conflicted children from corroborating downstream nodes! (R5-P0-06)
    all_dispatches: list[_DispatchRecord] = list(root_parsed["dispatches"])
    for p_child in parsed_children:
        if not p_child["internal_conflict"]:
            all_dispatches.extend(p_child["dispatches"])

    # Separate namespaces: dispatches WITH explicit subagent_id ONLY match by subagent_id;
    # dispatches WITHOUT explicit subagent_id match ONLY by tool_use.id! (R3-P0-07)
    target_key_counts: Counter[str] = Counter()
    dispatches_by_sub_id: dict[str, list[_DispatchRecord]] = {}
    dispatches_by_call_id_no_sub: dict[str, list[_DispatchRecord]] = {}
    for d in all_dispatches:
        if d.explicit_sub_id:
            target_key_counts[d.explicit_sub_id] += 1
            dispatches_by_sub_id.setdefault(d.explicit_sub_id, []).append(d)
        elif d.dispatch_id:
            target_key_counts[d.dispatch_id] += 1
            dispatches_by_call_id_no_sub.setdefault(d.dispatch_id, []).append(d)

    candidate_matches: list[tuple[dict[str, Any], _DispatchRecord | None, str | None]] = []
    dispatch_claim_counts: Counter[str] = Counter()

    for p_child in parsed_children:
        single_decl = p_child["single_declared_id"]
        stem_key = p_child["stem_key"]
        full_stem = p_child["full_stem"]
        child_aid = p_child["resolved_agent_id"]

        def lookup_unique(key: str | None) -> _DispatchRecord | None:
            if not key:
                return None
            cands = dispatches_by_sub_id.get(key) or dispatches_by_call_id_no_sub.get(key) or []
            return cands[0] if len(cands) == 1 else None

        if p_child["internal_conflict"]:
            reason = "FORGED_ROOT_AGENT_ID" if p_child.get("forged_root") else "CLAUDE_SUBAGENT_IDENTITY_CONFLICT"
            candidate_matches.append((p_child, None, reason))
            continue

        stem_disp = lookup_unique(stem_key) or lookup_unique(full_stem)
        decl_disp = lookup_unique(single_decl)
        if single_decl and stem_disp:
            expected_target = stem_disp.explicit_sub_id or stem_disp.dispatch_id
            if single_decl != expected_target:
                candidate_matches.append((p_child, None, "CLAUDE_SUBAGENT_IDENTITY_CONFLICT"))
                continue

        claimed_key = single_decl or stem_key
        if claimed_key and target_key_counts.get(claimed_key, 0) > 1:
            candidate_matches.append((p_child, None, "AMBIGUOUS_DUPLICATE_DISPATCH_TARGET"))
            continue

        matched_disp = decl_disp or stem_disp
        if matched_disp is not None and matched_disp.dispatch_id:
            # Reject self-dispatch loop (K -> K)! (R3-P0-07 / R5-P0-06)
            if matched_disp.parent_node == p_child["graph_node"]:
                candidate_matches.append((p_child, None, "SELF_DISPATCH_CYCLE"))
                continue
            dispatch_claim_counts[matched_disp.dispatch_key] += 1
            candidate_matches.append((p_child, matched_disp, None))
        else:
            candidate_matches.append((p_child, None, None))

    # Cycle & root-reachability check over unforgeable tagged tuple nodes (True,"root") -> (False, child_aid)! (R5-P0-06)
    adj: dict[_GraphNode, list[_GraphNode]] = {}
    for p_child, matched_disp, conflict_reason in candidate_matches:
        if (
            matched_disp is not None
            and conflict_reason is None
            and dispatch_claim_counts[matched_disp.dispatch_key] == 1
            and p_child["substantive_count"] > 0
        ):
            adj.setdefault(matched_disp.parent_node, []).append(p_child["graph_node"])

    reachable_from_root: set[_GraphNode] = {_ROOT_GRAPH_NODE}
    q: deque[_GraphNode] = deque([_ROOT_GRAPH_NODE])
    while q:
        cur = q.popleft()
        for nxt in adj.get(cur, []):
            if nxt not in reachable_from_root:
                reachable_from_root.add(nxt)
                q.append(nxt)

    bundle_integrity = root_parsed["integrity"]
    matched_dispatch_keys: set[str] = set()
    non_substantive_dispatch_keys: set[str] = set()
    all_events: list[dict[str, Any]] = list(root_parsed["events"])
    ordinal = len(all_events)

    for p_child, matched_disp, conflict_reason in candidate_matches:
        child_aid = p_child["resolved_agent_id"]
        is_unique_match = (
            matched_disp is not None
            and dispatch_claim_counts[matched_disp.dispatch_key] == 1
            and conflict_reason is None
        )
        if p_child["substantive_count"] == 0:
            bundle_integrity = "PARTIAL"
            if is_unique_match and matched_disp is not None:
                non_substantive_dispatch_keys.add(matched_disp.dispatch_key)
            for ev in p_child["events"]:
                ev["record_ordinal"] = ordinal
                ev["identity"]["agent_id"] = child_aid
                ev["lineage"] = {
                    "parent_run_id": root_run_id,
                    "parent_agent_id": None,
                    "child_agent_id": child_aid,
                    "dispatch_id": None,
                    "link_basis": "UNRESOLVED",
                    "link_strength": "UNRESOLVED",
                }
                if p_child["fn_redacted"]:
                    ev["privacy"]["redacted"] = True
                all_events.append(ev)
                ordinal += 1
            continue

        if is_unique_match and matched_disp is not None and p_child["graph_node"] in reachable_from_root:
            matched_dispatch_keys.add(matched_disp.dispatch_key)
            child_lineage = {
                "parent_run_id": root_run_id,
                "parent_agent_id": matched_disp.parent_agent_id,
                "child_agent_id": child_aid,
                "dispatch_id": matched_disp.dispatch_id,
                "link_basis": "EXPLICIT_TOOL_CALL_ID",
                "link_strength": "CONFIRMED",
            }
            unavail = None
        else:
            child_lineage = {
                "parent_run_id": root_run_id,
                "parent_agent_id": None,
                "child_agent_id": child_aid,
                "dispatch_id": None,
                "link_basis": "UNRESOLVED",
                "link_strength": "UNRESOLVED",
            }
            unavail = (
                conflict_reason
                or ("UNREACHABLE_DISPATCH_CYCLE" if (is_unique_match and p_child["graph_node"] not in reachable_from_root)
                    else ("DUPLICATE_CHILD_FILE_FOR_DISPATCH" if matched_disp is not None else None))
            )

        for ev in p_child["events"]:
            ev["record_ordinal"] = ordinal
            ev["identity"]["agent_id"] = child_aid
            if ev["type"] != "subagent_dispatch":
                ev["lineage"] = dict(child_lineage)
            else:
                ev["lineage"]["parent_agent_id"] = child_aid
            if p_child["fn_redacted"]:
                ev["privacy"]["redacted"] = True
            if unavail and ev["privacy"]["unavailable_reason"] is None:
                ev["privacy"]["unavailable_reason"] = unavail
            all_events.append(ev)
            ordinal += 1

        if p_child["integrity"] != "COMPLETE":
            bundle_integrity = "PARTIAL"

    for d in all_dispatches:
        if d.dispatch_key in matched_dispatch_keys:
            continue
        is_empty = d.dispatch_key in non_substantive_dispatch_keys
        has_disp_id = bool(d.dispatch_id)
        reason = "EMPTY_OR_CORRUPT_CLAUDE_SUBAGENT_FILE" if is_empty else "MISSING_CLAUDE_SUBAGENT_FILE"
        gap_agent = d.explicit_sub_id or d.dispatch_id or f"unresolved_L{d.line}"
        all_events.append(build_event(
            source_id=d.parent_source_id,
            provider="claude_code",
            ingest_mode="manual_import",
            integrity="PARTIAL",
            record_ordinal=ordinal,
            event_id=make_stable_id(f"{d.parent_source_id}:gap:", d.dispatch_key, "", max_len=200),
            run_id=root_run_id,
            session_id=d.parent_session_id,
            project_id=root_parsed["project_id"],
            agent_id=gap_agent,
            ev_type="import_gap",
            payload={
                "dispatch_status": "UNAVAILABLE",
                "text": f"Unavailable subagent transcript for dispatch {d.dispatch_id or gap_agent}",
            },
            lineage={
                "parent_run_id": root_run_id,
                "parent_agent_id": d.parent_agent_id,
                "child_agent_id": d.explicit_sub_id,
                "dispatch_id": d.dispatch_id,
                "link_basis": "EXPLICIT_TOOL_CALL_ID" if has_disp_id else "UNRESOLVED",
                "link_strength": "PROVISIONAL" if has_disp_id else "UNRESOLVED",
            },
            epistemic_origin="NATIVE_OBSERVED",
            verification_status="NOT_APPLICABLE",
            line=d.line,
            byte_offset=d.byte_offset,
            unavailable_reason=reason,
            source_sha256=d.parent_source_sha,
        ))
        ordinal += 1
        bundle_integrity = "PARTIAL"

    return {
        "source_id": source_id,
        "run_id": root_run_id,
        "provider": "claude_code",
        "project_id": root_parsed["project_id"],
        "project_key": root_parsed["project_key"],
        "project_label": root_parsed["project_label"],
        "project_source": root_parsed["project_source"],
        "source_sha256": bundle_sha,
        "root_sha256": root_sha,
        "child_sha256s": {str(sp.resolve()): sub_sha for sp, _, sub_sha in sorted_subs},
        "integrity": bundle_integrity,
        "events": all_events,
    }
