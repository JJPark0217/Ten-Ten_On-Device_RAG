"""Shared SQLite connection utilities for the server and device."""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


def get_user_version(connection: sqlite3.Connection) -> int:
    """Read SQLite's application-managed schema version (PRAGMA user_version)."""
    row = connection.execute("PRAGMA user_version").fetchone()
    return int(row[0])


def set_user_version(connection: sqlite3.Connection, version: int) -> None:
    """Set SQLite's schema version after validating its signed 32-bit range."""
    if isinstance(version, bool) or not isinstance(version, int) or not 0 <= version <= 2**31 - 1:
        raise ValueError("SQLite user_version must be an integer between 0 and 2147483647")
    connection.execute(f"PRAGMA user_version = {version}")


def connect_database(
    database_path: str | Path,
    *,
    timeout: float = 10.0,
    check_same_thread: bool = False,
) -> sqlite3.Connection:
    """Create a configured SQLite connection.

    Parent directories are created for file-backed databases. Passing
    ":memory:" creates an in-memory database without creating directories.
    """
    if timeout < 0:
        raise ValueError("timeout은 0 이상이어야 합니다.")

    path_value = str(database_path)
    if path_value != ":memory:":
        path = Path(path_value)
        path.parent.mkdir(parents=True, exist_ok=True)
        path_value = str(path)

    connection = sqlite3.connect(
        path_value,
        timeout=timeout,
        isolation_level="DEFERRED",
        check_same_thread=check_same_thread,
    )
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA synchronous = FULL")
        connection.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)}")
    except Exception:
        connection.close()
        raise
    return connection


@contextmanager
def database_connection(
    database_path: str | Path,
    *,
    timeout: float = 10.0,
    check_same_thread: bool = False,
) -> Iterator[sqlite3.Connection]:
    """Yield a connection and commit or roll back the transaction."""
    connection = connect_database(
        database_path,
        timeout=timeout,
        check_same_thread=check_same_thread,
    )
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
