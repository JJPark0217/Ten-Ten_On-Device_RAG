"""Regression tests for the 2026-11-15 PR #31 review (H1/H2/M1/M2/I1/I2/L1-L10)."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import json
from types import SimpleNamespace
import numpy as np
import pytest

from dev.scripts.aggregate_logs import metrics
from ondevice_rag.ragcore.analysis.query_metadata_extractor import QueryMetadataExtractor
from ondevice_rag.ragcore.adapters.chroma_vector_store import ChromaVectorStore
from ondevice_rag.ragcore.control.processing_mode_selector import ProcessingModeSelector
from ondevice_rag.ragcore.domain.enums import (
    AbstainReason, AnswerCheckMethod, ConfidenceLevel, OperatingMode, ProcessedBy,
    ProcessingMode, QueryStatus, ResourceLevel, RiskLevel)
from ondevice_rag.ragcore.domain.exceptions import GenerationCancelled
from ondevice_rag.ragcore.domain.objects import ChunkRecord, QueryMeta
from ondevice_rag.ragcore.generation.answer_generator import AnswerGenerator
from ondevice_rag.ragcore.generation.evidence_prompt_builder import EvidencePromptBuilder
from ondevice_rag.ragcore.pipeline.query_log_writer import QueryLogWriter
from ondevice_rag.ragcore.pipeline.query_pipeline import QueryPipeline
from ondevice_rag.ragcore.pipeline.stage_timer import StageTimer
from ondevice_rag.ragcore.safe.chunk_consistency_checker import ChunkConsistencyChecker
from ondevice_rag.ragcore.safe.numeric_fact_extractor import NumericFactExtractor
from ondevice_rag.ragcore.verification.pass_through_answer_checker import PassThroughAnswerChecker
from .test_haoqian_c_area import FakeEmbedder, FakeEngine, FakeStore, hit, scope


def _record(tmp_path):
    files = list((tmp_path / 'logs').glob('query-*.jsonl'))
    assert len(files) == 1
    return json.loads(files[0].read_text(encoding='utf-8').splitlines()[-1])


def _pipeline(tmp_path, items=None, **kwargs):
    return QueryPipeline(embedder=FakeEmbedder(), vector_store=FakeStore([hit()] if items is None else items),
                         engine=FakeEngine(), log_writer=QueryLogWriter(tmp_path), **kwargs)


def test_h1_import_mode_selector_every_branch():
    selector = ProcessingModeSelector()
    assert selector.select_mode(RiskLevel.HIGH, ConfidenceLevel.HIGH, ResourceLevel.CRITICAL) is ProcessingMode.SAFE
    assert selector.select_mode(RiskLevel.LOW, ConfidenceLevel.LOW, None) is ProcessingMode.SAFE
    assert selector.select_mode(RiskLevel.LOW, ConfidenceLevel.VERY_LOW, None) is ProcessingMode.ABSTAIN
    assert selector.select_mode(RiskLevel.LOW, ConfidenceLevel.HIGH, ResourceLevel.CRITICAL) is ProcessingMode.ECO
    assert selector.select_mode(RiskLevel.MEDIUM, ConfidenceLevel.HIGH, None) is ProcessingMode.NORMAL


def test_h1_pass_through_checker_always_succeeds():
    answer_check = PassThroughAnswerChecker().check(None, None)
    assert answer_check.method is AnswerCheckMethod.NONE
    assert answer_check.passed is True
    assert (answer_check.agreeing, answer_check.total, answer_check.timed_out) == (1, 1, 0)


def test_h2_korean_safe_ten_long_chunks_fit_by_trimming(tmp_path):
    chunks = [hit(text='설비 작동 순서 점검 및 확인 ' * 36) for _ in range(10)]
    builder = EvidencePromptBuilder(n_ctx=4096)
    prompt, actual = builder.build_with_evidence('과열 시 정지 절차?', chunks, 512)
    assert 0 < len(actual) <= 10
    assert prompt.count('§점검') == len(actual)
    assert builder._count(prompt) + 512 <= 4096


def test_h2_honors_real_token_count_and_real_sources():
    chunks = [hit(text='압력 테스트 ' * 25) for _ in range(6)]
    counter = lambda text: len(text)  # deliberately exact fake tokenizer
    class Engine(FakeEngine):
        count_tokens = staticmethod(counter)
    builder = EvidencePromptBuilder(n_ctx=1100)
    answer = AnswerGenerator(prompt_builder=builder).generate(
        '압력?', chunks, ProcessingMode.SAFE, Engine())
    assert 1 <= answer.k < 6
    assert len(answer.sources) == answer.k
    assert answer.prompt.count('§점검') == answer.k
    assert counter(answer.prompt) + 512 <= 1100


def test_h2_reserves_chat_template_tokens_besides_output_limit():
    # count_tokens() ignores what the chat template adds at generation time, so the
    # prompt must leave room for it, or llama.cpp silently shortens the output.
    chunks = [hit(text='압력 테스트 ' * 25) for _ in range(6)]
    counter = lambda text: len(text)
    class Engine(FakeEngine):
        count_tokens = staticmethod(counter)
    n_ctx = 1100
    answer = AnswerGenerator(prompt_builder=EvidencePromptBuilder(n_ctx=n_ctx)).generate(
        '압력?', chunks, ProcessingMode.SAFE, Engine())
    template = AnswerGenerator.CHAT_TEMPLATE_RESERVE
    assert template >= 64
    assert counter(answer.prompt) + 512 + template <= n_ctx


def test_h2_no_evidence_fits_only_then_is_error():
    builder = EvidencePromptBuilder(n_ctx=80, reserve_tokens=10,
                                    token_counter=lambda text: len(text))
    with pytest.raises(ValueError, match='Question exceeds|No single evidence'):
        builder.build('압력?', [hit(text='x' * 100)])


def test_m1_same_two_values_in_two_documents_not_false_conflict():
    a = hit(doc_id=1, text='압력 100 kPa … 경보 압력 150 kPa')
    from dataclasses import replace
    b = replace(a, doc_id=2, doc_name='매뉴얼 B', chunk_id='2-00001')
    facts = NumericFactExtractor().extract_facts(a.text, ('압력',))
    assert [(f.value, f.context) for f in facts] == [(100, '운전값'), (150, '경보값')]
    assert ChunkConsistencyChecker().check((a, b), QueryMeta(measured_terms=('압력',))).passed


def test_m1_actual_alarm_threshold_conflict_still_rejected():
    from dataclasses import replace
    a = hit(doc_id=1, text='경보 압력 150 kPa')
    b = replace(a, doc_id=2, doc_name='매뉴얼 B', chunk_id='2-00001', text='경보 압력 170 kPa')
    result = ChunkConsistencyChecker().check((a, b), QueryMeta(measured_terms=('압력',)))
    assert not result.passed and result.reason is AbstainReason.VALUE_CONFLICT


@pytest.mark.parametrize('question', [
    'AC 220V 전압은?', 'DC24V 규격은?', 'IP67 방수?', 'version 2 압력?', '2호기 점검',
])
def test_m2_common_identifiers_not_unknown_equipment(question):
    extractor = QueryMetadataExtractor({'PUMP-01': ['펌프 1호기']})
    assert extractor.unresolved_equipment(question) == ()
    assert extractor.extract(question).equipment is None


def test_m2_query_risk_before_retrieval_and_no_early_abort(tmp_path):
    pipeline = _pipeline(tmp_path)
    result = pipeline.run('AC 220V 과열 시 점검 방법', scope())
    assert result.status is QueryStatus.ANSWERED
    record = _record(tmp_path)
    assert record['risk']['final_level'] == 'HIGH'
    assert record['retrieval']['first']


def test_i1_reports_progress_by_stage(tmp_path):
    stages = []
    result = _pipeline(tmp_path).run('점검 방법', scope(), on_stage=stages.append)
    assert result.status is QueryStatus.ANSWERED
    assert stages == ['analyze', 'embed', 'risk', 'retrieve_1', 'confidence', 'decide', 'generate', 'answer_check']


def test_i1_safe_path_includes_extra_progress_stages(tmp_path):
    stages = []
    _pipeline(tmp_path).run('과열 점검', scope(), on_stage=stages.append)
    assert stages[-4:] == ['expand_retrieve_2', 'consistency', 'generate', 'answer_check']


def test_i1_cancellation_is_per_run_not_shared_state(tmp_path):
    pipeline = _pipeline(tmp_path)
    with pytest.raises(GenerationCancelled):
        pipeline.run('점검', scope(), cancel_requested=lambda: True)
    assert pipeline.run('점검', scope(), cancel_requested=lambda: False).status is QueryStatus.ANSWERED
    rows = [json.loads(line) for line in next((tmp_path / 'logs').glob('query-*.jsonl')).read_text(encoding='utf-8').splitlines()]
    assert [row['cancelled'] for row in rows] == [True, False]


def test_i1_cancellation_requested_during_callback(tmp_path):
    called = []
    def on_stage(stage):
        called.append(stage)
    with pytest.raises(GenerationCancelled):
        _pipeline(tmp_path).run('점검', scope(), on_stage=on_stage,
                                cancel_requested=lambda: len(called) >= 3)
    assert called == ['analyze', 'embed', 'risk']
    assert _record(tmp_path)['cancelled'] is True


def test_i2_offline_metadata_and_time_and_query_id(tmp_path):
    asked = datetime(2026, 11, 14, 23, 55, tzinfo=timezone.utc)
    result = _pipeline(tmp_path).run('점검', scope(), operating_mode=OperatingMode.OFFLINE,
                                     switched_to_offline=True, asked_at=asked,
                                     device_id='device-123', query_id='dev-explicit-42')
    assert result.query_id == 'dev-explicit-42'
    assert result.processed_by is ProcessedBy.DEVICE
    assert result.operating_mode is OperatingMode.OFFLINE
    row = _record(tmp_path)
    assert row['asked_at'] == asked.isoformat()
    assert row['switched_to_offline'] is True
    assert row['device_id'] == 'device-123'
    assert row['processed_by'] == 'DEVICE'


def test_l2_device_without_resource_is_still_device(tmp_path):
    result = _pipeline(tmp_path).run('점검', scope(), resource=None, operating_mode='OFFLINE_LOCKED')
    assert result.processed_by is ProcessedBy.DEVICE
    assert result.query_id.startswith('dev-')


def test_l1_custom_broken_log_writer_cannot_lose_answer():
    class BadWriter:
        def write(self, ctx):
            raise RuntimeError('disk API failed unexpectedly')
    pipeline = QueryPipeline(embedder=FakeEmbedder(), vector_store=FakeStore([hit()]),
                             engine=FakeEngine(), log_writer=BadWriter())
    assert pipeline.run('점검', scope()).status is QueryStatus.ANSWERED


def test_l4_default_log_location_not_current_working_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert QueryLogWriter().folder.is_absolute()
    assert QueryLogWriter().folder != tmp_path / 'var' / 'logs'


def test_l6_default_ids_have_server_device_prefixes(tmp_path):
    result = _pipeline(tmp_path).run('점검', scope())
    assert result.query_id.startswith('srv-')


def test_l7_memory_sample_does_not_use_lifetime_highwater(monkeypatch):
    import ondevice_rag.ragcore.pipeline.stage_timer as st
    monkeypatch.setattr(st, '_rss_mb', lambda: 55.)
    ctx = SimpleNamespace(timing_ms={}, peak_rss_mb=None)
    with StageTimer().stage(ctx, 'analyze'):
        pass
    assert ctx.peak_rss_mb == 55.
    assert ctx.timing_ms['analyze'] >= 0


def test_l9_dev_requirements_cover_runtime_dependencies():
    repo = Path(__file__).resolve().parents[3]
    requirements = (repo/'dev/requirements.txt').read_text(encoding='utf-8').lower()
    for dependency in ('chromadb', 'sentence-transformers', 'scikit-learn'):
        assert dependency in requirements


def test_l10_network_only_summary_is_not_a_second_query():
    summary = {'query_id': 'srv-1', 'operating_mode': 'INTERNAL',
               'timing_ms': {'network': 31.2, 'total': 51.2}}
    full = {'query_id': 'srv-1', 'question': '압력?', 'risk': {'final_level': 'HIGH'},
            'mode': {'processing_mode': 'SAFE'},
            'timing_ms': {'risk': 1., 'total': 20.}}
    report = metrics([summary, full])
    assert report['query_count'] == 1
    assert report['M4_high_risk_safe_or_abstain'] == 1


class DummyCollection:
    def __init__(self):
        self.calls = []
        self.rows = {str(i): dict(chunk_id=str(i), doc_id=7, doc_name='문서', version='1', page=1,
                                 section='점검', access_level=1, equipment='공통',
                                 chunk_seq=i, text=f'압력 {i} kPa', embedding=[float(i), 0.])
                     for i in (3, 1, 2)}

    def get(self, *, where=None, ids=None, include=None):
        self.calls.append({'where':where,'ids':ids,'include':include})
        selected = list(self.rows) if ids is None else ids
        return {'ids': selected,
                'metadatas': [{key:self.rows[i][key] for key in
                               ('doc_id', 'doc_name', 'version', 'page', 'section',
                                'access_level', 'equipment', 'chunk_seq')} for i in selected],
                'documents': [self.rows[i]['text'] for i in selected],
                'embeddings': [self.rows[i]['embedding'] for i in selected]}


def test_l8_chroma_pagination_only_fetches_requested_chunk_vectors():
    collection = DummyCollection()
    client = SimpleNamespace(get_collection=lambda name: collection)
    store = ChromaVectorStore(path='unused', collection_name='chunks_1', client=client)
    a = store.export_chunks_of_document(7, 0, 1)
    b = store.export_chunks_of_document(7, 1, 1)
    assert [x.chunk_seq for x in a+b] == [1, 2]
    assert len(collection.calls) == 3  # one metadata index + two vector pages
    assert collection.calls[0]['include'] == ['metadatas']
    assert collection.calls[1]['ids'] == ['1']
    assert collection.calls[2]['ids'] == ['2']
    assert collection.calls[1]['include'] == ['documents','metadatas','embeddings']


def test_partial_mode_config_inherits_missing_defaults(tmp_path):
    # H2/config.yaml: overriding only SAFE.k must not delete NORMAL max_tokens.
    p = _pipeline(tmp_path, config={'mode': {'k': {'SAFE': 8}, 'max_tokens': {'ECO': 180}}})
    assert p.answer_generator.k_by_mode == {'ECO': 3, 'NORMAL': 6, 'SAFE': 8}
    assert p.answer_generator.tokens_by_mode == {'ECO': 180, 'NORMAL': 384, 'SAFE': 512}


def test_l10_network_summary_only_not_counted_as_query():
    report = metrics([{'query_id': 'srv-7', 'operating_mode': 'INTERNAL',
                       'timing_ms': {'network': 4.1, 'total': 10.2}}])
    assert report['query_count'] == 0
    assert report['M7_latency_ms'] is None


def test_l3_json_lines_have_one_newline_per_record(tmp_path):
    p = _pipeline(tmp_path)
    p.run('점검', scope())
    p.run('과열 점검', scope())
    raw = next((tmp_path/'logs').glob('query-*.jsonl')).read_bytes()
    assert raw.count(b'\n') == 2 and b'\r\n' not in raw
