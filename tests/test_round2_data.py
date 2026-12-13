from dataclasses import replace
from datetime import datetime, timezone
from unittest.mock import patch

import pandas as pd
import pytest

from config.settings import Config
from config.universe import UniversePolicy
from data.adjustments import locally_adjust_ohlcv
from data.calendar import NyseCalendar
from data.features import FeatureEngineer
from data.models import CorporateAction, ProviderPayload
from data.providers import ProviderError, YahooMarketDataProvider
from data.quality import assess_market_data_quality, dataset_content_hash


def bars(dates, values=100.):
    close = pd.Series(values, index=pd.to_datetime(dates))
    return pd.DataFrame({"Open": close, "High": close, "Low": close, "Close": close, "Volume": 1e6})


def assess(primary, secondary, actions=(), *, ticker="SPY", as_of="2024-01-08 21:00"):
    return assess_market_data_quality(
        ProviderPayload({ticker: primary}, actions, {}, "primary"),
        ProviderPayload({ticker: secondary}, actions, {}, "secondary"),
        required_tickers=[ticker], config=Config(universe=[ticker]),
        as_of=pd.Timestamp(as_of, tz="America/New_York"),
    )


def test_weekend_action_cannot_silently_disappear_from_signal_and_qa():
    frame = bars(["2024-01-04", "2024-01-05", "2024-01-08"])
    action = CorporateAction("SPY", pd.Timestamp("2024-01-06"), "dividend", cash_amount=1.)
    report = assess(frame, frame, (action,))
    assert not report.actionable
    assert "ACTION_DATE_NOT_A_SESSION" in {issue.code for issue in report.issues}
    with pytest.raises(ValueError, match="action.*date|action.*session"):
        locally_adjust_ohlcv(frame, [action])


def test_outside_history_action_is_not_a_missing_bar():
    frame = bars(["2024-01-04", "2024-01-05", "2024-01-08"])
    action = CorporateAction("SPY", pd.Timestamp("2023-12-01"), "dividend", cash_amount=1.)
    assert assess(frame, frame, (action,)).actionable
    assert locally_adjust_ohlcv(frame, [action])["Dividend"].sum() == 0.


def test_small_distribution_does_not_confirm_large_unexplained_return():
    primary = bars(["2024-01-04", "2024-01-05"], [100., 89.])
    secondary = bars(primary.index, [100. / 1.0019, 89. / .9981])
    action = CorporateAction("SPY", primary.index[-1], "dividend", cash_amount=.3)
    report = assess(primary, secondary, (action,), as_of="2024-01-05 21:00")
    assert not report.actionable
    assert "UNCONFIRMED_EXTREME_RETURN" in {issue.code for issue in report.issues}


def test_vix_holiday_extra_row_is_not_a_missing_required_session():
    primary = bars(["2024-01-12", "2024-01-15", "2024-01-16"], 13.)
    secondary = primary.drop(pd.Timestamp("2024-01-15"))
    assert assess(primary, secondary, ticker="^VIX", as_of="2024-01-16 21:00").actionable
    missing = secondary.drop(pd.Timestamp("2024-01-16"))
    assert not assess(primary, missing, ticker="^VIX", as_of="2024-01-16 21:00").actionable


def test_current_hash_is_independent_of_datetime_resolution():
    frame = bars(["2024-01-04", "2024-01-05"])
    microseconds = frame.copy()
    microseconds.index = microseconds.index.as_unit("us")
    assert dataset_content_hash({"SPY": frame}, ()) == dataset_content_hash({"SPY": microseconds}, ())


def test_yahoo_closed_end_contract_and_empty_actions_failure():
    frame = bars(["2024-01-04", "2024-01-05"])
    with patch("data.providers.yf.download", return_value=frame) as download:
        YahooMarketDataProvider().fetch_bars(["SPY"], "2024-01-04", "2024-01-05")
    assert download.call_args.kwargs["end"] == "2024-01-06"
    with patch("data.providers.yf.Ticker") as ticker:
        ticker.return_value.history.return_value = pd.DataFrame()
        with pytest.raises(ProviderError, match="actions.*unavailable|actions.*empty"):
            YahooMarketDataProvider().fetch_actions(["SPY"], "2024-01-04", "2024-01-05")


def test_feature_and_policy_share_leverage_exclusion():
    index = NyseCalendar().sessions("2020-01-01", "2024-01-05")
    frame = bars(index)
    frame.attrs["security_metadata"] = {"leveraged_or_inverse": True}
    prices = frame[["Close"]].rename(columns={"Close": "TEST"})
    actual = FeatureEngineer({"TEST": frame}, Config(universe=["TEST"]))._universe_eligibility(prices)
    expected = UniversePolicy(["TEST"]).assess("TEST", frame, as_of=index[-1], sessions=index,
                                               metadata=frame.attrs["security_metadata"])
    assert expected.eligible is False
    assert actual.iloc[-1, 0] == expected.eligible


def repository():
    from storage.db import create_all, create_db_engine
    from storage.repositories.trusted_data import TrustedMarketDataRepository
    engine = create_db_engine("sqlite:///:memory:")
    create_all(engine)
    return TrustedMarketDataRepository(engine=engine)


def snapshot(repo, primary, secondary, actions=(), *, as_of="2024-01-08 21:00"):
    report = assess(primary, secondary, actions, as_of=as_of)
    sid = repo.create_snapshot(report, as_of=pd.Timestamp(as_of, tz="America/New_York").isoformat(),
        start_date=str(primary.index.min().date()), end_date=str(primary.index.max().date()),
        bars={"SPY": primary}, actions=actions, source_by_ticker={"SPY": "primary"},
        secondary_payload=ProviderPayload({"SPY": secondary}, actions, {}, "secondary"))
    return sid, report


def test_payment_evidence_is_immutable_idempotent_and_entitlement_bound(tmp_path):
    from data.payment_evidence import record_payment_evidence, resolve_payment_evidence
    repo = repository()
    frame = bars(["2024-01-04", "2024-01-05", "2024-01-08"])
    action = CorporateAction("SPY", pd.Timestamp("2024-01-05"), "dividend", cash_amount=1.)
    sid, _ = snapshot(repo, frame, frame, (action,))
    document = tmp_path / "issuer.txt"
    document.write_text("Issuer declares January 5 ex-date, February 20 payment.")
    kwargs = dict(source_snapshot_id=sid, event_key=action.action_key, payment_date="2024-02-20",
                  document_path=document, source_uri="https://issuer.test/dividend", published_at="2024-01-02T10:00:00Z",
                  recorded_by="reviewer")
    evidence_id = record_payment_evidence(repo, **kwargs)
    assert record_payment_evidence(repo, **kwargs) == evidence_id
    original = repo.load_snapshot(sid)
    resolved = resolve_payment_evidence(repo, original, known_at="2024-01-08T21:00:00Z")
    assert original.actions[0].payment_date is None
    assert resolved.actions[0].payment_date == pd.Timestamp("2024-02-20")
    assert resolved.actions[0].payment_source.startswith("issuer_evidence:")
    assert resolve_payment_evidence(repo, original, known_at="2024-01-01T21:00:00Z").actions[0].payment_date is None
    revised = replace(original, actions=(replace(action, cash_amount=2.),))
    with pytest.raises(ValueError, match="entitlement"):
        resolve_payment_evidence(repo, revised, known_at="2024-01-08T21:00:00Z")


def test_dependency_inheritance_survives_unrelated_extension_but_not_changed_evidence():
    from scripts.record_data_quality_decision import record_decision
    from data.decision_dependencies import inherit_quality_decisions
    repo = repository()
    left = bars(["2024-01-04", "2024-01-05"], [100., 100.5])
    right = bars(left.index)
    sid, report = snapshot(repo, left, right, as_of="2024-01-05 21:00")
    issue = next(i for i in report.issues if i.code == "CROSS_SOURCE_CLOSE_MISMATCH")
    record_decision(repo, snapshot_id=sid, issue_fingerprint=issue.fingerprint, issue_code=issue.code,
        ticker="SPY", start_date=issue.session, end_date=issue.session, normalization={"kind": "issue_exception"},
        evidence={"uri": "https://issuer.test/review", "document_sha256": "e" * 64}, reason="Reviewed price publication", decided_by="reviewer",
        reusable=True, config=Config(universe=["SPY"]))
    later_left = pd.concat([left, bars(["2024-01-08"])])
    later_right = pd.concat([right, bars(["2024-01-08"])])
    new_id, _ = snapshot(repo, later_left, later_right)
    outcomes = inherit_quality_decisions(repo, new_id, config=Config(universe=["SPY"]))
    assert any(row["status"] == "inherited" for row in outcomes)
    decisions = repo.quality_decisions(new_id)
    assert len(decisions) == 1 and decisions[0].inherited_from_decision_id is not None
    changed = later_left.copy()
    changed.loc[pd.Timestamp("2024-01-05"), ["Open", "High", "Low", "Close"]] = 101.
    changed_id, _ = snapshot(repo, changed, later_right)
    inherit_quality_decisions(repo, changed_id, config=Config(universe=["SPY"]))
    assert repo.quality_decisions(changed_id) == ()
    future_split = CorporateAction("SPY", "2024-02-01", "split", split_factor=2.)
    split_id, _ = snapshot(repo, later_left, later_right, (future_split,))
    split_outcomes = inherit_quality_decisions(repo, split_id, config=Config(universe=["SPY"]))
    assert any(item["status"] == "invalidated" for item in split_outcomes)
    assert not repo.quality_decisions(split_id)


def test_malformed_action_dates_produce_blocking_quality_evidence():
    frame = bars(["2024-01-04", "2024-01-05", "2024-01-08"])
    for action in (CorporateAction("SPY", pd.NaT, "dividend", cash_amount=1.),
                   CorporateAction("SPY", "2024-01-05", "dividend", cash_amount=1., payment_date=pd.NaT)):
        report = assess(frame, frame, (action,))
        assert not report.actionable
        assert "INVALID_CORPORATE_ACTION" in {issue.code for issue in report.issues}
        assert len(report.raw_data_hash) == 64


def test_transport_retries_are_bounded_and_rate_limits_are_not_retried():
    from unittest.mock import Mock
    import requests
    from data.providers import TiingoMarketDataProvider, ProviderRateLimitError
    session = Mock()
    session.get.side_effect = requests.Timeout("temporary")
    provider = TiingoMarketDataProvider(token="synthetic", session=session)
    with patch("data.providers.time.sleep"), pytest.raises(ProviderError, match="3 attempts"):
        provider.fetch_bars(["SPY"], "2024-01-04", "2024-01-05")
    assert session.get.call_count == provider.request_count == 3
    session.reset_mock(side_effect=True)
    session.get.return_value = Mock(status_code=429, headers={"Retry-After": "60"})
    with pytest.raises(ProviderRateLimitError):
        provider.fetch_bars(["SPY"], "2024-01-04", "2024-01-05")
    assert session.get.call_count == 1 and provider.request_count == 4


def test_yahoo_capital_gains_are_included_in_daily_distribution():
    frame = bars(["2024-01-04", "2024-01-05"])
    frame["Dividends"] = [0., .2]
    frame["Capital Gains"] = [0., 1.3]
    frame["Stock Splits"] = 0.
    with patch("data.providers.yf.Ticker") as ticker:
        ticker.return_value.history.return_value = frame
        actions = YahooMarketDataProvider().fetch_actions(["SPY"], "2024-01-04", "2024-01-05")
    assert len(actions) == 1 and actions[0].cash_amount == 1.5


def test_legacy_hash_is_preserved_and_freshness_does_not_mutate_report():
    import hashlib
    from data.quality import report_actionable_at
    frame = bars(["2024-01-04", "2024-01-05"])
    digest = hashlib.sha256()
    digest.update(b"SPY")
    digest.update(pd.util.hash_pandas_object(frame.astype(float), index=True).to_numpy().tobytes())
    digest.update(b"[]")
    assert dataset_content_hash({"SPY": frame}, (), hash_model=None) == digest.hexdigest()
    report = assess(frame, frame, as_of="2024-01-05 21:00")
    original = report.to_dict()
    assert report_actionable_at(report, as_of=pd.Timestamp("2024-01-05 21:00", tz="America/New_York"))
    assert not report_actionable_at(report, as_of=pd.Timestamp("2024-01-08 21:00", tz="America/New_York"))
    assert report.to_dict() == original


def test_payment_evidence_correction_revocation_and_unknown_publication(tmp_path):
    from data.payment_evidence import record_payment_evidence, resolve_payment_evidence
    repo = repository()
    frame = bars(["2024-01-04", "2024-01-05", "2024-01-08"])
    action = CorporateAction("SPY", "2024-01-05", "dividend", cash_amount=1.)
    sid, _ = snapshot(repo, frame, frame, (action,))
    document = tmp_path / "issuer.txt"
    document.write_text("Issuer evidence")
    kwargs = dict(source_snapshot_id=sid, event_key=action.action_key, payment_date="2024-02-20",
        document_path=document, source_uri="https://issuer.test/dividend", recorded_by="reviewer")
    initial = record_payment_evidence(repo, **kwargs)
    original = repo.load_snapshot(sid)
    assert resolve_payment_evidence(repo, original, known_at="2024-01-08T21:00:00Z").actions[0].payment_date is None
    with pytest.raises(ValueError, match="supersedes"):
        record_payment_evidence(repo, **{**kwargs, "payment_date": "2024-02-21"})
    corrected = record_payment_evidence(repo, **{**kwargs, "payment_date": "2024-02-21"},
        supersedes_evidence_id=initial, published_at="2024-01-03T12:00:00Z")
    resolved = resolve_payment_evidence(repo, original, known_at="2024-01-08T21:00:00Z")
    assert resolved.actions[0].payment_date == pd.Timestamp("2024-02-21")
    record_payment_evidence(repo, **{**kwargs, "payment_date": None}, status="REVOKED",
        supersedes_evidence_id=corrected, published_at="2024-01-04T12:00:00Z")
    assert resolve_payment_evidence(repo, original, known_at="2024-01-08T21:00:00Z").actions[0].payment_date is None
    assert original.actions[0].payment_date is None


def test_metadata_is_frozen_and_included_in_canonical_snapshot_hash():
    from data.quality import raw_market_data_hash
    repo = repository()
    frame = bars(["2024-01-04", "2024-01-05"])
    metadata = {"SPY": {"source": "primary", "leveraged_or_inverse": True, "price_split_basis": "as_traded"}}
    primary = ProviderPayload({"SPY": frame}, (), metadata, "primary")
    secondary = replace(primary, source="secondary")
    report = assess_market_data_quality(primary, secondary, required_tickers=["SPY"],
        config=Config(universe=["SPY"]), as_of=pd.Timestamp("2024-01-05 21:00", tz="America/New_York"))
    sid = repo.create_snapshot(report, as_of="2024-01-05T21:00:00-05:00", start_date="2024-01-04",
        end_date="2024-01-05", bars=primary.bars, actions=(), source_by_ticker={"SPY": "primary"},
        primary_metadata=primary.metadata, secondary_payload=secondary)
    restored = repo.verified_snapshot_sources(sid, require_actionable=True)
    assert restored["primary"].metadata == metadata
    changed = replace(primary, metadata={"SPY": {**metadata["SPY"], "leveraged_or_inverse": False}})
    assert raw_market_data_hash(changed, secondary) != report.raw_data_hash
    assert raw_market_data_hash(changed, secondary, hash_model=None) == raw_market_data_hash(primary, secondary, hash_model=None)
    from storage.schema import dataset_snapshots
    with repo.engine.begin() as connection:
        connection.execute(dataset_snapshots.update().where(dataset_snapshots.c.id == sid).values(
            source_metadata_json={"primary": changed.metadata, "secondary": secondary.metadata}))
    with pytest.raises(ValueError, match="raw content hash"):
        repo.verified_snapshot_sources(sid)


def test_legacy_hash_verification_accepts_index_unit_reconstruction_only():
    from data.quality import raw_market_data_hash, verify_raw_market_data_hash
    frame = bars(["2024-01-04", "2024-01-05"])
    frame.index = frame.index.as_unit("ns")
    original = ProviderPayload({"SPY": frame}, (), {}, "primary")
    old_hash = raw_market_data_hash(original, None, hash_model=None)
    reloaded_frame = frame.copy()
    reloaded_frame.index = reloaded_frame.index.as_unit("us")
    restored = replace(original, bars={"SPY": reloaded_frame})
    assert verify_raw_market_data_hash(restored, None, expected_hash=old_hash, hash_model=None)
    reloaded_frame.loc[reloaded_frame.index[-1], "Close"] += .01
    assert not verify_raw_market_data_hash(restored, None, expected_hash=old_hash, hash_model=None)


def test_rejected_reusable_decision_remains_rejected_and_policy_changes_invalidate():
    from scripts.record_data_quality_decision import record_decision
    from data.decision_dependencies import inherit_quality_decisions
    from data.models import DataQualityDisposition
    repo = repository()
    left = bars(["2024-01-04", "2024-01-05"], [100., 100.5])
    right = bars(left.index)
    sid, report = snapshot(repo, left, right, as_of="2024-01-05 21:00")
    issue = next(i for i in report.issues if i.code == "CROSS_SOURCE_CLOSE_MISMATCH")
    record_decision(repo, snapshot_id=sid, issue_fingerprint=issue.fingerprint, issue_code=issue.code,
        ticker="SPY", start_date=issue.session, end_date=issue.session, normalization={},
        evidence={"uri": "https://issuer.test/review", "document_sha256": "e" * 64}, reason="Rejected the discrepancy", decided_by="reviewer",
        disposition=DataQualityDisposition.REJECTED, reusable=True, config=Config(universe=["SPY"]))
    later_left = pd.concat([left, bars(["2024-01-08"])])
    later_right = pd.concat([right, bars(["2024-01-08"])])
    new_id, _ = snapshot(repo, later_left, later_right)
    inherit_quality_decisions(repo, new_id, config=Config(universe=["SPY"]))
    assert repo.quality_decisions(new_id)[0].disposition == DataQualityDisposition.REJECTED
    assert not repo.adjudicated_report(new_id, config=Config()).actionable
    further_left = pd.concat([later_left, bars(["2024-01-09"])])
    further_right = pd.concat([later_right, bars(["2024-01-09"])])
    next_id, _ = snapshot(repo, further_left, further_right, as_of="2024-01-09 21:00")
    result = inherit_quality_decisions(repo, next_id, config=Config(source_block_bps=19.))
    assert any(item["status"] == "invalidated" for item in result)
    assert not repo.quality_decisions(next_id)


def test_old_qa_cannot_be_signed_by_dependency_inheritance():
    from data.decision_dependencies import inherit_quality_decisions
    from storage.schema import dataset_snapshots
    from sqlalchemy import select
    repo = repository()
    frame = bars(["2024-01-04", "2024-01-05", "2024-01-08"])
    report = replace(assess(frame, frame), quality_model_version=None, content_hash="a" * 64)
    sid = repo.create_snapshot(report, as_of="2024-01-08T21:00:00-05:00", start_date="2024-01-04",
        end_date="2024-01-08", bars={"SPY": frame}, actions=(), source_by_ticker={"SPY": "primary"},
        secondary_payload=ProviderPayload({"SPY": frame}, (), {}, "secondary"))
    with pytest.raises(ValueError, match="Legacy QA"):
        inherit_quality_decisions(repo, sid, config=Config())
    with pytest.raises(ValueError, match="not actionable"):
        repo.verified_snapshot_sources(sid, require_actionable=True)
    with repo.engine.connect() as connection:
        stored = connection.execute(select(dataset_snapshots.c.quality_json).where(dataset_snapshots.c.id == sid)).scalar_one()
    assert stored["quality_model_version"] is None and stored["content_hash"] == "a" * 64


def test_payment_restatement_preserves_original_as_of_and_marks_research_role(tmp_path):
    from data.payment_evidence import record_payment_evidence
    from scripts.requalify_snapshot import requalify_snapshot
    from storage.schema import dataset_snapshots
    from sqlalchemy import select
    repo = repository()
    frame = bars(["2024-01-04", "2024-01-05", "2024-01-08"])
    action = CorporateAction("SPY", "2024-01-05", "dividend", cash_amount=1.)
    config = Config(universe=["SPY"])
    primary = ProviderPayload({"SPY": frame, "^VIX": frame}, (action,), {}, "primary")
    secondary = replace(primary, source="secondary")
    original_as_of = "2024-01-08T21:00:00-05:00"
    report = assess_market_data_quality(primary, secondary, required_tickers=["SPY", "^VIX"],
        config=config, as_of=pd.Timestamp(original_as_of))
    sid = repo.create_snapshot(report, as_of=original_as_of, start_date="2024-01-04", end_date="2024-01-08",
        bars=primary.bars, actions=primary.actions, source_by_ticker={"SPY": "primary", "^VIX": "primary"},
        secondary_payload=secondary)
    document = tmp_path / "issuer.txt"
    document.write_text("Issuer dividend payment date: February 20.")
    record_payment_evidence(repo, source_snapshot_id=sid, event_key=action.action_key, payment_date="2024-02-20",
        document_path=document, source_uri="https://issuer.test/dividend", recorded_by="reviewer")
    unchanged_id, _ = requalify_snapshot(repo, sid, config=config, include_payment_evidence=True)
    assert unchanged_id != sid
    assert repo.snapshot_contract(sid) is None
    assert repo.snapshot_contract(unchanged_id)["purpose"] == "LEGACY_UNBOUND_REASSESSMENT"
    known_at = pd.Timestamp.now(tz="UTC").isoformat()
    new_id, restated_report = requalify_snapshot(repo, sid, config=config,
        include_payment_evidence=True, evidence_known_at=known_at)
    from data.economic_view import load_economic_view
    from data.usage import is_research_only
    raw = repo.verified_snapshot_sources(new_id)["primary"]
    assert raw.actions[0].payment_date is None
    view = load_economic_view(repo, new_id)
    restored = view.primary
    assert new_id != sid and restated_report.raw_data_hash == report.raw_data_hash
    assert restored.actions[0].payment_date == pd.Timestamp("2024-02-20")
    contract = repo.snapshot_contract(new_id)
    assert contract["purpose"] == "RESTATED_RESEARCH"
    assert contract["lineage"]["source_snapshot_id"] == sid
    assert is_research_only(restored.metadata)
    trace = restored.metadata["SPY"]["payment_evidence"][0]
    assert pd.Timestamp(trace["recorded_at"]) <= pd.Timestamp(known_at)
    assert view.binding["known_at"] == known_at
    assert repo.load_snapshot(sid).actions[0].payment_date is None
    with repo.engine.connect() as connection:
        assert connection.execute(select(dataset_snapshots.c.as_of).where(dataset_snapshots.c.id == new_id)).scalar_one() == original_as_of


def test_provider_delivery_requires_event_columns_and_respects_closed_interval():
    frame = bars(["2024-01-03", "2024-01-04", "2024-01-05", "2024-01-08"])
    with patch("data.providers.yf.download", return_value=frame):
        result = YahooMarketDataProvider().fetch_bars(["SPY"], "2024-01-04", "2024-01-05")
    assert list(result["SPY"].index) == list(pd.to_datetime(["2024-01-04", "2024-01-05"]))
    with patch("data.providers.yf.Ticker") as ticker:
        ticker.return_value.history.return_value = frame
        with pytest.raises(ProviderError, match="event columns"):
            YahooMarketDataProvider().fetch_actions(["SPY"], "2024-01-04", "2024-01-05")


def test_share_basis_reconciled_split_explains_mechanical_extreme_return():
    primary_frame = bars(["2024-01-04", "2024-01-05"], [100., 50.])
    secondary_frame = bars(primary_frame.index, [50., 50.])
    action = CorporateAction("SPY", "2024-01-05", "split", split_factor=2.)
    primary = ProviderPayload({"SPY": primary_frame}, (action,), {"SPY": {"price_split_basis": "as_traded"}}, "primary")
    secondary = ProviderPayload({"SPY": secondary_frame}, (action,), {"SPY": {"price_split_basis": "current_share_basis"}}, "secondary")
    report = assess_market_data_quality(primary, secondary, required_tickers=["SPY"], config=Config(),
        as_of=pd.Timestamp("2024-01-05 21:00", tz="America/New_York"))
    assert report.status.value == "WARNING" and not report.actionable
    assert "CONFIRMED_EXTREME_RETURN" in {issue.code for issue in report.issues}


def test_reusable_review_requires_a_frozen_evidence_document_identity():
    from scripts.record_data_quality_decision import record_decision
    repo = repository()
    left = bars(["2024-01-04", "2024-01-05"], [100., 100.5])
    right = bars(left.index)
    sid, report = snapshot(repo, left, right, as_of="2024-01-05 21:00")
    issue = next(i for i in report.issues if i.code == "CROSS_SOURCE_CLOSE_MISMATCH")
    with pytest.raises(ValueError, match="document_sha256"):
        record_decision(repo, snapshot_id=sid, issue_fingerprint=issue.fingerprint, issue_code=issue.code,
            ticker="SPY", start_date=issue.session, end_date=issue.session, normalization={"kind": "issue_exception"},
            evidence={"uri": "https://issuer.test/review"}, reason="Unfrozen review link", decided_by="reviewer",
            reusable=True, config=Config(universe=["SPY"]))
    assert not repo.quality_decisions(sid)


def test_partial_yahoo_delivery_preserves_missing_ticker_for_quality_gate():
    frame = pd.concat({"SPY": bars(["2024-01-04", "2024-01-05"])}, axis=1)
    with patch("data.providers.yf.download", return_value=frame):
        result = YahooMarketDataProvider().fetch_bars(["SPY", "QQQ"], "2024-01-04", "2024-01-05")
    assert set(result) == {"SPY"}
