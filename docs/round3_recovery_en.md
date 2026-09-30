# Round 3 backup, recovery and validation operations

[中文](round3_recovery.md)

This round provides consistent local backups, a 24-hour backup health check, timed recovery drills,
and one offline validation entry point. Start task installation with `-DryRun`.
DryRun completed; actual registration was denied by Windows permissions. No backups were automatically deleted and no off-device replication was completed.

## Consistent backup and recovery identity

```powershell
.\.venv\Scripts\python.exe -m scripts.backup_database --source quant_research.db --backup-directory .runtime/backups
.\.venv\Scripts\python.exe -m scripts.backup_database --check-health .runtime/backups
```

The tool uses the SQLite backup API inside a consistent read-only transaction, including committed WAL facts.
It does not copy an active database file directly. Keep each backup together with its `.db.manifest.json`.
The manifest records integrity, foreign keys, per-table counts and typed content hashes, schema versions/hash,
database file hash, actual UTC record time, code commit/source identity, dependency-lock hash and economic configuration identity.
The manifest also has its own content hash; ordinary verification rejects edited database contents, record times or configuration.

The default configuration is labelled `DEFAULT_APPLICATION_CONFIG`; it does not claim to describe an active account's
actual frozen settings. Historical experiments and frozen manifests remain intact in the database.
Callers with the actual configuration can pass it to `backup_database` as `Config`.
The tool does not collect `.env`, credential files or broker connection material, and excludes operational connection
fields from the configuration manifest. Database backups contain research/account records and require appropriate protection.
Hashes check integrity; they do not replace trusted offsite custody or signatures.

`HEALTHY` means the most recent verifiable copy is no more than 24 hours old.
`STALE`, `MISSING` and `INVALID` produce a nonzero exit code. Other invalid copies remain listed and are not deleted.
With local copies only, `offsite_copy_verified` remains false. Old backups without a current manifest are not
automatically accepted as recovery evidence; their files remain untouched.

## Daily 03:00 ET and missed-run catch-up

```powershell
.\scripts\install_daily_backup.ps1 -DryRun
```

On a Windows host using `Eastern Standard Time`, Task Scheduler triggers daily at local 03:00,
following Eastern daylight-saving changes. `StartWhenAvailable` catches up after a missed run,
and `IgnoreNew` prevents overlapping jobs. The task uses the current user's S4U identity without storing a password,
and is limited to a locally readable source and locally writable backup folder.
DryRun displays the locked Python environment, working directory and database/backup paths.

The installer explicitly blocks other host timezones and requires the correct trigger configuration first;
it never changes the operating-system timezone. DryRun never calls the registration interface.
After approving and checking the proposal, the user can remove `-DryRun` to register it; existing task names are not overwritten.
The host was verified as Eastern. Registration returned Access is denied; no matching task exists. Run the installer in an administrator PowerShell terminal. The daily schedule is not active.
Offline hosts, shutdowns or permission failures can still exceed 24 hours: inspect the health check and Task Scheduler's
last result. No new external notification or offsite replication promise is made.

## Recovery drill to a new path

```powershell
.\.venv\Scripts\python.exe -m scripts.restore_database --backup .runtime/backups/SELECTED_BACKUP.db --destination .runtime/recovery/NEW_RECOVERY.db
```

Select an existing backup with a verifiable manifest. The destination must be new:
the entry point refuses to overwrite the source, backup or any existing recovery output.
Before restoration, the application checkout must match the current schema; the tool does not silently upgrade old schemas.
For older backups, rehearse with matching code and then migrate a separate copy through the approved process.
Never connect old application logic directly to a database containing new accounting facts.

Restoration verifies schema/version, foreign keys, integrity and per-table contents, then creates `.db.restore.json`
with actual elapsed time and a 7,200-second target. `within_two_hour_target` refers only to this database restoration
and verification. It does not prove environment rebuilding, event replay, independent reconciliation,
human risk recovery or business restart; `business_operations_resumed` remains false.
Before reconnecting the application, check the recorded source/dependency/economic identities and replay post-backup
facts under the existing admission and reconciliation rules.

## Unified offline validation and Windows CI

```powershell
.\.venv\Scripts\python.exe -m scripts.validate_project
```

The entry point checks `.python-version`, `constraints.lock` and `pip check`, runs all offline tests,
upgrades a brand-new temporary database with Alembic and checks its schema, and verifies local file links
in root documents and `docs`. It overrides migration, mirror-database and mirror-result targets with temporary paths.
Tests use an isolated working directory, permit SQLite files only within it or in memory, and block requests,
curl and Python socket network access. It fetches no market data and sends no real notifications.

`.github/workflows/validate.yml` installs the existing locked dependencies on Windows and calls the same entry point,
without new dependencies. A local pass does not mean a GitHub runner has executed the workflow;
confirm remote results after a commit and push.

Offline regressions cover BLOB/count/content preservation, foreign-key rejection, database and manifest modification,
24-hour health boundaries, nonempty current-schema recovery, old-version rejection, destination reuse rejection,
isolated migration targets, out-of-directory SQLite rejection, local links and DryRun behaviour under both Eastern
and non-Eastern host timezones.

## Actual host drill (2026-09-29 ET)

Identity-bearing consistent backups were created before upgrade and after new reassessment.
`.runtime/backups/round3-after-requalification.db` restored to the new `.runtime/round3-restored-drill.db`.
Schema is `9e5c7b3d1a20`; integrity, foreign keys, row counts and every table digest match.
Restore plus verification took 34.949 seconds, below the 7,200-second target. This excludes application restart
and replay of later facts. Evidence: `.runtime/round3-restored-drill.db.restore.json`.

In administrator PowerShell at the project directory, after reviewing DryRun:

```powershell
.\scripts\install_daily_backup.ps1
```

The task is not installed. A single manual backup does not prove sustained achievement of the 24-hour RPO target.
