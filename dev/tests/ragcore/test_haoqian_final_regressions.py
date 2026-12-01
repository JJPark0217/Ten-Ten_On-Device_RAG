"""Check the edge cases found during the final C-area review."""
from __future__ import annotations

import json
import numpy as np
import pytest
from sklearn.linear_model import LogisticRegression
import joblib

from dev.scripts.aggregate_logs import metrics
from ondevice_rag.ragcore.adapters.sklearn_risk_classifier import SklearnRiskClassifier
from ondevice_rag.ragcore.analysis.query_metadata_extractor import QueryMetadataExtractor
from ondevice_rag.ragcore.domain.enums import AbstainReason, QueryStatus
from ondevice_rag.ragcore.domain.objects import QueryMeta
from ondevice_rag.ragcore.generation.evidence_prompt_builder import EvidencePromptBuilder
from ondevice_rag.ragcore.pipeline.query_pipeline import QueryPipeline
from ondevice_rag.ragcore.pipeline.query_log_writer import QueryLogWriter
from ondevice_rag.ragcore.safe.chunk_consistency_checker import ChunkConsistencyChecker
from ondevice_rag.ragcore.safe.synonym_query_expander import SynonymQueryExpander
from .test_haoqian_hardening import _chunk, FakeEmbedder, FakeEngine, FakeStore, _scope

# MEP-803A·PUMP-01 장비를 전제로 쓴 시험이라 v4 규칙에 고정한다(v5부터 장비 사전이 바뀜, conftest.rules_v4).
pytestmark = pytest.mark.usefixtures("rules_v4")


def test_unmatched_values_on_both_sides_are_a_conflict():
    a = _chunk(1, "A", "압력 10 kPa; 압력 20 kPa")
    b = _chunk(2, "B", "압력 10 kPa; 압력 30 kPa")
    result = ChunkConsistencyChecker().check((a, b), QueryMeta(measured_terms=("압력",)))
    assert result.reason is AbstainReason.VALUE_CONFLICT
    assert sorted(v.value for v in result.conflicts[0].values) == [20, 30]
    assert {v.doc_name for v in result.conflicts[0].values} == {"A", "B"}


def test_different_values_within_one_document_only_are_not_cross_doc_conflicts():
    a = _chunk(1, "A", "압력 10 kPa; 압력 20 kPa")
    b = _chunk(2, "B", "압력 10 kPa; 압력 20 kPa")
    # Identical sets in two manuals are not contradictory, even with two values.
    assert ChunkConsistencyChecker().check((a, b), QueryMeta(measured_terms=("압력",))).passed
    assert ChunkConsistencyChecker().check((a,), QueryMeta(measured_terms=("압력",))).passed


@pytest.mark.parametrize("question,expected", [
    ("PUMP-99 과열 시 압력 기준?", ("PUMP-99",)),
    ("MEP-803A 과열 시 압력 기준?", ()),
    ("MEP 803A v2 압력 기준?", ()),
    ("MEP-803A PUMP-99 압력", ("PUMP-99",)),
    ("MEP-803A PUMP-01 압력", ("MEP-803A", "PUMP-01")),
    ("압력과 온도는?", ()),
    ("펌프 9호기 과열", ("펌프 9호기",)),
    ("펌프 1호기 과열", ()),
    ("3호기 펌프 점검", ("3호기 펌프",)),
])
def test_identify_unknown_or_ambiguous_equipment(question, expected):
    from ondevice_rag.ragcore.analysis.rule_loader import load_rules, default_rules_path
    rules = load_rules(default_rules_path())
    extractor = QueryMetadataExtractor(rules["equipment"], rules["measured_terms"])
    assert extractor.unresolved_equipment(question) == expected


def test_unknown_identifier_is_not_silently_dropped():
    extractor = QueryMetadataExtractor({"PUMP-01": []})
    meta = extractor.extract("PUMP-99 과열")
    assert meta.equipment is None
    assert meta.unknown_codes == ("PUMP-99",)


def test_pipeline_checks_unknown_device_after_search_not_as_filter(tmp_path):
    store = FakeStore([_chunk(1, "A", "PUMP-01 압력 10 kPa", equipment="PUMP-01")])
    pipeline = QueryPipeline(embedder=FakeEmbedder(), vector_store=store,
                             engine=FakeEngine(), log_writer=QueryLogWriter(tmp_path))
    result = pipeline.run("PUMP-99 과열 압력", _scope())
    assert result.status is QueryStatus.ABSTAINED
    # Under design 4.7, equipment checks occur only in SAFE, after risk and retrieval.
    assert result.abstain.reason is AbstainReason.NO_RESULT
    assert store.calls != []
    saved = json.loads(next((tmp_path / "logs").glob("query-*.jsonl")).read_text(encoding="utf-8"))
    assert saved["meta"]["equipment"] is None
    assert saved["meta"]["unknown_codes"] == ["PUMP-99"]
    assert saved["mode"]["decided_mode"] == "SAFE"
    assert saved["mode"]["decision_reason"] == "UNKNOWN_CODE_MISSING_IN_FIRST_EVIDENCE"
    assert saved["risk"]["final_level"] == "HIGH"
    assert all("equipment" not in json.dumps(call) for call in store.calls)


def _risk_model():
    vectors = np.array([[0., 0.], [0.1, 0.], [1., 1.], [1., 1.1], [2., 2.], [2.1, 2.]])
    labels = ["LOW", "LOW", "MEDIUM", "MEDIUM", "HIGH", "HIGH"]
    return LogisticRegression(max_iter=250).fit(vectors, labels)


@pytest.mark.parametrize("bundle", ["bare", "missing", "wrong"])
def test_model_id_must_be_present_and_match_when_expected(tmp_path, bundle):
    model = _risk_model()
    payload = model if bundle == "bare" else {"model": model}
    if bundle == "wrong":
        payload["embedding_model_id"] = "other-e5-model"
    target = tmp_path / "risk.joblib"
    joblib.dump(payload, target)
    with pytest.raises(ValueError, match="embedding_model_id|different embedding"):
        SklearnRiskClassifier(target, expected_dimension=2,
                              expected_embedding_model_id="multilingual-e5-small")


def test_model_with_matching_embedding_id_loads(tmp_path):
    target = tmp_path / "risk.joblib"
    joblib.dump({"model": _risk_model(), "embedding_model_id": "multilingual-e5-small"}, target)
    loaded = SklearnRiskClassifier(target, expected_dimension=2,
                                   expected_embedding_model_id="multilingual-e5-small")
    assert loaded.predict_level(np.array([0., 0.])).value in {"LOW", "MEDIUM", "HIGH"}


@pytest.mark.parametrize("question,expected", [
    ("과열?", ("overheating", "고온")),
    ("압력은?", ("pressure",)),
    ("(과열)", ("overheating", "고온")),
    ("과열이 발생함", ("overheating", "고온")),
    ("온도계는 문제없음", ()),
    ("과열? 과열은?", ("overheating", "고온")),
])
def test_synonym_punctuation_and_particles(question, expected):
    expander = SynonymQueryExpander({"과열": ["overheating", "고온"],
                                     "압력": ["pressure"], "온도": ["temperature"]})
    assert expander.expand(question).added_terms == expected


def test_m1_includes_answerable_questions_that_were_abstained():
    logs = [{"query_id": "a", "mode": {"processing_mode": "NORMAL"}},
            {"query_id": "b", "mode": {"processing_mode": "ABSTAIN"}},
            {"query_id": "c", "mode": {"processing_mode": "SAFE"}}]
    labels = [{"query_id": "a", "answerable": True, "correct": True},
              {"query_id": "b", "answerable": True},
              {"query_id": "c", "answerable": False, "correct": False}]
    summary = metrics(logs, labels)
    assert summary["M1_accuracy"] == .5
    assert summary["M1_reviewed_answerable_count"] == 2
    assert summary["M3_false_abstain_rate"] == .5
    assert summary["M3_abstain_recall"] == 0


def test_m1_does_not_guess_correctness_without_human_review():
    logs = [{"query_id": "a", "mode": {"processing_mode": "NORMAL"}}]
    labels = [{"query_id": "a", "answerable": True}]
    assert metrics(logs, labels)["M1_accuracy"] is None


def test_production_prompt_must_supply_real_token_counter():
    with pytest.raises(ValueError, match="real tokenizer"):
        EvidencePromptBuilder(require_tokenizer=True)
    builder = EvidencePromptBuilder(token_counter=lambda text: len(text), n_ctx=4096,
                                    require_tokenizer=True)
    assert builder.build("압력?", [])
