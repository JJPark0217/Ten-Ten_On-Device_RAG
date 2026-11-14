"""Shared question flow used by the server and offline device."""
from __future__ import annotations
import logging
import time
from ..domain.enums import AbstainReason, FinalProcessingMode, ProcessedBy, ProcessingMode, QueryStatus
from ..domain.objects import QueryContext, QueryResult
from ..domain.exceptions import GenerationCancelled
from ..analysis.query_metadata_extractor import QueryMetadataExtractor
from ..analysis.rule_loader import default_rules_path, load_rules, make_rule_components
from ..analysis.risk_assessor import RiskAssessor
from ..retrieval.permission_aware_retriever import PermissionAwareRetriever
from ..retrieval.retrieval_confidence_evaluator import RetrievalConfidenceEvaluator
from ..control.processing_mode_selector import ProcessingModeSelector
from ..safe.synonym_query_expander import SynonymQueryExpander
from ..safe.chunk_consistency_checker import ChunkConsistencyChecker
from ..safe.numeric_fact_extractor import NumericFactExtractor
from ..generation.answer_generator import AnswerGenerator
from ..generation.abstain_responder import AbstainResponder
from ..verification.pass_through_answer_checker import PassThroughAnswerChecker
from .stage_timer import StageTimer
from .query_log_writer import QueryLogWriter

logger = logging.getLogger(__name__)


class QueryPipeline:
    def __init__(self, *, embedder, vector_store, engine, metadata_extractor=None,
                 risk_assessor=None, retriever=None, confidence_evaluator=None, mode_selector=None,
                 expander=None, consistency_checker=None, answer_generator=None, abstain_responder=None,
                 answer_checker=None, timer=None, log_writer=None, processed_by=None, cancel_requested=None,
                 rules_path=None, rule_bundle=None, config=None, classifier=None):
        if risk_assessor is not None and classifier is not None:
            raise ValueError("Use risk_assessor or classifier, not both")
        if rule_bundle is not None and rules_path is not None:
            raise ValueError("Use rule_bundle or rules_path, not both")
        # Runtime can pass var/rules/<version>.json after synchronization.
        if rule_bundle is None:
            source = rules_path if rules_path is not None else default_rules_path()
            if rules_path is not None or source.is_file():
                rule_bundle = load_rules(source)
        keyword_rule, rules_metadata, rules_expander = (
            make_rule_components(rule_bundle) if rule_bundle is not None
            else (None, None, None)
        )
        settings = config or {}
        confidence_settings = settings.get("confidence", {})
        mode_settings = settings.get("mode", {})
        self.embedder = embedder
        self.engine = engine
        self.metadata_extractor = metadata_extractor or rules_metadata or QueryMetadataExtractor()
        self.risk_assessor = risk_assessor or RiskAssessor(classifier=classifier, keyword_rule=keyword_rule)
        self.retriever = retriever or PermissionAwareRetriever(vector_store)
        self.confidence_evaluator = confidence_evaluator or RetrievalConfidenceEvaluator(
            **{key: confidence_settings[key] for key in ("weights", "inner_weights", "bounds")
               if key in confidence_settings})
        self.mode_selector = mode_selector or ProcessingModeSelector()
        self.expander = expander or rules_expander or SynonymQueryExpander()
        terms = rule_bundle.get("measured_terms") if rule_bundle else None
        self.consistency_checker = consistency_checker or ChunkConsistencyChecker(
            numeric_extractor=NumericFactExtractor(known_terms=terms))
        self.answer_generator = answer_generator or AnswerGenerator(
            k_by_mode=mode_settings.get("k"), tokens_by_mode=mode_settings.get("max_tokens"))
        self.abstain_responder = abstain_responder or AbstainResponder()
        self.answer_checker = answer_checker or PassThroughAnswerChecker()
        self.timer = timer or StageTimer()
        self.log_writer = log_writer or QueryLogWriter()
        self.processed_by = processed_by
        self.cancel_requested = cancel_requested or (lambda: False)

    def _check_cancel(self):
        if self.cancel_requested():
            raise GenerationCancelled("Query cancelled")

    def run(self, question, scope, resource=None) -> QueryResult:
        ctx = QueryContext.start(question, scope, resource)
        ctx.processed_by = self.processed_by or (ProcessedBy.DEVICE if resource else ProcessedBy.SERVER)
        ctx._started = time.perf_counter()
        try:
            self._check_cancel()
            with self.timer.stage(ctx, "analyze"):
                ctx.meta = self.metadata_extractor.extract(question)
            # Never guess an equipment ID that is missing from the rule bundle.
            unresolved = getattr(self.metadata_extractor, "unresolved_equipment", None)
            if callable(unresolved):
                names = unresolved(question)
                if names:
                    ctx.abstain = self.abstain_responder.build_notice(
                        AbstainReason.EQUIPMENT_AMBIGUOUS, {"equipment_candidates": names})
                    return self._finish(ctx)
            self._check_cancel()
            with self.timer.stage(ctx, "embed"):
                if hasattr(self.embedder, "embed_query"):
                    ctx.query_vector = self.embedder.embed_query(question)[0]
                else:
                    ctx.query_vector = self.embedder.embed_texts([question])[0]
            self._check_cancel()
            with self.timer.stage(ctx, "risk"):
                ctx.risk = self.risk_assessor.assess(question, ctx.query_vector)
            self._check_cancel()
            with self.timer.stage(ctx, "retrieve_1"):
                ctx.first = self.retriever.retrieve(ctx.query_vector, ctx.meta, scope)
            if not ctx.first.hits:
                return self._finish_abstain(ctx, AbstainReason.NO_RESULT)
            self._check_cancel()
            with self.timer.stage(ctx, "confidence"):
                ctx.confidence = self.confidence_evaluator.evaluate(ctx.first.hits)
            self._check_cancel()
            with self.timer.stage(ctx, "decide"):
                ctx.decided_mode = self.mode_selector.select_mode(
                    ctx.risk.final_level, ctx.confidence.level, resource.level if resource else None)
            if ctx.decided_mode is ProcessingMode.ABSTAIN:
                return self._finish_abstain(ctx, AbstainReason.LOW_CONFIDENCE)
            evidence = ctx.first.hits
            if ctx.decided_mode is ProcessingMode.SAFE:
                evidence = self._run_safe_path(ctx, scope)
                if evidence is None:
                    return self._finish(ctx)
            self._check_cancel()
            with self.timer.stage(ctx, "generate"):
                ctx.answer = self.answer_generator.generate(question, evidence, ctx.decided_mode, self.engine)
                ctx.evidence = tuple(evidence[:ctx.answer.k])
            self._check_cancel()
            with self.timer.stage(ctx, "answer_check"):
                ctx.answer_check = self.answer_checker.check(ctx, ctx.answer)
            if not ctx.answer_check.passed:
                return self._finish_abstain(ctx, ctx.answer_check.fail_reason or AbstainReason.OFFLINE_UNCERTAIN)
            return self._finish(ctx)
        except GenerationCancelled:
            raise
        except Exception as error:
            logger.exception("Query failed")
            return self._finish_failed(ctx, error)

    def _run_safe_path(self, ctx, scope):
        self._check_cancel()
        with self.timer.stage(ctx, "expand_retrieve_2"):
            expanded = self.expander.expand(ctx.question)
            ctx.expanded = str(getattr(expanded, "text", expanded))
            if hasattr(self.embedder, "embed_query"):
                vector = self.embedder.embed_query(ctx.expanded)[0]
            else:
                vector = self.embedder.embed_texts([ctx.expanded])[0]
            ctx.second = self.retriever.retrieve(vector, ctx.meta, scope, k=10)
            if ctx.second.hits:
                ctx.second_score = self.confidence_evaluator.evaluate(ctx.second.hits).score
        if not ctx.second.hits:
            ctx.abstain = self.abstain_responder.build_notice(AbstainReason.NO_RESULT)
            return None
        self._check_cancel()
        with self.timer.stage(ctx, "consistency"):
            result = self.consistency_checker.check(ctx.second.hits, ctx.meta)
            ctx.consistency = result
        if not result.passed:
            ctx.abstain = self.abstain_responder.build_notice(result.reason,
                {"equipment_candidates": result.equipment_candidates,
                 "conflicts": result.conflicts, "evidence": ctx.second.hits})
            return None
        return ctx.second.hits

    def _finish_abstain(self, ctx, reason):
        ctx.abstain = self.abstain_responder.build_notice(reason, {"evidence": ctx.evidence})
        return self._finish(ctx)

    def _finish_failed(self, ctx, error):
        ctx.processing_mode = FinalProcessingMode.ERROR
        self._write_log(ctx)
        return QueryResult(ctx.query_id, QueryStatus.FAILED, FinalProcessingMode.ERROR,
                           ctx.processed_by, ctx.operating_mode, ctx.db_version)

    def _write_log(self, ctx):
        ctx.timing_ms["total"] = round((time.perf_counter() - ctx._started) * 1000, 3)
        self.log_writer.write(ctx)

    def _finish(self, ctx):
        is_abstain = ctx.abstain is not None
        ctx.processing_mode = (FinalProcessingMode.ABSTAIN if is_abstain else FinalProcessingMode(ctx.decided_mode.value))
        self._write_log(ctx)
        if is_abstain:
            return QueryResult(ctx.query_id, QueryStatus.ABSTAINED, ctx.processing_mode,
                               ctx.processed_by, ctx.operating_mode, ctx.db_version, abstain=ctx.abstain,
                               answer_check=ctx.answer_check)
        chosen = ctx.answer_check.chosen_answer if ctx.answer_check else None
        answer = getattr(chosen, "text", chosen) if chosen else ctx.answer.text
        return QueryResult(ctx.query_id, QueryStatus.ANSWERED, ctx.processing_mode,
                           ctx.processed_by, ctx.operating_mode, ctx.db_version, answer=answer,
                           sources=ctx.answer.sources, answer_check=ctx.answer_check)
