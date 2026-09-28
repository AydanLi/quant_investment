from pathlib import Path
import sqlite3

from alembic import command
from alembic.config import Config
import pytest


def test_round2_migration_preserves_legacy_and_refuses_evidence_loss(tmp_path, monkeypatch):
    database = tmp_path / "round2.db"
    monkeypatch.setenv("QUANT_DB_URL", f"sqlite:///{database.as_posix()}")
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    command.upgrade(config, "6b2e1d9a4f30")
    with sqlite3.connect(database) as conn:
        conn.execute("INSERT INTO experiment_runs(config_json,config_hash) VALUES ('{}','legacy-hash')")
    command.upgrade(config, "head")
    with sqlite3.connect(database) as conn:
        assert conn.execute("SELECT config_hash FROM experiment_runs").fetchone()[0] == "legacy-hash"
        assert conn.execute("SELECT COUNT(*) FROM payment_evidence").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM research_policies").fetchone()[0] == 0
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    command.downgrade(config, "6b2e1d9a4f30")
    command.upgrade(config, "head")
    with sqlite3.connect(database) as conn:
        conn.execute("INSERT INTO payment_evidence(event_key,entitlement_hash,status,evidence_json,record_hash,recorded_by) VALUES ('SPY|2024-01-02|dividend','hash','CONFIRMED','{}','record','reviewer')")
    with pytest.raises(RuntimeError, match="Cannot discard"):
        command.downgrade(config, "6b2e1d9a4f30")
