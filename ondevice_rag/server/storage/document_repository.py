"""documents 읽기 전용 저장소 (상세설계서 v3 7.2절; ChunkPackageExporter용).

문서 등록·삭제는 documents/ 서비스가 직접 SQL로 처리하고, db_versions 변경은 DbVersionLedger가 맡는다.
등급 이하 REGISTERED 목록은 DocumentCatalogService.registered_docs_up_to(PR #20)를 쓴다.
연결은 생성자로 받으며 commit은 하지 않는다. 한 연결은 한 스레드만 쓴다.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass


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
