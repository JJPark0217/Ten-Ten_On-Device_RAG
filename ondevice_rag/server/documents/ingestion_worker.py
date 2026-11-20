"""Single-worker PDF ingestion pipeline (v3 §5.3)."""
from __future__ import annotations

import logging
import queue
import threading
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

import numpy as np

from ondevice_rag.ragcore.domain.exceptions import PdfExtractionError
from ondevice_rag.ragcore.domain.objects import ChunkRecord
from ondevice_rag.server.documents.manual_chunker import ManualChunker
from ondevice_rag.server.sync.db_version_ledger import DbVersionLedger

logger = logging.getLogger(__name__)

class IngestionFailureReason(str, Enum):
    """Typed server-side ingestion failures that are not PDF parser errors."""

    NO_TEXT = "NO_TEXT"
    DELETING_IN_PROGRESS = "DELETING_IN_PROGRESS"


class IngestionFailure(Exception):
    def __init__(self, reason: IngestionFailureReason, message: str) -> None:
        super().__init__(message)
        self.reason = reason


_FAILURE_MESSAGES = {
    "FILENAME_INVALID": "파일명 규칙에 맞지 않습니다.",
    "DELETING_IN_PROGRESS": "삭제 진행 중인 문서입니다.",
    "ENCRYPTED": "암호화된 문서입니다.",
    "CORRUPTED": "손상된 파일입니다.",
    "NO_TEXT": "텍스트를 추출할 수 없습니다.",
    "INDEXING_ERROR": "문서 등록 중 오류가 발생했습니다.",
}


def _failure_details(exc: Exception) -> tuple[str, str]:
    if isinstance(exc, IngestionFailure):
        code = exc.reason.value
    elif isinstance(exc, PdfExtractionError):
        code = exc.reason.value
    elif isinstance(exc, FileNotFoundError):
        code = "CORRUPTED"
    else:
        code = "INDEXING_ERROR"
    return code, _FAILURE_MESSAGES.get(code, _FAILURE_MESSAGES["INDEXING_ERROR"])


@dataclass(frozen=True)
class _IngestionJob:
    doc_id: int
    file_path: Path
    batch_id: str | None = None
    file_index: int | None = None


class IngestionWorker:
    """Processes one registration job at a time; heavy adapters are injected."""

    def __init__(
        self,
        *,
        db_connect,
        original_store,
        vector_store=None,
        embedder=None,
        pdf_extractor=None,
        tokenizer=None,
        min_chars_per_page: int = 20,
        chunk_tokens: int = 256,
        overlap_tokens: int = 32,
        equipment_resolver=None,
        batch_store=None,
        embedding_batch_size: int = 16,
    ) -> None:
        self.db_connect = db_connect
        self.original_store = original_store
        self.vector_store = vector_store
        self.embedder = embedder
        self.pdf_extractor = pdf_extractor
        self.chunker = ManualChunker(chunk_tokens, overlap_tokens, tokenizer)
        self.min_chars_per_page = max(1, int(min_chars_per_page))
        self.equipment_resolver = equipment_resolver or (lambda name, pages: "공통")
        self.batch_store = batch_store
        self.embedding_batch_size = max(1, int(embedding_batch_size))
        self._jobs: queue.Queue[_IngestionJob | None] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    def enqueue(self, doc_id: int, file_path: str | Path, batch_id: str | None = None,
                file_index: int | None = None) -> None:
        self._jobs.put(_IngestionJob(doc_id, Path(file_path), batch_id, file_index))

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="document-ingestion", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 3.0) -> None:
        self._stop.set()
        self._jobs.put(None)
        if self._thread:
            self._thread.join(timeout=timeout)

    def _run(self) -> None:
        while not self._stop.is_set():
            job = self._jobs.get()
            if job is None:
                self._jobs.task_done()
                break
            try:
                self.process_job(job)
            except Exception:
                logger.exception("Unexpected ingestion worker failure for doc_id=%s", job.doc_id)
            finally:
                self._jobs.task_done()

    def process_next_job(self) -> bool:
        """Checklist S-09 entry point: process one queued item synchronously."""
        return self.process_next()

    def process_next(self) -> bool:
        """Synchronous test hook: process one queued item without starting a thread."""
        try:
            job = self._jobs.get_nowait()
        except queue.Empty:
            return False
        try:
            if job is not None:
                self.process_job(job)
        finally:
            self._jobs.task_done()
        return True

    @staticmethod
    def _page_text(page: Any) -> str:
        if isinstance(page, str):
            return page
        if isinstance(page, dict):
            return str(page.get("text") or "")
        return str(getattr(page, "text", "") or "")

    def _index_document(self, job: _IngestionJob) -> None:
        connection = self.db_connect()
        try:
            row = connection.execute(
                "SELECT doc_id, doc_name, version, access_level, original_path, status "
                "FROM documents WHERE doc_id = ?",
                (job.doc_id,),
            ).fetchone()
        finally:
            connection.close()

        if row is None:
            self._set_file_status(
                job, "FAILED", "INDEXING_ERROR", 100.0, _FAILURE_MESSAGES["INDEXING_ERROR"]
            )
            return
        if row["status"] == "DELETING":
            self._set_file_status(
                job, "FAILED", IngestionFailureReason.DELETING_IN_PROGRESS.value, 100.0,
                _FAILURE_MESSAGES[IngestionFailureReason.DELETING_IN_PROGRESS.value],
            )
            return

        try:
            self._set_file_status(job, "PROCESSING", None, 5.0)
            if self.pdf_extractor is None or self.embedder is None or self.vector_store is None:
                raise RuntimeError("PDF 추출기, 임베딩 모델, Vector DB 어댑터가 연결되지 않았습니다.")
            if not job.file_path.is_file():
                raise FileNotFoundError(f"원본 PDF가 없습니다: {job.file_path}")

            pages = self.pdf_extractor.extract_pages(job.file_path)
            if not pages:
                raise IngestionFailure(IngestionFailureReason.NO_TEXT, "PDF에서 텍스트를 추출할 수 없습니다.")
            self._set_file_status(job, "PROCESSING", None, 20.0)
            texts = [self._page_text(page) for page in pages]
            avg_chars = sum(len(text) for text in texts) / max(len(texts), 1)
            if avg_chars < self.min_chars_per_page:
                raise IngestionFailure(IngestionFailureReason.NO_TEXT, "페이지당 평균 텍스트가 기준보다 적습니다.")

            self._set_file_status(job, "PROCESSING", None, 35.0)
            equipment = str(self.equipment_resolver(row["doc_name"], pages) or "공통")
            drafts = self.chunker.split_pages(pages)
            if not drafts:
                raise IngestionFailure(IngestionFailureReason.NO_TEXT, "청킹할 텍스트가 없습니다.")

            records = [
                ChunkRecord(
                    chunk_id=f"{job.doc_id}-{draft.chunk_seq:05d}",
                    doc_id=int(job.doc_id),
                    doc_name=str(row["doc_name"]),
                    version=str(row["version"]),
                    page=draft.page,
                    section=draft.section,
                    access_level=int(row["access_level"]),
                    equipment=equipment,
                    text=draft.text,
                    chunk_seq=draft.chunk_seq,
                )
                for draft in drafts
            ]

            self._set_file_status(job, "PROCESSING", None, 50.0)
            self.vector_store.delete_chunks_of_document(int(job.doc_id), collection="manual_chunks")
            for offset in range(0, len(records), self.embedding_batch_size):
                batch = records[offset:offset + self.embedding_batch_size]
                vectors = self.embedder.embed_texts([record.text for record in batch])
                vectors = np.asarray(vectors, dtype=np.float32)
                if vectors.ndim != 2 or len(vectors) != len(batch):
                    raise ValueError("임베딩 결과의 행 수가 chunk 수와 일치하지 않습니다.")
                if not np.isfinite(vectors).all():
                    raise ValueError("임베딩 결과에 유효하지 않은 값이 있습니다.")
                self.vector_store.add_chunks(batch, vectors, collection="manual_chunks")
                progress = 50.0 + 40.0 * min((offset + len(batch)) / len(records), 1.0)
                self._set_file_status(job, "PROCESSING", None, progress)

            stored = self.vector_store.count_chunks_of_document(int(job.doc_id), collection="manual_chunks")
            if int(stored) != len(records):
                raise RuntimeError(f"저장된 chunk 수가 일치하지 않습니다: {stored}/{len(records)}")
            self._set_file_status(job, "PROCESSING", None, 95.0)

            connection = self.db_connect()
            try:
                cursor = connection.execute(
                    """UPDATE documents
                       SET status = 'REGISTERED', chunk_count = ?, equipment = ?,
                           registered_at = CURRENT_TIMESTAMP
                       WHERE doc_id = ? AND status = 'PROCESSING'""",
                    (len(records), equipment, job.doc_id),
                )
                if cursor.rowcount != 1:
                    raise RuntimeError("문서 상태가 PROCESSING이 아니어서 등록을 완료할 수 없습니다.")
                DbVersionLedger.bump(connection, "DOC_ADDED", doc_id=int(job.doc_id))
                connection.commit()
            except Exception:
                connection.rollback()
                raise
            finally:
                connection.close()
            self._set_file_status(job, "SUCCESS", None, 100.0, "등록 완료")
        except Exception as exc:
            logger.exception("Document ingestion failed for doc_id=%s", job.doc_id)
            code, message = _failure_details(exc)
            try:
                self._rollback_failed(job.doc_id, str(exc))
            except Exception:
                # Keep the PROCESSING row/original for S-18 startup recovery if cleanup itself fails.
                logger.exception("Failed to clean up unsuccessful document doc_id=%s", job.doc_id)
            self._set_file_status(job, "FAILED", code, 100.0, message)

    def process_job(self, job: _IngestionJob) -> None:
        """Compatibility entry used by the worker loop and recovery service."""
        self._index_document(job)

    def _rollback_failed(self, doc_id: int, reason: str) -> None:
        """Remove partial vector chunks, PROCESSING row, then original file (S-11 order)."""
        connection = self.db_connect()
        try:
            row = connection.execute(
                "SELECT original_path FROM documents WHERE doc_id = ? AND status = 'PROCESSING'",
                (doc_id,),
            ).fetchone()
        finally:
            connection.close()

        if self.vector_store is not None:
            self.vector_store.delete_chunks_of_document(doc_id, collection="manual_chunks")
            remaining = self.vector_store.count_chunks_of_document(doc_id, collection="manual_chunks")
            if int(remaining) != 0:
                raise RuntimeError(f"실패 문서 chunk 정리가 완료되지 않았습니다: {remaining}개 남음")

        if row is not None:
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
            self.original_store.remove_original(row["original_path"])

    def _set_file_status(
        self, job: _IngestionJob, status: str, reason: str | None,
        progress: float | None = None, result: str | None = None,
    ) -> None:
        if self.batch_store is not None and job.batch_id and job.file_index is not None:
            self.batch_store.update_file(job.batch_id, job.file_index, status, reason, progress, result)

    def enqueue_existing(self, doc_id: int, file_path: str | Path) -> None:
        self.enqueue(doc_id, file_path)
