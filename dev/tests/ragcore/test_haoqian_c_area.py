"""Small tests for the shared query core."""
from __future__ import annotations
import json
from dataclasses import replace
import numpy as np
import pytest

from ondevice_rag.ragcore.analysis.keyword_risk_rule import KeywordRiskRule
from ondevice_rag.ragcore.analysis.query_metadata_extractor import QueryMetadataExtractor
from ondevice_rag.ragcore.analysis.risk_assessor import RiskAssessor
from ondevice_rag.ragcore.adapters.sklearn_risk_classifier import SklearnRiskClassifier
from ondevice_rag.ragcore.control.processing_mode_selector import ProcessingModeSelector
from ondevice_rag.ragcore.domain.enums import (
    RiskLevel, ConfidenceLevel, ResourceLevel, ProcessingMode, QueryStatus, AbstainReason
)
from ondevice_rag.ragcore.domain.objects import QueryMeta, SearchScope, RetrievedChunk, LlmOutput
from ondevice_rag.ragcore.pipeline.query_pipeline import QueryPipeline
from ondevice_rag.ragcore.pipeline.query_log_writer import QueryLogWriter
from ondevice_rag.ragcore.retrieval.permission_aware_retriever import PermissionAwareRetriever
from ondevice_rag.ragcore.retrieval.retrieval_confidence_evaluator import RetrievalConfidenceEvaluator
from ondevice_rag.ragcore.safe.numeric_fact_extractor import NumericFactExtractor
from ondevice_rag.ragcore.safe.chunk_consistency_checker import ChunkConsistencyChecker
from ondevice_rag.ragcore.safe.synonym_query_expander import SynonymQueryExpander


def hit(doc_id=1, equipment='공통', text='펌프 점검 안내', version='1', similarity=0.9):
    return RetrievedChunk('1-00001', doc_id, '매뉴얼', version, 5, '점검', 1, equipment, text,
                          similarity, np.array([1.0, 0.0], dtype=np.float32))


class FakeStore:
    def __init__(self, items):
        self.items = items
        self.calls = []

    def search_similar(self, vector, k, where, collection=None):
        self.calls.append((k, where, collection))
        return self.items[:k]


class FakeEmbedder:
    model_id = 'test-embedder'
    dimension = 2

    def embed_texts(self, texts):
        return np.array([[1.0, 0.0] for _ in texts], dtype=np.float32)


class FakeEngine:
    model_id = 'test-llm'

    def generate(self, prompt, options):
        return LlmOutput('문서에서 찾았습니다 [1]', None, 0.1)


def scope():
    return SearchScope(1, frozenset({1, 2}), frozenset({1}), 'manual_chunks', 7,
                       doc_versions={1: '1', 2: '2'})


def test_korean_normalization_and_risk():
    import unicodedata
    query = unicodedata.normalize('NFD', '과열 시 압력 기준은?')
    assert KeywordRiskRule().match_level(query) is RiskLevel.HIGH
    meta = QueryMetadataExtractor(measured_terms=['압력']).extract(query)
    assert meta.measured_terms == ('압력',)
    assert RiskAssessor().assess(query).final_level is RiskLevel.HIGH


def test_equipment_version_extraction():
    extractor = QueryMetadataExtractor({'MEP-803A': ['MEP 803A']}, ['압력'])
    assert extractor.extract('MEP-803A v2.1 압력').equipment == 'MEP-803A'
    assert extractor.extract('MEP-803A v2.1 압력').version == '2.1'
    assert extractor.extract('MEP-803A 버전 3 압력').version == '3'


def test_classifier_missing_model():
    classifier = SklearnRiskClassifier('/a/missing/model.joblib')
    assert classifier.model is None
    assert RiskAssessor(classifier).assess('압력', np.array([1.0, 0.0])).classifier_level is None


def test_permission_scope_filters_docs():
    store = FakeStore([hit(1), hit(2)])
    retriever = PermissionAwareRetriever(store)
    result = retriever.retrieve(np.array([1, 0]), QueryMeta(), scope())
    assert [x.doc_id for x in result.hits] == [1]
    assert result.dropped_by_permission == 1
    assert store.calls[0][2] == 'manual_chunks'
    result = retriever.retrieve(np.array([1, 0]), QueryMeta(version='2'), scope())
    assert result.hits[0].doc_id == 2


def test_confidence_and_mode():
    score = RetrievalConfidenceEvaluator().evaluate([hit()])
    assert score.s1 == 0.9
    assert score.ec == 0
    selector = ProcessingModeSelector()
    assert selector.select_mode(RiskLevel.HIGH, ConfidenceLevel.HIGH, ResourceLevel.CRITICAL) is ProcessingMode.SAFE
    assert selector.select_mode(RiskLevel.LOW, ConfidenceLevel.VERY_LOW) is ProcessingMode.ABSTAIN
    assert selector.select_mode(RiskLevel.LOW, ConfidenceLevel.HIGH, ResourceLevel.CRITICAL) is ProcessingMode.ECO


def test_expansion_and_numeric_conflict():
    assert 'overheating' in SynonymQueryExpander({'과열': ['overheating']}).expand('과열').text
    extractor = NumericFactExtractor()
    assert abs(extractor.normalize(1, 'psi')[0] - 6.895) < 0.01
    left = hit(1, 'PUMP', '압력 10 kPa')
    right = replace(hit(2, 'PUMP', '압력 20 kPa'), chunk_id='2-00001', doc_name='다른 매뉴얼')
    report = ChunkConsistencyChecker().check([left, right], QueryMeta(equipment='PUMP', measured_terms=('압력',)))
    assert report.reason == AbstainReason.VALUE_CONFLICT


def test_pipeline_generates_answer_and_jsonl(tmp_path):
    pipeline = QueryPipeline(embedder=FakeEmbedder(), vector_store=FakeStore([hit()]),
                             engine=FakeEngine(), log_writer=QueryLogWriter(tmp_path))
    result = pipeline.run('점검 방법', scope())
    assert result.status is QueryStatus.ANSWERED
    assert result.processing_mode.value == 'NORMAL'
    assert len(result.sources) == 1
    files = list((tmp_path / 'logs').glob('query-*.jsonl'))
    rows = [json.loads(line) for line in files[0].read_text(encoding='utf-8').splitlines()]
    assert rows[0]['retrieval']['dropped_by_permission'] == 0
    assert rows[0]['timing_ms']['total'] is not None


def test_pipeline_no_results_abstains(tmp_path):
    pipeline = QueryPipeline(embedder=FakeEmbedder(), vector_store=FakeStore([]),
                             engine=FakeEngine(), log_writer=QueryLogWriter(tmp_path))
    assert pipeline.run('아무 질문', scope()).status is QueryStatus.ABSTAINED


def test_high_risk_safe_path(tmp_path):
    first = hit(text='압력 10 kPa 안전 점검', similarity=0.9)
    pipeline = QueryPipeline(embedder=FakeEmbedder(), vector_store=FakeStore([first]),
                             engine=FakeEngine(), log_writer=QueryLogWriter(tmp_path))
    result = pipeline.run('과열 점검', scope())
    assert result.processing_mode.value == 'SAFE'
    record = json.loads(next((tmp_path / 'logs').glob('query-*.jsonl')).read_text(encoding='utf-8'))
    assert record['confidence']['second_score'] is not None


def test_cancel_does_not_turn_into_failed_result(tmp_path):
    from ondevice_rag.ragcore.domain.exceptions import GenerationCancelled
    pipeline = QueryPipeline(embedder=FakeEmbedder(), vector_store=FakeStore([hit()]), engine=FakeEngine(),
                             log_writer=QueryLogWriter(tmp_path), cancel_requested=lambda: True)
    with pytest.raises(GenerationCancelled):
        pipeline.run('점검', scope())
    rows = list((tmp_path / 'logs').glob('query-*.jsonl'))
    assert len(rows) == 1
    recorded = json.loads(rows[0].read_text(encoding='utf-8').splitlines()[0])
    assert recorded['cancelled'] is True
    assert recorded['mode']['processing_mode'] == 'ERROR' 


def test_real_sklearn_classifier_with_temporary_model(tmp_path):
    from sklearn.linear_model import LogisticRegression
    import joblib
    vectors = np.array([[0.0, 0.0], [0.2, 0.0], [2, 2], [1.9, 2], [4, 4], [4, 3.9]])
    labels = ['LOW', 'LOW', 'MEDIUM', 'MEDIUM', 'HIGH', 'HIGH']
    model = LogisticRegression(max_iter=500).fit(vectors, labels)
    file = tmp_path / 'risk_classifier.joblib'
    joblib.dump({'model': model}, file)
    classifier = SklearnRiskClassifier(file, expected_dimension=2)
    assert classifier.predict_level(np.array([0.0, 0.0])) in (RiskLevel.LOW, RiskLevel.MEDIUM)
    with pytest.raises(ValueError):
        SklearnRiskClassifier(file, expected_dimension=384)

def test_classifier_none_and_empty_directory(tmp_path):
    assert SklearnRiskClassifier(None).model is None
    assert SklearnRiskClassifier(tmp_path).model is None
    with pytest.raises(RuntimeError):
        SklearnRiskClassifier(None).predict_level(np.ones(2))


def test_classifier_directory_and_invalid_labels(tmp_path):
    import joblib
    from sklearn.linear_model import LogisticRegression
    x = [[0, 0], [1, 1]]
    valid = LogisticRegression().fit(x, ['LOW', 'HIGH'])
    path = tmp_path / 'risk_classifier.joblib'
    joblib.dump(valid, path)
    clf = SklearnRiskClassifier(tmp_path, expected_dimension=2)
    assert clf.model_path == path
    assert clf.predict_level(np.zeros(2)) in (RiskLevel.LOW, RiskLevel.HIGH)
    with pytest.raises(ValueError):
        SklearnRiskClassifier(path, expected_dimension=3)
    joblib.dump(valid, tmp_path / 'another.joblib')
    with pytest.raises(ValueError):
        SklearnRiskClassifier(tmp_path)
    invalid = LogisticRegression().fit(x, ['LOW', 'INVALID'])
    joblib.dump(invalid, path)
    with pytest.raises(ValueError, match='labels'):
        SklearnRiskClassifier(path)
