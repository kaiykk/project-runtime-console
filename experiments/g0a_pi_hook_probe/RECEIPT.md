# G0a Receipt: Pi 1.10.0 Opt-In Extension Probe (T00-R3)

- **Date**: 2026-12-20
- **Runtime**: `@earendil-works/pi-coding-agent` v1.10.0 (`/opt/homebrew/bin/pi`), Node v25.9.0
- **Command**: `node experiments/g0a_pi_hook_probe/run_g0a.mts`

## Tiered Evidence Results

| Test | Evidence Tier | Result | Key Measurement |
| :--- | :--- | :---: | :--- |
| **Test 1 · Pi CLI RPC Boot** (`pi --offline --mode rpc -e prc_probe_ext.ts`) | `REAL_PI_HOST_BOOT_ONLY` | **PASS** | `exitCode: 0`, captured `session_start` & `session_shutdown` |
| **Test 2 · Real Child Env Hint Reception** (`pi --no-session --mode rpc` with parent env) | `REAL_CHILD_ENV_HINT_ONLY` | **PASS** | `exitCode: 0`, `link_basis: ENV_DIR_HINT`, `link_strength: PROVISIONAL` |
| **Test 3 · Fresh Re-Instantiation & Sanitize-First Regressions** | `SYNTHETIC_IN_PROCESS_REGRESSION` | **PASS** | Sanitize-first blocks `type="reasoning_content"` `args`/`result` across all derived fields (`dispatch_prompt`, `result_text`, `subagent_details`); fresh extension re-instantiation preserves monotonic `turn_occurrence_id` (`t0:occ1 -> t0:occ2`) on root reload AND preserves `pi:child:child1` + `PROVISIONAL` lineage on child reload; concurrent dispatches clear ambiguous env hints |
| **Test 4 · Fail-Open Active Verification** (`chmod 555` -> restored `0755`) | `SYNTHETIC_FAIL_OPEN_ASSERTION` | **PASS** | `crashed: false`, `disabledFlagFlipped: true`, `subsequentWritesBlocked: true` (`recordOrdinal === 0`) |

## Explicit Gaps Remaining for PR-1 (`UNAVAILABLE` in G0a)
1. Live authenticated Pi model turns (`pi /login`) and real parallel/chain subagent extension spawning (`R2`, `R3`).
2. Multi-MB tool payload stress & disk-full/short-write resilience.
