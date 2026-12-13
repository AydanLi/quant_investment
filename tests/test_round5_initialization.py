"""Transactional boundaries across clocks, funding, and execution scope."""
import pytest
from sqlalchemy import func, select

from config.settings import Config
from services.paper_cycle import PaperCycle
from storage.repositories.governance import GovernanceRepository
from storage.schema import (
    dataset_snapshots, paper_accounts, paper_account_closes, strategy_versions, validation_runs,
)
from tests.test_paper_cycle import _engine, _execution_snapshot


@pytest.fixture
def cycle():
    engine = _engine()
    with engine.begin() as conn:
        conn.execute(strategy_versions.update().values(local_sim_start=None))
    try:
        yield PaperCycle(Config(strategy_version="SV-001"), engine=engine)
    finally:
        engine.dispose()


def _state(cycle):
    with cycle.execution.engine.connect() as conn:
        return (
            conn.scalar(select(strategy_versions.c.local_sim_start)),
            *(conn.scalar(select(func.count()).select_from(table))
              for table in (paper_accounts, paper_account_closes, validation_runs)),
        )


def test_restatement_needs_distinct_execution_snapshot_and_failure_leaves_no_clock(cycle):
    engine = cycle.execution.engine
    with engine.begin() as conn:
        conn.execute(dataset_snapshots.update().values(input_contract_json={"purpose": "RESTATED_RESEARCH"}))
    with pytest.raises(ValueError, match="research-only"):
        cycle.initialize_account(strategy_version="SV-001")
    assert _state(cycle) == (None, 0, 0, 0)

    current = _execution_snapshot(engine, "2026-08-03", {"SPY": 100., "BIL": 100.})
    for _ in range(2):
        account = cycle.initialize_account(strategy_version="SV-001", execution_snapshot_id=current)
        assert account.version == 1
    clock, accounts, closes, runs = _state(cycle)
    assert clock is not None
    assert (accounts, closes, runs) == (1, 1, 1)


def test_validation_failure_rolls_back_funding_and_clock(cycle, monkeypatch):
    def fail(*args, **kwargs):
        raise ValueError("Validation unavailable")
    monkeypatch.setattr(GovernanceRepository, "start_validation_run", fail)
    with pytest.raises(ValueError, match="Validation unavailable"):
        cycle.initialize_account(strategy_version="SV-001")
    assert _state(cycle) == (None, 0, 0, 0)


def test_governance_rejects_zero_staleness_warning(cycle):
    with cycle.execution.engine.connect() as conn:
        row = dict(conn.execute(select(dataset_snapshots)).mappings().one())
    row["status"] = "WARNING"
    row["quality_json"] = {**row["quality_json"], "status": "WARNING"}
    assert not GovernanceRepository._snapshot_is_actionable(row)


def test_prospective_init_requires_contemporaneous_data(cycle, monkeypatch):
    import pandas as pd
    monkeypatch.setattr(cycle.calendar, "latest_completed_session", lambda now: pd.Timestamp("2026-08-05"))
    with pytest.raises(ValueError, match="current session"):
        cycle.initialize_account(strategy_version="SV-001", observation_mode="PROSPECTIVE")
    assert _state(cycle) == (None, 0, 0, 0)
