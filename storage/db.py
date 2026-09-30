"""Database engine factory and connection helpers.

The rest of the application talks to the database only through the engine
created here, using the schema in :mod:`storage.schema`. Swapping backends
(SQLite -> Postgres/MySQL) is a matter of changing the URL passed in and
installing the matching driver; nothing else in the codebase needs to change.
"""
from __future__ import annotations

from typing import Optional
from pathlib import Path

from sqlalchemy import Engine, create_engine, event, inspect, text

from storage.schema import metadata

DEFAULT_DB_URL = "sqlite:///quant_research.db"


def _enable_sqlite_foreign_keys(engine: Engine) -> None:
    """SQLite ignores ``ON DELETE CASCADE`` unless PRAGMA foreign_keys is ON.

    Postgres/MySQL enforce foreign keys natively, so this hook is a no-op there.
    """

    @event.listens_for(engine, "connect")
    def _set_pragma(dbapi_connection, _connection_record):  # noqa: ANN001
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


def create_db_engine(db_url: str = DEFAULT_DB_URL, echo: bool = False) -> Engine:
    """Create a SQLAlchemy engine for the given URL.

    For SQLite we also enable WAL journaling (better read/write concurrency for
    a dashboard reading while a backtest writes) and per-connection foreign-key
    enforcement.
    """
    engine = create_engine(db_url, echo=echo, future=True)

    if engine.dialect.name == "sqlite":
        _enable_sqlite_foreign_keys(engine)

        @event.listens_for(engine, "connect")
        def _set_wal(dbapi_connection, _connection_record):  # noqa: ANN001
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.close()

    return engine


def create_all(engine: Engine) -> None:
    """Create any missing tables defined in the schema.

    Convenience for tests / fresh databases. In normal operation Alembic owns
    schema changes; prefer ``alembic upgrade head`` for managed environments.
    """
    metadata.create_all(engine)


def require_migrated_schema(engine: Engine) -> None:
    """Inspect only: application startup must never bootstrap an unversioned DB.

    Explicitly built in-memory fixtures have no migration journal. Persistent
    databases, including an unversioned create_all database, always need Alembic.
    """
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    if engine.dialect.name == "sqlite" and engine.url.database in {None, "", ":memory:"}:
        if set(metadata.tables) <= tables and all(
            set(table.columns.keys()) <= {column["name"] for column in inspector.get_columns(name)}
            for name, table in metadata.tables.items()):
            return
    from alembic.config import Config as AlembicConfig
    from alembic.script import ScriptDirectory
    configuration = AlembicConfig(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    expected = ScriptDirectory.from_config(configuration).get_current_head()
    with engine.connect() as connection:
        current = (connection.execute(text("SELECT version_num FROM alembic_version")).scalars().all()
                   if "alembic_version" in tables else [])
    if current != [expected]:
        raise RuntimeError("Database schema is not current; run alembic upgrade head for this database.")
    missing = set(metadata.tables) - tables
    if missing:
        raise RuntimeError("Database schema is incomplete; restore/migrate a consistent database: " + ", ".join(sorted(missing)))
    incomplete = [name for name, table in metadata.tables.items()
                  if not set(table.columns.keys()) <= {column["name"] for column in inspector.get_columns(name)}]
    if incomplete:
        raise RuntimeError("Database columns are incomplete; restore/migrate a consistent database: " + ", ".join(sorted(incomplete)))


_default_engine: Optional[Engine] = None


def get_engine(db_url: str = DEFAULT_DB_URL) -> Engine:
    """Return a process-wide singleton engine for the default URL.

    Repositories use this so the whole app shares one connection pool. Tests
    that need isolation should call :func:`create_db_engine` directly instead.
    """
    global _default_engine
    if _default_engine is None or str(_default_engine.url) != db_url:
        _default_engine = create_db_engine(db_url)
    return _default_engine
