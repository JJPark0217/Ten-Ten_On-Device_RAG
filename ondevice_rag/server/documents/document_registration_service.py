"""Upload intake and document registration queue (v3 §5.3)."""
from __future__ import annotations

import re
import threading
import uuid
from datetime import datetime, timezone
from typing import Iterable

from ondevice_rag.ragcore.domain.versions import version_key
from ondevice_rag.server.models import DocKey, UploadBatchResponse, UploadFileProgress

# 판은 ASCII 숫자만 받는다(ISS-115, 11-30 팀 결정: 전각 등 유니코드 숫자 판은 FILENAME_INVALID).
# 예전에 받은 전각 판 원본이 남아 있을 수 있어 원본 보관소(original_file_store.py)와 version_key는 그대로 받는다.
_FILENAME = re.compile(r"^(.+)_v([0-9]+(?:\.[0-9]+)*)\.pdf$", re.IGNORECASE)


class UploadBatchStore:
    def __init__(self) -> None:
        self._batches: dict[str, dict] = {}
        self._lock = threading.RLock()

    def create(self, entries: list[UploadFileProgress]) -> str:
        batch_id = uuid.uuid4().hex
        with self._lock:
            self._batches[batch_id] = {
                "files": entries,
                "created_at": datetime.now(timezone.utc),
            }
        return batch_id

    def update_file(
        self, batch_id: str, index: int, status: str, reason: str | None,
        progress: float | None = None, result: str | None = None,
    ) -> None:
        with self._lock:
            batch = self._batches.get(batch_id)
            if batch is None or index < 0 or index >= len(batch["files"]):
                return
            old = batch["files"][index]
            batch["files"][index] = old.model_copy(update={
                "status": status,
                "reason": reason,
                "progress_percent": old.progress_percent if progress is None else progress,
                "result": result if result is not None else ("등록 완료" if status == "SUCCESS" else old.result),
            })

    def get(self, batch_id: str) -> UploadBatchResponse | None:
        with self._lock:
            batch = self._batches.get(batch_id)
            if batch is None:
                return None
            files = list(batch["files"])
        success = sum(x.status == "SUCCESS" for x in files)
        duplicate = sum(x.status == "DUPLICATE" for x in files)
        failure = sum(x.status == "FAILED" for x in files)
        completed = all(x.status in {"SUCCESS", "DUPLICATE", "FAILED"} for x in files)
        return UploadBatchResponse(
            batch_id=batch_id,
            files=files,
            success_count=success,
            duplicate_count=duplicate,
            failure_count=failure,
            completed=completed,
        )


class FilenameInvalid(ValueError):
    """The uploaded filename does not follow '<doc_name>_v<version>.pdf'."""


class DocumentRegistrationService:
    def __init__(self, *, db_connect, original_store, ingestion_worker, batch_store: UploadBatchStore) -> None:
        self.db_connect = db_connect
        self.original_store = original_store
        self.worker = ingestion_worker
        self.batch_store = batch_store
        # Prevent two simultaneous admin uploads from replacing the same original before
        # the UNIQUE(doc_name, version) constraint rejects one of their catalog rows.
        self._intake_lock = threading.RLock()

    @staticmethod
    def parse_doc_key(filename: str) -> DocKey:
        if PathLike_has_separator(filename):
            raise FilenameInvalid("파일명 규칙에 맞지 않습니다.")
        match = _FILENAME.fullmatch(filename)
        if not match or not match.group(1).strip():
            raise FilenameInvalid("파일명 규칙에 맞지 않습니다.")
        return DocKey(match.group(1).strip(), match.group(2))

    def accept_uploads(self, files: Iterable[tuple[str, bytes]], access_level: int) -> str:
        if access_level not in (1, 2, 3):
            raise ValueError("권한 등급은 1, 2, 3 중 하나여야 합니다.")
        file_list = list(files)
        if not file_list:
            raise ValueError("등록할 PDF 파일을 선택해 주세요.")
        entries = [
            UploadFileProgress(file_name=name, progress_percent=0.0, status="QUEUED")
            for name, _ in file_list
        ]
        batch_id = self.batch_store.create(entries)

        with self._intake_lock:
            for index, (filename, content) in enumerate(file_list):
                try:
                    doc_name, version = self.parse_doc_key(filename)
                    connection = self.db_connect()
                    try:
                        candidates = connection.execute(
                            "SELECT version, status FROM documents WHERE doc_name = ?",
                            (doc_name,),
                        ).fetchall()
                    finally:
                        connection.close()
                    requested_version = version_key(version)
                    existing = next(
                        (
                            row for row in candidates
                            if requested_version is not None
                            and version_key(row["version"]) == requested_version
                        ),
                        None,
                    )
                    if existing is not None:
                        if existing["status"] == "DELETING":
                            self.batch_store.update_file(
                                batch_id, index, "FAILED", "DELETING_IN_PROGRESS", 100.0,
                                result="삭제 진행 중인 문서입니다.",
                            )
                        elif existing["status"] == "REGISTERED":
                            self.batch_store.update_file(
                                batch_id, index, "DUPLICATE", "DUPLICATE", 100.0,
                                result="이미 등록된 문서입니다.",
                            )
                        else:
                            self.batch_store.update_file(
                                batch_id, index, "DUPLICATE", "DUPLICATE", 100.0,
                                result="이미 등록 처리 중인 문서입니다.",
                            )
                        continue
    
                    original_path, digest = self.original_store.save_original(filename, content, access_level)
                    connection = self.db_connect()
                    try:
                        cursor = connection.execute(
                            """INSERT INTO documents(
                                   doc_name, version, access_level, equipment, status,
                                   chunk_count, original_path, file_hash, uploaded_at
                               ) VALUES (?, ?, ?, '공통', 'PROCESSING', 0, ?, ?, ?)""",
                            (doc_name, version, access_level, str(original_path), digest,
                             datetime.now(timezone.utc).isoformat()),
                        )
                        doc_id = int(cursor.lastrowid)
                        connection.commit()
                    except Exception:
                        connection.rollback()
                        self.original_store.remove_original(original_path)
                        raise
                    finally:
                        connection.close()
                    self.worker.enqueue(doc_id, original_path, batch_id, index)
                except Exception as exc:
                    if isinstance(exc, FilenameInvalid):
                        code, message = "FILENAME_INVALID", "파일명 규칙에 맞지 않습니다."
                    else:
                        code, message = "INDEXING_ERROR", "문서 등록 중 오류가 발생했습니다."
                    self.batch_store.update_file(
                        batch_id, index, "FAILED", code, 100.0, result=message
                    )
    
        return batch_id

    def get_batch(self, batch_id: str) -> UploadBatchResponse | None:
        return self.batch_store.get(batch_id)


def PathLike_has_separator(filename: str) -> bool:
    return not filename or "/" in filename or "\\" in filename or "\x00" in filename
