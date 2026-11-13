"""Limited, explicit evidence dependencies for immutable QA decision reuse."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import json

import pandas as pd
import pandas_market_calendars
from sqlalchemy import select

from config.settings import Config
from data.calendar import NyseCalendar
from data.models import DATA_QUALITY_MODEL_VERSION, RAW_DATA_HASH_MODEL_VERSION, DataQualityDecision, DataQualityReport
from data.quality import dataset_content_hash
from storage.schema import data_quality_decisions, dataset_snapshots


DEPENDENCY_MODEL = "issue_evidence_v2"
REUSABLE_CODES = {
    "CROSS_SOURCE_CLOSE_MISMATCH", "CROSS_SOURCE_OPEN_MISMATCH",
    "CORPORATE_ACTION_MISMATCH", "CORPORATE_ACTION_VALUE_MISMATCH",
    "UNCONFIRMED_EXTREME_RETURN",
}
THRESHOLDS = ("source_warning_bps", "source_block_bps", "unconfirmed_return_threshold")


def economic_dependency_sources(repository, snapshot_id: int) -> dict:
    """Attach scoped interpretation dependencies to verified original sources."""
    payloads = repository.verified_snapshot_sources(snapshot_id)
    binding = repository.load_economic_view_binding(snapshot_id)
    if binding is None:
        return payloads
    records = binding.get("evidence_records", ())
    result = {}
    for role, payload in payloads.items():
        metadata = {ticker: dict(value) for ticker, value in payload.metadata.items()}
        for ticker in payload.bars:
            relevant = [record for record in records if record["terms_json"].get("ticker") == ticker
                        and record["kind"] in {"SECURITY_DISTRIBUTION", "PRICE_BASIS"}]
            if not relevant:
                continue
            metadata.setdefault(ticker, {})["economic_dependencies"] = {
                "version": "economic_issue_evidence_v1", "view_version": binding["version"],
                "signal_model": binding["signal_model"],
                "evidence_revisions": [{"id": record["id"], "revision_hash": record["revision_hash"],
                                        "record_hash": record.get("record_hash")} for record in relevant],
                "recipients": [{"ticker": record["terms_json"]["recipient_ticker"],
                                "ex_date": record["terms_json"]["ex_date"]} for record in relevant
                               if record["kind"] == "SECURITY_DISTRIBUTION"],
                "source_action_keys": sorted({key for record in relevant
                    if record["kind"] == "PRICE_BASIS" and record["terms_json"].get("role") == role
                    for key in record["terms_json"].get("source_action_keys", ())}),
            }
        result[role] = replace(payload, metadata=metadata)
    return result


def decision_dependency_spec(decision: DataQualityDecision, config: Config) -> dict:
    if decision.issue_code not in REUSABLE_CODES:
        raise ValueError("This issue type has no approved reusable dependency rule.")
    document_hash = decision.evidence.get("document_sha256")
    if (not isinstance(document_hash, str) or len(document_hash) != 64
            or any(char not in "0123456789abcdef" for char in document_hash)):
        raise ValueError("Reusable decisions require the reviewed evidence document_sha256.")
    return {
        "version": DEPENDENCY_MODEL, "quality_model_version": DATA_QUALITY_MODEL_VERSION,
        "raw_hash_model": RAW_DATA_HASH_MODEL_VERSION,
        "calendar_version": pandas_market_calendars.__version__,
        "ticker": decision.ticker, "start_date": decision.start_date, "end_date": decision.end_date,
        "issue_code": decision.issue_code,
        "normalization": decision.to_dict(include_hash=False)["normalization_json"],
        "review_evidence": decision.to_dict(include_hash=False)["evidence_json"],
        "disposition": decision.disposition.value,
        "thresholds": {name: getattr(config, name) for name in THRESHOLDS},
    }


def dependency_hash(spec: dict, payloads: dict) -> str:
    if spec.get("version") != DEPENDENCY_MODEL:
        raise ValueError("Unsupported QA dependency model.")
    if set(payloads) != {"primary", "secondary"}:
        raise ValueError("Reusable adjudications require both immutable sources.")
    calendar = NyseCalendar()
    start = calendar.previous_session(spec["start_date"])
    end = pd.Timestamp(spec["end_date"])
    bounded = spec["normalization"].get("kind") == "bounded_close_factor"
    if bounded:
        end = calendar.next_session(end)
    field = "Open" if spec["issue_code"] == "CROSS_SOURCE_OPEN_MISMATCH" else "Close"
    evidence = {"spec": spec, "roles": {}}
    for role, payload in sorted(payloads.items()):
        ticker = spec["ticker"]
        frame = payload.bars.get(ticker)
        if frame is None or field not in frame:
            raise ValueError("Dependency source lacks the adjudicated price field.")
        relevant = []
        for raw in payload.actions:
            action = raw.normalized()
            if action.ticker != ticker:
                continue
            # Future splits change the normalized historical share basis.
            if (action.action_type == "split" and action.ex_date > start) or start <= action.ex_date <= end:
                # Price/action comparison rules do not consume payment metadata.
                relevant.append(replace(action, payment_date=None, payment_source=None))
        metadata = payload.metadata.get(ticker, {})
        evidence["roles"][role] = {
            "source": payload.source,
            "price_split_basis": metadata.get("price_split_basis", "unknown"),
            "dividend_split_basis": metadata.get("dividend_split_basis", "unknown"),
            "data": dataset_content_hash({ticker: frame.loc[start:end, [field]]}, relevant,
                                         source=payload.source, hash_model=RAW_DATA_HASH_MODEL_VERSION),
        }
        economic = metadata.get("economic_dependencies")
        if economic is not None:
            referenced = {item.action_key: item.normalized() for item in payload.actions}
            supplier_events = []
            for key in economic["source_action_keys"]:
                if key not in referenced:
                    raise ValueError("Economic dependency supplier event is missing.")
                supplier_events.append({"key": key, "revision_hash": referenced[key].revision_hash})
            recipient_rows = []
            for recipient in economic["recipients"]:
                child = payload.bars.get(recipient["ticker"])
                if child is None:
                    raise ValueError("Economic dependency recipient quotes are missing.")
                ex_date = pd.Timestamp(recipient["ex_date"])
                previous = calendar.previous_session(ex_date)
                dates = child.index[(child.index >= start) & (child.index <= end)].union(
                    child.index[(child.index >= previous) & (child.index <= ex_date)])
                recipient_rows.append({"ticker": recipient["ticker"], "ex_date": recipient["ex_date"],
                    "data": dataset_content_hash({recipient["ticker"]: child.loc[dates]}, (), source=payload.source)})
            evidence["roles"][role]["economic_dependencies"] = {"policy": economic,
                "supplier_events": supplier_events, "recipient_rows": recipient_rows}
    return hashlib.sha256(json.dumps(evidence, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def bind_decision_dependencies(repository, decision: DataQualityDecision, *, config: Config) -> DataQualityDecision:
    with repository.engine.connect() as connection:
        quality = connection.execute(select(dataset_snapshots.c.quality_json).where(
            dataset_snapshots.c.id == decision.source_snapshot_id)).scalar_one()
    if quality.get("quality_model_version") != DATA_QUALITY_MODEL_VERSION or quality.get("raw_hash_model") != RAW_DATA_HASH_MODEL_VERSION:
        raise ValueError("Reusable decisions require a newly assessed current-model snapshot.")
    spec = decision_dependency_spec(decision, config)
    digest = dependency_hash(spec, economic_dependency_sources(repository, decision.source_snapshot_id))
    return replace(decision, dependency_spec=spec, dependency_hash=digest)


def inherit_quality_decisions(repository, source_snapshot_id: int, *, config: Config) -> list[dict]:
    """Create new decisions when dependencies match; never rewrite old approval."""
    with repository.engine.connect() as connection:
        quality = connection.execute(select(dataset_snapshots.c.quality_json).where(
            dataset_snapshots.c.id == source_snapshot_id)).scalar_one()
        old_rows = connection.execute(select(data_quality_decisions).where(
            data_quality_decisions.c.source_snapshot_id != source_snapshot_id,
        ).order_by(data_quality_decisions.c.id.desc())).mappings().all()
    report = DataQualityReport.from_dict(quality)
    if report.quality_model_version != DATA_QUALITY_MODEL_VERSION or report.raw_hash_model != RAW_DATA_HASH_MODEL_VERSION:
        raise ValueError("Legacy QA cannot be upgraded by inheriting adjudications.")
    payloads = economic_dependency_sources(repository, source_snapshot_id)
    existing = {item.issue_fingerprint for item in repository.quality_decisions(source_snapshot_id)}
    outcomes = []
    inherited_decisions = []
    inherited_outcomes = []
    for issue in report.issues:
        if issue.severity.value != "BLOCK" or issue.fingerprint in existing:
            continue
        for row in old_rows:
            old = DataQualityDecision.from_record(row)
            if old.issue_code != issue.code or old.ticker != issue.ticker or issue.session is None:
                continue
            if not old.start_date <= issue.session <= old.end_date:
                continue
            if old.dependency_spec is None:
                outcomes.append({"issue_fingerprint": issue.fingerprint, "from_decision_id": row["id"],
                                 "status": "manual_review_required", "reason": "snapshot_only_decision"})
                break
            if old.decision_hash != row["decision_hash"]:
                raise ValueError("Stored adjudication hash no longer matches its immutable content.")
            expected = decision_dependency_spec(old, config)
            stored = old.to_dict(include_hash=False)["dependency_spec_json"]
            if stored != expected or dependency_hash(expected, payloads) != old.dependency_hash:
                outcomes.append({"issue_fingerprint": issue.fingerprint, "from_decision_id": row["id"],
                                 "status": "invalidated", "reason": "evidence_or_policy_changed"})
                # A newer reviewed decision takes precedence over older decisions.
                break
            inherited = replace(old, source_snapshot_id=source_snapshot_id,
                issue_fingerprint=issue.fingerprint, raw_data_hash=report.raw_data_hash,
                decided_by="system:dependency_inheritance", decided_at=datetime.now(timezone.utc),
                inherited_from_decision_id=int(row["id"]))
            outcome = {"issue_fingerprint": issue.fingerprint, "from_decision_id": row["id"], "status": "inherited"}
            inherited_decisions.append(inherited)
            inherited_outcomes.append(outcome)
            outcomes.append(outcome)
            break
    if inherited_decisions:
        identifiers = repository.save_quality_decisions(inherited_decisions)
        for outcome, identifier in zip(inherited_outcomes, identifiers):
            outcome["decision_id"] = identifier
    return outcomes
