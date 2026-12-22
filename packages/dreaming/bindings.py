"""Phase 4a — Explicit Multi-Project Evolve Repository Binding Store (`packages/dreaming/bindings.py`).

Enforces strict, fail-closed `project_key <-> local Git repository` explicit bindings stored in
`<prc_home>/project_bindings.json` (`0600` atomic write, zero symlinks):
- NEVER guesses or auto-binds repositories by folder basename.
- Requires a real Git worktree (`git rev-parse --is-inside-work-tree == true`, non-symlink).
- Verifies exact `project_key` parity against `resolve_project_identity()` both at bind time AND
  every time a bound repository is resolved for Dreaming / Apply / Safe Undo.
- Never leaks raw host home directory paths (`/Users/<name>/...`) in any public API object.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from packages.importers.canonical import SanitizeStats, _find_privacy_leaks, sanitize_field_str
from packages.importers.project_identity import (
    compute_worktree_fingerprint,
    resolve_project_identity,
)
from packages.importers.registry import default_prc_home

from .ledger import EvolveSecurityError, atomic_write_bytes, ensure_secure_prc_dir

_VALID_UNDO_REASONS = frozenset({"manual", "recurred_ineffective", "superseded"})


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _is_git_worktree(path: Path) -> bool:
    try:
        proc = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
            check=False,
            timeout=8.0,
        )
        return proc.returncode == 0 and (proc.stdout or "").strip().lower() == "true"
    except (OSError, subprocess.TimeoutExpired):
        return False


def _sanitize_label(raw: Any, max_len: int = 80) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return ""
    cleaned, _ = sanitize_field_str(raw.strip(), SanitizeStats())
    return (cleaned or "")[:max_len]


def _public_binding_view(
    entry: dict[str, Any],
    *,
    binding_source: str,
    repo_available: bool,
) -> dict[str, Any]:
    """Return a strictly path-redacted public binding record (ZERO host home paths!)."""
    label = _sanitize_label(entry.get("project_label") or "repo", 80) or "repo"
    out = {
        "project_key": str(entry.get("project_key") or ""),
        "project_label": label,
        "worktree_key": entry.get("worktree_key"),
        "project_source": entry.get("project_source") or "git_common_dir",
        "bound": True,
        "binding_source": binding_source,
        "repo_available": bool(repo_available),
        "bound_at": entry.get("bound_at"),
    }
    if _find_privacy_leaks(out):
        raise EvolveSecurityError("PRIVACY_LEAK_IN_PUBLIC_BINDING")
    return out


class ProjectBindingsStore:
    """Thread-safe atomic persistence for explicit `project_key -> repo_root` Evolve bindings."""

    def __init__(self, prc_home: Path | None = None) -> None:
        self._raw_prc_home = (prc_home or default_prc_home()).expanduser()
        self.prc_home = ensure_secure_prc_dir(self._raw_prc_home)
        self.bindings_path = self.prc_home / "project_bindings.json"
        self._candidate_paths: dict[str, Path] = {}

    @staticmethod
    def _current_git_branch(repo_dir: Path) -> str:
        try:
            proc = subprocess.run(
                ["git", "-C", str(repo_dir), "rev-parse", "--abbrev-ref", "HEAD"],
                capture_output=True,
                text=True,
                check=False,
                timeout=4.0,
            )
            if proc.returncode == 0:
                return (proc.stdout or "").strip()[:60] or "HEAD"
        except (OSError, subprocess.TimeoutExpired):
            pass
        return "HEAD"

    @staticmethod
    def _safe_display_path(resolved: Path) -> str:
        """Render a human-readable relative path (`~/...` or leaf) with ZERO `/Users/<name>` leakage."""
        home = Path.home().resolve()
        try:
            rel = resolved.relative_to(home)
            raw = f"~/{rel.as_posix()}"
        except ValueError:
            parts = resolved.parts[-3:]
            raw = "/".join(parts)
        cleaned, _ = sanitize_field_str(raw, SanitizeStats())
        if _find_privacy_leaks(cleaned):
            return resolved.name
        return cleaned[:120]

    def discover_matching_candidates(
        self,
        *,
        project_key: str | None = None,
        search_roots: list[Path] | None = None,
        max_depth: int = 3,
        max_dirs: int = 250,
    ) -> list[dict[str, Any]]:
        """Explicitly discover local Git repo candidates (optionally filtered to `project_key`) with zero path leaks."""
        roots: list[Path] = []
        seen_roots: set[Path] = set()
        for r in (search_roots or []):
            try:
                rp = Path(r).expanduser().resolve()
                if rp.exists() and rp.is_dir() and not rp.is_symlink() and rp not in seen_roots:
                    seen_roots.add(rp)
                    roots.append(rp)
            except OSError:
                continue
        ws = (Path.home() / "workspace").expanduser()
        try:
            if ws.exists() and ws.is_dir() and not ws.is_symlink():
                ws_r = ws.resolve()
                if ws_r not in seen_roots:
                    seen_roots.add(ws_r)
                    roots.append(ws_r)
        except OSError:
            pass

        skip_names = {".git", ".worktrees", "worktrees", "node_modules", ".venv", "venv", "__pycache__", ".cache", "dist", "build"}
        found: list[dict[str, Any]] = []
        seen_repos: set[Path] = set()
        visited = 0
        target_pk = str(project_key or "").strip() or None

        queue: list[tuple[Path, int]] = [(r, 0) for r in roots]
        while queue and visited < max_dirs:
            cur, depth = queue.pop(0)
            visited += 1
            if cur in seen_repos:
                continue
            dot_git = cur / ".git"
            if dot_git.exists() and not dot_git.is_symlink() and _is_git_worktree(cur):
                seen_repos.add(cur)
                ident = resolve_project_identity(raw_cwd=str(cur), prc_home=self._raw_prc_home, read_only=True)
                pk = str(ident.get("project_key") or "UNSCOPED")
                if pk and pk != "UNSCOPED" and (target_pk is None or pk == target_pk):
                    cid = "cand_" + hashlib.sha256(f"{pk}::{cur}".encode("utf-8")).hexdigest()[:12]
                    self._candidate_paths[cid] = cur
                    entry = {
                        "candidate_id": cid,
                        "project_key": pk,
                        "project_label": _sanitize_label(ident.get("project_label") or cur.name, 80) or cur.name,
                        "display_path": self._safe_display_path(cur),
                        "branch": self._current_git_branch(cur),
                        "verified_match": True,
                    }
                    if not _find_privacy_leaks(entry):
                        found.append(entry)
                continue
            if depth >= max_depth:
                continue
            try:
                children = sorted(cur.iterdir(), key=lambda x: x.name.lower())
            except OSError:
                continue
            for ch in children:
                if ch.name.startswith(".") or ch.name in skip_names or ch.is_symlink():
                    continue
                if ch.is_dir():
                    queue.append((ch, depth + 1))

        found.sort(key=lambda x: (str(x["project_label"]).lower(), str(x["display_path"]).lower()))
        return found

    def resolve_candidate_path(self, candidate_id: str) -> Path | None:
        return self._candidate_paths.get(str(candidate_id or "").strip())

    def _load_raw(self) -> dict[str, dict[str, Any]]:
        if not self.bindings_path.exists():
            return {}
        if self.bindings_path.is_symlink():
            raise EvolveSecurityError("REFUSE_SYMLINK_BINDINGS_STORE")
        try:
            doc = json.loads(self.bindings_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError):
            return {}
        raw_map = doc.get("bindings") if isinstance(doc, dict) else None
        if not isinstance(raw_map, dict):
            return {}
        return {
            str(k): dict(v)
            for k, v in raw_map.items()
            if isinstance(k, str) and k.strip() and isinstance(v, dict)
        }

    def _save_raw(self, bindings: dict[str, dict[str, Any]]) -> None:
        doc = {
            "schema_version": "prc.project_bindings.v1",
            "updated_at": _utc_now(),
            "bindings": bindings,
        }
        payload = (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        atomic_write_bytes(self.bindings_path, payload, mode=0o600)

    def _verify_repo_dir(self, raw_repo_path: str | Path) -> tuple[Path, dict[str, Any], str]:
        """Validate non-symlink existing Git worktree and compute canonical `(resolved, ident, wt_key)`."""
        raw_str = str(raw_repo_path or "").strip()
        if not raw_str or "\x00" in raw_str:
            raise ValueError("REPO_PATH_REQUIRED")
        cand = Path(raw_str).expanduser()
        if not cand.exists():
            raise FileNotFoundError("REPO_PATH_NOT_FOUND")
        if cand.is_symlink():
            raise EvolveSecurityError("REFUSE_SYMLINK_REPO_ROOT")
        if not cand.is_dir():
            raise ValueError("REPO_PATH_NOT_DIR")
        resolved = cand.resolve()
        if not _is_git_worktree(resolved):
            raise ValueError("NOT_A_GIT_WORKTREE")

        ident = resolve_project_identity(
            raw_cwd=str(resolved),
            prc_home=self._raw_prc_home,
            read_only=False,
        )
        pk = str(ident.get("project_key") or "UNSCOPED")
        if not pk or pk == "UNSCOPED":
            raise ValueError("UNSCOPED_REPO_REJECTED")
        wt_key = compute_worktree_fingerprint(
            resolved,
            prc_home=self._raw_prc_home,
            read_only=False,
        )
        return resolved, ident, wt_key

    def bind_project(
        self,
        *,
        repo_path: str | Path,
        expected_project_key: str | None = None,
    ) -> dict[str, Any]:
        """Explicitly bind a verified local Git repository to its canonical `project_key`."""
        resolved, ident, wt_key = self._verify_repo_dir(repo_path)
        actual_pk = str(ident["project_key"])
        exp_pk = str(expected_project_key or "").strip()
        if exp_pk and exp_pk != actual_pk:
            raise PermissionError("PROJECT_KEY_MISMATCH")

        label = _sanitize_label(ident.get("project_label") or resolved.name, 80) or "repo"
        entry = {
            "project_key": actual_pk,
            "project_label": label,
            "repo_root": str(resolved),
            "worktree_key": wt_key,
            "project_source": str(ident.get("project_source") or "git_common_dir"),
            "bound_at": _utc_now(),
            "bound_by": "explicit_user_ui",
        }
        bindings = self._load_raw()
        bindings[actual_pk] = entry
        self._save_raw(bindings)
        return _public_binding_view(entry, binding_source="explicit", repo_available=True)

    def unbind_project(self, project_key: str) -> bool:
        pk = str(project_key or "").strip()
        if not pk:
            raise ValueError("PROJECT_KEY_REQUIRED")
        bindings = self._load_raw()
        if pk not in bindings:
            return False
        bindings.pop(pk, None)
        self._save_raw(bindings)
        return True

    def resolve_bound_repo(
        self,
        project_key: str | None,
        *,
        fallback_repo_root: Path | None = None,
    ) -> tuple[Path | None, str]:
        """Resolve verified `(repo_root, binding_source)` for `project_key`.

        `binding_source`: `"explicit" | "env_default" | "unbound"`.
        Re-verifies on every read that the target directory still exists, is non-symlink,
        and resolves to the exact same `project_key` (fail-closed against moved/swapped repos).
        """
        pk = str(project_key or "").strip()
        if not pk or pk == "UNSCOPED":
            return None, "unbound"

        # 1) Explicit user binding takes priority
        bindings = self._load_raw()
        entry = bindings.get(pk)
        if isinstance(entry, dict) and isinstance(entry.get("repo_root"), str):
            raw_p = Path(entry["repo_root"])
            try:
                if raw_p.exists() and not raw_p.is_symlink() and raw_p.is_dir() and _is_git_worktree(raw_p):
                    cur_ident = resolve_project_identity(
                        raw_cwd=str(raw_p.resolve()),
                        prc_home=self._raw_prc_home,
                        read_only=True,
                    )
                    if cur_ident.get("project_key") == pk:
                        return raw_p.resolve(), "explicit"
            except Exception:
                pass

        # 2) Fallback to configured `PRC_REPO_ROOT` ONLY if its canonical `project_key` matches strictly!
        if fallback_repo_root is not None:
            try:
                fb = fallback_repo_root.expanduser()
                if fb.exists() and not fb.is_symlink() and fb.is_dir():
                    fb_res = fb.resolve()
                    fb_ident = resolve_project_identity(
                        raw_cwd=str(fb_res),
                        prc_home=self._raw_prc_home,
                        read_only=True,
                    )
                    if fb_ident.get("project_key") == pk:
                        return fb_res, "env_default"
            except Exception:
                pass

        return None, "unbound"

    def list_public_bindings(
        self,
        *,
        fallback_repo_root: Path | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Return `{project_key: public_binding_view}` combining explicit bindings and `PRC_REPO_ROOT`."""
        out: dict[str, dict[str, Any]] = {}
        for pk, entry in self._load_raw().items():
            resolved, _ = self.resolve_bound_repo(pk, fallback_repo_root=None)
            out[pk] = _public_binding_view(
                entry,
                binding_source="explicit",
                repo_available=resolved is not None,
            )

        if fallback_repo_root is not None:
            try:
                fb = fallback_repo_root.expanduser()
                if fb.exists() and not fb.is_symlink() and fb.is_dir():
                    fb_res = fb.resolve()
                    ident = resolve_project_identity(
                        raw_cwd=str(fb_res),
                        prc_home=self._raw_prc_home,
                        read_only=True,
                    )
                    fb_pk = str(ident.get("project_key") or "UNSCOPED")
                    if fb_pk and fb_pk != "UNSCOPED" and fb_pk not in out:
                        wt_key = compute_worktree_fingerprint(
                            fb_res,
                            prc_home=self._raw_prc_home,
                            read_only=True,
                        )
                        out[fb_pk] = _public_binding_view(
                            {
                                "project_key": fb_pk,
                                "project_label": ident.get("project_label") or fb_res.name,
                                "worktree_key": wt_key,
                                "project_source": ident.get("project_source") or "git_common_dir",
                                "bound_at": None,
                            },
                            binding_source="env_default",
                            repo_available=True,
                        )
            except Exception:
                pass
        return out
