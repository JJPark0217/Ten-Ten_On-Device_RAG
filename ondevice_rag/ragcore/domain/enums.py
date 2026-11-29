"""열거형 (상세설계서 4.3절, 4.8절)."""
from __future__ import annotations

from enum import Enum


class _StrEnum(str, Enum):
    """JSON 로그·API 응답에 이름 그대로 실을 수 있는 문자열 열거형.

    상세설계서 4.10절에서의 JSON 로그, 8.2절에서의 API 응답을 위해
    열거형을 별도로 정의"""

    def __str__(self) -> str:
        return self.value


class RiskLevel(_StrEnum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"


class ConfidenceLevel(_StrEnum):
    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"
    VERY_LOW = "VERY_LOW"


class ResourceLevel(_StrEnum):
    GOOD = "GOOD"
    NORMAL = "NORMAL"
    CRITICAL = "CRITICAL"


# 상세설계서 v3에 클래스명이 없어서 ProcessingMode, FinalProcessingMode 새로 정의
class ProcessingMode(_StrEnum):
    """ProcessingModeSelector가 고를 수 있는 모드 4종."""

    ECO = "ECO"
    NORMAL = "NORMAL"
    SAFE = "SAFE"
    ABSTAIN = "ABSTAIN"


class FinalProcessingMode(_StrEnum):
    """최종 처리 모드. ProcessingMode 4종에 처리 실패(ERROR)를 더한 값.

    ProcessingModeSelector는 ERROR를 반환할 수 없으므로 별도 타입으로 제한함.

    QueryContext.processing_mode와 QueryResult.processing_mode가 쓴다.
    """

    ECO = ProcessingMode.ECO.value
    NORMAL = ProcessingMode.NORMAL.value
    SAFE = ProcessingMode.SAFE.value
    ABSTAIN = ProcessingMode.ABSTAIN.value
    ERROR = "ERROR"


class OperatingMode(_StrEnum):
    INTERNAL = "INTERNAL"
    OFFLINE = "OFFLINE"
    OFFLINE_LOCKED = "OFFLINE_LOCKED" # 단말기에서 일부러 오프라인으로 묶어 둔 상태(네트워크 연결과 무관)


class AbstainReason(_StrEnum):
    """보류 사유 코드 (4.8절)."""

    NO_RESULT = "NO_RESULT"
    LOW_CONFIDENCE = "LOW_CONFIDENCE"
    EQUIPMENT_AMBIGUOUS = "EQUIPMENT_AMBIGUOUS"
    VALUE_CONFLICT = "VALUE_CONFLICT"
    OFFLINE_UNCERTAIN = "OFFLINE_UNCERTAIN"
    ENSEMBLE_DISAGREE = "ENSEMBLE_DISAGREE"

class AnswerCheckMethod(_StrEnum):
    """(설계서 v3 4.3절 참고): AnswerCheck 객체에 포함되는 열거형."""

    ENSEMBLE = "ENSEMBLE"
    RECHECK = "RECHECK"
    NONE = "NONE"


class QueryStatus(_StrEnum):
    """(설계서 v3 4.3절 참고): QueryResult 객체에 포함되는 열거형."""
    
    ANSWERED = "ANSWERED"
    ABSTAINED = "ABSTAINED"
    FAILED = "FAILED"


class ProcessedBy(_StrEnum):
    """(설계서 v3 4.3절 참고): QueryResult 객체에 포함되는 열거형."""

    SERVER = "SERVER"
    DEVICE = "DEVICE"


class PdfFailReason(_StrEnum):
    """PdfTextExtractor가 PDF를 읽지 못했을 때의 사유 (4.2절, 5.3절 사유 코드 표).

    5.3절의 등록 실패 사유는 6개(FILENAME_INVALID, DELETING_IN_PROGRESS, ENCRYPTED,
    CORRUPTED, NO_TEXT, INDEXING_ERROR)인데, 여기에는 추출기가 던질 수 있는 2개만 둔다.
    서버 전용인 나머지는 server/models.py에서 6개를 한 열거형으로 묶고,
    이 값과 같은 이름으로 대응시킨다(공통 코어가 server에 의존하지 않게 하려는 분리, NFR-08).

    NO_TEXT(스캔 이미지 PDF)는 일부러 뺐다. PDF 자체는 정상으로 열리고 "페이지당 평균 20자 미만이면
    실패"는 현재 정책일 뿐이라, 추출기가 아니라 IngestionWorker(S-10)가 PageText를 보고 판정한다.
    """

    ENCRYPTED = "ENCRYPTED"   # 암호가 걸린 PDF
    CORRUPTED = "CORRUPTED"   # PDF를 열 수 없음


# ---------------------------------------------------------------- API·상태값 (8장, 5.5절, 5.8절)

class ErrorCode(_StrEnum):
    """오류 응답 {"code": ..., "message": ...}의 code 값 (8.1절).

    HTTP 상태와의 대응은 api_schemas.ERROR_HTTP_STATUS에 둔다.
    """

    TOKEN_INVALID = "TOKEN_INVALID"                         # 401 단말기 토큰이 없거나 틀림
    SESSION_EXPIRED = "SESSION_EXPIRED"                     # 401 관리자 세션 만료(세션이 없거나 10분 무조작으로 끝남)
    LOGIN_FAILED = "LOGIN_FAILED"                           # 401 관리자 로그인 암호 불일치. 세션 만료(SESSION_EXPIRED)와 구분하며, 설계서 8.1절 표에 없던 코드를 추가함
    DEVICE_SUSPENDED = "DEVICE_SUSPENDED"                   # 403 사용 중지 단말기가 허용 밖 API 호출
    ADMIN_PASSWORD_MISMATCH = "ADMIN_PASSWORD_MISMATCH"     # 403 승인·권한 수정·사용 중지 때 관리자 암호 불일치
    NOT_FOUND = "NOT_FOUND"                                 # 404
    DOC_DELETING = "DOC_DELETING"                           # 409 삭제 중인 문서
    INVALID_INPUT = "INVALID_INPUT"                         # 422
    INTERNAL_ERROR = "INTERNAL_ERROR"                       # 500 서버 내부 오류


class DeviceStatus(_StrEnum):
    """단말기 상태 (5.5절). 서버 devices.status와 단말기 device_status가 같은 값을 쓴다."""

    PENDING = "PENDING"        # 승인 대기
    ACTIVE = "ACTIVE"          # 사용 중
    SUSPENDED = "SUSPENDED"    # 사용 중지


class QueryJobStatus(_StrEnum):
    """내부망 질의 작업의 진행 상태 (8.2절 GET /queries/{job_id})."""

    RUNNING = "RUNNING"
    DONE = "DONE"
    FAILED = "FAILED"


class QueryJobFailReason(_StrEnum):
    """내부망 질의 작업이 FAILED가 된 원인 (8.2절 GET /queries/{job_id}의 fail_reason, ISS-147 ③).

    단말기는 ERROR·TIMEOUT이면 같은 질문을 단말기에서 처리하고, ACCESS_LEVEL_LOWERED이거나 원인이 없거나(옛 서버)
    모르는 값이면 처리 실패를 그대로 보인다. 등급이 낮아진 단말기가 동기화 전의 상위 등급 문서로 답하지 않게 하려는 것이다.
    """

    # 조회 때 단말기의 현재 등급이 검색 등급보다 낮음(NFR-12). 실패한 작업은 서버가 기록한 반영 등급이 현재 등급보다
    # 높을 때(반영 대기)도 이 원인이다
    ACCESS_LEVEL_LOWERED = "ACCESS_LEVEL_LOWERED"
    TIMEOUT = "TIMEOUT"                             # 작업 마감(job_timeout_s)이 지남
    ERROR = "ERROR"                                 # 실행 중 예외, 또는 파이프라인이 처리 실패 결과를 냄


class DocStatus(_StrEnum):
    """문서 상태 (7.2절 documents.status)."""

    PROCESSING = "PROCESSING"
    REGISTERED = "REGISTERED"
    DELETING = "DELETING"


class Verdict(_StrEnum):
    """사후 검증 판정 5종 (5.8절)."""

    MATCH = "MATCH"
    MISMATCH = "MISMATCH"
    NEW_ANSWER = "NEW_ANSWER"
    BOTH_ABSTAINED = "BOTH_ABSTAINED"
    SERVER_UNCONFIRMED = "SERVER_UNCONFIRMED"
