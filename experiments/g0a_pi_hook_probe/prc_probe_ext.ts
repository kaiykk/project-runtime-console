import * as crypto from "node:crypto";
import * as fs from "node:fs";
import * as path from "node:path";

/**
 * PRC G0a Hardened Probe Extension for Pi 1.10.0 (@earendil-works/pi-coding-agent) — T00-R3
 *
 * Architectural invariants:
 *  1. Sanitize-First pipeline: `args` and `result` are deeply sanitized ONCE before ANY derived
 *     field (`dispatch_prompt`, `result_text`, `subagent_details`, `file_path`) is extracted.
 *  2. Immutable process birth origin stored on `globalThis[Symbol.for("prc.process.origin")]`
 *     plus append-log recovery (`recordOrdinal`, `byteOffset`, `turnCounter`) guarantees that
 *     re-instantiating the extension on Pi `reload` NEVER duplicates `turn_occurrence_id` or
 *     loses a child process's `pi:child:*` identity & `PROVISIONAL` lineage.
 *  3. Unified case-insensitive HIDDEN_REASONING_TOKENS checked on BOTH `type` AND object keys.
 *  4. Concurrent subagent dispatch ref-tracking clears ambiguous process env hints.
 */

const HIDDEN_REASONING_TOKENS = new Set([
  "thinking",
  "think",
  "redacted_thinking",
  "reasoning",
  "reasoning_content",
  "agent_reasoning",
  "thinkingsignature",
  "encrypted_content",
]);
const MUTATING_FILE_TOOLS = new Set(["write", "edit"]);
const MAX_STRING_LEN = 8000;

const SAFE_SECRET_PATTERNS: Array<[RegExp, string]> = [
  [/\b(sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{12,}|github_pat_[A-Za-z0-9_]{12,}|AKIA[0-9A-Z]{16})\b/g, "<redacted:credential>"],
  [/\b(bearer)\s+[A-Za-z0-9._~+/=-]{16,}/gi, "$1 <redacted>"],
  [/-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----/g, "<redacted:pem>"],
];

const PROCESS_ORIGIN_SYMBOL = Symbol.for("prc.process.origin.v1");

interface ProcessOrigin {
  pid: number;
  isChildProcess: boolean;
  inheritedParentRunId: string;
  inheritedParentDir: string;
  inheritedDispatchId: string;
}

function getOrCaptureProcessOrigin(): ProcessOrigin {
  const g = globalThis as Record<symbol, unknown>;
  const existing = g[PROCESS_ORIGIN_SYMBOL] as ProcessOrigin | undefined;
  if (existing && existing.pid === process.pid) {
    return existing;
  }
  const inheritedParentRunId = process.env.PRC_PARENT_RUN_ID || "";
  const inheritedParentDir = process.env.PRC_PARENT_RUN_DIR || "";
  const inheritedDispatchId = process.env.PRC_PARENT_DISPATCH_ID || "";
  const inheritedFromPid = process.env.PRC_PARENT_PID || "";
  const isChildProcess = Boolean(inheritedParentDir && inheritedFromPid && inheritedFromPid !== String(process.pid));
  const origin: ProcessOrigin = Object.freeze({
    pid: process.pid,
    isChildProcess,
    inheritedParentRunId,
    inheritedParentDir,
    inheritedDispatchId,
  });
  Object.defineProperty(g, PROCESS_ORIGIN_SYMBOL, {
    value: origin,
    writable: false,
    configurable: true,
    enumerable: false,
  });
  return origin;
}

export interface SanitizeStats {
  omittedHiddenReasoning: number;
  redacted: boolean;
  truncated: boolean;
}

function isHiddenToken(token: unknown): boolean {
  return typeof token === "string" && HIDDEN_REASONING_TOKENS.has(token.trim().toLowerCase());
}

export function sanitizeValue(val: unknown, stats: SanitizeStats, depth = 0): unknown {
  if (depth > 16) {
    stats.truncated = true;
    return "[max_depth_truncated]";
  }
  if (val === null || val === undefined) return val;
  if (typeof val === "string") {
    let s = val;
    for (const [pat, repl] of SAFE_SECRET_PATTERNS) {
      const next = s.replace(pat, repl);
      if (next !== s) {
        stats.redacted = true;
        s = next;
      }
    }
    if (s.length > MAX_STRING_LEN) {
      stats.truncated = true;
      s = s.slice(0, MAX_STRING_LEN) + `...[truncated ${s.length - MAX_STRING_LEN}]`;
    }
    return s;
  }
  if (typeof val !== "object") return val;

  if (Array.isArray(val)) {
    const out: unknown[] = [];
    for (const item of val) {
      if (item && typeof item === "object" && !Array.isArray(item)) {
        if (isHiddenToken((item as Record<string, unknown>).type)) {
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
    if (isHiddenToken(k)) {
      if (v !== undefined && v !== null && v !== "") stats.omittedHiddenReasoning += 1;
      continue;
    }
    const sv = sanitizeValue(v, stats, depth + 1);
    if (sv !== undefined) clean[k] = sv;
  }
  return clean;
}

export function extractCleanTextFromSanitized(cleanContent: unknown): string {
  if (typeof cleanContent === "string") return cleanContent;
  if (!Array.isArray(cleanContent)) return "";
  const parts: string[] = [];
  for (const item of cleanContent) {
    if (!item || typeof item !== "object") continue;
    const obj = item as Record<string, unknown>;
    if (obj.type === "text" && typeof obj.text === "string") {
      parts.push(obj.text);
    }
  }
  return parts.join("\n");
}

function recoverLogState(filePath: string): { lines: number; bytes: number; maxTurnOcc: number; lastTurnOccId: string | null } {
  if (!fs.existsSync(filePath)) {
    return { lines: 0, bytes: 0, maxTurnOcc: 0, lastTurnOccId: null };
  }
  const buf = fs.readFileSync(filePath);
  const raw = buf.toString("utf-8");
  const splitLines = raw.split("\n").filter((l) => l.length > 0);
  let maxTurnOcc = 0;
  let lastTurnOccId: string | null = null;
  for (const line of splitLines) {
    try {
      const parsed = JSON.parse(line);
      const occ = parsed?.identity?.turn_occurrence_id;
      if (typeof occ === "string") {
        lastTurnOccId = occ;
        const m = /:occ(\d+)$/.exec(occ);
        if (m) maxTurnOcc = Math.max(maxTurnOcc, Number(m[1]));
      }
    } catch {
      /* ignore corrupt trailing line */
    }
  }
  return { lines: splitLines.length, bytes: buf.byteLength, maxTurnOcc, lastTurnOccId };
}

export default function prcProbeExtension(pi: any) {
  if (process.env.PRC_LLM_INVOKED === "1" || process.env.PRC_DISABLE === "1") {
    return;
  }

  // Immutable per-process birth origin: survives fresh extension re-instantiation on Pi reload!
  const origin = getOrCaptureProcessOrigin();
  const isChildProcess = origin.isChildProcess;
  const inheritedParentRunId = origin.inheritedParentRunId;
  const inheritedParentDir = origin.inheritedParentDir;
  const inheritedDispatchId = origin.inheritedDispatchId;

  const outRoot = process.env.PRC_G0A_OUT_DIR || "/tmp/prc-g0a-out";
  let disabled = false;
  let disabledReason: string | null = null;
  let sessionId = "";
  let runId = "";
  let sourceId = "";
  let runDir = "";
  let fd: number | null = null;
  let recordOrdinal = 0;
  let currentBytes = 0;
  let turnCounter = 0;
  let currentTurnOccurrenceId: string | null = null;
  let currentCwd = "";
  let totalHiddenReasoningFiltered = 0;
  const toolStarts = new Map<string, { ts: number; cleanArgs: unknown; toolName: string }>();
  const activeSubagentDispatches = new Set<string>();

  function syncDispatchEnvHint() {
    if (activeSubagentDispatches.size === 1) {
      process.env.PRC_PARENT_DISPATCH_ID = Array.from(activeSubagentDispatches)[0];
    } else {
      delete process.env.PRC_PARENT_DISPATCH_ID;
    }
  }

  function markDisabled(reason: string, err?: unknown) {
    if (disabled) return;
    disabled = true;
    disabledReason = `${reason}${err ? " :: " + String(err) : ""}`;
    if (fd !== null) {
      try { fs.closeSync(fd); } catch { /* ignore */ }
      fd = null;
    }
    try {
      process.stderr.write(`[prc-probe] fail-open disabled: ${disabledReason}\n`);
    } catch { /* ignore */ }
  }

  function safeHandler(name: string, fn: (event: any, ctx?: any) => any) {
    return (event: any, ctx?: any) => {
      if (disabled) return;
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

  function emit(
    type: string,
    payload: Record<string, unknown>,
    opts: {
      epistemicOrigin?: "NATIVE_OBSERVED" | "AGENT_SELF_REPORT" | "DERIVED_LOCAL";
      verificationStatus?: "UNVERIFIED" | "TOOL_REPORTED_OK" | "NOT_APPLICABLE";
      provenance?: Record<string, unknown> | null;
      lineage?: Record<string, unknown> | null;
      verbatimFields?: string[];
      extraStats?: SanitizeStats;
    } = {}
  ) {
    if (disabled || fd === null) return;
    try {
      const stats: SanitizeStats = opts.extraStats ?? { omittedHiddenReasoning: 0, redacted: false, truncated: false };
      const cleanPayload = (sanitizeValue(payload, stats) ?? {}) as Record<string, unknown>;
      totalHiddenReasoningFiltered += stats.omittedHiddenReasoning;

      const now = Date.now();
      const ordinal = recordOrdinal;
      const lineNum = ordinal + 1;
      const byteOffset = currentBytes;
      const eventId = `${sourceId}:e${ordinal}`;

      const envelope = {
        schema_version: "prc.events.v1",
        event_id: eventId,
        record_ordinal: ordinal,
        source: {
          source_id: sourceId,
          provider: "pi",
          provider_version: process.env.PRC_PI_VERSION || "1.10.0",
          ingest_mode: "live_extension",
          source_sha256: null,
          integrity: "COMPLETE",
        },
        identity: {
          project_id: currentCwd ? path.basename(currentCwd) : null,
          run_id: runId,
          session_id: sessionId,
          agent_id: isChildProcess ? sessionId : "root",
          turn_id: turnCounter > 0 ? String(turnCounter) : null,
          turn_occurrence_id: currentTurnOccurrenceId,
        },
        timing: {
          ts_utc: new Date(now).toISOString(),
          ts_ms: now,
          raw_ts: now,
          ts_status: "EXACT",
        },
        type,
        lineage: opts.lineage ?? null,
        provenance: opts.provenance ?? null,
        epistemic: {
          origin: opts.epistemicOrigin ?? "NATIVE_OBSERVED",
          verification_status: opts.verificationStatus ?? "NOT_APPLICABLE",
        },
        privacy: {
          redacted: stats.redacted,
          truncated: stats.truncated,
          omitted_hidden_reasoning: stats.omittedHiddenReasoning,
          encrypted_payload: false,
          unavailable_reason: null,
        },
        evidence: {
          source_id: sourceId,
          line: lineNum,
          byte_offset: byteOffset,
          sanitized_payload_sha256: crypto.createHash("sha256").update(JSON.stringify(cleanPayload)).digest("hex"),
          verbatim_fields: opts.verbatimFields ?? [],
        },
        payload: cleanPayload,
      };

      const serialized = JSON.stringify(envelope) + "\n";
      const buf = Buffer.from(serialized, "utf-8");
      fs.writeSync(fd, buf);
      recordOrdinal += 1;
      currentBytes += buf.byteLength;
    } catch (err) {
      markDisabled("emit", err);
    }
  }

  if (typeof pi.__prcRegisterDiag === "function") {
    pi.__prcRegisterDiag(() => ({
      disabled,
      disabledReason,
      recordOrdinal,
      turnCounter,
      runDir,
      isChildProcess,
      sourceId,
      activeDispatchEnv: process.env.PRC_PARENT_DISPATCH_ID ?? null,
      activeSubagentCount: activeSubagentDispatches.size,
    }));
  }

  pi.on("session_start", safeHandler("session_start", (event: any, ctx: any) => {
    const sessionFile = ctx?.sessionManager?.getSessionFile?.() ?? null;
    const reason = String(event?.reason || "startup");
    currentCwd = String(ctx?.cwd || "");
    const isSubagent = isChildProcess && !sessionFile;

    sessionId =
      ctx?.sessionManager?.getSessionId?.() ||
      (sessionFile ? path.basename(sessionFile, ".jsonl") : "") ||
      event?.sessionId ||
      `run-${process.pid}-${Date.now()}`;

    runId = isSubagent ? (inheritedParentRunId || sessionId) : sessionId;
    sourceId = isSubagent ? `pi:child:${sessionId}` : `pi:root:${sessionId}`;

    if (fd !== null) {
      try { fs.closeSync(fd); } catch { /* ignore */ }
      fd = null;
    }

    runDir = isSubagent
      ? path.join(inheritedParentDir, "subagents", sessionId)
      : path.join(outRoot, sessionId);

    fs.mkdirSync(runDir, { recursive: true });
    const eventsFile = path.join(runDir, "events.jsonl");

    // Stateless log-file recovery: preserves monotonic recordOrdinal, byteOffset, AND turnCounter across fresh extension reloads!
    const recovered = recoverLogState(eventsFile);
    recordOrdinal = recovered.lines;
    currentBytes = recovered.bytes;
    turnCounter = recovered.maxTurnOcc;
    currentTurnOccurrenceId = recovered.lastTurnOccId;
    fd = fs.openSync(eventsFile, "a");

    // Export for spawned grandchild subprocesses (current process origin stays immutable in globalThis!)
    process.env.PRC_PARENT_RUN_ID = runId;
    process.env.PRC_PARENT_RUN_DIR = runDir;
    process.env.PRC_PARENT_PID = String(process.pid);

    const lineage = isSubagent
      ? {
          parent_run_id: inheritedParentRunId || null,
          parent_agent_id: inheritedParentRunId ? "root" : null,
          child_agent_id: sessionId,
          dispatch_id: inheritedDispatchId || null,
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
    emit(evType, { reason, cwd: currentCwd, is_subagent: isSubagent, session_file_present: Boolean(sessionFile) }, { lineage });
  }));

  pi.on("input", safeHandler("input", (event: any, ctx: any) => {
    const rawSrc = String(event?.source || "unknown");
    const hasUI = Boolean(ctx?.hasUI);
    const channel =
      rawSrc === "extension" ? "extension"
      : rawSrc === "rpc" ? "rpc"
      : (rawSrc === "interactive" && hasUI) ? "interactive_tty"
      : (rawSrc === "interactive" && !hasUI) ? "cli_print"
      : "unknown";
    const isRelay = channel === "extension" || channel === "rpc";
    emit(
      "user_input",
      { text: typeof event?.text === "string" ? event.text : "" },
      {
        provenance: {
          channel,
          actor: isRelay ? "system" : (channel === "interactive_tty" ? "human" : "unknown"),
          trust_level: channel === "interactive_tty" ? "VERIFIED_HUMAN" : "OBSERVED_RUNTIME",
          is_machine_relay: isRelay,
          relay_reason: isRelay ? `pi_input_source:${rawSrc}` : null,
        },
        verbatimFields: ["text"],
      }
    );
  }));

  pi.on("before_agent_start", safeHandler("before_agent_start", (event: any) => {
    const skills = Array.isArray(event?.systemPromptOptions?.skills)
      ? event.systemPromptOptions.skills.map((s: any) => s?.name).filter(Boolean)
      : [];
    emit("interaction_start", { prompt: typeof event?.prompt === "string" ? event.prompt : "", skills_loaded: skills }, { verbatimFields: ["prompt"] });
  }));

  pi.on("turn_start", safeHandler("turn_start", (event: any) => {
    turnCounter += 1;
    const rawTurn = event?.turnIndex ?? turnCounter;
    currentTurnOccurrenceId = `t${rawTurn}:occ${turnCounter}`;
    emit("turn_start", { turn_index: rawTurn });
  }));

  pi.on("message_end", safeHandler("message_end", (event: any) => {
    const msg = event?.message;
    if (!msg || msg.role !== "assistant") return;
    const stats: SanitizeStats = { omittedHiddenReasoning: 0, redacted: false, truncated: false };
    const cleanMsg = sanitizeValue(msg, stats) as Record<string, unknown> | undefined;
    const text = cleanMsg ? extractCleanTextFromSanitized(cleanMsg.content) : "";
    emit(
      "assistant_message",
      { text, stop_reason: cleanMsg?.stopReason ?? null },
      {
        epistemicOrigin: "AGENT_SELF_REPORT",
        verificationStatus: "UNVERIFIED",
        provenance: { channel: "unknown", actor: "assistant", trust_level: "OBSERVED_RUNTIME", is_machine_relay: false, relay_reason: null },
        verbatimFields: ["text"],
        extraStats: stats,
      }
    );
  }));

  pi.on("tool_execution_start", safeHandler("tool_execution_start", (event: any) => {
    const id = String(event?.toolCallId ?? "");
    const toolName = String(event?.toolName ?? "");
    const stats: SanitizeStats = { omittedHiddenReasoning: 0, redacted: false, truncated: false };
    // SANITIZE-FIRST: sanitize `args` BEFORE storing or deriving anything from it!
    const cleanArgs = sanitizeValue(event?.args ?? null, stats) ?? null;
    toolStarts.set(id, { ts: Date.now(), cleanArgs, toolName });
    if (toolName === "subagent" && id) {
      activeSubagentDispatches.add(id);
      syncDispatchEnvHint();
    }
    emit("tool_start", { tool_call_id: id, tool_name: toolName, args: cleanArgs }, { extraStats: stats });
  }));

  pi.on("tool_execution_end", safeHandler("tool_execution_end", (event: any) => {
    const id = String(event?.toolCallId ?? "");
    const begin = toolStarts.get(id);
    toolStarts.delete(id);
    const toolName = String(event?.toolName ?? begin?.toolName ?? "");
    const durationMs = begin ? Date.now() - begin.ts : 0;
    const isError = Boolean(event?.isError);
    const stats: SanitizeStats = { omittedHiddenReasoning: 0, redacted: false, truncated: false };

    // SANITIZE-FIRST: ALL derived fields (`result_text`, `dispatch_prompt`, `subagent_details`, `file_path`)
    // MUST read EXCLUSIVELY from `cleanResult` and `cleanArgs`!
    const cleanResult = sanitizeValue(event?.result ?? null, stats) ?? null;
    const cleanEndArgs = sanitizeValue(event?.args ?? null, stats) ?? null;
    const cleanBeginArgs = begin?.cleanArgs ?? null;

    let resultText = "";
    if (typeof cleanResult === "string") {
      resultText = cleanResult;
    } else if (cleanResult && typeof cleanResult === "object" && !Array.isArray(cleanResult)) {
      resultText = extractCleanTextFromSanitized((cleanResult as Record<string, unknown>).content);
    }

    const payload: Record<string, unknown> = {
      tool_call_id: id,
      tool_name: toolName,
      duration_ms: durationMs,
      is_error: isError,
      result_text: resultText || null,
      result_sanitized: cleanResult,
    };

    if (toolName === "subagent") {
      if (id) activeSubagentDispatches.delete(id);
      syncDispatchEnvHint();
      const argsObj = cleanBeginArgs && typeof cleanBeginArgs === "object" && !Array.isArray(cleanBeginArgs)
        ? (cleanBeginArgs as Record<string, unknown>)
        : null;
      const taskText = typeof argsObj?.task === "string" ? argsObj.task : null;
      payload.dispatch_prompt = taskText;
      payload.dispatch_status = taskText ? "PLAINTEXT" : "UNAVAILABLE";
      const resObj = cleanResult && typeof cleanResult === "object" && !Array.isArray(cleanResult)
        ? (cleanResult as Record<string, unknown>)
        : null;
      payload.subagent_details = resObj?.details ?? null;
    }

    emit("tool_end", payload, {
      verificationStatus: isError ? "UNVERIFIED" : "TOOL_REPORTED_OK",
      verbatimFields: resultText ? ["result_text"] : [],
      extraStats: stats,
    });

    if (!isError && MUTATING_FILE_TOOLS.has(toolName)) {
      const a1 = cleanBeginArgs && typeof cleanBeginArgs === "object" ? (cleanBeginArgs as Record<string, unknown>) : null;
      const a2 = cleanEndArgs && typeof cleanEndArgs === "object" ? (cleanEndArgs as Record<string, unknown>) : null;
      const fp = a1?.file_path ?? a1?.path ?? a2?.file_path ?? a2?.path ?? null;
      if (typeof fp === "string" && fp) {
        emit("file_change", {
          tool_call_id: id,
          tool_name: toolName,
          file_path: fp,
          file_op: toolName === "write" ? "write" : "edit",
          file_evidence_level: "TOOL_REPORTED_OK",
        }, { verificationStatus: "TOOL_REPORTED_OK" });
      }
    }
  }));

  pi.on("turn_end", safeHandler("turn_end", (event: any) => {
    emit("turn_end", {
      turn_index: event?.turnIndex ?? turnCounter,
      tool_result_count: Array.isArray(event?.toolResults) ? event.toolResults.length : 0,
    });
  }));

  pi.on("agent_settled", safeHandler("agent_settled", (event: any) => {
    const aborted = Boolean(event?.aborted);
    emit("agent_settled", { aborted, dream_trigger_candidate: !aborted });
  }));

  pi.on("session_shutdown", safeHandler("session_shutdown", (event: any) => {
    emit("session_shutdown", {
      reason: event?.reason ?? "quit",
      total_hidden_reasoning_filtered: totalHiddenReasoningFiltered,
    });
    if (fd !== null) {
      try { fs.closeSync(fd); } catch { /* ignore */ }
      fd = null;
    }
  }));
}
