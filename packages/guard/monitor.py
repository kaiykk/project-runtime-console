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
_NATIVE_REBUILD_COOLDOWN_S = 15.0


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


def _clean_preview_text(raw: Any, max_len: int = 110) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return ""
    txt = re.sub(r"</?USER_REQUEST>", " ", raw, flags=re.IGNORECASE)
    txt = re.sub(r"\s+", " ", txt).strip()
    return _sanitize_public_text(txt, max_len)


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


def _build_derived_stages(events: list[dict[str, Any]], active_findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Derive bounded upper-flow stage cards strictly from `project_work(events)` (zero fabrication)."""
    if not events:
        return []
    wp = project_work(events)
    raw_stages = list(wp.get("stages") or [])[:7]
    finding_by_line: dict[int, dict[str, Any]] = {}
    for f in active_findings:
        ln = f.get("line")
        if isinstance(ln, int) and ln not in finding_by_line:
            finding_by_line[ln] = f

    stages_out: list[dict[str, Any]] = []
    for idx, st in enumerate(raw_stages, 1):
        sid = f"stage_{idx}"
        label = _sanitize_public_text(st.get("label") or st.get("title") or f"阶段 {idx}", 64)
        ev_cnt = int(st.get("event_count") or 0)
        err_cnt = int(st.get("error_count") or 0)
        line_start = st.get("start_line")
        line_end = st.get("end_line")

        children: list[dict[str, Any]] = []
        stage_alert: str | None = None
        for ev in events:
            if not isinstance(ev, dict):
                continue
            ln = get_event_line(ev)
            if isinstance(line_start, int) and isinstance(line_end, int) and isinstance(ln, int):
                if not (line_start <= ln <= line_end):
                    continue
            elif len(raw_stages) > 1:
                continue
            et = str(ev.get("type") or "")
            if et not in ("tool_end", "subagent_dispatch", "assistant_message"):
                continue
            pl = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
            ident = ev.get("identity") if isinstance(ev.get("identity"), dict) else {}
            aid = str(ident.get("agent_id") or "root")
            matched_f = finding_by_line.get(ln) if isinstance(ln, int) else None
            if matched_f is not None:
                stage_alert = stage_alert or f"{matched_f['severity']} {matched_f['code']}"
            if et == "tool_end":
                tname = _sanitize_public_text(pl.get("tool_name") or "tool", 40)
                ec = pl.get("exit_code")
                is_err = pl.get("is_error")
                ec_lbl = f"OBSERVED_EXIT_CODE={ec}" if isinstance(ec, int) and not isinstance(ec, bool) else f"DERIVED_EXIT_CODE={'1' if is_err else '0'}"
                txt = f"{tname} ({aid})"
                meta = f"L{ln} · {ec_lbl}" if ln else ec_lbl
            elif et == "subagent_dispatch":
                lin = ev.get("lineage") if isinstance(ev.get("lineage"), dict) else {}
                ls = str(lin.get("link_strength") or "UNCLASSIFIED")
                child_a = _sanitize_public_text(lin.get("child_agent_id") or pl.get("subagent_id") or "subagent", 40)
                txt = f"子代理 ({ls}) {child_a}"
                meta = f"L{ln} · subagent_dispatch" if ln else "subagent_dispatch"
            else:
                if matched_f is None:
                    continue
                txt = f"assistant_message: {_sanitize_public_text(pl.get('text') or '', 48)}"
                meta = f"L{ln} · {matched_f['severity']} {matched_f['code']}" if ln else matched_f["code"]
            children.append({
                "id": f"ev_{sid}_{ev.get('event_id') or len(children)}",
                "text": txt,
                "meta": meta,
                "severity": matched_f["severity"] if matched_f else None,
                "finding_instance_id": matched_f["finding_instance_id"] if matched_f else None,
            })
            if len(children) >= 12:
                break

        stages_out.append({
            "id": sid,
            "label": f"阶段 {idx} · {label}",
            "badge": "DERIVED",
            "sub": f"已观测 {ev_cnt} 事件 · {err_cnt} 错误",
            "alert_badge": stage_alert,
            "children": children,
        })
    return stages_out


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
            exp_ino, exp_dev, exp_head = expected_sig
            if ino != exp_ino or dev != exp_dev or (size >= _HEAD_HASH_BYTES and head_sha != exp_head):
                return {
                    "log_cov": "UNAVAILABLE",
                    "corr": "NOT_ATTACHED",
                    "exec_ev": "NONE",
                    "log_label": ref.get("label"),
                    "log_error_note": "原绑定日志 inode/指纹变更或被替换，已降级为仅 Git 护栏独立持续发布（不会自动切换至其他日志）。",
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
            # Native 6 formats: stat-gated cache (0 bytes read when unchanged!) + 15s watch cooldown
            with self._lock:
                cached = self._native_cache.get(log_ref_id)
            now_mono = time.monotonic()
            if cached and cached.get("sig") == sig:
                events = list(cached["events"])
                source_rev = str(cached["source_rev"])
            elif cached and (not is_manual) and (now_mono - float(cached.get("last_rebuild_ts", 0.0))) < _NATIVE_REBUILD_COOLDOWN_S:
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

            stages = _build_derived_stages(events, active_findings) if log_cov in ("AVAILABLE", "PARTIAL", "STALE") else []
            self._snapshot_version += 1

            snap: dict[str, Any] = {
                "schema_version": "prc.guard_monitor_snapshot.v1",
                "snapshot_version": self._snapshot_version,
                "updated_at": utc_now_iso(),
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

            # Final outbound privacy gate: zero host home paths anywhere in snapshot!
            if _find_privacy_leaks(snap):
                snap = sanitize_value(snap, SanitizeStats())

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
                log_sig = (s[0], s[1], s[4])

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
