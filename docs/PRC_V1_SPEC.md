# Project Runtime Console (PRC) v1 Frozen Specification (T00-R1)

> **Status**: `T00_R3_FOR_GLOBAL_REVIEW` (2026-12-20, revised after Round 1–3 Global Reviews)  
> **Branch / Worktree**: `docs/v1-spec-g0-agy` (local isolated worktree)  
> **Product Status**: `NOT_ACCEPTED` (Spec & G0 de-risking only; PR-1 ~ PR-4 not yet implemented)  
> **Canonical Schema**: `schemas/prc.events.v1.schema.json`

---

## 1. First-Principles Diagnosis & Scope Continuity

Auditing `docs/NORTH_STAR.md`, `docs/current-state.md`, `docs/PRC_V1_VERTICAL_SLICE_RECEIPT.md`, Issues #2–#4, and Round 1 Global Review established **4 structural causes** of past drift:

1. **Supply-Side Signal Starvation**: Passively scraping private `~/.codex/sessions` JSONL meant encrypted dispatch payloads and 22/27 missing child bodies, forcing brittle regex guesses (`workstage_projection.py`). **Fix**: Opt-in Pi 1.10+ extension writing machine-verifiable `prc.events.v1` + explicit user upload for historical logs (honest `UNAVAILABLE` / `PROVIDER_ENCRYPTED` when missing).
2. **Fixture-as-Proof Fallacy**: Static hand-authored demos (`B2 caseData`, hand-labeled `C` groups, prototype summaries) verified *readability* but not *automated inference fidelity*. **Fix**: Mandatory L1+L2 Eval gates on real automated projections + explicit fail-closed degradation.
3. **Qualitative North Star Without Quantitative Oracle**: Saying "tests PASS != product PASS" without clean, isolated, statistically sound Eval criteria blocked convergence. **Fix**: Strict separation of `dev_regression` (in-repo) vs external unseen `final_held_out` (physically isolated), label-blind Judge inputs, zero-denominator `INCONCLUSIVE` guards, and multi-metric Gate B.
4. **Open-Ended Read-Only Viewing**: Without an actionable downstream decision, visualization aesthetics drifted endlessly. **Fix**: Close the loop with **`Evolve`** (human-approved, snapshotted, undoable instruction updates + honest post-apply recurrence audit).

---

## 2. Four-Surface Experience Contract & Shared Navigation Model

### 2.1 Experience Layer Attribution
| Surface | Reference Foundation | Primary Responsibility | Mandatory Edge & Degradation States |
| :--- | :--- | :--- | :--- |
| **`1. Work` (Default)** | B2 + TraceVista (`v1` MIT pattern) | 10-second glanceable answers to: (1) initial goal, (2) current progress, (3) where drift/rework occurred, (4) verbatim supporting evidence, (5) verified vs unverified outcome | Single-agent linear `Request -> Action -> Outcome` (never blank); explicit **`无漂移` / `证据不足` / `执行中` / `已中断`** states; never force a success story |
| **`2. Agents`** | C / `PRC FIELD` | Multi-agent spatial delegation + 4-stage forensic Inspector. Explicitly separates **`dispatch_intent`**, **`authorization_boundary` (`read_only / write_scoped / unknown` — derived in L1 strictly from structured capability/sandbox metadata, NEVER NL regex guessing!)**, **`observed_actions`**, **`outcome`**, and **`deviation` (`UNAUTHORIZED_WRITE`, `SELF_REPORT_CONTRADICTS_EXIT`)** | Missing/encrypted dispatch -> `UNCLASSIFIED` (100%); unstructured free-text prompts stay conservatively `authorization_boundary="unknown"` in L1; single-agent run renders `01 User Request & Constraints -> 02 Observed Actions -> 03 Last Message (!= Verified) -> 04 Trace Evidence` while keeping native `agents=[]` honest |
| **`3. Trace`** | Structured Step Evidence | Selected Work stage / Agent -> related turns (keyed strictly by `turn_occurrence_id`, never raw `turn_id` alone) -> `tool_call -> tool_result -> observable change` -> single-field verbatim snippet | Never degrades into raw JSONL dump; supports lossless return to originating surface & viewport |
| **`4. Evolve`** | Format C drawer + `pi-sleep-agent` (`v0.8.31`, MIT) / `AutoDream` | Async offline Dreaming proposals + Eval badges + exact diff preview + human-approved snapshotted writes + post-apply recurrence audit | Empty/quiet Dreaming cycle (0 proposals when evidence insufficient); bidirectional jump to `Work`/`Agents`/`Trace` and return to exact `proposal_hash` + drawer state |

### 2.2 Unified Cross-Surface Navigation State
Every cross-surface jump persists a serializable navigation frame:
`{ source_id, run_id, event_id, turn_occurrence_id, work: { stage_id, filter_mode }, agents: { agent_id, zoom, pan_x, pan_y }, trace: { selected_event_id, scroll_top }, evolve: { tab, proposal_hash, drawer_open } }`.

---

## 3. Canonical Event Contract (`prc.events.v1`) & Importer Matrix

### 3.1 Machine-Verifiable Schema
Defined formally in **`schemas/prc.events.v1.schema.json`** covering all 12 contract groups:
1. **Schema & Versioning**: `schema_version = "prc.events.v1"`, additive evolution, unknown types map cleanly to `unknown_event` (never drop silently).
2. **Source Metadata**: `source_id`, `provider` (`pi | claude_code | codex | tracevista | unknown`), `provider_version`, `ingest_mode` (`live_extension | manual_import`), `source_sha256`, `integrity` (`COMPLETE | TRUNCATED | CORRUPT_TAIL_SKIPPED | PARTIAL`).
3. **Stable Identity**: `project_id`, `run_id`, `session_id`, `agent_id`, `turn_id`, **`turn_occurrence_id`** (prevents repeated `turn_id` collisions; aligns with legacy `codex_jsonl.py` tests).
4. **Ordering & Time**: monotonic `record_ordinal`, `ts_utc`, `ts_ms`, `raw_ts`, `ts_status` (`EXACT | SYNTHESIZED_ORDER_ONLY | MISSING`).
5. **Lineage**: `parent_run_id`, `parent_agent_id`, `child_agent_id`, `dispatch_id`, `link_basis` (`NATIVE_SPAWN_ENVELOPE | EXPLICIT_TOOL_CALL_ID | ENV_DIR_HINT | UNRESOLVED | NONE`), `link_strength` (`CONFIRMED | PROVISIONAL | UNRESOLVED | NONE`). Unverified links remain `UNRESOLVED`, never fabricated.
6. **Tool Execution**: `tool_call_id`, `parent_tool_call_id`, `tool_name`, sanitized `args`, `result_text`, `is_error`, `exit_code`, `duration_ms`.
7. **Provenance Separation**: `channel` (`interactive_tty | rpc | extension | cli_print | tool_output | imported_log | unknown`), `actor` (`human | assistant | tool | system | unknown`), `trust_level` (`VERIFIED_HUMAN | OBSERVED_RUNTIME | UNTRUSTED_EXTERNAL | INFERRED | UNKNOWN`), `is_machine_relay` + `relay_reason`. *(Explicitly handles Pi `print-mode.js` where non-interactive CLI passes `source="interactive"` with `hasUI=false` -> mapped to `cli_print`, NOT `VERIFIED_HUMAN`.)*
8. **Evidence & Verbatim Anchoring**: `source_id`, `line`, `byte_offset`, `sanitized_payload_sha256` (full 64-char SHA-256 hex of sanitized payload), `verbatim_fields` (allowlisted single string keys only; cross-field concatenation forbidden).
9. **Conditional Schema Enforcement (`allOf / if-then`)**: Machine-verifiable Draft 2020-12 constraints enforce non-empty `agent_settled.payload.aborted` (boolean), non-empty `file_change` (`file_path`, `file_op`, `file_evidence_level`), `cli_print != VERIFIED_HUMAN`, `tracevista -> DERIVED_IMPORT`, and `ENV_DIR_HINT -> PROVISIONAL|UNRESOLVED`.
10. **Privacy Flags**: `redacted`, `truncated`, `omitted_hidden_reasoning` (count), `encrypted_payload`, `unavailable_reason`.
11. **Lifecycle Events**: `session_start`, `session_resume`, `session_fork`, `session_reload` (preserving monotonic `record_ordinal` & `line` across appends), `session_compact`, `session_shutdown`, `agent_settled` (with `aborted` boolean).
12. **Idempotency & Epistemic Separation**: Deterministic monotonic `event_id`; repeat imports deduplicate cleanly, duplicate `call_id` results are retained, corrupt tail lines record `CORRUPT_TAIL_SKIPPED`; `file_change.file_evidence_level` separates `REQUESTED | TOOL_REPORTED_OK | FS_OBSERVED | VERIFIED`.

### 3.2 Manual Historical Importer Compatibility Matrix (PR-1 Scope)
| Source | Accepted Input | Lineage & Identity Mapping | Missing / Encrypted Degradation | Epistemic Origin |
| :--- | :--- | :--- | :--- | :--- |
| **Claude Code** | Root session `.jsonl` + optional `subagents/*.jsonl` bundle | Links via explicit `Task` / `Agent` tool call ID & subagent file ID; preserves `turn_occurrence_id` | Missing subagent file -> `import_gap` + child node marked `UNAVAILABLE` / `UNCLASSIFIED` | `NATIVE_OBSERVED` (`assistant` -> `AGENT_SELF_REPORT`) |
| **Codex** | Root `rollout-*.jsonl` + optional child `rollout-*.jsonl` | Reuses retained `packages/session_sources/codex_jsonl.py` invariants: sender-verified `spawn` lineage, mirror call dedupe without dropping tool results, repeated `turn_id` -> `turn_occurrence_id` | Encrypted dispatch payload -> `dispatch_status="PROVIDER_ENCRYPTED"`, `privacy.encrypted_payload=true`, forces `UNCLASSIFIED` if no other dispatch proof | `NATIVE_OBSERVED` (`assistant` -> `AGENT_SELF_REPORT`) |
| **TraceVista** | Exported `.agent-state.json` (v1 schema) | Maps states/branches/moves into derived Work skeleton & quoted anchors; preserves source state IDs | Missing original raw event lines -> `evidence.byte_offset=null`, `unavailable_reason="TRACEVISTA_DERIVED_EXPORT_ONLY"`, verbatim re-verification marked `UNAVAILABLE` | Strictly **`DERIVED_IMPORT`** (NEVER promoted to `NATIVE_OBSERVED`) |

---

## 4. Data Security, Legacy Transition & Evolve Safety Architecture

### 4.1 Four-Layer Data & Egress Boundary
| Layer | Mandatory Guarantee |
| :--- | :--- |
| **1. Capture / Import** | Recursive deep structural sanitizer strips `thinking / think / redacted_thinking / reasoning / reasoning_content / thinkingSignature` and secret patterns at **all nesting depths** (including `tool_execution_end.result.details.results[].messages[]`) prior to disk write; `PRC_LLM_INVOKED=1` keeps capture strictly dormant. |
| **2. Local Evidence Store** | Stored under `~/.prc/` (0700 perms); tracks truncation, redaction, retention window, and registered source registry. |
| **3. Model Input / Egress** | **Honest disclosure**: Local headless CLIs (`codex exec --ephemeral` / `claude -p --no-session-persistence`) and API-key transports transmit minimal sanitized prompts to their configured remote inference endpoints (unless the user configures a local offline endpoint). Semantic mode therefore requires **explicit opt-in consent** and sends minimal scrubbed evidence only (stdin pipe, minimal env, unique temp files). When declined or unavailable, deterministic `Work / Agents / Trace` remain **100% functional offline**. |
| **4. Git & Export** | Zero raw private transcripts, personal paths, credentials, backups, or model raw I/O committed to Git; enforced by full-scope redacted hygiene scanner (`run_eval.py --mode hygiene --enforce`). |

### 4.2 Legacy Substrate Transition (`apps/console/server.py` & `packages/`)
- Retain `packages/codex_runtime/`, `packages/judgment_sidecar/`, `packages/judgment_ledger/`, `packages/session_sources/codex_jsonl.py`, and all 20 legacy unit tests cleanly behind an adapter boundary.
- **Runtime Quarantine (Implemented in T00-R2 `apps/console/server.py` & `prc-core.js`)**: Default server runs fail-closed with `PRC_LOCAL_DIAGNOSTICS != 1` (`/api/sessions` returns `[]` with `legacy_scan_disabled: true`, `/api/session` and `/api/acceptance/ticket-01` return `403`, `/api/case` requires `PRC_LEGACY_DEMO=1`, and `prc-core.js` removes the hardcoded `TARGET` session ID so page load never scans private Codex logs). Verified by unit tests mocking `list_sessions` / `read_session` / `run_ticket01_acceptance` with 0 calls. DSH remains isolated to legacy Shadow provider.

### 4.3 Evolve Async Dreaming, Watermark & Controlled Write Safety
- **Sub-Threshold Candidate Buffer (Closes Watermark Gap)**: Dreaming (`Orient -> Gather -> Consolidate+Eval -> Audit`) advances its read watermark ONLY on committed batch completion. Single-session friction signals below the `>= 2 distinct sessions` cluster threshold are persisted into `~/.prc/evolve/candidates_buffer.jsonl` (deduplicated by `source_id + event_id`, 30-day TTL) so subsequent sessions or late historical imports cleanly merge and cross the threshold.
- **Controlled Apply & Safe Undo Protocol**:
  1. Target allowlist strictly restricted to repo-local instruction files (`AGENTS.md`, `CLAUDE.md`, `docs/RULES.md`) resolved via `realpath` (explicitly rejecting symlinks, `..` traversal, application source, and `.agents/skills/` or `.claude/skills/` shared mounts; shared skills are maintained solely in `agent_skillry`).
  2. Each pending proposal carries an immutable `proposal_hash` covering `{target_file, exact_diff, evidence_refs}`.
  3. On human POST approval (protected by localhost `Origin`/`Host` check + per-session CSRF token; never GET): server re-verifies target allowlist, realpath, and target file `sha256` optimistic lock (if modified concurrently -> `409 Conflict`, abort write & notify human).
  4. Server writes pre-apply snapshot to `~/.prc/backups/`, performs atomic temp+rename write, then appends `~/.prc/ledger.jsonl` (if ledger append fails, immediately rolls back file from snapshot).
  5. **Safe Undo**: Verifies post-apply content / three-way patch reversal so Undo restores the pre-apply state of the modified rule hunk **without clobbering unrelated uncommitted user edits**; marks ledger entry `REVERTED` (halting future recurrence tracking).
- **Honest Recurrence Audit States**:
  - `ACTIVE`: Applied and currently active in target file.
  - `WATCHING`: Fewer than `min_applicable_sessions` (default 3) distinct post-apply applicable sessions observed.
  - `RECURRED`: Verified post-apply violation observed by a registered detector in an applicable session.
  - `NO_RECURRENCE_OBSERVED`: Complete window (`incomplete_or_unloaded_sessions == 0`) with `>= min_applicable_sessions` distinct verified-loaded post-apply sessions and 0 hits *(never falsely promoted to causal `EFFECTIVE` or claimed over a mixed/incomplete window)*.
  - `INCONCLUSIVE`: Detector unregistered/unsupported, OR zero hits while ANY applicable post-apply session has missing logs or unknown/false `rule_loaded`.
  - `REVERTED`: Rule was undone.
- **Critique Shadowing Separation**: `Ignore` reason tags (`duplicate_rule | too_broad | not_now | normal_debug | one_off_noise`) are stored distinctly; only `normal_debug` / `one_off_noise` feed negative drift/friction regression sets (`duplicate_rule` / `too_broad` / `not_now` NEVER corrupt upstream drift labels).

---

## 5. Eval Architecture, Role Separation & Phased Acceptance Gates

### 5.1 Three Separated Roles
1. **Product Generator** (`packages/projection/`, `packages/dreaming/`): Produces candidate `Work` stages/drift, `Agents` derived groups, and `Evolve` proposals from raw `prc.events.v1` streams.
2. **Product Internal L1 Safety & Honesty Gate** (`eval/golden_v1/gates.py`): Blocks unanchored quotes, hidden reasoning, missing-evidence hallucinations, disallowed targets, injections, and machine relays at runtime.
3. **Independent Offline Evaluator & Scorer** (`eval/golden_v1/run_eval.py` + optional `promptfoo.yaml` transport): Evaluates product outputs against blind-labeled inputs; **never** mixes ground-truth labels into prompts; returns `INCONCLUSIVE` / `ERROR` (and non-zero exit under `--enforce`) on empty sets, zero denominators, missing/duplicate IDs, non-zero CLI exits, or invalid JSON; tracks `UNKNOWN` coverage & abstention separately; distinguishes `FDR (1 - Precision)` from `FPR (FP / (FP + TN))`.

### 5.2 Physical Dataset Isolation Protocol
- **In-Repo (`eval/golden_v1/dev_regression.json`)**: Strictly **`DEV_AND_REGRESSION_ONLY`** (currently 36 anonymized cases: 18 positive, 18 hard-negative & counterfactual pairs). Used for development, CI unit tests, and L1/L2 prompt iteration. **Never cited as final blind holdout.**
- **External Unseen Holdout (for PR-2 / PR-4 Gate B)**: Stored outside the repo (e.g., `~/.prc/eval_holdout_v1/` with frozen manifest + SHA-256 + annotation metadata), grouped by unseen runs/projects/failure modes (including Chinese, bilingual, and 200+ line long transcripts). Default dev commands cannot read it. If a blind run fails Gate B, failed items retire into `dev_regression` and a fresh unseen batch is frozen before re-acceptance.

### 5.3 Candidate Gate B Quantitative Targets (Full End-to-End Pipeline on External Holdout)
*(Targets below are **candidate product release bars** to be finalized with exact sample-size & 95% Clopper-Pearson binomial CI lower bounds in PR-2 before unlocking the external holdout.)*
- **Statistical Units & Support Floors (PR-2 target)**: Minimum `>= 20` unseen runs for `Work` (evaluating Stage Coverage, Drift Detection, Pivot Localization, Relation Fidelity, Outcome Faithfulness, Evidence Coverage), `>= 20` subagent/single-agent items for `Agents`, `>= 20` multi-session clusters for `Evolve`, `>= 15` post-apply audit windows for `Recurrence`, with `>= 40%` hard negatives per dimension.
- **Judge Alignment Prerequisite**: Offline Judge achieves **Cohen's $\kappa \ge 0.70$** (TPR $\ge 80\%$, TNR $\ge 85\%$, abstention $\le 15\%$) against human-graded candidate outputs before grading system releases.
- **Target Bars**: `Work` Drift Precision $\ge 85\%$ / Recall $\ge 70\%$ + Pivot Localization $\ge 80\%$; `Agents` Grouping $\ge 85\%$ + `UNCLASSIFIED` Honesty **100%**; `Evolve` Proposal Precision $\ge 85\%$ + Valid Proposal Recall $\ge 70\%$ (blocks "propose-nothing" stub) + Quarantine/Allowlist **100%**; `Recurrence` Audit Accuracy $\ge 90\%$ + Unknown Detector -> `INCONCLUSIVE` **100%**.

### 5.4 Phased Gate Matrix (Resolves Spec vs PR Scope Tension)
| Phase | Required Gate Evidence |
| :--- | :--- |
| **T00 (Spec + G0)** | Formal `prc.events.v1` schema, hardened G0a/G0b receipts, synchronized legacy docs (`AGENTS.md`, `NORTH_STAR.md`, `README.md`, `current-state.md`), independent Global Review `APPROVE` |
| **PR-1 (Capture & Importers)** | `extensions/prc-pi/` + `packages/importers/` (Claude/Codex/TraceVista) + registered source store; Gate A capture/privacy/fail-open/idempotency + real Pi host multi-turn & child process tests (`R1`–`R10`); legacy 20 unit tests green |
| **PR-2 (Eval & Projection)** | Realistic long-transcript/Chinese Dev + External Holdout creation; calibrated L2 Judge ($\kappa \ge 0.70$); 2-stage `Work / Agents` projections passing Gate B (`Work` + `Agents`) & Trace evidence completeness |
| **PR-3 (Dreaming & Evolve)** | 4-phase offline Dreaming (`pi-sleep-agent` MIT pattern) + candidate buffer + allowlist/optimistic-lock/atomic apply/safe undo + `ledger.jsonl` recurrence audit passing Gate A (write safety) & Gate B (`Evolve` + `Recurrence`) |
| **PR-4 (4-Surface UI & Release)** | Unified local UI (`Work / Agents / Trace / Evolve`) + empty onboarding + single-agent view + Playwright E2E + full **Gate A + Gate B (external blind holdout) + Gate C Human Blind Test** (2 unseen real runs + 1 active Dreaming cycle + 1 quiet 0-proposal Dreaming cycle, verifying both time budgets AND answer correctness on goal/drift/deviation/safe-undo/3 high-risk verbatim claims) |

---

## 6. Corrected G0 Empirical Receipts (T00-R3 · `LOCALLY_VERIFIED`)

> **Explicit Retraction of T00-R0 Overclaims**: Round 1 Global Review reproduced ground-truth leakage in the initial L2 pilot, dev/held-out co-location, and nested thinking/reload bugs. All T00-R0 L2 `κ=1.0` and "held-out untouched" claims are **formally withdrawn** and replaced below by verified T00-R3 measurements.

### G0a · Pi 1.10.0 Extension Probe (`experiments/g0a_pi_hook_probe/RECEIPT.md`)
- `REAL_PI_HOST_BOOT_ONLY`: Real `pi 1.10.0 --offline --mode rpc -e prc_probe_ext.ts` exited `0`, captured `session_start` & `session_shutdown`.
- `REAL_CHILD_ENV_HINT_ONLY`: Separate child `pi --no-session --mode rpc` process received env hints and honestly marked `link_basis: ENV_DIR_HINT`, `link_strength: PROVISIONAL`.
- `SYNTHETIC_IN_PROCESS_REGRESSION` (Fresh extension re-instantiation + Sanitize-First):
  - **Sanitize-First (`P0-B`)**: `args` & `result` tagged `type="reasoning_content"` produce **0 leaks** across `dispatch_prompt`, `result_text`, `subagent_details`, and `result_sanitized`.
  - **Reload Re-Instantiation (`P0-C`)**: Process-scoped immutable birth origin (`Symbol.for("prc.process.origin.v1")`) + JSONL log state recovery preserve monotonic `turn_occurrence_id` (`t0:occ1 -> t0:occ2`) across fresh root reload AND preserve `pi:child:child1` + `PROVISIONAL` lineage across fresh child reload!
  - Concurrent subagent dispatches clear ambiguous `PRC_PARENT_DISPATCH_ID`; full 64-hex `sanitized_payload_sha256`; `PRC_LLM_INVOKED=1` dormant.
- `SYNTHETIC_FAIL_OPEN_ASSERTION`: Read-only dir (`chmod 555`) flipped `disabled=true` (`crashed=false`) and dropped all subsequent events (`recordOrdinal=0`) even after permissions restored.
- **Unverified (`UNAVAILABLE` until PR-1)**: Live authenticated Pi model turns (`pi /login`) and real parallel/chain subagent extension spawning.

### G0b · Clean Default-Offline Dev/Regression Eval Baseline (`eval/golden_v1/`)
- **Role**: `DEV_AND_REGRESSION_ONLY` (39 anonymized cases: 18 positive / 21 hard-negative & counterfactual; NOT final blind holdout). Default runner mode is **`--mode offline`** (ZERO remote calls unless `--allow-remote-cli` is explicitly passed, and hygiene failure immediately aborts before any remote call).
- **Privacy Hygiene (`--mode hygiene --enforce`)**: Scans all 16 T00 new & modified files with redacted `{file, line, kind}` reporting -> **0 violations (`PASS`)**.
- **L1 Deterministic Gates (`--mode l1 --enforce`)**: `agent_grouping` **8/8 (100%, zero NL regex guessing: unstructured prompts stay `unknown`, structured `read_only` + edit -> `UNAUTHORIZED_WRITE`, missing/encrypted -> `UNCLASSIFIED` 2/2)** · `evolve_proposal` **11/11 (P=1.0, R=1.0, $\kappa$=1.0, strict raw `source_event` provenance binding rejecting RPC, assistant messages & missing provenance regardless of outer labels)** · `recurrence_audit` **9/9 (100%, order-independent commutative group-by, mixed-integrity window with missing logs/unknown `rule_loaded` -> `INCONCLUSIVE`)**.
- **Work Drift Dev Calibration (`--mode l2-codex-dev --allow-remote-cli --enforce`, 11 cases: 5 DRIFT / 6 NO_DRIFT)**:
  - Simple loop-only deterministic baseline: `P=1.0, R=0.20, κ=0.2143`.
  - Clean label-blind `codex exec` classifier (explicit `--allow-remote-cli`, stdin pipe, minimal env, recursive `args` hidden-reasoning stripping, `assert_no_label_leakage` passed, `0` abstentions): **`P=1.00, R=1.00, TNR=1.00, FPR=0.00, κ=1.00 (11/11)`**, **`verbatim_anchor_pass: 5/5`**.
  - **Honest Scope Caveat**: Confirms clean CLI transport + zero-leak blind classifier wiring on short synthetic Dev cases; final Gate B calibration on full long-transcript product outputs is deferred to PR-2.
