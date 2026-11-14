"""Generate one answer and attach sources from the actual prompt chunks."""
from __future__ import annotations
from ..domain.enums import ProcessingMode
from ..domain.objects import GeneratedAnswer, GenerationOptions, SourceRef
from .evidence_prompt_builder import EvidencePromptBuilder


class AnswerGenerator:
    def __init__(self, prompt_builder=None, k_by_mode=None, tokens_by_mode=None, seed: int = 42):
        self.k_by_mode = k_by_mode or {"ECO": 3, "NORMAL": 6, "SAFE": 10}
        self.tokens_by_mode = tokens_by_mode or {"ECO": 256, "NORMAL": 384, "SAFE": 512}
        self.seed = seed
        self.prompt_builder = prompt_builder or EvidencePromptBuilder()

    def generate(self, question: str, evidence, mode: ProcessingMode, engine) -> GeneratedAnswer:
        if mode is ProcessingMode.ABSTAIN:
            raise ValueError("ABSTAIN must not call an LLM")
        chosen = tuple(evidence)[:int(self.k_by_mode[mode.value])]
        if not chosen:
            raise ValueError("No evidence to generate an answer")
        limit = int(self.tokens_by_mode[mode.value])
        # Leave room for the output within the model's context.
        prompt = self.prompt_builder.build(question, chosen, reserve_tokens=limit)
        options = GenerationOptions(max_tokens=limit, temperature=0, seed=self.seed, want_logprobs=False)
        response = engine.generate(prompt, options)
        sources = tuple(SourceRef(i, hit.doc_name, hit.version, hit.page, hit.section, hit.chunk_id)
                        for i, hit in enumerate(chosen, 1))
        return GeneratedAnswer(str(response.text), sources, mode, len(chosen), engine.model_id, prompt,
                               tuple(response.token_logprobs) if response.token_logprobs is not None else None, self.seed)
