
from ..domain.enums import RiskLevel


class KeywordRiskRule:

    HIGH_KEYWORDS = (
        "긴급", "비상", "정지", "과열",
        "화재", "폭발", "감전", "누출",
    )

    MEDIUM_KEYWORDS = (
        "분해", "교체", "조정",
        "압력", "전압", "연료",
    )

    def match_level(self, question: str) -> RiskLevel:
        if any(word in question for word in self.HIGH_KEYWORDS):
            return RiskLevel.HIGH

        if any(word in question for word in self.MEDIUM_KEYWORDS):
            return RiskLevel.MEDIUM

        return RiskLevel.LOW
