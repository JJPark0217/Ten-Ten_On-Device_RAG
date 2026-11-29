"""Compare the real adapter with the fake, using no embedding model."""
import numpy as np
import pytest
chromadb = pytest.importorskip("chromadb")
from ondevice_rag.ragcore.adapters.chroma_vector_store import ChromaVectorStore
from ondevice_rag.ragcore.domain.objects import ChunkRecord
from dev.tests.device.fake_vector_store import FakeVectorStore


def records():
    return [ChunkRecord(chunk_id=str(i), doc_id=i, doc_name="doc", version="1", page=1,
                        section="s", access_level=1, equipment=equipment, text="text " + str(i), chunk_seq=0)
            for i, equipment in enumerate(("PUMP", "공통", "OTHER"), 1)]


def test_get_texts_and_where_match_fake(tmp_path):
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
