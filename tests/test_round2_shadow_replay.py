from copy import deepcopy

import pandas as pd
import pytest

from data.models import CorporateAction
from research.account_replay import replay_recorded_fills


def test_revised_payment_replay_keeps_actual_fills_and_original_inputs():
    prices = pd.DataFrame({"SPY": [100., 99., 99., 99.]},
                          index=pd.to_datetime(["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05"]))
    fills = [dict(fill_id="actual-1", ticker="SPY", side="BUY", quantity=10., price=100.,
                  commission=1., filled_at="2024-01-02T14:35:00+00:00", settlement_date="2024-01-03"),
             dict(fill_id="actual-2", ticker="SPY", side="SELL", quantity=10., price=99.,
                  commission=1., filled_at="2024-01-03T14:35:00+00:00", settlement_date="2024-01-04")]
    original = deepcopy(fills)
    action = CorporateAction("SPY", pd.Timestamp("2024-01-03"), "dividend", cash_amount=1.,
                             payment_date=pd.Timestamp("2024-01-04"), payment_source="issuer_evidence:test")
    report = replay_recorded_fills(initial_cash=2000., start_session="2024-01-02", end_session="2024-01-05",
                                  raw_close_prices=prices, actions=[action], fills=fills)
    rows = {row["session"]: row for row in report["daily"]}
    assert rows["2024-01-03"]["dividend_receivable"] == 10.
    assert rows["2024-01-04"]["available_cash"] == 1988.
    assert rows["2024-01-04"]["nav"] == rows["2024-01-03"]["nav"] == 1998.
    assert rows["2024-01-05"]["available_cash"] == 1998.
    assert report["evidence_role"] == "RESTATED_SHADOW_ACCOUNT"
    assert report["fill_count"] == 2
    assert fills == original


def test_shadow_replay_rejects_duplicate_fills_and_unknown_initial_ownership():
    prices = pd.DataFrame({"SPY": [100.]}, index=pd.to_datetime(["2024-01-02"]))
    fill = dict(fill_id="same", ticker="SPY", side="BUY", quantity=1., price=100., commission=0.,
                filled_at="2024-01-02T14:35:00+00:00", settlement_date="2024-01-03")
    with pytest.raises(ValueError, match="Duplicate"):
        replay_recorded_fills(initial_cash=2000., start_session="2024-01-02", end_session="2024-01-02",
                              raw_close_prices=prices, actions=[], fills=[fill, fill])


def test_later_sale_cannot_hide_earlier_intraday_overdraft():
    prices = pd.DataFrame({"SPY": [100.]}, index=pd.to_datetime(["2024-01-02"]))
    fills = [dict(fill_id="buy", ticker="SPY", side="BUY", quantity=2., price=100., commission=0.,
                  filled_at="2024-01-02T14:35:00+00:00", settlement_date="2024-01-03"),
             dict(fill_id="sell", ticker="SPY", side="SELL", quantity=1., price=100., commission=0.,
                  filled_at="2024-01-02T15:35:00+00:00", settlement_date="2024-01-03")]
    with pytest.raises(ValueError, match="cash availability"):
        replay_recorded_fills(initial_cash=100., start_session="2024-01-02", end_session="2024-01-02",
                              raw_close_prices=prices, actions=[], fills=fills)
