from datetime import datetime

import pytest
from sqlalchemy import select

from config.settings import Config
from risk.controls import evaluate_account_risk
from services.paper_cycle import PaperCycle
from tests.test_paper_cycle import ET, _execution_snapshot, _prepare_cycle, _engine, _materialize_open
from tests.test_remediation_execution import _risk_repo, _mark
from tests.test_paper_cycle import _decision, _draft_orders
from dataclasses import replace


def test_intraday_high_does_not_change_formal_close_high_water():
    _, repo = _risk_repo()
    marked = _mark(repo, "2026-08-03", 10, {"SPY": 120})
    assert marked.high_water == 10000
    later = _mark(repo, "2026-08-03", 11, {"SPY": 100})
    assert "DRAWDOWN_HALTED" not in later.halt_reasons


def test_close_drawdown_creates_account_liquidation_without_monthly_decision():
    engine, repo = _risk_repo()
    cycle = PaperCycle(Config(strategy_version="SV-001"), engine=engine, account_ref="audit",
                       notifier=lambda *_: pytest.fail("Notification must not run on the close path"))
    cycle.record_close(session="2026-08-03", prices={"SPY": 80},
        at=datetime(2026, 8, 3, 21, tzinfo=ET),
        source_snapshot_id=_execution_snapshot(engine, "2026-08-03", {"SPY": 80}))
    orders = repo.list_intents()
    assert len(orders) == 1
    assert orders[0].signal_decision_id is None
    assert orders[0].quantity == 100
    assert orders[0].liquidation_batch_id is not None


def test_budget_rejection_expires_entire_batch_and_preserves_approved_quantity():
    engine = _engine()
    cycle, decision_id = _prepare_cycle(engine)
    before = cycle.execution.list_intents()
    with pytest.raises(ValueError, match="basket exceeds"):
        _materialize_open(cycle, decision_id, open_prices={"SPY": 400, "BIL": 400},
                          published_at=datetime(2026, 8, 3, 9, 31, tzinfo=ET))
    after = cycle.execution.list_intents()
    assert {o.state.value for o in after} == {"MISSED"}
    assert [o.quantity for o in after] == [o.quantity for o in before]
    assert cycle.signals.get_stored_decision(decision_id).cycle_status.value == "MISSED"


@pytest.mark.parametrize("open_price,drawdown", [(80, False), (50, True)])
def test_halted_monthly_batch_sells_trusted_holdings_cancels_bil_buy_and_reserves_only_residual(open_price, drawdown):
    engine, repo = _risk_repo(diversified=True)
    cycle = PaperCycle(Config(strategy_version="SV-001"), engine=engine, account_ref="audit", notifier=lambda *_: "unused")
    decision = replace(_decision(repo.get_account("audit")), target_weights={"BIL": 1.},
        current_weights={"SPY": .35, "BIL": .65}, weight_deltas={"SPY": -.35, "BIL": .35},
        dollar_deltas={"SPY": -3500, "BIL": 3500})
    stored = cycle.persist_decision(decision, recorded_at=datetime(2026, 7, 31, 22, tzinfo=ET))
    _draft_orders(cycle, stored.decision.decision_id, reference_prices={"SPY": 100, "BIL": 100},
        median_daily_dollar_volume={"SPY": 1e8, "BIL": 1e8}, verified_at=datetime(2026, 8, 3, 9, 20, tzinfo=ET))
    cycle.approve(stored.decision.decision_id, approved_by="operator", approved_at=datetime(2026, 8, 3, 9, 24, tzinfo=ET))
    result = _materialize_open(cycle, stored.decision.decision_id, open_prices={"SPY": open_price, "BIL": 100},
        published_at=datetime(2026, 8, 3, 9, 31, tzinfo=ET))
    assert result.status.value == "CANCELED"
    orders = repo.list_intents(paper_cycle_id=stored.paper_cycle_id)
    assert {(order.ticker, order.side.value, order.state.value) for order in orders} == {
        ("SPY", "SELL", "FILLED"), ("BIL", "BUY", "CANCELED")}
    assert set(result.account.positions) == {"BIL"}
    assert result.account.positions["BIL"].quantity == 65
    batches = repo.list_liquidation_batches("audit")
    if drawdown:
        assert len(batches) == 1
        liquidation = repo.list_intents(liquidation_batch_id=batches[0]["id"])
        assert [(order.ticker, order.quantity) for order in liquidation] == [("BIL", 65)]
    else:
        assert batches == ()


def test_multiple_liquidation_legs_expire_atomically_and_redraft_all_remaining_holdings():
    engine, repo = _risk_repo(diversified=True)
    cycle = PaperCycle(Config(strategy_version="SV-001"), engine=engine, account_ref="audit")
    cycle.record_close(session="2026-08-03", prices={"SPY": 80, "BIL": 80}, at=datetime(2026, 8, 3, 21, tzinfo=ET),
        source_snapshot_id=_execution_snapshot(engine, "2026-08-03", {"SPY": 80, "BIL": 80}))
    batch_id = repo.list_liquidation_batches("audit")[0]["id"]
    with pytest.raises(ValueError, match="deadline"):
        cycle.approve_account_liquidation(batch_id, approved_by="operator", approved_at=datetime(2026, 8, 4, 9, 25, tzinfo=ET))
    assert {order.state.value for order in repo.list_intents(liquidation_batch_id=batch_id)} == {"MISSED"}
    created = cycle.redraft_account_liquidation(batch_id, reference_prices={"SPY": 80, "BIL": 80},
        requested_by="operator", reason="Missed approval window", requested_at=datetime(2026, 8, 4, 10, tzinfo=ET))
    assert len(created) == 2
    newest = repo.list_liquidation_batches("audit")[-1]
    assert newest["execution_session"] == "2026-08-05"
    assert newest["supersedes_batch_id"] == batch_id


def test_naive_public_execution_timestamp_is_rejected_without_mutation():
    _, repo = _risk_repo()
    before = repo.get_account("audit")
    with pytest.raises(ValueError, match="UTC offset"):
        repo.mark_account("audit", prices={"SPY": 80}, valuation_session="2026-08-03",
            at=datetime(2026, 8, 3, 12), drawdown_limit=.15, daily_loss_limit=.05)
    assert repo.get_account("audit") == before


def test_approval_failure_rolls_back_every_leg_and_received_timestamp(monkeypatch):
    from storage.schema import execution_batch_events, order_intents
    engine = _engine()
    cycle, decision_id = _prepare_cycle(engine)
    # Create a fresh batch in DRAFT rather than changing an approved authorization.
    cycle.cancel_batch(decision_id=decision_id, requested_by="operator", reason="test setup",
                       at=datetime(2026, 8, 3, 9, 24, tzinfo=ET))
    engine, repo = _risk_repo(diversified=True)
    cycle = PaperCycle(Config(strategy_version="SV-001"), engine=engine, account_ref="audit")
    cycle.record_close(session="2026-08-03", prices={"SPY": 80, "BIL": 80}, at=datetime(2026, 8, 3, 21, tzinfo=ET),
        source_snapshot_id=_execution_snapshot(engine, "2026-08-03", {"SPY": 80, "BIL": 80}))
    batch_id = repo.list_liquidation_batches("audit")[0]["id"]
    def fail_cas(*args, **kwargs):
        raise RuntimeError("injected account conflict")
    monkeypatch.setattr(cycle.execution, "_update_account", fail_cas)
    with pytest.raises(RuntimeError, match="injected"):
        cycle.approve_account_liquidation(batch_id, approved_by="operator", approved_at=datetime(2026, 8, 4, 9, 24, tzinfo=ET))
    assert {order.state.value for order in repo.list_intents(liquidation_batch_id=batch_id)} == {"DRAFT"}
    with engine.connect() as conn:
        assert set(conn.execute(select(order_intents.c.approved_received_at)).scalars()) == {None}
        assert conn.execute(select(execution_batch_events).where(execution_batch_events.c.operation == "APPROVE")).first() is None


def test_prospective_approval_cannot_backdate_actual_received_time():
    from storage.schema import validation_runs
    engine, repo = _risk_repo(diversified=True)
    cycle = PaperCycle(Config(strategy_version="SV-001"), engine=engine, account_ref="audit")
    cycle.initialize_account(strategy_version="SV-001", observation_mode="PROSPECTIVE")
    cycle.record_close(session="2026-08-03", prices={"SPY": 80, "BIL": 80}, at=datetime(2026, 8, 3, 21, tzinfo=ET),
        source_snapshot_id=_execution_snapshot(engine, "2026-08-03", {"SPY": 80, "BIL": 80}))
    batch_id = repo.list_liquidation_batches("audit")[0]["id"]
    with pytest.raises(ValueError, match="deadline"):
        cycle.approve_account_liquidation(batch_id, approved_by="operator", approved_at=datetime(2026, 8, 4, 9, 24, tzinfo=ET))
    assert {order.state.value for order in repo.list_intents(liquidation_batch_id=batch_id)} == {"MISSED"}


def test_unlinked_draft_cannot_record_a_fill_fact():
    from execution.models import BrokerEnvironment, ExecutionFill, OrderIntent, Quote, Side
    from storage.schema import execution_fills
    _, repo = _risk_repo()
    at = datetime(2026, 8, 3, 9, 31, tzinfo=ET)
    order = OrderIntent("unlinked", BrokerEnvironment.PAPER, "SV-001", "2026-07-31", "SPY", Side.SELL,
        1, 100, Quote("SPY", 100, 100, at), .000001, 0, created_at=at)
    order_id = repo.save_intent(order)
    with pytest.raises(ValueError, match="SUBMITTED"):
        repo.save_fill(order_id, ExecutionFill("unlinked", "unlinked-fill", at, 1, 100, 0, 0, "2026-08-04"))
    with repo.engine.connect() as conn:
        assert conn.execute(select(execution_fills)).first() is None


def test_outbox_claims_exclude_other_workers_and_backoff_does_not_starve_new_incident():
    engine, repo = _risk_repo()
    first = repo.record_incident(strategy_version="SV-001", account_ref="audit", code="FIRST", severity="HIGH",
        trigger_value=None, details={})
    claimed = repo.claim_notifications(claim_token="worker-one")
    assert first in {item.incident_id for item in claimed}
    assert repo.claim_notifications(claim_token="worker-two") == ()
    repo.mark_notification_failed(first, "offline", claim_token="worker-one")
    second = repo.record_incident(strategy_version="SV-001", account_ref="audit", code="SECOND", severity="CRITICAL",
        trigger_value=None, details={})
    assert [item.incident_id for item in repo.claim_notifications(claim_token="worker-two")] == [second]


def test_reconciliation_lock_can_be_cleared_without_clearing_daily_loss():
    from execution.oms import reconcile_account
    from execution.models import AccountSnapshot, BrokerPosition
    _, repo = _risk_repo(diversified=True)
    _mark(repo, "2026-08-03", 10, {"SPY": 80, "BIL": 100})
    locked = repo.set_account_risk_state("audit", "RECONCILIATION_HALTED", at=datetime(2026, 8, 3, 10, tzinfo=ET))
    expected = AccountSnapshot("audit", 9300, 0, 0, 0,
        {"SPY": BrokerPosition("SPY", 35, 2800), "BIL": BrokerPosition("BIL", 65, 6500)},
        datetime(2026, 8, 3, 10, tzinfo=ET))
    result = reconcile_account(account=locked, expected_account=expected,
        reconciled_at=datetime(2026, 8, 3, 10, 1, tzinfo=ET))
    assert result.matched
    reconciliation_id = repo.save_reconciliation(account_ref="audit", nav=9300, result=result)
    recovered = repo.authorize_risk_recovery(account_ref="audit", reconciliation_id=reconciliation_id,
        authorized_by="risk-operator", note="Independent holding and cash journal matched",
        at=datetime(2026, 8, 3, 10, 2, tzinfo=ET), reasons=("RECONCILIATION_HALTED",))
    assert recovered.halt_reasons == ("DAILY_LOSS_HALTED",)


def test_partial_liquidation_cancel_and_redraft_preserves_facts_and_reserves_only_remaining_quantity():
    from execution.adapters import InMemoryPaperBroker
    from execution.oms import OrderManagementSystem
    from execution.models import ExecutionFill, Quote
    from storage.schema import execution_fills
    engine, repo = _risk_repo(diversified=True)
    cycle = PaperCycle(Config(strategy_version="SV-001"), engine=engine, account_ref="audit")
    cycle.record_close(session="2026-08-03", prices={"SPY": 80, "BIL": 80}, at=datetime(2026, 8, 3, 21, tzinfo=ET),
        source_snapshot_id=_execution_snapshot(engine, "2026-08-03", {"SPY": 80, "BIL": 80}))
    batch_id = repo.list_liquidation_batches("audit")[0]["id"]
    cycle.approve_account_liquidation(batch_id, approved_by="operator", approved_at=datetime(2026, 8, 4, 9, 24, tzinfo=ET))
    at = datetime(2026, 8, 4, 9, 31, tzinfo=ET)
    oms = OrderManagementSystem(cycle.config, InMemoryPaperBroker(repo.get_account("audit"),
        {ticker: Quote(ticker, 80, 80, at) for ticker in ("SPY", "BIL")}), repository=repo)
    order = next(item for item in repo.list_intents(liquidation_batch_id=batch_id) if item.ticker == "SPY")
    oms.submit(order.client_order_id)
    oms.record_fill(order.client_order_id, ExecutionFill(order.client_order_id, "partial-liq", at, 10, 80, 1, 0, "2026-08-05"), account_ref="audit")
    cycle.redraft_account_liquidation(batch_id, reference_prices={"SPY": 80, "BIL": 80}, requested_by="operator",
        reason="Cancel remaining authorization and reapprove next session", requested_at=datetime(2026, 8, 4, 10, tzinfo=ET))
    old = repo.get_intent(order.client_order_id)
    assert (old.state.value, old.quantity, old.filled_quantity) == ("CANCELED", 35, 10)
    newest = repo.list_liquidation_batches("audit")[-1]
    assert {item.ticker: item.quantity for item in repo.list_intents(liquidation_batch_id=newest["id"])} == {"SPY": 25, "BIL": 65}
    with engine.connect() as conn:
        assert len(conn.execute(select(execution_fills)).all()) == 1


@pytest.mark.parametrize("operation", ["known", "execution", "actions", "close"])
@pytest.mark.parametrize("scope", [{"use_scope": "research_only"}, {"role": "RESTATED_RESEARCH"}])
def test_restatement_snapshot_never_enters_paper(operation, scope):
    from storage.schema import dataset_snapshots
    engine, repo = _risk_repo()
    snapshot_id = _execution_snapshot(engine, "2026-08-03", {"SPY": 80})
    with engine.begin() as conn:
        conn.execute(dataset_snapshots.update().where(dataset_snapshots.c.id == snapshot_id).values(
            source_metadata_json={"primary": {"SPY": {"research_restatement": scope}}}))
    before = repo.get_account("audit")
    cycle = PaperCycle(Config(strategy_version="SV-001"), engine=engine, account_ref="audit")
    at = datetime(2026, 8, 3, 21, tzinfo=ET)
    with pytest.raises(ValueError, match="research-only"):
        if operation == "known":
            repo.verify_known_snapshot(snapshot_id, known_at=at)
        elif operation == "execution":
            repo.verify_execution_snapshot(snapshot_id, session="2026-08-03", tickers=("SPY",))
        elif operation == "actions":
            cycle.process_actions(session="2026-08-03", at=at, source_snapshot_id=snapshot_id)
        else:
            cycle.record_close(session="2026-08-03", prices={"SPY": 80}, at=at, source_snapshot_id=snapshot_id)
    assert repo.get_account("audit") == before


@pytest.mark.parametrize("operation", ["draft", "approve", "materialize", "oms_draft", "oms_submit"])
def test_restatement_signal_cannot_use_clean_execution_snapshot(operation):
    from storage.schema import dataset_snapshots

    engine, repo = _risk_repo(diversified=True)
    cycle = PaperCycle(Config(strategy_version="SV-001"), engine=engine, account_ref="audit")
    stored = cycle.persist_decision(
        _decision(repo.get_account("audit")),
        recorded_at=datetime(2026, 7, 31, 22, tzinfo=ET),
    )
    decision_id = stored.decision.decision_id
    clean_snapshot = _execution_snapshot(engine, "2026-07-31", {"SPY": 100, "BIL": 100})
    draft_arguments = dict(
        reference_prices={"SPY": 100, "BIL": 100},
        median_daily_dollar_volume={"SPY": 1e8, "BIL": 1e8},
        verified_at=datetime(2026, 8, 3, 9, 20, tzinfo=ET),
        source_snapshot_id=clean_snapshot,
    )
    if operation in {"approve", "materialize", "oms_submit"}:
        cycle.draft_orders(decision_id, **draft_arguments)
    if operation in {"materialize", "oms_submit"}:
        cycle.approve(decision_id, approved_by="operator", approved_at=datetime(2026, 8, 3, 9, 24, tzinfo=ET))

    # Model a previously persisted decision whose source scope was not checked.
    # A new, clean execution snapshot cannot replace its research-only inputs.
    with engine.begin() as conn:
        conn.execute(dataset_snapshots.update().where(
            dataset_snapshots.c.id == stored.decision.dataset_snapshot_id,
        ).values(source_metadata_json={"primary": {"SPY": {"research_restatement": {
            "role": "RESTATED_RESEARCH", "use_scope": "research_only",
        }}}}))
    before_account = repo.get_account("audit")
    before_orders = repo.list_intents()
    before_cycle = cycle.signals.get_stored_decision(decision_id).cycle_status
    with pytest.raises(ValueError, match="research-only"):
        if operation == "draft":
            cycle.draft_orders(decision_id, **draft_arguments)
        elif operation == "approve":
            cycle.approve(decision_id, approved_by="operator", approved_at=datetime(2026, 8, 3, 9, 24, tzinfo=ET))
        elif operation == "materialize":
            _materialize_open(cycle, decision_id, open_prices={"SPY": 100, "BIL": 100},
                published_at=datetime(2026, 8, 3, 9, 31, tzinfo=ET))
        else:
            from execution.adapters import InMemoryPaperBroker
            from execution.models import Quote
            from execution.oms import OrderManagementSystem
            from execution.pretrade import verify_replay_pre_open

            at = datetime(2026, 8, 3, 9, 20, tzinfo=ET)
            quotes = {ticker: Quote(ticker, 100, 100, at) for ticker in ("SPY", "BIL")}
            oms = OrderManagementSystem(cycle.config, InMemoryPaperBroker(before_account, quotes), repository=repo)
            if operation == "oms_draft":
                verification = verify_replay_pre_open(decision=stored.decision, verified_at=at,
                    account=before_account, reference_prices={"SPY": 100, "BIL": 100})
                oms.create_drafts(stored.decision, quotes=quotes, account=before_account,
                    median_daily_dollar_volume={"SPY": 1e8, "BIL": 1e8}, verification=verification,
                    paper_cycle_id=stored.paper_cycle_id, execution_model="REPLAY_OPEN")
            else:
                oms.submit(before_orders[0].client_order_id)
    assert repo.get_account("audit") == before_account
    assert repo.list_intents() == before_orders
    assert cycle.signals.get_stored_decision(decision_id).cycle_status == before_cycle


@pytest.mark.parametrize("invalid_evidence", ["signal", "execution", "late_receipt", "late_receipt_without_fill", "no_trade"])
def test_invalid_persisted_evidence_is_excluded_from_forward_admission(invalid_evidence):
    from datetime import timedelta
    from research.paper_admission import evaluate_persisted_paper_admission
    from storage.schema import (dataset_snapshots, execution_fills, order_intents,
        paper_cycles, reconciliations, signal_decisions, validation_runs)
    from tests.test_remediation_research import _paper_evidence_database

    engine, manifest, start = _paper_evidence_database()
    generated = start + timedelta(hours=1)
    approved = generated + timedelta(minutes=1)
    fill_time = start + timedelta(hours=2)
    with engine.begin() as conn:
        conn.execute(validation_runs.update().values(observation_mode="PROSPECTIVE"))
        conn.execute(dataset_snapshots.insert().values(id=2, as_of=generated.isoformat(),
            start_date=str(start.date()), end_date=str(start.date()), primary_source="test",
            content_hash="c" * 64, status="TRUSTED", quality_json={}))
        conn.execute(signal_decisions.insert().values(id=1, decision_key="key", environment="PAPER",
            strategy_version="PAPER-TEST", universe_version="UV-001", dataset_snapshot_id=1,
            signal_session=str(start.date()), data_as_of=generated.isoformat(), generated_at=generated,
            recorded_at=generated, next_rebalance_session=str(start.date()), status="ACTIONABLE",
            regime="NORMAL", decision_json={}, runtime_hash=manifest.runtime_hash))
        conn.execute(paper_cycles.insert().values(id=1, environment="PAPER", strategy_version="PAPER-TEST",
            signal_decision_id=1, signal_session=str(start.date()), execution_session=str(start.date()),
            approval_deadline=fill_time, status="COMPLETED", created_at=generated,
            execution_payload_json={"REPLAY_OPEN": {"source_snapshot_id": 2, "snapshot_as_of": generated.isoformat()}}))
        conn.execute(order_intents.insert().values(id=1, client_order_id="order", environment="PAPER",
            strategy_version="PAPER-TEST", signal_decision_id=1, paper_cycle_id=1,
            created_at=generated, created_received_at=generated, approved_at=approved,
            approved_received_at=approved, approved_by="operator", status="FILLED",
            ticker="SPY", side="BUY", quantity=1, limit_price=100, order_type="REPLAY_OPEN",
            metadata_json={"account_before": {"account_ref": "ACCOUNT"}}))
        conn.execute(execution_fills.insert().values(order_intent_id=1, environment="PAPER",
            filled_at=fill_time, recorded_at=fill_time, quantity=1, price=100,
            implementation_shortfall_bps=2, broker_execution_id="fill"))
        conn.execute(reconciliations.insert().values(environment="PAPER", account_ref="ACCOUNT",
            paper_cycle_id=1, created_at=fill_time, nav=100, status="matched", details_json={"shadow_checked": True}))
    baseline = evaluate_persisted_paper_admission(engine, 1)
    assert baseline["evidence"]["fill_count"] == 1
    assert baseline["evidence"]["completed_rebalances"] == 1

    with engine.begin() as conn:
        if invalid_evidence in {"signal", "execution"}:
            conn.execute(dataset_snapshots.update().where(dataset_snapshots.c.id == (1 if invalid_evidence == "signal" else 2))
                .values(source_metadata_json={"primary": {"SPY": {"research_restatement": {"role": "RESTATED_RESEARCH"}}}}))
        elif invalid_evidence == "no_trade":
            conn.execute(execution_fills.delete())
            conn.execute(order_intents.delete())
        else:
            conn.execute(order_intents.update().values(approved_received_at=fill_time))
            if invalid_evidence == "late_receipt_without_fill":
                conn.execute(execution_fills.delete())
    result = evaluate_persisted_paper_admission(engine, 1)
    assert result["evidence"]["fill_count"] == 0
    assert result["evidence"]["completed_rebalances"] == int(invalid_evidence == "no_trade")
    assert result["excluded_research_only_fills"] == int(invalid_evidence in {"signal", "execution"})
    with engine.connect() as conn:
        assert len(conn.execute(select(execution_fills)).all()) == int(invalid_evidence not in {"late_receipt_without_fill", "no_trade"})


def test_paper_admission_rejects_naive_public_evaluation_time():
    from research.paper_admission import evaluate_persisted_paper_admission
    from tests.test_remediation_research import _paper_evidence_database

    engine, _, _ = _paper_evidence_database()
    with pytest.raises(ValueError, match="timezone-aware"):
        evaluate_persisted_paper_admission(engine, 1, evaluated_at=datetime.now())


def test_new_account_high_water_is_bound_to_its_funding_record():
    from storage.repositories.execution import ExecutionRepository
    from storage.schema import paper_account_closes
    engine = _engine()
    repo = ExecutionRepository(engine=engine)
    account = repo.initialize_account(account_ref="funding", strategy_version="SV-001", initial_cash=10000,
        at=datetime(2026, 8, 1, 10, tzinfo=ET))
    assert account.high_water_close_id is not None
    with engine.connect() as conn:
        basis = conn.execute(select(paper_account_closes).where(paper_account_closes.c.id == account.high_water_close_id)).mappings().one()
    assert basis["baseline_kind"] == "INCEPTION"
    assert basis["session"] == "2026-08-03"
    marked, *_ = repo.mark_account("funding", prices={}, valuation_session="2026-08-03",
        at=datetime(2026, 8, 3, 9, tzinfo=ET), drawdown_limit=.15, daily_loss_limit=.05)
    assert "VALUATION_HALTED" not in marked.halt_reasons


def test_legacy_unknown_high_water_is_locked_and_new_close_cannot_certify_it():
    from storage.schema import paper_accounts, risk_incidents
    engine, repo = _risk_repo(diversified=True)
    with engine.begin() as conn:
        conn.execute(paper_accounts.update().values(high_water_close_id=None))
    marked = _mark(repo, "2026-08-03", 10, {"SPY": 100, "BIL": 100})
    assert "VALUATION_HALTED" in marked.halt_reasons
    repo.record_session_close("audit", session="2026-08-03", prices={"SPY": 110, "BIL": 100},
        recorded_at=datetime(2026, 8, 3, 21, tzinfo=ET),
        source_snapshot_id=_execution_snapshot(engine, "2026-08-03", {"SPY": 110, "BIL": 100}))
    account = repo.get_account("audit")
    assert account.high_water_close_id is None
    assert "VALUATION_HALTED" in account.halt_reasons
    with engine.connect() as conn:
        incident = conn.execute(select(risk_incidents).where(risk_incidents.c.code == "VALUATION_HALTED")).mappings().one()
    assert incident["details_json"]["high_water_basis"] == "HIGH_WATER_BASIS_MISSING"


def test_unknown_high_water_cancels_buys_but_keeps_trusted_sell_authorization():
    from storage.schema import paper_accounts
    engine, repo = _risk_repo(diversified=True)
    cycle = PaperCycle(Config(strategy_version="SV-001"), engine=engine, account_ref="audit")
    decision = replace(_decision(repo.get_account("audit")), target_weights={"BIL": 1.},
        current_weights={"SPY": .35, "BIL": .65}, weight_deltas={"SPY": -.35, "BIL": .35},
        dollar_deltas={"SPY": -3500, "BIL": 3500})
    stored = cycle.persist_decision(decision, recorded_at=datetime(2026, 7, 31, 22, tzinfo=ET))
    _draft_orders(cycle, stored.decision.decision_id, reference_prices={"SPY": 100, "BIL": 100},
        median_daily_dollar_volume={"SPY": 1e8, "BIL": 1e8}, verified_at=datetime(2026, 8, 3, 9, 20, tzinfo=ET))
    cycle.approve(stored.decision.decision_id, approved_by="operator", approved_at=datetime(2026, 8, 3, 9, 24, tzinfo=ET))
    with engine.begin() as conn:
        conn.execute(paper_accounts.update().values(high_water_close_id=None))
    result = _materialize_open(cycle, stored.decision.decision_id, open_prices={"SPY": 100, "BIL": 100},
        published_at=datetime(2026, 8, 3, 9, 31, tzinfo=ET))
    assert result.status.value == "CANCELED"
    assert "VALUATION_HALTED" in result.account.halt_reasons
    assert {(order.side.value, order.state.value) for order in repo.list_intents(paper_cycle_id=stored.paper_cycle_id)} == {
        ("SELL", "FILLED"), ("BUY", "CANCELED")}
