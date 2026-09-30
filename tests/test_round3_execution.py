"""Observable regression checks for safe reductions and execution clocks."""
from dataclasses import replace
from datetime import datetime, timezone

import pandas as pd
import pytest

from config.settings import Config
from execution.accounting import CorporateActionState
from execution.adapters import InMemoryPaperBroker
from execution.budget import ExecutionBlocked, plan_rebalance, price_order
from execution.models import AccountSnapshot, BrokerPosition, ExecutionFill, Quote
from execution.oms import OrderManagementSystem
from execution.pretrade import PreTradeVerification, verify_replay_pre_open
from risk.controls import evaluate_account_risk
from tests.test_paper_cycle import ET, _decision


AT = datetime(2026, 8, 3, 9, 20, tzinfo=ET)


def test_missing_daily_baseline_retains_drawdown_and_explains_restriction():
    assessment = evaluate_account_risk(
        config=Config(), nav=8000, high_water=10000,
        previous_close_nav=None, weights={"SPY": .35},
    )
    assert set(assessment.halt_reasons) == {"VALUATION_HALTED", "DRAWDOWN_HALTED"}
    assert assessment.valuation_reasons == ("PREVIOUS_OFFICIAL_CLOSE_MISSING",)


def test_unknown_high_water_basis_cannot_infer_a_new_drawdown_halt():
    assessment = evaluate_account_risk(
        config=Config(), nav=8000, high_water=10000, previous_close_nav=8000,
        weights={"SPY": .35}, high_water_verified=False,
    )
    assert assessment.drawdown is None
    assert assessment.high_water == 10000
    assert assessment.halt_reasons == ("VALUATION_HALTED",)
    assert assessment.valuation_reasons == ("HIGH_WATER_BASIS_MISSING",)
    latched = evaluate_account_risk(
        config=Config(), nav=8000, high_water=10000, previous_close_nav=8000,
        weights={"SPY": .35}, high_water_verified=False,
        halt_reasons=("DRAWDOWN_HALTED", "RECONCILIATION_HALTED"),
    )
    assert set(latched.halt_reasons) == {"DRAWDOWN_HALTED", "RECONCILIATION_HALTED", "VALUATION_HALTED"}


def test_sell_only_budget_ignores_missing_buy_price_and_adv():
    config = Config()
    result = plan_rebalance(
        config, 10000, 0, {"SPY": 100}, {"BIL": 1},
        {"SPY": 100}, {"SPY": 1e8}, sell_only=True,
    )
    expected = price_order(config, ticker="SPY", side="SELL", quantity=100,
                           reference_price=100, adv=1e8)
    assert result.orders == (expected,)
    assert result.projected_cash == pytest.approx(expected.signed_cash_flow)
    assert result.total_commission == expected.commission


def test_sell_only_budget_does_not_require_adv_for_a_held_asset_without_sale():
    result = plan_rebalance(
        Config(), 10000, 0, {"SPY": 35, "BIL": 65}, {"BIL": 1},
        {"SPY": 100, "BIL": 100}, {"SPY": 1e8}, sell_only=True,
    )
    assert [(order.ticker, order.side, order.quantity) for order in result.orders] == [("SPY", "SELL", 35)]


def test_sell_only_matched_allocation_does_not_sell_to_fund_operational_buffer():
    result = plan_rebalance(
        Config(), 10000, 0, {"SPY": 35, "BIL": 65}, {"SPY": .35, "BIL": .65},
        {"SPY": 100, "BIL": 100}, {}, sell_only=True,
    )
    assert result.orders == ()
    assert result.projected_cash == 0.


def test_sell_only_exact_target_sale_does_not_reduce_retained_bil():
    result = plan_rebalance(
        Config(), 10000, 0, {"SPY": 35, "BIL": 65},
        {"SPY": .2, "BIL": .65, "CASH_USD": .15},
        {"SPY": 100, "BIL": 100}, {"SPY": 1e8}, sell_only=True,
    )
    assert [(order.ticker, order.side, order.quantity) for order in result.orders] == [("SPY", "SELL", 15)]


@pytest.mark.parametrize("adv", [None, 0, 1e4])
def test_sell_only_budget_still_blocks_missing_or_insufficient_sell_capacity(adv):
    volumes = {} if adv is None else {"SPY": adv}
    with pytest.raises(ExecutionBlocked):
        plan_rebalance(Config(), 10000, 0, {"SPY": 100}, {"BIL": 1},
                       {"SPY": 100}, volumes, sell_only=True)


def test_normal_budget_explicit_false_preserves_quantities_costs_and_reserve():
    args = (Config(), 10000, 10000, {}, {"SPY": .35, "BIL": .65},
            {"SPY": 100, "BIL": 100}, {"SPY": 1e8, "BIL": 1e8})
    assert plan_rebalance(*args) == plan_rebalance(*args, sell_only=False)
    with pytest.raises(ValueError):
        plan_rebalance(Config(), 10000, 0, {"SPY": 100}, {"BIL": 1},
                       {"SPY": 100}, {"SPY": 1e8})


def _halted_account():
    return AccountSnapshot(
        "local-paper", 10000, 0, 0, 0,
        {"SPY": BrokerPosition("SPY", 100, 10000)}, AT,
        high_water=10000, risk_state="DAILY_LOSS_HALTED",
        halt_reasons=("DAILY_LOSS_HALTED",),
    )


def test_sell_only_precheck_and_oms_allow_trusted_sale_without_buy_quote():
    account = _halted_account()
    decision = replace(_decision(account), target_weights={"BIL": 1},
                       risk_state="DAILY_LOSS_HALTED")
    verification = verify_replay_pre_open(
        decision=decision, verified_at=AT, account=account,
        reference_prices={"SPY": 100}, sell_only=True,
    )
    assert verification.passed
    oms = OrderManagementSystem(Config(), InMemoryPaperBroker(account, {}))
    drafts = oms.create_drafts(
        decision, quotes={"SPY": Quote("SPY", 100, 100, AT)},
        median_daily_dollar_volume={"SPY": 1e8}, account=account,
        verification=verification, execution_model="REPLAY_OPEN",
    )
    assert [(order.ticker, order.side.value, order.quantity) for order in drafts] == [("SPY", "SELL", 100)]


@pytest.mark.parametrize("lock", ["RECONCILIATION_HALTED", "EXECUTION_HALTED"])
def test_sell_only_precheck_cannot_bypass_an_independent_lock(lock):
    account = replace(_halted_account(), halt_reasons=("DAILY_LOSS_HALTED", lock))
    result = verify_replay_pre_open(
        decision=_decision(account), verified_at=AT, account=account,
        reference_prices={"SPY": 100}, sell_only=True,
    )
    assert not result.passed
    assert "INDEPENDENT_ACCOUNT_LOCK" in result.reasons


def test_paper_safe_exit_needs_no_buy_only_etf_quote_or_adv():
    from services.paper_cycle import PaperCycle
    from tests.test_remediation_execution import _risk_repo
    from tests.test_paper_cycle import _materialize_open
    engine, repo = _risk_repo()
    cycle = PaperCycle(Config(strategy_version="SV-001"), engine=engine, account_ref="audit")
    stored = cycle.persist_decision(
        replace(_decision(repo.get_account("audit")), target_weights={"BIL": 1}),
        recorded_at=datetime(2026, 7, 31, 22, tzinfo=ET),
    )
    cycle.draft_orders(stored.decision.decision_id, reference_prices={"SPY": 100},
                       median_daily_dollar_volume={"SPY": 1e8}, verified_at=AT)
    orders = repo.list_intents(paper_cycle_id=stored.paper_cycle_id)
    assert [(order.ticker, order.side.value, order.quantity) for order in orders] == [("SPY", "SELL", 100)]
    cycle.approve(stored.decision.decision_id, approved_by="operator",
                  approved_at=datetime(2026, 8, 3, 9, 24, tzinfo=ET))
    result = _materialize_open(cycle, stored.decision.decision_id, open_prices={"SPY": 80},
                               published_at=datetime(2026, 8, 3, 9, 31, tzinfo=ET))
    assert not result.account.positions
    assert {order.state.value for order in repo.list_intents(paper_cycle_id=stored.paper_cycle_id)} == {"FILLED"}


@pytest.mark.parametrize("price", [80, 50])
def test_valuation_before_replay_preserves_approved_sell_and_cancels_buy(price):
    from services.paper_cycle import PaperCycle
    from tests.test_remediation_execution import _risk_repo
    from tests.test_paper_cycle import _materialize_open, _value_account
    engine, repo = _risk_repo(diversified=True)
    cycle = PaperCycle(Config(strategy_version="SV-001"), engine=engine, account_ref="audit")
    stored = cycle.persist_decision(
        replace(_decision(repo.get_account("audit")), target_weights={"BIL": 1}),
        recorded_at=datetime(2026, 7, 31, 22, tzinfo=ET),
    )
    cycle.draft_orders(stored.decision.decision_id, reference_prices={"SPY": 100, "BIL": 100},
                       median_daily_dollar_volume={"SPY": 1e8, "BIL": 1e8}, verified_at=AT)
    cycle.approve(stored.decision.decision_id, approved_by="operator",
                  approved_at=datetime(2026, 8, 3, 9, 24, tzinfo=ET))
    approved = next(order for order in repo.list_intents() if order.side.value == "SELL")
    _value_account(cycle, prices={"SPY": price, "BIL": 100}, valuation_session="2026-08-03",
                   at=datetime(2026, 8, 3, 10, tzinfo=ET), decision_id=stored.decision.decision_id)
    orders = repo.list_intents(paper_cycle_id=stored.paper_cycle_id)
    assert {(order.side.value, order.state.value) for order in orders} == {("SELL", "APPROVED"), ("BUY", "CANCELED")}
    assert repo.list_liquidation_batches("audit") == ()
    _materialize_open(cycle, stored.decision.decision_id, open_prices={"SPY": price, "BIL": 100},
                      published_at=datetime(2026, 8, 3, 10, 1, tzinfo=ET))
    executed = repo.get_intent(approved.client_order_id)
    assert executed.quantity == approved.quantity
    assert executed.filled_quantity == approved.quantity
    assert repo.get_account("audit").positions["BIL"].quantity == 65
    batches = repo.list_liquidation_batches("audit")
    assert len(batches) == int(price == 50)
    if batches:
        assert [(order.ticker, order.quantity) for order in repo.list_intents(liquidation_batch_id=batches[0]["id"])] == [("BIL", 65)]


def test_new_fill_calendar_uses_nyse_session_and_holiday_t_plus_one():
    from execution.validation import validate_local_fill_calendar
    # July 3, 2026 is the observed Independence Day exchange holiday.
    fill = ExecutionFill("order", "execution", datetime(2026, 7, 2, 15, tzinfo=ET),
                         1, 100, 1, 0, "2026-07-06")
    assert validate_local_fill_calendar(fill, execution_session="2026-07-02") == "2026-07-02"
    with pytest.raises(ValueError):
        validate_local_fill_calendar(replace(fill, settlement_date="2026-07-02"))
    with pytest.raises(ValueError):
        validate_local_fill_calendar(replace(fill, settlement_date="2026-07-03"))
    with pytest.raises(ValueError):
        validate_local_fill_calendar(replace(fill, filled_at=fill.filled_at.replace(tzinfo=None)))
    with pytest.raises(ValueError):
        validate_local_fill_calendar(fill, execution_session="2026-07-01")


def test_execution_clock_rejects_future_session_and_backwards_processing():
    from execution.validation import validate_execution_clock
    at = datetime(2026, 8, 3, 16, tzinfo=ET)
    assert validate_execution_clock("2026-08-03", at, last_session="2026-07-31") == "2026-08-03"
    with pytest.raises(ValueError):
        validate_execution_clock("2026-08-04", at)
    with pytest.raises(ValueError):
        validate_execution_clock("2026-08-03", at, last_session="2026-08-04")
    with pytest.raises(ValueError):
        validate_execution_clock("2026-08-03", at, observation_mode="PROSPECTIVE",
                                 now=datetime(2026, 8, 3, 15, tzinfo=ET))
    assert validate_execution_clock("2026-08-03", at, observation_mode="HISTORICAL_REPLAY",
                                    now=datetime(2026, 8, 4, 15, tzinfo=ET)) == "2026-08-03"


def test_settlement_processing_session_survives_accounting_state_roundtrip():
    state = CorporateActionState(last_settlement_session="2026-08-03")
    assert CorporateActionState.from_dict(state.to_dict()) == state
    assert CorporateActionState.from_dict({}).last_settlement_session is None


def test_ledger_settlement_cannot_release_payments_by_rewinding_session():
    from backtest.ledger import PortfolioLedger
    ledger = PortfolioLedger.initialize(Config(), session=pd.Timestamp("2026-07-31"),
                                        prices=pd.Series(dtype=float))
    ledger.settle(pd.Timestamp("2026-08-04"))
    with pytest.raises(ValueError):
        ledger.settle(pd.Timestamp("2026-08-03"))
    assert ledger.corporate_action_state.last_settlement_session == "2026-08-04"


@pytest.mark.parametrize("price", [80., 170.])
def test_backtest_financial_halt_or_drift_executes_sell_leg_and_ignores_buy_only_data(price):
    from backtest.engine import Backtester, BacktestState
    from backtest.ledger import PortfolioLedger
    from data.calendar import NyseCalendar
    from tests.test_remediation_data import Neutral, PassRisk, HoldCash
    config = Config(universe=["SPY", "BIL", "QQQ"], start_date="2026-08-03")
    index = NyseCalendar().sessions("2025-01-02", "2026-08-03")
    close = pd.DataFrame({"SPY": 100., "BIL": 100., "QQQ": 100.}, index=index)
    close.loc[index[-1], "SPY"] = price
    opens = close.copy()
    opens.loc[index[-1], "QQQ"] = float("nan")
    adv = pd.DataFrame({"SPY": 1e8, "BIL": 1e8, "QQQ": float("nan")}, index=index)
    previous = index[-2]
    ledger = PortfolioLedger.initialize(config, session=previous, prices=close.loc[previous])
    ledger.quantities = {"SPY": 35., "BIL": 65.}
    ledger.average_costs = {"SPY": 100., "BIL": 100.}
    ledger.settled_cash_balance = 0.
    state = BacktestState(ledger, 10000., previous, {"high_water": 10000., "drawdown_halted": False},
        pending_target={"QQQ": .35, "BIL": .65}, pending_signal_date=previous,
        pending_regime="neutral", pending_execution_config=config)
    result = Backtester(config, close, close.pct_change().fillna(0.), {}, Neutral(), HoldCash(), PassRisk(),
        execution_prices=opens, raw_close_prices=close, median_dollar_volume=adv,
        trade_start=index[-1], trade_end=index[-1], initial_state=state).run()
    assert set(result["orders"]["side"]) == {"SELL"}
    spy_sale = result["orders"].loc[result["orders"]["ticker"].eq("SPY")]
    assert spy_sale.iloc[0]["quantity"] == 35.
    assert "QQQ" not in result["final_state"].ledger.quantities
    assert result["portfolio"].iloc[0]["execution_restriction_reason"] is not None
    assert result["portfolio"].iloc[0]["execution_skip_reason"] is None
