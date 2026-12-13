from __future__ import annotations

from dataclasses import asdict, replace
from datetime import datetime, timezone
from typing import Mapping
from uuid import uuid4

import pandas as pd

from config.settings import Config
from config.universe import (
    INITIAL_SECURITY_CLASSIFICATION,
    EligibilityRules,
    UniversePolicy,
    UniverseVersion,
)
from data.adjustments import locally_adjust_ohlcv
from data.calendar import NyseCalendar
from data.models import (DATA_QUALITY_MODEL_VERSION, DataQualityIssue, DataQualityReport,
                         DataQualityStatus, ProviderPayload, QualitySeverity, capture_provider_payload)
from data.providers import (
    CboeVixProvider,
    FredVixProvider,
    MarketDataProvider,
    ProviderError,
    TiingoMarketDataProvider,
    YahooMarketDataProvider,
)
from data.quality import (assess_market_data_quality, assess_economic_market_data_quality,
                          build_input_contract, input_contract_hash,
                          report_actionable_at, validate_snapshot_storage_payload)
from data.economic_view import (build_economic_view, bind_payment_overlay, select_economic_evidence,
                                support_requirements_for_distribution, SIGNAL_MODEL)
from data.decision_dependencies import inherit_quality_decisions
from storage.db import require_migrated_schema
from storage.repositories import GovernanceRepository, TrustedMarketDataRepository


class TrustedMarketDataLoader:
    """Full-history raw-data loader with explicit actions and dual-source QA.

    Open-ended refreshes deliberately fetch the complete requested history.
    This is more expensive than tail stitching, but prevents a newly declared
    dividend from changing old adjusted prices without updating the cache.
    """

    def __init__(
        self,
        config: Config,
        *,
        primary_provider: MarketDataProvider | None = None,
        secondary_provider: MarketDataProvider | None = None,
        vix_provider: CboeVixProvider | None = None,
        vix_validation_provider: FredVixProvider | None = None,
        repository: TrustedMarketDataRepository | None = None,
        calendar: NyseCalendar | None = None,
        as_of: pd.Timestamp | None = None,
        persist: bool = True,
    ) -> None:
        self.config = config
        self.calendar = calendar or NyseCalendar()
        self.as_of = as_of
        self.vix_provider = vix_provider or CboeVixProvider()
        self.vix_validation_provider = vix_validation_provider or FredVixProvider()
        self.primary_provider = primary_provider or self._default_primary()
        if secondary_provider is not None:
            self.secondary_provider = secondary_provider
        elif self.primary_provider.name == "tiingo":
            self.secondary_provider = YahooMarketDataProvider()
        else:
            self.secondary_provider = None
        self.repository = repository
        if persist and self.repository is None:
            self.repository = TrustedMarketDataRepository(db_url=config.db_url)
        if self.repository is not None:
            require_migrated_schema(self.repository.engine)
        self.quality_report: DataQualityReport | None = None
        self.dataset_snapshot_id: int | None = None
        self.ingestion_attempt_id: int | None = None
        self.input_contract = build_input_contract(config)
        self.primary_payload: ProviderPayload | None = None
        self.secondary_payload: ProviderPayload | None = None
        self.universe_version_recorded = False
        self._loaded_data: dict[str, pd.DataFrame] | None = None
        self.economic_view = None
        self._economic_records = []
        self._economic_profile = None
        self._support_requirements = []

    def _prepare_economic_profile(self) -> None:
        known_at = pd.Timestamp.now(tz="UTC") if self.as_of is None else self.as_of
        records = [] if self.repository is None else self.repository.list_economic_evidence()
        selected = select_economic_evidence(records, known_at=known_at)
        requirements = support_requirements_for_distribution(selected,
            strategy_tickers=self.config.universe, start=self.config.start_date, end=self.config.end_date)
        event_ids = {item["event_id"] for item in requirements}
        selected = [record for record in selected if record["event_id"] in event_ids
                    or record["terms_json"].get("event_id") in event_ids
                    or record["terms_json"].get("action_key") in event_ids]
        self._economic_records = selected
        self._support_requirements = requirements
        self._economic_profile = {"version": "economic_view_v1", "signal_model": SIGNAL_MODEL,
            "evidence_revisions": [{"id": item["id"], "revision_hash": item["revision_hash"]} for item in selected],
            "support_requirements": requirements}

    @staticmethod
    def _default_primary() -> MarketDataProvider:
        # Tiingo is the declared primary. Missing credentials must fail loudly;
        # silently promoting the validation source would destroy provenance.
        return TiingoMarketDataProvider()

    def _provider_payload(self, provider: MarketDataProvider) -> ProviderPayload:
        tickers = sorted(set(self.config.universe + [self.config.benchmark]
                             + [item["ticker"] for item in self._support_requirements]))
        provider_tickers = [ticker for ticker in tickers if ticker != self.config.fear_gauge]
        payload = provider.fetch(provider_tickers, self.config.start_date, self.config.end_date)
        bars = dict(payload.bars)
        metadata = dict(payload.metadata)
        verified_classifications = (GovernanceRepository(engine=self.repository.engine).verified_classifications(
            self.config.universe_version) if self.repository is not None else {})
        for ticker in provider_tickers:
            if ticker in verified_classifications:
                metadata[ticker] = {**metadata.get(ticker, {}), **verified_classifications[ticker]}
            provider_basis = (
                "as_traded"
                if provider.name == "tiingo"
                else "current_share_basis" if provider.name == "yahoo" else "unknown"
            )
            if ticker in INITIAL_SECURITY_CLASSIFICATION:
                metadata[ticker] = {
                    **INITIAL_SECURITY_CLASSIFICATION[ticker],
                    **metadata.get(ticker, {}),
                    "source": provider.name,
                    "price_split_basis": provider_basis,
                    "dividend_split_basis": provider_basis,
                }
            else:
                metadata[ticker] = {
                    **metadata.get(ticker, {}),
                    "source": provider.name,
                    "price_split_basis": provider_basis,
                    "dividend_split_basis": provider_basis,
                }
        if self.config.fear_gauge not in bars:
            if provider.name == "tiingo":
                vix_provider = self.vix_provider
            elif provider.name == "yahoo":
                vix_provider = self.vix_validation_provider
            else:
                raise ProviderError(
                    f"{provider.name} did not return {self.config.fear_gauge}."
                )
            try:
                bars[self.config.fear_gauge] = vix_provider.fetch(
                    self.config.start_date, self.config.end_date
                )
            except (ProviderError, ValueError, TypeError, KeyError, OverflowError) as exc:
                failed_evidence = getattr(exc, "evidence", None)
                raise ProviderError(f"{vix_provider.name} history could not be prepared.", evidence={
                    "provider": vix_provider.name,
                    "failure_phase": "PARSE" if failed_evidence and failed_evidence.get("failure_phase") == "PARSE" else "FETCH",
                    "received_payload": capture_provider_payload(payload),
                    "failed_source_evidence": failed_evidence}) from exc
            metadata[self.config.fear_gauge] = {
                "source": vix_provider.name,
                "validation_role": "official_close_redistribution",
            }
        vix_source = metadata.get(self.config.fear_gauge, {}).get("source")
        source = provider.name if not vix_source else f"{provider.name}+{vix_source}"
        return ProviderPayload(
            bars=bars,
            actions=payload.actions,
            metadata=metadata,
            source=source,
            ingestion_evidence=payload.ingestion_evidence,
        )

    def _record_ingestion(self, sources: dict, *, outcome: str, diagnostic: dict) -> None:
        if self.repository is not None:
            self.ingestion_attempt_id = self.repository.record_ingestion_attempt(
                attempt_key=str(uuid4()), requested_config=self.input_contract,
                sources=sources, outcome=outcome, diagnostic=diagnostic,
                recorded_at=datetime.now(timezone.utc))

    def _failure_report(self, code: str, message: str) -> DataQualityReport:
        return DataQualityReport(status=DataQualityStatus.BLOCKED,
            primary_source=self.primary_provider.name,
            secondary_source=None if self.secondary_provider is None else self.secondary_provider.name,
            expected_session=str(self.calendar.latest_completed_session(self.as_of).date()),
            latest_session=None, stale_sessions=None,
            issues=(DataQualityIssue(QualitySeverity.BLOCK, code, message),),
            quality_model_version=DATA_QUALITY_MODEL_VERSION,
            input_contract_hash=input_contract_hash(self.input_contract))

    @staticmethod
    def _actions_by_ticker(payload: ProviderPayload) -> dict[str, list]:
        result: dict[str, list] = {}
        for action in payload.actions:
            result.setdefault(action.ticker, []).append(action)
        return result

    def _adjusted_frames(self, payload: ProviderPayload) -> dict[str, pd.DataFrame]:
        actions = self._actions_by_ticker(payload)
        benchmark = payload.bars.get(self.config.benchmark)
        if benchmark is None or benchmark.empty:
            raise ValueError("Trusted data requires the benchmark session calendar.")
        benchmark_sessions = pd.DatetimeIndex(benchmark.index).tz_localize(None).normalize()
        result: dict[str, pd.DataFrame] = {}
        for ticker, raw in payload.bars.items():
            frame = raw.copy().sort_index()
            frame.index = pd.DatetimeIndex(frame.index).tz_localize(None).normalize()
            frame = frame.loc[frame.index.intersection(benchmark_sessions)]
            if ticker == self.config.fear_gauge:
                for column in ("Open", "High", "Low", "Close"):
                    if column in frame:
                        frame[f"Adjusted {column}"] = frame[column].astype(float)
                frame["Adjustment Factor"] = 1.0
                frame["Dividend"] = 0.0
                frame["Split Factor"] = 1.0
                result[ticker] = frame
            else:
                result[ticker] = locally_adjust_ohlcv(frame, actions.get(ticker, ()))
            result[ticker].attrs["security_metadata"] = dict(payload.metadata.get(ticker, {}))
        return result

    def load(
        self,
        *,
        force_refresh: bool = False,
        require_actionable: bool = True,
    ) -> dict[str, pd.DataFrame]:
        if self._loaded_data is not None and not force_refresh:
            if input_contract_hash(build_input_contract(self.config, economic_profile=self._economic_profile)) != input_contract_hash(self.input_contract):
                raise ValueError("Loader economic configuration changed; require an explicit new data load.")
            self._raise_if_not_actionable(require_actionable)
            return {
                ticker: frame.copy(deep=True)
                for ticker, frame in self._loaded_data.items()
            }

        self.dataset_snapshot_id = None
        self.ingestion_attempt_id = None
        self._loaded_data = None
        self.economic_view = None
        self._prepare_economic_profile()
        self.input_contract = build_input_contract(self.config, economic_profile=self._economic_profile)
        sources = {}
        payloads = {}
        for role, provider in (("primary", self.primary_provider), ("secondary", self.secondary_provider)):
            if provider is None:
                continue
            request = {"tickers": sorted(set(self.config.universe + [self.config.benchmark]
                                            + [item["ticker"] for item in self._support_requirements])),
                       "start": self.config.start_date, "end": self.config.end_date}
            try:
                payload = self._provider_payload(provider)
            except (ProviderError, ValueError, TypeError, KeyError, OverflowError) as exc:
                evidence = getattr(exc, "evidence", None)
                sources[role] = {"provider": provider.name, "request": request, "capture": evidence}
                phase = "PARSE" if evidence and evidence.get("failure_phase") == "PARSE" else "FETCH"
                self.quality_report = self._failure_report("SOURCE_" + phase + "_FAILED", "Source publication could not be prepared.")
                self._record_ingestion(sources, outcome=phase + "_FAILED", diagnostic={
                    "error_type": type(exc).__name__, "failure_phase": phase,
                    "quality_report": self.quality_report.to_dict()})
                raise
            payloads[role] = payload
            sources[role] = {"provider": provider.name, "request": request,
                             "capture": capture_provider_payload(payload)}
        primary = payloads["primary"]
        secondary = payloads.get("secondary")
        required = self.input_contract["required_tickers"]
        storage_error = None
        try:
            for payload in payloads.values():
                validate_snapshot_storage_payload(payload)
        except (ValueError, TypeError, OverflowError) as exc:
            storage_error = str(exc)
        if storage_error is None:
            known_at = pd.Timestamp.now(tz="UTC") if self.as_of is None else self.as_of
            try:
                self.economic_view = build_economic_view(payloads, self._economic_records, known_at=known_at,
                    support_requirements=self._support_requirements)
                if self.repository is not None:
                    self.economic_view = bind_payment_overlay(self.economic_view, self.repository, known_at=known_at)
            except ValueError:
                self.quality_report = self._failure_report("ECONOMIC_EVIDENCE_CONFLICT", "Economic evidence requires review and replay.")
                self._record_ingestion(sources, outcome="QUARANTINED", diagnostic={
                    "failure_phase": "ECONOMIC_EVIDENCE", "quality_report": self.quality_report.to_dict()})
                raise
        try:
            if self.economic_view is None:
                report = assess_market_data_quality(primary, secondary, required_tickers=required,
                    config=self.config, calendar=self.calendar, as_of=self.as_of, input_contract=self.input_contract)
            else:
                report = assess_economic_market_data_quality(self.economic_view, required_tickers=required,
                    config=self.config, calendar=self.calendar, as_of=self.as_of, input_contract=self.input_contract)
        except (ValueError, TypeError, KeyError, OverflowError) as exc:
            storage_error = storage_error or str(exc)
            report = self._failure_report("UNREPRESENTABLE_SOURCE_PAYLOAD", "Original source fields cannot be assessed as daily bars.")
        if storage_error is not None and report.status != DataQualityStatus.BLOCKED:
            report = replace(report, status=DataQualityStatus.BLOCKED, content_hash=None,
                issues=(*report.issues, DataQualityIssue(QualitySeverity.BLOCK, "UNREPRESENTABLE_SOURCE_PAYLOAD",
                                                       "Original source fields cannot be stored without alteration.")))
        self.primary_payload = primary
        self.secondary_payload = secondary
        self.quality_report = report
        self._record_ingestion(sources, outcome="QUARANTINED" if storage_error else "CAPTURED", diagnostic={
            "failure_phase": "STORAGE_VALIDATION" if storage_error else "QUALITY_ASSESSMENT",
            "storage_error": storage_error, "quality_report": report.to_dict()})
        if storage_error is not None:
            self._loaded_data = {ticker: frame.copy(deep=True) for ticker, frame in primary.bars.items()}
            self._raise_if_not_actionable(require_actionable)
            return {ticker: frame.copy(deep=True) for ticker, frame in self._loaded_data.items()}

        if self.repository is not None:
            for ticker, frame in primary.bars.items():
                source = str(
                    primary.metadata.get(ticker, {}).get(
                        "source", self.primary_provider.name
                    )
                )
                self.repository.upsert_raw_bars({ticker: frame}, source=source)
            self.repository.upsert_actions(primary.actions)
            self.repository.upsert_metadata(
                primary.metadata, source=self.primary_provider.name
            )
            if secondary is not None:
                for ticker, frame in secondary.bars.items():
                    source = str(
                        secondary.metadata.get(ticker, {}).get(
                            "source", self.secondary_provider.name
                        )
                    )
                    self.repository.upsert_raw_bars({ticker: frame}, source=source)
                self.repository.upsert_actions(secondary.actions)
                self.repository.upsert_metadata(
                    secondary.metadata, source=self.secondary_provider.name
                )
            as_of = pd.Timestamp.now(tz="UTC") if self.as_of is None else pd.Timestamp(self.as_of)
            source_by_ticker = {
                ticker: str(
                    primary.metadata.get(ticker, {}).get(
                        "source", self.primary_provider.name
                    )
                )
                for ticker in primary.bars
            }
            source_snapshot_id = self.repository.create_snapshot(
                report,
                as_of=as_of.isoformat(),
                start_date=self.config.start_date,
                end_date=self.config.end_date,
                bars=primary.bars,
                actions=primary.actions,
                source_by_ticker=source_by_ticker,
                secondary_payload=secondary,
                primary_metadata=primary.metadata,
                input_contract=self.input_contract,
                ingestion_attempt_id=self.ingestion_attempt_id,
                economic_binding=None if self.economic_view is None else self.economic_view.binding,
            )
            self.dataset_snapshot_id = source_snapshot_id
            inherit_quality_decisions(self.repository, source_snapshot_id, config=self.config)
            decisions = self.repository.quality_decisions(source_snapshot_id)
            if decisions:
                adjudicated = self.repository.adjudicated_report(
                    source_snapshot_id, config=self.config
                )
                if adjudicated.actionable:
                    self.dataset_snapshot_id = self.repository.create_snapshot(
                        adjudicated,
                        as_of=as_of.isoformat(),
                        start_date=self.config.start_date,
                        end_date=self.config.end_date,
                        bars=primary.bars,
                        actions=primary.actions,
                        source_by_ticker=source_by_ticker,
                        secondary_payload=secondary,
                        primary_metadata=primary.metadata,
                        input_contract=self.input_contract,
                        ingestion_attempt_id=self.ingestion_attempt_id,
                        economic_binding=None if self.economic_view is None else self.economic_view.binding,
                    )
                    report = adjudicated
            if report.latest_session is not None:
                session = pd.Timestamp(report.latest_session)
                benchmark = primary.bars[self.config.benchmark]
                sessions = self.calendar.sessions(benchmark.index.min(), session)
                policy = UniversePolicy(self.config.universe, EligibilityRules())
                eligibility = [
                    asdict(
                        policy.assess(
                            ticker,
                            primary.bars.get(ticker),
                            as_of=session,
                            sessions=sessions,
                            metadata=primary.metadata.get(ticker, {}),
                        )
                    )
                    for ticker in self.config.universe
                ]
                GovernanceRepository(engine=self.repository.engine).save_universe_version(
                    UniverseVersion(
                        version=self.config.universe_version,
                        effective_date=self.config.universe_effective_date,
                        seed_tickers=tuple(self.config.universe),
                        rules=policy.rules,
                        approved=False,
                        historical_universe_integrity=self.config.historical_universe_integrity,
                    ),
                    eligibility=eligibility,
                )
                self.universe_version_recorded = True
        self.quality_report = report
        # A blocked payload is diagnostic evidence, not a price series to
        # normalize. In particular, preserve malformed/duplicate raw rows so
        # diagnostics can explain the block without failing during adjustment.
        self._loaded_data = (
            {ticker: frame.copy(deep=True) for ticker, frame in primary.bars.items()}
            if report.status == DataQualityStatus.BLOCKED
            else self.economic_view.adjusted_frames(self.config)
        )
        if report.status == DataQualityStatus.WARNING:
            for frame in self._loaded_data.values():
                frame.attrs["quality_status"] = report.status.value
        self._raise_if_not_actionable(require_actionable)
        return {
            ticker: frame.copy(deep=True)
            for ticker, frame in self._loaded_data.items()
        }

    @property
    def actionable(self) -> bool:
        now = pd.Timestamp.now(tz="UTC") if self.as_of is None else self.as_of
        return bool(self.quality_report and report_actionable_at(self.quality_report, as_of=now, calendar=self.calendar))

    def _raise_if_not_actionable(self, require_actionable: bool) -> None:
        if require_actionable and not self.actionable:
            status = None if self.quality_report is None else self.quality_report.status.value
            model = None if self.quality_report is None else self.quality_report.quality_model_version
            raise ValueError(
                f"Trusted market data is not actionable (status={status}, quality_model_version={model}); "
                "use require_actionable=False only for diagnostics."
            )
