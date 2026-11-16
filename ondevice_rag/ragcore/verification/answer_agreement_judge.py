"""Deterministic agreement grouping for the server's answer ensemble."""
from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher

from ondevice_rag.ragcore.domain.objects import GeneratedAnswer
from ondevice_rag.ragcore.verification.key_fact_extractor import KeyFactExtractor


@dataclass(frozen=True)
class MajorityResult:
    passed: bool
    size: int
    representative: GeneratedAnswer


class AnswerAgreementJudge:
    """Compare figures and procedure steps before comparing answer wording."""

    def __init__(self, *, minimum_similarity: float = 0.68) -> None:
        if isinstance(minimum_similarity, bool) or not 0.0 < minimum_similarity <= 1.0:
            raise ValueError("minimum_similarity must be in (0, 1]")
        self.minimum_similarity = float(minimum_similarity)
        self.extractor = KeyFactExtractor()

    @staticmethod
    def _normalize(text: str) -> str:
        return re.sub(r"\s+", " ", re.sub(r"[^0-9a-z가-힣%°.+-]", " ", text.lower())).strip()

    def agrees(self, left: GeneratedAnswer, right: GeneratedAnswer) -> bool:
        left_facts = self.extractor.extract(left.text)
        right_facts = self.extractor.extract(right.text)
        if left_facts.numeric_facts or right_facts.numeric_facts:
            if left_facts.numeric_facts != right_facts.numeric_facts:
                return False
        if left_facts.step_numbers or right_facts.step_numbers:
            if left_facts.step_numbers != right_facts.step_numbers:
                return False
        a, b = self._normalize(left.text), self._normalize(right.text)
        if not a or not b:
            return False
        ratio = SequenceMatcher(None, a, b).ratio()
        a_words, b_words = set(a.split()), set(b.split())
        union = a_words | b_words
        jaccard = len(a_words & b_words) / len(union) if union else 0.0
        return ratio >= self.minimum_similarity or jaccard >= self.minimum_similarity

    def find_majority(self, answers: Sequence[GeneratedAnswer]) -> MajorityResult:
        if not answers:
            raise ValueError("at least one answered model is required")
        best_index, best_group = 0, [0]
        for index, candidate in enumerate(answers):
            group = [
                other for other, answer in enumerate(answers)
                if other == index or self.agrees(candidate, answer)
            ]
            if len(group) > len(best_group):
                best_index, best_group = index, group
        needed = len(answers) // 2 + 1
        return MajorityResult(
            passed=len(best_group) >= needed,
            size=len(best_group),
            representative=answers[best_index],
        )
