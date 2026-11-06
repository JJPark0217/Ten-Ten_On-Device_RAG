"""LlamaCppEngine 시험(C-30 생성, C-31 중단 콜백).

실제 모델 파일 없이, llama-cpp-python의 create_chat_completion(stream=True)과 같은 모양의
조각을 내보내는 가짜 Llama로 시험한다. 조각 모양은 llama-cpp-python의 OpenAI 호환 형식이다:
첫 조각 delta={"role": "assistant"}, 이어서 delta={"content": ...}, 마지막 delta={} + finish_reason.
"""

from __future__ import annotations

import sys
import types

import pytest

from ondevice_rag.ragcore.adapters.llama_cpp_engine import N_CTX, LlamaCppEngine, _resolve_gguf
from ondevice_rag.ragcore.domain.exceptions import GenerationCancelled
from ondevice_rag.ragcore.domain.objects import GenerationOptions, LlmOutput


def _chunk(delta: dict, finish_reason: str | None = None) -> dict:
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "test.gguf",
        "choices": [{"index": 0, "delta": delta, "logprobs": None, "finish_reason": finish_reason}],
    }


class _FakeLlama:
    """llama_cpp.Llama의 create_chat_completion(stream=True) 흉내.

    tokens를 한 조각씩 내보내고, 몇 조각을 실제로 내보냈는지와 생성이 중간에 닫혔는지 기록한다.
    """

    def __init__(self, tokens=("1. ", "주 차단기를 ", "내린다 [1]"), finish_reason="stop", error=None):
        self.tokens = list(tokens)
        self.finish_reason = finish_reason
        self.error = error
        self.calls: list[dict] = []
        self.yielded = 0
        self.closed_early = False

    def create_chat_completion(self, **kwargs):
        self.calls.append(kwargs)
        assert kwargs.get("stream") is True
        return self._stream()

    def _stream(self):
        try:
            yield _chunk({"role": "assistant"})
            for token in self.tokens:
                if self.error is not None:
                    raise self.error
                self.yielded += 1
                yield _chunk({"content": token})
            yield _chunk({}, self.finish_reason)
        except GeneratorExit:
            self.closed_early = True
            raise


OPTIONS = GenerationOptions(max_tokens=384, temperature=0.0, seed=42)


def _engine(llama=None, **kwargs) -> LlamaCppEngine:
    return LlamaCppEngine(llama or _FakeLlama(), "qwen2.5-1.5b-instruct-q4_k_m", **kwargs)


# ---------------------------------------------------------------- C-30 생성

def test_generate_joins_streamed_tokens():
    output = _engine().generate("질문 프롬프트", OPTIONS)
    assert isinstance(output, LlmOutput)
    assert output.text == "1. 주 차단기를 내린다 [1]"
    assert output.token_logprobs is None  # 검증 확장(V-06)에서 채운다
    assert output.elapsed_ms >= 0


def test_generate_passes_prompt_and_options_through_chat_template():
    llama = _FakeLlama()
    _engine(llama).generate("질문 프롬프트", OPTIONS)
    call = llama.calls[0]
    assert call["messages"] == [{"role": "user", "content": "질문 프롬프트"}]
    assert (call["max_tokens"], call["temperature"], call["seed"]) == (384, 0.0, 42)


def test_regeneration_options_are_passed_as_given():
    llama = _FakeLlama()
    _engine(llama).generate("p", GenerationOptions(max_tokens=512, temperature=0.7, seed=11))
    assert (llama.calls[0]["temperature"], llama.calls[0]["seed"]) == (0.7, 11)


def test_model_id_is_exposed_for_generated_answer():
    assert _engine().model_id == "qwen2.5-1.5b-instruct-q4_k_m"


def test_length_finish_is_logged(caplog):
    with caplog.at_level("DEBUG"):
        _engine(_FakeLlama(finish_reason="length")).generate("p", OPTIONS)
    assert "상한" in caplog.text


# ---------------------------------------------------------------- C-31 중단 콜백

def test_cancel_stops_generation_at_next_token():
    llama = _FakeLlama(tokens=[f"t{i}" for i in range(100)])
    checks = {"n": 0}

    def cancel_after_three_tokens() -> bool:
        checks["n"] += 1
        return llama.yielded >= 3

    with pytest.raises(GenerationCancelled):
        _engine(llama, cancel_requested=cancel_after_three_tokens).generate("p", OPTIONS)
    assert llama.yielded == 3  # 100개를 다 만들지 않고 멈춘다
    assert llama.closed_early  # 남은 생성을 닫는다


def test_already_cancelled_does_not_start_generation():
    llama = _FakeLlama()
    ended = []
    engine = _engine(llama, cancel_requested=lambda: True, on_generation_end=lambda: ended.append(1))
    with pytest.raises(GenerationCancelled):
        engine.generate("p", OPTIONS)
    assert llama.calls == []
    assert ended == []  # 생성하지 않았으므로 '생성 끝'도 알리지 않는다(D-02가 괜히 기다리지 않게)


def test_logprobs_request_fails_loudly_until_v06():
    llama = _FakeLlama()
    ended = []
    engine = _engine(llama, on_generation_end=lambda: ended.append(1))
    with pytest.raises(NotImplementedError):
        engine.generate("p", GenerationOptions(max_tokens=10, want_logprobs=True))
    assert llama.calls == []
    assert ended == []


# ---------------------------------------------------------------- 생성 종료 알림 (D-02와 연결)

@pytest.mark.parametrize(
    "case", ["success", "cancelled", "error"],
)
def test_generation_end_is_reported_every_time(case):
    ended = []
    llama = _FakeLlama(error=RuntimeError("llama 오류") if case == "error" else None)
    cancel = (lambda: llama.yielded >= 1) if case == "cancelled" else None
    engine = _engine(llama, cancel_requested=cancel, on_generation_end=lambda: ended.append(case))

    if case == "success":
        engine.generate("p", OPTIONS)
    else:
        with pytest.raises((GenerationCancelled, RuntimeError)):
            engine.generate("p", OPTIONS)
    assert ended == [case]


def test_failing_end_callback_does_not_break_generation(caplog):
    def broken() -> None:
        raise RuntimeError("ARC 오류")

    output = _engine(on_generation_end=broken).generate("p", OPTIONS)
    assert output.text
    assert "생성 종료 알림" in caplog.text


# ---------------------------------------------------------------- 모델 적재

@pytest.fixture
def fake_llama_cpp(monkeypatch):
    """llama_cpp 모듈 자리에 가짜를 넣고, Llama 생성 인자를 기록한다."""
    created: dict = {}

    class FakeLlamaClass(_FakeLlama):
        def __init__(self, **kwargs):
            created.update(kwargs)
            super().__init__()

    monkeypatch.setitem(sys.modules, "llama_cpp", types.SimpleNamespace(Llama=FakeLlamaClass))
    return created


def test_from_path_loads_single_gguf_in_folder(tmp_path, fake_llama_cpp):
    model_file = tmp_path / "qwen2.5-1.5b-instruct-q4_k_m.gguf"
    model_file.write_bytes(b"GGUF")
    ended = []
    engine = LlamaCppEngine.from_path(tmp_path, on_generation_end=lambda: ended.append(1))

    assert fake_llama_cpp["model_path"] == str(model_file)
    assert fake_llama_cpp["n_ctx"] == N_CTX == 4096
    assert fake_llama_cpp["verbose"] is False
    assert engine.model_id == "qwen2.5-1.5b-instruct-q4_k_m"
    engine.generate("p", OPTIONS)
    assert ended == [1]


def test_from_path_uses_all_cpu_cores_by_default(tmp_path, fake_llama_cpp, monkeypatch):
    # llama-cpp-python 기본값은 코어의 절반이라 Pi 5(4코어)에서 2개만 쓴다
    monkeypatch.setattr("os.cpu_count", lambda: 4)
    (tmp_path / "m.gguf").write_bytes(b"GGUF")
    LlamaCppEngine.from_path(tmp_path)
    assert fake_llama_cpp["n_threads"] == 4


def test_from_path_keeps_explicit_thread_count(tmp_path, fake_llama_cpp):
    (tmp_path / "m.gguf").write_bytes(b"GGUF")
    LlamaCppEngine.from_path(tmp_path, n_threads=3)
    assert fake_llama_cpp["n_threads"] == 3


@pytest.mark.parametrize("names", [[], ["a.gguf", "b.gguf"], ["a-00001-of-00002.gguf", "b.gguf"]])
def test_folder_must_hold_exactly_one_model(tmp_path, names):
    for name in names:
        (tmp_path / name).write_bytes(b"GGUF")
    with pytest.raises(FileNotFoundError):
        _resolve_gguf(tmp_path)


def test_uppercase_extension_is_found(tmp_path):
    model_file = tmp_path / "Qwen2.5-1.5B-Instruct-Q4_K_M.GGUF"
    model_file.write_bytes(b"GGUF")
    assert _resolve_gguf(tmp_path) == model_file


def test_split_model_loads_from_first_part(tmp_path, fake_llama_cpp):
    for part in ("00001", "00002"):
        (tmp_path / f"qwen2.5-1.5b-instruct-q4_k_m-{part}-of-00002.gguf").write_bytes(b"GGUF")
    engine = LlamaCppEngine.from_path(tmp_path)
    assert fake_llama_cpp["model_path"].endswith("-00001-of-00002.gguf")
    assert engine.model_id == "qwen2.5-1.5b-instruct-q4_k_m"  # 조각 번호는 모델 이름에서 뺀다
