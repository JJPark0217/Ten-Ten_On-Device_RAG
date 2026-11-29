"""Strict interval regressions; scalar set semantics stay backward compatible."""
import pytest
from ondevice_rag.ragcore.domain.enums import AbstainReason
from ondevice_rag.ragcore.domain.objects import QueryMeta
from ondevice_rag.ragcore.safe.chunk_consistency_checker import ChunkConsistencyChecker
from .test_haoqian_hardening import _chunk

@pytest.mark.parametrize('left,right,conflict', [
    ('운전 압력 100~150 kPa', '운전 압력 100~150 kPa', False),
    ('운전 압력 100~150 kPa', '운전 압력 100~200 kPa', True),
    ('운전 압력 100~150 kPa', '운전 압력 100~160 kPa, 운전 압력 120~150 kPa', True),
    ('운전 압력 100~150 kPa', '운전 압력 100 kPa', False),
    ('운전 압력 100~150 kPa', '운전 압력 120~140 kPa', True),
    ('운전 압력 100~150 kPa', '경보 압력 100~200 kPa', False),
    ('압력 10 kPa; 압력 20 kPa', '압력 10 kPa', False),
])
def test_interval_comparison(left, right, conflict):
    result = ChunkConsistencyChecker().check(
        (_chunk(1, 'A', left), _chunk(2, 'B', right)),
        QueryMeta(measured_terms=('압력',)),
    )
    assert (result.reason is AbstainReason.VALUE_CONFLICT) is conflict
