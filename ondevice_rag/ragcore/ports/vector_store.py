"""Vector DB 포트 (상세설계서 4.2절)."""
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

    def add_chunks(self, chunks: list[ChunkRecord], vectors: np.ndarray) -> None: ...

    def search_similar(
        self, vector: np.ndarray, k: int, where: dict
    ) -> list[RetrievedChunk]: ...

    def delete_chunks_of_document(self, doc_id: int) -> int:
        """문서의 chunk를 지우고 지운 개수를 돌려준다."""
        ...

    def count_chunks_of_document(self, doc_id: int) -> int: ...

    def export_chunks_of_document(
        self, doc_id: int, offset: int, limit: int
    ) -> list[ChunkWithVector]: ...
