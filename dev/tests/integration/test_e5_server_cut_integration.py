"""E5(E-14) 전환: 서버가 처리하는 도중 연결이 끊긴 20문항이 모두 단말기에서 답변 또는 보류로 끝난다(M11 = 100%). NFR-15, FR-19.

설계서 10.2절 M11은 "처리 중 서버를 끊거나 서버가 답할 수 없다는 응답(429·5xx·조회 중 404·401 TOKEN_INVALID)을 받았을 때, 같은
질문이 단말기에서 답변 또는 보류로 끝난 비율"이다. 이 시험은 그중 **처리 중 연결 끊김**만 20번 센다. 나머지 사건은
test_query_switch_integration.py(S1~S9)가 사건마다 본다. M11 전체 수치는 둘을 합쳐 읽는다.

문항마다: 서버 sLLM을 멈춰 서버가 처리 중일 때(GatedEngine.entered) 서버 연결을 끊는다. 단말기는 조회 실패로 같은 질문을 로컬에서 처리한다.
20문항 중 14문항은 단말기 근거가 충분해 답변, 6문항은 근거 유사도가 낮아 보류가 되게 한다(M11은 둘 다 성공으로 센다).
"""
from __future__ import annotations

from ondevice_rag.ragcore.domain.enums import OperatingMode, ProcessedBy, QueryStatus

from .device_harness import chunk, wait_until

QUESTIONS = 20
ANSWERABLE = 14


def test_M11_서버가_처리하는_도중_끊긴_20문항이_모두_단말기에서_끝난다(make_world):
    w = make_world(device_chunks=[chunk(1, 1)], device_docs=[(1, 1)], server_chunks=[chunk(1, 1)], server_docs=[(1, 1)])
    engine = w.server_model.engine
    results = []
    for i in range(QUESTIONS):
        # 마지막 6문항은 단말기 근거 유사도를 낮춰 보류가 나오게 한다. 서버는 늘 답변 경로라야 sLLM에 닿는다
        w.device_model.store.items = [chunk(1, 1, similarity=0.9 if i < ANSWERABLE else 0.1)]
        w.server.down = False
        engine.entered.clear()                        # 문항마다 지운다(안 지우면 둘째 문항부터 처리 중을 기다리지 않고 지나간다)
        engine.block()
        # 문항을 가르는 글자는 숫자가 아니어야 한다(숫자는 질문 분석이 문서 버전 조건으로 읽어 검색 결과가 없어진다)
        asking = w.stack.ask_in_thread(f"{chr(0xAC00 + i * 7)} 펌프 점검 방법은?")
        assert engine.entered.wait(10), f"{i}번 문항: 서버가 처리를 시작하지 않았습니다"
        w.server.down = True                          # 서버가 처리 중일 때 끊긴다
        asking.finish()
        engine.release()
        wait_until(lambda: len(w.server_model.full_rows()) == i + 1, what=f"{i}번 문항의 서버 작업이 끝남")
        assert asking.error is None, asking.error
        results.append(asking.result)

    done = [r for r in results if r.status in (QueryStatus.ANSWERED, QueryStatus.ABSTAINED)
            and r.processed_by is ProcessedBy.DEVICE and r.operating_mode is OperatingMode.OFFLINE]
    assert len(done) / QUESTIONS == 1.0                                       # M11 = 100%
    assert sum(r.status is QueryStatus.ANSWERED for r in results) == ANSWERABLE
    assert sum(r.status is QueryStatus.ABSTAINED for r in results) == QUESTIONS - ANSWERABLE

    rows = w.device_model.full_rows()                                         # 단말기가 처리한 20건의 전체 형식 줄
    assert len(rows) == QUESTIONS
    assert all(r["operating_mode"] == "OFFLINE" and r["switched_to_offline"] is True and r["processed_by"] == "DEVICE"
               for r in rows)
    history = w.stack.history_rows()                                          # 오프라인 이력(사후 검증 대상) 20건
    assert len(history) == QUESTIONS
    assert all(h["upload_status"] == "PENDING" and h["switched_to_offline"] == 1 for h in history)
