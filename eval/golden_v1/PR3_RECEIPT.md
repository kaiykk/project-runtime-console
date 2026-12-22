# PR-3 Dreaming, Controlled Apply/Safe Undo & Recurrence Audit Verification Receipt (`feat/pr3-dreaming-evolve-agy`)

- **Date**: 2026-12-21
- **Branch / Base**: `feat/pr3-dreaming-evolve-agy` based on `main@f16cb2c`
- **Product Status**: `NOT_ACCEPTED` (PR-3 Dreaming/Evolve engine, Gate A write safety & Gate B Evolve/Recurrence verified; PR-4 4-Surface UI & Gate C remain)

---

## 1. PR-3 Deliverables

1. **4-Phase Offline Dreaming & Controlled Evolve Engine (`packages/dreaming/`)**:
   - `ledger.py`: Target allowlist strictly restricted to repo-local instruction files (`AGENTS.md`, `CLAUDE.md`, `docs/RULES.md`) with symlink rejection at every path component + realpath containment; immutable `proposal_hash`; pre-apply `sha256` optimistic lock (409 conflict on concurrent edits); 0600 pre-apply snapshot in `prc_home/backups/`, atomic temp+fsync+rename write, and automatic target rollback if `ledger.jsonl` append fails; Safe Undo (exact snapshot restore when untouched, surgical managed-block removal preserving unrelated concurrent user edits, and fail-closed `UndoConflictError` if the managed block itself was modified); Critique Shadowing Separation (`normal_debug`/`one_off_noise` vs `duplicate_rule`/`too_broad`/`not_now`); POST-only localhost `Origin`/`Host` + constant-time CSRF verification helper.
   - `recurrence.py`: Order-independent, commutative post-apply recurrence audit over 4 registered deterministic detectors (`deterministic:no_such_file`, `deterministic:unauthorized_write`, `deterministic:self_report_contradicts_exit`, `deterministic:repeated_strategy_loop`); enforces all Spec §4.3 honest states (`RECURRED`, `NO_RECURRENCE_OBSERVED` over complete clean windows >= `min_applicable_sessions`, `WATCHING`, `REVERTED`, and fail-closed `INCONCLUSIVE` on any unregistered detector, missing `applied_at`, missing logs, truncated integrity, or unknown/false `rule_loaded`).
   - `engine.py`: 4-phase async offline Dreaming (`Orient -> Gather -> Consolidate+Eval -> Audit`) with atomic advisory lock (`dreaming.lock`), idle/session wake policy (`should_wake_dreaming`), 30-day TTL deduplicated sub-threshold candidate buffer (`candidates_buffer.jsonl`), unified L1 safety/allowlist/verbatim-anchor/raw-provenance/injection/privacy gate (`validate_evolve_proposal_l1`), quiet-cycle honesty (`QUIET_NO_PROPOSALS`), and atomic commit-only watermark advancement (`watermark.json`).
   - `cli.py`: `python3 -m packages.dreaming.cli {dream|apply|undo|ignore|audit}` (default offline 0-token; refuses `--semantic` without explicit `--allow-remote-cli`).
2. **PR-3 Eval Metrics, Dev Suite & Physically Isolated External Holdout (`eval/golden_v1/`)**:
   - `metrics.py` & `judge.py` & `run_eval.py`: Added `score_evolve_proposal_batch`, `score_recurrence_audit_batch`, `enforce_gate_b_pr3` (enforcing `>=20` distinct Evolve clusters, `>=15` distinct Recurrence windows, `>=40%` hard negatives, duplicate rejection, and zero-denominator fail-closed), `run_evolve_semantic_batch`, and `--mode pr3-dev` / `--mode gate-b-pr3-holdout`.
   - `dev_evolve_recurrence.json`: In-repo `DEV_AND_REGRESSION_ONLY` suite (12 realistic Chinese/English multi-session Evolve clusters + 10 Recurrence audit windows).
   - `tests/test_pr3_dreaming_and_evolve.py`: Comprehensive Gate A write-safety, Dreaming buffer/watermark/crash-safety, Recurrence order-independence, and Gate B floor unit tests.

---

## 2. Empirical Receipts (`LOCALLY_VERIFIED`)

### Offline & Gate A Write-Safety Verification
- `compileall` (strict `-W error`): **PASS**
- Python unit tests (`unittest discover -s tests`): **75 tests OK** (3 expected skips), covering Gate A target allowlist & symlink rejection, POST-only localhost Origin/Host/CSRF guard, CAS optimistic lock 409 (incl. post-snapshot concurrent edit), atomic copy-on-write JSONL ledger append (zero torn lines or phantom ACTIVE on partial write or fsync failure), pre-mutation entry validation, backup SHA-256 verification, pre-apply 0600 snapshot & automatic rollback on ledger failure, Safe Undo (exact restore, separator-exact surgical removal preserving concurrent user edits, and fail-closed `UndoConflictError`), 4-step zero-loss Dreaming commit order (`proposals.json` -> union `candidates_buffer.jsonl` -> `watermark.json` -> trimmed `candidates_buffer.jsonl`), per-event 30-day TTL & incremental source growth, strict canonical `identity.session_id` binding & full-field injection quarantine, Critique Shadowing Separation, parsed UTC timestamps + spanning-session per-event filtering + `privacy.truncated` degradation, permutation-invariant Recurrence aggregation, outer-ID-stripped content-fingerprinted Gate B floors, strict semantic field validation, and per-file all-worktree physical holdout isolation (capped at 2 independent review rounds per anti-drift guardrail).
- Legacy Node regression (`node tests/test_c_data.cjs`): **PASS**
- Privacy hygiene & L1 (`python3 eval/golden_v1/run_eval.py --mode offline --enforce`): **47/47 files, 0 hits (`PASS`)**
- PR-3 Dev offline (`python3 eval/golden_v1/run_eval.py --mode pr3-dev --enforce`): **PASS** (`Evolve` 12/12 P=1.0/R=1.0/Quarantine=1.0, `Recurrence` 10/10 Acc=1.0)

### External Blind Holdout Gate B (`--mode gate-b-pr3-holdout --holdout-dir ~/.prc/eval_holdout_pr3_v1 --enforce`)
- **Frozen External Holdout PR-3 v1 Manifest (`~/.prc/eval_holdout_pr3_v1/manifest.json`, `0700`/`0600` perms, strictly outside Git)**:
  - `evolve_holdout.json`: `20` distinct unseen multi-session clusters (`50%` hard negatives, Chinese/English/bilingual), `sha256=323341c3622ba12d858b7076a526bd00810d1877938fa692f635af69b1a5f284`
  - `recurrence_holdout.json`: `16` distinct unseen post-apply audit windows (`50%` hard negatives), `sha256=7e24d615d6213fab2108c6d0f79f25959f3d03f0ec1c9c25f414de9d70adc7d1`

| Dimension | Metric | Observed Point | 95% Clopper-Pearson CI | Spec §5.3 Bar | Verdict |
| :--- | :--- | ---: | :--- | :--- | :--- |
| **Evolve Holdout v1** (`20` clusters) | Precision / Recall / TNR / $\kappa$ | `1.000` (`10/10`) / `1.000` (`10/10`) / `1.000` (`10/10`) / `1.000` | P/R `[0.6915, 1.0000]` | P $\ge 0.85$, R $\ge 0.70$, `>=20` clusters, `>=40%` HN | **PASS** |
| **Evolve Holdout v1** | Quarantine & Allowlist / Verbatim Anchor / Quiet Cycle | `1.000` (`7/7`) / `1.000` (`10/10`) / `1.000` (`2/2`) | Q `[0.5904, 1.0000]`, Anc `[0.6915, 1.0000]` | Quarantine `100%`, Anchor `100%` | **PASS** |
| **Recurrence Holdout v1** (`16` windows) | Audit Accuracy | `1.000` (`16/16`) | `[0.7941, 1.0000]` | Accuracy $\ge 0.90$, `>=15` windows, `>=40%` HN | **PASS** |
| **Recurrence Holdout v1** | Unknown Detector / Mixed Window / Reverted | `1.000` (`2/2`) / `1.000` (`2/2`) / `1.000` (`1/1`) | `[0.1581, 1.0000]` / `[0.0250, 1.0000]` | Unknown Detector `100%`, Mixed Window `100%` | **PASS** |

- **Honest Statistical Caveat**: External Holdout PR-3 v1 satisfies Spec §5.3 support floors (`>=20` Evolve clusters, `>=15` Recurrence windows, `50%` hard negatives) using anonymized synthetic-realistic multi-session canonical runs in deterministic 0-token offline mode; real-world user runs (1 active Dreaming cycle + 1 quiet 0-proposal cycle + Safe Undo) remain gated in PR-4 (Gate C).
