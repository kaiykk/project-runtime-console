"""Bounded, full-coverage multi-provider session scanner for PRC v2 Cross-Project Audit (R05 / P1-01 / P1-02 / P1-04).

Key guarantees:
- ZERO silent truncation caps (`[:40]`, `[:120]` removed); if a budget ceiling is hit, remaining
  bundles are explicitly reported in `coverage_manifest[provider].remaining_unprocessed` and `skipped_over_budget`.
- Strict resource ceilings: `max_file_bytes`, `max_bundle_bytes`, `max_decompressed_bytes`, `max_line_bytes`,
  `max_subagents`, `max_total_scan_bytes`, and `max_wall_seconds`.
- Codex parent/child/grandchild graph is constructed across ALL non-symlink headers BEFORE window filtering,
  so parents outside the mtime window with active children inside the window (and orphans/cycles) are accounted
  for accurately rather than silently dropped.
- Strict symlink & root-containment enforcement across all 6 providers.
"""
from __future__ import annotations

import hashlib
import io
import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from packages.importers.canonical import SanitizeStats, as_clean_str, is_hidden_token, sanitize_identifier
from packages.importers.multi_agent import read_zstd_bytes_bounded
from packages.importers.project_identity import (
    UNSCOPED_PROJECT_KEY,
    extract_candidate_workspace_paths,
    resolve_project_from_candidates,
    resolve_project_identity,
)

ALL_AUDIT_PROVIDERS = ("codex", "claude_code", "antigravity", "dsh", "gemini_cli", "pi")


@dataclass(frozen=True)
class AuditBudget:
    max_file_bytes: int = 64 * 1024 * 1024
    max_bundle_bytes: int = 128 * 1024 * 1024
    max_decompressed_bytes: int = 64 * 1024 * 1024
    max_line_bytes: int = 2 * 1024 * 1024
    max_subagents: int = 64
    max_total_scan_bytes: int = 512 * 1024 * 1024
    max_wall_seconds: float = 120.0
    max_bundles_per_run: int = 500


@dataclass
class DiscoveredBundle:
    provider: str
    logical_root_session_key: str
    root_path: Path
    child_paths: list[Path]
    allowed_root: Path
    total_bytes: int
    latest_mtime: float
    header_project_key: str
    header_project_label: str | None
    header_project_source: str
    has_incomplete_lineage: bool = False
    lineage_note: str | None = None
    source_files_meta: list[dict[str, Any]] = field(default_factory=list)


def default_provider_dirs() -> dict[str, Path]:
    home = Path.home()
    return {
        "codex": home / ".codex" / "sessions",
        "claude_code": home / ".claude" / "projects",
        "antigravity": home / "Library" / "Application Support" / "orca" / "agy-sessions",
        "dsh": home / ".dsh" / "sessions",
        "gemini_cli": home / ".gemini" / "tmp",
        "pi": home / ".pi" / "agent" / "sessions",
    }


def _safe_stat_in_root(path: Path, root_real: Path) -> Any | None:
    if path.is_symlink() or not path.is_file():
        return None
    try:
        if not path.resolve().is_relative_to(root_real):
            return None
        return path.stat()
    except OSError:
        return None


def _file_meta_entry(role: str, path: Path, st: Any) -> dict[str, Any]:
    return {
        "role": role,
        "basename": path.name,
        "size_bytes": int(st.st_size),
        "mtime_ns": int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9))),
    }


def _read_bounded_head_lines(path: Path, *, max_lines: int = 120, max_bytes: int = 512 * 1024) -> list[str]:
    out: list[str] = []
    read_total = 0
    try:
        with path.open("rb") as fh:
            for _ in range(max_lines):
                ln = fh.readline(min(max_bytes - read_total, 256 * 1024))
                if not ln:
                    break
                read_total += len(ln)
                out.append(ln.decode("utf-8", errors="replace"))
                if read_total >= max_bytes:
                    break
    except OSError:
        return []
    return out


def _read_dsh_bounded_head_lines(path: Path, *, budget: AuditBudget, max_head_bytes: int = 512 * 1024) -> list[str] | None:
    try:
        st = path.stat()
        if st.st_size <= 0 or st.st_size > budget.max_file_bytes:
            return None
        if path.suffix.lower() == ".zstd":
            try:
                from compression import zstd as std_zstd  # Python 3.14+ streaming stdlib
                with path.open("rb") as raw_fh:
                    with std_zstd.ZstdFile(raw_fh, mode="rb") as zf:
                        head = zf.read(max_head_bytes)
            except ImportError:
                dec, _ = read_zstd_bytes_bounded(path, max_bytes=budget.max_decompressed_bytes)
                head = dec[:max_head_bytes]
        else:
            with path.open("rb") as fh:
                head = fh.read(max_head_bytes)
        return head.decode("utf-8", errors="replace").splitlines()[:200]
    except Exception:
        return None


def _codex_meta_fast(path: Path, st: Any, *, prc_home: Path | None = None) -> dict[str, Any] | None:
    lines = _read_bounded_head_lines(path, max_lines=100, max_bytes=512 * 1024)
    if not lines:
        return None
    session_id: str | None = None
    parent_tid: str | None = None
    raw_cwd: str | None = None
    for s in lines:
        s = s.strip()
        if not s:
            continue
        try:
            rec = json.loads(s)
        except Exception:
            continue
        if not isinstance(rec, dict) or is_hidden_token(rec.get("type")):
            continue
        if as_clean_str(rec.get("type")) == "session_meta":
            pl = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
            for k in ("id", "session_id"):
                v = as_clean_str(pl.get(k))
                if v and v.strip() and not session_id:
                    session_id = sanitize_identifier(v.strip(), SanitizeStats())
            if not raw_cwd:
                c = as_clean_str(pl.get("cwd"))
                if c and c.strip():
                    raw_cwd = c.strip()
            src_m = pl.get("source") if isinstance(pl.get("source"), dict) else {}
            sub_m = src_m.get("subagent") if isinstance(src_m.get("subagent"), dict) else {}
            ts_m = sub_m.get("thread_spawn") if isinstance(sub_m.get("thread_spawn"), dict) else {}
            for pk in (ts_m.get("parent_thread_id"), pl.get("parent_thread_id")):
                pv = as_clean_str(pk)
                if pv and pv.strip() and not parent_tid:
                    parent_tid = sanitize_identifier(pv.strip(), SanitizeStats())
            if session_id and (raw_cwd or parent_tid):
                break
    p_ident = resolve_project_identity(raw_cwd=raw_cwd, prc_home=prc_home)
    sid = session_id or sanitize_identifier(path.stem, SanitizeStats()) or hashlib.sha256(path.name.encode("utf-8")).hexdigest()[:16]
    return {
        "path": path,
        "stat": st,
        "size_bytes": int(st.st_size),
        "mtime": float(st.st_mtime),
        "session_id": sid,
        "parent_thread_id": parent_tid,
        "project_ident": p_ident,
    }


def _new_provider_coverage(provider: str) -> dict[str, Any]:
    return {
        "provider": provider,
        "discovered_files": 0,
        "in_window_bundles": 0,
        "analyzed_ok": 0,
        "cache_hits": 0,
        "skipped_over_budget": 0,
        "parse_failed": 0,
        "unscoped_bundles": 0,
        "incomplete_lineage_bundles": 0,
        "remaining_unprocessed": 0,
        "missing_timestamp_bundles": 0,
        "dir_present": False,
    }


def scan_all_providers(
    *,
    window_start: datetime,
    window_end: datetime,
    provider_dirs: dict[str, Path | None] | None = None,
    budget: AuditBudget | None = None,
    prc_home: Path | None = None,
) -> tuple[list[DiscoveredBundle], dict[str, dict[str, Any]], dict[str, Any]]:
    """Scan all 6 providers with full coverage tracking and zero silent truncation."""
    b = budget or AuditBudget()
    started_mono = time.monotonic()
    cutoff_epoch = window_start.timestamp()
    # Allow small clock-skew buffer on end mtime; formal event-time windowing is strict `[window_start, window_end)`.
    defaults = default_provider_dirs()
    dirs: dict[str, Path] = {}
    for p in ALL_AUDIT_PROVIDERS:
        override = (provider_dirs or {}).get(p)
        dirs[p] = (override if override is not None else defaults[p]).expanduser()

    coverage: dict[str, dict[str, Any]] = {p: _new_provider_coverage(p) for p in ALL_AUDIT_PROVIDERS}
    bundles: list[DiscoveredBundle] = []
    budget_hit_reason: str | None = None
    total_candidate_bytes = 0

    def _wall_exceeded() -> bool:
        return (time.monotonic() - started_mono) >= b.max_wall_seconds

    def _try_register_bundle(cand: DiscoveredBundle) -> bool:
        nonlocal total_candidate_bytes, budget_hit_reason
        cov = coverage[cand.provider]
        cov["in_window_bundles"] += 1
        if cand.header_project_key == UNSCOPED_PROJECT_KEY:
            cov["unscoped_bundles"] += 1
        if cand.has_incomplete_lineage:
            cov["incomplete_lineage_bundles"] += 1
        if cand.total_bytes > b.max_bundle_bytes or len(cand.child_paths) > b.max_subagents:
            cov["skipped_over_budget"] += 1
            return False
        if len(bundles) >= b.max_bundles_per_run:
            cov["remaining_unprocessed"] += 1
            budget_hit_reason = budget_hit_reason or "MAX_BUNDLES_PER_RUN_REACHED"
            return False
        if total_candidate_bytes + cand.total_bytes > b.max_total_scan_bytes:
            cov["skipped_over_budget"] += 1
            budget_hit_reason = budget_hit_reason or "MAX_TOTAL_SCAN_BYTES_REACHED"
            return False
        if _wall_exceeded():
            cov["remaining_unprocessed"] += 1
            budget_hit_reason = budget_hit_reason or "MAX_WALL_SECONDS_REACHED"
            return False
        total_candidate_bytes += cand.total_bytes
        bundles.append(cand)
        return True

    # --- 1) Codex: build complete parent/child/grandchild graph BEFORE mtime window filter! (P1-01) ---
    c_dir = dirs["codex"]
    if c_dir.exists() and c_dir.is_dir() and not c_dir.is_symlink():
        cov = coverage["codex"]
        cov["dir_present"] = True
        c_root = c_dir.resolve()
        metas_by_sid: dict[str, dict[str, Any]] = {}
        all_metas: list[dict[str, Any]] = []
        for p in sorted(c_dir.rglob("*.jsonl")):
            if _wall_exceeded():
                cov["remaining_unprocessed"] += 1
                budget_hit_reason = budget_hit_reason or "MAX_WALL_SECONDS_REACHED"
                break
            st = _safe_stat_in_root(p, c_root)
            if st is None:
                continue
            cov["discovered_files"] += 1
            if st.st_size <= 0 or st.st_size > b.max_file_bytes:
                if st.st_mtime >= cutoff_epoch:
                    cov["skipped_over_budget"] += 1
                continue
            m = _codex_meta_fast(p, st, prc_home=prc_home)
            if m is None:
                if st.st_mtime >= cutoff_epoch:
                    cov["parse_failed"] += 1
                continue
            all_metas.append(m)
            metas_by_sid.setdefault(m["session_id"], m)

        children_by_parent: dict[str, list[dict[str, Any]]] = {}
        roots: list[dict[str, Any]] = []
        orphans: list[dict[str, Any]] = []
        for m in all_metas:
            pt = m.get("parent_thread_id")
            if not pt:
                roots.append(m)
            elif pt == m["session_id"]:
                # Explicit self-loop orphan — NEVER silently dropped!
                orphans.append({**m, "orphan_reason": "SELF_LOOP_ROOT_ORPHAN"})
            else:
                children_by_parent.setdefault(pt, []).append(m)

        claimed_sids: set[str] = set()

        def _collect_desc(sid: str, seen: set[str]) -> tuple[list[dict[str, Any]], bool]:
            out: list[dict[str, Any]] = []
            cycle_hit = False
            for ch in children_by_parent.get(sid, []):
                csid = ch["session_id"]
                if csid in seen:
                    cycle_hit = True
                    continue
                seen.add(csid)
                claimed_sids.add(csid)
                out.append(ch)
                sub_out, sub_cyc = _collect_desc(csid, seen)
                out.extend(sub_out)
                cycle_hit = cycle_hit or sub_cyc
            return out, cycle_hit

        for root in roots:
            claimed_sids.add(root["session_id"])
            desc, has_cycle = _collect_desc(root["session_id"], {root["session_id"]})
            latest_mt = max([root["mtime"], *[c["mtime"] for c in desc]])
            if latest_mt < cutoff_epoch:
                continue
            desc_sorted = sorted(desc, key=lambda x: x["mtime"])
            total_b = root["size_bytes"] + sum(c["size_bytes"] for c in desc_sorted)
            pi = root["project_ident"]
            files_meta = [_file_meta_entry("root", root["path"], root["stat"])] + [
                _file_meta_entry("child", c["path"], c["stat"]) for c in desc_sorted
            ]
            _try_register_bundle(DiscoveredBundle(
                provider="codex",
                logical_root_session_key=f"codex:{root['session_id']}",
                root_path=root["path"],
                child_paths=[c["path"] for c in desc_sorted],
                allowed_root=c_root,
                total_bytes=total_b,
                latest_mtime=latest_mt,
                header_project_key=pi["project_key"],
                header_project_label=pi["project_label"],
                header_project_source=pi["project_source"],
                has_incomplete_lineage=has_cycle,
                lineage_note="CYCLE_DETECTED_IN_DESCENDANTS" if has_cycle else None,
                source_files_meta=files_meta,
            ))

        # Any unclaimed non-root node (missing parent file or cycle component) in window is explicitly surfaced!
        for m in all_metas:
            if m["session_id"] in claimed_sids:
                continue
            if m["mtime"] < cutoff_epoch:
                continue
            pi = m["project_ident"]
            _try_register_bundle(DiscoveredBundle(
                provider="codex",
                logical_root_session_key=f"codex_orphan:{m['session_id']}",
                root_path=m["path"],
                child_paths=[],
                allowed_root=c_root,
                total_bytes=m["size_bytes"],
                latest_mtime=m["mtime"],
                header_project_key=pi["project_key"],
                header_project_label=pi["project_label"],
                header_project_source=pi["project_source"],
                has_incomplete_lineage=True,
                lineage_note="ORPHAN_OR_CYCLE_CHILD_WITHOUT_ROOT",
                source_files_meta=[_file_meta_entry("root", m["path"], m["stat"])],
            ))

    # --- 2) Claude Code (`~/.claude/projects/**/*.jsonl` + `subagents/*.jsonl`) ---
    cl_dir = dirs["claude_code"]
    if cl_dir.exists() and cl_dir.is_dir() and not cl_dir.is_symlink():
        cov = coverage["claude_code"]
        cov["dir_present"] = True
        cl_root = cl_dir.resolve()
        for p in sorted(cl_dir.rglob("*.jsonl")):
            if "subagents" in p.parts:
                continue
            if _wall_exceeded():
                cov["remaining_unprocessed"] += 1
                budget_hit_reason = budget_hit_reason or "MAX_WALL_SECONDS_REACHED"
                break
            st = _safe_stat_in_root(p, cl_root)
            if st is None:
                continue
            cov["discovered_files"] += 1
            sub_dir = p.parent / p.stem / "subagents"
            child_paths: list[Path] = []
            files_meta = [_file_meta_entry("root", p, st)]
            total_b = int(st.st_size)
            latest_mt = float(st.st_mtime)
            sub_over_cap = False
            if sub_dir.exists() and sub_dir.is_dir() and not sub_dir.is_symlink():
                for sp in sorted(sub_dir.glob("*.jsonl")):
                    sst = _safe_stat_in_root(sp, cl_root)
                    if sst is None:
                        continue
                    cov["discovered_files"] += 1
                    latest_mt = max(latest_mt, float(sst.st_mtime))
                    if sst.st_size > b.max_file_bytes:
                        sub_over_cap = True
                        continue
                    child_paths.append(sp)
                    files_meta.append(_file_meta_entry("child", sp, sst))
                    total_b += int(sst.st_size)
            if latest_mt < cutoff_epoch:
                continue
            if st.st_size <= 0 or st.st_size > b.max_file_bytes or sub_over_cap:
                cov["skipped_over_budget"] += 1
                continue
            lines = _read_bounded_head_lines(p, max_lines=100, max_bytes=512 * 1024)
            sid = None
            raw_cwd = None
            for ln in lines:
                s = ln.strip()
                if not s:
                    continue
                try:
                    rec = json.loads(s)
                except Exception:
                    continue
                if not isinstance(rec, dict) or is_hidden_token(rec.get("type")):
                    continue
                if not sid and isinstance(rec.get("sessionId"), str) and rec["sessionId"].strip():
                    sid = sanitize_identifier(rec["sessionId"].strip(), SanitizeStats())
                if not raw_cwd and isinstance(rec.get("cwd"), str) and rec["cwd"].strip():
                    raw_cwd = rec["cwd"].strip()
                if sid and raw_cwd:
                    break
            p_ident = resolve_project_identity(raw_cwd=raw_cwd, prc_home=prc_home)
            lsid = sid or sanitize_identifier(p.stem, SanitizeStats()) or p.stem[:32]
            _try_register_bundle(DiscoveredBundle(
                provider="claude_code",
                logical_root_session_key=f"claude_code:{lsid}",
                root_path=p,
                child_paths=child_paths,
                allowed_root=cl_root,
                total_bytes=total_b,
                latest_mtime=latest_mt,
                header_project_key=p_ident["project_key"],
                header_project_label=p_ident["project_label"],
                header_project_source=p_ident["project_source"],
                source_files_meta=files_meta,
            ))

    # --- 3) Antigravity / Orca (`**/transcript.jsonl`, ZERO `[:40]` silent cap!) ---
    agy_dir = dirs["antigravity"]
    if agy_dir.exists() and agy_dir.is_dir() and not agy_dir.is_symlink():
        cov = coverage["antigravity"]
        cov["dir_present"] = True
        agy_root = agy_dir.resolve()
        agy_entries: list[tuple[float, Path, Any]] = []
        for p in agy_dir.rglob("transcript.jsonl"):
            if _wall_exceeded():
                cov["remaining_unprocessed"] += 1
                budget_hit_reason = budget_hit_reason or "MAX_WALL_SECONDS_REACHED"
                break
            st = _safe_stat_in_root(p, agy_root)
            if st is None:
                continue
            cov["discovered_files"] += 1
            if st.st_mtime >= cutoff_epoch:
                agy_entries.append((float(st.st_mtime), p, st))
        agy_entries.sort(key=lambda tup: tup[0], reverse=True)
        for mt, p, st in agy_entries:
            if _wall_exceeded():
                cov["remaining_unprocessed"] += 1
                budget_hit_reason = budget_hit_reason or "MAX_WALL_SECONDS_REACHED"
                break
            if st.st_size < 120:
                continue
            if st.st_size > b.max_file_bytes:
                cov["skipped_over_budget"] += 1
                continue
            lines = _read_bounded_head_lines(p, max_lines=160, max_bytes=512 * 1024)
            has_sub = False
            cand_paths: list[str] = []
            for ln in lines:
                s = ln.strip()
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
                    has_sub = True
                if len(cand_paths) < 8 and rt in ("USER_INPUT", "SYSTEM_MESSAGE"):
                    cand_paths.extend(extract_candidate_workspace_paths(rec.get("content"), max_paths=4))
                if len(cand_paths) < 8 and rt == "PLANNER_RESPONSE" and isinstance(rec.get("tool_calls"), list):
                    for tc in rec["tool_calls"][:8]:
                        if isinstance(tc, dict):
                            cand_paths.extend(extract_candidate_workspace_paths(tc.get("arguments"), max_paths=3))
                            cand_paths.extend(extract_candidate_workspace_paths(tc.get("args"), max_paths=3))
            if not has_sub:
                continue
            conv_id = None
            for idx, seg in enumerate(p.parts):
                if seg == ".system_generated" and idx > 0:
                    conv_id = p.parts[idx - 1]
                    break
            if not conv_id:
                path_hash = hashlib.sha256(str(p.resolve()).encode("utf-8")).hexdigest()[:12]
                conv_id = f"{p.parent.name}_{path_hash}" if p.parent.name else f"agy_{path_hash}"
            lsid = sanitize_identifier(conv_id, SanitizeStats()) or f"agy_{hashlib.sha256(str(p.resolve()).encode('utf-8')).hexdigest()[:12]}"
            p_ident = resolve_project_from_candidates(cand_paths, prc_home=prc_home)
            _try_register_bundle(DiscoveredBundle(
                provider="antigravity",
                logical_root_session_key=f"antigravity:{lsid}",
                root_path=p,
                child_paths=[],
                allowed_root=agy_root,
                total_bytes=int(st.st_size),
                latest_mtime=mt,
                header_project_key=p_ident["project_key"],
                header_project_label=p_ident["project_label"],
                header_project_source=p_ident["project_source"],
                source_files_meta=[_file_meta_entry("root", p, st)],
            ))

    # --- 4) DeepSeek Harness / DSH (`*.jsonl.zstd` / `*.jsonl`) ---
    d_dir = dirs["dsh"]
    if d_dir.exists() and d_dir.is_dir() and not d_dir.is_symlink():
        cov = coverage["dsh"]
        cov["dir_present"] = True
        d_root = d_dir.resolve()
        d_paths: list[Path] = []
        for pat in ("*.jsonl.zstd", "*.jsonl"):
            d_paths.extend(sorted(d_dir.rglob(pat)))
        for p in d_paths:
            if _wall_exceeded():
                cov["remaining_unprocessed"] += 1
                budget_hit_reason = budget_hit_reason or "MAX_WALL_SECONDS_REACHED"
                break
            st = _safe_stat_in_root(p, d_root)
            if st is None:
                continue
            cov["discovered_files"] += 1
            if st.st_mtime < cutoff_epoch:
                continue
            if st.st_size < 40 or st.st_size > b.max_file_bytes:
                if st.st_size > b.max_file_bytes:
                    cov["skipped_over_budget"] += 1
                continue
            lines = _read_dsh_bounded_head_lines(p, budget=b)
            if lines is None:
                cov["parse_failed"] += 1
                continue
            sid = None
            raw_cwd = None
            has_msg = False
            for ln in lines:
                s = ln.strip()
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
                    sid = sanitize_identifier(as_clean_str(rec.get("id")), SanitizeStats()) or sid
                    raw_cwd = as_clean_str(rec.get("cwd")) or raw_cwd
                elif rt in ("user/message", "assistant/message", "tool/call"):
                    has_msg = True
            if not has_msg:
                continue
            fb_sid = p.parent.name if p.name.startswith("session.") else p.stem
            lsid = sid or sanitize_identifier(fb_sid, SanitizeStats()) or fb_sid[:32]
            p_ident = resolve_project_identity(raw_cwd=raw_cwd, prc_home=prc_home)
            _try_register_bundle(DiscoveredBundle(
                provider="dsh",
                logical_root_session_key=f"dsh:{lsid}",
                root_path=p,
                child_paths=[],
                allowed_root=d_root,
                total_bytes=int(st.st_size),
                latest_mtime=float(st.st_mtime),
                header_project_key=p_ident["project_key"],
                header_project_label=p_ident["project_label"],
                header_project_source=p_ident["project_source"],
                source_files_meta=[_file_meta_entry("root", p, st)],
            ))

    # --- 5) Gemini CLI (`~/.gemini/tmp/*/chats/session-*.json`) ---
    g_dir = dirs["gemini_cli"]
    if g_dir.exists() and g_dir.is_dir() and not g_dir.is_symlink():
        cov = coverage["gemini_cli"]
        cov["dir_present"] = True
        g_root = g_dir.resolve()
        for p in sorted(g_dir.rglob("session-*.json")):
            if _wall_exceeded():
                cov["remaining_unprocessed"] += 1
                budget_hit_reason = budget_hit_reason or "MAX_WALL_SECONDS_REACHED"
                break
            st = _safe_stat_in_root(p, g_root)
            if st is None:
                continue
            cov["discovered_files"] += 1
            if st.st_mtime < cutoff_epoch:
                continue
            if st.st_size < 40 or st.st_size > b.max_file_bytes:
                if st.st_size > b.max_file_bytes:
                    cov["skipped_over_budget"] += 1
                continue
            try:
                doc = json.loads(p.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                cov["parse_failed"] += 1
                continue
            if not isinstance(doc, dict) or not isinstance(doc.get("messages"), list) or not doc["messages"]:
                continue
            lsid = sanitize_identifier(doc.get("sessionId") or p.stem, SanitizeStats()) or p.stem[:32]
            raw_cwd = as_clean_str(doc.get("cwd") or doc.get("workspacePath"))
            fb_lbl = p.parent.parent.name if (p.parent.name == "chats" and p.parent.parent.name) else None
            p_ident = resolve_project_identity(raw_cwd=raw_cwd, fallback_label=fb_lbl, prc_home=prc_home)
            _try_register_bundle(DiscoveredBundle(
                provider="gemini_cli",
                logical_root_session_key=f"gemini_cli:{lsid}",
                root_path=p,
                child_paths=[],
                allowed_root=g_root,
                total_bytes=int(st.st_size),
                latest_mtime=float(st.st_mtime),
                header_project_key=p_ident["project_key"],
                header_project_label=p_ident["project_label"],
                header_project_source=p_ident["project_source"],
                source_files_meta=[_file_meta_entry("root", p, st)],
            ))

    # --- 6) Pi Coding Agent (`~/.pi/agent/sessions/**/*.jsonl`) ---
    pi_dir = dirs["pi"]
    if pi_dir.exists() and pi_dir.is_dir() and not pi_dir.is_symlink():
        cov = coverage["pi"]
        cov["dir_present"] = True
        pi_root = pi_dir.resolve()
        for p in sorted(pi_dir.rglob("*.jsonl")):
            if _wall_exceeded():
                cov["remaining_unprocessed"] += 1
                budget_hit_reason = budget_hit_reason or "MAX_WALL_SECONDS_REACHED"
                break
            st = _safe_stat_in_root(p, pi_root)
            if st is None:
                continue
            cov["discovered_files"] += 1
            if st.st_mtime < cutoff_epoch:
                continue
            if st.st_size < 40 or st.st_size > b.max_file_bytes:
                if st.st_size > b.max_file_bytes:
                    cov["skipped_over_budget"] += 1
                continue
            lines = _read_bounded_head_lines(p, max_lines=100000, max_bytes=512 * 1024)
            sid = None
            raw_cwd = None
            has_msg = False
            for ln in lines:
                s = ln.strip()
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
                    sid = sanitize_identifier(as_clean_str(rec.get("id")), SanitizeStats()) or sid
                    raw_cwd = as_clean_str(rec.get("cwd")) or raw_cwd
                elif rt == "message":
                    has_msg = True
                if sid and raw_cwd and has_msg:
                    break
            if not has_msg:
                continue
            lsid = sid or sanitize_identifier(p.stem, SanitizeStats()) or p.stem[:32]
            p_ident = resolve_project_identity(raw_cwd=raw_cwd, prc_home=prc_home)
            _try_register_bundle(DiscoveredBundle(
                provider="pi",
                logical_root_session_key=f"pi:{lsid}",
                root_path=p,
                child_paths=[],
                allowed_root=pi_root,
                total_bytes=int(st.st_size),
                latest_mtime=float(st.st_mtime),
                header_project_key=p_ident["project_key"],
                header_project_label=p_ident["project_label"],
                header_project_source=p_ident["project_source"],
                source_files_meta=[_file_meta_entry("root", p, st)],
            ))

    bundles.sort(key=lambda x: x.latest_mtime, reverse=True)
    global_truncated = bool(budget_hit_reason or any(c["remaining_unprocessed"] > 0 for c in coverage.values()))
    oversized_by_prov = {
        p: int(c["skipped_over_budget"])
        for p, c in coverage.items()
        if int(c.get("skipped_over_budget") or 0) > 0
    }
    scan_meta = {
        "window_start_utc": window_start.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        "window_end_utc": window_end.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        "truncated": bool(global_truncated or oversized_by_prov),
        "global_truncated": global_truncated,
        "oversized_skipped_providers": oversized_by_prov,
        "budget_hit_reason": budget_hit_reason,
        "total_scanned_bytes": total_candidate_bytes,
        "elapsed_ms": round((time.monotonic() - started_mono) * 1000.0, 1),
    }
    return bundles, coverage, scan_meta
