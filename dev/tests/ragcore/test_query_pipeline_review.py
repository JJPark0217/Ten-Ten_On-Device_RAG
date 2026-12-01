"""Unknown device identity must not match unrelated numeric fragments."""
import json
import pytest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from ondevice_rag.ragcore.domain.enums import AbstainReason, ConfidenceLevel, ProcessingMode, QueryStatus
from ondevice_rag.ragcore.pipeline.query_log_writer import QueryLogWriter
from ondevice_rag.ragcore.pipeline.query_pipeline import QueryPipeline
from .test_haoqian_hardening import FakeEmbedder, FakeEngine, FakeStore, _chunk, _scope

# MEP-803A·PUMP-01 장비를 전제로 쓴 시험이라 v4 규칙에 고정한다(v5부터 장비 사전이 바뀜, conftest.rules_v4).
pytestmark = pytest.mark.usefixtures("rules_v4")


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
    ("펌프 2호", "펌프 2호기 점검"),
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
    # ISS-194: 코드 앞에 붙은 한글은 장비 이름의 일부(급수펌프)이거나 서수 접두어('제')다
    ("급수펌프 2호기", "급수펌프 2호기는 정지 상태"),
    ("냉각수펌프 2호기", "냉각수펌프 2호기 점검"),
    ("2호기 펌프", "제2호기 펌프 점검"),
    ("2호기", "제2호기 점검"),
    ("AL05", "경보AL05가 뜨면"),
    ("MEP-803A", "형식MEP-803A 점검"),
    ("RS485", "통신RS485로 연결"),
])
def test_code_after_korean_compound_or_prefix_is_recognized(code, evidence):
    assert QueryPipeline._code_in_chunks(code, (_hit(evidence),))


@pytest.mark.parametrize("code,evidence", [
    # 한글로 끝나는 코드 뒤에 조사가 아닌 한글이 붙으면 다른 것이다(펌프실, 다른 장비용)
    ("2번 펌프", "2번 펌프실 환기 팬은 매주 점검"),
    ("2번 펌프", "2번 펌프용 모터"),
    ("펌프 2호기", "펌프 2호기실 환기"),
    ("펌프 2번", "펌프 2번째 단계"),
    # 조사로 시작하는 다른 낱말('로터', '가동')은 조사가 아니다
    ("2번 펌프", "2번 펌프로터 교체"),
    ("펌프 2호기", "펌프 2호기가동 중"),
])
def test_korean_code_followed_by_non_particle_hangul_is_not_confirmed(code, evidence):
    assert not QueryPipeline._code_in_chunks(code, (_hit(evidence),))


def test_pump_room_evidence_does_not_confirm_pump_two():
    evidence = (_hit("2번 펌프실 환기 팬은 매주 점검한다."), _hit("1번 펌프는 매월 점검한다."))
    assert not QueryPipeline._code_in_chunks("2번 펌프", evidence)


@pytest.mark.parametrize("code,evidence", [
    ("2번 펌프", "2번 펌프는 매월 점검"),
    ("2번 펌프", "2번 펌프이다"),
    ("2번 펌프", "2번 펌프입니다"),
    ("펌프 2호기", "펌프 2호기입니다"),
    ("2번 펌프", "2번 펌프에서 누유"),
    ("2번 펌프", "2번 펌프로부터 배관"),
    ("펌프 2호기", "펌프 2호기인 경우"),
    ("펌프 2호기", "펌프 2호기와 3호기"),
    # 번호가 앞에 오고 이름이 붙은 코드는 어느 어순으로 적어도 같은 장비다
    ("2호기 급수펌프", "급수펌프 2호기는 매월 점검"),
    ("2호기 급수펌프", "2호기 급수펌프는 매월 점검"),
    # 목록에 새로 넣은 설비 종류
    ("2번 컨베이어", "2번 컨베이어는 매주 점검"),
    ("냉각탑 2호기", "냉각탑 2호기는 매주 점검"),
])
def test_korean_code_followed_by_particle_is_confirmed(code, evidence):
    assert QueryPipeline._code_in_chunks(code, (_hit(evidence),))


@pytest.mark.parametrize("code,evidence", [
    ("2호기 급수펌프", "급수펌프 1호기는 매월 점검"),
    ("2호기 급수펌프", "진공펌프 2호기는 매월 점검"),
    ("2번 컨베이어", "1번 컨베이어는 매주 점검"),
    ("냉각탑 2호기", "냉각탑 1호기는 매주 점검"),
])
def test_other_unit_or_name_does_not_confirm(code, evidence):
    assert not QueryPipeline._code_in_chunks(code, (_hit(evidence),))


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


# ISS-194 #85 리뷰 반영(P안): 한글 장비 이름은 '이름 말 + 종류 + 번호'로 나눠 비교한다.
@pytest.mark.parametrize("question,code", [
    # 띄어 쓴 이름 말도 코드에 담는다(최대 세 낱말)
    ("급수 펌프 2호기 정지 방법", "급수 펌프 2호기"),
    ("보조 급수 펌프 2호기 정지", "보조 급수 펌프 2호기"),
    ("A동 급수 펌프 2호기 점검", "급수 펌프 2호기"),
    # 가리키는 말·때를 나타내는 말·부사·묻는 말·조사나 어미로 끝나는 말은 이름이 아니다
    ("이펌프 2호기 정지 방법", "펌프 2호기"),
    ("해당 펌프 2호기 정지", "펌프 2호기"),
    ("어제 펌프 2호기가 멈췄어", "펌프 2호기"),
    ("어떻게 급수 펌프 2호기를 멈춰", "급수 펌프 2호기"),
    ("갑자기 급수펌프 2호기가 멈췄어", "급수펌프 2호기"),
    ("혹시 펌프 2호기 정지 방법", "펌프 2호기"),
    ("어제부터 급수펌프 2호기 소음", "급수펌프 2호기"),
    ("고장난 펌프 2호기 재가동", "펌프 2호기"),
    ("운전 중인 펌프 2호기 압력", "펌프 2호기"),
    ("정지된 펌프 2호기 재가동", "펌프 2호기"),
    ("이송펌프 2호기 정지", "이송펌프 2호기"),
    ("給水펌프 2호기 정지", "給水펌프 2호기"),
    # 질문의 줄바꿈은 띄어쓰기와 같다(코드가 글자 중간에서 잘리지 않음)
    ("급수\n펌프 2호기 정지", "급수\n펌프 2호기"),
])
def test_question_code_takes_name_words_but_not_pointing_words(question, code):
    from ondevice_rag.ragcore.analysis.query_metadata_extractor import QueryMetadataExtractor
    assert QueryMetadataExtractor().extract(question).unknown_codes == (code,)


def test_rule_alias_with_pointing_word_stays_known_but_name_word_makes_it_unknown():
    from ondevice_rag.ragcore.analysis.query_metadata_extractor import QueryMetadataExtractor
    extractor = QueryMetadataExtractor({"PUMP-01": ["펌프 1호기"]})
    assert extractor.extract("해당 펌프 1호기 압력").unknown_codes == ()
    assert extractor.extract("혹시 펌프 1호기 정지 방법").unknown_codes == ()
    assert extractor.extract("고장난 펌프 1호기 재가동").unknown_codes == ()
    # '펌프 제1호기'는 main처럼 코드로 뽑지 않는다
    assert extractor.extract("펌프 제1호기 정지").unknown_codes == ()
    # 남는 한계(보수 쪽): 이름 말이 붙으면 별칭이 있어도 모르는 코드로 보고 근거에서 확인한다
    assert extractor.extract("급수 펌프 1호기 압력").unknown_codes == ("급수 펌프 1호기",)


@pytest.mark.parametrize("code,evidence", [
    ("급수펌프 2호기", "급수 펌프 2호기는 정지 버튼을 누른다"),
    ("급수 펌프 2호기", "급수펌프 2호기는 정지 버튼을 누른다"),
    ("급수 펌프 2호기", "급수 펌프 2호기는 정지 버튼을 누른다"),
    ("보조 급수 펌프 2호기", "보조급수펌프 2호기는 정지 버튼을 누른다"),
    ("이송펌프 2호기", "이송 펌프 2호기는 정지 버튼을 누른다"),
    ("급수펌프 2호기", "점검 후 급수 펌프 2호기를 정지한다"),
    ("급수펌프 2호기", "B동 급수 펌프 2호기를 정지한다"),
    ("급수펌프 2호기", "급수　펌프 2호기를 정지한다"),
    ("급수펌프 2호기", "급수 펌프 2호기를 정지한다"),
    ("給水펌프 2호기", "給水 펌프 2호기를 정지한다"),
    ("급수\n펌프 2호기", "급수 펌프 2호기는 정지 버튼을 누른다"),
    ("급수펌프 2호기", "급수펌프(2호기)는 정지 버튼을 누른다"),
    ("급수펌프 2호기", "급수펌프\n2호기는 정지 버튼을 누른다"),
    # 근거의 줄바꿈을 넘긴 말이 질문의 이름 말과 똑같으면 같은 장비다
    ("보조 급수 펌프 2호기", "보조 급수\n펌프 2호기는 정지 버튼을 누른다"),
    ("긴급냉각수순환펌프 2호기", "긴급 냉각수 순환 펌프 2호기는 정지 버튼을 누른다"),
])
def test_name_words_glued_or_spaced_are_the_same_device(code, evidence):
    assert QueryPipeline._code_in_chunks(code, (_hit(evidence),))


@pytest.mark.parametrize("code,evidence", [
    # 이름 말 없는 질문은 이름 말 있는 근거로 확인하지 않는다(다른 펌프 2호기일 수 있다).
    # 붙여 쓴 근거는 main과 같고, 띄어 쓴 '급수 펌프 2호기'는 main이 확인하던 것을 이제 막는다
    ("펌프 2호기", "진공펌프 2호기는 정지 버튼을 누른다"),
    ("펌프 2호기", "냉각수펌프 2호기 점검"),
    ("펌프 2호기", "급수 펌프 2호기는 정지 버튼을 누른다"),
    ("펌프 2호기", "이송펌프 2호기는 정지 버튼을 누른다"),
    ("모터 3호기", "서보모터 3호기는 매월 점검한다"),
    ("펌프 2호기", "A펌프 2호기는 정지 버튼을 누른다"),
    ("펌프 2호기", "본펌프 2호기는 정지 버튼을 누른다"),
    # 이름 말이 다르면 다른 장비다
    ("진공 펌프 2호기", "급수 펌프 2호기는 정지 버튼을 누른다"),
    ("진공펌프 2호기", "급수 펌프 2호기는 정지 버튼을 누른다"),
    ("급수펌프 2호기", "보조 급수 펌프 2호기는 정지 버튼을 누른다"),
    ("보조 급수 펌프 2호기", "급수펌프 2호기는 정지 버튼을 누른다"),
    ("보조펌프 2호기", "메인 펌프 2호기는 정지 버튼을 누른다"),
    ("보조 냉각수 순환 펌프 2호기", "긴급 냉각수 순환 펌프 2호기는 정지 버튼을 누른다"),
    ("진공펌프 2호기", "급수　펌프 2호기는 정지 버튼을 누른다"),
    ("진공펌프 2호기", "급수 펌프 2호기는 정지 버튼을 누른다"),
    ("진공펌프 2호기", "급수\n\n펌프 2호기는 정지 버튼을 누른다"),
    ("진공펌프 2호기", "급수\r\n펌프 2호기는 정지 버튼을 누른다"),
    # 조사처럼 끝나는 이름 말('하수도'·'여과'·'유도')과 '…의' 앞말은 다른 장비일 수 있다
    ("급수펌프 2호기", "하수도 펌프 2호기는 정지 버튼을 누른다"),
    ("급수펌프 2호기", "여과 펌프 2호기는 정지 버튼을 누른다"),
    ("서보모터 2호기", "유도 모터 2호기는 정지 버튼을 누른다"),
    ("진공펌프 2호기", "급수 계통의 펌프 2호기는 정지 버튼을 누른다"),
    ("급수펌프 2호기", "본펌프 2호기는 정지 버튼을 누른다"),
    ("서펌프 2호기", "동펌프 2호기는 정지 버튼을 누른다"),
    ("급수펌프 2호기", "해당펌프 2호기는 정지 버튼을 누른다"),
    ("펌프 2호기", "펌프 제12호기는 매월 점검한다"),
    ("펌프 2호기", "모터 2호기는 정지 버튼을 누른다"),
    # 숫자로 시작하는 한글 코드 앞에는 '제'만 붙을 수 있다
    ("2호기 펌프", "급수2호기 펌프 점검"),
])
def test_device_with_other_or_missing_name_words_is_not_confirmed(code, evidence):
    assert not QueryPipeline._code_in_chunks(code, (_hit(evidence),))


@pytest.mark.parametrize("evidence", [
    "펌프 2호기는 정지 버튼을 누른다",
    "점검 후 펌프 2호기를 정지한다",
    "압력이 떨어지면 펌프 2호기를 정지한다",
    "운전 중인 펌프 2호기를 정지한다",
    "해당펌프 2호기는 정지 버튼을 누른다",
    "A동 펌프 2호기는 정지 버튼을 누른다",
    "3층 펌프 2호기는 정지 버튼을 누른다",
    "펌프 제2호기는 매월 점검한다",
    "먼저 펌프 2호기를 정지한다",
    "반드시 펌프 2호기를 정지한 뒤 밸브를 닫는다",
    "점검 후　펌프 2호기를 정지한다",
    "운전 절차\n펌프 2호기를 정지한다",
    "펌프-2호기는 정지 버튼을 누른다",
    "펌프_2호기는 정지 버튼을 누른다",
    "정지 대상: 펌프 (2호기)",
    "급수\r펌프 2호기는 정지 버튼을 누른다",
    "①펌프 2호기를 정지한다",
    "가" * 70 + "펌프 2호기를 정지한다",
])
def test_code_without_name_words_is_confirmed_by_mention_without_name_words(evidence):
    assert QueryPipeline._code_in_chunks("펌프 2호기", (_hit(evidence),))


@pytest.mark.parametrize("evidence,confirmed", [
    # 이름 말 있는 질문은, 이름 말이 확실히 없는 근거로 확인한다. 같은 종류·번호(단위·순서 무관)에 다른 이름 말이나
    # 확실하지 않은 앞말이 근거 어디에도 없어야 한다
    (("펌프 1호기는 정지 버튼을 누른다",), True),
    (("점검 후 펌프 1호기를 정지한다",), True),
    (("먼저 펌프 1호기를 정지한다",), True),
    (("정지 순서. 펌프 1호기를 먼저 정지한다",), True),
    (("정지 대상: 펌프 1호기",), True),
    (("정지 대상: 펌프 (1호기)",), True),
    (("펌프 1호기(2023년 교체)는 정지 버튼을 누른다",), True),
    (("펌프 1호기(P-101)는 정지 버튼을 누른다",), True),
    (("펌프 1호기는 정지 버튼을 누른다", "급수펌프 1호기는 매월 점검한다"), True),
    (("펌프 1호기는 정지 버튼을 누른다", "1호기 급수펌프 사양"), True),
    (("펌프 1호기는 정지 버튼을 누른다", "11호기 진공펌프 사양"), True),
    (("1호기 급수펌프 사양",), True),
    # 줄 첫머리 제목이 그 종류를 질문과 같은 이름으로만 부르면, 이름 말 없는 언급도 그 장비다
    (("■ 급수펌프 운전\n1) 펌프 1호기를 정지한다",), True),
    (("급수펌프 정지 절차\n밸브를 닫고 펌프 1호기를 정지한다",), True),
    (("3.2 급수 펌프 정지\n이 펌프 1호기는 정지 버튼을 누른다",), True),
    (("진공펌프 정지 절차: 펌프 1호기를 정지한다",), False),
    (("진공펌프 운전 방법. 펌프 1호기를 정지한다",), False),
    # 제목이 아니거나, 언급에 다른 장비 표시('…의', 괄호, 영문·숫자 섞인 말)가 붙으면 제목으로 확인하지 않는다
    (("본 장비는 급수펌프 배관에 연결된다.\n1) 펌프 1호기를 정지한다",), False),
    (("급수펌프 정지 후 진공 라인에서 펌프 1호기를 분리한다",), False),
    (("급수펌프 정지 후 진공 라인에서 펌프 1호기 분리",), False),
    (("점검 후 급수펌프 배관 연결\n1) 펌프 1호기를 정지한다",), False),
    (("■ 급수펌프실 점검\n1) 펌프 1호기를 정지한다",), False),
    (("■ 급수펌프 2호기 점검\n1) 펌프 1호기를 정지한다",), False),
    (("■ 급수펌프\n1) 펌프 1호기를 정지한다",), True),
    (("■ 급수펌프 정지 절차.\n1) 펌프 1호기를 정지한다",), True),
    (("가. 급수 펌프\n(1) 펌프 1호기를 정지한다",), True),
    (("■ 급수펌프 운전\n1) 흡입 밸브를 연다.\n2) 펌프 1호기를 기동한다.",), True),
    (("급수펌프 정지 후 진공 라인을 닫는다.\n펌프 1호기는 정지 버튼을 누른다",), False),
    (("1. 급수펌프 및 진공펌프\n1) 펌프 1호기를 정지한다",), False),
    # 제목 아래에 다른 절이 오면 그 절이 언급을 다스린다
    (("■ 급수펌프 운전\n1) 흡입 밸브를 연다.\n■ 진공 장치\n1) 펌프 1호기를 정지한다.",), False),
    (("3.1 급수펌프\n흡입 밸브 점검\n3.2 냉각수 계통\n- 펌프 1호기를 정지한다.",), False),
    (("■ 급수펌프 운전\n2. 보일러\n1) 펌프 1호기의 전원을 차단한다.",), False),
    # 제목은 바로 아랫줄과, 거기서 이어지는 항목 줄('1)'·'(1)'·'-' 등)만 다스린다
    (("급수펌프 정지 절차\n1) 흡입 밸브를 닫는다.\n진공 장치 정지 절차\n1) 펌프 1호기를 정지한다.",), False),
    (("■ 급수펌프 운전\n1) 흡입 밸브를 연다.\n[진공 장치]\n1) 펌프 1호기를 정지한다.",), False),
    (("■ 급수펌프 운전\n2.보일러\n1) 펌프 1호기를 정지한다.",), False),
    (("급수펌프\n진공 장치 연동\n펌프 1호기를 정지한다.",), False),
    (("■ 급수펌프 운전\n- 진공 장치\n  펌프 1호기를 정지한다.",), False),
    (("■ 급수펌프 운전\n표 1. 진공 장치 목록\n펌프 1호기 | 진공 | 3kW",), False),
    (("급수펌프실에 설치된 펌프 1호기는 배수용이다",), False),
    (("■ 급수펌프 점검\n진공 계통의 펌프 1호기는 별도 절차를 따른다",), False),
    (("■ 급수펌프 점검\n펌프 1호기(진공용)는 별도 절차를 따른다",), False),
    (("급수펌프 정지 후 펌프 (1호기, 진공용)를 분리한다",), False),
    (("급수펌프 2호기와 펌프 1호기(진공용)는 별도로 정지한다",), False),
    (("급수펌프 2호기, 하수도 펌프 1호기 점검 일정",), False),
    (("급수펌프 2호기 및 A동 펌프 1호기 점검",), False),
    (("급수펌프 2호기가 정지하면 진공 장치의 펌프 1호기를 기동한다",), False),
    # 숫자 먼저로 읽을 때 앞 장비의 번호와 뒤 장비의 이름을 잇지 않는다
    (("장비 목록: 진공펌프 1호기 급수펌프 2호기 냉각수펌프 3호기",), False),
    (("진공펌프 1호기-급수펌프 2호기 순으로 기동한다",), False),
    (("진공펌프" + " " * 15 + "1호기 급수펌프 2호기",), False),
    # 확실하지 않은 앞말
    (("이 펌프 1호기는 정지 버튼을 누른다",), False),
    (("압력이 떨어지면 펌프 1호기를 정지한다",), False),
    (("밸브를 닫고 펌프 1호기를 정지한다",), False),
    (("수동으로 펌프 1호기를 정지한다",), False),
    (("급수를 공급하는 펌프 1호기는 정지 버튼을 누른다",), False),
    (("급수 계통에서 펌프 1호기를 분리한다",), False),
    (("점검이 끝나면,펌프 1호기를 정지한다",), False),
    (("진공펌프 3호기, 펌프 1호기 정지 절차",), False),
    (("펌프 1호기(진공용)는 정지 버튼을 누른다",), False),
    (("정지 대상: 펌프 (1호기, 진공용)",), False),
    (("가" * 70 + "펌프 1호기를 정지한다",), False),
    (("나" * 70 + " 펌프 1호기를 정지한다",), False),
    (("먼저" + " " * 70 + "펌프 1호기를 정지한다",), False),
    # 뒤로 보는 범위(64자) 끝에서 잘린 공백·낱말은 앞을 모르므로 확실하지 않다
    (("정지." + " " * 64 + "펌프 1호기를 정지한다",), False),
    (("가" * 70 + "부터 펌프 1호기를 정지한다",), False),
    (("운전 절차\n펌프 1호기를 정지한다",), False),
    (("■ 진공펌프 운전\n1) 펌프 1호기를 정지한다",), False),
    (("펌프 1호기는 정지 버튼을 누른다", "진공펌프 1호기는 매월 점검한다"), False),
    (("펌프 1호기는 정지 버튼을 누른다", "진공 펌프 1호기는 매월 점검한다"), False),
    (("펌프 1호기는 정지 버튼을 누른다", "진공펌프 1호는 매월 점검한다"), False),
    (("펌프 1호기는 정지 버튼을 누른다", "1호기 진공펌프 사양"), False),
    (("펌프 1호기는 정지 버튼을 누른다", "하수도 펌프 1호기는 매월 점검한다"), False),
    (("펌프 2호기는 정지 버튼을 누른다",), False),
])
def test_named_code_and_mentions_without_name_words(evidence, confirmed):
    hits = tuple(_hit(text) for text in evidence)
    assert QueryPipeline._code_in_chunks("급수펌프 1호기", hits) is confirmed


@pytest.mark.parametrize("question,evidence,answered", [
    # #85 리뷰에서 나온 경우(main 동작으로 돌아가거나 고쳐짐)
    ("펌프 2호기 정지 방법", "진공펌프 2호기는 정지 버튼을 누른다", False),
    ("급수 펌프 2호기 정지 방법", "진공펌프 2호기는 정지 버튼을 누른다", False),
    ("모터 3호기 점검", "서보모터 3호기는 매월 점검한다", False),
    ("급수펌프 2호기 정지 방법", "급수 펌프 2호기는 정지 버튼을 누른다", True),
    ("급수펌프 1호기 정지", "펌프 1호기는 정지 버튼을 누른다", True),
    ("이펌프 2호기 정지 방법", "펌프 2호기는 정지 버튼을 누른다", True),
    # main이 답하던 다른 장비('진공펌프' 질문, '급수 펌프' 근거)
    ("진공펌프 2호기 정지 방법", "급수 펌프 2호기는 정지 버튼을 누른다", False),
])
def test_review_cases_in_complete_query_pipeline(question, evidence, answered):
    outcome = _run(question, evidence)
    if answered:
        assert outcome.status is QueryStatus.ANSWERED
    else:
        assert outcome.status is QueryStatus.ABSTAINED
        assert outcome.abstain.reason is AbstainReason.NO_RESULT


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


# ISS-195 ② (N5 앞쪽): 1차 근거 신뢰도가 VERY_LOW면 보류하는 query_pipeline.py의 분기.
# 기본 ProcessingModeSelector도 VERY_LOW면 ABSTAIN을 내므로, 기본 조립으로는 이 분기를 지워도
# 모든 시험이 통과한다. 그래서 VERY_LOW에도 답하려는 선택기를 넣어 파이프라인 자체의 분기만 본다.
class _SpyModeSelector:
    def __init__(self, mode):
        self.mode = mode
        self.confidence_levels = []

    def select_mode(self, risk_level, confidence_level, resource_level=None):
        self.confidence_levels.append(confidence_level)
        return self.mode


class _CountingEngine(FakeEngine):
    def __init__(self):
        self.calls = 0

    def generate(self, prompt, options):
        self.calls += 1
        return super().generate(prompt, options)


def _run_with_selector(mode, similarity, question="냉각수 압력 기준"):
    store = FakeStore([replace(_chunk(1, "A", "냉각수 압력은 150 kPa 이하로 유지한다"),
                               similarity=similarity)])
    selector = _SpyModeSelector(mode)
    engine = _CountingEngine()
    with TemporaryDirectory() as folder:
        pipeline = QueryPipeline(embedder=FakeEmbedder(), vector_store=store, engine=engine,
                                 mode_selector=selector, log_writer=QueryLogWriter(folder))
        outcome = pipeline.run(question, _scope())
        log = json.loads(next((Path(folder) / "logs").glob("query-*.jsonl")).read_text(encoding="utf-8"))
    return outcome, selector, store, engine, log


@pytest.mark.parametrize("mode,question,decision_reason", [
    (ProcessingMode.NORMAL, "냉각수 압력 기준", None),
    (ProcessingMode.ECO, "냉각수 압력 기준", None),
    (ProcessingMode.SAFE, "냉각수 압력 기준", None),
    # 근거에 없는 모르는 코드(AL05 같은 경보 코드)는 NORMAL을 SAFE로 올리지만, VERY_LOW 보류가 그보다 우선한다
    (ProcessingMode.NORMAL, "AL05 경보 조치 방법", "UNKNOWN_CODE_MISSING_IN_FIRST_EVIDENCE"),
])
def test_very_low_first_confidence_abstains_whatever_the_selector_picks(mode, question, decision_reason):
    """N5 front: a VERY_LOW first result abstains before generation or the SAFE search."""
    outcome, selector, store, engine, log = _run_with_selector(mode, 0.05, question)
    # 전제: 1차 신뢰도가 VERY_LOW이고, AL05 경우는 모르는 코드 분기를 실제로 지난다
    assert selector.confidence_levels == [ConfidenceLevel.VERY_LOW]
    assert log["mode"]["decision_reason"] == decision_reason
    assert outcome.status is QueryStatus.ABSTAINED
    assert outcome.abstain.reason is AbstainReason.LOW_CONFIDENCE
    assert len(store.calls) == 1  # SAFE의 2차 검색으로 넘어가지 않음
    assert engine.calls == 0


@pytest.mark.parametrize("mode,similarity,confidence", [
    (ProcessingMode.NORMAL, 0.95, ConfidenceLevel.MEDIUM),
    # 기본 선택기라면 LOW를 SAFE로 보낸다. 파이프라인 자체는 VERY_LOW에서만 보류한다
    (ProcessingMode.NORMAL, 0.5, ConfidenceLevel.LOW),
    (ProcessingMode.ECO, 0.95, ConfidenceLevel.MEDIUM),
])
def test_selector_mode_is_kept_when_first_confidence_is_not_very_low(mode, similarity, confidence):
    """Control: above VERY_LOW the pipeline keeps the selector's mode, so only VERY_LOW abstains."""
    outcome, selector, store, engine, log = _run_with_selector(mode, similarity)
    assert selector.confidence_levels == [confidence]
    assert outcome.status is QueryStatus.ANSWERED
    assert outcome.processing_mode.value == mode.value
    assert len(store.calls) == 1
    assert engine.calls == 1
