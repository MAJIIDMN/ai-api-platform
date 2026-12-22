"""One SQL database with explicit read and write transactions, on SQLite or Postgres."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any

from sqlalchemy import Connection, MetaData, Table, create_engine, event
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.engine import make_url


class Database:
    def __init__(self, url: str, metadata: MetaData, *, synchronous: str = "NORMAL"):
        # hide_parameters: database errors are logged and would otherwise print documents.
        self._engine = create_engine(url, hide_parameters=True)
        self._writer = self._engine.execution_options(apiplatform_write=True)
        self._lock: Any = nullcontext()
        if self._engine.dialect.name == "sqlite":
            # SQLite has one writer; queueing threads here avoids its sleep-and-retry busy loop.
            self._lock = threading.Lock()
            Path(make_url(url).database or "").parent.mkdir(parents=True, exist_ok=True)
            self._configure_sqlite(synchronous)
        metadata.create_all(self._engine)

    def _configure_sqlite(self, synchronous: str) -> None:
        @event.listens_for(self._engine, "connect")
        def _connect(connection, _record) -> None:
            connection.isolation_level = None  # SQLAlchemy sends BEGIN itself, below
            connection.execute("PRAGMA busy_timeout=5000")
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute(f"PRAGMA synchronous={synchronous}")
            connection.execute("PRAGMA foreign_keys=ON")

        @event.listens_for(self._engine, "begin")
        def _begin(connection: Connection) -> None:
            # A deferred BEGIN that later writes can fail with SQLITE_BUSY without waiting.
            write = connection.get_execution_options().get("apiplatform_write")
            connection.exec_driver_sql("BEGIN IMMEDIATE" if write else "BEGIN")

    @contextmanager
    def read(self) -> Iterator[Connection]:
        with self._engine.connect() as connection:
            yield connection

    @contextmanager
    def write(self) -> Iterator[Connection]:
        """Commits on success, rolls back on any exception."""
        with self._lock, self._writer.begin() as connection:
            yield connection

    def close(self) -> None:
        self._engine.dispose()


def upsert(connection: Connection, table: Table):
    """The dialect's INSERT, which has `on_conflict_do_*` on both SQLite and Postgres."""
    dialect = postgresql if connection.dialect.name == "postgresql" else sqlite
    return dialect.insert(table)


def insert_new(connection: Connection, table: Table, **row: Any) -> bool:
    """Insert unless a unique key already exists. True when the row is new."""
    statement = upsert(connection, table).values(**row).on_conflict_do_nothing()
    return connection.execute(statement).rowcount == 1
