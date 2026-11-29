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
      저장 전에 Python float·int로 바꾸고 범위(신뢰도 0~1, 재생성 0 이상)를 검사한다. numpy 값(llama
      로그확률에서 나온 float32 등)을 그대로 넣으면 SQLite가 BLOB으로 저장해, 그 행 하나 때문에 업로드가
      계속 실패하기 때문이다. 출처 항목의 형도 저장 전에 검사한다(읽을 때와 같은 규칙).
    - status·processing_mode는 enum으로 바꿔 비교한다(문자열 'ANSWERED'도 같은 뜻으로 다룬다). 답변·보류인데
      최종 모드가 ERROR면 서로 맞지 않으므로 ValueError다.
    - asked_at은 시간대가 있는 datetime만 받고, UTC로 바꿔 마이크로초까지 같은 길이의 문자열로 저장한다.
      그래야 문자열 순서가 시간 순서와 같아 업로드 대상을 오래된 순으로 찾을 수 있다(시간대가 바뀌어도).
"""
from __future__ import annotations

import json
import logging
import math
import numbers
import operator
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


def _evidence_of(result: QueryResult, status: QueryStatus) -> tuple[SourceRef, ...]:
    """기록할 출처. 답변이면 답변 출처, 보류면 보류 안내의 근거 chunk 출처(번호는 1부터).

    읽을 때(_source_from)와 같은 규칙으로 검사한다. 쓸 때 통과한 행을 읽을 때 거부하면, 기록은 됐는데
    영원히 올라가지 않는 행이 생기기 때문이다. 형이 틀리면 TypeError."""
    if status is QueryStatus.ANSWERED:
        sources = tuple(result.sources)
    else:
        chunks = result.abstain.evidence if result.abstain is not None else ()
        sources = tuple(
            SourceRef(no=i, doc_name=c.doc_name, version=c.version, page=c.page, section=c.section,
                      chunk_id=c.chunk_id)
            for i, c in enumerate(chunks, start=1)
        )
    for s in sources:
        if not isinstance(s, SourceRef):
            raise TypeError(f"출처는 SourceRef여야 합니다: {s!r}")
        _source_from(asdict(s))
    return sources


_SOURCE_TYPES = {"no": int, "doc_name": str, "version": str, "page": int, "section": str, "chunk_id": str}


def _source_from(item: object) -> SourceRef:
    """evidence_json 항목 하나를 SourceRef로. 필드가 다르거나 형이 틀리면 TypeError.

    SourceRef는 dataclass라 pydantic이 다시 검사하지 않는다. 여기서 막지 않으면 깨진 값이 업로드까지 가서
    서버가 묶음 전체를 422로 거절한다."""
    if not isinstance(item, dict) or set(item) != set(_SOURCE_TYPES):
        raise TypeError(f"출처 항목의 필드가 다릅니다: {item!r}")
    for key, kind in _SOURCE_TYPES.items():
        value = item[key]
        if isinstance(value, bool) or not isinstance(value, kind):
            raise TypeError(f"출처 항목 {key}의 형이 다릅니다: {value!r}")
    return SourceRef(**item)


def _stored_time(text: object) -> datetime:
    """저장된 asked_at을 되돌린다. 시간대가 없으면(이 클래스가 쓴 값이 아니면) ValueError."""
    if not isinstance(text, str):
        raise TypeError(f"asked_at이 문자열이 아닙니다: {text!r}")
    at = datetime.fromisoformat(text)
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError(f"저장된 asked_at에 시간대가 없습니다: {text!r}")
    return at


def _to_record(row: tuple) -> OfflineHistoryRecord:
    """_COLUMNS 순서의 행 하나를 OfflineHistoryRecord로 바꾼다. 값이 깨졌으면 ValueError·TypeError."""
    evidence = tuple(_source_from(item) for item in json.loads(row[7]))
    return OfflineHistoryRecord(
        record_id=row[0],
        asked_at=_stored_time(row[1]),
        question=row[2],
        risk_level=RiskLevel(row[3]) if row[3] is not None else None,
        processing_mode=FinalProcessingMode(row[4]),
        answer_text=row[5],
        abstain_reason=AbstainReason(row[6]) if row[6] is not None else None,
        evidence=evidence,
        answer_confidence=_confidence(row[8]),
        regenerations=_require_int("regenerations", row[9]),
        switched_to_offline=bool(row[10]),
        db_version=_require_int("db_version", row[11]),
        access_level_at_query=_require_int("access_level_at_query", row[12]),
        upload_status=UploadStatus(row[13]),
    )


def _batches(record_ids: Iterable[str]) -> Iterator[list[str]]:
    """중복을 없앤 record_id를 _BATCH개씩 나눈다(순서 유지). 비어 있으면 아무것도 내지 않는다."""
    unique = list(dict.fromkeys(record_ids))
    for start in range(0, len(unique), _BATCH):
        yield unique[start:start + _BATCH]


def _require_int(name: str, value: object) -> int:
    """정수를 Python int로 돌려준다(numpy 정수·IntEnum도 받는다). bool은 int의 하위 클래스라 따로 막는다
    (True가 등급 1로 저장되지 않게). numpy.bool_은 numbers.Integral이 아니라서 같이 막힌다. 실수·문자열은
    TypeError."""
    if isinstance(value, bool) or not isinstance(value, numbers.Integral):
        raise TypeError(f"{name}은 int여야 합니다: {value!r} ({type(value).__name__})")
    return operator.index(value)


def _confidence(value: object) -> float | None:
    """답변 신뢰도를 Python float로 돌려준다. None은 그대로. 숫자가 아니면 TypeError, 0~1 밖이거나
    nan·inf면 ValueError(설계서 6.4절: 0~1 가중합)."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, numbers.Real):
        raise TypeError(f"answer_confidence는 실수여야 합니다: {value!r} ({type(value).__name__})")
    try:
        number = float(value)
    except OverflowError:
        raise ValueError(f"answer_confidence가 너무 큽니다: {value!r}") from None
    if not 0.0 <= number <= 1.0:                 # nan은 비교가 모두 False라 여기서 같이 걸린다
        raise ValueError(f"answer_confidence는 0~1이어야 합니다: {value!r}")
    return number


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

        result에 없는 질문 원문·질문 시각·검색에 쓴 권한 등급은 호출 쪽이 넘긴다. risk_level은 QueryResult에
        담겨 있어도 이 함수가 읽지 않으므로 호출 쪽이 넘긴다(없으면 NULL. 서버 offline_records.risk_level도 NULL을 허용한다).
        """
        status = QueryStatus(result.status)           # 문자열이어도 enum으로 바꿔 비교한다
        mode = FinalProcessingMode(result.processing_mode)
        if status not in (QueryStatus.ANSWERED, QueryStatus.ABSTAINED):
            raise ValueError(f"답변·보류만 기록합니다(사후 검증 대상): status={status}")
        if mode is FinalProcessingMode.ERROR:
            raise ValueError(f"{status}인데 최종 모드가 ERROR입니다")
        if status is QueryStatus.ANSWERED and (not isinstance(result.answer, str) or not result.answer.strip()):
            raise ValueError(f"ANSWERED인데 답변 본문(answer)이 없습니다: {result.answer!r}")
        if status is QueryStatus.ABSTAINED and result.abstain is None:
            raise ValueError("ABSTAINED인데 보류 안내(abstain)가 없습니다")
        if not isinstance(question, str) or not question.strip():
            raise ValueError(f"질문 원문이 비었습니다: {question!r}")
        if not isinstance(switched_to_offline, bool):
            raise TypeError(f"switched_to_offline은 bool이어야 합니다: {switched_to_offline!r}")
        if risk_level is not None and not isinstance(risk_level, RiskLevel):
            raise TypeError(f"risk_level은 RiskLevel이어야 합니다: {risk_level!r}")
        access_level = _require_int("access_level_at_query", access_level_at_query)
        if not 1 <= access_level <= 3:      # 서버 접수 검사와 같은 범위(5.8절). 밖이면 서버가 묶음을 422로 거절한다
            raise ValueError(f"access_level_at_query는 1~3이어야 합니다: {access_level}")
        db_version = _require_int("db_version", result.db_version)
        check = result.answer_check
        regenerations = _require_int("regenerations", check.regenerations) if check is not None else 0
        if regenerations < 0:
            raise ValueError(f"regenerations는 0 이상이어야 합니다: {regenerations}")

        record = OfflineHistoryRecord(
            record_id=str(uuid.uuid4()),
            asked_at=datetime.fromisoformat(_time_text(asked_at)),
            question=question,
            risk_level=risk_level,
            processing_mode=mode,
            answer_text=result.answer if status is QueryStatus.ANSWERED else None,
            abstain_reason=AbstainReason(result.abstain.reason) if status is QueryStatus.ABSTAINED else None,
            evidence=_evidence_of(result, status),
            answer_confidence=_confidence(check.answer_confidence) if check is not None else None,
            regenerations=regenerations,
            switched_to_offline=switched_to_offline,
            db_version=db_version,
            access_level_at_query=access_level,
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
        문자열 하나를 넘기면 글자마다 찾게 되므로 TypeError다(목록으로 넘긴다).
        """
        if isinstance(record_ids, (str, bytes)):
            raise TypeError("record_ids는 record_id 목록이어야 합니다(문자열 하나가 아니라)")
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

        값이 깨졌거나 업로드 형식(OfflineRecord)으로 바꿀 수 없는 행은 경고를 남기고 건너뛴다. 한 행 때문에
        업로드 전체가 멈추지 않게 하기 위해서다. 건너뛴 행은 PENDING으로 남으므로 count_pending에는 들어간다
        (업로더는 count_pending이 0이 될 때까지 되풀이하면 안 된다).
        """
        _require_int("limit", limit)
        if limit <= 0:
            raise ValueError(f"limit은 1 이상이어야 합니다: {limit}")
        records: list[OfflineHistoryRecord] = []
        # 다 읽어 둔다. 읽는 중인 문장을 남긴 채 경고 로그가 예외(→ 이 프레임)를 붙잡으면, 연결을 닫아도 읽기 잠금이
        # 남아 다른 연결의 쓰기가 막힌다(verification_inbox_repository.list_for_review와 같은 이유)
        rows = conn.execute(
            f"SELECT {_COLUMNS} FROM offline_history WHERE upload_status = ? ORDER BY asked_at, record_id",
            (UploadStatus.PENDING.value,),
        ).fetchall()
        for row in rows:
            try:
                record = _to_record(tuple(row))
                record.to_offline_record()        # 올릴 수 없는 값이면 여기서 걸러 낸다(ValidationError는 ValueError)
                records.append(record)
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
