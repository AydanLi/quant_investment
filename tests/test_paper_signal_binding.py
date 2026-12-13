"""Frozen strategy publication and REPLAY_OPEN evidence boundaries."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from config.settings import Config
from data.calendar import NyseCalendar
from execution.accounting import CorporateActionState, SecurityReceivable
from execution.models import Side
from services.models import PaperCycleStatus
from services.paper_cycle import PaperCycle
from storage.schema import dataset_snapshot_bars, execution_fills, order_intents, paper_accounts, paper_cycles, signal_decisions
from tests.test_paper_cycle import (
    ET, _engine, _execution_snapshot, _initialize_fixture_account, _materialize_open,
    _seal_economic_fixture, _signal_for,
)


def _cycle():
    engine = _engine()
    _initialize_fixture_account(engine)
    return PaperCycle(Config(strategy_version="SV-001"), engine=engine)


RECORDED = datetime(2026, 7, 31, 20, 32, tzinfo=ET)
DRAFT = datetime(2026, 8, 3, 9, 20, tzinfo=ET)
APPROVED = datetime(2026, 8, 3, 9, 24, tzinfo=ET)
OPEN = datetime(2026, 8, 3, 9, 31, tzinfo=ET)


def test_draft_cannot_precede_cycle_recording_or_mutate_account():
    cycle = _cycle()
    engine = cycle.execution.engine
    stored = cycle.persist_decision(_signal_for(engine), recorded_at=DRAFT + timedelta(seconds=1))
    before = cycle.execution.get_account("local-paper")
    with pytest.raises(ValueError, match="precede"):
        cycle.draft_orders(stored.decision.decision_id, reference_prices={},
                           median_daily_dollar_volume={}, verified_at=DRAFT)
    assert cycle.execution.get_account("local-paper") == before
    assert not cycle.execution.list_intents()
    with pytest.raises(ValueError, match="precede"):
        cycle.execution.save_draft_batch([], account=before, paper_cycle_id=stored.paper_cycle_id)
    assert cycle.signals.get_stored_decision(stored.decision.decision_id).cycle_status == PaperCycleStatus.PENDING


@pytest.mark.parametrize("empty", [True, False])
def test_historical_approval_obeys_draft_event_even_for_an_empty_batch(empty):
    cycle = _cycle()
    engine = cycle.execution.engine
    decision = _signal_for(engine, rising=False, cash_only=empty)
    stored = cycle.persist_decision(decision, recorded_at=RECORDED)
    identifier = stored.decision.decision_id
    drafts = cycle.draft_orders(identifier, reference_prices={}, median_daily_dollar_volume={}, verified_at=DRAFT)
    assert bool(drafts) is not empty
    before = cycle.execution.get_account("local-paper")
    with pytest.raises(ValueError, match="precede"):
        cycle.approve(identifier, approved_by="operator", approved_at=DRAFT - timedelta(seconds=1))
    assert cycle.execution.get_account("local-paper") == before
    assert cycle.signals.get_stored_decision(identifier).cycle_status == PaperCycleStatus.DRAFTED
    assert all(order.approved_at is None for order in cycle.execution.list_intents())
    cycle.approve(identifier, approved_by="operator", approved_at=APPROVED)
    with engine.connect() as conn:
        assert conn.scalar(select(paper_cycles.c.updated_at)) == APPROVED.astimezone(timezone.utc).replace(tzinfo=None)


def test_liquidation_approval_must_follow_draft_but_can_precede_the_execution_day():
    from tests.test_remediation_execution import _risk_repo

    engine, repo = _risk_repo(diversified=True)
    cycle = PaperCycle(Config(strategy_version="SV-001"), engine=engine, account_ref="audit")
    at = datetime(2026, 8, 3, 21, tzinfo=ET)
    prices = {"SPY": 80., "BIL": 80.}
    snapshot_id = _execution_snapshot(engine, "2026-08-03", prices)
    cycle.record_close(session="2026-08-03", prices=prices, at=at, source_snapshot_id=snapshot_id)
    batch_id = repo.list_liquidation_batches("audit")[0]["id"]
    with pytest.raises(ValueError, match="precede"):
        cycle.approve_account_liquidation(batch_id, approved_by="operator", approved_at=at - timedelta(seconds=1))
    assert {order.state.value for order in repo.list_intents()} == {"DRAFT"}
    cycle.approve_account_liquidation(batch_id, approved_by="operator", approved_at=at + timedelta(seconds=1))
    assert {order.state.value for order in repo.list_intents()} == {"APPROVED"}


def test_unheld_support_symbol_needs_no_signal_references():
    cycle = _cycle()
    engine = cycle.execution.engine
    with engine.begin() as conn:
        conn.execute(dataset_snapshot_bars.insert().values(
            snapshot_id=1, ticker="XLRE", date="2026-07-31", role="primary", source="tiingo",
            open=30., low=30., high=30., close=30., volume=1_000_000))
    stored = cycle.persist_decision(_signal_for(engine, rising=False), recorded_at=RECORDED)
    assert "XLRE" not in stored.reference_prices
    assert "XLRE" not in stored.median_daily_dollar_volume


def _receivable_cycle(*, delivery_date, sessions):
    cycle = _cycle()
    engine = cycle.execution.engine
    account = cycle.execution.get_account("local-paper")
    receivable = SecurityReceivable("distribution", "XLF", "XLRE", "2026-07-31", 5., delivery_date,
                                   "revision", "issuer", "EXACT_FRACTIONAL")
    state = replace(CorporateActionState.from_dict(account.accounting_state),
                    security_receivables=(receivable,), valuation_prices={"XLRE": 30.}, settled_cash=9850.)
    with engine.begin() as conn:
        conn.execute(paper_accounts.update().values(accounting_state_json=state.to_dict(),
                     available_cash=9850., settled_cash=9850.))
        if sessions:
            history = NyseCalendar().sessions("2026-04-01", "2026-07-31")[-sessions:]
            conn.execute(dataset_snapshot_bars.insert(), [
                dict(snapshot_id=1, ticker="XLRE", date=str(date.date()), role="primary", source="tiingo",
                     open=30., low=30., high=30., close=30., volume=1_000_000) for date in history])
    return cycle, _signal_for(engine, rising=False)


def test_pending_security_needs_snapshot_close_but_no_sale_or_adv():
    # A Saturday delivery becomes effective at Monday close, not Monday open.
    cycle, decision = _receivable_cycle(delivery_date="2026-08-01", sessions=1)
    stored = cycle.persist_decision(decision, recorded_at=RECORDED)
    assert decision.current_weights["XLRE"] == pytest.approx(.015)
    assert "XLRE" not in decision.target_weights
    assert stored.reference_prices["XLRE"] == 30.
    assert "XLRE" not in stored.median_daily_dollar_volume
    identifier = stored.decision.decision_id
    before = cycle.execution.get_account("local-paper")
    with pytest.raises(ValueError, match="XLRE"):
        cycle.draft_orders(identifier, reference_prices={"XLRE": 31.}, median_daily_dollar_volume={}, verified_at=DRAFT)
    assert cycle.execution.get_account("local-paper") == before
    cycle.draft_orders(identifier, reference_prices={}, median_daily_dollar_volume={}, verified_at=DRAFT)
    assert all(order.ticker != "XLRE" for order in cycle.execution.list_intents())
    cycle.approve(identifier, approved_by="operator", approved_at=APPROVED)
    prices = {"BIL": 100., "XLRE": 31.}
    snapshot_id = _execution_snapshot(cycle.execution.engine, "2026-08-03", prices)
    before = cycle.execution.get_account("local-paper")
    with pytest.raises(ValueError, match="XLRE"):
        cycle.materialize_open(identifier, source_snapshot_id=snapshot_id,
                               open_prices={**prices, "XLRE": 50.}, published_at=OPEN)
    assert cycle.execution.get_account("local-paper") == before
    result = cycle.materialize_open(identifier, source_snapshot_id=snapshot_id, open_prices=prices, published_at=OPEN)
    assert result.status == PaperCycleStatus.COMPLETED
    assert result.account.security_receivable_value == pytest.approx(155.)


def test_missing_receivable_snapshot_price_cannot_use_prior_account_mark():
    cycle, decision = _receivable_cycle(delivery_date="2026-08-03", sessions=0)
    with pytest.raises(ValueError, match="XLRE"):
        cycle.persist_decision(decision, recorded_at=RECORDED)
    with cycle.execution.engine.connect() as conn:
        assert conn.scalar(select(paper_cycles.c.id)) is None
        assert conn.scalar(select(signal_decisions.c.id)) is None


def test_deliverable_support_security_is_estimated_and_liquidated_without_buy_eligibility():
    cycle, decision = _receivable_cycle(delivery_date="2026-07-31", sessions=60)
    stored = cycle.persist_decision(decision, recorded_at=RECORDED)
    assert "XLRE" not in decision.target_weights
    assert stored.median_daily_dollar_volume["XLRE"] == 30_000_000
    identifier = stored.decision.decision_id
    cycle.draft_orders(identifier, reference_prices={}, median_daily_dollar_volume={}, verified_at=DRAFT)
    sales = [order for order in cycle.execution.list_intents() if order.ticker == "XLRE"]
    assert len(sales) == 1 and sales[0].side == Side.SELL and sales[0].quantity == 5.
    cycle.approve(identifier, approved_by="operator", approved_at=APPROVED)
    result = _materialize_open(cycle, identifier, open_prices={"BIL": 100., "XLRE": 30.}, published_at=OPEN)
    assert result.status == PaperCycleStatus.COMPLETED
    assert "XLRE" not in result.account.positions
    assert result.account.security_receivable_value == 0.
    # With unchanged execution prices NAV changes only by the two trade costs.
    assert decision.estimated_cost_dollars == pytest.approx(decision.account_nav - result.account.nav)


@pytest.mark.parametrize("change", [
    {"approval_deadline_time_et": "11:30"},
    {"signal_cutoff_time_et": "18:00"},
    {"target_weights": {"XLRE": .35, "BIL": .65}},
    {"target_weights": {"SPY": .25, "BIL": .75}},
    {"dollar_deltas": {"SPY": 9000.}},
    {"estimated_cost_dollars": 0.},
    {"account_captured_at": "2026-07-31T15:00:00-04:00"},
])
def test_direct_publication_rejects_modified_signal_even_with_frozen_runtime(change):
    cycle = _cycle()
    engine = cycle.execution.engine
    decision = _signal_for(engine)
    before = cycle.execution.get_account("local-paper")
    with pytest.raises(ValueError, match="frozen|reproduc|recomput"):
        cycle.signals.save_decision(replace(decision, **change))
    with engine.connect() as conn:
        assert conn.execute(select(signal_decisions)).first() is None
        assert conn.execute(select(paper_cycles)).first() is None
    assert cycle.execution.get_account("local-paper") == before


def test_direct_cycle_rebuilds_even_a_self_consistently_rehashed_decision():
    cycle = _cycle()
    engine = cycle.execution.engine
    saved = cycle.signals.save_decision(_signal_for(engine))
    forged = replace(saved, target_weights={"XLRE": .35, "BIL": .65})
    with engine.begin() as conn:
        conn.execute(signal_decisions.update().values(
            decision_json=forged.immutable_payload(), decision_key=forged.decision_key))
    with pytest.raises(ValueError, match="frozen|reproduc|recomput"):
        cycle.signals.ensure_paper_cycle(saved.decision_id, recorded_at=RECORDED)
    with engine.connect() as conn:
        assert conn.execute(select(paper_cycles)).first() is None


def test_direct_cycle_rejects_a_newer_account_even_with_unchanged_nav():
    cycle = _cycle()
    engine = cycle.execution.engine
    saved = cycle.signals.save_decision(_signal_for(engine, rising=False))
    with engine.begin() as conn:
        conn.execute(paper_accounts.update().values(version=paper_accounts.c.version + 1))
    with pytest.raises(ValueError, match="stale"):
        cycle.signals.ensure_paper_cycle(saved.decision_id, recorded_at=RECORDED)
    with engine.connect() as conn:
        assert conn.execute(select(paper_cycles)).first() is None


def test_sixty_rows_cannot_substitute_for_sixty_complete_exchange_sessions():
    cycle = _cycle()
    engine = cycle.execution.engine
    decision = _signal_for(engine, rising=False)
    with engine.begin() as conn:
        removed = conn.execute(dataset_snapshot_bars.delete().where(
            dataset_snapshot_bars.c.snapshot_id == 1, dataset_snapshot_bars.c.ticker == "BIL",
            dataset_snapshot_bars.c.date == "2026-07-30"))
        assert removed.rowcount == 1
    _seal_economic_fixture(engine, 1)
    with pytest.raises(ValueError, match="60 complete NYSE"):
        cycle.signals.save_decision(decision)
    with engine.connect() as conn:
        assert conn.execute(select(signal_decisions)).first() is None


def test_signal_and_cycle_publish_together_or_not_at_all():
    cycle = _cycle()
    engine = cycle.execution.engine
    decision = _signal_for(engine, rising=False)
    with pytest.raises(ValueError, match="precede"):
        cycle.persist_decision(decision, recorded_at=datetime(2026, 7, 31, 20, 30, tzinfo=ET))
    with engine.connect() as conn:
        assert conn.execute(select(signal_decisions)).first() is None
        assert conn.execute(select(paper_cycles)).first() is None


def test_replay_rejects_corrupt_reference_payload_before_side_effects():
    cycle = _cycle()
    engine = cycle.execution.engine
    stored = cycle.persist_decision(_signal_for(engine, rising=False), recorded_at=RECORDED)
    before = cycle.execution.get_account("local-paper")
    with engine.begin() as conn:
        payload = conn.scalar(select(paper_cycles.c.execution_payload_json))
        payload["SIGNAL"]["adv"]["BIL"] *= 1000
        conn.execute(paper_cycles.update().values(execution_payload_json=payload))
    with pytest.raises(ValueError, match="verified signal inputs"):
        cycle.draft_orders(stored.decision.decision_id, reference_prices={"BIL": 100.},
                           median_daily_dollar_volume={"BIL": 1e11}, verified_at=DRAFT)
    assert cycle.execution.get_account("local-paper") == before
    assert not cycle.execution.list_intents()


@pytest.mark.parametrize("price,adv", [(101., 1e8), (100., 1e9)])
def test_external_draft_inputs_cannot_change_verified_marks_or_adv(price, adv):
    cycle = _cycle()
    engine = cycle.execution.engine
    stored = cycle.persist_decision(_signal_for(engine), recorded_at=RECORDED)
    before = cycle.execution.get_account("local-paper")
    with pytest.raises(ValueError, match="reference|ADV"):
        cycle.draft_orders(stored.decision.decision_id,
            reference_prices={"SPY": price, "BIL": 100.},
            median_daily_dollar_volume={"SPY": adv, "BIL": 1e8}, verified_at=DRAFT)
    assert cycle.execution.get_account("local-paper") == before
    assert not cycle.execution.list_intents()


def test_open_enforces_signal_day_adv_even_if_order_fraction_is_rewritten():
    cycle = _cycle()
    engine = cycle.execution.engine
    decision = _signal_for(engine, rising=False, volume=10_000)
    stored = cycle.persist_decision(decision, recorded_at=RECORDED)
    identifier = stored.decision.decision_id
    cycle.draft_orders(identifier, reference_prices={"BIL": 100.},
                       median_daily_dollar_volume={"BIL": 1e6}, verified_at=DRAFT)
    cycle.approve(identifier, approved_by="operator", approved_at=APPROVED)
    with engine.begin() as conn:
        conn.execute(order_intents.update().values(adv_fraction=.0001))
    with pytest.raises(ValueError, match="ADV"):
        _materialize_open(cycle, identifier, open_prices={"BIL": 102.},
                          published_at=datetime(2026, 8, 3, 9, 31, tzinfo=ET))
    with engine.connect() as conn:
        assert conn.execute(select(execution_fills)).first() is None
