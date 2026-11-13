"""FastAPI application factory for the management server (v3 §§2.2, 2.3)."""
from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from ondevice_rag.ragcore.config import load_config
from ondevice_rag.ragcore.database import connect_database
from ondevice_rag.ragcore.database_initializer import initialize_database
from ondevice_rag.server.api.admin_routes import router as admin_router
from ondevice_rag.server.api.document_routes import router as document_router
from ondevice_rag.server.auth.admin_auth_service import AdminAuthService
from ondevice_rag.server.auth.admin_session_store import AdminSessionStore
from ondevice_rag.server.documents.document_deletion_service import DocumentDeletionService
from ondevice_rag.server.documents.document_recovery_service import DocumentRecoveryService
from ondevice_rag.server.documents.document_registration_service import DocumentRegistrationService, UploadBatchStore
from ondevice_rag.server.documents.ingestion_worker import IngestionWorker
from ondevice_rag.server.documents.original_file_store import OriginalFileStore
from ondevice_rag.server.storage.server_settings_repository import ServerSettingsRepository


def _session_idle_seconds(config: dict) -> int:
    """config.yaml의 admin.session_idle_min(분, T-17)을 초로 바꾼다. 없으면 10분, 양의 정수가 아니면 ValueError."""
    minutes = (config.get("admin") or {}).get("session_idle_min", 10)
    if isinstance(minutes, bool) or not isinstance(minutes, int) or minutes <= 0:
        raise ValueError(f"admin.session_idle_min은 양의 정수(분)여야 합니다: {minutes!r}")
    return minutes * 60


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
) -> FastAPI:
    """Build the app; adapters are injected so missing team adapters fail explicitly."""
    config = load_config(config_dir)
    repository_root = Path(__file__).resolve().parents[2]
    configured_root = Path(data_root or config.get("paths", {}).get("data_root") or "var")
    resolved_data_root = configured_root if configured_root.is_absolute() else repository_root / configured_root
    db_path = Path(database_path) if database_path else resolved_data_root / "db" / "server.sqlite3"
    schema_path = Path(__file__).with_name("storage") / "schema.sql"
    initialize_database(db_path, schema_path)

    def db_connect():
        return connect_database(db_path, timeout=10.0, check_same_thread=False)

    settings_connection = db_connect()
    admin_auth = AdminAuthService(ServerSettingsRepository(settings_connection))
    admin_sessions = AdminSessionStore(idle_timeout_seconds=_session_idle_seconds(config))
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

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # R-03 시작 순서: 문서 복구(③) 다음에 워커 시작(④). 복구가 다시 큐에 넣은 작업을 워커가 시작하기 전에 확정해 둔다.
        app.state.recovery_report = recovery.recover_unfinished_documents()
        worker.start()
        try:
            yield
        finally:
            worker.stop()
            settings_connection.close()

    app = FastAPI(title="Ten-Ten On-Device RAG Management Server", version="0.2.0", lifespan=lifespan)
    app.state.config = config
    app.state.data_root = resolved_data_root
    app.state.database_path = db_path
    app.state.cookie_secure = bool(config.get("server", {}).get("cookie_secure", True))
    app.state.db_connection = db_connect
    app.state.settings_connection = settings_connection
    app.state.admin_auth = admin_auth
    app.state.admin_sessions = admin_sessions
    app.state.original_store = original_store
    app.state.ingestion_worker = worker
    app.state.upload_batches = batch_store
    app.state.document_registration = registration
    app.state.document_deletion = deletion
    app.state.document_recovery = recovery
    app.state.vector_store = vector_store
    app.include_router(admin_router)
    app.include_router(document_router)
    static_dir = Path(__file__).with_name("static")
    if static_dir.is_dir():
        app.mount("/static", StaticFiles(directory=static_dir), name="static")
    return app


app = create_app()
