"""통합 시험: 처리 중 오프라인 전환 (FR-19, NFR-15, M11). 설계: 질의_왕복·전환_통합_시험_설계.md의 S1~S9, S10·S11은 ISS-147 ③에서 더함.

내부망 모드로 질문을 보냈는데 서버가 못 답하거나 끊기면 같은 질문을 단말기가 처리한다. 모든 전환 시나리오에서 같은 세 가지가 함께 맞아야 한다:
① 단말기 처리 로그 한 줄이 operating_mode=OFFLINE·switched_to_offline=true·단말기 처리(RuleAwarePipeline이 선택 인자를 안쪽
QueryPipeline에 넘겨야 한다, PR #35·#42) ② offline_history에 PENDING 한 건(질문·당시 등급) ③ 전환 안내 문구.
서버 쪽 사건은 가능한 한 실제 동작으로 만든다(서버 꺼짐, 질의 파이프라인 미조립 503, 관리자 토큰 재설정 뒤 401, 서버 처리 지연).
실제 서버가 만들 수 없는 429·조회 중 404·4xx만 응답을 주입한다(RealDeviceServer.fault).
"""
from __future__ import annotations

import pytest

from ondevice_rag.device.models import EmptyLocalIndex, ServerApiError
from ondevice_rag.device.query.device_query_coordinator import (
    SERVER_UNAVAILABLE_NOTICE,
    SWITCH_NOTICE,
    TOKEN_REJECTED_NOTICE,
)
from ondevice_rag.ragcore.domain.enums import OperatingMode, ProcessedBy, QueryStatus

from .device_harness import chunk, wait_until

QUESTION = "펌프 점검 방법은?"
QUERIES = "/api/v1/queries"
ANSWERABLE = dict(device_chunks=[chunk(1, 1)], device_docs=[(1, 1)], server_chunks=[chunk(1, 1)], server_docs=[(1, 1)])


def assert_switched(w, result, notice: str) -> None:
    """전환 시나리오 공통 확인: 단말기 답변 · 처리 로그 · 오프라인 이력 · 안내 문구."""
    assert result.status is QueryStatus.ANSWERED
    assert result.processed_by is ProcessedBy.DEVICE and result.operating_mode is OperatingMode.OFFLINE
    row, = w.device_model.full_rows()                                      # 단말기가 처리한 한 건의 전체 형식 줄
    assert row["query_id"] == result.query_id
    assert row["operating_mode"] == "OFFLINE" and row["switched_to_offline"] is True and row["processed_by"] == "DEVICE"
    history, = w.stack.history_rows()
    assert history["question"] == QUESTION and history["upload_status"] == "PENDING"
    assert history["switched_to_offline"] == 1 and history["access_level_at_query"] == 2
    assert result.risk_level is not None and history["risk_level"] == result.risk_level.value   # 질의 경로가 위험도를 넘긴다(ISS-124)
    assert w.stack.progress.snapshot().notice == notice


def test_S1_서버_연결이_끊기면_같은_질문을_단말기가_답한다(make_world):
    w = make_world(**ANSWERABLE)
    w.server.down = True                                                   # 연결 성공 직후라 단말기는 INTERNAL로 시작한다
    assert_switched(w, w.stack.ask(QUESTION), SWITCH_NOTICE)
    assert w.server_model.full_rows() == []                                # 서버는 이 질문을 처리하지 못했다


def test_S2_서버의_질의_기능이_조립되지_않았으면_503으로_전환한다(make_world):
    w = make_world(with_server_pipeline=False, device_chunks=[chunk(1, 1)], device_docs=[(1, 1)])
    w.server.allow_5xx = True                                              # 실제 라우트의 503({detail})을 일부러 본다
    assert_switched(w, w.stack.ask(QUESTION), SERVER_UNAVAILABLE_NOTICE)
    assert ("POST", QUERIES, 503) in w.server.responses


def test_S3_서버가_429로_거절하면_전환한다(make_world):
    w = make_world(**ANSWERABLE)
    w.server.fault("POST", QUERIES, 429)
    assert_switched(w, w.stack.ask(QUESTION), SERVER_UNAVAILABLE_NOTICE)


def test_S4_조회_중_작업이_사라지면_취소하지_않고_전환한다(make_world):
    w = make_world(**ANSWERABLE)
    w.server.fault("GET", QUERIES + "/", 404)                              # 서버 재시작으로 작업이 없어진 상황
    assert_switched(w, w.stack.ask(QUESTION), SERVER_UNAVAILABLE_NOTICE)
    assert not any(method == "DELETE" for method, _ in w.server.requests)  # 이미 없는 작업이라 취소 요청도 보내지 않는다


def test_S5_서버가_토큰을_거절하면_전환한다(make_world):
    w = make_world(**ANSWERABLE)
    w.server.reset_token()                                                 # heartbeat 없이 바로 질문: 단말기는 아직 옛 토큰으로 연결됨으로 안다
    assert_switched(w, w.stack.ask(QUESTION), TOKEN_REJECTED_NOTICE)
    assert ("POST", QUERIES, 401) in w.server.responses


def test_S6_서버가_제한_시간_안에_답하지_않으면_서버_작업을_취소하고_전환한다(make_world):
    w = make_world(server_timeout_s=0.3, **ANSWERABLE)
    w.server_model.engine.block()                                          # 서버 처리가 멈춘다
    assert_switched(w, w.stack.ask(QUESTION), SWITCH_NOTICE)
    assert w.server.query_jobs.active_count() == 0                         # 단말기가 서버 작업을 취소해 작업판에서 사라졌다
    w.server_model.engine.release()                                        # 막힌 서버 처리는 풀린 뒤 단계 사이에서 취소를 보고 끝난다
    wait_until(lambda: any(row["cancelled"] for row in w.server_model.full_rows()), what="서버 처리 로그의 cancelled")


def test_S7_서버가_4xx로_거절하면_전환하지_않고_오류로_올린다(make_world):
    w = make_world(**ANSWERABLE)
    w.server.fault("POST", QUERIES, 422)                                   # 단말기에서 답해도 풀리지 않는 거절(6.3절)
    with pytest.raises(ServerApiError) as rejected:
        w.stack.ask(QUESTION)
    assert rejected.value.status == 422
    assert w.stack.history_rows() == [] and w.device_model.full_rows() == []
    assert w.stack.progress.snapshot().notice is None                      # 전환 안내도 없다


def test_S8_오프라인_고정은_전환이_아니라_처음부터_오프라인이다(make_world):
    w = make_world(**ANSWERABLE)
    with w.device.connect() as conn:
        conn.execute("INSERT INTO device_settings (key, value) VALUES ('offline_locked', 'true') "
                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value")
    result = w.stack.ask(QUESTION)
    assert result.status is QueryStatus.ANSWERED and result.operating_mode is OperatingMode.OFFLINE_LOCKED
    row, = w.device_model.full_rows()
    assert row["operating_mode"] == "OFFLINE_LOCKED" and row["switched_to_offline"] is False     # M11 분모에서 구분된다
    history, = w.stack.history_rows()
    assert history["switched_to_offline"] == 0
    assert w.stack.progress.snapshot().notice is None
    assert not any(path == QUERIES for _, path in w.server.requests)       # 서버에 묻지 않았다


def test_S8_끊김이_확인된_뒤의_질문은_처음부터_오프라인이다(make_world):
    w = make_world(**ANSWERABLE)
    w.server.down = True
    w.device.check(times=2)                                                # heartbeat 두 번 실패 → 끊김 판정
    result = w.stack.ask(QUESTION)
    assert result.operating_mode is OperatingMode.OFFLINE
    row, = w.device_model.full_rows()
    assert row["operating_mode"] == "OFFLINE" and row["switched_to_offline"] is False
    assert w.stack.progress.snapshot().notice is None
    assert not any(path == QUERIES for _, path in w.server.requests)


def test_S9_단말기에_문서가_없으면_전환해도_답하지_못한다(make_world):
    w = make_world(device_docs=[], server_chunks=[chunk(1, 1)], server_docs=[(1, 1)])
    w.server.down = True
    with pytest.raises(EmptyLocalIndex):
        w.stack.ask(QUESTION)
    assert w.stack.progress.snapshot().notice == SWITCH_NOTICE             # 전환은 했지만 성공이 아니다(M11에서 실패로 센다)
    assert w.stack.history_rows() == [] and w.device_model.full_rows() == []


def _break_server_model(w) -> None:
    """서버 sLLM 호출이 실패하게 만든다(Ollama 꺼짐과 같다). 파이프라인이 처리 실패 결과를 내고 작업은 FAILED(ERROR)가 된다."""
    def unavailable(prompt, options):
        raise ConnectionError("Ollama에 연결하지 못했습니다")

    w.server_model.engine.generate = unavailable


def test_S10_서버가_질문을_처리하지_못하면_같은_질문을_단말기가_답한다(make_world):
    # ISS-147 ③: 서버 작업이 처리 실패(ERROR)로 끝나면 429·5xx와 같이 단말기에서 답한다
    w = make_world(**ANSWERABLE)
    _break_server_model(w)
    assert_switched(w, w.stack.ask(QUESTION), SERVER_UNAVAILABLE_NOTICE)
    assert any(method == "GET" and path.startswith(QUERIES + "/") and status == 200
               for method, path, status in w.server.responses)                  # 서버가 FAILED 작업을 정상 응답으로 알렸다


def test_S11_등급_반영_대기_중인_단말기는_서버_실패를_단말기에서_답하지_않는다(make_world):
    # ISS-147 ③: 관리자가 등급을 2에서 1로 내렸지만 단말기는 아직 동기화하지 않아 등급 2 문서를 가지고 있다.
    # 이때 서버가 실패하면 단말기가 그 문서로 답하지 않게, 서버가 실패 원인을 권한 등급 하락으로 알린다
    w = make_world(device_chunks=[chunk(1, 2)], device_docs=[(1, 2)], server_chunks=[chunk(2, 1)], server_docs=[(2, 1)])
    device_id = w.server.only_device().device_id                               # 단말기가 등급 2로 동기화를 마쳤다고 보고한 상태(S-27)
    assert w.server._admin(lambda s: s.record_sync_complete(device_id, db_version=7, applied_level=2))
    w.server.change_access_level(1)
    _break_server_model(w)
    result = w.stack.ask(QUESTION)
    assert result.status is QueryStatus.FAILED and result.processed_by is ProcessedBy.SERVER
    assert w.stack.history_rows() == [] and w.device_model.full_rows() == []  # 단말기 문서(등급 2)로 답하지 않았다
    assert w.stack.progress.snapshot().notice is None
