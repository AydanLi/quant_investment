from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time
from typing import Mapping
from zoneinfo import ZoneInfo

import pandas as pd

from data.models import DataQualityReport
from execution.models import (
    AccountSnapshot,
    Quote,
    ReconciliationResult,
)
from execution.validation import validate_account, finite_number
from services.models import SignalDecision, SignalStatus


NEW_YORK = ZoneInfo("America/New_York")


@dataclass(frozen=True)
class PreTradeVerification:
    verified_at: datetime
    passed: bool
    reasons: tuple[str, ...]
    execution_model: str = "OBSERVED_QUOTES"
    spread_observed: bool = True


def verify_replay_pre_open(*, decision: SignalDecision, verified_at: datetime,
                          account: AccountSnapshot, reference_prices: Mapping[str, float],
                          synthetic_cash_asset: str = "CASH_USD",
                          sell_only: bool = False) -> PreTradeVerification:
    """Validate local replay inputs without claiming an observed bid/ask spread.

    The caller separately verifies the frozen runtime and trusted point-in-time
    snapshot. Reference prices alone cannot establish broker execution quality.
    """
    if verified_at.tzinfo is None or verified_at.utcoffset() is None:
        raise ValueError("Verification timestamp must include a UTC offset.")
    validate_account(account)
    if account.captured_at.tzinfo is None or account.captured_at.utcoffset() is None:
        raise ValueError("Account snapshot timestamp must include a UTC offset.")
    reasons = []
    if not decision.actionable:
        reasons.append("SIGNAL_NOT_ACTIONABLE")
    if verified_at.astimezone(NEW_YORK).date().isoformat() != decision.next_rebalance_session:
        reasons.append("WRONG_EXECUTION_SESSION")
    if verified_at >= decision.approval_deadline:
        reasons.append("APPROVAL_DEADLINE_MISSED")
    if account.captured_at > verified_at:
        reasons.append("ACCOUNT_FROM_FUTURE")
    if (set(account.halt_reasons) | {account.risk_state}) & {"RECONCILIATION_HALTED", "EXECUTION_HALTED"}:
        reasons.append("INDEPENDENT_ACCOUNT_LOCK")
    required = (set(account.positions) | set(decision.target_weights)) - {synthetic_cash_asset}
    if sell_only:
        required = set(account.positions) - {synthetic_cash_asset}
    for ticker in required:
        finite_number(reference_prices.get(ticker), f"{ticker} replay reference", positive=True)
    return PreTradeVerification(verified_at, not reasons, tuple(reasons), "REPLAY_OPEN", False)


def verify_pre_open(
    *,
    decision: SignalDecision,
    verified_at: datetime,
    account: AccountSnapshot,
    quality: DataQualityReport,
    reconciliation: ReconciliationResult,
    quotes: Mapping[str, Quote],
    risk_state: str,
    maximum_quote_age_seconds: float = 60.0,
    synthetic_cash_asset: str = "CASH_USD",
    sell_only: bool = False,
) -> PreTradeVerification:
    now = pd.Timestamp(verified_at)
    if now.tzinfo is None:
        raise ValueError("Verification timestamp must include a UTC offset.")
    else:
        now = now.tz_convert(NEW_YORK)
    reasons: list[str] = []
    if decision.status != SignalStatus.ACTIONABLE:
        reasons.append("SIGNAL_NOT_ACTIONABLE")
    if now.date().isoformat() != decision.next_rebalance_session:
        reasons.append("WRONG_EXECUTION_SESSION")
    local_time = now.timetz().replace(tzinfo=None)
    if local_time >= time.fromisoformat(decision.approval_deadline_time_et):
        reasons.append("APPROVAL_DEADLINE_MISSED")
    if not quality.actionable:
        reasons.append("DATA_NOT_ACTIONABLE")
    if not reconciliation.matched:
        reasons.append("ACCOUNT_NOT_RECONCILED")
    allowed_states = {"NORMAL", "WARNING", "DRIFT_REVIEW"}
    if sell_only:
        allowed_states |= {"DAILY_LOSS_HALTED", "DRAWDOWN_HALTED", "VALUATION_HALTED"}
    if risk_state.upper() not in allowed_states or account.risk_state.upper() not in allowed_states:
        reasons.append("RISK_HALTED")
    if (set(account.halt_reasons) | {account.risk_state}) & {"RECONCILIATION_HALTED", "EXECUTION_HALTED"}:
        reasons.append("INDEPENDENT_ACCOUNT_LOCK")
    if account.settled_cash < -1e-9 or account.available_cash < -1e-9:
        reasons.append("NEGATIVE_CASH_OR_FINANCING")
    if account.buying_power > account.nav + 1e-6:
        reasons.append("LEVERAGE_DETECTED")
    if any(position.quantity < -1e-9 for position in account.positions.values()):
        reasons.append("SHORT_POSITION")
    captured_account = pd.Timestamp(account.captured_at)
    if captured_account.tzinfo is None:
        raise ValueError("Account snapshot timestamp must include a UTC offset.")
    account_age = (now.tz_convert("UTC") - captured_account.tz_convert("UTC")).total_seconds()
    if account_age < -1.0 or account_age > maximum_quote_age_seconds:
        reasons.append("STALE_ACCOUNT")
    if reconciliation.reconciled_at is None:
        reasons.append("STALE_RECONCILIATION")
    else:
        reconciled_at = pd.Timestamp(reconciliation.reconciled_at)
        if reconciled_at.tzinfo is None:
            raise ValueError("Reconciliation timestamp must include a UTC offset.")
        reconciliation_age = (
            now.tz_convert("UTC") - reconciled_at.tz_convert("UTC")
        ).total_seconds()
        if reconciliation_age < -1.0 or reconciliation_age > maximum_quote_age_seconds:
            reasons.append("STALE_RECONCILIATION")
        if reconciled_at < captured_account:
            reasons.append("RECONCILIATION_PREDATES_ACCOUNT")
    required_tickers = {
        ticker
        for ticker in set(decision.target_weights).union(decision.current_weights)
        if ticker != synthetic_cash_asset and abs(
            float(decision.target_weights.get(ticker, 0.0))
            - float(decision.current_weights.get(ticker, 0.0))
        )
        > 1e-9
    }
    if sell_only:
        required_tickers = set(account.positions) - {synthetic_cash_asset}
    missing_quotes = sorted(required_tickers - set(quotes))
    reasons.extend(f"MISSING_QUOTE:{ticker}" for ticker in missing_quotes)
    for ticker, quote in quotes.items():
        if sell_only and ticker not in required_tickers:
            continue
        captured = pd.Timestamp(quote.captured_at)
        if captured.tzinfo is None:
            raise ValueError("Quote timestamp must include a UTC offset.")
        age = (now.tz_convert("UTC") - captured.tz_convert("UTC")).total_seconds()
        if age < -1.0 or age > maximum_quote_age_seconds:
            reasons.append(f"STALE_QUOTE:{ticker}")
    return PreTradeVerification(
        verified_at=now.to_pydatetime(),
        passed=not reasons,
        reasons=tuple(dict.fromkeys(reasons)),
    )
