"""ChromaVectorStore 어댑터 시험. 임베딩 모델은 쓰지 않는다.

MemoryClient 시험은 chromadb 없이 돈다. 실제 Chroma 시험(가짜 객체와 결과 대조)은
chromadb가 없으면 건너뛴다.
"""
import numpy as np
import pytest
from ondevice_rag.ragcore.adapters.chroma_vector_store import ChromaVectorStore
from ondevice_rag.ragcore.domain.objects import ChunkRecord
from dev.tests.device.fake_vector_store import FakeVectorStore


def records():
    return [ChunkRecord(chunk_id=str(i), doc_id=i, doc_name="doc", version="1", page=1,
                        section="s", access_level=1, equipment=equipment, text="text " + str(i), chunk_seq=0)
            for i, equipment in enumerate(("PUMP", "공통", "OTHER"), 1)]


def test_get_texts_and_where_match_fake(tmp_path):
    pytest.importorskip("chromadb")
    real = ChromaVectorStore(tmp_path / "chroma")
    fake = FakeVectorStore()
    chunks = records()
    vectors = np.eye(3, dtype=np.float32)
    for store in (real, fake):
        store.add_chunks(chunks, vectors, "chunks_one")
        assert store.get_texts(["1", "missing", "1"], "chunks_one") == {"1": "text 1"}
        assert store.get_texts(["1"], "chunks_two") == {}
        assert store.get_texts([], "chunks_one") == {}
    where = {"$and": [{"doc_id": {"$in": [1, 2, 3]}}, {"equipment": {"$in": ["PUMP", "공통"]}}]}
    ids = lambda store: {h.chunk_id for h in store.search_similar(vectors[0], 3, where, "chunks_one")}
    assert ids(real) == ids(fake) == {"1", "2"}


def test_collection_default_server_and_explicit_device(tmp_path):
    pytest.importorskip("chromadb")
    chunks = records()
    vectors = np.eye(3, dtype=np.float32)
    server = ChromaVectorStore(tmp_path / "server")
    server.add_chunks(chunks, vectors)
    assert server.get_texts(["1"]) == {"1": "text 1"}
    device = ChromaVectorStore(tmp_path / "device", collection_name=None)
    with pytest.raises(ValueError, match="collection"):
        device.get_texts(["1"])
    with pytest.raises(ValueError, match="collection"):
        device.search_similar(vectors[0], 3, {})
    device.add_chunks(chunks, vectors, "chunks_one")
    assert device.get_texts(["1"], "chunks_one") == {"1": "text 1"}


# ---------------------------------------------------------------- chromadb 없이 도는 시험

class MemoryCollection:
    def __init__(self):
        self.rows = {}
        self.get_calls = []

    def upsert(self, ids, documents, embeddings, metadatas):
        self.rows.update(zip(ids, documents))

    def get(self, ids, include):
        self.get_calls.append((ids, include))
        found = [uid for uid in reversed(ids) if uid in self.rows]
        return {"ids": found, "documents": [self.rows[uid] for uid in found]}


class MemoryClient:
    def __init__(self):
        self.collections = {}

    def get_or_create_collection(self, name, metadata):
        return self.collections.setdefault(name, MemoryCollection())

    def get_collection(self, name):
        return self.collections[name]

    def list_collections(self):
        return list(self.collections)


def test_get_texts_contract_without_chromadb():
    import inspect
    from ondevice_rag.ragcore.ports.vector_store import VectorStore
    assert (list(inspect.signature(ChromaVectorStore.get_texts).parameters)
            == list(inspect.signature(VectorStore.get_texts).parameters))
    store = ChromaVectorStore("unused", client=MemoryClient())
    store.add_chunks(records(), np.eye(3), "chunks_one")
    assert store.get_texts(["1", "missing", "1", "2"], "chunks_one") == {"1": "text 1", "2": "text 2"}
    assert store.get_texts(["1"], "chunks_other") == {}
    assert store.get_texts([], "chunks_one") == {}
    assert store.get_texts(["1"]) == {}


def test_strict_collection_without_chromadb():
    device = ChromaVectorStore("unused", None, MemoryClient())
    with pytest.raises(ValueError, match="collection"):
        device.add_chunks([], np.empty((0, 3)))
    with pytest.raises(ValueError, match="collection"):
        device.get_texts([])
    with pytest.raises(ValueError, match="collection"):
        device.search_similar(np.ones(3), 1, {})
    device.add_chunks(records(), np.eye(3), "chunks_one")
    assert device.get_texts(["1"], "chunks_one") == {"1": "text 1"}
    server = ChromaVectorStore("unused", client=MemoryClient())
    server.add_chunks(records(), np.eye(3))
    assert server.get_texts(["1"]) == {"1": "text 1"}
