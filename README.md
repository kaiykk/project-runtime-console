<div align="center">

# Project Runtime Console (PRC)

**Local-first runtime observability, live anti-drift guardrails, and controlled self-evolution for coding agents.**

**English** | [简体中文](README.zh-CN.md)

[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-111827?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![Local-First](https://img.shields.io/badge/runtime-100%25%20local%20offline-0f766e?style=flat-square)](#security-privacy--verification)
[![Agents](https://img.shields.io/badge/agents-6%20coding%20agents-1d4ed8?style=flat-square)](#supported-agents)
[![Zero Build](https://img.shields.io/badge/ui-zero--build%20stdlib-374151?style=flat-square)](#quick-start)
[![Schema](https://img.shields.io/badge/schema-prc.events.v1-b45309?style=flat-square)](schemas/prc.events.v1.schema.json)

<br/>

<img src="docs/images/hero-live-guard.png" alt="Project Runtime Console — Live Guard Execution Tree" width="100%" />

</div>

---

**Project Runtime Console (PRC)** is a zero-build, loopback-only engineering console for developers running multi-agent coding sessions across **Codex, Claude Code, Antigravity / Orca, DeepSeek Harness (DSH), Gemini CLI, and Pi**.

Instead of grepping megabytes of JSONL or trusting an agent's self-reported *"all tests pass"*, PRC unifies the full execution lifecycle in one local console:

- **Watch live runs** in an expandable, auto-appending execution tree with real-time Git & behavior guardrails.
- **Audit all projects** over 7–30 days from an isolated SQLite cache without executing repository code.
- **Forensically inspect** stage drift, multi-agent delegation, and raw verbatim trace lines with lossless cross-surface navigation.
- **Evolve reusable rules** into a zero-Git local rule library (`~/.prc/rules/INDEX.md`) with recurrence tracking, lightweight rule GC, and opt-in offline reflection.

---

## Quick Start

No frontend bundler. No external server dependencies. Standard-library Python 3.11+ only (Python 3.14 `compression.zstd` or `zstandard` enables `.jsonl.zstd` DSH sessions).

```bash
git clone https://github.com/kaiykk/project-runtime-console.git
cd project-runtime-console

# Launch the local console (127.0.0.1 only, zero passive disk scanning on startup)
python3 apps/console/server.py 4173
```

Open **`http://127.0.0.1:4173`**:

1. **Monitor a running session**: Open **Live Guard (`实时监控`)** → select any active local session → watch steps stream in real time with Git & loop guardrails.
2. **Audit recent work across repos**: Open **Health (`0. 体检`)** → run an explicit 7–30 day cross-project checkup.
3. **Optional repo sync target**: Pass `PRC_REPO_ROOT=/path/to/repo` if you also want one-click sync from `~/.prc/rules/` into a repository's `AGENTS.md`.

```bash
PRC_REPO_ROOT=/path/to/your/repo python3 apps/console/server.py 4173
```

---

## Product Surfaces

### 1. Live Guard (`实时监控`) — Real-Time Execution Tree & Anti-Drift Guardrails

Attach to any active local session in one click—no configuration form required. PRC tails the canonical event stream and builds a continuously growing turn-by-turn execution tree:

- **Structured turn phases**: Automatically groups steps into **Read / Search → Edit → Test / Shell** branches with vertical turn flow connectors.
- **Honest error triage**: Separates resolved midway trial-and-error from unresolved failures with one-click jump.
- **Three deterministic guardrails**: Immutable baseline & test-skip protection, optional directory fence, and behavioral drift detection (repeated failure loops, A–B oscillation, iteration cap, command-bound self-report contradictions).
- **Zero-jargon action panel**: Translates alerts into plain language and generates copyable correction prompts for the active agent.

> See hero screenshot above. Also available as a standalone CLI & hook runner via `python3 -m packages.guard.cli` and [skills/prc-guard/SKILL.md](skills/prc-guard/SKILL.md).

---

### 2. Cross-Project Health Checkup (`0. 体检`)

Run bounded 7–30 day audits across all 6 local coding agents without polluting your imported run registry.

<p align="center">
  <img src="docs/images/health-checkup.png" alt="PRC Cross-Project Health Checkup and Evidence Drawer" width="96%" />
</p>

- **Worktree-unified project identity**: Resolves main repositories and linked Git worktrees onto a single local HMAC `project_key` via read-only `git_common_dir` inspection (zero host paths exposed in public JSON).
- **Two-dimensional triage**: Separates issue status (`NEED_ATTENTION`, `WATCH`, `NO_ISSUE_OBSERVED`) from evidence coverage—never mislabeling missing logs as healthy.
- **Human-in-the-loop confirmation**: Confirm real corrections or dismiss exploration false positives directly in the evidence drawer, then drill straight into `1. Work` with SHA-256 drift verification.

---

### 3. Trajectory & Multi-Agent Forensics (`1. Work` · `2. Agents` · `3. Trace`)

Inspect completed or drifted runs across three synchronized views backed by a lossless return stack (`← Return` restores zoom, pan, drawer state, and scroll offset).

<table>
  <tr>
    <td width="50%" valign="top">
      <img src="docs/images/work-drift-flow.png" alt="1. Work — Stage Trajectory Flow" width="100%" />
      <p align="center"><sub><b>1. Work</b> — Deterministic stage graph, drift pivots, rework edges, and subagent storylines.</sub></p>
    </td>
    <td width="50%" valign="top">
      <img src="docs/images/agents-field.png" alt="2. Agents — Multi-Agent Spatial Field" width="100%" />
      <p align="center"><sub><b>2. Agents (PRC / FIELD)</b> — 3-column spatial delegation map & 4-section verification inspector.</sub></p>
    </td>
  </tr>
</table>

- **Epistemic honesty**: Explicitly separates `AGENT_SELF_REPORT` from deterministic command exit codes and verified file changes. Subagents lacking explicit dispatch instructions are honestly marked unclassified instead of guessed.
- **Verbatim trace grounding (`3. Trace`)**: Every stage, drift callout, and rule proposal links to exact `(source_id, event_id, line, field)` verbatim text with hidden chain-of-thought recursively stripped at ingestion.

---

### 4. Zero-Git Local Rule Library & Dreaming v2 (`4. Evolve`)

Distill recurring cross-session friction into durable, verifiable rules—modeled after **OpenViking** and **AutoDream**, completely decoupled from Git or GitHub.

<p align="center">
  <img src="docs/images/evolve-library-gc.png" alt="4. Evolve — Local Rule Library, Rule GC, and Opt-In Reflector" width="96%" />
</p>

- **Zero-Git default (`~/.prc/rules/INDEX.md`)**: Works identically for Git repositories, skills, research folders, and study notes. Approved rules write atomically (`0600`) to `~/.prc/rules/` and regenerate a single agent-readable index (`~/.prc/rules/INDEX.md`).
- **Optional `AGENTS.md` sync**: Mirroring a rule into a repository's `AGENTS.md` is strictly opt-in, with automatic local repo candidate matching, `project_key` parity enforcement, `sha256` optimistic locking, and surgical Safe Undo.
- **Recurrence audit**: Automatically tracks whether an active rule's failure pattern recurs in subsequent sessions and surfaces one-click Safe Undo when a rule proves ineffective.
- **Lightweight Rule Pruning GC**: Detects duplicate/overlapping rules within the same scope, chronic recurring rules, and expired/covered cross-cycle buffer entries; retires redundant rules only upon explicit approval.
- **Opt-in Offline Reflector**: Built-in zero-network generalized reflection for custom user-confirmed corrections, plus an explicit opt-in **`AI Reflector`** button that passes sanitized quotes to a local read-only CLI while enforcing all L1 safety, anti-injection, and verbatim-anchor gates.

---

## Supported Agents

| Agent | Discovery / Import Path | Native Capabilities |
|---|---|---|
| **Codex CLI / Desktop** | `~/.codex/sessions/**/*.jsonl` | Auto-pairs child rollouts via `parent_thread_id`; handles >8 KB metadata headers; filters system wrappers |
| **Claude Code** | `~/.claude/projects/**/*.jsonl` | Auto-links `<stem>/subagents/*.jsonl` child transcripts |
| **Antigravity / Orca** | `~/Library/Application Support/orca/agy-sessions/**/transcript.jsonl` | Strips hidden `thinking` blocks and wrapper tags; live incremental tailing |
| **DeepSeek Harness (`dsh`)** | `~/.dsh/sessions/**/session*.jsonl.zstd` | Bounded 64 MiB streaming Zstd decompression; strips `reasoning` & system relays |
| **Gemini CLI** | `~/.gemini/tmp/*/chats/session-*.json` | Strips nested `thoughts` & `thought:true` hidden reasoning parts |
| **Pi Coding Agent** | `~/.pi/agent/sessions/**/*.jsonl` + `extensions/prc-pi/` | Both historical import and Pi 1.10+ opt-in fail-open live recorder |
| **TraceVista** | Manual upload (`.agent-state.json`) | Backward-compatible derived state snapshot import |

---

## Architecture

```mermaid
flowchart LR
  subgraph IN["1. Explicit Ingestion (Zero Passive Scan)"]
    A1["6 Coding Agents<br/>Codex · Claude · AGY · DSH · Gemini · Pi"]
    A2["Pi 1.10+ Opt-In Extension<br/>extensions/prc-pi/"]
  end

  subgraph CORE["2. Canonical Boundary & Identity"]
    CAN["canonical.py<br/>Strip hidden reasoning & secrets<br/>SHA-256 integrity · prc.events.v1"]
    ID["project_identity.py<br/>Read-only git_common_dir HMAC"]
    DB["~/.prc/ Local Stores (0600)<br/>registry.sqlite · audits/cache.sqlite"]
  end

  subgraph OBS["3. Deterministic Observation & Guard"]
    H["0. Health Checkup<br/>Cross-project 7–30d triage"]
    WAT["1. Work · 2. Agents · 3. Trace<br/>Two-stage projections & verbatim anchors"]
    G["Live Guard<br/>Incremental tail · Execution tree · 3 guardrails"]
  end

  subgraph EVO["4. Controlled Self-Evolution (Dreaming v2)"]
    DR["Dreaming + Opt-In Reflector<br/>Cross-session clustering + L1 safety gate"]
    LIB["~/.prc/rules/INDEX.md<br/>Zero-Git local rule library"]
    GC["Recurrence Audit & Rule GC<br/>Safe Undo · Optional AGENTS.md sync"]
  end

  A1 & A2 --> CAN --> ID --> DB
  DB --> H & WAT & G
  DB --> DR --> LIB --> GC
  GC -.bidirectional verbatim links.-> WAT
```

---

## CLI & Agent Skills

| Tool / Skill | Command / Path | Purpose |
|---|---|---|
| **Web Console** | `python3 apps/console/server.py 4173` | Start loopback-only 6-surface local console |
| **Explicit Discovery CLI** | `python3 apps/console/discovery.py discover --days 7` | Read-only metadata discovery (zero host paths printed) |
| **Weekly Audit CLI** | `python3 apps/console/weekly_audit.py run --days 7` | Cross-project health snapshot from isolated cache |
| **Anti-Drift Guard CLI** | `python3 -m packages.guard.cli check --pin <id>` | Hook-compatible (`0`/`2`/`3`/`1`) Git & behavior guardrail check |
| **Review Skill** | [skills/prc-review/SKILL.md](skills/prc-review/SKILL.md) | Let your daily coding agent discover & import sessions on demand |
| **Guard Skill** | [skills/prc-guard/SKILL.md](skills/prc-guard/SKILL.md) | Pin a 3-line task baseline and run early artifact judges before drift compounds |

---

## Security, Privacy & Verification

- **Loopback-only & zero passive scanning**: Binds strictly to `127.0.0.1`. Startup reads nothing from private agent directories; all mutation endpoints are POST-only with `Origin`/`Host` port parity and session CSRF protection.
- **Ingestion-boundary redaction**: Recursively strips `thinking`, `redacted_thinking`, `reasoning`, `thoughts`, API tokens, and host home directory paths before persistence or API emission.
- **Controlled writes & Safe Undo**: `~/.prc/rules/` and optional repo-local `AGENTS.md` writes use `0600` atomic temp-file swaps, symlink refusal at every path component, pre-apply backups, `sha256` optimistic locks, and non-destructive surgical undo.
- **Three-layer automated QA**:

```bash
# Layer 1: Full unit, security, property roundtrip, and Chromium Playwright E2E suite (95 tests)
python3 -m unittest discover -s tests -v
node --check apps/console/prc-v1.js
python3 -W error -m compileall -q apps packages tests eval scripts

# Privacy hygiene & offline L1/L2/L3 Eval gates (zero network calls)
python3 eval/golden_v1/run_eval.py --mode offline --enforce
python3 eval/golden_v1/run_eval.py --mode pr2-dev --enforce
python3 eval/golden_v1/run_eval.py --mode pr3-dev --enforce

# Layer 2: Isolated real-corpus replay gate (runs in a disposable temp PRC_HOME)
python3 scripts/qa_gate.py --days 14 --max-per-provider 8 --enforce
```

---

## Repository Layout

```text
project-runtime-console/
├── apps/console/        # Loopback HTTP server, v1 API, discovery/audit CLIs, zero-build 6-surface UI
├── packages/
│   ├── importers/       # Canonical sanitizer (prc.events.v1), 6-agent importers, project identity, registry
│   ├── projection/      # Deterministic Work / Agents / Trace projection engines
│   ├── audit/           # Bounded 6-agent scanner, isolated SQLite cache, cross-project triage
│   ├── guard/           # 3-line task pin, Chromium/canary early judge, live monitor, hook CLI
│   └── dreaming/        # Offline Dreaming, local rule library, bindings, recurrence audit, Rule GC, Reflector
├── extensions/prc-pi/   # Pi 1.10+ opt-in fail-open live recorder (TypeScript)
├── schemas/             # prc.events.v1.schema.json (JSON Schema Draft 2020-12)
├── skills/              # Agent skills (prc-review, prc-guard)
├── eval/golden_v1/      # Offline eval suites, Clopper-Pearson metrics, privacy hygiene scanner
├── scripts/qa_gate.py   # Isolated multi-provider real-corpus QA gate
├── docs/                # Specifications, UI contracts, architecture docs, and screenshots
└── tests/               # Unit, adversarial security, property, and Playwright E2E tests
```

---

## Documentation

- [System Specification (`PRC_V1_SPEC.md`)](docs/PRC_V1_SPEC.md)
- [Product North Star (`NORTH_STAR.md`)](docs/NORTH_STAR.md)
- [Current State & Capabilities (`current-state.md`)](docs/current-state.md)
- [Live Guard UI Contract (`D1_WEB_GUARD_UI_CONTRACT.md`)](docs/D1_WEB_GUARD_UI_CONTRACT.md)
- [Health Surface UI Contract (`D2_P3_HEALTH_UI_CONTRACT.md`)](docs/D2_P3_HEALTH_UI_CONTRACT.md)
- [中文文档 (`README.zh-CN.md`)](README.zh-CN.md)
