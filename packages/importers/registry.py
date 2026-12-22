r"""Transactional PRC Registered Source Store (`~/.prc/registry.sqlite` + versioned `runs/<hash>/events.<sha>.jsonl`).

Architecture:
- ACID SQLite WAL (`registry.sqlite`, `BEGIN IMMEDIATE` + `busy_timeout=5000` + `PRAGMA quick_check(1)`) shared
  across Python `sqlite3` and Node `node:sqlite`.
- Immutable versioned JSONL files (`events.<sha16>.jsonl`): written atomically BEFORE SQLite COMMIT; if COMMIT
  fails, the new unreferenced file is unlinked and the prior committed version stays 100% intact (R3-P1-07).
- Root & subtree symlink rejection BEFORE `.resolve()` (R3-P1-08) + hash-only directory names (R3-P0-02).
- Stream-level validation gate (`validate_event_sequence`) enforced before persisting any imported bundle.
- Strict public HTTP DTO rejects ALL path-like IDs (including `/var/...` or `C:\...`), enforces enum/hex/ISO
  allowlists, and strips all host filesystem paths (R3-P1-06).
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import stat
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .canonical import (
    SanitizeStats,
    VALID_INGEST_MODES,
    VALID_INTEGRITIES,
    VALID_PROVIDERS,
    canonical_json_str,
    sanitize_identifier,
    sanitize_project_id,
    sha256_file,
    validate_event_sequence,
)

SQLITE_BUSY_TIMEOUT_MS = 5000
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_ISO_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$")
_SAFE_PUBLIC_ID_RE = re.compile(r"^[A-Za-z0-9._:@-]{1,180}$")

_REGISTRY_LOCKS_GUARD = threading.Lock()
_REGISTRY_THREAD_LOCKS: dict[Path, threading.RLock] = {}
_REGISTRY_LOCAL_DEPTH = threading.local()

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sources (
    source_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    provider_version TEXT,
    ingest_mode TEXT NOT NULL,
    project_id TEXT,
    project_key TEXT,
    project_source TEXT,
    source_sha256 TEXT,
    events_sha256 TEXT,
    integrity TEXT NOT NULL,
    event_count INTEGER,
    retention_days INTEGER NOT NULL,
    events_path TEXT NOT NULL,
    run_dir TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS stream_locks (
    stream_key TEXT PRIMARY KEY,
    pid INTEGER NOT NULL,
    instance_id TEXT NOT NULL,
    acquired_at TEXT NOT NULL
);
"""


class RegistryCorruptError(RuntimeError):
    """Raised when registry.sqlite exists but fails integrity checks; refuses to overwrite user data."""


def default_prc_home() -> Path:
    return Path(os.environ.get("PRC_HOME") or (Path.home() / ".prc"))


def default_retention_days() -> int:
    raw = os.environ.get("PRC_RETENTION_DAYS", "30")
    try:
        v = int(raw)
        return max(1, min(v, 3650))
    except ValueError:
        return 30


def _validate_source_id(raw: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("source_id must be a non-empty string")
    if ".." in raw or "/" in raw or "\\" in raw or "\x00" in raw:
        raise ValueError(f"Unsafe path segment in source_id: {raw!r}")
    return raw


def _collision_free_dir_name(source_id: str) -> str:
    """Hash-only directory name: NEVER embeds untrusted raw ID characters into filesystem paths (R3-P0-02)."""
    _validate_source_id(source_id)
    digest = hashlib.sha256(source_id.encode("utf-8")).hexdigest()[:24]
    return f"src_{digest}"


def _assert_no_symlink_in_subtree(root: Path, target: Path) -> None:
    """Verify neither root nor any component between root and target is a symlink, and realpath stays inside root."""
    if root.exists() or root.is_symlink():
        if stat.S_ISLNK(os.lstat(root).st_mode):
            raise ValueError("Refusing symlink PRC storage root")
    root_real = root.resolve()
    rel = target.relative_to(root)
    cur = root
    for part in rel.parts:
        cur = cur / part
        if cur.exists() or cur.is_symlink():
            st = os.lstat(cur)
            if stat.S_ISLNK(st.st_mode):
                raise ValueError(f"Refusing symlink inside PRC storage subtree: {part}")
    if target.exists():
        t_real = target.resolve()
        if not t_real.is_relative_to(root_real):
            raise ValueError("Resolved target escapes PRC storage root")


def _sanitize_public_id(raw: Any, stats: SanitizeStats) -> str | None:
    """Strict public ID allowlist: NEVER leaks paths like '/var/private/...' over HTTP (R3-P1-06)."""
    clean = sanitize_identifier(raw, stats, max_len=180)
    if not clean:
        return None
    if "/" in clean or "\\" in clean or ".." in clean or not _SAFE_PUBLIC_ID_RE.fullmatch(clean):
        digest = hashlib.sha256(clean.encode("utf-8")).hexdigest()[:16]
        return f"opaque_{digest}"
    return clean


def sanitize_public_source(item: dict[str, Any]) -> dict[str, Any]:
    """Strict public HTTP DTO — allowlists enums/hex/ISO/safe-IDs and strips ALL host filesystem paths."""
    stats = SanitizeStats()
    raw_ev_path = item.get("events_path")
    has_file = False
    if isinstance(raw_ev_path, str) and raw_ev_path:
        try:
            p = Path(raw_ev_path)
            if p.exists() and not p.is_symlink() and p.is_file():
                has_file = True
        except OSError:
            has_file = False

    prov = item.get("provider")
    ingest = item.get("ingest_mode")
    integ = item.get("integrity")
    src_sha = item.get("source_sha256")
    upd = item.get("updated_at")
    ev_cnt = item.get("event_count")
    ret_days = item.get("retention_days")

    return {
        "source_id": _sanitize_public_id(item.get("source_id"), stats),
        "run_id": _sanitize_public_id(item.get("run_id"), stats),
        "provider": prov if prov in VALID_PROVIDERS else "unknown",
        "ingest_mode": ingest if ingest in VALID_INGEST_MODES else "manual_import",
        "project_id": sanitize_project_id(item.get("project_id"), stats),
        "source_sha256": src_sha if (isinstance(src_sha, str) and _HEX64_RE.fullmatch(src_sha)) else None,
        "integrity": integ if integ in VALID_INTEGRITIES else "PARTIAL",
        "event_count": ev_cnt if (isinstance(ev_cnt, int) and not isinstance(ev_cnt, bool) and ev_cnt >= 0) else None,
        "retention_days": ret_days if (isinstance(ret_days, int) and not isinstance(ret_days, bool) and 1 <= ret_days <= 3650) else default_retention_days(),
        "updated_at": upd if (isinstance(upd, str) and _ISO_UTC_RE.fullmatch(upd)) else None,
        "has_events_file": has_file,
    }


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {k: row[k] for k in row.keys()}


class PrcRegistry:
    def __init__(self, prc_home: Path | None = None) -> None:
        # Preserve raw prc_home BEFORE .resolve() so symlink roots are detected and rejected! (R3-P1-08)
        self._raw_prc_home = (prc_home or default_prc_home()).expanduser()
        self.prc_home = self._raw_prc_home.resolve()
        self.runs_dir = self.prc_home / "runs"
        self.db_path = self.prc_home / "registry.sqlite"

    def _assert_root_not_symlink(self) -> None:
        if self._raw_prc_home.is_symlink():
            raise ValueError("Refusing symlink PRC_HOME root directory")

    def _ensure_secure_dir(self, path: Path) -> None:
        if path.is_symlink():
            raise ValueError(f"Refusing symlink directory: {path.name}")
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode):
            raise ValueError(f"Refusing symlink directory: {path.name}")
        if (st.st_mode & 0o077) != 0:
            os.chmod(path, st.st_mode & 0o700)
            after = os.lstat(path)
            if (after.st_mode & 0o077) != 0:
                raise PermissionError(f"Refusing insecure directory permissions: {path.name}")

    def _ensure_dirs(self) -> None:
        self._assert_root_not_symlink()
        self._ensure_secure_dir(self.prc_home)
        _assert_no_symlink_in_subtree(self.prc_home, self.runs_dir)
        self._ensure_secure_dir(self.runs_dir)

    @contextlib.contextmanager
    def registry_lock(self):
        """Cross-process + cross-thread exclusive (same-thread re-entrant) advisory lock (P0-07)."""
        self._ensure_dirs()
        lock_path = self.prc_home / ".registry.lock"
        if lock_path.is_symlink():
            raise RegistryCorruptError("Refusing symlink registry lock file")
        with _REGISTRY_LOCKS_GUARD:
            tlock = _REGISTRY_THREAD_LOCKS.setdefault(lock_path, threading.RLock())
        depths = getattr(_REGISTRY_LOCAL_DEPTH, "depths", None)
        if depths is None:
            depths = {}
            _REGISTRY_LOCAL_DEPTH.depths = depths
        with tlock:
            cur_depth = depths.get(lock_path, 0)
            if cur_depth > 0:
                depths[lock_path] = cur_depth + 1
                try:
                    yield
                finally:
                    depths[lock_path] -= 1
                return
            fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                depths[lock_path] = 1
                try:
                    yield
                finally:
                    depths.pop(lock_path, None)
                    fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _connect(self, *, create: bool) -> sqlite3.Connection:
        self._assert_root_not_symlink()
        if self.db_path.is_symlink():
            raise RegistryCorruptError("Refusing symlink registry database")
        if not create and not self.db_path.exists():
            raise FileNotFoundError("registry.sqlite does not exist")
        if create:
            self._ensure_dirs()
        last_busy: Exception | None = None
        for attempt in range(40):
            conn: sqlite3.Connection | None = None
            try:
                conn = sqlite3.connect(str(self.db_path), timeout=SQLITE_BUSY_TIMEOUT_MS / 1000.0, isolation_level=None)
                conn.row_factory = sqlite3.Row
                conn.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
                chk = conn.execute("PRAGMA quick_check(1)").fetchone()
                if not chk or chk[0] != "ok":
                    conn.close()
                    raise RegistryCorruptError("SQLite integrity check failed")
                if create:
                    cur_mode = conn.execute("PRAGMA journal_mode").fetchone()
                    if not cur_mode or str(cur_mode[0]).lower() != "wal":
                        conn.execute("PRAGMA journal_mode = WAL")
                    conn.execute("PRAGMA synchronous = FULL")
                    conn.executescript(_SCHEMA_SQL)
                    existing_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(sources)").fetchall()}
                    if "project_key" not in existing_cols:
                        conn.execute("ALTER TABLE sources ADD COLUMN project_key TEXT")
                    if "project_source" not in existing_cols:
                        conn.execute("ALTER TABLE sources ADD COLUMN project_source TEXT")
                    st_db = os.lstat(self.db_path)
                    if (st_db.st_mode & 0o077) != 0:
                        os.chmod(self.db_path, st_db.st_mode & 0o600)
                        if (os.lstat(self.db_path).st_mode & 0o077) != 0:
                            raise PermissionError("Refusing insecure registry database permissions")
                return conn
            except RegistryCorruptError:
                raise
            except sqlite3.OperationalError as exc:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                msg = str(exc).lower()
                if "locked" in msg or "busy" in msg:
                    last_busy = exc
                    time.sleep(0.025 + (attempt % 5) * 0.01)
                    continue
                raise RegistryCorruptError("Corrupt PRC registry database") from exc
            except sqlite3.DatabaseError as exc:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                raise RegistryCorruptError("Corrupt PRC registry database") from exc
        raise TimeoutError(f"PRC registry database remained busy after retries: {last_busy}")

    def quarantine_corrupt_registry(self) -> Path | None:
        self._assert_root_not_symlink()
        if not self.db_path.exists() and not self.db_path.is_symlink():
            return None
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup = self.prc_home / f"registry.corrupt.{stamp}.sqlite"
        os.replace(self.db_path, backup)
        for suffix in ("-wal", "-shm"):
            side = Path(f"{self.db_path}{suffix}")
            if side.exists():
                try:
                    os.replace(side, Path(f"{backup}{suffix}"))
                except OSError:
                    pass
        try:
            os.chmod(backup, 0o600)
        except OSError:
            pass
        return backup

    def load_registry(self) -> dict[str, Any]:
        self._assert_root_not_symlink()
        if not self.db_path.exists():
            return {"schema_version": "prc.registry.v2", "sources": {}}
        conn = self._connect(create=False)
        try:
            rows = conn.execute("SELECT * FROM sources ORDER BY updated_at DESC").fetchall()
            sources = {r["source_id"]: _row_to_dict(r) for r in rows if isinstance(r["source_id"], str)}
            return {"schema_version": "prc.registry.v2", "sources": sources}
        except sqlite3.DatabaseError as exc:
            raise RegistryCorruptError("Corrupt PRC registry database") from exc
        finally:
            conn.close()

    def list_sources(self, *, include_local_paths: bool = True) -> list[dict[str, Any]]:
        reg = self.load_registry()
        items = list(reg["sources"].values())
        items.sort(key=lambda x: str(x.get("updated_at") or ""), reverse=True)
        if include_local_paths:
            return items
        return [sanitize_public_source(item) for item in items if isinstance(item, dict)]

    def _binary_file_matches(self, ev_path_str: str, expected_sha: str | None) -> bool:
        if not ev_path_str or not expected_sha:
            return False
        try:
            ev_path = Path(ev_path_str)
            if ev_path.is_symlink() or not ev_path.is_file():
                return False
            _assert_no_symlink_in_subtree(self.runs_dir, ev_path)
            if not ev_path.resolve().is_relative_to(self.runs_dir.resolve()):
                return False
            return sha256_file(ev_path) == expected_sha
        except (OSError, ValueError):
            return False

    def store_imported_events(
        self,
        *,
        source_id: str,
        run_id: str,
        provider: str,
        project_id: str | None,
        source_sha256: str,
        integrity: str,
        events: list[dict[str, Any]],
        retention_days: int | None = None,
        project_key: str | None = None,
        project_label: str | None = None,
        project_source: str | None = None,
        root_sha256: str | None = None,
        child_sha256s: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Validate full event sequence, write immutable versioned JSONL, and commit pointer via SQLite BEGIN IMMEDIATE."""
        del project_label, root_sha256, child_sha256s  # display label / snapshot metadata only
        if not events:
            raise ValueError("Refusing to store 0 events for an imported source.")

        # Detect duplicate event_ids first (identical content deduplicated; conflicting content rejected loudly)
        seen_canon: dict[str, str] = {}
        deduped: list[dict[str, Any]] = []
        for ev in events:
            if not isinstance(ev, dict):
                raise ValueError("All events must be JSON objects")
            eid = str(ev.get("event_id") or "")
            canon = canonical_json_str(ev)
            if eid and eid in seen_canon:
                if seen_canon[eid] != canon:
                    raise ValueError(f"Conflicting duplicate event_id detected (refusing silent drop): {eid}")
                continue
            if eid:
                seen_canon[eid] = canon
            deduped.append(ev)

        eff_project_key = str(project_key).strip() if isinstance(project_key, str) and project_key.strip() else None
        eff_project_source = str(project_source).strip() if isinstance(project_source, str) and project_source.strip() else None
        if eff_project_key is None or eff_project_source is None:
            for ev in deduped:
                if ev.get("type") == "session_start" and isinstance(ev.get("payload"), dict):
                    pl = ev["payload"]
                    if eff_project_key is None and isinstance(pl.get("project_key"), str) and pl["project_key"].strip():
                        eff_project_key = pl["project_key"].strip()
                    if eff_project_source is None and isinstance(pl.get("project_source"), str) and pl["project_source"].strip():
                        eff_project_source = pl["project_source"].strip()
                    break

        # Full stream-level validation gate (Draft 2020-12 + JCS digests + monotonic ordinals + source bindings + privacy)
        seq_errs = validate_event_sequence(deduped, require_jsonschema=True)
        if seq_errs:
            raise ValueError(f"Imported event stream failed validation: {seq_errs[:5]}")

        safe_dir = _collision_free_dir_name(source_id)
        ret_days = retention_days if (isinstance(retention_days, int) and not isinstance(retention_days, bool) and retention_days > 0) else default_retention_days()

        self._ensure_dirs()
        run_dir = self.runs_dir / safe_dir
        _assert_no_symlink_in_subtree(self.runs_dir, run_dir)
        self._ensure_secure_dir(run_dir)

        # Serialize & stage to a globally UNIQUE temporary file BEFORE acquiring SQLite write lock (zero race on rollback! R4-P0-07)
        serialized_bytes = "".join(json.dumps(ev, ensure_ascii=False) + "\n" for ev in deduped).encode("utf-8")
        events_sha = hashlib.sha256(serialized_bytes).hexdigest()
        version_path = run_dir / f"events.{events_sha[:16]}.jsonl"
        _assert_no_symlink_in_subtree(self.runs_dir, version_path)

        staged_tmp: str | None = None
        with self.registry_lock():
            conn = self._connect(create=True)
            try:
                # Fast read-only dedup pre-check before touching staging disk
                pre_row = conn.execute("SELECT * FROM sources WHERE source_id = ?", (source_id,)).fetchone()
                if (
                    pre_row is not None
                    and pre_row["source_sha256"] == source_sha256
                    and (eff_project_key is None or pre_row["project_key"] == eff_project_key)
                ):
                    if self._binary_file_matches(str(pre_row["events_path"] or ""), pre_row["events_sha256"]):
                        return {**_row_to_dict(pre_row), "deduplicated": True}

                fd, staged_tmp = tempfile.mkstemp(prefix=f"events_{events_sha[:8]}_", suffix=".tmp", dir=str(run_dir))
                with os.fdopen(fd, "wb") as fh:
                    fh.write(serialized_bytes)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.chmod(staged_tmp, 0o600)

                stats = SanitizeStats()
                updated_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
                clean_run_id = sanitize_identifier(run_id, stats) or source_id
                clean_proj = sanitize_project_id(project_id, stats)

                conn.execute("BEGIN IMMEDIATE")
                we_created_final = False
                in_tx = True
                try:
                    # Re-check under serialized BEGIN IMMEDIATE lock so concurrent identical imports deduplicate atomically!
                    row = conn.execute("SELECT * FROM sources WHERE source_id = ?", (source_id,)).fetchone()
                    if (
                        row is not None
                        and row["source_sha256"] == source_sha256
                        and (eff_project_key is None or row["project_key"] == eff_project_key)
                    ):
                        if self._binary_file_matches(str(row["events_path"] or ""), row["events_sha256"]):
                            conn.execute("ROLLBACK")
                            in_tx = False
                            return {**_row_to_dict(row), "deduplicated": True}

                    # Promote staged file ONLY inside the serialized BEGIN IMMEDIATE boundary!
                    _assert_no_symlink_in_subtree(self.runs_dir, version_path)
                    if not (version_path.exists() and not version_path.is_symlink() and sha256_file(version_path) == events_sha):
                        os.replace(staged_tmp, version_path)
                        staged_tmp = None
                        we_created_final = True

                    final_resolved = str(version_path.resolve())
                    conn.execute(
                        """
                        INSERT INTO sources (
                            source_id, run_id, provider, provider_version, ingest_mode, project_id,
                            project_key, project_source,
                            source_sha256, events_sha256, integrity, event_count, retention_days,
                            events_path, run_dir, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(source_id) DO UPDATE SET
                            run_id=excluded.run_id,
                            provider=excluded.provider,
                            provider_version=excluded.provider_version,
                            ingest_mode=excluded.ingest_mode,
                            project_id=excluded.project_id,
                            project_key=excluded.project_key,
                            project_source=excluded.project_source,
                            source_sha256=excluded.source_sha256,
                            events_sha256=excluded.events_sha256,
                            integrity=excluded.integrity,
                            event_count=excluded.event_count,
                            retention_days=excluded.retention_days,
                            events_path=excluded.events_path,
                            run_dir=excluded.run_dir,
                            updated_at=excluded.updated_at
                        """,
                        (
                            source_id,
                            clean_run_id,
                            provider if provider in VALID_PROVIDERS else "unknown",
                            None,
                            "manual_import",
                            clean_proj,
                            eff_project_key,
                            eff_project_source,
                            source_sha256,
                            events_sha,
                            integrity if integrity in VALID_INTEGRITIES else "PARTIAL",
                            len(deduped),
                            ret_days,
                            final_resolved,
                            str(run_dir.resolve()),
                            updated_at,
                        ),
                    )
                    try:
                        conn.execute("COMMIT")
                        in_tx = False
                    except Exception:
                        if getattr(conn, "in_transaction", False):
                            try:
                                conn.execute("ROLLBACK")
                            except Exception:
                                pass
                        in_tx = False
                        if we_created_final:
                            # ONLY unlink inside a verified active BEGIN IMMEDIATE transaction (zero race! R5-P0-07)
                            try:
                                conn.execute("BEGIN IMMEDIATE")
                                try:
                                    if getattr(conn, "in_transaction", False):
                                        ref = conn.execute("SELECT 1 FROM sources WHERE events_path = ? LIMIT 1", (final_resolved,)).fetchone()
                                        if ref is None:
                                            version_path.unlink(missing_ok=True)
                                finally:
                                    if getattr(conn, "in_transaction", False):
                                        conn.execute("ROLLBACK")
                            except Exception:
                                pass
                        raise
                except Exception:
                    if in_tx:
                        # Check REAL SQLite `conn.in_transaction`! If SQLite auto-rolled back (e.g. RAISE(ROLLBACK)),
                        # we MUST re-acquire BEGIN IMMEDIATE before checking zero references and unlinking! (R5-P0-07)
                        if we_created_final:
                            if getattr(conn, "in_transaction", False):
                                try:
                                    ref = conn.execute("SELECT 1 FROM sources WHERE events_path = ? LIMIT 1", (str(version_path.resolve()),)).fetchone()
                                    if ref is None:
                                        version_path.unlink(missing_ok=True)
                                except OSError:
                                    pass
                            else:
                                try:
                                    conn.execute("BEGIN IMMEDIATE")
                                    try:
                                        if getattr(conn, "in_transaction", False):
                                            ref = conn.execute("SELECT 1 FROM sources WHERE events_path = ? LIMIT 1", (str(version_path.resolve()),)).fetchone()
                                            if ref is None:
                                                version_path.unlink(missing_ok=True)
                                    finally:
                                        if getattr(conn, "in_transaction", False):
                                            conn.execute("ROLLBACK")
                                except Exception:
                                    pass
                        if getattr(conn, "in_transaction", False):
                            try:
                                conn.execute("ROLLBACK")
                            except Exception:
                                pass
                    raise

                return {
                    "source_id": source_id,
                    "run_id": clean_run_id,
                    "provider": provider if provider in VALID_PROVIDERS else "unknown",
                    "provider_version": None,
                    "ingest_mode": "manual_import",
                    "project_id": clean_proj,
                    "project_key": eff_project_key,
                    "project_source": eff_project_source,
                    "source_sha256": source_sha256,
                    "events_sha256": events_sha,
                    "integrity": integrity if integrity in VALID_INTEGRITIES else "PARTIAL",
                    "event_count": len(deduped),
                    "retention_days": ret_days,
                    "events_path": str(version_path.resolve()),
                    "run_dir": str(run_dir.resolve()),
                    "updated_at": updated_at,
                    "deduplicated": False,
                }
            finally:
                if staged_tmp is not None:
                    try:
                        os.unlink(staged_tmp)
                    except OSError:
                        pass
                conn.close()
