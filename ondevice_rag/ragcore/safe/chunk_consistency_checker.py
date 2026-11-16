"""Check equipment identity and cross-document numerical consistency in SAFE mode.

A real interval is established by an explicit separator in the source text,
not by consecutive values (or the word ``범위``). NumericFact.range_id
links exactly the two endpoints extracted from that expression.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from ..domain.enums import AbstainReason
from ..domain.objects import ConsistencyReport, ConflictingValue, ValueConflict
from .numeric_fact_extractor import NumericFactExtractor


@dataclass(frozen=True)
class _Measurement:
    kind: str  # scalar, interval, or incomplete (a broken explicit interval)
    lower: float
    upper: float
    lower_source: ConflictingValue
    upper_source: ConflictingValue


class ChunkConsistencyChecker:
    def __init__(self, numeric_extractor=None, tolerance: float = 0.01):
        self.numeric_extractor = numeric_extractor or NumericFactExtractor()
        self.tolerance = tolerance

    def _close(self, a: float, b: float) -> bool:
        return abs(a - b) <= self.tolerance * max(abs(a), abs(b), 1e-12)

    def _matches(self, left: ConflictingValue, right: ConflictingValue) -> bool:
        return self._close(left.value, right.value)

    def _equivalent(self, left: _Measurement, right: _Measurement) -> bool:
        if left.kind != right.kind:
            return False
        return self._close(left.lower, right.lower) and self._close(left.upper, right.upper)

    def _conflicting_values(self, left: _Measurement, right: _Measurement):
        """Report the changed boundary rather than two identical lower bounds."""
        if left.kind == right.kind == "interval":
            if not self._close(left.lower, right.lower):
                return left.lower_source, right.lower_source
            if not self._close(left.upper, right.upper):
                return left.upper_source, right.upper_source
        if left.kind == "interval":
            # Compare the endpoint farthest from the other scalar/interval.
            source = max((left.lower_source, left.upper_source),
                         key=lambda v: abs(v.value - right.lower))
            return source, right.lower_source
        if right.kind == "interval":
            source = max((right.lower_source, right.upper_source),
                         key=lambda v: abs(v.value - left.lower))
            return left.lower_source, source
        return left.lower_source, right.lower_source

    def check(self, hits, meta) -> ConsistencyReport:
        hits = tuple(hits)
        equipment = tuple(sorted({h.equipment for h in hits if h.equipment and h.equipment != "공통"}))
        if meta.equipment:
            valid = all(h.equipment in (meta.equipment, "공통") for h in hits)
        else:
            valid = len(equipment) <= 1
        if not valid:
            return ConsistencyReport(False, AbstainReason.EQUIPMENT_AMBIGUOUS, equipment)

        # A document's stable ID, not its display name, identifies its content.
        # Chunks belonging to the same document are gathered into one set.
        by_term = defaultdict(lambda: defaultdict(list))
        for hit in hits:
            facts = self.numeric_extractor.extract_facts(hit.text, meta.measured_terms or self.numeric_extractor.known_terms)
            range_groups = defaultdict(list)
            for idx, fact in enumerate(facts):
                if fact.range_id is not None:
                    range_groups[fact.range_id].append(idx)
            consumed = set()
            for idx, fact in enumerate(facts):
                if idx in consumed:
                    continue
                context = fact.context.removesuffix("/범위")
                key = (fact.term, fact.unit, context)
                source = ConflictingValue(hit.doc_name, hit.version, fact.value,
                                          fact.unit, hit.chunk_id)
                indices = range_groups.get(fact.range_id, []) if fact.range_id is not None else []
                if len(indices) == 2 and indices[0] == idx:
                    other_idx = indices[1]
                    other = facts[other_idx]
                    if (fact.term == other.term and fact.unit == other.unit and
                            fact.context == other.context):
                        second = ConflictingValue(hit.doc_name, hit.version,
                                                  other.value, other.unit, hit.chunk_id)
                        low, high = sorted((source, second), key=lambda v: v.value)
                        measurement = _Measurement("interval", low.value, high.value, low, high)
                        consumed.add(other_idx)
                    else:
                        measurement = _Measurement("incomplete", fact.value, fact.value, source, source)
                elif fact.range_id is not None:
                    # An explicit range with only one valid endpoint is not a
                    # legitimate scalar; never match it to a complete interval.
                    measurement = _Measurement("incomplete", fact.value, fact.value, source, source)
                else:
                    measurement = _Measurement("scalar", fact.value, fact.value, source, source)
                by_term[key][hit.doc_id].append(measurement)
                consumed.add(idx)

        conflicts = []
        for (term, _unit, _context), documents in by_term.items():
            groups = list(documents.values())
            for index, first in enumerate(groups):
                for second in groups[index + 1:]:
                    if not first or not second:
                        continue
                    left_only = next((v for v in first if not any(
                        self._equivalent(v, w) for w in second)), None)
                    right_only = next((v for v in second if not any(
                        self._equivalent(v, w) for w in first)), None)
                    # Preserve legacy scalar-subset allowance; interval sets
                    # require equality. A shared bound alone does not qualify.
                    strict = any(v.kind != "scalar" for v in (*first, *second))
                    mismatch = ((left_only is not None or right_only is not None)
                                if strict else
                                (left_only is not None and right_only is not None))
                    if mismatch:
                        left = left_only or first[0]
                        right = right_only or second[0]
                        conflicts.append(ValueConflict(term, self._conflicting_values(left, right)))
                        break
                else:
                    continue
                break
        if conflicts:
            return ConsistencyReport(False, AbstainReason.VALUE_CONFLICT, conflicts=tuple(conflicts))
        return ConsistencyReport(True)
