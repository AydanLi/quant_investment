"""Re-run current quality rules on an immutable stored dual-source snapshot."""

from __future__ import annotations

import argparse
from dataclasses import replace
import json
from pathlib import Path

import pandas as pd
from sqlalchemy import select

from config.settings import Config
from data.models import DataQualityReport
from data.quality import (assess_market_data_quality, build_input_contract, assert_config_matches_contract,
                          config_from_input_contract, input_contract_hash, validate_snapshot_storage_payload)
from data.economic_view import build_economic_view, bind_payment_overlay, support_requirements_for_distribution
from data.quality import assess_economic_market_data_quality
from storage.db import create_db_engine, require_migrated_schema
from storage.repositories.trusted_data import TrustedMarketDataRepository
from storage.schema import dataset_snapshots
from storage.repositories.governance import GovernanceRepository


def _database_url(database: str) -> str:
    return database if "://" in database else f"sqlite:///{Path(database).as_posix()}"


def requalify_snapshot(
    repository: TrustedMarketDataRepository,
    source_snapshot_id: int,
    *,
    config: Config | None = None,
    include_payment_evidence: bool = False,
    include_economic_evidence: bool = False,
    evidence_known_at: str | None = None,
) -> tuple[int, DataQualityReport]:
    """Create a new source snapshot; never mutate or inherit old decisions."""
    with repository.engine.connect() as connection:
        source = connection.execute(
            select(dataset_snapshots).where(
                dataset_snapshots.c.id == int(source_snapshot_id)
            )
        ).mappings().one_or_none()
    if source is None:
        raise ValueError(f"Unknown dataset snapshot {source_snapshot_id}.")
    source_report = DataQualityReport.from_dict(source["quality_json"])
    if source_report.source_snapshot_id is not None:
        raise ValueError("A derived adjudicated snapshot cannot be requalified as raw.")
    source_contract = repository.snapshot_contract(source_snapshot_id)
    if source_contract is None:
        if config is None:
            raise ValueError("Legacy unbound snapshot requires an explicit configuration for a new reassessment.")
        contract = build_input_contract(config, purpose="LEGACY_UNBOUND_REASSESSMENT", lineage={
            "source_snapshot_id": int(source_snapshot_id), "source_contract": "UNKNOWN",
            "source_quality_model_version": source_report.quality_model_version})
    else:
        if config is None:
            config = config_from_input_contract(source_contract, db_url=str(repository.engine.url))
        assert_config_matches_contract(config, source_contract)
        contract = build_input_contract(config, purpose=str(source_contract["purpose"]), lineage={
            **dict(source_contract.get("lineage") or {}), "source_snapshot_id": int(source_snapshot_id),
            "source_input_contract_hash": input_contract_hash(source_contract), "operation": "REQUALIFICATION"},
            economic_profile=source_contract.get('economic_view'))

    payloads = repository.verified_snapshot_sources(source_snapshot_id)
    primary = payloads.get("primary")
    secondary = payloads.get("secondary")
    if primary is None or secondary is None:
        raise ValueError("Requalification requires both immutable source roles.")
    validate_snapshot_storage_payload(primary)
    validate_snapshot_storage_payload(secondary)
    if evidence_known_at is not None and not (include_payment_evidence or include_economic_evidence):
        raise ValueError("An evidence cutoff requires payment or economic evidence selection.")
    cutoff = pd.Timestamp(source["as_of"] if evidence_known_at is None else evidence_known_at)
    if pd.isna(cutoff) or cutoff.tzinfo is None or cutoff > pd.Timestamp.now(tz="UTC"):
        raise ValueError("Evidence cutoff must be an explicit, non-future timezone-aware time.")
    evidence = repository.list_economic_evidence() if include_economic_evidence else []
    support = support_requirements_for_distribution(evidence, strategy_tickers=config.universe,
        start=config.start_date, end=config.end_date)
    view = build_economic_view(payloads, evidence, known_at=cutoff, support_requirements=support)
    if include_payment_evidence:
        view = bind_payment_overlay(view, repository, known_at=cutoff)
    profile = {'version': 'economic_view_v1', 'support_requirements': support}
    purpose = contract['purpose']
    if evidence_known_at is not None or view.binding["evidence_mode"] == "RESTATED_RESEARCH":
        purpose = 'RESTATED_RESEARCH'
    contract = build_input_contract(config, purpose=purpose, lineage=contract.get('lineage'), economic_profile=profile)

    required = sorted(
        set(config.universe + [config.benchmark, config.fear_gauge])
    )
    missing = sorted(set(required) - set(primary.bars))
    if missing:
        raise ValueError(
            "Stored snapshot is missing configured tickers; a new download is required: " + ", ".join(missing)
        )
    report = assess_economic_market_data_quality(
        view,
        required_tickers=required,
        config=config,
        as_of=pd.Timestamp(source["as_of"]),
        input_contract=contract,
    )
    source_by_ticker = {
        ticker: str(primary.metadata.get(ticker, {}).get("source", primary.source))
        for ticker in primary.bars
    }
    snapshot_id = repository.create_snapshot(
        report,
        as_of=str(source["as_of"]),
        start_date=source["start_date"],
        end_date=source["end_date"],
        bars=primary.bars,
        actions=primary.actions,
        source_by_ticker=source_by_ticker,
        secondary_payload=secondary,
        primary_metadata=primary.metadata,
        input_contract=contract,
        ingestion_attempt_id=source.get("ingestion_attempt_id"),
        economic_binding=view.binding,
    )
    return snapshot_id, report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", default="quant_research.db")
    parser.add_argument("--source-snapshot-id", required=True, type=int)
    parser.add_argument("--include-payment-evidence", action="store_true")
    parser.add_argument('--include-economic-evidence', action='store_true')
    parser.add_argument("--evidence-known-at", help="Explicit retrospective research cutoff; never historical forward evidence.")
    parser.add_argument("--universe-version", help="Explicit stored universe for legacy unbound data; known contracts must match.")
    args = parser.parse_args()

    engine = create_db_engine(_database_url(args.database))
    require_migrated_schema(engine)
    repository = TrustedMarketDataRepository(engine=engine)
    with engine.connect() as connection:
        row = connection.execute(
            select(
                dataset_snapshots.c.start_date,
                dataset_snapshots.c.end_date,
            ).where(dataset_snapshots.c.id == args.source_snapshot_id)
        ).one_or_none()
    if row is None:
        raise SystemExit(f"Unknown dataset snapshot {args.source_snapshot_id}.")
    contract = repository.snapshot_contract(args.source_snapshot_id)
    if contract is None and args.universe_version is None:
        raise SystemExit("Legacy unbound snapshot requires --universe-version for a new, explicitly bound reassessment.")
    if contract is not None:
        config = config_from_input_contract(contract, db_url=_database_url(args.database))
        if args.universe_version is not None and args.universe_version != config.universe_version:
            raise SystemExit("A different universe requires a new download, not relabeling an existing snapshot.")
    else:
        base = Config(start_date=row.start_date or "2006-01-01", end_date=row.end_date,
                      db_url=_database_url(args.database))
        config = GovernanceRepository(engine=engine).config_for_universe(
            args.universe_version, base_config=base, require_approved=False)
    snapshot_id, report = requalify_snapshot(
        repository,
        args.source_snapshot_id,
        config=config,
        include_payment_evidence=args.include_payment_evidence,
        include_economic_evidence=args.include_economic_evidence,
        evidence_known_at=args.evidence_known_at,
    )
    old_actions = {item.action_key: item for item in repository.load_snapshot(args.source_snapshot_id).actions}
    from data.economic_view import load_economic_view
    view = load_economic_view(repository, snapshot_id)
    new_payload = view.primary
    new_actions = new_payload.actions
    restatements = [metadata["research_restatement"] for metadata in new_payload.metadata.values()
                    if metadata.get("research_restatement")]
    research_restatement = restatements[0] if restatements else None
    affected = [item.ex_date for item in new_actions
                if item.action_key in old_actions and item.revision_hash != old_actions[item.action_key].revision_hash]
    affected.extend(item.ex_date for item in view.distributions)
    restated = bool(research_restatement) or view.binding['evidence_mode'] == 'RESTATED_RESEARCH'
    print(
        json.dumps(
            {
                "source_snapshot_id": args.source_snapshot_id,
                "new_snapshot_id": snapshot_id,
                "status": report.status.value,
                "raw_data_hash": report.raw_data_hash,
                "actionable": report.actionable,
                "decisions_inherited": False,
                "research_role": "RESTATED_RESEARCH" if restated else repository.snapshot_contract(snapshot_id)['purpose'],
                "evidence_known_at": view.binding['known_at'],
                "latest_evidence_recorded_at": None if research_restatement is None else research_restatement.get("latest_evidence_recorded_at"),
                "earliest_affected_ex_date": None if not affected else str(min(affected).date()),
                "requires_replay_before_ex_date": bool(affected),
                "historical_forward_evidence": (not restated
                    and repository.snapshot_contract(snapshot_id)["purpose"] not in
                        {"LEGACY_UNBOUND_REASSESSMENT", "RESTATED_RESEARCH"}),
                "input_contract_hash": report.input_contract_hash,
                "input_purpose": repository.snapshot_contract(snapshot_id)["purpose"],
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0 if report.actionable else 2


if __name__ == "__main__":
    raise SystemExit(main())
