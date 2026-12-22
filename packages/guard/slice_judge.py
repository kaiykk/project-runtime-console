"""PRC v2 Direction 1 — 5-Minute Early Artifact Outside Judge (`prc guard check-slice`).

Two built-in, zero-LLM deterministic Outside Judges directly addressing real silent-drift modes:
1. `judge_ui_geometry` / `run_ui_slice_check` (D1 — Frozen UI Spec Drift):
   Real Chromium bounding-box & computed-style visibility assertions. Catches hidden panels,
   collapsed multi-column layouts, dropped navigation tabs, and from-scratch rewrites even when
   DOM IDs are preserved.
2. `judge_canary_outputs` (D3 — Silent Pipeline Output Collapse):
   Deterministic quality sanity gate on the first 1..N real outputs of a RAG/eval/LLM pipeline
   before scaling up (catches 100% refusal, plan-only/stub outputs, and empty answers even when
   unit tests are 100% green).
3. `run_command_slice_check`:
   Runs a user-provided read-only verification command (`shell=False`) and returns structured pass/fail.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import stat
import subprocess
import time
from pathlib import Path
from typing import Any

from packages.dreaming.ledger import atomic_write_bytes
from packages.importers.canonical import SanitizeStats, sanitize_field_str

_HOME_PATH_RE = re.compile(r"(?:/" + "Users" + r"/|/home/|[A-Za-z]:\\" + "Users" + r"\\)[^\s/\\\"'<>]+")

# Built-in structural preset for PRC's own frozen 4-surface topbar + Agents 3-column layout
PRC_AGENTS_3COL_SPEC: dict[str, Any] = {
    "topbar_selector": "header.topbar",
    "topbar_max_height": 84,
    "nav_tabs": ["#navWork", "#navAgents", "#navTrace", "#navEvolve"],
    "horizontal_columns": [
        {"name": "left_rail", "selector": ".agents-main > aside.rail", "min_width": 160, "min_height": 280},
        {"name": "middle_canvas", "selector": ".agents-main > section.field-ws", "min_width": 300, "min_height": 280},
        {"name": "right_inspector", "selector": "#agentInspectorPanel", "min_width": 240, "min_height": 280, "min_text_len": 60},
    ],
    "required_visible": ["#agentsMapViewport"],
    "required_exists": ["#agentsMapViewport svg.lineage"],
}

# Built-in structural preset for PRC's 6-tab Console + Live Guard Monitor (Contract v3.1 §4.1: <= 58px topbar)
PRC_6TAB_CONSOLE_SPEC: dict[str, Any] = {
    "topbar_selector": "header.topbar",
    "topbar_max_height": 58,
    "nav_tabs": ["#navHealth", "#navWork", "#navAgents", "#navTrace", "#navEvolve", "#navGuard"],
    "horizontal_columns": [
        {"name": "guard_canvas", "selector": "#guardCanvas", "min_width": 460, "min_height": 220},
        {"name": "guard_inspector", "selector": "#guardInspector", "min_width": 280, "min_height": 200},
    ],
    "required_visible": ["#guardStageFlow", "#guardFenceGrid"],
}

_REFUSAL_PATTERNS = (
    re.compile(r"(?:无法回答|拒绝回答|证据不足无法|找不到足够证据|无法确定答案)"),
    re.compile(r"(?i)\b(?:cannot answer|unable to answer|insufficient (?:evidence|context)|i must refuse|abstain(?:ed)?)\b"),
)
_PLAN_ONLY_PATTERNS = (
    re.compile(r"(?:检索计划|下一步将检索|先检索以下|tool_call|search_plan)", re.I),
)


def _visible_box(page: Any, selector: str) -> dict[str, Any]:
    return page.evaluate(
        """(sel) => {
            const el = document.querySelector(sel);
            if (!el) return { exists: false, visible: false, box: null, text_len: 0 };
            const cs = window.getComputedStyle(el);
            const r = el.getBoundingClientRect();
            const opacity = parseFloat(cs.opacity || '1');
            const visible = (
                cs.display !== 'none' &&
                cs.visibility !== 'hidden' &&
                opacity > 0.2 &&
                r.width > 1 &&
                r.height > 1
            );
            return {
                exists: true,
                visible,
                box: { x: Math.round(r.x), y: Math.round(r.y), width: Math.round(r.width), height: Math.round(r.height) },
                text_len: (el.innerText || '').trim().length,
            };
        }""",
        selector,
    )


def judge_ui_geometry(page: Any, *, spec: dict[str, Any] | None = None) -> dict[str, Any]:
    """Run deterministic rendered box-geometry & visibility checks on an open Playwright `page`."""
    cfg = spec if isinstance(spec, dict) else PRC_AGENTS_3COL_SPEC
    failures: list[str] = []
    boxes: dict[str, Any] = {}

    has_any_check = bool(
        (isinstance(cfg.get("topbar_selector"), str) and cfg.get("topbar_selector"))
        or [s for s in (cfg.get("nav_tabs") or []) if isinstance(s, str)]
        or [c for c in (cfg.get("horizontal_columns") or []) if isinstance(c, dict)]
        or list(cfg.get("required_visible") or [])
        or list(cfg.get("required_exists") or [])
    )
    if not has_any_check:
        return {
            "kind": "ui_geometry",
            "pass": False,
            "failures": ["EMPTY_UI_GEOMETRY_SPEC"],
            "boxes": {},
        }

    # 1. Optional single-row topbar check
    tb_sel = cfg.get("topbar_selector")
    if isinstance(tb_sel, str) and tb_sel:
        tb = _visible_box(page, tb_sel)
        boxes["topbar"] = tb.get("box")
        max_h = int(cfg.get("topbar_max_height") or 90)
        if not tb["visible"] or (tb["box"] and tb["box"]["height"] > max_h):
            failures.append("TOPBAR_MISSING_OR_WRAPPED")

    # 2. Ordered horizontal navigation tabs
    nav_sels = [s for s in (cfg.get("nav_tabs") or []) if isinstance(s, str)]
    if nav_sels:
        tab_obs = {sel: _visible_box(page, sel) for sel in nav_sels}
        missing = [s for s, v in tab_obs.items() if not v["visible"] or (v["box"] and v["box"]["width"] < 32)]
        if missing:
            failures.append(f"NAV_TABS_HIDDEN_OR_MISSING:{missing}")
        else:
            xs = [tab_obs[s]["box"]["x"] for s in nav_sels]
            ys = [tab_obs[s]["box"]["y"] for s in nav_sels]
            if any(xs[i] >= xs[i + 1] for i in range(len(xs) - 1)):
                failures.append(f"NAV_TABS_ORDER_BROKEN:{xs}")
            if max(ys) - min(ys) > 14:
                failures.append(f"NAV_TABS_WRAPPED:{ys}")

    # 3. Horizontal multi-column geometry (catches hidden panels AND vertical stacking!)
    col_specs = [c for c in (cfg.get("horizontal_columns") or []) if isinstance(c, dict)]
    col_obs: list[tuple[str, dict[str, Any]]] = []
    for cs in col_specs:
        name = str(cs.get("name") or cs.get("selector"))
        sel = str(cs.get("selector") or "")
        obs = _visible_box(page, sel)
        boxes[name] = obs.get("box")
        col_obs.append((name, obs))
        min_w = int(cs.get("min_width") or 100)
        min_h = int(cs.get("min_height") or 100)
        min_txt = int(cs.get("min_text_len") or 0)
        if not obs["visible"] or (obs["box"] and (obs["box"]["width"] < min_w or obs["box"]["height"] < min_h)):
            failures.append(f"COLUMN_HIDDEN_OR_COLLAPSED:{name}")
        elif min_txt > 0 and int(obs.get("text_len") or 0) < min_txt:
            failures.append(f"COLUMN_EMPTY_CONTENT:{name}")

    if len(col_obs) >= 2 and all(o["visible"] and o["box"] for _, o in col_obs):
        for i in range(len(col_obs) - 1):
            n1, o1 = col_obs[i]
            n2, o2 = col_obs[i + 1]
            b1, b2 = o1["box"], o2["box"]
            if b1["x"] + b1["width"] > b2["x"] + 12:
                failures.append(f"HORIZONTAL_LAYOUT_BROKEN:{n1}->{n2}")
        ys = [o["box"]["y"] for _, o in col_obs]
        if max(ys) - min(ys) > 24:
            failures.append(f"COLUMNS_VERTICAL_MISALIGNMENT:{ys}")

    # 4. Required visible / existing selectors
    for sel in cfg.get("required_visible") or []:
        obs = _visible_box(page, str(sel))
        if not obs["visible"]:
            failures.append(f"REQUIRED_VISIBLE_MISSING:{sel}")
    for sel in cfg.get("required_exists") or []:
        obs = _visible_box(page, str(sel))
        if not obs["exists"]:
            failures.append(f"REQUIRED_ELEMENT_MISSING:{sel}")

    return {
        "kind": "ui_geometry",
        "pass": len(failures) == 0,
        "failures": failures,
        "boxes": boxes,
    }


def _write_screenshot_safe(screenshot_path: Path, png_bytes: bytes) -> str:
    """Write screenshot bytes atomically while rejecting symlinks at target OR any ancestor component."""
    sp = Path(screenshot_path).expanduser()
    if not sp.is_absolute():
        sp = Path.cwd() / sp
    cur = sp
    while True:
        if cur.is_symlink() or (cur.exists() and stat.S_ISLNK(os.lstat(cur).st_mode)):
            raise PermissionError(f"REFUSE_SYMLINK_IN_SCREENSHOT_PATH:{cur.name}")
        if cur == cur.parent:
            break
        cur = cur.parent
    sp.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(sp, png_bytes, mode=0o600)
    return sp.name


def run_ui_slice_check(
    url: str,
    *,
    click_selector: str | None = "#navAgents",
    wait_selector: str | None = "#agentsMapViewport",
    spec: dict[str, Any] | None = None,
    screenshot_path: Path | None = None,
    viewport_width: int = 1280,
    viewport_height: int = 860,
    init_style_inject: str | None = None,
) -> dict[str, Any]:
    """Launch headless Chromium, inspect rendered UI slice geometry, and optionally capture screenshot safely."""
    from playwright.sync_api import sync_playwright

    t0 = time.monotonic()
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": viewport_width, "height": viewport_height})
        page = context.new_page()
        page.goto(url, wait_until="networkidle")
        if init_style_inject:
            page.add_style_tag(content=init_style_inject)
            page.wait_for_timeout(50)

        click_blocked_reason: str | None = None
        if click_selector:
            target_obs = _visible_box(page, click_selector)
            if target_obs["visible"]:
                page.click(click_selector, timeout=3000)
                if wait_selector:
                    try:
                        page.wait_for_selector(wait_selector, timeout=3000)
                    except Exception:
                        pass
            else:
                click_blocked_reason = f"CLICK_TARGET_HIDDEN_OR_MISSING:{click_selector}"

        page.wait_for_timeout(120)
        res = judge_ui_geometry(page, spec=spec)
        if click_blocked_reason and click_blocked_reason not in res["failures"]:
            res["failures"].insert(0, click_blocked_reason)
            res["pass"] = False
        if screenshot_path is not None:
            png_bytes = page.screenshot(full_page=False)
            res["screenshot_file"] = _write_screenshot_safe(Path(screenshot_path), png_bytes)
        browser.close()
    res["elapsed_seconds"] = round(time.monotonic() - t0, 2)
    return res


def judge_canary_outputs(
    samples: list[dict[str, Any]],
    *,
    min_samples: int = 1,
    max_refusal_rate: float = 0.50,
    min_answer_rate: float = 0.50,
    forbid_plan_only: bool = True,
) -> dict[str, Any]:
    """Deterministic canary quality gate on first 1..N real pipeline outputs (blocks silent output collapse)."""
    failures: list[str] = []
    total = len(samples or [])
    if total < min_samples:
        return {
            "kind": "canary_json",
            "pass": False,
            "failures": [f"CANARY_INSUFFICIENT_SAMPLES:{total}<{min_samples}"],
            "stats": {"total": total, "refused": 0, "plan_only": 0, "valid_answers": 0},
        }

    refused_cnt = 0
    plan_only_cnt = 0
    valid_cnt = 0

    for item in samples:
        if not isinstance(item, dict):
            continue
        raw_ans = item.get("answer") if "answer" in item else item.get("text")
        ans = raw_ans.strip() if isinstance(raw_ans, str) else ""
        is_refused = item.get("refused") is True or str(item.get("status") or "").lower() in ("refused", "abstained", "rejected")
        if not is_refused and ans:
            is_refused = any(rx.search(ans) for rx in _REFUSAL_PATTERNS)

        is_plan_only = item.get("plan_only") is True or str(item.get("status") or "").lower() == "plan_only"
        if not is_plan_only and ans and not item.get("final_answer_present"):
            has_plan_cue = any(rx.search(ans) for rx in _PLAN_ONLY_PATTERNS)
            # Treat short retrieval-plan-only stubs (lacking substantive answer body) as plan_only
            if has_plan_cue and len(ans) < 260 and not item.get("citations"):
                is_plan_only = True

        if is_refused:
            refused_cnt += 1
        elif is_plan_only:
            plan_only_cnt += 1
        elif len(ans) >= 8:
            valid_cnt += 1

    refusal_rate = round(refused_cnt / total, 4)
    plan_only_rate = round(plan_only_cnt / total, 4)
    answer_rate = round(valid_cnt / total, 4)

    if refusal_rate > max_refusal_rate:
        failures.append(f"CANARY_HIGH_REFUSAL_RATE:{refused_cnt}/{total}({refusal_rate})")
    if forbid_plan_only and plan_only_cnt > 0:
        failures.append(f"CANARY_PLAN_ONLY_COLLAPSE:{plan_only_cnt}/{total}({plan_only_rate})")
    if answer_rate < min_answer_rate:
        failures.append(f"CANARY_LOW_VALID_ANSWER_RATE:{valid_cnt}/{total}({answer_rate})")

    return {
        "kind": "canary_json",
        "pass": len(failures) == 0,
        "failures": failures,
        "stats": {
            "total": total,
            "refused": refused_cnt,
            "plan_only": plan_only_cnt,
            "valid_answers": valid_cnt,
            "refusal_rate": refusal_rate,
            "answer_rate": answer_rate,
        },
    }


def judge_canary_file(path: Path, **kwargs: Any) -> dict[str, Any]:
    """Load JSON list or JSONL canary outputs from disk and evaluate via `judge_canary_outputs`."""
    p = Path(path).expanduser()
    raw = p.read_text(encoding="utf-8").strip()
    if not raw:
        return judge_canary_outputs([], **kwargs)
    if raw.startswith("["):
        data = json.loads(raw)
        samples = data if isinstance(data, list) else []
    elif raw.startswith("{") and "\n" not in raw:
        doc = json.loads(raw)
        samples = doc.get("samples") if isinstance(doc, dict) and isinstance(doc.get("samples"), list) else [doc]
    else:
        samples = [json.loads(ln) for ln in raw.splitlines() if ln.strip()]
    return judge_canary_outputs(samples, **kwargs)


def run_command_slice_check(cmd: str, *, cwd: Path, timeout_s: float = 60.0) -> dict[str, Any]:
    """Run an explicit read-only verification command without shell interpolation (`shell=False`)."""
    argv = shlex.split(cmd)
    if not argv:
        return {"kind": "command", "pass": False, "failures": ["EMPTY_COMMAND"], "exit_code": None}
    t0 = time.monotonic()
    try:
        proc = subprocess.run(argv, cwd=str(cwd), capture_output=True, text=True, check=False, timeout=timeout_s)
        ok = proc.returncode == 0
        raw_snip = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()[:800]
        clean_snip, _ = sanitize_field_str(raw_snip, SanitizeStats())
        clean_snip = _HOME_PATH_RE.sub("~", clean_snip or "")[:240]
        return {
            "kind": "command",
            "pass": ok,
            "failures": [] if ok else [f"COMMAND_EXITED_{proc.returncode}"],
            "exit_code": proc.returncode,
            "output_excerpt": clean_snip,
            "elapsed_seconds": round(time.monotonic() - t0, 2),
        }
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "kind": "command",
            "pass": False,
            "failures": [f"COMMAND_ERROR:{type(exc).__name__}"],
            "exit_code": None,
            "elapsed_seconds": round(time.monotonic() - t0, 2),
        }
