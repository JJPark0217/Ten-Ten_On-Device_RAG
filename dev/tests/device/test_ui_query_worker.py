"""질의 워커 QueryWorker 시험(ui_routes, I-24~I-26, 2.2절 질의 워커 1개).

가짜 코디네이터는 실제 QueryProgress를 쓰고, ask()가 gate(Event)에서 기다리게 해 처리 중 상태를 만든다.
스레드는 thread_factory로 받아 시험이 끝날 때 join한다.
"""
from __future__ import annotations

import threading

import pytest

from ondevice_rag.device.models import DeviceNotActive, DeviceStatusView, EmptyLocalIndex, ServerApiError
from ondevice_rag.device.query.device_query_coordinator import QueryCancelled
from ondevice_rag.device.query.query_progress import QueryProgress
from ondevice_rag.device.ui.ui_routes import JobError, JobState, QueryBusy, QueryHeld, QueryWorker
from ondevice_rag.ragcore.domain.enums import (
    DeviceStatus,
    FinalProcessingMode,
    OperatingMode,
    ProcessedBy,
    QueryStatus,
)
from ondevice_rag.ragcore.domain.objects import QueryResult

RESULT = QueryResult(query_id="q1", status=QueryStatus.ANSWERED, processing_mode=FinalProcessingMode.NORMAL,
                     processed_by=ProcessedBy.SERVER, operating_mode=OperatingMode.INTERNAL, db_version=57,
                     answer="답 [1]")
VIEW = DeviceStatusView(operating_mode=OperatingMode.INTERNAL, resource_level=None, access_level=2, db_version=57,
                        synced_at=None, db_stale=False, stale_warning_days=7, offline_locked=False,
                        device_status=DeviceStatus.ACTIVE, reachable=True)


class FakeCoordinator:
    def __init__(self, outcome: object = RESULT) -> None:
        self.progress = QueryProgress()
        self.outcome = outcome
        self.asked: list[str] = []
        self.cancels = 0
        self.gate = threading.Event()
        self.gate.set()
        self.entered = threading.Event()
        self._cancel = threading.Event()

    def ask(self, question: str) -> QueryResult:
        self.asked.append(question)
        self._cancel.clear()               # 실제 ask()처럼 시작할 때 취소 플래그를 지운다
        self.progress.reset()
        self.progress.set_stage("generate")
        self.entered.set()
        assert self.gate.wait(5)
        if self._cancel.is_set():
            raise QueryCancelled()
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome

    def cancel(self) -> None:
        self.cancels += 1
        self._cancel.set()


class Threads:
    """thread_factory. 만든 스레드를 기억했다가 join한다. defer=True면 start()를 미뤘다가 release()에서 시작한다."""

    def __init__(self, defer: bool = False) -> None:
        self.defer = defer
        self.made: list[threading.Thread] = []
        self.deferred: list[threading.Thread] = []

    def __call__(self, **kwargs):
        thread = threading.Thread(**kwargs)
        self.made.append(thread)
        if not self.defer:
            return thread
        threads = self

        class Deferred:
            def start(self_inner) -> None:
                threads.deferred.append(thread)

        return Deferred()

    def release(self) -> None:
        for thread in self.deferred:
            thread.start()
        self.deferred.clear()

    def join(self) -> None:
        for thread in self.made:
            if thread.is_alive() or thread.ident is not None:
                thread.join(5)
                assert not thread.is_alive()


@pytest.fixture
def threads():
    t = Threads()
    yield t
    t.join()


def finished(worker: QueryWorker, job_id: str, threads: Threads):
    threads.join()
    view = worker.view(job_id)
    assert view is not None and view.state is not JobState.RUNNING
    return view


def test_submit_runs_question_and_keeps_result(threads):
    coord = FakeCoordinator()
    worker = QueryWorker(coord, snapshot=lambda: VIEW, thread_factory=threads)
    job_id = worker.submit("비상 정지 절차는?")
    assert len(job_id) == 32
    view = finished(worker, job_id, threads)
    assert view.state is JobState.DONE
    assert view.result is RESULT
    assert view.status_at_answer is VIEW      # 답한 직후의 상태 묶음
    assert view.progress is None              # 끝난 질문에는 진행 단계가 없다
    assert view.question == "비상 정지 절차는?"
    assert coord.asked == ["비상 정지 절차는?"]
    assert threads.made[0].name == "query-worker" and threads.made[0].daemon


def test_running_job_shows_progress_and_blocks_next_question(threads):
    coord = FakeCoordinator()
    coord.gate.clear()
    worker = QueryWorker(coord, thread_factory=threads)
    job_id = worker.submit("질문")
    assert coord.entered.wait(5)
    view = worker.view(job_id)
    assert view.state is JobState.RUNNING
    assert view.progress.stage == "generate" and view.progress.label == "답변 생성 중"
    assert worker.busy
    with pytest.raises(QueryBusy):
        worker.submit("다음 질문")
    coord.gate.set()
    finished(worker, job_id, threads)
    assert not worker.busy
    second = worker.submit("다음 질문")   # 끝난 뒤에는 받는다
    assert finished(worker, second, threads).state is JobState.DONE


@pytest.mark.parametrize("error, code, status", [
    (DeviceNotActive(DeviceStatus.PENDING), JobError.DEVICE_NOT_ACTIVE, DeviceStatus.PENDING),
    (DeviceNotActive(DeviceStatus.SUSPENDED), JobError.DEVICE_NOT_ACTIVE, DeviceStatus.SUSPENDED),
    (EmptyLocalIndex(), JobError.EMPTY_LOCAL_INDEX, None),
    (ServerApiError(401, None, "토큰이 맞지 않습니다"), JobError.SERVER_ERROR, None),   # 429·5xx는 coordinator가 넘긴다
    (RuntimeError("예상 못 한 오류"), JobError.INTERNAL, None),
])
def test_errors_become_job_errors(threads, error, code, status):
    worker = QueryWorker(FakeCoordinator(error), snapshot=lambda: VIEW, thread_factory=threads)
    view = finished(worker, worker.submit("질문"), threads)
    assert view.state is JobState.ERROR
    assert view.error is code
    assert view.device_status is status
    assert view.result is None
    # '문서 없음'은 안내 문구를 고르려고(동기화했는지·고정했는지) 끝난 직후 상태를 남긴다
    assert view.status_at_answer is (VIEW if code is JobError.EMPTY_LOCAL_INDEX else None)
    assert not worker.busy


def test_unexpected_error_is_logged(threads, caplog):
    worker = QueryWorker(FakeCoordinator(RuntimeError("터짐")), thread_factory=threads)
    finished(worker, worker.submit("질문"), threads)
    assert any("질문을 처리하지 못했습니다" in r.message and r.exc_info for r in caplog.records)


def test_cancel_running_job(threads):
    coord = FakeCoordinator()
    coord.gate.clear()
    worker = QueryWorker(coord, thread_factory=threads)
    job_id = worker.submit("질문")
    assert coord.entered.wait(5)
    assert worker.view(job_id).cancel_requested is False
    assert coord.cancels == 0                  # 취소 요청이 없으면 읽기만 해서는 부르지 않는다
    try:
        view = worker.cancel(job_id)
        assert view.cancel_requested and view.state is JobState.RUNNING
        assert coord.cancels >= 1
    finally:
        coord.gate.set()
    assert finished(worker, job_id, threads).state is JobState.CANCELLED


def test_cancel_lost_inside_ask_is_reapplied_on_next_read(threads):
    # 워커가 기록을 본 뒤 ask()가 취소 플래그를 지우기 전에 누른 취소: ask()가 지워 버려도, 화면이 다음에 읽을 때 다시 건다
    class ClearsLate(FakeCoordinator):
        def __init__(self) -> None:
            super().__init__()
            self.before_clear = threading.Event()
            self.may_clear = threading.Event()

        def ask(self, question: str) -> QueryResult:
            self.before_clear.set()
            assert self.may_clear.wait(5)
            return super().ask(question)        # 여기서 플래그를 지운다

    coord = ClearsLate()
    coord.gate.clear()
    worker = QueryWorker(coord, thread_factory=threads)
    job_id = worker.submit("질문")
    try:
        assert coord.before_clear.wait(5)
        worker._coordinator.cancel()            # 이 순간의 취소는 곧 지워진다
        with worker._lock:
            worker._jobs[job_id].cancel_requested = True
        coord.may_clear.set()
        assert coord.entered.wait(5)            # ask()가 플래그를 지웠다
        assert not coord._cancel.is_set()
        assert worker.view(job_id).state is JobState.RUNNING   # 다시 건다
        assert coord._cancel.is_set()
    finally:
        coord.may_clear.set()
        coord.gate.set()
    assert finished(worker, job_id, threads).state is JobState.CANCELLED


def test_cancel_before_thread_runs_skips_ask():
    # ask()는 시작할 때 취소 플래그를 지우므로, 스레드가 돌기 전에 누른 취소는 워커가 기록을 보고 처리한다
    threads = Threads(defer=True)
    coord = FakeCoordinator()
    worker = QueryWorker(coord, thread_factory=threads)
    job_id = worker.submit("질문")
    assert worker.cancel(job_id).cancel_requested
    threads.release()
    threads.join()
    assert worker.view(job_id).state is JobState.CANCELLED
    assert coord.asked == []


def test_cancel_finished_or_unknown_job(threads):
    coord = FakeCoordinator()
    worker = QueryWorker(coord, thread_factory=threads)
    job_id = worker.submit("질문")
    finished(worker, job_id, threads)
    view = worker.cancel(job_id)
    assert view.state is JobState.DONE and not view.cancel_requested
    assert coord.cancels == 0                  # 끝난 질문의 취소는 다음 질문에 남지 않게 부르지 않는다
    assert worker.cancel("없는-id") is None
    assert worker.view("없는-id") is None


def test_submit_clears_previous_progress_before_thread_starts():
    # 앞 질문의 전환 안내가 새 말풍선에 잠깐이라도 보이지 않게, 스레드를 띄우기 전에 지운다
    threads = Threads(defer=True)
    coord = FakeCoordinator()
    coord.progress.set_stage("generate")
    coord.progress.notify("서버 연결이 끊겨 단말기에서 답변합니다")
    worker = QueryWorker(coord, thread_factory=threads)
    view = worker.view(worker.submit("질문"))
    assert view.progress.stage is None and view.progress.notice is None
    threads.release()
    threads.join()


def test_old_jobs_are_forgotten(threads):
    worker = QueryWorker(FakeCoordinator(), keep_jobs=2, thread_factory=threads)
    ids = []
    for n in range(3):
        ids.append(worker.submit(f"질문 {n}"))
        finished(worker, ids[-1], threads)
    assert worker.view(ids[0]) is None
    assert worker.view(ids[1]) is not None and worker.view(ids[2]) is not None


def test_thread_start_failure_frees_worker():
    def broken(**kwargs):
        class NoStart:
            def start(self) -> None:
                raise RuntimeError("can't start new thread")
        return NoStart()

    worker = QueryWorker(FakeCoordinator(), thread_factory=broken)
    with pytest.raises(RuntimeError):
        worker.submit("질문")
    assert not worker.busy
    (job_id,) = list(worker._jobs)
    view = worker.view(job_id)
    assert view.state is JobState.ERROR and view.error is JobError.INTERNAL


def test_snapshot_failure_keeps_result(threads, caplog):
    def broken():
        raise OSError("디스크")

    worker = QueryWorker(FakeCoordinator(), snapshot=broken, thread_factory=threads)
    view = finished(worker, worker.submit("질문"), threads)
    assert view.state is JobState.DONE and view.result is RESULT
    assert view.status_at_answer is None
    assert any("상태 묶음을 읽지 못했습니다" in r.message for r in caplog.records)


def test_base_exception_still_frees_worker():
    class Stop(BaseException):
        pass

    threads = Threads(defer=True)
    worker = QueryWorker(FakeCoordinator(Stop()), thread_factory=threads)
    job_id = worker.submit("질문")
    (thread,) = threads.made
    with pytest.raises(Stop):
        thread._target(*thread._args)          # 워커 스레드 본문을 이 스레드에서 돌린다
    view = worker.view(job_id)
    assert view.state is JobState.ERROR and view.error is JobError.INTERNAL
    assert not worker.busy


# ---------------------------------------------------------------- hold_idle (ISS-137: 오프라인 모드 고정을 바꾸는 동안)

def test_hold_idle_blocks_new_questions_until_released(threads):
    worker = QueryWorker(FakeCoordinator(), thread_factory=threads)
    with worker.hold_idle() as idle:
        assert idle is True
        with pytest.raises(QueryHeld):
            worker.submit("고정을 바꾸는 중에 들어온 질문")
        assert not worker.busy                 # 막는 동안에도 처리 중인 질문은 없다
    job_id = worker.submit("질문")              # 풀리면 받는다
    assert finished(worker, job_id, threads).state is JobState.DONE


def test_hold_idle_refuses_while_question_running(threads):
    coord = FakeCoordinator()
    coord.gate.clear()
    worker = QueryWorker(coord, thread_factory=threads)
    job_id = worker.submit("질문")
    assert coord.entered.wait(5)
    with worker.hold_idle() as idle:
        assert idle is False                   # 처리 중이면 고정을 바꾸지 않는다
    coord.gate.set()
    finished(worker, job_id, threads)
    with worker.hold_idle() as idle:           # 처리가 끝나면 다시 된다
        assert idle is True


def test_hold_idle_is_released_on_error(threads):
    worker = QueryWorker(FakeCoordinator(), thread_factory=threads)
    with pytest.raises(RuntimeError):
        with worker.hold_idle() as idle:
            assert idle
            raise RuntimeError("고정 값을 쓰다 실패")
    job_id = worker.submit("질문")              # 예외로 빠져나가도 접수를 다시 받는다
    assert finished(worker, job_id, threads).state is JobState.DONE


def test_nested_hold_idle_is_not_idle(threads):
    worker = QueryWorker(FakeCoordinator(), thread_factory=threads)
    with worker.hold_idle() as outer:
        with worker.hold_idle() as inner:
            assert (outer, inner) == (True, False)
        with pytest.raises(QueryHeld):         # 안쪽이 끝나도 바깥이 잡고 있는 동안은 막는다
            worker.submit("질문")


def test_query_held_is_a_query_busy():
    assert issubclass(QueryHeld, QueryBusy)    # 예전 except QueryBusy도 잡는다


@pytest.mark.parametrize("keep", [0, -1, 1.5, True, "8"])
def test_keep_jobs_must_be_positive_int(keep):
    with pytest.raises(ValueError):
        QueryWorker(FakeCoordinator(), keep_jobs=keep)
