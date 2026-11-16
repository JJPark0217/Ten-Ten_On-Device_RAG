"""E-07 검사 스크립트를 실제 ChromaVectorStore(PR #31 어댑터)로 쓴 저장소에 돌려 본다(T-05 통합 확인).

test_check_store_consistency.py는 chromadb를 직접 써서 저장소를 만든다. 여기서는 서버(ingestion_worker)·단말기(LocalIndexSwitcher)가
실제로 쓰는 어댑터의 add_chunks·delete_chunks_of_document·drop_collection으로 만들어, 어댑터가 저장한 메타데이터(doc_id 정수 등)와
컬렉션 이름을 스크립트가 그대로 읽는지 본다. 임베딩 모델은 쓰지 않는다(정규화된 벡터).
"""
from __future__ import annotations

import numpy as np
import pytest

pytest.importorskip("chromadb")

from ondevice_rag.ragcore.adapters.chroma_vector_store import ChromaVectorStore  # noqa: E402
from ondevice_rag.ragcore.domain.objects import ChunkRecord  # noqa: E402

from .test_check_store_consistency import csc, k, kinds, make_device, make_server  # noqa: E402

SERVER_COLLECTION = "manual_chunks"
DIM = 4


def records(doc_id: int, count: int, name: str = "매뉴얼", version: str = "1", level: int = 1):
    return [
        ChunkRecord(chunk_id=f"{doc_id}-{i:05d}", doc_id=doc_id, doc_name=name, version=version, page=i // 10 + 1,
                    section=f"섹션{i}", access_level=level, equipment="공통", text=f"본문 {doc_id}-{i}", chunk_seq=i)
        for i in range(count)
    ]


def vectors(count: int) -> np.ndarray:
    rng = np.random.default_rng(count)
    v = rng.normal(size=(count, DIM)).astype(np.float32)
    return v / np.linalg.norm(v, axis=1, keepdims=True)


def ingest(store: ChromaVectorStore, doc_id: int, count: int, collection: str | None = None) -> None:
    """ingestion_worker·LocalIndexSwitcher와 같은 방식: ChunkRecord와 벡터를 add_chunks로 넣는다."""
    store.add_chunks(records(doc_id, count), vectors(count), collection=collection)


@pytest.fixture
def store(tmp_path):
    return ChromaVectorStore(tmp_path / "chroma")


# ---------------------------------------------------------------- 서버


def test_어댑터가_쓴_메타데이터의_doc_id를_정수로_읽는다(tmp_path, store):
    ingest(store, 1, 3, SERVER_COLLECTION)
    ingest(store, 12, 2, SERVER_COLLECTION)
    assert csc.read_chroma_counts(tmp_path / "chroma") == {SERVER_COLLECTION: {1: 3, 12: 2}}


def test_서버_등록_직후는_일치한다(tmp_path, store):
    make_server(tmp_path, [(1, "REGISTERED", 3), (2, "REGISTERED", 2)])
    ingest(store, 1, 3, SERVER_COLLECTION)
    ingest(store, 2, 2, SERVER_COLLECTION)
    ingest(store, 2, 2, SERVER_COLLECTION)   # 같은 chunk_id를 다시 넣어도(upsert) 두 번 세지 않는다
    report = csc.check_server(tmp_path)
    assert report.m9 == 0 and report.documents_checked == 2


def test_서버_chunk를_일부만_지우면_불일치(tmp_path, store):
    make_server(tmp_path, [(1, "REGISTERED", 3)])
    ingest(store, 1, 3, SERVER_COLLECTION)
    # 등록 도중 강제 종료로 chunk가 덜 들어간 상황: 같은 문서를 지우고 2개만 다시 넣는다
    assert store.delete_chunks_of_document(1, collection=SERVER_COLLECTION) == 3
    store.add_chunks(records(1, 3)[:2], vectors(3)[:2], collection=SERVER_COLLECTION)
    assert kinds(csc.check_server(tmp_path)) == [k(1, "count_mismatch")]


def test_서버_삭제_도중_끊겨_DELETING과_chunk가_남은_상태(tmp_path, store):
    make_server(tmp_path, [(1, "DELETING", 3)])
    ingest(store, 1, 3, SERVER_COLLECTION)
    assert kinds(csc.check_server(tmp_path)) == [k(1, "unfinished")]
    assert csc.check_server(tmp_path, allow_inflight=True).m9 == 0
    store.delete_chunks_of_document(1, collection=SERVER_COLLECTION)   # 복구가 chunk를 지운 뒤에도 행이 남아 있으면 여전히 미완료
    assert kinds(csc.check_server(tmp_path)) == [k(1, "unfinished")]


def test_서버_레코드는_지워졌는데_chunk만_남으면_고아(tmp_path, store):
    make_server(tmp_path, [(1, "REGISTERED", 3)])
    ingest(store, 1, 3, SERVER_COLLECTION)
    ingest(store, 9, 2, SERVER_COLLECTION)
    assert kinds(csc.check_server(tmp_path)) == [k(9, "orphan_chunks")]
    store.delete_chunks_of_document(9, collection=SERVER_COLLECTION)
    assert csc.check_server(tmp_path).m9 == 0


def test_서버_컬렉션이_없어도_읽는다(tmp_path, store):
    make_server(tmp_path, [(1, "REGISTERED", 3)])
    ingest(store, 1, 3, "chunks_1_a")   # 서버가 쓰지 않는 컬렉션만 있다
    assert kinds(csc.check_server(tmp_path)) == [k(1, "count_mismatch")]


# ---------------------------------------------------------------- 단말기


def test_단말기_전체_재동기화_뒤는_일치하고_이전_컬렉션이_남으면_불일치(tmp_path, store):
    make_device(tmp_path, [(1, "chunks_2_b", "ACTIVE", 3), (2, "chunks_2_b", "ACTIVE", 2)], "chunks_2_b")
    ingest(store, 1, 3, "chunks_2_b")
    ingest(store, 2, 2, "chunks_2_b")
    ingest(store, 1, 3, "chunks_1_a")   # 전환 뒤 지워졌어야 할 이전 활성 컬렉션
    assert kinds(csc.check_device(tmp_path)) == [k(1, "stale_collection")]
    store.drop_collection("chunks_1_a")   # purge가 하는 일
    report = csc.check_device(tmp_path)
    assert report.m9 == 0 and report.documents_checked == 2


def test_단말기_전환_전_STAGED_컬렉션이_남은_상태(tmp_path, store):
    make_device(tmp_path, [(1, "chunks_1_a", "ACTIVE", 3), (1, "chunks_2_b", "STAGED", 3)], "chunks_1_a")
    ingest(store, 1, 3, "chunks_1_a")
    ingest(store, 1, 3, "chunks_2_b")
    assert kinds(csc.check_device(tmp_path)) == [k(1, "unfinished")]   # 문서 하나는 한 번만 센다
    assert csc.check_device(tmp_path, allow_inflight=True).m9 == 0
    # discard_staged_changes가 STAGED 행과 새 컬렉션을 지운 뒤
    store.drop_collection("chunks_2_b")
    make_device_rows_only(tmp_path, [(1, "chunks_1_a", "ACTIVE", 3)])
    assert csc.check_device(tmp_path).m9 == 0


def test_단말기_활성_컬렉션이_비어_있는_문서_0개_상태(tmp_path, store):
    make_device(tmp_path, [], "chunks_5_x")
    assert csc.check_device(tmp_path).m9 == 0   # 컬렉션이 아직 Vector DB에 없어도 일치


def test_단말기_삭제_대기_chunk를_지우지_못한_상태(tmp_path, store):
    make_device(tmp_path, [(1, "chunks_1_a", "ACTIVE", 3), (2, "chunks_1_a", "REMOVING", 2)], "chunks_1_a")
    ingest(store, 1, 3, "chunks_1_a")
    ingest(store, 2, 2, "chunks_1_a")
    assert kinds(csc.check_device(tmp_path)) == [k(2, "unfinished")]
    store.delete_chunks_of_document(2, collection="chunks_1_a")   # purge_removed
    # 행은 purge가 지운다. chunk만 지워진 중간 상태도 REMOVING이 남아 있으면 미완료다
    assert kinds(csc.check_device(tmp_path)) == [k(2, "unfinished")]


def make_device_rows_only(root, rows):
    """local_documents 행만 바꾼다(스키마·설정은 make_device가 만든 그대로)."""
    import sqlite3

    with sqlite3.connect(root / "db" / "device.sqlite3") as c:
        c.execute("DELETE FROM local_documents")
        c.executemany("INSERT INTO local_documents VALUES (?, ?, ?, ?)", rows)
