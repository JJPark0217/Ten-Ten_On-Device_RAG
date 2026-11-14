"""Recoverable document deletion with one catalog/version commit (v3 §5.4)."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from ondevice_rag.server.sync.db_version_ledger import DbVersionLedger


@dataclass(frozen=True)
class DeletionItem:
    doc_id: int
    success: bool
    reason: str | None = None


@dataclass(frozen=True)
class DeletionReport:
    items: tuple[DeletionItem, ...]

    @property
    def success_count(self) -> int:
        return sum(item.success for item in self.items)

    @property
    def failure_count(self) -> int:
        return len(self.items) - self.success_count


class DocumentDeletionService:
    def __init__(self, *, db_connect, original_store, vector_store=None) -> None:
        self.db_connect = db_connect
        self.original_store = original_store
        self.vector_store = vector_store

    def delete_documents(self, doc_ids: list[int]) -> DeletionReport:
        results = []
        for doc_id in dict.fromkeys(int(x) for x in doc_ids):
            try:
                self.finish_deletion(doc_id)
                results.append(DeletionItem(doc_id, True))
            except Exception as exc:
                results.append(DeletionItem(doc_id, False, str(exc)))
        return DeletionReport(tuple(results))

    def finish_deletion(self, doc_id: int) -> None:
        connection = self.db_connect()
        try:
            row = connection.execute(
                "SELECT status FROM documents WHERE doc_id = ?", (doc_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"문서를 찾을 수 없습니다: {doc_id}")
            if row["status"] != "DELETING":
                connection.execute(
                    "UPDATE documents SET status = 'DELETING' WHERE doc_id = ?", (doc_id,)
                )
                DbVersionLedger.bump(connection, "DOC_REMOVED", doc_id=doc_id)
                connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

        if self.vector_store is None:
            raise RuntimeError("Vector DB 어댑터가 연결되지 않아 삭제를 완료할 수 없습니다.")

        removed = self.vector_store.delete_chunks_of_document(doc_id, collection="manual_chunks")
        remaining = self.vector_store.count_chunks_of_document(doc_id, collection="manual_chunks")
        if int(remaining) != 0:
            raise RuntimeError(f"Vector DB chunk 삭제가 완료되지 않았습니다: {remaining}개 남음")

        connection = self.db_connect()
        try:
            row = connection.execute(
                "SELECT original_path FROM documents WHERE doc_id = ?", (doc_id,)
            ).fetchone()
            if row is None:
                connection.commit()
                return
            original_path = row["original_path"]
        finally:
            connection.close()

        self.original_store.remove_original(original_path)

        connection = self.db_connect()
        try:
            connection.execute(
                "DELETE FROM documents WHERE doc_id = ? AND status = 'DELETING'", (doc_id,)
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
