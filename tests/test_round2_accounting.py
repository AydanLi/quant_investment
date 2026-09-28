"""2026-09-23 regressions: payment timing and execution cost assumptions."""
from dataclasses import replace

import pandas as pd
import pytest

from config.settings import Config
from data.models import CorporateAction
from execution.accounting import CorporateActionState, apply_corporate_actions, portfolio_nav
from execution.budget import price_order
from execution.calibration import calibrate_cost_model


def test_payment_date_does_not_supply_open_buying_power():
    action = CorporateAction("SPY", pd.Timestamp("2024-01-03"), "dividend", cash_amount=1.,
                             payment_date=pd.Timestamp("2024-01-05"), payment_source="issuer")
    initial = CorporateActionState(quantities={"SPY": 100.}, average_costs={"SPY": 100.})
    accrued = apply_corporate_actions(initial, [action], "2024-01-03")
    opened = apply_corporate_actions(accrued, [action], "2024-01-05")
    assert opened.settled_cash == 0.
    assert opened.dividend_receivable == 100.
    sold = replace(opened, quantities={}, average_costs={}, settled_cash=9900.)
    closed = apply_corporate_actions(sold, [action], "2024-01-05", phase="CLOSE")
    assert closed.settled_cash == 10000.
    assert closed.dividend_receivable == 0.
    assert portfolio_nav(quantities={}, prices={}, settled_cash=closed.settled_cash) == 10000.
    assert apply_corporate_actions(closed, [action], "2024-01-05", phase="CLOSE") == closed
    assert closed.payments[0].available_from_session == "2024-01-08"
    assert closed.available_cash("2024-01-05") == 9900.
    assert closed.available_cash("2024-01-08") == 10000.


def test_closing_cannot_invent_ex_date_entitlement():
    action = CorporateAction("SPY", pd.Timestamp("2024-01-03"), "dividend", cash_amount=1.)
    with pytest.raises(ValueError, match="pre-open"):
        apply_corporate_actions(CorporateActionState(quantities={"SPY": 100.}),
                                [action], "2024-01-03", phase="CLOSE")


def test_impact_is_continuous_below_old_threshold():
    config = Config()
    costs = [price_order(config, ticker="SPY", side="BUY", quantity=amount / 100.,
                         reference_price=100., adv=1_000_000.).estimated_impact_bps
             for amount in (100., 999., 1000., 1001.)]
    assert costs[0] == pytest.approx(10 * (0.1 ** .5))
    assert costs[1] < costs[2] < costs[3]
    assert costs[3] - costs[1] < .02


def test_calibration_preserves_favorable_shortfall():
    fills = pd.DataFrame({"implementation_shortfall_bps": [-4.] * 30,
                          "commission": [.1] * 30, "notional": [1000.] * 30})
    result = calibrate_cost_model(fills)
    assert result.median_shortfall_bps == -4.
    assert result.suggested_all_in_bps == -3.


def test_unknown_cash_availability_date_never_releases_restricted_payment():
    from execution.accounting import DividendPayment
    state = CorporateActionState(settled_cash=100., payments=(
        DividendPayment("SPY|2024-01-02|dividend", 100., "2024-01-03", "2024-01-04", "rev", "issuer"),))
    with pytest.raises(ValueError, match="date"):
        state.available_cash(pd.NaT)


def test_missing_holding_adv_is_an_execution_rejection():
    from execution.budget import ExecutionBlocked, plan_rebalance
    with pytest.raises(ExecutionBlocked, match="ADV"):
        plan_rebalance(Config(), 1000., 0., {"SPY": 10.}, {"CASH_USD": 1.}, {"SPY": 100.}, {})


@pytest.mark.parametrize("field,value", [("target_annual_vol", float("nan")),
                                          ("impact_model_adv_threshold", 0.),
                                          ("weight_mom_20", -.2)])
def test_economic_config_rejects_invalid_inputs(field, value):
    with pytest.raises(ValueError):
        replace(Config(), **{field: value}).validate_risk_constraints()
