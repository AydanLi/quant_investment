"""Exploration keeps economic validation and cannot register a formal universe."""
from dataclasses import replace

import pandas as pd
import pytest
from sqlalchemy import func, select

from config.settings import Config
from data.features import FeatureEngineer
from data.models import CorporateAction, ProviderPayload
from data.providers import ProviderError
from data.universe_exploration import ExplorationDataLoader
from storage.db import create_all, create_db_engine
from storage.repositories.trusted_data import TrustedMarketDataRepository
from storage.schema import corporate_actions, raw_market_data, security_master, universe_versions


DATES = pd.to_datetime(["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05"])
AS_OF = pd.Timestamp("2024-01-05T21:00:00-05:00")


def bars(values=100., dates=DATES):
    close = pd.Series(values, index=dates, dtype=float)
    return pd.DataFrame({"Open": close, "High": close, "Low": close, "Close": close, "Volume": 1e6})


class Prices:
    def __init__(self, frames, *, name="tiingo", actions=(), failures=(), metadata=None):
        self.name = name
        self.frames = frames
        self.actions = actions
        self.failures = set(failures)
        self.metadata = metadata or {}
        self.calls = []

    def fetch(self, tickers, start, end):
        self.calls.append(tuple(tickers))
        if self.failures.intersection(tickers):
            raise ProviderError("Synthetic provider failure")
        return ProviderPayload(
            {ticker: self.frames[ticker].copy() for ticker in tickers if ticker in self.frames},
            tuple(action for action in self.actions if action.ticker in tickers),
            {ticker: self.metadata.get(ticker, {}) for ticker in tickers}, self.name)


class Vix:
    def __init__(self, *, name="cboe", fail=False):
        self.name, self.fail = name, fail
        self.calls = 0

    def fetch(self, start, end):
        self.calls += 1
        if self.fail:
            raise ProviderError("Synthetic VIX failure")
        return bars(15.)


@pytest.fixture
def repository():
    engine = create_db_engine("sqlite:///:memory:")
    create_all(engine)
    yield TrustedMarketDataRepository(engine=engine)
    engine.dispose()


def load(repository, primary=None, secondary=None, *, universe=None, declarations=None, vix=None):
    config = Config(universe=universe or ["SPY", "BIL"], start_date="2024-01-02", end_date="2024-01-05")
    data = {ticker: bars() for ticker in config.universe}
    primary = primary or Prices(data)
    secondary = secondary or Prices(data, name="yahoo")
    loader = ExplorationDataLoader(config, repository=repository, primary_provider=primary,
        secondary_provider=secondary, vix_provider=vix or Vix(),
        vix_validation_provider=Vix(name="fred_vixcls"), as_of=AS_OF)
    return loader.load(declarations=declarations)


def declaration(**changes):
    return {"issuer_url": "https://issuer.test/fund", "leveraged_or_inverse": False,
            "declared_by": "researcher", "declared_at": "2024-01-06T12:00:00Z",
            "status": "USER_DECLARED_UNVERIFIED", **changes}


def test_exploration_snapshot_is_scoped_and_does_not_write_formal_universe_or_market_tables(repository):
    result = load(repository)
    assert result.snapshot_id > 0 and len(result.snapshot_hash) == 64
    assert result.metadata["use_scope"] == "research_only"
    assert result.metadata["evidence_role"] == "EXPLORATORY_UNVERIFIED"
    source = repository.verified_snapshot_sources(result.snapshot_id)["primary"]
    for metadata in source.metadata.values():
        assert metadata["use_scope"] == "research_only"
        assert metadata["evidence_role"] == "EXPLORATORY_UNVERIFIED"
    assert not result.blocked_tickers
    assert "Adjusted Close" in result.frames["SPY"]
    assert result.frames["SPY"].attrs["corporate_actions"] == ()
    with repository.engine.connect() as connection:
        for table in (universe_versions, security_master, raw_market_data, corporate_actions):
            assert connection.scalar(select(func.count()).select_from(table)) == 0


def test_candidate_failure_does_not_discard_baseline_and_missing_secondary_is_warning(repository):
    primary = Prices({"SPY": bars(), "BIL": bars()}, failures={"NEW"})
    secondary = Prices({}, name="yahoo", failures={"SPY", "BIL", "NEW"})
    result = load(repository, primary, secondary, universe=["SPY", "BIL", "NEW"])
    assert {"SPY", "BIL", "^VIX"} <= result.frames.keys()
    assert "NEW" in result.blocked_tickers
    assert "SPY" not in result.blocked_tickers
    assert any(issue["code"] == "SECONDARY_BAR_MISSING" for issue in result.issues)
    assert all(len(call) == 1 for call in primary.calls)


@pytest.mark.parametrize("kind", ["negative", "nan", "ohlc", "duplicate", "gap", "action_date", "split_basis"])
def test_economic_errors_block_only_the_affected_ticker(repository, kind):
    bad = bars()
    actions = ()
    metadata = {}
    if kind == "negative":
        bad.iloc[1, bad.columns.get_loc("Open")] = -1.
    elif kind == "nan":
        bad.iloc[1, bad.columns.get_loc("Close")] = float("nan")
    elif kind == "ohlc":
        bad.iloc[1, bad.columns.get_loc("High")] = 1.
    elif kind == "duplicate":
        bad = pd.concat([bad, bad.iloc[[1]]])
    elif kind == "gap":
        bad = bad.drop(DATES[1])
    elif kind == "action_date":
        actions = (CorporateAction("BAD", pd.Timestamp("2024-01-06"), "dividend", cash_amount=1.),)
        # Expand bars to include the following Monday, making the event in-range.
        bad = pd.concat([bad, bars(dates=pd.to_datetime(["2024-01-08"]))])
    else:
        metadata = {"BAD": {"price_split_basis": "current_share_basis"}}
    primary = Prices({"SPY": bars(), "BIL": bars(), "BAD": bad}, actions=actions, metadata=metadata)
    result = load(repository, primary, universe=["SPY", "BIL", "BAD"], declarations={"BAD": declaration()})
    assert "BAD" in result.blocked_tickers and "BAD" not in result.frames
    assert "SPY" in result.frames
    repository.verified_snapshot_sources(result.snapshot_id)


def test_unexplained_extreme_is_blocked_even_when_no_secondary_is_available(repository):
    primary = Prices({"SPY": bars(), "BIL": bars(), "NEW": bars([100., 100., 60., 60.])})
    secondary = Prices({}, name="yahoo")
    result = load(repository, primary, secondary, universe=["SPY", "BIL", "NEW"], declarations={"NEW": declaration()})
    assert "UNCONFIRMED_EXTREME_RETURN" in result.blocked_tickers["NEW"]
    assert "SPY" in result.frames


def test_split_is_applied_once_and_unknown_dividend_payment_stays_unknown(repository):
    split = CorporateAction("SPY", DATES[2], "split", split_factor=2., source="tiingo")
    dividend = CorporateAction("SPY", DATES[3], "dividend", cash_amount=1., source="tiingo")
    primary = Prices({"SPY": bars([100., 100., 50., 49.]), "BIL": bars()}, actions=(split, dividend))
    secondary = Prices({}, name="yahoo")
    result = load(repository, primary, secondary)
    frame = result.frames["SPY"]
    assert frame["Close"].tolist() == [100., 100., 50., 49.]
    assert frame["Adjusted Close"].tolist() == [49., 49., 49., 49.]
    assert len(frame.attrs["corporate_actions"]) == 2
    assert frame.attrs["corporate_actions"][1].payment_date is None
    assert any(issue["code"] == "UNCONFIRMED_DIVIDEND_PAYMENT" for issue in result.issues)


def test_user_classification_is_required_is_scoped_and_changes_snapshot_identity(repository):
    data = {"SPY": bars(), "BIL": bars(), "NEW": bars()}
    primary = Prices(data)
    unknown = load(repository, primary, universe=list(data))
    assert "LEVERAGE_CLASSIFICATION_MISSING" in unknown.blocked_tickers["NEW"]
    accepted = load(repository, primary, universe=list(data), declarations={"NEW": declaration()})
    assert "NEW" not in accepted.blocked_tickers
    assert accepted.frames["NEW"].attrs["security_metadata"]["leveraged_or_inverse"] is False
    revised = load(repository, primary, universe=list(data), declarations={"NEW": declaration(issuer_url="https://issuer.test/revised")})
    assert accepted.snapshot_hash != unknown.snapshot_hash != revised.snapshot_hash
    assert accepted.snapshot_hash != revised.snapshot_hash
    leveraged = load(repository, primary, universe=list(data), declarations={"NEW": declaration(leveraged_or_inverse=True)})
    assert "LEVERAGED_OR_INVERSE" in leveraged.blocked_tickers["NEW"]


def test_late_inception_does_not_shorten_baseline_calendar_and_missing_vix_is_separate(repository):
    primary = Prices({"SPY": bars(), "BIL": bars(), "NEW": bars(dates=DATES[-2:])})
    result = load(repository, primary, universe=["SPY", "BIL", "NEW"], declarations={"NEW": declaration()})
    prices = FeatureEngineer(result.frames, Config(universe=["SPY", "BIL", "NEW"])).make_price_frame()
    assert prices.index.equals(DATES)
    assert prices["NEW"].iloc[:2].isna().all()
    missing = load(repository, primary, universe=["SPY", "BIL", "NEW"], declarations={"NEW": declaration()}, vix=Vix(fail=True))
    assert "^VIX" in missing.blocked_tickers
    assert "SPY" not in missing.blocked_tickers


@pytest.mark.parametrize("mutation", ["nan_date", "duplicate_action", "negative_distribution", "invalid_declaration"])
def test_invalid_evidence_is_preserved_as_a_block_without_breaking_snapshot_storage(repository, mutation):
    frame = bars()
    actions = ()
    declared = declaration()
    if mutation == "nan_date":
        frame.index = pd.DatetimeIndex([DATES[0], pd.NaT, DATES[2], DATES[3]])
    elif mutation == "duplicate_action":
        action = CorporateAction("NEW", DATES[1], "dividend", cash_amount=1.)
        actions = (action, action)
    elif mutation == "negative_distribution":
        actions = (CorporateAction("NEW", DATES[1], "dividend", cash_amount=-1.),)
    else:
        declared = declaration(issuer_url="", leveraged_or_inverse="false")
    result = load(repository, Prices({"SPY": bars(), "BIL": bars(), "NEW": frame}, actions=actions),
                  universe=["SPY", "BIL", "NEW"], declarations={"NEW": declared})
    assert "NEW" in result.blocked_tickers
    assert "SPY" in result.frames
    restored = repository.verified_snapshot_sources(result.snapshot_id)["primary"]
    assert any(issue["ticker"] == "NEW" and issue["exploration_blocking"] for issue in result.issues)
    if mutation != "invalid_declaration":
        assert len(restored.metadata["NEW"]["quarantined_evidence_hash"]) == 64


def test_declared_classification_does_not_override_a_current_share_price_basis(repository):
    primary = Prices({"SPY": bars(), "BIL": bars()}, name="yahoo")
    result = load(repository, primary)
    assert "PRIMARY_PRICE_BASIS_NOT_AS_TRADED" in result.blocked_tickers["SPY"]
    assert "SPY" not in result.frames


def test_secondary_structural_failure_does_not_make_valid_primary_prices_unusable(repository):
    invalid = bars()
    invalid.iloc[1, 0] = float("inf")
    result = load(repository, secondary=Prices({"SPY": invalid, "BIL": bars()}, name="yahoo"))
    assert "SPY" in result.frames
    finding = next(issue for issue in result.issues if issue["code"] == "INVALID_BAR_FIELD")
    assert finding["severity"] == "BLOCK"
    assert finding["context"]["role"] == "secondary"
    assert finding["exploration_blocking"] is False


def test_vix_non_nyse_holiday_publication_is_ignored_for_execution_calendar(repository):
    dates = pd.to_datetime(["2024-01-12"])
    primary = Prices({"SPY": bars(dates=dates), "BIL": bars(dates=dates)})
    secondary = Prices(primary.frames, name="yahoo")
    vix = Vix()
    vix.fetch = lambda *_: bars(15., dates=pd.to_datetime(["2024-01-12", "2024-01-15"]))
    validation = Vix(name="fred_vixcls")
    validation.fetch = lambda *_: bars(15., dates=dates)
    result = ExplorationDataLoader(Config(universe=["SPY", "BIL"], start_date="2024-01-12", end_date="2024-01-15"),
        repository=repository, primary_provider=primary, secondary_provider=secondary,
        vix_provider=vix, vix_validation_provider=validation,
        as_of=pd.Timestamp("2024-01-15T21:00:00-05:00")).load()
    assert "^VIX" not in result.blocked_tickers
    assert result.frames["^VIX"].index.equals(dates)


def test_exploration_use_is_detectable_on_snapshot_and_frame_metadata(repository):
    from data.usage import is_exploratory, require_execution_scope
    result = load(repository)
    payload = repository.verified_snapshot_sources(result.snapshot_id)["primary"]
    assert is_exploratory(payload.metadata) and is_exploratory(result.metadata)
    with pytest.raises(ValueError, match="research-only"):
        require_execution_scope(payload.metadata)
    with pytest.raises(ValueError, match="research-only"):
        require_execution_scope(result.frames["SPY"].attrs)



def test_payment_evidence_overlay_is_research_scoped_and_never_rewrites_prior_snapshot(repository, tmp_path):
    from data.payment_evidence import record_payment_evidence
    action = CorporateAction("SPY", DATES[1], "dividend", cash_amount=1., source="tiingo")
    provider = Prices({"SPY": bars(), "BIL": bars()}, actions=(action,))
    before = load(repository, provider)
    document = tmp_path / "issuer.txt"
    document.write_text("January 3 ex-date, January 4 payment.", encoding="utf-8")
    record_payment_evidence(repository, source_snapshot_id=before.snapshot_id, event_key=action.action_key,
        payment_date="2024-01-04", document_path=document, source_uri="https://issuer.test/dividend",
        recorded_by="researcher", published_at="2024-01-01T12:00:00Z")
    after = load(repository, provider)
    assert after.snapshot_id != before.snapshot_id
    assert after.snapshot_hash != before.snapshot_hash
    restored = repository.verified_snapshot_sources(after.snapshot_id)["primary"]
    assert restored.metadata["SPY"]["research_restatement"]["use_scope"] == "research_only"
    assert restored.metadata["SPY"]["evidence_role"] == "EXPLORATORY_UNVERIFIED"
    assert restored.actions[0].payment_date == pd.Timestamp("2024-01-04")
    assert repository.load_snapshot(before.snapshot_id).actions[0].payment_date is None


def test_unsorted_valid_publication_is_normalized_before_returns_are_computed(repository):
    frame = bars([100., 104., 108., 112.]).iloc[[3, 1, 0, 2]]
    result = load(repository, Prices({"SPY": frame, "BIL": bars()}))
    assert "SPY" not in result.blocked_tickers
    assert result.frames["SPY"].index.equals(DATES)


@pytest.mark.parametrize("failed_roles", [("secondary",), ("primary", "secondary")])
def test_empty_provider_roles_remain_part_of_immutable_snapshot_identity(repository, failed_roles):
    data = {"SPY": bars(), "BIL": bars()}
    primary = Prices(data, failures=data if "primary" in failed_roles else ())
    secondary = Prices(data, name="yahoo", failures=data if "secondary" in failed_roles else ())
    result = ExplorationDataLoader(Config(universe=["SPY", "BIL"], start_date="2024-01-02", end_date="2024-01-05"),
        repository=repository, primary_provider=primary, secondary_provider=secondary,
        vix_provider=Vix(fail="primary" in failed_roles),
        vix_validation_provider=Vix(name="fred_vixcls", fail="secondary" in failed_roles), as_of=AS_OF).load()
    restored = repository.verified_snapshot_sources(result.snapshot_id)
    assert "primary" in restored and "secondary" in restored
    for role in failed_roles:
        assert restored[role].bars == {}
    if "primary" not in failed_roles:
        assert "SPY" in result.frames
    else:
        assert result.frames == {}


@pytest.mark.parametrize("state,evidence_status,eligible", [
    ("approved", "VERIFIED", True), ("draft", "VERIFIED", False),
    ("approved", "USER_DECLARED_UNVERIFIED", False),
])
def test_approved_baseline_classification_is_reused_but_exploratory_origins_are_not(repository, state, evidence_status, eligible):
    evidence = {"ticker": "NEW", "status": evidence_status, "leveraged_or_inverse": False,
                "issuer_url": "https://issuer.test/new", "document_sha256": "a" * 64,
                "exchange": "NYSE", "reviewed_by": "reviewer", "reviewed_at": "2024-01-01T12:00:00Z"}
    with repository.engine.begin() as connection:
        connection.execute(universe_versions.insert().values(version="UV-BASELINE", effective_date="2024-01-01",
            seed_tickers_json=["SPY", "BIL", "NEW"], rules_json={}, status=state,
            classification_evidence_json={"NEW": evidence}))
    data = {"SPY": bars(), "BIL": bars(), "NEW": bars()}
    loader = ExplorationDataLoader(Config(universe=list(data), universe_version="SIM-TRIAL",
        start_date="2024-01-02", end_date="2024-01-05"), repository=repository,
        primary_provider=Prices(data), secondary_provider=Prices(data, name="yahoo"),
        vix_provider=Vix(), vix_validation_provider=Vix(name="fred_vixcls"), as_of=AS_OF,
        approved_universe_version="UV-BASELINE")
    result = loader.load(declarations={"NEW": declaration(leveraged_or_inverse=True)} if eligible else None)
    assert ("NEW" not in result.blocked_tickers) is eligible
    if eligible:
        metadata = result.frames["NEW"].attrs["security_metadata"]
        assert metadata["leveraged_or_inverse"] is False
        assert metadata["classification_source"] == "approved_issuer_evidence"
        assert metadata["classification_universe_version"] == "UV-BASELINE"
        assert metadata["status"] == "VERIFIED"
        assert "classification_declaration" not in metadata
        assert any(issue["code"] == "VERIFIED_CLASSIFICATION_RETAINED" for issue in result.issues)
    with repository.engine.connect() as connection:
        assert connection.scalar(select(universe_versions.c.classification_evidence_json)) == {"NEW": evidence}
