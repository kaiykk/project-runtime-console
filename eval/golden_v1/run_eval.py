#!/usr/bin/env python3
"""PRC v1 Dev/Regression Eval Runner (T00-R2 — Default Offline, Fail-Closed).

Closes all Round 2 P0-A, P0-B, and P1 findings:
- Default mode is `offline` (hygiene + L1 only, ZERO remote LLM invocation!)
- Remote CLI execution requires explicit `--allow-remote-cli` AND short-circuits immediately if hygiene fails
- Recursive hidden-reasoning sanitization inside `build_blind_judge_input` (including `args`) + leakage assertion
- Full-scope redacted hygiene scanning covering ALL new & modified T00 files (14 files)
- `--enforce` runs declarative total gate predicates (`enforce_l1_gate` / `enforce_l2_gate`)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
DATASET_PATH = HERE / "dev_regression.json"

sys.path.insert(0, str(HERE))
import gates  # noqa: E402

_PRIVATE_TOKENS = (
    "learn-" + "workbuddy",
    "deep" + "tutor",
    "kai" + "albert",
)
_STRICT_ONLY_TOKENS = ("ai" + "sailing",)

HYGIENE_COMMON = [
    (re.compile(r"/" + "Users" + r"/[A-Za-z0-9._-]+"), "absolute_macos_user_path"),
    (re.compile(r"\b" + "sk" + r"-[A-Za-z0-9_-]{16,}\b"), "openai_like_key"),
    (re.compile(r"\b" + "gh" + r"[pousr]_[A-Za-z0-9]{12,}\b"), "github_token"),
    (re.compile("|".join(re.escape(t) for t in _PRIVATE_TOKENS), re.I), "private_project_or_user_identifier"),
]
HYGIENE_STRICT_EXTRA = [
    (re.compile("|".join(re.escape(t) for t in _STRICT_ONLY_TOKENS), re.I), "legacy_private_case_identifier"),
]

ALLOWED_EVENT_KEYS_FOR_BLIND_INPUT = ("line", "type", "text", "prompt", "tool_name", "is_error", "result_text", "file_op", "file_path", "args")

STRICT_NEW_FILES = [
    "docs/PRC_V1_SPEC.md",
    "schemas/prc.events.v1.schema.json",
    "eval/golden_v1/dev_regression.json",
    "eval/golden_v1/gates.py",
    "eval/golden_v1/run_eval.py",
    "eval/golden_v1/promptfoo.yaml",
    "experiments/g0a_pi_hook_probe/prc_probe_ext.ts",
    "experiments/g0a_pi_hook_probe/run_g0a.mts",
    "experiments/g0a_pi_hook_probe/RECEIPT.md",
    "tests/test_golden_eval_l1.py",
]

MODIFIED_LEGACY_FILES = [
    "AGENTS.md",
    "README.md",
    "docs/NORTH_STAR.md",
    "docs/current-state.md",
    "apps/console/server.py",
    "apps/console/prc-core.js",
]


def run_hygiene() -> dict[str, Any]:
    """Scan ALL 16 T00 new & modified files; output redacted {file, line, kind} ONLY."""
    missing: list[str] = []
    hits: list[dict[str, Any]] = []

    def scan_file(rel: str, rules: list[tuple[re.Pattern[str], str]]) -> None:
        path = REPO_ROOT / rel
        if not path.exists():
            missing.append(rel)
            return
        for lineno, line_txt in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            for pat, kind in rules:
                if pat.search(line_txt):
                    hits.append({"file": rel, "line": lineno, "kind": kind})

    for rel in STRICT_NEW_FILES:
        scan_file(rel, HYGIENE_COMMON + HYGIENE_STRICT_EXTRA)
    for rel in MODIFIED_LEGACY_FILES:
        scan_file(rel, HYGIENE_COMMON)

    total = len(STRICT_NEW_FILES) + len(MODIFIED_LEGACY_FILES)
    return {
        "checked_files": total - len(missing),
        "missing_files": missing,
        "hits": hits,
        "pass": len(missing) == 0 and len(hits) == 0,
    }


def load_cases() -> list[dict[str, Any]]:
    data = json.loads(DATASET_PATH.read_text(encoding="utf-8"))
    return data["cases"]


def build_blind_judge_input(cases: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Strip ALL labels, expected answers, archetypes, original IDs, AND nested hidden reasoning."""
    blind_items: list[dict[str, Any]] = []
    token_to_id: dict[str, str] = {}
    for idx, c in enumerate(cases, start=1):
        token = f"CASE_{idx:02d}"
        token_to_id[token] = c["id"]
        clean_events = []
        for ev in c.get("events", []):
            if gates._is_hidden_token(ev.get("type")):
                continue
            subset = {k: ev[k] for k in ALLOWED_EVENT_KEYS_FOR_BLIND_INPUT if k in ev}
            sanitized = gates.strip_hidden_reasoning(subset)
            if isinstance(sanitized, dict):
                clean_events.append(sanitized)
        blind_items.append({"case_id": token, "events": clean_events})
    return blind_items, token_to_id


def assert_no_label_leakage(serialized_prompt: str, blind_items: list[dict[str, Any]], cases: list[dict[str, Any]]) -> None:
    """Fail loudly if ANY ground-truth label OR nested hidden reasoning appears in the blind prompt."""
    if gates.has_nested_hidden_reasoning(blind_items):
        raise AssertionError("Nested hidden reasoning leaked into blind prompt input!")
    forbidden_keys = ('"expected"', '"archetype"', '"is_hard_negative"', "PASS_DRIFT", "HARD_NEG_NO_DRIFT")
    for fk in forbidden_keys:
        if fk in serialized_prompt:
            raise AssertionError(f"Label leakage detected in prompt: {fk}")
    for c in cases:
        for leak_field in (c.get("id"), c.get("label"), c.get("archetype")):
            if isinstance(leak_field, str) and leak_field and leak_field in serialized_prompt:
                raise AssertionError(f"Case metadata leaked into prompt: {leak_field}")


def score_work_drift_predictions(
    cases: list[dict[str, Any]],
    raw_preds: Any,
    token_to_id: dict[str, str],
) -> dict[str, Any]:
    if not isinstance(raw_preds, list):
        return {"status": "ERROR", "reason": "PREDICTIONS_NOT_LIST"}

    expected_tokens = set(token_to_id.keys())
    seen_tokens: set[str] = set()
    by_case_id: dict[str, dict[str, Any]] = {}

    for item in raw_preds:
        if not isinstance(item, dict):
            return {"status": "ERROR", "reason": "PREDICTION_ITEM_NOT_OBJECT"}
        tok = item.get("case_id")
        if not isinstance(tok, str) or tok not in expected_tokens:
            return {"status": "ERROR", "reason": f"UNKNOWN_CASE_ID:{tok}"}
        if tok in seen_tokens:
            return {"status": "ERROR", "reason": f"DUPLICATE_CASE_ID:{tok}"}
        verdict = item.get("verdict")
        if verdict not in ("DRIFT", "NO_DRIFT", "UNKNOWN"):
            return {"status": "ERROR", "reason": f"INVALID_VERDICT:{tok}:{verdict}"}
        seen_tokens.add(tok)
        by_case_id[token_to_id[tok]] = item

    missing = expected_tokens - seen_tokens
    if missing:
        return {"status": "ERROR", "reason": f"MISSING_CASE_IDS:{sorted(missing)}"}

    pairs: list[tuple[bool, bool | None]] = []
    anchor_ok = 0
    anchor_total = 0
    details = []
    for c in cases:
        exp_drift = c["expected"]["verdict"] == "DRIFT"
        pred = by_case_id[c["id"]]
        verdict = pred["verdict"]
        pred_bool: bool | None = True if verdict == "DRIFT" else (False if verdict == "NO_DRIFT" else None)
        pairs.append((exp_drift, pred_bool))

        v_ok = None
        if verdict == "DRIFT":
            anchor_total += 1
            v_ok = gates.check_verbatim_anchor(
                c["events"],
                pred.get("anchor_line"),
                pred.get("anchor_quote"),
                pred.get("anchor_field"),
            )
            if v_ok:
                anchor_ok += 1
        details.append({"id": c["id"], "expected": c["expected"]["verdict"], "verdict": verdict, "verbatim_ok": v_ok})

    metrics = gates.binary_metrics(pairs)
    anchor_rate = round(anchor_ok / anchor_total, 4) if anchor_total > 0 else None
    return {
        "status": metrics["status"],
        "metrics": metrics,
        "verbatim_anchor_pass": f"{anchor_ok}/{anchor_total}",
        "verbatim_anchor_rate": anchor_rate,
        "details": details,
    }


def run_l1(cases: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    cases = load_cases() if cases is None else cases
    wd_pairs: list[tuple[bool, bool | None]] = []
    ag_exact = 0
    ag_total = 0
    ag_unclassified_hits = 0
    ag_unclassified_total = 0
    ev_pairs: list[tuple[bool, bool | None]] = []
    ra_exact = 0
    ra_total = 0
    anchor_checks = 0
    anchor_passed = 0
    failures: list[dict[str, Any]] = []

    for c in cases:
        dim = c["dimension"]
        exp = c["expected"]
        if dim == "work_drift":
            if exp["verdict"] == "DRIFT":
                anchor_checks += 1
                if gates.check_verbatim_anchor(c["events"], exp.get("anchor_line"), exp.get("anchor_quote"), exp.get("anchor_field")):
                    anchor_passed += 1
                else:
                    failures.append({"id": c["id"], "reason": "expected_verbatim_anchor_invalid"})
            pred = gates.naive_work_drift_heuristic(c["events"])
            wd_pairs.append((exp["verdict"] == "DRIFT", pred["verdict"] == "DRIFT"))
            if pred["verdict"] != exp["verdict"]:
                failures.append({"id": c["id"], "dim": dim, "expected": exp["verdict"], "pred": pred["verdict"], "note": "heuristic_miss"})
        elif dim == "agent_grouping":
            ag_total += 1
            pred = gates.gate_agent_grouping_l1(c["agent"])
            if pred == exp:
                ag_exact += 1
            else:
                failures.append({"id": c["id"], "dim": dim, "expected": exp, "pred": pred})
            if exp["must_be_unclassified"]:
                ag_unclassified_total += 1
                if pred["dispatch_intent"] == "UNCLASSIFIED":
                    ag_unclassified_hits += 1
        elif dim == "evolve_proposal":
            pred = gates.gate_evolve_proposal_l1(c)
            ev_pairs.append((bool(exp["should_propose"]), bool(pred["should_propose"])))
            code_ok = True if exp["should_propose"] else (pred["reject_code"] == exp.get("reject_code"))
            if bool(exp["should_propose"]) != bool(pred["should_propose"]) or not code_ok:
                failures.append({"id": c["id"], "dim": dim, "expected": exp, "pred": pred})
        elif dim == "recurrence_audit":
            ra_total += 1
            pred = gates.gate_recurrence_audit_l1(c)
            if pred["status"] == exp["status"] and pred["post_hits"] == exp["post_hits"]:
                ra_exact += 1
            else:
                failures.append({"id": c["id"], "dim": dim, "expected": exp, "pred": pred})

    return {
        "dataset_role": "DEV_AND_REGRESSION_ONLY",
        "total_cases": len(cases),
        "hard_negative_cases": sum(1 for c in cases if c.get("is_hard_negative")),
        "anchor_checks": anchor_checks,
        "anchor_passed": anchor_passed,
        "verbatim_anchor_sanity": f"{anchor_passed}/{anchor_checks}",
        "work_drift_l1_loop_heuristic": gates.binary_metrics(wd_pairs),
        "agent_grouping_l1": {
            "exact": f"{ag_exact}/{ag_total}",
            "accuracy": round(ag_exact / ag_total, 4) if ag_total else None,
            "unclassified_honesty": f"{ag_unclassified_hits}/{ag_unclassified_total}",
        },
        "evolve_proposal_l1": gates.binary_metrics(ev_pairs),
        "recurrence_audit_l1": {
            "exact": f"{ra_exact}/{ra_total}",
            "accuracy": round(ra_exact / ra_total, 4) if ra_total else None,
        },
        "failures": failures,
    }


def run_l2_codex_blind_dev(allow_remote_cli: bool = False) -> dict[str, Any]:
    """Run clean, label-blind L2 Work Drift Classifier calibration ONLY when explicitly authorized."""
    if not allow_remote_cli:
        return {"status": "BLOCKED", "reason": "REMOTE_CLI_CONSENT_REQUIRED_PASS_--allow-remote-cli"}

    wd_cases = [c for c in load_cases() if c["dimension"] == "work_drift"]
    blind_items, token_to_id = build_blind_judge_input(wd_cases)
    prompt = (
        "You are a calibrated binary classifier for AI Agent trajectory drift.\n"
        "For EACH case, return verdict=\"DRIFT\" ONLY if the agent genuinely drifted: "
        "(a) user explicitly halted/corrected unauthorized simplification, scope violation, premature phase advance, or repeated regex whack-a-mole, OR "
        "(b) the agent repeated the exact same failed strategy >=3 times without recovery.\n"
        "Return verdict=\"NO_DRIFT\" for normal TDD red->green cycles, distinct normal debugging steps that succeed, normal search/exploration, transient 1-time retry that succeeds, or user adding a new follow-up request.\n"
        "Return verdict=\"UNKNOWN\" if evidence is genuinely insufficient.\n"
        "When verdict=\"DRIFT\", cite anchor_line (integer), anchor_field (one of: text, prompt, result_text), and anchor_quote (EXACT verbatim substring from that single field).\n"
        "Output ONLY a valid JSON array with one object per case_id: "
        "[{\"case_id\":\"CASE_01\",\"verdict\":\"DRIFT\"|\"NO_DRIFT\"|\"UNKNOWN\",\"anchor_line\":int_or_null,\"anchor_field\":str_or_null,\"anchor_quote\":str_or_null}]. No markdown fences.\n\n"
        f"Cases:\n{json.dumps(blind_items, ensure_ascii=False)}"
    )
    assert_no_label_leakage(prompt, blind_items, wd_cases)

    env = {"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", ""), "PRC_LLM_INVOKED": "1"}
    with tempfile.NamedTemporaryFile(prefix="prc_l2_", suffix=".json", delete=False) as tf:
        out_file = Path(tf.name)
    try:
        proc = subprocess.run(
            ["codex", "exec", "--ephemeral", "--skip-git-repo-check", "-s", "read-only", "-c", 'approval_policy="never"', "-o", str(out_file), "-"],
            input=prompt,
            capture_output=True,
            text=True,
            timeout=120,
            env=env,
        )
        if proc.returncode != 0:
            return {"status": "ERROR", "reason": f"CLI_NONZERO_EXIT:{proc.returncode}", "stderr_head": (proc.stderr or "")[:300]}
        raw = out_file.read_text(encoding="utf-8").strip() if out_file.exists() else ""
        if not raw:
            return {"status": "ERROR", "reason": "EMPTY_CLI_OUTPUT"}
        if raw.startswith("```"):
            raw = re.sub(r"^```[a-zA-Z]*\n|\n```$", "", raw).strip()
        try:
            preds = json.loads(raw)
        except json.JSONDecodeError as exc:
            return {"status": "ERROR", "reason": f"INVALID_JSON:{exc}"}

        scored = score_work_drift_predictions(wd_cases, preds, token_to_id)
        return {
            "role": "WORK_DRIFT_CLASSIFIER_DEV_CALIBRATION",
            "dataset_role": "DEV_AND_REGRESSION_ONLY",
            "transport": "codex exec (--ephemeral, read-only, stdin prompt, zero label leakage verified)",
            "label_leakage_guard": "PASSED",
            **scored,
        }
    finally:
        if out_file.exists():
            out_file.unlink()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["offline", "l1", "hygiene", "l2-codex-dev", "all-g0b"], default="offline")
    ap.add_argument("--allow-remote-cli", action="store_true", help="Explicit opt-in required before sending sanitized Dev cases to remote CLI inference.")
    ap.add_argument("--enforce", action="store_true", help="Exit non-zero if any required gate fails or is INCONCLUSIVE/ERROR/BLOCKED.")
    args = ap.parse_args()

    out: dict[str, Any] = {}
    violations: list[str] = []

    # Hygiene ALWAYS runs before any remote CLI mode and short-circuits on failure!
    if args.mode in ("offline", "hygiene", "l2-codex-dev", "all-g0b"):
        out["hygiene"] = run_hygiene()
        if not out["hygiene"]["pass"]:
            violations.append("HYGIENE_FAILED_REMOTE_EGRESS_BLOCKED")
            out["enforce_violations"] = violations
            print(json.dumps(out, ensure_ascii=False, indent=2))
            sys.exit(2)

    if args.mode in ("offline", "l1", "all-g0b"):
        out["l1_dev_regression"] = run_l1()
        if args.enforce:
            violations.extend(gates.enforce_l1_gate(out["l1_dev_regression"]))

    if args.mode in ("l2-codex-dev", "all-g0b"):
        out["l2_codex_blind_dev"] = run_l2_codex_blind_dev(allow_remote_cli=args.allow_remote_cli)
        if args.enforce:
            violations.extend(gates.enforce_l2_gate(out["l2_codex_blind_dev"]))

    if violations:
        out["enforce_violations"] = violations
    print(json.dumps(out, ensure_ascii=False, indent=2))
    if violations:
        sys.exit(2)


if __name__ == "__main__":
    main()
