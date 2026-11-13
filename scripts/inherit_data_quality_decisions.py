"""Reuse reviewed QA decisions only when their exact scoped dependencies match."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from data.decision_dependencies import inherit_quality_decisions
from data.quality import config_from_input_contract
from storage.repositories.trusted_data import TrustedMarketDataRepository


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", default="quant_research.db")
    parser.add_argument("--source-snapshot-id", required=True, type=int)
    args = parser.parse_args()
    url = args.database if "://" in args.database else "sqlite:///" + Path(args.database).as_posix()
    repository = TrustedMarketDataRepository(db_url=url)
    contract = repository.snapshot_contract(args.source_snapshot_id)
    if contract is None:
        raise ValueError("Legacy unbound snapshot requires explicit requalification before inheriting decisions.")
    config = config_from_input_contract(contract, db_url=url)
    outcomes = inherit_quality_decisions(repository, args.source_snapshot_id, config=config)
    print(json.dumps({"source_snapshot_id": args.source_snapshot_id, "outcomes": outcomes}, indent=2))
    return 2 if any(item["status"] != "inherited" for item in outcomes) else 0


if __name__ == "__main__":
    raise SystemExit(main())
