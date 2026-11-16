"""Train a risk model with the same local embedder used by the RAG core."""
from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path

import joblib
import numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import classification_report, confusion_matrix, f1_score, recall_score
from sklearn.model_selection import train_test_split

from ondevice_rag.ragcore.adapters.sentence_transformer_embedder import SentenceTransformerEmbedder

LEVELS = ("LOW", "MEDIUM", "HIGH")


def load_questions(path):
    questions, labels = [], []
    for number, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        row = json.loads(line)
        question = row["question"].strip()
        label = row["risk_level"].strip().upper()
        if not question or label not in LEVELS:
            raise ValueError(f"Invalid question or risk label on line {number}")
        questions.append(question)
        labels.append(label)
    counts = Counter(labels)
    if min((counts[level] for level in LEVELS), default=0) < 2:
        raise ValueError("Use at least two questions from each risk level")
    if len(set(questions)) != len(questions):
        raise ValueError("Repeated training questions are not allowed")
    return questions, labels


def _vectorize(embedder, questions):
    # E5 queries need a query prefix, not the document prefix.
    return np.vstack([embedder.embed_query(question)[0] for question in questions])


def train(input_file, model_path, model_id, embedding_path, *, validation_fraction=0.25,
          eval_data=None, report_path=None, embedder=None, seed=42):
    questions, labels = load_questions(input_file)
    if eval_data:
        eval_questions, eval_labels = load_questions(eval_data)
        overlap = set(questions).intersection(eval_questions)
        if overlap:
            raise ValueError(f"Evaluation data overlaps training data ({len(overlap)} questions)")
    elif not 0.05 <= validation_fraction <= 0.5:
        raise ValueError("validation_fraction must be from 0.05 to 0.5")

    embedder = embedder or SentenceTransformerEmbedder(model_id=model_id, model_path=embedding_path)
    if getattr(embedder, "model_id", model_id) != model_id:
        raise ValueError("Embedder model ID does not match the training setting")
    vectors = _vectorize(embedder, questions)
    if vectors.ndim != 2 or not np.isfinite(vectors).all():
        raise ValueError("Embedding vectors must be a finite two-dimensional array")

    if eval_data:
        x_train, y_train = vectors, labels
        x_eval, y_eval = _vectorize(embedder, eval_questions), eval_labels
        evaluation_type = "independent_evaluation_file"
    else:
        x_train, x_eval, y_train, y_eval = train_test_split(
            vectors, labels, test_size=validation_fraction, random_state=seed, stratify=labels)
        evaluation_type = "stratified_holdout_from_training_set"

    model = LogisticRegression(max_iter=2000, class_weight="balanced", random_state=seed)
    model.fit(x_train, y_train)
    predicted = model.predict(x_eval)
    report = {
        "evaluation_type": evaluation_type,
        "warning": ("A holdout is not an independent final test set."
                    if not eval_data else "Review these labels before final evaluation."),
        "embedding_model_id": model_id,
        "embedding_dimension": int(vectors.shape[1]),
        "training_examples": len(y_train),
        "evaluation_examples": len(y_eval),
        "macro_f1": round(float(f1_score(y_eval, predicted, labels=LEVELS, average="macro", zero_division=0)), 5),
        "high_recall": round(float(recall_score(y_eval, predicted, labels=["HIGH"], average="macro", zero_division=0)), 5),
        "confusion_labels": list(LEVELS),
        "confusion_matrix": confusion_matrix(y_eval, predicted, labels=LEVELS).tolist(),
        "classification_report": classification_report(y_eval, predicted, labels=LEVELS,
                                                       output_dict=True, zero_division=0),
    }
    print(json.dumps({key: value for key, value in report.items() if key != "classification_report"},
                     ensure_ascii=False, indent=2))
    # The stored model uses all training samples, not validation-only scores.
    if not eval_data:
        model.fit(vectors, labels)
    output = Path(model_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    joblib.dump({"model": model, "embedding_model_id": model_id,
                 "training_examples": len(questions)}, output)
    if report_path:
        path = Path(report_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Saved model to {output}; input dimension={embedder.dimension}")
    return report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", default="dev/eval/classifier_train/questions.jsonl")
    parser.add_argument("--output", default="models/risk_classifier/risk_classifier.joblib")
    parser.add_argument("--embedding-model-id", default="multilingual-e5-small")
    parser.add_argument("--embedding-path", required=True, help="Local embedding model folder")
    parser.add_argument("--eval-data", help="Separate labeled JSONL, with no training duplicates")
    parser.add_argument("--validation-fraction", type=float, default=0.25)
    parser.add_argument("--report", default="dev/eval/runs/risk_classifier_validation.json")
    args = parser.parse_args()
    train(args.data, args.output, args.embedding_model_id, args.embedding_path,
          validation_fraction=args.validation_fraction, eval_data=args.eval_data,
          report_path=args.report)


if __name__ == "__main__":
    main()
