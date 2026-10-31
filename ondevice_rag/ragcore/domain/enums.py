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
    """AnswerCheck에서 활용하는 열거형"""

    ENSEMBLE = "ENSEMBLE"
    RECHECK = "RECHECK"
    NONE = "NONE"


class QueryStatus(_StrEnum):
    """"""
    
    ANSWERED = "ANSWERED"
    ABSTAINED = "ABSTAINED"
    FAILED = "FAILED"


class ProcessedBy(_StrEnum):
    SERVER = "SERVER"
    DEVICE = "DEVICE"
