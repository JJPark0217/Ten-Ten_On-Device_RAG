
from pathlib import Path
from ..domain.enums import RiskLevel
import joblib


class SklearnRiskClassifier:
    def __init__(self, model_path: str):
        self.model = None

        if Path(model_path).is_file():
            self.model = joblib.load(model_path)


    def predict_level(self, query_vector):
        if self.model is None:
            raise RuntimeError("Risk classifier model is not available")

        
        prediction = self.model.predict([query_vector])[0]
        return RiskLevel(str(prediction))

