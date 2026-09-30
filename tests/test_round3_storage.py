from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from config.settings import Config
from storage.repositories.execution import ExecutionRepository
from storage.schema import paper_account_closes, risk_incidents
from tests.test_paper_cycle import ET, _execution_snapshot
from tests.test_remediation_execution import _risk_repo


def test_missing_previous_close_does_not_prevent_trusted_drawdown_exit():
    engine, repo = _risk_repo()
    at = datetime(2026, 8, 4, 12, tzinfo=ET)
    marked, *_ = repo.mark_account("audit", prices={"SPY": 80},
        valuation_session="2026-08-04", at=at, drawdown_limit=.15, daily_loss_limit=.05)
    assert {"DRAWDOWN_HALTED", "VALUATION_HALTED"} <= set(marked.halt_reasons)
    snapshot_id = _execution_snapshot(engine, "2026-08-04", {"SPY": 80})
    batch_id = repo.ensure_account_liquidation("audit", prices={"SPY": 80}, at=at,
        config=Config(strategy_version="SV-001"), source_snapshot_id=snapshot_id)
    assert batch_id is not None
    orders = repo.list_intents(liquidation_batch_id=batch_id)
    assert [(o.ticker, o.side.value, o.quantity) for o in orders] == [("SPY", "SELL", 100)]


def test_restored_previous_close_resolves_only_valuation_incident():
    engine, repo = _risk_repo()
    repo.mark_account("audit", prices={"SPY": 100}, valuation_session="2026-08-04",
        at=datetime(2026, 8, 4, 10, tzinfo=ET), drawdown_limit=.15, daily_loss_limit=.05)
    with engine.begin() as conn:
        source = conn.execute(select(paper_account_closes).where(
            paper_account_closes.c.baseline_kind == "CLOSE")).mappings().one()
        copied = dict(source)
        copied.pop("id")
        copied.update(session="2026-08-03", input_hash="restored-previous-close")
        conn.execute(paper_account_closes.insert().values(**copied))
    marked, *_ = repo.mark_account("audit", prices={"SPY": 100},
        valuation_session="2026-08-04", at=datetime(2026, 8, 4, 11, tzinfo=ET),
        drawdown_limit=.15, daily_loss_limit=.05)
    assert "VALUATION_HALTED" not in marked.halt_reasons
    with engine.connect() as conn:
        row = conn.execute(select(risk_incidents).where(
            risk_incidents.c.code == "VALUATION_HALTED")).mappings().one()
    assert row["status"] == "resolved"
    assert row["details_json"]["resolution_evidence"]["previous_close_session"] == "2026-08-03"


@pytest.mark.parametrize("exhausted", [False, True])
def test_stale_notification_reader_cannot_bypass_retry_policy(monkeypatch, exhausted):
    engine, repo = _risk_repo()
    repo.record_incident(strategy_version="SV-001", account_ref="audit", code="TEST",
        severity="HIGH", trigger_value=None, details={"reason": "offline regression"})
    stale = repo.pending_notifications()
    with engine.begin() as conn:
        conn.execute(risk_incidents.update().values(notification_status="FAILED",
            notification_attempts=5 if exhausted else 1,
            notification_next_attempt_at=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=1)))
    monkeypatch.setattr(repo, "pending_notifications", lambda **_: stale)
    assert repo.claim_notifications(claim_token="stale-worker") == ()


def test_baseline_payload_retains_basis_and_risk_epoch():
    from execution.models import account_baseline_payload
    _, repo = _risk_repo()
    account = repo.get_account("audit")
    payload = account_baseline_payload(account)
    assert payload["baseline_payload_version"] == 1
    assert payload["high_water_close_id"] == account.high_water_close_id
    assert payload["risk_epoch"] == account.risk_epoch
    assert payload["buying_power"] == account.buying_power
    assert payload["captured_at"] == account.captured_at.isoformat()


@pytest.mark.parametrize("entry", ["save_fill", "apply_paper_fill"])
@pytest.mark.parametrize("invalid", ["same_day", "weekend", "naive"])
def test_actual_fill_entrypoints_refuse_invalid_calendar_without_financial_writes(entry, invalid):
    from dataclasses import replace
    from storage.schema import execution_fills, order_intents, paper_accounts, paper_cash_movements
    from tests.test_remediation_execution import _submitted_fill
    engine, repo = _risk_repo()
    order_id, fill = _submitted_fill(repo)
    if invalid == "same_day":
        fill = replace(fill, settlement_date="2026-08-03")
    elif invalid == "weekend":
        fill = replace(fill, filled_at=datetime(2026, 8, 2, 10, tzinfo=ET))
    else:
        fill = replace(fill, filled_at=fill.filled_at.replace(tzinfo=None))
    tables = (execution_fills, order_intents, paper_accounts, paper_cash_movements)
    def rows():
        with engine.connect() as conn:
            return {table.name: [dict(row) for row in conn.execute(select(table)).mappings()] for table in tables}
    before = rows()
    with pytest.raises(ValueError):
        if entry == "save_fill":
            repo.save_fill(order_id, fill)
        else:
            repo.apply_paper_fill(account_ref="audit", order_intent_id=order_id, fill=fill)
    assert rows() == before


def test_settlement_entrypoint_rejects_future_and_rewound_sessions():
    from tests.test_remediation_execution import _submitted_fill
    _, repo = _risk_repo()
    order_id, fill = _submitted_fill(repo)
    repo.apply_paper_fill(account_ref="audit", order_intent_id=order_id, fill=fill)
    before = repo.get_account("audit")
    with pytest.raises(ValueError, match="later"):
        repo.settle_due("audit", session="2026-08-04", settled_at=fill.filled_at)
    assert repo.get_account("audit") == before
    settled = repo.settle_due("audit", session="2026-08-04", settled_at=datetime(2026, 8, 4, 9, tzinfo=ET))
    with pytest.raises(ValueError, match="chronologically"):
        repo.settle_due("audit", session="2026-08-03", settled_at=datetime(2026, 8, 4, 10, tzinfo=ET))
    assert repo.get_account("audit") == settled


@pytest.mark.parametrize("entry", ["save_fill", "apply_paper_fill"])
@pytest.mark.parametrize("clock", ["before_open", "before_submission"])
def test_replay_fill_cannot_precede_open_or_order_events(entry, clock):
    from execution.models import ExecutionFill, OrderState
    from storage.schema import execution_fills, paper_cash_movements, validation_runs
    from tests.test_paper_cycle import _engine, _prepare_cycle
    engine = _engine()
    cycle, _ = _prepare_cycle(engine)
    repo = cycle.execution
    order = repo.list_intents()[0]
    submitted = datetime(2026, 8, 3, 9, 32, tzinfo=ET)
    repo.transition_intent(order.client_order_id, expected=[OrderState.APPROVED],
        target=OrderState.SUBMITTED, values={"submitted_at": submitted})
    if clock == "before_submission":
        with engine.begin() as conn:
            conn.execute(validation_runs.update().values(observation_mode="PROSPECTIVE"))
    at = datetime(2026, 8, 3, 7, tzinfo=ET) if clock == "before_open" else submitted - timedelta(minutes=1)
    fill = ExecutionFill(order.client_order_id, "invalid-event-order", at, 1, 100, 0, 0, "2026-08-04")
    before = repo.get_account("local-paper")
    with pytest.raises(ValueError):
        if entry == "save_fill":
            repo.save_fill(repo.get_intent_id(order.client_order_id), fill)
        else:
            repo.apply_paper_fill(account_ref="local-paper", order_intent_id=repo.get_intent_id(order.client_order_id), fill=fill)
    assert repo.get_account("local-paper") == before
    with engine.connect() as conn:
        assert conn.execute(select(execution_fills)).first() is None
        assert conn.execute(select(paper_cash_movements)).first() is None


def test_account_bound_journal_entry_books_economics_once():
    from storage.schema import execution_fills, paper_cash_movements
    from tests.test_remediation_execution import _submitted_fill
    engine, repo = _risk_repo()
    order_id, fill = _submitted_fill(repo)
    repo.save_fill(order_id, fill)
    account = repo.get_account("audit")
    assert account.positions["SPY"].quantity == 90
    assert account.unsettled_cash == 999
    assert repo.apply_paper_fill(account_ref="audit", order_intent_id=order_id, fill=fill) == account
    with engine.connect() as conn:
        assert len(conn.execute(select(execution_fills)).all()) == 1
        assert len(conn.execute(select(paper_cash_movements)).all()) == 1


def test_legacy_orphan_fill_is_reported_without_fabricating_accounting():
    from storage.schema import execution_fills
    from tests.test_remediation_execution import _submitted_fill
    engine, repo = _risk_repo()
    order_id, fill = _submitted_fill(repo)
    with engine.begin() as conn:
        conn.execute(execution_fills.insert().values(order_intent_id=order_id, environment="PAPER",
            filled_at=fill.filled_at.astimezone(timezone.utc).replace(tzinfo=None),
            quantity=fill.quantity, price=fill.price, commission=fill.commission,
            implementation_shortfall_bps=0, broker_execution_id=fill.broker_execution_id,
            settlement_date=fill.settlement_date))
    before = repo.get_account("audit")
    with pytest.raises(ValueError, match="ACCOUNTING_INCOMPLETE"):
        repo.apply_paper_fill(account_ref="audit", order_intent_id=order_id, fill=fill)
    assert repo.get_account("audit") == before


@pytest.mark.parametrize("entry", ["save_fill", "apply_paper_fill"])
def test_missing_actual_submission_cannot_create_a_prospective_fill(entry):
    from execution.models import ExecutionFill, OrderState
    from storage.schema import validation_runs
    from tests.test_paper_cycle import _engine, _prepare_cycle
    engine = _engine()
    cycle, _ = _prepare_cycle(engine)
    repo = cycle.execution
    order = repo.list_intents()[0]
    repo.transition_intent(order.client_order_id, expected=[OrderState.APPROVED], target=OrderState.SUBMITTED)
    with engine.begin() as conn:
        conn.execute(validation_runs.update().values(observation_mode="PROSPECTIVE"))
    fill = ExecutionFill(order.client_order_id, "missing-submission-evidence", datetime(2026, 8, 3, 9, 31, tzinfo=ET),
                         1, 100, 0, 0, "2026-08-04")
    before = repo.get_account("local-paper")
    with pytest.raises(ValueError, match="submission"):
        if entry == "save_fill":
            repo.save_fill(repo.get_intent_id(order.client_order_id), fill)
        else:
            repo.apply_paper_fill(account_ref="local-paper", order_intent_id=repo.get_intent_id(order.client_order_id), fill=fill)
    assert repo.get_account("local-paper") == before
