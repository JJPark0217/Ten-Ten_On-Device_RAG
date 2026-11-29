"""Server-side ensemble AnswerChecker (design §5.6; S-40 configuration)."""
from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from collections.abc import Sequence
import inspect
import threading
import time

from ondevice_rag.ragcore.domain.enums import AbstainReason, AnswerCheckMethod
from ondevice_rag.ragcore.domain.exceptions import GenerationCancelled
from ondevice_rag.ragcore.domain.objects import (
    AnswerCheck,
    GeneratedAnswer,
    GenerationOptions,
    LlmOutput,
    QueryContext,
)
from ondevice_rag.ragcore.generation.answer_generator import AnswerGenerator
from ondevice_rag.ragcore.generation.evidence_prompt_builder import EvidencePromptBuilder
from ondevice_rag.ragcore.verification.answer_agreement_judge import AnswerAgreementJudge


class EnsembleAnswerVerifier:
    """Run secondary models after the primary answer, with one shared deadline."""

    def __init__(
        self,
        secondary_engines: Sequence[object],
        *,
        timeout_s: float = 20.0,
        max_tokens_by_mode: dict[str, int] | None = None,
        max_workers: int | None = None,
        judge: AnswerAgreementJudge | None = None,
    ) -> None:
        if not secondary_engines:
            raise ValueError("EnsembleAnswerVerifier requires at least one secondary engine")
        if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or timeout_s <= 0:
            raise ValueError("timeout_s must be positive")
        self.secondary_engines = tuple(secondary_engines)
        self.timeout_s = float(timeout_s)
        self.max_tokens_by_mode = {
            "ECO": 256, "NORMAL": 384, "SAFE": 512, **(max_tokens_by_mode or {})
        }
        self.judge = judge or AnswerAgreementJudge()
        pool_size = max_workers if max_workers is not None else len(self.secondary_engines)
        if isinstance(pool_size, bool) or not isinstance(pool_size, int) or pool_size < 1:
            raise ValueError("max_workers must be a positive integer")
        self.pool = ThreadPoolExecutor(
            max_workers=pool_size,
            thread_name_prefix="answer-ensemble",
        )

    @staticmethod
    def _prompt_for(engine, prompt, system_prompt):
        """(prompt, system_prompt) actually sent to this engine.

        An engine without a separate system message gets the instructions joined in front,
        in the same shape as the one-block prompt (ISS-014).
        """
        if system_prompt is not None and not AnswerGenerator.takes_system_prompt(engine):
            return EvidencePromptBuilder.join_system_prompt(system_prompt, prompt), None
        return prompt, system_prompt

    @staticmethod
    def _to_answer(output: LlmOutput, engine: object, primary: GeneratedAnswer) -> GeneratedAnswer:
        # Record the prompt this engine actually received.
        prompt, system_prompt = EnsembleAnswerVerifier._prompt_for(engine, primary.prompt, primary.system_prompt)
        return GeneratedAnswer(
            text=output.text,
            sources=primary.sources,
            mode=primary.mode,
            k=primary.k,
            model_id=str(getattr(engine, "model_id", "unknown")),
            prompt=prompt,
            token_logprobs=tuple(output.token_logprobs) if output.token_logprobs is not None else None,
            seed=primary.seed,
            system_prompt=system_prompt,
            truncated=output.truncated,
        )

    @staticmethod
    def _generate_secondary(engine, prompt, system_prompt, options, *, deadline, cancel_event):
        if cancel_event.is_set():
            raise GenerationCancelled("Query cancelled")
        generate = engine.generate
        kwargs = {}
        prompt, system_prompt = EnsembleAnswerVerifier._prompt_for(engine, prompt, system_prompt)
        try:
            parameters = inspect.signature(generate).parameters
            accepts_kwargs = any(
                item.kind is inspect.Parameter.VAR_KEYWORD for item in parameters.values()
            )
            if "system_prompt" in parameters or accepts_kwargs:
                kwargs["system_prompt"] = system_prompt
            if "cancel_requested" in parameters or accepts_kwargs:
                kwargs["cancel_requested"] = cancel_event.is_set
            if "timeout_s" in parameters or accepts_kwargs:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Ensemble request deadline has expired")
                kwargs["timeout_s"] = remaining
        except (TypeError, ValueError):
            pass
        return generate(prompt, options, **kwargs)

    def check(self, ctx: QueryContext, primary: GeneratedAnswer, cancel_requested=None) -> AnswerCheck:
        mode_name = getattr(primary.mode, "value", str(primary.mode))
        options = GenerationOptions(
            max_tokens=int(self.max_tokens_by_mode[mode_name]),
            temperature=0.0,
            seed=primary.seed,
            want_logprobs=False,
        )
        deadline = time.monotonic() + self.timeout_s
        cancel_event = threading.Event()
        futures = {
            self.pool.submit(
                self._generate_secondary,
                engine,
                primary.prompt,
                primary.system_prompt,
                options,
                deadline=deadline,
                cancel_event=cancel_event,
            ): engine
            for engine in self.secondary_engines
        }

        pending = set(futures)
        while pending:
            if cancel_requested is not None and cancel_requested():
                cancel_event.set()
                for future in pending:
                    future.cancel()
                raise GenerationCancelled("Query cancelled")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                cancel_event.set()
                break
            _completed, pending = wait(
                pending,
                timeout=min(0.1, remaining),
                return_when=FIRST_COMPLETED,
            )

        answers = [primary]
        timed_out = 0
        for future, engine in futures.items():
            if future.cancelled() or not future.done():
                timed_out += 1
                continue
            try:
                answers.append(self._to_answer(future.result(), engine, primary))
            except Exception:
                timed_out += 1
        if pending:
            cancel_event.set()
            for future in pending:
                future.cancel()

        if len(answers) < 2:
            return AnswerCheck(
                method=AnswerCheckMethod.NONE,
                passed=True,
                agreeing=1,
                total=1,
                timed_out=timed_out,
                chosen_answer=primary.text,
                chosen_model_id=primary.model_id,
                chosen_token_logprobs=primary.token_logprobs,
            )
        majority = self.judge.find_majority(answers)
        return AnswerCheck(
            method=AnswerCheckMethod.ENSEMBLE,
            passed=majority.passed,
            agreeing=majority.size,
            total=len(answers),
            timed_out=timed_out,
            chosen_answer=majority.representative.text,
            chosen_model_id=majority.representative.model_id,
            chosen_token_logprobs=majority.representative.token_logprobs,
            fail_reason=None if majority.passed else AbstainReason.ENSEMBLE_DISAGREE,
        )

    def close(self) -> None:
        self.pool.shutdown(wait=False, cancel_futures=True)
