"""Create and separately approve a concrete, immutable research policy."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from research.policy import policy_definition
from scripts.run_core_admission import _database_url
from storage.db import create_db_engine
from storage.repositories.governance import GovernanceRepository


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", default="quant_research.db")
    sub = parser.add_subparsers(dest="action", required=True)
    create = sub.add_parser("create")
    create.add_argument("--version", required=True)
    create.add_argument("--family", help="Optional assertion of the fixed methodology family")
    create.add_argument("--protocol", type=Path, required=True)
    approve = sub.add_parser("approve")
    approve.add_argument("--version", required=True)
    approve.add_argument("--approved-by", required=True)
    args = parser.parse_args()
    engine = create_db_engine(_database_url(args.database))
    try:
        repository = GovernanceRepository(engine=engine)
        if args.action == "create":
            protocol = json.loads(args.protocol.read_text(encoding="utf-8"))
            protocol.pop("content_hash", None)
            definition = policy_definition(protocol)
            repository.create_research_policy(policy_version=args.version,
                research_family=args.family or definition["research_family"], policy=definition)
            print(json.dumps({"policy_version": args.version, "status": "draft", "policy": definition}, indent=2))
        else:
            repository.approve_research_policy(args.version, approved_by=args.approved_by)
            print(json.dumps({"policy_version": args.version, "status": "approved"}))
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
