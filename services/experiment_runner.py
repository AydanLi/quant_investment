"""One trusted-data experiment path shared by the CLI and dashboard."""
from __future__ import annotations

from dataclasses import dataclass

import pandas as pd
from sqlalchemy.engine import make_url

from backtest.engine import Backtester
from config.settings import Config
from data.features import FeatureEngineer
from data.providers import FredRiskFreeProvider, ProviderError
from data.trusted_loader import TrustedMarketDataLoader
from report.benchmarks import build_benchmark_returns
from report.reporter import ReportGenerator
from research.runtime import assert_runtime_matches
from risk.engine import RiskEngine
from services.signal_service import SignalService
from storage.store import ResearchStore
from strategy.momentum_rotation import MomentumRotationStrategy
from strategy.regime import RegimeDetector


@dataclass(frozen=True)
class ExperimentResult:
    run_id: int
    summary: pd.Series
    portfolio: pd.DataFrame
    orders: pd.DataFrame
    benchmark_prices: pd.Series


def run_and_save_experiment(
    config: Config, scenario_name: str, *, store: ResearchStore,
    loader: TrustedMarketDataLoader | None = None,
) -> ExperimentResult:
    """Calculate and atomically save a run without owning the caller's store.

    Schema preparation is the caller's responsibility. Frozen economics are
    checked before any provider request; market and signal inputs use one loader.
    """
    config.validate_risk_constraints()
    if not scenario_name.strip() or len(scenario_name.strip()) > 200:
        raise ValueError("Scenario name must contain between 1 and 200 characters.")
    if store.engine.url != make_url(config.db_url):
        raise ValueError("Experiment store must match config.db_url.")
    if config.strategy_version != "UNFROZEN":
        manifest = store.governance.load_frozen_runtime(config.strategy_version)
        # Loading the manifest above verifies source/dependency identity. This
        # additional check binds every economic field, including hidden controls.
        assert_runtime_matches(config, manifest, verify_code=False)
    if loader is None:
        loader = TrustedMarketDataLoader(config, repository=store.trusted_market_data)
    repository = getattr(loader, "repository", None)
    if repository is not None and repository.engine.url != store.engine.url:
        raise ValueError("Experiment loader repository must match the caller's store.")
    loader_config = getattr(loader, "config", None)
    if loader_config is not None:
        from data.quality import assert_config_matches_contract, build_input_contract
        assert_config_matches_contract(config, build_input_contract(loader_config))
    data = loader.load()
    engineer = FeatureEngineer(data, config)
    prices = engineer.make_price_frame()
    returns = engineer.make_returns_frame(prices)
    results = Backtester(
        config=config, prices=prices, returns=returns,
        features=engineer.compute_features(prices, returns),
        regime_detector=RegimeDetector(config), strategy=MomentumRotationStrategy(config),
        risk_engine=RiskEngine(config), execution_prices=engineer.make_open_frame().reindex(prices.index),
        raw_close_prices=engineer.make_raw_close_frame().reindex(prices.index),
        corporate_actions=engineer.corporate_actions(),
        median_dollar_volume=engineer.make_median_dollar_volume_frame().reindex(prices.index),
    ).run()
    portfolio, orders = results["portfolio"], results["orders"]
    try:
        risk_free = FredRiskFreeProvider().fetch_daily_returns(config.start_date, config.end_date)
    except ProviderError:
        risk_free = None
    summary = ReportGenerator(config).summarize(
        portfolio, risk_free_returns=risk_free, risk_free_source="FRED DGS3MO",
        benchmark_returns=build_benchmark_returns(prices), orders=orders, asset_returns=returns,
    )
    # TrustedMarketDataLoader's second load is an in-memory snapshot read. A
    # second loader/provider fetch would break provenance at revision boundaries.
    latest_signal = SignalService(config, loader=loader).generate_latest_allocation()
    run_id = store.save_full_run(
        scenario_name=scenario_name.strip(), config=config, summary=summary,
        portfolio=portfolio, order_df=orders, latest_signal=latest_signal,
        dataset_snapshot_id=loader.dataset_snapshot_id,
        universe_version=config.universe_version, strategy_version=config.strategy_version,
    )
    return ExperimentResult(run_id, summary, portfolio, orders, prices[config.benchmark])
