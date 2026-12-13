"""Export a read-only shadow-account restatement; never rewrite actual fills."""
from __future__ import annotations

import argparse
from datetime import timezone
import json
from pathlib import Path
import sqlite3
from math import isclose

import pandas as pd
from sqlalchemy import create_engine, select

from data.economic_view import load_economic_view
from data.models import DATA_QUALITY_MODEL_VERSION, DataQualityReport, DataQualityStatus, QualitySeverity
from research.account_replay import replay_recorded_fills
from research.runtime import canonical_hash
from execution.validation import finite_number
from storage.repositories.trusted_data import TrustedMarketDataRepository
from storage.schema import (dataset_snapshots, execution_fills, order_intents, paper_accounts,
                            paper_account_closes, paper_account_actions, paper_cash_movements)


def _verify_original_journal(account, inception, fills, action_events, movements) -> None:
    """Reconcile original facts before applying any revised payment evidence.

    Order counters alone cannot detect an entirely missing order and its fills.
    The persisted account is an independent checkpoint of positions, net cash,
    receivables and commissions. Revised shadow cash is deliberately not used.
    """
    quantities = {}
    action_state = {}
    cash, commission, receivable = float(inception["nav"]), 0., 0.
    for fill in fills:
        if fill["side"] not in {"BUY", "SELL"}:
            raise ValueError("Original fill journal has an invalid side.")
        signed = float(fill["quantity"]) * (1. if fill["side"] == "BUY" else -1.)
        quantities[fill["ticker"]] = quantities.get(fill["ticker"], 0.) + signed
        cash -= signed * float(fill["price"]) + float(fill["commission"])
        commission += float(fill["commission"])
    for event in action_events:
        delta = dict(event["payload_json"])
        action_state = dict(delta.get("state_after") or {})
        cash += float(delta.get("settled_cash_change", 0.))
        receivable += float(delta.get("receivable_change", 0.))
        for ticker, change in dict(delta.get("quantities_delta") or {}).items():
            quantities[ticker] = quantities.get(ticker, 0.) + float(change)
    positions = dict(account["positions_json"] or {})
    actual_quantities = {ticker: float(position["quantity"]) for ticker, position in positions.items() if ticker != "_meta"}
    actual_cash = float(account["settled_cash"]) + sum(float(m["amount"]) for m in movements if m["status"] == "PENDING")
    state = dict(account["accounting_state_json"] or {})
    # Security entitlements change only through company-action journal events.
    # Missing legacy security fields attest to no such facts, not an exemption.
    for field in ("security_receivables", "security_deliveries", "security_cash_substitutions"):
        if list(action_state.get(field) or ()) != list(state.get(field) or ()):
            raise ValueError(f"Incomplete original journal: {field} checkpoint does not reconcile to recorded actions.")
    actual_receivable = sum(float(item["amount"]) for item in state.get("receivables", ()))
    actual_commission = float(dict(positions.get("_meta") or {}).get("total_commission", 0.))
    comparisons = [(cash, actual_cash), (commission, actual_commission), (receivable, actual_receivable)]
    comparisons.extend((quantities.get(t, 0.), actual_quantities.get(t, 0.)) for t in set(quantities) | set(actual_quantities))
    if any(not isclose(expected, actual, rel_tol=1e-10, abs_tol=1e-6) for expected, actual in comparisons):
        raise ValueError("Incomplete original journal: account checkpoint does not reconcile to recorded cash, positions, receivables and fees.")


def build_shadow_report(engine, *, account_ref: str, snapshot_id: int, end_session: str) -> dict:
    repository = TrustedMarketDataRepository(engine=engine)
    with engine.connect() as conn:
        snapshot = conn.execute(select(dataset_snapshots).where(
            dataset_snapshots.c.id == snapshot_id)).mappings().one()
    quality = snapshot["quality_json"]
    assessment = DataQualityReport.from_dict(quality)
    # Reconciled supplier encodings can carry warnings. Only the historical
    # shadow calculation may inspect them. Preserve all other quality gates.
    warning = assessment.status == DataQualityStatus.WARNING
    accepted = (set(assessment.adjudicated_issue_fingerprints)
                if assessment.status == DataQualityStatus.TRUSTED_WITH_EXCEPTIONS else set())
    if (snapshot["status"] != assessment.status.value
            or snapshot["content_hash"] != assessment.content_hash
            or assessment.quality_model_version != DATA_QUALITY_MODEL_VERSION
            or assessment.stale_sessions != 0
            or not (assessment.actionable or warning)
            or any(issue.severity == QualitySeverity.BLOCK and issue.fingerprint not in accepted
                   for issue in assessment.issues)):
        raise ValueError("Shadow replay requires current, zero-staleness quality without unresolved blocks.")
    view = load_economic_view(repository, snapshot_id, use="HISTORICAL_RESEARCH",
                              require_actionable=not warning, account_ref=account_ref)
    if view.issues:
        raise ValueError("Shadow replay requires resolved economic evidence.")
    source = view.primary
    with engine.connect() as conn:
        if engine.dialect.name == "sqlite":
            conn.exec_driver_sql("BEGIN")  # One consistent read view of the mutable journal.
        account = conn.execute(select(paper_accounts).where(
            paper_accounts.c.environment == "PAPER", paper_accounts.c.account_ref == account_ref)).mappings().one()
        inception = conn.execute(select(paper_account_closes).where(
            paper_account_closes.c.account_id == account["id"],
            paper_account_closes.c.baseline_kind == "INCEPTION")).mappings().one_or_none()
        if inception is None:
            raise ValueError("Shadow replay requires an immutable cash inception record.")
        ambiguous = conn.execute(select(order_intents.c.id).where(
            order_intents.c.environment == "PAPER", order_intents.c.strategy_version == account["strategy_version"],
            order_intents.c.account_id.is_(None), order_intents.c.filled_quantity > 0)).first()
        if ambiguous is not None:
            raise ValueError("Legacy filled orders lack account identity; independent ownership evidence is required.")
        rows = conn.execute(select(execution_fills, order_intents.c.ticker, order_intents.c.side)
            .join(order_intents, execution_fills.c.order_intent_id == order_intents.c.id)
            .where(order_intents.c.account_id == account["id"], execution_fills.c.environment == "PAPER")
            .order_by(execution_fills.c.filled_at, execution_fills.c.id)).mappings().all()
        orders = conn.execute(select(order_intents).where(order_intents.c.account_id == account["id"])).mappings().all()
        actual_quantities = {}
        for row in rows:
            oid = row["order_intent_id"]
            actual_quantities[oid] = actual_quantities.get(oid, 0.) + finite_number(row["quantity"], "recorded fill quantity", positive=True)
        for order in orders:
            approved = finite_number(order["quantity"], "approved quantity", positive=True)
            filled = finite_number(order["filled_quantity"], "cumulative fill quantity", nonnegative=True)
            if filled > approved + 1e-8 or not isclose(actual_quantities.get(order["id"], 0.), filled, abs_tol=1e-8, rel_tol=1e-10):
                raise ValueError("Incomplete fill journal: actual fills do not match the order cumulative quantity.")
        action_events = conn.execute(select(paper_account_actions).where(
            paper_account_actions.c.account_id == account["id"])
            .order_by(paper_account_actions.c.id)).mappings().all()
        movements = conn.execute(select(paper_cash_movements).where(
            paper_cash_movements.c.account_id == account["id"])).mappings().all()
        _verify_original_journal(account, inception, rows, action_events, movements)
    fills = []
    for row in rows:
        at = pd.Timestamp(row["filled_at"].replace(tzinfo=timezone.utc))
        if at.tz_convert("America/New_York").date() > pd.Timestamp(end_session).date():
            continue
        if row["filled_at"] < inception["closed_at"]:
            raise ValueError("A recorded fill predates the immutable account inception.")
        fills.append({"fill_id": str(row["id"]), "ticker": row["ticker"], "side": row["side"],
                      "quantity": row["quantity"], "price": row["price"], "commission": row["commission"],
                      "filled_at": at.isoformat(), "settlement_date": row["settlement_date"]})
    prices = pd.DataFrame({ticker: frame["Close"] for ticker, frame in source.bars.items()})
    report = replay_recorded_fills(initial_cash=inception["nav"], start_session=inception["session"],
                                  end_session=end_session, raw_close_prices=prices,
                                  actions=source.actions, fills=fills, account_ref=account_ref,
                                  security_cash_substitutions=view.cash_substitutions)
    report.update(source_account_ref=account_ref, source_account_version=account["version"],
                  diagnostic_only=True, actionable=False, quality_status=assessment.status.value,
                  warning_codes=sorted({issue.code for issue in assessment.issues
                                        if issue.severity == QualitySeverity.WARNING}),
                  dataset_snapshot_id=snapshot_id, dataset_content_hash=quality["content_hash"],
                  raw_data_hash=quality["raw_data_hash"], source_metadata=dict(source.metadata),
                  economic_view_version=view.binding["version"], economic_evidence_hash=view.evidence_hash,
                  economic_evidence_mode=view.binding["evidence_mode"],
                  original_account_unchanged=True, original_journal_reconciled=True)
    report["report_hash"] = canonical_hash(report)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=Path("quant_research.db"))
    parser.add_argument("--account-ref", required=True)
    parser.add_argument("--snapshot-id", required=True, type=int)
    parser.add_argument("--end-session", required=True)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    database = args.database.resolve(strict=True)
    # No application connection hooks or write transaction in a restatement.
    engine = create_engine("sqlite://", creator=lambda: sqlite3.connect(database.as_uri() + "?mode=ro", uri=True))
    try:
        report = build_shadow_report(engine, account_ref=args.account_ref,
                                     snapshot_id=args.snapshot_id, end_session=args.end_session)
        with args.output.open("x", encoding="utf-8") as destination:
            json.dump(report, destination, ensure_ascii=False, indent=2, allow_nan=False)
        print(json.dumps({"output": str(args.output.resolve()), "report_hash": report["report_hash"],
                          "evidence_role": report["evidence_role"]}))
    finally:
        engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
