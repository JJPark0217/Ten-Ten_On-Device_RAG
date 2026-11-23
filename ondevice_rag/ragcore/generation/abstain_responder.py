"""Give a clear reason when the system cannot safely answer."""
from ..domain.enums import AbstainReason
from ..domain.objects import AbstainNotice

_MESSAGES = {
    AbstainReason.NO_RESULT: ("질문과 관련된 등록 문서를 찾지 못했습니다.", "질문을 바꾸거나 관리자에게 문서 등록을 요청하세요."),
    AbstainReason.LOW_CONFIDENCE: ("질문과 관련된 데이터의 신뢰도가 낮습니다.", "장비명과 상황을 넣어 다시 질문하세요."),
    AbstainReason.EQUIPMENT_AMBIGUOUS: ("어떤 장비인지 선택해 주세요.", "장비를 선택한 뒤 다시 질문하세요."),
    AbstainReason.VALUE_CONFLICT: ("문서 간 수치가 다릅니다. 관리자 확인이 필요합니다.", "아래 출처를 확인하세요."),
    AbstainReason.OFFLINE_UNCERTAIN: ("답변을 확신할 수 없습니다. 아래 원문을 확인하세요.", "근거 문서를 직접 확인하세요."),
    AbstainReason.ENSEMBLE_DISAGREE: ("모델 간 답변이 일치하지 않습니다. 아래 원문을 확인하세요.", "근거 문서를 직접 확인하세요."),
}


class AbstainResponder:
    def build_notice(self, reason: AbstainReason, details=None) -> AbstainNotice:
        details = details or {}
        message, action = _MESSAGES[reason]
        return AbstainNotice(reason, message, action,
                             tuple(details.get("equipment_candidates", ())),
                             tuple(details.get("conflicts", ())),
                             tuple(details.get("evidence", ())))
