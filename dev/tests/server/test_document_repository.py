"""DocumentRepository 시험 (S-35, 읽기 전용)."""
from __future__ import annotations

import sqlite3

import pytest

from ondevice_rag.server.storage.document_repository import (
    DocSummary,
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


def test_list_registered_up_to_filters_status_and_level(conn, repo):
    a = _doc(conn, "A", "1.0", 1, "REGISTERED", 5)
    b = _doc(conn, "B", "1.0", 2, "REGISTERED", 7)
    _doc(conn, "C", "1.0", 3, "REGISTERED", 9)
    _doc(conn, "D", "1.0", 1, "PROCESSING")
    _doc(conn, "E", "1.0", 1, "DELETING", 2)
    assert repo.list_registered_up_to(2) == [
        DocSummary(a, "A", "1.0", 1, 5),
        DocSummary(b, "B", "1.0", 2, 7),
    ]
    assert [d.doc_name for d in repo.list_registered_up_to(1)] == ["A"]
    assert [d.doc_name for d in repo.list_registered_up_to(3)] == ["A", "B", "C"]


def test_list_registered_empty_and_ordered_by_doc_id(conn, repo):
    assert repo.list_registered_up_to(3) == []
    ids = [_doc(conn, n, "1.0", lv, "REGISTERED") for n, lv in (("Z", 3), ("A", 1), ("M", 2))]
    assert [d.doc_id for d in repo.list_registered_up_to(3)] == ids


@pytest.mark.parametrize("level", [0, 4, -1, True, None])
def test_list_registered_rejects_bad_level(repo, level):
    with pytest.raises(ValueError):
        repo.list_registered_up_to(level)


def test_get_returns_state_or_none(conn, repo):
    d = _doc(conn, "A", "2.1", 3, "DELETING", 4, equipment="펌프")
    assert repo.get(d) == DocumentState(d, "A", "2.1", 3, "펌프", "DELETING", 4)
    assert repo.get(9999) is None
