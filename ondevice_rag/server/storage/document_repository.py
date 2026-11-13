"""documents 읽기 전용 저장소 (상세설계서 v3 7.2절; SyncPlanner·ChunkPackageExporter용).

문서 등록·삭제는 documents/ 서비스가 직접 SQL로 처리하고, db_versions 변경은 DbVersionLedger가 맡는다.
연결은 생성자로 받으며 commit은 하지 않는다. 한 연결은 한 스레드만 쓴다.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass

_VALID_LEVELS = (1, 2, 3)


@dataclass(frozen=True)
class DocSummary:
    doc_id: int
    doc_name: str
    version: str
    access_level: int
    chunk_count: int


@dataclass(frozen=True)
class DocumentState:
    doc_id: int
    doc_name: str
    version: str
    access_level: int
    equipment: str
    status: str
    chunk_count: int


class DocumentRepository:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def list_registered_up_to(self, access_level: int) -> list[DocSummary]:
        """REGISTERED이면서 등급이 access_level 이하인 문서를 doc_id 순으로 돌려준다."""
        if isinstance(access_level, bool) or access_level not in _VALID_LEVELS:
            raise ValueError("access_level은 1, 2, 3 중 하나여야 합니다.")
        rows = self._connection.execute(
            """SELECT doc_id, doc_name, version, access_level, chunk_count
               FROM documents WHERE status = 'REGISTERED' AND access_level <= ?
               ORDER BY doc_id""",
            (access_level,),
        ).fetchall()
        return [
            DocSummary(r["doc_id"], r["doc_name"], r["version"], r["access_level"], r["chunk_count"])
            for r in rows
        ]

    def get(self, doc_id: int) -> DocumentState | None:
        r = self._connection.execute(
            """SELECT doc_id, doc_name, version, access_level, equipment, status, chunk_count
               FROM documents WHERE doc_id = ?""",
            (doc_id,),
        ).fetchone()
        if r is None:
            return None
        return DocumentState(
            r["doc_id"], r["doc_name"], r["version"], r["access_level"],
            r["equipment"], r["status"], r["chunk_count"],
        )
