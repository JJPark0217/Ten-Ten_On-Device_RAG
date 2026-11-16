"""ServerQueryService 시험 (S-31 answer_for_device, answer_with_level, 진행 단계·취소 전달)."""
from __future__ import annotations

import sqlite3
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from ondevice_rag.ragcore.database import connect_database
from ondevice_rag.ragcore.database_initializer import initialize_database
from ondevice_rag.ragcore.domain.enums import (
    FinalProcessingMode,
    OperatingMode,
    ProcessedBy,
    QueryJobStatus,
    QueryStatus,
)
from ondevice_rag.ragcore.domain.objects import QueryResult
from ondevice_rag.server.query.query_job_board import QueryJobBoard
from ondevice_rag.server.query.server_query_service import FIRST_STAGE, ServerQueryService
from ondevice_rag.server.sync.db_version_ledger import DbVersionLedger

SCHEMA = Path(__file__).resolve().parents[3] / "ondevice_rag" / "server" / "storage" / "schema.sql"


def _result(**changes):
    base = QueryResult(
        query_id="srv-1",
        status=QueryStatus.ANSWERED,
        processing_mode=FinalProcessingMode.NORMAL,
        processed_by=ProcessedBy.SERVER,
        operating_mode=OperatingMode.INTERNAL,
        db_version=3,
        answer="답",
    )
    return replace(base, **changes)


class PlainPipeline:
    """설계서 서명 그대로: run(question, scope, resource). 다른 인자를 넘기면 TypeError."""

    def __init__(self, result=None):
        self.result = result if result is not None else _result()
        self.calls = []

    def run(self, question, scope, resource):
        self.calls.append((question, scope, resource))
        return self.result


class StagePipeline:
    """ISS-125 제안 서명: run(question, scope, resource, *, on_stage=None, cancel_requested=None)."""

    def __init__(self, stages=("embed", "retrieve_1", "generate")):
        self.stages = stages
        self.calls = []

    def run(self, question, scope, resource, *, on_stage=None, cancel_requested=None):
        self.calls.append((question, scope, resource, on_stage, cancel_requested))
        for stage in self.stages:
            on_stage(stage)
        return _result()


class OnlyStagePipeline:
    def __init__(self):
        self.kwargs = None

    def run(self, question, scope, resource, on_stage=None):
        self.kwargs = {"on_stage": on_stage}
        return _result()


class KwargsPipeline:
    def __init__(self):
        self.kwargs = None

    def run(self, question, scope, resource, **kwargs):
        self.kwargs = kwargs
        return _result()


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "db" / "server.sqlite3"
    initialize_database(path, SCHEMA)
    connection = connect_database(path)
    docs = {}
    for name, level, status in [("L1", 1, "REGISTERED"), ("L2", 2, "REGISTERED"),
                                ("L3", 3, "REGISTERED"), ("Gone", 1, "DELETING")]:
        cur = connection.execute(
            """INSERT INTO documents(doc_name, version, access_level, equipment, status, chunk_count,
               original_path, file_hash, uploaded_at, registered_at)
               VALUES (?, '1', ?, '공통', ?, 0, ?, 'h', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""",
            (name, level, status, f"{name}.pdf"),
        )
        docs[name] = int(cur.lastrowid)
    DbVersionLedger.bump(connection, "DOC_ADDED", docs["L1"])
    DbVersionLedger.bump(connection, "DOC_ADDED", docs["L2"])
    connection.commit()
    connection.close()
    opened = []

    def db_connect():
        conn = connect_database(path)
        opened.append(conn)
        return conn

    return SimpleNamespace(path=path, docs=docs, connect=db_connect, opened=opened)


def _closed(conn: sqlite3.Connection) -> bool:
    try:
        conn.execute("SELECT 1")
    except sqlite3.ProgrammingError:
        return True
    return False


# ---------------------------------------------------------------- 검색 범위 (S-31)

def test_answer_for_device_uses_granted_access_level_not_applied_level(db):
    pipeline = PlainPipeline()
    service = ServerQueryService(pipeline, db.connect)
    device = SimpleNamespace(device_id="dev-a", access_level=2, applied_level=1)
    result = service.answer_for_device(device, "발전기 점검")
    assert result is pipeline.result
    question, scope, resource = pipeline.calls[0]
    assert question == "발전기 점검"
    assert resource is None                                  # 서버는 자원 상태를 보지 않는다
    assert scope.access_level == 2
    assert scope.doc_ids == frozenset({db.docs["L1"], db.docs["L2"]})
    assert scope.collection == "manual_chunks"
    assert scope.db_version == 2


@pytest.mark.parametrize("level, expected", [(1, {"L1"}), (3, {"L1", "L2", "L3"})])
def test_answer_with_level_builds_scope_for_that_level(db, level, expected):
    pipeline = PlainPipeline()
    ServerQueryService(pipeline, db.connect).answer_with_level("질문", level)
    scope = pipeline.calls[0][1]
    assert scope.doc_ids == frozenset(db.docs[n] for n in expected)
    assert scope.access_level == level


@pytest.mark.parametrize("level", [0, 4, -1, True, False, "2", None, 2.5])
def test_invalid_level_is_rejected_before_running(db, level):
    pipeline = PlainPipeline()
    stages = []
    service = ServerQueryService(pipeline, db.connect)
    with pytest.raises(ValueError):
        service.answer_with_level("질문", level, on_stage=stages.append)
    assert pipeline.calls == [] and stages == [] and db.opened == []


def test_device_without_access_level_is_rejected(db):
    pipeline = PlainPipeline()
    service = ServerQueryService(pipeline, db.connect)
    with pytest.raises(ValueError, match="dev-p"):
        service.answer_for_device(SimpleNamespace(device_id="dev-p", access_level=None), "질문")
    with pytest.raises(ValueError):
        service.answer_for_device(SimpleNamespace(device_id="dev-q"), "질문")
    assert pipeline.calls == []


@pytest.mark.parametrize("question", ["", "  ", None])
def test_blank_question_is_rejected(db, question):
    pipeline = PlainPipeline()
    with pytest.raises(ValueError):
        ServerQueryService(pipeline, db.connect).answer_with_level(question, 1)
    assert pipeline.calls == []


def test_connection_is_closed_after_building_scope(db):
    ServerQueryService(PlainPipeline(), db.connect).answer_with_level("질문", 2)
    assert len(db.opened) == 1 and _closed(db.opened[0])


def test_connection_is_closed_when_scope_fails(db):
    conn = connect_database(db.path)
    conn.execute("DROP TABLE db_versions")
    conn.commit()
    conn.close()
    pipeline = PlainPipeline()
    with pytest.raises(sqlite3.Error):
        ServerQueryService(pipeline, db.connect).answer_with_level("질문", 2)
    assert _closed(db.opened[0]) and pipeline.calls == []


def test_each_query_reads_current_catalog(db):
    pipeline = PlainPipeline()
    service = ServerQueryService(pipeline, db.connect)
    service.answer_with_level("질문", 1)
    conn = connect_database(db.path)
    conn.execute("UPDATE documents SET status='DELETING' WHERE doc_id=?", (db.docs["L1"],))
    DbVersionLedger.bump(conn, "DOC_REMOVED", db.docs["L1"])
    conn.commit()
    conn.close()
    service.answer_with_level("질문", 1)
    assert pipeline.calls[0][1].doc_ids == frozenset({db.docs["L1"]})
    assert pipeline.calls[1][1].doc_ids == frozenset() and pipeline.calls[1][1].db_version == 3


# ---------------------------------------------------------------- 결과

@pytest.mark.parametrize("by, mode", [
    (ProcessedBy.DEVICE, OperatingMode.OFFLINE),
    (ProcessedBy.DEVICE, OperatingMode.INTERNAL),
    (ProcessedBy.SERVER, OperatingMode.OFFLINE_LOCKED),
])
def test_result_is_marked_as_server_internal_answer(db, by, mode):
    pipeline = PlainPipeline(_result(processed_by=by, operating_mode=mode))
    result = ServerQueryService(pipeline, db.connect).answer_with_level("질문", 1)
    assert result.processed_by is ProcessedBy.SERVER
    assert result.operating_mode is OperatingMode.INTERNAL
    assert result.answer == "답" and result.query_id == "srv-1"


def test_failed_pipeline_result_is_returned_as_is(db):
    failed = _result(status=QueryStatus.FAILED, processing_mode=FinalProcessingMode.ERROR, answer=None)
    result = ServerQueryService(PlainPipeline(failed), db.connect).answer_with_level("질문", 1)
    assert result is failed


def test_non_result_from_pipeline_is_type_error(db):
    with pytest.raises(TypeError):
        ServerQueryService(PlainPipeline(result="답"), db.connect).answer_with_level("질문", 1)


# ---------------------------------------------------------------- 진행 단계·취소 전달 (S-38, ISS-125)

def test_plain_pipeline_gets_first_stage_only_and_no_extra_args(db, caplog):
    stages = []
    pipeline = PlainPipeline()
    with caplog.at_level("INFO", logger="ondevice_rag.server.query.server_query_service"):
        service = ServerQueryService(pipeline, db.connect)
    assert any("ISS-125" in r.getMessage() for r in caplog.records)
    service.answer_with_level("질문", 1, on_stage=stages.append, cancel_requested=lambda: False)
    assert stages == [FIRST_STAGE] == ["analyze"]
    assert len(pipeline.calls) == 1


def test_stage_pipeline_receives_callbacks(db, caplog):
    stages = []
    cancel = lambda: False  # noqa: E731
    pipeline = StagePipeline()
    with caplog.at_level("INFO", logger="ondevice_rag.server.query.server_query_service"):
        service = ServerQueryService(pipeline, db.connect)
    assert not any("ISS-125" in r.getMessage() for r in caplog.records)
    service.answer_with_level("질문", 1, on_stage=stages.append, cancel_requested=cancel)
    assert stages == ["analyze", "embed", "retrieve_1", "generate"]
    assert pipeline.calls[0][4] is cancel


def test_callbacks_not_passed_when_not_given(db):
    pipeline = KwargsPipeline()
    ServerQueryService(pipeline, db.connect).answer_with_level("질문", 1)
    assert pipeline.kwargs == {}


def test_kwargs_pipeline_receives_both_callbacks(db):
    pipeline = KwargsPipeline()
    stages, cancel = [], (lambda: True)
    ServerQueryService(pipeline, db.connect).answer_with_level(
        "질문", 1, on_stage=stages.append, cancel_requested=cancel)
    assert pipeline.kwargs == {"on_stage": stages.append, "cancel_requested": cancel}


def test_device_id_reaches_pipeline_for_device_questions_only(db):
    """ISS-162: 내부망 질의는 질문한 단말기의 device_id를 처리 로그에 남긴다. 사후 검증(등급만으로 실행)은 넘기지 않는다."""
    pipeline = KwargsPipeline()
    service = ServerQueryService(pipeline, db.connect)
    service.answer_for_device(SimpleNamespace(device_id="dev-a", access_level=2), "질문")
    assert pipeline.kwargs == {"device_id": "dev-a"}
    service.answer_with_level("질문", 2)
    assert pipeline.kwargs == {}
    service.answer_for_device(SimpleNamespace(device_id="", access_level=2), "질문")   # 빈 값은 넘기지 않는다
    assert pipeline.kwargs == {}


def test_device_id_is_not_passed_to_run_without_it(db):
    pipeline = OnlyStagePipeline()
    ServerQueryService(pipeline, db.connect).answer_for_device(SimpleNamespace(device_id="dev-a", access_level=2),
                                                               "질문")
    assert pipeline.kwargs == {"on_stage": None}     # device_id를 받지 않는 run에는 넘기지 않는다(TypeError 없음)


def test_only_supported_callbacks_are_passed(db):
    pipeline = OnlyStagePipeline()
    stages = []
    ServerQueryService(pipeline, db.connect).answer_with_level(
        "질문", 1, on_stage=stages.append, cancel_requested=lambda: False)
    assert pipeline.kwargs == {"on_stage": stages.append}


def test_unreadable_run_signature_gets_no_extra_args(db):
    class OddRun:
        __signature__ = "not a signature"     # inspect.signature가 TypeError를 낸다

        def __init__(self):
            self.calls = []

        def __call__(self, question, scope, resource):
            self.calls.append(question)
            return _result()

    run = OddRun()
    pipeline = SimpleNamespace(run=run)
    ServerQueryService(pipeline, db.connect).answer_with_level(
        "질문", 1, on_stage=lambda s: None, cancel_requested=lambda: False)
    assert run.calls == ["질문"]


def test_positional_only_on_stage_is_not_passed_by_keyword(db):
    class Positional:
        def run(self, question, scope, resource, on_stage=None, /):
            assert on_stage is None
            return _result()

    ServerQueryService(Positional(), db.connect).answer_with_level("질문", 1, on_stage=lambda s: None)


# ---------------------------------------------------------------- 작업판과 함께 (S-29~S-31, S-38)

def test_board_runs_service_and_reports_stages(db):
    gate = threading.Event()

    class SlowPipeline:
        def run(self, question, scope, resource, *, on_stage=None, cancel_requested=None):
            on_stage("generate")
            assert gate.wait(5)
            return _result(db_version=scope.db_version)

    service = ServerQueryService(SlowPipeline(), db.connect)
    board = QueryJobBoard(service.answer_for_device, workers=1)
    requester = SimpleNamespace(device_id="dev-a", access_level=2)
    try:
        job_id = board.submit(requester, "질문", "c-1")
        deadline = time.monotonic() + 5
        while board.status(job_id, requester).stage != "generate" and time.monotonic() < deadline:
            time.sleep(0.005)
        assert board.status(job_id, requester).stage == "generate"
        gate.set()
        while board.status(job_id, requester).status is QueryJobStatus.RUNNING and time.monotonic() < deadline:
            time.sleep(0.005)
        view = board.status(job_id, requester)
        assert view.status is QueryJobStatus.DONE and view.result.db_version == 2
    finally:
        gate.set()
        board.shutdown()


def test_board_turns_missing_level_into_failed_job(db):
    service = ServerQueryService(PlainPipeline(), db.connect)
    board = QueryJobBoard(service.answer_for_device, workers=1)
    requester = SimpleNamespace(device_id="dev-p", access_level=None)
    try:
        job_id = board.submit(requester, "질문")
        deadline = time.monotonic() + 5
        while board.status(job_id, requester).status is QueryJobStatus.RUNNING and time.monotonic() < deadline:
            time.sleep(0.005)
        view = board.status(job_id, requester)
        assert view.status is QueryJobStatus.FAILED and view.result.processing_mode is FinalProcessingMode.ERROR
    finally:
        board.shutdown()


def test_board_cancel_reaches_pipeline_through_service(db):
    """취소(S-30)가 작업판 → 서비스 → 파이프라인의 cancel_requested까지 이어진다(ISS-125)."""
    started, gate = threading.Event(), threading.Event()
    seen = []

    class CancellablePipeline:
        def run(self, question, scope, resource, *, on_stage=None, cancel_requested=None):
            started.set()
            assert gate.wait(5)
            seen.append(cancel_requested())
            return _result()

    service = ServerQueryService(CancellablePipeline(), db.connect)
    board = QueryJobBoard(service.answer_for_device, workers=1)
    requester = SimpleNamespace(device_id="dev-a", access_level=2)
    try:
        job_id = board.submit(requester, "질문")
        assert started.wait(5)
        future = board._jobs[job_id].future
        assert board.cancel(job_id, requester) is True
        gate.set()
        future.result(timeout=5)              # _run이 끝날 때까지 기다린다
        assert seen == [True]
        assert board.status(job_id, requester) is None
    finally:
        gate.set()
        board.shutdown()


def test_lowered_level_blocks_result_through_service(db):
    """등급 3으로 낸 질문의 결과를 등급이 1로 내려간 단말기가 받지 못한다."""
    service = ServerQueryService(PlainPipeline(), db.connect)
    board = QueryJobBoard(service.answer_for_device, workers=1)
    try:
        job_id = board.submit(SimpleNamespace(device_id="dev-a", access_level=3), "질문")
        board._jobs[job_id].future.result(timeout=5)
        view = board.status(job_id, SimpleNamespace(device_id="dev-a", access_level=1))
        assert view.status is QueryJobStatus.FAILED
        assert view.result.status is QueryStatus.FAILED and view.result.answer is None
    finally:
        board.shutdown()
