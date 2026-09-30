from copy import deepcopy
from types import SimpleNamespace

import pandas as pd
import pytest

from backtest.engine import BacktestState
from backtest.ledger import PortfolioLedger
from config.settings import Config
from research.nested_walk_forward import EvaluationMetrics, NestedExpandingAdmissionRunner
from research.protocol import core_candidate_grid
from strategy.momentum_rotation import MomentumRotationStrategy


def test_tied_scores_select_the_same_tickers_for_every_universe_order():
    date = pd.Timestamp("2026-08-03")
    selected = []
    for universe in (["A", "B", "C", "BIL"], ["C", "B", "A", "BIL"]):
        config = Config(universe=universe, top_n=2)
        prices = pd.DataFrame(100., index=[date], columns=universe)
        features = {name: pd.DataFrame(1., index=[date], columns=universe)
                    for name in ("mom_20", "mom_60", "mom_120", "vol_20")}
        features["universe_eligible"] = pd.DataFrame(True, index=[date], columns=universe)
        selected.append(MomentumRotationStrategy(config).raw_risk_weights(
            date, "neutral", prices, features))
    assert selected == [{"A": .5, "B": .5}, {"A": .5, "B": .5}]


def _outer_state():
    config = Config(universe=["SPY", "BIL"])
    ledger = PortfolioLedger.initialize(config, session=pd.Timestamp("2026-07-30"),
                                       prices=pd.Series({"SPY": 100., "BIL": 100.}))
    ledger.quantities = {"SPY": 35., "BIL": 65.}
    ledger.average_costs = {"SPY": 100., "BIL": 100.}
    ledger.settled_cash_balance = 0.
    return BacktestState(ledger=ledger, previous_nav=10_000.,
                         last_session=pd.Timestamp("2026-07-31"),
                         risk_monitor_state={"high_water": 10_000., "drawdown_halted": False})


@pytest.mark.parametrize("stage", ["outer_evaluation", "replacement_baseline"])
def test_continuous_outer_failure_records_context_and_keeps_input_account(stage):
    saved = []
    state = _outer_state()
    original = deepcopy(state)

    class FailingEvaluator:
        def evaluate_path(self, candidate, training, validation, cost_bps, *, initial_state):
            initial_state.previous_nav = 1.
            initial_state.ledger.quantities.clear()
            raise ValueError("fixture valuation failure")

    protocol = SimpleNamespace(content_hash="fixture-protocol")
    runner = NestedExpandingAdmissionRunner(protocol, FailingEvaluator(), trial_callback=saved.append)
    runner._outer_states[(stage, 7.)] = state
    candidate = core_candidate_grid()[0]
    training = {"SPY": pd.DataFrame({"Close": [100.]}, index=pd.to_datetime(["2026-07-31"]))}
    validation = {"SPY": pd.DataFrame({"Close": [80.]}, index=pd.to_datetime(["2026-08-03"]))}
    with pytest.raises(ValueError, match="fixture valuation failure"):
        runner._evaluate(stage=stage, fold_key="outer-001/cost-7.0", candidate=candidate,
                         training=training, validation=validation, cost_bps=7.)
    assert len(saved) == 1
    failure = saved[0]
    assert failure["status"] == "failed"
    assert failure["label"] == candidate.label
    assert failure["cost_bps"] == 7.
    assert "fixture valuation failure" in failure["error"]
    context = failure["metrics"]["failure_context"]
    assert context["validation_start"] == "2026-08-03"
    assert context["validation_end"] == "2026-08-03"
    assert context["initial_account"]["previous_nav"] == 10_000.
    assert context["initial_account"]["quantities"] == {"SPY": 35., "BIL": 65.}
    assert state.previous_nav == original.previous_nav
    assert state.ledger.quantities == original.ledger.quantities
    assert runner._outer_paths == {}


def test_failed_trial_persistence_does_not_advance_the_continuous_account():
    state = _outer_state()

    class Evaluator:
        def evaluate_path(self, *args, initial_state):
            final = deepcopy(initial_state)
            final.previous_nav = 10_100.
            return {"final_state": final,
                    "portfolio": pd.DataFrame({"equity": [10_100.]}, index=pd.to_datetime(["2026-08-03"])),
                    "metrics": EvaluationMetrics(.1, .01, 0., -.01)}

    def fail_to_persist(trial):
        raise RuntimeError("fixture persistence failure")

    runner = NestedExpandingAdmissionRunner(SimpleNamespace(content_hash="fixture"),
                                            Evaluator(), trial_callback=fail_to_persist)
    runner._outer_states[("outer_evaluation", 7.)] = state
    frame = pd.DataFrame({"Close": [100.]}, index=pd.to_datetime(["2026-08-03"]))
    with pytest.raises(RuntimeError, match="fixture persistence failure"):
        runner._evaluate(stage="outer_evaluation", fold_key="outer-001/cost-7.0",
                         candidate=core_candidate_grid()[0], training={"SPY": frame},
                         validation={"SPY": frame}, cost_bps=7.)
    assert runner._outer_states[("outer_evaluation", 7.)].previous_nav == 10_000.
    assert runner._outer_paths == {}
