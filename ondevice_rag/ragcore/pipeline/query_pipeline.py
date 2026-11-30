"""Shared server/device question-processing pipeline (design sections 4.4-4.10)."""
from __future__ import annotations
from contextlib import contextmanager
import inspect
from dataclasses import replace
from datetime import datetime
import logging
import re
import time
import unicodedata
import uuid

from ..domain.enums import (AbstainReason, FinalProcessingMode, OperatingMode,
                            ProcessedBy, ProcessingMode, QueryStatus, ConfidenceLevel)
from ..domain.exceptions import GenerationCancelled
from ..domain.objects import QueryContext, QueryResult
from ..analysis.query_metadata_extractor import (_NUMBER_FIRST_CODE, _PARTICLES_AFTER_CODE,
                                                 QueryMetadataExtractor, korean_device_in_texts)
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


def _call_with_optional_cancel(method, *args, cancel_requested=None):
    """Pass this query's cancellation callback only to components that support it."""
    if cancel_requested is None:
        return method(*args)
    try:
        parameters = inspect.signature(method).parameters
    except (TypeError, ValueError):
        return method(*args)
    supports_cancel = "cancel_requested" in parameters or any(
        item.kind is inspect.Parameter.VAR_KEYWORD for item in parameters.values()
    )
    return method(*args, cancel_requested=cancel_requested) if supports_cancel else method(*args)


def _risk_level(ctx):
    # Not every context carries a risk assessment (failures before risk scoring,
    # lightweight contexts in tests), so a missing attribute means no level.
    risk = getattr(ctx, "risk", None)
    return risk.final_level if risk is not None else None


class QueryPipeline:
    def __init__(self, *, embedder, vector_store, engine, metadata_extractor=None,
                 risk_assessor=None, retriever=None, confidence_evaluator=None, mode_selector=None,
                 expander=None, consistency_checker=None, answer_generator=None, abstain_responder=None,
                 answer_checker=None, timer=None, log_writer=None, processed_by=None, cancel_requested=None,
                 rules_path=None, rule_bundle=None, config=None, classifier=None, data_root=None):
        if risk_assessor is not None and classifier is not None:
            raise ValueError("Use risk_assessor or classifier, not both")
        if rule_bundle is not None and rules_path is not None:
            raise ValueError("Use rule_bundle or rules_path, not both")
        if rule_bundle is None:
            source = rules_path if rules_path is not None else default_rules_path()
            if rules_path is not None or source.is_file():
                rule_bundle = load_rules(source)
        keyword_rule, rules_metadata, rules_expander = (
            make_rule_components(rule_bundle) if rule_bundle is not None else (None, None, None))
        settings = config or {}
        confidence_settings = settings.get("confidence") or {}
        mode_settings = settings.get("mode") or {}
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
            numeric_extractor=NumericFactExtractor(
                known_terms=terms,
                qualifier_groups=rule_bundle.get("numeric_qualifier_groups") if rule_bundle else None))
        self.answer_generator = answer_generator or AnswerGenerator(
            k_by_mode=mode_settings.get("k") or {}, tokens_by_mode=mode_settings.get("max_tokens") or {})
        self.abstain_responder = abstain_responder or AbstainResponder()
        self.answer_checker = answer_checker or PassThroughAnswerChecker()
        self.timer = timer or StageTimer()
        self.log_writer = log_writer or QueryLogWriter(data_root)
        self.processed_by = ProcessedBy(processed_by) if processed_by is not None else None
        self.cancel_requested = cancel_requested

    def _check_cancel(self, cancel_requested=None):
        # The per-call callback cannot be stored on self: four server threads
        # share one pipeline but each job has its own cancellation flag.
        callback = cancel_requested if cancel_requested is not None else self.cancel_requested
        if callback is not None and callback():
            raise GenerationCancelled("Query cancelled")

    @contextmanager
    def _stage(self, ctx, name, on_stage=None, cancel_requested=None):
        self._check_cancel(cancel_requested)
        if on_stage is not None:
            on_stage(name)
        self._check_cancel(cancel_requested)
        with self.timer.stage(ctx, name):
            yield
        self._check_cancel(cancel_requested)

    def run(self, question, scope, resource=None, *, on_stage=None, cancel_requested=None,
            operating_mode=OperatingMode.INTERNAL, switched_to_offline=False,
            asked_at=None, device_id=None, query_id=None) -> QueryResult:
        """Execute one question; progress/cancellation belong to this call alone.

        on_stage receives the detailed design's 10 stage keys. Cancellation
        interrupts between stages; engine-specific token callbacks can stop an
        in-progress LLM generation. It propagates GenerationCancelled to caller.
        """
        operating_mode = OperatingMode(operating_mode)
        if asked_at is None:
            asked_at = datetime.now().astimezone()
        elif isinstance(asked_at, str):
            asked_at = datetime.fromisoformat(asked_at)
        if not isinstance(asked_at, datetime):
            raise TypeError("asked_at must be datetime or ISO timestamp")
        if asked_at.tzinfo is None:
            asked_at = asked_at.replace(tzinfo=datetime.now().astimezone().tzinfo)
        ctx = QueryContext.start(question, scope, resource)
        ctx.asked_at = asked_at
        ctx.query_id = query_id or (('srv-' if operating_mode is OperatingMode.INTERNAL else 'dev-')
                                    + asked_at.strftime('%Y%m%d-') + uuid.uuid4().hex[:16])
        ctx.operating_mode = operating_mode
        ctx.switched_to_offline = bool(switched_to_offline)
        ctx.device_id = device_id
        ctx.processed_by = self.processed_by or (ProcessedBy.SERVER if operating_mode is OperatingMode.INTERNAL
                                                else ProcessedBy.DEVICE)
        ctx._started = time.perf_counter()
        try:
            with self._stage(ctx, "analyze", on_stage, cancel_requested):
                ctx.meta = self.metadata_extractor.extract(question)
            # Equipment ambiguity belongs only to the SAFE consistency check
            # (design 4.7), not to the beginning of every query.
            with self._stage(ctx, "embed", on_stage, cancel_requested):
                if hasattr(self.embedder, "embed_query"):
                    ctx.query_vector = self.embedder.embed_query(question)[0]
                else:
                    ctx.query_vector = self.embedder.embed_texts([question])[0]
            with self._stage(ctx, "risk", on_stage, cancel_requested):
                ctx.risk = self.risk_assessor.assess(question, ctx.query_vector)
            with self._stage(ctx, "retrieve_1", on_stage, cancel_requested):
                ctx.first = self.retriever.retrieve(ctx.query_vector, ctx.meta, scope)
            # A missing first result is not always final: for an unknown
            # code, the expanded SAFE retrieval may find its real manual.
            # Do not guess an answer when both searches are empty.
            if not ctx.first.hits and not ctx.meta.unknown_codes:
                return self._finish_abstain(ctx, AbstainReason.NO_RESULT)
            if ctx.first.hits:
                with self._stage(ctx, "confidence", on_stage, cancel_requested):
                    ctx.confidence = self.confidence_evaluator.evaluate(ctx.first.hits)
            with self._stage(ctx, "decide", on_stage, cancel_requested):
                if ctx.first.hits:
                    ctx.decided_mode = self.mode_selector.select_mode(
                        ctx.risk.final_level, ctx.confidence.level, resource.level if resource else None)
                else:
                    # Confidence cannot be evaluated on an empty hit list.
                    ctx.decided_mode = ProcessingMode.SAFE
                # Codes absent from the first evidence force SAFE regardless
                # of risk or confidence, including when the first list is empty.
                missing = tuple(code for code in ctx.meta.unknown_codes
                                if not self._code_in_chunks(code, ctx.first.hits))
                if missing:
                    if ctx.decided_mode in (ProcessingMode.NORMAL, ProcessingMode.ECO):
                        ctx.decided_mode = ProcessingMode.SAFE
                    ctx.decision_reason = "UNKNOWN_CODE_MISSING_IN_FIRST_EVIDENCE"
            if ctx.first.hits and ctx.confidence.level is ConfidenceLevel.VERY_LOW:
                ctx.decided_mode = ProcessingMode.ABSTAIN
            if ctx.decided_mode is ProcessingMode.ABSTAIN:
                return self._finish_abstain(ctx, AbstainReason.LOW_CONFIDENCE)
            evidence = ctx.first.hits
            if ctx.decided_mode is ProcessingMode.SAFE:
                evidence = self._run_safe_path(ctx, scope, on_stage, cancel_requested)
                if evidence is None:
                    return self._finish(ctx)
            with self._stage(ctx, "generate", on_stage, cancel_requested):
                ctx.answer = _call_with_optional_cancel(
                    self.answer_generator.generate,
                    question, evidence, ctx.decided_mode, self.engine,
                    cancel_requested=cancel_requested,
                )
                ctx.evidence = tuple(evidence[:ctx.answer.k])
            with self._stage(ctx, "answer_check", on_stage, cancel_requested):
                ctx.answer_check = _call_with_optional_cancel(
                    self.answer_checker.check, ctx, ctx.answer,
                    cancel_requested=cancel_requested,
                )
            if not ctx.answer_check.passed:
                return self._finish_abstain(ctx, ctx.answer_check.fail_reason or AbstainReason.OFFLINE_UNCERTAIN)
            return self._finish(ctx)
        except GenerationCancelled:
            ctx.processing_mode = FinalProcessingMode.ERROR
            ctx.cancelled = True
            self._write_log(ctx)
            raise
        except Exception as error:
            logger.exception("Query failed")
            return self._finish_failed(ctx, error)

    @staticmethod
    def _code_in_chunks(code, hits):
        text_code = unicodedata.normalize("NFC", code)
        texts = [unicodedata.normalize("NFC", hit.text) for hit in hits]
        # A Korean device name ('급수펌프 2호기') is compared by its name words, kind and number (ISS-194).
        same_device = korean_device_in_texts(text_code, texts)
        if same_device is not None:
            return same_device
        # A number-first code with name words ('2호기 급수펌프') is the device '급수펌프 2호기', written
        # either way in the evidence.
        number_first = _NUMBER_FIRST_CODE.fullmatch(text_code)
        if number_first and number_first.group("words"):
            same_device = korean_device_in_texts(
                f"{number_first.group('words')}{number_first.group('kind')} "
                f"{number_first.group('number')}{number_first.group('unit')}", texts)
            if same_device is not None:
                return same_device
        pieces = re.findall(r"[A-Za-z가-힣]+|[0-9]+", text_code)
        if not pieces:
            return False
        # A Latin letter or a digit next to the code ends it, on either side ('XAL05', 'AL050', '12호기').
        # Hangul before a Latin code is a compound ('경보AL05', ISS-194). A number-first Korean code
        # ('2호기 펌프') takes only the ordinal prefix '제' ('제2호기 펌프').
        lead = r"(?<![A-Za-z0-9])"
        if pieces[0].isdigit() and re.search(r"[가-힣]", text_code):
            lead += r"(?:(?<=제)|(?<![가-힣]))"
        # A Korean code ending in Hangul ends before a particle only: '2번 펌프는' is pump 2, but
        # '2번 펌프실' is a pump room and '2번 펌프용' is another device.
        trail = r"(?![A-Za-z0-9])"
        if re.search(r"[가-힣]$", text_code):
            trail += rf"(?!(?!{_PARTICLES_AFTER_CODE})[가-힣])"
        pattern = re.compile(lead + r"[\s._-]*".join(map(re.escape, pieces)) +
                             r"(?:[\s._-]+[0-9]+)?" + trail, re.IGNORECASE)
        return any(pattern.search(text) for text in texts)

    def _run_safe_path(self, ctx, scope, on_stage=None, cancel_requested=None):
        with self._stage(ctx, "expand_retrieve_2", on_stage, cancel_requested):
            expanded = self.expander.expand(ctx.question)
            ctx.expanded = str(getattr(expanded, "text", expanded))
            if hasattr(self.embedder, "embed_query"):
                vector = self.embedder.embed_query(ctx.expanded)[0]
            else:
                vector = self.embedder.embed_texts([ctx.expanded])[0]
            ctx.second = self.retriever.retrieve(vector, ctx.meta, scope, k=10)
            second_confidence = (
                self.confidence_evaluator.evaluate(ctx.second.hits)
                if ctx.second.hits else None
            )
            if second_confidence is not None:
                ctx.second_score = second_confidence.score
        if not ctx.second.hits:
            ctx.abstain = self.abstain_responder.build_notice(AbstainReason.NO_RESULT)
            return None
        # SAFE answers use *second* retrieval evidence, so its confidence
        # must be checked even if the first search was highly confident.
        if second_confidence.level is ConfidenceLevel.VERY_LOW:
            ctx.abstain = self.abstain_responder.build_notice(
                AbstainReason.LOW_CONFIDENCE, {"evidence": ctx.second.hits})
            return None
        with self._stage(ctx, "consistency", on_stage, cancel_requested):
            result = self.consistency_checker.check(ctx.second.hits, ctx.meta)
            ctx.consistency = result
        if not result.passed:
            ctx.abstain = self.abstain_responder.build_notice(result.reason,
                {"equipment_candidates": result.equipment_candidates,
                 "conflicts": result.conflicts, "evidence": ctx.second.hits})
            return None
        # If an unknown model/code remains absent even in expanded SAFE
        # evidence, answering from a *different* known model is unsafe.
        # Multi-equipment evidence was already handled above as ambiguous.
        missing = tuple(code for code in ctx.meta.unknown_codes
                        if not self._code_in_chunks(code, ctx.second.hits))
        if missing:
            ctx.abstain = self.abstain_responder.build_notice(
                AbstainReason.NO_RESULT, {"evidence": ctx.second.hits})
            return None
        return ctx.second.hits

    def _finish_abstain(self, ctx, reason):
        ctx.abstain = self.abstain_responder.build_notice(reason, {"evidence": ctx.evidence})
        return self._finish(ctx)

    def _finish_failed(self, ctx, error):
        ctx.processing_mode = FinalProcessingMode.ERROR
        self._write_log(ctx)
        return QueryResult(ctx.query_id, QueryStatus.FAILED, FinalProcessingMode.ERROR,
                           ctx.processed_by, ctx.operating_mode, ctx.db_version,
                           risk_level=_risk_level(ctx))

    def _write_log(self, ctx):
        ctx.timing_ms["total"] = round((time.perf_counter() - ctx._started) * 1000, 3)
        try:
            self.log_writer.write(ctx)
        except Exception:
            # An injected/custom logger must never take away a valid answer.
            logger.exception("Could not write query log")

    def _finish(self, ctx):
        is_abstain = ctx.abstain is not None
        ctx.processing_mode = (FinalProcessingMode.ABSTAIN if is_abstain else FinalProcessingMode(ctx.decided_mode.value))
        if not is_abstain and ctx.answer is not None and ctx.answer_check is not None:
            chosen_text = ctx.answer_check.chosen_answer
            if chosen_text is not None:
                changes = {"text": chosen_text}
                if ctx.answer_check.chosen_model_id is not None:
                    changes["model_id"] = ctx.answer_check.chosen_model_id
                    changes["token_logprobs"] = ctx.answer_check.chosen_token_logprobs
                if ctx.answer_check.chosen_seed is not None:
                    changes["seed"] = ctx.answer_check.chosen_seed
                ctx.answer = replace(ctx.answer, **changes)
        # Keep the chosen model metadata in the JSONL log as well as the returned answer.
        self._write_log(ctx)
        if is_abstain:
            return QueryResult(ctx.query_id, QueryStatus.ABSTAINED, ctx.processing_mode,
                               ctx.processed_by, ctx.operating_mode, ctx.db_version, abstain=ctx.abstain,
                               answer_check=ctx.answer_check,
                               risk_level=_risk_level(ctx))
        return QueryResult(ctx.query_id, QueryStatus.ANSWERED, ctx.processing_mode,
                           ctx.processed_by, ctx.operating_mode, ctx.db_version, answer=ctx.answer.text,
                           sources=ctx.answer.sources, answer_check=ctx.answer_check,
                           risk_level=_risk_level(ctx))
