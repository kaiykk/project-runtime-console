# PR-4 Four-Surface Unified Local UI & End-to-End Verification Receipt (`feat/pr4-four-surface-ui-agy`)

- **Date**: 2026-12-22
- **Branch / Base**: `feat/pr4-four-surface-ui-agy` based on `main@844ea22`
- **Product Status**: `READY_FOR_GATE_C_HUMAN_REVIEW` (PR-1 Capture/Importers + PR-2 Projections/Eval Gate B + PR-3 Dreaming/Evolve/Write Safety + PR-4 Frozen-v5-Aligned 4-Surface Local UI, AI-Native Opt-In 7-Day Discovery & Playwright E2E all locally verified; final Gate C live human blind session remains user-owned)

---

## 1. PR-4 Deliverables (Aligned 1:1 with Frozen v5 4-Surface + `PRC / FIELD` 3-Column Architecture)

1. **Hardened PRC v1 Local Console API (`apps/console/v1_api.py`, wired in `apps/console/server.py`)**:
   - Preserves all T00 legacy fail-closed quarantine invariants (`PRC_LOCAL_DIAGNOSTICS != 1` never calls `list_sessions` / `read_session` / `run_ticket01_acceptance`).
   - Enforces single-SSOT registered-source SHA-256 & containment checks across Projection, Trace, Dreaming, cross-cycle candidate buffer re-verification (quarantining tampered/unavailable buffered sources so they never count toward thresholds), and Recurrence Audit (`logs_missing=True, integrity="PARTIAL"`).
   - Serializes Dreaming / Apply / Undo / Ignore mutations under `RLock` with strict PENDING re-check (`404` on unknown proposals, `409` on stale/duplicate Apply or Ignore) and strict post-commit isolation (`committed=True` HTTP 200 even if subsequent UI refresh fails).
   - Enforces strict localhost `Host` (port-validated) + same-origin `Host`/`Origin` port parity + constant-time `X-PRC-CSRF` + 16 MiB cap + `Content-Length` truncation guard + fixed public error catalog (zero host filesystem path leakage).
   - Binds explicit `project_id` on import, defaults to server-side full-content `provider="auto"` detection (eliminating 8 KB header truncation on large Codex `session_meta` lines), rejects format mismatches (`400 provider_format_mismatch`) and 100%-`unknown_event` uploads (`400 unrecognized_log_format`), and rejects duplicate subagent basenames, >32 subagent uploads, or TraceVista `subagent_files` (`400`).
   - Adds strictly opt-in POST-only session discovery & cleanup endpoints (`POST /api/v1/discover`, `POST /api/v1/discover/import`, `POST /api/v1/sources/delete`) backed by `apps/console/discovery.py` with zero host path leakage, symlink exclusion, and automatic parent+subagent bundling.
2. **AI-Native Host Agent Discovery CLI & Portable Skill (`apps/console/discovery.py`, `skills/prc-review/SKILL.md`)**:
   - Enables Claude Code / Codex / Pi / Orca to discover recent 7-day sessions (metadata only, zero passive scan on console boot), auto-pair Codex child rollouts (`parent_thread_id`) and Claude Code `subagents/*.jsonl`, let the user choose 1–3 bundles, and import them cleanly into `~/.prc/`.
3. **Frozen-v5-Aligned Offline 4-Surface Frontend (`apps/console/index.html`, `apps/console/prc-v1.css`, `apps/console/prc-v1.js`)**:
   - Unified single-row `PRC / 4-SURFACE` topbar with run picker, `移除` cleanup button, segmented `1. Work | 2. Agents | 3. Trace | 4. Evolve` tabs, offline status indicator, opt-in `发现近 7 天` modal picker, and `手动导入` modal.
   - **Honest Empty State**: Presents opt-in `扫描本机近 7 天会话（推荐）` primary CTA, drag-and-drop manual upload, opt-in anonymized demo samples (`sample_demo`), Host Agent Skill strip (`skills/prc-review/SKILL.md`), and Pi 1.10+ opt-in command when 0 registered sources exist.
   - **`1. Work` (Default)**: Real SVG pastel stage flowchart with pivot/drift highlighting, curved red rework edge, verbatim L1 drift anchor + Trace jump, `只看跑偏与拐点` filter (with explicit no-match notice), and TraceVista-style numbered accordion story rail hosting clickable subagent cards.
   - **`2. Agents`**: Full-width 3-column `PRC / FIELD` workspace (left `Agent Field` search/zone/agent rail + center dot-grid Root→Zones SVG spatial canvas with drag pan/wheel zoom + right fixed colored 4-stage forensic inspector + bottom epistemic status bar); single-agent runs render honest `mode="single_agent"` (`agents=[]`) + 4-stage forensic sheet.
   - **`3. Trace`**: Clean v5 card rows indexed by `turn_occurrence_id`, displaying `tool_name` / `tool_call_id` / `exit_code` / `file_evidence_level`, verbatim detail modal (`Esc` closes), and sticky lossless `← 返回` bar preserving zoom, pan, scroll, filters, and Evolve drawer state (Spec §2.2), with race-safe monotonic request tokens.
   - **`4. Evolve`**: Centered narrow Format C layout (Dreaming bar + black/white pill tabs + flat list + slide-over drawer) strictly driven by real `eval_badge` fields, bidirectional `定位 Work` / `定位 Agents` / `定位 Trace` evidence jumps, CAS `409` recovery, Critique Shadowing Ignore tags, and Safe Undo.
4. **API Security, Concurrency, Opt-In Discovery/CLI, Post-Commit Fault Injection & Headless Playwright E2E (`tests/test_pr4_ui_and_api.py`)**.

---

## 2. Empirical Receipts (`LOCALLY_VERIFIED`)

| Check | Result | Scope & Evidence |
| :--- | :--- | :--- |
| Syntax & Warning Check (`compileall -W error` + `node --check`) | **PASS** | `apps/console/`, `tests/test_pr4_ui_and_api.py`, `eval/golden_v1/run_eval.py` |
| PR-4 API Security, Discovery/CLI, Concurrency, Buffer Integrity & Fault Injection (`tests/test_pr4_ui_and_api.py`) | **PASS (3/3)** | Missing/malformed Host `403`, cross-port Origin `403`, >16 MiB `413`, truncated body `400`, extreme JSON `400`, `project_id` binding, >12 KB Codex line-1 `provider="auto"` detection, `provider_format_mismatch` & 100%-`unknown_event` `400`, duplicate/>32/TraceVista subagent `400`, opt-in `/api/v1/discover` + `/discover/import` parent+subagent auto-bundling & symlink exclusion & `already_imported` flip, `discovery.py` CLI end-to-end, `/api/v1/sources/delete` DB + managed file cleanup, nonexistent Ignore `404` & duplicate Ignore `409`, zero host path leakage, SHA tamper parity + two-round Dreaming cross-cycle buffer quarantine, threaded concurrent Apply+Ignore zero lost updates + stale `409`, post-commit Undo refresh fault still returns `200 committed=True` |
| Headless Chromium Playwright E2E (`tests/test_pr4_ui_and_api.py`) | **PASS (1/1)** | Desktop `1280×860`, 0 unexpected console/page errors, `expect_response`-synchronized assertions covering empty onboarding, opt-in 7-day Discover modal + multi-agent Codex auto-bundled import + `1. Work` / `2. Agents` verification + topbar `移除` cleanup, multi-agent drift SVG flowchart + exact L7 `tool_end` drift anchor jump + composite `t1:occ1 · root` Turn chip isolation, 3-column `PRC / FIELD` zoom + real drag pan + `UNCLASSIFIED` inspector, Trace verbatim modal + lossless zoom/pan restore, quiet Dreaming, honest single-agent (`agents=[]`), active Dreaming + real `L1 门禁通过` badge + Evolve→Work/Agents/Trace jumps restoring exact `proposal_hash`, live CAS `409` recovery, Apply + concurrent user edit + Safe Undo (`SURGICAL_BLOCK_REMOVAL`), TraceVista subagent input disable, and clean no-drift pivot filter notice |
| Visual Screenshot Inspection (v5 Alignment + Discover Modal) | **PASS (10/10 inspected)** | All 10 rendered desktop screenshots visually verified against frozen v5 design (single-row `PRC / 4-SURFACE` topbar, clean empty onboarding, 7-day Discover checkbox modal, Work SVG flowchart + story rail, 3-column `PRC / FIELD`, Trace clean cards + modal, Evolve Format C list + drawer) |
| Full Python Test Suite (`python3 -m unittest discover -s tests`) | **PASS (79/79 OK, 3 expected skips)** | T00 + PR-1 + PR-2 + PR-3 + PR-4 all green |
| Legacy Console Regression (`node tests/test_c_data.cjs`) | **PASS** | Legacy `apps/console/prc-c-data.js` invariants preserved untouched |
| Full-Scope Privacy & Secret Hygiene (`run_eval.py --mode offline --enforce`) | **PASS (55/55 files, 0 hits)** | Zero host paths, credentials, or private tokens across all T00–PR-4 files |
| Diff Hygiene (`git diff --check`) | **PASS** | Zero trailing whitespace or conflict markers |

---

## 3. Honest Gate Boundaries

- **Gate A / Gate B (Automated & Blind Holdout)**: PR-1 / PR-2 (`~/.prc/eval_holdout_v2/`) and PR-3 (`~/.prc/eval_holdout_pr3_v1/`) holdouts remain untouched and passing on `main@844ea22`; PR-4 touches zero PR-1/2/3 core engine files.
- **Gate C (Human Live Blind Usability & Safe Undo Sign-off)**: Remains user-owned until the user runs the local console against real unseen sessions + active/quiet Dreaming + Safe Undo verification.
