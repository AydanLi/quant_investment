"""Rebuild historical payment review queues. Never write payment or approval records."""
from __future__ import annotations

import argparse
from collections import Counter
import csv
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from zipfile import BadZipFile
from xml.etree.ElementTree import ParseError

from sqlalchemy import create_engine, select
from sqlalchemy.exc import SQLAlchemyError

from data.issuer_preflight import ISHARES, SSGA, queues, read_ishares, read_ssga, review_rows
from data.models import DataQualityReport
from data.quality import input_contract_hash
from storage.repositories.trusted_data import TrustedMarketDataRepository
from storage.schema import dataset_snapshots, payment_evidence


def check_window_issues(manifest: dict, rows: list[dict]) -> None:
    windows = [entry for entry in manifest["windows"] if entry["start"] == "2018-01-01"]
    if len(windows) != 1:
        raise ValueError("Expected one 2018 window in the review package.")
    expected = sorted(windows[0]["events"])
    observed = sorted([r["ticker"], r["ex_date"], r["issue"], r["issue_fingerprint"]]
                      for r in queues(rows)["priority"] if r["issue"])
    if expected != observed:
        raise ValueError("Review event fingerprints differ from the verified snapshot issues.")


def check_candidates(path: Path, rows: list[dict], snapshot_id: int) -> None:
    """Compare the old candidate file to a fresh extraction without trusting its flags."""
    expected = {(row["ticker"], row["ex_date"]): row for row in rows}
    fields = ("ticker", "ex_date", "primary", "secondary", "rows", "source", "record_date",
              "payable_date", "published_amount", "locator", "document", "sha256", "received_utc",
              "comparison", "snapshot", "review", "imported")
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if tuple(reader.fieldnames or ()) != fields:
            raise ValueError("Unexpected candidate CSV format.")
        for candidate in reader:
            key = (candidate["ticker"], candidate["ex_date"])
            row = expected.pop(key, None)
            if row is None:
                raise ValueError(f"Unrecognized or duplicate candidate {key}.")
            original = {**row, "snapshot": snapshot_id}
            if None in candidate or any(str(original[k]) != candidate[k] for k in fields):
                raise ValueError(f"Candidate differs from the original document or active event at {key}.")
    if expected:
        raise ValueError(f"Missing {len(expected)} candidates in the full-period review package.")


def write_report(output: Path, rows: list[dict], snapshot_id: int, raw_hash: str, inputs: dict,
                 *, issuer_only: bool = False) -> dict:
    if not rows:
        raise ValueError("No active cash distribution events to review.")
    output.mkdir(parents=True, exist_ok=False)
    files = {}
    subsets = queues(rows)
    for label, subset in subsets.items():
        path = output / f"{label}.csv"
        with path.open("x", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=["snapshot_id", "raw_data_hash", *rows[0]])
            writer.writeheader()
            for row in subset:
                writer.writerow(dict(snapshot_id=snapshot_id, raw_data_hash=raw_hash, **row))
        files[path.name] = sha256(path.read_bytes()).hexdigest()
    summary = {
        "source_snapshot_id": snapshot_id, "raw_data_hash": raw_hash,
        "generated_at": datetime.now(timezone.utc).isoformat(), "review": "PENDING_HUMAN_REVIEW",
        "imported": 0, "admitted": False, "broker_receipt": False, "issuer_only": issuer_only,
        "counts": {key: len(subset) for key, subset in subsets.items()},
        "comparison": dict(Counter(row["comparison"] for row in rows)),
        "scope": "Priority starts 2018. Validation covers Apr 2021 to Sep 2026. "
                 "First fold ends Mar 2022. Subsets overlap and omit support-only XLRE. "
                 "XLF 2016-09-19 is not a cash event. No matches are approvals.",
        "input_sha256": inputs, "output_sha256": files,
    }
    (output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary


def preflight(database: Path, snapshot_id: int, review_dir: Path, ssga_dir: Path, output_dir: Path,
              *, issuer_only: bool = False) -> dict:
    uri = database.resolve(strict=True).as_uri() + "?mode=ro"
    engine = create_engine("sqlite://", creator=lambda: sqlite3.connect(uri, uri=True))
    manifest_path = review_dir / "windows.json"
    candidates = review_dir / "candidate_comparison.csv"
    issuer_dir = review_dir / "issuer"
    try:
        repository = TrustedMarketDataRepository(engine=engine)
        with engine.connect() as connection:
            quality = connection.execute(select(dataset_snapshots.c.quality_json).where(
                dataset_snapshots.c.id == snapshot_id)).scalar_one_or_none()
            if quality is None:
                raise ValueError(f"Unknown snapshot {snapshot_id}.")
            previous = {row["event_key"]: row for row in connection.execute(
                select(payment_evidence.c.id, payment_evidence.c.event_key, payment_evidence.c.status,
                       payment_evidence.c.entitlement_hash).order_by(payment_evidence.c.id)).mappings()}
        if not quality.get("raw_data_hash"):
            raise ValueError("Payment review requires the original raw data hash.")
        if not issuer_only:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if manifest["snapshot_id"] != snapshot_id or manifest["raw_hash"] != quality["raw_data_hash"]:
                raise ValueError("Review package is not bound to this snapshot and raw hash.")
        contract = repository.snapshot_contract(snapshot_id)
        if contract is None or quality["input_contract_hash"] != input_contract_hash(contract):
            raise ValueError("Payment review requires matching snapshot and quality contracts.")
        sources = repository.verified_snapshot_sources(snapshot_id)
        if "secondary" not in sources:
            raise ValueError("The payment review requires both immutable providers.")
    finally:
        engine.dispose()

    issues = DataQualityReport.from_dict(quality).to_dict()["issues"]
    if [x["fingerprint"] for x in issues] != [x["fingerprint"] for x in quality["issues"]]:
        raise ValueError("Stored issue fingerprints do not match the snapshot report.")
    documents = read_ishares(issuer_dir) + read_ssga(ssga_dir)
    rows = review_rows(sources, documents, issues=issues, existing=previous)
    originals = {item.ticker for item in documents}
    required = {row["ticker"] for row in rows if row["ticker"] in ISHARES or row["ticker"] in SSGA}
    if required - originals:
        raise ValueError(f"Missing issuer originals for {sorted(required - originals)}.")
    files = [issuer_dir / "manifest.json", ssga_dir / "retrieval_manifest.json"]
    if not issuer_only:
        check_window_issues(manifest, rows)
        check_candidates(candidates, rows, snapshot_id)
        files.extend([manifest_path, candidates])
    inputs = {file.name: sha256(file.read_bytes()).hexdigest() for file in files}
    return write_report(output_dir, rows, snapshot_id, quality["raw_data_hash"], inputs, issuer_only=issuer_only)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=Path("quant_research.db"))
    parser.add_argument("--snapshot-id", type=int, required=True)
    parser.add_argument("--review-dir", type=Path, required=True)
    parser.add_argument("--ssga-dir", type=Path, required=True)
    parser.add_argument("--issuer-only", action="store_true",
                        help="Rebuild from verified issuer originals and the snapshot without a prior comparison.")
    parser.add_argument("--output-dir", type=Path, required=True, help="New local review directory.")
    args = parser.parse_args()
    try:
        summary = preflight(args.database, args.snapshot_id, args.review_dir, args.ssga_dir, args.output_dir,
                            issuer_only=args.issuer_only)
    except (ValueError, KeyError, OSError, BadZipFile, ParseError, sqlite3.Error, SQLAlchemyError) as exc:
        parser.error(str(exc))
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
