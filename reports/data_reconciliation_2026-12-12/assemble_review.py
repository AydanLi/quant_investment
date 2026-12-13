"""Assemble the dated review queue from the accompanying files, without a database."""
from __future__ import annotations

from collections import Counter
import csv
from datetime import date
from decimal import Decimal
import hashlib
from io import StringIO
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DOCUMENTED = "ISSUER_DOCUMENTS"
PARTIAL = "PARTIAL_OR_UNARCHIVED"
DISPUTED = "AMOUNT_OR_BASIS_DISPUTED"


def read_table(name):
    data = (ROOT / name).read_bytes()
    if name.startswith("supplement/"):
        summary = json.loads((ROOT / "supplement/summary.json").read_bytes())
        info = summary["tables"][Path(name).stem]
        if hashlib.sha256(data).hexdigest() != info["output_sha256"]:
            raise ValueError(f"Supplement digest mismatch for {name}")
    records = {}
    for row in csv.DictReader(StringIO(data.decode("utf-8-sig"))):
        key = row["event_key"]
        if key in records or row["review"] != "PENDING_HUMAN_REVIEW" or row["imported"] != "False":
            raise ValueError(f"Duplicate or non-pending item in {name}: {key}")
        records[key] = row
    return records


def vanguard_terms(row, evidence):
    # Record dates are identifiers for the issuer's two documents. The 2021
    # candidates have only a record date and cannot supply ex or payable dates.
    ex = row["ex_date"]
    if ex.startswith("2026-"):
        source = evidence["indexed_only_2026"]
        item, = [item for item in source["observations"] if item["ex_date"] == ex]
        return (PARTIAL, item["amount"], item["record"], item["payable"], source["url"], "",
                source["url"], "", "US product page", "Archive and verify original distribution rows.")
    if ex.startswith("2021-"):
        match = evidence["records"][row["supplement_record_date"]]
        if match["schedule"] is not None or row["supplement_status"] != "VNQ_RECORD_AND_AMOUNT_ONLY":
            raise ValueError("Unexpected VNQ record-only evidence.")
        doc = evidence["documents"][match["amount_document"]]
        return (PARTIAL, match["amount"], match["record"], "", doc["url"], doc["sha256"], "", "",
                "Form 8937 item 14", "Obtain original ex-date and payable-date evidence.")
    match, = [item for item in evidence["records"].values()
              if item["schedule"] and item["schedule"]["ex_date"] == ex]
    doc = evidence["documents"][match["amount_document"]]
    schedule = match["schedule"]
    calendar = evidence["documents"][schedule["document"]]
    return (DOCUMENTED, match["amount"], match["record"], schedule["payable"], doc["url"], doc["sha256"],
            calendar["url"], calendar["sha256"], f"Form 8937 item 14 and schedule p.{schedule['page']}",
            "Verify ETF share class, record date pairing and schedule revisions.")


def terms(row, notices, vanguard):
    key = row["event_key"]
    if key in notices:
        notice = notices[key]
        if (notice["entitlement_hash"] != row["entitlement_hash"]
                or notice["ex_date_to_review"] != row["ex_date"]):
            raise ValueError(f"Notice differs from the original entitlement for {key}")
        archived = notice["support"] == "US_NOTICE_EX_DATE_AMOUNT_AND_SCHEDULE"
        return (DOCUMENTED if archived else PARTIAL, notice["amount"], notice["record_date_to_review"],
                notice["payable_date_to_review"], notice["issuer_document"], notice["source_sha256"],
                notice["us_schedule_url"], notice["source_sha256"] if archived else "",
                notice["locator"], notice["limitation"])
    if row["ticker"] == "VNQ":
        return vanguard_terms(row, vanguard)
    if row["supplement_status"] == "QQQ_EX_DATE_AND_PRIMARY_AMOUNT_MATCH":
        if row["supplement_ex_date"] != row["ex_date"] or row["supplement_cusip"] != "46090E103":
            raise ValueError(f"Unexpected QQQ identity for {key}")
        action = ("Review correction against original notice." if row["supplement_correction_or_extension"]
                  else "Review share basis, payment terms and revisions.")
        return (DOCUMENTED, row["supplement_published_amount"], row["supplement_record_date"],
                row["supplement_payable_date"], row["supplement_document"], row["supplement_sha256"],
                row["supplement_document"], row["supplement_sha256"], row["supplement_locator"], action)
    if row["comparison"] != "AMOUNT_OR_BASIS":
        raise ValueError(f"Unclassified evidence for {key}")
    action = ("Establish whether the entitlement existed before checking any payment."
              if row["block_reason"] == "BIL_ENTITLEMENT_UNRESOLVED"
              else "Obtain unrounded amounts and the original share basis.")
    return (DISPUTED, row["published_amount"], row["record_date"], row["payable_date"], row["document"],
            row["sha256"], row["document"], row["sha256"], row["locator"], action)


def assemble():
    gaps = read_table("supplement/validation_gaps.csv")
    first = read_table("supplement/first_fold.csv")
    notices = read_table("additional_issuer_checks.csv")
    vanguard = json.loads((ROOT / "sources/vnq_notices.json").read_bytes())
    if (not notices.keys() <= gaps.keys() or any(gaps.get(k) != v for k, v in first.items())
            or vanguard["cusip"] != "922908553" or vanguard["ticker"] != "VNQ"):
        raise ValueError("Unexpected queue or fund identity.")
    fields = ("evidence", "issuer_amount", "record_date_to_review", "payable_date_to_review",
              "amount_url", "amount_sha256", "schedule_url", "schedule_sha256", "locator", "next_review")
    result = []
    for key, row in gaps.items():
        item = {k: row[k] for k in ("event_key", "primary", "secondary", "snapshot_id", "raw_data_hash",
                                    "entitlement_hash", "block_reason", "review", "imported")}
        item["first_fold"] = key in first
        item.update(zip(fields, terms(row, notices, vanguard), strict=True))
        if item["evidence"] != DISPUTED and Decimal(item["issuer_amount"]) != Decimal(row["primary"]):
            raise ValueError(f"Original share amount mismatch for {key}")
        if item["evidence"] == DOCUMENTED:
            if not item["amount_sha256"] or not item["schedule_sha256"] or not (
                    date.fromisoformat(row["ex_date"]) <= date.fromisoformat(item["record_date_to_review"])
                    <= date.fromisoformat(item["payable_date_to_review"])):
                raise ValueError(f"Incomplete document pair for {key}")
        result.append(item)
    return result


if __name__ == "__main__":
    rows = assemble()
    output = StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=rows[0])
    writer.writeheader()
    writer.writerows(rows)
    data = output.getvalue().encode("utf-8-sig")
    target = ROOT / "review_ledger.csv"
    if target.exists():
        if target.read_bytes() != data:
            raise ValueError("Review ledger differs from its sources. Refusing to overwrite it.")
    else:
        with target.open("xb") as stream:
            stream.write(data)
    print(json.dumps({"review": "PENDING_HUMAN_REVIEW", "imported": 0,
                      "validation": Counter(r["evidence"] for r in rows),
                      "first_fold": Counter(r["evidence"] for r in rows if r["first_fold"])}, indent=2))
