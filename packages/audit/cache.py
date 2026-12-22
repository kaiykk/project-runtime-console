"""Independent Audit Cache (`~/.prc/audits/cache.sqlite`), Snapshot Store & Two-Tier Confirmation Ledger (R06 / R09 / P1-03 / P1-04).

Guarantees:
- Completely isolated from main `~/.prc/registry.sqlite`: weekly audits NEVER bloat or mutate user-imported runs.
- Cache keys include `(provider, logical_root_session_key, bundle_sha256, sanitizer_ver, detector_ver)` so any
  upstream sanitizer or detector upgrade automatically invalidates stale entries.
- Stores immutable `source_manifest` (sha256 + size + mtime_ns) and private drill-down source paths strictly
  inside `0600` local SQLite (NEVER leaked into public snapshot JSON or HTTP APIs), enabling SHA-256 drift
  verification before one-click drill-down!
- Separates `manual` vs `auto_weekly` snapshot indexes so manual 30-day runs never overwrite weekly snapshots.
- Persists append-only two-tier human correction confirmations in `~/.prc/audits/confirmations.jsonl` (`0600`).
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from packages.dreaming.ledger import (
    append_jsonl_durable,
    atomic_write_bytes,
    ensure_secure_prc_dir,
    read_jsonl,
)
from packages.importers.canonical import (
    SANITIZER_PIPELINE_VERSION,
    SanitizeStats,
    canonical_json_str,
    sanitize_field_str,
    sha256_file,
)
from packages.importers.project_identity import default_prc_home_dir

_HOST_HOME_PATH_RE = re.compile(r"(?:/" + "Users" + r"/|/home/|[A-Za-z]:\\" + "Users" + r"\\)[^\s/\\\"'<>]+")

AUDIT_SCHEMA_VERSION = "prc.audit_session.v1"
AUDIT_DETECTOR_VERSION = "d2.v1.1"

VALID_CONFIRMATION_VERDICTS = frozenset({
    "CONFIRMED_HUMAN_CORRECTION",
    "NORMAL_EXPLORATION_FALSE_POSITIVE",
    "RESOLVED_LATER",
})


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def compute_bundle_snapshot_sha(root_path: Path, child_paths: list[Path]) -> tuple[str, list[dict[str, Any]]]:
    """Hash raw physical files ONCE to form deterministic `bundle_sha256` + immutable file manifest."""
    root_real = root_path.resolve()
    root_st = root_real.stat()
    root_sha = sha256_file(root_real)
    manifest_hash_input = [{"role": "root", "name": root_real.name, "sha256": root_sha}]
    manifest_public = [{
        "role": "root",
        "basename": root_real.name,
        "sha256": root_sha,
        "size_bytes": int(root_st.st_size),
        "mtime_ns": int(getattr(root_st, "st_mtime_ns", int(root_st.st_mtime * 1e9))),
    }]

    child_entries: list[tuple[str, str, Path, Any]] = []
    for cp in child_paths:
        c_real = cp.resolve()
        c_st = c_real.stat()
        c_sha = sha256_file(c_real)
        child_entries.append((c_sha, c_real.name, c_real, c_st))
    child_entries.sort(key=lambda tup: (tup[0], tup[1]))

    for c_sha, c_name, _, c_st in child_entries:
        manifest_hash_input.append({"role": "child", "name": c_name, "sha256": c_sha})
        manifest_public.append({
            "role": "child",
            "basename": c_name,
            "sha256": c_sha,
            "size_bytes": int(c_st.st_size),
            "mtime_ns": int(getattr(c_st, "st_mtime_ns", int(c_st.st_mtime * 1e9))),
        })

    bundle_sha = root_sha if not child_entries else hashlib.sha256(
        canonical_json_str(manifest_hash_input).encode("utf-8")
    ).hexdigest()
    return bundle_sha, manifest_public


class AuditCacheStore:
    """Manages `~/.prc/audits/` (`cache.sqlite`, `snapshots/`, `index.json`, `confirmations.jsonl`)."""

    def __init__(self, prc_home: Path | None = None) -> None:
        self._raw_home = (prc_home or default_prc_home_dir()).expanduser()
        self.prc_home = ensure_secure_prc_dir(self._raw_home)
        self.audits_dir = ensure_secure_prc_dir(self._raw_home, ("audits",))
        self.snapshots_dir = ensure_secure_prc_dir(self._raw_home, ("audits", "snapshots"))
        self.db_path = self.audits_dir / "cache.sqlite"
        self.index_path = self.audits_dir / "index.json"
        self.confirmations_path = self.audits_dir / "confirmations.jsonl"
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        if self.db_path.is_symlink():
            raise PermissionError("REFUSE_SYMLINK_AUDIT_CACHE")
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=3000")
        return conn

    def _init_db(self) -> None:
        conn = self._connect()
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS session_cache (
                    provider TEXT NOT NULL,
                    logical_root_session_key TEXT NOT NULL,
                    bundle_sha256 TEXT NOT NULL,
                    sanitizer_ver TEXT NOT NULL,
                    detector_ver TEXT NOT NULL,
                    analysis_json TEXT NOT NULL,
                    private_paths_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (provider, logical_root_session_key, bundle_sha256, sanitizer_ver, detector_ver)
                )
                """
            )
            conn.commit()
        finally:
            conn.close()
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass

    def get_cached_analysis(
        self,
        *,
        provider: str,
        logical_root_session_key: str,
        bundle_sha256: str,
        expected_root_path: Path | None = None,
        expected_project_key: str | None = None,
        sanitizer_ver: str = SANITIZER_PIPELINE_VERSION,
        detector_ver: str = AUDIT_DETECTOR_VERSION,
    ) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT analysis_json, private_paths_json FROM session_cache
                WHERE provider = ? AND logical_root_session_key = ? AND bundle_sha256 = ?
                  AND sanitizer_ver = ? AND detector_ver = ?
                """,
                (provider, logical_root_session_key, bundle_sha256, sanitizer_ver, detector_ver),
            ).fetchone()
            if row is None:
                return None
            obj = json.loads(row["analysis_json"])
            if not isinstance(obj, dict):
                return None
            if expected_root_path is not None:
                priv = json.loads(row["private_paths_json"])
                if priv.get("root_path") != str(expected_root_path.resolve()):
                    return None
            if (
                expected_project_key
                and expected_project_key != "UNSCOPED"
                and obj.get("project_key")
                and obj.get("project_key") != expected_project_key
            ):
                return None
            return obj
        except Exception:
            return None
        finally:
            conn.close()

    def put_cached_analysis(
        self,
        *,
        provider: str,
        logical_root_session_key: str,
        bundle_sha256: str,
        analysis: dict[str, Any],
        root_path: Path,
        child_paths: list[Path],
        allowed_root: Path,
        sanitizer_ver: str = SANITIZER_PIPELINE_VERSION,
        detector_ver: str = AUDIT_DETECTOR_VERSION,
    ) -> None:
        priv_blob = json.dumps({
            "root_path": str(root_path.resolve()),
            "child_paths": [str(p.resolve()) for p in child_paths],
            "allowed_root": str(allowed_root.resolve()),
        }, ensure_ascii=False)
        analysis_blob = json.dumps(analysis, ensure_ascii=False)
        now_iso = _utc_now_iso()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO session_cache (
                    provider, logical_root_session_key, bundle_sha256,
                    sanitizer_ver, detector_ver, analysis_json, private_paths_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(provider, logical_root_session_key, bundle_sha256, sanitizer_ver, detector_ver)
                DO UPDATE SET
                    analysis_json=excluded.analysis_json,
                    private_paths_json=excluded.private_paths_json,
                    updated_at=excluded.updated_at
                """,
                (provider, logical_root_session_key, bundle_sha256, sanitizer_ver, detector_ver, analysis_blob, priv_blob, now_iso),
            )
            conn.commit()
        finally:
            conn.close()

    def resolve_private_drilldown_entry(
        self,
        *,
        provider: str,
        logical_root_session_key: str,
        bundle_sha256: str,
        allow_drifted: bool = False,
    ) -> dict[str, Any] | None:
        """Look up private file paths for verified drill-down and check SHA-256 snapshot drift (P1-03)."""
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT private_paths_json FROM session_cache
                WHERE provider = ? AND logical_root_session_key = ? AND bundle_sha256 = ?
                ORDER BY updated_at DESC LIMIT 1
                """,
                (provider, logical_root_session_key, bundle_sha256),
            ).fetchone()
            if row is None:
                return None
            priv = json.loads(row["private_paths_json"])
        finally:
            conn.close()

        root_p = Path(priv["root_path"])
        child_ps = [Path(x) for x in (priv.get("child_paths") or [])]
        allowed_r = Path(priv["allowed_root"])
        if root_p.is_symlink() or not root_p.exists() or not root_p.resolve().is_relative_to(allowed_r):
            return {"status": "SOURCE_MISSING_OR_MOVED", "expected_sha256": bundle_sha256}
        for cp in child_ps:
            if cp.is_symlink() or not cp.exists() or not cp.resolve().is_relative_to(allowed_r):
                return {"status": "CHILD_SOURCE_MISSING", "expected_sha256": bundle_sha256}
        cur_sha, _ = compute_bundle_snapshot_sha(root_p, child_ps)
        if cur_sha != bundle_sha256:
            if allow_drifted:
                return {
                    "status": "DRIFTED_ALLOWED",
                    "provider": provider,
                    "root_path": root_p,
                    "child_paths": child_ps,
                    "allowed_root": allowed_r,
                    "expected_sha256": bundle_sha256,
                    "current_sha256": cur_sha,
                    "bundle_sha256": cur_sha,
                }
            return {
                "status": "SOURCE_DRIFTED_SINCE_AUDIT",
                "expected_sha256": bundle_sha256,
                "current_sha256": cur_sha,
            }
        return {
            "status": "MATCHED",
            "provider": provider,
            "root_path": root_p,
            "child_paths": child_ps,
            "allowed_root": allowed_r,
            "bundle_sha256": cur_sha,
        }

    # ---------- Snapshots (separate `manual` vs `auto_weekly` streams! P1-04) ----------
    def save_snapshot(self, snapshot: dict[str, Any], *, update_latest: bool = True) -> Path:
        audit_id = str(snapshot["audit_id"])
        trigger = str(snapshot.get("trigger_mode") or "manual")
        snap_path = self.snapshots_dir / f"{audit_id}.json"
        lock_path = self.audits_dir / ".index.lock"
        if lock_path.is_symlink():
            raise PermissionError("REFUSE_SYMLINK_INDEX_LOCK")
        lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            atomic_write_bytes(snap_path, (json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n").encode("utf-8"), mode=0o600)

            idx = self.load_index()
            gen_at = str(snapshot.get("generated_at") or "")
            entry = {
                "audit_id": audit_id,
                "trigger_mode": trigger,
                "generated_at": gen_at,
                "days": snapshot.get("days"),
                "window_start_utc": snapshot.get("window_start_utc"),
                "window_end_utc": snapshot.get("window_end_utc"),
                "projects_count": len(snapshot.get("projects") or []),
                "truncated": bool(snapshot.get("scan_meta", {}).get("truncated")),
            }
            history = [h for h in (idx.get("history") or []) if isinstance(h, dict) and h.get("audit_id") != audit_id]
            history.append(entry)
            history.sort(key=lambda h: str(h.get("generated_at") or ""), reverse=True)
            idx["history"] = history[:40]
            if update_latest:
                cur_latest_id = idx.get("latest_audit_id")
                cur_latest_ts = next(
                    (str(h.get("generated_at") or "") for h in history if h.get("audit_id") == cur_latest_id),
                    "",
                )
                if not cur_latest_id or gen_at >= cur_latest_ts:
                    idx["latest_audit_id"] = audit_id
                if trigger == "auto_weekly":
                    cur_w_ts = str(idx.get("last_auto_weekly_at") or "")
                    if not idx.get("latest_auto_weekly_audit_id") or gen_at >= cur_w_ts:
                        idx["latest_auto_weekly_audit_id"] = audit_id
                        idx["last_auto_weekly_at"] = gen_at
                else:
                    cur_m_ts = str(idx.get("last_manual_at") or "")
                    if not idx.get("latest_manual_audit_id") or gen_at >= cur_m_ts:
                        idx["latest_manual_audit_id"] = audit_id
                        idx["last_manual_at"] = gen_at
            idx["updated_at"] = _utc_now_iso()
            atomic_write_bytes(self.index_path, (json.dumps(idx, ensure_ascii=False, indent=2) + "\n").encode("utf-8"), mode=0o600)
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)
        return snap_path

    def load_index(self) -> dict[str, Any]:
        if self.index_path.is_symlink():
            raise PermissionError("REFUSE_SYMLINK_AUDIT_INDEX")
        if not self.index_path.exists():
            return {
                "schema_version": "prc.audit_index.v1",
                "latest_audit_id": None,
                "latest_manual_audit_id": None,
                "latest_auto_weekly_audit_id": None,
                "last_manual_at": None,
                "last_auto_weekly_at": None,
                "history": [],
            }
        return json.loads(self.index_path.read_text(encoding="utf-8"))

    def load_snapshot(self, audit_id: str) -> dict[str, Any] | None:
        if not audit_id or "/" in audit_id or "\\" in audit_id or ".." in audit_id:
            return None
        p = self.snapshots_dir / f"{audit_id}.json"
        if p.is_symlink() or not p.exists():
            return None
        return json.loads(p.read_text(encoding="utf-8"))

    # ---------- Two-Tier Human Correction Confirmation Ledger (R09 / P0-05) ----------
    def record_confirmation(
        self,
        *,
        project_key: str,
        logical_root_session_key: str,
        bundle_sha256: str,
        event_id: str,
        field: str,
        quote_sha256: str,
        verdict: str,
        note: str | None = None,
    ) -> dict[str, Any]:
        if verdict not in VALID_CONFIRMATION_VERDICTS:
            raise ValueError(f"INVALID_CONFIRMATION_VERDICT:{verdict}")
        clean_note: str | None = None
        if isinstance(note, str) and note.strip():
            scrubbed, _ = sanitize_field_str(note.strip()[:480], SanitizeStats())
            scrubbed = _HOST_HOME_PATH_RE.sub("~", scrubbed or "")[:240].strip()
            clean_note = scrubbed or None
        rec = {
            "schema_version": "prc.audit_confirmation.v1",
            "project_key": str(project_key),
            "logical_root_session_key": str(logical_root_session_key),
            "bundle_sha256": str(bundle_sha256),
            "event_id": str(event_id),
            "field": str(field),
            "quote_sha256": str(quote_sha256),
            "verdict": verdict,
            "note": clean_note,
            "confirmed_at": _utc_now_iso(),
        }
        append_jsonl_durable(self.confirmations_path, rec, mode=0o600)
        return rec

    def load_confirmations_map(self) -> dict[tuple[str, str, str, str, str, str], dict[str, Any]]:
        """Fold append-only confirmations into latest verdict per `(project_key, logical_root_session_key, bundle_sha256, event_id, field, quote_sha256)`."""
        out: dict[tuple[str, str, str, str, str, str], dict[str, Any]] = {}
        for rec in read_jsonl(self.confirmations_path):
            k = (
                str(rec.get("project_key") or ""),
                str(rec.get("logical_root_session_key") or ""),
                str(rec.get("bundle_sha256") or ""),
                str(rec.get("event_id") or ""),
                str(rec.get("field") or ""),
                str(rec.get("quote_sha256") or ""),
            )
            if all(k):
                out[k] = rec
        return out
