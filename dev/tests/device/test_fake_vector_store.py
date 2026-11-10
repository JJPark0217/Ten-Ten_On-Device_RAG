"""FakeVectorStore 자체 테스트. 가짜가 포트와 같은 약속을 지키는지 확인한다."""
from __future__ import annotations

import inspect

import numpy as np
import pytest

from ondevice_rag.ragcore.domain.objects import ChunkRecord
from ondevice_rag.ragcore.ports.vector_store import VectorStore

from .fake_vector_store import DEFAULT_COLLECTION, FakeVectorStore


def make_chunks(doc_id: int, n: int, access_level: int = 1) -> tuple[list[ChunkRecord], np.ndarray]:
    chunks = [
        ChunkRecord(
            chunk_id=f"{doc_id}-{i:05d}", doc_id=doc_id, doc_name=f"doc{doc_id}", version="1.0",
            page=i + 1, section="s", access_level=access_level, equipment="공통",
            text=f"text {doc_id}-{i}", chunk_seq=i,
        )
        for i in range(n)
    ]
    vectors = np.eye(max(n, 1), 4, dtype=np.float32)[:n]
    return chunks, vectors


def test_포트의_모든_메서드를_같은_서명으로_갖는다():
    port_methods = {
        name: inspect.signature(fn)
        for name, fn in inspect.getmembers(VectorStore, inspect.isfunction)
        if not name.startswith("_")
    }
    fake = FakeVectorStore()
    for name, port_sig in port_methods.items():
        fake_sig = inspect.signature(getattr(fake, name))
        assert list(fake_sig.parameters) == list(port_sig.parameters)[1:] or \
            list(fake_sig.parameters) == list(port_sig.parameters), name


def test_collection을_생략하면_기본_컬렉션을_쓴다():
    store = FakeVectorStore()
    chunks, vectors = make_chunks(1, 3)
    store.add_chunks(chunks, vectors)
    assert store.list_collections() == [DEFAULT_COLLECTION]
    assert store.count_chunks_of_document(1) == 3
    assert store.count_chunks_of_document(1, collection=DEFAULT_COLLECTION) == 3


def test_컬렉션끼리_서로_섞이지_않는다():
    store = FakeVectorStore()
    chunks, vectors = make_chunks(1, 3)
    store.add_chunks(chunks, vectors, collection="old")
    store.add_chunks(chunks, vectors, collection="new")
    assert store.delete_chunks_of_document(1, collection="old") == 3
    assert store.count_chunks_of_document(1, collection="old") == 0
    assert store.count_chunks_of_document(1, collection="new") == 3


def test_drop_collection은_통째로_지우고_없는_컬렉션도_허용한다():
    store = FakeVectorStore()
    chunks, vectors = make_chunks(1, 2)
    store.add_chunks(chunks, vectors, collection="c1")
    store.drop_collection("c1")
    store.drop_collection("c1")          # 두 번째는 아무 일도 없다
    store.drop_collection("없는컬렉션")
    assert store.list_collections() == []


def test_없는_컬렉션을_조회하면_0이거나_빈_목록이다():
    store = FakeVectorStore()
    assert store.count_chunks_of_document(9, collection="x") == 0
    assert store.delete_chunks_of_document(9, collection="x") == 0
    assert store.export_chunks_of_document(9, 0, 10, collection="x") == []
    assert store.search_similar(np.ones(4, dtype=np.float32), 3, {}, collection="x") == []


def test_export는_chunk_seq_순서로_페이지를_나눈다():
    store = FakeVectorStore()
    chunks, vectors = make_chunks(1, 5)
    store.add_chunks(list(reversed(chunks)), vectors[::-1], collection="c")
    page1 = store.export_chunks_of_document(1, 0, 2, collection="c")
    page2 = store.export_chunks_of_document(1, 2, 2, collection="c")
    page3 = store.export_chunks_of_document(1, 4, 2, collection="c")
    assert [c.chunk_seq for c in page1 + page2 + page3] == [0, 1, 2, 3, 4]
    assert len(page3) == 1
    assert page1[0].embedding.dtype == np.float32


def test_search는_where로_거르고_유사도_순으로_돌려준다():
    store = FakeVectorStore()
    c1, v1 = make_chunks(1, 2)
    c2, v2 = make_chunks(2, 2)
    store.add_chunks(c1 + c2, np.vstack([v1, v2]), collection="c")
    query = np.array([1, 0, 0, 0], dtype=np.float32)

    hits = store.search_similar(query, 10, {"doc_id": {"$in": [2]}}, collection="c")
    assert {h.doc_id for h in hits} == {2}

    top = store.search_similar(query, 1, {}, collection="c")
    assert len(top) == 1 and top[0].similarity == pytest.approx(1.0)


def test_지원하지_않는_where는_조용히_넘어가지_않고_오류를_낸다():
    store = FakeVectorStore()
    chunks, vectors = make_chunks(1, 1)
    store.add_chunks(chunks, vectors)
    with pytest.raises(ValueError):
        store.search_similar(np.ones(4, dtype=np.float32), 1, {"access_level": {"$lte": 2}})


def test_chunk와_벡터의_수가_다르면_오류():
    store = FakeVectorStore()
    chunks, _ = make_chunks(1, 3)
    with pytest.raises(ValueError):
        store.add_chunks(chunks, np.zeros((2, 4), dtype=np.float32))
