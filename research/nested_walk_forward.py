from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass
from hashlib import sha256
import pickle
from typing import Callable, Mapping

import numpy as np
import pandas as pd

from data.calendar import NyseCalendar
from research.protocol import (
    CandidateParameters,
    MOMENTUM_PROFILES,
    REGIME_PROFILES,
    ResearchProtocol,
    parameter_neighbors,
)


@dataclass(frozen=True)
class ExpandingFold:
    training_start: pd.Timestamp
    training_end: pd.Timestamp
    validation_start: pd.Timestamp
    validation_end: pd.Timestamp


@dataclass(frozen=True)
class NestedOuterFold:
    outer: ExpandingFold
    inner: tuple[ExpandingFold, ...]


@dataclass(frozen=True)
class EvaluationMetrics:
    excess_sharpe: float
    net_return: float
    benchmark_return: float
    max_drawdown: float
    stop_count: int = 0
    maximum_stop_overshoot: float = 0.0
    degenerate_all_cash: bool = False
    confirmed_cash_flows: bool = True

    @property
    def selection_score(self) -> float:
        if evaluation_status(self) != "evaluated":
            return float("-inf")
        return float(self.excess_sharpe)


def evaluation_status(metric: EvaluationMetrics) -> str:
    """Separate legitimate cash degeneracy from incomplete or invalid evidence."""
    if not metric.confirmed_cash_flows:
        return "PROVISIONAL_CASH_FLOWS"
    if metric.degenerate_all_cash:
        return "DEGENERATE_ALL_CASH"
    if not all(np.isfinite(value) for value in (metric.excess_sharpe, metric.net_return,
                                               metric.benchmark_return, metric.max_drawdown)):
        return "DEGENERATE_RETURN"
    return "evaluated"


Evaluator = Callable[
    [CandidateParameters, Mapping[str, pd.DataFrame], Mapping[str, pd.DataFrame], float],
    EvaluationMetrics,
]
TrialCallback = Callable[[Mapping[str, object]], None]


def _failed_evaluation_record(exc: Exception) -> dict[str, object]:
    failed = EvaluationMetrics(
        excess_sharpe=float("-inf"), net_return=float("-inf"),
        benchmark_return=float("nan"), max_drawdown=float("nan"),
    )
    return {"status": "failed", "error": f"{type(exc).__name__}: {exc}",
            "metrics": asdict(failed)}


def _initial_account_summary(state: object | None) -> dict[str, object]:
    if state is None:
        return {"initialization": "CASH_START"}
    ledger = getattr(state, "ledger", None)
    if ledger is None:
        # Injected research evaluators may use their own explicit state type.
        return {"state_type": type(state).__name__, "value": str(state)}
    return {
        "last_session": str(pd.Timestamp(state.last_session).date()),
        "previous_nav": state.previous_nav,
        "quantities": dict(ledger.quantities),
        "average_costs": dict(ledger.average_costs),
        "settled_cash": ledger.settled_cash_balance,
        "unsettled_cash": ledger.unsettled_cash,
        "dividend_receivable": ledger.dividend_receivable,
        "settlements": [{"session": str(item.settlement_date.date()), "amount": item.amount}
                        for item in ledger.settlement_queue],
        "risk_state": deepcopy(state.risk_monitor_state),
        "pending_target": deepcopy(state.pending_target),
        "pending_signal_date": (None if state.pending_signal_date is None else
                                str(pd.Timestamp(state.pending_signal_date).date())),
    }


def _evaluation_record(
    evaluator: Evaluator,
    candidate: CandidateParameters,
    training: Mapping[str, pd.DataFrame],
    validation: Mapping[str, pd.DataFrame],
    cost_bps: float,
) -> dict[str, object]:
    try:
        metric = evaluator(candidate, training, validation, cost_bps)
        return {
            "status": evaluation_status(metric),
            "metrics": asdict(metric),
        }
    except Exception as exc:  # individual trial failure must remain auditable
        return _failed_evaluation_record(exc)


def _record_score(record: Mapping[str, object]) -> float:
    if record.get("status") != "evaluated":
        return float("-inf")
    metrics = record["metrics"]
    if metrics.get("confirmed_cash_flows") is False:
        return float("-inf")
    value = float(metrics["excess_sharpe"])
    return value if np.isfinite(value) else float("-inf")


def _trial_status(records: list[Mapping[str, object]]) -> str:
    statuses = {str(item.get("status")) for item in records}
    if "failed" in statuses:
        return "failed"
    if "PROVISIONAL_CASH_FLOWS" in statuses:
        return "PROVISIONAL_CASH_FLOWS"
    if "DEGENERATE_ALL_CASH" in statuses:
        return "DEGENERATE_ALL_CASH"
    if "DEGENERATE_RETURN" in statuses:
        return "DEGENERATE_RETURN"
    return "evaluated"


def _first_on_or_after(index: pd.DatetimeIndex, value: pd.Timestamp) -> pd.Timestamp | None:
    matches = index[index >= value]
    return pd.Timestamp(matches[0]) if len(matches) else None


def _last_before(index: pd.DatetimeIndex, value: pd.Timestamp) -> pd.Timestamp | None:
    matches = index[index < value]
    return pd.Timestamp(matches[-1]) if len(matches) else None


def build_nested_folds(
    index: pd.DatetimeIndex,
    *,
    outer_test_months: int = 12,
    minimum_outer_training_years: int = 5,
    minimum_inner_training_years: int = 3,
    research_start: object | None = None,
) -> tuple[NestedOuterFold, ...]:
    dates = pd.DatetimeIndex(index).sort_values()
    if dates.empty:
        raise ValueError("Cannot build folds without sessions.")
    if dates.hasnans or dates.has_duplicates:
        raise ValueError("Research sessions must be unique and valid.")
    if outer_test_months <= 0:
        raise ValueError("Outer windows must have a positive number of months.")
    anchor = (pd.Timestamp(research_start).normalize() if research_start is not None
              else pd.Timestamp(dates[0]).to_period("M").start_time)
    dates = dates[dates >= anchor]
    if dates.empty:
        raise ValueError("Research start has no covered sessions.")
    # Include the expected next session, even when it is absent from the feed.
    # This distinguishes a complete holiday-shortened year from a truncated one.
    calendar = NyseCalendar()
    expected = calendar.sessions(anchor, dates[-1] + pd.DateOffset(months=1))
    if expected.empty or dates[0] != expected[0]:
        raise ValueError("Research history does not cover the preregistered start session.")
    missing = expected[expected <= dates[-1]].difference(dates)
    if not missing.empty:
        raise ValueError(f"Research history is missing NYSE session {missing[0].date()}.")
    extra = dates.difference(expected)
    if not extra.empty:
        raise ValueError(f"Research history contains a non-NYSE session {extra[0].date()}.")
    next_session = expected[len(dates)]
    outer_anchor = anchor + pd.DateOffset(years=minimum_outer_training_years)
    first_outer = _first_on_or_after(dates, outer_anchor)
    if first_outer is None:
        raise ValueError("At least five years of training history are required.")

    result: list[NestedOuterFold] = []
    outer_start = first_outer
    while outer_start <= dates[-1]:
        outer_end_exclusive = outer_anchor + pd.DateOffset(months=outer_test_months)
        if next_session < outer_end_exclusive:
            break
        outer_end = _last_before(dates, outer_end_exclusive)
        training_end = _last_before(dates, outer_start)
        if outer_end is None or training_end is None or outer_end < outer_start:
            break

        inner: list[ExpandingFold] = []
        inner_anchor = anchor + pd.DateOffset(years=minimum_inner_training_years)
        inner_start = _first_on_or_after(dates, inner_anchor)
        while inner_start is not None and inner_start <= training_end:
            inner_end_exclusive = min(
                inner_anchor + pd.DateOffset(months=12), outer_anchor
            )
            inner_end = _last_before(dates, inner_end_exclusive)
            inner_training_end = _last_before(dates, inner_start)
            if (
                inner_end is not None
                and inner_training_end is not None
                and inner_end >= inner_start
            ):
                inner.append(
                    ExpandingFold(
                        training_start=pd.Timestamp(dates[0]),
                        training_end=inner_training_end,
                        validation_start=inner_start,
                        validation_end=inner_end,
                    )
                )
            if inner_end_exclusive >= outer_start:
                break
            inner_anchor = inner_end_exclusive
            inner_start = _first_on_or_after(dates, inner_end_exclusive)

        if not inner:
            raise ValueError("Every outer fold requires at least one inner selection fold.")
        result.append(
            NestedOuterFold(
                outer=ExpandingFold(
                    training_start=pd.Timestamp(dates[0]),
                    training_end=training_end,
                    validation_start=outer_start,
                    validation_end=outer_end,
                ),
                inner=tuple(inner),
            )
        )
        next_start = _first_on_or_after(dates, outer_end_exclusive)
        if next_start is None or next_start <= outer_start:
            break
        outer_anchor = outer_end_exclusive
        outer_start = next_start
    if not result:
        raise ValueError("No complete outer evaluation window was available.")
    return tuple(result)


def _slice_data(
    data: Mapping[str, pd.DataFrame], start: pd.Timestamp, end: pd.Timestamp
) -> dict[str, pd.DataFrame]:
    return {name: frame.loc[start:end].copy() for name, frame in data.items()}


def fixed_current_baseline_candidate(
    protocol: ResearchProtocol,
) -> CandidateParameters:
    current_momentum = next(
        profile for profile in MOMENTUM_PROFILES if profile.name == "current"
    )
    baseline_regime = next(
        profile for profile in REGIME_PROFILES if profile.name == "baseline"
    )
    matches = [
        candidate
        for candidate in protocol.candidates
        if candidate.momentum == current_momentum
        and candidate.top_n == 3
        and candidate.target_annual_vol == 0.12
        and candidate.regime == baseline_regime
    ]
    if len(matches) != 1:
        raise ValueError(
            "Protocol must contain exactly one fixed current baseline candidate."
        )
    return matches[0]


class NestedExpandingAdmissionRunner:
    """Runs selection without exposing outer/future rows to the evaluator."""

    def __init__(
        self,
        protocol: ResearchProtocol,
        evaluator: Evaluator,
        *,
        calendar_key: str = "SPY",
        trial_callback: TrialCallback | None = None,
        trial_cache: Mapping[tuple[str, str, str], Mapping[str, object]] | None = None,
    ) -> None:
        self.protocol = protocol
        self.evaluator = evaluator
        self.calendar_key = calendar_key
        self.trial_callback = trial_callback
        self.trial_cache = dict(trial_cache or {})
        self._independent_cache: dict[str, dict[str, object]] = {}
        self._outer_states: dict[tuple[str, float], object] = {}
        self._outer_paths: dict[tuple[str, float], list[pd.DataFrame]] = {}
        self._feature_history = None

    def _notify_trial(
        self,
        *,
        stage: str,
        fold_key: str,
        candidate: CandidateParameters,
        cost_bps: float,
        record: Mapping[str, object],
    ) -> None:
        if self.trial_callback is None:
            return
        self.trial_callback(
            {
                "stage": stage,
                "fold_key": fold_key,
                "label": candidate.label,
                "parameters": candidate.to_dict(),
                "cost_bps": float(cost_bps),
                "protocol_hash": self.protocol.content_hash,
                **dict(record),
                "score": _record_score(record),
            }
        )

    def _evaluate(
        self,
        *,
        stage: str,
        fold_key: str,
        candidate: CandidateParameters,
        training: Mapping[str, pd.DataFrame],
        validation: Mapping[str, pd.DataFrame],
        cost_bps: float,
    ) -> dict[str, object]:
        # Parameter fitting/scoring boundaries remain in fold metadata. Earlier
        # observations supply causal feature/eligibility warmup only.
        if self._feature_history is not None:
            end = max(frame.index.max() for frame in training.values() if not frame.empty)
            training = {name: frame.loc[:end].copy() for name, frame in self._feature_history.items()}
        continuous = stage in {"outer_evaluation", "replacement_baseline"} and hasattr(
            self.evaluator, "evaluate_path"
        )
        # Outer states are deliberately replayed, never restored from scalar
        # cached scores. A score cannot reconstruct unsettled cash or orders.
        if continuous:
            key = (stage, cost_bps)
            initial_state = deepcopy(self._outer_states.get(key))
            initial_account = _initial_account_summary(initial_state)
            try:
                path = self.evaluator.evaluate_path(
                    candidate, training, validation, cost_bps,
                    initial_state=initial_state,
                )
                final_state, portfolio, metric = path["final_state"], path["portfolio"], path["metrics"]
                record = {"status": evaluation_status(metric), "metrics": asdict(metric)}
            except Exception as exc:
                record = _failed_evaluation_record(exc)
                # The existing persistence callback stores metrics as a complete
                # payload, so structured context survives the same journal path.
                record["metrics"]["failure_context"] = {
                    "training_start": str(min(frame.index.min() for frame in training.values() if not frame.empty).date()),
                    "training_end": str(max(frame.index.max() for frame in training.values() if not frame.empty).date()),
                    "validation_start": str(min(frame.index.min() for frame in validation.values() if not frame.empty).date()),
                    "validation_end": str(max(frame.index.max() for frame in validation.values() if not frame.empty).date()),
                    "initial_account": initial_account,
                }
                self._notify_trial(stage=stage, fold_key=fold_key, candidate=candidate,
                                   cost_bps=cost_bps, record=record)
                raise
            self._notify_trial(stage=stage, fold_key=fold_key, candidate=candidate,
                               cost_bps=cost_bps, record=record)
            # Neither evaluator failure nor journal failure advances the carried
            # account. The next window receives only a fully recorded result.
            self._outer_states[key] = final_state
            self._outer_paths.setdefault(key, []).append(portfolio)
            return record
        cached = self.trial_cache.get((stage, fold_key, candidate.label))
        if cached is not None:
            if cached.get("protocol_hash") != self.protocol.content_hash:
                raise ValueError("Persisted trial runtime/protocol identity does not match.")
            if not isinstance(cached.get("metrics"), Mapping) or not cached.get(
                "status"
            ):
                raise ValueError("Persisted admission trial is incomplete or malformed.")
            return dict(cached)
        content_key = None
        if stage in {"inner_selection", "final_selection", "start_date_robustness"}:
            try:
                # Hash every supplied frame, including index, columns, dtypes
                # and attrs (corporate actions/evidence). No scores or account
                # paths are reused on a merely matching date range or label.
                payload = (self.protocol.content_hash, candidate.to_dict(), float(cost_bps),
                    tuple((name, training[name]) for name in sorted(training)),
                    tuple((name, validation[name]) for name in sorted(validation)))
                content_key = sha256(pickle.dumps(payload, protocol=5)).hexdigest()
            except (pickle.PicklingError, TypeError, AttributeError):
                # Unsupported metadata is still evaluated; a partial identity
                # would be unsafe, so this request simply cannot use the cache.
                content_key = None
        if content_key is not None and content_key in self._independent_cache:
            record = deepcopy(self._independent_cache[content_key])
            self._notify_trial(stage=stage, fold_key=fold_key, candidate=candidate,
                               cost_bps=cost_bps, record=record)
            return record
        record = _evaluation_record(
            self.evaluator,
            candidate,
            training,
            validation,
            cost_bps,
        )
        if content_key is not None:
            self._independent_cache[content_key] = deepcopy(record)
        self._notify_trial(
            stage=stage,
            fold_key=fold_key,
            candidate=candidate,
            cost_bps=cost_bps,
            record=record,
        )
        return record

    def run(self, data: Mapping[str, pd.DataFrame]) -> dict[str, object]:
        self._independent_cache.clear()
        self._outer_states.clear()
        self._outer_paths.clear()
        if not data:
            raise ValueError("Research data cannot be empty.")
        calendar_frame = (
            data[self.calendar_key]
            if self.calendar_key in data
            else next(iter(data.values()))
        )
        shared_index = pd.DatetimeIndex(calendar_frame.index)
        self._feature_history = data
        research_start = pd.Timestamp(self.protocol.make_base_config().start_date)
        folds = build_nested_folds(
            shared_index,
            outer_test_months=self.protocol.outer_test_months,
            minimum_outer_training_years=self.protocol.minimum_outer_training_years,
            research_start=research_start,
        )
        baseline_candidate = fixed_current_baseline_candidate(self.protocol)

        outer_results: list[dict[str, object]] = []
        baseline_outer_results: list[dict[str, object]] = []
        all_trials: list[dict[str, object]] = []
        base_cost = 7.0
        for outer_number, nested in enumerate(folds, start=1):
            candidate_scores: dict[str, list[float]] = {
                candidate.label: [] for candidate in self.protocol.candidates
            }
            for candidate in self.protocol.candidates:
                trial_folds: list[dict[str, object]] = []
                for inner_number, inner in enumerate(nested.inner, start=1):
                    training = _slice_data(
                        data, inner.training_start, inner.training_end
                    )
                    validation = _slice_data(
                        data, inner.validation_start, inner.validation_end
                    )
                    record = self._evaluate(
                        stage="inner_selection",
                        fold_key=f"outer-{outer_number:03d}/inner-{inner_number:03d}",
                        candidate=candidate,
                        training=training,
                        validation=validation,
                        cost_bps=base_cost,
                    )
                    candidate_scores[candidate.label].append(
                        _record_score(record)
                    )
                    trial_folds.append({"fold": asdict(inner), **record})
                all_trials.append(
                    {
                        "label": candidate.label,
                        "outer_fold": outer_number,
                        "parameters": candidate.to_dict(),
                        "folds": trial_folds,
                        "status": _trial_status(trial_folds),
                        "score": float(np.mean(candidate_scores[candidate.label])),
                    }
                )

            viable = [
                candidate
                for candidate in self.protocol.candidates
                if np.isfinite(np.mean(candidate_scores[candidate.label]))
            ]
            if not viable:
                raise ValueError(f"All candidates failed in outer fold {outer_number}.")
            selected = max(
                viable,
                key=lambda candidate: (
                    float(np.mean(candidate_scores[candidate.label])),
                    candidate.label,
                ),
            )
            outer_training = _slice_data(
                data, nested.outer.training_start, nested.outer.training_end
            )
            outer_test = _slice_data(
                data, nested.outer.validation_start, nested.outer.validation_end
            )
            scenarios = {}
            for cost in self.protocol.cost_scenarios_bps:
                record = self._evaluate(
                    stage="outer_evaluation",
                    fold_key=f"outer-{outer_number:03d}/cost-{cost:.1f}",
                    candidate=selected,
                    training=outer_training,
                    validation=outer_test,
                    cost_bps=cost,
                )
                scenarios[str(cost)] = {
                    **record["metrics"],
                    "evaluation_status": record["status"],
                    **({"error": record["error"]} if "error" in record else {}),
                }
            outer_results.append(
                {
                    "outer_fold": outer_number,
                    "fold": asdict(nested.outer),
                    "selected_label": selected.label,
                    "cost_scenarios": scenarios,
                }
            )
            baseline_scenarios = {}
            for cost in self.protocol.cost_scenarios_bps:
                record = self._evaluate(
                    stage="replacement_baseline",
                    fold_key=f"outer-{outer_number:03d}/cost-{cost:.1f}",
                    candidate=baseline_candidate,
                    training=outer_training,
                    validation=outer_test,
                    cost_bps=cost,
                )
                baseline_scenarios[str(cost)] = {
                    **record["metrics"],
                    "evaluation_status": record["status"],
                    **({"error": record["error"]} if "error" in record else {}),
                }
            baseline_outer_results.append(
                {
                    "outer_fold": outer_number,
                    "fold": asdict(nested.outer),
                    "baseline_label": baseline_candidate.label,
                    "cost_scenarios": baseline_scenarios,
                }
            )

        # Freeze-date selection repeats the same expanding annual rule using
        # every completed historical year. Future paper rows are not part of
        # ``data`` and therefore cannot affect this decision.
        dates = shared_index.sort_values().unique()
        final_folds = [item.outer for item in folds]
        if not final_folds:
            raise ValueError("Final freeze-date selection requires completed annual folds.")

        final_trials: list[dict[str, object]] = []
        for candidate in self.protocol.candidates:
            evaluations = []
            for fold_number, fold in enumerate(final_folds, start=1):
                record = self._evaluate(
                    stage="final_selection",
                    fold_key=f"final-{fold_number:03d}",
                    candidate=candidate,
                    training=_slice_data(
                        data, fold.training_start, fold.training_end
                    ),
                    validation=_slice_data(
                        data, fold.validation_start, fold.validation_end
                    ),
                    cost_bps=base_cost,
                )
                evaluations.append({"fold": asdict(fold), **record})
            score = float(
                np.mean([_record_score(item) for item in evaluations])
            )
            final_trials.append(
                {
                    "label": candidate.label,
                    "parameters": candidate.to_dict(),
                    "folds": evaluations,
                    "status": _trial_status(evaluations),
                    "score": score,
                }
            )
        viable_final = [item for item in final_trials if np.isfinite(float(item["score"]))]
        if not viable_final:
            raise ValueError("Every candidate failed freeze-date selection.")
        final_selected = max(
            viable_final, key=lambda item: (float(item["score"]), str(item["label"]))
        )
        selected_candidate = next(
            item
            for item in self.protocol.candidates
            if item.label == final_selected["label"]
        )
        trial_by_label = {str(item["label"]): item for item in final_trials}
        neighbors = parameter_neighbors(selected_candidate, self.protocol.candidates)
        neighbor_scores = [
            float(trial_by_label[item.label]["score"])
            for item in neighbors
            if item.label in trial_by_label
        ]
        neighbor_pass_rate = (
            float(np.mean(np.asarray(neighbor_scores) > 0.0))
            if neighbor_scores
            else 0.0
        )

        start_date_results: list[dict[str, object]] = []
        for offset in self.protocol.start_date_offsets_months:
            shifted_start = research_start + pd.DateOffset(months=offset)
            try:
                shifted_folds = build_nested_folds(dates, research_start=shifted_start,
                    outer_test_months=self.protocol.outer_test_months,
                    minimum_outer_training_years=self.protocol.minimum_outer_training_years)
            except ValueError as exc:
                if str(exc) != "No complete outer evaluation window was available.":
                    raise
                start_date_results.append({"offset_months": offset, "passed": False,
                    "evaluations": [], "status": "INSUFFICIENT_EVIDENCE", "reason": str(exc)})
                continue
            scores: list[float] = []
            evaluations: list[dict[str, object]] = []
            for shifted in shifted_folds:
                validation_start = shifted.outer.validation_start
                validation_end = shifted.outer.validation_end
                training_end = shifted.outer.training_end
                record = self._evaluate(
                    stage="start_date_robustness",
                    fold_key=(
                        f"offset-{offset:+d}/"
                        f"validation-{pd.Timestamp(validation_start).date()}"
                    ),
                    candidate=selected_candidate,
                    training=_slice_data(data, shifted.outer.training_start, training_end),
                    validation=_slice_data(
                        data, validation_start, validation_end
                    ),
                    cost_bps=base_cost,
                )
                score = _record_score(record)
                scores.append(score)
                evaluations.append(
                    {
                        "training_start": shifted.outer.training_start,
                        "training_end": training_end,
                        "validation_start": validation_start,
                        "validation_end": validation_end,
                        **record,
                    }
                )
            start_date_results.append(
                {
                    "offset_months": offset,
                    "passed": bool(scores and np.median(scores) > 0.0),
                    "evaluations": evaluations,
                }
            )
        start_date_pass_rate = (
            float(np.mean([item["passed"] for item in start_date_results]))
            if start_date_results
            else 0.0
        )

        continuous_metrics = {}
        continuous_paths = {}
        if self._outer_paths:
            from research.core_evaluator import path_metrics
            for (stage, cost), frames in self._outer_paths.items():
                path = pd.concat(frames)
                if path.index.duplicated().any():
                    raise ValueError("Continuous outer path contains overlapping sessions.")
                key = f"{stage}/{cost:.1f}"
                continuous_metrics[key] = asdict(path_metrics(path, self.protocol.make_base_config()))
                continuous_paths[key] = path.reset_index().to_dict("records")
        return {
            "protocol_hash": self.protocol.content_hash,
            "selection_uses_future_holdout": False,
            "continuous_outer_account": bool(self._outer_paths),
            "continuous_outer_metrics": continuous_metrics,
            "continuous_outer_paths": continuous_paths,
            "evidence_role": "research_selector",
            "final_candidate_independent_oos": False,
            "parameter_change_timing": "next_scheduled_month_end_signal_then_next_session",
            "outer_folds": outer_results,
            "replacement_baseline_folds": baseline_outer_results,
            "replacement_baseline_label": baseline_candidate.label,
            "trials": all_trials,
            "final_selection_trials": final_trials,
            "final_selected_label": final_selected["label"],
            "robustness": {
                "neighbor_pass_rate": neighbor_pass_rate,
                "start_date_pass_rate": start_date_pass_rate,
                "start_date_results": start_date_results,
            },
        }


def historical_admission_gates(
    outer_results: list[dict[str, object]],
    protocol: ResearchProtocol,
    *,
    aggregate_net_return: float,
    aggregate_bil_return: float,
    neighbor_pass_rate: float,
    start_date_pass_rate: float,
    elapsed_years: float,
    replacement_excess_sharpe_improvement: float,
    replacement_drawdown_improvement: float,
) -> dict[str, bool]:
    base_metrics = [item["cost_scenarios"]["7.0"] for item in outer_results]
    stress_metrics = [item["cost_scenarios"]["20.0"] for item in outer_results]
    excess = [float(item["excess_sharpe"]) for item in base_metrics]
    non_degenerate = bool(
        base_metrics
        and stress_metrics
        and all(
            item.get("evaluation_status") == "evaluated"
            and not bool(item.get("degenerate_all_cash", False))
            for item in [*base_metrics, *stress_metrics]
        )
    )
    stress_net = (
        float(np.prod([1.0 + float(item["net_return"]) for item in stress_metrics]) - 1.0)
        if stress_metrics
        else float("-inf")
    )
    stress_benchmark = (
        float(
            np.prod(
                [1.0 + float(item["benchmark_return"]) for item in stress_metrics]
            )
            - 1.0
        )
        if stress_metrics
        else float("inf")
    )
    stop_count = sum(int(item["stop_count"]) for item in base_metrics)
    max_overshoot = max(
        (float(item["maximum_stop_overshoot"]) for item in base_metrics),
        default=float("inf"),
    )
    thresholds = protocol.thresholds
    gates = {
        "non_degenerate": non_degenerate,
        "median_excess_sharpe": bool(excess and np.median(excess) > thresholds.minimum_median_excess_sharpe),
        "aggregate_above_bil": aggregate_net_return > aggregate_bil_return,
        "positive_outer_windows": bool(
            base_metrics
            and np.mean(
                [
                    float(item["net_return"])
                    > float(item["benchmark_return"])
                    for item in base_metrics
                ]
            )
            >= thresholds.minimum_positive_outer_window_rate
        ),
        "stress_cost_positive": stress_net > stress_benchmark,
        "neighbor_robustness": neighbor_pass_rate >= thresholds.minimum_neighbor_pass_rate,
        "start_date_robustness": start_date_pass_rate >= thresholds.minimum_start_date_pass_rate,
        # Subtraction of two fractional drawdowns may move an exact boundary
        # by a few ULPs (e.g. 0.17 - 0.15). Do not round reportable losses.
        "stop_overshoot": bool(max_overshoot <= thresholds.maximum_stop_overshoot + 4 * np.finfo(float).eps),
        "stop_frequency": stop_count <= (elapsed_years / 5.0) * thresholds.maximum_stops_per_five_years,
    }
    gates["replacement_sharpe"] = (
        replacement_excess_sharpe_improvement
        >= thresholds.replacement_excess_sharpe_improvement
    )
    gates["replacement_drawdown"] = (
        replacement_drawdown_improvement
        >= thresholds.replacement_drawdown_improvement
    )
    return gates
