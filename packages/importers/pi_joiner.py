"""Parent-Child Joiner for Pi 1.10+ live capture runs (`events.jsonl` + recursive `subagents/*/events.jsonl`).

Hard invariants (R4-P0-03 & R4-P0-04):
1. Single-snapshot validation & graph construction (`validate_jsonl_snapshot`): ZERO TOCTOU double-reads!
2. Symlink-free directory boundary checks on parent AND every child directory/file before reading.
3. Strict Pi live stream consistency:
   - Every valid event in parent & child streams MUST have `source.provider == "pi"` and `source.ingest_mode == "live_extension"`.
   - Every stream MUST have a single consistent `source_id`, single `identity.run_id`, and single `identity.agent_id`.
   - Child `agent_id` MUST NOT be `"root"` and MUST NOT match any ancestor `agent_id` (no cycles/impersonation).
   - Invalid/digest-corrupted or cross-run parent events are EXCLUDED from corroboration.
4. Strict birth-event requirements & explicit conflict reporting:
   - Child MUST contain >=1 genuine birth lifecycle event (`session_start`/`session_reload`/`session_resume`/`session_fork`).
   - Every birth event MUST have non-null matching `identity.agent_id == lineage.child_agent_id`.
   - Non-COMPLETE child streams NEVER confirm (`CHILD_STREAM_NOT_COMPLETE`).
   - Pure uncorroborated child (no matching parent dispatch, zero structural conflict) -> `UNRESOLVED`, `conflict_reason=None`;
     explicit structural/identity/integrity conflict -> `UNRESOLVED`, non-null `conflict_reason`, causing strict `cli.py join-pi` to exit `1`.
"""
from __future__ import annotations

from collections import Counter
import copy
import os
import stat
from pathlib import Path
from typing import Any

from .canonical import _CONTROL_CHARS_RE, as_clean_str, machine_identity_key, sha256_canonical, validate_jsonl_snapshot, worst_integrity

_BIRTH_EVENT_TYPES = frozenset({"session_start", "session_reload", "session_resume", "session_fork"})


def _assert_safe_dir_or_file(root: Path, target: Path, *, expect_file: bool) -> None:
    if root.is_symlink():
        raise ValueError("Refusing symlink run directory root")
    root_real = root.resolve()
    rel = target.relative_to(root)
    cur = root
    for part in rel.parts:
        cur = cur / part
        st = os.lstat(cur)
        if stat.S_ISLNK(st.st_mode):
            raise ValueError(f"Refusing symlink inside Pi run tree: {part}")
    st_t = os.lstat(target)
    if expect_file and not stat.S_ISREG(st_t.st_mode):
        raise ValueError("Refusing non-regular events file inside Pi run tree")
    if not expect_file and not stat.S_ISDIR(st_t.st_mode):
        raise ValueError("Refusing non-directory inside Pi run tree")
    if not target.resolve().is_relative_to(root_real):
        raise ValueError("Path escapes Pi run directory root")


def _safe_dict(val: Any) -> dict[str, Any]:
    return val if isinstance(val, dict) else {}


def _safe_deepcopy_event(ev: Any) -> Any:
    """Deep-copy parsed event safely without crashing on >MAX_DEPTH invalid rows (R11-P1-03)."""
    try:
        return copy.deepcopy(ev)
    except RecursionError:
        return {"_invalid_nesting_depth_exceeded": True}


def _inspect_stream_identity(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Check Pi live provider/ingest_mode & single consistent source_id/run_id/session_id/agent_id across the entire stream (R5-P0-03)."""
    non_pi_live = False
    source_ids: set[str] = set()
    run_ids: set[str] = set()
    session_ids: set[str] = set()
    agent_ids: set[str] = set()
    missing_agent_any = False
    for ev in events:
        if not isinstance(ev, dict):
            non_pi_live = True
            continue
        src = _safe_dict(ev.get("source"))
        ident = _safe_dict(ev.get("identity"))
        if src.get("provider") != "pi" or src.get("ingest_mode") != "live_extension":
            non_pi_live = True
        sid = as_clean_str(src.get("source_id"))
        rid = as_clean_str(ident.get("run_id"))
        sess_id = as_clean_str(ident.get("session_id"))
        aid = as_clean_str(ident.get("agent_id"))
        if sid:
            source_ids.add(sid)
        if rid:
            run_ids.add(rid)
        if sess_id:
            session_ids.add(sess_id)
        if aid:
            agent_ids.add(aid)
        else:
            missing_agent_any = True
    return {
        "non_pi_live": non_pi_live,
        "source_ids": source_ids,
        "run_ids": run_ids,
        "session_ids": session_ids,
        "agent_ids": agent_ids,
        "missing_agent_any": missing_agent_any,
        "single_run_id": next(iter(run_ids)) if len(run_ids) == 1 else None,
        "single_agent_id": next(iter(agent_ids)) if (len(agent_ids) == 1 and not missing_agent_any) else None,
        "has_conflict": (
            non_pi_live
            or len(source_ids) > 1
            or len(run_ids) > 1
            or len(session_ids) > 1
            or len(agent_ids) > 1
            or missing_agent_any
        ),
    }


def _collect_parent_dispatch_graph(
    parent_events: list[dict[str, Any]],
    invalid_lines: set[int],
    parent_lines: list[int],
    expected_parent_run_id: str | None,
    expected_parent_agent_id: str | None,
    parent_valid_and_complete: bool,
) -> tuple[dict[str, set[str]], dict[str, set[str]], list[str], set[str]]:
    """Build bipartite dispatch maps using ONLY valid, complete, same-run, conflict-free Pi live parent events; ALWAYS validate parent control fields even on degraded streams (R5-P0-03 / R11-P1-01)."""
    dispatch_to_explicit_children: dict[str, set[str]] = {}
    child_to_explicit_dispatches: dict[str, set[str]] = {}
    dispatch_conflicts: list[str] = []
    dispatches_with_explicit_ctl: set[str] = set()
    can_corroborate = bool(parent_valid_and_complete and expected_parent_run_id is not None and expected_parent_agent_id is not None)

    conflicted_cids: set[str] = set()
    non_subagent_cids: set[str] = set()
    dispatch_prompts: dict[str, set[str]] = {}
    dispatch_spec_hashes: dict[str, set[str]] = {}
    lineage_children_by_cid: dict[str, set[str]] = {}
    result_children_by_cid: dict[str, set[str]] = {}
    result_target_sets_by_cid: dict[str, set[frozenset[str]]] = {}
    for lineno, ev in zip(parent_lines, parent_events):
        if lineno in invalid_lines or not isinstance(ev, dict):
            continue
        src = _safe_dict(ev.get("source"))
        ident = _safe_dict(ev.get("identity"))
        if src.get("provider") != "pi" or src.get("ingest_mode") != "live_extension":
            continue
        if expected_parent_run_id is not None and as_clean_str(ident.get("run_id")) != expected_parent_run_id:
            continue
        if expected_parent_agent_id is not None and as_clean_str(ident.get("agent_id")) != expected_parent_agent_id:
            continue
        pl = _safe_dict(ev.get("payload"))
        ev_type = as_clean_str(ev.get("type"))
        ev_tool = as_clean_str(pl.get("tool_name"))
        if ev_type in ("tool_start", "tool_end") and ev_tool and ev_tool != "subagent":
            non_sub_cid = as_clean_str(pl.get("tool_call_id"))
            if non_sub_cid:
                non_subagent_cids.add(non_sub_cid)
            continue
        is_sub_call = (
            (ev_type in ("tool_start", "tool_end") and ev_tool == "subagent")
            or ev_type in ("subagent_dispatch", "subagent_result")
        )
        if not is_sub_call:
            continue
        lin = _safe_dict(ev.get("lineage"))
        pl_cid = as_clean_str(pl.get("tool_call_id"))
        lin_did = as_clean_str(lin.get("dispatch_id"))
        lin_pr = as_clean_str(lin.get("parent_run_id"))
        lin_pa = as_clean_str(lin.get("parent_agent_id"))
        lin_ca = as_clean_str(lin.get("child_agent_id"))
        if pl_cid and lin_did and pl_cid != lin_did:
            conflicted_cids.add(pl_cid)
            conflicted_cids.add(lin_did)
            dispatch_conflicts.append(f"line={lineno}:PARENT_DISPATCH_ID_MISMATCH:{pl_cid}!={lin_did}")
            continue
        cid = pl_cid or lin_did
        cid_lbl = cid or f"<missing_cid@L{lineno}>"
        if ev_type in ("subagent_dispatch", "subagent_result") and ev_tool and ev_tool != "subagent":
            if cid:
                conflicted_cids.add(cid)
            dispatch_conflicts.append(f"line={lineno}:PARENT_DISPATCH_TOOL_MISMATCH:{ev_tool}:{cid_lbl}")
            continue
        if lin_pr and lin_pr != expected_parent_run_id:
            if cid:
                conflicted_cids.add(cid)
            dispatch_conflicts.append(f"line={lineno}:PARENT_DISPATCH_RUN_MISMATCH:{lin_pr}!={expected_parent_run_id}:{cid_lbl}")
            continue
        if lin_pa and lin_pa != expected_parent_agent_id:
            if cid:
                conflicted_cids.add(cid)
            dispatch_conflicts.append(f"line={lineno}:PARENT_DISPATCH_AGENT_MISMATCH:{lin_pa}!={expected_parent_agent_id}:{cid_lbl}")
            continue
        if cid and cid in conflicted_cids:
            continue

        # Fail-closed on truncated/malformed/internally-conflicted parent subagent control evidence EVEN when `cid` is missing! (R7-P0-03 / R10-P1-01)
        priv = _safe_dict(ev.get("privacy"))
        raw_spec_sha = pl.get("dispatch_spec_sha256")
        valid_spec_sha = (
            raw_spec_sha
            if (isinstance(raw_spec_sha, str) and len(raw_spec_sha) == 64 and all(c in "0123456789abcdef" for c in raw_spec_sha))
            else None
        )
        if raw_spec_sha is not None and valid_spec_sha is None:
            if cid:
                conflicted_cids.add(cid)
            dispatch_conflicts.append(f"line={lineno}:PARENT_DISPATCH_SPEC_SHA_MALFORMED:{cid_lbl}")
            continue
        if "spec_internal_conflict" in pl:
            raw_sic = pl.get("spec_internal_conflict")
            if not isinstance(raw_sic, bool):
                if cid:
                    conflicted_cids.add(cid)
                dispatch_conflicts.append(f"line={lineno}:PARENT_INTRA_EVENT_PROMPT_CONFLICT_MALFORMED:{cid_lbl}")
                continue
            if raw_sic is True:
                if cid:
                    conflicted_cids.add(cid)
                dispatch_conflicts.append(f"line={lineno}:PARENT_INTRA_EVENT_PROMPT_CONFLICT:{cid_lbl}")
                continue

        raw_sub_ctl = pl.get("subagent_control")
        valid_sub_ctl: dict[str, Any] | None = None
        ctl_target_set: set[str] | None = None
        if raw_sub_ctl is not None:
            if (
                isinstance(raw_sub_ctl, dict)
                and isinstance(raw_sub_ctl.get("control_complete"), bool)
                and isinstance(raw_sub_ctl.get("alias_conflict"), bool)
                and isinstance(raw_sub_ctl.get("target_count"), int)
                and not isinstance(raw_sub_ctl.get("target_count"), bool)
                and raw_sub_ctl["target_count"] >= 0
                and isinstance(raw_sub_ctl.get("targets"), list)
            ):
                if raw_sub_ctl["alias_conflict"] is True:
                    if cid:
                        conflicted_cids.add(cid)
                    dispatch_conflicts.append(f"line={lineno}:PARENT_RESULT_ALIAS_CONFLICT:{cid_lbl}")
                    continue
                if raw_sub_ctl["control_complete"] is not True or len(raw_sub_ctl["targets"]) != raw_sub_ctl["target_count"]:
                    if cid:
                        conflicted_cids.add(cid)
                    dispatch_conflicts.append(f"line={lineno}:PARENT_RESULT_CONTROL_TRUNCATED:{cid_lbl}")
                    continue
                seen_ctl: set[str] = set()
                malformed_target = False
                for t_item in raw_sub_ctl["targets"]:
                    if (
                        not isinstance(t_item, str)
                        or not t_item
                        or t_item.strip() != t_item
                        or _CONTROL_CHARS_RE.search(t_item)
                        or t_item in seen_ctl
                    ):
                        malformed_target = True
                        break
                    seen_ctl.add(t_item)
                if malformed_target:
                    if cid:
                        conflicted_cids.add(cid)
                    dispatch_conflicts.append(f"line={lineno}:PARENT_RESULT_CONTROL_MALFORMED:{cid_lbl}")
                    continue
                valid_sub_ctl = raw_sub_ctl
                ctl_target_set = seen_ctl
            else:
                if cid:
                    conflicted_cids.add(cid)
                dispatch_conflicts.append(f"line={lineno}:PARENT_RESULT_CONTROL_MALFORMED:{cid_lbl}")
                continue

        # Also inspect top-level aliases & subagent_details BEFORE `if not cid: continue` so missing-CID control mismatches STILL fail! (R12-P1-01)
        ev_detail_targets: set[str] | None = None
        if ev_type == "subagent_result":
            top_aliases = {
                mk for raw_v in (
                    as_clean_str(pl.get("sessionId")),
                    as_clean_str(pl.get("childSessionId")),
                    as_clean_str(pl.get("session_id")),
                ) if raw_v and raw_v.strip() and (mk := machine_identity_key(raw_v, max_len=160))
            }
            if len(top_aliases) > 1:
                if cid:
                    conflicted_cids.add(cid)
                dispatch_conflicts.append(f"line={lineno}:PARENT_RESULT_ALIAS_CONFLICT:{cid_lbl}")
                continue
            if len(top_aliases) == 1:
                ev_detail_targets = set(top_aliases)

        is_trunc = priv.get("truncated") is True
        _TRUNC_MARKERS = ("[max_nodes_truncated]", "[max_depth_truncated]")

        def _extract_details_targets(details_obj: Any) -> tuple[set[str] | None, str | None]:
            if details_obj is None:
                return None, None
            if not isinstance(details_obj, dict):
                if is_trunc and details_obj in _TRUNC_MARKERS:
                    return None, None
                return None, "PARENT_RESULT_CONTROL_MALFORMED"
            if "results" not in details_obj or details_obj["results"] is None:
                return None, None
            raw_res = details_obj["results"]
            if not isinstance(raw_res, list):
                if is_trunc and raw_res in _TRUNC_MARKERS:
                    return None, None
                return None, "PARENT_RESULT_CONTROL_MALFORMED"
            extracted: set[str] = set()
            for item in raw_res:
                if not isinstance(item, dict):
                    if is_trunc and item in _TRUNC_MARKERS:
                        continue
                    return None, "PARENT_RESULT_CONTROL_MALFORMED"
                alias_vals = {
                    mk for raw_v in (
                        as_clean_str(item.get("sessionId")),
                        as_clean_str(item.get("childSessionId")),
                        as_clean_str(item.get("session_id")),
                    ) if raw_v and raw_v.strip() and (mk := machine_identity_key(raw_v, max_len=160))
                }
                if len(alias_vals) > 1:
                    return None, "PARENT_RESULT_ALIAS_CONFLICT"
                if len(alias_vals) == 1:
                    extracted.add(next(iter(alias_vals)))
            return extracted, None

        sub_det_targets, sub_det_err = _extract_details_targets(pl.get("subagent_details"))
        if sub_det_err:
            if cid:
                conflicted_cids.add(cid)
            dispatch_conflicts.append(f"line={lineno}:{sub_det_err}:{cid_lbl}")
            continue
        # Also cross-check duplicated `result_sanitized.details.results` on the same event! (R13-P1-01 / R14-P1-02/04)
        res_san = pl.get("result_sanitized")
        res_det_targets, res_det_err = _extract_details_targets(res_san.get("details") if isinstance(res_san, dict) else None)
        if res_det_err:
            if cid:
                conflicted_cids.add(cid)
            dispatch_conflicts.append(f"line={lineno}:{res_det_err}:{cid_lbl}")
            continue
        if (not is_trunc) and sub_det_targets is not None and res_det_targets is not None and sub_det_targets != res_det_targets:
            if cid:
                conflicted_cids.add(cid)
            dispatch_conflicts.append(f"line={lineno}:PARENT_RESULT_CONTROL_MISMATCH:{cid_lbl}")
            continue
        combined_det_targets = sub_det_targets if sub_det_targets is not None else res_det_targets
        if combined_det_targets is not None:
            if (not is_trunc) and ev_detail_targets is not None and ev_detail_targets != combined_det_targets:
                if cid:
                    conflicted_cids.add(cid)
                dispatch_conflicts.append(f"line={lineno}:PARENT_RESULT_CONTROL_MISMATCH:{cid_lbl}")
                continue
            if ev_detail_targets is None:
                ev_detail_targets = set(combined_det_targets)

        # Cross-check authoritative `subagent_control` against BOTH `subagent_details` and `result_sanitized.details` EVEN when `cid` is missing! (R9 / R12-P1-01 / R13-P1-01 / R14-P1-04)
        if ctl_target_set is not None:
            for det_cand in (ev_detail_targets, sub_det_targets, res_det_targets):
                if det_cand is None:
                    continue
                if (not is_trunc and ctl_target_set != det_cand) or (is_trunc and not det_cand.issubset(ctl_target_set)):
                    if cid:
                        conflicted_cids.add(cid)
                    dispatch_conflicts.append(f"line={lineno}:PARENT_RESULT_CONTROL_MISMATCH:{cid_lbl}")
                    det_mismatch = True
                    break
            else:
                det_mismatch = False
            if det_mismatch:
                continue

        if is_trunc:
            if ev_type in ("tool_start", "subagent_dispatch") and valid_spec_sha is None:
                if cid:
                    conflicted_cids.add(cid)
                dispatch_conflicts.append(f"line={lineno}:PARENT_DISPATCH_EVIDENCE_TRUNCATED:{cid_lbl}")
                continue
            if ev_type in ("tool_end", "subagent_result") and valid_sub_ctl is None:
                if cid:
                    conflicted_cids.add(cid)
                dispatch_conflicts.append(f"line={lineno}:PARENT_RESULT_EVIDENCE_TRUNCATED:{cid_lbl}")
                continue

        if not cid:
            continue
        dispatch_to_explicit_children.setdefault(cid, set())
        if valid_sub_ctl is not None:
            dispatches_with_explicit_ctl.add(cid)

        # Aggregate pre-truncation spec hash + intra-event/cross-event prompts & tasks[]/chain[] specs! (R7-P0-03)
        if valid_spec_sha:
            hset = dispatch_spec_hashes.setdefault(cid, set())
            hset.add(valid_spec_sha)
            if len(hset) > 1:
                conflicted_cids.add(cid)
                dispatch_conflicts.append(f"line={lineno}:PARENT_DISPATCH_SPEC_CONFLICT:{cid}")
                continue
        args_obj = _safe_dict(pl.get("args"))
        ev_prompts = {
            v for v in (
                as_clean_str(pl.get("dispatch_prompt")),
                as_clean_str(args_obj.get("task")),
                as_clean_str(args_obj.get("prompt")),
            ) if v and v.strip()
        }
        if len(ev_prompts) > 1:
            conflicted_cids.add(cid)
            dispatch_conflicts.append(f"line={lineno}:PARENT_INTRA_EVENT_PROMPT_CONFLICT:{cid}")
            continue
        if ev_prompts:
            pset = dispatch_prompts.setdefault(cid, set())
            pset.update(ev_prompts)
            if len(pset) > 1:
                conflicted_cids.add(cid)
                dispatch_conflicts.append(f"line={lineno}:PARENT_DISPATCH_PROMPT_CONFLICT:{cid}")
                continue
        for multi_key in ("tasks", "chain"):
            if multi_key in args_obj and args_obj[multi_key] is not None and not valid_spec_sha:
                hset = dispatch_spec_hashes.setdefault(cid, set())
                hset.add(f"{multi_key}:{sha256_canonical(args_obj[multi_key])}")
                if len(hset) > 1:
                    conflicted_cids.add(cid)
                    dispatch_conflicts.append(f"line={lineno}:PARENT_DISPATCH_SPEC_CONFLICT:{cid}")
                    break
        if cid in conflicted_cids:
            continue

        # Track lineage.child_agent_id separately from result targets so conflicting claims NEVER both confirm! (R7-P0-03 / R12-P1-02)
        if lin_ca and lin_ca.strip():
            lineage_children_by_cid.setdefault(cid, set()).add(lin_ca)

        # Record exact per-event target set so multiple conflicting results on the same cid (`[]` vs `['C']`) NEVER merge silently! (R12-P1-02)
        if ctl_target_set is not None:
            result_target_sets_by_cid.setdefault(cid, set()).add(frozenset(ctl_target_set))
            for t_sid in ctl_target_set:
                result_children_by_cid.setdefault(cid, set()).add(t_sid)
        elif ev_detail_targets is not None:
            if priv.get("truncated") is not True:
                dispatches_with_explicit_ctl.add(cid)
                result_target_sets_by_cid.setdefault(cid, set()).add(frozenset(ev_detail_targets))
            for t_sid in ev_detail_targets:
                result_children_by_cid.setdefault(cid, set()).add(t_sid)

    for overlap_cid in non_subagent_cids & set(dispatch_to_explicit_children.keys()):
        conflicted_cids.add(overlap_cid)
        dispatch_conflicts.append(f"PARENT_DISPATCH_TOOL_CONFLICT:{overlap_cid}")

    # Reconcile lineage_children vs result_children & multi-result target-set consistency per cid BEFORE exposing confirmation maps! (R7-P0-03 / R11-P1-02 / R12-P1-02)
    for cid in list(dispatch_to_explicit_children.keys()):
        if cid in conflicted_cids:
            continue
        t_sets = result_target_sets_by_cid.get(cid, set())
        if len(t_sets) > 1:
            conflicted_cids.add(cid)
            dispatch_conflicts.append(f"PARENT_RESULT_CONFLICTING_TARGET_SETS:{cid}")
            continue
        l_kids = lineage_children_by_cid.get(cid, set())
        r_kids = result_children_by_cid.get(cid, set())
        has_explicit_ctl = cid in dispatches_with_explicit_ctl
        if len(l_kids) > 1:
            conflicted_cids.add(cid)
            dispatch_conflicts.append(f"PARENT_DISPATCH_CHILD_CONFLICT:{cid}")
            continue
        if l_kids and (r_kids or has_explicit_ctl) and l_kids != r_kids:
            conflicted_cids.add(cid)
            dispatch_conflicts.append(f"PARENT_DISPATCH_VS_RESULT_CHILD_CONFLICT:{cid}")
            continue
        merged_targets = r_kids if (r_kids or has_explicit_ctl) else l_kids
        for target_sid in merged_targets:
            dispatch_to_explicit_children[cid].add(target_sid)
            child_to_explicit_dispatches.setdefault(target_sid, set()).add(cid)

    for bad_cid in conflicted_cids:
        dispatches_with_explicit_ctl.discard(bad_cid)
        targets = dispatch_to_explicit_children.pop(bad_cid, set())
        for t in targets:
            if t in child_to_explicit_dispatches:
                child_to_explicit_dispatches[t].discard(bad_cid)
                if not child_to_explicit_dispatches[t]:
                    del child_to_explicit_dispatches[t]
    if not can_corroborate:
        return {}, {}, dispatch_conflicts, set()
    return dispatch_to_explicit_children, child_to_explicit_dispatches, dispatch_conflicts, dispatches_with_explicit_ctl


def _inspect_child_birth_claims(
    child_dir: Path,
    c_events: list[dict[str, Any]],
    parent_run_id: str | None,
    parent_agent_id: str | None,
    ancestor_agent_ids: set[str],
) -> dict[str, Any]:
    stream_ident = _inspect_stream_identity(c_events)
    birth_events = [e for e in c_events if isinstance(e, dict) and isinstance(e.get("type"), str) and e.get("type") in _BIRTH_EVENT_TYPES]
    if not birth_events:
        return {
            "child_agent_id": stream_ident["single_agent_id"] or child_dir.name,
            "env_dispatch_id": None,
            "claimed_parent_run_id": None,
            "birth_conflict": "NON_PI_LIVE_STREAM" if stream_ident["non_pi_live"] else "MISSING_BIRTH_EVENT",
            "raw_claims": [],
        }

    ident_agents: set[str] = set()
    lin_children: set[str] = set()
    claimed_dispatches: set[str] = set()
    claimed_parent_runs: set[str] = set()
    claimed_parent_agents: set[str] = set()
    raw_claims: list[dict[str, Any]] = []
    missing_identity = False

    for bev in birth_events:
        ident = _safe_dict(bev.get("identity"))
        lin = _safe_dict(bev.get("lineage"))
        ia = as_clean_str(ident.get("agent_id"))
        lc = as_clean_str(lin.get("child_agent_id"))
        dp = as_clean_str(lin.get("dispatch_id"))
        pr = as_clean_str(lin.get("parent_run_id"))
        pa = as_clean_str(lin.get("parent_agent_id"))
        if not ia or not lc:
            missing_identity = True
        if ia:
            ident_agents.add(ia)
        if lc:
            lin_children.add(lc)
        if dp:
            claimed_dispatches.add(dp)
        if pr:
            claimed_parent_runs.add(pr)
        if pa:
            claimed_parent_agents.add(pa)
        raw_claims.append({
            "event_id": bev.get("event_id"),
            "type": bev.get("type"),
            "identity_agent_id": ia,
            "lineage_child_agent_id": lc,
            "dispatch_id": dp,
            "parent_run_id": pr,
            "parent_agent_id": pa,
        })

    run_id_mismatch = False
    if parent_run_id is not None:
        if len(stream_ident["run_ids"]) != 1 or stream_ident["single_run_id"] != parent_run_id:
            run_id_mismatch = True

    child_agent_id = (
        next(iter(lin_children)) if len(lin_children) == 1
        else (next(iter(ident_agents)) if len(ident_agents) == 1 else child_dir.name)
    )

    birth_conflict: str | None = None
    if stream_ident["non_pi_live"]:
        birth_conflict = "NON_PI_LIVE_STREAM"
    elif missing_identity or stream_ident["missing_agent_any"]:
        birth_conflict = "MISSING_BIRTH_CHILD_IDENTITY"
    elif run_id_mismatch:
        birth_conflict = "CHILD_RUN_ID_MISMATCH"
    elif len(stream_ident["source_ids"]) > 1:
        birth_conflict = "INCONSISTENT_CHILD_SOURCE_ID"
    elif len(stream_ident["session_ids"]) > 1:
        birth_conflict = "INCONSISTENT_CHILD_SESSION_ID"
    elif len(stream_ident["agent_ids"]) > 1 or len(ident_agents) > 1 or len(lin_children) > 1:
        birth_conflict = "INCONSISTENT_CHILD_AGENT_IDENTITY"
    elif ident_agents != lin_children or stream_ident["agent_ids"] != lin_children:
        birth_conflict = "IDENTITY_VS_LINEAGE_CHILD_MISMATCH"
    elif child_agent_id.strip().lower() == "root" or child_agent_id in ancestor_agent_ids:
        birth_conflict = "ROOT_OR_ANCESTOR_AGENT_CYCLE"
    elif len(claimed_dispatches) > 1:
        birth_conflict = "CONFLICTING_BIRTH_DISPATCH_CLAIMS"
    elif len(claimed_parent_runs) > 1:
        birth_conflict = "CONFLICTING_BIRTH_PARENT_RUN_CLAIMS"
    elif parent_run_id is not None and claimed_parent_runs and next(iter(claimed_parent_runs)) != parent_run_id:
        birth_conflict = "CHILD_PARENT_RUN_ID_MISMATCH"
    elif len(claimed_parent_agents) > 1:
        birth_conflict = "CONFLICTING_BIRTH_PARENT_AGENT_CLAIMS"
    elif parent_agent_id is not None and claimed_parent_agents and next(iter(claimed_parent_agents)) != parent_agent_id:
        birth_conflict = "CHILD_PARENT_AGENT_ID_MISMATCH"

    return {
        "child_agent_id": child_agent_id,
        "env_dispatch_id": next(iter(claimed_dispatches)) if len(claimed_dispatches) == 1 else None,
        "claimed_parent_run_id": next(iter(claimed_parent_runs)) if len(claimed_parent_runs) == 1 else None,
        "birth_conflict": birth_conflict,
        "raw_claims": raw_claims,
    }


def _join_children_for_dir(
    root_dir: Path,
    parent_dir: Path,
    parent_events: list[dict[str, Any]],
    parent_lines: list[int],
    parent_invalid_lines: set[int],
    parent_stream_ident: dict[str, Any],
    parent_valid_and_complete: bool,
    ancestor_agent_ids: set[str],
    out_parent_dispatch_conflicts: list[str],
) -> list[dict[str, Any]]:
    parent_ident_ok = (not parent_stream_ident["has_conflict"]) and (parent_stream_ident["single_run_id"] is not None)
    parent_run_id = parent_stream_ident["single_run_id"] if parent_ident_ok else None
    parent_agent_id = parent_stream_ident["single_agent_id"] if parent_ident_ok else None

    dispatch_to_explicit_children, child_to_explicit_dispatches, d_conflicts, dispatches_with_explicit_ctl = _collect_parent_dispatch_graph(
        parent_events,
        parent_invalid_lines,
        parent_lines,
        parent_run_id,
        parent_agent_id,
        parent_valid_and_complete and parent_ident_ok,
    )
    out_parent_dispatch_conflicts.extend(d_conflicts)
    # Any unscoped (<missing_cid@L...>) parent dispatch/result conflict cannot be isolated to one cid and blocks child confirmation! (R14-P1-03)
    if any(":<missing_cid@L" in c for c in d_conflicts):
        parent_valid_and_complete = False

    raw_children: list[tuple[Path, dict[str, Any], dict[str, Any], list[dict[str, Any]], list[int], dict[str, Any]]] = []
    env_dispatch_claims: Counter[str] = Counter()
    child_id_dir_counts: Counter[str] = Counter()

    subagents_dir = parent_dir / "subagents"
    if subagents_dir.exists() or subagents_dir.is_symlink():
        _assert_safe_dir_or_file(root_dir, subagents_dir, expect_file=False)
        for child_dir in sorted(subagents_dir.iterdir()):
            if child_dir.is_symlink():
                raise ValueError(f"Refusing symlink child directory inside Pi run tree: {child_dir.name}")
            if not child_dir.is_dir():
                continue
            _assert_safe_dir_or_file(root_dir, child_dir, expect_file=False)
            c_file = child_dir / "events.jsonl"
            if c_file.is_symlink():
                raise ValueError(f"Refusing symlink child events.jsonl inside Pi run tree: {child_dir.name}")
            if not c_file.exists():
                continue
            _assert_safe_dir_or_file(root_dir, c_file, expect_file=True)

            # Single-snapshot validation + row capture: ZERO TOCTOU double-reads! (R4-P0-03)
            snap = validate_jsonl_snapshot(c_file, allow_partial=True)
            c_val = snap["report"]
            c_rows = snap["rows"]
            c_lines = [row[0] for row in c_rows]
            c_events = [_safe_deepcopy_event(row[2]) for row in c_rows]
            c_ident = _inspect_stream_identity(c_events)
            claims = _inspect_child_birth_claims(child_dir, c_events, parent_run_id, parent_agent_id, ancestor_agent_ids)
            child_id_dir_counts[claims["child_agent_id"]] += 1
            if claims["env_dispatch_id"]:
                env_dispatch_claims[claims["env_dispatch_id"]] += 1
            raw_children.append((child_dir, c_val, claims, c_events, c_lines, c_ident))

    joined_children: list[dict[str, Any]] = []
    for child_dir, c_val, claims, c_events, c_lines, c_ident in raw_children:
        child_agent_id = claims["child_agent_id"]
        env_dispatch_id = claims["env_dispatch_id"]
        claimed_parent_run_id = claims["claimed_parent_run_id"]
        parent_run_matches = (parent_run_id is not None) and (claimed_parent_run_id == parent_run_id)
        explicit_dispatches = child_to_explicit_dispatches.get(child_agent_id, set())

        child_invalid_lines = {item["line"] for item in c_val["errors"] if isinstance(item.get("line"), int)}
        child_has_errors = len(c_val["errors"]) > 0

        conflict_reason: str | None = claims["birth_conflict"]
        resolved_dispatch: str | None = None
        link_basis = "UNRESOLVED"
        link_strength = "UNRESOLVED"

        if conflict_reason is not None:
            pass
        elif not parent_valid_and_complete:
            conflict_reason = "PARENT_STREAM_INVALID_OR_INCOMPLETE"
        elif child_has_errors:
            conflict_reason = "CHILD_STREAM_VALIDATION_FAILED"
        elif c_val["integrity"] != "COMPLETE":
            conflict_reason = "CHILD_STREAM_NOT_COMPLETE"
        elif child_id_dir_counts[child_agent_id] > 1:
            conflict_reason = "DUPLICATE_CHILD_IDENTITY_ACROSS_DIRS"
        elif explicit_dispatches:
            if len(explicit_dispatches) > 1:
                conflict_reason = "AMBIGUOUS_MULTIPLE_PARENT_DISPATCHES"
            else:
                sole_dispatch = next(iter(explicit_dispatches))
                if parent_run_matches and (env_dispatch_id is None or env_dispatch_id == sole_dispatch):
                    resolved_dispatch = sole_dispatch
                    link_basis = "EXPLICIT_TOOL_CALL_ID"
                    link_strength = "CONFIRMED"
                else:
                    conflict_reason = "EXPLICIT_VS_ENV_DISPATCH_CONFLICT"
        elif env_dispatch_id is not None and env_dispatch_id in dispatch_to_explicit_children:
            explicit_targets = dispatch_to_explicit_children[env_dispatch_id]
            if (explicit_targets or env_dispatch_id in dispatches_with_explicit_ctl) and child_agent_id not in explicit_targets:
                conflict_reason = "PARENT_RESULT_POINTS_TO_OTHER_CHILD"
            elif parent_run_matches and env_dispatch_claims[env_dispatch_id] == 1:
                resolved_dispatch = env_dispatch_id
                link_basis = "EXPLICIT_TOOL_CALL_ID"
                link_strength = "CONFIRMED"
            else:
                conflict_reason = "DUPLICATE_ENV_DISPATCH_CLAIM"

        for cev in c_events:
            if not isinstance(cev, dict):
                continue
            lin = cev.get("lineage")
            if isinstance(cev.get("type"), str) and cev.get("type") in _BIRTH_EVENT_TYPES and isinstance(lin, dict):
                if conflict_reason is not None or child_has_errors or c_val["integrity"] != "COMPLETE":
                    lin["link_basis"] = "UNRESOLVED"
                    lin["link_strength"] = "UNRESOLVED"
                elif lin.get("child_agent_id") == child_agent_id:
                    lin["parent_agent_id"] = parent_agent_id if link_strength == "CONFIRMED" else None
                    lin["dispatch_id"] = resolved_dispatch
                    lin["link_basis"] = link_basis
                    lin["link_strength"] = link_strength

        flat_child_errors = [
            f"line={it.get('line')}:{err}"
            for it in c_val["errors"]
            for err in it.get("errors", [])
        ]
        next_ancestors = ancestor_agent_ids | ({child_agent_id} if child_agent_id else set())
        child_valid_complete = (not child_has_errors) and (c_val["integrity"] == "COMPLETE") and (conflict_reason is None)
        nested_children = _join_children_for_dir(
            root_dir, child_dir, c_events, c_lines, child_invalid_lines, c_ident, child_valid_complete, next_ancestors, out_parent_dispatch_conflicts
        )
        joined_children.append({
            "child_agent_id": child_agent_id,
            "link_basis": link_basis,
            "link_strength": link_strength,
            "dispatch_id": resolved_dispatch,
            "conflict_reason": conflict_reason,
            "claimed_birth_lineages": claims["raw_claims"],
            "integrity": c_val["integrity"],
            "event_count": len(c_events),
            "schema_errors": flat_child_errors,
            "events": c_events,
            "children": nested_children,
        })

    return joined_children


def join_pi_run(run_dir: Path) -> dict[str, Any]:
    raw_dir = Path(run_dir).expanduser()
    if raw_dir.is_symlink():
        raise ValueError("Refusing symlink run_dir")
    rdir = raw_dir.resolve()
    parent_file = rdir / "events.jsonl"
    if parent_file.is_symlink():
        raise ValueError("Refusing symlink parent events.jsonl")
    if not parent_file.exists():
        raise FileNotFoundError(f"Parent Pi events.jsonl not found at {parent_file}")
    _assert_safe_dir_or_file(rdir, parent_file, expect_file=True)

    # Single-snapshot validation + row capture: ZERO TOCTOU double-reads! (R4-P0-03)
    p_snap = validate_jsonl_snapshot(parent_file, allow_partial=True)
    p_val = p_snap["report"]
    parent_rows = p_snap["rows"]
    parent_lines = [row[0] for row in parent_rows]
    parent_events = [_safe_deepcopy_event(row[2]) for row in parent_rows]
    parent_invalid_lines = {item["line"] for item in p_val["errors"] if isinstance(item.get("line"), int)}

    flat_parent_errors = [
        f"line={it.get('line')}:{err}"
        for it in p_val["errors"]
        for err in it.get("errors", [])
    ]
    parent_ident = _inspect_stream_identity(parent_events)
    if parent_events:
        if parent_ident["non_pi_live"]:
            flat_parent_errors.append("stream:NON_PI_LIVE_STREAM")
        if len(parent_ident["source_ids"]) > 1:
            flat_parent_errors.append("stream:INCONSISTENT_PARENT_SOURCE_ID")
        if len(parent_ident["run_ids"]) > 1:
            flat_parent_errors.append("stream:INCONSISTENT_PARENT_RUN_ID")
        if len(parent_ident["session_ids"]) > 1:
            flat_parent_errors.append("stream:INCONSISTENT_PARENT_SESSION_ID")
        if len(parent_ident["agent_ids"]) > 1 or parent_ident["missing_agent_any"]:
            flat_parent_errors.append("stream:INCONSISTENT_PARENT_AGENT_ID")

    root_ancestors = {"root"}
    if parent_ident["single_agent_id"]:
        root_ancestors.add(parent_ident["single_agent_id"])

    parent_valid_and_complete = (len(flat_parent_errors) == 0) and (p_val["integrity"] == "COMPLETE")
    parent_dispatch_conflicts: list[str] = []
    joined_children = _join_children_for_dir(
        rdir,
        rdir,
        parent_events,
        parent_lines,
        parent_invalid_lines,
        parent_ident,
        parent_valid_and_complete,
        root_ancestors,
        parent_dispatch_conflicts,
    )
    flat_parent_errors.extend(parent_dispatch_conflicts)

    def _collect_worst_integrity(cur: str, nodes: list[dict[str, Any]]) -> str:
        out = cur
        for n in nodes:
            out = worst_integrity(out, n.get("integrity", "PARTIAL"))
            out = _collect_worst_integrity(out, n.get("children", []))
        return out

    def _collect_conflicts(nodes: list[dict[str, Any]]) -> list[str]:
        found: list[str] = []
        for n in nodes:
            if n.get("conflict_reason"):
                found.append(f"{n.get('child_agent_id')}:{n['conflict_reason']}")
            found.extend(_collect_conflicts(n.get("children", [])))
        return found

    overall_integrity = _collect_worst_integrity(p_val["integrity"], joined_children)
    conflict_errors = _collect_conflicts(joined_children)
    return {
        "run_dir": str(rdir),
        "overall_integrity": overall_integrity,
        "parent_integrity": p_val["integrity"],
        "parent_event_count": len(parent_events),
        "parent_schema_errors": flat_parent_errors,
        "conflict_errors": conflict_errors,
        "parent_events": parent_events,
        "children": joined_children,
    }
