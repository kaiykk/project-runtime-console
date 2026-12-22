"""Honest Post-Apply Recurrence Audit Engine (PR-3).

Implements `docs/PRC_V1_SPEC.md` §4.3 & §5.3:
- Order-independent, commutative session-level aggregation across post-apply sessions (`ts > applied_at`).
- Strict 6-state honesty model:
    * `REVERTED`: Rule was undone (halts recurrence tracking).
    * `RECURRED`: Verified post-apply hit by a registered detector in an applicable session.
    * `INCONCLUSIVE`: Unregistered/unsupported detector, OR zero hits while ANY applicable post-apply
      session has missing logs, truncated/partial integrity, zero events, or unknown/false `rule_loaded`.
    * `NO_RECURRENCE_OBSERVED`: Complete window (`incomplete_or_unloaded_sessions == 0`) with
      `verified_clean_sessions >= min_applicable_sessions` (default 3) and 0 hits.
      NEVER falsely promoted to causal `EFFECTIVE`!
    * `WATCHING`: Complete window with 0 hits and `< min_applicable_sessions` verified clean sessions.
- Works uniformly over both canonical `prc.events.v1` session bundles and lightweight Eval dicts.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable

from packages.importers.canonical import canonical_json_str, is_hidden_token
from packages.projection.agents import project_agents
from packages.projection.trace import get_event_line
from packages.projection.work import _detect_l1_strategy_loop


def _parse_utc_dt(ts: str | None) -> datetime | None:
    """Parse ISO-8601 timestamp into timezone-aware UTC datetime for exact chronological comparison (PR3-R1-P1-04)."""
    if not isinstance(ts, str) or not ts.strip():
        return None
    try:
        s = ts.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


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
        return any(_has_hidden_reasoning(x, depth + 1) for x in obj)
    return False


def _ev_payload(ev: dict[str, Any]) -> dict[str, Any]:
    pl = ev.get("payload")
    return pl if isinstance(pl, dict) else ev


def _detect_no_such_file(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    for ev in events:
        if ev.get("type") != "tool_end":
            continue
        pl = _ev_payload(ev)
        if pl.get("is_error") is not True:
            continue
        rtxt = pl.get("result_text")
        if not isinstance(rtxt, str):
            continue
        low = rtxt.lower()
        if "no such file or directory" in low or "enoent" in low:
            hits.append({
                "event_id": ev.get("event_id"),
                "line": get_event_line(ev),
                "field": "result_text",
                "quote": rtxt.strip().splitlines()[0][:100],
            })
    return hits


def _detect_unauthorized_write(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    ag = project_agents(events, allow_remote_cli=False)
    for a in ag.get("agents") or []:
        if a.get("deviation") == "UNAUTHORIZED_WRITE":
            hits.append({
                "event_id": (a.get("inspector") or {}).get("stage_01_dispatch", {}).get("dispatch_event_id"),
                "line": a.get("deviation_line"),
                "agent_id": a.get("agent_id"),
                "quote": f"UNAUTHORIZED_WRITE:{a.get('agent_id')}",
            })
    sa = ag.get("single_agent_inspector")
    if isinstance(sa, dict) and sa.get("deviation") == "UNAUTHORIZED_WRITE":
        hits.append({"event_id": None, "line": None, "agent_id": "root", "quote": "UNAUTHORIZED_WRITE:root"})
    return hits


def _detect_self_report_contradicts_exit(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    ag = project_agents(events, allow_remote_cli=False)
    for a in ag.get("agents") or []:
        if a.get("deviation") == "SELF_REPORT_CONTRADICTS_EXIT":
            st3 = (a.get("inspector") or {}).get("stage_03_outcome") or {}
            hits.append({
                "event_id": st3.get("last_agent_message_event_id"),
                "line": st3.get("last_agent_message_line"),
                "field": "text",
                "quote": str(st3.get("last_agent_message") or "")[:100],
            })
    sa = ag.get("single_agent_inspector")
    if isinstance(sa, dict) and sa.get("deviation") == "SELF_REPORT_CONTRADICTS_EXIT":
        msg = (sa.get("stage_03_last_message") or {}).get("message") or {}
        hits.append({
            "event_id": msg.get("event_id"),
            "line": msg.get("line"),
            "field": "text",
            "quote": str(msg.get("text") or "")[:100],
        })
    return hits


def _detect_repeated_strategy_loop(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    loop = _detect_l1_strategy_loop(events)
    if loop is None:
        return []
    return [{
        "event_id": None,
        "line": loop.get("anchor_line"),
        "field": loop.get("anchor_field"),
        "quote": loop.get("anchor_quote"),
    }]


DETECTOR_REGISTRY: dict[str, Callable[[list[dict[str, Any]]], list[dict[str, Any]]]] = {
    "deterministic:no_such_file": _detect_no_such_file,
    "deterministic:unauthorized_write": _detect_unauthorized_write,
    "deterministic:self_report_contradicts_exit": _detect_self_report_contradicts_exit,
    "deterministic:repeated_strategy_loop": _detect_repeated_strategy_loop,
}


def _session_ts_dt(sess: dict[str, Any]) -> datetime | None:
    """Extract parsed UTC timestamp from session metadata or latest canonical event timing (PR3-R1-P1-04)."""
    dt = _parse_utc_dt(sess.get("ts"))
    if dt is not None:
        return dt
    best: datetime | None = None
    for ev in sess.get("events") or []:
        if isinstance(ev, dict):
            timing = ev.get("timing")
            if isinstance(timing, dict):
                ev_dt = _parse_utc_dt(timing.get("ts_utc"))
                if ev_dt is not None and (best is None or ev_dt > best):
                    best = ev_dt
    return best


def _session_integrity_degraded(sess: dict[str, Any]) -> bool:
    if sess.get("logs_missing") is True:
        return True
    integ = str(sess.get("integrity") or "COMPLETE").upper()
    if integ in ("TRUNCATED", "CORRUPT_TAIL_SKIPPED", "PARTIAL"):
        return True
    for ev in sess.get("events") or []:
        if isinstance(ev, dict):
            src = ev.get("source")
            if isinstance(src, dict) and str(src.get("integrity") or "COMPLETE").upper() in ("TRUNCATED", "CORRUPT_TAIL_SKIPPED", "PARTIAL"):
                return True
            priv = ev.get("privacy")
            if isinstance(priv, dict) and priv.get("truncated") is True:
                return True
    return False


def _session_event_dedup_key(ev: dict[str, Any]) -> str:
    """Full canonical JSON dedup key so conflicting fields (e.g. authorization_boundary) never collapse order-dependently! (PR3-R1-P1-05)"""
    return canonical_json_str(ev)


def audit_rule_recurrence(
    rule: dict[str, Any],
    sessions: list[dict[str, Any]],
    *,
    min_applicable_sessions: int | None = None,
) -> dict[str, Any]:
    """Order-independent, fail-closed recurrence audit over post-apply sessions (Spec §4.3)."""
    rule_id = str(rule.get("rule_id") or "")
    min_req = int(min_applicable_sessions if min_applicable_sessions is not None else (rule.get("min_applicable_sessions") or 3))
    if str(rule.get("status") or "ACTIVE").upper() == "REVERTED":
        return {
            "rule_id": rule_id,
            "status": "REVERTED",
            "reason": "RULE_REVERTED",
            "post_hits": 0,
            "verified_clean_sessions": 0,
            "incomplete_or_unloaded_sessions": 0,
            "applicable_sessions": 0,
            "hit_evidence": [],
        }

    detector_id = str(rule.get("detector") or "").strip()
    detector_fn = DETECTOR_REGISTRY.get(detector_id)
    if detector_fn is None:
        return {
            "rule_id": rule_id,
            "status": "INCONCLUSIVE",
            "reason": "UNKNOWN_DETECTOR",
            "detector": detector_id,
            "post_hits": 0,
            "verified_clean_sessions": 0,
            "incomplete_or_unloaded_sessions": 0,
            "applicable_sessions": 0,
            "hit_evidence": [],
        }

    applied_at = str(rule.get("applied_at") or "").strip()
    applied_dt = _parse_utc_dt(applied_at)
    if applied_dt is None:
        return {
            "rule_id": rule_id,
            "detector": detector_id,
            "status": "INCONCLUSIVE",
            "reason": "MISSING_OR_INVALID_APPLIED_AT",
            "post_hits": 0,
            "verified_clean_sessions": 0,
            "incomplete_or_unloaded_sessions": 0,
            "applicable_sessions": 0,
            "hit_evidence": [],
        }
    rule_project = rule.get("project_id")
    rule_project_key = str(rule.get("target_project_key") or rule.get("project_key") or "").strip()
    grouped: dict[str, list[dict[str, Any]]] = {}
    for s in sessions or []:
        if not isinstance(s, dict):
            continue
        sid = str(s.get("session_id") or "").strip()
        if not sid:
            continue
        sess_dt = _session_ts_dt(s)
        if sess_dt is None or sess_dt <= applied_dt:
            continue
        grouped.setdefault(sid, []).append(s)

    total_hits = 0
    verified_clean_sessions = 0
    incomplete_or_unloaded_sessions = 0
    applicable_sessions = 0
    hit_evidence: list[dict[str, Any]] = []

    for sid in sorted(grouped.keys()):
        raw_records = grouped[sid]
        # Exclude records explicitly marked `applicable=False` or belonging to another repo (`project_key` first, then `project_id`)! (P0-02)
        records: list[dict[str, Any]] = []
        for r in raw_records:
            if r.get("applicable", True) is False:
                continue
            r_pk = str(r.get("project_key") or "").strip()
            if rule_project_key and rule_project_key != "UNSCOPED" and r_pk and r_pk != "UNSCOPED":
                if r_pk != rule_project_key:
                    continue
            elif isinstance(rule_project, str) and rule_project.strip():
                rp = r.get("project_id")
                if isinstance(rp, str) and rp.strip() and rp.strip() != rule_project.strip():
                    continue
            records.append(r)
        if not records:
            continue
        applicable_sessions += 1

        # Commutative, permutation-invariant deduplication & per-event `ts > applied_dt` filtering! (PR3-R1-P1-05 / PR3-R2-P1-04)
        seen_keys: set[str] = set()
        clean_events_with_key: list[tuple[tuple[int, int, str, str], dict[str, Any]]] = []
        for r in records:
            for ev in r.get("events") or []:
                if not isinstance(ev, dict):
                    continue
                if is_hidden_token(ev.get("type")) or _has_hidden_reasoning(ev):
                    continue
                ev_lin = ev.get("lineage")
                if isinstance(ev_lin, dict) and str(ev_lin.get("link_strength") or "").upper() == "UNRESOLVED":
                    continue
                # Exclude pre-apply historical events even inside a session that spans `applied_at`!
                ev_timing = ev.get("timing") if isinstance(ev.get("timing"), dict) else {}
                ev_dt = _parse_utc_dt(ev_timing.get("ts_utc")) or _parse_utc_dt(ev.get("ts"))
                if ev_dt is not None and ev_dt <= applied_dt:
                    continue
                ek = _session_event_dedup_key(ev)
                if ek in seen_keys:
                    continue
                seen_keys.add(ek)
                sort_k = (get_event_line(ev) or 0, int(ev.get("record_ordinal") or 0), str(ev.get("event_id") or ""), ek)
                clean_events_with_key.append((sort_k, ev))

        clean_events_with_key.sort(key=lambda pair: pair[0])
        clean_events = [ev for _, ev in clean_events_with_key]
        sess_hits = detector_fn(clean_events)
        if sess_hits:
            total_hits += len(sess_hits)
            for h in sess_hits:
                hit_evidence.append({"session_id": sid, **h})
            continue

        degraded = any(_session_integrity_degraded(r) for r in records)
        has_events = len(clean_events) > 0
        has_explicit_true = any(r.get("rule_loaded") is True for r in records)
        has_bad_loaded = any(r.get("rule_loaded") is not True for r in records if "rule_loaded" in r)
        rule_loaded_ok = has_explicit_true and not has_bad_loaded

        if degraded or not has_events or not rule_loaded_ok:
            incomplete_or_unloaded_sessions += 1
        else:
            verified_clean_sessions += 1

    if total_hits > 0:
        status = "RECURRED"
        reason = "VERIFIED_POST_APPLY_HIT"
    elif incomplete_or_unloaded_sessions > 0:
        status = "INCONCLUSIVE"
        reason = "INCOMPLETE_OR_UNLOADED_WINDOW"
    elif verified_clean_sessions >= min_req:
        status = "NO_RECURRENCE_OBSERVED"
        reason = "COMPLETE_CLEAN_WINDOW"
    else:
        status = "WATCHING"
        reason = "BELOW_MIN_APPLICABLE_SESSIONS"

    return {
        "rule_id": rule_id,
        "detector": detector_id,
        "status": status,
        "reason": reason,
        "post_hits": total_hits,
        "verified_clean_sessions": verified_clean_sessions,
        "incomplete_or_unloaded_sessions": incomplete_or_unloaded_sessions,
        "applicable_sessions": applicable_sessions,
        "min_applicable_sessions": min_req,
        "hit_evidence": hit_evidence[:20],
    }
