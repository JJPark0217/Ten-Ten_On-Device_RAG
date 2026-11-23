"""V-08 AnswerConfidenceScorer: 답변 신뢰도 = w0·p_tok + w1·s1 + w2·g (상세설계서 6.4절).

값의 약속은 contracts.py에 있다. 결과는 [0, 1]로 자른다. 가중치는 RecheckConfig.weights = (p_tok, s1, g) 순서다.
"""
from __future__ import annotations

import math
from collections.abc import Sequence
from typing import TYPE_CHECKING

from ondevice_rag.device.verification.contracts import GroundingEvaluator
from ondevice_rag.device.verification.recheck_config import RecheckConfig

if TYPE_CHECKING:
    from ondevice_rag.ragcore.domain.objects import GeneratedAnswer, RetrievedChunk


def _unit(value: float) -> float:
    """0~1로 자른다. NaN은 0.0."""
    if math.isnan(value):
        return 0.0
    return max(0.0, min(1.0, value))


class AnswerConfidenceScorer:
    def __init__(self, config: RecheckConfig, grounding: GroundingEvaluator) -> None:
        self._weights = tuple(config.weights)
        self._grounding = grounding

    @staticmethod
    def token_probability(logprobs: Sequence[float] | None) -> float:
        """p_tok = exp(로그확률 평균). None·빈 목록·NaN·-inf가 있으면 0.0이다."""
        if not logprobs:
            return 0.0
        if any(math.isnan(item) or item == -math.inf for item in logprobs):
            return 0.0
        mean = sum(logprobs) / len(logprobs)
        if not math.isfinite(mean):
            return 0.0
        return _unit(math.exp(min(mean, 0.0)))

    @staticmethod
    def top_similarity(evidence: Sequence[RetrievedChunk]) -> float:
        """s1 = 근거 최고 유사도를 0~1로 자른 값. 근거가 비면 0.0."""
        if not evidence:
            return 0.0
        return _unit(max(_unit(chunk.similarity) for chunk in evidence))

    def score(self, answer: GeneratedAnswer, evidence: Sequence[RetrievedChunk]) -> float:
        p_tok = self.token_probability(answer.token_logprobs)
        s1 = self.top_similarity(evidence)
        g = _unit(self._grounding.grounding_ratio(answer, evidence))
        w0, w1, w2 = self._weights
        return _unit(w0 * p_tok + w1 * s1 + w2 * g)
