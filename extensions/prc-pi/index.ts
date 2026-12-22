import * as crypto from "node:crypto";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { DatabaseSync } from "node:sqlite";

/**
 * Project Runtime Console (PRC) v1 — Official Opt-In Capture Extension for Pi 1.10+
 *
 * Hardened Architecture (Round 3 Tightening):
 *  - SQLite WAL (`PRC_HOME/registry.sqlite`, `BEGIN IMMEDIATE`) with strict non-blocking Pi budget
 *    (`busy_timeout=50ms`, max 2 quick retries <= 120ms total; never blocks Pi host on contention! R3-P0-04).
 *  - Atomic SQLite `stream_locks` table inside `BEGIN IMMEDIATE` (reclaims dead PIDs atomically with
 *    ZERO TOCTOU unlink race! R3-P0-03) + per-instance dispatch ownership (R3-P1-05).
 *  - Fail-closed string & embedded-JSON sanitizer (handles oversized >64KB JSON, prefixed JSON like
 *    `Output: {...}`, key-length & key-char budgets, depth cut, and 512KB serialized event cap! R3-P0-01/P1-01).
 *  - Hash-only run directory (`run_<sha256>`) and whole-envelope lineage sanitization (R3-P0-02).
 *  - Pre-truncation machine IDs (`machineSessionId`, `machineToolCallId`) shared across start/end/cleanup (R3-P1-03/04).
 *  - RFC 8785 (JCS) canonical JSON digest matching Python `canonical.py` byte-for-byte across all floats (R3-P0-09).
 *  - Strict canonical `recoverLogState`: verifies all required fields, monotonic ordinals, exact line/byte offsets,
 *    and tracks true `validRecordCount` separately from `nextOrdinal` (R3-P0-08/P1-10).
 */

export const SCHEMA_VERSION = "prc.events.v1";

const HIDDEN_REASONING_TOKENS = new Set([
  "thinking",
  "think",
  "thoughts",
  "redacted_thinking",
  "reasoning",
  "reasoning_content",
  "agent_reasoning",
  "thinkingsignature",
  "encrypted_content",
]);

const VALID_TYPES = new Set([
  "session_start", "session_resume", "session_fork", "session_reload", "session_compact",
  "session_shutdown", "user_input", "interaction_start", "turn_start", "turn_end",
  "assistant_message", "tool_start", "tool_end", "file_change", "subagent_dispatch",
  "subagent_result", "agent_settled", "import_gap", "unknown_event",
]);

const VALID_INTEGRITIES = new Set(["COMPLETE", "TRUNCATED", "CORRUPT_TAIL_SKIPPED", "PARTIAL"]);
const VALID_ORIGINS = new Set(["NATIVE_OBSERVED", "AGENT_SELF_REPORT", "DERIVED_IMPORT", "DERIVED_LOCAL"]);
const VALID_VERIF = new Set(["UNVERIFIED", "TOOL_REPORTED_OK", "INDEPENDENTLY_VERIFIED", "CONTRADICTED", "NOT_APPLICABLE"]);
const VALID_TS_STATUS = new Set(["EXACT", "SYNTHESIZED_ORDER_ONLY", "MISSING"]);
const VALID_LINK_BASIS = new Set(["NATIVE_SPAWN_ENVELOPE", "EXPLICIT_TOOL_CALL_ID", "ENV_DIR_HINT", "UNRESOLVED", "NONE"]);
const VALID_LINK_STRENGTH = new Set(["CONFIRMED", "PROVISIONAL", "UNRESOLVED", "NONE"]);
const VALID_CHANNELS = new Set(["interactive_tty", "rpc", "extension", "cli_print", "tool_output", "imported_log", "unknown"]);
const VALID_ACTORS = new Set(["human", "assistant", "tool", "system", "unknown"]);
const VALID_TRUST = new Set(["VERIFIED_HUMAN", "OBSERVED_RUNTIME", "UNTRUSTED_EXTERNAL", "INFERRED", "UNKNOWN"]);
const VALID_FILE_OPS = new Set(["write", "edit", "delete", "rename"]);
const VALID_FILE_EVID_LEVELS = new Set(["REQUESTED", "TOOL_REPORTED_OK", "FS_OBSERVED", "VERIFIED"]);
const ALLOWLISTED_VERBATIM_FIELDS = new Set(["text", "prompt", "result_text", "dispatch_prompt"]);
// Strict SemVer 2.0 core (MAJOR.MINOR.PATCH, no leading zeros, NO `+build` metadata) + TraceVista v1 (R5-P0-02 / R6-P1-06)
const PROVIDER_VERSION_RE =
  /^(?:(?:0|[1-9][0-9]{0,4})\.(?:0|[1-9][0-9]{0,4})\.(?:0|[1-9][0-9]{0,4})(?:-(?:alpha|beta|rc|dev|canary|next|pre)(?:\.(?:0|[1-9][0-9]{0,3}))?)?|v1(?:\.0)?|tracevista\.v1)$/i;

const SENSITIVE_KEY_EXACT = new Set([
  "password", "passwd", "secret", "credential", "apikey", "api_key", "accesstoken", "access_token",
  "refreshtoken", "refresh_token", "authtoken", "auth_token", "idtoken", "id_token",
  "sessiontoken", "session_token", "bearertoken", "bearer_token", "clientsecret", "client_secret",
  "privatekey", "private_key", "secretkey", "secret_key", "accesskey", "access_key",
  "signingkey", "signing_key", "encryptionkey", "encryption_key", "masterkey", "master_key",
  "authorization", "cookie", "setcookie", "set_cookie", "x_api_key",
]);
const BENIGN_TOKEN_KEYS = new Set([
  "page_token", "next_page_token", "prev_page_token", "continuation_token",
  "cancel_token", "cancellation_token", "sync_token",
]);

// Fast trigger for ESC (0x1b) or ANY 8-bit C1 control (0x80-0x9f); stripped by O(n) VT500 state machine! (R14-P0-02/03 / P1-05)
const ANSI_OR_C1_RE = /[\x1b\x80-\x9f]/;
const CLI_FLAG_STOPWORDS = new Set([
  "is", "are", "was", "were", "to", "for", "from", "with", "without", "or", "and", "in", "of",
  "the", "a", "an", "as", "by", "on", "at", "if", "not", "no", "null", "none", "true", "false",
  "undefined", "flag", "flags", "option", "options", "arg", "args", "argument", "arguments",
  "param", "parameter", "value", "values", "field", "key", "env", "var", "variable", "file",
  "path", "prompt", "required", "optional", "missing", "empty", "provided", "set", "unset",
  "used", "using", "via", "when", "where", "instead", "before", "after", "only", "must",
  "should", "will", "can", "may", "default", "defaults", "redacted", "omitted", "masked",
  "stripped", "scrubbed", "sanitized",
]);
const ANY_JSON_KV_RE = /"[^"\n]{1,128}"\s*:/;
const EXACT_PLACEHOLDER_RE = /^<(?:redacted|omitted)(?::[a-z0-9_]+)?>$/i;
const PLACEHOLDER_TOKEN_RE = /^<(?:(?:redacted|omitted)(?::[a-z0-9_]+)?|user_home)>$/i;
const EXEMPT_UNQUOTED_VALUES = new Set(["null", "none", "true", "false", "undefined"]);
const EXEMPT_AUTH_REDACTED_RE = /^(?:bearer|basic)\s+<redacted>$/i;
const TURN_OCC_RE = /:occ([0-9]+)$/;
const UNICODE_WS_RE = /[\s\ufeff]/;

/** Strict O(leading + trailing) two-pointer ASCII JSON whitespace trim (immune to V8 /^[...]+|[...]+$/g ReDoS! R9). */
function trimAsciiJsonWhitespace(s: string): string {
  let start = 0;
  let end = s.length;
  while (start < end) {
    const c = s.charCodeAt(start);
    if (c !== 0x20 && c !== 0x09 && c !== 0x0d && c !== 0x0a) break;
    start += 1;
  }
  while (end > start) {
    const c = s.charCodeAt(end - 1);
    if (c !== 0x20 && c !== 0x09 && c !== 0x0d && c !== 0x0a) break;
    end -= 1;
  }
  return start === 0 && end === s.length ? s : s.slice(start, end);
}

function trimSpaceTab(s: string): string {
  let start = 0;
  let end = s.length;
  while (start < end && (s.charCodeAt(start) === 0x20 || s.charCodeAt(start) === 0x09)) start += 1;
  while (end > start && (s.charCodeAt(end - 1) === 0x20 || s.charCodeAt(end - 1) === 0x09)) end -= 1;
  return start === 0 && end === s.length ? s : s.slice(start, end);
}

const MUTATING_FILE_TOOLS = new Set(["write", "edit"]);
const MAX_DEPTH = 16;
const MAX_NODES = 2000;
const MAX_KEY_LEN = 256;
const MAX_STRING_LEN = 8000;
const MAX_TOTAL_CHARS = 65536;
const MAX_JSON_PROBE_LEN = 65536;
const MAX_EVENT_SERIALIZED_BYTES = 512 * 1024;
const MAX_RECOVERY_LINE_BYTES = 1024 * 1024;
// Strict non-blocking SQLite budget inside Pi synchronous hooks (<= 120ms worst-case total! R3-P0-04)
const PI_SQLITE_BUSY_TIMEOUT_MS = 40;
const PI_SQLITE_MAX_RETRIES = 1;
const PI_SQLITE_WALL_BUDGET_MS = 120;

const PROCESS_ORIGIN_SYMBOL = Symbol.for("prc.process.origin.v1");
const PROCESS_STATE_SYMBOL = Symbol.for("prc.process.state.v1");

const PEM_BEGIN_RE = /-----BEGIN [A-Z0-9 ]{0,32}PRIVATE KEY-----/g;
const PEM_END_RE = /-----END [A-Z0-9 ]{0,32}PRIVATE KEY-----/g;

const SECRET_PATTERNS: Array<[RegExp, string]> = [
  [
    /(?<![A-Za-z0-9-])(sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{12,}|github_pat_[A-Za-z0-9_]{12,}|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{10,}|AIza[0-9A-Za-z_-]{35}|eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})(?![A-Za-z0-9_-])/g,
    "<redacted:credential>",
  ],
  [/\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{12,}/gi, "$1 <redacted>"],
];

const USER_HOME_PATH_RE = /(?:\/Users\/[^\s/\\"'<>]+|\/home\/[^\s/\\"'<>]+|[A-Za-z]:\\Users\\[^\s/\\"'<>]+)/g;
const CONTROL_CHARS_RE = /[\x00-\x1f\x7f]/g;

const SCHEMA_SQL = `
CREATE TABLE IF NOT EXISTS sources (
    source_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    provider_version TEXT,
    ingest_mode TEXT NOT NULL,
    project_id TEXT,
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
`;

interface ProcessOrigin {
  readonly pid: number;
  readonly isChildProcess: boolean;
  readonly inheritedParentRunId: string;
  readonly inheritedParentDir: string;
  readonly inheritedParentAgentId: string;
  readonly inheritedDispatchId: string;
}

interface ActiveDispatchContext {
  readonly dispatchId: string | null;
  readonly runId: string;
  readonly runDir: string;
  readonly agentId: string;
}

interface ProcessState {
  readonly pid: number;
  permanentlyDisabled: boolean;
  disabledReason: string | null;
  activeSubagentDispatches: Map<string, ActiveDispatchContext>;
  activeInstances: Map<string, { runId: string; runDir: string; agentId: string }>;
  activeStreamFiles: Set<string>;
}

export interface SanitizeStats {
  omittedHiddenReasoning: number;
  redacted: boolean;
  truncated: boolean;
  nodesVisited: number;
  totalChars: number;
}

function makeStats(): SanitizeStats {
  return { omittedHiddenReasoning: 0, redacted: false, truncated: false, nodesVisited: 0, totalChars: 0 };
}

function mergeStats(dst: SanitizeStats, src: SanitizeStats): void {
  dst.omittedHiddenReasoning += src.omittedHiddenReasoning;
  dst.redacted = dst.redacted || src.redacted;
  dst.truncated = dst.truncated || src.truncated;
}

function getOrCaptureProcessOrigin(): ProcessOrigin {
  const g = globalThis as Record<symbol, unknown>;
  const existing = g[PROCESS_ORIGIN_SYMBOL] as ProcessOrigin | undefined;
  if (existing && existing.pid === process.pid) return existing;
  const inheritedParentRunId = process.env.PRC_PARENT_RUN_ID || "";
  const inheritedParentDir = process.env.PRC_PARENT_RUN_DIR || "";
  const inheritedParentAgentId = process.env.PRC_PARENT_AGENT_ID || "";
  const inheritedDispatchId = process.env.PRC_PARENT_DISPATCH_ID || "";
  const inheritedFromPid = process.env.PRC_PARENT_PID || "";
  const isChildProcess = Boolean(inheritedParentDir && inheritedFromPid && inheritedFromPid !== String(process.pid));
  const origin: ProcessOrigin = Object.freeze({
    pid: process.pid,
    isChildProcess,
    inheritedParentRunId,
    inheritedParentDir,
    inheritedParentAgentId,
    inheritedDispatchId,
  });
  Object.defineProperty(g, PROCESS_ORIGIN_SYMBOL, { value: origin, writable: false, configurable: true, enumerable: false });
  return origin;
}

function getProcessState(): ProcessState {
  const g = globalThis as Record<symbol, unknown>;
  const existing = g[PROCESS_STATE_SYMBOL] as ProcessState | undefined;
  if (existing && existing.pid === process.pid) return existing;
  const state: ProcessState = {
    pid: process.pid,
    permanentlyDisabled: false,
    disabledReason: null,
    activeSubagentDispatches: new Map<string, ActiveDispatchContext>(),
    activeInstances: new Map<string, { runId: string; runDir: string; agentId: string }>(),
    activeStreamFiles: new Set<string>(),
  };
  Object.defineProperty(g, PROCESS_STATE_SYMBOL, { value: state, writable: false, configurable: true, enumerable: false });
  return state;
}

function detectPiVersion(): { version: string | null; redacted: boolean } {
  const envVer = process.env.PRC_PI_VERSION;
  if (typeof envVer === "string" && envVer.trim()) {
    // Reject internal control chars (e.g. `1.2.3\n4`) instead of stripping & fabricating `1.2.34`! (R7-P1-04)
    CONTROL_CHARS_RE.lastIndex = 0;
    if (CONTROL_CHARS_RE.test(envVer)) {
      return { version: null, redacted: true };
    }
    const clean = trimSpaceTab(envVer);
    if (clean.length <= 32 && PROVIDER_VERSION_RE.test(clean)) {
      return { version: clean, redacted: false };
    }
    return { version: null, redacted: true };
  }
  try {
    const entry = process.argv[1];
    if (entry) {
      let cur = path.dirname(fs.realpathSync(entry));
      for (let i = 0; i < 6; i++) {
        const pkgPath = path.join(cur, "package.json");
        if (fs.existsSync(pkgPath)) {
          const pkg = JSON.parse(fs.readFileSync(pkgPath, "utf-8"));
          if (pkg?.name === "@earendil-works/pi-coding-agent" && typeof pkg?.version === "string" && pkg.version.trim()) {
            const pv = pkg.version.trim();
            if (pv.length <= 32 && PROVIDER_VERSION_RE.test(pv)) {
              return { version: pv, redacted: false };
            }
          }
        }
        const parent = path.dirname(cur);
        if (parent === cur) break;
        cur = parent;
      }
    }
  } catch { /* undetectable */ }
  return { version: null, redacted: false };
}

function defaultRetentionDays(): number {
  const raw = Number(process.env.PRC_RETENTION_DAYS || "30");
  return (!Number.isInteger(raw) || raw < 1 || raw > 3650) ? 30 : raw;
}

/** Strict worst-case O(n) ECMA-48 / VT500 state machine stripping ALL 7-bit ESC & 8-bit C1 (0x80-0x9f) sequences (zero quadratic backtracking! R14-P0-02/03 / P1-05). */
function stripAnsiEscapes(s: string): string {
  if (!ANSI_OR_C1_RE.test(s)) return s;
  const n = s.length;
  const out: string[] = [];
  let chunkStart = 0;
  let i = 0;
  let hasBelOrSt = true;
  let hasSt = true;
  while (i < n) {
    const code = s.charCodeAt(i);
    if (code === 0x1b) {
      if (i > chunkStart) out.push(s.slice(chunkStart, i));
      if (i + 1 >= n) {
        i += 1;
      } else {
        const nxt = s.charCodeAt(i + 1);
        if (nxt === 0x5b) {
          let j = i + 2;
          while (j < n && s.charCodeAt(j) >= 0x30 && s.charCodeAt(j) <= 0x3f) j += 1;
          while (j < n && s.charCodeAt(j) >= 0x20 && s.charCodeAt(j) <= 0x2f) j += 1;
          if (j < n && s.charCodeAt(j) >= 0x40 && s.charCodeAt(j) <= 0x7e) j += 1;
          i = j;
        } else if (nxt === 0x5d) {
          if (hasBelOrSt) {
            let j = i + 2;
            let found = -1;
            while (j < n) {
              const c2 = s.charCodeAt(j);
              if (c2 === 0x07 || c2 === 0x9c) { found = j + 1; break; }
              if (c2 === 0x1b && j + 1 < n && s.charCodeAt(j + 1) === 0x5c) { found = j + 2; break; }
              j += 1;
            }
            if (found !== -1) i = found;
            else { hasBelOrSt = false; i += 2; }
          } else {
            i += 2;
          }
        } else if (nxt === 0x50 || nxt === 0x58 || nxt === 0x5e || nxt === 0x5f) {
          if (hasSt) {
            let j = i + 2;
            let found = -1;
            while (j < n) {
              const c2 = s.charCodeAt(j);
              if (c2 === 0x9c) { found = j + 1; break; }
              if (c2 === 0x1b && j + 1 < n && s.charCodeAt(j + 1) === 0x5c) { found = j + 2; break; }
              j += 1;
            }
            if (found !== -1) i = found;
            else { hasSt = false; i += 2; }
          } else {
            i += 2;
          }
        } else if (nxt >= 0x20 && nxt <= 0x2f) {
          let j = i + 2;
          while (j < n && s.charCodeAt(j) >= 0x20 && s.charCodeAt(j) <= 0x2f) j += 1;
          if (j < n && s.charCodeAt(j) >= 0x30 && s.charCodeAt(j) <= 0x7e) j += 1;
          i = j;
        } else if (nxt >= 0x30 && nxt <= 0x7e) {
          i += 2;
        } else {
          i += 1;
        }
      }
      chunkStart = i;
      continue;
    }
    if (code >= 0x80 && code <= 0x9f) {
      if (i > chunkStart) out.push(s.slice(chunkStart, i));
      if (code === 0x9b) {
        let j = i + 1;
        while (j < n && s.charCodeAt(j) >= 0x30 && s.charCodeAt(j) <= 0x3f) j += 1;
        while (j < n && s.charCodeAt(j) >= 0x20 && s.charCodeAt(j) <= 0x2f) j += 1;
        if (j < n && s.charCodeAt(j) >= 0x40 && s.charCodeAt(j) <= 0x7e) j += 1;
        i = j;
      } else if (code === 0x9d) {
        if (hasBelOrSt) {
          let j = i + 1;
          let found = -1;
          while (j < n) {
            const c2 = s.charCodeAt(j);
            if (c2 === 0x07 || c2 === 0x9c) { found = j + 1; break; }
            if (c2 === 0x1b && j + 1 < n && s.charCodeAt(j + 1) === 0x5c) { found = j + 2; break; }
            j += 1;
          }
          if (found !== -1) i = found;
          else { hasBelOrSt = false; i += 1; }
        } else {
          i += 1;
        }
      } else if (code === 0x90 || code === 0x98 || code === 0x9e || code === 0x9f) {
        if (hasSt) {
          let j = i + 1;
          let found = -1;
          while (j < n) {
            const c2 = s.charCodeAt(j);
            if (c2 === 0x9c) { found = j + 1; break; }
            if (c2 === 0x1b && j + 1 < n && s.charCodeAt(j + 1) === 0x5c) { found = j + 2; break; }
            j += 1;
          }
          if (found !== -1) i = found;
          else { hasSt = false; i += 1; }
        } else {
          i += 1;
        }
      } else {
        i += 1;
      }
      chunkStart = i;
      continue;
    }
    i += 1;
  }
  if (chunkStart < n) out.push(s.slice(chunkStart));
  return out.join("");
}

function isHiddenToken(token: unknown): boolean {
  return typeof token === "string" && HIDDEN_REASONING_TOKENS.has(stripAnsiEscapes(token).trim().toLowerCase());
}

function isSensitiveKey(key: string): boolean {
  const norm = stripAnsiEscapes(key).trim().toLowerCase().replace(/-/g, "_");
  if (BENIGN_TOKEN_KEYS.has(norm)) return false;
  if (SENSITIVE_KEY_EXACT.has(norm) || norm.endsWith("_token")) return true;
  for (const tok of SENSITIVE_KEY_EXACT) {
    if (norm.endsWith("_" + tok)) return true;
  }
  return false;
}

function isExemptAuthRedacted(normKey: string, tokTrim: string): boolean {
  if (!normKey.endsWith("authorization")) return false;
  let probe = tokTrim.trim();
  if (
    probe.length >= 4 &&
    ((probe.startsWith('\\"') && probe.endsWith('\\"')) || (probe.startsWith("\\'") && probe.endsWith("\\'")))
  ) {
    probe = probe.slice(2, -2).trim();
  } else if (probe.length >= 2 && (probe[0] === '"' || probe[0] === "'") && probe[probe.length - 1] === probe[0]) {
    probe = probe.slice(1, -1).trim();
  }
  return EXEMPT_AUTH_REDACTED_RE.test(probe);
}

function isCredIdentCode(code: number): boolean {
  return (code >= 97 && code <= 122) || (code >= 65 && code <= 90) || (code >= 48 && code <= 57) || code === 95 || code === 45;
}

function isCredAlnumCode(code: number): boolean {
  return (code >= 97 && code <= 122) || (code >= 65 && code <= 90) || (code >= 48 && code <= 57);
}

/** Single-pass O(n) credential key-value lexer using `isSensitiveKey` as sole SSOT (POSIX CLI `--key=val` & `--key val`, `X-Header:`, `"KEY"=`, zero ReDoS! R13-P0-01 / R14-P0-01). */
function findNextCredAssignment(
  s: string,
  start = 0
): { keyStart: number; valStart: number; normKey: string; isCliFlag: boolean } | null {
  if (start === 0 && !s.includes("=") && !s.includes(":") && !s.includes("--")) return null;
  const n = s.length;
  let i = start;
  while (i < n) {
    const ch = s[i];
    if (ch === '"' || ch === "'") {
      let qEnd = -1;
      let p = i + 1;
      const limit = Math.min(n, i + 1 + MAX_KEY_LEN);
      while (p < limit) {
        const c = s[p];
        if (c === "\r" || c === "\n") break;
        if (c === ch) {
          qEnd = p;
          break;
        }
        p += 1;
      }
      if (qEnd > i + 1) {
        let sp = qEnd + 1;
        while (sp < n && (s[sp] === " " || s[sp] === "\t")) sp += 1;
        if (sp < n && s[sp] === "=") {
          const rawK = s.slice(i + 1, qEnd).trim();
          if (rawK && isSensitiveKey(rawK)) {
            let vp = sp + 1;
            while (vp < n && (s[vp] === " " || s[vp] === "\t")) vp += 1;
            return { keyStart: i, valStart: vp, normKey: rawK.toLowerCase().replace(/-/g, "_"), isCliFlag: false };
          }
        }
      }
      i += 1;
      continue;
    }

    if (ch === "-" && (i === 0 || !isCredIdentCode(s.charCodeAt(i - 1)))) {
      let p = i;
      while (p < n && s[p] === "-" && p - i < 2) p += 1;
      const dashes = p - i;
      if (p < n && isCredAlnumCode(s.charCodeAt(p))) {
        const tokStart = p;
        while (p < n && isCredIdentCode(s.charCodeAt(p))) p += 1;
        if (p - tokStart <= MAX_KEY_LEN) {
          let sp = p;
          while (sp < n && (s[sp] === " " || s[sp] === "\t")) sp += 1;
          if (sp < n && (s[sp] === ":" || s[sp] === "=")) {
            const rawK = s.slice(tokStart, p);
            if (isSensitiveKey(rawK)) {
              let vp = sp + 1;
              while (vp < n && (s[vp] === " " || s[vp] === "\t")) vp += 1;
              return { keyStart: i, valStart: vp, normKey: rawK.toLowerCase().replace(/-/g, "_"), isCliFlag: true };
            }
          } else if (dashes === 2 && sp > p && sp < n && !"\r\n-;|&})]".includes(s[sp])) {
            const rawK = s.slice(tokStart, p);
            if (isSensitiveKey(rawK)) {
              if (s[sp] === '"' || s[sp] === "'") {
                return { keyStart: i, valStart: sp, normKey: rawK.toLowerCase().replace(/-/g, "_"), isCliFlag: true };
              }
              let ve = sp;
              while (ve < n && !" \t\r\n;|&\"'})]".includes(s[ve])) ve += 1;
              const candV = s.slice(sp, ve);
              if (
                (candV.length >= 4 && !CLI_FLAG_STOPWORDS.has(candV.toLowerCase())) ||
                EXACT_PLACEHOLDER_RE.test(candV)
              ) {
                return { keyStart: i, valStart: sp, normKey: rawK.toLowerCase().replace(/-/g, "_"), isCliFlag: true };
              }
            }
          }
        }
        i = p;
        continue;
      }
      i += 1;
      continue;
    }

    if (isCredAlnumCode(s.charCodeAt(i))) {
      const tokStart = i;
      let p = i + 1;
      while (p < n && isCredIdentCode(s.charCodeAt(p))) p += 1;
      if (p - tokStart <= MAX_KEY_LEN) {
        let sp = p;
        while (sp < n && (s[sp] === " " || s[sp] === "\t")) sp += 1;
        if (sp < n && (s[sp] === ":" || s[sp] === "=")) {
          const rawK = s.slice(tokStart, p);
          if (isSensitiveKey(rawK)) {
            let vp = sp + 1;
            while (vp < n && (s[vp] === " " || s[vp] === "\t")) vp += 1;
            return { keyStart: tokStart, valStart: vp, normKey: rawK.toLowerCase().replace(/-/g, "_"), isCliFlag: false };
          }
        }
      }
      i = p;
      continue;
    }
    i += 1;
  }
  return null;
}

/** Strict O(n) lexer+parser for `key[:=]value`: CLI flags, quoted `KEY=`, incremental container/quote state, multiline quotes, & HTTP headers (R6-P0-02 / R9-P1-03 / R13-P0-01). */
function redactCredentialAssignments(s: string): { text: string; changed: boolean } {
  const outParts: string[] = [];
  const n = s.length;
  let cursor = 0;
  let changed = false;
  let scanPos = 0;
  let enclosingBraces = 0;
  let enclosingBrackets = 0;
  let preQ: string | null = null;

  const advanceEnclosingState = (target: number) => {
    while (scanPos < target) {
      const pc = s[scanPos];
      if (pc === "\n") {
        enclosingBraces = 0;
        enclosingBrackets = 0;
        preQ = null;
        scanPos += 1;
        continue;
      }
      if (preQ !== null) {
        if (pc === "\\" && scanPos + 1 < target) {
          scanPos += 2;
          continue;
        }
        if (pc === preQ) preQ = null;
        scanPos += 1;
        continue;
      }
      if (pc === '"' || (pc === "'" && (scanPos === 0 || !isCredAlnumCode(s.charCodeAt(scanPos - 1))))) preQ = pc;
      else if (pc === "{") enclosingBraces += 1;
      else if (pc === "}" && enclosingBraces > 0) enclosingBraces -= 1;
      else if (pc === "[") enclosingBrackets += 1;
      else if (pc === "]" && enclosingBrackets > 0) enclosingBrackets -= 1;
      scanPos += 1;
    }
  };

  while (cursor < n) {
    const hit = findNextCredAssignment(s, cursor);
    if (!hit) {
      outParts.push(s.slice(cursor));
      break;
    }
    const { keyStart, valStart, normKey, isCliFlag } = hit;
    if (valStart >= n) {
      outParts.push(s.slice(cursor));
      break;
    }
    const isHeaderKey =
      normKey === "authorization" ||
      normKey === "cookie" ||
      normKey === "set_cookie" ||
      normKey.endsWith("_cookie") ||
      normKey.endsWith("_authorization");
    outParts.push(s.slice(cursor, valStart));
    const ch = s[valStart];
    if (ch === '"' || ch === "'") {
      let p = valStart + 1;
      while (p < n) {
        if (s[p] === "\\" && p + 1 < n) {
          p += 2;
          continue;
        }
        if (s[p] === ch) break;
        p += 1;
      }
      const closed = p < n && s[p] === ch;
      const inner = s.slice(valStart + 1, p);
      const valEnd = closed ? p + 1 : p;
      const innerTrim = inner.trim();
      if (
        inner === "" ||
        EXEMPT_UNQUOTED_VALUES.has(innerTrim.toLowerCase()) ||
        EXACT_PLACEHOLDER_RE.test(innerTrim) ||
        isExemptAuthRedacted(normKey, innerTrim)
      ) {
        outParts.push(s.slice(valStart, valEnd));
      } else {
        changed = true;
        outParts.push(closed ? `${ch}<redacted:credential>${ch}` : "<redacted:credential>");
      }
      cursor = valEnd;
    } else if (isHeaderKey) {
      advanceEnclosingState(keyStart);
      let p = valStart;
      let inQ: string | null = null;
      let nestedBraces = 0;
      let nestedBrackets = 0;
      while (p < n) {
        const c = s[p];
        if (c === "\r" || c === "\n") break;
        if (inQ !== null) {
          if (c === "\\" && p + 1 < n && s[p + 1] !== "\r" && s[p + 1] !== "\n") {
            p += 2;
            continue;
          }
          if (c === inQ) inQ = null;
          p += 1;
          continue;
        }
        if (preQ !== null) {
          if (c === "\\" && p + 1 < n && s[p + 1] !== "\r" && s[p + 1] !== "\n") {
            p += 2;
            continue;
          }
          if (c === preQ) break;
        }
        if (c === '"' || c === "'") {
          inQ = c;
          p += 1;
          continue;
        }
        if (c === "{") {
          nestedBraces += 1;
        } else if (c === "}") {
          if (nestedBraces > 0) nestedBraces -= 1;
          else if (enclosingBraces > 0) break;
        } else if (c === "[") {
          nestedBrackets += 1;
        } else if (c === "]") {
          if (nestedBrackets > 0) nestedBrackets -= 1;
          else if (enclosingBrackets > 0) break;
        }
        p += 1;
      }
      const tok = s.slice(valStart, p);
      const tokTrim = tok.trim();
      if (
        tokTrim === "" ||
        EXEMPT_UNQUOTED_VALUES.has(tokTrim.toLowerCase()) ||
        EXACT_PLACEHOLDER_RE.test(tokTrim) ||
        isExemptAuthRedacted(normKey, tokTrim)
      ) {
        outParts.push(tok);
      } else {
        changed = true;
        outParts.push("<redacted:credential>");
      }
      scanPos = p;
      cursor = p;
    } else if (isCliFlag) {
      advanceEnclosingState(keyStart);
      let p = valStart;
      while (p < n) {
        const c = s[p];
        if (" \t\r\n;|&\"'".includes(c)) break;
        if (c === "}" && enclosingBraces > 0) break;
        if (c === "]" && enclosingBrackets > 0) break;
        p += 1;
      }
      const tok = s.slice(valStart, p);
      if (tok === "" || EXEMPT_UNQUOTED_VALUES.has(tok.toLowerCase()) || EXACT_PLACEHOLDER_RE.test(tok)) {
        outParts.push(tok);
      } else {
        changed = true;
        outParts.push("<redacted:credential>");
      }
      scanPos = p;
      cursor = p;
    } else {
      let p = valStart;
      while (p < n && !" \t\r\n,;)]}\"'".includes(s[p])) p += 1;
      const tok = s.slice(valStart, p);
      if (tok === "" || EXEMPT_UNQUOTED_VALUES.has(tok.toLowerCase()) || EXACT_PLACEHOLDER_RE.test(tok)) {
        outParts.push(tok);
      } else {
        changed = true;
        outParts.push("<redacted:credential>");
      }
      cursor = p;
    }
  }
  return { text: changed ? outParts.join("") : s, changed };
}

function redactPemBlocks(s: string): { text: string; changed: boolean } {
  if (!s.includes("PRIVATE KEY-----")) return { text: s, changed: false };
  const outParts: string[] = [];
  let cursor = 0;
  let changed = false;
  while (cursor < s.length) {
    PEM_BEGIN_RE.lastIndex = cursor;
    const mb = PEM_BEGIN_RE.exec(s);
    if (!mb) {
      outParts.push(s.slice(cursor));
      break;
    }
    changed = true;
    outParts.push(s.slice(cursor, mb.index));
    outParts.push("<redacted:pem>");
    PEM_END_RE.lastIndex = mb.index + mb[0].length;
    const me = PEM_END_RE.exec(s);
    if (!me) break;
    cursor = me.index + me[0].length;
  }
  return { text: changed ? outParts.join("") : s, changed };
}

function hasPemBegin(s: string): boolean {
  if (!s.includes("PRIVATE KEY-----")) return false;
  PEM_BEGIN_RE.lastIndex = 0;
  return PEM_BEGIN_RE.test(s);
}

function redactString(val: string, stats: SanitizeStats): string {
  let work = val;
  if (ANSI_OR_C1_RE.test(val)) {
    const plain = stripAnsiEscapes(val);
    if (plain !== val) {
      let plainHasSecret = hasPemBegin(plain) || redactCredentialAssignments(plain).changed;
      if (!plainHasSecret) {
        for (const [pat] of SECRET_PATTERNS) {
          pat.lastIndex = 0;
          if (pat.test(plain)) {
            plainHasSecret = true;
            break;
          }
        }
      }
      if (plainHasSecret) {
        work = plain;
        stats.redacted = true;
      }
    }
  }
  const pem = redactPemBlocks(work);
  let s = pem.text;
  if (pem.changed) stats.redacted = true;
  for (const [pat, repl] of SECRET_PATTERNS) {
    pat.lastIndex = 0;
    const next = s.replace(pat, repl);
    if (next !== s) {
      stats.redacted = true;
      s = next;
    }
  }
  const cred = redactCredentialAssignments(s);
  if (cred.changed) {
    stats.redacted = true;
    s = cred.text;
  }
  return s;
}

function makeStableId(prefix: string, core: string, suffix = "", maxLen = 160): string {
  const safeCore = typeof (core as any).toWellFormed === "function" ? (core as any).toWellFormed() : core;
  const full = `${prefix}${safeCore}${suffix}`;
  if (full.length <= maxLen) return full;
  const digest = crypto.createHash("sha256").update(`${prefix}|${safeCore}|${suffix}`).digest("hex").slice(0, 16);
  const avail = maxLen - prefix.length - suffix.length - digest.length - 1;
  if (avail >= 8) {
    const cut = placeholderSafeCut(safeCore, avail);
    if (cut > 0) return `${prefix}${safeCore.slice(0, cut)}_${digest}${suffix}`;
  }
  return sliceUnicodeSafe(`${prefix}${digest}${suffix}`, maxLen);
}

/** RFC 8785 (JCS) canonical JSON matching Python canonical_json_str byte-for-byte (R3-P0-09). */
export function canonicalJsonStringify(val: unknown): string {
  if (val === null || val === undefined) return "null";
  if (typeof val === "number") {
    if (!Number.isFinite(val)) return "null";
    if (Object.is(val, -0) || val === 0) return "0";
    return JSON.stringify(val);
  }
  if (typeof val !== "object") return JSON.stringify(val);
  if (Array.isArray(val)) {
    return "[" + val.map((item) => (item === undefined ? "null" : canonicalJsonStringify(item))).join(",") + "]";
  }
  const obj = val as Record<string, unknown>;
  // JS default Array.prototype.sort() orders strings by UTF-16 code units — exact RFC 8785 JCS order!
  const keys = Object.keys(obj).filter((k) => obj[k] !== undefined).sort();
  return "{" + keys.map((k) => `${JSON.stringify(k)}:${canonicalJsonStringify(obj[k])}`).join(",") + "}";
}

/** Unicode-scalar-safe string slice: NEVER splits a UTF-16 surrogate pair! (R4-P1-07) */
function sliceUnicodeSafe(s: string, maxUnits: number): string {
  const wf = typeof (s as any).toWellFormed === "function" ? (s as any).toWellFormed() : s;
  if (maxUnits <= 0) return "";
  if (wf.length <= maxUnits) return wf;
  let end = maxUnits;
  const code = wf.charCodeAt(end - 1);
  if (code >= 0xd800 && code <= 0xdbff) {
    end -= 1;
  }
  return wf.slice(0, Math.max(0, end));
}

function decodeUnicodeEscapesForCheck(s: string): string {
  if (!s.includes("\\u")) return s;
  return s.replace(/\\u([0-9a-fA-F]{4})/g, (_m, hex) => {
    const code = parseInt(hex, 16);
    if (code >= 0xd800 && code <= 0xdfff) return "\ufffd";
    return String.fromCharCode(code);
  });
}

/** Single-pass exact JSON string-escape decoder: preserves `\\\\t` -> `\\t` across layers! (R7-P0-01) */
function unescapeOneJsonLayer(s: string): string {
  if (!s.includes("\\")) return s;
  const out: string[] = [];
  let i = 0;
  const n = s.length;
  while (i < n) {
    const ch = s[i];
    if (ch === "\\" && i + 1 < n) {
      const nxt = s[i + 1];
      if (nxt === "\\") { out.push("\\"); i += 2; continue; }
      if (nxt === '"') { out.push('"'); i += 2; continue; }
      if (nxt === "t" || nxt === "n" || nxt === "r" || nxt === "f" || nxt === "b") { out.push(" "); i += 2; continue; }
      if (nxt === "/") { out.push("/"); i += 2; continue; }
      if (nxt === "u" && i + 6 <= n) {
        const hx = s.slice(i + 2, i + 6);
        if (/^[0-9a-fA-F]{4}$/.test(hx)) {
          const code = parseInt(hx, 16);
          out.push(code >= 0xd800 && code <= 0xdfff ? "\ufffd" : String.fromCharCode(code));
          i += 6;
          continue;
        }
      }
    }
    out.push(ch);
    i += 1;
  }
  return out.join("");
}

function isSuspectWs(ch: string): boolean {
  return UNICODE_WS_RE.test(ch);
}

/** Strict worst-case O(n) DFA checking quoted (`"k":`/`'k':`) AND unquoted JS/util.inspect (`{ type: 'reasoning' }`) keys (R6-P0-01 / R10-P0-01 / R11-P0-02). */
function scanSuspectJsonKeysLinear(cand: string): { suspect: boolean; hasHidden: boolean } {
  if (!cand.includes(":")) return { suspect: false, hasHidden: false };
  const n = cand.length;
  let prevQuote = -1;
  let prevQuoteCh = "";
  let lastQuote = -1;
  let lastQuoteCh = "";
  let prevFirstNonWs = -1;
  let prevLastNonWs = -1;
  let curFirstNonWs = -1;
  let curLastNonWs = -1;
  let onlyWsAfterLastQuote = false;
  let unqStart = -1;
  let unqEnd = -1;
  let unqPrevCh = "";
  let unqPrevNonWs = "";
  let unqOnlyWsAfter = false;
  let lastNonWsCh = "";

  const isIdentCode = (code: number): boolean =>
    (code >= 97 && code <= 122) || (code >= 65 && code <= 90) || (code >= 48 && code <= 57) || code === 95 || code === 45;

  const isCleanSensitiveVal = (vStart: number): boolean =>
    cand.startsWith('"<redacted:sensitive_field>"', vStart) ||
    cand.startsWith("'<redacted:sensitive_field>'", vStart) ||
    cand.startsWith('"<redacted:credential>"', vStart) ||
    cand.startsWith("'<redacted:credential>'", vStart) ||
    cand.startsWith("<redacted:credential>", vStart) ||
    cand.startsWith('"<redacted>"', vStart) ||
    cand.startsWith("'<redacted>'", vStart) ||
    cand.startsWith('""', vStart) ||
    cand.startsWith("''", vStart) ||
    cand.startsWith("[]", vStart) ||
    cand.startsWith("{}", vStart) ||
    (cand.startsWith("null", vStart) && (vStart + 4 === n || ' ,}\r\n]"\''.includes(cand[vStart + 4]))) ||
    (cand.startsWith("None", vStart) && (vStart + 4 === n || ' ,}\r\n]"\''.includes(cand[vStart + 4]))) ||
    (cand.startsWith("false", vStart) && (vStart + 5 === n || ' ,}\r\n]"\''.includes(cand[vStart + 5]))) ||
    (cand.startsWith("False", vStart) && (vStart + 5 === n || ' ,}\r\n]"\''.includes(cand[vStart + 5])));

  for (let k = 0; k < n; k++) {
    const ch = cand[k];
    if (ch === '"' || ch === "'") {
      prevQuote = lastQuote;
      prevQuoteCh = lastQuoteCh;
      prevFirstNonWs = curFirstNonWs;
      prevLastNonWs = curLastNonWs;
      lastQuote = k;
      lastQuoteCh = ch;
      curFirstNonWs = -1;
      curLastNonWs = -1;
      onlyWsAfterLastQuote = true;
      unqStart = -1;
      unqEnd = -1;
      unqOnlyWsAfter = false;
      lastNonWsCh = ch;
      continue;
    }
    if (ch === ":") {
      let keyNorm: string | null = null;
      let isQuotedKey = false;
      if (
        onlyWsAfterLastQuote &&
        prevQuote >= 0 &&
        prevQuoteCh === lastQuoteCh &&
        prevFirstNonWs >= 0 &&
        (prevLastNonWs - prevFirstNonWs + 1) <= MAX_KEY_LEN
      ) {
        keyNorm = cand.slice(prevFirstNonWs, prevLastNonWs + 1).toLowerCase().replace(/-/g, "_");
        isQuotedKey = true;
      } else if (
        unqStart >= 0 &&
        (unqEnd - unqStart + 1) <= MAX_KEY_LEN &&
        (unqPrevCh === "" || isSuspectWs(unqPrevCh) || "{,;[(".includes(unqPrevCh))
      ) {
        keyNorm = cand.slice(unqStart, unqEnd + 1).toLowerCase().replace(/-/g, "_");
      }

      if (keyNorm && (keyNorm === "type" || HIDDEN_REASONING_TOKENS.has(keyNorm) || isSensitiveKey(keyNorm))) {
        let vStart = k + 1;
        while (vStart < n && isSuspectWs(cand[vStart])) {
          vStart += 1;
        }
        if (keyNorm === "type") {
          if (vStart < n && (cand[vStart] === '"' || cand[vStart] === "'")) {
            const vq = cand[vStart];
            let p = vStart + 1;
            while (p < n && isSuspectWs(cand[p])) p += 1;
            const tokStart = p;
            while (p < n && cand[p] !== vq && !isSuspectWs(cand[p]) && (p - tokStart) <= 64) {
              p += 1;
            }
            const tokEnd = p;
            while (p < n && isSuspectWs(cand[p])) p += 1;
            if (p < n && cand[p] === vq && tokEnd > tokStart) {
              const valTok = cand.slice(tokStart, tokEnd).toLowerCase();
              if (HIDDEN_REASONING_TOKENS.has(valTok)) return { suspect: true, hasHidden: true };
            }
          }
        } else if (HIDDEN_REASONING_TOKENS.has(keyNorm)) {
          const structCtx =
            isQuotedKey ||
            unqPrevNonWs === "" ||
            "{,; [".includes(unqPrevNonWs) ||
            (vStart < n && (cand[vStart] === '"' || cand[vStart] === "'" || cand[vStart] === "{" || cand[vStart] === "["));
          if (
            structCtx &&
            !cand.startsWith('"<omitted:hidden_reasoning>"', vStart) &&
            !cand.startsWith("'<omitted:hidden_reasoning>'", vStart)
          ) {
            return { suspect: true, hasHidden: true };
          }
        } else {
          const structCtx =
            isQuotedKey ||
            ("{,;".includes(unqPrevNonWs) &&
              unqPrevNonWs !== "" &&
              vStart < n &&
              (cand[vStart] === '"' || cand[vStart] === "'" || cand[vStart] === "{" || cand[vStart] === "["));
          if (structCtx && !isCleanSensitiveVal(vStart)) return { suspect: true, hasHidden: false };
        }
      }
      onlyWsAfterLastQuote = false;
      if (curFirstNonWs === -1) curFirstNonWs = k;
      curLastNonWs = k;
      unqStart = -1;
      unqEnd = -1;
      unqOnlyWsAfter = false;
      lastNonWsCh = ch;
      continue;
    }
    if (isSuspectWs(ch)) {
      if (unqStart >= 0) unqOnlyWsAfter = true;
      continue;
    }
    onlyWsAfterLastQuote = false;
    if (curFirstNonWs === -1) curFirstNonWs = k;
    curLastNonWs = k;
    if (isIdentCode(cand.charCodeAt(k))) {
      if (unqStart === -1 || unqOnlyWsAfter) {
        unqStart = k;
        unqEnd = k;
        unqPrevCh = k > 0 ? cand[k - 1] : "";
        unqPrevNonWs = lastNonWsCh;
        unqOnlyWsAfter = false;
      } else {
        unqEnd = k;
      }
    } else {
      unqStart = -1;
      unqEnd = -1;
      unqOnlyWsAfter = false;
    }
    lastNonWsCh = ch;
  }
  return { suspect: false, hasHidden: false };
}

function inspectSuspectUnparseableJson(s: string): { suspect: boolean; hasHidden: boolean } {
  const probe = stripAnsiEscapes(s);
  const first = scanSuspectJsonKeysLinear(probe);
  if (first.suspect) return first;
  let cur = probe;
  let exhausted = false;
  for (let i = 0; i < 24; i++) {
    if (!cur.includes("\\")) break;
    const nxt = unescapeOneJsonLayer(cur);
    if (nxt === cur) break;
    cur = stripAnsiEscapes(nxt);
    const step = scanSuspectJsonKeysLinear(cur);
    if (step.suspect) return step;
    if (redactCredentialAssignments(cur).changed || hasPemBegin(cur)) {
      return { suspect: true, hasHidden: false };
    }
    for (const [pat] of SECRET_PATTERNS) {
      pat.lastIndex = 0;
      if (pat.test(cur)) return { suspect: true, hasHidden: false };
    }
    if (i === 23 && cur.includes("\\")) {
      exhausted = true;
    }
  }
  if (cur.includes('\\"') || /\\u[0-9a-fA-F]{4}/.test(cur) || (exhausted && (cur.includes('"') || cur.includes(":")))) {
    return { suspect: true, hasHidden: false };
  }
  return { suspect: false, hasHidden: false };
}

function isCompletePlaceholder(s: string): boolean {
  return PLACEHOLDER_TOKEN_RE.test(s);
}

function isPlaceholderInnerChar(code: number): boolean {
  return (
    (code >= 48 && code <= 57) || // 0-9
    (code >= 65 && code <= 90) || // A-Z
    (code >= 97 && code <= 122) || // a-z
    code === 95 || // _
    code === 58 // :
  );
}

/** Ensure truncation cut NEVER splits ANY-length `<redacted:...>` / `<omitted:...>` or leaves a dangling `key=` prefix (R6-P1-02 / R7-P1-01). */
function placeholderSafeCut(s: string, keep: number): number {
  let end = Math.max(0, Math.min(keep, s.length));
  if (end > 0 && end < s.length) {
    const code = s.charCodeAt(end - 1);
    if (code >= 0xd800 && code <= 0xdbff) end -= 1;
    let lt = -1;
    for (let p = end - 1; p >= 0; p--) {
      const ch = s[p];
      if (ch === "<") {
        lt = p;
        break;
      }
      if (ch === ">" || !isPlaceholderInnerChar(s.charCodeAt(p))) break;
    }
    if (lt !== -1) {
      for (let q = end; q < s.length; q++) {
        const ch = s[q];
        if (ch === ">") {
          if (PLACEHOLDER_TOKEN_RE.test(s.slice(lt, q + 1))) end = lt;
          break;
        }
        if (!isPlaceholderInnerChar(s.charCodeAt(q))) break;
      }
    }
    const tailBase = Math.max(0, end - 96);
    const tailProbe = s.slice(tailBase, end);
    let tPos = 0;
    while (tPos < tailProbe.length) {
      const thit = findNextCredAssignment(tailProbe, tPos);
      if (!thit) break;
      const rest = tailProbe.slice(thit.valStart);
      if (rest === "" || rest === '"' || rest === "'") {
        end = tailBase + thit.keyStart;
        break;
      }
      tPos = Math.max(thit.valStart, thit.keyStart + 1);
    }
  }
  return Math.max(0, end);
}

/** Strict worst-case O(n) stack-based scanner returning maximal disjoint closed `{...}` / `[...]` & escaped-string spans (R5-P1-07). */
function findBalancedJsonSpans(s: string): Array<[number, number]> {
  const spans: Array<[number, number]> = [];
  const openStack: Array<[string, number]> = [];
  let inStr = false;
  let escaped = false;
  let strStart = -1;
  let strHasEscapedQuote = false;
  for (let i = 0; i < s.length; i++) {
    const ch = s[i];
    if (inStr) {
      if (escaped) {
        if (ch === '"' || ch === "u" || ch === "\\") strHasEscapedQuote = true;
        escaped = false;
      } else if (ch === "\\") {
        escaped = true;
      } else if (ch === '"') {
        inStr = false;
        if (openStack.length === 0 && strHasEscapedQuote && (i + 1 - strStart) >= 4) {
          spans.push([strStart, i + 1]);
        }
        strStart = -1;
        strHasEscapedQuote = false;
      }
      continue;
    }
    if (ch === '"') {
      inStr = true;
      strStart = i;
      strHasEscapedQuote = false;
    } else if (ch === "{") {
      openStack.push(["}", i]);
    } else if (ch === "[") {
      openStack.push(["]", i]);
    } else if (ch === "}" || ch === "]") {
      if (openStack.length > 0 && openStack[openStack.length - 1][0] === ch) {
        const [, start] = openStack.pop()!;
        while (spans.length > 0 && spans[spans.length - 1][0] >= start) {
          spans.pop();
        }
        spans.push([start, i + 1]);
      } else {
        openStack.length = 0;
      }
    }
  }
  return spans;
}

/** Strict O(n) parse-first recursive structural sanitizer supporting multi-layer JSON-string unwrapping (R5-P0-01 / R5-P1-07). */
function sanitizeEmbeddedJsonAndSuspectStr(s: string, stats: SanitizeStats, depth: number, unwrapLayer = 0): string {
  // Unwrap top-level double/triple-serialized JSON strings (`JSON.stringify(JSON.stringify({...}))`) up to 4 layers;
  // FAIL CLOSED if still JSON-encoded beyond layer 4!
  const trimmed = s.trim();
  if (trimmed.length >= 2 && trimmed[0] === '"' && trimmed[trimmed.length - 1] === '"') {
    if (unwrapLayer >= 4) {
      if (trimmed.includes("{") || trimmed.includes("[") || trimmed.includes("\\") || trimmed.includes(":")) {
        stats.redacted = true;
        stats.truncated = true;
        return "<omitted:unverified_suspect_structured_payload>";
      }
    } else if (s.length > MAX_JSON_PROBE_LEN) {
      if (s.includes('\\"') || ANY_JSON_KV_RE.test(s)) {
        stats.redacted = true;
        stats.truncated = true;
        return "<omitted:oversized_suspect_structured_payload>";
      }
      const chk = inspectSuspectUnparseableJson(s);
      if (chk.suspect) {
        if (chk.hasHidden) stats.omittedHiddenReasoning += 1;
        stats.redacted = true;
        stats.truncated = true;
        return "<omitted:oversized_suspect_structured_payload>";
      }
    } else {
      let inner: unknown = null;
      try {
        inner = JSON.parse(trimmed);
      } catch {
        inner = null;
      }
      if (typeof inner === "string") {
        const innerStats = makeStats();
        let cleanedInner = sanitizeEmbeddedJsonAndSuspectStr(inner, innerStats, depth + 1, unwrapLayer + 1);
        cleanedInner = redactString(cleanedInner, innerStats);
        if (innerStats.truncated) {
          mergeStats(stats, innerStats);
          stats.redacted = true;
          return "<omitted:unverified_suspect_structured_payload>";
        }
        if (innerStats.omittedHiddenReasoning > 0 || innerStats.redacted || cleanedInner !== inner) {
          mergeStats(stats, innerStats);
          return JSON.stringify(cleanedInner);
        }
        return s;
      }
    }
  }

  if (!s.includes("{") && !s.includes("[") && !s.includes('\\"')) {
    const chk = inspectSuspectUnparseableJson(s);
    if (chk.suspect) {
      if (chk.hasHidden) stats.omittedHiddenReasoning += 1;
      stats.redacted = true;
      return "<omitted:unverified_suspect_structured_payload>";
    }
    return s;
  }

  if (s.length > MAX_JSON_PROBE_LEN || depth >= MAX_DEPTH - 2) {
    const chk0 = scanSuspectJsonKeysLinear(s);
    if (chk0.suspect) {
      if (chk0.hasHidden) stats.omittedHiddenReasoning += 1;
      stats.redacted = true;
      stats.truncated = true;
      return "<omitted:oversized_suspect_structured_payload>";
    }
    if (ANY_JSON_KV_RE.test(s) || s.includes('\\"')) {
      stats.redacted = true;
      stats.truncated = true;
      return "<omitted:oversized_suspect_structured_payload>";
    }
    const chk = inspectSuspectUnparseableJson(s);
    if (chk.suspect) {
      if (chk.hasHidden) stats.omittedHiddenReasoning += 1;
      stats.redacted = true;
      stats.truncated = true;
      return "<omitted:oversized_suspect_structured_payload>";
    }
    return s;
  }

  const spans = findBalancedJsonSpans(s);
  const outParts: string[] = [];
  let pos = 0;
  let changed = false;
  let spansDecoded = 0;
  for (const [start, endIdx] of spans) {
    if (start < pos) continue;
    if (start > pos) outParts.push(s.slice(pos, start));
    if (spansDecoded >= 16) {
      const rem = s.slice(start);
      const chk = inspectSuspectUnparseableJson(rem);
      if (chk.suspect || ANY_JSON_KV_RE.test(rem) || rem.includes('\\"')) {
        if (chk.hasHidden) stats.omittedHiddenReasoning += 1;
        stats.redacted = true;
        stats.truncated = true;
        return "<omitted:unverified_suspect_structured_payload>";
      }
      outParts.push(rem);
      pos = s.length;
      break;
    }
    const seg = s.slice(start, endIdx);
    let parsed: unknown;
    try {
      parsed = JSON.parse(seg);
    } catch {
      outParts.push(seg);
      pos = endIdx;
      continue;
    }
    if (parsed && typeof parsed === "object") {
      spansDecoded += 1;
      const probe = makeStats();
      const cleaned = sanitizeValue(parsed, probe, depth + 1);
      if (probe.truncated) {
        stats.omittedHiddenReasoning += probe.omittedHiddenReasoning;
        stats.redacted = true;
        stats.truncated = true;
        return "<omitted:unverified_suspect_structured_payload>";
      }
      if (probe.omittedHiddenReasoning > 0 || probe.redacted) {
        mergeStats(stats, probe);
        outParts.push(cleaned === undefined ? "" : canonicalJsonStringify(cleaned));
        changed = true;
      } else {
        outParts.push(seg);
      }
      pos = endIdx;
    } else if (typeof parsed === "string" && unwrapLayer < 4) {
      spansDecoded += 1;
      const probe = makeStats();
      let cleanedInner = sanitizeEmbeddedJsonAndSuspectStr(parsed, probe, depth + 1, unwrapLayer + 1);
      cleanedInner = redactString(cleanedInner, probe);
      if (probe.truncated) {
        mergeStats(stats, probe);
        stats.redacted = true;
        return "<omitted:unverified_suspect_structured_payload>";
      }
      if (probe.omittedHiddenReasoning > 0 || probe.redacted || cleanedInner !== parsed) {
        mergeStats(stats, probe);
        outParts.push(JSON.stringify(cleanedInner));
        changed = true;
      } else {
        outParts.push(seg);
      }
      pos = endIdx;
    } else {
      outParts.push(seg);
      pos = endIdx;
    }
  }
  if (pos < s.length) outParts.push(s.slice(pos));

  const rebuilt = changed ? outParts.join("") : s;
  const finalChk = inspectSuspectUnparseableJson(rebuilt);
  if (finalChk.suspect) {
    if (finalChk.hasHidden) stats.omittedHiddenReasoning += 1;
    stats.redacted = true;
    return "<omitted:unverified_suspect_structured_payload>";
  }
  return rebuilt;
}

/** Emit ONLY a complete placeholder strictly within MAX_TOTAL_CHARS; NEVER slice `<redacted:sensitive_field>` to `<re`! (R5-P1-03) */
function consumeCompletePlaceholder(ph: string, stats: SanitizeStats): string | undefined {
  const remaining = MAX_TOTAL_CHARS - stats.totalChars;
  if (remaining < ph.length) {
    stats.truncated = true;
    return undefined;
  }
  stats.totalChars += ph.length;
  return ph;
}

function sanitizeIdentifier(val: unknown, stats: SanitizeStats, maxLen = 160): string | null {
  if (typeof val !== "string") return null;
  const ansiClean = stripAnsiEscapes(val);
  if (ansiClean !== val) stats.redacted = true;
  let s = ansiClean.replace(CONTROL_CHARS_RE, "").trim();
  if (!s) return null;
  s = sanitizeEmbeddedJsonAndSuspectStr(s, stats, 0);
  s = redactString(s, stats);
  USER_HOME_PATH_RE.lastIndex = 0;
  if (USER_HOME_PATH_RE.test(s)) {
    stats.redacted = true;
    USER_HOME_PATH_RE.lastIndex = 0;
    s = s.replace(USER_HOME_PATH_RE, "<user_home>");
  }
  if (s.length > maxLen) {
    stats.truncated = true;
    s = makeStableId("", s, "", maxLen);
  }
  return s || null;
}

function sanitizeMachineKey(raw: unknown, prefix = "", maxLen = 160, outStats?: SanitizeStats): string | null {
  if (typeof raw !== "string" || raw.length === 0) return null;
  const stats = makeStats();
  const clean = sanitizeIdentifier(raw, stats, maxLen);
  if (outStats) mergeStats(outStats, stats);
  if (!clean) return null;
  // If raw had control chars, redaction, or truncation, append raw hash so distinct raw IDs NEVER collide! (R3-P1-03/04)
  if (clean !== raw) {
    const h = crypto.createHash("sha256").update(raw).digest("hex").slice(0, 12);
    return makeStableId(prefix, clean, `_${h}`, maxLen);
  }
  return prefix ? makeStableId(prefix, clean, "", maxLen) : clean;
}

function sanitizeProjectId(val: unknown, stats: SanitizeStats): string | null {
  if (typeof val !== "string") return null;
  const ansiClean = stripAnsiEscapes(val);
  if (ansiClean !== val) stats.redacted = true;
  let raw = ansiClean.replace(CONTROL_CHARS_RE, "").trim();
  if (!raw) return null;
  if (raw.includes("/") || raw.includes("\\")) {
    const parts = raw.split(/[/\\]+/).filter((p) => p && p !== "." && p !== "..");
    raw = parts.length > 0 ? parts[parts.length - 1] : "";
  }
  if (!raw || raw === "." || raw === "..") return null;
  let s = redactString(sanitizeEmbeddedJsonAndSuspectStr(raw, stats, 0), stats);
  USER_HOME_PATH_RE.lastIndex = 0;
  if (USER_HOME_PATH_RE.test(s)) {
    stats.redacted = true;
    USER_HOME_PATH_RE.lastIndex = 0;
    s = s.replace(USER_HOME_PATH_RE, "<user_home>");
  }
  if (s.length > 128) {
    stats.truncated = true;
    const cut = placeholderSafeCut(s, 128);
    s = cut > 0 ? s.slice(0, cut) : makeStableId("proj_", s, "", 128);
  }
  return s || null;
}

export function sanitizeValue(val: unknown, stats: SanitizeStats, depth = 0): unknown {
  if (stats.nodesVisited >= MAX_NODES) {
    stats.truncated = true;
    return consumeCompletePlaceholder("[max_nodes_truncated]", stats);
  }
  stats.nodesVisited += 1;
  if (depth >= MAX_DEPTH) {
    stats.truncated = true;
    return consumeCompletePlaceholder("[max_depth_truncated]", stats);
  }

  if (val === null || val === undefined) return val;
  if (typeof val === "boolean") return val;
  if (typeof val === "number") return Number.isFinite(val) ? val : null;
  if (typeof val === "string") {
    const wf = typeof (val as any).toWellFormed === "function" ? (val as any).toWellFormed() : val;
    if (wf !== val) stats.redacted = true;
    let s = sanitizeEmbeddedJsonAndSuspectStr(wf, stats, depth);
    s = redactString(s, stats);
    if (s.length > MAX_STRING_LEN) {
      stats.truncated = true;
      if (isCompletePlaceholder(s)) {
        return consumeCompletePlaceholder("<omitted:truncated_structured_payload>", stats);
      }
      const suf = `...[truncated ${s.length - MAX_STRING_LEN}]`;
      const keep = placeholderSafeCut(s, Math.max(0, MAX_STRING_LEN - suf.length));
      s = s.slice(0, keep) + suf;
      if (inspectSuspectUnparseableJson(s).suspect || redactCredentialAssignments(s).changed) {
        s = "<omitted:truncated_structured_payload>";
      }
    }
    const remaining = MAX_TOTAL_CHARS - stats.totalChars;
    if (remaining <= 0) {
      stats.truncated = true;
      return undefined;
    }
    if (s.length > remaining) {
      stats.truncated = true;
      if (isCompletePlaceholder(s)) {
        return undefined;
      }
      const suf = "...[budget_truncated]";
      if (remaining >= suf.length) {
        const keep = placeholderSafeCut(s, remaining - suf.length);
        s = s.slice(0, keep) + suf;
        if (inspectSuspectUnparseableJson(s).suspect || redactCredentialAssignments(s).changed) {
          return consumeCompletePlaceholder("<omitted:truncated_structured_payload>", stats);
        }
      } else {
        return undefined;
      }
    }
    stats.totalChars += s.length;
    return s;
  }
  if (typeof val !== "object") return undefined;

  if (Array.isArray(val)) {
    const out: unknown[] = [];
    for (const item of val) {
      if (stats.nodesVisited >= MAX_NODES || stats.totalChars >= MAX_TOTAL_CHARS) {
        stats.truncated = true;
        break;
      }
      if (item && typeof item === "object" && !Array.isArray(item)) {
        if (isHiddenToken((item as Record<string, unknown>).type)) {
          stats.nodesVisited += 1;
          stats.omittedHiddenReasoning += 1;
          continue;
        }
      }
      const cleaned = sanitizeValue(item, stats, depth + 1);
      if (cleaned !== undefined) out.push(cleaned);
    }
    return out;
  }

  const rec = val as Record<string, unknown>;
  if (isHiddenToken(rec.type)) {
    stats.omittedHiddenReasoning += 1;
    return undefined;
  }
  const clean: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(rec)) {
    if (stats.nodesVisited >= MAX_NODES || stats.totalChars >= MAX_TOTAL_CHARS) {
      stats.truncated = true;
      break;
    }
    if (isHiddenToken(k)) {
      stats.nodesVisited += 1;
      if (v !== undefined && v !== null && v !== "") stats.omittedHiddenReasoning += 1;
      continue;
    }
    let cleanKey = redactString(sanitizeEmbeddedJsonAndSuspectStr(k, stats, depth + 1), stats);
    if (cleanKey.length > MAX_KEY_LEN) {
      stats.truncated = true;
      cleanKey = makeStableId("", cleanKey, "", MAX_KEY_LEN);
    }
    if (isSensitiveKey(k)) {
      stats.nodesVisited += 1;
      const isEmptyContainer = (Array.isArray(v) && v.length === 0) || (v && typeof v === "object" && !Array.isArray(v) && Object.keys(v as object).length === 0);
      if (v !== undefined && v !== null && v !== "" && v !== false && !isEmptyContainer) {
        stats.redacted = true;
        const ph = "<redacted:sensitive_field>";
        // Emit ONLY complete placeholder + key if both fit; otherwise omit sensitive key & mark truncated! (R5-P1-03)
        if (stats.totalChars + cleanKey.length + ph.length > MAX_TOTAL_CHARS) {
          stats.truncated = true;
          continue;
        }
        stats.totalChars += cleanKey.length + ph.length;
        clean[cleanKey] = ph;
      } else {
        if (stats.totalChars + cleanKey.length > MAX_TOTAL_CHARS) {
          stats.truncated = true;
          break;
        }
        stats.totalChars += cleanKey.length;
        clean[cleanKey] = v;
      }
      continue;
    }
    if (stats.totalChars + cleanKey.length > MAX_TOTAL_CHARS) {
      stats.truncated = true;
      break;
    }
    stats.totalChars += cleanKey.length;
    const sv = sanitizeValue(v, stats, depth + 1);
    if (sv !== undefined) clean[cleanKey] = sv;
  }
  return clean;
}

function sanitizeLineageObj(lineage: Record<string, unknown> | null, stats: SanitizeStats): Record<string, unknown> | null {
  if (!lineage) return null;
  return {
    parent_run_id: sanitizeIdentifier(lineage.parent_run_id, stats),
    parent_agent_id: sanitizeIdentifier(lineage.parent_agent_id, stats),
    child_agent_id: sanitizeIdentifier(lineage.child_agent_id, stats),
    dispatch_id: sanitizeIdentifier(lineage.dispatch_id, stats),
    link_basis: lineage.link_basis,
    link_strength: lineage.link_strength,
  };
}

function sanitizeFieldString(raw: unknown, stats: SanitizeStats): { value: string | null; verbatimEligible: boolean } {
  if (typeof raw !== "string" || raw.length === 0) return { value: null, verbatimEligible: false };
  const local = makeStats();
  const clean = sanitizeValue(raw, local);
  mergeStats(stats, local);
  if (typeof clean !== "string" || clean.length === 0) return { value: null, verbatimEligible: false };
  const unmodified = clean === raw && !local.redacted && !local.truncated && local.omittedHiddenReasoning === 0;
  return { value: clean, verbatimEligible: unmodified };
}

function extractTextSegments(
  rawContent: unknown,
  cleanContent: unknown,
  stats: SanitizeStats
): { text: string; segments: string[]; verbatimEligible: boolean } {
  if (typeof rawContent === "string" && typeof cleanContent === "string") {
    const unmodified = cleanContent === rawContent && !stats.redacted && !stats.truncated && stats.omittedHiddenReasoning === 0;
    return { text: cleanContent, segments: cleanContent ? [cleanContent] : [], verbatimEligible: Boolean(cleanContent) && unmodified };
  }
  if (!Array.isArray(cleanContent)) return { text: "", segments: [], verbatimEligible: false };
  const segments: string[] = [];
  for (const item of cleanContent) {
    if (!item || typeof item !== "object") continue;
    const obj = item as Record<string, unknown>;
    if (obj.type === "text" && typeof obj.text === "string" && obj.text.length > 0) segments.push(obj.text);
  }
  const rawTexts: string[] = Array.isArray(rawContent)
    ? rawContent
        .filter((it) => it && typeof it === "object" && (it as Record<string, unknown>).type === "text" && typeof (it as Record<string, unknown>).text === "string" && ((it as Record<string, unknown>).text as string).length > 0)
        .map((it) => (it as Record<string, unknown>).text as string)
    : [];
  const text = segments.join("\n");
  const unmodified =
    segments.length === 1 &&
    rawTexts.length === 1 &&
    segments[0] === rawTexts[0] &&
    text.length > 0 &&
    !stats.redacted &&
    !stats.truncated &&
    stats.omittedHiddenReasoning === 0;
  return { text, segments, verbatimEligible: unmodified };
}

function hashOnlyRunDirName(rawUntruncatedId: string): string {
  // Hash-only directory name: NEVER leaks raw credential-bearing session IDs into filesystem paths! (R3-P0-02)
  const hash = crypto.createHash("sha256").update(rawUntruncatedId).digest("hex").slice(0, 24);
  return `run_${hash}`;
}

function assertNoSymlinkSubtree(rootDir: string, targetPath: string): string {
  const rootAbs = path.resolve(rootDir);
  if (fs.existsSync(rootAbs) && fs.lstatSync(rootAbs).isSymbolicLink()) {
    throw new Error("Refusing symlink PRC storage root");
  }
  const rootReal = fs.existsSync(rootAbs) ? fs.realpathSync(rootAbs) : rootAbs;
  const targetAbs = path.resolve(targetPath);
  let baseForWalk = rootAbs;
  let rel = path.relative(rootAbs, targetAbs);
  if (rel.startsWith("..") || path.isAbsolute(rel)) {
    rel = path.relative(rootReal, targetAbs);
    baseForWalk = rootReal;
  }
  if (!rel || rel.startsWith("..") || path.isAbsolute(rel)) {
    throw new Error("Target escapes PRC storage root");
  }
  let cur = baseForWalk;
  for (const seg of rel.split(path.sep)) {
    if (!seg || seg === ".") continue;
    cur = path.join(cur, seg);
    if (fs.existsSync(cur)) {
      const lst = fs.lstatSync(cur);
      if (lst.isSymbolicLink()) throw new Error(`Refusing symlink in PRC storage path: ${seg}`);
      const curReal = fs.realpathSync(cur);
      const realRel = path.relative(rootReal, curReal);
      if (!realRel || realRel.startsWith("..") || path.isAbsolute(realRel)) {
        throw new Error(`Resolved path escapes PRC storage root: ${seg}`);
      }
    }
  }
  return targetAbs;
}

function isTrustedExistingParentDir(runsRoot: string, candidateParentDir: string): boolean {
  try {
    if (!candidateParentDir || !fs.existsSync(runsRoot) || !fs.existsSync(candidateParentDir)) return false;
    const runsReal = fs.realpathSync(runsRoot);
    const candAbs = path.resolve(candidateParentDir);
    assertNoSymlinkSubtree(runsRoot, candAbs);
    const candReal = fs.realpathSync(candAbs);
    const rel = path.relative(runsReal, candReal);
    return Boolean(rel) && !rel.startsWith("..") && !path.isAbsolute(rel) && fs.lstatSync(candAbs).isDirectory();
  } catch {
    return false;
  }
}

export function writeAllSync(
  fd: number,
  buf: Buffer,
  writer: (fd: number, buffer: Buffer, offset: number, length: number) => number = fs.writeSync
): void {
  let offset = 0;
  while (offset < buf.byteLength) {
    const written = writer(fd, buf, offset, buf.byteLength - offset);
    if (typeof written !== "number" || written <= 0) {
      throw new Error(`short_write: wrote ${written} bytes at offset ${offset}/${buf.byteLength}`);
    }
    offset += written;
  }
}

const TOP_ALLOWED_KEYS = new Set([
  "schema_version", "event_id", "record_ordinal", "source", "identity",
  "timing", "type", "lineage", "provenance", "epistemic", "privacy", "evidence", "payload",
]);
const SOURCE_ALLOWED_KEYS = new Set(["source_id", "provider", "provider_version", "ingest_mode", "source_sha256", "integrity"]);
const IDENTITY_ALLOWED_KEYS = new Set(["project_id", "run_id", "session_id", "agent_id", "turn_id", "turn_occurrence_id"]);
const TIMING_ALLOWED_KEYS = new Set(["ts_utc", "ts_ms", "raw_ts", "ts_status"]);
const LINEAGE_ALLOWED_KEYS = new Set(["parent_run_id", "parent_agent_id", "child_agent_id", "dispatch_id", "link_basis", "link_strength"]);
const PROVENANCE_ALLOWED_KEYS = new Set(["channel", "actor", "trust_level", "is_machine_relay", "relay_reason"]);
const EPISTEMIC_ALLOWED_KEYS = new Set(["origin", "verification_status"]);
const PRIVACY_ALLOWED_KEYS = new Set(["redacted", "truncated", "omitted_hidden_reasoning", "encrypted_payload", "unavailable_reason"]);
const EVIDENCE_ALLOWED_KEYS = new Set(["source_id", "line", "byte_offset", "sanitized_payload_sha256", "verbatim_fields"]);

function hasOnlyKeys(obj: Record<string, unknown>, allowed: Set<string>): boolean {
  for (const k of Object.keys(obj)) {
    if (!allowed.has(k)) return false;
  }
  return true;
}

function isStrOrNull(v: unknown): boolean {
  return v === null || typeof v === "string";
}

const VALID_DISPATCH_STATUS = new Set(["PLAINTEXT", "PROVIDER_ENCRYPTED", "UNAVAILABLE"]);

function hasInvalidSurrogate(obj: unknown, depth = 0): boolean {
  if (depth > MAX_DEPTH + 4) return true;
  if (typeof obj === "string") {
    return typeof (obj as any).isWellFormed === "function" ? !(obj as any).isWellFormed() : false;
  }
  if (Array.isArray(obj)) {
    for (const item of obj) {
      if (hasInvalidSurrogate(item, depth + 1)) return true;
    }
    return false;
  }
  if (obj && typeof obj === "object") {
    for (const [k, v] of Object.entries(obj as Record<string, unknown>)) {
      if (typeof (k as any).isWellFormed === "function" && !(k as any).isWellFormed()) return true;
      if (hasInvalidSurrogate(v, depth + 1)) return true;
    }
  }
  return false;
}

/** Independent parse-first whole-event privacy leak detector mirroring Python `_find_privacy_leaks` (R5-P0-01/02/04). */
function hasEnvelopePrivacyLeak(obj: unknown, depth = 0, unwrapLayer = 0): boolean {
  if (depth > MAX_DEPTH + 4) return true;
  if (typeof obj === "string") {
    const probeObj = stripAnsiEscapes(obj);
    for (const [pat] of SECRET_PATTERNS) {
      pat.lastIndex = 0;
      if (pat.test(probeObj)) return true;
    }
    if (hasPemBegin(probeObj) || redactCredentialAssignments(probeObj).changed) return true;
    const trimmed = obj.trim();
    if (trimmed.length >= 2 && trimmed[0] === '"' && trimmed[trimmed.length - 1] === '"') {
      if (unwrapLayer >= 4 && (trimmed.includes("{") || trimmed.includes("[") || trimmed.includes("\\") || trimmed.includes(":"))) {
        return true;
      }
      if (obj.length <= MAX_JSON_PROBE_LEN) {
        try {
          const inner = JSON.parse(trimmed);
          if (typeof inner === "string" && hasEnvelopePrivacyLeak(inner, depth + 1, unwrapLayer + 1)) return true;
        } catch { /* ignore */ }
      }
    }
    if (obj.includes("{") || obj.includes("[") || obj.includes('\\"')) {
      if (obj.length > MAX_JSON_PROBE_LEN) {
        if (obj.includes('\\"') || ANY_JSON_KV_RE.test(obj) || inspectSuspectUnparseableJson(obj).suspect) return true;
      } else {
        const spans = findBalancedJsonSpans(obj);
        for (let i = 0; i < spans.length; i++) {
          if (i >= 16) {
            const rem = obj.slice(spans[i][0]);
            if (inspectSuspectUnparseableJson(rem).suspect || ANY_JSON_KV_RE.test(rem) || rem.includes('\\"')) return true;
            break;
          }
          const [st, en] = spans[i];
          try {
            const parsed = JSON.parse(obj.slice(st, en));
            if (parsed && typeof parsed === "object" && hasEnvelopePrivacyLeak(parsed, depth + 1, 0)) return true;
            if (typeof parsed === "string") {
              if (unwrapLayer >= 4) return true;
              if (hasEnvelopePrivacyLeak(parsed, depth + 1, unwrapLayer + 1)) return true;
            }
          } catch { /* ignore */ }
        }
      }
    }
    if (inspectSuspectUnparseableJson(obj).suspect) return true;
    return false;
  }
  if (Array.isArray(obj)) {
    for (const item of obj) {
      if (hasEnvelopePrivacyLeak(item, depth + 1, 0)) return true;
    }
    return false;
  }
  if (obj && typeof obj === "object") {
    const rec = obj as Record<string, unknown>;
    if (isHiddenToken(rec.type)) return true;
    for (const [k, v] of Object.entries(rec)) {
      const kProbe = stripAnsiEscapes(k);
      for (const [pat] of SECRET_PATTERNS) {
        pat.lastIndex = 0;
        if (pat.test(kProbe)) return true;
      }
      if (hasPemBegin(kProbe) || redactCredentialAssignments(kProbe).changed) return true;
      if (isHiddenToken(kProbe)) return true;
      if (isSensitiveKey(kProbe)) {
        const emptyC = (Array.isArray(v) && v.length === 0) || (v && typeof v === "object" && !Array.isArray(v) && Object.keys(v as object).length === 0);
        if (v !== null && v !== undefined && v !== "" && v !== false && !emptyC && v !== "<redacted:sensitive_field>") {
          return true;
        }
      }
      if (hasEnvelopePrivacyLeak(v, depth + 1, 0)) return true;
    }
  }
  return false;
}

function exceedsMaxDepthOrNonFinite(obj: unknown, maxDepth = MAX_DEPTH + 4): boolean {
  const stack: Array<[unknown, number]> = [[obj, 0]];
  while (stack.length > 0) {
    const [cur, depth] = stack.pop()!;
    if (depth > maxDepth) return true;
    if (typeof cur === "number" && !Number.isFinite(cur)) return true;
    if (Array.isArray(cur)) {
      for (const item of cur) {
        if ((item && typeof item === "object") || typeof item === "number") stack.push([item, depth + 1]);
      }
    } else if (cur && typeof cur === "object") {
      for (const v of Object.values(cur as Record<string, unknown>)) {
        if ((v && typeof v === "object") || typeof v === "number") stack.push([v, depth + 1]);
      }
    }
  }
  return false;
}

/** Full Draft 2020-12 schema + allOf + JCS SHA-256 + privacy parity check for Pi recovery (R5-P0-04). */
function isStrictCanonicalRecord(
  parsed: any,
  expectedLine: number,
  expectedByteOffset: number,
  prevOrdinal: number,
  seenEventIds: Set<string>
): boolean {
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return false;
  if (exceedsMaxDepthOrNonFinite(parsed, MAX_DEPTH + 4)) return false;
  if (!hasOnlyKeys(parsed, TOP_ALLOWED_KEYS)) return false;
  if (parsed.schema_version !== SCHEMA_VERSION) return false;
  if (typeof parsed.event_id !== "string" || !parsed.event_id || seenEventIds.has(parsed.event_id)) return false;
  if (typeof parsed.record_ordinal !== "number" || !Number.isSafeInteger(parsed.record_ordinal) || parsed.record_ordinal < 0 || parsed.record_ordinal >= Number.MAX_SAFE_INTEGER || parsed.record_ordinal <= prevOrdinal) return false;
  if (typeof parsed.type !== "string" || !VALID_TYPES.has(parsed.type)) return false;

  const src = parsed.source;
  const ident = parsed.identity;
  const timing = parsed.timing;
  const epi = parsed.epistemic;
  const priv = parsed.privacy;
  const evid = parsed.evidence;
  const pl = parsed.payload;

  // source (additionalProperties: false, required: source_id, provider, ingest_mode, integrity)
  if (!src || typeof src !== "object" || Array.isArray(src) || !hasOnlyKeys(src, SOURCE_ALLOWED_KEYS)) return false;
  if (typeof src.source_id !== "string" || !src.source_id) return false;
  if (src.provider !== "pi" || src.ingest_mode !== "live_extension") return false;
  if (typeof src.integrity !== "string" || !VALID_INTEGRITIES.has(src.integrity)) return false;
  if (src.provider_version !== null && src.provider_version !== undefined) {
    if (typeof src.provider_version !== "string" || src.provider_version.length > 32 || !PROVIDER_VERSION_RE.test(src.provider_version)) return false;
  }
  if (src.source_sha256 !== null && src.source_sha256 !== undefined && typeof src.source_sha256 !== "string") return false;

  // identity (additionalProperties: false, required: project_id, run_id, session_id, agent_id, turn_occurrence_id)
  if (!ident || typeof ident !== "object" || Array.isArray(ident) || !hasOnlyKeys(ident, IDENTITY_ALLOWED_KEYS)) return false;
  for (const reqK of ["project_id", "run_id", "session_id", "agent_id", "turn_occurrence_id"]) {
    if (!(reqK in ident)) return false;
  }
  if (!isStrOrNull(ident.project_id) || typeof ident.run_id !== "string" || !ident.run_id || typeof ident.session_id !== "string" || !ident.session_id) return false;
  if (!isStrOrNull(ident.agent_id) || !isStrOrNull(ident.turn_occurrence_id)) return false;
  if (typeof ident.turn_occurrence_id === "string") {
    const mOcc = TURN_OCC_RE.exec(ident.turn_occurrence_id);
    if (mOcc) {
      const rawDigits = mOcc[1];
      if ((rawDigits.length > 1 && rawDigits[0] === "0") || rawDigits.length > 16) return false;
      const occNum = Number(rawDigits);
      if (!Number.isSafeInteger(occNum) || occNum >= Number.MAX_SAFE_INTEGER) return false;
    }
  }
  if ("turn_id" in ident && !isStrOrNull(ident.turn_id)) return false;

  // timing (additionalProperties: false, required: ts_utc, ts_ms, raw_ts, ts_status)
  if (!timing || typeof timing !== "object" || Array.isArray(timing) || !hasOnlyKeys(timing, TIMING_ALLOWED_KEYS)) return false;
  for (const reqK of ["ts_utc", "ts_ms", "raw_ts", "ts_status"]) {
    if (!(reqK in timing)) return false;
  }
  if (!isStrOrNull(timing.ts_utc)) return false;
  if (timing.ts_ms !== null && (typeof timing.ts_ms !== "number" || !Number.isInteger(timing.ts_ms))) return false;
  if (timing.raw_ts !== null && typeof timing.raw_ts !== "string" && (typeof timing.raw_ts !== "number" || !Number.isFinite(timing.raw_ts))) return false;
  if (typeof timing.ts_status !== "string" || !VALID_TS_STATUS.has(timing.ts_status)) return false;

  // lineage (nullable object)
  if (parsed.lineage !== null && parsed.lineage !== undefined) {
    const lin = parsed.lineage;
    if (typeof lin !== "object" || Array.isArray(lin) || !hasOnlyKeys(lin, LINEAGE_ALLOWED_KEYS)) return false;
    for (const reqK of ["parent_run_id", "parent_agent_id", "child_agent_id", "dispatch_id", "link_basis", "link_strength"]) {
      if (!(reqK in lin)) return false;
    }
    if (!isStrOrNull(lin.parent_run_id) || !isStrOrNull(lin.parent_agent_id) || !isStrOrNull(lin.child_agent_id) || !isStrOrNull(lin.dispatch_id)) return false;
    if (!VALID_LINK_BASIS.has(lin.link_basis) || !VALID_LINK_STRENGTH.has(lin.link_strength)) return false;
    if (lin.link_basis === "ENV_DIR_HINT" && lin.link_strength !== "PROVISIONAL" && lin.link_strength !== "UNRESOLVED") return false;
  }

  // provenance (nullable object + allOf rules)
  if (parsed.provenance !== null && parsed.provenance !== undefined) {
    const prov = parsed.provenance;
    if (typeof prov !== "object" || Array.isArray(prov) || !hasOnlyKeys(prov, PROVENANCE_ALLOWED_KEYS)) return false;
    for (const reqK of ["channel", "actor", "trust_level", "is_machine_relay"]) {
      if (!(reqK in prov)) return false;
    }
    if (!VALID_CHANNELS.has(prov.channel) || !VALID_ACTORS.has(prov.actor) || !VALID_TRUST.has(prov.trust_level) || typeof prov.is_machine_relay !== "boolean") return false;
    if ("relay_reason" in prov && !isStrOrNull(prov.relay_reason)) return false;
    if (prov.channel === "cli_print" && prov.trust_level === "VERIFIED_HUMAN") return false;
    if (prov.trust_level === "VERIFIED_HUMAN" && (prov.actor !== "human" || prov.channel !== "interactive_tty" || prov.is_machine_relay !== false)) return false;
  }

  // epistemic
  if (!epi || typeof epi !== "object" || Array.isArray(epi) || !hasOnlyKeys(epi, EPISTEMIC_ALLOWED_KEYS)) return false;
  if (!VALID_ORIGINS.has(epi.origin) || !VALID_VERIF.has(epi.verification_status)) return false;

  // privacy (required: redacted, truncated, omitted_hidden_reasoning, encrypted_payload, unavailable_reason)
  if (!priv || typeof priv !== "object" || Array.isArray(priv) || !hasOnlyKeys(priv, PRIVACY_ALLOWED_KEYS)) return false;
  for (const reqK of ["redacted", "truncated", "omitted_hidden_reasoning", "encrypted_payload", "unavailable_reason"]) {
    if (!(reqK in priv)) return false;
  }
  if (typeof priv.redacted !== "boolean" || typeof priv.truncated !== "boolean" || typeof priv.encrypted_payload !== "boolean") return false;
  if (typeof priv.omitted_hidden_reasoning !== "number" || !Number.isInteger(priv.omitted_hidden_reasoning) || priv.omitted_hidden_reasoning < 0) return false;
  if (!isStrOrNull(priv.unavailable_reason)) return false;

  // evidence
  if (!evid || typeof evid !== "object" || Array.isArray(evid) || !hasOnlyKeys(evid, EVIDENCE_ALLOWED_KEYS)) return false;
  if (evid.source_id !== src.source_id || evid.line !== expectedLine || evid.byte_offset !== expectedByteOffset) return false;
  if (typeof evid.sanitized_payload_sha256 !== "string" || !/^[0-9a-f]{64}$/.test(evid.sanitized_payload_sha256)) return false;
  if (!Array.isArray(evid.verbatim_fields)) return false;

  // payload + typed property checks + JCS SHA-256 + verbatim_fields + allOf event rules
  if (!pl || typeof pl !== "object" || Array.isArray(pl)) return false;
  for (const k of ["text", "prompt", "tool_call_id", "parent_tool_call_id", "tool_name", "result_text", "file_path", "dispatch_prompt", "stop_reason"]) {
    if (k in pl && !isStrOrNull(pl[k])) return false;
  }
  for (const k of ["is_error", "aborted"]) {
    if (k in pl && pl[k] !== null && typeof pl[k] !== "boolean") return false;
  }
  if ("exit_code" in pl && pl.exit_code !== null && (typeof pl.exit_code !== "number" || !Number.isInteger(pl.exit_code))) return false;
  if ("duration_ms" in pl && pl.duration_ms !== null && (typeof pl.duration_ms !== "number" || !Number.isFinite(pl.duration_ms))) return false;
  if ("file_op" in pl && pl.file_op !== null && (typeof pl.file_op !== "string" || !VALID_FILE_OPS.has(pl.file_op))) return false;
  if ("file_evidence_level" in pl && pl.file_evidence_level !== null && (typeof pl.file_evidence_level !== "string" || !VALID_FILE_EVID_LEVELS.has(pl.file_evidence_level))) return false;
  if ("dispatch_status" in pl && pl.dispatch_status !== null && (typeof pl.dispatch_status !== "string" || !VALID_DISPATCH_STATUS.has(pl.dispatch_status))) return false;

  const expectedSha = crypto.createHash("sha256").update(canonicalJsonStringify(pl)).digest("hex");
  if (evid.sanitized_payload_sha256 !== expectedSha) return false;
  for (const vf of evid.verbatim_fields) {
    if (typeof vf !== "string" || !ALLOWLISTED_VERBATIM_FIELDS.has(vf)) return false;
    if (typeof pl[vf] !== "string" || !pl[vf]) return false;
  }
  if (parsed.type === "agent_settled" && typeof pl.aborted !== "boolean") return false;
  if (parsed.type === "file_change") {
    if (typeof pl.file_path !== "string" || !pl.file_path) return false;
    if (typeof pl.file_op !== "string" || !VALID_FILE_OPS.has(pl.file_op)) return false;
    if (typeof pl.file_evidence_level !== "string" || !VALID_FILE_EVID_LEVELS.has(pl.file_evidence_level)) return false;
  }

  // Reject lone UTF-16 surrogates (parity with Python `evidence.invalid_unicode_surrogate`) & any privacy leak! (R5-P0-04)
  if (hasInvalidSurrogate(parsed)) return false;
  if (hasEnvelopePrivacyLeak(parsed)) return false;
  return true;
}

function isNonHiddenDict(val: unknown): val is Record<string, unknown> {
  return Boolean(val && typeof val === "object" && !Array.isArray(val) && !isHiddenToken((val as Record<string, unknown>).type));
}

/** Strip hidden-reasoning blocks/keys WITHOUT char/node truncation and ZERO raw leak past ANY depth! (R8-P0-01 / R9) */
function stripHiddenOnly(val: unknown, depth = 0, ancestors: Set<object> = new Set()): unknown {
  if (val === null || val === undefined || typeof val !== "object") return val;
  if (ancestors.has(val as object)) return "<omitted:circular>";
  // Deterministic constant sentinel past depth 128 guarantees hidden content at ANY depth NEVER alters dispatch_spec_sha256!
  if (depth > 128) return "<omitted:max_depth>";
  ancestors.add(val as object);
  try {
    if (Array.isArray(val)) {
      const out: unknown[] = [];
      for (const item of val) {
        if (item && typeof item === "object" && !Array.isArray(item) && isHiddenToken((item as Record<string, unknown>).type)) {
          continue;
        }
        const sv = stripHiddenOnly(item, depth + 1, ancestors);
        if (sv !== undefined) out.push(sv);
      }
      return out;
    }
    const rec = val as Record<string, unknown>;
    if (isHiddenToken(rec.type)) return undefined;
    const out: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(rec)) {
      if (isHiddenToken(k)) continue;
      const sv = stripHiddenOnly(v, depth + 1, ancestors);
      if (sv !== undefined) out[k] = sv;
    }
    return out;
  } finally {
    ancestors.delete(val as object);
  }
}

function recoverLogState(filePath: string): {
  nextOrdinal: number;
  validRecordCount: number;
  physicalLines: number;
  bytes: number;
  needsLeadingNewline: boolean;
  hadCorruptLines: boolean;
  hadUnreadableLines: boolean;
  maxTurnOcc: number;
  turnActive: boolean;
  activeTurnId: string | null;
  activeTurnOccId: string | null;
  seenEventIds: Set<string>;
  occupiedTurnOccIds: Set<string>;
} {
  if (!fs.existsSync(filePath)) {
    return { nextOrdinal: 0, validRecordCount: 0, physicalLines: 0, bytes: 0, needsLeadingNewline: false, hadCorruptLines: false, hadUnreadableLines: false, maxTurnOcc: 0, turnActive: false, activeTurnId: null, activeTurnOccId: null, seenEventIds: new Set<string>(), occupiedTurnOccIds: new Set<string>() };
  }
  const lst = fs.lstatSync(filePath);
  if (lst.isSymbolicLink() || !lst.isFile()) throw new Error("Refusing non-regular or symlinked events.jsonl");
  if (lst.size === 0) {
    return { nextOrdinal: 0, validRecordCount: 0, physicalLines: 0, bytes: 0, needsLeadingNewline: false, hadCorruptLines: false, hadUnreadableLines: false, maxTurnOcc: 0, turnActive: false, activeTurnId: null, activeTurnOccId: null, seenEventIds: new Set<string>(), occupiedTurnOccIds: new Set<string>() };
  }

  const openFlags = fs.constants.O_RDONLY | (fs.constants.O_NOFOLLOW ?? 0);
  const rfd = fs.openSync(filePath, openFlags);
  // Strict UTF-8 with ignoreBOM:true (preserves UTF-8 BOM so JSON.parse rejects it) + ASCII JSON trim matching Python! (R7-P0-04)
  const strictUtf8 = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true });
  const chunkBuf = Buffer.allocUnsafe(65536);
  let leftover = Buffer.alloc(0);
  let lineOversized = false;
  let physicalLines = 0;
  let lineStartOffset = 0;
  let lastByte = 0x0a;
  let prevOrdinal = -1;
  let validRecordCount = 0;
  let hadCorruptLines = false;
  let hadUnreadableLines = false;
  let maxTurnOcc = 0;
  let turnActive = false;
  let activeTurnId: string | null = null;
  let activeTurnOccId: string | null = null;
  const validSeenEventIds = new Set<string>();
  const occupiedEventIds = new Set<string>();
  const occupiedTurnOccIds = new Set<string>();

  const inspectRawLine = (lineBuf: Buffer, startOff: number, lineNo: number, oversized: boolean) => {
    if (oversized) {
      hadCorruptLines = true;
      hadUnreadableLines = true;
      return;
    }
    let text: string;
    try {
      text = trimAsciiJsonWhitespace(strictUtf8.decode(lineBuf));
    } catch {
      hadCorruptLines = true;
      hadUnreadableLines = true;
      return;
    }
    if (!text) return;
    try {
      const parsed = JSON.parse(text);
      // Record physical ID & turn_occurrence occupancy EVEN for corrupt/invalid records so appended events NEVER collide! (R7-P0-04 / R7-P1-05)
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        if (typeof parsed.event_id === "string" && parsed.event_id) {
          occupiedEventIds.add(parsed.event_id);
        }
        const rawOcc = parsed.identity?.turn_occurrence_id;
        if (typeof rawOcc === "string" && rawOcc) {
          occupiedTurnOccIds.add(rawOcc);
        }
      }
      if (!isStrictCanonicalRecord(parsed, lineNo, startOff, prevOrdinal, validSeenEventIds)) {
        hadCorruptLines = true;
        return;
      }
      validSeenEventIds.add(parsed.event_id);
      validRecordCount += 1;
      prevOrdinal = parsed.record_ordinal;
      if (typeof parsed.source.integrity === "string" && parsed.source.integrity !== "COMPLETE") {
        hadCorruptLines = true;
      }
      const occ = parsed.identity?.turn_occurrence_id;
      if (typeof occ === "string") {
        const m = TURN_OCC_RE.exec(occ);
        if (m) {
          const occNum = Number(m[1]);
          if (Number.isSafeInteger(occNum) && occNum >= 0 && occNum < Number.MAX_SAFE_INTEGER) {
            maxTurnOcc = Math.max(maxTurnOcc, occNum);
          }
        }
      }
      if (parsed.type === "turn_start") {
        turnActive = true;
        activeTurnId = typeof parsed.identity?.turn_id === "string" ? parsed.identity.turn_id : null;
        activeTurnOccId = typeof occ === "string" ? occ : null;
      } else if (parsed.type === "turn_end" || parsed.type === "agent_settled" || parsed.type === "session_shutdown") {
        turnActive = false;
        activeTurnId = null;
        activeTurnOccId = null;
      }
    } catch {
      hadCorruptLines = true;
      hadUnreadableLines = true;
    }
  };

  try {
    let pos = 0;
    while (pos < lst.size) {
      const n = fs.readSync(rfd, chunkBuf, 0, Math.min(chunkBuf.byteLength, lst.size - pos), pos);
      if (n <= 0) break;
      const slice = chunkBuf.subarray(0, n);
      lastByte = slice[n - 1];
      let cursor = 0;
      while (cursor < n) {
        const nl = slice.indexOf(0x0a, cursor);
        if (nl === -1) {
          const piece = slice.subarray(cursor, n);
          if (!lineOversized) {
            if (leftover.byteLength + piece.byteLength > MAX_RECOVERY_LINE_BYTES) {
              lineOversized = true;
              leftover = Buffer.alloc(0);
            } else {
              leftover = Buffer.concat([leftover, piece]);
            }
          }
          break;
        }
        const piece = slice.subarray(cursor, nl);
        const lineByteLen = (lineOversized ? 0 : leftover.byteLength) + piece.byteLength;
        const fullLine = lineOversized ? Buffer.alloc(0) : Buffer.concat([leftover, piece]);
        physicalLines += 1;
        inspectRawLine(fullLine, lineStartOffset, physicalLines, lineOversized || lineByteLen > MAX_RECOVERY_LINE_BYTES);
        lineStartOffset = pos + nl + 1;
        leftover = Buffer.alloc(0);
        lineOversized = false;
        cursor = nl + 1;
      }
      pos += n;
    }
    if (leftover.byteLength > 0 || lineOversized) {
      physicalLines += 1;
      inspectRawLine(leftover, lineStartOffset, physicalLines, lineOversized);
    }
  } finally {
    fs.closeSync(rfd);
  }

  return {
    nextOrdinal: Math.max(validRecordCount, prevOrdinal + 1),
    validRecordCount,
    physicalLines,
    bytes: lst.size,
    needsLeadingNewline: lastByte !== 0x0a,
    hadCorruptLines,
    hadUnreadableLines,
    maxTurnOcc,
    turnActive,
    activeTurnId,
    activeTurnOccId,
    seenEventIds: occupiedEventIds,
    occupiedTurnOccIds,
  };
}

function isPidAlive(pid: number): boolean {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch (err: any) {
    return err?.code === "EPERM";
  }
}

function sleepSyncMs(ms: number): void {
  const arr = new Int32Array(new SharedArrayBuffer(4));
  Atomics.wait(arr, 0, 0, ms);
}

/** Run short deadline-checked SQLite WAL transaction (enforces remaining budget BEFORE every op/retry! R4-P1-02). */
function withSqliteTx<T>(prcHome: string, fn: (db: DatabaseSync) => T): T {
  const dbPath = path.join(prcHome, "registry.sqlite");
  if (fs.existsSync(dbPath) && fs.lstatSync(dbPath).isSymbolicLink()) {
    throw new Error("corrupt_registry_refusing_symlink");
  }
  const deadline = Date.now() + PI_SQLITE_WALL_BUDGET_MS;
  let lastBusy: unknown = null;
  for (let attempt = 0; attempt <= PI_SQLITE_MAX_RETRIES; attempt++) {
    const remBeforeOpen = deadline - Date.now();
    if (attempt > 0 && remBeforeOpen <= 5) break;
    let db: DatabaseSync | null = null;
    try {
      db = new DatabaseSync(dbPath);
      const remMs = Math.max(5, Math.min(PI_SQLITE_BUSY_TIMEOUT_MS, Math.max(5, deadline - Date.now())));
      db.exec(`PRAGMA busy_timeout = ${remMs};`);
      if (attempt === 0) {
        const chk = db.prepare("PRAGMA quick_check(1);").get() as Record<string, unknown> | undefined;
        const chkVal = chk ? Object.values(chk)[0] : null;
        if (chkVal !== "ok") throw new Error("corrupt_registry_integrity_check_failed");
      }
      const remAfterCheck = deadline - Date.now();
      if (remAfterCheck <= 0) {
        throw new Error("sqlite_busy_budget_exceeded: deadline_reached_after_integrity_check");
      }
      db.exec(`PRAGMA busy_timeout = ${Math.max(1, Math.min(PI_SQLITE_BUSY_TIMEOUT_MS, remAfterCheck))};`);
      const curModeRow = db.prepare("PRAGMA journal_mode;").get() as Record<string, unknown> | undefined;
      const curMode = curModeRow ? String(Object.values(curModeRow)[0] || "").toLowerCase() : "";
      if (curMode !== "wal") db.exec("PRAGMA journal_mode = WAL;");
      db.exec("PRAGMA synchronous = FULL;");
      db.exec(SCHEMA_SQL);
      const stDb = fs.lstatSync(dbPath);
      if ((stDb.mode & 0o077) !== 0) {
        fs.chmodSync(dbPath, stDb.mode & 0o600);
        const afterDb = fs.lstatSync(dbPath);
        if ((afterDb.mode & 0o077) !== 0) throw new Error("Refusing insecure registry.sqlite permissions");
      }

      const remBeforeTx = deadline - Date.now();
      if (remBeforeTx <= 0) {
        throw new Error("sqlite_busy_budget_exceeded: deadline_reached_before_begin");
      }
      db.exec(`PRAGMA busy_timeout = ${Math.max(1, Math.min(PI_SQLITE_BUSY_TIMEOUT_MS, remBeforeTx))};`);
      db.exec("BEGIN IMMEDIATE;");
      try {
        // Re-check wall-clock deadline AFTER BEGIN IMMEDIATE (before callback) AND BEFORE COMMIT! (R5-P1-02)
        if (Date.now() >= deadline) {
          throw new Error("sqlite_busy_budget_exceeded: deadline_reached_after_begin");
        }
        const result = fn(db);
        if (Date.now() >= deadline) {
          throw new Error("sqlite_busy_budget_exceeded: deadline_reached_before_commit");
        }
        db.exec("COMMIT;");
        return result;
      } catch (err) {
        try { db.exec("ROLLBACK;"); } catch { /* ignore */ }
        throw err;
      }
    } catch (err: any) {
      const msg = String(err?.message || err || "").toLowerCase();
      if (msg.includes("locked") || msg.includes("busy")) {
        lastBusy = err;
        const remRetry = deadline - Date.now();
        if (attempt < PI_SQLITE_MAX_RETRIES && remRetry > 10) {
          sleepSyncMs(Math.min(5, remRetry - 5));
          continue;
        }
        break;
      }
      throw err;
    } finally {
      if (db) {
        try { db.close(); } catch { /* ignore */ }
      }
    }
  }
  throw new Error(`sqlite_busy_budget_exceeded: ${String(lastBusy)}`);
}

/** Atomic SQLite BEGIN IMMEDIATE stream-lock acquisition: ZERO TOCTOU unlink race & reclaims own released same-process orphan lock! (R3-P0-03 / R4-P1-02) */
function acquireAtomicStreamLock(
  prcHome: string,
  streamKey: string,
  instanceId: string,
  inProcessActiveStreams: Set<string>
): void {
  withSqliteTx(prcHome, (db) => {
    const existing = db.prepare("SELECT pid, instance_id FROM stream_locks WHERE stream_key = ?").get(streamKey) as
      | { pid: number; instance_id: string }
      | undefined;
    if (existing) {
      const ownedByLiveOtherProcess = existing.pid !== process.pid && isPidAlive(existing.pid);
      const ownedByLiveSameProcess = existing.pid === process.pid && inProcessActiveStreams.has(streamKey);
      if (ownedByLiveOtherProcess || ownedByLiveSameProcess) {
        throw new Error(`stream_already_owned_by_active_pid:${existing.pid}`);
      }
      // Atomic in-place takeover inside SQLite BEGIN IMMEDIATE (dead PID OR same-process lock whose prior release hit transient busy!)
      db.prepare("UPDATE stream_locks SET pid = ?, instance_id = ?, acquired_at = ? WHERE stream_key = ?").run(
        process.pid,
        instanceId,
        new Date().toISOString(),
        streamKey
      );
    } else {
      db.prepare("INSERT INTO stream_locks (stream_key, pid, instance_id, acquired_at) VALUES (?, ?, ?, ?)").run(
        streamKey,
        process.pid,
        instanceId,
        new Date().toISOString()
      );
    }
  });
}

function releaseAtomicStreamLock(prcHome: string, streamKey: string | null, instanceId: string): void {
  if (!streamKey) return;
  try {
    withSqliteTx(prcHome, (db) => {
      db.prepare("DELETE FROM stream_locks WHERE stream_key = ? AND pid = ? AND instance_id = ?").run(
        streamKey,
        process.pid,
        instanceId
      );
    });
  } catch { /* fail-open on release */ }
}

function registerRunSqlite(
  prcHome: string,
  entry: {
    source_id: string;
    run_id: string;
    provider: string;
    provider_version: string | null;
    ingest_mode: string;
    project_id: string | null;
    integrity: string;
    event_count: number | null;
    retention_days: number;
    events_path: string;
    run_dir: string;
    updated_at: string;
  }
): void {
  withSqliteTx(prcHome, (db) => {
    db.prepare(
      `INSERT INTO sources (
        source_id, run_id, provider, provider_version, ingest_mode, project_id,
        source_sha256, events_sha256, integrity, event_count, retention_days,
        events_path, run_dir, updated_at
      ) VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?, ?, ?, ?)
      ON CONFLICT(source_id) DO UPDATE SET
        run_id=excluded.run_id,
        provider=excluded.provider,
        provider_version=excluded.provider_version,
        ingest_mode=excluded.ingest_mode,
        project_id=excluded.project_id,
        integrity=excluded.integrity,
        event_count=excluded.event_count,
        retention_days=excluded.retention_days,
        events_path=excluded.events_path,
        run_dir=excluded.run_dir,
        updated_at=excluded.updated_at`
    ).run(
      entry.source_id,
      entry.run_id,
      entry.provider,
      entry.provider_version,
      entry.ingest_mode,
      entry.project_id,
      entry.integrity,
      entry.event_count,
      entry.retention_days,
      entry.events_path,
      entry.run_dir,
      entry.updated_at
    );
  });
}

function ensureSecureDirSync(dirPath: string): void {
  if (fs.existsSync(dirPath) && fs.lstatSync(dirPath).isSymbolicLink()) {
    throw new Error(`Refusing symlink directory: ${path.basename(dirPath)}`);
  }
  fs.mkdirSync(dirPath, { recursive: true, mode: 0o700 });
  const st = fs.lstatSync(dirPath);
  if (st.isSymbolicLink()) throw new Error(`Refusing symlink directory: ${path.basename(dirPath)}`);
  if ((st.mode & 0o077) !== 0) {
    fs.chmodSync(dirPath, st.mode & 0o700);
    const after = fs.lstatSync(dirPath);
    if ((after.mode & 0o077) !== 0) {
      throw new Error(`Refusing insecure directory permissions: ${path.basename(dirPath)}`);
    }
  }
}

function prcHomeDir(): string {
  return process.env.PRC_HOME || path.join(os.homedir(), ".prc");
}

function isRuntimeDisabledByEnv(): boolean {
  return process.env.PRC_LLM_INVOKED === "1" || process.env.PRC_DISABLE === "1";
}

export default function prcPiExtension(pi: any) {
  if (isRuntimeDisabledByEnv()) return;

  const origin = getOrCaptureProcessOrigin();
  const procState = getProcessState();
  const detectedPv = detectPiVersion();
  const providerVersion = detectedPv.version;
  const providerVersionRedacted = detectedPv.redacted;
  const retentionDays = defaultRetentionDays();
  const instanceId = crypto.randomBytes(8).toString("hex");
  const rawWriter: (fd: number, buffer: Buffer, offset: number, length: number) => number =
    typeof pi.__prcWriteSync === "function" ? pi.__prcWriteSync : fs.writeSync;

  const rawPrcHome = prcHomeDir();
  const prcHome = path.resolve(rawPrcHome);

  let prcHomeReal = prcHome;
  let instanceDisabled = false;
  let isCurrentRunSubagent = false;
  let sessionId = "";
  let runId = "";
  let sourceId = "";
  let runDir = "";
  let eventsFile = "";
  let ownedRealEventsFile: string | null = null;
  let fd: number | null = null;
  let recordOrdinal = 0;
  let validRecordCount = 0;
  let nextLineNum = 1;
  let currentBytes = 0;
  let streamIntegrity: "COMPLETE" | "PARTIAL" = "COMPLETE";
  let turnCounter = 0;
  let turnActive = false;
  let currentTurnId: string | null = null;
  let currentTurnOccurrenceId: string | null = null;
  let currentProjectId: string | null = null;
  let totalHiddenReasoningFiltered = 0;
  let seenEventIds = new Set<string>();
  let occupiedTurnOccIds = new Set<string>();
  let recoveryEpochPrefix = "";
  let missingDispatchSeq = 0;
  // Per-instance composite dispatch ownership with DISJOINT prefixes `R:` (real) vs `M:` (missing) — zero collision! (R7-P0-06)
  const instanceDispatches = new Set<string>();
  const instanceMissingDispatches: string[] = [];
  const toolStarts = new Map<string, { ts: number; cleanArgs: unknown; toolName: string; stats: SanitizeStats; parentToolCallId: string | null }>();

  function compositeDispatchKey(did: string): string {
    return `${instanceId}\0R:${did}`;
  }

  /** Synchronize ALL parent env hints (RUN_ID, RUN_DIR, AGENT_ID, DISPATCH_ID, PID) atomically as ONE cohesive context! (R5-P0-08 / R6-P0-07 / R6-P1-05) */
  function syncParentEnvHints() {
    if (procState.permanentlyDisabled) {
      delete process.env.PRC_PARENT_DISPATCH_ID;
      delete process.env.PRC_PARENT_RUN_ID;
      delete process.env.PRC_PARENT_RUN_DIR;
      delete process.env.PRC_PARENT_AGENT_ID;
      delete process.env.PRC_PARENT_PID;
      return;
    }
    if (procState.activeSubagentDispatches.size === 1) {
      const sole = Array.from(procState.activeSubagentDispatches.values())[0];
      if (sole.dispatchId) {
        process.env.PRC_PARENT_DISPATCH_ID = sole.dispatchId;
      } else {
        delete process.env.PRC_PARENT_DISPATCH_ID;
      }
      process.env.PRC_PARENT_RUN_ID = sole.runId;
      process.env.PRC_PARENT_RUN_DIR = sole.runDir;
      process.env.PRC_PARENT_AGENT_ID = sole.agentId;
      process.env.PRC_PARENT_PID = String(process.pid);
      return;
    }
    delete process.env.PRC_PARENT_DISPATCH_ID;
    if (procState.activeSubagentDispatches.size > 1) {
      const distinctDirs = new Set(Array.from(procState.activeSubagentDispatches.values()).map((c) => c.runDir));
      if (distinctDirs.size === 1) {
        const first = Array.from(procState.activeSubagentDispatches.values())[0];
        process.env.PRC_PARENT_RUN_ID = first.runId;
        process.env.PRC_PARENT_RUN_DIR = first.runDir;
        process.env.PRC_PARENT_AGENT_ID = first.agentId;
        process.env.PRC_PARENT_PID = String(process.pid);
      } else {
        delete process.env.PRC_PARENT_RUN_ID;
        delete process.env.PRC_PARENT_RUN_DIR;
        delete process.env.PRC_PARENT_AGENT_ID;
        delete process.env.PRC_PARENT_PID;
      }
      return;
    }
    if (procState.activeInstances.size === 1) {
      const soleInst = Array.from(procState.activeInstances.values())[0];
      process.env.PRC_PARENT_RUN_ID = soleInst.runId;
      process.env.PRC_PARENT_RUN_DIR = soleInst.runDir;
      process.env.PRC_PARENT_AGENT_ID = soleInst.agentId;
      process.env.PRC_PARENT_PID = String(process.pid);
    } else {
      delete process.env.PRC_PARENT_RUN_ID;
      delete process.env.PRC_PARENT_RUN_DIR;
      delete process.env.PRC_PARENT_AGENT_ID;
      delete process.env.PRC_PARENT_PID;
    }
  }

  function cleanupRuntimeHandles({ processWide = false } = {}) {
    if (processWide) {
      procState.activeSubagentDispatches.clear();
      procState.activeInstances.clear();
      instanceDispatches.clear();
      instanceMissingDispatches.length = 0;
    } else {
      for (const ckey of instanceDispatches) {
        procState.activeSubagentDispatches.delete(ckey);
      }
      instanceDispatches.clear();
      instanceMissingDispatches.length = 0;
      procState.activeInstances.delete(instanceId);
    }
    syncParentEnvHints();
    toolStarts.clear();
    if (fd !== null) {
      try { fs.closeSync(fd); } catch { /* ignore */ }
      fd = null;
    }
    if (ownedRealEventsFile) {
      procState.activeStreamFiles.delete(ownedRealEventsFile);
      releaseAtomicStreamLock(prcHomeReal, ownedRealEventsFile, instanceId);
      ownedRealEventsFile = null;
    }
  }

  function markDisabled(reason: string, err?: unknown, { processWide = true } = {}) {
    instanceDisabled = true;
    if (processWide && !procState.permanentlyDisabled) {
      procState.permanentlyDisabled = true;
      procState.disabledReason = `${reason}${err ? " :: " + String(err) : ""}`;
    }
    cleanupRuntimeHandles({ processWide });
    try {
      process.stderr.write(`[prc-pi] fail-open disabled: ${reason}${err ? " :: " + String(err) : ""}\n`);
    } catch { /* ignore */ }
  }

  function isRecordingBlocked(): boolean {
    return procState.permanentlyDisabled || instanceDisabled || isRuntimeDisabledByEnv();
  }

  function safeHandler(name: string, fn: (event: any, ctx?: any) => any, { allowCleanupWhenSuppressed = false } = {}) {
    return (event: any, ctx?: any) => {
      if (!allowCleanupWhenSuppressed && isRecordingBlocked()) return;
      try {
        const ret = fn(event, ctx);
        if (ret && typeof ret.then === "function") {
          return ret.catch((err: unknown) => {
            markDisabled(`async:${name}`, err);
          });
        }
        return ret;
      } catch (err) {
        markDisabled(`sync:${name}`, err);
      }
    };
  }

  function updateRegistrySummarySafe() {
    if (isCurrentRunSubagent || !sourceId || !eventsFile || !runDir) return;
    registerRunSqlite(prcHomeReal, {
      source_id: sourceId,
      run_id: runId,
      provider: "pi",
      provider_version: providerVersion,
      ingest_mode: "live_extension",
      project_id: currentProjectId,
      integrity: streamIntegrity,
      event_count: validRecordCount,
      retention_days: retentionDays,
      events_path: eventsFile,
      run_dir: runDir,
      updated_at: new Date().toISOString(),
    });
  }

  function emit(
    type: string,
    rawPayload: Record<string, unknown>,
    opts: {
      epistemicOrigin?: "NATIVE_OBSERVED" | "AGENT_SELF_REPORT" | "DERIVED_LOCAL";
      verificationStatus?: "UNVERIFIED" | "TOOL_REPORTED_OK" | "NOT_APPLICABLE";
      provenance?: Record<string, unknown> | null;
      lineage?: Record<string, unknown> | null;
      verbatimFields?: string[];
      extraStats?: SanitizeStats;
    } = {}
  ) {
    if (isRecordingBlocked() || fd === null) return;
    try {
      const payloadStats = makeStats();
      const cleanPayload = (sanitizeValue(rawPayload, payloadStats) ?? {}) as Record<string, unknown>;
      const combined = makeStats();
      if (opts.extraStats) mergeStats(combined, opts.extraStats);
      mergeStats(combined, payloadStats);

      if ("stop_reason" in cleanPayload && typeof cleanPayload.stop_reason !== "string") cleanPayload.stop_reason = null;
      if ("is_error" in cleanPayload && typeof cleanPayload.is_error !== "boolean") cleanPayload.is_error = null;
      if ("exit_code" in cleanPayload && (typeof cleanPayload.exit_code !== "number" || !Number.isInteger(cleanPayload.exit_code))) cleanPayload.exit_code = null;

      const validVerbatim = (opts.verbatimFields ?? []).filter((k) => {
        if (!ALLOWLISTED_VERBATIM_FIELDS.has(k)) return false;
        const orig = rawPayload[k];
        const clean = cleanPayload[k];
        return typeof orig === "string" && typeof clean === "string" && clean.length > 0 && clean === orig;
      });

      const cleanLineage = sanitizeLineageObj(opts.lineage ?? null, combined);
      totalHiddenReasoningFiltered += combined.omittedHiddenReasoning;

      const now = Date.now();
      // Guard safe integer range AND skip any historical event_id already seen (with fresh epoch when unreadable/oversized lines existed! R7-P0-04)
      if (!Number.isSafeInteger(recordOrdinal) || recordOrdinal >= Number.MAX_SAFE_INTEGER) {
        throw new Error("record_ordinal_safe_integer_overflow");
      }
      while (seenEventIds.has(`${sourceId}:${recoveryEpochPrefix}e${recordOrdinal}`)) {
        recordOrdinal += 1;
        if (!Number.isSafeInteger(recordOrdinal) || recordOrdinal >= Number.MAX_SAFE_INTEGER) {
          throw new Error("record_ordinal_safe_integer_overflow");
        }
      }
      const ordinal = recordOrdinal;
      const lineNum = nextLineNum;
      const byteOffset = currentBytes;
      const eventId = `${sourceId}:${recoveryEpochPrefix}e${ordinal}`;

      const buildEnvelope = (pl: Record<string, unknown>, vFields: string[], truncFlag: boolean) => ({
        schema_version: SCHEMA_VERSION,
        event_id: eventId,
        record_ordinal: ordinal,
        source: {
          source_id: sourceId,
          provider: "pi",
          provider_version: providerVersion,
          ingest_mode: "live_extension",
          source_sha256: null,
          integrity: streamIntegrity,
        },
        identity: {
          project_id: currentProjectId,
          run_id: runId,
          session_id: sessionId,
          agent_id: isCurrentRunSubagent ? sessionId : "root",
          turn_id: turnActive ? currentTurnId : null,
          turn_occurrence_id: turnActive ? currentTurnOccurrenceId : null,
        },
        timing: {
          ts_utc: new Date(now).toISOString(),
          ts_ms: now,
          raw_ts: now,
          ts_status: "EXACT",
        },
        type: VALID_TYPES.has(type) ? type : "unknown_event",
        lineage: cleanLineage,
        provenance: opts.provenance ?? null,
        epistemic: {
          origin: opts.epistemicOrigin ?? "NATIVE_OBSERVED",
          verification_status: opts.verificationStatus ?? "NOT_APPLICABLE",
        },
        privacy: {
          redacted: combined.redacted,
          truncated: truncFlag,
          omitted_hidden_reasoning: combined.omittedHiddenReasoning,
          encrypted_payload: false,
          unavailable_reason: null,
        },
        evidence: {
          source_id: sourceId,
          line: lineNum,
          byte_offset: byteOffset,
          sanitized_payload_sha256: crypto.createHash("sha256").update(canonicalJsonStringify(pl)).digest("hex"),
          verbatim_fields: vFields,
        },
        payload: pl,
      });

      const buildSchemaSafeFallbackPayload = (flagKey: string): Record<string, unknown> => {
        const fb: Record<string, unknown> = { [flagKey]: true };
        if (type === "agent_settled") fb.aborted = Boolean(cleanPayload.aborted);
        if (type === "file_change") {
          fb.file_path = typeof cleanPayload.file_path === "string" && cleanPayload.file_path ? cleanPayload.file_path : "<redacted:path>";
          fb.file_op = typeof cleanPayload.file_op === "string" && VALID_FILE_OPS.has(cleanPayload.file_op) ? cleanPayload.file_op : "edit";
          fb.file_evidence_level = typeof cleanPayload.file_evidence_level === "string" && VALID_FILE_EVID_LEVELS.has(cleanPayload.file_evidence_level) ? cleanPayload.file_evidence_level : "REQUESTED";
        }
        return fb;
      };

      let envelope = buildEnvelope(cleanPayload, validVerbatim, combined.truncated);
      // Independent pre-write fail-closed privacy guard on the complete envelope (R5-P0-02/04)
      if (hasEnvelopePrivacyLeak(envelope) || hasInvalidSurrogate(envelope)) {
        const redactedPl = buildSchemaSafeFallbackPayload("redacted_prewrite_guard");
        if (type === "file_change") redactedPl.file_path = "<redacted:path>";
        combined.redacted = true;
        envelope = buildEnvelope(redactedPl, [], true);
        envelope.privacy.redacted = true;
        if (hasEnvelopePrivacyLeak(envelope) || hasInvalidSurrogate(envelope)) {
          throw new Error("prewrite_envelope_privacy_guard_blocked");
        }
      }
      let serialized = JSON.stringify(envelope) + "\n";
      let buf = Buffer.from(serialized, "utf-8");
      if (buf.byteLength > MAX_EVENT_SERIALIZED_BYTES) {
        const compactPl = buildSchemaSafeFallbackPayload("truncated_oversized_event");
        envelope = buildEnvelope(compactPl, [], true);
        serialized = JSON.stringify(envelope) + "\n";
        buf = Buffer.from(serialized, "utf-8");
      }

      writeAllSync(fd, buf, rawWriter);
      seenEventIds.add(eventId);
      recordOrdinal += 1;
      validRecordCount += 1;
      nextLineNum += 1;
      currentBytes += buf.byteLength;
    } catch (err) {
      markDisabled("emit", err);
    }
  }

  if (typeof pi.__prcRegisterDiag === "function") {
    pi.__prcRegisterDiag(() => ({
      disabled: procState.permanentlyDisabled || instanceDisabled,
      processDisabled: procState.permanentlyDisabled,
      instanceDisabled,
      disabledReason: procState.disabledReason,
      recordOrdinal,
      validRecordCount,
      nextLineNum,
      currentBytes,
      streamIntegrity,
      turnCounter,
      turnActive,
      runDir,
      eventsFile,
      isChildProcess: origin.isChildProcess,
      isCurrentRunSubagent,
      sourceId,
      providerVersion,
      fdOpen: fd !== null,
      activeDispatchEnv: process.env.PRC_PARENT_DISPATCH_ID ?? null,
      activeSubagentCount: procState.activeSubagentDispatches.size,
    }));
  }

  pi.on("session_start", safeHandler("session_start", (event: any, ctx: any) => {
    const sessionFile = ctx?.sessionManager?.getSessionFile?.() ?? null;
    const reason = typeof event?.reason === "string" ? event.reason : "startup";
    const idStats = makeStats();
    if (providerVersionRedacted) idStats.redacted = true;
    currentProjectId = sanitizeProjectId(ctx?.cwd, idStats);

    if (fs.existsSync(rawPrcHome) && fs.lstatSync(rawPrcHome).isSymbolicLink()) {
      throw new Error("Refusing symlink PRC_HOME root");
    }
    ensureSecureDirSync(prcHome);
    prcHomeReal = fs.realpathSync(prcHome);
    const runsRootReal = path.join(prcHomeReal, "runs");
    assertNoSymlinkSubtree(prcHomeReal, runsRootReal);
    ensureSecureDirSync(runsRootReal);

    const parentDirTrusted = origin.isChildProcess && !sessionFile && isTrustedExistingParentDir(runsRootReal, origin.inheritedParentDir);
    const isSubagent = parentDirTrusted;
    isCurrentRunSubagent = isSubagent;

    const rawSidUntruncated = String(
      ctx?.sessionManager?.getSessionId?.() ||
      (sessionFile ? path.basename(sessionFile, ".jsonl") : "") ||
      event?.sessionId ||
      `run-${process.pid}-${Date.now()}`
    );
    // Pre-truncation machine session ID guarantees control-char / long IDs NEVER collide! (R3-P1-03)
    sessionId = sanitizeMachineKey(rawSidUntruncated, "", 160, idStats) || `run-${process.pid}-${Date.now()}`;

    const safeInheritedParentRunId = sanitizeIdentifier(origin.inheritedParentRunId, idStats);
    const safeInheritedParentAgentId = sanitizeIdentifier(origin.inheritedParentAgentId, idStats);
    const safeInheritedDispatchId = sanitizeIdentifier(origin.inheritedDispatchId, idStats);

    runId = isSubagent ? (safeInheritedParentRunId || sessionId) : sessionId;
    sourceId = isSubagent ? `pi:child:${sessionId}` : `pi:root:${sessionId}`;

    // Release ONLY this instance's previous handles before opening a new stream!
    cleanupRuntimeHandles({ processWide: false });

    const dirName = hashOnlyRunDirName(rawSidUntruncated);
    const candidateRunDir = isSubagent
      ? path.join(fs.realpathSync(origin.inheritedParentDir), "subagents", dirName)
      : path.join(runsRootReal, dirName);
    assertNoSymlinkSubtree(runsRootReal, candidateRunDir);
    ensureSecureDirSync(candidateRunDir);
    runDir = fs.realpathSync(candidateRunDir);

    const candidateEventsFile = path.join(runDir, "events.jsonl");
    assertNoSymlinkSubtree(runsRootReal, candidateEventsFile);
    eventsFile = candidateEventsFile;

    // Atomic single-writer stream ownership (in-process + SQLite BEGIN IMMEDIATE stream_locks! R3-P0-03/08)
    const canonicalStreamKey = path.join(runDir, "events.jsonl");
    if (procState.activeStreamFiles.has(canonicalStreamKey)) {
      markDisabled("stream_already_owned_in_process", undefined, { processWide: false });
      return;
    }
    try {
      acquireAtomicStreamLock(prcHomeReal, canonicalStreamKey, instanceId, procState.activeStreamFiles);
    } catch (err: any) {
      const msg = String(err?.message || err || "");
      // Corrupt registry is process-wide Fail-Open; lock contention is instance-scoped Fail-Open!
      const isCorrupt = msg.includes("corrupt_registry") || msg.includes("not a database") || msg.includes("malformed");
      markDisabled("stream_lock_failed", err, { processWide: isCorrupt });
      return;
    }
    procState.activeStreamFiles.add(canonicalStreamKey);
    ownedRealEventsFile = canonicalStreamKey;

    const recovered = recoverLogState(eventsFile);
    recordOrdinal = recovered.nextOrdinal;
    validRecordCount = recovered.validRecordCount;
    nextLineNum = recovered.physicalLines + 1;
    currentBytes = recovered.bytes;
    streamIntegrity = recovered.hadCorruptLines ? "PARTIAL" : "COMPLETE";
    turnCounter = recovered.maxTurnOcc;
    turnActive = recovered.turnActive;
    currentTurnId = recovered.activeTurnId;
    currentTurnOccurrenceId = recovered.activeTurnOccId;
    seenEventIds = recovered.seenEventIds;
    occupiedTurnOccIds = recovered.occupiedTurnOccIds;
    // When unreadable/oversized/undecodable physical lines existed, allocate a fresh recovery epoch so appended IDs NEVER collide! (R7-P0-04)
    recoveryEpochPrefix = recovered.hadUnreadableLines ? `r${crypto.randomBytes(4).toString("hex")}:` : "";

    const openFlags = fs.constants.O_WRONLY | fs.constants.O_CREAT | fs.constants.O_APPEND | (fs.constants.O_NOFOLLOW ?? 0);
    fd = fs.openSync(eventsFile, openFlags, 0o600);
    const fst = fs.fstatSync(fd);
    if (!fst.isFile()) throw new Error("Refusing non-regular events.jsonl");
    if ((fst.mode & 0o077) !== 0) {
      fs.fchmodSync(fd, fst.mode & 0o600);
      const afterFst = fs.fstatSync(fd);
      if ((afterFst.mode & 0o077) !== 0) throw new Error("Refusing insecure events.jsonl permissions");
    }
    if (recovered.needsLeadingNewline) {
      writeAllSync(fd, Buffer.from("\n", "utf-8"), rawWriter);
      currentBytes += 1;
    }

    const currentAgentId = isSubagent ? sessionId : "root";
    procState.activeInstances.set(instanceId, { runId, runDir, agentId: currentAgentId });
    syncParentEnvHints();

    const lineage = isSubagent
      ? {
          parent_run_id: safeInheritedParentRunId || null,
          parent_agent_id: safeInheritedParentRunId ? (safeInheritedParentAgentId || "root") : null,
          child_agent_id: sessionId,
          dispatch_id: safeInheritedDispatchId || null,
          link_basis: "ENV_DIR_HINT",
          link_strength: "PROVISIONAL",
        }
      : {
          parent_run_id: null,
          parent_agent_id: null,
          child_agent_id: null,
          dispatch_id: null,
          link_basis: "NONE",
          link_strength: "NONE",
        };

    const evType = reason === "reload" ? "session_reload" : reason === "resume" ? "session_resume" : reason === "fork" ? "session_fork" : "session_start";
    emit(evType, { reason, is_subagent: isSubagent, session_file_present: Boolean(sessionFile) }, { lineage, extraStats: idStats });
    try {
      updateRegistrySummarySafe();
    } catch (err: any) {
      const msg = String(err?.message || err || "");
      if (msg.includes("corrupt_registry") || msg.includes("not a database") || msg.includes("malformed")) throw err;
      // Transient SQLite busy budget exceeded: keep recording events.jsonl, reconcile summary on agent_settled/shutdown! (R3-P0-04)
    }
  }));

  pi.on("input", safeHandler("input", (event: any, ctx: any) => {
    const rawSrc = typeof event?.source === "string" ? event.source : "unknown";
    const hasUI = Boolean(ctx?.hasUI);
    const channel =
      rawSrc === "extension" ? "extension"
      : rawSrc === "rpc" ? "rpc"
      : (rawSrc === "interactive" && hasUI) ? "interactive_tty"
      : (rawSrc === "interactive" && !hasUI) ? "cli_print"
      : "unknown";
    const isRelay = channel === "extension" || channel === "rpc";
    const stats = makeStats();
    const { value: cleanText, verbatimEligible } = sanitizeFieldString(event?.text, stats);
    emit(
      "user_input",
      { text: cleanText ?? "" },
      {
        provenance: {
          channel,
          actor: isRelay ? "system" : "unknown",
          trust_level: "OBSERVED_RUNTIME",
          is_machine_relay: isRelay,
          relay_reason: isRelay ? `pi_input_source:${rawSrc}` : null,
        },
        verbatimFields: verbatimEligible ? ["text"] : [],
        extraStats: stats,
      }
    );
  }));

  pi.on("before_agent_start", safeHandler("before_agent_start", (event: any) => {
    const stats = makeStats();
    const skills = Array.isArray(event?.systemPromptOptions?.skills)
      ? event.systemPromptOptions.skills.map((s: any) => (typeof s?.name === "string" ? sanitizeIdentifier(s.name, stats, 96) : null)).filter(Boolean)
      : [];
    const { value: cleanPrompt, verbatimEligible } = sanitizeFieldString(event?.prompt, stats);
    emit("interaction_start", { prompt: cleanPrompt ?? "", skills_loaded: skills }, { verbatimFields: verbatimEligible ? ["prompt"] : [], extraStats: stats });
  }));

  pi.on("turn_start", safeHandler("turn_start", (event: any) => {
    // Guard safe integer range & skip any physically occupied turn_occurrence_id on recovery! (R7-P1-05)
    if (!Number.isSafeInteger(turnCounter) || turnCounter >= Number.MAX_SAFE_INTEGER - 1) {
      throw new Error("turn_counter_safe_integer_overflow");
    }
    turnCounter += 1;
    const rawTurn = (typeof event?.turnIndex === "number" && Number.isInteger(event.turnIndex)) ? event.turnIndex : turnCounter;
    let candOcc = makeStableId("t", String(rawTurn), `:${recoveryEpochPrefix}occ${turnCounter}`, 120);
    while (occupiedTurnOccIds.has(candOcc)) {
      if (turnCounter >= Number.MAX_SAFE_INTEGER - 1) {
        throw new Error("turn_counter_safe_integer_overflow");
      }
      turnCounter += 1;
      candOcc = makeStableId("t", String(rawTurn), `:${recoveryEpochPrefix}occ${turnCounter}`, 120);
    }
    occupiedTurnOccIds.add(candOcc);
    turnActive = true;
    currentTurnId = String(rawTurn);
    currentTurnOccurrenceId = candOcc;
    emit("turn_start", { turn_index: rawTurn });
  }));

  pi.on("message_end", safeHandler("message_end", (event: any) => {
    const msg = event?.message;
    if (!msg || typeof msg !== "object" || msg.role !== "assistant") return;
    const stats = makeStats();
    const cleanMsg = sanitizeValue(msg, stats) as Record<string, unknown> | undefined;
    if (!cleanMsg) return;
    const { text, segments, verbatimEligible } = extractTextSegments(msg.content, cleanMsg.content, stats);
    const stopReason = typeof cleanMsg.stopReason === "string" ? cleanMsg.stopReason : null;
    const payload: Record<string, unknown> = { text: text || null, stop_reason: stopReason };
    if (segments.length > 1) payload.text_segments = segments;
    emit("assistant_message", payload, {
      epistemicOrigin: "AGENT_SELF_REPORT",
      verificationStatus: "UNVERIFIED",
      provenance: { channel: "unknown", actor: "assistant", trust_level: "OBSERVED_RUNTIME", is_machine_relay: false, relay_reason: null },
      verbatimFields: verbatimEligible ? ["text"] : [],
      extraStats: stats,
    });
  }));

  pi.on("tool_execution_start", safeHandler("tool_execution_start", (event: any) => {
    const stats = makeStats();
    // Single canonical machineToolCallId shared across start, end, and suppressed cleanup! (R3-P1-04)
    const id = sanitizeMachineKey(event?.toolCallId, "", 160, stats) || "";
    const parentToolCallId = sanitizeMachineKey(event?.parentToolCallId, "", 160, stats);
    const toolName = sanitizeIdentifier(typeof event?.toolName === "string" ? event.toolName : "", stats) || "";
    const cleanArgs = sanitizeValue(event?.args ?? null, stats) ?? null;
    if (id) {
      toolStarts.set(id, { ts: Date.now(), cleanArgs, toolName, stats: { ...stats }, parentToolCallId });
    }
    if (toolName === "subagent") {
      const currentAgentId = isCurrentRunSubagent ? sessionId : "root";
      if (id) {
        const ckey = compositeDispatchKey(id);
        instanceDispatches.add(ckey);
        procState.activeSubagentDispatches.set(ckey, { dispatchId: id, runId, runDir, agentId: currentAgentId });
      } else {
        // Physically disjoint `M:` namespace guarantees missing-ID key can NEVER collide with any real toolCallId! (R7-P0-06)
        missingDispatchSeq += 1;
        const mkey = `${instanceId}\0M:${missingDispatchSeq}`;
        instanceDispatches.add(mkey);
        instanceMissingDispatches.push(mkey);
        procState.activeSubagentDispatches.set(mkey, { dispatchId: null, runId, runDir, agentId: currentAgentId });
      }
      syncParentEnvHints();
    }
    // Pre-truncation SHA-256 fingerprint + intra-event consistency of non-hidden subagent spec! (R7-P0-03 / R8-P0-01)
    let dispatchSpecSha256: string | null = null;
    let specInternalConflict = false;
    if (toolName === "subagent" && isNonHiddenDict(event?.args)) {
      const rawA = event.args as Record<string, unknown>;
      const rawTask = typeof rawA.task === "string" && rawA.task.trim() ? rawA.task : null;
      const rawPrompt = typeof rawA.prompt === "string" && rawA.prompt.trim() ? rawA.prompt : null;
      if (rawTask !== null && rawPrompt !== null && rawTask !== rawPrompt) {
        specInternalConflict = true;
      }
      const specObj: Record<string, unknown> = {};
      for (const sk of ["task", "prompt", "tasks", "chain"]) {
        if (sk in rawA && rawA[sk] !== undefined && rawA[sk] !== null) {
          const stripped = stripHiddenOnly(rawA[sk]);
          if (stripped !== undefined) specObj[sk] = stripped;
        }
      }
      if (Object.keys(specObj).length > 0) {
        dispatchSpecSha256 = crypto.createHash("sha256").update(canonicalJsonStringify(specObj)).digest("hex");
      }
    }
    const startPl: Record<string, unknown> = { tool_call_id: id || null, parent_tool_call_id: parentToolCallId, tool_name: toolName || null };
    if (dispatchSpecSha256) startPl.dispatch_spec_sha256 = dispatchSpecSha256;
    if (specInternalConflict) startPl.spec_internal_conflict = true;
    startPl.args = cleanArgs;
    emit("tool_start", startPl, { extraStats: stats });
    if (toolName === "subagent") {
      const rawArgsObj = isNonHiddenDict(event?.args) ? (event.args as Record<string, unknown>) : null;
      const argsObj = cleanArgs && typeof cleanArgs === "object" && !Array.isArray(cleanArgs) ? (cleanArgs as Record<string, unknown>) : null;
      const taskText = typeof argsObj?.task === "string" ? argsObj.task : null;
      const taskVerbatim =
        typeof rawArgsObj?.task === "string" &&
        taskText === rawArgsObj.task &&
        !stats.redacted &&
        !stats.truncated &&
        stats.omittedHiddenReasoning === 0;
      const dispPl: Record<string, unknown> = {
        tool_call_id: id || null,
        parent_tool_call_id: parentToolCallId,
        tool_name: toolName,
        dispatch_prompt: taskText,
        dispatch_status: taskText ? "PLAINTEXT" : "UNAVAILABLE",
      };
      if (dispatchSpecSha256) dispPl.dispatch_spec_sha256 = dispatchSpecSha256;
      if (specInternalConflict) dispPl.spec_internal_conflict = true;
      emit(
        "subagent_dispatch",
        dispPl,
        {
          lineage: {
            parent_run_id: runId,
            parent_agent_id: isCurrentRunSubagent ? sessionId : "root",
            child_agent_id: null,
            dispatch_id: id || null,
            link_basis: id ? "EXPLICIT_TOOL_CALL_ID" : "UNRESOLVED",
            link_strength: id ? "PROVISIONAL" : "UNRESOLVED",
          },
          verbatimFields: taskVerbatim ? ["dispatch_prompt"] : [],
          extraStats: { ...stats },
        }
      );
    }
  }));

  pi.on("tool_execution_end", safeHandler("tool_execution_end", (event: any) => {
    const stats = makeStats();
    const id = sanitizeMachineKey(event?.toolCallId, "", 160, stats) || "";
    const begin = id ? toolStarts.get(id) : undefined;
    if (id) toolStarts.delete(id);
    const rawToolName = typeof event?.toolName === "string" ? event.toolName : (begin?.toolName ?? "");
    if (rawToolName === "subagent") {
      if (id) {
        const ckey = compositeDispatchKey(id);
        instanceDispatches.delete(ckey);
        procState.activeSubagentDispatches.delete(ckey);
      } else if (instanceMissingDispatches.length > 0) {
        const mkey = instanceMissingDispatches.pop()!;
        instanceDispatches.delete(mkey);
        procState.activeSubagentDispatches.delete(mkey);
      }
      syncParentEnvHints();
    }
    if (isRecordingBlocked()) return;

    const parentToolCallId = sanitizeMachineKey(event?.parentToolCallId, "", 160, stats) ?? begin?.parentToolCallId ?? null;
    const toolName = sanitizeIdentifier(rawToolName, stats) || "";
    const nativeDuration = typeof event?.durationMs === "number" && Number.isFinite(event.durationMs) && event.durationMs >= 0 ? event.durationMs : null;
    const durationMs = nativeDuration !== null ? nativeDuration : (begin ? Math.max(0, Date.now() - begin.ts) : null);
    const isError: boolean | null = typeof event?.isError === "boolean" ? event.isError : null;

    const cleanResult = sanitizeValue(event?.result ?? null, stats) ?? null;
    const cleanEndArgs = sanitizeValue(event?.args ?? null, stats) ?? null;
    const cleanBeginArgs = begin?.cleanArgs ?? null;
    if (begin?.stats.redacted) stats.redacted = true;
    if (begin?.stats.truncated) stats.truncated = true;

    let resultText = "";
    let resultSegments: string[] = [];
    let resultVerbatim = false;
    if (typeof event?.result === "string" && typeof cleanResult === "string") {
      resultText = cleanResult;
      resultSegments = cleanResult ? [cleanResult] : [];
      resultVerbatim =
        cleanResult === event.result &&
        cleanResult.length > 0 &&
        !stats.redacted &&
        !stats.truncated &&
        stats.omittedHiddenReasoning === 0;
    } else if (cleanResult && typeof cleanResult === "object" && !Array.isArray(cleanResult)) {
      const rawContent = event?.result && typeof event.result === "object" ? (event.result as Record<string, unknown>).content : undefined;
      const ext = extractTextSegments(rawContent, (cleanResult as Record<string, unknown>).content, stats);
      resultText = ext.text;
      resultSegments = ext.segments;
      resultVerbatim = ext.verbatimEligible;
    }

    // Extract pre-truncation non-hidden subagent result targets & alias conflicts (fixed-size scalars FIRST so never starved! R7-P0-03 / R8-P0-01)
    let subagentControl: { control_complete: boolean; alias_conflict: boolean; target_count: number; targets: string[] } | null = null;
    if (toolName === "subagent" && isNonHiddenDict(event?.result)) {
      const rawDetails = (event.result as Record<string, unknown>).details;
      const rawResults = isNonHiddenDict(rawDetails) ? rawDetails.results : null;
      if (Array.isArray(rawResults)) {
        const targets = new Set<string>();
        let aliasConflict = false;
        const ctlStats = makeStats();
        for (const item of rawResults) {
          // NEVER extract from hidden-reasoning blocks! (R8-P0-01)
          if (!isNonHiddenDict(item)) continue;
          const vals = new Set<string>();
          for (const ak of ["sessionId", "childSessionId", "session_id"]) {
            // Use sanitizeMachineKey (matching child sessionId derivation) so `"C"` vs `"C\t"` NEVER collapse! (R9)
            const cleaned = sanitizeMachineKey(item[ak], "", 160, ctlStats);
            if (cleaned) vals.add(cleaned);
          }
          if (vals.size > 1) {
            aliasConflict = true;
          } else if (vals.size === 1) {
            targets.add(Array.from(vals)[0]);
          }
        }
        const targetList = Array.from(targets);
        const MAX_CTL_TARGETS = 256;
        const controlComplete = targetList.length <= MAX_CTL_TARGETS;
        subagentControl = {
          control_complete: controlComplete,
          alias_conflict: aliasConflict,
          target_count: targetList.length,
          targets: controlComplete ? targetList : targetList.slice(0, MAX_CTL_TARGETS),
        };
      }
    }

    const payload: Record<string, unknown> = {
      tool_call_id: id || null,
      parent_tool_call_id: parentToolCallId,
      tool_name: toolName || null,
      duration_ms: durationMs,
      is_error: isError,
    };
    if (subagentControl) payload.subagent_control = subagentControl;
    payload.result_text = resultText || null;
    payload.result_sanitized = cleanResult;
    if (resultSegments.length > 1) payload.result_segments = resultSegments;

    if (toolName === "subagent") {
      const argsObj = cleanBeginArgs && typeof cleanBeginArgs === "object" && !Array.isArray(cleanBeginArgs) ? (cleanBeginArgs as Record<string, unknown>) : null;
      const taskText = typeof argsObj?.task === "string" ? argsObj.task : null;
      payload.dispatch_prompt = taskText;
      payload.dispatch_status = taskText ? "PLAINTEXT" : "UNAVAILABLE";
      const resObj = cleanResult && typeof cleanResult === "object" && !Array.isArray(cleanResult) ? (cleanResult as Record<string, unknown>) : null;
      payload.subagent_details = resObj?.details ?? null;
      // Avoid duplicating large `details` across both `result_sanitized` and `subagent_details` (prevents 2x MAX_NODES budget exhaustion! R14-P1-04)
      if (resObj && "details" in resObj) {
        const { details: _dedupDetails, ...restResult } = resObj;
        payload.result_sanitized = restResult;
      }
    }

    emit("tool_end", payload, {
      verificationStatus: isError === false ? "TOOL_REPORTED_OK" : "UNVERIFIED",
      verbatimFields: resultVerbatim ? ["result_text"] : [],
      extraStats: stats,
    });

    if (isError !== true && MUTATING_FILE_TOOLS.has(toolName)) {
      const a1 = cleanBeginArgs && typeof cleanBeginArgs === "object" ? (cleanBeginArgs as Record<string, unknown>) : null;
      const a2 = cleanEndArgs && typeof cleanEndArgs === "object" ? (cleanEndArgs as Record<string, unknown>) : null;
      const fp = a1?.file_path ?? a1?.path ?? a2?.file_path ?? a2?.path ?? null;
      if (typeof fp === "string" && fp) {
        const verifiedOk = isError === false;
        emit("file_change", {
          tool_call_id: id || null,
          parent_tool_call_id: parentToolCallId,
          tool_name: toolName,
          file_path: fp,
          file_op: toolName === "write" ? "write" : "edit",
          file_evidence_level: verifiedOk ? "TOOL_REPORTED_OK" : "REQUESTED",
        }, { verificationStatus: verifiedOk ? "TOOL_REPORTED_OK" : "UNVERIFIED" });
      }
    }
  }, { allowCleanupWhenSuppressed: true }));

  pi.on("turn_end", safeHandler("turn_end", (event: any) => {
    const turnIdx = (typeof event?.turnIndex === "number" && Number.isInteger(event.turnIndex)) ? event.turnIndex : turnCounter;
    emit("turn_end", {
      turn_index: turnIdx,
      tool_result_count: Array.isArray(event?.toolResults) ? event.toolResults.length : 0,
    });
    turnActive = false;
    currentTurnId = null;
    currentTurnOccurrenceId = null;
  }));

  pi.on("session_compact", safeHandler("session_compact", (event: any) => {
    emit("session_compact", { from_extension: Boolean(event?.fromExtension) });
  }));

  pi.on("agent_settled", safeHandler("agent_settled", (event: any) => {
    if (typeof event?.aborted !== "boolean") {
      emit("unknown_event", { raw_event_type: "agent_settled", missing_required_field: "aborted", dream_trigger_candidate: false });
    } else {
      emit("agent_settled", { aborted: event.aborted, dream_trigger_candidate: !event.aborted });
    }
    turnActive = false;
    currentTurnId = null;
    currentTurnOccurrenceId = null;
    while (instanceMissingDispatches.length > 0) {
      const mkey = instanceMissingDispatches.pop()!;
      instanceDispatches.delete(mkey);
      procState.activeSubagentDispatches.delete(mkey);
    }
    syncParentEnvHints();
    try { updateRegistrySummarySafe(); } catch { /* fail-open snapshot refresh */ }
  }));

  pi.on("session_shutdown", safeHandler("session_shutdown", (event: any) => {
    if (!isRecordingBlocked()) {
      emit("session_shutdown", {
        reason: typeof event?.reason === "string" ? event.reason : "quit",
        total_hidden_reasoning_filtered: totalHiddenReasoningFiltered,
      });
    }
    // Refresh final validRecordCount snapshot in SQLite EVEN when suppressed (if not corrupt/disabled)! (R3-P1-10)
    if (!procState.permanentlyDisabled && !instanceDisabled) {
      try { updateRegistrySummarySafe(); } catch { /* fail-open on shutdown */ }
    }
    turnActive = false;
    currentTurnId = null;
    currentTurnOccurrenceId = null;
    cleanupRuntimeHandles({ processWide: false });
  }, { allowCleanupWhenSuppressed: true }));

  if (typeof pi.registerCommand === "function") {
    pi.registerCommand("prc", {
      description: "Project Runtime Console capture status: /prc [status|path|disable]",
      handler: async (args: string, ctx: any) => {
        const sub = String(args || "status").trim().toLowerCase();
        if (sub === "disable") {
          markDisabled("user_command_disable", undefined, { processWide: true });
          ctx?.ui?.notify?.("PRC capture disabled for this process.", "info");
        } else if (sub === "path") {
          ctx?.ui?.notify?.(eventsFile || "PRC capture not started yet.", "info");
        } else {
          const msg = (procState.permanentlyDisabled || instanceDisabled)
            ? `PRC capture DISABLED (${procState.disabledReason || "instance_disabled"})`
            : `PRC capture ACTIVE (${validRecordCount} valid events, ${streamIntegrity}) → ${eventsFile || "pending"}`;
          ctx?.ui?.notify?.(msg, "info");
        }
      },
    });
  }
}
