from __future__ import annotations

import pandas as pd
import numpy as np

from data.calendar import NyseCalendar
from utils.metrics import annualized_volatility, cagr, max_drawdown, sharpe_ratio, sortino_ratio


def account_delivery_status(account: dict) -> dict:
    """Describe stored account facts without treating a finished sell batch as cash."""
    state = dict(account.get("accounting_state_json") or {})
    pending = {}
    for item in state.get("security_receivables", ()):
        ticker = item["recipient_ticker"]
        pending[ticker] = pending.get(ticker, 0.) + float(item["quantity"])
    prices = state.get("valuation_prices") or {}
    marked = all(isinstance(prices.get(ticker), (int, float)) and np.isfinite(prices[ticker])
                 and prices[ticker] > 0 for ticker in pending)
    pending_value = sum(quantity * prices[ticker] for ticker, quantity in pending.items()) if marked else np.nan
    positions = account.get("positions_json") or {}
    held = any(float(item.get("quantity", 0.)) > 1e-12 for ticker, item in positions.items()
               if ticker != "_meta" and isinstance(item, dict))
    cash_receivables = sum(float(item["amount"]) for item in state.get("receivables", ()))
    fully_cash = (not held and not pending and cash_receivables == 0.
                  and abs(float(account["nav"]) - float(account["settled_cash"])) < 1e-8)
    return {"account_ref": account["account_ref"], "environment": account.get("environment"),
        "last_valuation_session": account.get("last_valuation_session"),
        "security_receivable_quantities": pending, "security_receivable_value": pending_value,
        "Current Sell Batch": account.get("liquidation_status") or "NOT_STARTED",
        "Account Cash Status": ("LEGACY_UNVERIFIED" if "security_receivables" not in state else
                                "ALL_CASH" if fully_cash else "HOLDINGS_OR_RECEIVABLES_REMAIN")}


def evidence_period_metrics(portfolio: pd.DataFrame, *, opening_nav: float,
                            research_cutoff: str | None = None,
                            evidence_role: str | None = None) -> pd.DataFrame:
    """Recompute each evidence segment including its own opening NAV.

    A date after research is a necessary, not sufficient, independence condition.
    These displayed Sharpe/Sortino statistics explicitly use zero RF.
    """
    frame = portfolio.copy()
    data_role = evidence_role or portfolio.attrs.get("evidence_role", "UNCLASSIFIED_FULL_SAMPLE")
    if "date" in frame:
        frame = frame.set_index("date")
    frame.index = pd.to_datetime(frame.index)
    if frame.empty or not frame.index.is_unique or not frame.index.is_monotonic_increasing:
        raise ValueError("Evidence periods require unique increasing portfolio sessions.")
    if not np.isfinite(opening_nav) or opening_nav <= 0:
        raise ValueError("Evidence periods require known positive opening NAV.")
    cutoff = None if not research_cutoff else pd.Timestamp(research_cutoff)
    groups = [("UNCLASSIFIED_FULL_SAMPLE", frame)] if cutoff is None else [
        ("DEVELOPMENT_SAMPLE", frame.loc[frame.index <= cutoff]),
        ("POST_RESEARCH_SAMPLE", frame.loc[frame.index > cutoff]),
    ]
    rows = []
    for role, period in groups:
        if period.empty:
            continue
        prior = frame.loc[frame.index < period.index[0], "equity"]
        initial = opening_nav if prior.empty else float(prior.iloc[-1])
        equity = pd.concat([pd.Series([initial], index=[NyseCalendar().previous_session(period.index[0])]), period["equity"]])
        returns = period["daily_return"]
        rows.append({"Evidence Role": role, "Data Evidence Role": data_role, "Period Start": str(period.index[0].date()),
                     "Period End": str(period.index[-1].date()), "Observations": len(period),
                     "Total Return": float(equity.iloc[-1] / initial - 1.), "CAGR": cagr(equity),
                     "Sharpe (rf=0)": sharpe_ratio(returns), "Sortino (rf=0)": sortino_ratio(returns),
                     "Annual Vol": annualized_volatility(returns), "Max Drawdown": max_drawdown(equity)})
    return pd.DataFrame(rows)


def runtime_is_verified(value: object) -> bool:
    return isinstance(value, (bool, np.bool_)) and bool(value)


def equity_chart(portfolio: pd.DataFrame, summary: dict) -> pd.DataFrame:
    """Use the saved opening NAV only when its versioned meaning is known."""
    curve = portfolio[["date", "equity"]].set_index("date").copy()
    opening_nav = summary.get("Start Equity")
    if (summary.get("Metric Schema Version") == 2
            and isinstance(opening_nav, (int, float))
            and np.isfinite(opening_nav) and opening_nav > 0 and not curve.empty):
        prior_session = NyseCalendar().previous_session(curve.index[0])
        curve = pd.concat([pd.DataFrame({"equity": [opening_nav]}, index=[prior_session]), curve])
        curve.index.name = "date"
    return curve


def eligible_comparison_runs(runs: pd.DataFrame) -> pd.DataFrame:
    """Only complete, currently verified, admitted metrics enter comparison."""
    if runs.empty:
        return runs.copy()
    def eligible(row: pd.Series) -> bool:
        summary = row.get("summary_json")
        return (row.get("admissible") == 1 and row.get("status") == "complete"
                and runtime_is_verified(row.get("runtime_verified"))
                and isinstance(summary, dict)
                and summary.get("Metric Schema Version") == 2
                and summary.get("Metric Status") == "FINAL")
    return runs.loc[runs.apply(eligible, axis=1)].copy()


def format_parameter_display_value(value: object) -> str:
    """Return an Arrow-safe string for a Dashboard parameter table cell."""
    if value is None:
        return ""

    if pd.api.types.is_scalar(value):
        try:
            if pd.isna(value):
                return ""
        except (TypeError, ValueError):
            pass

    return str(value)
