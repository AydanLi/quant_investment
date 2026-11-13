"""Numeric checks at execution and account persistence boundaries."""
from __future__ import annotations

from math import isfinite
from datetime import date, datetime, timezone
from calendar import monthrange
from functools import lru_cache
from zoneinfo import ZoneInfo


@lru_cache(maxsize=256)
def _nyse_month_sessions(year: int, month: int) -> frozenset[str]:
    from data.calendar import NyseCalendar

    first = date(year, month, 1)
    last = date(year, month, monthrange(year, month)[1])
    return frozenset(item.date().isoformat() for item in NyseCalendar().sessions(first, last))


def validate_exchange_session(session: object) -> str:
    """Require a canonical date representing a real NYSE trading session."""
    text = str(session)
    try:
        value = date.fromisoformat(text)
    except (TypeError, ValueError) as exc:
        raise ValueError("Execution session must be an ISO date.") from exc
    if value.isoformat() != text or text not in _nyse_month_sessions(value.year, value.month):
        raise ValueError("Execution session must be a NYSE trading session.")
    return text


def _aware_timestamp(value: datetime, name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must include a UTC offset.")
    return value


def validate_local_fill_calendar(fill, *, execution_session: str | None = None) -> str:
    """Validate new local ETF fills under the registered NYSE T+1 model."""
    from data.calendar import NyseCalendar

    filled_at = _aware_timestamp(fill.filled_at, "Fill timestamp")
    trade_session = validate_exchange_session(filled_at.astimezone(ZoneInfo("America/New_York")).date().isoformat())
    if execution_session is not None and validate_exchange_session(execution_session) != trade_session:
        raise ValueError("Fill timestamp does not match the execution session.")
    settlement = validate_exchange_session(fill.settlement_date)
    expected = NyseCalendar().next_session(trade_session).date().isoformat()
    if settlement != expected:
        raise ValueError("Local ETF fills must settle on the next NYSE session (T+1).")
    return trade_session


def validate_execution_clock(session: str, at: datetime, *, observation_mode: str = "HISTORICAL_REPLAY",
                             last_session: str | None = None, now: datetime | None = None) -> str:
    """Validate event clocks; repositories supply the persisted observation mode."""
    at = _aware_timestamp(at, "Execution timestamp")
    session = validate_exchange_session(session)
    if observation_mode not in {"HISTORICAL_REPLAY", "PROSPECTIVE", "UNRECORDED"}:
        raise ValueError("Unknown execution observation mode.")
    if session > at.astimezone(ZoneInfo("America/New_York")).date().isoformat():
        raise ValueError("Execution session cannot be later than its event timestamp.")
    if last_session is not None and session < validate_exchange_session(last_session):
        raise ValueError("Execution sessions must be processed chronologically.")
    if observation_mode == "PROSPECTIVE":
        actual_now = datetime.now(timezone.utc) if now is None else _aware_timestamp(now, "Actual timestamp")
        if at > actual_now:
            raise ValueError("Prospective execution cannot use a future event timestamp.")
    return session


def finite_number(value: object, name: str, *, positive: bool = False, nonnegative: bool = False) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{name} must be a finite number.") from exc
    if not isfinite(number):
        raise ValueError(f"{name} must be a finite number.")
    if positive and number <= 0.0:
        raise ValueError(f"{name} must be positive.")
    if nonnegative and number < 0.0:
        raise ValueError(f"{name} cannot be negative.")
    return number


def validate_account(account) -> None:
    finite_number(account.nav, "Account NAV", positive=True)
    for name in ("settled_cash", "available_cash", "buying_power", "total_commission"):
        finite_number(getattr(account, name), name)
    finite_number(account.unsettled_cash, "Unsettled cash")
    finite_number(account.dividend_receivable, "Dividend receivable", nonnegative=True)
    finite_number(account.security_receivable_value, "Security receivable value", nonnegative=True)
    if account.high_water is not None:
        finite_number(account.high_water, "High water", positive=True)
    for ticker, position in account.positions.items():
        finite_number(position.quantity, f"{ticker} quantity")
        finite_number(position.market_value, f"{ticker} market value")


def validate_fill(fill) -> None:
    finite_number(fill.quantity, "Fill quantity", positive=True)
    finite_number(fill.price, "Fill price", positive=True)
    finite_number(fill.commission, "Fill commission", nonnegative=True)
    finite_number(fill.implementation_shortfall_bps, "Fill shortfall")
    finite_number(fill.quantity * fill.price + fill.commission, "Fill cash amount")
