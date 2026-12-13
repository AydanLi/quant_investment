"""Regression checks for historical admission and independent research evidence."""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from backtest.engine import Backtester
from config.settings import Config
from data.calendar import NyseCalendar
from data.economic_view import build_economic_view
from data.models import DataQualityStatus, ProviderPayload
from data.quality import assess_economic_market_data_quality, build_input_contract, input_contract_hash
from data.usage import require_execution_scope
from research.admission_service import _elapsed_outer_years
from research.core_evaluator import dataset_evidence_role, evaluate_config_path, path_metrics
from research.nested_walk_forward import build_nested_folds, historical_admission_gates
from research.risk_admission import run_risk_admission
from scripts import run_core_admission as core, validate_dynamic_factor_model as factor
from storage.db import create_all, create_db_engine
from storage.repositories.trusted_data import TrustedMarketDataRepository
from storage.schema import dataset_snapshot_bars, dataset_snapshots
from tests.test_backtest_no_lookahead_v3 import _Neutral, _Risk
from tests.test_economic_view import bars
from tests.test_remediation_research import _risk_fixture


def _economic_snapshot(engine, *, secondary_close=100., purpose="FORMAL_DATA", secondary_purpose=None):
    # QQQ as benchmark ensures an accidental Config() default cannot load this fixture.
    cfg = Config(universe=["QQQ"], benchmark="QQQ", start_date="2016-09-16")
    contract = build_input_contract(cfg, purpose=purpose, economic_profile={"version": "economic_view_v1"})

    def payload(source, close):
        return ProviderPayload(
            {"QQQ": bars([100., 100., close]), "^VIX": bars([20., 20., 20.])},
            (), {ticker: {"source": source} for ticker in ("QQQ", "^VIX")}, source,
        )

    primary = payload("tiingo", 100.)
    secondary = payload("yahoo", secondary_close)
    if secondary_purpose:
        secondary.metadata["QQQ"]["purpose"] = secondary_purpose
    as_of = "2016-09-20T21:00:00-04:00"
    view = build_economic_view({"primary": primary, "secondary": secondary}, (), known_at=as_of)
    report = assess_economic_market_data_quality(
        view, required_tickers=contract["required_tickers"], config=cfg,
        as_of=pd.Timestamp(as_of), input_contract=contract,
    )
    repo = TrustedMarketDataRepository(engine=engine)
    snapshot_id = repo.create_snapshot(
        report, as_of=as_of, start_date=cfg.start_date, end_date="2016-09-20",
        bars=primary.bars, actions=(), primary_metadata=primary.metadata,
        source_by_ticker={ticker: primary.source for ticker in primary.bars},
        secondary_payload=secondary, input_contract=contract, economic_binding=view.binding,
    )
    return snapshot_id, report, contract


@pytest.fixture
def engine(monkeypatch):
    database = create_db_engine("sqlite:///:memory:")
    create_all(database)
    for module in (core, factor):
        monkeypatch.setattr(module, "create_db_engine", lambda _: database)
    try:
        yield database
    finally:
        database.dispose()


def _load_factor(snapshot_id):
    return factor.load_snapshot_market_data(database=":memory:", snapshot_id=snapshot_id,
                                            require_actionable=True)[1]


def _load_core(snapshot_id):
    return core.load_immutable_snapshot(":memory:", snapshot_id)


def test_secondary_restriction_prevents_all_readiness_stages(engine):
    from scripts.check_readiness import snapshot_decision_statistics, stage_readiness

    snapshot_id, quality, _ = _economic_snapshot(engine, secondary_purpose="EXPLORATORY_UNIVERSE")
    stats = snapshot_decision_statistics(TrustedMarketDataRepository(engine=engine), snapshot_id, quality)
    stages = stage_readiness({"snapshots": [{**stats, "status": "TRUSTED", "statistics_state": "VERIFIED"}]}, [])
    assert stats["evidence_role"] == "EXPLORATORY_UNVERIFIED"
    assert all("VERIFIED_UNIVERSE_DATA_REQUIRED" in stage["blockers"] for stage in stages.values())


@pytest.mark.parametrize("load", [_load_core, _load_factor])
def test_contract_bound_snapshot_reconstructs_the_original_benchmark_and_role(engine, load):
    snapshot_id, report, _ = _economic_snapshot(engine)
    assert report.status == DataQualityStatus.TRUSTED
    frames = load(snapshot_id)
    assert set(frames) == {"QQQ", "^VIX"}
    assert frames["QQQ"]["Signal Total Return Close"].tolist() == [100., 100., 100.]
    assert dataset_evidence_role(frames) == "IMMUTABLE_PROVIDER_HISTORY"


@pytest.mark.parametrize("load", [_load_core, _load_factor])
@pytest.mark.parametrize("damage", ["contract", "rehashed", "binding", "missing"])
def test_damaged_binding_or_contract_never_falls_back_to_defaults(engine, load, damage):
    snapshot_id, _, contract = _economic_snapshot(engine)
    if damage in {"contract", "rehashed"}:
        contract["configuration"]["top_n"] = 5
        values = {"input_contract_json": contract}
        if damage == "rehashed":
            values["input_contract_hash"] = input_contract_hash(contract)
    elif damage == "missing":
        values = {"input_contract_json": None, "input_contract_hash": None}
    else:
        values = {"economic_evidence_json": None, "economic_evidence_hash": None}
    with engine.begin() as connection:
        connection.execute(dataset_snapshots.update().where(
            dataset_snapshots.c.id == snapshot_id).values(**values))
    with pytest.raises(ValueError, match="contract|binding|economic"):
        load(snapshot_id)


@pytest.mark.parametrize("load", [_load_core, _load_factor])
def test_bound_snapshot_loader_rejects_changed_raw_prices(engine, load):
    snapshot_id, _, _ = _economic_snapshot(engine)
    with engine.begin() as connection:
        connection.execute(dataset_snapshot_bars.update().where(
            dataset_snapshot_bars.c.snapshot_id == snapshot_id).values(open=999.))
    with pytest.raises(ValueError, match="raw content hash"):
        load(snapshot_id)


def test_restated_contract_is_only_admissible_as_historical_evidence(engine):
    snapshot_id, _, _ = _economic_snapshot(engine, purpose="RESTATED_RESEARCH")
    frames = _load_core(snapshot_id)
    assert dataset_evidence_role(frames) == "RESTATED_RESEARCH"
    with pytest.raises(ValueError, match="research-only"):
        require_execution_scope(frames["QQQ"].attrs)


def test_current_warning_is_diagnostic_only_and_cannot_be_reused_for_formal_research(engine):
    snapshot_id, report, _ = _economic_snapshot(engine, secondary_close=100.1)
    assert report.status == DataQualityStatus.WARNING and report.stale_sessions == 0
    assert not report.actionable
    for load in (_load_core, _load_factor):
        with pytest.raises(ValueError, match="WARNING|not actionable"):
            load(snapshot_id)
    _, frames = factor.load_snapshot_market_data(database=":memory:", snapshot_id=snapshot_id,
                                                require_actionable=False)
    assert frames["QQQ"].attrs["quality_status"] == "WARNING"
    assert frames["QQQ"].attrs["evidence_role"] == "DIAGNOSTIC_WARNING"
    assert dataset_evidence_role(frames) == "DIAGNOSTIC_WARNING"
    with pytest.raises(ValueError, match="WARNING|diagnostic"):
        require_execution_scope(frames["QQQ"].attrs)


@pytest.mark.parametrize("metadata, expected", [
    ({"economic_view": {"evidence_mode": "RESTATED_RESEARCH"}}, "RESTATED_RESEARCH"),
    ({"purpose": "RESTATED_RESEARCH"}, "RESTATED_RESEARCH"),
    ({"evidence_role": "RESTATED_RESEARCH"}, "RESTATED_RESEARCH"),
    ({"purpose": "LEGACY_UNBOUND_REASSESSMENT"}, "LEGACY_UNBOUND_REASSESSMENT"),
    ({"purpose": "EXPLORATORY_UNIVERSE"}, "EXPLORATORY_UNVERIFIED"),
])
def test_non_independent_evidence_never_reads_a_holdout_or_evaluates_a_trial(metadata, expected):
    parent, data, protocol = _risk_fixture()
    data["SPY"].attrs["security_metadata"] = metadata
    assert dataset_evidence_role(data) == expected
    with pytest.raises(ValueError):
        require_execution_scope(data["SPY"].attrs)

    def forbidden(*args, **kwargs):
        pytest.fail("Non-independent evidence attempted evaluation.")

    result = run_risk_admission(parent, data, protocol, strategy_version="CHILD",
                                evaluator=forbidden, trial_callback=forbidden)
    assert result["data_evidence_role"] == expected
    assert result["status"] == "RESEARCH_ONLY"
    assert result["trials"] == [] and not result["admitted"]


def test_clean_validation_metadata_cannot_overwrite_training_restatement():
    dates = NyseCalendar().sessions("2022-01-03", "2024-01-03")
    training, validation = {}, {}
    for ticker, value in (("SPY", 100.), ("BIL", 90.), ("^VIX", 20.)):
        series = pd.DataFrame({"Open": value, "Close": value, "Volume": 1e6}, index=dates)
        series.attrs["corporate_actions"] = ()
        training[ticker], validation[ticker] = series.iloc[:-2].copy(), series.iloc[-2:].copy()
        validation[ticker].attrs["security_metadata"] = {"source": "fixture"}
    training["SPY"].attrs["security_metadata"] = {"economic_view": {"evidence_mode": "RESTATED_RESEARCH"}}
    path = evaluate_config_path(Config(universe=["SPY", "BIL"]), training, validation)
    assert path["portfolio"].attrs["evidence_role"] == "RESTATED_RESEARCH"


def test_gap_recovery_does_not_hide_intraday_stop_or_reset_high_water():
    class Strategy:
        def target_weights(self, *args):
            return {"SPY": .33, "QQQ": .33, "IWM": .34}

    index = NyseCalendar().sessions("2022-11-01", "2024-01-09")
    prices = pd.DataFrame(100., columns=["SPY", "QQQ", "IWM", "BIL"], index=index)
    opens = prices.copy()
    opens.loc["2024-01-03", ["SPY", "QQQ", "IWM"]] = 77.
    cfg = Config(universe=list(prices), trading_cost_bps=7., slippage_bps=0.)
    result = Backtester(
        config=cfg, prices=prices, returns=prices.pct_change(fill_method=None), features={},
        regime_detector=_Neutral(), strategy=Strategy(), risk_engine=_Risk(),
        execution_prices=opens, raw_close_prices=prices, median_dollar_volume=prices * 1.e7,
        trade_start="2024-01-02",
    ).run()["portfolio"]
    result["benchmark_return"] = 0.
    assert result.loc["2024-01-03", "drawdown"] > -.01
    assert result.loc["2024-01-03", "high_water"] == result.loc["2024-01-02", "high_water"]
    metrics = path_metrics(result, cfg)
    assert metrics.stop_count == 1
    assert metrics.maximum_stop_overshoot == pytest.approx(.079430006)


def _halted_path():
    return pd.DataFrame({
        "daily_return": [-.15, -.03], "benchmark_return": [0., 0.], "w_SPY": [.35, 0.],
        "open_drawdown": [-.17, -.19], "drawdown": [-.15, -.1755],
        "stop_triggered": [True, False], "risk_status": ["DRAWDOWN_HALTED"] * 2,
    }, index=pd.to_datetime(["2024-12-31", "2025-01-02"]))


def test_carried_stop_does_not_count_twice_and_retains_new_worst_valuation():
    path = _halted_path()
    first = path_metrics(path.iloc[:1], Config())
    second = path_metrics(path.iloc[1:], Config())
    assert first.stop_count == 1 and first.maximum_stop_overshoot == pytest.approx(.02)
    assert second.stop_count == 0 and second.maximum_stop_overshoot == pytest.approx(.04)
    assert path_metrics(path, Config()).maximum_stop_overshoot == pytest.approx(.04)
    path["close_drawdown"] = [-.15, -.21]
    path.loc[path.index[-1], "drawdown"] = 0.  # re-entry reset after the official close
    assert path_metrics(path, Config()).maximum_stop_overshoot == pytest.approx(.06)


@pytest.mark.parametrize("column", ["open_drawdown", "drawdown"])
@pytest.mark.parametrize("damage", [None, np.inf, -np.inf, np.nan])
def test_missing_or_nonfinite_drawdown_refuses_evaluation(column, damage):
    path = _halted_path()
    if damage is None:
        path.pop(column)
    else:
        path.loc[path.index[-1], column] = damage
    with pytest.raises(ValueError, match="drawdown|valuation"):
        path_metrics(path, Config())


def test_partial_nyse_year_and_interior_holes_cannot_be_counted_as_complete_folds():
    sessions = NyseCalendar().sessions("2020-01-01", "2025-12-31")
    with pytest.raises(ValueError, match="No complete outer"):
        build_nested_folds(sessions[:-3], research_start="2020-01-01")
    for bad in (sessions[1:], sessions.delete(-10), sessions.delete(100)):
        with pytest.raises(ValueError, match="session|cover"):
            build_nested_folds(bad, research_start="2020-01-01")
    complete = build_nested_folds(sessions, research_start="2020-01-01")
    assert len(complete) == 1
    assert complete[0].outer.validation_end == pd.Timestamp("2025-12-31")


def test_annual_stop_allowance_uses_full_protocol_months_including_holiday_boundaries():
    from dataclasses import asdict
    from tests.test_core_admission_cli import _metric, _protocol

    protocol = _protocol()
    sessions = NyseCalendar().sessions("2015-01-01", "2024-12-31")
    folds = build_nested_folds(sessions, research_start="2015-01-01")
    results = [
        {"fold": asdict(fold.outer), "cost_scenarios": {"7.0": _metric(), "20.0": _metric()}}
        for fold in folds
    ]
    results[0]["cost_scenarios"]["7.0"].update(stop_count=1, maximum_stop_overshoot=.17 - .15)

    def gates():
        return historical_admission_gates(
            results, protocol, aggregate_net_return=.3, aggregate_bil_return=.1,
            neighbor_pass_rate=.8, start_date_pass_rate=1., elapsed_years=_elapsed_outer_years(results),
            replacement_excess_sharpe_improvement=.1, replacement_drawdown_improvement=.1,
        )

    assert _elapsed_outer_years(results) == 5.
    assert gates()["stop_frequency"] and gates()["stop_overshoot"]
    results[1]["cost_scenarios"]["7.0"].update(stop_count=1, maximum_stop_overshoot=.020001)
    assert not gates()["stop_frequency"] and not gates()["stop_overshoot"]
