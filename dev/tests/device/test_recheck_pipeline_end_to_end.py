"""RECHECK 재확인기를 붙인 QueryPipeline.run 끝까지 시험(V-16 조립 + V-10 재확인 + 처리 로그).

모델과 Vector DB만 가짜다. 재확인기는 DefaultDeviceCore가 조립하는 실제 OfflineAnswerRechecker
(+ 실제 GroundingChecker·AnswerConfidenceScorer·AnswerAgreementJudge·AnswerGenerator)이고, fastapi는 필요 없다.
"""
from __future__ import annotations

import json
import threading

import numpy as np

from ondevice_rag.device.main import CoreParts, DefaultDeviceCore, DeviceConfig
from ondevice_rag.ragcore.domain.enums import AbstainReason, AnswerCheckMethod, QueryStatus
from ondevice_rag.ragcore.domain.exceptions import GenerationCancelled
from ondevice_rag.ragcore.domain.objects import LlmOutput, RetrievedChunk, SearchScope

EVIDENCE = "펌프 토출 압력은 300 kPa입니다."
QUESTION = "펌프 토출 압력은 얼마입니까?"
WRONG = "펌프 토출 압력은 500 kPa입니다 [1]"
RIGHT = "펌프 토출 압력은 300 kPa입니다 [1]"
GOOD_LOGPROBS = [-0.01] * 12   # 확신하는 토큰이라 신뢰도가 기준을 넘는다


class ScriptedEngine:
    """LlmEngine 계약(model_id·supports_logprobs·generate)을 따르는 가짜. generate는 호출 순서대로 정한 답을 낸다."""

    model_id = "test-llm"
    supports_logprobs = True

    def __init__(self, outputs):
        self.outputs = list(outputs)
        self.calls = []          # (options.seed, options.temperature, want_logprobs, reuse_prompt_cache)
        self._lock = threading.Lock()

    def generate(self, prompt, options, *, reuse_prompt_cache=False, cancel_requested=None):
        with self._lock:
            self.calls.append((options.seed, options.temperature, options.want_logprobs, reuse_prompt_cache))
            text, logprobs = self.outputs[len(self.calls) - 1]
        return LlmOutput(text, list(logprobs) if options.want_logprobs else None, 0.1)


class Embedder:
    model_id = "test-embedder"
    dimension = 2

    def embed_query(self, question):
        return np.asarray([[1.0, 0.0]], dtype=np.float32)

    def embed_texts(self, texts):
        return np.asarray([[1.0, 0.0] for _ in texts], dtype=np.float32)


class Store:
    def __init__(self, items):
        self.items = items

    def search_similar(self, vector, k, where, collection=None):
        return self.items[:k]


def _chunk():
    return RetrievedChunk("1-00001", 1, "펌프매뉴얼", "2", 3, "사양", 1, "공통", EVIDENCE, 0.95,
                          np.asarray([1.0, 0.0], dtype=np.float32))


def _scope():
    return SearchScope(1, frozenset({1}), frozenset({1}), "manual_chunks", 1, doc_versions={1: "2"})


CANCEL = object()   # ScriptedEngine 출력 자리에 두면 그 생성 도중 취소가 들어온 것으로 한다


def _run(tmp_path, outputs, *, with_recheck=True, seeds=(11, 23), engine=None):
    cfg = DeviceConfig.from_mapping(
        {"device": {"server_url": "http://s"}, "models": {"device_llm": "q", "embedding": "e"},
         "answer_check": {"device": "RECHECK" if with_recheck else "NONE"},
         "recheck": {"seeds": list(seeds)}, "paths": {"data_root": "var"}}, base_dir=tmp_path)
    engine, embedder = engine or ScriptedEngine(outputs), Embedder()
    core = DefaultDeviceCore()
    checker = core.answer_checker(cfg, engine, embedder=embedder)
    generator = checker.regenerator if with_recheck else None
    parts = CoreParts(cfg, engine, embedder, Store([_chunk()]), checker, None, answer_generator=generator)
    try:
        result = core.pipeline(parts).run(QUESTION, _scope(), cancel_requested=getattr(engine, "cancelled", None))
    except GenerationCancelled as error:
        result = error                     # 취소는 호출자에게 그대로 올라온다(QueryPipeline.run 문서)
    rows = [json.loads(line) for path in sorted((cfg.paths.data_root / "logs").glob("query-*.jsonl"))
            for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return result, engine, rows


def test_numeric_contradiction_sends_the_first_answer_to_regeneration_and_replaces_it(tmp_path):
    result, engine, rows = _run(tmp_path, [(WRONG, GOOD_LOGPROBS), (RIGHT, GOOD_LOGPROBS), (RIGHT, GOOD_LOGPROBS)])
    # 첫 생성 1번 + 재생성 2번. 재생성은 설정한 시드·온도에 프롬프트 캐시 재사용을 켠다
    assert [call[0] for call in engine.calls] == [42, 11, 23]
    assert all(call[2] for call in engine.calls)                       # 로그확률을 요청했다
    assert [call[3] for call in engine.calls] == [False, True, True]
    assert result.status is QueryStatus.ANSWERED
    assert result.answer == RIGHT and "500" not in result.answer         # 어긋난 첫 답이 맞는 답으로 바뀌었다
    check = result.answer_check
    assert check.method is AnswerCheckMethod.RECHECK and check.passed
    assert check.regenerations == 2 and check.agreeing == 2 and check.total == 3
    assert check.chosen_answer == RIGHT and check.chosen_seed in (11, 23)
    logged = [row for row in rows if "answer_check" in row][-1]["answer_check"]
    assert logged["seeds"] == [11, 23]
    assert logged["method"] == "RECHECK" and logged["regenerations"] == 2


def test_correct_first_answer_passes_without_regeneration(tmp_path):
    result, engine, rows = _run(tmp_path, [(RIGHT, GOOD_LOGPROBS)])
    assert len(engine.calls) == 1                                        # 재생성 없음
    assert result.status is QueryStatus.ANSWERED and result.answer == RIGHT
    check = result.answer_check
    assert check.method is AnswerCheckMethod.RECHECK and check.passed and check.regenerations == 0
    logged = [row for row in rows if "answer_check" in row][-1]["answer_check"]
    assert logged["seeds"] is None


def test_without_the_rechecker_the_wrong_answer_goes_out_unchanged(tmp_path):
    # 재확인기가 실제로 하는 일을 보여 주는 대조: 끄면 어긋난 첫 답이 그대로 나간다
    result, engine, _ = _run(tmp_path, [(WRONG, None)], with_recheck=False)
    assert len(engine.calls) == 1 and result.answer == WRONG


class CancellingEngine(ScriptedEngine):
    """출력이 CANCEL인 차례에 생성 도중 취소가 들어온 것처럼 한다(화면의 '취소'가 엔진의 토큰 콜백을 멈춘 경우)."""

    def __init__(self, outputs):
        super().__init__(outputs)
        self._cancel = threading.Event()

    def cancelled(self):
        return self._cancel.is_set()

    def generate(self, prompt, options, *, reuse_prompt_cache=False, cancel_requested=None):
        with self._lock:
            index = len(self.calls)
            planned = self.outputs[index]
        if planned is CANCEL:
            with self._lock:
                self.calls.append((options.seed, options.temperature, options.want_logprobs, reuse_prompt_cache))
            self._cancel.set()
            raise GenerationCancelled("Query cancelled")
        return super().generate(prompt, options, reuse_prompt_cache=reuse_prompt_cache,
                                cancel_requested=cancel_requested)


def test_all_candidates_contradict_so_the_question_is_held_as_offline_uncertain(tmp_path):
    # 첫 답과 재생성 둘 다 근거와 어긋나면 과반이 없어 OFFLINE_UNCERTAIN 보류이고, 틀린 수치는 나가지 않는다
    result, engine, rows = _run(tmp_path, [(WRONG, GOOD_LOGPROBS)] * 3)
    assert [call[0] for call in engine.calls] == [42, 11, 23]
    assert result.status is QueryStatus.ABSTAINED
    assert result.abstain is not None and result.abstain.reason is AbstainReason.OFFLINE_UNCERTAIN
    assert result.answer is None
    check = result.answer_check
    assert check.method is AnswerCheckMethod.RECHECK and not check.passed
    assert check.regenerations == 2 and check.agreeing == 0 and check.total == 3
    row = [row for row in rows if "answer_check" in row][-1]
    assert row["mode"]["abstain_reason"] == "OFFLINE_UNCERTAIN"
    assert row["answer_check"]["seeds"] == [11, 23] and row["answer_check"]["passed"] is False


def test_cancel_during_the_second_regeneration_logs_both_seeds(tmp_path):
    # 리뷰 3번: 두 번째 재생성 중에 취소해도 시도한 시드가 로그에 남는다
    engine = CancellingEngine([(WRONG, GOOD_LOGPROBS), (RIGHT, GOOD_LOGPROBS), CANCEL])
    result, engine, rows = _run(tmp_path, None, engine=engine)
    assert isinstance(result, GenerationCancelled)
    assert [call[0] for call in engine.calls] == [42, 11, 23]
    assert len(rows) == 1
    row = rows[0]
    assert row["cancelled"] is True and row["mode"]["processing_mode"] == "ERROR"
    assert row["answer_check"] == {"seeds": [11, 23]}


def test_cancel_before_any_regeneration_logs_no_seed(tmp_path):
    # 첫 생성 도중 취소면 재생성을 시작하지 않았으므로 시드가 없다(로그 줄은 남는다)
    engine = CancellingEngine([CANCEL])
    result, engine, rows = _run(tmp_path, None, engine=engine)
    assert isinstance(result, GenerationCancelled)
    assert [call[0] for call in engine.calls] == [42]
    assert len(rows) == 1 and rows[0]["cancelled"] is True
    assert rows[0]["answer_check"] is None
