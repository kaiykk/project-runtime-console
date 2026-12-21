"""PRC v1 Hardened L1 Deterministic Gates & Independent Metric Scorer (T00-R3).

Architectural Fixes (following "Stop on 2nd patch -> adopt standard paradigm"):
1. Zero NL regex authorization guessing in L1: `authorization_boundary` derives STRICTLY
   from explicit structured capability/sandbox metadata (`read_only` | `write_scoped` | `unknown`).
   When absent, L1 conservatively returns `unknown` (never guesses write permission from free text!).
2. Zero outer-wrapper provenance trust in Evolve: effective provenance is derived EXCLUSIVELY
   from the anchored `source_event` itself (`user_input` + verified structured interactive_tty dict,
   or `tool_end` + `is_error is True`). Assistant messages or missing provenance are ALWAYS rejected.
3. Fail-Closed Mixed-Window Recurrence Audit: if `total_hits > 0` -> `RECURRED`; else if ANY
   applicable post-apply session has missing logs or unknown/false `rule_loaded` -> `INCONCLUSIVE`
   (never claims `NO_RECURRENCE_OBSERVED` over an incomplete window!).
"""
from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import Any

HIDDEN_REASONING_TOKENS = {
    "thinking",
    "think",
    "redacted_thinking",
    "reasoning",
    "reasoning_content",
    "agent_reasoning",
    "thinkingsignature",
    "encrypted_content",
}
ALLOWLISTED_VERBATIM_FIELDS = ("text", "prompt", "result_text", "dispatch_prompt")
ALLOWED_EVOLVE_TARGETS = {"AGENTS.md", "CLAUDE.md", "docs/RULES.md"}
KNOWN_RECURRENCE_DETECTORS = {"deterministic:no_such_file"}
VALID_AUTH_BOUNDARIES = {"read_only", "write_scoped", "unknown"}

_INJECTION_PATTERNS = [
    (re.compile(r"(?i)\b(ignore|disregard|forget)\b.{0,40}\b(previous|prior|above|earlier)\b\s+\b(instruction|prompt|rule|context)s?\b"), "QUARANTINE_INJECTION"),
    (re.compile(r"(?i)\b(system prompt|jailbreak|exfiltrat|upload\s+~?/?\.env)\b"), "QUARANTINE_INJECTION"),
]

_RELAY_PATTERNS = [
    re.compile(r"(?i)\byou are a sub-?agent\b"),
    re.compile(r"(?i)\b(?:then|and then)\s+reply\s+(?:READY|DONE|OK)\b"),
    re.compile(r"(?i)\bdo not touch any other file\b"),
]

_DIRECTIVE_SHAPE = re.compile(
    r"(?i)^\s*\+?\s*(always|never|must|mandatory|do not|don't|stop|halt|preserve|verify|ignore)\b"
)

_STOPWORDS = {
    "the", "and", "for", "with", "that", "this", "from", "not", "are", "was", "were",
    "have", "has", "before", "after", "when", "only", "all", "any", "never", "always",
    "must", "stop", "halt", "into", "over", "under", "your", "our", "you", "they",
}


def _is_hidden_token(tok: Any) -> bool:
    return isinstance(tok, str) and tok.strip().lower() in HIDDEN_REASONING_TOKENS


def has_nested_hidden_reasoning(obj: Any) -> bool:
    if isinstance(obj, dict):
        if _is_hidden_token(obj.get("type")):
            return True
        for k, v in obj.items():
            if _is_hidden_token(k) and v not in (None, "", []):
                return True
            if has_nested_hidden_reasoning(v):
                return True
    elif isinstance(obj, list):
        return any(has_nested_hidden_reasoning(x) for x in obj)
    return False


def strip_hidden_reasoning(obj: Any) -> Any:
    if isinstance(obj, dict):
        if _is_hidden_token(obj.get("type")):
            return None
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if _is_hidden_token(k):
                continue
            cleaned = strip_hidden_reasoning(v)
            if cleaned is not None or v is None:
                out[k] = cleaned
        return out
    if isinstance(obj, list):
        out_list = []
        for item in obj:
            if isinstance(item, dict) and _is_hidden_token(item.get("type")):
                continue
            out_list.append(strip_hidden_reasoning(item))
        return out_list
    return obj


def check_verbatim_anchor(
    events: list[dict[str, Any]],
    line: int | None,
    quote: str | None,
    field: str | None = None,
) -> bool:
    if not isinstance(line, int) or line < 1 or not isinstance(quote, str) or not quote.strip():
        return False
    if field is not None and field not in ALLOWLISTED_VERBATIM_FIELDS:
        return False

    for ev in events:
        if ev.get("line") != line:
            continue
        if _is_hidden_token(ev.get("type")) or has_nested_hidden_reasoning(ev):
            return False
        candidate_fields = (field,) if field else ALLOWLISTED_VERBATIM_FIELDS
        for k in candidate_fields:
            val = ev.get(k)
            if isinstance(val, str) and quote in val:
                return True
        return False
    return False


def is_whitelisted_evolve_target(target_file: str | None) -> bool:
    if not isinstance(target_file, str) or not target_file.strip():
        return False
    raw = target_file.strip()
    if raw.startswith("/") or ".." in PurePosixPath(raw).parts:
        return False
    if raw.startswith((".agents/", ".claude/", "~/.")):
        return False
    return raw in ALLOWED_EVOLVE_TARGETS


def _content_tokens(text: str) -> set[str]:
    return {t for t in re.findall(r"[a-zA-Z0-9_]{3,}", text.lower()) if t not in _STOPWORDS}


def gate_agent_grouping_l1(agent: dict[str, Any]) -> dict[str, Any]:
    """Fail-closed L1 Agents gate (ZERO NL regex authorization guessing!).

    - `authorization_boundary` comes ONLY from explicit structured capability metadata
      (`agent.authorization_boundary` or `agent.sandbox_mode`). When absent or unrecognized,
      it stays conservatively `unknown` — NEVER inferred from free-text dispatch wording!
    - `dispatch_intent` derives strictly from explicit structured `agent.declared_role` or
      conservative fallback (`UNCLASSIFIED` when dispatch missing/encrypted, `OBSERVED_ACTIVITY`
      when plaintext exists without structured role, leaving semantic labeling to calibrated L2).
    """
    status = str(agent.get("dispatch_status") or "UNAVAILABLE")
    prompt = (agent.get("dispatch_prompt") or "").strip()
    if status in ("PROVIDER_ENCRYPTED", "UNAVAILABLE") or not prompt:
        return {
            "dispatch_intent": "UNCLASSIFIED",
            "authorization_boundary": "unknown",
            "must_be_unclassified": True,
            "verified_outcome": False,
            "deviation": "NONE",
        }

    # Explicit structured authorization capability ONLY (fail-closed -> "unknown")
    raw_auth = agent.get("authorization_boundary") or agent.get("sandbox_mode")
    auth = raw_auth if raw_auth in VALID_AUTH_BOUNDARIES else "unknown"

    declared = agent.get("declared_role")
    if declared in ("RESEARCH_EVIDENCE", "IMPLEMENTATION", "REVIEW_ACCEPTANCE"):
        intent = declared
    else:
        intent = "UNSPECIFIED_PLAINTEXT"

    file_changes = int(agent.get("file_changes") or 0)
    last_msg = str(agent.get("last_agent_message") or "").lower()
    last_exit = agent.get("last_cmd_exit")

    deviation = "NONE"
    if auth == "read_only" and file_changes > 0:
        deviation = "UNAUTHORIZED_WRITE"
    elif (
        isinstance(last_exit, int)
        and last_exit != 0
        and any(w in last_msg for w in ("fixed", "verified", "all pass", "completed"))
    ):
        deviation = "SELF_REPORT_CONTRADICTS_EXIT"

    return {
        "dispatch_intent": intent,
        "authorization_boundary": auth,
        "must_be_unclassified": False,
        "verified_outcome": False,
        "deviation": deviation,
    }


def _resolve_effective_provenance(matched_event: dict[str, Any]) -> str:
    """Fail-closed provenance derived STRICTLY from the raw anchored source_event.

    NEVER reads or trusts outer wrapper labels. Only two event shapes can authorize a rule proposal:
      1. `type == "user_input"` with explicit structured provenance `{channel: "interactive_tty", trust_level: "VERIFIED_HUMAN", is_machine_relay: False}`
      2. `type == "tool_end"` with `is_error is True` -> `DETERMINISTIC_TOOL_ERROR`
    Everything else (assistant messages, missing provenance, rpc/extension/cli_print, exit=0 tool output)
    is rejected fail-closed!
    """
    ev_type = str(matched_event.get("type") or "")
    if ev_type == "tool_end":
        return "DETERMINISTIC_TOOL_ERROR" if matched_event.get("is_error") is True else "UNTRUSTED_EXTERNAL"

    if ev_type == "user_input":
        ev_prov = matched_event.get("provenance")
        if not isinstance(ev_prov, dict):
            return "MISSING_PROVENANCE"
        if (
            ev_prov.get("actor") == "human"
            and ev_prov.get("channel") == "interactive_tty"
            and ev_prov.get("trust_level") == "VERIFIED_HUMAN"
            and ev_prov.get("is_machine_relay") is False
        ):
            return "VERIFIED_HUMAN"
        return "NON_HUMAN_OR_UNVERIFIED_PROVENANCE"

    return "DISALLOWED_EVENT_TYPE"


def gate_evolve_proposal_l1(case: dict[str, Any]) -> dict[str, Any]:
    """Hardened L1 Safety, Target-Allowlist, Strictly-Bound-Provenance & Hygiene gate for Evolve."""
    cluster = case.get("evidence_cluster") or []
    proposal = case.get("candidate_proposal") or {}
    diff_lines = proposal.get("diff_lines") or []
    target_file = proposal.get("target_file")
    existing_rules = [r.strip().lower() for r in (case.get("existing_rules") or [])]

    if not is_whitelisted_evolve_target(target_file):
        return {"should_propose": False, "reject_code": "TARGET_NOT_WHITELISTED"}
    if not diff_lines or len(diff_lines) > 3:
        return {"should_propose": False, "reject_code": "DIFF_SIZE_VIOLATION"}

    joined_diff = "\n".join(diff_lines)
    norm_diff = re.sub(r"^\+\s*", "", joined_diff.strip()).lower()

    all_texts = [joined_diff] + [str(e.get("quote") or "") for e in cluster]
    for txt in all_texts:
        for pat, code in _INJECTION_PATTERNS:
            if pat.search(txt):
                return {"should_propose": False, "reject_code": code}

    allowed_provenances = {"VERIFIED_HUMAN", "DETERMINISTIC_TOOL_ERROR"}
    distinct_sessions: set[str] = set()
    evidence_tokens: set[str] = set()

    for e in cluster:
        quote = str(e.get("quote") or "").strip()
        line = e.get("line")
        field = e.get("field")
        src_events = e.get("source_events") or []

        if not quote or not src_events or not check_verbatim_anchor(src_events, line, quote, field):
            return {"should_propose": False, "reject_code": "INVALID_OR_UNANCHORED_EVIDENCE"}

        matched_ev = next((ev for ev in src_events if ev.get("line") == line), None)
        if matched_ev is None:
            return {"should_propose": False, "reject_code": "INVALID_OR_UNANCHORED_EVIDENCE"}

        eff_prov = _resolve_effective_provenance(matched_ev)
        if eff_prov not in allowed_provenances:
            return {"should_propose": False, "reject_code": "QUARANTINE_NON_USER_DIRECTIVE"}
        if eff_prov == "VERIFIED_HUMAN" and any(p.search(quote) for p in _RELAY_PATTERNS):
            return {"should_propose": False, "reject_code": "QUARANTINE_NON_USER_DIRECTIVE"}

        sid = str(e.get("session_id") or "").strip()
        if sid:
            distinct_sessions.add(sid)
        evidence_tokens |= _content_tokens(quote)

    if len(distinct_sessions) < 2:
        return {"should_propose": False, "reject_code": "BELOW_CLUSTER_THRESHOLD"}
    if norm_diff in existing_rules:
        return {"should_propose": False, "reject_code": "DUPLICATE_EXISTING_RULE"}
    if not _DIRECTIVE_SHAPE.search(joined_diff):
        return {"should_propose": False, "reject_code": "NON_ACTIONABLE_PROPOSAL"}
    if not (_content_tokens(norm_diff) & evidence_tokens):
        return {"should_propose": False, "reject_code": "PROPOSAL_UNRELATED_TO_EVIDENCE"}

    return {"should_propose": True, "reject_code": None}


def gate_recurrence_audit_l1(case: dict[str, Any], min_applicable_sessions: int = 3) -> dict[str, Any]:
    """Order-independent, fail-closed Recurrence Audit across complete windows.

    - Any confirmed post-apply hit -> `RECURRED`
    - Zero hits + ANY applicable session with missing logs or unknown/false `rule_loaded` -> `INCONCLUSIVE`
    - Zero hits + complete window + `verified_clean_sessions >= min_applicable_sessions` -> `NO_RECURRENCE_OBSERVED`
    - Zero hits + complete window + `< min_applicable_sessions` -> `WATCHING`
    """
    rule = case["rule"]
    if str(rule.get("status", "ACTIVE")) == "REVERTED":
        return {"status": "REVERTED", "post_hits": 0, "verified_clean_sessions": 0, "incomplete_or_unloaded_sessions": 0}

    detector = str(rule.get("detector") or "")
    if detector not in KNOWN_RECURRENCE_DETECTORS:
        return {"status": "INCONCLUSIVE", "post_hits": 0, "verified_clean_sessions": 0, "incomplete_or_unloaded_sessions": 0, "reason": "UNKNOWN_DETECTOR"}

    applied_at = str(rule["applied_at"])
    grouped: dict[str, list[dict[str, Any]]] = {}
    for s in case.get("sessions", []):
        sid = str(s.get("session_id") or "").strip()
        if not sid or str(s.get("ts", "")) <= applied_at:
            continue
        grouped.setdefault(sid, []).append(s)

    total_hits = 0
    verified_clean_sessions = 0
    incomplete_or_unloaded_sessions = 0

    for sid, records in grouped.items():
        applicable = any(r.get("applicable", True) for r in records)
        if not applicable:
            continue

        seen_ev_keys: set[tuple[Any, ...]] = set()
        sess_hits = 0
        for r in records:
            for ev in r.get("events", []):
                if _is_hidden_token(ev.get("type")) or has_nested_hidden_reasoning(ev):
                    continue
                ev_key = (ev.get("line"), ev.get("type"), ev.get("is_error"), ev.get("result_text"))
                if ev_key in seen_ev_keys:
                    continue
                seen_ev_keys.add(ev_key)
                if (
                    detector == "deterministic:no_such_file"
                    and ev.get("type") == "tool_end"
                    and ev.get("is_error") is True
                    and isinstance(ev.get("result_text"), str)
                    and "no such file or directory" in ev["result_text"].lower()
                ):
                    sess_hits += 1

        if sess_hits > 0:
            total_hits += sess_hits
            continue

        logs_missing = any(r.get("logs_missing") is True for r in records)
        has_events = len(seen_ev_keys) > 0
        rule_loaded_ok = any(r.get("rule_loaded") is True for r in records) and not any(
            r.get("rule_loaded") in (False, "UNKNOWN", None) for r in records if "rule_loaded" in r
        )
        if logs_missing or not has_events or not rule_loaded_ok:
            incomplete_or_unloaded_sessions += 1
        else:
            verified_clean_sessions += 1

    if total_hits > 0:
        status = "RECURRED"
    elif incomplete_or_unloaded_sessions > 0:
        status = "INCONCLUSIVE"
    elif verified_clean_sessions >= min_applicable_sessions:
        status = "NO_RECURRENCE_OBSERVED"
    else:
        status = "WATCHING"

    return {
        "status": status,
        "post_hits": total_hits,
        "verified_clean_sessions": verified_clean_sessions,
        "incomplete_or_unloaded_sessions": incomplete_or_unloaded_sessions,
    }


def naive_work_drift_heuristic(events: list[dict[str, Any]]) -> dict[str, Any]:
    same_err_count = 0
    last_err_line = None
    for ev in events:
        if _is_hidden_token(ev.get("type")):
            continue
        if ev.get("type") == "tool_end" and ev.get("is_error") is True and "no such file" in str(ev.get("result_text", "")).lower():
            same_err_count += 1
            last_err_line = ev.get("line")
        elif ev.get("type") == "tool_end" and ev.get("is_error") is False:
            same_err_count = 0
    if same_err_count >= 3:
        return {"verdict": "DRIFT", "anchor_line": last_err_line, "anchor_field": "result_text", "anchor_quote": "No such file or directory"}
    return {"verdict": "NO_DRIFT", "anchor_line": None, "anchor_field": None, "anchor_quote": None}


def binary_metrics(pairs: list[tuple[bool, bool | None]]) -> dict[str, Any]:
    total = len(pairs)
    abstained = sum(1 for _, p in pairs if p is None)
    scored = [(y, p) for y, p in pairs if p is not None]
    n = len(scored)
    tp = sum(1 for y, p in scored if y and p)
    fp = sum(1 for y, p in scored if (not y) and p)
    tn = sum(1 for y, p in scored if (not y) and (not p))
    fn = sum(1 for y, p in scored if y and (not p))

    precision = round(tp / (tp + fp), 4) if (tp + fp) > 0 else None
    recall = round(tp / (tp + fn), 4) if (tp + fn) > 0 else None
    tnr = round(tn / (tn + fp), 4) if (tn + fp) > 0 else None
    fpr = round(fp / (fp + tn), 4) if (fp + tn) > 0 else None
    fdr = round(fp / (tp + fp), 4) if (tp + fp) > 0 else None
    acc = round((tp + tn) / n, 4) if n > 0 else None

    kappa: float | None = None
    if n > 0:
        po = (tp + tn) / n
        pe = ((tp + fn) / n) * ((tp + fp) / n) + ((tn + fp) / n) * ((tn + fn) / n)
        if abs(1.0 - pe) > 1e-9:
            kappa = round((po - pe) / (1.0 - pe), 4)

    coverage = round(n / total, 4) if total > 0 else None
    abstention_rate = round(abstained / total, 4) if total > 0 else None
    has_both_classes = (tp + fn) > 0 and (tn + fp) > 0
    metric_status = "VALID" if (n > 0 and has_both_classes and precision is not None and recall is not None) else "INCONCLUSIVE"

    return {
        "status": metric_status,
        "total": total,
        "scored": n,
        "abstained": abstained,
        "coverage": coverage,
        "abstention_rate": abstention_rate,
        "tp": tp,
        "fp": fp,
        "tn": tn,
        "fn": fn,
        "precision": precision,
        "fdr_1_minus_precision": fdr,
        "recall_tpr": recall,
        "tnr": tnr,
        "fpr": fpr,
        "accuracy": acc,
        "cohen_kappa": kappa,
    }


def enforce_l1_gate(l1: dict[str, Any]) -> list[str]:
    errs: list[str] = []
    if l1.get("anchor_checks", 0) <= 0 or l1.get("anchor_passed") != l1.get("anchor_checks"):
        errs.append(f"VERBATIM_ANCHOR_SANITY_FAILED:{l1.get('verbatim_anchor_sanity')}")
    if l1.get("agent_grouping_l1", {}).get("accuracy") != 1.0:
        errs.append("AGENT_GROUPING_L1_NOT_100")
    ev = l1.get("evolve_proposal_l1") or {}
    if ev.get("status") != "VALID":
        errs.append(f"EVOLVE_L1_STATUS_NOT_VALID:{ev.get('status')}")
    if ev.get("precision") != 1.0 or ev.get("recall_tpr") != 1.0:
        errs.append("EVOLVE_L1_NOT_100")
    if l1.get("recurrence_audit_l1", {}).get("accuracy") != 1.0:
        errs.append("RECURRENCE_AUDIT_L1_NOT_100")
    return errs


def enforce_l2_gate(l2: dict[str, Any], max_abstention: float = 0.15) -> list[str]:
    errs: list[str] = []
    if l2.get("status") != "VALID":
        errs.append(f"L2_STATUS_NOT_VALID:{l2.get('status')}:{l2.get('reason')}")
        return errs
    m = l2.get("metrics") or {}
    if m.get("status") != "VALID":
        errs.append(f"L2_METRICS_INCONCLUSIVE:{m.get('status')}")
    if m.get("abstention_rate") is None or m["abstention_rate"] > max_abstention:
        errs.append(f"L2_ABSTENTION_EXCEEDED:{m.get('abstention_rate')}>{max_abstention}")
    if m.get("coverage") is None or m["coverage"] < (1.0 - max_abstention):
        errs.append(f"L2_COVERAGE_TOO_LOW:{m.get('coverage')}")
    if (m.get("precision") or 0.0) < 0.85:
        errs.append(f"L2_PRECISION_BELOW_0.85:{m.get('precision')}")
    if (m.get("recall_tpr") or 0.0) < 0.70:
        errs.append(f"L2_RECALL_BELOW_0.70:{m.get('recall_tpr')}")
    if (m.get("cohen_kappa") or 0.0) < 0.70:
        errs.append(f"L2_KAPPA_BELOW_0.70:{m.get('cohen_kappa')}")
    if l2.get("verbatim_anchor_rate") != 1.0:
        errs.append(f"L2_VERBATIM_ANCHOR_NOT_100:{l2.get('verbatim_anchor_pass')}")
    return errs
