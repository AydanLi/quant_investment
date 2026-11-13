from __future__ import annotations

from abc import ABC, abstractmethod
import base64
from io import BytesIO, StringIO
import os
import math
import time
from typing import Mapping, Sequence
from zipfile import ZipFile

import numpy as np
import pandas as pd
import requests
import yfinance as yf

from data.models import CorporateAction, ProviderPayload, capture_evidence_value


_OHLCV_RENAME = {
    "open": "Open",
    "high": "High",
    "low": "Low",
    "close": "Close",
    "volume": "Volume",
}


def _safe_evidence(value: Mapping[str, object], *, secret: str | None = None) -> dict:
    """Keep response evidence while removing credentials before persistence."""
    redactions = set(value.get("redactions") or ())
    credential_fields = {"authorization", "cookie", "set-cookie", "token", "api_key", "apikey",
                         "password", "secret", "access_token"}

    def sanitize(item):
        if isinstance(item, str):
            if secret and secret in item:
                redactions.add("KNOWN_PROVIDER_TOKEN")
                return item.replace(secret, "[REDACTED]")
            return item
        if isinstance(item, Mapping):
            result = {}
            for key, child in item.items():
                if str(key).lower() in credential_fields:
                    # Preserve the field's presence, not its credential value.
                    sanitize(child)
                    redactions.add("CREDENTIAL_FIELDS")
                    result[f"[redacted_field:{key}]"] = "[REDACTED]"
                else:
                    result[sanitize(str(key))] = sanitize(child)
            return result
        if isinstance(item, (list, tuple)):
            return [sanitize(child) for child in item]
        return item

    result = sanitize(capture_evidence_value(value))
    result["redactions"] = sorted(redactions)
    return result


def _response_evidence(response, *, provider: str, operation: str, ticker: str | None = None,
                       secret: str | None = None, binary: bool = False) -> dict:
    """Capture bodies only; authenticated request headers never enter evidence."""
    text = getattr(response, "text", None)
    result = {"provider": provider, "operation": operation, "http_status": response.status_code,
              "representation": "HTTP_RESPONSE" if isinstance(text, str) else "DECODED_JSON",
              "body": text if isinstance(text, str) else None}
    if ticker is not None:
        result["ticker"] = ticker
    if binary:
        content = getattr(response, "content", None)
        if isinstance(content, bytes):
            if secret and secret.encode() in content:
                content = content.replace(secret.encode(), b"[REDACTED]")
                result["redactions"] = ["KNOWN_PROVIDER_TOKEN"]
            result.update(representation="HTTP_BINARY_RESPONSE", body_base64=base64.b64encode(content).decode("ascii"),
                          body_encoding="base64")
    return _safe_evidence(result, secret=secret)


class ProviderError(RuntimeError):
    def __init__(self, message: str, *, evidence: Mapping[str, object] | None = None) -> None:
        super().__init__(message)
        self.evidence = evidence


class ProviderRateLimitError(ProviderError):
    """Raised when a provider refuses a request because its quota is exhausted."""

    def __init__(self, provider: str, retry_after: str | None = None) -> None:
        self.provider = provider
        self.retry_after = retry_after
        suffix = f" Retry-After={retry_after}." if retry_after else ""
        super().__init__(
            f"{provider} rate limit reached; retry after the provider quota resets.{suffix}"
        )


def _inclusive_yahoo_end(end: str | None) -> str | None:
    return None if end is None else str((pd.Timestamp(end) + pd.Timedelta(days=1)).date())


def _yahoo_with_retries(operation, *, description: str):
    for attempt in range(3):
        try:
            result = operation()
            if result.empty:
                raise ProviderError(f"Yahoo {description} unavailable: empty history.")
            return result
        except Exception as exc:
            if type(exc).__name__ == "YFRateLimitError":
                raise ProviderRateLimitError("yahoo") from exc
            if attempt == 2:
                raise ProviderError(f"Yahoo {description} unavailable after 3 attempts: {exc}") from exc
            time.sleep(0.1 * (2 ** attempt))
    raise AssertionError("Retry loop must return or raise.")


def _closed_interval(frame: pd.DataFrame, start, end) -> pd.DataFrame:
    if frame.empty:
        return frame
    if start is not None:
        frame = frame.loc[frame.index >= pd.Timestamp(start).tz_localize(None).normalize()]
    if end is not None:
        frame = frame.loc[frame.index <= pd.Timestamp(end).tz_localize(None).normalize()]
    return frame


def _get_with_retries(session, url: str, *, reserve_request=None, **kwargs):
    """Retry temporary transport/5xx failures, counting every quota request."""
    for attempt in range(3):
        if reserve_request is not None:
            reserve_request()
        try:
            response = session.get(url, **kwargs)
        except (requests.Timeout, requests.ConnectionError) as exc:
            if attempt == 2:
                raise ProviderError(f"Data source transport failed after 3 attempts: {url}") from exc
        else:
            if response.status_code < 500 or attempt == 2:
                return response
        time.sleep(0.1 * (2 ** attempt))
    raise AssertionError("Retry loop must return or raise.")


class MarketDataProvider(ABC):
    name: str

    @abstractmethod
    def fetch_bars(
        self,
        tickers: Sequence[str],
        start: str | None,
        end: str | None,
    ) -> Mapping[str, pd.DataFrame]:
        raise NotImplementedError

    @abstractmethod
    def fetch_actions(
        self,
        tickers: Sequence[str],
        start: str | None,
        end: str | None,
    ) -> tuple[CorporateAction, ...]:
        raise NotImplementedError

    def fetch_metadata(
        self,
        tickers: Sequence[str],
    ) -> Mapping[str, Mapping[str, object]]:
        return {ticker: {} for ticker in tickers}

    def fetch(
        self,
        tickers: Sequence[str],
        start: str | None,
        end: str | None,
    ) -> ProviderPayload:
        return ProviderPayload(
            bars=self.fetch_bars(tickers, start, end),
            actions=self.fetch_actions(tickers, start, end),
            metadata=self.fetch_metadata(tickers),
            source=self.name,
        )


class YahooMarketDataProvider(MarketDataProvider):
    name = "yahoo"

    def __init__(self) -> None:
        self._received_evidence: dict = {}

    def fetch(self, tickers, start, end):  # noqa: ANN001
        self._received_evidence = {}
        try:
            payload = super().fetch(tickers, start, end)
        except ProviderError as exc:
            exc.evidence = {"provider": self.name, "received_results": self._received_evidence,
                            "failure_phase": (exc.evidence or {}).get("failure_phase", "FETCH"),
                            "failed_source_evidence": exc.evidence}
            raise
        return ProviderPayload(payload.bars, payload.actions, payload.metadata, payload.source,
                               ingestion_evidence=self._received_evidence)

    @staticmethod
    def _extract_ticker_frame(data: pd.DataFrame, ticker: str) -> pd.DataFrame:
        if data.empty:
            return pd.DataFrame()
        if isinstance(data.columns, pd.MultiIndex):
            first = data.columns.get_level_values(0)
            second = data.columns.get_level_values(1)
            if ticker in first:
                frame = data[ticker].copy()
            elif ticker in second:
                frame = data.xs(ticker, axis=1, level=1).copy()
            else:
                return pd.DataFrame()
        else:
            frame = data.copy()
        frame = frame.rename(columns=lambda value: str(value).title())
        columns = [name for name in ("Open", "High", "Low", "Close", "Volume") if name in frame]
        frame = frame[columns].dropna(how="all")
        if not frame.empty:
            frame.index = pd.DatetimeIndex(frame.index).tz_localize(None).normalize()
        return frame

    def fetch_bars(self, tickers, start, end):  # noqa: ANN001
        data = _yahoo_with_retries(lambda: yf.download(
            tickers=list(tickers),
            start=start,
            end=_inclusive_yahoo_end(end),
            auto_adjust=False,
            actions=False,
            progress=False,
            group_by="ticker",
            threads=True,
        ), description="bars")
        self._received_evidence["bars"] = capture_evidence_value(data)
        result = {
            ticker: _closed_interval(self._extract_ticker_frame(data, ticker), start, end)
            for ticker in tickers
        }
        return {ticker: frame for ticker, frame in result.items() if not frame.empty}

    def fetch_actions(self, tickers, start, end):  # noqa: ANN001
        actions: list[CorporateAction] = []
        for ticker in tickers:
            if ticker.startswith("^"):
                continue
            history = _yahoo_with_retries(lambda: yf.Ticker(ticker).history(
                start=start, end=_inclusive_yahoo_end(end), auto_adjust=False,
                actions=True, raise_errors=True,
            ), description=f"actions for {ticker}")
            captured = capture_evidence_value(history)
            self._received_evidence.setdefault("actions", {})[ticker] = captured
            history.index = pd.DatetimeIndex(history.index).tz_localize(None).normalize()
            history = _closed_interval(history, start, end)
            if not {"Dividends", "Stock Splits"}.issubset(history.columns):
                raise ProviderError(f"Yahoo actions unavailable for {ticker}: required event columns are missing.",
                                    evidence={"provider": self.name, "ticker": ticker,
                                              "failure_phase": "PARSE", "payload": captured})
            event_columns = [column for column in ("Dividends", "Stock Splits", "Capital Gains") if column in history]
            numeric = history[event_columns].apply(pd.to_numeric, errors="coerce")
            if not np.isfinite(numeric.to_numpy(dtype=float)).all() or (numeric < 0.).any().any():
                raise ProviderError(f"Yahoo action fields are invalid for {ticker}.", evidence={
                    "provider": self.name, "ticker": ticker, "failure_phase": "PARSE", "payload": captured})
            distributions = numeric["Dividends"].add(numeric.get("Capital Gains", 0.))
            for session, value in distributions.items():
                if pd.notna(value) and float(value) != 0.0:
                    actions.append(
                        CorporateAction(ticker, session, "dividend", cash_amount=float(value), source=self.name)
                    )
            for session, value in history.get("Stock Splits", pd.Series(dtype=float)).items():
                if pd.notna(value) and float(value) not in (0.0, 1.0):
                    actions.append(
                        CorporateAction(ticker, session, "split", split_factor=float(value), source=self.name)
                    )
        return tuple(action.normalized() for action in actions)


class TiingoMarketDataProvider(MarketDataProvider):
    name = "tiingo"
    base_url = "https://api.tiingo.com/tiingo/daily"
    bulk_metadata_url = (
        "https://apimedia.tiingo.com/docs/tiingo/daily/supported_tickers.zip"
    )

    def __init__(
        self,
        token: str | None = None,
        session: requests.Session | None = None,
        timeout_seconds: float = 30.0,
        hourly_request_limit: int = 50,
        use_bulk_metadata: bool = True,
    ) -> None:
        self.token = token or os.getenv("TIINGO_API_TOKEN")
        if not self.token:
            raise ProviderError("TIINGO_API_TOKEN is required for trusted market data.")
        self.session = session or requests.Session()
        self.timeout_seconds = timeout_seconds
        if hourly_request_limit <= 0:
            raise ValueError("hourly_request_limit must be positive.")
        self.hourly_request_limit = int(hourly_request_limit)
        self.use_bulk_metadata = bool(use_bulk_metadata)
        self._request_count = 0
        self._payload_cache: dict[tuple[str, str | None, str | None], list[dict]] = {}
        self._metadata_cache: dict[str, Mapping[str, object]] = {}
        self._catalog_cache: pd.DataFrame | None = None
        self._response_evidence: dict[tuple[str, str | None, str | None], dict] = {}

    @property
    def request_count(self) -> int:
        return self._request_count

    @property
    def remaining_request_budget(self) -> int:
        return max(self.hourly_request_limit - self._request_count, 0)

    def _get(self, url: str, **kwargs):  # noqa: ANN003, ANN201
        return _get_with_retries(self.session, url, reserve_request=self._reserve_request, **kwargs)

    def _reserve_request(self) -> None:
        if self.remaining_request_budget <= 0:
            raise ProviderRateLimitError(self.name, retry_after="next hourly reset")
        self._request_count += 1

    def fetch(self, tickers, start, end):  # noqa: ANN001
        unique_tickers = tuple(dict.fromkeys(str(ticker).upper() for ticker in tickers))
        required_requests = sum(
            (ticker, start, end) not in self._payload_cache
            for ticker in unique_tickers
        )
        if not self.use_bulk_metadata:
            required_requests += sum(
                ticker not in self._metadata_cache for ticker in unique_tickers
            )
        if required_requests > self.remaining_request_budget:
            raise ProviderRateLimitError(self.name, retry_after="next hourly reset")
        try:
            payload = super().fetch(unique_tickers, start, end)
        except ProviderError as exc:
            exc.evidence = _safe_evidence({**dict(exc.evidence or {}), "received_price_responses": [
                self._response_evidence[(ticker, start, end)] for ticker in unique_tickers
                if (ticker, start, end) in self._response_evidence]}, secret=self.token)
            raise
        return ProviderPayload(payload.bars, payload.actions, payload.metadata, payload.source,
            ingestion_evidence={"representation": "PROVIDER_RESPONSES", "prices": [
                self._response_evidence[(ticker, start, end)] for ticker in unique_tickers
                if (ticker, start, end) in self._response_evidence]})

    def _prices(self, ticker: str, start: str | None, end: str | None) -> list[dict]:
        key = (ticker, start, end)
        if key in self._payload_cache:
            return self._payload_cache[key]
        params = {"resampleFreq": "daily", "format": "json"}
        if start:
            params["startDate"] = start
        if end:
            params["endDate"] = end
        response = self._get(
            f"{self.base_url}/{ticker}/prices",
            params=params,
            headers={"Authorization": f"Token {self.token}"},
            timeout=self.timeout_seconds,
        )
        evidence = _response_evidence(response, provider=self.name, ticker=ticker,
                                      operation="prices", secret=self.token)
        self._response_evidence[key] = evidence
        if response.status_code == 429:
            error = ProviderRateLimitError(self.name, retry_after=response.headers.get("Retry-After"))
            error.evidence = evidence
            raise error
        if response.status_code != 200:
            raise ProviderError(f"Tiingo prices failed for {ticker}: HTTP {response.status_code}", evidence=evidence)
        try:
            payload = response.json()
        except ValueError as exc:
            raise ProviderError(f"Tiingo prices returned invalid JSON for {ticker}.",
                                evidence={**evidence, "failure_phase": "PARSE"}) from exc
        if not isinstance(payload, list):
            raise ProviderError(f"Tiingo returned an invalid price payload for {ticker}.",
                                evidence=_safe_evidence({**evidence, "failure_phase": "PARSE",
                                                         "payload": payload}, secret=self.token))
        evidence.update(_safe_evidence({**evidence, "payload": payload}, secret=self.token))
        self._payload_cache[key] = payload
        return payload

    def fetch_bars(self, tickers, start, end):  # noqa: ANN001
        result: dict[str, pd.DataFrame] = {}
        for ticker in tickers:
            payload = self._prices(ticker, start, end)
            if not payload:
                continue
            try:
                frame = pd.DataFrame(payload)
            except (ValueError, TypeError) as exc:
                raise ProviderError(f"Tiingo price rows are invalid for {ticker}.", evidence={
                    "provider": self.name, "ticker": ticker, "failure_phase": "PARSE",
                    "payload": capture_evidence_value(payload),
                    "response": self._response_evidence.get((ticker, start, end))}) from exc
            if "date" not in frame:
                raise ProviderError(f"Tiingo price dates are unavailable for {ticker}.", evidence={
                    "provider": self.name, "ticker": ticker, "failure_phase": "PARSE",
                    "payload": capture_evidence_value(payload)})
            try:
                frame["date"] = pd.to_datetime(frame["date"], utc=True).dt.tz_localize(None).dt.normalize()
            except (ValueError, TypeError, OverflowError) as exc:
                raise ProviderError(f"Tiingo price dates are invalid for {ticker}.", evidence={
                    "provider": self.name, "ticker": ticker, "failure_phase": "PARSE",
                    "payload": capture_evidence_value(payload)}) from exc
            frame = frame.set_index("date").sort_index().rename(columns=_OHLCV_RENAME)
            columns = [name for name in ("Open", "High", "Low", "Close", "Volume") if name in frame]
            result[ticker] = _closed_interval(frame[columns].apply(pd.to_numeric, errors="coerce"), start, end)
        return result

    def fetch_actions(self, tickers, start, end):  # noqa: ANN001
        actions: list[CorporateAction] = []
        for ticker in tickers:
            if ticker.startswith("^"):
                continue

            def failure_evidence(row):
                # The response contains the full history. Capture it only on
                # failure, rather than copying every historical row N times.
                return _safe_evidence({"provider": self.name, "ticker": ticker, "operation": "actions",
                            "failure_phase": "PARSE", "payload": capture_evidence_value([row]),
                            "response": self._response_evidence.get((ticker, start, end))}, secret=self.token)

            for row in self._prices(ticker, start, end):
                if not isinstance(row, Mapping) or any(row.get(field) is None for field in ("date", "divCash", "splitFactor")):
                    raise ProviderError(f"Tiingo action fields are unavailable for {ticker}.", evidence=failure_evidence(row))
                try:
                    session = pd.Timestamp(row["date"]).tz_localize(None).normalize()
                    dividend = float(row["divCash"])
                    split = float(row["splitFactor"])
                except (ValueError, TypeError, OverflowError) as exc:
                    raise ProviderError(f"Tiingo action fields are invalid for {ticker}.", evidence=failure_evidence(row)) from exc
                if (pd.isna(session) or not math.isfinite(dividend) or dividend < 0.
                        or not math.isfinite(split) or split <= 0.):
                    raise ProviderError(f"Tiingo action fields are invalid for {ticker}.", evidence=failure_evidence(row))
                if (start is not None and session < pd.Timestamp(start)) or (end is not None and session > pd.Timestamp(end)):
                    continue
                if dividend != 0.0:
                    actions.append(
                        CorporateAction(ticker, session, "dividend", cash_amount=dividend, source=self.name)
                    )
                if split != 1.0:
                    actions.append(
                        CorporateAction(ticker, session, "split", split_factor=split, source=self.name)
                    )
        return tuple(action.normalized() for action in actions)

    def fetch_metadata(self, tickers):  # noqa: ANN001
        if self.use_bulk_metadata:
            catalog = self._load_bulk_catalog()
            result: dict[str, Mapping[str, object]] = {}
            for raw_ticker in tickers:
                ticker = str(raw_ticker).upper()
                if ticker not in catalog.index:
                    raise ProviderError(
                        f"Tiingo bulk metadata has no entry for {ticker}."
                    )
                row = catalog.loc[ticker]
                if isinstance(row, pd.DataFrame):
                    row = row.iloc[-1]
                metadata = {
                    "ticker": ticker,
                    "exchangeCode": row.get("exchange"),
                    "assetType": row.get("assetType"),
                    "priceCurrency": row.get("priceCurrency"),
                    "startDate": row.get("startDate"),
                    "endDate": row.get("endDate"),
                    "metadataMode": "supported_tickers_bulk_catalog",
                }
                self._metadata_cache[ticker] = metadata
                result[ticker] = metadata
            return result

        result: dict[str, Mapping[str, object]] = {}
        for ticker in tickers:
            if ticker in self._metadata_cache:
                result[ticker] = self._metadata_cache[ticker]
                continue
            response = self._get(
                f"{self.base_url}/{ticker}",
                headers={"Authorization": f"Token {self.token}"},
                timeout=self.timeout_seconds,
            )
            evidence = _response_evidence(response, provider=self.name, ticker=ticker,
                                          operation="metadata", secret=self.token)
            if response.status_code == 429:
                error = ProviderRateLimitError(self.name, retry_after=response.headers.get("Retry-After"))
                error.evidence = evidence
                raise error
            if response.status_code != 200:
                raise ProviderError(f"Tiingo metadata failed for {ticker}: HTTP {response.status_code}", evidence=evidence)
            try:
                payload = response.json()
            except ValueError as exc:
                raise ProviderError(f"Tiingo metadata returned invalid JSON for {ticker}.",
                    evidence={**evidence, "failure_phase": "PARSE"}) from exc
            if not isinstance(payload, dict):
                raise ProviderError(f"Tiingo metadata returned an invalid object for {ticker}.", evidence=
                    _safe_evidence({**evidence, "failure_phase": "PARSE", "payload": payload}, secret=self.token))
            metadata = _safe_evidence({"payload": payload}, secret=self.token)["payload"]
            self._metadata_cache[ticker] = metadata
            result[ticker] = metadata
        return result

    def _load_bulk_catalog(self) -> pd.DataFrame:
        if self._catalog_cache is not None:
            return self._catalog_cache
        response = _get_with_retries(self.session,
            self.bulk_metadata_url,
            timeout=self.timeout_seconds,
        )
        evidence = _response_evidence(response, provider=self.name, operation="bulk_metadata",
                                      secret=self.token, binary=True)
        if response.status_code != 200:
            raise ProviderError(
                f"Tiingo bulk metadata failed: HTTP {response.status_code}", evidence=evidence
            )
        try:
            with ZipFile(BytesIO(response.content)) as archive:
                csv_names = [name for name in archive.namelist() if name.endswith(".csv")]
                if len(csv_names) != 1:
                    raise ValueError("expected one CSV")
                catalog = pd.read_csv(archive.open(csv_names[0]), dtype=str)
        except Exception as exc:
            raise ProviderError("Tiingo bulk metadata returned an invalid archive.",
                                evidence={**evidence, "failure_phase": "PARSE"}) from exc
        required = {
            "ticker",
            "exchange",
            "assetType",
            "priceCurrency",
            "startDate",
            "endDate",
        }
        if not required.issubset(catalog.columns):
            raise ProviderError("Tiingo bulk metadata is missing required fields.",
                                evidence={**evidence, "failure_phase": "PARSE"})
        catalog["ticker"] = catalog["ticker"].astype(str).str.upper()
        self._catalog_cache = catalog.set_index("ticker").sort_index()
        return self._catalog_cache


class CboeVixProvider:
    name = "cboe"
    history_url = "https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv"

    def __init__(self, session: requests.Session | None = None, timeout_seconds: float = 30.0) -> None:
        self.session = session or requests.Session()
        self.timeout_seconds = timeout_seconds

    def fetch(self, start: str | None = None, end: str | None = None) -> pd.DataFrame:
        response = _get_with_retries(self.session, self.history_url, timeout=self.timeout_seconds)
        evidence = _response_evidence(response, provider=self.name, operation="vix_history")
        if response.status_code != 200:
            raise ProviderError(f"CBOE VIX history failed: HTTP {response.status_code}", evidence=evidence)
        try:
            frame = pd.read_csv(StringIO(response.text))
            frame.columns = [str(column).strip().title() for column in frame.columns]
            date_column = "Date" if "Date" in frame else frame.columns[0]
            frame[date_column] = pd.to_datetime(frame[date_column])
            frame = frame.set_index(date_column).sort_index()
            frame = frame.rename(columns={"Vix Open": "Open", "Vix High": "High", "Vix Low": "Low", "Vix Close": "Close"})
            if start:
                frame = frame.loc[pd.Timestamp(start):]
            if end:
                frame = frame.loc[:pd.Timestamp(end)]
            frame["Volume"] = 0.0
            return frame[["Open", "High", "Low", "Close", "Volume"]]
        except (ValueError, TypeError, KeyError, IndexError, OverflowError) as exc:
            raise ProviderError("CBOE VIX history returned an invalid CSV.",
                                evidence={**evidence, "failure_phase": "PARSE"}) from exc


class FredVixProvider:
    """Close-only VIX validation feed redistributed by the Federal Reserve."""

    name = "fred_vixcls"
    csv_url = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=VIXCLS"

    def __init__(self, session: requests.Session | None = None, timeout_seconds: float = 30.0) -> None:
        self.session = session or requests.Session()
        self.timeout_seconds = timeout_seconds

    def fetch(self, start: str | None = None, end: str | None = None) -> pd.DataFrame:
        response = _get_with_retries(self.session, self.csv_url, timeout=self.timeout_seconds)
        evidence = _response_evidence(response, provider=self.name, operation="vix_history")
        if response.status_code != 200:
            raise ProviderError(f"FRED VIXCLS failed: HTTP {response.status_code}", evidence=evidence)
        try:
            frame = pd.read_csv(StringIO(response.text))
            date_column = "DATE" if "DATE" in frame else "observation_date"
            if date_column not in frame or "VIXCLS" not in frame:
                raise ValueError("Required VIXCLS CSV columns are missing.")
            frame[date_column] = pd.to_datetime(frame[date_column])
            values = pd.to_numeric(frame["VIXCLS"], errors="coerce")
            close = pd.Series(values.to_numpy(), index=frame[date_column]).dropna().sort_index()
            if start:
                close = close.loc[pd.Timestamp(start):]
            if end:
                close = close.loc[:pd.Timestamp(end)]
            result = pd.DataFrame(index=close.index)
            for column in ("Open", "High", "Low", "Close"):
                result[column] = close
            result["Volume"] = 0.0
            return result
        except (ValueError, TypeError, KeyError, IndexError, OverflowError) as exc:
            raise ProviderError("FRED VIXCLS returned an invalid CSV.",
                                evidence={**evidence, "failure_phase": "PARSE"}) from exc


class FredRiskFreeProvider:
    name = "fred_dgs3mo"
    csv_url = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=DGS3MO"

    def __init__(self, session: requests.Session | None = None, timeout_seconds: float = 30.0) -> None:
        self.session = session or requests.Session()
        self.timeout_seconds = timeout_seconds

    def fetch_daily_returns(self, start: str | None = None, end: str | None = None) -> pd.Series:
        response = _get_with_retries(self.session, self.csv_url, timeout=self.timeout_seconds)
        if response.status_code != 200:
            raise ProviderError(f"FRED DGS3MO failed: HTTP {response.status_code}")
        frame = pd.read_csv(StringIO(response.text))
        date_column = "DATE" if "DATE" in frame else "observation_date"
        if date_column not in frame or "DGS3MO" not in frame:
            raise ProviderError("FRED DGS3MO returned an invalid payload.")
        frame[date_column] = pd.to_datetime(frame[date_column])
        values = pd.to_numeric(frame["DGS3MO"], errors="coerce") / 100.0
        annual_yield = pd.Series(
            values.to_numpy(), index=frame[date_column], name="DGS3MO"
        ).sort_index().ffill()
        if start:
            annual_yield = annual_yield.loc[pd.Timestamp(start):]
        if end:
            annual_yield = annual_yield.loc[:pd.Timestamp(end)]
        return (1.0 + annual_yield).pow(1.0 / 252.0) - 1.0
