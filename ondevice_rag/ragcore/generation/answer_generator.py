"""Generate one answer and attach sources from the evidence actually used."""
from __future__ import annotations
import dataclasses
import inspect
import logging
from ..domain.enums import ProcessingMode
from ..domain.exceptions import GenerationCancelled
from ..domain.objects import GeneratedAnswer, GenerationOptions, SourceRef
from .evidence_prompt_builder import EvidencePromptBuilder

logger = logging.getLogger(__name__)


class AnswerGenerator:
    DEFAULT_K = {"ECO": 3, "NORMAL": 6, "SAFE": 10}
    DEFAULT_MAX_TOKENS = {"ECO": 256, "NORMAL": 384, "SAFE": 512}
    # count_tokens() counts only the prompt text. The chat template adds tokens at
    # generation time (Qwen2.5: default system sentence + role markers, about 30),
    # and when the prompt grows past n_ctx, llama-cpp-python silently shortens the
    # output limit. Keep headroom (twice the measured amount) in the reserve.
    CHAT_TEMPLATE_RESERVE = 64

    def __init__(self, prompt_builder=None, k_by_mode=None, tokens_by_mode=None, seed: int = 42,
                 want_logprobs: bool = False):
        self.k_by_mode = {**self.DEFAULT_K, **(k_by_mode or {})}
        self.tokens_by_mode = {**self.DEFAULT_MAX_TOKENS, **(tokens_by_mode or {})}
        self.seed = seed
        self.want_logprobs = bool(want_logprobs)  # 검증 확장(V-05·V-06): 토큰 로그확률을 엔진에 요청할지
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
        try:
            parameters = inspect.signature(engine.generate).parameters
            supports_system_prompt = (
                "system_prompt" in parameters
                or any(item.kind is inspect.Parameter.VAR_KEYWORD for item in parameters.values())
            )
        except (TypeError, ValueError):
            supports_system_prompt = False

        system_prompt = None
        if supports_system_prompt and callable(getattr(self.prompt_builder, "build_chat_with_evidence", None)):
            system_prompt, prompt, actual_hits = self.prompt_builder.build_chat_with_evidence(
                question, chosen, reserve_tokens=limit + self.CHAT_TEMPLATE_RESERVE,
                token_counter=counter)
        else:
            prompt, actual_hits = self.prompt_builder.build_with_evidence(
                question, chosen, reserve_tokens=limit + self.CHAT_TEMPLATE_RESERVE,
                token_counter=counter)
        options = GenerationOptions(max_tokens=limit, temperature=0, seed=self.seed,
                                   want_logprobs=self.want_logprobs)
        kwargs = self._engine_kwargs(engine, cancel_requested, system_prompt=system_prompt)
        generate = engine.generate
        response = generate(prompt, options, **kwargs)
        if cancel_requested is not None and cancel_requested():
            raise GenerationCancelled("Query cancelled")
        sources = tuple(SourceRef(i, hit.doc_name, hit.version, hit.page, hit.section, hit.chunk_id)
                        for i, hit in enumerate(actual_hits, 1))
        return GeneratedAnswer(
            str(response.text), sources, mode, len(actual_hits), engine.model_id, prompt,
            tuple(response.token_logprobs) if response.token_logprobs is not None else None,
            self.seed, system_prompt=system_prompt, truncated=bool(getattr(response, "truncated", False)),
        )

    @staticmethod
    def takes_system_prompt(engine) -> bool:
        """engine.generate가 system_prompt를 받는지(이름이 있거나 **kwargs). 시그니처를 못 읽으면 False."""
        try:
            parameters = inspect.signature(engine.generate).parameters
        except (TypeError, ValueError):
            return False
        return ("system_prompt" in parameters
                or any(item.kind is inspect.Parameter.VAR_KEYWORD for item in parameters.values()))

    @staticmethod
    def _engine_kwargs(engine, cancel_requested, **optional) -> dict:
        """engine.generate가 받는 선택 인자만 골라 넘긴다(포트 시그니처는 prompt·options뿐이다).

        cancel_requested는 받을 수 있으면 그대로 넘기고, optional(예: reuse_prompt_cache)은 값이 있는 것만
        엔진이 이름을 받을 때 넘긴다. **kwargs를 받는 엔진은 모두 받는다.
        """
        kwargs: dict = {}
        try:
            parameters = inspect.signature(engine.generate).parameters
        except (TypeError, ValueError):
            return kwargs
        takes_any = any(item.kind is inspect.Parameter.VAR_KEYWORD for item in parameters.values())
        if "cancel_requested" in parameters or takes_any:
            kwargs["cancel_requested"] = cancel_requested
        for name, value in optional.items():
            if name in parameters or takes_any:
                kwargs[name] = value
        return kwargs

    def regenerate(self, answer: GeneratedAnswer, seed: int, engine, *, temperature: float,
                   cancel_requested=None) -> GeneratedAnswer:
        """같은 프롬프트로 다른 시드·온도로 다시 생성한다(V-05, AnswerRegenerator 계약).

        answer.prompt를 그대로 쓰므로 근거 선택·프롬프트 조립은 다시 하지 않는다. 출력 토큰 상한은 첫 생성과 같은
        모드 설정값이다. 바뀌는 것은 text·token_logprobs·seed·model_id·truncated이고 sources·mode·k는 그대로다.
        prompt·system_prompt도 그대로지만, 시스템 메시지를 따로 받지 못하는 엔진이면 지시문을 합쳐 보내고 결과에도
        실제로 보낸 프롬프트(prompt=합친 것, system_prompt=None)를 남긴다.
        엔진이 reuse_prompt_cache를 받으면 켜서 넘긴다(V-07): 같은 프롬프트의 KV 캐시를 재사용해 Pi 5에서
        수십 초 걸리는 프롬프트 처리를 건너뛴다. 첫 생성(generate)은 켜지 않으므로 재현성(NFR-10)은 그대로다.
        """
        if answer.mode is ProcessingMode.ABSTAIN:
            raise ValueError("ABSTAIN must not call an LLM")
        if not isinstance(answer.prompt, str) or not answer.prompt.strip():
            raise ValueError("The answer has no prompt to regenerate from")
        if isinstance(seed, bool) or not isinstance(seed, int):
            raise ValueError("The regeneration seed must be an integer")
        limit = int(self.tokens_by_mode[answer.mode.value])
        if limit <= 0:
            raise ValueError("The output token budget must be positive")
        if cancel_requested is not None and cancel_requested():
            raise GenerationCancelled("Query cancelled")
        options = GenerationOptions(max_tokens=limit, temperature=temperature, seed=seed,
                                    want_logprobs=self.want_logprobs)
        prompt, system_prompt = answer.prompt, answer.system_prompt
        if system_prompt is not None and not self.takes_system_prompt(engine):
            # This engine cannot take a separate system message: keep the instructions
            # by joining them back in front, in the same shape as the one-block prompt.
            prompt = EvidencePromptBuilder.join_system_prompt(system_prompt, prompt)
            system_prompt = None
            logger.debug("Joined the system prompt into the user prompt for %s", engine.model_id)
        kwargs = self._engine_kwargs(
            engine, cancel_requested, reuse_prompt_cache=True, system_prompt=system_prompt
        )
        response = engine.generate(prompt, options, **kwargs)
        if cancel_requested is not None and cancel_requested():
            raise GenerationCancelled("Query cancelled")
        logprobs = tuple(response.token_logprobs) if response.token_logprobs is not None else None
        return dataclasses.replace(
            answer, text=str(response.text), token_logprobs=logprobs,
            seed=seed, model_id=engine.model_id, prompt=prompt, system_prompt=system_prompt,
            truncated=bool(getattr(response, "truncated", False)),
        )
