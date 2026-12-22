"""Stable local 3-part Project Identity Resolver (`project_key`, `project_label`, `project_source`).

Implements PRC v2 R04 (worktree-unified by `git_common_dir`, zero host-path leakage):
- `project_key`:
    * Stable local opaque key `proj_<hmac_sha256[:16]>` keyed by a local random 32-byte salt
      (`~/.prc/identity.salt`, mode 0600) so two distinct repos sharing a basename NEVER collide,
      while multiple Git worktrees of the same repository unify onto the exact same `project_key`
      via read-only `.git` file/directory resolution (`git_common_dir`) without spawning git hooks.
    * Strictly `"UNSCOPED"` when no trustworthy workspace/project directory can be established.
- `project_label`:
    * Human-readable sanitized repo/directory basename (or `None` when `"UNSCOPED"`).
- `project_source`:
    * Explicit provenance enum: `"git_common_dir" | "cwd_dir" | "provider_metadata" | "explicit_override" | "unscoped" | "conflicting"`.
"""
from __future__ import annotations

import contextlib
import contextvars
import hashlib
import hmac
import os
import re
import secrets
import tempfile
from pathlib import Path
from typing import Any

from .canonical import SanitizeStats, sanitize_project_id

UNSCOPED_PROJECT_KEY = "UNSCOPED"
VALID_PROJECT_SOURCES = frozenset({
    "git_common_dir",
    "cwd_dir",
    "provider_metadata",
    "explicit_override",
    "unscoped",
    "conflicting",
})

# Generic container/temp directories that must NEVER be mistaken for a real project root
_GENERIC_DIR_NAMES = frozenset({
    "", "/", "tmp", "private", "var", "folders", "users", "home", "root",
    "desktop", "downloads", "documents", "library", "application", "application support",
    "orca", "chat-scratch", "agy-sessions", "sessions", "projects", "work", "workspace",
    ".worktrees", "worktrees", "default-workspace", "output", "outputs", "dist", "build",
    "clean", "environment", "scratch", "screenshots", "_astro",
})
_HEX_HASH_LEAF_RE = re.compile(r"^[0-9a-f]{6,12}$", re.I)
# Generic code subdirectories that must NEVER become standalone projects when the directory no longer exists
_NON_EXISTENT_SUBDIR_NAMES = frozenset({
    "apps", "src", "docs", "tests", "packages", "scripts", "lib", "components", "utils",
})

# Provider names that must NEVER be used as real project labels when workspace is unknown
_PROVIDER_PLACEHOLDER_LABELS = frozenset({
    "antigravity", "codex", "codex_session", "claude_code", "claude_session",
    "dsh", "dsh_session", "dsh_workspace", "gemini_cli", "pi", "pi_session", "tracevista", "unknown",
})

_ABS_PATH_EXTRACT_RE = re.compile(
    r"(?:(?:/Users|/home)/[A-Za-z0-9._-]+(?:/[^\s\"'<>|`;\)\]\},、，。；：！？（）【】「」]+)+)"
)


_PRC_HOME_CTX: contextvars.ContextVar[Path | None] = contextvars.ContextVar("PRC_HOME_CTX", default=None)


@contextlib.contextmanager
def scoped_prc_home(prc_home: Path | None):
    """Thread-safe context override for `default_prc_home_dir()` without mutating global `os.environ`."""
    if prc_home is None:
        yield
        return
    tok = _PRC_HOME_CTX.set(Path(prc_home).expanduser())
    try:
        yield
    finally:
        _PRC_HOME_CTX.reset(tok)


def default_prc_home_dir() -> Path:
    ctx_home = _PRC_HOME_CTX.get()
    if ctx_home is not None:
        return ctx_home
    env_home = os.environ.get("PRC_HOME")
    if env_home and env_home.strip():
        return Path(env_home).expanduser()
    return Path.home() / ".prc"


def _load_or_create_salt(prc_home: Path | None = None, *, read_only: bool = False) -> bytes:
    """Return a durable local 32-byte random salt under `<prc_home>/identity.salt` (0600, symlink-safe).

    When the salt file already exists, reads it directly without `mkdir`/`chmod` side effects.
    When `read_only=True` and no salt exists yet, falls back to an in-memory salt without touching disk.
    """
    home = (prc_home or default_prc_home_dir()).expanduser()
    try:
        if home.is_symlink():
            return hashlib.sha256(b"prc_fallback_ephemeral_salt_v1").digest()
        salt_path = home / "identity.salt"
        if salt_path.is_symlink():
            return hashlib.sha256(b"prc_fallback_ephemeral_salt_v1").digest()
        if salt_path.exists() and salt_path.is_file():
            raw = salt_path.read_bytes()
            if len(raw) >= 16:
                return raw[:64]
        if read_only:
            return hashlib.sha256(b"prc_fallback_ephemeral_salt_v1").digest()
        home.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(home, 0o700)
        except OSError:
            pass
        new_salt = secrets.token_bytes(32)
        fd, tmp = tempfile.mkstemp(prefix=".identity.salt.", suffix=".tmp", dir=str(home))
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(new_salt)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, 0o600)
            if not salt_path.exists():
                os.replace(tmp, salt_path)
                tmp = ""
            else:
                # Another process won the race; read their salt cleanly
                existing = salt_path.read_bytes()
                if len(existing) >= 16:
                    return existing[:64]
        finally:
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
        return new_salt
    except OSError:
        return hashlib.sha256(b"prc_fallback_ephemeral_salt_v1").digest()


def _hmac_project_key(canonical_basis: str, *, prc_home: Path | None = None, read_only: bool = False) -> str:
    salt = _load_or_create_salt(prc_home, read_only=read_only)
    digest = hmac.new(salt, canonical_basis.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"proj_{digest[:16]}"


def compute_worktree_fingerprint(repo_root: Path, *, prc_home: Path | None = None, read_only: bool = True) -> str:
    """Compute a local opaque HMAC key uniquely identifying a specific Git worktree checkout."""
    try:
        basis = str(Path(repo_root).expanduser().resolve())
    except OSError:
        basis = _normalize_path_str(str(repo_root))
    salt = _load_or_create_salt(prc_home, read_only=read_only)
    digest = hmac.new(salt, f"worktree::{basis}".encode("utf-8"), hashlib.sha256).hexdigest()
    return f"wt_{digest[:16]}"


def get_salt_fingerprint(prc_home: Path | None = None, *, read_only: bool = True) -> str:
    salt = _load_or_create_salt(prc_home, read_only=read_only)
    return hashlib.sha256(salt).hexdigest()[:8]


def _find_git_common_root_readonly(start_dir: Path) -> tuple[Path, str] | None:
    """Pure read-only walk up ancestors to resolve `(common_git_dir, repo_label)` across main repos & Git worktrees.

    NEVER spawns `git` subprocesses or executes repository hooks!
    - Main repo: `<repo>/.git/` is a directory -> common_dir=`<repo>/.git`, label=`<repo>.name`.
    - Worktree:  `<wt>/.git` is a file containing `gitdir: <path>/worktrees/<name>` -> follow optional
      `commondir` file (e.g. `../..`) to `<main_repo>/.git`, label=`<main_repo>.name`.
    """
    try:
        cur = start_dir.expanduser().resolve()
    except OSError:
        return None
    if cur.is_file():
        cur = cur.parent
    if not cur.exists() or not cur.is_dir():
        return None

    checked = 0
    while checked < 24:
        checked += 1
        dot_git = cur / ".git"
        if dot_git.is_dir() and not dot_git.is_symlink():
            common_dir = dot_git.resolve()
            label = cur.name
            return common_dir, label
        if dot_git.is_file() and not dot_git.is_symlink():
            try:
                head = dot_git.read_text(encoding="utf-8", errors="replace")[:4096]
            except OSError:
                return None
            first_line = next((ln.strip() for ln in head.splitlines() if ln.strip()), "")
            if first_line.lower().startswith("gitdir:"):
                raw_gd = first_line.split(":", 1)[1].strip()
                gd_path = Path(raw_gd)
                if not gd_path.is_absolute():
                    gd_path = (cur / gd_path).resolve()
                else:
                    try:
                        gd_path = gd_path.resolve()
                    except OSError:
                        return None
                common_file = gd_path / "commondir"
                common_dir = gd_path
                if common_file.is_file() and not common_file.is_symlink():
                    try:
                        rel_cd = common_file.read_text(encoding="utf-8", errors="replace").strip()
                        if rel_cd:
                            cd_cand = Path(rel_cd)
                            common_dir = (gd_path / cd_cand).resolve() if not cd_cand.is_absolute() else cd_cand.resolve()
                    except OSError:
                        pass
                elif gd_path.parent.name == "worktrees" and gd_path.parent.parent.name == ".git":
                    common_dir = gd_path.parent.parent.resolve()
                # Main repository directory name is parent of `.git`, or bare repo stem
                if common_dir.name == ".git" and common_dir.parent.name:
                    label = common_dir.parent.name
                else:
                    label = common_dir.name[:-4] if common_dir.name.endswith(".git") else common_dir.name
                return common_dir, label
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return None


def _normalize_path_str(raw_cwd: str) -> str:
    s = raw_cwd.strip().replace("\\", "/")
    while len(s) > 1 and s.endswith("/"):
        s = s[:-1]
    return s


def resolve_project_identity(
    *,
    raw_cwd: str | None = None,
    fallback_label: str | None = None,
    explicit_override: str | None = None,
    prc_home: Path | None = None,
    read_only: bool = False,
) -> dict[str, Any]:
    """Resolve stable `(project_key, project_label, project_source)` with zero host-path leakage."""
    stats = SanitizeStats()

    if isinstance(explicit_override, str) and explicit_override.strip():
        clean_ov = sanitize_project_id(explicit_override.strip(), stats)
        if clean_ov and clean_ov.lower() not in _PROVIDER_PLACEHOLDER_LABELS:
            return {
                "project_key": _hmac_project_key(f"override::{clean_ov}", prc_home=prc_home, read_only=read_only),
                "project_label": clean_ov,
                "project_source": "explicit_override",
                "is_unscoped": False,
            }

    if isinstance(raw_cwd, str) and raw_cwd.strip():
        norm_raw = _normalize_path_str(raw_cwd)
        p = Path(norm_raw).expanduser()
        # 1) Try read-only git_common_dir unification (merges main repo + worktrees; preserves FS case!)
        git_hit = _find_git_common_root_readonly(p) if p.exists() else None
        if git_hit is not None:
            common_dir, repo_name = git_hit
            clean_label = sanitize_project_id(repo_name, stats)
            if clean_label and clean_label.lower() not in _GENERIC_DIR_NAMES:
                return {
                    "project_key": _hmac_project_key(f"git_common_dir::{str(common_dir)}", prc_home=prc_home, read_only=read_only),
                    "project_label": clean_label,
                    "project_source": "git_common_dir",
                    "is_unscoped": False,
                }

        # 2) Non-existent or non-git directory: walk up existing ancestor first for Git repo, then fallback safely
        # Check if any existing ancestor is a Git repo (handles deleted subdirectories / deleted files inside live repos!)
        anc = p
        for _ in range(8):
            if anc.exists():
                git_anc = _find_git_common_root_readonly(anc)
                if git_anc is not None:
                    common_dir, repo_name = git_anc
                    clean_label = sanitize_project_id(repo_name, stats)
                    if clean_label and clean_label.lower() not in _GENERIC_DIR_NAMES:
                        return {
                            "project_key": _hmac_project_key(f"git_common_dir::{str(common_dir)}", prc_home=prc_home, read_only=read_only),
                            "project_label": clean_label,
                            "project_source": "git_common_dir",
                            "is_unscoped": False,
                        }
                break
            if anc.parent == anc:
                break
            anc = anc.parent

        parts = [seg for seg in norm_raw.split("/") if seg and seg not in (".", "..")]
        # Reject macOS Library / scratch / config system paths that are never user projects
        parts_low = [seg.lower() for seg in parts]
        if any(seg in ("library", ".codex", ".claude", ".gemini", ".dsh", ".prc", "chat-scratch", "agy-sessions") for seg in parts_low):
            # Special exception: deleted Codex worktree `.../.codex/worktrees/<hash>/<repo_name>`
            # Hash the full normalized worktree path (NOT bare repo name!) and mark as weak `provider_metadata`
            # so two distinct repos sharing a name NEVER collide or gain write authority.
            if ".codex" in parts_low and "worktrees" in parts_low:
                wt_idx = parts_low.index("worktrees")
                if wt_idx + 2 < len(parts):
                    wt_repo = parts[wt_idx + 2]
                    clean_wt = sanitize_project_id(wt_repo, stats)
                    if clean_wt and clean_wt.lower() not in _GENERIC_DIR_NAMES and not _HEX_HASH_LEAF_RE.fullmatch(clean_wt):
                        return {
                            "project_key": _hmac_project_key(f"codex_deleted_worktree::{norm_raw}", prc_home=prc_home, read_only=read_only),
                            "project_label": clean_wt,
                            "project_source": "provider_metadata",
                            "is_unscoped": False,
                        }
            return {
                "project_key": UNSCOPED_PROJECT_KEY,
                "project_label": None,
                "project_source": "unscoped",
                "is_unscoped": True,
            }

        # Deleted ephemeral worktree directories (e.g. `.../.worktrees/phase1-ts-core`) must NEVER mint fake projects!
        if not p.exists() and (".worktrees" in parts_low or "worktrees" in parts_low):
            return {
                "project_key": UNSCOPED_PROJECT_KEY,
                "project_label": None,
                "project_source": "unscoped",
                "is_unscoped": True,
            }

        leaf = parts[-1] if parts else ""
        if (
            leaf
            and leaf.lower() not in _GENERIC_DIR_NAMES
            and (p.exists() or leaf.lower() not in _NON_EXISTENT_SUBDIR_NAMES)
            and leaf.lower() not in _PROVIDER_PLACEHOLDER_LABELS
            and not _HEX_HASH_LEAF_RE.fullmatch(leaf)
            and not any(ch in leaf for ch in ("、", "，", "。", "：", "；"))
        ):
            clean_label = sanitize_project_id(leaf, stats)
            if clean_label:
                basis_path = str(p.resolve()) if p.exists() else norm_raw
                return {
                    "project_key": _hmac_project_key(f"cwd_dir::{basis_path}", prc_home=prc_home, read_only=read_only),
                    "project_label": clean_label,
                    "project_source": "cwd_dir",
                    "is_unscoped": False,
                }

    if isinstance(fallback_label, str) and fallback_label.strip():
        clean_fb = sanitize_project_id(fallback_label.strip(), stats)
        if clean_fb and clean_fb.lower() not in _GENERIC_DIR_NAMES and clean_fb.lower() not in _PROVIDER_PLACEHOLDER_LABELS:
            return {
                "project_key": _hmac_project_key(f"provider_metadata::{clean_fb}", prc_home=prc_home, read_only=read_only),
                "project_label": clean_fb,
                "project_source": "provider_metadata",
                "is_unscoped": False,
            }

    return {
        "project_key": UNSCOPED_PROJECT_KEY,
        "project_label": None,
        "project_source": "unscoped",
        "is_unscoped": True,
    }


def extract_candidate_workspace_paths(text_or_obj: Any, *, max_paths: int = 8) -> list[str]:
    """Extract plausible local workspace/repo file paths from Antigravity/Orca metadata or tool args.

    Used strictly in-memory BEFORE sanitization to resolve `project_key` via `git_common_dir`,
    and NEVER persisted or returned in public payloads.
    """
    found: list[str] = []
    seen: set[str] = set()

    def _consider(raw_p: str) -> None:
        if len(found) >= max_paths:
            return
        cand = raw_p.strip().rstrip(".,:;`'\")}]")
        if not cand or cand in seen:
            return
        # Skip internal app support / library / scratch / dot-config paths
        low = cand.lower()
        if any(skip in low for skip in (
            "/library/",
            "/.gemini/", "/.codex/", "/.claude/", "/.dsh/", "/.prc/",
            "/chat-scratch/", "/agy-sessions/", "/.system_generated/",
            "/private/tmp/", "/var/folders/",
        )):
            return
        seen.add(cand)
        found.append(cand)

    if isinstance(text_or_obj, str):
        for m in _ABS_PATH_EXTRACT_RE.finditer(text_or_obj[:16000]):
            _consider(m.group(0))
    elif isinstance(text_or_obj, dict):
        for k in ("cwd", "Cwd", "Path", "path", "TargetFile", "file_path", "filePath", "DirectoryPath", "SearchPath", "CommandLine"):
            v = text_or_obj.get(k)
            if isinstance(v, str) and v:
                for m in _ABS_PATH_EXTRACT_RE.finditer(v[:4000]):
                    _consider(m.group(0))
    return found


def resolve_project_from_candidates(
    candidate_paths: list[str],
    *,
    prc_home: Path | None = None,
) -> dict[str, Any]:
    """Pick the most authoritative project identity across multiple candidate paths (preferring `git_common_dir`)."""
    git_hits: dict[str, dict[str, Any]] = {}
    dir_hits: dict[str, dict[str, Any]] = {}

    for raw_p in candidate_paths:
        p = Path(raw_p).expanduser()
        # Strip filename if path points to a file (or looks like a file with suffix)
        target = p.parent if (p.is_file() or (not p.exists() and "." in p.name and not p.name.startswith("."))) else p
        res = resolve_project_identity(raw_cwd=str(target), prc_home=prc_home)
        if res["is_unscoped"]:
            continue
        if res["project_source"] == "git_common_dir":
            git_hits[res["project_key"]] = res
        else:
            dir_hits[res["project_key"]] = res

    if len(git_hits) == 1:
        return next(iter(git_hits.values()))
    if len(git_hits) > 1:
        # Pick deterministic majority or mark multi-repo cleanly via first stable key while preserving conflict flag
        ordered = sorted(git_hits.values(), key=lambda x: (x["project_label"] or "", x["project_key"]))
        primary = dict(ordered[0])
        primary["project_source"] = "conflicting"
        primary["conflicting_project_keys"] = [x["project_key"] for x in ordered]
        return primary
    if len(dir_hits) == 1:
        return next(iter(dir_hits.values()))
    if len(dir_hits) > 1:
        ordered = sorted(dir_hits.values(), key=lambda x: (x["project_label"] or "", x["project_key"]))
        primary = dict(ordered[0])
        primary["project_source"] = "conflicting"
        primary["conflicting_project_keys"] = [x["project_key"] for x in ordered]
        return primary
    return {
        "project_key": UNSCOPED_PROJECT_KEY,
        "project_label": None,
        "project_source": "unscoped",
        "is_unscoped": True,
    }


def disambiguate_project_labels(items: list[dict[str, Any]]) -> dict[str, str]:
    """Return `project_key -> unique display label` (appending short hash only when two keys share a basename)."""
    by_label: dict[str, set[str]] = {}
    for it in items:
        pk = str(it.get("project_key") or UNSCOPED_PROJECT_KEY)
        lbl = it.get("project_label")
        if pk == UNSCOPED_PROJECT_KEY or not isinstance(lbl, str) or not lbl.strip():
            continue
        by_label.setdefault(lbl.strip(), set()).add(pk)

    resolved: dict[str, str] = {}
    for lbl, pks in by_label.items():
        if len(pks) == 1:
            resolved[next(iter(pks))] = lbl
        else:
            for pk in sorted(pks):
                suffix = pk.removeprefix("proj_")[:4]
                resolved[pk] = f"{lbl} ({suffix})"
    resolved[UNSCOPED_PROJECT_KEY] = "未归属项目"
    return resolved
