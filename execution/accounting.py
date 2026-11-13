"""Economic accounting shared by historical simulation and local paper accounts.

Prices are always raw and quantities are actual shares. Distribution receivables
belong in NAV, but only confirmed payments become spendable cash.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from math import floor
from typing import Iterable, Mapping

import pandas as pd

from data.models import CorporateAction
from data.economic_models import ALLOCATION_PENDING, SecurityCashSubstitution, SecurityDistribution
from data.calendar import NyseCalendar
from execution.validation import finite_number, validate_exchange_session

ACCOUNTING_MODEL_VERSION = "raw_shares_security_entitlements_v6"
EconomicAction = CorporateAction | SecurityDistribution


@dataclass(frozen=True)
class DividendReceivable:
    action_key: str
    ticker: str
    ex_date: str
    amount: float
    payment_date: str | None
    revision_hash: str
    payment_source: str | None = None


@dataclass(frozen=True)
class DividendPayment:
    action_key: str
    amount: float
    payment_date: str
    available_from_session: str
    revision_hash: str
    payment_source: str


@dataclass(frozen=True)
class SecurityReceivable:
    action_key: str
    ticker: str
    recipient_ticker: str
    ex_date: str
    quantity: float
    delivery_date: str | None
    revision_hash: str
    delivery_source: str | None = None
    delivery_rule: str = "UNCONFIRMED"
    cost_basis_status: str = ALLOCATION_PENDING


@dataclass(frozen=True)
class SecurityDelivery:
    action_key: str
    ticker: str
    recipient_ticker: str
    quantity: float
    delivery_date: str
    available_from_session: str
    revision_hash: str
    delivery_source: str
    delivery_rule: str
    cost_basis_status: str = ALLOCATION_PENDING


@dataclass(frozen=True)
class SecurityCashSubstitutionPayment:
    event_id: str
    action_key: str
    recipient_ticker: str
    quantity: float
    amount: float
    payment_date: str
    available_from_session: str
    revision_hash: str
    source: str
    account_ref: str


@dataclass(frozen=True)
class PriorCostBasis:
    """Audit facts before allocation; these are never assigned to new shares."""
    action_key: str
    ticker: str
    phase: str
    quantity: float
    average_cost: float | None
    basis_status: str | None


@dataclass(frozen=True)
class CorporateActionState:
    quantities: Mapping[str, float] = field(default_factory=dict)
    average_costs: Mapping[str, float] = field(default_factory=dict)
    settled_cash: float = 0.
    receivables: tuple[DividendReceivable, ...] = ()
    applied_actions: Mapping[str, str] = field(default_factory=dict)
    started_session: str | None = None
    last_session: str | None = None
    last_phase: str = "OPEN"
    payments: tuple[DividendPayment, ...] = ()
    last_settlement_session: str | None = None
    security_receivables: tuple[SecurityReceivable, ...] = ()
    security_deliveries: tuple[SecurityDelivery, ...] = ()
    basis_status: Mapping[str, str] = field(default_factory=dict)
    valuation_prices: Mapping[str, float] = field(default_factory=dict)
    account_ref: str | None = None
    security_cash_substitutions: tuple[SecurityCashSubstitutionPayment, ...] = ()
    prior_basis_records: tuple[PriorCostBasis, ...] = ()

    def valuation_quantities(self) -> dict[str, float]:
        """Market exposure includes unsettled securities, without making them sellable."""
        quantities = dict(self.quantities)
        for item in self.security_receivables:
            quantities[item.recipient_ticker] = quantities.get(item.recipient_ticker, 0.) + item.quantity
        return quantities

    def sellable_quantities(self, session: object) -> dict[str, float]:
        session_text = validate_exchange_session(str(pd.Timestamp(session).date()))
        quantities = dict(self.quantities)
        for item in self.security_deliveries:
            if item.available_from_session > session_text:
                quantities[item.recipient_ticker] = quantities.get(item.recipient_ticker, 0.) - item.quantity
        if any(quantity < -1e-8 for quantity in quantities.values()):
            raise ValueError("Delivered security restrictions exceed recorded holdings.")
        return {ticker: max(quantity, 0.) for ticker, quantity in quantities.items() if quantity > 1e-12}

    def available_cash(self, session: object) -> float:
        date = pd.Timestamp(session)
        if pd.isna(date):
            raise ValueError("Cash availability requires a valid session date.")
        date_text = str(date.date())
        restricted = sum(p.amount for p in (*self.payments, *self.security_cash_substitutions)
                         if p.available_from_session > date_text)
        return max(0., self.settled_cash - restricted)

    @property
    def dividend_receivable(self) -> float:
        return sum(item.amount for item in self.receivables)

    @property
    def unconfirmed_payments(self) -> bool:
        return any(item.payment_date is None or not item.payment_source for item in self.receivables)

    @property
    def unconfirmed_security_deliveries(self) -> bool:
        return any(item.delivery_date is None or not item.delivery_source
                   or item.delivery_rule == "UNCONFIRMED"
                   or (item.delivery_rule == "WHOLE_SHARES_ONLY" and abs(item.quantity - round(item.quantity)) > 1e-10)
                   for item in self.security_receivables)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> "CorporateActionState":
        values = dict(payload)
        values["receivables"] = tuple(DividendReceivable(**dict(item)) for item in values.get("receivables", ()))
        values["payments"] = tuple(DividendPayment(**dict(item)) for item in values.get("payments", ()))
        values["security_receivables"] = tuple(SecurityReceivable(**dict(item)) for item in values.get("security_receivables", ()))
        values["security_deliveries"] = tuple(SecurityDelivery(**dict(item)) for item in values.get("security_deliveries", ()))
        values["security_cash_substitutions"] = tuple(SecurityCashSubstitutionPayment(**dict(item))
                                                       for item in values.get("security_cash_substitutions", ()))
        values["prior_basis_records"] = tuple(PriorCostBasis(**dict(item)) for item in values.get("prior_basis_records", ()))
        state = cls(**values)
        _validate_state(state)
        return state


def _validate_state(state: CorporateActionState) -> None:
    finite_number(state.settled_cash, "settled cash", nonnegative=True)
    for ticker, quantity in state.quantities.items():
        finite_number(quantity, f"{ticker} quantity", nonnegative=True)
    for ticker, basis in state.average_costs.items():
        finite_number(basis, f"{ticker} average cost", nonnegative=True)
    for item in state.receivables:
        finite_number(item.amount, "distribution receivable", nonnegative=True)
    for item in state.payments:
        finite_number(item.amount, "distribution payment", nonnegative=True)
        paid, usable = pd.Timestamp(item.payment_date), pd.Timestamp(item.available_from_session)
        if pd.isna(paid) or pd.isna(usable) or usable <= paid:
            raise ValueError("Distribution payment and availability dates are invalid.")
    if state.account_ref is not None and (not isinstance(state.account_ref, str) or not state.account_ref.strip()):
        raise ValueError("Economic account identity must be a nonempty string.")
    for item in state.security_cash_substitutions:
        finite_number(item.quantity, "cash-substituted entitlement quantity", positive=True)
        finite_number(item.amount, "cash substitution payment", positive=True)
        if (not item.event_id or not item.action_key or not item.recipient_ticker or not item.revision_hash
                or not item.source or not state.account_ref or item.account_ref != state.account_ref):
            raise ValueError("Cash substitution lacks account-specific entitlement evidence.")
        paid = pd.Timestamp(item.payment_date)
        if pd.isna(paid) or validate_exchange_session(item.available_from_session) <= item.payment_date:
            raise ValueError("Cash substitution payment and availability dates are invalid.")
    if len({item.event_id for item in state.security_cash_substitutions}) != len(state.security_cash_substitutions):
        raise ValueError("Duplicate cash substitution identity.")
    for item in state.prior_basis_records:
        finite_number(item.quantity, "pre-allocation share quantity", nonnegative=True)
        if item.average_cost is not None:
            finite_number(item.average_cost, "pre-allocation average cost", nonnegative=True)
        if (not item.action_key or not item.ticker or item.phase not in {"ENTITLEMENT", "DELIVERY"}
                or item.basis_status not in {None, ALLOCATION_PENDING}
                or (item.basis_status is not None and item.average_cost is not None)):
            raise ValueError("Invalid pre-allocation cost evidence.")
    if len({(item.action_key, item.ticker, item.phase) for item in state.prior_basis_records}) != len(state.prior_basis_records):
        raise ValueError("Duplicate pre-allocation cost evidence.")
    for status in state.basis_status.values():
        if status != ALLOCATION_PENDING:
            raise ValueError("Unknown cost-basis status.")
    for ticker, price in state.valuation_prices.items():
        finite_number(price, f"{ticker} recorded valuation price", positive=True)
    if set(state.basis_status) & set(state.average_costs):
        raise ValueError("An unallocated cost basis cannot have a verified average cost.")
    for item in (*state.security_receivables, *state.security_deliveries):
        finite_number(item.quantity, "security entitlement quantity", positive=True)
        if not item.action_key or not item.revision_hash or not item.ticker or not item.recipient_ticker:
            raise ValueError("Security entitlement requires identities and securities.")
        if item.cost_basis_status != ALLOCATION_PENDING:
            raise ValueError("Unsupported security cost allocation.")
        if item.delivery_rule not in {"UNCONFIRMED", "EXACT_FRACTIONAL", "WHOLE_SHARES_ONLY"}:
            raise ValueError("Unknown security delivery rule.")
    for item in state.security_receivables:
        if pd.isna(pd.Timestamp(item.ex_date)):
            raise ValueError("Security entitlement requires a valid ex-date.")
        if item.delivery_date is not None and (
                pd.isna(pd.Timestamp(item.delivery_date)) or item.delivery_date < item.ex_date):
            raise ValueError("Security delivery cannot precede entitlement.")
    if len({item.action_key for item in state.security_receivables}) != len(state.security_receivables):
        raise ValueError("Duplicate security entitlement identity.")
    if len({item.action_key for item in state.security_deliveries}) != len(state.security_deliveries):
        raise ValueError("Duplicate security delivery identity.")
    for item in state.security_deliveries:
        if (not item.delivery_source or item.delivery_rule == "UNCONFIRMED"
                or pd.isna(pd.Timestamp(item.delivery_date))
                or validate_exchange_session(item.available_from_session) <= item.delivery_date):
            raise ValueError("Security delivery lacks evidence or a valid availability session.")
    if state.last_phase not in {"OPEN", "CLOSE"}:
        raise ValueError("Unknown accounting phase.")
    if state.last_settlement_session is not None:
        validate_exchange_session(state.last_settlement_session)


def _evidenced_close_session(date: object, calendar: NyseCalendar) -> pd.Timestamp:
    """Date-only evidence takes effect at that session's close, or the next close."""
    return pd.Timestamp(date).normalize() if calendar.is_session(date) else calendar.next_session(date)


def apply_corporate_actions(
    state: CorporateActionState,
    actions: Iterable[EconomicAction],
    session: object,
    *,
    phase: str = "OPEN",
) -> CorporateActionState:
    """Apply pre-open entitlements once; reject retrospective event revisions.

    The first call establishes the account's event-history boundary. Events before
    that boundary are not entitlements of this newly initialized account. Subsequent
    calls may skip sessions without actions, but cannot infer past share ownership
    for a newly discovered action. Such late actions require an explicit replay.
    """
    _validate_state(state)
    if phase not in {"OPEN", "CLOSE"}:
        raise ValueError("Corporate action phase must be OPEN or CLOSE.")
    date = pd.Timestamp(session).normalize()
    if pd.isna(date):
        raise ValueError("Corporate action processing requires a valid session date.")
    date_text = str(date.date())
    if state.last_session is not None and date_text < state.last_session:
        raise ValueError("Corporate action sessions must be processed chronologically.")
    if state.last_session == date_text and state.last_phase == "CLOSE" and phase == "OPEN":
        raise ValueError("Cannot replay the open after the formal close.")
    started = state.started_session or date_text
    if date_text < started:
        raise ValueError("Corporate action session predates the account inception boundary.")
    quantities = dict(state.quantities)
    costs = dict(state.average_costs)
    applied = dict(state.applied_actions)
    receivables = list(state.receivables)
    payments = list(state.payments)
    security_receivables = list(state.security_receivables)
    security_deliveries = list(state.security_deliveries)
    basis_status = dict(state.basis_status)
    prior_basis_records = list(state.prior_basis_records)
    settled_cash = state.settled_cash
    canonical: dict[str, EconomicAction] = {}
    for raw in actions:
        action = raw.normalized()
        if isinstance(action, SecurityDistribution):
            validate_exchange_session(str(action.ex_date.date()))
        elif pd.isna(action.ex_date) or (action.payment_date is not None and pd.isna(action.payment_date)):
            raise ValueError("Corporate action dates must be valid.")
        if action.action_type not in {"split", "dividend", "security_distribution"}:
            raise ValueError(f"Unsupported corporate action: {action.action_type}.")
        if isinstance(action, CorporateAction):
            finite_number(action.cash_amount, "distribution amount", nonnegative=True)
            finite_number(action.split_factor, "split factor", positive=True)
            if action.payment_date is not None and action.payment_date < action.ex_date:
                raise ValueError("Dividend payment date cannot precede its ex-date.")
        key = action.action_key
        previous = canonical.get(key)
        if previous is not None and previous.revision_hash != action.revision_hash:
            raise ValueError(f"Conflicting corporate action revision: {key}.")
        canonical[key] = action
    todays_types: dict[str, set[str]] = {}
    for action in canonical.values():
        if action.ex_date == date and action.status == "active":
            todays_types.setdefault(action.ticker, set()).add(action.action_type)
    if any(len(kinds) > 1 for kinds in todays_types.values()):
        raise ValueError("Same-session split and dividend require an explicit per-share basis review.")
    for key, action in sorted(canonical.items()):
        if key in applied:
            if applied[key] != action.revision_hash:
                raise ValueError(f"Applied corporate action revision changed: {key}; replay is required.")
            continue
        if action.ex_date > date or str(action.ex_date.date()) < started:
            continue
        if action.ex_date < date:
            raise ValueError(f"Unprocessed historical corporate action: {key}; replay is required.")
        if phase != "OPEN":
            raise ValueError("Missing pre-open entitlement processing; replay is required.")
        if action.status == "active" and any(item.recipient_ticker == action.ticker for item in security_receivables):
            raise ValueError("A pending security entitlement requires secondary corporate-action evidence.")
        applied[key] = action.revision_hash
        if action.status != "active":
            continue
        quantity = quantities.get(action.ticker, 0.)
        if action.action_type == "split":
            quantities[action.ticker] = quantity * action.split_factor
            if action.ticker in costs:
                costs[action.ticker] /= action.split_factor
        elif isinstance(action, SecurityDistribution) and quantity > 0.:
            security_receivables.append(SecurityReceivable(
                action_key=key, ticker=action.ticker, recipient_ticker=action.recipient_ticker,
                ex_date=date_text, quantity=finite_number(quantity * action.ratio, "security entitlement quantity", positive=True),
                delivery_date=None if action.delivery_date is None else str(action.delivery_date.date()),
                revision_hash=action.revision_hash, delivery_source=action.delivery_source,
                delivery_rule=action.delivery_rule, cost_basis_status=action.cost_basis_status,
            ))
            # A zero recipient basis would invent taxable P/L. The parent basis
            # is also unallocated until the issuer allocation has been verified.
            prior_basis_records.append(PriorCostBasis(key, action.ticker, "ENTITLEMENT", quantity,
                                                     costs.get(action.ticker), basis_status.get(action.ticker)))
            costs.pop(action.ticker, None)
            basis_status[action.ticker] = action.cost_basis_status
        elif isinstance(action, CorporateAction) and quantity > 0. and action.cash_amount > 0.:
            receivables.append(DividendReceivable(
                action_key=key, ticker=action.ticker, ex_date=date_text,
                amount=quantity * action.cash_amount,
                payment_date=None if action.payment_date is None else str(action.payment_date.date()),
                revision_hash=action.revision_hash, payment_source=action.payment_source,
            ))
    unpaid: list[DividendReceivable] = []
    for item in receivables:
        payable = item.payment_date is not None and item.payment_source and (
            item.payment_date < date_text or (item.payment_date == date_text and phase == "CLOSE")
        )
        if payable:
            settled_cash += item.amount
            payments.append(DividendPayment(
                action_key=item.action_key, amount=item.amount, payment_date=item.payment_date,
                available_from_session=str(NyseCalendar().next_session(item.payment_date).date()),
                revision_hash=item.revision_hash, payment_source=item.payment_source,
            ))
        else:
            unpaid.append(item)
    pending_securities = []
    delivered_keys = {item.action_key for item in security_deliveries}
    calendar = NyseCalendar()
    for item in security_receivables:
        delivery_session = (None if item.delivery_date is None else
                            _evidenced_close_session(item.delivery_date, calendar))
        delivery_session_text = None if delivery_session is None else str(delivery_session.date())
        due = item.delivery_date is not None and item.delivery_source and item.delivery_rule != "UNCONFIRMED" and (
            delivery_session_text < date_text or (delivery_session_text == date_text and phase == "CLOSE"))
        if not due or item.action_key in delivered_keys:
            pending_securities.append(item)
            continue
        delivered_quantity = (item.quantity if item.delivery_rule == "EXACT_FRACTIONAL"
                              else float(floor(item.quantity + 1e-12)))
        if delivered_quantity <= 1e-12:
            pending_securities.append(item)
            continue
        ticker = item.recipient_ticker
        prior_basis_records.append(PriorCostBasis(item.action_key, ticker, "DELIVERY", quantities.get(ticker, 0.),
                                                 costs.get(ticker), basis_status.get(ticker)))
        quantities[ticker] = finite_number(quantities.get(ticker, 0.) + delivered_quantity,
                                           "quantity after security delivery", positive=True)
        costs.pop(ticker, None)
        basis_status[ticker] = item.cost_basis_status
        security_deliveries.append(SecurityDelivery(
            action_key=item.action_key, ticker=item.ticker, recipient_ticker=ticker, quantity=delivered_quantity,
            delivery_date=item.delivery_date, available_from_session=str(calendar.next_session(delivery_session).date()),
            revision_hash=item.revision_hash, delivery_source=item.delivery_source,
            delivery_rule=item.delivery_rule, cost_basis_status=item.cost_basis_status,
        ))
        fractional_remainder = item.quantity - delivered_quantity
        if fractional_remainder > 1e-12:
            pending_securities.append(replace(item, quantity=fractional_remainder))
    result = replace(state,
        quantities={ticker: quantity for ticker, quantity in quantities.items() if quantity > 1e-12},
        average_costs=costs, settled_cash=settled_cash, receivables=tuple(unpaid),
        applied_actions=applied, started_session=started, last_session=date_text,
        last_phase=phase, payments=tuple(payments),
        security_receivables=tuple(pending_securities), security_deliveries=tuple(security_deliveries),
        basis_status=basis_status,
        prior_basis_records=tuple(prior_basis_records),
    )
    _validate_state(result)
    return result


def apply_security_cash_substitution(
    state: CorporateActionState,
    facts: Iterable[SecurityCashSubstitution],
    session: object,
    *,
    phase: str = "CLOSE",
) -> CorporateActionState:
    """Exchange exactly evidenced account rights for cash; infer no redemption rate."""
    _validate_state(state)
    date_text = validate_exchange_session(str(pd.Timestamp(session).date()))
    if phase not in {"OPEN", "CLOSE"}:
        raise ValueError("Cash substitution phase must be OPEN or CLOSE.")
    if state.last_session is not None and date_text < state.last_session:
        raise ValueError("Cash substitution sessions must be processed chronologically.")
    if state.last_session == date_text and state.last_phase == "CLOSE" and phase == "OPEN":
        raise ValueError("Cannot replay the open after the formal close.")
    canonical: dict[str, SecurityCashSubstitution] = {}
    for raw in facts:
        fact = raw.normalized()
        if not state.account_ref or fact.account_ref != state.account_ref:
            raise ValueError("Cash substitution evidence belongs to a different or unknown account.")
        previous = canonical.get(fact.event_id)
        if previous is not None and previous.revision_hash != fact.revision_hash:
            raise ValueError("Conflicting cash substitution revision; replay is required.")
        canonical[fact.event_id] = fact
    pending = list(state.security_receivables)
    payments = list(state.security_cash_substitutions)
    applied = {item.event_id: item.revision_hash for item in payments}
    settled_cash = state.settled_cash
    calendar = NyseCalendar()
    for event_id, fact in sorted(canonical.items()):
        if event_id in applied:
            if applied[event_id] != fact.revision_hash:
                raise ValueError("Applied cash substitution revision changed; replay is required.")
            continue
        payment_session = _evidenced_close_session(fact.payment_date, calendar)
        payment_session_text = str(payment_session.date())
        if payment_session_text > date_text or (payment_session_text == date_text and phase == "OPEN"):
            continue
        matching = next((item for item in pending if item.action_key == fact.action_key
                         and item.recipient_ticker == fact.recipient_ticker), None)
        if matching is None or fact.quantity > matching.quantity + 1e-10:
            raise ValueError("Cash substitution exceeds the corresponding pending security entitlement.")
        if str(fact.payment_date.date()) < matching.ex_date:
            raise ValueError("Cash substitution payment precedes entitlement.")
        if state.last_session is not None and payment_session_text < state.last_session:
            raise ValueError("Late cash substitution evidence requires a separate replay.")
        remainder = matching.quantity - fact.quantity
        pending.remove(matching)
        if remainder > 1e-10:
            pending.append(replace(matching, quantity=remainder))
        settled_cash += fact.cash_amount
        payments.append(SecurityCashSubstitutionPayment(
            event_id, fact.action_key, fact.recipient_ticker, fact.quantity, fact.cash_amount,
            str(fact.payment_date.date()), str(calendar.next_session(payment_session).date()),
            fact.revision_hash, fact.source, fact.account_ref,
        ))
    result = replace(state, settled_cash=settled_cash, security_receivables=tuple(pending),
                     security_cash_substitutions=tuple(payments), last_session=date_text, last_phase=phase)
    _validate_state(result)
    return result


def portfolio_nav(*, quantities: Mapping[str, float], prices: Mapping[str, float], settled_cash: float,
                  unsettled_cash: float = 0., dividend_receivable: float = 0.,
                  security_receivables: Iterable[SecurityReceivable] = ()) -> float:
    value = finite_number(settled_cash, "settled cash", nonnegative=True)
    value += finite_number(unsettled_cash, "unsettled cash")
    value += finite_number(dividend_receivable, "distribution receivable", nonnegative=True)
    for ticker, quantity in quantities.items():
        quantity = finite_number(quantity, f"{ticker} quantity", nonnegative=True)
        if quantity <= 1e-12:
            continue
        if ticker not in prices:
            raise ValueError(f"Missing valid mark price for active holding {ticker}.")
        price = finite_number(prices[ticker], f"mark price for active holding {ticker}", positive=True)
        value += quantity * price
    for item in security_receivables:
        quantity = finite_number(item.quantity, "security receivable quantity", positive=True)
        price = finite_number(prices.get(item.recipient_ticker), f"mark price for security receivable {item.recipient_ticker}", positive=True)
        value += finite_number(quantity * price, "security receivable value", nonnegative=True)
    return finite_number(value, "Portfolio NAV", positive=True)


@dataclass(frozen=True)
class FillAccounting:
    quantities: dict[str, float]
    average_costs: dict[str, float]
    cash_change: float
    gross_realized_pnl: float | None
    realized_pnl: float | None
    basis_status: dict[str, str] = field(default_factory=dict)


def apply_fill(*, quantities: Mapping[str, float], average_costs: Mapping[str, float],
               ticker: str, quantity_change: float, price: float, commission: float,
               basis_status: Mapping[str, str] | None = None) -> FillAccounting:
    change = finite_number(quantity_change, "quantity change")
    if change == 0.:
        raise ValueError("A fill must change the position quantity.")
    price = finite_number(price, "fill price", positive=True)
    commission = finite_number(commission, "commission", nonnegative=True)
    current = finite_number(quantities.get(ticker, 0.), "current quantity", nonnegative=True)
    target = current + change
    if target < -1e-8:
        raise ValueError("Fill would create a short position.")
    result_quantities, result_costs = dict(quantities), dict(average_costs)
    result_status = dict(basis_status or {})
    if any(status != ALLOCATION_PENDING for status in result_status.values()):
        raise ValueError("Unknown cost-basis status.")
    if set(result_status) & set(average_costs):
        raise ValueError("An unallocated cost basis cannot have a verified average cost.")
    gross = realized = None
    if change > 0.:
        if current > 1e-12 and ticker not in average_costs:
            if result_status.get(ticker) != ALLOCATION_PENDING:
                raise ValueError(f"Missing cost basis for existing holding {ticker}.")
            result_costs.pop(ticker, None)
        else:
            old_cost = finite_number(average_costs.get(ticker, 0.), "average cost", nonnegative=True)
            result_costs[ticker] = finite_number((current * old_cost + change * price + commission) / target,
                                          "average cost after fill", nonnegative=True)
            result_status.pop(ticker, None)
    else:
        # Unknown historical basis prevents trustworthy P/L, but must not
        # prevent a sale of a reconciled holding during risk reduction.
        if ticker in average_costs:
            old_cost = finite_number(average_costs[ticker], "average cost", nonnegative=True)
            gross = finite_number((-change) * (price - old_cost), "gross realized P/L")
            realized = finite_number(gross - commission, "realized P/L")
    if target <= 1e-12:
        result_quantities.pop(ticker, None)
        result_costs.pop(ticker, None)
        result_status.pop(ticker, None)
    else:
        result_quantities[ticker] = target
    cash_change = finite_number(-change * price - commission, "fill cash change")
    return FillAccounting(result_quantities, result_costs, cash_change, gross, realized, result_status)
