from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from services.etf_discovery import CachedETFDiscovery, DiscoveryError, YFinanceETFProvider


class YahooStub:
    def __init__(self, info=None, quotes=None):
        self.info = info or {"quoteType": "ETF", "exchange": "PCX", "symbol": "SPY"}
        self.quotes = [] if quotes is None else quotes
        self.calls = 0

    def Search(self, *args, **kwargs):
        self.calls += 1
        return SimpleNamespace(response={"quotes": self.quotes}, quotes=self.quotes)

    def Ticker(self, ticker):
        self.calls += 1
        return SimpleNamespace(get_info=lambda: self.info)


def test_search_filters_to_us_etfs_and_distinguishes_empty_from_failure():
    yahoo = YahooStub(quotes=[
        {"symbol": "SPY", "quoteType": "ETF", "exchange": "PCX", "shortname": "SPDR"},
        {"symbol": "AAPL", "quoteType": "EQUITY", "exchange": "NMS"},
        {"symbol": "VUSA.L", "quoteType": "ETF", "exchange": "LSE"},
    ])
    provider = YFinanceETFProvider(yahoo)
    assert [item.ticker for item in provider.search("index")] == ["SPY"]
    yahoo.quotes = []
    assert provider.search("nothing") == ()
    yahoo.Search = lambda *a, **k: (_ for _ in ()).throw(ConnectionError("offline"))
    with pytest.raises(DiscoveryError, match="offline"):
        provider.search("index")


def test_profile_aum_never_uses_market_cap_and_quote_time_is_not_download_time():
    yahoo = YahooStub({"symbol": "SPY", "quoteType": "ETF", "exchange": "PCX",
        "marketCap": 999, "regularMarketPrice": 100, "regularMarketTime": None})
    provider = YFinanceETFProvider(yahoo)
    assert provider.get_profile("spy").aum is None
    quote = provider.get_quote("SPY")
    assert quote.price == 100 and quote.quoted_at is None
    assert quote.retrieved_at.tzinfo is not None
    yahoo.info.update(totalAssets=123, regularMarketTime=1_700_000_000)
    assert provider.get_profile("SPY").aum == 123
    assert provider.get_quote("SPY").quoted_at == datetime.fromtimestamp(1_700_000_000, timezone.utc)


def test_cache_ttl_manual_refresh_and_failed_request_not_cached():
    yahoo = YahooStub()
    now = [0.0]
    service = CachedETFDiscovery(YFinanceETFProvider(yahoo), clock=lambda: now[0])
    service.search("spy")
    service.search("spy")
    assert yahoo.calls == 1
    now[0] = 901
    service.search("spy")
    assert yahoo.calls == 2
    service.search("spy", refresh=True)
    assert yahoo.calls == 3
    service.get_profile("SPY")
    now[0] += 61
    service.get_profile("SPY")
    assert yahoo.calls == 4
    service.get_quote("SPY")
    now[0] += 61
    service.get_quote("SPY")
    assert yahoo.calls == 6
    now[0] += 86400
    service.get_profile("SPY")
    assert yahoo.calls == 7


def test_missing_or_non_us_etf_profile_is_not_accepted():
    yahoo = YahooStub({"symbol": "VUSA.L", "quoteType": "ETF", "exchange": "LSE"})
    with pytest.raises(DiscoveryError, match="US-listed ETF"):
        YFinanceETFProvider(yahoo).get_profile("VUSA.L")
    yahoo.info = {}
    with pytest.raises(DiscoveryError):
        YFinanceETFProvider(yahoo).get_profile("SPY")


def test_invalid_response_is_an_error_and_failed_refresh_keeps_last_good_cache():
    yahoo = YahooStub()
    service = CachedETFDiscovery(YFinanceETFProvider(yahoo))
    assert service.search("spy") == ()
    yahoo.Search = lambda *a, **k: SimpleNamespace(response={}, quotes=[])
    with pytest.raises(DiscoveryError):
        service.search("spy", refresh=True)
    assert service.search("spy") == ()
    with pytest.raises(DiscoveryError):
        service.search("new")
    yahoo.Search = lambda *a, **k: SimpleNamespace(response={"quotes": []}, quotes=[])
    assert service.search("new") == ()


def test_yahoo_cache_directory_is_configured_only_on_first_actual_request(tmp_path):
    yahoo = YahooStub()
    configured = []
    yahoo.set_tz_cache_location = configured.append
    cache = tmp_path / "discovery-cache"
    provider = YFinanceETFProvider(yahoo, cache_dir=cache)
    assert not cache.exists() and configured == []
    provider.search("SPY")
    assert cache.is_dir() and configured == [str(cache)]
    provider.get_profile("SPY")
    assert configured == [str(cache)]


@pytest.mark.parametrize("operation", ["get_profile", "get_quote"])
@pytest.mark.parametrize("returned_symbol", [None, "QQQ"])
def test_provider_profile_and_quote_require_matching_symbol(operation, returned_symbol):
    info = {"quoteType": "ETF", "exchange": "PCX", "regularMarketPrice": 50}
    if returned_symbol is not None:
        info["symbol"] = returned_symbol
    provider = YFinanceETFProvider(YahooStub(info))
    with pytest.raises(DiscoveryError, match="symbol"):
        getattr(provider, operation)("SPY")


def test_optional_fund_fields_preserve_units_and_missing_evidence_dates():
    info = {"symbol": "SPY", "quoteType": "ETF", "exchange": "PCX", "netExpenseRatio": .1,
        "marketCap": 999, "regularMarketPrice": 50}
    provider = YFinanceETFProvider(YahooStub(info))
    profile = provider.get_profile("SPY")
    assert profile.inception_date is None and profile.expense_ratio is None
    assert profile.aum is None and profile.aum_as_of is None
    assert profile.source_url == "https://finance.yahoo.com/quote/SPY/"
    quote = provider.get_quote("SPY")
    assert quote.change_percent is None and quote.volume is None and quote.market_state is None
    info.update(annualReportExpenseRatio=.001, fundInceptionDate=728317440,
        totalAssets=1000000, totalAssetsAsOfDate="2026-09-25", regularMarketChangePercent=-1.25,
        regularMarketVolume=1234, marketState="CLOSED")
    profile = provider.get_profile("SPY")
    assert profile.expense_ratio == .001
    assert str(profile.inception_date) == "1993-01-29"
    assert str(profile.aum_as_of) == "2026-09-25"
    quote = provider.get_quote("SPY")
    assert quote.change_percent == -1.25 and quote.volume == 1234 and quote.market_state == "CLOSED"
    assert quote.source_url == profile.source_url
