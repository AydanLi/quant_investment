"""Diagnostic statistics never authorize a model or accept invalid economics."""
import numpy as np
import pandas as pd
import pytest

from research.mirror_walk_forward import evaluate_mirror_walk_forward
from research.monte_carlo import paired_block_bootstrap
from tests.test_mirror_walk_forward import _evaluation_inputs
from tests.test_monte_carlo import _portfolio


def test_mirror_passing_diagnostics_cannot_grant_strategy_admission():
    baseline, candidates, parameters = _evaluation_inputs()
    result = evaluate_mirror_walk_forward(
        baseline=baseline, candidates=candidates, candidate_parameters=parameters,
        first_validation_start=pd.Timestamp("2022-01-01"),
        holdout_start=pd.Timestamp("2024-01-01"),
        start_dates=[pd.Timestamp("2022-01-01"), pd.Timestamp("2022-07-01")],
        crisis_periods={}, trading_cost_bps=5.0, slippage_bps=2.0,
        baseline_trading_cost_bps=5.0, baseline_slippage_bps=2.0,
        independent_signal=True, historical_universe_integrity=True,
    )
    assert all(result["gates"].values())
    assert result["admitted"] is False
    assert result["diagnostic_gates_passed"] is True
    assert result["position_changes_authorized"] is False
    assert result["evidence_role"] == "READ_ONLY_DIAGNOSTIC"


def test_monte_carlo_rejects_infinite_returns_before_resampling():
    dates = pd.bdate_range("2024-01-01", periods=60)
    baseline = _portfolio(np.sin(np.arange(60)) * .01, dates)
    candidate = baseline.copy()
    # Gross/net arithmetic can still appear consistent when both are infinite.
    candidate.loc[dates[0], ["daily_return", "gross_return"]] = np.inf
    with pytest.raises(ValueError, match="finite"):
        paired_block_bootstrap(baseline, candidate, simulations=10, block_length=20)
