#!/usr/bin/env python3
"""PRC Opt-In Multi-Agent Local Session Discovery, Format Auto-Detection & Selective Bundle CLI.

Supported Mainstream Agent Tools (6 Local Discovery Providers + TraceVista Import):
- Codex CLI / Desktop (`~/.codex/sessions/**/*.jsonl`, auto-bundles `parent_thread_id` child rollouts)
- Claude Code (`~/.claude/projects/**/*.jsonl`, auto-bundles `<stem>/subagents/*.jsonl`)
- Antigravity / Orca (`~/Library/Application Support/orca/agy-sessions/**/transcript.jsonl`)
- DeepSeek Harness / DSH (`~/.dsh/sessions/**/session*.jsonl.zstd` & `*.jsonl`)
- Gemini CLI (`~/.gemini/tmp/*/chats/session-*.json`)
- Pi Coding Agent (`~/.pi/agent/sessions/**/*.jsonl`)

Privacy & Epistemic Invariants:
- Strictly opt-in: NEVER invoked on console startup or passive GET requests.
- Reads ONLY lightweight file headers/metadata within the requested `days` window (1..30).
- Public candidate DTOs scrub preview text via `sanitize_field_str` and emit ZERO host filesystem paths.
- Can be invoked directly by any host Agent via CLI subcommands:
    python3 apps/console/discovery.py discover --days 7 [--json]
    python3 apps/console/discovery.py import --ids <cand_1,cand_2>
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from packages.importers.canonical import (  # noqa: E402
    SanitizeStats,
    as_clean_str,
    is_hidden_token,
    sanitize_field_str,
    sanitize_identifier,
    sanitize_project_id,
    sha256_file,
)
from packages.importers.claude_code import import_claude_code  # noqa: E402
from packages.importers.codex import import_codex  # noqa: E402
from packages.importers.multi_agent import (  # noqa: E402
    import_antigravity,
    import_dsh,
    import_gemini_cli,
    import_pi_session,
    read_zstd_bytes_bounded,
)
from packages.importers.project_identity import (  # noqa: E402
    UNSCOPED_PROJECT_KEY,
    extract_candidate_workspace_paths,
    resolve_project_from_candidates,
    resolve_project_identity,
    scoped_prc_home,
)
from packages.importers.registry import PrcRegistry, sanitize_public_source  # noqa: E402

MAX_DISCOVER_FILE_BYTES = 64 * 1024 * 1024  # 64 MiB safety ceiling per discovered file
MAX_HEADER_SCAN_LINES = 80
MAX_PREVIEW_CHARS = 96
ALL_DISCOVERY_PROVIDERS = ("codex", "claude_code", "antigravity", "dsh", "gemini_cli", "pi")

_CODEX_RECORD_TYPES = frozenset({
    "session_meta",
    "response_item",
    "event_msg",
    "turn_context",
    "inter_agent_communication_metadata",
    "token_usage_record",
    "world_state",
})
_AGY_RECORD_TYPES = frozenset({"USER_INPUT", "PLANNER_RESPONSE", "GENERIC", "SYSTEM_MESSAGE"})
_DSH_RECORD_TYPES = frozenset({
    "user/message", "assistant/message", "tool/call", "tool/result",
    "turn/start", "turn/end", "session/title", "job/registered", "job/settled",
})


def default_codex_sessions_dir() -> Path:
    return Path.home() / ".codex" / "sessions"


def default_claude_projects_dir() -> Path:
    return Path.home() / ".claude" / "projects"


def default_antigravity_sessions_dir() -> Path:
    return Path.home() / "Library" / "Application Support" / "orca" / "agy-sessions"


def default_dsh_sessions_dir() -> Path:
    return Path.home() / ".dsh" / "sessions"


def default_gemini_cli_dir() -> Path:
    return Path.home() / ".gemini" / "tmp"


def default_pi_sessions_dir() -> Path:
    return Path.home() / ".pi" / "agent" / "sessions"


def detect_log_provider(content: str, filename: str = "") -> str | None:
    """Detect provider from FULL log lines (never 8KB-truncated!).

    Supports: `codex`, `claude_code`, `antigravity`, `dsh`, `gemini_cli`, `pi`, `tracevista`.
    """
    fn = (filename or "").strip().lower()
    if fn.endswith(".agent-state.json"):
        return "tracevista"

    stripped = (content or "").lstrip()
    if not stripped:
        return None

    # Check single-object JSON formats first (TraceVista vs Gemini CLI)
    if stripped.startswith("{"):
        try:
            whole = json.loads(stripped)
            if isinstance(whole, dict):
                if isinstance(whole.get("states"), list):
                    return "tracevista"
                if isinstance(whole.get("messages"), list) and (
                    isinstance(whole.get("sessionId"), str) or isinstance(whole.get("projectHash"), str)
                ):
                    return "gemini_cli"
        except Exception:
            pass

    votes: dict[str, int] = {
        "codex": 0,
        "claude_code": 0,
        "antigravity": 0,
        "dsh": 0,
        "pi": 0,
    }
    parsed = 0
    for raw_ln in content.splitlines():
        s = raw_ln.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        parsed += 1
        rt = as_clean_str(obj.get("type")) or ""

        if rt in _CODEX_RECORD_TYPES:
            votes["codex"] += 2
        if isinstance(obj.get("payload"), dict) and rt in ("session_meta", "response_item", "event_msg"):
            votes["codex"] += 2

        if isinstance(obj.get("sessionId"), str) and obj["sessionId"].strip():
            votes["claude_code"] += 2
        if rt in ("user", "assistant", "system", "progress", "file-history-snapshot") and (
            isinstance(obj.get("message"), dict) or isinstance(obj.get("uuid"), str)
        ):
            votes["claude_code"] += 2

        if rt in _AGY_RECORD_TYPES and isinstance(obj.get("source"), str) and (
            "step_index" in obj or "tool_calls" in obj or "created_at" in obj
        ):
            votes["antigravity"] += 3

        if rt in _DSH_RECORD_TYPES or (rt == "session" and "delegationDepth" in obj):
            votes["dsh"] += 3

        if (rt == "session" and "cwd" in obj and "delegationDepth" not in obj) or (
            rt == "message" and isinstance(obj.get("message"), dict) and "role" in obj["message"]
        ):
            votes["pi"] += 2

        if parsed >= 25 and max(votes.values()) >= 4:
            break

    best_prov, best_score = max(votes.items(), key=lambda kv: kv[1])
    if best_score <= 0:
        return None
    # Ensure clear winner (no tie)
    ties = [p for p, sc in votes.items() if sc == best_score]
    return best_prov if len(ties) == 1 else None


_HOME_PATH_RE = re.compile(r"(?:/" + "Users" + r"/|/home/)[^/\s\"'<>]+")


def _clean_preview(raw_text: Any) -> str:
    if not isinstance(raw_text, str) or not raw_text.strip():
        return ""
    txt = raw_text
    if "<USER_REQUEST>" in txt:
        txt = txt.split("<USER_REQUEST>", 1)[1].split("</USER_REQUEST>", 1)[0]
    handoff_marker = "Use the current user message for instructions."
    if handoff_marker in txt:
        after = txt.split(handoff_marker, 1)[1].strip()
        if after:
            txt = after
    txt = re.sub(r"</?USER_REQUEST>", " ", txt, flags=re.IGNORECASE)
    stats = SanitizeStats()
    scrubbed, _ = sanitize_field_str(txt[:2000], stats)
    if not scrubbed:
        return ""
    scrubbed = _HOME_PATH_RE.sub("~", scrubbed)
    flat = " ".join(scrubbed.split()).strip()
    if len(flat) > MAX_PREVIEW_CHARS:
        return flat[: MAX_PREVIEW_CHARS - 1].rstrip() + "…"
    return flat


def _extract_project_from_cwd(cwd_val: Any) -> str | None:
    if not isinstance(cwd_val, str) or not cwd_val.strip():
        return None
    res = resolve_project_identity(raw_cwd=cwd_val.strip())
    if not res["is_unscoped"] and res["project_label"]:
        return res["project_label"]
    parts = [p for p in cwd_val.replace("\\", "/").split("/") if p]
    if not parts:
        return None
    return sanitize_project_id(parts[-1], SanitizeStats())


def _extract_codex_header(path: Path) -> dict[str, Any] | None:
    """Read ONLY the header metadata + first user prompt of a Codex rollout JSONL."""
    try:
        st = path.stat()
        if st.st_size <= 0 or st.st_size > MAX_DISCOVER_FILE_BYTES:
            return None
    except OSError:
        return None

    session_id: str | None = None
    parent_tid: str | None = None
    agent_path: str | None = None
    project_id: str | None = None
    preview: str = ""
    ts_iso: str | None = None

    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, line in enumerate(fh):
                if idx >= MAX_HEADER_SCAN_LINES and session_id and preview:
                    break
                if idx >= 220:
                    break
                s = line.strip()
                if not s:
                    continue
                try:
                    rec = json.loads(s)
                except Exception:
                    continue
                if not isinstance(rec, dict) or is_hidden_token(rec.get("type")):
                    continue
                rt = as_clean_str(rec.get("type"))
                pl = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
                if ts_iso is None and isinstance(rec.get("timestamp"), str) and rec["timestamp"].strip():
                    ts_iso = rec["timestamp"].strip()

                if rt == "session_meta":
                    for k in ("id", "session_id"):
                        v = as_clean_str(pl.get(k))
                        if v and v.strip() and not session_id:
                            session_id = sanitize_identifier(v.strip(), SanitizeStats())
                    if not project_id:
                        project_id = _extract_project_from_cwd(pl.get("cwd"))
                    src_m = pl.get("source") if isinstance(pl.get("source"), dict) else {}
                    sub_m = src_m.get("subagent") if isinstance(src_m.get("subagent"), dict) else {}
                    ts_m = sub_m.get("thread_spawn") if isinstance(sub_m.get("thread_spawn"), dict) else {}
                    for pk in (ts_m.get("parent_thread_id"), pl.get("parent_thread_id")):
                        pv = as_clean_str(pk)
                        if pv and pv.strip() and not parent_tid:
                            parent_tid = sanitize_identifier(pv.strip(), SanitizeStats())
                    ap = as_clean_str(ts_m.get("agent_path"))
                    if ap and ap.strip() and not agent_path:
                        agent_path = sanitize_identifier(ap.strip(), SanitizeStats())
                elif not preview:
                    pt = as_clean_str(pl.get("type"))
                    if rt == "event_msg" and pt == "user_message":
                        cand = _clean_preview(pl.get("message") or pl.get("text"))
                        if cand and not cand.startswith("# ") and not cand.startswith("<"):
                            preview = cand
                    elif rt == "response_item" and pt == "message" and as_clean_str(pl.get("role")) == "user":
                        content = pl.get("content")
                        if isinstance(content, list):
                            for blk in content:
                                if isinstance(blk, dict) and as_clean_str(blk.get("type")) in ("input_text", "text"):
                                    raw_t = as_clean_str(blk.get("text")) or ""
                                    s_raw = raw_t.lstrip()
                                    if raw_t.strip() and (not s_raw.startswith("<") or s_raw.startswith("<USER_REQUEST>")) and "# AGENTS.md" not in raw_t[:120]:
                                        cand = _clean_preview(raw_t)
                                        if cand:
                                            preview = cand
                                            break
                        elif isinstance(content, str):
                            s_c = content.lstrip()
                            if (not s_c.startswith("<") or s_c.startswith("<USER_REQUEST>")) and "# AGENTS.md" not in content[:120]:
                                preview = _clean_preview(content)
    except OSError:
        return None

    mtime_iso = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    return {
        "path": path,
        "size_bytes": st.st_size,
        "mtime": st.st_mtime,
        "updated_at": mtime_iso,
        "started_at": ts_iso or mtime_iso,
        "session_id": session_id or sanitize_identifier(path.stem, SanitizeStats()) or path.stem[:32],
        "parent_thread_id": parent_tid,
        "agent_path": agent_path,
        "project_id": project_id,
        "preview": preview,
    }


def _extract_claude_header(path: Path) -> dict[str, Any] | None:
    """Read ONLY the header metadata + first human message of a Claude Code root session JSONL."""
    try:
        st = path.stat()
        if st.st_size <= 0 or st.st_size > MAX_DISCOVER_FILE_BYTES:
            return None
    except OSError:
        return None

    session_id: str | None = None
    project_id: str | None = None
    preview: str = ""
    ts_iso: str | None = None

    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, line in enumerate(fh):
                if idx >= MAX_HEADER_SCAN_LINES and session_id and preview:
                    break
                if idx >= 180:
                    break
                s = line.strip()
                if not s:
                    continue
                try:
                    rec = json.loads(s)
                except Exception:
                    continue
                if not isinstance(rec, dict) or is_hidden_token(rec.get("type")):
                    continue
                if not session_id and isinstance(rec.get("sessionId"), str) and rec["sessionId"].strip():
                    session_id = sanitize_identifier(rec["sessionId"].strip(), SanitizeStats())
                if not project_id:
                    project_id = _extract_project_from_cwd(rec.get("cwd"))
                if not ts_iso and isinstance(rec.get("timestamp"), str) and rec["timestamp"].strip():
                    ts_iso = rec["timestamp"].strip()
                if not preview and rec.get("type") == "user":
                    msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
                    content = msg.get("content")
                    if isinstance(content, str) and content.strip():
                        cand = _clean_preview(content)
                        if cand and not cand.startswith("<"):
                            preview = cand
                    elif isinstance(content, list):
                        for blk in content:
                            if isinstance(blk, dict) and blk.get("type") == "text" and isinstance(blk.get("text"), str):
                                cand = _clean_preview(blk["text"])
                                if cand and not cand.startswith("<"):
                                    preview = cand
                                    break
    except OSError:
        return None

    if not project_id:
        parent_name = path.parent.name
        leaf = parent_name.rsplit("-", 1)[-1] if "-" in parent_name else parent_name
        project_id = sanitize_project_id(leaf, SanitizeStats())

    mtime_iso = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    return {
        "path": path,
        "size_bytes": st.st_size,
        "mtime": st.st_mtime,
        "updated_at": mtime_iso,
        "started_at": ts_iso or mtime_iso,
        "session_id": session_id or sanitize_identifier(path.stem, SanitizeStats()) or path.stem[:32],
        "project_id": project_id,
        "preview": preview,
    }


def _extract_antigravity_header(path: Path) -> dict[str, Any] | None:
    """Read lightweight header + first user prompt of an Antigravity/Orca `transcript.jsonl`."""
    try:
        st = path.stat()
        if st.st_size < 120 or st.st_size > MAX_DISCOVER_FILE_BYTES:
            return None
    except OSError:
        return None

    conv_id: str | None = None
    parts = path.parts
    for idx, seg in enumerate(parts):
        if seg == ".system_generated" and idx > 0:
            conv_id = parts[idx - 1]
            break
    session_id = sanitize_identifier(conv_id or path.stem, SanitizeStats()) or path.stem[:32]
    preview = ""
    has_substantive = False
    subagent_count = 0
    cand_paths: list[str] = []

    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, line in enumerate(fh):
                if idx >= 180 and preview and has_substantive and len(cand_paths) >= 4:
                    break
                if idx >= 300:
                    break
                s = line.strip()
                if not s:
                    continue
                try:
                    rec = json.loads(s)
                except Exception:
                    continue
                if not isinstance(rec, dict):
                    continue
                rt = (as_clean_str(rec.get("type")) or "").upper()
                if rt in ("USER_INPUT", "PLANNER_RESPONSE"):
                    has_substantive = True
                if len(cand_paths) < 8 and rt in ("USER_INPUT", "SYSTEM_MESSAGE"):
                    cand_paths.extend(extract_candidate_workspace_paths(rec.get("content"), max_paths=4))
                if not preview and rt == "USER_INPUT":
                    raw_c = as_clean_str(rec.get("content")) or ""
                    # Skip saved handoff preamble if present, find the actual user line
                    if "<USER_REQUEST>" in raw_c:
                        raw_c = raw_c.split("<USER_REQUEST>", 1)[1].split("</USER_REQUEST>", 1)[0]
                    cand = _clean_preview(raw_c)
                    if cand and not cand.startswith("The saved chat history"):
                        preview = cand
                if rt == "PLANNER_RESPONSE" and isinstance(rec.get("tool_calls"), list):
                    for tc in rec["tool_calls"]:
                        if isinstance(tc, dict):
                            if len(cand_paths) < 8:
                                cand_paths.extend(extract_candidate_workspace_paths(tc.get("arguments"), max_paths=3))
                                cand_paths.extend(extract_candidate_workspace_paths(tc.get("args"), max_paths=3))
                            if tc.get("name") == "invoke_subagent":
                                subagent_count += 1
    except OSError:
        return None

    if not has_substantive:
        return None

    proj_ident = resolve_project_from_candidates(cand_paths)
    mtime_iso = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    return {
        "path": path,
        "size_bytes": st.st_size,
        "mtime": st.st_mtime,
        "updated_at": mtime_iso,
        "session_id": session_id,
        "project_id": proj_ident["project_label"],
        "project_key": proj_ident["project_key"],
        "project_source": proj_ident["project_source"],
        "preview": preview,
        "subagent_count": subagent_count,
    }


def _extract_dsh_header(path: Path) -> dict[str, Any] | None:
    """Read lightweight header + title/first user prompt of a DeepSeek Harness `.jsonl.zstd` or `.jsonl`."""
    try:
        st = path.stat()
        if st.st_size < 40 or st.st_size > MAX_DISCOVER_FILE_BYTES:
            return None
    except OSError:
        return None

    try:
        if path.suffix.lower() == ".zstd":
            # Stream-read only the first ~512 KB decompressed bytes for fast header discovery!
            raw_bytes = path.read_bytes()
            try:
                from compression import zstd as std_zstd
                with std_zstd.ZstdFile(io.BytesIO(raw_bytes), mode="rb") as zf:
                    head_bytes = zf.read(512 * 1024)
            except ImportError:
                head_bytes, _ = read_zstd_bytes_bounded(path)
                head_bytes = head_bytes[: 512 * 1024]
        else:
            with path.open("rb") as fh:
                head_bytes = fh.read(512 * 1024)
    except Exception:
        return None

    session_id: str | None = None
    project_id: str | None = None
    title = ""
    preview = ""
    has_msg = False

    for idx, line in enumerate(head_bytes.decode("utf-8", errors="replace").splitlines()):
        if idx >= 200 and session_id and (title or preview) and has_msg:
            break
        s = line.strip()
        if not s:
            continue
        try:
            rec = json.loads(s)
        except Exception:
            continue
        if not isinstance(rec, dict):
            continue
        rt = as_clean_str(rec.get("type")) or ""
        if rt == "session":
            sid = as_clean_str(rec.get("id"))
            if sid and sid.strip():
                session_id = sanitize_identifier(sid.strip(), SanitizeStats())
            project_id = _extract_project_from_cwd(rec.get("cwd"))
        elif rt == "session/title" and not title:
            d = rec.get("data") if isinstance(rec.get("data"), dict) else {}
            title = _clean_preview(d.get("title"))
        elif rt == "user/message":
            has_msg = True
            if not preview:
                d = rec.get("data") if isinstance(rec.get("data"), dict) else {}
                c = d.get("content")
                if isinstance(c, list):
                    for blk in c:
                        if not isinstance(blk, dict):
                            continue
                        if is_hidden_token(blk.get("type")) or blk.get("thought") is True:
                            continue
                        if isinstance(blk.get("text"), str) and blk["text"].strip():
                            preview = _clean_preview(blk["text"])
                            if preview:
                                break
                elif isinstance(c, str):
                    preview = _clean_preview(c)
        elif rt in ("assistant/message", "tool/call"):
            has_msg = True

    if not has_msg:
        return None

    mtime_iso = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    fallback_sid = path.parent.name if path.name.startswith("session.") else path.stem
    return {
        "path": path,
        "size_bytes": st.st_size,
        "mtime": st.st_mtime,
        "updated_at": mtime_iso,
        "session_id": session_id or sanitize_identifier(fallback_sid, SanitizeStats()) or fallback_sid[:32],
        "project_id": project_id or "dsh_workspace",
        "preview": title or preview,
    }


def _extract_gemini_cli_header(path: Path) -> dict[str, Any] | None:
    """Read metadata + first user prompt of a Gemini CLI `session-*.json`."""
    try:
        st = path.stat()
        if st.st_size < 40 or st.st_size > MAX_DISCOVER_FILE_BYTES:
            return None
        doc = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return None
    if not isinstance(doc, dict) or not isinstance(doc.get("messages"), list) or not doc["messages"]:
        return None

    session_id = sanitize_identifier(doc.get("sessionId") or path.stem, SanitizeStats()) or path.stem[:32]
    proj = "gemini_cli"
    if path.parent.name == "chats" and path.parent.parent.name:
        proj = sanitize_project_id(path.parent.parent.name, SanitizeStats()) or proj
    preview = ""
    for m in doc["messages"]:
        if not isinstance(m, dict) or is_hidden_token(m.get("type")):
            continue
        if (as_clean_str(m.get("type")) or "").lower() == "user":
            c = m.get("content")
            if isinstance(c, str):
                preview = _clean_preview(c)
            elif isinstance(c, list):
                for blk in c:
                    if not isinstance(blk, dict):
                        continue
                    if is_hidden_token(blk.get("type")) or blk.get("thought") is True:
                        continue
                    if isinstance(blk.get("text"), str) and blk["text"].strip():
                        preview = _clean_preview(blk["text"])
                        if preview:
                            break
            if preview:
                break

    mtime_iso = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    return {
        "path": path,
        "size_bytes": st.st_size,
        "mtime": st.st_mtime,
        "updated_at": mtime_iso,
        "session_id": session_id,
        "project_id": proj,
        "preview": preview,
    }


def _extract_pi_header(path: Path) -> dict[str, Any] | None:
    """Read metadata + first user prompt of a Pi Coding Agent session JSONL."""
    try:
        st = path.stat()
        if st.st_size < 40 or st.st_size > MAX_DISCOVER_FILE_BYTES:
            return None
    except OSError:
        return None

    session_id: str | None = None
    project_id: str | None = None
    preview = ""
    has_msg = False
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, line in enumerate(fh):
                if idx >= 120 and session_id and preview and has_msg:
                    break
                s = line.strip()
                if not s:
                    continue
                try:
                    rec = json.loads(s)
                except Exception:
                    continue
                if not isinstance(rec, dict):
                    continue
                rt = as_clean_str(rec.get("type")) or ""
                if rt == "session":
                    sid = as_clean_str(rec.get("id"))
                    if sid:
                        session_id = sanitize_identifier(sid, SanitizeStats())
                    project_id = _extract_project_from_cwd(rec.get("cwd"))
                elif rt == "message":
                    has_msg = True
                    msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
                    if not preview and (as_clean_str(msg.get("role")) or "").lower() == "user":
                        c = msg.get("content")
                        if isinstance(c, str):
                            preview = _clean_preview(c)
                        elif isinstance(c, list):
                            for blk in c:
                                if isinstance(blk, dict) and blk.get("type") == "text" and isinstance(blk.get("text"), str):
                                    preview = _clean_preview(blk["text"])
                                    break
    except OSError:
        return None

    if not has_msg:
        return None
    mtime_iso = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    return {
        "path": path,
        "size_bytes": st.st_size,
        "mtime": st.st_mtime,
        "updated_at": mtime_iso,
        "session_id": session_id or sanitize_identifier(path.stem, SanitizeStats()) or path.stem[:32],
        "project_id": project_id or "pi_session",
        "preview": preview,
    }


def _candidate_id(provider: str, root_path: Path, child_paths: list[Path]) -> str:
    h = hashlib.sha256()
    h.update(provider.encode("utf-8"))
    h.update(b"\x00")
    h.update(str(root_path.resolve()).encode("utf-8"))
    for cp in sorted(child_paths, key=lambda p: str(p)):
        h.update(b"\x00")
        h.update(str(cp.resolve()).encode("utf-8"))
    return f"cand_{h.hexdigest()[:16]}"


def discover_recent_sessions(
    *,
    days: int = 7,
    codex_dir: Path | None = None,
    claude_dir: Path | None = None,
    antigravity_dir: Path | None = None,
    dsh_dir: Path | None = None,
    gemini_dir: Path | None = None,
    pi_dir: Path | None = None,
    prc_home: Path | None = None,
    project_filter: str | None = None,
    meta_out: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Discover recent sessions across Codex, Claude Code, Antigravity/Orca, DSH, Gemini CLI, and Pi.

    Returns `(public_candidates, internal_map)`:
    - `public_candidates`: ZERO host filesystem paths; safe for HTTP JSON and Agent summaries.
    - `internal_map`: maps `candidate_id -> {provider, root_path, child_paths, project_id, session_id, allowed_root}`
      strictly kept server-side for validated selective import.
    """
    days_clamped = max(1, min(30, int(days)))
    cutoff = time.time() - days_clamped * 86400

    existing_run_ids: set[str] = set()
    try:
        reg = PrcRegistry(prc_home=prc_home)
        for src in reg.list_sources(include_local_paths=False):
            rid = src.get("run_id")
            if isinstance(rid, str) and rid:
                existing_run_ids.add(rid)
    except Exception:
        pass

    public_list: list[dict[str, Any]] = []
    internal_map: dict[str, dict[str, Any]] = {}

    def _add_candidate(
        *,
        provider: str,
        root_path: Path,
        child_paths: list[Path],
        allowed_root: Path,
        project_id: str,
        session_id: str,
        preview: str,
        latest_mtime: float,
        total_bytes: int,
        subagent_badge_count: int | None = None,
    ) -> None:
        if project_filter and project_filter.lower() not in project_id.lower():
            return
        cid = _candidate_id(provider, root_path, child_paths)
        latest_iso = datetime.fromtimestamp(latest_mtime, tz=timezone.utc).isoformat().replace("+00:00", "Z")
        try:
            root_sha = sha256_file(root_path.resolve())
            child_shas = {str(cp.resolve()): sha256_file(cp.resolve()) for cp in child_paths}
        except OSError:
            return
        internal_map[cid] = {
            "provider": provider,
            "root_path": root_path,
            "child_paths": child_paths,
            "root_sha256": root_sha,
            "child_sha256s": child_shas,
            "project_id": project_id,
            "session_id": session_id,
            "allowed_root": allowed_root,
        }
        public_list.append({
            "candidate_id": cid,
            "provider": provider,
            "project_id": project_id,
            "session_id": session_id,
            "title_preview": preview or f"{provider} 会话 {session_id[:12]}",
            "updated_at": latest_iso,
            "mtime": latest_mtime,
            "child_count": subagent_badge_count if subagent_badge_count is not None else len(child_paths),
            "total_size_kb": max(1, round(total_bytes / 1024)),
            "already_imported": session_id in existing_run_ids,
        })

    # --- 1) Codex sessions (~/.codex/sessions) with automatic parent_thread_id bundling ---
    c_dir = (codex_dir if codex_dir is not None else default_codex_sessions_dir()).expanduser()
    if c_dir.exists() and c_dir.is_dir() and not c_dir.is_symlink():
        c_root_real = c_dir.resolve()
        codex_metas: list[dict[str, Any]] = []
        for p in c_dir.rglob("*.jsonl"):
            if p.is_symlink() or not p.is_file():
                continue
            try:
                if not p.resolve().is_relative_to(c_root_real):
                    continue
                if p.stat().st_mtime < cutoff:
                    continue
            except OSError:
                continue
            hdr = _extract_codex_header(p)
            if hdr is not None:
                codex_metas.append(hdr)

        children_by_parent: dict[str, list[dict[str, Any]]] = {}
        roots: list[dict[str, Any]] = []
        for m in codex_metas:
            pt = m.get("parent_thread_id")
            if pt:
                children_by_parent.setdefault(pt, []).append(m)
            else:
                roots.append(m)

        def _collect_descendants(sid: str, seen: set[str]) -> list[dict[str, Any]]:
            out: list[dict[str, Any]] = []
            for ch in children_by_parent.get(sid, []):
                csid = ch["session_id"]
                if csid in seen:
                    continue
                seen.add(csid)
                out.append(ch)
                out.extend(_collect_descendants(csid, seen))
            return out

        for root in roots:
            desc = _collect_descendants(root["session_id"], {root["session_id"]})
            child_paths = [c["path"] for c in sorted(desc, key=lambda x: x["mtime"])]
            total_bytes = root["size_bytes"] + sum(c["size_bytes"] for c in desc)
            latest_mtime = max([root["mtime"], *[c["mtime"] for c in desc]])
            _add_candidate(
                provider="codex",
                root_path=root["path"],
                child_paths=child_paths,
                allowed_root=c_root_real,
                project_id=root.get("project_id") or "codex_session",
                session_id=root["session_id"],
                preview=root["preview"],
                latest_mtime=latest_mtime,
                total_bytes=total_bytes,
            )

    # --- 2) Claude Code sessions (~/.claude/projects) with automatic subagents/*.jsonl bundling ---
    cl_dir = (claude_dir if claude_dir is not None else default_claude_projects_dir()).expanduser()
    if cl_dir.exists() and cl_dir.is_dir() and not cl_dir.is_symlink():
        cl_root_real = cl_dir.resolve()
        for p in cl_dir.rglob("*.jsonl"):
            if p.is_symlink() or not p.is_file() or "subagents" in p.parts:
                continue
            try:
                if not p.resolve().is_relative_to(cl_root_real) or p.stat().st_mtime < cutoff:
                    continue
            except OSError:
                continue
            hdr = _extract_claude_header(p)
            if hdr is None:
                continue
            sub_dir = p.parent / p.stem / "subagents"
            child_paths = []
            total_bytes = hdr["size_bytes"]
            latest_mtime = hdr["mtime"]
            if sub_dir.exists() and sub_dir.is_dir() and not sub_dir.is_symlink():
                for sp in sorted(sub_dir.glob("*.jsonl")):
                    if sp.is_symlink() or not sp.is_file():
                        continue
                    try:
                        if not sp.resolve().is_relative_to(cl_root_real):
                            continue
                        sst = sp.stat()
                        if sst.st_size <= MAX_DISCOVER_FILE_BYTES:
                            child_paths.append(sp)
                            total_bytes += sst.st_size
                            latest_mtime = max(latest_mtime, sst.st_mtime)
                    except OSError:
                        continue
            _add_candidate(
                provider="claude_code",
                root_path=p,
                child_paths=child_paths,
                allowed_root=cl_root_real,
                project_id=hdr.get("project_id") or "claude_session",
                session_id=hdr["session_id"],
                preview=hdr["preview"],
                latest_mtime=latest_mtime,
                total_bytes=total_bytes,
            )

    agy_truncated_extra = 0
    # --- 3) Antigravity / Orca (`agy-sessions/**/transcript.jsonl`) ---
    agy_dir = (antigravity_dir if antigravity_dir is not None else default_antigravity_sessions_dir()).expanduser()
    if agy_dir.exists() and agy_dir.is_dir() and not agy_dir.is_symlink():
        agy_root_real = agy_dir.resolve()
        agy_found: list[tuple[float, Path]] = []
        for p in agy_dir.rglob("transcript.jsonl"):
            if p.is_symlink() or not p.is_file():
                continue
            try:
                if not p.resolve().is_relative_to(agy_root_real):
                    continue
                mt = p.stat().st_mtime
                if mt >= cutoff:
                    agy_found.append((mt, p))
            except OSError:
                continue
        agy_found.sort(reverse=True)
        agy_truncated_extra = max(0, len(agy_found) - 40)
        for _, p in agy_found[:40]:
            hdr = _extract_antigravity_header(p)
            if hdr is None:
                continue
            _add_candidate(
                provider="antigravity",
                root_path=p,
                child_paths=[],
                allowed_root=agy_root_real,
                project_id=hdr.get("project_id") or "unscoped",
                session_id=hdr["session_id"],
                preview=hdr["preview"],
                latest_mtime=hdr["mtime"],
                total_bytes=hdr["size_bytes"],
                subagent_badge_count=hdr.get("subagent_count", 0),
            )

    # --- 4) DeepSeek Harness / DSH (`~/.dsh/sessions/**/session*.jsonl.zstd` or `.jsonl`) ---
    d_dir = (dsh_dir if dsh_dir is not None else default_dsh_sessions_dir()).expanduser()
    if d_dir.exists() and d_dir.is_dir() and not d_dir.is_symlink():
        d_root_real = d_dir.resolve()
        for pat in ("*.jsonl.zstd", "*.jsonl"):
            for p in d_dir.rglob(pat):
                if p.is_symlink() or not p.is_file():
                    continue
                try:
                    if not p.resolve().is_relative_to(d_root_real) or p.stat().st_mtime < cutoff:
                        continue
                except OSError:
                    continue
                hdr = _extract_dsh_header(p)
                if hdr is None:
                    continue
                _add_candidate(
                    provider="dsh",
                    root_path=p,
                    child_paths=[],
                    allowed_root=d_root_real,
                    project_id=hdr["project_id"],
                    session_id=hdr["session_id"],
                    preview=hdr["preview"],
                    latest_mtime=hdr["mtime"],
                    total_bytes=hdr["size_bytes"],
                )

    # --- 5) Gemini CLI (`~/.gemini/tmp/*/chats/session-*.json`) ---
    g_dir = (gemini_dir if gemini_dir is not None else default_gemini_cli_dir()).expanduser()
    if g_dir.exists() and g_dir.is_dir() and not g_dir.is_symlink():
        g_root_real = g_dir.resolve()
        for p in g_dir.rglob("session-*.json"):
            if p.is_symlink() or not p.is_file():
                continue
            try:
                if not p.resolve().is_relative_to(g_root_real) or p.stat().st_mtime < cutoff:
                    continue
            except OSError:
                continue
            hdr = _extract_gemini_cli_header(p)
            if hdr is None:
                continue
            _add_candidate(
                provider="gemini_cli",
                root_path=p,
                child_paths=[],
                allowed_root=g_root_real,
                project_id=hdr["project_id"],
                session_id=hdr["session_id"],
                preview=hdr["preview"],
                latest_mtime=hdr["mtime"],
                total_bytes=hdr["size_bytes"],
            )

    # --- 6) Pi Coding Agent (`~/.pi/agent/sessions/**/*.jsonl`) ---
    pi_d = (pi_dir if pi_dir is not None else default_pi_sessions_dir()).expanduser()
    if pi_d.exists() and pi_d.is_dir() and not pi_d.is_symlink():
        pi_root_real = pi_d.resolve()
        for p in pi_d.rglob("*.jsonl"):
            if p.is_symlink() or not p.is_file():
                continue
            try:
                if not p.resolve().is_relative_to(pi_root_real) or p.stat().st_mtime < cutoff:
                    continue
            except OSError:
                continue
            hdr = _extract_pi_header(p)
            if hdr is None:
                continue
            _add_candidate(
                provider="pi",
                root_path=p,
                child_paths=[],
                allowed_root=pi_root_real,
                project_id=hdr["project_id"],
                session_id=hdr["session_id"],
                preview=hdr["preview"],
                latest_mtime=hdr["mtime"],
                total_bytes=hdr["size_bytes"],
            )

    public_list.sort(key=lambda x: (x.get("mtime", 0), x.get("child_count", 0)), reverse=True)
    total_found = len(public_list)
    capped = public_list[:120]
    for item in capped:
        item.pop("mtime", None)
    kept_ids = {item["candidate_id"] for item in capped}
    trimmed_map = {k: v for k, v in internal_map.items() if k in kept_ids}
    if isinstance(meta_out, dict):
        meta_out["total_found"] = total_found + agy_truncated_extra
        meta_out["returned_count"] = len(capped)
        meta_out["truncated"] = (total_found > len(capped)) or (agy_truncated_extra > 0)
    return capped, trimmed_map


def import_discovered_bundle(
    entry: dict[str, Any],
    *,
    prc_home: Path | None = None,
) -> dict[str, Any]:
    """Import one validated discovered bundle (root + auto-paired subagents) into `PrcRegistry`."""
    provider = entry["provider"]
    root_path: Path = entry["root_path"]
    child_paths: list[Path] = list(entry.get("child_paths") or [])
    allowed_root: Path = entry["allowed_root"]

    if root_path.is_symlink() or not root_path.is_file() or not root_path.resolve().is_relative_to(allowed_root):
        raise PermissionError("DISCOVERED_ROOT_OUTSIDE_ALLOWED_DIR")
    expected_root_sha = entry.get("root_sha256")
    if isinstance(expected_root_sha, str) and expected_root_sha:
        if sha256_file(root_path.resolve()) != expected_root_sha:
            raise ValueError("DISCOVERED_SOURCE_DRIFTED")

    expected_child_shas = entry.get("child_sha256s") if isinstance(entry.get("child_sha256s"), dict) else {}
    verified_children: list[Path] = []
    for cp in child_paths:
        if cp.is_symlink() or not cp.is_file() or not cp.resolve().is_relative_to(allowed_root):
            raise FileNotFoundError("DISCOVERED_CHILD_MISSING_OR_OUTSIDE_ROOT")
        cp_real = cp.resolve()
        exp_csha = expected_child_shas.get(str(cp_real))
        if isinstance(exp_csha, str) and exp_csha and sha256_file(cp_real) != exp_csha:
            raise ValueError("DISCOVERED_CHILD_DRIFTED")
        verified_children.append(cp)

    with scoped_prc_home(prc_home):
        if provider == "codex":
            res = import_codex(root_path, verified_children)
        elif provider == "claude_code":
            res = import_claude_code(root_path, verified_children)
        elif provider == "antigravity":
            res = import_antigravity(root_path, verified_children)
        elif provider == "dsh":
            res = import_dsh(root_path, verified_children)
        elif provider == "gemini_cli":
            res = import_gemini_cli(root_path, verified_children)
        elif provider == "pi":
            res = import_pi_session(root_path, verified_children)
        else:
            raise ValueError(f"UNSUPPORTED_DISCOVERED_PROVIDER:{provider}")

    events = res.get("events") or []
    if events and all(isinstance(ev, dict) and ev.get("type") == "unknown_event" for ev in events):
        raise ValueError("ALL_EVENTS_UNKNOWN_FORMAT_MISMATCH")

    # Post-parse SHA-256 & project_key binding against exact bytes actually parsed (defeats A->B TOCTOU on single AND parent+child bundles! P0-03)
    expected_bundle_sha = entry.get("expected_bundle_sha256")
    if isinstance(expected_bundle_sha, str) and expected_bundle_sha:
        if res.get("source_sha256") != expected_bundle_sha:
            raise ValueError("DISCOVERED_SOURCE_DRIFTED_DURING_READ")
    if isinstance(expected_root_sha, str) and expected_root_sha:
        parsed_root_sha = res.get("root_sha256") or (res.get("source_sha256") if not verified_children else None)
        if parsed_root_sha != expected_root_sha:
            raise ValueError("DISCOVERED_SOURCE_DRIFTED_DURING_READ")
    if expected_child_shas:
        parsed_child_shas = res.get("child_sha256s") if isinstance(res.get("child_sha256s"), dict) else {}
        for cp_key, exp_csha in expected_child_shas.items():
            if isinstance(exp_csha, str) and exp_csha and parsed_child_shas.get(cp_key) != exp_csha:
                raise ValueError("DISCOVERED_CHILD_DRIFTED_DURING_READ")
    expected_pk = entry.get("expected_project_key")
    if isinstance(expected_pk, str) and expected_pk and expected_pk != "UNSCOPED":
        if res.get("project_key") != expected_pk:
            raise PermissionError("DISCOVERED_PROJECT_MISMATCH")

    # Respect importer's resolved `project_id` & never overwrite unscoped with provider placeholders! (P0-03)
    entry_proj = entry.get("project_id")
    if (
        isinstance(entry_proj, str)
        and entry_proj.strip()
        and entry_proj.strip().lower() not in ("unscoped", "antigravity", "codex_session", "claude_session", "dsh_workspace", "pi_session", "gemini_cli")
        and not res.get("project_id")
    ):
        res["project_id"] = entry_proj.strip()

    reg = PrcRegistry(prc_home=prc_home)
    stored = reg.store_imported_events(**res)
    return {
        "ok": True,
        "source": sanitize_public_source(stored),
        "deduplicated": bool(stored.get("deduplicated")),
        "event_count": len(events),
        "child_files_imported": len(verified_children),
    }


def _cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PRC AI-Native Opt-In Multi-Agent Session Discovery & Selective Import CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    def _add_common_dir_args(p: argparse.ArgumentParser) -> None:
        p.add_argument("--days", type=int, default=7)
        p.add_argument("--codex-dir", type=Path, default=None)
        p.add_argument("--claude-dir", type=Path, default=None)
        p.add_argument("--antigravity-dir", type=Path, default=None)
        p.add_argument("--dsh-dir", type=Path, default=None)
        p.add_argument("--gemini-dir", type=Path, default=None)
        p.add_argument("--pi-dir", type=Path, default=None)
        p.add_argument("--prc-home", type=Path, default=None)

    p_disc = sub.add_parser("discover", help="List recent sessions across Codex/Claude/Antigravity/DSH/Gemini/Pi")
    _add_common_dir_args(p_disc)
    p_disc.add_argument("--project", type=str, default=None)
    p_disc.add_argument("--json", action="store_true", dest="as_json")

    p_imp = sub.add_parser("import", help="Import selected candidate IDs (auto-bundling root + subagents)")
    _add_common_dir_args(p_imp)
    p_imp.add_argument("--ids", type=str, required=True, help="Comma-separated candidate_ids from discover")

    args = parser.parse_args(argv)
    candidates, imap = discover_recent_sessions(
        days=args.days,
        codex_dir=args.codex_dir,
        claude_dir=args.claude_dir,
        antigravity_dir=args.antigravity_dir,
        dsh_dir=args.dsh_dir,
        gemini_dir=args.gemini_dir,
        pi_dir=args.pi_dir,
        prc_home=args.prc_home,
        project_filter=getattr(args, "project", None),
    )

    if args.cmd == "discover":
        prov_counts = {p: 0 for p in ALL_DISCOVERY_PROVIDERS}
        for c in candidates:
            pv = c.get("provider", "unknown")
            prov_counts[pv] = prov_counts.get(pv, 0) + 1
        if args.as_json:
            print(json.dumps({
                "days": args.days,
                "count": len(candidates),
                "provider_counts": prov_counts,
                "candidates": candidates,
            }, ensure_ascii=False, indent=2))
            return 0
        if not candidates:
            print(f"No sessions modified in the last {args.days} days across Codex/Claude/Antigravity/DSH/Gemini/Pi.")
            return 0
        print(f"Found {len(candidates)} recent session bundle(s) (last {args.days} days, metadata only): {prov_counts}")
        for idx, c in enumerate(candidates, 1):
            sub_tag = f" +{c['child_count']} subagents" if c["child_count"] else ""
            imp_tag = " [imported]" if c["already_imported"] else ""
            print(f"  {idx:2d}. [{c['candidate_id']}] {c['project_id']} ({c['provider']}{sub_tag}, {c['total_size_kb']}KB){imp_tag}")
            print(f"      {c['updated_at'][:16].replace('T', ' ')} · {c['title_preview']}")
        return 0

    req_ids = [x.strip() for x in args.ids.split(",") if x.strip()]
    imported: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    for cid in req_ids:
        entry = imap.get(cid)
        if entry is None:
            errors.append({"candidate_id": cid, "error": "candidate_not_found"})
            continue
        try:
            imported.append(import_discovered_bundle(entry, prc_home=args.prc_home))
        except Exception as exc:
            errors.append({"candidate_id": cid, "error": type(exc).__name__})

    print(json.dumps({"imported": imported, "errors": errors, "console_url": "http://127.0.0.1:4173"}, ensure_ascii=False, indent=2))
    return 0 if (imported and not errors) else 1


if __name__ == "__main__":
    raise SystemExit(_cli_main())
