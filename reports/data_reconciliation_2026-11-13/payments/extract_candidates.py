"""Reproduce pending payment candidates for one explicitly selected immutable snapshot."""
import argparse
from collections import Counter, defaultdict
import csv
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import sqlite3
from xml.etree import ElementTree as ET
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parent
PROJECT = ROOT.parents[2]
NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
EXCLUDED_KEY = ("XLF", "2016-09-19")


def read_issuer_rows(path):
    with ZipFile(path) as source:
        strings = ["".join(item.itertext()) for item in
                   ET.fromstring(source.read("xl/sharedStrings.xml")).findall("m:si", NS)]
        result = []
        for row in ET.fromstring(source.read("xl/worksheets/sheet1.xml")).findall(".//m:sheetData/m:row", NS):
            values = {"row": int(row.get("r"))}
            for cell in row.findall("m:c", NS):
                assert cell.find("m:f", NS) is None, "Formula cells need a separate extraction review"
                value = cell.find("m:v", NS)
                value = None if value is None else value.text
                if cell.get("t") == "s" and value is not None:
                    value = strings[int(value)]
                values["".join(ch for ch in cell.get("r") if ch.isalpha())] = value
            result.append(values)
    assert [result[0].get(key) for key in "BCDEFGHI"] == [
        "TICKER", "CUSIP", "EX-DATE", "RECORD DATE", "PAYABLE DATE", "DIVIDEND ($)",
        "SHORT TERM CAPITAL GAIN ($)", "LONG TERM CAPITAL GAIN ($)"]
    return result[1:]


def parsed_date(value):
    return None if not value else datetime.strptime(value.strip(), "%m/%d/%Y").date().isoformat()


def published_number(value):
    if value is None or not value.strip() or value.strip() in {"-", "--"}:
        return None
    number = Decimal(value.strip().replace(",", ""))
    assert number.is_finite()
    return number


def dump(directory, name, data):
    (directory / name).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot-id", type=int, required=True)
    parser.add_argument("--output-dir", type=Path)
    args = parser.parse_args()
    directory = args.output_dir or ROOT / f"snapshot_{args.snapshot_id}"
    directory.mkdir(parents=True, exist_ok=False)
    workbook = ROOT / "spdr-etf-historical-distributions.xlsx"
    source = next(item for item in json.loads((ROOT / "retrieval_manifest.json").read_text(encoding="utf-8"))
                  if item["source_uri"].endswith(".xlsx"))
    assert hashlib.sha256(workbook.read_bytes()).hexdigest() == source["sha256"]
    issuer = defaultdict(list)
    date_issues = []
    for row in read_issuer_rows(workbook):
        if not row.get("B") or not row.get("D"):
            continue
        values = [published_number(row.get(column)) for column in "GHI"]
        total = str(sum((value for value in values if value is not None), Decimal("0"))) if any(
            value is not None for value in values) else None
        item = {"ticker": row["B"].strip(), "fund_name": row.get("A"), "cusip_as_published": row.get("C"),
                "ex_date": parsed_date(row["D"]), "record_date": parsed_date(row.get("E")),
                "payment_date": parsed_date(row.get("F")), "dividend_component_as_published": row.get("G"),
                "short_term_gain_as_published": row.get("H"), "long_term_gain_as_published": row.get("I"),
                "published_component_sum": total, "source_sheet": "dividend", "source_excel_row": row["row"],
                "source_cell_range": f'B{row["row"]}:I{row["row"]}', "published_at": None}
        item["date_order_valid"] = bool(item["payment_date"] and item["payment_date"] >= item["ex_date"])
        if not item["date_order_valid"]:
            date_issues.append(item)
        issuer[(item["ticker"], item["ex_date"])].append(item)
    with sqlite3.connect((PROJECT / "quant_research.db").as_uri() + "?mode=ro", uri=True) as connection:
        connection.row_factory = sqlite3.Row
        actions = [dict(row) for row in connection.execute("""SELECT ticker, ex_date, cash_amount,
            role, source, payment_date, payment_source FROM dataset_snapshot_actions
            WHERE snapshot_id=? AND action_type='dividend' ORDER BY ticker, ex_date, role""", (args.snapshot_id,))]
        payment_count = connection.execute("SELECT COUNT(*) FROM payment_evidence").fetchone()[0]
    events = defaultdict(list)
    for action in actions:
        events[(action["ticker"], action["ex_date"])].append(action)
    groups = {"iShares / BlackRock": {"IWM", "EFA", "EEM", "SHY", "IEF", "TLT", "TIP", "LQD", "HYG"},
              "Invesco": {"QQQ", "DBC"}, "Vanguard": {"VNQ"}}
    ssga_tickers = {key[0] for key in issuer}
    def route(ticker):
        if ticker in ssga_tickers:
            return "State Street / SSGA"
        return next((name for name, members in groups.items() if ticker in members), "UNKNOWN_ISSUER")
    candidates, missing, excluded = [], [], []
    for (ticker, ex_date), original in events.items():
        common = {"snapshot_id": args.snapshot_id, "event_key": f"{ticker}|{ex_date}|dividend", "ticker": ticker,
                  "ex_date": ex_date, "issuer_routing_group": route(ticker), "snapshot_records": original}
        if (ticker, ex_date) == EXCLUDED_KEY:
            excluded.append({**common, "status": "KNOWN_NON_CASH_SECURITY_DISTRIBUTION",
                "cash_payment_candidate": False, "issuer_rows": issuer.get(EXCLUDED_KEY, [])})
            continue
        matches = issuer.get((ticker, ex_date), [])
        if not matches:
            missing.append({**common, "payment_date": None, "status": "NO_ROW_IN_DOWNLOADED_SSGA_TABLE"})
            continue
        primary = next((row["cash_amount"] for row in original if row["role"] == "primary"), None)
        secondary = next((row["cash_amount"] for row in original if row["role"] == "secondary"), None)
        for match in matches:
            total = None if match["published_component_sum"] is None else Decimal(match["published_component_sum"])
            amount_match = bool(total is not None and primary is not None and total == Decimal(str(primary)))
            candidates.append({**common, **match, "primary_cash_amount": primary, "secondary_cash_amount": secondary,
                "primary_amount_match": amount_match,
                "primary_amount_difference": None if primary is None or total is None else str(total - Decimal(str(primary))),
                "issuer_rows_for_event": len(matches),
                "source_uri": source["source_uri"], "source_sha256": source["sha256"],
                "source_recorded_at": source["received_at"], "evidence_kind": "ISSUER_PUBLISHED_DISTRIBUTION_CANDIDATE",
                "review_status": "PENDING_HUMAN_REVIEW", "reviewer": "", "disposition": "",
                "database_imported": False, "broker_receipt": False,
                "candidate_status": "INVALID_PUBLISHED_DATE_ORDER" if not match["date_order_valid"] else
                    "PRIMARY_COMPONENT_SUM_MATCH" if amount_match else "AMOUNT_OR_SHARE_BASIS_REVIEW_REQUIRED"})
    candidate_keys = {row["event_key"] for row in candidates}
    assert len(candidate_keys) + len(missing) + len(excluded) == len(events)
    assert len(excluded) == 1 and not any(row["event_key"] == "XLF|2016-09-19|dividend" for row in candidates)
    assert payment_count == 0
    examples = {ticker: max((row for row in candidates if row["ticker"] == ticker),
                            key=lambda row: row["ex_date"]) for ticker in ("SPY", "BIL", "XLF")}
    expected = {("SPY", "2026-09-18"): ("2026-10-30", "1.888834"),
                ("BIL", "2026-09-01"): ("2026-09-04", "0.279771"),
                ("XLF", "2026-09-21"): ("2026-09-23", "0.196537")}
    for key, values in expected.items():
        match = next(row for row in candidates if (row["ticker"], row["ex_date"]) == key)
        assert (match["payment_date"], match["published_component_sum"]) == values
    coverage = []
    grouped = defaultdict(list)
    for key, original in events.items():
        if key != EXCLUDED_KEY:
            grouped[(route(key[0]), key[1][:4])].append((key, original))
    for (group, year), items in sorted(grouped.items()):
        keys = {f"{key[0]}|{key[1]}|dividend" for key, _ in items}
        subset = [row for row in candidates if row["event_key"] in keys]
        coverage.append({"issuer_routing_group": group, "year": year, "unique_cash_candidate_events": len(items),
            "primary_records": sum(a["role"] == "primary" for _, originals in items for a in originals),
            "secondary_records": sum(a["role"] == "secondary" for _, originals in items for a in originals),
            "issuer_candidate_events": len({row["event_key"] for row in subset}),
            "date_valid_primary_amount_matches": len({row["event_key"] for row in subset if
                row["date_order_valid"] and row["primary_amount_match"]}), "confirmed_payment_events": 0})
    summary = {"generated_at": datetime.now(timezone.utc).isoformat(), "snapshot_id": args.snapshot_id,
        "actual_payment_evidence_rows": payment_count, "raw_records_by_role": dict(Counter(a["role"] for a in actions)),
        "excluded_non_cash_records": len(excluded), "raw_unique_events": len(events),
        "cash_candidate_unique_events": len(events) - len(excluded), "issuer_candidate_rows": len(candidates),
        "issuer_candidate_unique_events": len(candidate_keys), "candidate_status_counts": dict(Counter(row["candidate_status"] for row in candidates)),
        "ambiguous_issuer_events": {key: count for key, count in Counter(row["event_key"] for row in candidates).items() if count > 1},
        "no_issuer_row_events": len(missing), "issuer_year_coverage": coverage, "source": source,
        "latest_three_examples": examples, "all_downloaded_workbook_date_order_issues": date_issues,
        "checks": {"source_hash": "PASS", "headers": "PASS", "formulas_absent": "PASS", "event_partition": "PASS",
                   "non_cash_exclusion": "PASS", "three_primary_examples": "PASS", "database_read_only": True}}
    summary["amount_comparison"] = "Exact Decimal equality; no rounding, conversion or QA threshold change"
    summary["by_issuer"] = {group: {key: sum(item[key] for item in coverage if item["issuer_routing_group"] == group)
        for key in ("unique_cash_candidate_events", "issuer_candidate_events", "date_valid_primary_amount_matches")}
        for group in sorted({item["issuer_routing_group"] for item in coverage})}
    for name, value in (("issuer_payment_candidates.json", candidates), ("missing_payment_events.json", missing),
                        ("excluded_non_cash_events.json", excluded), ("payment_coverage_summary.json", summary)):
        dump(directory, name, value)
    fields = [key for key in candidates[0] if key != "snapshot_records"]
    for name, rows, columns in (("issuer_payment_candidates.csv", candidates, fields),
                                ("coverage_by_issuer_year.csv", coverage, list(coverage[0]))):
        with (directory / name).open("w", encoding="utf-8-sig", newline="") as output:
            writer = csv.DictWriter(output, fieldnames=columns, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
    print(json.dumps({key: value for key, value in summary.items() if key not in
        {"issuer_year_coverage", "source", "latest_three_examples", "all_downloaded_workbook_date_order_issues"}}, indent=2))


if __name__ == "__main__":
    main()
