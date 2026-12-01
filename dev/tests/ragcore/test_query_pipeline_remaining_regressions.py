"""ISS-153: reviewer's 2026-11-15 M1-a, M1-b and M2-a acceptance tests."""
from __future__ import annotations

from dataclasses import replace
import json

import pytest

from ondevice_rag.ragcore.analysis.query_metadata_extractor import QueryMetadataExtractor
from ondevice_rag.ragcore.analysis.rule_loader import default_rules_path, load_rules
from ondevice_rag.ragcore.domain.enums import AbstainReason, QueryStatus
from ondevice_rag.ragcore.domain.objects import QueryMeta, SearchScope
from ondevice_rag.ragcore.pipeline.query_log_writer import QueryLogWriter
from ondevice_rag.ragcore.pipeline.query_pipeline import QueryPipeline
from ondevice_rag.ragcore.safe.chunk_consistency_checker import ChunkConsistencyChecker
from ondevice_rag.ragcore.safe.numeric_fact_extractor import NumericFactExtractor
from .test_haoqian_hardening import _chunk, FakeEmbedder, FakeEngine, FakeStore

# MEP-803A·PUMP-01 장비를 전제로 쓴 시험이라 v4 규칙에 고정한다(v5부터 장비 사전이 바뀜, conftest.rules_v4).
pytestmark = pytest.mark.usefixtures("rules_v4")


@pytest.mark.parametrize('a_text,b_text,conflict', [
    ('운전 압력 100 kPa', '정상 압력 120 kPa', True),
    ('정상 압력 100 kPa', '압력 120 kPa', True),
    ('정상 압력 100 kPa', '정상 압력 120 kPa', True),
    ('허용 압력 범위는 100 kPa ~ 150 kPa', '허용 압력 범위는 100 kPa ~ 150 kPa', False),
    ('압력이 100 kPa 이상이면 정상, 150 kPa를 넘으면 경보',
     '압력이 100 kPa 이상이면 정상, 150 kPa를 넘으면 경보', False),
    ('압력 경보값 150 kPa', '압력 경보값 150 kPa', False),
    ('압력 100 kPa', '경보 압력 150 kPa', False),
    ('정상 압력 100 kPa, 경보 압력 150 kPa', '정상 압력 100 kPa', False),
    ('운전 압력 100 kPa', '운전 압력 14.5 psi', False),
    ('흡입 압력 100 kPa', '토출 압력 300 kPa', False),
    # Additional set cases not covered by the team's table.
    ('압력 10 kPa; 압력 20 kPa', '압력 10 kPa', False),
    ('압력 10 kPa; 압력 20 kPa', '압력 10 kPa; 압력 30 kPa', True),
    ('압력 100 kPa', '압력 100.5 kPa', False),
    ('압력 100 kPa', '압력 102 kPa', True),
    ('압력 100 kPa', '압력 100 kPa', False),
])
def test_m1_reviewer_table(a_text, b_text, conflict):
    a = _chunk(1, '설명서 A', a_text)
    b = _chunk(2, '설명서 B', b_text)
    report = ChunkConsistencyChecker().check((a, b), QueryMeta(measured_terms=('압력',)))
    assert (report.reason is AbstainReason.VALUE_CONFLICT) is conflict
    assert report.passed is (not conflict)


@pytest.mark.parametrize('text,expected', [
    ('운전 압력 100 kPa', '운전값'),
    ('정상 압력 100 kPa', '운전값'),
    ('압력 100 kPa', '운전값'),
    ('압력 경보값 150 kPa', '경보값'),
    ('경고 압력 150 kPa', '경보값'),
    ('압력 설정 120 kPa', '설정값'),
    ('최대 압력 150 kPa', '상한'),
    ('압력 최저 80 kPa', '하한'),
    ('차단 압력 250 kPa', '차단값'),
    ('흡입 압력 100 kPa', '흡입'),
    ('토출 압력 100 kPa', '토출'),
    ('입력 압력 100 kPa', '입력'),
    ('출력 압력 100 kPa', '출력'),
    ('경고 흡입 압력 100 kPa', '흡입/경보값'),
    ('허용 압력 범위 100 kPa', '허용값'),
])
def test_m1_qualifier_normalization(text, expected):
    assert NumericFactExtractor().extract_facts(text, ('압력',))[0].context == expected


def test_m1_rule_bundle_overrides_synonym_groups():
    groups = {'운전값': ['평상시'], '경보값': ['긴급경고']}
    extractor = NumericFactExtractor(qualifier_groups=groups)
    assert extractor.extract_facts('평상시 압력 40 kPa', ('압력',))[0].context == '운전값'
    assert extractor.extract_facts('긴급경고 압력 60 kPa', ('압력',))[0].context == '경보값'
    assert 'numeric_qualifier_groups' in load_rules(default_rules_path())


def test_m1_one_document_multiple_chunks_are_a_single_set():
    a = _chunk(1, '설명서 A', '압력 10 kPa')
    a2 = replace(a, chunk_id='1-00002', text='압력 20 kPa')
    b = _chunk(2, '설명서 B', '압력 20 kPa; 압력 10 kPa')
    assert ChunkConsistencyChecker().check((a, a2, b), QueryMeta(measured_terms=('압력',))).passed


def _metadata():
    rules = load_rules(default_rules_path())
    return QueryMetadataExtractor(rules['equipment'], rules['measured_terms'])


@pytest.mark.parametrize('query,code', [
    ('AL05 알람이 뜨면?', 'AL05'),
    ('PT100 센서 교체 방법', 'PT100'),
    ('RS485 통신 설정', 'RS485'),
    ('ER01 에러 확인', 'ER01'),
    ('SUS304 재질', 'SUS304'),
    ('DN50 배관', 'DN50'),
    ('CH1 채널', 'CH1'),
])
def test_m2_code_is_unknown_not_equipment(query, code):
    meta = _metadata().extract(query)
    assert meta.equipment is None
    assert meta.unknown_codes == (code,)


def test_m2_known_device_and_unknown_alarm_code():
    meta = _metadata().extract('MEP-803A AL05 알람이 뜨면?')
    assert meta.equipment == 'MEP-803A'
    assert meta.unknown_codes == ('AL05',)
    assert _metadata().extract('803A 점검').equipment == 'MEP-803A'


@pytest.mark.parametrize('query', [
    'AC 220V 전압은?', 'DC24V 규격은?', 'IP67 등급?', '2호기 점검',
])
def test_m2_ordinary_codes_are_not_device_ids(query):
    meta = _metadata().extract(query)
    assert meta.equipment is None
    assert meta.unknown_codes == ()


def _run(query, chunk_texts, tmp_path):
    items = [_chunk(index, f'문서{index}', text, equip)
             for index, (text, equip) in enumerate(chunk_texts, start=1)]
    permitted = frozenset(range(1, len(items) + 1))
    scope = SearchScope(1, permitted, permitted, 'manual_chunks', 1,
                        doc_versions={index: '2' for index in permitted})
    store = FakeStore(items)
    pipeline = QueryPipeline(embedder=FakeEmbedder(), vector_store=store,
                             engine=FakeEngine(), log_writer=QueryLogWriter(tmp_path))
    result = pipeline.run(query, scope)
    logfile = next((tmp_path / 'logs').glob('query-*.jsonl'))
    record = json.loads(logfile.read_text(encoding='utf-8').splitlines()[-1])
    return result, record, store


@pytest.mark.parametrize('query,code', [
    ('AL05 알람이 뜨면?', 'AL05'),
    ('PT100 센서 교체 방법', 'PT100'),
    ('RS485 통신 설정', 'RS485'),
])
def test_m2_alarm_sensor_bus_code_in_evidence_answers(query, code, tmp_path):
    result, record, store = _run(query, [(f'MEP-803A 장비 {code} 조치 순서 안내', 'MEP-803A')], tmp_path)
    assert result.status is QueryStatus.ANSWERED
    assert record['meta']['equipment'] is None
    assert record['meta']['unknown_codes'] == [code]
    assert record['mode']['decision_reason'] is None
    # No bogus equipment filter: the only allowed filter is permitted doc_id.
    assert all('equipment' not in str(call) for call in store.calls)


def test_m2_missing_code_forces_safe_and_ambiguous_equipment(tmp_path):
    result, record, _ = _run('MEP-999X 압력은?', [
        ('MEP-803A 압력 100 kPa', 'MEP-803A'),
        ('PUMP-01 압력 100 kPa', 'PUMP-01'),
    ], tmp_path)
    assert result.status is QueryStatus.ABSTAINED
    assert result.abstain.reason is AbstainReason.EQUIPMENT_AMBIGUOUS
    assert result.abstain.equipment_candidates == ('MEP-803A', 'PUMP-01')
    assert record['meta']['unknown_codes'] == ['MEP-999X']
    assert record['mode']['decided_mode'] == 'SAFE'
    assert record['mode']['processing_mode'] == 'ABSTAIN'
    assert record['mode']['decision_reason'] == 'UNKNOWN_CODE_MISSING_IN_FIRST_EVIDENCE'


def test_m2_no_evidence_for_unknown_code_does_not_answer_other_model(tmp_path):
    result, record, _ = _run('PUMP-99 점검 방법', [
        ('PUMP-01 점검 방법', 'PUMP-01')
    ], tmp_path)
    assert result.status is QueryStatus.ABSTAINED
    assert result.abstain.reason is AbstainReason.NO_RESULT
    assert record['mode']['decided_mode'] == 'SAFE'


def test_m2_code_found_after_safe_expansion_can_answer(tmp_path):
    # Stage 1 misses an unknown model; stage 2 retrieves a pertinent chunk.
    first = _chunk(1, '문서1', 'MEP-803A 압력 100 kPa')
    second = replace(first, chunk_id='1-00002', text='MEP-803A AL05 안전 절차')

    class TwoStageStore(FakeStore):
        def search_similar(self, vector, k, where, collection=None):
            self.calls.append((k, where, collection))
            return [first] if len(self.calls) == 1 else [second]

    store = TwoStageStore([first, second])
    scope = SearchScope(1, frozenset({1}), frozenset({1}), 'manual_chunks', 1,
                        doc_versions={1: '2'})
    result = QueryPipeline(embedder=FakeEmbedder(), vector_store=store,
                           engine=FakeEngine(), log_writer=QueryLogWriter(tmp_path)).run(
                               'AL05 점검 방법', scope)
    assert result.status is QueryStatus.ANSWERED
    assert result.processing_mode.value == 'SAFE'


def test_m2_rule_metadata_is_logged_with_utf8(tmp_path):
    query = 'AL05 알람이 뜨면?'
    _, record, _ = _run(query, [('AL05 조치', 'MEP-803A')], tmp_path)
    assert record['meta']['unknown_codes'] == ['AL05']
    assert record['question'] == query
    raw = next((tmp_path / 'logs').glob('query-*.jsonl')).read_bytes()
    assert query.encode('utf-8') in raw
    assert raw.decode('utf-8').count('AL05') >= 2
