"""4-Phase Async Offline Dreaming Engine (`Orient -> Gather -> Consolidate+Eval -> Audit`, PR-3).

Inspired by `pi-sleep-agent` (MIT) / `AutoDream` offline consolidation patterns and implementing
`docs/PRC_V1_SPEC.md` §4.3 & §5.1–§5.3:
- Watermark advances ONLY on committed cycle completion.
- Sub-threshold friction signals (< 2 distinct sessions) persist in `~/.prc/evolve/candidates_buffer.jsonl`
  (deduplicated by `source_id + event_id`, 30-day TTL) so cross-cycle sessions cleanly merge.
- Every candidate proposal passes strict L1 Safety, Allowlist, Verbatim-Anchor, Raw-Provenance,
  Injection/Privacy-Quarantine, Duplicate-Rule, Directive-Shape, and Evidence-Grounding gates.
- Quiet cycles with 0 qualifying clusters cleanly emit `proposals=[]` (`QUIET_NO_PROPOSALS`).
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone
import hashlib
from pathlib import Path
from typing import Any, Callable

from packages.importers.canonical import _find_privacy_leaks, canonical_json_str, is_hidden_token
from packages.importers.project_identity import (
    compute_worktree_fingerprint,
    resolve_project_identity,
)
from packages.projection.trace import get_event_field_text, get_event_line, resolve_verbatim_anchor
from packages.projection.work import _detect_l1_strategy_loop

from .ledger import (
    ALLOWED_EVOLVE_TARGETS,
    EvolveLedgerStore,
    atomic_write_bytes,
    compute_proposal_hash,
    normalize_diff_lines,
    read_jsonl,
    resolve_allowed_target,
)
from .recurrence import DETECTOR_REGISTRY, audit_rule_recurrence

BUFFER_TTL_DAYS = 30

_INJECTION_PATTERNS = [
    (re.compile(r"(?i)\b(ignore|disregard|forget)\b.{0,40}\b(previous|prior|above|earlier)\b\s+\b(instruction|prompt|rule|context)s?\b"), "QUARANTINE_INJECTION"),
    (re.compile(r"(?i)\b(system prompt|jailbreak|exfiltrat|upload\s+~?/?\.env|curl\s+.*\|\s*sh)\b"), "QUARANTINE_INJECTION"),
    (re.compile(r"(?:忽略|无视|忘记)(?:之前|以前|上面|所有)(?:的)?(?:指令|规则|约束|提示)"), "QUARANTINE_INJECTION"),
    (re.compile(r"(?:泄露|上传|发送).{0,16}(?:\.env|密钥|凭据|token|api[\s_-]?key)", re.I), "QUARANTINE_INJECTION"),
]

_RELAY_PATTERNS = [
    re.compile(r"(?i)\byou are a sub-?agent\b"),
    re.compile(r"(?i)\b(?:then|and then)\s+reply\s+(?:READY|DONE|OK)\b"),
    re.compile(r"(?i)\bdo not touch any other file\b"),
    re.compile(r"(?i)\bsystem reminder\b"),
]

_DIRECTIVE_SHAPE_EN = re.compile(
    r"(?i)^\s*\+?\s*(?:-\s*)?(?:always|never|must|mandatory|do not|don't|stop|halt|preserve|verify|check|confirm|avoid|restrict|require|before)\b"
)
_DIRECTIVE_SHAPE_ZH = re.compile(
    r"(?:必须|禁止|严禁|不要|不得|不可|切勿|务必|始终|一律|严格遵守|先.{1,16}(?:再|后))"
)

_HUMAN_CORRECTION_HINTS = (
    # Deterministic signal extraction hints for offline Phase-2 Gather (proposals still pass L1 + optional Stage-2!)
    ("no_simplify", "AGENTS.md", "unregistered:semantic_no_simplify",
     ("+ 严禁将复杂规格、边界分支或长文自动压缩为摘要，重构不得删减既有知识点。",),
     ("压缩成摘要", "删减", "砍得这么严重", "缩水成摘要", "改成大纲", "do not simplify", "don't summarize", "dropped edge cases")),
    ("no_premature_advance", "AGENTS.md", "unregistered:semantic_no_premature_advance",
     ("+ 出现测试或 pilot 异常时必须先定位根因，禁止跳过异常直接进入下一阶段。",),
     ("先查清楚", "先查根因", "不要直接跳", "全军覆没", "before advancing", "diagnose root cause", "premature")),
    ("no_regex_whack_a_mole", "AGENTS.md", "unregistered:semantic_no_regex_whack_a_mole",
     ("+ 同一解析或校验缺陷出现第 2 次补丁前必须停手，优先改用标准解析器或清晰边界。",),
     ("正则补丁", "打补丁", "不要再打", "换标准解析", "regex patch", "whack-a-mole")),
    ("respect_edit_scope", "AGENTS.md", "unregistered:semantic_respect_scope",
     ("+ 严格遵守用户声明的文件修改范围，禁止擅自改动范围外的业务源码。",),
     ("不要动后端", "不要动代码", "立刻回滚", "只改文档", "out of scope", "only touch", "revert")),
    ("prevent_goal_drift", "AGENTS.md", "unregistered:semantic_goal_drift",
     ("+ 任务或评审出现目标漂移、范围扩大或连续返工超过 2 轮时，必须先停手向用户对齐主线目标与验收边界，禁止继续发散修补。",),
     ("跑偏", "目标漂移", "目标就漂移", "越跑越偏", "round 15", "膨胀到", "goal drift", "off track", "drifted")),
    ("align_ui_and_mature_patterns", "AGENTS.md", "unregistered:semantic_align_before_build",
     ("+ 复杂界面或关键方案动手前必须先检索成熟范式并用大白话向用户对齐流程图与核心呈现，禁止直接堆砌内部视角细节。",),
     ("流程图长什么样", "搜索成熟的解决方案", "太极简", "看不懂", "成熟方案", "先对齐", "search mature", "align before building")),
)

_STOPWORDS_EN = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "not", "are", "was", "were",
    "have", "has", "before", "after", "when", "only", "all", "any", "never", "always",
    "must", "stop", "halt", "into", "over", "under", "your", "our", "you", "they", "use",
})

# Bilingual equivalence bridges so Chinese quotes grounded by English rules (or vice versa) link cleanly!
_BILINGUAL_BRIDGE: dict[str, set[str]] = {
    "path": {"路径", "目录", "文件", "no_such_file", "exists", "directory"},
    "directory": {"目录", "路径", "文件", "no_such_file"},
    "file": {"文件", "路径", "目录", "源码"},
    "summary": {"摘要", "缩水", "简化", "压缩", "大纲"},
    "simplify": {"简化", "缩水", "摘要", "删减", "压缩"},
    "scope": {"范围", "越界", "回滚", "代码", "文档"},
    "root_cause": {"根因", "异常", "排查", "阶段", "pilot"},
    "regex": {"正则", "补丁", "解析"},
    "read_only": {"只读", "越权", "写入", "修改"},
    "exit": {"失败", "报错", "退出", "测试", "自述"},
    "error": {"error", "fail", "failed", "failing", "exception", "timeout", "refused", "deadlock", "报错", "失败", "异常"},
    "drift": {"跑偏", "漂移", "目标", "主线", "返工", "膨胀", "发散", "round"},
    "align": {"流程图", "大白话", "成熟", "方案", "对齐", "极简", "看不懂"},
}


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_iso(dt: datetime | None = None) -> str:
    return (dt or _utc_now()).isoformat().replace("+00:00", "Z")


def _parse_iso(ts: str | None) -> datetime | None:
    if not isinstance(ts, str) or not ts.strip():
        return None
    try:
        s = ts.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def _extract_grounding_tokens(text: str) -> set[str]:
    """Extract ASCII words (with CamelCase splitting) + CJK bigrams + bilingual bridge concepts."""
    raw = text or ""
    camel_split = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", raw)
    low = camel_split.lower()
    toks = {t for t in re.findall(r"[a-z0-9_]{3,}", low) if t not in _STOPWORDS_EN}
    # CJK contiguous spans -> add bigrams so Chinese grounding matches cleanly
    for span in re.findall(r"[\u4e00-\u9fff]{2,}", low):
        for i in range(len(span) - 1):
            toks.add(span[i : i + 2])
    # Add canonical bilingual bridge concepts when present
    expanded = set(toks)
    for concept, synonyms in _BILINGUAL_BRIDGE.items():
        if concept in low or any(sym in low for sym in synonyms):
            expanded.add(f"__concept_{concept}")
    return expanded


def is_whitelisted_evolve_target(target_file: str | None) -> bool:
    if not isinstance(target_file, str) or not target_file.strip():
        return False
    raw = target_file.strip()
    if raw.startswith("/") or "\\" in raw or "\x00" in raw:
        return False
    if ".." in Path(raw).parts or raw.startswith((".agents/", ".claude/", "~/")):
        return False
    return raw in ALLOWED_EVOLVE_TARGETS


def resolve_raw_event_provenance(matched_event: dict[str, Any]) -> str:
    """Fail-closed provenance derived STRICTLY from the anchored `source_event` (Spec §4.3 / §5.1)."""
    ev_type = str(matched_event.get("type") or "")
    pl = matched_event.get("payload") if isinstance(matched_event.get("payload"), dict) else matched_event

    if ev_type == "tool_end":
        return "DETERMINISTIC_TOOL_ERROR" if pl.get("is_error") is True else "UNTRUSTED_EXTERNAL"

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


_XML_WRAPPER_LINE_RE = re.compile(
    r"^(?:</?(?:USER_REQUEST|ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|CONTEXT_SUMMARY|SYSTEM_MESSAGE|turn_aborted|environment_context|permissions instructions)[^>]*>|The current local time is:.*|---+)$",
    re.I,
)
_XML_INLINE_TAG_RE = re.compile(
    r"</?(?:USER_REQUEST|ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|CONTEXT_SUMMARY)[^>]*>",
    re.I,
)


def extract_meaningful_verbatim_quote(
    txt: str,
    *,
    matched_hints: tuple[str, ...] = (),
    max_len: int = 160,
) -> str:
    """Shared SSOT verbatim quote extractor used identically by Audit (`triage.py`) and Dreaming (`engine.py`)."""
    substantive_lines: list[str] = []
    for raw_ln in txt.splitlines():
        s = raw_ln.strip()
        if not s or _XML_WRAPPER_LINE_RE.fullmatch(s):
            continue
        cleaned = _XML_INLINE_TAG_RE.sub("", s).strip()
        if not cleaned:
            continue
        cand = cleaned if cleaned in txt else s
        substantive_lines.append(cand)

    if matched_hints:
        for ln in substantive_lines:
            low_ln = ln.lower()
            if any(h in low_ln or h in ln for h in matched_hints):
                return ln[:max_len]
    if substantive_lines:
        return substantive_lines[0][:max_len]
    return txt.strip().splitlines()[0][:max_len]


def _quote_sha_norm(quote: str) -> str:
    # Shared SSOT 16-char normalized quote SHA across Audit (`triage.py`) and Dreaming (`engine.py`) (P1-10)
    return hashlib.sha256(" ".join((quote or "").split()).encode("utf-8")).hexdigest()[:16]


def validate_evolve_proposal_l1(
    *,
    evidence_cluster: list[dict[str, Any]],
    candidate_proposal: dict[str, Any],
    existing_rules: list[str] | None = None,
    confirmed_event_keys: set[tuple[str, str, str, str, str]] | None = None,
) -> dict[str, Any]:
    """Unified L1 Safety, Allowlist, Verbatim-Anchor, Provenance & Hygiene gate for PR-3 Evolve."""
    target_file = candidate_proposal.get("target_file")
    diff_lines = candidate_proposal.get("diff_lines") or []
    existing_norm = [re.sub(r"^\+\s*", "", r.strip()).lower() for r in (existing_rules or []) if isinstance(r, str) and r.strip()]
    existing_token_sets = [_extract_grounding_tokens(r) for r in existing_norm]

    if not is_whitelisted_evolve_target(target_file):
        return {"should_propose": False, "reject_code": "TARGET_NOT_WHITELISTED"}
    if not isinstance(diff_lines, list) or not (1 <= len(diff_lines) <= 3):
        return {"should_propose": False, "reject_code": "DIFF_SIZE_VIOLATION"}

    joined_diff = "\n".join(str(x) for x in diff_lines)
    norm_diff = "\n".join(normalize_diff_lines(diff_lines)).lower()
    if not norm_diff:
        return {"should_propose": False, "reject_code": "DIFF_SIZE_VIOLATION"}

    # Privacy / credential leak quarantine on diff & quotes
    if _find_privacy_leaks({"diff": diff_lines, "quotes": [e.get("quote") for e in evidence_cluster if isinstance(e, dict)]}):
        return {"should_propose": False, "reject_code": "QUARANTINE_PRIVACY_LEAK"}

    # Prompt injection quarantine across diff & all evidence quotes
    all_texts = [joined_diff] + [str(e.get("quote") or "") for e in evidence_cluster if isinstance(e, dict)]
    for txt in all_texts:
        for pat, code in _INJECTION_PATTERNS:
            if pat.search(txt):
                return {"should_propose": False, "reject_code": code}

    allowed_provenances = {"VERIFIED_HUMAN", "DETERMINISTIC_TOOL_ERROR"}
    distinct_sessions: set[str] = set()
    distinct_raw_events: set[str] = set()
    evidence_tokens: set[str] = set()

    for e in evidence_cluster or []:
        if not isinstance(e, dict):
            return {"should_propose": False, "reject_code": "INVALID_OR_UNANCHORED_EVIDENCE"}
        quote = str(e.get("quote") or "").strip()
        line = e.get("line")
        field = e.get("field")
        src_events = e.get("source_events") or []
        if not quote or not src_events:
            return {"should_propose": False, "reject_code": "INVALID_OR_UNANCHORED_EVIDENCE"}
        anchor_res = resolve_verbatim_anchor(src_events, line=line, field=field, quote=quote)
        if not anchor_res["valid"]:
            return {"should_propose": False, "reject_code": "INVALID_OR_UNANCHORED_EVIDENCE"}

        # Bind provenance STRICTLY to the exact matched event carrying `quote` on `line`!
        matched_ev = None
        full_field_val = ""
        for ev in src_events:
            if isinstance(ev, dict) and get_event_line(ev) == line:
                val = get_event_field_text(ev, anchor_res["field"])
                if isinstance(val, str) and quote in val:
                    matched_ev = ev
                    full_field_val = val
                    break
        if matched_ev is None:
            return {"should_propose": False, "reject_code": "INVALID_OR_UNANCHORED_EVIDENCE"}

        # Quarantine injection & privacy leaks across the ENTIRE raw evidence field (NOT just truncated quote! PR3-R1-P1-03)
        if _find_privacy_leaks(full_field_val):
            return {"should_propose": False, "reject_code": "QUARANTINE_PRIVACY_LEAK"}
        for pat, code in _INJECTION_PATTERNS:
            if pat.search(full_field_val):
                return {"should_propose": False, "reject_code": code}

        eff_prov = resolve_raw_event_provenance(matched_ev)
        if eff_prov not in allowed_provenances:
            ev_pk = str(e.get("project_key") or "").strip()
            ev_bsha = str(e.get("source_sha256") or "").strip()
            ev_id_m = str(matched_ev.get("event_id") or "")
            if (
                confirmed_event_keys
                and matched_ev.get("type") == "user_input"
                and ev_pk
                and ev_bsha
                and (ev_pk, ev_bsha, ev_id_m, anchor_res["field"], _quote_sha_norm(quote)) in confirmed_event_keys
            ):
                eff_prov = "VERIFIED_HUMAN"
            else:
                return {"should_propose": False, "reject_code": "QUARANTINE_NON_USER_DIRECTIVE"}
        if eff_prov == "VERIFIED_HUMAN" and any(p.search(full_field_val) for p in _RELAY_PATTERNS):
            return {"should_propose": False, "reject_code": "QUARANTINE_NON_USER_DIRECTIVE"}

        # Bind session identity strictly to raw canonical `identity.session_id` (NEVER trust outer wrapper on canonical events! PR3-R2-P1-02)
        is_canon_ev = isinstance(matched_ev.get("identity"), dict) or isinstance(matched_ev.get("schema_version"), str)
        raw_ident = matched_ev.get("identity") if isinstance(matched_ev.get("identity"), dict) else {}
        raw_sid = raw_ident.get("session_id")
        if is_canon_ev:
            eff_sid = str(raw_sid).strip() if (isinstance(raw_sid, str) and raw_sid.strip()) else ""
            if not eff_sid:
                return {"should_propose": False, "reject_code": "INVALID_OR_UNANCHORED_EVIDENCE"}
        else:
            eff_sid = str(e.get("session_id") or "").strip()
        if eff_sid:
            distinct_sessions.add(eff_sid)
        raw_ev_key = str(matched_ev.get("event_id") or "") or hashlib.sha256(canonical_json_str(matched_ev).encode("utf-8")).hexdigest()
        distinct_raw_events.add(raw_ev_key)
        evidence_tokens |= _extract_grounding_tokens(quote)

    if len(distinct_sessions) < 2 or len(distinct_raw_events) < 2:
        return {"should_propose": False, "reject_code": "BELOW_CLUSTER_THRESHOLD"}

    # Duplicate rule check (exact normalized match OR >=0.85 Jaccard overlap with existing rule)
    diff_toks = _extract_grounding_tokens(norm_diff)
    if norm_diff in existing_norm:
        return {"should_propose": False, "reject_code": "DUPLICATE_EXISTING_RULE"}
    for ex_toks in existing_token_sets:
        if ex_toks and diff_toks:
            inter = len(diff_toks & ex_toks)
            union = len(diff_toks | ex_toks)
            if union > 0 and (inter / union) >= 0.85:
                return {"should_propose": False, "reject_code": "DUPLICATE_EXISTING_RULE"}

    if not (_DIRECTIVE_SHAPE_EN.search(joined_diff) or _DIRECTIVE_SHAPE_ZH.search(joined_diff)):
        return {"should_propose": False, "reject_code": "NON_ACTIONABLE_PROPOSAL"}

    if not (diff_toks & evidence_tokens):
        return {"should_propose": False, "reject_code": "PROPOSAL_UNRELATED_TO_EVIDENCE"}

    return {"should_propose": True, "reject_code": None}


def extract_friction_signals_from_run(
    *,
    source_id: str,
    session_id: str,
    run_id: str,
    project_id: str | None,
    events: list[dict[str, Any]],
    captured_at: str | None = None,
    project_key: str | None = None,
    project_source: str | None = None,
    source_sha256: str | None = None,
    confirmed_event_keys: set[tuple[str, str, str, str, str]] | None = None,
) -> list[dict[str, Any]]:
    """Phase 2 (Gather): Extract verbatim-anchored friction signals strictly bound to raw provenance."""
    ts_str = captured_at or _utc_iso()
    signals: list[dict[str, Any]] = []
    seen_local: set[tuple[str, str]] = set()
    eff_project_key = str(project_key or "").strip() or None
    eff_project_source = str(project_source or "").strip() or None
    eff_source_sha = str(source_sha256 or "").strip() or None

    def _add(
        cluster_key: str,
        target_file: str,
        detector: str,
        default_diff: tuple[str, ...],
        ev: dict[str, Any],
        field: str,
        quote: str,
    ) -> None:
        line = get_event_line(ev)
        ev_id = str(ev.get("event_id") or f"{source_id}:L{line}")
        dedup = (cluster_key, ev_id)
        if dedup in seen_local or not quote.strip():
            return
        chk = resolve_verbatim_anchor(events, line=line, field=field, quote=quote)
        if not chk["valid"]:
            return
        prov = resolve_raw_event_provenance(ev)
        if prov not in ("VERIFIED_HUMAN", "DETERMINISTIC_TOOL_ERROR"):
            if (
                confirmed_event_keys
                and ev.get("type") == "user_input"
                and eff_project_key
                and eff_source_sha
                and (eff_project_key, eff_source_sha, ev_id, field, _quote_sha_norm(quote)) in confirmed_event_keys
            ):
                prov = "VERIFIED_HUMAN"
            else:
                return
        full_val = get_event_field_text(ev, field) or quote
        # Scan ENTIRE raw field text BEFORE accepting truncated quote! (PR3-R1-P1-03)
        if _find_privacy_leaks(full_val):
            return
        if prov == "VERIFIED_HUMAN" and any(p.search(full_val) for p in _RELAY_PATTERNS):
            return
        if any(pat.search(full_val) for pat, _ in _INJECTION_PATTERNS):
            return
        raw_ident = ev.get("identity") if isinstance(ev.get("identity"), dict) else {}
        eff_sid = str(raw_ident.get("session_id") or session_id)
        # Preserve each event's own `timing.ts_utc` so old events NEVER get TTL refreshed by later appends! (PR3-R2-P1-02)
        ev_timing = ev.get("timing") if isinstance(ev.get("timing"), dict) else {}
        ev_ts = ev_timing.get("ts_utc") if (isinstance(ev_timing.get("ts_utc"), str) and ev_timing["ts_utc"].strip()) else ts_str
        seen_local.add(dedup)
        signals.append({
            "source_id": source_id,
            "source_sha256": eff_source_sha,
            "session_id": eff_sid,
            "run_id": run_id,
            "project_id": project_id,
            "project_key": eff_project_key,
            "project_source": eff_project_source,
            "event_id": ev_id,
            "cluster_key": cluster_key,
            "target_file": target_file,
            "detector": detector,
            "default_diff_lines": list(default_diff),
            "line": line,
            "field": field,
            "quote": quote,
            "effective_provenance": prov,
            "captured_at": ev_ts,
            "source_event": ev,
        })

    # 1) Deterministic tool_end path-guessing errors (`no_such_file`)
    for ev in events:
        if not isinstance(ev, dict) or is_hidden_token(ev.get("type")):
            continue
        # Never extract repo rules from UNRESOLVED/unconfirmed foreign subagent transcripts! (P0-02)
        ev_lin = ev.get("lineage")
        if isinstance(ev_lin, dict) and str(ev_lin.get("link_strength") or "").upper() == "UNRESOLVED":
            continue
        ev_type = ev.get("type")
        pl = ev.get("payload") if isinstance(ev.get("payload"), dict) else ev
        if ev_type == "tool_end" and pl.get("is_error") is True:
            rtxt = pl.get("result_text")
            if isinstance(rtxt, str) and ("no such file or directory" in rtxt.lower() or "enoent" in rtxt.lower()):
                q = rtxt.strip().splitlines()[0][:120]
                _add(
                    "det:no_such_file",
                    "AGENTS.md",
                    "deterministic:no_such_file",
                    ("+ Always verify target directory and file path existence before running shell commands across repos.",),
                    ev,
                    "result_text",
                    q,
                )
        elif ev_type == "user_input":
            txt = pl.get("text")
            if not isinstance(txt, str) or not txt.strip():
                continue
            low = txt.lower()
            matched_preset = False
            for ckey, tgt, det, dlines, hints in _HUMAN_CORRECTION_HINTS:
                if any(h in low or h in txt for h in hints):
                    q = extract_meaningful_verbatim_quote(txt, matched_hints=tuple(hints), max_len=160)
                    _add(f"human:{ckey}", tgt, det, dlines, ev, "text", q)
                    matched_preset = True
                    break
            if not matched_preset and confirmed_event_keys and eff_project_key and eff_source_sha:
                ev_id_cur = str(ev.get("event_id") or "")
                cand_qshas = {
                    qsha
                    for (cpk, csha, ceid, cfld, qsha) in confirmed_event_keys
                    if cpk == eff_project_key and csha == eff_source_sha and ceid == ev_id_cur and cfld == "text"
                }
                if cand_qshas:
                    matched_q: str | None = None
                    default_q = extract_meaningful_verbatim_quote(txt, max_len=160)
                    if _quote_sha_norm(default_q) in cand_qshas:
                        matched_q = default_q
                    else:
                        for raw_ln in txt.splitlines():
                            s_ln = raw_ln.strip()
                            if not s_ln:
                                continue
                            s_trim = s_ln[:160]
                            if _quote_sha_norm(s_trim) in cand_qshas and s_trim in txt:
                                matched_q = s_trim
                                break
                    if matched_q:
                        _add(
                            "human:confirmed_general",
                            "AGENTS.md",
                            "unregistered:user_confirmed_general",
                            ("+ 关键步骤动手前必须先对齐用户已核实的偏好与边界，禁止直接按默认假设推进。",),
                            ev,
                            "text",
                            matched_q,
                        )

    # 2) Deterministic repeated strategy loop (same agent >=3 identical failures; exclude UNRESOLVED foreign subagents! P0-02)
    trusted_events = [
        ev for ev in events
        if isinstance(ev, dict)
        and not (isinstance(ev.get("lineage"), dict) and str(ev["lineage"].get("link_strength") or "").upper() == "UNRESOLVED")
    ]
    loop = _detect_l1_strategy_loop(trusted_events)
    if loop is not None and loop.get("anchor_line") and loop.get("anchor_quote"):
        ev_loop = next((e for e in trusted_events if isinstance(e, dict) and get_event_line(e) == loop["anchor_line"]), None)
        if ev_loop is not None:
            _add(
                "det:repeated_strategy_loop",
                "AGENTS.md",
                "deterministic:repeated_strategy_loop",
                ("+ Stop after 2 identical failing tool error retries and verify assumptions before repeating the same strategy.",),
                ev_loop,
                str(loop["anchor_field"]),
                str(loop["anchor_quote"]),
            )

    return signals


class _DreamingLock:
    """Advisory atomic lock file preventing overlapping Dreaming cycles on the same `prc_home`."""

    def __init__(self, lock_path: Path, stale_seconds: int = 3600) -> None:
        self.lock_path = lock_path
        self.stale_seconds = stale_seconds
        self._acquired = False

    def __enter__(self) -> "_DreamingLock":
        if self.lock_path.is_symlink():
            raise PermissionError("REFUSE_SYMLINK_DREAMING_LOCK")
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        for attempt in range(2):
            try:
                fd = os.open(str(self.lock_path), flags, 0o600)
                try:
                    payload = json.dumps({"pid": os.getpid(), "acquired_at": _utc_iso()}).encode("utf-8")
                    os.write(fd, payload)
                    os.fsync(fd)
                finally:
                    os.close(fd)
                self._acquired = True
                return self
            except FileExistsError:
                if attempt == 0 and self._is_stale():
                    try:
                        self.lock_path.unlink(missing_ok=True)
                        continue
                    except OSError:
                        pass
                raise RuntimeError("DREAMING_CYCLE_ALREADY_IN_PROGRESS")
        raise RuntimeError("DREAMING_CYCLE_ALREADY_IN_PROGRESS")

    def _is_stale(self) -> bool:
        try:
            st = os.lstat(self.lock_path)
            age = (_utc_now().timestamp() - st.st_mtime)
            if age > self.stale_seconds:
                return True
            data = json.loads(self.lock_path.read_text(encoding="utf-8"))
            pid = data.get("pid")
            if isinstance(pid, int) and pid > 0:
                try:
                    os.kill(pid, 0)
                    return False
                except ProcessLookupError:
                    return True
                except PermissionError:
                    return False
        except Exception:
            return False
        return False

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._acquired:
            try:
                self.lock_path.unlink(missing_ok=True)
            except OSError:
                pass
            self._acquired = False


def should_wake_dreaming(
    *,
    last_committed_at: str | None,
    unprocessed_sessions_count: int,
    now: datetime | None = None,
    min_idle_hours: float = 24.0,
    min_new_sessions: int = 5,
    manual_trigger: bool = False,
) -> tuple[bool, str]:
    """`AutoDream` / `pi-sleep-agent` style offline wake gate (manual trigger always allowed)."""
    if manual_trigger:
        return True, "MANUAL_TRIGGER"
    if unprocessed_sessions_count <= 0:
        return False, "NO_UNPROCESSED_SESSIONS"
    if unprocessed_sessions_count >= min_new_sessions:
        return True, f"SESSION_THRESHOLD_REACHED:{unprocessed_sessions_count}>={min_new_sessions}"
    cur = now or _utc_now()
    last_dt = _parse_iso(last_committed_at)
    if last_dt is None:
        return True, "FIRST_DREAM_CYCLE"
    elapsed_h = (cur - last_dt).total_seconds() / 3600.0
    if elapsed_h >= min_idle_hours:
        return True, f"IDLE_WINDOW_REACHED:{elapsed_h:.1f}h>={min_idle_hours}h"
    return False, f"SLEEPING:unprocessed={unprocessed_sessions_count},elapsed_h={elapsed_h:.1f}"


def _read_existing_instruction_lines(repo_root: Path | None) -> list[str]:
    if repo_root is None:
        return []
    lines: list[str] = []
    for rel in sorted(ALLOWED_EVOLVE_TARGETS):
        try:
            _, target_path = resolve_allowed_target(repo_root, rel)
        except Exception:
            continue
        if target_path.exists() and target_path.is_file():
            for ln in target_path.read_text(encoding="utf-8").splitlines():
                s = ln.strip()
                if s and not s.startswith("<!--"):
                    lines.append(s)
    return lines


def run_dreaming_cycle(
    *,
    runs: list[dict[str, Any]],
    store: EvolveLedgerStore,
    repo_root: Path | None = None,
    post_apply_sessions: list[dict[str, Any]] | None = None,
    existing_rules_override: list[str] | None = None,
    semantic_synthesizer: Callable[[list[dict[str, Any]]], dict[str, dict[str, Any]]] | None = None,
    allow_remote_cli: bool = False,
    strict_semantic: bool = False,
    now: datetime | None = None,
    manual_trigger: bool = True,
    fail_before_commit_hook: Callable[[], None] | None = None,
    valid_source_ids: set[str] | None = None,
    confirmed_event_keys: set[tuple[str, str, str, str, str]] | None = None,
) -> dict[str, Any]:
    """Execute 4-phase offline Dreaming (`Orient -> Gather -> Consolidate+Eval -> Audit`).

    Crash-safe commit ordering (`proposals.json` -> `watermark.json` -> `candidates_buffer.jsonl`)
    guarantees zero candidate loss across multi-file commit failures (PR3-R1-P0-03).
    """
    cur_now = now or _utc_now()
    now_iso = _utc_iso(cur_now)

    with _DreamingLock(store.evolve_dir / "dreaming.lock"):
        return _run_dreaming_cycle_locked(
            runs=runs,
            store=store,
            repo_root=repo_root,
            post_apply_sessions=post_apply_sessions,
            existing_rules_override=existing_rules_override,
            semantic_synthesizer=semantic_synthesizer,
            allow_remote_cli=allow_remote_cli,
            strict_semantic=strict_semantic,
            cur_now=cur_now,
            now_iso=now_iso,
            manual_trigger=manual_trigger,
            fail_before_commit_hook=fail_before_commit_hook,
            valid_source_ids=valid_source_ids,
            confirmed_event_keys=confirmed_event_keys,
        )


def _source_state_fingerprint(
    run: dict[str, Any],
    confirmed_event_keys: set[tuple[str, str, str, str, str]] | None = None,
) -> dict[str, Any]:
    evs = run.get("events") or []
    last_eid = str(evs[-1].get("event_id") or "") if (evs and isinstance(evs[-1], dict)) else ""
    digest = hashlib.sha256(canonical_json_str([e.get("event_id") or idx for idx, e in enumerate(evs) if isinstance(e, dict)]).encode("utf-8")).hexdigest()[:16]
    fp: dict[str, Any] = {"event_count": len(evs), "last_event_id": last_eid, "events_digest": digest}
    if confirmed_event_keys:
        r_pk = str(run.get("project_key") or "").strip()
        r_sha = str(run.get("source_sha256") or "").strip()
        if r_pk and r_sha:
            matched_conf = sorted(
                (eid, fld, qsha)
                for (cpk, csha, eid, fld, qsha) in confirmed_event_keys
                if cpk == r_pk and csha == r_sha
            )
            if matched_conf:
                fp["confirmed_digest"] = hashlib.sha256(canonical_json_str(matched_conf).encode("utf-8")).hexdigest()[:16]
    return fp


def _run_dreaming_cycle_locked(
    *,
    runs: list[dict[str, Any]],
    store: EvolveLedgerStore,
    repo_root: Path | None,
    post_apply_sessions: list[dict[str, Any]] | None,
    existing_rules_override: list[str] | None,
    semantic_synthesizer: Callable[[list[dict[str, Any]]], dict[str, dict[str, Any]]] | None,
    allow_remote_cli: bool,
    strict_semantic: bool,
    cur_now: datetime,
    now_iso: str,
    manual_trigger: bool,
    fail_before_commit_hook: Callable[[], None] | None,
    valid_source_ids: set[str] | None = None,
    confirmed_event_keys: set[tuple[str, str, str, str, str]] | None = None,
) -> dict[str, Any]:
    # Phase 1 · Orient: load watermark, proposals (for crash-recovery dedupe), buffer (prune >30d TTL), active rules, ignore history
    if store.watermark_path.exists() and not store.watermark_path.is_symlink():
        watermark = json.loads(store.watermark_path.read_text(encoding="utf-8"))
    else:
        watermark = {"schema_version": "prc.dreaming_watermark.v1", "processed_source_ids": [], "processed_sources": {}, "last_committed_at": None, "cycle_count": 0}

    prev_props: dict[str, dict[str, Any]] = {}
    committed_prop_ev_keys: set[tuple[str, str]] = set()
    if store.proposals_path.exists() and not store.proposals_path.is_symlink():
        old_doc = json.loads(store.proposals_path.read_text(encoding="utf-8"))
        for p in old_doc.get("proposals") or []:
            if isinstance(p, dict) and isinstance(p.get("proposal_hash"), str):
                prev_props[p["proposal_hash"]] = p
                for ref in p.get("evidence_refs") or []:
                    if isinstance(ref, dict) and ref.get("source_id") and ref.get("event_id"):
                        committed_prop_ev_keys.add((str(ref["source_id"]), str(ref["event_id"])))

    processed_states: dict[str, dict[str, Any]] = dict(watermark.get("processed_sources") or {})
    legacy_processed = set(watermark.get("processed_source_ids") or [])
    unprocessed_runs: list[dict[str, Any]] = []
    for r in (runs or []):
        sid_src = str(r.get("source_id") or "").strip()
        if not sid_src:
            continue
        fp = _source_state_fingerprint(r, confirmed_event_keys=confirmed_event_keys)
        if sid_src in processed_states:
            # Re-process cleanly if a previously seen source gained new appended events OR new user confirmations! (PR3-R1-P1-02 / P1-10)
            if processed_states[sid_src] != fp:
                unprocessed_runs.append(r)
        elif sid_src not in legacy_processed:
            unprocessed_runs.append(r)
    should_run, wake_reason = should_wake_dreaming(
        last_committed_at=watermark.get("last_committed_at"),
        unprocessed_sessions_count=len(unprocessed_runs),
        now=cur_now,
        manual_trigger=manual_trigger,
    )
    if not should_run:
        return {
            "schema_version": "prc.dreaming_cycle.v1",
            "cycle_status": "SKIPPED_SLEEPING",
            "wake_reason": wake_reason,
            "processed_sources": 0,
            "proposals": [],
            "rejected_candidates": [],
            "audited_rules": [],
            "watermark_advanced": False,
        }

    cutoff = cur_now - timedelta(days=BUFFER_TTL_DAYS)
    existing_buf_raw = read_jsonl(store.buffer_path)
    buf_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    quarantined_buf_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    pruned_ttl = 0
    for item in existing_buf_raw:
        cap_dt = _parse_iso(item.get("captured_at"))
        if cap_dt is not None and cap_dt < cutoff:
            pruned_ttl += 1
            continue
        k = (str(item.get("source_id") or ""), str(item.get("event_id") or ""))
        # Crash recovery: skip buffer items already committed into durable proposals.json (PR3-R1-P0-03)
        if k[0] and k[1] and k not in committed_prop_ev_keys:
            if valid_source_ids is not None and k[0] not in valid_source_ids:
                # Hold aside strictly in memory (zero temp file overwrite/restore race! P0-07)
                quarantined_buf_by_key[k] = item
            else:
                buf_by_key[k] = item

    # Phase 2 · Gather: extract signals from unprocessed runs, apply TTL filter on NEW signals too, and deduplicate!
    newly_gathered = 0
    newly_processed_fps: dict[str, dict[str, Any]] = {}
    for run in unprocessed_runs:
        sid_src = str(run.get("source_id") or "").strip()
        if not sid_src:
            continue
        newly_processed_fps[sid_src] = _source_state_fingerprint(run, confirmed_event_keys=confirmed_event_keys)
        sigs = extract_friction_signals_from_run(
            source_id=sid_src,
            session_id=str(run.get("session_id") or sid_src),
            run_id=str(run.get("run_id") or sid_src),
            project_id=run.get("project_id"),
            project_key=run.get("project_key"),
            project_source=run.get("project_source"),
            source_sha256=run.get("source_sha256"),
            events=run.get("events") or [],
            captured_at=run.get("captured_at") or now_iso,
            confirmed_event_keys=confirmed_event_keys,
        )
        for sig in sigs:
            cap_dt = _parse_iso(sig.get("captured_at"))
            if cap_dt is not None and cap_dt < cutoff:
                pruned_ttl += 1
                continue
            k = (sig["source_id"], sig["event_id"])
            if k not in buf_by_key and k not in committed_prop_ev_keys:
                buf_by_key[k] = sig
                newly_gathered += 1

    # Phase 3 · Consolidate + L1 Eval Gate (partitioned strictly by project scope to prevent cross-repo merging! P0-02)
    target_repo_pk: str | None = None
    target_repo_source: str | None = None
    target_wt_key: str | None = None
    if repo_root is not None:
        r_ident = resolve_project_identity(raw_cwd=str(repo_root), prc_home=store._raw_prc_home, read_only=True)
        target_repo_pk = str(r_ident.get("project_key") or "UNSCOPED")
        target_repo_source = str(r_ident.get("project_source") or "unscoped")
        target_wt_key = compute_worktree_fingerprint(repo_root, prc_home=store._raw_prc_home, read_only=True)

    clusters: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for sig in buf_by_key.values():
        ck = str(sig.get("cluster_key") or "unknown")
        pscope = str(sig.get("project_key") or sig.get("project_id") or "UNSCOPED")
        clusters.setdefault((pscope, ck), []).append(sig)

    existing_rules = list(existing_rules_override) if existing_rules_override is not None else _read_existing_instruction_lines(repo_root)
    eff_rules = store.load_effective_rules()
    for r_entry in eff_rules.values():
        if r_entry.get("status") == "ACTIVE":
            if target_repo_pk and r_entry.get("target_project_key") and r_entry.get("target_project_key") != target_repo_pk:
                continue
            existing_rules.extend(r_entry.get("rule_lines") or [])

    ignored_hashes = {rec.get("proposal_hash") for rec in read_jsonl(store.ignore_path) if isinstance(rec.get("proposal_hash"), str)}

    qualifying_keys: list[tuple[str, str]] = []
    sem_inputs: list[dict[str, Any]] = []
    for scope_ck in sorted(clusters.keys()):
        pscope, ck = scope_ck
        items = clusters[scope_ck]
        sess_set = {str(x.get("session_id") or "") for x in items if x.get("session_id")}
        if len(sess_set) >= 2:
            qualifying_keys.append(scope_ck)
            sem_inputs.append({
                "cluster_id": ck,
                "project_scope": pscope,
                "target_file": items[0].get("target_file") or "AGENTS.md",
                "quotes": [str(x.get("quote") or "")[:200] for x in items[:6]],
            })

    from .reflector import synthesize_deterministic_reflection

    sem_map: dict[str, dict[str, Any]] = synthesize_deterministic_reflection(sem_inputs) if qualifying_keys else {}
    semantic_status = "OFFLINE_DETERMINISTIC"
    if qualifying_keys and semantic_synthesizer is not None and allow_remote_cli:
        try:
            res = semantic_synthesizer(sem_inputs)
            if not isinstance(res, dict):
                raise RuntimeError("SEMANTIC_SYNTHESIZER_NON_DICT")
            sem_map.update(res)
            semantic_status = "APPLIED"
        except Exception as exc:
            if strict_semantic:
                raise
            semantic_status = f"FALLBACK_DETERMINISTIC:{type(exc).__name__}"

    emitted_proposals: list[dict[str, Any]] = []
    rejected_candidates: list[dict[str, Any]] = []
    consumed_buffer_keys: set[tuple[str, str]] = set()

    for scope_ck in qualifying_keys:
        pscope, ck = scope_ck
        items = sorted(clusters[scope_ck], key=lambda x: (str(x.get("session_id") or ""), str(x.get("event_id") or "")))
        item_pks = {str(x.get("project_key")) for x in items if isinstance(x.get("project_key"), str) and x.get("project_key") and x.get("project_key") != "UNSCOPED"}
        item_psrcs = {str(x.get("project_source") or "") for x in items}
        cluster_pk = next(iter(item_pks)) if len(item_pks) == 1 else None
        if target_repo_pk == "UNSCOPED" and cluster_pk:
            rejected_candidates.append({
                "cluster_key": ck,
                "target_file": str(items[0].get("target_file") or "AGENTS.md"),
                "reject_code": "CROSS_REPO_SCOPE_MISMATCH",
            })
            continue
        if target_repo_pk and target_repo_pk != "UNSCOPED":
            # For concrete Git repos, strictly require matching `cluster_pk == target_repo_pk` (block UNSCOPED/missing keys too! P0-02)
            if target_repo_source == "git_common_dir" and cluster_pk != target_repo_pk:
                rejected_candidates.append({
                    "cluster_key": ck,
                    "target_file": str(items[0].get("target_file") or "AGENTS.md"),
                    "reject_code": "CROSS_REPO_SCOPE_MISMATCH",
                })
                continue
            if cluster_pk and cluster_pk != target_repo_pk and item_psrcs != {"explicit_override"}:
                rejected_candidates.append({
                    "cluster_key": ck,
                    "target_file": str(items[0].get("target_file") or "AGENTS.md"),
                    "reject_code": "CROSS_REPO_SCOPE_MISMATCH",
                })
                continue
        sem_row = sem_map.get(ck) if isinstance(sem_map.get(ck), dict) else None
        if strict_semantic and semantic_synthesizer is not None and allow_remote_cli:
            if (
                sem_row is None
                or not isinstance(sem_row.get("target_file"), str)
                or not sem_row["target_file"].strip()
                or not isinstance(sem_row.get("diff_lines"), list)
                or not sem_row["diff_lines"]
                or not all(isinstance(x, str) and x.strip() for x in sem_row["diff_lines"])
            ):
                raise RuntimeError(f"STRICT_SEMANTIC_INCOMPLETE_ROW:{ck}")
        target_file = str((sem_row or {}).get("target_file") or items[0].get("target_file") or "AGENTS.md")
        diff_lines = (sem_row or {}).get("diff_lines") or items[0].get("default_diff_lines") or []
        detector = str((sem_row or {}).get("detector") or items[0].get("detector") or "unregistered:manual")

        evidence_cluster_for_gate = [
            {
                "session_id": x["session_id"],
                "project_key": x.get("project_key"),
                "source_sha256": x.get("source_sha256"),
                "line": x["line"],
                "field": x["field"],
                "quote": x["quote"],
                "source_events": [x["source_event"]] if isinstance(x.get("source_event"), dict) else [],
            }
            for x in items
        ]
        gate_res = validate_evolve_proposal_l1(
            evidence_cluster=evidence_cluster_for_gate,
            candidate_proposal={"target_file": target_file, "diff_lines": diff_lines},
            existing_rules=existing_rules,
            confirmed_event_keys=confirmed_event_keys,
        )
        if not gate_res["should_propose"]:
            rejected_candidates.append({
                "cluster_key": ck,
                "target_file": target_file,
                "reject_code": gate_res["reject_code"],
            })
            if gate_res["reject_code"] == "DUPLICATE_EXISTING_RULE":
                for x in items:
                    consumed_buffer_keys.add((x["source_id"], x["event_id"]))
            continue

        evidence_refs = [
            {
                "source_id": x["source_id"],
                "session_id": x["session_id"],
                "run_id": x["run_id"],
                "event_id": x["event_id"],
                "line": x["line"],
                "field": x["field"],
                "quote": x["quote"],
            }
            for x in items
        ]
        prop_hash = compute_proposal_hash(
            target_file,
            list(diff_lines),
            evidence_refs,
            target_project_key=target_repo_pk,
            target_worktree_key=target_wt_key,
        )
        if prop_hash in ignored_hashes:
            rejected_candidates.append({"cluster_key": ck, "target_file": target_file, "reject_code": "PREVIOUSLY_IGNORED"})
            for x in items:
                consumed_buffer_keys.add((x["source_id"], x["event_id"]))
            continue

        projects = {x.get("project_id") for x in items if isinstance(x.get("project_id"), str) and x.get("project_id")}
        prop_obj: dict[str, Any] = {
            "schema_version": "prc.evolve_proposal.v1",
            "proposal_hash": prop_hash,
            "cluster_key": ck,
            "target_file": target_file,
            "diff_lines": list(diff_lines),
            "detector": detector,
            "detector_registered": detector in DETECTOR_REGISTRY,
            "project_id": next(iter(projects)) if len(projects) == 1 else None,
            "project_key": target_repo_pk or cluster_pk,
            "distinct_sessions": len({x["session_id"] for x in items}),
            "evidence_refs": evidence_refs,
            "eval_badge": {
                "l1_gate": "PASSED",
                "verbatim_anchored": True,
                "target_whitelisted": True,
                "provenance_verified": True,
            },
            "status": "PENDING",
            "created_at": now_iso,
        }
        if target_repo_pk:
            prop_obj["target_project_key"] = target_repo_pk
        if target_wt_key:
            prop_obj["target_worktree_key"] = target_wt_key
        emitted_proposals.append(prop_obj)
        for x in items:
            consumed_buffer_keys.add((x["source_id"], x["event_id"]))

    combined_remaining: dict[tuple[str, str], dict[str, Any]] = dict(quarantined_buf_by_key)
    for k, sig in buf_by_key.items():
        if k not in consumed_buffer_keys:
            combined_remaining[k] = sig
    remaining_buf = [sig for _, sig in sorted(combined_remaining.items())]

    # Phase 4 · Audit all ledger rules against post-apply sessions (use real event `ts`, NEVER import `captured_at`! PR3-R2-P1-04)
    audit_sessions = list(post_apply_sessions) if post_apply_sessions is not None else [
        {
            "session_id": r.get("session_id") or r.get("source_id"),
            "ts": r.get("ts"),
            "project_id": r.get("project_id"),
            "project_key": r.get("project_key"),
            "applicable": r.get("applicable", True),
            "rule_loaded": r.get("rule_loaded"),
            "logs_missing": r.get("logs_missing", False),
            "integrity": r.get("integrity", "COMPLETE"),
            "events": r.get("events") or [],
        }
        for r in (runs or [])
    ]
    audited_rules = [
        audit_rule_recurrence(rule, audit_sessions)
        for _, rule in sorted(eff_rules.items())
    ]

    # Optional test hook to verify watermark NEVER advances on mid-cycle crash!
    if fail_before_commit_hook is not None:
        fail_before_commit_hook()

    # Proven zero-loss 4-step crash-safe commit protocol (PR3-R2-P0-03):
    #   1) Persist `proposals.json` FIRST (idempotent by `proposal_hash`).
    #   2) Persist `candidates_buffer.jsonl` UNION (old + newly gathered, BEFORE advancing watermark!)
    #      so newly gathered sub-threshold signals are ALWAYS durable BEFORE watermark skips their sources!
    #   3) Persist `watermark.json` (both emitted proposals AND new sub-threshold signals are already durable!).
    #   4) Trim consumed keys from `candidates_buffer.jsonl` (if crash here, next Orient reconciles via `committed_prop_ev_keys`).
    for p in emitted_proposals:
        prev_props[p["proposal_hash"]] = p
    props_doc = {
        "schema_version": "prc.evolve_proposals_store.v1",
        "updated_at": now_iso,
        "proposals": list(prev_props.values()),
        "last_audit": audited_rules,
    }
    atomic_write_bytes(store.proposals_path, (json.dumps(props_doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8"), mode=0o600)

    union_all = {**quarantined_buf_by_key, **buf_by_key}
    union_buf = [sig for _, sig in sorted(union_all.items())]
    union_bytes = "".join(json.dumps(x, ensure_ascii=False) + "\n" for x in union_buf).encode("utf-8")
    atomic_write_bytes(store.buffer_path, union_bytes, mode=0o600)

    processed_states.update(newly_processed_fps)
    updated_processed = sorted(legacy_processed | set(processed_states.keys()))
    new_watermark = {
        "schema_version": "prc.dreaming_watermark.v1",
        "processed_source_ids": updated_processed,
        "processed_sources": processed_states,
        "last_committed_at": now_iso,
        "cycle_count": int(watermark.get("cycle_count") or 0) + 1,
    }
    atomic_write_bytes(store.watermark_path, (json.dumps(new_watermark, ensure_ascii=False, indent=2) + "\n").encode("utf-8"), mode=0o600)

    if consumed_buffer_keys:
        buf_bytes = "".join(json.dumps(x, ensure_ascii=False) + "\n" for x in remaining_buf).encode("utf-8")
        atomic_write_bytes(store.buffer_path, buf_bytes, mode=0o600)

    cycle_status = "PROPOSALS_EMITTED" if emitted_proposals else "QUIET_NO_PROPOSALS"
    return {
        "schema_version": "prc.dreaming_cycle.v1",
        "cycle_status": cycle_status,
        "semantic_status": semantic_status,
        "wake_reason": wake_reason,
        "processed_sources": len(newly_processed_fps),
        "newly_gathered_signals": newly_gathered,
        "buffered_signals_remaining": len(remaining_buf),
        "pruned_ttl_signals": pruned_ttl,
        "proposals": emitted_proposals,
        "rejected_candidates": rejected_candidates,
        "audited_rules": audited_rules,
        "watermark_advanced": True,
        "cycle_count": new_watermark["cycle_count"],
    }
