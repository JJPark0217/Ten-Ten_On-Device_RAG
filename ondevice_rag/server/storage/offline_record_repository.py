"""offline_records 테이블 저장소 (상세설계서 5.8절, 7.2절, 체크리스트 P-12).

단말기가 올린 오프라인 이력(OfflineRecord)을 사후 검증 대기열로 보관한다.

규칙(device_repository.py와 같다)
- 연결은 생성자로 받고 commit/rollback은 호출자(OfflineRecordReceiver·PostVerificationWorker)가 한다.
- 한 연결은 한 스레드만 쓴다. 요청마다 새 연결을 연다.
- 시각은 UTC ISO-8601 문자열로 저장한다(asked_at은 단말기가 보낸 시각을 UTC로 바꿔 저장. 시간대가 없으면 UTC로 본다).
- evidence_json은 SourceRef 목록의 JSON(필드 no, doc_name, version, page, section, chunk_id)이다.

verify_status: QUEUED(대기) → RUNNING(재처리 중) → DONE(판정 저장) 또는 FAILED(재처리 불가).
서버 처리 실패(Ollama 꺼짐 등)로 다시 대기시킬 때는 RUNNING → QUEUED로 되돌린다.
"""
from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from ondevice_rag.ragcore.domain.api_schemas import OfflineRecord
from ondevice_rag.ragcore.domain.objects import SourceRef

VERIFY_STATUSES = ("QUEUED", "RUNNING", "DONE", "FAILED")


@dataclass(frozen=True)
class StoredOfflineRecord:
    """offline_records 한 행. evidence는 evidence_json을 풀어 놓은 것."""

    record_id: str
    device_id: str
    asked_at: str
    question: str
    risk_level: str | None
    processing_mode: str
    answer_text: str | None          # 보류면 None
    abstain_reason: str | None
    evidence: tuple[SourceRef, ...]
    answer_confidence: float | None
    regenerations: int
    db_version: int
    access_level_at_query: int
    received_at: str
    verify_status: str


class OfflineRecordRepository:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def insert_ignore(
        self, device_id: str, records: Sequence[OfflineRecord], received_at: datetime
    ) -> tuple[list[str], list[str]]:
        """records를 record_id 기준 INSERT OR IGNORE로 QUEUED 저장한다. (새로 넣은 id, 이미 있던 id)를 돌려준다.

        두 목록은 records 순서를 따른다. 같은 묶음 안에서 같은 record_id가 또 나오면 뒤의 것은 duplicates다.
        이미 있던 행이 다른 단말기의 것이어도 덮어쓰지 않고 duplicates로 센다(record_id는 단말기가 만든 UUID).
        """
        raise NotImplementedError

    def get(self, record_id: str) -> StoredOfflineRecord | None:
        raise NotImplementedError

    def claim_next(self) -> StoredOfflineRecord | None:
        """가장 오래된(received_at, 같으면 rowid 순) QUEUED 행 하나를 RUNNING으로 바꿔 돌려준다. 없으면 None.

        조건부 UPDATE(verify_status='QUEUED'일 때만)로 바꾸고, 바뀐 행이 없으면 다음 후보를 본다.
        """
        raise NotImplementedError

    def set_status(self, record_id: str, status: str, *, expected: str | None = None) -> bool:
        """verify_status를 바꾼다. expected를 주면 현재 값이 그것일 때만 바꾼다. 바뀌었으면 True.

        status가 VERIFY_STATUSES에 없으면 ValueError.
        """
        raise NotImplementedError

    def requeue_running(self) -> int:
        """RUNNING인 행을 모두 QUEUED로 되돌리고 바뀐 행 수를 돌려준다(서버 시작 때 R-03)."""
        raise NotImplementedError

    def count_by_status(
        self, device_id: str | None = None, asked_from: str | None = None, asked_to: str | None = None
    ) -> dict[str, int]:
        """verify_status별 건수. 없는 상태도 0으로 넣는다. device_id를 주면 그 단말기만.

        asked_from·asked_to(UTC ISO-8601)를 주면 asked_at이 [asked_from, asked_to) 안인 것만.
        """
        raise NotImplementedError
