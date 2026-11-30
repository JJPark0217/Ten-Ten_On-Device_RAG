"""Vector DB 포트 (상세설계서 4.2절).

컬렉션 인자:
    chunk 조작 메서드는 collection을 받는다. None이면 어댑터의 기본 컬렉션을 쓴다
    (서버: manual_chunks). 단말기는 기본 컬렉션 없이(ChromaVectorStore(path, collection_name=None)) 만들므로
    늘 명시해야 하고, 빠뜨리면 ValueError가 난다(ISS-084 ①).
    단말기는 전체 재동기화 때 새 컬렉션(chunks_<계획의 목표 DB 버전>_<UTC 생성 시각, 밀리초>, 예
    chunks_57_20261112T063012123Z. LocalIndexSwitcher.new_collection_name)을 만들어 문서를 받고,
    전환 뒤 이전 컬렉션을 지운다(6.5절). 질문은 SearchScope.collection을 넘겨 검색한다.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

import numpy as np

if TYPE_CHECKING:
    from ondevice_rag.ragcore.domain.objects import (
        ChunkRecord,
        ChunkWithVector,
        RetrievedChunk,
    )


class VectorStore(Protocol):
    """구현: ChromaVectorStore."""

    def add_chunks(
        self, chunks: list[ChunkRecord], vectors: np.ndarray, collection: str | None = None
    ) -> None:
        """chunk와 벡터를 컬렉션에 넣는다. 컬렉션이 없으면 만든다."""
        ...

    def search_similar(
        self, vector: np.ndarray, k: int, where: dict, collection: str | None = None
    ) -> list[RetrievedChunk]: ...

    def delete_chunks_of_document(self, doc_id: int, collection: str | None = None) -> int:
        """문서의 chunk를 지우고 지운 개수를 돌려준다. 컬렉션이 없으면 0."""
        ...

    def count_chunks_of_document(self, doc_id: int, collection: str | None = None) -> int:
        """컬렉션에 든 문서의 chunk 수. 컬렉션이 없으면 0."""
        ...

    def export_chunks_of_document(
        self, doc_id: int, offset: int, limit: int, collection: str | None = None
    ) -> list[ChunkWithVector]:
        """문서의 chunk를 chunk_seq 오름차순으로 offset번째부터 최대 limit개 돌려준다(S-34 ChunkPackageExporter가 의존).

        chunk_seq는 문서 안에서 0부터 연속이므로 돌려받은 i번째 항목의 chunk_seq는 offset + i여야 한다. 서버는 이를
        검사해 어기면 그 페이지를 보내지 않는다. 문서나 컬렉션이 없거나 offset이 끝을 넘으면 빈 목록이다."""
        ...

    def drop_collection(self, collection: str) -> None:
        """컬렉션과 그 안의 chunk를 모두 지운다. 이미 없으면 아무것도 하지 않는다."""
        ...

    def list_collections(self) -> list[str]:
        """존재하는 컬렉션 이름 목록."""
        ...

    def get_texts(self, chunk_ids: list[str], collection: str | None = None) -> dict[str, str]:
        """Return requested chunk bodies; omit IDs absent from this collection."""
        ...
