"""DeviceQueryCoordinator 시험 (체크리스트 D-17~D-20). 오프라인 이력은 실제 SQLite(schema.sql)에 쓴다."""
from __future__ import annotations

import logging
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from ondevice_rag.device.models import (
    DeviceNotActive,
    DeviceRejected,
    EmptyLocalIndex,
    ServerApiError,
    ServerTimeout,
    ServerUnreachable,
    TokenMissing,
)
from ondevice_rag.device.query.device_query_coordinator import (
    SERVER_UNAVAILABLE_NOTICE,
    SWITCH_NOTICE,
    TOKEN_MISSING_NOTICE,
    TOKEN_REJECTED_NOTICE,
    DeviceQueryCoordinator,
    QueryCancelled,
    is_token_rejected,
    result_from_body,
    server_cannot_answer,
)
from ondevice_rag.device.query.query_progress import QueryProgress
from ondevice_rag.device.storage.offline_history_repository import OfflineHistoryRepository
from ondevice_rag.device.sync.index_lock import IndexLock
from ondevice_rag.ragcore.domain.api_schemas import (
    AbstainBody,
    QueryJobResponse,
    QueryResultBody,
    QuerySubmitResponse,
)
from ondevice_rag.ragcore.domain.enums import (
    AbstainReason,
    DeviceStatus,
    ErrorCode,
    FinalProcessingMode,
    OperatingMode,
    ProcessedBy,
    QueryJobStatus,
    QueryStatus,
    ResourceLevel,
    RiskLevel,
)
from ondevice_rag.ragcore.domain.exceptions import GenerationCancelled
from ondevice_rag.ragcore.domain.objects import (
    AbstainNotice,
    QueryResult,
    ResourceSnapshot,
    RetrievedChunk,
    SearchScope,
    SourceRef,
)

KST = timezone(timedelta(hours=9))
ASKED = datetime(2026, 11, 12, 9, 30, tzinfo=KST)
SOURCE = SourceRef(no=1, doc_name="MEP-803A 운용교범", version="2", page=34, section="비상 정지", chunk_id="12-00034")
RESOURCE = ResourceSnapshot(cpu_percent=20.0, ram_percent=40.0, cpu_temp_c=50.0, level=ResourceLevel.GOOD,
                            measured_at=ASKED)


def scope(doc_ids=(1, 2), access_level=2) -> SearchScope:
    return SearchScope(access_level=access_level, doc_ids=frozenset(doc_ids), latest_doc_ids=frozenset(doc_ids),
                       collection="chunks_57_x", db_version=57, doc_versions={d: "1" for d in doc_ids})


def device_result(status=QueryStatus.ANSWERED, **kw) -> QueryResult:
    values = dict(query_id="dev-1", status=status, processing_mode=FinalProcessingMode.NORMAL,
                  processed_by=ProcessedBy.DEVICE, operating_mode=OperatingMode.INTERNAL,   # 파이프라인 기본값
                  db_version=57)
    if status is QueryStatus.ANSWERED:
        values.update(answer="1. 주 차단기를 내린다 [1]", sources=(SOURCE,))
    elif status is QueryStatus.ABSTAINED:
        values.update(processing_mode=FinalProcessingMode.ABSTAIN,
                      abstain=AbstainNotice(reason=AbstainReason.LOW_CONFIDENCE, message="신뢰도가 낮습니다",
                                            next_action="다시 질문"))
    else:
        values.update(processing_mode=FinalProcessingMode.ERROR)
    values.update(kw)
    return QueryResult(**values)


def server_body(**kw) -> QueryResultBody:
    values = dict(query_id="srv-1", status=QueryStatus.ANSWERED, processed_by=ProcessedBy.SERVER,
                  operating_mode=OperatingMode.INTERNAL, db_version=58, processing_mode=FinalProcessingMode.SAFE,
                  answer="서버 답", sources=[SOURCE])
    values.update(kw)
    return QueryResultBody(**values)


RUNNING = QueryJobResponse(status=QueryJobStatus.RUNNING, stage="retrieve_1")


def done(body=None) -> QueryJobResponse:
    return QueryJobResponse(status=QueryJobStatus.DONE, stage="answer_check", result=body or server_body())


# ---------------------------------------------------------------- 가짜 객체

class FakeSettings:
    def __init__(self, status=DeviceStatus.ACTIVE, db_version=57):
        self.device_status = status
        self.db_version = db_version

    @property
    def applied_level(self):
        # 등급은 index.current_scope_at_applied_level()이 범위와 함께 읽는다. 따로 읽으면 두 읽기 사이에
        # 등급 변경 커밋이 끼어 이력의 등급이 범위와 어긋날 수 있다(ISS-122)
        raise AssertionError("coordinator가 settings.applied_level을 따로 읽었다 (ISS-122)")


class FakeRuntime:
    """index를 붙이면 current_resource를 부를 때의 읽기 잠금 수를 적는다."""

    def __init__(self, mode=OperatingMode.OFFLINE, mode_error=None, resource_error=None, on_decide=None):
        self.mode = mode
        self.mode_error = mode_error
        self.resource_error = resource_error
        self.on_decide = on_decide
        self.index = None
        self.resource_calls = 0
        self.readers_at_resource = []

    def decide_operating_mode(self):
        if self.on_decide:
            self.on_decide()
        if self.mode_error:
            raise self.mode_error
        return self.mode

    def current_resource(self):
        self.resource_calls += 1
        if self.index is not None:
            self.readers_at_resource.append(self.index.index_lock.readers)
        if self.resource_error:
            raise self.resource_error
        return RESOURCE


class FakeServer:
    """polls: poll_query가 차례로 돌려줄 값(예외면 던짐, 마지막 값은 계속 반복).

    조회가 MAX_POLLS를 넘으면 AssertionError로 끝낸다(제한 시간 처리가 망가졌을 때 시험이 멈추지 않게)."""

    MAX_POLLS = 1000

    def __init__(self, polls=(RUNNING,), submit_error=None, cancel_error=None, on_poll=None, on_submit=None):
        self.polls = list(polls)
        self.submit_error = submit_error
        self.cancel_error = cancel_error
        self.on_poll = on_poll
        self.on_submit = on_submit
        self.submitted = []
        self.poll_count = 0
        self.cancelled = []
        self.poll_timeouts = []                           # poll_query에 넘어온 timeout(ISS-127)
        self.cancel_timeouts = []

    def submit_query(self, question, client_query_id):
        self.submitted.append((question, client_query_id))
        if self.on_submit:
            self.on_submit()
        if self.submit_error:
            raise self.submit_error
        return QuerySubmitResponse(job_id="job-1")

    def poll_query(self, job_id, *, timeout=None):
        assert job_id == "job-1"
        self.poll_timeouts.append(timeout)
        self.poll_count += 1
        if self.poll_count > self.MAX_POLLS:
            raise AssertionError("조회가 끝나지 않습니다(제한 시간 처리 확인)")
        if self.on_poll:
            self.on_poll(self.poll_count)
        item = self.polls.pop(0) if len(self.polls) > 1 else self.polls[0]
        if isinstance(item, Exception):
            raise item
        return item

    def cancel_query(self, job_id, *, timeout=None):
        self.cancelled.append(job_id)
        self.cancel_timeouts.append(timeout)
        if self.cancel_error:
            raise self.cancel_error


class FakeIndex:
    """no_level=True면 반영된 등급이 없는 것(첫 동기화 전)이라 current_scope_at_applied_level이 None을 돌려준다."""

    def __init__(self, result_scope=None, error=None, no_level=False):
        self.index_lock = IndexLock()
        self.result_scope = result_scope if result_scope is not None else scope()
        self.error = error
        self.no_level = no_level
        self.calls = []                                   # 부를 때의 읽기 잠금 수

    def current_scope_at_applied_level(self):
        self.calls.append(self.index_lock.readers)
        if self.error:
            raise self.error
        return None if self.no_level else self.result_scope


class FakePipeline:
    def __init__(self, index, result=None, error=None, on_run=None):
        self.index = index
        self.result = result if result is not None else device_result()
        self.error = error
        self.on_run = on_run
        self.calls = []

    def run(self, question, scope_, resource):
        self.calls.append((question, scope_, resource, self.index.index_lock.readers))
        if self.on_run:
            self.on_run()
        if self.error:
            raise self.error
        return self.result


class FakeClock:
    """부를 때마다 step초씩 간다."""

    def __init__(self, step=0.0):
        self.t = 0.0
        self.step = step

    def __call__(self):
        value = self.t
        self.t += self.step
        return value


def make(connect, *, mode=OperatingMode.OFFLINE, settings=None, server=None, index=None, pipeline=None,
         clock=None, poll=0.001, timeout=30.0, progress=None, runtime=None, device_id=None, lock_wait=60.0):
    index = index or FakeIndex()
    pipeline = pipeline or FakePipeline(index)
    runtime = runtime or FakeRuntime(mode)
    runtime.index = index
    c = DeviceQueryCoordinator(
        settings=settings or FakeSettings(), runtime=runtime, server=server or FakeServer(),
        index=index, pipeline=pipeline, history=OfflineHistoryRepository(), connect=connect,
        progress=progress, server_timeout_s=timeout, poll_interval_s=poll, clock=clock or FakeClock(),
        now=lambda: ASKED, device_id=device_id, index_lock_wait_s=lock_wait,
    )
    return c, index, pipeline


def history_rows(connect):
    with connect() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM offline_history ORDER BY asked_at")]


# ---------------------------------------------------------------- 단말기 상태 (D-17)

@pytest.mark.parametrize("status, expected", [
    (DeviceStatus.PENDING, DeviceStatus.PENDING),
    (DeviceStatus.SUSPENDED, DeviceStatus.SUSPENDED),
    (None, DeviceStatus.PENDING),                         # 아직 확인하지 못한 상태(ISS-006 ②)
])
def test_ACTIVE가_아니면_질문을_받지_않는다(connect, status, expected):
    server = FakeServer()
    c, index, pipeline = make(connect, mode=OperatingMode.INTERNAL, settings=FakeSettings(status), server=server)
    with pytest.raises(DeviceNotActive) as e:
        c.ask("질문")
    assert e.value.status is expected
    assert server.submitted == [] and index.calls == [] and pipeline.calls == []


@pytest.mark.parametrize("question", ["", "   ", None])
def test_빈_질문은_ValueError(connect, question):
    c, _, _ = make(connect)
    with pytest.raises(ValueError):
        c.ask(question)


def test_처리_중에_다시_부르면_RuntimeError(connect):
    started, release = threading.Event(), threading.Event()
    index = FakeIndex()
    pipeline = FakePipeline(index, on_run=lambda: (started.set(), release.wait(5)))
    c, _, _ = make(connect, index=index, pipeline=pipeline)
    worker = threading.Thread(target=c.ask, args=("질문",))
    worker.start()
    assert started.wait(5)
    with pytest.raises(RuntimeError, match="이미 처리 중"):
        c.ask("또 질문")
    release.set()
    worker.join(5)
    assert c.ask("다음 질문").status is QueryStatus.ANSWERED   # 끝나면 다시 받는다


# ---------------------------------------------------------------- 내부망 (D-18)

def test_내부망_답변은_서버_결과로_돌려주고_이력을_남기지_않는다(connect):
    server = FakeServer(polls=[RUNNING, RUNNING, done()])
    c, index, pipeline = make(connect, mode=OperatingMode.INTERNAL, server=server)
    result = c.ask("발전기 비상 정지 절차는?")
    assert server.submitted[0][0] == "발전기 비상 정지 절차는?"
    assert server.poll_count == 3
    assert result.processed_by is ProcessedBy.SERVER and result.answer == "서버 답"
    assert result.sources == (SOURCE,) and result.db_version == 58
    assert index.calls == [] and pipeline.calls == [] and server.cancelled == []
    assert history_rows(connect) == []


def test_내부망_진행_단계는_서버_stage를_보인다(connect):
    seen = []
    progress = QueryProgress()
    polls = [QueryJobResponse(status=QueryJobStatus.RUNNING, stage="generate"),
             QueryJobResponse(status=QueryJobStatus.RUNNING, stage=None), done()]
    server = FakeServer(polls=polls, on_poll=lambda n: seen.append(progress.snapshot().label))
    c, _, _ = make(connect, mode=OperatingMode.INTERNAL, server=server, progress=progress)
    c.ask("질문")
    # 첫 조회 직전에는 제출 단계, 그다음은 서버 stage. stage가 None이면 앞 단계를 유지한다
    assert seen == ["서버에 질문을 보내는 중", "답변 생성 중", "답변 생성 중"]
    assert progress.snapshot().label == "다시 확인 중"


def test_30초가_지나면_서버_작업을_취소하고_단말기에서_처리한다(connect):
    server = FakeServer(polls=[RUNNING])
    progress = QueryProgress()
    c, index, pipeline = make(connect, mode=OperatingMode.INTERNAL, server=server, clock=FakeClock(step=10.0),
                              progress=progress)
    result = c.ask("질문")
    assert server.cancelled == ["job-1"]
    assert server.poll_count == 3                       # 0초 제출 → 10·20·30초 조회 후 제한
    assert pipeline.calls and result.processed_by is ProcessedBy.DEVICE
    assert result.operating_mode is OperatingMode.OFFLINE
    assert progress.snapshot().notice == SWITCH_NOTICE
    [row] = history_rows(connect)
    assert row["switched_to_offline"] == 1


@pytest.mark.parametrize("where", ["submit", "poll"])
@pytest.mark.parametrize("error", [ServerUnreachable("끊김"), ServerTimeout("느림")])
def test_서버에_닿지_못하면_같은_질문을_단말기에서_처리한다(connect, where, error):
    server = FakeServer(polls=[error], submit_error=error if where == "submit" else None)
    progress = QueryProgress()
    c, _, pipeline = make(connect, mode=OperatingMode.INTERNAL, server=server, progress=progress)
    result = c.ask("질문")
    assert pipeline.calls[0][0] == "질문"
    assert result.status is QueryStatus.ANSWERED and result.operating_mode is OperatingMode.OFFLINE
    # 닿지 않는 서버나 제출하지 못한 작업에는 취소를 보내지 않는다. 조회가 시간 초과면 서버는 닿지만 느린
    # 것이므로(5.6절) 작업을 남겨 두지 않게 취소한다
    slow_poll = where == "poll" and isinstance(error, ServerTimeout)
    assert server.cancelled == (["job-1"] if slow_poll else [])
    assert progress.snapshot().notice == SWITCH_NOTICE
    assert history_rows(connect)[0]["switched_to_offline"] == 1


def test_제한_시간은_제출_직전부터_잰다(connect):
    clock = FakeClock(step=5.0)
    server = FakeServer(polls=[RUNNING], on_submit=lambda: setattr(clock, "t", clock.t + 25.0))
    c, _, pipeline = make(connect, mode=OperatingMode.INTERNAL, server=server, clock=clock)
    result = c.ask("질문")
    # 0초에 마감(30초)을 정하고, 제출이 25초 걸려 첫 조회 뒤 남은 시간이 0이 된다
    assert server.poll_count == 1 and server.cancelled == ["job-1"]
    assert result.processed_by is ProcessedBy.DEVICE and pipeline.calls


def test_대기는_남은_시간까지만_한다(connect):
    server = FakeServer(polls=[RUNNING])
    c, _, _ = make(connect, mode=OperatingMode.INTERNAL, server=server, poll=5.0, timeout=0.2,
                   clock=time.monotonic)
    started = time.monotonic()
    result = c.ask("질문")
    assert time.monotonic() - started < 2.0             # 조회 주기(5초)를 다 기다리지 않는다
    assert server.cancelled == ["job-1"] and result.processed_by is ProcessedBy.DEVICE


def test_SUSPENDED_저장이_실패해도_DeviceNotActive(connect, caplog):
    class LockedSettings(FakeSettings):
        def __setattr__(self, name, value):
            if name == "device_status" and getattr(self, "_ready", False):
                raise sqlite3.OperationalError("database is locked")
            super().__setattr__(name, value)

    settings = LockedSettings()
    settings._ready = True
    server = FakeServer(submit_error=DeviceRejected("중지"))
    c, _, pipeline = make(connect, mode=OperatingMode.INTERNAL, settings=settings, server=server)
    with caplog.at_level(logging.ERROR), pytest.raises(DeviceNotActive) as e:
        c.ask("질문")
    assert e.value.status is DeviceStatus.SUSPENDED
    assert "SUSPENDED로 저장하지 못했습니다" in caplog.text and pipeline.calls == []


def test_전환_전에_취소를_확인한다(connect):
    holder = {}
    progress = QueryProgress()
    server = FakeServer(submit_error=ServerUnreachable("끊김"), on_submit=lambda: holder["c"].cancel())
    c, _, pipeline = make(connect, mode=OperatingMode.INTERNAL, server=server, progress=progress)
    holder["c"] = c
    with pytest.raises(QueryCancelled):
        c.ask("질문")
    assert progress.snapshot().notice is None           # 전환 알림을 띄우지 않는다
    assert pipeline.calls == [] and history_rows(connect) == []


def test_조회하는_동안_취소하면_끝난_서버_결과도_버린다(connect):
    holder = {}
    server = FakeServer(polls=[done()], on_poll=lambda n: holder["c"].cancel())
    c, _, _ = make(connect, mode=OperatingMode.INTERNAL, server=server)
    holder["c"] = c
    with pytest.raises(QueryCancelled):
        c.ask("질문")
    assert server.cancelled == []                       # 이미 끝난 작업은 취소하지 않는다


def test_제출_전에_취소를_확인한다(connect):
    holder = {}
    runtime = FakeRuntime(OperatingMode.INTERNAL, on_decide=lambda: holder["c"].cancel())
    server = FakeServer()
    c, _, _ = make(connect, server=server, runtime=runtime)
    holder["c"] = c
    with pytest.raises(QueryCancelled):
        c.ask("질문")
    assert server.submitted == []


@pytest.mark.parametrize("where", ["submit", "poll"])
def test_403이면_SUSPENDED로_저장하고_DeviceNotActive(connect, where):
    settings = FakeSettings()
    server = FakeServer(polls=[DeviceRejected("중지")], submit_error=DeviceRejected("중지") if where == "submit" else None)
    c, _, pipeline = make(connect, mode=OperatingMode.INTERNAL, settings=settings, server=server)
    with pytest.raises(DeviceNotActive) as e:
        c.ask("질문")
    assert e.value.status is DeviceStatus.SUSPENDED
    assert settings.device_status is DeviceStatus.SUSPENDED
    assert pipeline.calls == [] and history_rows(connect) == []


@pytest.mark.parametrize("where, error", [
    ("submit", ServerApiError(401, None, "Unauthorized")),     # code가 없는 401(프록시 등)은 인증 문제라고 단정하지 않는다
    ("poll", ServerApiError(401, None, "Unauthorized")),
    ("poll", ServerApiError(401, ErrorCode.INVALID_INPUT, "다른 코드")),
    ("submit", ServerApiError(422, ErrorCode.INVALID_INPUT, "본문")),
    ("submit", ServerApiError(404, None, "Not Found")),        # 제출 때 404(질의 API 없음)는 넘기지 않는다
    ("poll", ServerApiError(400, None, "잘못된 요청")),
    ("poll", ServerApiError(200, None, "응답 본문을 해석할 수 없습니다")),   # 계약이 어긋난 결함은 드러낸다
])
def test_단말기에서_답해도_풀리지_않는_거절은_넘기지_않는다(connect, where, error):
    server = FakeServer(polls=[error], submit_error=error if where == "submit" else None)
    progress = QueryProgress()
    c, _, pipeline = make(connect, mode=OperatingMode.INTERNAL, server=server, progress=progress)
    with pytest.raises(ServerApiError) as e:
        c.ask("질문")
    assert e.value is error
    assert pipeline.calls == [] and history_rows(connect) == []
    assert progress.snapshot().notice is None and server.cancelled == []


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
@pytest.mark.parametrize("where", ["submit", "poll"])
def test_서버가_지금_답할_수_없으면_같은_질문을_단말기에서_처리한다(connect, caplog, where, status):
    error = ServerApiError(status, None, "서버 오류")
    server = FakeServer(polls=[error], submit_error=error if where == "submit" else None)
    progress = QueryProgress()
    c, _, pipeline = make(connect, mode=OperatingMode.INTERNAL, server=server, progress=progress)
    with caplog.at_level(logging.WARNING, logger="ondevice_rag.device.query.device_query_coordinator"):
        result = c.ask("질문")
    assert pipeline.calls[0][0] == "질문"
    assert result.status is QueryStatus.ANSWERED
    assert result.processed_by is ProcessedBy.DEVICE and result.operating_mode is OperatingMode.OFFLINE
    assert progress.snapshot().notice == SERVER_UNAVAILABLE_NOTICE != SWITCH_NOTICE
    assert history_rows(connect)[0]["switched_to_offline"] == 1
    # 조회 중이면 작업이 서버에 남아 있을 수 있어 취소한다. 제출이 거절됐으면 작업이 없다
    assert server.cancelled == (["job-1"] if where == "poll" else [])
    [record] = [r for r in caplog.records if "단말기 처리로 전환" in r.getMessage()]
    assert record.levelno == logging.WARNING and str(status) in record.getMessage()


@pytest.mark.parametrize("where", ["submit", "poll"])
def test_서버가_토큰을_거절하면_같은_질문을_단말기에서_처리한다(connect, caplog, where):
    # 관리자가 토큰을 재설정하면 서버 요청이 401 TOKEN_INVALID가 된다. ConnectionMonitor가 알아채기 전에 들어온 질문,
    # 서버에서 처리 중이던 질문도 단말기 문서로 답한다(ISS-147 ⑥). 인증 복구는 ConnectionMonitor가 한다
    error = ServerApiError(401, ErrorCode.TOKEN_INVALID, "토큰")
    server = FakeServer(polls=[error], submit_error=error if where == "submit" else None)
    progress = QueryProgress()
    c, _, pipeline = make(connect, mode=OperatingMode.INTERNAL, server=server, progress=progress)
    with caplog.at_level(logging.WARNING, logger="ondevice_rag.device.query.device_query_coordinator"):
        result = c.ask("질문")
    assert pipeline.calls[0][0] == "질문"
    assert result.status is QueryStatus.ANSWERED
    assert result.processed_by is ProcessedBy.DEVICE and result.operating_mode is OperatingMode.OFFLINE
    assert progress.snapshot().notice == TOKEN_REJECTED_NOTICE
    assert TOKEN_REJECTED_NOTICE not in (SWITCH_NOTICE, SERVER_UNAVAILABLE_NOTICE)
    assert "토큰" not in TOKEN_REJECTED_NOTICE and "인증" in TOKEN_REJECTED_NOTICE      # 화면 문구는 '인증'
    assert history_rows(connect)[0]["switched_to_offline"] == 1
    assert server.cancelled == []          # 거절된 토큰으로 보내는 취소는 401뿐이라 보내지 않는다(ISS-154 ③)
    [record] = [r for r in caplog.records if "단말기 처리로 전환" in r.getMessage()]
    # getMessage()에는 예외 문자열(str(e))이 들어 있어 401 TOKEN_INVALID가 늘 보이므로, 형식 문자열(record.msg)을 본다
    assert record.levelno == logging.WARNING and "401 TOKEN_INVALID" in record.msg


def test_토큰_거절_뒤에는_같은_토큰으로_작업_취소를_보내지_않는다(connect, caplog):
    # ISS-154 ③: 같은 토큰으로 보내는 취소는 반드시 401이라 '취소하지 못했습니다' WARNING만 남았다
    error = ServerApiError(401, ErrorCode.TOKEN_INVALID, "토큰")
    server = FakeServer(polls=[RUNNING, error], cancel_error=error)
    progress = QueryProgress()
    c, _, pipeline = make(connect, mode=OperatingMode.INTERNAL, server=server, progress=progress)
    with caplog.at_level(logging.WARNING, logger="ondevice_rag.device.query.device_query_coordinator"):
        result = c.ask("질문")
    assert result.processed_by is ProcessedBy.DEVICE and pipeline.calls
    assert progress.snapshot().notice == TOKEN_REJECTED_NOTICE
    assert server.cancelled == []
    assert not [r for r in caplog.records if "취소하지 못했습니다" in r.getMessage()]


def test_조회_중_401이라도_code가_없으면_전환하지_않는다(connect):
    # code 없는 401은 server_cannot_answer가 거짓이라 그대로 올라간다(취소 건너뛰기는 TOKEN_INVALID에만 해당)
    error = ServerApiError(401, None, "프록시")
    server = FakeServer(polls=[error])
    c, _, pipeline = make(connect, mode=OperatingMode.INTERNAL, server=server)
    with pytest.raises(ServerApiError):
        c.ask("질문")
    assert pipeline.calls == []


@pytest.mark.parametrize("where", ["submit", "poll"])
def test_단말기에_토큰이_없으면_인증이_풀렸다고_하지_않고_인증_전이라고_안내한다(connect, caplog, where):
    """ISS-154 ④: 단말기 안에서 만드는 401(TokenMissing)은 서버의 거절이 아니다. 단말기 처리로 넘기는 것은 같다."""
    error = TokenMissing()
    server = FakeServer(polls=[error], submit_error=error if where == "submit" else None)
    progress = QueryProgress()
    c, _, pipeline = make(connect, mode=OperatingMode.INTERNAL, server=server, progress=progress)
    with caplog.at_level(logging.WARNING, logger="ondevice_rag.device.query.device_query_coordinator"):
        result = c.ask("질문")
    assert result.processed_by is ProcessedBy.DEVICE and pipeline.calls
    assert progress.snapshot().notice == TOKEN_MISSING_NOTICE
    assert TOKEN_MISSING_NOTICE not in (TOKEN_REJECTED_NOTICE, SWITCH_NOTICE, SERVER_UNAVAILABLE_NOTICE)
    assert "토큰" not in TOKEN_MISSING_NOTICE and "인증" in TOKEN_MISSING_NOTICE      # 화면 문구는 '인증'
    assert server.cancelled == []
    [record] = [r for r in caplog.records if "단말기 처리로 전환" in r.getMessage()]
    assert "토큰이 없어" in record.msg and "401 TOKEN_INVALID" not in record.msg


@pytest.mark.parametrize("where", ["submit", "poll"])
def test_토큰_거절로_넘기기_전에_취소를_확인한다(connect, where):
    holder = {}
    progress = QueryProgress()
    error = ServerApiError(401, ErrorCode.TOKEN_INVALID, "토큰")
    server = FakeServer(polls=[error], submit_error=error if where == "submit" else None,
                        on_submit=(lambda: holder["c"].cancel()) if where == "submit" else None,
                        on_poll=(lambda n: holder["c"].cancel()) if where == "poll" else None)
    c, _, pipeline = make(connect, mode=OperatingMode.INTERNAL, server=server, progress=progress)
    holder["c"] = c
    with pytest.raises(QueryCancelled):
        c.ask("질문")
    assert progress.snapshot().notice is None
    assert pipeline.calls == [] and history_rows(connect) == []


def test_토큰_거절_전환_로그는_형식_문자열에_401_TOKEN_INVALID를_적는다(connect, caplog):
    error = ServerApiError(401, ErrorCode.TOKEN_INVALID, "토큰")
    c, _, _ = make(connect, mode=OperatingMode.INTERNAL, server=FakeServer(submit_error=error))
    with caplog.at_level(logging.WARNING, logger="ondevice_rag.device.query.device_query_coordinator"):
        c.ask("질문")
    [record] = [r for r in caplog.records if "단말기 처리로 전환" in r.getMessage()]
    assert "401 TOKEN_INVALID" in record.msg      # getMessage()는 str(e)에 이미 401 TOKEN_INVALID가 있어 구분하지 못한다


def test_403_사용_중지는_토큰_거절과_다르게_DeviceNotActive다(connect):
    # 401과 헷갈려 오프라인으로 넘기면 안 된다(사용 중지는 질문을 거부한다)
    server = FakeServer(polls=[DeviceRejected("중지")])
    c, _, pipeline = make(connect, mode=OperatingMode.INTERNAL, server=server)
    with pytest.raises(DeviceNotActive):
        c.ask("질문")
    assert pipeline.calls == []


def test_조회_중_404면_작업이_사라진_것이라_취소하지_않고_단말기에서_처리한다(connect):
    server = FakeServer(polls=[RUNNING, ServerApiError(404, ErrorCode.NOT_FOUND, "질의 작업이 없습니다")])
    progress = QueryProgress()
    c, _, pipeline = make(connect, mode=OperatingMode.INTERNAL, server=server, progress=progress)
    result = c.ask("질문")
    assert server.poll_count == 2 and server.cancelled == []
    assert result.processed_by is ProcessedBy.DEVICE and pipeline.calls
    assert progress.snapshot().notice == SERVER_UNAVAILABLE_NOTICE


def test_서버_오류_뒤_작업_취소가_실패해도_단말기에서_처리한다(connect, caplog):
    server = FakeServer(polls=[ServerApiError(503, None, "종료 중")], cancel_error=ServerUnreachable("끊김"))
    c, _, pipeline = make(connect, mode=OperatingMode.INTERNAL, server=server)
    with caplog.at_level(logging.WARNING):
        result = c.ask("질문")
    assert result.processed_by is ProcessedBy.DEVICE and pipeline.calls
    assert "취소하지 못했습니다" in caplog.text


@pytest.mark.parametrize("where", ["submit", "poll"])
def test_서버_오류로_넘기기_전에_취소를_확인한다(connect, where):
    holder = {}
    progress = QueryProgress()
    error = ServerApiError(503, None, "미조립")
    server = FakeServer(polls=[error], submit_error=error if where == "submit" else None,
                        on_submit=(lambda: holder["c"].cancel()) if where == "submit" else None,
                        on_poll=(lambda n: holder["c"].cancel()) if where == "poll" else None)
    c, _, pipeline = make(connect, mode=OperatingMode.INTERNAL, server=server, progress=progress)
    holder["c"] = c
    with pytest.raises(QueryCancelled):
        c.ask("질문")
    assert progress.snapshot().notice is None           # 전환 알림을 띄우지 않는다
    assert pipeline.calls == [] and history_rows(connect) == []
    # 조회 중이었으면 사용자가 취소했어도 서버 작업을 남겨 두지 않는다(서버 풀·단말기별 상한을 비운다)
    assert server.cancelled == (["job-1"] if where == "poll" else [])


@pytest.mark.parametrize("status, polling, expected", [
    (429, False, True), (429, True, True),
    (500, False, True), (503, True, True), (599, False, True),
    (404, True, True), (404, False, False),
    (400, True, False), (401, True, False), (409, False, False), (422, False, False),   # code가 없는 401은 아니다
    (499, True, False), (600, True, False), (200, True, False), (302, False, False),
])
def test_서버가_답할_수_없는_응답의_판정(status, polling, expected):
    assert server_cannot_answer(ServerApiError(status, None, "x"), polling=polling) is expected


@pytest.mark.parametrize("polling", [False, True])
def test_401_TOKEN_INVALID는_답할_수_없는_응답이다(polling):
    error = ServerApiError(401, ErrorCode.TOKEN_INVALID, "토큰")
    assert server_cannot_answer(error, polling=polling) is True and is_token_rejected(error) is True


@pytest.mark.parametrize("error", [
    ServerApiError(401, None, "x"), ServerApiError(401, ErrorCode.INVALID_INPUT, "x"),
    ServerApiError(403, ErrorCode.TOKEN_INVALID, "x"), ServerApiError(400, ErrorCode.TOKEN_INVALID, "x"),
    ServerApiError(500, None, "x"), DeviceRejected("중지"),
])
def test_토큰_거절은_401과_TOKEN_INVALID가_모두_맞을_때만이다(error):
    assert is_token_rejected(error) is False


@pytest.mark.parametrize("status", [None, True, "503"])
def test_상태가_정수가_아니면_답할_수_없는_응답으로_보지_않는다(status):
    error = ServerApiError(500, None, "x")
    error.status = status
    assert server_cannot_answer(error, polling=True) is False


def test_403_사용_중지는_답할_수_없는_응답으로_보지_않는다():
    assert server_cannot_answer(DeviceRejected("중지"), polling=True) is False
    rejected = DeviceRejected("중지")
    rejected.status = 503                                # 상태가 무엇이든 사용 중지가 먼저다
    assert server_cannot_answer(rejected, polling=False) is False


def test_서버_작업이_실패로_끝나면_그_결과를_돌려준다(connect):
    failed = server_body(status=QueryStatus.FAILED, processing_mode=FinalProcessingMode.ERROR, answer=None, sources=[])
    server = FakeServer(polls=[QueryJobResponse(status=QueryJobStatus.FAILED, result=failed)])
    c, _, pipeline = make(connect, mode=OperatingMode.INTERNAL, server=server)
    result = c.ask("질문")
    assert result.status is QueryStatus.FAILED and result.processed_by is ProcessedBy.SERVER
    assert pipeline.calls == []


def _failed_job(reason):
    failed = server_body(status=QueryStatus.FAILED, processing_mode=FinalProcessingMode.ERROR, answer=None, sources=[])
    return QueryJobResponse(status=QueryJobStatus.FAILED, result=failed, fail_reason=reason)


@pytest.mark.parametrize("reason", ["ERROR", "TIMEOUT"])
def test_서버_작업이_처리하지_못해_실패하면_같은_질문을_단말기에서_처리한다(connect, caplog, reason):
    # ISS-147 ③: Ollama 꺼짐·파이프라인 예외(ERROR)나 작업 마감(TIMEOUT)이면 429·5xx와 같이 단말기에서 답한다
    server = FakeServer(polls=[RUNNING, _failed_job(reason)])
    progress = QueryProgress()
    c, _, pipeline = make(connect, mode=OperatingMode.INTERNAL, server=server, progress=progress)
    with caplog.at_level(logging.WARNING, logger="ondevice_rag.device.query.device_query_coordinator"):
        result = c.ask("질문")
    assert pipeline.calls[0][0] == "질문"
    assert result.status is QueryStatus.ANSWERED
    assert result.processed_by is ProcessedBy.DEVICE and result.operating_mode is OperatingMode.OFFLINE
    assert progress.snapshot().notice == SERVER_UNAVAILABLE_NOTICE
    assert history_rows(connect)[0]["switched_to_offline"] == 1      # 사후 검증 대상으로 남는다
    assert server.cancelled == []                                      # 끝난 작업이라 취소하지 않는다
    [record] = [r for r in caplog.records if "단말기 처리로 전환" in r.getMessage()]
    assert record.levelno == logging.WARNING and reason in record.getMessage()


@pytest.mark.parametrize("reason", ["ACCESS_LEVEL_LOWERED", None, "NEW_REASON"])
def test_등급_하락이나_원인을_모르는_서버_실패는_단말기에서_답하지_않는다(connect, reason):
    # 등급이 낮아진 단말기에는 동기화 전의 상위 등급 문서가 남아 있을 수 있다. 원인이 없으면(옛 서버) 등급 하락일 수도
    # 있고, 모르는 원인도 안전한 쪽(처리 실패)으로 본다
    server = FakeServer(polls=[_failed_job(reason)])
    progress = QueryProgress()
    c, _, pipeline = make(connect, mode=OperatingMode.INTERNAL, server=server, progress=progress)
    result = c.ask("질문")
    assert result.status is QueryStatus.FAILED and result.processed_by is ProcessedBy.SERVER
    assert pipeline.calls == [] and history_rows(connect) == []
    assert progress.snapshot().notice is None


def test_서버_실패를_받기_직전에_취소했으면_단말기에서_답하지_않는다(connect):
    c = None

    def cancel_on_poll(n):
        c.cancel()                       # 조회하는 동안 '취소'를 눌렀다

    server = FakeServer(polls=[_failed_job("ERROR")], on_poll=cancel_on_poll)
    c, _, pipeline = make(connect, mode=OperatingMode.INTERNAL, server=server)
    with pytest.raises(QueryCancelled):
        c.ask("질문")
    assert pipeline.calls == [] and history_rows(connect) == []


@pytest.mark.parametrize("status, reason", [(QueryJobStatus.DONE, None), (QueryJobStatus.FAILED, None),
                                            (QueryJobStatus.FAILED, "ERROR")])   # 원인이 ERROR여도 결과가 없으면 서버 결함
def test_끝났는데_결과가_없으면_처리_실패(connect, status, reason, caplog):
    server = FakeServer(polls=[QueryJobResponse(status=status, result=None, fail_reason=reason)])
    c, _, pipeline = make(connect, mode=OperatingMode.INTERNAL, server=server)
    with caplog.at_level(logging.ERROR):
        result = c.ask("질문")
    assert result.status is QueryStatus.FAILED and result.processing_mode is FinalProcessingMode.ERROR
    assert result.processed_by is ProcessedBy.SERVER and result.operating_mode is OperatingMode.INTERNAL
    assert result.db_version == 57 and "결과가 없습니다" in caplog.text
    assert pipeline.calls == []


def test_서버_작업_취소가_실패해도_단말기_처리는_한다(connect, caplog):
    server = FakeServer(polls=[RUNNING], cancel_error=ServerUnreachable("끊김"))
    c, _, _ = make(connect, mode=OperatingMode.INTERNAL, server=server, clock=FakeClock(step=40.0))
    with caplog.at_level(logging.WARNING):
        result = c.ask("질문")
    assert result.processed_by is ProcessedBy.DEVICE and "취소하지 못했습니다" in caplog.text


# ---------------------------------------------------------------- 서버 결과 변환

def test_서버_보류는_출처를_sources로_옮긴다():
    body = server_body(status=QueryStatus.ABSTAINED, processing_mode=FinalProcessingMode.ABSTAIN, answer=None,
                       sources=[], abstain=AbstainBody(reason=AbstainReason.VALUE_CONFLICT, message="다름",
                                                       next_action="확인", equipment_candidates=["MEP-803A"],
                                                       evidence=[SOURCE]))
    result = result_from_body(body)
    assert result.abstain.reason is AbstainReason.VALUE_CONFLICT
    assert result.abstain.equipment_candidates == ("MEP-803A",) and result.abstain.evidence == ()
    assert result.sources == (SOURCE,)


def test_서버_보류에_sources가_있으면_그대로_둔다():
    other = SourceRef(no=1, doc_name="점검 매뉴얼", version="3", page=9, section="절 9", chunk_id="7-00009")
    body = server_body(status=QueryStatus.ABSTAINED, processing_mode=FinalProcessingMode.ABSTAIN, answer=None,
                       sources=[SOURCE], abstain=AbstainBody(reason=AbstainReason.VALUE_CONFLICT, message="다름",
                                                             next_action="확인", evidence=[other]))
    assert result_from_body(body).sources == (SOURCE,)


def test_서버_결과_변환은_from_domain의_반대다():
    original = QueryResult(query_id="srv-9", status=QueryStatus.ANSWERED, processing_mode=FinalProcessingMode.ECO,
                           processed_by=ProcessedBy.SERVER, operating_mode=OperatingMode.INTERNAL, db_version=3,
                           answer="답", sources=(SOURCE,))
    assert result_from_body(QueryResultBody.from_domain(original)) == original


# ---------------------------------------------------------------- 오프라인 (D-19)

def test_오프라인은_읽기_잠금_안에서_범위를_계산하고_실행한_뒤_이력을_남긴다(connect):
    c, index, pipeline = make(connect)
    result = c.ask("발전기 비상 정지 절차는?")
    assert index.calls == [1]                             # 한 번만, 읽기 잠금 안에서
    question, used_scope, resource, readers = pipeline.calls[0]
    assert question == "발전기 비상 정지 절차는?" and used_scope == index.result_scope
    assert resource is RESOURCE and readers == 1
    assert index.index_lock.readers == 0                  # 끝나면 잠금을 푼다
    assert result.processed_by is ProcessedBy.DEVICE and result.operating_mode is OperatingMode.OFFLINE
    [row] = history_rows(connect)
    assert row["question"] == "발전기 비상 정지 절차는?" and row["switched_to_offline"] == 0
    assert row["access_level_at_query"] == 2 and row["upload_status"] == "PENDING"
    assert row["asked_at"] == "2026-11-12T00:30:00.000000+00:00"


def test_이력은_잠금을_푼_뒤에_남긴다(connect):
    index = FakeIndex()
    readers_at_record = []

    class SpyRepo(OfflineHistoryRepository):
        def record_offline(self, conn, *a, **kw):
            readers_at_record.append(index.index_lock.readers)
            return super().record_offline(conn, *a, **kw)

    c, _, _ = make(connect, index=index)
    c.history = SpyRepo()
    c.ask("질문")
    assert readers_at_record == [0]


@pytest.mark.parametrize("status", [QueryStatus.ANSWERED, QueryStatus.ABSTAINED])
@pytest.mark.parametrize("risk, stored", [
    (RiskLevel.HIGH, "HIGH"),
    (RiskLevel.LOW, "LOW"),
    ("MEDIUM", "MEDIUM"),              # 문자열로 담겨 와도 RiskLevel로 읽는다
    (None, None),                      # 위험도 평가 전에 끝난 결과
])
def test_이력에_파이프라인이_담은_위험도를_적는다(connect, status, risk, stored):
    # ISS-124: 단말기 사후 검증 수신함(P-10)이 HIGH 위험 불일치를 먼저 보이려면 이력에 위험도가 있어야 한다
    index = FakeIndex()
    c, _, _ = make(connect, index=index, pipeline=FakePipeline(index, device_result(status, risk_level=risk)))
    c.ask("질문")
    [row] = history_rows(connect)
    assert row["risk_level"] == stored


@pytest.mark.parametrize("risk", ["VERY_HIGH", 3, ["HIGH"]])
def test_읽을_수_없는_위험도는_비워_두고_이력은_남긴다(connect, caplog, risk):
    index = FakeIndex()
    c, _, _ = make(connect, index=index, pipeline=FakePipeline(index, device_result(risk_level=risk)))
    with caplog.at_level(logging.WARNING):
        assert c.ask("질문").status is QueryStatus.ANSWERED
    [row] = history_rows(connect)
    assert row["risk_level"] is None and row["question"] == "질문"
    assert any("위험도 값" in r.getMessage() for r in caplog.records)
    assert "이력을 남기지 못했습니다" not in caplog.text


def test_오프라인_고정이면_운용_모드를_그대로_적는다(connect):
    c, _, _ = make(connect, mode=OperatingMode.OFFLINE_LOCKED)
    assert c.ask("질문").operating_mode is OperatingMode.OFFLINE_LOCKED


def test_보류도_이력으로_남긴다(connect):
    index = FakeIndex()
    c, _, _ = make(connect, index=index, pipeline=FakePipeline(index, device_result(QueryStatus.ABSTAINED)))
    result = c.ask("질문")
    assert result.status is QueryStatus.ABSTAINED
    [row] = history_rows(connect)
    assert row["abstain_reason"] == "LOW_CONFIDENCE" and row["answer_text"] is None


def test_파이프라인이_처리_실패를_돌려주면_이력을_남기지_않는다(connect, caplog):
    index = FakeIndex()
    c, _, _ = make(connect, index=index, pipeline=FakePipeline(index, device_result(QueryStatus.FAILED)))
    with caplog.at_level(logging.ERROR):
        assert c.ask("질문").status is QueryStatus.FAILED
    assert history_rows(connect) == []
    assert "이력을 남기지 못했습니다" not in caplog.text   # 기록을 시도하지도 않는다


def test_자원_스냅샷은_잠금_밖에서_얻는다(connect):
    c, _, pipeline = make(connect)
    c.ask("질문")
    assert c.runtime.readers_at_resource == [0] and pipeline.calls[0][3] == 1


def test_자원_스냅샷이_없으면_None으로_처리한다(connect, caplog):
    runtime = FakeRuntime(resource_error=RuntimeError("ResourceMonitor.start() 전에는 스냅샷이 없습니다"))
    c, _, pipeline = make(connect, runtime=runtime)
    with caplog.at_level(logging.WARNING):
        result = c.ask("질문")
    assert result.status is QueryStatus.ANSWERED and pipeline.calls[0][2] is None
    assert "자원 스냅샷" in caplog.text


def test_runtime이_낡은_스냅샷이라_None을_주면_예외_로그_없이_None으로_처리한다(connect, caplog):
    class NoneRuntime(FakeRuntime):
        def current_resource(self):
            self.resource_calls += 1
            return None

    c, _, pipeline = make(connect, runtime=NoneRuntime())
    with caplog.at_level(logging.WARNING):
        result = c.ask("질문")
    assert result.status is QueryStatus.ANSWERED and pipeline.calls[0][2] is None
    assert "자원 스냅샷을 얻지 못해" not in caplog.text


def test_단말기_상태를_읽지_못하면_처리_실패(connect, caplog):
    class BrokenSettings(FakeSettings):
        @property
        def device_status(self):
            raise sqlite3.OperationalError("disk I/O error")

        @device_status.setter
        def device_status(self, value):
            pass

    server = FakeServer()
    c, index, pipeline = make(connect, mode=OperatingMode.INTERNAL, settings=BrokenSettings(), server=server)
    with caplog.at_level(logging.ERROR):
        result = c.ask("질문")
    assert result.status is QueryStatus.FAILED and result.processed_by is ProcessedBy.DEVICE
    assert server.submitted == [] and index.calls == [] and pipeline.calls == []
    assert "단말기 상태" in caplog.text


def test_운용_모드를_정하지_못하면_처리_실패(connect):
    runtime = FakeRuntime(mode_error=sqlite3.OperationalError("database is locked"))
    c, index, pipeline = make(connect, runtime=runtime)
    result = c.ask("질문")
    assert result.status is QueryStatus.FAILED and result.operating_mode is OperatingMode.OFFLINE
    assert index.calls == [] and pipeline.calls == []


def test_권한_등급을_읽지_못하면_처리_실패하고_잠금을_푼다(connect):
    index = FakeIndex(error=sqlite3.OperationalError("disk I/O error"))
    c, _, pipeline = make(connect, index=index)
    result = c.ask("질문")
    assert result.status is QueryStatus.FAILED and pipeline.calls == [] and index.index_lock.readers == 0
    assert index.calls == [1]


def test_첫_동기화_전이면_EmptyLocalIndex(connect):
    index = FakeIndex(no_level=True)
    c, _, pipeline = make(connect, index=index)
    with pytest.raises(EmptyLocalIndex):
        c.ask("질문")
    assert index.calls == [1] and pipeline.calls == [] and index.index_lock.readers == 0
    assert history_rows(connect) == []


def test_문서가_없으면_EmptyLocalIndex(connect):
    index = FakeIndex(result_scope=scope(doc_ids=()))
    c, _, pipeline = make(connect, index=index)
    with pytest.raises(EmptyLocalIndex):
        c.ask("질문")
    assert pipeline.calls == [] and index.index_lock.readers == 0


@pytest.mark.parametrize("error", [ValueError("범위 계산 오류"), TypeError("등급"), sqlite3.OperationalError("잠김")])
def test_검색_범위를_못_만들면_처리_실패를_돌려준다(connect, error, caplog):
    index = FakeIndex(error=error)
    c, _, pipeline = make(connect, index=index)
    with caplog.at_level(logging.ERROR):
        result = c.ask("질문")
    assert result.status is QueryStatus.FAILED and result.processing_mode is FinalProcessingMode.ERROR
    assert result.processed_by is ProcessedBy.DEVICE and result.operating_mode is OperatingMode.OFFLINE
    assert result.db_version == 57
    assert pipeline.calls == [] and history_rows(connect) == [] and index.index_lock.readers == 0
    assert "검색 범위" in caplog.text


def test_파이프라인_예외는_처리_실패로_바꾼다(connect, caplog):
    index = FakeIndex()
    settings = FakeSettings(db_version=60)                # 검색 범위(57)와 다르게 둔다
    c, _, _ = make(connect, index=index, settings=settings,
                   pipeline=FakePipeline(index, error=RuntimeError("Chroma 오류")))
    with caplog.at_level(logging.ERROR):
        result = c.ask("질문")
    assert result.status is QueryStatus.FAILED and result.db_version == 57   # 검색한 범위의 버전
    assert history_rows(connect) == [] and index.index_lock.readers == 0


@pytest.mark.parametrize("db_version, expected", [(60, 60), (None, 0)])
def test_처리_실패의_db_version은_설정값이고_없으면_0(connect, db_version, expected):
    server = FakeServer(polls=[QueryJobResponse(status=QueryJobStatus.DONE, result=None)])
    c, _, _ = make(connect, mode=OperatingMode.INTERNAL, server=server, settings=FakeSettings(db_version=db_version))
    assert c.ask("질문").db_version == expected


def test_처리_실패는_설정을_읽지_못해도_돌려준다(connect):
    class BrokenVersion(FakeSettings):
        @property
        def db_version(self):
            raise sqlite3.OperationalError("disk I/O error")

        @db_version.setter
        def db_version(self, value):
            pass

    server = FakeServer(polls=[QueryJobResponse(status=QueryJobStatus.DONE, result=None)])
    c, _, _ = make(connect, mode=OperatingMode.INTERNAL, server=server, settings=BrokenVersion())
    result = c.ask("질문")
    assert result.status is QueryStatus.FAILED and result.db_version == 0


def test_단말기_결과는_processed_by를_DEVICE로_고친다(connect):
    index = FakeIndex()
    odd = device_result(processed_by=ProcessedBy.SERVER)
    c, _, _ = make(connect, index=index, pipeline=FakePipeline(index, odd))
    assert c.ask("질문").processed_by is ProcessedBy.DEVICE


def test_오프라인_처리_전에_취소를_확인한다(connect):
    holder = {}
    runtime = FakeRuntime(OperatingMode.OFFLINE, on_decide=lambda: holder["c"].cancel())
    c, index, pipeline = make(connect, runtime=runtime)
    holder["c"] = c
    with pytest.raises(QueryCancelled):
        c.ask("질문")
    assert runtime.resource_calls == 0 and index.calls == [] and pipeline.calls == []


def test_이력_기록이_실패해도_답은_돌려준다(connect, caplog):
    c, _, _ = make(connect)

    def broken_connect():
        raise sqlite3.OperationalError("disk I/O error")

    c._connect = broken_connect
    with caplog.at_level(logging.ERROR):
        result = c.ask("질문")
    assert result.status is QueryStatus.ANSWERED and "이력을 남기지 못했습니다" in caplog.text


def test_진행_단계는_오프라인에서_검색_중부터_시작하고_다음_질문에서_지운다(connect):
    progress = QueryProgress()
    server = FakeServer(submit_error=ServerUnreachable("끊김"))
    c, _, _ = make(connect, mode=OperatingMode.INTERNAL, server=server, progress=progress)
    c.ask("질문")
    snap = progress.snapshot()
    assert snap.label == "검색 중" and snap.notice == SWITCH_NOTICE
    c.runtime.mode = OperatingMode.OFFLINE
    c.ask("다음 질문")
    assert progress.snapshot().notice is None


# ---------------------------------------------------------------- 취소 (D-20)

def test_서버_조회_대기_중에_취소하면_서버_작업을_취소하고_QueryCancelled(connect):
    server = FakeServer(polls=[RUNNING])
    c, _, pipeline = make(connect, mode=OperatingMode.INTERNAL, server=server, poll=5.0, clock=time.monotonic)
    timer = threading.Timer(0.1, c.cancel)
    timer.start()
    started = time.monotonic()
    with pytest.raises(QueryCancelled):
        c.ask("질문")
    assert time.monotonic() - started < 2.0             # 5초 대기 중이어도 바로 깨어난다
    assert server.cancelled == ["job-1"] and pipeline.calls == [] and history_rows(connect) == []


def test_범위_계산_뒤_파이프라인_전에_취소를_확인한다(connect):
    index = FakeIndex()
    c, _, pipeline = make(connect, index=index)
    original = index.current_scope_at_applied_level

    def scope_then_cancel():
        c.cancel()
        return original()

    index.current_scope_at_applied_level = scope_then_cancel
    with pytest.raises(QueryCancelled):
        c.ask("질문")
    assert pipeline.calls == [] and index.index_lock.readers == 0


def test_생성_중_취소는_GenerationCancelled를_QueryCancelled로_바꾼다(connect):
    index = FakeIndex()
    c, _, _ = make(connect, index=index, pipeline=FakePipeline(index, error=GenerationCancelled("취소")))
    with pytest.raises(QueryCancelled):
        c.ask("질문")
    assert history_rows(connect) == [] and index.index_lock.readers == 0


def test_파이프라인이_취소를_처리_실패로_돌려줘도_QueryCancelled(connect):
    index = FakeIndex()
    holder = {}
    pipeline = FakePipeline(index, device_result(QueryStatus.FAILED), on_run=lambda: holder["c"].cancel())
    c, _, _ = make(connect, index=index, pipeline=pipeline)
    holder["c"] = c
    with pytest.raises(QueryCancelled):
        c.ask("질문")
    assert history_rows(connect) == []


def test_취소_플래그는_중단_콜백으로_보이고_다음_질문에서_지운다(connect):
    c, _, pipeline = make(connect)
    seen = []
    pipeline.on_run = lambda: seen.append(c.cancel_requested())
    c.cancel()
    assert c.cancel_requested() is True
    assert c.ask("질문").status is QueryStatus.ANSWERED   # 질문 전에 누른 취소는 새 질문에 영향이 없다
    assert seen == [False]


@pytest.mark.parametrize("kw", [{"timeout": 0}, {"poll": -1}, {"timeout": float("nan")}, {"poll": float("nan")},
                                {"timeout": float("inf")}, {"poll": float("inf")}])
def test_설정_값은_0보다_큰_유한한_값이어야_한다(connect, kw):
    with pytest.raises(ValueError):
        make(connect, **kw)


def test_결과의_원래_필드는_유지한다(connect):
    index = FakeIndex()
    original = device_result(query_id="dev-77", db_version=56)
    c, _, _ = make(connect, index=index, pipeline=FakePipeline(index, original))
    result = c.ask("질문")
    assert result.query_id == "dev-77" and result.db_version == 56 and result.answer == original.answer


def test_오프라인_처리_결과의_chunk_근거도_이력에_남는다(connect):
    index = FakeIndex()
    chunk = RetrievedChunk(chunk_id="7-00003", doc_id=7, doc_name="점검 매뉴얼", version="3", page=3, section="s",
                           access_level=1, equipment="공통", text="본문", similarity=0.4)
    abstain = device_result(QueryStatus.ABSTAINED, abstain=AbstainNotice(
        reason=AbstainReason.VALUE_CONFLICT, message="다름", next_action="확인", evidence=(chunk,)))
    c, _, _ = make(connect, index=index, pipeline=FakePipeline(index, abstain))
    c.ask("질문")
    assert '"chunk_id": "7-00003"' in history_rows(connect)[0]["evidence_json"]


# ---------------------------------------------------------------- 내부망 질의 요약 로그 (D-39)

class FakeSummaryLog:
    def __init__(self):
        self.lines = []

    def write(self, query_id, operating_mode, network_ms):
        self.lines.append((query_id, operating_mode, network_ms))
        return True


def with_log(c):
    c.summary_log = FakeSummaryLog()
    return c.summary_log


def test_서버가_답한_질문은_요약_줄을_남긴다(connect):
    server = FakeServer(polls=[RUNNING, done()])
    c, _, _ = make(connect, mode=OperatingMode.INTERNAL, server=server, clock=FakeClock(step=0.25))
    log = with_log(c)
    result = c.ask("질문")
    # 제출 직전(0초)부터 결과를 받은 뒤까지: 시계는 부를 때마다 0.25초씩 간다
    [(query_id, mode, ms)] = log.lines
    assert query_id == result.query_id == "srv-1" and mode == "INTERNAL"
    assert ms == pytest.approx(c._clock.t * 1000 - 250, abs=1e-6)
    assert ms > 0


def test_서버가_FAILED로_끝낸_작업은_요약_줄을_남기지_않는다(connect):
    # 서버 작업판이 만든 실패는 새 query_id라 서버 처리 로그와 짝이 맞지 않는다
    failed = server_body(status=QueryStatus.FAILED, processing_mode=FinalProcessingMode.ERROR, answer=None, sources=[])
    server = FakeServer(polls=[QueryJobResponse(status=QueryJobStatus.FAILED, result=failed)])
    c, _, _ = make(connect, mode=OperatingMode.INTERNAL, server=server)
    log = with_log(c)
    assert c.ask("질문").status is QueryStatus.FAILED
    assert log.lines == []


def test_실제_요약_로그_파일에_한_줄이_남는다(connect, tmp_path):
    import json
    from datetime import date
    from ondevice_rag.device.query.query_summary_log import QuerySummaryLog
    clock = FakeClock(step=0.0)
    server = FakeServer(polls=[done()], on_submit=lambda: setattr(clock, "t", clock.t + 1.5))   # 제출이 1.5초
    c, _, _ = make(connect, mode=OperatingMode.INTERNAL, server=server, clock=clock)
    c.summary_log = QuerySummaryLog(tmp_path, today=lambda: date(2026, 11, 14))
    c.ask("질문")
    [line] = (tmp_path / "query-20261114.jsonl").read_text(encoding="utf-8").splitlines()
    assert json.loads(line) == {"query_id": "srv-1", "operating_mode": "INTERNAL", "timing_ms": {"network": 1500}}


@pytest.mark.parametrize("polls, submit_error", [
    ([QueryJobResponse(status=QueryJobStatus.DONE, result=None)], None),   # 서버 결함: 결과 없음
    ([_failed_job("ERROR")], None),                                         # 서버 처리 실패 → 단말기(ISS-147 ③)
    ([ServerUnreachable("끊김")], None),                                    # 단말기로 전환
    ([ServerApiError(503, None, "미조립")], None),                          # 서버가 답할 수 없음 → 단말기
    ([RUNNING], ServerUnreachable("끊김")),                                  # 제출부터 끊김
])
def test_서버가_결과를_내지_않으면_요약_줄을_남기지_않는다(connect, polls, submit_error):
    server = FakeServer(polls=polls, submit_error=submit_error)
    c, _, _ = make(connect, mode=OperatingMode.INTERNAL, server=server)
    log = with_log(c)
    c.ask("질문")
    assert log.lines == []


def test_오프라인_질문과_취소한_질문은_요약_줄이_없다(connect):
    c, _, _ = make(connect, mode=OperatingMode.OFFLINE)
    log = with_log(c)
    c.ask("질문")
    holder = {}
    server = FakeServer(polls=[done()], on_poll=lambda n: holder["c"].cancel())
    c2, _, _ = make(connect, mode=OperatingMode.INTERNAL, server=server)
    holder["c"] = c2
    log2 = with_log(c2)
    with pytest.raises(QueryCancelled):
        c2.ask("질문")
    assert log.lines == [] and log2.lines == []


def test_요약_로그가_없으면_남기지_않고_답한다(connect):
    c, _, _ = make(connect, mode=OperatingMode.INTERNAL, server=FakeServer(polls=[done()]))
    assert c.summary_log is None
    assert c.ask("질문").processed_by is ProcessedBy.SERVER


def test_요약_로그_기록이_실패해도_답한다(connect, tmp_path, caplog):
    from ondevice_rag.device.query.query_summary_log import QuerySummaryLog
    blocker = tmp_path / "logs"
    blocker.write_text("폴더가 아니라 파일", encoding="utf-8")           # 폴더를 만들 수 없게 한다
    c, _, _ = make(connect, mode=OperatingMode.INTERNAL, server=FakeServer(polls=[done()]))
    c.summary_log = QuerySummaryLog(blocker)
    with caplog.at_level(logging.ERROR):
        result = c.ask("질문")
    assert result.processed_by is ProcessedBy.SERVER
    assert "요약 로그를 남기지 못했습니다" in caplog.text


# ---------------------------------------------------------------- run 선택 인자 (ISS-011, ISS-125, D-39)

class ContextPipeline(FakePipeline):
    """운용 모드·전환 여부·질문 시각·진행 단계·취소 확인을 키워드로 받는 파이프라인(C-20이 넣기로 한 모양)."""

    def run(self, question, scope_, resource, *, operating_mode=OperatingMode.INTERNAL, switched_to_offline=False,
            asked_at=None, on_stage=None, cancel_requested=None):
        self.kwargs = {"operating_mode": operating_mode, "switched_to_offline": switched_to_offline,
                       "asked_at": asked_at, "on_stage": on_stage, "cancel_requested": cancel_requested}
        if on_stage is not None:
            on_stage("retrieve_1")
            self.stage_seen = self.progress.snapshot().stage
            on_stage(123)                                   # 이상한 값이 와도 질문 처리는 계속된다
        return super().run(question, scope_, resource)


def make_context(connect, **kwargs):
    index = FakeIndex()
    pipeline = ContextPipeline(index)
    c, index, pipeline = make(connect, index=index, pipeline=pipeline, **kwargs)
    pipeline.progress = c.progress
    return c, index, pipeline


def test_오프라인_질문은_운용_모드와_전환_여부를_파이프라인에_넘긴다(connect):
    c, _, pipeline = make_context(connect, mode=OperatingMode.OFFLINE)
    assert c.ask("질문").status is QueryStatus.ANSWERED
    kw = pipeline.kwargs
    assert (kw["operating_mode"], kw["switched_to_offline"], kw["asked_at"]) == (OperatingMode.OFFLINE, False, ASKED)
    assert kw["cancel_requested"] == c.cancel_requested
    assert pipeline.stage_seen == "retrieve_1"              # on_stage가 진행 표시를 바꾼다


@pytest.mark.parametrize("make_server", [
    lambda: FakeServer(submit_error=ServerUnreachable("끊김")),
    lambda: FakeServer(polls=[ServerApiError(503, None, "종료 중")]),
], ids=["연결_끊김", "서버_503"])
def test_처리_중_전환한_질문은_switched_to_offline_True로_넘긴다(connect, make_server):
    server = make_server()
    # 결과·이력과 같게 OFFLINE + 전환 true. C-24가 이 값으로 단말기 로그에 전체 형식 줄을 남긴다(D-39)
    c, _, pipeline = make_context(connect, mode=OperatingMode.INTERNAL, server=server)
    result = c.ask("질문")
    assert result.operating_mode is OperatingMode.OFFLINE
    assert (pipeline.kwargs["operating_mode"], pipeline.kwargs["switched_to_offline"]) == (OperatingMode.OFFLINE, True)
    assert history_rows(connect)[0]["switched_to_offline"] == 1


def test_받지_않는_인자는_넘기지_않는다(connect):
    seen = {}

    class Partial(FakePipeline):
        def run(self, question, scope_, resource, *, switched_to_offline=False):
            seen["switched"] = switched_to_offline
            return super().run(question, scope_, resource)

    index = FakeIndex()
    c, _, _ = make(connect, index=index, pipeline=Partial(index))
    assert c.ask("질문").status is QueryStatus.ANSWERED
    assert seen == {"switched": False}
    # 아무것도 받지 않는 지금 모양(FakePipeline)은 다른 시험들이 그대로 확인한다


def test_kwargs로_받으면_모두_넘긴다(connect):
    seen = {}

    class Loose(FakePipeline):
        def run(self, question, scope_, resource, **kwargs):
            seen.update(kwargs)
            return super().run(question, scope_, resource)

    index = FakeIndex()
    c, _, _ = make(connect, index=index, pipeline=Loose(index))
    c.ask("질문")
    # device_id 제공 함수를 주지 않았으면 device_id는 넘기지 않는다
    assert set(seen) == {"operating_mode", "switched_to_offline", "asked_at", "on_stage", "cancel_requested"}


@pytest.mark.parametrize("provider, expected", [
    (lambda: "6f1c2d3e-4b5a-4c7d-9e8f-0a1b2c3d4e5f", "6f1c2d3e-4b5a-4c7d-9e8f-0a1b2c3d4e5f"),
    (lambda: None, None),                         # 아직 신원이 없으면 null
    (lambda: "", None),                           # 빈 값도 null
    (lambda: 1 / 0, None),                        # 읽기가 실패해도 질문은 처리한다
], ids=["값", "없음", "빈_값", "읽기_실패"])
def test_device_id를_받으면_신원_저장소의_값을_넘긴다(connect, provider, expected):
    """ISS-162: 처리 로그(C-24)의 device_id. 질문마다 제공 함수를 다시 읽는다(신원 재생성 뒤의 값)."""
    seen = {}

    class Loose(FakePipeline):
        def run(self, question, scope_, resource, **kwargs):
            seen.update(kwargs)
            return super().run(question, scope_, resource)

    index = FakeIndex()
    c, _, _ = make(connect, index=index, pipeline=Loose(index), device_id=provider)
    assert c.ask("질문").status is QueryStatus.ANSWERED
    assert "device_id" in seen and seen["device_id"] == expected


def test_device_id를_받지_않는_파이프라인에는_넘기지_않는다(connect):
    seen = {}

    class Partial(FakePipeline):
        def run(self, question, scope_, resource, *, operating_mode=None):
            seen["mode"] = operating_mode
            return super().run(question, scope_, resource)

    index = FakeIndex()
    c, _, _ = make(connect, index=index, pipeline=Partial(index), device_id=lambda: "6f1c2d3e-4b5a-4c7d-9e8f-0a1b2c3d4e5f")
    assert c.ask("질문").status is QueryStatus.ANSWERED          # TypeError 없이
    assert seen == {"mode": OperatingMode.OFFLINE}


def test_supported_run_args_서명을_읽지_못하면_넘기지_않는다():
    from ondevice_rag.device.query.device_query_coordinator import supported_run_args
    assert supported_run_args(print) == frozenset()                  # 내장 함수도 예외 없이 처리
    assert supported_run_args(lambda q, s, r, /, operating_mode=None: None) == {"operating_mode"}
    # 선택 인자 이름이 위치 인자 세 자리 안에 있으면 위치로 이미 채워지므로 넘기지 않는다
    assert supported_run_args(lambda q, s, on_stage=None, resource=None: None) == frozenset()
    assert supported_run_args(lambda q, s, r, **kw: None) == {"operating_mode", "switched_to_offline", "asked_at",
                                                              "on_stage", "cancel_requested", "device_id"}
    assert "on_stage" not in supported_run_args(lambda q, on_stage, r, **kw: None)

    class Unreadable:
        @property
        def __signature__(self):
            raise ValueError("서명 없음")

        def __call__(self, *args):
            return None

    assert supported_run_args(Unreadable()) == frozenset()


# ---------------------------------------------------------------- 읽기 잠금 대기·조회 제한 (ISS-108·127·121)

def _hold_write_lock(index):
    """다른 스레드가 쓰기 잠금을 쥐게 한다(정리·전체 삭제 흉내). 풀기 이벤트와 스레드를 돌려준다."""
    held, release = threading.Event(), threading.Event()

    def body():
        with index.index_lock.writing():
            held.set()
            release.wait(5)

    t = threading.Thread(target=body, daemon=True)
    t.start()
    assert held.wait(5)
    return release, t


def test_읽기_잠금을_못_얻으면_처리_실패로_돌리고_안내한다(connect):
    from ondevice_rag.device.query.device_query_coordinator import INDEX_BUSY_NOTICE

    progress = QueryProgress()
    c, index, pipeline = make(connect, progress=progress, lock_wait=0.2)
    release, t = _hold_write_lock(index)
    try:
        result = c.ask("질문")
    finally:
        release.set()
        t.join(5)
    assert result.status is QueryStatus.FAILED
    assert pipeline.calls == [] and history_rows(connect) == []
    assert progress.snapshot().notice == INDEX_BUSY_NOTICE
    assert index.index_lock.readers == 0
    assert c.ask("다시").status is QueryStatus.ANSWERED          # 쓰기가 끝나면 다음 질문은 처리된다


def test_읽기_잠금을_기다리는_중의_취소는_바로_듣는다(connect):
    c, index, pipeline = make(connect, lock_wait=30.0)
    release, t = _hold_write_lock(index)
    threading.Timer(0.15, c.cancel).start()
    try:
        started = time.monotonic()
        with pytest.raises(QueryCancelled):
            c.ask("질문")
        assert time.monotonic() - started < 3.0
    finally:
        release.set()
        t.join(5)
    assert pipeline.calls == [] and history_rows(connect) == []


def test_파이프라인_안의_TimeoutError는_잠금_시간_초과로_다루지_않는다(connect):
    from ondevice_rag.device.query.device_query_coordinator import INDEX_BUSY_NOTICE

    progress = QueryProgress()
    index = FakeIndex()
    c, _, pipeline = make(connect, index=index, pipeline=FakePipeline(index, error=TimeoutError("내부")),
                          progress=progress)
    result = c.ask("질문")
    assert len(pipeline.calls) == 1 and result.status is QueryStatus.FAILED
    assert progress.snapshot().notice != INDEX_BUSY_NOTICE
    assert index.index_lock.readers == 0


@pytest.mark.parametrize("value", [0, -1, float("nan"), float("inf")])
def test_index_lock_wait_s는_유한한_양수여야_한다(connect, value):
    with pytest.raises(ValueError):
        make(connect, lock_wait=value)


def test_조회와_취소_요청에_제한_시간을_넘긴다(connect):
    from ondevice_rag.device.query.device_query_coordinator import CANCEL_TIMEOUT_S

    server = FakeServer(polls=[RUNNING])
    c, _, _ = make(connect, mode=OperatingMode.INTERNAL, server=server, clock=FakeClock(step=10.0))
    c.ask("질문")
    assert server.cancel_timeouts == [CANCEL_TIMEOUT_S]
    assert server.poll_timeouts and all(1.0 <= t <= 10.0 for t in server.poll_timeouts)


@pytest.mark.parametrize("timeout, expected_first", [(30.0, 10.0), (5.0, 5.0), (0.5, 1.0)])
def test_첫_조회_제한_시간은_마감과_기본값_사이로_정한다(connect, timeout, expected_first):
    server = FakeServer(polls=[RUNNING])
    c, _, _ = make(connect, mode=OperatingMode.INTERNAL, server=server, timeout=timeout,
                   clock=FakeClock(step=100.0))
    c.ask("질문")
    assert server.poll_timeouts[0] == expected_first


class SwitcherIndex(FakeIndex):
    """진짜 LocalIndexSwitcher로 검색 범위를 만드는 색인(깨진 설정이 질문에 미치는 영향 확인용)."""

    def __init__(self, switcher):
        super().__init__()
        self.switcher = switcher

    def current_scope_at_applied_level(self):
        return self.switcher.current_scope_at_applied_level()


def test_db_version이_깨져도_질문은_답으로_끝나고_결과의_db_version은_0이다(connect):
    """ISS-112: 깨진 db_version 하나로 모든 오프라인 질문이 FAILED가 되지 않는다(무결성 검사가 손상으로 보고)."""
    from ondevice_rag.device.storage.device_settings_repository import DeviceSettingsRepository
    from ondevice_rag.device.sync.local_index_switcher import LocalIndexSwitcher

    with connect() as conn:
        DeviceSettingsRepository().set_many(conn, {"active_collection": "chunks_3_x", "db_version": "abc", "applied_level": 2})
        conn.execute(
            "INSERT INTO local_documents (doc_id, collection, doc_name, version, access_level, equipment, chunk_count, status) "
            "VALUES (1, 'chunks_3_x', '매뉴얼1', '1', 1, '공통', 2, 'ACTIVE')")
    index = SwitcherIndex(LocalIndexSwitcher(connect))
    c, _, pipeline = make(connect, index=index)
    result = c.ask("질문")
    assert result.status is QueryStatus.ANSWERED
    assert pipeline.calls[0][1].db_version == 0 and pipeline.calls[0][1].doc_ids == frozenset({1})
