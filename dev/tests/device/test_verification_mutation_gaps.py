"""검증 확장 변이 시험에서 살아남았던 공백(V-08·V-09·V-10)을 메우는 시험.

각 시험 이름 끝의 번호는 독립 변이 시험의 변이 번호다. 동치 변이(결과가 구조적으로 같은 것)는 시험하지 않는다.
"""
from __future__ import annotations

import math
import unicodedata
from dataclasses import replace

import pytest

from ondevice_rag.device.verification.answer_confidence_scorer import AnswerConfidenceScorer
from ondevice_rag.device.verification.grounding_checker import GroundingChecker
from ondevice_rag.device.verification.offline_answer_rechecker import OfflineAnswerRechecker
from ondevice_rag.device.verification.recheck_config import RecheckConfig
from ondevice_rag.ragcore.domain.enums import AbstainReason, ProcessingMode
from ondevice_rag.ragcore.domain.objects import GeneratedAnswer, RetrievedChunk, SourceRef
from ondevice_rag.ragcore.verification.answer_agreement_judge import MajorityResult

EQUIPMENT = {"펌프 P-101": ["P-101", "1호 펌프"]}


def answer(text, numbers=(1,), logprobs=None, seed=42, model="m"):
    sources = tuple(SourceRef(no, "교범", "1", no, "절", f"c-{no}") for no in numbers)
    return GeneratedAnswer(text, sources, ProcessingMode.NORMAL, 1, model, "p", logprobs, seed)


def chunk(text, similarity=0.9):
    return RetrievedChunk("c-1", 1, "교범", "1", 1, "절", 1, "", text, similarity)


def ratio(text, evidence_text, numbers=(1,), checker=None):
    return (checker or GroundingChecker()).grounding_ratio(answer(text, numbers), [chunk(evidence_text)])


# ---------------------------------------------------------------- GroundingChecker

def test_두_자리_근거_번호도_인정한다_변이1():
    assert GroundingChecker().grounding_ratio(answer("전원을 끈다 [10]. 확인한다.", numbers=(1, 10)), []) == pytest.approx(1 / 2)


def test_숫자가_아닌_대괄호는_번호가_아니다_변이2():
    assert GroundingChecker().grounding_ratio(answer("전원을 끈다 [abc]. 확인한다 [1]."), []) == pytest.approx(1 / 2)


@pytest.mark.parametrize("term, answer_value, evidence_value", [("압력", "150 kPa", "151 kPa"), ("전압", "3.0 V", "3.5 V")])
def test_조금_다른_수치는_같은_값이_아니다_변이5_6(term, answer_value, evidence_value):
    # 상대 오차 약 0.7%·약 17%, 절대 차 1·0.5: 허용오차(1e-6)를 넓히면 같은 값으로 잘못 센다
    assert ratio(f"토출 {term}은 {answer_value}입니다 [1].", f"토출 {term}은 {evidence_value}이다.") == pytest.approx(1 / 2)


@pytest.mark.parametrize("bar, kpa", [("1.1", "110"), ("2.2", "220"), ("2.3", "230"), ("1.15", "115"), ("4.35", "435")])
def test_단위_환산의_부동소수_오차는_같은_값으로_본다_변이7(bar, kpa):
    assert ratio(f"토출 압력은 {bar} bar입니다 [1].", f"토출 압력은 {kpa} kPa이다.") == pytest.approx(1.0)


def test_같은_숫자라도_종류가_다른_단위면_다른_값이다_변이8():
    assert ratio("토출 압력은 150 kPa입니다 [1].", "토출 압력은 150 ℃이다.") == pytest.approx(1 / 2)
    assert ratio("토출 압력은 150 kPa입니다 [1].", "토출 압력은 150 mm이다.") == pytest.approx(1 / 2)


def test_느낌표와_물음표로_끝난_문장도_따로_센다_변이20():
    text = "전원을 끈다 [1]! 밸브를 닫는다 [2]? 확인한다."
    assert GroundingChecker().grounding_ratio(answer(text, numbers=(1, 2)), []) == pytest.approx(2 / 3)


def test_분해형_한글도_같은_글자로_본다_변이24_25():
    checker = GroundingChecker(equipment_dictionary=EQUIPMENT)
    nfd = lambda s: unicodedata.normalize("NFD", s)   # noqa: E731
    text, evidence = "1호 펌프를 정지한다 [1].", "펌프 P-101을 정지한다."
    assert checker.grounding_ratio(answer(nfd(text)), [chunk(evidence)]) == pytest.approx(1.0)
    assert checker.grounding_ratio(answer(text), [chunk(nfd(evidence))]) == pytest.approx(1.0)


# ---------------------------------------------------------------- AnswerConfidenceScorer

class Grounding:
    def __init__(self, value):
        self.value = value

    def grounding_ratio(self, answer_, evidence):
        return self.value


def scorer(g, weights=(0.4, 0.2, 0.4)):
    return AnswerConfidenceScorer(RecheckConfig(weights=weights), Grounding(g))


@pytest.mark.parametrize("g, expected", [(1.5, 0.4 * 1 + 0.2 * 0.5 + 0.4 * 1), (-0.2, 0.4 * 1 + 0.2 * 0.5)])
def test_근거_일치율이_범위를_벗어나면_자른다_변이33(g, expected):
    assert scorer(g).score(answer("답", logprobs=(0.0,)), [chunk("x", 0.5)]) == pytest.approx(expected)


def test_로그확률_평균이_양의_무한대면_0점_변이47():
    assert AnswerConfidenceScorer.token_probability([math.inf]) == 0.0
    assert AnswerConfidenceScorer.token_probability([math.inf, -math.inf]) == 0.0


# ---------------------------------------------------------------- OfflineAnswerRechecker

class Scorer:
    def score(self, answer_, evidence):
        return 0.1


class Regen:
    def regenerate(self, answer_, seed, engine, *, temperature, cancel_requested=None):
        return replace(answer_, text="같은 답", seed=seed, model_id="재생성-모델", token_logprobs=(-0.9,))


class Ctx:
    evidence = ()


class FixedJudge:
    def __init__(self, passed, size, representative_index=0):
        self.passed, self.size, self.index = passed, size, representative_index

    def find_majority(self, answers):
        return MajorityResult(self.passed, self.size, answers[self.index])


def make_rechecker(config=None, judge=None, progress=None):
    return OfflineAnswerRechecker(Scorer(), Regen(), object(), config or RecheckConfig(),
                                  lambda bundle: judge or FixedJudge(True, 3), progress=progress)


def test_시드가_정확히_4개여도_만들_수_있다_변이57():
    config = RecheckConfig(seeds=(1, 2, 3, 4))
    check = make_rechecker(config).check(Ctx(), answer("원래"))
    assert (check.total, check.regenerations) == (5, 4)


def test_판정기가_통과가_아니라고_하면_크기가_과반이어도_보류한다_변이67():
    check = make_rechecker(judge=FixedJudge(passed=False, size=3)).check(Ctx(), answer("원래"))
    assert not check.passed and check.fail_reason is AbstainReason.OFFLINE_UNCERTAIN and check.agreeing == 3


def test_대표_답변의_모델_이름이_그대로_넘어간다_변이74():
    check = make_rechecker(judge=FixedJudge(True, 2, representative_index=1)).check(Ctx(), answer("원래", model="원래-모델"))
    assert check.chosen_model_id == "재생성-모델" and check.chosen_seed == 11


def test_규칙을_바꿔도_설정이_유지된다_변이86():
    config = RecheckConfig(answer_confidence_min=0.9, seeds=(7,), temperature=1.3)
    bound = make_rechecker(config).with_rules({"v": 1})
    assert bound.config is config and bound.config.seeds == (7,) and bound.config.temperature == 1.3


def test_규칙을_바꿔도_진행_안내를_같은_객체로_남긴다_변이88():
    class Progress:
        def __init__(self):
            self.messages = []

        def notify(self, message, *, replace=True):
            self.messages.append(message)

    progress = Progress()
    bound = make_rechecker(progress=progress).with_rules({"v": 1})
    assert bound.progress is progress
    bound.check(Ctx(), answer("원래"))
    assert progress.messages == ["답변을 다시 확인하고 있습니다"]
