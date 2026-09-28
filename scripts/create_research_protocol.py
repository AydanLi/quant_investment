from __future__ import annotations

import argparse
from research.protocol import ResearchProtocol
from storage.db import create_db_engine
from storage.repositories.governance import GovernanceRepository
from scripts.run_core_admission import _database_url

from research.protocol import build_protocol


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Create an immutable v3 core-strategy preregistration."
    )
    parser.add_argument("--version", required=True)
    parser.add_argument("--code-commit", required=True)
    parser.add_argument("--dataset-snapshot-id", required=True, type=int)
    parser.add_argument("--universe-version", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--policy-version", help="Approved policy; omission creates only a non-executable template")
    parser.add_argument("--database", default="quant_research.db")
    args = parser.parse_args()
    engine = create_db_engine(_database_url(args.database))
    try:
        repository = GovernanceRepository(engine=engine)
        protocol = build_protocol(
            protocol_version=args.version,
            code_commit=args.code_commit,
            dataset_snapshot_id=args.dataset_snapshot_id,
            universe_version=args.universe_version,
            base_config=repository.config_for_universe(args.universe_version),
        )
        protocol.validate_runtime()
        if args.policy_version:
            bound = repository.bind_research_policy(protocol.to_dict(), args.policy_version)
            protocol = ResearchProtocol.from_dict(bound)
    finally:
        engine.dispose()
    destination = protocol.write_once(args.output)
    print(f"Created immutable protocol {destination} ({protocol.content_hash}).")


if __name__ == "__main__":
    main()
