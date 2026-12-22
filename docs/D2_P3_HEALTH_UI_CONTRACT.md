# PRC v2 Direction 2 · Phase 3 (`0. 体检`) Frozen Visual & DOM Contract

> **Purpose**: Freeze the visual hierarchy, design tokens, 5 mandatory UI states, DOM anchors, and API contracts for the **`0. 体检` (`health`)** surface BEFORE writing any Phase 3 frontend code (`index.html`, `prc-v1.css`, `prc-v1.js`), strictly preventing UI drift from the frozen v5 `PRC / 4-SURFACE` console design language.

---

## 1. Visual Design System Inheritance (Zero New Palette / Zero Drift)

Phase 3 **MUST** reuse 100% of existing CSS tokens from `apps/console/prc-v1.css`:
- **Canvas & Surfaces**: `--canvas: #f7f7f4`, `--surface: #ffffff`, `--soft: #fafaf7`, `--hairline: #e4e4df`, `--hairline-soft: #efeee9`, `--hairline-strong: #cfcdc4`.
- **Typography & Ink**: `--ink: #22231e`, `--body: #55544e`, `--muted: #6e6c63`, `tabular-nums`, `--font-sans` / `--font-mono`.
- **Semantic Pills (Dual-Dimension Epistemic Honesty)**:
  - `NEED_ATTENTION` (`需处理`): `.pill.fail` (`#cf2d56` on `#fceef2`, border `#eab0c0`)
  - `WATCH` (`值得关注`): `.pill.amber` (`#9e5f1f` on `#fff7eb`, border `#f0dcbd`)
  - `NO_ISSUE_OBSERVED` (`近期未发现明确问题`, never `HEALTHY`): `.pill.ok` (`#1f8a65` on `#edf8f3`, border `#bfe4d3`)
  - `UNKNOWN` (`尚无法判断`): neutral `.pill` (`#6e6c63` on `#fafaf7`)
  - Coverage badges: `SUFFICIENT` (`覆盖充分` `.pill.blue`), `PARTIAL` (`部分覆盖` `.pill.amber`), `INSUFFICIENT` (`覆盖不足` `.pill`), `NONE` (`无可用证据` `.pill`).
- **Primary Accent (`#f54e00`)**: Reserved exclusively for the single primary action CTA (`立即运行 N 天体检`) and accent links (`← 返回体检` / inline actions).
- **Drawer Pattern**: Reuse existing Format C slide-over `.drawer` (`560px`, right slide-over, subtle backdrop, Esc & backdrop close) for the **Project Evidence Drawer**.

---

## 2. Frozen Topbar & Navigation Contract (`1280×860` Single-Line Guarantee)

```text
PRC / CONSOLE  [ runSelect (compact) ] [ 移除 ]   ( 0. 体检 [N] │ 1. Work  2. Agents  3. Trace  4. Evolve [0] )   ● 离线就绪  [ 发现近 7 天 ] [ 手动导入 ]
```

- New tab button `#navHealth` (`data-surface="health"`, `role="tab"`) prepended inside `.surface-tabs`, separated from `1. Work`–`4. Evolve` by a subtle `1px` vertical divider `.stab-sep`.
- Badge `#healthAttentionBadge` inside `#navHealth` displays `need_attention_count` (hidden when `0`).
- **Zero-Run Decoupling**: Opening `0. 体检` MUST NEVER be blocked by `!state.bundle` (zero registered runs in `registry.sqlite`).
- **Default Landing Surface**:
  - Default initial surface becomes `health` (`0. 体检`).
  - Navigating to `1. Work` / `2. Agents` / `3. Trace` with zero registered runs continues to show `#emptyOnboarding` (with an added quick button to jump to `0. 体检`).

---

## 3. Frozen DOM Anchors (Playwright Regression Checklist)

| Anchor ID / Selector | Role |
| :--- | :--- |
| `#navHealth` | Topbar tab `0. 体检` (`data-surface="health"`) |
| `#healthPage` | Outer centered page container (`max-width: 1060px`) |
| `#healthHeader` | Title, scope statement (`仅基于 6 工具历史会话证据 · 不执行仓库构建/测试`), days selector (`#healthDaysSelect`), run CTA (`#runHealthAuditBtn`), last-run timestamp + mode tag |
| `#healthStaleBanner` | Conditional stale warning banner when latest audit is >7 days old (State 5) |
| `#healthRunningBanner` | Conditional non-reentrant scanning progress banner while `POST /api/v1/audit/run` is in flight (State 3) |
| `#healthCoverageBar` | Coverage summary bar (`覆盖 X 个项目 · Y 个根会话 · Z 解析失败 · W 超限跳过`) + expandable 6-provider manifest toggle (`#toggleCoverageManifestBtn`, `#healthCoverageDetails`) |
| `#healthTruncatedBanner` | Conditional warning banner when `scan_meta.truncated` or `total_parse_failed > 0` or `total_skipped_over_budget > 0` (State 4) |
| `#healthEmptyState` | First-run honest empty state (zero passive scan on startup; primary CTA `#firstRunHealthAuditBtn`, State 2) |
| `#healthGroupNeedAttention` | Priority group 1: `需处理` project cards (expanded by default) |
| `#healthGroupWatch` | Priority group 2: `值得关注` project cards (expanded by default) |
| `#healthGroupClean` | Priority group 3: `近期未发现明确问题` project cards (compact collapsible list when >4 projects so actionable items stay above the fold) |
| `#healthGroupInsufficient` | Priority group 4: `尚无法判断 / 覆盖不足` project cards (rendered when `unknown_count > 0`) |
| `#healthUnscopedRow` | Dedicated footer strip for `UNSCOPED` sessions (`未归属项目 · 不参与项目进化`) |
| `.health-card[data-project-key]` | Project card containing strictly 4 information blocks: header + dual-dimension badges, 1–2 line categorized summary + resolution note, session/signal metrics strip, and 3 actions (`查看关键证据`, `一键深挖相关会话`, `查看进化候选`) |
| `#healthDrawer` / `#healthDrawerBackdrop` | Right Format C Project Evidence Drawer listing flagged sessions, verbatim evidence quotes (`event_id`, line, tier badge), inline two-tier confirmation buttons (`确认为纠偏`, `正常探索(误报)`, `后续已解决`), and per-session `一键深挖进入 Work ↗` |
| `#healthDriftAlert` | Explicit honest source-drift/missing banner inside drawer when `POST /api/v1/audit/drilldown` returns `SOURCE_DRIFTED_SINCE_AUDIT` or `SOURCE_MISSING_OR_MOVED` (never silently opens mismatched content) |

---

## 4. Mandatory 5 UI States (All Verified by Playwright E2E + Screenshots)

1. **State 1 · Populated Report + Project Evidence Drawer**: Full triage cards, expandable 6-provider manifest, slide-over drawer with inline two-tier confirmation (`POST /api/v1/audit/confirm`) updating signal counts immediately.
2. **State 2 · First-Run Empty State (Zero Passive Scan)**: `GET /api/v1/audit/latest` returns `snapshot: null`; zero files scanned automatically; clear hero CTA `开始首次 7 天跨项目体检`.
3. **State 3 · Scanning In Progress (Non-Reentrant Lock)**: `#runHealthAuditBtn` disabled (`体检运行中…`), `#healthRunningBanner` visible, concurrent `POST /api/v1/audit/run` returns HTTP `409 AUDIT_RUN_IN_PROGRESS`.
4. **State 4 · Partial Coverage / Truncated / Parse Errors**: `#healthTruncatedBanner` visibly reports exact skipped/failed counts; affected cards show `部分覆盖` or `覆盖不足`.
5. **State 5 · Stale Report (>7 Days Old)**: `#healthStaleBanner` alerts user (`上次体检已是 N 天前，当前结果可能已过期`) with one-click re-run button.

---

## 5. Phase 3 Backend API Contract (`apps/console/v1_api.py`)

All endpoints enforce localhost `Host`/`Origin` validation, `X-PRC-CSRF` on `POST`, fixed public error codes, and zero host-path leakage:

- `GET /api/v1/audit/latest` — Reads `~/.prc/audits/index.json` + latest snapshot (`0` disk scan of provider logs). Returns `{ has_snapshot, index, snapshot, is_stale, stale_days, audit_running }`.
- `GET /api/v1/audit/snapshots/<audit_id>` — Loads a specific saved snapshot (`404` if missing/invalid ID).
- `POST /api/v1/audit/run` — Explicitly triggers `run_project_audit(days=7|14|30, trigger_mode="manual", ...)` guarded by an in-process non-reentrant lock (`409` if already running). Returns `{ snapshot, index, is_stale: false }`.
- `POST /api/v1/audit/confirm` — Records a two-tier confirmation verdict (`CONFIRMED_HUMAN_CORRECTION` / `NORMAL_EXPLORATION_FALSE_POSITIVE` / `RESOLVED_LATER`) via `AuditCacheStore.record_confirmation()` AND re-projects the current saved snapshot in-place so UI counts & triage statuses immediately reflect user confirmation without rescanning disks.
- `POST /api/v1/audit/drilldown` — Verifies original source files via `AuditCacheStore.resolve_private_drilldown_entry(provider, logical_root_session_key, bundle_sha256)`.
  - If `status == "MATCHED"` (or caller explicitly passes `allow_drifted_latest: true` after viewing drift warning): imports the specific verified bundle into `registry.sqlite` (idempotently reusing existing `source_id` if already imported) and returns `{ status: "READY", source_id, provider, already_imported }`.
  - If `status in ("SOURCE_DRIFTED_SINCE_AUDIT", "SOURCE_MISSING_OR_MOVED", "CHILD_SOURCE_MISSING")`: returns HTTP `409` with `{ status, error_code, expected_sha256, current_sha256? }` and **does NOT silently import** until user confirms.

---

## 6. Lossless Return Stack (`0. 体检` ↔ `1. Work / 2. Agents / 3. Trace / 4. Evolve`)

- Extending `state.nav.returnStack` frames with `{ surface: 'health', audit_id, project_key, drawer_open, scroll_top, label: '返回体检' }`.
- Drilling down from `0. 体检` into `1. Work` displays sticky `#returnBar` (`← 返回体检`); clicking it restores `0. 体检`, re-opens the same project drawer if it was open, and restores exact `scroll_top`.
