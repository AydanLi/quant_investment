from dataclasses import asdict
from datetime import datetime, timezone
from types import SimpleNamespace

import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

from config.settings import Config
from services.etf_discovery import ETFProfile, ETFQuote, ETFSearchResult
import services.universe_lab_dashboard as lab


def test_candidate_changes_protect_support_assets_but_allow_spy_removal():
    editor = lab.new_editor(Config())
    lab.remove_candidate(editor, "SPY")
    assert "SPY" not in editor["tickers"]
    for ticker in ("BIL", "CASH_USD", "^VIX"):
        with pytest.raises(ValueError, match="protected"):
            lab.remove_candidate(editor, ticker)
    declaration = lab.build_declaration("https://issuer.example/etf", "analyst", True)
    lab.add_candidate(editor, "NEW", declaration)
    assert editor["declarations"]["NEW"]["status"] == "USER_DECLARED_UNVERIFIED"
    with pytest.raises(ValueError):
        lab.build_declaration("javascript:bad", "analyst", True)


class LabRepository:
    def __init__(self):
        self.saved = []
        self.promoted = []

    def list_drafts(self):
        return self.saved

    def save_draft(self, name, baseline_config, candidate_tickers, declarations, **kwargs):
        row = dict(id=1, name=name, revision=1, baseline_config_json=asdict(baseline_config),
            candidate_tickers_json=list(candidate_tickers), declarations_json=dict(declarations), promoted_version=None)
        self.saved = [row]
        return row

    def get_draft(self, draft_id):
        return self.saved[0]

    def list_comparisons(self, draft_id):
        return []

    def promote_draft(self, draft_id, revision, *, new_version):
        self.promoted.append((draft_id, revision, new_version))
        return new_version


def test_render_language_and_search_selection_are_passive_until_buttons(monkeypatch):
    calls = []
    repo = LabRepository()
    at = datetime.now(timezone.utc)
    class Discovery:
        def search(self, query, **kwargs):
            calls.append("search")
            return (ETFSearchResult("NEW", "New ETF", "PCX"),)
        def get_profile(self, ticker, **kwargs):
            calls.append("profile")
            return ETFProfile("NEW", "New ETF", "PCX", "USD", None, None, None, None, None, at,
                expense_ratio=.001, source_url="https://finance.yahoo.com/quote/NEW/")
        def get_quote(self, ticker, **kwargs):
            calls.append("quote")
            return ETFQuote("NEW", 50, "USD", None, at)
    monkeypatch.setattr(lab, "_dependencies", lambda config: (SimpleNamespace(), repo, SimpleNamespace(), Discovery()))
    script = """import streamlit as st
from config.settings import Config
from services.universe_lab_dashboard import render_universe_lab
language = st.selectbox('Language', ['zh', 'en'], key='test_language')
render_universe_lab(Config(), language)
"""
    app = AppTest.from_string(script, default_timeout=20).run()
    assert not app.exception and not calls and not repo.saved
    app.text_input(key="lab_name").input("My pool").run()
    app.selectbox(key="test_language").select("en").run()
    assert app.text_input(key="lab_name").value == "My pool"
    assert not calls and not repo.saved
    app.text_input(key="lab_search_query").input("new").run()
    app.button(key="lab_search").click().run()
    assert calls == ["search"]
    app.button(key="lab_details").click().run()
    assert calls == ["search", "profile", "quote"]
    profile_frame = app.dataframe[0].value
    assert profile_frame.iloc[0]["Annual expense ratio"] == "0.10%"
    assert profile_frame.iloc[0]["AUM as of"] == "Unknown"
    assert profile_frame.iloc[0]["Inception date"] == "Unknown"
    app.selectbox(key="test_language").select("zh").run()
    assert calls == ["search", "profile", "quote"]
    app.button(key="lab_save").click().run()
    assert not app.exception and len(repo.saved) == 1
    assert repo.saved[0]["name"] == "My pool"


def test_classification_form_never_carries_another_etfs_issuer_or_confirmation(monkeypatch):
    repo = LabRepository()
    at = datetime.now(timezone.utc)
    class Discovery:
        def search(self, query, **kwargs):
            return tuple(ETFSearchResult(ticker, ticker, "PCX") for ticker in ("AAA", "BBB"))
        def get_profile(self, ticker, **kwargs):
            return ETFProfile(ticker, ticker, "PCX", "USD", None, None, None, None, None, at)
        def get_quote(self, ticker, **kwargs):
            return ETFQuote(ticker, 50, "USD", None, at)
    monkeypatch.setattr(lab, "_dependencies", lambda config: (SimpleNamespace(), repo, SimpleNamespace(), Discovery()))
    app = AppTest.from_string("from config.settings import Config\nfrom services.universe_lab_dashboard import render_universe_lab\nrender_universe_lab(Config(), 'en')", default_timeout=20).run()
    app.text_input(key="lab_search_query").input("etf").run()
    app.button(key="lab_search").click().run()
    app.button(key="lab_details").click().run()
    issuer = next(item for item in app.text_input if item.label == "Issuer product information URL")
    issuer.input("https://issuer.example/AAA")
    app.text_input(key="lab_declared_by").input("analyst")
    next(item for item in app.checkbox if "non-leveraged" in item.label).check().run()
    app.selectbox(key="lab_selected_etf").select("BBB").run()
    app.button(key="lab_details").click().run()
    assert not app.exception
    issuer = next(item for item in app.text_input if item.label == "Issuer product information URL")
    confirmation = next(item for item in app.checkbox if "non-leveraged" in item.label)
    assert issuer.value == ""
    assert confirmation.value is False
    assert "BBB" in confirmation.label
    next(item for item in app.button if item.label == "Add to candidate universe").click().run()
    assert "BBB" not in app.session_state["_lab_editor"]["declarations"]


def test_main_workspace_reachable_without_experiments_and_preserves_editor(monkeypatch):
    import streamlit_dashboard_db_v1_1_save_experiment as dashboard
    repo = LabRepository()
    monkeypatch.setattr(dashboard, "load_runs", lambda _: pd.DataFrame())
    monkeypatch.setattr(dashboard, "load_admitted_dynamic_factor", lambda: None)
    monkeypatch.setattr(dashboard, "execute_experiment_and_save", lambda **kw: pytest.fail("Unexpected backtest"))
    monkeypatch.setattr(lab, "_dependencies", lambda config: (SimpleNamespace(), repo, SimpleNamespace(), SimpleNamespace()))
    app = AppTest.from_string("import streamlit_dashboard_db_v1_1_save_experiment as d\nd.main()", default_timeout=30).run()
    app.selectbox(key="dashboard_workspace").select("etf_lab").run()
    assert not app.exception
    app.text_input(key="lab_name").input("Keep this name").run()
    app.multiselect(key="lab_remove_tickers").select("SPY").run()
    app.button(key="lab_remove").click().run()
    assert "SPY" not in app.session_state["_lab_editor"]["tickers"]
    app.selectbox(key="dashboard_workspace").select("research").run()
    app.selectbox(key="dashboard_language").select("en").run()
    app.selectbox(key="dashboard_workspace").select("etf_lab").run()
    assert not app.exception
    assert app.text_input(key="lab_name").value == "Keep this name"
    assert "SPY" not in app.session_state["_lab_editor"]["tickers"]
    assert not repo.saved


def test_compare_and_promote_are_explicit_and_unsaved_edits_block_both(monkeypatch, tmp_path):
    from storage.db import create_all, create_db_engine
    from storage.repositories.universe_lab import UniverseLabRepository
    engine = create_db_engine(f"sqlite:///{(tmp_path / 'lab.db').as_posix()}")
    create_all(engine)
    repo = UniverseLabRepository(engine=engine)
    calls = []
    class Comparisons:
        def prepare(self, draft_id, revision, **kwargs):
            calls.append(("prepare", draft_id, revision, kwargs))
            return {"id": 99}
        def run(self, comparison_id, *, progress=None):
            calls.append(("run", comparison_id))
            progress(dict(completed=1, total=1, scenario_id="BASELINE"))
            return {"id": 99}
    monkeypatch.setattr(repo, "promote_draft", lambda *args, **kwargs: calls.append(("promote", args, kwargs)) or "UV-LAB")
    monkeypatch.setattr(lab, "_dependencies", lambda config: (SimpleNamespace(), repo, Comparisons(), SimpleNamespace()))
    app = AppTest.from_string("from config.settings import Config\nfrom services.universe_lab_dashboard import render_universe_lab\nrender_universe_lab(Config(), 'en')", default_timeout=30).run()
    app.text_input(key="lab_name").input("Saved pool").run()
    app.button(key="lab_save").click().run()
    assert not app.exception and not calls
    app.button(key="lab_run").click().run()
    assert [item[0] for item in calls] == ["prepare", "run"]
    app.text_input(key="lab_name").input("Unsaved edit").run()
    app.button(key="lab_run").click().run()
    app.text_input(key="lab_formal_version").input("UV-LAB").run()
    app.button(key="lab_promote").click().run()
    assert [item[0] for item in calls] == ["prepare", "run"]
    app.button(key="lab_save").click().run()
    app.button(key="lab_promote").click().run()
    assert not app.exception
    assert calls[-1][0] == "promote"


def test_comparison_history_renders_series_metrics_curves_and_holdings(monkeypatch):
    repo = LabRepository()
    repo.save_draft("History", Config(), Config().universe, {})
    comparison = {"id": 5, "status": "COMPLETE", "scenarios_json": [{"scenario_id": "BASELINE",
        "status": "COMPLETE", "run_id": 9, "diagnostics": {"metric_deltas_vs_baseline": {"Sharpe": .1},
            "etfs": [{"ticker": "SPY", "held_sessions": 2}], "execution_rejections": {}}}]}
    repo.list_comparisons = lambda draft_id: [comparison]
    repo.get_comparison = lambda comparison_id: comparison
    curves = []
    monkeypatch.setattr(lab.st, "line_chart", lambda frame: curves.append(frame.copy()))
    store = SimpleNamespace(
        experiments=SimpleNamespace(get_run=lambda run_id: pd.Series({"summary_json": {
            "CAGR": .12, "Sharpe": 1., "Metric Schema Version": 2, "Start Equity": 100.}})),
        get_run_portfolio=lambda run_id: pd.DataFrame({"date": pd.date_range("2024-01-02", periods=2), "equity": [80., 90.]}),
        get_run_weights=lambda *args, **kwargs: pd.DataFrame({"SPY": [.1, .2]}))
    monkeypatch.setattr(lab, "_dependencies", lambda config: (store, repo, SimpleNamespace(), SimpleNamespace()))
    app = AppTest.from_string("from config.settings import Config\nfrom services.universe_lab_dashboard import render_universe_lab\nrender_universe_lab(Config(), 'en')", default_timeout=30).run()
    app.selectbox(key="lab_draft_selection").select(1).run()
    app.button(key="lab_load").click().run()
    assert not app.exception
    assert app.selectbox(key="lab_comparison_1").value == 5
    assert len(app.dataframe) >= 4
    assert curves[-1]["BASELINE"].tolist() == [100., 80., 90.]
    assert curves[-1].index[0] == pd.Timestamp("2023-12-29")
    assert app.text_input(key="lab_trade_end").value == ""


def test_frozen_baseline_uses_complete_manifest_config(monkeypatch):
    import streamlit_dashboard_db_v1_1_save_experiment as dashboard
    config = Config(strategy_version="FROZEN", initial_capital=123456., impact_coefficient_bps=27.)
    manifest = SimpleNamespace(to_config=lambda **kwargs: config)
    store = SimpleNamespace(governance=SimpleNamespace(load_frozen_runtime=lambda version: manifest), close=lambda: None)
    model = {"risk_model": "dynamic_factor", "ewma_half_life_days": 40, "pca_stress_multiplier": 1.5,
        "admission_label": "dynamic_half_life_40_stress_1.5", "strategy_version": "FROZEN"}
    monkeypatch.setattr(dashboard, "load_runs", lambda _: pd.DataFrame())
    monkeypatch.setattr(dashboard, "load_admitted_dynamic_factor", lambda: model)
    monkeypatch.setattr(dashboard, "ResearchStore", lambda **kw: store)
    monkeypatch.setattr(lab, "_dependencies", lambda cfg: (SimpleNamespace(), LabRepository(), SimpleNamespace(), SimpleNamespace()))
    app = AppTest.from_string("import streamlit_dashboard_db_v1_1_save_experiment as d\nd.main()", default_timeout=30).run()
    app.selectbox(key="risk_model").select(next(key for key in dashboard.dashboard_risk_model_options(model) if key.startswith("Dynamic"))).run()
    app.selectbox(key="dashboard_workspace").select("etf_lab").run()
    assert not app.exception
    assert app.session_state["_lab_editor"]["baseline"]["initial_capital"] == 123456.
    assert app.session_state["_lab_editor"]["baseline"]["impact_coefficient_bps"] == 27.
