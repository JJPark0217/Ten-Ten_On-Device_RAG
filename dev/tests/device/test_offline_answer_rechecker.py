"""OfflineAnswerRechecker(V-10) 시험. 점수기·재생성기·판정기는 가짜로 넣는다."""
from __future__ import annotations

from dataclasses import dataclass, replace

import pytest

from ondevice_rag.device.verification.offline_answer_rechecker import RECHECK_NOTICE, OfflineAnswerRechecker
from ondevice_rag.device.verification.recheck_config import RecheckConfig
from ondevice_rag.ragcore.domain.enums import AbstainReason, AnswerCheckMethod, ProcessingMode
from ondevice_rag.ragcore.domain.exceptions import GenerationCancelled
from ondevice_rag.ragcore.domain.objects import GeneratedAnswer, SourceRef
from ondevice_rag.ragcore.verification.answer_agreement_judge import MajorityResult


def _answer(text="원래 답", seed=42, logprobs=(-0.1,)):
    return GeneratedAnswer(text, (SourceRef(1, "m", "v1", 1, "s", "c1"),), ProcessingMode.NORMAL, 1, "qwen", "p",
                           logprobs, seed)


class Ctx:
    evidence = ("근거",)


class Scorer:
    def __init__(self, value):
        self.value, self.calls = value, []

    def score(self, answer, evidence):
        self.calls.append((answer, evidence))
        return self.value


class Regen:
    """seed마다 정해진 글을 낸다. 값이 예외 객체면 그 예외를 올린다."""

    def __init__(self, texts):
        self.texts, self.calls = texts, []

    def regenerate(self, answer, seed, engine, *, temperature, cancel_requested=None):
        self.calls.append((answer, seed, engine, temperature, cancel_requested))
        value = self.texts[seed]
        if isinstance(value, BaseException):
            raise value
        return replace(answer, text=value, seed=seed, token_logprobs=(-0.9,))


class Judge:
    """같은 글끼리만 일치로 본다(실제 판정기와 같은 과반·대표 규칙)."""

    def __init__(self):
        self.calls = []

    def find_majority(self, answers):
        self.calls.append(tuple(a.text for a in answers))
        groups = {}
        for index, item in enumerate(answers):
            groups.setdefault(item.text, []).append(index)
        best = max(groups.values(), key=lambda g: (len(g), -g[0]))
        return MajorityResult(passed=len(best) >= len(answers) // 2 + 1, size=len(best),
                              representative=answers[0] if 0 in best else answers[best[0]])


class Progress:
    def __init__(self):
        self.messages = []
        self.replace_flags = []

    def notify(self, message, *, replace=True):
        self.messages.append(message)
        self.replace_flags.append(replace)


def _make(score=0.3, texts=None, config=None, progress=None, judge=None):
    texts = {11: "원래 답", 23: "원래 답"} if texts is None else texts
    scorer, regen, judge = Scorer(score), Regen(texts), judge or Judge()
    seen = []

    def factory(rule_bundle):
        seen.append(rule_bundle)
        return judge

    engine = object()
    rechecker = OfflineAnswerRechecker(scorer, regen, engine, config or RecheckConfig(), factory,
                                       rule_bundle={"v": 1}, progress=progress)
    return rechecker, scorer, regen, judge, engine, seen


def test_confident_answer_passes_without_regeneration():
    rechecker, scorer, regen, judge, _, _ = _make(score=0.6, progress=Progress())
    answer = _answer()
    check = rechecker.check(Ctx(), answer)
    assert check.method is AnswerCheckMethod.RECHECK and check.passed and check.answer_confidence == 0.6
    assert (check.agreeing, check.total, check.regenerations) == (1, 1, 0)
    assert check.chosen_answer == "원래 답" and check.chosen_seed == 42 and check.fail_reason is None
    assert regen.calls == [] and judge.calls == [] and rechecker.progress.messages == []
    assert scorer.calls == [(answer, Ctx.evidence)]


def test_just_below_threshold_regenerates():
    rechecker, _, regen, _, _, _ = _make(score=0.5999)
    rechecker.check(Ctx(), _answer())
    assert [call[1] for call in regen.calls] == [11, 23]


def test_regeneration_uses_config_seeds_temperature_and_engine_in_order():
    config = RecheckConfig(seeds=(5, 6), temperature=0.9)
    rechecker, _, regen, _, engine, _ = _make(texts={5: "원래 답", 6: "원래 답"}, config=config)
    cancel = lambda: False
    rechecker.check(Ctx(), _answer(), cancel_requested=cancel)
    assert [(c[1], c[2], c[3], c[4]) for c in regen.calls] == [(5, engine, 0.9, cancel), (6, engine, 0.9, cancel)]


def test_all_agree_passes_and_keeps_original_as_representative():
    progress = Progress()
    rechecker, _, _, judge, _, _ = _make(progress=progress)
    check = rechecker.check(Ctx(), _answer())
    assert check.passed and check.fail_reason is None
    assert (check.agreeing, check.total, check.regenerations) == (3, 3, 2)
    assert check.chosen_seed == 42 and check.chosen_answer == "원래 답" and check.answer_confidence == 0.3
    assert judge.calls == [("원래 답", "원래 답", "원래 답")]
    assert progress.messages == [RECHECK_NOTICE]


def test_two_of_three_pass_and_regenerated_answer_can_be_representative():
    rechecker, *_ = _make(texts={11: "다른 답", 23: "다른 답"})
    check = rechecker.check(Ctx(), _answer())
    assert check.passed and (check.agreeing, check.total) == (2, 3)
    assert check.chosen_answer == "다른 답" and check.chosen_seed == 11
    assert check.chosen_model_id == "qwen" and check.chosen_token_logprobs == (-0.9,)


def test_no_majority_abstains_with_offline_uncertain():
    rechecker, *_ = _make(texts={11: "답2", 23: "답3"})
    check = rechecker.check(Ctx(), _answer())
    assert not check.passed and check.fail_reason is AbstainReason.OFFLINE_UNCERTAIN
    assert (check.agreeing, check.total, check.regenerations) == (1, 3, 2)
    assert check.method is AnswerCheckMethod.RECHECK


def test_failed_regeneration_is_survivable_only_with_remaining_majority():
    rechecker, *_ = _make(texts={11: RuntimeError("실패"), 23: "원래 답"})
    check = rechecker.check(Ctx(), _answer())
    assert check.passed and (check.agreeing, check.total, check.regenerations) == (2, 3, 1)


def test_all_regenerations_failing_must_not_pass_on_the_original_alone():
    rechecker, *_ = _make(texts={11: RuntimeError("a"), 23: ValueError("b")})
    check = rechecker.check(Ctx(), _answer())
    assert not check.passed and check.fail_reason is AbstainReason.OFFLINE_UNCERTAIN
    assert (check.agreeing, check.total, check.regenerations) == (1, 3, 0)


def test_cancellation_inside_regeneration_propagates():
    rechecker, *_ = _make(texts={11: GenerationCancelled("취소"), 23: "원래 답"})
    with pytest.raises(GenerationCancelled):
        rechecker.check(Ctx(), _answer())


def test_cancel_signal_between_regenerations_stops_before_next_call():
    rechecker, _, regen, judge, _, _ = _make()
    state = {"n": 0}

    def cancel():
        state["n"] += 1
        return state["n"] > 1   # 첫 재생성 전엔 꺼짐, 두 번째 전엔 켜짐

    with pytest.raises(GenerationCancelled):
        rechecker.check(Ctx(), _answer(), cancel_requested=cancel)
    assert [c[1] for c in regen.calls] == [11] and judge.calls == []


def test_with_rules_builds_new_judge_and_keeps_parts():
    rechecker, scorer, regen, judge, engine, seen = _make()
    other = rechecker.with_rules({"v": 2})
    assert seen == [{"v": 1}, {"v": 2}] and other is not rechecker
    assert (other.scorer, other.regenerator, other.engine, other.config) == (scorer, regen, engine, rechecker.config)
    assert other.rule_bundle == {"v": 2} and rechecker.rule_bundle == {"v": 1}


def test_more_than_four_seeds_rejected_at_construction():
    config = replace(RecheckConfig(), seeds=(1, 2, 3, 4, 5))
    with pytest.raises(ValueError, match="4개"):
        _make(config=config)


def test_works_inside_query_pipeline_call_convention():
    """파이프라인은 check(ctx, answer, cancel_requested=...)로 부른다(cancel_requested 인자를 받는지 확인)."""
    import inspect

    assert "cancel_requested" in inspect.signature(OfflineAnswerRechecker.check).parameters


def test_with_rules_uses_rebuild_when_given():
    built = []

    def rebuild(rule_bundle):
        built.append(rule_bundle)
        return "새 검사기"

    scorer, regen, judge = Scorer(0.3), Regen({}), Judge()
    rechecker = OfflineAnswerRechecker(scorer, regen, object(), RecheckConfig(), lambda b: judge, rebuild=rebuild)
    assert rechecker.with_rules({"v": 3}) == "새 검사기" and built == [{"v": 3}]
    assert rechecker.with_rules(None) == "새 검사기" and built == [{"v": 3}, None]


# ---------------------------------------------------------------- 시드 기록(NFR-10)·실패 수(timed_out)

def test_regeneration_seeds_are_recorded_on_ctx_for_the_log():
    ctx = Ctx()
    rechecker, *_ = _make()
    rechecker.check(ctx, _answer())
    assert ctx.recheck_seeds == (11, 23)


def test_confident_answer_records_no_seeds():
    ctx = Ctx()
    rechecker, *_ = _make(score=0.9)
    rechecker.check(ctx, _answer())
    assert getattr(ctx, "recheck_seeds", None) is None


def test_failed_regeneration_seed_is_still_recorded_and_counted_as_timed_out():
    ctx = Ctx()
    rechecker, *_ = _make(texts={11: RuntimeError("실패"), 23: "원래 답"})
    check = rechecker.check(ctx, _answer())
    assert ctx.recheck_seeds == (11, 23)
    assert (check.total, check.regenerations, check.timed_out) == (3, 1, 1)
    assert check.total == 1 + check.regenerations + check.timed_out


def test_all_regenerations_failing_counts_every_failure_as_timed_out():
    rechecker, *_ = _make(texts={11: RuntimeError("a"), 23: ValueError("b")})
    check = rechecker.check(Ctx(), _answer())
    assert (check.total, check.regenerations, check.timed_out) == (3, 0, 2)


def test_successful_regenerations_have_no_timed_out():
    rechecker, *_ = _make()
    assert rechecker.check(Ctx(), _answer()).timed_out == 0


def test_cancelled_recheck_keeps_seeds_tried_so_far():
    ctx = Ctx()
    rechecker, *_ = _make(texts={11: "원래 답", 23: GenerationCancelled("취소")})
    with pytest.raises(GenerationCancelled):
        rechecker.check(ctx, _answer())
    assert ctx.recheck_seeds == (11, 23)


def test_query_log_records_regeneration_seeds():
    """처리 로그 answer_check.seeds(4.10절 예시 [11, 23])가 실제로 채워진다."""
    from datetime import datetime, timezone

    from ondevice_rag.ragcore.domain.objects import QueryContext
    from ondevice_rag.ragcore.pipeline.query_log_writer import QueryLogWriter

    ctx = QueryContext(query_id="q", question="질문", asked_at=datetime(2026, 11, 24, tzinfo=timezone.utc),
                       access_level=1, db_version=1)
    rechecker, *_ = _make()
    ctx.answer_check = rechecker.check(ctx, _answer())
    record = QueryLogWriter().build_record(ctx)
    assert record["answer_check"]["seeds"] == [11, 23]
    assert record["answer_check"]["timed_out"] == 0 and record["answer_check"]["regenerations"] == 2


def test_query_log_has_no_seeds_without_regeneration():
    from datetime import datetime, timezone

    from ondevice_rag.ragcore.domain.objects import QueryContext
    from ondevice_rag.ragcore.pipeline.query_log_writer import QueryLogWriter

    ctx = QueryContext(query_id="q", question="질문", asked_at=datetime(2026, 11, 24, tzinfo=timezone.utc),
                       access_level=1, db_version=1)
    rechecker, *_ = _make(score=0.9)
    ctx.answer_check = rechecker.check(ctx, _answer())
    assert QueryLogWriter().build_record(ctx)["answer_check"]["seeds"] is None


def _log_ctx():
    from datetime import datetime, timezone

    from ondevice_rag.ragcore.domain.objects import QueryContext

    return QueryContext(query_id="q", question="질문", asked_at=datetime(2026, 11, 24, tzinfo=timezone.utc),
                        access_level=1, db_version=1)


def test_query_log_keeps_seeds_when_recheck_is_cancelled():
    """재생성 중 취소돼 answer_check가 만들어지지 않아도 시도한 시드는 로그에 남는다(4.10절)."""
    from ondevice_rag.ragcore.pipeline.query_log_writer import QueryLogWriter

    ctx = _log_ctx()
    rechecker, *_ = _make(texts={11: "원래 답", 23: GenerationCancelled("취소")})
    with pytest.raises(GenerationCancelled):
        rechecker.check(ctx, _answer())
    assert ctx.answer_check is None
    assert QueryLogWriter().build_record(ctx)["answer_check"] == {"seeds": [11, 23]}


def test_query_log_has_no_answer_check_when_nothing_was_tried():
    from ondevice_rag.ragcore.pipeline.query_log_writer import QueryLogWriter

    assert QueryLogWriter().build_record(_log_ctx())["answer_check"] is None


def test_query_log_survives_non_finite_logprobs(tmp_path):
    """로그확률에 NaN·무한대가 섞여도 그 질문의 로그 줄이 통째로 빠지지 않는다(값만 null)."""
    import json

    from ondevice_rag.ragcore.domain.enums import AnswerCheckMethod
    from ondevice_rag.ragcore.domain.objects import AnswerCheck
    from ondevice_rag.ragcore.pipeline.query_log_writer import QueryLogWriter

    ctx = _log_ctx()
    ctx.answer_check = AnswerCheck(method=AnswerCheckMethod.RECHECK, passed=True,
                                   chosen_token_logprobs=(-0.1, float("nan"), float("-inf")))
    writer = QueryLogWriter(tmp_path)
    writer.write(ctx)
    lines = (tmp_path / "logs" / "query-20261124.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["answer_check"]["chosen_token_logprobs"] == [-0.1, None, None]


# ---------------------------------------------------------------- 재확인 안내가 전환 안내를 덮어쓰지 않는다

def test_recheck_notice_does_not_replace_an_existing_notice():
    progress = Progress()
    rechecker, *_ = _make(progress=progress)
    rechecker.check(Ctx(), _answer())
    assert progress.messages == [RECHECK_NOTICE] and progress.replace_flags == [False]


def test_recheck_keeps_the_server_switch_notice_on_a_real_query_progress():
    from ondevice_rag.device.query.query_progress import QueryProgress

    switch = "서버 연결이 끊겨 단말기에서 답변합니다"
    progress = QueryProgress()
    progress.notify(switch)
    rechecker, *_ = _make(progress=progress)
    rechecker.check(Ctx(), _answer())
    assert progress.snapshot().notice == switch


def test_recheck_notice_shows_when_no_other_notice_exists():
    from ondevice_rag.device.query.query_progress import QueryProgress

    progress = QueryProgress()
    rechecker, *_ = _make(progress=progress)
    rechecker.check(Ctx(), _answer())
    assert progress.snapshot().notice == RECHECK_NOTICE
