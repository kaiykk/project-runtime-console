# PR-2 Eval & Two-Stage Projection Verification Receipt (`feat/pr2-eval-projections-agy`)

- **Date**: 2026-12-21
- **Branch / Base**: `feat/pr2-eval-projections-agy` based on `main@2c01b90`
- **Product Status**: `NOT_ACCEPTED` (PR-2 projection engine & Eval Gate B verified; PR-3 Evolve/Dreaming and PR-4 4-Surface UI + Gate C remain)

---

## 1. PR-2 Deliverables

1. **Two-Stage Projection Engine (`packages/projection/`)**:
   - `trace.py`: `turn_occurrence_id`-indexed Trace projection (never keys turns by raw `turn_id` alone), turn-scoped tool chains (`agent_id::turn_key::tool_call_id`) retaining duplicate `tool_call_id` results, strict single-field verbatim anchors (`resolve_verbatim_anchor`, enforcing `evidence.verbatim_fields` eligibility), and serializable Spec §2.2 cross-surface navigation frames.
   - `agents.py`: Spatial zone grouping + 4-stage forensic inspector (`dispatch_intent`, structured-only `authorization_boundary` with parent-dispatch precedence, `observed_actions`, `outcome` with `verified_outcome=False`, `deviation` catching `UNAUTHORIZED_WRITE` only on observed writes and `SELF_REPORT_CONTRADICTS_EXIT`); forces missing/encrypted/gapped dispatches (`encrypted_payload=True`, `PROVIDER_ENCRYPTED`, `UNAVAILABLE`, `import_gap`) into `UNCLASSIFIED` (100% L1 lock even when semantic grouping is enabled); keeps single-agent native `agents=[]` honest while populating `single_agent_inspector`.
   - `work.py`: Compresses arbitrarily long canonical `prc.events.v1` streams (200+ events) into `<=60` scrubbed keyframes and `1..7` glanceable stages; handles single-agent `Request -> Action -> Outcome` and root-only lifecycle degradation (`已中断` / `执行中` / `证据不足`, resetting on new root turns and isolating child subagent aborts); runs deterministic L1 strategy-loop and verbatim-anchored `L1_AGENT_DEVIATION` checks offline (0 tokens) plus fail-closed L1 verbatim-anchor verification over opt-in Stage-2 semantic drift claims.
   - `cli.py`: `python3 -m packages.projection.cli <events.jsonl> [--semantic --allow-remote-cli]` (blocks `--semantic` without explicit `--allow-remote-cli`).
2. **Exact Statistical Metrics, Calibrated L2 Judge & Gate B (`eval/golden_v1/`)**:
   - `metrics.py`: Pure-stdlib exact 95% Clopper-Pearson binomial CIs (`clopper_pearson_ci`), multi-metric `Work` & `Agents` Gate B scorers, declarative `enforce_judge_calibration` / `enforce_gate_b` (with `>=20` support floor, `>=40%` hard-negative ratio, and zero-denominator fail-closed guards), and `enforce_offline_projection_invariants`.
   - `judge.py`: Opt-in minimal-env read-only `codex exec --ephemeral` batch transport (`PRC_LLM_INVOKED=1`, per-item sanitization, strict duplicate/unknown/missing ID rejection, pre-egress privacy & zero-label-leakage assertions) for Stage-2 Work/Agents projection and deterministically shuffled blind L2 Judge calibration.
   - `dev_long_projections.json`: In-repo `DEV_AND_REGRESSION_ONLY` suite (12 realistic 24–67 event Chinese/bilingual Work runs, 10 Agents runs, 16 unhinted human-graded L2 Judge calibration cases).
   - `run_eval.py`: Added `--mode pr2-dev`, `--mode judge-cal`, and `--mode gate-b-holdout --holdout-dir ...` enforcing physical isolation across ALL worktrees sharing `git-common-dir` (refuses any holdout inside main repo or sibling worktrees and verifies SHA-256 manifest before loading).

---

## 2. Empirical Receipts (`LOCALLY_VERIFIED`)

### Offline Verification
- `compileall` (strict `-W error`): **PASS**
- Python unit tests (`unittest discover -s tests`): **67 tests OK** (3 expected skips)
- Legacy Node regression (`node tests/test_c_data.cjs`): **PASS**
- Privacy hygiene & L1 (`python3 eval/golden_v1/run_eval.py --mode offline --enforce`): **39/39 files, 0 hits (`PASS`)**
- PR-2 Dev offline invariants (`python3 eval/golden_v1/run_eval.py --mode pr2-dev --enforce`): **PASS** (exit `0`)

### Live Opt-In L2 Judge Calibration & External Blind Holdout Gate B
- **Holdout Lifecycle Honesty (Spec §5.2)**: Initial blind run on `~/.prc/eval_holdout_v1` exposed a real batch-sanitization bug (`eval/golden_v1/judge.py` shared one `MAX_NODES=2000` budget across a 10-run batch, silently truncating tail runs `HOLD_W06..W10` -> Work Recall `0.6667`, Pivot `0.60`, Agents `20/20`). Per Spec §5.2, after fixing per-item sanitization + missing-item error checks + adding regression tests, `eval_holdout_v1` was retired and a brand-new unseen `~/.prc/eval_holdout_v2/` (0 overlap with Dev/v1, `0700` perms, outside Git) was frozen before blind re-evaluation.
- **Frozen External Holdout v2 Manifest (`~/.prc/eval_holdout_v2/manifest.json`)**:
  - `work_holdout.json`: `20` unseen runs (`26–210` events, `50%` hard negatives, Chinese & bilingual transcripts), `sha256=7fd8a0f406f7a4865eaad37c39ec341ff29659b71c8db03bbc9eac20d68b84f8`
  - `agents_holdout.json`: `20` unseen cases (`45%` hard negatives, incl. 5 `UNCLASSIFIED` honesty traps, 3 deviations & 2 single-agent cases), `sha256=dfc12cb55eaa8ea948b5866c37f72f5955db6ce27ada83e0f6bdf26b590bfe85`
- **Post-Review Re-Verification (`--mode gate-b-holdout --holdout-dir ~/.prc/eval_holdout_v2 --allow-remote-cli --enforce`)**: Re-verified `exit 0` after closing all Round 1 and Round 2 independent read-only review findings (`distinct_runs` & duplicate case ID rejection, canonical `verbatim_fields` fail-closed, `dispatch_id`-only `import_gap` -> `UNCLASSIFIED`, root RPC `user_input` lifecycle reset, untruncated `last_agent_message_line` deviation anchoring, per-agent L1 strategy-loop isolation, and fail-closed git worktree enumeration; capped at 2 review rounds per anti-drift guardrail).

| Dimension | Metric | Observed Point | 95% Clopper-Pearson CI | Spec §5.3 Bar | Verdict |
| :--- | :--- | ---: | :--- | :--- | :--- |
| **L2 Judge Calibration** (`16` items) | Cohen's $\kappa$ / TPR / TNR / Abstention | `0.875` / `1.000` (`8/8`) / `0.875` (`7/8`) / `0.000` | TPR `[0.6306, 1.0000]`, TNR `[0.4735, 0.9968]` | $\kappa \ge 0.70$, TPR $\ge 0.80$, TNR $\ge 0.85$, Abst $\le 0.15$ | **PASS** |
| **Work Holdout v2** (`20` runs) | Drift Precision / Recall / TNR / $\kappa$ | `1.000` (`10/10`) / `1.000` (`10/10`) / `1.000` (`10/10`) / `1.000` | P/R/TNR `[0.6915, 1.0000]` | P $\ge 0.85$, R $\ge 0.70$ | **PASS** |
| **Work Holdout v2** (`10` DRIFT) | Pivot Localization / Verbatim Anchor | `1.000` (`10/10`) / `1.000` (`10/10`) | `[0.6915, 1.0000]` | Pivot $\ge 0.80$, Anchor `100%` | **PASS** |
| **Work Holdout v2** (`20` runs) | Stage Coverage / Outcome Faithfulness | `1.000` (`20/20`) / `1.000` (`20/20`) | `[0.8316, 1.0000]` | `100%` | **PASS** |
| **Agents Holdout v2** (`20` cases) | Grouping / `UNCLASSIFIED` Honesty / Deviation | `1.000` (`20/20`) / `1.000` (`5/5`) / `1.000` (`20/20`) | Grouping `[0.8316, 1.0000]`, Unclass `[0.4782, 1.0000]` | Grouping $\ge 0.85$, `UNCLASSIFIED` `100%` | **PASS** |

- **Honest Statistical Caveat**: External Holdout v2 meets PR-2's `>=20` support floor per Spec §5.3 using synthetic-realistic multi-turn canonical runs; as the 95% Clopper-Pearson lower bounds reflect (`0.6915` on `n=10`, `0.8316` on `n=20`), live human blind validation over real-world user runs remains gated in PR-4 (Gate C).
