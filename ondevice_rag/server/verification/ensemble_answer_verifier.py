"""Server-side ensemble AnswerChecker (design §5.6; S-40 configuration)."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, wait
from collections.abc import Sequence

from ondevice_rag.ragcore.domain.enums import AbstainReason, AnswerCheckMethod
from ondevice_rag.ragcore.domain.objects import (
    AnswerCheck,
    GeneratedAnswer,
    GenerationOptions,
    LlmOutput,
    QueryContext,
)
from ondevice_rag.ragcore.verification.answer_agreement_judge import AnswerAgreementJudge


class EnsembleAnswerVerifier:
    """Run secondary models after the primary answer, with one shared deadline."""

    def __init__(
        self,
        secondary_engines: Sequence[object],
        *,
        timeout_s: float = 20.0,
        max_tokens_by_mode: dict[str, int] | None = None,
        judge: AnswerAgreementJudge | None = None,
    ) -> None:
        if not secondary_engines:
            raise ValueError("EnsembleAnswerVerifier requires at least one secondary engine")
        if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or timeout_s <= 0:
            raise ValueError("timeout_s must be positive")
        self.secondary_engines = tuple(secondary_engines)
        self.timeout_s = float(timeout_s)
        self.max_tokens_by_mode = max_tokens_by_mode or {"ECO": 256, "NORMAL": 384, "SAFE": 512}
        self.judge = judge or AnswerAgreementJudge()
        self.pool = ThreadPoolExecutor(
            max_workers=len(self.secondary_engines),
            thread_name_prefix="answer-ensemble",
        )

    @staticmethod
    def _to_answer(output: LlmOutput, engine: object, primary: GeneratedAnswer) -> GeneratedAnswer:
        return GeneratedAnswer(
            text=output.text,
            sources=primary.sources,
            mode=primary.mode,
            k=primary.k,
            model_id=str(getattr(engine, "model_id", "unknown")),
            prompt=primary.prompt,
            token_logprobs=tuple(output.token_logprobs) if output.token_logprobs is not None else None,
            seed=primary.seed,
        )

    def check(self, ctx: QueryContext, primary: GeneratedAnswer) -> AnswerCheck:
        mode_name = getattr(primary.mode, "value", str(primary.mode))
        options = GenerationOptions(
            max_tokens=int(self.max_tokens_by_mode[mode_name]),
            temperature=0.0,
            seed=primary.seed,
            want_logprobs=False,
        )
        futures = {
            self.pool.submit(engine.generate, primary.prompt, options): engine
            for engine in self.secondary_engines
        }
        done, pending = wait(futures, timeout=self.timeout_s)
        answers = [primary]
        timed_out = len(pending)
        for future in done:
            try:
                answers.append(self._to_answer(future.result(), futures[future], primary))
            except Exception:
                timed_out += 1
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
