"""Production bootstrap for the HTTPS management server (A-04, R-01~R-03, R-09, S-40)."""
from __future__ import annotations

import logging
import re
import time
from pathlib import Path
from typing import Any

from ondevice_rag.ragcore.adapters.chroma_vector_store import ChromaVectorStore
from ondevice_rag.ragcore.database import connect_database
from ondevice_rag.ragcore.adapters.ollama_engine import OllamaEngine
from ondevice_rag.ragcore.adapters.pymupdf_text_extractor import PyMuPdfTextExtractor
from ondevice_rag.ragcore.adapters.sentence_transformer_embedder import SentenceTransformerEmbedder
from ondevice_rag.ragcore.adapters.sklearn_risk_classifier import SklearnRiskClassifier
from ondevice_rag.ragcore.analysis.rule_loader import latest_rules_path, load_rules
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


def _ensure_ollama_ready(engine, *, attempts: int = 5, retry_delay_s: float = 2.0) -> bool:
    """Warm one configured model with bounded retries without blocking API availability forever."""
    for attempt in range(1, attempts + 1):
        try:
            engine.ensure_ready()
        except Exception as exc:
            if attempt == attempts:
                logger.warning(
                    "Ollama 모델 준비에 %s회 실패했습니다. 관리 API는 계속 시작하며, "
                    "내부망 질의는 Ollama가 복구된 뒤 사용할 수 있습니다: %s",
                    attempts,
                    exc,
                )
                return False
            logger.warning(
                "Ollama가 아직 준비되지 않았습니다(%s/%s): %s",
                attempt,
                attempts,
                exc,
            )
            time.sleep(retry_delay_s)
        else:
            logger.info("Ollama 기본 모델이 준비되었습니다: %s", engine.model_id)
            return True
    return False


def _validated_https_port(value: object) -> int:
    try:
        port = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("server.https_port must be an integer between 1024 and 65535") from exc
    if isinstance(value, bool) or not 1024 <= port <= 65535:
        raise ValueError(
            "server.https_port must be between 1024 and 65535 for the unprivileged service account"
        )
    return port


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
    return latest_rules_path(root / "rules")


def _equipment_resolver(equipment_dictionary: dict[str, Any]):
    filename_patterns: list[tuple[str, re.Pattern[str]]] = []
    body_patterns: list[tuple[str, re.Pattern[str]]] = []
    for official, entry in equipment_dictionary.items():
        aliases = entry.get("aliases", []) if isinstance(entry, dict) else entry
        if aliases is None:
            aliases = []
        if isinstance(aliases, str):
            aliases = [aliases]
        for alias in (str(official), *(str(item) for item in aliases)):
            if not alias:
                continue
            escaped_alias = re.escape(alias)
            if re.search(r"[A-Za-z0-9]", alias):
                # Filename convention:
                # - Use "_" or whitespace between an equipment code and version/other metadata.
                # - Hyphens inside a model code are part of the code.
                # - A hyphen next to Korean descriptor text may separate the descriptor and code.
                # - Do not use ASCII hyphens to join versions or multiple equipment codes.
                filename_expression = (
                    r"(?<![A-Za-z0-9])(?<![A-Za-z0-9]-)" + escaped_alias +
                    r"(?![A-Za-z0-9]|-[A-Za-z0-9])"
                )
                # Keep body matching strict: identifiers such as SN_803A and TAG_PUMP-01
                # must not be mistaken for equipment names.
                body_expression = (
                    r"(?<![A-Za-z0-9_-])" + escaped_alias +
                    r"(?![A-Za-z0-9_-])"
                )
            else:
                filename_expression = escaped_alias
                body_expression = escaped_alias
            filename_patterns.append(
                (str(official), re.compile(filename_expression, re.IGNORECASE))
            )
            body_patterns.append(
                (str(official), re.compile(body_expression, re.IGNORECASE))
            )

    def _matches(patterns: list[tuple[str, re.Pattern[str]]], text: str) -> set[str]:
        return {official for official, pattern in patterns if pattern.search(text)}

    def resolve(document_name, pages) -> str:
        # Design §5.3: a unique equipment name in the filename takes precedence.
        # Only inspect the PDF body when the filename contains no equipment name.
        name_matches = _matches(filename_patterns, str(document_name))
        if len(name_matches) == 1:
            return next(iter(name_matches))
        if name_matches:
            return "공통"

        page_texts = []
        for page in pages:
            if isinstance(page, str):
                page_texts.append(page)
            elif isinstance(page, dict):
                page_texts.append(str(page.get("text") or ""))
            else:
                page_texts.append(str(getattr(page, "text", "") or ""))
        body_matches = _matches(body_patterns, "\n".join(page_texts))
        return next(iter(body_matches)) if len(body_matches) == 1 else "공통"

    return resolve


def _build_judge(config: dict, embedder, rule_bundle: dict, *, ensemble: bool):
    """서버 답변 일치 판정기(AnswerAgreementJudge). agreement 설정이 잘못되어 ValueError가 나면:
    앙상블(ensemble=True)은 판정기를 쓰므로 그대로 올리고, 그 밖에는 오류 로그만 남기고 None을 돌려준다
    (사후 검증 워커 없이 시작한다. create_app이 '워커 없이 시작합니다' 경고를 낸다)."""
    agreement_config = config.get("agreement") or {}
    try:
        return AnswerAgreementJudge(
            numeric_tolerance=float(agreement_config.get("numeric_tolerance", 0.01)),
            step_order_min=float(agreement_config.get("step_order_min", 0.8)),
            semantic_min=float(agreement_config.get("semantic_min", 0.85)),
            embedder=embedder,
            equipment_dictionary=rule_bundle.get("equipment"),
            measured_terms=rule_bundle.get("measured_terms"),
            qualifier_groups=rule_bundle.get("numeric_qualifier_groups"),
        )
    except ValueError:
        if ensemble:
            raise
        logger.error(
            "agreement 설정이 잘못되어 사후 검증 판정기를 만들지 못했습니다. 사후 검증 없이 시작합니다.", exc_info=True
        )
        return None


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
        # 앙상블 검증(FR-21)과 사후 검증(FR-25, PostVerificationWorker)은 같은 판정 규칙(4.9절)을 쓰지만, 사후 검증 판정기는
        # 아래에서 임베딩 모델 없이 따로 만든다(ISS-225). 서버는 시작할 때 게시한
        # 규칙 판 하나만 쓰므로(규칙을 바꾸려면 다시 시작) 단말기처럼 규칙 판마다 새로 만들 필요가 없다.
        # 엔진 정리 except 안에서 만든다(생성 실패 때 primary 엔진을 닫기 위해).
        judge = _build_judge(
            config, embedder, rule_bundle, ensemble=answer_check_mode == AnswerCheckMethod.ENSEMBLE.value
        )
        # 사후 검증(FR-25)은 answer_check와 상관없이 늘 돌므로 의미 유사도(Rule 5) 없이 판정한다(ISS-225). e5 임베딩은
        # 뜻이 반대인 답('차단하세요'와 '차단하지 마세요', 코사인 0.97~0.99)도 일치로 봐 불일치 알림을 놓친다. 비교할
        # 사실(수치·장비·절차)이 없는 답은 불일치(알림)가 되는 안전한 쪽을 고른다. 앙상블은 지금처럼 임베딩을 쓴다.
        post_verification_judge = (
            _build_judge(config, None, rule_bundle, ensemble=False) if judge is not None else None
        )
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
                    num_ctx=num_ctx,
                )
                secondary_engines.append(engine)
                engines.append(engine)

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

        # Ollama is optional for the management API. Prepare every configured model
        # (including ensemble auxiliaries), but keep administrator endpoints available
        # when a local model is temporarily unavailable.
        for engine in engines:
            _ensure_ollama_ready(engine, attempts=5, retry_delay_s=2.0)

        risk_classifier_value = models.get("risk_classifier_path")
        risk_classifier_path = _resolve(root, risk_classifier_value) if risk_classifier_value else None
        risk_model_available = bool(
            risk_classifier_path
            and (
                risk_classifier_path.is_file()
                or (
                    risk_classifier_path.is_dir()
                    and (
                        list(risk_classifier_path.glob("*.joblib"))
                        or (risk_classifier_path / "risk_classifier.joblib").is_file()
                    )
                )
            )
        )
        if not risk_model_available:
            logger.warning(
                "위험도 분류기 파일을 찾을 수 없어 키워드 기반 위험도 판정만 사용합니다: %s",
                risk_classifier_path or "(models.risk_classifier_path 미설정)",
            )
        classifier = SklearnRiskClassifier(
            risk_classifier_path,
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
            post_verification_judge=post_verification_judge,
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
    port = _validated_https_port(port_value)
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
        port=port,
        workers=1,
        ssl_certfile=str(cert_path),
        ssl_keyfile=str(key_path),
        log_level=str(server.get("log_level", "info")),
    )


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
