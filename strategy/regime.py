from __future__ import annotations

import math
import pandas as pd

from config.settings import Config


class RegimeDetector:
    def __init__(self, config: Config):
        self.config = config

    def classify(self, date: pd.Timestamp, prices: pd.DataFrame, features: dict) -> str:
        benchmark = self.config.benchmark
        fear = self.config.fear_gauge

        if benchmark not in prices.columns or fear not in prices.columns:
            raise ValueError("Regime classification requires benchmark and VIX data.")

        try:
            benchmark_price = prices.at[date, benchmark]
            vix = prices.at[date, fear]
            ma_200 = features["ma_200"].at[date, benchmark]
            # This is distance from the moving average, not peak-to-trough drawdown.
            deviation = features.get("ma200_deviation", features.get("drawdown_200"))
            if deviation is None:
                raise KeyError("ma200_deviation")
            dd_200 = deviation.at[date, benchmark]
        except (KeyError, TypeError) as exc:
            raise ValueError(
                f"Regime inputs are incomplete for {pd.Timestamp(date).date()}."
            ) from exc

        try:
            finite = all(math.isfinite(float(value)) for value in (benchmark_price, vix, ma_200, dd_200))
        except (TypeError, ValueError):
            finite = False
        if not finite:
            raise ValueError(
                f"Regime inputs must be finite and non-missing for {pd.Timestamp(date).date()}."
            )

        if vix >= self.config.vix_risk_off_threshold or dd_200 <= self.config.max_allowed_drawdown_from_200d:
            return "risk_off"
        if benchmark_price > ma_200 and vix < self.config.vix_high_threshold:
            return "bull_trend"
        if benchmark_price <= ma_200 and vix >= self.config.vix_high_threshold:
            return "bear_high_vol"
        return "neutral"
