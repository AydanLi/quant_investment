from dataclasses import replace
from types import SimpleNamespace

import pandas as pd
import pytest
from sqlalchemy import func, select
from sqlalchemy.engine import make_url

from config.settings import Config
from data.calendar import NyseCalendar
from storage.db import create_all, create_db_engine
from storage.schema import experiment_runs, portfolio_daily
from storage.store import ResearchStore


def _experiment_fixture(tmp_path, monkeypatch, runner):
    url = f"sqlite:///{(tmp_path / 'selected-experiments.db').as_posix()}"
    engine = create_db_engine(url)
    create_all(engine)
    store = ResearchStore(engine=engine)
    config = Config(universe=["SPY", "BIL"], start_date="2024-01-01", end_date="2024-03-01", db_url=url)
    dates = NyseCalendar().sessions("2019-01-02", config.end_date)
    data = {}
    for ticker, daily_move in (("SPY", .0002), ("BIL", .00001), ("^VIX", 0.)):
        close = pd.Series(100. * (1. + daily_move) ** pd.RangeIndex(len(dates)), index=dates)
        frame = pd.DataFrame({"Open": close, "High": close * 1.01, "Low": close * .99,
                              "Close": close, "Adjusted Close": close, "Volume": 1e7}, index=dates)
        frame.attrs["corporate_actions"] = ()
        data[ticker] = frame
    loader_calls = []
    loader = SimpleNamespace(repository=store.trusted_market_data, dataset_snapshot_id=None,
                             load=lambda: loader_calls.append("load") or data)

    class DiagnosticSignal:
        def __init__(self, current_config, *, loader):
            assert current_config is config
            assert loader is fixture_loader

        def generate_latest_allocation(self):
            return {"date": config.end_date, "regime": "neutral", "weights": {"CASH_USD": 1.}}

    fixture_loader = loader
    monkeypatch.setattr(runner, "SignalService", DiagnosticSignal)
    monkeypatch.setattr(runner, "FredRiskFreeProvider", lambda: SimpleNamespace(
        fetch_daily_returns=lambda *args: pd.Series(0., index=dates)))
    monkeypatch.setattr(store, "close", lambda: pytest.fail("Caller-owned store was closed."))
    monkeypatch.setattr(store, "init_db", lambda: pytest.fail("Experiment runner must not create or migrate schema."))
    return config, store, loader, loader_calls


def test_shared_experiment_loads_once_and_saves_to_the_caller_selected_database(tmp_path, monkeypatch):
    from services import experiment_runner as runner
    config, store, loader, calls = _experiment_fixture(tmp_path, monkeypatch, runner)
    result = runner.run_and_save_experiment(config, "selected-database", store=store, loader=loader)
    assert calls == ["load"]
    saved = store.experiments.get_run(result.run_id)
    assert saved["scenario_name"] == "selected-database"
    assert result.summary["End Equity"] == pytest.approx(result.portfolio["equity"].iloc[-1])
    assert result.benchmark_prices.name == "SPY"
    assert not result.orders.empty
    assert len(store.get_run_portfolio(result.run_id)) == len(result.portfolio)


def test_shared_experiment_uses_atomic_full_run_save(tmp_path, monkeypatch):
    from services import experiment_runner as runner
    config, store, loader, _ = _experiment_fixture(tmp_path, monkeypatch, runner)

    def fail_to_save_orders(*args, **kwargs):
        raise RuntimeError("fixture order persistence failure")

    monkeypatch.setattr(store.orders, "save", fail_to_save_orders)
    with pytest.raises(RuntimeError, match="fixture order persistence failure"):
        runner.run_and_save_experiment(config, "atomic", store=store, loader=loader)
    with store.engine.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(experiment_runs)) == 0
        assert connection.scalar(select(func.count()).select_from(portfolio_daily)) == 0


def test_shared_experiment_rejects_frozen_parameter_changes_before_loading(tmp_path, monkeypatch):
    from services import experiment_runner as runner
    from research.runtime import build_runtime_manifest
    config, store, loader, calls = _experiment_fixture(tmp_path, monkeypatch, runner)
    config = replace(config, strategy_version="SV-FROZEN")
    manifest = build_runtime_manifest(config, code_identity={"fixture": True},
                                      research_cutoff="2023-12-31", dataset_snapshot_id=1)
    monkeypatch.setattr(store.governance, "load_frozen_runtime", lambda version: manifest)
    with pytest.raises(ValueError, match="trading_cost_bps"):
        runner.run_and_save_experiment(replace(config, trading_cost_bps=0.),
                                       "changed-frozen", store=store, loader=loader)
    assert calls == []
    assert store.get_experiment_runs().empty


def test_shared_experiment_rejects_a_different_store_before_loading(tmp_path, monkeypatch):
    from services import experiment_runner as runner
    config, store, loader, calls = _experiment_fixture(tmp_path, monkeypatch, runner)
    with pytest.raises(ValueError, match="config.db_url"):
        runner.run_and_save_experiment(replace(config, db_url="sqlite:///:memory:"),
                                       "wrong-database", store=store, loader=loader)
    assert calls == []


def test_shared_experiment_rejects_a_loader_with_different_economic_inputs(tmp_path, monkeypatch):
    from services import experiment_runner as runner
    config, store, loader, calls = _experiment_fixture(tmp_path, monkeypatch, runner)
    loader.config = replace(config, universe=["QQQ", "BIL"])
    with pytest.raises(ValueError, match="contract"):
        runner.run_and_save_experiment(config, "different-inputs", store=store, loader=loader)
    assert calls == []


def test_frozen_code_identity_failure_is_propagated_before_loading(tmp_path, monkeypatch):
    from services import experiment_runner as runner
    config, store, loader, calls = _experiment_fixture(tmp_path, monkeypatch, runner)

    def invalid_frozen_identity(version, *, verify_code=True):
        assert verify_code is True
        raise ValueError("fixture code identity mismatch")

    monkeypatch.setattr(store.governance, "load_frozen_runtime", invalid_frozen_identity)
    with pytest.raises(ValueError, match="code identity mismatch"):
        runner.run_and_save_experiment(replace(config, strategy_version="SV-FROZEN"),
                                       "wrong-code", store=store, loader=loader)
    assert calls == []


def test_shared_experiment_passes_the_injected_repository_to_default_loader(tmp_path, monkeypatch):
    from services import experiment_runner as runner
    config, store, loader, calls = _experiment_fixture(tmp_path, monkeypatch, runner)
    constructed = []

    def create_loader(current_config, *, repository):
        assert current_config is config
        assert repository is store.trusted_market_data
        constructed.append(repository)
        return loader

    monkeypatch.setattr(runner, "TrustedMarketDataLoader", create_loader)
    result = runner.run_and_save_experiment(config, "injected-repository", store=store)
    assert result.run_id > 0
    assert constructed == [store.trusted_market_data]
    assert calls == ["load"]


def test_cli_uses_the_shared_runner_and_preserves_report_output(tmp_path, monkeypatch, capsys):
    import main_with_db as cli
    config = Config(db_url=f"sqlite:///{(tmp_path / 'cli-selected.db').as_posix()}")
    operations = []
    store = SimpleNamespace(engine=SimpleNamespace(url=make_url(config.db_url)),
                            init_db=lambda: operations.append("schema"),
                            close=lambda: operations.append("close"))

    def selected_store(*, db_url):
        assert db_url == config.db_url
        operations.append("store")
        return store

    portfolio = pd.DataFrame({"equity": [10_001.]}, index=pd.to_datetime(["2024-01-02"]))
    orders = pd.DataFrame({"ticker": ["SPY"], "side": ["BUY"], "quantity": [1.]})

    def shared_runner(current_config, scenario_name, *, store):
        assert current_config is config
        assert scenario_name == "cli-scenario"
        operations.append("run")
        return SimpleNamespace(run_id=17, summary=pd.Series({"End Equity": 10_001.}),
                               portfolio=portfolio, orders=orders,
                               benchmark_prices=pd.Series([100.], index=portfolio.index))

    monkeypatch.setattr(cli, "ResearchStore", selected_store)
    monkeypatch.setattr(cli, "run_and_save_experiment", shared_runner, raising=False)
    monkeypatch.setattr(cli, "ReportGenerator", lambda config: SimpleNamespace(
        print_latest_signal=lambda frame: operations.append("diagnostic"),
        plot=lambda frame, prices: operations.append("plot")))
    cli.run_backtest_and_save(config, scenario_name="cli-scenario")
    output = capsys.readouterr().out
    assert "run_id=17" in output and "Recent orders" in output and "End Equity" in output
    assert operations == ["store", "schema", "run", "diagnostic", "plot", "close"]


def test_dashboard_returns_the_shared_runner_id_in_the_selected_store(tmp_path, monkeypatch):
    import streamlit_dashboard_db_v1_1_save_experiment as dashboard
    db_url = f"sqlite:///{(tmp_path / 'dashboard-selected.db').as_posix()}"
    original_config = Config
    monkeypatch.setattr(dashboard, "Config", lambda **kwargs: original_config(db_url=db_url, **kwargs))
    stores = []
    store = SimpleNamespace(init_db=lambda: None, close=lambda: stores.append("closed"))

    def selected_store(*, db_url):
        assert db_url.endswith("dashboard-selected.db")
        stores.append(store)
        return store

    def shared_runner(config, scenario_name, *, store):
        assert config.db_url == db_url
        assert scenario_name == "dashboard-scenario"
        assert stores == [store]
        return SimpleNamespace(run_id=23)

    monkeypatch.setattr(dashboard, "ResearchStore", selected_store)
    monkeypatch.setattr(dashboard, "run_and_save_experiment", shared_runner, raising=False)

    def forbid_separate_pipeline(*args, **kwargs):
        pytest.fail("Dashboard bypassed the common experiment runner.")

    monkeypatch.setattr(dashboard, "TrustedMarketDataLoader", forbid_separate_pipeline, raising=False)
    result = dashboard.execute_experiment_and_save(
        "dashboard-scenario", "2024-01-01", "M", 3, 0., .12, .35, .5,
        28., 22., 5., 2., "sample", 20, 1.5)
    assert result == 23
    assert stores == [store, "closed"]
