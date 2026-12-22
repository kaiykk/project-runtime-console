---
name: prc-guard
description: "PRC v2 Anti-Drift Guard (Direction 1): 3-line fail-closed baseline pinning, 5-minute early artifact Outside Judge (UI geometry / pipeline canary), and read-only Git fence + OpenHands-style stuck/review-cycle cap. Works standalone or as a 1-line Claude Code / Pi / pre-commit hook."
---

# PRC Guard — 3-Step Anti-Drift Workflow

Skip completely for small copy tweaks or single-file mechanical edits (`L0`). Use on multi-file features, UI work, eval/data pipelines, or unattended runs.

## Step 1 · 3-Line Fail-Closed Baseline Pin (`pin`)
Answer 3 concrete lines before editing:
1. **Which exact in-repo baseline file/screenshot must be inherited?** (`--ref` / `--immutable-ref` — fails closed if missing from repo!)
2. **What is the scope & cycle cap?** (`--forbid`, `--allow`, `--max-review-rounds 2`)
3. **What first-slice artifact proves direction in the first 5 minutes?** (UI layout check / 1–3 sample canary / verify command)

```bash
python3 -m packages.guard.cli pin \
  --repo . \
  --pin-id task_01 \
  --outcome "增量更新界面并保持冻结四面与三栏骨架" \
  --ref apps/console/index.html \
  --immutable-ref AGENTS.md \
  --forbid "packages/importers/**" \
  --max-review-rounds 2 \
  --save
```

## Step 2 · 5-Minute Early Artifact Outside Judge (`check-slice`)
Before building the full feature or scaling a batch run, verify the first real slice with an independent deterministic judge:

```bash
# UI layout & visibility geometry judge (real Chromium 1280x860, ~1s)
python3 -m packages.guard.cli check-slice \
  --kind ui_geometry \
  --url http://127.0.0.1:4173 \
  --screenshot ~/.prc/guards/first_slice.png

# Pipeline canary quality judge (catches 100% refusal / plan-only collapse on 1..3 outputs)
python3 -m packages.guard.cli check-slice \
  --kind canary_json \
  --canary-file ./canary_outputs.jsonl \
  --min-samples 2
```

## Step 3 · Read-Only Guard & Hook Integration (`check`)
Run out-of-band (or plug into Claude Code `Stop`/`PreToolUse` hook via exit codes `0`=OK, `2`=P0 violation, `3`=P1 cycle-cap/stuck):

```bash
python3 -m packages.guard.cli check \
  --pin ~/.prc/guards/<project_key>/task_01.json \
  --worktree . \
  [--log /path/to/session.jsonl --provider auto] \
  [--watch --interval 5 --notify]
```

## Hard Boundaries
- Strictly **read-only & fail-open** (never kills, blocks, or mutates a running Agent unless the user explicitly wires the exit code into their own host hook).
- Reuses PRC's unified `prc.events.v1` + `project_identity` + `projection` substrate (zero custom log parsers, zero raw private transcripts in Git).
