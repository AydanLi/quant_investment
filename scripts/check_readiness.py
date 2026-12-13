"""Inspect persisted readiness evidence without writing or granting admission.

This installation intentionally has no live broker path. Local replay never
counts as broker execution evidence, even after its numerical gates pass.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import pandas as pd

from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine

from data.models import DATA_QUALITY_MODEL_VERSION, DataQualityReport
from data.calendar import NyseCalendar
from data.usage import EXPLORATORY_ROLE, LEGACY_ROLE, ORIGINAL_ROLE, evidence_role
from storage.repositories.governance import GovernanceRepository


def quality_breakdown(summary, before_adjudication: int) -> dict:
    """Economic QA adds blocking issues independently of supplier disagreements."""
    if summary is None:
        return {"raw_blocking_issues": before_adjudication, "economically_explained": None,
                "additional_economic_blocks": None, "before_adjudication": before_adjudication}
    raw = int(summary["raw_block_count"])
    explained = int(summary["explained_block_count"])
    added = before_adjudication - (raw - explained)
    if not 0 <= explained <= raw or added < 0:
        raise ValueError("Inconsistent economic block counts.")
    return {"raw_blocking_issues": raw, "economically_explained": explained,
            "additional_economic_blocks": added, "before_adjudication": before_adjudication}


def snapshot_decision_statistics(repository, snapshot_id: int, quality: DataQualityReport) -> dict:
    """Reapply the bound adjudication rules; unknown legacy scope is not approval."""
    from data.quality import config_from_input_contract, summarize_quality_decisions
    from storage.schema import dataset_snapshots
    from sqlalchemy import select
    source_id = quality.source_snapshot_id or snapshot_id
    from data.economic_view import load_economic_view
    view = load_economic_view(repository, source_id)
    sources = {"primary": view.primary, "secondary": view.secondary}
    contract = repository.snapshot_contract(source_id)
    if contract is None:
        raise ValueError("LEGACY_UNBOUND_REASSESSMENT_REQUIRED")
    with repository.engine.connect() as connection:
        row = connection.execute(select(dataset_snapshots).where(dataset_snapshots.c.id == source_id)).mappings().one()
    source_report = DataQualityReport.from_dict(row["quality_json"])
    if source_report.quality_model_version != DATA_QUALITY_MODEL_VERSION:
        raise ValueError("CURRENT_QUALITY_MODEL_REQUALIFICATION_REQUIRED")
    config = config_from_input_contract(contract, db_url=str(repository.engine.url))
    decisions = repository.quality_decisions(source_id)
    if quality.source_snapshot_id is not None:
        from data.quality import apply_data_quality_decisions
        derived = apply_data_quality_decisions(source_report, decisions, source_snapshot_id=source_id,
            primary=sources.get("primary"), secondary=sources.get("secondary"), config=config)
        if derived.decision_set_hash != quality.decision_set_hash:
            raise ValueError("Derived snapshot decision-set hash differs from its source decisions.")
    stats = summarize_quality_decisions(source_report, decisions, source_snapshot_id=source_id,
        primary=sources.get("primary"), secondary=sources.get("secondary"), config=config)
    # A derived publication also needs its own binding and raw identity verified.
    if source_id != snapshot_id:
        view = load_economic_view(repository, snapshot_id)
        contract = repository.snapshot_contract(snapshot_id)
    role = evidence_role((contract, view.binding, view.primary.metadata,
                          [source.metadata for source in view.raw_sources.values()]))
    stats.update(quality_breakdown(source_report.economic_issue_summary, stats["blocked"]))
    stats.update(evidence_role=role, research_only=role != ORIGINAL_ROLE,
                 contract_version=(contract or {}).get("version"))
    return stats


def stage_readiness(facts: dict, blockers: list[str]) -> dict:
    """Report prerequisites for the latest publication, never an authorization."""
    latest = facts["snapshots"][-1] if facts["snapshots"] else {}
    common = [reason for reason in blockers if reason in {
        "SCHEMA_MIGRATION_REQUIRED", "CURRENT_QUALITY_MODEL_REQUALIFICATION_REQUIRED",
    }]
    if latest.get("statistics_state") != "VERIFIED":
        common.append("VERIFIED_SNAPSHOT_EVIDENCE_REQUIRED")
    if latest.get("status") == "BLOCKED" or latest.get("unresolved") or not latest:
        common.append("UNRESOLVED_DATA_QUALITY")
    if latest.get("evidence_role") == EXPLORATORY_ROLE:
        common.append("VERIFIED_UNIVERSE_DATA_REQUIRED")
    formal = common + [reason for reason in blockers if reason in {
        "ACTIONABLE_REQUALIFIED_SNAPSHOT_REQUIRED", "APPROVED_UNIVERSE_REQUIRED",
        "APPROVED_RESEARCH_POLICY_REQUIRED", "VERIFIED_PAYMENT_EVIDENCE_REQUIRED",
    }]
    if (latest.get("contract_version") != "snapshot_input_contract_v2"
            or latest.get("evidence_role") == LEGACY_ROLE):
        formal.append("BOUND_ECONOMIC_CONTRACT_REQUIRED")
    paper = formal + [reason for reason in blockers if reason in {
        "CURRENT_SESSION_DATA_RECHECK_REQUIRED", "NEW_RESEARCH_AND_FROZEN_RUNTIME_REQUIRED",
        "HISTORICAL_ADMISSION_REQUIRED",
    }]
    if latest.get("research_only"):
        paper.append("EXECUTION_SCOPE_REQUIRED")
    return {name: {"ready": not reasons, "blockers": reasons}
            for name, reasons in (("historical_research", common), ("formal_admission", formal),
                                  ("paper_execution", paper))}


def build_readiness_report(database: Path) -> dict[str, object]:
    database = Path(database).resolve(strict=True)
    blockers = []
    facts = {}
    now = datetime.now(timezone.utc)
    config = AlembicConfig(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    head = ScriptDirectory.from_config(config).get_current_head()
    # Do not use the application engine here: it initializes WAL and some
    # callers create tables. This inspection also supports pre-migration DBs.
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
        connection.row_factory = sqlite3.Row
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        revision = (connection.execute("SELECT version_num FROM alembic_version").fetchone()
                    if "alembic_version" in tables else None)
        facts["schema_revision"] = None if revision is None else revision[0]
        if facts["schema_revision"] != head:
            blockers.append("SCHEMA_MIGRATION_REQUIRED")
        snapshots = (connection.execute("SELECT * FROM dataset_snapshots ORDER BY id").fetchall()
                     if "dataset_snapshots" in tables else [])
        snapshot_facts = []
        stats_engine = (create_engine("sqlite://", creator=lambda: sqlite3.connect(database.as_uri() + "?mode=ro", uri=True))
                        if facts["schema_revision"] == head else None)
        try:
            from storage.repositories.trusted_data import TrustedMarketDataRepository
            repository = None if stats_engine is None else TrustedMarketDataRepository(engine=stats_engine)
            for snapshot in snapshots:
                quality = DataQualityReport.from_dict(json.loads(snapshot["quality_json"]))
                observed_blocks = sum(issue.severity.value == "BLOCK" for issue in quality.issues)
                fact = {"id": snapshot["id"], "status": snapshot["status"],
                    "quality_model_version": quality.quality_model_version, "latest_session": quality.latest_session,
                    "stale_sessions": quality.stale_sessions}
                try:
                    if repository is None:
                        raise ValueError("SCHEMA_MIGRATION_REQUIRED")
                    stats = snapshot_decision_statistics(repository, snapshot["id"], quality)
                    fact.update(stats, statistics_state="VERIFIED", unadjudicated_blocking_issues=stats["unreviewed"])
                except (ValueError, KeyError, TypeError) as error:
                    # Keep an upper bound visible; failed verification is never zero issues.
                    fact.update(quality_breakdown(None, observed_blocks))
                    if quality.economic_issue_summary is not None:
                        fact["raw_blocking_issues"] = quality.economic_issue_summary.get("raw_block_count")
                    fact.update(statistics_state="REQUALIFICATION_REQUIRED", statistics_error=str(error),
                        accepted_exception=None, rejected=None, unreviewed=None,
                        unresolved=observed_blocks, unadjudicated_blocking_issues=observed_blocks)
                snapshot_facts.append(fact)
        finally:
            if stats_engine is not None:
                stats_engine.dispose()
        facts["snapshots"] = snapshot_facts
        latest = snapshots[-1] if snapshots else None
        if (latest is None or snapshot_facts[-1]["statistics_state"] != "VERIFIED"
                or not GovernanceRepository._snapshot_is_actionable({
                    **dict(latest), "quality_json": json.loads(latest["quality_json"])})):
            blockers.append("ACTIONABLE_REQUALIFIED_SNAPSHOT_REQUIRED")
        if not snapshot_facts or snapshot_facts[-1]["quality_model_version"] != DATA_QUALITY_MODEL_VERSION:
            blockers.append("CURRENT_QUALITY_MODEL_REQUALIFICATION_REQUIRED")
        # Recompute freshness today instead of trusting an old zero-staleness flag.
        expected_session = str(NyseCalendar().latest_completed_session(pd.Timestamp(now)).date())
        facts["expected_session"] = expected_session
        if not snapshot_facts or snapshot_facts[-1]["latest_session"] != expected_session:
            blockers.append("CURRENT_SESSION_DATA_RECHECK_REQUIRED")
        universes = (connection.execute("SELECT version,status,historical_universe_integrity FROM universe_versions").fetchall()
                     if "universe_versions" in tables else [])
        facts["universes"] = [dict(row) for row in universes]
        if not any(row["status"] == "approved" for row in universes):
            blockers.append("APPROVED_UNIVERSE_REQUIRED")
        if not any(row["status"] == "approved" and row["historical_universe_integrity"] for row in universes):
            blockers.append("HISTORICAL_UNIVERSE_EVIDENCE_REQUIRED")
        policies = (connection.execute("SELECT policy_version,research_family,status FROM research_policies").fetchall()
                    if "research_policies" in tables else [])
        facts["research_policies"] = [dict(row) for row in policies]
        if not any(row["status"] == "approved" for row in policies):
            blockers.append("APPROVED_RESEARCH_POLICY_REQUIRED")
        facts["payment_evidence_count"] = (connection.execute("SELECT COUNT(*) FROM payment_evidence").fetchone()[0]
                                            if "payment_evidence" in tables else 0)
        facts["confirmed_payment_events"] = (connection.execute(
            "SELECT COUNT(*) FROM payment_evidence WHERE status='CONFIRMED' AND id IN "
            "(SELECT MAX(id) FROM payment_evidence GROUP BY event_key)").fetchone()[0]
            if "payment_evidence" in tables and facts["schema_revision"] == head else 0)
        if not facts["confirmed_payment_events"]:
            blockers.append("VERIFIED_PAYMENT_EVIDENCE_REQUIRED")
        facts["payment_evidence_interpretation"] = "Record count is not payment coverage; replay must confirm all held entitlements."
        strategies = (connection.execute("SELECT * FROM strategy_versions WHERE status='frozen'").fetchall()
                      if "strategy_versions" in tables else [])
        verified = []
        facts["frozen_verification_errors"] = {}
        if facts["schema_revision"] == head:
            runtime_engine = create_engine("sqlite://", creator=lambda: sqlite3.connect(database.as_uri() + "?mode=ro", uri=True))
            try:
                governance = GovernanceRepository(engine=runtime_engine)
                for strategy in strategies:
                    try:
                        governance.load_frozen_runtime(strategy["version"])
                        verified.append(strategy["version"])
                    except (KeyError, TypeError, ValueError) as exc:
                        facts["frozen_verification_errors"][strategy["version"]] = str(exc)
            finally:
                runtime_engine.dispose()
        facts["verified_frozen_versions"] = verified
        if not verified:
            blockers.append("NEW_RESEARCH_AND_FROZEN_RUNTIME_REQUIRED")
        for table in ("admission_runs", "paper_cycles", "execution_fills", "validation_runs"):
            facts[table + "_count"] = (connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
                                        if table in tables else 0)
        admitted = (connection.execute("SELECT COUNT(*) FROM admission_runs WHERE status='admitted' AND completed_at IS NOT NULL").fetchone()[0]
                    if "admission_runs" in tables else 0)
        if not admitted:
            blockers.append("HISTORICAL_ADMISSION_REQUIRED")
        facts["validation_runs"] = ([dict(row) for row in connection.execute("SELECT * FROM validation_runs ORDER BY id")]
                                     if "validation_runs" in tables else [])
    blockers.extend(["UNTOUCHED_FORWARD_SAMPLE_REQUIRED", "BROKER_EVIDENCE_REQUIRED", "LIVE_CONNECTIVITY_DISABLED"])
    if facts["schema_revision"] == head and facts["validation_runs"]:
        from research.paper_admission import evaluate_persisted_paper_admission
        engine = create_engine("sqlite://", creator=lambda: sqlite3.connect(database.as_uri() + "?mode=ro", uri=True))
        try:
            facts["forward_evidence"] = [evaluate_persisted_paper_admission(engine, row["id"])
                                         for row in facts["validation_runs"]]
        finally:
            engine.dispose()
    return {"as_of": now.isoformat(), "database": str(database),
            "ready_for_live": False, "blockers": blockers, "facts": facts,
            "stages": stage_readiness(facts, blockers),
            "interpretation": "A read-only prerequisite report, not an admission decision. Local replay is not broker evidence."}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=Path("quant_research.db"))
    args = parser.parse_args()
    report = build_readiness_report(args.database)
    print(json.dumps(report, indent=2, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
