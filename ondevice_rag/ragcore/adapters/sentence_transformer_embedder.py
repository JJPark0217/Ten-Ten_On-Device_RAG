"""SentenceTransformer adapter shared by server and device."""
from __future__ import annotations
from pathlib import Path
import numpy as np


def _guard_cuda_capture_probe() -> None:
    """Make torch.cuda.is_current_stream_capturing() safe when CUDA cannot be used.

    transformers calls it while the model runs. With a CUDA build of torch on a PC without a usable
    NVIDIA driver (torch 2.15.0+cu132 on Windows), that call kills the process with an access
    violation instead of raising, so neither classifier training nor the server can embed text.
    No stream can be capturing when CUDA is unavailable, so False is the correct answer there.
    """
    try:
        import torch
    except ImportError:
        return
    cuda = getattr(torch, "cuda", None)
    if cuda is None or not hasattr(cuda, "is_current_stream_capturing"):
        return
    try:
        available = bool(cuda.is_available())
    except Exception:
        available = False
    if not available:
        cuda.is_current_stream_capturing = lambda: False
        graphs = getattr(cuda, "graphs", None)   # the same function under its defining module
        if graphs is not None and hasattr(graphs, "is_current_stream_capturing"):
            graphs.is_current_stream_capturing = lambda: False


class SentenceTransformerEmbedder:
    def __init__(self, model_id: str, model_path: str | Path, device: str = "cpu", prefix: str | None = None):
        if not model_id:
            raise ValueError("model_id is required")
        _guard_cuda_capture_probe()
        from sentence_transformers import SentenceTransformer
        self.model_id = model_id
        self.model = SentenceTransformer(str(model_path), device=device, local_files_only=True)
        self.dimension = int(self.model.get_sentence_embedding_dimension())
        self.is_e5 = "e5" in model_id.lower()
        self.prefix = prefix if prefix is not None else ("passage: " if self.is_e5 else "")

    def embed_texts(self, texts: list[str]) -> np.ndarray:
        # Documents use the passage prefix for E5 models.
        return self._encode(texts, self.prefix)

    def embed_query(self, question: str) -> np.ndarray:
        # Queries use a different prefix on E5 models.
        return self._encode([question], "query: " if self.is_e5 else "")

    def _encode(self, texts: list[str], prefix: str) -> np.ndarray:
        if not texts:
            return np.empty((0, self.dimension), dtype=np.float32)
        vectors = np.asarray(self.model.encode(
            [prefix + str(t) for t in texts], normalize_embeddings=True,
            convert_to_numpy=True, show_progress_bar=False), dtype=np.float32)
        if vectors.ndim == 1:
            vectors = vectors[None, :]
        if vectors.shape != (len(texts), self.dimension):
            raise RuntimeError("Unexpected embedding shape")
        return vectors
