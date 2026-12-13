from __future__ import annotations

import argparse
from collections import Counter
from getpass import getpass
import json
import os
from pathlib import Path

from config.settings import Config
from data.providers import (
    ProviderError,
    ProviderRateLimitError,
    TiingoMarketDataProvider,
    YahooMarketDataProvider,
)
from data.trusted_loader import TrustedMarketDataLoader
from data.vix_preflight import VixProbe, probe_vix
from storage.repositories.trusted_data import TrustedMarketDataRepository
from storage.repositories.governance import GovernanceRepository
from storage.db import require_migrated_schema


def _database_url(database: str) -> str:
    return (
        database
        if "://" in database
        else f"sqlite:///{Path(database).as_posix()}"
    )


def _require_window(probe: VixProbe) -> None:
    if probe.permits_fetch():
        return
    status = "DEADLINE_PASSED" if probe.report["ready_for_fetch"] else probe.report["status"]
    print(json.dumps({"quality_status": "BLOCKED", "actionable": False,
                      "error_code": "vix_preflight", "reason": status,
                      "vix_preflight": probe.report, "tiingo_requests_used": 0,
                      "dataset_snapshot_id": None, "ingestion_attempt_id": None}, indent=2))
    raise SystemExit(3 if status == "PROVIDER_ERROR" else 2)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Build a Tiingo/Yahoo ETF plus CBOE/FRED VIX snapshot."
    )
    parser.add_argument("--database", default="quant_research.db")
    parser.add_argument("--start", default="2006-01-01")
    parser.add_argument("--end")
    parser.add_argument("--as-of", help="Unsupported for external acquisition. Use --end for historical coverage.")
    parser.add_argument("--universe-version", default="UV-001", help="Actual stored universe; draft data remains non-admitted.")
    args = parser.parse_args()
    if args.as_of is not None:
        parser.error("--as-of cannot override observed time. Use --end for historical coverage.")

    config = Config(
        start_date=args.start,
        end_date=args.end,
        db_url=_database_url(args.database),
    )
    repository = TrustedMarketDataRepository(db_url=config.db_url)
    require_migrated_schema(repository.engine)
    config = GovernanceRepository(engine=repository.engine).config_for_universe(
        args.universe_version, base_config=config, require_approved=False)
    try:
        probe = probe_vix(config)
    except ValueError as exc:
        parser.error(str(exc))
    _require_window(probe)
    token = os.getenv("TIINGO_API_TOKEN") or getpass("Tiingo API token: ")
    if not token:
        raise SystemExit("A Tiingo token is required.")
    loader = TrustedMarketDataLoader(
        config,
        primary_provider=TiingoMarketDataProvider(token=token),
        secondary_provider=YahooMarketDataProvider(),
        repository=repository,
        vix_provider=probe.feeds["cboe"],
        vix_validation_provider=probe.feeds["fred_vixcls"],
        persist=True,
    )
    _require_window(probe)
    try:
        data = loader.load()
    except ProviderError as exc:
        output = {
            "vix_preflight": probe.report,
            "quality_status": "BLOCKED",
            "actionable": False,
            "error_code": (
                "provider_rate_limit"
                if isinstance(exc, ProviderRateLimitError)
                else "provider_error"
            ),
            "provider": getattr(exc, "provider", None),
            "message": str(exc),
            "ingestion_attempt_id": loader.ingestion_attempt_id,
            "dataset_snapshot_id": loader.dataset_snapshot_id,
        }
        print(json.dumps(output, ensure_ascii=False, indent=2))
        raise SystemExit(3) from None
    except ValueError as exc:
        report = loader.quality_report
        print(json.dumps({"vix_preflight": probe.report,
            "quality_status": "BLOCKED" if report is None else report.status.value,
            "actionable": False, "error_code": "data_quality_blocked", "message": str(exc),
            "ingestion_attempt_id": loader.ingestion_attempt_id, "dataset_snapshot_id": loader.dataset_snapshot_id,
            "quality_report": None if report is None else report.to_dict()}, ensure_ascii=False, indent=2))
        raise SystemExit(2) from None
    report = loader.quality_report
    if report is None or loader.dataset_snapshot_id is None:
        raise SystemExit("Snapshot creation did not produce an auditable result.")
    issue_counts = Counter(issue.code for issue in report.issues)
    output = {
        "vix_preflight": probe.report,
        "dataset_snapshot_id": loader.dataset_snapshot_id,
        "ingestion_attempt_id": loader.ingestion_attempt_id,
        "quality_status": report.status.value,
        "actionable": report.actionable,
        "latest_session": report.latest_session,
        "stale_sessions": report.stale_sessions,
        "ticker_count": len(data),
        "universe_version": config.universe_version,
        "universe_version_recorded": loader.universe_version_recorded,
        "historical_universe_integrity": config.historical_universe_integrity,
        "tiingo_requests_used": loader.primary_provider.request_count,
        "tiingo_hourly_request_limit": loader.primary_provider.hourly_request_limit,
        "issue_counts": dict(sorted(issue_counts.items())),
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    raise SystemExit(0 if report.actionable else 2)


if __name__ == "__main__":
    main()
