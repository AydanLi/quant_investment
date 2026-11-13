"""Issuer payment dates never establish an actual broker cash receipt."""
from dataclasses import asdict, replace
from unittest.mock import Mock

import pandas as pd
import pytest

from data.economic_view import _with_payment_overlay, build_economic_view, load_economic_view
from data.models import CorporateAction, ProviderPayload


def test_bound_issuer_payment_is_retained_for_research_and_rejected_for_broker_account():
    sessions = pd.to_datetime(["2016-09-16", "2016-09-19", "2016-09-20"])
    bars = pd.DataFrame({"Open": 100., "High": 100., "Low": 100.,
                         "Close": 100., "Volume": 1_000_000.}, index=sessions)
    original = CorporateAction("SPY", "2016-09-19", "dividend", cash_amount=1., source="fixture")
    payload = ProviderPayload({"SPY": bars}, (original,), {}, "fixture")
    view = build_economic_view({"primary": payload}, (), known_at="2016-09-20T21:00:00-04:00")
    paid = replace(original, payment_date=pd.Timestamp("2016-09-22"),
                   payment_source="issuer_evidence:offline-fixture").normalized()
    action = asdict(paid)
    action.update(ex_date=str(paid.ex_date.date()), payment_date=str(paid.payment_date.date()))
    trace = {"event_key": original.action_key, "kind": "ISSUER_SCHEDULE",
             "recorded_scope": "research_only", "allowed_uses": ["HISTORICAL_RESEARCH", "LOCAL_REPLAY"]}
    binding = _with_payment_overlay(view, {"actions": [action],
        "metadata": {"SPY": {"payment_evidence": [trace]}}}).binding
    repo = Mock()
    repo.verified_snapshot_sources.return_value = {"primary": payload}
    repo.snapshot_contract.return_value = {"purpose": "FORMAL_RESEARCH"}
    repo.load_economic_view_binding.return_value = binding
    repo.list_economic_evidence.return_value = []

    historical = load_economic_view(repo, 1, use="HISTORICAL_RESEARCH")
    assert historical.primary.actions[0].payment_date == pd.Timestamp("2016-09-22")
    assert historical.primary.actions[0].payment_source == "issuer_evidence:offline-fixture"
    assert historical.binding["evidence_mode"] == "ORIGINAL_AS_OF"
    with pytest.raises(ValueError, match="actual broker account receipt"):
        load_economic_view(repo, 1, known_at="2016-09-22T21:00:00-04:00",
                           use="BROKER_ACCOUNT", account_ref="broker-1")


def test_cash_payment_scope_does_not_treat_security_entitlement_as_cash():
    from data.economic_models import SecurityDistribution
    from data.payment_evidence import require_payment_scope
    action = SecurityDistribution("XLF", "XLRE", "2016-09-19", 0.139146,
                                  "fixture-distribution", "fixture-revision").normalized()
    require_payment_scope(ProviderPayload({}, (action,), {}, "fixture"),
                          use="BROKER_ACCOUNT", account_ref="broker-fixture")

