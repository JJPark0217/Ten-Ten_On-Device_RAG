"""Shared SQLite connection utilities for the server and device."""
from __future__ import annotations

import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


def get_user_version(connection: sqlite3.Connection) -> int:
    """Read SQLite's application-managed schema version (PRAGMA user_version)."""
    row = connection.execute("PRAGMA user_version").fetchone()
    return int(row[0])


_WAL_RETRY_FIRST_DELAY_S = 0.01
_WAL_RETRY_MAX_DELAY_S = 0.1


def _is_lock_error(error: sqlite3.OperationalError) -> bool:
    code = getattr(error, "sqlite_errorcode", None)
    if code is not None:
        return code & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
    message = str(error).lower()
    return "locked" in message or "busy" in message


def _enable_wal(connection: sqlite3.Connection, timeout: float) -> None:
    """Switch the database to WAL, waiting for other processes up to `timeout` seconds (ISS-088).

    Changing the journal mode does not wait on the busy handler: when several processes open a new
    database at once, the switch fails at once with "database is locked". WAL is stored in the file,
    so a database that is already WAL is left alone and only the first switch is retried.
    """
    deadline = time.monotonic() + timeout
    delay = _WAL_RETRY_FIRST_DELAY_S
    while True:
        try:
            mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
            if str(mode).lower() != "wal":
                connection.execute("PRAGMA journal_mode = WAL")
            return
        except sqlite3.OperationalError as error:
            remaining = deadline - time.monotonic()
            if not _is_lock_error(error) or remaining <= 0:
                raise
            time.sleep(min(delay, remaining))
            delay = min(delay * 2, _WAL_RETRY_MAX_DELAY_S)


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
        _enable_wal(connection, timeout)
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
