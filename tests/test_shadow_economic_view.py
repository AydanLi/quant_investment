"""The public shadow CLI must replay economic evidence, preserving actual fills."""
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pandas as pd
import pytest
from sqlalchemy import select

from config.settings import Config
from data.calendar import NyseCalendar
from data.economic_view import build_economic_view
from data.models import CorporateAction, ProviderPayload
from data.quality import assess_economic_market_data_quality
from scripts.replay_shadow_account import build_shadow_report
from storage.db import create_all, create_db_engine
from storage.repositories.execution import ExecutionRepository
from storage.repositories.trusted_data import TrustedMarketDataRepository
from storage.schema import (execution_fills, order_intents, paper_accounts, paper_account_actions,
                            strategy_versions, universe_versions)


@pytest.fixture
def shadow_distribution_database(tmp_path):
    path = tmp_path / "original_xlf_account.sqlite"
    engine = create_db_engine("sqlite:///" + path.as_posix())
    create_all(engine)
    repository = TrustedMarketDataRepository(engine=engine)
    dates = NyseCalendar().sessions("2016-09-16", "2016-09-27")
    frame = pd.DataFrame({field: 20.82562 for field in ("Open", "High", "Low", "Close")}, index=dates)
    frame["Volume"] = 1e6
    frame.loc[dates[0], ["Open", "High", "Low", "Close"]] = 25.
    child = frame.copy()
    child[["Open", "High", "Low", "Close"]] = 30.
    secondary_frame = frame.copy()
    secondary_frame.loc[dates[0], ["Open", "High", "Low", "Close"]] = 20.
    original_actions = {
        "primary": CorporateAction("XLF", "2016-09-19", "dividend", cash_amount=4.17438, source="tiingo"),
        "secondary": CorporateAction("XLF", "2016-09-19", "split", split_factor=1.25, source="yahoo"),
    }
    sources = {}
    for role, provider, source_frame in (("primary", "tiingo", frame), ("secondary", "yahoo", secondary_frame)):
        basis = "as_traded" if role == "primary" else "current_share_basis"
        sources[role] = ProviderPayload({"XLF": source_frame, "XLRE": child.copy()}, (original_actions[role],),
            {ticker: {"source": provider, "price_split_basis": basis, "dividend_split_basis": basis}
             for ticker in ("XLF", "XLRE")}, provider)
    event_id = "offline-issuer-XLF-2016"
    documents = [{"source_uri": "https://issuer.example/offline-fixture", "sha256": "a" * 64}]

    def record(kind, identity, terms):
        repository.record_economic_evidence(kind=kind, event_id=identity, terms=terms, documents=documents,
            recorded_by="offline-reviewer", status="VERIFIED", published_at="2016-09-15T12:00:00+00:00")

    record("SECURITY_DISTRIBUTION", event_id, {"ticker": "XLF", "recipient_ticker": "XLRE",
        "ex_date": "2016-09-19", "ratio": .139146, "delivery_date": "2016-09-22",
        "delivery_rule": "WHOLE_SHARES_ONLY", "delivery_source": "offline-issuer-fixture"})
    for role, provider in (("primary", "tiingo"), ("secondary", "yahoo")):
        action = original_actions[role]
        record("PRICE_BASIS", event_id + ":" + role, {"ticker": "XLF", "event_id": event_id,
            "role": role, "provider": provider, "action_mapping": "security_distribution", "target_basis": "as_traded",
            "source_action_keys": [action.action_key], "source_action_revisions": {action.action_key: action.revision_hash},
            "operation": "identity" if role == "primary" else "multiply", "factor": 1. if role == "primary" else 1.25,
            "fields": [] if role == "primary" else ["Open", "High", "Low", "Close"],
            "start_date": "2016-09-16", "end_date": "2016-09-16"})
    record("SECURITY_CASH_SUBSTITUTION", "offline-account-fraction-receipt", {"action_key": event_id,
        "recipient_ticker": "XLRE", "quantity": .9146, "cash_amount": 27.438, "payment_date": "2016-09-26",
        "source": "offline-account-statement", "account_ref": "shadow-XLF"})
    as_of = pd.Timestamp("2016-09-27T21:00:00-04:00")
    view = build_economic_view(sources, repository.list_economic_evidence(), known_at=as_of)
    report = assess_economic_market_data_quality(view, required_tickers=["XLF", "XLRE"],
        config=Config(universe=["XLF"], benchmark="XLF"), as_of=as_of)
    assert report.status.value == "WARNING" and not report.actionable
    assert any(issue.code == "VERIFIED_ECONOMIC_ENCODING" for issue in report.issues)
    primary = sources["primary"]
    snapshot_id = repository.create_snapshot(report, as_of=as_of.isoformat(), start_date="2016-09-16",
        end_date="2016-09-27", bars=primary.bars, actions=primary.actions,
        source_by_ticker={ticker: "tiingo" for ticker in primary.bars}, primary_metadata=primary.metadata,
        secondary_payload=sources["secondary"], economic_binding=view.binding)
    with engine.begin() as conn:
        conn.execute(universe_versions.insert().values(version="UV", effective_date="2016-09-16",
            seed_tickers_json=["XLF"], rules_json={}))
        conn.execute(strategy_versions.insert().values(version="SV", universe_version="UV",
            dataset_snapshot_id=snapshot_id, protocol_json={}))
    ExecutionRepository(engine=engine).initialize_account(account_ref="shadow-XLF", strategy_version="SV",
        initial_cash=10000., at=datetime(2016, 9, 16, 13, tzinfo=timezone.utc))
    with engine.begin() as conn:
        account_id = conn.scalar(select(paper_accounts.c.id).where(paper_accounts.c.account_ref == "shadow-XLF"))
        order_id = conn.execute(order_intents.insert().values(client_order_id="original-XLF-buy", environment="PAPER",
            strategy_version="SV", account_id=account_id, ticker="XLF", side="BUY", status="FILLED",
            quantity=100., filled_quantity=100., limit_price=25.)).inserted_primary_key[0]
        conn.execute(execution_fills.insert().values(order_intent_id=order_id, environment="PAPER",
            broker_execution_id="original-XLF-fill", quantity=100., price=25., commission=1.,
            filled_at=datetime(2016, 9, 16, 14), settlement_date="2016-09-19"))
        state = dict(conn.scalar(select(paper_accounts.c.accounting_state_json).where(paper_accounts.c.id == account_id)))
        state.update(settled_cash=7499., quantities={"XLF": 100.}, average_costs={"XLF": 25.01},
                     last_session="2016-09-27", last_phase="CLOSE")
        conn.execute(paper_accounts.update().where(paper_accounts.c.id == account_id).values(nav=9581.562,
            settled_cash=7499., available_cash=7499., accounting_state_json=state,
            positions_json={"XLF": {"quantity": 100., "mark_price": 20.82562, "average_cost": 25.01},
                            "_meta": {"total_commission": 1.}}))
    with engine.connect() as conn:
        conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")
    engine.dispose()
    return path, int(snapshot_id)


@pytest.fixture
def shadow_distribution_output(shadow_distribution_database, tmp_path):
    database, snapshot_id = shadow_distribution_database
    original_digest = hashlib.sha256(database.read_bytes()).hexdigest()
    output = tmp_path / "shadow.json"
    completed = subprocess.run([sys.executable, "-m", "scripts.replay_shadow_account", "--database", str(database),
        "--account-ref", "shadow-XLF", "--snapshot-id", str(snapshot_id), "--end-session", "2016-09-27",
        "--output", str(output)], cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True)
    assert completed.returncode == 0, completed.stderr
    assert hashlib.sha256(database.read_bytes()).hexdigest() == original_digest
    result = json.loads(output.read_text(encoding="utf-8"))
    assert result["fill_count"] == 1 and result["total_commission"] == 1.
    assert result["original_account_unchanged"] and not result["forward_evidence"]
    return result


def test_shadow_cli_uses_security_entitlements_instead_of_supplier_cash_alias(shadow_distribution_output):
    result = shadow_distribution_output
    assert result["diagnostic_only"] and not result["actionable"]
    assert result["quality_status"] == "WARNING"
    assert "VERIFIED_ECONOMIC_ENCODING" in result["warning_codes"]
    daily = {row["session"]: row for row in result["daily"]}
    assert daily["2016-09-19"]["dividend_receivable"] == 0.
    assert daily["2016-09-19"]["security_receivable_value"] == pytest.approx(417.438)
    assert daily["2016-09-22"]["quantities"]["XLRE"] == 13.
    assert daily["2016-09-22"]["security_receivable_value"] == pytest.approx(27.438)


@pytest.mark.parametrize("status,stale", [("BLOCKED", 0), ("WARNING", 1)])
def test_shadow_cli_rejects_blocked_or_stale_data(shadow_distribution_database, status, stale):
    from storage.schema import dataset_snapshots

    database, snapshot_id = shadow_distribution_database
    engine = create_db_engine("sqlite:///" + database.as_posix())
    try:
        with engine.begin() as conn:
            stored = dataset_snapshots.c.id == snapshot_id
            quality = conn.scalar(select(dataset_snapshots.c.quality_json).where(stored))
            conn.execute(dataset_snapshots.update().where(stored).values(
                status=status, quality_json={**quality, "status": status, "stale_sessions": stale}))
        with pytest.raises(ValueError, match="quality"):
            build_shadow_report(engine, account_ref="shadow-XLF", snapshot_id=snapshot_id,
                                end_session="2016-09-27")
    finally:
        engine.dispose()


def test_shadow_cli_binds_account_cash_substitution_without_replacing_original_fills(shadow_distribution_output):
    result = shadow_distribution_output
    daily = {row["session"]: row for row in result["daily"]}
    assert daily["2016-09-26"]["settled_cash"] == pytest.approx(7526.438)
    assert daily["2016-09-26"]["available_cash"] == 7499.
    assert daily["2016-09-27"]["available_cash"] == pytest.approx(7526.438)
    assert daily["2016-09-27"]["nav"] == pytest.approx(9999.)
    assert daily["2016-09-27"]["security_receivable_value"] == 0.
    assert result["accounting_state"]["security_cash_substitutions"][0]["account_ref"] == "shadow-XLF"


@pytest.mark.parametrize("field", ["security_receivables", "security_deliveries", "security_cash_substitutions"])
@pytest.mark.parametrize("has_original_security_journal", [True, False])
def test_shadow_rejects_security_checkpoint_tampering(
        shadow_distribution_database, field, has_original_security_journal):
    database, snapshot_id = shadow_distribution_database
    engine = create_db_engine("sqlite:///" + database.as_posix())
    try:
        with engine.begin() as conn:
            account = conn.execute(select(paper_accounts)).mappings().one()
            state = dict(account["accounting_state_json"])
            # Checkpoint comparison must preserve every original security fact,
            # independently of the restatement's newly supplied evidence.
            original = {"action_key": "original-security-fact", "recipient_ticker": "XLRE", "quantity": 13.9146}
            state[field] = [original]
            if has_original_security_journal:
                for index, after in enumerate(({}, state)):
                    conn.execute(paper_account_actions.insert().values(account_id=account["id"],
                        action_key=f"original-security-{index}", phase="OPEN", revision_hash="b" * 64,
                        session="2016-09-19", recorded_at=datetime(2016, 9, 19, 13, 30),
                        payload_json={"state_after": after}))
            conn.execute(paper_accounts.update().where(paper_accounts.c.id == account["id"]).values(
                accounting_state_json=state))
        if has_original_security_journal:
            # The newest immutable state, rather than an earlier empty state,
            # must reconcile before the account checkpoint is corrupted.
            result = build_shadow_report(engine, account_ref="shadow-XLF", snapshot_id=snapshot_id,
                                         end_session="2016-09-27")
            assert result["original_journal_reconciled"]
            with engine.begin() as conn:
                state[field] = [{**original, "quantity": 99.}]
                conn.execute(paper_accounts.update().where(paper_accounts.c.id == account["id"]).values(
                    accounting_state_json=state))
        with pytest.raises(ValueError, match="security.*checkpoint"):
            build_shadow_report(engine, account_ref="shadow-XLF", snapshot_id=snapshot_id,
                                end_session="2016-09-27")
    finally:
        engine.dispose()
