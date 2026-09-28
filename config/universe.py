from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date
from typing import Mapping, Sequence

import pandas as pd


US_EQUITY_ETFS = ("SPY", "QQQ", "IWM", "MDY")
INTERNATIONAL_ETFS = ("EFA", "EEM")
BOND_ETFS = ("SHY", "IEF", "TLT", "TIP", "LQD", "HYG")
REAL_ASSET_ETFS = ("GLD", "DBC", "VNQ")
SECTOR_ETFS = ("XLB", "XLE", "XLF", "XLI", "XLK", "XLP", "XLU", "XLV", "XLY")
RISK_ETFS = (
    US_EQUITY_ETFS
    + INTERNATIONAL_ETFS
    + BOND_ETFS
    + REAL_ASSET_ETFS
    + SECTOR_ETFS
)
CASH_ETF = "BIL"
SYNTHETIC_CASH = "CASH_USD"
INITIAL_ETF_UNIVERSE = RISK_ETFS + (CASH_ETF,)
INITIAL_SECURITY_CLASSIFICATION = {
    ticker: {
        "leveraged_or_inverse": False,
        "classification_source": "manual_seed_review_2026-07-17",
    }
    for ticker in INITIAL_ETF_UNIVERSE
}


@dataclass(frozen=True)
class EligibilityRules:
    minimum_history_sessions: int = 756
    liquidity_window_sessions: int = 60
    minimum_median_dollar_volume: float = 25_000_000.0
    minimum_price: float = 5.0
    minimum_data_completeness: float = 0.98
    leveraged_and_inverse_allowed: bool = False


@dataclass(frozen=True)
class UniverseEligibility:
    ticker: str
    as_of: str
    eligible: bool
    reasons: tuple[str, ...]
    history_sessions: int
    median_dollar_volume: float | None
    latest_price: float | None
    data_completeness: float


@dataclass(frozen=True)
class UniverseVersion:
    version: str
    effective_date: str
    seed_tickers: tuple[str, ...]
    rules: EligibilityRules
    approved: bool = False
    approved_by: str | None = None
    historical_universe_integrity: bool = False

    def to_dict(self) -> dict[str, object]:
        payload = asdict(self)
        payload["seed_tickers"] = list(self.seed_tickers)
        return payload


class UniversePolicy:
    """Point-in-time ETF eligibility with no retroactive membership changes."""

    def __init__(
        self,
        seed_tickers: Sequence[str] = INITIAL_ETF_UNIVERSE,
        rules: EligibilityRules = EligibilityRules(),
    ) -> None:
        self.seed_tickers = tuple(dict.fromkeys(seed_tickers))
        self.rules = rules

    def assess(
        self,
        ticker: str,
        frame: pd.DataFrame | None,
        *,
        as_of: pd.Timestamp,
        sessions: pd.DatetimeIndex,
        metadata: Mapping[str, object] | None = None,
    ) -> UniverseEligibility:
        from data.universe_policy import eligibility_history

        as_of = pd.Timestamp(as_of).normalize()
        evaluation_sessions = sessions[sessions <= as_of]
        if evaluation_sessions.empty:
            evaluation_sessions = pd.DatetimeIndex([as_of])
        values = eligibility_history(ticker, frame, evaluation_sessions,
                                     rules=self.rules, metadata=metadata)
        row = values.iloc[-1]
        reasons: list[str] = []
        if frame is None or frame.loc[:as_of].empty:
            reasons.append("no_data")
        if ticker == CASH_ETF and not bool(row.eligible):
            reasons.append("invalid_cash_etf_price")
        if ticker != CASH_ETF:
            if frame is None or not {"Close", "Volume"}.issubset(frame.columns):
                reasons.append("missing_close_or_volume")
            if row.history_sessions < self.rules.minimum_history_sessions:
                reasons.append("insufficient_history")
            if pd.isna(row.latest_price) or row.latest_price < self.rules.minimum_price:
                reasons.append("price_below_minimum")
            if pd.isna(row.median_dollar_volume):
                reasons.append("insufficient_liquidity_history")
            elif row.median_dollar_volume < self.rules.minimum_median_dollar_volume:
                reasons.append("insufficient_dollar_volume")
            if row.data_completeness < self.rules.minimum_data_completeness:
                reasons.append("insufficient_data_completeness")
            if not self.rules.leveraged_and_inverse_allowed:
                flag = values.attrs["leverage_flag"]
                if not isinstance(flag, bool):
                    reasons.append("leverage_classification_missing")
                elif flag:
                    reasons.append("leveraged_or_inverse")
        return UniverseEligibility(
            ticker=ticker, as_of=str(as_of.date()), eligible=bool(row.eligible),
            reasons=tuple(reasons), history_sessions=int(row.history_sessions),
            median_dollar_volume=None if pd.isna(row.median_dollar_volume) else float(row.median_dollar_volume),
            latest_price=None if pd.isna(row.latest_price) else float(row.latest_price),
            data_completeness=float(row.data_completeness),
        )

    @staticmethod
    def next_quarter_effective_date(as_of: pd.Timestamp) -> date:
        as_of = pd.Timestamp(as_of)
        if as_of.tzinfo is not None:
            as_of = as_of.tz_convert("America/New_York").tz_localize(None)
        quarter_end = as_of.to_period("Q").end_time.normalize()
        return (quarter_end + pd.Timedelta(days=1)).date()

    def propose_next_version(
        self,
        *,
        version: str,
        as_of: pd.Timestamp,
        historical_universe_integrity: bool = False,
    ) -> UniverseVersion:
        """Create a draft only; a human must approve before it can be used."""
        return UniverseVersion(
            version=version,
            effective_date=str(self.next_quarter_effective_date(as_of)),
            seed_tickers=self.seed_tickers,
            rules=self.rules,
            approved=False,
            historical_universe_integrity=historical_universe_integrity,
        )
