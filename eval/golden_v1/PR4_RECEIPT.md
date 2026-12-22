# PR-4 Four-Surface Unified Local UI & End-to-End Verification Receipt (`feat/pr4-four-surface-ui-agy`)

- **Date**: 2026-12-22
- **Branch / Base**: `feat/pr4-four-surface-ui-agy` based on `main@844ea22`
- **Product Status**: `READY_FOR_GATE_C_HUMAN_REVIEW` (PR-1 Capture/Importers + PR-2 Projections/Eval Gate B + PR-3 Dreaming/Evolve/Write Safety + PR-4 Frozen-v5-Aligned 4-Surface Local UI, AI-Native Opt-In 7-Day Discovery & Playwright E2E all locally verified; final Gate C live human blind session remains user-owned)

---

## 1. PR-4 Deliverables (Aligned 1:1 with Frozen v5 4-Surface + `PRC / FIELD` 3-Column + 6-Tool Importers + 3-Layer QA Gate)

1. **Multi-Agent Schema & Importer Support (`schemas/prc.events.v1.schema.json`, `packages/importers/{canonical,codex,multi_agent,cli}.py`, `packages/projection/work.py`)**:
   - Extends `prc.events.v1` `source.provider` enum to cover **6 mainstream local Agent tools** (`codex`, `claude_code`, `antigravity`, `dsh`, `gemini_cli`, `pi`) plus `tracevista`.
   - Adds `packages/importers/multi_agent.py` with bounded streaming Zstandard decompression (64 MiB ceiling) for DeepSeek Harness (`.jsonl.zstd`), Antigravity/Orca (`transcript.jsonl`), Gemini CLI (`session-*.json`), and Pi historical sessions — strictly stripping hidden reasoning (`thinking`, `thoughts`, `reasoning`) and DSH non-human harness injections (`source.kind != "user"`).
   - Fixes sanitizer/validator parity bugs (`spans_decoded` parity & post-`redact_string` suspect-JSON invariant in `canonical.py`), marks Codex `# AGENTS.md` / `# Files mentioned by the user:` headers as `codex_system_wrapper`, and restricts `Work` stage splitting & `initial_goal` strictly to verified `root` human turns.
2. **Hardened PRC v1 Local Console API (`apps/console/v1_api.py`, wired in `apps/console/server.py`)**:
   - Preserves all T00 legacy fail-closed quarantine invariants (`PRC_LOCAL_DIAGNOSTICS != 1` never calls `list_sessions` / `read_session` / `run_ticket01_acceptance`).
   - Enforces single-SSOT registered-source SHA-256 & containment checks across Projection, Trace, Dreaming, cross-cycle candidate buffer re-verification (quarantining tampered/unavailable buffered sources so they never count toward thresholds), and Recurrence Audit (`logs_missing=True, integrity="PARTIAL"`).
   - Serializes Dreaming / Apply / Undo / Ignore mutations under `RLock` with strict PENDING re-check (`404` on unknown proposals, `409` on stale/duplicate Apply or Ignore) and strict post-commit isolation (`committed=True` HTTP 200 even if subsequent UI refresh fails).
   - Enforces strict localhost `Host` (port-validated) + same-origin `Host`/`Origin` port parity + constant-time `X-PRC-CSRF` + 16 MiB cap + `Content-Length` truncation guard + fixed public error catalog (zero host filesystem path leakage).
   - Binds explicit `project_id` on import, defaults to server-side full-content `provider="auto"` detection (eliminating 8 KB header truncation on large Codex `session_meta` lines), rejects format mismatches (`400 provider_format_mismatch`) and 100%-`unknown_event` uploads (`400 unrecognized_log_format`), and rejects duplicate subagent basenames, >32 subagent uploads, or TraceVista `subagent_files` (`400`).
   - Adds strictly opt-in POST-only session discovery & cleanup endpoints (`POST /api/v1/discover`, `POST /api/v1/discover/import`, `POST /api/v1/sources/delete`) backed by `apps/console/discovery.py` with zero host path leakage, symlink exclusion, and automatic parent+subagent bundling.
3. **AI-Native 6-Tool Discovery CLI & Portable Skill (`apps/console/discovery.py`, `skills/prc-review/SKILL.md`)**:
   - Enables Claude Code / Codex / Antigravity / DSH / Gemini CLI / Pi to discover recent 7–30 day sessions (metadata only, zero passive scan on console boot, home paths scrubbed in previews), auto-pair Codex `parent_thread_id` child rollouts and Claude Code `subagents/*.jsonl`, filter by tool or project, and import user-selected bundles into `~/.prc/`.
4. **Frozen-v5-Aligned Offline 4-Surface Frontend (`apps/console/index.html`, `apps/console/prc-v1.css`, `apps/console/prc-v1.js`)**:
   - Unified single-row `PRC / 4-SURFACE` topbar with run picker, `移除` cleanup button, segmented `1. Work | 2. Agents | 3. Trace | 4. Evolve` tabs, offline status indicator, opt-in `发现近 7 天` modal picker (with interactive 6-tool provider pills and dynamic day-window title), and `手动导入` modal.
   - In-flow sticky toast banner below topbar (`z-index: 34 < modal 70`) guaranteeing zero control occlusion; 1:1 horizontal-scroll SVG Work flowchart with CJK-aware `truncateVisual` + `<clipPath>` + honest truncated-stage count labels.
   - **Honest Empty State**: Presents opt-in `扫描本机近 7 天会话（推荐）` primary CTA across all 6 tools, drag-and-drop manual upload, opt-in anonymized demo samples (`sample_demo`), Host Agent Skill strip (`skills/prc-review/SKILL.md`), and Pi 1.10+ opt-in command when 0 registered sources exist.
   - **`1. Work` (Default)**: Real SVG pastel stage flowchart with pivot/drift highlighting, curved red rework edge, verbatim L1 drift anchor + Trace jump, `只看跑偏与拐点` filter (with explicit no-match notice), and TraceVista-style numbered accordion story rail hosting clickable subagent cards.
   - **`2. Agents`**: Full-width 3-column `PRC / FIELD` workspace (left `Agent Field` search/zone/agent rail + center dot-grid Root→Zones SVG spatial canvas with drag pan/wheel zoom + right fixed colored 4-stage forensic inspector + bottom epistemic status bar); single-agent runs render honest `mode="single_agent"` (`agents=[]`) + 4-stage forensic sheet.
   - **`3. Trace`**: Clean v5 card rows indexed by `turn_occurrence_id`, displaying `tool_name` / `tool_call_id` / `exit_code` / `file_evidence_level`, verbatim detail modal (`Esc` closes), and sticky lossless `← 返回` bar preserving zoom, pan, scroll, filters, and Evolve drawer state (Spec §2.2), with race-safe monotonic request tokens.
   - **`4. Evolve`**: Centered narrow Format C layout (Dreaming bar + black/white pill tabs + flat list + slide-over drawer) strictly driven by real `eval_badge` fields, bidirectional `定位 Work` / `定位 Agents` / `定位 Trace` evidence jumps, CAS `409` recovery, Critique Shadowing Ignore tags, and Safe Undo.
5. **3-Layer Automated QA Closed-Loop (`tests/test_qa_roundtrip_and_corpus.py`, `scripts/qa_gate.py`, `tests/test_pr4_ui_and_api.py`, Independent `browser_qa_verifier` Subagent)**:
   - **Layer 1 (Round-Trip Property & 6-Provider Contract Suite)**: 160+ seeded adversarial payloads asserting `validate_event_envelope(build_event(x)) == []` and `sanitize(sanitize(x)) == sanitize(x)`, plus full 6-provider discovery/import/projection/hidden-reasoning-strip contracts.
   - **Layer 2 (Isolated Real-Corpus Shadow Replay Gate — `scripts/qa_gate.py --enforce`)**: Replays real local Codex + Antigravity + DSH sessions in a disposable temporary `PRC_HOME` through the live localhost API (`100%` import success, `0` false-zero-stage projections, `0` storage/metadata host path leaks, `0` unexpected HTTP errors).
   - **Layer 3 (Independent Black-Box Browser QA Subagent)**: Sceptical separate-context Playwright Chromium QA agent dogfooding real Codex + Antigravity + DSH sessions end-to-end across all 4 surfaces (caught and closed 2 P1 + 3 P2 + 1 P3 defects across R1→R2→R3 before human handoff; Final Round 3 `VERDICT: PASS`).

---

## 2. Empirical Receipts (`LOCALLY_VERIFIED` + Layer 3 `INDEPENDENTLY_VERIFIED`)

| Check | Result | Scope & Evidence |
| :--- | :--- | :--- |
| Syntax & Warning Check (`compileall -W error` + `node --check`) | **PASS** | `packages/importers/`, `packages/projection/`, `apps/console/`, `scripts/qa_gate.py`, `tests/`, `eval/golden_v1/run_eval.py` |
| Layer 1 · Round-Trip PBT & 6-Provider Contracts (`tests/test_qa_roundtrip_and_corpus.py`) | **PASS (2/2)** | 160+ adversarial/realistic mutations (`validate(sanitize(x)) == []` & idempotency) + Codex / Claude Code / Antigravity / DSH (`.jsonl.zstd`) / Gemini CLI / Pi discovery, import, hidden-reasoning strip, harness boilerplate filtering & projection |
| Layer 2 · Isolated Real-Corpus Shadow Replay Gate (`scripts/qa_gate.py --days 14 --max-per-provider 8 --enforce`) | **PASS (`exit 0`)** | 20/20 real host sessions imported (8 Codex + 8 Antigravity + 4 DSH `.jsonl.zstd`), `imported_failed=0`, `false_zero_stage_count=0`, `host_path_leak_count=0`, `unexpected_http_errors=0`, Dreaming `200`, Delete `200` |
| Layer 3 · Independent Black-Box Browser QA Subagent (`browser_qa_verifier`, 1280×860 Chromium) | **PASS (R3 Final)** | Caught & verified closure of 2 P1 (SVG CJK overflow/shrinking; DSH/Codex boilerplate & child stage pollution) + 3 P2 (stage count label, toast overlap/z-index, dynamic discover title) + 1 P3 (`<USER_REQUEST>` strip); `console_errors=0`, `page_errors=0`, `http_4xx_5xx=0`, `0` DOM overlaps |
| PR-4 API Security, Discovery/CLI, Concurrency, Buffer Integrity & Playwright E2E (`tests/test_pr4_ui_and_api.py`) | **PASS (4/4)** | Full security, concurrency, CAS `409`, Safe Undo, Discover modal, source delete & Playwright E2E green |
| Full Python Test Suite (`python3 -m unittest discover -s tests`) | **PASS (81/81 OK, 3 expected skips)** | T00 + PR-1 + PR-2 + PR-3 + PR-4 + Layer 1 PBT all green |
| PR-2 / PR-3 Eval Dev Gates (`pr2-dev --enforce` & `pr3-dev --enforce`) | **PASS** | Zero regression on Work/Agents/Evolve/Recurrence Eval baselines |
| Legacy Console Regression (`node tests/test_c_data.cjs`) | **PASS** | Legacy `apps/console/prc-c-data.js` invariants preserved untouched |
| Full-Scope Privacy & Secret Hygiene (`run_eval.py --mode offline --enforce`) | **PASS (58/58 files, 0 hits)** | Zero host paths, credentials, or private tokens across all T00–PR-4 files |
| Diff Hygiene (`git diff --check`) | **PASS** | Zero trailing whitespace or conflict markers |

---

## 3. Honest Gate Boundaries

- **Gate A / Gate B (Automated & Blind Holdout)**: PR-1 / PR-2 (`~/.prc/eval_holdout_v2/`) and PR-3 (`~/.prc/eval_holdout_pr3_v1/`) holdouts remain untouched and passing on `main@844ea22`; PR-4 touches zero PR-1/2/3 core engine files.
- **Gate C (Human Live Blind Usability & Safe Undo Sign-off)**: Remains user-owned until the user runs the local console against real unseen sessions + active/quiet Dreaming + Safe Undo verification.
