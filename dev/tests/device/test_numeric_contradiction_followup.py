"""수치 모순 관문 후속 시험 (ISS-201~203): 구간·한쪽 경계 근거, 질문 값 되짚기, 붙여 쓴 복합 시간."""
from __future__ import annotations

from pathlib import Path

import pytest

from ondevice_rag.device.verification.grounding_checker import GroundingChecker
from ondevice_rag.ragcore.analysis.rule_loader import latest_rules_path, load_rules
from ondevice_rag.ragcore.domain.enums import ProcessingMode
from ondevice_rag.ragcore.domain.objects import GeneratedAnswer, RetrievedChunk, SourceRef

RULES = load_rules(latest_rules_path(Path(__file__).resolve().parents[3] / "rules"))


def make_checker() -> GroundingChecker:
    return GroundingChecker(equipment_dictionary=RULES.get("equipment"), measured_terms=RULES.get("measured_terms"),
                            qualifier_groups=RULES.get("numeric_qualifier_groups"))


def make_answer(text: str, seed: int | None = 42) -> GeneratedAnswer:
    return GeneratedAnswer(text=text, sources=(SourceRef(1, "m", "1", 1, "s", "c"),), mode=ProcessingMode.NORMAL, k=1,
                           model_id="qwen", prompt="p", token_logprobs=(-0.05,), seed=seed)


def make_chunk(text: str) -> RetrievedChunk:
    return RetrievedChunk(chunk_id="c", doc_id=1, doc_name="m", version="1", page=1, section="s", access_level=1,
                          equipment="", text=text, similarity=0.9)


def contradictions(evidence: str, answer: str, question: str = ""):
    return make_checker().contradictions(make_answer(answer), [make_chunk(evidence)], question)


# ---------------------------------------------------------------- ISS-201: 항목 이름이 붙은 한쪽 경계 근거(항목 비교)

@pytest.mark.parametrize(("evidence", "answer"), [
    ("운전 압력은 300 kPa 이하로 유지한다.", "운전 압력은 250 kPa입니다 [1]."),
    ("운전 압력은 최소 100 kPa 이상이다.", "운전 압력은 120 kPa입니다 [1]."),
    ("대기 시간은 최소 10분 이상이다.", "대기 시간은 20분입니다 [1]."),
    ("대기 시간은 5분 이내이다.", "대기 시간은 3분입니다 [1]."),
])
def test_항목_이름이_붙은_한쪽_경계_안의_값은_모순이_아니다(evidence, answer):
    assert contradictions(evidence, answer) == ()


@pytest.mark.parametrize(("evidence", "answer"), [
    ("운전 압력은 300 kPa 이하로 유지한다.", "운전 압력은 400 kPa입니다 [1]."),
    ("운전 압력은 최소 100 kPa 이상이다.", "운전 압력은 80 kPa입니다 [1]."),
    ("대기 시간은 5분 이내이다.", "대기 시간은 10분입니다 [1]."),
])
def test_항목_이름이_붙은_한쪽_경계_밖의_값은_모순이다(evidence, answer):
    assert contradictions(evidence, answer) != ()


def test_항목에_점_값이_섞여_있으면_한쪽_경계로_보지_않는다():
    # 같은 항목에 점 값(300 kPa)과 경계(300 kPa 이하)가 함께 있으면 경계는 인정하지 않는다
    assert contradictions("운전 압력은 300 kPa로 유지한다. 운전 압력은 200 kPa 이하일 때 안전하다.",
                          "운전 압력은 250 kPa입니다 [1].") != ()


# ---------------------------------------------------------------- ISS-201: 구간·한쪽 경계 근거

@pytest.mark.parametrize(("evidence", "answer"), [
    ("대기 시간은 30초 이상 60초 이하이다.", "45초 기다립니다 [1]."),
    ("대기 시간은 30초 이상 60초 이하이다.", "30~60초 기다립니다 [1]."),
    ("운전 압력은 100 kPa 이상 150 kPa 이하이다.", "운전 압력은 100~150 kPa입니다 [1]."),
    ("정지 후 최소 30분 이상 둔다.", "1시간 둡니다 [1]."),
    ("정지 후 5분 이내 확인한다.", "3분 뒤에 확인합니다 [1]."),
])
def test_구간과_경계_안의_값은_모순이_아니다(evidence, answer):
    assert contradictions(evidence, answer) == ()


@pytest.mark.parametrize(("evidence", "answer"), [
    ("정지 후 최소 30분 이상 둔다.", "10분 둡니다 [1]."),
    ("정지 후 5분 이내 확인한다.", "10분 뒤에 확인합니다 [1]."),
    ("대기 시간은 30초 이상 60초 이하이다.", "90초 기다립니다 [1]."),
])
def test_구간과_경계_밖의_값은_모순(evidence, answer):
    assert contradictions(evidence, answer)


def test_경계가_다른_항목의_시간_값을_덮지_않는다():
    evidence = "정지 후 최소 10분 이상 기다린 뒤, 필터는 500시간마다 교체한다."
    assert contradictions(evidence, "250시간마다 교체합니다 [1].")
    assert contradictions(evidence, "500시간마다 교체합니다 [1].") == ()


def test_이내가_있어도_다른_문장의_값은_점으로_비교한다():
    evidence = "정지 후 5분 이내 확인한다. 다른 경우에는 60초 기다린다."
    assert contradictions(evidence, "30초 기다립니다 [1].")
    assert contradictions(evidence, "60초 기다립니다 [1].") == ()


# ---------------------------------------------------------------- ISS-202: 질문 값 되짚기

FILTER = "필터는 500시간마다 교체한다."
Q1000 = "1000시간마다 교체하면 되나요?"


def test_질문의_틀린_값을_네로_되짚으면_모순():
    assert contradictions(FILTER, "네, 1000시간마다 교체하면 됩니다 [1].", Q1000)


def test_근거_값으로_바로잡는_답은_모순이_아니다():
    assert contradictions(FILTER, "아니요, 500시간마다 교체해야 합니다 [1].", Q1000) == ()


def test_질문의_값을_부정하는_말은_모순이_아니다():
    assert contradictions(FILTER, "아니요, 1000시간마다 하면 안 됩니다 [1].", Q1000) == ()


def test_다른_문장의_평가하는_말은_구제하지_못한다():
    answer = "네, 1000시간마다 하면 됩니다. 온도가 높으면 더 자주 하세요 [1]."
    assert contradictions(FILTER, answer, Q1000)


def test_질문_값이_근거와_맞으면_모순이_아니다():
    assert contradictions(FILTER, "네, 500시간마다입니다 [1].", "500시간마다 교체하나요?") == ()


def test_근거에_같은_단위_값이_없으면_질문_값_되짚기는_모순이_아니다():
    assert contradictions("필터를 교체한다.", "네, 1000시간마다입니다 [1].", Q1000) == ()


PRESSURE = "토출 압력은 300 kPa로 유지한다."
QPRESSURE = "토출 압력을 500 kPa로 하면 되나요?"


def test_측정_항목_이름이_붙은_값도_되짚는다():
    assert contradictions(PRESSURE, "네, 토출 압력은 500 kPa로 하면 됩니다 [1].", QPRESSURE)


def test_측정_항목_값을_바로잡으며_질문_값을_언급하면_모순이_아니다():
    assert contradictions(PRESSURE, "토출 압력은 300 kPa이며 500 kPa는 넘습니다 [1].", QPRESSURE) == ()


# ---------------------------------------------------------------- ISS-203: 붙여 쓴 복합 시간

def test_붙여_쓴_복합_시간이_같으면_모순이_아니다():
    assert contradictions("1시간 30분마다 점검한다.", "1시간30분마다 점검합니다 [1].") == ()


def test_붙여_쓴_복합_시간의_앞_조각만_쓰면_모순():
    assert contradictions("1시간30분마다 점검한다.", "1시간마다 점검합니다 [1].")


# ---------------------------------------------------------------- 변이 시험으로 보강한 시험 (mut_x9)

def test_구간의_한_끝만_항목_비교를_통과하면_건너뛰지_않는다():
    # 100 kPa는 항목 비교가 통과시켰지만 구간 100~200 kPa의 높은 끝은 근거에 없다
    found = contradictions("토출 압력은 100 kPa이다.", "토출 압력은 100 kPa이고 허용은 100~200 kPa입니다 [1].")
    assert any(c.term == "" for c in found)       # 규칙 T의 모순(구간 토큰)도 있어야 한다


def test_근거로_뒷받침되는_다른_값을_함께_말하면_질문_값_되짚기가_아니다():
    answer = "500시간마다 교체합니다. 1000시간마다는 해당 사항이 없습니다 [1]."
    assert contradictions(FILTER, answer, Q1000) == ()


def test_않이_들어간_문장은_질문_값을_평가하는_것():
    assert contradictions(FILTER, "1000시간마다 교체하지 않습니다 [1].", Q1000) == ()


def test_아니오가_들어간_문장은_질문_값을_평가하는_것():
    assert contradictions(FILTER, "아니오, 1000시간마다는 해당 없음 [1].", Q1000) == ()


def test_앞_문장의_않은_다음_문장의_값을_구제하지_못한다():
    assert contradictions(FILTER, "가혹하지 않은 환경입니다. 네, 1000시간마다 교체합니다 [1].", Q1000)


def test_뒤_문장의_않은_앞_문장의_값을_구제하지_못한다():
    assert contradictions(FILTER, "네, 1000시간마다 교체합니다. 사용 환경은 가혹하지 않습니다 [1].", Q1000)


def test_항목_비교_질문_값을_평가하는_말만_있으면_구제한다():
    assert contradictions(PRESSURE, "토출 압력 500 kPa는 한계를 넘습니다 [1].", QPRESSURE) == ()


def test_항목_비교_다른_항목의_같은_값이_통과해도_구제가_아니다():
    evidence = "토출 압력은 500 kPa이고 흡입 압력은 300 kPa이다."
    answer = "토출 압력은 500 kPa이고 흡입 압력은 500 kPa입니다 [1]."
    assert contradictions(evidence, answer, "흡입 압력을 500 kPa로 해도 되나요?")


# ---------------------------------------------------------------- 같은 단위의 경계가 여럿이면 모두 만족해야 한다(#92 검토)

TWO_BOUNDS = "운전 온도는 60 ℃ 이상이어야 한다. 운전 온도는 80 ℃ 이하로 유지한다."


def test_두_경계_밖의_값은_모순이다():
    assert contradictions(TWO_BOUNDS, "운전 온도는 100 ℃입니다 [1].") != ()
    assert contradictions(TWO_BOUNDS, "운전 온도는 40 ℃입니다 [1].") != ()


def test_두_경계_안의_값은_모순이_아니다():
    assert contradictions(TWO_BOUNDS, "운전 온도는 70 ℃입니다 [1].") == ()
    assert contradictions(TWO_BOUNDS, "60 ℃에서 80 ℃ 사이로 운전합니다 [1].") == ()


def test_이름_없는_값도_두_경계를_모두_본다():
    evidence = "최소 10분 이상 기다린다. 전체 대기는 30분 이내로 한다."
    assert contradictions(evidence, "40분 기다립니다 [1].") != ()
    assert contradictions(evidence, "20분 기다립니다 [1].") == ()


def test_알려진_한계_서로_다른_항목의_경계가_섞이면_맞는_답도_모순이다():
    # 설계서 6.4절 한계. 틀린 값을 통과시키지 않는 쪽을 골랐다. 항목별로 경계를 나누게 되면 이 시험을 뒤집는다
    assert contradictions("예열은 최소 10분 이상, 냉각은 5분 이내이다.", "예열은 20분입니다 [1].") != ()


def test_한글_뒤_장비_이름은_단위값으로_대조하지_않는다():
    assert contradictions("1번 펌프 A계열을 정지한다. 대기 시간은 10분이다.", "펌프1A를 정지하고 10분 기다립니다 [1].") == ()


# ---------------------------------------------------------------- 사례 점검에서 찾은 빈틈(#92 검토 2차)

@pytest.mark.parametrize(("evidence", "answer"), [
    ("대기 시간은 10분이며 최대 30분까지 늘릴 수 있다.", "최대 30분까지 기다릴 수 있습니다 [1]."),
    ("경고 압력은 200~300 kPa이고, 350 kPa 이상이면 정지한다.", "350 kPa 이상이면 정지합니다 [1]."),
    ("최소 10분 이상 예열하고 냉각은 30분 한다.", "최소 10분 예열합니다 [1]."),
    ("예열은 10분이고 작업은 5분 이내에 끝낸다.", "작업은 5분 이내에 끝냅니다 [1]."),
    ("정지 후 최소 20분 이상 식히고 점검은 10분 한다.", "20분 이상 식힙니다 [1]."),
])
def test_점이_섞여_있어도_근거_경계의_끝값을_되풀이한_답은_모순이_아니다(evidence, answer):
    # 근거에 점 값이 하나라도 있으면 경계를 통째로 빼던 회귀(main에서는 통과하던 맞는 답이 모순이 됐다)
    assert contradictions(evidence, answer) == ()


def test_경계_끝값이_아닌_값은_점이_섞여_있으면_여전히_모순이다():
    assert contradictions("최소 10분 이상 예열하고 냉각은 30분 한다.", "예열은 5분입니다 [1].") != ()
    assert contradictions("대기 시간은 10분이며 최대 30분까지 늘릴 수 있다.", "20분 기다립니다 [1].") != ()


@pytest.mark.parametrize(("evidence", "answer"), [
    ("정격 전압은 AC220V이다.", "정격 전압은 AC 220V입니다 [1]."),
    ("정격 전압은 AC 220 V이다.", "정격 전압은 AC220V입니다 [1]."),
    ("제어 전원은 DC24V이다.", "제어 전원은 DC 24 V입니다 [1]."),
    ("제어 전원은 PLC24V 입력이다.", "제어 전원은 24 V입니다 [1]."),     # 근거 쪽은 영문자 뒤 값도 뒷받침으로 읽는다
])
def test_영문_접두가_붙은_전압은_띄어_써도_같은_값이다(evidence, answer):
    assert contradictions(evidence, answer) == ()


def test_영문_접두가_붙은_전압도_값이_틀리면_모순이다():
    assert contradictions("정격 전압은 AC220V이다.", "정격 전압은 AC380V입니다 [1].") != ()
    assert contradictions("정격 전압은 AC 220 V이다.", "정격 전압은 AC380V입니다 [1].") != ()


def test_영문자에_붙은_근거_값은_경계만_있는_근거를_점이_섞인_근거로_바꾸지_않는다():
    # 'PLC24V'는 뒷받침으로만 읽는다. 점·경계 분류에 들어가면 '최대 30 V 이하'의 경계 뜻이 꺼져 맞는 답 28 V가 모순이 된다
    assert contradictions("PLC24V 입력 후 최대 30 V 이하로 유지한다.", "28 V로 유지합니다 [1].") == ()
    assert contradictions("PLC24V 입력 후 최대 30 V 이하로 유지한다.", "40 V로 유지합니다 [1].") != ()
    assert contradictions("PLC24V 입력 후 최대 30 V 이하로 유지한다.", "24 V로 유지합니다 [1].") == ()   # 뒷받침은 그대로


# ---------------------------------------------------------------- 조건의 문턱은 경계가 아니다(#92 검토 3차)

@pytest.mark.parametrize(("evidence", "answer"), [
    ("압력이 300 kPa 이상이면 운전을 정지한다.", "운전 압력은 350 kPa입니다 [1]."),
    ("온도가 80 ℃ 이상이면 경보가 울린다.", "120 ℃에서 운전하면 됩니다 [1]."),
    ("전압이 200 V 미만이면 기동하지 않는다.", "150 V에서도 기동합니다 [1]."),
    ("배터리 전압이 10 V 이하가 되면 교체한다.", "전압이 5 V가 되면 교체합니다 [1]."),
    ("유휴 상태가 30분 이상 지속되면 절전 모드로 들어간다.", "유휴 2시간 뒤 절전 모드로 들어갑니다 [1]."),
    ("온도가 90 ℃를 초과하면 정지한다. 온도가 90 ℃ 초과일 때 경보.", "100 ℃에서 운전합니다 [1]."),
])
def test_조건의_문턱을_넘은_값은_모순이다(evidence, answer):
    # 'X 이상이면 정지'는 허용 범위가 아니라 문턱이다. 경계로 보면 문턱을 넘은 값이 뒷받침됐다(main은 잡던 회귀)
    assert contradictions(evidence, answer) != ()


@pytest.mark.parametrize(("evidence", "answer"), [
    ("압력이 300 kPa 이상이면 운전을 정지한다.", "300 kPa 이상이면 정지합니다 [1]."),
    ("배터리 전압이 10 V 이하가 되면 교체한다.", "10 V 이하가 되면 교체합니다 [1]."),
    ("유휴 상태가 30분 이상 지속되면 절전 모드로 들어간다.", "30분 이상 지속되면 절전 모드로 들어갑니다 [1]."),
])
def test_조건의_문턱_값을_되풀이한_답은_모순이_아니다(evidence, answer):
    assert contradictions(evidence, answer) == ()


def test_조건이_아닌_경계는_그대로_경계다():
    assert contradictions("운전 압력은 300 kPa 이하로 유지한다.", "운전 압력은 250 kPa입니다 [1].") == ()
    assert contradictions("최소 30분 이상 건조한다.", "1시간 건조합니다 [1].") == ()


def test_합격_기준으로_쓴_조건은_허용_범위다():
    assert contradictions("배터리 전압이 12 V 이상이면 정상이다.", "배터리 전압은 12.6 V입니다 [1].") == ()
    assert contradictions("배터리 전압이 12 V 이상이면 정상이다.", "배터리 전압은 10 V입니다 [1].") != ()


# ---------------------------------------------------------------- ISS-207: 문턱·금지 표현

@pytest.mark.parametrize(("evidence", "answer"), [
    ("온도가 80 ℃ 이상에서는 운전을 정지한다.", "운전 온도는 90 ℃입니다 [1]."),
    ("온도 80 ℃ 이상 시에는 정지한다.", "90 ℃에서 운전합니다 [1]."),
    ("정지 후 5분 이내 재기동 금지.", "3분 뒤 재기동하면 됩니다 [1]."),
    ("토출 압력 300 kPa 이상 경보.", "토출 압력은 350 kPa입니다 [1]."),
    ("12 V 이하이면 정상이 아니다.", "전압 10 V이면 정상입니다 [1]."),
    ("50 ℃ 이상이 3초 이상 지속되면 정지한다.", "90 ℃에서 운전합니다 [1]."),
    ("100 kPa 이상 150 kPa 이하이면 경고를 낸다.", "130 kPa에서 운전합니다 [1]."),
    ("압력 100~150 kPa이면 경보를 낸다.", "압력 130 kPa에서 운전합니다 [1]."),
    ("압력 100~150 kPa이면 경보를 낸다.", "130 kPa에서 운전합니다 [1]."),
])
def test_문턱_금지_표현의_값을_넘은_답은_모순이다(evidence, answer):
    assert contradictions(evidence, answer)


@pytest.mark.parametrize(("evidence", "answer"), [
    ("압력 100~150 kPa이면 경보를 낸다.", "압력이 150 kPa이면 경보가 납니다 [1]."),
    ("온도가 80 ℃ 이상에서는 운전을 정지한다.", "80 ℃ 이상이면 정지합니다 [1]."),
    ("60 ℃ 이하에서 사용하고 초과하면 정지한다.", "50 ℃에서 사용할 수 있습니다 [1]."),
    ("300 kPa 이하로 유지(초과 시 경보 발생).", "250 kPa로 운전합니다 [1]."),
    ("100 kPa 이상 150 kPa 이하이면 정상이다.", "130 kPa에서 운전합니다 [1]."),
    ("운전 압력은 100~150 kPa이다.", "운전 압력은 130 kPa입니다 [1]."),
])
def test_허용_범위와_문턱_끝값은_그대로_통과한다(evidence, answer):
    assert contradictions(evidence, answer) == ()


# ---------------------------------------------------------------- ISS-208: 맞장구 답 구제 조건

LIMIT300 = "압력은 300 kPa 이하로 유지한다."
Q350 = "350 kPa로 운전해도 되나요?"


@pytest.mark.parametrize("answer", [
    "네, 350 kPa를 넘지 않게 운전하면 됩니다 [1].",
    "350 kPa를 넘으면 안 됩니다 [1].",
    "네, 350 kPa 미만으로 운전하면 됩니다 [1].",
    "350 kPa를 초과하지 말고 운전하세요 [1].",
])
def test_질문_값을_한계로_받아들이는_답은_모순이다(answer):
    assert contradictions(LIMIT300, answer, Q350)


@pytest.mark.parametrize("answer", [
    "350 kPa는 한계를 넘습니다 [1].",
    "350 kPa로 운전하면 안 됩니다 [1].",
    "350 kPa가 아니라 300 kPa 이하로 운전하세요 [1].",
])
def test_질문_값을_평가하거나_바로잡는_답은_모순이_아니다(answer):
    assert contradictions(LIMIT300, answer, Q350) == ()


FILTER_IDLE = "필터는 500시간마다 교체한다. 교체 후 30초간 공회전한다."


def test_상관없는_같은_단위_근거_값으로는_맞장구가_구제되지_않는다():
    found = contradictions(FILTER_IDLE, "네, 1000시간마다 교체하고 교체 후 30초간 공회전합니다 [1].", Q1000)
    assert [c.answer_value for c in found] == [3_600_000.0]


def test_가장_가까운_근거_값을_함께_말하면_구제된다():
    answer = "1000시간이 아니라 500시간마다 교체하고 교체 후 30초간 공회전합니다 [1]."
    assert contradictions(FILTER_IDLE, answer, Q1000) == ()


def test_항목_비교의_구제는_같은_항목_값만_센다():
    # 다른 항목(흡입 압력)의 맞는 값을 함께 말해도 토출 압력 맞장구는 구제되지 않는다
    evidence = "토출 압력은 300 kPa로 유지한다. 흡입 압력은 100 kPa이다."
    found = contradictions(evidence, "네, 토출 압력은 500 kPa로 하고 흡입 압력은 100 kPa입니다 [1].", QPRESSURE)
    assert any(c.answer_value == 500.0 for c in found)


# ---------------------------------------------------------------- ISS-209: AC·DC 접두 뒤 하이픈

@pytest.mark.parametrize(("evidence", "answer"), [
    ("전원은 DC-24V를 쓴다.", "전원은 DC 24V입니다 [1]."),
    ("전원은 AC-220V를 쓴다.", "전원은 AC 220V입니다 [1]."),
    ("PLC-24V 전원을 쓴다.", "전원은 24 V입니다 [1]."),
])
def test_하이픈으로_이은_AC_DC_접두_값은_띄어_쓴_값과_같다(evidence, answer):
    assert contradictions(evidence, answer) == ()


def test_하이픈으로_이은_접두_값도_틀리면_모순이다():
    assert contradictions("전원은 DC-24V를 쓴다.", "전원은 DC 12V입니다 [1].")


# ---------------------------------------------------------------- 변이 시험으로 보강한 시험 (ISS-207·208)

@pytest.mark.parametrize("answer", ["350 kPa는 안 돼요 [1].", "350 kPa는 안 된다 [1]."])
def test_안_돼_안_된다도_질문_값을_평가하는_말(answer):
    assert contradictions("운전 압력은 300 kPa이다.", answer, "350 kPa로 해도 되나요?") == ()


def test_항목_비교의_구제는_같은_맥락이라도_항목이_다르면_세지_않는다():
    evidence = "모터 회전수는 1500 rpm이다. 모터 속도는 1800 rpm이다."
    answer = "네, 모터 회전수는 2000 rpm으로 하고 모터 속도는 1800 rpm입니다 [1]."
    found = contradictions(evidence, answer, "모터 회전수를 2000 rpm으로 하면 되나요?")
    assert any(c.answer_value == 2000.0 for c in found)


def test_다른_단위의_문턱_구간은_항목_비교의_범위를_바꾸지_않는다():
    evidence = "운전 압력은 100~150 kPa이다. 냉각수가 100~150 ℃이면 경보한다."
    assert contradictions(evidence, "운전 압력은 120 kPa입니다 [1].") == ()


def test_문턱_구간은_두_끝이_모두_같아야_항목_비교에서_점이_된다():
    evidence = "운전 압력은 100~150 kPa이다. 120~150 kPa이면 경보한다."
    assert contradictions(evidence, "운전 압력은 110 kPa입니다 [1].") == ()


def test_가장_가까운_근거_값은_구간의_높은_끝까지_본다():
    # 1100시간과 가장 가까운 근거 값은 교체 주기 구간의 높은 끝(1000시간)이다. 1500시간 점검은 구제하지 못한다
    evidence = "교체 주기는 500~1000시간이다. 점검 주기는 1500시간이다."
    answer = "네, 1100시간마다 교체하고 1500시간마다 점검합니다 [1]."
    assert contradictions(evidence, answer, "1100시간마다 교체하면 되나요?")


# ---------------------------------------------------------------- ISS-210 ①: 거절하는 맞는 답

@pytest.mark.parametrize(("answer", "question"), [
    ("1000시간은 너무 깁니다 [1].", Q1000),
    ("10초는 너무 짧습니다 [1].", "10초 기다리면 되나요?"),
    ("10분으로는 부족합니다 [1].", "10분 기다리면 되나요?"),
    ("350 kPa는 위험합니다 [1].", Q350),
    ("350 kPa 운전은 금지됩니다 [1].", Q350),
    ("350 kPa는 사용 불가입니다 [1].", Q350),
])
def test_질문_값을_거절하는_답은_모순이_아니다(answer, question):
    evidence = "필터는 500시간마다 교체한다. 정지 후 30분 기다린다. 압력은 300 kPa 이하로 유지한다."
    assert contradictions(evidence, answer, question) == ()


def test_너무만으로는_평가하는_말이_아니다():
    assert contradictions(FILTER, "너무 걱정하지 마세요. 네, 1000시간마다 교체하면 됩니다 [1].", Q1000)


# ---------------------------------------------------------------- ISS-210 ②: 경계를 값으로만 짝짓지 않는다

def test_같은_값의_점이_있으면_항목_값을_경계로_보지_않는다():
    evidence = "토출 압력은 300 kPa로 유지한다. 흡입 압력은 300 kPa 이하로 한다."
    found = contradictions(evidence, "토출 압력은 250 kPa입니다 [1].")
    assert [c.answer_value for c in found] == [250.0]


def test_같은_값의_점이_없으면_항목의_경계는_그대로_쓴다():
    evidence = "토출 압력은 300 kPa 이하로 유지한다. 흡입 압력은 100 kPa이다."
    assert contradictions(evidence, "토출 압력은 250 kPa입니다 [1].") == ()


# ---------------------------------------------------------------- ISS-210 ④: 규칙이 꺼지면 모순 검사 전체가 빈 결과

def test_숫자_단위_대조가_꺼지면_항목_비교도_하지_않고_로그를_남긴다(monkeypatch, caplog):
    from ondevice_rag.ragcore.verification import unit_value_tokens as uvt
    monkeypatch.setattr(uvt, "_RULES_DISABLED", True)
    monkeypatch.setattr(uvt, "_DISABLED_REASON", "시험: 규칙 꺼짐")
    monkeypatch.setattr(uvt, "_disabled_logged", False)
    with caplog.at_level("ERROR", logger=uvt.__name__):
        assert contradictions(PRESSURE, "토출 압력은 500 kPa입니다 [1].") == ()
        assert contradictions(PRESSURE, "토출 압력은 500 kPa입니다 [1].") == ()
    assert [r.getMessage() for r in caplog.records if r.name == uvt.__name__] == ["시험: 규칙 꺼짐"]   # 한 번만


# ---------------------------------------------------------------- ISS-211: #92 변이 생존(M7·M22)

def test_항목_비교_구제_2만으로_되짚기가_빠진다():
    # 평가 낱말 없이, 같은 항목·맥락의 근거 값(300 kPa)을 함께 말한 답. 규칙 T는 이 값을 항목 비교가 본 것으로 넘긴다
    answer = "토출 압력은 300 kPa로 하고 토출 압력 500 kPa는 해당 사항이 없습니다 [1]."
    assert contradictions(PRESSURE, answer, QPRESSURE) == ()


def test_줄바꿈도_문장을_나눈다():
    # 다음 줄의 '않'은 앞 줄의 맞장구 값을 구제하지 못한다(문장 부호 없이 줄만 바뀐 경우)
    assert contradictions(FILTER, "네, 1000시간마다 교체합니다\n사용 환경은 가혹하지 않습니다 [1].", Q1000)


# ---------------------------------------------------------------- 변이 시험으로 보강한 시험 (ISS-210 ①②)

@pytest.mark.parametrize("answer", ["10분으로는 모자라요 [1].", "10분으로는 모자랍니다 [1]."])
def test_모자라다도_질문_값을_거절하는_말(answer):
    evidence = "필터는 500시간마다 교체한다. 정지 후 30분 기다린다. 압력은 300 kPa 이하로 유지한다."
    assert contradictions(evidence, answer, "10분 기다리면 되나요?") == ()


@pytest.mark.parametrize("evidence", [
    "흡입 압력은 200~300 kPa로 유지한다. 토출 압력은 300 kPa 이하로 한다.",   # 구간의 높은 끝이 같은 값
    "흡입 압력은 300~400 kPa로 유지한다. 토출 압력은 300 kPa 이하로 한다.",   # 구간의 낮은 끝이 같은 값
])
def test_구간의_끝이_같은_값이어도_항목_값을_경계로_보지_않는다(evidence):
    # 알려진 한계(오탐 쪽): 다른 항목의 같은 값이 있으면 맞는 답(250 kPa)도 모순이 된다
    assert [c.answer_value for c in contradictions(evidence, "토출 압력은 250 kPa입니다 [1].")] == [250.0]


def test_다른_단위의_같은_값_점은_경계를_막지_않는다():
    evidence = "토출 압력은 300 kPa 이하로 유지한다. 흡입 온도는 300 ℃이다."
    assert contradictions(evidence, "토출 압력은 250 kPa입니다 [1].") == ()


def test_환산한_같은_값도_허용_오차로_같은_값으로_본다():
    # 1.1시간은 3960.0000000000005초라 66분(3960초)과 정확히 같지 않다
    evidence = "대기 시간은 66분 이하로 한다. 운전 시간은 1.1시간이다."
    assert [c.answer_value for c in contradictions(evidence, "대기 시간은 30분입니다 [1].")] == [1800.0]
