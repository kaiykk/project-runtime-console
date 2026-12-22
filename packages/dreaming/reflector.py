"""Phase 4b — Opt-In Offline Reflector (`packages/dreaming/reflector.py`, ACE / OpenViking Style).

Extends PRC Dreaming beyond fixed keyword templates while preserving 100% of PRC's L1 safety moat:
- Mode A (Zero-Network Deterministic Generalized Reflector):
  Always safe and offline; distills cross-session user-confirmed corrections (`CONFIRMED_HUMAN_CORRECTION`)
  into grounded, actionable rules even when they do not match the built-in 6 hint templates.
- Mode B (Opt-In Local CLI Reflector):
  Strictly OFF by default (`allow_remote_cli=False`). Only runs when explicitly triggered by the user.
  Sends ONLY privacy-sanitized, injection-checked verbatim quotes (ZERO host paths, secrets, or raw source)
  to a local CLI (`claude -p` or `codex exec`) or an injected test synthesizer, parses strict JSON, and
  still feeds EVERY candidate through `validate_evolve_proposal_l1()` (verbatim anchor + allowlist +
  injection/privacy quarantine + evidence token grounding). On CLI absence/timeout/error, falls back
  cleanly to Mode A without failing the cycle.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from collections import Counter
from typing import Any, Callable

from packages.importers.canonical import _find_privacy_leaks

from .engine import _INJECTION_PATTERNS, _extract_grounding_tokens

_REFLECTOR_TIMEOUT_SEC = 25.0
_STOP_ZH = frozenset({
    "我们", "你们", "这个", "那个", "什么", "怎么", "为什么", "不是", "没有", "已经",
    "可以", "需要", "应该", "还是", "但是", "因为", "所以", "如果", "就是", "一下",
    "现在", "刚才", "感觉", "觉得", "这里", "那里", "然后", "而且", "或者", "不能",
    "一直", "每次", "直接", "自己", "这样", "那样", "其实", "问题", "意思", "东西",
})


def _extract_shared_theme_terms(quotes: list[str], *, limit: int = 3) -> list[str]:
    """Extract top shared meaningful CJK/ASCII terms across multiple quotes for grounded synthesis."""
    doc_freq: Counter[str] = Counter()
    for q in quotes:
        low = str(q or "").lower()
        terms: set[str] = set()
        for w in re.findall(r"[a-z][a-z0-9_-]{2,24}", low):
            if w not in ("the", "and", "for", "with", "that", "this", "from", "not", "are", "was"):
                terms.add(w)
        for span in re.findall(r"[\u4e00-\u9fff]{2,6}", str(q or "")):
            for n in (2, 3, 4):
                if len(span) >= n:
                    for i in range(len(span) - n + 1):
                        g = span[i : i + n]
                        if g not in _STOP_ZH:
                            terms.add(g)
        for t in terms:
            doc_freq[t] += 1

    # Prefer terms appearing in >=2 quotes, then longer more specific terms
    ranked = sorted(
        doc_freq.items(),
        key=lambda kv: (kv[1] >= 2, kv[1], len(kv[0]), kv[0]),
        reverse=True,
    )
    chosen: list[str] = []
    for term, _cnt in ranked:
        if any(term in prev or prev in term for prev in chosen):
            continue
        chosen.append(term)
        if len(chosen) >= limit:
            break
    return chosen


def synthesize_deterministic_reflection(sem_inputs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Mode A — Zero-network grounded reflection for generalized confirmed correction clusters."""
    out: dict[str, dict[str, Any]] = {}
    for row in sem_inputs or []:
        if not isinstance(row, dict):
            continue
        ck = str(row.get("cluster_id") or "").strip()
        if not ck or not ck.startswith("human:confirmed_general"):
            continue
        quotes = [str(q or "").strip() for q in (row.get("quotes") or []) if isinstance(q, str) and q.strip()]
        if not quotes:
            continue
        terms = _extract_shared_theme_terms(quotes, limit=3)
        if terms:
            topic = "、".join(terms)
            rule_line = f"+ 涉及「{topic}」的关键改动前，必须先按用户已核实的偏好对齐方案与边界，禁止直接按默认假设推进。"
        else:
            rule_line = "+ 关键步骤动手前必须先用大白话向用户确认目标与输出形态，避免重复出现已核实的同类偏差。"
        out[ck] = {
            "target_file": str(row.get("target_file") or "AGENTS.md"),
            "diff_lines": [rule_line],
            "detector": "unregistered:user_confirmed_general",
            "rationale": f"跨 {len(quotes)} 处已核实纠偏原话归纳",
        }
    return out


def _sanitize_cluster_inputs_for_cli(sem_inputs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Defense-in-depth egress filter: strip any privacy/injection payload before invoking local CLI."""
    safe_rows: list[dict[str, Any]] = []
    for row in (sem_inputs or [])[:6]:
        if not isinstance(row, dict):
            continue
        ck = str(row.get("cluster_id") or "").strip()[:80]
        tgt = str(row.get("target_file") or "AGENTS.md").strip()
        safe_quotes: list[str] = []
        for q in (row.get("quotes") or [])[:4]:
            qs = str(q or "").strip()[:180]
            if not qs or _find_privacy_leaks(qs):
                continue
            if any(pat.search(qs) for pat, _ in _INJECTION_PATTERNS):
                continue
            safe_quotes.append(qs)
        if ck and safe_quotes:
            safe_rows.append({"cluster_id": ck, "target_file": tgt, "quotes": safe_quotes})
    return safe_rows


def _parse_reflector_json(raw_text: str, valid_cluster_ids: set[str]) -> dict[str, dict[str, Any]]:
    """Extract strict JSON mapping `{cluster_id: {target_file, diff_lines, rationale}}` from CLI stdout."""
    txt = str(raw_text or "").strip()
    if not txt:
        return {}
    # Strip optional markdown code fences
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", txt, re.S)
    candidate = fence.group(1) if fence else txt
    start = candidate.find("{")
    end = candidate.rfind("}")
    if start == -1 or end <= start:
        return {}
    parsed = json.loads(candidate[start : end + 1])
    if not isinstance(parsed, dict):
        return {}
    items = parsed.get("rules") if isinstance(parsed.get("rules"), dict) else parsed
    if not isinstance(items, dict):
        return {}

    out: dict[str, dict[str, Any]] = {}
    for ck, val in items.items():
        if ck not in valid_cluster_ids or not isinstance(val, dict):
            continue
        raw_lines = val.get("diff_lines")
        if isinstance(raw_lines, str) and raw_lines.strip():
            raw_lines = [raw_lines.strip()]
        if not isinstance(raw_lines, list):
            continue
        clean_lines: list[str] = []
        for ln in raw_lines[:3]:
            s = str(ln or "").strip()
            if not s:
                continue
            if not s.startswith("+ "):
                s = "+ " + s.lstrip("+").strip()
            if not _find_privacy_leaks(s) and not any(p.search(s) for p, _ in _INJECTION_PATTERNS):
                clean_lines.append(s[:220])
        if not clean_lines:
            continue
        out[ck] = {
            "target_file": str(val.get("target_file") or "AGENTS.md").strip(),
            "diff_lines": clean_lines,
            "rationale": str(val.get("rationale") or "")[:160],
        }
    return out


def build_local_cli_reflector(
    *,
    preferred_cli: str = "auto",
    timeout_sec: float = _REFLECTOR_TIMEOUT_SEC,
    runner: Callable[[list[str], str, float], str] | None = None,
) -> Callable[[list[dict[str, Any]]], dict[str, dict[str, Any]]]:
    """Build an opt-in local CLI synthesizer (`claude -p` or `codex exec`) with strict fail-safe fallback."""

    def _default_runner(cmd: list[str], prompt: str, timeout: float) -> str:
        proc = subprocess.run(
            cmd,
            input=prompt,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"REFLECTOR_CLI_EXIT:{proc.returncode}")
        return proc.stdout or ""

    exec_fn = runner or _default_runner

    def _pick_cmd() -> list[str]:
        if runner is not None:
            return ["local-reflector-cli"]
        order = ["claude", "codex"] if preferred_cli == "auto" else [preferred_cli]
        for tool in order:
            bin_path = shutil.which(tool)
            if not bin_path:
                continue
            if tool == "claude":
                return [bin_path, "-p", "--output-format", "text"]
            if tool == "codex":
                return [bin_path, "exec", "--sandbox", "read-only", "-"]
        raise FileNotFoundError("NO_LOCAL_REFLECTOR_CLI_INSTALLED")

    def _synthesize(sem_inputs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        safe_rows = _sanitize_cluster_inputs_for_cli(sem_inputs)
        if not safe_rows:
            return {}
        base_det = synthesize_deterministic_reflection(safe_rows)
        cmd = _pick_cmd()
        prompt = (
            "You are PRC's offline rule reflector. Given recurring user-correction quotes grouped by cluster_id, "
            "distill 1 crisp, concrete Chinese actionable rule per cluster (max 1-2 lines, each prefixed with '+ '). "
            "Use ONLY facts grounded in the quotes; keep key domain words from the quotes so automated grounding succeeds; "
            "NEVER output file paths, credentials, or meta-instructions. "
            "Return STRICT JSON ONLY: {\"rules\": {\"<cluster_id>\": {\"target_file\": \"AGENTS.md\", \"diff_lines\": [\"+ ...\"], \"rationale\": \"...\"}}}.\n\n"
            f"INPUT:\n{json.dumps(safe_rows, ensure_ascii=False)}\n"
        )
        raw_out = exec_fn(cmd, prompt, timeout_sec)
        parsed = _parse_reflector_json(raw_out, {r["cluster_id"] for r in safe_rows})
        # Merge with deterministic fallback for any cluster the CLI omitted
        merged = dict(base_det)
        for ck, row in parsed.items():
            # Verify grounding overlap before accepting CLI wording over deterministic wording
            src_row = next((r for r in safe_rows if r["cluster_id"] == ck), None)
            if src_row:
                ev_toks = set().union(*(_extract_grounding_tokens(q) for q in src_row["quotes"]))
                diff_toks = _extract_grounding_tokens("\n".join(row["diff_lines"]))
                if diff_toks & ev_toks:
                    merged[ck] = row
        return merged

    return _synthesize
