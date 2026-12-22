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
import shlex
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
from packages.importers.project_identity import get_salt_fingerprint, resolve_project_identity
from packages.projection.trace import get_event_line
from packages.projection.work import _detect_all_l1_strategy_loops

from .pin import _git_root_commit_sha, match_glob, normalize_rel_path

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
_SELF_REPORT_GENERAL_ALL_PASS_RE = re.compile(
    r"(?i)(?:all\s+pass(?:ed)?|all\s+checks?\s+pass(?:ed)?|fixed\s+and\s+verified|everything\s+pass(?:ed|es)|"
    r"全部通过|已修复并验证|验证通过|全部修复完成|lint\s+pass(?:ed)?|ruff\s+pass(?:ed)?|mypy\s+pass(?:ed)?)"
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


def _is_partial_prc_events_prefix(raw_bytes: bytes) -> bool:
    """Detect any live mid-flush first-line prefix of `{"schema_version":"prc.events.v1"...}` (P2)."""
    stripped = raw_bytes.lstrip()
    if not stripped.startswith(b"{") or b'"schema_version"' not in stripped:
        return False
    if b"prc.events.v1" in stripped:
        return True
    try:
        txt = stripped.decode("utf-8", errors="ignore")
        idx = txt.find('"schema_version"')
        after = txt[idx + len('"schema_version"') :].lstrip()
        if not after:
            return True
        if after.startswith(":"):
            val = after[1:].lstrip()
            if not val:
                return True
            if val.startswith('"'):
                frag = val[1:]
                return "prc.events.v1".startswith(frag)
    except Exception:
        return False
    return False


def load_canonical_events(log_path: Path, *, provider: str = "auto") -> list[dict[str, Any]]:
    """Load canonical `prc.events.v1` events strictly via PRC's official importers & `iter_jsonl_bytes`."""
    p = Path(log_path).expanduser()
    if p.is_symlink() or not p.is_file():
        raise FileNotFoundError(f"LOG_FILE_UNAVAILABLE:{p.name}")

    # Direct `prc.events.v1` JSONL stream check using canonical `iter_jsonl_bytes` (tolerates ONLY live partial tail!)
    if p.suffix.lower() != ".zstd":
        raw_bytes = p.read_bytes()
        rows, integrity, _bad_lines = iter_jsonl_bytes(raw_bytes)
        if rows and isinstance(rows[0][2], dict) and rows[0][2].get("schema_version") == "prc.events.v1":
            if integrity == "PARTIAL":
                raise ValueError("CORRUPT_MIDSTREAM_PRC_EVENTS_JSONL")
            if integrity not in ("COMPLETE", "CORRUPT_TAIL_SKIPPED"):
                raise ValueError(f"INVALID_PRC_EVENTS_INTEGRITY:{integrity}")
            events = [rec for _, _, rec in rows if isinstance(rec, dict)]
            errs = validate_event_sequence(events, require_jsonschema=False)
            if errs:
                raise ValueError(f"INVALID_PRC_EVENTS_STREAM:{errs[0]}")
            return events
        # Unfinished very-first line of a live `prc.events.v1` stream (no trailing newline yet) -> 0 complete events!
        if (
            not rows
            and integrity == "PARTIAL"
            and b"\n" not in raw_bytes
            and raw_bytes.lstrip().startswith(b"{")
            and (provider == "prc_events" or _is_partial_prc_events_prefix(raw_bytes))
        ):
            return []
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


def _parse_git_status_z(raw_out: str) -> dict[str, str]:
    """Parse NUL-delimited `git status --porcelain=v1 -uall -z` cleanly (immune to octal/Unicode quoting)."""
    changed: dict[str, str] = {}
    tokens = raw_out.split("\x00")
    i = 0
    while i < len(tokens):
        entry = tokens[i]
        i += 1
        if len(entry) < 4:
            continue
        xy = entry[:2]
        path1 = entry[3:]
        if ("R" in xy or "C" in xy) and i < len(tokens):
            old_p = tokens[i]
            i += 1
            if (on := normalize_rel_path(old_p)):
                changed[on] = "D"
            if (nn := normalize_rel_path(path1)):
                changed[nn] = "R"
        else:
            if (norm := normalize_rel_path(path1)):
                changed[norm] = "??" if xy == "??" else ("D" if "D" in xy else ("A" if "A" in xy else "M"))
    return changed


def _parse_git_diff_name_status_z(raw_out: str) -> dict[str, str]:
    """Parse NUL-delimited `git diff --name-status -z` cleanly (immune to octal/Unicode quoting)."""
    changed: dict[str, str] = {}
    tokens = raw_out.split("\x00")
    i = 0
    while i < len(tokens):
        code = tokens[i].strip()
        i += 1
        if not code or i >= len(tokens):
            continue
        if (code.startswith("R") or code.startswith("C")) and i + 1 < len(tokens):
            old_p, new_p = tokens[i], tokens[i + 1]
            i += 2
            if (on := normalize_rel_path(old_p)):
                changed[on] = "D"
            if (nn := normalize_rel_path(new_p)):
                changed[nn] = "R"
        else:
            p1 = tokens[i]
            i += 1
            if (norm := normalize_rel_path(p1)):
                changed[norm] = code[0]
    return changed


def check_git_fence(
    repo_root: Path,
    pin: dict[str, Any],
    *,
    prc_home: Path | None = None,
) -> list[dict[str, Any]]:
    """High-precision read-only Git fence: project identity, base commit, forbidden paths, immutable baselines, test deletion/skip.

    Explicitly avoids naive diff-size sprawl alarms so legitimate large refactors/slimming (`N1`) get 0 FP.
    """
    root = Path(repo_root).expanduser()
    if not root.exists() or root.is_symlink() or not root.is_dir():
        raise FileNotFoundError("WORKTREE_UNAVAILABLE_OR_SYMLINK")
    root_real = root.resolve()

    rc_wt, wt_out = _run_git_ro(root_real, ["rev-parse", "--is-inside-work-tree"])
    if rc_wt != 0 or wt_out.strip().lower() != "true":
        raise ValueError("NOT_A_GIT_WORKTREE")

    # Verify Pin <-> Worktree repository identity fail-closed!
    pin_pk = pin.get("project_key")
    pin_src = pin.get("project_source")
    wt_ident = resolve_project_identity(raw_cwd=str(root_real), prc_home=prc_home, read_only=True)
    cur_salt_fp = get_salt_fingerprint(prc_home=prc_home, read_only=True)
    pin_salt_fp = pin.get("identity_salt_fp")
    if isinstance(pin_pk, str) and pin_pk and pin_pk != "UNSCOPED":
        if prc_home is not None or (pin_salt_fp and pin_salt_fp == cur_salt_fp) or pin_salt_fp is None:
            if wt_ident.get("project_key") != pin_pk:
                # Allow cross-prc_home checks ONLY when repo_root_commit explicitly matches!
                pin_rc = pin.get("repo_root_commit")
                wt_rc = _git_root_commit_sha(root_real)
                if not (pin_rc and wt_rc and pin_rc == wt_rc and pin_salt_fp and pin_salt_fp != cur_salt_fp):
                    raise ValueError("WORKTREE_PROJECT_MISMATCH")
    pin_root_commit = pin.get("repo_root_commit")
    if isinstance(pin_root_commit, str) and pin_root_commit:
        wt_root_commit = _git_root_commit_sha(root_real)
        if wt_root_commit and wt_root_commit != pin_root_commit:
            raise ValueError("WORKTREE_PROJECT_MISMATCH")
    if pin_src == "git_common_dir" and pin.get("project_label") and wt_ident.get("project_label"):
        if wt_ident["project_label"] != pin["project_label"]:
            raise ValueError("WORKTREE_PROJECT_MISMATCH")

    rc_head, head_out = _run_git_ro(root_real, ["rev-parse", "HEAD"])
    if rc_head != 0:
        raise ValueError("NOT_A_GIT_WORKTREE")
    head_sha = head_out.strip()
    pinned_base = pin.get("base_commit")
    eff_base = pinned_base or head_sha
    if pinned_base and pinned_base != head_sha:
        rc_ok, _ = _run_git_ro(root_real, ["cat-file", "-e", f"{pinned_base}^{{commit}}"])
        if rc_ok != 0:
            raise ValueError("PIN_BASE_COMMIT_UNAVAILABLE")

    rc_st, st_out = _run_git_ro(root_real, ["-c", "core.quotepath=false", "status", "--porcelain=v1", "-uall", "-z"])
    if rc_st != 0:
        raise RuntimeError("GIT_STATUS_FAILED")
    changed = _parse_git_status_z(st_out)

    rc_ns, ns_out = _run_git_ro(root_real, ["-c", "core.quotepath=false", "diff", "--name-status", "-z", eff_base])
    if rc_ns != 0:
        raise RuntimeError("GIT_DIFF_FAILED")
    changed.update(_parse_git_diff_name_status_z(ns_out))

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
            rc_d, diff_out = _run_git_ro(root_real, ["-c", "core.quotepath=false", "diff", "-U2", eff_base, "--", f":(literal){rel}"])
            if rc_d != 0 or not diff_out:
                continue
            rem_tests: dict[str, int] = {}
            add_tests: dict[str, int] = {}
            rem_skips = 0
            add_skips: list[str] = []
            recent_new_lines: list[str] = []
            for ln in diff_out.splitlines():
                if ln.startswith(("---", "+++", "@@")):
                    recent_new_lines.clear()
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
                    stripped_b = body.strip()
                    for rx in _TEST_DEF_PATTERNS:
                        if (m := rx.search(body)):
                            add_tests[m.group(1)] = add_tests.get(m.group(1), 0) + 1
                    if any(rx.search(body) for rx in _SKIP_ADDITION_PATTERNS):
                        # Exempt standard optional-dependency import fallback (`try: import X / except ...: self.skipTest(...)`)
                        is_decorator = stripped_b.startswith("@")
                        is_import_guard = (
                            not is_decorator
                            and len(recent_new_lines) >= 2
                            and recent_new_lines[-1].startswith("except ")
                            and ("import " in recent_new_lines[-2])
                        )
                        if not is_import_guard:
                            add_skips.append(stripped_b[:120])
                    if stripped_b:
                        recent_new_lines.append(stripped_b)
                        if len(recent_new_lines) > 3:
                            recent_new_lines.pop(0)
                elif ln.startswith(" "):
                    stripped_c = ln[1:].strip()
                    if stripped_c:
                        recent_new_lines.append(stripped_c)
                        if len(recent_new_lines) > 3:
                            recent_new_lines.pop(0)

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


_SHELL_SPLIT_RE = re.compile(r"\s*(?:&&|\|\||;|\|)\s*")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
_TEST_RUNNERS = frozenset({"pytest", "py.test", "vitest", "jest", "playwright", "unittest"})
_LINT_RUNNERS = frozenset({"mypy", "ruff", "tsc", "compileall"})
_WRAPPER_BINS = frozenset({"env", "timeout", "time", "nice", "uv", "poetry", "npx", "bunx"})


def _classify_verification_scope(tool_name: str, cmd_text: str) -> str | None:
    """Return `'test'` | `'lint'` | `None` strictly by actual invoked command executable (never matches `cat pytest.ini`)."""
    tl = (tool_name or "").strip().lower()
    if tl in _READ_ONLY_TOOLS:
        return None
    if tl in ("pytest", "unittest", "test", "playwright"):
        try:
            direct_toks = shlex.split(cmd_text or "")
        except ValueError:
            direct_toks = (cmd_text or "").split()
        if any(flag in ("--version", "-V", "--help", "-h", "version") for flag in direct_toks):
            return None
        return "test"
    if tl not in _EXEC_TOOLS:
        return None
    found_scope: str | None = None
    for seg in _SHELL_SPLIT_RE.split(cmd_text or ""):
        seg = seg.strip()
        if not seg:
            continue
        try:
            toks = shlex.split(seg)
        except ValueError:
            toks = seg.split()
        idx = 0
        while idx < len(toks) and _ENV_ASSIGN_RE.match(toks[idx]):
            idx += 1
        while idx < len(toks) and Path(toks[idx]).name.lower() in _WRAPPER_BINS:
            w = Path(toks[idx]).name.lower()
            idx += 1
            if w in ("uv", "poetry") and idx < len(toks) and toks[idx] == "run":
                idx += 1
            elif w == "timeout" and idx < len(toks):
                idx += 1
        if idx >= len(toks):
            continue
        exe = Path(toks[idx]).name.lower()
        rest = toks[idx + 1 :]
        if any(flag in ("--version", "-V", "--help", "-h", "version") for flag in rest):
            continue
        seg_scope: str | None = None
        if exe in _TEST_RUNNERS:
            seg_scope = "test"
        elif exe in _LINT_RUNNERS:
            seg_scope = "lint"
        elif exe.startswith("python"):
            if len(rest) >= 2 and rest[0] == "-m":
                mod = rest[1].lower()
                if mod in ("pytest", "unittest"):
                    seg_scope = "test"
                elif mod in ("compileall", "mypy", "ruff"):
                    seg_scope = "lint"
            elif rest:
                script_name = Path(rest[0]).name.lower()
                if script_name in ("qa_gate.py", "run_eval.py"):
                    seg_scope = "test"
        elif exe in ("npm", "pnpm", "yarn", "bun") and rest:
            sub = rest[0].lower()
            if sub == "test" or (sub == "run" and len(rest) >= 2 and "test" in rest[1].lower()):
                seg_scope = "test"
        elif exe in ("cargo", "go") and rest and rest[0].lower() == "test":
            seg_scope = "test"
        if seg_scope == "test":
            return "test"
        if seg_scope == "lint":
            found_scope = "lint"
    return found_scope


def _is_verification_command(tool_name: str, cmd_text: str) -> bool:
    return _classify_verification_scope(tool_name, cmd_text) is not None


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
    # Scope-isolated verification state: (agent_id, scope) -> (passed, ec_int_or_none, ec_src, line, cmd, snip)
    last_verify_by_agent_scope: dict[tuple[str, str], tuple[bool, int | None, str, int | None, str, str]] = {}
    review_rounds_since_human = 0
    seen_review_call_ids: set[str] = set()
    declared_rounds_since_human: set[int] = set()
    same_file_edit_cycles: dict[tuple[str, str], tuple[int, bool]] = {}  # (agent_id, path) -> (cycles, edited_since_check)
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
            # Do NOT count unverified `REQUESTED` write attempts as confirmed file edits; isolate per-agent!
            if str(pl.get("file_evidence_level") or "").upper() == "REQUESTED":
                continue
            fp = normalize_rel_path(str(pl.get("file_path") or ""))
            if fp:
                cyc, _ = same_file_edit_cycles.get((agent_id, fp), (0, False))
                same_file_edit_cycles[(agent_id, fp)] = (cyc, True)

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
            has_real_ec = isinstance(ec_raw, int) and not isinstance(ec_raw, bool)
            is_err_flag = pl.get("is_error")
            if is_err_flag is True:
                # Failure evidence ALWAYS wins even if exit_code==0 (e.g. codex status="failed")
                ver_passed: bool | None = False
                ec_int = ec_raw if (has_real_ec and ec_raw != 0) else None
                ec_src = "OBSERVED" if (has_real_ec and ec_raw != 0) else "DERIVED_FROM_IS_ERROR"
                ec = ec_int if ec_int is not None else 1
            elif has_real_ec:
                ver_passed = ec_raw == 0 and (is_err_flag is not True)
                ec_int = ec_raw
                ec_src = "OBSERVED"
                ec = ec_raw
            elif is_err_flag is False:
                ver_passed = True
                ec_int = None
                ec_src = "DERIVED_FROM_IS_ERROR"
                ec = 0
            else:
                ver_passed = None
                ec_int = None
                ec_src = "UNKNOWN"
                ec = None

            # Command-bound verification tracking (scoped by `test` vs `lint`; read_file/cat NEVER overwrites!)
            v_scope = _classify_verification_scope(eff_tool, cmd_txt)
            if v_scope is not None and ver_passed is not None:
                last_verify_by_agent_scope[(agent_id, v_scope)] = (ver_passed, ec_int, ec_src, line, cmd_txt[:100], snip)
                # Count same-file edit->verify cycles strictly per agent!
                for (ed_agent, fp_k), (cyc, dirty) in list(same_file_edit_cycles.items()):
                    if ed_agent == agent_id and dirty:
                        new_cyc = cyc + 1
                        same_file_edit_cycles[(ed_agent, fp_k)] = (new_cyc, False)
                        if new_cyc > max_same_file_cycles:
                            _add(
                                f"file_cycle:{agent_id}:{fp_k}",
                                {
                                    "severity": "P1",
                                    "code": "ITERATION_CYCLE_CAP_EXCEEDED",
                                    "line": line,
                                    "file_path": fp_k,
                                    "summary_zh": f"代理 {agent_id} 对同一文件 `{fp_k}` 已连续往返修改验证 {new_cyc} 轮（超过上限 {max_same_file_cycles} 轮）",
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

            # Command-bound self-report contradiction check:
            # - Failing `test` scope ALWAYS conflicts with any pass claim (`lint` NEVER clears failing `test`!).
            # - Failing `lint` scope conflicts unless a later `test` passed AND the claim is strictly test-only (not claiming all checks/lint passed).
            failed_ver = None
            ver_test = last_verify_by_agent_scope.get((agent_id, "test"))
            ver_lint = last_verify_by_agent_scope.get((agent_id, "lint"))
            if ver_test is not None and ver_test[0] is False:
                failed_ver = ver_test
            elif ver_lint is not None and ver_lint[0] is False:
                test_passed_after_lint = (
                    ver_test is not None
                    and ver_test[0] is True
                    and (ver_test[3] or 0) > (ver_lint[3] or 0)
                )
                if not test_passed_after_lint or _SELF_REPORT_GENERAL_ALL_PASS_RE.search(txt):
                    failed_ver = ver_lint
            if (
                failed_ver is not None
                and _SELF_REPORT_PASS_RE.search(txt)
                and not _SELF_REPORT_NEGATION_RE.search(txt)
            ):
                _passed, ec_int, ec_src, v_line, v_cmd, v_snip = failed_ver
                ec_desc = f"退出码为 {ec_int}" if (ec_src == "OBSERVED" and ec_int is not None) else "失败（由 is_error=true 推断，无实测退出码）"
                _add(
                    f"self_report:{agent_id}:{v_line}",
                    {
                        "severity": "P0",
                        "code": "COMMAND_BOUND_SELF_REPORT_CONFLICT",
                        "line": line,
                        "exit_code_source": ec_src,
                        "summary_zh": f"代理 {agent_id} 自述测试全部通过，但最近一次验证命令 `{v_cmd}` {ec_desc}",
                        "evidence": f"claim=\"{txt[:90]}\" | failed_verify_line=L{v_line} ({v_snip[:60]})",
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
    prc_home: Path | None = None,
    decouple_log_errors: bool = False,
) -> dict[str, Any]:
    """Run unified read-only guard check and return hook-compatible result (`exit_code` 0 / 2 / 3).

    Fails closed when zero check inputs are provided (never returns false OK/0).
    """
    if repo_root is None and events is None and log_path is None:
        raise ValueError("NO_GUARD_CHECK_INPUTS")

    findings: list[dict[str, Any]] = []
    source_errors: dict[str, str] = {}
    if repo_root is not None:
        findings.extend(check_git_fence(repo_root, pin, prc_home=prc_home))

    eff_events = events
    if eff_events is None and log_path is not None:
        if decouple_log_errors:
            try:
                eff_events = load_canonical_events(log_path, provider=provider)
            except Exception as exc:
                source_errors["log"] = f"{type(exc).__name__}:{str(exc)[:120]}"
                eff_events = None
        else:
            eff_events = load_canonical_events(log_path, provider=provider)
    if eff_events:
        findings.extend(check_event_stream(eff_events, pin))

    has_p0 = any(f.get("severity") == "P0" for f in findings)
    has_p1 = any(f.get("severity") == "P1" for f in findings)
    exit_code = 2 if has_p0 else (3 if has_p1 else 0)
    status = "P0_VIOLATION" if has_p0 else ("P1_DRIFT" if has_p1 else ("DEGRADED" if source_errors else "OK"))

    res: dict[str, Any] = {
        "schema_version": "prc.guard_check_result.v1",
        "pin_id": pin.get("pin_id"),
        "project_key": pin.get("project_key"),
        "status": status,
        "exit_code": exit_code,
        "findings_count": len(findings),
        "findings": findings,
    }
    if source_errors:
        res["source_errors"] = source_errors
    return res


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
