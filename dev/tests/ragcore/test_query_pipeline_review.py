"""Unknown device identity must not match unrelated numeric fragments."""
import pytest
from dataclasses import replace
from tempfile import TemporaryDirectory

from ondevice_rag.ragcore.domain.enums import AbstainReason, QueryStatus
from ondevice_rag.ragcore.pipeline.query_log_writer import QueryLogWriter
from ondevice_rag.ragcore.pipeline.query_pipeline import QueryPipeline
from .test_haoqian_hardening import FakeEmbedder, FakeEngine, _chunk, _scope


def _hit(text):
    return type("Hit", (), {"text": text})()


@pytest.mark.parametrize("code,evidence", [
    ("펌프 2호기", "펌프 1호기 점검: 2단계로 진행"),
    ("펌프 2호기", "펌프 1호기 압력 2 kPa"),
    ("2호 펌프", "1호 펌프 점검: 2단계로 진행"),
])
def test_korean_device_id_not_confirmed_by_stray_number(code, evidence):
    assert not QueryPipeline._code_in_chunks(code, (_hit(evidence),))


@pytest.mark.parametrize("code,evidence", [
    ("펌프 2호기", "펌프 2호기 점검"),
    ("펌프 2호기", "펌프2호기 점검"),
    ("RS485", "RS-485 통신 설정"),
    ("AL05", "AL-05 발생"),
])
def test_real_device_and_alarm_code_variants_are_recognized(code, evidence):
    assert QueryPipeline._code_in_chunks(code, (_hit(evidence),))


@pytest.mark.parametrize("code,evidence", [
    ("AL05", "AL05가 발생하면 전원을 확인"),
    ("MEP-803A", "MEP-803A의 점검 주기"),
    ("RS485", "RS485로 연결"),
    ("펌프 2호기", "펌프 2호기는 정지 상태"),
    ("2호 펌프", "2호 펌프를 점검"),
    ("P-101", "P-101은 정상"),
])
def test_code_followed_by_korean_particle_is_recognized(code, evidence):
    """PR #48 regression: a particle right after the code must not hide it."""
    assert QueryPipeline._code_in_chunks(code, (_hit(evidence),))


@pytest.mark.parametrize("code,evidence", [
    ("AL05", "AL050 발생"),
    ("PUMP-01", "PUMP-012 점검"),
    ("2호기", "12호기 점검"),
    ("2호기", "제2호기 점검"),
])
def test_code_inside_longer_alphanumeric_run_is_not_confirmed(code, evidence):
    assert not QueryPipeline._code_in_chunks(code, (_hit(evidence),))


def test_code_with_particle_in_evidence_answers_in_complete_query_pipeline():
    class Store:
        def search_similar(self, vector, k, where, collection=None):
            return [replace(_chunk(1, "A", "AL05가 발생하면 전원을 확인", "PUMP-01"),
                            similarity=0.95)]

    with TemporaryDirectory() as folder:
        pipeline = QueryPipeline(embedder=FakeEmbedder(), vector_store=Store(),
                                 engine=FakeEngine(), log_writer=QueryLogWriter(folder))
        outcome = pipeline.run("AL05 경보 조치 방법", _scope())
    assert outcome.status is QueryStatus.ANSWERED


def test_korean_device_mismatch_abstains_in_complete_query_pipeline():
    """Another pump's numbered instruction is not evidence for pump #2."""
    class Store:
        def search_similar(self, vector, k, where, collection=None):
            return [replace(_chunk(1, "A", "펌프 1호기 점검: 2단계로 진행", "PUMP-01"),
                            similarity=0.95)]

    with TemporaryDirectory() as folder:
        pipeline = QueryPipeline(embedder=FakeEmbedder(), vector_store=Store(),
                                 engine=FakeEngine(), log_writer=QueryLogWriter(folder))
        outcome = pipeline.run("펌프 2호기 점검 방법", _scope())
    assert outcome.status is QueryStatus.ABSTAINED
    assert outcome.abstain.reason is AbstainReason.NO_RESULT


def test_empty_first_search_very_low_second_search_must_abstain():
    """N5: an expanded low-confidence result cannot bypass SAFE confidence."""
    class Store:
        def __init__(self):
            self.calls = 0

        def search_similar(self, vector, k, where, collection=None):
            self.calls += 1
            if self.calls == 1:
                return []
            return [replace(_chunk(1, "A", "AL05 경보 압력 150 kPa"),
                            similarity=0.05)]

    with TemporaryDirectory() as folder:
        store = Store()
        pipeline = QueryPipeline(embedder=FakeEmbedder(), vector_store=store,
                                 engine=FakeEngine(), log_writer=QueryLogWriter(folder))
        outcome = pipeline.run("AL05 경보 대처 방법", _scope())
    assert store.calls == 2
    assert outcome.status is QueryStatus.ABSTAINED
    assert outcome.abstain.reason is AbstainReason.LOW_CONFIDENCE
