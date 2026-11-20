"""Score retrieval quality using chunk similarity and agreement."""
from __future__ import annotations
from itertools import combinations
import numpy as np
from ..domain.enums import ConfidenceLevel
from ..domain.objects import ConfidenceAssessment


class RetrievalConfidenceEvaluator:
    def __init__(self, weights=(0.5, 0.3, 0.2), inner_weights=(0.7, 0.3), bounds=(0.30, 0.55, 0.80)):
        self.weights = tuple(map(float, weights))
        self.inner_weights = tuple(map(float, inner_weights))
        self.bounds = tuple(map(float, bounds))
        if len(self.weights) != 3 or len(self.inner_weights) != 2 or len(self.bounds) != 3:
            raise ValueError("Invalid confidence settings")

    def evaluate(self, hits) -> ConfidenceAssessment:
        if not hits:
            return ConfidenceAssessment(0.0, 0.0, 0.0, 1.0, 0.0, ConfidenceLevel.VERY_LOW)
        similarities = [float(hit.similarity) for hit in hits]
        s1 = max(similarities)
        mean_s = sum(similarities) / len(similarities)
        cosines = []
        for left, right in combinations(hits, 2):
            if left.embedding is None or right.embedding is None:
                continue
            a, b = np.asarray(left.embedding, dtype=float).ravel(), np.asarray(right.embedding, dtype=float).ravel()
            if a.shape != b.shape or a.size == 0:
                continue
            magnitude = float(np.linalg.norm(a) * np.linalg.norm(b))
            if magnitude:
                cosines.append(float(np.dot(a, b) / magnitude))
        ec = sum(cosines) / len(cosines) if cosines else 0.0
        sq = 1.0
        score = self.weights[0] * (self.inner_weights[0] * s1 + self.inner_weights[1] * mean_s) + self.weights[1] * ec + self.weights[2] * sq
        low, medium, high = self.bounds
        level = (ConfidenceLevel.HIGH if score > high else ConfidenceLevel.MEDIUM if score >= medium
                 else ConfidenceLevel.LOW if score >= low else ConfidenceLevel.VERY_LOW)
        return ConfidenceAssessment(s1, mean_s, ec, sq, score, level)
