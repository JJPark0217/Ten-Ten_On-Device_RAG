
from ..domain.enums import RiskLevel
from ..domain.objects import RiskAssessment
from .keyword_risk_rule import KeywordRiskRule


class RiskAssessor:
    
    def __init__(self, classifier=None):
        self.keyword_rule = KeywordRiskRule()
        self.classifier = classifier


        
    
    
    def assess(self, question: str, query_vector=None) -> RiskAssessment:
        keyword_level = self.keyword_rule.match_level(question)
        classifier_level = None

        if self.classifier is not None and query_vector is not None:
            try:
                classifier_level = self.classifier.predict_level(query_vector)
            except RuntimeError as error:
                print(f"Classifier unavailable: {error}")

        if classifier_level is not None:
            final_level = self.higher_level(
                keyword_level, classifier_level
            )
        else:
            final_level = keyword_level

        return RiskAssessment(
            keyword_level=keyword_level,
            classifier_level=classifier_level,
            final_level=final_level,
        )

    
    def higher_level(self, level1: RiskLevel, level2: RiskLevel) -> RiskLevel:
        order = {
            RiskLevel.LOW: 1,
            RiskLevel.MEDIUM: 2,
            RiskLevel.HIGH: 3,
        }

        if order[level1] >= order[level2]:
            return level1

        return level2


