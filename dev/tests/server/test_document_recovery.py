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


def test_failed_processing_recovery_is_not_counted_again_as_an_orphan(server_database, tmp_path):
    from pathlib import Path
    from types import SimpleNamespace

    db_file = Path(server_database.execute("PRAGMA database_list").fetchone()[2])
    connect = lambda: connect_database(db_file)
    store = OriginalFileStore(tmp_path)
    original = store.originals / "1" / "Interrupted_v1.pdf"
    original.parent.mkdir(parents=True, exist_ok=True)
    original.write_bytes(b"processing-original")
    server_database.execute(
        """INSERT INTO documents(
            doc_name, version, access_level, equipment, status, chunk_count,
            original_path, file_hash, uploaded_at
        ) VALUES ('Interrupted', '1', 1, '공통', 'PROCESSING', 0, ?, 'hash', CURRENT_TIMESTAMP)""",
        (str(original),),
    )
    server_database.commit()

    class VectorStore:
        def delete_chunks_of_document(self, doc_id, collection=None):
            return 0

        def count_chunks_of_document(self, doc_id, collection=None):
            return 0

    class Registration:
        def __init__(self):
            self.calls = 0

        def accept_uploads(self, files, access_level):
            self.calls += 1
            return "failed-batch"

        def get_batch(self, batch_id):
            return SimpleNamespace(files=[SimpleNamespace(status="FAILED")])

    registration = Registration()
    worker = SimpleNamespace(
        pdf_extractor=object(),
        embedder=object(),
        vector_store=VectorStore(),
    )
    recovery = DocumentRecoveryService(
        db_connect=connect,
        original_store=store,
        ingestion_worker=worker,
        deletion_service=object(),
        registration_service=registration,
    )

    report = recovery.recover_unfinished_documents()

    assert report.failed == 1
    assert report.orphan_files_queued == 0
    assert registration.calls == 1
    assert original.is_file()


def test_orphan_counts_follow_whether_registration_actually_queued_it(server_database, tmp_path):
    """고아 원본은 접수 결과가 QUEUED일 때만 orphan_files_queued, 아니면 failed로 센다(ISS-168 변이 시험)."""
    from pathlib import Path
    from types import SimpleNamespace

    db_file = Path(server_database.execute("PRAGMA database_list").fetchone()[2])
    store = OriginalFileStore(tmp_path)
    for level, name in ((1, "Queued_v1.pdf"), (2, "Rejected_v1.pdf")):
        path = store.originals / str(level) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"orphan-original")

    class Registration:
        def __init__(self):
            self.names = []

        def accept_uploads(self, files, access_level):
            self.names.append(files[0][0])
            return files[0][0]

        def get_batch(self, batch_id):
            status = "QUEUED" if batch_id.startswith("Queued") else "FAILED"
            return SimpleNamespace(files=[SimpleNamespace(status=status)])

    registration = Registration()
    worker = SimpleNamespace(pdf_extractor=object(), embedder=object(), vector_store=object())
    recovery = DocumentRecoveryService(
        db_connect=lambda: connect_database(db_file), original_store=store, ingestion_worker=worker,
        deletion_service=object(), registration_service=registration,
    )

    report = recovery.recover_unfinished_documents()

    assert sorted(registration.names) == ["Queued_v1.pdf", "Rejected_v1.pdf"]
    assert report.orphan_files_queued == 1
    assert report.failed == 1
