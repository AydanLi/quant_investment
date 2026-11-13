"""Immutable issuer payment evidence for historical research reconstruction."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path

import pandas as pd
from sqlalchemy import select

from data.models import CorporateAction, ProviderPayload
from storage.schema import payment_evidence


def entitlement_hash(action: CorporateAction) -> str:
    return replace(action.normalized(), payment_date=None, payment_source=None).revision_hash


def _utc(value: object) -> pd.Timestamp:
    timestamp = pd.Timestamp(value)
    if pd.isna(timestamp) or timestamp.tzinfo is None:
        raise ValueError("Evidence timestamps must be valid and timezone-aware.")
    return timestamp.tz_convert("UTC")


def record_payment_evidence(
    repository, *, source_snapshot_id: int, event_key: str, payment_date: str | None,
    document_path: str | Path, source_uri: str, recorded_by: str,
    published_at: str | None = None, status: str = "CONFIRMED",
    supersedes_evidence_id: int | None = None,
) -> int:
    """Verify a local issuer document and append evidence; never edit a snapshot."""
    if not recorded_by.strip() or not source_uri.startswith(("https://", "http://")):
        raise ValueError("Issuer evidence requires an operator identity and source URI.")
    if status not in {"CONFIRMED", "REVOKED"}:
        raise ValueError("Payment evidence status must be CONFIRMED or REVOKED.")
    payload = repository.verified_snapshot_sources(source_snapshot_id)["primary"]
    matches = [item.normalized() for item in payload.actions if item.action_key == event_key]
    if len(matches) != 1 or matches[0].action_type != "dividend" or matches[0].status != "active":
        raise ValueError("Payment evidence must identify exactly one active dividend in the source snapshot.")
    action = matches[0]
    if (status == "CONFIRMED" and action.ticker == "XLF"
            and action.ex_date == pd.Timestamp("2016-09-19")):
        raise ValueError("The documented XLF non-cash distribution cannot receive cash dividend payment evidence.")
    if not math.isfinite(action.cash_amount) or action.cash_amount <= 0:
        raise ValueError("Payment evidence requires a positive dividend entitlement.")
    pay_date = None if payment_date is None else pd.Timestamp(payment_date).tz_localize(None).normalize()
    if status == "REVOKED" and payment_date is not None:
        raise ValueError("Revocation removes a payment claim; it cannot specify a payment date.")
    if status == "CONFIRMED" and (pay_date is None or pd.isna(pay_date) or pay_date < action.ex_date):
        raise ValueError("Confirmed payment date must be valid and cannot precede ex-date.")
    recorded_at = datetime.now(timezone.utc)
    publication = None if published_at is None else _utc(published_at)
    if publication is not None and publication > pd.Timestamp(recorded_at):
        raise ValueError("Issuer publication cannot be in the future.")
    document_digest = hashlib.sha256(Path(document_path).read_bytes()).hexdigest()
    evidence = {
        "source_uri": source_uri, "document_sha256": document_digest,
        "publication_time": None if publication is None else publication.isoformat(),
        "knowledge_role": "historical_issuer_publication", "use_scope": "research_only",
        "kind": "ISSUER_SCHEDULE", "allowed_uses": ["HISTORICAL_RESEARCH", "LOCAL_REPLAY"],
        "source_snapshot_id": int(source_snapshot_id),
    }
    economic = {"event_key": action.action_key, "entitlement_hash": entitlement_hash(action),
                "payment_date": None if pay_date is None else str(pay_date.date()),
                "status": status, "document_sha256": document_digest, "source_uri": source_uri,
                "publication_time": evidence["publication_time"], "supersedes_evidence_id": supersedes_evidence_id}
    digest = hashlib.sha256(json.dumps(economic, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    with repository.engine.begin() as connection:
        existing = connection.execute(select(payment_evidence.c.id).where(
            payment_evidence.c.record_hash == digest)).scalar_one_or_none()
        if existing is not None:
            return int(existing)
        prior = connection.execute(select(payment_evidence).where(
            payment_evidence.c.event_key == action.action_key).order_by(payment_evidence.c.id.desc())
        ).mappings().first()
        if prior is not None and supersedes_evidence_id != prior["id"]:
            raise ValueError("Existing payment evidence requires an explicit supersedes_evidence_id.")
        if prior is None and supersedes_evidence_id is not None:
            raise ValueError("Superseded evidence must belong to the same event.")
        values = {key: economic[key] for key in ("event_key", "entitlement_hash", "payment_date", "status", "supersedes_evidence_id")}
        inserted = connection.execute(payment_evidence.insert().values(
            **values, evidence_json=evidence, record_hash=digest,
            recorded_by=recorded_by.strip(), recorded_at=recorded_at.replace(tzinfo=None),
        ))
        return int(inserted.inserted_primary_key[0])


def resolve_payment_evidence(repository, payload: ProviderPayload, *, known_at: object) -> ProviderPayload:
    """Overlay issuer evidence onto a copy for research; record time stays intact."""
    cutoff = _utc(known_at)
    with repository.engine.connect() as connection:
        rows = connection.execute(select(payment_evidence).order_by(payment_evidence.c.id)).mappings().all()
    by_event = {}
    for row in rows:
        evidence = dict(row["evidence_json"])
        if evidence.get("use_scope") != "research_only":
            raise ValueError("Unsupported payment evidence scope.")
        publication = evidence.get("publication_time")
        # A documented publication time supports historical reconstruction.
        # Without it, the first defensible knowledge time is the actual import.
        available = _utc(publication) if publication else pd.Timestamp(row["recorded_at"]).tz_localize("UTC")
        if available <= cutoff:
            by_event[row["event_key"]] = row
    resolved = []
    metadata = {ticker: dict(values) for ticker, values in payload.metadata.items()}
    retrospective_records = []
    for original in payload.actions:
        action = original.normalized()
        row = by_event.get(action.action_key)
        if row is None:
            resolved.append(action)
            continue
        if (row["status"] == "CONFIRMED" and action.ticker == "XLF"
                and action.ex_date == pd.Timestamp("2016-09-19")):
            raise ValueError("Previously recorded XLF non-cash payment evidence requires revocation and replay.")
        if row["entitlement_hash"] != entitlement_hash(action):
            raise ValueError(f"Issuer evidence entitlement changed: {action.action_key}; review and replay required.")
        evidence = dict(row["evidence_json"])
        recorded_at = pd.Timestamp(row["recorded_at"])
        recorded_at = recorded_at.tz_localize("UTC") if recorded_at.tzinfo is None else recorded_at.tz_convert("UTC")
        trace = {
            "event_key": action.action_key, "evidence_id": int(row["id"]),
            "record_hash": row["record_hash"], "status": row["status"],
            "source_snapshot_id": evidence["source_snapshot_id"],
            "document_sha256": evidence["document_sha256"], "source_uri": evidence["source_uri"],
            "publication_time": evidence.get("publication_time"),
            "recorded_at": recorded_at.isoformat(), "selection_known_at": cutoff.isoformat(),
            "supersedes_evidence_id": row["supersedes_evidence_id"],
            "kind": evidence.get("kind", "ISSUER_SCHEDULE" if
                                 evidence.get("knowledge_role") == "historical_issuer_publication" else "UNKNOWN"),
            "recorded_scope": evidence.get("use_scope"),
        }
        trace["allowed_uses"] = (["HISTORICAL_RESEARCH", "LOCAL_REPLAY"]
                                 if trace["kind"] == "ISSUER_SCHEDULE" else [])
        if recorded_at > cutoff:
            retrospective_records.append(trace)
        ticker_metadata = metadata.setdefault(action.ticker, {})
        existing = {item["event_key"]: dict(item) for item in ticker_metadata.get("payment_evidence", ())}
        existing[action.action_key] = trace
        ticker_metadata["payment_evidence"] = [existing[key] for key in sorted(existing)]
        if row["status"] == "REVOKED" or trace["kind"] != "ISSUER_SCHEDULE":
            resolved.append(replace(action, payment_date=None, payment_source=None))
        else:
            resolved.append(replace(action, payment_date=pd.Timestamp(row["payment_date"]),
                                    payment_source="issuer_evidence:" + row["record_hash"]))
    if retrospective_records:
        # This resolver also serves historical-as-of loading. Scope must travel
        # with the payload so a caller cannot turn late imports into paper data.
        provenance = {
            "role": "RESTATED_RESEARCH", "use_scope": "research_only",
            "evidence_known_at": cutoff.isoformat(), "selection_clock": "issuer_publication_or_import",
            "latest_evidence_recorded_at": max(item["recorded_at"] for item in retrospective_records),
            "source_snapshot_ids": sorted({item["source_snapshot_id"] for item in retrospective_records}),
        }
        for ticker in payload.bars:
            metadata.setdefault(ticker, {})["research_restatement"] = provenance
    return replace(payload, actions=tuple(resolved), metadata=metadata)


def require_payment_scope(payload: ProviderPayload | dict, *, use: str, account_ref: str | None = None) -> None:
    """Issuer schedules support local simulation; they are never broker receipts."""
    if use not in {"HISTORICAL_RESEARCH", "LOCAL_REPLAY", "BROKER_ACCOUNT"}:
        raise ValueError("Unknown payment evidence use.")
    metadata = payload.metadata if isinstance(payload, ProviderPayload) else payload
    records = []
    def collect(value):
        if isinstance(value, dict) or hasattr(value, "items"):
            for key, item in value.items():
                if key == "payment_evidence":
                    records.extend(item)
                else:
                    collect(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                collect(item)
    collect(metadata)
    if use == "BROKER_ACCOUNT":
        for record in records:
            if (record.get("kind") != "BROKER_CASH_RECEIPT" or not account_ref
                    or record.get("account_ref") != account_ref or not record.get("movement_id")):
                raise ValueError("Issuer or unknown payment evidence cannot establish actual broker account receipt.")
        if isinstance(payload, ProviderPayload):
            by_event = {record.get("event_key"): record for record in records}
            for action in payload.actions:
                if action.action_type != "dividend":
                    continue
                if action.payment_date is not None and action.action_key not in by_event:
                    raise ValueError("Unknown payment source cannot establish actual broker account receipt.")
