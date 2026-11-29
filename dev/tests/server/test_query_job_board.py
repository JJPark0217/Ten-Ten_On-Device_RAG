"""QueryJobBoard 시험 (S-29 제출, S-30 조회·취소·10분 보관, S-38 처리 단계 갱신)."""
from __future__ import annotations

import logging
import threading
import time
from types import SimpleNamespace

import pytest

from ondevice_rag.ragcore.domain.enums import (
    FinalProcessingMode,
    OperatingMode,
    ProcessedBy,
    QueryJobFailReason,
    QueryJobStatus,
    QueryStatus,
)
from ondevice_rag.ragcore.domain.objects import QueryResult
from ondevice_rag.server.query.query_job_board import (
    JOB_TIMEOUT_S,
    MAX_RUNNING_PER_DEVICE,
    RESULT_TTL_S,
    STAGE_KEYS,
    InvalidQuery,
    QueryJobBoard,
    TooManyQueries,
    failed_result,
)

WAIT_S = 5.0


def _device(device_id="dev-a", level=2):
    return SimpleNamespace(device_id=device_id, access_level=level)


A = _device("dev-a")      # 조회·취소하는 단말기(등급 2)
B = _device("dev-b")


def _result(status=QueryStatus.ANSWERED, query_id="srv-1"):
    return QueryResult(
        query_id=query_id,
        status=status,
        processing_mode=FinalProcessingMode.NORMAL if status is not QueryStatus.FAILED else FinalProcessingMode.ERROR,
        processed_by=ProcessedBy.SERVER,
        operating_mode=OperatingMode.INTERNAL,
        db_version=7,
        answer="답" if status is QueryStatus.ANSWERED else None,
    )


class FakeClock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


class GatedRunner:
    """질문마다 gate가 열릴 때까지 기다리는 실행기. 호출 기록과 받은 콜백을 남긴다."""

    def __init__(self, result=None, stages=(), raise_exc=None):
        self.result = result if result is not None else _result()
        self.stages = stages
        self.raise_exc = raise_exc
        self.gate = threading.Event()
        self.started = threading.Event()
        self.finished = threading.Event()
        self.calls = []
        self.cancel_seen = None

    def __call__(self, device, question, *, on_stage, cancel_requested):
        self.calls.append((device, question, on_stage, cancel_requested))
        for stage in self.stages:
            on_stage(stage)
        self.started.set()
        try:
            assert self.gate.wait(WAIT_S), "gate가 열리지 않았습니다"
            self.cancel_seen = cancel_requested()
            if self.raise_exc is not None:
                raise self.raise_exc
            return self.result
        finally:
            self.finished.set()


def _wait_until(predicate, timeout=WAIT_S):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


def _finish(board, job_id, runner):
    runner.gate.set()
    assert _wait_until(lambda: board.status(job_id, A).status is not QueryJobStatus.RUNNING)
    return board.status(job_id, A)


def _wait_finished(board, job_id, requester):
    """requester로 조회하며 작업이 끝나기를 기다린다(조회마다 등급 재확인이 requester로 돈다)."""
    assert _wait_until(lambda: board.status(job_id, requester).status is not QueryJobStatus.RUNNING)
    return board.status(job_id, requester)


@pytest.fixture
def boards():
    made = []

    def make(runner, **kwargs):
        board = QueryJobBoard(runner, **kwargs)
        made.append(board)
        return board

    yield make
    for board in made:
        board.shutdown(wait=False)


# ---------------------------------------------------------------- 제출 (S-29)

def test_submit_runs_runner_with_device_question_and_callbacks(boards):
    runner = GatedRunner()
    board = boards(runner, job_id_factory=lambda: "job-1")
    device = _device()
    assert board.submit(device, "냉각팬 점검 주기는?", "c-1") == "job-1"
    assert runner.started.wait(WAIT_S)
    called_device, question, on_stage, cancel_requested = runner.calls[0]
    assert called_device is device
    assert question == "냉각팬 점검 주기는?"
    assert callable(on_stage) and cancel_requested() is False
    view = board.status("job-1", A)
    assert view.status is QueryJobStatus.RUNNING and view.result is None
    view = _finish(board, "job-1", runner)
    assert view.status is QueryJobStatus.DONE
    assert view.result is runner.result


@pytest.mark.parametrize("question", ["", "   ", None, 3])
def test_submit_rejects_blank_question(boards, question):
    runner = GatedRunner()
    board = boards(runner)
    with pytest.raises(InvalidQuery):
        board.submit(_device(), question)
    assert runner.calls == [] and board.active_count() == 0


@pytest.mark.parametrize("device", [SimpleNamespace(access_level=1), SimpleNamespace(device_id="", access_level=1),
                                    SimpleNamespace(device_id=7, access_level=1)])
def test_submit_rejects_device_without_id(boards, device):
    """서버 쪽 결함(인증기가 이상한 값을 줌)이므로 InvalidQuery(422)가 아니고, 단말기 정보를 메시지에 싣지 않는다."""
    board = boards(GatedRunner())
    device.device_token_hash = "secret-hash"
    with pytest.raises(ValueError) as err:
        board.submit(device, "질문")
    assert not isinstance(err.value, InvalidQuery)
    assert "secret-hash" not in str(err.value) and "namespace" not in str(err.value)
    assert board.active_count() == 0


@pytest.mark.parametrize("kwargs, match", [
    ({"job_timeout_s": 0}, "마감"), ({"job_timeout_s": "60"}, "마감"),
    ({"max_running_per_device": 0}, "진행 작업 수"), ({"max_running_per_device": True}, "진행 작업 수"),
])
def test_rejects_bad_limits(kwargs, match):
    with pytest.raises(ValueError, match=match):
        QueryJobBoard(GatedRunner(), **kwargs)


def test_default_limits():
    assert (JOB_TIMEOUT_S, MAX_RUNNING_PER_DEVICE) == (60.0, 2)


@pytest.mark.parametrize("workers", [0, -1, True, "4", 2.0])
def test_rejects_bad_worker_count(workers):
    with pytest.raises(ValueError, match="스레드 수"):
        QueryJobBoard(GatedRunner(), workers=workers)


class ManualExecutor:
    """submit한 일을 바로 돌리지 않고 쥐고 있는 실행기. future.cancel()은 이미 시작된 것처럼 실패한다."""

    def __init__(self):
        self.pending = []

    def submit(self, fn, *args):
        self.pending.append((fn, args))
        return SimpleNamespace(cancel=lambda: False)

    def run_all(self):
        while self.pending:
            fn, args = self.pending.pop(0)
            fn(*args)

    def shutdown(self, wait=True, cancel_futures=False):
        pass


def test_job_cancelled_while_being_picked_up_does_not_run(boards):
    """풀 스레드가 작업을 꺼낸 뒤 잠금을 잡기 전에 취소된 경우(future.cancel()이 늦음)."""
    runner = GatedRunner()
    executor = ManualExecutor()
    board = boards(runner, executor=executor)
    job_id = board.submit(_device(), "질문")
    assert board.cancel(job_id, A) is True
    executor.run_all()
    assert runner.calls == [] and board.status(job_id, A) is None


@pytest.mark.parametrize("ttl", [0, -1, True, "600"])
def test_rejects_bad_result_ttl(ttl):
    with pytest.raises(ValueError):
        QueryJobBoard(GatedRunner(), result_ttl_s=ttl)


def test_job_id_collision_is_an_error(boards):
    runner = GatedRunner()
    board = boards(runner, job_id_factory=lambda: "same")
    board.submit(_device("dev-a"), "첫 질문")
    with pytest.raises(RuntimeError):
        board.submit(_device("dev-b"), "둘째 질문")
    assert board.active_count() == 1
    runner.gate.set()


def test_default_job_ids_are_unique(boards):
    runner = GatedRunner()
    board = boards(runner)
    ids = {board.submit(_device(f"dev-{i}"), f"질문 {i}") for i in range(5)}
    assert len(ids) == 5
    runner.gate.set()


def test_pool_runs_up_to_worker_count_in_parallel(boards):
    barrier = threading.Barrier(4, timeout=WAIT_S)

    def runner(device, question, *, on_stage, cancel_requested):
        barrier.wait()             # 4개가 동시에 실행 중이어야 통과한다
        return _result(query_id=question)

    board = boards(runner, workers=4)
    ids = [board.submit(_device(f"dev-{i}"), f"q{i}") for i in range(4)]
    assert _wait_until(lambda: all(board.status(j, _device(f"dev-{i}")).status is QueryJobStatus.DONE
                                   for i, j in enumerate(ids)))


def test_default_pool_has_four_workers(boards):
    board = boards(GatedRunner())
    assert board._executor._max_workers == 4


# ---------------------------------------------------------------- 결과 (S-30)

def test_failed_result_marks_job_failed(boards):
    runner = GatedRunner(result=_result(QueryStatus.FAILED))
    board = boards(runner)
    job_id = board.submit(_device(), "질문")
    view = _finish(board, job_id, runner)
    assert view.status is QueryJobStatus.FAILED
    assert view.result.status is QueryStatus.FAILED
    assert view.fail_reason is QueryJobFailReason.ERROR      # 파이프라인이 낸 처리 실패(ISS-147 ③)


def test_abstained_result_is_done(boards):
    runner = GatedRunner(result=_result(QueryStatus.ABSTAINED))
    board = boards(runner)
    job_id = board.submit(_device(), "질문")
    view = _finish(board, job_id, runner)
    assert view.status is QueryJobStatus.DONE and view.fail_reason is None


def test_runner_exception_becomes_failed_result_and_is_logged(boards, caplog):
    runner = GatedRunner(raise_exc=RuntimeError("vector db down"))
    board = boards(runner)
    job_id = board.submit(_device(), "질문")
    with caplog.at_level(logging.ERROR, logger="ondevice_rag.server.query.query_job_board"):
        view = _finish(board, job_id, runner)
    assert view.status is QueryJobStatus.FAILED
    r = view.result
    assert r.status is QueryStatus.FAILED and r.processing_mode is FinalProcessingMode.ERROR
    assert r.processed_by is ProcessedBy.SERVER and r.operating_mode is OperatingMode.INTERNAL
    assert r.query_id.startswith("srv-") and r.db_version == 0
    assert view.fail_reason is QueryJobFailReason.ERROR
    assert any(job_id in rec.getMessage() and rec.exc_info for rec in caplog.records)


def test_runner_returning_wrong_type_is_failed(boards):
    runner = GatedRunner(result={"status": "ANSWERED"})
    board = boards(runner)
    job_id = board.submit(_device(), "질문")
    view = _finish(board, job_id, runner)
    assert view.status is QueryJobStatus.FAILED and view.result.status is QueryStatus.FAILED
    assert view.fail_reason is QueryJobFailReason.ERROR


def test_failed_result_helper():
    r = failed_result("srv-x", db_version=5)
    assert (r.query_id, r.db_version, r.status, r.answer) == ("srv-x", 5, QueryStatus.FAILED, None)
    assert failed_result().query_id != failed_result().query_id


def test_status_of_unknown_job_is_none(boards):
    assert boards(GatedRunner()).status("nope", A) is None


# ---------------------------------------------------------------- 결과 10분 보관 (S-30)

def test_finished_result_is_kept_for_ten_minutes(boards):
    clock = FakeClock()
    runner = GatedRunner()
    board = boards(runner, clock=clock)
    job_id = board.submit(_device(), "질문")
    _finish(board, job_id, runner)
    assert RESULT_TTL_S == 600.0
    clock.now += RESULT_TTL_S - 0.001
    assert board.status(job_id, A).status is QueryJobStatus.DONE
    clock.now += 0.001
    assert board.cancel(job_id, A) is False       # 지우기 전이라도 보관 시간이 지난 작업은 취소할 것이 없다
    assert board.status(job_id, A) is None
    assert board.active_count() == 0


def test_ttl_counts_from_finish_not_submit(boards):
    clock = FakeClock()
    runner = GatedRunner()
    board = boards(runner, clock=clock, result_ttl_s=10, job_timeout_s=1000)
    job_id = board.submit(_device(), "질문")
    assert runner.started.wait(WAIT_S)
    clock.now += 100                       # 실행 중에는 보관 시간이 지나도 지우지 않는다(마감 전)
    assert board.status(job_id, A).status is QueryJobStatus.RUNNING
    _finish(board, job_id, runner)
    clock.now += 9.9
    assert board.status(job_id, A) is not None
    clock.now += 0.1
    assert board.status(job_id, A) is None


def test_expired_jobs_are_purged_on_submit(boards):
    clock = FakeClock()
    runner = GatedRunner()
    board = boards(runner, clock=clock, result_ttl_s=1)
    old = board.submit(_device(), "옛 질문")
    _finish(board, old, runner)
    clock.now += 5
    board.submit(_device(), "새 질문")
    assert old not in board._jobs


# ---------------------------------------------------------------- 단말기별 작업

def test_other_device_cannot_see_or_cancel_job(boards):
    runner = GatedRunner()
    board = boards(runner)
    job_id = board.submit(_device("dev-a"), "질문")
    assert board.status(job_id, B) is None
    assert board.cancel(job_id, B) is False
    assert board.status(job_id, A).status is QueryJobStatus.RUNNING
    view = _finish(board, job_id, runner)
    assert view.status is QueryJobStatus.DONE
    assert board.status(job_id, B) is None


# ---------------------------------------------------------------- 취소 (S-30)

def test_cancel_running_job_requests_stop_and_discards_result(boards):
    runner = GatedRunner()
    board = boards(runner)
    job_id = board.submit(_device(), "질문")
    assert runner.started.wait(WAIT_S)
    future = board._jobs[job_id].future
    assert board.cancel(job_id, A) is True
    assert board.status(job_id, A) is None
    assert board.cancel(job_id, A) is False
    runner.gate.set()
    future.result(timeout=WAIT_S)          # _run이 결과를 넣으려 한 뒤까지 기다린다
    assert runner.cancel_seen is True
    assert board.status(job_id, A) is None and board.active_count() == 0


def test_cancel_queued_job_never_runs(boards):
    runner = GatedRunner()
    board = boards(runner, workers=1)
    first = board.submit(_device("dev-b"), "첫 질문")
    assert runner.started.wait(WAIT_S)
    second = board.submit(_device("dev-a"), "둘째 질문")
    assert board.cancel(second, A) is True
    assert board._in_pool == {"dev-b": 1}           # 기다리던 작업은 취소하면 바로 풀 사용 수에서 빠진다
    runner.gate.set()
    board._jobs[first].future.result(timeout=WAIT_S)
    board._executor.shutdown(wait=True)
    assert [q for _, q, _, _ in runner.calls] == ["첫 질문"]
    assert board.status(second, A) is None
    assert board._in_pool == {}


def test_cancelled_job_exception_is_not_logged_as_error(boards, caplog):
    runner = GatedRunner(raise_exc=RuntimeError("generation cancelled"))
    board = boards(runner)
    job_id = board.submit(_device(), "질문")
    assert runner.started.wait(WAIT_S)
    future = board._jobs[job_id].future
    with caplog.at_level(logging.ERROR, logger="ondevice_rag.server.query.query_job_board"):
        board.cancel(job_id, A)
        runner.gate.set()
        future.result(timeout=WAIT_S)
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_cancel_finished_job_removes_result(boards):
    runner = GatedRunner()
    board = boards(runner)
    job_id = board.submit(_device(), "질문")
    _finish(board, job_id, runner)
    assert board.cancel(job_id, A) is True
    assert board.status(job_id, A) is None


# ---------------------------------------------------------------- 처리 단계 갱신 (S-38)

def test_stage_keys_match_timing_ms_contract():
    assert STAGE_KEYS == ("analyze", "embed", "risk", "retrieve_1", "confidence", "decide",
                          "expand_retrieve_2", "consistency", "generate", "answer_check")


def test_on_stage_updates_current_stage(boards):
    runner = GatedRunner(stages=("analyze", "embed", "retrieve_1"))
    board = boards(runner)
    job_id = board.submit(_device(), "질문")
    assert runner.started.wait(WAIT_S)
    assert board.status(job_id, A).stage == "retrieve_1"
    on_stage = runner.calls[0][2]
    on_stage("generate")
    assert board.status(job_id, A).stage == "generate"
    view = _finish(board, job_id, runner)
    assert view.stage == "generate"           # 끝난 뒤에는 마지막 단계를 그대로 둔다
    on_stage("answer_check")                  # 끝난 작업의 단계는 바뀌지 않는다
    assert board.status(job_id, A).stage == "generate"


def test_stage_is_none_before_first_report(boards):
    runner = GatedRunner()
    board = boards(runner)
    job_id = board.submit(_device(), "질문")
    assert runner.started.wait(WAIT_S)
    assert board.status(job_id, A).stage is None
    runner.gate.set()


@pytest.mark.parametrize("bad", [None, "", 3, b"embed"])
def test_bad_stage_values_are_ignored_without_raising(boards, caplog, bad):
    runner = GatedRunner(stages=("embed",))
    board = boards(runner)
    job_id = board.submit(_device(), "질문")
    assert runner.started.wait(WAIT_S)
    with caplog.at_level(logging.WARNING, logger="ondevice_rag.server.query.query_job_board"):
        runner.calls[0][2](bad)
    assert board.status(job_id, A).stage == "embed"
    assert any("단계" in r.getMessage() for r in caplog.records)
    runner.gate.set()


def test_unknown_stage_key_is_passed_through(boards):
    runner = GatedRunner(stages=("rerank",))     # 단말기는 모르는 키를 '처리 중'으로 보인다(ISS-126)
    board = boards(runner)
    job_id = board.submit(_device(), "질문")
    assert runner.started.wait(WAIT_S)
    assert board.status(job_id, A).stage == "rerank"
    runner.gate.set()


def test_stage_after_cancel_is_ignored(boards):
    runner = GatedRunner()
    board = boards(runner)
    job_id = board.submit(_device(), "질문")
    assert runner.started.wait(WAIT_S)
    board.cancel(job_id, A)
    runner.calls[0][2]("generate")              # 예외 없이 무시
    runner.gate.set()


# ---------------------------------------------------------------- client_query_id 재제출

def test_resubmit_with_same_client_query_id_returns_same_job(boards):
    runner = GatedRunner()
    board = boards(runner)
    first = board.submit(_device(), "질문", "c-1")
    assert board.submit(_device(), "질문", "c-1") == first
    assert runner.started.wait(WAIT_S)
    _finish(board, first, runner)
    assert board.submit(_device(), "질문", "c-1") == first     # 결과 보관 중에도 같은 작업
    assert len(runner.calls) == 1


def test_same_client_query_id_with_other_question_is_rejected(boards):
    runner = GatedRunner()
    board = boards(runner)
    board.submit(_device(), "질문", "c-1")
    with pytest.raises(InvalidQuery):
        board.submit(_device(), "다른 질문", "c-1")
    runner.gate.set()


def test_client_query_id_is_per_device(boards):
    runner = GatedRunner()
    board = boards(runner)
    a = board.submit(_device("dev-a"), "질문", "c-1")
    b = board.submit(_device("dev-b"), "질문", "c-1")
    assert a != b
    runner.gate.set()


def test_client_query_id_reusable_after_cancel_or_expiry(boards):
    clock = FakeClock()
    runner = GatedRunner()
    board = boards(runner, clock=clock, result_ttl_s=1)
    first = board.submit(_device(), "질문", "c-1")
    board.cancel(first, A)
    second = board.submit(_device(), "질문", "c-1")
    assert second != first
    _finish(board, second, runner)
    clock.now += 2
    third = board.submit(_device(), "질문", "c-1")
    assert third not in (first, second)
    board.cancel(third, A)
    assert board._by_client == {}             # 지운 작업의 재제출 색인도 남기지 않는다


def test_empty_client_query_id_does_not_deduplicate(boards):
    runner = GatedRunner()
    board = boards(runner, max_running_per_device=10)
    assert board.submit(_device(), "질문", "") != board.submit(_device(), "질문", "")
    assert board.submit(_device(), "질문") != board.submit(_device(), "질문")
    runner.gate.set()


# ---------------------------------------------------------------- 종료

def test_shutdown_rejects_new_jobs_and_requests_stop(boards):
    runner = GatedRunner()
    board = boards(runner, workers=1)
    running = board.submit(_device("dev-b"), "첫 질문")
    assert runner.started.wait(WAIT_S)
    board.submit(_device("dev-a"), "기다리는 질문")
    future = board._jobs[running].future
    board.shutdown(wait=False)
    with pytest.raises(RuntimeError, match="닫혔"):
        board.submit(_device(), "새 질문")
    assert runner.calls[0][3]() is True
    runner.gate.set()
    future.result(timeout=WAIT_S)
    board._executor.shutdown(wait=True)     # 기다리던 작업이 실행되지 않았음을 확정한다
    assert [q for _, q, _, _ in runner.calls] == ["첫 질문"]
    assert board.status(running, B).status is QueryJobStatus.RUNNING   # 결과를 버렸다


# ---------------------------------------------------------------- 권한 재확인

@pytest.mark.parametrize("current", [1, None, "2", True])
def test_lowered_level_turns_done_job_into_failure(boards, caplog, current):
    runner = GatedRunner()
    board = boards(runner)
    job_id = board.submit(_device(level=2), "질문")
    _finish(board, job_id, runner)
    with caplog.at_level(logging.WARNING, logger="ondevice_rag.server.query.query_job_board"):
        view = board.status(job_id, _device(level=current))
        board.status(job_id, _device(level=current))                    # 다시 조회해도 한 번만 바꾸고 알린다
    assert view.status is QueryJobStatus.FAILED
    assert view.result.status is QueryStatus.FAILED and view.result.answer is None
    assert view.fail_reason is QueryJobFailReason.ACCESS_LEVEL_LOWERED
    assert sum("권한 등급" in r.getMessage() for r in caplog.records) == 1
    again = board.status(job_id, A)                                    # 등급이 돌아와도 결과는 이미 버렸다
    assert again.status is QueryJobStatus.FAILED and again.fail_reason is QueryJobFailReason.ACCESS_LEVEL_LOWERED


def test_lowered_level_relabels_job_that_already_failed(boards):
    # ISS-147 ③: ERROR로 실패한 작업이라도 등급이 낮아진 것을 알면 원인을 바꾼다. ERROR 그대로면 단말기가 같은 질문을
    # 단말기 문서로 답하는데, 등급이 낮아진 단말기에는 동기화 전의 상위 등급 문서가 남아 있을 수 있다
    runner = GatedRunner(raise_exc=RuntimeError("ollama down"))
    board = boards(runner)
    job_id = board.submit(_device(level=2), "질문")
    failed = _finish(board, job_id, runner)
    assert failed.fail_reason is QueryJobFailReason.ERROR
    view = board.status(job_id, _device(level=1))
    assert view.status is QueryJobStatus.FAILED and view.fail_reason is QueryJobFailReason.ACCESS_LEVEL_LOWERED
    assert view.result is failed.result                       # 원인만 바꾸고 처리 실패 결과는 그대로 둔다
    again = board.status(job_id, _device(level=1))
    assert again.result is failed.result and again.fail_reason is QueryJobFailReason.ACCESS_LEVEL_LOWERED


def _identity(current, applied, device_id="dev-a"):
    """DeviceIdentity처럼 서버가 기록한 반영 등급(applied_level)도 가진 단말기."""
    return SimpleNamespace(device_id=device_id, access_level=current, applied_level=applied)


@pytest.mark.parametrize("applied, reason", [
    (2, QueryJobFailReason.ACCESS_LEVEL_LOWERED),   # 반영 대기: 등급을 1로 내렸는데 단말기는 아직 2로 동기화돼 있다
    (1, QueryJobFailReason.ERROR),                  # 반영을 마쳤다
    (None, QueryJobFailReason.ERROR),               # 동기화 전(단말기에 문서가 없다)
    (2.0, QueryJobFailReason.ERROR),                # 정수가 아닌 값은 등급으로 보지 않는다
])
def test_failed_job_of_device_with_pending_downgrade_is_level_lowered(boards, applied, reason):
    # ISS-147 ③: 질문하기 전에 이미 등급이 내려갔으면 작업의 검색 등급도 낮은 값이라 위 비교로는 모른다. 단말기가
    # 동기화를 마치기 전(반영 대기)이면 단말기에 상위 등급 문서가 남아 있으므로, 실패를 단말기에 넘기지 않게 원인을 바꾼다
    runner = GatedRunner(raise_exc=RuntimeError("ollama down"))
    board = boards(runner)
    job_id = board.submit(_identity(1, applied), "질문")
    runner.gate.set()
    view = _wait_finished(board, job_id, _identity(1, applied))
    assert view.status is QueryJobStatus.FAILED and view.fail_reason is reason


def test_pending_downgrade_is_judged_by_poll_time_record(boards):
    # 질문 도중 단말기가 하향 동기화를 마쳤으면(조회 때 반영 등급 = 현재 등급) 단말기에 상위 등급 문서가 없다.
    # 제출 때 신원이 아니라 조회한 단말기의 지금 기록으로 판단해 ERROR로 둔다(단말기가 같은 질문을 대신 답한다)
    runner = GatedRunner(raise_exc=RuntimeError("ollama down"))
    board = boards(runner)
    job_id = board.submit(_identity(1, 2), "질문")
    runner.gate.set()
    view = _wait_finished(board, job_id, _identity(1, 1))
    assert view.status is QueryJobStatus.FAILED and view.fail_reason is QueryJobFailReason.ERROR


def test_done_job_of_device_with_pending_downgrade_keeps_result(boards):
    # 서버가 현재 등급(1)으로 검색해 답한 결과는 반영 대기여도 그대로 준다(단말기가 직접 답하는 것이 아니다)
    runner = GatedRunner()
    board = boards(runner)
    job_id = board.submit(_identity(1, 2), "질문")
    runner.gate.set()
    view = _wait_finished(board, job_id, _identity(1, 2))
    assert view.status is QueryJobStatus.DONE and view.result is runner.result and view.fail_reason is None


@pytest.mark.parametrize("current", [2, 3])
def test_same_or_higher_level_sees_result(boards, current):
    runner = GatedRunner()
    board = boards(runner)
    job_id = board.submit(_device(level=2), "질문")
    _finish(board, job_id, runner)
    view = board.status(job_id, _device(level=current))
    assert view.status is QueryJobStatus.DONE and view.result is runner.result


def test_lowered_level_while_running_stops_job_and_discards_late_result(boards):
    runner = GatedRunner()
    board = boards(runner)
    job_id = board.submit(_device(level=3), "질문")
    assert runner.started.wait(WAIT_S)
    future = board._jobs[job_id].future
    lowered = board.status(job_id, _device(level=1))
    assert lowered.status is QueryJobStatus.FAILED and lowered.fail_reason is QueryJobFailReason.ACCESS_LEVEL_LOWERED
    assert runner.calls[0][3]() is True            # 실행 중인 작업에 중단을 요청했다
    runner.gate.set()
    future.result(timeout=WAIT_S)
    view = board.status(job_id, _device(level=3))
    assert view.status is QueryJobStatus.FAILED and view.result.answer is None


def test_job_without_search_level_is_not_blocked(boards):
    """검색 등급이 없는 작업(서비스라면 실패할 작업)은 등급 재확인으로 막지 않고 실행기 결과를 그대로 준다."""
    runner = GatedRunner()
    board = boards(runner)
    job_id = board.submit(_device(level=None), "질문")
    view = _finish(board, job_id, runner)
    assert view.status is QueryJobStatus.DONE and view.result is runner.result


@pytest.mark.parametrize("current", [True, False, 1.0])
def test_bool_or_float_level_never_counts_as_level(boards, current):
    runner = GatedRunner()
    board = boards(runner)
    job_id = board.submit(_device(level=1), "질문")
    _finish(board, job_id, runner)
    assert board.status(job_id, _device(level=current)).status is QueryJobStatus.FAILED


# ---------------------------------------------------------------- 작업 마감·단말기별 상한

def test_job_past_deadline_fails_and_late_result_is_discarded(boards, caplog):
    clock = FakeClock()
    runner = GatedRunner()
    board = boards(runner, clock=clock, job_timeout_s=60, result_ttl_s=600)
    job_id = board.submit(_device(), "질문")
    assert runner.started.wait(WAIT_S)
    future = board._jobs[job_id].future
    clock.now += 59.9
    assert board.status(job_id, A).status is QueryJobStatus.RUNNING
    clock.now += 0.1
    with caplog.at_level(logging.WARNING, logger="ondevice_rag.server.query.query_job_board"):
        view = board.status(job_id, A)
    assert view.status is QueryJobStatus.FAILED and view.result.status is QueryStatus.FAILED
    assert view.fail_reason is QueryJobFailReason.TIMEOUT
    assert any("60초" in r.getMessage() for r in caplog.records)
    assert runner.calls[0][3]() is True
    runner.gate.set()
    future.result(timeout=WAIT_S)
    assert board.status(job_id, A).result.answer is None      # 늦게 온 답변은 버렸다
    clock.now += 600                                           # 실패 결과도 10분 뒤 지운다
    assert board.status(job_id, A) is None


def test_queued_job_past_deadline_never_runs(boards):
    clock = FakeClock()
    runner = GatedRunner()
    board = boards(runner, clock=clock, workers=1, job_timeout_s=10)
    first = board.submit(_device(), "첫 질문")
    assert runner.started.wait(WAIT_S)
    second = board.submit(_device("dev-b"), "둘째 질문")
    clock.now += 10
    assert board.status(second, B).status is QueryJobStatus.FAILED
    runner.gate.set()
    board._jobs[first].future.result(timeout=WAIT_S)
    board._executor.shutdown(wait=True)
    assert [q for _, q, _, _ in runner.calls] == ["첫 질문"]


def test_resubmit_does_not_count_against_limit(boards):
    runner = GatedRunner()
    board = boards(runner, max_running_per_device=1)
    job_id = board.submit(_device(), "질문", "c-1")
    assert board.submit(_device(), "질문", "c-1") == job_id
    runner.gate.set()


def test_requester_without_device_id_is_an_error(boards):
    runner = GatedRunner()
    board = boards(runner)
    job_id = board.submit(_device(), "질문")
    with pytest.raises(ValueError):
        board.status(job_id, SimpleNamespace(access_level=2))
    runner.gate.set()


def _wait_calls(runner, n):
    assert _wait_until(lambda: len(runner.calls) >= n), f"실행기 호출 {n}번을 기다리지 못했습니다"


def test_new_question_cancels_same_devices_previous_job(boards, caplog):
    """단말기는 질문을 하나씩만 하므로, 새 질문이 오면 진행 중인 이전 작업은 버려진 것이다."""
    runner = GatedRunner()
    board = boards(runner)
    first = board.submit(_device(), "질문 1", "c-1")
    assert runner.started.wait(WAIT_S)
    other = board.submit(_device("dev-b"), "다른 단말기")
    assert board.submit(_device(), "질문 1", "c-1") == first          # 재제출은 취소하지 않는다
    assert board.status(first, A).status is QueryJobStatus.RUNNING
    with caplog.at_level(logging.INFO, logger="ondevice_rag.server.query.query_job_board"):
        second = board.submit(_device(), "질문 2", "c-2")
    assert any(first in r.getMessage() for r in caplog.records)
    assert board.status(first, A) is None
    assert runner.calls[0][3]() is True                               # 실행 중이던 이전 작업에 중단 요청
    assert board.status(second, A).status is QueryJobStatus.RUNNING
    assert board.status(other, B).status is QueryJobStatus.RUNNING    # 다른 단말기 작업은 그대로
    assert board._by_client == {("dev-a", "c-2"): second}
    runner.gate.set()


def test_new_question_keeps_finished_results(boards):
    runner = GatedRunner()
    board = boards(runner)
    first = board.submit(_device(), "질문 1")
    _finish(board, first, runner)
    board.submit(_device(), "질문 2")
    assert board.status(first, A).status is QueryJobStatus.DONE


def test_pool_limit_counts_jobs_still_executing_after_cancel(boards):
    """파이프라인이 취소를 보지 않으면, 취소한 작업도 끝날 때까지 그 단말기의 풀 자리를 차지한다."""
    runner = GatedRunner()
    board = boards(runner, max_running_per_device=2)
    first = board.submit(_device(), "질문 1")
    _wait_calls(runner, 1)
    first_future = board._jobs[first].future
    second = board.submit(_device(), "질문 2")       # 질문 1은 취소되지만 아직 실행 중
    _wait_calls(runner, 2)
    second_future = board._jobs[second].future
    assert board._in_pool == {"dev-a": 2}
    with pytest.raises(TooManyQueries):
        board.submit(_device(), "질문 3")
    assert board.status(second, A) is None                              # 거절된 제출도 이전 작업은 취소한다
    board.submit(_device("dev-b"), "다른 단말기")                        # 다른 단말기는 상관없다
    runner.gate.set()
    first_future.result(timeout=WAIT_S)
    second_future.result(timeout=WAIT_S)
    board.submit(_device(), "질문 4")                                   # 끝나면 자리가 빈다
    assert board._in_pool.get("dev-a") == 1


def test_queued_job_frees_pool_slot_when_cancelled_or_expired(boards):
    clock = FakeClock()
    runner = GatedRunner()
    board = boards(runner, clock=clock, workers=1, max_running_per_device=1, job_timeout_s=30)
    board.submit(_device("dev-b"), "막는 질문")
    _wait_calls(runner, 1)
    queued = board.submit(_device(), "질문 1")                # 풀에서 기다린다
    board.cancel(queued, A)
    queued2 = board.submit(_device(), "질문 2")               # 기다리던 작업은 바로 자리를 비운다
    clock.now += 30
    assert board.status(queued2, A).status is QueryJobStatus.FAILED   # 마감으로 대기열에서 빠졌다
    board.submit(_device(), "질문 3")
    assert board._in_pool == {"dev-b": 1, "dev-a": 1}
    runner.gate.set()


def test_pool_count_is_released_for_every_path(boards):
    """정상 종료·취소(실행 중·대기 중)·마감 모두 끝나면 풀 사용 수가 0이 된다(예외 경로는 아래 시험)."""
    clock = FakeClock()
    runner = GatedRunner(raise_exc=None)
    board = boards(runner, clock=clock, workers=2, max_running_per_device=5, job_timeout_s=30)
    a = board.submit(_device("d1"), "끝까지")
    b = board.submit(_device("d2"), "취소할 실행 중")
    _wait_calls(runner, 2)
    futures = [board._jobs[a].future, board._jobs[b].future]
    c = board.submit(_device("d3"), "취소할 대기 중")
    d = board.submit(_device("d4"), "마감될 대기 중")
    board.cancel(b, _device("d2"))
    board.cancel(c, _device("d3"))
    clock.now += 30
    board.active_count()
    runner.gate.set()
    for f in futures:
        f.result(timeout=WAIT_S)
    board._executor.shutdown(wait=True)
    assert board._in_pool == {}
    assert d is not None


def test_expired_queued_job_cancelled_later_is_counted_once(boards):
    """마감으로 대기열에서 빠진 작업을 단말기가 나중에 취소해도 풀 사용 수를 두 번 빼지 않는다."""
    clock = FakeClock()
    runner = GatedRunner()
    board = boards(runner, clock=clock, workers=1, max_running_per_device=5, job_timeout_s=30)
    board.submit(_device(), "막는 질문")                  # 같은 단말기의 작업이 풀을 차지하고 실행 중
    _wait_calls(runner, 1)
    expired = board.submit(_device(), "질문 1")           # 막는 질문은 취소되지만 실행은 계속된다
    assert board._in_pool == {"dev-a": 2}
    clock.now += 30
    assert board.status(expired, A).status is QueryJobStatus.FAILED
    assert board._in_pool == {"dev-a": 1}
    assert board.cancel(expired, A) is True               # 이미 취소된 future.cancel()도 True를 돌려준다
    assert board._in_pool == {"dev-a": 1}                 # 실행 중인 막는 질문 몫은 남아 있다
    runner.gate.set()


class _Abort(BaseException):
    """실행기가 올리는 BaseException(시험용)."""


@pytest.mark.parametrize("exc", [RuntimeError("ollama down"), _Abort()])
def test_pool_count_is_released_when_runner_raises(boards, exc):
    runner = GatedRunner(raise_exc=exc)
    board = boards(runner)
    job_id = board.submit(_device(), "질문")
    future = board._jobs[job_id].future
    runner.gate.set()
    if isinstance(exc, Exception):
        future.result(timeout=WAIT_S)                 # Exception은 _run 안에서 처리 실패 결과로 바뀐다
        assert board.status(job_id, A).status is QueryJobStatus.FAILED
    else:
        with pytest.raises(_Abort):
            future.result(timeout=WAIT_S)
        assert board.status(job_id, A).status is QueryJobStatus.RUNNING   # 마감(60초) 때 FAILED가 된다
    assert board._in_pool == {}


def test_shutdown_releases_queued_pool_slots(boards):
    runner = GatedRunner()
    board = boards(runner, workers=1)
    running = board.submit(_device("dev-b"), "실행 중")
    _wait_calls(runner, 1)
    board.submit(_device(), "기다리는 질문")
    future = board._jobs[running].future
    board.shutdown(wait=False)
    assert board._in_pool == {"dev-b": 1}             # 기다리던 작업 몫은 바로 빠진다
    runner.gate.set()
    future.result(timeout=WAIT_S)
    assert board._in_pool == {}


def test_lowered_level_frees_queued_pool_slot(boards):
    runner = GatedRunner()
    board = boards(runner, workers=1, max_running_per_device=1)
    board.submit(_device("dev-b"), "막는 질문")
    _wait_calls(runner, 1)
    queued = board.submit(_device(level=3), "질문 1")
    assert board.status(queued, _device(level=1)).status is QueryJobStatus.FAILED
    assert board._in_pool == {"dev-b": 1}             # 기다리던 작업은 등급 하락 때 바로 대기열에서 빠진다
    board.submit(_device(level=1), "질문 2")
    runner.gate.set()
