"""Independent diagnostic window, without financial approvals or live data."""
from dataclasses import replace
import sqlite3

import numpy as np
import pandas as pd
import pytest

from config.settings import Config
from data.calendar import NyseCalendar
from data.economic_view import build_economic_view
from data.models import CorporateAction, ProviderPayload
from data.quality import build_input_contract
from scripts.diagnose_research_window import diagnose, inspect_window, write_reports


@pytest.fixture(scope="module")
def inputs():
    # Deliberately retain one extra session to verify the upper cutoff.
    config = Config(start_date="2018-01-01", end_date="2026-11-13",
                    universe=["SPY", "QQQ", "IWM", "BIL"])
    contract = build_input_contract(config, economic_profile={"version": "economic_view_v1"})
    dates = NyseCalendar().sessions("2018-01-01", "2026-11-13")
    rng = np.random.default_rng(1206)
    bars = {}
    for ticker in contract["required_tickers"]:
        close = 100 * np.exp(np.cumsum(rng.normal(.0006, .005, len(dates))))
        if ticker == "BIL":
            close = 100. + np.arange(len(dates)) * .0002
        if ticker == "^VIX":
            close[:] = 17.
        bars[ticker] = pd.DataFrame(dict(Open=close, Close=close, High=close+1, Low=close-1,
                                         Volume=1e7), index=dates)
    return config, contract, bars


def _run(inputs, *, payment=True, bil_conflict=False, mismatch=False, secondary_metadata=None,
         through="2026-11-12"):
    config, contract, bars = inputs
    actions = [CorporateAction(t, "2021-06-15", "dividend", cash_amount=.12, source="fixture",
                               payment_date="2021-06-22" if payment else None,
                               payment_source="fixture" if payment else None).normalized()
               for t in config.universe]
    if bil_conflict:
        actions.append(CorporateAction("BIL", "2022-03-01", "dividend", cash_amount=.0215,
                                       source="fixture").normalized())
    primary = ProviderPayload(bars, tuple(actions), {}, "tiingo")
    secondary = replace(primary, actions=tuple(actions[1:] if mismatch else actions),
                        metadata=secondary_metadata or {}, source="yahoo")
    as_of = "2026-11-12T21:00:00-05:00"
    parent = build_economic_view({"primary": primary, "secondary": secondary}, [], known_at=as_of)
    return inspect_window(parent, config, contract, as_of=as_of, snapshot_id=8,
                          code={"code_commit": "fixture", "source_hash": "a" * 64},
                          price_start="2018-01-01", research_start="2018-04-01", through=through)


def test_historical_cutoff_separates_session_coverage_from_evidence_time(inputs):
    report, issues = _run(inputs, through="2026-10-30")
    assert not issues
    assert report["latest_session"] == "2026-10-30" and report["stale_sessions"] == 0
    assert report["baseline"]["status"] == "evaluated"
    assert report["identity"]["as_of"].startswith("2026-11-12")
    assert pd.Timestamp(report["identity"]["known_at"]) == pd.Timestamp("2026-11-13T02:00:00Z")
    assert report["identity"]["quality_as_of"].startswith("2026-10-30")
    assert not report["actionable"]


def test_payment_overlay_restricts_actions_and_evidence_to_window(inputs):
    from data.economic_view import _with_payment_overlay, inherit_window_payments

    _, _, bars = inputs
    days = ("2018-02-01", "2021-06-01", "2026-11-13")
    actions = tuple(CorporateAction("SPY", day, "dividend", cash_amount=.5, source="fixture").normalized()
                    for day in days)
    source = ProviderPayload(bars, actions, {}, "fixture")
    cutoff = "2026-11-13T22:00:00+00:00"
    parent = build_economic_view({"primary": source}, (), known_at=cutoff)
    parent = _with_payment_overlay(parent, {
        "actions": [dict(ticker="SPY", ex_date=day, action_type="dividend", cash_amount=.5,
                         source="fixture", payment_date="2026-11-30", payment_source="verified")
                    for day in days],
        "metadata": {"SPY": {"payment_evidence": [{"event_key": a.action_key} for a in actions]}},
    })
    clipped = build_economic_view({"primary": replace(source, actions=actions[1:2])}, (), known_at=cutoff)
    output = inherit_window_payments(clipped, parent)
    assert output.primary.metadata["SPY"]["payment_evidence"] == [{"event_key": actions[1].action_key}]
    assert len(output.primary.actions) == 1
    assert output.primary.actions[0].payment_date == pd.Timestamp("2026-11-30")
    assert clipped.primary.actions[0].payment_date is None
    changed = build_economic_view({"primary": replace(source, actions=(replace(actions[1], cash_amount=1.),))},
                                  (), known_at=cutoff)
    with pytest.raises(ValueError, match="entitlement"):
        inherit_window_payments(changed, parent)


def test_fixed_baseline_keeps_warmup_and_delayed_payment_state(inputs):
    report, issues = _run(inputs)
    assert not issues and report["diagnostic_only"] and not report["admitted"]
    assert report["latest_session"] == "2026-11-12"
    assert [item["outer_windows"] for item in report["offsets"]] == [3, 3, 3]
    assert report["offsets"][0]["eligible_risk_assets"] == 3
    baseline = report["baseline"]
    assert baseline["first_signal"] == "2021-03-31"
    assert baseline["sessions"] == 253
    assert baseline["status"] == "evaluated"
    missing, _ = _run(inputs, payment=False)
    assert missing["baseline"]["status"] == "PROVISIONAL_CASH_FLOWS"
    assert missing["baseline"]["unconfirmed_rows"] > 0
    assert "metrics" not in missing["baseline"]


@pytest.mark.parametrize("conflict,code", [(True, "BIL_ENTITLEMENT_CONFLICT"),
                                           (False, "CORPORATE_ACTION_MISMATCH")])
def test_unresolved_conflicts_stop_before_evaluation(inputs, conflict, code, tmp_path):
    report, review = _run(inputs, bil_conflict=conflict, mismatch=not conflict)
    assert report["baseline"] is None and code in report["blockers"]
    output = tmp_path / "review"
    write_reports(output, report, review, [])
    assert code in (output / "issues.csv").read_text(encoding="utf-8-sig")
    with pytest.raises(FileExistsError):
        write_reports(output, report, review, [])


def test_failed_read_never_creates_database(tmp_path):
    target = tmp_path / "nonexistent.db"
    with pytest.raises(FileNotFoundError):
        diagnose(target)
    assert not target.exists()


def test_warmup_and_secondary_scope_are_mandatory(inputs):
    cfg, contract, bars = inputs
    short = {name: frame.iloc[1:] for name, frame in bars.items()}
    report, _ = _run((cfg, contract, short))
    assert "INCOMPLETE_BENCHMARK_HISTORY" in report["blockers"]
    assert report["baseline"] is None
    exploratory, _ = _run(inputs, secondary_metadata={"SPY": {"purpose": "EXPLORATORY_UNIVERSE"}})
    assert "EXPLORATORY_UNVERIFIED" in exploratory["blockers"]
    assert exploratory["baseline"] is None


def test_diagnostic_rejects_changed_parent_without_touching_it(tmp_path):
    from storage.db import create_all, create_db_engine
    from tests.test_round5_research import _economic_snapshot

    target = tmp_path / "parent.db"
    engine = create_db_engine(f"sqlite:///{target.as_posix()}")
    try:
        create_all(engine)
        snapshot_id, _, _ = _economic_snapshot(engine)
    finally:
        engine.dispose()
    with sqlite3.connect(target) as db:
        db.execute("UPDATE dataset_snapshot_bars SET close = close + 1 WHERE role = 'primary'")
    before = target.read_bytes()
    with pytest.raises(ValueError, match="raw content hash"):
        diagnose(target, snapshot_id=snapshot_id)
    assert target.read_bytes() == before
