# PR-4 Four-Surface Unified Local UI & End-to-End Verification Receipt (`feat/pr4-four-surface-ui-agy`)

- **Date**: 2026-12-21
- **Branch / Base**: `feat/pr4-four-surface-ui-agy` based on `main@844ea22`
- **Product Status**: `READY_FOR_GATE_C_HUMAN_REVIEW` (PR-1 Capture/Importers + PR-2 Projections/Eval Gate B + PR-3 Dreaming/Evolve/Write Safety + PR-4 Frozen-v5-Aligned 4-Surface Local UI & Playwright E2E all locally verified; final Gate C live human blind session remains user-owned)

---

## 1. PR-4 Deliverables (Aligned 1:1 with Frozen v5 4-Surface + `PRC / FIELD` 3-Column Architecture)

1. **Hardened PRC v1 Local Console API (`apps/console/v1_api.py`, wired in `apps/console/server.py`)**:
   - Preserves all T00 legacy fail-closed quarantine invariants (`PRC_LOCAL_DIAGNOSTICS != 1` never calls `list_sessions` / `read_session` / `run_ticket01_acceptance`).
   - Enforces single-SSOT registered-source SHA-256 & containment checks across Projection, Trace, Dreaming, cross-cycle candidate buffer re-verification (quarantining tampered/unavailable buffered sources so they never count toward thresholds), and Recurrence Audit (`logs_missing=True, integrity="PARTIAL"`).
   - Serializes Dreaming / Apply / Undo / Ignore mutations under `RLock` with strict PENDING re-check (`404` on unknown proposals, `409` on stale/duplicate Apply or Ignore) and strict post-commit isolation (`committed=True` HTTP 200 even if subsequent UI refresh fails).
   - Enforces strict localhost `Host` (port-validated) + same-origin `Host`/`Origin` port parity + constant-time `X-PRC-CSRF` + 16 MiB cap + `Content-Length` truncation guard + fixed public error catalog (zero host filesystem path leakage).
   - Binds explicit `project_id` on import and explicitly rejects duplicate subagent basenames, >32 subagent uploads, or TraceVista `subagent_files` (`400`).
2. **Frozen-v5-Aligned Offline 4-Surface Frontend (`apps/console/index.html`, `apps/console/prc-v1.css`, `apps/console/prc-v1.js`)**:
   - Unified `PRC / 4-SURFACE` topbar with run picker, segmented `1. Work | 2. Agents | 3. Trace | 4. Evolve` tabs, offline status indicator, and manual Import modal.
   - **Honest Empty State**: Presents Pi 1.10+ opt-in command + manual log upload modal when 0 registered sources exist.
   - **`1. Work` (Default)**: Real SVG pastel stage flowchart with pivot/drift highlighting, curved red rework edge, verbatim L1 drift anchor + Trace jump, `只看跑偏与拐点` filter (with explicit no-match notice), and TraceVista-style numbered accordion story rail hosting clickable subagent cards.
   - **`2. Agents`**: Full-width 3-column `PRC / FIELD` workspace (left `Agent Field` search/zone/agent rail + center dot-grid Root→Zones SVG spatial canvas with drag pan/wheel zoom + right fixed colored 4-stage forensic inspector + bottom epistemic status bar); single-agent runs render honest `mode="single_agent"` (`agents=[]`) + 4-stage forensic sheet.
   - **`3. Trace`**: Clean v5 card rows indexed by `turn_occurrence_id`, displaying `tool_name` / `tool_call_id` / `exit_code` / `file_evidence_level`, verbatim detail modal (`Esc` closes), and sticky lossless `← 返回` bar preserving zoom, pan, scroll, filters, and Evolve drawer state (Spec §2.2), with race-safe monotonic request tokens.
   - **`4. Evolve`**: Centered narrow Format C layout (Dreaming bar + black/white pill tabs + flat list + slide-over drawer) strictly driven by real `eval_badge` fields, bidirectional `定位 Work` / `定位 Agents` / `定位 Trace` evidence jumps, CAS `409` recovery, Critique Shadowing Ignore tags, and Safe Undo.
3. **API Security, Concurrency, Post-Commit Fault Injection & Headless Playwright E2E (`tests/test_pr4_ui_and_api.py`)**.

---

## 2. Empirical Receipts (`LOCALLY_VERIFIED`)

| Check | Result | Scope & Evidence |
| :--- | :--- | :--- |
| Syntax & Warning Check (`compileall -W error` + `node --check`) | **PASS** | `apps/console/`, `tests/test_pr4_ui_and_api.py`, `eval/golden_v1/run_eval.py` |
| PR-4 API Security, Concurrency, Buffer Integrity & Fault Injection (`tests/test_pr4_ui_and_api.py`) | **PASS (2/2)** | Missing/malformed Host `403`, cross-port Origin `403`, >16 MiB `413`, truncated body `400`, extreme JSON `400`, `project_id` binding, duplicate/>32/TraceVista subagent `400`, nonexistent Ignore `404` & duplicate Ignore `409`, zero host path leakage on `PermissionError`, SHA tamper parity (projection `409` + two-round Dreaming cross-cycle buffer quarantine + `PARTIAL` audit), threaded concurrent Apply+Ignore zero lost updates + stale `409`, post-commit Undo refresh fault still returns `200 committed=True` |
| Headless Chromium Playwright E2E (`tests/test_pr4_ui_and_api.py`) | **PASS (1/1)** | Desktop `1280×860`, 0 unexpected console/page errors, `expect_response`-synchronized assertions covering empty onboarding, multi-agent drift SVG flowchart + exact L7 `tool_end` drift anchor jump + composite `t1:occ1 · root` Turn chip isolation, 3-column `PRC / FIELD` zoom + real drag pan + `UNCLASSIFIED` inspector, Trace verbatim modal + lossless zoom/pan restore, quiet Dreaming, honest single-agent (`agents=[]`), active Dreaming + real `L1 门禁通过` badge + Evolve→Work/Agents/Trace jumps restoring exact `proposal_hash`, live CAS `409` recovery, Apply + concurrent user edit + Safe Undo (`SURGICAL_BLOCK_REMOVAL`), TraceVista subagent input disable, and clean no-drift pivot filter notice |
| Visual Screenshot Inspection (v5 Alignment) | **PASS (9/9 inspected)** | All 9 rendered desktop screenshots visually verified against frozen v5 design (`PRC / 4-SURFACE` topbar, Work SVG flowchart + story rail, 3-column `PRC / FIELD`, Trace clean cards + modal, Evolve Format C list + drawer) |
| Full Python Test Suite (`python3 -m unittest discover -s tests`) | **PASS (78/78 OK, 3 expected skips)** | T00 + PR-1 + PR-2 + PR-3 + PR-4 all green |
| Legacy Console Regression (`node tests/test_c_data.cjs`) | **PASS** | Legacy `apps/console/prc-c-data.js` invariants preserved untouched |
| Full-Scope Privacy & Secret Hygiene (`run_eval.py --mode offline --enforce`) | **PASS (53/53 files, 0 hits)** | Zero host paths, credentials, or private tokens across all T00–PR-4 files |
| Diff Hygiene (`git diff --check`) | **PASS** | Zero trailing whitespace or conflict markers |

---

## 3. Honest Gate Boundaries

- **Gate A / Gate B (Automated & Blind Holdout)**: PR-1 / PR-2 (`~/.prc/eval_holdout_v2/`) and PR-3 (`~/.prc/eval_holdout_pr3_v1/`) holdouts remain untouched and passing on `main@844ea22`; PR-4 touches zero PR-1/2/3 core engine files.
- **Gate C (Human Live Blind Usability & Safe Undo Sign-off)**: Remains user-owned until the user runs the local console against real unseen sessions + active/quiet Dreaming + Safe Undo verification.
