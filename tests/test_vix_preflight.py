from dataclasses import replace
from hashlib import sha256
import json
import sys
from unittest.mock import Mock

import pandas as pd
import pytest
import requests

from config.settings import Config
from data.vix_preflight import probe_vix, summarize_observations
from scripts import build_trusted_snapshot, probe_vix as command


FRIDAY = "2026-07-31"
MONDAY = "2026-08-03"


@pytest.fixture
def feed(monkeypatch):
    """Exercise the production CSV parsers and HTTP metadata capture, offline."""
    bodies = {
        "cboe": "DATE,OPEN,HIGH,LOW,CLOSE\n07/31/2026,21,22,19,20\n",
        "fred_vixcls": "observation_date,VIXCLS\n2026-07-31,20.0\n",
    }

    def get(session, url, **kwargs):
        name = "cboe" if "cboe" in url else "fred_vixcls"
        response = requests.Response()
        response.url = url
        response.status_code = 200
        response._content = bodies[name].encode()
        for hook in session.hooks["response"]:
            hook(response)
        return response

    monkeypatch.setattr(requests.Session, "get", get)
    return bodies


def probe_at(at, config=None):
    return probe_vix(config or Config(), clock=lambda: pd.Timestamp(at))


def test_probe_captures_both_observations_and_reuses_only_requested_window(feed):
    result = probe_at("2026-08-03T09:24:59-04:00")
    report = result.report
    assert report["target_session"] == FRIDAY
    assert report["next_session"] == MONDAY
    assert report["status"] == "READY" and report["ready_for_fetch"]
    assert set(report["classes"]) == {"MONTH_END", "AFTER_WEEKEND"}
    for name, body in feed.items():
        source = report["sources"][name]
        assert source["sha256"] == sha256(body.encode()).hexdigest()
        assert source["observed_at"] == "2026-08-03T13:24:59+00:00"
        assert source["latest_session"] == FRIDAY
        assert source["target_close"] == 20
        assert result.feeds[name].fetch(FRIDAY, FRIDAY).iloc[0].Close == 20
        assert result.feeds[name].fetch(MONDAY, None).empty


@pytest.mark.parametrize("late", ["cboe", "fred_vixcls", "both"])
def test_missing_on_either_path_holds_the_cycle(feed, late):
    for name in feed:
        if late in (name, "both"):
            feed[name] = feed[name].replace("07/31", "07/30").replace("07-31", "07-30")
    result = probe_at("2026-07-31T20:30:00-04:00")
    assert result.report["status"] == "MISSING_SESSION"
    assert all(item["latest_close"] == 20 for item in result.report["sources"].values())
    assert not result.report["ready_for_fetch"]


@pytest.mark.parametrize("change,status", [
    ("20.02", "WARNING_DIFFERENCE"), ("21", "BLOCK_DIFFERENCE"),
    ("0", "INVALID_SERIES"), ("20.0\n2026-07-31,20.0", "INVALID_SERIES"),
])
def test_rejects_conflicting_or_invalid_closes(feed, change, status):
    feed["fred_vixcls"] = feed["fred_vixcls"].replace("20.0", change)
    assert probe_at("2026-07-31T20:31:00-04:00").report["status"] == status


def test_failed_parse_records_digest_and_still_checks_other_path(feed):
    feed["cboe"] = "bad data\n"
    report = probe_at("2026-08-03T08:00:00-04:00").report
    assert report["status"] == "PROVIDER_ERROR"
    assert report["sources"]["cboe"]["sha256"] == sha256(b"bad data\n").hexdigest()
    assert report["sources"]["fred_vixcls"]["target_close"] == 20


def test_live_probe_refuses_an_unfinished_session_without_silently_clipping(feed):
    feed["cboe"] += "08/03/2026,21,22,19,20\n"
    result = probe_at("2026-08-03T08:45:00-04:00")
    assert not result.report["ready_for_fetch"]
    assert result.report["sources"]["cboe"]["error"] == "FUTURE_SESSION"


def test_new_acquisition_cannot_be_predated(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["build_trusted_snapshot", "--as-of", "2020-01-01"])
    with pytest.raises(SystemExit) as error:
        build_trusted_snapshot.main()
    assert error.value.code == 2
    assert "--as-of cannot override" in capsys.readouterr().err


def test_clock_is_checked_after_capture_and_again_before_budget(feed):
    before = pd.Timestamp("2026-08-03T09:24:58-04:00")
    deadline = pd.Timestamp("2026-08-03T09:25:00-04:00")
    result = probe_vix(Config(), clock=lambda: before)
    assert result.permits_fetch(deadline) is False
    assert probe_vix(Config(), clock=lambda: deadline).report["status"] == "DEADLINE_PASSED"
    moments = iter([before, before, deadline, deadline])
    assert not probe_vix(Config(), clock=lambda: next(moments)).report["ready_for_fetch"]


def test_explicit_older_history_is_distinguished_from_current_target(feed):
    at = "2026-08-04T12:00:00-04:00"
    result = probe_at(at, replace(Config(), end_date=FRIDAY))
    assert result.report["status"] == "HISTORY_ONLY"
    assert result.report["ready_for_fetch"] and not result.report["on_time"]
    assert probe_at(at, replace(Config(), end_date=MONDAY)).report["status"] == "DEADLINE_PASSED"


def test_log_tracks_first_both_and_revision_and_unique_session_counts(feed, monkeypatch, tmp_path, capsys):
    reports = [probe_at("2026-07-31T20:30:00-04:00")]
    feed["cboe"] += "08/03/2026,21,22,19,20\n"
    reports.append(probe_at("2026-08-03T20:30:00-04:00"))
    feed["fred_vixcls"] += "2026-08-03,20\n"
    reports.append(probe_at("2026-08-04T08:30:00-04:00"))
    feed["fred_vixcls"] = feed["fred_vixcls"].replace("2026-08-03,20", "2026-08-03,21")
    reports.append(probe_at("2026-08-04T09:00:00-04:00"))
    summary = summarize_observations([result.report for result in reports])
    assert summary["by_class"]["ORDINARY"]["sessions"] == 1
    assert summary["by_class"]["MONTH_END"]["sessions"] == 1
    assert summary["sessions"][MONDAY]["first_both_at"] == "2026-08-04T12:30:00+00:00"
    assert summary["sessions"][MONDAY]["revisions"]["fred_vixcls"] == 1
    assert summary["sessions"][MONDAY]["first_ready_at"] == "2026-08-04T12:30:00+00:00"
    journal = tmp_path / "vix.jsonl"
    monkeypatch.setattr(sys, "argv", ["probe_vix", "--log", str(journal)])
    monkeypatch.setattr(command, "probe_vix", Mock(side_effect=reports[:2]))
    assert command.main() == 0
    assert command.main() == 2
    assert len(journal.read_text().splitlines()) == 2
    assert "MISSING_SESSION" in capsys.readouterr().out


def test_build_preflight_stops_before_token_or_authenticated_provider(feed, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["build_trusted_snapshot"])
    monkeypatch.delenv("TIINGO_API_TOKEN", raising=False)
    monkeypatch.setattr(build_trusted_snapshot, "TrustedMarketDataRepository", Mock())
    monkeypatch.setattr(build_trusted_snapshot, "require_migrated_schema", Mock())
    monkeypatch.setattr(build_trusted_snapshot, "GovernanceRepository", Mock())
    monkeypatch.setattr(build_trusted_snapshot, "probe_vix", Mock(return_value=probe_at("2026-08-03T09:25:00-04:00")))
    prompt = Mock(side_effect=AssertionError("must not prompt"))
    monkeypatch.setattr(build_trusted_snapshot, "getpass", prompt)
    monkeypatch.setattr(build_trusted_snapshot, "TiingoMarketDataProvider", prompt)
    with pytest.raises(SystemExit) as error:
        build_trusted_snapshot.main()
    assert error.value.code == 2
    output = json.loads(capsys.readouterr().out)
    assert output["tiingo_requests_used"] == 0 and not output["actionable"]
    prompt.assert_not_called()
