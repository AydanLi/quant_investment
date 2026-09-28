"""Read-only ETF discovery. Provider data is exploratory, never execution evidence."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from datetime import date, datetime, timezone
from math import isfinite
from pathlib import Path
from time import monotonic
from typing import Callable, Protocol
from urllib.parse import quote, urlparse


class DiscoveryError(RuntimeError):
    """The provider failed or could not establish the requested US ETF identity."""


@dataclass(frozen=True)
class ETFSearchResult:
    ticker: str
    name: str | None
    exchange: str


@dataclass(frozen=True)
class ETFProfile:
    ticker: str
    name: str | None
    exchange: str
    currency: str | None
    category: str | None
    issuer: str | None
    issuer_url: str | None
    description: str | None
    aum: float | None
    retrieved_at: datetime
    source: str = "Yahoo Finance / yfinance"
    inception_date: date | None = None
    expense_ratio: float | None = None
    aum_as_of: date | None = None
    source_url: str | None = None


@dataclass(frozen=True)
class ETFQuote:
    ticker: str
    price: float | None
    currency: str | None
    quoted_at: datetime | None
    retrieved_at: datetime
    source: str = "Yahoo Finance / yfinance"
    change_percent: float | None = None  # Provider percentage points, not a ratio.
    volume: int | None = None
    market_state: str | None = None
    source_url: str | None = None


class ETFDiscoveryProvider(Protocol):
    """A paid provider can replace Yahoo without changing dashboard behavior."""
    def search(self, query: str) -> tuple[ETFSearchResult, ...]: ...
    def get_profile(self, ticker: str) -> ETFProfile: ...
    def get_quote(self, ticker: str) -> ETFQuote: ...


US_EXCHANGES = frozenset({"NYQ", "NYE", "NYSE", "NMS", "NAS", "NCM", "NGM", "NASDAQ",
                          "PCX", "ASE", "BTS", "BATS", "NYSEARCA", "NYSEAMERICAN"})


def _text(value) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _number(value, *, nonnegative: bool = True) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if isfinite(number) and (not nonnegative or number >= 0) else None


def _evidence_date(value) -> date | None:
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None
    timestamp = _number(value)
    if timestamp is not None and timestamp > 0:
        try:
            return datetime.fromtimestamp(timestamp, timezone.utc).date()
        except (ValueError, OverflowError, OSError):
            return None
    return None


def _source_url(ticker: str) -> str:
    return f"https://finance.yahoo.com/quote/{quote(ticker.strip().upper(), safe='')}/"


def _us_etf(data: dict) -> bool:
    exchange = str(data.get("exchange", "")).upper().replace(" ", "")
    return str(data.get("quoteType", "")).upper() == "ETF" and exchange in US_EXCHANGES


class YFinanceETFProvider:
    def __init__(self, client=None, *, cache_dir: str | Path | None = None):
        if client is None:
            import yfinance
            client = yfinance
        self.client = client
        self.cache_dir = Path(cache_dir) if cache_dir is not None else Path(__file__).resolve().parents[1] / ".runtime" / "yfinance"
        self._cache_ready = False

    def _prepare_request(self) -> None:
        if self._cache_ready:
            return
        configure = getattr(self.client, "set_tz_cache_location", None)
        if configure is not None:
            # yfinance stores cookie and timezone SQLite files in this directory.
            # Delay the filesystem effect until the user requests provider data.
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            configure(str(self.cache_dir))
        self._cache_ready = True

    def search(self, query: str) -> tuple[ETFSearchResult, ...]:
        query = query.strip()
        if not query:
            return ()
        try:
            self._prepare_request()
            response = self.client.Search(query, max_results=30, news_count=0, lists_count=0,
                include_research=False, timeout=15, raise_errors=True)
            # Some upstream errors are returned as empty dictionaries: those are
            # not evidence that a valid search had zero matches.
            if not isinstance(response.response, dict) or not isinstance(response.response.get("quotes"), list):
                raise ValueError("Search response did not contain a quotes collection.")
            matches = {}
            for row in response.quotes:
                if _us_etf(row) and _text(row.get("symbol")):
                    ticker = row["symbol"].upper()
                    matches[ticker] = ETFSearchResult(ticker,
                        _text(row.get("longname")) or _text(row.get("shortname")), str(row["exchange"]))
            return tuple(matches.values())
        except Exception as exc:
            raise DiscoveryError(f"ETF search failed: {exc}") from exc

    def _info(self, ticker: str) -> dict:
        try:
            self._prepare_request()
            data = self.client.Ticker(ticker.strip().upper()).get_info()
        except Exception as exc:
            raise DiscoveryError(f"ETF lookup failed: {exc}") from exc
        if not isinstance(data, dict) or not data:
            raise DiscoveryError("ETF provider returned no profile data.")
        returned_symbol = _text(data.get("symbol"))
        if returned_symbol is None or returned_symbol.upper() != ticker.strip().upper():
            raise DiscoveryError("ETF provider returned a missing or mismatched symbol.")
        if not _us_etf(data):
            raise DiscoveryError("Provider did not identify this instrument as a US-listed ETF.")
        return data

    def get_profile(self, ticker: str) -> ETFProfile:
        data = self._info(ticker)
        website = _text(data.get("website"))
        if website and (urlparse(website).scheme not in {"http", "https"} or not urlparse(website).netloc):
            website = None
        return ETFProfile(ticker.strip().upper(), _text(data.get("longName")) or _text(data.get("shortName")),
            str(data["exchange"]), _text(data.get("currency")), _text(data.get("category")),
            _text(data.get("fundFamily")), website, _text(data.get("longBusinessSummary")),
            _number(data.get("totalAssets")), datetime.now(timezone.utc),
            inception_date=_evidence_date(data.get("fundInceptionDate")),
            expense_ratio=_number(data.get("annualReportExpenseRatio")),
            # Only an assets-specific date establishes AUM timing. Publication,
            # holdings and retrieval dates cannot stand in for this evidence.
            aum_as_of=_evidence_date(data.get("totalAssetsAsOfDate")), source_url=_source_url(ticker))

    def get_quote(self, ticker: str) -> ETFQuote:
        data = self._info(ticker)
        timestamp = _number(data.get("regularMarketTime"))
        quoted_at = None
        if timestamp is not None and timestamp > 0:
            try:
                quoted_at = datetime.fromtimestamp(timestamp, timezone.utc)
            except (ValueError, OverflowError, OSError):
                pass  # An invalid provider timestamp remains explicitly unknown.
        price = _number(data.get("regularMarketPrice"))
        volume = _number(data.get("regularMarketVolume"))
        return ETFQuote(ticker.strip().upper(), price if price and price > 0 else None,
            _text(data.get("currency")), quoted_at, datetime.now(timezone.utc),
            change_percent=_number(data.get("regularMarketChangePercent"), nonnegative=False),
            volume=int(volume) if volume is not None and volume.is_integer() else None,
            market_state=_text(data.get("marketState")), source_url=_source_url(ticker))


class CachedETFDiscovery:
    """Session-local bounded caches. Failed requests are never cached."""
    TTL = {"search": 15 * 60, "get_profile": 24 * 60 * 60, "get_quote": 60}

    def __init__(self, provider: ETFDiscoveryProvider, *, clock: Callable[[], float] = monotonic):
        self.provider = provider
        self.clock = clock
        self._cache = OrderedDict()

    def _request(self, operation: str, value: str, refresh: bool):
        key = (operation, value.strip().upper())
        cached = self._cache.get(key)
        if not refresh and cached is not None and self.clock() - cached[0] < self.TTL[operation]:
            self._cache.move_to_end(key)
            return cached[1]
        result = getattr(self.provider, operation)(value)
        self._cache[key] = (self.clock(), result)
        self._cache.move_to_end(key)
        while len(self._cache) > 128:
            self._cache.popitem(last=False)
        return result

    def search(self, query: str, *, refresh: bool = False) -> tuple[ETFSearchResult, ...]:
        return self._request("search", query, refresh)

    def get_profile(self, ticker: str, *, refresh: bool = False) -> ETFProfile:
        return self._request("get_profile", ticker, refresh)

    def get_quote(self, ticker: str, *, refresh: bool = False) -> ETFQuote:
        return self._request("get_quote", ticker, refresh)
