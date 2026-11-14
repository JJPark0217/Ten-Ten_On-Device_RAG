"""Local persistent Chroma vector database adapter."""
from __future__ import annotations
from pathlib import Path
import numpy as np
from ..domain.objects import ChunkWithVector, RetrievedChunk

_FIELDS = ("doc_id", "doc_name", "version", "page", "section", "access_level", "equipment", "chunk_seq")


class ChromaVectorStore:
    def __init__(self, path: str | Path, collection_name: str = "manual_chunks", client=None):
        if client is None:
            import chromadb
            client = chromadb.PersistentClient(path=str(path))
        self.client = client
        self.collection_name = collection_name

    def _collection(self, name=None, create=False):
        name = name or self.collection_name
        if create:
            return self.client.get_or_create_collection(name=name, metadata={"hnsw:space": "cosine"})
        try:
            return self.client.get_collection(name=name)
        except Exception as exc:
            if isinstance(exc, (ValueError, KeyError)) or type(exc).__name__ in ("NotFoundError", "InvalidCollectionException"):
                return None
            raise

    def add_chunks(self, chunks, vectors, collection: str | None = None) -> None:
        if not chunks:
            return
        vectors = np.asarray(vectors, dtype=np.float32)
        if vectors.ndim != 2 or vectors.shape[0] != len(chunks) or not np.isfinite(vectors).all():
            raise ValueError("Chunk and embedding counts do not match")
        coll = self._collection(collection, create=True)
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
        return len(ids)

    def export_chunks_of_document(self, doc_id: int, offset: int, limit: int, collection: str | None = None) -> list[ChunkWithVector]:
        coll = self._collection(collection)
        if coll is None or limit <= 0:
            return []
        data = coll.get(where={"doc_id": int(doc_id)}, include=["documents", "metadatas", "embeddings"])
        rows = sorted(zip(data["ids"], data["documents"], data["metadatas"], data["embeddings"]),
                      key=lambda row: int(row[2]["chunk_seq"]))
        result = []
        for uid, text, meta, embedding in rows[max(0, offset):max(0, offset) + limit]:
            result.append(ChunkWithVector(chunk_id=uid, text=text,
                embedding=np.asarray(embedding, dtype=np.float32),
                **{name: meta[name] for name in _FIELDS}))
        return result

    def drop_collection(self, collection: str) -> None:
        if self._collection(collection) is not None:
            self.client.delete_collection(name=collection)

    def list_collections(self) -> list[str]:
        return sorted(item if isinstance(item, str) else item.name for item in self.client.list_collections())
