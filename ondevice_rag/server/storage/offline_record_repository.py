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

import json
import sqlite3
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone

from ondevice_rag.ragcore.domain.api_schemas import OfflineRecord
from ondevice_rag.ragcore.domain.objects import SourceRef

VERIFY_STATUSES = ("QUEUED", "RUNNING", "DONE", "FAILED")

_COLUMNS = (
    "record_id, device_id, asked_at, question, risk_level, processing_mode, answer_text, abstain_reason, "
    "evidence_json, answer_confidence, regenerations, db_version, access_level_at_query, received_at, verify_status"
)


def utc_text(at: datetime) -> str:
    """UTC ISO-8601 문자열. 시간대가 없는 값은 UTC로 본다(문자열 비교로 기간을 거르므로 형식을 하나로 맞춘다)."""
    if not isinstance(at, datetime):
        raise TypeError(f"datetime이어야 합니다: {at!r}")
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return at.astimezone(timezone.utc).isoformat()


def sources_json(sources: Sequence[SourceRef]) -> str:
    return json.dumps([asdict(s) for s in sources], ensure_ascii=False)


def sources_from_json(text: str | None) -> tuple[SourceRef, ...]:
    if text is None:
        return ()
    items = json.loads(text)
    if not isinstance(items, list):
        raise ValueError("출처 JSON은 목록이어야 합니다")
    return tuple(
        SourceRef(no=int(i["no"]), doc_name=str(i["doc_name"]), version=str(i["version"]), page=int(i["page"]),
                  section=str(i["section"]), chunk_id=str(i["chunk_id"]))
        for i in items
    )


def record_from_row(row: Sequence) -> StoredOfflineRecord:
    """_COLUMNS 순서의 행을 StoredOfflineRecord로. 다른 저장소의 조인 조회도 쓴다."""
    values = tuple(row)
    return StoredOfflineRecord(
        record_id=values[0], device_id=values[1], asked_at=values[2], question=values[3], risk_level=values[4],
        processing_mode=values[5], answer_text=values[6], abstain_reason=values[7],
        evidence=sources_from_json(values[8]), answer_confidence=values[9], regenerations=int(values[10]),
        db_version=int(values[11]), access_level_at_query=int(values[12]), received_at=values[13],
        verify_status=values[14],
    )


def _check_status(status: str) -> None:
    if status not in VERIFY_STATUSES:
        raise ValueError(f"verify_status는 {VERIFY_STATUSES} 중 하나여야 합니다: {status!r}")


def _range_clause(column: str, asked_from: str | None, asked_to: str | None) -> tuple[str, list]:
    parts: list[str] = []
    params: list = []
    if asked_from is not None:
        parts.append(f"{column} >= ?")
        params.append(asked_from)
    if asked_to is not None:
        parts.append(f"{column} < ?")
        params.append(asked_to)
    return " AND ".join(parts), params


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
        """records를 QUEUED로 저장한다. (새로 넣은 id, 이미 있던 id)를 돌려준다.

        두 목록은 records 순서를 따른다. 같은 묶음 안에서 같은 record_id가 또 나오면 뒤의 것은 duplicates다.
        이미 있던 행이 다른 단말기의 것이어도 덮어쓰지 않고 duplicates로 센다(record_id는 단말기가 만든 UUID).

        INSERT OR IGNORE는 쓰지 않는다. OR IGNORE는 기본 키 충돌뿐 아니라 CHECK·NOT NULL 위반도 조용히 건너뛰어,
        규칙을 어긴 건이 저장 없이 duplicates로 답해지고 단말기에서 UPLOADED로 사라진다(ISS-219).
        일반 INSERT가 IntegrityError를 내면 그 record_id 행이 이미 있을 때만 duplicates로 세고, 아니면 오류를 그대로 올린다.
        """
        received = utc_text(received_at)
        accepted: list[str] = []
        duplicates: list[str] = []
        for r in records:
            try:
                self._connection.execute(
                    f"INSERT INTO offline_records ({_COLUMNS}) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'QUEUED')",
                    (
                        r.record_id, device_id, utc_text(r.asked_at), r.question, r.risk_level,
                        str(getattr(r.processing_mode, "value", r.processing_mode)), r.answer_text,
                        None if r.abstain_reason is None else str(getattr(r.abstain_reason, "value", r.abstain_reason)),
                        sources_json(r.evidence), r.answer_confidence, r.regenerations, r.db_version,
                        r.access_level_at_query, received,
                    ),
                )
            except sqlite3.IntegrityError:
                # 실패한 문장만 되돌려지고 트랜잭션은 남는다. 기본 키 충돌(이미 있는 행)만 중복으로 센다
                if self._connection.execute(
                    "SELECT 1 FROM offline_records WHERE record_id = ?", (r.record_id,)
                ).fetchone() is None:
                    raise
                duplicates.append(r.record_id)
                continue
            accepted.append(r.record_id)
        return accepted, duplicates

    def owners_of(self, record_ids: Collection[str]) -> dict[str, str]:
        """record_id별 저장된 행의 device_id. 없는 id는 빠진다(한 번에 50건 안팎만 넘긴다)."""
        ids = list(dict.fromkeys(record_ids))
        owners: dict[str, str] = {}
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            marks = ", ".join("?" for _ in chunk)
            for record_id, device_id in self._connection.execute(
                f"SELECT record_id, device_id FROM offline_records WHERE record_id IN ({marks})", chunk
            ):
                owners[record_id] = device_id
        return owners

    def get(self, record_id: str) -> StoredOfflineRecord | None:
        row = self._connection.execute(
            f"SELECT {_COLUMNS} FROM offline_records WHERE record_id = ?", (record_id,)
        ).fetchone()
        return record_from_row(row) if row is not None else None

    def claim_next(self, exclude_ids: Collection[str] | None = None) -> StoredOfflineRecord | None:
        """가장 오래된(received_at, 같으면 rowid 순) QUEUED 행 하나를 RUNNING으로 바꿔 돌려준다. 없으면 None.

        조건부 UPDATE(verify_status='QUEUED'일 때만)로 바꾸고, 바뀐 행이 없으면 다음 후보를 본다.
        exclude_ids의 record_id는 후보에서 뺀다(앞 건이 서버 처리에 실패했을 때 그 건을 건너뛰고 다음 건을 잡으려고).
        None이거나 비어 있으면 모든 QUEUED가 후보다.
        """
        excluded = tuple(exclude_ids) if exclude_ids else ()
        skip = f" AND record_id NOT IN ({', '.join('?' * len(excluded))})" if excluded else ""
        while True:
            row = self._connection.execute(
                "SELECT record_id FROM offline_records WHERE verify_status = 'QUEUED'" + skip +
                " ORDER BY received_at, rowid LIMIT 1", excluded
            ).fetchone()
            if row is None:
                return None
            record_id = row[0]
            if self.set_status(record_id, "RUNNING", expected="QUEUED"):
                return self.get(record_id)

    def set_status(self, record_id: str, status: str, *, expected: str | None = None) -> bool:
        """verify_status를 바꾼다. expected를 주면 현재 값이 그것일 때만 바꾼다. 바뀌었으면 True.

        status가 VERIFY_STATUSES에 없으면 ValueError.
        """
        _check_status(status)
        if expected is None:
            cursor = self._connection.execute(
                "UPDATE offline_records SET verify_status = ? WHERE record_id = ?", (status, record_id)
            )
        else:
            _check_status(expected)
            cursor = self._connection.execute(
                "UPDATE offline_records SET verify_status = ? WHERE record_id = ? AND verify_status = ?",
                (status, record_id, expected),
            )
        return cursor.rowcount == 1

    def requeue_running(self) -> int:
        """RUNNING인 행을 모두 QUEUED로 되돌리고 바뀐 행 수를 돌려준다(서버 시작 때 R-03)."""
        cursor = self._connection.execute(
            "UPDATE offline_records SET verify_status = 'QUEUED' WHERE verify_status = 'RUNNING'"
        )
        return max(0, int(cursor.rowcount))

    def count_by_status(
        self, device_id: str | None = None, asked_from: str | None = None, asked_to: str | None = None
    ) -> dict[str, int]:
        """verify_status별 건수. 없는 상태도 0으로 넣는다. device_id를 주면 그 단말기만.

        asked_from·asked_to(UTC ISO-8601)를 주면 asked_at이 [asked_from, asked_to) 안인 것만.
        """
        clause, params = _range_clause("asked_at", asked_from, asked_to)
        conditions = [c for c in (clause, "device_id = ?" if device_id is not None else "") if c]
        if device_id is not None:
            params.append(device_id)
        where = f" WHERE {' AND '.join(conditions)}" if conditions else ""
        counts = dict.fromkeys(VERIFY_STATUSES, 0)
        for status, n in self._connection.execute(
            f"SELECT verify_status, COUNT(*) FROM offline_records{where} GROUP BY verify_status", params
        ):
            counts[status] = int(n)
        return counts
