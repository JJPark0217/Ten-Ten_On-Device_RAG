"""PostVerificationWorker 시험 (P-04·P-05·P-11).

실제 SQLite 파일(server/storage/schema.sql)과 실제 AnswerAgreementJudge(embedder 없음)를 쓰고,
서버 공통 코어(answer_with_level)만 가짜로 바꾼다.
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timezone

import pytest

from ondevice_rag.ragcore.database import connect_database
from ondevice_rag.ragcore.domain.enums import (
    AnswerCheckMethod,
    FinalProcessingMode,
    OperatingMode,
    ProcessedBy,
    QueryStatus,
    Verdict,
)
from ondevice_rag.ragcore.domain.objects import AnswerCheck, QueryResult, SourceRef
from ondevice_rag.ragcore.verification.answer_agreement_judge import AnswerAgreementJudge
from ondevice_rag.server.storage.database_initializer import initialize_database
from ondevice_rag.server.storage.offline_record_repository import OfflineRecordRepository
from ondevice_rag.server.storage.post_verification_repository import PostVerificationRepository
from ondevice_rag.server.verification.post_verification_worker import PostVerificationWorker, decide_verdict

DID = "dev-1"
STEPS = "1. 밸브를 차단한다.\n2. 압력을 확인한다."
REVERSED = "1. 압력을 확인한다.\n2. 밸브를 차단한다."
SRC = SourceRef(no=1, doc_name="매뉴얼", version="1", page=3, section="2.1", chunk_id="c1")
NOW = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)


def _result(status=QueryStatus.ANSWERED, answer: str | None = STEPS, mode=FinalProcessingMode.NORMAL,
            check: AnswerCheck | None = None) -> QueryResult:
    return QueryResult(
        query_id="q", status=status, processing_mode=mode, processed_by=ProcessedBy.SERVER,
        operating_mode=OperatingMode.INTERNAL, db_version=1,
        answer=answer if status == QueryStatus.ANSWERED else None,
        sources=(SRC,) if status == QueryStatus.ANSWERED else (), answer_check=check,
    )


class FakeCore:
    """answer_with_level 가짜. 호출 인자를 남기고 정해 둔 결과(또는 예외)를 차례로 돌려준다."""

    def __init__(self, *results):
        self.results = list(results)
        self.calls: list[tuple[str, int]] = []

    def __call__(self, question: str, level: int) -> QueryResult:
        self.calls.append((question, level))
        item = self.results.pop(0) if len(self.results) > 1 else self.results[0]
        if isinstance(item, Exception):
            raise item
        return item


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "server.db"
    initialize_database(path)
    return path


@pytest.fixture
def connect(db_path):
    return lambda: connect_database(db_path)


def _device(connect, level: int | None = 3, device_id: str = DID) -> None:
    c = connect()
    c.execute("INSERT INTO devices(device_id, status, access_level, reg_secret_hash, registered_at) "
              "VALUES (?, 'ACTIVE', ?, 'h', 't')", (device_id, level))
    c.commit()
    c.close()


def _record(connect, record_id: str, answer: str | None = STEPS, level: int = 3, received: str = "t1",
            device_id: str = DID, question: str = "질문") -> None:
    c = connect()
    c.execute(
        """INSERT INTO offline_records(record_id, device_id, asked_at, question, processing_mode, answer_text,
               evidence_json, db_version, access_level_at_query, received_at, verify_status)
           VALUES (?, ?, 't', ?, 'NORMAL', ?, '[]', 1, ?, ?, 'QUEUED')""",
        (record_id, device_id, question, answer, level, received),
    )
    c.commit()
    c.close()


def _status(connect, record_id: str) -> str:
    c = connect()
    try:
        return OfflineRecordRepository(c).get(record_id).verify_status
    finally:
        c.close()


def _saved(connect, record_id: str):
    c = connect()
    try:
        return PostVerificationRepository(c).get(record_id)
    finally:
        c.close()


def _worker(connect, core, **kw) -> PostVerificationWorker:
    kw.setdefault("now", lambda: NOW)
    return PostVerificationWorker(connect, core, AnswerAgreementJudge(), **kw)


# ---- decide_verdict(P-05) ----
@pytest.mark.parametrize(
    ("offline", "server", "expected"),
    [
        (STEPS, _result(answer=STEPS), Verdict.MATCH),
        (STEPS, _result(answer=REVERSED), Verdict.MISMATCH),
        (None, _result(), Verdict.NEW_ANSWER),
        (None, _result(QueryStatus.ABSTAINED), Verdict.BOTH_ABSTAINED),
        (STEPS, _result(QueryStatus.ABSTAINED), Verdict.SERVER_UNCONFIRMED),
    ],
)
def test_decide_verdict_five_kinds(offline, server, expected):
    assert decide_verdict(offline, server, AnswerAgreementJudge()) is expected


def test_decide_verdict_rejects_failed():
    with pytest.raises(ValueError):
        decide_verdict(STEPS, _result(QueryStatus.FAILED), AnswerAgreementJudge())


def test_decide_verdict_calls_judge_only_when_both_answered():
    class Spy:
        calls = 0

        def agrees(self, left, right):
            Spy.calls += 1
            assert (left.text, left.model_id, right.text, right.model_id) == ("a", "offline", "b", "server")
            return True

    assert decide_verdict(None, _result(), Spy()) is Verdict.NEW_ANSWER
    assert decide_verdict("a", _result(QueryStatus.ABSTAINED), Spy()) is Verdict.SERVER_UNCONFIRMED
    assert Spy.calls == 0
    assert decide_verdict("a", _result(answer="b"), Spy()) is Verdict.MATCH
    assert Spy.calls == 1


# ---- verify_next(P-04) ----
def test_empty_queue_returns_false(connect):
    core = FakeCore(_result())
    assert _worker(connect, core).verify_next() is False
    assert core.calls == []


def test_match_saved_with_done_and_min_level(connect):
    _device(connect, level=1)
    _record(connect, "r1", level=3)
    check = AnswerCheck(method=AnswerCheckMethod.ENSEMBLE, passed=True, agreeing=2, total=3, timed_out=1)
    core = FakeCore(_result(check=check))
    assert _worker(connect, core).verify_next() is True
    assert core.calls == [("질문", 1)]                   # min(질문 때 3, 현재 1)
    assert _status(connect, "r1") == "DONE"
    row = _saved(connect, "r1")
    assert row.verdict is Verdict.MATCH
    assert row.server_answer == STEPS and row.server_sources == (SRC,)
    assert row.server_processing_mode == "NORMAL"
    assert row.ensemble == {"method": "ENSEMBLE", "passed": True, "agreeing": 2, "total": 3, "timed_out": 1}
    assert row.verified_at == NOW.isoformat()


def test_level_uses_query_level_when_lower(connect):
    _device(connect, level=3)
    _record(connect, "r1", level=2)
    core = FakeCore(_result())
    _worker(connect, core).verify_next()
    assert core.calls == [("질문", 2)]


def test_null_current_level_falls_back_to_query_level(connect, caplog):
    _device(connect, level=None)
    _record(connect, "r1", level=2)
    core = FakeCore(_result())
    _worker(connect, core).verify_next()
    assert core.calls == [("질문", 2)]
    assert "질문 때 등급" in caplog.text


def test_abstained_server_saves_without_answer(connect):
    _device(connect)
    _record(connect, "r1")
    _worker(connect, FakeCore(_result(QueryStatus.ABSTAINED, mode=FinalProcessingMode.ABSTAIN))).verify_next()
    row = _saved(connect, "r1")
    assert row.verdict is Verdict.SERVER_UNCONFIRMED
    assert row.server_answer is None and row.server_sources == () and row.ensemble is None
    assert row.server_processing_mode == "ABSTAIN"


def test_oldest_first(connect):
    _device(connect)
    _record(connect, "late", received="t2")
    _record(connect, "early", received="t1")
    w = _worker(connect, FakeCore(_result()))
    w.verify_next()
    assert _status(connect, "early") == "DONE" and _status(connect, "late") == "QUEUED"


@pytest.mark.parametrize(
    "server",
    [_result(QueryStatus.FAILED), _result(QueryStatus.ABSTAINED, mode=FinalProcessingMode.ERROR),
     _result(mode=FinalProcessingMode.ERROR)],
)
def test_server_failure_requeues(connect, server):
    _device(connect)
    _record(connect, "r1")
    assert _worker(connect, FakeCore(server)).verify_next() is True
    assert _status(connect, "r1") == "QUEUED"
    assert _saved(connect, "r1") is None


def test_unexpected_exception_marks_failed(connect, caplog):
    _device(connect)
    _record(connect, "r1")
    _record(connect, "r2", received="t2")
    w = _worker(connect, FakeCore(ValueError("빈 질문"), _result()))
    assert w.verify_next() is True
    assert _status(connect, "r1") == "FAILED" and _saved(connect, "r1") is None
    assert "FAILED" in caplog.text
    assert w.verify_next() is True                       # FAILED는 다시 잡지 않고 다음 건으로
    assert _status(connect, "r2") == "DONE"
    assert w.verify_next() is False


def test_save_error_rolls_back_and_marks_failed(connect):
    _device(connect)
    _record(connect, "r1")
    c = connect()
    c.execute("INSERT INTO post_verifications(record_id, verdict, verified_at) VALUES ('r1', 'MATCH', 't')")
    c.commit()
    c.close()
    _worker(connect, FakeCore(_result())).verify_next()
    assert _status(connect, "r1") == "FAILED"


def test_connection_closed_each_time(db_path):
    opened = []

    def connect():
        c = connect_database(db_path)
        opened.append(c)
        return c

    _device(connect)
    _record(connect, "r1")
    w = _worker(connect, FakeCore(_result()))
    w.verify_next()
    w.verify_next()
    for c in opened:
        with pytest.raises(Exception):
            c.execute("SELECT 1")


# ---- 백오프 ----
def test_backoff_doubles_caps_and_resets(connect, caplog):
    from ondevice_rag.server.verification.post_verification_worker import _Outcome

    w = _worker(connect, FakeCore(_result()), failure_backoff_s=1, max_backoff_s=5, idle_wait_s=7)
    assert [w._wait_after(_Outcome.RETRY) for _ in range(5)] == [1, 2, 4, 5, 5]
    assert caplog.text.count("서버 처리 실패") == 1        # 연속 실패의 처음 한 번만
    assert w._wait_after(_Outcome.FAILED) == 0           # 예외 건은 백오프를 건드리지 않는다
    assert w._wait_after(_Outcome.RETRY) == 5
    assert w._wait_after(_Outcome.DONE) == 0
    assert w._wait_after(_Outcome.RETRY) == 1            # 성공 뒤 초기화
    assert caplog.text.count("서버 처리 실패") == 2
    assert w._wait_after(_Outcome.EMPTY) == 7


def test_invalid_waits_rejected(connect):
    with pytest.raises(ValueError):
        _worker(connect, FakeCore(_result()), idle_wait_s=-1)
    with pytest.raises(ValueError):
        _worker(connect, FakeCore(_result()), failure_backoff_s=10, max_backoff_s=5)


# ---- 스레드(P-11) ----
def _wait_until(cond, timeout=5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


def test_thread_processes_queue_and_notify_wakes(connect):
    _device(connect)
    _record(connect, "r1")
    w = _worker(connect, FakeCore(_result()), idle_wait_s=30)
    w.start()
    w.start()                                            # 두 번 불러도 하나
    try:
        assert _wait_until(lambda: _status(connect, "r1") == "DONE")
        time.sleep(0.05)                                 # 빈 대기열이라 idle_wait_s(30초) 대기에 들어간다
        _record(connect, "r2", received="t2")
        w.notify()
        assert _wait_until(lambda: _status(connect, "r2") == "DONE", timeout=3)
    finally:
        started = time.monotonic()
        w.stop()
    assert time.monotonic() - started < 2               # 긴 대기 중에도 stop으로 바로 멈춘다
    assert not w.is_alive()


def test_busy_waits_then_processes(connect):
    _device(connect)
    _record(connect, "r1")
    busy = threading.Event()
    busy.set()
    checks = []

    def is_busy():
        checks.append(1)
        return busy.is_set()

    core = FakeCore(_result())
    w = _worker(connect, core, is_busy=is_busy, busy_wait_s=0.02)
    w.start()
    try:
        assert _wait_until(lambda: len(checks) >= 3)
        assert core.calls == [] and _status(connect, "r1") == "QUEUED"
        busy.clear()
        assert _wait_until(lambda: _status(connect, "r1") == "DONE")
    finally:
        w.stop()


def test_stop_while_busy(connect):
    w = _worker(connect, FakeCore(_result()), is_busy=lambda: True, busy_wait_s=30)
    w.start()
    time.sleep(0.05)
    started = time.monotonic()
    w.stop()
    assert time.monotonic() - started < 2 and not w.is_alive()


def test_thread_backs_off_on_server_failure_and_recovers(connect):
    _device(connect)
    _record(connect, "r1")
    core = FakeCore(_result(QueryStatus.FAILED), _result(QueryStatus.FAILED), _result())
    w = _worker(connect, core, failure_backoff_s=0.05, max_backoff_s=0.2)
    w.start()
    try:
        assert _wait_until(lambda: _status(connect, "r1") == "DONE")
    finally:
        w.stop()
    assert len(core.calls) == 3
    assert w._backoff_s == 0.05                          # 성공 뒤 초기화


def test_stop_during_backoff(connect):
    _device(connect)
    _record(connect, "r1")
    core = FakeCore(_result(QueryStatus.FAILED))
    w = _worker(connect, core, failure_backoff_s=30, max_backoff_s=60)
    w.start()
    assert _wait_until(lambda: len(core.calls) == 1)
    time.sleep(0.05)
    started = time.monotonic()
    w.stop()
    assert time.monotonic() - started < 2 and not w.is_alive()
    assert len(core.calls) == 1 and _status(connect, "r1") == "QUEUED"


def test_restart_after_stop(connect):
    _device(connect)
    w = _worker(connect, FakeCore(_result()), idle_wait_s=30)
    w.start()
    w.stop()
    _record(connect, "r1")
    w.start()
    try:
        assert _wait_until(lambda: _status(connect, "r1") == "DONE")
    finally:
        w.stop()


# ---- 변이 시험 보강 ----
def test_abstained_server_never_stores_answer_or_sources(connect):
    """서버가 보류인데 answer·sources가 채워져 와도 저장하지 않는다(보류의 근거 조각을 단말기로 보내지 않게)."""
    import dataclasses
    _device(connect)
    _record(connect, "r1")
    odd = dataclasses.replace(_result(QueryStatus.ABSTAINED), answer="누출 답변", sources=(SRC,))
    assert _worker(connect, FakeCore(odd)).verify_next()
    saved = _saved(connect, "r1")
    assert saved.server_answer is None and saved.server_sources == ()


def test_is_busy_exception_counts_as_busy(connect):
    _device(connect)
    _record(connect, "r1")
    checks = []

    def boom():
        checks.append(1)
        raise RuntimeError("풀 상태를 읽지 못함")

    core = FakeCore(_result())
    w = _worker(connect, core, is_busy=boom, busy_wait_s=0.02)
    w.start()
    try:
        assert _wait_until(lambda: len(checks) >= 3)
        assert core.calls == [] and _status(connect, "r1") == "QUEUED"
    finally:
        w.stop()


def test_idle_worker_does_not_spin_after_notify(connect):
    """notify로 깬 뒤 대기열이 비면 다시 idle_wait_s만큼 쉰다(깨움 표시를 지우지 않으면 쉬지 않고 돈다)."""
    calls = []
    w = _worker(connect, FakeCore(_result()), idle_wait_s=30)
    original = w._process_next

    def counted():
        calls.append(1)
        return original()

    w._process_next = counted
    w.start()
    try:
        assert _wait_until(lambda: len(calls) >= 1)
        w.notify()
        time.sleep(0.3)
        assert len(calls) <= 3
    finally:
        w.stop()


def test_create_app_worker_is_busy_follows_pool_count(tmp_path, monkeypatch):
    from ondevice_rag.server import main as server_main
    from ondevice_rag.server.query.query_job_board import QueryJobBoard

    captured = {}

    class Spy:
        def __init__(self, db_connect, answer_with_level, judge, **kwargs):
            captured.update(kwargs)

        def start(self): ...
        def stop(self, timeout=None): ...
        def notify(self): ...

    monkeypatch.setattr(server_main, "PostVerificationWorker", Spy)
    counts = iter([0, 1])
    monkeypatch.setattr(QueryJobBoard, "pool_count", lambda self: next(counts))
    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "config.yaml").write_text("paths:\n  data_root: var/\nserver:\n  cookie_secure: false\n", encoding="utf-8")

    class Pipeline:
        def run(self, question, scope, resource, **kwargs): ...

    server_main.create_app(config_dir=cfg, database_path=tmp_path / "var" / "db" / "s.sqlite3",
                           data_root=tmp_path / "var", query_pipeline=Pipeline(),
                           post_verification_judge=AnswerAgreementJudge())
    is_busy = captured["is_busy"]
    assert is_busy() is False and is_busy() is True     # 풀 사용 0 → 한가함, 1 → 바쁨


# ---- 한 건이 늘 실패해도 뒤 건이 막히지 않는다(독이 든 건) ----
class QuestionCore:
    """질문 문구별로 결과를 정하는 가짜. 정해 두지 않은 질문은 정상 답변. 호출 질문을 남긴다."""

    def __init__(self, **by_question):
        self.by_question = by_question
        self.calls: list[str] = []

    def __call__(self, question: str, level: int) -> QueryResult:
        self.calls.append(question)
        item = self.by_question.get(question)
        if isinstance(item, Exception):
            raise item
        return item if item is not None else _result()


def _poison_queue(connect, count: int = 3) -> QuestionCore:
    """r1(질문 'bad')은 늘 ERROR, 나머지 r2.. 는 정상."""
    _device(connect)
    _record(connect, "r1", question="bad", received="t1")
    for i in range(2, count + 2):
        _record(connect, f"r{i}", received=f"t{i}")
    return QuestionCore(bad=_result(QueryStatus.FAILED, mode=FinalProcessingMode.ERROR))


def test_poison_first_record_does_not_block_next(connect):
    core = _poison_queue(connect)
    w = _worker(connect, core)
    assert w.verify_next() is True
    assert _status(connect, "r2") == "DONE" and _status(connect, "r1") == "QUEUED" and _status(connect, "r3") == "QUEUED"
    assert w._suspicion == {"r1": 1}
    assert core.calls == ["bad", "질문"]          # 한 호출에서 두 건까지만 시도


def test_poison_success_resets_backoff_and_returns_done(connect):
    from ondevice_rag.server.verification.post_verification_worker import _Outcome

    w = _worker(connect, _poison_queue(connect), failure_backoff_s=1, max_backoff_s=8)
    w._wait_after(_Outcome.RETRY)
    w._wait_after(_Outcome.RETRY)                  # 백오프 4초까지 올라간 상태
    assert w._process_next() is _Outcome.DONE
    assert w._wait_after(_Outcome.DONE) == 0 and w._backoff_s == 1


def test_poison_failed_after_third_suspicion(connect, caplog):
    w = _worker(connect, _poison_queue(connect, count=4))
    for done in ("r2", "r3"):
        assert w.verify_next() is True
        assert _status(connect, done) == "DONE" and _status(connect, "r1") == "QUEUED"
    assert w._suspicion == {"r1": 2}
    assert w.verify_next() is True                 # 세 번째 의심
    assert _status(connect, "r4") == "DONE" and _status(connect, "r1") == "FAILED"
    assert w._suspicion == {} and "r1" in caplog.text and "FAILED" in caplog.text
    assert _saved(connect, "r1") is None
    assert w.verify_next() is True and _status(connect, "r5") == "DONE"   # FAILED는 다시 잡지 않는다
    assert w.verify_next() is False


def test_poison_limit_is_configurable(connect):
    w = _worker(connect, _poison_queue(connect), poison_limit=1)
    w.verify_next()
    assert _status(connect, "r1") == "FAILED" and w._suspicion == {}
    with pytest.raises(ValueError):
        _worker(connect, QuestionCore(), poison_limit=0)
    with pytest.raises(ValueError):
        _worker(connect, QuestionCore(), poison_limit=True)


def test_single_failing_record_backs_off_without_suspicion(connect):
    from ondevice_rag.server.verification.post_verification_worker import _Outcome

    _device(connect)
    _record(connect, "r1", question="bad")
    core = QuestionCore(bad=_result(QueryStatus.FAILED))
    w = _worker(connect, core)
    assert w._process_next() is _Outcome.RETRY
    assert _status(connect, "r1") == "QUEUED" and w._suspicion == {}
    assert core.calls == ["bad"]                   # 다음 건이 없으므로 더 시도하지 않는다


def test_probe_limit_failures_are_infrastructure_failure(connect):
    from ondevice_rag.server.verification.post_verification_worker import _Outcome

    _device(connect)
    for i, q in enumerate(("bad", "bad2", "bad3", "질문"), start=1):
        _record(connect, f"r{i}", question=q, received=f"t{i}")
    core = QuestionCore(bad=_result(QueryStatus.FAILED), bad2=_result(mode=FinalProcessingMode.ERROR),
                        bad3=_result(QueryStatus.FAILED))
    w = _worker(connect, core)
    assert w._process_next() is _Outcome.RETRY
    assert [_status(connect, f"r{i}") for i in range(1, 5)] == ["QUEUED"] * 4
    assert w._suspicion == {} and core.calls == ["bad", "bad2", "bad3"]   # probe_limit(3)건 실패에서 멈춘다


def test_two_poison_records_at_head_do_not_block_queue(connect):
    """ISS-218: 늘 실패하는 두 건이 맨 앞에 붙어도 세 번째 건이 성공하면 둘 다 의심받고 결국 FAILED가 된다."""
    _device(connect)
    _record(connect, "r1", question="bad", received="t1")
    _record(connect, "r2", question="bad", received="t2")
    for i in range(3, 7):
        _record(connect, f"r{i}", received=f"t{i}")
    core = QuestionCore(bad=_result(QueryStatus.FAILED, mode=FinalProcessingMode.ERROR))
    w = _worker(connect, core)
    assert w.verify_next() is True
    assert _status(connect, "r3") == "DONE" and w._suspicion == {"r1": 1, "r2": 1}
    w.verify_next()
    w.verify_next()
    assert _status(connect, "r1") == "FAILED" and _status(connect, "r2") == "FAILED"
    assert [_status(connect, f"r{i}") for i in (4, 5)] == ["DONE", "DONE"]
    assert w.verify_next() is True and _status(connect, "r6") == "DONE"
    assert w.verify_next() is False


def test_probe_limit_is_configurable(connect):
    from ondevice_rag.server.verification.post_verification_worker import _Outcome

    _device(connect)
    _record(connect, "r1", question="bad", received="t1")
    _record(connect, "r2", question="bad", received="t2")
    _record(connect, "r3", received="t3")
    core = QuestionCore(bad=_result(QueryStatus.FAILED))
    w = _worker(connect, core, probe_limit=2)
    assert w._process_next() is _Outcome.RETRY and core.calls == ["bad", "bad"]
    for bad in (0, 1, True, 1.5):                  # 1이면 독 건 판별이 꺼져 대기열이 막힌다
        with pytest.raises(ValueError):
            _worker(connect, core, probe_limit=bad)


def _early_abstain() -> QueryResult:
    """검색 단계에서 끝난 보류(LLM을 부르지 않음): ABSTAINED에 answer_check 없음."""
    return _result(QueryStatus.ABSTAINED, mode=FinalProcessingMode.ABSTAIN)


def test_early_abstain_is_not_evidence_of_healthy_server(connect):
    """ISS-217: 앞 건 LLM 실패 + 뒤 건 검색 단계 보류(DONE)를 되풀이해도 앞 건이 의심받지 않는다."""
    from ondevice_rag.server.verification.post_verification_worker import _Outcome

    _device(connect)
    _record(connect, "r1", question="llm", received="t1")
    for i in range(2, 6):
        _record(connect, f"r{i}", question="early", received=f"t{i}")
    core = QuestionCore(llm=_result(QueryStatus.FAILED, mode=FinalProcessingMode.ERROR), early=_early_abstain())
    w = _worker(connect, core)
    for _ in range(3):
        w.verify_next()
    assert _status(connect, "r1") == "QUEUED" and w._suspicion == {}
    assert w._process_next() is _Outcome.RETRY         # 보류 건이 다 끝나면 기반 장애로 백오프
    assert [_status(connect, f"r{i}") for i in range(2, 6)] == ["DONE"] * 4   # 보류 건은 판정 저장으로 빠진다


def test_early_abstain_after_failures_does_not_count_toward_probe_limit(connect):
    from ondevice_rag.server.verification.post_verification_worker import _Outcome

    _device(connect)
    _record(connect, "r1", question="bad", received="t1")
    _record(connect, "r2", question="early", received="t2")
    _record(connect, "r3", question="early", received="t3")
    _record(connect, "r4", question="bad2", received="t4")
    _record(connect, "r5", received="t5")
    core = QuestionCore(bad=_result(QueryStatus.FAILED), bad2=_result(QueryStatus.FAILED), early=_early_abstain())
    w = _worker(connect, core, probe_limit=3)
    assert w._process_next() is _Outcome.DONE          # 보류 두 건은 실패 수에 들지 않아 r5까지 간다
    assert w._suspicion == {"r1": 1, "r4": 1}
    assert core.calls == ["bad", "early", "early", "bad2", "질문"]


def test_probe_limit_counts_only_failures(connect):
    from ondevice_rag.server.verification.post_verification_worker import _Outcome

    _device(connect)
    _record(connect, "r1", question="bad", received="t1")
    _record(connect, "r2", question="early", received="t2")
    _record(connect, "r3", question="bad2", received="t3")
    _record(connect, "r4", received="t4")
    core = QuestionCore(bad=_result(QueryStatus.FAILED), bad2=_result(QueryStatus.FAILED), early=_early_abstain())
    w = _worker(connect, core, probe_limit=2)
    assert w._process_next() is _Outcome.RETRY         # 실패 2건에서 멈춘다. r4는 시도하지 않는다
    assert core.calls == ["bad", "early", "bad2"] and _status(connect, "r4") == "QUEUED"


def test_early_abstain_alone_does_not_reset_backoff(connect):
    from ondevice_rag.server.verification.post_verification_worker import _Outcome

    _device(connect)
    _record(connect, "r1", question="early")
    w = _worker(connect, QuestionCore(early=_early_abstain()), failure_backoff_s=1, max_backoff_s=8)
    w._wait_after(_Outcome.RETRY)
    w._wait_after(_Outcome.RETRY)
    assert w._process_next() is _Outcome.DONE_NO_LLM and _status(connect, "r1") == "DONE"
    assert w._wait_after(_Outcome.DONE_NO_LLM) == 0 and w._backoff_s == 4


def test_llm_abstain_with_answer_check_is_evidence(connect):
    """앙상블 불일치 같은 LLM 뒤 보류는 answer_check가 있어 서버가 멀쩡하다는 증거다."""
    _device(connect)
    _record(connect, "r1", question="bad", received="t1")
    _record(connect, "r2", question="disagree", received="t2")
    check = AnswerCheck(method=AnswerCheckMethod.ENSEMBLE, passed=False, agreeing=1, total=3, timed_out=0)
    core = QuestionCore(bad=_result(QueryStatus.FAILED),
                        disagree=_result(QueryStatus.ABSTAINED, mode=FinalProcessingMode.ABSTAIN, check=check))
    w = _worker(connect, core)
    w.verify_next()
    assert _status(connect, "r2") == "DONE" and w._suspicion == {"r1": 1}


def test_success_clears_suspicion(connect):
    _device(connect)
    _record(connect, "r1", question="flaky", received="t1")
    _record(connect, "r2", received="t2")
    core = QuestionCore(flaky=_result(QueryStatus.FAILED))
    w = _worker(connect, core)
    w.verify_next()
    assert w._suspicion == {"r1": 1}
    core.by_question.clear()                       # 이제 r1도 정상
    assert w.verify_next() is True
    assert _status(connect, "r1") == "DONE" and w._suspicion == {}


def test_unexpected_exception_on_second_record_keeps_first_queued(connect):
    from ondevice_rag.server.verification.post_verification_worker import _Outcome

    _device(connect)
    _record(connect, "r1", question="bad", received="t1")
    _record(connect, "r2", question="boom", received="t2")
    core = QuestionCore(bad=_result(QueryStatus.FAILED), boom=ValueError("빈 질문"))
    w = _worker(connect, core)
    assert w._process_next() is _Outcome.FAILED
    assert _status(connect, "r1") == "QUEUED" and _status(connect, "r2") == "FAILED" and w._suspicion == {}


def test_thread_clears_queue_behind_poison_without_backoff(connect):
    core = _poison_queue(connect, count=4)
    w = _worker(connect, core, failure_backoff_s=30, max_backoff_s=60, idle_wait_s=30)
    w.start()
    try:
        assert _wait_until(lambda: all(_status(connect, f"r{i}") == "DONE" for i in range(2, 6)) and
                           _status(connect, "r1") == "FAILED")
    finally:
        w.stop()


# ---- DB 잠금 대기 초과는 일시적인 문제라 FAILED로 두지 않는다 ----
def _busy_error():
    import sqlite3
    error = sqlite3.OperationalError("database is locked")
    error.sqlite_errorcode = 5          # SQLITE_BUSY
    return error


def test_db_busy_requeues_without_failing_or_trying_next(connect):
    _device(connect)
    _record(connect, "r1")
    _record(connect, "r2", received="t2")
    core = FakeCore(_busy_error(), _result())
    w = _worker(connect, core)
    assert w.verify_next() is True
    assert _status(connect, "r1") == "QUEUED" and _saved(connect, "r1") is None
    assert len(core.calls) == 1                          # 다음 건으로 가르지 않는다(기반 장애처럼 본다)
    assert w._wait_after(w._process_next()) == 0.0       # 다음 처리에서 r1이 정상 처리된다
    assert _status(connect, "r1") == "DONE" and w._suspicion == {}


def test_db_busy_backs_off_like_infrastructure_failure(connect):
    _device(connect)
    _record(connect, "r1")
    w = _worker(connect, FakeCore(_busy_error()), failure_backoff_s=30, max_backoff_s=300)
    assert w._wait_after(w._process_next()) == 30
    assert w._wait_after(w._process_next()) == 60
    assert _status(connect, "r1") == "QUEUED" and w._suspicion == {}


def test_db_busy_on_second_record_does_not_raise_suspicion(connect):
    _device(connect)
    _record(connect, "r1")
    _record(connect, "r2", received="t2")
    w = _worker(connect, FakeCore(_result(QueryStatus.FAILED), _busy_error()))
    w.verify_next()
    assert _status(connect, "r1") == "QUEUED" and _status(connect, "r2") == "QUEUED"
    assert w._suspicion == {}


def test_non_busy_operational_error_still_marks_failed(connect):
    import sqlite3
    _device(connect)
    _record(connect, "r1")
    _worker(connect, FakeCore(sqlite3.OperationalError("no such column: x"))).verify_next()
    assert _status(connect, "r1") == "FAILED"


def test_requeue_retried_when_first_requeue_is_also_locked(connect, monkeypatch):
    _device(connect)
    _record(connect, "r1")
    w = _worker(connect, FakeCore(_busy_error(), _result()))
    original = OfflineRecordRepository.set_status
    state = {"fail": True}

    def flaky(self, record_id, status, *, expected=None):
        if status == "QUEUED" and state["fail"]:
            raise _busy_error()
        return original(self, record_id, status, expected=expected)

    monkeypatch.setattr(OfflineRecordRepository, "set_status", flaky)
    w.verify_next()
    assert _status(connect, "r1") == "RUNNING" and w._unrequeued == {"r1"}
    w.verify_next()                                      # 아직 잠김: 그대로 기억한다
    assert w._unrequeued == {"r1"}
    state["fail"] = False
    assert w.verify_next() is True                       # 먼저 되돌리고 다시 잡아 처리한다
    assert w._unrequeued == set() and _status(connect, "r1") == "DONE"


def test_exception_while_stopping_requeues_instead_of_failed(connect, caplog):
    """종료 중(stop 요청 뒤)에 엔진이 닫혀 생긴 예외는 그 건의 문제가 아니므로 FAILED로 두지 않는다."""
    _device(connect)
    _record(connect, "r1")
    w = _worker(connect, FakeCore(RuntimeError("엔진이 닫혔다")))
    w._stop.set()
    assert w.verify_next() is True
    assert _status(connect, "r1") == "QUEUED" and _saved(connect, "r1") is None
    assert "종료 중" in caplog.text and "FAILED로 둡니다" not in caplog.text


def test_exception_while_stopping_does_not_suspect_or_skip_to_next(connect):
    _device(connect)
    _record(connect, "r1")
    _record(connect, "r2", received="t2")
    core = FakeCore(RuntimeError("엔진이 닫혔다"))
    w = _worker(connect, core)
    w._stop.set()
    w.verify_next()
    assert len(core.calls) == 1                           # 다음 건을 시도하지 않는다
    assert _status(connect, "r1") == "QUEUED" and _status(connect, "r2") == "QUEUED"
    assert not w._suspicion


def test_exception_before_stop_still_marks_failed(connect):
    _device(connect)
    _record(connect, "r1")
    w = _worker(connect, FakeCore(RuntimeError("버그")))
    assert not w._stop.is_set()
    w.verify_next()
    assert _status(connect, "r1") == "FAILED"


# ---- 탐색 중 질의 처리 풀·종료 확인 ----
class BusyAfterFirst:
    """처음 n번은 한가하다가 그 뒤 바쁜 is_busy 가짜."""

    def __init__(self, idle_calls: int = 0):
        self.idle_calls = idle_calls
        self.calls = 0

    def __call__(self) -> bool:
        self.calls += 1
        return self.calls > self.idle_calls


def test_failure_while_pool_busy_is_not_suspected(connect):
    """Opus 검토: 사용자 질의와 겹친 LLM 시간 초과가 이력 탓으로 세어져 정상 건이 FAILED가 되면 안 된다."""
    from ondevice_rag.server.verification.post_verification_worker import _Outcome

    _device(connect)
    _record(connect, "r1", question="timeout", received="t1")
    _record(connect, "r2", received="t2")
    core = QuestionCore(timeout=_result(QueryStatus.FAILED, mode=FinalProcessingMode.ERROR))
    w = _worker(connect, core, is_busy=lambda: True, failure_backoff_s=1, max_backoff_s=8)
    for _ in range(4):
        assert w._process_next() is _Outcome.YIELDED
    assert _status(connect, "r1") == "QUEUED" and _status(connect, "r2") == "QUEUED" and w._suspicion == {}
    assert core.calls == ["timeout"] * 4            # 바쁘면 다음 건으로 넘어가지 않는다
    # ISS-220: YIELDED도 기반 장애처럼 백오프한다(의심은 없음). LLM까지 거친 성공(DONE)이 나오면 초기화
    assert w._wait_after(_Outcome.YIELDED) == 1 and w._backoff_s == 2 and w._failing
    assert w._wait_after(_Outcome.YIELDED) == 2 and w._backoff_s == 4
    assert w._wait_after(_Outcome.DONE) == 0 and w._backoff_s == 1 and not w._failing


class AlternatingBusy:
    """호출 순서대로 한가·바쁨을 번갈아 돌려주는 is_busy 가짜(맨 위 검사는 한가, 탐색 중 검사는 바쁨)."""

    def __init__(self):
        self.calls = 0

    def __call__(self) -> bool:
        self.calls += 1
        return self.calls % 2 == 0


def test_run_backs_off_after_yield(connect):
    """ISS-220: 맨 앞 건 실패마다 사용자 질의가 겹쳐도 백오프 없이 같은 건을 되풀이하지 않는다."""
    _device(connect)
    _record(connect, "r1", question="bad", received="t1")
    _record(connect, "r2", received="t2")
    core = QuestionCore(bad=_result(QueryStatus.FAILED, mode=FinalProcessingMode.ERROR))
    w = _worker(connect, core, is_busy=AlternatingBusy(), busy_wait_s=0.01,
                failure_backoff_s=30, max_backoff_s=60)
    w.start()
    try:
        assert _wait_until(lambda: len(core.calls) == 1)
        time.sleep(0.05)
        w.notify()                                         # 새 이력 알림은 백오프를 줄이지 않는다
        time.sleep(0.3)
        assert core.calls == ["bad"]                       # 백오프 중이라 A를 다시 돌리지 않는다(B도 아직)
        assert w._failing and w._backoff_s == 60 and w._suspicion == {}
    finally:
        started = time.monotonic()
        w.stop()
    assert time.monotonic() - started < 2 and not w.is_alive()
    assert _status(connect, "r1") == "QUEUED" and _status(connect, "r2") == "QUEUED"


def test_busy_after_early_abstain_stops_probing(connect):
    from ondevice_rag.server.verification.post_verification_worker import _Outcome

    _device(connect)
    _record(connect, "r1", question="bad", received="t1")
    _record(connect, "r2", question="early", received="t2")
    _record(connect, "r3", question="early", received="t3")
    core = QuestionCore(bad=_result(QueryStatus.FAILED), early=_early_abstain())
    w = _worker(connect, core, is_busy=BusyAfterFirst(idle_calls=1))
    assert w._process_next() is _Outcome.YIELDED
    assert [_status(connect, r) for r in ("r1", "r2", "r3")] == ["QUEUED", "DONE", "QUEUED"]
    assert w._suspicion == {}


def test_is_busy_error_during_probe_counts_as_busy(connect, caplog):
    from ondevice_rag.server.verification.post_verification_worker import _Outcome

    def broken():
        raise RuntimeError("풀 상태 읽기 실패")

    w = _worker(connect, _poison_queue(connect), is_busy=broken)
    assert w._process_next() is _Outcome.YIELDED and w._suspicion == {}
    assert "질의 처리 풀 상태를 읽지 못했습니다" in caplog.text


def test_stop_during_failure_returns_without_probing(connect):
    from ondevice_rag.server.verification.post_verification_worker import _Outcome

    _device(connect)
    _record(connect, "r1", question="bad", received="t1")
    _record(connect, "r2", received="t2")
    holder = {}

    def core(question, level):
        holder["w"]._stop.set()                       # 처리 중에 종료 요청
        return _result(QueryStatus.FAILED)

    holder["w"] = w = _worker(connect, core)
    assert w._process_next() is _Outcome.RETRY
    assert _status(connect, "r1") == "QUEUED" and _status(connect, "r2") == "QUEUED" and w._suspicion == {}


def test_stop_during_early_abstain_probe_returns(connect):
    from ondevice_rag.server.verification.post_verification_worker import _Outcome

    _device(connect)
    _record(connect, "r1", question="bad", received="t1")
    _record(connect, "r2", question="early", received="t2")
    _record(connect, "r3", question="early", received="t3")
    calls = []
    holder = {}

    def core(question, level):
        calls.append(question)
        if question == "bad":
            return _result(QueryStatus.FAILED)
        holder["w"]._stop.set()
        return _early_abstain()

    holder["w"] = w = _worker(connect, core)
    assert w._process_next() is _Outcome.RETRY
    assert calls == ["bad", "early"]                  # 보류 한 건만 처리하고 멈춘다
    assert [_status(connect, r) for r in ("r1", "r2", "r3")] == ["QUEUED", "DONE", "QUEUED"]


def test_early_abstain_clears_suspicion(connect):
    _device(connect)
    _record(connect, "r1", question="early")
    w = _worker(connect, QuestionCore(early=_early_abstain()))
    w._suspicion["r1"] = 1
    w.verify_next()
    assert _status(connect, "r1") == "DONE" and "r1" not in w._suspicion
