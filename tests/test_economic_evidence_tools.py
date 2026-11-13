"""Review tools must preserve the policy and uncertainty of their evidence."""
from unittest.mock import Mock

import numpy as np
import pandas as pd
import pytest

from config.settings import Config
from data.models import ProviderPayload
from data.quality import assess_market_data_quality, build_input_contract
from report.reporter import ReportGenerator
from storage.db import create_all, create_db_engine
from storage.repositories.trusted_data import TrustedMarketDataRepository


def bound_snapshot():
    engine = create_db_engine("sqlite:///:memory:")
    create_all(engine)
    repository = TrustedMarketDataRepository(engine=engine)
    config = Config(universe=["SPY"], source_block_bps=75.)
    dates = pd.to_datetime(["2024-01-04", "2024-01-05"])
    primary = pd.DataFrame({field: [100., 102.] for field in ("Open", "High", "Low", "Close")}, index=dates)
    primary["Volume"] = 1e6
    secondary = primary.copy()
    secondary.loc[dates[-1], ["Open", "High", "Low", "Close"]] = 100.
    left = ProviderPayload({"SPY": primary}, (), {}, "primary")
    right = ProviderPayload({"SPY": secondary}, (), {}, "secondary")
    contract = build_input_contract(config)
    as_of = pd.Timestamp("2024-01-05 21:00", tz="America/New_York")
    report = assess_market_data_quality(left, right, required_tickers=["SPY"], config=config,
                                       as_of=as_of, input_contract=contract)
    snapshot_id = repository.create_snapshot(report, as_of=as_of.isoformat(), start_date="2024-01-04",
        end_date="2024-01-05", bars=left.bars, actions=(), source_by_ticker={"SPY": "primary"},
        secondary_payload=right, input_contract=contract)
    return repository, snapshot_id, report, config


def test_reusable_decision_uses_snapshot_thresholds_without_cli_default():
    from scripts.record_data_quality_decision import record_decision
    repository, snapshot_id, report, _ = bound_snapshot()
    issue = next(item for item in report.issues if item.code == "CROSS_SOURCE_CLOSE_MISMATCH")
    record_decision(repository, snapshot_id=snapshot_id, issue_fingerprint=issue.fingerprint,
        issue_code=issue.code, ticker="SPY", start_date=issue.session, end_date=issue.session,
        normalization={"kind": "issue_exception"}, evidence={"uri": "https://issuer.test/review", "document_sha256": "a" * 64},
        reason="Reviewed original close publication", decided_by="human-reviewer", reusable=True)
    decision = repository.quality_decisions(snapshot_id)[0]
    assert decision.dependency_spec["thresholds"]["source_block_bps"] == 75.


def test_inheritance_cli_uses_snapshot_contract(monkeypatch):
    from scripts import inherit_data_quality_decisions as cli
    repository, snapshot_id, _, _ = bound_snapshot()
    inherit = Mock(return_value=[])
    monkeypatch.setattr(cli, "TrustedMarketDataRepository", lambda **kwargs: repository)
    monkeypatch.setattr(cli, "inherit_quality_decisions", inherit)
    monkeypatch.setattr("sys.argv", ["inherit", "--source-snapshot-id", str(snapshot_id)])
    assert cli.main() == 0
    assert inherit.call_args.kwargs["config"].source_block_bps == 75.


def test_unknown_sell_basis_does_not_shrink_full_trade_metric_sample():
    dates = pd.to_datetime(["2024-01-04", "2024-01-05"])
    portfolio = pd.DataFrame({"equity": [10000., 10000.], "daily_return": [0., 0.], "turnover": 0.}, index=dates)
    orders = pd.DataFrame({"side": ["BUY", "SELL", "SELL"], "realized_pnl": [None, 50., None]})
    result = ReportGenerator(Config()).summarize(portfolio, orders=orders)
    assert np.isnan(result["Sell Order Win Rate"])
    assert np.isnan(result["Profit Factor"])
    assert result["Sell Orders"] == 2
    assert result["Sell Orders with Known P/L"] == 1
    assert result["Sell Orders with Unknown P/L"] == 1
    assert result["Trade P/L Coverage"] == .5
    assert result["Trade P/L Status"] == "INSUFFICIENT_COST_BASIS"


def test_evidence_import_binds_file_hash_and_rejects_false_digest(tmp_path):
    from scripts.import_economic_evidence import import_economic_evidence
    document = tmp_path / "issuer.txt"
    document.write_text("100 shares XLF receive 13.9146 shares XLRE.", encoding="utf-8")
    manifest = {"kind": "SECURITY_DISTRIBUTION", "event_id": "issuer:XLF:2016:XLRE",
        "terms": {"source_ticker": "XLF", "recipient_ticker": "XLRE", "ratio": .139146},
        "documents": [{"path": "issuer.txt", "source_uri": "https://issuer.test/notice"}]}
    repository = Mock()
    repository.record_economic_evidence.return_value = 8
    assert import_economic_evidence(repository, manifest, manifest_directory=tmp_path, recorded_by="collector") == 8
    actual = repository.record_economic_evidence.call_args.kwargs
    assert actual["status"] == "DRAFT"
    assert len(actual["documents"][0]["sha256"]) == 64
    assert "recorded_at" not in actual
    manifest["documents"][0]["sha256"] = "f" * 64
    with pytest.raises(ValueError, match="SHA-256"):
        import_economic_evidence(repository, manifest, manifest_directory=tmp_path, recorded_by="collector")


def test_evidence_manifest_cannot_self_verify_or_backdate(tmp_path):
    from scripts.import_economic_evidence import import_economic_evidence
    manifest = {"kind": "SECURITY_DISTRIBUTION", "event_id": "event", "terms": {},
                "documents": [], "status": "VERIFIED", "recorded_at": "2016-09-01T00:00:00Z"}
    with pytest.raises(ValueError, match="recorded_at|status"):
        import_economic_evidence(Mock(), manifest, manifest_directory=tmp_path, recorded_by="collector")


def test_issue_export_contains_original_values_and_does_not_write_database(tmp_path):
    import hashlib
    from scripts.export_snapshot_issues import export_snapshot_issues
    repository, snapshot_id, report, _ = bound_snapshot()
    path = tmp_path / "snapshot.sqlite"
    import sqlite3
    with repository.engine.connect() as connection, sqlite3.connect(path) as destination:
        connection.connection.driver_connection.backup(destination)
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    result = export_snapshot_issues(path, snapshot_id, as_of="2024-01-05T23:00:00Z")
    issue = next(item for item in result["issues"] if item["code"] == "CROSS_SOURCE_CLOSE_MISMATCH")
    assert issue["raw_values"]["primary"]["bar"]["close"] == 102.
    assert issue["raw_values"]["secondary"]["bar"]["close"] == 100.
    assert issue["fingerprint"] in {item.fingerprint for item in report.issues}
    assert result["summary"]["issue_count"] == 2
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before


def test_completed_sell_batch_does_not_label_pending_security_entitlement_all_cash():
    from services.dashboard_display import account_delivery_status
    account = {"account_ref": "paper", "environment": "paper", "last_valuation_session": "2016-09-19",
        "nav": 10417.438, "settled_cash": 10000., "positions_json": {}, "liquidation_status": "COMPLETED",
        "accounting_state_json": {"security_receivables": [{"recipient_ticker": "XLRE", "quantity": 13.9146}],
                                  "valuation_prices": {"XLRE": 30.}}}
    result = account_delivery_status(account)
    assert result["Current Sell Batch"] == "COMPLETED"
    assert result["Account Cash Status"] == "HOLDINGS_OR_RECEIVABLES_REMAIN"
    assert result["security_receivable_value"] == pytest.approx(417.438)
    assert result["security_receivable_quantities"] == {"XLRE": 13.9146}


def test_provider_evidence_has_separate_revision_chains_for_same_distribution(tmp_path):
    from scripts.import_economic_evidence import import_economic_evidence
    repository, _, _, _ = bound_snapshot()
    (tmp_path / "provider.txt").write_text("Provider document for review", encoding="utf-8")
    identifiers = []
    for role, provider in (("primary", "tiingo"), ("secondary", "yahoo")):
        manifest = {"kind": "PRICE_BASIS", "event_id": f"XLF2016:{role}:{provider}",
            "terms": {"event_id": "XLF2016", "role": role, "provider": provider, "factor": None},
            "documents": [{"path": "provider.txt", "source_uri": f"https://{provider}.test/definition"}]}
        identifier = import_economic_evidence(repository, manifest, manifest_directory=tmp_path, recorded_by="collector")
        assert identifier == import_economic_evidence(repository, manifest, manifest_directory=tmp_path, recorded_by="collector")
        identifiers.append(identifier)
    assert len(set(identifiers)) == 2
    records = repository.list_economic_evidence()
    assert all(row["status"] == "DRAFT" and row["supersedes_id"] is None for row in records)
    assert {row["terms_json"]["event_id"] for row in records} == {"XLF2016"}


@pytest.mark.parametrize("evidence_flag", ["--include-economic-evidence", "--include-payment-evidence"])
def test_requalification_cli_explicit_cutoff_never_claims_forward_evidence_without_changes(
    monkeypatch, capsys, evidence_flag
):
    import json
    from scripts import requalify_snapshot as cli

    engine = create_db_engine("sqlite:///:memory:")
    create_all(engine)
    repository = TrustedMarketDataRepository(engine=engine)
    config = Config(universe=["SPY"], start_date="2024-01-04", end_date="2024-01-05")
    dates = pd.to_datetime(["2024-01-04", "2024-01-05"])
    frame = pd.DataFrame({field: [100., 101.] for field in ("Open", "High", "Low", "Close")}, index=dates)
    frame["Volume"] = 1e6
    bars = {"SPY": frame, "^VIX": frame.copy()}
    primary = ProviderPayload(bars, (), {}, "primary")
    secondary = ProviderPayload(bars, (), {}, "secondary")
    contract = build_input_contract(config)
    as_of = pd.Timestamp("2024-01-05T21:00:00-05:00")
    report = assess_market_data_quality(primary, secondary, required_tickers=contract["required_tickers"],
                                       config=config, as_of=as_of, input_contract=contract)
    snapshot_id = repository.create_snapshot(report, as_of=as_of.isoformat(), start_date=config.start_date,
        end_date=config.end_date, bars=bars, actions=(), source_by_ticker={ticker: "primary" for ticker in bars},
        secondary_payload=secondary, input_contract=contract)
    monkeypatch.setattr(cli, "create_db_engine", lambda database_url: engine)
    monkeypatch.setattr("sys.argv", ["requalify", "--source-snapshot-id", str(snapshot_id),
        evidence_flag, "--evidence-known-at", "2024-01-08T12:00:00+00:00"])

    assert cli.main() == 0
    result = json.loads(capsys.readouterr().out)
    assert result["new_snapshot_id"] != snapshot_id
    assert result["input_purpose"] == "RESTATED_RESEARCH"
    assert result["research_role"] == "RESTATED_RESEARCH"
    assert result["historical_forward_evidence"] is False
    assert result["requires_replay_before_ex_date"] is False
    assert result["earliest_affected_ex_date"] is None
    assert repository.snapshot_contract(snapshot_id)["purpose"] == "FORMAL_DATA"
