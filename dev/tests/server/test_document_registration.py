from __future__ import annotations

import numpy as np
import pytest

from ondevice_rag.ragcore.domain.objects import ChunkRecord
from ondevice_rag.ragcore.database import connect_database
from ondevice_rag.server.documents.document_registration_service import (
    DocumentRegistrationService,
    FilenameInvalid,
    UploadBatchStore,
)
from ondevice_rag.server.documents.ingestion_worker import IngestionWorker
from ondevice_rag.server.documents.original_file_store import OriginalFileStore
from ondevice_rag.server.sync.db_version_ledger import DbVersionLedger


class FakePdfExtractor:
    def extract_pages(self, path):
        return [{
            "page": 1,
            "text": (
                "This manual describes the equipment startup procedure. "
                "Check the main power switch and wait until the status indicator is ready. "
                "Confirm that all safety covers are closed before operating the machine."
            ),
        }]


class FakeEmbedder:
    model_id = "test-embedding"
    dimension = 3

    def embed_texts(self, texts):
        vectors = np.zeros((len(texts), 3), dtype=np.float32)
        for index, text in enumerate(texts):
            vectors[index] = [1.0, float(len(text) % 10 + 1), 1.0]
            vectors[index] /= np.linalg.norm(vectors[index])
        return vectors


class FakeVectorStore:
    def __init__(self):
        self.chunks = {}

    def add_chunks(self, chunks, vectors, collection=None):
        for record, vector in zip(chunks, vectors, strict=True):
            self.chunks[record.chunk_id] = (record, vector.copy())

    def delete_chunks_of_document(self, doc_id, collection=None):
        keys = [key for key, (record, _) in self.chunks.items() if record.doc_id == doc_id]
        for key in keys:
            del self.chunks[key]
        return len(keys)

    def count_chunks_of_document(self, doc_id, collection=None):
        return sum(record.doc_id == doc_id for record, _ in self.chunks.values())


def _connect_to_fixture_db(connection):
    from pathlib import Path
    path = Path(connection.execute("PRAGMA database_list").fetchone()[2])
    return lambda: connect_database(path)


def test_upload_is_indexed_and_db_version_increases_once(server_database, tmp_path):
    connect = _connect_to_fixture_db(server_database)
    vector = FakeVectorStore()
    store = OriginalFileStore(tmp_path)
    batches = UploadBatchStore()
    worker = IngestionWorker(
        db_connect=connect,
        original_store=store,
        vector_store=vector,
        embedder=FakeEmbedder(),
        pdf_extractor=FakePdfExtractor(),
        batch_store=batches,
    )
    service = DocumentRegistrationService(
        db_connect=connect,
        original_store=store,
        ingestion_worker=worker,
        batch_store=batches,
    )

    batch_id = service.accept_uploads([("Equipment_v1.2.pdf", b"fake-pdf-content")], 2)
    assert worker.process_next()

    batch = service.get_batch(batch_id)
    assert batch is not None and batch.completed
    assert batch.success_count == 1
    check = connect()
    try:
        row = check.execute("SELECT status, chunk_count FROM documents").fetchone()
        assert row["status"] == "REGISTERED"
        assert row["chunk_count"] > 0
        assert DbVersionLedger.current_version(check) == 1
    finally:
        check.close()
    assert len(vector.chunks) > 0


def test_upload_with_missing_adapters_fails_explicitly_and_cleans_processing_row(server_database, tmp_path):
    connect = _connect_to_fixture_db(server_database)
    store = OriginalFileStore(tmp_path)
    batches = UploadBatchStore()
    worker = IngestionWorker(db_connect=connect, original_store=store, batch_store=batches)
    service = DocumentRegistrationService(
        db_connect=connect, original_store=store, ingestion_worker=worker, batch_store=batches
    )

    batch_id = service.accept_uploads([("Manual_v1.pdf", b"pdf-data")], 1)
    assert worker.process_next()
    batch = service.get_batch(batch_id)
    assert batch is not None and batch.failure_count == 1
    check = connect()
    try:
        assert check.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 0
    finally:
        check.close()
    assert not list((tmp_path / "originals").rglob("*.pdf"))


def test_upload_treats_equivalent_version_spellings_as_duplicates(server_database, tmp_path):
    connect = _connect_to_fixture_db(server_database)
    server_database.execute(
        """INSERT INTO documents(
            doc_name, version, access_level, equipment, status, chunk_count,
            original_path, file_hash, uploaded_at
        ) VALUES ('Manual', '1.2', 1, '공통', 'REGISTERED', 0,
                  'originals/1/Manual_v1.2.pdf', 'existing-hash', CURRENT_TIMESTAMP)"""
    )
    server_database.commit()

    class Worker:
        def enqueue(self, *args, **kwargs):
            raise AssertionError("an equivalent version must not be queued")

    batches = UploadBatchStore()
    service = DocumentRegistrationService(
        db_connect=connect,
        original_store=OriginalFileStore(tmp_path),
        ingestion_worker=Worker(),
        batch_store=batches,
    )

    parsed = service.parse_doc_key("Manual_v1.2.0.pdf")
    assert parsed.doc_name == "Manual"
    assert parsed.version == "1.2.0"

    batch_id = service.accept_uploads([("Manual_v1.2.0.pdf", b"duplicate-pdf")], 1)
    batch = service.get_batch(batch_id)

    assert batch is not None and batch.completed
    assert batch.duplicate_count == 1
    assert batch.failure_count == 0
    assert batch.files[0].status == "DUPLICATE"
    assert server_database.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 1
    assert not list((tmp_path / "originals").rglob("*.pdf"))


class _PagesExtractor:
    def __init__(self, pages):
        self.pages = pages

    def extract_pages(self, path):
        return self.pages


class _NoChunks:
    def split_pages(self, pages):
        return []


_LONG_PAGE = {"page": 1, "text": "Check the main power switch before starting the pump. " * 3}


@pytest.mark.parametrize("pages, no_chunks", [
    ([], False),                                               # 추출된 페이지 없음
    ([{"page": 1, "text": "short"}, {"page": 2, "text": "x"}], False),  # 페이지당 평균 20자 미만
    ([_LONG_PAGE], True),                                      # 청킹 결과 없음
])
def test_upload_without_usable_text_fails_as_no_text(server_database, tmp_path, pages, no_chunks):
    """세 NO_TEXT 경로 모두 사유 NO_TEXT로 실패하고 문서 행·원본을 남기지 않는다(ISS-168 변이 시험)."""
    connect = _connect_to_fixture_db(server_database)
    store = OriginalFileStore(tmp_path)
    batches = UploadBatchStore()
    vector = FakeVectorStore()
    worker = IngestionWorker(
        db_connect=connect, original_store=store, vector_store=vector, embedder=FakeEmbedder(),
        pdf_extractor=_PagesExtractor(pages), batch_store=batches, min_chars_per_page=20,
    )
    if no_chunks:
        worker.chunker = _NoChunks()
    service = DocumentRegistrationService(
        db_connect=connect, original_store=store, ingestion_worker=worker, batch_store=batches
    )

    batch_id = service.accept_uploads([("Manual_v1.pdf", b"pdf-data")], 1)
    assert worker.process_next()
    batch = service.get_batch(batch_id)
    assert batch is not None and batch.failure_count == 1
    assert (batch.files[0].status, batch.files[0].reason) == ("FAILED", "NO_TEXT")
    check = connect()
    try:
        assert check.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 0
    finally:
        check.close()
    assert not vector.chunks


@pytest.mark.parametrize("filename", ["Manual_v１.２.pdf", "Manual_v١٢.pdf", "Manual_v1.２.pdf"])
def test_upload_rejects_non_ascii_version_digits(server_database, tmp_path, filename):
    """판에 전각 등 유니코드 숫자가 있으면 파일명 규칙 위반이다(ISS-115, 11-30 팀 결정)."""
    connect = _connect_to_fixture_db(server_database)
    batches = UploadBatchStore()
    service = DocumentRegistrationService(
        db_connect=connect, original_store=OriginalFileStore(tmp_path),
        ingestion_worker=IngestionWorker(db_connect=connect, original_store=OriginalFileStore(tmp_path),
                                         batch_store=batches),
        batch_store=batches,
    )
    with pytest.raises(FilenameInvalid):
        service.parse_doc_key(filename)
    batch = service.get_batch(service.accept_uploads([(filename, b"pdf-data")], 1))
    assert (batch.files[0].status, batch.files[0].reason) == ("FAILED", "FILENAME_INVALID")
    assert server_database.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 0
