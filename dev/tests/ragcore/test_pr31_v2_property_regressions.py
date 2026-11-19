"""Independent follow-up acceptance tests for explicit ranges and report accuracy."""
from __future__ import annotations

from dataclasses import replace
from random import Random

import pytest

from ondevice_rag.ragcore.domain.enums import AbstainReason
from ondevice_rag.ragcore.domain.objects import QueryMeta
from ondevice_rag.ragcore.safe.chunk_consistency_checker import ChunkConsistencyChecker
from ondevice_rag.ragcore.safe.numeric_fact_extractor import NumericFactExtractor
from .test_haoqian_hardening import _chunk


def report(a, b):
    return ChunkConsistencyChecker().check(
        [_chunk(1, "A", a), _chunk(2, "B", b)],
        QueryMeta(measured_terms=("압력",)),
    )


@pytest.mark.parametrize("left,right,conflict", [
    ("압력 범위 100 kPa", "압력 범위 100 kPa", False),
    ("압력 범위 100 kPa. 압력 범위 200 kPa", "압력 범위 100~200 kPa", False),
    ("운전 압력 100~150 kPa", "운전 압력 100 kPa", False),
    ("압력 범위 100~150 kPa", "압력 범위 1~1.5 bar", False),
    ("압력 범위 100 kPa ~ 150 kPa", "압력 범위 100~150 kPa", False),
    ("압력 범위 100~150 kPa", "압력 범위 100~160 kPa", True),
    ("압력 범위 100~150 kPa", "압력 범위 100~150 kPa. 압력 범위 120~180 kPa", True),
    ("압력 범위 100~150 kPa", "압력 범위 150~100 kPa", False),
    ("압력 100 kPa; 압력 200 kPa", "압력 100 kPa", False),
    ("압력 100 kPa", "압력 200 kPa", True),
    ("압력 100 kPa", "압력 101 kPa", False),
    ("압력 100 kPa", "압력 102 kPa", True),
])
def test_boundary_and_interval_semantics(left, right, conflict):
    assert (report(left, right).reason is AbstainReason.VALUE_CONFLICT) is conflict


def test_distinct_document_ids_must_not_collapse_with_duplicate_display_names():
    a = _chunk(1, 'same-name', '압력 100 kPa')
    b = _chunk(2, 'same-name', '압력 200 kPa')
    assert ChunkConsistencyChecker().check([a, b], QueryMeta(measured_terms=("압력",))).reason is AbstainReason.VALUE_CONFLICT


def test_repeat_chunks_from_one_document_are_not_mistaken_for_two_documents():
    a = _chunk(1, 'same-name', '압력 100 kPa')
    b = replace(_chunk(1, 'same-name', '압력 200 kPa'), chunk_id='1-00002')
    assert ChunkConsistencyChecker().check([a, b], QueryMeta(measured_terms=("압력",))).passed


def test_conflict_payload_describes_changed_upper_bound():
    result = report('압력 범위 100~150 kPa', '압력 범위 100~200 kPa')
    assert result.reason is AbstainReason.VALUE_CONFLICT
    assert [v.value for v in result.conflicts[0].values] == [150.0, 200.0]


def test_sentence_is_not_used_to_infer_continuous_range():
    facts = NumericFactExtractor().extract_facts('압력 범위 100 kPa. 압력 범위 200 kPa', ('압력',))
    assert [f.range_id for f in facts] == [None, None]
    facts = NumericFactExtractor().extract_facts('압력 범위 100~200 kPa', ('압력',))
    assert facts[0].range_id is not None and facts[0].range_id == facts[1].range_id


def test_fixed_seed_range_bound_mutations():
    rng = Random(20261116)
    for _ in range(400):
        low = rng.randint(1, 1500)
        high = low + rng.randint(10, 800)
        changed_high = high + rng.randint(30, 600)
        left = f'압력 범위 {low}~{high} kPa'
        assert report(left, left).passed
        right = f'압력 범위 {low}~{changed_high} kPa'
        result = report(left, right)
        assert result.reason is AbstainReason.VALUE_CONFLICT, (left, right)
        assert {v.value for v in result.conflicts[0].values} == {float(high), float(changed_high)}
