"""통합 시험: 내부망 질의 왕복 (FR-20, M5·NFR-02·12). 설계: 질의_왕복·전환_통합_시험_설계.md의 R1~R7.

단말기 DeviceQueryCoordinator(실제) → ServerApiClient(실제) → 서버 질의 라우트·QueryJobBoard·ServerQueryService·
공통 코어 QueryPipeline(실제, 가짜 모델) → 단말기 결과. 모델과 Vector DB만 가짜라 "답이 맞다"가 아니라 경로·상태·로그를 본다.
"""
from __future__ import annotations

import time
import uuid

import httpx
import pytest

from ondevice_rag.device.models import DeviceNotActive, ServerApiError
from ondevice_rag.device.query.device_query_coordinator import QueryCancelled
from ondevice_rag.device.remote.server_api_client import ServerApiClient
from ondevice_rag.ragcore.domain.enums import (
    AbstainReason,
    DeviceStatus,
    OperatingMode,
    ProcessedBy,
    QueryJobStatus,
    QueryStatus,
)

from .device_harness import chunk, wait_until

QUESTION = "펌프 점검 방법은?"


def test_R1_내부망_답변은_서버_결과로_돌아오고_이력을_남기지_않는다(make_world):
    w = make_world(server_chunks=[chunk(1, 1)], server_docs=[(1, 1)])
    result = w.stack.ask(QUESTION)
    assert result.status is QueryStatus.ANSWERED
    assert result.processed_by is ProcessedBy.SERVER and result.operating_mode is OperatingMode.INTERNAL
    assert [source.doc_name for source in result.sources] == ["매뉴얼1"]
    assert w.stack.history_rows() == []                                    # 서버가 답한 질문은 사후 검증 대상이 아니다
    server_rows = w.server_model.full_rows()
    assert len(server_rows) == 1 and server_rows[0]["operating_mode"] == "INTERNAL"
    assert server_rows[0]["access_level"] == 2                             # 서버는 단말기의 등급으로 처리했다
    assert w.device_model.full_rows() == []                                # 단말기는 파이프라인을 돌리지 않았다
    summary = [row for row in w.device_model.log_rows() if row["query_id"] == result.query_id]
    assert len(summary) == 1 and summary[0]["operating_mode"] == "INTERNAL"   # D-39 요약 줄
    assert w.server.query_jobs.active_count() == 1                         # 끝난 작업도 결과를 보관한다(설계 5.6절 10분)


def test_R2_서버_단계가_단말기_진행_표시에_보인다(make_world):
    w = make_world(server_chunks=[chunk(1, 1)], server_docs=[(1, 1)])
    w.server_model.engine.block()                                          # 서버가 답변 생성 단계에서 멈춘다
    asking = w.stack.ask_in_thread(QUESTION)
    assert w.server_model.engine.entered.wait(10)
    wait_until(lambda: w.stack.progress.snapshot().stage == "generate", what="진행 단계 generate")
    assert w.stack.progress.snapshot().label == "답변 생성 중"
    w.server_model.engine.release()
    asking.finish()
    assert asking.error is None and asking.result.status is QueryStatus.ANSWERED


def test_R3_서버는_단말기_등급_밖_문서를_결과와_출처에_내지_않는다(make_world):
    # 등급 2 단말기. 서버 범위에는 등급 1 문서만 있고, 가짜 Vector DB는 권한 필터를 무시하고 등급 3 chunk도 돌려준다(M5)
    secret = chunk(2, 3, text="기밀 절차", similarity=0.95)
    w = make_world(server_chunks=[secret, chunk(1, 1)], server_docs=[(1, 1)])
    result = w.stack.ask(QUESTION)
    assert result.status is QueryStatus.ANSWERED
    assert [source.doc_name for source in result.sources] == ["매뉴얼1"]    # 등급 3 문서는 출처에 없다
    row, = w.server_model.full_rows()
    assert row["retrieval"]["dropped_by_permission"] >= 1                  # 검색기가 걸러 낸 건수가 처리 로그에 남는다
    assert all(item["access_level"] <= 2 for item in row["retrieval"]["first"])
    assert all(item["doc_name"] != "매뉴얼2" for item in row["evidence"])


def test_R4_근거가_없으면_서버_보류가_단말기에_보류로_돌아온다(make_world):
    w = make_world(server_chunks=[], server_docs=[(1, 1)])
    result = w.stack.ask(QUESTION)
    assert result.status is QueryStatus.ABSTAINED and result.abstain is not None
    assert result.abstain.reason is AbstainReason.NO_RESULT and result.sources == ()
    assert result.processed_by is ProcessedBy.SERVER
    assert w.stack.history_rows() == []


def test_R5_승인_전에는_질문을_받지_않는다(make_world):
    w = make_world(approve=False)
    with pytest.raises(DeviceNotActive):
        w.stack.ask(QUESTION)
    assert w.server.query_jobs.active_count() == 0 and not any(r[0] == "POST" and r[1].endswith("/queries")
                                                                for r in w.server.requests)


def test_R5_질문_직전에_사용_중지되면_서버가_403으로_거절하고_단말기가_상태를_저장한다(make_world):
    w = make_world(server_chunks=[chunk(1, 1)], server_docs=[(1, 1)])
    w.server.suspend()                                                     # heartbeat 없이 바로 질문: 단말기는 아직 ACTIVE·연결됨으로 안다
    with pytest.raises(DeviceNotActive):
        w.stack.ask(QUESTION)
    assert w.device.settings.device_status is DeviceStatus.SUSPENDED       # 403 DEVICE_SUSPENDED를 받고 저장
    assert ("POST", "/api/v1/queries", 403) in w.server.responses
    assert w.stack.history_rows() == []                                    # 오프라인으로 답하지 않는다(5.5절)
    with pytest.raises(DeviceNotActive):                                   # 이후 질문은 서버에 묻지도 않고 거절
        w.stack.ask(QUESTION)


def test_R6_같은_client_query_id의_재제출은_같은_작업이다(make_world):
    # 코디네이터는 ask마다 id를 새로 만들어 이 경로를 타지 않는다. 재시도 정책(12장 21번)의 전제를 클라이언트로 직접 본다
    w = make_world(server_chunks=[chunk(1, 1)], server_docs=[(1, 1)])
    w.server_model.engine.block()
    client_query_id = uuid.uuid4().hex
    first = w.device.api.submit_query(QUESTION, client_query_id)
    assert w.server_model.engine.entered.wait(10)
    second = w.device.api.submit_query(QUESTION, client_query_id)          # 응답 유실 뒤 재시도
    assert second.job_id == first.job_id and w.server.query_jobs.active_count() == 1
    other = w.device.api.submit_query(QUESTION, uuid.uuid4().hex)          # 다른 id는 새 작업이고, 같은 단말기의 이전 작업은 취소된다
    assert other.job_id != first.job_id and w.server.query_jobs.active_count() == 1
    with pytest.raises(ServerApiError) as gone:
        w.device.api.poll_query(first.job_id)
    assert gone.value.status == 404
    w.server_model.engine.release()


def test_R7_사용자가_취소하면_서버_작업을_지우고_이력을_남기지_않는다(make_world):
    w = make_world(server_chunks=[chunk(1, 1)], server_docs=[(1, 1)])
    w.server_model.engine.block()
    asking = w.stack.ask_in_thread(QUESTION)
    assert w.server_model.engine.entered.wait(10)
    w.stack.coordinator.cancel()
    asking.finish()
    assert isinstance(asking.error, QueryCancelled)
    assert w.server.query_jobs.active_count() == 0                         # 단말기가 서버 작업을 취소했다(DELETE)
    assert ("DELETE" in [r[0] for r in w.server.requests])
    assert w.stack.history_rows() == [] and w.device_model.full_rows() == []
    w.server_model.engine.release()                                        # 막혔던 서버 처리는 풀린 뒤 단계 사이에서 취소를 보고 끝난다
    wait_until(lambda: any(row["cancelled"] for row in w.server_model.full_rows()), what="서버 처리 로그의 cancelled")


def test_R3b_문서_범위_안이어도_chunk_등급이_단말기_등급보다_높으면_내지_않는다(make_world):
    # R3은 서버 문서 범위(doc_id)에서 걸러지는 경우다. 여기서는 범위 안의 문서 1번인데 chunk 메타데이터의 등급이 3이다(M5의
    # 등급 검사 자체). 검색기의 등급 필터가 빠지면 이 chunk가 출처에 실린다
    w = make_world(server_chunks=[chunk(1, 3, text="기밀 절차", similarity=0.95), chunk(1, 1)], server_docs=[(1, 1)])
    result = w.stack.ask(QUESTION)
    assert result.status is QueryStatus.ANSWERED and len(result.sources) == 1
    row, = w.server_model.full_rows()
    assert row["retrieval"]["dropped_by_permission"] >= 1
    assert all(item["access_level"] <= 2 for item in row["retrieval"]["first"])


def test_R8_조회_직후에_취소해도_받은_서버_결과를_버린다(make_world):
    w = make_world(server_chunks=[chunk(1, 1)], server_docs=[(1, 1)])
    real_poll = w.device.api.poll_query

    def poll_then_cancel(job_id, **kwargs):
        reply = real_poll(job_id, **kwargs)
        if reply.status is not QueryJobStatus.RUNNING:
            w.stack.coordinator.cancel()                                   # 결과를 받은 바로 그 순간 사용자가 취소
        return reply
    w.device.api.poll_query = poll_then_cancel
    with pytest.raises(QueryCancelled):
        w.stack.ask(QUESTION)
    assert w.stack.history_rows() == []


def _wait_done(w, job_id: str):
    reply = [None]

    def finished():
        reply[0] = w.device.api.poll_query(job_id)
        return reply[0].status is not QueryJobStatus.RUNNING
    wait_until(finished, what="서버 작업 종료")
    return reply[0]


def test_R9_끝난_작업은_결과를_보관_시간이_지나면_지운다(make_world):
    w = make_world(server_chunks=[chunk(1, 1)], server_docs=[(1, 1)])
    job = w.device.api.submit_query(QUESTION, uuid.uuid4().hex)
    assert _wait_done(w, job.job_id).status is QueryJobStatus.DONE         # 보관 중에는 다시 조회해도 같은 결과
    assert w.device.api.poll_query(job.job_id).result is not None
    board = w.server.query_jobs
    real_clock = board._clock
    board._clock = lambda: real_clock() + 601.0                            # 10분(RESULT_TTL_S)이 지났다
    with pytest.raises(ServerApiError) as expired:
        w.device.api.poll_query(job.job_id)
    assert expired.value.status == 404 and board.active_count() == 0


def test_R10_서버_처리_중에_단말기_등급이_내려가면_결과를_주지_않는다(make_world):
    w = make_world(server_chunks=[chunk(1, 1)], server_docs=[(1, 1)])
    w.server_model.engine.block()
    job = w.device.api.submit_query(QUESTION, uuid.uuid4().hex)
    assert w.server_model.engine.entered.wait(10)
    w.server.change_access_level(1)                                        # 관리자가 등급을 2에서 1로 내렸다(12장 33번)
    w.server_model.engine.release()
    reply = _wait_done(w, job.job_id)
    assert reply.status is QueryJobStatus.FAILED                           # 등급 2로 처리한 답은 등급 1 단말기에 전달하지 않는다
    assert reply.result is not None and reply.result.status == QueryStatus.FAILED.value and not reply.result.answer


def test_R11_다른_단말기의_작업은_조회도_취소도_못_한다(make_world):
    w = make_world(server_chunks=[chunk(1, 1)], server_docs=[(1, 1)])
    w.server_model.engine.block()
    job = w.device.api.submit_query(QUESTION, uuid.uuid4().hex)
    assert w.server_model.engine.entered.wait(10)
    token = w.server.register_other_device("223e4567-e89b-42d3-a456-426614174002", "b" * 64)
    with ServerApiClient("http://server.test", lambda: token, transport=httpx.MockTransport(w.server.handle),
                         sleep=lambda seconds: None) as other:
        with pytest.raises(ServerApiError) as peeked:
            other.poll_query(job.job_id)
        assert peeked.value.status == 404
        with pytest.raises(ServerApiError) as cancelled:
            other.cancel_query(job.job_id)
        assert cancelled.value.status == 404
    assert w.server.query_jobs.active_count() == 1                         # 주인의 작업은 그대로다
    assert w.device.api.poll_query(job.job_id).status is QueryJobStatus.RUNNING
    w.server_model.engine.release()
