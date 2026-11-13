"""Read-only accounting restatement using fixed recorded fills and new evidence.

The replay never resizes or creates an order. Its output belongs to a separate
shadow account and cannot replace journal entries or count as forward evidence.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, replace
from typing import Iterable, Mapping

import pandas as pd

from backtest.ledger import CashSettlement, PortfolioLedger
from config.settings import Config
from data.calendar import NEW_YORK, NyseCalendar
from data.economic_models import SecurityCashSubstitution
from execution.accounting import ACCOUNTING_MODEL_VERSION, EconomicAction, apply_fill
from execution.validation import finite_number
from research.runtime import canonical_hash


def replay_recorded_fills(*, initial_cash: float, start_session: str, end_session: str,
                          raw_close_prices: pd.DataFrame, actions: Iterable[EconomicAction],
                          fills: Iterable[Mapping[str, object]], account_ref: str | None = None,
                          security_cash_substitutions: Iterable[SecurityCashSubstitution] = ()) -> dict:
    """Replay a known cash-only inception through every exchange session.

    Existing positions require their original acquisition journal. This entry
    intentionally cannot guess an opening position, its basis, or a missing fill.
    """
    initial_cash = finite_number(initial_cash, "initial cash", positive=True)
    calendar = NyseCalendar()
    sessions = calendar.sessions(start_session, end_session)
    if sessions.empty:
        raise ValueError("Shadow replay requires at least one exchange session.")
    if not raw_close_prices.index.is_unique or not raw_close_prices.index.is_monotonic_increasing:
        raise ValueError("Raw close marks must have unique increasing sessions.")
    if not sessions.isin(raw_close_prices.index).all():
        raise ValueError("Shadow replay is missing daily valuation sessions.")
    action_list = tuple(action.normalized() for action in actions)
    cash_facts = tuple(fact.normalized() for fact in security_cash_substitutions)
    if cash_facts and (not account_ref or any(fact.account_ref != account_ref for fact in cash_facts)):
        raise ValueError("Shadow cash substitution evidence requires its original account identity.")
    by_session = defaultdict(list)
    identities = set()
    fill_records = []
    for raw in fills:
        fill = dict(raw)
        identifier = str(fill["fill_id"])
        if not identifier or identifier in identities:
            raise ValueError("Duplicate or empty recorded fill identity.")
        identities.add(identifier)
        at = pd.Timestamp(fill["filled_at"])
        if at.tzinfo is None:
            raise ValueError("Recorded fill time must be timezone-aware.")
        session = at.tz_convert(NEW_YORK).tz_localize(None).normalize()
        if session not in sessions:
            raise ValueError("Recorded fill is outside the requested exchange sessions.")
        due = pd.Timestamp(fill["settlement_date"]).normalize()
        if due <= session or not calendar.is_session(due):
            raise ValueError("Recorded settlement must follow the trade on an exchange session.")
        side = str(fill["side"])
        if side not in {"BUY", "SELL"}:
            raise ValueError("Recorded fill side must be BUY or SELL.")
        fill.update(fill_id=identifier, filled_at=at.isoformat(), settlement_date=str(due.date()),
                    ticker=str(fill["ticker"]), side=side,
                    quantity=finite_number(fill["quantity"], "fill quantity", positive=True),
                    price=finite_number(fill["price"], "fill price", positive=True),
                    commission=finite_number(fill["commission"], "fill commission", nonnegative=True))
        by_session[session].append(fill)
        fill_records.append(fill)
    # Preserve journal order for identical timestamps; textual execution IDs
    # are identifiers, not a reliable ordering of partial fills.
    fill_records.sort(key=lambda f: pd.Timestamp(f["filled_at"]))
    config = Config(initial_capital=initial_cash)
    ledger = PortfolioLedger.initialize(config, session=calendar.previous_session(sessions[0]),
                                        prices=pd.Series(dtype=float), account_ref=account_ref)
    daily = []
    for session in sessions:
        ledger.settle(session)
        ledger.apply_corporate_actions(action_list, session, phase="OPEN", cash_substitutions=cash_facts)
        for fill in sorted(by_session[session], key=lambda f: pd.Timestamp(f["filled_at"])):
            quantity_change = fill["quantity"] if fill["side"] == "BUY" else -fill["quantity"]
            if (quantity_change < 0. and fill["quantity"] >
                    ledger.corporate_action_state.sellable_quantities(session).get(fill["ticker"], 0.) + 1e-8):
                raise ValueError("Recorded fill exceeds evidenced sellable security quantity.")
            change = apply_fill(quantities=ledger.quantities, average_costs=ledger.average_costs,
                                ticker=fill["ticker"], quantity_change=quantity_change,
                                price=fill["price"], commission=fill["commission"],
                                basis_status=ledger.corporate_action_state.basis_status)
            ledger.quantities, ledger.average_costs = change.quantities, change.average_costs
            ledger.corporate_action_state = replace(ledger.corporate_action_state,
                quantities=change.quantities, average_costs=change.average_costs, basis_status=change.basis_status)
            ledger.settlement_queue.append(CashSettlement(pd.Timestamp(fill["settlement_date"]), change.cash_change))
            if ledger.cash < -1e-6:
                raise ValueError("Recorded fill violates cash availability before subsequent trades; review is required.")
        ledger.apply_corporate_actions(action_list, session, phase="CLOSE", cash_substitutions=cash_facts)
        if ledger.cash < -1e-6:
            raise ValueError("Recorded fills violate cash availability under the revised evidence; review is required.")
        daily.append({"session": str(session.date()), "nav": ledger.mark(raw_close_prices.loc[session]),
                      "settled_cash": ledger.settled_cash_balance, "unsettled_cash": ledger.unsettled_cash,
                      "available_cash": ledger.cash, "dividend_receivable": ledger.dividend_receivable,
                      "security_receivable_value": ledger.security_receivable_value(raw_close_prices.loc[session]),
                      "unconfirmed_security_deliveries": ledger.corporate_action_state.unconfirmed_security_deliveries,
                      "quantities": dict(ledger.quantities)})
    return {"evidence_role": "RESTATED_SHADOW_ACCOUNT", "forward_evidence": False,
            "accounting_model": ACCOUNTING_MODEL_VERSION, "initial_cash": initial_cash,
            "start_session": str(sessions[0].date()), "end_session": str(sessions[-1].date()),
            "fill_count": len(fill_records), "fill_hash": canonical_hash(fill_records),
            "action_hash": canonical_hash(sorted((a.action_key, a.revision_hash) for a in action_list)),
            "security_cash_substitution_hash": canonical_hash(sorted((f.event_id, f.revision_hash) for f in cash_facts)),
            "original_account_ref": account_ref,
            "total_commission": sum(fill["commission"] for fill in fill_records),
            "daily": daily, "accounting_state": ledger.corporate_action_state.to_dict(),
            "pending_settlements": [{**asdict(item), "settlement_date": str(item.settlement_date.date())}
                                    for item in ledger.settlement_queue]}
