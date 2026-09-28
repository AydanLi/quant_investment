from pathlib import Path
import sqlite3

from alembic import command
from alembic.config import Config
import pytest


def test_universe_migration_preserves_legacy_and_protects_new_evidence(tmp_path, monkeypatch):
    database = tmp_path / "lab.db"
    monkeypatch.setenv("QUANT_DB_URL", f"sqlite:///{database.as_posix()}")
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    command.upgrade(config, "7c3f2a0b5e41")
    with sqlite3.connect(database) as conn:
        conn.execute("INSERT INTO experiment_runs(config_json,config_hash) VALUES ('{}','unchanged')")
    command.upgrade(config, "head")
    with sqlite3.connect(database) as conn:
        assert conn.execute("SELECT config_hash,purpose FROM experiment_runs").fetchone() == ("unchanged", None)
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    command.downgrade(config, "7c3f2a0b5e41")
    command.upgrade(config, "head")
    with sqlite3.connect(database) as conn:
        conn.execute("INSERT INTO simulation_universe_drafts(name,baseline_config_json,candidate_tickers_json,declarations_json) VALUES ('saved','{}','[]','{}')")
    with pytest.raises(RuntimeError, match="Cannot discard"):
        command.downgrade(config, "7c3f2a0b5e41")
