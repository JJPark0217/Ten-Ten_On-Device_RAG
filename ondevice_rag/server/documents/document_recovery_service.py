"""Startup recovery for interrupted document registration and deletion (v3 §5.4)."""
from __future__ import annotations

from dataclasses import dataclass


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

    def recover_unfinished_documents(self) -> RecoveryReport:
        connection = self.db_connect()
        rows = connection.execute(
            """SELECT doc_id, status, original_path FROM documents
               WHERE status IN ('PROCESSING', 'DELETING') ORDER BY doc_id"""
        ).fetchall()
        known = {
            str(row["original_path"])
            for row in connection.execute("SELECT original_path FROM documents").fetchall()
        }
        connection.close()

        queued = deleted = failed = 0
        for row in rows:
            try:
                if row["status"] == "DELETING":
                    self.deletion.finish_deletion(int(row["doc_id"]))
                    deleted += 1
                else:
                    # Do not discard interrupted originals merely because the deployment
                    # has not yet installed its PDF/embedding/vector adapters.
                    if (
                        self.worker.pdf_extractor is None
                        or self.worker.embedder is None
                        or self.worker.vector_store is None
                    ):
                        failed += 1
                        continue
                    self.worker.enqueue_existing(int(row["doc_id"]), row["original_path"])
                    queued += 1
            except Exception:
                failed += 1

        orphans = self.original_store.find_orphans(known)
        orphan_queued = 0
        adapters_ready = (
            self.worker.pdf_extractor is not None
            and self.worker.embedder is not None
            and self.worker.vector_store is not None
        )
        if not adapters_ready:
            # Keep orphaned originals too; they may be re-registered after adapters are installed.
            failed += len(orphans)
        else:
            for path in orphans:
                try:
                    level = int(path.parent.name)
                    self.registration.accept_uploads([(path.name, path.read_bytes())], level)
                    orphan_queued += 1
                except Exception:
                    failed += 1
        return RecoveryReport(queued, deleted, failed, orphan_queued)
