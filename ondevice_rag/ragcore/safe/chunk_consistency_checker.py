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

    def check(self, hits, meta) -> ConsistencyReport:
        hits = tuple(hits)
        equipment = tuple(sorted({hit.equipment for hit in hits if hit.equipment and hit.equipment != "공통"}))
        if meta.equipment:
            valid = all(hit.equipment in (meta.equipment, "공통") for hit in hits)
        else:
            valid = len(equipment) <= 1
        if not valid:
            return ConsistencyReport(False, AbstainReason.EQUIPMENT_AMBIGUOUS, equipment)
        by_term = defaultdict(lambda: defaultdict(list))
        for hit in hits:
            for fact in self.numeric_extractor.extract_facts(hit.text, meta.measured_terms):
                key = (hit.doc_name, hit.version)
                by_term[(fact.term, fact.unit, fact.context)][key].append(ConflictingValue(
                    hit.doc_name, hit.version, fact.value, fact.unit, hit.chunk_id))
        conflicts = []
        for (term, _unit, _context), documents in by_term.items():
            document_values = list(documents.values())
            # Compare every value across different documents, not only the first.
            for index, first in enumerate(document_values):
                for second in document_values[index + 1:]:
                    pair = next(((left, right) for left in first for right in second
                                 if abs(left.value - right.value) > self.tolerance *
                                 max(abs(left.value), abs(right.value), 1e-12)), None)
                    if pair is not None:
                        conflicts.append(ValueConflict(term, pair))
                        break
                else:
                    continue
                break
        if conflicts:
            return ConsistencyReport(False, AbstainReason.VALUE_CONFLICT, conflicts=tuple(conflicts))
        return ConsistencyReport(True)
