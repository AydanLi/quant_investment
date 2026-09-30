from datetime import datetime, timezone

import pytest
from sqlalchemy import inspect

from storage.db import create_all, create_db_engine
from storage.repositories.trusted_data import TrustedMarketDataRepository
from storage.store import ResearchStore


def test_application_init_cannot_bootstrap_an_unversioned_database(tmp_path):
    engine = create_db_engine(f"sqlite:///{(tmp_path / 'fresh.db').as_posix()}")
    with pytest.raises(RuntimeError, match="alembic upgrade head"):
        ResearchStore(engine=engine).init_db()
    assert inspect(engine).get_table_names() == []


def test_ingestion_capture_is_immutable_and_verifiable():
    engine = create_db_engine("sqlite:///:memory:")
    create_all(engine)
    repository = TrustedMarketDataRepository(engine=engine)
    record = dict(attempt_key="offline-attempt", requested_config={"universe": ["SPY"]},
        sources={"primary": {"provider": "fixture", "capture": {"rows": [1, 1, {"type": "NaT"}]}}},
        outcome="QUARANTINED", diagnostic={"error_code": "DUPLICATE_SESSION"},
        recorded_at=datetime(2026, 9, 29, 12, tzinfo=timezone.utc))
    identifier = repository.record_ingestion_attempt(**record)
    assert repository.record_ingestion_attempt(**record) == identifier
    restored = repository.load_ingestion_attempt(identifier)
    assert restored["sources"] == record["sources"]
    assert restored["diagnostic"] == record["diagnostic"]
    with pytest.raises(ValueError, match="immutable"):
        repository.record_ingestion_attempt(**{**record, "outcome": "CAPTURED"})


def test_capture_refuses_nonstandard_json_and_credentials():
    engine = create_db_engine("sqlite:///:memory:")
    create_all(engine)
    repository = TrustedMarketDataRepository(engine=engine)
    base = dict(attempt_key="unsafe", requested_config={}, sources={},
        outcome="FETCH_FAILED", diagnostic={}, recorded_at=datetime.now(timezone.utc))
    with pytest.raises(ValueError):
        repository.record_ingestion_attempt(**{**base, "sources": {"price": float("nan")}})
    with pytest.raises(ValueError, match="credential"):
        repository.record_ingestion_attempt(**{**base, "sources": {"Authorization": "redacted-fixture"}})


def test_readiness_counts_rejected_decisions_as_unresolved():
    import pandas as pd
    from config.settings import Config
    from data.models import DataQualityDecision, DataQualityDisposition, ProviderPayload, QualitySeverity
    from data.quality import assess_market_data_quality, build_input_contract
    from scripts.check_readiness import snapshot_decision_statistics
    from tests.test_materialize_adjudicated_snapshot import _bars
    engine = create_db_engine("sqlite:///:memory:")
    create_all(engine)
    repository = TrustedMarketDataRepository(engine=engine)
    config = Config(universe=["SPY"])
    contract = build_input_contract(config)
    primary = ProviderPayload({"SPY": _bars([100., 101.])}, (), {}, "tiingo")
    secondary = ProviderPayload({"SPY": _bars([100., 100.])}, (), {}, "yahoo")
    primary.bars["SPY"].loc[pd.Timestamp("2024-01-03"), ["Open", "Low"]] = 100.
    report = assess_market_data_quality(primary, secondary, required_tickers=["SPY"],
        config=config, as_of=pd.Timestamp("2024-01-03T21:00:00-05:00"), input_contract=contract)
    identifier = repository.create_snapshot(report, as_of="2024-01-03T21:00:00-05:00",
        start_date="2024-01-02", end_date="2024-01-03", bars=primary.bars, actions=(),
        source_by_ticker={"SPY": "tiingo"}, secondary_payload=secondary, input_contract=contract)
    issue = next(item for item in report.issues if item.severity == QualitySeverity.BLOCK)
    repository.save_quality_decision(DataQualityDecision(source_snapshot_id=identifier,
        issue_fingerprint=issue.fingerprint, issue_code=issue.code, ticker=issue.ticker,
        start_date=issue.session, end_date=issue.session, raw_data_hash=report.raw_data_hash,
        disposition=DataQualityDisposition.REJECTED, normalization={"kind": "issue_exception"},
        evidence={"uri": "https://example.test/rejected"}, reason="Evidence did not resolve discrepancy",
        decided_by="offline-reviewer", decided_at=datetime.now(timezone.utc)))
    statistics = snapshot_decision_statistics(repository, identifier, report)
    assert statistics["rejected"] == 1
    assert statistics["unresolved"] == statistics["blocked"]
    assert statistics["unreviewed"] == statistics["blocked"] - 1
