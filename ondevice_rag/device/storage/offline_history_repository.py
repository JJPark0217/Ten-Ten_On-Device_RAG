"""offline_history 테이블 읽기·쓰기 (상세설계서 6.6절·7.3절, 체크리스트 D-36·T-24, FR-25).

단말기가 오프라인으로 처리한 질문 한 건이 한 행이다. 처리 중 서버에서 전환한 질문과 오프라인 모드 고정 중의
질문도 포함한다. 기본 구현에서도 기록하고(3.4절), 업로드(OfflineHistoryUploader, P-01)와 사후 검증 결과
수신(PostVerificationInbox)은 사후 검증 확장에서 이 테이블을 쓴다.

상태 흐름 (6.6절):
    PENDING   record_offline이 쓴다. 업로드 대상
    UPLOADED  서버가 받았거나 이미 있다고 답한 건. mark_uploaded가 바꾼다
    행은 지우지 않는다. verification_inbox가 record_id로 이 테이블을 참조한다.

트랜잭션:
    모든 메서드의 첫 인자는 SQLite 연결(conn)이다. 이 클래스는 commit·rollback을 하지 않는다
    (LocalCatalogRepository, DeviceSettingsRepository와 같은 방식). 호출 쪽이 `with connect() as conn:`으로 연다.

기록 규칙 (record_offline):
    - 처리 결과가 답변(ANSWERED)이나 보류(ABSTAINED)인 질문만 기록한다. 처리 실패(FAILED)는 서버 결과와 비교할
      오프라인 결과가 없어 사후 검증 판정표(5.8절)에 맞지 않으므로 ValueError다. 거르는 것은 호출 쪽(D-19) 몫이다.
    - record_id는 새 UUID다. 서버 offline_records의 키라서 다른 단말기의 기록과도 겹치면 안 된다.
    - evidence_json은 출처(SourceRef) 목록이다. 답변이면 result.sources, 보류면 보류 안내의 근거 chunk 출처다.
      업로드 형식(api_schemas.OfflineRecord.evidence)과 같은 모양이라 그대로 되돌릴 수 있다.
    - answer_confidence·regenerations는 답변 검증 결과(answer_check)가 있으면 그 값, 없으면 None·0이다.
    - asked_at은 시간대가 있는 datetime만 받고, UTC로 바꿔 마이크로초까지 같은 길이의 문자열로 저장한다.
      그래야 문자열 순서가 시간 순서와 같아 업로드 대상을 오래된 순으로 찾을 수 있다(시간대가 바뀌어도).
"""
from __future__ import annotations

import json
import logging
import sqlite3
import uuid
from collections.abc import Iterable, Iterator
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from enum import Enum

from ondevice_rag.ragcore.domain.api_schemas import OFFLINE_UPLOAD_MAX, OfflineRecord
from ondevice_rag.ragcore.domain.enums import AbstainReason, FinalProcessingMode, QueryStatus, RiskLevel
from ondevice_rag.ragcore.domain.objects import QueryResult, SourceRef

logger = logging.getLogger(__name__)

# 한 SQL 문에 넣는 record_id 수. SQLite의 바인딩 변수 한도(오래된 빌드는 999)보다 작게 잡는다
_BATCH = 500


class UploadStatus(str, Enum):
    """offline_history.upload_status (7.3절). schema.sql의 CHECK와 같은 두 값이다."""

    PENDING = "PENDING"
    UPLOADED = "UPLOADED"

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True)
class OfflineHistoryRecord:
    """offline_history 한 행. evidence는 저장된 evidence_json을 출처 목록으로 되돌린 값이다."""

    record_id: str
    asked_at: datetime             # UTC
    question: str
    risk_level: RiskLevel | None
    processing_mode: FinalProcessingMode
    answer_text: str | None        # 보류면 None
    abstain_reason: AbstainReason | None
    evidence: tuple[SourceRef, ...]
    answer_confidence: float | None
    regenerations: int
    switched_to_offline: bool
    db_version: int
    access_level_at_query: int
    upload_status: UploadStatus

    def to_offline_record(self) -> OfflineRecord:
        """업로드 형식(POST /offline-records의 항목 하나)으로 바꾼다. upload_status·switched_to_offline은 보내지 않는다."""
        return OfflineRecord(
            record_id=self.record_id,
            asked_at=self.asked_at,
            question=self.question,
            risk_level=self.risk_level.value if self.risk_level is not None else None,
            processing_mode=self.processing_mode,
            answer_text=self.answer_text,
            abstain_reason=self.abstain_reason,
            evidence=list(self.evidence),
            answer_confidence=self.answer_confidence,
            regenerations=self.regenerations,
            db_version=self.db_version,
            access_level_at_query=self.access_level_at_query,
        )


_COLUMNS = (
    "record_id, asked_at, question, risk_level, processing_mode, answer_text, abstain_reason, evidence_json, "
    "answer_confidence, regenerations, switched_to_offline, db_version, access_level_at_query, upload_status"
)


def _time_text(at: datetime) -> str:
    """시각을 저장할 문자열로 바꾼다. 시간대가 없는 datetime은 ValueError, datetime이 아니면 TypeError."""
    if not isinstance(at, datetime):
        raise TypeError(f"asked_at은 datetime이어야 합니다: {at!r} ({type(at).__name__})")
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError(f"asked_at에 시간대가 없습니다: {at!r}")
    return at.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _evidence_json(sources: Iterable[SourceRef]) -> str:
    return json.dumps([asdict(s) for s in sources], ensure_ascii=False)


def _evidence_of(result: QueryResult) -> tuple[SourceRef, ...]:
    """기록할 출처. 답변이면 답변 출처, 보류면 보류 안내의 근거 chunk 출처(번호는 1부터)."""
    if result.status is QueryStatus.ANSWERED:
        return tuple(result.sources)
    chunks = result.abstain.evidence if result.abstain is not None else ()
    return tuple(
        SourceRef(no=i, doc_name=c.doc_name, version=c.version, page=c.page, section=c.section, chunk_id=c.chunk_id)
        for i, c in enumerate(chunks, start=1)
    )


def _to_record(row: tuple) -> OfflineHistoryRecord:
    """_COLUMNS 순서의 행 하나를 OfflineHistoryRecord로 바꾼다. 값이 깨졌으면 ValueError·TypeError·KeyError."""
    evidence = tuple(SourceRef(**item) for item in json.loads(row[7]))
    return OfflineHistoryRecord(
        record_id=row[0],
        asked_at=datetime.fromisoformat(row[1]),
        question=row[2],
        risk_level=RiskLevel(row[3]) if row[3] is not None else None,
        processing_mode=FinalProcessingMode(row[4]),
        answer_text=row[5],
        abstain_reason=AbstainReason(row[6]) if row[6] is not None else None,
        evidence=evidence,
        answer_confidence=row[8],
        regenerations=row[9],
        switched_to_offline=bool(row[10]),
        db_version=row[11],
        access_level_at_query=row[12],
        upload_status=UploadStatus(row[13]),
    )


def _batches(record_ids: Iterable[str]) -> Iterator[list[str]]:
    """중복을 없앤 record_id를 _BATCH개씩 나눈다(순서 유지). 비어 있으면 아무것도 내지 않는다."""
    unique = list(dict.fromkeys(record_ids))
    for start in range(0, len(unique), _BATCH):
        yield unique[start:start + _BATCH]


def _require_int(name: str, value: object) -> int:
    """bool은 int의 하위 클래스라 따로 막는다(True가 등급 1로 저장되지 않게)."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name}은 int여야 합니다: {value!r} ({type(value).__name__})")
    return value


class OfflineHistoryRepository:
    """offline_history 테이블 접근. 상태를 갖지 않으므로 하나를 여러 곳에서 같이 써도 된다."""

    # ------------------------------------------------------------ 쓰기

    def record_offline(
        self,
        conn: sqlite3.Connection,
        result: QueryResult,
        switched_to_offline: bool,
        *,
        question: str,
        asked_at: datetime,
        access_level_at_query: int,
        risk_level: RiskLevel | None = None,
    ) -> OfflineHistoryRecord:
        """오프라인으로 처리한 질문 한 건을 PENDING으로 기록하고, 저장한 행을 돌려준다(D-19가 부른다).

        result에 없는 질문 원문·질문 시각·검색에 쓴 권한 등급은 호출 쪽이 넘긴다. risk_level은 지금 QueryResult가
        담지 않아 호출 쪽이 알 때만 넘긴다(없으면 NULL. 서버 offline_records.risk_level도 NULL을 허용한다).
        """
        if result.status not in (QueryStatus.ANSWERED, QueryStatus.ABSTAINED):
            raise ValueError(f"답변·보류만 기록합니다(사후 검증 대상): status={result.status}")
        if result.status is QueryStatus.ANSWERED and result.answer is None:
            raise ValueError("ANSWERED인데 답변 본문(answer)이 없습니다")
        if result.status is QueryStatus.ABSTAINED and result.abstain is None:
            raise ValueError("ABSTAINED인데 보류 안내(abstain)가 없습니다")
        if not isinstance(question, str) or not question.strip():
            raise ValueError(f"질문 원문이 비었습니다: {question!r}")
        if not isinstance(switched_to_offline, bool):
            raise TypeError(f"switched_to_offline은 bool이어야 합니다: {switched_to_offline!r}")
        if risk_level is not None and not isinstance(risk_level, RiskLevel):
            raise TypeError(f"risk_level은 RiskLevel이어야 합니다: {risk_level!r}")
        _require_int("access_level_at_query", access_level_at_query)
        _require_int("db_version", result.db_version)

        check = result.answer_check
        record = OfflineHistoryRecord(
            record_id=str(uuid.uuid4()),
            asked_at=datetime.fromisoformat(_time_text(asked_at)),
            question=question,
            risk_level=risk_level,
            processing_mode=FinalProcessingMode(result.processing_mode),
            answer_text=result.answer if result.status is QueryStatus.ANSWERED else None,
            abstain_reason=result.abstain.reason if result.status is QueryStatus.ABSTAINED else None,
            evidence=_evidence_of(result),
            answer_confidence=check.answer_confidence if check is not None else None,
            regenerations=check.regenerations if check is not None else 0,
            switched_to_offline=switched_to_offline,
            db_version=result.db_version,
            access_level_at_query=access_level_at_query,
            upload_status=UploadStatus.PENDING,
        )
        self.insert(conn, record)
        return record

    def insert(self, conn: sqlite3.Connection, record: OfflineHistoryRecord) -> None:
        """행 하나를 넣는다. 같은 record_id가 있으면 sqlite3.IntegrityError(덮어쓰지 않는다)."""
        conn.execute(
            f"INSERT INTO offline_history ({_COLUMNS}) VALUES ({', '.join('?' * 14)})",
            (
                record.record_id,
                _time_text(record.asked_at),
                record.question,
                record.risk_level.value if record.risk_level is not None else None,
                record.processing_mode.value,
                record.answer_text,
                record.abstain_reason.value if record.abstain_reason is not None else None,
                _evidence_json(record.evidence),
                record.answer_confidence,
                record.regenerations,
                1 if record.switched_to_offline else 0,
                record.db_version,
                record.access_level_at_query,
                record.upload_status.value,
            ),
        )

    def mark_uploaded(self, conn: sqlite3.Connection, record_ids: Iterable[str]) -> int:
        """PENDING인 행을 UPLOADED로 바꾸고 바뀐 행 수를 돌려준다(P-01이 서버의 accepted·duplicates로 부른다).

        이미 UPLOADED인 행과 없는 record_id는 건너뛴다. 중복은 한 번으로 친다. 비어 있으면 0이다.
        """
        changed = 0
        for batch in _batches(record_ids):
            cursor = conn.execute(
                f"UPDATE offline_history SET upload_status = ? "
                f"WHERE upload_status = ? AND record_id IN ({', '.join('?' * len(batch))})",
                (UploadStatus.UPLOADED.value, UploadStatus.PENDING.value, *batch),
            )
            changed += cursor.rowcount
        return changed

    # ------------------------------------------------------------ 읽기

    def find(self, conn: sqlite3.Connection, record_id: str) -> OfflineHistoryRecord | None:
        """행 하나. 없으면 None. 값이 깨진 행이면 ValueError 등을 그대로 올린다."""
        row = conn.execute(f"SELECT {_COLUMNS} FROM offline_history WHERE record_id = ?", (record_id,)).fetchone()
        return _to_record(tuple(row)) if row is not None else None

    def list_pending(self, conn: sqlite3.Connection, limit: int = OFFLINE_UPLOAD_MAX) -> list[OfflineHistoryRecord]:
        """업로드할 PENDING 행을 오래된 순(질문 시각, 같으면 record_id)으로 최대 limit개 돌려준다.

        값이 깨진 행은 경고를 남기고 건너뛴다. 한 행 때문에 업로드 전체가 멈추지 않게 하기 위해서다.
        건너뛴 행은 PENDING으로 남으므로 count_pending에는 들어간다.
        """
        _require_int("limit", limit)
        if limit <= 0:
            raise ValueError(f"limit은 1 이상이어야 합니다: {limit}")
        records: list[OfflineHistoryRecord] = []
        rows = conn.execute(
            f"SELECT {_COLUMNS} FROM offline_history WHERE upload_status = ? ORDER BY asked_at, record_id",
            (UploadStatus.PENDING.value,),
        )
        for row in rows:
            try:
                records.append(_to_record(tuple(row)))
            except (ValueError, TypeError, KeyError) as e:
                logger.warning("offline_history 행을 읽지 못해 건너뜁니다: record_id=%r (%s)", row[0], e)
                continue
            if len(records) >= limit:
                break
        return records

    def count_pending(self, conn: sqlite3.Connection) -> int:
        """업로드 전(PENDING) 행 수. 화면의 '올릴 이력' 표시와 시험에 쓴다."""
        return conn.execute(
            "SELECT COUNT(*) FROM offline_history WHERE upload_status = ?", (UploadStatus.PENDING.value,)
        ).fetchone()[0]
