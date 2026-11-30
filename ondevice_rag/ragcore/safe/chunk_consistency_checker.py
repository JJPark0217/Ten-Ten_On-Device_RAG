"""Check equipment identity and cross-document numerical consistency in SAFE mode.

A real interval is established by an explicit separator in the source text
or by a spoken range ('100 kPa 이상 150 kPa 이하', ISS-193), not by
consecutive values (or the word ``범위``). NumericFact.range_id links
exactly the two endpoints extracted from that expression.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from ..domain.enums import AbstainReason
from ..domain.objects import ConsistencyReport, ConflictingValue, ValueConflict
from .numeric_fact_extractor import _LOCATION_GROUPS, NumericFactExtractor


@dataclass(frozen=True)
class _Measurement:
    kind: str  # scalar, interval, or incomplete (a broken explicit interval)
    lower: float
    upper: float
    lower_source: ConflictingValue
    upper_source: ConflictingValue


def _rated_or_operating(context: str):
    """('rated' | 'operating', location) for a scalar's context, or None for other states."""
    parts = context.split("/")
    location = parts[0] if parts[0] in _LOCATION_GROUPS else ""
    rest = parts[1:] if location else parts
    if rest == ["정격값"]:
        return "rated", location
    if rest in ([], ["운전값"]) and (rest or location):
        return "operating", location
    return None


def _bundle(context: str):
    """Split a fact context into (kind, location): kind is 'allowed', 'upper', 'lower' or 'operating'.

    A single 상한/하한 value is an upper/lower limit; an interval of them is not.
    Other states (경보값, 차단값, 설정값 ...) are thresholds, not limits, so they
    return None and take no part in the containment check.
    """
    parts = context.split("/")
    location = parts[0] if parts[0] in _LOCATION_GROUPS else ""
    rest = parts[1:] if location else parts
    if rest in (["상한"], ["하한"]):
        return ("upper" if rest == ["상한"] else "lower"), location
    if rest and rest[-1] == "범위" and len(rest) > 1:
        rest = rest[:-1]  # an interval; a bare '범위' (허용 오차 ...) is neither
    if rest == ["허용값"]:
        return "allowed", location
    if rest == ["운전값"] or (location and not rest):
        return "operating", location
    return None


class ChunkConsistencyChecker:
    def __init__(self, numeric_extractor=None, tolerance: float = 0.01):
        self.numeric_extractor = numeric_extractor or NumericFactExtractor()
        self.tolerance = tolerance

    def _close(self, a: float, b: float) -> bool:
        return abs(a - b) <= self.tolerance * max(abs(a), abs(b), 1e-12)

    def _matches(self, left: ConflictingValue, right: ConflictingValue) -> bool:
        return self._close(left.value, right.value)

    def _equivalent(self, left: _Measurement, right: _Measurement, allowed: bool = False) -> bool:
        if allowed and {left.kind, right.kind} == {"scalar", "interval"}:
            point, span = (left, right) if left.kind == "scalar" else (right, left)
            return self._close(point.lower, span.upper)
        if left.kind == right.kind:
            return self._close(left.lower, right.lower) and self._close(left.upper, right.upper)
        # An independently stated operating point inside a documented range
        # is compatible with that interval; a point outside it is not.
        if left.kind == "scalar" and right.kind == "interval":
            return ((left.lower >= right.lower or self._close(left.lower, right.lower))
                    and (left.lower <= right.upper or self._close(left.lower, right.upper)))
        if left.kind == "interval" and right.kind == "scalar":
            return self._equivalent(right, left)
        return False

    def _conflicting_values(self, left: _Measurement, right: _Measurement,
                            allowed: bool = False):
        """Report the changed boundary rather than two identical lower bounds."""
        if allowed and {left.kind, right.kind} == {"scalar", "interval"}:
            # A single allowed value is an upper limit: compare it with the
            # interval's upper end, not with its farthest endpoint.
            if left.kind == "interval":
                return left.upper_source, right.lower_source
            return left.lower_source, right.upper_source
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

    def _inside(self, value: _Measurement, limit: _Measurement) -> bool:
        """Is the operating value/range within the allowed limit of another document?

        An allowed interval bounds both ends; a single allowed value is read as
        an upper limit (the value above which operation is not allowed).
        """
        above_lower = limit.kind == "scalar" or (
            value.lower >= limit.lower or self._close(value.lower, limit.lower))
        below_upper = value.upper <= limit.upper or self._close(value.upper, limit.upper)
        return above_lower and below_upper

    @staticmethod
    def _overshoot(value: _Measurement, limit: _Measurement):
        """(amount, limit endpoint, operating endpoint) of the larger breach."""
        over = value.upper - limit.upper
        under = (limit.lower - value.lower) if limit.kind != "scalar" else float("-inf")
        if over >= under:
            return over, limit.upper_source, value.upper_source
        return under, limit.lower_source, value.lower_source

    def _fits(self, group, value, limit):
        if group == "allowed":
            return self._inside(value, limit)
        if group == "upper":
            return value.upper <= limit.upper or self._close(value.upper, limit.upper)
        return value.lower >= limit.lower or self._close(value.lower, limit.lower)

    def _breach(self, group, value, limit):
        if group == "allowed":
            return self._overshoot(value, limit)
        if group == "upper":
            return value.upper - limit.upper, limit.upper_source, value.upper_source
        return limit.lower - value.lower, limit.lower_source, value.lower_source

    def _containment_conflicts(self, by_limit, already):
        conflicts = []
        for (term, _unit, _location), kinds in by_limit.items():
            if term in already:
                continue
            found = None
            for op_doc, operating in kinds["operating"].items():
                for group in ("allowed", "upper", "lower"):
                    for limit_doc, limits in kinds[group].items():
                        if op_doc == limit_doc:
                            continue
                        value = next((v for v in operating
                                      if not any(self._fits(group, v, a) for a in limits)), None)
                        if value is None:
                            continue
                        limit = min(limits, key=lambda a: self._breach(group, value, a)[0])
                        _amount, bound, outside = self._breach(group, value, limit)
                        found = ValueConflict(term, (bound, outside))
                        break
                    if found:
                        break
                if found:
                    break
            if found:
                conflicts.append(found)
                already = already | {term}
        return conflicts

    def _rated_against_bare(self, rated_vs_bare, already):
        """A rated value is compared with another document's value only when that is all each has.

        '정격 전류 5 A' vs '운전 전류 4 A' is normal (rated and operating differ). But one version
        may write the rated value without '정격': '정격 전류 5 A' vs '전류 6 A' must not pass silently.
        So a document whose only values for the measurement are rated ones meets a document whose
        only values are unqualified ones ('전류 6 A', no '운전'), and they are compared as one set.
        """
        conflicts = []
        for (term, _unit, _location), documents in rated_vs_bare.items():
            if term in already:
                continue
            rated_only = [e["rated"] for e in documents.values() if e["rated"] and not e["operating"]]
            bare_only = [e["operating"] for e in documents.values()
                         if e["operating"] and e["bare"] and not e["rated"]]
            found = None
            for rated in rated_only:
                for bare in bare_only:
                    left = next((v for v in rated if not any(self._matches(v, w) for w in bare)), None)
                    right = next((v for v in bare if not any(self._matches(v, w) for w in rated)), None)
                    if left is not None and right is not None:
                        found = ValueConflict(term, (left, right))
                        break
                if found:
                    break
            if found:
                conflicts.append(found)
                already = already | {term}
        return conflicts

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
        # (term, unit, location) -> kind -> doc_id -> measurements, for the
        # allowed-limit containment check below.
        by_limit = defaultdict(lambda: {"allowed": defaultdict(list),
                                        "upper": defaultdict(list),
                                        "lower": defaultdict(list),
                                        "operating": defaultdict(list)})
        # (term, unit, location) -> doc_id -> {'rated': [...], 'operating': [...], 'bare': bool}
        # for a rated value in one document against an unqualified value in another (ISS-228 A-1).
        rated_vs_bare = defaultdict(lambda: defaultdict(lambda: {"rated": [], "operating": [], "bare": True}))
        terms = (tuple(meta.measured_terms) if meta.measured_terms else
             self.numeric_extractor.discover_evidence_terms(hit.text for hit in hits))
        for hit in hits:
            facts = self.numeric_extractor.extract_facts(hit.text, terms)
            range_groups = defaultdict(list)
            for idx, fact in enumerate(facts):
                if fact.range_id is not None:
                    range_groups[fact.range_id].append(idx)
            consumed = set()
            for idx, fact in enumerate(facts):
                if idx in consumed:
                    continue
                # Only a real interval drops its '/범위' mark, so '허용값/범위' meets
                # a single 허용값, while a single value never merges into a location
                # bundle. Allowed limits (허용값) are never compared with operating
                # values: the allowed range normally contains the operating range.
                context = (fact.context.removesuffix("/범위")
                           if fact.range_id is not None else fact.context)
                # An operating value with an explicit measurement location is
                # equivalent to its range of operating values at that location.
                if context.endswith("/운전값"):
                    context = context.removesuffix("/운전값")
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
                kind = _rated_or_operating(fact.context) if fact.range_id is None else None
                if kind is not None:
                    entry = rated_vs_bare[(fact.term, fact.unit, kind[1])][hit.doc_id]
                    entry[kind[0]].append(source)
                    if kind[0] == "operating" and not getattr(fact, "bare", False):
                        entry["bare"] = False
                bundle = _bundle(fact.context)
                if bundle is not None and measurement.kind != "incomplete":
                    by_limit[(fact.term, fact.unit, bundle[1])][bundle[0]][hit.doc_id].append(
                        measurement)
                consumed.add(idx)

        conflicts = []
        for (term, _unit, _context), documents in by_term.items():
            groups = list(documents.values())
            allowed_ctx = _context.split("/")[-1] == "허용값"
            for index, first in enumerate(groups):
                for second in groups[index + 1:]:
                    if not first or not second:
                        continue
                    left_only = next((v for v in first if not any(
                        self._equivalent(v, w, allowed_ctx) for w in second)), None)
                    right_only = next((v for v in second if not any(
                        self._equivalent(v, w, allowed_ctx) for w in first)), None)
                    # Preserve legacy scalar-subset allowance; interval sets
                    # require equality. A shared bound alone does not qualify.
                    strict = any(v.kind != "scalar" for v in (*first, *second))
                    mismatch = ((left_only is not None or right_only is not None)
                                if strict else
                                (left_only is not None and right_only is not None))
                    if mismatch:
                        left = left_only or first[0]
                        right = right_only or second[0]
                        conflicts.append(ValueConflict(term, self._conflicting_values(left, right, allowed_ctx)))
                        break
                else:
                    continue
                break
        conflicts.extend(self._containment_conflicts(by_limit, {c.term for c in conflicts}))
        conflicts.extend(self._rated_against_bare(rated_vs_bare, {c.term for c in conflicts}))
        if conflicts:
            return ConsistencyReport(False, AbstainReason.VALUE_CONFLICT, conflicts=tuple(conflicts))
        return ConsistencyReport(True)
