"""V-09 GroundingChecker 시험: 문장 나누기, 수치·장비명 찾기, 근거 번호, 비율 계산을 구체 수치로 고정한다."""
from __future__ import annotations

import pytest

from ondevice_rag.device.verification.contracts import GroundingEvaluator
from ondevice_rag.device.verification.grounding_checker import GroundingChecker
from ondevice_rag.ragcore.domain.enums import ProcessingMode
from ondevice_rag.ragcore.domain.objects import GeneratedAnswer, RetrievedChunk, SourceRef

EQUIPMENT = {"펌프 P-101": ["P-101", "1호 펌프"], "압축기 C-2": ["C-2"]}


def make_answer(text: str, numbers=(1,)) -> GeneratedAnswer:
    sources = tuple(SourceRef(no, "교범", "1", no, "절", f"c-{no}") for no in numbers)
    return GeneratedAnswer(text=text, sources=sources, mode=ProcessingMode.NORMAL, k=1, model_id="m", prompt="p", token_logprobs=None, seed=None)


def make_chunk(text: str, similarity: float = 0.9) -> RetrievedChunk:
    return RetrievedChunk(chunk_id="c-1", doc_id=1, doc_name="교범", version="1", page=1, section="절",
                          access_level=1, equipment="", text=text, similarity=similarity)


@pytest.fixture
def checker() -> GroundingChecker:
    return GroundingChecker(equipment_dictionary=EQUIPMENT)


def test_계약을_만족한다(checker):
    assert isinstance(checker, GroundingEvaluator)


# ---------------------------------------------------------------- 문장 나누기

def test_문장은_줄바꿈과_문장부호_뒤_공백으로_나눈다():
    assert GroundingChecker.split_sentences("전원을 끈다. 밸브를 닫는다!\n확인하세요?") == [
        "전원을 끈다.", "밸브를 닫는다!", "확인하세요?"]


def test_목록_머리표는_떼고_소수점은_나누지_않는다():
    assert GroundingChecker.split_sentences("1. 압력을 1.5 bar로 맞춘다 [1]\n- 밸브를 닫는다 [2]\n2) 끝낸다") == [
        "압력을 1.5 bar로 맞춘다 [1]", "밸브를 닫는다 [2]", "끝낸다"]


def test_문장_부호_뒤에_붙은_인용은_앞_문장에_붙는다():
    assert GroundingChecker.split_sentences("압력을 확인한다. [1] 밸브를 닫는다. [2]") == [
        "압력을 확인한다. [1]", "밸브를 닫는다. [2]"]


def test_인용이나_부호만_있는_조각은_문장이_아니다():
    assert GroundingChecker.split_sentences("[1]\n\n   \n...") == []


# ---------------------------------------------------------------- 분모 0, 빈 값

def test_빈_답변은_0점():
    assert GroundingChecker().grounding_ratio(make_answer(""), [make_chunk("압력 150 kPa")]) == 0.0
    assert GroundingChecker().grounding_ratio(make_answer("  \n "), []) == 0.0


# ---------------------------------------------------------------- 근거 번호

def test_번호가_붙은_문장_수가_분자에_들어간다():
    answer = make_answer("전원을 끈다 [1]. 밸브를 닫는다 [1]. 확인한다.")
    assert GroundingChecker().grounding_ratio(answer, []) == pytest.approx(2 / 3)


def test_번호가_없는_문장만이면_0점():
    assert GroundingChecker().grounding_ratio(make_answer("전원을 끈다. 밸브를 닫는다."), []) == 0.0


def test_출처에_없는_번호는_인정하지_않는다():
    answer = make_answer("전원을 끈다 [3]. 밸브를 닫는다 [1].", numbers=(1, 2))
    assert GroundingChecker().grounding_ratio(answer, []) == pytest.approx(1 / 2)


def test_한_문장에_번호가_여럿이어도_한_번만_센다():
    answer = make_answer("전원을 끈다 [1][2]. 확인한다.", numbers=(1, 2))
    assert GroundingChecker().grounding_ratio(answer, []) == pytest.approx(1 / 2)


def test_출처가_비면_번호는_모두_무효():
    answer = make_answer("전원을 끈다 [1].", numbers=())
    assert GroundingChecker().grounding_ratio(answer, []) == 0.0


def test_번호_목록의_각_줄이_문장():
    answer = make_answer("1. 전원을 끈다 [1]\n2. 밸브를 닫는다 [2]\n3. 확인한다", numbers=(1, 2))
    assert GroundingChecker().grounding_ratio(answer, []) == pytest.approx(2 / 3)


# ---------------------------------------------------------------- 수치

def test_근거에_같은_수치가_있으면_찾은_것():
    answer = make_answer("토출 압력은 150 kPa입니다 [1].")
    chunk = make_chunk("토출 압력은 150 kPa이다.")
    # 수치 1개(찾음) + 문장 1개(번호 있음) = 2 / 2
    assert GroundingChecker().grounding_ratio(answer, [chunk]) == pytest.approx(1.0)


def test_근거에_다른_수치면_못_찾은_것():
    answer = make_answer("토출 압력은 150 kPa입니다 [1].")
    chunk = make_chunk("토출 압력은 200 kPa이다.")
    assert GroundingChecker().grounding_ratio(answer, [chunk]) == pytest.approx(1 / 2)


def test_단위가_다르면_못_찾은_것():
    answer = make_answer("토출 압력은 150 kPa입니다 [1].")
    chunk = make_chunk("토출 압력은 150 V이다.")
    assert GroundingChecker().grounding_ratio(answer, [chunk]) == pytest.approx(1 / 2)


def test_같은_값을_다른_단위로_쓴_근거도_찾은_것():
    answer = make_answer("토출 압력은 1.5 bar입니다 [1].")
    chunk = make_chunk("토출 압력은 150 kPa이다.")
    assert GroundingChecker().grounding_ratio(answer, [chunk]) == pytest.approx(1.0)


def test_수치가_여러_근거_중_아무_곳에나_있으면_찾은_것():
    answer = make_answer("토출 압력은 150 kPa이고 온도는 80℃입니다 [1].")
    chunks = [make_chunk("토출 압력은 150 kPa이다."), make_chunk("온도는 80℃이다.")]
    # 수치 2 + 문장 1 = 3 / 3
    assert GroundingChecker().grounding_ratio(answer, chunks) == pytest.approx(1.0)


def test_수치는_근거가_없으면_못_찾고_번호_없는_문장은_분모만_키운다():
    answer = make_answer("토출 압력은 150 kPa입니다.")
    assert GroundingChecker().grounding_ratio(answer, []) == 0.0
    assert GroundingChecker().grounding_ratio(answer, [make_chunk("토출 압력은 150 kPa이다.")]) == pytest.approx(1 / 2)


# ---------------------------------------------------------------- 장비명(한글)

def test_답변의_장비명이_근거에_있으면_찾은_것(checker):
    answer = make_answer("1호 펌프를 정지한다 [1].")
    chunk = make_chunk("펌프 P-101을 정지한다.")     # 별칭 달라도 공식명이 같으면 같은 장비
    # 장비 1(찾음) + 문장 1(번호) = 2 / 2
    assert checker.grounding_ratio(answer, [chunk]) == pytest.approx(1.0)


def test_답변의_장비명이_근거에_없으면_못_찾은_것(checker):
    answer = make_answer("압축기 C-2를 정지한다 [1].")
    chunk = make_chunk("펌프 P-101을 정지한다.")
    assert checker.grounding_ratio(answer, [chunk]) == pytest.approx(1 / 2)


def test_장비_사전이_없으면_장비명은_세지_않는다():
    answer = make_answer("펌프 P-101을 정지한다 [1].")
    assert GroundingChecker().grounding_ratio(answer, [make_chunk("펌프 P-101")]) == pytest.approx(1.0)


def test_같은_장비를_여러_번_써도_공식명_하나로_센다(checker):
    answer = make_answer("P-101을 끈다 [1]. 1호 펌프를 확인한다 [1].")
    chunk = make_chunk("펌프 P-101")
    # 장비 1(찾음) + 번호 문장 2 = 3 / (1 + 2)
    assert checker.grounding_ratio(answer, [chunk]) == pytest.approx(1.0)


def test_수치_장비_번호가_섞인_비율(checker):
    answer = make_answer("펌프 P-101의 토출 압력은 150 kPa입니다 [1]. 압축기 C-2를 확인한다.")
    chunk = make_chunk("펌프 P-101 토출 압력은 200 kPa")
    # 분모: 수치 1 + 장비 2 + 문장 2 = 5, 분자: 수치 0 + 장비 1(P-101) + 번호 1 = 2
    assert checker.grounding_ratio(answer, [chunk]) == pytest.approx(2 / 5)


def test_결과는_0에서_1_사이():
    answer = make_answer("가 [1]. 나 [1]. 다 [1].")
    assert 0.0 <= GroundingChecker().grounding_ratio(answer, []) <= 1.0
    assert GroundingChecker().grounding_ratio(answer, []) == pytest.approx(1.0)


# ---------------------------------------------------------------- 인용 번호만 있는 줄

def test_인용_번호만_있는_줄은_앞_문장에_붙는다():
    assert GroundingChecker.split_sentences("펌프를 정지합니다.\n[1]") == ["펌프를 정지합니다. [1]"]


def test_여러_인용_번호만_있는_줄은_마지막_문장에만_붙는다():
    assert GroundingChecker.split_sentences("1. 펌프를 정지합니다\n2. 밸브를 닫습니다\n[1][2]") == [
        "펌프를 정지합니다", "밸브를 닫습니다 [1][2]"]


def test_인용만_있는_줄로_시작하면_붙일_문장이_없어_버린다():
    assert GroundingChecker.split_sentences("[1]\n펌프를 정지합니다.") == ["펌프를 정지합니다."]


def test_인용으로_시작해_문장_부호_뒤_인용이_와도_오류가_나지_않는다():
    # 앞 문장이 없는데 두 번째 조각의 머리 인용을 붙이려다 IndexError가 나던 경우
    assert GroundingChecker.split_sentences("[1]. [2] 펌프를 정지합니다.") == ["[2] 펌프를 정지합니다."]


def test_따로_쓴_인용_번호도_번호가_붙은_문장으로_센다():
    answer = make_answer("펌프를 정지합니다.\n[1]")
    assert GroundingChecker().grounding_ratio(answer, [make_chunk("근거")]) == 1.0
