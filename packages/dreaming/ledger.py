"""Controlled Write Safety, Allowlist, Optimistic Lock, Snapshots, Safe Undo & Ledger (PR-3).

Implements `docs/PRC_V1_SPEC.md` §4.3:
- Target allowlist strictly limited to repo-local instruction files (`AGENTS.md`, `CLAUDE.md`, `docs/RULES.md`),
  rejecting absolute paths, `..`, shared skill paths (`.agents/`, `.claude/`), and symlinks at ANY component.
- Immutable `proposal_hash` binding `{target_file, diff_lines, evidence_refs}`.
- Optimistic lock via pre-apply `sha256` (returns `OptimisticLockConflictError` / 409 on concurrent change).
- Pre-apply snapshot under `prc_home/backups/` (0600), atomic temp+fsync+rename write, and automatic
  target rollback if appending to `prc_home/ledger.jsonl` fails.
- Safe Undo: restores exact pre-apply snapshot if unchanged, or surgically removes ONLY the exact
  managed rule block when unrelated user edits occurred elsewhere (never clobbering user edits!),
  and fails closed (`UndoConflictError`) if the managed block itself was concurrently edited.
- Critique Shadowing Separation: `ignore_proposal` stores reason tags distinctly; ONLY `normal_debug`
  and `one_off_noise` set `feeds_drift_negative_set=True`.
- Localhost `Origin`/`Host` + per-session CSRF token guard for POST-only mutation endpoints.
"""
from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import os
import re
import stat
import tempfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlparse

from packages.importers.canonical import SanitizeStats, canonical_json_str, sanitize_field_str
from packages.importers.project_identity import (
    compute_worktree_fingerprint,
    resolve_project_identity,
)
from packages.importers.registry import default_prc_home


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()

ALLOWED_EVOLVE_TARGETS = frozenset({"AGENTS.md", "CLAUDE.md", "docs/RULES.md"})

IGNORE_REASONS_ALL = frozenset({
    "duplicate_rule",
    "too_broad",
    "not_now",
    "normal_debug",
    "one_off_noise",
})
IGNORE_REASONS_DRIFT_NEGATIVE = frozenset({"normal_debug", "one_off_noise"})

_RULE_ID_SAFE_RE = re.compile(r"^[A-Za-z0-9._-]{4,80}$")
_LOCALHOST_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})


class EvolveSecurityError(PermissionError):
    """Raised when target allowlist, symlink, realpath, or CSRF/Origin checks fail."""


class OptimisticLockConflictError(RuntimeError):
    """Raised when target file changed concurrently before apply (HTTP 409 equivalent)."""


class UndoConflictError(RuntimeError):
    """Raised when managed rule block was manually altered so safe surgical undo cannot proceed."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _assert_no_symlink_components(root: Path, rel_parts: tuple[str, ...]) -> Path:
    """Reject symlinks at root and at EVERY existing component along `rel_parts`, before `.resolve()`."""
    if root.is_symlink():
        raise EvolveSecurityError("REFUSE_SYMLINK_ROOT")
    if root.exists():
        st_root = os.lstat(root)
        if stat.S_ISLNK(st_root.st_mode):
            raise EvolveSecurityError("REFUSE_SYMLINK_ROOT")
    root_real = root.resolve()
    cur = root
    for part in rel_parts:
        cur = cur / part
        if cur.is_symlink():
            raise EvolveSecurityError(f"REFUSE_SYMLINK_COMPONENT:{part}")
        if cur.exists():
            st = os.lstat(cur)
            if stat.S_ISLNK(st.st_mode):
                raise EvolveSecurityError(f"REFUSE_SYMLINK_COMPONENT:{part}")
    resolved = cur.resolve()
    if not resolved.is_relative_to(root_real):
        raise EvolveSecurityError("TARGET_ESCAPES_ROOT")
    return resolved


def ensure_secure_prc_dir(raw_prc_home: Path, sub_parts: tuple[str, ...] = ()) -> Path:
    """Ensure `raw_prc_home` (and optional subdirs) exist with 0700 perms and zero symlinks."""
    raw = raw_prc_home.expanduser()
    if raw.is_symlink():
        raise EvolveSecurityError("REFUSE_SYMLINK_PRC_HOME")
    raw.mkdir(parents=True, exist_ok=True, mode=0o700)
    st0 = os.lstat(raw)
    if stat.S_ISLNK(st0.st_mode):
        raise EvolveSecurityError("REFUSE_SYMLINK_PRC_HOME")
    if (st0.st_mode & 0o077) != 0:
        os.chmod(raw, st0.st_mode & 0o700)
    cur = raw
    for part in sub_parts:
        cur = cur / part
        if cur.is_symlink():
            raise EvolveSecurityError(f"REFUSE_SYMLINK_PRC_SUBDIR:{part}")
        cur.mkdir(parents=False, exist_ok=True, mode=0o700)
        st = os.lstat(cur)
        if stat.S_ISLNK(st.st_mode):
            raise EvolveSecurityError(f"REFUSE_SYMLINK_PRC_SUBDIR:{part}")
        if (st.st_mode & 0o077) != 0:
            os.chmod(cur, st.st_mode & 0o700)
    resolved = cur.resolve()
    if not resolved.is_relative_to(raw.resolve()):
        raise EvolveSecurityError("PRC_SUBDIR_ESCAPES_ROOT")
    return resolved


def resolve_allowed_target(repo_root: Path, target_file: str | None) -> tuple[str, Path]:
    """Validate repo-local target allowlist and return `(normalized_rel, resolved_abs_path)`."""
    if not isinstance(target_file, str) or not target_file.strip():
        raise EvolveSecurityError("TARGET_NOT_WHITELISTED:empty")
    raw = target_file.strip()
    if raw.startswith("/") or "\\" in raw or "\x00" in raw:
        raise EvolveSecurityError(f"TARGET_NOT_WHITELISTED:{raw}")
    posix = PurePosixPath(raw)
    if ".." in posix.parts or raw.startswith((".agents/", ".claude/", "~/")):
        raise EvolveSecurityError(f"TARGET_NOT_WHITELISTED:{raw}")
    norm = posix.as_posix()
    if norm not in ALLOWED_EVOLVE_TARGETS:
        raise EvolveSecurityError(f"TARGET_NOT_WHITELISTED:{norm}")

    raw_repo = repo_root.expanduser()
    if not raw_repo.exists() or raw_repo.is_symlink() or not raw_repo.is_dir():
        raise EvolveSecurityError("INVALID_OR_SYMLINK_REPO_ROOT")
    resolved = _assert_no_symlink_components(raw_repo, posix.parts)
    if resolved.exists() and not resolved.is_file():
        raise EvolveSecurityError(f"TARGET_NOT_REGULAR_FILE:{norm}")
    return norm, resolved


def normalize_diff_lines(diff_lines: list[str]) -> list[str]:
    """Strip leading `+ ` unified-diff markers and blank wrappers, preserving exact rule text."""
    out: list[str] = []
    for ln in diff_lines or []:
        if not isinstance(ln, str):
            continue
        s = ln.rstrip("\r\n")
        if s.startswith("+ "):
            s = s[2:]
        elif s.startswith("+") and not s.startswith("++"):
            s = s[1:]
        s = s.strip()
        if s:
            out.append(s)
    return out


def compute_proposal_hash(
    target_file: str,
    diff_lines: list[str],
    evidence_refs: list[dict[str, Any]],
    *,
    target_project_key: str | None = None,
    target_worktree_key: str | None = None,
) -> str:
    """Immutable SHA-256 hash covering `{target_file, exact_diff, evidence_refs}` plus optional repo/worktree binding."""
    norm_refs = sorted(
        (
            {
                "source_id": str(r.get("source_id") or ""),
                "session_id": str(r.get("session_id") or ""),
                "run_id": str(r.get("run_id") or ""),
                "event_id": str(r.get("event_id") or ""),
                "line": r.get("line"),
                "field": str(r.get("field") or ""),
                "quote": str(r.get("quote") or ""),
            }
            for r in (evidence_refs or [])
            if isinstance(r, dict)
        ),
        key=lambda x: (x["source_id"], x["session_id"], x["run_id"], x["event_id"], str(x["line"]), x["field"], x["quote"]),
    )
    material: dict[str, Any] = {
        "target_file": str(target_file or "").strip(),
        "diff_lines": [str(x) for x in (diff_lines or [])],
        "evidence_refs": norm_refs,
    }
    if isinstance(target_project_key, str) and target_project_key.strip():
        material["target_project_key"] = target_project_key.strip()
    if isinstance(target_worktree_key, str) and target_worktree_key.strip():
        material["target_worktree_key"] = target_worktree_key.strip()
    return hashlib.sha256(canonical_json_str(material).encode("utf-8")).hexdigest()


def compute_target_sha256(target_path: Path) -> str:
    """Return hex SHA-256 of existing target file, or literal `'MISSING'` if not yet created."""
    if target_path.is_symlink():
        raise EvolveSecurityError("REFUSE_SYMLINK_TARGET")
    if not target_path.exists():
        return "MISSING"
    return _sha256_bytes(target_path.read_bytes())


def render_managed_rule_block(rule_id: str, rule_lines: list[str]) -> str:
    """Render deterministic comment-delimited rule block for safe surgical Undo."""
    if not _RULE_ID_SAFE_RE.fullmatch(rule_id):
        raise ValueError(f"Invalid rule_id: {rule_id!r}")
    body = "\n".join(rule_lines)
    return f"<!-- prc:rule:{rule_id} -->\n{body}\n<!-- /prc:rule:{rule_id} -->\n"


def atomic_write_bytes(
    path: Path,
    data: bytes,
    *,
    mode: int = 0o600,
    expected_sha256: str | None = None,
) -> None:
    """Write bytes atomically via mkstemp + flush + fsync + optional CAS check + os.replace (PR3-R1-P0-01)."""
    if path.is_symlink():
        raise EvolveSecurityError(f"REFUSE_SYMLINK_WRITE:{path.name}")
    parent = path.parent
    if parent.is_symlink():
        raise EvolveSecurityError(f"REFUSE_SYMLINK_PARENT:{parent.name}")
    parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, mode)
        # Re-verify symlink & optimistic-lock SHA immediately before os.replace!
        if path.is_symlink():
            raise EvolveSecurityError(f"REFUSE_SYMLINK_WRITE:{path.name}")
        if expected_sha256 is not None:
            actual_now = compute_target_sha256(path)
            if actual_now != expected_sha256:
                raise OptimisticLockConflictError(
                    f"TARGET_MODIFIED_CONCURRENTLY:{path.name}:expected={expected_sha256},actual={actual_now}"
                )
        os.replace(tmp_name, path)
        tmp_name = ""
    finally:
        if tmp_name:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def append_jsonl_durable(path: Path, record: dict[str, Any], *, mode: int = 0o600) -> None:
    """Append a single JSONL record atomically via advisory flock + copy-on-write temp file + short-write loop + fsync + os.replace.

    Serializes concurrent thread/process appenders cleanly so two simultaneous writes never lose either record,
    while preserving byte-identical durability on short-write or fsync failure.
    """
    if path.is_symlink():
        raise EvolveSecurityError(f"REFUSE_SYMLINK_JSONL:{path.name}")
    parent = path.parent
    if parent.is_symlink():
        raise EvolveSecurityError(f"REFUSE_SYMLINK_PARENT:{parent.name}")
    parent.mkdir(parents=True, exist_ok=True)

    lock_path = parent / f".{path.name}.lock"
    if lock_path.is_symlink():
        raise EvolveSecurityError(f"REFUSE_SYMLINK_LOCK:{lock_path.name}")
    lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        old_bytes = path.read_bytes() if path.exists() else b""
        old_sha = _sha256_bytes(old_bytes) if path.exists() else "MISSING"
        line_bytes = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
        new_bytes = old_bytes + line_bytes

        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(parent))
        try:
            try:
                view = memoryview(new_bytes)
                written = 0
                while written < len(view):
                    n = os.write(fd, view[written:])
                    if n <= 0:
                        raise OSError(f"SHORT_WRITE_ZERO:{written}/{len(view)}")
                    written += n
                os.fsync(fd)
            finally:
                os.close(fd)
            os.chmod(tmp_name, mode)
            if path.is_symlink():
                raise EvolveSecurityError(f"REFUSE_SYMLINK_JSONL:{path.name}")
            if compute_target_sha256(path) != old_sha:
                raise OptimisticLockConflictError(f"LEDGER_MODIFIED_CONCURRENTLY:{path.name}")
            os.replace(tmp_name, path)
            tmp_name = ""
        finally:
            if tmp_name:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    """Read a JSONL file safely, refusing symlinks."""
    if path.is_symlink():
        raise EvolveSecurityError(f"REFUSE_SYMLINK_READ:{path.name}")
    if not path.exists():
        return []
    out: list[dict[str, Any]] = []
    for raw_ln in path.read_text(encoding="utf-8").splitlines():
        s = raw_ln.strip()
        if not s:
            continue
        obj = json.loads(s)
        if isinstance(obj, dict):
            out.append(obj)
    return out


def verify_mutation_request(
    *,
    method: str,
    host_header: str | None,
    origin_header: str | None,
    csrf_header: str | None,
    expected_csrf_token: str,
    require_origin: bool = True,
) -> tuple[bool, str | None]:
    """Spec §4.3 POST-only localhost Origin/Host + CSRF protection helper."""
    if str(method or "").upper() != "POST":
        return False, "METHOD_NOT_POST"
    host = (host_header or "").strip().lower()
    if not host:
        return False, "MISSING_HOST_HEADER"
    host_only = host
    if host.startswith("["):
        end_b = host.find("]")
        host_only = host[: end_b + 1] if end_b != -1 else host
    elif ":" in host:
        host_only = host.rsplit(":", 1)[0]
    if host_only not in _LOCALHOST_HOSTS:
        return False, f"NON_LOCALHOST_HOST:{host_only}"

    if origin_header is not None and origin_header.strip():
        parsed = urlparse(origin_header.strip())
        if parsed.scheme not in ("http", "https"):
            return False, "INVALID_ORIGIN_SCHEME"
        orig_host = (parsed.hostname or "").lower()
        if orig_host not in ("127.0.0.1", "localhost", "::1"):
            return False, f"NON_LOCALHOST_ORIGIN:{orig_host}"
    elif require_origin:
        return False, "MISSING_ORIGIN_HEADER"

    if not expected_csrf_token or not isinstance(csrf_header, str):
        return False, "MISSING_CSRF_TOKEN"
    if not hmac.compare_digest(csrf_header.strip(), expected_csrf_token):
        return False, "CSRF_TOKEN_MISMATCH"
    return True, None


class EvolveLedgerStore:
    """Manages `~/.prc/ledger.jsonl`, `~/.prc/backups/`, and `~/.prc/evolve/` safely."""

    def __init__(self, prc_home: Path | None = None) -> None:
        self._raw_prc_home = (prc_home or default_prc_home()).expanduser()
        self.prc_home = ensure_secure_prc_dir(self._raw_prc_home)
        self.evolve_dir = ensure_secure_prc_dir(self._raw_prc_home, ("evolve",))
        self.backups_dir = ensure_secure_prc_dir(self._raw_prc_home, ("backups",))
        self.rules_dir = ensure_secure_prc_dir(self._raw_prc_home, ("rules",))
        self.project_rules_dir = ensure_secure_prc_dir(self._raw_prc_home, ("rules", "projects"))
        self.rules_index_path = self.rules_dir / "INDEX.md"
        self.ledger_path = self.prc_home / "ledger.jsonl"
        self.buffer_path = self.evolve_dir / "candidates_buffer.jsonl"
        self.proposals_path = self.evolve_dir / "proposals.json"
        self.watermark_path = self.evolve_dir / "watermark.json"
        self.ignore_path = self.evolve_dir / "ignore_feedback.jsonl"

    def load_ledger_events(self) -> list[dict[str, Any]]:
        return read_jsonl(self.ledger_path)

    def load_effective_rules(self) -> dict[str, dict[str, Any]]:
        """Fold append-only `ledger.jsonl` into current effective state per `rule_id`."""
        rules: dict[str, dict[str, Any]] = {}
        for ev in self.load_ledger_events():
            rid = ev.get("rule_id")
            if not isinstance(rid, str) or not rid:
                continue
            action = ev.get("action")
            if action == "APPLIED":
                rules[rid] = dict(ev)
            elif action == "SYNCED_TO_REPO" and rid in rules:
                rules[rid]["synced_to_repo"] = True
                rules[rid]["repo_sync_target"] = ev.get("target_file")
                rules[rid]["repo_sync_at"] = ev.get("synced_at")
                rules[rid]["repo_sync_pre_existed"] = ev.get("pre_existed")
                rules[rid]["repo_sync_pre_sha256"] = ev.get("pre_sha256")
                rules[rid]["repo_sync_post_sha256"] = ev.get("post_sha256")
                rules[rid]["repo_sync_backup_file"] = ev.get("backup_file")
                rules[rid]["repo_sync_separator"] = ev.get("applied_separator")
                rules[rid]["repo_sync_project_key"] = ev.get("target_project_key")
                rules[rid]["repo_sync_worktree_key"] = ev.get("target_worktree_key")
            elif action == "REVERTED" and rid in rules:
                rules[rid]["status"] = "REVERTED"
                rules[rid]["reverted_at"] = ev.get("reverted_at")
                rules[rid]["revert_mode"] = ev.get("revert_mode")
                if ev.get("revert_reason"):
                    rules[rid]["revert_reason"] = ev.get("revert_reason")
        return rules

    def _resolve_library_file(self, *, scope_mode: str, project_key: str | None) -> tuple[str, Path]:
        """Return `(rel_display_path, abs_path)` strictly inside `~/.prc/rules/` with zero symlinks."""
        if scope_mode == "global" or not project_key or project_key == "UNSCOPED":
            target = _assert_no_symlink_components(self.rules_dir, ("GLOBAL.md",))
            return "GLOBAL.md", target
        safe_pk = re.sub(r"[^A-Za-z0-9._-]", "_", str(project_key).strip())[:64]
        if not safe_pk:
            target = _assert_no_symlink_components(self.rules_dir, ("GLOBAL.md",))
            return "GLOBAL.md", target
        target = _assert_no_symlink_components(self.rules_dir, ("projects", f"{safe_pk}.md"))
        return f"projects/{safe_pk}.md", target

    def _rebuild_rules_index(self) -> None:
        """Regenerate `~/.prc/rules/INDEX.md` atomically from active local library rules (OpenViking L0/L1 style)."""
        eff = self.load_effective_rules()
        active_lib = [
            r for r in eff.values()
            if r.get("status") == "ACTIVE" and r.get("storage_mode") == "prc_library"
        ]
        global_rules = [r for r in active_lib if r.get("scope_mode") == "global" or not r.get("project_key") or r.get("project_key") == "UNSCOPED"]
        by_project: dict[str, list[dict[str, Any]]] = {}
        for r in active_lib:
            if r in global_rules:
                continue
            lbl = str(r.get("project_label") or r.get("project_id") or r.get("project_key") or "project")
            by_project.setdefault(lbl, []).append(r)

        lines = [
            "# PRC 本地规则与记忆库（INDEX）",
            "",
            "> 由 PRC Dreaming 经人工审批沉淀，零 Git 依赖；任何 AI 工具读取本文件即可复用已生效规则。",
            "",
        ]
        if not active_lib:
            lines.append("_当前暂无已生效的本地库规则。_")
            lines.append("")
        else:
            if global_rules:
                lines.append("## 全局通用规则")
                lines.append("")
                for r in sorted(global_rules, key=lambda x: str(x.get("applied_at") or "")):
                    for rl in (r.get("rule_lines") or []):
                        lines.append(f"- {rl}")
                lines.append("")
            for lbl in sorted(by_project.keys(), key=str.lower):
                lines.append(f"## 项目：{lbl}")
                lines.append("")
                for r in sorted(by_project[lbl], key=lambda x: str(x.get("applied_at") or "")):
                    for rl in (r.get("rule_lines") or []):
                        lines.append(f"- {rl}")
                lines.append("")
        text = "\n".join(lines).rstrip() + "\n"
        atomic_write_bytes(self.rules_index_path, text.encode("utf-8"), mode=0o600)

    def apply_proposal_to_library(
        self,
        *,
        proposal: dict[str, Any],
        rule_id: str | None = None,
        scope_mode: str = "project",
        project_label: str | None = None,
    ) -> dict[str, Any]:
        """Approve a proposal directly into PRC's local rule library (`~/.prc/rules/`) — ZERO Git repo required!"""
        target_file = str(proposal.get("target_file") or "AGENTS.md").strip()
        diff_lines = proposal.get("diff_lines")
        evidence_refs = proposal.get("evidence_refs") or []
        declared_hash = proposal.get("proposal_hash")

        if not isinstance(diff_lines, list) or not (1 <= len(diff_lines) <= 3):
            raise ValueError("DIFF_SIZE_VIOLATION:expected 1..3 lines")
        if target_file not in ALLOWED_EVOLVE_TARGETS:
            raise EvolveSecurityError(f"TARGET_NOT_WHITELISTED:{target_file}")

        bound_pk = proposal.get("target_project_key")
        bound_wt = proposal.get("target_worktree_key")
        prop_pk = str(proposal.get("project_key") or bound_pk or "").strip() or None
        if prop_pk == "UNSCOPED":
            prop_pk = None

        expected_hash = compute_proposal_hash(
            target_file,
            diff_lines,
            evidence_refs,
            target_project_key=bound_pk if isinstance(bound_pk, str) and bound_pk.strip() else None,
            target_worktree_key=bound_wt if isinstance(bound_wt, str) and bound_wt.strip() else None,
        )
        if not isinstance(declared_hash, str) or not hmac.compare_digest(declared_hash, expected_hash):
            raise EvolveSecurityError("PROPOSAL_HASH_MISMATCH")

        raw_min = proposal.get("min_applicable_sessions", 3)
        if isinstance(raw_min, bool):
            raise ValueError(f"INVALID_MIN_APPLICABLE_SESSIONS:{raw_min!r}")
        try:
            min_applicable_sessions = int(3 if raw_min is None else raw_min)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"INVALID_MIN_APPLICABLE_SESSIONS:{raw_min!r}") from exc
        if min_applicable_sessions < 1:
            raise ValueError(f"INVALID_MIN_APPLICABLE_SESSIONS:{min_applicable_sessions}")

        clean_rule_lines = normalize_diff_lines(diff_lines)
        if not clean_rule_lines:
            raise ValueError("EMPTY_NORMALIZED_RULE_LINES")
        if any("<!-- prc:rule:" in ln or "<!-- /prc:rule:" in ln for ln in clean_rule_lines):
            raise EvolveSecurityError("FORBIDDEN_RULE_DELIMITER_IN_DIFF")
        from packages.importers.canonical import _find_privacy_leaks
        if _find_privacy_leaks(clean_rule_lines):
            raise EvolveSecurityError("PRIVACY_LEAK_IN_PROPOSAL")

        rid = rule_id or f"prc_rule_{expected_hash[:12]}"
        if not _RULE_ID_SAFE_RE.fullmatch(rid):
            raise ValueError(f"INVALID_RULE_ID:{rid}")

        existing_rules = self.load_effective_rules()
        if rid in existing_rules and existing_rules[rid].get("status") == "ACTIVE":
            raise OptimisticLockConflictError(f"RULE_ALREADY_ACTIVE:{rid}")

        eff_scope = "global" if (scope_mode == "global" or not prop_pk) else "project"
        rel_lib_file, lib_path = self._resolve_library_file(scope_mode=eff_scope, project_key=prop_pk)

        pre_existed = lib_path.exists()
        pre_bytes = lib_path.read_bytes() if pre_existed else b""
        actual_pre_sha = _sha256_bytes(pre_bytes) if pre_existed else "MISSING"
        pre_text = pre_bytes.decode("utf-8") if pre_existed else ""

        clean_lbl = ""
        if isinstance(project_label, str) and project_label.strip():
            clean_lbl, _ = sanitize_field_str(project_label.strip(), SanitizeStats())
        elif isinstance(proposal.get("project_id"), str) and str(proposal.get("project_id")).strip():
            clean_lbl, _ = sanitize_field_str(str(proposal.get("project_id")).strip(), SanitizeStats())
        clean_lbl = clean_lbl[:80]

        if not pre_text:
            header = "# PRC 全局通用规则\n\n" if eff_scope == "global" else f"# PRC 项目规则 · {clean_lbl or prop_pk}\n\n"
            pre_text_base = header
            sep = ""
        else:
            pre_text_base = pre_text
            if not pre_text_base.endswith("\n"):
                sep = "\n\n"
            elif not pre_text_base.endswith("\n\n"):
                sep = "\n"
            else:
                sep = ""

        managed_block = render_managed_rule_block(rid, clean_rule_lines)
        new_text = f"{pre_text_base}{sep}{managed_block}"
        new_bytes = new_text.encode("utf-8")
        post_sha = _sha256_bytes(new_bytes)

        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        bak_name = f"{rid}_{stamp}_{actual_pre_sha[:12]}.bak"
        entry = {
            "schema_version": "prc.ledger_event.v1",
            "action": "APPLIED",
            "storage_mode": "prc_library",
            "scope_mode": eff_scope,
            "library_file": rel_lib_file,
            "synced_to_repo": False,
            "rule_id": rid,
            "proposal_hash": expected_hash,
            "target_file": target_file,
            "applied_at": _utc_now(),
            "status": "ACTIVE",
            "pre_existed": pre_existed,
            "pre_sha256": actual_pre_sha,
            "post_sha256": post_sha,
            "backup_file": bak_name,
            "rule_lines": clean_rule_lines,
            "managed_block": managed_block,
            "applied_separator": sep,
            "detector": proposal.get("detector") or "unregistered:manual",
            "project_id": proposal.get("project_id") or clean_lbl or None,
            "project_label": clean_lbl or None,
            "project_key": prop_pk,
            "target_project_key": prop_pk,
            "min_applicable_sessions": min_applicable_sessions,
            "evidence_refs": evidence_refs,
        }
        json.dumps(entry, ensure_ascii=False)

        backup_path = self.backups_dir / bak_name
        atomic_write_bytes(backup_path, pre_bytes, mode=0o600)
        atomic_write_bytes(lib_path, new_bytes, mode=0o600, expected_sha256=actual_pre_sha)
        try:
            append_jsonl_durable(self.ledger_path, entry, mode=0o600)
        except Exception:
            try:
                if pre_existed:
                    atomic_write_bytes(lib_path, pre_bytes, mode=0o600, expected_sha256=post_sha)
                elif lib_path.exists() and not lib_path.is_symlink() and compute_target_sha256(lib_path) == post_sha:
                    lib_path.unlink()
            except Exception:
                pass
            raise
        self._rebuild_rules_index()
        return entry

    def sync_rule_to_repo(
        self,
        *,
        rule_id: str,
        repo_root: Path,
        expected_pre_sha256: str,
        target_file: str | None = None,
    ) -> dict[str, Any]:
        """Optionally mirror an active PRC local library rule into a verified project's `AGENTS.md`."""
        rules = self.load_effective_rules()
        entry = rules.get(rule_id)
        if not entry:
            raise KeyError(f"RULE_NOT_FOUND:{rule_id}")
        if entry.get("status") != "ACTIVE":
            raise OptimisticLockConflictError(f"RULE_NOT_ACTIVE:{rule_id}")
        if entry.get("storage_mode") != "prc_library":
            raise OptimisticLockConflictError(f"RULE_ALREADY_REPO_NATIVE:{rule_id}")
        if entry.get("synced_to_repo"):
            raise OptimisticLockConflictError(f"RULE_ALREADY_SYNCED:{rule_id}")

        norm_rel, target_path = resolve_allowed_target(repo_root, target_file or entry.get("target_file") or "AGENTS.md")
        actual_repo_ident = resolve_project_identity(raw_cwd=str(repo_root), prc_home=self._raw_prc_home, read_only=True)
        actual_repo_pk = str(actual_repo_ident.get("project_key") or "UNSCOPED")
        actual_wt_key = compute_worktree_fingerprint(repo_root, prc_home=self._raw_prc_home, read_only=True)
        rule_pk = str(entry.get("project_key") or "").strip()
        if rule_pk and rule_pk != "UNSCOPED" and rule_pk != actual_repo_pk:
            raise EvolveSecurityError("SYNC_TARGET_REPO_MISMATCH")

        if target_path.is_symlink():
            raise EvolveSecurityError("REFUSE_SYMLINK_TARGET")
        pre_existed = target_path.exists()
        pre_bytes = target_path.read_bytes() if pre_existed else b""
        actual_pre_sha = _sha256_bytes(pre_bytes) if pre_existed else "MISSING"
        if actual_pre_sha != expected_pre_sha256:
            raise OptimisticLockConflictError(
                f"TARGET_MODIFIED_CONCURRENTLY:{norm_rel}:expected={expected_pre_sha256},actual={actual_pre_sha}"
            )
        pre_mode = (os.lstat(target_path).st_mode & 0o777) if pre_existed else 0o644

        managed_block = str(entry.get("managed_block") or render_managed_rule_block(rule_id, list(entry.get("rule_lines") or [])))
        pre_text = pre_bytes.decode("utf-8")
        if pre_text and not pre_text.endswith("\n"):
            sep = "\n\n"
        elif pre_text and not pre_text.endswith("\n\n"):
            sep = "\n"
        else:
            sep = ""
        new_bytes = f"{pre_text}{sep}{managed_block}".encode("utf-8")
        post_sha = _sha256_bytes(new_bytes)

        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        bak_name = f"{rule_id}_sync_{stamp}_{actual_pre_sha[:12]}.bak"
        sync_ev = {
            "schema_version": "prc.ledger_event.v1",
            "action": "SYNCED_TO_REPO",
            "rule_id": rule_id,
            "target_file": norm_rel,
            "synced_at": _utc_now(),
            "pre_existed": pre_existed,
            "pre_sha256": actual_pre_sha,
            "post_sha256": post_sha,
            "backup_file": bak_name,
            "applied_separator": sep,
            "target_project_key": actual_repo_pk,
            "target_worktree_key": actual_wt_key,
        }
        atomic_write_bytes(self.backups_dir / bak_name, pre_bytes, mode=0o600)
        resolve_allowed_target(repo_root, norm_rel)
        atomic_write_bytes(target_path, new_bytes, mode=pre_mode, expected_sha256=actual_pre_sha)
        try:
            append_jsonl_durable(self.ledger_path, sync_ev, mode=0o600)
        except Exception:
            try:
                if pre_existed:
                    atomic_write_bytes(target_path, pre_bytes, mode=pre_mode, expected_sha256=post_sha)
                elif target_path.exists() and not target_path.is_symlink() and compute_target_sha256(target_path) == post_sha:
                    target_path.unlink()
            except Exception:
                pass
            raise
        return sync_ev

    def undo_library_rule(
        self,
        *,
        rule_id: str,
        reason: str = "manual",
        repo_root: Path | None = None,
    ) -> dict[str, Any]:
        """Safe Undo for a PRC local library rule (and optional synced repo block if present)."""
        rules = self.load_effective_rules()
        entry = rules.get(rule_id)
        if not entry:
            raise KeyError(f"RULE_NOT_FOUND:{rule_id}")
        if entry.get("status") != "ACTIVE":
            raise OptimisticLockConflictError(f"RULE_NOT_ACTIVE:{rule_id}:{entry.get('status')}")
        if entry.get("storage_mode") != "prc_library":
            raise ValueError(f"NOT_A_LIBRARY_RULE:{rule_id}")

        rel_lib = str(entry.get("library_file") or "")
        rel_parts = tuple(PurePosixPath(rel_lib).parts)
        if not rel_parts or ".." in rel_parts:
            raise EvolveSecurityError("INVALID_LIBRARY_FILE")
        lib_path = _assert_no_symlink_components(self.rules_dir, rel_parts)
        if not lib_path.exists():
            raise UndoConflictError(f"LIBRARY_TARGET_MISSING:{rel_lib}")

        # If previously synced to a Git repo, safely remove the synced repo block FIRST (if repo_root matches).
        repo_reverted = False
        if entry.get("synced_to_repo") and repo_root is not None:
            sync_rel, sync_path = resolve_allowed_target(repo_root, entry.get("repo_sync_target") or entry.get("target_file"))
            actual_repo_pk = str(resolve_project_identity(raw_cwd=str(repo_root), prc_home=self._raw_prc_home, read_only=True).get("project_key") or "UNSCOPED")
            if entry.get("repo_sync_project_key") and entry.get("repo_sync_project_key") != actual_repo_pk:
                raise EvolveSecurityError("UNDO_TARGET_REPO_MISMATCH")
            if sync_path.exists():
                scur_bytes = sync_path.read_bytes()
                scur_sha = _sha256_bytes(scur_bytes)
                scur_mode = os.lstat(sync_path).st_mode & 0o777
                mblock = str(entry.get("managed_block") or "")
                scur_text = scur_bytes.decode("utf-8")
                if mblock and scur_text.count(mblock) == 1:
                    idx = scur_text.index(mblock)
                    before = scur_text[:idx]
                    after = scur_text[idx + len(mblock) :]
                    ssep = entry.get("repo_sync_separator")
                    if isinstance(ssep, str) and ssep and before.endswith(ssep):
                        before = before[: -len(ssep)]
                    srestored = (before + after).encode("utf-8")
                    if entry.get("repo_sync_pre_existed") is False and not (before + after).strip():
                        sync_path.unlink()
                    else:
                        atomic_write_bytes(sync_path, srestored, mode=scur_mode, expected_sha256=scur_sha)
                    repo_reverted = True

        cur_bytes = lib_path.read_bytes()
        cur_sha = _sha256_bytes(cur_bytes)
        managed_block = str(entry.get("managed_block") or "")
        bak_file = self.backups_dir / str(entry.get("backup_file") or "")
        if bak_file.is_symlink():
            raise EvolveSecurityError(f"REFUSE_SYMLINK_BACKUP:{bak_file.name}")

        if cur_sha == entry.get("post_sha256") and bak_file.exists():
            revert_mode = "LIBRARY_EXACT_SNAPSHOT_RESTORE"
            if entry.get("pre_existed") is False:
                restored_bytes: bytes | None = None
            else:
                bak_bytes = bak_file.read_bytes()
                if _sha256_bytes(bak_bytes) != entry.get("pre_sha256"):
                    raise UndoConflictError(f"BACKUP_SHA256_MISMATCH:{rule_id}")
                restored_bytes = bak_bytes
        else:
            cur_text = cur_bytes.decode("utf-8")
            count = cur_text.count(managed_block) if managed_block else 0
            if count != 1:
                raise UndoConflictError(f"RULE_BLOCK_MODIFIED_OR_AMBIGUOUS:{rule_id}:occurrences={count}")
            idx = cur_text.index(managed_block)
            before = cur_text[:idx]
            after = cur_text[idx + len(managed_block) :]
            applied_sep = entry.get("applied_separator")
            if isinstance(applied_sep, str) and applied_sep and before.endswith(applied_sep):
                before = before[: -len(applied_sep)]
            restored_bytes = (before + after).encode("utf-8")
            revert_mode = "LIBRARY_SURGICAL_REMOVAL"

        if restored_bytes is None:
            if compute_target_sha256(lib_path) != cur_sha:
                raise OptimisticLockConflictError(f"TARGET_MODIFIED_CONCURRENTLY_BEFORE_UNDO:{rel_lib}")
            lib_path.unlink()
            after_sha = "MISSING"
        else:
            atomic_write_bytes(lib_path, restored_bytes, mode=0o600, expected_sha256=cur_sha)
            after_sha = _sha256_bytes(restored_bytes)

        clean_reason = str(reason or "manual").strip() or "manual"
        if clean_reason not in ("manual", "recurred_ineffective", "superseded"):
            clean_reason = "manual"
        revert_event = {
            "schema_version": "prc.ledger_event.v1",
            "action": "REVERTED",
            "storage_mode": "prc_library",
            "rule_id": rule_id,
            "proposal_hash": entry.get("proposal_hash"),
            "target_file": entry.get("target_file"),
            "library_file": rel_lib,
            "repo_reverted": repo_reverted,
            "status": "REVERTED",
            "reverted_at": _utc_now(),
            "revert_mode": revert_mode,
            "revert_reason": clean_reason,
            "pre_undo_sha256": cur_sha,
            "post_undo_sha256": after_sha,
        }
        try:
            append_jsonl_durable(self.ledger_path, revert_event, mode=0o600)
        except Exception:
            try:
                atomic_write_bytes(lib_path, cur_bytes, mode=0o600, expected_sha256=after_sha)
            except Exception:
                pass
            raise
        self._rebuild_rules_index()
        return revert_event

    def apply_proposal(
        self,
        *,
        proposal: dict[str, Any],
        repo_root: Path,
        expected_pre_sha256: str,
        rule_id: str | None = None,
    ) -> dict[str, Any]:
        """Apply an approved proposal with allowlist, hash lock, optimistic lock, snapshot & rollback."""
        target_file = proposal.get("target_file")
        diff_lines = proposal.get("diff_lines")
        evidence_refs = proposal.get("evidence_refs") or []
        declared_hash = proposal.get("proposal_hash")

        if not isinstance(diff_lines, list) or not (1 <= len(diff_lines) <= 3):
            raise ValueError("DIFF_SIZE_VIOLATION:expected 1..3 lines")
        norm_rel, target_path = resolve_allowed_target(repo_root, target_file)

        # End-to-end target repository & worktree binding enforcement (P0-02)
        actual_repo_ident = resolve_project_identity(raw_cwd=str(repo_root), prc_home=self._raw_prc_home, read_only=True)
        actual_repo_pk = str(actual_repo_ident.get("project_key") or "UNSCOPED")
        actual_repo_src = str(actual_repo_ident.get("project_source") or "unscoped")
        actual_wt_key = compute_worktree_fingerprint(repo_root, prc_home=self._raw_prc_home, read_only=True)
        bound_pk = proposal.get("target_project_key")
        bound_wt = proposal.get("target_worktree_key")
        prop_pk = proposal.get("project_key")
        is_git_repo_target = actual_repo_src == "git_common_dir" or (repo_root / ".git").exists()
        if is_git_repo_target and not (isinstance(bound_pk, str) and bound_pk.strip() and bound_pk.strip() != "UNSCOPED"):
            raise EvolveSecurityError("UNBOUND_LEGACY_PROPOSAL_BLOCKED")
        if isinstance(bound_pk, str) and bound_pk.strip() and bound_pk.strip() != actual_repo_pk:
            raise EvolveSecurityError("PROPOSAL_TARGET_REPO_MISMATCH")
        if isinstance(bound_wt, str) and bound_wt.strip() and bound_wt.strip() != actual_wt_key:
            raise EvolveSecurityError("PROPOSAL_TARGET_WORKTREE_MISMATCH")
        if isinstance(prop_pk, str) and prop_pk.strip() and prop_pk.strip() != "UNSCOPED" and prop_pk.strip() != actual_repo_pk:
            raise EvolveSecurityError("PROPOSAL_PROJECT_MISMATCH")

        expected_hash = compute_proposal_hash(
            norm_rel,
            diff_lines,
            evidence_refs,
            target_project_key=bound_pk if isinstance(bound_pk, str) and bound_pk.strip() else None,
            target_worktree_key=bound_wt if isinstance(bound_wt, str) and bound_wt.strip() else None,
        )
        if not isinstance(declared_hash, str) or not hmac.compare_digest(declared_hash, expected_hash):
            raise EvolveSecurityError("PROPOSAL_HASH_MISMATCH")

        # Validate ALL ledger fields BEFORE reading/mutating target or writing snapshot! (PR3-R1-P0-02)
        raw_min = proposal.get("min_applicable_sessions", 3)
        if isinstance(raw_min, bool):
            raise ValueError(f"INVALID_MIN_APPLICABLE_SESSIONS:{raw_min!r}")
        try:
            min_applicable_sessions = int(3 if raw_min is None else raw_min)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"INVALID_MIN_APPLICABLE_SESSIONS:{raw_min!r}") from exc
        if min_applicable_sessions < 1:
            raise ValueError(f"INVALID_MIN_APPLICABLE_SESSIONS:{min_applicable_sessions}")

        # Single atomic read + optimistic lock verification (PR3-R1-P0-01)
        if target_path.is_symlink():
            raise EvolveSecurityError("REFUSE_SYMLINK_TARGET")
        pre_existed = target_path.exists()
        pre_bytes = target_path.read_bytes() if pre_existed else b""
        actual_pre_sha = _sha256_bytes(pre_bytes) if pre_existed else "MISSING"
        if actual_pre_sha != expected_pre_sha256:
            raise OptimisticLockConflictError(
                f"TARGET_MODIFIED_CONCURRENTLY:{norm_rel}:expected={expected_pre_sha256},actual={actual_pre_sha}"
            )
        pre_mode = (os.lstat(target_path).st_mode & 0o777) if pre_existed else 0o644

        clean_rule_lines = normalize_diff_lines(diff_lines)
        if not clean_rule_lines:
            raise ValueError("EMPTY_NORMALIZED_RULE_LINES")
        if any("<!-- prc:rule:" in ln or "<!-- /prc:rule:" in ln for ln in clean_rule_lines):
            raise EvolveSecurityError("FORBIDDEN_RULE_DELIMITER_IN_DIFF")
        from packages.importers.canonical import _find_privacy_leaks
        if _find_privacy_leaks(clean_rule_lines):
            raise EvolveSecurityError("PRIVACY_LEAK_IN_PROPOSAL")

        rid = rule_id or f"prc_rule_{expected_hash[:12]}"
        if not _RULE_ID_SAFE_RE.fullmatch(rid):
            raise ValueError(f"INVALID_RULE_ID:{rid}")

        existing_rules = self.load_effective_rules()
        if rid in existing_rules and existing_rules[rid].get("status") == "ACTIVE":
            raise OptimisticLockConflictError(f"RULE_ALREADY_ACTIVE:{rid}")

        # Compose new content and validate full ledger entry serialization BEFORE touching disk!
        pre_text = pre_bytes.decode("utf-8")
        managed_block = render_managed_rule_block(rid, clean_rule_lines)
        if pre_text and not pre_text.endswith("\n"):
            sep = "\n\n"
        elif pre_text and not pre_text.endswith("\n\n"):
            sep = "\n"
        else:
            sep = ""
        new_text = f"{pre_text}{sep}{managed_block}"
        new_bytes = new_text.encode("utf-8")
        post_sha = _sha256_bytes(new_bytes)

        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        bak_name = f"{rid}_{stamp}_{actual_pre_sha[:12]}.bak"
        entry = {
            "schema_version": "prc.ledger_event.v1",
            "action": "APPLIED",
            "rule_id": rid,
            "proposal_hash": expected_hash,
            "target_file": norm_rel,
            "applied_at": _utc_now(),
            "status": "ACTIVE",
            "pre_existed": pre_existed,
            "pre_sha256": actual_pre_sha,
            "post_sha256": post_sha,
            "backup_file": bak_name,
            "rule_lines": clean_rule_lines,
            "managed_block": managed_block,
            "applied_separator": sep,
            "detector": proposal.get("detector") or "unregistered:manual",
            "project_id": proposal.get("project_id"),
            "project_key": prop_pk if isinstance(prop_pk, str) and prop_pk.strip() else actual_repo_pk,
            "target_project_key": actual_repo_pk,
            "target_worktree_key": actual_wt_key,
            "min_applicable_sessions": min_applicable_sessions,
            "evidence_refs": evidence_refs,
        }
        # Pre-flight JSON serialization check BEFORE any disk mutation
        json.dumps(entry, ensure_ascii=False)

        # Step 1: Write durable pre-apply snapshot BEFORE mutating repo target
        backup_path = self.backups_dir / bak_name
        atomic_write_bytes(backup_path, pre_bytes, mode=0o600)

        # Step 2: Re-verify symlink & CAS optimistic lock immediately before os.replace! (PR3-R1-P0-01)
        resolve_allowed_target(repo_root, norm_rel)
        atomic_write_bytes(target_path, new_bytes, mode=pre_mode, expected_sha256=actual_pre_sha)

        # Step 3: Append to ledger.jsonl — rollback target immediately on ANY failure!
        try:
            append_jsonl_durable(self.ledger_path, entry, mode=0o600)
        except Exception:
            try:
                if pre_existed:
                    atomic_write_bytes(target_path, pre_bytes, mode=pre_mode, expected_sha256=post_sha)
                elif target_path.exists() and not target_path.is_symlink() and compute_target_sha256(target_path) == post_sha:
                    target_path.unlink()
            except Exception:
                pass
            raise

        return entry

    def undo_rule(
        self,
        *,
        rule_id: str,
        repo_root: Path,
        reason: str = "manual",
    ) -> dict[str, Any]:
        """Safe Undo: exact snapshot restore or surgical block removal preserving concurrent user edits."""
        rules = self.load_effective_rules()
        entry = rules.get(rule_id)
        if not entry:
            raise KeyError(f"RULE_NOT_FOUND:{rule_id}")
        if entry.get("status") != "ACTIVE":
            raise OptimisticLockConflictError(f"RULE_NOT_ACTIVE:{rule_id}:{entry.get('status')}")

        norm_rel, target_path = resolve_allowed_target(repo_root, entry.get("target_file"))
        actual_repo_pk = str(resolve_project_identity(raw_cwd=str(repo_root), prc_home=self._raw_prc_home, read_only=True).get("project_key") or "UNSCOPED")
        actual_wt_key = compute_worktree_fingerprint(repo_root, prc_home=self._raw_prc_home, read_only=True)
        entry_wt = entry.get("target_worktree_key")
        entry_pk = entry.get("target_project_key")
        if isinstance(entry_wt, str) and entry_wt.strip() and entry_wt.strip() != actual_wt_key:
            raise EvolveSecurityError("UNDO_TARGET_WORKTREE_MISMATCH")
        if isinstance(entry_pk, str) and entry_pk.strip() and entry_pk.strip() != actual_repo_pk:
            raise EvolveSecurityError("UNDO_TARGET_REPO_MISMATCH")
        if not target_path.exists():
            raise UndoConflictError(f"TARGET_MISSING_BEFORE_UNDO:{norm_rel}")

        cur_bytes = target_path.read_bytes()
        cur_sha = _sha256_bytes(cur_bytes)
        cur_mode = os.lstat(target_path).st_mode & 0o777
        managed_block = str(entry.get("managed_block") or "")
        bak_file = self.backups_dir / str(entry.get("backup_file") or "")

        if bak_file.is_symlink():
            raise EvolveSecurityError(f"REFUSE_SYMLINK_BACKUP:{bak_file.name}")
        if cur_sha == entry.get("post_sha256") and bak_file.exists():
            # Exact post-apply match -> verify backup SHA-256 BEFORE restoring! (PR3-R1-P0-02)
            revert_mode = "EXACT_SNAPSHOT_RESTORE"
            if entry.get("pre_existed") is False:
                restored_bytes: bytes | None = None
            else:
                bak_bytes = bak_file.read_bytes()
                if _sha256_bytes(bak_bytes) != entry.get("pre_sha256"):
                    raise UndoConflictError(f"BACKUP_SHA256_MISMATCH:{rule_id}")
                restored_bytes = bak_bytes
        else:
            # Concurrent edits occurred elsewhere -> surgical removal ONLY if managed block is intact and unique!
            cur_text = cur_bytes.decode("utf-8")
            count = cur_text.count(managed_block) if managed_block else 0
            if count != 1:
                raise UndoConflictError(
                    f"RULE_BLOCK_MODIFIED_OR_AMBIGUOUS:{rule_id}:occurrences={count}"
                )
            idx = cur_text.index(managed_block)
            before = cur_text[:idx]
            after = cur_text[idx + len(managed_block) :]
            # Strip ONLY the exact separator inserted during apply (preserves original trailing newlines! PR3-R1-P1-01)
            applied_sep = entry.get("applied_separator")
            if isinstance(applied_sep, str) and applied_sep and before.endswith(applied_sep):
                before = before[: -len(applied_sep)]
            merged = before + after
            restored_bytes = merged.encode("utf-8")
            revert_mode = "SURGICAL_BLOCK_REMOVAL"

        resolve_allowed_target(repo_root, norm_rel)
        if restored_bytes is None:
            if compute_target_sha256(target_path) != cur_sha:
                raise OptimisticLockConflictError(f"TARGET_MODIFIED_CONCURRENTLY_BEFORE_UNDO:{norm_rel}")
            target_path.unlink()
            after_sha = "MISSING"
        else:
            atomic_write_bytes(target_path, restored_bytes, mode=cur_mode, expected_sha256=cur_sha)
            after_sha = _sha256_bytes(restored_bytes)

        clean_reason = str(reason or "manual").strip() or "manual"
        if clean_reason not in ("manual", "recurred_ineffective", "superseded"):
            clean_reason = "manual"
        revert_event = {
            "schema_version": "prc.ledger_event.v1",
            "action": "REVERTED",
            "rule_id": rule_id,
            "proposal_hash": entry.get("proposal_hash"),
            "target_file": norm_rel,
            "status": "REVERTED",
            "reverted_at": _utc_now(),
            "revert_mode": revert_mode,
            "revert_reason": clean_reason,
            "pre_undo_sha256": cur_sha,
            "post_undo_sha256": after_sha,
        }
        try:
            append_jsonl_durable(self.ledger_path, revert_event, mode=0o600)
        except Exception:
            try:
                atomic_write_bytes(target_path, cur_bytes, mode=cur_mode, expected_sha256=after_sha)
            except Exception:
                pass
            raise

        return revert_event

    def record_ignore(
        self,
        *,
        proposal_hash: str,
        reason: str,
        evidence_refs: list[dict[str, Any]] | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        """Record human Ignore decision with strict Critique Shadowing Separation (Spec §4.3)."""
        if reason not in IGNORE_REASONS_ALL:
            raise ValueError(f"INVALID_IGNORE_REASON:{reason}")
        if not isinstance(proposal_hash, str) or not proposal_hash.strip():
            raise ValueError("PROPOSAL_HASH_REQUIRED")
        feeds_negative = reason in IGNORE_REASONS_DRIFT_NEGATIVE
        clean_note = sanitize_field_str((note or "")[:240], SanitizeStats()) if isinstance(note, str) and note.strip() else None
        rec = {
            "schema_version": "prc.ignore_feedback.v1",
            "proposal_hash": proposal_hash.strip(),
            "reason": reason,
            "feeds_drift_negative_set": feeds_negative,
            "recorded_at": _utc_now(),
            "evidence_refs": list(evidence_refs or []),
            "note": clean_note,
        }
        append_jsonl_durable(self.ignore_path, rec, mode=0o600)
        return rec
