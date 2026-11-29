"""Startup recovery for interrupted registration/deletion (v3 §5.4, S-18)."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class RecoveryReport:
    queued_processing: int
    completed_deletions: int
    failed: int
    orphan_files_queued: int


class DocumentRecoveryService:
    def __init__(self, *, db_connect, original_store, ingestion_worker, deletion_service,
                 registration_service) -> None:
        self.db_connect = db_connect
        self.original_store = original_store
        self.worker = ingestion_worker
        self.deletion = deletion_service
        self.registration = registration_service

    def _adapters_ready(self) -> bool:
        return (
            self.worker.pdf_extractor is not None
            and self.worker.embedder is not None
            and self.worker.vector_store is not None
        )

    def _accept_upload_and_check_queue(self, filename: str, content: bytes, level: int) -> bool:
        """True only when registration intake actually placed this file in the worker queue."""
        batch_id = self.registration.accept_uploads([(filename, content)], level)
        batch = self.registration.get_batch(batch_id)
        return bool(batch is not None and len(batch.files) == 1 and batch.files[0].status == "QUEUED")

    def _re_register_processing(self, doc_id: int, original_path: str) -> bool:
        """Clear partial chunks/PROCESSING row, then enqueue the original PDF again."""
        if not self._adapters_ready():
            raise RuntimeError("PDF/Embedding/Vector DB 어댑터가 연결되지 않았습니다.")

        path = Path(original_path)
        content = path.read_bytes()
        try:
            level = int(path.parent.name)
        except ValueError as exc:
            raise ValueError("원본 파일 경로에서 권한 등급을 확인할 수 없습니다.") from exc
        if level not in (1, 2, 3):
            raise ValueError("원본 파일 경로의 권한 등급이 올바르지 않습니다.")

        # Interrupted chunk writes are not allowed to remain in the collection.
        self.worker.vector_store.delete_chunks_of_document(doc_id, collection="manual_chunks")
        remaining = self.worker.vector_store.count_chunks_of_document(doc_id, collection="manual_chunks")
        if int(remaining) != 0:
            raise RuntimeError(f"중단된 chunk 정리가 완료되지 않았습니다: {remaining}개 남음")

        connection = self.db_connect()
        try:
            connection.execute(
                "DELETE FROM documents WHERE doc_id = ? AND status = 'PROCESSING'",
                (doc_id,),
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

        # The original path remains intact; accept_uploads recreates a fresh PROCESSING row.
        return self._accept_upload_and_check_queue(path.name, content, level)

    def recover_unfinished_documents(self) -> RecoveryReport:
        connection = self.db_connect()
        try:
            rows = connection.execute(
                """SELECT doc_id, status, original_path FROM documents
                   WHERE status IN ('PROCESSING', 'DELETING') ORDER BY doc_id"""
            ).fetchall()
        finally:
            connection.close()

        queued = deleted = failed = 0
        processing_paths = {
            str(Path(row["original_path"]).resolve())
            for row in rows
            if row["status"] == "PROCESSING"
        }
        for row in rows:
            try:
                if row["status"] == "DELETING":
                    self.deletion.finish_deletion(int(row["doc_id"]))
                    deleted += 1
                else:
                    if self._re_register_processing(int(row["doc_id"]), str(row["original_path"])):
                        queued += 1
                    else:
                        failed += 1
            except Exception:
                failed += 1

        # Re-read the catalog after PROCESSING recovery. A PROCESSING original whose retry
        # failed is not retried again in this pass (it was counted once above). On the next
        # startup it is handled by what is left: a PROCESSING row is retried as PROCESSING,
        # an original without a row is retried as an orphan.
        connection = self.db_connect()
        try:
            known = {
                str(row["original_path"])
                for row in connection.execute("SELECT original_path FROM documents").fetchall()
            }
        finally:
            connection.close()

        # A PROCESSING original was already counted in the first recovery pass.
        # If its catalog row was removed before re-queueing failed, do not retry it
        # as an orphan and count the same failed document a second time.
        orphans = [
            path for path in self.original_store.find_orphans(known)
            if str(path.resolve()) not in processing_paths
        ]
        orphan_queued = 0
        if not self._adapters_ready():
            failed += len(orphans)
        else:
            for path in orphans:
                try:
                    level = int(path.parent.name)
                    if level not in (1, 2, 3):
                        raise ValueError("원본 파일 경로의 권한 등급이 올바르지 않습니다.")
                    if self._accept_upload_and_check_queue(path.name, path.read_bytes(), level):
                        orphan_queued += 1
                    else:
                        failed += 1
                except Exception:
                    failed += 1

        return RecoveryReport(queued, deleted, failed, orphan_queued)
