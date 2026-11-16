from __future__ import annotations

from pathlib import Path

import sys
import types

from fastapi.testclient import TestClient

from ondevice_rag.ragcore.domain.objects import GenerationOptions
from ondevice_rag.ragcore.adapters.ollama_engine import OllamaEngine
from ondevice_rag.ragcore.adapters.pymupdf_text_extractor import PyMuPdfTextExtractor
from ondevice_rag.ragcore.domain.enums import PdfFailReason
from ondevice_rag.ragcore.domain.exceptions import PdfExtractionError
from ondevice_rag.server.main import create_app


class _Response:
    def __init__(self, body):
        self._body = body

    def raise_for_status(self):
        return None

    def json(self):
        return self._body


class _OllamaClient:
    def __init__(self):
        self.calls = []

    def get(self, path):
        assert path == "/api/tags"
        return _Response({"models": [{"name": "qwen2.5:7b"}]})

    def post(self, path, json):
        self.calls.append((path, json))
        return _Response({"response": "The answer", "total_duration": 2_500_000})


def test_ollama_engine_implements_generate_and_model_warmup():
    client = _OllamaClient()
    engine = OllamaEngine("qwen2.5:7b", client=client)
    output = engine.generate(
        "question",
        GenerationOptions(max_tokens=128, temperature=0.0, seed=7, want_logprobs=False),
    )
    assert output.text == "The answer"
    assert output.elapsed_ms == 2.5
    path, payload = client.calls[0]
    assert path == "/api/generate"
    assert payload["model"] == "qwen2.5:7b"
    assert payload["options"] == {"num_predict": 128, "temperature": 0.0, "seed": 7}
    engine.ensure_ready()
    assert len(client.calls) == 2
    engine.close()


def test_pymupdf_extractor_returns_page_text_and_font_sizes(monkeypatch, tmp_path):
    class FakePage:
        def get_text(self, kind, sort=True):
            if kind == "text":
                return "A manual page with enough readable text"
            return {"blocks": [{"lines": [{"spans": [{"size": 10.0}, {"size": 12.5}]}]}]}

    class FakeDocument:
        page_count = 1
        needs_pass = False
        is_encrypted = False

        def load_page(self, index):
            assert index == 0
            return FakePage()

        def close(self):
            self.closed = True

    document = FakeDocument()
    monkeypatch.setitem(sys.modules, "fitz", types.SimpleNamespace(open=lambda path: document))
    path = tmp_path / "manual.pdf"
    path.write_bytes(b"fake")
    result = PyMuPdfTextExtractor().extract_pages(path)
    assert result[0].page_number == 1
    assert result[0].text.startswith("A manual")
    assert result[0].font_sizes == (10.0, 12.5)
    assert document.closed


def test_pymupdf_extractor_reports_encrypted_pdf(monkeypatch, tmp_path):
    class FakeDocument:
        page_count = 0
        needs_pass = True
        is_encrypted = True

        def close(self):
            self.closed = True

    document = FakeDocument()
    monkeypatch.setitem(sys.modules, "fitz", types.SimpleNamespace(open=lambda path: document))
    path = tmp_path / "encrypted.pdf"
    path.write_bytes(b"fake")
    try:
        PyMuPdfTextExtractor().extract_pages(path)
    except PdfExtractionError as exc:
        assert exc.reason is PdfFailReason.ENCRYPTED
    else:
        raise AssertionError("encrypted PDF must be rejected")
    assert document.closed


def _admin_app(tmp_path):
    config = tmp_path / "config"
    config.mkdir()
    (config / "config.yaml").write_text(
        "server:\n  cookie_secure: false\npaths:\n  data_root: var/\n",
        encoding="utf-8",
    )
    return create_app(
        config_dir=config,
        database_path=tmp_path / "var" / "db" / "server.sqlite3",
        data_root=tmp_path / "var",
    )


def test_admin_device_actions_require_session_and_password(tmp_path):
    app = _admin_app(tmp_path)
    with TestClient(app) as client:
        device_id = "123e4567-e89b-42d3-a456-426614174000"
        unauthorized = client.post(
            f"/admin/api/devices/{device_id}/approve",
            json={"device_name": "Line 1", "access_level": 2, "admin_password": "Admin1234"},
        )
        assert unauthorized.status_code == 401

        assert client.post(
            "/admin/api/setup-password", json={"new_password": "Admin1234"}
        ).status_code == 204
        assert client.post("/admin/api/login", json={"password": "Admin1234"}).status_code == 204

        connection = app.state.db_connection()
        try:
            connection.execute(
                """INSERT INTO devices(
                       device_id, device_name, status, reg_secret_hash, registered_at
                   ) VALUES (?, ?, 'PENDING', ?, CURRENT_TIMESTAMP)""",
                (device_id, "kiosk", "x" * 64),
            )
            connection.commit()
        finally:
            connection.close()

        approved = client.post(
            f"/admin/api/devices/{device_id}/approve",
            json={"device_name": "Line 1", "access_level": 2, "admin_password": "Admin1234"},
        )
        assert approved.status_code == 204

        changed = client.post(
            f"/admin/api/devices/{device_id}/access-level",
            json={"access_level": 3, "admin_password": "Admin1234"},
        )
        assert changed.status_code == 204

        connection = app.state.db_connection()
        try:
            connection.execute(
                "UPDATE devices SET device_token_hash = ? WHERE device_id = ?",
                ("t" * 64, device_id),
            )
            connection.commit()
        finally:
            connection.close()

        suspended = client.post(
            f"/admin/api/devices/{device_id}/suspend",
            json={"admin_password": "Admin1234"},
        )
        assert suspended.status_code == 204

        connection = app.state.db_connection()
        try:
            row = connection.execute(
                "SELECT status, access_level, wipe_required FROM devices WHERE device_id = ?",
                (device_id,),
            ).fetchone()
            assert row["status"] == "SUSPENDED"
            assert row["access_level"] == 3
            assert row["wipe_required"] == 1
        finally:
            connection.close()


def test_data_layout_creates_all_runtime_directories_with_private_posix_modes(tmp_path):
    import os
    import stat

    from ondevice_rag.server.storage.data_layout import DATA_DIRECTORIES, ensure_data_layout

    root = tmp_path / "runtime"
    created = ensure_data_layout(root)

    assert len(created) == len(DATA_DIRECTORIES)
    assert all((root / relative).is_dir() for relative in DATA_DIRECTORIES)
    if os.name == "posix":
        assert stat.S_IMODE(root.stat().st_mode) & 0o077 == 0
        assert all(stat.S_IMODE(path.stat().st_mode) & 0o077 == 0 for path in created)


def test_rule_bundle_publish_increments_db_version_with_rules_updated(tmp_path):
    import json

    from ondevice_rag.ragcore.database_initializer import initialize_database
    from ondevice_rag.ragcore.database import connect_database
    from ondevice_rag.server.sync.rule_bundle_service import RuleBundleService

    data_root = tmp_path / "var"
    database_path = data_root / "db" / "server.sqlite3"
    schema_path = (
        __import__("pathlib").Path(__file__).resolve().parents[3]
        / "ondevice_rag" / "server" / "storage" / "schema.sql"
    )
    initialize_database(database_path, schema_path)

    source = tmp_path / "v1.json"
    source.write_text(json.dumps({
        "version": 1,
        "risk_keywords": {"HIGH": ["emergency"], "MEDIUM": ["warning"]},
        "equipment": {},
        "synonyms": {},
        "measured_terms": [],
        "numeric_qualifier_groups": {},
    }), encoding="utf-8")

    service = RuleBundleService(database_path, data_root)
    assert service.publish(source) == 1
    assert service.current_version() == 1

    connection = connect_database(database_path)
    try:
        row = connection.execute(
            "SELECT version, change_type FROM db_versions ORDER BY version DESC LIMIT 1"
        ).fetchone()
        assert row["version"] == 1
        assert row["change_type"] == "RULES_UPDATED"
    finally:
        connection.close()


def test_create_app_wires_per_request_device_verifier_and_embedding_setting(tmp_path):
    from types import SimpleNamespace

    # A model injected into the app is recorded for sync planning.
    config = tmp_path / "config"
    config.mkdir()
    (config / "config.yaml").write_text(
        "server:\n  cookie_secure: false\npaths:\n  data_root: var/\n",
        encoding="utf-8",
    )
    app = create_app(
        config_dir=config,
        database_path=tmp_path / "var" / "db" / "server.sqlite3",
        data_root=tmp_path / "var",
        embedder=SimpleNamespace(model_id="multilingual-e5-small"),
        query_pipeline=SimpleNamespace(run=lambda question, scope, resource=None: None),
    )
    try:
        assert app.state.query_service is not None
        assert app.state.query_jobs is not None
        assert app.state.device_token_verifier is not None

        connection = app.state.db_connection()
        try:
            row = connection.execute(
                "SELECT value FROM server_settings WHERE key = 'embedding_model_id'"
            ).fetchone()
            assert row["value"] == "multilingual-e5-small"
        finally:
            connection.close()
    finally:
        app.state.query_jobs.shutdown()
        app.state.settings_connection.close()


def test_server_query_service_uses_catalog_scope_and_resource_none(tmp_path):
    from types import SimpleNamespace

    from ondevice_rag.ragcore.database import connect_database
    from ondevice_rag.ragcore.database_initializer import initialize_database
    from ondevice_rag.ragcore.domain.enums import (
        FinalProcessingMode, OperatingMode, ProcessedBy, QueryStatus,
    )
    from ondevice_rag.ragcore.domain.objects import QueryResult
    from ondevice_rag.server.query.server_query_service import ServerQueryService

    database_path = tmp_path / "var" / "db" / "server.sqlite3"
    schema_path = (
        __import__("pathlib").Path(__file__).resolve().parents[3]
        / "ondevice_rag" / "server" / "storage" / "schema.sql"
    )
    initialize_database(database_path, schema_path)
    observed = {}

    class Pipeline:
        def run(self, question, scope, resource=None, **kwargs):
            observed["question"] = question
            observed["scope"] = scope
            observed["resource"] = resource
            return QueryResult(
                query_id="server-test",
                status=QueryStatus.FAILED,
                processing_mode=FinalProcessingMode.ERROR,
                processed_by=ProcessedBy.SERVER,
                operating_mode=OperatingMode.INTERNAL,
                db_version=scope.db_version,
            )

    def db_connect():
        return connect_database(database_path)

    service = ServerQueryService(Pipeline(), db_connect)
    result = service.answer_for_device(
        SimpleNamespace(device_id="device-1", access_level=2),
        "check the manual",
    )
    assert result.query_id == "server-test"
    assert observed["question"] == "check the manual"
    assert observed["scope"].access_level == 2
    assert observed["resource"] is None


def test_registration_batch_uses_upload_batch_and_filename_failure_code(tmp_path):
    from ondevice_rag.ragcore.database_initializer import initialize_database
    from ondevice_rag.ragcore.database import connect_database
    from ondevice_rag.server.documents.document_registration_service import (
        DocumentRegistrationService, UploadBatchStore,
    )
    from ondevice_rag.server.documents.original_file_store import OriginalFileStore

    database_path = tmp_path / "var" / "db" / "server.sqlite3"
    schema_path = Path(__file__).resolve().parents[3] / "ondevice_rag" / "server" / "storage" / "schema.sql"
    initialize_database(database_path, schema_path)

    def db_connect():
        return connect_database(database_path)

    class Worker:
        def enqueue(self, *args, **kwargs):
            raise AssertionError("invalid filename must not enqueue ingestion")

    batches = UploadBatchStore()
    service = DocumentRegistrationService(
        db_connect=db_connect,
        original_store=OriginalFileStore(tmp_path / "var"),
        ingestion_worker=Worker(),
        batch_store=batches,
    )
    batch_id = service.accept_uploads([("not-a-versioned-name.pdf", b"%PDF")], 1)
    result = service.get_batch(batch_id)

    assert result is not None
    assert result.completed
    assert result.failure_count == 1
    assert result.files[0].status == "FAILED"
    assert result.files[0].reason == "FILENAME_INVALID"


def test_ingestion_failure_reports_pdf_reason_code(tmp_path):
    from ondevice_rag.ragcore.database import connect_database
    from ondevice_rag.ragcore.database_initializer import initialize_database
    from ondevice_rag.ragcore.domain.enums import PdfFailReason
    from ondevice_rag.ragcore.domain.exceptions import PdfExtractionError
    from ondevice_rag.server.documents.ingestion_worker import IngestionWorker
    from ondevice_rag.server.documents.original_file_store import OriginalFileStore
    from ondevice_rag.server.documents.document_registration_service import UploadBatchStore
    from ondevice_rag.server.models import UploadFileProgress

    database_path = tmp_path / "var" / "db" / "server.sqlite3"
    data_root = tmp_path / "var"
    schema_path = Path(__file__).resolve().parents[3] / "ondevice_rag" / "server" / "storage" / "schema.sql"
    initialize_database(database_path, schema_path)

    def db_connect():
        return connect_database(database_path)

    original_store = OriginalFileStore(data_root)
    original_path, file_hash = original_store.save_original(
        "manual_v1.pdf", b"%PDF-1.4 test payload", 1
    )
    connection = db_connect()
    try:
        cursor = connection.execute(
            """INSERT INTO documents(
                   doc_name, version, access_level, equipment, status, chunk_count,
                   original_path, file_hash, uploaded_at
               ) VALUES (?, ?, ?, ?, 'PROCESSING', 0, ?, ?, CURRENT_TIMESTAMP)""",
            ("manual", "1", 1, "공통", str(original_path), file_hash),
        )
        doc_id = int(cursor.lastrowid)
        connection.commit()
    finally:
        connection.close()

    batches = UploadBatchStore()
    batch_id = batches.create([
        UploadFileProgress(file_name="manual_v1.pdf", progress_percent=0.0, status="QUEUED")
    ])

    class Extractor:
        def extract_pages(self, path):
            raise PdfExtractionError(PdfFailReason.ENCRYPTED, "password required")

    class VectorStore:
        def delete_chunks_of_document(self, doc_id, collection=None):
            return 0

    worker = IngestionWorker(
        db_connect=db_connect,
        original_store=original_store,
        vector_store=VectorStore(),
        embedder=object(),
        pdf_extractor=Extractor(),
        batch_store=batches,
    )
    worker.enqueue(doc_id, original_path, batch_id, 0)
    assert worker.process_next()

    result = batches.get(batch_id)
    assert result is not None
    assert result.failure_count == 1
    assert result.files[0].reason == "ENCRYPTED"
    assert not original_path.exists()
    connection = db_connect()
    try:
        assert connection.execute(
            "SELECT 1 FROM documents WHERE doc_id = ?", (doc_id,)
        ).fetchone() is None
    finally:
        connection.close()
