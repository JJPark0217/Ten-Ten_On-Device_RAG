"""답변 불가 문구 판정(is_no_answer). 판정기(KeyFacts.cannot_answer)와 처리 로그(llm_no_answer)가 같은 기준인지 본다(ISS-198)."""
from __future__ import annotations

import unicodedata
from datetime import datetime, timezone

import pytest

from ondevice_rag.ragcore.domain.enums import ProcessingMode
from ondevice_rag.ragcore.domain.objects import GeneratedAnswer, QueryContext, SourceRef
from ondevice_rag.ragcore.pipeline.query_log_writer import QueryLogWriter
from ondevice_rag.ragcore.verification.key_fact_extractor import KeyFactExtractor, is_no_answer

NO_ANSWER = [
    "제공된 문서에서 찾을 수 없습니다",
    "제공된 문서에서 찾을수 없습니다.",
    "죄송합니다, 근거에 해당하는 내용이 없습니다.",     # Pi 5 실측(ISS-198)
    "근거에 해당하는 내용은 없습니다.",
    "근거에 관련된 정보가 없습니다.",
    "근거에 내용이 없습니다",
    "근거에 해당하는 내용 없습니다.",
    "근거에 대한 정보는 없습니다.",
    "  제공된 근거에 해당하는 내용이 없습니다!\n",
    # ISS-223: 앞의 [답]·죄송 꼴, 끝의 근거 번호([1]·[1, 2])·'..'·'。'·'！'
    "근거에 해당하는 내용이 없습니다 [1].",
    "근거에 해당하는 내용이 없습니다. [1][2]",
    "[답] 근거에 해당하는 내용이 없습니다.",
    "[답변] 죄송합니다만, 근거에 해당하는 내용이 없습니다.",
    "죄송하지만 근거에 관련된 정보가 없습니다.",
    "근거에 해당하는 내용이 없습니다..",
    "근거에 해당하는 내용이 없습니다。",
    "근거에 해당하는 내용이 없습니다 [1, 2].",
    "죄송합니다, 근거에 관련된 정보가 없습니다！",
]
ANSWERS = [
    "PUMP-01의 정상 압력은 250~400 kPa입니다 [1].",
    "문서에 관련 정보가 없습니다만 압력은 400 kPa입니다 [2].",   # '근거에'가 아니면 답변 불가로 보지 않는다
    "문서에 해당하는 내용이 없습니다만 압력은 400 kPa입니다 [2].",
    "근거에 따르면 이상 내용이 없습니다 [1].",                   # '근거에' 뒤에 해당하는·관련된·대한 말고 다른 말이 오면 아님
    "",
    # 부분 답: 답 일부가 근거 없음이라도 나머지가 답이면 답변 불가가 아니다(PR #102 검토 1번)
    "정격 전압은 220 V입니다 [1]. 정격 전류는 근거에 관련된 정보가 없습니다.",
    "근거에 해당하는 내용이 없습니다. 다만 정격 전압은 380 V입니다 [1].",
    "1. 전원을 차단한다 [1].\n2. 근거에 해당하는 내용이 없습니다.",
    # ISS-223: 주어 자리에 앞 문장이 쉼표·연결어미·'!'·'。'로 이어진 부분 답은 잡지 않는다
    "정격 전압은 220 V이고, 정격 전류는 근거에 관련된 정보가 없습니다.",
    "정격 전압은 220 V이며 정격 전류는 근거에 관련된 정보가 없습니다.",
    "정격 전압은 220 V입니다! 정격 전류는 근거에 관련된 정보가 없습니다.",
    "정격 전압은 220 V입니다。정격 전류는 근거에 관련된 정보가 없습니다.",
    "근거에 해당하는 내용이 없습니다. 다른 문서를 확인해 주세요.",
    # 숫자 없는 부분 답: 연결어미·쉼표·'!'·'。' 막기가 각각 일하는지 본다(변이 시험에서 220 V 사례만으로는 못 잡음)
    "정격 전압은 정상이며 정격 전류는 근거에 해당하는 내용이 없습니다.",
    "정격 전압은 정상이고 정격 전류는 근거에 해당하는 내용이 없습니다.",
    "정격 전압은 정상이지만 정격 전류는 근거에 해당하는 내용이 없습니다.",
    "정격 전압은 정상, 정격 전류는 근거에 해당하는 내용이 없습니다.",
    "정격 전압은 정상! 정격 전류는 근거에 해당하는 내용이 없습니다.",
    "정격 전압은 정상。정격 전류는 근거에 해당하는 내용이 없습니다.",
    # 주어가 붙은 거절문은 받지 않는다. 받으면 아래 부분 답들이 잡혀 Rule 1에서 일치가 된다(#102 이후 깐깐 리뷰).
    # 놓친 거절문은 뒤 규칙이 불일치로 본다(안전한 쪽).
    "PUMP-01의 정격 유량은 근거에 해당하는 내용이 없습니다.",
    "질문하신 정격 유량은 근거에 해당하는 내용이 없습니다.",
    "정격 전압은 높고 정격 전류는 근거에 해당하는 내용이 없습니다.",
    "정격 전압은 정상인데 정격 전류는 근거에 해당하는 내용이 없습니다.",
    "정격 전압은 정상이나 정격 전류는 근거에 해당하는 내용이 없습니다.",
    "정격 전압은 정상입니다 정격 전류는 근거에 해당하는 내용이 없습니다.",
    "정격 전압은 높음; 정격 전류는 근거에 해당하는 내용이 없습니다.",
    "[답] 정격 전압은 높고 정격 전류는 근거에 해당하는 내용이 없습니다.",
]


@pytest.mark.parametrize("text", NO_ANSWER)
def test_no_answer_wording_is_detected(text):
    assert is_no_answer(text)
    assert KeyFactExtractor().extract(text).cannot_answer


@pytest.mark.parametrize("text", ANSWERS)
def test_normal_answers_are_not_no_answer(text):
    assert not is_no_answer(text)
    assert not KeyFactExtractor().extract(text).cannot_answer


def test_decomposed_hangul_is_normalized():
    text = unicodedata.normalize("NFD", "죄송합니다, 근거에 해당하는 내용이 없습니다.")
    assert is_no_answer(text)


def _ctx(text):
    ctx = QueryContext(query_id="q", question="질문", asked_at=datetime(2026, 11, 27, tzinfo=timezone.utc),
                       access_level=1, db_version=1)
    if text is not None:
        ctx.answer = GeneratedAnswer(text, (SourceRef(1, "m", "v1", 1, "s", "c1"),), ProcessingMode.NORMAL, 1, "qwen", "p",
                                     (-0.1,), 42)
    return ctx


@pytest.mark.parametrize("text, expected", [
    ("죄송합니다, 근거에 해당하는 내용이 없습니다.", True),
    ("제공된 문서에서 찾을 수 없습니다", True),
    ("제공된 문서에서 찾을수 없습니다", True),          # 예전 로그 판정('찾을 수 없습니다' 포함)은 놓쳤다
    ("정상 압력은 250~400 kPa입니다 [1].", False),
    (None, None),
])
def test_query_log_llm_no_answer_uses_same_rule(text, expected):
    assert QueryLogWriter().build_record(_ctx(text))["llm_no_answer"] is expected


def test_partial_answers_with_different_values_still_disagree():
    """수치가 다른 부분 답 둘이 '근거 없음' 문장 때문에 일치가 되면 안 된다(PR #102 검토 1번 재현)."""
    from ondevice_rag.ragcore.verification.answer_agreement_judge import AnswerAgreementJudge

    def answer(text):
        return GeneratedAnswer(text, (SourceRef(1, "m", "v1", 1, "s", "c1"),), ProcessingMode.NORMAL, 1, "qwen", "p",
                               (-0.1,), 42)
    left = answer("정격 전압은 220 V입니다 [1]. 정격 전류는 근거에 관련된 정보가 없습니다.")
    right = answer("정격 전압은 380 V입니다 [1]. 정격 전류는 근거에 관련된 정보가 없습니다.")
    assert AnswerAgreementJudge().agrees(left, right) is False
    # 둘 다 답 전체가 거절문이면 일치(Rule 1), 한쪽만이면 불일치
    refusal = answer("죄송합니다, 근거에 해당하는 내용이 없습니다.")
    assert AnswerAgreementJudge().agrees(refusal, answer("제공된 문서에서 찾을 수 없습니다")) is True
    assert AnswerAgreementJudge().agrees(refusal, left) is False


@pytest.mark.parametrize("tail", [" " * 5000 + "x", " [1]" * 2000 + " x", "." * 5000 + "x"])
def test_long_tails_do_not_backtrack(tail):
    """끝 부분이 긴 공백·근거 번호·마침표여도 빨리 끝난다(ISS-223 검토: 꼬리를 반복 둘로 쓰면 2차 시간)."""
    import time

    start = time.perf_counter()
    assert not is_no_answer("근거에 해당하는 내용이 없습니다" + tail)
    assert time.perf_counter() - start < 0.05


def test_partial_answers_joined_without_period_still_disagree():
    """'높고'·'낮고'로 이어진 숫자 없는 부분 답 둘이 Rule 1에서 일치가 되면 안 된다(#102 이후 깐깐 리뷰 재현)."""
    from ondevice_rag.ragcore.verification.answer_agreement_judge import AnswerAgreementJudge

    def answer(text):
        return GeneratedAnswer(text, (SourceRef(1, "m", "v1", 1, "s", "c1"),), ProcessingMode.NORMAL, 1, "qwen", "p",
                               (-0.1,), 42)
    rest = "정격 전류는 근거에 해당하는 내용이 없습니다."
    assert AnswerAgreementJudge().agrees(answer("정격 전압은 높고 " + rest), answer("정격 전압은 낮고 " + rest)) is False


def _ga(text):
    return GeneratedAnswer(text, (SourceRef(1, "m", "v1", 1, "s", "c1"),), ProcessingMode.NORMAL, 1, "qwen", "p",
                           (-0.1,), 42)


@pytest.mark.parametrize("tail", ["정격 전류는 제공된 문서에서 찾을 수 없습니다.", "정격 전류는 찾을 수 없습니다."])
def test_partial_answers_with_refusal_phrase_and_conflicting_values_disagree(tail):
    """ISS-222: '찾을 수 없습니다'는 답 어디에 있어도 답변 불가로 잡혀, 수치가 다른 부분 답 둘이 Rule 1에서 일치가 됐다."""
    from ondevice_rag.ragcore.verification.answer_agreement_judge import AnswerAgreementJudge

    left = _ga("정격 전압은 220 V입니다 [1]. " + tail)
    right = _ga("정격 전압은 380 V입니다 [1]. " + tail)
    assert AnswerAgreementJudge().agrees(left, right) is False


def test_partial_answers_with_refusal_phrase_and_same_values_still_agree():
    from ondevice_rag.ragcore.verification.answer_agreement_judge import AnswerAgreementJudge

    text = "정격 전압은 220 V입니다 [1]. 정격 전류는 찾을 수 없습니다."
    assert AnswerAgreementJudge().agrees(_ga(text), _ga(text)) is True


def test_partial_answers_with_unnamed_unit_values_conflict_disagree():
    """ISS-222: 항목 이름 없는 숫자+단위(Rule 2-1)도 Rule 1 앞에서 본다."""
    from ondevice_rag.ragcore.verification.answer_agreement_judge import AnswerAgreementJudge

    tail = " 나머지는 찾을 수 없습니다."
    assert AnswerAgreementJudge().agrees(_ga("10분 기다립니다." + tail), _ga("30분 기다립니다." + tail)) is False


_TAIL = " 나머지는 찾을 수 없습니다."


@pytest.mark.parametrize(("left", "right"), [
    ("MEP-803A를 정지합니다." + _TAIL, "PUMP-01을 정지합니다." + _TAIL),
    ("10~20분 기다립니다." + _TAIL, "10~30분 기다립니다." + _TAIL),
    ("정격 전압은 220 V 또는 380 V입니다." + _TAIL, "정격 전압은 220 V입니다." + _TAIL),
    ("정격 전압은 220 V입니다. 정격 전류는 찾을 수 없습니다.", "정격 전압은 찾을 수 없습니다."),
    ("찾을 수 없습니다만 220 V를 확인하세요.", "찾을 수 없습니다."),
])
def test_partial_refusal_answers_go_through_ordinary_rules(left, right):
    """ISS-222 리뷰: 수치·단위 값·장비·절차가 있는 부분 답은 Rule 1에서 바로 일치가 되지 않고 2~5번 규칙을 거친다."""
    from ondevice_rag.ragcore.verification.answer_agreement_judge import AnswerAgreementJudge

    judge = AnswerAgreementJudge()
    assert judge.agrees(_ga(left), _ga(right)) is False
    assert judge.agrees(_ga(right), _ga(left)) is False


@pytest.mark.parametrize(("left", "right"), [
    ("제공된 문서에서 찾을 수 없습니다.", "죄송합니다. 해당 내용은 찾을 수 없습니다 [1]."),
    ("[답] 찾을 수 없습니다.", "죄송합니다, 근거에 해당하는 내용이 없습니다."),
    ("제공된 문서에서 찾을 수 없습니다.", "제공된 문서에서 찾을 수 없습니다. 관리자에게 문의하세요."),
    ("찾을 수 없습니다.", "매뉴얼 3.2절에서 찾을 수 없습니다. 다른 질문이 있으신가요?"),
    ("찾을 수 없습니다.", "제공된 문서에서 찾을 수 없습니다. [1], [2]"),
])
def test_refusal_only_answers_agree(left, right):
    from ondevice_rag.ragcore.verification.answer_agreement_judge import AnswerAgreementJudge

    assert AnswerAgreementJudge().agrees(_ga(left), _ga(right)) is True


@pytest.mark.parametrize(("left", "right"), [
    ("비상 정지 버튼을 누르세요.", "비상 정지  버튼을 누르세요 [1]."),
    ("전원을 차단하세요.", "전원을 차단하세요."),
])
def test_same_sentence_agrees_without_embedder(left, right):
    """ISS-225 리뷰: 임베딩 없는 사후 검증 판정기도 같은 문장(근거 번호·공백 차이만)은 일치로 본다."""
    from ondevice_rag.ragcore.verification.answer_agreement_judge import AnswerAgreementJudge

    assert AnswerAgreementJudge().agrees(_ga(left), _ga(right)) is True


def test_partial_refusal_answers_without_facts_still_agree_known_limit():
    """ISS-222 한계(설계서 4.9절 1번): 비교할 사실이 없는 부분 답 둘은 Rule 1에서 일치로 남는다."""
    from ondevice_rag.ragcore.verification.answer_agreement_judge import AnswerAgreementJudge

    judge = AnswerAgreementJudge()
    assert judge.agrees(_ga("전원을 차단하세요." + _TAIL), _ga("전원을 차단하지 마세요." + _TAIL)) is True


@pytest.mark.parametrize(("left", "right"), [("", ""), ("  ", "\n"), ("[1]", "")])
def test_empty_answers_do_not_take_the_same_sentence_shortcut(left, right):
    from ondevice_rag.ragcore.verification.answer_agreement_judge import AnswerAgreementJudge

    assert AnswerAgreementJudge().agrees(_ga(left), _ga(right)) is False
