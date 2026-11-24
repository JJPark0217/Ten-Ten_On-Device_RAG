"""답변 일치 판정기 규칙 2-1: 이름 없는 '숫자+단위' 값이 서로 어긋나면 임베딩이 높아도 불일치."""
from __future__ import annotations

import pytest

from ondevice_rag.ragcore.domain.enums import ProcessingMode
from ondevice_rag.ragcore.domain.objects import GeneratedAnswer
from ondevice_rag.ragcore.verification.answer_agreement_judge import AnswerAgreementJudge


def answer(text: str) -> GeneratedAnswer:
    return GeneratedAnswer(text=text, sources=(), mode=ProcessingMode.NORMAL, k=6, model_id="m", prompt="",
                           token_logprobs=None, seed=7)


class FixedEmbedder:
    """항상 같은 방향 벡터 → 코사인 유사도 1.0(0.85 기준을 넘는다)."""

    def __init__(self):
        self.calls = 0

    def embed_texts(self, texts):
        self.calls += 1
        return [[1.0, 0.0] for _ in texts]


def agrees(left: str, right: str, embedder="fixed") -> bool:
    emb = FixedEmbedder() if embedder == "fixed" else embedder
    return AnswerAgreementJudge(embedder=emb).agrees(answer(left), answer(right))


def test_이름_없는_값이_다르면_임베딩이_높아도_불일치():
    embedder = FixedEmbedder()
    assert not agrees("필터는 500시간마다 교체합니다.", "필터는 250시간마다 교체합니다.", embedder)
    assert embedder.calls == 0                      # 5번 규칙까지 가지 않는다
    assert not agrees("30초 기다린 뒤 재시작합니다.", "60초 기다린 뒤 재시작합니다.")


def test_같은_값이면_임베딩으로_넘어가_일치():
    assert agrees("필터는 500시간마다 교체합니다.", "500 h마다 교체하시면 됩니다.")
    assert agrees("90분마다 점검합니다.", "1시간 30분마다 점검합니다.")
    assert agrees("대기 100초", "대기 100.5초")           # 1% 허용


def test_한쪽이_다른쪽에_포함되면_임베딩으로_판정한다():
    embedder = FixedEmbedder()
    assert agrees("30초 기다립니다.", "30초 기다리고, 5분 후 확인합니다.", embedder)
    assert embedder.calls == 1
    assert agrees("30초, 5분 후 확인합니다.", "30초 기다립니다.")
    low = AnswerAgreementJudge(embedder=None)
    assert not low.agrees(answer("30초 기다립니다."), answer("30초 기다리고, 5분 후 확인합니다."))   # 임베더 없으면 5번에서 불일치


def test_양쪽에_서로_없는_값이_있으면_불일치():
    assert not agrees("30초 기다린 뒤 5분 후 확인합니다.", "30초 기다린 뒤 10분 후 확인합니다.")
    assert not agrees("30초, 5분 후", "60초, 5분 후")


def test_한쪽에만_있는_단위는_비교하지_않는다():
    assert agrees("30초 기다립니다.", "380 V 전원을 연결하고 30초 기다립니다.")


def test_구간은_값을_포함하거나_구간끼리_포함되면_일치로_본다():
    assert agrees("30~60초 기다립니다.", "45초 기다립니다.")
    assert agrees("40~50초 기다립니다.", "30~60초 기다립니다.")
    assert not agrees("30~60초 기다립니다.", "90초 기다립니다.")
    assert not agrees("30~60초 기다립니다.", "30~90초 기다리고 5분 후 확인합니다.", None)


def test_임베더가_없어도_2_1은_동작한다():
    assert not agrees("500시간마다 교체합니다.", "250시간마다 교체합니다.", None)


@pytest.mark.parametrize("text", ["3분기 점검을 합니다.", "60 초과 시 정지합니다.", "3시 30분에 시작합니다."])
def test_오탐_표현은_토큰이_아니라_규칙_2_1이_걸리지_않는다(text):
    judge = AnswerAgreementJudge(embedder=FixedEmbedder())
    assert not judge._unit_value_conflict(text, "5분 후 확인합니다.")


def test_거절_안내는_규칙_1이_먼저다():
    assert agrees("근거가 없어 답변할 수 없습니다.", "근거가 없어 답변할 수 없습니다. 30초 기다리세요.")
