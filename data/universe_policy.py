"""One causal eligibility calculation for governance and strategy features."""
from __future__ import annotations

import numpy as np
import pandas as pd

from config.universe import CASH_ETF, INITIAL_SECURITY_CLASSIFICATION, EligibilityRules


def eligibility_history(ticker, frame, sessions, *, rules: EligibilityRules, metadata=None):
    index = pd.DatetimeIndex(sessions)
    history = pd.DataFrame(index=index) if frame is None else frame.reindex(index)
    close = pd.to_numeric(history.get("Close", pd.Series(index=index, dtype=float)), errors="coerce")
    volume = pd.to_numeric(history.get("Volume", pd.Series(index=index, dtype=float)), errors="coerce")
    observed = np.isfinite(close) & close.gt(0.) & np.isfinite(volume) & volume.ge(0.)
    count = observed.astype(int).cumsum()
    positions = pd.Series(np.arange(len(index), dtype=float), index=index)
    first_position = positions.where(observed).expanding().min()
    completeness = (count / (positions - first_position + 1.)).fillna(0.)
    liquidity = (close * volume).rolling(rules.liquidity_window_sessions,
                                       min_periods=rules.liquidity_window_sessions).median()
    classification = {**INITIAL_SECURITY_CLASSIFICATION.get(ticker, {}), **(metadata or {})}
    flag = classification.get("leveraged_or_inverse")
    classification_ok = rules.leveraged_and_inverse_allowed or (isinstance(flag, bool) and not flag)
    result = pd.DataFrame({"history_sessions": count, "latest_price": close,
                           "median_dollar_volume": liquidity, "data_completeness": completeness})
    result["eligible"] = (count.ge(rules.minimum_history_sessions)
                          & liquidity.ge(rules.minimum_median_dollar_volume)
                          & close.ge(rules.minimum_price)
                          & completeness.ge(rules.minimum_data_completeness) & classification_ok)
    if ticker == CASH_ETF:
        result["eligible"] = np.isfinite(close) & close.gt(0.)
    result.attrs["leverage_flag"] = flag
    return result
