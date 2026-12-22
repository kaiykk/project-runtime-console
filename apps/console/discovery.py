#!/usr/bin/env python3
"""PRC Opt-In Local Session Discovery, Format Auto-Detection & Selective Bundle CLI.

Privacy & Epistemic Invariants:
- Strictly opt-in: NEVER invoked on console startup or passive GET requests.
- Reads ONLY lightweight file headers/metadata within the requested `days` window (1..30).
- Automatically pairs multi-agent bundles:
  - Codex: groups child `rollout-*.jsonl` files onto their root rollout via `parent_thread_id`.
  - Claude Code: pairs `<session_dir>/subagents/*.jsonl` onto their parent session `.jsonl`.
- Public candidate DTOs scrub preview text via `sanitize_field_str` and emit ZERO host filesystem paths.
- Can be invoked directly by any host Agent (Claude Code / Codex / Pi / Orca) via CLI subcommands:
    python3 apps/console/discovery.py discover --days 7 [--json]
    python3 apps/console/discovery.py import --ids <cand_1,cand_2>
"""
from __future__ import annotations

import argparse
import hashlib
import json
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
)
from packages.importers.claude_code import import_claude_code  # noqa: E402
from packages.importers.codex import import_codex  # noqa: E402
from packages.importers.registry import PrcRegistry, sanitize_public_source  # noqa: E402

MAX_DISCOVER_FILE_BYTES = 64 * 1024 * 1024  # 64 MiB safety ceiling per discovered file
MAX_HEADER_SCAN_LINES = 80
MAX_PREVIEW_CHARS = 96

_CODEX_RECORD_TYPES = frozenset({
    "session_meta",
    "response_item",
    "event_msg",
    "turn_context",
    "inter_agent_communication_metadata",
    "token_usage_record",
    "world_state",
})


def default_codex_sessions_dir() -> Path:
    return Path.home() / ".codex" / "sessions"


def default_claude_projects_dir() -> Path:
    return Path.home() / ".claude" / "projects"


def detect_log_provider(content: str, filename: str = "") -> str | None:
    """Detect `codex`, `claude_code`, or `tracevista` from FULL log lines (never 8KB-truncated!)."""
    fn = (filename or "").strip().lower()
    if fn.endswith(".agent-state.json"):
        return "tracevista"

    stripped = (content or "").lstrip()
    if not stripped:
        return None

    # Check single-object TraceVista JSON export first if content looks like a single JSON doc
    if stripped.startswith("{") and "\n" not in stripped.rstrip():
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict) and isinstance(obj.get("states"), list):
                return "tracevista"
        except Exception:
            pass
    elif stripped.startswith("{"):
        try:
            whole = json.loads(stripped)
            if isinstance(whole, dict) and isinstance(whole.get("states"), list):
                return "tracevista"
        except Exception:
            pass

    codex_votes = 0
    claude_votes = 0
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
            codex_votes += 2
        if isinstance(obj.get("payload"), dict) and rt in ("session_meta", "response_item", "event_msg"):
            codex_votes += 2
        if isinstance(obj.get("sessionId"), str) and obj["sessionId"].strip():
            claude_votes += 2
        if rt in ("user", "assistant", "system", "progress", "file-history-snapshot") and (
            isinstance(obj.get("message"), dict) or isinstance(obj.get("uuid"), str)
        ):
            claude_votes += 2
        if parsed >= 25 and (codex_votes >= 4 or claude_votes >= 4):
            break

    if codex_votes > claude_votes and codex_votes > 0:
        return "codex"
    if claude_votes > codex_votes and claude_votes > 0:
        return "claude_code"
    return None


def _clean_preview(raw_text: Any) -> str:
    if not isinstance(raw_text, str) or not raw_text.strip():
        return ""
    stats = SanitizeStats()
    scrubbed, _ = sanitize_field_str(raw_text[:2000], stats)
    if not scrubbed:
        return ""
    flat = " ".join(scrubbed.split()).strip()
    if len(flat) > MAX_PREVIEW_CHARS:
        return flat[: MAX_PREVIEW_CHARS - 1].rstrip() + "…"
    return flat


def _extract_project_from_cwd(cwd_val: Any) -> str | None:
    if not isinstance(cwd_val, str) or not cwd_val.strip():
        return None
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
                    # Capture first clean user message text (skipping system/instruction wrappers)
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
                                    if raw_t.strip() and not raw_t.lstrip().startswith("<") and "# AGENTS.md" not in raw_t[:120]:
                                        cand = _clean_preview(raw_t)
                                        if cand:
                                            preview = cand
                                            break
                        elif isinstance(content, str):
                            if not content.lstrip().startswith("<") and "# AGENTS.md" not in content[:120]:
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
        # Derive clean leaf name from Claude's hyphen-encoded project dir without exposing full path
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
    prc_home: Path | None = None,
    project_filter: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Discover recent Codex & Claude Code sessions (auto-bundled root + subagents).

    Returns `(public_candidates, internal_map)`:
    - `public_candidates`: ZERO host filesystem paths; safe for HTTP JSON and Agent summaries.
    - `internal_map`: maps `candidate_id -> {provider, root_path, child_paths, project_id, session_id}`
      strictly kept server-side for validated selective import.
    """
    days_clamped = max(1, min(30, int(days)))
    cutoff = time.time() - days_clamped * 86400

    # Check already-imported run_ids / source_ids in registry (if present)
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

        by_sid: dict[str, dict[str, Any]] = {}
        children_by_parent: dict[str, list[dict[str, Any]]] = {}
        roots: list[dict[str, Any]] = []

        for m in codex_metas:
            if not m.get("parent_thread_id"):
                by_sid[m["session_id"]] = m
                roots.append(m)
        for m in codex_metas:
            pt = m.get("parent_thread_id")
            if pt:
                children_by_parent.setdefault(pt, []).append(m)

        # Attach transitive grandchildren to top-most known root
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
            latest_iso = datetime.fromtimestamp(latest_mtime, tz=timezone.utc).isoformat().replace("+00:00", "Z")
            cid = _candidate_id("codex", root["path"], child_paths)
            proj = root.get("project_id") or "codex_session"
            if project_filter and project_filter.lower() not in proj.lower():
                continue
            internal_map[cid] = {
                "provider": "codex",
                "root_path": root["path"],
                "child_paths": child_paths,
                "project_id": proj,
                "session_id": root["session_id"],
                "allowed_root": c_root_real,
            }
            public_list.append({
                "candidate_id": cid,
                "provider": "codex",
                "project_id": proj,
                "session_id": root["session_id"],
                "title_preview": root["preview"] or f"Codex 会话 {root['session_id'][:12]}",
                "updated_at": latest_iso,
                "mtime": latest_mtime,
                "child_count": len(child_paths),
                "total_size_kb": max(1, round(total_bytes / 1024)),
                "already_imported": root["session_id"] in existing_run_ids,
            })

    # --- 2) Claude Code sessions (~/.claude/projects) with automatic subagents/*.jsonl bundling ---
    cl_dir = (claude_dir if claude_dir is not None else default_claude_projects_dir()).expanduser()
    if cl_dir.exists() and cl_dir.is_dir() and not cl_dir.is_symlink():
        cl_root_real = cl_dir.resolve()
        for p in cl_dir.rglob("*.jsonl"):
            if p.is_symlink() or not p.is_file():
                continue
            if "subagents" in p.parts:
                continue
            try:
                if not p.resolve().is_relative_to(cl_root_real):
                    continue
                if p.stat().st_mtime < cutoff:
                    continue
            except OSError:
                continue
            hdr = _extract_claude_header(p)
            if hdr is None:
                continue

            # Discover sibling `<session_stem>/subagents/*.jsonl` automatically!
            sub_dir = p.parent / p.stem / "subagents"
            child_paths: list[Path] = []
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

            latest_iso = datetime.fromtimestamp(latest_mtime, tz=timezone.utc).isoformat().replace("+00:00", "Z")
            cid = _candidate_id("claude_code", p, child_paths)
            proj = hdr.get("project_id") or "claude_session"
            if project_filter and project_filter.lower() not in proj.lower():
                continue
            internal_map[cid] = {
                "provider": "claude_code",
                "root_path": p,
                "child_paths": child_paths,
                "project_id": proj,
                "session_id": hdr["session_id"],
                "allowed_root": cl_root_real,
            }
            public_list.append({
                "candidate_id": cid,
                "provider": "claude_code",
                "project_id": proj,
                "session_id": hdr["session_id"],
                "title_preview": hdr["preview"] or f"Claude Code 会话 {hdr['session_id'][:12]}",
                "updated_at": latest_iso,
                "mtime": latest_mtime,
                "child_count": len(child_paths),
                "total_size_kb": max(1, round(total_bytes / 1024)),
                "already_imported": hdr["session_id"] in existing_run_ids,
            })

    # Sort newest first and drop internal numeric `mtime` before public return
    public_list.sort(key=lambda x: (x.get("mtime", 0), x.get("child_count", 0)), reverse=True)
    for item in public_list:
        item.pop("mtime", None)
    return public_list[:80], internal_map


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

    # Re-verify symlink & containment right before reading
    if root_path.is_symlink() or not root_path.is_file() or not root_path.resolve().is_relative_to(allowed_root):
        raise PermissionError("DISCOVERED_ROOT_OUTSIDE_ALLOWED_DIR")
    verified_children: list[Path] = []
    for cp in child_paths:
        if cp.is_symlink() or not cp.is_file() or not cp.resolve().is_relative_to(allowed_root):
            continue
        verified_children.append(cp)

    if provider == "codex":
        res = import_codex(root_path, verified_children)
    elif provider == "claude_code":
        res = import_claude_code(root_path, verified_children)
    else:
        raise ValueError(f"UNSUPPORTED_DISCOVERED_PROVIDER:{provider}")

    events = res.get("events") or []
    if events and all(isinstance(ev, dict) and ev.get("type") == "unknown_event" for ev in events):
        raise ValueError("ALL_EVENTS_UNKNOWN_FORMAT_MISMATCH")

    if entry.get("project_id") and not res.get("project_id"):
        res["project_id"] = entry["project_id"]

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
    parser = argparse.ArgumentParser(description="PRC AI-Native Opt-In Session Discovery & Selective Import CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_disc = sub.add_parser("discover", help="List recent Codex/Claude sessions grouped with subagents (metadata only)")
    p_disc.add_argument("--days", type=int, default=7)
    p_disc.add_argument("--project", type=str, default=None)
    p_disc.add_argument("--codex-dir", type=Path, default=None)
    p_disc.add_argument("--claude-dir", type=Path, default=None)
    p_disc.add_argument("--prc-home", type=Path, default=None)
    p_disc.add_argument("--json", action="store_true", dest="as_json")

    p_imp = sub.add_parser("import", help="Import selected candidate IDs (auto-bundling root + subagents)")
    p_imp.add_argument("--ids", type=str, required=True, help="Comma-separated candidate_ids from discover")
    p_imp.add_argument("--days", type=int, default=7)
    p_imp.add_argument("--codex-dir", type=Path, default=None)
    p_imp.add_argument("--claude-dir", type=Path, default=None)
    p_imp.add_argument("--prc-home", type=Path, default=None)

    args = parser.parse_args(argv)
    candidates, imap = discover_recent_sessions(
        days=args.days,
        codex_dir=args.codex_dir,
        claude_dir=args.claude_dir,
        prc_home=args.prc_home,
        project_filter=getattr(args, "project", None),
    )

    if args.cmd == "discover":
        if args.as_json:
            print(json.dumps({"days": args.days, "count": len(candidates), "candidates": candidates}, ensure_ascii=False, indent=2))
            return 0
        if not candidates:
            print(f"No Codex or Claude Code sessions modified in the last {args.days} days.")
            return 0
        print(f"Found {len(candidates)} recent session bundle(s) (last {args.days} days, metadata only):")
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
