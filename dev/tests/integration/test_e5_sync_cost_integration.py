"""E5(E-14) 동기화 비용: 문서 10건이 바뀐 뒤 증분 동기화와 전체 재동기화의 비용 비교(M10). NFR-14, 설계서 10.2절 M10·10.3절 E5.

같은 상태(문서 30건)로 동기화해 둔 단말기 둘 중 하나는 일반 동기화(증분), 하나는 전체 재동기화를 한다. 서버에서는 문서 5건을 지우고
5건을 등록했다(변경 10건). 비용은 동기화마다 chunk 페이지 요청 수, chunk 응답의 전송 바이트(서버가 보낸 길이, gzip 압축 크기),
걸린 시간을 잰다.

단언은 시간이 아니라 구조적 관계다(시간은 기록만 한다. 환경에 따라 흔들린다): 증분은 새 문서분만 받고 전체는 목표 문서 전부를 받는다.
설계서 10.7절의 전체 재동기화 기준선(chunk 2만 개, 전송 30.6MB, 반영 24.9초)은 규모가 달라 비교하지 않는다. 문서 30건×5 chunk다.
E5_RECORD_DIR 환경 변수가 있으면 측정값을 거기에 JSON으로 남긴다(E-18 실험 기록).
"""
from __future__ import annotations

DOCS = 30       # 변경 전 문서 수
CHANGED = 5     # 지우는 문서 수 = 새로 등록하는 문서 수(변경 10건)
PAGES = 5       # 문서마다 5 chunk. 단말기 chunk 페이지 크기가 200이라 문서 하나가 요청 한 번이다


def test_M10_문서_10건_변경_뒤_증분은_새_문서만_받고_전체는_목표_전부를_받는다(make_sync_world):
    w = make_sync_world()
    old = w.upload_documents({1: DOCS}, pages=PAGES)
    inc, full = w.add_device("증분", 1), w.add_device("전체", 1)
    for device in (inc, full):
        device.sync()
        assert len(device.active_docs()) == DOCS
    first = inc.last_sync                                                       # 처음 받을 때의 비용(참고)

    assert not inc.device.check().sync_required       # 변경 전에는 동기화 요구가 없다
    w.delete_documents(old[:CHANGED])
    new = w.upload_documents({1: CHANGED}, pages=PAGES, prefix="신규")
    target = set(old[CHANGED:]) | set(new)
    assert len(target) == DOCS

    link = inc.device.check()                         # DB 버전이 달라져 동기화 요구가 생긴다
    assert link.server_db_version == w.server.server_db_version and link.sync_required
    inc.sync()
    assert not inc.device.check().sync_required       # 동기화가 끝나면 내려온다
    full.sync(full=True)
    a, b = inc.last_sync, full.last_sync

    # 일반 동기화: 새 문서 5건만 받고 5건을 정리한다. 전체 재동기화: 목표 문서 30건을 모두 새로 받는다(요청 수 6배)
    assert (a["full_resync"], a["added"], a["removed"]) == (False, CHANGED, CHANGED)
    assert b["full_resync"] is True
    assert a["chunk_requests"] == CHANGED
    assert b["chunk_requests"] == DOCS
    # 전송량도 요청 수에 비례한다(문서 크기가 같으므로). 길이 헤더를 못 읽어 본문 길이로 대신한 응답이 없어야 압축 크기를 잰 것이다
    assert a["chunk_size_header_missing"] == 0 and b["chunk_size_header_missing"] == 0
    assert 0 < a["chunk_bytes"] <= b["chunk_bytes"] / 2
    # 결과는 같다: 두 단말기 모두 서버 목표와 같은 문서를 갖고 저장소 불일치가 없다
    assert inc.active_docs() == full.active_docs() == target
    assert inc.m9() == 0 and full.m9() == 0
    assert inc.chunk_levels() == full.chunk_levels() == {1: DOCS * PAGES}

    w.record("M10", {"documents": DOCS, "changed": CHANGED * 2, "chunks_per_document": PAGES,
                     "first_sync": first, "incremental": a, "full_resync": b,
                     "bytes_ratio_incremental_over_full": round(a["chunk_bytes"] / b["chunk_bytes"], 3),
                     "note": "시간은 기록만 한다. 전송 바이트는 서버가 보낸 chunk 응답의 content-length(gzip)"})
