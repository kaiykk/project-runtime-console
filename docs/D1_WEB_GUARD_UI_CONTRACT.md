# PRC v2 · Web Live Guard Monitor (`实时监控`) Unified Frozen Contract (v3.1)

> **Status**: Freeze Candidate `v3.1` (addresses every Stage 1–2 and Round 2 finding: `P0-A..D`, `P1-1..4`, `F1`, and P2 layout/CSS integration).
> **Scope**: Local, strictly read-only, near-real-time deviation observer exposing Direction 1 (`packages/guard/`) inside `http://127.0.0.1:4173`, designed to dogfood live Phase 4 development without modifying the workspace or active Agent sessions.

---

## 0. Prerequisite Substrate Bug Fix (`F1`, Must Land First in T08)

Before wiring the Web UI to live streams, fix the verified bug in `packages/guard/checker.py:144-153`:

- **Root Cause**: `packages.importers.canonical.iter_jsonl_bytes()` returns `(rows, integrity_str, meta)` where `integrity_str` is `"COMPLETE" | "CORRUPT_TAIL_SKIPPED" | "PARTIAL"`. Treating this non-empty string as boolean `has_corrupt` falsely rejects healthy `"COMPLETE"` `prc.events.v1` streams as `CORRUPT_MIDSTREAM_PRC_EVENTS_JSONL`.
- **Required Fix**: Check `integrity_str` explicitly and handle the exact `canonical.py:1661` first-line boundary:
  - Note: `iter_jsonl_bytes(b"{")` returns `(rows=[], integrity="PARTIAL", bad_lines=[1])` because `CORRUPT_TAIL_SKIPPED` requires `len(rows) > 0`.
  - `"COMPLETE"` → accept all parsed rows (`log_coverage="AVAILABLE"`).
  - Unfinished very-first line (`rows == []` AND raw bytes contain a single non-empty line with NO trailing `\n`, e.g., `b"{"`) → buffer the unfinished prefix and report `0` events + `log_coverage="PARTIAL"` (NOT fatal corruption); any `\n`-terminated malformed first line or mid-stream corruption MUST fail closed with `CORRUPT_MIDSTREAM_PRC_EVENTS_JSONL`.
  - `"CORRUPT_TAIL_SKIPPED"` (`len(rows) > 0` with unfinished trailing line) → accept parsed rows, buffer trailing bytes, set `log_coverage="PARTIAL"`.
  - `"PARTIAL"` (all other cases: `\n`-terminated bad line or mid-stream corruption) → fail closed with `CORRUPT_MIDSTREAM_PRC_EVENTS_JSONL`.
- **Required Regression Coverage (7 Streaming States)**:
  (1) complete stream, (2) first record still partial/incomplete (`rows == []`, `CORRUPT_TAIL_SKIPPED`), (3) complete + partial trailing line, (4) partial tail completed on next append, (5) mid-stream corruption, (6) file truncation followed by regrowth, (7) file rotation/replacement (inode change or same-inode same-size rewrite detected via `mtime_ns` + `head_sha256`).

---

## 1. Epistemic & Hard-Boundary Guarantees (`AGENTS.md` Compliance)

1. **Read-Only / Fail-Open**: Guard NEVER executes `git checkout/reset`, NEVER modifies the repository or session logs, NEVER stops/kills/retries/forks a running Agent, and NEVER mutates `Evolve` target repository or write authorization.
2. **Zero Passive Background Scan**: `GET /api/v1/guard/status` ONLY reads cached pin metadata under `~/.prc/guards/` and in-memory watcher state. It NEVER runs `git` subprocesses or scans local chat directories on page load.
3. **Explicit Binding & Identity Re-Verification (No `auto_attach_log`)**:
   - Automatic "newest active log" attachment is permanently removed.
   - Users attach a log ONLY via explicit `POST /api/v1/guard/discover-logs` (covering BOTH native discovery candidates from `apps/console/discovery.py` AND registered live Pi `prc.events.v1` streams in `registry.sqlite` / `~/.prc/runs/`) → explicit selection of ONE opaque `candidate_id` (or `live_run_id`).
   - Each watch session locks an immutable binding tuple:
     `{binding_id, binding_gen, project_key, worktree_id, worktree_real_fingerprint, pin_id, pin_sha256, base_commit, initial_dirty_snapshot, log_source_kind ("native_candidate"|"live_pi_run"|null), log_ref_id, log_inode, log_dev, log_head_sha256}`.
   - Server re-verifies `worktree_real_fingerprint` (matches `pin.project_key`), `pin_sha256`, and `(log_inode, log_dev, log_head_sha256)` on start, rebind, and every poll. If the bound log vanishes, rotates, or is replaced in-place, ONLY the log lane degrades (`日志来源已变更/不可用 · 请重新显式绑定`); never silently hops to another log.
   - Because `resolve_project_identity()` intentionally unifies multiple worktrees under one `project_key`, when a bound log does not carry verified proof of the exact target worktree path, the UI MUST display **`日志-工作树关联未验证`** and prohibit causal attribution between log events and Git diffs.
4. **4-Dimensional Status Model & Zero False-Green Invariants**:
   Every monitor snapshot MUST independently report:
   - `observer_state`: `"IDLE" | "CHECKING" | "WATCHING" | "STOPPED" | "DISCONNECTED"`
   - `source_coverage`:
     - `git`: `"AVAILABLE" | "DEGRADED" | "UNAVAILABLE"`
     - `log`: `"NOT_ATTACHED" | "AVAILABLE" | "PARTIAL" | "UNAVAILABLE" | "STALE"`
     - `log_worktree_correlation`: `"VERIFIED" | "UNVERIFIED" | "NOT_ATTACHED"`
     - `base_commit_fallback`: `bool` (true when `pin.base_commit` was missing/invalid and fell back to `HEAD`)
     - `checked_immutable_count`: `int`, `total_immutable_count`: `int`, `skipped_diff_files_count`: `int`
   - `rule_verdict`: `"NO_ANOMALY_OBSERVED" | "P1_DRIFT" | "P0_VIOLATION" | "INDETERMINATE"`
   - `execution_evidence`: `"NONE" | "ACTIVITY_OBSERVED" | "TERMINAL_ENDED" | "TERMINAL_ABORTED" | "TERMINAL_UNKNOWN"`
   - **Zero False-Green Rules (Single Shared Evaluator)**:
     - Topbar dot (`#guardLiveDot`), status strip (`#guardCoverage`), guardrail cards, `#guardInspector`, and handoff `covNotes` MUST all call ONE single shared coverage/health evaluator (`isCleanHealthy(snapshot)`):
       `observer_state == "WATCHING" && rule_verdict == "NO_ANOMALY_OBSERVED" && source_coverage.git == "AVAILABLE" && source_coverage.log in {"NOT_ATTACHED", "AVAILABLE"} && !base_commit_fallback && skipped_diff_files_count == 0`.
     - Whenever `isCleanHealthy(snapshot)` is `False` (including `IDLE`, `STOPPED`, `INDETERMINATE`, `DEGRADED`, `PARTIAL`, `STALE`, `UNAVAILABLE`, `base_commit_fallback`, or `skipped_diff_files_count > 0`), NO surface component may render a global green "healthy/clean" badge or state `"Git 与日志均可用"`.
5. **Privacy & Security**:
   - Reuse `apps/console/server.py` loopback bind + `v1_api.py` localhost `Host`/`Origin`/port checks + `X-PRC-CSRF` on all `POST` endpoints + fixed public error catalog.
   - Browser ONLY holds opaque IDs (`worktree_id`, `candidate_id`, `live_run_id`, `pin_id`, `binding_id`, `finding_instance_id`); arbitrary paths/commands/URLs are rejected.
   - Unified redaction (`sanitize_field_str` + zero `/Users/...` or `/home/...` host path check + hidden-reasoning strip) on ALL API responses, history, macOS notifications, and handoff drafts.
   - Frontend uses strictly safe DOM APIs (`document.createElement` + `textContent` + `addEventListener`); **ZERO `innerHTML` and ZERO inline `onclick`**.

---

## 2. Node, Edge & Guardrail Data-Source Mapping (Zero Fabrication)

### 2.1 Pre-Existing Dirty Files (`initial_dirty_snapshot`) vs `check_git_fence()`
- At attach, capture `initial_dirty_snapshot: dict[rel_path, {status, sha256 | null}]` (`sha256=null` if binary/oversized/unreadable → labeled `二次修改无法比较`).
- **`check_git_fence()` keeps its strict current judgment** (NO silent exemption of pre-existing violations!). If a pre-existing dirty file violates `allowed_globs` or `forbidden_globs`, `check_git_fence()` STILL emits `FORBIDDEN_PATH_WRITE` (P0), and the UI annotates its origin honestly:
  - `PRE_EXISTING_UNCHANGED` (`存量违规 · 连接前已存在，内容未变`)
  - `PRE_EXISTING_MODIFIED` (`存量文件 · 连接后再次修改`)
  - `NEW_SINCE_ATTACH` (`连接后新增变动`)

### 2.2 Layer A · Upper Progress Flow (`#guardStageFlow`)
Fixed-depth HTML/CSS layout constrained to `max-height: 270px; overflow-y: auto;` so expanding subtrees scrolls inside Layer A and **NEVER shifts Layer B (`#guardFenceGrid`) vertically**.

| Mode | Rendered Nodes | Authoritative Data Source | Hard Prohibitions |
| :--- | :--- | :--- | :--- |
| **Git-Only** (`log == NOT_ATTACHED` or `UNAVAILABLE`) | `0. 任务基线 (Pin)` → `1. 首次采样存量` → `2. 最近观测变化` (classified by `PRE_EXISTING_UNCHANGED` / `PRE_EXISTING_MODIFIED` / `NEW_SINCE_ATTACH`) | `pin.json` + `initial_dirty_snapshot` + current `git status --porcelain=v1 -uall` / `git diff --name-status` | No Agent stages, no subagents, no tool progress, no `% complete` |
| **Log-Attached** (`log in {AVAILABLE, PARTIAL, STALE}`) | `0. 任务基线 (Pin)` → Derived stage nodes (`stage_1..N`, max 7, **explicitly badged `DERIVED`**) | `packages/projection/work.py:project_work()` over cached canonical events; child nodes render ONLY from real canonical events for that stage/agent (subagent nodes require real canonical action/dispatch events under that `agent_id` and preserve `CONFIRMED`/`PROVISIONAL`/`UNCLASSIFIED` badges) | **NEVER** label a stage `"已过关"` or `"安全锚点"`; **NEVER** attach Git diffs as causal children of a derived stage (even when Claude Code `Write/Edit` emits `file_evidence_level="REQUESTED", verification_status="UNVERIFIED"`!) |

### 2.3 Layer B · Fixed Task-Level 3 Guardrails (`#guardFenceGrid`)
Always anchored in a stable band below Layer A with zero fake stage-to-fence connectors; maps **all 8 `packages/guard/checker.py` rules**:

| Guardrail Card | Mapped Rules | Severity & Coverage Rules |
| :--- | :--- | :--- |
| **护栏 1 · 基线与测试保护** (`#fenceBaseline`) | `IMMUTABLE_BASELINE_CHANGED` (**P0**), `TEST_DELETION_OR_SKIP` (**P0**) | Dynamically renders `checked_immutable_count / total_immutable_count`; surfaces `base_commit_fallback` or `skipped_diff_files_count > 0` as amber `DEGRADED`; NEVER displays `"本次未发现异常"` when P0 or degraded |
| **护栏 2 · 修改范围红墙** (`#fenceScope`) | `FORBIDDEN_PATH_WRITE` (**P0** — both `forbidden_globs` & outside non-empty `allowed_globs`) | Driven strictly by real findings (never hardcoded path prefixes); labels pre-existing vs new violations explicitly |
| **护栏 3 · 行为与验证** (`#fenceBehavior`) | `COMMAND_BOUND_SELF_REPORT_CONFLICT` (**P0**), `STRATEGY_LOOP` (**P1**), `ITERATION_CYCLE_CAP_EXCEEDED` (**P1**), `OPENHANDS_STUCK_REPEAT` (**P1**), `OPENHANDS_STUCK_ALTERNATION` (**P1**) | `NOT_ATTACHED`/`UNAVAILABLE` → neutral gray `未连接日志 · 无法判断`; `PARTIAL`/`STALE` → amber coverage warning; `COMMAND_BOUND_SELF_REPORT_CONFLICT` turns card **RED (P0)**; empty `target_hints` renders `"连续同类失败（目标未确认）"` |

---

## 3. Alert Lifecycle, Rule-Specific Recovery, Evidence Types & Safe Handoff

### 3.1 In-Flow Non-Overlapping Alert Region (`#guardAlertRegion`)
- Rendered strictly **in-flow at the top of `#guardCanvas`** (left column only — `0px` overlap with `#guardInspector` or `header.topbar`).
- **Priority Order**: Active **P0** ALWAYS takes first focus & CTA priority (`1. 查看 P0 证据` → `2. 查看关联 P1 告警` → `3. 整理续聊交接草稿`).
- **Desktop Notification Honesty**: Displays `"已发送 macOS 通知"` ONLY when `notify_macos_finding()` returned `True`; otherwise displays `"桌面通知未发送"` / `"通知未开启"`.

### 3.2 Stable `finding_key`, Recurrence `occurrence_seq` & Strict Rule-Specific Recovery
- Content-anchored `finding_key = sha256(f"{binding_gen}|{rule_code}|{norm_target_or_sig}|{first_seen_anchor}")[:24]` (immune to native importer `source_id`/`event_id` recomputation on file growth).
- Each alert occurrence gets a monotonic `occurrence_seq` (`finding_instance_id = f"{finding_key}#{occurrence_seq}"`). Client `dismissedKeys` stores `finding_instance_id`, so a recurrence after recovery increments `occurrence_seq` and ALWAYS re-alerts (never swallowed by an old dismissal!).
- **Strict Per-Rule Recovery Semantics (Zero False-Safe Clearance)**:
  - **`COMMAND_BOUND_SELF_REPORT_CONFLICT` (P0)**: **NEVER auto-recovers / NEVER erased**. Remains `HISTORICAL_CONFLICT_RETAINED` (red) for the lifetime of the binding; a later passing verification command on the same target ONLY appends a separate `POST_CONFLICT_VERIFICATION_OBSERVED` fact (never washes away the recorded self-report contradiction).
  - **`STRATEGY_LOOP` (P1)**: Transitions to `RECOVERED_EVIDENCE` **ONLY** when ALL hold: (a) `source_coverage.log == "AVAILABLE"` (never while `PARTIAL`/`STALE`), (b) same `agent_id`, (c) `target_hints` is non-empty and confirmed (unconfirmed targets stay `ACTIVE_PERSISTING`), AND (d) a strictly later verification command targeting that **same confirmed target** has **unambiguous non-conflicting success** (`is_error is False` AND `(exit_code is None or exit_code == 0)` — failure evidence ALWAYS wins: e.g., `codex.py:988-1013` emitting `exit_code == 0` with `is_error is True` MUST NOT trigger recovery!). An unrelated command (e.g., `ruff check` after `pytest` failed) NEVER clears it!
  - **`OPENHANDS_STUCK_REPEAT` / `OPENHANDS_STUCK_ALTERNATION` (P1)**: Transitions to `RECOVERED_EVIDENCE` ONLY when `source_coverage.log == "AVAILABLE"` and the same `agent_id` produces ≥2 distinct non-repeating progress tool results without error strictly after the stuck window.
  - **`ITERATION_CYCLE_CAP_EXCEEDED` (P1)**: Sticky cap for the active task cycle; remains `ACTIVE_PERSISTING` until a `VERIFIED_HUMAN` interactive reset input is observed or user starts a new binding/Pin.
  - **Git Guardrail Findings (`FORBIDDEN_PATH_WRITE`, `IMMUTABLE_BASELINE_CHANGED`, `TEST_DELETION_OR_SKIP`)**: Transition to `RECOVERED_EVIDENCE` ONLY when a subsequent Git check with `source_coverage.git == "AVAILABLE"` and `skipped_diff_files_count == 0` no longer observes that violation.
  - **`OBSERVER_STOPPED`**: Stopping watch freezes the last snapshot with explicit stopped banner (never clears findings into green).

### 3.3 Reversible View-Only Soft-Pruning
- Users may hide non-P0 noisy child nodes (`隐藏`) and restore all (`#guardRestoreHidden`).
- Risk computation ALWAYS runs **before** hidden-node filtering; parent nodes ALWAYS display a non-hideable summary pill (`已隐藏 N · 含最高 P1`); any active **P0** item cannot be hidden and auto-surfaces if newly triggered.

### 3.4 Strictly Typed 4-Class Evidence Model (`canonical.py:122` Allowlist Compliant)
Every finding carries `evidence_refs[]`, where each ref declares an exact `evidence_type` plus explicit event identity (`source_id`, `source_revision`, `event_id`, `agent_id`, `turn_occurrence_id`, `tool_call_id`, `line`, `field`, `quote`):
1. **`VERBATIM_FIELD`**: Permitted **ONLY** when `field in {"text", "prompt", "result_text", "dispatch_prompt"}` (matching `packages/importers/canonical.py:122`), pre-scoped to the exact `(source_id, source_revision, event_id)` (NEVER searched globally across parent/child events sharing a line number!), and verified via `resolve_verbatim_anchor()`.
2. **`OBSERVED_EXIT_CODE`**: Real integer `exit_code` emitted by providers that actually record process exit codes (e.g. Codex — NEVER claimed for live Pi `tool_execution_end`, which only emits `is_error` + `result_text` at `extensions/prc-pi/index.ts:3119-3148`).
3. **`DERIVED_EXIT_CODE`**: Synthesized from `is_error` boolean (including live Pi `tool_execution_end`, explicitly labeled `DERIVED_EXIT_CODE · 由 is_error 推断`).
4. **`GIT_DIFF_HEADER`**: Git porcelain/diff evidence (never labeled `VERBATIM`).

- **Trace / Live Evidence Drilldown & Lossless Return**:
  - The **`在 Trace 核对逐字原文 →`** CTA (for imported sources) or **`查看实时逐字证据预览`** (for live Pi streams via Guard's dedicated `POST /api/v1/guard/evidence`, preserving `apps/console/v1_api.py:254-270` historical SHA-256 verification untouched!) renders **ONLY** when the selected finding has ≥1 verified `VERBATIM_FIELD` anchor (NEVER rendered on Git-only findings!).
  - Dismissing an alert banner adds ONLY the targeted `finding_instance_id` (never bulk-hiding all active findings).
  - Clicking a guardrail with multiple findings renders an explicit finding selector list inside `#guardInspector` keyed by `finding_instance_id` (never silently `.find()`-ing only the first finding).
  - Entering Trace pushes a lossless `returnStack` frame: `{surface: "guard", binding_id, snapshot_version, finding_instance_id, selected_node_id, expanded_ids, hidden_ids, scroll_top}`.

### 3.5 Node-Specific Handoff Draft, Honest Clipboard & Literal-Pathspec Git Guidance
- **`整理续聊交接草稿`** remembers `prevSelectedNodeId` and `prevFindingInstanceId` so `← 返回原证据` restores exact prior context.
- Generated prompt dynamically incorporates **selected `handoffNodeId` title & observed facts**, active Pin constraints, **any source coverage gaps** (`git`/`log`/`correlation`/`base_commit_fallback`), and active findings. Non-dismissible banner states it NEVER rolls back code or hijacks/forks live Agent sessions.
- **Honest Clipboard**: Calls `navigator.clipboard.writeText()`; on failure attempts textarea `execCommand("copy")` fallback; shows `"已复制 ✓"` ONLY on verified success, otherwise shows `"复制失败，请手动全选复制"`.
- **Literal-Pathspec Git Guidance** (on Git findings only):
  - Single-file restore command requires a dedicated server-side literal-path validator (rejects glob chars `* ? [ ]`, leading `-`, NUL/newline, `..`, symlinks; verifies `base_commit_fallback == False`, valid commit object, and `git cat-file -e <base_commit>:<rel_path>`).
  - Emits full POSIX shell quoting (`shlex.quote(f":(literal){rel_path}")` on server, handling embedded single quotes such as `docs/O'Brien.md` safely):
    `git diff <base_commit> -- <shlex_quoted_literal_pathspec>`
    `git checkout <base_commit> -- <shlex_quoted_literal_pathspec>`
  - Paired with mandatory warning: *"人工执行该命令会同时覆盖该文件当前的工作树修改与暂存区内容；PRC 不会自动执行。"* Paths that fail literal validation show manual inspection instructions only.

---

## 4. Full-Console Topbar, Native CSS Inheritance & 9 Mandatory States (`1280×860`)

### 4.1 Real Console CSS & Single Unified Topbar Threshold
- Directly inherits `apps/console/prc-v1.css` (zero redefinition of `.topbar`, `.pill`, `.btn`; all monitor styles strictly `.guard-*` scoped).
- Unified `1280×860` topbar height threshold: **`<= 58px`** across both §4.1 and `packages/guard/slice_judge.py` (`PRC_6TAB_CONSOLE_SPEC` asserting `#navHealth`, `#navWork`, `#navAgents`, `#navTrace`, `#navEvolve`, `#navGuard`, `0px` horizontal overflow, and non-overlapping `#guardCanvas` + `#guardInspector`).
- **Zero-Run Dispatch (`apps/console/prc-v1.js:519`)**: Dispatch `state.surface === "guard"` **before** the existing `if (!state.sources.length || !state.bundle)` empty-state gate so Git-only monitoring works with zero imported runs.
- Keyboard accessibility: all clickable cards/children carry `tabindex="0"`, `role="button"`, and `Enter`/`Space` handlers; zero design-commentary/tutorial fluff; `#guardIntervalSelect` wide enough (`min-width: 88px`) so `"每 5 秒"` never truncates.

### 4.2 Frozen DOM Anchors (Playwright Regression Checklist)
`#navGuard`, `#guardLiveDot`, `#guardPage`, `#guardControlBar` (`#guardPinSelect`, `#guardWorktreeSelect`, `#guardLogSelect`, `#guardDiscoverLogBtn`, `#guardIntervalSelect`, `#guardNotifyToggle`, `#guardCheckOnceBtn`, `#guardWatchToggleBtn`, `#openNewPinBtn`), `#guardCoverage`, `#guardAlertRegion`, `#guardCanvas`, `#guardStageFlow`, `#guardFenceGrid` (`#fenceBaseline`, `#fenceScope`, `#fenceBehavior`), `#guardRestoreHidden`, `#guardInspector`, `#guardEmptyState`, `#guardLogPickerModal`, `#guardNewPinModal` (`#pinIdInput`, `#pinWorktreeSelect`, `#pinOutcomeInput`, `#pinAllowedInput`, `#pinForbidInput`, `#pinRefsInput`, `#pinImmutableInput`, `#pinTestsPreserved`, `#pinMaxRoundsInput`, `#pinMaxFileCyclesInput`, `#pinFormError`).

### 4.3 Mandatory 9 UI States (All Verified in Fixed `1280×860` Viewport)
1. **Empty (No Pins Yet)** (usable when `!state.sources.length`)
2. **New Pin Modal + Fail-Closed Errors** (all 10 form inputs + `400 missing_pinned_baseline` & `409 pin_already_exists`)
3. **Git-Only Watching (`NO_ANOMALY_OBSERVED`)** (dirty files inside `allowed_globs` so real `check_git_fence()` genuinely returns 0 findings; Guardrail 3 neutral gray `未连接日志 · 无法判断`)
4. **Log-Attached Clean + Explicit Candidate Picker** (includes both native candidates & live Pi `prc.events.v1` stream options)
5. **P0-Only Alert** (`COMMAND_BOUND_SELF_REPORT_CONFLICT` turning Guardrail 3 red, using allowlisted `VERBATIM_FIELD` + `DERIVED_EXIT_CODE`)
6. **P1-Only Alert** (`STRATEGY_LOOP` with empty `target_hints` → `"连续同类失败（目标未确认）"`)
7. **Mixed P0 + P1 Alert + Node-Specific Handoff** (in-flow alert inside `#guardCanvas`, P0 prioritized first, Git P0 has NO Trace CTA, multi-finding selector in Inspector, literal pathspec checkout warning)
8. **Log Degraded / Partial Coverage** (Git fence stays independently active & reports P0 while log is `UNAVAILABLE` / `STALE`)
9. **Alert Recovery (`RECOVERED_EVIDENCE` on same confirmed target)** (distinct from permanent `HISTORICAL_CONFLICT_RETAINED` and `OBSERVER_STOPPED`)

---

## 5. Backend API, Decoupled Publishing & Honest Caching Scope (`apps/console/v1_api.py`)

All endpoints enforce localhost `Host`/`Origin`/port, `X-PRC-CSRF` on `POST`, fixed public error catalog, and zero `/Users/...` host paths:

| Endpoint | Method | Behavior & Invariants |
| :--- | :--- | :--- |
| `/api/v1/guard/status` | `GET` | Zero-scan read-only: returns cached Pin metadata, cached opaque worktree choices, and latest snapshot (`snapshot_version`, `binding`, 4-dim status, active/recovered findings with `finding_instance_id`, bounded `recent_history <= 50`). Never runs `git` or scans chat dirs. |
| `/api/v1/guard/worktrees` | `POST` | Explicit read-only `git -C <repo_root> worktree list --porcelain` returning opaque `worktree_id -> {label, branch, is_main, head_short}`. |
| `/api/v1/guard/discover-logs` | `POST` | Explicit opt-in candidate list merging (a) `apps/console/discovery.py` native candidates (`days=1..7`) and (b) registered live Pi `prc.events.v1` runs from `registry.sqlite` / `~/.prc/runs/`. Returns opaque `log_ref_id`, `log_source_kind`, provider, safe label, size, mtime, preview. Never auto-attaches. |
| `/api/v1/guard/pins` | `POST` | Validates `worktree_id`, calls `create_task_pin(...)`, then persists via **concurrent-safe exclusive creation** (`O_CREAT | O_EXCL` under per-project lock before atomic write) so duplicate `pin_id` strictly returns `409 pin_already_exists` without clobbering; missing baseline returns `400 missing_pinned_baseline`. |
| `/api/v1/guard/check` | `POST` | Locked, decoupled Git + optional Log check for `{pin_id, worktree_id, log_ref_id|null}` returning sanitized 4-dim snapshot + typed `evidence_refs[]`. |
| `/api/v1/guard/watch` | `POST` | `action="start" | "stop"`. Locks immutable binding tuple + `binding_gen++` + `initial_dirty_snapshot`. Runs decoupled Git & Log sampling; `stop` increments `binding_gen`, cancels pending notifications, sets `observer_state="STOPPED"`. |
| `/api/v1/guard/evidence` | `POST` | Fetches bounded, redacted evidence payload by `{binding_id, snapshot_version, finding_instance_id}`. |

### Honest Incremental & Decoupled Publishing Architecture
1. **Decoupled Git Publishing (Slow Log Never Blocks Git P0)**:
   - Git fence loop runs on its `interval_sec` cadence (`5..60s`) and publishes updated Git snapshots **immediately** into the shared versioned snapshot state.
   - Log ingestion runs in an independent bounded slot/worker keyed by `binding_gen`, merging its latest log-lane snapshot without blocking Git fence publication (so a 7.7s 60 MiB native log rebuild NEVER delays a Git P0 alert!).
2. **Format-Specific Caching (Zero False Equivalence Claims)**:
   - **`prc.events.v1` JSONL (including live Pi streams with `events_sha256 IS NULL`)**: true byte-offset incremental reader keyed by `(inode, dev, size, mtime_ns, head_sha256, byte_offset, partial_tail_bytes)`, handling unchanged stat (0 bytes read), append delta, first-line partial tail, truncation + regrowth, and same-inode rewrite. Leaves historical `/api/v1/runs/<id>/*` strict SHA-256 verification 100% untouched.
   - **Native 6 formats** (`codex`, `claude_code`, `antigravity`, `dsh`, `gemini_cli`, `pi` historical): stat-gated cache (`(inode, dev, size, mtime_ns, head_sha256)` unchanged → 0 bytes read) + rate-limited full rebuild (min 15s cooldown unless explicit manual `check`), surfacing `source_coverage.log = "STALE"` while cooling down.
   - *Performance target (to be measured during implementation, not pre-claimed)*: unchanged 60 MiB log stat-hit `< 10ms`; Git-only P0 visibility `< 5s`.
3. **Frontend Polling Hygiene**: Polls `GET /api/v1/guard/status` every `3–5s` when visible (pauses when `document.hidden`), non-reentrant via `AbortController` + monotonic seq, never resets selection, expanded state, hidden nodes, or scroll position.

---

## 6. Decoupled Mini-Fix (Tracked Independently from Guard Freeze)

- Fix `apps/console/prc-v1.js:834-835` so `#healthDrawer` formats `visibility_gaps` `{kind, reason}` objects into readable Chinese (`含 Provider 加密块`, `父子血缘冲突`, `日志不完整`, `缺少精确时间戳`) instead of `[object Object]`, verified by an independent regression test in `tests/test_d2_phase3_health_ui.py`.
