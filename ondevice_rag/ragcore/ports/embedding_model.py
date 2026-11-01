"""임베딩 포트 (상세설계서 4.2절)."""
from __future__ import annotations

from typing import Protocol

import numpy as np


class EmbeddingModel(Protocol):
    """구현: SentenceTransformerEmbedder."""

    model_id: str
    dimension: int

    def embed_texts(self, texts: list[str]) -> np.ndarray:
        """(n, dimension) 배열을 돌려준다. 각 행은 L2 정규화되어 있다."""
        ...
