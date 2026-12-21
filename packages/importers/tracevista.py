"""Manual historical importer for TraceVista v1 `.agent-state.json` exports.

Hard epistemic, privacy & budget invariants:
- Explicit key-presence version check (rejects numeric 0, empty string, v1.garbage, v2) + container validation.
- Per-state AND per-branch independent budgets + paginated branch storage so 1000+ states AND 1000+ branches
  are preserved cleanly; ANY truncation in header, branches, or states downgrades bundle integrity to TRUNCATED!
- Strictly `source.provider = "tracevista"`, `epistemic.origin = "DERIVED_IMPORT"`, `byte_offset = None`.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .canonical import (
    SanitizeStats,
    as_clean_str,
    build_event,
    make_stable_id,
    read_file_snapshot,
    sanitize_identifier,
    sanitize_project_id,
    sanitize_value,
    sha256_canonical,
    worst_integrity,
)

_V1_VERSION_RE = re.compile(r"^(?:v?1(?:\.\d+){0,2}|tracevista\.v1)$", re.I)
_BRANCH_PAGE_MAX_ITEMS = 100
_BRANCH_PAGE_MAX_CHARS = 36000  # Well below MAX_TOTAL_CHARS=65536 so long branches NEVER trigger silent budget truncation! (R4-P1-04)


def _pack_branch_pages(branches: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Dynamically pack sanitized branches by BOTH item count and serialized char size (R4-P1-04)."""
    pages: list[list[dict[str, Any]]] = []
    cur_page: list[dict[str, Any]] = []
    cur_chars = 0
    for br in branches:
        br_chars = sum(len(str(k)) + len(str(v or "")) + 8 for k, v in br.items())
        if cur_page and (len(cur_page) >= _BRANCH_PAGE_MAX_ITEMS or cur_chars + br_chars > _BRANCH_PAGE_MAX_CHARS):
            pages.append(cur_page)
            cur_page = []
            cur_chars = 0
        cur_page.append(br)
        cur_chars += br_chars
    if cur_page:
        pages.append(cur_page)
    return pages


def _validate_tracevista_version(raw: dict[str, Any]) -> str:
    has_sv = "schema_version" in raw
    has_v = "version" in raw
    if not has_sv and not has_v:
        return "v1"
    ver = raw["schema_version"] if has_sv else raw["version"]
    if not isinstance(ver, str) or not _V1_VERSION_RE.fullmatch(ver.strip()):
        raise ValueError(f"Unsupported TraceVista export version (only strict v1 string supported): {ver!r}")
    return ver.strip()


def import_tracevista(state_json_path: Path) -> dict[str, Any]:
    path = Path(state_json_path).expanduser().resolve()
    raw_bytes, source_sha = read_file_snapshot(path)
    raw = json.loads(raw_bytes.decode("utf-8"))
    if not isinstance(raw, dict) or not raw:
        raise ValueError("Invalid TraceVista v1 export: root must be a non-empty JSON object")

    raw_states = raw.get("states")
    if not isinstance(raw_states, list):
        raise ValueError("Invalid TraceVista v1 export: required 'states' array is missing or not a list")
    for idx, item in enumerate(raw_states):
        if not isinstance(item, dict):
            raise ValueError(f"Invalid TraceVista v1 export: states[{idx}] must be a JSON object")

    raw_branches_in = raw.get("branches")
    if raw_branches_in is not None:
        if not isinstance(raw_branches_in, list):
            raise ValueError("Invalid TraceVista v1 export: 'branches' must be an array when present")
        for b_idx, br in enumerate(raw_branches_in):
            if not isinstance(br, dict):
                raise ValueError(f"Invalid TraceVista v1 export: branches[{b_idx}] must be a JSON object")

    provider_version = _validate_tracevista_version(raw)

    header_raw = {k: v for k, v in raw.items() if k not in ("states", "branches")}
    header_stats = SanitizeStats()
    clean_header = sanitize_value(header_raw, header_stats)
    if not isinstance(clean_header, dict):
        raise ValueError("Invalid TraceVista v1 export: header stripped by hidden-reasoning sanitizer")

    id_stats = SanitizeStats()
    run_id = (
        sanitize_identifier(clean_header.get("session_id"), id_stats)
        or sanitize_identifier(clean_header.get("id"), id_stats)
        or f"tv_{source_sha[:16]}"
    )
    project_id = sanitize_project_id(clean_header.get("project") or clean_header.get("repo"), id_stats)
    source_id = f"tracevista:{source_sha[:24]}"

    sanitized_branches: list[dict[str, Any]] = []
    truncated_items = 0
    for b_idx, br in enumerate(raw_branches_in or [], start=1):
        b_stats = SanitizeStats()
        clean_br = sanitize_value(br, b_stats)
        if b_stats.truncated:
            truncated_items += 1
        header_stats.merge_from(b_stats)
        if not isinstance(clean_br, dict):
            continue
        sanitized_branches.append({
            "id": as_clean_str(clean_br.get("id")) or f"branch_{b_idx}",
            "parent_state_id": as_clean_str(clean_br.get("parent_state_id") or clean_br.get("from")),
            "status": as_clean_str(clean_br.get("status")),
            "summary": as_clean_str(clean_br.get("summary") or clean_br.get("label")),
        })

    header_summary = as_clean_str(clean_header.get("summary")) or as_clean_str(clean_header.get("title"))

    prepared_states: list[tuple[int, dict[str, Any], SanitizeStats]] = []
    for idx, st in enumerate(raw_states, start=1):
        st_stats = SanitizeStats()
        clean_st = sanitize_value(st, st_stats)
        if st_stats.truncated:
            truncated_items += 1
        if isinstance(clean_st, dict):
            prepared_states.append((idx, clean_st, st_stats))
        else:
            header_stats.merge_from(st_stats)

    bundle_integrity = "TRUNCATED" if (header_stats.truncated or truncated_items > 0) else "COMPLETE"

    events: list[dict[str, Any]] = []
    ordinal = 0
    h_combined = SanitizeStats()
    h_combined.merge_from(header_stats)
    h_combined.merge_from(id_stats)

    # Dynamic budget-aware branch pagination: inline ONLY if ALL branches fit safely in a single page; otherwise paginate dynamically! (R4-P1-04)
    branch_pages = _pack_branch_pages(sanitized_branches)
    inline_branches = branch_pages[0] if len(branch_pages) == 1 else []
    paged_branches = branch_pages if len(branch_pages) > 1 else []

    header_ev = build_event(
        source_id=source_id,
        provider="tracevista",
        provider_version=provider_version,
        ingest_mode="manual_import",
        integrity=bundle_integrity,
        record_ordinal=ordinal,
        event_id=f"{source_id}:header",
        run_id=run_id,
        session_id=run_id,
        project_id=project_id,
        agent_id="root",
        raw_ts=clean_header.get("created_at") or clean_header.get("timestamp"),
        ev_type="session_start",
        payload={
            "text": header_summary,
            "branches": inline_branches,
            "branch_count": len(sanitized_branches),
            "branch_page_count": len(paged_branches),
            "state_count": len(prepared_states),
            "truncated_items": truncated_items,
        },
        epistemic_origin="DERIVED_IMPORT",
        verification_status="UNVERIFIED",
        line=None,
        byte_offset=None,
        verbatim_fields=[],
        unavailable_reason="TRACEVISTA_DERIVED_EXPORT_ONLY",
        extra_stats=h_combined,
        source_sha256=source_sha,
    )
    if header_ev["privacy"]["truncated"]:
        bundle_integrity = worst_integrity(bundle_integrity, "TRUNCATED")
        header_ev["source"]["integrity"] = bundle_integrity
    events.append(header_ev)
    ordinal += 1

    emitted_branch_total = len(header_ev["payload"].get("branches") or [])
    for page_idx, chunk in enumerate(paged_branches, start=1):
        b_ev = build_event(
            source_id=source_id,
            provider="tracevista",
            provider_version=provider_version,
            ingest_mode="manual_import",
            integrity=bundle_integrity,
            record_ordinal=ordinal,
            event_id=f"{source_id}:branches:p{page_idx}",
            run_id=run_id,
            session_id=run_id,
            project_id=project_id,
            agent_id="root",
            ev_type="unknown_event",
            payload={"tracevista_kind": "branch_page", "page": page_idx, "branches": chunk},
            epistemic_origin="DERIVED_IMPORT",
            verification_status="UNVERIFIED",
            line=None,
            byte_offset=None,
            verbatim_fields=[],
            unavailable_reason="TRACEVISTA_DERIVED_EXPORT_ONLY",
            source_sha256=source_sha,
        )
        emitted_branch_total += len(b_ev["payload"].get("branches") or [])
        if b_ev["privacy"]["truncated"]:
            bundle_integrity = worst_integrity(bundle_integrity, "TRUNCATED")
            b_ev["source"]["integrity"] = bundle_integrity
        events.append(b_ev)
        ordinal += 1

    if emitted_branch_total < len(sanitized_branches):
        truncated_items += len(sanitized_branches) - emitted_branch_total
        bundle_integrity = worst_integrity(bundle_integrity, "TRUNCATED")
        header_ev["payload"]["truncated_items"] = truncated_items
        header_ev["source"]["integrity"] = bundle_integrity
        header_ev["privacy"]["truncated"] = True
        header_ev["evidence"]["sanitized_payload_sha256"] = sha256_canonical(header_ev["payload"])

    for idx, clean_st, st_stats in prepared_states:
        raw_state_id = as_clean_str(clean_st.get("id")) or f"s{idx}"
        move = as_clean_str(clean_st.get("move"))
        summary = as_clean_str(clean_st.get("summary")) or as_clean_str(clean_st.get("title"))
        branch_id = as_clean_str(clean_st.get("branch_id") or clean_st.get("branch"))
        parent_state_id = as_clean_str(clean_st.get("parent_id") or clean_st.get("parent_state_id"))

        raw_quotes = clean_st.get("quotes") if isinstance(clean_st.get("quotes"), list) else []
        extracted_quotes: list[dict[str, Any]] = []
        for q in raw_quotes:
            if isinstance(q, str) and q.strip():
                extracted_quotes.append({"text": q, "speaker": None, "source_ref": None})
            elif isinstance(q, dict):
                qt = as_clean_str(q.get("text"))
                if qt and qt.strip():
                    extracted_quotes.append({
                        "text": qt,
                        "speaker": as_clean_str(q.get("speaker") or q.get("role")),
                        "source_ref": as_clean_str(q.get("source_ref") or q.get("anchor")),
                    })

        first_quote_txt = extracted_quotes[0]["text"] if extracted_quotes else None
        ev_integrity = "TRUNCATED" if st_stats.truncated else bundle_integrity

        st_ev = build_event(
            source_id=source_id,
            provider="tracevista",
            provider_version=provider_version,
            ingest_mode="manual_import",
            integrity=ev_integrity,
            record_ordinal=ordinal,
            event_id=make_stable_id(f"{source_id}:state:", raw_state_id, f":{idx}", max_len=200),
            run_id=run_id,
            session_id=run_id,
            project_id=project_id,
            agent_id="root",
            turn_id=raw_state_id,
            turn_occurrence_id=make_stable_id("tv:", raw_state_id, f":occ{idx}", max_len=128),
            raw_ts=clean_st.get("timestamp"),
            ev_type="interaction_start",
            payload={
                "text": summary,
                "prompt": first_quote_txt,
                "stop_reason": move,
                "state_id": raw_state_id,
                "branch_id": branch_id,
                "parent_state_id": parent_state_id,
                "quotes": extracted_quotes,
            },
            provenance={
                "channel": "imported_log",
                "actor": "unknown",
                "trust_level": "INFERRED",
                "is_machine_relay": False,
                "relay_reason": None,
            },
            epistemic_origin="DERIVED_IMPORT",
            verification_status="UNVERIFIED",
            line=None,
            byte_offset=None,
            verbatim_fields=[],
            unavailable_reason="TRACEVISTA_DERIVED_EXPORT_ONLY",
            extra_stats=st_stats,
            source_sha256=source_sha,
        )
        if st_ev["privacy"]["truncated"]:
            bundle_integrity = worst_integrity(bundle_integrity, "TRUNCATED")
            st_ev["source"]["integrity"] = bundle_integrity
        events.append(st_ev)
        ordinal += 1
        bundle_integrity = worst_integrity(bundle_integrity, ev_integrity)

    return {
        "source_id": source_id,
        "run_id": run_id,
        "provider": "tracevista",
        "project_id": project_id,
        "source_sha256": source_sha,
        "integrity": bundle_integrity,
        "events": events,
    }
