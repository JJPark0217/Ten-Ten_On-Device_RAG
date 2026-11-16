"""Production bootstrap for the HTTPS management server (R-01~R-03, A-04, S-40)."""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from ondevice_rag.ragcore.adapters.chroma_vector_store import ChromaVectorStore
from ondevice_rag.ragcore.adapters.ollama_engine import OllamaEngine
from ondevice_rag.ragcore.adapters.pymupdf_text_extractor import PyMuPdfTextExtractor
from ondevice_rag.ragcore.adapters.sentence_transformer_embedder import SentenceTransformerEmbedder
from ondevice_rag.ragcore.config import load_config
from ondevice_rag.ragcore.database_initializer import initialize_database
from ondevice_rag.ragcore.domain.enums import AnswerCheckMethod, ProcessedBy
from ondevice_rag.ragcore.pipeline.query_pipeline import QueryPipeline
from ondevice_rag.ragcore.verification.pass_through_answer_checker import PassThroughAnswerChecker
from ondevice_rag.server.main import create_app
from ondevice_rag.server.storage.data_layout import ensure_data_layout
from ondevice_rag.server.verification.ensemble_answer_verifier import EnsembleAnswerVerifier

logger = logging.getLogger("ondevice_rag.server.run")


def _resolve(root: Path, value: str | Path) -> Path:
    path = Path(value).expanduser()
    return path.resolve() if path.is_absolute() else (root / path).resolve()


def _cuda_available() -> bool:
    try:
        import torch
        return bool(torch.cuda.is_available())
    except Exception:
        return False


def _tokenizer_from_config(root: Path, config: dict[str, Any]):
    model_path = (config.get("models") or {}).get("tokenizer_path")
    if not model_path:
        raise RuntimeError(
            "models.tokenizer_path must be set for production ingestion; "
            "the ManualChunker whitespace fallback is for isolated tests only"
        )
    path = _resolve(root, model_path)
    if not path.exists():
        raise FileNotFoundError(f"Configured chunk tokenizer directory is missing: {path}")
    try:
        from transformers import AutoTokenizer
    except ImportError as exc:
        raise RuntimeError("Tokenizer configured but transformers is not installed") from exc
    return AutoTokenizer.from_pretrained(str(path), local_files_only=True)


def build_runtime_app(config_dir: str | Path | None = None):
    """Load models/adapters before app startup; fail closed if a required model is absent."""
    root = Path(__file__).resolve().parents[2]
    config = load_config(config_dir)
    data_root = _resolve(root, (config.get("paths") or {}).get("data_root", "var"))
    ensure_data_layout(data_root)
    database_path = data_root / "db" / "server.sqlite3"
    schema_path = Path(__file__).with_name("storage") / "schema.sql"
    initialize_database(database_path, schema_path)

    model_config = config.get("models") or {}
    server_model = model_config.get("server_llm", "qwen2.5:7b")
    embedding_id = model_config.get("embedding", "multilingual-e5-small")
    embedding_path = model_config.get("embedding_path")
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
    vector_store = ChromaVectorStore(data_root / "chroma", collection_name="manual_chunks")
    pdf_extractor = PyMuPdfTextExtractor()
    tokenizer = _tokenizer_from_config(root, config)

    server_config = config.get("server") or {}
    base_url = server_config.get("ollama_url", "http://127.0.0.1:11434")
    primary = OllamaEngine(
        model_id=server_model,
        base_url=base_url,
        timeout_s=float(server_config.get("ollama_timeout_s", 60)),
    )
    engines = [primary]
    checker = None
    try:
        # Startup sequence step 2: verify and warm the primary model before opening the API.
        primary.ensure_ready()
        answer_check_mode = str((config.get("answer_check") or {}).get("server", "NONE")).upper()
        if answer_check_mode == AnswerCheckMethod.NONE.value:
            checker = PassThroughAnswerChecker()
        elif answer_check_mode == AnswerCheckMethod.ENSEMBLE.value:
            ensemble_config = config.get("ensemble") or {}
            secondary_models = ensemble_config.get("secondary_models") or []
            if not secondary_models:
                raise RuntimeError(
                    "answer_check.server=ENSEMBLE requires ensemble.secondary_models; "
                    "confirm model availability and licence before configuring them"
                )
            secondary_engines = []
            for model_id in secondary_models:
                engine = OllamaEngine(
                    model_id=str(model_id),
                    base_url=base_url,
                    timeout_s=float(server_config.get("ollama_timeout_s", 60)),
                )
                engine.ensure_ready()
                secondary_engines.append(engine)
                engines.append(engine)
            checker = EnsembleAnswerVerifier(
                secondary_engines,
                timeout_s=float(ensemble_config.get("timeout_s", 20)),
                max_tokens_by_mode=(config.get("mode") or {}).get("max_tokens"),
            )
        else:
            raise ValueError(f"Unsupported answer_check.server setting: {answer_check_mode}")

        pipeline = QueryPipeline(
            embedder=embedder,
            vector_store=vector_store,
            engine=primary,
            answer_checker=checker,
            config=config,
            processed_by=ProcessedBy.SERVER,
            data_root=data_root,
        )
        app = create_app(
            config_dir=config_dir,
            database_path=database_path,
            data_root=data_root,
            vector_store=vector_store,
            embedder=embedder,
            pdf_extractor=pdf_extractor,
            tokenizer=tokenizer,
            query_pipeline=pipeline,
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
    cert_value, key_value = tls.get("server_cert_path"), tls.get("server_key_path")
    port_value = server.get("https_port")
    if not port_value:
        raise RuntimeError(
            "server.https_port is not set. The team must decide this port (checklist Q-15) "
            "before starting the HTTPS server."
        )
    if not cert_value or not key_value:
        raise RuntimeError("tls.server_cert_path and tls.server_key_path must be set")
    cert_path, key_path = _resolve(root, cert_value), _resolve(root, key_value)
    if not cert_path.is_file() or not key_path.is_file():
        raise FileNotFoundError(
            f"HTTPS certificate/key not found: certificate={cert_path}, key={key_path}. "
            "Run deploy/server/scripts/generate-self-signed-cert.sh after deciding the server address."
        )
    app = build_runtime_app()
    try:
        uvicorn.run(
            app,
            host=str(server.get("host", "0.0.0.0")),
            port=int(port_value),
            workers=1,
            ssl_certfile=str(cert_path),
            ssl_keyfile=str(key_path),
            log_level=str(server.get("log_level", "info")),
        )
    finally:
        for engine in getattr(app.state, "runtime_engines", []):
            engine.close()
        checker = getattr(app.state, "runtime_answer_checker", None)
        if isinstance(checker, EnsembleAnswerVerifier):
            checker.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
