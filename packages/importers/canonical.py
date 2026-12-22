"""Canonical prc.events.v1 builder, RFC 8785 JCS serializer, fail-closed budgeted sanitizer, and stream-level Draft 2020-12 validator."""
from __future__ import annotations

import hashlib
import io
import json
import math
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "prc.events.v1"
SANITIZER_PIPELINE_VERSION = "v2.1"
SCHEMA_PATH = Path(__file__).resolve().parents[2] / "schemas" / "prc.events.v1.schema.json"

HIDDEN_REASONING_TOKENS = frozenset({
    "thinking",
    "think",
    "thoughts",
    "redacted_thinking",
    "reasoning",
    "reasoning_content",
    "agent_reasoning",
    "thinkingsignature",
    "encrypted_content",
})

_SENSITIVE_KEY_EXACT = frozenset({
    "password", "passwd", "secret", "credential", "apikey", "api_key", "accesstoken", "access_token",
    "refreshtoken", "refresh_token", "authtoken", "auth_token", "idtoken", "id_token",
    "sessiontoken", "session_token", "bearertoken", "bearer_token", "clientsecret", "client_secret",
    "privatekey", "private_key", "secretkey", "secret_key", "accesskey", "access_key",
    "signingkey", "signing_key", "encryptionkey", "encryption_key", "masterkey", "master_key",
    "authorization", "cookie", "setcookie", "set_cookie", "x_api_key",
})
_BENIGN_TOKEN_KEYS = frozenset({
    "page_token", "next_page_token", "prev_page_token", "continuation_token",
    "cancel_token", "cancellation_token", "sync_token",
})

# Exact-equivalent C-level stem prechecks derived strictly from SSOT sets (0 false negatives, ~10x speedup on large logs)
_CRED_KEY_PRECHECK_RE = re.compile(
    "|".join(sorted({t.replace("_", "[-_]") for t in _SENSITIVE_KEY_EXACT} | {"token"})),
    re.I,
)
_SUSPECT_JSON_PRECHECK_RE = re.compile(
    "|".join(sorted({t.replace("_", "[-_]") for t in (_SENSITIVE_KEY_EXACT | HIDDEN_REASONING_TOKENS)} | {"token", "type"})),
    re.I,
)

MAX_DEPTH = 16
MAX_NODES = 2000
MAX_KEY_LEN = 256
MAX_STRING_LEN = 8000
MAX_TOTAL_CHARS = 65536
MAX_JSON_PROBE_LEN = 65536
MAX_EVENT_SERIALIZED_BYTES = 512 * 1024
MAX_SAFE_INT = 9007199254740991
# Strict SemVer 2.0 core (MAJOR.MINOR.PATCH, no leading zeros, NO `+build` metadata) + TraceVista v1 (R5-P0-02 / R6-P1-06)
_PROVIDER_VERSION_RE = re.compile(
    r"^(?:(?:0|[1-9][0-9]{0,4})\.(?:0|[1-9][0-9]{0,4})\.(?:0|[1-9][0-9]{0,4})(?:-(?:alpha|beta|rc|dev|canary|next|pre)(?:\.(?:0|[1-9][0-9]{0,3}))?)?|v1(?:\.0)?|tracevista\.v1)$",
    re.I,
)

_UNICODE_ESCAPE_RE = re.compile(r"\\u([0-9a-fA-F]{4})")
_ANY_JSON_KV_RE = re.compile(r'"[^"\n]{1,128}"\s*:')
_EXACT_PLACEHOLDER_RE = re.compile(r"^<(?:redacted|omitted)(?::[a-z0-9_]+)?>$", re.I)
_PLACEHOLDER_TOKEN_RE = re.compile(r"^<(?:(?:redacted|omitted)(?::[a-z0-9_]+)?|user_home)>$", re.I)
# Fast C-level trigger for ESC (0x1b) or ANY 8-bit C1 control (0x80-0x9f); stripped by O(n) VT500 state machine! (R14-P0-02/03 / P1-05)
_ANSI_OR_C1_RE = re.compile(r"[\x1b\x80-\x9f]")
_CLI_FLAG_STOPWORDS = frozenset({
    "is", "are", "was", "were", "to", "for", "from", "with", "without", "or", "and", "in", "of",
    "the", "a", "an", "as", "by", "on", "at", "if", "not", "no", "null", "none", "true", "false",
    "undefined", "flag", "flags", "option", "options", "arg", "args", "argument", "arguments",
    "param", "parameter", "value", "values", "field", "key", "env", "var", "variable", "file",
    "path", "prompt", "required", "optional", "missing", "empty", "provided", "set", "unset",
    "used", "using", "via", "when", "where", "instead", "before", "after", "only", "must",
    "should", "will", "can", "may", "default", "defaults", "redacted", "omitted", "masked",
    "stripped", "scrubbed", "sanitized",
})
_EXEMPT_UNQUOTED_VALUES = frozenset({"null", "none", "true", "false", "undefined"})

_PEM_BEGIN_RE = re.compile(r"-----BEGIN [A-Z0-9 ]{0,32}PRIVATE KEY-----")
_PEM_END_RE = re.compile(r"-----END [A-Z0-9 ]{0,32}PRIVATE KEY-----")

# Use (?<![A-Za-z0-9-]) so underscore-prefixed credentials like "bad_sk-..." are caught!
_SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(
            r"(?<![A-Za-z0-9-])("
            r"sk-[A-Za-z0-9_-]{16,}"
            r"|gh[pousr]_[A-Za-z0-9]{12,}"
            r"|github_pat_[A-Za-z0-9_]{12,}"
            r"|AKIA[0-9A-Z]{16}"
            r"|xox[baprs]-[A-Za-z0-9-]{10,}"
            r"|AIza[0-9A-Za-z_-]{35}"
            r"|eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
            r")(?![A-Za-z0-9_-])"
        ),
        "<redacted:credential>",
    ),
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{12,}"), r"\1 <redacted>"),
]

_USER_HOME_PATH_RE = re.compile(r"(?:/Users/[^\s/\\\"'<>]+|/home/[^\s/\\\"'<>]+|[A-Za-z]:\\Users\\[^\s/\\\"'<>]+)")
_USER_HOME_PATH_JSON_ESC_RE = re.compile(r"[A-Za-z]:\\\\Users\\\\[^\s/\\\"'<>]+")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")

VALID_PROVIDERS = frozenset({"pi", "claude_code", "codex", "antigravity", "dsh", "gemini_cli", "tracevista", "unknown"})
VALID_INGEST_MODES = frozenset({"live_extension", "manual_import"})
VALID_INTEGRITIES = frozenset({"COMPLETE", "TRUNCATED", "CORRUPT_TAIL_SKIPPED", "PARTIAL"})
VALID_TYPES = frozenset({
    "session_start", "session_resume", "session_fork", "session_reload", "session_compact",
    "session_shutdown", "user_input", "interaction_start", "turn_start", "turn_end",
    "assistant_message", "tool_start", "tool_end", "file_change", "subagent_dispatch",
    "subagent_result", "agent_settled", "import_gap", "unknown_event",
})
VALID_ORIGINS = frozenset({"NATIVE_OBSERVED", "AGENT_SELF_REPORT", "DERIVED_IMPORT", "DERIVED_LOCAL"})
VALID_VERIF = frozenset({"UNVERIFIED", "TOOL_REPORTED_OK", "INDEPENDENTLY_VERIFIED", "CONTRADICTED", "NOT_APPLICABLE"})
ALLOWLISTED_VERBATIM_FIELDS = frozenset({"text", "prompt", "result_text", "dispatch_prompt"})

_TOP_ALLOWED = frozenset({
    "schema_version", "event_id", "record_ordinal", "source", "identity",
    "timing", "type", "lineage", "provenance", "epistemic", "privacy", "evidence", "payload",
})
_VALID_LINK_BASIS = frozenset({"NATIVE_SPAWN_ENVELOPE", "EXPLICIT_TOOL_CALL_ID", "ENV_DIR_HINT", "UNRESOLVED", "NONE"})
_VALID_LINK_STRENGTH = frozenset({"CONFIRMED", "PROVISIONAL", "UNRESOLVED", "NONE"})

_INTEGRITY_RANK = {
    "COMPLETE": 0,
    "CORRUPT_TAIL_SKIPPED": 1,
    "TRUNCATED": 2,
    "PARTIAL": 3,
}

_DRAFT2020_VALIDATOR: Any = None
_DRAFT2020_LOADED = False


def _get_draft2020_validator() -> Any:
    global _DRAFT2020_VALIDATOR, _DRAFT2020_LOADED
    if not _DRAFT2020_LOADED:
        _DRAFT2020_LOADED = True
        try:
            import jsonschema  # type: ignore

            if SCHEMA_PATH.exists():
                _DRAFT2020_VALIDATOR = jsonschema.Draft202012Validator(json.loads(SCHEMA_PATH.read_text(encoding="utf-8")))
        except Exception:
            _DRAFT2020_VALIDATOR = None
    return _DRAFT2020_VALIDATOR


@dataclass
class SanitizeStats:
    omitted_hidden_reasoning: int = 0
    redacted: bool = False
    truncated: bool = False
    nodes_visited: int = 0
    total_chars: int = 0

    def merge_from(self, other: "SanitizeStats") -> None:
        self.omitted_hidden_reasoning += other.omitted_hidden_reasoning
        self.redacted = self.redacted or other.redacted
        self.truncated = self.truncated or other.truncated


def _has_ansi_control(s: str) -> bool:
    return bool(_ANSI_OR_C1_RE.search(s))


def _strip_ansi_escapes(s: str) -> str:
    """Strict worst-case O(n) ECMA-48 / VT500 state machine stripping ALL 7-bit ESC & 8-bit C1 (0x80-0x9f) sequences (zero quadratic backtracking! R14-P0-02/03 / P1-05)."""
    if not _ANSI_OR_C1_RE.search(s):
        return s
    n = len(s)
    out: list[str] = []
    chunk_start = 0
    i = 0
    has_bel_or_st = True
    has_st = True
    while i < n:
        code = ord(s[i])
        if code == 0x1B:
            if i > chunk_start:
                out.append(s[chunk_start:i])
            if i + 1 >= n:
                i += 1
            else:
                nxt = ord(s[i + 1])
                if nxt == 0x5B:  # ESC [ (7-bit CSI)
                    j = i + 2
                    while j < n and 0x30 <= ord(s[j]) <= 0x3F:
                        j += 1
                    while j < n and 0x20 <= ord(s[j]) <= 0x2F:
                        j += 1
                    if j < n and 0x40 <= ord(s[j]) <= 0x7E:
                        j += 1
                    i = j
                elif nxt == 0x5D:  # ESC ] (7-bit OSC)
                    if has_bel_or_st:
                        j = i + 2
                        found = -1
                        while j < n:
                            c2 = ord(s[j])
                            if c2 == 0x07 or c2 == 0x9C:
                                found = j + 1
                                break
                            if c2 == 0x1B and j + 1 < n and ord(s[j + 1]) == 0x5C:
                                found = j + 2
                                break
                            j += 1
                        if found != -1:
                            i = found
                        else:
                            has_bel_or_st = False
                            i += 2
                    else:
                        i += 2
                elif nxt in (0x50, 0x58, 0x5E, 0x5F):  # ESC P/X/^/_ (DCS/SOS/PM/APC)
                    if has_st:
                        j = i + 2
                        found = -1
                        while j < n:
                            c2 = ord(s[j])
                            if c2 == 0x9C:
                                found = j + 1
                                break
                            if c2 == 0x1B and j + 1 < n and ord(s[j + 1]) == 0x5C:
                                found = j + 2
                                break
                            j += 1
                        if found != -1:
                            i = found
                        else:
                            has_st = False
                            i += 2
                    else:
                        i += 2
                elif 0x20 <= nxt <= 0x2F:  # nF ESC sequence
                    j = i + 2
                    while j < n and 0x20 <= ord(s[j]) <= 0x2F:
                        j += 1
                    if j < n and 0x30 <= ord(s[j]) <= 0x7E:
                        j += 1
                    i = j
                elif 0x30 <= nxt <= 0x7E:  # 2-byte ESC sequence (incl. ESC H)
                    i += 2
                else:
                    i += 1
            chunk_start = i
            continue
        if 0x80 <= code <= 0x9F:  # Full 8-bit ECMA-48 C1 control block (incl. 0x88 HTS, 0x9b CSI, 0x9d OSC, 0x90/98/9e/9f)
            if i > chunk_start:
                out.append(s[chunk_start:i])
            if code == 0x9B:  # 8-bit CSI
                j = i + 1
                while j < n and 0x30 <= ord(s[j]) <= 0x3F:
                    j += 1
                while j < n and 0x20 <= ord(s[j]) <= 0x2F:
                    j += 1
                if j < n and 0x40 <= ord(s[j]) <= 0x7E:
                    j += 1
                i = j
            elif code == 0x9D:  # 8-bit OSC
                if has_bel_or_st:
                    j = i + 1
                    found = -1
                    while j < n:
                        c2 = ord(s[j])
                        if c2 == 0x07 or c2 == 0x9C:
                            found = j + 1
                            break
                        if c2 == 0x1B and j + 1 < n and ord(s[j + 1]) == 0x5C:
                            found = j + 2
                            break
                        j += 1
                    if found != -1:
                        i = found
                    else:
                        has_bel_or_st = False
                        i += 1
                else:
                    i += 1
            elif code in (0x90, 0x98, 0x9E, 0x9F):  # 8-bit DCS/SOS/PM/APC
                if has_st:
                    j = i + 1
                    found = -1
                    while j < n:
                        c2 = ord(s[j])
                        if c2 == 0x9C:
                            found = j + 1
                            break
                        if c2 == 0x1B and j + 1 < n and ord(s[j + 1]) == 0x5C:
                            found = j + 2
                            break
                        j += 1
                    if found != -1:
                        i = found
                    else:
                        has_st = False
                        i += 1
                else:
                    i += 1
            else:
                i += 1
            chunk_start = i
            continue
        i += 1
    if chunk_start < n:
        out.append(s[chunk_start:])
    return "".join(out)


def is_hidden_token(tok: Any) -> bool:
    return isinstance(tok, str) and _strip_ansi_escapes(tok).strip().lower() in HIDDEN_REASONING_TOKENS


def is_sensitive_key(key: Any) -> bool:
    """Strict O(len) suffix check covering unified secret taxonomy + prefixed `*_token` (excl. benign pagination/cancel tokens) with ZERO regex backtracking (R6-P1-01 / R11-P0-01 / R14-P0-03)."""
    if not isinstance(key, str):
        return False
    norm = _strip_ansi_escapes(key).strip().lower().replace("-", "_")
    if norm in _BENIGN_TOKEN_KEYS:
        return False
    if norm in _SENSITIVE_KEY_EXACT or norm.endswith("_token"):
        return True
    for tok in _SENSITIVE_KEY_EXACT:
        if norm.endswith("_" + tok):
            return True
    return False


def _is_empty_sensitive_val(v: Any) -> bool:
    """Cross-language parity: numeric `0` is NOT False (`0 == False` in Python! R6-P0-04)."""
    return v is None or v is False or v == "" or v == [] or v == {}


def as_clean_str(val: Any) -> str | None:
    return val if isinstance(val, str) else None


def as_strict_int(val: Any) -> int | None:
    return val if (isinstance(val, int) and not isinstance(val, bool)) else None


def as_strict_bool(val: Any) -> bool | None:
    return val if isinstance(val, bool) else None


def _jcs_format_number(val: int | float) -> str:
    """RFC 8785 (JCS) §3.2.2.3 IEEE-754 binary64 number serialization matching ECMAScript / V8 JSON.stringify!"""
    if isinstance(val, int) and not isinstance(val, bool):
        if -MAX_SAFE_INT <= val <= MAX_SAFE_INT:
            return str(val)
        try:
            val = float(val)
        except OverflowError:
            return "null"
    if not math.isfinite(val):
        return "null"
    if val == 0.0:
        return "0"
    neg = val < 0
    av = -val if neg else val
    # Shortest round-trip decimal representation via Python repr() (David Gay / Ryu, identical to V8)
    s = repr(av)
    if "e" in s or "E" in s:
        mant, exp_s = s.lower().split("e")
        exp = int(exp_s)
    else:
        mant = s
        exp = 0
    if "." in mant:
        int_p, frac_p = mant.split(".")
        digits = (int_p + frac_p).lstrip("0")
        exp -= len(frac_p)
    else:
        digits = mant.lstrip("0")
    # Strip trailing zeros and adjust exponent
    stripped = digits.rstrip("0")
    exp += len(digits) - len(stripped)
    digits = stripped or "0"
    # Scientific exponent n such that value = d0.d1d2... * 10^n
    n = exp + len(digits) - 1
    sign = "-" if neg else ""
    if -6 <= n < 21:
        k = len(digits)
        if k <= n + 1:
            return sign + digits + ("0" * (n + 1 - k))
        if n >= 0:
            return sign + digits[: n + 1] + "." + digits[n + 1 :]
        return sign + "0." + ("0" * (-n - 1)) + digits
    # Exponential notation WITHOUT leading zero in exponent (matches V8 / RFC 8785: 1e-7, 1e+21)
    e_sign = "+" if n >= 0 else "-"
    if len(digits) == 1:
        return f"{sign}{digits}e{e_sign}{abs(n)}"
    return f"{sign}{digits[0]}.{digits[1:]}e{e_sign}{abs(n)}"


def canonical_json_str(obj: Any) -> str:
    """Cross-language RFC 8785 (JCS) canonical JSON matching Node/V8 canonicalJsonStringify byte-for-byte."""
    if obj is None:
        return "null"
    if isinstance(obj, bool):
        return "true" if obj else "false"
    if isinstance(obj, (int, float)):
        return _jcs_format_number(obj)
    if isinstance(obj, str):
        return json.dumps(obj, ensure_ascii=False)
    if isinstance(obj, list):
        return "[" + ",".join(canonical_json_str(item) for item in obj) + "]"
    if isinstance(obj, dict):
        # RFC 8785 sorts object keys by UTF-16 code units (matches JS Array.prototype.sort!)
        keys = sorted(obj.keys(), key=lambda k: str(k).encode("utf-16-be"))
        return "{" + ",".join(f"{json.dumps(str(k), ensure_ascii=False)}:{canonical_json_str(obj[k])}" for k in keys) + "}"
    return json.dumps(str(obj), ensure_ascii=False)


def sha256_canonical(obj: Any) -> str:
    return hashlib.sha256(canonical_json_str(obj).encode("utf-8")).hexdigest()


def worst_integrity(a: str, b: str) -> str:
    ra = _INTEGRITY_RANK.get(a, 3)
    rb = _INTEGRITY_RANK.get(b, 3)
    return a if ra >= rb else b


def make_stable_id(prefix: str, core: str, suffix: str = "", *, max_len: int = 160) -> str:
    """Hash-bounded immutable machine ID: NEVER truncates off the uniqueness suffix or splits placeholders! (R7-P1-01)"""
    full = f"{prefix}{core}{suffix}"
    if len(full) <= max_len:
        return full
    digest = hashlib.sha256(f"{prefix}|{core}|{suffix}".encode("utf-8")).hexdigest()[:16]
    avail = max_len - len(prefix) - len(suffix) - len(digest) - 1
    if avail >= 8:
        cut = _placeholder_safe_cut(core, avail)
        if cut > 0:
            return f"{prefix}{core[:cut]}_{digest}{suffix}"
    return f"{prefix}{digest}{suffix}"[:max_len]


_EXEMPT_AUTH_REDACTED_RE = re.compile(r"^(?:bearer|basic)\s+<redacted>$", re.I)
_TURN_OCC_RE = re.compile(r":occ([0-9]+)$")


def _as_json_integer(val: Any) -> int | None:
    """Convert JSON-schema integer (Python int OR finite integral float like `1.0` / `9007199254740992.0`) excluding bool (R7-P0-04)."""
    if isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float) and math.isfinite(val) and val.is_integer():
        return int(val)
    return None


def _is_cred_ident_char(ch: str) -> bool:
    return ("a" <= ch <= "z") or ("A" <= ch <= "Z") or ("0" <= ch <= "9") or ch in ("_", "-")


def _is_cred_alnum(ch: str) -> bool:
    return ("a" <= ch <= "z") or ("A" <= ch <= "Z") or ("0" <= ch <= "9")


def is_exempt_auth_redacted(norm_key: str, tok_s: str) -> bool:
    """Exact exemption for `Bearer <redacted>` / `Basic <redacted>` on `Authorization` headers (unquoted, quoted, or JSON-escaped! R14-P1-01)."""
    if not norm_key.endswith("authorization"):
        return False
    probe = tok_s.strip()
    if len(probe) >= 4 and (
        (probe.startswith('\\"') and probe.endswith('\\"'))
        or (probe.startswith("\\'") and probe.endswith("\\'"))
    ):
        probe = probe[2:-2].strip()
    elif len(probe) >= 2 and probe[0] in ('"', "'") and probe[-1] == probe[0]:
        probe = probe[1:-1].strip()
    return bool(_EXEMPT_AUTH_REDACTED_RE.fullmatch(probe))


def find_next_cred_assignment(
    s: str,
    start: int = 0,
    *,
    allow_quoted_colon: bool = False,
) -> tuple[int, int, str, bool] | None:
    """Single-pass O(n) credential key-value lexer using `is_sensitive_key` as sole SSOT (handles POSIX CLI `--key=val` & `--key val`, `X-Header:`, `"KEY"=`, zero ReDoS! R13-P0-01 / R14-P0-01)."""
    if start == 0 and "=" not in s and ":" not in s and "--" not in s:
        return None
    if start == 0 and not _ANSI_OR_C1_RE.search(s) and not _CRED_KEY_PRECHECK_RE.search(s):
        return None
    n = len(s)
    i = start
    while i < n:
        ch = s[i]
        # Case 1: Quoted key (`"GITHUB_TOKEN"="..."`, or `"key":` when allow_quoted_colon=True)
        if ch in ('"', "'"):
            q_end = -1
            p = i + 1
            limit = min(n, i + 1 + MAX_KEY_LEN)
            while p < limit:
                c = s[p]
                if c in "\r\n":
                    break
                if c == ch:
                    q_end = p
                    break
                p += 1
            if q_end > i + 1:
                sp = q_end + 1
                while sp < n and s[sp] in " \t":
                    sp += 1
                if sp < n and (s[sp] == "=" or (allow_quoted_colon and s[sp] == ":")):
                    raw_k = s[i + 1 : q_end].strip()
                    if raw_k and is_sensitive_key(raw_k):
                        vp = sp + 1
                        while vp < n and s[vp] in " \t":
                            vp += 1
                        return i, vp, raw_k.lower().replace("-", "_"), False
            i += 1
            continue

        # Case 2: POSIX CLI flag (`--password=...`, `--api-key=...`, or space-separated `--password VALUE`) at non-ident boundary
        if ch == "-" and (i == 0 or not _is_cred_ident_char(s[i - 1])):
            p = i
            while p < n and s[p] == "-" and (p - i) < 2:
                p += 1
            dashes = p - i
            if p < n and _is_cred_alnum(s[p]):
                tok_start = p
                while p < n and _is_cred_ident_char(s[p]):
                    p += 1
                if (p - tok_start) <= MAX_KEY_LEN:
                    sp = p
                    while sp < n and s[sp] in " \t":
                        sp += 1
                    if sp < n and s[sp] in ":=":
                        raw_k = s[tok_start:p]
                        if is_sensitive_key(raw_k):
                            vp = sp + 1
                            while vp < n and s[vp] in " \t":
                                vp += 1
                            return i, vp, raw_k.lower().replace("-", "_"), True
                    elif dashes == 2 and sp > p and sp < n and s[sp] not in "\r\n-;|&})]":
                        raw_k = s[tok_start:p]
                        if is_sensitive_key(raw_k):
                            if s[sp] in ('"', "'"):
                                return i, sp, raw_k.lower().replace("-", "_"), True
                            ve = sp
                            while ve < n and s[ve] not in " \t\r\n;|&\"'})]":
                                ve += 1
                            cand_v = s[sp:ve]
                            if (
                                len(cand_v) >= 4
                                and cand_v.lower() not in _CLI_FLAG_STOPWORDS
                            ) or _EXACT_PLACEHOLDER_RE.fullmatch(cand_v):
                                return i, sp, raw_k.lower().replace("-", "_"), True
                i = p
                continue
            i += 1
            continue

        # Case 3: Unquoted identifier key (`GITHUB_TOKEN=...`, `X-Page-Token: ...`, `HTTP_COOKIE=...`)
        if _is_cred_alnum(ch):
            tok_start = i
            p = i + 1
            while p < n and _is_cred_ident_char(s[p]):
                p += 1
            if (p - tok_start) <= MAX_KEY_LEN:
                sp = p
                while sp < n and s[sp] in " \t":
                    sp += 1
                if sp < n and s[sp] in ":=":
                    raw_k = s[tok_start:p]
                    if is_sensitive_key(raw_k):
                        vp = sp + 1
                        while vp < n and s[vp] in " \t":
                            vp += 1
                        return tok_start, vp, raw_k.lower().replace("-", "_"), False
            i = p
            continue

        i += 1
    return None


def _redact_credential_assignments(s: str) -> tuple[str, bool]:
    """Strict O(n) lexer+parser for `key[:=]value`: CLI flags, quoted `KEY=`, incremental container/quote state, multiline quotes, & HTTP headers (R6-P0-02 / R9-P1-03 / R13-P0-01)."""
    out_parts: list[str] = []
    n = len(s)
    cursor = 0
    changed = False
    # Monotonic forward scanner tracking unclosed `{` / `[` / outer quote on the current line in strict O(n) total time!
    scan_pos = 0
    enclosing_braces = 0
    enclosing_brackets = 0
    pre_q: str | None = None

    def _advance_enclosing_state(target: int) -> None:
        nonlocal scan_pos, enclosing_braces, enclosing_brackets, pre_q
        while scan_pos < target:
            pc = s[scan_pos]
            if pc == "\n":
                enclosing_braces = 0
                enclosing_brackets = 0
                pre_q = None
                scan_pos += 1
                continue
            if pre_q is not None:
                if pc == "\\" and scan_pos + 1 < target:
                    scan_pos += 2
                    continue
                if pc == pre_q:
                    pre_q = None
                scan_pos += 1
                continue
            if pc == '"' or (pc == "'" and (scan_pos == 0 or not _is_cred_alnum(s[scan_pos - 1]))):
                pre_q = pc
            elif pc == "{":
                enclosing_braces += 1
            elif pc == "}" and enclosing_braces > 0:
                enclosing_braces -= 1
            elif pc == "[":
                enclosing_brackets += 1
            elif pc == "]" and enclosing_brackets > 0:
                enclosing_brackets -= 1
            scan_pos += 1

    while cursor < n:
        hit = find_next_cred_assignment(s, cursor, allow_quoted_colon=False)
        if hit is None:
            out_parts.append(s[cursor:])
            break
        key_start, val_start, norm_key, is_cli_flag = hit
        if val_start >= n:
            out_parts.append(s[cursor:])
            break
        is_header_key = (
            norm_key in ("authorization", "cookie", "set_cookie")
            or norm_key.endswith(("_cookie", "_authorization"))
        )
        out_parts.append(s[cursor:val_start])
        ch = s[val_start]
        if ch in ('"', "'"):
            # Scan across newlines to the matching unescaped closing quote (or EOF if unclosed! R7-P0-02)
            p = val_start + 1
            while p < n:
                if s[p] == "\\" and p + 1 < n:
                    p += 2
                    continue
                if s[p] == ch:
                    break
                p += 1
            closed = p < n and s[p] == ch
            inner = s[val_start + 1 : p]
            val_end = p + 1 if closed else p
            inner_s = inner.strip()
            if (
                inner == ""
                or inner_s.lower() in _EXEMPT_UNQUOTED_VALUES
                or _EXACT_PLACEHOLDER_RE.fullmatch(inner_s)
                or is_exempt_auth_redacted(norm_key, inner_s)
            ):
                out_parts.append(s[val_start:val_end])
            else:
                changed = True
                out_parts.append(f"{ch}<redacted:credential>{ch}" if closed else "<redacted:credential>")
            cursor = val_end
        elif is_header_key:
            # Incremental O(n) enclosing `{`/`[`/outer-quote tracking! (R9-P1-03 / R13-P0-01)
            _advance_enclosing_state(key_start)
            p = val_start
            in_q: str | None = None
            nested_braces = 0
            nested_brackets = 0
            while p < n:
                c = s[p]
                if c in "\r\n":
                    break
                if in_q is not None:
                    if c == "\\" and p + 1 < n and s[p + 1] not in "\r\n":
                        p += 2
                        continue
                    if c == in_q:
                        in_q = None
                    p += 1
                    continue
                if pre_q is not None:
                    if c == "\\" and p + 1 < n and s[p + 1] not in "\r\n":
                        p += 2
                        continue
                    if c == pre_q:
                        break
                if c in ('"', "'"):
                    in_q = c
                    p += 1
                    continue
                if c == "{":
                    nested_braces += 1
                elif c == "}":
                    if nested_braces > 0:
                        nested_braces -= 1
                    elif enclosing_braces > 0:
                        break
                elif c == "[":
                    nested_brackets += 1
                elif c == "]":
                    if nested_brackets > 0:
                        nested_brackets -= 1
                    elif enclosing_brackets > 0:
                        break
                p += 1
            tok = s[val_start:p]
            tok_s = tok.strip()
            if (
                tok_s == ""
                or tok_s.lower() in _EXEMPT_UNQUOTED_VALUES
                or _EXACT_PLACEHOLDER_RE.fullmatch(tok_s)
                or is_exempt_auth_redacted(norm_key, tok_s)
            ):
                out_parts.append(tok)
            else:
                changed = True
                out_parts.append("<redacted:credential>")
            scan_pos = p
            cursor = p
        elif is_cli_flag:
            # POSIX CLI argument token: whitespace/shell separators end value (commas `,` are valid inside CLI secrets! R14-P0-01)
            _advance_enclosing_state(key_start)
            p = val_start
            while p < n:
                c = s[p]
                if c in " \t\r\n;|&\"'":
                    break
                if c == "}" and enclosing_braces > 0:
                    break
                if c == "]" and enclosing_brackets > 0:
                    break
                p += 1
            tok = s[val_start:p]
            if tok == "" or tok.lower() in _EXEMPT_UNQUOTED_VALUES or _EXACT_PLACEHOLDER_RE.fullmatch(tok):
                out_parts.append(tok)
            else:
                changed = True
                out_parts.append("<redacted:credential>")
            scan_pos = p
            cursor = p
        else:
            p = val_start
            while p < n and s[p] not in " \t\r\n,;)]}\"'":
                p += 1
            tok = s[val_start:p]
            if tok == "" or tok.lower() in _EXEMPT_UNQUOTED_VALUES or _EXACT_PLACEHOLDER_RE.fullmatch(tok):
                out_parts.append(tok)
            else:
                changed = True
                out_parts.append("<redacted:credential>")
            cursor = p
    return ("".join(out_parts) if changed else s), changed


def _redact_pem_blocks(s: str) -> tuple[str, bool]:
    """Strict O(n) PEM redactor covering both closed AND unclosed PRIVATE KEY blocks with zero regex backtracking."""
    if "PRIVATE KEY-----" not in s:
        return s, False
    out_parts: list[str] = []
    cursor = 0
    changed = False
    n = len(s)
    while cursor < n:
        mb = _PEM_BEGIN_RE.search(s, cursor)
        if not mb:
            out_parts.append(s[cursor:])
            break
        changed = True
        out_parts.append(s[cursor : mb.start()])
        out_parts.append("<redacted:pem>")
        me = _PEM_END_RE.search(s, mb.end())
        if not me:
            break
        cursor = me.end()
    return ("".join(out_parts) if changed else s), changed


def redact_string(s: str, stats: SanitizeStats) -> str:
    work = s
    if _has_ansi_control(s):
        plain = _strip_ansi_escapes(s)
        if plain != s:
            plain_red = (
                _redact_pem_blocks(plain)[1]
                or _redact_credential_assignments(plain)[1]
                or bool(_USER_HOME_PATH_RE.search(plain))
                or bool(_USER_HOME_PATH_JSON_ESC_RE.search(plain))
                or any(pat.search(plain) for pat, _ in _SECRET_PATTERNS)
            )
            if plain_red:
                # Strip ANSI escape codes when credentials or host user paths are present so escapes never camouflage them!
                work = plain
                stats.redacted = True
    out, pem_changed = _redact_pem_blocks(work)
    if pem_changed:
        stats.redacted = True
    for pat, repl in _SECRET_PATTERNS:
        nxt, n = pat.subn(repl, out)
        if n:
            stats.redacted = True
            out = nxt
    out2, cred_changed = _redact_credential_assignments(out)
    if cred_changed:
        stats.redacted = True
        out = out2
    if _USER_HOME_PATH_RE.search(out):
        stats.redacted = True
        out = _USER_HOME_PATH_RE.sub("<user_home>", out)
    if _USER_HOME_PATH_JSON_ESC_RE.search(out):
        stats.redacted = True
        out = _USER_HOME_PATH_JSON_ESC_RE.sub("<user_home>", out)
    return out


def _decode_unicode_escapes_for_check(s: str) -> str:
    if "\\u" not in s:
        return s
    def _sub(m: re.Match[str]) -> str:
        code = int(m.group(1), 16)
        if 0xD800 <= code <= 0xDFFF:
            return "\ufffd"
        return chr(code)
    return _UNICODE_ESCAPE_RE.sub(_sub, s)


def _unescape_one_json_layer(s: str) -> str:
    """Single-pass exact JSON string-escape decoder: preserves `\\\\t` -> `\\t` across layers! (R7-P0-01)"""
    if "\\" not in s:
        return s
    out: list[str] = []
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch == "\\" and i + 1 < n:
            nxt = s[i + 1]
            if nxt == "\\":
                out.append("\\")
                i += 2
                continue
            if nxt == '"':
                out.append('"')
                i += 2
                continue
            if nxt in ("t", "n", "r", "f", "b"):
                out.append(" ")
                i += 2
                continue
            if nxt == "/":
                out.append("/")
                i += 2
                continue
            if nxt == "u" and i + 6 <= n:
                hx = s[i + 2 : i + 6]
                if all(c in "0123456789abcdefABCDEF" for c in hx):
                    code = int(hx, 16)
                    out.append("\ufffd" if 0xD800 <= code <= 0xDFFF else chr(code))
                    i += 6
                    continue
        out.append(ch)
        i += 1
    return "".join(out)


def _is_suspect_ws(ch: str) -> bool:
    """Match str.strip() / JS trim() Unicode whitespace (incl. VT \\x0b, FF \\x0c, NBSP \\xa0, BOM \\ufeff) so \\uXXXX ws padding never bypasses!"""
    return ch.isspace() or ch == "\ufeff"


def _scan_suspect_json_keys_linear(cand: str) -> tuple[bool, bool]:
    """Strict worst-case O(n) DFA checking quoted (`"k":`/`'k':`) AND unquoted JS/util.inspect (`{ type: 'reasoning' }`) keys (R6-P0-01 / R10-P0-01 / R11-P0-02)."""
    if ":" not in cand or not _SUSPECT_JSON_PRECHECK_RE.search(cand):
        return False, False
    n = len(cand)
    prev_quote = -1
    prev_quote_ch = ""
    last_quote = -1
    last_quote_ch = ""
    prev_first_non_ws = -1
    prev_last_non_ws = -1
    cur_first_non_ws = -1
    cur_last_non_ws = -1
    only_ws_after_last_quote = False
    unq_start = -1
    unq_end = -1
    unq_prev_ch = ""
    unq_prev_non_ws = ""
    unq_only_ws_after = False
    last_non_ws_ch = ""

    def _is_ident_ch(c: str) -> bool:
        return ("a" <= c <= "z") or ("A" <= c <= "Z") or ("0" <= c <= "9") or c in ("_", "-")

    def _is_clean_sensitive_value(v_start: int) -> bool:
        return (
            cand.startswith('"<redacted:sensitive_field>"', v_start)
            or cand.startswith("'<redacted:sensitive_field>'", v_start)
            or cand.startswith('"<redacted:credential>"', v_start)
            or cand.startswith("'<redacted:credential>'", v_start)
            or cand.startswith("<redacted:credential>", v_start)
            or cand.startswith('"<redacted>"', v_start)
            or cand.startswith("'<redacted>'", v_start)
            or cand.startswith('""', v_start)
            or cand.startswith("''", v_start)
            or cand.startswith("[]", v_start)
            or cand.startswith("{}", v_start)
            or (cand.startswith("null", v_start) and (v_start + 4 == n or cand[v_start + 4] in ' ,}\r\n]"\''))
            or (cand.startswith("None", v_start) and (v_start + 4 == n or cand[v_start + 4] in ' ,}\r\n]"\''))
            or (cand.startswith("false", v_start) and (v_start + 5 == n or cand[v_start + 5] in ' ,}\r\n]"\''))
            or (cand.startswith("False", v_start) and (v_start + 5 == n or cand[v_start + 5] in ' ,}\r\n]"\''))
        )

    for k, ch in enumerate(cand):
        if ch == '"' or ch == "'":
            prev_quote = last_quote
            prev_quote_ch = last_quote_ch
            prev_first_non_ws = cur_first_non_ws
            prev_last_non_ws = cur_last_non_ws
            last_quote = k
            last_quote_ch = ch
            cur_first_non_ws = -1
            cur_last_non_ws = -1
            only_ws_after_last_quote = True
            unq_start = -1
            unq_end = -1
            unq_only_ws_after = False
            last_non_ws_ch = ch
            continue
        if ch == ":":
            key_norm: str | None = None
            is_quoted_key = False
            if (
                only_ws_after_last_quote
                and prev_quote >= 0
                and prev_quote_ch == last_quote_ch
                and prev_first_non_ws >= 0
                and (prev_last_non_ws - prev_first_non_ws + 1) <= MAX_KEY_LEN
            ):
                key_norm = cand[prev_first_non_ws : prev_last_non_ws + 1].lower().replace("-", "_")
                is_quoted_key = True
            elif (
                unq_start >= 0
                and (unq_end - unq_start + 1) <= MAX_KEY_LEN
                and (unq_prev_ch == "" or _is_suspect_ws(unq_prev_ch) or unq_prev_ch in "{,;[(")
            ):
                key_norm = cand[unq_start : unq_end + 1].lower().replace("-", "_")

            if key_norm and (key_norm == "type" or key_norm in HIDDEN_REASONING_TOKENS or is_sensitive_key(key_norm)):
                v_start = k + 1
                while v_start < n and _is_suspect_ws(cand[v_start]):
                    v_start += 1
                if key_norm == "type":
                    if v_start < n and cand[v_start] in ('"', "'"):
                        vq = cand[v_start]
                        p = v_start + 1
                        while p < n and _is_suspect_ws(cand[p]):
                            p += 1
                        tok_start = p
                        while p < n and cand[p] != vq and not _is_suspect_ws(cand[p]) and (p - tok_start) <= 64:
                            p += 1
                        tok_end = p
                        while p < n and _is_suspect_ws(cand[p]):
                            p += 1
                        if p < n and cand[p] == vq and tok_end > tok_start:
                            val_tok = cand[tok_start:tok_end].lower()
                            if val_tok in HIDDEN_REASONING_TOKENS:
                                return True, True
                elif key_norm in HIDDEN_REASONING_TOKENS:
                    struct_ctx = is_quoted_key or unq_prev_non_ws in ("", "{", ",", ";", "[") or (v_start < n and cand[v_start] in ('"', "'", "{", "["))
                    if struct_ctx and not (
                        cand.startswith('"<omitted:hidden_reasoning>"', v_start)
                        or cand.startswith("'<omitted:hidden_reasoning>'", v_start)
                    ):
                        return True, True
                else:
                    struct_ctx = is_quoted_key or (unq_prev_non_ws in ("{", ",", ";") and v_start < n and cand[v_start] in ('"', "'", "{", "["))
                    if struct_ctx and not _is_clean_sensitive_value(v_start):
                        return True, False

            only_ws_after_last_quote = False
            if cur_first_non_ws == -1:
                cur_first_non_ws = k
            cur_last_non_ws = k
            unq_start = -1
            unq_end = -1
            unq_only_ws_after = False
            last_non_ws_ch = ch
            continue
        if _is_suspect_ws(ch):
            if unq_start >= 0:
                unq_only_ws_after = True
            continue
        only_ws_after_last_quote = False
        if cur_first_non_ws == -1:
            cur_first_non_ws = k
        cur_last_non_ws = k
        if _is_ident_ch(ch):
            if unq_start == -1 or unq_only_ws_after:
                unq_start = k
                unq_end = k
                unq_prev_ch = cand[k - 1] if k > 0 else ""
                unq_prev_non_ws = last_non_ws_ch
                unq_only_ws_after = False
            else:
                unq_end = k
        else:
            unq_start = -1
            unq_end = -1
            unq_only_ws_after = False
        last_non_ws_ch = ch
    return False, False


def _has_unredacted_suspect_json(s: str) -> tuple[bool, bool]:
    """Return (is_suspect, has_hidden_reasoning) checking ANSI-stripped & EVERY properly decoded JSON-escape layer (<=24 passes O(n)! R7-P0-01 / R13-P0-02)."""
    probe = _strip_ansi_escapes(s)
    susp0, hid0 = _scan_suspect_json_keys_linear(probe)
    if susp0:
        return True, hid0
    cur = probe
    exhausted = False
    for step_idx in range(24):
        if "\\" not in cur:
            break
        nxt = _unescape_one_json_layer(cur)
        if nxt == cur:
            break
        cur = _strip_ansi_escapes(nxt)
        susp_i, hid_i = _scan_suspect_json_keys_linear(cur)
        if susp_i:
            return True, hid_i
        if _redact_credential_assignments(cur)[1] or _PEM_BEGIN_RE.search(cur):
            return True, False
        for pat, _ in _SECRET_PATTERNS:
            if pat.search(cur):
                return True, False
        if step_idx == 23 and "\\" in cur:
            exhausted = True
    if '\\"' in cur or _UNICODE_ESCAPE_RE.search(cur) or (exhausted and ('"' in cur or ":" in cur)):
        return True, False
    return False, False


def _is_complete_placeholder(s: str) -> bool:
    return bool(_PLACEHOLDER_TOKEN_RE.fullmatch(s))


def _placeholder_safe_cut(s: str, keep: int) -> int:
    """Ensure truncation cut index NEVER splits ANY-length `<redacted>`, `<redacted:...>`, `<omitted:...>`, or `<user_home>` or leaves a dangling `key=` prefix (R6-P1-02 / R7-P1-01)."""
    if keep <= 0 or keep >= len(s):
        return max(0, min(keep, len(s)))
    lt = -1
    p = keep - 1
    while p >= 0:
        ch = s[p]
        if ch == "<":
            lt = p
            break
        if ch == ">" or not (ch.isalnum() or ch in "_:"):
            break
        p -= 1
    if lt != -1:
        q = keep
        n = len(s)
        while q < n:
            ch = s[q]
            if ch == ">":
                if _PLACEHOLDER_TOKEN_RE.fullmatch(s[lt : q + 1]):
                    keep = lt
                break
            if not (ch.isalnum() or ch in "_:"):
                break
            q += 1
    # Also trim any dangling trailing credential assignment (`password=`, `--api-key=`, etc.) using the same O(n) lexer!
    tail_probe = s[max(0, keep - 96) : keep]
    t_pos = 0
    last_dangling_start = -1
    while t_pos < len(tail_probe):
        thit = find_next_cred_assignment(tail_probe, t_pos, allow_quoted_colon=False)
        if thit is None:
            break
        tk_start, tv_start, _, _ = thit
        rest = tail_probe[tv_start:]
        if rest in ("", '"', "'"):
            last_dangling_start = max(0, keep - 96) + tk_start
            break
        t_pos = max(tv_start, tk_start + 1)
    if last_dangling_start >= 0:
        keep = last_dangling_start
    return max(0, keep)


def _find_balanced_json_spans(s: str) -> list[tuple[int, int]]:
    """Strict worst-case O(n) stack-based scanner returning maximal disjoint closed `{...}` / `[...]` spans (R5-P1-07)."""
    spans: list[tuple[int, int]] = []
    open_stack: list[tuple[str, int]] = []
    in_str = False
    escaped = False
    str_start = -1
    str_has_escaped_quote = False
    for i, ch in enumerate(s):
        if in_str:
            if escaped:
                if ch in ('"', "u", "\\"):
                    str_has_escaped_quote = True
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
                if not open_stack and str_has_escaped_quote and (i + 1 - str_start) >= 4:
                    spans.append((str_start, i + 1))
                str_start = -1
                str_has_escaped_quote = False
            continue
        if ch == '"':
            in_str = True
            str_start = i
            str_has_escaped_quote = False
        elif ch == "{":
            open_stack.append(("}", i))
        elif ch == "[":
            open_stack.append(("]", i))
        elif ch == "}" or ch == "]":
            if open_stack and open_stack[-1][0] == ch:
                _, start = open_stack.pop()
                while spans and spans[-1][0] >= start:
                    spans.pop()
                spans.append((start, i + 1))
            else:
                open_stack.clear()
    return spans


def _sanitize_embedded_json_and_suspect_str(s: str, stats: SanitizeStats, depth: int, unwrap_layer: int = 0) -> str:
    """Strict O(n) parse-first recursive structural sanitizer supporting multi-layer JSON-string unwrapping (R5-P0-01 / R5-P1-07)."""
    # Layer 0: Unwrap top-level double/triple-serialized JSON strings (`JSON.stringify(JSON.stringify({...}))`) up to 4 layers;
    # FAIL CLOSED if still JSON-encoded beyond layer 4!
    stripped = s.strip()
    if len(stripped) >= 2 and stripped[0] == '"' and stripped[-1] == '"':
        if unwrap_layer >= 4:
            if any(c in stripped for c in ("{", "[", "\\", ":")):
                stats.redacted = True
                stats.truncated = True
                return "<omitted:unverified_suspect_structured_payload>"
        elif len(s) > MAX_JSON_PROBE_LEN:
            if '\\"' in s or _ANY_JSON_KV_RE.search(s):
                stats.redacted = True
                stats.truncated = True
                return "<omitted:oversized_suspect_structured_payload>"
            susp, hid = _has_unredacted_suspect_json(s)
            if susp:
                if hid:
                    stats.omitted_hidden_reasoning += 1
                stats.redacted = True
                stats.truncated = True
                return "<omitted:oversized_suspect_structured_payload>"
        else:
            try:
                inner = json.loads(stripped)
            except Exception:
                inner = None
            if isinstance(inner, str):
                inner_stats = SanitizeStats()
                cleaned_inner = _sanitize_embedded_json_and_suspect_str(inner, inner_stats, depth + 1, unwrap_layer + 1)
                cleaned_inner = redact_string(cleaned_inner, inner_stats)
                if inner_stats.truncated:
                    stats.merge_from(inner_stats)
                    stats.redacted = True
                    return "<omitted:unverified_suspect_structured_payload>"
                if inner_stats.omitted_hidden_reasoning > 0 or inner_stats.redacted or cleaned_inner != inner:
                    stats.merge_from(inner_stats)
                    return json.dumps(cleaned_inner, ensure_ascii=False)
                return s

    if "{" not in s and "[" not in s and '\\"' not in s:
        susp, hid = _has_unredacted_suspect_json(s)
        if susp:
            if hid:
                stats.omitted_hidden_reasoning += 1
            stats.redacted = True
            return "<omitted:unverified_suspect_structured_payload>"
        return s

    if len(s) > MAX_JSON_PROBE_LEN or depth >= MAX_DEPTH - 2:
        susp0, hid0 = _scan_suspect_json_keys_linear(s)
        if susp0:
            if hid0:
                stats.omitted_hidden_reasoning += 1
            stats.redacted = True
            stats.truncated = True
            return "<omitted:oversized_suspect_structured_payload>"
        if _ANY_JSON_KV_RE.search(s) or '\\"' in s:
            stats.redacted = True
            stats.truncated = True
            return "<omitted:oversized_suspect_structured_payload>"
        susp, hid = _has_unredacted_suspect_json(s)
        if susp:
            if hid:
                stats.omitted_hidden_reasoning += 1
            stats.redacted = True
            stats.truncated = True
            return "<omitted:oversized_suspect_structured_payload>"
        return s

    # Single O(n) stack scan finds maximal balanced container/escaped-string spans (zero O(n^2) blowup on unclosed `[` * 65536!)
    spans = _find_balanced_json_spans(s)
    out_parts: list[str] = []
    pos = 0
    changed = False
    spans_decoded = 0
    for start, end_idx in spans:
        if start < pos:
            continue
        if start > pos:
            out_parts.append(s[pos:start])
        if spans_decoded >= 16:
            rem = s[start:]
            susp, hid = _has_unredacted_suspect_json(rem)
            if susp or _ANY_JSON_KV_RE.search(rem) or '\\"' in rem:
                if hid:
                    stats.omitted_hidden_reasoning += 1
                stats.redacted = True
                stats.truncated = True
                return "<omitted:unverified_suspect_structured_payload>"
            out_parts.append(rem)
            pos = len(s)
            break
        seg = s[start:end_idx]
        try:
            parsed = json.loads(seg)
        except Exception:
            out_parts.append(seg)
            pos = end_idx
            continue
        if isinstance(parsed, (dict, list)):
            spans_decoded += 1
            probe = SanitizeStats()
            cleaned = sanitize_value(parsed, probe, depth + 1)
            if probe.truncated:
                if probe.omitted_hidden_reasoning > 0:
                    stats.omitted_hidden_reasoning += probe.omitted_hidden_reasoning
                stats.redacted = True
                stats.truncated = True
                return "<omitted:unverified_suspect_structured_payload>"
            if probe.omitted_hidden_reasoning > 0 or probe.redacted:
                stats.merge_from(probe)
                out_parts.append("" if cleaned is None else canonical_json_str(cleaned))
                changed = True
            else:
                out_parts.append(seg)
            pos = end_idx
        elif isinstance(parsed, str) and unwrap_layer < 4:
            spans_decoded += 1
            probe = SanitizeStats()
            cleaned_inner = _sanitize_embedded_json_and_suspect_str(parsed, probe, depth + 1, unwrap_layer + 1)
            cleaned_inner = redact_string(cleaned_inner, probe)
            if probe.truncated:
                stats.merge_from(probe)
                stats.redacted = True
                return "<omitted:unverified_suspect_structured_payload>"
            if probe.omitted_hidden_reasoning > 0 or probe.redacted or cleaned_inner != parsed:
                stats.merge_from(probe)
                out_parts.append(json.dumps(cleaned_inner, ensure_ascii=False))
                changed = True
            else:
                out_parts.append(seg)
            pos = end_idx
        else:
            out_parts.append(seg)
            pos = end_idx

    if pos < len(s):
        out_parts.append(s[pos:])
    rebuilt = "".join(out_parts) if changed else s
    susp, hid = _has_unredacted_suspect_json(rebuilt)
    if susp:
        if hid:
            stats.omitted_hidden_reasoning += 1
        stats.redacted = True
        return "<omitted:unverified_suspect_structured_payload>"
    return rebuilt


def _consume_complete_placeholder(placeholder: str, stats: SanitizeStats) -> str | None:
    """Emit ONLY a complete placeholder strictly within MAX_TOTAL_CHARS; NEVER emit a sliced partial placeholder! (R5-P1-03)"""
    remaining = MAX_TOTAL_CHARS - stats.total_chars
    if remaining < len(placeholder):
        stats.truncated = True
        return None
    stats.total_chars += len(placeholder)
    return placeholder


def sanitize_value(val: Any, stats: SanitizeStats, depth: int = 0) -> Any:
    """Budgeted recursive structural sanitizer: accounts EVERY visited node/key/placeholder/chars strictly <= MAX_TOTAL_CHARS."""
    if stats.nodes_visited >= MAX_NODES:
        stats.truncated = True
        return _consume_complete_placeholder("[max_nodes_truncated]", stats)
    stats.nodes_visited += 1
    if depth >= MAX_DEPTH:
        stats.truncated = True
        return _consume_complete_placeholder("[max_depth_truncated]", stats)

    if val is None or isinstance(val, bool):
        return val
    if isinstance(val, int):
        if -MAX_SAFE_INT <= val <= MAX_SAFE_INT:
            return val
        try:
            fv = float(val)
            return val if math.isfinite(fv) else None
        except OverflowError:
            stats.truncated = True
            return None
    if isinstance(val, float):
        return val if math.isfinite(val) else None
    if isinstance(val, str):
        s = val.encode("utf-8", errors="replace").decode("utf-8")
        if s != val:
            stats.redacted = True
        s = _sanitize_embedded_json_and_suspect_str(s, stats, depth)
        s = redact_string(s, stats)
        susp_after, hid_after = _has_unredacted_suspect_json(s)
        if susp_after:
            if hid_after:
                stats.omitted_hidden_reasoning += 1
            stats.redacted = True
            s = "<omitted:unverified_suspect_structured_payload>"
        if len(s) > MAX_STRING_LEN:
            stats.truncated = True
            if _is_complete_placeholder(s):
                return _consume_complete_placeholder("<omitted:truncated_structured_payload>", stats)
            suf = f"...[truncated {len(s) - MAX_STRING_LEN}]"
            keep = _placeholder_safe_cut(s, max(0, MAX_STRING_LEN - len(suf)))
            s = s[:keep] + suf
            if _has_unredacted_suspect_json(s)[0] or _redact_credential_assignments(s)[1]:
                s = "<omitted:truncated_structured_payload>"
        remaining = MAX_TOTAL_CHARS - stats.total_chars
        if remaining <= 0:
            stats.truncated = True
            return None
        if len(s) > remaining:
            stats.truncated = True
            if _is_complete_placeholder(s):
                return None
            suf = "...[budget_truncated]"
            if remaining >= len(suf):
                keep = _placeholder_safe_cut(s, remaining - len(suf))
                s = s[:keep] + suf
                if _has_unredacted_suspect_json(s)[0] or _redact_credential_assignments(s)[1]:
                    return _consume_complete_placeholder("<omitted:truncated_structured_payload>", stats)
            else:
                return None
        stats.total_chars += len(s)
        return s
    if isinstance(val, list):
        out: list[Any] = []
        for item in val:
            if stats.nodes_visited >= MAX_NODES or stats.total_chars >= MAX_TOTAL_CHARS:
                stats.truncated = True
                break
            if isinstance(item, dict) and (is_hidden_token(item.get("type")) or item.get("thought") is True):
                stats.nodes_visited += 1
                stats.omitted_hidden_reasoning += 1
                continue
            cleaned = sanitize_value(item, stats, depth + 1)
            if cleaned is not None or item is None:
                out.append(cleaned)
        return out
    if isinstance(val, dict):
        if is_hidden_token(val.get("type")) or val.get("thought") is True:
            stats.omitted_hidden_reasoning += 1
            return None
        clean: dict[str, Any] = {}
        for k, v in val.items():
            if stats.nodes_visited >= MAX_NODES or stats.total_chars >= MAX_TOTAL_CHARS:
                stats.truncated = True
                break
            ks = str(k)
            if is_hidden_token(ks):
                stats.nodes_visited += 1
                if v not in (None, "", []):
                    stats.omitted_hidden_reasoning += 1
                continue
            clean_key = redact_string(_sanitize_embedded_json_and_suspect_str(ks, stats, depth + 1), stats)
            if len(clean_key) > MAX_KEY_LEN:
                stats.truncated = True
                clean_key = make_stable_id("", clean_key, "", max_len=MAX_KEY_LEN)
            if is_sensitive_key(ks):
                stats.nodes_visited += 1
                if not _is_empty_sensitive_val(v):
                    stats.redacted = True
                    placeholder = "<redacted:sensitive_field>"
                    # Emit ONLY complete placeholder + key if both fit; otherwise omit sensitive key cleanly & mark truncated! (R5-P1-03)
                    if stats.total_chars + len(clean_key) + len(placeholder) > MAX_TOTAL_CHARS:
                        stats.truncated = True
                        continue
                    stats.total_chars += len(clean_key) + len(placeholder)
                    clean[clean_key] = placeholder
                else:
                    if stats.total_chars + len(clean_key) > MAX_TOTAL_CHARS:
                        stats.truncated = True
                        break
                    stats.total_chars += len(clean_key)
                    clean[clean_key] = v
                continue
            if stats.total_chars + len(clean_key) > MAX_TOTAL_CHARS:
                stats.truncated = True
                break
            stats.total_chars += len(clean_key)
            sv = sanitize_value(v, stats, depth + 1)
            if sv is not None or v is None:
                clean[clean_key] = sv
        return clean
    return None


def sanitize_raw_record(rec: Any) -> tuple[dict[str, Any] | None, SanitizeStats]:
    """Whole-record pre-sanitizer gate: strips any record whose ancestor or root carries a hidden-reasoning type."""
    stats = SanitizeStats()
    if not isinstance(rec, dict):
        return None, stats
    cleaned = sanitize_value(rec, stats)
    if not isinstance(cleaned, dict):
        return None, stats
    return cleaned, stats


def sanitize_field_str(raw_val: Any, stats: SanitizeStats) -> tuple[str | None, bool]:
    """Sanitize a single source string field and return (clean_str, verbatim_eligible).

    verbatim_eligible is True ONLY if raw_val was a non-empty string that survived sanitization
    byte-for-byte unmodified (ZERO redaction, ZERO truncation, ZERO whitespace strip, ZERO JSON rewrite)!
    """
    if not isinstance(raw_val, str) or not raw_val:
        return None, False
    local = SanitizeStats()
    clean = sanitize_value(raw_val, local)
    stats.merge_from(local)
    if not isinstance(clean, str) or not clean:
        return None, False
    unmodified = (clean == raw_val) and (not local.redacted) and (not local.truncated) and (local.omitted_hidden_reasoning == 0)
    return clean, unmodified


def sanitize_identifier(val: Any, stats: SanitizeStats, *, max_len: int = 160) -> str | None:
    """Sanitize untrusted ID strings for ANSI/C1 escapes, embedded JSON secrets, credentials, user home paths, and control chars (R14-P0-02)."""
    if not isinstance(val, str):
        return None
    s_ansi = _strip_ansi_escapes(val)
    if s_ansi != val:
        stats.redacted = True
    s = _CONTROL_CHARS_RE.sub("", s_ansi).strip()
    if not s:
        return None
    s = _sanitize_embedded_json_and_suspect_str(s, stats, 0)
    s = redact_string(s, stats)
    if _USER_HOME_PATH_RE.search(s):
        stats.redacted = True
        s = _USER_HOME_PATH_RE.sub("<user_home>", s)
    if len(s) > max_len:
        stats.truncated = True
        s = make_stable_id("", s, "", max_len=max_len)
    return s or None


def machine_identity_key(raw: Any, stats: SanitizeStats | None = None, *, prefix: str = "", max_len: int = 160) -> str | None:
    """Hash raw machine ID BEFORE truncation/control-char stripping so distinct >8000-char or control-char IDs NEVER collide (R3-P1-03)."""
    if not isinstance(raw, str) or not raw:
        return None
    st = stats if stats is not None else SanitizeStats()
    clean = sanitize_identifier(raw, st, max_len=max_len)
    if not clean:
        return None
    if clean != raw:
        h = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
        return make_stable_id(prefix, clean, f"_{h}", max_len=max_len)
    return make_stable_id(prefix, clean, "", max_len=max_len) if prefix else clean


def sanitize_provider_version(val: Any, stats: SanitizeStats) -> str | None:
    """Strict SemVer / version allowlist for provider_version (rejects internal control chars, credentials, paths! R4-P0-02 / R7-P1-04)."""
    if not isinstance(val, str):
        return None
    if _CONTROL_CHARS_RE.search(val):
        stats.redacted = True
        return None
    s = val.strip(" \t")
    if not s:
        return None
    if len(s) <= 32 and _PROVIDER_VERSION_RE.fullmatch(s):
        return s
    stats.redacted = True
    return None


def sanitize_project_id(val: Any, stats: SanitizeStats) -> str | None:
    """Extract safe project basename only — NEVER retain host directory paths, ANSI escapes, or credentials (R14-P0-02)."""
    if not isinstance(val, str):
        return None
    raw_ansi = _strip_ansi_escapes(val)
    if raw_ansi != val:
        stats.redacted = True
    raw = _CONTROL_CHARS_RE.sub("", raw_ansi).strip()
    if not raw:
        return None
    if "/" in raw or "\\" in raw:
        parts = [p for p in re.split(r"[/\\]+", raw) if p and p not in (".", "..")]
        raw = parts[-1] if parts else ""
    if not raw or raw in (".", ".."):
        return None
    s = redact_string(_sanitize_embedded_json_and_suspect_str(raw, stats, 0), stats)
    if _USER_HOME_PATH_RE.search(s):
        stats.redacted = True
        s = _USER_HOME_PATH_RE.sub("<user_home>", s)
    if len(s) > 128:
        stats.truncated = True
        cut = _placeholder_safe_cut(s, 128)
        s = s[:cut] if cut > 0 else make_stable_id("proj_", s, "", max_len=128)
    return s or None


def read_file_snapshot(path: Path) -> tuple[bytes, str]:
    """Read an input file ONCE into memory and return (raw_bytes, sha256_hex) — zero multi-read TOCTOU! (R5-P0-09)"""
    data = path.read_bytes()
    return data, hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def normalize_timestamp(raw_ts: Any, stats: SanitizeStats | None = None) -> dict[str, Any]:
    st = stats if stats is not None else SanitizeStats()
    if raw_ts is None or raw_ts == "" or isinstance(raw_ts, bool):
        return {"ts_utc": None, "ts_ms": None, "raw_ts": None, "ts_status": "MISSING"}
    if isinstance(raw_ts, int):
        if 0 <= raw_ts < 10**12:
            ms = raw_ts * 1000
        elif 10**12 <= raw_ts <= 32503680000000:
            ms = raw_ts
        else:
            return {"ts_utc": None, "ts_ms": None, "raw_ts": str(raw_ts)[:64], "ts_status": "SYNTHESIZED_ORDER_ONLY"}
        try:
            dt = datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc)
            return {"ts_utc": dt.isoformat().replace("+00:00", "Z"), "ts_ms": ms, "raw_ts": raw_ts, "ts_status": "EXACT"}
        except (OverflowError, OSError, ValueError):
            return {"ts_utc": None, "ts_ms": None, "raw_ts": str(raw_ts)[:64], "ts_status": "SYNTHESIZED_ORDER_ONLY"}
    if isinstance(raw_ts, float):
        if not math.isfinite(raw_ts):
            return {"ts_utc": None, "ts_ms": None, "raw_ts": None, "ts_status": "MISSING"}
        try:
            ms = int(raw_ts * 1000) if abs(raw_ts) < 1e12 else int(raw_ts)
            if ms < 0 or ms > 32503680000000:
                return {"ts_utc": None, "ts_ms": None, "raw_ts": raw_ts, "ts_status": "SYNTHESIZED_ORDER_ONLY"}
            dt = datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc)
            return {"ts_utc": dt.isoformat().replace("+00:00", "Z"), "ts_ms": ms, "raw_ts": raw_ts, "ts_status": "EXACT"}
        except (OverflowError, OSError, ValueError):
            return {"ts_utc": None, "ts_ms": None, "raw_ts": None, "ts_status": "SYNTHESIZED_ORDER_ONLY"}
    if isinstance(raw_ts, str):
        clean_raw = sanitize_identifier(raw_ts, st, max_len=128)
        if not clean_raw:
            return {"ts_utc": None, "ts_ms": None, "raw_ts": None, "ts_status": "MISSING"}
        try:
            dt = datetime.fromisoformat(clean_raw.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                return {"ts_utc": None, "ts_ms": None, "raw_ts": clean_raw, "ts_status": "SYNTHESIZED_ORDER_ONLY"}
            ms = int(dt.timestamp() * 1000)
            return {"ts_utc": dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"), "ts_ms": ms, "raw_ts": clean_raw, "ts_status": "EXACT"}
        except (ValueError, OverflowError, OSError):
            return {"ts_utc": None, "ts_ms": None, "raw_ts": clean_raw, "ts_status": "SYNTHESIZED_ORDER_ONLY"}
    return {"ts_utc": None, "ts_ms": None, "raw_ts": None, "ts_status": "MISSING"}


def _reject_json_constant(token: str) -> Any:
    """Strict RFC 8259 JSON parser guard rejecting NaN / Infinity / -Infinity (parity with Node JSON.parse!)."""
    raise ValueError(f"Non-RFC-8259 JSON constant: {token}")


def _parse_finite_float(token: str) -> float:
    """Reject floating-point overflow literals like `1e400` that overflow IEEE-754 binary64 to +/-Infinity (R9-P1-02)."""
    val = float(token)
    if not math.isfinite(val):
        raise ValueError(f"Non-finite JSON float overflow: {token}")
    return val


def _parse_finite_int(token: str) -> int:
    """Reject huge integers (> IEEE-754 binary64 max ~1.797e308) so Python matches Node/V8 JSON.parse & never hashes as null (R10-P1-02)."""
    digits = token[1:] if token.startswith("-") else token
    if len(digits) > 309:
        raise ValueError("JSON integer overflows IEEE-754 binary64")
    val = int(token)
    try:
        if not math.isfinite(float(val)):
            raise ValueError("JSON integer overflows IEEE-754 binary64")
    except OverflowError as exc:
        raise ValueError("JSON integer overflows IEEE-754 binary64") from exc
    return val


def iter_jsonl_bytes(
    data: bytes,
    *,
    max_line_bytes: int | None = None,
    strict_rfc8259: bool = True,
) -> tuple[list[tuple[int, int, dict[str, Any]]], str, list[int]]:
    """Parse JSONL rows from an immutable bytes snapshot with exact 1-based line numbers & byte offsets."""
    rows: list[tuple[int, int, dict[str, Any]]] = []
    corrupt_lines: list[int] = []
    last_non_empty_lineno = 0
    fh = io.BytesIO(data)
    lineno = 0
    while True:
        offset = fh.tell()
        raw = fh.readline()
        if not raw:
            break
        lineno += 1
        raw_no_lf = raw[:-1] if raw.endswith(b"\n") else raw
        if max_line_bytes is not None and len(raw_no_lf) > max_line_bytes:
            last_non_empty_lineno = lineno
            corrupt_lines.append(lineno)
            continue
        # Exact RFC 8259 JSON ASCII whitespace only (NO VT \x0b / FF \x0c — byte-for-byte parity with Node! R7-P0-04)
        stripped = raw.strip(b" \t\r\n")
        if not stripped:
            continue
        last_non_empty_lineno = lineno
        try:
            text = stripped.decode("utf-8")
            obj = (
                json.loads(text, parse_constant=_reject_json_constant, parse_float=_parse_finite_float, parse_int=_parse_finite_int)
                if strict_rfc8259
                else json.loads(text)
            )
            if isinstance(obj, dict):
                rows.append((lineno, offset, obj))
            else:
                corrupt_lines.append(lineno)
        except Exception:
            corrupt_lines.append(lineno)

    if not corrupt_lines:
        integrity = "COMPLETE"
    elif len(corrupt_lines) == 1 and corrupt_lines[0] == last_non_empty_lineno and len(rows) > 0:
        integrity = "CORRUPT_TAIL_SKIPPED"
    else:
        integrity = "PARTIAL"
    return rows, integrity, corrupt_lines


def iter_jsonl_detailed(
    path: Path,
    *,
    max_line_bytes: int | None = None,
    strict_rfc8259: bool = True,
) -> tuple[list[tuple[int, int, dict[str, Any]]], str, list[int]]:
    return iter_jsonl_bytes(path.read_bytes(), max_line_bytes=max_line_bytes, strict_rfc8259=strict_rfc8259)


def iter_jsonl_safe(path: Path) -> tuple[list[tuple[int, int, dict[str, Any]]], str]:
    rows, integrity, _ = iter_jsonl_detailed(path)
    return rows, integrity


def _sanitize_lineage(lineage: dict[str, Any] | None, stats: SanitizeStats) -> dict[str, Any] | None:
    if lineage is None:
        return None
    raw_lb = lineage.get("link_basis")
    raw_ls = lineage.get("link_strength")
    return {
        "parent_run_id": sanitize_identifier(lineage.get("parent_run_id"), stats),
        "parent_agent_id": sanitize_identifier(lineage.get("parent_agent_id"), stats),
        "child_agent_id": sanitize_identifier(lineage.get("child_agent_id"), stats),
        "dispatch_id": sanitize_identifier(lineage.get("dispatch_id"), stats),
        "link_basis": raw_lb if (isinstance(raw_lb, str) and raw_lb in _VALID_LINK_BASIS) else "UNRESOLVED",
        "link_strength": raw_ls if (isinstance(raw_ls, str) and raw_ls in _VALID_LINK_STRENGTH) else "UNRESOLVED",
    }


def build_event(
    *,
    source_id: str,
    provider: str,
    ingest_mode: str,
    integrity: str,
    record_ordinal: int,
    run_id: str,
    session_id: str,
    ev_type: str,
    payload: dict[str, Any],
    event_id: str | None = None,
    provider_version: str | None = None,
    source_sha256: str | None = None,
    project_id: str | None = None,
    agent_id: str | None = "root",
    turn_id: str | None = None,
    turn_occurrence_id: str | None = None,
    raw_ts: Any = None,
    lineage: dict[str, Any] | None = None,
    provenance: dict[str, Any] | None = None,
    epistemic_origin: str = "NATIVE_OBSERVED",
    verification_status: str = "NOT_APPLICABLE",
    line: int | None = None,
    byte_offset: int | None = None,
    verbatim_fields: list[str] | None = None,
    encrypted_payload: bool = False,
    unavailable_reason: str | None = None,
    extra_stats: SanitizeStats | None = None,
) -> dict[str, Any]:
    payload_stats = SanitizeStats()
    clean_payload = sanitize_value(payload, payload_stats)
    if not isinstance(clean_payload, dict):
        clean_payload = {}

    combined_stats = SanitizeStats()
    if extra_stats is not None:
        combined_stats.merge_from(extra_stats)
    combined_stats.merge_from(payload_stats)

    if "exit_code" in clean_payload:
        clean_payload["exit_code"] = as_strict_int(clean_payload["exit_code"])
    if "is_error" in clean_payload:
        clean_payload["is_error"] = as_strict_bool(clean_payload["is_error"])
    if "aborted" in clean_payload and ev_type != "agent_settled":
        clean_payload["aborted"] = as_strict_bool(clean_payload["aborted"])
    if "stop_reason" in clean_payload:
        clean_payload["stop_reason"] = as_clean_str(clean_payload["stop_reason"])
    for str_key in ("text", "prompt", "result_text", "dispatch_prompt"):
        if str_key in clean_payload:
            clean_payload[str_key] = as_clean_str(clean_payload[str_key])

    valid_verbatim: list[str] = []
    for k in (verbatim_fields or []):
        if not isinstance(k, str) or k not in ALLOWLISTED_VERBATIM_FIELDS:
            continue
        orig_v = payload.get(k)
        clean_v = clean_payload.get(k)
        if isinstance(orig_v, str) and isinstance(clean_v, str) and clean_v and clean_v == orig_v:
            valid_verbatim.append(k)

    if ev_type not in VALID_TYPES:
        ev_type = "unknown_event"
    if provider == "tracevista":
        epistemic_origin = "DERIVED_IMPORT"

    clean_source_id = sanitize_identifier(source_id, combined_stats, max_len=200) or f"src:e{record_ordinal}"
    clean_event_id = sanitize_identifier(event_id, combined_stats, max_len=240) or f"{clean_source_id}:e{record_ordinal}"
    clean_run_id = sanitize_identifier(run_id, combined_stats) or clean_source_id
    clean_session_id = sanitize_identifier(session_id, combined_stats) or clean_run_id
    clean_project_id = sanitize_project_id(project_id, combined_stats)
    clean_agent_id = sanitize_identifier(agent_id, combined_stats)
    clean_turn_id = sanitize_identifier(turn_id, combined_stats, max_len=96)
    clean_turn_occ = sanitize_identifier(turn_occurrence_id, combined_stats, max_len=140)
    clean_lineage = _sanitize_lineage(lineage, combined_stats)
    clean_timing = normalize_timestamp(raw_ts, combined_stats)
    clean_pv = sanitize_provider_version(provider_version, combined_stats)

    payload_digest = sha256_canonical(clean_payload)

    envelope = {
        "schema_version": SCHEMA_VERSION,
        "event_id": clean_event_id,
        "record_ordinal": record_ordinal,
        "source": {
            "source_id": clean_source_id,
            "provider": provider if provider in VALID_PROVIDERS else "unknown",
            "provider_version": clean_pv,
            "ingest_mode": ingest_mode,
            "source_sha256": source_sha256,
            "integrity": integrity if integrity in VALID_INTEGRITIES else "PARTIAL",
        },
        "identity": {
            "project_id": clean_project_id,
            "run_id": clean_run_id,
            "session_id": clean_session_id,
            "agent_id": clean_agent_id,
            "turn_id": clean_turn_id,
            "turn_occurrence_id": clean_turn_occ,
        },
        "timing": clean_timing,
        "type": ev_type,
        "lineage": clean_lineage,
        "provenance": provenance,
        "epistemic": {
            "origin": epistemic_origin,
            "verification_status": verification_status,
        },
        "privacy": {
            "redacted": combined_stats.redacted,
            "truncated": combined_stats.truncated,
            "omitted_hidden_reasoning": combined_stats.omitted_hidden_reasoning,
            "encrypted_payload": encrypted_payload,
            "unavailable_reason": unavailable_reason,
        },
        "evidence": {
            "source_id": clean_source_id,
            "line": line,
            "byte_offset": byte_offset,
            "sanitized_payload_sha256": payload_digest,
            "verbatim_fields": valid_verbatim,
        },
        "payload": clean_payload,
    }
    if len(json.dumps(envelope, ensure_ascii=False).encode("utf-8")) > MAX_EVENT_SERIALIZED_BYTES:
        compact_pl: dict[str, Any] = {"truncated_oversized_event": True}
        if ev_type == "agent_settled":
            compact_pl["aborted"] = bool(clean_payload.get("aborted", False))
        elif ev_type == "file_change":
            compact_pl["file_path"] = clean_payload.get("file_path") if isinstance(clean_payload.get("file_path"), str) and clean_payload.get("file_path") else "<redacted:path>"
            compact_pl["file_op"] = clean_payload.get("file_op") if clean_payload.get("file_op") in ("write", "edit", "delete", "rename") else "edit"
            compact_pl["file_evidence_level"] = clean_payload.get("file_evidence_level") if clean_payload.get("file_evidence_level") in ("REQUESTED", "TOOL_REPORTED_OK", "FS_OBSERVED", "VERIFIED") else "REQUESTED"
        envelope["payload"] = compact_pl
        envelope["privacy"]["truncated"] = True
        envelope["evidence"]["verbatim_fields"] = []
        envelope["evidence"]["sanitized_payload_sha256"] = sha256_canonical(compact_pl)
    return envelope


def _has_lone_surrogate(obj: Any, depth: int = 0) -> bool:
    """Whole-envelope lone UTF-16 surrogate check (parity with Node `hasInvalidSurrogate`! R6-P0-04)."""
    if depth > MAX_DEPTH + 4:
        return True
    if isinstance(obj, str):
        try:
            obj.encode("utf-8")
            return False
        except UnicodeEncodeError:
            return True
    if isinstance(obj, dict):
        return any(_has_lone_surrogate(str(k), depth + 1) or _has_lone_surrogate(v, depth + 1) for k, v in obj.items())
    if isinstance(obj, list):
        return any(_has_lone_surrogate(item, depth + 1) for item in obj)
    return False


def _find_privacy_leaks(obj: Any, path: str = "$", depth: int = 0, unwrap_layer: int = 0) -> list[str]:
    """Independent parse-first whole-event privacy guard catching nested JSON, \\uXXXX escapes, arrays/objects & deep structures (R4-P0-01)."""
    if depth > MAX_DEPTH + 4:
        return [f"unverifiable_depth:{path}"]
    leaks: list[str] = []
    if isinstance(obj, dict):
        if is_hidden_token(obj.get("type")):
            leaks.append(f"hidden_reasoning_type:{path}")
        for k, v in obj.items():
            ks = str(k)
            ks_probe = _strip_ansi_escapes(ks)
            for pat, _ in _SECRET_PATTERNS:
                if pat.search(ks_probe):
                    leaks.append(f"unredacted_secret_in_key:{path}.{ks}")
                    break
            if _PEM_BEGIN_RE.search(ks_probe) or _redact_credential_assignments(ks_probe)[1]:
                leaks.append(f"unredacted_secret_in_key:{path}.{ks}")
            if _USER_HOME_PATH_RE.search(ks_probe) or _USER_HOME_PATH_JSON_ESC_RE.search(ks_probe):
                leaks.append(f"unredacted_user_home_path_in_key:{path}.{ks}")
            if is_hidden_token(ks_probe):
                leaks.append(f"hidden_reasoning_key:{path}.{ks}")
            if is_sensitive_key(ks_probe) and (not _is_empty_sensitive_val(v)) and v != "<redacted:sensitive_field>":
                leaks.append(f"unredacted_sensitive_field:{path}.{ks}")
            leaks.extend(_find_privacy_leaks(v, f"{path}.{ks}", depth + 1, 0))
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            leaks.extend(_find_privacy_leaks(item, f"{path}[{idx}]", depth + 1, 0))
    elif isinstance(obj, str):
        probe_obj = _strip_ansi_escapes(obj)
        for pat, _ in _SECRET_PATTERNS:
            if pat.search(probe_obj):
                leaks.append(f"unredacted_secret_pattern:{path}")
                break
        if _PEM_BEGIN_RE.search(probe_obj):
            leaks.append(f"unredacted_pem_private_key:{path}")
        if _redact_credential_assignments(probe_obj)[1]:
            leaks.append(f"unredacted_credential_assignment:{path}")
        if _USER_HOME_PATH_RE.search(probe_obj) or _USER_HOME_PATH_JSON_ESC_RE.search(probe_obj):
            leaks.append(f"unredacted_user_home_path:{path}")
        # Unwrap top-level double/triple-serialized JSON strings just like sanitizer; fail closed past 4 layers! (R5-P0-01)
        s_trim = obj.strip()
        if len(s_trim) >= 2 and s_trim[0] == '"' and s_trim[-1] == '"':
            if unwrap_layer >= 4 and any(c in s_trim for c in ("{", "[", "\\", ":")):
                leaks.append(f"unverifiable_nested_json_string:{path}")
            elif len(obj) <= MAX_JSON_PROBE_LEN:
                try:
                    unwrapped = json.loads(s_trim)
                    if isinstance(unwrapped, str):
                        leaks.extend(_find_privacy_leaks(unwrapped, f"{path}<jsonstr>", depth + 1, unwrap_layer + 1))
                except Exception:
                    pass
        if "{" in obj or "[" in obj or '\\"' in obj:
            if len(obj) > MAX_JSON_PROBE_LEN:
                if '\\"' in obj or _ANY_JSON_KV_RE.search(obj) or _has_unredacted_suspect_json(obj)[0]:
                    leaks.append(f"oversized_unverified_json:{path}")
            else:
                spans = _find_balanced_json_spans(obj)
                spans_decoded = 0
                for start, end_idx in spans:
                    if spans_decoded >= 16:
                        rem = obj[start:]
                        if _has_unredacted_suspect_json(rem)[0] or _ANY_JSON_KV_RE.search(rem) or '\\"' in rem:
                            leaks.append(f"unverified_excess_json_spans:{path}")
                        break
                    try:
                        parsed = json.loads(obj[start:end_idx])
                    except Exception:
                        continue
                    if isinstance(parsed, (dict, list)):
                        spans_decoded += 1
                        leaks.extend(_find_privacy_leaks(parsed, f"{path}<json@{start}>", depth + 1, 0))
                    elif isinstance(parsed, str):
                        spans_decoded += 1
                        if unwrap_layer >= 4:
                            leaks.append(f"unverifiable_nested_json_string:{path}<json@{start}>")
                        else:
                            leaks.extend(_find_privacy_leaks(parsed, f"{path}<jsonstr@{start}>", depth + 1, unwrap_layer + 1))
        susp, _ = _has_unredacted_suspect_json(obj)
        if susp:
            leaks.append(f"unredacted_suspect_json_payload:{path}")
    return leaks


def _check_depth_and_finite(obj: Any, max_depth: int = MAX_DEPTH + 4) -> list[str]:
    """Iterative nesting-depth + finite-IEEE754 guard: prevents RecursionError and rejects NaN/Inf/1e400/10**400 identically to Node! (R9-P1-02 / R10-P1-02)"""
    errs: list[str] = []
    stack: list[tuple[Any, int]] = [(obj, 0)]
    while stack:
        cur, depth = stack.pop()
        if depth > max_depth:
            if "envelope.nesting_depth_exceeded" not in errs:
                errs.append("envelope.nesting_depth_exceeded")
            continue
        if isinstance(cur, float):
            if not math.isfinite(cur) and "envelope.non_finite_number" not in errs:
                errs.append("envelope.non_finite_number")
        elif isinstance(cur, int) and not isinstance(cur, bool):
            try:
                if not math.isfinite(float(cur)) and "envelope.non_finite_number" not in errs:
                    errs.append("envelope.non_finite_number")
            except OverflowError:
                if "envelope.non_finite_number" not in errs:
                    errs.append("envelope.non_finite_number")
        elif isinstance(cur, dict):
            for v in cur.values():
                if isinstance(v, (dict, list, float, int)) and not isinstance(v, bool):
                    stack.append((v, depth + 1))
        elif isinstance(cur, list):
            for item in cur:
                if isinstance(item, (dict, list, float, int)) and not isinstance(item, bool):
                    stack.append((item, depth + 1))
    return errs


def validate_event_envelope(ev: dict[str, Any], *, require_jsonschema: bool = False) -> list[str]:
    """Authoritative single-event validator: Draft 2020-12 + RFC 8785 JCS digest + source/verbatim bindings + privacy guard."""
    errs: list[str] = []
    if not isinstance(ev, dict):
        return ["event must be a JSON object"]
    pre_errs = _check_depth_and_finite(ev, MAX_DEPTH + 4)
    if "envelope.nesting_depth_exceeded" in pre_errs:
        return pre_errs
    errs.extend(pre_errs)

    validator = _get_draft2020_validator()
    if validator is not None:
        for e in validator.iter_errors(ev):
            loc = ".".join(str(p) for p in e.absolute_path) or "$"
            errs.append(f"draft2020:{loc}:{e.message}")
    elif require_jsonschema:
        errs.append("JSONSCHEMA_DRAFT2020_UNAVAILABLE")

    extra_top = set(ev.keys()) - _TOP_ALLOWED
    if extra_top:
        errs.append(f"unexpected top-level keys:{sorted(extra_top)}")
    if ev.get("schema_version") != SCHEMA_VERSION:
        errs.append("invalid schema_version")
    for k in ("event_id", "record_ordinal", "source", "identity", "timing", "type", "epistemic", "privacy", "evidence", "payload"):
        if k not in ev:
            errs.append(f"missing required key:{k}")

    src = ev.get("source")
    evid = ev.get("evidence")
    pl = ev.get("payload")

    if isinstance(src, dict):
        pv = src.get("provider_version")
        if pv is not None and (not isinstance(pv, str) or len(pv) > 32 or not _PROVIDER_VERSION_RE.fullmatch(pv)):
            errs.append("source.invalid_provider_version")

    if isinstance(src, dict) and isinstance(evid, dict):
        if evid.get("source_id") != src.get("source_id"):
            errs.append("evidence.source_id_mismatch_with_source")

    if isinstance(pl, dict) and isinstance(evid, dict):
        declared_sha = evid.get("sanitized_payload_sha256")
        try:
            expected_sha = sha256_canonical(pl)
            if declared_sha != expected_sha:
                errs.append("evidence.sanitized_payload_sha256_mismatch")
        except UnicodeEncodeError:
            errs.append("evidence.invalid_unicode_surrogate")
        vf = evid.get("verbatim_fields")
        if isinstance(vf, list):
            for field_name in vf:
                if not isinstance(field_name, str) or field_name not in ALLOWLISTED_VERBATIM_FIELDS:
                    errs.append(f"evidence.verbatim_field_not_allowlisted:{type(field_name).__name__ if not isinstance(field_name, str) else field_name}")
                elif not isinstance(pl.get(field_name), str) or not pl[field_name]:
                    errs.append(f"evidence.verbatim_field_missing_or_non_string:{field_name}")

    ord_int = _as_json_integer(ev.get("record_ordinal"))
    if ord_int is not None and (ord_int < 0 or ord_int >= MAX_SAFE_INT):
        errs.append("record_ordinal_exceeds_safe_int")

    ident = ev.get("identity")
    if isinstance(ident, dict):
        t_occ = ident.get("turn_occurrence_id")
        if isinstance(t_occ, str):
            m_occ = _TURN_OCC_RE.search(t_occ)
            if m_occ:
                # Reject leading zeros (`occ0000...1`) AND check length BEFORE int() to prevent Python 4,300-digit ValueError! (R7-P1-05)
                raw_digits = m_occ.group(1)
                if (len(raw_digits) > 1 and raw_digits[0] == "0") or len(raw_digits) > 16 or int(raw_digits) >= MAX_SAFE_INT:
                    errs.append("identity.turn_occurrence_id_exceeds_safe_int")

    if _has_lone_surrogate(ev):
        errs.append("envelope.invalid_unicode_surrogate")

    errs.extend(_find_privacy_leaks(ev))
    return sorted(set(errs))


def validate_event_sequence(events: list[dict[str, Any]], *, require_jsonschema: bool = True) -> list[str]:
    """Validate an in-memory event sequence for schema, digests, privacy, event_id uniqueness, and monotonic ordinals."""
    errs: list[str] = []
    seen_ids: set[str] = set()
    prev_ordinal = -1
    for idx, ev in enumerate(events):
        ev_errs = validate_event_envelope(ev, require_jsonschema=require_jsonschema)
        if ev_errs:
            errs.extend(f"idx={idx}:{e}" for e in ev_errs)
        if not isinstance(ev, dict):
            continue
        eid = ev.get("event_id")
        if isinstance(eid, str) and eid:
            if eid in seen_ids:
                errs.append(f"idx={idx}:duplicate_event_id:{eid}")
            else:
                seen_ids.add(eid)
        ord_val = _as_json_integer(ev.get("record_ordinal"))
        if ord_val is not None:
            if ord_val <= prev_ordinal:
                errs.append(f"idx={idx}:non_monotonic_record_ordinal:{ord_val}<={prev_ordinal}")
            prev_ordinal = ord_val
    return errs


def validate_jsonl_snapshot(
    events_jsonl: Path,
    *,
    allow_corrupt_tail: bool = False,
    allow_partial: bool = False,
) -> dict[str, Any]:
    """Single-read immutable snapshot validator: returns BOTH validation report AND exact validated rows (zero TOCTOU! R4-P0-03)."""
    rows, phys_integrity, corrupt_lines = iter_jsonl_detailed(
        events_jsonl,
        max_line_bytes=1024 * 1024,
        strict_rfc8259=True,
    )
    all_errs: list[dict[str, Any]] = []
    draft2020_available = True
    seen_event_ids: set[str] = set()
    prev_ordinal = -1
    declared_worst = "COMPLETE"

    if len(rows) == 0:
        all_errs.append({"line": None, "errors": ["ZERO_VALID_RECORDS"]})
        declared_worst = "PARTIAL"

    for lineno, byte_offset, ev in rows:
        line_errs = validate_event_envelope(ev, require_jsonschema=True)
        if "JSONSCHEMA_DRAFT2020_UNAVAILABLE" in line_errs:
            draft2020_available = False

        eid = ev.get("event_id") if isinstance(ev, dict) else None
        if isinstance(eid, str) and eid:
            if eid in seen_event_ids:
                line_errs.append(f"duplicate_event_id:{eid}")
            else:
                seen_event_ids.add(eid)

        ord_val = _as_json_integer(ev.get("record_ordinal")) if isinstance(ev, dict) else None
        if ord_val is not None:
            if ord_val <= prev_ordinal:
                line_errs.append(f"non_monotonic_record_ordinal:{ord_val}<={prev_ordinal}")
            prev_ordinal = ord_val

        src = ev.get("source") if isinstance(ev, dict) and isinstance(ev.get("source"), dict) else {}
        evid = ev.get("evidence") if isinstance(ev, dict) and isinstance(ev.get("evidence"), dict) else {}
        ev_int = src.get("integrity")
        if isinstance(ev_int, str) and ev_int in VALID_INTEGRITIES:
            declared_worst = worst_integrity(declared_worst, ev_int)

        if src.get("ingest_mode") == "live_extension":
            if evid.get("line") != lineno:
                line_errs.append(f"live_evidence_line_mismatch:{evid.get('line')}!={lineno}")
            if evid.get("byte_offset") != byte_offset:
                line_errs.append(f"live_evidence_byte_offset_mismatch:{evid.get('byte_offset')}!={byte_offset}")

        if line_errs:
            all_errs.append({"line": lineno, "errors": sorted(set(line_errs))})

    effective_integrity = worst_integrity(phys_integrity, declared_worst)
    if effective_integrity == "CORRUPT_TAIL_SKIPPED" and not (allow_corrupt_tail or allow_partial):
        all_errs.append({"line": corrupt_lines[-1] if corrupt_lines else None, "errors": ["INTEGRITY_DEGRADED:CORRUPT_TAIL_SKIPPED"]})
    elif effective_integrity in ("PARTIAL", "TRUNCATED") and not allow_partial:
        all_errs.append({"line": corrupt_lines[0] if corrupt_lines else None, "errors": [f"INTEGRITY_DEGRADED:{effective_integrity}"]})

    report = {
        "file": str(events_jsonl),
        "physical_integrity": phys_integrity,
        "declared_integrity": declared_worst,
        "integrity": effective_integrity,
        "corrupt_lines": corrupt_lines,
        "records": len(rows),
        "draft2020_checked": draft2020_available,
        "errors": all_errs,
        "pass": len(all_errs) == 0 and draft2020_available and len(rows) > 0,
    }
    return {"report": report, "rows": rows}


def validate_jsonl_stream(
    events_jsonl: Path,
    *,
    allow_corrupt_tail: bool = False,
    allow_partial: bool = False,
) -> dict[str, Any]:
    """Validate physical JSONL, Draft 2020-12 schema, JCS digests, monotonic ordinals, source bindings, live offsets & effective integrity."""
    return validate_jsonl_snapshot(
        events_jsonl,
        allow_corrupt_tail=allow_corrupt_tail,
        allow_partial=allow_partial,
    )["report"]
