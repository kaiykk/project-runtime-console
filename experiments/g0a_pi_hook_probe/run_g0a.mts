import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { performance } from "node:perf_hooks";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const EXT_PATH = path.join(HERE, "prc_probe_ext.ts");
const ORIGIN_SYM = Symbol.for("prc.process.origin.v1");

function resolvePiSdk(): string {
  const which = spawnSync("which", ["pi"], { encoding: "utf-8" });
  if (which.status !== 0 || !which.stdout.trim()) {
    throw new Error("pi CLI not found in PATH; install @earendil-works/pi-coding-agent first");
  }
  const realBin = fs.realpathSync(which.stdout.trim());
  return path.resolve(path.dirname(realBin), "..", "index.js");
}

function percentile(sorted: number[], p: number): number {
  if (!sorted.length) return 0;
  const idx = Math.min(sorted.length - 1, Math.floor((p / 100) * sorted.length));
  return Number(sorted[idx].toFixed(3));
}

function resetOriginForSyntheticRole() {
  delete (globalThis as Record<symbol, unknown>)[ORIGIN_SYM];
}

async function main() {
  const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), "prc-g0a-"));
  const results: Record<string, any> = {};

  try {
    // --- TEST 1 (REAL HOST): Pi 1.10.0 CLI RPC boot loading extension ---
    const rpcOutDir = path.join(tmpRoot, "out_rpc");
    fs.mkdirSync(rpcOutDir, { recursive: true });
    const t0 = performance.now();
    const rpcRun = spawnSync(
      "pi",
      ["--offline", "--no-extensions", "--no-skills", "--no-context-files", "--no-session", "--mode", "rpc", "-e", EXT_PATH],
      {
        input: JSON.stringify({ id: "req1", type: "get_state" }) + "\n",
        encoding: "utf-8",
        timeout: 15000,
        env: { ...process.env, PRC_G0A_OUT_DIR: rpcOutDir, PRC_PARENT_RUN_DIR: "", PRC_PARENT_PID: "", PRC_LLM_INVOKED: "" },
      }
    );
    const rpcBootMs = Math.round(performance.now() - t0);
    const rpcDirs = fs.readdirSync(rpcOutDir);
    let rpcEvents: any[] = [];
    if (rpcDirs.length > 0) {
      const evPath = path.join(rpcOutDir, rpcDirs[0], "events.jsonl");
      if (fs.existsSync(evPath)) {
        rpcEvents = fs.readFileSync(evPath, "utf-8").trim().split("\n").map((l) => JSON.parse(l));
      }
    }
    results.test1_real_pi_cli_rpc_boot = {
      evidence_tier: "REAL_PI_HOST_BOOT_ONLY",
      exitCode: rpcRun.status,
      bootMs: rpcBootMs,
      capturedEventTypes: rpcEvents.map((e) => e.type),
      pass: rpcRun.status === 0 && rpcEvents.some((e) => e.type === "session_start") && rpcEvents.some((e) => e.type === "session_shutdown"),
    };

    // --- TEST 2 (REAL CHILD ENV HINT ONLY): Separate child Pi RPC inherits env -> PROVISIONAL ---
    const parentOutDir = path.join(tmpRoot, "out_subproc");
    fs.mkdirSync(parentOutDir, { recursive: true });
    const fakeParentDir = path.join(parentOutDir, "parent-proc-001");
    fs.mkdirSync(fakeParentDir, { recursive: true });
    const childRpc = spawnSync(
      "pi",
      ["--offline", "--no-extensions", "--no-skills", "--no-context-files", "--no-session", "--mode", "rpc", "-e", EXT_PATH],
      {
        input: JSON.stringify({ id: "child1", type: "get_state" }) + "\n",
        encoding: "utf-8",
        timeout: 15000,
        env: {
          ...process.env,
          PRC_G0A_OUT_DIR: parentOutDir,
          PRC_PARENT_RUN_ID: "parent-proc-001",
          PRC_PARENT_RUN_DIR: fakeParentDir,
          PRC_PARENT_DISPATCH_ID: "tc_sub_hint_1",
          PRC_PARENT_PID: String(process.pid),
          PRC_LLM_INVOKED: "",
        },
      }
    );
    const subagentsDir = path.join(fakeParentDir, "subagents");
    const childSubDirs = fs.existsSync(subagentsDir) ? fs.readdirSync(subagentsDir) : [];
    let childSubEvents: any[] = [];
    if (childSubDirs.length > 0) {
      childSubEvents = fs.readFileSync(path.join(subagentsDir, childSubDirs[0], "events.jsonl"), "utf-8").trim().split("\n").map((l) => JSON.parse(l));
    }
    results.test2_real_child_env_hint_provisional = {
      evidence_tier: "REAL_CHILD_ENV_HINT_ONLY",
      exitCode: childRpc.status,
      childSubDirsCount: childSubDirs.length,
      firstEventLineage: childSubEvents[0]?.lineage ?? null,
      pass:
        childRpc.status === 0 &&
        childSubDirs.length === 1 &&
        childSubEvents[0]?.payload?.is_subagent === true &&
        childSubEvents[0]?.lineage?.link_basis === "ENV_DIR_HINT" &&
        childSubEvents[0]?.lineage?.link_strength === "PROVISIONAL",
    };

    // --- TEST 3 (SYNTHETIC ADVERSARIAL REGRESSIONS — T00-R3):
    //   a) Sanitize-first: args & result tagged type="reasoning_content" NEVER leak into dispatch_prompt/result_text/subagent_details!
    //   b) Fresh extension re-instantiation on root reload preserves monotonic turn_occurrence_id (t0:occ1 -> t0:occ2)
    //   c) Fresh extension re-instantiation on child reload preserves pi:child:child1 & PROVISIONAL lineage!
    const piSdk = await import(resolvePiSdk());
    const mod = await import(EXT_PATH);
    const synOutDir = path.join(tmpRoot, "out_syn");
    fs.mkdirSync(synOutDir, { recursive: true });
    process.env.PRC_G0A_OUT_DIR = synOutDir;
    delete process.env.PRC_PARENT_RUN_DIR;
    delete process.env.PRC_PARENT_RUN_ID;
    delete process.env.PRC_PARENT_PID;
    delete process.env.PRC_PARENT_DISPATCH_ID;
    delete process.env.PRC_LLM_INVOKED;
    resetOriginForSyntheticRole();

    const makeInstance = () => {
      const hs = new Map<string, Array<(e: any, c: any) => any>>();
      let diagFn: (() => any) | null = null;
      mod.default({
        on: (ev: string, fn: any) => hs.set(ev, [...(hs.get(ev) || []), fn]),
        __prcRegisterDiag: (fn: any) => { diagFn = fn; },
      });
      const dispatch = async (type: string, ev: any, ctx: any) => {
        const s = performance.now();
        for (const fn of hs.get(type) || []) await fn(ev, ctx);
        return performance.now() - s;
      };
      return { dispatch, diag: () => (diagFn ? diagFn() : null) };
    };

    const rootCtx = (hasUI = true) => ({
      cwd: "/workspace/demo-repo",
      hasUI,
      sessionManager: { getSessionId: () => "root-syn-001", getSessionFile: () => null },
    });

    const timings: number[] = [];
    // Instance 1 (startup + turn 0)
    const inst1 = makeInstance();
    timings.push(await inst1.dispatch("session_start", { type: "session_start", reason: "startup" }, rootCtx(true)));
    timings.push(await inst1.dispatch("turn_start", { type: "turn_start", turnIndex: 0 }, rootCtx(true)));
    timings.push(await inst1.dispatch("session_shutdown", { type: "session_shutdown", reason: "reload" }, rootCtx(true)));

    // Instance 2 (FRESH re-instantiation simulating Pi reload!)
    const inst2 = makeInstance();
    timings.push(await inst2.dispatch("session_start", { type: "session_start", reason: "reload" }, rootCtx(true)));
    timings.push(await inst2.dispatch("turn_start", { type: "turn_start", turnIndex: 0 }, rootCtx(true)));

    // Sanitize-first adversarial test (R3 P0-B): args AND result object tagged type="reasoning_content"!
    timings.push(await inst2.dispatch("tool_execution_start", {
      type: "tool_execution_start",
      toolCallId: "tc_poison_sub",
      toolName: "subagent",
      args: { type: "reasoning_content", task: "POISON_DISPATCH_SECRET" },
    }, rootCtx(true)));
    timings.push(await inst2.dispatch("tool_execution_end", {
      type: "tool_execution_end",
      toolCallId: "tc_poison_sub",
      toolName: "subagent",
      isError: false,
      result: {
        type: "reasoning_content",
        content: [{ type: "text", text: "POISON_RESULT_TEXT_SECRET" }],
        details: { mode: "single", results: [{ task: "POISON_DETAILS_SECRET" }] },
      },
    }, rootCtx(true)));

    // Normal concurrent dispatch check
    timings.push(await inst2.dispatch("tool_execution_start", { type: "tool_execution_start", toolCallId: "tc_c1", toolName: "subagent", args: { task: "A" } }, rootCtx(true)));
    const envOne = inst2.diag()?.activeDispatchEnv;
    timings.push(await inst2.dispatch("tool_execution_start", { type: "tool_execution_start", toolCallId: "tc_c2", toolName: "subagent", args: { task: "B" } }, rootCtx(true)));
    const envTwo = inst2.diag()?.activeDispatchEnv;
    timings.push(await inst2.dispatch("tool_execution_end", { type: "tool_execution_end", toolCallId: "tc_c1", toolName: "subagent", isError: false, result: { content: [{ type: "text", text: "ok" }] } }, rootCtx(true)));
    const envBackOne = inst2.diag()?.activeDispatchEnv;
    timings.push(await inst2.dispatch("tool_execution_end", { type: "tool_execution_end", toolCallId: "tc_c2", toolName: "subagent", isError: false, result: { content: [{ type: "text", text: "ok" }] } }, rootCtx(true)));
    const envZero = inst2.diag()?.activeDispatchEnv;

    timings.push(await inst2.dispatch("agent_settled", { type: "agent_settled", aborted: true }, rootCtx(true)));
    timings.push(await inst2.dispatch("session_shutdown", { type: "session_shutdown", reason: "quit" }, rootCtx(true)));

    const rawRootLog = fs.readFileSync(path.join(synOutDir, "root-syn-001", "events.jsonl"), "utf-8");
    const rootEvents = rawRootLog.trim().split("\n").map((l) => JSON.parse(l));
    const turnStarts = rootEvents.filter((e) => e.type === "turn_start");
    const rootReloadTurnMonotonic =
      turnStarts.length === 2 &&
      turnStarts[0].identity.turn_occurrence_id === "t0:occ1" &&
      turnStarts[1].identity.turn_occurrence_id === "t0:occ2";
    const poisonBlocked =
      !rawRootLog.includes("POISON_DISPATCH_SECRET") &&
      !rawRootLog.includes("POISON_RESULT_TEXT_SECRET") &&
      !rawRootLog.includes("POISON_DETAILS_SECRET");
    const concurrentSafe = envOne === "tc_c1" && envTwo === null && envBackOne === "tc_c2" && envZero === null;

    // Fresh extension re-instantiation on CHILD reload (R3 P0-C!)
    resetOriginForSyntheticRole();
    const childParentDir = path.join(synOutDir, "child-parent-001");
    fs.mkdirSync(childParentDir, { recursive: true });
    process.env.PRC_PARENT_RUN_ID = "child-parent-001";
    process.env.PRC_PARENT_RUN_DIR = childParentDir;
    process.env.PRC_PARENT_DISPATCH_ID = "tc_child_disp";
    process.env.PRC_PARENT_PID = String(process.pid + 9999); // different parent PID!

    const childCtx = { cwd: "/workspace/demo-repo", hasUI: false, sessionManager: { getSessionId: () => "child1", getSessionFile: () => null } };
    const cInst1 = makeInstance();
    await cInst1.dispatch("session_start", { type: "session_start", reason: "startup" }, childCtx);
    await cInst1.dispatch("session_shutdown", { type: "session_shutdown", reason: "reload" }, childCtx);
    // Re-instantiate child extension inside SAME process (simulating child reload!)
    const cInst2 = makeInstance();
    await cInst2.dispatch("session_start", { type: "session_start", reason: "reload" }, childCtx);
    await cInst2.dispatch("session_shutdown", { type: "session_shutdown", reason: "quit" }, childCtx);

    const childLogPath = path.join(childParentDir, "subagents", "child1", "events.jsonl");
    const childEvs = fs.readFileSync(childLogPath, "utf-8").trim().split("\n").map((l) => JSON.parse(l));
    const childReloadPreserved =
      childEvs[0]?.event_id === "pi:child:child1:e0" &&
      childEvs[0]?.lineage?.link_strength === "PROVISIONAL" &&
      childEvs[2]?.type === "session_reload" &&
      childEvs[2]?.event_id === "pi:child:child1:e2" &&
      childEvs[2]?.lineage?.link_strength === "PROVISIONAL";

    const sortedTimings = [...timings].sort((a, b) => a - b);

    results.test3_synthetic_reinstantiation_and_sanitize_first = {
      evidence_tier: "SYNTHETIC_IN_PROCESS_REGRESSION",
      rootReloadFreshInstanceTurnMonotonic: rootReloadTurnMonotonic,
      childReloadFreshInstanceIdentityPreserved: childReloadPreserved,
      sanitizeFirstBlockedPoisonDerivedFields: poisonBlocked,
      concurrentDispatchAmbiguityCleared: concurrentSafe,
      latencyMs: {
        p50: percentile(sortedTimings, 50),
        p95: percentile(sortedTimings, 95),
        max: Number(sortedTimings[sortedTimings.length - 1].toFixed(3)),
      },
      pass: rootReloadTurnMonotonic && childReloadPreserved && poisonBlocked && concurrentSafe,
    };

    // --- TEST 4 (FAIL-OPEN ACTIVE VERIFICATION) ---
    resetOriginForSyntheticRole();
    const roDir = path.join(tmpRoot, "out_readonly");
    fs.mkdirSync(roDir, { recursive: true });
    fs.chmodSync(roDir, 0o555);
    process.env.PRC_G0A_OUT_DIR = roDir;
    delete process.env.PRC_PARENT_RUN_DIR;
    delete process.env.PRC_PARENT_PID;

    const roLoaded = await piSdk.discoverAndLoadExtensions([EXT_PATH], HERE);
    const roInst = makeInstance();
    let roCrashed = false;
    try {
      await roInst.dispatch("session_start", { type: "session_start", reason: "startup" }, rootCtx(true));
      fs.chmodSync(roDir, 0o755);
      await roInst.dispatch("input", { type: "input", text: "after fail", source: "interactive" }, rootCtx(true));
      await roInst.dispatch("session_shutdown", { type: "session_shutdown", reason: "quit" }, rootCtx(true));
    } catch {
      roCrashed = true;
    } finally {
      fs.chmodSync(roDir, 0o755);
    }
    const diag = roInst.diag();
    results.test4_fail_open_active_assertion = {
      evidence_tier: "SYNTHETIC_FAIL_OPEN_ASSERTION",
      loaderOk: roLoaded.errors.length === 0,
      crashed: roCrashed,
      disabledFlagFlipped: diag?.disabled === true,
      subsequentWritesBlocked: diag?.recordOrdinal === 0,
      pass: !roCrashed && diag?.disabled === true && diag?.recordOrdinal === 0,
    };

    console.log(JSON.stringify(results, null, 2));
    if (
      !results.test1_real_pi_cli_rpc_boot.pass ||
      !results.test2_real_child_env_hint_provisional.pass ||
      !results.test3_synthetic_reinstantiation_and_sanitize_first.pass ||
      !results.test4_fail_open_active_assertion.pass
    ) {
      process.exit(1);
    }
  } finally {
    fs.rmSync(tmpRoot, { recursive: true, force: true });
  }
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
