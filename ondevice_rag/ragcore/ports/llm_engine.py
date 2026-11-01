"""LLM 포트 (상세설계서 4.2절).

서버: OllamaEngine / 단말기: LlamaCppEngine
GenerationOptions: max_tokens, temperature, seed, want_logprobs
LlmOutput: text, token_logprobs(list[float] | None), elapsed_ms
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from ondevice_rag.ragcore.domain.objects import GenerationOptions, LlmOutput


class LlmEngine(Protocol):
    model_id: str

    def generate(self, prompt: str, options: GenerationOptions) -> LlmOutput: ...
