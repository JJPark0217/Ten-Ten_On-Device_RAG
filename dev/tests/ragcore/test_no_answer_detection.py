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
