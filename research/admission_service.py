from __future__ import annotations

from typing import Mapping

import numpy as np
import pandas as pd
from research.protocol import ResearchProtocol
from research.nested_walk_forward import historical_admission_gates, fixed_current_baseline_candidate

from storage.repositories.governance import GovernanceRepository


def build_nested_admission_payload(
    *,
    result: Mapping[str, object],
    protocol: ResearchProtocol,
    gates: Mapping[str, bool] | None = None,
) -> tuple[dict[str, object], list[Mapping[str, object]], bool]:
    if bool(result.get("selection_uses_future_holdout", True)):
        raise ValueError("Future holdout use forbids admission persistence.")
    final_trials = list(result.get("final_selection_trials", []))
    if len(final_trials) != 135 or len(
        {str(item.get("label")) for item in final_trials}
    ) != 135:
        raise ValueError("All 135 unique final candidate results must be persisted.")
    terminal = {"evaluated", "DEGENERATE_ALL_CASH", "DEGENERATE_RETURN"}
    trials_valid = all(item.get("status") in terminal for item in final_trials)
    selected = next((item for item in final_trials if item.get("label") == result.get("final_selected_label")), None)
    selected_valid = selected is not None and selected.get("status") == "evaluated" and np.isfinite(float(selected.get("score", float("nan"))))
    replacement = _replacement_hurdle_metrics(result, protocol)
    outer = list(result["outer_folds"])
    robustness = result["robustness"]
    computed = historical_admission_gates(outer, protocol,
        aggregate_net_return=_compound_outer(outer, 7.0, "net_return"),
        aggregate_bil_return=_compound_outer(outer, 7.0, "benchmark_return"),
        neighbor_pass_rate=float(robustness["neighbor_pass_rate"]),
        start_date_pass_rate=float(robustness["start_date_pass_rate"]),
        elapsed_years=_elapsed_outer_years(outer),
        replacement_excess_sharpe_improvement=float(replacement["excess_sharpe_improvement"]),
        replacement_drawdown_improvement=float(replacement["drawdown_improvement"]))
    computed["continuous_outer_account"] = result.get("continuous_outer_account") is True
    metrics = result.get("continuous_outer_metrics", {})
    computed["confirmed_cash_flows"] = bool(metrics) and all(item.get("confirmed_cash_flows") is True for item in metrics.values())
    computed["complete_terminal_trials"] = trials_valid
    computed["selected_candidate_valid"] = bool(selected_valid)
    computed["historical_data_evidence"] = result.get("data_evidence_role") in {
        "IMMUTABLE_PROVIDER_HISTORY", "RESTATED_RESEARCH"}
    if gates is not None and dict(gates) != computed:
        raise ValueError("Caller admission gates differ from the shared complete gate set.")
    admitted = all(computed.values())
    payload = {**dict(result), "gates": computed, "admitted": admitted,
               "evidence_role": "research_selector", "final_candidate_independent_oos": False,
               "replacement_comparison": replacement, "admission_schema_version": 2}
    return payload, final_trials, admitted


def persist_nested_admission(
    repository: GovernanceRepository,
    *,
    strategy_version: str,
    result: Mapping[str, object],
    protocol: ResearchProtocol,
    gates: Mapping[str, bool] | None = None,
) -> int:
    payload, final_trials, admitted = build_nested_admission_payload(
        result=result,
        protocol=protocol,
        gates=gates,
    )
    admission_id = repository.start_admission(
        strategy_version=strategy_version,
        methodology="nested_expanding_v3",
        results={
            "protocol_hash": result.get("protocol_hash"),
            "selection_uses_future_holdout": False,
        },
    )
    for trial in final_trials:
        repository.save_admission_trial(
            admission_id,
            stage="final_selection_summary",
            fold_key="aggregate",
            label=str(trial["label"]),
            parameters=trial.get("parameters", {}),
            folds=trial.get("folds", []),
            status=str(trial.get("status", "evaluated")),
            score=trial.get("score"),
        )
    repository.finish_admission(
        admission_id,
        status="admitted" if admitted else "rejected",
        results=payload,
    )
    return admission_id


def _compound_outer(
    outer_results: list[dict[str, object]],
    cost_bps: float,
    metric: str,
) -> float:
    values = [
        float(item["cost_scenarios"][str(cost_bps)][metric])
        for item in outer_results
    ]
    if not values or any(not np.isfinite(value) or value <= -1.0 for value in values):
        return float("-inf")
    return float(np.prod(np.asarray(values) + 1.0) - 1.0)


def _elapsed_outer_years(outer_results: list[dict[str, object]]) -> float:
    days = sum(
        (
            pd.Timestamp(item["fold"]["validation_end"])
            - pd.Timestamp(item["fold"]["validation_start"])
        ).days
        + 1
        for item in outer_results
    )
    return days / 365.2425


def _replacement_hurdle_metrics(
    result: Mapping[str, object],
    protocol: ResearchProtocol,
) -> dict[str, object]:
    expected = fixed_current_baseline_candidate(protocol)
    if result.get("replacement_baseline_label") != expected.label:
        raise ValueError("Replacement baseline does not match the fixed protocol candidate.")

    outer_results = list(result.get("outer_folds", []))
    baseline_results = list(result.get("replacement_baseline_folds", []))
    if not outer_results or len(outer_results) != len(baseline_results):
        raise ValueError("Every outer fold requires a paired replacement baseline fold.")

    candidate_sharpes: list[float] = []
    baseline_sharpes: list[float] = []
    candidate_drawdowns: list[float] = []
    baseline_drawdowns: list[float] = []
    candidate_valid = True
    for candidate_fold, baseline_fold in zip(outer_results, baseline_results):
        if (
            candidate_fold.get("outer_fold") != baseline_fold.get("outer_fold")
            or candidate_fold.get("fold") != baseline_fold.get("fold")
            or baseline_fold.get("baseline_label") != expected.label
        ):
            raise ValueError("Replacement baseline folds are not aligned to outer folds.")
        candidate = candidate_fold["cost_scenarios"]["7.0"]
        baseline = baseline_fold["cost_scenarios"]["7.0"]
        if baseline.get("evaluation_status") != "evaluated" or bool(
            baseline.get("degenerate_all_cash", False)
        ):
            raise ValueError("Fixed replacement baseline evaluation is not usable.")
        baseline_values = (
            float(baseline["excess_sharpe"]),
            float(baseline["max_drawdown"]),
        )
        if not all(np.isfinite(value) for value in baseline_values):
            raise ValueError("Fixed replacement baseline metrics must be finite.")
        baseline_sharpes.append(baseline_values[0])
        baseline_drawdowns.append(baseline_values[1])

        if candidate.get("evaluation_status") != "evaluated" or bool(
            candidate.get("degenerate_all_cash", False)
        ):
            candidate_valid = False
            continue
        candidate_values = (
            float(candidate["excess_sharpe"]),
            float(candidate["max_drawdown"]),
        )
        if not all(np.isfinite(value) for value in candidate_values):
            candidate_valid = False
            continue
        candidate_sharpes.append(candidate_values[0])
        candidate_drawdowns.append(candidate_values[1])

    candidate_median_sharpe = (
        float(np.median(candidate_sharpes))
        if candidate_valid and len(candidate_sharpes) == len(outer_results)
        else float("-inf")
    )
    baseline_median_sharpe = float(np.median(baseline_sharpes))
    candidate_worst_drawdown = (
        float(min(candidate_drawdowns))
        if candidate_valid and len(candidate_drawdowns) == len(outer_results)
        else float("nan")
    )
    baseline_worst_drawdown = float(min(baseline_drawdowns))
    continuous = result.get("continuous_outer_metrics", {})
    if continuous:
        candidate_worst_drawdown = float(continuous["outer_evaluation/7.0"]["max_drawdown"])
        baseline_worst_drawdown = float(continuous["replacement_baseline/7.0"]["max_drawdown"])
    baseline_drawdown_depth = abs(baseline_worst_drawdown)
    drawdown_improvement = (
        (baseline_drawdown_depth - abs(candidate_worst_drawdown))
        / baseline_drawdown_depth
        if candidate_valid and baseline_drawdown_depth > 0.0
        else float("-inf")
    )
    return {
        "baseline_label": expected.label,
        "cost_bps": 7.0,
        "paired_outer_windows": len(outer_results),
        "candidate_evaluations_valid": candidate_valid,
        "candidate_median_excess_sharpe": candidate_median_sharpe,
        "baseline_median_excess_sharpe": baseline_median_sharpe,
        "excess_sharpe_improvement": (
            candidate_median_sharpe - baseline_median_sharpe
        ),
        "candidate_worst_max_drawdown": candidate_worst_drawdown,
        "baseline_worst_max_drawdown": baseline_worst_drawdown,
        "drawdown_improvement": drawdown_improvement,
    }
