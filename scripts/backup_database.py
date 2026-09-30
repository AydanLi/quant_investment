"""Create consistent SQLite backups and check the 24-hour recovery-point target."""

from __future__ import annotations

import argparse
import base64
from contextlib import closing
from hashlib import sha256
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter

from config.settings import Config
from research.runtime import OPERATIONAL_FIELDS, capture_code_identity, canonical_hash, config_payload


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def file_hash(path: Path) -> str:
    digest = sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _quoted(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _typed_value(value):
    if value is None:
        return ["null", None]
    if isinstance(value, bytes):
        return ["blob", base64.b64encode(value).decode("ascii")]
    return [type(value).__name__, value]


def database_fingerprint(connection: sqlite3.Connection) -> dict[str, object]:
    integrity = [row[0] for row in connection.execute("PRAGMA integrity_check")]
    if integrity != ["ok"]:
        raise RuntimeError(f"Database integrity check failed: {integrity}")
    violations = connection.execute("PRAGMA foreign_key_check").fetchall()
    if violations:
        raise RuntimeError(f"Database foreign key check failed: {len(violations)} violations")
    schema = connection.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name"
    ).fetchall()
    tables = {}
    for kind, name, _, _ in schema:
        if kind != "table":
            continue
        columns = [row[1] for row in connection.execute(f"PRAGMA table_info({_quoted(name)})")]
        order = ",".join(str(position) for position in range(1, len(columns) + 1))
        digest, count = sha256(), 0
        for row in connection.execute(f"SELECT {','.join(map(_quoted, columns))} FROM {_quoted(name)} ORDER BY {order}"):
            digest.update(json.dumps([_typed_value(value) for value in row], ensure_ascii=False,
                                     separators=(",", ":"), allow_nan=False).encode("utf-8"))
            digest.update(b"\n")
            count += 1
        tables[name] = {"columns": columns, "row_count": count, "content_hash": digest.hexdigest()}
    versions = ([] if "alembic_version" not in tables else
                [row[0] for row in connection.execute("SELECT version_num FROM alembic_version ORDER BY version_num")])
    return {"integrity": "ok", "foreign_key_violations": 0,
            "schema_hash": canonical_hash(schema), "schema_versions": versions, "tables": tables}


def manifest_path(database: Path) -> Path:
    return database.with_suffix(database.suffix + ".manifest.json")


def _recovery_identity(config: Config | None) -> dict[str, object]:
    economic = {key: value for key, value in config_payload(config or Config()).items()
                if key not in OPERATIONAL_FIELDS}
    return {"code_identity": capture_code_identity(),
            "lock_sha256": file_hash(PROJECT_ROOT / "constraints.lock"),
            "economic_config": economic, "economic_config_hash": canonical_hash(economic),
            "configuration_basis": "SUPPLIED_BACKUP_CONFIG" if config is not None else "DEFAULT_APPLICATION_CONFIG"}


def backup_database(source: Path, destination: Path, *, config: Config | None = None) -> Path:
    source = source.resolve()
    destination = destination.resolve()
    if not source.is_file():
        raise FileNotFoundError(f"Database does not exist: {source}")
    if source == destination:
        raise ValueError("Backup destination must differ from source database")

    destination.parent.mkdir(parents=True, exist_ok=True)
    sidecar = manifest_path(destination)
    auxiliary = [Path(str(destination) + suffix) for suffix in ("-wal", "-shm", "-journal")]
    if destination.exists() or sidecar.exists() or any(path.exists() for path in auxiliary):
        raise FileExistsError(f"Refusing to overwrite backup: {destination}")
    started = perf_counter()
    identity = _recovery_identity(config)
    created, sidecar_created = False, False
    try:
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as source_db:
            # A stable read transaction includes WAL facts without a raw-file
            # copy or a race against writers during the content comparison.
            source_db.execute("BEGIN")
            expected = database_fingerprint(source_db)
            destination.open("xb").close()
            created = True
            with closing(sqlite3.connect(destination)) as backup_db:
                source_db.backup(backup_db)
                actual = database_fingerprint(backup_db)
            if expected != actual:
                raise RuntimeError("Backup table/schema content differs from its consistent source snapshot.")
        manifest = {"manifest_version": 1, "created_at": datetime.now(timezone.utc).isoformat(),
                    "source": str(source), "database_sha256": file_hash(destination),
                    "database": actual, "identity": identity,
                    "elapsed_seconds": perf_counter() - started,
                    "offsite_copy_verified": False}
        manifest["manifest_sha256"] = canonical_hash(manifest)
        with sidecar.open("x", encoding="utf-8") as stream:
            sidecar_created = True
            json.dump(manifest, stream, ensure_ascii=False, indent=2, allow_nan=False)
    except Exception:
        if created:
            destination.unlink(missing_ok=True)
            if sidecar_created:
                sidecar.unlink(missing_ok=True)
        raise
    return destination


def verify_backup(database: Path) -> dict[str, object]:
    database = database.resolve()
    payload = json.loads(manifest_path(database).read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("Backup manifest must contain an object.")
    claimed_hash = payload.get("manifest_sha256")
    content = {key: value for key, value in payload.items() if key != "manifest_sha256"}
    if claimed_hash != canonical_hash(content):
        raise ValueError("Backup manifest content hash is missing or inconsistent.")
    if payload.get("manifest_version") != 1 or payload.get("database_sha256") != file_hash(database):
        raise ValueError("Backup hash/manifest is missing, unsupported or inconsistent.")
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
        if database_fingerprint(connection) != payload.get("database"):
            raise ValueError("Backup table/schema content does not match its manifest.")
    if not isinstance(payload.get("identity"), dict) or not isinstance(payload.get("created_at"), str):
        raise ValueError("Backup manifest lacks recovery identity or record time.")
    if datetime.fromisoformat(payload["created_at"]).tzinfo is None:
        raise ValueError("Backup manifest record time must be timezone-aware.")
    identity = payload["identity"]
    if identity.get("economic_config_hash") != canonical_hash(identity.get("economic_config")):
        raise ValueError("Backup economic configuration does not match its manifest hash.")
    return payload


def backup_health(directory: Path, *, as_of: datetime | None = None) -> dict[str, object]:
    now = as_of or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("Backup health time must be timezone-aware.")
    valid, invalid = [], []
    for sidecar in directory.glob("*.manifest.json"):
        database = Path(str(sidecar).removesuffix(".manifest.json"))
        try:
            manifest = verify_backup(database)
            recorded = datetime.fromisoformat(manifest["created_at"])
            if recorded.tzinfo is None or recorded > now:
                raise ValueError("Backup record time is missing timezone or lies in the future.")
            valid.append((recorded, database))
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
            invalid.append({"backup": str(database), "error": f"{type(exc).__name__}: {exc}"})
    result = {"status": "INVALID" if invalid else "MISSING", "as_of": now.isoformat(),
              "rpo_hours": 24, "invalid_backups": invalid, "offsite_copy_verified": False}
    if valid:
        recorded, latest = max(valid)
        age = (now - recorded).total_seconds() / 3600.
        result.update(status="HEALTHY" if age <= 24 else "STALE", latest_backup=str(latest), age_hours=age)
    return result


def _default_destination(directory: Path | None = None) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    return (directory or Path(".runtime")) / f"quant_research_backup_{stamp}.db"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path("quant_research.db"))
    parser.add_argument("--destination", type=Path)
    parser.add_argument("--backup-directory", type=Path)
    parser.add_argument("--check-health", type=Path, metavar="BACKUP_DIRECTORY")
    args = parser.parse_args()
    if args.check_health is not None:
        result = backup_health(args.check_health)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["status"] == "HEALTHY" else 1
    result = backup_database(args.source, args.destination or _default_destination(args.backup_directory))
    print(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

