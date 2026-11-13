"""Export immutable snapshot issues and original values through read-only SQLite."""
from __future__ import annotations

import argparse
from bisect import bisect_left
from collections import Counter, defaultdict
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3

import pandas as pd

from data.calendar import NyseCalendar
from data.models import DataQualityReport


def export_snapshot_issues(database: Path, snapshot_id: int, *, severity: str = "BLOCK",
                           as_of: str | None = None) -> dict:
    if severity not in {"BLOCK", "WARNING", "INFO", "ALL"}:
        raise ValueError("Unsupported issue severity.")
    at = pd.Timestamp(as_of or datetime.now(timezone.utc))
    if pd.isna(at) or at.tzinfo is None:
        raise ValueError("Export as_of must include a timezone.")
    path = Path(database).resolve(strict=True)
    with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as connection:
        connection.row_factory = sqlite3.Row
        snapshot = connection.execute("SELECT * FROM dataset_snapshots WHERE id = ?", (snapshot_id,)).fetchone()
        if snapshot is None:
            raise ValueError(f"Unknown dataset snapshot {snapshot_id}.")
        snapshot = dict(snapshot)
        raw_bars = [dict(row) for row in connection.execute(
            "SELECT * FROM dataset_snapshot_bars WHERE snapshot_id = ? ORDER BY ticker, role, date", (snapshot_id,))]
        raw_actions = [dict(row) for row in connection.execute(
            "SELECT * FROM dataset_snapshot_actions WHERE snapshot_id = ? ORDER BY ticker, role, ex_date", (snapshot_id,))]
        decisions = [dict(row) for row in connection.execute(
            "SELECT issue_fingerprint, disposition, id FROM data_quality_decisions WHERE source_snapshot_id = ? ORDER BY id", (snapshot_id,))]
    report = DataQualityReport.from_dict(json.loads(snapshot["quality_json"]))
    adjudicated = set(report.adjudicated_issue_fingerprints)
    decisions_by_issue = {row["issue_fingerprint"]: row for row in decisions}
    bars = {}
    sessions = defaultdict(list)
    for row in raw_bars:
        bars[(row["ticker"], row["role"], row["date"])] = row
        sessions[(row["ticker"], row["role"])].append(row["date"])
    actions = defaultdict(list)
    for row in raw_actions:
        actions[(row["ticker"], row["role"], row["ex_date"])].append(row)
    issues = []
    groups = defaultdict(list)
    for issue in report.to_dict()["issues"]:
        if severity != "ALL" and issue["severity"] != severity:
            continue
        ticker, session = issue["ticker"], issue["session"]
        raw_values = {}
        for role in ("primary", "secondary"):
            dates = sessions[(ticker, role)]
            position = bisect_left(dates, session) if session is not None else 0
            previous = dates[position - 1] if position else None
            raw_values[role] = {"source": snapshot[f"{role}_source"],
                "bar": bars.get((ticker, role, session)),
                "previous_bar": bars.get((ticker, role, previous)),
                "actions": actions[(ticker, role, session)]}
        issues.append({**issue, "raw_values": raw_values, "materialized_adjudication": issue["fingerprint"] in adjudicated,
                       "recorded_decision": decisions_by_issue.get(issue["fingerprint"])})
        groups[(issue["code"], ticker or "ALL")].append(session)
    grouped = [{"code": code, "ticker": ticker, "count": len(dates),
                "start_date": min((date for date in dates if date), default=None),
                "end_date": max((date for date in dates if date), default=None)}
               for (code, ticker), dates in sorted(groups.items())]
    payment_coverage = {}
    for role in ("primary", "secondary"):
        dividends = [row for row in raw_actions if row["role"] == role and row["action_type"] == "dividend"]
        covered = sum(bool(row.get("payment_date") and row.get("payment_source")) for row in dividends)
        payment_coverage[role] = {"dividend_records": len(dividends), "with_payment_evidence": covered,
                                  "without_payment_evidence": len(dividends) - covered}
    calendar = NyseCalendar()
    expected = calendar.latest_completed_session(at)
    return {"export_version": "snapshot_issue_export_v1", "exported_at": datetime.now(timezone.utc).isoformat(),
        "snapshot_id": snapshot_id, "snapshot_status": snapshot["status"], "raw_data_hash": report.raw_data_hash,
        "raw_hash_model": report.raw_hash_model, "quality_model_version": report.quality_model_version,
        "input_contract_hash": snapshot.get("input_contract_hash"),
        "source_metadata": json.loads(snapshot.get("source_metadata_json") or "null"),
        "raw_hash_verification": "NOT_RUN_EXPORT_ONLY",
        "freshness": {"evaluated_at": at.isoformat(), "expected_session": str(expected.date()),
                      "latest_session": report.latest_session,
                      "current": report.latest_session == str(expected.date())},
        "payment_coverage": payment_coverage,
        "summary": {"issue_count": len(issues), "unresolved_count": sum(not row["materialized_adjudication"] for row in issues),
                    "by_code": dict(Counter(row["code"] for row in issues)),
                    "by_ticker": dict(Counter(row["ticker"] or "ALL" for row in issues)), "groups": grouped},
        "issues": issues}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=Path("quant_research.db"))
    parser.add_argument("--snapshot-id", type=int, required=True)
    parser.add_argument("--severity", choices=("BLOCK", "WARNING", "INFO", "ALL"), default="BLOCK")
    parser.add_argument("--as-of", help="Timezone-aware freshness evaluation time; defaults to actual UTC time.")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.resolve() == args.database.resolve():
        raise ValueError("Export output cannot overwrite the database.")
    result = export_snapshot_issues(args.database, args.snapshot_id, severity=args.severity, as_of=args.as_of)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    print(json.dumps({"snapshot_id": args.snapshot_id, "output": str(args.output.resolve()),
                      "issue_count": result["summary"]["issue_count"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
