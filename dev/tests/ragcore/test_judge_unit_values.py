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


# ---- 규칙 2-1 좁히기: 단일값 직접 비교 + 여러 값이면 표지로 거르기 ----
import unicodedata

from ondevice_rag.ragcore.verification.answer_agreement_judge import unit_token_markers
from ondevice_rag.ragcore.verification.unit_value_tokens import extract_unit_tokens


def markers(text):
    return [set(m) for m in unit_token_markers(text, extract_unit_tokens(text))]


@pytest.mark.parametrize(("text", "expected"), [
    ("필터 500시간·오일 1000시간", [{"필터"}, {"오일"}]),
    ("필터는 500시간마다", [{"필터"}]),
    ("필터 교체 주기는 250시간", [{"필터", "교체", "주기"}]),
    ("30초, 5분 후", [set(), set()]),
    ("30초 기다린 뒤 5분 후", [set(), {"기다린"}]),
    ("정상 300 kPa, 경보 350 kPa", [{"정상"}, {"경보"}]),
    ("제어 장치에서는 약 30초 정도", [{"제어", "장치"}]),   # 조사 뗌, 불용어 '약'은 제외(두 글자 미만도 제외)
    ("A 밸브 30초", [{"밸브"}]),                            # 한 글자 영문은 제외
    ("점검(필터 30초)", [{"필터"}]),                        # 괄호가 경계
    ("점검. 필터 30초", [{"필터"}]),                        # 마침표가 경계
    ("오일 필터 0.5 30초", [{"오일", "필터"}]),                      # 소수점은 경계가 아니다
    ("오일/필터 30초", [{"필터"}]),                          # 슬래시가 경계
    ("오일·필터 30초", [{"필터"}]),                          # 가운뎃점이 경계
    ("오일；필터 30초", [{"필터"}]),                          # 전각 세미콜론이 경계
    ("오일: 필터\n벨트 30초", [{"벨트"}]),                    # 줄바꿈이 경계
    ("경우 때 최소 적어도 30초", [set()]),                    # 불용어만 있으면 빈 표지
])
def test_표지_추출(text, expected):
    assert markers(text) == expected


def test_표지는_앞_토큰_끝부터_이_토큰_시작까지만_본다():
    assert markers("필터 30초 오일 60초") == [{"필터"}, {"오일"}]
    assert markers("30초 60초") == [set(), set()]


def test_남는_토큰은_상대편_어느_토큰에도_포함되지_않는_토큰():
    judge = AnswerAgreementJudge()
    assert not judge._unit_value_conflict("30초 기다립니다.", "30초 기다리고 5분 후 확인합니다.")
    assert judge._unit_value_conflict("30초 기다립니다.", "60초 기다립니다.")
    assert not judge._unit_value_conflict("30~60초", "45초")          # 구간 포함
    assert not judge._unit_value_conflict("대기 100초", "대기 100.5초")  # 1% 허용


def test_사례1_같은_단위에_서로_다른_항목을_덧붙이면_비충돌():
    embedder = FixedEmbedder()
    assert agrees("필터 500시간·오일 1000시간", "필터 500시간·벨트 250시간", embedder)
    assert embedder.calls == 1                                       # 2-1을 넘어 5번 규칙으로 갔다
    assert not AnswerAgreementJudge(embedder=None).agrees(
        answer("필터 500시간·오일 1000시간"), answer("필터 500시간·벨트 250시간"))   # 임베더 없으면 5번에서 불일치


def test_사례2_압력_세부가_다르면_비충돌():
    assert agrees("정상 300 kPa, 경보 350 kPa", "정상 300 kPa, 차단 400 kPa")


def test_사례3_양쪽_단일값이면_불일치():
    assert not agrees("500시간마다 교체", "250시간마다 교체")


def test_사례4_단일값이면_표지가_달라도_불일치():
    assert not agrees("필터는 500시간마다", "필터 교체 주기는 250시간")
    assert not agrees("필터는 500시간마다", "오일은 250시간마다")       # 단일값 직접 비교


def test_사례5_표지가_비면_불일치():
    assert not agrees("30초, 5분 후", "60초, 5분 후")


def test_사례6_표지가_겹치면_불일치():
    assert not agrees("30초 기다린 뒤 5분 후", "30초 기다린 뒤 10분 후")


def test_사례7_단위_없는_수는_토큰이_아니고_kPa_기준으로_본다():
    assert not agrees("정상 300 kPa, 경보 350", "정상 320 kPa, 차단 400")


def test_사례8_NFD로_써도_정규화해서_본다():
    left = unicodedata.normalize("NFD", "30초")
    right = unicodedata.normalize("NFD", "60초")
    assert left != "30초"
    assert not agrees(left, right)
    assert agrees(unicodedata.normalize("NFD", "30초 기다립니다."), "30초 기다립니다.")


def test_표지가_한쪽만_비어도_겹치는_것으로_본다():
    assert not agrees("30초 후 재시작, 오일 5분 후", "60초 후 재시작, 벨트 7분 후")
    assert not agrees("정상 300 kPa, 경보 350 kPa", "320 kPa, 차단 400 kPa")


def test_표지가_서로_다르면_양쪽_남는_토큰이_모두_다른_항목():
    assert agrees("필터 500시간, 오일 1000시간", "필터 500시간, 벨트 250시간")
    assert not agrees("필터 500시간, 오일 1000시간", "필터 500시간, 오일 250시간")   # 오일 표지가 겹침


def test_한쪽은_단일값이고_다른쪽은_여러값이면_표지로_거른다():
    assert agrees("오일 250시간", "필터 500시간, 벨트 1000시간")                # 표지가 모두 다름 → 비충돌
    assert not agrees("필터 250시간", "필터 500시간, 벨트 1000시간")            # 표지가 겹침 → 불일치
