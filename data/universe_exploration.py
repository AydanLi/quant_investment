"""Isolated research datasets; exploration never grants data or universe approval."""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
import hashlib
import json
from typing import Mapping
from urllib.parse import urlparse
from uuid import uuid4

import numpy as np
import pandas as pd

from config.settings import Config
from config.universe import INITIAL_SECURITY_CLASSIFICATION
from data.adjustments import locally_adjust_ohlcv
from data.calendar import NyseCalendar
from data.models import (DataQualityIssue, DataQualityStatus, ProviderPayload, QualitySeverity,
                         capture_provider_payload, capture_evidence_value)
from data.payment_evidence import resolve_payment_evidence
from data.providers import (CboeVixProvider, FredVixProvider, ProviderError,
                            TiingoMarketDataProvider, YahooMarketDataProvider)
from data.quality import (_quality_snapshot_hash, _validate_raw_payload,
                          assess_market_data_quality, dataset_content_hash, build_input_contract,
                          validate_snapshot_storage_payload)
from data.usage import EXPLORATORY_PURPOSE
from storage.db import require_migrated_schema
from storage.repositories.trusted_data import TrustedMarketDataRepository
from storage.repositories.governance import GovernanceRepository


_SCOPE = {"use_scope": "research_only", "evidence_role": "EXPLORATORY_UNVERIFIED"}
_EVIDENCE_LIMITATIONS = {
    "SECONDARY_SOURCE_MISSING", "SECONDARY_BAR_MISSING", "CROSS_SOURCE_SESSION_MISSING",
    "CROSS_SOURCE_OPEN_MISMATCH", "CROSS_SOURCE_CLOSE_MISMATCH", "NO_OVERLAPPING_CLOSE",
    "CORPORATE_ACTION_MISMATCH", "CORPORATE_ACTION_VALUE_MISMATCH", "STALE_DATA",
}


@dataclass(frozen=True)
class ExplorationDataset:
    frames: dict[str, pd.DataFrame]
    snapshot_id: int
    snapshot_hash: str
    issues: list[dict]
    blocked_tickers: dict[str, list[str]]
    metadata: dict


def _issue(code, message, ticker, role="primary", *, severity=QualitySeverity.BLOCK, **context):
    return DataQualityIssue(severity, code, message, ticker=ticker, context={"role": role, **context})


def _rejected_identity(payload: ProviderPayload) -> str:
    """Bind quarantined vendor evidence even when it cannot fit daily SQL rows."""
    try:
        return dataset_content_hash(payload.bars, payload.actions, source=payload.source)
    except (ValueError, TypeError, OverflowError):
        material = {"bars": {ticker: {"columns": list(map(str, frame.columns)),
                    "index": list(map(str, frame.index)), "values": frame.astype(str).values.tolist()}
                    for ticker, frame in payload.bars.items()},
                    "actions": [repr(action) for action in payload.actions], "source": payload.source}
        return hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()


class ExplorationDataLoader:
    def __init__(self, config: Config, *, repository=None, primary_provider=None,
                 secondary_provider=None, vix_provider=None, vix_validation_provider=None, as_of=None,
                 approved_universe_version: str | None = None):
        self.config = replace(config, universe=list(config.universe))
        self.repository = repository or TrustedMarketDataRepository(db_url=config.db_url)
        require_migrated_schema(self.repository.engine)
        self.calendar = NyseCalendar()
        self.approved_universe_version = approved_universe_version
        self.approved_classifications = ({} if approved_universe_version is None else
            GovernanceRepository(engine=self.repository.engine).verified_classifications(approved_universe_version))
        self.as_of = pd.Timestamp.now(tz="UTC") if as_of is None else pd.Timestamp(as_of)
        if pd.isna(self.as_of) or self.as_of.tzinfo is None:
            raise ValueError("Exploration as_of must be valid and timezone-aware.")
        self.primary_provider = primary_provider
        if self.primary_provider is None:
            try:
                self.primary_provider = TiingoMarketDataProvider()
            except ProviderError:
                # Missing primary credentials blocks histories, not the UI or its
                # ability to explain which symbols could not be prepared.
                self.primary_provider = None
        self.secondary_provider = secondary_provider or YahooMarketDataProvider()
        self.vix_provider = vix_provider or CboeVixProvider()
        self.vix_validation_provider = vix_validation_provider or FredVixProvider()
        self.tickers = tuple(sorted({str(ticker).strip().upper() for ticker in
            [*config.universe, config.benchmark, config.fear_gauge, config.cash_asset]
            if ticker != config.synthetic_cash_asset}))
        if any(not ticker for ticker in self.tickers):
            raise ValueError("Exploration tickers must be nonempty.")

    def _fetch_role(self, provider, vix_provider, role):
        bars, metadata, actions, issues, captures = {}, {}, [], [], {}
        provider_name = "tiingo" if provider is None else provider.name
        completed = self.calendar.latest_completed_session(self.as_of)
        requested_end = pd.Timestamp(self.config.end_date).normalize() if self.config.end_date else completed
        expected = self.calendar.sessions(self.config.start_date, min(requested_end, completed))
        for ticker in self.tickers:
            is_vix = ticker == self.config.fear_gauge
            source = vix_provider.name if is_vix else provider_name
            basis = "index_level" if is_vix else "as_traded" if source == "tiingo" else "current_share_basis" if source == "yahoo" else "unknown"
            metadata[ticker] = {**_SCOPE, "source": source,
                "price_split_basis": basis, "dividend_split_basis": basis}
            try:
                if is_vix:
                    frame = vix_provider.fetch(self.config.start_date, self.config.end_date)
                    payload = ProviderPayload({ticker: frame}, (), {}, source)
                elif provider is None:
                    raise ProviderError("Primary provider is not configured.")
                else:
                    payload = provider.fetch([ticker], self.config.start_date, self.config.end_date)
                if not isinstance(payload, ProviderPayload):
                    raise ValueError("Provider returned an unsupported payload.")
                # Keep the original sequence, including rows rejected below.
                # The accepted daily snapshot cannot represent duplicate dates.
                captures[ticker] = capture_provider_payload(payload)
                if set(payload.bars) - {ticker} or any(action.ticker.upper() != ticker for action in payload.actions):
                    raise ValueError("Provider returned another symbol's evidence.")
                frame = payload.bars.get(ticker)
                metadata[ticker].update(dict(payload.metadata.get(ticker, {})))
                metadata[ticker].update(_SCOPE)
                if frame is None or frame.empty:
                    issues.append(_issue("PRIMARY_BAR_MISSING" if role == "primary" else "SECONDARY_BAR_MISSING",
                        "Provider returned no history for this symbol.", ticker, role))
                    continue
                if not isinstance(frame, pd.DataFrame):
                    raise ValueError("Provider history is not a dataframe.")
                storage_error = None
                try:
                    validate_snapshot_storage_payload(payload)
                except (ValueError, TypeError, OverflowError) as exc:
                    storage_error = str(exc)
                frame = frame.copy()
                frame.index = pd.DatetimeIndex(frame.index).tz_localize(None).normalize()
                payload = ProviderPayload({ticker: frame}, tuple(payload.actions),
                                          {ticker: metadata[ticker]}, source)
                validation = _validate_raw_payload(payload, required_tickers=[ticker],
                    config=self.config, calendar=self.calendar, role=role)
                if storage_error and not validation:
                    validation.append(_issue("UNREPRESENTABLE_ORIGINAL_INPUT",
                        "The original provider rows cannot be stored without changing their meaning.",
                        ticker, role, reason=storage_error))
                if role == "primary" and not is_vix and metadata[ticker]["price_split_basis"] != "as_traded":
                    if not any(issue.code == "PRIMARY_PRICE_BASIS_NOT_AS_TRADED" for issue in validation):
                        validation.append(_issue("PRIMARY_PRICE_BASIS_NOT_AS_TRADED",
                            "Raw-share execution requires explicitly as-traded primary history.", ticker, role))
                if frame.index.hasnans:
                    pass  # Already identified by shared structural validation.
                elif role == "primary":
                    execution_dates = frame.index.intersection(self.calendar.sessions(frame.index.min(), frame.index.max())) if is_vix else frame.index
                    if (execution_dates > completed).any():
                        validation.append(_issue("INCOMPLETE_OR_FUTURE_SESSION",
                            "History contains a not-yet-completed exchange session.", ticker, role))
                    valid_sessions = frame.index.intersection(expected)
                    if len(expected) and (len(valid_sessions) == 0 or valid_sessions.max() < expected[-1]):
                        validation.append(_issue("INCOMPLETE_REQUESTED_HISTORY",
                            "History does not reach the requested final exchange session.", ticker, role))
                if validation:
                    issues.extend(validation)
                    metadata[ticker]["quarantined_evidence_hash"] = _rejected_identity(payload)
                    metadata[ticker]["quarantined_issue_codes"] = sorted({issue.code for issue in validation})
                    continue
                frame = frame.sort_index()
                payload = replace(payload, bars={ticker: frame})
                if role == "primary":
                    try:
                        payload = resolve_payment_evidence(self.repository, payload, known_at=self.as_of)
                    except ValueError:
                        issues.append(_issue("PAYMENT_EVIDENCE_CONFLICT",
                            "Stored issuer evidence conflicts with this entitlement; review and replay are required.", ticker))
                        metadata[ticker]["quarantined_evidence_hash"] = _rejected_identity(payload)
                        continue
                    metadata[ticker] = dict(payload.metadata[ticker])
                bars[ticker] = frame
                actions.extend(payload.actions)
            except (ProviderError, ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
                captures.setdefault(ticker, {"failure_type": type(exc).__name__,
                    "provider_evidence": capture_evidence_value(getattr(exc, "evidence", None))})
                issues.append(_issue("PRIMARY_PROVIDER_FAILED" if role == "primary" else "SECONDARY_PROVIDER_FAILED",
                    "Provider history could not be prepared; this failure is not an empty result.",
                    ticker, role, error_type=type(exc).__name__))
        return ProviderPayload(bars, tuple(actions), metadata, f"{provider_name}+{vix_provider.name}",
                               ingestion_evidence={"symbols": captures}), issues

    def _classification(self, payload, declarations):
        metadata = {ticker: dict(item) for ticker, item in payload.metadata.items()}
        issues = []
        declarations = {str(ticker).strip().upper(): value for ticker, value in (declarations or {}).items()}
        for ticker in self.tickers:
            if ticker == self.config.fear_gauge:
                continue
            item = metadata[ticker]
            # Seed classifications are existing evidence, not an assumption for
            # every ticker returned by a search service.
            item.update({**INITIAL_SECURITY_CLASSIFICATION.get(ticker, {}), **item})
            verified = self.approved_classifications.get(ticker)
            if verified is not None:
                item.update(verified)
                item.update(_SCOPE)
                if ticker in declarations:
                    item["ignored_declaration_hash"] = hashlib.sha256(
                        json.dumps(declarations[ticker], sort_keys=True, default=str).encode()).hexdigest()
                    issues.append(_issue("VERIFIED_CLASSIFICATION_RETAINED",
                        "The approved issuer classification takes precedence over an exploratory declaration.",
                        ticker, severity=QualitySeverity.WARNING))
            if ticker in declarations and verified is None:
                supplied = declarations[ticker]
                try:
                    declaration = dict(supplied)
                    url = urlparse(str(declaration.get("issuer_url", "")))
                    declared_at = pd.Timestamp(declaration.get("declared_at"))
                    if (url.scheme not in {"http", "https"} or not url.hostname
                        or not isinstance(declaration.get("leveraged_or_inverse"), bool)
                        or not str(declaration.get("declared_by", "")).strip()
                        or declaration.get("status") != "USER_DECLARED_UNVERIFIED"
                        or pd.isna(declared_at) or declared_at.tzinfo is None
                        or declared_at > pd.Timestamp.now(tz="UTC")):
                        raise ValueError("Incomplete classification declaration.")
                    declaration = {"issuer_url": str(declaration["issuer_url"]),
                        "leveraged_or_inverse": declaration["leveraged_or_inverse"],
                        "declared_by": str(declaration["declared_by"]).strip(),
                        "declared_at": declared_at.tz_convert("UTC").isoformat(),
                        "status": "USER_DECLARED_UNVERIFIED"}
                    item["classification_declaration"] = declaration
                    item["classification_source"] = "user_declaration_for_exploration"
                    item["leveraged_or_inverse"] = declaration["leveraged_or_inverse"]
                except (TypeError, ValueError, OverflowError):
                    item["rejected_declaration_hash"] = hashlib.sha256(
                        json.dumps(supplied, sort_keys=True, default=str).encode()).hexdigest()
                    issues.append(_issue("INVALID_CLASSIFICATION_DECLARATION",
                        "A classification declaration requires an issuer URL, boolean classification, operator and valid timestamp.", ticker))
                    continue
            flag = item.get("leveraged_or_inverse")
            if not isinstance(flag, bool):
                issues.append(_issue("LEVERAGE_CLASSIFICATION_MISSING",
                    "Non-leveraged/non-inverse status has not been declared or verified.", ticker))
            elif flag:
                issues.append(_issue("LEVERAGED_OR_INVERSE",
                    "The unchanged universe rules exclude leveraged or inverse funds.", ticker))
        return replace(payload, metadata=metadata), issues

    def _extremes(self, primary, report):
        """Single-source exploration still cannot ignore unexplained price jumps."""
        extra, locally_explained = [], set()
        reported = {(issue.ticker, issue.session): issue.code for issue in report.issues
                    if issue.code in {"CONFIRMED_EXTREME_RETURN", "UNCONFIRMED_EXTREME_RETURN"}}
        for ticker, frame in primary.bars.items():
            if ticker == self.config.fear_gauge:
                continue
            close = frame["Close"].astype(float)
            returns = close.pct_change(fill_method=None)
            for session, value in returns[returns.abs() > self.config.unconfirmed_return_threshold].items():
                key = (ticker, str(session.date()))
                if reported.get(key) == "CONFIRMED_EXTREME_RETURN":
                    continue
                events = [action.normalized() for action in primary.actions
                          if action.ticker == ticker and action.status == "active" and action.normalized().ex_date == session]
                explained = False
                if events and len({action.action_type for action in events}) == 1:
                    split = float(np.prod([action.split_factor for action in events if action.action_type == "split"]))
                    dividend = sum(action.cash_amount for action in events if action.action_type == "dividend")
                    economic_return = (float(close.loc[session]) + dividend) * split / float(close.shift(1).loc[session]) - 1.
                    explained = np.isfinite(economic_return) and abs(economic_return) <= self.config.unconfirmed_return_threshold
                if explained:
                    locally_explained.add(key)
                    extra.append(DataQualityIssue(QualitySeverity.WARNING, "SINGLE_SOURCE_ACTION_EXPLANATION",
                        "A primary corporate action explains this mechanical return; independent verification remains incomplete.",
                        ticker=ticker, session=key[1], value=float(value)))
                elif key not in reported:
                    extra.append(DataQualityIssue(QualitySeverity.BLOCK, "UNCONFIRMED_EXTREME_RETURN",
                        "Extreme return has neither independent confirmation nor a coherent primary corporate action.",
                        ticker=ticker, session=key[1], value=float(value)))
        return extra, locally_explained

    def load(self, declarations=None) -> ExplorationDataset:
        contract = build_input_contract(self.config, purpose=EXPLORATORY_PURPOSE)
        primary, primary_issues = self._fetch_role(self.primary_provider, self.vix_provider, "primary")
        secondary, secondary_issues = self._fetch_role(self.secondary_provider, self.vix_validation_provider, "secondary")
        primary, declaration_issues = self._classification(primary, declarations)
        report = assess_market_data_quality(primary, secondary, required_tickers=self.tickers,
            config=self.config, calendar=self.calendar, as_of=self.as_of, input_contract=contract)
        extreme_issues, locally_explained = self._extremes(primary, report)
        payment_issues = [_issue("UNCONFIRMED_DIVIDEND_PAYMENT",
            "Dividend entitlement is known, but payment remains unconfirmed and stays receivable.", action.ticker,
            severity=QualitySeverity.WARNING, action_key=action.action_key)
            for action in primary.actions if action.status == "active" and action.action_type == "dividend"
            and (action.payment_date is None or not action.payment_source)]
        scope_issue = _issue("EXPLORATORY_USE_ONLY",
            "Exploratory evidence cannot support formal admission, paper execution or live trading.",
            None, severity=QualitySeverity.WARNING)
        issues = {issue.fingerprint: issue for issue in
                  [*primary_issues, *secondary_issues, *declaration_issues, *report.issues,
                   *extreme_issues, *payment_issues, scope_issue]}
        blocked = {}
        for issue in issues.values():
            hard = (issue.severity == QualitySeverity.BLOCK
                    and issue.context.get("role") != "secondary"
                    and issue.code not in _EVIDENCE_LIMITATIONS
                    and not (issue.code == "UNCONFIRMED_EXTREME_RETURN" and (issue.ticker, issue.session) in locally_explained))
            if hard:
                targets = [issue.ticker] if issue.ticker else list(self.tickers)
                for ticker in targets:
                    blocked.setdefault(ticker, set()).add(issue.code)
        frames = {}
        for ticker, frame in primary.bars.items():
            if ticker in blocked:
                continue
            actions = tuple(action for action in primary.actions if action.ticker == ticker)
            if ticker == self.config.fear_gauge:
                adjusted = frame.loc[frame.index.intersection(self.calendar.sessions(frame.index.min(), frame.index.max()))].copy()
                for column in ("Open", "High", "Low", "Close"):
                    if column in adjusted:
                        adjusted[f"Adjusted {column}"] = adjusted[column]
                adjusted.attrs["corporate_actions"] = ()
                adjusted.attrs["price_split_basis"] = "index_level"
            else:
                adjusted = locally_adjust_ohlcv(frame, actions)
            adjusted.attrs["security_metadata"] = dict(primary.metadata[ticker])
            adjusted.attrs.update(_SCOPE)
            frames[ticker] = adjusted
        all_issues = tuple(issues.values())
        status = DataQualityStatus.BLOCKED if any(issue.severity == QualitySeverity.BLOCK for issue in all_issues) else DataQualityStatus.WARNING
        # Keep original QA severities. Exploration permission is separate from
        # trust status; no issue is adjudicated, re-signed or promoted here.
        report = replace(report, issues=all_issues, status=status, content_hash=_quality_snapshot_hash(
            status=status, expected_session=report.expected_session, latest_session=report.latest_session,
            stale_sessions=report.stale_sessions, issues=all_issues, raw_data_hash=report.raw_data_hash,
            quality_model_version=report.quality_model_version, contract_hash=report.input_contract_hash))
        ingestion_attempt_id = self.repository.record_ingestion_attempt(
            attempt_key=str(uuid4()), requested_config=contract,
            sources={"primary": {"provider": primary.source, "capture": primary.ingestion_evidence},
                     "secondary": {"provider": secondary.source, "capture": secondary.ingestion_evidence}},
            outcome="QUARANTINED" if primary_issues or secondary_issues else "CAPTURED",
            diagnostic={"quality_report": report.to_dict()}, recorded_at=datetime.now(timezone.utc))
        snapshot_id = self.repository.create_snapshot(report, as_of=self.as_of.isoformat(),
            start_date=self.config.start_date, end_date=self.config.end_date, bars=primary.bars, actions=primary.actions,
            source_by_ticker={ticker: str(primary.metadata[ticker]["source"]) for ticker in primary.bars},
            secondary_payload=secondary, primary_metadata=primary.metadata, input_contract=contract,
            ingestion_attempt_id=ingestion_attempt_id)
        issue_records = report.to_dict()["issues"]
        for issue in issue_records:
            issue["exploration_blocking"] = issue["code"] in blocked.get(issue["ticker"], set())
        metadata = {**_SCOPE, "as_of": self.as_of.isoformat(), "start_date": self.config.start_date,
            "end_date": self.config.end_date, "primary_source": primary.source, "secondary_source": secondary.source,
            "quality_status": report.status.value, "raw_data_hash": report.raw_data_hash,
            "input_contract_hash": report.input_contract_hash, "ingestion_attempt_id": ingestion_attempt_id,
            "approved_universe_version": self.approved_universe_version,
            "admissible": False, "paper_eligible": False, "historical_universe_integrity": False,
            "risk_free_source": "fred_dgs3mo", "risk_free_fetch": "comparison_service",
            "blocked_tickers": {ticker: sorted(codes) for ticker, codes in blocked.items()}}
        return ExplorationDataset(frames, snapshot_id, report.content_hash, issue_records,
                                  metadata["blocked_tickers"], metadata)
