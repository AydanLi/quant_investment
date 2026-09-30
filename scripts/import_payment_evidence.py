"""Import a verified issuer document as immutable research payment evidence."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from data.payment_evidence import record_payment_evidence
from storage.repositories.trusted_data import TrustedMarketDataRepository
from storage.db import require_migrated_schema


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", default="quant_research.db")
    parser.add_argument("--source-snapshot-id", type=int, required=True)
    parser.add_argument("--event-key", required=True)
    parser.add_argument("--payment-date")
    parser.add_argument("--document", type=Path, required=True)
    parser.add_argument("--source-uri", required=True)
    parser.add_argument("--published-at")
    parser.add_argument("--recorded-by", required=True)
    parser.add_argument("--status", choices=("CONFIRMED", "REVOKED"), default="CONFIRMED")
    parser.add_argument("--supersedes-evidence-id", type=int)
    args = parser.parse_args()
    url = args.database if "://" in args.database else "sqlite:///" + Path(args.database).as_posix()
    repository = TrustedMarketDataRepository(db_url=url)
    require_migrated_schema(repository.engine)
    evidence_id = record_payment_evidence(repository, source_snapshot_id=args.source_snapshot_id,
        event_key=args.event_key, payment_date=args.payment_date, document_path=args.document,
        source_uri=args.source_uri, published_at=args.published_at, recorded_by=args.recorded_by,
        status=args.status, supersedes_evidence_id=args.supersedes_evidence_id)
    print(json.dumps({"payment_evidence_id": evidence_id, "scope": "research_only", "earliest_affected_ex_date": args.event_key.split("|")[1],
                      "kind": "ISSUER_SCHEDULE", "allowed_uses": ["HISTORICAL_RESEARCH", "LOCAL_REPLAY"],
                      "requires_replay_before_ex_date": True,
                      "next_step": "Requalify a new snapshot with payment evidence and replay from before the affected ex-date."}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
