"""AnswerGenerator.regenerate 시험(V-05)과 want_logprobs 전달."""
from __future__ import annotations

import dataclasses

import pytest

from ondevice_rag.device.verification.contracts import AnswerRegenerator
from ondevice_rag.ragcore.domain.enums import ProcessingMode
from ondevice_rag.ragcore.domain.exceptions import GenerationCancelled
from ondevice_rag.ragcore.domain.objects import GeneratedAnswer, GenerationOptions, LlmOutput, SourceRef
from ondevice_rag.ragcore.generation.answer_generator import AnswerGenerator

SOURCES = (SourceRef(1, "매뉴얼", "v1", 3, "점검", "c-1"),)


def _answer(mode=ProcessingMode.NORMAL, prompt="근거와 질문이 든 프롬프트", seed=42) -> GeneratedAnswer:
    return GeneratedAnswer("첫 답변", SOURCES, mode, 4, "first-model", prompt, (-0.1, -0.2), seed)


class _Engine:
    model_id = "regen-model"

    def __init__(self, logprobs=(-0.5, -0.6)):
        self.calls = []
        self.logprobs = logprobs

    def generate(self, prompt, options):
        self.calls.append((prompt, options))
        return LlmOutput("새 답변", list(self.logprobs) if self.logprobs is not None else None, 1.0)


class _CacheEngine(_Engine):
    def generate(self, prompt, options, *, reuse_prompt_cache=False, cancel_requested=None):
        self.calls.append((prompt, options, reuse_prompt_cache, cancel_requested))
        return LlmOutput("새 답변", [-0.5], 1.0)


def test_regenerate_satisfies_contract_protocol():
    assert isinstance(AnswerGenerator(), AnswerRegenerator)


def test_regenerate_replaces_only_text_logprobs_seed_and_model_id():
    first = _answer()
    engine = _Engine()
    new = AnswerGenerator().regenerate(first, 11, engine, temperature=0.7)
    assert new == dataclasses.replace(first, text="새 답변", token_logprobs=(-0.5, -0.6), seed=11,
                                      model_id="regen-model")
    assert (new.sources, new.mode, new.k, new.prompt) == (first.sources, first.mode, first.k, first.prompt)
    assert first.text == "첫 답변" and first.seed == 42  # 원본은 그대로


def test_regenerate_uses_prompt_as_is_and_mode_token_limit():
    engine = _Engine()
    generator = AnswerGenerator(tokens_by_mode={"SAFE": 700})
    generator.regenerate(_answer(ProcessingMode.SAFE), 23, engine, temperature=0.5)
    prompt, options = engine.calls[0]
    assert prompt == "근거와 질문이 든 프롬프트"
    assert options == GenerationOptions(max_tokens=700, temperature=0.5, seed=23, want_logprobs=False)


@pytest.mark.parametrize("mode,limit", [(ProcessingMode.ECO, 256), (ProcessingMode.NORMAL, 384), (ProcessingMode.SAFE, 512)])
def test_regenerate_default_token_limit_per_mode(mode, limit):
    engine = _Engine()
    AnswerGenerator().regenerate(_answer(mode), 1, engine, temperature=0.7)
    assert engine.calls[0][1].max_tokens == limit


def test_want_logprobs_is_passed_to_first_generation_and_regeneration():
    engine = _Engine()
    generator = AnswerGenerator(want_logprobs=True)
    generator.regenerate(_answer(), 5, engine, temperature=0.7)
    assert engine.calls[0][1].want_logprobs is True


def test_want_logprobs_default_is_false():
    engine = _Engine()
    AnswerGenerator().regenerate(_answer(), 5, engine, temperature=0.7)
    assert engine.calls[0][1].want_logprobs is False


def test_engine_without_logprobs_gives_none():
    new = AnswerGenerator().regenerate(_answer(), 5, _Engine(logprobs=None), temperature=0.7)
    assert new.token_logprobs is None


def test_regenerate_asks_for_prompt_cache_reuse_only_if_engine_accepts_it():
    cache_engine = _CacheEngine()
    AnswerGenerator().regenerate(_answer(), 5, cache_engine, temperature=0.7)
    assert cache_engine.calls[0][2] is True
    plain = _Engine()
    AnswerGenerator().regenerate(_answer(), 5, plain, temperature=0.7)  # 못 받는 엔진(서버)도 그대로 동작
    assert len(plain.calls) == 1


def test_cancel_signal_is_passed_to_engine_when_accepted():
    engine = _CacheEngine()

    def signal():
        return False

    AnswerGenerator().regenerate(_answer(), 5, engine, temperature=0.7, cancel_requested=signal)
    assert engine.calls[0][3] is signal


def test_cancel_before_call_raises_without_calling_engine():
    engine = _Engine()
    with pytest.raises(GenerationCancelled):
        AnswerGenerator().regenerate(_answer(), 5, engine, temperature=0.7, cancel_requested=lambda: True)
    assert engine.calls == []


def test_cancel_during_generation_raises_cancelled():
    flag = {"on": False}

    class _CancellingEngine(_Engine):
        def generate(self, prompt, options):
            flag["on"] = True
            return super().generate(prompt, options)

    with pytest.raises(GenerationCancelled):
        AnswerGenerator().regenerate(_answer(), 5, _CancellingEngine(), temperature=0.7,
                                     cancel_requested=lambda: flag["on"])


def test_abstain_answer_is_rejected():
    engine = _Engine()
    with pytest.raises(ValueError):
        AnswerGenerator().regenerate(_answer(ProcessingMode.ABSTAIN), 5, engine, temperature=0.7)
    assert engine.calls == []


@pytest.mark.parametrize("prompt", ["", "   \n", None])
def test_empty_prompt_is_rejected(prompt):
    with pytest.raises(ValueError):
        AnswerGenerator().regenerate(_answer(prompt=prompt), 5, _Engine(), temperature=0.7)


@pytest.mark.parametrize("seed", [None, 1.5, "7", True])
def test_non_integer_seed_is_rejected(seed):
    engine = _Engine()
    with pytest.raises(ValueError):
        AnswerGenerator().regenerate(_answer(), seed, engine, temperature=0.7)
    assert engine.calls == []


def test_nonpositive_token_limit_is_rejected():
    with pytest.raises(ValueError):
        AnswerGenerator(tokens_by_mode={"NORMAL": 0}).regenerate(_answer(), 5, _Engine(), temperature=0.7)


# ---------------------------------------------------------------- 시스템 지시문 (ISS-014, #126 후속)

class _SystemEngine(_Engine):
    def generate(self, prompt, options, *, system_prompt=None):
        self.calls.append((prompt, options, system_prompt))
        return LlmOutput("새 답변", None, 1.0)


def _chat_answer():
    return dataclasses.replace(_answer(prompt="[근거]\n[1] 근거\n[질문] 질문"), system_prompt="지시문")


def test_regenerate_passes_system_prompt_separately_when_engine_accepts_it():
    engine = _SystemEngine()
    AnswerGenerator().regenerate(_chat_answer(), 5, engine, temperature=0.7)
    prompt, _options, system_prompt = engine.calls[0]
    assert (prompt, system_prompt) == ("[근거]\n[1] 근거\n[질문] 질문", "지시문")


def test_regenerate_joins_system_prompt_for_engine_without_system_message():
    # 지시문을 따로 받지 못하는 엔진에서도 지시문이 빠지지 않고, 한 덩어리 프롬프트 모양으로 들어간다.
    engine = _Engine()
    new = AnswerGenerator().regenerate(_chat_answer(), 5, engine, temperature=0.7)
    prompt, _options = engine.calls[0]
    assert prompt == "[시스템] 지시문\n[근거]\n[1] 근거\n[질문] 질문"
    # 결과에는 실제로 보낸 프롬프트를 남긴다.
    assert (new.prompt, new.system_prompt) == ("[시스템] 지시문\n[근거]\n[1] 근거\n[질문] 질문", None)


def test_regenerate_without_system_prompt_keeps_prompt_as_is():
    engine = _Engine()
    AnswerGenerator().regenerate(_answer(), 5, engine, temperature=0.7)
    assert engine.calls[0][0] == "근거와 질문이 든 프롬프트"


class _UnreadableGenerate:
    """inspect.signature가 TypeError를 내는 호출 객체(시그니처를 못 읽는 엔진)."""
    __signature__ = 1

    def __init__(self):
        self.calls = []

    def __call__(self, prompt, options, **kwargs):
        self.calls.append((prompt, kwargs))
        return LlmOutput("새 답변", None, 1.0)


def test_regenerate_joins_system_prompt_when_engine_signature_is_unreadable():
    # 시그니처를 못 읽으면 system_prompt를 넘기지 못하므로, 지시문을 합쳐서라도 지킨다.
    engine = dataclasses.make_dataclass("UnreadableEngine", ["model_id", "generate"])("x", _UnreadableGenerate())
    AnswerGenerator().regenerate(_chat_answer(), 5, engine, temperature=0.7)
    prompt, kwargs = engine.generate.calls[0]
    assert prompt == "[시스템] 지시문\n[근거]\n[1] 근거\n[질문] 질문"
    assert kwargs == {}


def test_regenerate_keeps_split_prompt_when_engine_takes_system_message():
    new = AnswerGenerator().regenerate(_chat_answer(), 5, _SystemEngine(), temperature=0.7)
    assert (new.prompt, new.system_prompt) == ("[근거]\n[1] 근거\n[질문] 질문", "지시문")


def test_first_generation_sends_one_block_prompt_to_engine_without_system_message():
    # 시스템 메시지를 받지 못하는 엔진(단말기 LlamaCppEngine 같은 꼴)에는 지시문이 든 한 덩어리를 보내고,
    # 결과에도 system_prompt를 남기지 않는다.
    from types import SimpleNamespace
    from ondevice_rag.ragcore.generation.evidence_prompt_builder import EvidencePromptBuilder
    hit = SimpleNamespace(doc_name="매뉴얼", version="1.0", page=1, section="점검", chunk_id="c1", text="압력 3 bar")
    engine = _Engine()
    answer = AnswerGenerator(prompt_builder=EvidencePromptBuilder(n_ctx=4096, reserve_tokens=0)).generate(
        "압력은?", [hit], ProcessingMode.NORMAL, engine)
    assert answer.system_prompt is None
    assert engine.calls[0][0].startswith(EvidencePromptBuilder.HEADER)


def test_regenerate_with_llama_cpp_engine_sends_system_message_and_reuses_cache():
    """ISS-014: 단말기 엔진(LlamaCppEngine)도 시스템 메시지를 따로 받고, 재생성은 같은 두 메시지로 캐시를 이어 쓴다."""
    from ondevice_rag.ragcore.adapters.llama_cpp_engine import LlamaCppEngine

    class _Llama:
        def __init__(self):
            self.calls, self.resets = [], 0

        def reset(self):
            self.resets += 1

        def create_chat_completion(self, **kwargs):
            self.calls.append(kwargs)
            return iter([{"choices": [{"delta": {"content": "답"}, "finish_reason": "stop"}]}])

    llama = _Llama()
    engine = LlamaCppEngine(llama, "qwen")
    answer = _chat_answer()
    engine.generate(answer.prompt, GenerationOptions(max_tokens=16, temperature=0, seed=42), system_prompt=answer.system_prompt)   # 첫 생성(같은 두 메시지)
    AnswerGenerator().regenerate(answer, 5, engine, temperature=0.7)
    assert [m["role"] for m in llama.calls[1]["messages"]] == ["system", "user"]
    assert llama.calls[1]["messages"][0]["content"] == "지시문"
    assert llama.resets == 1                                 # 재생성은 reset하지 않았다
