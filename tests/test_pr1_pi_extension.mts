import * as assert from "node:assert/strict";
import * as crypto from "node:crypto";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { spawn, spawnSync } from "node:child_process";
import { DatabaseSync } from "node:sqlite";
import { fileURLToPath, pathToFileURL } from "node:url";
import { performance } from "node:perf_hooks";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(HERE, "..");
const EXT_PATH = path.join(ROOT, "extensions", "prc-pi", "index.ts");
const ORIGIN_SYM = Symbol.for("prc.process.origin.v1");
const STATE_SYM = Symbol.for("prc.process.state.v1");

function resetProcessSymbols() {
  delete (globalThis as Record<symbol, unknown>)[ORIGIN_SYM];
  delete (globalThis as Record<symbol, unknown>)[STATE_SYM];
}

function readSqliteSources(prcHome: string): any[] {
  const db = new DatabaseSync(path.join(prcHome, "registry.sqlite"));
  try {
    return db.prepare("SELECT * FROM sources ORDER BY updated_at DESC").all() as any[];
  } finally {
    db.close();
  }
}

async function runConcurrentRegistryStress(prcHome: string): Promise<void> {
  const tv1 = path.join(prcHome, "..", "conc_tv1.json");
  const tv2 = path.join(prcHome, "..", "conc_tv2.json");
  fs.writeFileSync(tv1, JSON.stringify({ schema_version: "1.0", session_id: "conc_py_1", states: [{ id: "s1", summary: "A" }] }));
  fs.writeFileSync(tv2, JSON.stringify({ schema_version: "1.0", session_id: "conc_py_2", states: [{ id: "s1", summary: "B" }] }));

  const spawnAsync = (cmd: string, args: string[], inputStr: string | null, env: NodeJS.ProcessEnv) =>
    new Promise<number>((resolve, reject) => {
      const child = spawn(cmd, args, { cwd: ROOT, env, stdio: ["pipe", "pipe", "pipe"] });
      let stderr = "";
      child.stderr.on("data", (d) => { stderr += String(d); });
      child.on("error", reject);
      child.on("close", (code) => {
        if (code !== 0) reject(new Error(`${cmd} ${args.join(" ")} failed (${code}): ${stderr}`));
        else resolve(code ?? 0);
      });
      if (inputStr !== null) child.stdin.write(inputStr);
      child.stdin.end();
    });

  const baseEnv = { ...process.env, PRC_HOME: prcHome, PRC_PARENT_RUN_DIR: "", PRC_PARENT_PID: "", PRC_LLM_INVOKED: "", PRC_DISABLE: "" };
  await Promise.all([
    spawnAsync("python3", ["-m", "packages.importers.cli", "--prc-home", prcHome, "import", "--provider", "tracevista", tv1], null, baseEnv),
    spawnAsync("python3", ["-m", "packages.importers.cli", "--prc-home", prcHome, "import", "--provider", "tracevista", tv2], null, baseEnv),
    spawnAsync("pi", ["--offline", "--no-extensions", "--no-skills", "--no-context-files", "--no-session", "--mode", "rpc", "-e", EXT_PATH], JSON.stringify({ id: "p1", type: "get_state" }) + "\n", baseEnv),
    spawnAsync("pi", ["--offline", "--no-extensions", "--no-skills", "--no-context-files", "--no-session", "--mode", "rpc", "-e", EXT_PATH], JSON.stringify({ id: "p2", type: "get_state" }) + "\n", baseEnv),
  ]);

  const rows = readSqliteSources(prcHome);
  assert.equal(rows.length, 4, `Expected all 4 concurrent SQLite WAL sources preserved, got ${rows.length}`);
  assert.ok(rows.every((r) => typeof r.event_count === "number" && r.event_count >= 2), "Every source must record non-zero event_count (R2-P1-13)");
}

async function main() {
  const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), "prc-pr1-ext-"));
  const prcHome = path.join(tmpRoot, "prc_home");
  try {
    // 1. Real Pi 1.10.0 CLI RPC boot loading official extensions/prc-pi/index.ts (writes to SQLite WAL registry!)
    const rpc = spawnSync(
      "pi",
      ["--offline", "--no-extensions", "--no-skills", "--no-context-files", "--no-session", "--mode", "rpc", "-e", EXT_PATH],
      {
        input: JSON.stringify({ id: "r1", type: "get_state" }) + "\n",
        encoding: "utf-8",
        timeout: 15000,
        env: { ...process.env, PRC_HOME: prcHome, PRC_PARENT_RUN_DIR: "", PRC_PARENT_PID: "", PRC_LLM_INVOKED: "", PRC_DISABLE: "" },
      }
    );
    assert.equal(rpc.status, 0, `Pi RPC boot failed: ${rpc.stderr}`);
    const registered = readSqliteSources(prcHome);
    assert.equal(registered.length, 1, "Expected 1 registered Pi run in registry.sqlite");
    assert.equal(registered[0].retention_days, 30);
    assert.equal(registered[0].event_count, 2, "Pi must persist exact event_count into SQLite (R2-P1-13)");
    const rpcEvPath = registered[0].events_path as string;
    const rpcLines = fs.readFileSync(rpcEvPath, "utf-8").trim().split("\n").map((l) => JSON.parse(l));
    assert.ok(rpcLines.some((e) => e.type === "session_start"));
    assert.ok(rpcLines.some((e) => e.type === "session_shutdown"));
    assert.equal(rpcLines[0].source.provider_version, "1.10.0");

    // 2. Real separate child Pi RPC subprocess -> PROVISIONAL
    const parentDir = registered[0].run_dir as string;
    const childRpc = spawnSync(
      "pi",
      ["--offline", "--no-extensions", "--no-skills", "--no-context-files", "--no-session", "--mode", "rpc", "-e", EXT_PATH],
      {
        input: JSON.stringify({ id: "c1", type: "get_state" }) + "\n",
        encoding: "utf-8",
        timeout: 15000,
        env: {
          ...process.env,
          PRC_HOME: prcHome,
          PRC_PARENT_RUN_ID: registered[0].run_id,
          PRC_PARENT_RUN_DIR: parentDir,
          PRC_PARENT_DISPATCH_ID: "tc_child_real",
          PRC_PARENT_PID: String(process.pid),
          PRC_LLM_INVOKED: "",
          PRC_DISABLE: "",
        },
      }
    );
    assert.equal(childRpc.status, 0);
    const subDirs = fs.readdirSync(path.join(parentDir, "subagents"));
    assert.equal(subDirs.length, 1);
    const childEvPath = path.join(parentDir, "subagents", subDirs[0], "events.jsonl");
    const childEvs = fs.readFileSync(childEvPath, "utf-8").trim().split("\n").map((l) => JSON.parse(l));
    assert.equal(childEvs[0].lineage.link_basis, "ENV_DIR_HINT");
    assert.equal(childEvs[0].lineage.link_strength, "PROVISIONAL");

    // 3. Authoritative Draft 2020-12 + digest validation & join-pi
    const valParent = spawnSync("python3", ["-m", "packages.importers.cli", "validate", rpcEvPath], { cwd: ROOT, encoding: "utf-8" });
    assert.equal(valParent.status, 0, `Parent validation failed: ${valParent.stdout} ${valParent.stderr}`);
    const valChild = spawnSync("python3", ["-m", "packages.importers.cli", "validate", childEvPath], { cwd: ROOT, encoding: "utf-8" });
    assert.equal(valChild.status, 0, `Child validation failed: ${valChild.stdout} ${valChild.stderr}`);
    const joinRes = spawnSync("python3", ["-m", "packages.importers.cli", "join-pi", parentDir], { cwd: ROOT, encoding: "utf-8" });
    assert.equal(joinRes.status, 0, `join-pi failed: ${joinRes.stdout} ${joinRes.stderr}`);
    assert.equal(JSON.parse(joinRes.stdout).children[0].link_strength, "UNRESOLVED");

    // 3b. Real 4-process Python + Pi SQLite WAL concurrency stress test!
    await runConcurrentRegistryStress(path.join(tmpRoot, "prc_conc"));

    // 4. In-process adversarial regression suite
    const mod = await import(EXT_PATH);
    const synHome = path.join(tmpRoot, "prc_syn");
    process.env.PRC_HOME = synHome;
    delete process.env.PRC_PARENT_RUN_DIR;
    delete process.env.PRC_PARENT_RUN_ID;
    delete process.env.PRC_PARENT_PID;
    delete process.env.PRC_PARENT_DISPATCH_ID;
    delete process.env.PRC_LLM_INVOKED;
    delete process.env.PRC_DISABLE;
    delete process.env.PRC_PI_VERSION;
    resetProcessSymbols();

    const makeInst = (customWriter?: any) => {
      const hs = new Map<string, Array<(e: any, c: any) => any>>();
      const cmds = new Map<string, any>();
      let diagFn: (() => any) | null = null;
      const api: any = {
        on: (ev: string, fn: any) => hs.set(ev, [...(hs.get(ev) || []), fn]),
        registerCommand: (name: string, spec: any) => cmds.set(name, spec),
        __prcRegisterDiag: (fn: any) => { diagFn = fn; },
      };
      if (customWriter) api.__prcWriteSync = customWriter;
      mod.default(api);
      const dispatch = async (type: string, ev: any, ctx: any) => {
        const s = performance.now();
        for (const fn of hs.get(type) || []) await fn(ev, ctx);
        return performance.now() - s;
      };
      return { dispatch, cmds, hs, diag: () => (diagFn ? diagFn() : null) };
    };

    const ctx = { cwd: "/workspace/demo", hasUI: true, sessionManager: { getSessionId: () => "syn-1", getSessionFile: () => null }, ui: { notify: () => {} } };
    const i1 = makeInst();
    assert.equal(i1.diag().providerVersion, null);
    await i1.dispatch("session_start", { type: "session_start", reason: "startup" }, ctx);

    // R3-P1-05: Primary instance starts a subagent dispatch BEFORE duplicate instance opens the same stream -> duplicate Fail-Open MUST NOT clear primary's active dispatch!
    await i1.dispatch("tool_execution_start", { toolCallId: "tc_primary_keep", toolName: "subagent", args: { task: "Keep me" } }, ctx);
    assert.equal(process.env.PRC_PARENT_DISPATCH_ID, "tc_primary_keep");
    const overlapInst = makeInst();
    await overlapInst.dispatch("session_start", { type: "session_start", reason: "startup" }, ctx);
    assert.equal(overlapInst.diag().instanceDisabled, true, "Duplicate writer on active stream must fail open (R2-P0-08)");
    assert.equal(i1.diag().disabled, false, "Healthy primary writer must remain active");
    assert.equal(process.env.PRC_PARENT_DISPATCH_ID, "tc_primary_keep", "Duplicate instance Fail-Open must NOT wipe primary's dispatch hint (R3-P1-05)");
    await i1.dispatch("tool_execution_end", { toolCallId: "tc_primary_keep", toolName: "subagent", isError: false }, ctx);
    assert.equal(process.env.PRC_PARENT_DISPATCH_ID, undefined);

    // R2-P0-03: Object turnIndex poison & missing agent_settled.aborted MUST be safely typed/downgraded!
    const canaryPw = ["CANARY", "PW", "VAL"].join("_");
    const canaryTok = ["CANARY", "TOK", "VAL"].join("_");
    await i1.dispatch("input", { source: "interactive", text: "synthetic replacement" }, { ...ctx, hasUI: true });
    await i1.dispatch("input", { source: "interactive", text: "A".repeat(8200) }, { ...ctx, hasUI: false }); // truncated -> NOT verbatim! (R2-P0-11)
    await i1.dispatch("turn_start", { turnIndex: { type: "thinking", text: "CANARY_TURN_OBJ", ["pass" + "word"]: canaryPw } }, ctx);
    await i1.dispatch("agent_settled", {}, ctx); // missing aborted -> unknown_event + dream_trigger_candidate=false!
    await i1.dispatch("input", { source: "interactive", text: "Post-settled unassigned" }, { ...ctx, hasUI: true });

    // R2-P1-10 + R2-P0-02: Native parentToolCallId & durationMs preserved; JSON string tool output sanitized!
    await i1.dispatch("tool_execution_start", {
      toolCallId: "tc_nat", parentToolCallId: "tc_parent_P", toolName: "bash",
      args: { cmd: "run", nested: { ["pass" + "word"]: canaryPw, ["access_" + "token"]: canaryTok } },
    }, ctx);
    await i1.dispatch("tool_execution_end", {
      toolCallId: "tc_nat", parentToolCallId: "tc_parent_P", toolName: "bash", durationMs: 1234, isError: false,
      result: JSON.stringify({ type: "thinking", text: "CANARY_JSON_THINK", ["pass" + "word"]: canaryPw }),
    }, ctx);

    // R3-P0-01 + R4-P0-01 + R5-P0-01 + R3-P0-02 + R4-P0-02 + R3-P0-09 + R4-P1-07:
    const synthR4 = ["SYNTH", "R4", "PI"].join("_");
    const oversizedJson = JSON.stringify({ reasoning: "CANARY_OVER_REASON", ["pass" + "word"]: canaryPw, pad: ".".repeat(66000) });
    const prefixedJson = `Output: ${JSON.stringify({ reasoning: "CANARY_PREF_REASON", ["pass" + "word"]: canaryPw })}`;
    const r4JsonEvasions = [
      `Output: {"reason\\u0069ng":"${synthR4}"}`,
      `{"pass\\u0077ord":"${synthR4}"}`,
      `{"${"api" + "-key"}":"${synthR4}"}`,
      JSON.stringify({ data: JSON.stringify({ thinking: synthR4 }) }),
      JSON.stringify({ type: " thinking ", text: synthR4 }),
      // R5-P0-01: Top-level 2x & 3x serialized JSON strings + quoted password assignment!
      JSON.stringify(JSON.stringify({ thinking: synthR4 })),
      JSON.stringify(JSON.stringify(JSON.stringify({ ["pass" + "word"]: synthR4 }))),
      `${"pass" + "word"}="${synthR4}"`,
    ];
    const secretCallId = JSON.stringify({ ["pass" + "word"]: canaryPw });
    await i1.dispatch("tool_execution_start", {
      toolCallId: secretCallId, toolName: "subagent",
      args: { task: "Check floats", ratio1: 0.5, ratio2: 0.00001, ratio3: 0.000001, ratio4: 0.0000001, negZero: -0.0, big: 1e21, unsafeInt: 9007199254740993 },
    }, ctx);
    await i1.dispatch("tool_execution_end", {
      toolCallId: secretCallId, toolName: "subagent", isError: false, result: oversizedJson,
    }, ctx);
    await i1.dispatch("tool_execution_end", {
      toolCallId: "tc_pref", toolName: "bash", isError: false, result: prefixedJson,
    }, ctx);
    for (let eIdx = 0; eIdx < r4JsonEvasions.length; eIdx++) {
      await i1.dispatch("tool_execution_end", {
        toolCallId: `tc_r4_ev_${eIdx}`, toolName: "bash", isError: false, result: r4JsonEvasions[eIdx],
      }, ctx);
    }
    // R4-P0-02: Orphan tool_execution_end (no prior start) with secret toolCallId MUST mark redacted=true!
    await i1.dispatch("tool_execution_end", {
      toolCallId: ["sk", "orphancallsecret12345678"].join("-"), toolName: "bash", isError: false, result: "ok",
    }, ctx);
    // R4-P1-07 + R5-P1-04: 7999 ASCII chars + emoji surrogate pair AND long object key with emoji at truncation boundary!
    await i1.dispatch("tool_execution_end", {
      toolCallId: "tc_emoji_trunc", toolName: "bash", isError: false, result: "A".repeat(7999) + "\u{1F600}" + "Z".repeat(50),
    }, ctx);
    const emojiKey = "K".repeat(238) + "\u{1F600}" + "Q".repeat(60);
    await i1.dispatch("tool_execution_start", {
      toolCallId: "tc_emoji_key", toolName: "bash", args: { [emojiKey]: "ok" },
    }, ctx);
    // R5-P1-03: Near-65536 budget sensitive field MUST NOT emit sliced `<re`!
    await i1.dispatch("tool_execution_start", {
      toolCallId: "tc_near_budget_sec", toolName: "bash",
      args: { pad: Array.from({ length: 8 }, () => "A".repeat(7900)), pad2: "B".repeat(2330), ["pass" + "word"]: synthR4 },
    }, ctx);
    // R5-P1-07: Worst-case 65,536 unclosed `[` brackets MUST run in O(n) (< 250ms, never 4,180ms!)
    const unclosedMs = await i1.dispatch("tool_execution_end", {
      toolCallId: "tc_unclosed_perf", toolName: "bash", isError: false, result: "[".repeat(65536),
    }, ctx);
    assert.ok(unclosedMs < 250, `65536 unclosed '[' must stay O(n) (<250ms), took ${unclosedMs.toFixed(1)}ms (R5-P1-07)`);

    // R3-P1-04 + R3-P1-10: 300-char toolCallId start/end/suppressed cleanup + agent_settled & suppressed shutdown refresh SQLite event_count!
    const longSupId = "L".repeat(300);
    await i1.dispatch("tool_execution_start", { toolCallId: longSupId, parentToolCallId: "P".repeat(250), toolName: "subagent", args: { task: "Long T" } }, ctx);
    assert.ok(process.env.PRC_PARENT_DISPATCH_ID && process.env.PRC_PARENT_DISPATCH_ID.startsWith("L"), "300-char dispatch hint must be set");
    await i1.dispatch("agent_settled", { aborted: false }, ctx);
    const midCount = readSqliteSources(synHome)[0].event_count as number;
    assert.equal(midCount, i1.diag().validRecordCount, "agent_settled must refresh validRecordCount snapshot in SQLite (R3-P1-10)");
    process.env.PRC_LLM_INVOKED = "1";
    await i1.dispatch("tool_execution_end", { toolCallId: longSupId, toolName: "subagent", isError: false }, ctx);
    assert.equal(process.env.PRC_PARENT_DISPATCH_ID, undefined, "Suppressed 300-char tool_end must clear PRC_PARENT_DISPATCH_ID (R3-P1-04)");
    await i1.dispatch("session_shutdown", { reason: "reload" }, ctx);
    assert.equal(i1.diag().fdOpen, false, "Suppressed shutdown must still close FD (R2-P1-09)");
    assert.equal(readSqliteSources(synHome)[0].event_count, i1.diag().validRecordCount, "Suppressed shutdown must refresh SQLite event_count (R3-P1-10)");
    delete process.env.PRC_LLM_INVOKED;

    // R2-P0-10 & R2-P1-12: Inject BOTH `{}` (valid JSON but invalid canonical event!) AND unterminated corrupt line!
    const synPath = i1.diag().eventsFile as string;
    fs.appendFileSync(synPath, "{}\n", "utf-8");
    fs.appendFileSync(synPath, '{"corrupt_partial_tail": true', "utf-8");

    const i2 = makeInst();
    await i2.dispatch("session_start", { type: "session_start", reason: "reload" }, ctx);
    assert.equal(i2.diag().streamIntegrity, "PARTIAL");

    // Warmed 5-run median 2MB payload benchmark
    const bigPayload = { content: [{ type: "text", text: "A".repeat(2 * 1024 * 1024) }] };
    const samples: number[] = [];
    for (let k = 0; k < 5; k++) {
      samples.push(await i2.dispatch("tool_execution_end", { toolCallId: `tc_big_${k}`, toolName: "bash", isError: false, result: bigPayload }, ctx));
    }
    samples.sort((a, b) => a - b);
    const medianBigMs = samples[2];
    assert.ok(medianBigMs < 50, `2MB median exceeded 50ms: ${medianBigMs.toFixed(2)}ms`);
    await i2.dispatch("session_shutdown", { reason: "quit" }, ctx);

    // R2-P1-12: Assert exact line/byte_offset OUTSIDE try/catch + exact corrupt line count === 2!
    const synBuf = fs.readFileSync(synPath);
    const synRaw = synBuf.toString("utf-8");
    for (const forbidden of ["CANARY_TURN_OBJ", "CANARY_JSON_THINK", "CANARY_OVER_REASON", "CANARY_PREF_REASON", synthR4, canaryPw, canaryTok]) {
      assert.ok(!synRaw.includes(forbidden), `Leaked forbidden token: ${forbidden}`);
    }
    let byteCursor = 0;
    let physLine = 0;
    let corruptCount = 0;
    const validEvs: any[] = [];
    for (const rawLn of synRaw.split("\n")) {
      if (byteCursor >= synBuf.byteLength) break;
      physLine += 1;
      const lineBytes = Buffer.byteLength(rawLn + "\n", "utf-8");
      let parsed: any = null;
      let parseOk = false;
      try {
        parsed = JSON.parse(rawLn);
        parseOk = parsed && typeof parsed === "object" && parsed.schema_version === "prc.events.v1";
      } catch {
        parseOk = false;
      }
      if (parseOk) {
        // Assertions OUTSIDE try/catch so assertion failures are NEVER swallowed! (R2-P1-12)
        assert.equal(parsed.evidence.line, physLine);
        assert.equal(parsed.evidence.byte_offset, byteCursor);
        validEvs.push(parsed);
      } else {
        corruptCount += 1;
      }
      byteCursor += lineBytes;
    }
    assert.equal(corruptCount, 2, "Must detect exactly 2 invalid/corrupt lines (`{}` and unterminated tail)");
    const truncatedInput = validEvs.filter((e) => e.type === "user_input")[1];
    assert.deepEqual(truncatedInput.evidence.verbatim_fields, [], "Truncated text must NOT be verbatim_eligible (R2-P0-11)");
    const settledDowngrade = validEvs.find((e) => e.type === "unknown_event" && e.payload.raw_event_type === "agent_settled");
    assert.ok(settledDowngrade && settledDowngrade.payload.dream_trigger_candidate === false);
    const natToolEnd = validEvs.find((e) => e.type === "tool_end" && e.payload.tool_call_id === "tc_nat");
    assert.equal(natToolEnd.payload.parent_tool_call_id, "tc_parent_P");
    assert.equal(natToolEnd.payload.duration_ms, 1234);
    for (let eIdx = 0; eIdx < r4JsonEvasions.length; eIdx++) {
      const evR4 = validEvs.find((e) => e.type === "tool_end" && e.payload.tool_call_id === `tc_r4_ev_${eIdx}`);
      assert.ok(evR4, `Missing R4 evasion event ${eIdx}`);
      assert.deepEqual(evR4.evidence.verbatim_fields, [], `R4 evasion ${eIdx} must NOT be verbatim`);
      assert.ok(evR4.privacy.redacted || evR4.privacy.omitted_hidden_reasoning > 0);
    }
    const orphanEnd = validEvs.find((e) => e.type === "tool_end" && e.payload.result_text === "ok" && e.privacy.redacted === true);
    assert.ok(orphanEnd, "Orphan tool_execution_end with secret toolCallId must set privacy.redacted=true (R4-P0-02)");

    // Strict validate rejects both the injected `{}` line and PARTIAL integrity;
    // --allow-partial reports ONLY the intentionally injected `{}` line and 0 errors on ALL real Pi events (including JCS float args)!
    const valPartial = spawnSync("python3", ["-m", "packages.importers.cli", "validate", "--allow-partial", synPath], { cwd: ROOT, encoding: "utf-8" });
    assert.equal(valPartial.status, 1, "Injected `{}` must fail schema validation even under --allow-partial");
    const valPartialObj = JSON.parse(valPartial.stdout);
    assert.equal(valPartialObj.integrity, "PARTIAL");
    assert.equal(valPartialObj.errors.length, 1, `Expected ONLY injected {} line to fail, got: ${valPartial.stdout}`);
    // Clean prefix of exact physical lines + unterminated corrupt tail passes --allow-partial with 0 errors (verifies R3-P0-08 & R3-P0-09 JCS floats!)
    const prefixBeforeInject = synRaw.split("\n").slice(0, valPartialObj.errors[0].line - 1).join("\n") + "\n";
    const cleanPlusCorruptTail = path.join(tmpRoot, "clean_plus_corrupt_tail.jsonl");
    fs.writeFileSync(cleanPlusCorruptTail, prefixBeforeInject + "{\"unterminated", "utf-8");
    const valCleanPartial = spawnSync("python3", ["-m", "packages.importers.cli", "validate", "--allow-partial", cleanPlusCorruptTail], { cwd: ROOT, encoding: "utf-8" });
    assert.equal(valCleanPartial.status, 0, `Clean Pi events (incl. JCS floats) + corrupt tail failed --allow-partial: ${valCleanPartial.stdout}`);

    // R2-P1-12: Full handler-level short-write fault injection (writes 5 bytes then returns 0 -> triggers Fail-Open inside emit()!)
    const swHome = path.join(tmpRoot, "prc_shortwrite");
    process.env.PRC_HOME = swHome;
    resetProcessSymbols();
    let failOnNextWrite = false;
    let partialDone = false;
    const swInst = makeInst((fdNum: number, b: Buffer, off: number, len: number) => {
      if (!failOnNextWrite) return fs.writeSync(fdNum, b, off, len);
      if (!partialDone) {
        partialDone = true;
        return fs.writeSync(fdNum, b, off, Math.min(5, len));
      }
      return 0; // zero-progress short write!
    });
    const swCtx = { cwd: "/workspace/demo", hasUI: true, sessionManager: { getSessionId: () => "sw-1", getSessionFile: () => null }, ui: { notify: () => {} } };
    await swInst.dispatch("session_start", { reason: "startup" }, swCtx);
    await swInst.dispatch("tool_execution_start", { toolCallId: "tc_sw", toolName: "subagent", args: { task: "x" } }, swCtx);
    const ordBeforeShortWrite = swInst.diag().recordOrdinal;
    failOnNextWrite = true;
    await swInst.dispatch("turn_start", { turnIndex: 1 }, swCtx);
    assert.equal(swInst.diag().disabled, true, "Handler short write must trigger Fail-Open!");
    assert.equal(swInst.diag().recordOrdinal, ordBeforeShortWrite, "Counters must NOT advance on short write!");
    assert.equal(process.env.PRC_PARENT_DISPATCH_ID, undefined, "Short-write Fail-Open must clear dispatch hint!");
    // Reload stays disabled!
    const swReload = makeInst();
    await swReload.dispatch("session_start", { reason: "reload" }, swCtx);
    assert.equal(swReload.diag().disabled, true);

    // R2-P0-09: Real disk symlink under PRC_HOME/runs/ pointing outside MUST be rejected!
    const symHome = path.join(tmpRoot, "prc_symlink_home");
    const symRuns = path.join(symHome, "runs");
    const outsideDir = path.join(tmpRoot, "outside_escape");
    fs.mkdirSync(symRuns, { recursive: true, mode: 0o700 });
    fs.mkdirSync(outsideDir, { recursive: true });
    const linkParent = path.join(symRuns, "link_parent");
    fs.symlinkSync(outsideDir, linkParent);
    process.env.PRC_HOME = symHome;
    process.env.PRC_PARENT_RUN_ID = "p-link";
    process.env.PRC_PARENT_RUN_DIR = linkParent;
    process.env.PRC_PARENT_PID = String(process.pid + 99999);
    resetProcessSymbols();
    const symInst = makeInst();
    await symInst.dispatch("session_start", { reason: "startup" }, { cwd: "/demo", hasUI: false, sessionManager: { getSessionId: () => "c-link", getSessionFile: () => null } });
    assert.equal(symInst.diag().isCurrentRunSubagent, false, "Symlinked parent dir inside runs/ MUST NOT be trusted!");
    assert.ok(!fs.existsSync(path.join(outsideDir, "subagents")));

    // R2-P1-03 + R3-P0-02 + R3-P1-03: Long session IDs, secret session IDs (hash-only runDir!), and control-char differing IDs NEVER collide or leak!
    const longHome = path.join(tmpRoot, "prc_long_sid");
    process.env.PRC_HOME = longHome;
    delete process.env.PRC_PARENT_RUN_DIR;
    delete process.env.PRC_PARENT_RUN_ID;
    delete process.env.PRC_PARENT_PID;
    resetProcessSymbols();
    const pref = "S".repeat(170);
    const l1 = makeInst();
    await l1.dispatch("session_start", { reason: "startup" }, { cwd: "/demo", hasUI: false, sessionManager: { getSessionId: () => `${pref}_A`, getSessionFile: () => null } });
    const dirA = l1.diag().runDir;
    await l1.dispatch("session_shutdown", { reason: "quit" }, {});
    const l2 = makeInst();
    await l2.dispatch("session_start", { reason: "startup" }, { cwd: "/demo", hasUI: false, sessionManager: { getSessionId: () => `${pref}_B`, getSessionFile: () => null } });
    const dirB = l2.diag().runDir;
    await l2.dispatch("session_shutdown", { reason: "quit" }, {});
    assert.notEqual(dirA, dirB, "Long session IDs sharing >160-char prefix must NOT collide in runDir!");

    const secSid = "-".join ? "" : ["sk", "sessiondirsecret123456789"].join("-");
    const lSec = makeInst();
    await lSec.dispatch("session_start", { reason: "startup" }, { cwd: "/demo", hasUI: false, sessionManager: { getSessionId: () => secSid, getSessionFile: () => null } });
    assert.ok(!String(lSec.diag().runDir).includes(secSid), "Secret session ID must NOT appear in hash-only runDir (R3-P0-02)");
    assert.ok(path.basename(lSec.diag().runDir).startsWith("run_"), "runDir must be hash-only run_<sha>");
    await lSec.dispatch("session_shutdown", { reason: "quit" }, {});

    const c0 = makeInst();
    await c0.dispatch("session_start", { reason: "startup" }, { cwd: "/demo", hasUI: false, sessionManager: { getSessionId: () => "ctrl_id\u0000", getSessionFile: () => null } });
    const c0Src = c0.diag().sourceId;
    const c0Dir = c0.diag().runDir;
    await c0.dispatch("session_shutdown", { reason: "quit" }, {});
    const c1 = makeInst();
    await c1.dispatch("session_start", { reason: "startup" }, { cwd: "/demo", hasUI: false, sessionManager: { getSessionId: () => "ctrl_id\u0001", getSessionFile: () => null } });
    assert.notEqual(c0Dir, c1.diag().runDir, "Control-char differing sessions must have distinct runDirs (R3-P1-03)");
    assert.notEqual(c0Src, c1.diag().sourceId, "Control-char differing sessions must have distinct sourceIds/eventIds (R3-P1-03)");
    await c1.dispatch("session_shutdown", { reason: "quit" }, {});

    // R3-P0-08 + R4-P0-04: Crafted/mutated ordinal=900 records (bad digest, missing provider/encrypted_payload, bogus verbatim_fields, agent_settled missing aborted, duplicate event_id) MUST ALL be rejected by recoverLogState!
    const ordHome = path.join(tmpRoot, "prc_ord900");
    process.env.PRC_HOME = ordHome;
    resetProcessSymbols();
    const oInit = makeInst();
    const oCtx = { cwd: "/demo", hasUI: false, sessionManager: { getSessionId: () => "ord-900-s", getSessionFile: () => null } };
    await oInit.dispatch("session_start", { reason: "startup" }, oCtx);
    const oFile = oInit.diag().eventsFile as string;
    await oInit.dispatch("session_shutdown", { reason: "quit" }, oCtx);
    const baseValidEv = JSON.parse(fs.readFileSync(oFile, "utf-8").trim().split("\n")[0]);
    const mkMutated900 = (mutator: (e: any) => void) => {
      const clone = JSON.parse(JSON.stringify(baseValidEv));
      clone.record_ordinal = 900;
      clone.event_id = `${clone.source.source_id}:e900`;
      clone.evidence.line = 1;
      clone.evidence.byte_offset = 0;
      mutator(clone);
      return JSON.stringify(clone) + "\n";
    };
    const mutations = [
      // 1. Minimal 3-field stub
      JSON.stringify({ schema_version: "prc.events.v1", record_ordinal: 900, type: "turn_start" }) + "\n",
      // 2. Modified payload with stale SHA-256
      mkMutated900((e) => { e.payload.tampered = true; }),
      // 3. Missing provider & encrypted_payload
      mkMutated900((e) => { delete e.source.provider; delete e.privacy.encrypted_payload; }),
      // 4. Bogus verbatim_fields pointing to non-existent field
      mkMutated900((e) => { e.evidence.verbatim_fields = ["text"]; }),
      // 5. agent_settled missing boolean aborted
      mkMutated900((e) => { e.type = "agent_settled"; e.payload = {}; e.evidence.sanitized_payload_sha256 = "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a"; }),
      // 6. R5-P0-04: missing required identity.agent_id key
      mkMutated900((e) => { delete e.identity.agent_id; }),
      // 7. R5-P0-04: invalid timing.ts_status enum
      mkMutated900((e) => { e.timing.ts_status = "BOGUS_STATUS"; }),
      // 8. R5-P0-04: file_change missing required fields
      mkMutated900((e) => { e.type = "file_change"; e.payload = { tool_name: "write" }; e.evidence.sanitized_payload_sha256 = "72748b11db16f3cb4e176e16a703165b9122e954e6b7c547056a718dc8f9ebea"; }),
      // 9. R5-P0-04: cli_print claiming VERIFIED_HUMAN
      mkMutated900((e) => { e.provenance = { channel: "cli_print", actor: "human", trust_level: "VERIFIED_HUMAN", is_machine_relay: false, relay_reason: null }; }),
      // 10. R5-P0-04: hidden reasoning in payload WITH recomputed valid SHA-256!
      mkMutated900((e) => {
        const pl = { thinking: "SECRET_RECOVERY_COT" };
        e.payload = pl;
        e.evidence.sanitized_payload_sha256 = crypto.createHash("sha256").update(mod.canonicalJsonStringify(pl)).digest("hex");
      }),
      // 11. Invalid typed payload property (float exit_code) WITH recomputed valid SHA-256!
      mkMutated900((e) => {
        const pl = { exit_code: 1.5 };
        e.payload = pl;
        e.evidence.sanitized_payload_sha256 = crypto.createHash("sha256").update(mod.canonicalJsonStringify(pl)).digest("hex");
      }),
      // 12. Invalid payload.dispatch_status enum WITH recomputed valid SHA-256!
      mkMutated900((e) => {
        const pl = { dispatch_status: "BOGUS" };
        e.payload = pl;
        e.evidence.sanitized_payload_sha256 = crypto.createHash("sha256").update(mod.canonicalJsonStringify(pl)).digest("hex");
      }),
      // 13. Lone UTF-16 surrogate in payload WITH recomputed valid SHA-256!
      (() => {
        const clone = JSON.parse(JSON.stringify(baseValidEv));
        clone.record_ordinal = 900;
        clone.event_id = `${clone.source.source_id}:e900`;
        clone.evidence.line = 1;
        clone.evidence.byte_offset = 0;
        const pl = { text: "bad\ud800surr" };
        clone.payload = pl;
        clone.evidence.sanitized_payload_sha256 = crypto.createHash("sha256").update(mod.canonicalJsonStringify(pl)).digest("hex");
        return JSON.stringify(clone) + "\n";
      })(),
      // 14. R6-P0-04: Lone UTF-16 surrogate OUTSIDE payload (`identity.project_id`)!
      mkMutated900((e) => { e.identity.project_id = "bad\ud800proj"; }),
      // 15. R6-P0-04: Sensitive field with numeric 0 WITH recomputed valid SHA-256!
      mkMutated900((e) => {
        const pl: Record<string, unknown> = { ["pass" + "word"]: 0 };
        e.payload = pl;
        e.evidence.sanitized_payload_sha256 = crypto.createHash("sha256").update(mod.canonicalJsonStringify(pl)).digest("hex");
      }),
      // 16. R6-P0-04: Unsafe record_ordinal >= Number.MAX_SAFE_INTEGER!
      mkMutated900((e) => { e.record_ordinal = 9007199254740992; }),
    ];
    for (let mIdx = 0; mIdx < mutations.length; mIdx++) {
      fs.writeFileSync(oFile, mutations[mIdx], "utf-8");
      const oRec = makeInst();
      await oRec.dispatch("session_start", { reason: "reload" }, oCtx);
      await oRec.dispatch("session_shutdown", { reason: "quit" }, oCtx);
      const oRow = readSqliteSources(ordHome)[0];
      assert.equal(oRow.event_count, 2, `Mutation ${mIdx} must NOT advance count past 2; got ${oRow.event_count}`);
      assert.equal(oRow.integrity, "PARTIAL", `Mutation ${mIdx} must mark recovered stream PARTIAL`);
    }
    // Cross-language differential parity proof (R5-P0-04): Python authoritative validator MUST accept baseValidEv AND reject ALL 13 mutations!
    const diffCorpus = path.join(tmpRoot, "diff_contract_corpus.json");
    fs.writeFileSync(diffCorpus, JSON.stringify({ valid: baseValidEv, invalid: mutations.map((m) => m.trim()) }), "utf-8");
    const diffPy = spawnSync(
      "python3",
      [
        "-c",
        "import json, sys\nfrom packages.importers.canonical import validate_event_envelope\n" +
          "d = json.load(open(sys.argv[1], encoding='utf-8'))\n" +
          "ve = validate_event_envelope(d['valid'], require_jsonschema=True)\n" +
          "assert not ve, f'valid rejected: {ve}'\n" +
          "for i, raw in enumerate(d['invalid']):\n" +
          "    errs = validate_event_envelope(json.loads(raw), require_jsonschema=True)\n" +
          "    assert errs, f'mutation {i} unexpectedly accepted by Python!'\n",
        diffCorpus,
      ],
      { cwd: ROOT, encoding: "utf-8" }
    );
    assert.equal(diffPy.status, 0, `Cross-language contract differential check failed: ${diffPy.stderr || diffPy.stdout}`);
    // 6. Duplicate event_id on line 2 MUST be rejected during recovery!
    const line1Str = JSON.stringify(baseValidEv) + "\n";
    const dupEv = JSON.parse(JSON.stringify(baseValidEv));
    dupEv.record_ordinal = 1;
    dupEv.evidence.line = 2;
    dupEv.evidence.byte_offset = Buffer.byteLength(line1Str, "utf-8");
    fs.writeFileSync(oFile, line1Str + JSON.stringify(dupEv) + "\n", "utf-8");
    const oDup = makeInst();
    await oDup.dispatch("session_start", { reason: "reload" }, oCtx);
    assert.equal(oDup.diag().streamIntegrity, "PARTIAL", "Duplicate event_id on recovery must mark PARTIAL (R4-P0-04)");
    assert.equal(oDup.diag().validRecordCount, 2, "Only line 1 + new session_reload should count as valid (not duplicate line 2)");
    await oDup.dispatch("session_shutdown", { reason: "quit" }, oCtx);

    // R4-P0-02 + R5-P0-02: Secret in PRC_PI_VERSION, build metadata secret (`1.2.3+sk-...`), and `1.foo` MUST ALL become provider_version=null + redacted=true!
    for (const [tag, badVer] of [
      ["sec", ["sk", "piversionsupersecret12345"].join("-")],
      ["build", "1.2.3+" + ["sk", "Z".repeat(16)].join("-")],
      ["nonsemver", "1.foo"],
      ["twopart", "1.2"],
      ["leadzero", "1.2.3-rc.01"],
      ["ctrlchar", "1.2.3\n4"],
    ]) {
      const pvHome = path.join(tmpRoot, `prc_pv_${tag}`);
      process.env.PRC_HOME = pvHome;
      process.env.PRC_PI_VERSION = badVer;
      resetProcessSymbols();
      const pvInst = makeInst();
      await pvInst.dispatch("session_start", { reason: "startup" }, { cwd: "/demo", hasUI: false, sessionManager: { getSessionId: () => `pv-${tag}`, getSessionFile: () => null } });
      const pvEv = JSON.parse(fs.readFileSync(pvInst.diag().eventsFile, "utf-8").trim().split("\n")[0]);
      assert.equal(pvEv.source.provider_version, null, `Invalid PRC_PI_VERSION (${tag}) must be stripped to null (R5-P0-02)`);
      assert.equal(pvEv.privacy.redacted, true, `Invalid PRC_PI_VERSION (${tag}) must set privacy.redacted=true (R5-P0-02)`);
      assert.equal(readSqliteSources(pvHome)[0].provider_version, null, `SQLite must not store invalid provider_version (${tag})`);
      await pvInst.dispatch("session_shutdown", { reason: "quit" }, {});
    }
    delete process.env.PRC_PI_VERSION;

    // R4-P1-05 + R5-P0-08: Multi-instance shared dispatch ID switches COMPLETE parent context (RUN_ID + RUN_DIR + DISPATCH_ID) atomically!
    const multiHome = path.join(tmpRoot, "prc_multi_disp");
    process.env.PRC_HOME = multiHome;
    resetProcessSymbols();
    const mA = makeInst();
    const mB = makeInst();
    await mA.dispatch("session_start", { reason: "startup" }, { cwd: "/demo", hasUI: false, sessionManager: { getSessionId: () => "ms-a", getSessionFile: () => null } });
    await mB.dispatch("session_start", { reason: "startup" }, { cwd: "/demo", hasUI: false, sessionManager: { getSessionId: () => "ms-b", getSessionFile: () => null } });
    const runDirA = mA.diag().runDir as string;
    await mA.dispatch("tool_execution_start", { toolCallId: "shared_d1", toolName: "subagent", args: { task: "A" } }, {});
    assert.equal(process.env.PRC_PARENT_DISPATCH_ID, "shared_d1");
    assert.equal(process.env.PRC_PARENT_RUN_ID, "ms-a", "Active sole dispatch on A must bind PRC_PARENT_RUN_ID to A (R5-P0-08)");
    assert.equal(process.env.PRC_PARENT_RUN_DIR, runDirA, "Active sole dispatch on A must bind PRC_PARENT_RUN_DIR to A (R5-P0-08)");
    await mB.dispatch("tool_execution_start", { toolCallId: "shared_d1", toolName: "subagent", args: { task: "B" } }, {});
    assert.equal(process.env.PRC_PARENT_DISPATCH_ID, undefined, "Two concurrent same-ID dispatches across instances must clear ambiguous env hint (R4-P1-05)");
    assert.equal(process.env.PRC_PARENT_RUN_ID, undefined, "Ambiguous multi-run concurrent dispatches must clear PRC_PARENT_RUN_ID (R5-P0-08)");
    // Shut down B first -> ONLY A remains active -> ALL parent env hints MUST restore to A (never stuck on B!)
    const runDirB = mB.diag().runDir as string;
    await mB.dispatch("session_shutdown", { reason: "quit" }, {});
    assert.equal(process.env.PRC_PARENT_DISPATCH_ID, "shared_d1");
    assert.equal(process.env.PRC_PARENT_RUN_ID, "ms-a", "After B shuts down, PRC_PARENT_RUN_ID MUST switch back to A (R5-P0-08)");
    assert.equal(process.env.PRC_PARENT_RUN_DIR, runDirA, "After B shuts down, PRC_PARENT_RUN_DIR MUST switch back to A (R5-P0-08)");
    // End-to-end child spawn using remaining env -> MUST bind and CONFIRM under A (0 children under B!)
    const childFromA = spawnSync(
      process.execPath,
      [
        "--input-type=module",
        "-e",
        `import mod from ${JSON.stringify(pathToFileURL(EXT_PATH).href)};
         const h = new Map();
         mod({ on(n, f){ (h.get(n) || h.set(n, []).get(n)).push(f); } });
         const ctx = { cwd: "/demo", hasUI: false, sessionManager: { getSessionId: () => "child-of-a", getSessionFile: () => null } };
         for (const f of h.get("session_start") || []) await f({ reason: "startup" }, ctx);
         for (const f of h.get("session_shutdown") || []) await f({ reason: "quit" }, ctx);`,
      ],
      { env: { ...process.env, PRC_HOME: multiHome }, encoding: "utf-8" }
    );
    assert.equal(childFromA.status, 0, `Multi-instance child spawn failed: ${childFromA.stderr}`);
    await mA.dispatch("tool_execution_end", { toolCallId: "shared_d1", toolName: "subagent", isError: false, result: { text: "ok" } }, {});
    await mA.dispatch("session_shutdown", { reason: "quit" }, {});
    assert.equal(process.env.PRC_PARENT_DISPATCH_ID, undefined);
    assert.equal(process.env.PRC_PARENT_RUN_ID, undefined);
    const joinA = spawnSync("python3", ["-m", "packages.importers.cli", "join-pi", runDirA], { cwd: ROOT, encoding: "utf-8" });
    assert.equal(joinA.status, 0, `join-pi on runDirA failed: ${joinA.stdout} ${joinA.stderr}`);
    const parsedJoinA = JSON.parse(joinA.stdout);
    assert.equal(parsedJoinA.children.length, 1);
    assert.equal(parsedJoinA.children[0].child_agent_id, "child-of-a");
    assert.equal(parsedJoinA.children[0].link_strength, "CONFIRMED", "Child spawned after B exits must CONFIRM under A (R5-P0-08)");
    const joinB = spawnSync("python3", ["-m", "packages.importers.cli", "join-pi", runDirB], { cwd: ROOT, encoding: "utf-8" });
    assert.equal(joinB.status, 0);
    assert.equal(JSON.parse(joinB.stdout).children.length, 0, "Exited instance B must NOT receive A's child (R5-P0-08)");

    // R5-P0-01 + R5-P1-04 extra: 5-layer JSON string fail-closed, prefixed escaped JSON fail-closed, and long emoji project_id!
    const extraHome = path.join(tmpRoot, "prc_extra_r6");
    process.env.PRC_HOME = extraHome;
    resetProcessSymbols();
    const exInst = makeInst();
    const emojiProjDir = "/" + "P".repeat(127) + "🚀_tail";
    const exCtx = { cwd: emojiProjDir, hasUI: false, sessionManager: { getSessionId: () => "extra-r6", getSessionFile: () => null } };
    await exInst.dispatch("session_start", { reason: "startup" }, exCtx);
    let fiveLayer = JSON.stringify({ thinking: "FIVE_LAYER_CANARY" });
    for (let k = 0; k < 5; k++) fiveLayer = JSON.stringify(fiveLayer);
    await exInst.dispatch("tool_execution_end", {
      toolCallId: "tc_r6",
      toolName: "bash",
      isError: false,
      result: {
        five: fiveLayer,
        prefixed: 'log_out: "{\\"thinking\\":\\"PREFIXED_CANARY\\"}"',
      },
    }, exCtx);
    const exFile = exInst.diag().eventsFile as string;
    await exInst.dispatch("session_shutdown", { reason: "quit" }, exCtx);
    const exRaw = fs.readFileSync(exFile, "utf-8");
    assert.ok(!exRaw.includes("FIVE_LAYER_CANARY"), "5-layer JSON string must fail closed (R5-P0-01)");
    assert.ok(!exRaw.includes("PREFIXED_CANARY"), "Prefixed escaped JSON string must fail closed (R5-P0-01)");
    const valEx = spawnSync("python3", ["-m", "packages.importers.cli", "validate", exFile], { cwd: ROOT, encoding: "utf-8" });
    assert.equal(valEx.status, 0, `Extra R6 Pi stream failed Python validation: ${valEx.stdout}`);

    // R5-P1-02: Simulated clock advancing past 120ms deadline AFTER BEGIN IMMEDIATE MUST rollback & abort callback!
    const clkHome = path.join(tmpRoot, "prc_clock_deadline");
    process.env.PRC_HOME = clkHome;
    resetProcessSymbols();
    const clkInit = makeInst();
    await clkInit.dispatch("session_start", { reason: "startup" }, { cwd: "/demo", hasUI: false, sessionManager: { getSessionId: () => "clk-init", getSessionFile: () => null } });
    await clkInit.dispatch("session_shutdown", { reason: "quit" }, {});
    const realDateNow = Date.now;
    let nowCalls = 0;
    const baseTs = realDateNow();
    Date.now = () => {
      nowCalls += 1;
      // Calls 1..5 stay within deadline through BEGIN IMMEDIATE; call 6 (right after BEGIN IMMEDIATE!) jumps +200ms!
      return nowCalls <= 5 ? baseTs : baseTs + 200;
    };
    try {
      const clkExpired = makeInst();
      await clkExpired.dispatch("session_start", { reason: "startup" }, { cwd: "/demo", hasUI: false, sessionManager: { getSessionId: () => "clk-exp", getSessionFile: () => null } });
      assert.equal(clkExpired.diag().instanceDisabled, true, "Deadline expiry after BEGIN IMMEDIATE must abort & fail-open (R5-P1-02)");
    } finally {
      Date.now = realDateNow;
    }
    const clkDb = new DatabaseSync(path.join(clkHome, "registry.sqlite"));
    const clkLocks = clkDb.prepare("SELECT * FROM stream_locks").all();
    clkDb.close();
    assert.equal(clkLocks.length, 0, "Rolled-back expired transaction must NOT commit stream_locks row (R5-P1-02)");

    // R6-P0-01 / R6-P0-02 / R6-P1-01 / R6-P1-02: Wrapped 5-layer JSON, credential variants, ReDoS input (<100ms), embedded placeholder cut!
    const r6Home = path.join(tmpRoot, "prc_r6_priv");
    process.env.PRC_HOME = r6Home;
    resetProcessSymbols();
    const r6Inst = makeInst();
    const r6Ctx = { cwd: "/demo", hasUI: false, sessionManager: { getSessionId: () => "r6-priv", getSessionFile: () => null } };
    await r6Inst.dispatch("session_start", { reason: "startup" }, r6Ctx);
    let f5 = JSON.stringify({ thinking: "R6_NODE_HIDDEN_CANARY" });
    for (let k = 0; k < 5; k++) f5 = JSON.stringify(f5);
    const pwK = "pass" + "word";
    for (const badInput of [
      `noise [bad ${f5}]`,
      `${pwK}=null-R6_NODE_CRED`,
      `${pwK}=false:R6_NODE_CRED`,
      `${pwK}="a<R6_NODE_CRED>"`,
      `${pwK}="abc\\"R6_NODE_CRED"`,
      "a".repeat(7970) + ` ${pwK}=R6_NODE_CRED ` + "b".repeat(100),
    ]) {
      await r6Inst.dispatch("input", { source: "rpc", text: badInput }, r6Ctx);
    }
    const redosInput = '"' + " ".repeat(65535) + "X";
    const tRedos0 = performance.now();
    await r6Inst.dispatch("input", { source: "rpc", text: redosInput }, r6Ctx);
    const redosMs = performance.now() - tRedos0;
    assert.ok(redosMs < 150, `Pi input handler ReDoS must stay strictly O(n) (<150ms), got ${redosMs.toFixed(1)}ms (R6-P1-01)`);
    const r6File = r6Inst.diag().eventsFile as string;
    await r6Inst.dispatch("session_shutdown", { reason: "quit" }, r6Ctx);
    const r6Raw = fs.readFileSync(r6File, "utf-8");
    assert.ok(!r6Raw.includes("R6_NODE_HIDDEN_CANARY"), "Wrapped 5-layer JSON must not leak in Pi (R6-P0-01)");
    assert.ok(!r6Raw.includes("R6_NODE_CRED"), "Credential variants must not leak in Pi (R6-P0-02)");
    assert.ok(!r6Raw.includes("<red..."), "Embedded placeholder must not be truncated mid-token (R6-P1-02)");
    const valR6 = spawnSync("python3", ["-m", "packages.importers.cli", "validate", r6File], { cwd: ROOT, encoding: "utf-8" });
    assert.equal(valR6.status, 0, `R6 Pi privacy stream failed Python validation: ${valR6.stdout}`);

    // R6-P0-04: Historical event_id occupying future ordinal (`e1` at ordinal 0) + invalid UTF-8 bytes on recovery!
    const r6RecHome = path.join(tmpRoot, "prc_r6_rec");
    process.env.PRC_HOME = r6RecHome;
    resetProcessSymbols();
    const r6Init = makeInst();
    const r6RecCtx = { cwd: "/demo", hasUI: false, sessionManager: { getSessionId: () => "r6-rec", getSessionFile: () => null } };
    await r6Init.dispatch("session_start", { reason: "startup" }, r6RecCtx);
    const r6RecFile = r6Init.diag().eventsFile as string;
    await r6Init.dispatch("session_shutdown", { reason: "quit" }, r6RecCtx);
    const recBase = JSON.parse(fs.readFileSync(r6RecFile, "utf-8").trim().split("\n")[0]);
    recBase.event_id = `${recBase.source.source_id}:e1`;
    fs.writeFileSync(r6RecFile, JSON.stringify(recBase) + "\n", "utf-8");
    const r6Rec2 = makeInst();
    await r6Rec2.dispatch("session_start", { reason: "reload" }, r6RecCtx);
    await r6Rec2.dispatch("session_shutdown", { reason: "quit" }, r6RecCtx);
    const recLines = fs.readFileSync(r6RecFile, "utf-8").trim().split("\n").map((l) => JSON.parse(l));
    const recIds = new Set(recLines.map((e) => e.event_id));
    assert.equal(recIds.size, recLines.length, "Recovery MUST skip pre-existing event_ids and NEVER emit duplicates! (R6-P0-04)");
    const valRec = spawnSync("python3", ["-m", "packages.importers.cli", "validate", r6RecFile], { cwd: ROOT, encoding: "utf-8" });
    assert.equal(valRec.status, 0, `Recovered stream with pre-occupied e1 failed Python validation: ${valRec.stdout}`);
    // Invalid UTF-8 bytes on recovery MUST mark PARTIAL!
    fs.writeFileSync(r6RecFile, Buffer.concat([Buffer.from('{"text":"', "utf-8"), Buffer.from([0xff, 0xfe]), Buffer.from('"}\n', "utf-8")]));
    const r6Utf8 = makeInst();
    await r6Utf8.dispatch("session_start", { reason: "reload" }, r6RecCtx);
    assert.equal(r6Utf8.diag().streamIntegrity, "PARTIAL", "Invalid UTF-8 bytes must fail strict decode and mark PARTIAL (R6-P0-04)");
    await r6Utf8.dispatch("session_shutdown", { reason: "quit" }, r6RecCtx);

    // R6-P0-07: Missing-call-ID concurrent subagent on B MUST clear A's parent context so B's child never binds to A!
    const missHome = path.join(tmpRoot, "prc_r6_missing_id");
    process.env.PRC_HOME = missHome;
    resetProcessSymbols();
    const ma = makeInst();
    const mb = makeInst();
    await ma.dispatch("session_start", { reason: "startup" }, { cwd: "/demo", hasUI: false, sessionManager: { getSessionId: () => "miss-a", getSessionFile: () => null } });
    await mb.dispatch("session_start", { reason: "startup" }, { cwd: "/demo", hasUI: false, sessionManager: { getSessionId: () => "miss-b", getSessionFile: () => null } });
    await ma.dispatch("tool_execution_start", { toolCallId: "d_only_a", toolName: "subagent", args: { task: "A" } }, {});
    assert.equal(process.env.PRC_PARENT_RUN_ID, "miss-a");
    await mb.dispatch("tool_execution_start", { toolCallId: null, toolName: "subagent", args: { task: "B_no_id" } }, {});
    assert.equal(process.env.PRC_PARENT_RUN_ID, undefined, "Missing-ID concurrent subagent on B must clear A's PRC_PARENT_RUN_ID (R6-P0-07)");
    assert.equal(process.env.PRC_PARENT_DISPATCH_ID, undefined, "Missing-ID concurrent subagent on B must clear PRC_PARENT_DISPATCH_ID (R6-P0-07)");
    await mb.dispatch("tool_execution_end", { toolCallId: null, toolName: "subagent", isError: false, result: { text: "ok" } }, {});
    assert.equal(process.env.PRC_PARENT_RUN_ID, "miss-a", "Ending B's missing-ID dispatch must restore sole active A context");
    await ma.dispatch("session_shutdown", { reason: "quit" }, {});
    await mb.dispatch("session_shutdown", { reason: "quit" }, {});

    // R6-P1-05: 3-level hierarchy A -> C -> G exports PRC_PARENT_AGENT_ID so grandchild G confirms under C in `join-pi`!
    const gcHome = path.join(tmpRoot, "prc_r6_grandchild");
    process.env.PRC_HOME = gcHome;
    resetProcessSymbols();
    const rootInst = makeInst();
    await rootInst.dispatch("session_start", { reason: "startup" }, { cwd: "/demo", hasUI: false, sessionManager: { getSessionId: () => "gc-root", getSessionFile: () => null } });
    const gcRootDir = rootInst.diag().runDir as string;
    await rootInst.dispatch("tool_execution_start", { toolCallId: "d_to_c", toolName: "subagent", args: { task: "spawn C" } }, {});
    const spawnChildAndGrandchild = spawnSync(
      process.execPath,
      [
        "--input-type=module",
        "-e",
        `import { spawnSync } from "node:child_process";
         import mod from ${JSON.stringify(pathToFileURL(EXT_PATH).href)};
         const h = new Map();
         mod({ on(n, f){ (h.get(n) || h.set(n, []).get(n)).push(f); } });
         const ctx = { cwd: "/demo", hasUI: false, sessionManager: { getSessionId: () => "gc-child", getSessionFile: () => null } };
         for (const f of h.get("session_start") || []) await f({ reason: "startup" }, ctx);
         for (const f of h.get("tool_execution_start") || []) await f({ toolCallId: "d_to_g", toolName: "subagent", args: { task: "spawn G" } }, ctx);
         const gRes = spawnSync(process.execPath, ["--input-type=module", "-e", \`
           import mod2 from ${JSON.stringify(pathToFileURL(EXT_PATH).href)};
           const h2 = new Map();
           mod2({ on(n, f){ (h2.get(n) || h2.set(n, []).get(n)).push(f); } });
           const gCtx = { cwd: "/demo", hasUI: false, sessionManager: { getSessionId: () => "gc-grandchild", getSessionFile: () => null } };
           for (const f of h2.get("session_start") || []) await f({ reason: "startup" }, gCtx);
           for (const f of h2.get("session_shutdown") || []) await f({ reason: "quit" }, gCtx);
         \`], { env: { ...process.env }, encoding: "utf-8" });
         if (gRes.status !== 0) throw new Error(gRes.stderr);
         for (const f of h.get("tool_execution_end") || []) await f({ toolCallId: "d_to_g", toolName: "subagent", isError: false, result: { text: "ok" } }, ctx);
         for (const f of h.get("session_shutdown") || []) await f({ reason: "quit" }, ctx);`,
      ],
      { env: { ...process.env, PRC_HOME: gcHome }, encoding: "utf-8" }
    );
    assert.equal(spawnChildAndGrandchild.status, 0, `Grandchild spawn failed: ${spawnChildAndGrandchild.stderr}`);
    await rootInst.dispatch("tool_execution_end", { toolCallId: "d_to_c", toolName: "subagent", isError: false, result: { text: "ok" } }, {});
    await rootInst.dispatch("session_shutdown", { reason: "quit" }, {});
    const joinGc = spawnSync("python3", ["-m", "packages.importers.cli", "join-pi", gcRootDir], { cwd: ROOT, encoding: "utf-8" });
    assert.equal(joinGc.status, 0, `Grandchild join-pi failed: ${joinGc.stdout} ${joinGc.stderr}`);
    const parsedGc = JSON.parse(joinGc.stdout);
    assert.equal(parsedGc.children[0].link_strength, "CONFIRMED");
    assert.equal(parsedGc.children[0].children[0].child_agent_id, "gc-grandchild");
    assert.equal(parsedGc.children[0].children[0].link_strength, "CONFIRMED", "Grandchild G must inherit parent_agent_id=gc-child and CONFIRM under C! (R6-P1-05)");

    // R7-P0-01 / R7-P0-02 / R7-P1-01: Multi-layer Unicode escape, multiline quoted cred, Authorization scheme, long >64 placeholder!
    const r7PrivHome = path.join(tmpRoot, "prc_r7_priv");
    process.env.PRC_HOME = r7PrivHome;
    resetProcessSymbols();
    const r7p = makeInst();
    const r7pCtx = { cwd: "/demo", hasUI: false, sessionManager: { getSessionId: () => "r7-priv", getSessionFile: () => null } };
    await r7p.dispatch("session_start", { reason: "startup" }, r7pCtx);
    for (const s of [
      'noise [bad {"text":"\\u0070assword=R7_PI_CANARY"}]',
      'noise [bad {"data":"{\\u0022\\u005cu0074hinking\\u0022:\\u0022R7_PI_CANARY\\u0022}"}]',
      'noise [bad {"type":"\\tthinking\\t","text":"R7_PI_CANARY"}]',
      `${pwK}="abc\nR7_PI_CANARY"`,
      "Authoriz" + "ation: Token R7_PI_CANARY98765",
      "a".repeat(7900) + "<redacted:" + "x".repeat(100) + ">" + "b".repeat(100),
    ]) {
      await r7p.dispatch("input", { source: "rpc", text: s }, r7pCtx);
    }
    const r7pFile = r7p.diag().eventsFile as string;
    await r7p.dispatch("session_shutdown", { reason: "quit" }, r7pCtx);
    const r7pRaw = fs.readFileSync(r7pFile, "utf-8");
    assert.ok(!r7pRaw.includes("R7_PI_CANARY"), "R7 Unicode/multiline/Authorization inputs must never leak in Pi (R7-P0-01/02)");
    assert.ok(!r7pRaw.includes("<redacted:xx"), "Long >64-char placeholder must not be split on truncation (R7-P1-01)");
    const valR7p = spawnSync("python3", ["-m", "packages.importers.cli", "validate", r7pFile], { cwd: ROOT, encoding: "utf-8" });
    assert.equal(valR7p.status, 0, `R7 Pi privacy stream failed Python validation: ${valR7p.stdout}`);

    // R7-P0-04 + R7-P1-05: BOM, NBSP, corrupt-record event_id occupancy, & turn_occurrence_id MAX_SAFE_INTEGER guard!
    const r7RecHome = path.join(tmpRoot, "prc_r7_rec");
    process.env.PRC_HOME = r7RecHome;
    resetProcessSymbols();
    const r7i = makeInst();
    const r7Ctx = { cwd: "/demo", hasUI: false, sessionManager: { getSessionId: () => "r7-rec", getSessionFile: () => null } };
    await r7i.dispatch("session_start", { reason: "startup" }, r7Ctx);
    const r7RecFile = r7i.diag().eventsFile as string;
    await r7i.dispatch("session_shutdown", { reason: "quit" }, r7Ctx);
    const r7BaseStr = fs.readFileSync(r7RecFile, "utf-8").trim().split("\n")[0];
    // 1) BOM & NBSP prefix rejected just like Python!
    for (const prefixBuf of [Buffer.from([0xef, 0xbb, 0xbf]), Buffer.from([0xc2, 0xa0])]) {
      fs.writeFileSync(r7RecFile, Buffer.concat([prefixBuf, Buffer.from(r7BaseStr + "\n", "utf-8")]));
      const instPre = makeInst();
      await instPre.dispatch("session_start", { reason: "reload" }, r7Ctx);
      assert.equal(instPre.diag().streamIntegrity, "PARTIAL", "BOM/NBSP prefix must mark PARTIAL matching Python (R7-P0-04)");
      await instPre.dispatch("session_shutdown", { reason: "quit" }, r7Ctx);
    }
    // 2) Corrupt line occupying e1 MUST NOT cause duplicate e1 on reload+shutdown!
    const corruptE1 = JSON.parse(r7BaseStr);
    corruptE1.event_id = `${corruptE1.source.source_id}:e1`;
    corruptE1.evidence.sanitized_payload_sha256 = "0".repeat(64); // corrupt digest!
    fs.writeFileSync(r7RecFile, JSON.stringify(corruptE1) + "\n", "utf-8");
    const instCorr = makeInst();
    await instCorr.dispatch("session_start", { reason: "reload" }, r7Ctx);
    await instCorr.dispatch("session_shutdown", { reason: "quit" }, r7Ctx);
    const corrIds = fs.readFileSync(r7RecFile, "utf-8").trim().split("\n").map((l) => JSON.parse(l).event_id);
    assert.equal(new Set(corrIds).size, corrIds.length, "Corrupt historical record event_id MUST remain occupied and never duplicated! (R7-P0-04)");
    // 3) Unsafe historical turn_occurrence_id (`t7:occ9007199254740991`) rejected on recovery!
    const badOcc = JSON.parse(r7BaseStr);
    badOcc.identity.turn_occurrence_id = "t7:occ9007199254740991";
    fs.writeFileSync(r7RecFile, JSON.stringify(badOcc) + "\n", "utf-8");
    const instOcc = makeInst();
    await instOcc.dispatch("session_start", { reason: "reload" }, r7Ctx);
    assert.equal(instOcc.diag().streamIntegrity, "PARTIAL", "Unsafe turn_occurrence_id >= MAX_SAFE_INTEGER must be rejected on recovery (R7-P1-05)");
    await instOcc.dispatch("session_shutdown", { reason: "quit" }, r7Ctx);

    // R7-P0-06: Missing-ID internal key MUST NOT collide with real toolCallId `"__missing_1"`!
    const r7KeyHome = path.join(tmpRoot, "prc_r7_key");
    process.env.PRC_HOME = r7KeyHome;
    resetProcessSymbols();
    const kInst = makeInst();
    await kInst.dispatch("session_start", { reason: "startup" }, { cwd: "/demo", hasUI: false, sessionManager: { getSessionId: () => "r7-key", getSessionFile: () => null } });
    await kInst.dispatch("tool_execution_start", { toolCallId: null, toolName: "subagent", args: { task: "missing" } }, {});
    await kInst.dispatch("tool_execution_start", { toolCallId: "__missing_1", toolName: "subagent", args: { task: "real" } }, {});
    assert.equal(kInst.diag().activeSubagentCount, 2, "Missing-ID internal key must NOT collide with real toolCallId `__missing_1` (R7-P0-06)");
    assert.equal(process.env.PRC_PARENT_DISPATCH_ID, undefined, "Two active dispatches must clear ambiguous PRC_PARENT_DISPATCH_ID (R7-P0-06)");
    await kInst.dispatch("session_shutdown", { reason: "quit" }, {});

    // R7-P0-03 E2E (Node -> Python join-pi): 8201-char prompt tail conflict, tasks[] conflict, & 2200-node starved alias conflict!
    for (const [tag, runCase] of [
      ["long_tail", async (inst: any) => {
        await inst.dispatch("tool_execution_start", { toolCallId: "d8k", toolName: "subagent", args: { task: "X".repeat(8200) + "A" } }, {});
        await inst.dispatch("tool_execution_start", { toolCallId: "d8k", toolName: "subagent", args: { task: "X".repeat(8200) + "B" } }, {});
      }],
      ["tasks_arr", async (inst: any) => {
        await inst.dispatch("tool_execution_start", { toolCallId: "d8k", toolName: "subagent", args: { tasks: [{ task: "A" }] } }, {});
        await inst.dispatch("tool_execution_start", { toolCallId: "d8k", toolName: "subagent", args: { tasks: [{ task: "B" }] } }, {});
      }],
      ["pad_alias", async (inst: any) => {
        await inst.dispatch("tool_execution_start", { toolCallId: "d8k", toolName: "subagent", args: { task: "ok" } }, {});
        await inst.dispatch("tool_execution_end", {
          toolCallId: "d8k", toolName: "subagent", isError: false,
          result: { pad: new Array(2200).fill(0), details: { results: [{ sessionId: "child_r7", childSessionId: "OTHER_R7" }] } },
        }, {});
      }],
    ] as Array<[string, (inst: any) => Promise<void>]>) {
      const e2eHome = path.join(tmpRoot, `prc_r7_e2e_${tag}`);
      process.env.PRC_HOME = e2eHome;
      resetProcessSymbols();
      const pInst = makeInst();
      await pInst.dispatch("session_start", { reason: "startup" }, { cwd: "/demo", hasUI: false, sessionManager: { getSessionId: () => `r7-${tag}`, getSessionFile: () => null } });
      const pDir = pInst.diag().runDir as string;
      await runCase(pInst);
      const cSpawn = spawnSync(
        process.execPath,
        [
          "--input-type=module",
          "-e",
          `import mod from ${JSON.stringify(pathToFileURL(EXT_PATH).href)};
           const h = new Map();
           mod({ on(n, f){ (h.get(n) || h.set(n, []).get(n)).push(f); } });
           const ctx = { cwd: "/demo", hasUI: false, sessionManager: { getSessionId: () => "child_r7", getSessionFile: () => null } };
           for (const f of h.get("session_start") || []) await f({ reason: "startup" }, ctx);
           for (const f of h.get("session_shutdown") || []) await f({ reason: "quit" }, ctx);`,
        ],
        { env: { ...process.env, PRC_HOME: e2eHome, PRC_PARENT_RUN_ID: `r7-${tag}`, PRC_PARENT_RUN_DIR: pDir, PRC_PARENT_DISPATCH_ID: "d8k", PRC_PARENT_PID: "1" }, encoding: "utf-8" }
      );
      assert.equal(cSpawn.status, 0, cSpawn.stderr);
      await pInst.dispatch("session_shutdown", { reason: "quit" }, {});
      const jRes = spawnSync("python3", ["-m", "packages.importers.cli", "join-pi", pDir], { cwd: ROOT, encoding: "utf-8" });
      assert.equal(jRes.status, 1, `R7 E2E ${tag} MUST exit 1 under join-pi, got ${jRes.status}: ${jRes.stdout}`);
      assert.equal(JSON.parse(jRes.stdout).children[0].link_strength, "UNRESOLVED", `R7 E2E ${tag} must be UNRESOLVED`);
    }

    // R8-P0-01 / R7-P0-01..04 / R7-P1-01: Pi hidden result block NEVER enters subagent_control, multi-layer tab, quoted Authorization,
    // same-event long-tail/2200-node prompt conflict, 2200-target alias conflict, >1MiB recovery epoch, & identifier/key placeholder safety!
    const r8Home = path.join(tmpRoot, "prc_r8_all");
    process.env.PRC_HOME = r8Home;
    resetProcessSymbols();
    const r8Inst = makeInst();
    const r8Ctx = { cwd: "/demo", hasUI: false, sessionManager: { getSessionId: () => "r8-all", getSessionFile: () => null } };
    await r8Inst.dispatch("session_start", { reason: "startup" }, r8Ctx);
    const innerTab = JSON.stringify({ type: "\tthinking\t", text: "R8_PI_TAB_MARK" });
    for (const badS of [
      `noise [bad {"data":${JSON.stringify(innerTab)}}]`,
      `noise [bad {"type":"${" ".repeat(200)}thinking","text":"R8_PI_TAB_MARK"}]`,
      'Authoriz' + 'ation: Token token="R8_PI_AUTH_MARK"',
      "auth" + "_token=R8_PI_AUTH_MARK",
    ]) {
      await r8Inst.dispatch("input", { source: "rpc", text: badS }, r8Ctx);
    }
    // Placeholder-safe truncation in tool_call_id & args object key
    const longPhKey = "a".repeat(120) + "<redacted:" + "x".repeat(300) + ">";
    await r8Inst.dispatch("tool_execution_start", { toolCallId: longPhKey, toolName: "bash", args: { [longPhKey]: "v" } }, r8Ctx);
    // R8-P0-01: Hidden result block inside details.results MUST NOT leak into subagent_control or confirm child!
    await r8Inst.dispatch("tool_execution_start", { toolCallId: "d_hid", toolName: "subagent", args: { task: "ok" } }, r8Ctx);
    await r8Inst.dispatch("tool_execution_end", {
      toolCallId: "d_hid", toolName: "subagent", isError: false,
      result: { details: { results: [{ type: "thinking", sessionId: "R8_HID_CHILD" }] } },
    }, r8Ctx);
    const r8File = r8Inst.diag().eventsFile as string;
    await r8Inst.dispatch("session_shutdown", { reason: "quit" }, r8Ctx);
    const r8Raw = fs.readFileSync(r8File, "utf-8");
    assert.ok(!r8Raw.includes("R8_PI_TAB_MARK"), "Multi-layer tab hidden reasoning must not leak in Pi (R7-P0-01)");
    assert.ok(!r8Raw.includes("R8_PI_AUTH_MARK"), "Quoted Authorization / auth_token must not leak in Pi (R7-P0-02)");
    assert.ok(!r8Raw.includes("R8_HID_CHILD"), "Hidden result block MUST NOT leak into subagent_control (R8-P0-01)");
    assert.ok(!r8Raw.includes("<redacted:xx"), "tool_call_id / object key must not split long placeholder (R7-P1-01)");
    assert.equal(spawnSync("python3", ["-m", "packages.importers.cli", "validate", r8File], { cwd: ROOT, encoding: "utf-8" }).status, 0);

    // R7-P0-03 E2E: same-event long-tail conflict, 2200-node same-event conflict, and 2200-target alias conflict!
    for (const [tag, runCase] of [
      ["same_tail", async (inst: any) => {
        await inst.dispatch("tool_execution_start", { toolCallId: "d8s", toolName: "subagent", args: { task: "X".repeat(8200) + "A", prompt: "X".repeat(8200) + "B" } }, {});
      }],
      ["same_pad", async (inst: any) => {
        await inst.dispatch("tool_execution_start", { toolCallId: "d8s", toolName: "subagent", args: { task: "A", pad: new Array(2200).fill(0), prompt: "B" } }, {});
      }],
      ["ctl_2200", async (inst: any) => {
        await inst.dispatch("tool_execution_start", { toolCallId: "d8s", toolName: "subagent", args: { task: "ok" } }, {});
        const many = Array.from({ length: 2200 }, (_, i) => ({ sessionId: `t_${i}` }));
        many.push({ sessionId: "child_r8", childSessionId: "OTHER_R8" } as any);
        await inst.dispatch("tool_execution_end", { toolCallId: "d8s", toolName: "subagent", isError: false, result: { details: { results: many } } }, {});
      }],
    ] as Array<[string, (inst: any) => Promise<void>]>) {
      const eHome = path.join(tmpRoot, `prc_r8_e2e_${tag}`);
      process.env.PRC_HOME = eHome;
      resetProcessSymbols();
      const pi = makeInst();
      await pi.dispatch("session_start", { reason: "startup" }, { cwd: "/demo", hasUI: false, sessionManager: { getSessionId: () => `r8-${tag}`, getSessionFile: () => null } });
      const pDir = pi.diag().runDir as string;
      await runCase(pi);
      const cs = spawnSync(
        process.execPath,
        [
          "--input-type=module",
          "-e",
          `import mod from ${JSON.stringify(pathToFileURL(EXT_PATH).href)};
           const h = new Map();
           mod({ on(n, f){ (h.get(n) || h.set(n, []).get(n)).push(f); } });
           const ctx = { cwd: "/demo", hasUI: false, sessionManager: { getSessionId: () => "child_r8", getSessionFile: () => null } };
           for (const f of h.get("session_start") || []) await f({ reason: "startup" }, ctx);
           for (const f of h.get("session_shutdown") || []) await f({ reason: "quit" }, ctx);`,
        ],
        { env: { ...process.env, PRC_HOME: eHome, PRC_PARENT_RUN_ID: `r8-${tag}`, PRC_PARENT_RUN_DIR: pDir, PRC_PARENT_DISPATCH_ID: "d8s", PRC_PARENT_PID: "1" }, encoding: "utf-8" }
      );
      assert.equal(cs.status, 0, cs.stderr);
      await pi.dispatch("session_shutdown", { reason: "quit" }, {});
      const jr = spawnSync("python3", ["-m", "packages.importers.cli", "join-pi", pDir], { cwd: ROOT, encoding: "utf-8" });
      assert.equal(jr.status, 1, `R8 E2E ${tag} MUST exit 1, got ${jr.status}: ${jr.stdout}`);
      assert.equal(JSON.parse(jr.stdout).children[0].link_strength, "UNRESOLVED", `R8 E2E ${tag} must be UNRESOLVED`);
    }

    // R7-P0-04: Oversized (>1 MiB) historical physical line triggers fresh recovery epoch so appended event_id NEVER reuses `:e0`!
    const ovHome = path.join(tmpRoot, "prc_r8_oversized_rec");
    process.env.PRC_HOME = ovHome;
    resetProcessSymbols();
    const ov1 = makeInst();
    const ovCtx = { cwd: "/demo", hasUI: false, sessionManager: { getSessionId: () => "r8-ov", getSessionFile: () => null } };
    await ov1.dispatch("session_start", { reason: "startup" }, ovCtx);
    const ovFile = ov1.diag().eventsFile as string;
    await ov1.dispatch("session_shutdown", { reason: "quit" }, ovCtx);
    fs.writeFileSync(ovFile, `{"event_id":"pi:root:r8-ov:e0","pad":"${"x".repeat(1100000)}"}\n`, "utf-8");
    const ov2 = makeInst();
    await ov2.dispatch("session_start", { reason: "reload" }, ovCtx);
    await ov2.dispatch("session_shutdown", { reason: "quit" }, ovCtx);
    const ovLines = fs.readFileSync(ovFile, "utf-8").trim().split("\n");
    const appendedEv = JSON.parse(ovLines[1]);
    assert.notEqual(appendedEv.event_id, "pi:root:r8-ov:e0", "Recovery after unreadable >1MiB line must allocate fresh epoch and NEVER reuse e0! (R7-P0-04)");

    // R9 regressions: prefixed env-var creds, Cookie ]/}, Unicode ws escapes, 25-layer JSON escape exhaustion,
    // deep hidden invariance at depth 0/19/150, subagent_control tab-alias conflict, O(n) 24KB recovery, and bare <redacted> safe cut!
    const r9Home = path.join(tmpRoot, "prc_r9_invariants");
    process.env.PRC_HOME = r9Home;
    resetProcessSymbols();
    const r9Inst = makeInst();
    const r9Ctx = { cwd: "/demo/" + "x".repeat(115) + " Bea" + "rer " + "a".repeat(40), hasUI: false, sessionManager: { getSessionId: () => "r9-main", getSessionFile: () => null } };
    await r9Inst.dispatch("session_start", { reason: "startup" }, r9Ctx);
    const r9File = r9Inst.diag().eventsFile as string;
    const kOa = "OPENAI_" + "API_KEY";
    const kMa = "MY_" + "AUTH_TOKEN";
    let deep20 = JSON.stringify({ type: "\tthinking\t", text: "R9_DEEP20_MARK" });
    for (let i = 0; i < 20; i++) deep20 = JSON.stringify(deep20);
    for (const msg of [
      `${kOa}=R9_NODE_MARK`,
      `${kMa}=R9_NODE_MARK`,
      "Coo" + "kie: sid=A]R9_NODE_MARK; mode=dark",
      "Set-Coo" + "kie: sid=A}R9_NODE_MARK; Secure",
      'noise [bad {"type":"\\u000cthinking","text":"R9_NODE_MARK"}]',
      'noise [bad {"type":"\\u000bthinking","text":"R9_NODE_MARK"}]',
      'noise [bad {"type":"\\u00a0thinking","text":"R9_NODE_MARK"}]',
      deep20,
    ]) {
      await r9Inst.dispatch("input", { text: msg, source: "rpc" }, r9Ctx);
    }
    // Deep hidden block invariance (depth 19 & depth 150) -> dispatch_spec_sha256 MUST stay identical!
    const wrapHidden = (n: number, marker: string) => {
      let cur: any = { type: "thinking", text: marker };
      for (let i = 0; i < n; i++) cur = { wrap: cur };
      return { tasks: [{ task: "visible_r9", data: cur }] };
    };
    await r9Inst.dispatch("tool_execution_start", { toolCallId: "d9_19", toolName: "subagent", args: wrapHidden(19, "AAA") }, r9Ctx);
    await r9Inst.dispatch("tool_execution_start", { toolCallId: "d9_19", toolName: "subagent", args: wrapHidden(19, "BBB") }, r9Ctx);
    await r9Inst.dispatch("tool_execution_start", { toolCallId: "d9_150", toolName: "subagent", args: wrapHidden(150, "AAA") }, r9Ctx);
    await r9Inst.dispatch("tool_execution_start", { toolCallId: "d9_150", toolName: "subagent", args: wrapHidden(150, "BBB") }, r9Ctx);
    // Control-char alias in subagent_control (`"C"` vs `"C\t"`) MUST set alias_conflict: true!
    await r9Inst.dispatch("tool_execution_end", {
      toolCallId: "d9_tab", toolName: "subagent", isError: false,
      result: { details: { results: [{ sessionId: "C", childSessionId: "C\t" }] } },
    }, r9Ctx);
    await r9Inst.dispatch("session_shutdown", { reason: "quit" }, r9Ctx);

    const r9Raw = fs.readFileSync(r9File, "utf-8");
    assert.ok(!r9Raw.includes("R9_NODE_MARK"), "All R9 env-var/Cookie/Unicode-ws leaks MUST be scrubbed in Node!");
    assert.ok(!r9Raw.includes("R9_DEEP20_MARK"), "20+ layer escaped thinking JSON MUST fail closed in Node!");
    const r9Evs = r9Raw.trim().split("\n").map((l) => JSON.parse(l));
    assert.ok(!String(r9Evs[0].identity.project_id || "").includes("<reda"), "project_id MUST NOT split bare <redacted>!");
    const d9_19_shas = r9Evs.filter((e) => e.type === "tool_start" && e.payload.tool_call_id === "d9_19").map((e) => e.payload.dispatch_spec_sha256);
    const d9_150_shas = r9Evs.filter((e) => e.type === "tool_start" && e.payload.tool_call_id === "d9_150").map((e) => e.payload.dispatch_spec_sha256);
    assert.equal(d9_19_shas[0], d9_19_shas[1], "Hidden text change at depth 19 MUST NOT alter dispatch_spec_sha256!");
    assert.equal(d9_150_shas[0], d9_150_shas[1], "Hidden text change at depth 150 MUST NOT alter dispatch_spec_sha256!");
    const tabEnd = r9Evs.find((e) => e.type === "tool_end" && e.payload.tool_call_id === "d9_tab");
    assert.equal(tabEnd.payload.subagent_control.alias_conflict, true, "sessionId='C' vs childSessionId='C\\t' MUST flag alias_conflict=true!");

    // O(n) recovery speed on 24KB internal-space JSON + leading-zero occ rejected!
    const perfHome = path.join(tmpRoot, "prc_r9_perf_rec");
    process.env.PRC_HOME = perfHome;
    resetProcessSymbols();
    const pf1 = makeInst();
    const pfCtx = { cwd: "/demo", hasUI: false, sessionManager: { getSessionId: () => "r9-perf", getSessionFile: () => null } };
    await pf1.dispatch("session_start", { reason: "startup" }, pfCtx);
    const pfFile = pf1.diag().eventsFile as string;
    await pf1.dispatch("session_shutdown", { reason: "quit" }, pfCtx);
    const validFirst = JSON.parse(fs.readFileSync(pfFile, "utf-8").trim().split("\n")[0]);
    validFirst.identity.turn_occurrence_id = "t1:occ" + "0".repeat(5000) + "1";
    fs.writeFileSync(pfFile, `{"a":"${" ".repeat(24000)}X"}\n${JSON.stringify(validFirst)}\n`, "utf-8");
    const tRec0 = performance.now();
    const pf2 = makeInst();
    await pf2.dispatch("session_start", { reason: "reload" }, pfCtx);
    const recMs = performance.now() - tRec0;
    assert.ok(recMs < 150, `24KB internal-space recovery MUST stay O(n) (<150ms), got ${recMs.toFixed(1)}ms!`);
    assert.equal(pf2.diag().validRecordCount, 1, "Leading-zero occ000...1 historical line MUST be rejected on recovery!");
    await pf2.dispatch("session_shutdown", { reason: "quit" }, pfCtx);

    // R9-P0-01 + R9-P1-03: Structured AWS_SECRET_ACCESS_KEY / SIGNING_KEY redaction + O(n) 65KB repeated `{Cookie:x}`!
    const stR9 = { omittedHiddenReasoning: 0, redacted: false, truncated: false, nodesVisited: 0, totalChars: 0 };
    const kAws = "AWS_SECRET_" + "ACCESS_KEY";
    const kSig = "SIGNING_" + "KEY";
    const clObj = mod.sanitizeValue({ [kAws]: "R9_NODE_STRUCT", [kSig]: "R9_NODE_STRUCT" }, stR9) as Record<string, unknown>;
    assert.equal(clObj[kAws], "<redacted:sensitive_field>");
    assert.equal(clObj[kSig], "<redacted:sensitive_field>");
    assert.equal(stR9.redacted, true);

    const repCookie = ("{" + "Coo" + "kie:x}").repeat(6500);
    const tCk0 = performance.now();
    const stCk = { omittedHiddenReasoning: 0, redacted: false, truncated: false, nodesVisited: 0, totalChars: 0 };
    mod.sanitizeValue(repCookie, stCk);
    const ckMs = performance.now() - tCk0;
    assert.ok(ckMs < 150, `65KB repeated {Cookie:x} MUST stay O(n) (<150ms), got ${ckMs.toFixed(1)}ms!`);
    assert.equal(stCk.redacted, true);

    // R10-P0-01: Single-quoted dict reprs & prefixed HTTP_COOKIE scrubbed in Pi sanitizer!
    const kSig10 = "SIGNING_" + "KEY";
    const kApp10 = "APP_" + "SECRET";
    const kHc10 = "HTTP_" + "COOKIE";
    for (const sample of [
      `{'${kSig10}': 'SYNTH_R10_NODE'}`,
      `${kHc10}=sid=SYNTH_R10_NODE`,
      `{'${kApp10}': 'SYNTH_R10_NODE'}`,
      "{'type': 'reasoning', 'text': 'SYNTH_R10_NODE'}",
    ]) {
      const st10 = { omittedHiddenReasoning: 0, redacted: false, truncated: false, nodesVisited: 0, totalChars: 0 };
      const cl10 = mod.sanitizeValue(sample, st10);
      assert.ok(!String(cl10).includes("SYNTH_R10_NODE"), `Pi sanitizer missed ${sample}`);
      assert.equal(st10.redacted, true, `Pi sanitizer redacted flag missing for ${sample}`);
    }

    // R11-P0-01 & R11-P0-02: Compound HTTP_COOKIE, GITHUB_TOKEN, & Node util.inspect unquoted JS `{ type: 'reasoning' }`!
    const kGh11 = "GITHUB_" + "TOKEN";
    for (const sample of [
      `${kHc10}=lang=en; session=R11MARK_NODE`,
      `${kGh11}=R11MARK_NODE`,
      "{ type: 'reasoning', text: 'R11MARK_NODE' }",
      "{ reasoning: 'R11MARK_NODE' }",
    ]) {
      const st11 = { omittedHiddenReasoning: 0, redacted: false, truncated: false, nodesVisited: 0, totalChars: 0 };
      const cl11 = mod.sanitizeValue(sample, st11);
      assert.ok(!String(cl11).includes("R11MARK_NODE"), `Pi sanitizer missed R11 sample: ${sample}`);
      assert.equal(st11.redacted, true, `Pi sanitizer redacted flag missing for R11 sample: ${sample}`);
    }
    const stBen11 = { omittedHiddenReasoning: 0, redacted: false, truncated: false, nodesVisited: 0, totalChars: 0 };
    assert.equal(
      mod.sanitizeValue("My thinking: let's check page_token=abc123", stBen11),
      "My thinking: let's check page_token=abc123"
    );
    assert.equal(stBen11.redacted, false);

    // R12-P0-01 & R12-P0-02: Quoted `"GITHUB_TOKEN"="..."`, `X-Page-Token: ...`, ANSI-colored util.inspect `{ type: 'reasoning' }`!
    const kXpt12 = "X-Page-" + "Token";
    const ansiInspect12 = "{\n  type: \x1b[32m'reasoning'\x1b[39m,\n  text: \x1b[32m'R12MARK_NODE'\x1b[39m\n}";
    for (const sample of [`"${kGh11}"="R12MARK_NODE"`, `${kXpt12}: R12MARK_NODE`, ansiInspect12]) {
      const st12 = { omittedHiddenReasoning: 0, redacted: false, truncated: false, nodesVisited: 0, totalChars: 0 };
      const cl12 = mod.sanitizeValue(sample, st12);
      assert.ok(!String(cl12).includes("R12MARK_NODE"), `Pi sanitizer missed R12 sample: ${sample}`);
      assert.equal(st12.redacted, true);
    }
    const stAnsiOk = { omittedHiddenReasoning: 0, redacted: false, truncated: false, nodesVisited: 0, totalChars: 0 };
    assert.equal(mod.sanitizeValue("\x1b[32mPASS: ok\x1b[0m", stAnsiOk), "\x1b[32mPASS: ok\x1b[0m");
    assert.equal(stAnsiOk.redacted, false);

    // R13-P0-01 & R13-P0-02: CLI flags (`--password=`, `--api-key=`), ANSI-colored flags, ECMA-48 colon SGR & 8-bit 0x9b CSI!
    const flagPw13 = "--pass" + "word";
    const flagAk13 = "--api-" + "key";
    const authHdr13 = "Authoriz" + "ation";
    for (const sample of [
      `mysql ${flagPw13}=R13MARK_NODE`,
      `client ${flagAk13}=R13MARK_NODE`,
      `mysql \x1b[38:2::0:255:0m${flagPw13}\x1b[0m=R13MARK_NODE`,
      `curl -H "${authHdr13}: Token R13MARK_NODE"`,
      "{ type: \x1b[38:2::0:255:0m'reasoning'\x1b[0m, text: 'R13MARK_NODE' }",
      "{ type: \x9b38:2::0:255:0m'reasoning'\x9b0m, text: 'R13MARK_NODE' }",
    ]) {
      const st13 = { omittedHiddenReasoning: 0, redacted: false, truncated: false, nodesVisited: 0, totalChars: 0 };
      const cl13 = mod.sanitizeValue(sample, st13);
      assert.ok(!String(cl13).includes("R13MARK_NODE"), `Pi sanitizer missed R13 sample: ${sample}`);
      assert.equal(st13.redacted, true, `Pi sanitizer redacted flag missing for R13 sample: ${sample}`);
    }
    for (const ben13 of [
      "client --page-token=abc123456789",
      `${authHdr13}: "Bearer <redacted>"`,
      `curl -H "${authHdr13}: Bearer <redacted>"`,
      JSON.stringify({ text: `${authHdr13}: "Bearer <redacted>"` }),
    ]) {
      const stB13 = { omittedHiddenReasoning: 0, redacted: false, truncated: false, nodesVisited: 0, totalChars: 0 };
      assert.equal(mod.sanitizeValue(ben13, stB13), ben13, `Benign R13 sample mutated: ${ben13}`);
      assert.equal(stB13.redacted, false, `Benign R13 sample falsely flagged redacted: ${ben13}`);
    }

    // R14-P0-01/02/03 & R14-P1-04/05: POSIX CLI comma/space flags, ANSI in structured type & identifiers, 8-bit C1 (0x88 + 16K unclosed \x9d O(n)), & non-duplicated details budget!
    for (const s14 of [
      `mysql ${flagPw13}=,R14MARK_NODE`,
      `mysql ${flagPw13}=a,R14MARK_NODE`,
      `client ${flagPw13} R14MARK_NODE`,
      `client ${flagAk13} R14MARK_NODE`,
      "pass\x88word=R14MARK_NODE",
    ]) {
      const st14 = { omittedHiddenReasoning: 0, redacted: false, truncated: false, nodesVisited: 0, totalChars: 0 };
      const cl14 = mod.sanitizeValue(s14, st14);
      assert.ok(!String(cl14).includes("R14MARK_NODE"), `Pi sanitizer missed R14 sample: ${s14}`);
      assert.equal(st14.redacted, true, `Pi sanitizer redacted flag missing for R14 sample: ${s14}`);
    }
    const stHr14 = { omittedHiddenReasoning: 0, redacted: false, truncated: false, nodesVisited: 0, totalChars: 0 };
    assert.equal(mod.sanitizeValue({ type: "\x1b[31mreasoning\x1b[0m", text: "R14MARK_NODE" }, stHr14), undefined);
    assert.ok(stHr14.omittedHiddenReasoning > 0);
    // 16K unclosed 8-bit `\x9d` OSC stays strictly O(n) (< 50ms)!
    const tOsc0 = performance.now();
    mod.sanitizeValue("\x9d".repeat(16000), { omittedHiddenReasoning: 0, redacted: false, truncated: false, nodesVisited: 0, totalChars: 0 });
    assert.ok(performance.now() - tOsc0 < 100, "16K unclosed 0x9d OSC MUST stay strictly O(n) (<100ms)!");
    // R14-P0-02 + R14-P1-04 E2E: ANSI in sessionId scrubbed AND 1000-msg [C,D] result does NOT blow MAX_NODES via duplicated details!
    const r14Home = path.join(tmpRoot, "prc_r14_e2e");
    process.env.PRC_HOME = r14Home;
    resetProcessSymbols();
    const r14Inst = makeInst();
    const r14Ctx = { cwd: "/demo", hasUI: false, sessionManager: { getSessionId: () => "r14-p", getSessionFile: () => null } };
    await r14Inst.dispatch("session_start", { reason: "startup" }, r14Ctx);
    const r14Dir = r14Inst.diag().runDir as string;
    await r14Inst.dispatch("tool_execution_start", { toolCallId: "pass\x1b[38:2::0:255:0mword=R14MARK_NODE", toolName: "bash", args: {} }, r14Ctx);
    await r14Inst.dispatch("tool_execution_start", { toolCallId: "d14_big", toolName: "subagent", args: { tasks: [{ task: "c" }, { task: "d" }] } }, r14Ctx);
    await r14Inst.dispatch("tool_execution_end", {
      toolCallId: "d14_big", toolName: "subagent", isError: false,
      result: { details: { results: [{ sessionId: "child_14c", messages: new Array(1000).fill(0) }, { sessionId: "child_14d" }] } },
    }, r14Ctx);
    const r14File = r14Inst.diag().eventsFile as string;
    await r14Inst.dispatch("session_shutdown", { reason: "quit" }, r14Ctx);
    const r14Raw = fs.readFileSync(r14File, "utf-8");
    assert.ok(!r14Raw.includes("R14MARK_NODE"), "ANSI inside toolCallId MUST be scrubbed before control-char stripping (R14-P0-02)");
    // Spawn child_14c and verify join-pi CONFIRMS with exit 0 even with 1000-node messages! (R14-P1-04)
    const c14 = spawnSync(
      process.execPath,
      [
        "--input-type=module",
        "-e",
        `import mod from ${JSON.stringify(pathToFileURL(EXT_PATH).href)};
         const h = new Map();
         mod({ on(n, f){ (h.get(n) || h.set(n, []).get(n)).push(f); } });
         const ctx = { cwd: "/demo", hasUI: false, sessionManager: { getSessionId: () => "child_14c", getSessionFile: () => null } };
         for (const f of h.get("session_start") || []) await f({ reason: "startup" }, ctx);
         for (const f of h.get("session_shutdown") || []) await f({ reason: "quit" }, ctx);`,
      ],
      { env: { ...process.env, PRC_HOME: r14Home, PRC_PARENT_RUN_ID: "r14-p", PRC_PARENT_RUN_DIR: r14Dir, PRC_PARENT_DISPATCH_ID: "d14_big", PRC_PARENT_PID: "1" }, encoding: "utf-8" }
    );
    assert.equal(c14.status, 0, c14.stderr);
    const j14 = spawnSync("python3", ["-m", "packages.importers.cli", "join-pi", r14Dir], { cwd: ROOT, encoding: "utf-8" });
    assert.equal(j14.status, 0, `1000-node subagent result MUST NOT falsely conflict under join-pi (R14-P1-04): ${j14.stdout} ${j14.stderr}`);
    assert.equal(JSON.parse(j14.stdout).children[0].link_strength, "CONFIRMED");

    // R3-P0-03 + R4-P1-02: Atomic SQLite stream_locks reclaims dead PID AND same-process orphaned lock (after prior release hit busy)!
    const lkHome = path.join(tmpRoot, "prc_stream_lock");
    process.env.PRC_HOME = lkHome;
    resetProcessSymbols();
    const lk1 = makeInst();
    const lkCtx = { cwd: "/demo", hasUI: false, sessionManager: { getSessionId: () => "lock-s1", getSessionFile: () => null } };
    await lk1.dispatch("session_start", { reason: "startup" }, lkCtx);
    const lkKey = lk1.diag().eventsFile as string;
    await lk1.dispatch("session_shutdown", { reason: "quit" }, lkCtx);
    // 1) Dead PID row reclaimed
    const lkDb = new DatabaseSync(path.join(lkHome, "registry.sqlite"));
    lkDb.prepare("INSERT OR REPLACE INTO stream_locks (stream_key, pid, instance_id, acquired_at) VALUES (?, ?, ?, ?)").run(
      lkKey, 99999999, "dead_inst", new Date().toISOString()
    );
    lkDb.close();
    const lk2 = makeInst();
    await lk2.dispatch("session_start", { reason: "reload" }, lkCtx);
    assert.equal(lk2.diag().disabled, false, "Dead PID row in SQLite stream_locks must be reclaimed atomically (R3-P0-03)");
    await lk2.dispatch("session_shutdown", { reason: "quit" }, lkCtx);
    // 2) Same-process orphaned row (simulating failed release under transient busy) reclaimed safely when activeStreamFiles has released it!
    const lkDb2 = new DatabaseSync(path.join(lkHome, "registry.sqlite"));
    lkDb2.prepare("INSERT OR REPLACE INTO stream_locks (stream_key, pid, instance_id, acquired_at) VALUES (?, ?, ?, ?)").run(
      lkKey, process.pid, "old_closed_inst", new Date().toISOString()
    );
    lkDb2.close();
    const lk3 = makeInst();
    await lk3.dispatch("session_start", { reason: "reload" }, lkCtx);
    assert.equal(lk3.diag().disabled, false, "Same-process orphaned stream_locks row must be reclaimed after prior instance closed (R4-P1-02)");
    await lk3.dispatch("session_shutdown", { reason: "quit" }, lkCtx);

    // R4-P1-03: Pi sanitizer strictly enforces totalChars <= 65536!
    const bStats = { omittedHiddenReasoning: 0, redacted: false, truncated: false, nodesVisited: 0, totalChars: 0 };
    mod.sanitizeValue({ items: Array.from({ length: 15 }, () => "X".repeat(7900)) }, bStats);
    assert.equal(bStats.truncated, true);
    assert.ok(bStats.totalChars <= 65536, `Pi totalChars must never exceed 65536, got ${bStats.totalChars} (R4-P1-03)`);

    // R3-P0-04: Continuous SQLite contention (BEGIN EXCLUSIVE held by another connection) stays strictly bounded (< 500ms) and fails open!
    const busyHome = path.join(tmpRoot, "prc_busy_budget");
    process.env.PRC_HOME = busyHome;
    resetProcessSymbols();
    const bInit = makeInst();
    await bInit.dispatch("session_start", { reason: "startup" }, { cwd: "/demo", hasUI: false, sessionManager: { getSessionId: () => "busy-init", getSessionFile: () => null } });
    await bInit.dispatch("session_shutdown", { reason: "quit" }, {});
    const blockerDb = new DatabaseSync(path.join(busyHome, "registry.sqlite"));
    blockerDb.exec("BEGIN EXCLUSIVE;");
    try {
      const bContend = makeInst();
      const t0 = performance.now();
      await bContend.dispatch("session_start", { reason: "startup" }, { cwd: "/demo", hasUI: false, sessionManager: { getSessionId: () => "busy-blocked", getSessionFile: () => null } });
      const elapsedMs = performance.now() - t0;
      assert.ok(elapsedMs < 500, `SQLite busy contention must remain strictly bounded (<500ms), took ${elapsedMs.toFixed(1)}ms (R3-P0-04)`);
      assert.equal(bContend.diag().instanceDisabled, true, "Busy contention during lock acquire must fail open cleanly");
    } finally {
      try { blockerDb.exec("ROLLBACK;"); } catch { /* ignore */ }
      blockerDb.close();
    }

    // R3-P1-01: 100k key name + depth-16 10,000-item array stays bounded (< 512KB) & validates cleanly in Python!
    const budHome = path.join(tmpRoot, "prc_budget_cap");
    process.env.PRC_HOME = budHome;
    resetProcessSymbols();
    const budInst = makeInst();
    const budCtx = { cwd: "/demo", hasUI: false, sessionManager: { getSessionId: () => "bud-1", getSessionFile: () => null } };
    await budInst.dispatch("session_start", { reason: "startup" }, budCtx);
    let deepArr: any = new Array(10000).fill(0);
    for (let d = 0; d < 16; d++) deepArr = [deepArr];
    await budInst.dispatch("tool_execution_end", {
      toolCallId: "tc_bud", toolName: "bash", isError: false,
      result: { ["K".repeat(100000)]: "v", deep: deepArr },
    }, budCtx);
    const budFile = budInst.diag().eventsFile as string;
    await budInst.dispatch("session_shutdown", { reason: "quit" }, budCtx);
    assert.ok(fs.statSync(budFile).size < 256 * 1024, "Serialized event with 100k key + depth-16 array must stay compact (R3-P1-01)");
    const valBud = spawnSync("python3", ["-m", "packages.importers.cli", "validate", budFile], { cwd: ROOT, encoding: "utf-8" });
    assert.equal(valBud.status, 0, `Budget-capped Pi stream failed Python validation: ${valBud.stdout}`);

    // Corrupt registry.sqlite triggers Fail-Open and preserves corrupt file!
    const corrHome = path.join(tmpRoot, "prc_corrupt_sqlite");
    fs.mkdirSync(corrHome, { recursive: true, mode: 0o700 });
    fs.writeFileSync(path.join(corrHome, "registry.sqlite"), "CORRUPT_SQLITE_BYTES", { mode: 0o600 });
    process.env.PRC_HOME = corrHome;
    resetProcessSymbols();
    const corrInst = makeInst();
    await corrInst.dispatch("session_start", { reason: "startup" }, ctx);
    assert.equal(corrInst.diag().disabled, true);
    assert.equal(fs.readFileSync(path.join(corrHome, "registry.sqlite"), "utf-8"), "CORRUPT_SQLITE_BYTES");

    console.log(JSON.stringify({
      pass: true,
      real_pi_rpc_boot: true,
      real_pi_provider_version: "1.10.0",
      real_sqlite_wal_4proc_concurrency: true,
      real_symlink_containment_blocked: true,
      single_writer_overlap_blocked: true,
      handler_level_short_write_fail_open: true,
      long_session_id_no_dir_collision: true,
      corrupt_sqlite_preserved: true,
      median_2mb_handler_ms: Number(medianBigMs.toFixed(2)),
    }, null, 2));
  } finally {
    fs.rmSync(tmpRoot, { recursive: true, force: true });
  }
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
