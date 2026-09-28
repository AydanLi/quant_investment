"""Fixed-parameter universe experiments, isolated from trading admission."""
from __future__ import annotations

from collections import Counter
from dataclasses import fields, replace
from typing import Callable, Mapping

import numpy as np
import pandas as pd

from backtest.engine import Backtester
from config.settings import Config
from config.universe import EligibilityRules
from data.calendar import NyseCalendar
from data.features import FeatureEngineer
from data.providers import FredRiskFreeProvider, ProviderError
from data.universe_exploration import ExplorationDataLoader
from data.universe_policy import eligibility_history
from report.benchmarks import build_benchmark_returns
from report.reporter import ReportGenerator
from research.runtime import assert_code_identity, canonical_hash, capture_code_identity
from risk.engine import RiskEngine
from storage.store import ResearchStore
from strategy.momentum_rotation import MomentumRotationStrategy
from strategy.regime import RegimeDetector


EVIDENCE_ROLE = "EXPLORATORY_UNVERIFIED"
COMPARISON_MODEL = "fixed_universe_comparison_v1"
BENCHMARK_NAMES = ("BIL", "SPY", "60/40 SPY/IEF")
DELTA_METRICS = ("Total Return", "CAGR", "Annual Vol", "Sharpe", "Sortino", "Max Drawdown", "Avg Turnover")


def _draft_value(draft: Mapping, name: str):
    """Repositories expose JSON columns; snapshots may use their plain names."""
    if name in draft:
        return draft[name]
    return draft[name + "_json"]


def _date(value: str, name: str) -> pd.Timestamp:
    timestamp = pd.Timestamp(value)
    if pd.isna(timestamp) or timestamp.tzinfo is not None or timestamp != timestamp.normalize():
        raise ValueError(f"{name} must be a timezone-free calendar date.")
    return timestamp


def _plain(value):
    """Diagnostics must survive strict JSON storage, including missing metrics."""
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_plain(item) for item in value]
    if isinstance(value, pd.Timestamp):
        return value.isoformat()
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, float) and not np.isfinite(value):
        return None
    return value


def _base_config(draft: Mapping) -> Config:
    payload = dict(_draft_value(draft, "baseline_config"))
    if set(payload) != {item.name for item in fields(Config)}:
        raise ValueError("Universe comparison requires a complete baseline configuration snapshot.")
    payload["universe"] = list(payload["universe"])
    payload["cost_scenarios_bps"] = tuple(payload["cost_scenarios_bps"])
    # The saved original remains untouched. Both sides execute in research only.
    payload.update(strategy_version="UNFROZEN", historical_universe_integrity=False,
                   operating_mode="PERSONAL_RESEARCH", broker_connectivity_enabled=False,
                   live_order_submission_enabled=False)
    config = Config(**payload)
    config.validate_risk_constraints()
    return config


def _scenario_plan(baseline: list[str], candidate: list[str]) -> list[dict]:
    if not candidate or len(set(candidate)) != len(candidate):
        raise ValueError("Candidate universe must be nonempty and contain no duplicate tickers.")
    scenarios = [
        {"scenario_id": "BASELINE", "kind": "BASELINE", "tickers": list(baseline)},
        {"scenario_id": "FULL_CANDIDATE", "kind": "FULL_CANDIDATE", "tickers": list(candidate)},
    ]
    for ticker in candidate:
        if ticker not in baseline:
            scenarios.append({"scenario_id": f"ADD_ONE:{ticker}", "kind": "ADD_ONE",
                              "ticker": ticker, "tickers": [*baseline, ticker]})
    for ticker in baseline:
        if ticker not in candidate:
            scenarios.append({"scenario_id": f"REMOVE_ONE:{ticker}", "kind": "REMOVE_ONE",
                              "ticker": ticker, "tickers": [item for item in baseline if item != ticker]})
    return scenarios


class UniverseComparisonService:
    def __init__(self, store: ResearchStore, *, loader_factory=ExplorationDataLoader):
        self.store = store
        self.repository = store.universe_lab
        self.loader_factory = loader_factory
        self.calendar = NyseCalendar()

    def prepare(self, draft_id: int, revision: int, *, trade_start: str,
                trade_end: str | None = None, warmup_start: str | None = None) -> dict:
        draft = self.repository.get_draft(draft_id)
        if draft is None:
            raise ValueError(f"Unknown simulation draft {draft_id}.")
        if int(draft["revision"]) != revision:
            raise ValueError("Draft revision changed; reload before preparing a comparison.")
        config = _base_config(draft)
        candidate = list(_draft_value(draft, "candidate_tickers"))
        scenarios = _scenario_plan(config.universe, candidate)
        requested_start = _date(trade_start, "trade_start")
        completed = self.calendar.latest_completed_session()
        requested_end = completed if trade_end is None else _date(trade_end, "trade_end")
        if requested_end > completed:
            raise ValueError("trade_end cannot exceed the latest completed NYSE session.")
        if requested_start > requested_end:
            raise ValueError("trade_start must not follow trade_end.")
        sessions = self.calendar.sessions(requested_start, requested_end)
        if sessions.empty:
            raise ValueError("The requested scoring window contains no NYSE sessions.")
        first, last = sessions[0], sessions[-1]
        # A legal preceding month-end signal can belong to the prior quarter.
        # Warm its eligibility freeze too; otherwise a January start silently
        # loses the December signal even for long-established ETFs.
        previous_session = self.calendar.previous_session(first)
        eligibility_anchor = (previous_session if config.rebalance_frequency == "M"
                              and self.calendar.is_month_end_session(previous_session) else first)
        quarter_start = eligibility_anchor.to_period("Q").start_time
        previous_quarter = self.calendar.previous_session(quarter_start)
        history = self.calendar.sessions(quarter_start - pd.DateOffset(years=5), previous_quarter)
        minimum_history = EligibilityRules().minimum_history_sessions
        required_warmup = history[-minimum_history]
        warmup = required_warmup if warmup_start is None else _date(warmup_start, "warmup_start")
        if warmup > required_warmup:
            raise ValueError("warmup_start must cover at least 756 NYSE sessions before the quarter boundary.")
        settings = {
            "requested_trade_start": str(requested_start.date()),
            "requested_trade_end": str(requested_end.date()),
            "trade_start": str(first.date()), "trade_end": str(last.date()),
            "warmup_start": str(warmup.date()), "observations": len(sessions),
            "eligibility_anchor_quarter": str(quarter_start.date()),
            "comparison_model": COMPARISON_MODEL, "initial_account": "CASH",
            "parameter_selection": "FIXED_BASELINE_NO_OPTIMIZATION",
        }
        union = list(dict.fromkeys(config.universe + candidate +
                     [config.benchmark, config.fear_gauge, config.cash_asset, "SPY", "IEF", "BIL"]))
        identity = {
            "code_identity": capture_code_identity(), "union_tickers": union,
            "draft_hash": canonical_hash({"baseline_config": _draft_value(draft, "baseline_config"),
                "candidate_tickers": candidate, "declarations": _draft_value(draft, "declarations")}),
            "economic_model_version": config.economic_model_version,
            "comparison_model": COMPARISON_MODEL, "evidence_role": EVIDENCE_ROLE,
            "admissible": False, "position_changes_authorized": False,
        }
        return self.repository.create_comparison(draft_id, revision, settings=settings,
                                                 scenarios=scenarios, identity=identity)

    def run(self, comparison_id: int, *, progress: Callable[[dict], None] | None = None) -> dict:
        comparison = self.repository.get_comparison(comparison_id)
        if comparison is None:
            raise ValueError(f"Unknown comparison {comparison_id}.")
        if comparison["status"] != "PENDING":
            raise ValueError("Only a PENDING comparison can run; create a new batch to repeat it.")
        assert_code_identity(comparison["identity_json"]["code_identity"])
        token = self.repository.claim_comparison(comparison_id)
        scenarios = comparison["scenarios_json"]
        settings = comparison["settings_json"]
        draft = comparison["draft_snapshot_json"]
        config = _base_config(draft)
        union = comparison["identity_json"]["union_tickers"]
        snapshot_config = replace(config, universe=list(union),
            universe_version=f"SIM-{comparison_id}", start_date=settings["warmup_start"],
            warmup_start_date=settings["warmup_start"], end_date=settings["trade_end"])
        try:
            dataset = self.loader_factory(snapshot_config,
                repository=self.store.trusted_market_data,
                approved_universe_version=config.universe_version
            ).load(declarations=_draft_value(draft, "declarations"))
            risk_free, rf_metadata = self._risk_free(settings)
            benchmarks = self._benchmarks({ticker: frame for ticker, frame in dataset.frames.items()
                if ticker not in dataset.blocked_tickers}, snapshot_config)
            metadata = {**dataset.metadata, "snapshot_hash": dataset.snapshot_hash,
                "issues": dataset.issues, "blocked_tickers": dataset.blocked_tickers,
                "risk_free": rf_metadata, "evidence_role": EVIDENCE_ROLE,
                "use_scope": "research_only", "admissible": False}
            self.repository.attach_dataset(comparison_id, token, dataset.snapshot_id, _plain(metadata))
        except Exception as exc:
            status = "BLOCKED" if isinstance(exc, (ValueError, ProviderError)) else "FAILED"
            for scenario in scenarios:
                self.repository.finish_scenario(comparison_id, token, scenario["scenario_id"],
                    status=status, error=f"{type(exc).__name__}: {exc}")
            return self.repository.finish_comparison(comparison_id, token, error=str(exc))

        baseline_summary = None
        for index, scenario in enumerate(scenarios):
            scenario_id = scenario["scenario_id"]
            scenario_config = replace(config, universe=list(scenario["tickers"]),
                universe_version=f"SIM-{comparison_id}", start_date=settings["trade_start"],
                warmup_start_date=settings["warmup_start"], end_date=settings["trade_end"])
            dependencies = set(scenario_config.universe) | {config.benchmark, config.fear_gauge}
            blocked = {ticker: reasons for ticker, reasons in dataset.blocked_tickers.items()
                       if ticker in dependencies}
            if blocked:
                status = "BLOCKED"
                self.repository.finish_scenario(comparison_id, token, scenario_id,
                    status=status, diagnostics={"blocked_tickers": blocked, "etfs": []},
                    error="Required tickers cannot be valued: " + ", ".join(sorted(blocked)))
            else:
                try:
                    payload, diagnostics = self._evaluate_scenario(scenario_config, dataset.frames,
                        settings=settings, risk_free=risk_free, benchmarks=benchmarks, union=union)
                    payload.update(scenario_name=f"Universe comparison {comparison_id}: {scenario_id}",
                        dataset_snapshot_id=dataset.snapshot_id, status="exploratory_only",
                        latest_signal={}, invalidated_reason="Universe simulation is never trading admission.")
                    diagnostics["issues"] = [issue for issue in dataset.issues
                        if not issue.get("ticker") or issue.get("ticker") in dependencies]
                    diagnostics["metric_deltas_vs_baseline"] = self._metric_deltas(payload["summary"], baseline_summary)
                    if scenario_id == "BASELINE":
                        baseline_summary = payload["summary"].copy()
                    self.repository.finish_scenario(comparison_id, token, scenario_id,
                        status="COMPLETE", run_payload=payload, diagnostics=_plain(diagnostics))
                    status = "COMPLETE"
                except Exception as exc:
                    status = "BLOCKED" if isinstance(exc, (ValueError, KeyError)) else "FAILED"
                    self.repository.finish_scenario(comparison_id, token, scenario_id,
                        status=status, error=f"{type(exc).__name__}: {exc}")
            if progress is not None:
                try:
                    progress({"comparison_id": comparison_id, "scenario_id": scenario_id,
                              "status": status, "completed": index + 1, "total": len(scenarios)})
                except Exception as exc:
                    return self.repository.finish_comparison(comparison_id, token,
                        error=f"Progress callback failed: {type(exc).__name__}: {exc}")
        return self.repository.finish_comparison(comparison_id, token)

    def _risk_free(self, settings: Mapping) -> tuple[pd.Series | None, dict]:
        sessions = self.calendar.sessions(settings["trade_start"], settings["trade_end"])
        try:
            values = FredRiskFreeProvider().fetch_daily_returns(settings["trade_start"], settings["trade_end"])
        except ProviderError as exc:
            return None, {"source": "FRED DGS3MO", "status": "MISSING", "coverage": 0., "error": str(exc)}
        if not values.index.is_unique:
            return None, {"source": "FRED DGS3MO", "status": "INVALID", "coverage": 0.,
                          "error": "Risk-free series contains duplicate dates."}
        aligned = pd.to_numeric(values.reindex(sessions), errors="coerce")
        valid = np.isfinite(aligned) & aligned.gt(-1.)
        aligned = aligned.where(valid)
        metadata = {"source": "FRED DGS3MO", "status": "COMPLETE" if valid.all() else "INCOMPLETE",
                    "coverage": float(valid.mean()), "returns": {
                        str(date.date()): _plain(value) for date, value in aligned.items()}}
        metadata["content_hash"] = canonical_hash(metadata["returns"])
        return aligned, metadata

    @staticmethod
    def _benchmarks(frames: Mapping[str, pd.DataFrame], config: Config) -> dict[str, pd.Series]:
        available = {ticker: frame.loc[config.start_date:config.end_date].copy()
                     for ticker, frame in frames.items() if ticker in {"SPY", "IEF", "BIL"} and not frame.empty}
        benchmarks = {}
        if available:
            benchmarks = build_benchmark_returns(FeatureEngineer(available, config).make_price_frame())
        # Missing reference instruments remain explicit incomplete benchmarks.
        return {name: benchmarks.get(name, pd.Series(dtype=float)) for name in BENCHMARK_NAMES}

    def _evaluate_scenario(self, config: Config, frames: Mapping[str, pd.DataFrame], *,
                           settings: Mapping, risk_free: pd.Series | None,
                           benchmarks: Mapping[str, pd.Series], union: list[str]) -> tuple[dict, dict]:
        required = set(config.universe) | {config.benchmark, config.fear_gauge}
        missing = sorted(required - set(frames))
        if missing:
            raise ValueError("Missing required historical frames: " + ", ".join(missing))
        data = {ticker: frame.loc[settings["warmup_start"]:settings["trade_end"]].copy()
                for ticker, frame in frames.items() if ticker in required}
        for ticker, frame in data.items():
            if not frame.index.is_unique or not frame.index.is_monotonic_increasing:
                raise ValueError(f"{ticker} history must have unique, increasing sessions.")
            if not {"Open", "Close", "Volume"}.issubset(frame.columns):
                raise ValueError(f"{ticker} requires raw Open, Close and Volume.")
            if ticker != config.fear_gauge and "corporate_actions" not in frame.attrs:
                raise ValueError(f"{ticker} requires an explicit corporate-action history.")
            for field in ("Open", "Close"):
                values = pd.to_numeric(frame[field], errors="coerce")
                if not np.isfinite(values).all() or values.le(0.).any():
                    raise ValueError(f"{ticker} raw {field} contains nonfinite or nonpositive observations.")
        engineer = FeatureEngineer(data, config)
        prices = engineer.make_price_frame()
        returns = engineer.make_returns_frame(prices)
        features = engineer.compute_features(prices, returns)
        strategy = MomentumRotationStrategy(config)
        results = Backtester(config=config, prices=prices, returns=returns, features=features,
            regime_detector=RegimeDetector(config), strategy=strategy, risk_engine=RiskEngine(config),
            execution_prices=engineer.make_open_frame().reindex(prices.index),
            raw_close_prices=engineer.make_raw_close_frame().reindex(prices.index),
            corporate_actions=engineer.corporate_actions(),
            median_dollar_volume=engineer.make_median_dollar_volume_frame().reindex(prices.index),
            trade_start=settings["trade_start"], trade_end=settings["trade_end"]).run()
        portfolio = results["portfolio"]
        expected = self.calendar.sessions(settings["trade_start"], settings["trade_end"])
        if not portfolio.index.equals(expected):
            raise ValueError("Backtest did not cover the complete fixed scoring window.")
        portfolio.attrs["evidence_role"] = EVIDENCE_ROLE
        summary = ReportGenerator(config).summarize(portfolio, risk_free_returns=risk_free,
            risk_free_source="FRED DGS3MO", benchmark_returns=dict(benchmarks),
            orders=results["orders"], asset_returns=returns)
        summary["Experiment Purpose"] = "UNIVERSE_SIMULATION"
        summary["Trading Admission"] = False
        diagnostics = self._diagnostics(config, data, prices, features, results, union)
        return {"config": config, "summary": summary, "portfolio": portfolio,
                "order_df": results["orders"]}, diagnostics

    @staticmethod
    def _metric_deltas(summary: pd.Series, baseline: pd.Series | None) -> dict:
        if baseline is None:
            return {}
        result = {}
        for metric in DELTA_METRICS:
            left, right = summary.get(metric), baseline.get(metric)
            if isinstance(left, (int, float)) and isinstance(right, (int, float)) and np.isfinite([left, right]).all():
                result[metric] = float(left - right)
            else:
                result[metric] = None
        return result

    def _diagnostics(self, config, data, prices, features, results, union) -> dict:
        portfolio, signals = results["portfolio"], results["signals"]
        signal_rows = {} if signals.empty else {
            pd.Timestamp(row["signal_date"]): row for row in signals.to_dict("records")}
        scheduled = set(self.calendar.rebalance_sessions(portfolio.index, config.rebalance_frequency))
        signal_dates = sorted(scheduled | set(signal_rows))
        strategy = MomentumRotationStrategy(config)
        scores = {date: strategy.score_assets(date, prices, features) for date in signal_dates}
        raw_weights = {date: strategy.raw_risk_weights(date, str(signal_rows[date]["regime"]), prices, features)
                       for date in signal_rows}
        etfs = []
        for ticker in dict.fromkeys([*union, config.synthetic_cash_asset]):
            if ticker == config.fear_gauge:
                continue
            weights = portfolio.get(f"w_{ticker}", pd.Series(0., index=portfolio.index))
            held = weights.abs().gt(1e-12)
            in_universe = ticker in config.universe
            reasons = Counter()
            selected = sum(float(row["weights"].get(ticker, 0.)) > 1e-12 for row in signal_rows.values())
            if not in_universe and ticker != config.synthetic_cash_asset:
                reasons["NOT_IN_SCENARIO"] = len(signal_dates)
            elif ticker not in {config.cash_asset, config.synthetic_cash_asset}:
                frame = data.get(ticker)
                history = eligibility_history(ticker, frame, prices.index, rules=EligibilityRules(),
                    metadata={} if frame is None else frame.attrs.get("security_metadata", {}))
                for date in signal_dates:
                    row = history.loc[date]
                    if float(row.history_sessions) < EligibilityRules().minimum_history_sessions:
                        reason = "INSUFFICIENT_HISTORY"
                    elif not bool(row.eligible):
                        if not isinstance(history.attrs["leverage_flag"], bool):
                            reason = "CLASSIFICATION_MISSING"
                        elif history.attrs["leverage_flag"]:
                            reason = "LEVERAGED_OR_INVERSE"
                        elif row.data_completeness < EligibilityRules().minimum_data_completeness:
                            reason = "INSUFFICIENT_COMPLETENESS"
                        elif pd.isna(row.median_dollar_volume) or row.median_dollar_volume < EligibilityRules().minimum_median_dollar_volume:
                            reason = "INSUFFICIENT_LIQUIDITY"
                        else:
                            reason = "PRICE_BELOW_MINIMUM"
                    elif not bool(features["universe_eligible"].at[date, ticker]):
                        reason = "QUARTERLY_ELIGIBILITY_PENDING"
                    elif date not in signal_rows:
                        reason = "NO_GENERATED_SIGNAL_RISK_HALT"
                    elif float(scores[date].get(ticker, 0.)) <= 0.:
                        reason = "MOMENTUM_BELOW_THRESHOLD"
                    elif ticker not in raw_weights[date]:
                        rank = list(scores[date][scores[date] > 0].index).index(ticker) + 1
                        reason = ("REGIME_TOP_TWO" if signal_rows[date]["regime"] == "bear_high_vol"
                                  and rank <= config.top_n else "OUTSIDE_TOP_N")
                    elif raw_weights[date][ticker] < config.min_asset_weight - 1e-12:
                        reason = "BELOW_MINIMUM_RAW_WEIGHT"
                    elif float(signal_rows[date]["weights"].get(ticker, 0.)) <= 1e-12:
                        reason = "RISK_BUDGET_FILTERED"
                    else:
                        continue
                    reasons[reason] += 1
            etfs.append({"ticker": ticker, "in_universe": in_universe,
                "held_sessions": int(held.sum()), "average_weight": float(weights.mean()),
                "max_weight": float(weights.max()), "last_weight": float(weights.iloc[-1]),
                "first_held_session": str(weights.index[held][0].date()) if held.any() else None,
                "selection_count": selected, "rejection_counts": dict(reasons),
                "classification_source": (data[ticker].attrs.get("security_metadata", {}).get("classification_source")
                                          if ticker in data else None),
                "classification_declaration": (data[ticker].attrs.get("security_metadata", {}).get("classification_declaration")
                                               if ticker in data else None)})
        skips = portfolio.get("execution_skip_reason", pd.Series(index=portfolio.index, dtype=object)).dropna()
        return {"etfs": etfs, "execution_rejections": {str(key): int(value) for key, value in skips.value_counts().items()},
                "signal_count": len(signal_rows), "observations": len(portfolio),
                "trade_start": str(portfolio.index[0].date()), "trade_end": str(portfolio.index[-1].date()),
                "selection_count_basis": "generated target signals, including unexecuted final-session targets",
                "evidence_role": EVIDENCE_ROLE, "admissible": False}
