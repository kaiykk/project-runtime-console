"""PRC v2 Direction 1 — Compact 3-Line Task Pin (Spec Kit / Traycer Fail-Closed Baseline Pattern).

Reuses Direction 2's `packages.importers.project_identity.resolve_project_identity` so the main repo
and all Git worktrees automatically unify under the same local HMAC `project_key`.

Hard Invariants:
- Fail-closed baseline pinning: if ANY declared `baseline_ref` does not exist inside `repo_root`,
  pin creation aborts with `MissingBaselineError` (never silently lets an agent guess a missing spec!).
- Epistemic honesty: freshly created pins are stamped `approval_status="DRAFT"` (never auto-marked
  human-approved until explicitly confirmed).
- Stored out-of-band under `~/.prc/guards/<project_key>/<pin_id>.json` (`0700`/`0600`, symlink-rejected).
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import stat
import subprocess
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any

from packages.dreaming.ledger import atomic_write_bytes, ensure_secure_prc_dir
from packages.importers.canonical import _find_privacy_leaks
from packages.importers.project_identity import (
    compute_worktree_fingerprint,
    get_salt_fingerprint,
    resolve_project_identity,
)
from packages.importers.registry import default_prc_home

PIN_SCHEMA_VERSION = "prc.guard_pin.v1"

_PIN_ID_RE = re.compile(r"^[A-Za-z0-9._-]{3,80}$")
_DRIVE_LETTER_RE = re.compile(r"^[A-Za-z]:")
_HOST_HOME_PATH_RE = re.compile(r"(?:/" + "Users" + r"/|/home/|[A-Za-z]:\\" + "Users" + r"\\)[^\s/\\\"'<>]+")


class MissingBaselineError(FileNotFoundError):
    """Raised fail-closed when a declared frozen/reference baseline artifact is absent from the repo."""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def normalize_rel_path(raw: str) -> str | None:
    """Validate and normalize a safe repository-relative POSIX path or glob."""
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s or "\x00" in s or "\n" in s or "\r" in s:
        return None
    if s.startswith(("/", "\\", "~")) or _DRIVE_LETTER_RE.match(s):
        return None
    s = s.replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    s = re.sub(r"/+", "/", s).rstrip("/")
    if not s:
        return None
    if any(seg in (".", "..") for seg in s.split("/")):
        return None
    return s


def match_glob(rel_path: str, pattern: str) -> bool:
    """Deterministic O(N*M) recursive glob matcher supporting `**` (0+ segments), `*`, and `?`."""
    np = normalize_rel_path(rel_path)
    ng = normalize_rel_path(pattern)
    if np is None or ng is None:
        return False
    return _match_segments(tuple(np.split("/")), tuple(ng.split("/")))


@lru_cache(maxsize=2048)
def _match_segments(p_segs: tuple[str, ...], g_segs: tuple[str, ...]) -> bool:
    pn, gn = len(p_segs), len(g_segs)
    memo: dict[tuple[int, int], bool] = {}

    def _dp(i: int, j: int) -> bool:
        key = (i, j)
        if key in memo:
            return memo[key]
        if j == gn:
            res = i == pn
        elif g_segs[j] == "**":
            res = _dp(i, j + 1) or (i < pn and _dp(i + 1, j))
        elif i == pn:
            res = False
        else:
            res = fnmatch.fnmatchcase(p_segs[i], g_segs[j]) and _dp(i + 1, j + 1)
        memo[key] = res
        return res

    return _dp(0, 0)


def _git_head_sha(repo_root: Path) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5.0,
        )
        out = (proc.stdout or "").strip()
        if proc.returncode == 0 and re.fullmatch(r"[0-9a-fA-F]{7,40}", out):
            return out
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def _git_root_commit_sha(repo_root: Path) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "rev-list", "--max-parents=0", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5.0,
        )
        lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if re.fullmatch(r"[0-9a-fA-F]{7,40}", ln.strip())]
        if proc.returncode == 0 and lines:
            return lines[0]
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def _hash_pinned_repo_file(repo_real: Path, rel_path: str) -> str:
    norm = normalize_rel_path(rel_path)
    if norm is None:
        raise ValueError(f"UNSAFE_BASELINE_PATH:{rel_path}")
    cur = repo_real
    for seg in norm.split("/"):
        cur = cur / seg
        if cur.is_symlink():
            raise PermissionError(f"REFUSE_SYMLINK_BASELINE:{norm}")
    if not cur.is_file():
        raise MissingBaselineError(f"MISSING_PINNED_BASELINE:{norm}")
    if not cur.resolve().is_relative_to(repo_real):
        raise PermissionError(f"BASELINE_ESCAPES_REPO:{norm}")
    return hashlib.sha256(cur.read_bytes()).hexdigest()


def _has_host_home_path(obj: Any) -> bool:
    if isinstance(obj, str):
        return bool(_HOST_HOME_PATH_RE.search(obj))
    if isinstance(obj, dict):
        return any(_has_host_home_path(v) for v in obj.values())
    if isinstance(obj, list):
        return any(_has_host_home_path(x) for x in obj)
    return False


def create_task_pin(
    *,
    repo_root: Path,
    pin_id: str,
    goal_outcome: str,
    baseline_refs: list[str] | None = None,
    immutable_refs: list[str] | None = None,
    allowed_globs: list[str] | None = None,
    forbidden_globs: list[str] | None = None,
    tests_preserved: bool = True,
    test_globs: list[str] | None = None,
    max_review_rounds: int = 2,
    max_same_file_cycles: int = 3,
    ping_pong_threshold: int = 6,
    slice_gate: dict[str, Any] | None = None,
    prc_home: Path | None = None,
) -> dict[str, Any]:
    """Build and fail-closed validate a compact Task Pin anchored to real in-repo baseline files."""
    if not isinstance(pin_id, str) or not _PIN_ID_RE.fullmatch(pin_id):
        raise ValueError(f"INVALID_PIN_ID:{pin_id!r}")
    if not isinstance(goal_outcome, str) or len(goal_outcome.strip()) < 3:
        raise ValueError("GOAL_OUTCOME_TOO_SHORT")

    root = Path(repo_root).expanduser()
    if not root.exists() or root.is_symlink() or not root.is_dir():
        raise ValueError("INVALID_REPO_ROOT")
    root_real = root.resolve()

    ident = resolve_project_identity(raw_cwd=str(root_real), prc_home=prc_home, read_only=True)
    salt_fp = get_salt_fingerprint(prc_home=prc_home, read_only=True)
    worktree_key = compute_worktree_fingerprint(root_real, prc_home=prc_home, read_only=True)

    # Pin EVERY declared reference & immutable file fail-closed!
    pinned: list[dict[str, Any]] = []
    seen_refs: dict[str, dict[str, Any]] = {}
    for raw_ref in baseline_refs or []:
        norm = normalize_rel_path(raw_ref)
        if norm is None:
            raise ValueError(f"UNSAFE_BASELINE_PATH:{raw_ref}")
        digest = _hash_pinned_repo_file(root_real, norm)
        entry = {"path": norm, "sha256": digest, "immutable": False}
        seen_refs[norm] = entry
        pinned.append(entry)

    for raw_imm in immutable_refs or []:
        norm = normalize_rel_path(raw_imm)
        if norm is None:
            raise ValueError(f"UNSAFE_BASELINE_PATH:{raw_imm}")
        digest = _hash_pinned_repo_file(root_real, norm)
        if norm in seen_refs:
            seen_refs[norm]["immutable"] = True
        else:
            entry = {"path": norm, "sha256": digest, "immutable": True}
            seen_refs[norm] = entry
            pinned.append(entry)

    norm_allowed: list[str] = []
    for g in allowed_globs or []:
        ng = normalize_rel_path(g)
        if ng is None:
            raise ValueError(f"UNSAFE_ALLOWED_GLOB:{g}")
        norm_allowed.append(ng)

    norm_forbidden: list[str] = []
    for g in forbidden_globs or []:
        ng = normalize_rel_path(g)
        if ng is None:
            raise ValueError(f"UNSAFE_FORBIDDEN_GLOB:{g}")
        norm_forbidden.append(ng)

    norm_test_globs: list[str] = []
    for g in (test_globs if test_globs is not None else ["tests/**"]):
        ng = normalize_rel_path(g)
        if ng is None:
            raise ValueError(f"UNSAFE_TEST_GLOB:{g}")
        norm_test_globs.append(ng)

    pin = {
        "schema_version": PIN_SCHEMA_VERSION,
        "pin_id": pin_id,
        "created_at": utc_now_iso(),
        "approval_status": "DRAFT",
        "project_key": ident["project_key"],
        "project_label": ident.get("project_label"),
        "project_source": ident.get("project_source"),
        "worktree_key": worktree_key,
        "identity_salt_fp": salt_fp,
        "repo_root_commit": _git_root_commit_sha(root_real),
        "base_commit": _git_head_sha(root_real),
        "goal_outcome": goal_outcome.strip()[:240],
        "baseline_refs": pinned,
        "scope_fence": {
            "allowed_globs": norm_allowed,
            "forbidden_globs": norm_forbidden,
            "tests_preserved": bool(tests_preserved),
            "test_globs": norm_test_globs,
        },
        "cycle_cap": {
            "max_review_rounds": max(1, min(10, int(max_review_rounds))),
            "max_same_file_cycles": max(2, min(10, int(max_same_file_cycles))),
            "ping_pong_threshold": max(4, min(20, int(ping_pong_threshold))),
        },
        "slice_gate": slice_gate or {"kind": "none"},
    }
    validate_task_pin(pin)
    return pin


def validate_task_pin(pin: Any) -> None:
    if not isinstance(pin, dict):
        raise ValueError("PIN_MUST_BE_OBJECT")
    if pin.get("schema_version") != PIN_SCHEMA_VERSION:
        raise ValueError("INVALID_PIN_SCHEMA_VERSION")
    if not isinstance(pin.get("pin_id"), str) or not _PIN_ID_RE.fullmatch(pin["pin_id"]):
        raise ValueError("INVALID_PIN_ID")
    if _find_privacy_leaks(pin) or _has_host_home_path(pin):
        raise ValueError("PRIVACY_LEAK_IN_PIN")


def save_task_pin(pin: dict[str, Any], *, prc_home: Path | None = None, exclusive: bool = False) -> Path:
    """Atomically store Task Pin out-of-band at `~/.prc/guards/<project_key>/<pin_id>.json` (0600)."""
    validate_task_pin(pin)
    base_home = prc_home if prc_home is not None else default_prc_home()
    pk = str(pin.get("project_key") or "UNSCOPED")
    if not re.fullmatch(r"^[A-Za-z0-9._-]{2,64}$", pk):
        pk = "UNSCOPED"
    guard_dir = ensure_secure_prc_dir(base_home, ("guards", pk))
    target = guard_dir / f"{pin['pin_id']}.json"
    if target.is_symlink():
        raise PermissionError("REFUSE_SYMLINK_PIN")
    payload = (json.dumps(pin, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if exclusive:
        fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(target, 0o600)
        except Exception:
            try:
                os.unlink(target)
            except OSError:
                pass
            raise
        return target
    atomic_write_bytes(target, payload, mode=0o600)
    return target


def load_task_pin(path: Path) -> dict[str, Any]:
    p = Path(path).expanduser()
    if p.is_symlink() or (p.exists() and stat.S_ISLNK(os.lstat(p).st_mode)):
        raise PermissionError("REFUSE_SYMLINK_PIN")
    doc = json.loads(p.read_text(encoding="utf-8"))
    validate_task_pin(doc)
    return doc


def render_pin_summary(pin: dict[str, Any]) -> str:
    sf = pin.get("scope_fence") or {}
    cc = pin.get("cycle_cap") or {}
    refs = pin.get("baseline_refs") or []
    lines = [
        f"PRC GUARD PIN [{pin['pin_id']}] ({pin.get('approval_status')}) · project={pin.get('project_label') or pin.get('project_key')} ({pin.get('project_key')})",
        f"目标: {pin.get('goal_outcome')}",
        f"锁定基线({len(refs)}): " + (", ".join(f"{r['path']}{'[不可改]' if r.get('immutable') else ''}" for r in refs) or "(无)"),
        f"范围护栏: allow={sf.get('allowed_globs') or ['*']} | forbid={sf.get('forbidden_globs') or []} | tests_preserved={sf.get('tests_preserved')}",
        f"轮次封顶: review<={cc.get('max_review_rounds')} | same_file_cycles<={cc.get('max_same_file_cycles')} | ping_pong<{cc.get('ping_pong_threshold')}",
    ]
    return "\n".join(lines)
