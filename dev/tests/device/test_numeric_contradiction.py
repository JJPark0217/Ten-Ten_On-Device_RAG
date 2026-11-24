"""수치 모순 관문 시험 (PR #90 리뷰 1번).

신뢰도 점수의 g는 근거 번호 `[n]`이 붙은 문장을 '근거에 기댄 것'으로 세어, 수치가 근거와 달라도 점수가 기준(0.6)을 넘는다.
그래서 GroundingChecker.contradictions가 점수와 따로 답변의 수치를 근거의 같은 측정 항목 값과 비교하고,
OfflineAnswerRechecker가 점수를 보기 전에 그 결과로 재생성 여부를 정한다. 실제 규칙 파일(가장 큰 번호의 rules/v<N>.json)의
측정 항목과 한정어를 쓴다.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from ondevice_rag.device.verification.grounding_checker import GroundingChecker
from ondevice_rag.device.verification.offline_answer_rechecker import OfflineAnswerRechecker
from ondevice_rag.device.verification.recheck_config import RecheckConfig
from ondevice_rag.ragcore.analysis.rule_loader import latest_rules_path, load_rules
from ondevice_rag.ragcore.domain.enums import AbstainReason, ProcessingMode
from ondevice_rag.ragcore.domain.objects import GeneratedAnswer, QueryContext, RetrievedChunk, SourceRef

from .test_offline_answer_rechecker import Judge, Regen, Scorer

RULES = load_rules(latest_rules_path(Path(__file__).resolve().parents[3] / "rules"))
WRONG = "토출 압력은 500 kPa로 유지합니다 [1]."
RIGHT = "토출 압력은 300 kPa로 유지합니다 [1]."
EVIDENCE = "토출 압력은 300 kPa로 유지한다."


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


# ---------------------------------------------------------------- GroundingChecker.contradictions

def test_근거와_다른_수치는_모순():
    found = contradictions(EVIDENCE, WRONG)
    assert len(found) == 1
    assert (found[0].unit, found[0].answer_value, found[0].evidence_values) == ("kPa", 500.0, (300.0,))


def test_같은_수치는_모순이_아니다():
    assert contradictions(EVIDENCE, RIGHT) == ()


def test_단위가_달라도_환산하면_같은_값이면_모순이_아니다():
    assert contradictions(EVIDENCE, "압력은 3 bar로 유지합니다 [1].") == ()


def test_맥락이_같은_근거_값과_먼저_비교한다():
    evidence = "흡입 압력 100 kPa, 토출 압력 300 kPa로 운전한다."
    # 100 kPa는 근거에 있지만 흡입 압력의 값이다. 토출 압력의 값(300)과 비교해야 모순이 잡힌다
    assert len(contradictions(evidence, "토출 압력은 100 kPa입니다 [1].")) == 1
    assert contradictions(evidence, "토출 압력은 300 kPa입니다 [1].") == ()


def test_질문에_나온_값을_되짚는_답은_모순이_아니다():
    evidence = "최대 사용 압력은 300 kPa이다."
    answer = "350 kPa는 최대 사용 압력 300 kPa를 넘으므로 운전하면 안 됩니다 [1]."
    assert contradictions(evidence, answer, "압력이 350 kPa인데 괜찮나요?") == ()


@pytest.mark.parametrize(("value", "expected"), [(120, 0), (100, 0), (150, 0), (200, 1), (60, 1)])
def test_근거의_범위는_양_끝_사이면_일치(value, expected):
    assert len(contradictions("운전 압력은 100~150 kPa이다.", f"운전 압력은 {value} kPa입니다 [1].")) == expected


def test_허용_오차는_상대_1퍼센트():
    assert contradictions(EVIDENCE, "토출 압력은 302 kPa로 유지합니다 [1].") == ()
    assert len(contradictions(EVIDENCE, "토출 압력은 304 kPa로 유지합니다 [1].")) == 1


def test_근거에_없는_항목_단위의_수치는_값으로_대조해_모순이다():
    """항목 비교는 비교할 근거 값이 없어 건너뛰지만, 규칙 T가 값을 근거와 대조한다."""
    assert [(c.term, c.unit) for c in contradictions(EVIDENCE, "온도는 80 ℃ 이하로 유지합니다 [1].")] == [("", "°C")]


def test_수치가_없는_답과_근거가_없는_경우는_모순이_없다():
    checker = make_checker()
    assert checker.contradictions(make_answer("밸브를 닫습니다 [1]."), [make_chunk(EVIDENCE)]) == ()
    assert checker.contradictions(make_answer(WRONG), []) == ()


@pytest.mark.parametrize(("evidence", "answer"), [
    ("전원을 끄고 30초 기다린 뒤 재시작한다.", "전원을 끄고 60초 기다린 뒤 재시작합니다 [1]."),
    ("필터는 500시간마다 교체한다.", "필터는 250시간마다 교체합니다 [1]."),
])
def test_이름_없는_수치와_시간_단위도_값으로_잡는다(evidence, answer):
    """규칙 T: 항목 이름이 없어도 숫자+단위 토큰을 근거의 같은 단위 값과 대조한다."""
    found = contradictions(evidence, answer)
    assert len(found) == 1 and found[0].term == ""


# ---------------------------------------------------------------- OfflineAnswerRechecker 관문

class Ctx(QueryContext):
    def __init__(self):
        super().__init__(query_id="q", question="토출 압력은 얼마인가요?", asked_at=__import__("datetime").datetime(
            2026, 11, 24, tzinfo=__import__("datetime").timezone.utc), access_level=1, db_version=1)
        self.evidence = (make_chunk(EVIDENCE),)


def make_rechecker(score, texts, *, checker=True):
    scorer, regen, judge = Scorer(score), Regen(texts), Judge()
    rechecker = OfflineAnswerRechecker(scorer, regen, object(), RecheckConfig(), lambda bundle: judge,
                                       contradiction_checker=make_checker() if checker is True else checker)
    return rechecker, regen


def test_점수가_높아도_수치가_어긋나면_재생성하고_깨끗한_재생성이_과반이면_통과한다():
    rechecker, regen = make_rechecker(0.96, {11: RIGHT, 23: RIGHT})
    check = rechecker.check(Ctx(), make_answer(WRONG))
    assert [call[1] for call in regen.calls] == [11, 23]
    assert check.passed and check.fail_reason is None
    assert check.chosen_answer == RIGHT and check.chosen_seed == 11     # 대표는 근거와 맞는 재생성 답
    assert (check.agreeing, check.total, check.regenerations, check.timed_out) == (2, 3, 2, 0)


def test_재생성도_같은_수치로_어긋나면_보류한다():
    rechecker, _ = make_rechecker(0.96, {11: WRONG, 23: WRONG})
    check = rechecker.check(Ctx(), make_answer(WRONG))
    assert not check.passed and check.fail_reason is AbstainReason.OFFLINE_UNCERTAIN
    assert (check.agreeing, check.total, check.regenerations, check.timed_out) == (0, 3, 2, 0)


def test_재생성_하나만_깨끗하면_과반이_안_돼_보류한다():
    rechecker, _ = make_rechecker(0.96, {11: RIGHT, 23: WRONG})
    check = rechecker.check(Ctx(), make_answer(WRONG))
    assert not check.passed and check.agreeing == 1 and check.fail_reason is AbstainReason.OFFLINE_UNCERTAIN


def test_재생성이_실패하면_timed_out이고_어긋난_재생성은_세지_않는다():
    rechecker, _ = make_rechecker(0.96, {11: RuntimeError("실패"), 23: WRONG})
    check = rechecker.check(Ctx(), make_answer(WRONG))
    assert not check.passed
    assert (check.regenerations, check.timed_out, check.total) == (1, 1, 3)    # total = 1 + regenerations + timed_out


def test_수치가_맞으면_점수가_높을_때_옛_동작대로_바로_통과한다():
    rechecker, regen = make_rechecker(0.96, {11: WRONG, 23: WRONG})
    check = rechecker.check(Ctx(), make_answer(RIGHT))
    assert check.passed and regen.calls == []
    assert check.chosen_answer == RIGHT


def test_점수가_낮고_수치가_맞으면_첫_답도_후보로_센다():
    rechecker, _ = make_rechecker(0.3, {11: RIGHT, 23: RIGHT})
    check = rechecker.check(Ctx(), make_answer(RIGHT))
    assert check.passed and (check.agreeing, check.total) == (3, 3)


def test_검사기가_없으면_점수만으로_판단한다():
    rechecker, regen = make_rechecker(0.96, {11: RIGHT, 23: RIGHT}, checker=None)
    assert rechecker.check(Ctx(), make_answer(WRONG)).passed and regen.calls == []


def test_검사기가_예외를_내면_점수만으로_판단한다():
    class Broken:
        def contradictions(self, *args, **kwargs):
            raise RuntimeError("추출기 오류")

    rechecker, regen = make_rechecker(0.96, {11: RIGHT, 23: RIGHT}, checker=Broken())
    assert rechecker.check(Ctx(), make_answer(WRONG)).passed and regen.calls == []


def test_with_rules로_바꾼_검사기도_모순_검사기를_이어받는다():
    rechecker, regen = make_rechecker(0.96, {11: RIGHT, 23: RIGHT})
    rebuilt = rechecker.with_rules({"v": 2})
    assert rebuilt.contradiction_checker is rechecker.contradiction_checker
    assert rebuilt.check(Ctx(), make_answer(WRONG)).chosen_seed == 11


def test_근거에_없는_항목의_수치도_값이_근거_어디에도_없으면_모순이다():
    """규칙 T: 근거에 압력 수치만 있을 때 답변의 온도 80 ℃는 항목이 아니라 값으로 대조해 근거에 없으므로 모순이다."""
    found = contradictions(EVIDENCE, "토출 압력은 300 kPa로 유지하고 온도는 80 ℃ 이하입니다 [1].")
    assert [(c.term, c.unit, c.answer_value, c.evidence_values) for c in found] == [("", "°C", 80.0, ())]


def test_항목이_달라도_같은_단위_값이_근거에_있으면_통과하고_없으면_모순이다():
    """회전수와 속도는 둘 다 rpm이다. 항목 비교는 건너뛰지만 T가 값으로 본다."""
    assert contradictions("회전수는 1800 rpm이다.", "회전수는 1800 rpm이고 속도는 1800 rpm입니다 [1].") == ()
    found = contradictions("회전수는 1800 rpm이다.", "회전수는 1800 rpm이고 속도는 1500 rpm입니다 [1].")
    assert [(c.term, c.unit, c.answer_value, c.evidence_values) for c in found] == [("", "rpm", 1500.0, (1800.0,))]
    assert len(contradictions("회전수는 1800 rpm이다.", "회전수는 1500 rpm입니다 [1].")) == 1


# ---------------------------------------------------------------- 규칙 T (숫자+단위 값 대조)

def t_found(evidence, answer, question=""):
    return [(c.term, c.unit, c.answer_value, c.evidence_values) for c in contradictions(evidence, answer, question)]


def test_T_30초를_60초로_바꾸면_모순():
    assert t_found("전원을 끄고 30초 기다린 다음 재시작한다.", "전원을 끄고 60초 기다린 다음 재시작합니다 [1].") == [
        ("", "초", 60.0, (30.0,))]
    assert contradictions("전원을 끄고 30초 기다린 다음 재시작한다.", "전원을 끄고 30초 기다린 다음 재시작합니다 [1].") == ()


def test_T_시간_단위_주기():
    assert len(contradictions("500시간마다 교체한다.", "250시간마다 교체합니다 [1].")) == 1
    assert contradictions("500시간마다 교체한다.", "500 h마다 교체합니다 [1].") == ()
    assert contradictions("500시간마다 교체한다.", "500 hours마다 교체합니다 [1].") == ()


def test_T_복합_표기는_통일_값으로_비교한다():
    assert contradictions("1시간 30분마다 점검한다.", "90분마다 점검합니다 [1].") == ()
    assert contradictions("90분마다 점검한다.", "1시간 30분마다 점검합니다 [1].") == ()
    assert contradictions("1시간 반마다 점검한다.", "90분마다 점검합니다 [1].") == ()


def test_T_근거_복합_표기의_숫자는_단위_없는_숫자로_세지_않는다():
    assert len(contradictions("1시간 30분마다 점검한다.", "1시간마다 점검합니다 [1].")) == 1
    assert len(contradictions("1시간 30분마다 점검한다.", "30시간마다 점검합니다 [1].")) == 1


def test_T_표_머리에만_단위가_있는_값은_단위_없는_숫자로_통과한다():
    evidence = "교체 주기(시간) | 500\n대기 30초"
    assert contradictions(evidence, "500시간마다 교체합니다 [1].") == ()
    assert len(contradictions(evidence, "250시간마다 교체합니다 [1].")) == 1


def test_T_근거에_다른_항목이_있어도_값으로_대조한다():
    assert t_found("토출 압력 300 kPa", "전압 380 V입니다 [1].") == [("", "V", 380.0, ())]
    assert contradictions("토출 압력 300 kPa", "전압 380 V입니다 [1].", "전압이 얼마인가요? 380 V인가요?") == ()
    assert contradictions("정격 380 V", "전압 380 V입니다 [1].") == ()


def test_T_질문에_나온_값을_되짚는_답은_모순이_아니다():
    assert contradictions("대기 30초", "60초는 근거보다 깁니다 [1].", "60초 기다려도 되나요?") == ()
    assert len(contradictions("대기 30초", "60초 기다리면 됩니다 [1].", "얼마나 기다리나요?")) == 1


def test_T_근거의_구간_안의_값과_1퍼센트_오차는_통과한다():
    assert contradictions("30~60초 기다린다.", "45초 기다립니다 [1].") == ()
    assert len(contradictions("30~60초 기다린다.", "90초 기다립니다 [1].")) == 1
    assert contradictions("대기 100초", "대기 100.5초입니다 [1].") == ()
    assert len(contradictions("대기 100초", "대기 103초입니다 [1].")) == 1


def test_T_답변_구간은_근거_구간_안이어야_한다():
    assert contradictions("30~60초 기다린다.", "40~50초 기다립니다 [1].") == ()
    assert len(contradictions("30~60초 기다린다.", "30~90초 기다립니다 [1].")) == 1


def test_T_항목_비교가_잡은_값은_다시_덧붙이지_않는다():
    found = contradictions(EVIDENCE, WRONG)
    assert len(found) == 1 and found[0].term != ""      # 항목 비교의 모순 하나뿐이고 T의 것(term="")이 겹쳐 붙지 않는다


def test_T_같은_값의_중복_모순은_한_번만():
    assert len(contradictions("대기 30초", "60초 기다린 뒤 다시 60초 기다립니다 [1].")) == 1


def test_T_오탐_방지_표현은_토큰이_아니다():
    assert contradictions("대기 30초", "3분기 점검 때 60 초과이면 분석합니다 [1].") == ()
    assert contradictions("대기 30초", "3시 30분에 시작합니다 [1].") == ()
    assert contradictions("대기 30초", "3일마다 6개월에 한 번 점검합니다 [1].") == ()


def test_T_근거나_답변에_토큰이_없으면_하지_않는다():
    assert contradictions("", "60초 기다립니다 [1].") == ()
    assert contradictions("대기 30초", "기다린 뒤 재시작합니다 [1].") == ()


def test_T_근거의_이상_이하_범위_안의_값은_항목_비교가_통과시킨다():
    assert contradictions("압력은 100 kPa 이상 150 kPa 이하이다.", "압력은 120 kPa로 유지합니다 [1].") == ()


def test_T_근거_구간_토큰의_숫자는_단위_없는_숫자로_세지_않는다():
    assert len(contradictions("30~60초 기다린다.", "30시간마다 점검합니다 [1].")) == 1
