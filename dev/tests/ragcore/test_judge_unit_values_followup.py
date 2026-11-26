"""답변 일치 판정기 규칙 2-1 후속 시험 (ISS-203·204): 붙여 쓴 복합 시간, 말로 쓴 구간, 경계는 점으로 비교."""
from __future__ import annotations

from ondevice_rag.ragcore.domain.enums import ProcessingMode
from ondevice_rag.ragcore.domain.objects import GeneratedAnswer
from ondevice_rag.ragcore.verification.answer_agreement_judge import AnswerAgreementJudge


def answer(text: str) -> GeneratedAnswer:
    return GeneratedAnswer(text=text, sources=(), mode=ProcessingMode.NORMAL, k=6, model_id="m", prompt="",
                           token_logprobs=None, seed=7)


class FixedEmbedder:
    """항상 같은 방향 벡터 → 코사인 유사도 1.0(0.85 기준을 넘는다)."""

    def embed_texts(self, texts):
        return [[1.0, 0.0] for _ in texts]


def agrees(left: str, right: str) -> bool:
    return AnswerAgreementJudge(embedder=FixedEmbedder()).agrees(answer(left), answer(right))


def test_붙여_쓴_복합_시간은_분_표기와_일치():
    assert agrees("1시간30분마다 점검합니다.", "90분마다 점검합니다.")


def test_붙여_쓴_복합_시간과_띄어_쓴_복합_시간은_일치():
    assert agrees("1시간30분마다 점검합니다.", "1시간 30분마다 점검합니다.")


def test_말로_쓴_구간은_구간_안의_값과_일치():
    assert agrees("30초 이상 60초 이하 기다립니다.", "45초 기다립니다.")


def test_판정기는_경계를_점으로_본다():
    assert not agrees("5분 이내 기다립니다.", "3분 기다립니다.")
    assert not agrees("최소 10분 이상 기다린 뒤 500시간마다 교체합니다.",
                      "최소 10분 이상 기다린 뒤 250시간마다 교체합니다.")


def test_알려진_한계_값의_짝이_바뀐_답은_현재_일치로_본다():
    # 알려진 한계(ISS-204 ①), 고치면 이 시험을 뒤집는다: 항목 이름 없이 값의 집합만 비교하므로 짝이 바뀌어도 일치다.
    assert agrees("예열은 10분, 냉각은 30분 걸린다.", "예열은 30분, 냉각은 10분 걸린다.")


def test_AC_접두가_붙은_전압은_띄어_써도_일치하고_값이_다르면_불일치():
    assert agrees("정격 전압은 AC220V입니다.", "정격 전압은 AC 220V입니다.")
    assert not agrees("정격 전압은 AC220V입니다.", "정격 전압은 AC380V입니다.")


def test_AC_DC_접두_뒤_하이픈은_음수가_아니다():
    # ISS-209: 'DC-24V'를 -24 V로 읽어 'DC 24V'와 불일치가 되던 경우
    assert agrees("전원은 DC-24V입니다.", "전원은 DC 24V입니다.")
    assert agrees("정격 전압은 AC-220V입니다.", "정격 전압은 AC220V입니다.")
    assert not agrees("전원은 DC-24V입니다.", "전원은 DC 12V입니다.")
