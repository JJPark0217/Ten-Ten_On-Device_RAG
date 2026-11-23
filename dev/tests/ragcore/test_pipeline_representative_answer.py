"""QueryPipeline._finish의 대표 답변 교체(V-19) 시험."""
from __future__ import annotations

from ondevice_rag.ragcore.domain.enums import AbstainReason, AnswerCheckMethod, ProcessingMode, QueryStatus
from ondevice_rag.ragcore.domain.objects import AnswerCheck, GeneratedAnswer, SourceRef
from ondevice_rag.ragcore.pipeline.query_pipeline import QueryPipeline

SOURCES = (SourceRef(1, "매뉴얼", "v1", 3, "절", "c1"), SourceRef(2, "매뉴얼2", "v1", 5, "절", "c2"))


def _first():
    return GeneratedAnswer("첫 답", SOURCES, ProcessingMode.NORMAL, 2, "primary", "p", (-0.1,), 42)


class _Ctx:
    abstain = None
    decided_mode = ProcessingMode.NORMAL
    processing_mode = None
    query_id, db_version, processed_by, operating_mode = "q", 1, None, None
    evidence = ()

    def __init__(self, check, abstain=None):
        self.answer, self.answer_check, self.abstain = _first(), check, abstain


class _Pipe(QueryPipeline):
    def __init__(self):
        self.logged = []

    def _write_log(self, ctx):
        # 로그에 쓰이는 시점의 ctx.answer를 기록한다.
        self.logged.append(ctx.answer)


def _check(**kw):
    return AnswerCheck(AnswerCheckMethod.ENSEMBLE, True, 2, 3, **kw)


def test_대표_답이_다르면_답변_본문이_교체되고_출처는_첫_답_그대로():
    pipe, ctx = _Pipe(), _Ctx(_check(chosen_answer="대표 답", chosen_model_id="sub",
                                     chosen_token_logprobs=(-0.7, -0.8), chosen_seed=9))
    result = pipe._finish(ctx)
    assert result.status is QueryStatus.ANSWERED
    assert result.answer == "대표 답"
    assert result.sources == SOURCES
    assert (ctx.answer.model_id, ctx.answer.token_logprobs, ctx.answer.seed) == ("sub", (-0.7, -0.8), 9)
    assert ctx.answer.sources == SOURCES and ctx.answer.prompt == "p"
    assert pipe.logged[0].text == "대표 답" and pipe.logged[0].model_id == "sub"   # 로그 기록 전에 반영


def test_chosen_seed가_없으면_첫_답의_시드를_유지():
    ctx = _Ctx(_check(chosen_answer="대표 답", chosen_model_id="sub", chosen_token_logprobs=None))
    _Pipe()._finish(ctx)
    assert (ctx.answer.seed, ctx.answer.token_logprobs, ctx.answer.model_id) == (42, None, "sub")


def test_chosen_model_id가_없으면_본문만_바뀌고_모델_정보는_그대로():
    ctx = _Ctx(_check(chosen_answer="대표 답", chosen_token_logprobs=(-9.0,)))
    _Pipe()._finish(ctx)
    assert ctx.answer.text == "대표 답"
    assert (ctx.answer.model_id, ctx.answer.token_logprobs) == ("primary", (-0.1,))


def test_chosen_answer가_None이면_변화_없음():
    ctx = _Ctx(_check(chosen_model_id="sub", chosen_seed=9))
    result = _Pipe()._finish(ctx)
    assert result.answer == "첫 답"
    assert ctx.answer == _first()


def test_answer_check가_없으면_변화_없음():
    ctx = _Ctx(None)
    result = _Pipe()._finish(ctx)
    assert result.answer == "첫 답" and ctx.answer == _first()


def test_보류면_대표_답으로_교체하지_않는다():
    from ondevice_rag.ragcore.domain.objects import AbstainNotice
    check = AnswerCheck(AnswerCheckMethod.ENSEMBLE, False, 1, 3, chosen_answer="대표 답",
                        chosen_model_id="sub", chosen_seed=9, fail_reason=AbstainReason.ENSEMBLE_DISAGREE)
    notice = AbstainNotice.__new__(AbstainNotice)
    ctx = _Ctx(check, abstain=notice)
    result = _Pipe()._finish(ctx)
    assert result.status is QueryStatus.ABSTAINED
    assert ctx.answer == _first()
