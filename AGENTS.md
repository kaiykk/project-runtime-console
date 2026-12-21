# Project Runtime Console

This repository is intentionally small, evidence-first, and reuse-first.

## Startup

1. Read `README.md`, `docs/NORTH_STAR.md`, `docs/current-state.md`, `docs/PRC_V1_SPEC.md`, and project `PROGRESS.md` (on `main`).
2. Run `git status --short --branch`.
3. Inspect the retained runtime substrate (`packages/`, `apps/console/`, `schemas/prc.events.v1.schema.json`) and current tests before editing.
4. Keep production runtime facts, native lineage, derived projections, shadow-only judgments, and human-approved Evolve writes strictly separate.

## Boundaries

- **Observation & Capture (Read-Only / Fail-Open)**: Live capture defaults to the opt-in Pi 1.10+ (`@earendil-works/pi-coding-agent`) extension writing `prc.events.v1`; historical Claude Code / Codex / TraceVista logs enter ONLY via explicit user import. Legacy passive enumeration of `~/.codex/sessions` is quarantined to explicit opt-in legacy diagnostic mode (`PRC_LOCAL_DIAGNOSTICS=1`) and MUST NOT run by default in v1 surfaces.
- **No Active Execution Intervention**: Shadow judgments and PRC surfaces never block, mutate, stop, or trigger live Agent execution, and do not build a live orchestration control plane.
- **Sole Controlled-Write Exception (`Evolve`)**: Modifying repository instruction files is permitted ONLY inside `Evolve` after explicit human approval of an immutable `proposal_hash` + exact diff, restricted to the repo-local allowlist (`AGENTS.md`, `CLAUDE.md`, `docs/RULES.md` — never application source, never `.agents/skills/` or `.claude/skills/` symlinked mounts), with pre-write target `sha256` optimistic locking, backup snapshot, atomic write, and non-destructive Undo.
- **Epistemic Honesty**: Never invent agent lineage, authorization, outcomes, task boundaries, or provider results. `last_agent_message` is `AGENT_SELF_REPORT` (`!= VERIFIED_OUTCOME`); missing/encrypted evidence lands in `UNCLASSIFIED` / `UNAVAILABLE`; unknown recurrence detectors return `INCONCLUSIVE` (never `NO_RECURRENCE_OBSERVED` or `EFFECTIVE`).
- **Privacy & Data Egress**: Recursively strip hidden reasoning (`thinking`, `think`, `redacted_thinking`, `reasoning`, `reasoning_content`) and secrets at capture/import time. Keep raw private transcripts, credentials, hidden reasoning, and personal paths out of Git. Any semantic LLM transport (including `codex exec` / `claude -p` / API keys) must explicitly disclose remote inference destination & require opt-in consent; deterministic `Work / Agents / Trace` remain usable 100% offline.
- **UI Scope**: Building the approved `Work` progress/drift flowchart (B2 + TraceVista layer), `Agents` spatial map + 4-stage inspector (C layer), structured `Trace` evidence return, and `Evolve` Format C list/drawer is explicitly authorized under `docs/PRC_V1_SPEC.md`. Do not add an unbounded generic graph/layout engine or active-intervention control plane.

## Evidence

Claims about compatibility or progress require a real artifact or interaction result. Distinguish `CONFIRMED`, `PROVISIONAL`, `UNAVAILABLE`, `INCONCLUSIVE`, and `UNKNOWN`, and separate real host evidence from synthetic in-process regression tests. A passing unit test proves implementation behavior only; it does not substitute for Eval Gate B or Human Blind Gate C.

Human-facing summaries must be understandable Chinese; original evidence retains its language verbatim.

## PRC execution and review

- **Writer & Reviewer Separation**: Claude Code is the default sole product writer unless the user explicitly authorizes another single-writer worktree agent (e.g., `agy`) for a bounded task in the active session; do not automatically delegate product implementation to Codex. Independent reviewers are strictly read-only.
- **Approved Experience Layers**:
  - `Work` (B2 + TraceVista layer): work-content evolution, drift/pivots, rework edges, and single-agent linear chain (`Request -> Action -> Outcome`).
  - `Agents` (C / PRC FIELD layer): execution delegation structure + 4-stage forensic inspector (`01 Why Dispatched / User Constraints -> 02 Observed Actions -> 03 Last Message != Verified -> 04 Trace Evidence`) + honest `UNCLASSIFIED`.
  - `Trace`: structured step -> tool call -> tool result -> verbatim single-field snippet with lossless viewport/selection return.
  - `Evolve` (Format C drawer + `pi-sleep-agent` / `AutoDream` offline pattern): Eval-gated rule proposals, human-approved snapshotted writes, and post-apply recurrence audit.
- **Independent Global Review**: Before merging a spec or new product phase, prepare a bounded proposal and independent read-only global review. Provide user-approved outcomes, references, and failure examples first without the author's solution narrative, then disclose the proposal separately.
- **Git & Release Hygiene**: Never merge to `main`, force-push, or push to remote without explicit user authorization. Keep local transcript-derived notes out of public Issues and commits.
