---
name: prc-review
description: AI-native local session review workflow for Project Runtime Console (PRC). Use when the user asks their host Agent (Claude Code, Codex, Pi, or Orca) to review recent AI sessions, inspect multi-agent delegation/drift, or evolve AGENTS.md rules from the last 7 days without manually browsing hidden folders.
---

# PRC Review — AI-Native Discovery & Selective Import Skill

PRC never passively scans private transcript directories on console startup. Instead, when the user asks to review recent projects/sessions, follow this exact 3-step opt-in flow:

## Step 1 · Discover Recent Sessions (Metadata Only)
Run the local read-only discovery CLI to list recent sessions across **Codex, Claude Code, Antigravity/Orca, DeepSeek Harness (DSH), Gemini CLI, and Pi** (automatically grouping multi-agent parent + child rollouts without printing raw private transcripts):

```bash
python3 apps/console/discovery.py discover --days 7 --json
```

Present a concise, grouped checklist to the user showing:
- Project name (`project_id`)
- Provider (`codex` / `claude_code` / `antigravity` / `dsh` / `gemini_cli` / `pi`) and auto-paired subagent count (`child_count`)
- Date (`updated_at`) and redacted preview (`title_preview`)
- Opaque `candidate_id`

## Step 2 · Let the User Choose
Ask the user which 1–3 `candidate_id` items (or project name) they want to import into PRC. Never bulk-import all sessions without explicit confirmation.

## Step 3 · Import Selected Bundles & Launch Console
Import ONLY the user-chosen `candidate_id` bundles (root + all auto-paired child logs are automatically bundled, sanitized of hidden reasoning/secrets, and registered in `~/.prc/`):

```bash
python3 apps/console/discovery.py import --ids <cand_id_1,cand_id_2>
```

Then ensure the local console server is running and share `http://127.0.0.1:4173`:

```bash
PRC_REPO_ROOT="$(pwd)" python3 apps/console/server.py 4173
```

## Safety Boundaries
- Never read or print `.env`, API keys, tokens, cookies, or raw unredacted session files.
- Never bypass user selection to bulk-import private histories.
- Never apply `AGENTS.md` / `CLAUDE.md` rule changes without human approval in the PRC `4. Evolve` drawer.
