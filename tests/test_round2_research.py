from dataclasses import replace
from unittest.mock import patch
import subprocess

import numpy as np
import pandas as pd
import pytest

from config.settings import Config
from data.calendar import NyseCalendar
from research.nested_walk_forward import build_nested_folds
from research.protocol import build_protocol
from research.runtime import capture_code_identity
from risk.engine import RiskEngine


class RankedStrategy:
    def raw_risk_weights(self, date, regime, prices, features):
        return {"A": .36, "B": .33, "C": .31}


def test_raw_minimum_precedes_defensive_cash_and_volatility_scaling():
    dates = pd.bdate_range("2024-01-01", periods=60)
    prices = pd.DataFrame(100., index=dates, columns=["A", "B", "C", "BIL"])
    returns = pd.DataFrame(0., index=dates, columns=prices.columns)
    engine = RiskEngine(Config(universe=list(prices), risk_off_cash_weight=.75))
    target = engine.build_target_weights(date=dates[-1], regime="risk_off", prices=prices,
        features={}, returns=returns, raw_close_prices=prices,
        median_dollar_volume=prices * 1e6, strategy=RankedStrategy())
    assert target == pytest.approx({"A": .09, "B": .0825, "C": .0775, "BIL": .75})
    assert engine.pre_trade_check(target)[0]


def test_sample_covariance_requires_common_observations():
    x = np.linspace(-.01, .01, 20)
    missing = np.full(20, np.nan)
    returns = pd.DataFrame({"A": np.r_[x, x, missing], "B": np.r_[-x, missing, x],
                            "C": np.r_[missing, -x, -x]})
    with pytest.raises(ValueError, match="common|observations"):
        RiskEngine(Config()).scale_to_target_vol(returns.index[-1],
            {"A": .3, "B": .3, "C": .3, "BIL": .1}, returns)


def test_raw_minimum_removal_is_not_renormalized_and_cash_waits_for_adv():
    class SmallTail:
        def raw_risk_weights(self, *args):
            return {"A": .60, "B": .31, "C": .09}
    dates = pd.bdate_range("2024-01-01", periods=60)
    prices = pd.DataFrame(100., index=dates, columns=["A", "B", "C", "BIL"])
    adv = prices * 1e6
    adv.loc[dates[-1], "BIL"] = np.nan
    target = RiskEngine(Config(universe=list(prices))).build_target_weights(
        date=dates[-1], regime="neutral", prices=prices, features={}, returns=prices * 0.,
        raw_close_prices=prices, median_dollar_volume=adv, strategy=SmallTail())
    assert target == pytest.approx({"A": .35, "B": .31, "CASH_USD": .34})


def test_cap_precedes_volatility_estimate_for_offsetting_assets():
    class OffsetPair:
        def raw_risk_weights(self, *args):
            return {"A": .9, "B": .1}
    dates = pd.bdate_range("2024-01-01", periods=60)
    prices = pd.DataFrame(100., index=dates, columns=["A", "B", "BIL"])
    movement = np.tile([.1, -.1], 30)
    returns = pd.DataFrame({"A": movement, "B": -9 * movement, "BIL": 0.}, index=dates)
    config = Config(universe=list(prices))
    target = RiskEngine(config).build_target_weights(date=dates[-1], regime="neutral", prices=prices,
        features={}, returns=returns, raw_close_prices=prices, median_dollar_volume=prices * 1e6,
        strategy=OffsetPair())
    actual_vol = (returns.A * target["A"] + returns.B * target["B"]).std() * np.sqrt(252)
    assert actual_vol == pytest.approx(config.target_annual_vol)
    assert target["A"] / target["B"] == pytest.approx(3.5)


def test_nominal_research_boundaries_ignore_additional_warmup():
    dates = NyseCalendar().sessions("2002-01-01", "2014-12-31")
    folds = build_nested_folds(dates, research_start="2006-01-01")
    assert folds[0].outer.validation_start == pd.Timestamp("2011-01-03")
    assert folds[2].outer.validation_start == pd.Timestamp("2013-01-02")
    assert folds[0].outer.training_start == pd.Timestamp("2006-01-03")


def test_protocol_identity_ignores_operational_database_location():
    identity = capture_code_identity()
    args = dict(protocol_version="round2", code_commit=identity["code_commit"],
                dataset_snapshot_id=1, universe_version="UV-001")
    left = build_protocol(**args, base_config=Config(db_url="sqlite:///one.db"))
    right = build_protocol(**args, base_config=Config(db_url="sqlite:///two.db"))
    assert left.content_hash == right.content_hash


def test_runtime_without_git_fails_with_actionable_validation_error():
    error = subprocess.CalledProcessError(128, ["git", "rev-parse", "HEAD"])
    with patch("research.runtime.subprocess.run", side_effect=error):
        with pytest.raises(ValueError, match="Git|git"):
            capture_code_identity()


def test_workspace_diagnostics_do_not_change_frozen_identity():
    from research.runtime import build_runtime_manifest, assert_code_identity
    identity = capture_code_identity()
    assert isinstance(identity["workspace_dirty"], bool)
    changed = {**identity, "workspace_dirty": not identity["workspace_dirty"]}
    left = build_runtime_manifest(Config(), code_identity=identity, research_cutoff="2020-01-01", dataset_snapshot_id=1)
    right = replace(left, code_identity=changed)
    assert left.runtime_hash == right.runtime_hash
    from research.runtime import protocol_hash
    assert protocol_hash({"code_identity": identity}) == protocol_hash({"code_identity": changed})
    with patch("research.runtime.capture_code_identity", return_value=changed):
        assert_code_identity(identity)


def test_restatement_supports_core_history_without_independent_evidence_claim():
    from research.admission_service import build_nested_admission_payload
    from tests.test_core_admission_cli import _protocol, _result
    from research.core_evaluator import dataset_evidence_role
    protocol = _protocol()
    result = _result(protocol)
    frame = pd.DataFrame({"Close": [100.]})
    frame.attrs["security_metadata"] = {"research_restatement": {"role": "RESTATED_RESEARCH"}}
    result["data_evidence_role"] = dataset_evidence_role({"SPY": frame})
    result["final_candidate_independent_oos"] = True
    payload, trials, admitted = build_nested_admission_payload(result=result, protocol=protocol)
    assert admitted and payload["gates"]["historical_data_evidence"]
    assert payload["data_evidence_role"] == "RESTATED_RESEARCH"
    assert payload["evidence_role"] == "research_selector"
    assert payload["final_candidate_independent_oos"] is False
    assert len(trials) == 135 and payload["final_selected_label"]


@pytest.mark.parametrize("role", [None, "UNKNOWN", "PROSPECTIVE"])
def test_core_history_requires_a_known_data_evidence_role(role):
    from research.admission_service import build_nested_admission_payload
    from tests.test_core_admission_cli import _protocol, _result
    protocol = _protocol()
    result = _result(protocol)
    result["data_evidence_role"] = role
    payload, _, admitted = build_nested_admission_payload(result=result, protocol=protocol)
    assert not admitted and not payload["gates"]["historical_data_evidence"]
    assert payload["data_evidence_role"] == role
    assert payload["final_candidate_independent_oos"] is False


def test_risk_restatement_does_not_touch_reserved_independent_evidence():
    from research.risk_admission import run_risk_admission
    from tests.test_remediation_research import _risk_fixture
    parent, data, protocol = _risk_fixture()
    for frame in data.values():
        frame.attrs["security_metadata"] = {"research_restatement": {"role": "RESTATED_RESEARCH"}}
    def forbidden(*args, **kwargs):
        raise AssertionError("Historical restatement cannot enter independent evidence evaluation.")
    result = run_risk_admission(parent, data, protocol, strategy_version="CHILD", evaluator=forbidden)
    assert result["status"] == "RESEARCH_ONLY" and result["trials"] == []
    assert not result["admitted"]


def test_candidate_status_distinguishes_cash_incomplete_and_nonfinite_results():
    from research.nested_walk_forward import EvaluationMetrics, evaluation_status
    metric = EvaluationMetrics(.2, .1, .02, -.05)
    assert evaluation_status(replace(metric, degenerate_all_cash=True)) == "DEGENERATE_ALL_CASH"
    assert evaluation_status(replace(metric, net_return=float("nan"))) == "DEGENERATE_RETURN"
    provisional = replace(metric, degenerate_all_cash=True, confirmed_cash_flows=False)
    assert evaluation_status(provisional) == "PROVISIONAL_CASH_FLOWS"
    assert replace(metric, net_return=float("nan")).selection_score == float("-inf")


def test_risk_engineering_failure_is_saved_and_never_retried():
    from research.risk_admission import run_risk_admission
    from tests.test_remediation_research import _risk_fixture
    parent, data, protocol = _risk_fixture()
    saved = []
    def fail(*args, **kwargs):
        raise ValueError("invalid common covariance sample")
    with pytest.raises(ValueError, match="covariance"):
        run_risk_admission(parent, data, protocol, strategy_version="CHILD", evaluator=fail,
            trial_callback=saved.append)
    assert len(saved) == 1 and saved[0]["status"] == "failed"
    assert "covariance" in saved[0]["folds"][0]["error"]


def test_regime_missing_deviation_is_a_structured_input_error():
    from strategy.regime import RegimeDetector
    date = pd.Timestamp("2024-01-31")
    prices = pd.DataFrame({"SPY": [100.], "^VIX": [15.]}, index=[date])
    with pytest.raises(ValueError, match="incomplete"):
        RegimeDetector(Config()).classify(date, prices, {"ma_200": prices.copy()})


@pytest.mark.parametrize("invalid", [np.inf, -np.inf, np.nan])
@pytest.mark.parametrize("field", ["SPY", "^VIX", "ma_200", "ma200_deviation"])
def test_regime_rejects_nonfinite_current_session_inputs(field, invalid):
    from strategy.regime import RegimeDetector
    date = pd.Timestamp("2024-01-31")
    prices = pd.DataFrame({"SPY": [100.], "^VIX": [15.]}, index=[date])
    features = {"ma_200": pd.DataFrame({"SPY": [99.]}, index=[date]),
                "ma200_deviation": pd.DataFrame({"SPY": [.01]}, index=[date])}
    if field in prices:
        prices.loc[date, field] = invalid
    else:
        features[field].loc[date, "SPY"] = invalid
    with pytest.raises(ValueError, match="finite|missing"):
        RegimeDetector(Config()).classify(date, prices, features)


def _market_history():
    dates = NyseCalendar().sessions("2006-01-01", "2011-03-01")
    data = {}
    for ticker, drift in (("SPY", .0002), ("BIL", .00001), ("^VIX", 0.)):
        price = (15. if ticker == "^VIX" else 100.) * np.exp(np.arange(len(dates)) * drift)
        frame = pd.DataFrame({"Open": price, "High": price * 1.001, "Low": price * .999,
                              "Close": price, "Volume": 1e6}, index=dates)
        frame.attrs["corporate_actions"] = ()
        data[ticker] = frame
    return data


def test_first_month_end_signal_is_causal_and_continuous_windows_preserve_it():
    from research.core_evaluator import evaluate_config_path
    data = _market_history()
    config = Config(universe=["SPY", "BIL"], start_date="2006-01-01")
    train = {ticker: frame.loc[:"2010-12-31"] for ticker, frame in data.items()}
    validation = {ticker: frame.loc["2011-01-03":] for ticker, frame in data.items()}
    whole = evaluate_config_path(config, train, validation)
    first = evaluate_config_path(config, train,
        {ticker: frame.loc["2011-01-03":"2011-01-31"] for ticker, frame in data.items()})
    second = evaluate_config_path(config,
        {ticker: frame.loc[:"2011-01-31"] for ticker, frame in data.items()},
        {ticker: frame.loc["2011-02-01":] for ticker, frame in data.items()}, initial_state=first["final_state"])
    assert whole["orders"].iloc[0]["signal_date"] == pd.Timestamp("2010-12-31")
    assert whole["orders"].iloc[0]["date"] == pd.Timestamp("2011-01-03")
    assert whole["portfolio"].iloc[0]["w_SPY"] > 0
    pd.testing.assert_series_equal(whole["portfolio"]["equity"],
        pd.concat([first["portfolio"], second["portfolio"]])["equity"])
    pd.testing.assert_frame_equal(whole["orders"].reset_index(drop=True),
        pd.concat([frame for frame in (first["orders"], second["orders"]) if not frame.empty]).reset_index(drop=True))


def test_midmonth_start_does_not_replay_expired_month_end_signal():
    from research.core_evaluator import evaluate_config_path
    data = _market_history()
    result = evaluate_config_path(Config(universe=["SPY", "BIL"]),
        {ticker: frame.loc[:"2011-01-04"] for ticker, frame in data.items()},
        {ticker: frame.loc["2011-01-05":] for ticker, frame in data.items()})
    assert result["orders"].iloc[0]["date"] == pd.Timestamp("2011-02-01")
    assert result["portfolio"].loc[:"2011-01-31", "w_CASH_USD"].eq(1.).all()


def test_core_portfolio_preserves_restatement_evidence_role():
    from research.core_evaluator import evaluate_config_path
    data = _market_history()
    data["SPY"].attrs["security_metadata"] = {"research_restatement": {"role": "RESTATED_RESEARCH"}}
    result = evaluate_config_path(Config(universe=["SPY", "BIL"]),
        {ticker: frame.loc[:"2010-12-31"] for ticker, frame in data.items()},
        {ticker: frame.loc["2011-01-03":] for ticker, frame in data.items()})
    assert result["portfolio"].attrs["evidence_role"] == "RESTATED_RESEARCH"


def _cache_probe():
    from research.nested_walk_forward import EvaluationMetrics, NestedExpandingAdmissionRunner
    protocol = build_protocol(protocol_version="cache-probe", code_commit=capture_code_identity()["code_commit"],
                              dataset_snapshot_id=1, universe_version="UV-001")
    calls, recorded = [], []
    def evaluator(candidate, training, validation, cost_bps):
        calls.append((candidate, validation["SPY"].copy(), cost_bps))
        return EvaluationMetrics(.2, .1, .01, -.05)
    runner = NestedExpandingAdmissionRunner(protocol, evaluator, trial_callback=recorded.append)
    dates = pd.bdate_range("2024-01-01", periods=4)
    data = pd.DataFrame({"Close": [100., 101., 102., 103.]}, index=dates)
    request = dict(candidate=protocol.candidates[0], training={"SPY": data.iloc[:2]},
                   validation={"SPY": data.iloc[2:]}, cost_bps=7.)
    return runner, calls, recorded, request


def test_duplicate_independent_windows_share_work_but_keep_every_trial_record():
    runner, calls, recorded, request = _cache_probe()
    first = runner._evaluate(stage="inner_selection", fold_key="outer-1/inner-1", **request)
    first["metrics"]["excess_sharpe"] = 999.
    second = runner._evaluate(stage="inner_selection", fold_key="outer-2/inner-1", **request)
    final = runner._evaluate(stage="final_selection", fold_key="final-1", **request)
    assert len(calls) == 1
    assert [item["fold_key"] for item in recorded] == ["outer-1/inner-1", "outer-2/inner-1", "final-1"]
    assert second["metrics"]["excess_sharpe"] == final["metrics"]["excess_sharpe"] == .2


def test_independent_cache_binds_future_rows_parameters_cost_and_metadata():
    runner, calls, _, request = _cache_probe()
    def evaluate():
        return runner._evaluate(stage="inner_selection", fold_key="same-window", **request)
    evaluate()
    evaluate()
    assert len(calls) == 1
    request["validation"]["SPY"] = request["validation"]["SPY"].copy()
    request["validation"]["SPY"].iloc[-1, 0] += 10.
    evaluate()
    request["candidate"] = replace(request["candidate"], top_n=4)  # Same label, changed economics.
    evaluate()
    request["cost_bps"] = 20.
    evaluate()
    request["validation"]["SPY"].attrs["security_metadata"] = {"evidence": "changed"}
    evaluate()
    assert len(calls) == 5


def test_unserializable_data_does_not_enable_partial_cache_identity():
    runner, calls, recorded, request = _cache_probe()
    request["validation"]["SPY"].attrs["unhashable_evidence"] = lambda: None
    for number in range(2):
        runner._evaluate(stage="inner_selection", fold_key=str(number), **request)
    assert len(calls) == len(recorded) == 2


def test_policy_must_be_approved_and_new_protocol_names_do_not_erase_attempts():
    from sqlalchemy import create_engine
    from storage.db import create_all
    from storage.repositories.governance import GovernanceRepository
    from storage.schema import universe_versions, dataset_snapshots, strategy_versions
    from research.policy import policy_definition
    from research.runtime import protocol_hash
    engine = create_engine("sqlite:///:memory:")
    create_all(engine)
    repo = GovernanceRepository(engine=engine)
    protocol = build_protocol(protocol_version="policy-probe", code_commit=capture_code_identity()["code_commit"],
        dataset_snapshot_id=1, universe_version="UV-001").to_dict()
    repo.create_research_policy(policy_version="P1", research_family="core_momentum_rotation", policy=policy_definition(protocol))
    with pytest.raises(ValueError, match="prior human approval"):
        repo.bind_research_policy(protocol, "P1")
    repo.approve_research_policy("P1", approved_by="reviewer")
    protocol = repo.bind_research_policy(protocol, "P1")
    changed = {**protocol, "thresholds": {**protocol["thresholds"], "minimum_positive_outer_window_rate": .01}}
    with pytest.raises(ValueError, match="differs"):
        repo.bind_research_policy(changed, "P1")
    with engine.begin() as conn:
        conn.execute(universe_versions.insert().values(version="UV-001", effective_date="2000-01-01",
            status="approved", seed_tickers_json=["SPY", "BIL"], rules_json={}))
        conn.execute(dataset_snapshots.insert().values(id=1, as_of="2020-01-01", end_date="2019-12-31",
            primary_source="test", content_hash="f"*64, status="TRUSTED", quality_json={}))
        for name in ("SV-A", "SV-B"):
            conn.execute(strategy_versions.insert().values(version=name, universe_version="UV-001", dataset_snapshot_id=1,
                protocol_json=protocol, research_policy_version="P1", status="draft"))
    first = repo.start_admission(strategy_version="SV-A", methodology="nested_expanding_v3", protocol_hash=protocol_hash(protocol))
    assert repo.start_admission(strategy_version="SV-A", methodology="nested_expanding_v3") == first
    repo.finish_admission(first, status="failed", results={"error": "interrupted"})
    second = repo.start_admission(strategy_version="SV-B", methodology="nested_expanding_v3", resumed_from_run_id=first)
    assert second != first
    assert [row["status"] for row in repo.research_attempt_history("core_momentum_rotation")] == ["failed", "running"]
    assert repo.research_attempt_history("core_momentum_rotation")[-1]["resumed_from_run_id"] == first
    with pytest.raises(ValueError, match="methodology"):
        repo.start_admission(strategy_version="SV-B", methodology="unverified-method")
    with pytest.raises(ValueError, match="evidence role"):
        repo.finish_admission(second, status="failed", results={"evidence_role": "hidden"})
    with pytest.raises(ValueError, match="cannot be renamed"):
        repo.create_research_policy(policy_version="RENAMED", research_family="new-clean-family", policy=policy_definition(protocol))
