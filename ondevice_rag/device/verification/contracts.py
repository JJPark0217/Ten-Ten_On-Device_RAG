"""검증 확장 부품 사이의 계약 (상세설계서 6.4절, 체크리스트 V-05·V-08·V-09·V-10).

구현은 각 항목에서 한다. 여기서는 시그니처와 값의 약속만 고정해, 서로 다른 사람이 만든 부품이 맞물리게 한다.

답변 신뢰도 (V-08):
    score = w0·p_tok + w1·s1 + w2·g, 결과는 [0, 1]로 자른다. 가중치는 RecheckConfig.weights.
    p_tok = exp(토큰 로그확률 평균). 로그확률이 None·빈 목록이면 0.0이다(신뢰도를 올려 주지 않는다).
            NaN은 0.0, -inf가 섞이면 평균이 -inf라 0.0이다. 로그확률이 없으면 점수가 최대 0.6이라 s1·g가 모두 1일
            때만 기준 0.6을 통과하고 사실상 재생성으로 간다(안전한 쪽). 가중치를 나머지 항에 다시 나누지 않는다
            (기준 0.6의 뜻이 바뀐다). 로그확률은 정상 경로에서 항상 있어야 하므로, 엔진이 want_logprobs를 지원하지
            않으면 V-16 조립이 RECHECK 대신 MissingComponent를 낸다(모든 질문이 재생성으로 가는 것을 막는다).
    s1 = 근거 chunk 최고 유사도. 근거가 비면 0.0이다.
    g = GroundingEvaluator.grounding_ratio. 분모가 0이면 0.0이다.

재생성 (V-05):
    프롬프트·출처·모드·k는 첫 답변 그대로 쓰고 text·token_logprobs·seed만 새로 채운다. 토큰 상한은 모드 설정값이다.
    설계서의 regenerate(answer, seed)에 engine·temperature가 더해졌다(AnswerGenerator는 엔진을 갖지 않는다).
    취소 신호가 켜지면 GenerationCancelled를 올린다.

대표 답변 (V-10):
    다수결로 대표 답변을 고르면 AnswerCheck의 chosen_answer·chosen_model_id·chosen_token_logprobs·chosen_seed를
    모두 그 답변의 값으로 채운다. 하나라도 비면 파이프라인이 글만 바꾸고 로그확률·시드는 첫 답변 것으로 남는다.

판정기 조립 (V-10·V-16):
    AnswerAgreementJudge는 임베더와 규칙 묶음의 장비 사전·측정 항목·수치 한정어를 받는다. 규칙은 동기화로 바뀌고
    질문 처리기가 규칙 판마다 새로 만들므로, OfflineAnswerRechecker는 판정기를 생성자 안에서 만들지 않고
    JudgeFactory를 받아 규칙 묶음이 정해질 때 만든다. 같은 설정으로 규칙만 바꾼 검사기는 with_rules(rule_bundle)로 얻는다.
    임베더는 시작할 때 한 번 정해지므로 DeviceCore.answer_checker에 인자로 넘긴다(시그니처 변경은 V-16).
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    from ondevice_rag.ragcore.domain.objects import GeneratedAnswer, RetrievedChunk


@runtime_checkable
class GroundingEvaluator(Protocol):
    """V-09 GroundingChecker."""

    def grounding_ratio(self, answer: GeneratedAnswer, evidence: Sequence[RetrievedChunk]) -> float:
        """(근거에서 찾은 답변 수치·장비명 수 + 근거 번호가 붙은 문장 수) ÷ (답변 수치·장비명 수 + 답변 문장 수). 0~1."""
        ...


@runtime_checkable
class ContradictionChecker(Protocol):
    """V-09 GroundingChecker의 수치 모순 검사(PR #90 리뷰 1번)."""

    def contradictions(self, answer: GeneratedAnswer, evidence: Sequence[RetrievedChunk],
                       question: str = "") -> Sequence[Any]:
        """답변의 수치가 근거의 같은 측정 항목·단위 값과 어긋난 것들. 없으면 빈 목록."""
        ...


@runtime_checkable
class ConfidenceScorer(Protocol):
    """V-08 AnswerConfidenceScorer."""

    def score(self, answer: GeneratedAnswer, evidence: Sequence[RetrievedChunk]) -> float:
        """답변 신뢰도 answer_confidence. 0~1."""
        ...


class JudgeFactory(Protocol):
    """규칙 묶음(없으면 None)으로 판정기(find_majority를 가진 객체)를 만든다."""

    def __call__(self, rule_bundle: Mapping[str, Any] | None) -> Any: ...


@runtime_checkable
class RuleBindable(Protocol):
    """V-10 OfflineAnswerRechecker: 같은 설정으로 규칙 묶음만 바꾼 새 검사기."""

    def with_rules(self, rule_bundle: Mapping[str, Any] | None) -> Any: ...


@runtime_checkable
class AnswerRegenerator(Protocol):
    """V-05 AnswerGenerator.regenerate."""

    def regenerate(self, answer: GeneratedAnswer, seed: int, engine: Any, *, temperature: float,
                   cancel_requested: Callable[[], bool] | None = None) -> GeneratedAnswer:
        """같은 프롬프트를 temperature와 seed로 다시 생성한다."""
        ...
