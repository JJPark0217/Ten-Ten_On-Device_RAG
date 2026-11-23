"""V-08 AnswerConfidenceScorer 시험: p_tok·s1·g 계산과 가중치 합산, 경계값을 구체 수치로 고정한다."""
from __future__ import annotations

import math

import pytest

from ondevice_rag.device.verification.answer_confidence_scorer import AnswerConfidenceScorer
from ondevice_rag.device.verification.contracts import ConfidenceScorer
from ondevice_rag.device.verification.recheck_config import RecheckConfig
from ondevice_rag.ragcore.domain.enums import ProcessingMode
from ondevice_rag.ragcore.domain.objects import GeneratedAnswer, RetrievedChunk


class FixedGrounding:
    def __init__(self, value: float) -> None:
        self.value = value
        self.calls = []

    def grounding_ratio(self, answer, evidence):
        self.calls.append((answer, tuple(evidence)))
        return self.value


def make_answer(logprobs) -> GeneratedAnswer:
    return GeneratedAnswer(text="답", sources=(), mode=ProcessingMode.NORMAL, k=1, model_id="m", prompt="p",
                           token_logprobs=logprobs, seed=None)


def chunk(similarity: float) -> RetrievedChunk:
    return RetrievedChunk(chunk_id="c", doc_id=1, doc_name="d", version="1", page=1, section="s",
                          access_level=1, equipment="", text="t", similarity=similarity)


def scorer(weights=(0.4, 0.2, 0.4), g=0.0) -> AnswerConfidenceScorer:
    return AnswerConfidenceScorer(RecheckConfig(weights=weights), FixedGrounding(g))


def test_계약을_만족한다():
    assert isinstance(scorer(), ConfidenceScorer)


# ---------------------------------------------------------------- p_tok

def test_p_tok은_로그확률_평균의_지수():
    assert AnswerConfidenceScorer.token_probability((-0.5, -1.5)) == pytest.approx(math.exp(-1.0))
    assert AnswerConfidenceScorer.token_probability((0.0, 0.0)) == 1.0


@pytest.mark.parametrize("logprobs", [None, (), [float("nan")], (-0.1, float("nan")),
                                      (-0.1, float("-inf")), (float("-inf"),)])
def test_p_tok은_없거나_NaN_또는_음의_무한대면_0(logprobs):
    assert AnswerConfidenceScorer.token_probability(logprobs) == 0.0


def test_p_tok은_1을_넘지_않는다():
    assert AnswerConfidenceScorer.token_probability((0.5, 0.5)) == 1.0


def test_p_tok은_아주_작은_확률도_0이상():
    assert AnswerConfidenceScorer.token_probability((-1000.0,)) == 0.0


# ---------------------------------------------------------------- s1

def test_s1은_최고_유사도():
    assert AnswerConfidenceScorer.top_similarity([chunk(0.3), chunk(0.8), chunk(0.5)]) == 0.8


def test_s1은_근거가_비면_0():
    assert AnswerConfidenceScorer.top_similarity([]) == 0.0


def test_s1은_0에서_1로_자른다():
    assert AnswerConfidenceScorer.top_similarity([chunk(1.7)]) == 1.0
    assert AnswerConfidenceScorer.top_similarity([chunk(-0.4), chunk(-0.2)]) == 0.0
    assert AnswerConfidenceScorer.top_similarity([chunk(float("nan"))]) == 0.0
    assert AnswerConfidenceScorer.top_similarity([chunk(float("nan")), chunk(0.4)]) == 0.4


# ---------------------------------------------------------------- 합산

def test_기본_가중치로_세_항을_합산한다():
    s = scorer(g=0.5)
    # 로그확률 평균 0 → p=1, s1=0.5, g=0.5: 0.4 + 0.1 + 0.2
    assert s.score(make_answer((0.0,)), [chunk(0.5)]) == pytest.approx(0.7)


@pytest.mark.parametrize("weights, expected", [
    ((1.0, 0.0, 0.0), 1.0),
    ((0.0, 1.0, 0.0), 0.5),
    ((0.0, 0.0, 1.0), 0.25),
    ((0.5, 0.3, 0.2), 0.5 + 0.15 + 0.05),
])
def test_가중치별로_항이_따로_반영된다(weights, expected):
    s = scorer(weights=weights, g=0.25)
    assert s.score(make_answer((0.0,)), [chunk(0.5)]) == pytest.approx(expected)


def test_로그확률이_없으면_최대_0점6():
    s = scorer(g=1.0)
    assert s.score(make_answer(None), [chunk(1.0)]) == pytest.approx(0.6)


def test_로그확률_없고_근거도_비고_g가_0이면_0():
    assert scorer(g=0.0).score(make_answer(None), []) == 0.0


def test_가중치를_나머지_항에_다시_나누지_않는다():
    s = scorer(weights=(0.4, 0.2, 0.4), g=0.0)
    assert s.score(make_answer(()), [chunk(0.5)]) == pytest.approx(0.1)


def test_p_tok_평균이_점수에_들어간다():
    s = scorer(weights=(1.0, 0.0, 0.0))
    assert s.score(make_answer((-math.log(2), -math.log(2))), []) == pytest.approx(0.5)


def test_g가_범위를_벗어나거나_NaN이면_자른다():
    assert scorer(weights=(0.0, 0.0, 1.0), g=1.5).score(make_answer(None), []) == 1.0
    assert scorer(weights=(0.0, 0.0, 1.0), g=-0.5).score(make_answer(None), []) == 0.0
    assert scorer(weights=(0.0, 0.0, 1.0), g=float("nan")).score(make_answer(None), []) == 0.0


def test_결과는_0에서_1사이():
    assert scorer(g=1.0).score(make_answer((0.0,)), [chunk(1.0)]) == pytest.approx(1.0)
    assert scorer(g=0.0).score(make_answer((-50.0,)), [chunk(-3.0)]) < 1e-9


def test_채점기에_답변과_근거를_그대로_넘긴다():
    grounding = FixedGrounding(0.3)
    answer, evidence = make_answer((-0.1,)), [chunk(0.4)]
    AnswerConfidenceScorer(RecheckConfig(), grounding).score(answer, evidence)
    assert grounding.calls == [(answer, tuple(evidence))]
