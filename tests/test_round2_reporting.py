import numpy as np
import pandas as pd
import pytest

from utils.metrics import sharpe_ratio, sortino_ratio, cagr


def test_scalar_rf_matches_geometric_daily_series():
    returns = pd.Series([.01, -.01, .003, .002])
    daily = (1.05 ** (1 / 252)) - 1
    assert sharpe_ratio(returns, .05) == pytest.approx(sharpe_ratio(returns, pd.Series(daily, index=returns.index)))


def test_one_observation_and_invalid_equity_do_not_give_metrics():
    assert np.isnan(sortino_ratio(pd.Series([-.1])))
    with pytest.raises(ValueError, match="positive"):
        cagr(pd.Series([100., -10.]))


def test_evidence_periods_recompute_the_first_new_sample_loss():
    from services.dashboard_display import evidence_period_metrics
    frame = pd.DataFrame({'date': pd.to_datetime(['2024-01-02','2024-01-03','2024-01-04']),
                          'equity': [100., 80., 88.], 'daily_return': [0., -.2, .1]})
    result = evidence_period_metrics(frame, opening_nav=100., research_cutoff='2024-01-02')
    new = result.loc[result['Evidence Role'] == 'POST_RESEARCH_SAMPLE'].iloc[0]
    assert new['Max Drawdown'] == pytest.approx(-.2)
    assert new['Total Return'] == pytest.approx(-.12)
    assert result['Observations'].tolist() == [1,2]


def test_sensitivity_does_not_count_the_main_sampling_parameters():
    from research.monte_carlo import paired_block_bootstrap, evaluate_monte_carlo_robustness
    from tests.test_monte_carlo import _portfolio
    index = pd.bdate_range("2024-01-01", periods=60)
    baseline = _portfolio(np.sin(np.arange(60)) * .01, index)
    candidate = _portfolio(np.sin(np.arange(60)) * .005 + .001, index)
    main = paired_block_bootstrap(baseline, candidate, simulations=10, block_length=20)
    result = evaluate_monte_carlo_robustness(main, block_perturbations={"main": main}, start_date_results={"main": main})
    assert result["block_length_passes"] == {}
    assert result["start_date_passes"] == {}
    assert not result["robustness_supported"]


def test_recomputed_periods_keep_restated_evidence_role():
    from services.dashboard_display import evidence_period_metrics
    frame = pd.DataFrame({'date': pd.to_datetime(['2024-01-02', '2024-01-03']),
                          'equity': [100., 99.], 'daily_return': [0., -.01]})
    frame.attrs['evidence_role'] = 'RESTATED_RESEARCH'
    periods = evidence_period_metrics(frame, opening_nav=100., research_cutoff='2024-01-02')
    assert set(periods['Data Evidence Role']) == {'RESTATED_RESEARCH'}


@pytest.mark.parametrize("role_source", ["raw_metadata", "economic_binding", "input_contract"])
def test_dashboard_restores_evidence_role_from_bound_snapshot(monkeypatch, role_source):
    from types import SimpleNamespace
    from sqlalchemy import create_engine, insert
    from storage.schema import dataset_snapshots
    from storage.db import create_all
    import streamlit_dashboard_db_v1_1_save_experiment as dashboard

    engine = create_engine('sqlite://')
    create_all(engine)
    with engine.begin() as connection:
        connection.execute(insert(dataset_snapshots), {
            'id': 1, 'as_of': '2024-01-31T21:00:00+00:00',
            'status': 'PASS', 'quality_json': {}, 'content_hash': 'fixture', 'primary_source': 'fixture',
            'source_metadata_json': {'primary': {'SPY': {
                'research_restatement': {'role': 'RESTATED_RESEARCH', 'use_scope': 'research_only'}
            }}} if role_source == "raw_metadata" else {'primary': {'SPY': {}}},
            'economic_evidence_json': {'evidence_mode': 'RESTATED_RESEARCH'} if role_source == "economic_binding" else None,
            'input_contract_json': {'purpose': 'RESTATED_RESEARCH'} if role_source == "input_contract" else None,
        })
    runs = pd.DataFrame([
        {'id': 1, 'strategy_version': None, 'dataset_snapshot_id': 1},
        {'id': 2, 'strategy_version': None, 'dataset_snapshot_id': None},
    ])
    def get_experiment_runs(limit, *, include_universe_lab=True):
        assert include_universe_lab is False
        return runs.copy()
    store = SimpleNamespace(engine=engine, get_experiment_runs=get_experiment_runs, close=lambda: None)
    monkeypatch.setattr(dashboard, 'ResearchStore', lambda: store)
    restored = dashboard.load_runs(10)
    assert restored['data_evidence_role'].tolist() == ['RESTATED_RESEARCH', 'LEGACY_UNVERIFIED']
    engine.dispose()
