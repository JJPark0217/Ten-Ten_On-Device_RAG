"""위험도 분류기 포트 (상세설계서 4.2절). 구현: SklearnRiskClassifier."""
from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

import numpy as np

if TYPE_CHECKING:
    from ondevice_rag.ragcore.domain.enums import RiskLevel


class RiskClassifier(Protocol):
    def predict_level(self, query_vector: np.ndarray) -> RiskLevel: ...
