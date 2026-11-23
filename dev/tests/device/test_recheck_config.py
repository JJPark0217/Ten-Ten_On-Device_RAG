"""RecheckConfig(V-14)와 검증 확장 계약(AnswerCheck.recheck_passed·chosen_seed) 시험."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from ondevice_rag.device.verification.contracts import (
    AnswerRegenerator,
    ConfidenceScorer,
    GroundingEvaluator,
    RuleBindable,
)
from ondevice_rag.device.verification.recheck_config import RecheckConfig, RecheckConfigError
from ondevice_rag.ragcore.domain.enums import AnswerCheckMethod, ProcessingMode
from ondevice_rag.ragcore.domain.objects import AnswerCheck, GeneratedAnswer, SourceRef

ROOT = Path(__file__).resolve().parents[3]


def _cfg(**section):
    return {"recheck": section}


def test_defaults_when_section_missing():
    for raw in (None, {}, {"answer_check": {"device": "NONE"}}):
        cfg = RecheckConfig.from_mapping(raw)
        assert cfg == RecheckConfig(0.6, (0.4, 0.2, 0.4), 0.7, (11, 23))


def test_config_yaml_matches_design_defaults():
    raw = yaml.safe_load((ROOT / "config" / "config.yaml").read_text(encoding="utf-8"))
    assert raw["recheck"] == {"answer_confidence_min": 0.6, "weights": [0.4, 0.2, 0.4],
                              "temperature": 0.7, "seeds": [11, 23]}
    assert RecheckConfig.from_mapping(raw) == RecheckConfig()


def test_custom_values_are_read_and_partial_section_keeps_other_defaults():
    cfg = RecheckConfig.from_mapping(_cfg(answer_confidence_min=0.5, weights=[0.5, 0.25, 0.25],
                                          temperature=1, seeds=[1, 2, 3]))
    assert cfg.answer_confidence_min == 0.5 and cfg.weights == (0.5, 0.25, 0.25)
    assert cfg.temperature == 1.0 and cfg.seeds == (1, 2, 3)
    only = RecheckConfig.from_mapping(_cfg(temperature=0.9))
    assert only.temperature == 0.9 and only.seeds == (11, 23) and only.weights == (0.4, 0.2, 0.4)


@pytest.mark.parametrize("value", [1, 0.01])
def test_answer_confidence_min_boundaries_accepted(value):
    assert RecheckConfig.from_mapping(_cfg(answer_confidence_min=value)).answer_confidence_min == value


@pytest.mark.parametrize("value", [0, -0.1, 1.01, True, "0.6", None, float("nan"), float("inf")])
def test_answer_confidence_min_rejected(value):
    with pytest.raises(RecheckConfigError, match="answer_confidence_min"):
        RecheckConfig.from_mapping(_cfg(answer_confidence_min=value))


@pytest.mark.parametrize("weights", [[0.4, 0.2], [0.4, 0.2, 0.2, 0.2], "abc", 0.4, [0.5, 0.5, 0.5], [0.4, 0.2, 0.3],
                                     [-0.1, 0.6, 0.5], [True, 0, 0], [0.4, 0.2, "0.4"], [float("nan"), 0.5, 0.5]])
def test_weights_rejected(weights):
    with pytest.raises(RecheckConfigError, match="weights"):
        RecheckConfig.from_mapping(_cfg(weights=weights))


def test_weights_sum_tolerance_and_zero_weight_allowed():
    assert RecheckConfig.from_mapping(_cfg(weights=[0.33, 0.33, 0.34])).weights == (0.33, 0.33, 0.34)
    assert RecheckConfig.from_mapping(_cfg(weights=[1, 0, 0])).weights == (1.0, 0.0, 0.0)
    with pytest.raises(RecheckConfigError):
        RecheckConfig.from_mapping(_cfg(weights=[0.4, 0.2, 0.4001]))


@pytest.mark.parametrize("weights", [[0.01, 0.29, 0.7], [0.01, 0.3, 0.69], [0.01, 0.41, 0.58]])
def test_weights_sum_float_rounding_is_tolerated(weights):
    assert sum(weights) != 1.0   # 부동소수 오차로 합이 정확히 1이 아닌 입력
    assert RecheckConfig.from_mapping(_cfg(weights=weights)).weights == tuple(weights)


def test_weights_sum_just_outside_tolerance_rejected():
    for weights in ([0.4, 0.2, 0.400002], [0.4, 0.2, 0.399998]):
        with pytest.raises(RecheckConfigError, match="합"):
            RecheckConfig.from_mapping(_cfg(weights=weights))


@pytest.mark.parametrize("value", [0.01, 2, 2.0])
def test_temperature_accepted(value):
    assert RecheckConfig.from_mapping(_cfg(temperature=value)).temperature == value


@pytest.mark.parametrize("value", [0, -1, 2.01, True, "0.7", float("inf")])
def test_temperature_rejected(value):
    with pytest.raises(RecheckConfigError, match="temperature"):
        RecheckConfig.from_mapping(_cfg(temperature=value))


def test_seed_zero_is_valid():
    assert RecheckConfig.from_mapping(_cfg(seeds=[0, 1])).seeds == (0, 1)


@pytest.mark.parametrize("seeds", [[], "11", 11, [11, 11], [11, -1], [11, 2.5], [11, True], [11, "23"], None])
def test_seeds_rejected(seeds):
    with pytest.raises(RecheckConfigError, match="seeds"):
        RecheckConfig.from_mapping(_cfg(seeds=seeds))


def test_seeds_count_limit_matches_judge_capacity():
    assert RecheckConfig.from_mapping(_cfg(seeds=[1, 2, 3, 4])).seeds == (1, 2, 3, 4)
    with pytest.raises(RecheckConfigError, match="seeds"):
        RecheckConfig.from_mapping(_cfg(seeds=[1, 2, 3, 4, 5]))


def test_unknown_key_and_non_mapping_section_rejected():
    with pytest.raises(RecheckConfigError, match="answer_confidence_mim"):
        RecheckConfig.from_mapping(_cfg(answer_confidence_mim=0.5))
    for bad in ([1, 2], "x", 3):
        with pytest.raises(RecheckConfigError, match="recheck"):
            RecheckConfig.from_mapping({"recheck": bad})


def test_error_is_value_error():
    assert issubclass(RecheckConfigError, ValueError)


# ---------------------------------------------------------------- AnswerCheck 계약

def _answer(seed=42, model="qwen", logprobs=(-0.1, -0.2)):
    return GeneratedAnswer("답", (SourceRef(1, "m", "v1", 1, "s", "c1"),), ProcessingMode.NORMAL, 1, model, "p",
                           logprobs, seed)


def test_recheck_passed_fields():
    answer = _answer()
    check = AnswerCheck.recheck_passed(0.8, chosen_answer=answer)
    assert check.method is AnswerCheckMethod.RECHECK and check.passed is True
    assert (check.agreeing, check.total, check.regenerations, check.timed_out) == (1, 1, 0, 0)
    assert check.answer_confidence == 0.8 and check.fail_reason is None
    assert (check.chosen_answer, check.chosen_model_id, check.chosen_token_logprobs, check.chosen_seed) == \
        ("답", "qwen", (-0.1, -0.2), 42)


def test_chosen_seed_defaults_to_none_for_ensemble_style_checks():
    assert AnswerCheck(AnswerCheckMethod.ENSEMBLE, True).chosen_seed is None


def test_pipeline_finish_applies_chosen_seed_only_when_given():
    from ondevice_rag.ragcore.pipeline.query_pipeline import QueryPipeline

    class Ctx:
        abstain = None
        decided_mode = ProcessingMode.NORMAL
        processing_mode = None
        query_id, db_version, processed_by, operating_mode = "q", 1, None, None

        def __init__(self, check):
            self.answer, self.answer_check = _answer(), check

    class Pipe(QueryPipeline):
        def __init__(self):
            pass

        def _write_log(self, ctx):
            pass

    base = AnswerCheck(AnswerCheckMethod.RECHECK, True, chosen_answer="새 답", chosen_model_id="qwen",
                       chosen_token_logprobs=(-0.5,))
    ctx = Ctx(replace(base, chosen_seed=11))
    Pipe()._finish(ctx)
    assert (ctx.answer.text, ctx.answer.seed, ctx.answer.token_logprobs) == ("새 답", 11, (-0.5,))
    ctx = Ctx(base)   # chosen_seed 없음: 첫 답변 시드를 그대로 둔다(서버 앙상블과 같은 동작)
    Pipe()._finish(ctx)
    assert ctx.answer.seed == 42 and ctx.answer.text == "새 답"
    ctx = Ctx(replace(AnswerCheck.recheck_passed(0.9, _answer()), chosen_seed=0))   # 시드 0도 적용된다
    Pipe()._finish(ctx)
    assert ctx.answer.seed == 0


# ---------------------------------------------------------------- Protocol 모양

def test_contract_protocols_accept_matching_objects_and_reject_others():
    class Scorer:
        def score(self, answer, evidence): return 0.5

    class Grounding:
        def grounding_ratio(self, answer, evidence): return 0.5

    class Regen:
        def regenerate(self, answer, seed, engine, *, temperature, cancel_requested=None): return answer

    class Binder:
        def with_rules(self, rule_bundle): return self

    assert isinstance(Scorer(), ConfidenceScorer) and not isinstance(Scorer(), GroundingEvaluator)
    assert isinstance(Grounding(), GroundingEvaluator) and not isinstance(Grounding(), ConfidenceScorer)
    assert isinstance(Regen(), AnswerRegenerator) and isinstance(Binder(), RuleBindable)
    assert not isinstance(object(), AnswerRegenerator)
