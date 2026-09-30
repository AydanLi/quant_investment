"""Restore a verified backup to a new path and record a timed recovery drill."""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from time import perf_counter

from sqlalchemy import URL, create_engine

from scripts.backup_database import database_fingerprint, file_hash, manifest_path, verify_backup
from storage.db import require_migrated_schema


def restore_database(backup: Path, destination: Path) -> dict[str, object]:
    started = perf_counter()
    backup, destination = backup.resolve(), destination.resolve()
    report_path = destination.with_suffix(destination.suffix + ".restore.json")
    if backup == destination:
        raise ValueError("Recovery destination must differ from the backup.")
    auxiliary = [Path(str(destination) + suffix) for suffix in ("-wal", "-shm", "-journal")]
    if destination.exists() or report_path.exists() or any(path.exists() for path in auxiliary):
        raise FileExistsError(f"Refusing to overwrite recovery output: {destination}")
    manifest = verify_backup(backup)
    # The application must match the recovered schema. This never upgrades old
    # evidence silently; use its matching checkout or a separate migration drill.
    engine = create_engine(URL.create("sqlite", database=str(backup)), creator=lambda: sqlite3.connect(
        backup.as_uri() + "?mode=ro", uri=True))
    try:
        require_migrated_schema(engine)
    finally:
        engine.dispose()
    destination.parent.mkdir(parents=True, exist_ok=True)
    created, report_created = False, False
    try:
        destination.open("xb").close()
        created = True
        with closing(sqlite3.connect(backup.as_uri() + "?mode=ro", uri=True)) as source:
            source.execute("BEGIN")
            with closing(sqlite3.connect(destination)) as restored:
                source.backup(restored)
                actual = database_fingerprint(restored)
        if actual != manifest["database"]:
            raise ValueError("Restored schema/table content differs from the backup manifest.")
        elapsed = perf_counter() - started
        report = {"status": "VERIFIED", "backup": str(backup), "destination": str(destination),
                  "recorded_at": datetime.now(timezone.utc).isoformat(),
                  "schema_versions": actual["schema_versions"],
                  "table_record_counts": {name: item["row_count"] for name, item in actual["tables"].items()},
                  "backup_manifest_sha256": file_hash(manifest_path(backup)),
                  "recovery_identity": manifest["identity"], "elapsed_seconds": elapsed,
                  "two_hour_target_seconds": 7200, "within_two_hour_target": elapsed <= 7200,
                  "offsite_copy_verified": False,
                  "business_operations_resumed": False}
        with report_path.open("x", encoding="utf-8") as stream:
            report_created = True
            json.dump(report, stream, ensure_ascii=False, indent=2, allow_nan=False)
        return report
    except Exception:
        if created:
            destination.unlink(missing_ok=True)
        if report_created:
            report_path.unlink(missing_ok=True)
        raise


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backup", type=Path, required=True)
    parser.add_argument("--destination", type=Path, required=True)
    args = parser.parse_args()
    report = restore_database(args.backup, args.destination)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["within_two_hour_target"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
