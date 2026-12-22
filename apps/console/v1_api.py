"""PRC v1 Local Console API Controller (PR-4).

Wires the real PR-1 (`packages/importers/`), PR-2 (`packages/projection/`), and
PR-3 (`packages/dreaming/`) engines behind localhost-only JSON endpoints:
- Strictly zero passive scanning of private Codex/Claude directories (registered sources only).
- Unified registered-source SHA-256 & containment verification shared by Projection and Evolve.
- Serialized Evolve mutation transactions (Dreaming / Apply / Undo / Ignore) with strict post-commit isolation.
- All mutation endpoints are POST-only and enforce strict localhost Host/Origin parity + constant-time CSRF.
- Fixed public error catalog guaranteeing zero host filesystem path leakage in API JSON.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from apps.console.discovery import (
    ALL_DISCOVERY_PROVIDERS,
    detect_log_provider,
    discover_recent_sessions,
    import_discovered_bundle,
)
from packages.audit import (
    AuditBudget,
    AuditCacheStore,
    VALID_CONFIRMATION_VERDICTS,
    reapply_confirmations_to_snapshot,
    run_project_audit,
)

from packages.dreaming.bindings import ProjectBindingsStore
from packages.dreaming.engine import run_dreaming_cycle
from packages.dreaming.pruner import analyze_rule_gc, prune_stale_or_covered_buffer
from packages.dreaming.reflector import build_local_cli_reflector
from packages.dreaming.ledger import (
    EvolveLedgerStore,
    EvolveSecurityError,
    IGNORE_REASONS_ALL,
    OptimisticLockConflictError,
    UndoConflictError,
    atomic_write_bytes,
    compute_target_sha256,
    read_jsonl,
    resolve_allowed_target,
    verify_mutation_request,
)
from packages.dreaming.recurrence import audit_rule_recurrence
from packages.guard import GuardMonitorService, MissingBaselineError
from packages.importers.canonical import (
    ALLOWLISTED_VERBATIM_FIELDS,
    SanitizeStats,
    is_hidden_token,
    sanitize_project_id,
    sha256_canonical,
    sha256_file,
)
from packages.importers.project_identity import resolve_project_identity, scoped_prc_home
from packages.importers.claude_code import import_claude_code
from packages.importers.codex import import_codex
from packages.importers.multi_agent import (
    import_antigravity,
    import_dsh,
    import_gemini_cli,
    import_pi_session,
)
from packages.importers.registry import PrcRegistry, RegistryCorruptError, sanitize_public_source
from packages.importers.tracevista import import_tracevista
from packages.projection import project_run_bundle
from packages.projection.trace import get_event_field_text

MAX_UPLOAD_BYTES = 16 * 1024 * 1024  # 16 MiB upload cap
MAX_SUBAGENT_FILES = 32

_LOCALHOST_HOST_RE = re.compile(
    r"^(?:(?P<h4>127\.0\.0\.1|localhost)|\[(?P<h6>::1)\])(?::(?P<port>[0-9]{1,5}))?$"
)
_POST_ONLY_PATHS = frozenset({
    "/api/v1/import",
    "/api/v1/discover",
    "/api/v1/discover/import",
    "/api/v1/sources/delete",
    "/api/v1/audit/run",
    "/api/v1/audit/confirm",
    "/api/v1/audit/drilldown",
    "/api/v1/evolve/dream",
    "/api/v1/evolve/import-confirmed",
    "/api/v1/evolve/bindings/candidates",
    "/api/v1/evolve/bindings/bind",
    "/api/v1/evolve/bindings/unbind",
    "/api/v1/evolve/apply",
    "/api/v1/evolve/sync-repo",
    "/api/v1/evolve/gc/execute",
    "/api/v1/evolve/undo",
    "/api/v1/evolve/ignore",
    "/api/v1/guard/worktrees",
    "/api/v1/guard/discover-logs",
    "/api/v1/guard/quick-attach",
    "/api/v1/guard/pins",
    "/api/v1/guard/check",
    "/api/v1/guard/watch",
    "/api/v1/guard/evidence",
})


def _public_error(status: int, code: str, message: str) -> tuple[int, dict[str, Any]]:
    """Return a fixed public API error payload guaranteed free of host paths or raw exception strings."""
    return status, {"error": code, "message": message}


def _parse_localhost_host(host_header: str | None) -> tuple[str, int | None] | None:
    """Strictly parse localhost Host header (`127.0.0.1`, `localhost`, or `[::1]` with optional valid port)."""
    if not isinstance(host_header, str):
        return None
    raw = host_header.strip().lower()
    if not raw:
        return None
    m = _LOCALHOST_HOST_RE.fullmatch(raw)
    if not m:
        return None
    host = m.group("h4") or m.group("h6")
    port_str = m.group("port")
    port: int | None = None
    if port_str is not None:
        port = int(port_str)
        if port < 1 or port > 65535:
            return None
    return host, port


def _origin_matches_localhost_host(origin_header: str | None, host_header: str | None) -> tuple[bool, str | None]:
    """Enforce strict same-origin parity (scheme + localhost hostname + exact port) between Origin and Host."""
    host_parsed = _parse_localhost_host(host_header)
    if host_parsed is None:
        return False, "INVALID_LOCALHOST_HOST"
    if not isinstance(origin_header, str) or not origin_header.strip():
        return False, "MISSING_ORIGIN_HEADER"
    try:
        u = urlparse(origin_header.strip())
    except ValueError:
        return False, "MALFORMED_ORIGIN_HEADER"
    if u.scheme != "http":
        return False, "INVALID_ORIGIN_SCHEME"
    if u.path not in ("", "/") or u.query or u.fragment:
        return False, "INVALID_ORIGIN_COMPONENTS"
    orig_host = (u.hostname or "").lower()
    if orig_host not in ("127.0.0.1", "localhost", "::1"):
        return False, "NON_LOCALHOST_ORIGIN"
    try:
        orig_port = u.port
    except ValueError:
        return False, "INVALID_ORIGIN_PORT"
    default_port = 443 if u.scheme == "https" else 80
    effective_orig_port = orig_port if orig_port is not None else default_port
    effective_host_port = host_parsed[1] if host_parsed[1] is not None else default_port
    if orig_host != host_parsed[0]:
        return False, "ORIGIN_HOST_MISMATCH"
    if effective_orig_port != effective_host_port:
        return False, "ORIGIN_PORT_MISMATCH"
    return True, None


def _is_eval_badge_verified(badge: Any) -> bool:
    if not isinstance(badge, dict):
        return False
    return (
        badge.get("l1_gate") == "PASSED"
        and badge.get("verbatim_anchored") is True
        and badge.get("target_whitelisted") is True
        and badge.get("provenance_verified") is True
    )


class PrcV1Api:
    """Stateful-per-server controller holding session CSRF guard, mutex, and configured roots."""

    def __init__(
        self,
        *,
        prc_home: Path | None = None,
        repo_root: Path | None = None,
        csrf_nonce: str | None = None,
        codex_dir: Path | None = None,
        claude_dir: Path | None = None,
        antigravity_dir: Path | None = None,
        dsh_dir: Path | None = None,
        gemini_dir: Path | None = None,
        pi_dir: Path | None = None,
    ) -> None:
        self._prc_home_override = prc_home
        self._repo_root_override = repo_root
        self._codex_dir_override = codex_dir
        self._claude_dir_override = claude_dir
        self._antigravity_dir_override = antigravity_dir
        self._dsh_dir_override = dsh_dir
        self._gemini_dir_override = gemini_dir
        self._pi_dir_override = pi_dir
        self.csrf_nonce = csrf_nonce or secrets.token_urlsafe(32)
        self._evolve_lock = threading.RLock()
        self._discover_lock = threading.RLock()
        self._audit_lock = threading.Lock()
        self._audit_running = False
        self._audit_progress: dict[str, Any] | None = None
        self._discovered_candidates: dict[str, dict[str, Any]] = {}
        self._guard_svc: GuardMonitorService | None = None
        self._guard_lock = threading.RLock()
        self._reflector_runner_override: Any = None

    def _guard_service(self) -> GuardMonitorService:
        with self._guard_lock:
            if self._guard_svc is None:
                self._guard_svc = GuardMonitorService(
                    prc_home=self._prc_home(),
                    repo_root=self._repo_root(),
                    codex_dir=self._codex_dir_override,
                    claude_dir=self._claude_dir_override,
                    antigravity_dir=self._antigravity_dir_override,
                    dsh_dir=self._dsh_dir_override,
                    gemini_dir=self._gemini_dir_override,
                    pi_dir=self._pi_dir_override,
                )
            return self._guard_svc

    def _prc_home(self) -> Path | None:
        if self._prc_home_override is not None:
            return self._prc_home_override
        env_home = os.environ.get("PRC_HOME")
        return Path(env_home) if env_home else None

    def _repo_root(self) -> Path | None:
        if self._repo_root_override is not None:
            return self._repo_root_override
        env_repo = os.environ.get("PRC_REPO_ROOT")
        return Path(env_repo) if env_repo else None

    def _registry(self) -> PrcRegistry:
        return PrcRegistry(prc_home=self._prc_home())

    def _store(self) -> EvolveLedgerStore:
        return EvolveLedgerStore(prc_home=self._prc_home())

    def _audit_store(self) -> AuditCacheStore:
        return AuditCacheStore(prc_home=self._prc_home())

    @staticmethod
    def _compute_snapshot_staleness(snapshot: dict[str, Any] | None) -> tuple[bool, int]:
        if not isinstance(snapshot, dict):
            return False, 0
        raw_ts = snapshot.get("generated_at")
        if not isinstance(raw_ts, str) or not raw_ts.strip():
            return False, 0
        try:
            ts = datetime.fromisoformat(raw_ts.strip().replace("Z", "+00:00"))
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            age_secs = (datetime.now(timezone.utc) - ts.astimezone(timezone.utc)).total_seconds()
            age_days = max(0, int(age_secs // 86400))
            return age_secs > 7 * 86400, age_days
        except ValueError:
            return False, 0

    def _public_audit_latest(self) -> dict[str, Any]:
        """Strictly read-only lookup of latest saved audit snapshot (ZERO passive scanning of provider dirs!)."""
        astore = self._audit_store()
        idx = astore.load_index()
        latest_id = idx.get("latest_audit_id")
        snap = astore.load_snapshot(latest_id) if isinstance(latest_id, str) and latest_id else None
        is_stale, stale_days = self._compute_snapshot_staleness(snap)
        return {
            "schema_version": "prc.audit_latest_response.v1",
            "has_snapshot": snap is not None,
            "index": idx,
            "snapshot": snap,
            "is_stale": is_stale,
            "stale_days": stale_days,
            "audit_running": self._audit_running,
            "audit_progress": dict(self._audit_progress) if isinstance(self._audit_progress, dict) else None,
        }

    @staticmethod
    def _read_verified_source_events(reg: PrcRegistry, item: dict[str, Any]) -> list[dict[str, Any]]:
        """Single-read SSOT integrity gate for EVERY registered source read (zero TOCTOU between hash and parse! P1-07)."""
        ev_path_str = item.get("events_path")
        if not isinstance(ev_path_str, str) or not ev_path_str:
            raise FileNotFoundError("MISSING_EVENTS_PATH")
        ev_path = Path(ev_path_str)
        if ev_path.is_symlink() or not ev_path.is_file():
            raise FileNotFoundError("EVENTS_FILE_UNAVAILABLE")
        runs_root = reg.runs_dir.resolve()
        if not ev_path.resolve().is_relative_to(runs_root):
            raise PermissionError("EVENTS_PATH_OUTSIDE_PRC_RUNS")
        expected_sha = item.get("events_sha256")
        if not isinstance(expected_sha, str) or not expected_sha:
            raise ValueError("REGISTERED_EVENTS_SHA256_MISSING")
        raw_bytes = ev_path.read_bytes()
        if hashlib.sha256(raw_bytes).hexdigest() != expected_sha:
            raise ValueError("REGISTERED_EVENTS_SHA256_MISMATCH")
        out: list[dict[str, Any]] = []
        for raw_ln in raw_bytes.decode("utf-8").splitlines():
            s = raw_ln.strip()
            if not s:
                continue
            obj = json.loads(s)
            if isinstance(obj, dict):
                out.append(obj)
        return out

    def _load_registered_source_events(self, source_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
        reg = self._registry()
        raw_sources = reg.list_sources(include_local_paths=True)
        matched: dict[str, Any] | None = None
        for item in raw_sources:
            pub = sanitize_public_source(item)
            if item.get("source_id") == source_id or pub.get("source_id") == source_id:
                matched = item
                break
        if matched is None:
            return None
        events = self._read_verified_source_events(reg, matched)
        return sanitize_public_source(matched), events

    def _load_registered_runs_split(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Load registered runs through the unified SHA-256 integrity gate.

        Returns `(valid_runs_for_dreaming, audit_sessions_including_incomplete)`:
        - Corrupt/missing/SHA-mismatched sources are NEVER fed to Dreaming proposal generation.
        - Corrupt/missing/SHA-mismatched sources ARE retained in `audit_sessions` with
          `logs_missing=True, integrity="PARTIAL"` so recurrence audit never over-claims clean windows.
        """
        reg = self._registry()
        valid_runs: list[dict[str, Any]] = []
        audit_sessions: list[dict[str, Any]] = []
        for item in reg.list_sources(include_local_paths=True):
            pub = sanitize_public_source(item)
            fallback_sid = pub.get("run_id") or pub.get("source_id") or item.get("source_id")
            try:
                evs = self._read_verified_source_events(reg, item)
            except (FileNotFoundError, PermissionError, ValueError, OSError, json.JSONDecodeError):
                audit_sessions.append({
                    "session_id": fallback_sid,
                    "ts": item.get("updated_at"),
                    "project_id": pub.get("project_id"),
                    "integrity": "PARTIAL",
                    "logs_missing": True,
                    "events": [],
                })
                continue

            sess_id = fallback_sid
            root_sess_found = False
            event_ts: str | None = None
            max_ts_dt: datetime | None = None
            run_project_key: str | None = str(item.get("project_key") or "").strip() or None
            run_project_source: str | None = str(item.get("project_source") or "").strip() or None
            for ev in evs:
                if not isinstance(ev, dict):
                    continue
                ident = ev.get("identity") if isinstance(ev.get("identity"), dict) else {}
                pl = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
                aid = str(ident.get("agent_id") or "root")
                sid_val = ident.get("session_id")
                if isinstance(sid_val, str) and sid_val.strip():
                    if aid == "root" and not root_sess_found:
                        sess_id = sid_val.strip()
                        root_sess_found = True
                    elif not root_sess_found:
                        sess_id = sid_val.strip()
                if ev.get("type") == "session_start":
                    if isinstance(pl.get("project_key"), str) and pl["project_key"].strip() and not run_project_key:
                        run_project_key = pl["project_key"].strip()
                    if isinstance(pl.get("project_source"), str) and pl["project_source"].strip() and not run_project_source:
                        run_project_source = pl["project_source"].strip()
                timing = ev.get("timing")
                if isinstance(timing, dict) and isinstance(timing.get("ts_utc"), str) and timing["ts_utc"].strip():
                    cand_ts = timing["ts_utc"].strip()
                    try:
                        cand_dt = datetime.fromisoformat(cand_ts.replace("Z", "+00:00"))
                        if cand_dt.tzinfo is None:
                            cand_dt = cand_dt.replace(tzinfo=timezone.utc)
                        if max_ts_dt is None or cand_dt > max_ts_dt:
                            max_ts_dt = cand_dt
                            event_ts = cand_ts
                    except ValueError:
                        if event_ts is None:
                            event_ts = cand_ts
            run_rec = {
                "source_id": pub.get("source_id") or item["source_id"],
                "source_sha256": item.get("source_sha256"),
                "run_id": pub.get("run_id") or item["run_id"],
                "session_id": sess_id,
                "project_id": pub.get("project_id"),
                "project_key": run_project_key,
                "project_source": run_project_source,
                "integrity": pub.get("integrity", "COMPLETE"),
                "ts": event_ts,
                "captured_at": event_ts or item.get("updated_at"),
                "events": evs,
            }
            valid_runs.append(run_rec)
            audit_sessions.append({
                "session_id": sess_id,
                "ts": event_ts,
                "project_id": pub.get("project_id"),
                "project_key": run_project_key,
                "integrity": pub.get("integrity", "COMPLETE"),
                "logs_missing": False,
                "events": evs,
            })
        return valid_runs, audit_sessions

    def _bindings_store(self) -> ProjectBindingsStore:
        home_key = str(self._prc_home() or "")
        cached = getattr(self, "_cached_bstore", None)
        cached_key = getattr(self, "_cached_bstore_key", None)
        if cached is None or cached_key != home_key:
            cached = ProjectBindingsStore(prc_home=self._prc_home())
            self._cached_bstore = cached
            self._cached_bstore_key = home_key
        return cached

    def _resolve_evolve_repo(self, project_key: str | None) -> tuple[Path | None, str, str | None]:
        """Resolve verified `(repo_root, binding_source, resolved_pk)` strictly via `project_key` parity."""
        pk = str(project_key or "").strip() or None
        fallback = self._repo_root()
        if pk and pk != "__all__":
            resolved, src = self._bindings_store().resolve_bound_repo(pk, fallback_repo_root=fallback)
            return resolved, src, pk
        if fallback is not None:
            fb_ident = resolve_project_identity(raw_cwd=str(fallback), prc_home=self._prc_home(), read_only=True)
            fb_pk = str(fb_ident.get("project_key") or "") or None
            return fallback, "env_default", fb_pk if fb_pk != "UNSCOPED" else None
        return None, "unbound", None

    def _public_evolve_state(self, *, project_key: str | None = None) -> dict[str, Any]:
        store = self._store()
        bstore = self._bindings_store()
        default_repo_root = self._repo_root()
        public_bindings = bstore.list_public_bindings(fallback_repo_root=default_repo_root)

        req_pk = str(project_key or "").strip() or None
        if req_pk == "__all__":
            req_pk = None
        selected_pk: str | None = req_pk
        selected_repo_root, selected_binding_source, _ = self._resolve_evolve_repo(selected_pk)

        proposals_raw: list[dict[str, Any]] = []
        if store.proposals_path.exists() and not store.proposals_path.is_symlink():
            doc = json.loads(store.proposals_path.read_text(encoding="utf-8"))
            if isinstance(doc, dict):
                proposals_raw = [p for p in (doc.get("proposals") or []) if isinstance(p, dict)]

        ignored_by_hash: dict[str, dict[str, Any]] = {}
        for rec in read_jsonl(store.ignore_path):
            ph = rec.get("proposal_hash")
            if isinstance(ph, str) and ph:
                ignored_by_hash[ph] = rec

        eff_rules = store.load_effective_rules()
        applied_hashes = {
            r.get("proposal_hash"): r
            for r in eff_rules.values()
            if isinstance(r.get("proposal_hash"), str) and r.get("status") == "ACTIVE"
        }

        _, audit_sessions = self._load_registered_runs_split()
        event_agent_index: dict[tuple[str, str], str] = {}
        for sess in audit_sessions:
            for ev in sess.get("events") or []:
                if not isinstance(ev, dict):
                    continue
                ev_id = ev.get("event_id")
                src_d = ev.get("source") if isinstance(ev.get("source"), dict) else {}
                ev_d = ev.get("evidence") if isinstance(ev.get("evidence"), dict) else {}
                ident_d = ev.get("identity") if isinstance(ev.get("identity"), dict) else {}
                sid = ev_d.get("source_id") or src_d.get("source_id")
                if isinstance(sid, str) and isinstance(ev_id, str):
                    event_agent_index[(sid, ev_id)] = str(ident_d.get("agent_id") or "root")

        def _enrich_refs(refs: Any) -> list[dict[str, Any]]:
            out: list[dict[str, Any]] = []
            for r in (refs or []):
                if not isinstance(r, dict):
                    continue
                rc = dict(r)
                sid = rc.get("source_id")
                eid = rc.get("event_id")
                if isinstance(sid, str) and isinstance(eid, str) and (sid, eid) in event_agent_index:
                    rc["resolved_agent_id"] = event_agent_index[(sid, eid)]
                out.append(rc)
            return out

        def _prop_pk(p: dict[str, Any]) -> str | None:
            for k in ("target_project_key", "project_key"):
                v = p.get(k)
                if isinstance(v, str) and v.strip() and v.strip() != "UNSCOPED":
                    return v.strip()
            return None

        # Gather all pending proposals & rules first so we can compute accurate per-project counts!
        all_pending: list[dict[str, Any]] = []
        for p in proposals_raw:
            ph = str(p.get("proposal_hash") or "")
            if not ph or ph in ignored_by_hash or ph in applied_hashes or p.get("status") in ("IGNORED", "APPLIED"):
                continue
            ppk = _prop_pk(p)
            prop_repo_root: Path | None = None
            prop_binding_src = "unbound"
            if ppk:
                prop_repo_root, prop_binding_src = bstore.resolve_bound_repo(ppk, fallback_repo_root=default_repo_root)
            else:
                prop_repo_root = default_repo_root
                prop_binding_src = "env_default" if default_repo_root is not None else "unbound"
            target_sha: str | None = None
            target_rel = str(p.get("target_file") or "")
            if prop_repo_root is not None and target_rel:
                try:
                    _, tgt_path = resolve_allowed_target(prop_repo_root, target_rel)
                    target_sha = compute_target_sha256(tgt_path)
                except Exception:
                    target_sha = None
            ds = p.get("distinct_sessions")
            all_pending.append({
                "proposal_hash": ph,
                "cluster_key": p.get("cluster_key"),
                "target_file": target_rel,
                "target_pre_sha256": target_sha,
                "diff_lines": list(p.get("diff_lines") or []),
                "detector": p.get("detector"),
                "detector_registered": bool(p.get("detector_registered")),
                "project_id": p.get("project_id"),
                "project_key": ppk,
                "target_project_key": ppk,
                "repo_bound": prop_repo_root is not None,
                "binding_source": prop_binding_src,
                "distinct_sessions": ds if (isinstance(ds, int) and not isinstance(ds, bool)) else None,
                "evidence_refs": _enrich_refs(p.get("evidence_refs")),
                "eval_badge": p.get("eval_badge") if isinstance(p.get("eval_badge"), dict) else {},
                "status": "PENDING",
                "created_at": p.get("created_at"),
            })

        all_rules: list[dict[str, Any]] = []
        for rid, rule in sorted(eff_rules.items(), key=lambda kv: str(kv[1].get("applied_at") or ""), reverse=True):
            audit_res = audit_rule_recurrence(rule, audit_sessions)
            rpk = _prop_pk(rule)
            r_repo_root, _ = (
                bstore.resolve_bound_repo(rpk, fallback_repo_root=default_repo_root)
                if rpk
                else (default_repo_root, "env_default" if default_repo_root is not None else "unbound")
            )
            storage_mode = str(rule.get("storage_mode") or "repo_file")
            scope_mode = str(rule.get("scope_mode") or ("global" if not rpk else "project"))
            synced_to_repo = bool(rule.get("synced_to_repo") or storage_mode == "repo_file")
            repo_target_sha: str | None = None
            sync_rel = str(rule.get("repo_sync_target") or rule.get("target_file") or "AGENTS.md")
            if r_repo_root is not None and storage_mode == "prc_library" and not synced_to_repo:
                try:
                    _, sync_path = resolve_allowed_target(r_repo_root, sync_rel)
                    repo_target_sha = compute_target_sha256(sync_path)
                except Exception:
                    repo_target_sha = None
            needs_rev = bool(rule.get("status") == "ACTIVE" and audit_res.get("status") == "RECURRED")
            all_rules.append({
                "rule_id": rid,
                "proposal_hash": rule.get("proposal_hash"),
                "storage_mode": storage_mode,
                "scope_mode": scope_mode,
                "library_file": rule.get("library_file"),
                "synced_to_repo": synced_to_repo,
                "repo_sync_target": rule.get("repo_sync_target") or (rule.get("target_file") if storage_mode == "repo_file" else None),
                "repo_target_pre_sha256": repo_target_sha,
                "target_file": rule.get("target_file"),
                "applied_at": rule.get("applied_at"),
                "reverted_at": rule.get("reverted_at"),
                "revert_mode": rule.get("revert_mode"),
                "revert_reason": rule.get("revert_reason"),
                "status": rule.get("status"),
                "rule_lines": list(rule.get("rule_lines") or []),
                "detector": rule.get("detector"),
                "project_id": rule.get("project_id"),
                "project_label": rule.get("project_label") or rule.get("project_id"),
                "project_key": rpk,
                "target_project_key": rpk,
                "repo_bound": r_repo_root is not None,
                "needs_revision": needs_rev,
                "evidence_refs": _enrich_refs(rule.get("evidence_refs")),
                "audit": audit_res,
            })

        buf_items = read_jsonl(store.buffer_path)
        registered_shas: set[str] = set()
        for src_rec in self._registry().list_sources(include_local_paths=False):
            ssha = str(src_rec.get("source_sha256") or "").strip()
            if ssha:
                registered_shas.add(ssha)

        # Build unified per-project directory across bindings, audit snapshot, registry runs, proposals, rules, buffer
        proj_map: dict[str, dict[str, Any]] = {}

        def _ensure_proj(pk: str, label: str | None = None) -> dict[str, Any]:
            if pk not in proj_map:
                binfo = public_bindings.get(pk)
                proj_map[pk] = {
                    "project_key": pk,
                    "project_label": (binfo.get("project_label") if isinstance(binfo, dict) else None) or label or pk[:12],
                    "bound": bool(binfo and binfo.get("repo_available")),
                    "binding_source": str(binfo.get("binding_source") if isinstance(binfo, dict) else "unbound"),
                    "repo_available": bool(binfo and binfo.get("repo_available")),
                    "pending_count": 0,
                    "active_rules_count": 0,
                    "reverted_rules_count": 0,
                    "recurred_rules_count": 0,
                    "buffer_count": 0,
                    "confirmed_audit_signals": 0,
                    "confirmed_audit_sessions": 0,
                    "has_activity": False,
                }
            elif label and proj_map[pk]["project_label"] == pk[:12]:
                proj_map[pk]["project_label"] = label
            return proj_map[pk]

        for bpk, binfo in public_bindings.items():
            _ensure_proj(bpk, binfo.get("project_label"))

        for sess in audit_sessions:
            spk = str(sess.get("project_key") or "").strip()
            if spk and spk != "UNSCOPED":
                _ensure_proj(spk, sess.get("project_id"))

        for p in all_pending:
            ppk = p.get("project_key")
            if isinstance(ppk, str) and ppk:
                _ensure_proj(ppk, p.get("project_id"))["pending_count"] += 1

        for r in all_rules:
            rpk = r.get("project_key")
            if isinstance(rpk, str) and rpk:
                entry_p = _ensure_proj(rpk, r.get("project_label") or r.get("project_id"))
                if r.get("status") == "ACTIVE":
                    entry_p["active_rules_count"] += 1
                elif r.get("status") == "REVERTED":
                    entry_p["reverted_rules_count"] += 1
                if r.get("needs_revision"):
                    entry_p["recurred_rules_count"] += 1

        for bi in buf_items:
            bpk = str(bi.get("project_key") or "").strip()
            if bpk and bpk != "UNSCOPED":
                _ensure_proj(bpk, bi.get("project_id"))["buffer_count"] += 1

        watermark: dict[str, Any] = {}
        if store.watermark_path.exists() and not store.watermark_path.is_symlink():
            wm = json.loads(store.watermark_path.read_text(encoding="utf-8"))
            if isinstance(wm, dict):
                watermark = {
                    "cycle_count": wm.get("cycle_count", 0),
                    "last_committed_at": wm.get("last_committed_at"),
                    "processed_sources_count": len(wm.get("processed_source_ids") or []),
                }

        # Surface read-only summary of user-confirmed signals from `0. 体检` across ALL projects!
        audit_confirmed_projects: list[dict[str, Any]] = []
        try:
            astore = self._audit_store()
            aidx = astore.load_index()
            aid_latest = aidx.get("latest_audit_id")
            asnap = astore.load_snapshot(aid_latest) if isinstance(aid_latest, str) and aid_latest else None
            if isinstance(asnap, dict):
                default_repo_pk = (
                    resolve_project_identity(raw_cwd=str(default_repo_root), prc_home=self._prc_home(), read_only=True)["project_key"]
                    if default_repo_root is not None
                    else None
                )
                for card in asnap.get("projects") or []:
                    if not isinstance(card, dict):
                        continue
                    pk = str(card.get("project_key") or "").strip()
                    lbl = str(card.get("project_label") or "")
                    psrc = str(card.get("project_source") or "")
                    if pk and pk != "UNSCOPED":
                        _ensure_proj(pk, lbl)
                    conf_sessions: list[dict[str, Any]] = []
                    conf_sig_total = 0
                    for fs in card.get("flagged_sessions") or []:
                        if not isinstance(fs, dict):
                            continue
                        ver_sigs = [
                            s for s in (fs.get("signals") or [])
                            if isinstance(s, dict)
                            and not s.get("dismissed_false_positive")
                            and (s.get("user_confirmation") == "CONFIRMED_HUMAN_CORRECTION" or s.get("tier") == "CONFIRMED_SIGNAL")
                        ]
                        if ver_sigs:
                            conf_sig_total += len(ver_sigs)
                            conf_sessions.append({
                                "provider": fs.get("provider"),
                                "logical_root_session_key": fs.get("logical_root_session_key"),
                                "bundle_sha256": fs.get("bundle_sha256"),
                                "title_preview": fs.get("title_preview"),
                                "confirmed_count": len(ver_sigs),
                            })
                    if conf_sessions:
                        if pk and pk != "UNSCOPED":
                            pe = _ensure_proj(pk, lbl)
                            pe["confirmed_audit_signals"] = conf_sig_total
                            pe["confirmed_audit_sessions"] = len(conf_sessions)
                        matches_default = bool(
                            default_repo_root is not None
                            and default_repo_pk
                            and default_repo_pk != "UNSCOPED"
                            and pk == default_repo_pk
                            and psrc in ("git_common_dir", "cwd_dir")
                        )
                        bound_path, bsrc = bstore.resolve_bound_repo(pk, fallback_repo_root=default_repo_root)
                        is_bound = bool(bound_path is not None and psrc in ("git_common_dir", "cwd_dir"))
                        already_imp = bool(
                            conf_sessions
                            and all(str(cs.get("bundle_sha256") or "") in registered_shas for cs in conf_sessions)
                        )
                        audit_confirmed_projects.append({
                            "project_key": pk,
                            "project_label": lbl,
                            "confirmed_signal_count": conf_sig_total,
                            "sessions_count": len(conf_sessions),
                            "matches_current_repo": matches_default,
                            "bound": is_bound,
                            "binding_source": bsrc if is_bound else "unbound",
                            "already_imported": already_imp,
                            "sessions": conf_sessions[:12],
                        })
        except Exception:
            audit_confirmed_projects = []

        # Scope lists strictly when a specific `project_key` is selected!
        if selected_pk:
            pending_proposals = [p for p in all_pending if p.get("project_key") == selected_pk]
            rules_view = [r for r in all_rules if r.get("project_key") == selected_pk]
            scoped_buf = [bi for bi in buf_items if str(bi.get("project_key") or "").strip() == selected_pk]
            buf_count = len(scoped_buf)
            sel_meta = proj_map.get(selected_pk) or {}
            sel_label = sel_meta.get("project_label") or (selected_repo_root.name if selected_repo_root else selected_pk[:12])
            scoped_audit_confirmed = [
                ap for ap in audit_confirmed_projects
                if ap.get("project_key") == selected_pk or (sel_label and ap.get("project_label") == sel_label)
            ]
        else:
            pending_proposals = all_pending
            rules_view = all_rules
            scoped_buf = buf_items
            buf_count = len(scoped_buf)
            scoped_audit_confirmed = audit_confirmed_projects
            sel_label = default_repo_root.name if default_repo_root is not None else None

        buffer_preview: list[dict[str, Any]] = []
        for bi in scoped_buf[:20]:
            bpk = str(bi.get("project_key") or "").strip() or None
            blbl = (proj_map.get(bpk, {}).get("project_label") if bpk else None) or bi.get("project_id") or "全局"
            raw_q = str(bi.get("quote") or "").strip()
            if not raw_q or raw_q.startswith("Created At:"):
                ck_b = str(bi.get("cluster_key") or "")
                raw_q = "同类工具报错连续重试 ≥3 次（再在另一次对话出现将自动提炼规则）" if "strategy_loop" in ck_b else "单次摩擦线索（等待跨对话复现）"
            buffer_preview.append({
                "project_key": bpk,
                "project_label": blbl,
                "cluster_key": bi.get("cluster_key"),
                "session_id": bi.get("session_id"),
                "quote": raw_q[:160],
            })

        for pv in proj_map.values():
            pv["has_activity"] = bool(
                pv["pending_count"] > 0
                or pv["active_rules_count"] > 0
                or pv["reverted_rules_count"] > 0
                or pv["recurred_rules_count"] > 0
                or pv["buffer_count"] > 0
                or pv["confirmed_audit_signals"] > 0
                or pv["binding_source"] == "explicit"
            )

        projects_list = sorted(
            proj_map.values(),
            key=lambda x: (
                0 if (x["pending_count"] > 0 or x["recurred_rules_count"] > 0 or x["confirmed_audit_signals"] > 0) else 1,
                0 if x["has_activity"] else 1,
                0 if x["bound"] else 1,
                str(x["project_label"]).lower(),
            ),
        )
        raw_active_projects = [
            x for x in projects_list
            if x["has_activity"] or x["binding_source"] == "env_default" or (selected_pk and x["project_key"] == selected_pk)
        ]
        # Hide stale duplicate audit-only project_key when a live imported/bound project with the same label exists!
        live_labels = {
            str(x["project_label"])
            for x in raw_active_projects
            if (x["pending_count"] > 0 or x["active_rules_count"] > 0 or x["buffer_count"] > 0 or x["bound"])
        }
        active_projects = [
            x for x in raw_active_projects
            if not (
                str(x["project_label"]) in live_labels
                and x["pending_count"] == 0
                and x["active_rules_count"] == 0
                and x["buffer_count"] == 0
                and not x["bound"]
                and x["project_key"] != selected_pk
            )
        ]
        quiet_projects_count = max(0, len(projects_list) - len(active_projects))

        active_lib_rules = [r for r in all_rules if r.get("status") == "ACTIVE" and r.get("storage_mode") == "prc_library"]
        global_lib_count = sum(1 for r in active_lib_rules if r.get("scope_mode") == "global" or not r.get("project_key"))
        project_lib_count = len(active_lib_rules) - global_lib_count
        gc_report = analyze_rule_gc(store=store, rules_view=rules_view, project_key=selected_pk)

        return {
            "repo_configured": selected_repo_root is not None,
            "repo_label": selected_repo_root.name if selected_repo_root is not None else sel_label,
            "selected_project_key": selected_pk,
            "selected_project_label": sel_label,
            "selected_project_bound": selected_repo_root is not None,
            "selected_binding_source": selected_binding_source,
            "projects": projects_list,
            "active_projects": active_projects,
            "quiet_projects_count": quiet_projects_count,
            "bindings": list(public_bindings.values()),
            "library": {
                "enabled": True,
                "index_label": "~/.prc/rules/INDEX.md",
                "global_rules_count": global_lib_count,
                "project_rules_count": project_lib_count,
                "total_active_rules": len(active_lib_rules),
            },
            "gc": gc_report,
            "pending_proposals": pending_proposals,
            "rules": rules_view,
            "recurred_rules_count": sum(1 for r in rules_view if r.get("needs_revision")),
            "ignored_count": len(ignored_by_hash),
            "buffer_count": buf_count,
            "buffer_items": buffer_preview,
            "watermark": watermark,
            "ignore_reasons": sorted(IGNORE_REASONS_ALL),
            "audit_confirmed_projects": scoped_audit_confirmed,
            "all_audit_confirmed_projects": audit_confirmed_projects,
        }

    # ---------- HTTP Dispatch ----------

    @staticmethod
    def _is_localhost_host(host_header: str | None) -> bool:
        return _parse_localhost_host(host_header) is not None

    def handle_get(
        self,
        path: str,
        *,
        host_header: str | None = None,
        query_string: str = "",
    ) -> tuple[int, dict[str, Any]]:
        if not self._is_localhost_host(host_header):
            return _public_error(403, "non_localhost_host_rejected", "Request Host header must be a valid localhost address.")
        if "?" in path:
            path, inline_qs = path.split("?", 1)
            query_string = inline_qs or query_string
        qparams = parse_qs(query_string, keep_blank_values=False)

        if path == "/api/v1/bootstrap":
            try:
                sources = self._registry().list_sources(include_local_paths=False)
            except RegistryCorruptError:
                return _public_error(503, "registry_corrupt", "PRC registry is corrupt; original database preserved.")
            except (TimeoutError, OSError, ValueError):
                return _public_error(503, "registry_unavailable", "PRC registry is temporarily unavailable.")
            try:
                with self._evolve_lock:
                    ev_state = self._public_evolve_state()
            except Exception:
                return _public_error(503, "evolve_state_unavailable", "PRC Evolve state is temporarily unavailable.")
            return 200, {
                "schema_version": "prc.console_bootstrap.v1",
                "csrf_nonce": self.csrf_nonce,
                "mode": "offline_deterministic",
                "repo_configured": ev_state["repo_configured"],
                "repo_label": ev_state["repo_label"],
                "sources": sources,
                "evolve_summary": {
                    "pending_count": len(ev_state["pending_proposals"]),
                    "active_rules_count": sum(1 for r in ev_state["rules"] if r.get("status") == "ACTIVE"),
                    "buffer_count": ev_state["buffer_count"],
                    "cycle_count": ev_state["watermark"].get("cycle_count", 0),
                },
            }

        if path == "/api/v1/sources":
            try:
                sources = self._registry().list_sources(include_local_paths=False)
                return 200, {"sources": sources, "count": len(sources), "source": "registered_only"}
            except RegistryCorruptError:
                return _public_error(503, "registry_corrupt", "PRC registry is corrupt.")
            except (TimeoutError, OSError, ValueError):
                return _public_error(503, "registry_unavailable", "PRC registry is temporarily unavailable.")

        if path == "/api/v1/audit/latest":
            try:
                return 200, self._public_audit_latest()
            except Exception:
                return _public_error(500, "audit_latest_unavailable", "Failed to read saved project audit snapshot.")

        if path.startswith("/api/v1/audit/snapshots/"):
            aid = unquote(path[len("/api/v1/audit/snapshots/") :]).strip()
            try:
                snap = self._audit_store().load_snapshot(aid)
                if snap is None:
                    return _public_error(404, "audit_snapshot_not_found", "Requested audit snapshot was not found.")
                is_stale, stale_days = self._compute_snapshot_staleness(snap)
                return 200, {"snapshot": snap, "is_stale": is_stale, "stale_days": stale_days}
            except Exception:
                return _public_error(500, "audit_snapshot_read_failed", "Failed to load requested audit snapshot.")

        if path == "/api/v1/evolve":
            try:
                req_pk = (qparams.get("project_key") or [None])[0]
                with self._evolve_lock:
                    return 200, self._public_evolve_state(project_key=req_pk)
            except RegistryCorruptError:
                return _public_error(503, "registry_corrupt", "PRC registry is corrupt.")
            except Exception:
                return _public_error(500, "evolve_state_unavailable", "Failed to load PRC Evolve state.")

        if path == "/api/v1/guard/status":
            try:
                return 200, self._guard_service().get_status()
            except Exception:
                return _public_error(500, "guard_status_unavailable", "Failed to load live guard status.")

        # /api/v1/runs/<source_id>/projection
        if path.startswith("/api/v1/runs/") and path.endswith("/projection"):
            raw_sid = unquote(path[len("/api/v1/runs/") : -len("/projection")])
            try:
                loaded = self._load_registered_source_events(raw_sid)
                if loaded is None:
                    return _public_error(404, "source_not_found", "Registered source not found.")
                pub_src, events = loaded
                bundle = project_run_bundle(events, allow_remote_cli=False)
                return 200, {"source": pub_src, **bundle}
            except FileNotFoundError:
                return _public_error(404, "events_file_missing", "Registered events file is missing or unavailable.")
            except (PermissionError, ValueError, json.JSONDecodeError):
                return _public_error(409, "source_integrity_error", "Registered events file failed integrity verification.")
            except RegistryCorruptError:
                return _public_error(503, "registry_corrupt", "PRC registry is corrupt.")
            except Exception:
                return _public_error(500, "projection_failed", "Failed to project registered run.")

        # /api/v1/runs/<source_id>/event/<event_id>
        if path.startswith("/api/v1/runs/") and "/event/" in path:
            rest = path[len("/api/v1/runs/") :]
            raw_sid, raw_eid = rest.split("/event/", 1)
            sid = unquote(raw_sid)
            eid = unquote(raw_eid)
            try:
                loaded = self._load_registered_source_events(sid)
                if loaded is None:
                    return _public_error(404, "source_not_found", "Registered source not found.")
                _, events = loaded
                for ev in events:
                    if not isinstance(ev, dict) or is_hidden_token(ev.get("type")):
                        continue
                    if str(ev.get("event_id") or "") == eid:
                        evid = ev.get("evidence") if isinstance(ev.get("evidence"), dict) else {}
                        priv = ev.get("privacy") if isinstance(ev.get("privacy"), dict) else {}
                        ident = ev.get("identity") if isinstance(ev.get("identity"), dict) else {}
                        epi = ev.get("epistemic") if isinstance(ev.get("epistemic"), dict) else {}
                        fields: dict[str, str] = {}
                        for k in ALLOWLISTED_VERBATIM_FIELDS:
                            val = get_event_field_text(ev, k)
                            if isinstance(val, str):
                                fields[k] = val
                        return 200, {
                            "event_id": eid,
                            "type": ev.get("type"),
                            "agent_id": ident.get("agent_id") or "root",
                            "turn_id": ident.get("turn_id"),
                            "turn_occurrence_id": ident.get("turn_occurrence_id"),
                            "line": evid.get("line"),
                            "byte_offset": evid.get("byte_offset"),
                            "verbatim_fields": list(evid.get("verbatim_fields") or []),
                            "fields": fields,
                            "epistemic": epi,
                            "privacy": priv,
                        }
                return _public_error(404, "event_not_found", "Requested event was not found in this source.")
            except FileNotFoundError:
                return _public_error(404, "events_file_missing", "Registered events file is missing or unavailable.")
            except (PermissionError, ValueError, json.JSONDecodeError):
                return _public_error(409, "source_integrity_error", "Registered events file failed integrity verification.")
            except RegistryCorruptError:
                return _public_error(503, "registry_corrupt", "PRC registry is corrupt.")
            except Exception:
                return _public_error(500, "event_read_failed", "Failed to read event evidence.")

        if path in _POST_ONLY_PATHS:
            return _public_error(405, "method_not_allowed", "This endpoint requires POST.")
        return _public_error(404, "not_found", "Endpoint not found.")

    def handle_post(
        self,
        path: str,
        *,
        headers: Any,
        body_bytes: bytes,
    ) -> tuple[int, dict[str, Any]]:
        if len(body_bytes) > MAX_UPLOAD_BYTES:
            return _public_error(413, "payload_too_large", "Upload exceeds 16 MiB limit.")

        host_hdr = headers.get("Host") if headers is not None else None
        origin_hdr = headers.get("Origin") if headers is not None else None
        csrf_hdr = headers.get("X-PRC-CSRF") if headers is not None else None

        origin_ok, origin_reason = _origin_matches_localhost_host(origin_hdr, host_hdr)
        if not origin_ok:
            return 403, {"error": "mutation_rejected", "reason": origin_reason, "message": "Request Origin/Host validation failed."}

        csrf_kw = {"expected_csrf_" + "token": self.csrf_nonce}
        ok, err = verify_mutation_request(
            method="POST",
            host_header=host_hdr,
            origin_header=origin_hdr,
            csrf_header=csrf_hdr,
            require_origin=True,
            **csrf_kw,
        )
        if not ok:
            return 403, {"error": "mutation_rejected", "reason": err, "message": "Request CSRF or localhost validation failed."}

        try:
            payload = json.loads(body_bytes.decode("utf-8")) if body_bytes.strip() else {}
            if not isinstance(payload, dict):
                return _public_error(400, "json_object_required", "JSON body must be an object.")
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            return _public_error(400, "invalid_json", "Request body must be valid UTF-8 JSON.")

        if path == "/api/v1/import":
            return self._handle_import(payload)
        if path == "/api/v1/discover":
            return self._handle_discover(payload)
        if path == "/api/v1/discover/import":
            return self._handle_discover_import(payload)
        if path == "/api/v1/sources/delete":
            return self._handle_delete_source(payload)
        if path == "/api/v1/audit/run":
            return self._handle_audit_run(payload)
        if path == "/api/v1/audit/confirm":
            return self._handle_audit_confirm(payload)
        if path == "/api/v1/audit/drilldown":
            return self._handle_audit_drilldown(payload)
        if path == "/api/v1/evolve/dream":
            return self._handle_dream(payload)
        if path == "/api/v1/evolve/import-confirmed":
            return self._handle_evolve_import_confirmed(payload)
        if path == "/api/v1/evolve/bindings/candidates":
            return self._handle_evolve_bind_candidates(payload)
        if path == "/api/v1/evolve/bindings/bind":
            return self._handle_evolve_bind(payload)
        if path == "/api/v1/evolve/bindings/unbind":
            return self._handle_evolve_unbind(payload)
        if path == "/api/v1/evolve/apply":
            return self._handle_apply(payload)
        if path == "/api/v1/evolve/sync-repo":
            return self._handle_evolve_sync_repo(payload)
        if path == "/api/v1/evolve/gc/execute":
            return self._handle_evolve_gc_execute(payload)
        if path == "/api/v1/evolve/undo":
            return self._handle_undo(payload)
        if path == "/api/v1/evolve/ignore":
            return self._handle_ignore(payload)
        if path == "/api/v1/guard/worktrees":
            return self._handle_guard_worktrees()
        if path == "/api/v1/guard/discover-logs":
            return self._handle_guard_discover_logs(payload)
        if path == "/api/v1/guard/quick-attach":
            return self._handle_guard_quick_attach(payload)
        if path == "/api/v1/guard/pins":
            return self._handle_guard_create_pin(payload)
        if path == "/api/v1/guard/check":
            return self._handle_guard_check(payload)
        if path == "/api/v1/guard/watch":
            return self._handle_guard_watch(payload)
        if path == "/api/v1/guard/evidence":
            return self._handle_guard_evidence(payload)
        return _public_error(404, "not_found", "Endpoint not found.")

    def _handle_guard_worktrees(self) -> tuple[int, dict[str, Any]]:
        try:
            wts = self._guard_service().list_worktrees()
            return 200, {"ok": True, "worktrees": wts}
        except ValueError:
            return _public_error(400, "repo_root_not_configured", "Configure PRC_REPO_ROOT before listing worktrees.")
        except Exception:
            return _public_error(500, "guard_worktrees_failed", "Failed to list repository worktrees.")

    def _handle_guard_discover_logs(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        raw_days = payload.get("days", 7)
        try:
            days = max(1, min(7, int(raw_days)))
        except (TypeError, ValueError):
            days = 7
        try:
            logs = self._guard_service().discover_logs(days=days)
            return 200, {"ok": True, "days": days, "logs": logs}
        except Exception:
            return _public_error(500, "guard_discover_logs_failed", "Failed to discover explicit log candidates.")

    def _handle_guard_quick_attach(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            res = self._guard_service().quick_attach(payload)
            return 200, res
        except KeyError as exc:
            code = str(exc.args[0]) if exc.args else "target_not_found"
            return _public_error(404, code.lower(), "Selected running task or worktree was not found; refresh the list and retry.")
        except PermissionError:
            return _public_error(403, "worktree_project_mismatch", "Selected worktree does not belong to the task project.")
        except ValueError:
            return _public_error(400, "quick_attach_target_required", "Select a running task or worktree to start live monitoring.")
        except Exception:
            return _public_error(500, "guard_quick_attach_failed", "Failed to attach live monitor to selected target.")

    def _handle_guard_create_pin(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            res = self._guard_service().create_pin(payload)
            return 200, res
        except MissingBaselineError:
            return _public_error(400, "missing_pinned_baseline", "Declared baseline or immutable file does not exist in the target worktree.")
        except FileExistsError:
            return _public_error(409, "pin_already_exists", "A task pin with this pin_id already exists for this project.")
        except KeyError:
            return _public_error(404, "worktree_not_found", "Selected worktree_id was not found; refresh worktrees and retry.")
        except ValueError:
            return _public_error(400, "invalid_pin_payload", "Task pin parameters failed validation.")
        except Exception:
            return _public_error(500, "guard_pin_create_failed", "Failed to save task pin.")

    def _handle_guard_check(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            snap = self._guard_service().run_check(payload)
            return 200, {"ok": True, "snapshot": snap}
        except KeyError:
            return _public_error(404, "guard_target_not_found", "Requested pin_id, worktree_id, or log_ref_id was not found.")
        except PermissionError:
            return _public_error(403, "worktree_project_mismatch", "Selected worktree does not match the task pin repository.")
        except ValueError:
            return _public_error(400, "invalid_guard_check", "Valid pin_id is required to run guard check.")
        except Exception:
            return _public_error(500, "guard_check_failed", "Live guard check failed.")

    def _handle_guard_watch(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        action = str(payload.get("action") or "").strip().lower()
        if action not in ("start", "stop"):
            return _public_error(400, "invalid_watch_action", "action must be 'start' or 'stop'.")
        try:
            if action == "stop":
                snap = self._guard_service().stop_watch(silent=False)
                return 200, {"ok": True, "observer_state": "STOPPED", "snapshot": snap}
            snap = self._guard_service().start_watch(payload)
            return 200, {"ok": True, "observer_state": "WATCHING", "snapshot": snap}
        except KeyError:
            return _public_error(404, "guard_target_not_found", "Requested pin_id, worktree_id, or log_ref_id was not found.")
        except PermissionError:
            return _public_error(403, "worktree_project_mismatch", "Selected worktree does not match the task pin repository.")
        except ValueError:
            return _public_error(400, "invalid_watch_request", "Valid pin_id and parameters are required to start watch.")
        except Exception:
            return _public_error(500, "guard_watch_failed", "Failed to toggle live guard watch.")

    def _handle_guard_evidence(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            return 200, self._guard_service().get_evidence(payload)
        except KeyError:
            return _public_error(404, "guard_evidence_not_found", "Requested guard finding or binding was not found.")
        except ValueError:
            return _public_error(400, "invalid_evidence_request", "binding_id and finding_instance_id are required.")
        except Exception:
            return _public_error(500, "guard_evidence_failed", "Failed to load guard evidence.")

    def _handle_import(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        requested_provider = str(payload.get("provider") or "auto").strip().lower()
        raw_filename = str(payload.get("filename") or "uploaded.jsonl")
        content = payload.get("content")
        raw_project_id = payload.get("project_id")
        if requested_provider not in ("auto", "claude_code", "codex", "antigravity", "dsh", "gemini_cli", "pi", "tracevista"):
            return _public_error(400, "unsupported_provider", "Provider must be auto, claude_code, codex, antigravity, dsh, gemini_cli, pi, or tracevista.")
        if not isinstance(content, str) or not content.strip():
            return _public_error(400, "empty_content", "Uploaded file content is empty.")
        if "\x00" in raw_filename:
            return _public_error(400, "invalid_filename", "Uploaded filename contains invalid characters.")

        # Full-content format auto-detection (fixes 8KB truncation bug on Codex session_meta!)
        detected_provider = detect_log_provider(content, raw_filename)
        if requested_provider == "auto":
            if detected_provider is None:
                return _public_error(400, "unrecognized_log_format", "Could not recognize log format as Codex, Claude Code, or TraceVista.")
            provider = detected_provider
        else:
            if detected_provider is not None and detected_provider != requested_provider:
                return _public_error(
                    400,
                    "provider_format_mismatch",
                    f"Uploaded file looks like {detected_provider}, not {requested_provider}; select auto-detect or matching format.",
                )
            provider = requested_provider

        raw_subs = payload.get("subagent_files")
        if raw_subs is None:
            raw_subs = []
        if not isinstance(raw_subs, list):
            return _public_error(400, "invalid_subagent_files", "subagent_files must be a list.")
        if provider == "tracevista" and len(raw_subs) > 0:
            return _public_error(400, "tracevista_subagent_files_unsupported", "TraceVista export is a single self-contained file and does not accept subagent_files.")
        if len(raw_subs) > MAX_SUBAGENT_FILES:
            return _public_error(400, "too_many_subagent_files", f"At most {MAX_SUBAGENT_FILES} subagent files may be uploaded per import.")

        parsed_subs: list[tuple[str, str]] = []
        seen_sub_names: set[str] = set()
        for sf in raw_subs:
            if not isinstance(sf, dict) or not isinstance(sf.get("content"), str):
                return _public_error(400, "invalid_subagent_entry", "Each subagent entry must contain a filename and string content.")
            raw_sname = str(sf.get("filename") or "")
            if "\x00" in raw_sname:
                return _public_error(400, "invalid_subagent_filename", "Subagent filename contains invalid characters.")
            sname = Path(raw_sname).name
            if not sname or sname in (".", ".."):
                return _public_error(400, "invalid_subagent_filename", "Each subagent entry must provide a valid filename.")
            norm_key = sname.lower()
            if norm_key in seen_sub_names:
                return _public_error(400, "duplicate_subagent_filename", "Subagent filenames must be unique within one import.")
            seen_sub_names.add(norm_key)
            parsed_subs.append((sname, sf["content"]))

        clean_project_id: str | None = None
        if isinstance(raw_project_id, str) and raw_project_id.strip():
            clean_project_id = raw_project_id.strip()

        safe_name = Path(raw_filename).name
        if not safe_name or safe_name in (".", "..", "subagents"):
            safe_name = "export.agent-state.json" if provider == "tracevista" else "session.jsonl"

        try:
            with tempfile.TemporaryDirectory(prefix="prc_upload_") as td:
                root_dir = Path(td)
                main_file = root_dir / safe_name
                main_file.write_text(content, encoding="utf-8")

                sub_paths: list[Path] = []
                if parsed_subs:
                    sub_dir = root_dir / "subagents"
                    sub_dir.mkdir(exist_ok=False)
                    for sname, scontent in parsed_subs:
                        sp = sub_dir / sname
                        sp.write_text(scontent, encoding="utf-8")
                        sub_paths.append(sp)

                with scoped_prc_home(self._prc_home()):
                    if provider == "claude_code":
                        res = import_claude_code(main_file, sub_paths)
                    elif provider == "codex":
                        res = import_codex(main_file, sub_paths)
                    elif provider == "antigravity":
                        res = import_antigravity(main_file, sub_paths)
                    elif provider == "dsh":
                        res = import_dsh(main_file, sub_paths)
                    elif provider == "gemini_cli":
                        res = import_gemini_cli(main_file, sub_paths)
                    elif provider == "pi":
                        res = import_pi_session(main_file, sub_paths)
                    else:
                        res = import_tracevista(main_file)

                ev_list = res.get("events") or []
                if ev_list and all(isinstance(ev, dict) and ev.get("type") == "unknown_event" for ev in ev_list):
                    return _public_error(
                        400,
                        "unrecognized_log_format",
                        "No recognizable Codex, Claude Code, or TraceVista events were found in this file.",
                    )

                if clean_project_id is not None:
                    # Keep Registry, Canonical Events, and Projections 100% consistent on manual project override (P0-03)
                    ov_ident = resolve_project_identity(explicit_override=clean_project_id, prc_home=self._prc_home())
                    ov_label = ov_ident["project_label"] or sanitize_project_id(clean_project_id, SanitizeStats())
                    res["project_id"] = ov_label
                    res["project_key"] = ov_ident["project_key"]
                    res["project_label"] = ov_label
                    res["project_source"] = ov_ident["project_source"]
                    for ev in ev_list:
                        if not isinstance(ev, dict):
                            continue
                        ev_ident = ev.get("identity")
                        if isinstance(ev_ident, dict):
                            ev_ident["project_id"] = ov_label
                        if ev.get("type") == "session_start" and isinstance(ev.get("payload"), dict):
                            ev["payload"]["project_key"] = ov_ident["project_key"]
                            ev["payload"]["project_label"] = ov_label
                            ev["payload"]["project_source"] = ov_ident["project_source"]
                            if isinstance(ev.get("evidence"), dict):
                                ev["evidence"]["sanitized_payload_sha256"] = sha256_canonical(ev["payload"])

                reg = self._registry()
                stored = reg.store_imported_events(**res)
                return 200, {
                    "ok": True,
                    "detected_provider": provider,
                    "source": sanitize_public_source(stored),
                    "deduplicated": bool(stored.get("deduplicated")),
                    "event_count": len(ev_list),
                }
        except ValueError:
            return _public_error(400, "import_validation_failed", "Uploaded log failed schema or format validation.")
        except RegistryCorruptError:
            return _public_error(503, "registry_corrupt", "PRC registry is corrupt.")
        except Exception:
            return _public_error(500, "import_failed", "Failed to import uploaded log.")

    def _handle_discover(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        raw_days = payload.get("days", 7)
        try:
            days = max(1, min(30, int(raw_days)))
        except (TypeError, ValueError):
            days = 7
        project_filter = payload.get("project")
        proj_str = str(project_filter).strip() if isinstance(project_filter, str) and project_filter.strip() else None
        try:
            disc_meta: dict[str, Any] = {}
            candidates, imap = discover_recent_sessions(
                days=days,
                codex_dir=self._codex_dir_override,
                claude_dir=self._claude_dir_override,
                antigravity_dir=self._antigravity_dir_override,
                dsh_dir=self._dsh_dir_override,
                gemini_dir=self._gemini_dir_override,
                pi_dir=self._pi_dir_override,
                prc_home=self._prc_home(),
                project_filter=proj_str,
                meta_out=disc_meta,
            )
            with self._discover_lock:
                self._discovered_candidates = imap
            proj_counts: dict[str, int] = {}
            prov_counts: dict[str, int] = {p: 0 for p in ALL_DISCOVERY_PROVIDERS}
            for c in candidates:
                pk = str(c.get("project_id") or "other")
                proj_counts[pk] = proj_counts.get(pk, 0) + 1
                pv = str(c.get("provider") or "unknown")
                prov_counts[pv] = prov_counts.get(pv, 0) + 1
            return 200, {
                "ok": True,
                "days": days,
                "count": len(candidates),
                "total_found": int(disc_meta.get("total_found", len(candidates))),
                "truncated": bool(disc_meta.get("truncated", False)),
                "provider_counts": prov_counts,
                "projects": [{"project_id": k, "count": v} for k, v in sorted(proj_counts.items(), key=lambda kv: (-kv[1], kv[0]))],
                "candidates": candidates,
            }
        except Exception:
            return _public_error(500, "discover_failed", "Failed to discover recent local sessions.")

    def _handle_discover_import(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        raw_ids = payload.get("candidate_ids")
        if not isinstance(raw_ids, list) or not raw_ids:
            return _public_error(400, "candidate_ids_required", "Select at least one discovered session to import.")
        if len(raw_ids) > 10:
            return _public_error(400, "too_many_candidates", "At most 10 discovered sessions may be imported per batch.")

        with self._discover_lock:
            entries: list[tuple[str, dict[str, Any]]] = []
            for raw_cid in raw_ids:
                cid = str(raw_cid or "").strip()
                if not cid or cid not in self._discovered_candidates:
                    return _public_error(404, "candidate_not_found", "One or more selected candidates expired; re-scan and retry.")
                entries.append((cid, self._discovered_candidates[cid]))

        imported: list[dict[str, Any]] = []
        failed: list[dict[str, str]] = []
        for cid, entry in entries:
            try:
                res = import_discovered_bundle(entry, prc_home=self._prc_home())
                imported.append(res)
            except PermissionError:
                failed.append({"candidate_id": cid, "error": "candidate_security_rejected"})
            except ValueError as exc:
                if "DRIFTED" in str(exc):
                    failed.append({"candidate_id": cid, "error": "candidate_source_drifted"})
                else:
                    failed.append({"candidate_id": cid, "error": "candidate_validation_failed"})
            except RegistryCorruptError:
                return _public_error(503, "registry_corrupt", "PRC registry is corrupt.")
            except Exception:
                failed.append({"candidate_id": cid, "error": "candidate_import_failed"})

        if not imported:
            reasons = sorted({str(f.get("error") or "unknown") for f in failed})
            if reasons == ["candidate_source_drifted"]:
                return _public_error(
                    409,
                    "source_drifted_since_discover",
                    "Selected session changed on disk since scan; re-scan and retry.",
                )
            return _public_error(
                400,
                "discover_import_failed",
                f"Selected sessions could not be imported ({', '.join(reasons) if reasons else 'unknown'}).",
            )
        return 200, {
            "ok": True,
            "imported_count": len(imported),
            "failed_count": len(failed),
            "imported": imported,
            "failed": failed,
        }

    def _handle_delete_source(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        source_id = str(payload.get("source_id") or "").strip()
        if not source_id:
            return _public_error(400, "source_id_required", "source_id is required.")
        try:
            reg = self._registry()
            if not reg.db_path.exists() or reg.db_path.is_symlink():
                return _public_error(404, "source_not_found", "Registered source not found.")
            with reg.registry_lock():
                conn = sqlite3.connect(str(reg.db_path), timeout=5.0, isolation_level=None)
                conn.row_factory = sqlite3.Row
                matched: dict[str, Any] | None = None
                ev_path_str: str | None = None
                still_ref = True
                try:
                    # Perform source lookup, deletion, and ref check strictly INSIDE registry_lock + BEGIN IMMEDIATE! (P0-07)
                    conn.execute("BEGIN IMMEDIATE")
                    rows = conn.execute("SELECT * FROM sources").fetchall()
                    for r in rows:
                        item = {k: r[k] for k in r.keys()}
                        pub = sanitize_public_source(item)
                        if item.get("source_id") == source_id or pub.get("source_id") == source_id:
                            matched = item
                            break
                    if matched is None:
                        conn.execute("ROLLBACK")
                        return _public_error(404, "source_not_found", "Registered source not found.")
                    actual_sid = str(matched["source_id"])
                    ev_path_str = matched.get("events_path") if isinstance(matched.get("events_path"), str) else None
                    conn.execute("DELETE FROM sources WHERE source_id = ?", (actual_sid,))
                    still_ref = False
                    if ev_path_str:
                        ref_row = conn.execute("SELECT 1 FROM sources WHERE events_path = ? LIMIT 1", (ev_path_str,)).fetchone()
                        still_ref = ref_row is not None
                    conn.execute("COMMIT")
                except Exception:
                    if getattr(conn, "in_transaction", False):
                        try:
                            conn.execute("ROLLBACK")
                        except Exception:
                            pass
                    raise
                finally:
                    conn.close()

                # Unlink ONLY AFTER COMMIT succeeds, while still holding reg.registry_lock() (zero race & zero rollback loss! P0-07)
                if not still_ref and ev_path_str:
                    try:
                        ev_p = Path(ev_path_str)
                        runs_root = reg.runs_dir.resolve()
                        if ev_p.exists() and not ev_p.is_symlink() and ev_p.is_file() and ev_p.resolve().is_relative_to(runs_root):
                            ev_p.unlink(missing_ok=True)
                    except OSError:
                        pass

            return 200, {"ok": True, "deleted_source_id": sanitize_public_source(matched)["source_id"]}
        except RegistryCorruptError:
            return _public_error(503, "registry_corrupt", "PRC registry is corrupt.")
        except Exception:
            return _public_error(500, "delete_source_failed", "Failed to delete registered source.")

    def _handle_audit_run(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if not self._audit_lock.acquire(blocking=False):
            return _public_error(409, "audit_run_in_progress", "A project audit checkup is already running.")
        self._audit_running = True
        self._audit_progress = {"stage": "scanning", "processed": 0, "total": 0, "cache_hits": 0, "elapsed_s": 0.0}
        try:
            raw_days = payload.get("days", 7)
            try:
                days = max(1, min(30, int(raw_days)))
            except (TypeError, ValueError):
                days = 7
            raw_max = payload.get("max_bundles", 500)
            try:
                max_bundles = max(1, min(1000, int(raw_max)))
            except (TypeError, ValueError):
                max_bundles = 500
            raw_projects = payload.get("projects")
            proj_filter = (
                [str(x).strip() for x in raw_projects if isinstance(x, str) and x.strip()]
                if isinstance(raw_projects, list)
                else None
            )
            pdirs: dict[str, Path | None] = {
                "codex": self._codex_dir_override,
                "claude_code": self._claude_dir_override,
                "antigravity": self._antigravity_dir_override,
                "dsh": self._dsh_dir_override,
                "gemini_cli": self._gemini_dir_override,
                "pi": self._pi_dir_override,
            }

            def _on_prog(p: dict[str, Any]) -> None:
                self._audit_progress = dict(p)

            snap = run_project_audit(
                days=days,
                trigger_mode="manual",
                provider_dirs=pdirs,
                budget=AuditBudget(max_bundles_per_run=max_bundles),
                prc_home=self._prc_home(),
                project_filter=proj_filter,
                dry_run=False,
                progress_cb=_on_prog,
            )
            idx = self._audit_store().load_index()
            return 200, {
                "ok": True,
                "snapshot": snap,
                "index": idx,
                "is_stale": False,
                "stale_days": 0,
            }
        except Exception:
            return _public_error(500, "audit_run_failed", "Project execution health checkup failed.")
        finally:
            self._audit_running = False
            self._audit_progress = None
            self._audit_lock.release()

    def _handle_audit_confirm(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        project_key = str(payload.get("project_key") or "").strip()
        session_key = str(payload.get("logical_root_session_key") or "").strip()
        bundle_sha = str(payload.get("bundle_sha256") or "").strip()
        event_id = str(payload.get("event_id") or "").strip()
        field = str(payload.get("field") or "").strip()
        quote_sha = str(payload.get("quote_sha256") or "").strip()
        verdict = str(payload.get("verdict") or "").strip()
        note = payload.get("note")
        audit_id = str(payload.get("audit_id") or "").strip()

        if not all((project_key, session_key, bundle_sha, event_id, field, quote_sha)) or verdict not in VALID_CONFIRMATION_VERDICTS:
            return _public_error(400, "invalid_audit_confirmation", "Valid signal identifiers and confirmation verdict are required.")

        try:
            astore = self._audit_store()
            idx = astore.load_index()
            target_aid = audit_id or str(idx.get("latest_audit_id") or "")
            target_snap = astore.load_snapshot(target_aid) if target_aid else None
            # Always require an existing saved snapshot to validate confirmation target against (P0-04)
            if not isinstance(target_snap, dict):
                return _public_error(404, "audit_snapshot_not_found", "Requested audit snapshot was not found.")
            # Validate target signal exists inside target snapshot BEFORE appending confirmation ledger! (P0-04)
            if isinstance(target_snap, dict):
                cards_to_check = list(target_snap.get("projects") or [])
                if isinstance(target_snap.get("unscoped"), dict):
                    cards_to_check.append(target_snap["unscoped"])
                sig_found = False
                for c in cards_to_check:
                    if not isinstance(c, dict) or str(c.get("project_key") or "") != project_key:
                        continue
                    for fs in c.get("flagged_sessions") or []:
                        if (
                            isinstance(fs, dict)
                            and str(fs.get("logical_root_session_key") or "") == session_key
                            and str(fs.get("bundle_sha256") or "") == bundle_sha
                        ):
                            for s in fs.get("signals") or []:
                                if (
                                    isinstance(s, dict)
                                    and str(s.get("event_id") or "") == event_id
                                    and str(s.get("field") or "") == field
                                    and str(s.get("quote_sha256") or "") == quote_sha
                                ):
                                    sig_found = True
                                    break
                if not sig_found:
                    return _public_error(404, "audit_signal_not_found", "Requested signal was not found in the specified audit snapshot.")

            rec = astore.record_confirmation(
                project_key=project_key,
                logical_root_session_key=session_key,
                bundle_sha256=bundle_sha,
                event_id=event_id,
                field=field,
                quote_sha256=quote_sha,
                verdict=verdict,
                note=str(note) if isinstance(note, str) else None,
            )
            updated_snap: dict[str, Any] | None = None
            if target_snap is not None:
                updated_snap = reapply_confirmations_to_snapshot(target_snap, astore.load_confirmations_map())
                # Never rewind `latest_audit_id` when re-confirming an older snapshot! (P1-02)
                astore.save_snapshot(updated_snap, update_latest=False)
            is_stale, stale_days = self._compute_snapshot_staleness(updated_snap)
            return 200, {
                "ok": True,
                "confirmation": rec,
                "snapshot": updated_snap,
                "is_stale": is_stale,
                "stale_days": stale_days,
            }
        except ValueError:
            return _public_error(400, "invalid_audit_confirmation", "Confirmation payload failed validation.")
        except Exception:
            return _public_error(500, "audit_confirm_failed", "Failed to save audit confirmation verdict.")

    def _handle_audit_drilldown(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        provider = str(payload.get("provider") or "").strip().lower()
        session_key = str(payload.get("logical_root_session_key") or "").strip()
        bundle_sha = str(payload.get("bundle_sha256") or "").strip()
        raw_allow_drifted = payload.get("allow_drifted_latest", False)
        if not isinstance(raw_allow_drifted, bool):
            return _public_error(400, "invalid_drilldown_request", "allow_drifted_latest must be a boolean.")
        allow_drifted = raw_allow_drifted

        if not provider or not session_key or not bundle_sha:
            return _public_error(400, "invalid_drilldown_request", "provider, logical_root_session_key, and bundle_sha256 are required.")

        try:
            entry = self._audit_store().resolve_private_drilldown_entry(
                provider=provider,
                logical_root_session_key=session_key,
                bundle_sha256=bundle_sha,
                allow_drifted=allow_drifted,
            )
            if entry is None:
                return _public_error(404, "audit_session_not_found", "Requested session was not found in the audit cache; re-run checkup.")
            st = entry.get("status")
            if st in ("SOURCE_MISSING_OR_MOVED", "CHILD_SOURCE_MISSING"):
                return 409, {
                    "error": "source_missing_or_moved",
                    "status": st,
                    "message": "Original log file was moved or deleted since the last checkup.",
                }
            if st == "SOURCE_DRIFTED_SINCE_AUDIT":
                return 409, {
                    "error": "source_drifted_since_audit",
                    "status": st,
                    "expected_sha256": entry.get("expected_sha256"),
                    "current_sha256": entry.get("current_sha256"),
                    "message": "Original log file changed since the last checkup (SHA-256 drift); confirm before opening latest version.",
                }
            # Fast-path: reuse ONLY when intact & SHA matches expected audited bundle (never open drifted B as A! P0-03 / P1-07)
            try:
                reg = self._registry()
                reg_sources = reg.list_sources(include_local_paths=True)
                live_root_sha = sha256_file(entry["root_path"])
                expected_sha = entry.get("bundle_sha256")
                fast_target_sha = live_root_sha if st == "DRIFTED_ALLOWED" else expected_sha
                if (
                    len(entry.get("child_paths") or []) == 0
                    and isinstance(fast_target_sha, str)
                    and fast_target_sha
                    and (st == "DRIFTED_ALLOWED" or live_root_sha == expected_sha)
                ):
                    for item in reg_sources:
                        if (
                            item.get("provider") == entry["provider"]
                            and item.get("source_sha256") == fast_target_sha
                        ):
                            self._read_verified_source_events(reg, item)
                            pub_existing = sanitize_public_source(item)
                            return 200, {
                                "ok": True,
                                "status": "READY",
                                "drifted_override": st == "DRIFTED_ALLOWED",
                                "source_id": pub_existing["source_id"],
                                "source": pub_existing,
                                "deduplicated": True,
                                "child_files_imported": 0,
                            }
            except Exception:
                pass

            res = import_discovered_bundle(
                {
                    "provider": entry["provider"],
                    "root_path": entry["root_path"],
                    "child_paths": entry["child_paths"],
                    "allowed_root": entry["allowed_root"],
                    "expected_bundle_sha256": None if st == "DRIFTED_ALLOWED" else entry.get("bundle_sha256"),
                },
                prc_home=self._prc_home(),
            )
            return 200, {
                "ok": True,
                "status": "READY",
                "drifted_override": st == "DRIFTED_ALLOWED",
                "source_id": res["source"]["source_id"],
                "source": res["source"],
                "deduplicated": bool(res.get("deduplicated")),
                "child_files_imported": int(res.get("child_files_imported") or 0),
            }
        except PermissionError:
            return _public_error(403, "drilldown_security_rejected", "Drilldown source failed containment or symlink check.")
        except ValueError:
            return _public_error(400, "drilldown_validation_failed", "Session log failed canonical validation.")
        except RegistryCorruptError:
            return _public_error(503, "registry_corrupt", "PRC registry is corrupt.")
        except Exception:
            return _public_error(500, "drilldown_failed", "Failed to open session for drilldown.")

    def _handle_evolve_bind_candidates(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Explicitly search local workspace roots for Git repos matching `project_key` (zero manual path typing!)."""
        target_pk = str(payload.get("project_key") or "").strip() or None
        search_roots: list[Path] = []
        default_repo = self._repo_root()
        if default_repo is not None:
            try:
                rp = default_repo.expanduser().resolve()
                search_roots.append(rp)
                if rp.parent != rp:
                    search_roots.append(rp.parent)
                if rp.parent.parent != rp.parent:
                    search_roots.append(rp.parent.parent)
            except OSError:
                pass
        try:
            cands = self._bindings_store().discover_matching_candidates(
                project_key=target_pk,
                search_roots=search_roots,
            )
            return 200, {"ok": True, "project_key": target_pk, "candidates": cands}
        except Exception:
            return _public_error(500, "discover_candidates_failed", "Failed to discover matching local Git repositories.")

    def _handle_evolve_bind(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Explicitly bind a verified local Git repository (by auto-discovered `candidate_id` or manual `repo_path`)."""
        candidate_id = str(payload.get("candidate_id") or "").strip()
        repo_path = str(payload.get("repo_path") or "").strip()
        expected_pk = str(payload.get("project_key") or "").strip() or None
        bstore = self._bindings_store()
        if candidate_id:
            cand_path = bstore.resolve_candidate_path(candidate_id)
            if cand_path is None:
                return _public_error(404, "candidate_not_found", "Selected repository candidate expired; refresh and retry.")
            repo_path = str(cand_path)
        if not repo_path:
            return _public_error(400, "repo_path_required", "Local Git repository path is required.")
        with self._evolve_lock:
            try:
                binding = bstore.bind_project(
                    repo_path=repo_path,
                    expected_project_key=expected_pk,
                )
            except FileNotFoundError:
                return _public_error(404, "repo_path_not_found", "The specified local directory does not exist.")
            except PermissionError:
                return _public_error(
                    403,
                    "project_key_mismatch",
                    "The selected Git repository does not match the target project identity; cross-repo binding rejected.",
                )
            except EvolveSecurityError:
                return _public_error(403, "evolve_security_rejected", "Repository path failed symlink or security verification.")
            except ValueError as exc:
                code = str(exc.args[0]) if exc.args else "invalid_repo_path"
                if "NOT_A_GIT_WORKTREE" in code:
                    return _public_error(400, "not_a_git_worktree", "Selected directory is not a valid Git repository.")
                return _public_error(400, "invalid_repo_path", "Selected directory cannot be bound as a project repository.")
            except Exception:
                return _public_error(500, "bind_project_failed", "Failed to bind local repository.")

            ev_state = self._public_evolve_state(project_key=binding["project_key"])
            return 200, {"ok": True, "binding": binding, "evolve": ev_state}

    def _handle_evolve_unbind(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Remove an explicit local repository binding for `project_key` (Phase 4a)."""
        pk = str(payload.get("project_key") or "").strip()
        if not pk:
            return _public_error(400, "project_key_required", "project_key is required.")
        with self._evolve_lock:
            try:
                removed = self._bindings_store().unbind_project(pk)
            except EvolveSecurityError:
                return _public_error(403, "evolve_security_rejected", "Bindings store failed security check.")
            except Exception:
                return _public_error(500, "unbind_project_failed", "Failed to remove repository binding.")
            ev_state = self._public_evolve_state(project_key=pk)
            return 200, {"ok": True, "removed": removed, "evolve": ev_state}

    def _handle_evolve_import_confirmed(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Import confirmed sessions from `0. 体检` into PRC local library (zero Git required!) or bound project repo."""
        project_key = str(payload.get("project_key") or "").strip()
        storage_mode = str(payload.get("storage_mode") or "repo_file").strip()
        if not project_key:
            return _public_error(400, "project_key_required", "project_key is required.")

        library_mode = storage_mode == "prc_library"
        target_repo: Path | None = None
        if not library_mode:
            target_repo, _bsrc, _ = self._resolve_evolve_repo(project_key)
            if target_repo is None:
                if self._repo_root() is None and not self._bindings_store().list_public_bindings():
                    return _public_error(400, "repo_root_not_configured", "Bind a local repository before importing confirmed audit sessions into Evolve.")
                return _public_error(
                    403,
                    "cross_repo_import_blocked",
                    "Selected project is not bound to a verified local repository; bind its Git repo first.",
                )

        try:
            astore = self._audit_store()
            aidx = astore.load_index()
            aid_latest = aidx.get("latest_audit_id")
            asnap = astore.load_snapshot(aid_latest) if isinstance(aid_latest, str) and aid_latest else None
            if not isinstance(asnap, dict):
                return _public_error(404, "audit_snapshot_not_found", "No saved project audit snapshot found.")
            card = next((c for c in (asnap.get("projects") or []) if isinstance(c, dict) and c.get("project_key") == project_key), None)
            if card is None:
                return _public_error(404, "project_not_found", "Requested project was not found in the latest audit snapshot.")

            repo_pk: str | None = None
            if not library_mode and target_repo is not None:
                repo_pk = resolve_project_identity(raw_cwd=str(target_repo), prc_home=self._prc_home(), read_only=True)["project_key"]
                psrc = str(card.get("project_source") or "")
                if (
                    not repo_pk
                    or repo_pk == "UNSCOPED"
                    or project_key != repo_pk
                    or psrc not in ("git_common_dir", "cwd_dir")
                ):
                    return _public_error(
                        403,
                        "cross_repo_import_blocked",
                        "Selected project does not match the bound repository; exact project_key binding required.",
                    )

            imported_count = 0
            drifted_skipped = 0
            imported_source_ids: list[str] = []
            imported_pks: list[str] = []
            for fs in card.get("flagged_sessions") or []:
                if not isinstance(fs, dict):
                    continue
                has_conf = any(
                    isinstance(s, dict)
                    and not s.get("dismissed_false_positive")
                    and (s.get("user_confirmation") == "CONFIRMED_HUMAN_CORRECTION" or s.get("tier") == "CONFIRMED_SIGNAL")
                    for s in (fs.get("signals") or [])
                )
                if not has_conf:
                    continue
                entry = astore.resolve_private_drilldown_entry(
                    provider=str(fs.get("provider") or ""),
                    logical_root_session_key=str(fs.get("logical_root_session_key") or ""),
                    bundle_sha256=str(fs.get("bundle_sha256") or ""),
                    allow_drifted=False,
                )
                if not entry or entry.get("status") != "MATCHED":
                    drifted_skipped += 1
                    continue
                try:
                    imp_res = import_discovered_bundle(
                        {
                            "provider": entry["provider"],
                            "root_path": entry["root_path"],
                            "child_paths": entry["child_paths"],
                            "allowed_root": entry["allowed_root"],
                            "expected_bundle_sha256": entry.get("bundle_sha256"),
                            "expected_project_key": repo_pk if not library_mode else None,
                        },
                        prc_home=self._prc_home(),
                    )
                    imported_count += 1
                    src_obj = imp_res.get("source") or {}
                    sid_imp = str(src_obj.get("source_id") or "")
                    pk_imp = str(src_obj.get("project_key") or "").strip()
                    if sid_imp:
                        imported_source_ids.append(sid_imp)
                    if pk_imp and pk_imp != "UNSCOPED":
                        imported_pks.append(pk_imp)
                except (ValueError, PermissionError):
                    drifted_skipped += 1
                    continue
            if imported_count == 0 and drifted_skipped > 0:
                return _public_error(
                    409,
                    "source_drifted_since_audit",
                    "Confirmed audit sessions changed or went missing since checkup; re-run audit and re-confirm before importing into Evolve.",
                )
        except RegistryCorruptError:
            return _public_error(503, "registry_corrupt", "PRC registry is corrupt.")
        except Exception:
            return _public_error(500, "import_confirmed_failed", "Failed to import confirmed audit sessions.")

        resolved_pk = imported_pks[0] if (imported_pks and len(set(imported_pks)) == 1) else project_key
        st_d, dream_body = self._handle_dream({
            "project_key": resolved_pk,
            "storage_mode": "prc_library" if library_mode else "repo_file",
            "include_source_ids": imported_source_ids,
        })
        if st_d != 200:
            return st_d, dream_body
        dream_body["imported_confirmed_sessions"] = imported_count
        if not dream_body.get("resolved_project_key"):
            dream_body["resolved_project_key"] = resolved_pk
        return 200, dream_body

    def _handle_dream(self, payload: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        req_pk = str((payload or {}).get("project_key") or "").strip() or None
        if req_pk == "__all__":
            req_pk = None
        storage_mode = str((payload or {}).get("storage_mode") or "").strip()
        extra_sids = {
            str(x).strip()
            for x in ((payload or {}).get("include_source_ids") or [])
            if isinstance(x, str) and x.strip()
        }
        target_repo: Path | None = None
        if storage_mode != "prc_library":
            target_repo, _, _ = self._resolve_evolve_repo(req_pk)

        with self._evolve_lock:
            store = self._store()
            try:
                valid_runs, audit_sessions = self._load_registered_runs_split()
                valid_source_ids = {str(r.get("source_id") or "") for r in valid_runs}
                # Scope runs strictly to `req_pk` when requested so Project A never advances watermark on Project B!
                if req_pk:
                    scoped_runs = [
                        r for r in valid_runs
                        if r.get("project_key") == req_pk or (extra_sids and str(r.get("source_id") or "") in extra_sids)
                    ]
                else:
                    scoped_runs = valid_runs
                runs_pks_by_sha: dict[str, set[str]] = {}
                for vr in valid_runs:
                    vsha = str(vr.get("source_sha256") or "").strip()
                    vpk = str(vr.get("project_key") or "").strip()
                    if vsha and vpk and vpk != "UNSCOPED":
                        runs_pks_by_sha.setdefault(vsha, set()).add(vpk)
                confirmed_keys: set[tuple[str, str, str, str, str]] = set()
                try:
                    for (pk, _sk, bsha, eid, fld, qsha), crec in self._audit_store().load_confirmations_map().items():
                        if crec.get("verdict") == "CONFIRMED_HUMAN_CORRECTION":
                            confirmed_keys.add((pk, bsha, eid, fld, qsha))
                            # Cryptographically bind exact confirmed file SHA + event_id + quote_sha across refreshed project_key!
                            for cur_pk in runs_pks_by_sha.get(bsha, ()):
                                confirmed_keys.add((cur_pk, bsha, eid, fld, qsha))
                except Exception:
                    confirmed_keys = set()

                use_reflector = bool((payload or {}).get("use_reflector"))
                reflector_fn = (
                    build_local_cli_reflector(runner=self._reflector_runner_override)
                    if use_reflector
                    else None
                )
                res = run_dreaming_cycle(
                    runs=scoped_runs,
                    post_apply_sessions=audit_sessions,
                    store=store,
                    repo_root=target_repo,
                    semantic_synthesizer=reflector_fn,
                    allow_remote_cli=use_reflector,
                    strict_semantic=False,
                    manual_trigger=True,
                    valid_source_ids=valid_source_ids,
                    confirmed_event_keys=confirmed_keys,
                )
            except RuntimeError as exc:
                if "DREAMING_CYCLE_ALREADY_IN_PROGRESS" in str(exc):
                    return _public_error(409, "dreaming_in_progress", "Another offline Dreaming cycle is already in progress.")
                return _public_error(500, "dreaming_failed", "Offline Dreaming cycle failed.")
            except RegistryCorruptError:
                return _public_error(503, "registry_corrupt", "PRC registry is corrupt.")
            except Exception:
                return _public_error(500, "dreaming_failed", "Offline Dreaming cycle failed.")

            view_pk = req_pk
            emitted_pks = {
                str(p.get("project_key") or "").strip()
                for p in (res.get("proposals") or [])
                if isinstance(p, dict) and str(p.get("project_key") or "").strip() and str(p.get("project_key") or "").strip() != "UNSCOPED"
            }
            scoped_pks = {
                str(r.get("project_key") or "").strip()
                for r in scoped_runs
                if isinstance(r, dict) and str(r.get("project_key") or "").strip() and str(r.get("project_key") or "").strip() != "UNSCOPED"
            }
            if req_pk and len(emitted_pks) == 1 and req_pk not in emitted_pks:
                view_pk = next(iter(emitted_pks))
            elif req_pk and not emitted_pks and len(scoped_pks) == 1 and req_pk not in scoped_pks:
                view_pk = next(iter(scoped_pks))

            evolve_state: dict[str, Any] | None = None
            refresh_error: str | None = None
            try:
                evolve_state = self._public_evolve_state(project_key=view_pk)
            except Exception:
                refresh_error = "evolve_state_refresh_failed"

            return 200, {
                "ok": True,
                "committed": True,
                "resolved_project_key": view_pk,
                "cycle": {
                    "cycle_status": res.get("cycle_status"),
                    "reflector_status": res.get("semantic_status") or "OFFLINE_DETERMINISTIC",
                    "processed_sources": res.get("processed_sources", 0),
                    "newly_gathered_signals": res.get("newly_gathered_signals", 0),
                    "buffered_signals_remaining": res.get("buffered_signals_remaining", 0),
                    "emitted_proposals_count": len(res.get("proposals") or []),
                    "rejected_candidates_count": len(res.get("rejected_candidates") or []),
                    "cycle_count": res.get("cycle_count", 0),
                },
                "evolve": evolve_state,
                "refresh_error": refresh_error,
            }

    def _handle_apply(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        prop_hash = str(payload.get("proposal_hash") or "").strip()
        expected_sha = str(payload.get("expected_pre_sha256") or "").strip()
        storage_mode = str(payload.get("storage_mode") or "repo_file").strip()
        scope_mode = str(payload.get("scope_mode") or "project").strip()
        req_pk = str(payload.get("project_key") or "").strip() or None
        if req_pk == "__all__":
            req_pk = None
        library_mode = storage_mode == "prc_library"
        if not prop_hash or (not library_mode and not expected_sha):
            return _public_error(400, "missing_apply_fields", "proposal_hash and expected_pre_sha256 are required.")

        with self._evolve_lock:
            try:
                store = self._store()
                if not store.proposals_path.exists() or store.proposals_path.is_symlink():
                    if not library_mode and self._repo_root() is None and not self._bindings_store().list_public_bindings():
                        return _public_error(400, "repo_root_not_configured", "Bind a local repository to enable controlled rule writes.")
                    return _public_error(404, "proposals_store_missing", "Proposals store is unavailable.")
                doc = json.loads(store.proposals_path.read_text(encoding="utf-8"))
                proposals_list = doc.get("proposals") if isinstance(doc, dict) and isinstance(doc.get("proposals"), list) else []
                prop = next(
                    (p for p in proposals_list if isinstance(p, dict) and p.get("proposal_hash") == prop_hash),
                    None,
                )
                if prop is None:
                    return _public_error(404, "proposal_not_found", "Requested proposal was not found.")

                prop_pk = str(prop.get("target_project_key") or prop.get("project_key") or "").strip() or None
                if prop_pk == "UNSCOPED":
                    prop_pk = None
                if req_pk and prop_pk and req_pk != prop_pk:
                    return _public_error(403, "evolve_security_rejected", "Proposal belongs to a different project; cross-repo write rejected.")

                ignored_hashes = {
                    rec.get("proposal_hash")
                    for rec in read_jsonl(store.ignore_path)
                    if isinstance(rec.get("proposal_hash"), str)
                }
                eff_rules = store.load_effective_rules()
                active_prop_hashes = {
                    r.get("proposal_hash")
                    for r in eff_rules.values()
                    if isinstance(r.get("proposal_hash"), str) and r.get("status") == "ACTIVE"
                }
                if prop.get("status") != "PENDING" or prop_hash in ignored_hashes or prop_hash in active_prop_hashes:
                    return _public_error(409, "proposal_no_longer_pending", "Proposal was already applied or ignored.")
                if not _is_eval_badge_verified(prop.get("eval_badge")):
                    return _public_error(400, "proposal_eval_unverified", "Proposal is missing verified L1 evaluation badges.")

                if library_mode:
                    entry = store.apply_proposal_to_library(
                        proposal=prop,
                        scope_mode="global" if scope_mode == "global" else "project",
                        project_label=str(prop.get("project_id") or "") or None,
                    )
                else:
                    eff_pk = prop_pk or req_pk
                    repo_root, _, _ = self._resolve_evolve_repo(eff_pk)
                    if repo_root is None:
                        return _public_error(400, "repo_root_not_configured", "Bind a local repository for this project to enable controlled rule writes.")
                    entry = store.apply_proposal(
                        proposal=prop,
                        repo_root=repo_root,
                        expected_pre_sha256=expected_sha,
                    )
            except OptimisticLockConflictError:
                return _public_error(409, "optimistic_lock_conflict", "Target file changed before apply; reload and review before retrying.")
            except EvolveSecurityError:
                return _public_error(403, "evolve_security_rejected", "Controlled write rejected by target allowlist or project binding guard.")
            except ValueError:
                return _public_error(400, "invalid_proposal", "Proposal failed validation before commit.")
            except Exception:
                return _public_error(500, "apply_failed", "Controlled rule write failed before commit.")

            # --- Post-commit isolation: target file & ledger.jsonl are ALREADY DURABLY COMMITTED ---
            refresh_error: str | None = None
            try:
                fresh_doc = json.loads(store.proposals_path.read_text(encoding="utf-8"))
                if isinstance(fresh_doc, dict) and isinstance(fresh_doc.get("proposals"), list):
                    for p in fresh_doc["proposals"]:
                        if isinstance(p, dict) and p.get("proposal_hash") == prop_hash:
                            p["status"] = "APPLIED"
                            p["rule_id"] = entry["rule_id"]
                    atomic_write_bytes(
                        store.proposals_path,
                        (json.dumps(fresh_doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
                        mode=0o600,
                    )
            except Exception:
                refresh_error = "proposals_status_sync_failed"

            evolve_state: dict[str, Any] | None = None
            try:
                evolve_state = self._public_evolve_state(project_key=req_pk)
            except Exception:
                refresh_error = refresh_error or "evolve_state_refresh_failed"

            return 200, {
                "ok": True,
                "committed": True,
                "storage_mode": entry.get("storage_mode") or "repo_file",
                "library_file": entry.get("library_file"),
                "rule_id": entry["rule_id"],
                "target_file": entry["target_file"],
                "status": entry["status"],
                "evolve": evolve_state,
                "refresh_error": refresh_error,
            }

    def _handle_evolve_sync_repo(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Optionally sync an active PRC local library rule into a verified project's `AGENTS.md`."""
        rule_id = str(payload.get("rule_id") or "").strip()
        expected_sha = str(payload.get("expected_pre_sha256") or "").strip()
        target_file = str(payload.get("target_file") or "").strip() or None
        req_pk = str(payload.get("project_key") or "").strip() or None
        if req_pk == "__all__":
            req_pk = None
        if not rule_id or not expected_sha:
            return _public_error(400, "missing_sync_fields", "rule_id and expected_pre_sha256 are required.")

        with self._evolve_lock:
            try:
                store = self._store()
                rules = store.load_effective_rules()
                entry = rules.get(rule_id)
                if entry is None:
                    return _public_error(404, "rule_not_found", "Requested rule_id was not found.")
                rule_pk = str(entry.get("project_key") or "").strip() or None
                if rule_pk == "UNSCOPED":
                    rule_pk = None
                repo_root, _, _ = self._resolve_evolve_repo(rule_pk or req_pk)
                if repo_root is None:
                    return _public_error(400, "repo_root_not_configured", "Bind a verified local Git repository before syncing to AGENTS.md.")
                sync_ev = store.sync_rule_to_repo(
                    rule_id=rule_id,
                    repo_root=repo_root,
                    expected_pre_sha256=expected_sha,
                    target_file=target_file,
                )
            except KeyError:
                return _public_error(404, "rule_not_found", "Requested rule_id was not found.")
            except OptimisticLockConflictError:
                return _public_error(409, "optimistic_lock_conflict", "Target file changed or rule is already synced; reload and retry.")
            except EvolveSecurityError:
                return _public_error(403, "evolve_security_rejected", "Repo sync rejected by allowlist or project binding guard.")
            except Exception:
                return _public_error(500, "sync_repo_failed", "Failed to sync library rule into repository file.")

            evolve_state: dict[str, Any] | None = None
            try:
                evolve_state = self._public_evolve_state(project_key=req_pk)
            except Exception:
                pass
            return 200, {
                "ok": True,
                "committed": True,
                "rule_id": rule_id,
                "target_file": sync_ev["target_file"],
                "evolve": evolve_state,
            }

    def _handle_evolve_gc_execute(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Execute user-approved rule pruning / GC actions safely (Safe Undo + atomic buffer trim)."""
        action = str(payload.get("action") or "").strip()
        req_pk = str(payload.get("project_key") or "").strip() or None
        if req_pk == "__all__":
            req_pk = None
        if action not in ("retire_rule", "prune_buffer"):
            return _public_error(400, "invalid_gc_action", "action must be 'retire_rule' or 'prune_buffer'.")

        if action == "retire_rule":
            rid = str(payload.get("rule_id") or "").strip()
            reason = str(payload.get("reason") or "superseded").strip()
            if reason not in ("superseded", "recurred_ineffective", "manual"):
                reason = "superseded"
            if not rid:
                return _public_error(400, "rule_id_required", "rule_id is required to retire a rule.")
            return self._handle_undo({"rule_id": rid, "project_key": req_pk, "reason": reason})

        with self._evolve_lock:
            try:
                ev_cur = self._public_evolve_state(project_key=req_pk)
                removed = prune_stale_or_covered_buffer(
                    store=self._store(),
                    rules_view=ev_cur.get("rules") or [],
                    project_key=req_pk,
                )
                ev_next = self._public_evolve_state(project_key=req_pk)
                return 200, {
                    "ok": True,
                    "committed": True,
                    "action": "prune_buffer",
                    "removed_buffer_count": removed,
                    "evolve": ev_next,
                }
            except EvolveSecurityError:
                return _public_error(403, "evolve_security_rejected", "GC buffer prune rejected by security check.")
            except Exception:
                return _public_error(500, "gc_prune_failed", "Failed to prune stale buffer entries.")

    def _handle_undo(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        rule_id = str(payload.get("rule_id") or "").strip()
        req_pk = str(payload.get("project_key") or "").strip() or None
        if req_pk == "__all__":
            req_pk = None
        undo_reason = str(payload.get("reason") or "manual").strip() or "manual"
        if not rule_id:
            return _public_error(400, "rule_id_required", "rule_id is required.")

        with self._evolve_lock:
            try:
                store = self._store()
                rules = store.load_effective_rules()
                entry = rules.get(rule_id)
                if entry is None:
                    if self._repo_root() is None and not self._bindings_store().list_public_bindings():
                        return _public_error(400, "repo_root_not_configured", "Bind a local repository to enable Safe Undo.")
                    return _public_error(404, "rule_not_found", "Requested rule_id was not found in the ledger.")
                rule_pk = str(entry.get("target_project_key") or entry.get("project_key") or "").strip() or None
                if rule_pk == "UNSCOPED":
                    rule_pk = None
                if req_pk and rule_pk and req_pk != rule_pk:
                    return _public_error(403, "evolve_security_rejected", "Rule belongs to a different project; cross-repo undo rejected.")

                if entry.get("storage_mode") == "prc_library":
                    sync_repo: Path | None = None
                    if entry.get("synced_to_repo"):
                        sync_repo, _, _ = self._resolve_evolve_repo(entry.get("repo_sync_project_key") or rule_pk or req_pk)
                    rev = store.undo_library_rule(
                        rule_id=rule_id,
                        reason=undo_reason,
                        repo_root=sync_repo,
                    )
                else:
                    repo_root, _, _ = self._resolve_evolve_repo(rule_pk or req_pk)
                    if repo_root is None:
                        return _public_error(400, "repo_root_not_configured", "Bind a local repository for this project to enable Safe Undo.")
                    rev = store.undo_rule(rule_id=rule_id, repo_root=repo_root, reason=undo_reason)
            except KeyError:
                return _public_error(404, "rule_not_found", "Requested rule_id was not found in the ledger.")
            except (OptimisticLockConflictError, UndoConflictError):
                return _public_error(409, "undo_conflict", "Managed rule block or target file conflicted with Safe Undo.")
            except EvolveSecurityError:
                return _public_error(403, "evolve_security_rejected", "Safe Undo rejected by target allowlist or project binding guard.")
            except Exception:
                return _public_error(500, "undo_failed", "Safe Undo failed before commit.")

            evolve_state: dict[str, Any] | None = None
            refresh_error: str | None = None
            try:
                evolve_state = self._public_evolve_state(project_key=req_pk)
            except Exception:
                refresh_error = "evolve_state_refresh_failed"

            return 200, {
                "ok": True,
                "committed": True,
                "rule_id": rev["rule_id"],
                "revert_mode": rev["revert_mode"],
                "revert_reason": rev.get("revert_reason"),
                "status": rev["status"],
                "evolve": evolve_state,
                "refresh_error": refresh_error,
            }

    def _handle_ignore(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        prop_hash = str(payload.get("proposal_hash") or "").strip()
        reason = str(payload.get("reason") or "").strip()
        note = payload.get("note")
        req_pk = str(payload.get("project_key") or "").strip() or None
        if req_pk == "__all__":
            req_pk = None
        if not prop_hash or reason not in IGNORE_REASONS_ALL:
            return _public_error(400, "invalid_ignore_request", "Valid proposal_hash and ignore reason are required.")

        with self._evolve_lock:
            try:
                store = self._store()
                if not store.proposals_path.exists() or store.proposals_path.is_symlink():
                    return _public_error(404, "proposals_store_missing", "Proposals store is unavailable.")
                doc = json.loads(store.proposals_path.read_text(encoding="utf-8"))
                proposals_list = doc.get("proposals") if isinstance(doc, dict) and isinstance(doc.get("proposals"), list) else []
                matched_prop = next(
                    (p for p in proposals_list if isinstance(p, dict) and p.get("proposal_hash") == prop_hash),
                    None,
                )
                if matched_prop is None:
                    return _public_error(404, "proposal_not_found", "Requested proposal was not found.")
                ev_refs = list(matched_prop.get("evidence_refs") or [])

                ignored_hashes = {
                    rec.get("proposal_hash")
                    for rec in read_jsonl(store.ignore_path)
                    if isinstance(rec.get("proposal_hash"), str)
                }
                eff_rules = store.load_effective_rules()
                active_prop_hashes = {
                    r.get("proposal_hash")
                    for r in eff_rules.values()
                    if isinstance(r.get("proposal_hash"), str) and r.get("status") == "ACTIVE"
                }
                if (
                    prop_hash in ignored_hashes
                    or prop_hash in active_prop_hashes
                    or matched_prop.get("status") != "PENDING"
                ):
                    return _public_error(409, "proposal_no_longer_pending", "Proposal was already applied or ignored.")

                rec = store.record_ignore(
                    proposal_hash=prop_hash,
                    reason=reason,
                    evidence_refs=ev_refs,
                    note=str(note) if isinstance(note, str) else None,
                )
            except ValueError:
                return _public_error(400, "invalid_ignore_request", "Ignore request failed validation.")
            except EvolveSecurityError:
                return _public_error(403, "evolve_security_rejected", "Ignore feedback write rejected by security guard.")
            except Exception:
                return _public_error(500, "ignore_failed", "Failed to record ignore decision.")

            refresh_error: str | None = None
            try:
                if store.proposals_path.exists() and not store.proposals_path.is_symlink():
                    fresh_doc = json.loads(store.proposals_path.read_text(encoding="utf-8"))
                    if isinstance(fresh_doc, dict) and isinstance(fresh_doc.get("proposals"), list):
                        changed = False
                        for p in fresh_doc["proposals"]:
                            if isinstance(p, dict) and p.get("proposal_hash") == prop_hash:
                                p["status"] = "IGNORED"
                                p["ignore_reason"] = reason
                                changed = True
                        if changed:
                            atomic_write_bytes(
                                store.proposals_path,
                                (json.dumps(fresh_doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
                                mode=0o600,
                            )
            except Exception:
                refresh_error = "proposals_status_sync_failed"

            evolve_state: dict[str, Any] | None = None
            try:
                evolve_state = self._public_evolve_state(project_key=req_pk)
            except Exception:
                refresh_error = refresh_error or "evolve_state_refresh_failed"

            return 200, {
                "ok": True,
                "committed": True,
                "ignore_record": rec,
                "evolve": evolve_state,
                "refresh_error": refresh_error,
            }
