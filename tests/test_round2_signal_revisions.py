from dataclasses import replace

import pytest

from services.models import SignalDecision, SignalStatus
from storage.db import create_db_engine, create_all
from storage.repositories.signals import SignalRepository
from storage.schema import dataset_snapshots, universe_versions, strategy_versions


def test_halted_decision_has_explicit_immutable_successor(tmp_path):
    engine = create_db_engine(f"sqlite:///{(tmp_path / 'signals.db').as_posix()}")
    create_all(engine)
    with engine.begin() as conn:
        snapshot = conn.execute(dataset_snapshots.insert().values(
            as_of="2024-01-31", status="BLOCKED", primary_source="fixture", content_hash="a" * 64,
            quality_json={})).inserted_primary_key[0]
        conn.execute(universe_versions.insert().values(version="UV", effective_date="2024-01-01", seed_tickers_json=[], rules_json={}))
        conn.execute(strategy_versions.insert().values(version="SV", universe_version="UV", dataset_snapshot_id=snapshot, protocol_json={}))
    repo = SignalRepository(engine=engine)
    first = SignalDecision("SV", "UV", snapshot, "2024-01-31", "2024-01-31",
                           "2024-01-31T20:31:00-05:00", "2024-02-01", SignalStatus.HALTED,
                           "neutral", {}, {}, {}, None, None, account_ref="one")
    saved = repo.save_decision(first)
    changed = replace(first, generated_at="2024-01-31T20:32:00-05:00", status=SignalStatus.DIAGNOSTIC)
    with pytest.raises(ValueError, match="immutable|successor|revision"):
        repo.save_decision(changed)
    successor = repo.save_decision(replace(changed, revision=1, supersedes_decision_id=saved.decision_id))
    assert successor.decision_id != saved.decision_id
    assert repo.get_decision(saved.decision_id).status == SignalStatus.HALTED
    assert repo.save_decision(successor).decision_id == successor.decision_id
    with pytest.raises(ValueError, match="revision|successor"):
        repo.save_decision(replace(changed, revision=2, supersedes_decision_id=saved.decision_id))
    engine.dispose()


def test_actionable_publication_rejects_restated_current_snapshot():
    from tests.test_paper_cycle import _engine, _decision, _initialize_fixture_account, _insert_snapshot
    engine = _engine()
    account = _initialize_fixture_account(engine)
    with engine.begin() as connection:
        connection.execute(dataset_snapshots.update().where(dataset_snapshots.c.id == 1).values(
            source_metadata_json={'primary': {'SPY': {'research_restatement': {'use_scope': 'research_only'}}}}))
    repo = SignalRepository(engine=engine)
    with pytest.raises(ValueError, match='research-only|RESTATED'):
        repo.save_decision(_decision(account))
    # Corrected historical research is allowed; the new signal's own information
    # set must be an ordinary current snapshot, independently of that baseline.
    with engine.begin() as connection:
        _insert_snapshot(connection, snapshot_id=2)
    current = repo.save_decision(replace(_decision(account), dataset_snapshot_id=2))
    assert current.actionable
    engine.dispose()
