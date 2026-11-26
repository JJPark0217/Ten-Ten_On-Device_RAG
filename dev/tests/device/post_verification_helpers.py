"""사후 검증 확장(P-01·P-09·P-13) 시험 공통 도우미. offline_history 행과 서버 판정을 만든다."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

from ondevice_rag.device.storage.offline_history_repository import (
    OfflineHistoryRecord,
    OfflineHistoryRepository,
    UploadStatus,
)
from ondevice_rag.ragcore.domain.api_schemas import PostVerificationResult
from ondevice_rag.ragcore.domain.enums import AbstainReason, FinalProcessingMode, RiskLevel, Verdict
from ondevice_rag.ragcore.domain.objects import SourceRef

BASE = datetime(2026, 11, 20, 9, 0, tzinfo=timezone.utc)
SOURCE = SourceRef(no=1, doc_name="정비 매뉴얼", version="v2", page=12, section="3.1", chunk_id="c-12")


def history(record_id: str, *, minutes: int = 0, risk: RiskLevel | None = None, answer: str | None = "오프라인 답변",
            status: UploadStatus = UploadStatus.PENDING) -> OfflineHistoryRecord:
    """질문 시각이 BASE + minutes분인 이력 한 건. answer=None이면 보류."""
    return OfflineHistoryRecord(
        record_id=record_id,
        asked_at=BASE + timedelta(minutes=minutes),
        question=f"질문 {record_id}",
        risk_level=risk,
        processing_mode=FinalProcessingMode.NORMAL if answer is not None else FinalProcessingMode.ABSTAIN,
        answer_text=answer,
        abstain_reason=None if answer is not None else AbstainReason.NO_RESULT,
        evidence=(SOURCE,),
        answer_confidence=0.8 if answer is not None else None,
        regenerations=0,
        switched_to_offline=False,
        db_version=3,
        access_level_at_query=1,
        upload_status=status,
    )


def put_history(conn: sqlite3.Connection, *records: OfflineHistoryRecord) -> None:
    repo = OfflineHistoryRepository()
    for record in records:
        repo.insert(conn, record)


def put_broken_history(conn: sqlite3.Connection, record_id: str, *, minutes: int = 0) -> None:
    """evidence_json이 깨진 PENDING 행. list_pending이 건너뛰지만 count_pending에는 남는다."""
    put_history(conn, history(record_id, minutes=minutes))
    conn.execute("UPDATE offline_history SET evidence_json = 'not json' WHERE record_id = ?", (record_id,))


def verdict(record_id: str, kind: Verdict = Verdict.MATCH, *, answer: str | None = "서버 답변",
            minutes: int = 60) -> PostVerificationResult:
    return PostVerificationResult(
        record_id=record_id,
        verdict=kind,
        server_answer=answer,
        server_sources=[SOURCE] if answer is not None else [],
        verified_at=BASE + timedelta(minutes=minutes),
    )


def upload_statuses(conn: sqlite3.Connection) -> dict[str, str]:
    return {r[0]: r[1] for r in conn.execute("SELECT record_id, upload_status FROM offline_history")}
