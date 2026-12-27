from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from alembic import context
from sqlalchemy import event
from sqlalchemy.engine import Connection, Engine

from allbrain.models.entities import SQLModel

target_metadata = SQLModel.metadata


def run_migrations_online() -> None:
    supplied = context.config.attributes["connection"]
    if isinstance(supplied, Engine):
        with supplied.connect() as connection:
            _run(connection)
    else:
        _run(supplied)


def _run(connection: Connection) -> None:
    with _one_sqlite_transaction(connection):
        context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)
        with context.begin_transaction():
            context.run_migrations()


@contextmanager
def _one_sqlite_transaction(connection: Connection) -> Iterator[None]:
    """Make the whole upgrade one SQLite write transaction.

    The sqlite3 driver commits every CREATE/ALTER/DROP on its own by default. A
    process killed between two of them would leave a half-migrated database that
    no later start can finish, and a live writer could slip in between.
    """
    if connection.dialect.name != "sqlite" or connection.in_transaction():
        yield
        return
    driver = connection.connection.driver_connection
    prior = driver.isolation_level

    def _begin(conn: Connection) -> None:
        conn.exec_driver_sql("BEGIN IMMEDIATE")

    driver.isolation_level = None
    event.listen(connection, "begin", _begin)
    try:
        yield
    finally:
        event.remove(connection, "begin", _begin)
        if connection.in_transaction():
            connection.rollback()
        driver.isolation_level = prior


run_migrations_online()
