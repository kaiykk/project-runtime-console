"""PRC v2 Direction 1 (T08) — Read-Only Web Live Guard Monitor Engine (`packages/guard/monitor.py`).

Implements the frozen v3.1+6 contract (`docs/D1_WEB_GUARD_UI_CONTRACT.md`):
- Strictly read-only / fail-open: NEVER modifies repos, NEVER runs checkout/reset, NEVER kills/forks Agents.
- Zero passive background scan: `get_status()` reads ONLY cached pin metadata + in-memory watcher state.
- Explicit binding & identity re-verification: NO `auto_attach_log`; tracks immutable binding tuple
  (`binding_id`, `binding_gen`, `worktree_real_fingerprint`, `pin_sha256`, `log_inode`, `log_dev`, `log_head_sha256`).
- Decoupled Git & Log watch threads: slow 60 MiB native logs NEVER delay Git P0 publication.
- Format-specific caching: true byte-offset incremental reader for `prc.events.v1` JSONL streams;
  stat-gated cache + 15s watch cooldown (`STALE`) for native 6 formats.
- 4-dimensional status model + strict per-rule recovery (`HISTORICAL_CONFLICT_RETAINED` vs `RECOVERED_EVIDENCE`)
  + 4-class typed `evidence_refs[]` + literal-pathspec POSIX guidance + zero host-path leakage.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import stat
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from apps.console.discovery import detect_log_provider, discover_recent_sessions
from packages.importers.canonical import (
    ALLOWLISTED_VERBATIM_FIELDS,
    SanitizeStats,
    _find_privacy_leaks,
    iter_jsonl_bytes,
    sanitize_field_str,
    sanitize_value,
    sha256_file,
    validate_event_sequence,
)
from packages.importers.project_identity import (
    compute_worktree_fingerprint,
    resolve_project_identity,
    scoped_prc_home,
)
from packages.importers.registry import PrcRegistry, default_prc_home
from packages.projection.trace import get_event_field_text, get_event_line, resolve_verbatim_anchor
from packages.projection.work import project_work

from .checker import (
    _is_partial_prc_events_prefix,
    _parse_git_status_z,
    _run_git_ro,
    check_event_stream,
    check_git_fence,
    load_canonical_events,
    notify_macos_finding,
)
from .pin import (
    MissingBaselineError,
    create_task_pin,
    load_task_pin,
    normalize_rel_path,
    save_task_pin,
    utc_now_iso,
    validate_task_pin,
)

_GUARDRAIL_FOR_CODE: dict[str, str] = {
    "IMMUTABLE_BASELINE_CHANGED": "baseline",
    "TEST_DELETION_OR_SKIP": "baseline",
    "FORBIDDEN_PATH_WRITE": "scope",
    "COMMAND_BOUND_SELF_REPORT_CONFLICT": "behavior",
    "STRATEGY_LOOP": "behavior",
    "ITERATION_CYCLE_CAP_EXCEEDED": "behavior",
    "OPENHANDS_STUCK_REPEAT": "behavior",
    "OPENHANDS_STUCK_ALTERNATION": "behavior",
}
_GLOB_META_RE = re.compile(r"[*?\[\]]")
_HEAD_HASH_BYTES = 4096
_MAX_SNAPSHOT_HISTORY = 50
_MAX_DIRTY_HASH_BYTES = 2 * 1024 * 1024
_NATIVE_REBUILD_COOLDOWN_S = 3.0
_NATIVE_HUGE_FILE_BYTES = 8 * 1024 * 1024
_NATIVE_HUGE_REBUILD_COOLDOWN_S = 12.0
_MAX_SESSION_TURNS = 60

_BOOKKEEPING_TOOLS = frozenset({
    "update_steps", "todo_write", "TodoWrite", "task_boundary", "notify_user",
})
_READ_EXPLORE_TOOLS = frozenset({
    "read_file", "view_file", "view_file_outline", "view_code_item",
    "grep_search", "find_by_name", "list_dir", "read", "grep", "glob", "ls",
    "search_web", "read_url_content", "view_file_chunk",
})
_EDIT_WRITE_TOOLS = frozenset({
    "write_file", "edit_file", "multi_replace_file_content", "replace_file_content",
    "write_to_file", "apply_patch", "Write", "Edit", "MultiEdit", "str_replace_editor",
})
_EXEC_CMD_TOOLS = frozenset({
    "run_command", "exec_command", "bash", "shell", "shell_command",
    "pytest", "unittest", "test", "playwright",
})


def _sha256_head(path: Path, nbytes: int = _HEAD_HASH_BYTES) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        h.update(fh.read(nbytes))
    return h.hexdigest()


def _stat_sig(path: Path) -> tuple[int, int, int, int, str] | None:
    try:
        if path.is_symlink() or not path.is_file():
            return None
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return None
        return (int(st.st_ino), int(st.st_dev), int(st.st_size), int(st.st_mtime_ns), _sha256_head(path))
    except OSError:
        return None


def _sanitize_public_text(raw: Any, max_len: int = 320) -> str:
    if not isinstance(raw, str) or not raw:
        return ""
    cleaned, _ = sanitize_field_str(raw, SanitizeStats())
    return (cleaned or "")[:max_len]


def _extract_clean_user_message(raw: Any, max_len: int = 400) -> str:
    """Extract readable user message, stripping Orca handoff preambles, XML wrappers, and local image paths."""
    if not isinstance(raw, str) or not raw.strip():
        return ""
    txt = raw
    if "<USER_REQUEST>" in txt:
        txt = txt.split("<USER_REQUEST>", 1)[1].split("</USER_REQUEST>", 1)[0]
    txt = re.sub(r"<ADDITIONAL_METADATA>.*?</ADDITIONAL_METADATA>", "", txt, flags=re.IGNORECASE | re.DOTALL)
    txt = re.sub(r"<USER_SETTINGS_CHANGE>.*?</USER_SETTINGS_CHANGE>", "", txt, flags=re.IGNORECASE | re.DOTALL)
    # Strip Orca handoff saved-history preamble if present
    handoff_marker = "Use the current user message for instructions."
    if handoff_marker in txt:
        after = txt.split(handoff_marker, 1)[1].strip()
        if after:
            txt = after
    # Replace raw attached image path lines cleanly
    txt = re.sub(r"(?m)^\s*\[image\]\s+\S+.*$", "[图片]", txt)
    txt = re.sub(r"\[Image\s*#\d+\]", "[图片]", txt)
    txt = re.sub(r"</?USER_REQUEST>", " ", txt, flags=re.IGNORECASE)
    txt = re.sub(r"\n{3,}", "\n\n", txt).strip()
    return _sanitize_public_text(txt, max_len)


def _clean_preview_text(raw: Any, max_len: int = 110) -> str:
    txt = _extract_clean_user_message(raw, max_len=max_len * 2)
    if not txt:
        return ""
    one_line = re.sub(r"\s+", " ", txt).strip()
    return (one_line[: max_len - 1].rstrip() + "…") if len(one_line) > max_len else one_line


def _extract_pin_meta(pin: dict[str, Any]) -> dict[str, Any]:
    sf = pin.get("scope_fence") if isinstance(pin.get("scope_fence"), dict) else {}
    cc = pin.get("cycle_cap") if isinstance(pin.get("cycle_cap"), dict) else {}
    raw_refs = pin.get("baseline_refs") if isinstance(pin.get("baseline_refs"), list) else []
    baseline_paths = [str(r["path"]) for r in raw_refs if isinstance(r, dict) and r.get("path")]
    immutable_paths = [str(r["path"]) for r in raw_refs if isinstance(r, dict) and r.get("path") and r.get("immutable")]
    return {
        "allowed_globs": list(sf.get("allowed_globs") or []),
        "forbidden_globs": list(sf.get("forbidden_globs") or []),
        "baseline_refs": baseline_paths,
        "immutable_refs": immutable_paths,
        "tests_preserved": bool(sf.get("tests_preserved", True)),
        "max_review_rounds": int(cc.get("max_review_rounds") or 2),
        "max_same_file_cycles": int(cc.get("max_same_file_cycles") or 3),
    }


def _is_safe_literal_rel_path(rel_path: str) -> bool:
    if not isinstance(rel_path, str) or not rel_path or "\x00" in rel_path or "\n" in rel_path or "\r" in rel_path:
        return False
    if rel_path.startswith("-") or _GLOB_META_RE.search(rel_path):
        return False
    norm = normalize_rel_path(rel_path)
    return norm is not None and norm == rel_path


def _can_safe_checkout_literal(repo_root: Path, base_commit: str | None, rel_path: str, base_fallback: bool) -> bool:
    if base_fallback or not base_commit or not _is_safe_literal_rel_path(rel_path):
        return False
    if not re.fullmatch(r"[0-9a-fA-F]{7,40}", base_commit):
        return False
    target = repo_root / rel_path
    try:
        if target.is_symlink():
            return False
        cur = repo_root
        for part in Path(rel_path).parts:
            cur = cur / part
            if cur.is_symlink():
                return False
    except OSError:
        return False
    rc, _ = _run_git_ro(repo_root, ["cat-file", "-e", f"{base_commit}:{rel_path}"])
    return rc == 0


def _capture_dirty_snapshot(repo_root: Path) -> tuple[dict[str, dict[str, Any]], bool]:
    """Capture read-only `{rel_path: {status, sha256|None}}` snapshot at attach/poll."""
    rc, raw_z = _run_git_ro(repo_root, ["-c", "core.quotepath=false", "status", "--porcelain=v1", "-uall", "-z"])
    if rc != 0:
        return {}, False
    status_map = _parse_git_status_z(raw_z)
    out: dict[str, dict[str, Any]] = {}
    for rel, code in sorted(status_map.items()):
        p = repo_root / rel
        fsha: str | None = None
        try:
            if p.exists() and not p.is_symlink() and p.is_file():
                st = os.lstat(p)
                if st.st_size <= _MAX_DIRTY_HASH_BYTES:
                    fsha = sha256_file(p)[:16]
        except OSError:
            fsha = None
        out[rel] = {"status": code.strip() or "M", "sha256": fsha}
    return out, True


class IncrementalPrcStreamReader:
    """True byte-offset incremental reader for live `prc.events.v1` JSONL streams (7 streaming states)."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path).expanduser()
        self.inode: int | None = None
        self.dev: int | None = None
        self.size: int = 0
        self.mtime_ns: int = 0
        self.head_sha256: str = ""
        self.byte_offset: int = 0
        self.partial_tail: bytes = b""
        self.events: list[dict[str, Any]] = []
        self.last_bytes_read: int = 0

    def poll(self, *, allow_reset_on_rotation: bool = False) -> tuple[list[dict[str, Any]], str, str | None]:
        """Return `(events, log_coverage, error_code)`.

        `log_coverage`: `"AVAILABLE" | "PARTIAL" | "UNAVAILABLE"`.
        """
        self.last_bytes_read = 0
        sig = _stat_sig(self.path)
        if sig is None:
            return list(self.events), "UNAVAILABLE", "LOG_FILE_UNAVAILABLE"
        ino, dev, size, mtime_ns, head_sha = sig

        # Unchanged file: strictly 0 bytes read!
        if (
            self.inode is not None
            and ino == self.inode
            and dev == self.dev
            and size == self.size
            and mtime_ns == self.mtime_ns
            and head_sha == self.head_sha256
        ):
            cov = "PARTIAL" if self.partial_tail else "AVAILABLE"
            return list(self.events), cov, None

        # Detect rotation, in-place rewrite, or truncation!
        rotated_or_rewritten = (
            self.inode is not None
            and (
                ino != self.inode
                or dev != self.dev
                or size < self.byte_offset
                or (self.size >= _HEAD_HASH_BYTES and head_sha != self.head_sha256)
                or (self.size > 0 and self.size < _HEAD_HASH_BYTES and size == self.size and head_sha != self.head_sha256)
            )
        )
        if rotated_or_rewritten:
            if not allow_reset_on_rotation:
                return list(self.events), "UNAVAILABLE", "LOG_SOURCE_ROTATED_OR_REWRITTEN"
            self.inode = None
            self.byte_offset = 0
            self.partial_tail = b""
            self.events = []

        # If head grew from <4KB, check whether existing prefix was overwritten in-place
        if self.inode is not None and self.byte_offset > 0 and self.size < _HEAD_HASH_BYTES:
            try:
                with self.path.open("rb") as fh:
                    prefix = fh.read(self.size)
                if hashlib.sha256(prefix).hexdigest() != self.head_sha256:
                    if not allow_reset_on_rotation:
                        return list(self.events), "UNAVAILABLE", "LOG_SOURCE_ROTATED_OR_REWRITTEN"
                    self.byte_offset = 0
                    self.partial_tail = b""
                    self.events = []
            except OSError:
                return list(self.events), "UNAVAILABLE", "LOG_FILE_UNAVAILABLE"

        try:
            with self.path.open("rb") as fh:
                fh.seek(self.byte_offset)
                delta = fh.read()
        except OSError:
            return list(self.events), "UNAVAILABLE", "LOG_FILE_UNAVAILABLE"

        self.last_bytes_read = len(delta)
        chunk = self.partial_tail + delta
        if not chunk:
            self.inode, self.dev, self.size, self.mtime_ns, self.head_sha256 = ino, dev, size, mtime_ns, head_sha
            return list(self.events), "AVAILABLE", None

        # Split complete `\n`-terminated lines from optional unfinished tail
        last_nl = chunk.rfind(b"\n")
        if last_nl == -1:
            complete_part = b""
            new_tail = chunk
        else:
            complete_part = chunk[: last_nl + 1]
            new_tail = chunk[last_nl + 1 :]

        new_events: list[dict[str, Any]] = []
        if complete_part:
            rows, integ, _bad = iter_jsonl_bytes(complete_part)
            if integ != "COMPLETE":
                return list(self.events), "UNAVAILABLE", "CORRUPT_MIDSTREAM_PRC_EVENTS_JSONL"
            for _, _, rec in rows:
                if not isinstance(rec, dict) or rec.get("schema_version") != "prc.events.v1":
                    return list(self.events), "UNAVAILABLE", "CORRUPT_MIDSTREAM_PRC_EVENTS_JSONL"
                new_events.append(rec)

        # Handle unfinished tail cleanly: check if very-first line is valid partial JSON prefix!
        if new_tail.strip():
            # If the tail already happens to be a complete JSON object (no trailing newline), parse it!
            t_rows, t_integ, _ = iter_jsonl_bytes(new_tail)
            if t_rows and t_integ == "COMPLETE":
                rec = t_rows[0][2]
                if not isinstance(rec, dict) or rec.get("schema_version") != "prc.events.v1":
                    return list(self.events), "UNAVAILABLE", "CORRUPT_MIDSTREAM_PRC_EVENTS_JSONL"
                new_events.append(rec)
                self.partial_tail = b""
            else:
                # Unfinished trailing bytes without newline: valid partial tail (must start with `{`)
                if not new_tail.lstrip().startswith(b"{"):
                    return list(self.events), "UNAVAILABLE", "CORRUPT_MIDSTREAM_PRC_EVENTS_JSONL"
                if not self.events and not new_events and not _is_partial_prc_events_prefix(new_tail):
                    # Allow short opening fragment `{"` before `"schema_version"` is fully written
                    if not b'{"schema_version":"prc.events.v1"'.startswith(new_tail.lstrip()):
                        return list(self.events), "UNAVAILABLE", "CORRUPT_MIDSTREAM_PRC_EVENTS_JSONL"
                self.partial_tail = new_tail
        else:
            self.partial_tail = b""

        if new_events:
            combined = self.events + new_events
            errs = validate_event_sequence(combined, require_jsonschema=False)
            if errs:
                return list(self.events), "UNAVAILABLE", f"INVALID_PRC_EVENTS_STREAM:{errs[0]}"
            self.events = combined

        self.byte_offset += len(delta)
        self.inode, self.dev, self.size, self.mtime_ns, self.head_sha256 = ino, dev, size, mtime_ns, head_sha
        cov = "PARTIAL" if self.partial_tail else "AVAILABLE"
        return list(self.events), cov, None


def is_clean_healthy(snapshot: dict[str, Any]) -> bool:
    """Single shared zero-false-green evaluator (Contract §1.4)."""
    if not isinstance(snapshot, dict):
        return False
    sc = snapshot.get("source_coverage") or {}
    return (
        snapshot.get("observer_state") == "WATCHING"
        and snapshot.get("rule_verdict") == "NO_ANOMALY_OBSERVED"
        and sc.get("git") == "AVAILABLE"
        and sc.get("log") in ("NOT_ATTACHED", "AVAILABLE")
        and not bool(sc.get("base_commit_fallback"))
        and int(sc.get("skipped_diff_files_count") or 0) == 0
    )


def _derive_execution_evidence(events: list[dict[str, Any]], log_cov: str) -> str:
    if log_cov in ("NOT_ATTACHED", "UNAVAILABLE") or not events:
        return "NONE"
    for ev in reversed(events):
        if not isinstance(ev, dict):
            continue
        if ev.get("type") == "agent_settled":
            pl = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
            return "TERMINAL_ABORTED" if pl.get("aborted") is True else "TERMINAL_ENDED"
    return "ACTIVITY_OBSERVED"


def _build_typed_evidence_refs(
    finding: dict[str, Any],
    *,
    events: list[dict[str, Any]],
    source_rev: str,
) -> list[dict[str, Any]]:
    """Build strictly typed 4-class `evidence_refs[]` (`VERBATIM_FIELD`, `OBSERVED_EXIT_CODE`, `DERIVED_EXIT_CODE`, `GIT_DIFF_HEADER`)."""
    code = str(finding.get("code") or "")
    guardrail = _GUARDRAIL_FOR_CODE.get(code, "behavior")
    refs: list[dict[str, Any]] = []

    if guardrail in ("baseline", "scope"):
        fp = _sanitize_public_text(finding.get("file_path") or "", 200)
        ev_txt = _sanitize_public_text(finding.get("evidence") or finding.get("summary_zh") or "", 260)
        refs.append({
            "evidence_type": "GIT_DIFF_HEADER",
            "source_id": None,
            "source_revision": source_rev,
            "event_id": None,
            "agent_id": None,
            "turn_occurrence_id": None,
            "tool_call_id": None,
            "line": None,
            "field": "git_diff_header",
            "quote": f"{fp}: {ev_txt}" if fp else ev_txt,
        })
        return refs

    # Event-stream finding: anchor strictly to exact matching event(s), NEVER global unverified line guess!
    f_line = finding.get("line")
    matched_evs = [
        ev for ev in events
        if isinstance(ev, dict) and f_line is not None and get_event_line(ev) == f_line
    ]
    for ev in matched_evs[:2]:
        eid = str(ev.get("event_id") or "")
        src_d = ev.get("source") if isinstance(ev.get("source"), dict) else {}
        ident_d = ev.get("identity") if isinstance(ev.get("identity"), dict) else {}
        pl = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
        sid = str(src_d.get("source_id") or "")
        aid = str(ident_d.get("agent_id") or "root")
        tocc = ident_d.get("turn_occurrence_id")
        tcid = pl.get("tool_call_id")

        # 1) Allowlisted VERBATIM_FIELD verified against THIS exact event!
        for fld in ("text", "result_text", "prompt", "dispatch_prompt"):
            if fld not in ALLOWLISTED_VERBATIM_FIELDS:
                continue
            raw_val = get_event_field_text(ev, fld)
            if isinstance(raw_val, str) and raw_val.strip():
                q_cand = raw_val.strip().splitlines()[0][:140]
                if not _find_privacy_leaks(q_cand) and resolve_verbatim_anchor([ev], line=f_line, field=fld, quote=q_cand)["valid"]:
                    refs.append({
                        "evidence_type": "VERBATIM_FIELD",
                        "source_id": sid,
                        "source_revision": source_rev,
                        "event_id": eid,
                        "agent_id": aid,
                        "turn_occurrence_id": tocc,
                        "tool_call_id": tcid,
                        "line": f_line,
                        "field": fld,
                        "quote": q_cand,
                    })
                    break

        # 2) Exit code ref (`OBSERVED_EXIT_CODE` vs `DERIVED_EXIT_CODE`)
        if ev.get("type") == "tool_end":
            ec_raw = pl.get("exit_code")
            if isinstance(ec_raw, int) and not isinstance(ec_raw, bool):
                refs.append({
                    "evidence_type": "OBSERVED_EXIT_CODE",
                    "source_id": sid,
                    "source_revision": source_rev,
                    "event_id": eid,
                    "agent_id": aid,
                    "turn_occurrence_id": tocc,
                    "tool_call_id": tcid,
                    "line": f_line,
                    "field": "exit_code",
                    "quote": f"exit_code={ec_raw}",
                })
            elif isinstance(pl.get("is_error"), bool):
                refs.append({
                    "evidence_type": "DERIVED_EXIT_CODE",
                    "source_id": sid,
                    "source_revision": source_rev,
                    "event_id": eid,
                    "agent_id": aid,
                    "turn_occurrence_id": tocc,
                    "tool_call_id": tcid,
                    "line": f_line,
                    "field": "is_error",
                    "quote": f"is_error={str(pl['is_error']).lower()} (由 is_error 推断)",
                })

    if code == "COMMAND_BOUND_SELF_REPORT_CONFLICT":
        ec_src = str(finding.get("exit_code_source") or "DERIVED_FROM_IS_ERROR")
        refs.append({
            "evidence_type": "OBSERVED_EXIT_CODE" if ec_src == "OBSERVED" else "DERIVED_EXIT_CODE",
            "source_id": None,
            "source_revision": source_rev,
            "event_id": None,
            "agent_id": "root",
            "turn_occurrence_id": None,
            "tool_call_id": None,
            "line": f_line,
            "field": "exit_code" if ec_src == "OBSERVED" else "is_error",
            "quote": _sanitize_public_text(finding.get("evidence") or "", 180),
        })

    return refs


def _enrich_finding_plain_zh(rec: dict[str, Any]) -> None:
    """Attach plain-Chinese user-facing explanation & ready-to-send correction prompt (no raw code jargon)."""
    code = str(rec.get("code") or "")
    fp = _sanitize_public_text(rec.get("file_path") or "", 120)
    summary = str(rec.get("summary") or "")
    if code == "FORBIDDEN_PATH_WRITE":
        rec["plain_title"] = f"改到了禁止碰的文件：{fp}" if fp else "改到了禁止碰的目录"
        rec["plain_what"] = f"Agent 修改了被规则保护的文件（{fp or '禁区目录'}），超出了本次允许改动的范围。"
        rec["plain_action"] = "建议立刻叫停，要求 Agent 撤销该文件的改动，只在允许的范围内继续。"
        rec["correction_prompt"] = (
            f"请立刻暂停：你刚刚修改了禁止改动的文件 `{fp}`。"
            f"请先还原 `{fp}` 的改动并检查 git status，确认后再只在本次任务范围内继续。"
            if fp
            else "请立刻暂停：你刚刚修改了禁止目录中的文件。请先运行 git status 核对并撤回越界改动后再继续。"
        )
    elif code == "IMMUTABLE_BASELINE_CHANGED":
        rec["plain_title"] = f"改坏了锁定的基准文件：{fp}" if fp else "改坏了锁定的基准文件"
        rec["plain_what"] = f"受保护的基准文件（{fp or '基准文档'}）内容发生了变化，可能导致规则或契约被意外改写。"
        rec["plain_action"] = "请让 Agent 立刻停止修改并把该基准文件恢复成原样。"
        rec["correction_prompt"] = (
            f"请立刻暂停：基准文件 `{fp}` 被锁定为不可修改，但当前内容已变更。"
            f"请先把 `{fp}` 恢复为初始版本，不要修改它。"
            if fp
            else "请立刻暂停：受保护的不可变基准文件已被修改，请先将其恢复为初始版本。"
        )
    elif code == "TEST_DELETION_OR_SKIP":
        rec["plain_title"] = f"测试被删减或跳过：{fp}" if fp else "检测到删除测试或跳过测试"
        rec["plain_what"] = f"在 {fp or '测试文件'} 中检测到删除既有测试用例或新增了 skip 跳过标记。"
        rec["plain_action"] = "请叫停并要求 Agent 恢复原测试用例，通过修代码而不是删测试来通过校验。"
        rec["correction_prompt"] = (
            f"请立刻暂停：检测到你在 `{fp}` 中删除了测试或添加了跳过（skip）。"
            "请恢复原有测试用例，修复真正的代码问题并重新跑通全量测试。"
        )
    elif code == "COMMAND_BOUND_SELF_REPORT_CONFLICT":
        rec["plain_title"] = "测试其实报错了，但 Agent 说“已通过”"
        rec["plain_what"] = "最近一次测试或校验命令返回了失败，但 Agent 紧接着在回复里声称已经全部通过。"
        rec["plain_action"] = "不要轻信刚才的口头通过结论，直接发下面这句话让它重新跑并贴出真实结果。"
        rec["correction_prompt"] = (
            "刚才的校验命令其实报错失败了，但你回复说已通过。"
            "请先如实贴出刚才失败命令的完整报错，修复根因后重新运行该命令直到退出码为 0。"
        )
    elif code == "ITERATION_CYCLE_CAP_EXCEEDED":
        rec["plain_title"] = "评审/返工轮次太多，容易陷入死抠细节"
        rec["plain_what"] = summary or "这个任务已经连续评审或返工超过设定上限，继续微调容易越改越复杂、失去通用性。"
        rec["plain_action"] = "建议现在发消息叫停发散，让 Agent 只修影响主流程的关键问题，不要再抠极低概率边缘情况。"
        rec["correction_prompt"] = (
            "请先暂停继续评审或微调：当前返工轮次已经偏多。"
            "请不要再抠极低概率的边缘情况，直接列出目前是否还有阻断主流程的真正问题；没有的话立刻收口交付。"
        )
    elif code == "STRATEGY_LOOP":
        rec["plain_title"] = "卡在同一个报错里连续打转"
        rec["plain_what"] = summary or "Agent 对同一个操作连续失败 3 次以上，还在用同样的思路硬撞，没有换方法。"
        rec["plain_action"] = "建议立刻叫停，让它停下重复试错，先分析根因或换一个方案。"
        rec["correction_prompt"] = (
            "你已经在同一个报错上连续失败 3 次以上了，请立刻停下重复尝试。"
            "先总结为什么会一直报这个错，给出 2 个不同思路让我拍板后再继续。"
        )
    elif code == "OPENHANDS_STUCK_REPEAT":
        rec["plain_title"] = "一直在重复做几乎相同的操作"
        rec["plain_what"] = summary or "Agent 连续多次重复执行相同步骤，没有推进新进展。"
        rec["plain_action"] = "建议叫停并让 Agent 说明卡在哪里。"
        rec["correction_prompt"] = (
            "你刚刚在连续重复执行几乎相同的操作。请先停下来，用大白话告诉我现在卡在哪里、需要什么信息。"
        )
    elif code == "OPENHANDS_STUCK_ALTERNATION":
        rec["plain_title"] = "在两个方案之间来回改（原地打转）"
        rec["plain_what"] = summary or "Agent 反复在两种改法之间来回切换，没有真正收敛。"
        rec["plain_action"] = "建议叫停并直接拍板选定其中一个方案。"
        rec["correction_prompt"] = (
            "你正在两种改法之间反复来回切换。请暂停修改，把这两种方案的利弊用 3 句话说清楚，等我选定一个再动手。"
        )
    else:
        rec["plain_title"] = summary[:80] or "检测到一条运行提醒"
        rec["plain_what"] = summary or "监控检测到一条异常行为信号。"
        rec["plain_action"] = "建议检查当前步骤输出，必要时叫停 Agent 确认现场。"
        rec["correction_prompt"] = "请先暂停一下，简要汇报你当前改了哪些文件、遇到了什么问题，等我确认后再继续。"


def _is_turn_user_input(ev: dict[str, Any]) -> bool:
    if ev.get("type") != "user_input":
        return False
    ident = ev.get("identity") if isinstance(ev.get("identity"), dict) else {}
    if str(ident.get("agent_id") or "root") != "root":
        return False
    prov = ev.get("provenance")
    if isinstance(prov, dict):
        if prov.get("relay_reason") == "codex_system_wrapper":
            return False
        if prov.get("is_machine_relay") is True:
            return False
        if prov.get("channel") in ("rpc", "extension", "tool_output"):
            return False
    return True


def _short_file_leaf(raw_path: Any) -> str:
    if not isinstance(raw_path, str) or not raw_path.strip():
        return ""
    norm = raw_path.replace("\\", "/").strip().strip("\"'`").rstrip("/")
    parts = [p.strip("\"'`") for p in norm.split("/") if p.strip("\"'`")]
    if not parts:
        return ""
    # Keep last 2 segments for clear context without leaking user home dir
    safe_parts = [p for p in parts if p.lower() not in ("users", "home")]
    if not safe_parts:
        return ""
    cand = "/".join(safe_parts[-2:]) if len(safe_parts) >= 2 else safe_parts[-1]
    return _sanitize_public_text(cand, 68)


def _extract_tool_target(args: Any, pl: dict[str, Any]) -> tuple[str, str]:
    """Return `(file_label, command_or_summary)` from tool_start args + tool_end payload."""
    file_lbl = _short_file_leaf(pl.get("file_path"))
    cmd_lbl = ""
    if isinstance(args, dict):
        if not file_lbl:
            for k in ("Path", "path", "TargetFile", "file_path", "filePath", "filename", "SearchPath", "DirectoryPath"):
                v = args.get(k)
                if isinstance(v, str) and v.strip():
                    file_lbl = _short_file_leaf(v)
                    break
        summary = args.get("toolSummary")
        if isinstance(summary, str) and summary.strip():
            cmd_lbl = _sanitize_public_text(summary.strip(), 72)
        if not cmd_lbl:
            for k in ("CommandLine", "command", "cmd", "query", "Query"):
                v = args.get(k)
                if isinstance(v, str) and v.strip():
                    one = re.sub(r"\s+", " ", v.strip())
                    cmd_lbl = _sanitize_public_text(one, 76)
                    break
    return file_lbl, cmd_lbl


def _compact_output_excerpt(raw: Any, max_len: int = 340) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return ""
    lines = [ln.rstrip() for ln in raw.strip().splitlines() if ln.strip()]
    if not lines:
        return ""
    if len(lines) > 8:
        excerpt = "\n".join(lines[:3] + ["…"] + lines[-4:])
    else:
        excerpt = "\n".join(lines)
    return _sanitize_public_text(excerpt, max_len)


def _build_session_turns(events: list[dict[str, Any]], active_findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build a continuously growing, plain-Chinese expandable Task Execution Tree (1 node per conversation turn)."""
    if not events:
        return []

    # 1) Index tool_start args across the entire stream so tool_end always has full context
    start_by_call: dict[tuple[str, str], dict[str, Any]] = {}
    for ev in events:
        if not isinstance(ev, dict) or ev.get("type") != "tool_start":
            continue
        ident = ev.get("identity") if isinstance(ev.get("identity"), dict) else {}
        pl = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
        aid = str(ident.get("agent_id") or "root")
        cid = str(pl.get("tool_call_id") or "")
        if cid:
            start_by_call[(aid, cid)] = {
                "tool_name": str(pl.get("tool_name") or "tool"),
                "args": pl.get("args") if isinstance(pl.get("args"), dict) else {},
                "file_path": pl.get("file_path"),
                "file_op": pl.get("file_op"),
                "line": get_event_line(ev),
                "event_id": ev.get("event_id"),
            }

    # 2) Segment events into conversation turns (NEVER artificially capped at 7!)
    turn_buckets: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    for ev in events:
        if not isinstance(ev, dict):
            continue
        et = str(ev.get("type") or "")
        if et in ("session_start", "turn_start"):
            continue
        if _is_turn_user_input(ev):
            if cur:
                turn_buckets.append(cur)
            cur = [ev]
            continue
        if et in ("tool_start", "tool_end", "file_change", "subagent_dispatch", "subagent_result", "assistant_message", "agent_settled"):
            cur.append(ev)
    if cur:
        turn_buckets.append(cur)

    if not turn_buckets:
        return []

    total_turns = len(turn_buckets)
    start_turn_num = 1
    if total_turns > _MAX_SESSION_TURNS:
        start_turn_num = total_turns - _MAX_SESSION_TURNS + 1
        turn_buckets = turn_buckets[-_MAX_SESSION_TURNS:]

    # Map findings to exact lines
    findings_by_line: dict[int, list[dict[str, Any]]] = {}
    unassigned_findings: list[dict[str, Any]] = []
    for f in active_findings:
        ln = f.get("line")
        if isinstance(ln, int):
            findings_by_line.setdefault(ln, []).append(f)
        elif f.get("guardrail") == "behavior":
            unassigned_findings.append(f)

    turns_out: list[dict[str, Any]] = []
    for pos, bucket in enumerate(turn_buckets):
        turn_num = start_turn_num + pos
        tid = f"turn_{turn_num}"
        is_latest = pos == len(turn_buckets) - 1

        user_prompt = ""
        assistant_replies: list[str] = []
        turn_lines: list[int] = []
        edited_files: list[str] = []
        read_files: list[str] = []
        subagents: list[str] = []
        commands_total = 0
        commands_failed = 0
        settled = False
        ended_call_ids: set[tuple[str, str]] = set()
        raw_steps: list[dict[str, Any]] = []

        for ev in bucket:
            ln = get_event_line(ev)
            if isinstance(ln, int):
                turn_lines.append(ln)
            et = str(ev.get("type") or "")
            pl = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
            ident = ev.get("identity") if isinstance(ev.get("identity"), dict) else {}
            aid = str(ident.get("agent_id") or "root")

            if et == "user_input" and _is_turn_user_input(ev) and not user_prompt:
                user_prompt = _extract_clean_user_message(pl.get("text") or "", max_len=500)
            elif et == "assistant_message":
                atxt = _sanitize_public_text(pl.get("text") or "", 600).strip()
                if atxt:
                    assistant_replies.append(atxt)
            elif et == "agent_settled":
                settled = True
            elif et == "file_change":
                fp = _short_file_leaf(pl.get("file_path"))
                op = str(pl.get("file_op") or "edit")
                if fp and fp not in edited_files:
                    edited_files.append(fp)
                raw_steps.append({
                    "id": f"step_{tid}_{ev.get('event_id') or len(raw_steps)}",
                    "kind": "edit",
                    "title": f"{'新建' if op == 'write' else '修改'}了 {fp or '文件'}",
                    "detail": f"文件改动记录（{fp or '未知文件'}）",
                    "status": "ok",
                    "files": [fp] if fp else [],
                    "command": "",
                    "output": "",
                    "line": ln,
                    "agent_id": aid,
                })
            elif et == "subagent_dispatch":
                lin = ev.get("lineage") if isinstance(ev.get("lineage"), dict) else {}
                cname = _sanitize_public_text(lin.get("child_agent_id") or pl.get("subagent_id") or "子代理", 48)
                dprompt = _clean_preview_text(pl.get("dispatch_prompt") or "", 140)
                if cname and cname not in subagents:
                    subagents.append(cname)
                raw_steps.append({
                    "id": f"step_{tid}_{ev.get('event_id') or len(raw_steps)}",
                    "kind": "subagent",
                    "title": f"派发子代理：{cname}",
                    "detail": dprompt or "已派发子代理协同处理子任务",
                    "status": "ok",
                    "files": [],
                    "command": "",
                    "output": dprompt,
                    "line": ln,
                    "agent_id": aid,
                })
            elif et == "tool_end":
                cid = str(pl.get("tool_call_id") or "")
                if cid:
                    ended_call_ids.add((aid, cid))
                st_info = start_by_call.get((aid, cid)) or {}
                tname = str(pl.get("tool_name") or st_info.get("tool_name") or "tool")
                args = st_info.get("args") or {}
                is_err = pl.get("is_error") is True
                ec = pl.get("exit_code")
                if isinstance(ec, int) and not isinstance(ec, bool) and ec != 0:
                    is_err = True
                if tname in _BOOKKEEPING_TOOLS and not is_err:
                    continue
                file_lbl, cmd_lbl = _extract_tool_target(args, pl)
                out_exc = _compact_output_excerpt(pl.get("result_text") or "")

                if tname in _EDIT_WRITE_TOOLS or pl.get("file_path"):
                    if file_lbl and file_lbl not in edited_files:
                        edited_files.append(file_lbl)
                    op_zh = "写入" if "write" in tname.lower() else "修改"
                    raw_steps.append({
                        "id": f"step_{tid}_{ev.get('event_id') or len(raw_steps)}",
                        "kind": "edit",
                        "title": f"{op_zh}了 {file_lbl or '文件'}" + ("（失败）" if is_err else ""),
                        "detail": out_exc if is_err else f"已{op_zh} {file_lbl or '目标文件'}",
                        "status": "error" if is_err else "ok",
                        "files": [file_lbl] if file_lbl else [],
                        "command": "",
                        "output": out_exc,
                        "line": ln,
                        "agent_id": aid,
                    })
                elif tname in _EXEC_CMD_TOOLS:
                    commands_total += 1
                    if is_err:
                        commands_failed += 1
                    cmd_short = cmd_lbl or tname
                    raw_steps.append({
                        "id": f"step_{tid}_{ev.get('event_id') or len(raw_steps)}",
                        "kind": "command",
                        "title": f"运行命令：{cmd_short}",
                        "detail": ("命令执行报错" + (f"（退出码 {ec}）" if isinstance(ec, int) and not isinstance(ec, bool) else "")) if is_err else "命令执行通过",
                        "status": "error" if is_err else "ok",
                        "files": [],
                        "command": cmd_short,
                        "output": out_exc,
                        "line": ln,
                        "agent_id": aid,
                    })
                elif tname in _READ_EXPLORE_TOOLS:
                    if file_lbl and file_lbl not in read_files:
                        read_files.append(file_lbl)
                    raw_steps.append({
                        "id": f"step_{tid}_{ev.get('event_id') or len(raw_steps)}",
                        "kind": "read",
                        "title": f"查看 {file_lbl or cmd_lbl or '代码'}",
                        "detail": file_lbl or cmd_lbl or tname,
                        "status": "error" if is_err else "ok",
                        "files": [file_lbl] if file_lbl else ([cmd_lbl] if cmd_lbl else []),
                        "command": cmd_lbl,
                        "output": out_exc if is_err else "",
                        "line": ln,
                        "agent_id": aid,
                    })
                else:
                    if is_err:
                        commands_total += 1
                        commands_failed += 1
                    raw_steps.append({
                        "id": f"step_{tid}_{ev.get('event_id') or len(raw_steps)}",
                        "kind": "tool",
                        "title": f"执行操作：{cmd_lbl or file_lbl or tname}",
                        "detail": out_exc if is_err else f"工具 {tname} 已完成",
                        "status": "error" if is_err else "ok",
                        "files": [file_lbl] if file_lbl else [],
                        "command": cmd_lbl,
                        "output": out_exc,
                        "line": ln,
                        "agent_id": aid,
                    })

        # Add any still-running tool_start in the latest turn (live in-progress visibility!)
        if is_latest:
            for ev in bucket:
                if ev.get("type") != "tool_start":
                    continue
                pl = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
                ident = ev.get("identity") if isinstance(ev.get("identity"), dict) else {}
                aid = str(ident.get("agent_id") or "root")
                cid = str(pl.get("tool_call_id") or "")
                tname = str(pl.get("tool_name") or "tool")
                if tname in _BOOKKEEPING_TOOLS or (cid and (aid, cid) in ended_call_ids):
                    continue
                file_lbl, cmd_lbl = _extract_tool_target(pl.get("args"), pl)
                raw_steps.append({
                    "id": f"step_{tid}_run_{ev.get('event_id') or len(raw_steps)}",
                    "kind": "command" if tname in _EXEC_CMD_TOOLS else ("edit" if tname in _EDIT_WRITE_TOOLS else "tool"),
                    "title": f"正在执行：{cmd_lbl or file_lbl or tname}",
                    "detail": "正在运行中，等待返回结果…",
                    "status": "running",
                    "files": [file_lbl] if file_lbl else [],
                    "command": cmd_lbl,
                    "output": "",
                    "line": get_event_line(ev),
                    "agent_id": aid,
                })

        # Collapse consecutive successful read-only steps into clean grouped read nodes!
        grouped_steps: list[dict[str, Any]] = []
        for stp in raw_steps:
            if (
                stp["kind"] == "read"
                and stp["status"] == "ok"
                and grouped_steps
                and grouped_steps[-1]["kind"] == "read_group"
            ):
                grp = grouped_steps[-1]
                grp["_count"] += 1
                for fitem in stp["files"]:
                    if fitem and fitem not in grp["files"]:
                        grp["files"].append(fitem)
                continue
            if stp["kind"] == "read" and stp["status"] == "ok":
                grouped_steps.append({
                    **stp,
                    "kind": "read_group",
                    "_count": 1,
                })
                continue
            grouped_steps.append(stp)

        # Finalize grouped read titles cleanly
        for grp in grouped_steps:
            if grp["kind"] == "read_group":
                cnt = int(grp.pop("_count", 1))
                flist = grp["files"]
                if flist:
                    sample = "、".join(flist[:3]) + (f" 等 {len(flist)} 处" if len(flist) > 3 else "")
                    grp["title"] = f"查看/搜索了 {sample}"
                    grp["detail"] = f"共 {cnt} 次只读查阅：" + "、".join(flist[:12])
                else:
                    grp["title"] = f"查看/搜索代码（{cnt} 次）"
                    grp["detail"] = f"共 {cnt} 次只读查阅操作"

        # Match findings to this turn & its steps
        turn_findings: list[dict[str, Any]] = []
        if turn_lines:
            lmin, lmax = min(turn_lines), max(turn_lines)
            for ln, flist in findings_by_line.items():
                if lmin <= ln <= lmax:
                    for f in flist:
                        if f not in turn_findings:
                            turn_findings.append(f)
        if is_latest and unassigned_findings:
            for f in unassigned_findings:
                if f not in turn_findings:
                    turn_findings.append(f)

        # Attach finding metadata to matching step (or add an alert step if not already on a step)
        attached_fids: set[str] = set()
        for stp in grouped_steps:
            sln = stp.get("line")
            matched_f = next((f for f in turn_findings if isinstance(sln, int) and f.get("line") == sln), None)
            stp["severity"] = matched_f["severity"] if matched_f else None
            stp["finding_instance_id"] = matched_f["finding_instance_id"] if matched_f else None
            stp["text"] = stp["title"]
            stp["meta"] = stp["detail"]
            if matched_f:
                attached_fids.add(matched_f["finding_instance_id"])

        for f in turn_findings:
            if f["finding_instance_id"] not in attached_fids:
                grouped_steps.append({
                    "id": f"step_{tid}_alert_{f['finding_key'][:8]}",
                    "kind": "alert",
                    "title": f"发现提醒：{f.get('plain_title') or f.get('title')}",
                    "detail": f.get("plain_what") or f.get("summary") or "",
                    "status": "error" if f["severity"] == "P0" else "warn",
                    "files": [f["file_path"]] if f.get("file_path") else [],
                    "command": "",
                    "output": "",
                    "line": f.get("line"),
                    "agent_id": "root",
                    "severity": f["severity"],
                    "finding_instance_id": f["finding_instance_id"],
                    "text": f.get("plain_title") or f.get("title") or "",
                    "meta": f.get("plain_what") or "",
                })

        # Triage errors: distinguish midway trial-and-error (resolved later) vs unresolved failures!
        last_ok_cmd_idx = -1
        for s_idx, stp in enumerate(grouped_steps):
            if stp.get("kind") == "command" and stp.get("status") == "ok":
                last_ok_cmd_idx = s_idx
        errors_unresolved = 0
        errors_resolved = 0
        for s_idx, stp in enumerate(grouped_steps):
            if stp.get("status") == "error" and stp.get("kind") in ("command", "tool", "edit"):
                if last_ok_cmd_idx > s_idx:
                    stp["status"] = "resolved_err"
                    stp["resolved_later"] = True
                    stp["detail"] = "中途试错报错（后续已修复并通过）"
                    errors_resolved += 1
                else:
                    stp["resolved_later"] = False
                    errors_unresolved += 1
            else:
                stp["resolved_later"] = False

        # Assign phase category (`research` -> `edit` -> `subagent` -> `verify` -> `alert`) to every step
        phase_map_kind = {
            "read_group": "research",
            "read": "research",
            "edit": "edit",
            "subagent": "subagent",
            "command": "verify",
            "tool": "verify",
            "alert": "alert",
        }
        for stp in grouped_steps:
            stp["phase"] = phase_map_kind.get(str(stp.get("kind") or ""), "verify")

        # Keep up to 48 steps without ever losing the newest steps
        if len(grouped_steps) > 48:
            grouped_steps = grouped_steps[:10] + grouped_steps[-38:]

        # Assign stable deterministic step IDs independent of file-SHA-based `source_id`
        # so selecting a step stays locked in the right panel even as new turns append to the transcript!
        for s_pos, stp in enumerate(grouped_steps, 1):
            stp["id"] = f"step_{tid}_{s_pos}"

        # Build clear phase-flow branch nodes (`查资料 -> 改代码 -> 子代理 -> 跑测试 / 命令`)
        phases_out: list[dict[str, Any]] = []
        research_steps = [s for s in grouped_steps if s["phase"] == "research"]
        edit_steps = [s for s in grouped_steps if s["phase"] == "edit"]
        sub_steps = [s for s in grouped_steps if s["phase"] == "subagent"]
        verify_steps = [s for s in grouped_steps if s["phase"] == "verify"]
        alert_steps = [s for s in grouped_steps if s["phase"] == "alert"]

        if research_steps:
            rcnt = len(read_files) or len(research_steps)
            phases_out.append({
                "key": "research",
                "icon": "📖",
                "label": "查资料",
                "summary": f"查阅 {rcnt} 处",
                "step_count": len(research_steps),
                "tone": "neutral",
            })
        if edit_steps:
            ecnt = len(edited_files) or len(edit_steps)
            e_err = any(s["status"] == "error" for s in edit_steps)
            phases_out.append({
                "key": "edit",
                "icon": "✏️",
                "label": "改代码",
                "summary": f"改 {ecnt} 文件",
                "step_count": len(edit_steps),
                "tone": "fail" if e_err else "blue",
            })
        if sub_steps:
            phases_out.append({
                "key": "subagent",
                "icon": "🤖",
                "label": "子代理",
                "summary": f"{len(sub_steps)} 次派发",
                "step_count": len(sub_steps),
                "tone": "blue",
            })
        if verify_steps:
            v_unres = sum(1 for s in verify_steps if s["status"] == "error")
            v_res = sum(1 for s in verify_steps if s["status"] == "resolved_err")
            v_run = any(s["status"] == "running" for s in verify_steps)
            if v_unres > 0:
                v_sum = f"{len(verify_steps)} 次 · {v_unres} 项未修"
                v_tone = "fail"
            elif v_run:
                v_sum = f"{len(verify_steps)} 次 · 执行中"
                v_tone = "blue"
            elif v_res > 0:
                v_sum = f"{len(verify_steps)} 次 · 已通过"
                v_tone = "ok"
            else:
                v_sum = f"{len(verify_steps)} 次 · 全通过"
                v_tone = "ok"
            phases_out.append({
                "key": "verify",
                "icon": "💻",
                "label": "跑测试 / 命令",
                "summary": v_sum,
                "step_count": len(verify_steps),
                "tone": v_tone,
            })
        if alert_steps:
            a_p0 = any(s.get("severity") == "P0" for s in alert_steps)
            phases_out.append({
                "key": "alert",
                "icon": "⚠️",
                "label": "提醒",
                "summary": f"{len(alert_steps)} 条",
                "step_count": len(alert_steps),
                "tone": "fail" if a_p0 else "amber",
            })

        # Compose natural plain-Chinese turn summary (`summary_zh`)
        has_running = any(s.get("status") == "running" for s in grouped_steps)
        parts: list[str] = []
        if edited_files:
            f_preview = "、".join(edited_files[:2]) + (f" 等 {len(edited_files)} 个文件" if len(edited_files) > 2 else "")
            parts.append(f"修改了 {f_preview}")
        if commands_total > 0:
            if errors_unresolved > 0 and errors_resolved > 0:
                parts.append(f"运行 {commands_total} 次命令（仍有 {errors_unresolved} 项报错未解决 · 中途试错 {errors_resolved} 次）")
            elif errors_unresolved > 0:
                parts.append(f"运行 {commands_total} 次命令（仍有 {errors_unresolved} 项报错未解决）")
            elif errors_resolved > 0:
                parts.append(f"运行 {commands_total} 次命令（中途试错 {errors_resolved} 次，最终已通过）")
            else:
                parts.append(f"运行 {commands_total} 次命令（全部通过）")
        if subagents:
            parts.append(f"派发 {len(subagents)} 个子代理")
        if not parts and read_files:
            parts.append(f"查看了 {len(read_files)} 个文件")
        if not parts and assistant_replies:
            parts.append("给出了文字分析与回复")
        if not parts:
            parts.append("正在处理本轮对话" if is_latest else "本轮无工具改动")
        if has_running:
            summary_zh = "正在执行 · " + " · ".join(parts)
        else:
            summary_zh = " · ".join(parts)

        has_p0 = any(f["severity"] == "P0" for f in turn_findings)
        has_p1 = any(f["severity"] == "P1" for f in turn_findings)
        if has_p0:
            turn_status = "alert_p0"
            alert_badge = "严重问题"
        elif has_p1:
            turn_status = "alert_p1"
            alert_badge = f"提醒 ×{len(turn_findings)}"
        elif has_running or (is_latest and not settled and not assistant_replies):
            turn_status = "running"
            alert_badge = None
        elif errors_unresolved > 0:
            turn_status = "error"
            alert_badge = None
        else:
            turn_status = "done"
            alert_badge = None

        user_title = _clean_preview_text(user_prompt, 72) if user_prompt else (f"第 {turn_num} 轮执行")
        last_reply = assistant_replies[-1] if assistant_replies else ""
        reply_preview = _clean_preview_text(last_reply, 120) if last_reply else ""

        turns_out.append({
            "id": tid,
            "turn_index": turn_num,
            "label": f"第 {turn_num} 轮 · {user_title}",
            "user_title": user_title,
            "user_prompt": user_prompt or "（本轮由系统或工具直接触发，无显式用户首句）",
            "summary_zh": summary_zh,
            "sub": summary_zh,
            "assistant_reply": last_reply,
            "assistant_preview": reply_preview,
            "status": turn_status,
            "is_latest": is_latest,
            "alert_badge": alert_badge,
            "finding_ids": [f["finding_instance_id"] for f in turn_findings],
            "phases": phases_out,
            "stats": {
                "edited_files": edited_files[:20],
                "read_files": read_files[:20],
                "commands_total": commands_total,
                "commands_failed": commands_failed,
                "errors_unresolved": errors_unresolved,
                "errors_resolved": errors_resolved,
                "subagents": subagents[:10],
                "event_count": len(bucket),
            },
            "children": grouped_steps,
        })
    return turns_out


class GuardMonitorService:
    """Thread-safe, read-only Live Guard Monitor service backing `/api/v1/guard/*`."""

    def __init__(
        self,
        *,
        prc_home: Path | None = None,
        repo_root: Path | None = None,
        codex_dir: Path | None = None,
        claude_dir: Path | None = None,
        antigravity_dir: Path | None = None,
        dsh_dir: Path | None = None,
        gemini_dir: Path | None = None,
        pi_dir: Path | None = None,
    ) -> None:
        self._prc_home_override = prc_home
        self._repo_root_override = repo_root
        self._provider_dirs = {
            "codex": codex_dir,
            "claude_code": claude_dir,
            "antigravity": antigravity_dir,
            "dsh": dsh_dir,
            "gemini_cli": gemini_dir,
            "pi": pi_dir,
        }
        self._lock = threading.RLock()
        self._worktrees: dict[str, dict[str, Any]] = {}  # opaque worktree_id -> {path, label, branch, is_main, head_short}
        self._log_refs: dict[str, dict[str, Any]] = {}  # opaque log_ref_id -> {kind, provider, path, child_paths, allowed_root, label, project_id, size_kb, updated_at, preview}
        self._pin_index: dict[str, Path] = {}  # pin_id -> path (refreshed from ~/.prc/guards/ read-only)
        self._ephemeral_pins: dict[str, dict[str, Any]] = {}  # pin_id -> in-memory live-session watch pin (log-only cross-project)

        # Active watcher & snapshot state
        self._binding: dict[str, Any] | None = None
        self._binding_gen: int = 0
        self._snapshot_version: int = 0
        self._last_snapshot_digest: str = ""
        self._observer_state: str = "IDLE"
        self._latest_snapshot: dict[str, Any] | None = None
        self._history: list[dict[str, Any]] = []
        self._finding_state: dict[str, dict[str, Any]] = {}  # finding_key -> {seq, active, record, notified_seq}
        self._stop_event = threading.Event()
        self._git_thread: threading.Thread | None = None
        self._log_thread: threading.Thread | None = None

        # Format-specific caches
        self._prc_readers: dict[str, IncrementalPrcStreamReader] = {}
        self._native_cache: dict[str, dict[str, Any]] = {}  # log_ref_id -> {sig, events, last_rebuild_ts, source_rev}
        self._last_git_lane: dict[str, Any] = {}
        self._last_log_lane: dict[str, Any] = {}

    def _prc_home(self) -> Path:
        if self._prc_home_override is not None:
            return self._prc_home_override.expanduser()
        return default_prc_home()

    def _repo_root(self) -> Path | None:
        if self._repo_root_override is not None:
            return self._repo_root_override.expanduser().resolve()
        raw = os.environ.get("PRC_REPO_ROOT")
        if raw and raw.strip():
            return Path(raw).expanduser().resolve()
        return None

    def _load_cached_pins_ro(self) -> list[dict[str, Any]]:
        """Read-only scan of `<prc_home>/guards/<project_key>/*.json` ONLY (zero git/chat-dir calls!)."""
        guards_dir = self._prc_home() / "guards"
        pins_public: list[dict[str, Any]] = []
        new_index: dict[str, Path] = {}
        if not guards_dir.exists() or guards_dir.is_symlink() or not guards_dir.is_dir():
            with self._lock:
                self._pin_index = {}
            return []
        for p in sorted(guards_dir.rglob("*.json")):
            if p.is_symlink() or not p.is_file():
                continue
            try:
                pin = load_task_pin(p)
                pid = str(pin["pin_id"])
                new_index[pid] = p
                pm = _extract_pin_meta(pin)
                pins_public.append({
                    "pin_id": pid,
                    "project_key": pin.get("project_key"),
                    "project_label": _sanitize_public_text(pin.get("project_label") or "", 80) or None,
                    "worktree_key": pin.get("worktree_key"),
                    "goal_outcome": _sanitize_public_text(pin.get("goal_outcome") or "", 200),
                    "base_commit": pin.get("base_commit"),
                    "allowed_globs": pm["allowed_globs"],
                    "forbidden_globs": pm["forbidden_globs"],
                    "baseline_refs": pm["baseline_refs"],
                    "immutable_refs": pm["immutable_refs"],
                    "tests_preserved": pm["tests_preserved"],
                    "max_review_rounds": pm["max_review_rounds"],
                    "max_same_file_cycles": pm["max_same_file_cycles"],
                    "created_at": pin.get("created_at"),
                })
            except Exception:
                continue
        with self._lock:
            self._pin_index = new_index
            for pid, epin in self._ephemeral_pins.items():
                if pid in new_index:
                    continue
                pm = _extract_pin_meta(epin)
                pins_public.append({
                    "pin_id": pid,
                    "project_key": epin.get("project_key"),
                    "project_label": _sanitize_public_text(epin.get("project_label") or "", 80) or None,
                    "worktree_key": None,
                    "goal_outcome": _sanitize_public_text(epin.get("goal_outcome") or "", 200),
                    "base_commit": None,
                    "allowed_globs": pm["allowed_globs"],
                    "forbidden_globs": pm["forbidden_globs"],
                    "baseline_refs": pm["baseline_refs"],
                    "immutable_refs": pm["immutable_refs"],
                    "tests_preserved": pm["tests_preserved"],
                    "max_review_rounds": pm["max_review_rounds"],
                    "max_same_file_cycles": pm["max_same_file_cycles"],
                    "created_at": epin.get("created_at"),
                    "ephemeral": True,
                })
        pins_public.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
        return pins_public

    def _public_worktrees(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                {
                    "worktree_id": wid,
                    "label": info["label"],
                    "branch": info["branch"],
                    "is_main": info["is_main"],
                    "head_short": info["head_short"],
                }
                for wid, info in self._worktrees.items()
            ]

    def _public_logs(self) -> list[dict[str, Any]]:
        now_ts = time.time()
        with self._lock:
            items = list(self._log_refs.items())
        items.sort(key=lambda kv: float(kv[1].get("mtime_epoch") or 0.0), reverse=True)
        out: list[dict[str, Any]] = []
        for lid, info in items:
            mt = float(info.get("mtime_epoch") or 0.0)
            ago_sec = max(0, int(now_ts - mt)) if mt > 0 else None
            out.append({
                "log_ref_id": lid,
                "log_source_kind": info["kind"],
                "provider": info["provider"],
                "label": info["label"],
                "project_id": info.get("project_id"),
                "project_key": info.get("project_key"),
                "size_kb": info.get("size_kb", 0),
                "updated_at": info.get("updated_at"),
                "updated_ago_sec": ago_sec,
                "is_recently_active": bool(ago_sec is not None and ago_sec <= 900),
                "preview": info.get("preview", ""),
            })
        return out

    def get_status(self) -> dict[str, Any]:
        """GET /api/v1/guard/status — strictly zero passive git or chat-dir scanning!"""
        pins = self._load_cached_pins_ro()
        with self._lock:
            snap = dict(self._latest_snapshot) if isinstance(self._latest_snapshot, dict) else None
            return {
                "ok": True,
                "repo_configured": self._repo_root() is not None,
                "pins": pins,
                "worktrees": self._public_worktrees(),
                "logs": self._public_logs(),
                "observer_state": self._observer_state,
                "snapshot_version": self._snapshot_version,
                "snapshot": snap,
                "recent_history": list(self._history[-_MAX_SNAPSHOT_HISTORY:]),
            }

    def list_worktrees(self) -> list[dict[str, Any]]:
        """POST /api/v1/guard/worktrees — explicit read-only `git worktree list --porcelain`."""
        repo = self._repo_root()
        if repo is None or not repo.exists():
            raise ValueError("REPO_ROOT_NOT_CONFIGURED")
        rc, out = _run_git_ro(repo, ["worktree", "list", "--porcelain"])
        parsed: list[dict[str, Any]] = []
        if rc == 0 and out.strip():
            cur: dict[str, Any] = {}
            for line in out.splitlines() + [""]:
                ln = line.strip()
                if not ln:
                    if cur.get("path"):
                        parsed.append(cur)
                    cur = {}
                    continue
                if ln.startswith("worktree "):
                    cur["path"] = Path(ln[len("worktree ") :].strip()).resolve()
                elif ln.startswith("HEAD "):
                    cur["head"] = ln[len("HEAD ") :].strip()
                elif ln.startswith("branch "):
                    cur["branch"] = ln[len("branch ") :].strip().removeprefix("refs/heads/")
                elif ln == "detached":
                    cur["branch"] = "(detached)"
        if not parsed:
            parsed = [{"path": repo, "head": "", "branch": "main"}]

        new_map: dict[str, dict[str, Any]] = {}
        for idx, item in enumerate(parsed):
            wp: Path = item["path"]
            wid = "wt_" + hashlib.sha256(str(wp).encode("utf-8")).hexdigest()[:12]
            new_map[wid] = {
                "path": wp,
                "label": _sanitize_public_text(wp.name or f"worktree_{idx}", 64),
                "branch": _sanitize_public_text(item.get("branch") or "HEAD", 64),
                "is_main": idx == 0,
                "head_short": str(item.get("head") or "")[:7],
            }
        with self._lock:
            self._worktrees = new_map
        return self._public_worktrees()

    def discover_logs(self, *, days: int = 7) -> list[dict[str, Any]]:
        """POST /api/v1/guard/discover-logs — explicit opt-in union of native candidates & live Pi `prc.events.v1` runs."""
        days_clamped = max(1, min(7, int(days)))
        new_refs: dict[str, dict[str, Any]] = {}

        # 1) Registered live Pi `prc.events.v1` streams from PrcRegistry (zero modification to registry!)
        try:
            reg = PrcRegistry(prc_home=self._prc_home())
            for item in reg.list_sources(include_local_paths=True):
                ev_path_str = item.get("events_path")
                if not isinstance(ev_path_str, str) or not ev_path_str:
                    continue
                ev_p = Path(ev_path_str)
                if ev_p.is_symlink() or not ev_p.is_file():
                    continue
                if item.get("ingest_mode") == "live_extension" or item.get("provider") == "pi":
                    lid = "live_" + hashlib.sha256(str(item.get("source_id") or ev_path_str).encode("utf-8")).hexdigest()[:12]
                    st_ev = os.lstat(ev_p)
                    size_kb = max(1, int(st_ev.st_size // 1024))
                    new_refs[lid] = {
                        "kind": "live_pi_run",
                        "provider": "prc_events",
                        "path": ev_p.resolve(),
                        "child_paths": [],
                        "allowed_root": reg.runs_dir.resolve(),
                        "label": _sanitize_public_text(f"Pi 实时流 · {item.get('project_id') or item.get('run_id')}", 80),
                        "project_id": _sanitize_public_text(item.get("project_id") or "", 64) or None,
                        "project_key": item.get("project_key"),
                        "size_kb": size_kb,
                        "updated_at": item.get("updated_at"),
                        "mtime_epoch": float(st_ev.st_mtime),
                        "preview": "prc.events.v1 实时增量流",
                    }
        except Exception:
            pass

        # 2) Native 6-provider discovery candidates (opt-in explicit call!)
        try:
            cands, imap = discover_recent_sessions(
                days=days_clamped,
                codex_dir=self._provider_dirs["codex"],
                claude_dir=self._provider_dirs["claude_code"],
                antigravity_dir=self._provider_dirs["antigravity"],
                dsh_dir=self._provider_dirs["dsh"],
                gemini_dir=self._provider_dirs["gemini_cli"],
                pi_dir=self._provider_dirs["pi"],
                prc_home=self._prc_home(),
            )
            for c in cands[:40]:
                cid = str(c.get("candidate_id") or "")
                entry = imap.get(cid)
                if not cid or not isinstance(entry, dict):
                    continue
                lid = f"nat_{cid}"
                rpath = Path(entry["root_path"]).resolve()
                try:
                    mt_ep = float(os.lstat(rpath).st_mtime)
                except OSError:
                    mt_ep = 0.0
                new_refs[lid] = {
                    "kind": "native_candidate",
                    "provider": str(entry.get("provider") or c.get("provider") or "unknown"),
                    "path": rpath,
                    "child_paths": [Path(x).resolve() for x in (entry.get("child_paths") or [])],
                    "allowed_root": Path(entry["allowed_root"]).resolve(),
                    "label": _sanitize_public_text(f"{c.get('provider')} · {c.get('project_id') or '未归属项目'}", 80),
                    "project_id": _sanitize_public_text(c.get("project_id") or "", 64) or None,
                    "project_key": c.get("project_key"),
                    "size_kb": int(c.get("total_size_kb") or 0),
                    "updated_at": c.get("updated_at"),
                    "mtime_epoch": mt_ep,
                    "preview": _clean_preview_text(c.get("title_preview") or "", 110),
                }
        except Exception:
            pass

        with self._lock:
            self._log_refs = new_refs
        return self._public_logs()

    def _resolve_worktree_path(self, worktree_id: str | None) -> tuple[str, Path]:
        with self._lock:
            if worktree_id and worktree_id in self._worktrees:
                return worktree_id, self._worktrees[worktree_id]["path"]
        if worktree_id:
            # Refresh once explicitly if worktree list wasn't populated yet
            self.list_worktrees()
            with self._lock:
                if worktree_id in self._worktrees:
                    return worktree_id, self._worktrees[worktree_id]["path"]
            raise KeyError("WORKTREE_NOT_FOUND")
        repo = self._repo_root()
        if repo is None or not repo.exists():
            raise ValueError("REPO_ROOT_NOT_CONFIGURED")
        self.list_worktrees()
        with self._lock:
            for wid, info in self._worktrees.items():
                if info["path"] == repo or info["is_main"]:
                    return wid, info["path"]
        wid = "wt_" + hashlib.sha256(str(repo).encode("utf-8")).hexdigest()[:12]
        return wid, repo

    def create_pin(self, payload: dict[str, Any]) -> dict[str, Any]:
        """POST /api/v1/guard/pins — fail-closed baseline pinning + O_EXCL concurrent-safe save."""
        pin_id = str(payload.get("pin_id") or "").strip()
        outcome = str(payload.get("goal_outcome") or "").strip()
        wt_id = str(payload.get("worktree_id") or "").strip() or None
        _, wt_path = self._resolve_worktree_path(wt_id)

        def _parse_list(val: Any) -> list[str]:
            if isinstance(val, list):
                return [str(x).strip() for x in val if isinstance(x, str) and str(x).strip()]
            if isinstance(val, str):
                return [x.strip() for x in re.split(r"[,\n]+", val) if x.strip()]
            return []

        pin = create_task_pin(
            repo_root=wt_path,
            pin_id=pin_id,
            goal_outcome=outcome,
            baseline_refs=_parse_list(payload.get("baseline_refs")),
            immutable_refs=_parse_list(payload.get("immutable_refs")),
            allowed_globs=_parse_list(payload.get("allowed_globs")),
            forbidden_globs=_parse_list(payload.get("forbidden_globs")),
            tests_preserved=bool(payload.get("tests_preserved", True)),
            max_review_rounds=int(payload.get("max_review_rounds") or 2),
            max_same_file_cycles=int(payload.get("max_same_file_cycles") or 3),
            prc_home=self._prc_home(),
        )
        saved_path = save_task_pin(pin, prc_home=self._prc_home(), exclusive=True)
        with self._lock:
            self._pin_index[pin["pin_id"]] = saved_path
        pins = self._load_cached_pins_ro()
        pub_pin = next((p for p in pins if p["pin_id"] == pin["pin_id"]), None)
        return {"ok": True, "pin": pub_pin, "pins": pins}

    def _load_pin_by_id(self, pin_id: str) -> tuple[dict[str, Any], str]:
        with self._lock:
            epin = self._ephemeral_pins.get(pin_id)
            if isinstance(epin, dict):
                return dict(epin), hashlib.sha256(json.dumps(epin, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
            p = self._pin_index.get(pin_id)
        if p is None or not p.exists():
            self._load_cached_pins_ro()
            with self._lock:
                p = self._pin_index.get(pin_id)
        if p is None or not p.exists():
            raise KeyError("PIN_NOT_FOUND")
        pin = load_task_pin(p)
        return pin, sha256_file(p)

    def _evaluate_git_lane(
        self,
        *,
        wt_path: Path | None,
        pin: dict[str, Any],
        initial_dirty: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        """Run read-only Git fence & classify pre-existing vs new dirty files (or honest NOT_BOUND for log-only watch)."""
        now_iso = utc_now_iso()
        pm = _extract_pin_meta(pin)
        imm_total_init = len(pm["immutable_refs"])
        if wt_path is None:
            return {
                "git_cov": "NOT_BOUND",
                "base_commit_fallback": False,
                "checked_immutable_count": 0,
                "total_immutable_count": 0,
                "skipped_diff_files_count": 0,
                "initial_dirty": [],
                "changed_files": [],
                "findings": [],
                "checked_at": now_iso,
            }
        cur_dirty, git_ok = _capture_dirty_snapshot(wt_path)
        if not git_ok:
            return {
                "git_cov": "UNAVAILABLE",
                "base_commit_fallback": False,
                "checked_immutable_count": 0,
                "total_immutable_count": imm_total_init,
                "skipped_diff_files_count": 0,
                "initial_dirty": [],
                "changed_files": [],
                "findings": [],
                "checked_at": now_iso,
            }

        try:
            raw_findings = check_git_fence(wt_path, pin, prc_home=self._prc_home())
        except Exception as exc:
            return {
                "git_cov": "UNAVAILABLE",
                "error": _sanitize_public_text(type(exc).__name__, 64),
                "base_commit_fallback": False,
                "checked_immutable_count": 0,
                "total_immutable_count": imm_total_init,
                "skipped_diff_files_count": 0,
                "initial_dirty": [],
                "changed_files": [],
                "findings": [],
                "checked_at": now_iso,
            }

        imm_total = imm_total_init
        imm_failed = sum(1 for f in raw_findings if f.get("code") == "IMMUTABLE_BASELINE_CHANGED")
        base_commit = pin.get("base_commit")
        base_fallback = False
        if base_commit:
            rc_bc, _ = _run_git_ro(wt_path, ["cat-file", "-e", f"{base_commit}^{{commit}}"])
            base_fallback = rc_bc != 0
        else:
            base_fallback = True

        init_list: list[dict[str, Any]] = []
        changed_list: list[dict[str, Any]] = []
        origin_by_path: dict[str, str] = {}
        for rel, info in sorted(initial_dirty.items()):
            cur_info = cur_dirty.get(rel)
            if cur_info is None:
                st_lbl = "PRE_EXISTING_CLEANED"
            elif info.get("sha256") is None or cur_info.get("sha256") is None:
                st_lbl = "PRE_EXISTING_UNCHANGED"
            elif cur_info.get("sha256") == info.get("sha256"):
                st_lbl = "PRE_EXISTING_UNCHANGED"
            else:
                st_lbl = "PRE_EXISTING_MODIFIED"
            origin_by_path[rel] = st_lbl
            init_list.append({"path": rel, "state": st_lbl, "sha": info.get("sha256") or "unhashed"})

        for rel, info in sorted(cur_dirty.items()):
            if rel not in initial_dirty:
                origin_by_path[rel] = "NEW_SINCE_ATTACH"
                changed_list.append({"path": rel, "state": "NEW_SINCE_ATTACH"})
            elif origin_by_path.get(rel) == "PRE_EXISTING_MODIFIED":
                changed_list.append({"path": rel, "state": "PRE_EXISTING_MODIFIED"})

        enriched_findings: list[dict[str, Any]] = []
        for f in raw_findings:
            fc = dict(f)
            fp = str(fc.get("file_path") or "")
            fc["file_origin"] = origin_by_path.get(fp, "NEW_SINCE_ATTACH") if fp else None
            fc["can_safe_checkout"] = _can_safe_checkout_literal(wt_path, base_commit, fp, base_fallback) if fp else False
            if fp and fc["can_safe_checkout"] and base_commit:
                qspec = shlex.quote(f":(literal){fp}")
                fc["diff_cmd"] = f"git diff {base_commit} -- {qspec}"
                fc["restore_cmd"] = f"git checkout {base_commit} -- {qspec}"
            elif fp and _is_safe_literal_rel_path(fp) and base_commit and not base_fallback:
                qspec = shlex.quote(f":(literal){fp}")
                fc["diff_cmd"] = f"git diff {base_commit} -- {qspec}"
                fc["restore_cmd"] = None
            enriched_findings.append(fc)

        return {
            "git_cov": "DEGRADED" if base_fallback else "AVAILABLE",
            "base_commit_fallback": base_fallback,
            "checked_immutable_count": max(0, imm_total - imm_failed),
            "total_immutable_count": imm_total,
            "skipped_diff_files_count": 0,
            "initial_dirty": init_list[:60],
            "changed_files": changed_list[:60],
            "findings": enriched_findings,
            "checked_at": now_iso,
        }

    def _evaluate_log_lane(
        self,
        *,
        log_ref_id: str | None,
        pin: dict[str, Any],
        wt_path: Path | None,
        expected_sig: tuple[int, int, str] | None,
        is_manual: bool,
    ) -> dict[str, Any]:
        """Evaluate bound log via format-specific caching (`prc.events.v1` incremental vs native stat+cooldown)."""
        now_iso = utc_now_iso()
        if not log_ref_id:
            return {
                "log_cov": "NOT_ATTACHED",
                "corr": "NOT_ATTACHED",
                "exec_ev": "NONE",
                "log_label": None,
                "log_error_note": None,
                "events": [],
                "findings": [],
                "source_rev": "none",
                "checked_at": now_iso,
            }

        with self._lock:
            ref = self._log_refs.get(log_ref_id)
        if not isinstance(ref, dict):
            return {
                "log_cov": "UNAVAILABLE",
                "corr": "NOT_ATTACHED",
                "exec_ev": "NONE",
                "log_label": None,
                "log_error_note": "所选日志引用已过期或不存在，请重新显式选择日志。",
                "events": [],
                "findings": [],
                "source_rev": "missing",
                "checked_at": now_iso,
            }

        log_path: Path = ref["path"]
        kind = str(ref.get("kind") or "native_candidate")
        prov = str(ref.get("provider") or "auto")
        sig = _stat_sig(log_path)
        if sig is None:
            return {
                "log_cov": "UNAVAILABLE",
                "corr": "NOT_ATTACHED",
                "exec_ev": "NONE",
                "log_label": ref.get("label"),
                "log_error_note": "原绑定日志文件不可用或已删除，已降级为仅 Git 护栏独立持续发布（不会自动切换至其他日志）。",
                "events": [],
                "findings": [],
                "source_rev": "unavailable",
                "checked_at": now_iso,
            }

        ino, dev, size, mtime_ns, head_sha = sig
        if expected_sig is not None:
            exp_ino, exp_dev, exp_head_len, exp_head = expected_sig
            prefix_mismatch = False
            if ino != exp_ino or dev != exp_dev or size < exp_head_len:
                prefix_mismatch = True
            elif exp_head_len >= _HEAD_HASH_BYTES:
                prefix_mismatch = head_sha != exp_head
            elif exp_head_len > 0:
                try:
                    cur_prefix_sha = _sha256_head(log_path, nbytes=exp_head_len)
                    prefix_mismatch = cur_prefix_sha != exp_head
                except OSError:
                    prefix_mismatch = True
            if prefix_mismatch:
                return {
                    "log_cov": "UNAVAILABLE",
                    "corr": "NOT_ATTACHED",
                    "exec_ev": "NONE",
                    "log_label": ref.get("label"),
                    "log_error_note": "原绑定日志文件被替换或清空，请重新选择正在运行的任务。",
                    "events": [],
                    "findings": [],
                    "source_rev": "drifted",
                    "checked_at": now_iso,
                }

        events: list[dict[str, Any]] = []
        log_cov = "AVAILABLE"
        log_err_note: str | None = None
        source_rev = f"rev_{size}_{mtime_ns % 100000}"

        if kind == "live_pi_run" or prov == "prc_events":
            with self._lock:
                reader = self._prc_readers.get(log_ref_id)
                if reader is None or reader.path != log_path:
                    reader = IncrementalPrcStreamReader(log_path)
                    self._prc_readers[log_ref_id] = reader
            events, log_cov, err_code = reader.poll(allow_reset_on_rotation=is_manual)
            if err_code:
                log_err_note = f"实时流校验异常（{err_code}），已降级为仅 Git 护栏。"
        else:
            # Native 6 formats: stat-gated cache (0 bytes read when unchanged!) + adaptive fast cooldown
            with self._lock:
                cached = self._native_cache.get(log_ref_id)
            now_mono = time.monotonic()
            cooldown_s = _NATIVE_HUGE_REBUILD_COOLDOWN_S if size > _NATIVE_HUGE_FILE_BYTES else _NATIVE_REBUILD_COOLDOWN_S
            if cached and cached.get("sig") == sig:
                events = list(cached["events"])
                source_rev = str(cached["source_rev"])
            elif cached and (not is_manual) and (now_mono - float(cached.get("last_rebuild_ts", 0.0))) < cooldown_s:
                events = list(cached["events"])
                source_rev = str(cached["source_rev"])
                log_cov = "STALE"
            else:
                try:
                    with scoped_prc_home(self._prc_home()):
                        events = load_canonical_events(log_path, provider=prov)
                    with self._lock:
                        self._native_cache[log_ref_id] = {
                            "sig": sig,
                            "events": events,
                            "last_rebuild_ts": now_mono,
                            "source_rev": source_rev,
                        }
                except Exception:
                    log_cov = "UNAVAILABLE"
                    log_err_note = "原生日志解析失败，已降级为仅 Git 护栏独立持续发布。"
                    events = []

        # Honest worktree correlation check (NEVER claim VERIFIED without matching project_key + worktree proof!)
        corr = "NOT_BOUND" if wt_path is None else "UNVERIFIED"
        if wt_path is not None and log_cov in ("AVAILABLE", "PARTIAL", "STALE"):
            if kind == "live_pi_run":
                pk_wt = resolve_project_identity(raw_cwd=str(wt_path), prc_home=self._prc_home(), read_only=True).get("project_key")
                if ref.get("project_key") and ref.get("project_key") == pk_wt:
                    corr = "VERIFIED"

        raw_findings: list[dict[str, Any]] = []
        if events and log_cov in ("AVAILABLE", "PARTIAL", "STALE"):
            raw_findings = check_event_stream(events, pin)

        return {
            "log_cov": log_cov,
            "corr": corr,
            "exec_ev": _derive_execution_evidence(events, log_cov),
            "log_label": ref.get("label"),
            "log_error_note": log_err_note,
            "events": events,
            "findings": raw_findings,
            "source_rev": source_rev,
            "checked_at": now_iso,
        }

    def _can_recover_log_finding(
        self,
        prev_rec: dict[str, Any],
        events: list[dict[str, Any]],
        log_cov: str,
    ) -> bool:
        """Strict per-rule recovery semantics (Contract §3.2 — Zero False-Safe Clearance)."""
        code = str(prev_rec.get("code") or "")
        if code == "COMMAND_BOUND_SELF_REPORT_CONFLICT":
            return False  # Permanent HISTORICAL_CONFLICT_RETAINED!
        if code == "ITERATION_CYCLE_CAP_EXCEEDED":
            return False  # Sticky until VERIFIED_HUMAN reset or new binding
        if log_cov != "AVAILABLE":
            return False
        f_line = prev_rec.get("line") or 0
        if code == "STRATEGY_LOOP":
            targets = [t for t in (prev_rec.get("target_hints") or []) if isinstance(t, str) and t.strip()]
            if not targets:
                return False  # Unconfirmed target stays ACTIVE_PERSISTING!
            # Require strictly later non-conflicting success on the SAME confirmed target!
            for ev in events:
                if not isinstance(ev, dict) or ev.get("type") != "tool_end":
                    continue
                ln = get_event_line(ev) or 0
                if ln <= f_line:
                    continue
                pl = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
                is_err = pl.get("is_error")
                ec = pl.get("exit_code")
                if is_err is False and (ec is None or (isinstance(ec, int) and not isinstance(ec, bool) and ec == 0)):
                    blob = json.dumps(pl, ensure_ascii=False).lower()
                    if any(t.lower() in blob for t in targets):
                        return True
            return False
        if code in ("OPENHANDS_STUCK_REPEAT", "OPENHANDS_STUCK_ALTERNATION"):
            clean_sigs: set[str] = set()
            for ev in events:
                if not isinstance(ev, dict) or ev.get("type") != "tool_end":
                    continue
                ln = get_event_line(ev) or 0
                if ln <= f_line:
                    continue
                pl = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
                if pl.get("is_error") is False:
                    clean_sigs.add(f"{pl.get('tool_name')}::{str(pl.get('result_text') or '')[:40]}")
            return len(clean_sigs) >= 2
        return False

    def _compose_and_publish(
        self,
        *,
        binding: dict[str, Any],
        pin: dict[str, Any],
        git_lane: dict[str, Any],
        log_lane: dict[str, Any],
        notify: bool,
    ) -> dict[str, Any]:
        """Merge decoupled Git + Log lanes into one versioned, strictly redacted 4-dim snapshot."""
        with self._lock:
            bgen = int(binding["binding_gen"])
            all_raw = list(git_lane.get("findings") or []) + list(log_lane.get("findings") or [])
            events = list(log_lane.get("events") or [])
            log_cov = str(log_lane.get("log_cov") or "NOT_ATTACHED")
            git_cov = str(git_lane.get("git_cov") or "UNAVAILABLE")
            src_rev = str(log_lane.get("source_rev") or "git")

            seen_keys_now: set[str] = set()
            desktop_notified = False

            for rf in all_raw:
                code = str(rf.get("code") or "UNKNOWN")
                guardrail = _GUARDRAIL_FOR_CODE.get(code, "behavior")
                target_sig = str(rf.get("file_path") or ",".join(rf.get("target_hints") or []) or rf.get("line") or "global")
                fkey = hashlib.sha256(f"{bgen}|{code}|{target_sig}".encode("utf-8")).hexdigest()[:24]
                seen_keys_now.add(fkey)

                st_entry = self._finding_state.get(fkey)
                if st_entry is None:
                    seq = 1
                    lifecycle = "HISTORICAL_CONFLICT_RETAINED" if code == "COMMAND_BOUND_SELF_REPORT_CONFLICT" else "ACTIVE_NEW"
                    st_entry = {"seq": seq, "active": True, "notified_seq": 0}
                    self._finding_state[fkey] = st_entry
                elif not st_entry["active"]:
                    # Recurrence after recovery increments occurrence_seq -> NEVER swallowed by old dismiss!
                    st_entry["seq"] += 1
                    st_entry["active"] = True
                    lifecycle = "HISTORICAL_CONFLICT_RETAINED" if code == "COMMAND_BOUND_SELF_REPORT_CONFLICT" else "ACTIVE_NEW"
                else:
                    lifecycle = "HISTORICAL_CONFLICT_RETAINED" if code == "COMMAND_BOUND_SELF_REPORT_CONFLICT" else "ACTIVE_PERSISTING"

                inst_id = f"{fkey}#{st_entry['seq']}"
                ev_refs = _build_typed_evidence_refs(rf, events=events, source_rev=src_rev)
                summary = _sanitize_public_text(rf.get("summary_zh") or rf.get("evidence") or code, 260)
                if code == "STRATEGY_LOOP" and not (rf.get("target_hints") or []):
                    title = "护栏 3 命中 P1：连续同类失败（目标未确认）"
                else:
                    title = summary[:110]

                rec = {
                    "finding_key": fkey,
                    "finding_instance_id": inst_id,
                    "occurrence_seq": st_entry["seq"],
                    "severity": str(rf.get("severity") or "P1"),
                    "guardrail": guardrail,
                    "lifecycle": lifecycle,
                    "code": code,
                    "title": title,
                    "summary": summary,
                    "line": rf.get("line"),
                    "file_path": rf.get("file_path"),
                    "file_origin": rf.get("file_origin"),
                    "target_hints": list(rf.get("target_hints") or []),
                    "rollback_ref": rf.get("rollback_ref"),
                    "can_safe_checkout": bool(rf.get("can_safe_checkout")),
                    "diff_cmd": rf.get("diff_cmd"),
                    "restore_cmd": rf.get("restore_cmd"),
                    "evidence_refs": ev_refs,
                }
                _enrich_finding_plain_zh(rec)
                st_entry["record"] = rec

                if notify and st_entry["notified_seq"] < st_entry["seq"]:
                    if notify_macos_finding(
                        {
                            "severity": rec["severity"],
                            "code": rec["code"],
                            "summary_zh": rec["title"],
                        },
                        enabled=True,
                    ):
                        desktop_notified = True
                        st_entry["notified_seq"] = st_entry["seq"]

            # Reconcile previously active findings no longer reported
            for fkey, st_entry in list(self._finding_state.items()):
                if fkey in seen_keys_now or not st_entry.get("active"):
                    continue
                rec = st_entry["record"]
                g = rec["guardrail"]
                if g in ("baseline", "scope"):
                    if git_cov == "AVAILABLE" and int(git_lane.get("skipped_diff_files_count") or 0) == 0:
                        st_entry["active"] = False
                        rec["lifecycle"] = "RECOVERED_EVIDENCE"
                else:
                    if self._can_recover_log_finding(rec, events, log_cov):
                        st_entry["active"] = False
                        rec["lifecycle"] = "RECOVERED_EVIDENCE"

            all_findings = [e["record"] for e in self._finding_state.values() if isinstance(e.get("record"), dict)]
            all_findings.sort(key=lambda x: (0 if x["lifecycle"] != "RECOVERED_EVIDENCE" else 1, 0 if x["severity"] == "P0" else 1, -x["occurrence_seq"]))
            active_findings = [f for f in all_findings if f["lifecycle"] != "RECOVERED_EVIDENCE"]

            if any(f["severity"] == "P0" for f in active_findings):
                rule_verdict = "P0_VIOLATION"
            elif any(f["severity"] == "P1" for f in active_findings):
                rule_verdict = "P1_DRIFT"
            elif git_cov == "UNAVAILABLE" or (git_cov == "NOT_BOUND" and log_cov in ("NOT_ATTACHED", "UNAVAILABLE")):
                rule_verdict = "INDETERMINATE"
            else:
                rule_verdict = "NO_ANOMALY_OBSERVED"

            stages = _build_session_turns(events, active_findings) if log_cov in ("AVAILABLE", "PARTIAL", "STALE") else []

            log_ref_meta = self._log_refs.get(binding["log_ref_id"]) if binding.get("log_ref_id") else None
            wt_meta = self._worktrees.get(binding["worktree_id"]) if binding.get("worktree_id") else None
            task_project = _sanitize_public_text(
                (log_ref_meta.get("project_id") if isinstance(log_ref_meta, dict) else None)
                or (wt_meta.get("label") if isinstance(wt_meta, dict) else None)
                or pin.get("project_label")
                or "当前任务",
                64,
            )
            task_provider = (log_ref_meta.get("provider") if isinstance(log_ref_meta, dict) else None) or ("git" if wt_meta else None)

            snap: dict[str, Any] = {
                "schema_version": "prc.guard_monitor_snapshot.v1",
                "snapshot_version": self._snapshot_version,
                "updated_at": "",
                "task_project": task_project,
                "task_provider": task_provider,
                "worktree_label": wt_meta.get("label") if isinstance(wt_meta, dict) else None,
                "worktree_branch": wt_meta.get("branch") if isinstance(wt_meta, dict) else None,
                "turns_total": len(stages),
                "binding": {
                    "binding_id": binding["binding_id"],
                    "binding_gen": binding["binding_gen"],
                    "project_key": binding["project_key"],
                    "worktree_id": binding["worktree_id"],
                    "pin_id": binding["pin_id"],
                    "pin_sha256": binding["pin_sha256"],
                    "base_commit": binding["base_commit"],
                    "log_source_kind": binding["log_source_kind"],
                    "log_ref_id": binding["log_ref_id"],
                },
                "pin": (lambda _pm: {
                    "pin_id": pin["pin_id"],
                    "goal_outcome": _sanitize_public_text(pin.get("goal_outcome") or "", 200),
                    "base_commit": pin.get("base_commit"),
                    "allowed_globs": _pm["allowed_globs"],
                    "forbidden_globs": _pm["forbidden_globs"],
                    "immutable_refs": _pm["immutable_refs"],
                })(_extract_pin_meta(pin)),
                "observer_state": self._observer_state,
                "source_coverage": {
                    "git": git_cov,
                    "log": log_cov,
                    "log_worktree_correlation": log_lane.get("corr", "NOT_ATTACHED"),
                    "base_commit_fallback": bool(git_lane.get("base_commit_fallback")),
                    "checked_immutable_count": int(git_lane.get("checked_immutable_count") or 0),
                    "total_immutable_count": int(git_lane.get("total_immutable_count") or 0),
                    "skipped_diff_files_count": int(git_lane.get("skipped_diff_files_count") or 0),
                },
                "rule_verdict": rule_verdict,
                "execution_evidence": log_lane.get("exec_ev", "NONE"),
                "desktop_notified": desktop_notified,
                "log_label": log_lane.get("log_label"),
                "log_error_note": log_lane.get("log_error_note"),
                "initial_dirty": list(git_lane.get("initial_dirty") or []),
                "changed_files": list(git_lane.get("changed_files") or []),
                "stages": stages,
                "findings": all_findings,
            }
            snap["is_clean_healthy"] = is_clean_healthy(snap)

            # Deduplicate identical watch ticks so unchanged polls do NOT bump snapshot_version or cause UI re-renders!
            content_digest = hashlib.sha256(
                json.dumps(snap, sort_keys=True, ensure_ascii=False).encode("utf-8")
            ).hexdigest()
            if (
                isinstance(self._latest_snapshot, dict)
                and self._last_snapshot_digest == content_digest
                and not desktop_notified
            ):
                return dict(self._latest_snapshot)

            self._snapshot_version += 1
            snap["snapshot_version"] = self._snapshot_version
            snap["updated_at"] = utc_now_iso()

            # Final outbound privacy gate: zero host home paths anywhere in snapshot!
            if _find_privacy_leaks(snap):
                snap = sanitize_value(snap, SanitizeStats())

            self._last_snapshot_digest = content_digest
            self._latest_snapshot = snap
            self._history.append({
                "snapshot_version": snap["snapshot_version"],
                "updated_at": snap["updated_at"],
                "observer_state": snap["observer_state"],
                "rule_verdict": snap["rule_verdict"],
                "active_count": len(active_findings),
            })
            if len(self._history) > _MAX_SNAPSHOT_HISTORY:
                del self._history[:-_MAX_SNAPSHOT_HISTORY]
            return snap

    def _create_binding(
        self,
        *,
        pin_id: str,
        worktree_id: str | None,
        log_ref_id: str | None,
        allow_log_only: bool = False,
    ) -> tuple[dict[str, Any], dict[str, Any], Path | None]:
        pin, pin_sha = self._load_pin_by_id(pin_id)
        is_ephemeral = bool(pin.get("_ephemeral_log_only"))
        if is_ephemeral or (allow_log_only and worktree_id is None and log_ref_id):
            wid = None
            wt_path = None
            wt_fp = None
            init_dirty: dict[str, dict[str, Any]] = {}
        else:
            wid, wt_path = self._resolve_worktree_path(worktree_id)
            wt_ident = resolve_project_identity(raw_cwd=str(wt_path), prc_home=self._prc_home(), read_only=True)
            if pin.get("project_key") and wt_ident.get("project_key") != pin.get("project_key"):
                raise PermissionError("WORKTREE_PROJECT_MISMATCH")
            wt_fp = compute_worktree_fingerprint(wt_path, prc_home=self._prc_home(), read_only=True)
            init_dirty, _ = _capture_dirty_snapshot(wt_path)

        log_kind = None
        log_sig = None
        if log_ref_id:
            with self._lock:
                ref = self._log_refs.get(log_ref_id)
            if not ref:
                raise KeyError("LOG_REF_NOT_FOUND")
            log_kind = ref["kind"]
            s = _stat_sig(ref["path"])
            if s is not None:
                log_sig = (s[0], s[1], min(s[2], _HEAD_HASH_BYTES), s[4])

        with self._lock:
            self._binding_gen += 1
            bgen = self._binding_gen
            binding = {
                "binding_id": "bind_" + hashlib.sha256(f"{bgen}:{pin_id}:{wid or 'logonly'}:{time.time_ns()}".encode()).hexdigest()[:12],
                "binding_gen": bgen,
                "project_key": pin.get("project_key"),
                "worktree_id": wid,
                "worktree_real_fingerprint": wt_fp,
                "pin_id": pin_id,
                "pin_sha256": pin_sha,
                "base_commit": pin.get("base_commit"),
                "initial_dirty_snapshot": init_dirty,
                "log_source_kind": log_kind,
                "log_ref_id": log_ref_id,
                "log_expected_sig": log_sig,
                "_wt_path": wt_path,
            }
            self._binding = binding
            self._finding_state = {}
        return binding, pin, wt_path

    def quick_attach(self, payload: dict[str, Any]) -> dict[str, Any]:
        """POST /api/v1/guard/quick-attach — Zero-form 1-click direct bind to a running task or worktree."""
        log_ref_id = str(payload.get("log_ref_id") or "").strip() or None
        wt_id = str(payload.get("worktree_id") or "").strip() or None
        interval_sec = max(5, min(60, int(payload.get("interval_sec") or 5)))
        notify = bool(payload.get("notify", False))
        if not log_ref_id and not wt_id:
            raise ValueError("QUICK_ATTACH_TARGET_REQUIRED")

        ts_tag = datetime.now(timezone.utc).strftime("%H%M%S")
        rand_tag = hashlib.sha256(f"{log_ref_id}:{wt_id}:{time.time_ns()}".encode("utf-8")).hexdigest()[:4]
        pin_id = f"live_{ts_tag}_{rand_tag}"

        if log_ref_id:
            with self._lock:
                ref = self._log_refs.get(log_ref_id)
            if not isinstance(ref, dict):
                raise KeyError("LOG_REF_NOT_FOUND")
            goal = _clean_preview_text(ref.get("preview") or "", 140) or _sanitize_public_text(ref.get("label") or "实时监控运行中任务", 140)
            if len(goal) < 5:
                goal = f"监控运行中任务：{goal}"

            # Auto-pair matching local worktree if this running task belongs to the configured PRC_REPO_ROOT!
            matched_wid: str | None = None
            matched_wt_path: Path | None = None
            ref_pk = ref.get("project_key")
            if self._repo_root() is not None:
                try:
                    self.list_worktrees()
                    with self._lock:
                        wts_copy = list(self._worktrees.items())
                    for cand_wid, info in wts_copy:
                        cand_path: Path = info["path"]
                        if wt_id and cand_wid != wt_id:
                            continue
                        cand_ident = resolve_project_identity(raw_cwd=str(cand_path), prc_home=self._prc_home(), read_only=True)
                        cand_pk = cand_ident.get("project_key")
                        cand_lbl = cand_ident.get("project_label")
                        if (ref_pk and cand_pk == ref_pk) or (
                            not ref_pk
                            and ref.get("project_id")
                            and cand_lbl
                            and str(ref.get("project_id")).strip().lower() == str(cand_lbl).strip().lower()
                        ):
                            matched_wid, matched_wt_path = cand_wid, cand_path
                            break
                except Exception:
                    matched_wid, matched_wt_path = None, None

            if matched_wid and matched_wt_path is not None:
                imm_refs = ["AGENTS.md"] if (matched_wt_path / "AGENTS.md").is_file() and not (matched_wt_path / "AGENTS.md").is_symlink() else []
                pin = create_task_pin(
                    repo_root=matched_wt_path,
                    pin_id=pin_id,
                    goal_outcome=goal,
                    immutable_refs=imm_refs,
                    tests_preserved=True,
                    max_review_rounds=2,
                    max_same_file_cycles=3,
                    prc_home=self._prc_home(),
                )
                saved = save_task_pin(pin, prc_home=self._prc_home(), exclusive=True)
                with self._lock:
                    self._pin_index[pin_id] = saved
                snap = self.start_watch({
                    "pin_id": pin_id,
                    "worktree_id": matched_wid,
                    "log_ref_id": log_ref_id,
                    "interval_sec": interval_sec,
                    "notify": notify,
                })
                return {
                    "ok": True,
                    "mode": "hybrid_git_and_log",
                    "pin_id": pin_id,
                    "worktree_id": matched_wid,
                    "log_ref_id": log_ref_id,
                    "pins": self._load_cached_pins_ro(),
                    "snapshot": snap,
                }

            # Cross-project or repo-less running task -> honest Log-Only Live Watch (zero friction, zero false-green!)
            epin = {
                "schema_version": "prc.guard_pin.v1",
                "pin_id": pin_id,
                "created_at": utc_now_iso(),
                "approval_status": "DRAFT",
                "project_key": ref_pk or "UNSCOPED",
                "project_label": ref.get("project_id") or "运行中会话",
                "base_commit": None,
                "goal_outcome": goal,
                "baseline_refs": [],
                "scope_fence": {
                    "allowed_globs": [],
                    "forbidden_globs": [],
                    "tests_preserved": True,
                    "test_globs": ["tests/**"],
                },
                "cycle_cap": {
                    "max_review_rounds": 2,
                    "max_same_file_cycles": 3,
                    "ping_pong_threshold": 6,
                },
                "_ephemeral_log_only": True,
            }
            with self._lock:
                self._ephemeral_pins[pin_id] = epin
            snap = self.start_watch({
                "pin_id": pin_id,
                "worktree_id": None,
                "log_ref_id": log_ref_id,
                "interval_sec": interval_sec,
                "notify": notify,
            })
            return {
                "ok": True,
                "mode": "log_only_live",
                "pin_id": pin_id,
                "worktree_id": None,
                "log_ref_id": log_ref_id,
                "pins": self._load_cached_pins_ro(),
                "snapshot": snap,
            }

        # Worktree-only 1-click quick watch (zero form fields!)
        wid, wt_path = self._resolve_worktree_path(wt_id)
        with self._lock:
            wt_info = self._worktrees.get(wid) or {}
        wt_lbl = wt_info.get("label") or wt_path.name
        wt_br = wt_info.get("branch") or "HEAD"
        imm_refs = ["AGENTS.md"] if (wt_path / "AGENTS.md").is_file() and not (wt_path / "AGENTS.md").is_symlink() else []
        pin = create_task_pin(
            repo_root=wt_path,
            pin_id=pin_id,
            goal_outcome=f"实时监控工作树 {wt_lbl} ({wt_br})",
            immutable_refs=imm_refs,
            tests_preserved=True,
            max_review_rounds=2,
            max_same_file_cycles=3,
            prc_home=self._prc_home(),
        )
        saved = save_task_pin(pin, prc_home=self._prc_home(), exclusive=True)
        with self._lock:
            self._pin_index[pin_id] = saved
        snap = self.start_watch({
            "pin_id": pin_id,
            "worktree_id": wid,
            "log_ref_id": None,
            "interval_sec": interval_sec,
            "notify": notify,
        })
        return {
            "ok": True,
            "mode": "git_only_live",
            "pin_id": pin_id,
            "worktree_id": wid,
            "log_ref_id": None,
            "pins": self._load_cached_pins_ro(),
            "snapshot": snap,
        }

    def run_check(self, payload: dict[str, Any]) -> dict[str, Any]:
        """POST /api/v1/guard/check — explicit locked Git + optional Log check."""
        pin_id = str(payload.get("pin_id") or "").strip()
        if not pin_id:
            raise ValueError("PIN_ID_REQUIRED")
        wt_id = str(payload.get("worktree_id") or "").strip() or None
        log_ref_id = str(payload.get("log_ref_id") or "").strip() or None
        notify = bool(payload.get("notify", False))

        with self._lock:
            same_binding = (
                self._binding is not None
                and self._binding["pin_id"] == pin_id
                and (wt_id is None or self._binding["worktree_id"] == wt_id)
                and self._binding["log_ref_id"] == log_ref_id
            )
            if same_binding and self._binding is not None:
                binding = self._binding
                pin, cur_sha = self._load_pin_by_id(pin_id)
                if cur_sha != binding["pin_sha256"]:
                    binding, pin, wt_path = self._create_binding(pin_id=pin_id, worktree_id=wt_id, log_ref_id=log_ref_id)
                else:
                    wt_path = binding["_wt_path"]
            else:
                binding, pin, wt_path = self._create_binding(pin_id=pin_id, worktree_id=wt_id, log_ref_id=log_ref_id)
            prev_obs = self._observer_state
            if prev_obs == "IDLE":
                self._observer_state = "CHECKING"

        git_lane = self._evaluate_git_lane(wt_path=wt_path, pin=pin, initial_dirty=binding["initial_dirty_snapshot"])
        log_lane = self._evaluate_log_lane(
            log_ref_id=binding["log_ref_id"],
            pin=pin,
            wt_path=wt_path,
            expected_sig=binding["log_expected_sig"],
            is_manual=True,
        )
        with self._lock:
            self._last_git_lane = git_lane
            self._last_log_lane = log_lane
            if self._observer_state == "CHECKING":
                self._observer_state = "IDLE"
        return self._compose_and_publish(binding=binding, pin=pin, git_lane=git_lane, log_lane=log_lane, notify=notify)

    def start_watch(self, payload: dict[str, Any]) -> dict[str, Any]:
        """POST /api/v1/guard/watch {action: 'start'} — decoupled Git + Log background watcher."""
        pin_id = str(payload.get("pin_id") or "").strip()
        if not pin_id:
            raise ValueError("PIN_ID_REQUIRED")
        wt_id = str(payload.get("worktree_id") or "").strip() or None
        log_ref_id = str(payload.get("log_ref_id") or "").strip() or None
        interval_sec = max(5, min(60, int(payload.get("interval_sec") or 5)))
        notify = bool(payload.get("notify", True))

        self.stop_watch(silent=True)
        binding, pin, wt_path = self._create_binding(pin_id=pin_id, worktree_id=wt_id, log_ref_id=log_ref_id)
        with self._lock:
            self._stop_event = threading.Event()
            self._observer_state = "WATCHING"
            stop_ev = self._stop_event
            my_gen = int(binding["binding_gen"])

        # Immediate synchronous Git + Log first sample so UI sees live state right away!
        git_lane = self._evaluate_git_lane(wt_path=wt_path, pin=pin, initial_dirty=binding["initial_dirty_snapshot"])
        log_lane = self._evaluate_log_lane(
            log_ref_id=binding["log_ref_id"],
            pin=pin,
            wt_path=wt_path,
            expected_sig=binding["log_expected_sig"],
            is_manual=True,
        )
        with self._lock:
            self._last_git_lane = git_lane
            self._last_log_lane = log_lane
        snap = self._compose_and_publish(binding=binding, pin=pin, git_lane=git_lane, log_lane=log_lane, notify=notify)

        def _git_worker() -> None:
            while not stop_ev.wait(timeout=float(interval_sec)):
                with self._lock:
                    if self._binding_gen != my_gen or self._observer_state != "WATCHING":
                        return
                gl = self._evaluate_git_lane(wt_path=wt_path, pin=pin, initial_dirty=binding["initial_dirty_snapshot"])
                with self._lock:
                    if self._binding_gen != my_gen or self._observer_state != "WATCHING":
                        return
                    self._last_git_lane = gl
                    ll = dict(self._last_log_lane)
                self._compose_and_publish(binding=binding, pin=pin, git_lane=gl, log_lane=ll, notify=notify)

        def _log_worker() -> None:
            if not binding["log_ref_id"]:
                return
            while not stop_ev.wait(timeout=float(interval_sec)):
                with self._lock:
                    if self._binding_gen != my_gen or self._observer_state != "WATCHING":
                        return
                ll = self._evaluate_log_lane(
                    log_ref_id=binding["log_ref_id"],
                    pin=pin,
                    wt_path=wt_path,
                    expected_sig=binding["log_expected_sig"],
                    is_manual=False,
                )
                with self._lock:
                    if self._binding_gen != my_gen or self._observer_state != "WATCHING":
                        return
                    self._last_log_lane = ll
                    gl = dict(self._last_git_lane)
                self._compose_and_publish(binding=binding, pin=pin, git_lane=gl, log_lane=ll, notify=notify)

        with self._lock:
            self._git_thread = threading.Thread(target=_git_worker, name=f"prc-guard-git-{my_gen}", daemon=True)
            self._git_thread.start()
            if binding["log_ref_id"]:
                self._log_thread = threading.Thread(target=_log_worker, name=f"prc-guard-log-{my_gen}", daemon=True)
                self._log_thread.start()
        return snap

    def stop_watch(self, *, silent: bool = False) -> dict[str, Any] | None:
        """POST /api/v1/guard/watch {action: 'stop'} — freezes last snapshot without clearing findings into green!"""
        with self._lock:
            self._stop_event.set()
            if not silent:
                self._binding_gen += 1
                self._observer_state = "STOPPED"
                if isinstance(self._latest_snapshot, dict):
                    frozen = dict(self._latest_snapshot)
                    frozen["observer_state"] = "STOPPED"
                    frozen["is_clean_healthy"] = is_clean_healthy(frozen)
                    frozen["updated_at"] = utc_now_iso()
                    self._snapshot_version += 1
                    frozen["snapshot_version"] = self._snapshot_version
                    self._latest_snapshot = frozen
                return dict(self._latest_snapshot) if isinstance(self._latest_snapshot, dict) else None
            return None

    def get_evidence(self, payload: dict[str, Any]) -> dict[str, Any]:
        """POST /api/v1/guard/evidence — bounded, redacted evidence lookup by `(binding_id, finding_instance_id)`."""
        binding_id = str(payload.get("binding_id") or "").strip()
        finding_id = str(payload.get("finding_instance_id") or "").strip()
        if not binding_id or not finding_id:
            raise ValueError("EVIDENCE_ID_REQUIRED")
        with self._lock:
            snap = self._latest_snapshot
            if not isinstance(snap, dict) or (snap.get("binding") or {}).get("binding_id") != binding_id:
                raise KeyError("BINDING_NOT_FOUND")
            matched = next((f for f in (snap.get("findings") or []) if f.get("finding_instance_id") == finding_id), None)
            if matched is None:
                raise KeyError("FINDING_NOT_FOUND")
            out = {
                "ok": True,
                "binding_id": binding_id,
                "snapshot_version": snap.get("snapshot_version"),
                "finding": matched,
                "evidence_refs": list(matched.get("evidence_refs") or []),
            }
            if _find_privacy_leaks(out):
                out = sanitize_value(out, SanitizeStats())
            return out
