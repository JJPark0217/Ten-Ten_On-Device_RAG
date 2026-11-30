"""테스트용 메모리 VectorStore. ChromaVectorStore(C-26~29)가 생기기 전에 LocalIndexSwitcher를 시험하는 데 쓴다.

ports/vector_store.py의 VectorStore 포트를 메모리 딕셔너리로 흉내 낸다. 실제 Chroma와 다른 점:
    - 같은 chunk_id를 다시 넣으면 덮어쓴다(Chroma의 add는 중복 id를 무시하거나 오류를 낸다).
    - where는 필드 값, $in, $and를 지원한다. 그 밖의 연산자는 ValueError.
    - 유사도는 벡터 내적이다. 벡터는 L2 정규화됐다고 가정한다(코사인 유사도와 같아진다).

기본 컬렉션이 없는 것이 기본값이다. 단말기 조립의 ChromaVectorStore(path, collection_name=None)과 같게 collection을
빠뜨리면 ValueError를 낸다(ISS-084 ①). 그래서 단말기 코드가 컬렉션을 빠뜨리면 device 시험이 잡는다. 기본 컬렉션이
필요한 시험은 FakeVectorStore(DEFAULT_COLLECTION)처럼 이름을 넘겨 만든다.
"""
from __future__ import annotations

from dataclasses import fields

import numpy as np

from ondevice_rag.ragcore.domain.objects import ChunkRecord, ChunkWithVector, RetrievedChunk

DEFAULT_COLLECTION = "manual_chunks"


class FakeVectorStore:
    def __init__(self, default_collection: str | None = None) -> None:
        self._default = default_collection
        # 컬렉션 이름 → {chunk_id: (ChunkRecord, 벡터)}
        self._collections: dict[str, dict[str, tuple[ChunkRecord, np.ndarray]]] = {}

    def _name(self, collection: str | None) -> str:
        name = collection if collection is not None else self._default
        if not name:
            raise ValueError("collection must be specified")
        return name

    # ------------------------------------------------------------ VectorStore 포트

    def add_chunks(
        self, chunks: list[ChunkRecord], vectors: np.ndarray, collection: str | None = None
    ) -> None:
        if len(chunks) != len(vectors):
            raise ValueError(f"chunk {len(chunks)}개와 벡터 {len(vectors)}개의 수가 다릅니다")
        store = self._collections.setdefault(self._name(collection), {})
        for chunk, vector in zip(chunks, vectors):
            store[chunk.chunk_id] = (chunk, np.asarray(vector, dtype=np.float32))

    def search_similar(
        self, vector: np.ndarray, k: int, where: dict, collection: str | None = None
    ) -> list[RetrievedChunk]:
        store = self._collections.get(self._name(collection), {})
        if k <= 0 or not store:
            return []
        scored = [
            (float(np.dot(vector, vec)), chunk, vec)
            for chunk, vec in store.values()
            if _matches(chunk, where)
        ]
        scored.sort(key=lambda item: item[0], reverse=True)
        return [
            RetrievedChunk(
                chunk_id=chunk.chunk_id, doc_id=chunk.doc_id, doc_name=chunk.doc_name,
                version=chunk.version, page=chunk.page, section=chunk.section,
                access_level=chunk.access_level, equipment=chunk.equipment, text=chunk.text,
                similarity=similarity, embedding=vec,
            )
            for similarity, chunk, vec in scored[:k]
        ]

    def delete_chunks_of_document(self, doc_id: int, collection: str | None = None) -> int:
        store = self._collections.get(self._name(collection), {})
        targets = [cid for cid, (chunk, _) in store.items() if chunk.doc_id == doc_id]
        for cid in targets:
            del store[cid]
        return len(targets)

    def count_chunks_of_document(self, doc_id: int, collection: str | None = None) -> int:
        store = self._collections.get(self._name(collection), {})
        return sum(1 for chunk, _ in store.values() if chunk.doc_id == doc_id)

    def export_chunks_of_document(
        self, doc_id: int, offset: int, limit: int, collection: str | None = None
    ) -> list[ChunkWithVector]:
        store = self._collections.get(self._name(collection), {})
        mine = sorted(
            ((chunk, vec) for chunk, vec in store.values() if chunk.doc_id == doc_id),
            key=lambda item: item[0].chunk_seq,
        )
        base_fields = [f.name for f in fields(ChunkRecord)]
        return [
            ChunkWithVector(**{name: getattr(chunk, name) for name in base_fields}, embedding=vec)
            for chunk, vec in mine[offset:offset + limit]
        ]

    def drop_collection(self, collection: str) -> None:
        self._collections.pop(collection, None)

    def list_collections(self) -> list[str]:
        return sorted(self._collections)

    def get_texts(self, chunk_ids: list[str], collection: str | None = None) -> dict[str, str]:
        store = self._collections.get(self._name(collection), {})
        return {uid: store[uid][0].text for uid in chunk_ids if uid in store}

    # ------------------------------------------------------------ 테스트 보조 (포트에 없음)

    def chunk_count(self, collection: str | None = None) -> int:
        """컬렉션의 전체 chunk 수. 정리 결과를 확인하는 테스트용."""
        return len(self._collections.get(self._name(collection), {}))


def _matches(chunk: ChunkRecord, where: dict) -> bool:
    if "$and" in where:
        clauses = where["$and"]
        if len(where) != 1 or not isinstance(clauses, list) or len(clauses) < 2 or not all(
            isinstance(clause, dict) and clause for clause in clauses
        ):
            raise ValueError("invalid $and clauses")
        # Evaluate every clause so unsupported operators cannot hide behind a false clause.
        return all([_matches(chunk, clause) for clause in clauses])
    for key, cond in where.items():
        if key.startswith("$"):
            raise ValueError(f"지원하지 않는 where 연산자: {key}")
        value = getattr(chunk, key)
        if isinstance(cond, dict):
            if set(cond) != {"$in"}:
                raise ValueError(f"지원하지 않는 where 조건: {cond}")
            if value not in cond["$in"]:
                return False
        elif value != cond:
            return False
    return True
