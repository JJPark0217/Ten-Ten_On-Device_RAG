"""EnsembleAnswerVerifier(V-04) 단위 시험: 가짜 엔진 + 실제 AnswerAgreementJudge."""
from __future__ import annotations

import threading
import time
from datetime import datetime

import pytest

from ondevice_rag.ragcore.domain.enums import (
    AbstainReason,
    AnswerCheckMethod,
    ProcessingMode,
)
from ondevice_rag.ragcore.domain.exceptions import GenerationCancelled
from ondevice_rag.ragcore.domain.objects import GeneratedAnswer, LlmOutput, QueryContext
from ondevice_rag.ragcore.verification.answer_agreement_judge import AnswerAgreementJudge
from ondevice_rag.server.verification.ensemble_answer_verifier import EnsembleAnswerVerifier

EQUIPMENT = {"MEP-803A": ["MEP803A", "MEP 803A", "803A"]}
GOOD = "MEP-803A 압력은 350 kPa입니다."
NEAR = "MEP803A 압력은 3.5 bar입니다."      # 같은 값(단위만 다름)
BAD = "MEP-803A 압력은 500 kPa입니다."
BAD2 = "MEP-803A 압력은 700 kPa입니다."


def _judge():
    return AnswerAgreementJudge(equipment_dictionary=EQUIPMENT, measured_terms=["압력"])


def _primary(text=GOOD, mode=ProcessingMode.NORMAL, logprobs=(-0.1, -0.2), system_prompt=None):
    return GeneratedAnswer(
        text, (), mode, 6, "primary", "프롬프트", logprobs, 7, system_prompt=system_prompt
    )


def _ctx():
    return QueryContext(query_id="q", question="압력?", asked_at=datetime(2026, 1, 1),
                        access_level=1, db_version=1)


class Fake:
    """정해진 답·지연·예외를 내는 가짜 엔진(timeout_s·cancel_requested를 받지 않는 단순형)."""

    def __init__(self, model_id, text=GOOD, delay=0.0, error=None, logprobs=None):
        self.model_id, self.text, self.delay, self.error, self.logprobs = model_id, text, delay, error, logprobs
        self.calls = []

    def generate(self, prompt, options):
        self.calls.append((prompt, options))
        time.sleep(self.delay)
        if self.error:
            raise self.error
        return LlmOutput(self.text, self.logprobs, 1.0)


def _verifier(engines, **kw):
    return EnsembleAnswerVerifier(engines, judge=_judge(), **kw)


def test_모든_모델_일치면_통과():
    v = _verifier([Fake("a", GOOD), Fake("b", NEAR)])
    check = v.check(_ctx(), _primary())
    v.close()
    assert check.method is AnswerCheckMethod.ENSEMBLE
    assert (check.passed, check.agreeing, check.total, check.timed_out) == (True, 3, 3, 0)
    assert check.fail_reason is None


def test_2종_일치_1종_불일치는_과반으로_통과하고_주_모델이_대표():
    v = _verifier([Fake("a", NEAR), Fake("b", BAD)])
    check = v.check(_ctx(), _primary())
    v.close()
    assert (check.passed, check.agreeing, check.total) == (True, 2, 3)
    assert check.chosen_answer == GOOD
    assert check.chosen_model_id == "primary"
    assert check.chosen_token_logprobs == (-0.1, -0.2)


def test_주_모델이_소수면_다수_쪽_첫_모델로_대표가_교체된다():
    v = _verifier([Fake("a", BAD, logprobs=[-0.5, -0.6]), Fake("b", BAD)])
    check = v.check(_ctx(), _primary())
    v.close()
    assert (check.passed, check.agreeing, check.total) == (True, 2, 3)
    assert check.chosen_answer == BAD
    assert check.chosen_model_id == "a"
    assert check.chosen_token_logprobs == (-0.5, -0.6)    # 리스트가 튜플로 바뀐다
    assert check.fail_reason is None


def test_전원_불일치는_ENSEMBLE_DISAGREE로_실패():
    v = _verifier([Fake("a", BAD), Fake("b", BAD2)])
    check = v.check(_ctx(), _primary())
    v.close()
    assert check.method is AnswerCheckMethod.ENSEMBLE
    assert (check.passed, check.agreeing, check.total) == (False, 1, 3)
    assert check.fail_reason is AbstainReason.ENSEMBLE_DISAGREE
    assert check.chosen_answer == GOOD and check.chosen_model_id == "primary"


def test_응답이_2개_미만이면_NONE이고_timed_out을_센다():
    v = _verifier([Fake("a", error=RuntimeError("실패")), Fake("b", error=ValueError("실패"))])
    check = v.check(_ctx(), _primary())
    v.close()
    assert check.method is AnswerCheckMethod.NONE
    assert (check.passed, check.agreeing, check.total, check.timed_out) == (True, 1, 1, 2)
    assert (check.chosen_answer, check.chosen_model_id, check.chosen_token_logprobs) == \
        (GOOD, "primary", (-0.1, -0.2))
    assert check.fail_reason is None


def test_일부_모델_예외는_timed_out으로_세고_나머지로_판정():
    v = _verifier([Fake("a", GOOD), Fake("b", error=RuntimeError("실패")), Fake("c", BAD)])
    check = v.check(_ctx(), _primary())
    v.close()
    assert check.method is AnswerCheckMethod.ENSEMBLE
    assert (check.passed, check.agreeing, check.total, check.timed_out) == (True, 2, 3, 1)


def test_제한_시간_초과_모델은_timed_out이고_답에_포함되지_않는다():
    v = _verifier([Fake("a", GOOD), Fake("slow", BAD, delay=2.0)], timeout_s=0.3)
    start = time.monotonic()
    check = v.check(_ctx(), _primary())
    elapsed = time.monotonic() - start
    v.close()
    assert (check.passed, check.agreeing, check.total, check.timed_out) == (True, 2, 2, 1)
    assert 0.25 <= elapsed < 1.5      # 느린 모델을 2초 기다리지 않고 timeout에 맞춰 끝난다


def test_모든_보조_모델이_시간_초과면_NONE():
    v = _verifier([Fake("s1", delay=2.0), Fake("s2", delay=2.0)], timeout_s=0.2)
    check = v.check(_ctx(), _primary())
    v.close()
    assert check.method is AnswerCheckMethod.NONE
    assert (check.total, check.timed_out) == (1, 2)


def test_모델은_동시에_실행된다():
    engines = [Fake(f"m{i}", GOOD, delay=0.4) for i in range(3)]
    v = _verifier(engines, timeout_s=5.0)
    start = time.monotonic()
    check = v.check(_ctx(), _primary())
    elapsed = time.monotonic() - start
    v.close()
    assert check.total == 4 and check.timed_out == 0
    assert elapsed < 0.9      # 순차 실행이면 1.2초 이상


def test_옵션은_모드별_최대_토큰과_온도_0과_주_모델_시드를_쓴다():
    e = Fake("a", GOOD)
    v = _verifier([e])
    v.check(_ctx(), _primary(mode=ProcessingMode.SAFE))
    v.close()
    prompt, options = e.calls[0]
    assert prompt == "프롬프트"
    assert (options.max_tokens, options.temperature, options.seed, options.want_logprobs) == (512, 0.0, 7, False)


def test_모드별_최대_토큰은_덮어쓸_수_있다():
    e = Fake("a", GOOD)
    v = _verifier([e], max_tokens_by_mode={"NORMAL": 100})
    v.check(_ctx(), _primary())
    v.close()
    assert e.calls[0][1].max_tokens == 100


def test_취소_신호가_오면_GenerationCancelled를_올리고_엔진에_전달한다():
    seen = {}

    class Aware:
        model_id = "aware"

        def generate(self, prompt, options, *, cancel_requested=None, timeout_s=None):
            seen["timeout_s"] = timeout_s
            for _ in range(100):
                if cancel_requested():
                    seen["cancelled"] = True
                    raise GenerationCancelled("x")
                time.sleep(0.02)
            return LlmOutput(GOOD, None, 1.0)

    v = _verifier([Aware()], timeout_s=10.0)
    flag = {"on": False}
    threading.Timer(0.2, lambda: flag.__setitem__("on", True)).start()
    with pytest.raises(GenerationCancelled):
        v.check(_ctx(), _primary(), cancel_requested=lambda: flag["on"])
    v.close()
    assert 0 < seen["timeout_s"] <= 10.0
    deadline = time.monotonic() + 2
    while "cancelled" not in seen and time.monotonic() < deadline:
        time.sleep(0.02)
    assert seen.get("cancelled") is True      # 엔진 쪽 cancel_requested도 참이 된다


def test_시작_전_이미_취소면_GenerationCancelled():
    v = _verifier([Fake("a", GOOD)])
    with pytest.raises(GenerationCancelled):
        v.check(_ctx(), _primary(), cancel_requested=lambda: True)
    v.close()


def test_생성자_검증():
    with pytest.raises(ValueError):
        EnsembleAnswerVerifier([])
    with pytest.raises(ValueError):
        EnsembleAnswerVerifier([Fake("a")], timeout_s=0)
    with pytest.raises(ValueError):
        EnsembleAnswerVerifier([Fake("a")], timeout_s=True)
    with pytest.raises(ValueError):
        EnsembleAnswerVerifier([Fake("a")], max_workers=0)


def test_보조_모델에도_system_prompt와_user_prompt를_분리해_전달한다():
    class ChatAware:
        model_id = "chat-aware"

        def __init__(self):
            self.calls = []

        def generate(
            self, prompt, options, *, system_prompt=None, cancel_requested=None, timeout_s=None
        ):
            self.calls.append((prompt, system_prompt))
            return LlmOutput(GOOD, None, 1.0)

    engine = ChatAware()
    verifier = _verifier([engine])
    check = verifier.check(_ctx(), _primary(system_prompt="시스템 지침"))
    verifier.close()

    assert engine.calls == [("프롬프트", "시스템 지침")]
    assert check.method is AnswerCheckMethod.ENSEMBLE
    assert check.total == 2


def test_system_prompt를_못_받는_보조_모델에는_지시문을_합쳐_전달한다():
    # 지시문이 빠지지 않고 한 덩어리 프롬프트 모양으로 들어가며, system_prompt 인자는 넘기지 않는다(#126 후속).
    engine = Fake("plain")
    verifier = _verifier([engine])
    verifier.check(_ctx(), _primary(system_prompt="시스템 지침"))
    verifier.close()
    assert [prompt for prompt, _options in engine.calls] == ["[시스템] 시스템 지침\n프롬프트"]


def test_system_prompt가_없으면_보조_모델에_프롬프트를_그대로_전달한다():
    engine = Fake("plain")
    verifier = _verifier([engine])
    verifier.check(_ctx(), _primary())
    verifier.close()
    assert [prompt for prompt, _options in engine.calls] == ["프롬프트"]


def test_시그니처를_못_읽는_보조_모델에도_지시문을_합쳐_전달한다():
    class UnreadableGenerate:
        __signature__ = 1   # inspect.signature가 TypeError를 낸다

        def __init__(self):
            self.calls = []

        def __call__(self, prompt, options, **kwargs):
            self.calls.append((prompt, kwargs))
            return LlmOutput(GOOD, None, 1.0)

    class Engine:
        model_id = "unreadable"

        def __init__(self):
            self.generate = UnreadableGenerate()

    engine = Engine()
    verifier = _verifier([engine])
    verifier.check(_ctx(), _primary(system_prompt="시스템 지침"))
    verifier.close()
    assert engine.generate.calls == [("[시스템] 시스템 지침\n프롬프트", {})]


def test_보조_결과에는_실제로_보낸_프롬프트를_남긴다():
    class ChatAware:
        model_id = "chat-aware"

        def generate(self, prompt, options, *, system_prompt=None):
            return LlmOutput(GOOD, None, 1.0)

    primary = _primary(system_prompt="시스템 지침")
    output = LlmOutput(GOOD, None, 1.0)
    joined = EnsembleAnswerVerifier._to_answer(output, Fake("plain"), primary)
    split = EnsembleAnswerVerifier._to_answer(output, ChatAware(), primary)
    assert (joined.prompt, joined.system_prompt) == ("[시스템] 시스템 지침\n프롬프트", None)
    assert (split.prompt, split.system_prompt) == ("프롬프트", "시스템 지침")


@pytest.mark.parametrize("mode, expected", [
    (ProcessingMode.ECO, 256), (ProcessingMode.NORMAL, 384), (ProcessingMode.SAFE, 512),
])
def test_모드별_최대_토큰_기본값(mode, expected):
    e = Fake("a", GOOD)
    v = _verifier([e])
    v.check(_ctx(), _primary(mode=mode))
    v.close()
    assert e.calls[0][1].max_tokens == expected


def test_이미_취소됐으면_보조_엔진을_부르지_않는다():
    e = Fake("a", GOOD)
    cancel_event = threading.Event()
    cancel_event.set()
    with pytest.raises(GenerationCancelled):
        EnsembleAnswerVerifier._generate_secondary(
            e, "프롬프트", None, object(), deadline=time.monotonic() + 5, cancel_event=cancel_event)
    assert e.calls == []
