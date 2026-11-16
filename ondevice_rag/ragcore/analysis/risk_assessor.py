"""Combine keyword and model predictions without lowering risk."""
from __future__ import annotations
import logging
from ..domain.enums import RiskLevel
from ..domain.objects import RiskAssessment
from .keyword_risk_rule import KeywordRiskRule

logger = logging.getLogger(__name__)
_ORDER = {RiskLevel.LOW: 0, RiskLevel.MEDIUM: 1, RiskLevel.HIGH: 2}


class RiskAssessor:
    def __init__(self, classifier=None, keyword_rule=None):
        self.classifier = classifier
        self.keyword_rule = keyword_rule or KeywordRiskRule()

    @staticmethod
    def higher_level(left: RiskLevel, right: RiskLevel) -> RiskLevel:
        return left if _ORDER[left] >= _ORDER[right] else right

    def assess(self, question: str, query_vector=None) -> RiskAssessment:
        keyword = self.keyword_rule.match_level(question)
        predicted = None
        if (self.classifier is not None and query_vector is not None
                and getattr(self.classifier, "model", True) is not None):
            try:
                predicted = self.classifier.predict_level(query_vector)
            except RuntimeError as exc:
                # Missing model is expected; other model errors still need attention.
                if getattr(self.classifier, "model", True) is not None:
                    raise
                logger.warning("Risk classifier not loaded: %s", exc)
        if predicted is not None and not isinstance(predicted, RiskLevel):
            raise TypeError("Risk classifier must return RiskLevel")
        return RiskAssessment(keyword, predicted, self.higher_level(keyword, predicted) if predicted else keyword)
