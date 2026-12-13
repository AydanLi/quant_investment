import json
import os
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from scripts import backup_database as backup


def _sample_database(path):
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE sample (id INTEGER PRIMARY KEY, value BLOB)")
        connection.execute("INSERT INTO sample VALUES (1, ?)", (b"preserved\x00bytes",))
    return path


def test_backup_manifest_preserves_record_counts_and_typed_table_content(tmp_path):
    source = _sample_database(tmp_path / "source.db")
    destination = tmp_path / "backup.db"
    backup.backup_database(source, destination)
    manifest_path = destination.with_suffix(".db.manifest.json")
    assert manifest_path.is_file()
    manifest = backup.verify_backup(destination)
    assert manifest["database"]["tables"]["sample"]["row_count"] == 1
    assert len(manifest["database"]["tables"]["sample"]["content_hash"]) == 64
    assert manifest["database"]["foreign_key_violations"] == 0
    assert manifest["identity"]["code_identity"]["source_hash"]
    assert manifest["identity"]["lock_sha256"]
    assert "db_url" not in manifest["identity"]["economic_config"]


def test_backup_refuses_foreign_key_violations_without_touching_source(tmp_path):
    source, destination = tmp_path / "broken.db", tmp_path / "backup.db"
    with sqlite3.connect(source) as connection:
        connection.execute("CREATE TABLE parent (id INTEGER PRIMARY KEY)")
        connection.execute("CREATE TABLE child (parent_id INTEGER REFERENCES parent(id))")
        connection.execute("INSERT INTO child VALUES (42)")
    original = source.read_bytes()
    with pytest.raises(RuntimeError, match="foreign key"):
        backup.backup_database(source, destination)
    assert source.read_bytes() == original
    assert not destination.exists()


def test_backup_includes_committed_wal_records(tmp_path):
    source, destination = tmp_path / "active.db", tmp_path / "backup.db"
    writer = sqlite3.connect(source)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE facts (value TEXT)")
        writer.execute("INSERT INTO facts VALUES ('committed in WAL')")
        writer.commit()
        assert Path(str(source) + "-wal").is_file()
        backup.backup_database(source, destination)
        with sqlite3.connect(destination) as actual:
            assert actual.execute("SELECT value FROM facts").fetchall() == [("committed in WAL",)]
        assert backup.verify_backup(destination)["database"]["tables"]["facts"]["row_count"] == 1
    finally:
        writer.close()


def test_backup_refuses_an_existing_destination_wal_file(tmp_path):
    source, destination = _sample_database(tmp_path / "source.db"), tmp_path / "backup.db"
    wal = Path(str(destination) + "-wal")
    wal.write_bytes(b"existing output")
    with pytest.raises(FileExistsError):
        backup.backup_database(source, destination)
    assert wal.read_bytes() == b"existing output"
    assert not destination.exists()


def test_modified_backup_fails_manifest_verification(tmp_path):
    source = _sample_database(tmp_path / "source.db")
    destination = tmp_path / "backup.db"
    backup.backup_database(source, destination)
    with sqlite3.connect(destination) as connection:
        connection.execute("UPDATE sample SET value='modified'")
    with pytest.raises(ValueError, match="hash|manifest"):
        backup.verify_backup(destination)


def test_backup_health_uses_verified_record_time_and_24_hour_rpo(tmp_path):
    source = _sample_database(tmp_path / "source.db")
    directory = tmp_path / "backups"
    destination = directory / "backup.db"
    backup.backup_database(source, destination)
    recorded = datetime.fromisoformat(backup.verify_backup(destination)["created_at"])
    assert backup.backup_health(directory, as_of=recorded + timedelta(hours=23))["status"] == "HEALTHY"
    assert backup.backup_health(directory, as_of=recorded + timedelta(hours=25))["status"] == "STALE"
    assert backup.backup_health(tmp_path / "missing", as_of=recorded)["status"] == "MISSING"


def test_editing_manifest_record_time_cannot_make_a_backup_healthy(tmp_path):
    source = _sample_database(tmp_path / "source.db")
    directory = tmp_path / "backups"
    destination = directory / "backup.db"
    backup.backup_database(source, destination)
    sidecar = backup.manifest_path(destination)
    payload = json.loads(sidecar.read_text(encoding="utf-8"))
    payload["created_at"] = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    sidecar.write_text(json.dumps(payload), encoding="utf-8")
    health = backup.backup_health(directory)
    assert health["status"] == "INVALID"
    assert health["invalid_backups"]


def _migrated_source(tmp_path, monkeypatch):
    from alembic import command
    from alembic.config import Config as AlembicConfig
    root = Path(__file__).resolve().parents[1]
    source = tmp_path / "current.db"
    monkeypatch.setenv("QUANT_DB_URL", f"sqlite:///{source.as_posix()}")
    command.upgrade(AlembicConfig(str(root / "alembic.ini")), "head")
    with sqlite3.connect(source) as connection:
        connection.execute("INSERT INTO universe_versions (version,effective_date,status,seed_tickers_json,rules_json) VALUES ('UV-RESTORE','2026-10-01','draft','[\"SPY\"]','{}')")
    return source


def test_restore_verifies_current_schema_content_and_elapsed_recovery(tmp_path, monkeypatch):
    from scripts.restore_database import restore_database
    source = _migrated_source(tmp_path, monkeypatch)
    snapshot, restored = tmp_path / "backup.db", tmp_path / "restored.db"
    backup.backup_database(source, snapshot)
    report = restore_database(snapshot, restored)
    assert report["status"] == "VERIFIED"
    assert 0 <= report["elapsed_seconds"] < 7200
    assert report["within_two_hour_target"] is True
    with sqlite3.connect(source) as original, sqlite3.connect(restored) as actual:
        assert original.execute("SELECT * FROM universe_versions").fetchall() == actual.execute("SELECT * FROM universe_versions").fetchall()
        assert original.execute("SELECT version_num FROM alembic_version").fetchall() == actual.execute("SELECT version_num FROM alembic_version").fetchall()
    with pytest.raises(FileExistsError):
        restore_database(snapshot, restored)


def test_restore_refuses_a_corrupted_backup_before_creating_a_destination(tmp_path):
    from scripts.restore_database import restore_database
    source = _sample_database(tmp_path / "source.db")
    snapshot, destination = tmp_path / "backup.db", tmp_path / "restored.db"
    backup.backup_database(source, snapshot)
    with sqlite3.connect(snapshot) as connection:
        connection.execute("DELETE FROM sample")
    with pytest.raises(ValueError, match="hash|manifest"):
        restore_database(snapshot, destination)
    assert not destination.exists()


def test_restore_refuses_an_old_schema_version_even_when_tables_are_complete(tmp_path, monkeypatch):
    from scripts.restore_database import restore_database
    source = _migrated_source(tmp_path, monkeypatch)
    with sqlite3.connect(source) as connection:
        connection.execute("UPDATE alembic_version SET version_num='previous-version'")
    snapshot, destination = tmp_path / "backup.db", tmp_path / "restored.db"
    backup.backup_database(source, snapshot)
    with pytest.raises(RuntimeError, match="schema is not current"):
        restore_database(snapshot, destination)
    assert not destination.exists()


def test_local_document_check_reports_a_broken_target_and_ignores_urls(tmp_path):
    from scripts.validate_project import check_document_links
    (tmp_path / "README.md").write_text("[ok](https://example.com) [bad](docs/missing.md)", encoding="utf-8")
    errors = check_document_links(tmp_path)
    assert len(errors) == 1
    assert "docs/missing.md" in errors[0]


@pytest.mark.skipif(os.name != "nt" or shutil.which("git") is None, reason="Windows process environment")
def test_validation_preserves_inherited_empty_git_setting(tmp_path):
    # On Windows a fresh child can inherit an empty value, but assigning it through
    # os.environ deletes it from the native environment seen by Git.
    program = """
import subprocess
from pathlib import Path
from unittest.mock import patch
from scripts import validate_project as validation
run = subprocess.run
def check_git(*args):
    return run(['git', 'config', '--get', 'roundfive.empty']).returncode
with patch.object(validation, '_run_tests', check_git), patch.object(validation.subprocess, 'run'):
    validation.validate_project(Path(__import__('sys').argv[1]))
assert check_git() == 0
"""
    env = dict(os.environ, GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="roundfive.empty", GIT_CONFIG_VALUE_0="")
    subprocess.run([sys.executable, "-B", "-c", program, str(tmp_path)], env=env,
                   cwd=Path(__file__).resolve().parents[1], check=True)


def test_validation_forces_new_database_and_isolated_test_directory(tmp_path, monkeypatch):
    from scripts import validate_project as validation
    (tmp_path / "README.md").write_text("No local links.", encoding="utf-8")
    commands = []

    def fake_command(arguments, *, cwd, env, check):
        assert check is True
        commands.append((arguments, cwd, dict(env)))
        return subprocess.CompletedProcess(arguments, 0)

    observed_tests = []
    monkeypatch.setenv("QUANT_DB_URL", "sqlite:///business_must_not_be_used.db")
    monkeypatch.setenv("QUANT_MIRROR_DB_URL", "sqlite:///mirror_must_not_be_used.db")
    monkeypatch.setenv("QUANT_MIRROR_OPTIMIZATION_PATH", "business_result_must_not_be_read.json")
    monkeypatch.setattr(validation.subprocess, "run", fake_command)
    monkeypatch.setattr(validation, "_run_tests", lambda root, workdir: observed_tests.append(workdir) or 0)
    result = validation.validate_project(tmp_path)
    assert result["status"] == "PASSED"
    migrations = [item for item in commands if "alembic" in item[0]]
    assert len(migrations) == 2
    assert migrations[0][2]["QUANT_DB_URL"] != "sqlite:///business_must_not_be_used.db"
    assert migrations[0][2]["QUANT_DB_URL"] == migrations[1][2]["QUANT_DB_URL"]
    assert "mirror_must_not_be_used.db" not in migrations[0][2]["QUANT_MIRROR_DB_URL"]
    assert "business_result_must_not_be_read.json" not in migrations[0][2]["QUANT_MIRROR_OPTIMIZATION_PATH"]
    assert observed_tests and observed_tests[0] != tmp_path


def test_offline_tests_cannot_open_sqlite_outside_the_isolated_directory(tmp_path, monkeypatch):
    from scripts.validate_project import _run_tests
    root, workdir = tmp_path / "checkout", tmp_path / "isolated"
    root.mkdir()
    workdir.mkdir()
    business = _sample_database(root / "business.db")
    original = business.read_bytes()
    original_cwd = Path.cwd()

    def controlled_tests(arguments):
        assert Path.cwd() == workdir
        with pytest.raises(RuntimeError, match="isolated"):
            sqlite3.connect(business)
        with pytest.raises(RuntimeError, match="isolated"):
            sqlite3.dbapi2.connect(business.as_uri() + "?mode=ro", uri=True)
        with sqlite3.connect("test.db") as allowed:
            allowed.execute("CREATE TABLE allowed (id INTEGER)")
        with sqlite3.connect(":memory:") as memory:
            memory.execute("SELECT 1")
        return 0

    monkeypatch.setattr(pytest, "main", controlled_tests)
    assert _run_tests(root, workdir) == 0
    assert Path.cwd() == original_cwd
    assert business.read_bytes() == original
    assert (workdir / "test.db").exists()


@pytest.mark.skipif(shutil.which("powershell") is None, reason="Windows Task Scheduler installer")
@pytest.mark.parametrize("timezone_id,expected_code", [("Eastern Standard Time", 0), ("China Standard Time", 1)])
def test_daily_backup_dry_run_never_registers_and_rejects_wrong_timezone(tmp_path, timezone_id, expected_code):
    script = Path(__file__).resolve().parents[1] / "scripts" / "install_daily_backup.ps1"
    source = _sample_database(tmp_path / "source.db")
    quoted_script = str(script).replace("'", "''")
    quoted_source = str(source).replace("'", "''")
    code = (f"function Get-TimeZone {{ [pscustomobject]@{{ Id='{timezone_id}' }} }}; "
            "function Register-ScheduledTask { throw 'Unexpected task registration' }; "
            f"& '{quoted_script}' -DatabasePath '{quoted_source}' -DryRun")
    result = subprocess.run(["powershell", "-NoProfile", "-Command", code], capture_output=True, text=True)
    assert result.returncode == expected_code
    if expected_code == 0:
        proposal = json.loads(result.stdout)
        assert proposal["time_et"] == "03:00"
        assert proposal["start_when_available"] is True
        assert proposal["registered"] is False
    else:
        assert "Eastern Standard Time" in result.stderr


@pytest.mark.skipif(shutil.which("powershell") is None, reason="Windows Task Scheduler installer")
def test_backup_installer_cannot_claim_success_without_a_registered_task(tmp_path):
    script = Path(__file__).resolve().parents[1] / "scripts" / "install_daily_backup.ps1"
    source = _sample_database(tmp_path / "source.db")
    quoted_script = str(script).replace("'", "''")
    quoted_source = str(source).replace("'", "''")
    code = ("function Get-TimeZone { [pscustomobject]@{ Id='Eastern Standard Time' } }; "
            "function New-ScheduledTaskAction { [pscustomobject]@{} }; "
            "function New-ScheduledTaskTrigger { [pscustomobject]@{} }; "
            "function New-ScheduledTaskSettingsSet { [pscustomobject]@{} }; "
            "function New-ScheduledTaskPrincipal { [pscustomobject]@{} }; "
            "function Register-ScheduledTask { $null }; "
            "function Get-ScheduledTask { throw 'No task was installed' }; "
            f"& '{quoted_script}' -DatabasePath '{quoted_source}'")
    result = subprocess.run(["powershell", "-NoProfile", "-Command", code], capture_output=True, text=True)
    assert result.returncode != 0
    assert '"registered":  true' not in result.stdout
