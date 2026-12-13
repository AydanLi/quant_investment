"""Economic data regressions; all documents and market inputs are offline fixtures."""
from dataclasses import dataclass

import pandas as pd
import pytest

from config.settings import Config
from data.adjustments import locally_adjust_ohlcv
from data.features import FeatureEngineer
from data.models import CorporateAction, ProviderPayload
from research.runtime import canonical_hash


def bars(values, dates=("2016-09-16", "2016-09-19", "2016-09-20")):
    close = pd.Series(values, index=pd.to_datetime(dates), dtype=float)
    return pd.DataFrame({"Open": close, "High": close, "Low": close,
                         "Close": close, "Volume": 1_000_000.})


@dataclass(frozen=True)
class DistributionFixture:
    ticker: str = "XLF"
    recipient_ticker: str = "XLRE"
    ex_date: pd.Timestamp = pd.Timestamp("2016-09-19")
    ratio: float = .5
    action_type: str = "security_distribution"
    status: str = "active"
    action_key: str = "issuer-event-fixture"
    revision_hash: str = "fixture-revision"

    def normalized(self):
        return self


def test_security_distribution_uses_ex_close_child_value_without_cash():
    raw = bars([100., 80., 81.])
    support = {"XLRE": bars([39., 40., 42.])}
    adjusted = locally_adjust_ohlcv(raw, [DistributionFixture()], support_prices=support)
    assert adjusted["Signal Total Return Close"].pct_change().iloc[1] == pytest.approx(0.)
    assert adjusted["Dividend"].iloc[1] == 0.
    pd.testing.assert_series_equal(adjusted["Close"], raw["Close"], check_freq=False)


def test_feature_prices_use_causal_series_before_legacy_adjusted_close():
    frame = bars([100., 80., 81.])
    frame["Adjusted Close"] = [80., 80., 81.]
    frame["Signal Total Return Close"] = [100., 100., 101.25]
    engineer = FeatureEngineer({"XLF": frame}, Config(universe=["XLF"], benchmark="XLF"))
    assert engineer.make_price_frame()["XLF"].tolist() == [100., 100., 101.25]


def test_support_security_is_excluded_from_signal_candidates():
    parent = bars([100., 80., 81.])
    parent["Adjusted Close"] = parent["Close"]
    child = bars([39., 40., 42.])
    child["Adjusted Close"] = child["Close"]
    child.attrs["security_metadata"] = {"data_role": "CORPORATE_ACTION_SUPPORT"}
    engineer = FeatureEngineer({"XLF": parent, "XLRE": child},
                              Config(universe=["XLF"], benchmark="XLF"))
    assert list(engineer.make_price_frame().columns) == ["XLF"]
    assert "XLRE" in engineer.make_raw_close_frame()


def raw_sources():
    primary_action = CorporateAction("XLF", "2016-09-19", "dividend", cash_amount=20., source="tiingo")
    secondary_action = CorporateAction("XLF", "2016-09-19", "split", split_factor=1.25, source="yahoo")
    return {
        "primary": ProviderPayload({"XLF": bars([100., 80., 81.]), "XLRE": bars([39., 40., 42.])},
            (primary_action,), {ticker: {"source": "tiingo", "price_split_basis": "as_traded",
                "dividend_split_basis": "as_traded"} for ticker in ("XLF", "XLRE")}, "tiingo"),
        "secondary": ProviderPayload({"XLF": bars([80., 80., 81.]), "XLRE": bars([39., 40., 42.])},
            (secondary_action,), {ticker: {"source": "yahoo", "price_split_basis": "current_share_basis",
                "dividend_split_basis": "current_share_basis"} for ticker in ("XLF", "XLRE")}, "yahoo"),
    }


def evidence_record(identifier, kind, event_id, terms, *, status="VERIFIED",
                    recorded_at="2016-09-01T12:00:00+00:00", published_at="2016-08-31T12:00:00+00:00"):
    material = {"kind": kind, "event_id": event_id, "terms_json": terms,
        "documents_json": [{"source_uri": "https://issuer.invalid/offline-fixture", "sha256": "a" * 64}],
        "status": status, "recorded_by": "offline-reviewer", "published_at": published_at, "supersedes_id": None}
    revision_hash = canonical_hash(material)
    return {**material, "id": identifier, "recorded_at": recorded_at, "revision_hash": revision_hash,
        "record_hash": canonical_hash({"revision_hash": revision_hash, "recorded_at": recorded_at})}


def evidence(sources, *, status="VERIFIED"):
    issuer = evidence_record(1, "SECURITY_DISTRIBUTION", "issuer-event-fixture", {
        "ticker": "XLF", "recipient_ticker": "XLRE", "ex_date": "2016-09-19", "ratio": .5,
        "delivery_date": "2016-09-22", "delivery_rule": "UNCONFIRMED"}, status=status)
    records = [issuer]
    for identifier, role in enumerate(("primary", "secondary"), start=2):
        action = sources[role].actions[0]
        records.append(evidence_record(identifier, "PRICE_BASIS", f"issuer-event-fixture:{role}", {
            "ticker": "XLF", "event_id": "issuer-event-fixture", "provider": sources[role].source,
            "role": role, "action_mapping": "security_distribution", "target_basis": "as_traded",
            "source_action_keys": [action.action_key], "source_action_revisions": {action.action_key: action.revision_hash},
            "operation": "identity" if role == "primary" else "multiply",
            "factor": 1. if role == "primary" else 1.25,
            "fields": [] if role == "primary" else ["Open", "High", "Low", "Close"],
            "start_date": "2016-09-16", "end_date": "2016-09-16"}))
    return records


def test_verified_view_removes_fake_cash_and_split_without_changing_raw_identity():
    from data.economic_view import build_economic_view
    from data.quality import raw_market_data_hash
    sources = raw_sources()
    before = raw_market_data_hash(sources["primary"], sources["secondary"])
    view = build_economic_view(sources, evidence(sources), known_at="2016-09-20T21:00:00-04:00")
    assert raw_market_data_hash(sources["primary"], sources["secondary"]) == before
    assert [action.action_type for action in view.primary.actions] == ["security_distribution"]
    assert [action.action_type for action in view.secondary.actions] == ["security_distribution"]
    assert view.primary.bars["XLF"].loc["2016-09-16", "Close"] == 100.
    assert sources["secondary"].bars["XLF"].loc["2016-09-16", "Close"] == 80.
    assert view.secondary.bars["XLF"].loc["2016-09-16", "Close"] == 100.
    frames = view.adjusted_frames(Config(universe=["XLF"], benchmark="XLF"))
    assert frames["XLF"]["Signal Total Return Close"].pct_change().iloc[1] == pytest.approx(0.)
    assert frames["XLF"]["Dividend"].sum() == 0.


def test_economic_qa_preserves_raw_counts_and_explains_only_verified_encoding():
    from data.economic_view import build_economic_view
    from data.quality import assess_economic_market_data_quality
    sources = raw_sources()
    config = Config(universe=["XLF"], benchmark="XLF")
    view = build_economic_view(sources, evidence(sources), known_at="2016-09-20T21:00:00-04:00")
    report = assess_economic_market_data_quality(view, required_tickers=["XLF", "XLRE"], config=config,
        as_of=pd.Timestamp("2016-09-20T21:00:00-04:00"))
    assert report.status.value == "WARNING" and not report.actionable
    assert report.economic_issue_summary["raw_block_count"] > 0
    assert report.economic_issue_summary["explained_block_count"] > 0
    assert report.economic_issue_summary["remaining_block_count"] == 0
    assert report.raw_data_hash == view.binding["raw_data_hash"]
    assert report.economic_evidence_hash == view.evidence_hash


@pytest.mark.parametrize("case", ["draft", "missing_basis", "changed_source", "missing_child"])
def test_incomplete_evidence_never_authorizes_the_distribution(case):
    from dataclasses import replace
    from data.economic_view import build_economic_view
    sources = raw_sources()
    records = evidence(sources, status="DRAFT" if case == "draft" else "VERIFIED")
    if case == "missing_basis":
        records.pop()
    if case == "changed_source":
        sources["primary"] = replace(sources["primary"], actions=(
            replace(sources["primary"].actions[0], cash_amount=21.),))
    if case == "missing_child":
        sources["primary"] = replace(sources["primary"], bars={"XLF": sources["primary"].bars["XLF"]})
    view = build_economic_view(sources, records, known_at="2016-09-20T21:00:00-04:00")
    assert not view.distributions
    assert view.issues


def test_future_child_quotes_do_not_change_past_signal_levels():
    from data.economic_view import build_economic_view
    sources = raw_sources()
    config = Config(universe=["XLF"], benchmark="XLF")
    first = build_economic_view(sources, evidence(sources), known_at="2016-09-20T21:00:00-04:00")
    first_signal = first.adjusted_frames(config)["XLF"]["Signal Total Return Close"]
    sources["primary"].bars["XLRE"].loc["2016-09-20", "Close"] = 999.
    changed = build_economic_view(sources, evidence(sources), known_at="2016-09-20T21:00:00-04:00")
    pd.testing.assert_series_equal(first_signal.loc[:"2016-09-19"],
        changed.adjusted_frames(config)["XLF"]["Signal Total Return Close"].loc[:"2016-09-19"])


def test_late_import_can_only_reconstruct_the_earlier_information_set():
    from data.economic_view import build_economic_view
    sources = raw_sources()
    records = evidence(sources)
    for record in records:
        record["recorded_at"] = "2026-09-30T12:00:00+00:00"
        record["record_hash"] = canonical_hash({"revision_hash": record["revision_hash"],
            "recorded_at": record["recorded_at"]})
    historical = build_economic_view(sources, records, known_at="2016-09-20T21:00:00-04:00")
    assert historical.distributions
    assert historical.binding["evidence_mode"] == "RESTATED_RESEARCH"
    prospective = build_economic_view(sources, records, known_at="2016-09-20T21:00:00-04:00", use="PROSPECTIVE")
    assert not prospective.distributions


def test_draft_can_request_child_quotes_without_approving_child_or_event():
    from data.economic_view import support_requirements_for_distribution
    sources = raw_sources()
    requirements = support_requirements_for_distribution(evidence(sources, status="DRAFT"),
        strategy_tickers=["XLF"], start="2011-01-01", end="2017-01-01")
    assert [item["ticker"] for item in requirements] == ["XLRE"]
    assert requirements[0]["data_role"] == "CORPORATE_ACTION_SUPPORT"


def repository():
    from storage.db import create_all, create_db_engine
    from storage.repositories.trusted_data import TrustedMarketDataRepository
    engine = create_db_engine("sqlite:///:memory:")
    create_all(engine)
    return TrustedMarketDataRepository(engine=engine)


def test_draft_loader_captures_support_but_preserves_raw_actions_and_hash():
    from dataclasses import replace
    from unittest.mock import Mock
    from data.trusted_loader import TrustedMarketDataLoader
    from data.quality import raw_market_data_hash
    repo = repository()
    sources = raw_sources()
    draft = evidence(sources, status="DRAFT")[0]
    repo.record_economic_evidence(kind=draft["kind"], event_id=draft["event_id"],
        terms=draft["terms_json"], documents=draft["documents_json"], recorded_by="offline-fixture")
    providers = []
    for role in ("primary", "secondary"):
        provider = Mock()
        provider.name = sources[role].source
        payload = replace(sources[role], bars={**sources[role].bars, "^VIX": bars([15., 16., 15.])})
        provider.fetch.return_value = payload
        providers.append(provider)
    config = Config(universe=["XLF"], benchmark="XLF", start_date="2016-09-16", end_date="2016-09-20")
    loader = TrustedMarketDataLoader(config, primary_provider=providers[0], secondary_provider=providers[1],
        repository=repo, as_of=pd.Timestamp.now(tz="UTC"))
    loader.load(require_actionable=False)
    assert "XLRE" in providers[0].fetch.call_args.args[0]
    assert config.universe == ["XLF"]
    assert not loader.economic_view.distributions
    assert any(issue.code == "SECURITY_DISTRIBUTION_EVIDENCE_PENDING" for issue in loader.quality_report.issues)
    stored = repo.verified_snapshot_sources(loader.dataset_snapshot_id)
    assert [action.action_type for action in stored["primary"].actions] == ["dividend"]
    assert stored["primary"].actions[0].cash_amount == 20.
    assert loader.quality_report.raw_data_hash == raw_market_data_hash(stored["primary"], stored["secondary"])
    assert repo.load_economic_view_binding(loader.dataset_snapshot_id)["evidence_records"][0]["status"] == "DRAFT"


def test_non_cash_supplier_alias_cannot_receive_cash_payment_evidence(tmp_path):
    from data.payment_evidence import record_payment_evidence
    from data.quality import assess_market_data_quality
    sources = raw_sources()
    repo = repository()
    config = Config(universe=["XLF"], benchmark="XLF")
    report = assess_market_data_quality(sources["primary"], sources["secondary"],
        required_tickers=["XLF", "XLRE"], config=config,
        as_of=pd.Timestamp("2016-09-20T21:00:00-04:00"))
    sid = repo.create_snapshot(report, as_of="2016-09-20T21:00:00-04:00", start_date="2016-09-16",
        end_date="2016-09-20", bars=sources["primary"].bars, actions=sources["primary"].actions,
        source_by_ticker={ticker: "tiingo" for ticker in sources["primary"].bars},
        secondary_payload=sources["secondary"], primary_metadata=sources["primary"].metadata)
    document = tmp_path / "issuer-not-cash.txt"
    document.write_text("Offline securities distribution fixture.", encoding="utf-8")
    with pytest.raises(ValueError, match="non-cash"):
        record_payment_evidence(repo, source_snapshot_id=sid, event_key=sources["primary"].actions[0].action_key,
            payment_date="2016-09-22", document_path=document,
            source_uri="https://issuer.invalid/offline", recorded_by="offline-reviewer")


def test_restated_input_contract_is_research_only_even_without_price_metadata():
    from data.usage import require_execution_scope
    with pytest.raises(ValueError, match="research-only"):
        require_execution_scope({"input_contract_json": {"purpose": "RESTATED_RESEARCH"}})


def test_cash_substitution_is_delivered_only_to_its_declared_account():
    from data.economic_view import build_economic_view
    sources = raw_sources()
    records = evidence(sources)
    records.append(evidence_record(4, "SECURITY_CASH_SUBSTITUTION", "cash-fact-fixture", {
        "action_key": "issuer-event-fixture", "recipient_ticker": "XLRE", "quantity": .125,
        "cash_amount": 5., "payment_date": "2016-09-22", "source": "account-statement-fixture",
        "account_ref": "account-A"}))
    generic = build_economic_view(sources, records, known_at="2016-09-23T21:00:00-04:00")
    other = build_economic_view(sources, records, known_at="2016-09-23T21:00:00-04:00", account_ref="account-B")
    matching = build_economic_view(sources, records, known_at="2016-09-23T21:00:00-04:00", account_ref="account-A")
    assert not generic.cash_substitutions
    assert not other.cash_substitutions
    assert len(matching.cash_substitutions) == 1
    assert matching.cash_substitutions[0].cash_amount == 5.
    assert generic.binding == matching.binding


def test_record_time_tampering_cannot_turn_a_late_import_into_forward_evidence():
    from data.economic_view import build_economic_view
    sources = raw_sources()
    records = evidence(sources)
    records[0]["recorded_at"] = "2016-08-01T12:00:00+00:00"
    with pytest.raises(ValueError, match="receipt time"):
        build_economic_view(sources, records, known_at="2016-09-20T21:00:00-04:00", use="PROSPECTIVE")


def bound_repository(sources, records):
    from unittest.mock import Mock
    from data.economic_view import build_economic_view
    view = build_economic_view(sources, records, known_at="2016-09-20T21:00:00-04:00")
    repo = Mock()
    repo.verified_snapshot_sources.return_value = sources
    repo.load_economic_view_binding.return_value = view.binding
    repo.list_economic_evidence.return_value = records
    return repo


@pytest.mark.parametrize("status,published_at", [
    ("REVOKED", None), ("DRAFT", None), ("VERIFIED", "2016-09-21T12:00:00+00:00")])
def test_forward_use_blocks_later_revision_without_rewriting_historical_view(status, published_at):
    from data.economic_view import load_economic_view
    sources = raw_sources()
    records = evidence(sources)
    repo = bound_repository(sources, records)
    replacement = evidence_record(4, "SECURITY_DISTRIBUTION", records[0]["event_id"],
        records[0]["terms_json"], status=status, recorded_at="2016-09-21T12:00:00+00:00",
        published_at=published_at)
    repo.list_economic_evidence.return_value = [*records, replacement]
    historical = load_economic_view(repo, 1, known_at="2016-09-22T21:00:00-04:00")
    assert len(historical.distributions) == 1
    with pytest.raises(ValueError, match="revision|replaced|revoked"):
        load_economic_view(repo, 1, known_at="2016-09-22T21:00:00-04:00", use="PROSPECTIVE")


def test_explicit_earlier_clock_requires_a_separate_reassessment():
    from data.economic_view import load_economic_view
    sources = raw_sources()
    repo = bound_repository(sources, evidence(sources))
    with pytest.raises(ValueError, match="earlier|reassessment"):
        load_economic_view(repo, 1, known_at="2016-09-19T21:00:00-04:00")


def test_execution_cannot_load_unresolved_economic_diagnostics():
    from data.economic_view import load_economic_view
    sources = raw_sources()
    repo = bound_repository(sources, evidence(sources, status="DRAFT"))
    with pytest.raises(ValueError, match="unresolved"):
        load_economic_view(repo, 1, use="LOCAL_REPLAY", require_actionable=False)


def test_support_security_qa_cannot_be_omitted_by_the_calling_universe():
    from dataclasses import replace
    from data.economic_view import build_economic_view
    from data.quality import assess_economic_market_data_quality
    sources = raw_sources()
    records = evidence(sources)
    sources["secondary"] = replace(sources["secondary"], bars={"XLF": sources["secondary"].bars["XLF"]})
    view = build_economic_view(sources, records, known_at="2016-09-20T21:00:00-04:00")
    report = assess_economic_market_data_quality(view, required_tickers=["XLF"],
        config=Config(universe=["XLF"], benchmark="XLF"), as_of=pd.Timestamp("2016-09-20T21:00:00-04:00"))
    assert not report.actionable
    assert any(issue.ticker == "XLRE" and issue.severity.value == "BLOCK" for issue in report.issues)


def test_received_unpublished_revocation_does_not_fall_back_to_old_verified_record():
    from data.economic_view import select_economic_evidence
    sources = raw_sources()
    records = evidence(sources)
    revoked = evidence_record(4, "SECURITY_DISTRIBUTION", records[0]["event_id"],
        records[0]["terms_json"], status="REVOKED", published_at=None,
        recorded_at="2016-09-21T12:00:00+00:00")
    selected = select_economic_evidence([*records, revoked],
        known_at="2016-09-22T21:00:00-04:00", use="PROSPECTIVE")
    assert [item["id"] for item in selected if item["kind"] == "SECURITY_DISTRIBUTION"] == [4]


def test_unchanged_forward_binding_is_valid_after_receipt_and_publication():
    from data.economic_view import load_economic_view
    sources = raw_sources()
    repo = bound_repository(sources, evidence(sources))
    view = load_economic_view(repo, 1, use="PROSPECTIVE", known_at="2016-09-22T21:00:00-04:00")
    assert len(view.distributions) == 1
    assert repo.verified_snapshot_sources.call_args.kwargs["require_actionable"]


def test_restated_input_contract_remains_research_only_with_unchanged_evidence():
    from data.economic_view import load_economic_view
    from data.usage import is_research_only
    sources = raw_sources()
    repo = bound_repository(sources, evidence(sources))
    repo.snapshot_contract.return_value = {"purpose": "RESTATED_RESEARCH"}
    historical = load_economic_view(repo, 1)
    assert is_research_only(historical.primary.metadata)
    with pytest.raises(ValueError, match="research-only|Restated"):
        load_economic_view(repo, 1, use="PROSPECTIVE", known_at="2016-09-22T21:00:00-04:00")


def test_prospective_default_clock_does_not_hide_a_received_revocation():
    from data.economic_view import load_economic_view
    sources = raw_sources()
    records = evidence(sources)
    repo = bound_repository(sources, records)
    revoked = evidence_record(4, "SECURITY_DISTRIBUTION", records[0]["event_id"],
        records[0]["terms_json"], status="REVOKED", published_at=None,
        recorded_at="2016-09-21T12:00:00+00:00")
    repo.list_economic_evidence.return_value = [*records, revoked]
    with pytest.raises(ValueError, match="revoked|replaced"):
        load_economic_view(repo, 1, use="PROSPECTIVE")

