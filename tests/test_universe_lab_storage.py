from dataclasses import asdict, replace

import pandas as pd
import pytest
from sqlalchemy import select

from config.settings import Config
from storage.db import create_all, create_db_engine
from storage.repositories.universe_lab import UniverseLabRepository
from storage.schema import dataset_snapshots, experiment_runs, universe_versions
from storage.store import ResearchStore


@pytest.fixture
def repository():
    engine = create_db_engine("sqlite:///:memory:")
    create_all(engine)
    yield UniverseLabRepository(engine=engine)
    engine.dispose()


def draft(repository):
    return repository.save_draft("candidate", Config(universe=["SPY", "BIL"]),
                                 ["SPY", "QQQ", "BIL"], {})


def comparison(repository, *, attach=True):
    item = draft(repository)
    result = repository.create_comparison(item["id"], item["revision"], settings={
        "trade_start": "2024-01-02", "trade_end": "2024-01-03", "warmup_start": "2020-01-02"},
        scenarios=[{"scenario_id": "baseline", "type": "BASELINE", "tickers": ["SPY", "BIL"]}],
        identity={"test": True})
    token = repository.claim_comparison(result["id"])
    with repository.engine.begin() as conn:
        snapshot_id = conn.execute(dataset_snapshots.insert().values(
            as_of="2024-01-03T22:00:00+00:00", primary_source="fixture", content_hash="e" * 64,
            status="BLOCKED", quality_json={}, source_metadata_json={"primary": {
                "SPY": {"use_scope": "research_only", "evidence_role": "EXPLORATORY_UNVERIFIED"}}}
        )).inserted_primary_key[0]
    if attach:
        repository.attach_dataset(result["id"], token, snapshot_id, dataset_metadata())
    return result["id"], token, snapshot_id


def dataset_metadata():
    return {"snapshot_hash": "e" * 64, "use_scope": "research_only",
            "evidence_role": "EXPLORATORY_UNVERIFIED"}


def run_payload(batch_id):
    config = Config(universe=["SPY", "BIL"], universe_version=f"SIM-{batch_id}",
        start_date="2024-01-02", end_date="2024-01-03", warmup_start_date="2020-01-02")
    # A first-session cost is valid: beginning capital is not first close NAV.
    portfolio = pd.DataFrame({"equity": [9995., 10010.]},
                             index=pd.to_datetime(["2024-01-02", "2024-01-03"]))
    portfolio.attrs["initial_nav"] = 10000.
    return dict(scenario_name="baseline", config=config,
        summary=pd.Series({"Start Equity": 10000., "End Equity": 10010.}),
        portfolio=portfolio, order_df=pd.DataFrame(), latest_signal={})


def test_draft_revision_and_comparison_snapshot_are_independent(repository):
    original = draft(repository)
    batch = repository.create_comparison(original["id"], 1, settings={},
        scenarios=[{"scenario_id": "one", "type": "BASELINE", "tickers": ["SPY", "BIL"]}], identity={})
    revised = repository.save_draft("revised", Config(universe=["SPY", "BIL"]), ["SPY", "BIL"], {},
        draft_id=original["id"], expected_revision=1)
    assert revised["revision"] == 2
    assert "QQQ" in repository.get_comparison(batch["id"])["draft_snapshot_json"]["candidate_tickers"]
    with pytest.raises(ValueError, match="revision|changed"):
        repository.save_draft("stale", Config(), ["SPY", "BIL"], {},
            draft_id=original["id"], expected_revision=1)


def test_batch_claim_prevents_duplicate_execution_and_incomplete_success(repository):
    batch_id, token, _ = comparison(repository)
    with pytest.raises(ValueError, match="claimed|PENDING|started"):
        repository.claim_comparison(batch_id)
    final = repository.finish_comparison(batch_id, token, error="interrupted")
    assert final["status"] != "COMPLETE"
    assert final["scenarios_json"][0]["status"] == "INTERRUPTED"
    with pytest.raises(ValueError, match="token|running|RUNNING"):
        repository.finish_scenario(batch_id, token, "baseline", status="COMPLETE")


def test_exploration_experiment_and_scenario_commit_together(repository, monkeypatch):
    batch_id, token, snapshot_id = comparison(repository)
    payload = run_payload(batch_id)
    payload["dataset_snapshot_id"] = snapshot_id
    from storage.repositories.portfolio import PortfolioRepository
    with monkeypatch.context() as scoped:
        scoped.setattr(PortfolioRepository, "save", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("disk failure")))
        with pytest.raises(RuntimeError, match="disk failure"):
            repository.finish_scenario(batch_id, token, "baseline", status="COMPLETE", run_payload=payload)
    with repository.engine.connect() as conn:
        assert not conn.execute(select(experiment_runs)).all()
    assert repository.get_comparison(batch_id)["scenarios_json"][0]["status"] == "PENDING"
    repository.finish_scenario(batch_id, token, "baseline", status="COMPLETE", run_payload=payload)
    saved = ResearchStore(engine=repository.engine).get_experiment_runs().iloc[0]
    assert saved["status"] == "exploratory_only"
    assert saved["admissible"] == 0
    assert len(ResearchStore(engine=repository.engine).get_run_portfolio(int(saved["id"]))) == 2
    assert repository.finish_comparison(batch_id, token)["status"] == "COMPLETE"


def test_main_research_history_excludes_lab_runs_before_applying_limit(repository, monkeypatch):
    import streamlit_dashboard_db_v1_1_save_experiment as dashboard
    store = ResearchStore(engine=repository.engine)
    existing_id = store.save_experiment_run("existing research", Config(), pd.Series(dtype=float), {})
    batch_id, token, _ = comparison(repository)
    repository.finish_scenario(batch_id, token, "baseline", status="COMPLETE", run_payload=run_payload(batch_id))
    assert len(store.get_experiment_runs(20)) == 2  # Lab history still retains its detailed experiment.
    monkeypatch.setattr(dashboard, "ResearchStore", lambda: store)
    visible = dashboard.load_runs(1)
    assert visible["id"].tolist() == [existing_id]


@pytest.mark.parametrize("changes", [
    {"initial_capital": 1_000_000.}, {"trading_cost_bps": 0.}, {"top_n": 1},
    {"economic_model_version": "different-model"}, {"start_date": "2020-01-01"},
    {"end_date": "2024-02-01"}, {"warmup_start_date": "2021-01-01"},
    {"universe_version": "SIM-unrelated"}, {"universe": ["BIL", "SPY"]},
])
def test_completed_scenario_requires_locked_economic_configuration(repository, changes):
    batch_id, token, _ = comparison(repository)
    payload = run_payload(batch_id)
    payload["config"] = replace(payload["config"], **changes)
    with pytest.raises(ValueError, match="configuration|immutable|plan"):
        repository.finish_scenario(batch_id, token, "baseline", status="COMPLETE", run_payload=payload)
    assert repository.get_comparison(batch_id)["scenarios_json"][0]["status"] == "PENDING"
    with repository.engine.connect() as conn:
        assert not conn.execute(select(experiment_runs)).all()


@pytest.mark.parametrize("dates", [[], ["2024-01-02"], ["2024-01-03", "2024-01-02"],
    ["2024-01-02", "2024-01-02"], ["2024-01-01", "2024-01-02", "2024-01-03"]])
def test_completed_scenario_requires_complete_ordered_nyse_scoring_window(repository, dates):
    batch_id, token, _ = comparison(repository)
    payload = run_payload(batch_id)
    payload["portfolio"] = pd.DataFrame({"equity": [10000.] * len(dates)}, index=pd.to_datetime(dates))
    with pytest.raises(ValueError, match="NAV|NYSE|scoring|portfolio"):
        repository.finish_scenario(batch_id, token, "baseline", status="COMPLETE", run_payload=payload)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), 0., -1.])
def test_completed_scenario_requires_finite_positive_nav(repository, value):
    batch_id, token, _ = comparison(repository)
    payload = run_payload(batch_id)
    payload["portfolio"].iloc[0, 0] = value
    with pytest.raises(ValueError, match="NAV|equity"):
        repository.finish_scenario(batch_id, token, "baseline", status="COMPLETE", run_payload=payload)


def test_completed_scenario_rejects_nullable_missing_nav(repository):
    batch_id, token, _ = comparison(repository)
    payload = run_payload(batch_id)
    payload["portfolio"]["equity"] = pd.array([pd.NA, 10010.], dtype="Float64")
    with pytest.raises(ValueError, match="NAV|equity"):
        repository.finish_scenario(batch_id, token, "baseline", status="COMPLETE", run_payload=payload)


@pytest.mark.parametrize("location", ["summary_start", "summary_end", "portfolio_initial"])
def test_completed_scenario_checks_reported_account_endpoints(repository, location):
    batch_id, token, _ = comparison(repository)
    payload = run_payload(batch_id)
    if location == "portfolio_initial":
        payload["portfolio"].attrs["initial_nav"] = 1_000_000.
    else:
        payload["summary"]["Start Equity" if location == "summary_start" else "End Equity"] = 1_000_000.
    with pytest.raises(ValueError, match="NAV|equity|capital"):
        repository.finish_scenario(batch_id, token, "baseline", status="COMPLETE", run_payload=payload)


@pytest.mark.parametrize("changes", [{"snapshot_hash": "f" * 64}, {"snapshot_hash": None},
    {"use_scope": "execution"}, {"evidence_role": None}])
def test_dataset_attachment_requires_matching_hash_and_exploratory_scope(repository, changes):
    batch_id, token, snapshot_id = comparison(repository, attach=False)
    metadata = {**dataset_metadata(), **changes}
    with pytest.raises(ValueError, match="hash|scope|exploratory"):
        repository.attach_dataset(batch_id, token, snapshot_id, metadata)
    assert repository.get_comparison(batch_id)["dataset_snapshot_id"] is None


def test_dataset_identity_is_persisted_and_cannot_be_reattached(repository):
    batch_id, token, snapshot_id = comparison(repository)
    assert repository.get_comparison(batch_id)["metadata_json"]["snapshot_hash"] == "e" * 64
    with pytest.raises(ValueError, match="immutable"):
        repository.attach_dataset(batch_id, token, snapshot_id, dataset_metadata())


def test_exploration_snapshot_cannot_be_relabelled_as_formal_experiment(repository):
    _, _, snapshot_id = comparison(repository)
    store = ResearchStore(engine=repository.engine)
    run_id = store.save_experiment_run("forged complete", Config(), pd.Series(dtype=float), {},
        dataset_snapshot_id=snapshot_id, status="complete", admissible=True)
    result = store.experiments.get_run(run_id)
    assert result["status"] == "exploratory_only"
    assert result["admissible"] == 0


def test_promotion_is_idempotent_draft_only_and_preserves_original(repository):
    original = draft(repository)
    assert repository.promote_draft(original["id"], 1, new_version="UV-lab") == "UV-lab"
    assert repository.promote_draft(original["id"], 1, new_version="UV-lab") == "UV-lab"
    with repository.engine.connect() as conn:
        versions = conn.execute(select(universe_versions)).mappings().all()
    assert len(versions) == 1
    assert versions[0]["status"] == "draft"
    assert versions[0]["approved_by"] is None
    assert versions[0]["seed_tickers_json"] == ["BIL", "QQQ", "SPY"]
    assert not versions[0]["historical_universe_integrity"]


@pytest.mark.parametrize("members", [["SPY"], ["SPY", "BIL", "^VIX"], ["SPY", "BIL", "CASH_USD"]])
def test_invalid_edit_cannot_remove_cash_or_insert_auxiliary_series(repository, members):
    with pytest.raises(ValueError):
        repository.save_draft("bad", asdict(Config()), members, {})
