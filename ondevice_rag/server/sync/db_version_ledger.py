"""Server DB version history (상세설계서 v3 5.1절, 7.2절)."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Final

_ALLOWED_CHANGE_TYPES: Final[frozenset[str]] = frozenset({
    "DOC_ADDED",
    "DOC_REMOVED",
    "RULES_UPDATED",
    "EMBEDDING_CHANGED",
})


class DbVersionLedger:
    """Append-only DB version ledger.

    Call bump inside the same SQLite transaction as the corresponding catalog
    mutation, then commit once so the target catalog and its version move together.
    """

    @staticmethod
    def current_version(conn: sqlite3.Connection) -> int:
        row = conn.execute("SELECT COALESCE(MAX(version), 0) AS version FROM db_versions").fetchone()
        return int(row["version"] if isinstance(row, sqlite3.Row) else row[0])

    @staticmethod
    def bump(
        conn: sqlite3.Connection,
        change_type: str,
        doc_id: int | None = None,
    ) -> int:
        if change_type not in _ALLOWED_CHANGE_TYPES:
            raise ValueError(f"지원하지 않는 DB 변경 유형입니다: {change_type}")

        next_version = DbVersionLedger.current_version(conn) + 1
        changed_at = datetime.now(timezone.utc).isoformat()
        conn.execute(
            "INSERT INTO db_versions(version, change_type, doc_id, changed_at) VALUES (?, ?, ?, ?)",
            (next_version, change_type, doc_id, changed_at),
        )
        return next_version
