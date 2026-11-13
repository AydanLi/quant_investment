from dataclasses import replace
import json

import pandas as pd
import pytest

from backtest.engine import Backtester, BacktestState
from backtest.ledger import PortfolioLedger
from config.settings import Config
from data.calendar import NyseCalendar
from data.models import CorporateAction
from execution.accounting import CorporateActionState, apply_corporate_actions, apply_fill, portfolio_nav
from execution.budget import ExecutionBlocked
from research.account_replay import replay_recorded_fills
from tests.test_remediation_data import Neutral, PassRisk


def _distribution(**changes):
    from data.economic_models import SecurityDistribution

    values = dict(ticker="XLF", recipient_ticker="XLRE", ex_date=pd.Timestamp("2016-09-19"),
                  ratio=0.139146, event_id="xlf-xlre-2016", revision="issuer-v1",
                  delivery_date=pd.Timestamp("2016-09-22"), delivery_source="issuer-document",
                  delivery_rule="EXACT_FRACTIONAL")
    return SecurityDistribution(**(values | changes))


def _initial():
    return CorporateActionState(quantities={"XLF": 100.}, average_costs={"XLF": 20.},
                                started_session="2016-09-19")


def _nav(state, prices=None):
    return portfolio_nav(quantities=state.quantities, prices=prices or {"XLF": 20.82562, "XLRE": 30.},
                         settled_cash=state.settled_cash, dividend_receivable=state.dividend_receivable,
                         security_receivables=state.security_receivables)


def test_security_entitlement_survives_ex_date_sale_without_becoming_cash():
    accrued = apply_corporate_actions(_initial(), [_distribution()], "2016-09-19")
    assert accrued.quantities == {"XLF": 100.}
    assert accrued.security_receivables[0].quantity == pytest.approx(13.9146)
    assert accrued.settled_cash == 0.
    assert accrued.available_cash("2016-09-19") == 0.
    assert _nav(accrued) == pytest.approx(2500.)
    sale = apply_fill(quantities=accrued.quantities, average_costs=accrued.average_costs,
                      basis_status=accrued.basis_status, ticker="XLF", quantity_change=-100.,
                      price=20.82562, commission=0.)
    sold = replace(accrued, quantities=sale.quantities, average_costs=sale.average_costs,
                   basis_status=sale.basis_status, settled_cash=sale.cash_change)
    assert sold.security_receivables == accrued.security_receivables
    assert sale.realized_pnl is None
    assert _nav(sold) == pytest.approx(2500.)


def test_ex_date_new_buyer_has_no_previous_security_entitlement():
    empty = apply_corporate_actions(CorporateActionState(settled_cash=2500.), [_distribution()], "2016-09-19")
    bought = replace(empty, quantities={"XLF": 100.}, average_costs={"XLF": 20.82562})
    assert not apply_corporate_actions(bought, [_distribution()], "2016-09-19").security_receivables


def test_delivery_at_close_is_nav_neutral_and_sellable_next_session_only():
    accrued = apply_corporate_actions(_initial(), [_distribution()], "2016-09-19")
    opened = apply_corporate_actions(accrued, [_distribution()], "2016-09-22")
    assert "XLRE" not in opened.quantities
    delivered = apply_corporate_actions(opened, [_distribution()], "2016-09-22", phase="CLOSE")
    assert not delivered.security_receivables
    assert delivered.quantities["XLRE"] == pytest.approx(13.9146)
    assert delivered.sellable_quantities("2016-09-22").get("XLRE", 0.) == 0.
    assert delivered.sellable_quantities("2016-09-23")["XLRE"] == pytest.approx(13.9146)
    assert delivered.settled_cash == 0.
    assert _nav(delivered) == pytest.approx(_nav(opened))
    restored = CorporateActionState.from_dict(json.loads(json.dumps(delivered.to_dict())))
    assert restored == delivered
    assert apply_corporate_actions(restored, [_distribution()], "2016-09-22", phase="CLOSE") == delivered
    assert len(delivered.security_deliveries) == 1


def test_non_session_delivery_waits_for_next_exchange_close_and_following_session():
    action = _distribution(delivery_date=pd.Timestamp("2016-09-24"))
    accrued = apply_corporate_actions(_initial(), [action], "2016-09-19")
    opened = apply_corporate_actions(accrued, [action], "2016-09-26")
    assert "XLRE" not in opened.quantities
    assert opened.security_receivables[0].quantity == pytest.approx(13.9146)
    delivered = apply_corporate_actions(opened, [action], "2016-09-26", phase="CLOSE")
    assert delivered.security_deliveries[0].delivery_date == "2016-09-24"
    assert delivered.security_deliveries[0].available_from_session == "2016-09-27"
    assert delivered.sellable_quantities("2016-09-26").get("XLRE", 0.) == 0.
    assert delivered.sellable_quantities("2016-09-27")["XLRE"] == pytest.approx(13.9146)
    assert _nav(delivered) == pytest.approx(_nav(opened))


@pytest.mark.parametrize("changes", [{"delivery_date": None}, {"delivery_source": None},
                                     {"delivery_rule": "UNCONFIRMED"}])
def test_unconfirmed_delivery_keeps_security_receivable(changes):
    action = _distribution(**changes)
    accrued = apply_corporate_actions(_initial(), [action], "2016-09-19")
    later = apply_corporate_actions(accrued, [action], "2016-09-26", phase="CLOSE")
    assert later.security_receivables[0].quantity == pytest.approx(13.9146)
    assert "XLRE" not in later.quantities
    assert later.unconfirmed_security_deliveries
    assert later.settled_cash == 0.


def test_evidenced_whole_shares_arrive_but_fraction_remains_an_unresolved_claim():
    action = _distribution(delivery_rule="WHOLE_SHARES_ONLY")
    accrued = apply_corporate_actions(_initial(), [action], "2016-09-19")
    delivered = apply_corporate_actions(accrued, [action], "2016-09-22", phase="CLOSE")
    assert delivered.quantities["XLRE"] == 13.
    assert delivered.security_receivables[0].quantity == pytest.approx(0.9146)
    assert delivered.unconfirmed_security_deliveries
    assert _nav(delivered) == pytest.approx(2500.)
    later = apply_corporate_actions(delivered, [action], "2016-09-23", phase="CLOSE")
    assert later.quantities["XLRE"] == 13.
    assert len(later.security_deliveries) == 1
    assert later.settled_cash == 0.


def test_receipt_does_not_lock_preexisting_recipient_shares():
    initial = replace(_initial(), quantities={"XLF": 100., "XLRE": 5.},
                      average_costs={"XLF": 20., "XLRE": 25.})
    accrued = apply_corporate_actions(initial, [_distribution()], "2016-09-19")
    delivered = apply_corporate_actions(accrued, [_distribution()], "2016-09-22", phase="CLOSE")
    assert delivered.quantities["XLRE"] == pytest.approx(18.9146)
    assert delivered.sellable_quantities("2016-09-22")["XLRE"] == 5.
    assert "XLRE" not in delivered.average_costs
    assert delivered.basis_status["XLRE"] == "CORPORATE_ACTION_ALLOCATION_PENDING"


def test_explained_unknown_basis_propagates_through_buys_and_sales():
    accrued = apply_corporate_actions(_initial(), [_distribution()], "2016-09-19")
    assert "XLF" not in accrued.average_costs
    addition = apply_fill(quantities=accrued.quantities, average_costs=accrued.average_costs,
                          basis_status=accrued.basis_status, ticker="XLF", quantity_change=10.,
                          price=21., commission=1.)
    assert addition.quantities["XLF"] == 110.
    assert "XLF" not in addition.average_costs
    assert addition.basis_status["XLF"] == "CORPORATE_ACTION_ALLOCATION_PENDING"
    exit_fill = apply_fill(quantities=addition.quantities, average_costs=addition.average_costs,
                           basis_status=addition.basis_status, ticker="XLF", quantity_change=-110.,
                           price=22., commission=1.)
    assert exit_fill.realized_pnl is None
    assert "XLF" not in exit_fill.basis_status
    new_position = apply_fill(quantities=exit_fill.quantities, average_costs=exit_fill.average_costs,
                              basis_status=exit_fill.basis_status, ticker="XLF", quantity_change=2.,
                              price=21., commission=1.)
    assert new_position.average_costs["XLF"] == 21.5
    with pytest.raises(ValueError, match="Missing cost basis"):
        apply_fill(quantities={"XLF": 1.}, average_costs={}, ticker="XLF", quantity_change=1.,
                   price=21., commission=0.)


@pytest.mark.parametrize("changes", [{"ratio": 0.2}, {"delivery_source": "new-document"}])
def test_applied_security_revision_requires_separate_replay(changes):
    accrued = apply_corporate_actions(_initial(), [_distribution()], "2016-09-19")
    with pytest.raises(ValueError, match="revision"):
        apply_corporate_actions(accrued, [_distribution(**changes)], "2016-09-20")


def test_pending_recipient_action_cannot_silently_ignore_secondary_entitlement():
    accrued = apply_corporate_actions(_initial(), [_distribution()], "2016-09-19")
    split = CorporateAction("XLRE", pd.Timestamp("2016-09-20"), "split", split_factor=2.)
    with pytest.raises(ValueError, match="pending security entitlement"):
        apply_corporate_actions(accrued, [split], "2016-09-20")


def test_legacy_accounting_state_has_no_invented_securities_or_basis():
    legacy = CorporateActionState.from_dict({"quantities": {"XLF": 1.}, "settled_cash": 0.})
    assert legacy.security_receivables == ()
    assert legacy.security_deliveries == ()
    assert legacy.basis_status == {}


def _free_config():
    return Config(universe=["XLF", "BIL"], max_asset_weight=1., min_asset_weight=0.,
                  trading_cost_bps=0., slippage_bps=0., impact_coefficient_bps=0.,
                  cost_scenarios_bps=(0.,), operational_cash_buffer_min=0.,
                  operational_cash_buffer_pct=0., initial_capital=2500.)


def test_ledger_reports_pending_security_as_risk_exposure_and_not_buying_power():
    ledger = PortfolioLedger(config=_free_config(), quantities={"XLF": 100.}, average_costs={"XLF": 20.},
                             corporate_action_state=_initial())
    ledger.apply_corporate_actions([_distribution()], "2016-09-19")
    weights = ledger.weights(pd.Series({"XLF": 20.82562, "XLRE": 30.}))
    assert ledger.mark(pd.Series({"XLF": 20.82562, "XLRE": 30.})) == pytest.approx(2500.)
    assert weights["XLRE"] == pytest.approx(417.438 / 2500.)
    assert ledger.cash == 0.
    assert weights.get("CASH_USD", 0.) == 0.
    with pytest.raises(ValueError, match="XLRE"):
        ledger.mark(pd.Series({"XLF": 20.82562}))


def test_ledger_cannot_sell_newly_delivered_shares_before_availability():
    ledger = PortfolioLedger(config=_free_config(), quantities={"XLF": 100.}, average_costs={"XLF": 20.},
                             corporate_action_state=_initial())
    ledger.apply_corporate_actions([_distribution()], "2016-09-19")
    ledger.apply_corporate_actions([_distribution()], "2016-09-22", phase="CLOSE")
    before = ledger.quantities.copy()
    with pytest.raises(ExecutionBlocked, match="sellable"):
        ledger.rebalance(signal_date=pd.Timestamp("2016-09-21"), execution_date=pd.Timestamp("2016-09-22"),
                          target_weights={"CASH_USD": 1.}, prices=pd.Series({"XLF": 20.82562, "XLRE": 30.}),
                          median_dollar_volume=pd.Series({"XLF": 1e8, "XLRE": 1e8}), sell_only=True)
    assert ledger.quantities == before
    assert not ledger.order_log


@pytest.mark.parametrize("cash_substitute", [False, True])
def test_backtest_security_delivery_and_monthly_exit_survive_window_boundaries(cash_substitute):
    index = NyseCalendar().sessions("2015-09-01", "2016-10-03")
    signals = pd.DataFrame({"XLF": 25., "BIL": 100., "SPY": 100.}, index=index)
    raw = signals.copy()
    raw["XLRE"] = 30.
    raw.loc["2016-09-19":, "XLF"] = 20.82562
    config = _free_config()
    start = pd.Timestamp("2016-09-15")
    ledger = PortfolioLedger.initialize(config, session=NyseCalendar().previous_session(start), prices=raw.loc[start],
                                        account_ref="shadow-original" if cash_substitute else None)
    ledger.quantities, ledger.average_costs, ledger.settled_cash_balance = {"XLF": 100.}, {"XLF": 20.}, 0.
    initial = BacktestState(ledger, 2500., NyseCalendar().previous_session(start),
                            {"high_water": 2500., "drawdown_halted": False})
    class HoldXlf:
        def target_weights(self, *args):
            return {"XLF": 1.}
    def run(end, state=None, first=start):
        return Backtester(config, signals, signals.pct_change(fill_method=None), {}, Neutral(), HoldXlf(), PassRisk(),
                          execution_prices=raw, raw_close_prices=raw,
                          corporate_actions=[_distribution(delivery_rule="WHOLE_SHARES_ONLY" if cash_substitute
                                                            else "EXACT_FRACTIONAL")],
                          security_cash_substitutions=[_cash_substitution()] if cash_substitute else (),
                          median_dollar_volume=pd.DataFrame(1e8, index=index, columns=raw.columns),
                          trade_start=first, trade_end=end, initial_state=state or initial).run()
    full = run(index[-1])
    first = run(pd.Timestamp("2016-09-20"))
    second = run(index[-1], first["final_state"], pd.Timestamp("2016-09-21"))
    assert first["final_state"].ledger.corporate_action_state.security_receivables
    pd.testing.assert_frame_equal(full["portfolio"], pd.concat([first["portfolio"], second["portfolio"]]))
    pd.testing.assert_frame_equal(full["orders"], second["orders"])
    assert full["portfolio"].at[pd.Timestamp("2016-09-19"), "w_XLRE"] > 0.
    assert full["portfolio"].at[pd.Timestamp("2016-09-22"), "security_receivable_value"] == pytest.approx(
        27.438 if cash_substitute else 0.)
    if cash_substitute:
        assert full["portfolio"].at[pd.Timestamp("2016-09-22"), "unconfirmed_security_deliveries"]
        assert full["portfolio"].at[pd.Timestamp("2016-09-26"), "cash"] == 0.
        assert full["portfolio"].at[pd.Timestamp("2016-09-27"), "cash"] == pytest.approx(27.438)
        assert not full["portfolio"].at[pd.Timestamp("2016-09-27"), "unconfirmed_security_deliveries"]
    else:
        assert not full["portfolio"]["unconfirmed_security_deliveries"].any()
    child_sales = full["orders"].query("ticker == 'XLRE'")
    assert child_sales["date"].tolist() == [pd.Timestamp("2016-10-03")]
    assert child_sales.iloc[0].quantity == pytest.approx(13. if cash_substitute else 13.9146)
    assert pd.isna(child_sales.iloc[0].realized_pnl)
    assert config.universe == ["XLF", "BIL"]


def test_shadow_replay_preserves_real_fills_and_refuses_pre_delivery_sale():
    index = NyseCalendar().sessions("2016-09-16", "2016-09-23")
    raw = pd.DataFrame({"XLF": 25., "XLRE": 30.}, index=index)
    raw.loc["2016-09-19":, "XLF"] = 20.82562
    fills = [dict(fill_id="buy-xlf", filled_at="2016-09-16T10:00:00-04:00", settlement_date="2016-09-19",
                  ticker="XLF", side="BUY", quantity=100., price=25., commission=0.),
             dict(fill_id="sell-xlf", filled_at="2016-09-19T10:00:00-04:00", settlement_date="2016-09-20",
                  ticker="XLF", side="SELL", quantity=100., price=20.82562, commission=0.),
             dict(fill_id="sell-xlre", filled_at="2016-09-23T10:00:00-04:00", settlement_date="2016-09-26",
                  ticker="XLRE", side="SELL", quantity=13.9146, price=30., commission=0.)]
    result = replay_recorded_fills(initial_cash=2500., start_session="2016-09-16", end_session="2016-09-23",
                                   raw_close_prices=raw, actions=[_distribution()], fills=fills)
    assert all(day["nav"] == pytest.approx(2500.) for day in result["daily"])
    assert result["accounting_state"]["security_receivables"] == ()
    assert result["fill_count"] == 3
    early = [*fills[:2], fills[-1] | {"filled_at": "2016-09-22T10:00:00-04:00",
                                      "settlement_date": "2016-09-23"}]
    with pytest.raises(ValueError, match="sellable"):
        replay_recorded_fills(initial_cash=2500., start_session="2016-09-16", end_session="2016-09-23",
                              raw_close_prices=raw, actions=[_distribution()], fills=early)


def _halted_rights_backtest(*, confirmed, cost_scenarios=(0.,)):
    index = NyseCalendar().sessions("2015-09-01", "2016-10-03")
    signals = pd.DataFrame({"XLF": 25., "BIL": 100., "SPY": 100.}, index=index)
    raw = signals.copy()
    raw["XLRE"] = 30.
    raw.loc["2016-09-19":, "XLF"] = 20.82562
    raw.loc["2016-09-20":, "XLF"] = 10.
    config = _free_config()
    config.cost_scenarios_bps = cost_scenarios
    start = pd.Timestamp("2016-09-15")
    previous = NyseCalendar().previous_session(start)
    ledger = PortfolioLedger.initialize(config, session=previous, prices=raw.loc[previous])
    ledger.quantities, ledger.average_costs, ledger.settled_cash_balance = {"XLF": 100.}, {"XLF": 20.}, 0.
    initial = BacktestState(ledger, 2500., previous, {"high_water": 2500., "drawdown_halted": False})
    class HoldXlf:
        def target_weights(self, *args):
            return {"XLF": 1.}
    action = _distribution() if confirmed else _distribution(delivery_date=None)
    return Backtester(config, signals, signals.pct_change(fill_method=None), {}, Neutral(), HoldXlf(), PassRisk(),
                      execution_prices=raw, raw_close_prices=raw, corporate_actions=[action], initial_state=initial,
                      trade_start=start, trade_end=index[-1],
                      median_dollar_volume=pd.DataFrame(1e8, index=index, columns=raw.columns)).run()


def test_drawdown_halt_keeps_unreceived_rights_and_sells_new_receipt_on_next_session():
    result = _halted_rights_backtest(confirmed=True)
    portfolio, orders = result["portfolio"], result["orders"]
    assert portfolio.at[pd.Timestamp("2016-09-21"), "security_receivable_value"] == pytest.approx(417.438)
    assert portfolio.at[pd.Timestamp("2016-09-22"), "cash"] == 1000.
    sales = orders.query("side == 'SELL'")
    assert sales["ticker"].tolist() == ["XLF", "XLRE"]
    assert sales["date"].tolist() == [pd.Timestamp("2016-09-21"), pd.Timestamp("2016-09-23")]
    assert sales.iloc[-1].quantity == pytest.approx(13.9146)
    assert portfolio.at[pd.Timestamp("2016-09-23"), "risk_status"] == "DRAWDOWN_HALTED"
    assert portfolio.at[pd.Timestamp("2016-09-23"), "equity"] == pytest.approx(1417.438)


def test_unreceived_security_prevents_research_drawdown_recovery_to_cash():
    result = _halted_rights_backtest(confirmed=False)
    assert result["orders"]["ticker"].tolist() == ["XLF"]
    assert result["orders"]["side"].tolist() == ["SELL"]
    assert not result["portfolio"]["research_reentry"].any()
    assert result["portfolio"].iloc[-1].risk_status == "DRAWDOWN_HALTED"
    assert result["portfolio"].iloc[-1].unconfirmed_security_deliveries
    assert result["final_state"].ledger.quantities == {}
    assert result["final_state"].ledger.corporate_action_state.security_receivables


def test_new_receipt_liquidation_retains_registered_risk_cost_scenario():
    result = _halted_rights_backtest(confirmed=True, cost_scenarios=(2., 7., 20.))
    sales = result["orders"].query("side == 'SELL'")
    assert sales["ticker"].tolist() == ["XLF", "XLRE"]
    assert sales["price"].tolist() == [9.98, 29.94]
    assert sales["slippage_dollars"].tolist() == pytest.approx([2., 0.834876])
    assert result["portfolio"].at[pd.Timestamp("2016-09-23"), "equity"] == pytest.approx(1414.603124)


def test_delivered_recipient_uses_normal_dividend_accounting():
    accrued = apply_corporate_actions(_initial(), [_distribution()], "2016-09-19")
    delivered = apply_corporate_actions(accrued, [_distribution()], "2016-09-22", phase="CLOSE")
    dividend = CorporateAction("XLRE", pd.Timestamp("2016-09-23"), "dividend", cash_amount=0.1,
                               payment_date=pd.Timestamp("2016-09-26"), payment_source="issuer")
    paid = apply_corporate_actions(delivered, [dividend], "2016-09-23")
    assert paid.dividend_receivable == pytest.approx(1.39146)
    assert _nav(paid, {"XLF": 20.82562, "XLRE": 29.9}) == pytest.approx(2500.)


def test_allocation_pending_cannot_be_combined_with_invented_average_cost():
    payload = _initial().to_dict() | {"basis_status": {"XLF": "CORPORATE_ACTION_ALLOCATION_PENDING"}}
    with pytest.raises(ValueError, match="unallocated"):
        CorporateActionState.from_dict(payload)
    with pytest.raises(ValueError, match="unallocated"):
        apply_fill(quantities={"XLF": 100.}, average_costs={"XLF": 0.},
                   basis_status={"XLF": "CORPORATE_ACTION_ALLOCATION_PENDING"}, ticker="XLF",
                   quantity_change=-1., price=20., commission=0.)


def _cash_substitution(**changes):
    from data.economic_models import SecurityCashSubstitution

    values = dict(event_id="cash-in-lieu-1", action_key="xlf-xlre-2016", recipient_ticker="XLRE",
                  quantity=0.9146, cash_amount=27.438, payment_date=pd.Timestamp("2016-09-26"),
                  source="account-cash-statement", revision="statement-v1", account_ref="shadow-original")
    return SecurityCashSubstitution(**(values | changes))


def _whole_share_account():
    state = replace(_initial(), account_ref="shadow-original")
    action = _distribution(delivery_rule="WHOLE_SHARES_ONLY")
    accrued = apply_corporate_actions(state, [action], "2016-09-19")
    return apply_corporate_actions(accrued, [action], "2016-09-22", phase="CLOSE")


def test_exact_account_cash_substitution_closes_only_evidenced_rights_at_close():
    from execution.accounting import apply_security_cash_substitution

    before = _whole_share_account()
    opened = apply_security_cash_substitution(before, [_cash_substitution()], "2016-09-26", phase="OPEN")
    assert opened.security_receivables[0].quantity == pytest.approx(0.9146)
    assert opened.settled_cash == 0.
    paid = apply_security_cash_substitution(opened, [_cash_substitution()], "2016-09-26", phase="CLOSE")
    assert paid.quantities == before.quantities
    assert not paid.security_receivables
    assert paid.settled_cash == pytest.approx(27.438)
    assert paid.available_cash("2016-09-26") == 0.
    assert paid.available_cash("2016-09-27") == pytest.approx(27.438)
    assert _nav(paid) == pytest.approx(_nav(before))
    assert not paid.unconfirmed_security_deliveries
    restored = CorporateActionState.from_dict(json.loads(json.dumps(paid.to_dict())))
    repeated = apply_security_cash_substitution(restored, [_cash_substitution()], "2016-09-27", phase="OPEN")
    assert repeated.settled_cash == paid.settled_cash
    assert len(repeated.security_cash_substitutions) == 1
    with pytest.raises(ValueError, match="revision|replay"):
        apply_security_cash_substitution(repeated, [_cash_substitution(cash_amount=29.)], "2016-09-27")


@pytest.mark.parametrize("changes", [{"account_ref": "other-account"}, {"action_key": "other-action"},
                                    {"recipient_ticker": "SPY"}, {"quantity": 1.},
                                    {"payment_date": pd.Timestamp("2016-09-16")}])
def test_cash_substitution_rejects_wrong_account_claim_or_quantity_without_mutation(changes):
    from execution.accounting import apply_security_cash_substitution

    before = _whole_share_account()
    payload = before.to_dict()
    with pytest.raises(ValueError):
        apply_security_cash_substitution(before, [_cash_substitution(**changes)], "2016-09-26")
    assert before.to_dict() == payload


def test_cash_substitution_non_session_payment_is_not_available_at_next_open():
    from execution.accounting import apply_security_cash_substitution

    before = _whole_share_account()
    fact = _cash_substitution(payment_date=pd.Timestamp("2016-09-24"))
    opened = apply_security_cash_substitution(before, [fact], "2016-09-26", phase="OPEN")
    assert opened.settled_cash == 0.
    closed = apply_security_cash_substitution(opened, [fact], "2016-09-26", phase="CLOSE")
    assert closed.available_cash("2016-09-26") == 0.
    assert closed.available_cash("2016-09-27") == pytest.approx(27.438)
    assert closed.security_cash_substitutions[0].payment_date == "2016-09-24"


def test_cost_allocation_history_preserves_original_basis_without_assigning_new_basis():
    initial = replace(_initial(), quantities={"XLF": 100., "XLRE": 5.},
                      average_costs={"XLF": 20., "XLRE": 25.})
    accrued = apply_corporate_actions(initial, [_distribution()], "2016-09-19")
    assert accrued.prior_basis_records[0].ticker == "XLF"
    assert accrued.prior_basis_records[0].quantity == 100.
    assert accrued.prior_basis_records[0].average_cost == 20.
    delivered = apply_corporate_actions(accrued, [_distribution()], "2016-09-22", phase="CLOSE")
    assert len(delivered.prior_basis_records) == 2
    assert delivered.prior_basis_records[1].ticker == "XLRE"
    assert delivered.prior_basis_records[1].quantity == 5.
    assert delivered.prior_basis_records[1].average_cost == 25.
    assert not delivered.average_costs
    assert CorporateActionState.from_dict(json.loads(json.dumps(delivered.to_dict()))) == delivered


def test_ledger_cash_substitution_keeps_close_cash_unspendable_until_next_open():
    ledger = PortfolioLedger(_free_config(), quantities={"XLF": 100.}, average_costs={"XLF": 20.},
                             corporate_action_state=replace(_initial(), account_ref="shadow-original"))
    action = _distribution(delivery_rule="WHOLE_SHARES_ONLY")
    ledger.apply_corporate_actions([action], "2016-09-19")
    ledger.apply_corporate_actions([action], "2016-09-22", phase="CLOSE")
    ledger.apply_corporate_actions((), "2016-09-26", phase="CLOSE",
                                   cash_substitutions=[_cash_substitution()])
    assert ledger.settled_cash_balance == pytest.approx(27.438)
    assert ledger.cash == 0.
    assert not ledger.corporate_action_state.security_receivables
    ledger.apply_corporate_actions((), "2016-09-27")
    assert ledger.cash == pytest.approx(27.438)
    assert ledger.mark(pd.Series({"XLF": 20.82562, "XLRE": 30.})) == pytest.approx(2500.)


def test_fixed_fill_shadow_replay_applies_account_cash_substitution_without_changing_fills():
    index = NyseCalendar().sessions("2016-09-16", "2016-09-27")
    raw = pd.DataFrame({"XLF": 20.82562, "XLRE": 30.}, index=index)
    raw.loc["2016-09-16", "XLF"] = 25.
    fills = [dict(fill_id="original-buy", filled_at="2016-09-16T10:00:00-04:00", settlement_date="2016-09-19",
                  ticker="XLF", side="BUY", quantity=100., price=25., commission=0.)]
    result = replay_recorded_fills(initial_cash=2500., start_session="2016-09-16", end_session="2016-09-27",
        raw_close_prices=raw, actions=[_distribution(delivery_rule="WHOLE_SHARES_ONLY")], fills=fills,
        account_ref="shadow-original", security_cash_substitutions=[_cash_substitution()])
    daily = {item["session"]: item for item in result["daily"]}
    assert result["fill_count"] == 1
    assert result["forward_evidence"] is False
    assert daily["2016-09-26"]["settled_cash"] == pytest.approx(27.438)
    assert daily["2016-09-26"]["available_cash"] == 0.
    assert daily["2016-09-27"]["available_cash"] == pytest.approx(27.438)
    assert daily["2016-09-27"]["nav"] == pytest.approx(2500.)
    assert not daily["2016-09-27"]["unconfirmed_security_deliveries"]
    assert result["accounting_state"]["security_cash_substitutions"][0]["quantity"] == pytest.approx(0.9146)


def test_persisted_prospective_corporate_action_clock_cannot_post_future_rights():
    from datetime import datetime, timezone
    from sqlalchemy import select
    from storage.schema import paper_account_actions, validation_runs
    from tests.test_paper_cycle import ET
    from tests.test_security_distribution_paper import account_fixture

    engine, repo = account_fixture()
    with engine.begin() as conn:
        conn.execute(validation_runs.insert().values(strategy_version="SV-001", runtime_hash="fixture-runtime",
            environment="PAPER", execution_model="REPLAY_OPEN", account_ref="distribution",
            started_at=datetime(2016, 9, 16), status="active", observation_mode="PROSPECTIVE"))
    session = NyseCalendar().next_session(pd.Timestamp(datetime.now(timezone.utc)).tz_convert(ET).date()
                                           + pd.Timedelta(days=14))
    event = _distribution(ex_date=session, delivery_date=None)
    before = repo.get_account("distribution")
    future_at = datetime.combine(session.date(), datetime.min.time().replace(hour=10), tzinfo=ET)
    with pytest.raises(ValueError, match="future"):
        repo.process_corporate_actions("distribution", actions=[event], session=str(session.date()),
            at=future_at, valuation_prices={"XLF": 21., "XLRE": 30.})
    assert repo.get_account("distribution") == before
    with engine.connect() as conn:
        assert conn.execute(select(paper_account_actions)).first() is None


def test_reconciliation_checks_cash_substitution_availability_evidence():
    from datetime import datetime
    from execution.accounting import apply_security_cash_substitution
    from execution.models import AccountSnapshot, BrokerPosition
    from execution.oms import reconcile_account
    from tests.test_paper_cycle import ET

    paid = apply_security_cash_substitution(_whole_share_account(), [_cash_substitution()], "2016-09-26")
    expected = AccountSnapshot(account_ref="shadow-original", nav=2500., settled_cash=27.438,
        available_cash=0., buying_power=0., positions={"XLF": BrokerPosition("XLF", 100., 2082.562),
                                                     "XLRE": BrokerPosition("XLRE", 13., 390.)},
        captured_at=datetime(2016, 9, 26, 16, tzinfo=ET), accounting_state=paid.to_dict())
    payload = paid.to_dict()
    payload["security_cash_substitutions"][0]["available_from_session"] = "2016-09-28"
    actual = replace(expected, accounting_state=payload)
    assert not reconcile_account(account=actual, expected_account=expected).matched
