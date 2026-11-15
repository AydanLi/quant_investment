"""Export the 32 selected cases from immutable, read-only baseline evidence."""
from __future__ import annotations

import csv
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3

from sqlalchemy import create_engine

from storage.repositories.trusted_data import TrustedMarketDataRepository


ROOT = Path(__file__).resolve().parents[3]
OUTPUT = Path(__file__).resolve().parent
DATES = {"2008-12-16", "2010-03-19"}
FIELDS = ("Open", "High", "Low", "Close", "Volume")


def captured_row(frame: dict, session: str, ticker: str | None = None) -> dict:
    """Keep the actual library result, including its original column labels."""
    positions = [index for index, value in enumerate(frame["index"])
                 if value["value"][:10] == session]
    if len(positions) != 1:
        raise ValueError(f"Expected exactly one captured row for {ticker} on {session}.")
    values = frame["rows"][positions[0]]
    result = {}
    for column, value in zip(frame["columns"], values, strict=True):
        if isinstance(column, list):
            if ticker not in column:
                continue
            label = next(part for part in column if part != ticker)
        else:
            label = column
        result[label] = value
    return result


def write_json(filename: str, value: object) -> None:
    with (OUTPUT / filename).open("x", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)


def main() -> None:
    database = ROOT / "quant_research.db"
    baseline_csv = ROOT / "reports/round4_evidence/snapshot_7_pending_review.csv"
    with baseline_csv.open(encoding="utf-8-sig", newline="") as stream:
        selected = [row for row in csv.DictReader(stream)
                    if row["session"] in DATES
                    and row["issue_code"] == "CROSS_SOURCE_OPEN_MISMATCH"
                    and row["classification"] == "SUPPLIER_PRICE_RECONCILIATION_REQUIRED"
                    and float(row["secondary_open"]) == float(row["secondary_close"])]
    selected.sort(key=lambda row: (row["session"], row["ticker"]))
    assert len(selected) == len({row["issue_fingerprint"] for row in selected}) == 32
    assert all(sum(row["session"] == session for row in selected) == 16 for session in DATES)

    engine = create_engine("sqlite://", creator=lambda: sqlite3.connect(
        database.as_uri() + "?mode=ro", uri=True))
    repository = TrustedMarketDataRepository(engine=engine)
    try:
        # Both methods verify their immutable hashes before returning content.
        source_payloads = repository.verified_snapshot_sources(7)
        attempt = repository.load_ingestion_attempt(1)
    finally:
        engine.dispose()

    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("BEGIN")
        snapshot = dict(connection.execute(
            "SELECT id,as_of,quality_json,ingestion_attempt_id FROM dataset_snapshots WHERE id=7").fetchone())
        quality = json.loads(snapshot["quality_json"])
        cases = []
        for item in selected:
            ticker, session = item["ticker"], item["session"]
            roles = {}
            for role in ("primary", "secondary"):
                bar = dict(connection.execute(
                    "SELECT date,open,high,low,close,volume FROM dataset_snapshot_bars "
                    "WHERE snapshot_id=7 AND ticker=? AND role=? AND date=?",
                    (ticker, role, session)).fetchone())
                previous = connection.execute(
                    "SELECT date,open,high,low,close,volume FROM dataset_snapshot_bars "
                    "WHERE snapshot_id=7 AND ticker=? AND role=? AND date<? ORDER BY date DESC LIMIT 1",
                    (ticker, role, session)).fetchone()
                actions = [dict(row) for row in connection.execute(
                    "SELECT ex_date,action_type,cash_amount,split_factor,status,source FROM dataset_snapshot_actions "
                    "WHERE snapshot_id=7 AND ticker=? AND role=? AND (ex_date=? OR action_type='split') "
                    "ORDER BY ex_date,action_type", (ticker, role, session))]
                capture = attempt["sources"][role]["capture"]
                parsed_original = captured_row(capture["bars"][ticker], session)
                assert all(parsed_original[field] == bar[field.lower()] for field in FIELDS)
                assert bar["open"] == float(item[f"{role}_open"])
                assert bar["close"] == float(item[f"{role}_close"])
                source_frame = source_payloads[role].bars[ticker]
                assert float(source_frame.loc[session, "Open"]) == bar["open"]
                roles[role] = {"snapshot_bar": bar,
                    "previous_bar": None if previous is None else dict(previous),
                    "ex_date_and_split_context": actions,
                    "original_provider_parsed_bar": parsed_original,
                    "parsed_capture_matches_snapshot": True}
                if role == "secondary":
                    library = captured_row(capture["provider_capture"]["bars"], session, ticker)
                    assert all(library[field] == bar[field.lower()] for field in FIELDS)
                    assert library["Open"] == library["Close"]
                    roles[role]["original_library_result"] = library
                    roles[role]["library_result_matches_snapshot"] = True
            cases.append({"snapshot_id": 7, "issue_fingerprint": item["issue_fingerprint"],
                "issue_code": item["issue_code"], "ticker": ticker, "session": session,
                "split_normalized_difference_bps": float(item["value"]),
                "roles": roles, "review_status": "UNREVIEWED", "reviewer": "",
                "disposition": "", "evidence_reference": "",
                "market_open_truth": "NOT_INDEPENDENTLY_VERIFIED"})

    result = {"package_version": "open_price_case_review_v1",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "snapshot_id": 7, "snapshot_as_of": snapshot["as_of"],
        "raw_data_hash": quality["raw_data_hash"],
        "raw_snapshot_verification": "PASS", "ingestion_attempt_id": 1,
        "ingestion_record_hash": attempt["record_hash"],
        "ingestion_record_and_payload_verification": "PASS",
        "baseline_csv_sha256": hashlib.sha256(baseline_csv.read_bytes()).hexdigest(),
        "database_access": "SQLITE_READ_ONLY", "source_roles": ["primary", "secondary"],
        "case_count": len(cases), "ticker_count": len({row["ticker"] for row in cases}),
        "selection": {"dates": sorted(DATES), "classification": "SUPPLIER_PRICE_RECONCILIATION_REQUIRED",
            "issue_code": "CROSS_SOURCE_OPEN_MISMATCH", "secondary_open_equals_close": True,
            "xlf_event_basis_cases_excluded": True},
        "finding": "All 32 secondary Open=Close values already occur in the captured yf.download library result; "
                   "this does not distinguish Yahoo upstream data from yfinance behavior or establish the true market open.",
        "cases": cases}
    write_json("baseline_cases.json", result)
    with (OUTPUT / "baseline_cases.csv").open("x", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=[*selected[0], "original_library_open", "original_library_close",
                                                   "library_result_matches_snapshot", "market_open_truth"])
        writer.writeheader()
        for item, case in zip(selected, cases, strict=True):
            library = case["roles"]["secondary"]["original_library_result"]
            writer.writerow({**item, "original_library_open": library["Open"],
                "original_library_close": library["Close"], "library_result_matches_snapshot": True,
                "market_open_truth": "NOT_INDEPENDENTLY_VERIFIED"})
    print(json.dumps({"cases": len(cases), "tickers": result["ticker_count"],
                      "three_layer_comparison": "PASS", "database_access": "READ_ONLY"}))


def compare_refresh() -> None:
    """Reuse the parent's full capture; make no additional provider requests."""
    from importlib.metadata import version

    baseline = json.loads((OUTPUT / "baseline_cases.json").read_text(encoding="utf-8"))
    assert baseline["case_count"] == 32
    database = ROOT / "quant_research.db"
    engine = create_engine("sqlite://", creator=lambda: sqlite3.connect(
        database.as_uri() + "?mode=ro", uri=True))
    repository = TrustedMarketDataRepository(engine=engine)
    try:
        verified = repository.verified_snapshot_sources(8)
        attempt = repository.load_ingestion_attempt(2)
    finally:
        engine.dispose()
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
        connection.row_factory = sqlite3.Row
        snapshot = dict(connection.execute(
            "SELECT id,as_of,quality_json,ingestion_attempt_id FROM dataset_snapshots WHERE id=8").fetchone())
    assert snapshot["ingestion_attempt_id"] == attempt["id"] == 2
    quality = json.loads(snapshot["quality_json"])
    cases = []
    for original in baseline["cases"]:
        ticker, session = original["ticker"], original["session"]
        roles = {}
        for role in ("primary", "secondary"):
            capture = attempt["sources"][role]["capture"]
            row = captured_row(capture["bars"][ticker], session)
            for field in FIELDS:
                assert row[field] == float(verified[role].bars[ticker].loc[session, field])
            old = original["roles"][role]["original_provider_parsed_bar"]
            roles[role] = {"captured_bar": row,
                "parsed_capture_matches_snapshot": True,
                "changed_fields_since_baseline": [field for field in FIELDS if row[field] != old[field]],
                "metadata": dict(verified[role].metadata.get(ticker, {})),
                "split_context": [{"ex_date": str(action.ex_date.date()),
                    "split_factor": action.split_factor, "status": action.status,
                    "revision_hash": action.revision_hash} for action in verified[role].actions
                    if action.ticker == ticker and action.action_type == "split"]}
            if role == "secondary":
                library = captured_row(capture["provider_capture"]["bars"], session, ticker)
                assert all(library[field] == row[field] for field in FIELDS)
                roles[role]["library_result"] = library
                roles[role]["library_result_matches_snapshot"] = True
        issues = [issue for issue in quality["issues"] if issue["ticker"] == ticker
                  and issue["session"] == session and issue["code"] == "CROSS_SOURCE_OPEN_MISMATCH"]
        cases.append({"ticker": ticker, "session": session,
            "baseline_issue_fingerprint": original["issue_fingerprint"],
            "current_qa_issues": issues,
            "roles": roles,
            "secondary_open_still_equals_close": roles["secondary"]["captured_bar"]["Open"]
                == roles["secondary"]["captured_bar"]["Close"],
            "review_status": "UNREVIEWED", "reviewer": "", "disposition": "",
            "evidence_reference": "", "market_open_truth": "NOT_INDEPENDENTLY_VERIFIED"})
    assert len(cases) == len({(row["ticker"], row["session"]) for row in cases}) == 32
    result = {"comparison_version": "open_price_capture_comparison_v1",
        "compared_at": datetime.now(timezone.utc).isoformat(),
        "baseline_snapshot_id": 7, "baseline_attempt_id": 1,
        "current_snapshot_id": 8, "current_snapshot_as_of": snapshot["as_of"],
        "current_attempt_id": 2, "current_attempt_recorded_at": attempt["recorded_at"],
        "current_attempt_outcome": attempt["outcome"], "current_attempt_record_hash": attempt["record_hash"],
        "current_raw_data_hash": quality["raw_data_hash"],
        "source_snapshot_and_capture_verification": "PASS", "database_access": "SQLITE_READ_ONLY",
        "comparison_environment": {name: version(name) for name in ("yfinance", "pandas", "curl_cffi")},
        "additional_provider_requests_by_this_subtask": 0,
        "capture_reused": "Main task's single full-universe refresh",
        "counts": {"cases": len(cases),
            "still_open_equals_close": sum(row["secondary_open_still_equals_close"] for row in cases),
            "secondary_ohlcv_changed": sum(bool(row["roles"]["secondary"]["changed_fields_since_baseline"]) for row in cases),
            "primary_ohlcv_changed": sum(bool(row["roles"]["primary"]["changed_fields_since_baseline"]) for row in cases),
            "current_qa_blocked_cases": sum(any(issue["severity"] == "BLOCK" for issue in row["current_qa_issues"]) for row in cases)},
        "limitation": "Repeated unchanged library results do not establish an independently verified market opening price.",
        "cases": cases}
    write_json("refresh_comparison.json", result)
    fields = ["baseline_snapshot_id", "current_snapshot_id", "ticker", "session", "baseline_issue_fingerprint",
              "current_issue_fingerprint", "current_severity", "current_difference_bps", "primary_open", "primary_close",
              "secondary_open", "secondary_close", "secondary_open_still_equals_close", "primary_changed_fields",
              "secondary_changed_fields", "review_status", "reviewer", "disposition", "evidence_reference", "market_open_truth"]
    with (OUTPUT / "refresh_comparison.csv").open("x", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for case in cases:
            issue = case["current_qa_issues"][0] if case["current_qa_issues"] else {}
            writer.writerow({"baseline_snapshot_id": 7, "current_snapshot_id": 8,
                **{key: case[key] for key in ("ticker", "session", "baseline_issue_fingerprint",
                    "secondary_open_still_equals_close", "review_status", "reviewer", "disposition", "evidence_reference", "market_open_truth")},
                "current_issue_fingerprint": issue.get("fingerprint", ""), "current_severity": issue.get("severity", ""),
                "current_difference_bps": issue.get("value", ""),
                **{f"{role}_{field.lower()}": case["roles"][role]["captured_bar"][field]
                   for role in ("primary", "secondary") for field in ("Open", "Close")},
                **{f"{role}_changed_fields": ",".join(case["roles"][role]["changed_fields_since_baseline"])
                   for role in ("primary", "secondary")}})
    print(json.dumps(result["counts"]))


if __name__ == "__main__":
    main()
