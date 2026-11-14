"""SQLite repository for key/value server settings."""
from __future__ import annotations

import sqlite3


class ServerSettingsRepository:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def get(self, key: str) -> str | None:
        row = self._connection.execute(
            "SELECT value FROM server_settings WHERE key = ?", (key,)
        ).fetchone()
        return None if row is None else str(row["value"])

    def set(self, key: str, value: str) -> None:
        self._connection.execute(
            """INSERT INTO server_settings(key, value) VALUES (?, ?)
               ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
            (key, value),
        )

    def delete(self, key: str) -> None:
        self._connection.execute("DELETE FROM server_settings WHERE key = ?", (key,))
