"""SAFE evidence-term discovery (ISS-153, post-review regression).

Synthetic Korean industrial-manual examples, not validation against a real manual.
The entire query pipeline is exercised for the omitted-measurement failure.
"""
from __future__ import annotations

import json

import pytest

from ondevice_rag.ragcore.analysis.rule_loader import default_rules_path, load_rules
from ondevice_rag.ragcore.domain.enums import AbstainReason, QueryStatus
from ondevice_rag.ragcore.domain.objects import QueryMeta, SearchScope
from ondevice_rag.ragcore.pipeline.query_log_writer import QueryLogWriter
from ondevice_rag.ragcore.pipeline.query_pipeline import QueryPipeline
from ondevice_rag.ragcore.safe.chunk_consistency_checker import ChunkConsistencyChecker
from ondevice_rag.ragcore.safe.numeric_fact_extractor import NumericFactExtractor
from .test_haoqian_hardening import _chunk, FakeEmbedder, FakeEngine, FakeStore


def _report(a_text, b_text, *, measured_terms=()):
    return ChunkConsistencyChecker().check(
        (_chunk(1, '설명서 A', a_text), _chunk(2, '설명서 B', b_text)),
        QueryMeta(measured_terms=measured_terms),
    )


@pytest.mark.parametrize('a_text,b_text,expected_term', [
    ('AL05 경보 압력 150 kPa', 'AL05 경보 압력 160 kPa', '압력'),
    ('AL05 압력 100 kPa. 150 kPa에서 경보',
     'AL05 압력 100 kPa. 160 kPa에서 경보', '압력'),
    ('PT100 정상 온도 30°C', 'PT100 정상 온도 40°C', '온도'),
    ('RS485 운전 전압 220 V', 'RS485 정상 전압 240 V', '전압'),
    ('MEP-803A 경보 압력 150 kPa, 정상 온도 30°C',
     'MEP-803A 경보 압력 160 kPa, 정상 온도 30°C', '압력'),
])
def test_omitted_query_measurement_detects_real_evidence_conflict(a_text, b_text, expected_term):
    report = _report(a_text, b_text)
    assert not report.passed
    assert report.reason is AbstainReason.VALUE_CONFLICT
    assert expected_term in {conflict.term for conflict in report.conflicts}


@pytest.mark.parametrize('a_text,b_text', [
    ('AL05 경보 압력 150 kPa', 'AL05 경보 압력 150 kPa'),
    ('AL05 정상 압력 100 kPa', 'AL05 경보 압력 150 kPa'),
    ('AL05 압력 100 kPa', 'AL05 온도 30°C'),
    ('AL05 경보 압력 150 kPa, 운전 온도 30°C',
     'AL05 경보 압력 150 kPa, 운전 온도 30°C'),
    ('AL05 허용 압력 범위 100~150 kPa',
     'AL05 허용 압력 범위 100~150 kPa'),
    ('AL05 정상 압력 100 kPa, 경보 압력 150 kPa',
     'AL05 정상 압력 100 kPa'),
    ('AL05 압력 100 kPa. 150 kPa에서 경보',
     'AL05 압력 100 kPa. 150 kPa에서 경보'),
])
def test_omitted_query_measurement_avoids_unrelated_or_same_group_false_conflict(a_text, b_text):
    assert _report(a_text, b_text).passed


def test_explicit_pressure_question_does_not_block_on_unrelated_temperature_values():
    a = 'AL05 압력 100 kPa, 온도 30°C'
    b = 'AL05 압력 100 kPa, 온도 60°C'
    # A precise pressure question should still restrict checking to pressure.
    assert _report(a, b, measured_terms=('압력',)).passed
    # A broad alarm question must check both measurements found in its evidence.
    report = _report(a, b)
    assert not report.passed
    assert report.conflicts[0].term == '온도'


def test_same_document_versions_and_common_measurements_remain_safe():
    a = _chunk(1, '설명서 A', '압력 100 kPa', 'MEP-803A')
    from dataclasses import replace
    b = replace(a, chunk_id='1-00002', text='압력 120 kPa')
    assert ChunkConsistencyChecker().check((a, b), QueryMeta()).passed


def test_equipment_ambiguity_still_precedes_evidence_numeric_comparison():
    a = _chunk(1, 'A', '경보 압력 150 kPa', 'MEP-803A')
    b = _chunk(2, 'B', '경보 압력 160 kPa', 'PUMP-01')
    report = ChunkConsistencyChecker().check((a, b), QueryMeta())
    assert report.reason is AbstainReason.EQUIPMENT_AMBIGUOUS


def test_evidence_term_fallback_respects_configured_rule_dictionary():
    extractor = NumericFactExtractor(known_terms=('압력',))
    checker = ChunkConsistencyChecker(numeric_extractor=extractor)
    a = _chunk(1, 'A', '온도 30°C, 압력 150 kPa')
    b = _chunk(2, 'B', '온도 60°C, 압력 150 kPa')
    # Rule bundle decides what can be interpreted as a measurement.
    assert checker.check((a, b), QueryMeta()).passed
    assert '압력' in load_rules(default_rules_path())['measured_terms']


def _pipeline(question, first, second, tmp_path):
    class TwoStageStore(FakeStore):
        def search_similar(self, vector, k, where, collection=None):
            self.calls.append((k, where, collection))
            return list(first if len(self.calls) == 1 else second)

    hits = tuple((*first, *second))
    ids = frozenset(item.doc_id for item in hits)
    store = TwoStageStore(hits)
    scope = SearchScope(1, ids, ids, 'manual_chunks', 1,
                        doc_versions={doc_id: '2' for doc_id in ids})
    pipeline = QueryPipeline(embedder=FakeEmbedder(), vector_store=store,
                             engine=FakeEngine(), log_writer=QueryLogWriter(tmp_path))
    result = pipeline.run(question, scope)
    record = json.loads(next((tmp_path / 'logs').glob('query-*.jsonl')).read_text(encoding='utf-8'))
    return result, record, store


def test_full_safe_pipeline_unknown_alarm_without_pressure_must_abstain(tmp_path):
    a = _chunk(1, 'A', 'AL05 경보 압력 150 kPa')
    b = _chunk(2, 'B', 'AL05 경보 압력 160 kPa')
    question = 'AL05 화재 경보 시 조치는?'
    result, record, store = _pipeline(question, (a, b), (a, b), tmp_path)
    assert result.status is QueryStatus.ABSTAINED
    assert result.abstain.reason is AbstainReason.VALUE_CONFLICT
    assert {value.value for value in result.abstain.conflicts[0].values} == {150, 160}
    assert record['meta']['measured_terms'] == []
    assert record['mode']['decided_mode'] == 'SAFE'
    assert len(store.calls) == 2


def test_full_safe_pipeline_same_alarm_value_can_answer(tmp_path):
    a = _chunk(1, 'A', 'AL05 경보 압력 150 kPa')
    b = _chunk(2, 'B', 'AL05 경보 압력 150 kPa')
    result, record, _ = _pipeline('AL05 화재 경보 시 조치는?', (a, b), (a, b), tmp_path)
    assert result.status is QueryStatus.ANSWERED
    assert record['meta']['measured_terms'] == []
    assert record['mode']['decided_mode'] == 'SAFE'


def test_full_safe_pipeline_different_measurements_do_not_falsely_conflict(tmp_path):
    a = _chunk(1, 'A', 'AL05 운전 압력 100 kPa')
    b = _chunk(2, 'B', 'AL05 경보 온도 150°C')
    result, _, _ = _pipeline('AL05 화재 경보 시 조치는?', (a, b), (a, b), tmp_path)
    assert result.status is QueryStatus.ANSWERED


def test_full_safe_pipeline_different_states_do_not_falsely_conflict(tmp_path):
    a = _chunk(1, 'A', 'AL05 운전 압력 100 kPa')
    b = _chunk(2, 'B', 'AL05 경보 압력 150 kPa')
    result, _, _ = _pipeline('AL05 화재 경보 시 조치는?', (a, b), (a, b), tmp_path)
    assert result.status is QueryStatus.ANSWERED
