"""Generate one answer and attach sources from the evidence actually used."""
from __future__ import annotations
import inspect
from ..domain.enums import ProcessingMode
from ..domain.exceptions import GenerationCancelled
from ..domain.objects import GeneratedAnswer, GenerationOptions, SourceRef
from .evidence_prompt_builder import EvidencePromptBuilder


class AnswerGenerator:
    DEFAULT_K = {"ECO": 3, "NORMAL": 6, "SAFE": 10}
    DEFAULT_MAX_TOKENS = {"ECO": 256, "NORMAL": 384, "SAFE": 512}
    # count_tokens() counts only the prompt text. The chat template adds tokens at
    # generation time (Qwen2.5: default system sentence + role markers, about 30),
    # and when the prompt grows past n_ctx, llama-cpp-python silently shortens the
    # output limit. Keep headroom (twice the measured amount) in the reserve.
    CHAT_TEMPLATE_RESERVE = 64

    def __init__(self, prompt_builder=None, k_by_mode=None, tokens_by_mode=None, seed: int = 42):
        self.k_by_mode = {**self.DEFAULT_K, **(k_by_mode or {})}
        self.tokens_by_mode = {**self.DEFAULT_MAX_TOKENS, **(tokens_by_mode or {})}
        self.seed = seed
        self.prompt_builder = prompt_builder or EvidencePromptBuilder()

    def generate(self, question: str, evidence, mode: ProcessingMode, engine, cancel_requested=None) -> GeneratedAnswer:
        if mode is ProcessingMode.ABSTAIN:
            raise ValueError("ABSTAIN must not call an LLM")
        if cancel_requested is not None and cancel_requested():
            raise GenerationCancelled("Query cancelled")
        chosen = tuple(evidence)[:int(self.k_by_mode[mode.value])]
        if not chosen:
            raise ValueError("No evidence to generate an answer")
        limit = int(self.tokens_by_mode[mode.value])
        if limit <= 0:
            raise ValueError("The output token budget must be positive")
        # Use a model-specific token counter when the engine exposes one.
        counter = getattr(engine, "count_tokens", None)
        if not callable(counter):
            counter = None
        prompt, actual_hits = self.prompt_builder.build_with_evidence(
            question, chosen, reserve_tokens=limit + self.CHAT_TEMPLATE_RESERVE,
            token_counter=counter)
        options = GenerationOptions(max_tokens=limit, temperature=0, seed=self.seed, want_logprobs=False)
        generate = engine.generate
        kwargs = {}
        try:
            parameters = inspect.signature(generate).parameters
            if "cancel_requested" in parameters or any(
                item.kind is inspect.Parameter.VAR_KEYWORD for item in parameters.values()
            ):
                kwargs["cancel_requested"] = cancel_requested
        except (TypeError, ValueError):
            pass
        response = generate(prompt, options, **kwargs)
        if cancel_requested is not None and cancel_requested():
            raise GenerationCancelled("Query cancelled")
        sources = tuple(SourceRef(i, hit.doc_name, hit.version, hit.page, hit.section, hit.chunk_id)
                        for i, hit in enumerate(actual_hits, 1))
        return GeneratedAnswer(str(response.text), sources, mode, len(actual_hits), engine.model_id, prompt,
                               tuple(response.token_logprobs) if response.token_logprobs is not None else None, self.seed)
