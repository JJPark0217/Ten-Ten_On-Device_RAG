"""FastAPI application factory for the management server (v3 §§2.2, 2.3)."""
from __future__ import annotations

from contextlib import asynccontextmanager
import logging
from pathlib import Path

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from ondevice_rag.ragcore.domain.api_schemas import ErrorResponse
from ondevice_rag.ragcore.domain.enums import ErrorCode

from ondevice_rag.ragcore.config import load_config
from ondevice_rag.ragcore.database import connect_database
from ondevice_rag.ragcore.database_initializer import initialize_database
from ondevice_rag.server.storage.data_layout import ensure_data_layout
from ondevice_rag.server.api.admin_routes import router as admin_router
from ondevice_rag.server.api.device_routes import router as device_router
from ondevice_rag.server.api.document_routes import router as document_router
from ondevice_rag.server.auth.admin_auth_service import AdminAuthService
from ondevice_rag.server.auth.admin_session_store import AdminSessionStore
from ondevice_rag.server.devices.device_token_verifier import (
    DeviceTokenVerifier,
    PerRequestDeviceTokenVerifier,
)
from ondevice_rag.server.documents.document_deletion_service import DocumentDeletionService
from ondevice_rag.server.documents.document_recovery_service import DocumentRecoveryService
from ondevice_rag.server.documents.document_registration_service import DocumentRegistrationService, UploadBatchStore
from ondevice_rag.server.documents.ingestion_worker import IngestionWorker
from ondevice_rag.server.documents.original_file_store import OriginalFileStore
from ondevice_rag.server.query.query_job_board import DEFAULT_WORKERS, QueryJobBoard
from ondevice_rag.server.query.server_query_service import ServerQueryService
from ondevice_rag.server.storage.server_settings_repository import ServerSettingsRepository
from ondevice_rag.server.sync.rule_bundle_service import RuleBundleService
from ondevice_rag.server.verification.post_verification_worker import PostVerificationWorker

logger = logging.getLogger(__name__)


def _initialize_embedding_model_setting(settings: ServerSettingsRepository, model_id: str | None) -> None:
    """Record the embedding model once; never silently relabel an existing Chroma index."""
    if not isinstance(model_id, str) or not model_id.strip():
        logger.warning("임베딩 모델 ID가 없어 server_settings.embedding_model_id를 설정하지 못했습니다.")
        return
    configured = model_id.strip()
    existing = settings.get("embedding_model_id")
    if existing is None or not existing.strip():
        settings.set("embedding_model_id", configured)
        logger.info("임베딩 모델 ID를 처음 설정했습니다: %s", configured)
    elif existing != configured:
        logger.warning(
            "설정된 임베딩 모델(%s)과 현재 모델(%s)이 다릅니다. 기존 값을 유지합니다. "
            "기존 Chroma 벡터는 재임베딩 절차(Q-08) 전까지 변경하지 마세요.",
            existing,
            configured,
        )


def _requeue_interrupted_post_verifications(db_connect) -> int:
    """R-03 startup recovery: return interrupted verification records to QUEUED."""
    connection = db_connect()
    try:
        cursor = connection.execute(
            "UPDATE offline_records SET verify_status = 'QUEUED' WHERE verify_status = 'RUNNING'"
        )
        connection.commit()
        return max(0, int(cursor.rowcount))
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def _session_idle_seconds(config: dict) -> int:
    """config.yaml의 admin.session_idle_min(분, T-17)을 초로 바꾼다. 없으면 10분, 양의 정수가 아니면 ValueError."""
    minutes = (config.get("admin") or {}).get("session_idle_min", 10)
    if isinstance(minutes, bool) or not isinstance(minutes, int) or minutes <= 0:
        raise ValueError(f"admin.session_idle_min은 양의 정수(분)여야 합니다: {minutes!r}")
    return minutes * 60


def _admin_auth_enabled(config: dict) -> bool:
    """config.yaml의 admin.auth_enabled. false면 관리자 로그인·암호 확인을 끈다(캡스톤 시연용, 12-01 교수님 피드백).
    없으면 true(기존 동작), bool이 아니면 ValueError."""
    enabled = (config.get("admin") or {}).get("auth_enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError(f"admin.auth_enabled는 true 또는 false여야 합니다: {enabled!r}")
    return enabled


def create_app(
    *,
    config_dir: str | Path | None = None,
    database_path: str | Path | None = None,
    data_root: str | Path | None = None,
    vector_store=None,
    embedder=None,
    pdf_extractor=None,
    tokenizer=None,
    equipment_resolver=None,
    query_pipeline=None,
    device_token_verifier=None,
    post_verification_worker=None,
    rule_bundle_service: RuleBundleService | None = None,
    post_verification_judge=None,
) -> FastAPI:
    """Build the app; adapters are injected so missing team adapters fail explicitly.

    query_pipeline(공통 코어 C-20)이 없으면 단말기 질의 API는 503으로 답한다.
    device_token_verifier는 여러 요청 스레드에서 동시에 불리므로 스레드에 안전해야 하고 다른 쓰기와 연결을 공유하면 안 된다.
    연결 하나에 묶인 DeviceTokenVerifier는 그대로 받지 않는다. app.state.db_connection으로 만든
    PerRequestDeviceTokenVerifier(호출마다 새 연결)를 쓴다.
    사후 검증 워커(P-11): post_verification_worker를 넣으면 그것을 쓰고, 없으면 query_pipeline과 post_verification_judge
    (AnswerAgreementJudge)가 둘 다 있을 때 PostVerificationWorker를 만든다(질의 처리 풀이 바쁘면 기다린다). 둘 중 하나라도
    없으면 워커 없이 시작하고, 올라온 이력은 QUEUED로 쌓인다.
    """
    if isinstance(device_token_verifier, DeviceTokenVerifier):
        raise ValueError("DeviceTokenVerifier는 연결 하나에 묶여 여러 스레드에서 쓰면 결과가 어긋납니다. "
                         "PerRequestDeviceTokenVerifier(db_connect)를 넣으세요.")
    config = load_config(config_dir)
    repository_root = Path(__file__).resolve().parents[2]
    configured_root = Path(data_root or config.get("paths", {}).get("data_root") or "var")
    resolved_data_root = configured_root if configured_root.is_absolute() else repository_root / configured_root
    ensure_data_layout(resolved_data_root)
    db_path = Path(database_path) if database_path else resolved_data_root / "db" / "server.sqlite3"
    schema_path = Path(__file__).with_name("storage") / "schema.sql"
    initialize_database(db_path, schema_path)

    def db_connect():
        return connect_database(db_path, timeout=10.0, check_same_thread=False)

    settings_connection = db_connect()
    settings_repository = ServerSettingsRepository(settings_connection)
    if embedder is not None:
        _initialize_embedding_model_setting(settings_repository, getattr(embedder, "model_id", None))
        settings_connection.commit()
    admin_auth = AdminAuthService(settings_repository)
    admin_sessions = AdminSessionStore(idle_timeout_seconds=_session_idle_seconds(config))
    admin_auth_enabled = _admin_auth_enabled(config)
    original_store = OriginalFileStore(resolved_data_root)
    batch_store = UploadBatchStore()
    worker = IngestionWorker(
        db_connect=db_connect, original_store=original_store, vector_store=vector_store,
        embedder=embedder, pdf_extractor=pdf_extractor, tokenizer=tokenizer,
        min_chars_per_page=int(config.get("ingest", {}).get("min_chars_per_page", 20)),
        chunk_tokens=256, overlap_tokens=32, equipment_resolver=equipment_resolver,
        batch_store=batch_store, embedding_batch_size=16,
    )
    registration = DocumentRegistrationService(
        db_connect=db_connect, original_store=original_store,
        ingestion_worker=worker, batch_store=batch_store,
    )
    deletion = DocumentDeletionService(
        db_connect=db_connect, original_store=original_store, vector_store=vector_store,
    )
    recovery = DocumentRecoveryService(
        db_connect=db_connect, original_store=original_store, ingestion_worker=worker,
        deletion_service=deletion, registration_service=registration,
    )

    query_service = None
    query_jobs = None
    if query_pipeline is not None:
        query_service = ServerQueryService(pipeline=query_pipeline, db_connect=db_connect)
        query_workers = config.get("server", {}).get("query_workers")
        query_jobs = QueryJobBoard(   # 잘못된 스레드 수(0, 문자열 등)는 여기서 ValueError로 알린다
            query_service.answer_for_device,
            workers=DEFAULT_WORKERS if query_workers is None else query_workers,
        )
        if post_verification_worker is None and post_verification_judge is not None:
            board = query_jobs
            post_verification_worker = PostVerificationWorker(
                db_connect, query_service.answer_with_level, post_verification_judge,
                is_busy=lambda: board.pool_count() > 0,
            )
    if post_verification_worker is None:
        logger.warning("사후 검증 워커 없이 시작합니다(질의 파이프라인 또는 판정기 없음). 올라온 이력은 대기열에 쌓입니다.")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # R-03 시작 순서: 문서 복구(③) 다음에 워커 시작(④). 복구가 다시 큐에 넣은 작업을 워커가 시작하기 전에 확정해 둔다.
        # R-03: interrupted document work and verification jobs are recovered before workers/API serve traffic.
        app.state.recovery_report = recovery.recover_unfinished_documents()
        app.state.requeued_post_verifications = _requeue_interrupted_post_verifications(db_connect)
        logger.info("복구한 사후 검증 작업: %s건", app.state.requeued_post_verifications)
        if post_verification_worker is not None:
            post_verification_worker.start()
        worker.start()
        try:
            yield
        finally:
            worker.stop()
            if post_verification_worker is not None:
                post_verification_worker.stop()    # 워커는 질의 풀·엔진을 쓰므로 그것들보다 먼저 멈춘다
            if query_jobs is not None:
                query_jobs.shutdown()
            for engine in getattr(app.state, "runtime_engines", []):
                close = getattr(engine, "close", None)
                if callable(close):
                    close()
            checker = getattr(app.state, "runtime_answer_checker", None)
            close_checker = getattr(checker, "close", None)
            if callable(close_checker):
                close_checker()
            settings_connection.close()

    app = FastAPI(title="Ten-Ten On-Device RAG Management Server", version="0.2.0", lifespan=lifespan)

    @app.exception_handler(RequestValidationError)
    async def request_validation_error_handler(request, exc: RequestValidationError):
        # Keep FastAPI's 422 responses consistent with the public API error contract.
        body = ErrorResponse(
            code=ErrorCode.INVALID_INPUT,
            message="요청 형식이 올바르지 않습니다.",
        )
        return JSONResponse(
            status_code=422,
            content=body.model_dump(mode="json"),
        )

    app.state.config = config
    app.state.data_root = resolved_data_root
    app.state.database_path = db_path
    app.state.cookie_secure = bool(config.get("server", {}).get("cookie_secure", True))
    app.state.db_connection = db_connect
    app.state.settings_connection = settings_connection
    app.state.admin_auth = admin_auth
    app.state.admin_sessions = admin_sessions
    app.state.admin_auth_enabled = admin_auth_enabled
    app.state.original_store = original_store
    app.state.ingestion_worker = worker
    app.state.upload_batches = batch_store
    app.state.document_registration = registration
    app.state.document_deletion = deletion
    app.state.document_recovery = recovery
    app.state.vector_store = vector_store
    app.state.query_service = query_service
    app.state.query_jobs = query_jobs
    app.state.device_token_verifier = (
        device_token_verifier
        if device_token_verifier is not None
        else PerRequestDeviceTokenVerifier(db_connect)
    )
    app.state.post_verification_worker = post_verification_worker
    app.state.rule_bundle_service = rule_bundle_service
    app.state.runtime_engines = []
    app.state.runtime_answer_checker = None
    app.include_router(admin_router)
    app.include_router(document_router)
    app.include_router(device_router)
    static_dir = Path(__file__).with_name("static")
    if static_dir.is_dir():
        app.mount("/static", StaticFiles(directory=static_dir), name="static")
    return app


# Use `python -m ondevice_rag.server.run` for the configured HTTPS runtime.
# Importing this module deliberately does not create a second default app/DB.
