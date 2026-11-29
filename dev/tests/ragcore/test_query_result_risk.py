import pytest
from ondevice_rag.ragcore.domain.enums import RiskLevel, QueryStatus
from ondevice_rag.ragcore.domain.objects import LlmOutput
from ondevice_rag.ragcore.pipeline.query_pipeline import QueryPipeline
from ondevice_rag.ragcore.pipeline.query_log_writer import QueryLogWriter
from .test_haoqian_c_area import FakeEmbedder, FakeStore, FakeEngine, hit, scope

def test_llm_output_truncation_default():
    assert LlmOutput("answer", None, 0).truncated is False
    assert LlmOutput("answer", None, 0, truncated=True).truncated is True

@pytest.mark.parametrize("items,status", [([hit()], QueryStatus.ANSWERED), ([], QueryStatus.ABSTAINED)])
def test_result_keeps_risk(items, status, tmp_path):
    pipeline = QueryPipeline(embedder=FakeEmbedder(), vector_store=FakeStore(items),
                             engine=FakeEngine(), log_writer=QueryLogWriter(tmp_path))
    result = pipeline.run("점검 방법", scope())
    assert result.status is status
    assert result.risk_level is RiskLevel.LOW

def test_result_failure_after_risk(tmp_path):
    class BrokenStore(FakeStore):
        def search_similar(self, *args, **kwargs):
            raise RuntimeError("broken")
    pipeline = QueryPipeline(embedder=FakeEmbedder(), vector_store=BrokenStore([]),
                             engine=FakeEngine(), log_writer=QueryLogWriter(tmp_path))
    result = pipeline.run("과열 점검", scope())
    assert result.status is QueryStatus.FAILED
    assert result.risk_level is RiskLevel.HIGH

def test_result_failure_before_risk(tmp_path):
    class BrokenEmbedder(FakeEmbedder):
        def embed_texts(self, texts):
            raise RuntimeError("broken")
    pipeline = QueryPipeline(embedder=BrokenEmbedder(), vector_store=FakeStore([]),
                             engine=FakeEngine(), log_writer=QueryLogWriter(tmp_path))
    result = pipeline.run("점검", scope())
    assert result.status is QueryStatus.FAILED
    assert result.risk_level is None
