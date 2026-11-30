"""LlamaCppEngine 시험(V-06 토큰 로그확률, V-07 프롬프트 KV 캐시 재사용).

실제 모델 없이, llama-cpp-python 0.3.x의 logits_processor 호출 순서를 흉내 낸 가짜 Llama로 시험한다.
실제 라이브러리의 동작(처리기 호출 순서, reset·접두 재사용)은 이 시험으로 확인하지 못한다.
"""
from __future__ import annotations

import logging

import numpy as np
import pytest

from dev.tests.ragcore.test_llama_cpp_engine import _chunk
from ondevice_rag.ragcore.adapters.llama_cpp_engine import (
    LlamaCppEngine,
    _logits_processor_list,
    _LogprobCollector,
)
from ondevice_rag.ragcore.domain.exceptions import GenerationCancelled
from ondevice_rag.ragcore.domain.objects import GenerationOptions

PROMPT_IDS = [101, 102, 103]
OPTIONS = GenerationOptions(max_tokens=16, temperature=0.0, seed=42, want_logprobs=True)


def _scores(step: int) -> np.ndarray:
    """단계마다 다른 로짓 한 줄(어휘 5개)."""
    return np.array([0.1 * step, 1.0, 2.0 - step, 0.5, -1.0], dtype=np.float32)


def _logsoftmax(row: np.ndarray) -> np.ndarray:
    row = row.astype(np.float64)
    return row - (row.max() + np.log(np.exp(row - row.max()).sum()))


class _ProcessorLlama:
    """logits_processor를 llama-cpp-python 0.3.x 순서로 부르는 가짜.

    단계 i: 처리기(input_ids = 프롬프트 + 앞서 고른 토큰, scores_i)를 부른 뒤 토큰을 고르고 내보낸다.
    마지막 토큰(종료 토큰 또는 상한)은 이어지는 호출이 없으므로 input_ids에 나타나지 않는다.
    """

    def __init__(self, chosen=(2, 4, 1), finish_reason="stop", pieces=None, fail_at=None):
        self.chosen = list(chosen)  # 단계마다 고른 토큰 id. stop이면 마지막이 종료 토큰
        self.finish_reason = finish_reason
        self.pieces = pieces or ["가", "나", "다"]
        self.fail_at = fail_at
        self.calls: list[dict] = []
        self.resets = 0
        self.closed_early = False
        self.processor_seen = None

    def reset(self):
        self.resets += 1

    def create_chat_completion(self, **kwargs):
        self.calls.append(kwargs)
        return self._stream(kwargs.get("logits_processor"))

    def _stream(self, processors):
        self.processor_seen = processors
        ids = list(PROMPT_IDS)
        try:
            yield _chunk({"role": "assistant"})
            for step, token in enumerate(self.chosen):
                if self.fail_at == step:
                    raise RuntimeError("생성 오류")
                for proc in processors or []:
                    proc(np.array(ids, dtype=np.intc), _scores(step))
                ids.append(token)
                is_eos = self.finish_reason == "stop" and step == len(self.chosen) - 1
                if not is_eos:  # 종료 토큰은 글자로 나오지 않는다
                    yield _chunk({"content": self.pieces[step]})
            yield _chunk({}, self.finish_reason)
        except GeneratorExit:
            self.closed_early = True
            raise


def _engine(llama, **kwargs) -> LlamaCppEngine:
    return LlamaCppEngine(llama, "test-model", **kwargs)


def _cancel_after_first_piece(llama, state):
    """llama._stream을 감싸 첫 조각이 나가면 취소 신호를 켠다. 원래 함수를 돌려준다."""
    original = llama._stream

    def cancelling(processors):
        for chunk in original(processors):
            state["cancel"] = True
            yield chunk

    llama._stream = cancelling
    return original


# ---------------------------------------------------------------- V-06 로그확률

def test_logprobs_match_log_softmax_of_chosen_tokens_and_count_equals_text_tokens():
    # 종료 토큰(1)으로 끝나는 3단계: 글자 토큰 2개 -> 로그확률 2개
    llama = _ProcessorLlama(chosen=(2, 4, 1), finish_reason="stop")
    output = _engine(llama).generate("p", OPTIONS)
    assert output.text == "가나"
    expected = [_logsoftmax(_scores(0))[2], _logsoftmax(_scores(1))[4]]
    assert output.token_logprobs == pytest.approx(expected)
    assert len(output.token_logprobs) == len(output.text)  # 가짜는 글자 하나가 토큰 하나
    assert all(isinstance(v, float) and v <= 0 for v in output.token_logprobs)


def test_length_finish_drops_only_the_unconfirmed_last_token():
    llama = _ProcessorLlama(chosen=(2, 4, 1), finish_reason="length")
    output = _engine(llama).generate("p", OPTIONS)
    assert output.text == "가나다"
    assert len(output.token_logprobs) == 2  # 마지막 글자 토큰은 id를 알 수 없어 빠진다
    assert output.token_logprobs[0] == pytest.approx(_logsoftmax(_scores(0))[2])


def test_only_end_token_answer_has_empty_logprobs():
    llama = _ProcessorLlama(chosen=(1,), finish_reason="stop", pieces=["x"])
    assert _engine(llama).generate("p", OPTIONS).token_logprobs == []


def test_processor_is_attached_only_for_this_call_and_returns_scores_unchanged():
    llama = _ProcessorLlama()
    engine = _engine(llama)
    engine.generate("p", OPTIONS)
    assert len(llama.processor_seen) == 1
    row = _scores(0)
    assert llama.processor_seen[0](np.array(PROMPT_IDS), row) is row
    engine.generate("p", GenerationOptions(max_tokens=16, want_logprobs=False))
    assert "logits_processor" not in llama.calls[1]  # 앞 생성의 처리기가 남지 않는다


def test_collector_does_not_alias_score_buffer():
    # llama-cpp-python은 같은 배열을 다음 단계에 덮어 쓸 수 있다
    collector = _LogprobCollector()
    buffer = _scores(0).copy()
    collector(np.array(PROMPT_IDS), buffer)
    expected = _logsoftmax(_scores(0))[3]
    buffer[:] = 99.0
    collector(np.array(PROMPT_IDS + [3]), buffer)
    assert collector.result() == pytest.approx([expected])


def test_collector_frees_pending_logits_after_result():
    collector = _LogprobCollector()
    collector(np.array(PROMPT_IDS), _scores(0))
    collector.result()
    assert collector._pending is None


def test_collector_swallows_errors_marks_invalid_and_warns_once(caplog):
    collector = _LogprobCollector()
    with caplog.at_level(logging.WARNING):
        collector(np.array(PROMPT_IDS), _scores(0))
        collector(np.array(PROMPT_IDS + [9]), _scores(1))      # 어휘 밖 토큰 -> IndexError, 밖으로 안 나간다
        collector(np.array(PROMPT_IDS + [9, 1]), _scores(2))   # 이미 무효라 더 하지 않는다
    assert collector.result() is None
    assert sum("로그확률" in r.getMessage() for r in caplog.records) == 1


def test_broken_collector_gives_none_but_generation_text_is_intact(monkeypatch):
    # 어휘 밖 토큰 id(9)를 고른 가짜 -> 수집은 무효, 생성 결과는 그대로
    llama = _ProcessorLlama(chosen=(9, 4, 1))
    output = _engine(llama).generate("p", OPTIONS)
    assert output.text == "가나"
    assert output.token_logprobs is None


def test_unexpected_input_ids_length_invalidates_collector():
    collector = _LogprobCollector()
    collector(np.array(PROMPT_IDS), _scores(0))
    collector(np.array(PROMPT_IDS + [1, 2]), _scores(1))  # 한 번에 둘이 늘었다
    assert collector.result() is None


def test_numerically_large_logits_do_not_overflow():
    collector = _LogprobCollector()
    huge = np.array([1000.0, 999.0, -1000.0, 0.0, 5.0], dtype=np.float32)
    collector(np.array(PROMPT_IDS), huge)
    collector(np.array(PROMPT_IDS + [0]), huge)
    (value,) = collector.result()
    assert np.isfinite(value) and value == pytest.approx(_logsoftmax(huge)[0])


def test_cancel_during_logprob_generation_closes_stream_and_next_generation_is_clean():
    state = {"cancel": False}
    llama = _ProcessorLlama(chosen=(2, 4, 1, 3, 0), finish_reason="length", pieces=list("abcde"))
    engine = _engine(llama, cancel_requested=lambda: state["cancel"])
    original = _cancel_after_first_piece(llama, state)
    with pytest.raises(GenerationCancelled):
        engine.generate("p", OPTIONS)
    assert llama.closed_early
    state["cancel"] = False
    llama._stream = original
    output = engine.generate("p", OPTIONS)  # 앞 생성의 수집기 상태가 섞이지 않는다
    assert len(output.token_logprobs) == 4


def test_error_during_generation_propagates_and_end_is_reported():
    ended = []
    engine = _engine(_ProcessorLlama(fail_at=1), on_generation_end=lambda: ended.append(1))
    with pytest.raises(RuntimeError):
        engine.generate("p", OPTIONS)
    assert ended == [1]


def test_logits_processor_list_uses_llama_cpp_class_when_available():
    class _List(list):
        pass

    class _Module:
        LogitsProcessorList = _List

    assert type(_logits_processor_list(_Module, len)) is _List
    assert type(_logits_processor_list(None, len)) is list  # 가짜 시험에서는 평범한 list


# ---------------------------------------------------------------- V-07 캐시 재사용

def test_default_generation_always_resets_cache():
    llama = _ProcessorLlama()
    engine = _engine(llama)
    engine.generate("같은 프롬프트", OPTIONS)
    engine.generate("같은 프롬프트", OPTIONS)
    assert llama.resets == 2  # 첫 생성은 직전 이력과 무관해야 한다(ISS-197)


def test_regeneration_reuses_cache_for_same_prompt_after_success():
    llama = _ProcessorLlama()
    engine = _engine(llama)
    engine.generate("프롬프트", OPTIONS)
    assert llama.resets == 1
    engine.generate("프롬프트", GenerationOptions(max_tokens=16, temperature=0.7, seed=11), reuse_prompt_cache=True)
    engine.generate("프롬프트", GenerationOptions(max_tokens=16, temperature=0.7, seed=23), reuse_prompt_cache=True)
    assert llama.resets == 1  # 재생성 두 번 모두 reset하지 않았다
    assert (llama.calls[1]["temperature"], llama.calls[1]["seed"]) == (0.7, 11)


def test_reuse_requested_without_prior_generation_resets():
    llama = _ProcessorLlama()
    _engine(llama).generate("프롬프트", OPTIONS, reuse_prompt_cache=True)
    assert llama.resets == 1


def test_reuse_requested_for_different_prompt_resets():
    llama = _ProcessorLlama()
    engine = _engine(llama)
    engine.generate("질문 A 프롬프트", OPTIONS)
    engine.generate("질문 B 프롬프트", OPTIONS, reuse_prompt_cache=True)
    assert llama.resets == 2


def test_same_question_asked_again_as_first_generation_resets():
    llama = _ProcessorLlama()
    engine = _engine(llama)
    engine.generate("프롬프트", OPTIONS)
    engine.generate("프롬프트", OPTIONS, reuse_prompt_cache=True)
    engine.generate("프롬프트", OPTIONS)  # 같은 질문을 다시 첫 생성으로 물어도 reset
    assert llama.resets == 2


@pytest.mark.parametrize("how", ["error", "cancel"])
def test_cache_is_not_trusted_after_failed_generation(how):
    state = {"cancel": False}
    llama = _ProcessorLlama(chosen=(2, 4, 1, 3), finish_reason="length", pieces=list("abcd"))
    engine = _engine(llama, cancel_requested=lambda: state["cancel"])
    engine.generate("프롬프트", OPTIONS)  # 성공해서 캐시를 채운다
    resets = llama.resets
    original = llama._stream
    if how == "error":
        llama.fail_at = 1
        with pytest.raises(RuntimeError):
            engine.generate("프롬프트", OPTIONS, reuse_prompt_cache=True)
        llama.fail_at = None
    else:
        _cancel_after_first_piece(llama, state)
        with pytest.raises(GenerationCancelled):
            engine.generate("프롬프트", OPTIONS, reuse_prompt_cache=True)
        llama._stream = original
        state["cancel"] = False
    assert llama.resets == resets  # 재사용 요청이라 이 실패 생성은 reset하지 않았다
    engine.generate("프롬프트", OPTIONS, reuse_prompt_cache=True)
    assert llama.resets == resets + 1  # 실패 뒤에는 캐시를 믿지 않고 reset한다


def test_engine_without_reset_method_still_generates():
    class _NoReset(_ProcessorLlama):
        reset = None

    assert _engine(_NoReset()).generate("p", OPTIONS).text == "가나"


def test_regeneration_does_not_reuse_cache_when_only_the_system_prompt_differs():
    """ISS-014: 캐시 재사용 판단은 시스템·사용자 메시지 둘 다로 한다."""
    llama = _ProcessorLlama()
    engine = _engine(llama)
    engine.generate("프롬프트", OPTIONS, system_prompt="지시 A")
    engine.generate("프롬프트", OPTIONS, reuse_prompt_cache=True, system_prompt="지시 B")
    assert llama.resets == 2


def test_regeneration_reuses_cache_for_the_same_system_and_user_messages():
    llama = _ProcessorLlama()
    engine = _engine(llama)
    engine.generate("프롬프트", OPTIONS, system_prompt="지시 A")
    engine.generate("프롬프트", OPTIONS, reuse_prompt_cache=True, system_prompt="지시 A")
    assert llama.resets == 1
