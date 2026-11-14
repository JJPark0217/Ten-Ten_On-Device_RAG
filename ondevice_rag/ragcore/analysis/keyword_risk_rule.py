"""Simple keyword-based risk level checks."""
import unicodedata
from ..domain.enums import RiskLevel


class KeywordRiskRule:
    HIGH_KEYWORDS = ("긴급", "비상", "정지", "과열", "화재", "폭발", "감전", "누출")
    MEDIUM_KEYWORDS = ("분해", "교체", "조정", "압력", "전압", "연료")

    def __init__(self, high_keywords=None, medium_keywords=None):
        self.high_keywords = tuple(high_keywords) if high_keywords is not None else self.HIGH_KEYWORDS
        self.medium_keywords = tuple(medium_keywords) if medium_keywords is not None else self.MEDIUM_KEYWORDS

    def match_level(self, question: str) -> RiskLevel:
        text = unicodedata.normalize("NFC", question).casefold()
        if any(unicodedata.normalize("NFC", word).casefold() in text for word in self.high_keywords):
            return RiskLevel.HIGH
        if any(unicodedata.normalize("NFC", word).casefold() in text for word in self.medium_keywords):
            return RiskLevel.MEDIUM
        return RiskLevel.LOW
