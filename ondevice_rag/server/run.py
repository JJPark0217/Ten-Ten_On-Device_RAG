"""Production bootstrap for the HTTPS management server (A-04, R-01~R-03, R-09, S-40)."""
from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

from ondevice_rag.ragcore.adapters.chroma_vector_store import ChromaVectorStore
from ondevice_rag.ragcore.database import connect_database
from ondevice_rag.ragcore.adapters.ollama_engine import OllamaEngine
from ondevice_rag.ragcore.adapters.pymupdf_text_extractor import PyMuPdfTextExtractor
from ondevice_rag.ragcore.adapters.sentence_transformer_embedder import SentenceTransformerEmbedder
from ondevice_rag.ragcore.adapters.sklearn_risk_classifier import SklearnRiskClassifier
from ondevice_rag.ragcore.analysis.rule_loader import load_rules
from ondevice_rag.ragcore.config import load_config
from ondevice_rag.ragcore.database_initializer import initialize_database
from ondevice_rag.ragcore.domain.enums import AnswerCheckMethod, ProcessedBy
from ondevice_rag.ragcore.generation.answer_generator import AnswerGenerator
from ondevice_rag.ragcore.generation.evidence_prompt_builder import EvidencePromptBuilder
from ondevice_rag.server.devices.device_token_verifier import PerRequestDeviceTokenVerifier
from ondevice_rag.ragcore.pipeline.query_pipeline import QueryPipeline
from ondevice_rag.ragcore.verification.answer_agreement_judge import AnswerAgreementJudge
from ondevice_rag.ragcore.verification.pass_through_answer_checker import PassThroughAnswerChecker
from ondevice_rag.server.main import create_app
from ondevice_rag.server.storage.data_layout import ensure_data_layout
from ondevice_rag.server.sync.rule_bundle_service import RuleBundleService
from ondevice_rag.server.verification.ensemble_answer_verifier import EnsembleAnswerVerifier

logger = logging.getLogger("ondevice_rag.server.run")


def _resolve(root: Path, value: str | Path) -> Path:
    path = Path(value).expanduser()
    return path.resolve() if path.is_absolute() else (root / path).resolve()


def _load_tokenizer(root: Path, config: dict[str, Any]):
    model_path = (config.get("models") or {}).get("tokenizer_path")
    if not model_path:
        raise RuntimeError("models.tokenizer_path must be configured for 256/32-token manual chunking")
    path = _resolve(root, model_path)
    if not path.exists():
        raise FileNotFoundError(f"Tokenizer model directory is missing: {path}")
    try:
        from transformers import AutoTokenizer
    except ImportError as exc:
        raise RuntimeError("Tokenizer configured but transformers is not installed") from exc
    return AutoTokenizer.from_pretrained(str(path), local_files_only=True)


def _cuda_available() -> bool:
    try:
        import torch
        return bool(torch.cuda.is_available())
    except Exception:
        return False


def _latest_rule_source(root: Path) -> Path:
    candidates = []
    for path in (root / "rules").glob("v*.json"):
        match = re.fullmatch(r"v(\d+)\.json", path.name)
        if match:
            candidates.append((int(match.group(1)), path))
    if not candidates:
        raise FileNotFoundError("No versioned rule source found under rules/v<version>.json")
    return max(candidates, key=lambda item: item[0])[1]


def _equipment_resolver(equipment_dictionary: dict[str, Any]):
    patterns: list[tuple[str, re.Pattern[str]]] = []
    for official, entry in equipment_dictionary.items():
        aliases = entry.get("aliases", []) if isinstance(entry, dict) else entry
        if aliases is None:
            aliases = []
        if isinstance(aliases, str):
            aliases = [aliases]
        for alias in (str(official), *(str(item) for item in aliases)):
            if not alias:
                continue
            if re.search(r"[A-Za-z0-9]", alias):
                expression = (
                    r"(?<![A-Za-z0-9_-])" + re.escape(alias) +
                    r"(?![A-Za-z0-9_-])"
                )
            else:
                expression = re.escape(alias)
            patterns.append((str(official), re.compile(expression, re.IGNORECASE)))

    def resolve(document_name, pages) -> str:
        parts = [str(document_name)]
        for page in pages:
            if isinstance(page, str):
                parts.append(page)
            elif isinstance(page, dict):
                parts.append(str(page.get("text") or ""))
            else:
                parts.append(str(getattr(page, "text", "") or ""))
        combined = "\n".join(parts)
        found = {official for official, pattern in patterns if pattern.search(combined)}
        return next(iter(found)) if len(found) == 1 else "공통"

    return resolve


def build_runtime_app(config_dir: str | Path | None = None):
    """Load local models/adapters before app startup; no network model downloads are performed."""
    root = Path(__file__).resolve().parents[2]
    config = load_config(config_dir)
    data_root = _resolve(root, (config.get("paths") or {}).get("data_root", "var"))
    ensure_data_layout(data_root)
    database_path = data_root / "db" / "server.sqlite3"
    schema_path = Path(__file__).with_name("storage") / "schema.sql"
    initialize_database(database_path, schema_path)

    # Publish the repository's latest versioned rule source before the API opens.
    rule_source = _latest_rule_source(root)
    rule_bundle = load_rules(rule_source)
    rule_bundle_service = RuleBundleService(database_path, data_root)
    rule_bundle_service.publish(rule_source)

    models = config.get("models") or {}
    server_config = config.get("server") or {}
    ensemble_config = config.get("ensemble") or {}
    server_model = str(
        ensemble_config.get("primary")
        or models.get("server_llm")
        or "qwen2.5:7b"
    )
    embedding_id = models.get("embedding", "multilingual-e5-small")
    embedding_path = models.get("embedding_path")
    if not embedding_path:
        raise RuntimeError("models.embedding_path must be set in config/config.local.yaml")
    resolved_embedding_path = _resolve(root, embedding_path)
    if not resolved_embedding_path.exists():
        raise FileNotFoundError(f"Embedding model directory is missing: {resolved_embedding_path}")

    embedder = SentenceTransformerEmbedder(
        model_id=embedding_id,
        model_path=resolved_embedding_path,
        device="cuda" if _cuda_available() else "cpu",
    )
    tokenizer = _load_tokenizer(root, config)
    vector_store = ChromaVectorStore(data_root / "chroma", collection_name="manual_chunks")
    pdf_extractor = PyMuPdfTextExtractor()
    ollama_url = server_config.get("ollama_url", "http://127.0.0.1:11434")

    num_ctx = int(server_config.get("num_ctx", 4096))
    primary = OllamaEngine(
        model_id=server_model,
        base_url=ollama_url,
        timeout_s=float(server_config.get("ollama_timeout_s", 60)),
        tokenizer=tokenizer,
        num_ctx=num_ctx,
    )
    engines = [primary]
    checker = None
    try:
        # The management/API server must start even when the optional local Ollama
        # daemon is unavailable. Model inference resumes when Ollama is available.
        answer_check_mode = str((config.get("answer_check") or {}).get("server", "NONE")).upper()
        if answer_check_mode == AnswerCheckMethod.NONE.value:
            checker = PassThroughAnswerChecker()
        elif answer_check_mode == AnswerCheckMethod.ENSEMBLE.value:
            configured_models = ensemble_config.get("models") or []
            if not isinstance(configured_models, list) or not all(
                isinstance(model_id, str) and model_id.strip() for model_id in configured_models
            ):
                raise ValueError("ensemble.models must be a list of non-empty model identifiers")
            model_ids = list(dict.fromkeys(model_id.strip() for model_id in configured_models))
            if server_model not in model_ids:
                raise RuntimeError("ensemble.primary must be included in ensemble.models")
            secondary_model_ids = [model_id for model_id in model_ids if model_id != server_model]
            if not secondary_model_ids:
                raise RuntimeError("answer_check.server=ENSEMBLE requires secondary models in ensemble.models")

            secondary_engines = []
            for model_id in secondary_model_ids:
                engine = OllamaEngine(
                    model_id=model_id,
                    base_url=ollama_url,
                    timeout_s=float(server_config.get("ollama_timeout_s", 60)),
                    tokenizer=tokenizer,
                    num_ctx=num_ctx,
                )
                secondary_engines.append(engine)
                engines.append(engine)

            agreement_config = config.get("agreement") or {}
            judge = AnswerAgreementJudge(
                numeric_tolerance=float(agreement_config.get("numeric_tolerance", 0.01)),
                step_order_min=float(agreement_config.get("step_order_min", 0.8)),
                semantic_min=float(agreement_config.get("semantic_min", 0.85)),
                embedder=embedder,
                equipment_dictionary=rule_bundle.get("equipment"),
                measured_terms=rule_bundle.get("measured_terms"),
                qualifier_groups=rule_bundle.get("numeric_qualifier_groups"),
            )
            query_workers = int(server_config.get("query_workers", 4))
            checker = EnsembleAnswerVerifier(
                secondary_engines,
                timeout_s=float(ensemble_config.get("timeout_s", 20)),
                max_tokens_by_mode=(config.get("mode") or {}).get("max_tokens"),
                max_workers=max(1, query_workers) * len(secondary_engines),
                judge=judge,
            )
        else:
            raise ValueError(f"Unsupported answer_check.server setting: {answer_check_mode}")

        risk_classifier_path = models.get("risk_classifier_path")
        classifier = SklearnRiskClassifier(
            _resolve(root, risk_classifier_path) if risk_classifier_path else None,
            expected_dimension=getattr(embedder, "dimension", None),
            expected_embedding_model_id=embedding_id,
        )
        mode_config = config.get("mode") or {}
        answer_generator = AnswerGenerator(
            prompt_builder=EvidencePromptBuilder(n_ctx=num_ctx),
            k_by_mode=mode_config.get("k"),
            tokens_by_mode=mode_config.get("max_tokens"),
        )
        pipeline = QueryPipeline(
            embedder=embedder,
            vector_store=vector_store,
            engine=primary,
            answer_checker=checker,
            answer_generator=answer_generator,
            classifier=classifier,
            rule_bundle=rule_bundle,
            config=config,
            processed_by=ProcessedBy.SERVER,
            data_root=data_root,
        )
        device_token_verifier = PerRequestDeviceTokenVerifier(
            lambda: connect_database(database_path, timeout=10.0, check_same_thread=False)
        )
        app = create_app(
            config_dir=config_dir,
            database_path=database_path,
            data_root=data_root,
            vector_store=vector_store,
            embedder=embedder,
            pdf_extractor=pdf_extractor,
            tokenizer=tokenizer,
            equipment_resolver=_equipment_resolver(rule_bundle.get("equipment") or {}),
            query_pipeline=pipeline,
            device_token_verifier=device_token_verifier,
            rule_bundle_service=rule_bundle_service,
        )
        app.state.runtime_engines = engines
        app.state.runtime_answer_checker = checker
        return app
    except Exception:
        for engine in engines:
            engine.close()
        if isinstance(checker, EnsembleAnswerVerifier):
            checker.close()
        raise


def main() -> None:
    import uvicorn

    root = Path(__file__).resolve().parents[2]
    config = load_config()
    server = config.get("server") or {}
    tls = config.get("tls") or {}
    port_value = server.get("https_port")
    cert_value, key_value = tls.get("server_cert_path"), tls.get("server_key_path")
    if not port_value:
        raise RuntimeError(
            "server.https_port is not set. The team must decide this port (Q-15) "
            "before enabling HTTPS; do not guess a port."
        )
    if not cert_value or not key_value:
        raise RuntimeError("tls.server_cert_path and tls.server_key_path must be set")
    cert_path, key_path = _resolve(root, cert_value), _resolve(root, key_value)
    if not cert_path.is_file() or not key_path.is_file():
        raise FileNotFoundError(
            f"HTTPS certificate/key not found: {cert_path}, {key_path}. "
            "Generate the self-signed certificate after deciding the server address (A-02/A-03)."
        )

    app = build_runtime_app()
    uvicorn.run(
        app,
        host=str(server.get("host", "0.0.0.0")),
        port=int(port_value),
        workers=1,
        ssl_certfile=str(cert_path),
        ssl_keyfile=str(key_path),
        log_level=str(server.get("log_level", "info")),
    )


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
