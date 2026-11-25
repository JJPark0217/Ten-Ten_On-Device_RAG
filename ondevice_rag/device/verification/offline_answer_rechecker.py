"""오프라인 답변 재확인 OfflineAnswerRechecker (상세설계서 6.4절, 체크리스트 V-10).

AnswerChecker 포트의 단말기 구현이다. 답변 신뢰도(answer_confidence)가 기준 이상이면 그대로 통과시키고, 미만이면
같은 sLLM으로 설정된 시드마다 다시 생성해 첫 답변과 함께 과반 일치를 본다. 재생성은 이미 메모리에 있는 같은
엔진을 쓰므로 모델은 1개만 올라간다. 실패하면 OFFLINE_UNCERTAIN(보류)이다.

수치 모순 관문(PR #90 리뷰 1번): 신뢰도 점수는 근거 번호만 붙으면 오르므로 수치가 근거와 달라도 기준을 넘는다. 그래서
점수를 보기 전에 답변의 수치가 근거의 같은 측정 항목 값과 어긋나는지 본다(`contradiction_checker`). 어긋나면 점수와 상관없이
재생성으로 보내고, 재생성 후보도 같은 검사를 해 어긋나는 후보는 과반 판정에서 뺀다(어긋난 답은 서로 같아도 일치로 세지 않는다).
계획한 전체 수 기준의 과반은 그대로라, 깨끗한 후보가 과반이 안 되면 OFFLINE_UNCERTAIN(보류)이다. 검사기가 없거나 예외를 내면
옛 동작(점수만)이다.

판정기(AnswerAgreementJudge)는 규칙 묶음의 장비 사전·측정 항목·수치 한정어를 쓰는데 규칙은 동기화로 바뀐다.
그래서 생성자에서 판정기를 만들지 않고 JudgeFactory를 받아, 규칙 묶음이 정해질 때(`with_rules`) 만든다(contracts.py).
"""
from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from typing import Any

from ondevice_rag.ragcore.domain.enums import AbstainReason, AnswerCheckMethod
from ondevice_rag.ragcore.domain.exceptions import GenerationCancelled
from ondevice_rag.ragcore.domain.objects import AnswerCheck, GeneratedAnswer, QueryContext

from .contracts import AnswerRegenerator, ConfidenceScorer, JudgeFactory
from .recheck_config import MAX_REGENERATIONS, RecheckConfig

logger = logging.getLogger(__name__)

RECHECK_NOTICE = "답변을 다시 확인하고 있습니다"


class OfflineAnswerRechecker:
    def __init__(self, scorer: ConfidenceScorer, regenerator: AnswerRegenerator, engine: Any,
                 config: RecheckConfig, judge_factory: JudgeFactory, *,
                 rule_bundle: Mapping[str, Any] | None = None, progress: Any = None,
                 contradiction_checker: Any = None,
                 rebuild: Callable[[Mapping[str, Any] | None], OfflineAnswerRechecker] | None = None) -> None:
        if len(config.seeds) > MAX_REGENERATIONS:
            raise ValueError(f"재생성 시드는 {MAX_REGENERATIONS}개 이하여야 합니다: {len(config.seeds)}개")
        self.scorer = scorer
        self.regenerator = regenerator
        self.engine = engine
        self.config = config
        self.judge_factory = judge_factory
        self.rule_bundle = rule_bundle
        self.progress = progress
        self.contradiction_checker = contradiction_checker
        self._rebuild = rebuild
        self._judge = judge_factory(rule_bundle)

    def with_rules(self, rule_bundle: Mapping[str, Any] | None) -> OfflineAnswerRechecker:
        """같은 설정으로 규칙 묶음만 바꾼 검사기.

        rebuild가 있으면 그것으로 만든다(점수기의 GroundingChecker도 규칙 묶음의 장비 사전·측정 항목을 쓰므로 점수기까지
        새로 만들어야 한다). 없으면 같은 점수기로 판정기만 새로 만든다."""
        if self._rebuild is not None:
            return self._rebuild(rule_bundle)
        return OfflineAnswerRechecker(self.scorer, self.regenerator, self.engine, self.config, self.judge_factory,
                                      rule_bundle=rule_bundle, progress=self.progress,
                                      contradiction_checker=self.contradiction_checker)

    def _contradictions(self, answer: GeneratedAnswer, ctx: QueryContext) -> tuple:
        """답변의 수치 모순. 검사기가 없거나 실패하면 빈 튜플(점수만으로 판단하던 옛 동작)."""
        if self.contradiction_checker is None:
            return ()
        try:
            return tuple(self.contradiction_checker.contradictions(answer, ctx.evidence, ctx.question))
        except Exception:
            logger.warning("수치 모순 검사에 실패해 점수만으로 판단합니다", exc_info=True)
            return ()

    def check(self, ctx: QueryContext, answer: GeneratedAnswer,
              cancel_requested: Callable[[], bool] | None = None) -> AnswerCheck:
        confidence = self.scorer.score(answer, ctx.evidence)
        first_contradictions = self._contradictions(answer, ctx)
        if confidence >= self.config.answer_confidence_min and not first_contradictions:
            return AnswerCheck.recheck_passed(confidence, answer)
        if first_contradictions:
            logger.info("답변 수치가 근거와 어긋나 재생성합니다(점수 %.2f): %s", confidence, first_contradictions)

        if self.progress is not None:
            # 서버 연결이 끊겨 전환했다는 안내가 이미 있으면 그것을 지킨다(재확인 중임은 단계 문구로도 보인다)
            self.progress.notify(RECHECK_NOTICE, replace=False)
        candidates = [] if first_contradictions else [answer]    # 근거와 어긋난 답은 과반 판정에 넣지 않는다
        regenerated = failed = 0
        tried: list[int] = []
        for seed in self.config.seeds:
            if cancel_requested is not None and cancel_requested():
                raise GenerationCancelled("Query cancelled")
            # 시도한 시드는 실패·취소여도 처리 로그(answer_check.seeds)에 남는다(NFR-10)
            tried.append(seed)
            ctx.recheck_seeds = tuple(tried)
            try:
                new = self.regenerator.regenerate(
                    answer, seed, self.engine, temperature=self.config.temperature,
                    cancel_requested=cancel_requested)
            except GenerationCancelled:
                raise
            except Exception:   # 재생성 하나가 실패해도 나머지로 과반을 본다. 계획한 전체 수의 과반이 안 되면 보류
                logger.warning("재생성(seed=%s)에 실패했습니다", seed, exc_info=True)
                failed += 1
                continue
            regenerated += 1
            contradictions = self._contradictions(new, ctx)
            if contradictions:
                logger.info("재생성(seed=%s) 답변 수치도 근거와 어긋나 과반에서 뺍니다: %s", seed, contradictions)
                continue
            candidates.append(new)
        # total은 계획한 답변 수(첫 답변 + 시드 수)이고, 실패한 재생성은 timed_out(오류로 답하지 못한 수, 4.3절)으로
        # 센다. 그래서 total = 1 + regenerations + timed_out이다. 과반은 계획한 전체 수 기준이다
        planned = len(self.config.seeds) + 1
        if candidates:
            majority = self._judge.find_majority(candidates)
            passed = bool(majority.passed) and majority.size > planned // 2
            size, chosen = majority.size, majority.representative
        else:                               # 모두 근거와 어긋나거나 실패했다. 대표는 첫 답변으로 두고 보류한다
            passed, size, chosen = False, 0, answer
        return AnswerCheck(
            method=AnswerCheckMethod.RECHECK, passed=passed, agreeing=size, total=planned,
            timed_out=failed, answer_confidence=confidence, regenerations=regenerated,
            chosen_answer=chosen.text, chosen_model_id=chosen.model_id,
            chosen_token_logprobs=chosen.token_logprobs, chosen_seed=chosen.seed,
            fail_reason=None if passed else AbstainReason.OFFLINE_UNCERTAIN)
