"""Load a local scikit-learn model for risk prediction."""
from __future__ import annotations
from pathlib import Path
import numpy as np
from ..domain.enums import RiskLevel


class SklearnRiskClassifier:
    def __init__(self, model_path: str | Path | None, expected_dimension: int | None = None,
                 expected_embedding_model_id: str | None = None):
        self.model = None
        self.model_path = None
        if model_path is None or str(model_path).strip() == "":
            return
        path = Path(model_path)
        if path.is_dir():
            candidates = sorted(path.glob("*.joblib"))
            if len(candidates) > 1:
                raise ValueError("More than one risk model found; pass a file path")
            path = candidates[0] if candidates else path / "risk_classifier.joblib"
        if not path.is_file():
            return
        # Only open trusted model files. joblib can run code during loading.
        import joblib
        loaded = joblib.load(path)
        if expected_embedding_model_id is not None:
            if not isinstance(loaded, dict) or not loaded.get("embedding_model_id"):
                raise ValueError("Risk model is missing its embedding_model_id")
            if loaded["embedding_model_id"] != expected_embedding_model_id:
                raise ValueError("Risk model was trained with a different embedding model")
        model = loaded.get("model") if isinstance(loaded, dict) else loaded
        if not callable(getattr(model, "predict", None)):
            raise ValueError("Risk model has no predict method")
        classes = getattr(model, "classes_", None)
        if classes is None or not set(map(str, classes)).issubset({"LOW", "MEDIUM", "HIGH"}):
            raise ValueError("Risk model labels must be LOW, MEDIUM or HIGH")
        dimension = getattr(model, "n_features_in_", None)
        if dimension is None:
            raise ValueError("Risk model has no input dimension")
        if expected_dimension is not None and int(dimension) != expected_dimension:
            raise ValueError("Risk model dimension does not match the embedding model")
        self.model = model
        self.model_path = path

    def predict_level(self, query_vector: np.ndarray) -> RiskLevel:
        if self.model is None:
            raise RuntimeError("Risk classifier model is not available")
        vector = np.asarray(query_vector, dtype=np.float64)
        if vector.ndim != 1 or vector.size != int(self.model.n_features_in_) or not np.isfinite(vector).all():
            raise ValueError("Invalid risk classifier input vector")
        return RiskLevel(str(self.model.predict(vector.reshape(1, -1))[0]))
