from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from execution.models import AccountSnapshot
from services.models import SignalStatus
from services.signal_service import SignalService
from tests.test_signal_decision import _TrustedLoader, _signal_fixture, governed_runtime


def fixture_service():
    config, data = _signal_fixture()
    for frame in data.values():
        for field in ("Open", "High", "Low", "Close"):
            frame[field] = frame[f"Adjusted {field}"]
    return SignalService(config, loader=_TrustedLoader(data))


def test_unknown_account_has_no_invented_amounts():
    decision = fixture_service().generate_decision(as_of=pd.Timestamp("2024-12-31 20:31", tz="America/New_York"))
    assert decision.status == SignalStatus.DIAGNOSTIC
    assert decision.dollar_deltas is None
    assert decision.estimated_cost_dollars is None


def test_holiday_window_uses_actual_account():
    at = datetime(2025, 1, 1, 12, tzinfo=ZoneInfo("America/New_York"))
    account = AccountSnapshot("real-account", 50000., 50000., 50000., 50000., {}, at, version=7)
    decision = fixture_service().generate_decision(as_of=pd.Timestamp(at), account=account)
    assert decision.status == SignalStatus.ACTIONABLE
    assert decision.account_ref == "real-account"
    assert decision.account_version == 7
    assert sum(decision.dollar_deltas.values()) == pytest.approx(50000.)


def test_naive_decision_time_is_rejected():
    with pytest.raises(ValueError, match="timezone"):
        fixture_service().generate_decision(as_of=pd.Timestamp("2024-12-31 20:31"))


def test_reused_immutable_quality_does_not_hide_current_staleness():
    service = fixture_service()
    decision = service.generate_decision(as_of=pd.Timestamp("2025-01-08 21:00", tz="America/New_York"))
    assert decision.status == SignalStatus.BLOCKED
    assert any("freshness" in reason for reason in decision.block_reasons)


def test_restated_history_cannot_generate_actionable_signal():
    service = fixture_service()
    for frame in service.loader.load().values():
        frame.attrs['security_metadata'] = {'research_restatement': {'role': 'RESTATED_RESEARCH'}}
    at = datetime(2025, 1, 1, 12, tzinfo=ZoneInfo('America/New_York'))
    account = AccountSnapshot('real-account', 50000., 50000., 50000., 50000., {}, at, version=7)
    decision = service.generate_decision(as_of=pd.Timestamp(at), account=account)
    assert decision.status == SignalStatus.BLOCKED
    assert any('research-only' in reason.lower() for reason in decision.block_reasons)
