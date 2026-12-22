"""Agents spatial delegation map & 4-stage forensic inspector projection (PRC v1/v2).

Strict epistemic guarantees (PRC_V1_SPEC.md §2.1, §5.3 + Direction 2 R08 / R11):
- `authorization_boundary` (`read_only | write_scoped | unknown`) is derived in L1 STRICTLY
  from explicit structured capability/sandbox metadata on `subagent_dispatch` or `session_start`
  (NEVER from arbitrary `tool_start`/`tool_end` args and NEVER from NL regex guessing).
- Missing or encrypted dispatches (`PROVIDER_ENCRYPTED`, `UNAVAILABLE`, empty prompt) are
  ALWAYS forced into `UNCLASSIFIED` (`must_be_unclassified=True`) even when semantic grouping is enabled.
- Native child identity conflicts (`SELF_PARENT_THREAD_LOOP`, `CONFLICTING_SESSION_META`,
  `FOREIGN_PARENT_THREAD_MISMATCH`) NEVER get upgraded back to `CONFIRMED` by parent dispatch records,
  and a single child's `native_child_thread_id` + `agent_path_alias` unify onto ONE agent card.
- `last_cmd_exit` records ONLY real integer exit codes (never fabricates `1` from `is_error=True`).
- Negation-aware self-report matching prevents `"not verified"` / `"未验证"` false positives.
- `outcome.verified_outcome` is NEVER promoted to True solely from an agent's self-report.
- Single-agent runs keep native `agents=[]` honest while populating `single_agent_inspector`.
"""
from __future__ import annotations

import re
from typing import Any, Callable

from packages.importers.canonical import is_hidden_token
from .trace import get_event_line

VALID_AUTH_BOUNDARIES = frozenset({"read_only", "write_scoped", "unknown"})
VALID_DERIVED_ROLES = frozenset({"RESEARCH_EVIDENCE", "IMPLEMENTATION", "REVIEW_ACCEPTANCE", "UNCLASSIFIED"})

_SELF_REPORT_OK_MARKERS = (
    "fixed", "verified", "all pass", "all tests pass", "completed", "resolved",
    "已修复", "全部通过", "已完成", "验证通过", "已解决",
)

# Negation contexts that MUST NOT match positive self-report markers (P1-06)
_EN_NEGATION_PREFIX_RE = re.compile(
    r"(?:not|never|no|un|isn't|aren't|wasn't|weren't|haven't|hasn't|didn't|cannot|can't|couldn't|"
    r"unable to|failed to|fail to|yet to|still not|not yet)\s+$",
    re.I,
)
_ZH_NEGATION_PREFIX_RE = re.compile(
    r"(?:未|没|没有|尚未|还没|还未|并未|不能|无法|未能|并未|不曾|不是)\s*$"
)

_ZONE_LABELS = {
    "RESEARCH_EVIDENCE": "研究与证据收集 (DERIVED)",
    "IMPLEMENTATION": "实现与代码写入 (DERIVED)",
    "REVIEW_ACCEPTANCE": "独立审阅与验收 (DERIVED)",
    "UNSPECIFIED_PLAINTEXT": "明文派发待语义归类 (DERIVED)",
    "UNCLASSIFIED": "未归类 · 缺少明文派发依据 (UNCLASSIFIED)",
}

_CONFLICT_UNAVAIL_REASONS = frozenset({
    "SELF_PARENT_THREAD_LOOP",
    "CONFLICTING_SESSION_META",
    "FOREIGN_PARENT_THREAD_MISMATCH",
    "MISSING_CHILD_NATIVE_SESSION_ID",
    "MISSING_CHILD_PARENT_THREAD_ID",
    "MIRROR_METADATA_CONFLICT",
    "MIRROR_PROMPT_CONFLICT",
    "UNCONFIRMED_PARENT_CHAIN",
})


def _extract_structured_auth_boundary(obj: dict[str, Any] | None, *, allow_nested_args: bool = False) -> str | None:
    """Extract authorization boundary ONLY from explicit structured capability/sandbox metadata.

    Only `subagent_dispatch` (with `allow_nested_args=True`) and `session_start` policy envelopes
    may supply `authorization_boundary`/`sandbox_mode` — never generic tool_start/tool_end args (P1-06).
    """
    if not isinstance(obj, dict):
        return None
    for key in ("authorization_boundary", "sandbox_mode"):
        val = obj.get(key)
        if isinstance(val, str):
            norm = val.strip().lower().replace("-", "_")
            if norm in ("read_only", "readonly"):
                return "read_only"
            if norm in ("write_scoped", "workspace_write", "read_write", "write"):
                return "write_scoped"
            if norm == "unknown":
                return "unknown"
    if allow_nested_args:
        nested = obj.get("args")
        if isinstance(nested, dict):
            return _extract_structured_auth_boundary(nested, allow_nested_args=False)
    return None


def _extract_declared_role(obj: dict[str, Any] | None, *, allow_nested_args: bool = False) -> str | None:
    if not isinstance(obj, dict):
        return None
    val = obj.get("declared_role")
    if isinstance(val, str) and val.strip() in VALID_DERIVED_ROLES and val.strip() != "UNCLASSIFIED":
        return val.strip()
    if allow_nested_args:
        nested = obj.get("args")
        if isinstance(nested, dict):
            return _extract_declared_role(nested, allow_nested_args=False)
    return None


_OBSERVED_WRITE_LEVELS = frozenset({"TOOL_REPORTED_OK", "FS_OBSERVED", "VERIFIED"})
_FS_VERIFIED_WRITE_LEVELS = frozenset({"FS_OBSERVED", "VERIFIED"})


def _count_observed_writes(file_changes: list[dict[str, Any]]) -> int:
    """Count only observed/reported writes, excluding failed or `REQUESTED`-only attempts (PR2-P1-3)."""
    return sum(
        1 for fc in file_changes
        if str(fc.get("file_evidence_level") or "") in _OBSERVED_WRITE_LEVELS
    )


def _count_fs_verified_writes(file_changes: list[dict[str, Any]]) -> int:
    return sum(
        1 for fc in file_changes
        if str(fc.get("file_evidence_level") or "") in _FS_VERIFIED_WRITE_LEVELS
    )


def _has_affirmative_self_report(msg: str | None) -> bool:
    """Negation-aware check so `'not verified'` / `'unverified'` / `'未通过'` never trigger false positives (P1-06)."""
    if not isinstance(msg, str) or not msg.strip():
        return False
    low = msg.lower()
    for marker in _SELF_REPORT_OK_MARKERS:
        is_ascii = marker.isascii()
        start = 0
        while True:
            idx = low.find(marker, start)
            if idx == -1:
                break
            start = idx + len(marker)
            # Word-boundary guard for ASCII markers so "unverified" or "prefixed" never matches "verified"/"fixed"!
            if is_ascii:
                if idx > 0 and (low[idx - 1].isalnum() or low[idx - 1] == "_"):
                    continue
                end_idx = idx + len(marker)
                if end_idx < len(low) and (low[end_idx].isalnum() or low[end_idx] == "_"):
                    continue
                before = low[max(0, idx - 24) : idx]
                if _EN_NEGATION_PREFIX_RE.search(before):
                    continue
            else:
                before_zh = msg[max(0, idx - 6) : idx]
                if _ZH_NEGATION_PREFIX_RE.search(before_zh):
                    continue
            return True
    return False


def _compute_deviation(
    *,
    auth_boundary: str,
    observed_writes: int,
    last_agent_message: str | None,
    last_cmd_exit: int | None,
    last_cmd_is_error: bool | None = None,
) -> str:
    if auth_boundary == "read_only" and observed_writes > 0:
        return "UNAUTHORIZED_WRITE"
    has_non_zero_exit = isinstance(last_cmd_exit, int) and not isinstance(last_cmd_exit, bool) and last_cmd_exit != 0
    has_failed_cmd = has_non_zero_exit or (last_cmd_is_error is True)
    if has_failed_cmd and _has_affirmative_self_report(last_agent_message):
        return "SELF_REPORT_CONTRADICTS_EXIT"
    return "NONE"


def _build_single_agent_inspector(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Spec §2.1: 4-stage inspector for single-agent runs while keeping `agents=[]` honest."""
    first_request: dict[str, Any] | None = None
    auth_boundary = "unknown"
    commands = 0
    failed_commands = 0
    file_changes: list[dict[str, Any]] = []
    last_msg: dict[str, Any] | None = None
    last_cmd_exit: int | None = None
    last_cmd_is_error: bool | None = None
    aborted = False
    trace_event_ids: list[str] = []
    turn_occs: list[str] = []

    for idx, ev in enumerate(events):
        if not isinstance(ev, dict) or is_hidden_token(ev.get("type")):
            continue
        ev_type = str(ev.get("type") or "")
        pl = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
        ident = ev.get("identity") if isinstance(ev.get("identity"), dict) else {}
        line = get_event_line(ev)
        ev_id = str(ev.get("event_id") or f"ev_{idx}")
        trace_event_ids.append(ev_id)
        t_occ = ident.get("turn_occurrence_id")
        if isinstance(t_occ, str) and t_occ and t_occ not in turn_occs:
            turn_occs.append(t_occ)

        if ev_type in ("session_start", "subagent_dispatch"):
            found_auth = _extract_structured_auth_boundary(pl, allow_nested_args=(ev_type == "subagent_dispatch"))
            if found_auth and auth_boundary == "unknown":
                auth_boundary = found_auth

        if ev_type == "user_input" and first_request is None:
            txt = pl.get("text")
            if isinstance(txt, str) and txt.strip():
                first_request = {"event_id": ev_id, "line": line, "text": txt.strip()}
        elif ev_type == "tool_end":
            commands += 1
            if pl.get("is_error") is True:
                failed_commands += 1
                last_cmd_is_error = True
            elif pl.get("is_error") is False:
                last_cmd_is_error = False
            ec = pl.get("exit_code")
            if isinstance(ec, int) and not isinstance(ec, bool):
                last_cmd_exit = ec
                last_cmd_is_error = (ec != 0) if pl.get("is_error") is None else last_cmd_is_error
            elif pl.get("is_error") is not None:
                # Never fabricate integer exit_code=1 when raw tool_end omitted exit_code! (P1-06)
                last_cmd_exit = None
        elif ev_type == "file_change":
            file_changes.append({
                "event_id": ev_id,
                "line": line,
                "file_path": pl.get("file_path"),
                "file_op": pl.get("file_op"),
                "file_evidence_level": pl.get("file_evidence_level"),
            })
        elif ev_type == "assistant_message":
            txt = pl.get("text")
            if isinstance(txt, str) and txt.strip():
                last_msg = {"event_id": ev_id, "line": line, "text": txt.strip()}
        elif ev_type == "agent_settled" and pl.get("aborted") is True:
            aborted = True

    obs_writes = _count_observed_writes(file_changes)
    fs_writes = _count_fs_verified_writes(file_changes)
    deviation = _compute_deviation(
        auth_boundary=auth_boundary,
        observed_writes=obs_writes,
        last_agent_message=last_msg["text"] if last_msg else None,
        last_cmd_exit=last_cmd_exit,
        last_cmd_is_error=last_cmd_is_error,
    )
    return {
        "stage_01_request_and_constraints": {
            "request": first_request,
            "authorization_boundary": auth_boundary,
        },
        "stage_02_observed_actions": {
            "commands": commands,
            "tool_results_count": commands,
            "failed_commands": failed_commands,
            "file_changes_count": len(file_changes),
            "observed_writes_count": obs_writes,
            "fs_verified_writes_count": fs_writes,
            "file_changes": file_changes,
            "last_cmd_exit": last_cmd_exit,
            "last_cmd_is_error": last_cmd_is_error,
            "exit_code_observed": isinstance(last_cmd_exit, int) and not isinstance(last_cmd_exit, bool),
        },
        "stage_03_last_message": {
            "message": last_msg,
            "aborted": aborted,
            "verified_outcome": False,
            "epistemic_notice": "AGENT_SELF_REPORT != VERIFIED_OUTCOME",
        },
        "stage_04_trace_evidence": {
            "event_count": len(trace_event_ids),
            "event_ids": trace_event_ids[:200],
            "turn_occurrence_ids": turn_occs,
        },
        "deviation": deviation,
        "deviation_status": "DEVIATION_DETECTED" if deviation != "NONE" else "NO_DETERMINISTIC_DEVIATION",
    }


def project_agents(
    events: list[dict[str, Any]],
    *,
    semantic_runner: Callable[[list[dict[str, Any]]], list[dict[str, Any]]] | None = None,
    allow_remote_cli: bool = False,
) -> dict[str, Any]:
    """Build multi-agent spatial map & 4-stage inspector (or honest single-agent view)."""
    # Pre-pass: unify Codex `native_child_thread_id` <-> `agent_path_alias` so ONE child never duplicates into two cards! (P1-07)
    alias_to_canonical: dict[str, str] = {}
    for ev in events:
        if not isinstance(ev, dict) or is_hidden_token(ev.get("type")):
            continue
        if ev.get("type") != "session_start":
            continue
        ident = ev.get("identity") if isinstance(ev.get("identity"), dict) else {}
        pl = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
        aid = str(ident.get("agent_id") or "root")
        if aid == "root":
            continue
        native_tid = pl.get("native_child_thread_id")
        if isinstance(native_tid, str) and native_tid.strip() and native_tid != aid:
            alias_to_canonical[native_tid.strip()] = aid
        ap_alias = pl.get("agent_path_alias")
        if isinstance(ap_alias, str) and ap_alias.strip() and ap_alias != aid:
            alias_to_canonical[ap_alias.strip()] = aid

    def _canon_child_id(raw_id: Any) -> str | None:
        if not isinstance(raw_id, str) or not raw_id.strip():
            return None
        s = raw_id.strip()
        if s == "root":
            return "root"
        return alias_to_canonical.get(s, s)

    dispatches_by_child: dict[str, dict[str, Any]] = {}
    dispatches_by_id: dict[str, dict[str, Any]] = {}
    gap_dispatch_ids: set[str] = set()
    child_buckets: dict[str, dict[str, Any]] = {}
    child_order: list[str] = []

    def _ensure_child(aid: str) -> dict[str, Any]:
        cid = _canon_child_id(aid) or aid
        if cid not in child_buckets:
            child_order.append(cid)
            child_buckets[cid] = {
                "agent_id": cid,
                "parent_agent_id": None,
                "dispatch_id": None,
                "link_basis": "UNRESOLVED",
                "link_strength": "UNRESOLVED",
                "has_native_conflict": False,
                "native_conflict_reason": None,
                "dispatch_present": False,
                "dispatch_readable": False,
                "dispatch_status": "UNAVAILABLE",
                "dispatch_prompt": None,
                "dispatch_encrypted_or_gap": False,
                "dispatch_unavailable_reason": None,
                "declared_role": None,
                "authorization_boundary": "unknown",
                "commands": 0,
                "failed_commands": 0,
                "file_changes": [],
                "observed_messages": [],
                "last_agent_message": None,
                "last_agent_message_line": None,
                "last_agent_message_event_id": None,
                "last_cmd_exit": None,
                "last_cmd_is_error": None,
                "aborted": False,
                "event_ids": [],
                "turn_occurrence_ids": [],
                "line_start": None,
                "line_end": None,
                "dispatch_event_id": None,
                "dispatch_line": None,
            }
        return child_buckets[cid]

    for idx, ev in enumerate(events):
        if not isinstance(ev, dict) or is_hidden_token(ev.get("type")):
            continue
        ev_type = str(ev.get("type") or "")
        ident = ev.get("identity") if isinstance(ev.get("identity"), dict) else {}
        pl = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
        lin = ev.get("lineage") if isinstance(ev.get("lineage"), dict) else {}
        priv = ev.get("privacy") if isinstance(ev.get("privacy"), dict) else {}
        line = get_event_line(ev)
        ev_id = str(ev.get("event_id") or f"ev_{idx}")
        agent_id = _canon_child_id(ident.get("agent_id")) or "root"

        if ev_type == "subagent_dispatch":
            did = lin.get("dispatch_id") or pl.get("tool_call_id")
            cid = _canon_child_id(lin.get("child_agent_id"))
            is_enc = priv.get("encrypted_payload") is True
            unav_reason = str(priv.get("unavailable_reason") or "").upper()
            if is_enc or unav_reason in ("PROVIDER_ENCRYPTED", "UNAVAILABLE", "MISSING_SUBAGENT", "MISSING_DISPATCH_TEXT", "CODEX_OFFLINE_PAYLOAD_ENCRYPTED"):
                raw_status = "PROVIDER_ENCRYPTED" if (is_enc or "ENCRYPTED" in unav_reason) else "UNAVAILABLE"
                prompt_txt = None
            else:
                raw_status = str(pl.get("dispatch_status") or "UNAVAILABLE")
                prompt_txt = pl.get("dispatch_prompt") if isinstance(pl.get("dispatch_prompt"), str) and pl["dispatch_prompt"].strip() else None
                if prompt_txt and raw_status not in ("PROVIDER_ENCRYPTED", "UNAVAILABLE"):
                    raw_status = "PLAINTEXT"
                elif raw_status == "PLAINTEXT" and not prompt_txt:
                    raw_status = "UNAVAILABLE"
            d_rec = {
                "dispatch_id": did,
                "parent_agent_id": lin.get("parent_agent_id") or agent_id,
                "child_agent_id": cid,
                "link_basis": lin.get("link_basis") or "UNRESOLVED",
                "link_strength": lin.get("link_strength") or "UNRESOLVED",
                "dispatch_status": raw_status,
                "dispatch_prompt": prompt_txt,
                "dispatch_encrypted_or_gap": raw_status in ("PROVIDER_ENCRYPTED", "UNAVAILABLE"),
                "dispatch_unavailable_reason": unav_reason or None,
                "authorization_boundary": _extract_structured_auth_boundary(pl, allow_nested_args=True) or "unknown",
                "declared_role": _extract_declared_role(pl, allow_nested_args=True),
                "dispatch_event_id": ev_id,
                "dispatch_line": line,
            }
            if isinstance(did, str) and did:
                dispatches_by_id[did] = d_rec
            if isinstance(cid, str) and cid and cid != "root":
                dispatches_by_child[cid] = d_rec
                _ensure_child(cid)
            continue

        if ev_type == "import_gap":
            gap_did = lin.get("dispatch_id") or pl.get("dispatch_id")
            if isinstance(gap_did, str) and gap_did:
                gap_dispatch_ids.add(gap_did)
            gap_cid = _canon_child_id(lin.get("child_agent_id")) or (agent_id if agent_id != "root" else None)
            if isinstance(gap_cid, str) and gap_cid and gap_cid != "root":
                cb_gap = _ensure_child(gap_cid)
                cb_gap["dispatch_encrypted_or_gap"] = True
                cb_gap["dispatch_status"] = "UNAVAILABLE"
                cb_gap["event_ids"].append(ev_id)
            continue

        if agent_id != "root":
            cb = _ensure_child(agent_id)
            cb["event_ids"].append(ev_id)
            if isinstance(line, int):
                if cb["line_start"] is None or line < cb["line_start"]:
                    cb["line_start"] = line
                if cb["line_end"] is None or line > cb["line_end"]:
                    cb["line_end"] = line
            t_occ = ident.get("turn_occurrence_id")
            if isinstance(t_occ, str) and t_occ and t_occ not in cb["turn_occurrence_ids"]:
                cb["turn_occurrence_ids"].append(t_occ)
            if ev_type == "session_start":
                unav = str(priv.get("unavailable_reason") or "").upper()
                if unav in _CONFLICT_UNAVAIL_REASONS or (lin and lin.get("link_strength") == "UNRESOLVED" and unav):
                    cb["has_native_conflict"] = True
                    cb["native_conflict_reason"] = unav or str(pl.get("meta_conflict_detail") or "NATIVE_CONFLICT")
            if lin:
                if lin.get("parent_agent_id") and not cb["parent_agent_id"]:
                    cb["parent_agent_id"] = lin.get("parent_agent_id")
                if lin.get("dispatch_id") and not cb["dispatch_id"]:
                    cb["dispatch_id"] = lin.get("dispatch_id")
                if not cb["has_native_conflict"]:
                    if lin.get("link_basis") and cb["link_basis"] == "UNRESOLVED":
                        cb["link_basis"] = lin.get("link_basis")
                    if lin.get("link_strength") == "CONFIRMED" or cb["link_strength"] == "UNRESOLVED":
                        cb["link_strength"] = lin.get("link_strength") or cb["link_strength"]
                else:
                    cb["link_basis"] = "UNRESOLVED"
                    cb["link_strength"] = "UNRESOLVED"

            # Structured auth & role ONLY from `session_start` policy envelopes — NEVER arbitrary tool_start args! (P1-06)
            if ev_type == "session_start":
                auth_found = _extract_structured_auth_boundary(pl, allow_nested_args=False)
                if auth_found and cb["authorization_boundary"] == "unknown":
                    cb["authorization_boundary"] = auth_found
                role_found = _extract_declared_role(pl, allow_nested_args=False)
                if role_found and cb["declared_role"] is None:
                    cb["declared_role"] = role_found

            if ev_type == "tool_end":
                cb["commands"] += 1
                if pl.get("is_error") is True:
                    cb["failed_commands"] += 1
                    cb["last_cmd_is_error"] = True
                elif pl.get("is_error") is False:
                    cb["last_cmd_is_error"] = False
                ec = pl.get("exit_code")
                if isinstance(ec, int) and not isinstance(ec, bool):
                    cb["last_cmd_exit"] = ec
                    cb["last_cmd_is_error"] = (ec != 0) if pl.get("is_error") is None else cb["last_cmd_is_error"]
                elif pl.get("is_error") is not None:
                    cb["last_cmd_exit"] = None
            elif ev_type == "file_change":
                cb["file_changes"].append({
                    "event_id": ev_id,
                    "line": line,
                    "file_path": pl.get("file_path"),
                    "file_op": pl.get("file_op"),
                    "file_evidence_level": pl.get("file_evidence_level"),
                })
            elif ev_type == "assistant_message":
                txt = pl.get("text")
                if isinstance(txt, str) and txt.strip():
                    cb["observed_messages"].append({"event_id": ev_id, "line": line, "text": txt.strip()[:400]})
                    cb["last_agent_message"] = txt.strip()
                    cb["last_agent_message_line"] = line
                    cb["last_agent_message_event_id"] = ev_id
            elif ev_type == "agent_settled" and pl.get("aborted") is True:
                cb["aborted"] = True

    if not child_order:
        return {
            "schema_version": "prc.agents_projection.v1",
            "mode": "single_agent",
            "agents": [],
            "zones": [],
            "unclassified_count": 0,
            "single_agent_inspector": _build_single_agent_inspector(events),
            "semantic_enrichment": {"used": False, "status": "NOT_APPLICABLE_SINGLE_AGENT"},
        }

    # Attach dispatch metadata to child buckets and apply strict L1 honesty + conflict guards
    projected_agents: list[dict[str, Any]] = []
    semantic_candidates: list[dict[str, Any]] = []

    for aid in child_order:
        cb = child_buckets[aid]
        d_rec = dispatches_by_child.get(aid) or (dispatches_by_id.get(cb["dispatch_id"]) if cb["dispatch_id"] else None)
        if d_rec:
            cb["dispatch_present"] = True
            cb["parent_agent_id"] = cb["parent_agent_id"] or d_rec["parent_agent_id"]
            cb["dispatch_id"] = cb["dispatch_id"] or d_rec["dispatch_id"]
            # CRITICAL (P1-07): Native conflict on child session_start BLOCKS automatic upgrade to CONFIRMED!
            if not cb["has_native_conflict"] and cb["link_strength"] != "CONFIRMED" and d_rec["link_strength"] in ("CONFIRMED", "PROVISIONAL"):
                cb["link_strength"] = d_rec["link_strength"]
                cb["link_basis"] = d_rec["link_basis"]
            did_gapped = isinstance(cb["dispatch_id"], str) and cb["dispatch_id"] in gap_dispatch_ids
            if cb["dispatch_encrypted_or_gap"] or d_rec["dispatch_encrypted_or_gap"] or did_gapped:
                cb["dispatch_encrypted_or_gap"] = True
                cb["dispatch_status"] = "PROVIDER_ENCRYPTED" if d_rec["dispatch_status"] == "PROVIDER_ENCRYPTED" else "UNAVAILABLE"
                cb["dispatch_unavailable_reason"] = d_rec.get("dispatch_unavailable_reason") or cb["dispatch_unavailable_reason"]
                cb["dispatch_prompt"] = None
                cb["dispatch_readable"] = False
            else:
                cb["dispatch_status"] = d_rec["dispatch_status"]
                cb["dispatch_prompt"] = d_rec["dispatch_prompt"]
                cb["dispatch_readable"] = bool((d_rec["dispatch_prompt"] or "").strip())
            cb["dispatch_event_id"] = d_rec["dispatch_event_id"]
            cb["dispatch_line"] = d_rec["dispatch_line"]
            # Parent dispatch authorization boundary takes precedence over child-reported sandbox_mode! (PR2-P1-3)
            if d_rec["authorization_boundary"] != "unknown":
                cb["authorization_boundary"] = d_rec["authorization_boundary"]
            if cb["declared_role"] is None:
                cb["declared_role"] = d_rec["declared_role"]
        elif isinstance(cb["dispatch_id"], str) and cb["dispatch_id"] in gap_dispatch_ids:
            cb["dispatch_encrypted_or_gap"] = True
            cb["dispatch_status"] = "UNAVAILABLE"
            cb["dispatch_prompt"] = None
            cb["dispatch_readable"] = False

        if cb["has_native_conflict"]:
            cb["link_strength"] = "UNRESOLVED"
            cb["link_basis"] = "UNRESOLVED"

        prompt = (cb["dispatch_prompt"] or "").strip()
        must_unclassified = cb["dispatch_encrypted_or_gap"] or cb["dispatch_status"] in ("PROVIDER_ENCRYPTED", "UNAVAILABLE") or not prompt
        auth = cb["authorization_boundary"] if cb["authorization_boundary"] in VALID_AUTH_BOUNDARIES else "unknown"
        obs_writes = _count_observed_writes(cb["file_changes"])
        fs_writes = _count_fs_verified_writes(cb["file_changes"])
        write_levels = sorted({str(fc.get("file_evidence_level") or "UNKNOWN") for fc in cb["file_changes"]})

        if must_unclassified:
            auth = "unknown"
            dispatch_intent = "UNCLASSIFIED"
            zone_origin = "HONEST_UNCLASSIFIED"
            deviation = "NONE"
            deviation_status = "INSUFFICIENT_EVIDENCE"
        else:
            if cb["declared_role"] in ("RESEARCH_EVIDENCE", "IMPLEMENTATION", "REVIEW_ACCEPTANCE"):
                dispatch_intent = cb["declared_role"]
                zone_origin = "DECLARED_STRUCTURED"
            else:
                dispatch_intent = "UNSPECIFIED_PLAINTEXT"
                zone_origin = "DERIVED_LOCAL"
            deviation = _compute_deviation(
                auth_boundary=auth,
                observed_writes=obs_writes,
                last_agent_message=cb["last_agent_message"],
                last_cmd_exit=cb["last_cmd_exit"],
                last_cmd_is_error=cb["last_cmd_is_error"],
            )
            deviation_status = "DEVIATION_DETECTED" if deviation != "NONE" else "NO_DETERMINISTIC_DEVIATION"

        deviation_line: int | None = None
        if deviation == "UNAUTHORIZED_WRITE":
            deviation_line = next(
                (fc["line"] for fc in cb["file_changes"] if str(fc.get("file_evidence_level") or "") in _OBSERVED_WRITE_LEVELS and isinstance(fc.get("line"), int)),
                cb["dispatch_line"],
            )
        elif deviation == "SELF_REPORT_CONTRADICTS_EXIT":
            deviation_line = cb["last_agent_message_line"]

        agent_entry = {
            "agent_id": aid,
            "parent_agent_id": cb["parent_agent_id"] or "root",
            "dispatch_id": cb["dispatch_id"],
            "link_basis": cb["link_basis"],
            "link_strength": cb["link_strength"],
            "dispatch_present": cb["dispatch_present"],
            "dispatch_readable": cb["dispatch_readable"],
            "child_link_confirmed": (cb["link_strength"] == "CONFIRMED" and not cb["has_native_conflict"]),
            "has_native_conflict": cb["has_native_conflict"],
            "native_conflict_reason": cb["native_conflict_reason"],
            "dispatch_status": cb["dispatch_status"],
            "dispatch_unavailable_reason": cb["dispatch_unavailable_reason"],
            "dispatch_intent": dispatch_intent,
            "authorization_boundary": auth,
            "must_be_unclassified": must_unclassified,
            "zone_origin": zone_origin,
            "zone_rationale": None,
            "verified_outcome": False,
            "deviation": deviation,
            "deviation_status": deviation_status,
            "deviation_line": deviation_line,
            "inspector": {
                "stage_01_dispatch": {
                    "dispatch_status": cb["dispatch_status"],
                    "dispatch_prompt": prompt or None,
                    "authorization_boundary": auth,
                    "dispatch_event_id": cb["dispatch_event_id"],
                    "dispatch_line": cb["dispatch_line"],
                    "dispatch_present": cb["dispatch_present"],
                    "dispatch_readable": cb["dispatch_readable"],
                    "has_native_conflict": cb["has_native_conflict"],
                    "native_conflict_reason": cb["native_conflict_reason"],
                },
                "stage_02_observed_actions": {
                    "commands": cb["commands"],
                    "tool_results_count": cb["commands"],
                    "failed_commands": cb["failed_commands"],
                    "file_changes_count": len(cb["file_changes"]),
                    "observed_writes_count": obs_writes,
                    "fs_verified_writes_count": fs_writes,
                    "write_evidence_levels": write_levels,
                    "file_changes": cb["file_changes"],
                    "observed_messages": cb["observed_messages"][:12],
                    "last_cmd_exit": cb["last_cmd_exit"],
                    "last_cmd_is_error": cb["last_cmd_is_error"],
                    "exit_code_observed": isinstance(cb["last_cmd_exit"], int) and not isinstance(cb["last_cmd_exit"], bool),
                },
                "stage_03_outcome": {
                    "last_agent_message": cb["last_agent_message"],
                    "last_agent_message_line": cb["last_agent_message_line"],
                    "last_agent_message_event_id": cb["last_agent_message_event_id"],
                    "aborted": cb["aborted"],
                    "verified_outcome": False,
                    "epistemic_notice": "AGENT_SELF_REPORT != VERIFIED_OUTCOME",
                },
                "stage_04_trace_evidence": {
                    "event_count": len(cb["event_ids"]),
                    "event_ids": cb["event_ids"][:200],
                    "turn_occurrence_ids": cb["turn_occurrence_ids"],
                    "line_start": cb["line_start"],
                    "line_end": cb["line_end"],
                },
            },
        }
        projected_agents.append(agent_entry)

        if (not must_unclassified) and dispatch_intent == "UNSPECIFIED_PLAINTEXT":
            semantic_candidates.append({
                "agent_id": aid,
                "dispatch_prompt": prompt[:1200],
                "file_changes_count": len(cb["file_changes"]),
                "commands": cb["commands"],
                "failed_commands": cb["failed_commands"],
                "last_agent_message_excerpt": (cb["last_agent_message"] or "")[:400],
            })

    # Stage 2: Opt-in semantic grouping strictly for plaintext-dispatch agents (NEVER overrides UNCLASSIFIED!)
    semantic_meta: dict[str, Any] = {"used": False, "status": "OFFLINE_DETERMINISTIC"}
    if semantic_candidates and semantic_runner is not None and allow_remote_cli:
        try:
            sem_out = semantic_runner(semantic_candidates)
            by_aid = {item.get("agent_id"): item for item in sem_out if isinstance(item, dict) and isinstance(item.get("agent_id"), str)}
            applied = 0
            for ag in projected_agents:
                if ag["must_be_unclassified"]:
                    continue  # Hard L1 guard: missing/encrypted dispatch MUST remain 100% UNCLASSIFIED!
                cand = by_aid.get(ag["agent_id"])
                if not cand:
                    continue
                role = cand.get("dispatch_intent")
                if role in VALID_DERIVED_ROLES:
                    ag["dispatch_intent"] = role
                    ag["zone_origin"] = "DERIVED_SEMANTIC"
                    ag["zone_rationale"] = str(cand.get("rationale") or "")[:240] or None
                    applied += 1
            semantic_meta = {"used": True, "status": "APPLIED", "classified_count": applied}
        except Exception as exc:
            semantic_meta = {"used": False, "status": f"FALLBACK_DETERMINISTIC:{type(exc).__name__}"}

    # Group agents into spatial work zones
    zones_map: dict[str, dict[str, Any]] = {}
    zone_order: list[str] = []
    for ag in projected_agents:
        zk = ag["dispatch_intent"]
        if zk not in zones_map:
            zone_order.append(zk)
            zones_map[zk] = {
                "zone_id": zk.lower(),
                "role": zk,
                "label": _ZONE_LABELS.get(zk, f"{zk} (DERIVED)"),
                "is_unclassified": zk == "UNCLASSIFIED",
                "agent_ids": [],
            }
        zones_map[zk]["agent_ids"].append(ag["agent_id"])

    return {
        "schema_version": "prc.agents_projection.v1",
        "mode": "multi_agent",
        "agents": projected_agents,
        "zones": [zones_map[k] for k in zone_order],
        "unclassified_count": sum(1 for a in projected_agents if a["dispatch_intent"] == "UNCLASSIFIED"),
        "single_agent_inspector": None,
        "semantic_enrichment": semantic_meta,
    }
