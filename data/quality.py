from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, replace
from typing import Iterable, Mapping, Sequence

import numpy as np
import pandas as pd
import pandas_market_calendars

from config.settings import Config
from config.universe import EligibilityRules, INITIAL_SECURITY_CLASSIFICATION
from data.calendar import NyseCalendar
from data.usage import EXPLORATORY_PURPOSE
from data.models import (
    DATA_QUALITY_MODEL_VERSION,
    RAW_DATA_HASH_MODEL_VERSION,
    CorporateAction,
    DataQualityDecision,
    DataQualityDisposition,
    DataQualityIssue,
    DataQualityReport,
    DataQualityStatus,
    ProviderPayload,
    QualitySeverity,
)


def build_input_contract(config: Config, *, purpose: str = "FORMAL_DATA", lineage: dict | None = None,
                         economic_profile: dict | None = None) -> dict:
    """Capture actual economics; storage locations and approval state are not identity."""
    configuration = asdict(config)
    configuration.pop("db_url")
    contract = {
        "version": "snapshot_input_contract_v1", "purpose": purpose,
        "configuration": configuration,
        "universe": {"version": config.universe_version, "members": list(config.universe),
                     "rules": asdict(EligibilityRules()), "effective_date": config.universe_effective_date,
                     "historical_universe_integrity": config.historical_universe_integrity},
        "qa": {"quality_model_version": DATA_QUALITY_MODEL_VERSION,
               "raw_hash_model": RAW_DATA_HASH_MODEL_VERSION,
               "calendar_version": pandas_market_calendars.__version__},
        "required_tickers": sorted(set(config.universe + [config.benchmark, config.fear_gauge])),
        "lineage": dict(lineage or {}),
    }
    if economic_profile is not None:
        contract["version"] = "snapshot_input_contract_v2"
        contract["economic_view"] = economic_profile
        support = [item["ticker"] for item in economic_profile.get("support_requirements", ())]
        contract["required_tickers"] = sorted(set(contract["required_tickers"] + support))
    return json.loads(json.dumps(contract, allow_nan=False))


def input_contract_hash(contract: Mapping[str, object]) -> str:
    if contract.get("version") not in {"snapshot_input_contract_v1", "snapshot_input_contract_v2"}:
        raise ValueError("Unsupported snapshot input contract.")
    if contract.get("version") == "snapshot_input_contract_v2":
        if contract.get("economic_view", {}).get("version") != "economic_view_v1":
            raise ValueError("Unsupported economic input contract.")
    return hashlib.sha256(json.dumps(dict(contract), sort_keys=True, separators=(",", ":"),
                                    allow_nan=False).encode()).hexdigest()


def config_from_input_contract(contract: Mapping[str, object], *, db_url: str) -> Config:
    input_contract_hash(contract)
    configuration = dict(contract.get("configuration") or {})
    expected = set(asdict(Config())) - {"db_url"}
    if set(configuration) != expected:
        raise ValueError("Snapshot input contract does not contain the complete known configuration.")
    configuration["cost_scenarios_bps"] = tuple(configuration["cost_scenarios_bps"])
    return Config(**configuration, db_url=db_url)


def assert_config_matches_contract(config: Config, contract: Mapping[str, object]) -> None:
    current = build_input_contract(config, purpose=str(contract.get("purpose")),
                                   lineage=dict(contract.get("lineage") or {}),
                                   economic_profile=contract.get("economic_view"))
    if (current["configuration"] != contract.get("configuration")
            or current["universe"] != contract.get("universe")
            or current["required_tickers"] != contract.get("required_tickers")):
        raise ValueError("Requested economic configuration differs from the immutable snapshot input contract.")


def validate_snapshot_storage_payload(payload: ProviderPayload) -> None:
    """Reject evidence that daily SQL rows cannot preserve without alteration."""
    for ticker, frame in payload.bars.items():
        if ticker != str(ticker).upper():
            raise ValueError("Snapshot ticker spelling cannot be changed during storage.")
        if not isinstance(frame, pd.DataFrame):
            raise ValueError(f"Snapshot {ticker} bars must be a dataframe.")
        if len(frame.index) == 0:
            continue
        if not set(("Open", "High", "Low", "Close", "Volume")).issubset(frame.columns):
            raise ValueError(f"Snapshot {ticker} is missing original OHLCV fields.")
        if frame.columns.duplicated().any():
            raise ValueError(f"Snapshot {ticker} has duplicate original fields.")
        index = pd.DatetimeIndex(frame.index)
        normalized = index.tz_localize(None).normalize()
        if index.hasnans or normalized.duplicated().any() or not index.tz_localize(None).equals(normalized):
            raise ValueError(f"Snapshot {ticker} has NaT, duplicate or non-daily session dates.")
        values = frame[["Open", "High", "Low", "Close", "Volume"]].apply(pd.to_numeric, errors="coerce")
        if not np.isfinite(values.to_numpy(dtype=float)).all():
            raise ValueError(f"Snapshot {ticker} contains nonfinite or unconvertible original values.")
    seen = set()
    for raw in payload.actions:
        action = raw.normalized()
        if (action.action_type not in {"dividend", "split"} or not np.isfinite(action.cash_amount)
                or action.cash_amount < 0 or not np.isfinite(action.split_factor) or action.split_factor <= 0
                or (action.payment_date is not None and action.payment_date < action.ex_date)):
            raise ValueError("Snapshot contains an invalid original corporate action.")
        if action.action_key in seen:
            raise ValueError("Snapshot contains duplicate original corporate actions.")
        seen.add(action.action_key)


def _legacy_dataset_content_hash(
    bars: Mapping[str, pd.DataFrame],
    actions: Iterable[CorporateAction],
    *,
    source: str | None = None,
) -> str:
    digest = hashlib.sha256()
    if source:
        digest.update(source.lower().encode("utf-8"))
    for ticker in sorted(bars):
        frame = bars[ticker].copy().sort_index()
        frame.index = pd.DatetimeIndex(frame.index).tz_localize(None).normalize()
        columns = [
            column for column in ("Open", "High", "Low", "Close", "Volume")
            if column in frame
        ]
        try:
            frame = frame[columns].astype(float)
        except (TypeError, ValueError):
            # Invalid vendor fields still need a reproducible blocked snapshot.
            frame = frame[columns].astype(str)
        digest.update(ticker.encode("utf-8"))
        digest.update(
            pd.util.hash_pandas_object(frame, index=True).to_numpy().tobytes()
        )
    canonical_actions = [
        {
            "ticker": item.normalized().ticker,
            "date": str(item.normalized().ex_date.date()),
            "type": item.normalized().action_type,
            "cash": item.normalized().cash_amount,
            "split": item.normalized().split_factor,
            "status": item.normalized().status,
            "source": item.normalized().source,
            **({"payment_date": str(item.normalized().payment_date.date()),
                "payment_source": item.normalized().payment_source}
               if item.normalized().payment_date is not None else {}),
        }
        for item in actions
    ]
    digest.update(
        json.dumps(
            sorted(canonical_actions, key=lambda item: (
                item["ticker"], item["date"], item["type"], item["cash"], item["split"],
                item["status"], item["source"], item.get("payment_date") or "", item.get("payment_source") or "",
            )),
            sort_keys=True,
        ).encode("utf-8")
    )
    return digest.hexdigest()


def dataset_content_hash(
    bars: Mapping[str, pd.DataFrame], actions: Iterable[CorporateAction], *,
    source: str | None = None, hash_model: str | None = RAW_DATA_HASH_MODEL_VERSION,
) -> str:
    """Versioned daily-data identity, independent of pandas index resolution."""
    if hash_model in (None, "legacy_pandas_v1"):
        return _legacy_dataset_content_hash(bars, actions, source=source)
    if hash_model != RAW_DATA_HASH_MODEL_VERSION:
        raise ValueError(f"Unsupported raw-data hash model: {hash_model}.")
    def number(value: object) -> str:
        try:
            converted = float(value)
            return (0. if converted == 0. else converted).hex()
        except (TypeError, ValueError):
            return "invalid:" + str(value)
    rows = []
    for ticker in sorted(bars):
        frame = bars[ticker].sort_index()
        columns = [name for name in ("Open", "High", "Low", "Close", "Volume") if name in frame]
        rows.append([ticker, columns, [
            [str(pd.Timestamp(day).tz_localize(None).date()), *[number(value) for value in values]]
            for day, values in zip(frame.index, frame[columns].itertuples(index=False, name=None))
        ]])
    events = []
    for raw in actions:
        try:
            action = raw.normalized()
        except (ValueError, TypeError, OverflowError):
            # Invalid vendor evidence must still have an identity for the
            # blocking report. It is never passed into economic calculations.
            events.append(["invalid", str(raw.ticker), str(raw.ex_date), str(raw.action_type),
                           str(raw.cash_amount), str(raw.split_factor), str(raw.status),
                           str(raw.source), str(raw.payment_date), str(raw.payment_source)])
            continue
        events.append([action.action_key, number(action.cash_amount), number(action.split_factor),
                       action.status, action.source,
                       None if action.payment_date is None else str(action.payment_date.date()),
                       action.payment_source])
    material = {"hash_model": hash_model, "source": (source or "").lower(), "bars": rows,
                "actions": sorted(events, key=lambda item: json.dumps(item))}
    return hashlib.sha256(json.dumps(material, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def raw_market_data_hash(
    primary: ProviderPayload,
    secondary: ProviderPayload | None,
    *, hash_model: str | None = RAW_DATA_HASH_MODEL_VERSION,
) -> str:
    """Hash both immutable vendor payloads, independent of QA conclusions."""
    material = {
        "primary": dataset_content_hash(
            primary.bars, primary.actions, source=primary.source, hash_model=hash_model
        ),
        "secondary": (
            None
            if secondary is None
            else dataset_content_hash(
                secondary.bars, secondary.actions, source=secondary.source, hash_model=hash_model
            )
        ),
    }
    if hash_model == RAW_DATA_HASH_MODEL_VERSION:
        # Share basis and eligibility metadata affect financial interpretation.
        # Legacy identities intentionally retain their original price-only form.
        material["metadata"] = {
            "primary": {ticker: dict(item) for ticker, item in primary.metadata.items()},
            "secondary": None if secondary is None else {
                ticker: dict(item) for ticker, item in secondary.metadata.items()},
        }
    return hashlib.sha256(
        json.dumps(material, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()



def verify_raw_market_data_hash(primary: ProviderPayload, secondary: ProviderPayload | None, *,
                                expected_hash: str, hash_model: str | None) -> bool:
    """Compare legacy ns/us encodings without replacing the stored identity."""
    if raw_market_data_hash(primary, secondary, hash_model=hash_model) == expected_hash:
        return True
    if hash_model not in (None, "legacy_pandas_v1"):
        return False
    def with_unit(payload: ProviderPayload | None, unit: str) -> ProviderPayload | None:
        if payload is None:
            return None
        bars = {}
        for ticker, original in payload.bars.items():
            frame = original.copy()
            frame.index = pd.DatetimeIndex(frame.index).as_unit(unit)
            bars[ticker] = frame
        return replace(payload, bars=bars)
    for primary_unit in ("ns", "us"):
        left = with_unit(primary, primary_unit)
        for secondary_unit in ("ns", "us"):
            right = with_unit(secondary, secondary_unit)
            if raw_market_data_hash(left, right, hash_model=hash_model) == expected_hash:
                return True
    return False


def _action_key(action: CorporateAction) -> tuple[str, str, str]:
    action = action.normalized()
    return action.ticker, str(action.ex_date.date()), action.action_type


def _quality_snapshot_hash(
    *,
    status: DataQualityStatus,
    expected_session: str,
    latest_session: str | None,
    stale_sessions: int | None,
    issues: Sequence[DataQualityIssue],
    raw_data_hash: str,
    quality_model_version: str | None = None,
    contract_hash: str | None = None,
) -> str:
    material = {
        "raw_data_hash": raw_data_hash,
        "status": status.value,
        "expected_session": expected_session,
        "latest_session": latest_session,
        "stale_sessions": stale_sessions,
        "issues": sorted(
            [
                {
                    "severity": issue.severity.value,
                    "code": issue.code,
                    "ticker": issue.ticker,
                    "session": issue.session,
                    "value": issue.value,
                    "message": issue.message,
                    "fingerprint": issue.fingerprint,
                }
                for issue in issues
            ],
            key=lambda item: (
                item["code"],
                item["ticker"] or "",
                item["session"] or "",
                float(item["value"] or 0.0),
            ),
        ),
    }
    if quality_model_version is not None:
        material["quality_model_version"] = quality_model_version
    if contract_hash is not None:
        material["input_contract_hash"] = contract_hash
    return hashlib.sha256(
        json.dumps(material, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def apply_data_quality_decisions(
    report: DataQualityReport,
    decisions: Sequence[DataQualityDecision],
    *,
    source_snapshot_id: int,
    primary: ProviderPayload | None = None,
    secondary: ProviderPayload | None = None,
    config: Config | None = None,
) -> DataQualityReport:
    """Apply exact, immutable issue decisions without mutating the source report."""
    if not decisions:
        return report
    if report.status != DataQualityStatus.BLOCKED:
        raise ValueError("Data quality decisions can be applied only to a blocked snapshot.")
    if not report.raw_data_hash:
        raise ValueError("The source snapshot has no raw_data_hash; decisions cannot apply.")

    blocked = {
        issue.fingerprint: issue
        for issue in report.issues
        if issue.severity == QualitySeverity.BLOCK
    }
    accepted: set[str] = set()
    decision_hashes: set[str] = set()
    for decision in decisions:
        if decision.source_snapshot_id != int(source_snapshot_id):
            raise ValueError("Decision source_snapshot_id does not match the source snapshot.")
        if decision.raw_data_hash != report.raw_data_hash:
            raise ValueError("Decision raw_data_hash is stale for this snapshot.")
        issue = blocked.get(decision.issue_fingerprint)
        if issue is None:
            raise ValueError("Decision fingerprint does not identify a current blocking issue.")
        if (
            issue.code != decision.issue_code
            or issue.ticker != decision.ticker
            or issue.session is None
            or not decision.start_date <= issue.session <= decision.end_date
        ):
            raise ValueError("Decision code, ticker, or date scope does not match its issue.")
        decision_hashes.add(decision.decision_hash)
        if decision.disposition == DataQualityDisposition.ACCEPTED_EXCEPTION:
            if issue.code in {"KNOWN_NON_CASH_DISTRIBUTION_UNVERIFIED", "SECURITY_DISTRIBUTION_EVIDENCE_PENDING",
                              "SECURITY_DISTRIBUTION_PRICE_BASIS_UNCONFIRMED", "SECURITY_DISTRIBUTION_PRICE_BASIS_CONFLICT",
                              "SECURITY_DISTRIBUTION_SUPPORT_MISSING"}:
                raise ValueError("Missing economic evidence cannot be overridden by an issue exception.")
            accepted.add(issue.fingerprint)
            accepted.update(
                _bounded_close_normalization_matches(
                    report,
                    decision,
                    issue,
                    primary=primary,
                    secondary=secondary,
                    config=config,
                )
            )

    decision_set_hash = hashlib.sha256(
        json.dumps(sorted(decision_hashes), separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    unresolved = set(blocked).difference(accepted)
    status = (
        DataQualityStatus.BLOCKED
        if unresolved
        else DataQualityStatus.TRUSTED_WITH_EXCEPTIONS
    )
    content_hash = hashlib.sha256(
        json.dumps(
            {
                "source_content_hash": report.content_hash,
                "source_snapshot_id": int(source_snapshot_id),
                "raw_data_hash": report.raw_data_hash,
                "decision_set_hash": decision_set_hash,
                "status": status.value,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    summary = None if report.economic_issue_summary is None else {
        **dict(report.economic_issue_summary), "remaining_block_count": len(unresolved)}
    return replace(
        report,
        status=status,
        content_hash=content_hash,
        source_snapshot_id=int(source_snapshot_id),
        decision_set_hash=decision_set_hash,
        adjudicated_issue_fingerprints=tuple(sorted(accepted)),
        economic_issue_summary=summary,
    )


def summarize_quality_decisions(report: DataQualityReport, decisions: Sequence[DataQualityDecision], *,
                                source_snapshot_id: int, primary: ProviderPayload | None = None,
                                secondary: ProviderPayload | None = None, config: Config | None = None) -> dict[str, int]:
    """Count remaining issues from the same validated exception application."""
    applied = apply_data_quality_decisions(report, decisions, source_snapshot_id=source_snapshot_id,
        primary=primary, secondary=secondary, config=config)
    blocked = {item.fingerprint for item in report.issues if item.severity == QualitySeverity.BLOCK}
    accepted = blocked.intersection(applied.adjudicated_issue_fingerprints)
    rejected = {item.issue_fingerprint for item in decisions if item.disposition == DataQualityDisposition.REJECTED}
    rejected = blocked.intersection(rejected) - accepted
    return {"blocked": len(blocked), "accepted_exception": len(accepted), "rejected": len(rejected),
            "unreviewed": len(blocked - accepted - rejected), "unresolved": len(blocked - accepted)}


def _bounded_close_normalization_matches(
    report: DataQualityReport,
    decision: DataQualityDecision,
    source_issue: DataQualityIssue,
    *,
    primary: ProviderPayload | None,
    secondary: ProviderPayload | None,
    config: Config | None,
) -> set[str]:
    normalization = decision.normalization
    if normalization.get("kind") != "bounded_close_factor":
        return set()
    if primary is None or secondary is None or config is None:
        raise ValueError("Bounded close normalization requires both raw sources and config.")
    if decision.end_date != source_issue.session:
        raise ValueError("Close normalization must end at its corporate-action issue date.")
    transform_start = pd.Timestamp(normalization["start_date"])
    transform_end = pd.Timestamp(normalization["end_date"])
    event_date = pd.Timestamp(source_issue.session)
    if not 1 <= (event_date - transform_end).days <= 7:
        raise ValueError("Close normalization must stop immediately before its event.")
    if report.latest_session is None or pd.Timestamp(report.latest_session) <= event_date:
        raise ValueError("Close normalization requires post-event observations.")

    ticker = decision.ticker
    if ticker not in primary.bars or ticker not in secondary.bars:
        raise ValueError("Close normalization ticker is missing from a raw source.")
    left = _split_normalized_close(primary, ticker).copy()
    right = _split_normalized_close(secondary, ticker).copy()
    target = left if normalization["role"] == "primary" else right
    mask = (target.index >= transform_start) & (target.index <= transform_end)
    if not mask.any() or mask.all():
        raise ValueError("Close normalization must cover a finite pre-event subset.")
    factor = float(normalization["factor"])
    if normalization["operation"] == "multiply":
        target.loc[mask] *= factor
    else:
        target.loc[mask] /= factor

    aligned = pd.concat(
        [left.rename("primary"), right.rename("secondary")], axis=1, join="inner"
    ).dropna()
    difference_bps = (
        (aligned["primary"] / aligned["secondary"] - 1.0).abs() * 10000.0
    )
    derivative_issues = [
        issue
        for issue in report.issues
        if issue.severity == QualitySeverity.BLOCK
        and issue.code == "CROSS_SOURCE_CLOSE_MISMATCH"
        and issue.ticker == ticker
        and issue.session is not None
        and str(transform_start.date()) <= issue.session <= str(transform_end.date())
    ]
    if not derivative_issues:
        raise ValueError("Close normalization has no bounded derivative mismatch issues.")
    return {
        issue.fingerprint
        for issue in derivative_issues
        if pd.Timestamp(issue.session) in difference_bps.index
        and float(difference_bps.loc[pd.Timestamp(issue.session)])
        <= config.source_block_bps
    }


def _split_normalized_close(payload: ProviderPayload, ticker: str) -> pd.Series:
    """Return a distribution-unadjusted close on the current share basis.

    Tiingo preserves as-traded historical prices while Yahoo rewrites OHLC for
    later splits. Comparing either representation directly produces thousands
    of false discrepancies. The transformation is used only for QA; immutable
    vendor rows remain untouched.
    """
    return _split_normalized_field(payload, ticker, "Close")


def _split_normalized_field(payload: ProviderPayload, ticker: str, field: str) -> pd.Series:
    close = pd.to_numeric(payload.bars[ticker][field], errors="coerce").copy()
    close = close[~close.index.duplicated(keep="last")]
    basis = payload.metadata.get(ticker, {}).get("price_split_basis")
    if basis != "as_traded":
        return close
    for raw_action in payload.actions:
        action = raw_action.normalized()
        if action.ticker != ticker.upper() or action.action_type != "split" or action.status != "active":
            continue
        if action.split_factor <= 0.0:
            continue
        close.loc[close.index < action.ex_date] /= action.split_factor
    return close


def _validate_raw_payload(
    payload: ProviderPayload, *, required_tickers: Sequence[str],
    config: Config, calendar: NyseCalendar, role: str,
) -> list[DataQualityIssue]:
    """Validate each publication before cross-source intersections can hide rows."""
    issues: list[DataQualityIssue] = []
    sessions_by_ticker: dict[str, set[pd.Timestamp]] = {}
    for ticker in required_tickers:
        frame = payload.bars.get(ticker)
        if frame is None or frame.empty:
            continue  # The existing missing-provider issue supplies this evidence.
        if role == "primary" and ticker != config.fear_gauge and payload.metadata.get(ticker, {}).get("price_split_basis") == "current_share_basis":
            issues.append(DataQualityIssue(
                QualitySeverity.BLOCK, "PRIMARY_PRICE_BASIS_NOT_AS_TRADED",
                "Raw-share execution requires as-traded primary prices; current-share-basis history is validation-only.",
                ticker=ticker, context={"role": role},
            ))
        index = pd.DatetimeIndex(frame.index).tz_localize(None).normalize()
        def block(code: str, message: str, session: object | None = None, field: str | None = None) -> None:
            issues.append(DataQualityIssue(
                QualitySeverity.BLOCK, code, message, ticker=ticker,
                session=None if session is None or pd.isna(session) else str(pd.Timestamp(session).date()),
                context={"role": role, "field": field},
            ))
        if index.hasnans:
            block("INVALID_BAR_DATE", f"{role} {ticker} contains an invalid session date.")
            continue
        for date in index[index.duplicated()].unique():
            block("DUPLICATE_BAR_DATE", f"{role} {ticker} has duplicate daily bars.", date)
        sessions = calendar.sessions(index.min(), index.max())
        sessions_by_ticker[ticker] = set(sessions)
        for date in sessions.difference(index):
            block("MISSING_TRADING_SESSION", f"{role} {ticker} is missing an in-range NYSE session.", date)
        if ticker != config.fear_gauge:
            for date in index.difference(sessions):
                block("NON_TRADING_SESSION", f"{role} {ticker} contains a non-NYSE bar.", date)
        # FRED redistributes VIX close only. It is not a tradable instrument and
        # its zero volume is meaningful, not an ETF liquidity observation.
        fields = ("Close",) if ticker == config.fear_gauge else ("Open", "High", "Low", "Close", "Volume")
        for field in fields:
            if field not in frame:
                block("REQUIRED_BAR_FIELD_MISSING", f"{role} {ticker} lacks {field}.", field=field)
                continue
            values = pd.to_numeric(frame[field], errors="coerce")
            invalid = ~np.isfinite(values) | (values.lt(0.) if field == "Volume" else values.le(0.))
            for date in frame.index[invalid]:
                block("INVALID_BAR_FIELD", f"{role} {ticker} has invalid {field}.", date, field)
        if ticker != config.fear_gauge and set(("Open", "High", "Low", "Close")).issubset(frame):
            prices = frame[["Open", "High", "Low", "Close"]].apply(pd.to_numeric, errors="coerce")
            inconsistent = (
                prices["Low"].gt(prices[["Open", "Close"]].min(axis=1))
                | prices["High"].lt(prices[["Open", "Close"]].max(axis=1))
                | prices["Low"].gt(prices["High"])
            )
            for date in frame.index[inconsistent]:
                block("INCONSISTENT_OHLC", f"{role} {ticker} violates daily OHLC bounds.", date, "OHLC")
    seen_actions: set[str] = set()
    for raw in payload.actions:
        try:
            action = raw.normalized()
        except (ValueError, TypeError, OverflowError) as exc:
            issues.append(DataQualityIssue(QualitySeverity.BLOCK, "INVALID_CORPORATE_ACTION",
                f"{role} contains an invalid corporate action: {exc}", ticker=raw.ticker,
                context={"role": role, "ex_date": str(raw.ex_date), "payment_date": str(raw.payment_date)}))
            continue
        invalid = (pd.isna(action.ex_date) or not np.isfinite(action.cash_amount)
                   or action.cash_amount < 0. or not np.isfinite(action.split_factor)
                   or action.split_factor <= 0. or action.action_type not in {"dividend", "split"}
                   or (action.payment_date is not None and (pd.isna(action.payment_date) or action.payment_date < action.ex_date)))
        if invalid or action.action_key in seen_actions:
            issues.append(DataQualityIssue(
                QualitySeverity.BLOCK, "INVALID_CORPORATE_ACTION" if invalid else "DUPLICATE_CORPORATE_ACTION",
                f"{role} contains an invalid or duplicated corporate action.", ticker=action.ticker,
                session=None if pd.isna(action.ex_date) else str(action.ex_date.date()), context={"role": role},
            ))
        seen_actions.add(action.action_key)
        frame = payload.bars.get(action.ticker)
        if action.status == "active" and frame is not None and not frame.empty and not pd.isna(action.ex_date):
            if frame.index.min() <= action.ex_date <= frame.index.max():
                valid_sessions = sessions_by_ticker.get(action.ticker)
                if valid_sessions is None:
                    valid_sessions = set(calendar.sessions(frame.index.min(), frame.index.max()))
                code = ("ACTION_DATE_NOT_A_SESSION" if action.ex_date not in valid_sessions
                        else "ACTION_DATE_NOT_A_BAR" if action.ex_date not in frame.index else None)
                if code is not None:
                    issues.append(DataQualityIssue(QualitySeverity.BLOCK, code,
                        f"{role} corporate action lacks a valid matching session/bar.",
                        ticker=action.ticker, session=str(action.ex_date.date()), context={"role": role}))
    return issues


def _cash_on_current_share_basis(
    action: CorporateAction,
    all_actions: Iterable[CorporateAction],
    *,
    basis: object,
) -> float:
    value = float(action.cash_amount)
    if basis != "as_traded":
        return value
    for raw_split in all_actions:
        split = raw_split.normalized()
        if (
            split.ticker == action.ticker
            and split.action_type == "split"
            and split.status == "active"
            and split.ex_date > action.ex_date
            and split.split_factor > 0.0
        ):
            value /= split.split_factor
    return value


def _compare_actions(
    primary: ProviderPayload,
    secondary: ProviderPayload,
) -> list[DataQualityIssue]:
    primary_actions = tuple(item.normalized() for item in primary.actions)
    secondary_actions = tuple(item.normalized() for item in secondary.actions)
    primary_splits = tuple(
        item for item in primary_actions if item.action_type == "split"
    )
    secondary_splits = tuple(
        item for item in secondary_actions if item.action_type == "split"
    )
    primary_map = {_action_key(item): item for item in primary_actions}
    secondary_map = {_action_key(item): item for item in secondary_actions}
    issues: list[DataQualityIssue] = []
    for key in sorted(set(primary_map).union(secondary_map)):
        left = primary_map.get(key)
        right = secondary_map.get(key)
        if left is None or right is None:
            issues.append(
                DataQualityIssue(
                    QualitySeverity.BLOCK,
                    "CORPORATE_ACTION_MISMATCH",
                    f"Corporate action {key} exists in only one provider.",
                    ticker=key[0],
                    session=key[1],
                    context={"action_type": key[2]},
                )
            )
            continue
        if left.status != right.status:
            mismatch = True
        elif left.action_type == "dividend":
            # Yahoo currently publishes ETF distributions to three decimals,
            # while Tiingo retains six. Differences no larger than one half of
            # Yahoo's last published decimal are representation rounding, not
            # an economic corporate-action conflict.
            left_cash = _cash_on_current_share_basis(
                left,
                primary_splits,
                basis=primary.metadata.get(left.ticker, {}).get(
                    "dividend_split_basis"
                ),
            )
            right_cash = _cash_on_current_share_basis(
                right,
                secondary_splits,
                basis=secondary.metadata.get(right.ticker, {}).get(
                    "dividend_split_basis"
                ),
            )
            # Add a sub-micro-dollar guard for binary floating representation
            # at the exact half-mill boundary; economically larger differences
            # remain blocked.
            mismatch = not np.isclose(
                left_cash, right_cash, rtol=0.0, atol=0.0005001
            )
        else:
            # Vendors can serialize a 3-for-1 action as 3 or 3.000003. A
            # one-part-per-million relative tolerance accepts representation
            # noise without accepting economically different split factors.
            mismatch = not np.isclose(
                left.split_factor,
                right.split_factor,
                rtol=1e-6,
                atol=1e-8,
            )
        if mismatch:
            issues.append(
                DataQualityIssue(
                    QualitySeverity.BLOCK,
                    "CORPORATE_ACTION_VALUE_MISMATCH",
                    f"Corporate action values disagree for {key}.",
                    ticker=key[0],
                    session=key[1],
                    context={"action_type": key[2]},
                )
            )
    return issues


def assess_market_data_quality(
    primary: ProviderPayload,
    secondary: ProviderPayload | None,
    *,
    required_tickers: Sequence[str],
    config: Config,
    calendar: NyseCalendar | None = None,
    as_of: pd.Timestamp | None = None,
    input_contract: Mapping[str, object] | None = None,
) -> DataQualityReport:
    calendar = calendar or NyseCalendar()
    issues: list[DataQualityIssue] = []
    expected = calendar.latest_completed_session(as_of)
    contract_digest = None
    if input_contract is not None:
        assert_config_matches_contract(config, input_contract)
        contract_digest = input_contract_hash(input_contract)
        formal_members = config.universe if input_contract.get("purpose") != EXPLORATORY_PURPOSE else ()
        for ticker in formal_members:
            if ticker in INITIAL_SECURITY_CLASSIFICATION:
                continue
            classification = primary.metadata.get(ticker, {})
            if (classification.get("status") != "VERIFIED"
                    or classification.get("instrument_type") != "ETF"
                    or classification.get("leveraged_or_inverse") is not False):
                issues.append(DataQualityIssue(QualitySeverity.BLOCK, "UNVERIFIED_SECURITY_CLASSIFICATION",
                    "A new universe member requires independently verified ETF classification.", ticker=ticker))
    latest_sessions: list[pd.Timestamp] = []
    issues.extend(_validate_raw_payload(primary, required_tickers=required_tickers, config=config, calendar=calendar, role="primary"))
    if secondary is not None:
        issues.extend(_validate_raw_payload(secondary, required_tickers=required_tickers, config=config, calendar=calendar, role="secondary"))
    raw_data_hash = raw_market_data_hash(primary, secondary)
    def comparable_payload(payload: ProviderPayload) -> ProviderPayload:
        actions = []
        for raw in payload.actions:
            try:
                actions.append(raw.normalized())
            except (ValueError, TypeError, OverflowError):
                continue  # _validate_raw_payload has recorded the blocking evidence.
        return replace(payload, actions=tuple(actions))
    primary = comparable_payload(primary)
    secondary = None if secondary is None else comparable_payload(secondary)

    for ticker in required_tickers:
        frame = primary.bars.get(ticker)
        if frame is None or frame.empty or "Close" not in frame:
            issues.append(
                DataQualityIssue(
                    QualitySeverity.BLOCK,
                    "PRIMARY_BAR_MISSING",
                    f"Primary provider has no usable close for {ticker}.",
                    ticker=ticker,
                )
            )
            continue
        close = pd.to_numeric(frame["Close"], errors="coerce")
        valid = frame.index[np.isfinite(close) & close.gt(0.)]
        if ticker == config.fear_gauge and len(valid):
            valid = valid.intersection(calendar.sessions(valid.min(), valid.max()))
        if len(valid):
            latest_sessions.append(pd.Timestamp(valid.max()).tz_localize(None).normalize())

    latest = min(latest_sessions) if latest_sessions else None
    if any(session > expected for session in latest_sessions):
        issues.append(DataQualityIssue(
            QualitySeverity.BLOCK, "INCOMPLETE_OR_FUTURE_SESSION",
            "A primary source contains prices after the latest completed NYSE session.",
            session=str(max(latest_sessions).date()),
        ))
    freshness = calendar.freshness(latest, as_of=as_of) if latest is not None else None
    if freshness and freshness.stale_sessions > config.actionable_staleness_sessions:
        severity = (
            QualitySeverity.WARNING
            if freshness.stale_sessions <= config.diagnostic_staleness_sessions
            else QualitySeverity.BLOCK
        )
        issues.append(
            DataQualityIssue(
                severity,
                "STALE_DATA",
                f"Market data is {freshness.stale_sessions} NYSE session(s) stale.",
                session=str(freshness.latest_data_session.date()),
                value=float(freshness.stale_sessions),
            )
        )

    if secondary is None:
        issues.append(
            DataQualityIssue(
                QualitySeverity.BLOCK,
                "SECONDARY_SOURCE_MISSING",
                "Actionable signals require an approved secondary publication source.",
            )
        )
    else:
        for ticker in required_tickers:
            left = primary.bars.get(ticker)
            right = secondary.bars.get(ticker)
            if left is None or right is None or left.empty or right.empty or "Close" not in left or "Close" not in right:
                issues.append(
                    DataQualityIssue(
                        QualitySeverity.BLOCK,
                        "SECONDARY_BAR_MISSING",
                        f"Cannot cross-check {ticker} across both providers.",
                        ticker=ticker,
                    )
                )
                continue
            common_start = max(left.index.min(), right.index.min())
            comparison_dates = left.index.union(right.index)
            if ticker == config.fear_gauge:
                comparison_dates = comparison_dates.intersection(calendar.sessions(comparison_dates.min(), comparison_dates.max()))
            for session in comparison_dates[comparison_dates >= common_start]:
                if session not in left.index or session not in right.index:
                    issues.append(DataQualityIssue(
                        QualitySeverity.BLOCK, "CROSS_SOURCE_SESSION_MISSING",
                        f"{ticker} has no matching session across both providers.",
                        ticker=ticker, session=str(pd.Timestamp(session).date()),
                    ))
            if ticker != config.fear_gauge and "Open" in left and "Open" in right:
                opens = pd.concat([
                    _split_normalized_field(primary, ticker, "Open").rename("primary"),
                    _split_normalized_field(secondary, ticker, "Open").rename("secondary"),
                ], axis=1).dropna()
                open_difference = (opens["primary"] / opens["secondary"] - 1.).abs() * 10000.
                for session, value in open_difference[open_difference > config.source_warning_bps].items():
                    if not np.isfinite(value):
                        continue  # The individual-field validation already blocks this input.
                    issues.append(DataQualityIssue(
                        QualitySeverity.BLOCK if value > config.source_block_bps else QualitySeverity.WARNING,
                        "CROSS_SOURCE_OPEN_MISMATCH", f"{ticker} split-normalized opens differ by {value:.2f} bp.",
                        ticker=ticker, session=str(pd.Timestamp(session).date()), value=float(value),
                        context={"field": "Open"},
                    ))
            aligned = pd.concat(
                [
                    _split_normalized_close(primary, ticker).rename("primary"),
                    _split_normalized_close(secondary, ticker).rename("secondary"),
                ],
                axis=1,
                join="inner",
            ).dropna()
            if ticker == config.fear_gauge:
                aligned = aligned.reindex(aligned.index.intersection(comparison_dates))
            if aligned.empty:
                issues.append(
                    DataQualityIssue(
                        QualitySeverity.BLOCK,
                        "NO_OVERLAPPING_CLOSE",
                        f"No overlapping raw close exists for {ticker}.",
                        ticker=ticker,
                    )
                )
                continue
            difference_bps = (
                (aligned["primary"] / aligned["secondary"] - 1.0).abs() * 10000.0
            )
            for session, value in difference_bps[difference_bps > config.source_warning_bps].items():
                if not np.isfinite(value):
                    continue  # Invalid individual fields already have blocking evidence.
                severity = (
                    QualitySeverity.BLOCK
                    if value > config.source_block_bps
                    else QualitySeverity.WARNING
                )
                issues.append(
                    DataQualityIssue(
                        severity,
                        "CROSS_SOURCE_CLOSE_MISMATCH",
                        f"{ticker} split-normalized closes differ by {value:.2f} bp.",
                        ticker=ticker,
                        session=str(pd.Timestamp(session).date()),
                        value=float(value),
                    )
                )

            primary_close = pd.to_numeric(left["Close"], errors="coerce")
            secondary_close = pd.to_numeric(right["Close"], errors="coerce")
            primary_returns = primary_close[~primary_close.index.duplicated(keep="last")].pct_change(fill_method=None).replace([np.inf, -np.inf], np.nan)
            secondary_returns = secondary_close[~secondary_close.index.duplicated(keep="last")].pct_change(fill_method=None).replace([np.inf, -np.inf], np.nan)
            # The 10% confirmation gate is an ETF rule. VIX is a volatility
            # index, where moves of this size are routine; it remains subject
            # to the CBOE/FRED VIXCLS close-difference checks above. FRED is an
            # independent publication path, but its stated underlying source
            # is still CBOE, so this is not represented as an independent
            # calculation of the index.
            extreme = (
                pd.Series(dtype=float)
                if ticker == config.fear_gauge
                else primary_returns[
                    primary_returns.abs() > config.unconfirmed_return_threshold
                ]
            )
            for session, value in extreme.items():
                normalized_session = pd.Timestamp(session).tz_localize(None).normalize()
                secondary_value = secondary_returns.get(session)
                source_confirmed = (
                    secondary_value is not None
                    and pd.notna(secondary_value)
                    and np.sign(float(secondary_value)) == np.sign(float(value))
                    and abs(float(secondary_value) - float(value)) <= 0.002
                )
                events = [item.normalized() for item in primary.actions
                          if item.normalized().ticker == ticker.upper()
                          and item.normalized().ex_date == normalized_session and item.status == "active"]
                secondary_events = [item.normalized() for item in secondary.actions
                                    if item.normalized().ticker == ticker.upper()
                                    and item.normalized().ex_date == normalized_session and item.status == "active"]
                action_confirmed = False
                # A reconciled event must explain the mechanical price movement.
                # Presence alone (for example a small routine dividend) proves nothing.
                event_sources_match = events and secondary_events and not _compare_actions(
                    ProviderPayload({}, tuple(events), primary.metadata, primary.source),
                    ProviderPayload({}, tuple(secondary_events), secondary.metadata, secondary.source),
                )
                if event_sources_match and len({item.action_type for item in events}) == 1:
                    previous_close = primary_close.shift(1).get(session)
                    split = float(np.prod([item.split_factor for item in events if item.action_type == "split"]))
                    dividend = sum(item.cash_amount for item in events if item.action_type == "dividend")
                    economic_return = (float(primary_close.loc[session]) + dividend) * split / float(previous_close) - 1.
                    action_confirmed = np.isfinite(economic_return) and abs(economic_return) <= config.unconfirmed_return_threshold
                issues.append(
                    DataQualityIssue(
                        QualitySeverity.WARNING if source_confirmed or action_confirmed else QualitySeverity.BLOCK,
                        "CONFIRMED_EXTREME_RETURN" if source_confirmed or action_confirmed else "UNCONFIRMED_EXTREME_RETURN",
                        (
                            f"{ticker} extreme raw return was independently confirmed."
                            if source_confirmed or action_confirmed
                            else f"{ticker} extreme raw return lacks source or corporate-action confirmation."
                        ),
                        ticker=ticker,
                        session=str(normalized_session.date()),
                        value=float(value),
                    )
                )
        issues.extend(_compare_actions(primary, secondary))

    if any(issue.severity == QualitySeverity.BLOCK for issue in issues):
        status = DataQualityStatus.BLOCKED
    elif issues:
        status = DataQualityStatus.WARNING
    else:
        status = DataQualityStatus.TRUSTED
    expected_text = str(expected.date())
    latest_text = None if latest is None else str(latest.date())
    return DataQualityReport(
        status=status,
        primary_source=primary.source,
        secondary_source=None if secondary is None else secondary.source,
        expected_session=expected_text,
        latest_session=latest_text,
        stale_sessions=None if freshness is None else freshness.stale_sessions,
        issues=tuple(issues),
        raw_data_hash=raw_data_hash,
        raw_hash_model=RAW_DATA_HASH_MODEL_VERSION,
        input_contract_hash=contract_digest,
        quality_model_version=DATA_QUALITY_MODEL_VERSION,
        content_hash=_quality_snapshot_hash(
            status=status,
            expected_session=expected_text,
            latest_session=latest_text,
            stale_sessions=None if freshness is None else freshness.stale_sessions,
            issues=issues,
            raw_data_hash=raw_data_hash,
            quality_model_version=DATA_QUALITY_MODEL_VERSION,
            contract_hash=contract_digest,
        ),
    )


def assess_economic_market_data_quality(view, *, required_tickers: Sequence[str], config: Config,
                                       calendar: NyseCalendar | None = None,
                                       as_of: pd.Timestamp | None = None,
                                       input_contract: Mapping[str, object] | None = None) -> DataQualityReport:
    """Retain raw provenance while evaluating only verified interpretation rules."""
    calendar = calendar or NyseCalendar()
    required_tickers = sorted(set(required_tickers).union(view.support_tickers,
        (item["ticker"] for item in view.binding.get("support_requirements", ()))))
    raw = assess_market_data_quality(view.raw_sources["primary"], view.raw_sources.get("secondary"),
        required_tickers=required_tickers, config=config, calendar=calendar, as_of=as_of,
        input_contract=input_contract)
    def cash_and_splits(payload):
        if payload is None:
            return None
        return replace(payload, actions=tuple(action for action in payload.actions
            if action.action_type != "security_distribution"))
    interpreted = assess_market_data_quality(cash_and_splits(view.primary), cash_and_splits(view.secondary),
        required_tickers=required_tickers, config=config, calendar=calendar, as_of=as_of,
        input_contract=input_contract)
    mechanical = set()
    for action in view.distributions:
        parent = view.primary.bars[action.ticker]["Close"]
        child = view.primary.bars[action.recipient_ticker]["Close"]
        previous = parent.shift(1).get(action.ex_date)
        if previous is None or not np.isfinite(previous) or previous <= 0.:
            continue
        economic_return = (parent.loc[action.ex_date] + action.ratio * child.loc[action.ex_date]) / previous - 1.
        if np.isfinite(economic_return) and abs(economic_return) <= config.unconfirmed_return_threshold:
            mechanical.add((action.ticker, str(action.ex_date.date())))
    current = [issue for issue in interpreted.issues if not (
        issue.code == "UNCONFIRMED_EXTREME_RETURN" and (issue.ticker, issue.session) in mechanical)]
    current.extend(view.issues)
    def key(issue):
        return issue.code, issue.ticker, issue.session, issue.context.get("field")
    remaining_keys = {key(issue) for issue in current if issue.severity == QualitySeverity.BLOCK}
    raw_blocks = [issue for issue in raw.issues if issue.severity == QualitySeverity.BLOCK]
    event_tickers = {action.ticker for action in view.distributions}
    explainable_codes = {"CROSS_SOURCE_OPEN_MISMATCH", "CROSS_SOURCE_CLOSE_MISMATCH",
        "CORPORATE_ACTION_MISMATCH", "CORPORATE_ACTION_VALUE_MISMATCH", "UNCONFIRMED_EXTREME_RETURN"}
    explained = [issue for issue in raw_blocks if key(issue) not in remaining_keys
                 and issue.ticker in event_tickers and issue.code in explainable_codes]
    # Original rejected rows remain available through immutable raw snapshots;
    # each explanation carries the original fingerprint and measured value.
    current.extend(DataQualityIssue(QualitySeverity.WARNING, "VERIFIED_ECONOMIC_ENCODING",
        "Original supplier encoding was reconciled using bound economic evidence.",
        ticker=issue.ticker, session=issue.session, value=issue.value,
        context={"raw_code": issue.code, "raw_issue_fingerprint": issue.fingerprint,
                 "economic_evidence_hash": view.evidence_hash}) for issue in explained)
    blocked = sum(issue.severity == QualitySeverity.BLOCK for issue in current)
    status = DataQualityStatus.BLOCKED if blocked else DataQualityStatus.WARNING if current else DataQualityStatus.TRUSTED
    summary = {"raw_block_count": len(raw_blocks), "explained_block_count": len(explained),
        "remaining_block_count": blocked,
        "raw_issue_fingerprints": [issue.fingerprint for issue in raw_blocks],
        "explained_issue_fingerprints": [issue.fingerprint for issue in explained]}
    digest = hashlib.sha256(json.dumps({"raw_content_hash": raw.content_hash,
        "economic_evidence_hash": view.evidence_hash, "interpreted_content_hash": interpreted.content_hash,
        "status": status.value, "issues": [issue.fingerprint for issue in current]},
        sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return replace(interpreted, status=status, issues=tuple(current), content_hash=digest,
        raw_data_hash=raw.raw_data_hash, economic_evidence_hash=view.evidence_hash,
        economic_issue_summary=summary)


def report_actionable_at(report: DataQualityReport, *, as_of: object, calendar: NyseCalendar | None = None) -> bool:
    """Current-use freshness is separate from an immutable historical QA result."""
    if not report.actionable or report.latest_session is None:
        return False
    calendar = calendar or NyseCalendar()
    return pd.Timestamp(report.latest_session) == calendar.latest_completed_session(pd.Timestamp(as_of))
