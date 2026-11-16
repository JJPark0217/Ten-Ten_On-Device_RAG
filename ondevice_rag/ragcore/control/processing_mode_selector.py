"""Pick the processing mode from risk, confidence and device load."""
from ..domain.enums import RiskLevel, ConfidenceLevel, ResourceLevel, ProcessingMode


class ProcessingModeSelector:
    def select_mode(self, risk_level: RiskLevel, confidence_level: ConfidenceLevel,
                    resource_level: ResourceLevel | None = None) -> ProcessingMode:
        if confidence_level is ConfidenceLevel.VERY_LOW:
            return ProcessingMode.ABSTAIN
        if risk_level is RiskLevel.HIGH or confidence_level is ConfidenceLevel.LOW:
            return ProcessingMode.SAFE
        if resource_level is ResourceLevel.CRITICAL and risk_level is RiskLevel.LOW:
            return ProcessingMode.ECO
        return ProcessingMode.NORMAL
