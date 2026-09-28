from __future__ import annotations

from collections import defaultdict
from typing import Iterable

import numpy as np
import pandas as pd

from data.models import CorporateAction
from data.calendar import NyseCalendar


_PRICE_COLUMNS = ("Open", "High", "Low", "Close")


def locally_adjust_ohlcv(
    frame: pd.DataFrame,
    actions: Iterable[CorporateAction],
) -> pd.DataFrame:
    """Backward-adjust raw OHLC with explicit dividends and split events.

    The newest bar remains on the raw-price scale. Historical factors are
    recomputed from the complete action history, so adding a dividend cannot
    create a discontinuity at a cache-batch boundary.
    """
    if frame.empty:
        return frame.copy()
    if "Close" not in frame:
        raise ValueError("Raw OHLCV data must contain Close.")

    actions = tuple(actions)
    result = frame.copy().sort_index()
    result.index = pd.DatetimeIndex(result.index).tz_localize(None).normalize()
    if result.index.duplicated().any():
        raise ValueError("Corporate-action adjustment requires unique daily bars.")

    dividends: dict[pd.Timestamp, float] = defaultdict(float)
    splits: dict[pd.Timestamp, float] = defaultdict(lambda: 1.0)
    seen_actions: set[str] = set()
    valid_sessions = set(NyseCalendar().sessions(result.index.min(), result.index.max()))
    for raw_action in actions:
        action = raw_action.normalized()
        if action.action_key in seen_actions:
            raise ValueError(f"Duplicate corporate action: {action.action_key}.")
        seen_actions.add(action.action_key)
        session = action.ex_date
        if action.status != "active":
            continue
        if result.index.min() <= session <= result.index.max():
            if session not in result.index or session not in valid_sessions:
                raise ValueError(f"Corporate action date lacks a valid bar/session: {session.date()}.")
        if action.action_type == "dividend":
            dividends[session] += action.cash_amount
        elif action.action_type == "split":
            splits[session] *= action.split_factor

    factors = pd.Series(1.0, index=result.index, dtype=float)
    for position in range(len(result.index) - 1, 0, -1):
        session = result.index[position]
        previous = result.index[position - 1]
        close = float(result.at[session, "Close"])
        dividend = float(dividends.get(session, 0.0))
        split = float(splits.get(session, 1.0))
        denominator = (close + dividend) * split
        if not np.isfinite(denominator) or denominator <= 0.0:
            raise ValueError(f"Invalid corporate action adjustment on {session.date()}.")
        factors.at[previous] = factors.at[session] * close / denominator

    for column in _PRICE_COLUMNS:
        if column in result:
            result[f"Adjusted {column}"] = result[column].astype(float) * factors
    result["Adjustment Factor"] = factors
    result["Dividend"] = pd.Series(dividends, dtype=float).reindex(result.index).fillna(0.0)
    result["Split Factor"] = pd.Series(splits, dtype=float).reindex(result.index).fillna(1.0)
    result.attrs["corporate_actions"] = actions
    result.attrs["price_split_basis"] = "as_traded"
    return result
