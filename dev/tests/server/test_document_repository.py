"""DocumentRepository 시험 (S-35, 읽기 전용)."""
from __future__ import annotations

import sqlite3

import pytest

from ondevice_rag.server.storage.document_repository import (
    DocumentRepository,
    DocumentState,
)


def _doc(conn: sqlite3.Connection, name: str, version: str, level: int, status: str,
         chunks: int = 0, equipment: str = "공통") -> int:
    cur = conn.execute(
        """INSERT INTO documents(doc_name, version, access_level, equipment, status, chunk_count,
                                 original_path, file_hash, uploaded_at)
           VALUES (?, ?, ?, ?, ?, ?, 'p', 'h', '2026-01-01T00:00:00+00:00')""",
        (name, version, level, equipment, status, chunks),
    )
    return int(cur.lastrowid)


@pytest.fixture
def repo(conn):
    return DocumentRepository(conn)


def test_get_returns_state_or_none(conn, repo):
    d = _doc(conn, "A", "2.1", 3, "DELETING", 4, equipment="펌프")
    assert repo.get(d) == DocumentState(d, "A", "2.1", 3, "펌프", "DELETING", 4)
    assert repo.get(9999) is None
