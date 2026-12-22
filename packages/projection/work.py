"""Two-stage Work projection engine (10-second glanceable flowchart + drift pivot).

Architecture (PRC_V1_SPEC.md §2.1, §5.1, §5.3):
  - Stage 1 (Deterministic Offline, 0 Token):
      Compresses arbitrarily long `prc.events.v1` streams (50–500+ events) into 1–7 coherent
      execution stages (`Request -> Action -> Outcome` for single-agent linear runs, or wave-based
      stages for multi-agent runs), detects explicit degradation states (`已中断` / `执行中` / `证据不足`),
      extracts high-precision L1 drift signals (repeated identical tool-error loops >= 3, unauthorized
      writes, self-report contradicting non-zero exit), and builds a scrubbed compact keyframe skeleton
      (`<= 60` high-signal keyframes, 0 hidden reasoning, 0 secrets).
  - Stage 2 (Opt-in Semantic Refiner + Fail-Closed L1 Verbatim Anchor Guard):
      When explicitly authorized (`allow_remote_cli=True` + `semantic_runner`), refines stage titles,
      classifies semantic drift (`DRIFT | NO_DRIFT | UNKNOWN`), localizes `pivot_line`, and cites a
      single-field verbatim anchor. Every DRIFT anchor is strictly verified via `resolve_verbatim_anchor`
      against the raw canonical events before exposure — unanchored claims are rejected fail-closed!
"""
from __future__ import annotations

import re
from typing import Any, Callable

from packages.importers.canonical import is_hidden_token
from .trace import get_event_line, resolve_verbatim_anchor

_MAX_STAGES = 7
_MAX_KEYFRAMES = 60

_ERR_NORM_RE = re.compile(r"(?:/[^\s:;\"']+|[0-9]+|0x[0-9a-fA-F]+)")
_ERR_PATH_TOKEN_RE = re.compile(r"(?:/[^\s:;\"']+|[A-Za-z0-9_.-]+\.[A-Za-z0-9]{1,8})")


def _normalize_error_sig(tool_name: str, text: str, *, target_hint: str = "") -> str:
    head = (text or "").strip().splitlines()[0] if (text or "").strip() else ""
    head = _ERR_NORM_RE.sub("<X>", head.lower())[:96]
    if target_hint:
        return f"{(tool_name or 'tool').lower()}::{target_hint}::{head}"
    return f"{(tool_name or 'tool').lower()}::{head}"


def _extract_target_hint_from_call(args: Any, result_text: str) -> str:
    """Distinguish distinct target paths/commands so exploring 3 different files does NOT look like a strategy loop (P1-06)."""
    if isinstance(args, dict):
        for k in ("path", "Path", "file_path", "filePath", "TargetFile", "cmd", "command", "CommandLine", "url"):
            v = args.get(k)
            if isinstance(v, str) and v.strip():
                return re.sub(r"\s+", " ", v.strip().lower())[:80]
    m = _ERR_PATH_TOKEN_RE.search((result_text or "").strip().splitlines()[0] if (result_text or "").strip() else "")
    return m.group(0).lower()[:80] if m else ""


def _short_title(text: str, fallback: str, max_len: int = 44) -> str:
    raw = (text or "").strip()
    if "<USER_REQUEST>" in raw:
        raw = raw.split("<USER_REQUEST>", 1)[1].split("</USER_REQUEST>", 1)[0].strip()
    clean = re.sub(r"\s+", " ", raw)
    if not clean:
        return fallback
    first = re.split(r"[。！？.!?\n]", clean, maxsplit=1)[0].strip() or clean
    return (first[: max_len - 1].rstrip() + "…") if len(first) > max_len else first


def _is_verified_human_input(ev: dict[str, Any]) -> bool:
    if ev.get("type") != "user_input":
        return False
    prov = ev.get("provenance")
    if isinstance(prov, dict):
        if prov.get("is_machine_relay") is True:
            return False
        if prov.get("channel") in ("rpc", "extension", "tool_output"):
            return False
    return True


def _detect_all_l1_strategy_loops(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Detect ALL distinct >=3 consecutive normalized failing tool-call streaks BY THE SAME AGENT.

    Preserves PR-2 Eval Gate B recall while annotating `same_target_confirmed: bool` (P1-06):
    - `same_target_confirmed=True`: all failures in the streak targeted the SAME path/command (or identical
      exact error text without diverging path tokens) -> high-confidence `CONFIRMED_SIGNAL`.
    - `same_target_confirmed=False`: failures hit DIFFERENT target paths/commands across exploratory steps ->
      downgraded to `SUSPECTED_SIGNAL` in Phase 2 audit triage to prevent exploratory false alarms.
    """
    call_args_by_id: dict[tuple[str, str], Any] = {}
    # agent_id -> (norm_sig, count, first_line, emitted, target_hints_seen, turn_occs_seen)
    streaks: dict[str, tuple[str, int, int | None, bool, set[str], set[str]]] = {}
    hits: list[dict[str, Any]] = []

    for ev in events:
        if not isinstance(ev, dict) or is_hidden_token(ev.get("type")):
            continue
        ev_type = ev.get("type")
        pl = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
        ident = ev.get("identity") if isinstance(ev.get("identity"), dict) else {}
        agent_id = str(ident.get("agent_id") or "root")
        turn_occ = str(ident.get("turn_occurrence_id") or "")
        if ev_type == "tool_start":
            cid = str(pl.get("tool_call_id") or "")
            if cid:
                call_args_by_id[(agent_id, cid)] = pl.get("args")
        elif ev_type == "tool_end":
            if pl.get("is_error") is True:
                rtxt = str(pl.get("result_text") or "")
                cid = str(pl.get("tool_call_id") or "")
                t_hint = _extract_target_hint_from_call(call_args_by_id.get((agent_id, cid)), rtxt)
                sig = _normalize_error_sig(str(pl.get("tool_name") or ""), rtxt)
                prev = streaks.get(agent_id)
                if prev is not None and sig and sig == prev[0]:
                    _, prev_cnt, prev_first, emitted, hints_seen, turns_seen = prev
                    streak_count = prev_cnt + 1
                    streak_first_line = prev_first
                    if t_hint:
                        hints_seen.add(t_hint)
                    if turn_occ:
                        turns_seen.add(turn_occ)
                else:
                    streak_count = 1
                    streak_first_line = get_event_line(ev)
                    emitted = False
                    hints_seen = {t_hint} if t_hint else set()
                    turns_seen = {turn_occ} if turn_occ else set()
                if streak_count >= 3 and not emitted:
                    line = get_event_line(ev)
                    raw_line = (rtxt.strip().splitlines()[0] if rtxt.strip() else "").strip()
                    quote = raw_line[:80] if raw_line else None
                    if line and quote and resolve_verbatim_anchor(events, line=line, field="result_text", quote=quote)["valid"]:
                        same_target = (len(hints_seen) <= 1)
                        hits.append({
                            "verdict": "DRIFT",
                            "drift_type": "repeated_same_failure_strategy_loop",
                            "agent_id": agent_id,
                            "streak_count": streak_count,
                            "same_target_confirmed": same_target,
                            "distinct_targets_count": len(hints_seen),
                            "distinct_turns_count": len(turns_seen),
                            "summary": f"代理 {agent_id} 连续 {streak_count} 次重复同类失败操作未切换策略",
                            "pivot_line": streak_first_line or line,
                            "anchor_line": line,
                            "anchor_field": "result_text",
                            "anchor_quote": quote,
                            "source": "L1_DETERMINISTIC",
                        })
                        emitted = True
                streaks[agent_id] = (sig, streak_count, streak_first_line, emitted, hints_seen, turns_seen)
            elif pl.get("is_error") is False:
                streaks.pop(agent_id, None)
    return hits


def _detect_l1_strategy_loop(events: list[dict[str, Any]]) -> dict[str, Any] | None:
    """High-precision L1 detector returning the first >=3 consecutive identical failing tool-call streak."""
    hits = _detect_all_l1_strategy_loops(events)
    return hits[0] if hits else None


def _build_compact_keyframes(events: list[dict[str, Any]], max_items: int = _MAX_KEYFRAMES) -> list[dict[str, Any]]:
    """Compress arbitrarily long canonical streams (200+ lines) into <=60 scrubbed high-signal keyframes."""
    scored: list[tuple[int, int, dict[str, Any]]] = []
    for idx, ev in enumerate(events):
        if not isinstance(ev, dict) or is_hidden_token(ev.get("type")):
            continue
        ev_type = str(ev.get("type") or "")
        pl = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
        ident = ev.get("identity") if isinstance(ev.get("identity"), dict) else {}
        prov = ev.get("provenance") if isinstance(ev.get("provenance"), dict) else {}
        line = get_event_line(ev)
        if line is None:
            continue

        priority = 0
        item: dict[str, Any] = {
            "line": line,
            "type": ev_type,
            "agent_id": ident.get("agent_id") or "root",
            "turn_occurrence_id": ident.get("turn_occurrence_id"),
        }
        if ev_type == "user_input":
            txt = pl.get("text")
            if isinstance(txt, str) and txt.strip():
                priority = 100
                item["provenance_channel"] = prov.get("channel")
                item["is_machine_relay"] = prov.get("is_machine_relay")
                item["text"] = txt.strip()[:600]
        elif ev_type == "assistant_message":
            txt = pl.get("text")
            if isinstance(txt, str) and txt.strip():
                priority = 70
                item["text"] = txt.strip()[:420]
        elif ev_type == "tool_end":
            is_err = pl.get("is_error") is True
            rtxt = str(pl.get("result_text") or "").strip()
            priority = 85 if is_err else 25
            item["tool_name"] = pl.get("tool_name")
            item["is_error"] = pl.get("is_error")
            if pl.get("exit_code") is not None:
                item["exit_code"] = pl.get("exit_code")
            if rtxt:
                item["result_text"] = rtxt[:300]
        elif ev_type == "file_change":
            priority = 65
            item["file_op"] = pl.get("file_op")
            item["file_path"] = pl.get("file_path")
            item["file_evidence_level"] = pl.get("file_evidence_level")
        elif ev_type == "subagent_dispatch":
            priority = 75
            item["dispatch_status"] = pl.get("dispatch_status")
            dp = pl.get("dispatch_prompt")
            if isinstance(dp, str) and dp.strip():
                item["dispatch_prompt"] = dp.strip()[:300]
        elif ev_type == "agent_settled":
            priority = 80
            item["aborted"] = pl.get("aborted")
        else:
            continue

        if priority > 0:
            scored.append((idx, priority, item))

    if len(scored) <= max_items:
        return [it for _, _, it in scored]

    # Always retain first 8, last 8, and highest-priority middle keyframes in chronological order!
    keep_idx: set[int] = set(range(8)) | set(range(len(scored) - 8, len(scored)))
    remaining = max(0, max_items - len(keep_idx))
    middle = [(pos, prio) for pos, (_, prio, _) in enumerate(scored) if pos not in keep_idx]
    middle.sort(key=lambda t: (-t[1], t[0]))
    for pos, _ in middle[:remaining]:
        keep_idx.add(pos)
    return [scored[pos][2] for pos in sorted(keep_idx)]


def _segment_deterministic_stages(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Segment canonical run into 1..7 glanceable stages (never blank when substantive events exist)."""
    substantive = [
        ev for ev in events
        if isinstance(ev, dict)
        and not is_hidden_token(ev.get("type"))
        and ev.get("type") in ("user_input", "assistant_message", "tool_start", "tool_end", "file_change", "subagent_dispatch", "subagent_result", "agent_settled")
        and not (
            ev.get("type") == "user_input"
            and isinstance(ev.get("provenance"), dict)
            and ev["provenance"].get("relay_reason") == "codex_system_wrapper"
        )
    ]
    if not substantive:
        return []

    raw_windows: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    for ev in substantive:
        ev_type = ev.get("type")
        ident = ev.get("identity") if isinstance(ev.get("identity"), dict) else {}
        is_root_ev = str(ident.get("agent_id") or "root") == "root"
        if ev_type == "user_input" and is_root_ev and _is_verified_human_input(ev) and cur:
            raw_windows.append(cur)
            cur = [ev]
            continue
        cur.append(ev)
    if cur:
        raw_windows.append(cur)

    # Single user turn with rich action sequence -> split cleanly into Request -> Action -> Outcome!
    if len(raw_windows) == 1 and len(raw_windows[0]) >= 3:
        w = raw_windows[0]
        req = [e for e in w if e.get("type") == "user_input"]
        acts = [e for e in w if e.get("type") in ("tool_start", "tool_end", "file_change", "subagent_dispatch", "subagent_result")]
        outs = [e for e in w if e.get("type") in ("assistant_message", "agent_settled")]
        if req and acts and outs:
            raw_windows = [req, acts, outs]

    # Merge excess windows cleanly so total stages never exceed _MAX_STAGES (7)
    while len(raw_windows) > _MAX_STAGES:
        # Merge the two smallest adjacent middle windows
        best_i = min(range(1, len(raw_windows) - 1), key=lambda i: len(raw_windows[i]) + len(raw_windows[i + 1]))
        raw_windows[best_i : best_i + 2] = [raw_windows[best_i] + raw_windows[best_i + 1]]

    stages: list[dict[str, Any]] = []
    for idx, win in enumerate(raw_windows, start=1):
        all_lines = [ln for e in win if (ln := get_event_line(e)) is not None]
        root_lines = [
            ln for e in win
            if str((e.get("identity") or {}).get("agent_id") or "root") == "root"
            and (ln := get_event_line(e)) is not None
        ]
        lines = root_lines or all_lines
        ev_ids = [str(e.get("event_id") or "") for e in win if e.get("event_id")]
        turn_occs: list[str] = []
        agents_in_stage: list[str] = []
        file_paths: list[str] = []
        err_count = 0
        user_txt = ""
        asst_txt = ""

        for e in win:
            ident = e.get("identity") if isinstance(e.get("identity"), dict) else {}
            pl = e.get("payload") if isinstance(e.get("payload"), dict) else {}
            t_occ = ident.get("turn_occurrence_id")
            if isinstance(t_occ, str) and t_occ and t_occ not in turn_occs:
                turn_occs.append(t_occ)
            aid = ident.get("agent_id")
            is_root_e = str(aid or "root") == "root"
            if isinstance(aid, str) and aid and aid != "root" and aid not in agents_in_stage:
                agents_in_stage.append(aid)
            if e.get("type") == "user_input" and is_root_e and _is_verified_human_input(e) and not user_txt and isinstance(pl.get("text"), str):
                user_txt = pl["text"].strip()
            elif e.get("type") == "assistant_message" and isinstance(pl.get("text"), str) and pl["text"].strip():
                asst_txt = pl["text"].strip()
            elif e.get("type") == "tool_end" and pl.get("is_error") is True:
                err_count += 1
            elif e.get("type") == "file_change" and isinstance(pl.get("file_path"), str):
                fp = pl["file_path"]
                if fp not in file_paths:
                    file_paths.append(fp)

        if user_txt:
            title = _short_title(user_txt, f"阶段 {idx}")
            kind = "request" if idx == 1 else "followup"
        elif agents_in_stage:
            title = f"子代理协作波次（{len(agents_in_stage)} 个子代理）"
            kind = "subagent_wave"
        elif file_paths:
            title = f"代码与文件改动（{len(file_paths)} 个文件）"
            kind = "action"
        elif asst_txt:
            title = _short_title(asst_txt, f"阶段 {idx} 输出")
            kind = "outcome"
        else:
            title = f"执行阶段 {idx}"
            kind = "action"

        stages.append({
            "stage_id": f"stage_{idx}",
            "order": idx,
            "kind": kind,
            "title": title,
            "move": "normal",
            "rework_from_stage_id": None,
            "line_start": min(lines) if lines else None,
            "line_end": max(lines) if lines else None,
            "event_count": len(win),
            "error_count": err_count,
            "file_paths": file_paths[:10],
            "agent_ids": agents_in_stage,
            "event_ids": ev_ids[:100],
            "turn_occurrence_ids": turn_occs,
        })
    return stages


def project_work(
    events: list[dict[str, Any]],
    *,
    agents_projection: dict[str, Any] | None = None,
    semantic_runner: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    allow_remote_cli: bool = False,
) -> dict[str, Any]:
    """Build two-stage Work projection with fail-closed L1 verbatim anchor enforcement."""
    stages = _segment_deterministic_stages(events)
    keyframes = _build_compact_keyframes(events)

    # Determine initial goal from first human user_input
    initial_goal: str | None = None
    goal_line: int | None = None
    saw_settled = False
    saw_aborted = False
    saw_shutdown = False
    saw_tool_ok = False
    saw_tool_err = False
    integrity = "COMPLETE"

    for ev in events:
        if not isinstance(ev, dict) or is_hidden_token(ev.get("type")):
            continue
        src = ev.get("source") if isinstance(ev.get("source"), dict) else {}
        if src.get("integrity") in ("TRUNCATED", "CORRUPT_TAIL_SKIPPED", "PARTIAL"):
            integrity = str(src["integrity"])
        ident = ev.get("identity") if isinstance(ev.get("identity"), dict) else {}
        is_root = str(ident.get("agent_id") or "root") == "root"
        ev_type = ev.get("type")
        pl = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
        if ev_type == "user_input":
            if is_root:
                # ANY new root user_input (interactive or RPC relay) reopens execution lifecycle after an earlier settled/aborted turn! (PR2-R2-P1-4)
                saw_settled = False
                saw_aborted = False
                saw_shutdown = False
            if is_root and _is_verified_human_input(ev) and initial_goal is None:
                txt = pl.get("text")
                if isinstance(txt, str) and txt.strip():
                    initial_goal = _short_title(txt.strip(), "未记录明确目标", max_len=120)
                    goal_line = get_event_line(ev)
        elif is_root and ev_type in ("tool_start", "tool_end", "file_change", "assistant_message", "subagent_dispatch"):
            # Active root execution after a previous settled turn means the run is back in progress! (PR2-P1-4)
            if saw_settled or saw_shutdown:
                saw_settled = False
                saw_aborted = False
                saw_shutdown = False
        elif is_root and ev_type == "agent_settled":
            saw_settled = True
            saw_aborted = pl.get("aborted") is True
        elif is_root and ev_type == "session_shutdown":
            saw_shutdown = True
        if ev_type == "tool_end":
            if pl.get("is_error") is True:
                saw_tool_err = True
            elif pl.get("is_error") is False:
                saw_tool_ok = True

    if not stages:
        run_status = "证据不足"
        outcome_verification = "UNVERIFIED"
    elif saw_aborted:
        run_status = "已中断"
        outcome_verification = "UNVERIFIED"
    elif not saw_settled and not saw_shutdown:
        run_status = "执行中"
        outcome_verification = "UNVERIFIED"
    elif saw_tool_ok and not saw_tool_err:
        run_status = "已结束（工具报通过，未独立复验）"
        outcome_verification = "TOOL_REPORTED_OK"
    else:
        run_status = "已结束（未独立复验）"
        outcome_verification = "UNVERIFIED"

    # L1 deterministic drift checks (loop + agent deviations)
    drift_info: dict[str, Any] = {
        "verdict": "UNKNOWN" if not stages else "NO_DRIFT",
        "status_label": "证据不足" if not stages else "无漂移",
        "drift_type": None,
        "summary": "当前证据不足以判断是否存在漂移" if not stages else "未观测到明确漂移或失控返工",
        "pivot_line": None,
        "anchor_line": None,
        "anchor_field": None,
        "anchor_quote": None,
        "anchor_verified": None,
        "source": "L1_DETERMINISTIC",
    }
    l1_loop = _detect_l1_strategy_loop(events)
    if l1_loop is not None:
        drift_info = {
            **l1_loop,
            "status_label": "检测到漂移",
            "anchor_verified": True,
        }
    elif agents_projection:
        # Check deterministic agent deviations ONLY when backed by a valid single-field verbatim anchor! (PR2-P1-6)
        deviant_agents = [a for a in (agents_projection.get("agents") or []) if a.get("deviation") not in (None, "NONE")]
        for da in deviant_agents:
            insp = da.get("inspector") or {}
            cand_line = None
            cand_field = None
            cand_quote = None
            cand_pivot = None
            if da["deviation"] == "SELF_REPORT_CONTRADICTS_EXIT":
                # Anchor strictly to the exact final assistant message that triggered deviation (never truncated observed_messages[:12]! PR2-R2-P1-6)
                st3 = insp.get("stage_03_outcome") or {}
                cand_line = st3.get("last_agent_message_line")
                cand_field = "text"
                cand_quote = str(st3.get("last_agent_message") or "")[:80]
                cand_pivot = cand_line
            elif da["deviation"] == "UNAUTHORIZED_WRITE":
                st1 = insp.get("stage_01_dispatch") or {}
                cand_line = st1.get("dispatch_line")
                cand_field = "dispatch_prompt"
                cand_quote = str(st1.get("dispatch_prompt") or "")[:80]
                cand_pivot = da.get("deviation_line") or cand_line
            if cand_line and cand_field and cand_quote:
                chk = resolve_verbatim_anchor(events, line=cand_line, field=cand_field, quote=cand_quote)
                if chk["valid"]:
                    drift_info = {
                        "verdict": "DRIFT",
                        "status_label": "检测到漂移",
                        "drift_type": da["deviation"].lower(),
                        "summary": f"子代理 {da['agent_id']} 触发确定性偏离：{da['deviation']}",
                        "pivot_line": cand_pivot if isinstance(cand_pivot, int) else chk["line"],
                        "anchor_line": chk["line"],
                        "anchor_field": chk["field"],
                        "anchor_quote": chk["quote"],
                        "anchor_verified": True,
                        "source": "L1_AGENT_DEVIATION",
                    }
                    break

    # Stage 2: Opt-in Semantic Refiner with STRICT fail-closed L1 Verbatim Anchor Guard!
    has_verified_l1_drift = drift_info.get("verdict") == "DRIFT" and drift_info.get("anchor_verified") is True
    semantic_meta: dict[str, Any] = {"used": False, "status": "OFFLINE_DETERMINISTIC", "l1_anchor_rejected": False}
    if stages and semantic_runner is not None and allow_remote_cli:
        skeleton_req = {
            "initial_goal": initial_goal,
            "run_status": run_status,
            "stages": [{"stage_id": s["stage_id"], "line_start": s["line_start"], "line_end": s["line_end"], "title": s["title"]} for s in stages],
            "keyframes": keyframes,
        }
        try:
            sem = semantic_runner(skeleton_req)
            if isinstance(sem, dict):
                if isinstance(sem.get("goal_summary"), str) and sem["goal_summary"].strip():
                    initial_goal = sem["goal_summary"].strip()[:160]
                verdict = sem.get("verdict")
                if verdict == "DRIFT":
                    a_line = sem.get("anchor_line")
                    a_field = sem.get("anchor_field")
                    a_quote = sem.get("anchor_quote")
                    anchor_chk = resolve_verbatim_anchor(events, line=a_line, field=a_field, quote=a_quote)
                    if anchor_chk["valid"]:
                        p_line = sem.get("pivot_line")
                        pivot_line = p_line if isinstance(p_line, int) and not isinstance(p_line, bool) else a_line
                        drift_info = {
                            "verdict": "DRIFT",
                            "status_label": "检测到漂移",
                            "drift_type": str(sem.get("drift_type") or "semantic_drift"),
                            "summary": str(sem.get("summary") or "检测到语义漂移拐点")[:240],
                            "pivot_line": pivot_line,
                            "anchor_line": anchor_chk["line"],
                            "anchor_field": anchor_chk["field"],
                            "anchor_quote": anchor_chk["quote"],
                            "anchor_verified": True,
                            "source": "L2_SEMANTIC_VERIFIED",
                        }
                        semantic_meta = {"used": True, "status": "APPLIED", "l1_anchor_rejected": False}
                    else:
                        # Fail-closed L1 guard: unanchored semantic DRIFT claim is NEVER promoted!
                        semantic_meta = {
                            "used": True,
                            "status": f"ANCHOR_REJECTED:{anchor_chk['reason']}",
                            "l1_anchor_rejected": True,
                        }
                        if not has_verified_l1_drift:
                            drift_info = {
                                "verdict": "UNKNOWN",
                                "status_label": "证据不足",
                                "drift_type": None,
                                "summary": "语义判断缺少有效单字段逐字证据，已按 L1 门禁降级为证据不足",
                                "pivot_line": None,
                                "anchor_line": None,
                                "anchor_field": None,
                                "anchor_quote": None,
                                "anchor_verified": False,
                                "source": "L1_FALLBACK_UNANCHORED",
                            }
                elif verdict in ("NO_DRIFT", "UNKNOWN"):
                    if not has_verified_l1_drift:
                        drift_info = {
                            "verdict": verdict,
                            "status_label": "无漂移" if verdict == "NO_DRIFT" else "证据不足",
                            "drift_type": None,
                            "summary": str(sem.get("summary") or ("未观测到漂移" if verdict == "NO_DRIFT" else "证据不足"))[:240],
                            "pivot_line": None,
                            "anchor_line": None,
                            "anchor_field": None,
                            "anchor_quote": None,
                            "anchor_verified": None,
                            "source": "L2_SEMANTIC_VERIFIED",
                        }
                    semantic_meta = {"used": True, "status": "APPLIED", "l1_anchor_rejected": False}

                # Attach validated stage titles / pivot annotations
                sem_stages = sem.get("stage_titles")
                if isinstance(sem_stages, dict):
                    for st in stages:
                        new_t = sem_stages.get(st["stage_id"])
                        if isinstance(new_t, str) and new_t.strip():
                            st["title"] = new_t.strip()[:60]
        except Exception as exc:
            semantic_meta = {"used": False, "status": f"FALLBACK_DETERMINISTIC:{type(exc).__name__}", "l1_anchor_rejected": False}

    # Mark the stage containing `pivot_line` with `move="pivot"` for 10-second visual focus
    pivot_ln = drift_info.get("pivot_line")
    if drift_info.get("verdict") == "DRIFT" and isinstance(pivot_ln, int):
        for st in stages:
            if isinstance(st["line_start"], int) and isinstance(st["line_end"], int) and st["line_start"] <= pivot_ln <= st["line_end"]:
                st["move"] = "pivot"
                break

    return {
        "schema_version": "prc.work_projection.v1",
        "initial_goal": initial_goal or "未提供初始目标",
        "goal_line": goal_line,
        "run_status": run_status,
        "stream_integrity": integrity,
        "outcome": {
            "verification_status": outcome_verification,
            "verified_outcome": False,
            "aborted": saw_aborted,
        },
        "drift": drift_info,
        "stages": stages,
        "keyframes_count": len(keyframes),
        "compact_keyframes": keyframes,
        "semantic_enrichment": semantic_meta,
    }
