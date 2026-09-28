"""Read-only shadow replay must use a complete recorded execution journal."""
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

import pandas as pd
import pytest
from sqlalchemy import create_engine, select

from config.settings import Config
from data.models import CorporateAction, ProviderPayload
from data.quality import assess_market_data_quality
from scripts.replay_shadow_account import build_shadow_report
from storage.db import create_all, create_db_engine
from storage.repositories.execution import ExecutionRepository
from storage.repositories.trusted_data import TrustedMarketDataRepository
from storage.schema import (execution_fills, order_intents, paper_accounts, paper_cash_movements,
                            strategy_versions, universe_versions)


@pytest.fixture
def recorded_account(tmp_path):
    database = tmp_path / "actual_journal.sqlite"
    engine = create_db_engine("sqlite:///" + database.as_posix())
    create_all(engine)
    repository = TrustedMarketDataRepository(engine=engine)
    dates = pd.to_datetime(["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05", "2024-01-08"])
    frame = pd.DataFrame({"Open": 100., "High": 100., "Low": 100., "Close": 100., "Volume": 1_000_000.}, index=dates)
    action = CorporateAction("SPY", pd.Timestamp("2024-01-03"), "dividend", cash_amount=1.,
        payment_date=pd.Timestamp("2024-01-05"), payment_source="issuer_evidence:synthetic")
    metadata = {"SPY": {"research_restatement": {"role": "RESTATED_RESEARCH", "use_scope": "research_only"}}}
    primary = ProviderPayload({"SPY": frame}, (action,), metadata, "primary")
    secondary = ProviderPayload({"SPY": frame}, (action,), {}, "secondary")
    report = assess_market_data_quality(primary, secondary, required_tickers=["SPY"],
        config=Config(universe=["SPY"]), as_of=pd.Timestamp("2024-01-08T21:00:00-05:00"))
    assert report.actionable
    snapshot_id = repository.create_snapshot(report, as_of="2024-01-08T21:00:00-05:00",
        start_date="2024-01-02", end_date="2024-01-08", bars=primary.bars, actions=primary.actions,
        source_by_ticker={"SPY": "primary"}, primary_metadata=primary.metadata, secondary_payload=secondary)
    with engine.begin() as connection:
        connection.execute(universe_versions.insert().values(version="UV", effective_date="2024-01-02",
            seed_tickers_json=["SPY"], rules_json={}))
        connection.execute(strategy_versions.insert().values(version="SV", universe_version="UV",
            dataset_snapshot_id=snapshot_id, protocol_json={}))
    ExecutionRepository(engine=engine).initialize_account(account_ref="recorded", strategy_version="SV",
        initial_cash=10000., at=datetime(2024, 1, 2, 14, tzinfo=timezone.utc))
    with engine.begin() as connection:
        account_id = connection.scalar(select(paper_accounts.c.id).where(paper_accounts.c.account_ref == "recorded"))
        records = [("BUY", 100., 10., 100., 1., datetime(2024, 1, 2, 15), "2024-01-03"),
                   ("SELL", 10., 10., 101., 2., datetime(2024, 1, 4, 16), "2024-01-05")]
        for index, (side, requested, filled, price, commission, at, due) in enumerate(records):
            order_id = connection.execute(order_intents.insert().values(client_order_id=f"recorded-{index}",
                environment="PAPER", strategy_version="SV", status="CANCELED" if requested != filled else "FILLED",
                ticker="SPY", side=side, quantity=requested, filled_quantity=filled, limit_price=price,
                account_id=account_id)).inserted_primary_key[0]
            connection.execute(execution_fills.insert().values(order_intent_id=order_id, environment="PAPER",
                filled_at=at, quantity=filled, price=price, commission=commission,
                broker_execution_id=f"actual-fill-{index}", settlement_date=due))
            cash_amount = (-filled * price if side == "BUY" else filled * price) - commission
            connection.execute(paper_cash_movements.insert().values(
                movement_key=f"FILL:PAPER:actual-fill-{index}", account_id=account_id,
                order_intent_id=order_id, amount=cash_amount, trade_date=at.date().isoformat(),
                settlement_date=due, status="SETTLED", created_at=at,
                settled_at=datetime.fromisoformat(due)))
        # Original facts contain only the two trades. The newly supplied issuer
        # evidence belongs to the shadow snapshot and must not alter this ledger.
        state = dict(connection.scalar(select(paper_accounts.c.accounting_state_json).where(
            paper_accounts.c.id == account_id)))
        state.update(settled_cash=10007., quantities={}, last_session="2024-01-08", last_phase="CLOSE")
        connection.execute(paper_accounts.update().where(paper_accounts.c.id == account_id).values(
            nav=10007., settled_cash=10007., available_cash=10007.,
            positions_json={"_meta": {"total_commission": 3.}}, accounting_state_json=state,
            last_valuation_session="2024-01-08", updated_at=datetime(2024, 1, 8, 21)))
    with engine.connect() as connection:
        connection.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")
    engine.dispose()
    return database, int(snapshot_id)


def read_only_engine(database):
    return create_engine("sqlite://", creator=lambda: sqlite3.connect(database.as_uri() + "?mode=ro", uri=True))


def test_shadow_uses_recorded_partial_fill_quantities_and_costs(recorded_account):
    database, snapshot_id = recorded_account
    engine = read_only_engine(database)
    try:
        original = ExecutionRepository(engine=engine).get_account("recorded")
        assert original.settled_cash == original.available_cash == original.nav == 10007.
        assert original.positions == {}
        assert original.total_commission == 3.
        assert original.dividend_receivable == 0.
        result = build_shadow_report(engine, account_ref="recorded", snapshot_id=snapshot_id, end_session="2024-01-08")
    finally:
        engine.dispose()
    assert result["fill_count"] == 2
    assert result["total_commission"] == 3.
    # The canceled buy requested 100 shares, but the actual journal contains 10.
    assert result["daily"][0]["quantities"] == {"SPY": 10.}
    assert result["daily"][3]["available_cash"] == 10007.
    assert result["daily"][-1]["available_cash"] == result["daily"][-1]["nav"] == 10017.
    assert result["daily"][-1]["quantities"] == {}
    assert result["evidence_role"] == "RESTATED_SHADOW_ACCOUNT"
    assert result["forward_evidence"] is False


def test_shadow_cli_preserves_the_source_database_bytes(recorded_account, tmp_path):
    database, snapshot_id = recorded_account
    before = hashlib.sha256(database.read_bytes()).hexdigest()
    destination = tmp_path / "shadow.json"
    completed = subprocess.run([sys.executable, "-m", "scripts.replay_shadow_account", "--database", str(database),
        "--account-ref", "recorded", "--snapshot-id", str(snapshot_id), "--end-session", "2024-01-08",
        "--output", str(destination)], cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True)
    assert completed.returncode == 0, completed.stderr
    assert hashlib.sha256(database.read_bytes()).hexdigest() == before
    result = json.loads(destination.read_text(encoding="utf-8"))
    assert result["original_account_unchanged"] is True
    assert result["fill_count"] == 2


def test_shadow_rejects_missing_execution_rows(recorded_account):
    database, snapshot_id = recorded_account
    with sqlite3.connect(database) as connection:
        # Keep the order's authoritative filled_quantity=10; lose its journal row.
        connection.execute("DELETE FROM execution_fills WHERE broker_execution_id = ?", ("actual-fill-1",))
    engine = read_only_engine(database)
    try:
        with pytest.raises(ValueError, match="fill|journal|quantity"):
            build_shadow_report(engine, account_ref="recorded", snapshot_id=snapshot_id, end_session="2024-01-08")
    finally:
        engine.dispose()


def test_shadow_rejects_entire_trade_history_missing_from_changed_cash_account(recorded_account):
    database, snapshot_id = recorded_account
    with sqlite3.connect(database) as connection:
        # Lose all trade facts, not only a fill whose surviving order exposes it.
        connection.execute("DELETE FROM paper_cash_movements")
        connection.execute("DELETE FROM execution_fills")
        connection.execute("DELETE FROM order_intents")
        assert connection.execute("SELECT settled_cash FROM paper_accounts").fetchone()[0] == 10007.
    engine = read_only_engine(database)
    try:
        with pytest.raises(ValueError, match="journal|cash|account"):
            build_shadow_report(engine, account_ref="recorded", snapshot_id=snapshot_id, end_session="2024-01-08")
    finally:
        engine.dispose()


def test_shadow_rejects_entire_trade_history_missing_from_account_with_holdings(recorded_account):
    database, snapshot_id = recorded_account
    with sqlite3.connect(database) as connection:
        connection.execute("DELETE FROM paper_cash_movements")
        connection.execute("DELETE FROM execution_fills")
        connection.execute("DELETE FROM order_intents")
        # Match funding cash and zero fees to isolate the unexplained holdings.
        # No journal authorizes the shares, even though aggregate cash matches.
        state = json.loads(connection.execute("SELECT accounting_state_json FROM paper_accounts").fetchone()[0])
        state.update(settled_cash=10000., quantities={"SPY": 10.})
        positions = {"SPY": {"quantity": 10., "mark_price": 100., "average_cost": 100.},
                     "_meta": {"total_commission": 0.}}
        connection.execute("UPDATE paper_accounts SET nav=?, settled_cash=?, available_cash=?, positions_json=?, accounting_state_json=?",
                           (11000., 10000., 10000., json.dumps(positions), json.dumps(state)))
    engine = read_only_engine(database)
    try:
        with pytest.raises(ValueError, match="journal|position|account"):
            build_shadow_report(engine, account_ref="recorded", snapshot_id=snapshot_id, end_session="2024-01-08")
    finally:
        engine.dispose()
