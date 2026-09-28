from copy import deepcopy
from dataclasses import asdict
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from config.settings import Config
from data.calendar import NyseCalendar
from services import universe_comparison as module


class MemoryLab:
    """Repository contract double; production transaction tests live with storage."""

    def __init__(self, baseline=None, candidate=None):
        self.draft = {
            "id": 1, "revision": 2, "name": "Pool test",
            "baseline_config": asdict(baseline or Config(universe=["SPY", "QQQ", "BIL"])),
            "candidate_tickers": candidate or ["SPY", "NEW", "BIL"],
            "declarations": {"NEW": {"leveraged_or_inverse": False,
                "classification_source": "USER_DECLARED_UNVERIFIED", "issuer_url": "https://example.org/new"}},
        }
        self.comparisons = {}
        self.saved_runs = {}

    def get_draft(self, draft_id):
        assert draft_id == 1
        return deepcopy(self.draft)

    def create_comparison(self, draft_id, revision, *, settings, scenarios, identity):
        if revision != self.draft["revision"]:
            raise ValueError("Draft revision changed.")
        comparison_id = len(self.comparisons) + 1
        row = {"id": comparison_id, "draft_id": draft_id, "draft_revision": revision,
               "draft_snapshot_json": deepcopy(self.draft), "settings_json": deepcopy(settings),
               "scenarios_json": [dict(deepcopy(item), status="PENDING") for item in scenarios],
               "identity_json": deepcopy(identity), "dataset_snapshot_id": None,
               "metadata_json": {}, "status": "PENDING"}
        self.comparisons[comparison_id] = row
        return deepcopy(row)

    def get_comparison(self, comparison_id):
        return deepcopy(self.comparisons[comparison_id])

    def claim_comparison(self, comparison_id):
        row = self.comparisons[comparison_id]
        if row["status"] != "PENDING":
            raise ValueError("Comparison is not PENDING; create a new batch.")
        row["status"] = "RUNNING"
        return "owned-token"

    def attach_dataset(self, comparison_id, token, snapshot_id, metadata):
        assert token == "owned-token"
        self.comparisons[comparison_id].update(dataset_snapshot_id=snapshot_id,
                                             metadata_json=deepcopy(metadata))

    def finish_scenario(self, comparison_id, token, scenario_id, *, status,
                        run_payload=None, diagnostics=None, error=None):
        assert token == "owned-token"
        item = next(row for row in self.comparisons[comparison_id]["scenarios_json"]
                    if row["scenario_id"] == scenario_id)
        item.update(status=status, diagnostics=deepcopy(diagnostics), error=error)
        if run_payload is not None:
            run_id = len(self.saved_runs) + 1
            self.saved_runs[run_id] = deepcopy(run_payload)
            item["run_id"] = run_id

    def finish_comparison(self, comparison_id, token, *, error=None):
        row = self.comparisons[comparison_id]
        for scenario in row["scenarios_json"]:
            if scenario["status"] in {"PENDING", "RUNNING"}:
                scenario.update(status="INTERRUPTED", error=error)
        states = {item["status"] for item in row["scenarios_json"]}
        row["status"] = ("COMPLETE" if states == {"COMPLETE"} else
                         "PARTIAL" if "COMPLETE" in states else
                         "BLOCKED" if states == {"BLOCKED"} else "FAILED")
        row["error"] = error
        return deepcopy(row)


@pytest.fixture
def deterministic_identity(monkeypatch):
    identity = {"code_commit": "test", "source_hash": "source", "dependencies_hash": "deps"}
    monkeypatch.setattr(module, "capture_code_identity", lambda: dict(identity))
    monkeypatch.setattr(module, "assert_code_identity", lambda value: None)
    return identity


def market_frames():
    sessions = NyseCalendar().sessions("2019-01-01", "2024-03-01")
    frames = {}
    for ticker, daily in {"SPY": .0006, "QQQ": .0009, "IEF": .0001, "BIL": .00002,
                          "^VIX": 0., "NEW": .002}.items():
        close = 100. * np.exp(daily * np.arange(len(sessions)) + .002 * np.sin(np.arange(len(sessions))))
        if ticker == "^VIX":
            close = np.full(len(sessions), 16.)
        frame = pd.DataFrame({"Open": close, "High": close * 1.01, "Low": close * .99,
                              "Close": close, "Adjusted Close": close, "Volume": 10_000_000.}, index=sessions)
        frame.attrs["corporate_actions"] = ()
        frame.attrs["security_metadata"] = {"leveraged_or_inverse": False,
            "use_scope": "research_only", "evidence_role": "EXPLORATORY_UNVERIFIED"}
        if ticker == "NEW":
            frame = frame.loc["2023-10-02":].copy()
            frame.attrs["security_metadata"]["classification_source"] = "USER_DECLARED_UNVERIFIED"
        frames[ticker] = frame
    return frames


def service_with_data(monkeypatch, lab, *, blocked=None, frames=None, rf_missing=False):
    loads, rf_calls = [], []
    dataset = SimpleNamespace(frames=frames or market_frames(), snapshot_id=123,
        snapshot_hash="immutable-union", issues=[], blocked_tickers=blocked or {},
        metadata={"use_scope": "research_only", "evidence_role": "EXPLORATORY_UNVERIFIED"})

    class Loader:
        def __init__(self, config, **kwargs):
            self.config = config
            self.kwargs = kwargs

        def load(self, *, declarations):
            loads.append((deepcopy(self.config), deepcopy(declarations), self.kwargs))
            return dataset

    class RiskFree:
        def fetch_daily_returns(self, start, end):
            rf_calls.append((start, end))
            if rf_missing:
                raise module.ProviderError("offline risk-free source")
            return pd.Series(.0001, index=NyseCalendar().sessions(start, end))

    monkeypatch.setattr(module, "FredRiskFreeProvider", RiskFree)
    store = SimpleNamespace(universe_lab=lab, trusted_market_data=None)
    return module.UniverseComparisonService(store, loader_factory=Loader), loads, rf_calls


def test_prepare_freezes_single_change_scenarios_and_real_session_warmup(deterministic_identity):
    baseline = Config(universe=["SPY", "QQQ", "BIL"], initial_capital=17300., trading_cost_bps=9.)
    lab = MemoryLab(baseline)
    service = module.UniverseComparisonService(SimpleNamespace(universe_lab=lab))
    prepared = service.prepare(1, 2, trade_start="2024-01-02", trade_end="2024-02-15")
    scenarios = {row["scenario_id"]: row for row in prepared["scenarios_json"]}
    assert scenarios["BASELINE"]["tickers"] == ["SPY", "QQQ", "BIL"]
    assert scenarios["FULL_CANDIDATE"]["tickers"] == ["SPY", "NEW", "BIL"]
    assert scenarios["ADD_ONE:NEW"]["tickers"] == ["SPY", "QQQ", "BIL", "NEW"]
    assert scenarios["REMOVE_ONE:QQQ"]["tickers"] == ["SPY", "BIL"]
    settings = prepared["settings_json"]
    assert settings["trade_start"] == "2024-01-02"
    quarter_boundary = pd.Timestamp(settings["trade_start"]).to_period("Q").start_time
    assert len(NyseCalendar().sessions(settings["warmup_start"], quarter_boundary - pd.Timedelta(days=1))) >= 756
    assert prepared["draft_snapshot_json"]["baseline_config"] == asdict(baseline)
    assert prepared["identity_json"]["code_identity"] == deterministic_identity
    with pytest.raises(ValueError, match="revision"):
        service.prepare(1, 1, trade_start="2024-01-02", trade_end="2024-02-15")


def test_late_etf_does_not_shorten_window_and_all_scenarios_share_snapshot(monkeypatch, deterministic_identity):
    lab = MemoryLab(candidate=["SPY", "QQQ", "BIL", "NEW"])
    service, loads, rf_calls = service_with_data(monkeypatch, lab)
    prepared = service.prepare(1, 2, trade_start="2024-01-02", trade_end="2024-02-15")
    result = service.run(prepared["id"])
    assert result["status"] == "COMPLETE"
    assert len(loads) == len(rf_calls) == 1
    assert loads[0][2]["approved_universe_version"] == "UV-001"
    expected_sessions = NyseCalendar().sessions("2024-01-02", "2024-02-15")
    baseline = lab.saved_runs[result["scenarios_json"][0]["run_id"]]
    # The legal 2023-12-29 signal uses the 2023-Q4 eligibility freeze. Older
    # ETFs must not lose this signal merely because warmup began too late.
    assert baseline["portfolio"].iloc[0]["w_QQQ"] > 0.
    for scenario in result["scenarios_json"]:
        run = lab.saved_runs[scenario["run_id"]]
        pd.testing.assert_index_equal(run["portfolio"].index, expected_sessions, check_names=False)
        assert run["dataset_snapshot_id"] == 123
        assert run["status"] == "exploratory_only"
        assert run["config"].strategy_version == "UNFROZEN"
        assert run["config"].universe_version.startswith("SIM-")
        assert run["config"].historical_universe_integrity is False
        assert run["config"].broker_connectivity_enabled is False
        assert run["latest_signal"] == {}
        pd.testing.assert_series_equal(run["portfolio"].equity, baseline["portfolio"].equity)
        new = next(item for item in scenario["diagnostics"]["etfs"] if item["ticker"] == "NEW")
        assert new["held_sessions"] == 0
        if "NEW" in run["config"].universe:
            assert new["rejection_counts"]["INSUFFICIENT_HISTORY"] > 0
    with pytest.raises(ValueError, match="PENDING|new batch"):
        service.run(prepared["id"])


def test_bad_added_ticker_blocks_only_dependent_scenarios(monkeypatch, deterministic_identity):
    lab = MemoryLab()
    service, _, _ = service_with_data(monkeypatch, lab, blocked={"NEW": ["INVALID_RAW_CLOSE"]})
    result = service.run(service.prepare(1, 2, trade_start="2024-01-02", trade_end="2024-01-12")["id"])
    states = {row["scenario_id"]: row["status"] for row in result["scenarios_json"]}
    assert states == {"BASELINE": "COMPLETE", "FULL_CANDIDATE": "BLOCKED",
                      "ADD_ONE:NEW": "BLOCKED", "REMOVE_ONE:QQQ": "COMPLETE"}
    assert result["status"] == "PARTIAL"
    assert len(lab.saved_runs) == 2


def test_missing_risk_free_is_explicit_and_does_not_invent_sharpe(monkeypatch, deterministic_identity):
    lab = MemoryLab(candidate=["SPY", "QQQ", "BIL"])
    service, _, rf_calls = service_with_data(monkeypatch, lab, rf_missing=True)
    result = service.run(service.prepare(1, 2, trade_start="2024-01-02", trade_end="2024-01-12")["id"])
    assert result["status"] == "COMPLETE"
    assert len(rf_calls) == 1
    for run in lab.saved_runs.values():
        assert pd.isna(run["summary"]["Sharpe"])
        assert run["summary"]["Risk-free Status"] == "MISSING"
        assert run["summary"]["Evidence Role"] == "EXPLORATORY_UNVERIFIED"
    assert result["metadata_json"]["risk_free"]["status"] == "MISSING"


def test_loader_failure_keeps_terminal_errors_for_every_scenario(monkeypatch, deterministic_identity):
    lab = MemoryLab()

    class FailingLoader:
        def __init__(self, config, **kwargs):
            pass

        def load(self, *, declarations):
            raise RuntimeError("unexpected loader failure")

    service = module.UniverseComparisonService(SimpleNamespace(universe_lab=lab, trusted_market_data=None), loader_factory=FailingLoader)
    result = service.run(service.prepare(1, 2, trade_start="2024-01-02", trade_end="2024-01-12")["id"])
    assert result["status"] == "FAILED"
    assert all(row["status"] == "FAILED" and "unexpected loader failure" in row["error"]
               for row in result["scenarios_json"])
    assert lab.saved_runs == {}


def test_dates_are_fixed_before_loading_and_reject_inadequate_warmup(monkeypatch, deterministic_identity):
    monkeypatch.setattr(NyseCalendar, "latest_completed_session", lambda self: pd.Timestamp("2024-02-16"))
    service = module.UniverseComparisonService(SimpleNamespace(universe_lab=MemoryLab()))
    result = service.prepare(1, 2, trade_start="2024-01-01")
    assert result["settings_json"]["requested_trade_start"] == "2024-01-01"
    assert result["settings_json"]["trade_start"] == "2024-01-02"
    assert result["settings_json"]["trade_end"] == "2024-02-16"
    with pytest.raises(ValueError, match="warmup|756"):
        service.prepare(1, 2, trade_start="2024-01-02", warmup_start="2023-01-01")
    with pytest.raises(ValueError, match="completed|future"):
        service.prepare(1, 2, trade_start="2024-01-02", trade_end="2024-02-20")


def test_newly_sufficient_history_waits_for_next_quarter(monkeypatch, deterministic_identity):
    frames = market_frames()
    dates = frames["SPY"].index
    inception = dates[dates.get_loc(pd.Timestamp("2024-01-02")) - 746]
    new = frames["QQQ"].loc[inception:].copy()
    new.attrs = deepcopy(frames["NEW"].attrs)
    frames["NEW"] = new
    lab = MemoryLab(candidate=["SPY", "QQQ", "BIL", "NEW"])
    service, _, _ = service_with_data(monkeypatch, lab, frames=frames)
    result = service.run(service.prepare(1, 2, trade_start="2024-01-02", trade_end="2024-02-15")["id"])
    candidate = next(row for row in result["scenarios_json"] if row["scenario_id"] == "FULL_CANDIDATE")
    assert candidate["status"] == "COMPLETE"
    new_diagnostic = next(row for row in candidate["diagnostics"]["etfs"] if row["ticker"] == "NEW")
    assert new_diagnostic["rejection_counts"]["QUARTERLY_ELIGIBILITY_PENDING"] > 0
    assert new_diagnostic["held_sessions"] == 0


def test_source_change_refuses_to_claim_or_load(monkeypatch, deterministic_identity):
    lab = MemoryLab()
    service, loads, _ = service_with_data(monkeypatch, lab)
    batch = service.prepare(1, 2, trade_start="2024-01-02", trade_end="2024-01-12")
    def changed_code(value):
        raise ValueError("Runtime source identity changed.")
    monkeypatch.setattr(module, "assert_code_identity", changed_code)
    with pytest.raises(ValueError, match="identity changed"):
        service.run(batch["id"])
    assert loads == []
    assert lab.get_comparison(batch["id"])["status"] == "PENDING"


def test_progress_failure_does_not_mark_unexecuted_scenarios_complete(monkeypatch, deterministic_identity):
    lab = MemoryLab()
    service, _, _ = service_with_data(monkeypatch, lab)
    batch = service.prepare(1, 2, trade_start="2024-01-02", trade_end="2024-01-12")
    def interrupted(event):
        raise RuntimeError("display disconnected")
    result = service.run(batch["id"], progress=interrupted)
    assert result["status"] == "PARTIAL"
    assert result["scenarios_json"][0]["status"] == "COMPLETE"
    assert all(row["status"] == "INTERRUPTED" for row in result["scenarios_json"][1:])


def test_real_repository_saves_all_paths_and_keeps_formal_rankings_empty(monkeypatch, deterministic_identity):
    from sqlalchemy import select
    from storage.db import create_all, create_db_engine
    from storage.schema import dataset_snapshots, universe_versions, strategy_versions
    from storage.store import ResearchStore
    from services.dashboard_display import eligible_comparison_runs

    engine = create_db_engine("sqlite:///:memory:")
    create_all(engine)
    store = ResearchStore(engine=engine)
    try:
        draft = store.universe_lab.save_draft("offline integration", Config(universe=["SPY", "BIL"]),
            ["SPY", "QQQ", "BIL"], {})
        with engine.begin() as connection:
            connection.execute(dataset_snapshots.insert().values(id=123,
                as_of="2024-01-12T23:00:00+00:00", primary_source="fixture",
                content_hash="immutable-union", status="BLOCKED", quality_json={},
                source_metadata_json={"primary": {"SPY": {"evidence_role": "EXPLORATORY_UNVERIFIED"}}}))
        service, loads, _ = service_with_data(monkeypatch, store.universe_lab)
        service.store = store
        result = service.run(service.prepare(draft["id"], draft["revision"],
            trade_start="2024-01-02", trade_end="2024-01-12")["id"])
        assert result["status"] == "COMPLETE", result
        assert loads[0][2]["repository"] is store.trusted_market_data
        runs = store.get_experiment_runs()
        assert len(runs) == 3
        assert (runs["admissible"] == 0).all()
        assert set(runs["purpose"]) == {"EXPLORATORY_UNIVERSE"}
        assert eligible_comparison_runs(runs).empty
        for run_id in runs.id:
            assert len(store.get_run_portfolio(int(run_id))) == 9
            assert not store.get_run_weights(int(run_id)).empty
            assert store.get_run_signals(int(run_id)).empty
        with engine.connect() as connection:
            assert not connection.execute(select(universe_versions)).all()
            assert not connection.execute(select(strategy_versions)).all()
    finally:
        engine.dispose()


@pytest.mark.parametrize("negative,reason", [(True, "MOMENTUM_BELOW_THRESHOLD"), (False, "OUTSIDE_TOP_N")])
def test_mature_etf_explains_momentum_and_rank_exclusions(monkeypatch, deterministic_identity, negative, reason):
    frames = market_frames()
    frame = frames["SPY"].copy()
    if negative:
        close = 100. * np.exp(-.0004 * np.arange(len(frame)))
        for name in ("Open", "Close", "Adjusted Close"):
            frame[name] = close
        frame["High"], frame["Low"] = close * 1.01, close * .99
    frames["NEW"] = frame
    lab = MemoryLab(Config(universe=["SPY", "QQQ", "BIL"], top_n=1),
                    candidate=["SPY", "QQQ", "BIL", "NEW"])
    service, _, _ = service_with_data(monkeypatch, lab, frames=frames)
    result = service.run(service.prepare(1, 2, trade_start="2024-01-02", trade_end="2024-02-15")["id"])
    candidate = next(row for row in result["scenarios_json"] if row["scenario_id"] == "FULL_CANDIDATE")
    assert candidate["status"] == "COMPLETE"
    diagnostic = next(row for row in candidate["diagnostics"]["etfs"] if row["ticker"] == "NEW")
    assert diagnostic["rejection_counts"][reason] > 0
    assert diagnostic["held_sessions"] == diagnostic["selection_count"] == 0


def test_reference_only_missing_instrument_preserves_strategy_results(monkeypatch, deterministic_identity):
    frames = market_frames()
    del frames["IEF"]
    lab = MemoryLab(candidate=["SPY", "QQQ", "BIL"])
    service, _, _ = service_with_data(monkeypatch, lab, frames=frames,
                                    blocked={"IEF": ["NO_REFERENCE_HISTORY"]})
    result = service.run(service.prepare(1, 2, trade_start="2024-01-02", trade_end="2024-01-12")["id"])
    assert result["status"] == "COMPLETE"
    for run in lab.saved_runs.values():
        assert run["summary"]["Benchmark 60/40 SPY/IEF Status"] == "INCOMPLETE"
        assert pd.isna(run["summary"]["Benchmark 60/40 SPY/IEF Total Return"])
        assert run["summary"]["Benchmark SPY Status"] == "COMPLETE"


def test_data_after_fixed_end_cannot_affect_comparison(monkeypatch, deterministic_identity):
    frames = market_frames()
    lab = MemoryLab(candidate=["SPY", "QQQ", "BIL"])
    service, loads, _ = service_with_data(monkeypatch, lab, frames=frames)
    first = service.run(service.prepare(1, 2, trade_start="2024-01-02", trade_end="2024-01-12")["id"])
    for frame in frames.values():
        frame.loc["2024-02-01":, ["Open", "Close", "Adjusted Close"]] = float("inf")
    second = service.run(service.prepare(1, 2, trade_start="2024-01-02", trade_end="2024-01-12")["id"])
    assert first["status"] == second["status"] == "COMPLETE"
    assert len(loads) == 2
    for left, right in zip(first["scenarios_json"], second["scenarios_json"]):
        pd.testing.assert_frame_equal(lab.saved_runs[left["run_id"]]["portfolio"],
                                      lab.saved_runs[right["run_id"]]["portfolio"])


def test_selected_but_capacity_blocked_has_no_fictitious_held_days(monkeypatch, deterministic_identity):
    lab = MemoryLab(Config(universe=["SPY", "QQQ", "BIL"], initial_capital=10_000_000_000.),
                    candidate=["SPY", "QQQ", "BIL"])
    service, _, _ = service_with_data(monkeypatch, lab)
    result = service.run(service.prepare(1, 2, trade_start="2024-01-02", trade_end="2024-01-12")["id"])
    assert result["status"] == "COMPLETE"
    for scenario in result["scenarios_json"]:
        diagnostic = scenario["diagnostics"]
        assert diagnostic["execution_rejections"]
        qqq = next(row for row in diagnostic["etfs"] if row["ticker"] == "QQQ")
        assert qqq["selection_count"] > 0
        assert qqq["held_sessions"] == 0
