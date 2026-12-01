"""Regression tests for C-04, C-12, C-15, T-06 and E-04 to E-06."""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import joblib
import numpy as np
import pytest

from dev.eval.baseline_rag import BaselineRag
from dev.scripts.aggregate_logs import metrics
from dev.scripts.train_risk_classifier import load_questions, train
from ondevice_rag.ragcore.adapters.sklearn_risk_classifier import SklearnRiskClassifier
from ondevice_rag.ragcore.analysis.rule_loader import default_rules_path, load_rules
from ondevice_rag.ragcore.domain.enums import AbstainReason, QueryStatus, RiskLevel
from ondevice_rag.ragcore.domain.objects import QueryMeta, RetrievedChunk, SearchScope, LlmOutput
from ondevice_rag.ragcore.pipeline.query_pipeline import QueryPipeline
from ondevice_rag.ragcore.pipeline.query_log_writer import QueryLogWriter
from ondevice_rag.ragcore.safe.chunk_consistency_checker import ChunkConsistencyChecker
from ondevice_rag.ragcore.safe.numeric_fact_extractor import NumericFactExtractor, NumericFact

# MEP-803A·PUMP-01 장비를 전제로 쓴 시험이라 v4 규칙에 고정한다(v5부터 장비 사전이 바뀜, conftest.rules_v4).
pytestmark = pytest.mark.usefixtures("rules_v4")


@pytest.mark.parametrize("text,terms,expected", [
    ("온도 30°C, 압력 20 kPa", ("온도", "압력"), [("온도", 30, "°C"), ("압력", 20, "kPa")]),
    ("온도 30°C 압력 20 kPa", ("온도", "압력"), [("온도", 30, "°C"), ("압력", 20, "kPa")]),
    ("온도 30°C, 압력 20 kPa", ("온도",), [("온도", 30, "°C")]),
    ("압력 1,200 kPa", ("압력",), [("압력", 1200, "kPa")]),
    ("30°C 온도, 20 kPa 압력", ("온도", "압력"), [("온도", 30, "°C"), ("압력", 20, "kPa")]),
    ("압력 10 psi, 온도 86°F", ("압력", "온도"), [("압력", 68.94757293, "kPa"), ("온도", 30, "°C")]),
    ("압력 10 kPa; 압력 15 kPa", ("압력",), [("압력", 10, "kPa"), ("압력", 15, "kPa")]),
    ("압력과 온도는 30°C", ("압력", "온도"), [("온도", 30, "°C")]),
    ("온도 40 kPa", ("온도",), []),
    ("온도 30°C, 압력 20 kPa", (), []),
    ("유량 1 m³/h, 토크 3 Nm", ("유량", "토크"), [("유량", 1000 / 60, "L/min"), ("토크", 3, "N·m")]),
])
def test_numeric_fact_matches_its_own_label(text, terms, expected):
    actual = NumericFactExtractor().extract_facts(text, terms)
    assert len(actual) == len(expected)
    for found, (term, value, unit) in zip(actual, expected):
        assert found.term == term
        assert found.unit == unit
        assert found.value == pytest.approx(value)


def _chunk(doc_id, doc_name, text, equipment="MEP-803A"):
    return RetrievedChunk(f"{doc_id}-00001", doc_id, doc_name, "2", 1, "안전", 1,
                          equipment, text, 0.9, np.asarray([1.0, 0.0]))


def test_no_false_conflict_when_temperature_and_pressure_differ():
    a = _chunk(1, "A", "온도 30°C, 압력 20 kPa")
    b = _chunk(2, "B", "온도 30°C, 압력 20 kPa")
    report = ChunkConsistencyChecker().check([a, b], QueryMeta(
        equipment="MEP-803A", measured_terms=("온도", "압력")))
    assert report.passed


def test_genuine_conflict_uses_correct_term():
    a = _chunk(1, "A", "온도 30°C, 압력 20 kPa")
    b = _chunk(2, "B", "온도 31°C, 압력 20 kPa")
    report = ChunkConsistencyChecker().check([a, b], QueryMeta(
        equipment="MEP-803A", measured_terms=("온도", "압력")))
    assert not report.passed
    assert report.reason is AbstainReason.VALUE_CONFLICT
    assert [value.term for value in report.conflicts] == ["온도"]


def test_units_are_compared_after_conversion():
    a = _chunk(1, "A", "온도 30°C")
    b = _chunk(2, "B", "온도 86°F")
    assert ChunkConsistencyChecker().check([a, b], QueryMeta(
        equipment="MEP-803A", measured_terms=("온도",))).passed


class FakeEmbedder:
    model_id = "test-embedder"
    dimension = 2

    def embed_query(self, question):
        return np.asarray([[1.0, 0.0]], dtype=np.float32)

    def embed_texts(self, texts):
        return np.asarray([[1.0, 0.0]] * len(texts), dtype=np.float32)


class FakeEngine:
    model_id = "fake-llm"

    def generate(self, prompt, options):
        return LlmOutput("Test-only answer [1]", None, 0.1)


class FakeStore:
    def __init__(self, hits):
        self.hits = hits
        self.calls = []

    def search_similar(self, vector, k, where, collection=None):
        self.calls.append((k, where, collection))
        return list(self.hits[:k])


def _scope():
    return SearchScope(1, frozenset({1}), frozenset({1}), "manual_chunks", 1,
                       doc_versions={1: "2"})


def test_default_rule_bundle_is_used_by_pipeline(tmp_path):
    store = FakeStore([_chunk(1, "A", "MEP-803A 압력 20 kPa")])
    pipeline = QueryPipeline(embedder=FakeEmbedder(), vector_store=store,
                             engine=FakeEngine(), log_writer=QueryLogWriter(tmp_path))
    result = pipeline.run("MEP-803A v2 과열 압력", _scope())
    assert result.status is QueryStatus.ANSWERED
    assert result.processing_mode.value == "SAFE"
    record = json.loads(next((tmp_path / "logs").glob("query-*.jsonl")).read_text(encoding="utf-8"))
    assert record["meta"]["equipment"] == "MEP-803A"
    assert record["meta"]["version"] == "2"
    assert record["meta"]["measured_terms"] == ["압력"]
    assert record["risk"]["final_level"] == "HIGH"
    assert "MEP-803A" in store.calls[0][1]["$and"][1]["equipment"]["$in"]


def test_explicit_rule_bundle_overrides_local_defaults(tmp_path):
    rules = {
        "version": 1,
        "risk_keywords": {"HIGH": ["위험X"], "MEDIUM": ["중간X"]},
        "equipment": {"CUSTOM-1": ["호칭X"]},
        "measured_terms": ["유량"],
        "synonyms": {"유량": ["flow"]},
    }
    pipeline = QueryPipeline(embedder=FakeEmbedder(), vector_store=FakeStore([]),
                             engine=FakeEngine(), rule_bundle=rules,
                             log_writer=QueryLogWriter(tmp_path))
    assert pipeline.metadata_extractor.extract("호칭X 유량").equipment == "CUSTOM-1"
    assert pipeline.risk_assessor.assess("위험X").final_level is RiskLevel.HIGH
    assert "flow" in pipeline.expander.expand("유량").text


def test_missing_explicit_runtime_rules_fails_fast(tmp_path):
    with pytest.raises(FileNotFoundError):
        QueryPipeline(embedder=FakeEmbedder(), vector_store=FakeStore([]),
                      engine=FakeEngine(), rules_path=tmp_path / "missing.json")


def test_invalid_rule_bundle_file_is_rejected(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text('{"version": 1, "risk_keywords": {"HIGH": ["fire"]}}', encoding="utf-8")
    with pytest.raises(ValueError):
        load_rules(path)


def test_baseline_uses_same_equipment_aliases():
    baseline = BaselineRag(FakeEmbedder(), FakeStore([_chunk(1, "A", "압력 20 kPa")]), FakeEngine())
    assert baseline.metadata.extract("MEP 803A v2 압력").equipment == "MEP-803A"
    assert baseline.run("MEP 803A v2 압력", _scope())["status"] == "ANSWERED"


def test_aggregation_uses_reviewed_labels_and_no_fabricated_metrics():
    base = {"query_id": "one", "mode": {"processing_mode": "SAFE"},
            "risk": {"final_level": "HIGH"}, "evidence": [{"doc_name": "A"}],
            "retrieval": {"dropped_by_permission": 0}, "timing_ms": {"total": 100},
            "peak_rss_mb": 12}
    result = metrics([base], [{"query_id": "one", "answerable": True, "correct": True,
                               "unsupported": False, "risk_level": "HIGH"}])
    assert result["M1_accuracy"] == 1.0
    assert result["M2_unsupported_answer_rate"] == 0.0
    assert result["M4_high_risk_safe_or_abstain"] == 1.0
    assert result["M9_store_mismatches"] is None
    assert result["M13_post_verification_agreement"] is None


class StubEmbedder:
    model_id = "stub-embedding-for-unit-tests"
    dimension = 3

    def embed_query(self, question):
        values = [0.0, 0.0, 0.0]
        if question.startswith("HIGH"):
            values[0] = 1.0
        elif question.startswith("MEDIUM"):
            values[1] = 1.0
        else:
            values[2] = 1.0
        return np.asarray([values], dtype=np.float32)


def test_classifier_train_writes_holdout_metrics_and_model(tmp_path):
    training = tmp_path / "questions.jsonl"
    training.write_text("\n".join(json.dumps(
        {"question": f"{level} example {number}", "risk_level": level})
        for level in ("LOW", "MEDIUM", "HIGH") for number in range(12)), encoding="utf-8")
    output = tmp_path / "risk.joblib"
    report_path = tmp_path / "report.json"
    report = train(training, output, "stub-embedding-for-unit-tests", "unused",
                   embedder=StubEmbedder(), report_path=report_path)
    assert report["evaluation_type"] == "stratified_holdout_from_training_set"
    assert report["evaluation_examples"] == 9
    assert 0 <= report["high_recall"] <= 1
    assert report_path.is_file()
    assert SklearnRiskClassifier(output, expected_dimension=3,
                                 expected_embedding_model_id=StubEmbedder.model_id).model is not None


def test_classifier_training_rejects_data_overlap(tmp_path):
    file = tmp_path / "questions.jsonl"
    file.write_text("\n".join(json.dumps({"question": f"{level} {i}", "risk_level": level})
                              for level in ("LOW", "MEDIUM", "HIGH") for i in range(5)), encoding="utf-8")
    with pytest.raises(ValueError, match="overlaps"):
        train(file, tmp_path / "out.joblib", "stub-embedding-for-unit-tests", "unused",
              eval_data=file, embedder=StubEmbedder())
    assert not (tmp_path / "out.joblib").exists()


def test_no_logs_does_not_claim_permission_audit_passed():
    result = metrics([])
    assert result["M5_dropped_by_permission"] is None
    assert result["M5_full_access_audit"] is None
    assert result["M7_latency_ms"] is None
    assert result["M8_peak_memory_mb"] is None


def test_aggregation_uses_external_permission_audit():
    result = metrics([], store_audit={"mismatches": 0, "unauthorized_hits": 0})
    assert result["M5_full_access_audit"] == 0
    assert result["M9_store_mismatches"] == 0


def test_pipeline_can_inject_classifier_without_losing_risk_dictionary(tmp_path):
    class ConstantClassifier:
        model = object()

        def predict_level(self, vector):
            return RiskLevel.MEDIUM

    pipeline = QueryPipeline(embedder=FakeEmbedder(), vector_store=FakeStore([]),
                             engine=FakeEngine(), classifier=ConstantClassifier(),
                             log_writer=QueryLogWriter(tmp_path))
    assert pipeline.risk_assessor.assess("점검", np.array([1.0, 0.0])).final_level is RiskLevel.MEDIUM
    assert pipeline.risk_assessor.assess("과열", np.array([1.0, 0.0])).final_level is RiskLevel.HIGH
