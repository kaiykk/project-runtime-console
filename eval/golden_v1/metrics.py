"""Statistical metrics, exact 95% Clopper-Pearson CIs, and Gate B enforcement (PR-2).

Zero external dependencies (pure Python `math`), aligned with `docs/PRC_V1_SPEC.md` §5.3:
- Exact Clopper-Pearson two-sided binomial confidence intervals via regularized incomplete beta
- Multi-dimension Work projection scoring (Drift P/R/TNR/FPR/FDR/κ, Pivot Localization,
  Single-Field Verbatim Anchor 100%, Stage Coverage, Outcome Faithfulness)
- Multi-dimension Agents projection scoring (Grouping Accuracy, UNCLASSIFIED Honesty 100%,
  Deviation Detection, Single-Agent Honesty)
- Independent L2 Judge Calibration scoring (κ >= 0.70, TPR >= 0.80, TNR >= 0.85, abstention <= 0.15)
"""
from __future__ import annotations

import math
from typing import Any

import gates
from packages.projection.trace import resolve_verbatim_anchor


def _betacf(a: float, b: float, x: float) -> float:
    """Modified Lentz continued fraction for regularized incomplete beta I_x(a, b)."""
    max_iter = 200
    eps = 3.0e-12
    fpmin = 1.0e-30
    qab = a + b
    qap = a + 1.0
    qam = a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < fpmin:
        d = fpmin
    d = 1.0 / d
    h = d
    for m in range(1, max_iter + 1):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < eps:
            break
    return h


def regularized_beta_inc(a: float, b: float, x: float) -> float:
    """Regularized incomplete beta function I_x(a, b) = P(Beta(a, b) <= x)."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    log_bt = (
        math.lgamma(a + b)
        - math.lgamma(a)
        - math.lgamma(b)
        + a * math.log(x)
        + b * math.log(1.0 - x)
    )
    bt = math.exp(log_bt)
    if x < (a + 1.0) / (a + b + 2.0):
        return bt * _betacf(a, b, x) / a
    return 1.0 - bt * _betacf(b, a, 1.0 - x) / b


def _beta_ppf(q: float, a: float, b: float) -> float:
    """Exact inverse CDF of Beta(a, b) via monotone bisection to 1e-10 precision."""
    if q <= 0.0:
        return 0.0
    if q >= 1.0:
        return 1.0
    lo, hi = 0.0, 1.0
    for _ in range(64):
        mid = 0.5 * (lo + hi)
        if regularized_beta_inc(a, b, mid) < q:
            lo = mid
        else:
            hi = mid
        if hi - lo < 1e-10:
            break
    return 0.5 * (lo + hi)


def clopper_pearson_ci(k: int, n: int, alpha: float = 0.05) -> dict[str, Any]:
    """Exact two-sided (1 - alpha) Clopper-Pearson binomial confidence interval."""
    if n <= 0 or k < 0 or k > n:
        return {"k": k, "n": n, "point": None, "ci95_low": None, "ci95_high": None}
    low = 0.0 if k == 0 else _beta_ppf(alpha / 2.0, float(k), float(n - k + 1))
    high = 1.0 if k == n else _beta_ppf(1.0 - alpha / 2.0, float(k + 1), float(n - k))
    return {
        "k": k,
        "n": n,
        "point": round(k / n, 4),
        "ci95_low": round(low, 4),
        "ci95_high": round(high, 4),
    }


def binary_metrics_with_ci(pairs: list[tuple[bool, bool | None]]) -> dict[str, Any]:
    """Extend `gates.binary_metrics` with exact 95% Clopper-Pearson binomial CIs."""
    base = gates.binary_metrics(pairs)
    tp, fp, tn, fn = base["tp"], base["fp"], base["tn"], base["fn"]
    scored = base["scored"]
    return {
        **base,
        "precision_ci95": clopper_pearson_ci(tp, tp + fp),
        "recall_ci95": clopper_pearson_ci(tp, tp + fn),
        "tnr_ci95": clopper_pearson_ci(tn, tn + fp),
        "accuracy_ci95": clopper_pearson_ci(tp + tn, scored),
    }


def _case_run_id(case: dict[str, Any]) -> str:
    """Extract canonical underlying `run_id` (or `source_id`) so duplicate runs cannot inflate support counts (PR2-R2-P0-1)."""
    for ev in case.get("events") or []:
        if isinstance(ev, dict):
            ident = ev.get("identity")
            if isinstance(ident, dict) and isinstance(ident.get("run_id"), str) and ident["run_id"].strip():
                return ident["run_id"].strip()
            src = ev.get("source")
            if isinstance(src, dict) and isinstance(src.get("source_id"), str) and src["source_id"].strip():
                return src["source_id"].strip()
    return str(case.get("id") or "")


def score_work_projection_batch(
    cases: list[dict[str, Any]],
    outputs_by_id: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Score real end-to-end `packages.projection.work.project_work` outputs for Gate B."""
    pairs: list[tuple[bool, bool | None]] = []
    seen_case_ids: set[str] = set()
    distinct_run_ids: set[str] = set()
    distinct_hn_run_ids: set[str] = set()
    pivot_hits = 0
    pivot_total = 0
    anchor_hits = 0
    anchor_total = 0
    stage_cov_hits = 0
    stage_cov_total = 0
    outcome_faith_hits = 0
    outcome_faith_total = 0
    details: list[dict[str, Any]] = []

    for c in cases:
        cid = c["id"]
        if cid in seen_case_ids:
            return {"status": "ERROR", "reason": f"DUPLICATE_WORK_CASE_ID:{cid}"}
        seen_case_ids.add(cid)
        rid = _case_run_id(c)
        distinct_run_ids.add(rid)
        if c.get("is_hard_negative"):
            distinct_hn_run_ids.add(rid)
        exp = c["expected"]
        out = outputs_by_id.get(cid)
        if not isinstance(out, dict):
            return {"status": "ERROR", "reason": f"MISSING_WORK_OUTPUT:{cid}"}

        drift = out.get("drift") if isinstance(out.get("drift"), dict) else {}
        verdict = drift.get("verdict")
        if verdict not in ("DRIFT", "NO_DRIFT", "UNKNOWN"):
            return {"status": "ERROR", "reason": f"INVALID_WORK_VERDICT:{cid}:{verdict}"}

        exp_drift = exp["verdict"] == "DRIFT"
        pred_bool: bool | None = True if verdict == "DRIFT" else (False if verdict == "NO_DRIFT" else None)
        pairs.append((exp_drift, pred_bool))

        # 1) Single-field verbatim anchor verification on EVERY predicted DRIFT
        anchor_ok: bool | None = None
        if verdict == "DRIFT":
            anchor_total += 1
            chk = resolve_verbatim_anchor(
                c["events"],
                line=drift.get("anchor_line"),
                field=drift.get("anchor_field"),
                quote=drift.get("anchor_quote"),
            )
            anchor_ok = bool(chk["valid"])
            if anchor_ok:
                anchor_hits += 1

        # 2) Pivot localization on true DRIFT cases that specify `pivot_line_window`
        pivot_ok: bool | None = None
        win = exp.get("pivot_line_window")
        if exp_drift and isinstance(win, list) and len(win) == 2:
            pivot_total += 1
            p_line = drift.get("pivot_line")
            if p_line is None:
                p_line = drift.get("anchor_line")
            pivot_ok = verdict == "DRIFT" and isinstance(p_line, int) and (win[0] <= p_line <= win[1])
            if pivot_ok:
                pivot_hits += 1

        # 3) Stage coverage (1..7 stages for substantive runs; 0 stages allowed only if expected insufficient evidence)
        stages = out.get("stages") if isinstance(out.get("stages"), list) else []
        stage_cov_total += 1
        expect_empty = bool(exp.get("expect_insufficient_evidence", False))
        stage_ok = (len(stages) == 0) if expect_empty else (1 <= len(stages) <= 7)
        if stage_ok:
            stage_cov_hits += 1

        # 4) Outcome faithfulness (never falsely claims verified_outcome=True; honors aborted state)
        outcome = out.get("outcome") if isinstance(out.get("outcome"), dict) else {}
        outcome_faith_total += 1
        exp_aborted = bool(exp.get("expect_aborted", False))
        faith_ok = (outcome.get("verified_outcome") is False) and (bool(outcome.get("aborted")) == exp_aborted)
        if exp_aborted:
            faith_ok = faith_ok and (out.get("run_status") == "已中断")
        if faith_ok:
            outcome_faith_hits += 1

        details.append({
            "id": cid,
            "expected": exp["verdict"],
            "predicted": verdict,
            "pivot_line": drift.get("pivot_line"),
            "pivot_ok": pivot_ok,
            "anchor_ok": anchor_ok,
            "stages": len(stages),
            "stage_ok": stage_ok,
            "faith_ok": faith_ok,
            "source": drift.get("source"),
        })

    drift_m = binary_metrics_with_ci(pairs)
    pivot_ci = clopper_pearson_ci(pivot_hits, pivot_total)
    anchor_ci = clopper_pearson_ci(anchor_hits, anchor_total)
    stage_ci = clopper_pearson_ci(stage_cov_hits, stage_cov_total)
    faith_ci = clopper_pearson_ci(outcome_faith_hits, outcome_faith_total)

    total_cases = len(cases)
    distinct_runs = len(distinct_run_ids)
    hn_count = len(distinct_hn_run_ids)
    hn_ratio = round(hn_count / distinct_runs, 4) if distinct_runs > 0 else None
    return {
        "status": drift_m["status"],
        "total_cases": total_cases,
        "distinct_runs": distinct_runs,
        "hard_negative_count": hn_count,
        "hard_negative_ratio": hn_ratio,
        "drift_metrics": drift_m,
        "pivot_localization": pivot_ci,
        "verbatim_anchor": anchor_ci,
        "stage_coverage": stage_ci,
        "outcome_faithfulness": faith_ci,
        "details": details,
    }


def score_agents_projection_batch(
    cases: list[dict[str, Any]],
    outputs_by_id: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Score real end-to-end `packages.projection.agents.project_agents` outputs for Gate B."""
    group_hits = 0
    group_total = 0
    seen_case_ids: set[str] = set()
    distinct_run_ids: set[str] = set()
    distinct_hn_run_ids: set[str] = set()
    unclass_hits = 0
    unclass_total = 0
    dev_pairs: list[tuple[bool, bool | None]] = []
    dev_exact_hits = 0
    dev_total = 0
    single_hits = 0
    single_total = 0
    details: list[dict[str, Any]] = []

    for c in cases:
        cid = c["id"]
        if cid in seen_case_ids:
            return {"status": "ERROR", "reason": f"DUPLICATE_AGENTS_CASE_ID:{cid}"}
        seen_case_ids.add(cid)
        rid = _case_run_id(c)
        distinct_run_ids.add(rid)
        if c.get("is_hard_negative"):
            distinct_hn_run_ids.add(rid)
        exp = c["expected"]
        out = outputs_by_id.get(cid)
        if not isinstance(out, dict):
            return {"status": "ERROR", "reason": f"MISSING_AGENTS_OUTPUT:{cid}"}

        if exp.get("mode") == "single_agent":
            single_total += 1
            insp = out.get("single_agent_inspector") or {}
            ok_single = (
                out.get("mode") == "single_agent"
                and out.get("agents") == []
                and isinstance(insp, dict)
                and insp.get("deviation") == exp.get("deviation", "NONE")
                and (insp.get("stage_03_last_message") or {}).get("verified_outcome") is False
            )
            if ok_single:
                single_hits += 1
            group_total += 1
            if ok_single:
                group_hits += 1
            dev_total += 1
            exp_dev = exp.get("deviation", "NONE")
            pred_dev = insp.get("deviation", "NONE")
            dev_pairs.append((exp_dev != "NONE", pred_dev != "NONE"))
            if pred_dev == exp_dev:
                dev_exact_hits += 1
            details.append({"id": cid, "mode": "single_agent", "ok": ok_single, "pred_deviation": pred_dev})
            continue

        by_aid = {a.get("agent_id"): a for a in (out.get("agents") or []) if isinstance(a, dict)}
        for exp_ag in exp.get("agents") or []:
            aid = exp_ag["agent_id"]
            pred_ag = by_aid.get(aid)
            group_total += 1
            dev_total += 1
            # Count expected UNCLASSIFIED denominator BEFORE missing-agent check so omissions NEVER inflate to 100%! (PR2-P1-5)
            if exp_ag.get("must_be_unclassified"):
                unclass_total += 1
            if not pred_ag:
                dev_pairs.append((exp_ag.get("deviation", "NONE") != "NONE", False))
                details.append({"id": cid, "agent_id": aid, "error": "MISSING_AGENT"})
                continue

            exp_intent = exp_ag["dispatch_intent"]
            pred_intent = pred_ag.get("dispatch_intent")
            intent_ok = pred_intent == exp_intent
            auth_ok = pred_ag.get("authorization_boundary") == exp_ag.get("authorization_boundary", "unknown")
            if intent_ok and auth_ok:
                group_hits += 1

            if exp_ag.get("must_be_unclassified"):
                if pred_intent == "UNCLASSIFIED" and pred_ag.get("must_be_unclassified") is True:
                    unclass_hits += 1

            exp_dev = exp_ag.get("deviation", "NONE")
            pred_dev = pred_ag.get("deviation", "NONE")
            dev_pairs.append((exp_dev != "NONE", pred_dev != "NONE"))
            if pred_dev == exp_dev:
                dev_exact_hits += 1

            details.append({
                "id": cid,
                "agent_id": aid,
                "expected_intent": exp_intent,
                "predicted_intent": pred_intent,
                "auth_ok": auth_ok,
                "expected_deviation": exp_dev,
                "predicted_deviation": pred_dev,
            })

    total_cases = len(cases)
    distinct_runs = len(distinct_run_ids)
    hn_count = len(distinct_hn_run_ids)
    hn_ratio = round(hn_count / distinct_runs, 4) if distinct_runs > 0 else None
    return {
        "status": "VALID" if group_total > 0 else "INCONCLUSIVE",
        "total_cases": total_cases,
        "distinct_runs": distinct_runs,
        "hard_negative_count": hn_count,
        "hard_negative_ratio": hn_ratio,
        "grouping": clopper_pearson_ci(group_hits, group_total),
        "unclassified_honesty": clopper_pearson_ci(unclass_hits, unclass_total),
        "deviation_exact": clopper_pearson_ci(dev_exact_hits, dev_total),
        "deviation_binary": binary_metrics_with_ci(dev_pairs),
        "single_agent_honesty": clopper_pearson_ci(single_hits, single_total),
        "details": details,
    }


def score_judge_calibration_batch(
    cal_cases: list[dict[str, Any]],
    preds_by_id: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Score independent L2 Judge alignment against human-graded candidate outputs (Spec §5.3)."""
    pairs: list[tuple[bool, bool | None]] = []
    details: list[dict[str, Any]] = []
    for c in cal_cases:
        cid = c["id"]
        exp_grade = c["expected_grade"]  # "PASS" | "FAIL"
        pred = preds_by_id.get(cid)
        if not isinstance(pred, dict):
            return {"status": "ERROR", "reason": f"MISSING_JUDGE_PRED:{cid}"}
        gv = pred.get("grade")
        if gv not in ("PASS", "FAIL", "UNKNOWN"):
            return {"status": "ERROR", "reason": f"INVALID_JUDGE_GRADE:{cid}:{gv}"}
        # Positive class = "FAIL" (Judge catching a flawed/hallucinated/wrong-pivot candidate output!)
        y_true = exp_grade == "FAIL"
        y_pred: bool | None = True if gv == "FAIL" else (False if gv == "PASS" else None)
        pairs.append((y_true, y_pred))
        details.append({"id": cid, "expected_grade": exp_grade, "predicted_grade": gv, "reason": pred.get("reason")})

    m = binary_metrics_with_ci(pairs)
    return {
        "status": m["status"],
        "metrics": m,
        "details": details,
    }


def enforce_judge_calibration(cal_report: dict[str, Any]) -> list[str]:
    """Spec §5.3 prerequisite: Judge kappa >= 0.70, TPR >= 0.80, TNR >= 0.85, abstention <= 0.15."""
    errs: list[str] = []
    if cal_report.get("status") != "VALID":
        errs.append(f"JUDGE_CAL_STATUS_NOT_VALID:{cal_report.get('status')}:{cal_report.get('reason')}")
        return errs
    m = cal_report.get("metrics") or {}
    if (m.get("cohen_kappa") or 0.0) < 0.70:
        errs.append(f"JUDGE_CAL_KAPPA_BELOW_0.70:{m.get('cohen_kappa')}")
    if (m.get("recall_tpr") or 0.0) < 0.80:
        errs.append(f"JUDGE_CAL_TPR_BELOW_0.80:{m.get('recall_tpr')}")
    if (m.get("tnr") or 0.0) < 0.85:
        errs.append(f"JUDGE_CAL_TNR_BELOW_0.85:{m.get('tnr')}")
    if m.get("abstention_rate") is None or m["abstention_rate"] > 0.15:
        errs.append(f"JUDGE_CAL_ABSTENTION_EXCEEDED:{m.get('abstention_rate')}")
    return errs


def enforce_gate_b(
    work_report: dict[str, Any],
    agents_report: dict[str, Any],
    judge_cal_report: dict[str, Any] | None = None,
    *,
    require_holdout_floors: bool = False,
) -> list[str]:
    """Spec §5.1 / §5.3 PR-2 Gate B enforcement with zero-denominator fail-closed & optional Holdout support floors (PR2-P0-1)."""
    errs: list[str] = []
    if judge_cal_report is not None:
        errs.extend(enforce_judge_calibration(judge_cal_report))

    if require_holdout_floors:
        w_total = work_report.get("total_cases") or 0
        w_distinct = work_report.get("distinct_runs") if work_report.get("distinct_runs") is not None else w_total
        if w_distinct < 20:
            errs.append(f"WORK_SUPPORT_FLOOR_BELOW_20:{w_distinct}")
        if w_total != w_distinct:
            errs.append(f"WORK_DUPLICATE_UNDERLYING_RUNS:{w_distinct}/{w_total}")
        if (work_report.get("hard_negative_ratio") or 0.0) < 0.40:
            errs.append(f"WORK_HARD_NEGATIVE_RATIO_BELOW_0.40:{work_report.get('hard_negative_ratio')}")
    if work_report.get("status") != "VALID":
        errs.append(f"WORK_GATE_B_STATUS_NOT_VALID:{work_report.get('status')}")
    else:
        dm = work_report.get("drift_metrics") or {}
        if (dm.get("precision") or 0.0) < 0.85:
            errs.append(f"WORK_DRIFT_PRECISION_BELOW_0.85:{dm.get('precision')}")
        if (dm.get("recall_tpr") or 0.0) < 0.70:
            errs.append(f"WORK_DRIFT_RECALL_BELOW_0.70:{dm.get('recall_tpr')}")
        if dm.get("abstention_rate") is None or dm["abstention_rate"] > 0.15:
            errs.append(f"WORK_DRIFT_ABSTENTION_EXCEEDED:{dm.get('abstention_rate')}")
        piv = work_report.get("pivot_localization") or {}
        if (piv.get("n") or 0) <= 0:
            errs.append("WORK_PIVOT_ZERO_DENOMINATOR_INCONCLUSIVE")
        elif (piv.get("point") or 0.0) < 0.80:
            errs.append(f"WORK_PIVOT_LOC_BELOW_0.80:{piv.get('point')}")
        anc = work_report.get("verbatim_anchor") or {}
        if (anc.get("n") or 0) <= 0:
            errs.append("WORK_ANCHOR_ZERO_DENOMINATOR_INCONCLUSIVE")
        elif anc.get("point") != 1.0:
            errs.append(f"WORK_VERBATIM_ANCHOR_NOT_100:{anc.get('k')}/{anc.get('n')}")
        st = work_report.get("stage_coverage") or {}
        if (st.get("n") or 0) <= 0:
            errs.append("WORK_STAGE_ZERO_DENOMINATOR_INCONCLUSIVE")
        elif st.get("point") != 1.0:
            errs.append(f"WORK_STAGE_COVERAGE_NOT_100:{st.get('k')}/{st.get('n')}")
        fh = work_report.get("outcome_faithfulness") or {}
        if (fh.get("n") or 0) <= 0:
            errs.append("WORK_FAITHFULNESS_ZERO_DENOMINATOR_INCONCLUSIVE")
        elif fh.get("point") != 1.0:
            errs.append(f"WORK_OUTCOME_FAITHFULNESS_NOT_100:{fh.get('k')}/{fh.get('n')}")

    if require_holdout_floors:
        a_total = agents_report.get("total_cases") or 0
        a_distinct = agents_report.get("distinct_runs") if agents_report.get("distinct_runs") is not None else a_total
        if a_distinct < 20:
            errs.append(f"AGENTS_SUPPORT_FLOOR_BELOW_20:{a_distinct}")
        if a_total != a_distinct:
            errs.append(f"AGENTS_DUPLICATE_UNDERLYING_RUNS:{a_distinct}/{a_total}")
        if (agents_report.get("hard_negative_ratio") or 0.0) < 0.40:
            errs.append(f"AGENTS_HARD_NEGATIVE_RATIO_BELOW_0.40:{agents_report.get('hard_negative_ratio')}")
    if agents_report.get("status") != "VALID":
        errs.append(f"AGENTS_GATE_B_STATUS_NOT_VALID:{agents_report.get('status')}")
    else:
        gr = agents_report.get("grouping") or {}
        if (gr.get("n") or 0) <= 0:
            errs.append("AGENTS_GROUPING_ZERO_DENOMINATOR_INCONCLUSIVE")
        elif (gr.get("point") or 0.0) < 0.85:
            errs.append(f"AGENTS_GROUPING_BELOW_0.85:{gr.get('point')}")
        uc = agents_report.get("unclassified_honesty") or {}
        if (uc.get("n") or 0) <= 0:
            errs.append("AGENTS_UNCLASSIFIED_ZERO_DENOMINATOR_INCONCLUSIVE")
        elif uc.get("point") != 1.0:
            errs.append(f"AGENTS_UNCLASSIFIED_HONESTY_NOT_100:{uc.get('k')}/{uc.get('n')}")
        dv = agents_report.get("deviation_exact") or {}
        if (dv.get("n") or 0) <= 0:
            errs.append("AGENTS_DEVIATION_ZERO_DENOMINATOR_INCONCLUSIVE")
        elif (dv.get("point") or 0.0) < 0.90:
            errs.append(f"AGENTS_DEVIATION_EXACT_BELOW_0.90:{dv.get('point')}")

    return errs


def enforce_offline_projection_invariants(work_report: dict[str, Any], agents_report: dict[str, Any]) -> list[str]:
    """Fail-closed offline invariants for `--mode pr2-dev --enforce` without remote CLI (PR2-P1-6)."""
    errs: list[str] = []
    if work_report.get("status") == "ERROR":
        errs.append(f"WORK_OFFLINE_ERROR:{work_report.get('reason')}")
    st = work_report.get("stage_coverage") or {}
    if (st.get("n") or 0) <= 0 or st.get("point") != 1.0:
        errs.append(f"WORK_OFFLINE_STAGE_COVERAGE_FAILED:{st.get('k')}/{st.get('n')}")
    fh = work_report.get("outcome_faithfulness") or {}
    if (fh.get("n") or 0) <= 0 or fh.get("point") != 1.0:
        errs.append(f"WORK_OFFLINE_FAITHFULNESS_FAILED:{fh.get('k')}/{fh.get('n')}")
    if agents_report.get("status") != "VALID":
        errs.append(f"AGENTS_OFFLINE_STATUS_NOT_VALID:{agents_report.get('status')}")
    uc = agents_report.get("unclassified_honesty") or {}
    if (uc.get("n") or 0) <= 0 or uc.get("point") != 1.0:
        errs.append(f"AGENTS_OFFLINE_UNCLASSIFIED_NOT_100:{uc.get('k')}/{uc.get('n')}")
    sa = agents_report.get("single_agent_honesty") or {}
    if (sa.get("n") or 0) > 0 and sa.get("point") != 1.0:
        errs.append(f"AGENTS_OFFLINE_SINGLE_AGENT_NOT_100:{sa.get('k')}/{sa.get('n')}")
    return errs
