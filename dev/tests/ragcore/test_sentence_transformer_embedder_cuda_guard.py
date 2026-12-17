"""NVIDIA 드라이버가 없는 PC에서 CUDA판 torch가 프로세스를 죽이지 않게 막는지 (PR #157 시험 결과 문제 1).

torch 2.15.0+cu132를 드라이버 없는 Windows에서 쓰면 transformers가 모델을 돌리며 부르는
torch.cuda.is_current_stream_capturing()이 예외 없이 프로세스를 끝낸다(0xC0000005). 실제 torch 없이
가짜 torch·sentence_transformers 모듈로 어댑터가 그 함수를 바꾸는지만 본다.
"""
from __future__ import annotations

import sys
import types

import numpy as np
import pytest

from ondevice_rag.ragcore.adapters import sentence_transformer_embedder as adapter


def _fake_torch(available):
    calls = []

    def is_available():
        if isinstance(available, Exception):
            raise available
        return available

    def crashing_probe():
        calls.append("probe")
        raise AssertionError("이 함수를 부르면 드라이버 없는 PC에서 프로세스가 죽는다")

    graphs = types.SimpleNamespace(is_current_stream_capturing=crashing_probe)
    cuda = types.SimpleNamespace(is_available=is_available, is_current_stream_capturing=crashing_probe, graphs=graphs)
    return types.SimpleNamespace(cuda=cuda), crashing_probe, calls


class _FakeModel:
    def __init__(self, path, device, local_files_only):
        self.device = device

    def get_sentence_embedding_dimension(self):
        return 3

    def encode(self, texts, **kwargs):
        # transformers가 모델을 돌릴 때처럼 매번 캡처 여부를 묻는다.
        assert sys.modules["torch"].cuda.is_current_stream_capturing() is False
        return np.ones((len(texts), 3), dtype=np.float32)


@pytest.fixture
def fake_sentence_transformers(monkeypatch):
    module = types.ModuleType("sentence_transformers")

    def module_getattr(name):
        # 어댑터가 SentenceTransformer를 꺼내는 순간에는 가드가 이미 돌았어야 한다(transformers보다 먼저).
        if name != "SentenceTransformer":
            raise AttributeError(name)
        assert sys.modules["torch"].cuda.is_current_stream_capturing() is False
        return _FakeModel

    module.__getattr__ = module_getattr
    monkeypatch.setitem(sys.modules, "sentence_transformers", module)
    return module


@pytest.mark.parametrize("available", [False, RuntimeError("no driver")])
def test_probe_answers_false_without_usable_cuda(monkeypatch, fake_sentence_transformers, available):
    torch, original, calls = _fake_torch(available)
    monkeypatch.setitem(sys.modules, "torch", torch)

    embedder = adapter.SentenceTransformerEmbedder("multilingual-e5-small", "models/e5", device="cpu")

    assert torch.cuda.is_current_stream_capturing is not original
    assert torch.cuda.is_current_stream_capturing() is False
    assert torch.cuda.graphs.is_current_stream_capturing() is False
    assert embedder.embed_query("질문").shape == (1, 3)
    assert embedder.embed_texts(["가", "나"]).shape == (2, 3)
    assert calls == []


def test_probe_untouched_when_cuda_is_available(monkeypatch):
    torch, original, _ = _fake_torch(True)
    monkeypatch.setitem(sys.modules, "torch", torch)

    adapter._guard_cuda_capture_probe()

    assert torch.cuda.is_current_stream_capturing is original
    assert torch.cuda.graphs.is_current_stream_capturing is original


def test_guard_skips_torch_without_the_probe(monkeypatch):
    cuda = types.SimpleNamespace(is_available=lambda: False)
    monkeypatch.setitem(sys.modules, "torch", types.SimpleNamespace(cuda=cuda))

    adapter._guard_cuda_capture_probe()

    assert not hasattr(cuda, "is_current_stream_capturing")


def test_guard_does_nothing_without_torch(monkeypatch):
    monkeypatch.setitem(sys.modules, "torch", None)   # import torch → ImportError

    adapter._guard_cuda_capture_probe()


def test_transformers_still_asks_torch_cuda_for_capture_state():
    """서버 venv처럼 transformers가 있을 때만 돈다. 잠금 파일의 transformers 판을 올려 호출 방식이 바뀌면 알린다."""
    transformers_utils = pytest.importorskip("transformers.utils.import_utils")
    import inspect

    probe = getattr(transformers_utils, "is_cuda_stream_capturing", None)
    if probe is None:
        pytest.skip("이 transformers 판에는 is_cuda_stream_capturing이 없다")
    assert "torch.cuda.is_current_stream_capturing" in inspect.getsource(probe)
