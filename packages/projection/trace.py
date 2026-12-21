"""Structured Trace projection, turn_occurrence_id indexing, and verbatim anchor verification.

Guarantees (PRC_V1_SPEC.md §2.1–§2.2, §3.1):
- Never keys turns by raw `turn_id` alone — strictly uses `identity.turn_occurrence_id`.
- Preserves duplicate `tool_call_id` results without overwriting earlier evidence.
- Single-field verbatim anchoring only (allowlisted string fields, zero cross-field concat, zero hidden reasoning).
- Produces serializable Spec §2.2 cross-surface navigation frames for lossless surface jumps.
"""
from __future__ import annotations

from typing import Any

from packages.importers.canonical import ALLOWLISTED_VERBATIM_FIELDS, is_hidden_token


def _has_hidden_reasoning(obj: Any, depth: int = 0) -> bool:
    if depth > 16:
        return True
    if isinstance(obj, dict):
        if is_hidden_token(obj.get("type")):
            return True
        for k, v in obj.items():
            if is_hidden_token(k) and v not in (None, "", [], {}):
                return True
            if _has_hidden_reasoning(v, depth + 1):
                return True
    elif isinstance(obj, list):
        return any(_has_hidden_reasoning(item, depth + 1) for item in obj)
    return False


def get_event_line(ev: dict[str, Any]) -> int | None:
    evidence = ev.get("evidence")
    if isinstance(evidence, dict) and isinstance(evidence.get("line"), int) and not isinstance(evidence.get("line"), bool):
        return evidence["line"]
    raw_line = ev.get("line")
    if isinstance(raw_line, int) and not isinstance(raw_line, bool):
        return raw_line
    return None


def get_event_field_text(ev: dict[str, Any], field: str) -> str | None:
    """Read an allowlisted single string field from either canonical `prc.events.v1` or flat Eval dict."""
    if field not in ALLOWLISTED_VERBATIM_FIELDS:
        return None
    payload = ev.get("payload")
    if isinstance(payload, dict):
        val = payload.get(field)
        if isinstance(val, str):
            return val
    top_val = ev.get(field)
    if isinstance(top_val, str):
        return top_val
    return None


def resolve_verbatim_anchor(
    events: list[dict[str, Any]],
    *,
    line: int | None,
    quote: str | None,
    field: str | None = None,
) -> dict[str, Any]:
    """Verify a single-field verbatim quote against canonical `prc.events.v1` or flat Eval events."""
    if not isinstance(line, int) or isinstance(line, bool) or line < 1:
        return {"valid": False, "reason": "INVALID_LINE"}
    if not isinstance(quote, str) or not quote.strip():
        return {"valid": False, "reason": "EMPTY_QUOTE"}
    if field is not None and field not in ALLOWLISTED_VERBATIM_FIELDS:
        return {"valid": False, "reason": "FIELD_NOT_ALLOWLISTED"}

    candidates = (field,) if field else tuple(sorted(ALLOWLISTED_VERBATIM_FIELDS))
    matched_any_line = False
    saw_ineligible = False
    saw_eligible = False
    for ev in events:
        if not isinstance(ev, dict):
            continue
        if get_event_line(ev) != line:
            continue
        matched_any_line = True
        if is_hidden_token(ev.get("type")) or _has_hidden_reasoning(ev):
            return {"valid": False, "reason": "HIDDEN_REASONING_FORBIDDEN"}
        evidence = ev.get("evidence") if isinstance(ev.get("evidence"), dict) else {}
        src = ev.get("source") if isinstance(ev.get("source"), dict) else {}
        ident = ev.get("identity") if isinstance(ev.get("identity"), dict) else {}
        is_canonical = isinstance(ev.get("evidence"), dict) or isinstance(ev.get("schema_version"), str)
        if is_canonical:
            # Canonical events MUST explicitly declare `evidence.verbatim_fields` (missing/empty fails closed! PR2-R2-P0-2)
            ev_verbatim: list[Any] | None = evidence.get("verbatim_fields") if isinstance(evidence.get("verbatim_fields"), list) else []
        else:
            # Legacy flat Eval fixtures without canonical `evidence` container
            ev_verbatim = None
        for k in candidates:
            if ev_verbatim is not None and k not in ev_verbatim:
                continue
            val = get_event_field_text(ev, k)
            if isinstance(val, str) and quote in val:
                return {
                    "valid": True,
                    "reason": None,
                    "event_id": ev.get("event_id"),
                    "source_id": evidence.get("source_id") or src.get("source_id"),
                    "line": line,
                    "byte_offset": evidence.get("byte_offset"),
                    "field": k,
                    "quote": quote,
                    "turn_occurrence_id": ident.get("turn_occurrence_id"),
                    "agent_id": ident.get("agent_id"),
                    "verbatim_field_declared": ev_verbatim is not None,
                }
        if ev_verbatim is not None and all(k not in ev_verbatim for k in candidates):
            saw_ineligible = True
        else:
            saw_eligible = True
    if not matched_any_line:
        return {"valid": False, "reason": "LINE_NOT_FOUND"}
    if saw_ineligible and not saw_eligible:
        return {"valid": False, "reason": "FIELD_NOT_VERBATIM_ELIGIBLE"}
    return {"valid": False, "reason": "QUOTE_NOT_FOUND_ON_LINE"}


def build_navigation_frame(
    *,
    source_id: str | None = None,
    run_id: str | None = None,
    event_id: str | None = None,
    turn_occurrence_id: str | None = None,
    stage_id: str | None = None,
    work_filter_mode: str = "all",
    agent_id: str | None = None,
    zoom: float = 1.0,
    pan_x: float = 0.0,
    pan_y: float = 0.0,
    selected_event_id: str | None = None,
    scroll_top: int = 0,
    evolve_tab: str = "pending",
    proposal_hash: str | None = None,
    drawer_open: bool = False,
) -> dict[str, Any]:
    """Serializable Spec §2.2 navigation frame preserving cross-surface context & viewport."""
    return {
        "source_id": source_id,
        "run_id": run_id,
        "event_id": event_id,
        "turn_occurrence_id": turn_occurrence_id,
        "work": {"stage_id": stage_id, "filter_mode": work_filter_mode},
        "agents": {"agent_id": agent_id, "zoom": zoom, "pan_x": pan_x, "pan_y": pan_y},
        "trace": {"selected_event_id": selected_event_id or event_id, "scroll_top": scroll_top},
        "evolve": {"tab": evolve_tab, "proposal_hash": proposal_hash, "drawer_open": drawer_open},
    }


def _primary_snippet(ev: dict[str, Any]) -> tuple[str | None, str]:
    for field in ("text", "dispatch_prompt", "prompt", "result_text"):
        val = get_event_field_text(ev, field)
        if val and val.strip():
            s = val.strip()
            return field, (s[:240] + "…" if len(s) > 240 else s)
    pl = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
    if ev.get("type") == "file_change":
        fp = pl.get("file_path") or ""
        op = pl.get("file_op") or "edit"
        lvl = pl.get("file_evidence_level") or "REQUESTED"
        return None, f"{op} {fp} [{lvl}]".strip()
    if ev.get("type") == "tool_start":
        tn = pl.get("tool_name") or "tool"
        args = pl.get("args") if isinstance(pl.get("args"), dict) else {}
        cmd = args.get("command") or args.get("cmd") or ""
        return None, f"{tn}: {str(cmd)[:180]}".strip(": ")
    return None, str(ev.get("type") or "unknown_event")


def project_trace(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Build structured Trace projection keyed strictly by `turn_occurrence_id` + tool chains."""
    turns_order: list[str] = []
    turns_map: dict[str, dict[str, Any]] = {}
    records: list[dict[str, Any]] = []
    tool_chains_by_id: dict[str, dict[str, Any]] = {}
    tool_chains_order: list[str] = []
    event_index: dict[str, int] = {}

    for idx, ev in enumerate(events):
        if not isinstance(ev, dict):
            continue
        if is_hidden_token(ev.get("type")):
            continue
        ident = ev.get("identity") if isinstance(ev.get("identity"), dict) else {}
        src = ev.get("source") if isinstance(ev.get("source"), dict) else {}
        evid = ev.get("evidence") if isinstance(ev.get("evidence"), dict) else {}
        priv = ev.get("privacy") if isinstance(ev.get("privacy"), dict) else {}
        epi = ev.get("epistemic") if isinstance(ev.get("epistemic"), dict) else {}
        timing = ev.get("timing") if isinstance(ev.get("timing"), dict) else {}
        pl = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}

        ev_id = str(ev.get("event_id") or f"ev_{idx}")
        ev_type = str(ev.get("type") or "unknown_event")
        agent_id = ident.get("agent_id") or "root"
        turn_occ = ident.get("turn_occurrence_id")
        turn_key = str(turn_occ) if isinstance(turn_occ, str) and turn_occ.strip() else f"unassigned:{agent_id}:ord_{ev.get('record_ordinal', idx)}"
        line = get_event_line(ev)
        snip_field, snippet = _primary_snippet(ev)
        verbatim_fields = evid.get("verbatim_fields") if isinstance(evid.get("verbatim_fields"), list) else []

        rec = {
            "event_id": ev_id,
            "record_ordinal": ev.get("record_ordinal", idx),
            "type": ev_type,
            "agent_id": agent_id,
            "turn_id": ident.get("turn_id"),
            "turn_occurrence_id": turn_occ,
            "turn_bucket_key": turn_key,
            "ts_utc": timing.get("ts_utc"),
            "ts_status": timing.get("ts_status"),
            "tool_call_id": pl.get("tool_call_id"),
            "tool_name": pl.get("tool_name"),
            "is_error": pl.get("is_error"),
            "exit_code": pl.get("exit_code"),
            "file_path": pl.get("file_path"),
            "file_op": pl.get("file_op"),
            "file_evidence_level": pl.get("file_evidence_level"),
            "snippet_field": snip_field,
            "snippet": snippet,
            "epistemic_origin": epi.get("origin"),
            "verification_status": epi.get("verification_status"),
            "privacy": {
                "redacted": bool(priv.get("redacted")),
                "truncated": bool(priv.get("truncated")),
                "encrypted_payload": bool(priv.get("encrypted_payload")),
                "unavailable_reason": priv.get("unavailable_reason"),
            },
            "evidence": {
                "source_id": evid.get("source_id") or src.get("source_id"),
                "line": line,
                "byte_offset": evid.get("byte_offset"),
                "verbatim_fields": list(verbatim_fields),
            },
        }
        event_index[ev_id] = len(records)
        records.append(rec)

        if turn_key not in turns_map:
            turns_order.append(turn_key)
            turns_map[turn_key] = {
                "turn_key": turn_key,
                "turn_occurrence_id": turn_occ,
                "turn_id": ident.get("turn_id"),
                "agent_id": agent_id,
                "event_ids": [],
                "tool_call_ids": [],
                "file_changes": [],
                "error_count": 0,
                "line_start": line,
                "line_end": line,
            }
        tb = turns_map[turn_key]
        tb["event_ids"].append(ev_id)
        if isinstance(line, int):
            if tb["line_start"] is None or line < tb["line_start"]:
                tb["line_start"] = line
            if tb["line_end"] is None or line > tb["line_end"]:
                tb["line_end"] = line
        if ev_type == "tool_end" and pl.get("is_error") is True:
            tb["error_count"] += 1
        if ev_type == "file_change":
            tb["file_changes"].append({
                "event_id": ev_id,
                "file_path": pl.get("file_path"),
                "file_op": pl.get("file_op"),
                "file_evidence_level": pl.get("file_evidence_level"),
                "line": line,
            })

        tcid = pl.get("tool_call_id")
        if isinstance(tcid, str) and tcid.strip() and ev_type in ("tool_start", "tool_end", "file_change", "subagent_dispatch", "subagent_result"):
            # Scope tool chains strictly by (agent_id, turn_bucket_key, tool_call_id) so distinct occurrences never merge! (PR2-P1-1)
            chain_key = f"{agent_id}::{turn_key}::{tcid}"
            if chain_key not in tool_chains_by_id:
                tool_chains_order.append(chain_key)
                tool_chains_by_id[chain_key] = {
                    "chain_key": chain_key,
                    "agent_id": agent_id,
                    "tool_call_id": tcid,
                    "tool_name": pl.get("tool_name"),
                    "turn_occurrence_id": turn_occ,
                    "starts": [],
                    "results": [],
                    "file_changes": [],
                }
            ch = tool_chains_by_id[chain_key]
            if not ch["tool_name"] and pl.get("tool_name"):
                ch["tool_name"] = pl.get("tool_name")
            if tcid not in tb["tool_call_ids"]:
                tb["tool_call_ids"].append(tcid)
            if ev_type in ("tool_start", "subagent_dispatch"):
                ch["starts"].append({"event_id": ev_id, "line": line, "type": ev_type})
            elif ev_type in ("tool_end", "subagent_result"):
                # Retain EVERY duplicate call_id result without overwriting! (Spec §3.1 #12)
                ch["results"].append({
                    "event_id": ev_id,
                    "line": line,
                    "type": ev_type,
                    "is_error": pl.get("is_error"),
                    "exit_code": pl.get("exit_code"),
                })
            elif ev_type == "file_change":
                ch["file_changes"].append({
                    "event_id": ev_id,
                    "line": line,
                    "file_path": pl.get("file_path"),
                    "file_op": pl.get("file_op"),
                    "file_evidence_level": pl.get("file_evidence_level"),
                })

    return {
        "schema_version": "prc.trace_projection.v1",
        "record_count": len(records),
        "turn_count": len(turns_order),
        "turns": [turns_map[k] for k in turns_order],
        "tool_chains": [tool_chains_by_id[k] for k in tool_chains_order],
        "records": records,
        "event_index": event_index,
    }
