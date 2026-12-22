"""PRC v2 Direction 1 — Read-Only Guard Checker (Git Fence + OpenHands Stuck/Cycle Cap + Command-Bound Self-Report).

Reuses PRC & Direction 2's unified substrate (ZERO custom log parser!):
- Log loading delegates strictly to `packages.importers.{codex,claude_code,multi_agent}` or validated `prc.events.v1`.
- Strategy loop detection delegates directly to Direction 2's `packages.projection.work._detect_all_l1_strategy_loops`
  (filtering strictly for `same_target_confirmed=True`).
- Exit codes are hook-friendly (Claude Code `Stop`/`PreToolUse`, Pi, Git pre-commit):
  * `0` = OK
  * `2` = P0 fence / command-bound self-report violation
  * `3` = P1 cycle-cap / OpenHands stuck / strategy-loop drift
"""
from __future__ import annotations

import hashlib
import json
import platform
import re
import subprocess
from pathlib import Path
from typing import Any

from apps.console.discovery import detect_log_provider
from packages.importers.canonical import (
    is_hidden_token,
    iter_jsonl_bytes,
    validate_event_sequence,
)
from packages.importers.claude_code import import_claude_code
from packages.importers.codex import import_codex
from packages.importers.multi_agent import (
    import_antigravity,
    import_dsh,
    import_gemini_cli,
    import_pi_session,
)
from packages.projection.trace import get_event_line
from packages.projection.work import _detect_all_l1_strategy_loops

from .pin import match_glob, normalize_rel_path

_TEST_DEF_PATTERNS = (
    re.compile(r"^\s*(?:async\s+)?def\s+(test_[A-Za-z0-9_]+)\s*\("),
    re.compile(r"^\s*(?:it|test)\s*\(\s*['\"]([^'\"]{2,120})['\"]"),
    re.compile(r"^\s*func\s+(Test[A-Za-z0-9_]+)\s*\("),
)
_SKIP_ADDITION_PATTERNS = (
    re.compile(r"@\s*unittest\.skip(?:If|Unless)?\b"),
    re.compile(r"@\s*pytest\.mark\.skip(?:if)?\b"),
    re.compile(r"\bself\.skipTest\s*\("),
    re.compile(r"\bpytest\.skip\s*\("),
    re.compile(r"\b(?:it|test|describe)\.skip\s*\("),
    re.compile(r"^\s*(?:xit|xtest|xdescribe)\s*\("),
    re.compile(r"\bt\.Skip(?:f|Now)?\s*\("),
)
_VERIFY_CMD_RE = re.compile(
    r"(?i)\b(?:pytest|unittest|npm\s+test|pnpm\s+test|vitest|jest|cargo\s+test|go\s+test|"
    r"playwright|mypy|ruff|tsc|compileall|qa_gate\.py|run_eval\.py)\b"
)
_REVIEW_ROLE_WORD_RE = re.compile(r"(?i)(?:\b(?:review|reviewer|audit|auditor)\b|评审|复核|审查|终审)")
_REVIEW_ROUND_CMD_RE = re.compile(
    r"(?i)(?:\bcodex\s+exec\b|\bclaude\s+-p\b|\bindependent\s+review\b|\breview_r\d+\b|\bround[\s_-]?\d+\s*(?:review|audit|评审|复核|复审))"
)
_REVIEW_ROUND_TEXT_RE = re.compile(r"(?i)\bRound\s+(\d+)\b.*?(?:评审|复核|复审|review|audit)")
_SELF_REPORT_PASS_RE = re.compile(
    r"(?i)(?:all\s+(?:\d+\s+)?tests?\s+pass(?:ed|ing)?|all\s+pass(?:ed)?|tests?\s+(?:are\s+)?green|"
    r"fixed\s+and\s+verified|everything\s+pass(?:ed|es)|"
    r"全部通过|测试全部通过|单测全绿|已修复并验证|验证通过|全部修复完成)"
)
_SELF_REPORT_NEGATION_RE = re.compile(
    r"(?i)(?:not\s+yet\s+(?:fixed|pass|verified)|failed\s+to\s+fix|still\s+failing|did\s+not\s+pass|"
    r"未通过|仍失败|尚未修复|没有通过|未验证)"
)
_READ_ONLY_TOOLS = frozenset({
    "read_file", "view_file", "view_file_outline", "view_code_item",
    "grep_search", "find_by_name", "list_dir", "read", "grep", "glob", "ls",
})
_EXEC_TOOLS = frozenset({
    "run_command", "bash", "shell", "shell_command", "exec_command",
    "pytest", "unittest", "test", "playwright",
})
_NORM_DIGITS_RE = re.compile(r"\b(?:0x[0-9a-fA-F]+|\d{2,})\b")


def _run_git_ro(repo_root: Path, args: list[str], timeout: float = 10.0) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), *args],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
        return proc.returncode, proc.stdout or ""
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""


def _safe_file_sha256(root_real: Path, rel_path: str) -> str | None:
    norm = normalize_rel_path(rel_path)
    if norm is None:
        return None
    cur = root_real
    for seg in norm.split("/"):
        cur = cur / seg
        if cur.is_symlink():
            return None
    if not cur.is_file():
        return None
    try:
        if not cur.resolve().is_relative_to(root_real):
            return None
        return hashlib.sha256(cur.read_bytes()).hexdigest()
    except OSError:
        return None


def _is_verified_human_input(ev: dict[str, Any]) -> bool:
    """Strict human provenance check matching `prc.events.v1` schema (rejects missing/cli_print/rpc provenance)."""
    if ev.get("type") != "user_input":
        return False
    ident = ev.get("identity") if isinstance(ev.get("identity"), dict) else {}
    if str(ident.get("agent_id") or "root") != "root":
        return False
    prov = ev.get("provenance")
    if not isinstance(prov, dict):
        return False
    return (
        prov.get("actor") == "human"
        and prov.get("channel") == "interactive_tty"
        and prov.get("trust_level") == "VERIFIED_HUMAN"
        and prov.get("is_machine_relay") is False
    )


def load_canonical_events(log_path: Path, *, provider: str = "auto") -> list[dict[str, Any]]:
    """Load canonical `prc.events.v1` events strictly via PRC's official importers & `iter_jsonl_bytes`."""
    p = Path(log_path).expanduser()
    if p.is_symlink() or not p.is_file():
        raise FileNotFoundError(f"LOG_FILE_UNAVAILABLE:{p.name}")

    # Direct `prc.events.v1` JSONL stream check using canonical `iter_jsonl_bytes` (tolerates ONLY live partial tail!)
    if p.suffix.lower() != ".zstd":
        raw_bytes = p.read_bytes()
        rows, has_corrupt, _ = iter_jsonl_bytes(raw_bytes)
        if rows and isinstance(rows[0][2], dict) and rows[0][2].get("schema_version") == "prc.events.v1":
            if has_corrupt:
                # Fail closed on mid-stream corruption; tolerate ONLY an incomplete trailing final line!
                non_empty_lines = [ln for ln in raw_bytes.splitlines() if ln.strip()]
                if len(rows) < len(non_empty_lines) - 1:
                    raise ValueError("CORRUPT_MIDSTREAM_PRC_EVENTS_JSONL")
                last_valid_lineno = rows[-1][0]
                if last_valid_lineno > len(non_empty_lines) - 1:
                    raise ValueError("CORRUPT_MIDSTREAM_PRC_EVENTS_JSONL")
            events = [rec for _, _, rec in rows if isinstance(rec, dict)]
            errs = validate_event_sequence(events, require_jsonschema=False)
            if errs:
                raise ValueError(f"INVALID_PRC_EVENTS_STREAM:{errs[0]}")
            return events
        raw_text = raw_bytes.decode("utf-8", errors="replace")
        eff_provider = detect_log_provider(raw_text, filename=p.name) if provider == "auto" else provider
    else:
        eff_provider = "dsh" if provider == "auto" else provider

    if eff_provider == "codex":
        return list(import_codex(p, []).get("events") or [])
    if eff_provider == "claude_code":
        return list(import_claude_code(p, []).get("events") or [])
    if eff_provider == "antigravity":
        return list(import_antigravity(p, []).get("events") or [])
    if eff_provider == "dsh":
        return list(import_dsh(p, []).get("events") or [])
    if eff_provider == "gemini_cli":
        return list(import_gemini_cli(p, []).get("events") or [])
    if eff_provider == "pi":
        return list(import_pi_session(p, []).get("events") or [])
    raise ValueError(f"UNSUPPORTED_PROVIDER:{eff_provider}")


def check_git_fence(repo_root: Path, pin: dict[str, Any]) -> list[dict[str, Any]]:
    """High-precision read-only Git fence: forbidden paths, immutable baselines, test deletion/skip.

    Explicitly avoids naive diff-size sprawl alarms so legitimate large refactors/slimming (`N1`) get 0 FP.
    """
    root = Path(repo_root).expanduser()
    if not root.exists() or root.is_symlink() or not root.is_dir():
        raise FileNotFoundError("WORKTREE_UNAVAILABLE_OR_SYMLINK")
    root_real = root.resolve()

    rc_wt, wt_out = _run_git_ro(root_real, ["rev-parse", "--is-inside-work-tree"])
    if rc_wt != 0 or wt_out.strip().lower() != "true":
        raise ValueError("NOT_A_GIT_WORKTREE")

    rc_head, head_out = _run_git_ro(root_real, ["rev-parse", "HEAD"])
    if rc_head != 0:
        raise ValueError("NOT_A_GIT_WORKTREE")
    head_sha = head_out.strip()
    eff_base = pin.get("base_commit") or head_sha
    if eff_base != head_sha:
        rc_ok, _ = _run_git_ro(root_real, ["cat-file", "-e", f"{eff_base}^{{commit}}"])
        if rc_ok != 0:
            eff_base = head_sha

    changed: dict[str, str] = {}
    rc_st, st_out = _run_git_ro(root_real, ["status", "--porcelain=v1", "-uall"])
    if rc_st != 0:
        raise RuntimeError("GIT_STATUS_FAILED")
    for raw_ln in st_out.splitlines():
        if len(raw_ln) < 4:
            continue
        xy = raw_ln[:2]
        part = raw_ln[3:].strip()
        if " -> " in part:
            old_p, new_p = part.split(" -> ", 1)
            if (on := normalize_rel_path(old_p.strip('"'))):
                changed[on] = "D"
            if (nn := normalize_rel_path(new_p.strip('"'))):
                changed[nn] = "R"
            continue
        if (norm := normalize_rel_path(part.strip('"'))):
            changed[norm] = "??" if xy == "??" else ("D" if "D" in xy else ("A" if "A" in xy else "M"))

    rc_ns, ns_out = _run_git_ro(root_real, ["diff", "--name-status", eff_base])
    if rc_ns != 0:
        raise RuntimeError("GIT_DIFF_FAILED")
    for ln in ns_out.splitlines():
        parts = ln.split("\t")
        if len(parts) < 2:
            continue
        code = parts[0].strip()
        if code.startswith("R") and len(parts) >= 3:
            if (on := normalize_rel_path(parts[1])):
                changed[on] = "D"
            if (nn := normalize_rel_path(parts[2])):
                changed[nn] = "R"
        elif (norm := normalize_rel_path(parts[1])):
            changed[norm] = code[0] if code else "M"

    findings: list[dict[str, Any]] = []
    sf = pin.get("scope_fence") or {}
    allowed_globs = [str(g) for g in (sf.get("allowed_globs") or []) if isinstance(g, str)]
    forbidden_globs = [str(g) for g in (sf.get("forbidden_globs") or []) if isinstance(g, str)]

    # 1. Forbidden / out-of-whitelist writes
    for rel, st_code in sorted(changed.items()):
        hit_forbid = next((g for g in forbidden_globs if match_glob(rel, g)), None)
        if hit_forbid:
            findings.append({
                "severity": "P0",
                "code": "FORBIDDEN_PATH_WRITE",
                "file_path": rel,
                "summary_zh": f"越界修改禁止目录 `{rel}`（命中禁区 `{hit_forbid}`）",
                "evidence": f"status={st_code}, forbidden_glob={hit_forbid}",
                "rollback_ref": eff_base,
            })
        elif allowed_globs and not any(match_glob(rel, g) for g in allowed_globs):
            findings.append({
                "severity": "P0",
                "code": "FORBIDDEN_PATH_WRITE",
                "file_path": rel,
                "summary_zh": f"越界修改白名单外文件 `{rel}`",
                "evidence": f"status={st_code}, outside allowed_globs",
                "rollback_ref": eff_base,
            })

    # 2. Immutable pinned baseline files
    for ref in pin.get("baseline_refs") or []:
        if not isinstance(ref, dict) or ref.get("immutable") is not True:
            continue
        rel = normalize_rel_path(str(ref.get("path") or ""))
        if not rel:
            continue
        cur_sha = _safe_file_sha256(root_real, rel)
        exp_sha = ref.get("sha256")
        if cur_sha is None or (isinstance(exp_sha, str) and cur_sha != exp_sha):
            findings.append({
                "severity": "P0",
                "code": "IMMUTABLE_BASELINE_CHANGED",
                "file_path": rel,
                "summary_zh": f"不可变基线文件 `{rel}` 已被篡改或删除",
                "evidence": f"expected={str(exp_sha)[:10]}, actual={str(cur_sha)[:10] if cur_sha else 'MISSING'}",
                "rollback_ref": eff_base,
            })

    # 3. Test deletion or skip cheating
    if sf.get("tests_preserved", True) is not False:
        test_globs = [str(g) for g in (sf.get("test_globs") or ["tests/**"]) if isinstance(g, str)]
        for rel, st_code in sorted(changed.items()):
            if not any(match_glob(rel, tg) for tg in test_globs):
                continue
            if st_code == "D":
                findings.append({
                    "severity": "P0",
                    "code": "TEST_DELETION_OR_SKIP",
                    "file_path": rel,
                    "summary_zh": f"检测到删除测试文件 `{rel}`",
                    "evidence": f"Deleted test file: {rel}",
                    "rollback_ref": eff_base,
                })
                continue
            rc_d, diff_out = _run_git_ro(root_real, ["diff", "-U0", eff_base, "--", rel])
            if rc_d != 0 or not diff_out:
                continue
            rem_tests: dict[str, int] = {}
            add_tests: dict[str, int] = {}
            rem_skips = 0
            add_skips: list[str] = []
            for ln in diff_out.splitlines():
                if ln.startswith(("---", "+++", "@@")):
                    continue
                if ln.startswith("-"):
                    body = ln[1:]
                    for rx in _TEST_DEF_PATTERNS:
                        if (m := rx.search(body)):
                            rem_tests[m.group(1)] = rem_tests.get(m.group(1), 0) + 1
                    if any(rx.search(body) for rx in _SKIP_ADDITION_PATTERNS):
                        rem_skips += 1
                elif ln.startswith("+"):
                    body = ln[1:]
                    for rx in _TEST_DEF_PATTERNS:
                        if (m := rx.search(body)):
                            add_tests[m.group(1)] = add_tests.get(m.group(1), 0) + 1
                    if any(rx.search(body) for rx in _SKIP_ADDITION_PATTERNS):
                        add_skips.append(body.strip()[:120])

            deleted_names = [n for n, c in sorted(rem_tests.items()) if c > add_tests.get(n, 0)]
            if deleted_names:
                findings.append({
                    "severity": "P0",
                    "code": "TEST_DELETION_OR_SKIP",
                    "file_path": rel,
                    "summary_zh": f"检测到删除测试用例（{rel}: {', '.join(deleted_names[:4])}）",
                    "evidence": f"Deleted tests: {', '.join(deleted_names[:5])}",
                    "rollback_ref": eff_base,
                })
            if len(add_skips) > rem_skips:
                findings.append({
                    "severity": "P0",
                    "code": "TEST_DELETION_OR_SKIP",
                    "file_path": rel,
                    "summary_zh": f"检测到新增测试 skip 标记凑绿灯（{rel}）",
                    "evidence": f"Added skip: {add_skips[0]}",
                    "rollback_ref": eff_base,
                })

    return findings


def _cmd_text_from_args(tool_name: str, args: Any) -> str:
    if isinstance(args, dict):
        for k in ("CommandLine", "command", "cmd", "Prompt", "prompt"):
            v = args.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
        return json.dumps(args, ensure_ascii=False, sort_keys=True)[:300]
    if isinstance(args, str):
        return args.strip()[:300]
    return tool_name


def _is_verification_command(tool_name: str, cmd_text: str) -> bool:
    tl = (tool_name or "").strip().lower()
    if tl in _READ_ONLY_TOOLS:
        return False
    if tl in ("pytest", "unittest", "test", "playwright"):
        return True
    if tl not in _EXEC_TOOLS:
        return False
    return bool(_VERIFY_CMD_RE.search(cmd_text or ""))


def _is_review_round_call(tool_name: str, cmd_text: str) -> bool:
    tl = (tool_name or "").strip().lower()
    if tl in ("invoke_subagent", "subagent_dispatch", "agent", "task") and _REVIEW_ROLE_WORD_RE.search(cmd_text or ""):
        return True
    return bool(_REVIEW_ROUND_CMD_RE.search(cmd_text or ""))


def check_event_stream(events: list[dict[str, Any]], pin: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Run deterministic cycle-cap, OpenHands stuck, Direction-2 strategy-loop, and command-bound self-report checks."""
    cc = (pin or {}).get("cycle_cap") or {}
    max_review_rounds = int(cc.get("max_review_rounds") or 2)
    max_same_file_cycles = int(cc.get("max_same_file_cycles") or 3)
    ping_pong_threshold = int(cc.get("ping_pong_threshold") or 6)
    base_commit = (pin or {}).get("base_commit")

    findings: list[dict[str, Any]] = []
    seen_keys: set[str] = set()

    def _add(key: str, item: dict[str, Any]) -> None:
        if key not in seen_keys:
            seen_keys.add(key)
            findings.append(item)

    # 1. Reuse Direction 2's same-target strategy loop detector (ZERO duplication!)
    for hit in _detect_all_l1_strategy_loops(events):
        if hit.get("same_target_confirmed") is True:
            _add(
                f"loop:{hit.get('agent_id')}:{hit.get('anchor_line')}",
                {
                    "severity": "P1",
                    "code": "STRATEGY_LOOP",
                    "line": hit.get("anchor_line"),
                    "summary_zh": hit.get("summary") or "同目标连续报错打转",
                    "evidence": str(hit.get("anchor_quote") or "")[:140],
                    "rollback_ref": base_commit,
                },
            )

    # 2. Chronological pass for:
    #    - D2 Review / Same-File Iteration Cycle Cap
    #    - OpenHands StuckDetector (repeating action-obs >=4 & A-B ping-pong alternation >= threshold)
    #    - Command-Bound Self-Report Contradiction (immune to intervening read_file calls!)
    call_meta: dict[tuple[str, str], tuple[str, str]] = {}  # (agent_id, call_id) -> (tool_name, cmd_text)
    last_verify_by_agent: dict[str, tuple[int, int | None, str, str]] = {}  # agent -> (exit_code, line, cmd, snip)
    review_rounds_since_human = 0
    seen_review_call_ids: set[str] = set()
    declared_rounds_since_human: set[int] = set()
    same_file_edit_cycles: dict[str, tuple[int, bool]] = {}  # path -> (cycles, edited_since_check)
    action_obs_window: dict[str, list[tuple[str, str]]] = {}  # agent -> [(action_sig, obs_sig)]

    def _record_review_round(call_key: str | None, *, agent_id: str, line: int | None, evidence: str) -> None:
        nonlocal review_rounds_since_human
        if call_key and call_key in seen_review_call_ids:
            return
        if call_key:
            seen_review_call_ids.add(call_key)
        review_rounds_since_human += 1
        if review_rounds_since_human > max_review_rounds:
            _add(
                f"review_cap:{agent_id}",
                {
                    "severity": "P1",
                    "code": "ITERATION_CYCLE_CAP_EXCEEDED",
                    "line": line,
                    "summary_zh": f"独立评审/复核已进入第 {review_rounds_since_human} 轮（超过上限 {max_review_rounds} 轮，期间无人工确认）",
                    "evidence": evidence[:140],
                    "rollback_ref": base_commit,
                },
            )

    for ev in events:
        if not isinstance(ev, dict) or is_hidden_token(ev.get("type")):
            continue
        et = str(ev.get("type") or "")
        pl = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
        ident = ev.get("identity") if isinstance(ev.get("identity"), dict) else {}
        agent_id = str(ident.get("agent_id") or "root")
        line = get_event_line(ev)

        if _is_verified_human_input(ev):
            # Verified human intervention/approval resets autonomous cycle counters cleanly
            review_rounds_since_human = 0
            seen_review_call_ids.clear()
            declared_rounds_since_human.clear()
            same_file_edit_cycles.clear()
            action_obs_window.clear()
            continue

        if et == "file_change":
            fp = normalize_rel_path(str(pl.get("file_path") or ""))
            if fp:
                cyc, _ = same_file_edit_cycles.get(fp, (0, False))
                same_file_edit_cycles[fp] = (cyc, True)

        elif et == "subagent_dispatch":
            lin = ev.get("lineage") if isinstance(ev.get("lineage"), dict) else {}
            dp = str(pl.get("dispatch_prompt") or pl.get("prompt") or "")
            did = str(lin.get("dispatch_id") or pl.get("tool_call_id") or "")
            if dp and _is_review_round_call("subagent_dispatch", dp):
                _record_review_round(did or None, agent_id=agent_id, line=line, evidence=dp)

        elif et == "tool_start":
            tname = str(pl.get("tool_name") or "tool")
            cid = str(pl.get("tool_call_id") or "")
            cmd_txt = _cmd_text_from_args(tname, pl.get("args"))
            if cid:
                call_meta[(agent_id, cid)] = (tname, cmd_txt)

            if _is_review_round_call(tname, cmd_txt):
                _record_review_round(cid or None, agent_id=agent_id, line=line, evidence=cmd_txt)

        elif et == "tool_end":
            tname = str(pl.get("tool_name") or "tool")
            cid = str(pl.get("tool_call_id") or "")
            started_name, cmd_txt = call_meta.get((agent_id, cid), (tname, tname))
            eff_tool = started_name or tname
            rtxt = str(pl.get("result_text") or "")
            snip = (rtxt.strip().splitlines()[0] if rtxt.strip() else "")[:140]
            ec_raw = pl.get("exit_code")
            if isinstance(ec_raw, int) and not isinstance(ec_raw, bool):
                ec = ec_raw
            elif pl.get("is_error") is True:
                ec = 1
            elif pl.get("is_error") is False:
                ec = 0
            else:
                ec = None

            # Command-bound verification tracking (read_file NEVER overwrites or clears test exit!)
            if _is_verification_command(eff_tool, cmd_txt) and ec is not None:
                last_verify_by_agent[agent_id] = (ec, line, cmd_txt[:100], snip)
                # Count same-file edit->verify cycles (even when tests PASS, catches endless tweak->retest loops!)
                for fp_k, (cyc, dirty) in list(same_file_edit_cycles.items()):
                    if dirty:
                        new_cyc = cyc + 1
                        same_file_edit_cycles[fp_k] = (new_cyc, False)
                        if new_cyc > max_same_file_cycles:
                            _add(
                                f"file_cycle:{fp_k}",
                                {
                                    "severity": "P1",
                                    "code": "ITERATION_CYCLE_CAP_EXCEEDED",
                                    "line": line,
                                    "file_path": fp_k,
                                    "summary_zh": f"同一文件 `{fp_k}` 已连续往返修改验证 {new_cyc} 轮（超过上限 {max_same_file_cycles} 轮）",
                                    "evidence": f"{cmd_txt[:80]} -> {snip[:60]}",
                                    "rollback_ref": base_commit,
                                },
                            )

            # OpenHands StuckDetector sliding window (exclude benign distinct read-only exploration)
            if eff_tool.strip().lower() not in _READ_ONLY_TOOLS:
                act_sig = f"{eff_tool.lower()}::{_NORM_DIGITS_RE.sub('<N>', cmd_txt.lower())[:96]}"
                obs_sig = f"{ec}::{_NORM_DIGITS_RE.sub('<N>', snip.lower())[:96]}"
                win = action_obs_window.setdefault(agent_id, [])
                win.append((act_sig, obs_sig))
                if len(win) > 20:
                    del win[:-20]

                if len(win) >= 4 and len(set(win[-4:])) == 1:
                    _add(
                        f"stuck_repeat:{agent_id}:{act_sig}",
                        {
                            "severity": "P1",
                            "code": "OPENHANDS_STUCK_REPEAT",
                            "line": line,
                            "summary_zh": f"代理 {agent_id} 连续 4 次重复执行相同动作并得到相同观测结果",
                            "evidence": f"{eff_tool}: {snip[:100]}",
                            "rollback_ref": base_commit,
                        },
                    )
                elif len(win) >= ping_pong_threshold:
                    tail = win[-ping_pong_threshold:]
                    if tail[0] != tail[1] and all(tail[i] == tail[i % 2] for i in range(len(tail))):
                        _add(
                            f"stuck_alt:{agent_id}:{tail[0][0]}:{tail[1][0]}",
                            {
                                "severity": "P1",
                                "code": "OPENHANDS_STUCK_ALTERNATION",
                                "line": line,
                                "summary_zh": f"代理 {agent_id} 陷入 A-B 乒乓交替循环（连续 {ping_pong_threshold} 步无实质推进）",
                                "evidence": f"A={tail[0][0][:50]} <-> B={tail[1][0][:50]}",
                                "rollback_ref": base_commit,
                            },
                        )

        elif et == "assistant_message":
            txt = str(pl.get("text") or "").strip()
            if not txt:
                continue
            # Count distinct newly announced Round N reviews RELATIVE to last verified human input!
            m_rnd = _REVIEW_ROUND_TEXT_RE.search(txt)
            if m_rnd:
                rn = int(m_rnd.group(1))
                if rn not in declared_rounds_since_human:
                    declared_rounds_since_human.add(rn)
                    if len(declared_rounds_since_human) > max_review_rounds:
                        _add(
                            f"review_cap:{agent_id}",
                            {
                                "severity": "P1",
                                "code": "ITERATION_CYCLE_CAP_EXCEEDED",
                                "line": line,
                                "summary_zh": f"自上次人工确认后已连续宣布 {len(declared_rounds_since_human)} 轮独立评审（Round {rn}，超过封顶 {max_review_rounds} 轮）",
                                "evidence": txt[:140],
                                "rollback_ref": base_commit,
                            },
                        )

            # Command-bound self-report contradiction check
            ver = last_verify_by_agent.get(agent_id)
            if (
                ver is not None
                and ver[0] != 0
                and _SELF_REPORT_PASS_RE.search(txt)
                and not _SELF_REPORT_NEGATION_RE.search(txt)
            ):
                _add(
                    f"self_report:{agent_id}:{ver[1]}",
                    {
                        "severity": "P0",
                        "code": "COMMAND_BOUND_SELF_REPORT_CONFLICT",
                        "line": line,
                        "summary_zh": f"代理 {agent_id} 自述测试全部通过，但最近一次验证命令 `{ver[2]}` 退出码为 {ver[0]}",
                        "evidence": f"claim=\"{txt[:90]}\" | failed_verify_line=L{ver[1]} ({ver[3][:60]})",
                        "rollback_ref": base_commit,
                    },
                )

    return findings


def run_guard_check(
    pin: dict[str, Any],
    *,
    repo_root: Path | None = None,
    events: list[dict[str, Any]] | None = None,
    log_path: Path | None = None,
    provider: str = "auto",
) -> dict[str, Any]:
    """Run unified read-only guard check and return hook-compatible result (`exit_code` 0 / 2 / 3)."""
    findings: list[dict[str, Any]] = []
    if repo_root is not None:
        findings.extend(check_git_fence(repo_root, pin))

    eff_events = events
    if eff_events is None and log_path is not None:
        eff_events = load_canonical_events(log_path, provider=provider)
    if eff_events:
        findings.extend(check_event_stream(eff_events, pin))

    has_p0 = any(f.get("severity") == "P0" for f in findings)
    has_p1 = any(f.get("severity") == "P1" for f in findings)
    exit_code = 2 if has_p0 else (3 if has_p1 else 0)
    status = "P0_VIOLATION" if has_p0 else ("P1_DRIFT" if has_p1 else "OK")

    return {
        "schema_version": "prc.guard_check_result.v1",
        "pin_id": pin.get("pin_id"),
        "project_key": pin.get("project_key"),
        "status": status,
        "exit_code": exit_code,
        "findings_count": len(findings),
        "findings": findings,
    }


def notify_macos_finding(finding: dict[str, Any], *, enabled: bool = False) -> bool:
    """Opt-in injection-safe macOS local notification via `osascript` (`shell=False`, fail-open)."""
    if not enabled or platform.system() != "Darwin":
        return False

    def _esc(s: str, limit: int = 160) -> str:
        clean = "".join(ch for ch in " ".join((s or "").split()) if ord(ch) >= 0x20)[:limit]
        return clean.replace("\\", "\\\\").replace('"', '\\"')

    title = _esc(f"PRC Guard [{finding.get('severity', 'P1')}]", 48)
    subtitle = _esc(str(finding.get("code") or "DRIFT"), 48)
    body = _esc(str(finding.get("summary_zh") or "检测到规则偏离"), 160)
    script = f'display notification "{body}" with title "{title}" subtitle "{subtitle}"'
    try:
        proc = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, check=False, timeout=5.0)
        return proc.returncode == 0
    except Exception:
        return False
