"""Document catalog and access-level-aware search scope (v3 §§4.6, 5.1)."""
from __future__ import annotations

import sqlite3
from typing import Iterable

from ondevice_rag.ragcore.domain.objects import SearchScope
from ondevice_rag.ragcore.domain.versions import version_key
from ondevice_rag.server.models import DocumentListItem
from ondevice_rag.server.sync.db_version_ledger import DbVersionLedger

_SERVER_COLLECTION = "manual_chunks"


class DocumentCatalogService:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    @staticmethod
    def _validate_access_level(access_level: int) -> None:
        if access_level not in (1, 2, 3):
            raise ValueError("access_level은 1, 2, 3 중 하나여야 합니다.")

    @staticmethod
    def _to_items(rows: Iterable[sqlite3.Row]) -> list[DocumentListItem]:
        return [DocumentListItem.model_validate(dict(row)) for row in rows]

    def list_documents(self, keyword: str | None = None,
                       access_level: int | None = None) -> list[DocumentListItem]:
        """Management list: REGISTERED and DELETING rows, with optional filters."""
        if access_level is not None:
            self._validate_access_level(access_level)
        clauses = ["status IN ('REGISTERED', 'DELETING')"]
        params: list[object] = []
        term = keyword.strip() if keyword else ""
        if term:
            clauses.append("doc_name LIKE ?")
            params.append(f"%{term}%")
        if access_level is not None:
            clauses.append("access_level = ?")
            params.append(access_level)
        rows = self._connection.execute(
            f"""SELECT doc_id, doc_name, version, access_level, equipment, status,
                       chunk_count, uploaded_at, registered_at
                FROM documents WHERE {" AND ".join(clauses)}
                ORDER BY uploaded_at DESC, doc_id DESC""",
            params,
        ).fetchall()
        return self._to_items(rows)

    def registered_docs_up_to(self, access_level: int) -> list[DocumentListItem]:
        self._validate_access_level(access_level)
        rows = self._connection.execute(
            """SELECT doc_id, doc_name, version, access_level, equipment, status,
                      chunk_count, uploaded_at, registered_at
               FROM documents
               WHERE status = 'REGISTERED' AND access_level <= ?
               ORDER BY doc_name, doc_id""",
            (access_level,),
        ).fetchall()
        return self._to_items(rows)

    def current_scope(self, access_level: int) -> SearchScope:
        """Build a permission-filtered scope and include all visible document versions."""
        self._validate_access_level(access_level)
        rows = self._connection.execute(
            """SELECT doc_id, doc_name, version
               FROM documents
               WHERE status = 'REGISTERED' AND access_level <= ?
               ORDER BY doc_name, doc_id""",
            (access_level,),
        ).fetchall()
        doc_ids = frozenset(int(row["doc_id"]) for row in rows)
        versions = {int(row["doc_id"]): str(row["version"]) for row in rows}
        latest_by_name: dict[str, tuple[tuple[int, ...], int]] = {}
        for row in rows:
            key = version_key(str(row["version"]))
            if key is None:
                # A malformed stored version cannot become latest or match a version query.
                continue
            name, doc_id = str(row["doc_name"]), int(row["doc_id"])
            current = latest_by_name.get(name)
            if current is None or key > current[0] or (key == current[0] and doc_id > current[1]):
                latest_by_name[name] = (key, doc_id)
        return SearchScope(
            access_level=access_level,
            doc_ids=doc_ids,
            latest_doc_ids=frozenset(doc_id for _, doc_id in latest_by_name.values()),
            collection=_SERVER_COLLECTION,
            db_version=DbVersionLedger.current_version(self._connection),
            doc_versions=versions,
        )
