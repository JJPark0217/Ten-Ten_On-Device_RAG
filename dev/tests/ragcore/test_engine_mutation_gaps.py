"""엔진·생성기(V-05·V-06) 독립 변이 시험에서 살아남았던 공백을 메우는 시험. 이름 끝 번호는 변이 번호(A02·A25·E12·E27)."""
from __future__ import annotations

import numpy as np

from ondevice_rag.ragcore.adapters.llama_cpp_engine import _LogprobCollector
from ondevice_rag.ragcore.domain.enums import ProcessingMode
from ondevice_rag.ragcore.domain.objects import GeneratedAnswer, LlmOutput, RetrievedChunk, SourceRef
from ondevice_rag.ragcore.generation.answer_generator import AnswerGenerator


class _Engine:
    model_id = "m"

    def __init__(self, logprobs):
        self.logprobs = logprobs
        self.calls = []

    def generate(self, prompt, options):
        self.calls.append(options)
        return LlmOutput("답", self.logprobs, 1.0)


def _chunk():
    return RetrievedChunk("c-1", 1, "매뉴얼", "v1", 3, "점검", 1, "", "펌프 점검 안내", 0.9)


def test_첫_생성에도_로그확률_요청이_엔진까지_간다_A02():
    engine = _Engine([-0.1])
    AnswerGenerator(want_logprobs=True).generate("질문", [_chunk()], ProcessingMode.NORMAL, engine)
    assert engine.calls[0].want_logprobs is True
    engine = _Engine(None)
    AnswerGenerator().generate("질문", [_chunk()], ProcessingMode.NORMAL, engine)
    assert engine.calls[0].want_logprobs is False


def test_엔진이_빈_로그확률을_주면_재생성_결과도_빈_튜플이다_A25():
    first = GeneratedAnswer("첫", (SourceRef(1, "m", "v1", 1, "s", "c-1"),), ProcessingMode.NORMAL, 1, "m", "프롬프트",
                            (-0.1,), 42)
    new = AnswerGenerator().regenerate(first, 11, _Engine([]), temperature=0.7)
    assert new.token_logprobs == ()          # None(로그확률 없음)과 구분된다


def test_호출_중간에_input_ids가_짧아지면_수집을_버린다_E12():
    collector = _LogprobCollector()
    scores = np.array([0.0, 1.0, 2.0], dtype=np.float64)
    collector(np.array([5, 6, 1]), scores)
    collector(np.array([5, 6, 2]), scores)      # 길이가 늘지 않았다(예상은 4). 마지막 토큰 id는 어휘 안이라 색인 오류로는 안 걸린다
    assert collector.result() is None


def test_로짓_배열을_나중에_덮어써도_이미_보관한_값을_쓴다_E27():
    collector = _LogprobCollector()
    row = np.array([0.0, 1.0, 2.0], dtype=np.float64)    # float64 배열은 변환 없이 같은 객체로 들어올 수 있다
    expected = float(row[2] - (2.0 + np.log(np.exp(row - 2.0).sum())))
    collector(np.array([5, 6, 7]), row)
    row[:] = 0.0                                          # llama-cpp-python이 같은 배열을 이어 쓰는 상황
    collector(np.array([5, 6, 7, 2]), np.array([0.0, 1.0, 2.0], dtype=np.float64))
    assert collector.result() == [expected]


def test_engine_taking_var_kwargs_receives_cancel_and_optional_values():
    """**kwargs로 받는 엔진에도 cancel_requested와 선택 인자를 넘긴다(ISS-168 변이 시험)."""
    class Engine:
        def generate(self, prompt, options, **kwargs):
            raise AssertionError("not called")

    cancel = lambda: False  # noqa: E731
    kwargs = AnswerGenerator._engine_kwargs(Engine(), cancel, reuse_prompt_cache=True)
    assert kwargs == {"cancel_requested": cancel, "reuse_prompt_cache": True}
