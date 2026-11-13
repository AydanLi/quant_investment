from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

import pandas as pd
from sqlalchemy import select

from config.settings import Config
from data.models import DataQualityReport, DataQualityStatus, ProviderPayload
from data.quality import raw_market_data_hash
from scripts.requalify_snapshot import requalify_snapshot
from storage.db import create_all, create_db_engine
from storage.repositories.trusted_data import TrustedMarketDataRepository
from storage.schema import dataset_snapshots


def _bars(values):
    close = pd.Series(
        values,
        index=pd.to_datetime(["2024-01-02", "2024-01-03"]),
        dtype=float,
    )
    return pd.DataFrame(
        {
            "Open": close,
            "High": close,
            "Low": close,
            "Close": close,
            "Volume": 1_000_000.0,
        }
    )


def test_requalification_creates_new_raw_hash_without_mutating_source():
    engine = create_db_engine("sqlite:///:memory:")
    create_all(engine)
    repository = TrustedMarketDataRepository(engine=engine)
    bars = {"SPY": _bars([100.0, 101.0]), "^VIX": _bars([15.0, 16.0])}
    legacy_report = DataQualityReport(
        status=DataQualityStatus.BLOCKED,
        primary_source="tiingo+cboe",
        secondary_source="yahoo+fred_vixcls",
        expected_session="2024-01-03",
        latest_session="2024-01-03",
        stale_sessions=0,
        content_hash="a" * 64,
    )
    secondary = ProviderPayload(
        bars=bars,
        actions=(),
        metadata={ticker: {"source": "yahoo"} for ticker in bars},
        source="yahoo+fred_vixcls",
    )
    legacy_report = replace(legacy_report, raw_data_hash=raw_market_data_hash(
        ProviderPayload(bars, (), {}, "tiingo+cboe"), secondary, hash_model=None))
    source_id = repository.create_snapshot(
        legacy_report,
        as_of="2024-01-03T21:00:00-05:00",
        start_date="2024-01-01",
        end_date=None,
        bars=bars,
        actions=(),
        source_by_ticker={"SPY": "tiingo", "^VIX": "cboe"},
        secondary_payload=secondary,
    )

    new_id, report = requalify_snapshot(
        repository,
        source_id,
        config=Config(universe=["SPY"], start_date="2024-01-01"),
    )

    assert new_id != source_id
    assert report.raw_data_hash
    with engine.connect() as connection:
        rows = connection.execute(
            select(dataset_snapshots).order_by(dataset_snapshots.c.id)
        ).mappings().all()
    assert rows[0]["content_hash"] == "a" * 64
    assert rows[0]["status"] == "BLOCKED"
    assert rows[1]["quality_json"]["raw_data_hash"] == report.raw_data_hash
    assert rows[1]["quality_json"]["source_snapshot_id"] is None



@pytest.mark.parametrize("case,recorded_at,expected_restated", [
    ("late_import", "2024-01-10T12:00:00+00:00", True),
    ("already_recorded", "2024-01-02T12:00:00+00:00", False),
    ("late_revision", "2024-01-10T12:00:00+00:00", True),
])
def test_payment_overlay_uses_actual_record_time_for_restatement_scope(tmp_path, case, recorded_at, expected_restated):
    from data.models import CorporateAction
    from data.payment_evidence import record_payment_evidence, resolve_payment_evidence
    from data.quality import assess_market_data_quality
    from storage.schema import payment_evidence

    engine = create_db_engine("sqlite:///:memory:")
    create_all(engine)
    repository = TrustedMarketDataRepository(engine=engine)
    config = Config(universe=["SPY"])
    action = CorporateAction("SPY", "2024-01-03", "dividend", cash_amount=1.)
    primary = ProviderPayload({"SPY": _bars([100., 100.]), "^VIX": _bars([15., 15.])},
                              (action,), {}, "primary")
    secondary = replace(primary, source="secondary")
    original_as_of = "2024-01-03T21:00:00-05:00"
    original_report = assess_market_data_quality(primary, secondary, required_tickers=["SPY", "^VIX"],
        config=config, as_of=pd.Timestamp(original_as_of))
    source_id = repository.create_snapshot(original_report, as_of=original_as_of,
        start_date="2024-01-02", end_date="2024-01-03", bars=primary.bars, actions=primary.actions,
        source_by_ticker={"SPY": "primary", "^VIX": "primary"}, primary_metadata=primary.metadata,
        secondary_payload=secondary)
    with engine.connect() as connection:
        original_row = dict(connection.execute(select(dataset_snapshots).where(
            dataset_snapshots.c.id == source_id)).mappings().one())
    document = tmp_path / "issuer.txt"
    document.write_text("Issuer payment record, January 10.", encoding="utf-8")
    arguments = dict(source_snapshot_id=source_id, event_key=action.action_key,
        document_path=document, source_uri="https://issuer.test/distributions", recorded_by="operator",
        published_at="2024-01-01T12:00:00Z")
    predecessor = None
    if case == "late_revision":
        with patch("data.payment_evidence.datetime") as clock:
            clock.now.return_value = datetime(2024, 1, 2, 12, tzinfo=timezone.utc)
            predecessor = record_payment_evidence(repository, **arguments, payment_date="2024-01-09")
    with patch("data.payment_evidence.datetime") as clock:
        clock.now.return_value = datetime.fromisoformat(recorded_at)
        evidence_id = record_payment_evidence(repository, **arguments, payment_date="2024-01-10",
                                             supersedes_evidence_id=predecessor)
    # The shared resolver is also called by historical-as-of data loading.
    direct_overlay = resolve_payment_evidence(repository, primary, known_at=original_as_of)
    assert ("research_restatement" in direct_overlay.metadata.get("SPY", {})) is expected_restated
    new_id, report = requalify_snapshot(repository, source_id, config=config, include_payment_evidence=True)
    from data.economic_view import load_economic_view
    raw = repository.verified_snapshot_sources(new_id)["primary"]
    assert raw.actions[0].payment_date is None
    restored = load_economic_view(repository, new_id).primary
    assert restored.actions[0].payment_date == pd.Timestamp("2024-01-10")
    for ticker in restored.bars:
        assert ("research_restatement" in restored.metadata.get(ticker, {})) is expected_restated
        if expected_restated:
            assert restored.metadata[ticker]["research_restatement"]["use_scope"] == "research_only"
    trace = restored.metadata["SPY"]["payment_evidence"]
    assert len(trace) == 1 and trace[0]["evidence_id"] == evidence_id
    assert trace[0]["publication_time"] == "2024-01-01T12:00:00+00:00"
    assert trace[0]["recorded_at"] == recorded_at
    assert trace[0]["selection_known_at"] == pd.Timestamp(original_as_of).tz_convert("UTC").isoformat()
    with engine.connect() as connection:
        record = connection.execute(select(payment_evidence).where(payment_evidence.c.id == evidence_id)).mappings().one()
        assert trace[0]["record_hash"] == record["record_hash"]
        assert trace[0]["document_sha256"] == record["evidence_json"]["document_sha256"]
        assert dict(connection.execute(select(dataset_snapshots).where(
            dataset_snapshots.c.id == source_id)).mappings().one()) == original_row
        assert connection.scalar(select(dataset_snapshots.c.as_of).where(dataset_snapshots.c.id == new_id)) == original_as_of
    assert new_id != source_id and report.raw_data_hash == original_report.raw_data_hash
