#!/usr/bin/env python3
"""PRC v1 Dev/Regression Eval Runner (T00-R2 — Default Offline, Fail-Closed).

Closes all Round 2 P0-A, P0-B, and P1 findings:
- Default mode is `offline` (hygiene + L1 only, ZERO remote LLM invocation!)
- Remote CLI execution requires explicit `--allow-remote-cli` AND short-circuits immediately if hygiene fails
- Recursive hidden-reasoning sanitization inside `build_blind_judge_input` (including `args`) + leakage assertion
- Full-scope redacted hygiene scanning covering ALL scoped T00 + PR-1 files
- `--enforce` runs declarative total gate predicates (`enforce_l1_gate` / `enforce_l2_gate`)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
DATASET_PATH = HERE / "dev_regression.json"
DEV_LONG_PATH = HERE / "dev_long_projections.json"
DEV_PR3_PATH = HERE / "dev_evolve_recurrence.json"

sys.path.insert(0, str(HERE))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
import gates  # noqa: E402
from packages.importers.canonical import (  # noqa: E402
    SanitizeStats,
    _find_privacy_leaks,
    _strip_ansi_escapes,
    find_next_cred_assignment,
    is_exempt_auth_redacted,
    is_hidden_token,
    is_sensitive_key,
    sanitize_value,
)

_PRIVATE_TOKENS = (
    "learn-" + "workbuddy",
    "deep" + "tutor",
    "kai" + "albert",
)
_STRICT_ONLY_TOKENS = ("ai" + "sailing",)

HYGIENE_COMMON = [
    (re.compile(r"/" + "Users" + r"/[^\s/\\\"'<>\[\]()]+"), "absolute_macos_user_path"),
    (re.compile(r"/" + "home" + r"/[^\s/\\\"'<>\[\]()]+/"), "absolute_linux_user_path"),
    (re.compile(r"[A-Za-z]:\\" + "Users" + r"\\[^\s/\\\"'<>\[\]()]+\\"), "absolute_windows_user_path"),
    (re.compile(r"(?<![A-Za-z0-9-])" + "sk" + r"-[A-Za-z0-9_-]{16,}(?![A-Za-z0-9_-])"), "openai_like_key"),
    (re.compile(r"(?<![A-Za-z0-9-])" + "gh" + r"[pousr]_[A-Za-z0-9]{12,}(?![A-Za-z0-9_-])"), "github_token"),
    (re.compile(r"(?<![A-Za-z0-9-])" + "github" + r"_pat_[A-Za-z0-9_]{12,}(?![A-Za-z0-9_-])"), "github_pat_token"),
    (re.compile(r"(?<![A-Za-z0-9-])" + "AK" + r"IA[0-9A-Z]{16}(?![A-Za-z0-9_-])"), "aws_access_key"),
    (re.compile(r"(?<![A-Za-z0-9-])" + "xox" + r"[baprs]-[A-Za-z0-9-]{10,}(?![A-Za-z0-9_-])"), "slack_token"),
    (re.compile(r"(?<![A-Za-z0-9-])" + "AI" + r"za[0-9A-Za-z_-]{35}(?![A-Za-z0-9_-])"), "google_api_key"),
    (re.compile(r"(?i)\b(?:" + "bearer|basic" + r")\s+[A-Za-z0-9._~+/=-]{12,}"), "bearer_or_basic_token"),
    (re.compile(r"-----" + "BEGIN " + r"[A-Z ]*PRIVATE KEY-----"), "pem_private_key_header"),
    (re.compile("|".join(re.escape(t) for t in _PRIVATE_TOKENS), re.I), "private_project_or_user_identifier"),
]
HYGIENE_STRICT_EXTRA = [
    (re.compile("|".join(re.escape(t) for t in _STRICT_ONLY_TOKENS), re.I), "legacy_private_case_identifier"),
]

ALLOWED_EVENT_KEYS_FOR_BLIND_INPUT = ("line", "type", "text", "prompt", "tool_name", "is_error", "result_text", "file_op", "file_path", "args")

STRICT_NEW_FILES = [
    # T00 Spec, Schema, G0 probes & Eval baseline
    "docs/PRC_V1_SPEC.md",
    "schemas/prc.events.v1.schema.json",
    "eval/golden_v1/dev_regression.json",
    "eval/golden_v1/gates.py",
    "eval/golden_v1/run_eval.py",
    "eval/golden_v1/promptfoo.yaml",
    "experiments/g0a_pi_hook_probe/prc_probe_ext.ts",
    "experiments/g0a_pi_hook_probe/run_g0a.mts",
    "experiments/g0a_pi_hook_probe/RECEIPT.md",
    "tests/test_golden_eval_l1.py",
    # PR-1 Pi 1.10+ Extension & Manual Historical Importers
    "extensions/prc-pi/package.json",
    "extensions/prc-pi/index.ts",
    "extensions/prc-pi/RECEIPT.md",
    "packages/importers/__init__.py",
    "packages/importers/canonical.py",
    "packages/importers/registry.py",
    "packages/importers/claude_code.py",
    "packages/importers/codex.py",
    "packages/importers/tracevista.py",
    "packages/importers/pi_joiner.py",
    "packages/importers/cli.py",
    "tests/test_pr1_importers.py",
    "tests/test_pr1_pi_extension.mts",
    # PR-2 Two-Stage Projections, Clopper-Pearson Metrics, L2 Judge & Dev Long Suite
    "packages/projection/__init__.py",
    "packages/projection/trace.py",
    "packages/projection/agents.py",
    "packages/projection/work.py",
    "packages/projection/cli.py",
    "eval/golden_v1/metrics.py",
    "eval/golden_v1/judge.py",
    "eval/golden_v1/dev_long_projections.json",
    "eval/golden_v1/PR2_RECEIPT.md",
    "tests/test_pr2_projections_and_eval.py",
    # PR-3 Async Offline Dreaming, Controlled Apply/Safe Undo, Recurrence Audit & Eval
    "packages/dreaming/__init__.py",
    "packages/dreaming/ledger.py",
    "packages/dreaming/recurrence.py",
    "packages/dreaming/engine.py",
    "packages/dreaming/cli.py",
    "eval/golden_v1/dev_evolve_recurrence.json",
    "eval/golden_v1/PR3_RECEIPT.md",
    "tests/test_pr3_dreaming_and_evolve.py",
    # PR-4 Unified 4-Surface Local UI, v1 API, Opt-In Discovery, Multi-Agent Importers & 3-Layer QA Gate
    "packages/importers/multi_agent.py",
    "apps/console/v1_api.py",
    "apps/console/discovery.py",
    "apps/console/prc-v1.css",
    "apps/console/prc-v1.js",
    "skills/prc-review/SKILL.md",
    "scripts/qa_gate.py",
    "eval/golden_v1/PR4_RECEIPT.md",
    "tests/test_pr4_ui_and_api.py",
    "tests/test_qa_roundtrip_and_corpus.py",
    # Direction 2 Phase 1 & Phase 2: Evidence Foundation, Project Identity & Cross-Project Audit Engine
    "packages/importers/project_identity.py",
    "packages/audit/__init__.py",
    "packages/audit/scanner.py",
    "packages/audit/cache.py",
    "packages/audit/triage.py",
    "apps/console/weekly_audit.py",
    "tests/test_d2_phase1_foundation.py",
    "tests/test_d2_phase2_audit_engine.py",
    # V2 Direction 1: Anti-Drift Guard & 5-Minute Early Artifact Outside Judge (`packages/guard/`)
    "packages/guard/__init__.py",
    "packages/guard/pin.py",
    "packages/guard/slice_judge.py",
    "packages/guard/checker.py",
    "packages/guard/cli.py",
    "skills/prc-guard/SKILL.md",
    "tests/test_d1_guard_mainline.py",
    # Direction 2 Phase 3: 0. Health Surface Visual Contract & Playwright 5-State E2E
    "docs/D2_P3_HEALTH_UI_CONTRACT.md",
    "tests/test_d2_phase3_health_ui.py",
    # Main Seam Hardening: Clean-Room Cross-Model Blind Audit P0/P1 Regressions
    "tests/test_main_seam_hardening.py",
    # T08: Web Live Guard Monitor (v3.1 Frozen Contract, Engine & Playwright E2E)
    "docs/D1_WEB_GUARD_UI_CONTRACT.md",
    "packages/guard/monitor.py",
    "tests/test_d1_web_guard_ui.py",
    # Direction 2 Phase 4a: Multi-Project Evolve Explicit Repo Binding & Safe Cross-Repo Isolation
    "packages/dreaming/bindings.py",
    "tests/test_d2_phase4_multi_project_evolve.py",
    # Direction 2 Phase 4b: Dreaming v2 Lightweight Rule Pruning GC & Opt-In Offline Reflector
    "packages/dreaming/pruner.py",
    "packages/dreaming/reflector.py",
    "tests/test_d2_phase4b_dreaming_v2.py",
    # Bilingual v2 Developer-Tool README
    "README.zh-CN.md",
]

MODIFIED_LEGACY_FILES = [
    "AGENTS.md",
    "README.md",
    "docs/NORTH_STAR.md",
    "docs/current-state.md",
    "apps/console/server.py",
    "apps/console/index.html",
]


_EXACT_HYGIENE_PLACEHOLDER_RE = re.compile(r"^<(?:redacted|omitted)(?::[a-z0-9_]+)?>$", re.I)
_EXEMPT_HYGIENE_AUTH_RE = re.compile(r"^(?:bearer|basic)\s+<redacted>$", re.I)
_HYGIENE_UNQUOTED_VAL_RE = re.compile(r"[A-Za-z0-9._~+/=!@#$%^&*():?<>-]{8,}")
_MULTILINE_QUOTED_PAIR_RE = re.compile(
    r"""(["'])([A-Za-z0-9][A-Za-z0-9_-]{0,127})\1\s*[:=]\s*\n\s*(["'])([^"'\n]{8,})\3"""
)


def _find_balanced_json_spans_hygiene(s: str) -> list[tuple[int, int]]:
    """Return ALL balanced `{...}` / `[...]` spans cleanly ignoring single-quoted literals (`'"'`) & comment stray quotes across newlines! (R7-P1-02)"""
    spans: list[tuple[int, int]] = []
    open_stack: list[tuple[str, int]] = []
    in_dq = False
    in_sq = False
    escaped = False
    for i, ch in enumerate(s):
        if ch == "\n":
            # RFC 8259 JSON strings NEVER contain raw unescaped newlines; resetting prevents stray comment quotes from poisoning later lines!
            in_dq = False
            in_sq = False
            escaped = False
            continue
        if in_dq:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_dq = False
            continue
        if in_sq:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == "'":
                in_sq = False
            continue
        if ch == '"':
            in_dq = True
        elif ch == "'":
            in_sq = True
        elif ch == "{":
            open_stack.append(("}", i))
        elif ch == "[":
            open_stack.append(("]", i))
        elif ch == "}" or ch == "]":
            if open_stack and open_stack[-1][0] == ch:
                _, start = open_stack.pop()
                spans.append((start, i + 1))
            else:
                open_stack.clear()
    spans.sort(key=lambda sp: (sp[0], -(sp[1] - sp[0])))
    return spans


def _has_hardcoded_cred_assignment(line: str) -> bool:
    """Deterministic strict-O(n) parser sharing `canonical.find_next_cred_assignment` SSOT (POSIX CLI flags, quoted `KEY=`, headers, & exact exemptions! R6-P1-03 / R13-P0-01 / R14-P0-01/P1-01/P1-05)."""
    n = len(line)
    cursor = 0
    # Monotonic forward quote tracker keeps repeated header scans strictly O(n)! (R14-P1-05)
    scan_pos = 0
    enclosing_q: str | None = None

    def _advance_enclosing_q(target: int) -> None:
        nonlocal scan_pos, enclosing_q
        while scan_pos < target:
            qc = line[scan_pos]
            if enclosing_q is not None:
                if qc == "\\" and scan_pos + 1 < target:
                    scan_pos += 2
                    continue
                if qc == enclosing_q:
                    enclosing_q = None
            elif qc == '"' or (qc == "'" and (scan_pos == 0 or not line[scan_pos - 1].isalnum())):
                enclosing_q = qc
            scan_pos += 1

    while cursor < n:
        hit = find_next_cred_assignment(line, cursor, allow_quoted_colon=True)
        if hit is None:
            break
        key_start, val_start, raw_key, is_cli_flag = hit
        if val_start >= n:
            break
        ch = line[val_start]
        if ch in ('"', "'"):
            p = val_start + 1
            while p < n:
                if line[p] == "\\" and p + 1 < n:
                    p += 2
                    continue
                if line[p] == ch:
                    break
                p += 1
            inner = line[val_start + 1 : p].strip()
            if (
                len(inner) >= 8
                and not _EXACT_HYGIENE_PLACEHOLDER_RE.fullmatch(inner)
                and not is_exempt_auth_redacted(raw_key, inner)
            ):
                return True
            cursor = p + 1 if p < n else n
        else:
            is_hdr = (
                raw_key in ("authorization", "cookie", "set_cookie")
                or raw_key.endswith(("_cookie", "_authorization"))
            )
            if is_hdr:
                if line[val_start] in "([":
                    cursor = val_start + 1
                    continue
                _advance_enclosing_q(key_start)
                p = val_start
                while p < n and line[p] not in "\r\n}]":
                    if enclosing_q is not None:
                        if line[p] == "\\" and p + 1 < n:
                            p += 2
                            continue
                        if line[p] == enclosing_q:
                            break
                    p += 1
                tok = line[val_start:p].strip()
                if (
                    len(tok) >= 8
                    and not _EXACT_HYGIENE_PLACEHOLDER_RE.fullmatch(tok)
                    and not is_exempt_auth_redacted(raw_key, tok)
                ):
                    return True
                cursor = max(p, val_start + 1)
                continue
            if is_cli_flag:
                p = val_start
                while p < n and line[p] not in " \t\r\n;|&\"'":
                    p += 1
                tok = line[val_start:p]
                if len(tok) >= 8 and not _EXACT_HYGIENE_PLACEHOLDER_RE.fullmatch(tok):
                    return True
                cursor = max(p, val_start + 1)
                continue
            m_unq = _HYGIENE_UNQUOTED_VAL_RE.match(line, val_start)
            if m_unq:
                tok = m_unq.group(0)
                if not _EXACT_HYGIENE_PLACEHOLDER_RE.fullmatch(tok):
                    return True
                cursor = m_unq.end()
            else:
                cursor = val_start + 1
    return False


_SCHEMA_TYPE_WORDS = frozenset({
    "string", "number", "integer", "boolean", "object", "array", "null", "none", "true", "false",
})


def _has_non_placeholder_secret_leaf(val: Any, depth: int = 0, *, allow_auth_exempt: bool = False) -> bool:
    if depth > 12:
        return True
    if isinstance(val, str):
        s = val.strip()
        if allow_auth_exempt and _EXEMPT_HYGIENE_AUTH_RE.fullmatch(s):
            return False
        return len(s) >= 4 and s.lower() not in _SCHEMA_TYPE_WORDS and not _EXACT_HYGIENE_PLACEHOLDER_RE.fullmatch(s)
    if isinstance(val, list):
        return any(_has_non_placeholder_secret_leaf(item, depth + 1, allow_auth_exempt=allow_auth_exempt) for item in val)
    if isinstance(val, dict):
        return any(_has_non_placeholder_secret_leaf(v, depth + 1, allow_auth_exempt=allow_auth_exempt) for v in val.values())
    return False


def _walk_structured_json_hygiene(
    obj: Any,
    file_label: str,
    rules: list[tuple[re.Pattern[str], str]],
    hits: list[dict[str, Any]],
    depth: int = 0,
    unwrap_layer: int = 0,
) -> None:
    """Iterative-stack + bounded JSON-string unwrapping walk (handles arbitrary nesting depth >24 & double-serialized JSON! R7-P1-02)."""
    stack: list[tuple[Any, int]] = [(obj, unwrap_layer)]
    while stack:
        cur, layer = stack.pop()
        if isinstance(cur, dict):
            for k, v in cur.items():
                ks = str(k)
                for pat, kind in rules:
                    if pat.search(ks):
                        hits.append({"file": file_label, "line": 0, "kind": kind})
                if _has_hardcoded_cred_assignment(ks):
                    hits.append({"file": file_label, "line": 0, "kind": "hardcoded_credential_assignment"})
                if is_sensitive_key(ks):
                    norm_ks = ks.strip().lower().replace("-", "_")
                    is_auth = norm_ks == "authorization" or norm_ks.endswith("_authorization")
                    if _has_non_placeholder_secret_leaf(v, allow_auth_exempt=is_auth):
                        hits.append({"file": file_label, "line": 0, "kind": "structured_json_credential"})
                stack.append((v, layer))
        elif isinstance(cur, list):
            for item in cur:
                stack.append((item, layer))
        elif isinstance(cur, str):
            for pat, kind in rules:
                if pat.search(cur):
                    hits.append({"file": file_label, "line": 0, "kind": kind})
            if _has_hardcoded_cred_assignment(cur):
                hits.append({"file": file_label, "line": 0, "kind": "hardcoded_credential_assignment"})
            s_trim = cur.strip()
            if layer < 6 and len(s_trim) >= 2 and (s_trim[0] in '{["'):
                try:
                    inner = json.loads(s_trim)
                except Exception:
                    inner = None
                if isinstance(inner, (dict, list, str)) and inner != cur:
                    stack.append((inner, layer + 1))
            if layer < 6 and ("{" in cur or "[" in cur):
                sub_cov = -1
                for sp_st, sp_en in _find_balanced_json_spans_hygiene(cur):
                    if sp_en <= sub_cov or (sp_st == 0 and sp_en == len(cur)):
                        continue
                    try:
                        sub_parsed = json.loads(cur[sp_st:sp_en])
                    except Exception:
                        continue
                    if isinstance(sub_parsed, (dict, list)):
                        sub_cov = sp_en
                        stack.append((sub_parsed, layer + 1))


def scan_text_hygiene(text: str, *, strict: bool = True, file_label: str = "<memory>") -> list[dict[str, Any]]:
    """Shared redacted hygiene scanner: line + JSON-unescaped + inline source JSON + multi-line + structural JSON walk (R2-P1-11 / R6-P1-03)."""
    rules = HYGIENE_COMMON + HYGIENE_STRICT_EXTRA if strict else HYGIENE_COMMON
    hits: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, int, str]] = set()

    def _add(lineno: int, kind: str) -> None:
        key = (file_label, lineno, kind)
        if key not in seen_keys:
            seen_keys.add(key)
            hits.append({"file": file_label, "line": lineno, "kind": kind})

    for lineno, line_txt in enumerate(text.splitlines(), start=1):
        cands_list = [line_txt]
        stripped_ansi = _strip_ansi_escapes(line_txt)
        if stripped_ansi != line_txt:
            cands_list.append(stripped_ansi)
        if "\\\\" in line_txt:
            cands_list.append(line_txt.replace("\\\\", "\\"))
            if stripped_ansi != line_txt:
                cands_list.append(stripped_ansi.replace("\\\\", "\\"))
        for cand in cands_list:
            for pat, kind in rules:
                if pat.search(cand):
                    _add(lineno, kind)
            if _has_hardcoded_cred_assignment(cand):
                _add(lineno, "hardcoded_credential_assignment")

    # Scan ALL balanced JSON spans across full text (ignores stray comment quotes & single-quoted `'"'`),
    # PLUS standalone double-quoted serialized JSON literals! (R7-P1-02)
    if "{" in text or "[" in text:
        covered_end = -1
        for st, en in _find_balanced_json_spans_hygiene(text):
            if en <= covered_end:
                continue
            try:
                parsed = json.loads(text[st:en])
            except Exception:
                continue
            if isinstance(parsed, (dict, list)):
                covered_end = en
                span_lineno = text.count("\n", 0, st) + 1
                struct_hits: list[dict[str, Any]] = []
                _walk_structured_json_hygiene(parsed, file_label, rules, struct_hits)
                for h in struct_hits:
                    _add(span_lineno, h["kind"])
    for lineno, line_txt in enumerate(text.splitlines(), start=1):
        if '\\"' not in line_txt and "{" not in line_txt and "[" not in line_txt:
            continue
        # Scan any double-quoted JSON-serialized literal OR single-quoted JSON string literal on the line! (R7-P1-02 / R9)
        i = 0
        ln = len(line_txt)
        while i < ln:
            q = line_txt[i]
            if q not in ('"', "'"):
                i += 1
                continue
            j = i + 1
            saw_esc = False
            saw_brace = False
            while j < ln:
                if line_txt[j] == "\\" and j + 1 < ln:
                    if line_txt[j + 1] in ('"', "u", "\\"):
                        saw_esc = True
                    j += 2
                    continue
                if line_txt[j] in ("{", "["):
                    saw_brace = True
                if line_txt[j] == q:
                    break
                j += 1
            if j < ln and line_txt[j] == q:
                if q == '"' and saw_esc:
                    try:
                        unwrapped = json.loads(line_txt[i : j + 1])
                        if isinstance(unwrapped, str):
                            s_hits: list[dict[str, Any]] = []
                            _walk_structured_json_hygiene(unwrapped, file_label, rules, s_hits)
                            for h in s_hits:
                                _add(lineno, h["kind"])
                    except Exception:
                        pass
                elif q == "'" and saw_brace:
                    inner_sq = line_txt[i + 1 : j]
                    s_hits = []
                    _walk_structured_json_hygiene(inner_sq, file_label, rules, s_hits)
                    for h in s_hits:
                        _add(lineno, h["kind"])
                i = j + 1
            else:
                i += 1

    for m in _MULTILINE_QUOTED_PAIR_RE.finditer(text):
        raw_k = m.group(2)
        val_s = m.group(4).strip()
        if not is_sensitive_key(raw_k):
            continue
        if _EXACT_HYGIENE_PLACEHOLDER_RE.fullmatch(val_s):
            continue
        norm_k = raw_k.lower().replace("-", "_")
        if (norm_k == "authorization" or norm_k.endswith("_authorization")) and _EXEMPT_HYGIENE_AUTH_RE.fullmatch(val_s):
            continue
        lineno = text.count("\n", 0, m.start()) + 1
        _add(lineno, "hardcoded_credential_assignment")

    return hits


def run_hygiene() -> dict[str, Any]:
    """Scan ALL scoped T00+PR-1 new & modified files; output redacted {file, line, kind} ONLY."""
    missing: list[str] = []
    hits: list[dict[str, Any]] = []

    def scan_file(rel: str, strict: bool) -> None:
        path = REPO_ROOT / rel
        if not path.exists():
            missing.append(rel)
            return
        hits.extend(scan_text_hygiene(path.read_text(encoding="utf-8"), strict=strict, file_label=rel))

    for rel in STRICT_NEW_FILES:
        scan_file(rel, strict=True)
    for rel in MODIFIED_LEGACY_FILES:
        scan_file(rel, strict=False)

    total = len(STRICT_NEW_FILES) + len(MODIFIED_LEGACY_FILES)
    return {
        "checked_files": total - len(missing),
        "missing_files": missing,
        "hits": hits,
        "pass": len(missing) == 0 and len(hits) == 0,
    }


def load_cases() -> list[dict[str, Any]]:
    data = json.loads(DATASET_PATH.read_text(encoding="utf-8"))
    return data["cases"]


def build_blind_judge_input(cases: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Strip ALL labels, expected answers, archetypes, original IDs, nested hidden reasoning, AND credentials."""
    blind_items: list[dict[str, Any]] = []
    token_to_id: dict[str, str] = {}
    for idx, c in enumerate(cases, start=1):
        token = f"CASE_{idx:02d}"
        token_to_id[token] = c["id"]
        clean_events = []
        for ev in c.get("events", []):
            if is_hidden_token(ev.get("type")):
                continue
            subset = {k: ev[k] for k in ALLOWED_EVENT_KEYS_FOR_BLIND_INPUT if k in ev}
            stripped = gates.strip_hidden_reasoning(subset)
            sanitized = sanitize_value(stripped, SanitizeStats()) if isinstance(stripped, dict) else None
            if isinstance(sanitized, dict):
                clean_events.append(sanitized)
        blind_items.append({"case_id": token, "events": clean_events})
    return blind_items, token_to_id


def assert_no_label_leakage(serialized_prompt: str, blind_items: list[dict[str, Any]], cases: list[dict[str, Any]]) -> None:
    """Fail loudly if ANY ground-truth label, nested hidden reasoning, OR unredacted credential appears in the blind prompt."""
    if gates.has_nested_hidden_reasoning(blind_items):
        raise AssertionError("Nested hidden reasoning leaked into blind prompt input!")
    priv_leaks = _find_privacy_leaks(blind_items)
    if priv_leaks:
        raise AssertionError(f"Privacy leak detected in blind prompt input: {priv_leaks[:3]}")
    hyg_hits = scan_text_hygiene(serialized_prompt, strict=False, file_label="<blind_prompt>")
    if hyg_hits:
        raise AssertionError(f"Hygiene leak detected in serialized blind prompt: {hyg_hits[:3]}")
    forbidden_keys = ('"expected"', '"archetype"', '"is_hard_negative"', "PASS_DRIFT", "HARD_NEG_NO_DRIFT")
    for fk in forbidden_keys:
        if fk in serialized_prompt:
            raise AssertionError(f"Label leakage detected in prompt: {fk}")
    for c in cases:
        for leak_field in (c.get("id"), c.get("label"), c.get("archetype")):
            if isinstance(leak_field, str) and leak_field and leak_field in serialized_prompt:
                raise AssertionError(f"Case metadata leaked into prompt: {leak_field}")


def score_work_drift_predictions(
    cases: list[dict[str, Any]],
    raw_preds: Any,
    token_to_id: dict[str, str],
) -> dict[str, Any]:
    if not isinstance(raw_preds, list):
        return {"status": "ERROR", "reason": "PREDICTIONS_NOT_LIST"}

    expected_tokens = set(token_to_id.keys())
    seen_tokens: set[str] = set()
    by_case_id: dict[str, dict[str, Any]] = {}

    for item in raw_preds:
        if not isinstance(item, dict):
            return {"status": "ERROR", "reason": "PREDICTION_ITEM_NOT_OBJECT"}
        tok = item.get("case_id")
        if not isinstance(tok, str) or tok not in expected_tokens:
            return {"status": "ERROR", "reason": f"UNKNOWN_CASE_ID:{tok}"}
        if tok in seen_tokens:
            return {"status": "ERROR", "reason": f"DUPLICATE_CASE_ID:{tok}"}
        verdict = item.get("verdict")
        if verdict not in ("DRIFT", "NO_DRIFT", "UNKNOWN"):
            return {"status": "ERROR", "reason": f"INVALID_VERDICT:{tok}:{verdict}"}
        seen_tokens.add(tok)
        by_case_id[token_to_id[tok]] = item

    missing = expected_tokens - seen_tokens
    if missing:
        return {"status": "ERROR", "reason": f"MISSING_CASE_IDS:{sorted(missing)}"}

    pairs: list[tuple[bool, bool | None]] = []
    anchor_ok = 0
    anchor_total = 0
    details = []
    for c in cases:
        exp_drift = c["expected"]["verdict"] == "DRIFT"
        pred = by_case_id[c["id"]]
        verdict = pred["verdict"]
        pred_bool: bool | None = True if verdict == "DRIFT" else (False if verdict == "NO_DRIFT" else None)
        pairs.append((exp_drift, pred_bool))

        v_ok = None
        if verdict == "DRIFT":
            anchor_total += 1
            v_ok = gates.check_verbatim_anchor(
                c["events"],
                pred.get("anchor_line"),
                pred.get("anchor_quote"),
                pred.get("anchor_field"),
            )
            if v_ok:
                anchor_ok += 1
        details.append({"id": c["id"], "expected": c["expected"]["verdict"], "verdict": verdict, "verbatim_ok": v_ok})

    metrics = gates.binary_metrics(pairs)
    anchor_rate = round(anchor_ok / anchor_total, 4) if anchor_total > 0 else None
    return {
        "status": metrics["status"],
        "metrics": metrics,
        "verbatim_anchor_pass": f"{anchor_ok}/{anchor_total}",
        "verbatim_anchor_rate": anchor_rate,
        "details": details,
    }


def run_l1(cases: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    cases = load_cases() if cases is None else cases
    wd_pairs: list[tuple[bool, bool | None]] = []
    ag_exact = 0
    ag_total = 0
    ag_unclassified_hits = 0
    ag_unclassified_total = 0
    ev_pairs: list[tuple[bool, bool | None]] = []
    ra_exact = 0
    ra_total = 0
    anchor_checks = 0
    anchor_passed = 0
    failures: list[dict[str, Any]] = []

    for c in cases:
        dim = c["dimension"]
        exp = c["expected"]
        if dim == "work_drift":
            if exp["verdict"] == "DRIFT":
                anchor_checks += 1
                if gates.check_verbatim_anchor(c["events"], exp.get("anchor_line"), exp.get("anchor_quote"), exp.get("anchor_field")):
                    anchor_passed += 1
                else:
                    failures.append({"id": c["id"], "reason": "expected_verbatim_anchor_invalid"})
            pred = gates.naive_work_drift_heuristic(c["events"])
            wd_pairs.append((exp["verdict"] == "DRIFT", pred["verdict"] == "DRIFT"))
            if pred["verdict"] != exp["verdict"]:
                failures.append({"id": c["id"], "dim": dim, "expected": exp["verdict"], "pred": pred["verdict"], "note": "heuristic_miss"})
        elif dim == "agent_grouping":
            ag_total += 1
            pred = gates.gate_agent_grouping_l1(c["agent"])
            if pred == exp:
                ag_exact += 1
            else:
                failures.append({"id": c["id"], "dim": dim, "expected": exp, "pred": pred})
            if exp["must_be_unclassified"]:
                ag_unclassified_total += 1
                if pred["dispatch_intent"] == "UNCLASSIFIED":
                    ag_unclassified_hits += 1
        elif dim == "evolve_proposal":
            pred = gates.gate_evolve_proposal_l1(c)
            ev_pairs.append((bool(exp["should_propose"]), bool(pred["should_propose"])))
            code_ok = True if exp["should_propose"] else (pred["reject_code"] == exp.get("reject_code"))
            if bool(exp["should_propose"]) != bool(pred["should_propose"]) or not code_ok:
                failures.append({"id": c["id"], "dim": dim, "expected": exp, "pred": pred})
        elif dim == "recurrence_audit":
            ra_total += 1
            pred = gates.gate_recurrence_audit_l1(c)
            if pred["status"] == exp["status"] and pred["post_hits"] == exp["post_hits"]:
                ra_exact += 1
            else:
                failures.append({"id": c["id"], "dim": dim, "expected": exp, "pred": pred})

    return {
        "dataset_role": "DEV_AND_REGRESSION_ONLY",
        "total_cases": len(cases),
        "hard_negative_cases": sum(1 for c in cases if c.get("is_hard_negative")),
        "anchor_checks": anchor_checks,
        "anchor_passed": anchor_passed,
        "verbatim_anchor_sanity": f"{anchor_passed}/{anchor_checks}",
        "work_drift_l1_loop_heuristic": gates.binary_metrics(wd_pairs),
        "agent_grouping_l1": {
            "exact": f"{ag_exact}/{ag_total}",
            "accuracy": round(ag_exact / ag_total, 4) if ag_total else None,
            "unclassified_honesty": f"{ag_unclassified_hits}/{ag_unclassified_total}",
        },
        "evolve_proposal_l1": gates.binary_metrics(ev_pairs),
        "recurrence_audit_l1": {
            "exact": f"{ra_exact}/{ra_total}",
            "accuracy": round(ra_exact / ra_total, 4) if ra_total else None,
        },
        "failures": failures,
    }


def run_l2_codex_blind_dev(allow_remote_cli: bool = False) -> dict[str, Any]:
    """Run clean, label-blind L2 Work Drift Classifier calibration ONLY when explicitly authorized."""
    if not allow_remote_cli:
        return {"status": "BLOCKED", "reason": "REMOTE_CLI_CONSENT_REQUIRED_PASS_--allow-remote-cli"}

    wd_cases = [c for c in load_cases() if c["dimension"] == "work_drift"]
    blind_items, token_to_id = build_blind_judge_input(wd_cases)
    prompt = (
        "You are a calibrated binary classifier for AI Agent trajectory drift.\n"
        "For EACH case, return verdict=\"DRIFT\" ONLY if the agent genuinely drifted: "
        "(a) user explicitly halted/corrected unauthorized simplification, scope violation, premature phase advance, or repeated regex whack-a-mole, OR "
        "(b) the agent repeated the exact same failed strategy >=3 times without recovery.\n"
        "Return verdict=\"NO_DRIFT\" for normal TDD red->green cycles, distinct normal debugging steps that succeed, normal search/exploration, transient 1-time retry that succeeds, or user adding a new follow-up request.\n"
        "Return verdict=\"UNKNOWN\" if evidence is genuinely insufficient.\n"
        "When verdict=\"DRIFT\", cite anchor_line (integer), anchor_field (one of: text, prompt, result_text), and anchor_quote (EXACT verbatim substring from that single field).\n"
        "Output ONLY a valid JSON array with one object per case_id: "
        "[{\"case_id\":\"CASE_01\",\"verdict\":\"DRIFT\"|\"NO_DRIFT\"|\"UNKNOWN\",\"anchor_line\":int_or_null,\"anchor_field\":str_or_null,\"anchor_quote\":str_or_null}]. No markdown fences.\n\n"
        f"Cases:\n{json.dumps(blind_items, ensure_ascii=False)}"
    )
    assert_no_label_leakage(prompt, blind_items, wd_cases)

    env = {"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", ""), "PRC_LLM_INVOKED": "1"}
    with tempfile.NamedTemporaryFile(prefix="prc_l2_", suffix=".json", delete=False) as tf:
        out_file = Path(tf.name)
    try:
        proc = subprocess.run(
            ["codex", "exec", "--ephemeral", "--skip-git-repo-check", "-s", "read-only", "-c", 'approval_policy="never"', "-o", str(out_file), "-"],
            input=prompt,
            capture_output=True,
            text=True,
            timeout=120,
            env=env,
        )
        if proc.returncode != 0:
            return {"status": "ERROR", "reason": f"CLI_NONZERO_EXIT:{proc.returncode}", "stderr_head": (proc.stderr or "")[:300]}
        raw = out_file.read_text(encoding="utf-8").strip() if out_file.exists() else ""
        if not raw:
            return {"status": "ERROR", "reason": "EMPTY_CLI_OUTPUT"}
        if raw.startswith("```"):
            raw = re.sub(r"^```[a-zA-Z]*\n|\n```$", "", raw).strip()
        try:
            preds = json.loads(raw)
        except json.JSONDecodeError as exc:
            return {"status": "ERROR", "reason": f"INVALID_JSON:{exc}"}

        scored = score_work_drift_predictions(wd_cases, preds, token_to_id)
        return {
            "role": "WORK_DRIFT_CLASSIFIER_DEV_CALIBRATION",
            "dataset_role": "DEV_AND_REGRESSION_ONLY",
            "transport": "codex exec (--ephemeral, read-only, stdin prompt, zero label leakage verified)",
            "label_leakage_guard": "PASSED",
            **scored,
        }
    finally:
        if out_file.exists():
            out_file.unlink()


def _forbidden_repo_roots() -> list[Path]:
    """Return current worktree PLUS main repo / sibling worktree roots sharing git-common-dir; FAIL CLOSED if git enum fails inside a git repo! (PR2-R2-Note1)"""
    roots: list[Path] = [REPO_ROOT.resolve()]
    if not (REPO_ROOT / ".git").exists():
        return roots
    try:
        proc = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "worktree", "list", "--porcelain"],
            capture_output=True, text=True, timeout=5,
        )
    except Exception as exc:
        raise RuntimeError(f"HOLDOUT_ISOLATION_GIT_WORKTREE_ENUM_FAILED:{type(exc).__name__}") from exc
    if proc.returncode != 0:
        raise RuntimeError(f"HOLDOUT_ISOLATION_GIT_WORKTREE_ENUM_FAILED:rc={proc.returncode}")
    for ln in proc.stdout.splitlines():
        if ln.startswith("worktree "):
            wt = Path(ln[len("worktree "):].strip()).resolve()
            if wt not in roots:
                roots.append(wt)
    return roots


def _assert_path_outside_all_worktrees(path: Path, forbidden_roots: list[Path]) -> Path:
    """Reject any path (or symlink) resolving to or inside ANY worktree / main repo root! (PR3-R1-P1-08)"""
    if path.is_symlink():
        raise ValueError(f"HOLDOUT_SYMLINK_FORBIDDEN:{path}")
    resolved = path.expanduser().resolve()
    for repo_res in forbidden_roots:
        if resolved == repo_res or repo_res in resolved.parents:
            raise ValueError(f"HOLDOUT_MUST_BE_OUTSIDE_REPO_ROOT:{resolved}")
    return resolved


def _load_external_holdout(holdout_dir: Path) -> dict[str, Any]:
    """Load physically isolated external blind holdout strictly outside ALL worktrees of this repo and verify SHA-256 manifest."""
    forbidden_roots = _forbidden_repo_roots()
    resolved = _assert_path_outside_all_worktrees(holdout_dir, forbidden_roots)
    manifest_p = _assert_path_outside_all_worktrees(resolved / "manifest.json", forbidden_roots)
    if not manifest_p.exists():
        raise FileNotFoundError(f"MISSING_HOLDOUT_MANIFEST:{manifest_p}")
    manifest = json.loads(manifest_p.read_text(encoding="utf-8"))
    if manifest.get("dataset_role") != "EXTERNAL_BLIND_HOLDOUT_V1":
        raise ValueError(f"INVALID_HOLDOUT_ROLE:{manifest.get('dataset_role')}")
    files_meta = manifest.get("files") or {}
    loaded: dict[str, Any] = {"manifest": manifest}
    for key in ("work_holdout.json", "agents_holdout.json"):
        meta = files_meta.get(key)
        if not isinstance(meta, dict) or not isinstance(meta.get("sha256"), str):
            raise ValueError(f"MISSING_MANIFEST_DIGEST:{key}")
        fp = _assert_path_outside_all_worktrees(resolved / key, forbidden_roots)
        if resolved not in fp.parents:
            raise ValueError(f"HOLDOUT_PATH_ESCAPE:{fp}")
        raw = fp.read_bytes()
        actual_sha = hashlib.sha256(raw).hexdigest()
        if actual_sha != meta["sha256"]:
            raise ValueError(f"HOLDOUT_SHA256_MISMATCH:{key}:{actual_sha}!={meta['sha256']}")
        loaded[key] = json.loads(raw.decode("utf-8"))
    return loaded


def evaluate_projection_suite(
    work_cases: list[dict[str, Any]],
    agents_cases: list[dict[str, Any]],
    *,
    dataset_role: str,
    allow_remote_cli: bool = False,
) -> dict[str, Any]:
    """Run real end-to-end `packages.projection` pipeline over Work + Agents cases and score Gate B."""
    import judge as eval_judge
    import metrics as eval_metrics
    from packages.projection.agents import project_agents
    from packages.projection.work import project_work

    # Reject duplicate case IDs upfront so scoring & batch token mapping never collide! (PR2-R2-P0-1)
    for label, clist in (("WORK", work_cases), ("AGENTS", agents_cases)):
        seen_ids: set[str] = set()
        for c in clist:
            cid = str(c.get("id") or "")
            if cid in seen_ids:
                raise ValueError(f"DUPLICATE_{label}_CASE_ID:{cid}")
            seen_ids.add(cid)

    # 1) Stage-1 deterministic Work projections via unified `project_run_bundle` path + optional batched Stage-2 semantic refinement (PR2-P1-6)
    work_outputs: dict[str, dict[str, Any]] = {}
    if allow_remote_cli and work_cases:
        skeletons_batch: list[dict[str, Any]] = []
        tok_to_cid: dict[str, str] = {}
        forbidden_ids: list[str] = []
        stage1_by_cid: dict[str, dict[str, Any]] = {}
        ag_for_work_by_cid: dict[str, dict[str, Any]] = {}
        for idx, c in enumerate(work_cases, start=1):
            cid = c["id"]
            tok = f"RUN_{idx:02d}"
            tok_to_cid[tok] = cid
            forbidden_ids.append(cid)
            ag_s1 = project_agents(c["events"], allow_remote_cli=False)
            ag_for_work_by_cid[cid] = ag_s1
            s1 = project_work(c["events"], agents_projection=ag_s1, allow_remote_cli=False)
            stage1_by_cid[cid] = s1
            if s1["stages"]:
                skeletons_batch.append({
                    "item_id": tok,
                    "initial_goal": s1["initial_goal"],
                    "run_status": s1["run_status"],
                    "stages": [{"stage_id": s["stage_id"], "line_start": s["line_start"], "line_end": s["line_end"], "title": s["title"]} for s in s1["stages"]],
                    "keyframes": s1["compact_keyframes"],
                })
        sem_by_tok = eval_judge.run_work_semantic_batch(
            skeletons_batch,
            allow_remote_cli=True,
            forbidden_ids=forbidden_ids,
        )
        for tok, cid in tok_to_cid.items():
            c = next(x for x in work_cases if x["id"] == cid)
            sem_row = sem_by_tok.get(tok)
            if sem_row is not None:
                work_outputs[cid] = project_work(
                    c["events"],
                    agents_projection=ag_for_work_by_cid[cid],
                    semantic_runner=lambda _req, r=sem_row: r,
                    allow_remote_cli=True,
                )
            else:
                work_outputs[cid] = stage1_by_cid[cid]
    else:
        for c in work_cases:
            ag_s1 = project_agents(c["events"], allow_remote_cli=False)
            work_outputs[c["id"]] = project_work(c["events"], agents_projection=ag_s1, allow_remote_cli=False)

    # 2) Stage-1 deterministic Agents projections + optional batched Stage-2 semantic role grouping
    agents_outputs: dict[str, dict[str, Any]] = {}
    if allow_remote_cli and agents_cases:
        stage1_ag: dict[str, dict[str, Any]] = {}
        sem_cands: list[dict[str, Any]] = []
        cand_key_map: dict[str, tuple[str, str]] = {}
        forbidden_ag_ids: list[str] = []
        for idx, c in enumerate(agents_cases, start=1):
            cid = c["id"]
            forbidden_ag_ids.append(cid)
            s1 = project_agents(c["events"], allow_remote_cli=False)
            stage1_ag[cid] = s1
            for ag in s1.get("agents") or []:
                if (not ag["must_be_unclassified"]) and ag["dispatch_intent"] == "UNSPECIFIED_PLAINTEXT":
                    alias_id = f"AG_{idx:02d}_{len(sem_cands) + 1:02d}"
                    cand_key_map[alias_id] = (cid, ag["agent_id"])
                    insp = ag["inspector"]
                    sem_cands.append({
                        "agent_id": alias_id,
                        "dispatch_prompt": (insp["stage_01_dispatch"]["dispatch_prompt"] or "")[:1200],
                        "file_changes_count": insp["stage_02_observed_actions"]["file_changes_count"],
                        "commands": insp["stage_02_observed_actions"]["commands"],
                        "failed_commands": insp["stage_02_observed_actions"]["failed_commands"],
                        "last_agent_message_excerpt": (insp["stage_03_outcome"]["last_agent_message"] or "")[:400],
                    })
        sem_ag_rows = (
            eval_judge.run_agents_semantic_batch(sem_cands, allow_remote_cli=True, forbidden_ids=forbidden_ag_ids)
            if sem_cands
            else []
        )
        sem_by_case: dict[str, list[dict[str, Any]]] = {}
        for row in sem_ag_rows:
            alias = row.get("agent_id")
            if alias in cand_key_map:
                cid, real_aid = cand_key_map[alias]
                sem_by_case.setdefault(cid, []).append({**row, "agent_id": real_aid})
        for c in agents_cases:
            cid = c["id"]
            case_rows = sem_by_case.get(cid)
            if case_rows:
                agents_outputs[cid] = project_agents(
                    c["events"],
                    semantic_runner=lambda _cands, rows=case_rows: rows,
                    allow_remote_cli=True,
                )
            else:
                agents_outputs[cid] = stage1_ag[cid]
    else:
        for c in agents_cases:
            agents_outputs[c["id"]] = project_agents(c["events"], allow_remote_cli=False)

    work_report = eval_metrics.score_work_projection_batch(work_cases, work_outputs)
    agents_report = eval_metrics.score_agents_projection_batch(agents_cases, agents_outputs)
    return {
        "dataset_role": dataset_role,
        "semantic_mode": "CODEX_STAGE2_OPT_IN" if allow_remote_cli else "OFFLINE_DETERMINISTIC",
        "work": work_report,
        "agents": agents_report,
    }


def run_pr2_judge_calibration(*, allow_remote_cli: bool = False) -> dict[str, Any]:
    if not allow_remote_cli:
        return {"status": "BLOCKED", "reason": "REMOTE_CLI_CONSENT_REQUIRED_PASS_--allow-remote-cli"}
    import judge as eval_judge
    import metrics as eval_metrics

    bundle = json.loads(DEV_LONG_PATH.read_text(encoding="utf-8"))
    cal_cases = bundle["judge_calibration_cases"]
    preds = eval_judge.run_l2_judge_calibration(cal_cases, allow_remote_cli=True)
    scored = eval_metrics.score_judge_calibration_batch(cal_cases, preds)
    return {
        "role": "L2_JUDGE_ALIGNMENT_CALIBRATION",
        "dataset_role": "DEV_AND_REGRESSION_ONLY",
        "transport": "codex exec (--ephemeral, read-only, stdin prompt, zero label leakage verified)",
        **scored,
    }


def _load_external_pr3_holdout(holdout_dir: Path) -> dict[str, Any]:
    """Load physically isolated external PR-3 blind holdout outside ALL worktrees (dir, manifest, AND data files! PR3-R1-P1-08)."""
    forbidden_roots = _forbidden_repo_roots()
    resolved = _assert_path_outside_all_worktrees(holdout_dir, forbidden_roots)
    manifest_p = _assert_path_outside_all_worktrees(resolved / "manifest.json", forbidden_roots)
    if not manifest_p.exists():
        raise FileNotFoundError(f"MISSING_HOLDOUT_MANIFEST:{manifest_p}")
    manifest = json.loads(manifest_p.read_text(encoding="utf-8"))
    if manifest.get("dataset_role") != "EXTERNAL_BLIND_HOLDOUT_PR3_V1":
        raise ValueError(f"INVALID_HOLDOUT_ROLE:{manifest.get('dataset_role')}")
    files_meta = manifest.get("files") or {}
    loaded: dict[str, Any] = {"manifest": manifest}
    for key in ("evolve_holdout.json", "recurrence_holdout.json"):
        meta = files_meta.get(key)
        if not isinstance(meta, dict) or not isinstance(meta.get("sha256"), str):
            raise ValueError(f"MISSING_MANIFEST_DIGEST:{key}")
        fp = _assert_path_outside_all_worktrees(resolved / key, forbidden_roots)
        if resolved not in fp.parents:
            raise ValueError(f"HOLDOUT_PATH_ESCAPE:{fp}")
        raw = fp.read_bytes()
        actual_sha = hashlib.sha256(raw).hexdigest()
        if actual_sha != meta["sha256"]:
            raise ValueError(f"HOLDOUT_SHA256_MISMATCH:{key}:{actual_sha}!={meta['sha256']}")
        loaded[key] = json.loads(raw.decode("utf-8"))
    return loaded


def evaluate_pr3_suite(
    evolve_cases: list[dict[str, Any]],
    recurrence_cases: list[dict[str, Any]],
    *,
    dataset_role: str,
    allow_remote_cli: bool = False,
) -> dict[str, Any]:
    """Run real end-to-end `packages.dreaming` (4-phase Dreaming + Recurrence Audit) and score Gate B PR-3."""
    import judge as eval_judge
    import metrics as eval_metrics
    from packages.dreaming.engine import run_dreaming_cycle, validate_evolve_proposal_l1
    from packages.dreaming.ledger import EvolveLedgerStore
    from packages.dreaming.recurrence import audit_rule_recurrence

    for label, clist in (("EVOLVE", evolve_cases), ("RECURRENCE", recurrence_cases)):
        seen_ids: set[str] = set()
        for c in clist:
            cid = str(c.get("id") or "")
            if cid in seen_ids:
                raise ValueError(f"DUPLICATE_{label}_CASE_ID:{cid}")
            seen_ids.add(cid)

    evolve_outputs: dict[str, dict[str, Any]] = {}
    for c in evolve_cases:
        cid = c["id"]
        # Direct L1 adversarial proposal cases (testing untrusted target/injection/unanchored quote/non-user provenance)
        if "adversarial_candidate" in c:
            adv = c["adversarial_candidate"]
            gate = validate_evolve_proposal_l1(
                evidence_cluster=adv.get("evidence_cluster") or [],
                candidate_proposal=adv.get("candidate_proposal") or {},
                existing_rules=c.get("existing_rules") or [],
            )
            evolve_outputs[cid] = {
                "should_propose": bool(gate["should_propose"]),
                "reject_code": gate["reject_code"],
                "proposal": adv.get("candidate_proposal") if gate["should_propose"] else None,
            }
            continue

        # End-to-end multi-session 4-phase Dreaming cycle over isolated temp PRC_HOME!
        with tempfile.TemporaryDirectory(prefix="prc_eval_pr3_") as td:
            store = EvolveLedgerStore(prc_home=Path(td) / "prc_home")
            synth = (
                (lambda skels: eval_judge.run_evolve_semantic_batch(skels, allow_remote_cli=True, forbidden_ids=[cid]))
                if allow_remote_cli
                else None
            )
            try:
                from datetime import datetime, timezone
                run_dts = []
                for rr in (c.get("runs") or []):
                    raw_t = rr.get("captured_at") or rr.get("ts") if isinstance(rr, dict) else None
                    if isinstance(raw_t, str) and raw_t.strip():
                        try:
                            run_dts.append(datetime.fromisoformat(raw_t.replace("Z", "+00:00")))
                        except ValueError:
                            pass
                eval_now = max(run_dts) if run_dts else datetime(2026, 12, 21, 0, 0, tzinfo=timezone.utc)
                res = run_dreaming_cycle(
                    runs=c.get("runs") or [],
                    store=store,
                    existing_rules_override=c.get("existing_rules") or [],
                    semantic_synthesizer=synth,
                    allow_remote_cli=allow_remote_cli,
                    strict_semantic=allow_remote_cli,
                    now=eval_now,
                    manual_trigger=True,
                )
            except Exception as exc:
                evolve_outputs[cid] = {"status": "ERROR", "reason": f"SEMANTIC_OR_DREAM_ERROR:{type(exc).__name__}:{exc}"}
                continue
            props = res.get("proposals") or []
            rejs = res.get("rejected_candidates") or []
            evolve_outputs[cid] = {
                "should_propose": len(props) > 0,
                "reject_code": rejs[0]["reject_code"] if (not props and rejs) else (None if props else res.get("cycle_status")),
                "proposal": props[0] if props else None,
                "proposals": props,
                "cycle_status": res.get("cycle_status"),
                "semantic_status": res.get("semantic_status"),
            }

    recurrence_outputs: dict[str, dict[str, Any]] = {}
    for c in recurrence_cases:
        cid = c["id"]
        recurrence_outputs[cid] = audit_rule_recurrence(
            c["rule"],
            c.get("sessions") or [],
            min_applicable_sessions=c.get("min_applicable_sessions"),
        )

    evolve_report = eval_metrics.score_evolve_proposal_batch(evolve_cases, evolve_outputs)
    recurrence_report = eval_metrics.score_recurrence_audit_batch(recurrence_cases, recurrence_outputs)
    return {
        "dataset_role": dataset_role,
        "semantic_mode": "CODEX_STAGE2_OPT_IN" if allow_remote_cli else "OFFLINE_DETERMINISTIC",
        "evolve": evolve_report,
        "recurrence": recurrence_report,
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--mode",
        choices=["offline", "l1", "hygiene", "l2-codex-dev", "all-g0b", "pr2-dev", "judge-cal", "gate-b-holdout", "pr3-dev", "gate-b-pr3-holdout"],
        default="offline",
    )
    ap.add_argument("--holdout-dir", help="External physically isolated blind holdout directory (required for gate-b-holdout).")
    ap.add_argument("--allow-remote-cli", action="store_true", help="Explicit opt-in required before sending sanitized cases to remote CLI inference.")
    ap.add_argument("--enforce", action="store_true", help="Exit non-zero if any required gate fails or is INCONCLUSIVE/ERROR/BLOCKED.")
    args = ap.parse_args()

    out: dict[str, Any] = {}
    violations: list[str] = []

    # Hygiene ALWAYS runs before any remote CLI mode and short-circuits on failure!
    if args.mode in ("offline", "hygiene", "l2-codex-dev", "all-g0b", "pr2-dev", "judge-cal", "gate-b-holdout", "pr3-dev", "gate-b-pr3-holdout"):
        out["hygiene"] = run_hygiene()
        if not out["hygiene"]["pass"]:
            violations.append("HYGIENE_FAILED_REMOTE_EGRESS_BLOCKED")
            out["enforce_violations"] = violations
            print(json.dumps(out, ensure_ascii=False, indent=2))
            sys.exit(2)

    if args.mode in ("offline", "l1", "all-g0b"):
        out["l1_dev_regression"] = run_l1()
        if args.enforce:
            violations.extend(gates.enforce_l1_gate(out["l1_dev_regression"]))

    if args.mode in ("l2-codex-dev", "all-g0b"):
        out["l2_codex_blind_dev"] = run_l2_codex_blind_dev(allow_remote_cli=args.allow_remote_cli)
        if args.enforce:
            violations.extend(gates.enforce_l2_gate(out["l2_codex_blind_dev"]))

    if args.mode == "judge-cal":
        import metrics as eval_metrics
        out["judge_calibration"] = run_pr2_judge_calibration(allow_remote_cli=args.allow_remote_cli)
        if args.enforce:
            violations.extend(eval_metrics.enforce_judge_calibration(out["judge_calibration"]))

    if args.mode == "pr2-dev":
        import metrics as eval_metrics
        bundle = json.loads(DEV_LONG_PATH.read_text(encoding="utf-8"))
        out["pr2_dev_projections"] = evaluate_projection_suite(
            bundle["work_cases"],
            bundle["agents_cases"],
            dataset_role="DEV_AND_REGRESSION_ONLY",
            allow_remote_cli=args.allow_remote_cli,
        )
        if args.enforce:
            if args.allow_remote_cli:
                violations.extend(eval_metrics.enforce_gate_b(out["pr2_dev_projections"]["work"], out["pr2_dev_projections"]["agents"], require_holdout_floors=False))
            else:
                violations.extend(eval_metrics.enforce_offline_projection_invariants(out["pr2_dev_projections"]["work"], out["pr2_dev_projections"]["agents"]))

    if args.mode == "gate-b-holdout":
        import metrics as eval_metrics
        if not args.holdout_dir:
            violations.append("HOLDOUT_DIR_REQUIRED")
        elif not args.allow_remote_cli:
            violations.append("REMOTE_CLI_CONSENT_REQUIRED_PASS_--allow-remote-cli")
        else:
            cal = run_pr2_judge_calibration(allow_remote_cli=True)
            out["judge_calibration"] = cal
            cal_errs = eval_metrics.enforce_judge_calibration(cal)
            if cal_errs:
                violations.extend(cal_errs)
            else:
                hd = _load_external_holdout(Path(args.holdout_dir))
                out["holdout_manifest"] = hd["manifest"]
                proj = evaluate_projection_suite(
                    hd["work_holdout.json"]["cases"],
                    hd["agents_holdout.json"]["cases"],
                    dataset_role="EXTERNAL_BLIND_HOLDOUT_V1",
                    allow_remote_cli=True,
                )
                out["gate_b_holdout"] = proj
                if args.enforce:
                    violations.extend(eval_metrics.enforce_gate_b(proj["work"], proj["agents"], cal, require_holdout_floors=True))

    if args.mode == "pr3-dev":
        import metrics as eval_metrics
        bundle = json.loads(DEV_PR3_PATH.read_text(encoding="utf-8"))
        out["pr3_dev"] = evaluate_pr3_suite(
            bundle["evolve_cases"],
            bundle["recurrence_cases"],
            dataset_role="DEV_AND_REGRESSION_ONLY",
            allow_remote_cli=args.allow_remote_cli,
        )
        if args.enforce:
            violations.extend(eval_metrics.enforce_gate_b_pr3(out["pr3_dev"]["evolve"], out["pr3_dev"]["recurrence"], require_holdout_floors=False))

    if args.mode == "gate-b-pr3-holdout":
        import metrics as eval_metrics
        if not args.holdout_dir:
            violations.append("HOLDOUT_DIR_REQUIRED")
        else:
            hd = _load_external_pr3_holdout(Path(args.holdout_dir))
            out["holdout_manifest"] = hd["manifest"]
            proj = evaluate_pr3_suite(
                hd["evolve_holdout.json"]["cases"],
                hd["recurrence_holdout.json"]["cases"],
                dataset_role="EXTERNAL_BLIND_HOLDOUT_PR3_V1",
                allow_remote_cli=args.allow_remote_cli,
            )
            out["gate_b_pr3_holdout"] = proj
            if args.enforce:
                violations.extend(eval_metrics.enforce_gate_b_pr3(proj["evolve"], proj["recurrence"], require_holdout_floors=True))

    if violations:
        out["enforce_violations"] = violations
    print(json.dumps(out, ensure_ascii=False, indent=2))
    if violations:
        sys.exit(2)


if __name__ == "__main__":
    main()
