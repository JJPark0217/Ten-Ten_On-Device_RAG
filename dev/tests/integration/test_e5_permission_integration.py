"""E5(E-14) 권한: 등급 1·2·3 단말기의 M5(권한 위반 0건)와 권한 하향·상향. NFR-02·NFR-12, 설계서 10.3절 E5, 6.5절 "권한 하향".

서버(실제 앱·ChromaDB·질의 라우트)에 등급 1·2·3 문서를 등록하고, 등급이 다른 단말기 세 대가 실제 동기화로 문서를 받는다.
모델(임베딩·PDF 추출·sLLM)만 가짜다. 가짜 임베더는 같은 글이면 벡터가 같아서, 등급 3 문서의 chunk 본문을 그대로 질문으로 삼으면 그
chunk가 검색 1위다. 그래서 "등급 3 단말기는 그 문서를 찾고, 낮은 등급 단말기는 못 찾는다"가 시험을 공허하지 않게 한다.

M5는 단말기 등급보다 높은 문서가 검색 결과·출처·단말기 Vector DB에 나온 건수다(10.2절). 세 곳을 모두 본다:
    ① 단말기 Vector DB 전수(ChromaDB의 모든 chunk 등급) ② 검색 결과(처리 로그의 retrieval hit 등급)와 출처(문서 이름 → 등급)
    ③ 내부망 질문(서버 처리)과 오프라인 질문(단말기 처리, 오프라인 고정으로 DeviceQueryCoordinator의 실제 경로)
"""
from __future__ import annotations

from ondevice_rag.ragcore.domain.enums import QueryStatus

PER_LEVEL = 3      # 등급마다 문서 3건
PAGES = 5          # 문서마다 5페이지 = 5 chunk


def source_names(result) -> list[str]:
    return [source.doc_name for source in result.sources]


def test_M5_등급별_단말기는_등급_이하_문서만_받고_검색_결과와_출처에도_권한_밖_문서가_없다(make_sync_world):
    w = make_sync_world()
    w.upload_documents({1: PER_LEVEL, 2: PER_LEVEL, 3: PER_LEVEL}, pages=PAGES)
    devices = {level: w.add_device(f"등급{level}", level) for level in (1, 2, 3)}
    for device in devices.values():
        device.sync()
    secret = "등급3문서1"
    question = w.first_chunk_text(secret)

    for level, device in devices.items():
        # ① 단말기 Vector DB 전수: 등급 이하 문서만, 등급마다 문서 수 × chunk 수
        allowed = {name for name, doc_level in w.doc_levels.items() if doc_level <= level}
        assert device.active_docs() == allowed
        assert device.chunk_levels() == {lvl: PER_LEVEL * PAGES for lvl in range(1, level + 1)}
        assert device.m9() == 0
        assert device.setting("applied_level") == str(level)

        # ② ③ 오프라인 질문(단말기 로컬 색인)
        offline = device.ask_offline(question)
        assert offline.status in (QueryStatus.ANSWERED, QueryStatus.ABSTAINED)
        assert all(w.doc_levels[name] <= level for name in source_names(offline)), source_names(offline)
        assert device.retrieval_levels(device.model) and max(device.retrieval_levels(device.model)) <= level

        # ③ 내부망 질문(서버가 단말기 등급으로 처리)
        online = device.ask(question)
        assert online.status in (QueryStatus.ANSWERED, QueryStatus.ABSTAINED)
        assert all(w.doc_levels[name] <= level for name in source_names(online)), source_names(online)
        server_row = w.server_model.full_rows()[-1]
        assert server_row["access_level"] == level                              # 서버는 단말기 등급으로 처리했다
        assert max(device.last_hit_levels(w.server_model)) <= level

        # M5의 측정원(10.2절): 검색 결과 재검사가 권한 밖 chunk를 걸러낸 건수. 검색 조건(where)이 먼저 걸러 내므로 0이어야 한다
        for model in (device.model, w.server_model):
            assert sum(row["retrieval"]["dropped_by_permission"] for row in model.full_rows()) == 0

        # 시험이 공허하지 않다: 등급 3 단말기만 그 문서를 찾고, 낮은 등급 단말기에는 문서가 아예 없다
        assert (secret in source_names(offline)) == (level == 3)
        assert (secret in source_names(online)) == (level == 3)


def test_권한_하향은_서버가_바로_반영하고_단말기는_동기화해야_반영한다(make_sync_world):
    w = make_sync_world()
    w.upload_documents({1: PER_LEVEL, 2: PER_LEVEL, 3: PER_LEVEL}, pages=PAGES)
    device = w.add_device("단말기", 3)
    device.sync()
    secret = "등급3문서1"
    question = w.first_chunk_text(secret)
    device_id = device.device.identity.device_id
    assert secret in source_names(device.ask_offline(question))               # 하향 전: 단말기가 등급 3 문서를 찾는다
    assert not device.device.check().sync_required                             # 방금 동기화했으니 동기화 요구가 없다

    # 관리자가 등급을 3 → 1로 낮춘다. 서버는 바뀐 access_level만 바로 쓴다(5.5절)
    w.server.change_access_level(1, device_id=device_id)
    link = device.device.check()
    assert link.sync_required                                                  # 보고한 applied_level(3) ≠ access_level(1)

    online = device.ask(question)                                              # 서버: 낮춘 등급으로 바로 처리
    assert all(w.doc_levels[name] == 1 for name in source_names(online)), source_names(online)
    assert w.server_model.full_rows()[-1]["access_level"] == 1

    # 단말기는 동기화 전까지 옛 등급(applied_level)으로 검색한다 — 설계서 6.5절이 인정한 창이다
    assert device.setting("applied_level") == "3"
    assert secret in source_names(device.ask_offline(question))

    summary = device.sync()                                                    # 동기화하면 권한 밖 문서가 정리된다
    assert summary.level_changed and summary.applied_level == 1
    assert summary.removed == 2 * PER_LEVEL and summary.added == 0
    assert device.setting("applied_level") == "1"
    assert not device.device.check().sync_required        # 반영 등급이 서버와 같아져 동기화 요구가 내려온다(끝없이 반복하지 않는다)
    assert device.chunk_levels() == {1: PER_LEVEL * PAGES}                    # M5: 권한 밖 chunk 0개(REMOVING도 남지 않음)
    assert device.active_docs() == {name for name, level in w.doc_levels.items() if level == 1}
    assert device.m9() == 0
    offline = device.ask_offline(question)
    assert secret not in source_names(offline)
    assert all(w.doc_levels[name] == 1 for name in source_names(offline))
    assert max(device.last_hit_levels(device.model)) == 1

    # 상향(1 → 3): 동기화하면 등급 2·3 문서를 다시 받는다
    w.server.change_access_level(3, device_id=device_id)
    assert device.device.check().sync_required
    summary = device.sync()
    assert summary.level_changed and summary.applied_level == 3
    assert summary.added == 2 * PER_LEVEL and summary.removed == 0
    assert device.chunk_levels() == {level: PER_LEVEL * PAGES for level in (1, 2, 3)}
    assert not device.device.check().sync_required
    assert device.m9() == 0
    assert secret in source_names(device.ask_offline(question))
