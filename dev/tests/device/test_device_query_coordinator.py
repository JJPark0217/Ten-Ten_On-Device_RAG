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
)
from ondevice_rag.device.query.device_query_coordinator import (
    SWITCH_NOTICE,
    DeviceQueryCoordinator,
    QueryCancelled,
    result_from_body,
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
    FinalProcessingMode,
    OperatingMode,
    ProcessedBy,
    QueryJobStatus,
    QueryStatus,
    ResourceLevel,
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
    def __init__(self, status=DeviceStatus.ACTIVE, applied_level=2, db_version=57):
        self.device_status = status
        self.applied_level = applied_level
        self.db_version = db_version


class FakeRuntime:
    def __init__(self, mode=OperatingMode.OFFLINE):
        self.mode = mode
        self.resource_calls = 0

    def decide_operating_mode(self):
        return self.mode

    def current_resource(self):
        self.resource_calls += 1
        return RESOURCE


class FakeServer:
    """polls: poll_query가 차례로 돌려줄 값(예외면 던짐, 마지막 값은 계속 반복)."""

    def __init__(self, polls=(RUNNING,), submit_error=None, cancel_error=None, on_poll=None):
        self.polls = list(polls)
        self.submit_error = submit_error
        self.cancel_error = cancel_error
        self.on_poll = on_poll
        self.submitted = []
        self.poll_count = 0
        self.cancelled = []

    def submit_query(self, question, client_query_id):
        self.submitted.append((question, client_query_id))
        if self.submit_error:
            raise self.submit_error
        return QuerySubmitResponse(job_id="job-1")

    def poll_query(self, job_id):
        assert job_id == "job-1"
        self.poll_count += 1
        if self.on_poll:
            self.on_poll(self.poll_count)
        item = self.polls.pop(0) if len(self.polls) > 1 else self.polls[0]
        if isinstance(item, Exception):
            raise item
        return item

    def cancel_query(self, job_id):
        self.cancelled.append(job_id)
        if self.cancel_error:
            raise self.cancel_error


class FakeIndex:
    def __init__(self, result_scope=None, error=None):
        self.index_lock = IndexLock()
        self.result_scope = result_scope if result_scope is not None else scope()
        self.error = error
        self.calls = []

    def current_scope(self, access_level):
        self.calls.append((access_level, self.index_lock.readers))
        if self.error:
            raise self.error
        return self.result_scope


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
         clock=None, poll=0.001, timeout=30.0, progress=None):
    index = index or FakeIndex()
    pipeline = pipeline or FakePipeline(index)
    c = DeviceQueryCoordinator(
        settings=settings or FakeSettings(), runtime=FakeRuntime(mode), server=server or FakeServer(),
        index=index, pipeline=pipeline, history=OfflineHistoryRepository(), connect=connect,
        progress=progress, server_timeout_s=timeout, poll_interval_s=poll, clock=clock or FakeClock(),
        now=lambda: ASKED,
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
    assert server.cancelled == []                       # 닿지 않는 서버에 취소를 보내지 않는다
    assert progress.snapshot().notice == SWITCH_NOTICE
    assert history_rows(connect)[0]["switched_to_offline"] == 1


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


def test_서버가_거절한_오류는_단말기로_넘기지_않는다(connect):
    server = FakeServer(polls=[ServerApiError(500, None, "내부 오류")])
    c, _, pipeline = make(connect, mode=OperatingMode.INTERNAL, server=server)
    with pytest.raises(ServerApiError):
        c.ask("질문")
    assert pipeline.calls == []


def test_서버_작업이_실패로_끝나면_그_결과를_돌려준다(connect):
    failed = server_body(status=QueryStatus.FAILED, processing_mode=FinalProcessingMode.ERROR, answer=None, sources=[])
    server = FakeServer(polls=[QueryJobResponse(status=QueryJobStatus.FAILED, result=failed)])
    c, _, pipeline = make(connect, mode=OperatingMode.INTERNAL, server=server)
    result = c.ask("질문")
    assert result.status is QueryStatus.FAILED and result.processed_by is ProcessedBy.SERVER
    assert pipeline.calls == []


@pytest.mark.parametrize("status", [QueryJobStatus.DONE, QueryJobStatus.FAILED])
def test_끝났는데_결과가_없으면_처리_실패(connect, status, caplog):
    server = FakeServer(polls=[QueryJobResponse(status=status, result=None)])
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


def test_서버_결과_변환은_from_domain의_반대다():
    original = QueryResult(query_id="srv-9", status=QueryStatus.ANSWERED, processing_mode=FinalProcessingMode.ECO,
                           processed_by=ProcessedBy.SERVER, operating_mode=OperatingMode.INTERNAL, db_version=3,
                           answer="답", sources=(SOURCE,))
    assert result_from_body(QueryResultBody.from_domain(original)) == original


# ---------------------------------------------------------------- 오프라인 (D-19)

def test_오프라인은_읽기_잠금_안에서_범위를_계산하고_실행한_뒤_이력을_남긴다(connect):
    c, index, pipeline = make(connect)
    result = c.ask("발전기 비상 정지 절차는?")
    assert index.calls == [(2, 1)]                        # applied_level로, 읽기 잠금 안에서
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


def test_파이프라인이_처리_실패를_돌려주면_이력을_남기지_않는다(connect):
    index = FakeIndex()
    c, _, _ = make(connect, index=index, pipeline=FakePipeline(index, device_result(QueryStatus.FAILED)))
    assert c.ask("질문").status is QueryStatus.FAILED
    assert history_rows(connect) == []


def test_첫_동기화_전이면_EmptyLocalIndex(connect):
    c, index, pipeline = make(connect, settings=FakeSettings(applied_level=None))
    with pytest.raises(EmptyLocalIndex):
        c.ask("질문")
    assert index.calls == [] and pipeline.calls == [] and index.index_lock.readers == 0


def test_문서가_없으면_EmptyLocalIndex(connect):
    index = FakeIndex(result_scope=scope(doc_ids=()))
    c, _, pipeline = make(connect, index=index)
    with pytest.raises(EmptyLocalIndex):
        c.ask("질문")
    assert pipeline.calls == [] and index.index_lock.readers == 0


@pytest.mark.parametrize("error", [ValueError("db_version 깨짐"), TypeError("등급"), sqlite3.OperationalError("잠김")])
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
    c, _, _ = make(connect, index=index, pipeline=FakePipeline(index, error=RuntimeError("Chroma 오류")))
    with caplog.at_level(logging.ERROR):
        result = c.ask("질문")
    assert result.status is QueryStatus.FAILED and result.db_version == 57
    assert history_rows(connect) == [] and index.index_lock.readers == 0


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
    original = index.current_scope

    def scope_then_cancel(level):
        c.cancel()
        return original(level)

    index.current_scope = scope_then_cancel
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


def test_설정_값은_0보다_커야_한다(connect):
    with pytest.raises(ValueError):
        make(connect, timeout=0)
    with pytest.raises(ValueError):
        make(connect, poll=-1)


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
