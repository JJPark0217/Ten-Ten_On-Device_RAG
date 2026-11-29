"""ISS-088: switching to WAL waits for other processes instead of failing at once."""
from __future__ import annotations

import sqlite3
import threading

import pytest

from ondevice_rag.ragcore import database
from ondevice_rag.ragcore.database import connect_database


class _ScriptedConnection:
    """Stands in for sqlite3.Connection: raises the given errors first, then answers `mode`."""

    def __init__(self, errors, mode="delete"):
        self.errors = list(errors)
        self.mode = mode
        self.statements = []

    def execute(self, sql):
        self.statements.append(sql)
        if self.errors:
            raise self.errors.pop(0)
        return self

    def fetchone(self):
        return (self.mode,)


@pytest.fixture
def sleeps(monkeypatch):
    calls = []
    monkeypatch.setattr(database.time, "sleep", calls.append)
    return calls


def test_lock_errors_are_retried_until_the_switch_succeeds(sleeps):
    conn = _ScriptedConnection([sqlite3.OperationalError("database is locked")] * 2)

    database._enable_wal(conn, timeout=10.0)

    assert conn.statements[-1] == "PRAGMA journal_mode = WAL"
    assert len(sleeps) == 2


def test_retry_delay_doubles_up_to_the_cap(sleeps):
    conn = _ScriptedConnection([sqlite3.OperationalError("database is locked")] * 6)

    database._enable_wal(conn, timeout=10.0)

    assert sleeps == [0.01, 0.02, 0.04, 0.08, 0.1, 0.1]


def test_retry_sleep_never_passes_the_deadline(monkeypatch, sleeps):
    clock = iter([100.0, 100.995])  # deadline 101.0, then 0.005 s left at the first failure
    monkeypatch.setattr(database.time, "monotonic", lambda: next(clock, 101.0))
    conn = _ScriptedConnection([sqlite3.OperationalError("database is locked")] * 2)

    with pytest.raises(sqlite3.OperationalError):
        database._enable_wal(conn, timeout=1.0)
    assert len(sleeps) == 1 and sleeps[0] == pytest.approx(0.005)


def _coded(message, code):
    error = sqlite3.OperationalError(message)
    error.sqlite_errorcode = code
    return error


@pytest.mark.parametrize("error, retried", [
    # Extended codes keep the primary code in the low byte (SQLITE_BUSY_SNAPSHOT = BUSY | 2 << 8).
    (_coded("x", sqlite3.SQLITE_BUSY | (2 << 8)), True),
    (_coded("x", sqlite3.SQLITE_LOCKED), True),
    # The code wins over the message when there is one.
    (_coded("locked", sqlite3.SQLITE_IOERR), False),
    # Without a code, the message decides.
    (sqlite3.OperationalError("database is busy"), True),
])
def test_lock_error_detection(error, retried, sleeps):
    assert database._is_lock_error(error) is retried


def test_lock_error_after_the_deadline_is_raised(sleeps):
    conn = _ScriptedConnection([sqlite3.OperationalError("database is locked")])

    with pytest.raises(sqlite3.OperationalError, match="locked"):
        database._enable_wal(conn, timeout=0.0)
    assert sleeps == []


def test_other_errors_are_not_retried(sleeps):
    conn = _ScriptedConnection([sqlite3.OperationalError("disk I/O error")])

    with pytest.raises(sqlite3.OperationalError, match="disk I/O"):
        database._enable_wal(conn, timeout=10.0)
    assert sleeps == []


def test_database_already_in_wal_is_not_switched_again():
    conn = _ScriptedConnection([], mode="wal")

    database._enable_wal(conn, timeout=10.0)

    assert conn.statements == ["PRAGMA journal_mode"]


def test_switch_waits_for_a_write_lock_held_by_another_connection(tmp_path):
    # A rollback-journal database whose write lock (BEGIN IMMEDIATE) another process holds:
    # the journal mode switch fails at once without the retry, even with a busy timeout.
    path = tmp_path / "new.sqlite3"
    setup = sqlite3.connect(path)
    setup.execute("CREATE TABLE t (x)")
    setup.commit()
    setup.close()
    holder = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    holder.execute("BEGIN IMMEDIATE")
    release = threading.Timer(0.3, lambda: holder.execute("COMMIT"))
    release.start()
    try:
        connection = connect_database(path, timeout=5.0)
        try:
            assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        finally:
            connection.close()
    finally:
        release.join()
        holder.close()
