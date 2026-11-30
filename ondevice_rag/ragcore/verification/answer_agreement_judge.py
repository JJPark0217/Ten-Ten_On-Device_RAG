"""Compare key answer facts and select the largest pairwise-consistent group."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import combinations
import math
import re
import unicodedata

from ondevice_rag.ragcore.domain.objects import GeneratedAnswer
from ondevice_rag.ragcore.verification.key_fact_extractor import KeyFactExtractor
from ondevice_rag.ragcore.verification.unit_value_tokens import covers, extract_unit_tokens

_CITATION = re.compile(r"\[\d+(?:\s*,\s*\d+)*\]")
_SPACE_BEFORE_PUNCT = re.compile(r" ([.,!?。！？])")

_MARKER_BOUNDARY = re.compile(r"[,，·;；:\n()\[\]/]|(?<!\d)\.|\.(?!\d)")
_MARKER_WORD = re.compile(r"[가-힣A-Za-z]+")
_MARKER_JOSA = tuple(sorted(
    "에서는|에서|으로|마다|까지|부터|은|는|이|가|을|를|의|에|로|와|과|도|만".split("|"), key=len, reverse=True))
_MARKER_STOPWORDS = frozenset(
    "약 매 뒤 후 이후 다음 정도 동안 각각 그리고 또는 및 경우 때 최소 적어도".split())


def unit_token_markers(text: str, tokens) -> tuple[frozenset[str], ...]:
    """Item markers for each unit token: content words between the previous token (or the start) and this one.

    Only the part after the last boundary symbol (comma, middle dot, semicolon, colon, newline, brackets, slash,
    sentence-ending period) is used. A trailing particle is removed once; words under two letters and stopwords
    are dropped. `text` must be NFC (token positions refer to it). A marker may be empty.
    """
    markers = []
    previous_end = 0
    for token in tokens:
        span = text[previous_end:token.start]
        previous_end = token.end
        boundaries = list(_MARKER_BOUNDARY.finditer(span))
        if boundaries:
            span = span[boundaries[-1].end():]
        words = set()
        for word in _MARKER_WORD.findall(span):
            if word in _MARKER_STOPWORDS:
                continue
            for josa in _MARKER_JOSA:
                if word.endswith(josa) and len(word) > len(josa):
                    word = word[: -len(josa)]
                    break
            if len(word) >= 2 and word not in _MARKER_STOPWORDS:
                words.add(word)
        markers.append(frozenset(words))
    return tuple(markers)


@dataclass(frozen=True)
class MajorityResult:
    passed: bool
    size: int
    representative: GeneratedAnswer


class AnswerAgreementJudge:
    """Implement the ordered key-fact rules in detailed design §4.9.

    Apart from one shortcut (the same non-empty sentence, ignoring citation markers and spacing, agrees), the
    answer sentences themselves are never compared. Embedding similarity is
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
        """Rule 2-1: unnamed number+unit values (e.g. '30초', '500시간') that the other answer lacks.

        Tokens are grouped by unified unit; only units present in both answers are compared. A leftover token is
        one that no token of the other answer covers (within tolerance). No leftover on either side: no conflict.
        Exactly one token per side: conflict. Otherwise a conflict needs a leftover pair whose item markers
        overlap or where either marker is empty; leftovers with distinct non-empty markers are details of
        different items and the comparison continues with the later rules. Texts must be NFC.
        """
        groups = {}
        for side, text in enumerate((left_text, right_text)):
            tokens = extract_unit_tokens(text or "")
            for token, marker in zip(tokens, unit_token_markers(text or "", tokens)):
                groups.setdefault(token.unit, ([], []))[side].append((token, marker))
        tol = self.numeric_tolerance
        for left_items, right_items in groups.values():
            if not left_items or not right_items:
                continue
            left_extra = [m for t, m in left_items if not any(covers(o, t, tol) for o, _ in right_items)]
            right_extra = [m for t, m in right_items if not any(covers(o, t, tol) for o, _ in left_items)]
            if not left_extra or not right_extra:
                continue
            if len(left_items) == 1 and len(right_items) == 1:
                return True
            if any(not lm or not rm or lm & rm for lm in left_extra for rm in right_extra):
                return True
        return False

    @staticmethod
    def _normalized_text(text: str) -> str:
        """NFC, citation markers ([1]·[1, 2]) removed, whitespace collapsed, no space before punctuation."""
        text = _CITATION.sub("", unicodedata.normalize("NFC", text))
        return _SPACE_BEFORE_PUNCT.sub(r"\1", " ".join(text.split()))

    @staticmethod
    def _has_facts(text: str, facts) -> bool:
        """Any fact the later rules can compare: a measurement, a number+unit value, equipment or a procedure."""
        return bool(facts.numeric_facts or facts.equipment_names or facts.procedure_verbs
                    or extract_unit_tokens(unicodedata.normalize("NFC", text)))

    def agrees(self, left: GeneratedAnswer, right: GeneratedAnswer) -> bool:
        # The same non-empty sentence (ignoring citation markers and spacing) always agrees, even without facts
        # or an embedder (post-verification judge, ISS-225 review).
        left_normalized = self._normalized_text(left.text)
        if left_normalized and left_normalized == self._normalized_text(right.text):
            return True

        left_facts = self.extractor.extract(left.text)
        right_facts = self.extractor.extract(right.text)

        # Rule 1: refusal notices agree only with refusal notices. Two refusals without any comparable fact
        # agree here (a polite tail such as '관리자에게 문의하세요' does not matter). A partial answer can also
        # carry the refusal phrase ('...은 220 V입니다. ...는 찾을 수 없습니다'); when either side has a value,
        # equipment or procedure, the pair goes through Rules 2-5 like ordinary answers, so conflicting values,
        # equipment or step order never agree here (ISS-222). Limit: partial answers without such facts
        # ('차단하세요. 나머지는 찾을 수 없습니다' / '차단하지 마세요. …') still agree.
        if left_facts.cannot_answer or right_facts.cannot_answer:
            if not (left_facts.cannot_answer and right_facts.cannot_answer):
                return False
            if not (self._has_facts(left.text, left_facts) or self._has_facts(right.text, right_facts)):
                return True

        # Rule 2: a conflicting value for the same measurement is a hard disagreement.
        numeric_conflict, numeric_comparable = self._numeric_comparison(left_facts, right_facts)
        if numeric_conflict:
            return False
        has_comparable_fact = numeric_comparable

        # Rule 2-1: number+unit values without a measurement name must not conflict either.
        if self._unit_value_conflict(unicodedata.normalize("NFC", left.text or ""),
                                     unicodedata.normalize("NFC", right.text or "")):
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
