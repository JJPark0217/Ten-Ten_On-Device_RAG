"""Local persistent Chroma vector database adapter."""
from __future__ import annotations
from pathlib import Path
from threading import RLock
import numpy as np
from ..domain.objects import ChunkWithVector, RetrievedChunk

_FIELDS = ("doc_id", "doc_name", "version", "page", "section", "access_level", "equipment", "chunk_seq")


class ChromaVectorStore:
    def __init__(self, path: str | Path, collection_name: str | None = "manual_chunks", client=None):
        if client is None:
            import chromadb
            client = chromadb.PersistentClient(path=str(path))
        self.client = client
        self.collection_name = collection_name
        self._export_index_cache = {}
        self._cache_lock = RLock()

    def _collection(self, name=None, create=False):
        name = self.collection_name if name is None else name
        if not name:
            raise ValueError("collection must be specified")
        if create:
            return self.client.get_or_create_collection(name=name, metadata={"hnsw:space": "cosine"})
        try:
            return self.client.get_collection(name=name)
        except Exception as exc:
            if isinstance(exc, (ValueError, KeyError)) or type(exc).__name__ in ("NotFoundError", "InvalidCollectionException"):
                return None
            raise

    def add_chunks(self, chunks, vectors, collection: str | None = None) -> None:
        if collection is None and self.collection_name is None:
            raise ValueError("collection must be specified")
        if not chunks:
            return
        vectors = np.asarray(vectors, dtype=np.float32)
        if vectors.ndim != 2 or vectors.shape[0] != len(chunks) or not np.isfinite(vectors).all():
            raise ValueError("Chunk and embedding counts do not match")
        coll = self._collection(collection, create=True)
        with self._cache_lock:
            for chunk in chunks:
                self._export_index_cache.pop((collection or self.collection_name, int(chunk.doc_id)), None)
        coll.upsert(ids=[c.chunk_id for c in chunks], documents=[c.text for c in chunks],
                    embeddings=vectors.tolist(), metadatas=[{name: getattr(c, name) for name in _FIELDS} for c in chunks])

    def search_similar(self, vector, k: int, where: dict, collection: str | None = None) -> list[RetrievedChunk]:
        coll = self._collection(collection)
        if coll is None or k <= 0 or coll.count() == 0:
            return []
        query = {"query_embeddings": [np.asarray(vector, dtype=np.float32).ravel().tolist()],
                 "n_results": min(k, coll.count()), "include": ["documents", "metadatas", "distances", "embeddings"]}
        if where:
            query["where"] = where
        result = coll.query(**query)
        matches = []
        for uid, doc, meta, distance, vector in zip(result["ids"][0], result["documents"][0],
                                                     result["metadatas"][0], result["distances"][0],
                                                     result["embeddings"][0]):
            matches.append(RetrievedChunk(
                chunk_id=str(uid), doc_id=int(meta["doc_id"]), doc_name=str(meta["doc_name"]),
                version=str(meta["version"]), page=int(meta["page"]), section=str(meta["section"]),
                access_level=int(meta["access_level"]), equipment=str(meta["equipment"]), text=doc,
                similarity=max(-1.0, min(1.0, 1 - float(distance))),
                embedding=np.asarray(vector, dtype=np.float32)))
        return matches

    def count_chunks_of_document(self, doc_id: int, collection: str | None = None) -> int:
        coll = self._collection(collection)
        return len(coll.get(where={"doc_id": int(doc_id)}, include=[])["ids"]) if coll is not None else 0

    def delete_chunks_of_document(self, doc_id: int, collection: str | None = None) -> int:
        coll = self._collection(collection)
        if coll is None:
            return 0
        ids = coll.get(where={"doc_id": int(doc_id)}, include=[])["ids"]
        if ids:
            coll.delete(ids=ids)
        with self._cache_lock:
            self._export_index_cache.pop((collection or self.collection_name, int(doc_id)), None)
        return len(ids)

    def export_chunks_of_document(self, doc_id: int, offset: int, limit: int, collection: str | None = None) -> list[ChunkWithVector]:
        coll = self._collection(collection)
        if coll is None or limit <= 0:
            return []
        key = (collection or self.collection_name, int(doc_id))
        with self._cache_lock:
            ordered_ids = self._export_index_cache.get(key)
            if ordered_ids is None:
                # Only read IDs and lightweight metadata once per document;
                # an exported page must never decode every vector and text.
                index = coll.get(where={"doc_id": int(doc_id)}, include=["metadatas"])
                ordered_ids = tuple(uid for _, uid in sorted(
                    ((int(meta["chunk_seq"]), uid) for uid, meta in zip(index["ids"], index["metadatas"]))))
                self._export_index_cache[key] = ordered_ids
        page_ids = ordered_ids[max(0, offset):max(0, offset) + limit]
        if not page_ids:
            return []
        data = coll.get(ids=list(page_ids), include=["documents", "metadatas", "embeddings"])
        rows = {uid: (text, meta, embedding) for uid, text, meta, embedding in
                zip(data["ids"], data["documents"], data["metadatas"], data["embeddings"])}
        return [ChunkWithVector(chunk_id=uid, text=rows[uid][0],
                embedding=np.asarray(rows[uid][2], dtype=np.float32),
                **{name: rows[uid][1][name] for name in _FIELDS}) for uid in page_ids]

    def drop_collection(self, collection: str) -> None:
        if self._collection(collection) is not None:
            self.client.delete_collection(name=collection)
        with self._cache_lock:
            self._export_index_cache = {key: value for key, value in self._export_index_cache.items()
                                        if key[0] != collection}

    def list_collections(self) -> list[str]:
        return sorted(item if isinstance(item, str) else item.name for item in self.client.list_collections())

    def get_texts(self, chunk_ids: list[str], collection: str | None = None) -> dict[str, str]:
        coll = self._collection(collection)
        if coll is None or not chunk_ids:
            return {}
        result = coll.get(ids=list(dict.fromkeys(chunk_ids)), include=["documents"])
        return {uid: text for uid, text in zip(result["ids"], result["documents"] or [])
                if text is not None}
