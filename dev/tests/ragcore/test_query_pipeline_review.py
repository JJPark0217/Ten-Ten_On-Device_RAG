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
    ("AL05", "XAL05 발생"),
    ("PUMP-01", "PUMP-012 점검"),
    ("2호기", "12호기 점검"),
    ("펌프 2호기", "펌프 12호기 점검"),
    # 뒤쪽 경계의 영문자 쪽: 다른 모델(MEP-803A)을 MEP-803으로 보지 않는다
    ("MEP-803", "MEP-803A 점검"),
])
def test_code_inside_longer_alphanumeric_run_is_not_confirmed(code, evidence):
    assert not QueryPipeline._code_in_chunks(code, (_hit(evidence),))


@pytest.mark.parametrize("code,evidence", [
    # ISS-194: 코드 앞에 한글(복합어·'제')이 붙어도 같은 코드다. 질문 쪽 추출기도 '급수펌프 2호기'에서
    # '펌프 2호기'를 뽑으므로, 근거 확인이 같은 글자에서 그 코드를 찾아야 한다
    ("펌프 2호기", "급수펌프 2호기는 정지 상태"),
    ("펌프 2호기", "냉각수펌프 2호기 점검"),
    ("2호기 펌프", "제2호기 펌프 점검"),
    ("2호기", "제2호기 점검"),
    ("AL05", "경보AL05가 뜨면"),
    ("MEP-803A", "형식MEP-803A 점검"),
    ("RS485", "통신RS485로 연결"),
])
def test_code_after_korean_compound_or_prefix_is_recognized(code, evidence):
    assert QueryPipeline._code_in_chunks(code, (_hit(evidence),))


@pytest.mark.parametrize("question,evidence", [
    ("급수펌프 2호기 정지 방법", "급수펌프 2호기는 정지 버튼을 3초간 누른다"),
    ("제2호기 펌프 정지 방법", "제2호기 펌프는 정지 버튼을 누른다"),
    ("AL05 경보 조치 방법", "경보AL05 발생 시 전원 확인"),
])
def test_code_after_korean_prefix_answers_in_complete_query_pipeline(question, evidence):
    """ISS-194: the question's own wording in the evidence must not abstain with NO_RESULT."""
    assert _run(question, evidence).status is QueryStatus.ANSWERED


def _run(question, evidence):
    class Store:
        def search_similar(self, vector, k, where, collection=None):
            return [replace(_chunk(1, "A", evidence, "PUMP-01"), similarity=0.95)]

    with TemporaryDirectory() as folder:
        pipeline = QueryPipeline(embedder=FakeEmbedder(), vector_store=Store(),
                                 engine=FakeEngine(), log_writer=QueryLogWriter(folder))
        return pipeline.run(question, _scope())


@pytest.mark.parametrize("question,evidence", [
    # 앞말만 다른 장비는 다른 장비다: 질문 코드가 앞말까지 담아('진공펌프 2호기') 다른 장비 근거로 답하지 않는다
    ("진공펌프 2호기 정지 방법", "급수펌프 2호기는 정지 버튼을 3초간 누른다"),
    ("급수펌프 2호기 정지 방법", "진공펌프 2호기는 정지 버튼을 3초간 누른다"),
    ("안전밸브 1번 점검 방법", "체크밸브 1번은 매월 점검한다"),
])
def test_device_differing_only_in_the_glued_word_abstains(question, evidence):
    outcome = _run(question, evidence)
    assert outcome.status is QueryStatus.ABSTAINED
    assert outcome.abstain.reason is AbstainReason.NO_RESULT


@pytest.mark.parametrize("question,code", [
    ("진공펌프 2호기 정지 방법", "진공펌프 2호기"),
    ("급수펌프 2호기 압력", "급수펌프 2호기"),
    ("펌프 2호기 압력", "펌프 2호기"),
    ("제2호기 펌프 상태", "2호기 펌프"),
])
def test_question_code_keeps_the_glued_hangul_word(question, code):
    from ondevice_rag.ragcore.analysis.query_metadata_extractor import QueryMetadataExtractor
    assert QueryMetadataExtractor().extract(question).unknown_codes == (code,)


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
