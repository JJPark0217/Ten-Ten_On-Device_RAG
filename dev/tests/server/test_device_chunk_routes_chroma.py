"""chunk 내려받기 라우트(I-09)를 실제 ChromaVectorStore(Chroma)로 끝까지 확인한다.

가짜 VectorStore 시험(test_device_chunk_routes.py)이 못 보는 것: 어댑터가 정렬·메타데이터·벡터를 실제로 어떻게 돌려주는지,
ingestion_worker와 같은 방식(ChunkRecord + add_chunks(collection="manual_chunks"))으로 넣은 데이터가 S-34의 전송 약속
(chunk_seq 0..n-1 연속, 문서 행과 같은 doc_name·version·access_level, L2 정규화)을 통과하는지, 여러 스레드가 같은 저장소를
쓸 때의 동작. 임베딩 모델은 쓰지 않는다(정규화된 무작위 벡터).
"""
from __future__ import annotations

import base64
import threading

import numpy as np
import pytest

chromadb = pytest.importorskip("chromadb")

from ondevice_rag.ragcore.adapters.chroma_vector_store import ChromaVectorStore  # noqa: E402
from ondevice_rag.ragcore.domain.api_schemas import ChunkPage  # noqa: E402
from ondevice_rag.ragcore.domain.enums import ErrorCode  # noqa: E402
from ondevice_rag.ragcore.domain.objects import ChunkRecord  # noqa: E402

from .test_device_chunk_routes import (  # noqa: E402,F401
    DEVICE_ID,
    OTHER_ID,
    Env,
    _assert_error,
    _device_client,
    env as _fake_env,
    unit_vec,
)

COLLECTION = "manual_chunks"


@pytest.fixture
def env(_fake_env, tmp_path):
    _fake_env.chroma = ChromaVectorStore(tmp_path / "chroma")
    _fake_env.app.state.vector_store = _fake_env.chroma
    return _fake_env


def _doc_name(env, doc_id):
    return env.run(lambda c: c.execute("SELECT doc_name FROM documents WHERE doc_id=?", (doc_id,)).fetchone()[0])


def _records(doc_id, name, count, level=1, version="1", text="본문"):
    return [
        ChunkRecord(chunk_id=f"{doc_id}-{i:05d}", doc_id=doc_id, doc_name=name, version=version, page=i // 10 + 1,
                    section=f"섹션{i}", access_level=level, equipment="공통", text=f"{text} {doc_id}-{i}", chunk_seq=i)
        for i in range(count)
    ]


def _register(env, level=1, chunks=3, name=None, version="1", batch=64):
    """ingestion_worker와 같은 방식으로 문서 행(REGISTERED)과 Chroma chunk를 만든다."""
    doc_id = env.doc(level=level, chunks=chunks, name=name, version=version)
    records = _records(doc_id, _doc_name(env, doc_id), chunks, level, version)
    vectors = np.stack([unit_vec(doc_id * 100000 + i) for i in range(chunks)])
    env.chroma.delete_chunks_of_document(doc_id, collection=COLLECTION)
    for start in range(0, len(records), batch):
        env.chroma.add_chunks(records[start:start + batch], vectors[start:start + batch], collection=COLLECTION)
    return doc_id, records, vectors


def test_all_pages_roundtrip_through_real_chroma(env):
    token = env.active(level=2)
    d, records, vectors = _register(env, level=1, chunks=450)
    items = []
    for off in (0, 200, 400):
        response = env.chunks(token, d, off, 200)
        assert response.status_code == 200, response.text
        assert response.headers["content-encoding"] == "gzip"
        page = ChunkPage.model_validate_json(response.content)
        assert page.total == 450 and page.offset == off
        items += page.items
    assert [i.chunk_seq for i in items] == list(range(450))
    for item, record, vector in zip(items, records, vectors):
        assert (item.chunk_id, item.text, item.doc_name, item.version, item.page, item.section, item.access_level,
                item.equipment) == (record.chunk_id, record.text, record.doc_name, record.version, record.page,
                                    record.section, record.access_level, record.equipment)
        decoded = np.frombuffer(base64.b64decode(item.embedding), dtype="<f4")
        np.testing.assert_allclose(decoded, vector, atol=1e-6)


def test_out_of_order_insertion_is_still_served_in_chunk_seq_order(env):
    token = env.active()
    d = env.doc(level=1, chunks=5)
    order = [3, 0, 4, 1, 2]
    all_records = _records(d, _doc_name(env, d), 5)
    env.chroma.add_chunks([all_records[i] for i in order], np.stack([unit_vec(i) for i in order]),
                          collection=COLLECTION)
    page = ChunkPage.model_validate_json(env.chunks(token, d, 0, 10).content)
    assert [i.chunk_seq for i in page.items] == [0, 1, 2, 3, 4]
    middle = ChunkPage.model_validate_json(env.chunks(token, d, 2, 2).content)
    assert [i.chunk_seq for i in middle.items] == [2, 3]


def test_other_documents_chunks_never_leak_into_a_page(env):
    token = env.active(level=3)
    a, _, _ = _register(env, level=1, chunks=4)
    b, _, _ = _register(env, level=3, chunks=6)
    pa = ChunkPage.model_validate_json(env.chunks(token, a, 0, 100).content)
    pb = ChunkPage.model_validate_json(env.chunks(token, b, 0, 100).content)
    assert {i.doc_id for i in pa.items} == {a} and len(pa.items) == 4
    assert {i.doc_id for i in pb.items} == {b} and len(pb.items) == 6


def test_chunks_in_a_different_collection_are_not_served(env):
    token = env.active()
    d = env.doc(level=1, chunks=3)
    env.chroma.add_chunks(_records(d, "x", 3), np.stack([unit_vec(i) for i in range(3)]), collection="chunks_other")
    # manual_chunks에는 없다 → 행은 3개라고 하는데 저장소가 비어 있음(데이터 이상)
    assert env.chunks(token, d, 0, 10).status_code == 500


def test_missing_chunks_in_chroma_is_500_not_a_short_page(env):
    token = env.active()
    d, _, _ = _register(env, level=1, chunks=5)
    env.chroma.delete_chunks_of_document(d, collection=COLLECTION)
    assert env.chunks(token, d, 0, 10).status_code == 500


def test_reingest_after_delete_invalidates_the_adapter_cache(env):
    """문서를 지우고 같은 doc_id의 chunk를 다시 넣으면(복구 재시도) 어댑터의 정렬 캐시가 낡지 않아야 한다."""
    token = env.active()
    d, _, _ = _register(env, level=1, chunks=4)
    first = ChunkPage.model_validate_json(env.chunks(token, d, 0, 10).content)
    assert len(first.items) == 4
    env.run(lambda c: c.execute("UPDATE documents SET chunk_count=6 WHERE doc_id=?", (d,)))
    env.chroma.delete_chunks_of_document(d, collection=COLLECTION)
    env.chroma.add_chunks(_records(d, first.items[0].doc_name, 6, text="새"),
                          np.stack([unit_vec(i) for i in range(6)]), collection=COLLECTION)
    second = ChunkPage.model_validate_json(env.chunks(token, d, 0, 10).content)
    assert [i.text for i in second.items] == [f"새 {d}-{i}" for i in range(6)]


def test_concurrent_requests_on_one_real_store(env):
    tokens = [env.active(DEVICE_ID, level=3), env.active(OTHER_ID, level=3, secret="b" * 64)]
    d, _, _ = _register(env, level=1, chunks=450)
    errors, results = [], []

    def worker(token, offset):
        try:
            for _ in range(5):
                response = env.chunks(token, d, offset, 100)
                page = ChunkPage.model_validate_json(response.content)
                results.append((response.status_code, [i.chunk_seq for i in page.items]))
        except Exception as exc:                      # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(tokens[n % 2], (n % 4) * 100)) for n in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors
    assert len(results) == 40 and all(status == 200 for status, _ in results)
    for _, seqs in results:
        assert seqs == list(range(seqs[0], seqs[0] + len(seqs)))


def test_device_client_downloads_a_real_chroma_document(env):
    token = env.active(level=2)
    d, _, _ = _register(env, level=2, chunks=450)
    with _device_client(env, token) as api:
        items, offset = [], 0
        while True:
            page = api.download_chunk_page(d, offset, 200)
            items += page.items
            offset += len(page.items)
            if offset >= page.total:
                break
    assert [i.chunk_seq for i in items] == list(range(450))


def test_downgrade_is_404_with_real_chroma(env):
    token = env.active(level=2)
    d, _, _ = _register(env, level=2, chunks=3)
    assert env.chunks(token, d).status_code == 200
    env.run(lambda c: c.execute("UPDATE devices SET access_level=1 WHERE device_id=?", (DEVICE_ID,)))
    _assert_error(env.chunks(token, d), 404, ErrorCode.NOT_FOUND)
