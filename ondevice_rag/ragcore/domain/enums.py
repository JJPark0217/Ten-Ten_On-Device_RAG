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
