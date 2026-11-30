"""화면 API 본체 UiEndpoints 시험(ui_routes, I-24~I-29, SCR-D01~D04 문구).

FastAPI 없이 엔드포인트 메서드를 직접 부른다. 오프라인 모드 고정은 실제 device_settings(conftest의 connect)에 쓴다.
"""
from __future__ import annotations

import logging
import sqlite3
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from ondevice_rag.device.models import DeviceStatusView
from ondevice_rag.device.storage.device_settings_repository import DeviceSettingsRepository
from ondevice_rag.device.sync.device_sync_agent import SyncProgress, SyncStage, SyncSummary, SyncTrigger
from ondevice_rag.device.ui import ui_routes as u
from ondevice_rag.device.ui.ui_routes import JobError, JobState, JobView, QueryBusy, QueryHeld, QueryWorker, UiEndpoints
from ondevice_rag.ragcore.domain.enums import (
    AbstainReason,
    DeviceStatus,
    FinalProcessingMode,
    OperatingMode,
    ProcessedBy,
    QueryStatus,
    ResourceLevel,
)
from ondevice_rag.ragcore.domain.objects import (
    AbstainNotice,
    ConflictingValue,
    QueryResult,
    RetrievedChunk,
    SourceRef,
    ValueConflict,
)
from ondevice_rag.device.query.query_progress import ProgressSnapshot, QueryProgress

KST = timezone(timedelta(hours=9))
NOW = datetime(2026, 11, 11, 3, 0, tzinfo=timezone.utc)         # 11-11 12:00 KST
SYNCED = datetime(2026, 11, 11, 0, 20, tzinfo=timezone.utc)     # 11-11 09:20 KST
OLD = datetime(2026, 11, 3, 0, 20, tzinfo=timezone.utc)         # 11-03 09:20 KST, 8일 2시간 40분 전


def view(**changes) -> DeviceStatusView:
    base = DeviceStatusView(
        operating_mode=OperatingMode.INTERNAL, resource_level=ResourceLevel.GOOD, access_level=2, db_version=57,
        synced_at=SYNCED, db_stale=False, stale_warning_days=7, offline_locked=False,
        device_status=DeviceStatus.ACTIVE, reachable=True, settings_ok=True)
    return replace(base, **changes)


class FakePresenter:
    def __init__(self, v: DeviceStatusView | None = None) -> None:
        self.view = v or view()

    def snapshot(self) -> DeviceStatusView:
        return self.view


class FakeWorker:
    def __init__(self) -> None:
        self.busy = False
        self.submitted: list[str] = []
        self.error: Exception | None = None
        self.views: dict[str, JobView] = {}
        self.cancelled: list[str] = []
        self.holds: list[bool] = []      # hold_idle이 낸 값

    @contextmanager
    def hold_idle(self):
        idle = not self.busy
        self.holds.append(idle)
        yield idle

    def submit(self, question: str) -> str:
        if self.error is not None:
            raise self.error
        self.submitted.append(question)
        return f"job-{len(self.submitted)}"

    def view(self, job_id: str) -> JobView | None:
        return self.views.get(job_id)

    def cancel(self, job_id: str) -> JobView | None:
        self.cancelled.append(job_id)
        v = self.views.get(job_id)
        return replace(v, cancel_requested=True) if v is not None else None


class FakeSync:
    def __init__(self, progress: SyncProgress | None = None) -> None:
        self.p = progress or SyncProgress()
        self.requests: list[SyncTrigger] = []
        self.fail_request = False
        self.fail_progress = False

    def progress(self) -> SyncProgress:
        if self.fail_progress:
            raise RuntimeError("진행 상태 깨짐")
        return self.p

    def request(self, trigger: SyncTrigger) -> None:
        if self.fail_request:
            raise RuntimeError("요청 실패")
        self.requests.append(trigger)


class FakeMonitor:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.fail_start = False
        self.fail_pause = False

    def pause(self) -> None:
        self.calls.append("pause")
        if self.fail_pause:
            raise RuntimeError("pause 실패")

    def start(self) -> None:
        self.calls.append("start")
        if self.fail_start:
            raise RuntimeError("이전 연결 확인 스레드가 아직 끝나지 않았습니다")


def no_db():
    raise AssertionError("이 시험은 DB를 쓰지 않는다")


def make(*, presenter=None, worker=None, sync=None, monitor=None, connect=no_db, now=lambda: NOW,
         **kwargs) -> UiEndpoints:
    return UiEndpoints(worker=worker or FakeWorker(), presenter=presenter or FakePresenter(),
                       connect=connect, monitor=monitor or FakeMonitor(), sync=sync, now=now, tz=KST, **kwargs)


def fresh_text(text: str) -> str:
    """같은 내용의 새 문자열 객체. DeviceSyncAgent는 실패할 때마다 str(e)로 새 문자열을 만든다
    (시험 코드의 같은 문자열 상수는 파이썬이 한 객체로 재사용한다)."""
    return "".join(list(text))


def answer(by=ProcessedBy.SERVER, *, sources=(), status=QueryStatus.ANSWERED, abstain=None, text="답 [1]") -> QueryResult:
    return QueryResult(
        query_id="q1", status=status,
        processing_mode=FinalProcessingMode.ABSTAIN if status is QueryStatus.ABSTAINED else FinalProcessingMode.NORMAL,
        processed_by=by, operating_mode=OperatingMode.INTERNAL if by is ProcessedBy.SERVER else OperatingMode.OFFLINE,
        db_version=57, answer=text if status is QueryStatus.ANSWERED else None, sources=tuple(sources),
        abstain=abstain)


SRC1 = SourceRef(1, "MEP-803A 운용교범", "2", 34, "비상 정지", "803-34")
SRC2 = SourceRef(2, "MEP-803A 운용교범", "2", 35, "", "803-35")
SRC3 = SourceRef(3, "점검 매뉴얼", "v3", 12, "냉각", "x-12")


def chunk(chunk_id: str, page: int, text: str) -> RetrievedChunk:
    return RetrievedChunk(chunk_id=chunk_id, doc_id=1, doc_name="MEP-803A 운용교범", version="2", page=page,
                          section="비상 정지", access_level=1, equipment="MEP-803A", text=text, similarity=0.8)


def running(label: str | None, *, stage="x", notice=None, cancel=False) -> JobView:
    return JobView(job_id="j1", question="질문", state=JobState.RUNNING, cancel_requested=cancel,
                   progress=ProgressSnapshot(stage=stage, label=label, notice=notice, updated_at=0.0))


# ---------------------------------------------------------------- POST /ui/query (I-24)

@pytest.mark.parametrize("body", [None, [], "질문", 3])
def test_post_query_rejects_non_object_body(body):
    r = make().post_query(body)
    assert (r.status, r.body["code"]) == (400, "BAD_REQUEST")


@pytest.mark.parametrize("body, code", [
    ({}, "BAD_REQUEST"),
    ({"question": 3}, "BAD_REQUEST"),
    ({"question": None}, "BAD_REQUEST"),
    ({"question": ""}, "EMPTY_QUESTION"),
    ({"question": " \n\t "}, "EMPTY_QUESTION"),
    ({"question": "질문", "equipment": ""}, "BAD_REQUEST"),
    ({"question": "질문", "equipment": "  "}, "BAD_REQUEST"),
    ({"question": "질문", "equipment": 7}, "BAD_REQUEST"),
    ({"question": "질문", "equipment": "x" * (u.MAX_EQUIPMENT_CHARS + 1)}, "BAD_REQUEST"),
    ({"question": "가" * (u.MAX_QUESTION_CHARS + 1)}, "QUESTION_TOO_LONG"),
])
def test_post_query_validates_body(body, code):
    worker = FakeWorker()
    r = make(worker=worker).post_query(body)
    assert r.status == 400 and r.body["code"] == code and r.body["message"]
    assert worker.submitted == []


def test_post_query_accepts_question():
    worker = FakeWorker()
    r = make(worker=worker).post_query({"question": "  비상 정지 절차는?  "})
    assert (r.status, r.body) == (202, {"job_id": "job-1", "question": "비상 정지 절차는?"})
    assert worker.submitted == ["비상 정지 절차는?"]


def test_post_query_question_at_limit_is_accepted():
    r = make().post_query({"question": "가" * u.MAX_QUESTION_CHARS})
    assert r.status == 202


def test_post_query_equipment_candidate_is_prefixed():
    # 장비 후보 버튼(I-39): 장비명을 붙여 다시 처리한다. 질문에 이미 있으면 그대로
    worker = FakeWorker()
    ep = make(worker=worker)
    assert ep.post_query({"question": "연료 밸브 점검 주기는?", "equipment": " MEP-806B "}).body["question"] \
        == "MEP-806B 연료 밸브 점검 주기는?"
    assert ep.post_query({"question": "MEP-806B 점검 주기는?", "equipment": "MEP-806B"}).body["question"] \
        == "MEP-806B 점검 주기는?"
    assert ep.post_query({"question": "질문", "equipment": None}).body["question"] == "질문"


def test_post_query_with_equipment_counts_toward_limit():
    r = make().post_query({"question": "가" * u.MAX_QUESTION_CHARS, "equipment": "MEP-806B"})
    assert (r.status, r.body["code"]) == (400, "QUESTION_TOO_LONG")


def test_post_query_busy_is_409():
    worker = FakeWorker()
    worker.error = QueryBusy()
    r = make(worker=worker).post_query({"question": "질문"})
    assert (r.status, r.body["code"]) == (409, "QUERY_BUSY")
    assert r.body["message"] == "답변이 끝나면 다음 질문을 할 수 있습니다."


def test_post_query_while_lock_switching_is_409():
    worker = FakeWorker()
    worker.error = QueryHeld()                 # 오프라인 모드 고정을 바꾸는 중(ISS-137)
    r = make(worker=worker).post_query({"question": "질문"})
    assert (r.status, r.body["code"]) == (409, "QUERY_BUSY")
    assert r.body["message"] == "오프라인 모드 고정을 바꾸는 중입니다. 잠시 뒤 다시 질문해 주세요."


def test_post_query_worker_failure_is_500():
    worker = FakeWorker()
    worker.error = RuntimeError("can't start new thread")
    r = make(worker=worker).post_query({"question": "질문"})
    assert (r.status, r.body["code"]) == (500, "INTERNAL")


# ---------------------------------------------------------------- GET·cancel /ui/query/{job_id} (I-25·I-26)

def test_get_and_cancel_unknown_job_is_404():
    ep = make()
    assert (ep.get_query("없음").status, ep.get_query("없음").body["code"]) == (404, "JOB_NOT_FOUND")
    assert ep.cancel_query("없음").status == 404


@pytest.mark.parametrize("label, step", [
    ("서버에 질문을 보내는 중", None), ("검색 중", 0), ("검증 중", 1), ("답변 생성 중", 2), ("다시 확인 중", 3),
    ("처리 중", None), (None, None),
])
def test_running_job_payload_maps_label_to_step(label, step):
    worker = FakeWorker()
    worker.views["j1"] = running(label, notice="서버 연결이 끊겨 단말기에서 답변합니다")
    r = make(worker=worker).get_query("j1")
    assert r.status == 200
    body = r.body
    assert (body["state"], body["label"], body["step"]) == ("RUNNING", label, step)
    assert body["steps"] == ["검색", "검증", "답변 생성", "다시 확인"]
    assert body["notice"] == "서버 연결이 끊겨 단말기에서 답변합니다"
    assert body["result"] is None and body["error"] is None and body["message"] is None


def test_running_job_without_progress_snapshot():
    worker = FakeWorker()
    worker.views["j1"] = JobView("j1", "질문", JobState.RUNNING, False, None)
    body = make(worker=worker).get_query("j1").body
    assert (body["stage"], body["label"], body["step"], body["notice"]) == (None, None, None, None)


def test_cancel_returns_job_with_cancel_requested():
    worker = FakeWorker()
    worker.views["j1"] = running("검색 중")
    r = make(worker=worker).cancel_query("j1")
    assert r.status == 200 and r.body["cancel_requested"] is True
    assert worker.cancelled == ["j1"]


def test_done_job_payload_has_result():
    worker = FakeWorker()
    worker.views["j1"] = JobView("j1", "질문", JobState.DONE, False, None, result=answer(sources=[SRC1]))
    body = make(worker=worker).get_query("j1").body
    assert body["state"] == "DONE" and body["result"]["answer"] == "답 [1]"


def test_cancelled_job_payload_has_message():
    worker = FakeWorker()
    worker.views["j1"] = JobView("j1", "질문", JobState.CANCELLED, True, None)
    body = make(worker=worker).get_query("j1").body
    assert body["state"] == "CANCELLED" and body["message"] == "질문을 취소했습니다."


@pytest.mark.parametrize("error, status, code, title, message", [
    (JobError.DEVICE_NOT_ACTIVE, DeviceStatus.PENDING, "DEVICE_NOT_ACTIVE", "승인 대기 중인 단말기입니다",
     "승인 대기 중인 단말기입니다. 관리자가 승인하면 질문할 수 있습니다. 승인되면 이 화면이 바뀝니다."),
    (JobError.DEVICE_NOT_ACTIVE, DeviceStatus.SUSPENDED, "DEVICE_NOT_ACTIVE", "사용이 중지된 단말기입니다",
     "사용이 중지된 단말기입니다. 관리자에게 문의하세요."),
    (JobError.EMPTY_LOCAL_INDEX, None, "EMPTY_LOCAL_INDEX", "단말기에 문서가 없습니다",
     "아직 동기화한 문서가 없어 단말기에서 답할 수 없습니다. 서버에 연결된 상태에서 위쪽의 '지금 동기화'를 눌러 문서를 받아 주세요."),
    (JobError.SERVER_ERROR, None, "SERVER_ERROR", None, "서버가 이 질문을 처리할 수 없습니다. 같은 문제가 계속되면 관리자에게 알려 주세요."),
    (JobError.INTERNAL, None, "INTERNAL", None, "질문을 처리하지 못했습니다. 다시 질문해 주세요."),
    (None, None, "INTERNAL", None, "질문을 처리하지 못했습니다. 다시 질문해 주세요."),
])
def test_error_job_payload(error, status, code, title, message):
    worker = FakeWorker()
    worker.views["j1"] = JobView("j1", "질문", JobState.ERROR, False, None, error=error, device_status=status)
    err = make(worker=worker).get_query("j1").body["error"]
    assert err == {"code": code, "title": title, "message": message,
                   "device_status": status.value if status else None}


@pytest.mark.parametrize("at, message", [
    (None, "아직 동기화한 문서가 없어 단말기에서 답할 수 없습니다. 서버에 연결된 상태에서 위쪽의 '지금 동기화'를 눌러 문서를 받아 주세요."),
    (view(db_version=None, synced_at=None, access_level=None),
     "아직 동기화한 문서가 없어 단말기에서 답할 수 없습니다. 서버에 연결된 상태에서 위쪽의 '지금 동기화'를 눌러 문서를 받아 주세요."),
    (view(db_version=None, synced_at=None, access_level=None, offline_locked=True,
          operating_mode=OperatingMode.OFFLINE_LOCKED),
     "아직 동기화한 문서가 없어 단말기에서 답할 수 없습니다. 오프라인 모드 고정을 풀고 서버에 연결되면 위쪽의 "
     "'지금 동기화'를 눌러 문서를 받아 주세요."),
    (view(), "이 단말기의 권한 등급으로 볼 수 있는 문서가 단말기에 없습니다. 관리자에게 문의하세요."),
    (view(offline_locked=True), "이 단말기의 권한 등급으로 볼 수 있는 문서가 단말기에 없습니다. 관리자에게 문의하세요."),
    (view(settings_ok=False, db_version=None),
     "아직 동기화한 문서가 없어 단말기에서 답할 수 없습니다. 서버에 연결된 상태에서 위쪽의 '지금 동기화'를 눌러 문서를 받아 주세요."),
])
def test_empty_index_message_depends_on_device_state(at, message):
    # '문서 없음'은 첫 동기화 전에도, 동기화했지만 권한 등급에 맞는 문서가 0건일 때도 난다. 고정 중이면 고정부터 풀어야 한다
    worker = FakeWorker()
    worker.views["j1"] = JobView("j1", "질문", JobState.ERROR, False, None, status_at_answer=at,
                                 error=JobError.EMPTY_LOCAL_INDEX)
    err = make(worker=worker).get_query("j1").body["error"]
    assert (err["title"], err["message"]) == ("단말기에 문서가 없습니다", message)


# ---------------------------------------------------------------- 답변 말풍선 (SCR-D03, I-38)

def test_server_answer_payload():
    texts = {"803-34": "주 차단기를 내린다."}
    payload = make(source_text=texts.get).result_payload(answer(sources=[SRC1, SRC2, SRC3]), view(db_stale=True))
    assert payload["place_label"] == "서버 답변"
    assert payload["meta_text"] == "DB v57 · 11-11 09:20"   # 서버 DB 버전이 단말기와 같으면 그 버전을 받은 시각
    assert payload["offline_notice"] is None and payload["stale_warning"] is None
    assert payload["failure_message"] is None and payload["abstain"] is None
    assert (payload["status"], payload["processed_by"], payload["operating_mode"]) == ("ANSWERED", "SERVER", "INTERNAL")
    labels = [s["label"] for s in payload["sources"]]
    assert labels == ["[1] MEP-803A 운용교범 v2 p.34", "[2] 같은 문서 p.35", "[3] 점검 매뉴얼 v3 p.12"]
    first, second, third = payload["sources"]
    assert (first["title"], first["sub"], first["text"]) == ("[1] MEP-803A 운용교범 v2", "p.34 · §비상 정지",
                                                             "주 차단기를 내린다.")
    assert (second["title"], second["sub"], second["text"]) == ("[2] MEP-803A 운용교범 v2", "p.35", None)
    assert third["title"] == "[3] 점검 매뉴얼 v3"           # 'v'가 이미 붙은 버전은 그대로
    assert first["chunk_id"] == "803-34" and first["no"] == 1


def test_server_answer_meta_without_matching_device_db():
    ep = make()
    # 서버 DB가 더 새것이면 단말기 동기화 시각을 붙이지 않는다(서버 DB의 시각처럼 보이므로)
    assert ep.result_payload(answer(), view(db_version=56))["meta_text"] == "DB v57"
    assert ep.result_payload(answer(), view(synced_at=None))["meta_text"] == "DB v57"
    assert ep.result_payload(answer(), view(settings_ok=False))["meta_text"] == "DB v57"
    assert ep.result_payload(answer(), None)["meta_text"] == "DB v57"


def test_offline_answer_payload_with_stale_db():
    payload = make().result_payload(answer(ProcessedBy.DEVICE, sources=[SRC1]),
                                    view(synced_at=OLD, db_stale=True, operating_mode=OperatingMode.OFFLINE))
    assert payload["place_label"] == "오프라인 답변"
    assert payload["meta_text"] == "DB v57 · 11-03 09:20"   # 단말기 시간대(KST), 시안 그림 2와 같은 모양
    assert payload["offline_notice"] == "단말기에 저장된 문서로 답했습니다. 연결되면 서버에서 다시 확인합니다."
    assert payload["stale_warning"] == "8일 전에 동기화한 문서로 답했습니다"


def test_offline_answer_not_stale_and_unknown_sync_time():
    ep = make()
    fresh = ep.result_payload(answer(ProcessedBy.DEVICE), view())
    assert fresh["meta_text"] == "DB v57 · 11-11 09:20" and fresh["stale_warning"] is None
    unknown = ep.result_payload(answer(ProcessedBy.DEVICE), view(synced_at=None, db_stale=True))
    assert unknown["meta_text"] == "DB v57"
    assert unknown["stale_warning"] == "동기화 시각을 확인할 수 없는 문서로 답했습니다"
    clock_behind = make(now=lambda: SYNCED - timedelta(hours=1)).result_payload(
        answer(ProcessedBy.DEVICE), view(db_stale=True))
    assert clock_behind["stale_warning"] == "동기화 시각을 확인할 수 없는 문서로 답했습니다"


def test_offline_answer_without_status_snapshot():
    for at in (None, view(settings_ok=False, db_stale=False, synced_at=None)):
        payload = make().result_payload(answer(ProcessedBy.DEVICE), at)
        assert payload["meta_text"] == "DB v57" and payload["stale_warning"] is None
        assert payload["offline_notice"] is not None


def test_source_lookup_failure_is_logged_once(caplog):
    def broken(chunk_id):
        raise sqlite3.OperationalError("database is locked")

    ep = make(source_text=broken)
    caplog.set_level(logging.WARNING)
    for _ in range(2):
        payload = ep.result_payload(answer(sources=[SRC1, SRC2]))
        assert [s["text"] for s in payload["sources"]] == [None, None]
    assert sum("원문을 찾지 못했습니다" in r.message for r in caplog.records) == 1


def test_source_lookup_uses_batch_once_per_bubble():
    # ISS-133: many()가 있으면 말풍선 하나의 출처를 한 번에 찾는다(중복 없이, 근거 본문이 있는 chunk는 빼고)
    class Lookup:
        def __init__(self):
            self.batches, self.singles = [], []

        def __call__(self, chunk_id):
            self.singles.append(chunk_id)
            return "하나씩"

        def many(self, chunk_ids):
            self.batches.append(list(chunk_ids))
            return {"803-34": "본문 34", "x-12": "", "803-35": 35, "other": "묻지 않은 것"}

    lookup = Lookup()
    payload = make(source_text=lookup).result_payload(answer(sources=[SRC1, SRC2, SRC3, SRC1]))
    assert lookup.batches == [["803-34", "803-35", "x-12"]] and lookup.singles == []
    assert [s["text"] for s in payload["sources"]] == ["본문 34", None, None, "본문 34"]


def test_source_lookup_stops_after_first_failure():
    # many()가 없는 조회 함수: 예외가 나면 나머지 출처는 찾지 않는다(같은 원인으로 출처마다 기다리지 않게)
    calls = []

    def slow_then_broken(chunk_id):
        calls.append(chunk_id)
        raise TimeoutError("잠금 대기 초과")

    payload = make(source_text=slow_then_broken).result_payload(answer(sources=[SRC1, SRC2, SRC3]))
    assert calls == ["803-34"] and [s["text"] for s in payload["sources"]] == [None, None, None]


def test_source_lookup_keeps_texts_found_before_failure():
    def first_only(chunk_id):
        if chunk_id == "803-34":
            return "본문 34"
        raise sqlite3.OperationalError("database is locked")

    payload = make(source_text=first_only).result_payload(answer(sources=[SRC1, SRC2, SRC3]))
    assert [s["text"] for s in payload["sources"]] == ["본문 34", None, None]


def test_source_lookup_timeout_is_info_and_does_not_hide_later_errors(caplog):
    # 정리 중의 잠금 대기 초과는 예상된 상황이라 INFO. 경고 한 번을 먼저 써 버려 나중의 진짜 오류가 묻히면 안 된다
    errors = [TimeoutError("잠금 대기 초과"), TimeoutError("잠금 대기 초과"), RuntimeError("Chroma 오류"),
              RuntimeError("Chroma 오류"), sqlite3.OperationalError("database is locked")]

    def broken(chunk_id):
        raise errors.pop(0)

    ep = make(source_text=broken)
    caplog.set_level(logging.INFO)
    for _ in range(5):
        ep.result_payload(answer(sources=[SRC1]))
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING and "원문을 찾지 못했습니다" in r.message]
    infos = [r for r in caplog.records if r.levelno == logging.INFO and "원문을 읽지 못했습니다" in r.message]
    assert len(infos) == 2 and len(warnings) == 2            # RuntimeError 한 번, OperationalError 한 번
    assert {r.exc_info[0] for r in warnings} == {RuntimeError, sqlite3.OperationalError}


def test_source_lookup_waits_once_per_bubble_while_cleanup_holds_lock(connect):
    # 필수(교차 검토): 정리(purge)가 쓰기 잠금을 쥔 동안 출처 10개짜리 답변을 열어도 응답은 잠금 대기 한 번(wait_s)만 늦는다
    import threading
    import time

    import numpy as np

    from ondevice_rag.device.sync.index_lock import IndexLock
    from ondevice_rag.device.ui.source_text_lookup import SourceTextLookup
    from ondevice_rag.ragcore.domain.objects import ChunkRecord

    from .fake_vector_store import FakeVectorStore

    store = FakeVectorStore()
    ids = [f"7-{i:05d}" for i in range(10)]
    store.add_chunks([ChunkRecord(chunk_id=cid, doc_id=7, doc_name="운용교범", version="2", page=i + 1, section="s",
                                  access_level=1, equipment="공통", text=f"본문 {i}", chunk_seq=i)
                      for i, cid in enumerate(ids)], np.eye(10, 4, dtype=np.float32), "chunks_57_x")
    with connect() as conn:
        DeviceSettingsRepository().set(conn, "active_collection", "chunks_57_x")
    lock = IndexLock()
    ep = make(source_text=SourceTextLookup(store, connect, lock, wait_s=0.2))
    many = answer(sources=[SourceRef(i + 1, "운용교범", "2", i + 1, "s", cid) for i, cid in enumerate(ids)])
    held, release = threading.Event(), threading.Event()

    def cleanup():
        with lock.writing():
            held.set()
            release.wait(10)

    thread = threading.Thread(target=cleanup)
    thread.start()
    try:
        assert held.wait(5)
        started = time.monotonic()
        payload = ep.result_payload(many)
        elapsed = time.monotonic() - started
    finally:
        release.set()
        thread.join(5)
    assert [s["text"] for s in payload["sources"]] == [None] * 10
    assert elapsed < 1.0, elapsed                            # 출처마다 기다리면 10 × 0.2초 = 2초
    assert [s["text"] for s in ep.result_payload(many)["sources"]] == [f"본문 {i}" for i in range(10)]


@pytest.mark.parametrize("found", ["", None, b"bytes", 3])
def test_source_lookup_non_text_is_missing(found):
    payload = make(source_text=lambda cid: found).result_payload(answer(sources=[SRC1]))
    assert payload["sources"][0]["text"] is None


def test_failed_result_payload():
    failed = QueryResult(query_id="f", status=QueryStatus.FAILED, processing_mode=FinalProcessingMode.ERROR,
                         processed_by=ProcessedBy.DEVICE, operating_mode=OperatingMode.OFFLINE, db_version=0)
    payload = make().result_payload(failed, view())
    assert payload["failure_message"] == "답변을 만들지 못했습니다. 다시 질문해 주세요."
    assert payload["offline_notice"] is None and payload["stale_warning"] is None


def test_abstained_without_notice_is_shown_as_failure():
    payload = make().result_payload(answer(status=QueryStatus.ABSTAINED))
    assert payload["abstain"] is None and payload["failure_message"] == "답변을 만들지 못했습니다. 다시 질문해 주세요."


# ---------------------------------------------------------------- 보류 안내 말풍선 (SCR-D04, I-39)

def test_value_conflict_payload():
    notice = AbstainNotice(
        reason=AbstainReason.VALUE_CONFLICT,
        message="문서 간 내용이 다릅니다(A 문서: 30초 / B 문서: 60초). 관리자 확인이 필요합니다.",
        next_action="충돌 문서의 출처 표시",
        conflicts=(ValueConflict("대기 시간", (
            ConflictingValue("MEP-803A 운용교범", "2", 30.0, "초", "803-34"),
            ConflictingValue("점검 매뉴얼", "3", 62.5, "kPa", "x-12"),
            ConflictingValue("없는 문서", "1", 7.0, "°C", "없음"))),))
    payload = make().result_payload(answer(status=QueryStatus.ABSTAINED, abstain=notice, sources=[SRC1, SRC3]))
    a = payload["abstain"]
    assert a["reason"] == "VALUE_CONFLICT" and a["warn"] is True
    assert a["message"].startswith("문서 간 내용이 다릅니다")
    # 시안: 첫 문장만 주황 굵은 글씨, '관리자 확인이 필요합니다.'는 보통 글씨
    assert (a["headline"], a["detail"]) == ("문서 간 내용이 다릅니다(A 문서: 30초 / B 문서: 60초).", "관리자 확인이 필요합니다.")
    assert a["next_action_text"] is None              # 화면에 대한 지시는 문장으로 보이지 않는다(ISS-134)
    assert a["conflicts"] == [{"term": "대기 시간", "values": [
        {"label": "MEP-803A 운용교범 v2 · p.34", "value_text": "30초", "chunk_id": "803-34"},
        {"label": "점검 매뉴얼 v3 · p.12", "value_text": "62.5kPa", "chunk_id": "x-12"},
        {"label": "없는 문서 v1", "value_text": "7°C", "chunk_id": "없음"},
    ]}]
    assert [s["label"] for s in payload["sources"]] == ["[1] MEP-803A 운용교범 v2 p.34", "[3] 점검 매뉴얼 v3 p.12"]


def test_equipment_ambiguous_payload():
    notice = AbstainNotice(AbstainReason.EQUIPMENT_AMBIGUOUS, "어떤 장비인지 선택해 주세요.", "장비 후보 버튼",
                           equipment_candidates=("MEP-803A", "MEP-806B"))
    a = make().result_payload(answer(status=QueryStatus.ABSTAINED, abstain=notice))["abstain"]
    assert a["equipment_candidates"] == ["MEP-803A", "MEP-806B"]
    assert a["warn"] is False and a["next_action_text"] is None and a["conflicts"] == []


@pytest.mark.parametrize("reason, text", [
    (AbstainReason.NO_RESULT, "질문을 바꾸거나 관리자에게 문서 등록을 요청해 주세요."),
    (AbstainReason.LOW_CONFIDENCE, "장비명과 상황을 넣어 다시 질문해 주세요."),
])
def test_sentence_next_actions(reason, text):
    notice = AbstainNotice(reason, "메시지", "다음 행동")
    a = make().result_payload(answer(status=QueryStatus.ABSTAINED, abstain=notice))["abstain"]
    assert a["next_action_text"] == text and a["warn"] is False


def test_offline_abstain_uses_evidence_text_first():
    # 단말기 보류 안내는 출처 대신 근거 chunk(본문 포함)를 담아 온다. 본문은 찾지 않고 그것을 쓴다
    notice = AbstainNotice(AbstainReason.OFFLINE_UNCERTAIN, "답변을 확신할 수 없습니다. 아래 원문을 확인하세요.", "",
                           evidence=(chunk("803-34", 34, "근거 본문 1"), chunk("803-35", 35, "근거 본문 2")))
    looked: list[str] = []
    ep = make(source_text=lambda cid: looked.append(cid) or "찾은 본문")
    payload = ep.result_payload(answer(ProcessedBy.DEVICE, status=QueryStatus.ABSTAINED, abstain=notice), view())
    assert [(s["label"], s["text"]) for s in payload["sources"]] == [
        ("[1] MEP-803A 운용교범 v2 p.34", "근거 본문 1"), ("[2] 같은 문서 p.35", "근거 본문 2")]
    assert looked == []
    assert payload["abstain"]["warn"] is True
    assert payload["offline_notice"] is None           # 오프라인 안내는 답변에만


# ---------------------------------------------------------------- GET /ui/status (I-27)

def test_status_payload_normal():
    body = make(sync=FakeSync()).get_status().body
    assert body["mode_label"] == "내부망" and body["operating_mode"] == "INTERNAL"
    assert body["resource_label"] == "자원 좋음" and body["resource_level"] == "GOOD"
    assert body["meta_text"] == "권한 등급 2 · DB v57 · 마지막 동기화 11-11 09:20"
    assert body["synced_at"] == "2026-11-11T00:20:00+00:00"
    assert body["stale_banner"] is None and body["stale_days"] is None and body["db_stale"] is False
    assert body["device_notice"] is None and body["device_status"] == "ACTIVE"
    assert body["offline_locked"] is False and body["reachable"] is True and body["settings_ok"] is True
    assert body["token_rejected"] is False and body["link_banner"] is None
    assert body["query_busy"] is False and body["unread_count"] is None
    epoch = body["sync"].pop("epoch")
    assert body["sync"] == {"available": True, "running": False, "stage": "IDLE", "fraction": None, "text": None,
                            "seq": 0, "event": None}
    assert isinstance(epoch, str) and len(epoch) == 32


@pytest.mark.parametrize("reachable", [True, False])
def test_status_link_banner_when_token_rejected(reachable):
    # 연결 끊김 판정 전(reachable=True)과 뒤(False) 모두 같은 안내다
    body = make(presenter=FakePresenter(view(token_rejected=True, reachable=reachable))).get_status().body
    assert body["token_rejected"] is True and body["link_banner"] == u.LINK_BANNER_TOKEN_REJECTED
    assert "토큰" not in body["link_banner"] and "인증" in body["link_banner"]
    assert body["device_notice"] is None


def test_status_link_banner_before_first_sync_does_not_promise_local_documents():
    """ISS-154 ⑧: 첫 동기화 전(db_version 없음)에는 단말기에 문서가 없어 '저장된 문서로 답합니다'를 붙이지 않는다."""
    body = make(presenter=FakePresenter(view(token_rejected=True, db_version=None, synced_at=None))).get_status().body
    assert body["link_banner"] == u.LINK_BANNER_TOKEN_REJECTED_NO_DOCS
    assert "문서" not in body["link_banner"] and "인증 재설정" in body["link_banner"]
    assert u.LINK_BANNER_TOKEN_REJECTED.startswith(u.LINK_BANNER_TOKEN_REJECTED_NO_DOCS)


def test_token_rejected_messages_say_auth_not_token():
    # 화면에는 현장 작업자가 모르는 '토큰' 대신 '인증'이라고 쓴다(기대값에 상수를 그대로 쓰는 시험이 문구를 못 지킨다)
    for text in (u.LINK_BANNER_TOKEN_REJECTED, u.LINK_BANNER_TOKEN_REJECTED_NO_DOCS, u.SYNC_TOKEN_REJECTED):
        assert "토큰" not in text and "인증" in text and "관리자" in text


@pytest.mark.parametrize("v", [
    view(token_rejected=True, device_status=DeviceStatus.PENDING),
    view(token_rejected=True, device_status=DeviceStatus.SUSPENDED),
    view(token_rejected=True, offline_locked=True, operating_mode=OperatingMode.OFFLINE_LOCKED, reachable=False),
])
def test_status_link_banner_hidden_when_other_notice_or_locked(v):
    # 승인 대기·사용 중지 안내가 우선이고, 오프라인 고정 중에는 알릴 것이 없다. token_rejected 값은 그대로 전한다
    body = make(presenter=FakePresenter(v)).get_status().body
    assert body["link_banner"] is None and body["token_rejected"] is True


def test_status_link_banner_unknown_lock_still_shows():
    # 운용 모드를 몰라 offline_locked가 None이면 고정이라고 단정하지 않는다
    body = make(presenter=FakePresenter(view(token_rejected=True, offline_locked=None,
                                              operating_mode=None))).get_status().body
    assert body["link_banner"] == u.LINK_BANNER_TOKEN_REJECTED


@pytest.mark.parametrize("mode, label", [
    (OperatingMode.INTERNAL, "내부망"), (OperatingMode.OFFLINE, "오프라인"),
    (OperatingMode.OFFLINE_LOCKED, "오프라인 고정"), (None, None)])
def test_status_mode_labels(mode, label):
    body = make().status_payload(view(operating_mode=mode))
    assert body["mode_label"] == label
    assert body["operating_mode"] == (mode.value if mode else None)


@pytest.mark.parametrize("level, label", [
    (ResourceLevel.GOOD, "자원 좋음"), (ResourceLevel.NORMAL, "자원 보통"), (ResourceLevel.CRITICAL, "자원 위험"),
    (None, None)])
def test_status_resource_labels(level, label):
    assert make().status_payload(view(resource_level=level))["resource_label"] == label


def test_status_meta_and_banner_when_stale():
    body = make().status_payload(view(synced_at=OLD, db_stale=True))
    assert body["meta_text"] == "권한 등급 2 · DB v57 · 마지막 동기화 11-03 09:20 (8일 전)"
    assert body["stale_days"] == 8
    assert body["stale_banner"] == "마지막 동기화 후 8일이 지났습니다. 최신 문서가 아닐 수 있습니다"


def test_status_stale_without_sync_time():
    body = make().status_payload(view(synced_at=None, db_stale=True))
    assert body["meta_text"] == "권한 등급 2 · DB v57 · 마지막 동기화 -"
    assert body["stale_banner"] == "마지막 동기화 시각을 확인할 수 없습니다. 최신 문서가 아닐 수 있습니다"
    assert body["stale_days"] is None


def test_status_never_synced():
    body = make().status_payload(view(access_level=None, db_version=None, synced_at=None))
    assert body["meta_text"] == "권한 등급 - · DB - · 동기화 전"


def test_status_settings_unreadable_keeps_screen_values():
    body = make().status_payload(view(settings_ok=False, access_level=None, db_version=None, synced_at=None))
    assert body["meta_text"] is None and body["stale_banner"] is None


@pytest.mark.parametrize("status, kind, hint", [
    (DeviceStatus.PENDING, "warn", "승인 후 질문할 수 있습니다"),
    (DeviceStatus.SUSPENDED, "bad", "사용이 중지된 단말기입니다"),
])
def test_status_device_notice(status, kind, hint):
    notice = make().status_payload(view(device_status=status))["device_notice"]
    assert notice["kind"] == kind and notice["input_hint"] == hint and notice["title"] and notice["message"]


def test_status_notice_is_a_copy():
    body = make().status_payload(view(device_status=DeviceStatus.PENDING))
    body["device_notice"]["title"] = "바뀜"
    assert u.DEVICE_NOTICES[DeviceStatus.PENDING]["title"] == "승인 대기 중인 단말기입니다"


def test_status_query_busy_and_unread():
    worker = FakeWorker()
    worker.busy = True
    assert make(worker=worker).status_payload(view())["query_busy"] is True
    assert make(unread_count=lambda: 3).status_payload(view())["unread_count"] == 3


@pytest.mark.parametrize("count", [-1, True, 2.0, "3"])
def test_status_bad_unread_count_is_hidden(count):
    assert make(unread_count=lambda: count).status_payload(view())["unread_count"] is None


def test_status_unread_failure_is_hidden(caplog):
    def broken():
        raise sqlite3.OperationalError("locked")

    assert make(unread_count=broken).status_payload(view())["unread_count"] is None
    assert any("알림 건수" in r.message for r in caplog.records)


# ---------------------------------------------------------------- 동기화 진행·안내 (I-29, D-23)

def test_sync_unavailable_payload():
    body = make().status_payload(view())["sync"]
    assert body["available"] is False and body["running"] is False


def test_sync_progress_failure_payload(caplog):
    sync = FakeSync()
    ep = make(sync=sync)
    sync.fail_progress = True
    assert ep.status_payload(view())["sync"]["available"] is False


@pytest.mark.parametrize("progress, text, fraction", [
    (SyncProgress(stage=SyncStage.STAGING, docs_done=3, docs_total=5, received_chunks=62, total_chunks=100),
     "동기화 중… 문서 5개 중 3개", 0.62),
    (SyncProgress(stage=SyncStage.STAGING, full_resync=True, docs_done=1, docs_total=4, received_chunks=1,
                  total_chunks=4), "전체 문서를 다시 받는 중… 문서 4개 중 1개", 0.25),
    (SyncProgress(stage=SyncStage.STAGING), "동기화 중…", None),
    (SyncProgress(stage=SyncStage.CLEANUP), "동기화 준비 중…", None),
    (SyncProgress(stage=SyncStage.PLANNING), "동기화 준비 중…", None),
    (SyncProgress(stage=SyncStage.RULES), "새 문서로 바꾸는 중…", None),
    (SyncProgress(stage=SyncStage.SWITCHING), "새 문서로 바꾸는 중…", None),
    (SyncProgress(stage=SyncStage.PURGING), "새 문서로 바꾸는 중…", None),
    (SyncProgress(stage=SyncStage.REPORTING), "동기화 마무리 중…", None),
])
def test_sync_running_payload(progress, text, fraction):
    body = make(sync=FakeSync(progress)).status_payload(view())["sync"]
    assert body["running"] is True and body["text"] == text and body["fraction"] == fraction
    assert body["stage"] == progress.stage.value


def summary(*, db=58, level=3, previous=2) -> SyncSummary:
    return SyncSummary(full_resync=False, added=1, removed=0, doc_count=12, db_version=db, applied_level=level,
                       previous_applied_level=previous, rules_version=None, purge_failed=False,
                       integrity_damaged_after=None, reported=True)


def test_sync_events_count_new_results_only():
    first = summary(db=57, level=2, previous=None)
    sync = FakeSync(SyncProgress(last_summary=first))
    ep = make(sync=sync)
    assert ep.status_payload(view())["sync"]["seq"] == 0          # 시작 전 결과는 안내하지 않는다

    sync.p = SyncProgress(last_summary=summary())                   # 동기화 성공, 등급 2 → 3
    s = ep.status_payload(view())["sync"]
    assert s["seq"] == 1
    assert s["event"] == {"kind": "done", "text": "동기화를 마쳤습니다 · DB v58 · 추가 1건, 삭제 0건",
                          "level_text": "권한 등급이 2에서 3으로 바뀌었습니다"}
    assert ep.status_payload(view())["sync"]["seq"] == 1            # 같은 결과를 다시 읽어도 그대로

    sync.p = replace(sync.p, stage=SyncStage.PLANNING)              # 다음 동기화가 진행 중(같은 결과 객체)
    assert ep.status_payload(view())["sync"]["seq"] == 1

    error = "동기화 실패(STAGING): ServerTimeout: x"
    sync.p = SyncProgress(last_summary=sync.p.last_summary, last_error=fresh_text(error))
    s = ep.status_payload(view())["sync"]
    assert s["seq"] == 2 and s["event"] == {"kind": "failed", "text": "동기화하지 못했습니다. 잠시 뒤 다시 시도해 주세요.",
                                            "level_text": None}

    sync.p = replace(sync.p, stage=SyncStage.CLEANUP)               # 다시 시도 중: 실패 문구는 같은 객체로 남는다
    assert ep.status_payload(view())["sync"]["seq"] == 2

    sync.p = SyncProgress(last_summary=sync.p.last_summary, last_error=fresh_text(error))
    assert ep.status_payload(view())["sync"]["seq"] == 3            # 같은 내용이어도 새로 실패했다

    sync.p = SyncProgress(last_summary=summary(level=3, previous=3))
    s = ep.status_payload(view())["sync"]
    assert s["seq"] == 4 and s["event"]["level_text"] is None       # 등급이 그대로면 안내하지 않는다


@pytest.mark.parametrize("previous, new, text", [
    (2, 1, "권한 등급이 2에서 1로 바뀌었습니다"),
    (1, 6, "권한 등급이 1에서 6으로 바뀌었습니다"),
    (3, 10, "권한 등급이 3에서 10으로 바뀌었습니다"),
    (4, 2, "권한 등급이 4에서 2로 바뀌었습니다"),
])
def test_level_change_particle(previous, new, text):
    sync = FakeSync()
    ep = make(sync=sync)
    sync.p = SyncProgress(last_summary=summary(level=new, previous=previous))
    assert ep.status_payload(view())["sync"]["event"]["level_text"] == text


def test_success_then_failure_between_reads_reports_failure():
    # 화면이 두 번 읽는 사이에 성공(등급 2 → 3)과 실패가 모두 있었다. 마지막 결과는 실패이고, 등급 안내는 함께 보낸다
    sync = FakeSync()
    ep = make(sync=sync)
    sync.p = SyncProgress(last_summary=summary(), last_error=fresh_text("동기화 실패(PLANNING): x"))
    s = ep.status_payload(view())["sync"]
    assert s["seq"] == 1
    assert s["event"] == {"kind": "failed", "text": "동기화하지 못했습니다. 잠시 뒤 다시 시도해 주세요.",
                          "level_text": "권한 등급이 2에서 3으로 바뀌었습니다"}


def test_sync_epoch_is_per_process():
    sync = FakeSync()
    a, b = make(sync=sync), make(sync=sync)
    first = a.status_payload(view())["sync"]["epoch"]
    assert a.status_payload(view())["sync"]["epoch"] == first      # 같은 앱 프로세스 안에서는 그대로
    assert b.status_payload(view())["sync"]["epoch"] != first      # 앱을 다시 시작하면 바뀐다
    assert make().status_payload(view())["sync"]["epoch"]          # 동기화를 쓸 수 없을 때도 보낸다


def test_equal_summaries_from_two_syncs_are_two_events():
    # 바뀐 문서가 없는 동기화를 두 번 하면 값이 같은 요약이 두 번 온다. 둘 다 완료 안내를 띄워야 한다
    sync = FakeSync()
    ep = make(sync=sync)
    sync.p = SyncProgress(last_summary=summary(previous=3))
    assert ep.status_payload(view())["sync"]["seq"] == 1
    again = summary(previous=3)
    assert again == sync.p.last_summary and again is not sync.p.last_summary
    sync.p = SyncProgress(last_summary=again)
    assert ep.status_payload(view())["sync"]["seq"] == 2


def test_first_sync_has_no_level_notice():
    sync = FakeSync()
    ep = make(sync=sync)
    sync.p = SyncProgress(last_summary=summary(previous=None))
    assert ep.status_payload(view())["sync"]["event"]["level_text"] is None


# ---------------------------------------------------------------- POST /ui/offline-lock (I-28)

def stored_lock(connect) -> str | None:
    with connect() as conn:
        return DeviceSettingsRepository().get(conn, "offline_locked")


@pytest.mark.parametrize("body", [None, {}, {"locked": "true"}, {"locked": 1}, {"locked": None}, [True]])
def test_offline_lock_validates_body(body):
    monitor = FakeMonitor()
    r = make(monitor=monitor).post_offline_lock(body)
    assert (r.status, r.body["code"]) == (400, "BAD_REQUEST")
    assert monitor.calls == []


def test_offline_lock_on_writes_then_pauses(connect):
    monitor = FakeMonitor()
    r = make(monitor=monitor, connect=connect).post_offline_lock({"locked": True})
    assert (r.status, r.body) == (200, {"offline_locked": True, "message": "오프라인 모드를 고정했습니다"})
    assert stored_lock(connect) == "1" and monitor.calls == ["pause"]


def test_offline_lock_off_writes_then_starts(connect):
    monitor = FakeMonitor()
    ep = make(monitor=monitor, connect=connect)
    ep.post_offline_lock({"locked": True})
    r = ep.post_offline_lock({"locked": False})
    assert (r.status, r.body) == (200, {"offline_locked": False, "message": "오프라인 모드 고정을 풀었습니다"})
    assert stored_lock(connect) == "0" and monitor.calls == ["pause", "start"]


def test_offline_lock_write_failure_leaves_monitor(caplog):
    @contextmanager
    def locked_db():
        raise sqlite3.OperationalError("database is locked")
        yield

    monitor = FakeMonitor()
    r = make(monitor=monitor, connect=locked_db).post_offline_lock({"locked": True})
    assert (r.status, r.body["code"]) == (503, "SETTINGS_WRITE_FAILED")
    assert monitor.calls == []


def test_offline_unlock_start_failure_restores_lock(connect):
    monitor = FakeMonitor()
    ep = make(monitor=monitor, connect=connect)
    ep.post_offline_lock({"locked": True})
    monitor.fail_start = True
    r = ep.post_offline_lock({"locked": False})
    assert (r.status, r.body["code"]) == (500, "MONITOR_START_FAILED")
    assert stored_lock(connect) == "1"               # 자물쇠 표시와 실제 동작이 어긋나지 않게 되돌린다


def test_offline_lock_pause_failure_keeps_lock(connect):
    monitor = FakeMonitor()
    monitor.fail_pause = True
    r = make(monitor=monitor, connect=connect).post_offline_lock({"locked": True})
    assert (r.status, r.body["code"]) == (500, "MONITOR_PAUSE_FAILED")
    assert r.body["offline_locked"] is True             # 자물쇠는 잠긴 채로 보이고
    assert "다시 눌러" not in r.body["message"]          # 다시 누르면 풀리므로 그렇게 안내하지 않는다
    assert stored_lock(connect) == "1"


@pytest.mark.parametrize("locked", [True, False])
def test_offline_lock_refused_while_query_running(locked):
    # ISS-137: 운용 모드는 질문을 시작할 때 정하므로, 처리 중에 고정을 바꾸면 그 질문은 끝날 때까지 서버와 통신한다.
    # 그래서 처리 중에는 켜기·끄기 모두 거절하고 아무것도 쓰지 않는다(connect=no_db: DB를 열면 시험이 실패한다)
    worker, monitor = FakeWorker(), FakeMonitor()
    worker.busy = True
    r = make(worker=worker, monitor=monitor).post_offline_lock({"locked": locked})
    assert (r.status, r.body["code"]) == (409, "QUERY_BUSY")
    assert r.body["message"] == "질문을 처리하는 중에는 오프라인 모드 고정을 바꿀 수 없습니다. 답변이 끝난 뒤 눌러 주세요."
    assert monitor.calls == [] and worker.holds == [False]


def test_offline_lock_accepts_once_query_finished(connect):
    worker, monitor = FakeWorker(), FakeMonitor()
    ep = make(worker=worker, monitor=monitor, connect=connect)
    worker.busy = True
    assert ep.post_offline_lock({"locked": True}).status == 409
    worker.busy = False
    assert ep.post_offline_lock({"locked": True}).status == 200
    assert stored_lock(connect) == "1" and monitor.calls == ["pause"] and worker.holds == [False, True]


@pytest.mark.parametrize("hook", ["connect", "pause", "start"])
def test_offline_lock_holds_new_questions_while_switching(connect, hook):
    # 확인부터 쓰기·pause·start까지 새 질문을 받지 않는다. 확인과 commit 사이에 받으면 그 질문이 바뀌기 전 고정 값으로
    # 운용 모드를 정할 수 있다(ISS-137). 실제 QueryWorker로 commit 전(connect)·pause·start에서 각각 질문을 넣어 본다
    class Coordinator:
        def __init__(self) -> None:
            self.progress = QueryProgress()

        def ask(self, question):
            return answer()

        def cancel(self) -> None:
            pass

    worker = QueryWorker(Coordinator(), thread_factory=lambda **kw: type("T", (), {"start": lambda self: None})())
    seen: list[str] = []

    def try_ask() -> None:
        try:
            worker.submit("고정을 바꾸는 중에 들어온 질문")
        except QueryHeld:
            seen.append("held")

    @contextmanager
    def connect_hooked():
        if hook == "connect":
            try_ask()                          # 고정 값을 commit하기 전
        with connect() as conn:
            yield conn

    class Monitor(FakeMonitor):
        def pause(self) -> None:
            if hook == "pause":
                try_ask()
            super().pause()

        def start(self) -> None:
            if hook == "start":
                try_ask()
            super().start()

    if hook == "start":                        # 풀기를 보려면 먼저 고정한다
        assert make(worker=worker, connect=connect).post_offline_lock({"locked": True}).status == 200
    r = make(worker=worker, monitor=Monitor(), connect=connect_hooked).post_offline_lock({"locked": hook != "start"})
    assert r.status == 200 and seen == ["held"]
    assert len(worker.submit("고정을 바꾼 뒤의 질문")) == 32      # 끝나면 다시 받는다


# ---------------------------------------------------------------- POST /ui/sync (I-29)

def test_sync_request_accepted():
    sync = FakeSync()
    r = make(sync=sync).post_sync()
    assert (r.status, r.body) == (202, {"accepted": True})
    assert sync.requests == [SyncTrigger.MANUAL]


@pytest.mark.parametrize("v, code, message", [
    (view(offline_locked=True, operating_mode=OperatingMode.OFFLINE_LOCKED, reachable=False), "OFFLINE_LOCKED",
     "오프라인 모드 고정을 풀면 동기화할 수 있습니다."),
    (view(device_status=DeviceStatus.PENDING), "DEVICE_NOT_ACTIVE", "승인 후 동기화할 수 있습니다."),
    (view(device_status=DeviceStatus.SUSPENDED), "DEVICE_NOT_ACTIVE", "사용이 중지된 단말기입니다."),
    (view(reachable=False, operating_mode=OperatingMode.OFFLINE), "SERVER_UNREACHABLE",
     "서버에 연결되지 않아 동기화할 수 없습니다."),
    # 거절 뒤 연결 끊김 판정이 나도(reachable=False) 원인은 인증이다
    (view(token_rejected=True), "TOKEN_REJECTED", u.SYNC_TOKEN_REJECTED),
    (view(token_rejected=True, reachable=False, operating_mode=OperatingMode.OFFLINE), "TOKEN_REJECTED",
     u.SYNC_TOKEN_REJECTED),
    # 고정·단말기 상태가 먼저다
    (view(token_rejected=True, offline_locked=True, operating_mode=OperatingMode.OFFLINE_LOCKED), "OFFLINE_LOCKED",
     "오프라인 모드 고정을 풀면 동기화할 수 있습니다."),
    (view(token_rejected=True, device_status=DeviceStatus.SUSPENDED), "DEVICE_NOT_ACTIVE", "사용이 중지된 단말기입니다."),
])
def test_sync_request_refused_with_reason(v, code, message):
    sync = FakeSync()
    r = make(sync=sync, presenter=FakePresenter(v)).post_sync()
    assert (r.status, r.body) == (409, {"code": code, "message": message})
    assert sync.requests == []


def test_sync_request_while_running():
    sync = FakeSync(SyncProgress(stage=SyncStage.STAGING))
    r = make(sync=sync).post_sync()
    assert (r.status, r.body["code"]) == (409, "SYNC_RUNNING") and sync.requests == []


def test_sync_unavailable_and_request_failure():
    assert make().post_sync().status == 503
    sync = FakeSync()
    sync.fail_request = True
    assert make(sync=sync).post_sync().status == 500


# ---------------------------------------------------------------- 문구 도우미

@pytest.mark.parametrize("message, head, rest", [
    ("어떤 장비인지 선택해 주세요.", "어떤 장비인지 선택해 주세요.", None),
    ("답변을 확신할 수 없습니다. 아래 원문을 확인하세요.", "답변을 확신할 수 없습니다.", "아래 원문을 확인하세요."),
    ("하나. 둘. 셋.", "하나.", "둘. 셋."),
    ("  끝에 공백.  ", "끝에 공백.", None),
    ("v1.2 문서와 다릅니다", "v1.2 문서와 다릅니다", None),      # 숫자 사이의 점은 문장 끝이 아니다
    ("문서 간 내용이 다릅니다(운용교범 Vol. 2: 30초 / 점검 매뉴얼: 60초). 관리자 확인이 필요합니다.",
     "문서 간 내용이 다릅니다(운용교범 Vol. 2: 30초 / 점검 매뉴얼: 60초).", "관리자 확인이 필요합니다."),  # 괄호 안은 나누지 않는다
    ("문서(가. 나) 다름. 확인", "문서(가. 나) 다름.", "확인"),
    ("Vol. 2 문서를 보세요. 다음", "Vol. 2 문서를 보세요.", "다음"),   # 마침표 뒤가 숫자면 번호로 본다
    ("닫는 괄호만) 있음. 다음", "닫는 괄호만) 있음.", "다음"),
    ("끝.", "끝.", None),
    ("", "", None),
])
def test_split_first_sentence(message, head, rest):
    assert u.split_first_sentence(message) == (head, rest)


@pytest.mark.parametrize("value, unit, text", [
    (30.0, "초", "30초"), (0.25, "kPa", "0.25kPa"), (62.5, "°C", "62.5°C"), (1e7, "", "10000000"),
    (0.1 + 0.2, "", "0.3"), (float("nan"), "초", "nan초"), (float("inf"), "", "inf"), (5, "초", "5초"),
])
def test_format_value(value, unit, text):
    assert u.format_value(value, unit) == text


def test_router_needs_fastapi(monkeypatch):
    monkeypatch.setattr(u, "APIRouter", None)
    with pytest.raises(RuntimeError, match="FastAPI"):
        u.create_ui_router(make())
    with pytest.raises(RuntimeError, match="FastAPI"):
        u.mount_ui(object(), make())
