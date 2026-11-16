"""Check equipment names and conflicting measurements in SAFE mode."""
from __future__ import annotations
from collections import defaultdict
from ..domain.enums import AbstainReason
from ..domain.objects import ConsistencyReport, ConflictingValue, ValueConflict
from .numeric_fact_extractor import NumericFactExtractor


class ChunkConsistencyChecker:
    def __init__(self, numeric_extractor=None, tolerance: float = 0.01):
        self.numeric_extractor = numeric_extractor or NumericFactExtractor()
        self.tolerance = tolerance

    def _matches(self, left: ConflictingValue, right: ConflictingValue) -> bool:
        return abs(left.value - right.value) <= self.tolerance * max(
            abs(left.value), abs(right.value), 1e-12)

    def check(self, hits, meta) -> ConsistencyReport:
        hits = tuple(hits)
        equipment = tuple(sorted({hit.equipment for hit in hits if hit.equipment and hit.equipment != "공통"}))
        if meta.equipment:
            valid = all(hit.equipment in (meta.equipment, "공통") for hit in hits)
        else:
            valid = len(equipment) <= 1
        if not valid:
            return ConsistencyReport(False, AbstainReason.EQUIPMENT_AMBIGUOUS, equipment)

        # A SAFE question can name only an alarm/code and omit "pressure" or
        # "temperature" entirely. In that case inspect *known measurement
        # labels found in the retrieved evidence*, not an empty query filter.
        # Explicit measurement questions stay narrowly scoped so an unrelated
        # measurement mentioned in a retrieved manual does not block an answer.
        measured_terms = (tuple(meta.measured_terms) if meta.measured_terms else
                          self.numeric_extractor.discover_evidence_terms(hit.text for hit in hits))

        # Group by measurement, normalized unit and semantic qualifier, then
        # accumulate each (document name, version)'s *set* of values. Multiple
        # chunks of one document are one collection; they cannot self-conflict.
        by_term = defaultdict(lambda: defaultdict(list))
        for hit in hits:
            for fact in self.numeric_extractor.extract_facts(hit.text, measured_terms):
                document = (hit.doc_name, hit.version)
                by_term[(fact.term, fact.unit, fact.context)][document].append(ConflictingValue(
                    hit.doc_name, hit.version, fact.value, fact.unit, hit.chunk_id))

        conflicts = []
        for (term, _unit, _context), documents in by_term.items():
            document_values = list(documents.values())
            for index, first in enumerate(document_values):
                for second in document_values[index + 1:]:
                    # Partial inclusion is not a conflict: e.g. {100, 150}
                    # in one manual and {100} in another. Only mutually
                    # unmatched values represent contradictory collections.
                    left_only = next((item for item in first
                                      if not any(self._matches(item, other) for other in second)), None)
                    right_only = next((item for item in second
                                       if not any(self._matches(item, other) for other in first)), None)
                    if left_only is not None and right_only is not None:
                        conflicts.append(ValueConflict(term, (left_only, right_only)))
                        break
                else:
                    continue
                break
        if conflicts:
            return ConsistencyReport(False, AbstainReason.VALUE_CONFLICT, conflicts=tuple(conflicts))
        return ConsistencyReport(True)
