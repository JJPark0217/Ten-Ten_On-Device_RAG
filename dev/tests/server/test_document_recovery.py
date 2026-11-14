from __future__ import annotations

from ondevice_rag.ragcore.database import connect_database
from ondevice_rag.server.documents.document_deletion_service import DocumentDeletionService
from ondevice_rag.server.documents.document_recovery_service import DocumentRecoveryService
from ondevice_rag.server.documents.document_registration_service import DocumentRegistrationService, UploadBatchStore
from ondevice_rag.server.documents.ingestion_worker import IngestionWorker
from ondevice_rag.server.documents.original_file_store import OriginalFileStore


def test_recovery_preserves_processing_rows_and_orphan_pdfs_when_adapters_are_missing(server_database, tmp_path):
    from pathlib import Path

    db_file = Path(server_database.execute("PRAGMA database_list").fetchone()[2])
    connect = lambda: connect_database(db_file)
    store = OriginalFileStore(tmp_path)
    processing_path = store.originals / "1" / "Interrupted_v1.pdf"
    processing_path.parent.mkdir(parents=True, exist_ok=True)
    processing_path.write_bytes(b"processing-original")
    orphan_path = store.originals / "2" / "Orphan_v2.pdf"
    orphan_path.parent.mkdir(parents=True, exist_ok=True)
    orphan_path.write_bytes(b"orphan-original")

    server_database.execute(
        """INSERT INTO documents(
            doc_name, version, access_level, equipment, status, chunk_count,
            original_path, file_hash, uploaded_at
        ) VALUES (?, ?, ?, ?, 'PROCESSING', 0, ?, ?, CURRENT_TIMESTAMP)""",
        ("Interrupted", "1", 1, "공통", str(processing_path), "hash-processing"),
    )
    server_database.commit()

    batches = UploadBatchStore()
    worker = IngestionWorker(db_connect=connect, original_store=store, batch_store=batches)
    deletion = DocumentDeletionService(db_connect=connect, original_store=store, vector_store=None)
    registration = DocumentRegistrationService(
        db_connect=connect, original_store=store, ingestion_worker=worker, batch_store=batches
    )
    recovery = DocumentRecoveryService(
        db_connect=connect, original_store=store, ingestion_worker=worker,
        deletion_service=deletion, registration_service=registration,
    )

    report = recovery.recover_unfinished_documents()

    assert report.queued_processing == 0
    assert report.orphan_files_queued == 0
    assert processing_path.is_file()
    assert orphan_path.is_file()
    assert server_database.execute("SELECT COUNT(*) FROM documents WHERE status='PROCESSING'").fetchone()[0] == 1
