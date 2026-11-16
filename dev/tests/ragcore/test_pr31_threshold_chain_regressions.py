"""Additional PR31 SAFE regressions: post-value states and chained sentences.

Synthetic Korean manual-style data. The negative cases deliberately keep the
inheritance narrow; they must not be mistaken for verified production manuals.
"""
from __future__ import annotations

import pytest

from ondevice_rag.ragcore.analysis.rule_loader import default_rules_path, load_rules
from ondevice_rag.ragcore.domain.enums import AbstainReason
from ondevice_rag.ragcore.domain.objects import QueryMeta
from ondevice_rag.ragcore.safe.chunk_consistency_checker import ChunkConsistencyChecker
from ondevice_rag.ragcore.safe.numeric_fact_extractor import NumericFactExtractor
from .test_haoqian_hardening import _chunk


@pytest.mark.parametrize('sentence,context', [
    ('압력 150 kPa에서 경보', '경보값'),
    ('압력 150 kPa에서 경고', '경보값'),
    ('압력 150 kPa에 도달하면 알람', '경보값'),
    ('압력 150 kPa가 되면 경보', '경보값'),
    ('압력 150 kPa를 넘으면 경보', '경보값'),
    ('압력 150 kPa 초과 시 경보', '경보값'),
    ('압력 150 kPa 이상이면 경보', '경보값'),
    ('압력 200 kPa를 넘으면 정지', '차단값'),
    ('압력 200 kPa에서 정지', '차단값'),
    ('압력 200 kPa에 도달하면 정지', '차단값'),
    ('정지 압력 200 kPa', '차단값'),
    ('압력 200 kPa 정지 기준', '차단값'),
    ('압력 200 kPa를 넘으면 차단', '차단값'),
    ('운전 압력 100 kPa', '운전값'),
    ('정상 압력 100 kPa', '운전값'),
])
def test_explicit_measurement_with_state_patterns(sentence, context):
    facts = NumericFactExtractor().extract_facts(sentence, ('압력',))
    assert [(f.value, f.context) for f in facts] == [(float(200 if '200' in sentence else 150 if '150' in sentence else 100), context)]


@pytest.mark.parametrize('text,expected', [
    ('압력 100 kPa. 150 kPa에서 경보', [(100, '운전값'), (150, '경보값')]),
    ('압력 100 kPa. 150 kPa에 도달하면 경보', [(100, '운전값'), (150, '경보값')]),
    ('압력 100 kPa. 150 kPa가 되면 알람', [(100, '운전값'), (150, '경보값')]),
    ('압력 100 kPa. 150 kPa 초과 시 경보', [(100, '운전값'), (150, '경보값')]),
    ('압력 100 kPa. 150 kPa에서 경보. 200 kPa를 넘으면 정지',
     [(100, '운전값'), (150, '경보값'), (200, '차단값')]),
    ('압력 100 kPa. 150 kPa에서 경보. 200 kPa에서 정지',
     [(100, '운전값'), (150, '경보값'), (200, '차단값')]),
    ('압력 100 kPa. 150 kPa를 넘으면 경보. 200 kPa 이상이면 정지',
     [(100, '운전값'), (150, '경보값'), (200, '차단값')]),
    ('압력 100 kPa. 150 kPa에서 경보. 200 kPa에서 차단. 250 kPa에서 정지',
     [(100, '운전값'), (150, '경보값'), (200, '차단값'), (250, '차단값')]),
    # All following cases must retain a hard boundary or eliminate ambiguity.
    ('압력 100 kPa. 150 kPa는 전혀 다른 문장. 200 kPa에서 정지', [(100, '운전값')]),
    ('압력 100 kPa. 설명만 기록한다. 200 kPa에서 정지', [(100, '운전값')]),
    ('압력 100 kPa; 150 kPa에서 경보. 200 kPa에서 정지', [(100, '운전값')]),
    ('압력 100 kPa\n150 kPa에서 경보. 200 kPa에서 정지', [(100, '운전값')]),
    ('압력 100 kPa. 온도 30°C. 150 kPa에서 경보', [(100, '운전값')]),
    ('압력 100 kPa. 150 kPa에서 경보. 온도 30°C. 200 kPa에서 정지',
     [(100, '운전값'), (150, '경보값')]),
    ('압력 100 kPa, 온도 30°C. 150 kPa에서 경보', [(100, '운전값')]),
    ('압력 100 kPa. 150 kPa는 참고 수치', [(100, '운전값')]),
    ('압력 100 kPa. 150 kPa에서 누적', [(100, '운전값')]),
    ('압력 100 kPa. 30°C에서 정지', [(100, '운전값')]),
    ('압력 100 kPa. 150 kPa에서 경보. 30°C에서 정지',
     [(100, '운전값'), (150, '경보값')]),
])
def test_explicit_condition_chain_and_hard_stops(text, expected):
    facts = NumericFactExtractor().extract_facts(text, ('압력',))
    assert [(f.value, f.context) for f in facts] == expected


@pytest.mark.parametrize('a_text,b_text,conflict', [
    ('압력 100 kPa. 150 kPa에서 경보', '압력 100 kPa. 160 kPa에서 경보', True),
    ('압력 100 kPa. 150 kPa에서 경보', '압력 100 kPa. 150 kPa에서 경보', False),
    ('압력 100 kPa. 150 kPa에서 경보. 200 kPa를 넘으면 정지',
     '압력 100 kPa. 150 kPa에서 경보. 250 kPa를 넘으면 정지', True),
    ('압력 100 kPa. 150 kPa에서 경보. 200 kPa를 넘으면 정지',
     '압력 100 kPa. 150 kPa에서 경보. 200 kPa를 넘으면 정지', False),
    ('운전 압력 100 kPa', '압력 150 kPa를 넘으면 정지', False),
    ('운전 압력 100 kPa', '압력 150 kPa에서 경보', False),
    ('압력 150 kPa에서 경보', '압력 160 kPa에서 경보', True),
    ('압력 200 kPa를 넘으면 정지', '압력 250 kPa를 넘으면 정지', True),
    ('압력 100 kPa. 150 kPa에서 경보. 200 kPa에서 정지',
     '압력 100 kPa. 160 kPa에서 경보. 200 kPa에서 정지', True),
])
def test_checker_evaluates_same_semantic_threshold_only(a_text, b_text, conflict):
    result = ChunkConsistencyChecker().check(
        (_chunk(1, 'A', a_text), _chunk(2, 'B', b_text)),
        QueryMeta(measured_terms=('압력',)),
    )
    assert (result.reason is AbstainReason.VALUE_CONFLICT) is conflict
    assert result.passed is (not conflict)


def test_rule_bundle_contains_stop_state_and_is_wired_to_extractor():
    groups = load_rules(default_rules_path())['numeric_qualifier_groups']
    assert '정지' in groups['차단값']
    extractor = NumericFactExtractor(qualifier_groups=groups)
    assert extractor.extract_facts('압력 200 kPa에서 정지', ('압력',))[0].context == '차단값'


def test_new_explicit_label_does_not_inherit_previous_term():
    extractor = NumericFactExtractor()
    facts = extractor.extract_facts(
        '압력 100 kPa. 150 kPa에서 경보. 온도 40°C. 60°C에서 정지',
        ('압력', '온도'),
    )
    assert [(f.term, f.value, f.context) for f in facts] == [
        ('압력', 100, '운전값'), ('압력', 150, '경보값'),
        ('온도', 40, '운전값'), ('온도', 60, '차단값'),
    ]
