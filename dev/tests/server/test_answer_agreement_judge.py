from __future__ import annotations

from ondevice_rag.ragcore.domain.enums import ProcessingMode
from ondevice_rag.ragcore.domain.objects import GeneratedAnswer
from ondevice_rag.ragcore.verification.answer_agreement_judge import AnswerAgreementJudge
from ondevice_rag.ragcore.verification.key_fact_extractor import KeyFactExtractor


EQUIPMENT = {
    "MEP-803A": ["MEP803A", "MEP 803A", "803A"],
    "PUMP-01": ["펌프 1호기", "1호 펌프", "1번 펌프"],
}


def _answer(text: str, model_id: str) -> GeneratedAnswer:
    return GeneratedAnswer(
        text=text,
        sources=(),
        mode=ProcessingMode.NORMAL,
        k=6,
        model_id=model_id,
        prompt="",
        token_logprobs=None,
        seed=7,
    )


class _SameEmbedding:
    def __init__(self):
        self.called = False

    def embed_texts(self, texts):
        self.called = True
        return [[1.0, 0.0] for _ in texts]


def test_key_fact_extractor_normalizes_measurements_and_ignores_citations():
    extractor = KeyFactExtractor(
        equipment_dictionary=EQUIPMENT,
        measured_terms=["압력"],
    )
    facts = extractor.extract("MEP-803A의 압력은 3.5 bar입니다. 근거는 [1], [3]입니다.")
    assert facts.equipment_names == ("MEP-803A",)
    assert facts.measurement_targets == ("압력",)
    assert len(facts.numeric_facts) == 1
    assert facts.numeric_facts[0].value == 350.0
    assert facts.numeric_facts[0].unit == "kPa"


def test_answer_agreement_compares_normalized_values_with_one_percent_tolerance():
    judge = AnswerAgreementJudge(
        equipment_dictionary=EQUIPMENT,
        measured_terms=["압력"],
    )
    left = _answer("MEP-803A 압력은 3.5 bar입니다. 근거 [1].", "primary")
    near = _answer("MEP803A 압력은 350.2 kPa입니다. 근거 [2].", "secondary")
    far = _answer("MEP803A 압력은 370 kPa입니다. 근거 [3].", "third")
    assert judge.agrees(left, near)
    assert not judge.agrees(left, far)


def test_one_sided_measurement_target_requires_semantic_check_even_with_same_equipment():
    embeddings = _SameEmbedding()
    judge = AnswerAgreementJudge(
        embedder=embeddings,
        equipment_dictionary=EQUIPMENT,
        measured_terms=["압력", "온도"],
    )
    left = _answer("MEP-803A의 압력은 350 kPa입니다.", "primary")
    right = _answer("MEP803A 장비를 점검합니다.", "secondary")
    assert judge.agrees(left, right)
    assert embeddings.called


def test_procedure_verb_order_is_checked():
    judge = AnswerAgreementJudge()
    left = _answer("1. 밸브를 차단한다.\n2. 압력을 확인한다.", "primary")
    same = _answer("1. 밸브를 차단한다.\n2. 압력을 확인한다.", "secondary")
    reversed_steps = _answer("1. 압력을 확인한다.\n2. 밸브를 차단한다.", "third")
    assert judge.agrees(left, same)
    assert not judge.agrees(left, reversed_steps)


def test_refusal_notices_only_agree_with_other_refusal_notices():
    judge = AnswerAgreementJudge()
    refusal = _answer("제공된 문서에서 찾을 수 없습니다.", "primary")
    other_refusal = _answer("요청한 내용은 문서에서 찾을 수 없습니다.", "secondary")
    answer = _answer("펌프를 점검합니다.", "third")
    assert judge.agrees(refusal, other_refusal)
    assert not judge.agrees(refusal, answer)


def test_find_majority_uses_pairwise_clique_not_a_center_star():
    class ControlledJudge(AnswerAgreementJudge):
        def agrees(self, left, right):
            return {left.model_id, right.model_id} in (
                {"A", "B"},
                {"A", "C"},
            )

    judge = ControlledJudge()
    answers = [_answer("a", "A"), _answer("b", "B"), _answer("c", "C")]
    result = judge.find_majority(answers)
    assert result.passed
    assert result.size == 2
    assert result.representative.model_id == "A"


def test_primary_is_not_representative_when_it_is_outside_largest_clique():
    class ControlledJudge(AnswerAgreementJudge):
        def agrees(self, left, right):
            return {left.model_id, right.model_id} == {"B", "C"}

    judge = ControlledJudge()
    answers = [_answer("a", "A"), _answer("b", "B"), _answer("c", "C")]
    result = judge.find_majority(answers)
    assert result.passed
    assert result.size == 2
    assert result.representative.model_id == "B"
