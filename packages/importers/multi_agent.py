"""Multi-agent historical session importers for Antigravity/Orca, DeepSeek Harness (DSH),
Gemini CLI, and Pi Coding Agent sessions.

All importers funnel through `packages.importers.canonical` (`sanitize_raw_record`, `build_event`,
`validate_event_sequence`) so every provider automatically enforces:
- Strict hidden-reasoning stripping (`thinking`, `thoughts`, `reasoning` blocks never enter events).
- Full credential/secret redaction & RFC 8785 payload digests.
- Zip-bomb / oversized-file ceilings (64 MiB decompressed cap for `.jsonl.zstd`).
- Draft 2020-12 `prc.events.v1` schema compliance.
"""
from __future__ import annotations

import hashlib
import io
import json
import subprocess
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .canonical import (
    SanitizeStats,
    as_clean_str,
    as_strict_bool,
    as_strict_int,
    build_event,
    is_hidden_token,
    iter_jsonl_bytes,
    make_stable_id,
    read_file_snapshot,
    sanitize_identifier,
    sanitize_project_id,
    sanitize_raw_record,
    sha256_canonical,
)
from .project_identity import (
    extract_candidate_workspace_paths,
    resolve_project_from_candidates,
    resolve_project_identity,
)

MAX_DECOMPRESSED_BYTES = 64 * 1024 * 1024  # 64 MiB hard ceiling for zstd decompression
MAX_RAW_UPLOAD_BYTES = 64 * 1024 * 1024
_FILE_WRITE_TOOLS = frozenset({
    "write_file", "edit_file", "multi_replace_file_content", "replace_file_content",
    "write_to_file", "apply_patch", "Write", "Edit", "MultiEdit", "str_replace_editor",
})


def _ms_or_iso_to_raw_ts(val: Any) -> Any:
    if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 1_000_000_000:
        secs = val / 1000.0 if val > 10_000_000_000 else float(val)
        try:
            return datetime.fromtimestamp(secs, tz=timezone.utc).isoformat().replace("+00:00", "Z")
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(val, str) and val.strip():
        return val.strip()
    return None


def _project_from_cwd(cwd_val: Any) -> str | None:
    if not isinstance(cwd_val, str) or not cwd_val.strip():
        return None
    parts = [p for p in cwd_val.replace("\\", "/").split("/") if p]
    if not parts:
        return None
    return sanitize_project_id(parts[-1], SanitizeStats())


def _read_bounded_snapshot(path: Path, max_bytes: int = MAX_RAW_UPLOAD_BYTES) -> tuple[bytes, str]:
    st = path.stat()
    if st.st_size > max_bytes:
        raise ValueError("RAW_FILE_TOO_LARGE")
    return read_file_snapshot(path)


def read_zstd_bytes_bounded(path: Path, *, max_bytes: int = MAX_DECOMPRESSED_BYTES) -> tuple[bytes, str]:
    """Read raw `.zstd` file bytes, hash compressed artifact, and stream-decompress with a hard ceiling."""
    raw_bytes, file_sha = _read_bounded_snapshot(path, max_bytes=MAX_RAW_UPLOAD_BYTES)
    if path.suffix.lower() != ".zstd" and not raw_bytes.startswith(b"\x28\xb5\x2f\xfd"):
        if len(raw_bytes) > max_bytes:
            raise ValueError("DECOMPRESSED_PAYLOAD_TOO_LARGE")
        return raw_bytes, file_sha

    try:
        from compression import zstd as std_zstd  # Python 3.14+ PEP 784 stdlib

        out = bytearray()
        with std_zstd.ZstdFile(io.BytesIO(raw_bytes), mode="rb") as zf:
            while True:
                chunk = zf.read(65536)
                if not chunk:
                    break
                out.extend(chunk)
                if len(out) > max_bytes:
                    raise ValueError("DECOMPRESSED_PAYLOAD_TOO_LARGE")
        return bytes(out), file_sha
    except ImportError:
        # Streaming bounded subprocess fallback (never buffers unbounded stdout in memory! P1-02)
        proc = subprocess.Popen(
            ["zstd", "-dc", "--"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        out = bytearray()
        write_err: list[Exception] = []

        def _feed() -> None:
            try:
                assert proc.stdin is not None
                proc.stdin.write(raw_bytes)
                proc.stdin.close()
            except Exception as exc:
                write_err.append(exc)

        feeder = threading.Thread(target=_feed, daemon=True)
        feeder.start()
        try:
            assert proc.stdout is not None
            while True:
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break
                out.extend(chunk)
                if len(out) > max_bytes:
                    proc.kill()
                    raise ValueError("DECOMPRESSED_PAYLOAD_TOO_LARGE")
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired as exc:
            proc.kill()
            raise ValueError("ZSTD_DECOMPRESS_TIMEOUT") from exc
        finally:
            feeder.join(timeout=2)
        if proc.returncode != 0:
            raise ValueError("ZSTD_DECOMPRESS_FAILED")
        return bytes(out), file_sha


def _strip_hidden_reasoning_recursive(obj: Any, stats: SanitizeStats, depth: int = 0) -> Any:
    """Recursively strip hidden reasoning blocks (`thought: true` or hidden token type/keys) from nested payloads (P0-06)."""
    if depth > 16:
        return None
    if isinstance(obj, list):
        out_list: list[Any] = []
        for item in obj:
            if isinstance(item, dict):
                bt = as_clean_str(item.get("type")) or ""
                if is_hidden_token(bt) or item.get("thought") is True:
                    stats.omitted_hidden_reasoning += 1
                    continue
            cleaned = _strip_hidden_reasoning_recursive(item, stats, depth + 1)
            if cleaned is not None:
                out_list.append(cleaned)
        return out_list
    if isinstance(obj, dict):
        bt = as_clean_str(obj.get("type")) or ""
        if is_hidden_token(bt) or obj.get("thought") is True:
            stats.omitted_hidden_reasoning += 1
            return None
        out_dict: dict[str, Any] = {}
        for k, v in obj.items():
            if is_hidden_token(k):
                if v not in (None, "", [], {}):
                    stats.omitted_hidden_reasoning += 1
                continue
            out_dict[k] = _strip_hidden_reasoning_recursive(v, stats, depth + 1)
        return out_dict
    return obj


def _extract_text_blocks(content: Any, stats: SanitizeStats) -> str:
    """Extract non-hidden visible text from string, block-list, or nested dict content, counting hidden reasoning blocks."""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        cleaned = _strip_hidden_reasoning_recursive(content, stats)
        if not isinstance(cleaned, dict):
            return ""
        if isinstance(cleaned.get("text"), str) and cleaned["text"].strip():
            return cleaned["text"]
        for k in ("parts", "content", "output", "result"):
            if k in cleaned and cleaned[k] is not None:
                sub = _extract_text_blocks(cleaned[k], stats)
                if sub:
                    return sub
        return ""
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for blk in content:
        if isinstance(blk, str) and blk.strip():
            parts.append(blk)
            continue
        if not isinstance(blk, dict):
            continue
        bt = as_clean_str(blk.get("type")) or ""
        if is_hidden_token(bt) or blk.get("thought") is True:
            stats.omitted_hidden_reasoning += 1
            continue
        txt = blk.get("text") if isinstance(blk.get("text"), str) else blk.get("content")
        if isinstance(txt, str) and txt.strip():
            parts.append(txt)
        elif isinstance(blk.get("parts"), list):
            sub = _extract_text_blocks(blk["parts"], stats)
            if sub:
                parts.append(sub)
    return "\n".join(parts)


def _extract_file_path_from_args(args: Any) -> str | None:
    if not isinstance(args, dict):
        return None
    for k in ("Path", "path", "TargetFile", "file_path", "filePath", "filename"):
        v = args.get(k)
        if isinstance(v, str) and v.strip():
            leaf = v.replace("\\", "/").rstrip("/").split("/")[-1]
            return leaf[:120] if leaf else None
    return None


def _detect_error_from_text(text: str) -> bool:
    low = text[:400].lower()
    return (
        "command exited with code " in low and "code 0" not in low
        or "traceback (most recent call last)" in low
        or low.startswith("error:")
    )


# ---------------------------------------------------------------------------
# 1) Antigravity / Orca (`transcript.jsonl`)
# ---------------------------------------------------------------------------
def import_antigravity(root_path: Path, child_paths: list[Path] | None = None) -> dict[str, Any]:
    """Import Antigravity / Orca `transcript.jsonl` into canonical `prc.events.v1`."""
    del child_paths  # Antigravity transcripts are per-conversation JSONL streams
    root_path = Path(root_path).expanduser().resolve()
    raw_bytes, root_sha = _read_bounded_snapshot(root_path, max_bytes=MAX_RAW_UPLOAD_BYTES)
    rows, integrity, _ = iter_jsonl_bytes(raw_bytes)

    # Derive stable session_id from `<conv_id>/.system_generated/logs/transcript.jsonl` when present
    parts = root_path.parts
    conv_id: str | None = None
    for idx, seg in enumerate(parts):
        if seg == ".system_generated" and idx > 0:
            conv_id = parts[idx - 1]
            break
    run_id = sanitize_identifier(conv_id or f"agy_{root_sha[:16]}", SanitizeStats()) or f"agy_{root_sha[:16]}"
    source_id = f"antigravity:{root_sha[:24]}"

    # Extract workspace paths strictly in-memory BEFORE sanitization to resolve real `project_key` (P0-03)
    cand_paths: list[str] = []
    for _, _, rr in rows[:80]:
        if len(cand_paths) >= 12:
            break
        rt_pre = (as_clean_str(rr.get("type")) or "").upper()
        if rt_pre in ("USER_INPUT", "SYSTEM_MESSAGE"):
            cand_paths.extend(extract_candidate_workspace_paths(rr.get("content"), max_paths=4))
        elif rt_pre == "PLANNER_RESPONSE" and isinstance(rr.get("tool_calls"), list):
            for tc in rr["tool_calls"][:8]:
                if isinstance(tc, dict):
                    cand_paths.extend(extract_candidate_workspace_paths(tc.get("arguments"), max_paths=3))
                    cand_paths.extend(extract_candidate_workspace_paths(tc.get("args"), max_paths=3))
    proj_ident = resolve_project_from_candidates(cand_paths)
    project_id = proj_ident["project_label"]

    events: list[dict[str, Any]] = []
    ordinal = 0
    turn_seq = 0
    current_turn_id: str | None = None
    current_turn_occ: str | None = None
    pending_calls: list[tuple[str, str, str | None]] = []  # (call_id, tool_name, file_path)

    events.append(build_event(
        source_id=source_id,
        provider="antigravity",
        ingest_mode="manual_import",
        integrity=integrity,
        record_ordinal=ordinal,
        event_id=f"{source_id}:start",
        run_id=run_id,
        session_id=run_id,
        project_id=project_id,
        agent_id="root",
        ev_type="session_start",
        payload={
            "source_format": "antigravity_transcript_jsonl",
            "project_key": proj_ident["project_key"],
            "project_label": proj_ident["project_label"],
            "project_source": proj_ident["project_source"],
        },
        line=1,
        byte_offset=0,
        source_sha256=root_sha,
    ))
    ordinal += 1

    for lineno, byte_offset, raw_rec in rows:
        rec_stats = SanitizeStats()
        # Explicitly strip hidden `thinking` field BEFORE sanitization and record omission count
        raw_clean_copy = dict(raw_rec)
        if "thinking" in raw_clean_copy:
            if raw_clean_copy.get("thinking"):
                rec_stats.omitted_hidden_reasoning += 1
            raw_clean_copy.pop("thinking", None)

        clean_rec, s_stats = sanitize_raw_record(raw_clean_copy)
        rec_stats.merge_from(s_stats)
        if not isinstance(clean_rec, dict):
            continue

        rtype = (as_clean_str(clean_rec.get("type")) or "").upper()
        rsrc = (as_clean_str(clean_rec.get("source")) or "").upper()
        raw_ts = _ms_or_iso_to_raw_ts(clean_rec.get("created_at"))
        content_raw = raw_clean_copy.get("content")
        content_clean = as_clean_str(clean_rec.get("content")) or ""
        verbatim_ok = (
            isinstance(content_raw, str)
            and bool(content_clean)
            and content_clean == content_raw
            and not rec_stats.redacted
            and not rec_stats.truncated
        )

        if rtype == "USER_INPUT" or (rsrc == "USER_EXPLICIT" and content_clean):
            turn_seq += 1
            current_turn_id = f"t{turn_seq}"
            current_turn_occ = f"t{turn_seq}:occ1"
            pending_calls.clear()
            events.append(build_event(
                source_id=source_id,
                provider="antigravity",
                ingest_mode="manual_import",
                integrity=integrity,
                record_ordinal=ordinal,
                event_id=f"{source_id}:L{lineno}:turn",
                run_id=run_id,
                session_id=run_id,
                project_id=project_id,
                agent_id="root",
                turn_id=current_turn_id,
                turn_occurrence_id=current_turn_occ,
                raw_ts=raw_ts,
                ev_type="turn_start",
                payload={"turn_index": turn_seq},
                line=lineno,
                byte_offset=byte_offset,
                source_sha256=root_sha,
            ))
            ordinal += 1
            events.append(build_event(
                source_id=source_id,
                provider="antigravity",
                ingest_mode="manual_import",
                integrity=integrity,
                record_ordinal=ordinal,
                event_id=f"{source_id}:L{lineno}:user",
                run_id=run_id,
                session_id=run_id,
                project_id=project_id,
                agent_id="root",
                turn_id=current_turn_id,
                turn_occurrence_id=current_turn_occ,
                raw_ts=raw_ts,
                ev_type="user_input",
                payload={"text": content_clean or "(empty user input)"},
                line=lineno,
                byte_offset=byte_offset,
                verbatim_fields=["text"] if verbatim_ok else [],
                extra_stats=rec_stats,
                source_sha256=root_sha,
            ))
            ordinal += 1
            continue

        if rtype == "PLANNER_RESPONSE":
            if current_turn_id is None:
                turn_seq += 1
                current_turn_id = f"t{turn_seq}"
                current_turn_occ = f"t{turn_seq}:occ1"
            if content_clean.strip():
                events.append(build_event(
                    source_id=source_id,
                    provider="antigravity",
                    ingest_mode="manual_import",
                    integrity=integrity,
                    record_ordinal=ordinal,
                    event_id=f"{source_id}:L{lineno}:asst",
                    run_id=run_id,
                    session_id=run_id,
                    project_id=project_id,
                    agent_id="root",
                    turn_id=current_turn_id,
                    turn_occurrence_id=current_turn_occ,
                    raw_ts=raw_ts,
                    ev_type="assistant_message",
                    payload={"text": content_clean},
                    line=lineno,
                    byte_offset=byte_offset,
                    verbatim_fields=["text"] if verbatim_ok else [],
                    extra_stats=rec_stats,
                    source_sha256=root_sha,
                ))
                ordinal += 1

            tcs = clean_rec.get("tool_calls")
            if isinstance(tcs, list):
                for tc_idx, tc in enumerate(tcs):
                    if not isinstance(tc, dict):
                        continue
                    tname = as_clean_str(tc.get("name")) or "tool"
                    targs = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                    call_id = f"agy_L{lineno}_{tc_idx}"
                    fpath = _extract_file_path_from_args(targs)
                    pending_calls.append((call_id, tname, fpath))

                    if tname == "invoke_subagent":
                        sub_role = as_clean_str(targs.get("Role") or targs.get("TypeName")) or f"sub_{tc_idx}"
                        sub_prompt = as_clean_str(targs.get("Prompt")) or ""
                        events.append(build_event(
                            source_id=source_id,
                            provider="antigravity",
                            ingest_mode="manual_import",
                            integrity=integrity,
                            record_ordinal=ordinal,
                            event_id=f"{source_id}:L{lineno}:sub:{tc_idx}",
                            run_id=run_id,
                            session_id=run_id,
                            project_id=project_id,
                            agent_id="root",
                            turn_id=current_turn_id,
                            turn_occurrence_id=current_turn_occ,
                            raw_ts=raw_ts,
                            ev_type="subagent_dispatch",
                            payload={
                                "tool_name": tname,
                                "tool_call_id": call_id,
                                "dispatch_prompt": sub_prompt or None,
                                "dispatch_status": "PLAINTEXT" if sub_prompt else "UNAVAILABLE",
                            },
                            lineage={
                                "parent_run_id": run_id,
                                "parent_agent_id": "root",
                                "child_agent_id": sanitize_identifier(sub_role, SanitizeStats()),
                                "dispatch_id": call_id,
                                "link_basis": "EXPLICIT_TOOL_CALL_ID",
                                "link_strength": "PROVISIONAL",
                            },
                            line=lineno,
                            byte_offset=byte_offset,
                            source_sha256=root_sha,
                        ))
                        ordinal += 1
                    else:
                        pl: dict[str, Any] = {
                            "tool_name": tname,
                            "tool_call_id": call_id,
                            "args": targs,
                        }
                        if fpath and tname in _FILE_WRITE_TOOLS:
                            pl["file_path"] = fpath
                            pl["file_op"] = "edit" if "edit" in tname else "write"
                            pl["file_evidence_level"] = "REQUESTED"
                        events.append(build_event(
                            source_id=source_id,
                            provider="antigravity",
                            ingest_mode="manual_import",
                            integrity=integrity,
                            record_ordinal=ordinal,
                            event_id=f"{source_id}:L{lineno}:tc:{tc_idx}",
                            run_id=run_id,
                            session_id=run_id,
                            project_id=project_id,
                            agent_id="root",
                            turn_id=current_turn_id,
                            turn_occurrence_id=current_turn_occ,
                            raw_ts=raw_ts,
                            ev_type="tool_start",
                            payload=pl,
                            line=lineno,
                            byte_offset=byte_offset,
                            source_sha256=root_sha,
                        ))
                        ordinal += 1
            continue

        if rtype == "GENERIC":
            if current_turn_id is None:
                turn_seq += 1
                current_turn_id = f"t{turn_seq}"
                current_turn_occ = f"t{turn_seq}:occ1"
            exit_code = as_strict_int(clean_rec.get("exit_code"))
            err_field = clean_rec.get("error")
            status_str = (as_clean_str(clean_rec.get("status")) or "").upper()
            is_err = bool(
                (isinstance(err_field, str) and err_field.strip())
                or (isinstance(exit_code, int) and exit_code != 0)
                or status_str in ("ERROR", "FAILED")
                or _detect_error_from_text(content_clean)
            )
            call_id, tname, fpath = pending_calls.pop(0) if pending_calls else (f"agy_res_L{lineno}", "tool", None)
            res_text = content_clean or (as_clean_str(err_field) if isinstance(err_field, str) else "") or ""
            pl_end: dict[str, Any] = {
                "tool_name": tname,
                "tool_call_id": call_id,
                "is_error": is_err,
                "result_text": res_text,
            }
            if isinstance(exit_code, int):
                pl_end["exit_code"] = exit_code
            if fpath and tname in _FILE_WRITE_TOOLS and not is_err:
                pl_end["file_path"] = fpath
                pl_end["file_op"] = "edit" if "edit" in tname else "write"
                pl_end["file_evidence_level"] = "TOOL_REPORTED_OK"
            events.append(build_event(
                source_id=source_id,
                provider="antigravity",
                ingest_mode="manual_import",
                integrity=integrity,
                record_ordinal=ordinal,
                event_id=f"{source_id}:L{lineno}:tr",
                run_id=run_id,
                session_id=run_id,
                project_id=project_id,
                agent_id="root",
                turn_id=current_turn_id,
                turn_occurrence_id=current_turn_occ,
                raw_ts=raw_ts,
                ev_type="tool_end",
                payload=pl_end,
                line=lineno,
                byte_offset=byte_offset,
                verbatim_fields=["result_text"] if (verbatim_ok and res_text == content_clean) else [],
                extra_stats=rec_stats,
                source_sha256=root_sha,
            ))
            ordinal += 1
            continue

        # SYSTEM_MESSAGE or unknown lines
        events.append(build_event(
            source_id=source_id,
            provider="antigravity",
            ingest_mode="manual_import",
            integrity=integrity,
            record_ordinal=ordinal,
            event_id=f"{source_id}:L{lineno}:sys",
            run_id=run_id,
            session_id=run_id,
            project_id=project_id,
            agent_id="root",
            turn_id=current_turn_id,
            turn_occurrence_id=current_turn_occ,
            raw_ts=raw_ts,
            ev_type="unknown_event",
            payload={"raw_record_type": rtype or "UNKNOWN"},
            line=lineno,
            byte_offset=byte_offset,
            extra_stats=rec_stats,
            source_sha256=root_sha,
        ))
        ordinal += 1

    return {
        "source_id": source_id,
        "run_id": run_id,
        "provider": "antigravity",
        "project_id": project_id,
        "project_key": proj_ident["project_key"],
        "project_label": proj_ident["project_label"],
        "project_source": proj_ident["project_source"],
        "source_sha256": root_sha,
        "integrity": integrity,
        "events": events,
    }


# ---------------------------------------------------------------------------
# 2) DeepSeek Harness (`dsh` — `session.v4.jsonl.zstd` or plain `.jsonl`)
# ---------------------------------------------------------------------------
def import_dsh(root_path: Path, child_paths: list[Path] | None = None) -> dict[str, Any]:
    """Import DeepSeek Harness (`dsh`) v4 JSONL or Zstandard-compressed `.jsonl.zstd`."""
    del child_paths
    root_path = Path(root_path).expanduser().resolve()
    raw_bytes, root_sha = read_zstd_bytes_bounded(root_path)
    rows, integrity, _ = iter_jsonl_bytes(raw_bytes)

    source_id = f"dsh:{root_sha[:24]}"
    run_id = sanitize_identifier(root_path.parent.name if root_path.name.startswith("session.") else root_path.stem, SanitizeStats()) or f"dsh_{root_sha[:16]}"
    raw_cwd: str | None = None

    # First pass for session metadata header
    for _, _, r in rows[:10]:
        if as_clean_str(r.get("type")) == "session":
            sid = as_clean_str(r.get("id"))
            if sid and sid.strip():
                run_id = sanitize_identifier(sid.strip(), SanitizeStats()) or run_id
            cwd_v = as_clean_str(r.get("cwd"))
            if cwd_v and cwd_v.strip():
                raw_cwd = cwd_v.strip()
            break

    proj_ident = resolve_project_identity(raw_cwd=raw_cwd)
    project_id = proj_ident["project_label"]

    events: list[dict[str, Any]] = []
    ordinal = 0
    turn_seq = 0
    current_turn_id: str | None = None
    current_turn_occ: str | None = None
    call_name_by_id: dict[str, str] = {}

    for lineno, byte_offset, raw_rec in rows:
        rec_stats = SanitizeStats()
        # Strip any hidden reasoning/thinking blocks inside assistant/message before sanitizing
        rtype = as_clean_str(raw_rec.get("type")) or ""
        raw_ts = _ms_or_iso_to_raw_ts(raw_rec.get("time") or raw_rec.get("createdAt"))

        if rtype == "session":
            events.append(build_event(
                source_id=source_id,
                provider="dsh",
                ingest_mode="manual_import",
                integrity=integrity,
                record_ordinal=ordinal,
                event_id=f"{source_id}:L{lineno}:start",
                run_id=run_id,
                session_id=run_id,
                project_id=project_id,
                agent_id="root",
                raw_ts=raw_ts,
                ev_type="session_start",
                payload={
                    "version": as_strict_int(raw_rec.get("version")) or 4,
                    "project_key": proj_ident["project_key"],
                    "project_label": proj_ident["project_label"],
                    "project_source": proj_ident["project_source"],
                },
                line=lineno,
                byte_offset=byte_offset,
                source_sha256=root_sha,
            ))
            ordinal += 1
            continue

        data_raw = raw_rec.get("data") if isinstance(raw_rec.get("data"), dict) else {}

        if rtype == "turn/start":
            t_num = as_strict_int(data_raw.get("turn"))
            turn_seq = t_num if isinstance(t_num, int) and t_num > 0 else (turn_seq + 1)
            current_turn_id = f"t{turn_seq}"
            current_turn_occ = f"t{turn_seq}:occ1"
            events.append(build_event(
                source_id=source_id,
                provider="dsh",
                ingest_mode="manual_import",
                integrity=integrity,
                record_ordinal=ordinal,
                event_id=f"{source_id}:L{lineno}:ts",
                run_id=run_id,
                session_id=run_id,
                project_id=project_id,
                agent_id="root",
                turn_id=current_turn_id,
                turn_occurrence_id=current_turn_occ,
                raw_ts=raw_ts,
                ev_type="turn_start",
                payload={"turn_index": turn_seq},
                line=lineno,
                byte_offset=byte_offset,
                source_sha256=root_sha,
            ))
            ordinal += 1
            continue

        if rtype == "turn/end":
            reason_obj = data_raw.get("reason") if isinstance(data_raw.get("reason"), dict) else {}
            stop_reason = as_clean_str(reason_obj.get("kind")) or "completed"
            events.append(build_event(
                source_id=source_id,
                provider="dsh",
                ingest_mode="manual_import",
                integrity=integrity,
                record_ordinal=ordinal,
                event_id=f"{source_id}:L{lineno}:te",
                run_id=run_id,
                session_id=run_id,
                project_id=project_id,
                agent_id="root",
                turn_id=current_turn_id,
                turn_occurrence_id=current_turn_occ,
                raw_ts=raw_ts,
                ev_type="turn_end",
                payload={"stop_reason": stop_reason},
                line=lineno,
                byte_offset=byte_offset,
                source_sha256=root_sha,
            ))
            ordinal += 1
            continue

        if rtype == "user/message":
            src_obj = data_raw.get("source") if isinstance(data_raw.get("source"), dict) else {}
            src_kind = (as_clean_str(src_obj.get("kind")) or "").strip().lower()
            txt = _extract_text_blocks(data_raw.get("content"), rec_stats)
            if src_kind and src_kind != "user":
                # DSH native harness injections (`user-approval`, `agent-instructions`, `runtime-context`,
                # `skill-catalog`, `time-context`, `tool-jobs`) are NOT human turns — record honestly without
                # polluting Work `initial_goal` or splitting human stages!
                events.append(build_event(
                    source_id=source_id,
                    provider="dsh",
                    ingest_mode="manual_import",
                    integrity=integrity,
                    record_ordinal=ordinal,
                    event_id=f"{source_id}:L{lineno}:sys",
                    run_id=run_id,
                    session_id=run_id,
                    project_id=project_id,
                    agent_id="root",
                    turn_id=current_turn_id,
                    turn_occurrence_id=current_turn_occ,
                    raw_ts=raw_ts,
                    ev_type="unknown_event",
                    payload={"raw_record_type": f"dsh_harness:{src_kind}"},
                    line=lineno,
                    byte_offset=byte_offset,
                    extra_stats=rec_stats,
                    source_sha256=root_sha,
                ))
                ordinal += 1
                continue
            if current_turn_id is None:
                turn_seq += 1
                current_turn_id = f"t{turn_seq}"
                current_turn_occ = f"t{turn_seq}:occ1"
            events.append(build_event(
                source_id=source_id,
                provider="dsh",
                ingest_mode="manual_import",
                integrity=integrity,
                record_ordinal=ordinal,
                event_id=f"{source_id}:L{lineno}:u",
                run_id=run_id,
                session_id=run_id,
                project_id=project_id,
                agent_id="root",
                turn_id=current_turn_id,
                turn_occurrence_id=current_turn_occ,
                raw_ts=raw_ts,
                ev_type="user_input",
                payload={"text": txt or "(empty user message)"},
                provenance={"channel": "imported_log", "actor": "human", "trust_level": "OBSERVED_RUNTIME", "is_machine_relay": False, "relay_reason": None},
                line=lineno,
                byte_offset=byte_offset,
                verbatim_fields=["text"] if txt else [],
                extra_stats=rec_stats,
                source_sha256=root_sha,
            ))
            ordinal += 1
            continue

        if rtype == "assistant/message":
            msg = data_raw.get("message") if isinstance(data_raw.get("message"), dict) else {}
            txt = _extract_text_blocks(msg.get("content"), rec_stats)
            if txt.strip():
                events.append(build_event(
                    source_id=source_id,
                    provider="dsh",
                    ingest_mode="manual_import",
                    integrity=integrity,
                    record_ordinal=ordinal,
                    event_id=f"{source_id}:L{lineno}:a",
                    run_id=run_id,
                    session_id=run_id,
                    project_id=project_id,
                    agent_id="root",
                    turn_id=current_turn_id,
                    turn_occurrence_id=current_turn_occ,
                    raw_ts=raw_ts,
                    ev_type="assistant_message",
                    payload={"text": txt},
                    line=lineno,
                    byte_offset=byte_offset,
                    verbatim_fields=["text"],
                    extra_stats=rec_stats,
                    source_sha256=root_sha,
                ))
                ordinal += 1
            continue

        if rtype == "tool/call":
            call_id = as_clean_str(data_raw.get("callId")) or f"dsh_call_L{lineno}"
            tname = as_clean_str(data_raw.get("name")) or "tool"
            call_name_by_id[call_id] = tname
            raw_args = data_raw.get("arguments")
            parsed_args: Any = {}
            if isinstance(raw_args, str) and raw_args.strip():
                try:
                    parsed_args = json.loads(raw_args)
                except Exception:
                    parsed_args = {"raw": raw_args}
            elif isinstance(raw_args, dict):
                parsed_args = raw_args
            pl_tc: dict[str, Any] = {
                "tool_name": tname,
                "tool_call_id": call_id,
                "args": parsed_args if isinstance(parsed_args, dict) else {"value": parsed_args},
            }
            fpath = _extract_file_path_from_args(parsed_args)
            if fpath and tname in _FILE_WRITE_TOOLS:
                pl_tc["file_path"] = fpath
                pl_tc["file_op"] = "edit" if "edit" in tname.lower() else "write"
                pl_tc["file_evidence_level"] = "REQUESTED"
            events.append(build_event(
                source_id=source_id,
                provider="dsh",
                ingest_mode="manual_import",
                integrity=integrity,
                record_ordinal=ordinal,
                event_id=f"{source_id}:L{lineno}:tc",
                run_id=run_id,
                session_id=run_id,
                project_id=project_id,
                agent_id="root",
                turn_id=current_turn_id,
                turn_occurrence_id=current_turn_occ,
                raw_ts=raw_ts,
                ev_type="tool_start",
                payload=pl_tc,
                line=lineno,
                byte_offset=byte_offset,
                extra_stats=rec_stats,
                source_sha256=root_sha,
            ))
            ordinal += 1
            continue

        if rtype == "tool/result":
            msg = data_raw.get("message") if isinstance(data_raw.get("message"), dict) else {}
            call_id = as_clean_str(msg.get("toolCallId")) or f"dsh_res_L{lineno}"
            tname = call_name_by_id.get(call_id, "tool")
            res_txt = _extract_text_blocks(msg.get("content"), rec_stats)
            is_err = bool(as_strict_bool(msg.get("isError"))) or _detect_error_from_text(res_txt)
            events.append(build_event(
                source_id=source_id,
                provider="dsh",
                ingest_mode="manual_import",
                integrity=integrity,
                record_ordinal=ordinal,
                event_id=f"{source_id}:L{lineno}:tr",
                run_id=run_id,
                session_id=run_id,
                project_id=project_id,
                agent_id="root",
                turn_id=current_turn_id,
                turn_occurrence_id=current_turn_occ,
                raw_ts=raw_ts,
                ev_type="tool_end",
                payload={
                    "tool_name": tname,
                    "tool_call_id": call_id,
                    "is_error": is_err,
                    "result_text": res_txt,
                },
                line=lineno,
                byte_offset=byte_offset,
                verbatim_fields=["result_text"] if res_txt else [],
                extra_stats=rec_stats,
                source_sha256=root_sha,
            ))
            ordinal += 1
            continue

        if rtype == "job/registered" and as_clean_str(data_raw.get("kind")) in ("subagent", "agent"):
            jid = as_clean_str(data_raw.get("jobId")) or f"job_L{lineno}"
            lbl = as_clean_str(data_raw.get("label")) or jid
            tc_obj = data_raw.get("toolCall") if isinstance(data_raw.get("toolCall"), dict) else {}
            cid = as_clean_str(tc_obj.get("callId")) or jid
            events.append(build_event(
                source_id=source_id,
                provider="dsh",
                ingest_mode="manual_import",
                integrity=integrity,
                record_ordinal=ordinal,
                event_id=f"{source_id}:L{lineno}:sub",
                run_id=run_id,
                session_id=run_id,
                project_id=project_id,
                agent_id="root",
                turn_id=current_turn_id,
                turn_occurrence_id=current_turn_occ,
                raw_ts=raw_ts,
                ev_type="subagent_dispatch",
                payload={
                    "tool_name": "dsh_subagent",
                    "tool_call_id": cid,
                    "dispatch_prompt": lbl,
                    "dispatch_status": "PLAINTEXT",
                },
                lineage={
                    "parent_run_id": run_id,
                    "parent_agent_id": "root",
                    "child_agent_id": sanitize_identifier(jid, SanitizeStats()),
                    "dispatch_id": cid,
                    "link_basis": "EXPLICIT_TOOL_CALL_ID",
                    "link_strength": "PROVISIONAL",
                },
                line=lineno,
                byte_offset=byte_offset,
                source_sha256=root_sha,
            ))
            ordinal += 1
            continue

    if not events:
        raise ValueError("DSH_EMPTY_EVENT_STREAM")

    return {
        "source_id": source_id,
        "run_id": run_id,
        "provider": "dsh",
        "project_id": project_id,
        "project_key": proj_ident["project_key"],
        "project_label": proj_ident["project_label"],
        "project_source": proj_ident["project_source"],
        "source_sha256": root_sha,
        "integrity": integrity,
        "events": events,
    }


# ---------------------------------------------------------------------------
# 3) Gemini CLI (`~/.gemini/tmp/<project>/chats/session-*.json`)
# ---------------------------------------------------------------------------
def import_gemini_cli(root_path: Path, child_paths: list[Path] | None = None) -> dict[str, Any]:
    """Import Gemini CLI JSON session (`messages: [{type: 'user'|'gemini', content, thoughts, toolCalls}]`)."""
    del child_paths
    root_path = Path(root_path).expanduser().resolve()
    raw_bytes, root_sha = _read_bounded_snapshot(root_path, max_bytes=MAX_RAW_UPLOAD_BYTES)
    try:
        doc = json.loads(raw_bytes.decode("utf-8"))
    except Exception as exc:
        raise ValueError("INVALID_GEMINI_CLI_JSON") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("messages"), list):
        raise ValueError("INVALID_GEMINI_CLI_SCHEMA")

    source_id = f"gemini_cli:{root_sha[:24]}"
    run_id = sanitize_identifier(doc.get("sessionId") or root_path.stem, SanitizeStats()) or f"gemini_{root_sha[:16]}"
    raw_cwd = as_clean_str(doc.get("cwd") or doc.get("workspacePath"))
    fb_label = root_path.parent.parent.name if (root_path.parent.name == "chats" and root_path.parent.parent.name) else None
    proj_ident = resolve_project_identity(raw_cwd=raw_cwd, fallback_label=fb_label)
    project_id = proj_ident["project_label"]

    events: list[dict[str, Any]] = []
    ordinal = 0
    turn_seq = 0
    current_turn_id: str | None = None
    current_turn_occ: str | None = None

    events.append(build_event(
        source_id=source_id,
        provider="gemini_cli",
        ingest_mode="manual_import",
        integrity="COMPLETE",
        record_ordinal=ordinal,
        event_id=f"{source_id}:start",
        run_id=run_id,
        session_id=run_id,
        project_id=project_id,
        agent_id="root",
        raw_ts=_ms_or_iso_to_raw_ts(doc.get("startTime")),
        ev_type="session_start",
        payload={
            "source_format": "gemini_cli_chat_json",
            "project_key": proj_ident["project_key"],
            "project_label": proj_ident["project_label"],
            "project_source": proj_ident["project_source"],
        },
        line=1,
        byte_offset=0,
        source_sha256=root_sha,
    ))
    ordinal += 1

    for m_idx, raw_msg in enumerate(doc["messages"], start=1):
        if not isinstance(raw_msg, dict):
            continue
        rec_stats = SanitizeStats()
        msg_copy = dict(raw_msg)
        # Strictly strip hidden `thoughts` BEFORE sanitizing
        thoughts = msg_copy.pop("thoughts", None)
        if thoughts:
            rec_stats.omitted_hidden_reasoning += len(thoughts) if isinstance(thoughts, list) else 1

        mtype = (as_clean_str(msg_copy.get("type")) or "").lower()
        raw_ts = _ms_or_iso_to_raw_ts(msg_copy.get("timestamp"))
        txt = _extract_text_blocks(msg_copy.get("content"), rec_stats)

        if mtype == "user":
            turn_seq += 1
            current_turn_id = f"t{turn_seq}"
            current_turn_occ = f"t{turn_seq}:occ1"
            events.append(build_event(
                source_id=source_id,
                provider="gemini_cli",
                ingest_mode="manual_import",
                integrity="COMPLETE",
                record_ordinal=ordinal,
                event_id=f"{source_id}:M{m_idx}:turn",
                run_id=run_id,
                session_id=run_id,
                project_id=project_id,
                agent_id="root",
                turn_id=current_turn_id,
                turn_occurrence_id=current_turn_occ,
                raw_ts=raw_ts,
                ev_type="turn_start",
                payload={"turn_index": turn_seq},
                line=m_idx,
                source_sha256=root_sha,
            ))
            ordinal += 1
            events.append(build_event(
                source_id=source_id,
                provider="gemini_cli",
                ingest_mode="manual_import",
                integrity="COMPLETE",
                record_ordinal=ordinal,
                event_id=f"{source_id}:M{m_idx}:u",
                run_id=run_id,
                session_id=run_id,
                project_id=project_id,
                agent_id="root",
                turn_id=current_turn_id,
                turn_occurrence_id=current_turn_occ,
                raw_ts=raw_ts,
                ev_type="user_input",
                payload={"text": txt or "(empty user input)"},
                line=m_idx,
                verbatim_fields=["text"] if txt else [],
                extra_stats=rec_stats,
                source_sha256=root_sha,
            ))
            ordinal += 1
            continue

        if mtype in ("gemini", "model", "assistant"):
            if current_turn_id is None:
                turn_seq += 1
                current_turn_id = f"t{turn_seq}"
                current_turn_occ = f"t{turn_seq}:occ1"
            tcs = msg_copy.get("toolCalls")
            if isinstance(tcs, list):
                for tc_idx, tc in enumerate(tcs):
                    if not isinstance(tc, dict):
                        continue
                    call_id = as_clean_str(tc.get("id")) or f"gem_M{m_idx}_{tc_idx}"
                    tname = as_clean_str(tc.get("name")) or "tool"
                    targs = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                    events.append(build_event(
                        source_id=source_id,
                        provider="gemini_cli",
                        ingest_mode="manual_import",
                        integrity="COMPLETE",
                        record_ordinal=ordinal,
                        event_id=f"{source_id}:M{m_idx}:tc:{tc_idx}",
                        run_id=run_id,
                        session_id=run_id,
                        project_id=project_id,
                        agent_id="root",
                        turn_id=current_turn_id,
                        turn_occurrence_id=current_turn_occ,
                        raw_ts=raw_ts,
                        ev_type="tool_start",
                        payload={"tool_name": tname, "tool_call_id": call_id, "args": targs},
                        line=m_idx,
                        source_sha256=root_sha,
                    ))
                    ordinal += 1
                    res_val = tc.get("result")
                    has_res = res_val is not None
                    tc_stats = SanitizeStats()
                    if isinstance(res_val, (str, list)):
                        res_txt = _extract_text_blocks(res_val, tc_stats)
                    elif has_res:
                        clean_res_val = _strip_hidden_reasoning_recursive(res_val, tc_stats)
                        res_txt = json.dumps(clean_res_val, ensure_ascii=False) if clean_res_val is not None else ""
                    else:
                        res_txt = ""
                    st_str = (as_clean_str(tc.get("status")) or "").lower()
                    if st_str in ("error", "failed", "cancelled") or (res_txt and _detect_error_from_text(res_txt)):
                        is_err: bool | None = True
                        verif_st = "UNVERIFIED"
                    elif st_str in ("ok", "success", "succeeded", "completed") or (has_res and st_str not in ("pending", "running", "in_progress", "unknown")):
                        is_err = False
                        verif_st = "TOOL_REPORTED_OK"
                    else:
                        # Never fabricate is_error=False when Gemini toolCall has no result & no terminal ok status! (P1-06)
                        is_err = None
                        verif_st = "UNVERIFIED"
                    events.append(build_event(
                        source_id=source_id,
                        provider="gemini_cli",
                        ingest_mode="manual_import",
                        integrity="COMPLETE",
                        record_ordinal=ordinal,
                        event_id=f"{source_id}:M{m_idx}:tr:{tc_idx}",
                        run_id=run_id,
                        session_id=run_id,
                        project_id=project_id,
                        agent_id="root",
                        turn_id=current_turn_id,
                        turn_occurrence_id=current_turn_occ,
                        raw_ts=raw_ts,
                        ev_type="tool_end",
                        payload={
                            "tool_name": tname,
                            "tool_call_id": call_id,
                            "is_error": is_err,
                            "result_text": res_txt,
                        },
                        verification_status=verif_st,
                        line=m_idx,
                        verbatim_fields=["result_text"] if (res_txt and tc_stats.omitted_hidden_reasoning == 0) else [],
                        extra_stats=tc_stats,
                        source_sha256=root_sha,
                    ))
                    ordinal += 1
            if txt.strip():
                events.append(build_event(
                    source_id=source_id,
                    provider="gemini_cli",
                    ingest_mode="manual_import",
                    integrity="COMPLETE",
                    record_ordinal=ordinal,
                    event_id=f"{source_id}:M{m_idx}:a",
                    run_id=run_id,
                    session_id=run_id,
                    project_id=project_id,
                    agent_id="root",
                    turn_id=current_turn_id,
                    turn_occurrence_id=current_turn_occ,
                    raw_ts=raw_ts,
                    ev_type="assistant_message",
                    payload={"text": txt},
                    line=m_idx,
                    verbatim_fields=["text"],
                    extra_stats=rec_stats,
                    source_sha256=root_sha,
                ))
                ordinal += 1

    return {
        "source_id": source_id,
        "run_id": run_id,
        "provider": "gemini_cli",
        "project_id": project_id,
        "project_key": proj_ident["project_key"],
        "project_label": proj_ident["project_label"],
        "project_source": proj_ident["project_source"],
        "source_sha256": root_sha,
        "integrity": "COMPLETE",
        "events": events,
    }


# ---------------------------------------------------------------------------
# 4) Pi Coding Agent Historical Sessions (`~/.pi/agent/sessions/**/*.jsonl`)
# ---------------------------------------------------------------------------
def import_pi_session(root_path: Path, child_paths: list[Path] | None = None) -> dict[str, Any]:
    """Import Pi Coding Agent historical JSONL session (`~/.pi/agent/sessions/<proj>/*.jsonl`)."""
    del child_paths
    root_path = Path(root_path).expanduser().resolve()
    raw_bytes, root_sha = _read_bounded_snapshot(root_path, max_bytes=MAX_RAW_UPLOAD_BYTES)
    rows, integrity, _ = iter_jsonl_bytes(raw_bytes)

    source_id = f"pi:{root_sha[:24]}"
    run_id = sanitize_identifier(root_path.stem, SanitizeStats()) or f"pi_{root_sha[:16]}"
    raw_cwd: str | None = None

    for _, _, r in rows[:10]:
        if as_clean_str(r.get("type")) == "session":
            sid = as_clean_str(r.get("id"))
            if sid and sid.strip():
                run_id = sanitize_identifier(sid.strip(), SanitizeStats()) or run_id
            cwd_v = as_clean_str(r.get("cwd"))
            if cwd_v and cwd_v.strip():
                raw_cwd = cwd_v.strip()
            break

    proj_ident = resolve_project_identity(raw_cwd=raw_cwd)
    project_id = proj_ident["project_label"]

    events: list[dict[str, Any]] = []
    ordinal = 0
    turn_seq = 0
    current_turn_id: str | None = None
    current_turn_occ: str | None = None
    call_names: dict[str, str] = {}

    for lineno, byte_offset, raw_rec in rows:
        rec_stats = SanitizeStats()
        rtype = as_clean_str(raw_rec.get("type")) or ""
        raw_ts = _ms_or_iso_to_raw_ts(raw_rec.get("timestamp"))

        if rtype == "session":
            events.append(build_event(
                source_id=source_id,
                provider="pi",
                ingest_mode="manual_import",
                integrity=integrity,
                record_ordinal=ordinal,
                event_id=f"{source_id}:L{lineno}:start",
                run_id=run_id,
                session_id=run_id,
                project_id=project_id,
                agent_id="root",
                raw_ts=raw_ts,
                ev_type="session_start",
                payload={
                    "source_format": "pi_agent_session_jsonl",
                    "project_key": proj_ident["project_key"],
                    "project_label": proj_ident["project_label"],
                    "project_source": proj_ident["project_source"],
                },
                line=lineno,
                byte_offset=byte_offset,
                source_sha256=root_sha,
            ))
            ordinal += 1
            continue

        if rtype != "message":
            continue
        msg = raw_rec.get("message") if isinstance(raw_rec.get("message"), dict) else {}
        role = (as_clean_str(msg.get("role")) or "").lower()
        content = msg.get("content")

        if role == "user":
            turn_seq += 1
            current_turn_id = f"t{turn_seq}"
            current_turn_occ = f"t{turn_seq}:occ1"
            txt = _extract_text_blocks(content, rec_stats)
            events.append(build_event(
                source_id=source_id,
                provider="pi",
                ingest_mode="manual_import",
                integrity=integrity,
                record_ordinal=ordinal,
                event_id=f"{source_id}:L{lineno}:turn",
                run_id=run_id,
                session_id=run_id,
                project_id=project_id,
                agent_id="root",
                turn_id=current_turn_id,
                turn_occurrence_id=current_turn_occ,
                raw_ts=raw_ts,
                ev_type="turn_start",
                payload={"turn_index": turn_seq},
                line=lineno,
                byte_offset=byte_offset,
                source_sha256=root_sha,
            ))
            ordinal += 1
            events.append(build_event(
                source_id=source_id,
                provider="pi",
                ingest_mode="manual_import",
                integrity=integrity,
                record_ordinal=ordinal,
                event_id=f"{source_id}:L{lineno}:u",
                run_id=run_id,
                session_id=run_id,
                project_id=project_id,
                agent_id="root",
                turn_id=current_turn_id,
                turn_occurrence_id=current_turn_occ,
                raw_ts=raw_ts,
                ev_type="user_input",
                payload={"text": txt or "(empty user input)"},
                line=lineno,
                byte_offset=byte_offset,
                verbatim_fields=["text"] if txt else [],
                extra_stats=rec_stats,
                source_sha256=root_sha,
            ))
            ordinal += 1
            continue

        if role == "assistant":
            if current_turn_id is None:
                turn_seq += 1
                current_turn_id = f"t{turn_seq}"
                current_turn_occ = f"t{turn_seq}:occ1"
            if isinstance(content, list):
                text_parts: list[str] = []
                for b_idx, blk in enumerate(content):
                    if not isinstance(blk, dict):
                        continue
                    bt = as_clean_str(blk.get("type")) or ""
                    if is_hidden_token(bt) or blk.get("thought") is True:
                        rec_stats.omitted_hidden_reasoning += 1
                        continue
                    if bt == "text" and isinstance(blk.get("text"), str) and blk["text"].strip():
                        text_parts.append(blk["text"])
                    elif bt in ("toolCall", "tool_use"):
                        call_id = as_clean_str(blk.get("id")) or f"pi_L{lineno}_{b_idx}"
                        tname = as_clean_str(blk.get("name")) or "tool"
                        call_names[call_id] = tname
                        targs = blk.get("arguments") if isinstance(blk.get("arguments"), dict) else {}
                        events.append(build_event(
                            source_id=source_id,
                            provider="pi",
                            ingest_mode="manual_import",
                            integrity=integrity,
                            record_ordinal=ordinal,
                            event_id=f"{source_id}:L{lineno}:tc:{b_idx}",
                            run_id=run_id,
                            session_id=run_id,
                            project_id=project_id,
                            agent_id="root",
                            turn_id=current_turn_id,
                            turn_occurrence_id=current_turn_occ,
                            raw_ts=raw_ts,
                            ev_type="tool_start",
                            payload={"tool_name": tname, "tool_call_id": call_id, "args": targs},
                            line=lineno,
                            byte_offset=byte_offset,
                            source_sha256=root_sha,
                        ))
                        ordinal += 1
                joined = "\n".join(text_parts)
                if joined.strip():
                    events.append(build_event(
                        source_id=source_id,
                        provider="pi",
                        ingest_mode="manual_import",
                        integrity=integrity,
                        record_ordinal=ordinal,
                        event_id=f"{source_id}:L{lineno}:a",
                        run_id=run_id,
                        session_id=run_id,
                        project_id=project_id,
                        agent_id="root",
                        turn_id=current_turn_id,
                        turn_occurrence_id=current_turn_occ,
                        raw_ts=raw_ts,
                        ev_type="assistant_message",
                        payload={"text": joined},
                        line=lineno,
                        byte_offset=byte_offset,
                        verbatim_fields=["text"] if len(text_parts) == 1 else [],
                        extra_stats=rec_stats,
                        source_sha256=root_sha,
                    ))
                    ordinal += 1
            elif isinstance(content, str) and content.strip():
                events.append(build_event(
                    source_id=source_id,
                    provider="pi",
                    ingest_mode="manual_import",
                    integrity=integrity,
                    record_ordinal=ordinal,
                    event_id=f"{source_id}:L{lineno}:a",
                    run_id=run_id,
                    session_id=run_id,
                    project_id=project_id,
                    agent_id="root",
                    turn_id=current_turn_id,
                    turn_occurrence_id=current_turn_occ,
                    raw_ts=raw_ts,
                    ev_type="assistant_message",
                    payload={"text": content},
                    line=lineno,
                    byte_offset=byte_offset,
                    verbatim_fields=["text"],
                    extra_stats=rec_stats,
                    source_sha256=root_sha,
                ))
                ordinal += 1
            continue

        if role in ("toolresult", "tool_result"):
            call_id = as_clean_str(msg.get("toolCallId") or msg.get("tool_call_id")) or f"pi_tr_L{lineno}"
            tname = as_clean_str(msg.get("toolName")) or call_names.get(call_id, "tool")
            res_txt = _extract_text_blocks(content, rec_stats)
            is_err = bool(as_strict_bool(msg.get("isError"))) or _detect_error_from_text(res_txt)
            events.append(build_event(
                source_id=source_id,
                provider="pi",
                ingest_mode="manual_import",
                integrity=integrity,
                record_ordinal=ordinal,
                event_id=f"{source_id}:L{lineno}:tr",
                run_id=run_id,
                session_id=run_id,
                project_id=project_id,
                agent_id="root",
                turn_id=current_turn_id,
                turn_occurrence_id=current_turn_occ,
                raw_ts=raw_ts,
                ev_type="tool_end",
                payload={
                    "tool_name": tname,
                    "tool_call_id": call_id,
                    "is_error": is_err,
                    "result_text": res_txt,
                },
                line=lineno,
                byte_offset=byte_offset,
                verbatim_fields=["result_text"] if res_txt else [],
                extra_stats=rec_stats,
                source_sha256=root_sha,
            ))
            ordinal += 1

    if not events:
        raise ValueError("PI_EMPTY_EVENT_STREAM")

    return {
        "source_id": source_id,
        "run_id": run_id,
        "provider": "pi",
        "project_id": project_id,
        "project_key": proj_ident["project_key"],
        "project_label": proj_ident["project_label"],
        "project_source": proj_ident["project_source"],
        "source_sha256": root_sha,
        "integrity": integrity,
        "events": events,
    }
