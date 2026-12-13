"""Observable data-boundary regressions for the third repair round."""
from dataclasses import replace
from datetime import datetime, timezone
import json
from unittest.mock import Mock

import pandas as pd
import pytest
from sqlalchemy import func, select

from config.settings import Config
from data.models import CorporateAction, ProviderPayload
from data.providers import ProviderError, TiingoMarketDataProvider
from data.trusted_loader import TrustedMarketDataLoader
from storage.db import create_all, create_db_engine
from storage.repositories.trusted_data import TrustedMarketDataRepository
from storage.schema import dataset_snapshots


def bars():
    index = pd.DatetimeIndex(["2024-01-04", "2024-01-05"])
    return pd.DataFrame({"Open": 100., "High": 101., "Low": 99.,
                         "Close": 100., "Volume": 1e6}, index=index)


def repository():
    engine = create_db_engine("sqlite:///:memory:")
    create_all(engine)
    return TrustedMarketDataRepository(engine=engine)


@pytest.mark.parametrize("fields", [
    {}, {"divCash": 0.}, {"splitFactor": 1.},
    {"divCash": None, "splitFactor": 1.},
    {"divCash": 0., "splitFactor": None},
    {"divCash": 0., "splitFactor": 0.},
    {"divCash": float("nan"), "splitFactor": 1.},
    {"divCash": 0., "splitFactor": float("inf")},
])
def test_tiingo_unknown_actions_are_not_confirmed_empty(fields):
    provider = TiingoMarketDataProvider(token="offline-fixture")
    provider._prices = lambda *args: [{"date": "2024-01-05", **fields}]
    with pytest.raises(ProviderError) as error:
        provider.fetch_actions(["SPY"], "2024-01-04", "2024-01-05")
    assert error.value.evidence["provider"] == "tiingo"
    assert error.value.evidence["ticker"] == "SPY"
    assert error.value.evidence["payload"][0]["date"] == "2024-01-05"
    json.dumps(error.value.evidence, allow_nan=False)


def test_tiingo_explicit_no_action_remains_valid():
    provider = TiingoMarketDataProvider(token="offline-fixture")
    provider._prices = lambda *args: [{"date": "2024-01-05", "divCash": 0., "splitFactor": 1.}]
    assert provider.fetch_actions(["SPY"], "2024-01-04", "2024-01-05") == ()


@pytest.mark.parametrize("invalid_kind", ["duplicate", "nat_action", "nan_price"])
def test_invalid_input_is_quarantined_without_creating_fake_snapshot(invalid_kind):
    repo = repository()
    records = []
    repo.record_ingestion_attempt = lambda **record: records.append(record) or len(records)
    frame = bars()
    actions = ()
    if invalid_kind == "duplicate":
        frame = pd.concat([frame, frame.iloc[-1:]])
    elif invalid_kind == "nat_action":
        actions = (CorporateAction("SPY", pd.NaT, "dividend", cash_amount=1.),)
    else:
        frame.loc[frame.index[-1], "Open"] = float("nan")
    payload = ProviderPayload({"SPY": frame, "^VIX": bars()}, actions,
                              {"SPY": {"price_split_basis": "as_traded"}}, "primary")
    primary = Mock(name="primary")
    primary.name = "primary"
    primary.fetch.return_value = payload
    secondary = Mock(name="secondary")
    secondary.name = "secondary"
    secondary.fetch.return_value = replace(payload, source="secondary")
    loader = TrustedMarketDataLoader(Config(universe=["SPY"]), primary_provider=primary,
        secondary_provider=secondary, repository=repo, as_of=pd.Timestamp("2024-01-05T21:00:00-05:00"))
    loader.load(require_actionable=False)
    assert loader.quality_report.status.value == "BLOCKED"
    assert loader.dataset_snapshot_id is None
    assert loader.ingestion_attempt_id == 1
    assert records[0]["outcome"] == "QUARANTINED"
    assert records[0]["diagnostic"]["quality_report"]["status"] == "BLOCKED"
    assert records[0]["sources"]["primary"]["capture"]
    json.dumps(records[0], default=str, allow_nan=False)
    with repo.engine.connect() as connection:
        assert connection.execute(select(func.count()).select_from(dataset_snapshots)).scalar_one() == 0


def test_provider_failure_is_durable_evidence_not_an_empty_snapshot():
    repo = repository()
    records = []
    repo.record_ingestion_attempt = lambda **record: records.append(record) or len(records)
    primary = Mock(name="primary")
    primary.name = "primary"
    primary.fetch.side_effect = ProviderError("Transport unavailable")
    secondary = Mock(name="secondary")
    secondary.name = "secondary"
    loader = TrustedMarketDataLoader(Config(universe=["SPY"]), primary_provider=primary,
        secondary_provider=secondary, repository=repo, as_of=pd.Timestamp("2024-01-05T21:00:00-05:00"))
    with pytest.raises(ProviderError):
        loader.load(require_actionable=False)
    assert loader.ingestion_attempt_id == 1
    assert loader.dataset_snapshot_id is None
    assert records[0]["outcome"] == "FETCH_FAILED"
    assert records[0]["diagnostic"]["error_type"] == "ProviderError"
    with repo.engine.connect() as connection:
        assert connection.execute(select(func.count()).select_from(dataset_snapshots)).scalar_one() == 0


def test_input_contract_binds_economics_but_not_database_location():
    from data.quality import build_input_contract, input_contract_hash
    initial = Config(universe=["SPY"], universe_version="UV-LOCAL")
    contract = build_input_contract(initial)
    moved = build_input_contract(replace(initial, db_url="sqlite:///elsewhere.db"))
    changed = build_input_contract(replace(initial, top_n=2))
    assert input_contract_hash(contract) == input_contract_hash(moved)
    assert input_contract_hash(contract) != input_contract_hash(changed)
    assert contract["universe"]["members"] == ["SPY"]
    assert "db_url" not in contract["configuration"]
    assert contract["version"] == "snapshot_input_contract_v1"


def test_quality_identity_changes_with_input_contract_without_changing_raw_hash():
    from data.quality import assess_market_data_quality, build_input_contract
    payload = ProviderPayload({"SPY": bars()}, (), {}, "primary")
    secondary = replace(payload, source="secondary")
    config = Config(universe=["SPY"])
    first = assess_market_data_quality(payload, secondary, required_tickers=["SPY"], config=config,
        as_of=pd.Timestamp("2024-01-05T21:00:00-05:00"), input_contract=build_input_contract(config))
    changed = replace(config, top_n=2)
    second = assess_market_data_quality(payload, secondary, required_tickers=["SPY"], config=changed,
        as_of=pd.Timestamp("2024-01-05T21:00:00-05:00"), input_contract=build_input_contract(changed))
    assert first.raw_data_hash == second.raw_data_hash
    assert first.content_hash != second.content_hash
    assert first.input_contract_hash != second.input_contract_hash
    from data.models import DATA_QUALITY_MODEL_VERSION
    assert first.quality_model_version == DATA_QUALITY_MODEL_VERSION
    assert first.raw_hash_model == "canonical_daily_v2"


def test_shared_decision_summary_keeps_rejection_in_unresolved():
    from data.models import DataQualityDisposition
    from data.quality import summarize_quality_decisions
    from tests.test_data_adjudication import _report, _decision
    report = _report()
    rejected = replace(_decision(report), disposition=DataQualityDisposition.REJECTED, normalization={})
    summary = summarize_quality_decisions(report, [rejected], source_snapshot_id=1)
    assert summary == {"blocked": 1, "accepted_exception": 0, "rejected": 1,
                       "unreviewed": 0, "unresolved": 1}


def test_issuer_payment_kind_survives_current_cutoff_and_local_scope(tmp_path):
    from data.payment_evidence import record_payment_evidence, resolve_payment_evidence, require_payment_scope
    from tests.test_round2_data import snapshot
    repo = repository()
    frame = bars()
    action = CorporateAction("SPY", "2024-01-05", "dividend", cash_amount=1.)
    sid, _ = snapshot(repo, frame, frame, (action,), as_of="2024-01-05 21:00")
    document = tmp_path / "issuer.txt"
    document.write_text("Issuer payment on January 8.", encoding="utf-8")
    record_payment_evidence(repo, source_snapshot_id=sid, event_key=action.action_key,
        payment_date="2024-01-08", document_path=document, source_uri="https://issuer.test/dividend",
        recorded_by="reviewer", published_at="2024-01-03T21:00:00Z")
    resolved = resolve_payment_evidence(repo, repo.load_snapshot(sid), known_at=datetime.now(timezone.utc))
    trace = resolved.metadata["SPY"]["payment_evidence"][0]
    assert trace["kind"] == "ISSUER_SCHEDULE"
    assert trace["allowed_uses"] == ["HISTORICAL_RESEARCH", "LOCAL_REPLAY"]
    require_payment_scope(resolved, use="LOCAL_REPLAY")
    with pytest.raises(ValueError, match="issuer|ISSUER|actual|broker"):
        require_payment_scope(resolved, use="BROKER_ACCOUNT")


def test_build_cli_reads_actual_draft_universe_members(monkeypatch):
    import sys
    from types import SimpleNamespace
    import scripts.build_trusted_snapshot as command
    captured = []

    class Governance:
        def __init__(self, **kwargs):
            pass

        def config_for_universe(self, version, *, base_config=None, require_approved=True):
            assert version == "UV-NEW"
            assert require_approved is False
            return replace(base_config or Config(), universe=["SPY", "NEWETF"],
                           universe_version=version, universe_effective_date="2027-01-01")

    class Loader:
        def __init__(self, config, **kwargs):
            captured.append(config)
            self.dataset_snapshot_id = 42
            self.ingestion_attempt_id = 12
            self.universe_version_recorded = True
            self.primary_provider = SimpleNamespace(request_count=0, hourly_request_limit=50)
            self.quality_report = SimpleNamespace(status=SimpleNamespace(value="TRUSTED"),
                actionable=True, latest_session="2024-01-05", stale_sessions=0, issues=())

        def load(self, **kwargs):
            return {ticker: bars() for ticker in captured[-1].universe}

    monkeypatch.setenv("TIINGO_API_TOKEN", "offline-fixture")
    monkeypatch.setattr(command, "GovernanceRepository", Governance, raising=False)
    monkeypatch.setattr(command, "TrustedMarketDataRepository", Mock())
    monkeypatch.setattr(command, "require_migrated_schema", lambda engine: None)
    monkeypatch.setattr(command, "probe_vix", Mock(return_value=Mock(
        feeds={"cboe": Mock(), "fred_vixcls": Mock()}, report={"status": "HISTORY_ONLY"})))
    monkeypatch.setattr(command, "TrustedMarketDataLoader", Loader)
    monkeypatch.setattr(sys, "argv", ["build_trusted_snapshot", "--universe-version", "UV-NEW",
                                      "--start", "2024-01-04", "--end", "2024-01-05"])
    with pytest.raises(SystemExit) as result:
        command.main()
    assert result.value.code == 0
    assert captured[0].universe == ["SPY", "NEWETF"]


def test_legacy_unbound_requalification_creates_new_identity():
    from data.quality import assess_market_data_quality
    from scripts.requalify_snapshot import requalify_snapshot
    repo = repository()
    config = Config(universe=["SPY"], start_date="2024-01-04", end_date="2024-01-05")
    payload = ProviderPayload({"SPY": bars(), "^VIX": bars()}, (), {}, "primary")
    secondary = replace(payload, source="secondary")
    report = assess_market_data_quality(payload, secondary, required_tickers=["SPY", "^VIX"],
        config=config, as_of=pd.Timestamp("2024-01-05T21:00:00-05:00"))
    old_id = repo.create_snapshot(report, as_of="2024-01-05T21:00:00-05:00", start_date=config.start_date,
        end_date=config.end_date, bars=payload.bars, actions=(),
        source_by_ticker={"SPY": "primary", "^VIX": "primary"}, secondary_payload=secondary)
    new_id, result = requalify_snapshot(repo, old_id, config=config)
    assert new_id != old_id
    assert repo.snapshot_contract(old_id) is None
    contract = repo.snapshot_contract(new_id)
    assert contract["purpose"] == "LEGACY_UNBOUND_REASSESSMENT"
    assert contract["lineage"]["source_snapshot_id"] == old_id
    assert result.raw_data_hash == report.raw_data_hash


def test_materialize_rejects_changed_source_economics():
    from data.quality import assess_market_data_quality, build_input_contract
    from data.models import DataQualityDisposition
    from scripts.materialize_adjudicated_snapshot import materialize_adjudicated_snapshot
    from scripts.record_data_quality_decision import record_decision
    repo = repository()
    config = Config(universe=["SPY"], start_date="2024-01-04", end_date="2024-01-05")
    primary_frame = bars()
    secondary_frame = bars()
    secondary_frame.loc[secondary_frame.index[-1], ["Open", "High", "Low", "Close"]] *= .99
    payload = ProviderPayload({"SPY": primary_frame}, (), {}, "primary")
    secondary = ProviderPayload({"SPY": secondary_frame}, (), {}, "secondary")
    report = assess_market_data_quality(payload, secondary, required_tickers=["SPY"], config=config,
        as_of=pd.Timestamp("2024-01-05T21:00:00-05:00"), input_contract=build_input_contract(config))
    sid = repo.create_snapshot(report, as_of="2024-01-05T21:00:00-05:00", start_date=config.start_date,
        end_date=config.end_date, bars=payload.bars, actions=(), source_by_ticker={"SPY": "primary"},
        secondary_payload=secondary, input_contract=build_input_contract(config))
    issue = next(item for item in report.issues if item.code == "CROSS_SOURCE_CLOSE_MISMATCH")
    record_decision(repo, snapshot_id=sid, issue_fingerprint=issue.fingerprint, issue_code=issue.code,
        ticker="SPY", start_date=issue.session, end_date=issue.session, normalization={},
        evidence={"uri": "https://issuer.test/review"}, reason="Keep this discrepancy blocked", decided_by="reviewer",
        disposition=DataQualityDisposition.REJECTED)
    with pytest.raises(ValueError, match="contract|configuration|economic"):
        materialize_adjudicated_snapshot(repo, sid, config=replace(config, top_n=2))


def test_new_draft_member_without_verified_classification_remains_blocked():
    repo = repository()
    payload = ProviderPayload({"SPY": bars(), "NEWETF": bars(), "^VIX": bars()}, (), {}, "primary")
    primary = Mock()
    primary.name = "primary"
    primary.fetch.return_value = payload
    secondary = Mock()
    secondary.name = "secondary"
    secondary.fetch.return_value = replace(payload, source="secondary")
    loader = TrustedMarketDataLoader(Config(universe=["SPY", "NEWETF"], universe_version="UV-NEW"),
        primary_provider=primary, secondary_provider=secondary, repository=repo,
        as_of=pd.Timestamp("2024-01-05T21:00:00-05:00"))
    loader.load(require_actionable=False)
    assert not loader.quality_report.actionable
    assert "UNVERIFIED_SECURITY_CLASSIFICATION" in {issue.code for issue in loader.quality_report.issues}


def test_quarantine_roundtrip_keeps_duplicate_and_nat_evidence():
    repo = repository()
    from data.models import capture_provider_payload
    from data.quality import build_input_contract
    frame = pd.concat([bars(), bars().iloc[-1:]])
    payload = ProviderPayload({"SPY": frame}, (CorporateAction("SPY", pd.NaT, "dividend", cash_amount=1.),), {}, "primary")
    captured = capture_provider_payload(payload)
    identifier = repo.record_ingestion_attempt(attempt_key="roundtrip-offline", recorded_at=datetime.now(timezone.utc),
        requested_config=build_input_contract(Config(universe=["SPY"])),
        sources={"primary": {"provider": "primary", "capture": captured}}, outcome="QUARANTINED",
        diagnostic={"error_code": "INVALID_ORIGINAL_INPUT"})
    restored = repo.load_ingestion_attempt(identifier)["sources"]["primary"]["capture"]
    assert restored == captured
    assert len(restored["bars"]["SPY"]["rows"]) == 3
    assert restored["bars"]["SPY"]["index"][1] == restored["bars"]["SPY"]["index"][2]
    assert restored["actions"][0]["ex_date"] == {"type": "NaT"}


def test_source_http_parse_failure_keeps_safe_original_response():
    response = Mock(status_code=200, text="{invalid json}")
    response.json.side_effect = ValueError("not JSON")
    session = Mock()
    session.get.return_value = response
    provider = TiingoMarketDataProvider(token="offline-fixture", session=session)
    with pytest.raises(ProviderError) as result:
        provider.fetch_bars(["SPY"], "2024-01-04", "2024-01-05")
    assert result.value.evidence["body"] == "{invalid json}"
    assert result.value.evidence["failure_phase"] == "PARSE"
    assert "offline-fixture" not in json.dumps(result.value.evidence)


def test_exploration_keeps_rejected_candidate_rows_in_linked_ingestion_evidence():
    from tests.test_universe_exploration import Prices, bars as exploration_bars, declaration, load
    repo = repository()
    valid = exploration_bars()
    duplicate = pd.concat([valid, valid.iloc[-1:]])
    result = load(repo, Prices({"SPY": valid, "BIL": valid, "BAD": duplicate}),
                  universe=["SPY", "BIL", "BAD"], declarations={"BAD": declaration()})
    with repo.engine.connect() as connection:
        record = connection.execute(select(dataset_snapshots).where(dataset_snapshots.c.id == result.snapshot_id)).mappings().one()
    assert record["ingestion_attempt_id"] is not None
    evidence = repo.load_ingestion_attempt(record["ingestion_attempt_id"])
    captured = evidence["sources"]["primary"]["capture"]["symbols"]["BAD"]
    assert len(captured["bars"]["BAD"]["rows"]) == len(duplicate)
    assert captured["bars"]["BAD"]["index"][-1] == captured["bars"]["BAD"]["index"][-2]
    assert repo.snapshot_contract(result.snapshot_id)["purpose"] == "EXPLORATORY_UNIVERSE"
    assert "BAD" in result.blocked_tickers and "SPY" in result.frames


def test_vix_fetch_failure_keeps_already_received_security_rows():
    repo = repository()
    primary = Mock()
    primary.name = "tiingo"
    primary.fetch.return_value = ProviderPayload({"SPY": bars()}, (), {}, "tiingo")
    vix = Mock()
    vix.name = "cboe"
    vix.fetch.side_effect = ProviderError("Synthetic VIX failure")
    secondary = Mock()
    secondary.name = "secondary"
    loader = TrustedMarketDataLoader(Config(universe=["SPY"]), repository=repo,
        primary_provider=primary, secondary_provider=secondary, vix_provider=vix,
        as_of=pd.Timestamp("2024-01-05T21:00:00-05:00"))
    with pytest.raises(ProviderError):
        loader.load(require_actionable=False)
    captured = repo.load_ingestion_attempt(loader.ingestion_attempt_id)["sources"]["primary"]["capture"]
    assert len(captured["received_payload"]["bars"]["SPY"]["rows"]) == 2
    assert loader.dataset_snapshot_id is None


@pytest.mark.parametrize("field", ["Dividends", "Stock Splits", "Capital Gains"])
def test_yahoo_unknown_action_values_are_not_confirmed_empty(monkeypatch, field):
    import data.providers as providers
    frame = bars()
    frame["Dividends"] = 0.
    frame["Stock Splits"] = 0.
    frame["Capital Gains"] = 0.
    frame.loc[frame.index[-1], field] = float("nan")
    ticker = Mock()
    ticker.history.return_value = frame
    monkeypatch.setattr(providers.yf, "Ticker", lambda symbol: ticker)
    with pytest.raises(ProviderError) as result:
        providers.YahooMarketDataProvider().fetch_actions(["SPY"], "2024-01-04", "2024-01-05")
    assert len(result.value.evidence["payload"]["rows"]) == len(frame)


def test_legacy_unknown_payment_kind_cannot_overlay_cash_dates(tmp_path):
    from data.payment_evidence import record_payment_evidence, resolve_payment_evidence
    from storage.schema import payment_evidence
    from tests.test_round2_data import snapshot
    repo = repository()
    action = CorporateAction("SPY", "2024-01-05", "dividend", cash_amount=1.)
    sid, _ = snapshot(repo, bars(), bars(), (action,), as_of="2024-01-05 21:00")
    document = tmp_path / "issuer.txt"
    document.write_text("Historical unknown provider", encoding="utf-8")
    identifier = record_payment_evidence(repo, source_snapshot_id=sid, event_key=action.action_key,
        payment_date="2024-01-08", document_path=document, source_uri="https://issuer.test/dividend",
        recorded_by="reviewer", published_at="2024-01-03T21:00:00Z")
    with repo.engine.begin() as connection:
        evidence = connection.execute(select(payment_evidence.c.evidence_json).where(
            payment_evidence.c.id == identifier)).scalar_one()
        evidence.pop("kind")
        evidence.pop("knowledge_role")
        connection.execute(payment_evidence.update().where(payment_evidence.c.id == identifier)
                           .values(evidence_json=evidence))
    resolved = resolve_payment_evidence(repo, repo.load_snapshot(sid), known_at=datetime.now(timezone.utc))
    assert resolved.actions[0].payment_date is None
    assert resolved.metadata["SPY"]["payment_evidence"][0]["kind"] == "UNKNOWN"


@pytest.mark.parametrize("loader_kind", ["formal", "exploration"])
def test_injected_persistent_repository_requires_migration(tmp_path, loader_kind):
    from data.universe_exploration import ExplorationDataLoader
    engine = create_db_engine(f"sqlite:///{(tmp_path / 'unversioned.db').as_posix()}")
    create_all(engine)
    repo = TrustedMarketDataRepository(engine=engine)
    primary = Mock()
    primary.name = "primary"
    with pytest.raises(RuntimeError, match="alembic upgrade head"):
        loader_type = TrustedMarketDataLoader if loader_kind == "formal" else ExplorationDataLoader
        loader_type(Config(universe=["SPY"]), repository=repo, primary_provider=primary)
    primary.fetch.assert_not_called()


def _fixture_price_response():
    row = {"date": "2024-01-05", "open": 100., "high": 101., "low": 99., "close": 100.,
           "volume": 1e6, "divCash": 0., "splitFactor": 1.}
    response = Mock(status_code=200, text=json.dumps([row]))
    response.json.return_value = [row]
    return response


def _persist_provider_failure(primary, *, vix=None):
    repo = repository()
    secondary = Mock()
    secondary.name = "unused"
    loader = TrustedMarketDataLoader(Config(universe=["SPY"], start_date="2024-01-04", end_date="2024-01-05"),
        repository=repo, primary_provider=primary, secondary_provider=secondary, vix_provider=vix,
        as_of=pd.Timestamp("2024-01-05T21:00:00-05:00"))
    with pytest.raises(ProviderError):
        loader.load(require_actionable=False)
    assert loader.dataset_snapshot_id is None
    return repo.load_ingestion_attempt(loader.ingestion_attempt_id)


@pytest.mark.parametrize("bulk", [True, False])
def test_metadata_parse_failure_persists_original_and_received_prices(bulk):
    import base64
    marker = "FAILED-METADATA-ORIGINAL"
    bad = Mock(status_code=200, text=marker, content=marker.encode())
    bad.json.side_effect = ValueError("offline bad JSON")
    session = Mock()
    session.get.side_effect = [_fixture_price_response(), bad]
    provider = TiingoMarketDataProvider(token="offline-fixture", session=session, use_bulk_metadata=bulk)
    record = _persist_provider_failure(provider)
    capture = record["sources"]["primary"]["capture"]
    assert record["outcome"] == "PARSE_FAILED"
    assert capture["failure_phase"] == "PARSE"
    if bulk:
        assert base64.b64decode(capture["body_base64"]) == marker.encode()
    else:
        assert capture["body"] == marker
    assert capture["received_price_responses"][0]["payload"][0]["close"] == 100.


@pytest.mark.parametrize("provider_kind", ["cboe", "fred"])
def test_vix_bad_response_is_durable_parse_evidence(provider_kind):
    from data.providers import CboeVixProvider, FredVixProvider
    marker = "FAILED-VIX-ORIGINAL"
    body = ("DATE,OPEN,HIGH,LOW,CLOSE\n" + marker + ",1,1,1,1\n" if provider_kind == "cboe"
            else "observation_date,VIXCLS\n" + marker + ",1\n")
    response = Mock(status_code=200, text=body)
    session = Mock()
    session.get.return_value = response
    vix = (CboeVixProvider if provider_kind == "cboe" else FredVixProvider)(session=session)
    primary = Mock()
    primary.name = "tiingo"
    primary.fetch.return_value = ProviderPayload({"SPY": bars()}, (), {}, "tiingo")
    record = _persist_provider_failure(primary, vix=vix)
    capture = record["sources"]["primary"]["capture"]
    assert record["outcome"] == "PARSE_FAILED"
    assert capture["failed_source_evidence"]["body"] == body
    assert capture["failed_source_evidence"]["failure_phase"] == "PARSE"
    assert len(capture["received_payload"]["bars"]["SPY"]["rows"]) == 2


@pytest.mark.parametrize("encoding", ["opaque", "json", "binary"])
def test_reflected_provider_token_is_redacted_before_durable_capture(encoding):
    import base64
    secret = "offline-reflection-fixture"
    marker = "FAILED-SAFE-ORIGINAL"
    body = marker + " Authorization: Token " + secret
    session = Mock()
    if encoding == "json":
        response = Mock(status_code=200, text=body)
        response.json.return_value = {"error": body, "token": secret}
        session.get.return_value = response
    elif encoding == "binary":
        response = Mock(status_code=200, text=body, content=body.encode())
        session.get.side_effect = [_fixture_price_response(), response]
    else:
        response = Mock(status_code=400, text=body)
        session.get.return_value = response
    provider = TiingoMarketDataProvider(token=secret, session=session)
    record = _persist_provider_failure(provider)
    capture = record["sources"]["primary"]["capture"]
    text = json.dumps(capture)
    assert secret not in text
    if encoding == "binary":
        decoded = base64.b64decode(capture["body_base64"]).decode()
        assert secret not in decoded and marker in decoded
    else:
        assert marker in text
    assert "KNOWN_PROVIDER_TOKEN" in capture["redactions"]


def test_yahoo_action_parse_phase_survives_fetch_wrapper(monkeypatch):
    import data.providers as providers
    history = bars()
    history["Dividends"] = [0., float("nan")]
    history["Stock Splits"] = 0.
    ticker = Mock()
    ticker.history.return_value = history
    monkeypatch.setattr(providers.yf, "download", lambda **kwargs: bars())
    monkeypatch.setattr(providers.yf, "Ticker", lambda symbol: ticker)
    record = _persist_provider_failure(providers.YahooMarketDataProvider())
    capture = record["sources"]["primary"]["capture"]
    assert record["outcome"] == "PARSE_FAILED"
    assert capture["failure_phase"] == "PARSE"
    assert len(capture["received_results"]["actions"]["SPY"]["rows"]) == 2


def _cached_tiingo_action_history(size, *, final_fields=None):
    import data.providers as providers

    payload = [{"date": str(day.date()), "open": 100., "high": 101., "low": 99., "close": 100.,
                "volume": 1e6, "divCash": .25 if index % 63 == 0 else 0.,
                "splitFactor": 2. if index == size // 2 else 1.}
               for index, day in enumerate(pd.bdate_range("2024-01-02", periods=size))]
    if final_fields is not None:
        payload[-1].update(final_fields)
    session = Mock()
    session.get.side_effect = AssertionError("Cached parsing must not issue network requests.")
    provider = TiingoMarketDataProvider(token="offline-action-fixture", session=session)
    key = ("SPY", None, None)
    provider._payload_cache[key] = payload
    provider._response_evidence[key] = providers._safe_evidence({"provider": "tiingo", "ticker": "SPY",
        "operation": "prices", "http_status": 200, "representation": "HTTP_RESPONSE",
        "body": json.dumps(payload), "payload": payload}, secret=provider.token)
    return provider, payload


@pytest.mark.parametrize("size", [100, 200, 400])
def test_tiingo_valid_cached_actions_do_not_recopy_full_response_per_row(monkeypatch, size):
    import data.providers as providers

    provider, payload = _cached_tiingo_action_history(size)
    safe_evidence = Mock(wraps=providers._safe_evidence)
    monkeypatch.setattr(providers, "_safe_evidence", safe_evidence)

    actions = provider.fetch_actions(["SPY"], None, None)

    assert sum(action.action_type == "dividend" for action in actions) == sum(bool(row["divCash"]) for row in payload)
    assert sum(action.action_type == "split" for action in actions) == 1
    assert safe_evidence.call_count == 0
    provider.session.get.assert_not_called()


@pytest.mark.parametrize("bad_fields,message", [
    ({"divCash": None}, "unavailable"),
    ({"splitFactor": "invalid-split"}, "invalid"),
    ({"divCash": float("nan")}, "invalid"),
])
def test_tiingo_late_invalid_action_keeps_one_complete_redacted_error_capture(monkeypatch, bad_fields, message):
    import data.providers as providers

    fields = {**bad_fields, "note": "Returned offline-action-fixture", "token": "offline-action-fixture"}
    provider, payload = _cached_tiingo_action_history(400, final_fields=fields)
    response_before = json.dumps(provider._response_evidence[("SPY", None, None)], sort_keys=True)
    safe_evidence = Mock(wraps=providers._safe_evidence)
    monkeypatch.setattr(providers, "_safe_evidence", safe_evidence)

    with pytest.raises(ProviderError, match=message) as error:
        provider.fetch_actions(["SPY"], None, None)

    capture = error.value.evidence
    assert capture["operation"] == "actions" and capture["failure_phase"] == "PARSE"
    assert capture["payload"][0]["date"] == payload[-1]["date"]
    assert capture["response"]["payload"][0]["date"] == payload[0]["date"]
    assert len(capture["response"]["payload"]) == 400
    assert capture["response"]["body"] == json.loads(response_before)["body"]
    assert provider.token not in json.dumps(capture, allow_nan=False)
    assert "KNOWN_PROVIDER_TOKEN" in capture["redactions"]
    assert safe_evidence.call_count == 1
    assert json.dumps(provider._response_evidence[("SPY", None, None)], sort_keys=True) == response_before
    provider.session.get.assert_not_called()
