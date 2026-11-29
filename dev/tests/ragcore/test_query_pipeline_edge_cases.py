"""ISS-153 follow-up: tests for multi-value safety and empty first retrieval.

These cases exposed gaps even though the original review acceptance table passed.
"""
from __future__ import annotations

import json
from dataclasses import replace

import pytest

from ondevice_rag.ragcore.domain.enums import AbstainReason, QueryStatus
from ondevice_rag.ragcore.domain.objects import QueryMeta, SearchScope
from ondevice_rag.ragcore.pipeline.query_log_writer import QueryLogWriter
from ondevice_rag.ragcore.pipeline.query_pipeline import QueryPipeline
from ondevice_rag.ragcore.safe.chunk_consistency_checker import ChunkConsistencyChecker
from ondevice_rag.ragcore.safe.numeric_fact_extractor import NumericFactExtractor
from .test_haoqian_hardening import _chunk, FakeEmbedder, FakeEngine, FakeStore


@pytest.mark.parametrize('text,expected', [
    ('압력이 100 kPa 이상이면 정상, 150 kPa를 넘으면 경보',
     [(100, '운전값'), (150, '경보값')]),
    ('정상 압력 100 kPa, 경보 150 kPa',
     [(100, '운전값'), (150, '경보값')]),
    ('압력 100 kPa, 120 kPa, 130 kPa',
     [(100, '운전값'), (120, '운전값'), (130, '운전값')]),
    ('압력 100 kPa, 온도 30°C',
     [(100, '운전값')]),
    ('압력 1,200 kPa, 경보 1,500 kPa',
     [(1200, '운전값'), (1500, '경보값')]),
])
def test_extracts_implicit_followup_values_with_correct_state(text, expected):
    facts = NumericFactExtractor().extract_facts(text, ('압력',))
    assert [(f.value, f.context) for f in facts] == expected


def test_different_alarm_threshold_in_unlabelled_clause_is_conflict():
    first = _chunk(1, 'A', '압력이 100 kPa 이상이면 정상, 150 kPa를 넘으면 경보')
    second = _chunk(2, 'B', '압력이 100 kPa 이상이면 정상, 160 kPa를 넘으면 경보')
    report = ChunkConsistencyChecker().check((first, second), QueryMeta(measured_terms=('압력',)))
    assert report.passed is False
    assert report.reason is AbstainReason.VALUE_CONFLICT
    assert any({value.value for value in clash.values} == {150, 160} for clash in report.conflicts)


def test_same_alarm_threshold_in_unlabelled_clause_is_not_conflict():
    text = '압력이 100 kPa 이상이면 정상, 150 kPa를 넘으면 경보'
    report = ChunkConsistencyChecker().check((_chunk(1, 'A', text), _chunk(2, 'B', text)),
                                             QueryMeta(measured_terms=('압력',)))
    assert report.passed


def test_does_not_carry_measurement_across_sentences_or_new_measurement():
    extractor = NumericFactExtractor()
    assert [(f.term, f.value) for f in extractor.extract_facts(
        '압력 100 kPa. 150 kPa는 전혀 다른 문장', ('압력',))] == [('압력', 100)]
    assert [(f.term, f.value) for f in extractor.extract_facts(
        '압력 100 kPa, 온도 30°C, 40°C', ('압력', '온도'))] == [
            ('압력', 100), ('온도', 30), ('온도', 40)]
    assert [(f.term, f.value) for f in extractor.extract_facts(
        '압력 100 kPa; 150 kPa는 별개 문장', ('압력',))] == [('압력', 100)]


def _run_with_stage_results(question, first_hits, expanded_hits, tmp_path):
    class TwoStageStore(FakeStore):
        def search_similar(self, vector, k, where, collection=None):
            self.calls.append((k, where, collection))
            return list(first_hits if len(self.calls) == 1 else expanded_hits)

    all_hits = (*first_hits, *expanded_hits)
    ids = frozenset(chunk.doc_id for chunk in all_hits) or frozenset({1})
    store = TwoStageStore(all_hits)
    scope = SearchScope(1, ids, ids, 'manual_chunks', 1,
                        doc_versions={doc_id: '2' for doc_id in ids})
    pipeline = QueryPipeline(embedder=FakeEmbedder(), vector_store=store,
                             engine=FakeEngine(), log_writer=QueryLogWriter(tmp_path))
    result = pipeline.run(question, scope)
    record = json.loads(next((tmp_path / 'logs').glob('query-*.jsonl')).read_text(encoding='utf-8'))
    return result, record, store


def test_unknown_code_with_empty_first_retrieval_can_recover_in_safe(tmp_path):
    hit = _chunk(1, 'MEP-803A 매뉴얼', 'MEP-803A AL05 알람 조치 순서')
    result, record, store = _run_with_stage_results('AL05 알람 점검', (), (hit,), tmp_path)
    assert len(store.calls) == 2
    assert result.status is QueryStatus.ANSWERED
    assert result.processing_mode.value == 'SAFE'
    assert record['mode']['decided_mode'] == 'SAFE'
    assert record['mode']['decision_reason'] == 'UNKNOWN_CODE_MISSING_IN_FIRST_EVIDENCE'


def test_unknown_code_with_empty_first_retrieval_and_two_devices_is_ambiguous(tmp_path):
    a = _chunk(1, '설명서 A', 'MEP-803A 경보 확인', 'MEP-803A')
    b = _chunk(2, '설명서 B', 'PUMP-01 경보 확인', 'PUMP-01')
    result, record, store = _run_with_stage_results('MEP-999X 점검', (), (a, b), tmp_path)
    assert len(store.calls) == 2
    assert result.status is QueryStatus.ABSTAINED
    assert result.abstain.reason is AbstainReason.EQUIPMENT_AMBIGUOUS
    assert result.abstain.equipment_candidates == ('MEP-803A', 'PUMP-01')
    assert record['mode']['decided_mode'] == 'SAFE'


def test_unknown_code_with_empty_both_retrievals_is_no_result(tmp_path):
    # Keep a nonempty scope to ensure the retriever can make both calls.
    result, record, store = _run_with_stage_results('AL05 알람 점검', (), (), tmp_path)
    assert result.status is QueryStatus.ABSTAINED
    assert result.abstain.reason is AbstainReason.NO_RESULT
    assert record['mode']['decided_mode'] == 'SAFE'


def test_ordinary_question_with_empty_first_retrieval_still_abstains_immediately(tmp_path):
    result, record, store = _run_with_stage_results('압력 점검 방법', (), (), tmp_path)
    assert result.status is QueryStatus.ABSTAINED
    assert result.abstain.reason is AbstainReason.NO_RESULT
    assert len(store.calls) <= 1


@pytest.mark.parametrize('alarm_value', [150, 160])
def test_manual_style_conditional_clause_keeps_alarm_category(alarm_value):
    # Realistic Korean manual-style wording, but NOT an actual field manual.
    text = f'정상 운전 시 압력은 100 kPa, {alarm_value} kPa를 넘으면 경보가 발생한다.'
    facts = NumericFactExtractor().extract_facts(text, ('압력',))
    assert [(fact.value, fact.context) for fact in facts] == [
        (100, '운전값'), (alarm_value, '경보값')]


def test_following_measurement_does_not_take_previous_term_or_unit():
    facts = NumericFactExtractor().extract_facts(
        '압력 100 kPa, 유량 20 L/min, 30 L/min', ('압력', '유량'))
    assert [(fact.term, fact.value, fact.unit) for fact in facts] == [
        ('압력', 100, 'kPa'), ('유량', 20, 'L/min'), ('유량', 30, 'L/min')]


def test_alarm_qualifier_before_second_label_does_not_leak_backwards():
    facts = NumericFactExtractor().extract_facts(
        '압력 100 kPa 경보 압력 150 kPa', ('압력',))
    assert [(fact.value, fact.context) for fact in facts] == [
        (100, '운전값'), (150, '경보값')]
