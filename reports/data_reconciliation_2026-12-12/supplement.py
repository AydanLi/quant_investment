"""Reproduce snapshot 8 review supplements offline using the original local evidence.

Run with Python 3.11+ from this checkout. The overlapping tables are independent.
This only appends evidence columns. No decision, ledger or receipt is created.
"""

import csv
import hashlib
import io
import json
import re
import zipfile
from collections import Counter
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from xml.etree import ElementTree as ET

ROOT = Path(__file__).resolve().parents[2] / ".runtime" / "round5_evidence"
PENDING = "PENDING_HUMAN_REVIEW"
RAW_HASH = "1e6d0d86e7896c4ddaa2d5f335cf58aa3e0429edf2049b3a8dca9540f47ac130"
# Pin the original manifests, including every individual workbook and PDF digest.
MANIFESTS = {
    "invesco": "ebbe294be50234c014744dce272ee8d3744c65d74d203c1ab522ed202d7c453b",
    "vanguard": "4a84d5102b973e5b6b73e3983b7f9355efe34bbbdbd4b0093ba967460cbef3ce",
}
TABLES = {
    "priority": "fa3ee4144fcbb6e72049061de07b1757939a0cc99ca3592613737ea6779d0701",
    "first_fold": "e4cac5e3faa95e6c9da672369dc765a3d2450c40a698437140db4d4710e3fb61",
    "validation_gaps": "fb76a1e7d90c72a4f6c86049a4cf2849014653f1d99fd7131dfe7a80697fb22d",
}
# Manual transcription of page 1, Part II, item 14. Only the record date and
# amount are transcribed. Restrict the amount lookup to the first fold's VNQ keys.
VNQ_RECORDS = {
    "form8937-real-estate-index-fund-etf-shares-012022.pdf": [
        ("2021-06-25", "0.7291"), ("2021-09-27", "0.6570"), ("2021-12-28", "1.0531"),
    ],
    "form8937-real-estate-index-fund-etf-shares-012023.pdf": [("2022-03-24", "0.5767")],
}
SHEET = "Primary ICI Report"
NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
FIELDS = (
    "status", "source", "cusip", "ex_date", "record_date", "payable_date",
    "published_amount", "published_amount_xml", "estimated", "reclass",
    "correction_or_extension", "locator", "document", "sha256", "received_utc", "note",
)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def checked_bytes(path, digest):
    data = path.read_bytes()
    require(hashlib.sha256(data).hexdigest() == digest, f"SHA-256 mismatch: {path}")
    return data


def documents(issuer):
    folder = ROOT / issuer
    for entry in json.loads(checked_bytes(folder / "manifest.json", MANIFESTS[issuer])):
        if issuer == "vanguard" and entry["name"] not in VNQ_RECORDS:
            continue
        data = checked_bytes(folder / entry["name"], entry["sha256"])
        require(
            len(data) == entry["size"] and entry["http_status"] == 200
            and entry["url"] == entry["final_url"]
            and entry.get("status", entry.get("review")) == PENDING
            and entry.get("imported", False) is False,
            f"Unexpected document metadata: {entry['name']}",
        )
        yield entry, data


def provenance(entry):
    return {
        "document": entry["url"], "sha256": entry["sha256"],
        "received_utc": entry.get("received_utc") or entry["received"],
    }


def excel_date(value):
    if value.isdecimal():
        return date(1899, 12, 30) + timedelta(days=int(value))
    return datetime.strptime(value, "%m/%d/%Y").date()


def worksheet(data):
    with zipfile.ZipFile(io.BytesIO(data)) as book:
        strings = ET.fromstring(book.read("xl/sharedStrings.xml"))
        shared = ["".join(item.itertext()) for item in strings.findall("m:si", NS)]
        workbook = ET.fromstring(book.read("xl/workbook.xml"))
        sheet = workbook.find(f".//m:sheet[@name='{SHEET}']", NS)
        rel_id = sheet.attrib["{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"]
        relations = ET.fromstring(book.read("xl/_rels/workbook.xml.rels"))
        target = next(rel.attrib["Target"] for rel in relations if rel.attrib["Id"] == rel_id)
        xml = ET.fromstring(book.read("xl/" + target))
    for row in xml.findall(".//m:row", NS):
        values = {}
        for cell in row.findall("m:c", NS):
            column = re.sub(r"\d+", "", cell.attrib["r"])
            if column not in tuple("ABCDEFGHIJ"):
                continue
            value = cell.findtext("m:v", default="", namespaces=NS)
            if value and cell.get("t") == "s":
                value = shared[int(value)]
            values[column] = value
        yield row.attrib["r"], values


def invesco_rows():
    results = {}
    for entry, data in documents("invesco"):
        year = entry["year"]
        header = False
        for number, values in worksheet(data):
            if values.get("C", "").startswith("Ticker"):
                labels = ("Ticker", "Estimated", "Reclass", "Corrected", "Record", "Ex-Dividend", "Payable")
                header = all(values[k].strip().startswith(label) for k, label in zip("CDEFGHI", labels))
                require(header and "Per Share" in values["J"], f"{year}: unknown columns")
            if values.get("C") != "QQQ":
                continue
            locator = f"{SHEET}!A{number}:J{number}"
            require(header and values["B"] == "46090E103" and values["A"] == "Invesco QQQ Trust",
                    f"{year}: identity mismatch at {locator}")
            ex, record, pay = (excel_date(values[k]) for k in "HGI")
            require(ex.year == year and ex <= record <= pay, f"Bad dates: {locator}")
            raw_amount = Decimal(values["J"])
            amount = raw_amount.quantize(Decimal("0.00001"))
            require(amount > 0 and abs(raw_amount - amount) < Decimal("1e-15"), f"Bad amount: {locator}")
            key = f"QQQ|{ex}|dividend"
            require(key not in results, f"Duplicate distribution: {key}")
            flags = tuple(values.get(k, "") for k in "DEF")
            expected = ("", "", "C" if ex.isoformat() == "2023-09-18" else "")
            require(flags == expected, f"Unexpected issuer revision flags: {key}")
            note = "Issuer tax data only. No broker receipt."
            if year == 2020:
                note += " Review PwC draft and reliance limitations in the workbook."
            if flags[2]:
                note += " Corrected row. Original publication timing unverified."
            results[key] = {
                **provenance(entry), "status": "QQQ_EX_DATE_AND_PRIMARY_AMOUNT_MATCH",
                "source": "Invesco", "cusip": values["B"], "ex_date": ex.isoformat(),
                "record_date": record.isoformat(), "payable_date": pay.isoformat(),
                "published_amount": str(amount), "published_amount_xml": values["J"],
                "estimated": flags[0], "reclass": flags[1], "correction_or_extension": flags[2],
                "locator": locator, "note": note,
            }
    require(len(results) == 25, "Incomplete QQQ series")
    return results


def vanguard_clues(first_fold):
    keys = {}
    for row in first_fold:
        if row["ticker"] == "VNQ":
            amount = Decimal(row["primary"])
            require(amount not in keys, "Ambiguous VNQ amount")
            keys[amount] = row["event_key"]
    results = {}
    for entry, data in documents("vanguard"):
        require(data.startswith(b"%PDF-"), "Expected original Form 8937 PDF")
        for record, amount in VNQ_RECORDS[entry["name"]]:
            key = keys[Decimal(amount)]
            require(key not in results, f"Duplicate VNQ clue: {key}")
            results[key] = {
                **provenance(entry), "status": "VNQ_RECORD_AND_AMOUNT_ONLY",
                "source": "Vanguard", "cusip": "922908553", "record_date": record,
                "published_amount": amount, "locator": f"Form 8937 p.1 Part II item 14, record {record}",
                "note": "Manual transcription linked by unique first-fold VNQ amount only. "
                        "Ex-date and payable date unverified. No broker receipt.",
            }
    require(len(results) == len(keys) == 4, "Incomplete VNQ clues")
    return results


def read_table(name):
    data = checked_bytes(ROOT / "payments" / f"{name}.csv", TABLES[name])
    rows = list(csv.DictReader(io.StringIO(data.decode("utf-8-sig"), newline="")))
    require(len({r["event_key"] for r in rows}) == len(rows), f"Duplicate event in {name}")
    for row in rows:
        require(row["snapshot_id"] == "8" and row["raw_data_hash"] == RAW_HASH
                and row["review"] == PENDING and row["imported"] == "False"
                and row["event_key"] == f"{row['ticker']}|{row['ex_date']}|dividend",
                f"Unexpected input: {row['event_key']}")
    return rows


def supplement(rows, evidence):
    output = io.StringIO(newline="")
    columns = list(rows[0]) + ["supplement_" + name for name in FIELDS]
    writer = csv.DictWriter(output, fieldnames=columns)
    writer.writeheader()
    counts = Counter()
    for row in rows:
        item = evidence.get(row["event_key"])
        if item:
            require(Decimal(item["published_amount"]) == Decimal(row["primary"]),
                    f"Primary amount mismatch: {row['event_key']}")
        else:
            item = {"status": "NO_SUPPLEMENT"}
            if row["ticker"] == "QQQ":
                require(row["ex_date"].startswith("2026-"), f"Missing QQQ row: {row['event_key']}")
                item["note"] = "Outside the 2020-2025 Invesco workbooks."
        counts[item["status"]] += 1
        writer.writerow({**row, **{"supplement_" + k: v for k, v in item.items()}})
    return output.getvalue().encode("utf-8-sig"), dict(counts)


def main():
    tables = {name: read_table(name) for name in TABLES}
    qqq = invesco_rows()
    vnq = vanguard_clues(tables["first_fold"])
    details = {}
    files = {}
    for name, rows in tables.items():
        data, counts = supplement(rows, {**qqq, **vnq})
        files[name + ".csv"] = data
        details[name] = {
            "rows": len(rows), "counts": counts, "input_sha256": TABLES[name],
            "output_sha256": hashlib.sha256(data).hexdigest(), "imported": 0,
        }
    summary = {
        "snapshot_id": 8, "raw_data_hash": RAW_HASH, "review": PENDING,
        "imported": 0, "confirmed": 0, "broker_receipts": 0,
        "manifest_sha256": MANIFESTS, "invesco_rows": len(qqq), "vnq_manual_clues": len(vnq),
        "corrected_qqq": [k for k, v in qqq.items() if v["correction_or_extension"]],
        "note": "Tables overlap. Do not sum their counts. Original review and block fields stand.",
        "tables": details,
    }
    files["summary.json"] = (json.dumps(summary, indent=2) + "\n").encode("utf-8")
    out = ROOT / "supplement"
    out.mkdir(exist_ok=True)
    for name, data in files.items():
        path = out / name
        if path.exists():
            require(path.read_bytes() == data, f"Refusing to replace changed evidence: {path}")
    for name, data in files.items():
        path = out / name
        if not path.exists():
            with path.open("xb") as stream:
                stream.write(data)
    print(files["summary.json"].decode("utf-8"))


if __name__ == "__main__":
    main()
