"""Compare key answer facts and select the largest pairwise-consistent group."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import combinations
import math

from ondevice_rag.ragcore.domain.objects import GeneratedAnswer
from ondevice_rag.ragcore.verification.key_fact_extractor import KeyFactExtractor
from ondevice_rag.ragcore.verification.unit_value_tokens import covers, extract_unit_tokens


@dataclass(frozen=True)
class MajorityResult:
    passed: bool
    size: int
    representative: GeneratedAnswer


class AnswerAgreementJudge:
    """Implement the ordered key-fact rules in detailed design §4.9.

    The answer sentences themselves are never compared. Embedding similarity is
    used only when the extracted facts do not provide a direct comparison.
    """

    def __init__(
        self,
        *,
        numeric_tolerance: float = 0.01,
        step_order_min: float = 0.8,
        semantic_min: float = 0.85,
        embedder=None,
        equipment_dictionary=None,
        measured_terms=None,
        qualifier_groups=None,
    ) -> None:
        for name, value in (
            ("numeric_tolerance", numeric_tolerance),
            ("step_order_min", step_order_min),
            ("semantic_min", semantic_min),
        ):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name} must be a number")
            if value < 0.0 or value > 1.0:
                raise ValueError(f"{name} must be in [0, 1]")
        self.numeric_tolerance = float(numeric_tolerance)
        self.step_order_min = float(step_order_min)
        self.semantic_min = float(semantic_min)
        self.embedder = embedder
        self.extractor = KeyFactExtractor(
            equipment_dictionary=equipment_dictionary,
            measured_terms=measured_terms,
            qualifier_groups=qualifier_groups,
        )

    @staticmethod
    def _lcs_length(left: Sequence[str], right: Sequence[str]) -> int:
        previous = [0] * (len(right) + 1)
        for left_item in left:
            current = [0]
            for index, right_item in enumerate(right, start=1):
                if left_item == right_item:
                    current.append(previous[index - 1] + 1)
                else:
                    current.append(max(previous[index], current[-1]))
            previous = current
        return previous[-1]

    def _semantic_agreement(self, left: str, right: str) -> bool:
        if self.embedder is None:
            return False
        try:
            vectors = self.embedder.embed_texts([left, right])
            first, second = vectors[0], vectors[1]
            if len(first) != len(second) or not len(first):
                return False
            a = [float(value) for value in first]
            b = [float(value) for value in second]
            norm_a = math.sqrt(sum(value * value for value in a))
            norm_b = math.sqrt(sum(value * value for value in b))
            if not norm_a or not norm_b:
                return False
            cosine = sum(x * y for x, y in zip(a, b)) / (norm_a * norm_b)
            return math.isfinite(cosine) and cosine >= self.semantic_min
        except Exception:
            return False

    @staticmethod
    def _group_numeric_facts(facts):
        grouped = defaultdict(list)
        for fact in facts.numeric_facts:
            grouped[(fact.term, fact.context, fact.unit)].append(float(fact.value))
        for values in grouped.values():
            values.sort()
        return grouped

    def _numeric_comparison(self, left, right) -> tuple[bool, bool]:
        """Return (conflict, comparable); values are already in normalized units."""
        left_groups = self._group_numeric_facts(left)
        right_groups = self._group_numeric_facts(right)
        shared_keys = left_groups.keys() & right_groups.keys()
        comparable = False

        for key in shared_keys:
            left_values = left_groups[key]
            right_values = right_groups[key]
            if len(left_values) != len(right_values):
                continue
            comparable = True
            for a, b in zip(left_values, right_values):
                scale = max(abs(a), abs(b), 1e-12)
                if abs(a - b) / scale > self.numeric_tolerance:
                    return True, True

        if left_groups.keys() ^ right_groups.keys():
            comparable = False
        return False, comparable

    def _unit_value_conflict(self, left_text: str, right_text: str) -> bool:
        """Rule 2-1: unnamed number+unit values (e.g. '30초', '500시간') that neither answer contains.

        Tokens are grouped by unified unit. For a unit present in both answers, if each answer has a
        value the other lacks (within tolerance), the answers disagree. When one side's values are
        contained in the other's (extra detail only), the comparison continues with the later rules.
        """
        groups = {}
        for side, text in enumerate((left_text, right_text)):
            for token in extract_unit_tokens(text or ""):
                groups.setdefault(token.unit, ([], []))[side].append(token)
        tol = self.numeric_tolerance
        for left_tokens, right_tokens in groups.values():
            if not left_tokens or not right_tokens:
                continue
            left_extra = any(not any(covers(other, token, tol) for other in right_tokens) for token in left_tokens)
            right_extra = any(not any(covers(other, token, tol) for other in left_tokens) for token in right_tokens)
            if left_extra and right_extra:
                return True
        return False

    def agrees(self, left: GeneratedAnswer, right: GeneratedAnswer) -> bool:
        left_facts = self.extractor.extract(left.text)
        right_facts = self.extractor.extract(right.text)

        # Rule 1: refusal notices agree only with refusal notices.
        if left_facts.cannot_answer or right_facts.cannot_answer:
            return left_facts.cannot_answer and right_facts.cannot_answer

        # Rule 2: a conflicting value for the same measurement is a hard disagreement.
        numeric_conflict, numeric_comparable = self._numeric_comparison(left_facts, right_facts)
        if numeric_conflict:
            return False
        has_comparable_fact = numeric_comparable

        # Rule 2-1: number+unit values without a measurement name must not conflict either.
        if self._unit_value_conflict(left.text, right.text):
            return False

        # Rule 3: if both answers identify equipment, their official-name sets must match.
        left_equipment = set(left_facts.equipment_names)
        right_equipment = set(right_facts.equipment_names)
        if left_equipment and right_equipment:
            if left_equipment != right_equipment:
                return False
            has_comparable_fact = True

        # Rule 4: compare the order of procedure verbs by LCS / longer sequence.
        left_steps = left_facts.procedure_verbs
        right_steps = right_facts.procedure_verbs
        if len(left_steps) >= 2 and len(right_steps) >= 2:
            order_similarity = self._lcs_length(left_steps, right_steps) / max(
                len(left_steps), len(right_steps)
            )
            if order_similarity < self.step_order_min:
                return False
            has_comparable_fact = True

        # Rule 5: a one-sided measured target always needs semantic confirmation,
        # even when other facts (for example, equipment) happen to match.
        one_sided_measurement = (
            set(left_facts.measurement_targets) != set(right_facts.measurement_targets)
        )
        if one_sided_measurement or not has_comparable_fact:
            return self._semantic_agreement(left.text, right.text)
        return True

    def find_majority(self, answers: Sequence[GeneratedAnswer]) -> MajorityResult:
        """Find the largest clique: every answer in a passing group agrees with every other."""
        if not answers:
            raise ValueError("at least one answered model is required")
        if len(answers) > 5:
            raise ValueError("at most five answered models are supported by the ensemble design")

        size = len(answers)
        needed = size // 2 + 1
        agreement = [
            [i == j or self.agrees(answers[i], answers[j]) for j in range(size)]
            for i in range(size)
        ]
        best_group = (0,)
        for group_size in range(size, 0, -1):
            found = None
            for group in combinations(range(size), group_size):
                if all(agreement[i][j] for i, j in combinations(group, 2)):
                    found = group
                    break
            if found is not None:
                best_group = found
                break

        representative_index = 0 if 0 in best_group else best_group[0]
        return MajorityResult(
            passed=len(best_group) >= needed,
            size=len(best_group),
            representative=answers[representative_index],
        )
