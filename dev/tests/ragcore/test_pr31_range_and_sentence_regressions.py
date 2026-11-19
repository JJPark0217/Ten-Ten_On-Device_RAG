"""PR #31 SAFE regressions: ranges with one unit and bounded sentence carry.

These test cases deliberately include negative controls to prevent a fix for a
false negative from becoming an unrelated-document false positive.
"""
from __future__ import annotations

import pytest

from ondevice_rag.ragcore.domain.enums import AbstainReason
from ondevice_rag.ragcore.domain.objects import QueryMeta
from ondevice_rag.ragcore.safe.chunk_consistency_checker import ChunkConsistencyChecker
from ondevice_rag.ragcore.safe.numeric_fact_extractor import NumericFactExtractor
from .test_haoqian_hardening import _chunk


@pytest.mark.parametrize('text,values,unit', [
    ('압력 범위 100~150 kPa', [100., 150.], 'kPa'),
    ('압력 범위 100 ～ 150 kPa', [100., 150.], 'kPa'),
    ('압력 범위 100∼150kPa', [100., 150.], 'kPa'),
    ('압력 범위 100–150 kPa', [100., 150.], 'kPa'),
    ('압력 범위 100-150 kPa', [100., 150.], 'kPa'),
    ('압력 범위 100 kPa ~ 150 kPa', [100., 150.], 'kPa'),
    ('압력 범위 1,200~1,500 kPa', [1200., 1500.], 'kPa'),
    ('압력 범위 14.5~21.8 psi', [14.5 * 6.894757293, 21.8 * 6.894757293], 'kPa'),
    ('온도 범위 -10~30°C', [-10., 30.], '°C'),
    ('전압 범위 220~240 V', [220., 240.], 'V'),
])
def test_single_trailing_unit_range_extracts_both_endpoints(text, values, unit):
    term = '온도' if '온도' in text else '전압' if '전압' in text else '압력'
    facts = NumericFactExtractor().extract_facts(text, (term,))
    assert len(facts) == 2, facts
    assert [f.value for f in facts] == pytest.approx(values)
    assert [f.unit for f in facts] == [unit, unit]
    assert [f.context for f in facts] == ['운전값/범위', '운전값/범위']


@pytest.mark.parametrize('a_text,b_text,conflict', [
    ('압력 범위 100~150 kPa', '압력 범위 120~150 kPa', True),
    ('압력 범위 100~150 kPa', '압력 범위 100~160 kPa', True),
    ('압력 범위 100~150 kPa', '압력 범위 100~150 kPa', False),
    ('압력 범위 100~150 kPa', '압력 범위 100 kPa ~ 150 kPa', False),
    ('압력 범위 100~150 kPa', '압력 범위 100 kPa', False),
    ('압력 범위 100~150 kPa', '압력 범위 100~160 kPa, 압력 범위 120~150 kPa', True),  # extra range is not equivalent
    ('압력 범위 100~150 kPa', '압력 범위 1~1.5 bar', False),
])
def test_range_comparison_matches_reviewer_set_rules(a_text, b_text, conflict):
    report = ChunkConsistencyChecker().check(
        (_chunk(1, 'A', a_text), _chunk(2, 'B', b_text)),
        QueryMeta(measured_terms=('압력',)),
    )
    assert (report.reason is AbstainReason.VALUE_CONFLICT) is conflict
    assert report.passed is (not conflict)


@pytest.mark.parametrize('text,expected', [
    ('압력 100 kPa 이상이면 정상. 150 kPa를 넘으면 경보',
     [(100., '운전값'), (150., '경보값')]),
    ('압력 100 kPa. 150 kPa를 넘으면 경보',
     [(100., '운전값'), (150., '경보값')]),
    ('압력 100 kPa. 150 kPa 초과 시 경보 발생',
     [(100., '운전값'), (150., '경보값')]),
    ('압력 100 kPa. 150 kPa 이상이면 차단',
     [(100., '운전값'), (150., '차단값')]),
    ('압력 100 kPa。150 kPa를 넘으면 경보',
     [(100., '운전값'), (150., '경보값')]),
    ('압력 100 kPa. 150 kPa는 전혀 다른 문장',
     [(100., '운전값')]),
    ('압력 100 kPa; 150 kPa를 넘으면 경보',
     [(100., '운전값')]),
    ('압력 100 kPa\n150 kPa를 넘으면 경보',
     [(100., '운전값')]),
    ('압력 100 kPa. 온도 30°C. 150 kPa를 넘으면 경보',
     [(100., '운전값')]),
    ('압력 100 kPa. 150 kPa를 넘으면 경보. 200 kPa를 넘으면 경보',
     [(100., '운전값'), (150., '경보값'), (200., '경보값')]),
    ('압력 100 kPa, 온도 30°C. 150 kPa를 넘으면 경보',
     [(100., '운전값')]),
])
def test_sentence_inheritance_requires_explicit_condition_on_each_sentence(text, expected):
    facts = NumericFactExtractor().extract_facts(text, ('압력',))
    assert [(f.value, f.context) for f in facts] == expected


@pytest.mark.parametrize('a_alarm,b_alarm,expected_conflict', [
    (150, 160, True),
    (150, 150, False),
    (150, 151, False),  # within 1% tolerance
    (150, 153, True),
])
def test_cross_sentence_threshold_conflict(a_alarm, b_alarm, expected_conflict):
    a = f'압력 100 kPa 이상이면 정상. {a_alarm} kPa를 넘으면 경보'
    b = f'압력 100 kPa 이상이면 정상. {b_alarm} kPa를 넘으면 경보'
    report = ChunkConsistencyChecker().check(
        (_chunk(1, 'A', a), _chunk(2, 'B', b)),
        QueryMeta(measured_terms=('압력',)),
    )
    assert (report.reason is AbstainReason.VALUE_CONFLICT) is expected_conflict


def test_same_range_and_other_measured_term_do_not_pollute_each_other():
    a = '압력 범위 100~150 kPa, 온도 범위 10~30°C'
    b = '압력 범위 100~150 kPa, 온도 범위 10~40°C'
    report = ChunkConsistencyChecker().check(
        (_chunk(1, 'A', a), _chunk(2, 'B', b)),
        QueryMeta(measured_terms=('압력', '온도')),
    )
    assert report.reason is AbstainReason.VALUE_CONFLICT
    assert [clash.term for clash in report.conflicts] == ['온도']


def test_cross_sentence_explicit_new_measurement_cancels_implicit_pressure():
    facts = NumericFactExtractor().extract_facts(
        '압력 100 kPa. 온도 30°C. 40°C를 넘으면 경보', ('압력', '온도'))
    assert [(f.term, f.value) for f in facts] == [('압력', 100), ('온도', 30), ('온도', 40)]
