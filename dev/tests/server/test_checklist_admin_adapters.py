from __future__ import annotations

import json
import sys
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from ondevice_rag.ragcore.domain.enums import PdfFailReason
from ondevice_rag.ragcore.domain.exceptions import PdfExtractionError
from ondevice_rag.ragcore.domain.objects import GenerationOptions
from ondevice_rag.ragcore.adapters.ollama_engine import OllamaEngine
from ondevice_rag.ragcore.adapters.pymupdf_text_extractor import PyMuPdfTextExtractor
from ondevice_rag.server.documents.document_registration_service import DocumentRegistrationService
from ondevice_rag.server.devices.device_registry_service import DeviceRegistryService
from ondevice_rag.server.main import create_app, _initialize_embedding_model_setting


DEVICE_ID = "123e4567-e89b-42d3-a456-426614174000"
REG_SECRET = "a" * 64
ADMIN_PASSWORD = "Admin1234"


def _app(tmp_path):
    config = tmp_path / "config"
    config.mkdir()
    (config / "config.yaml").write_text(
        "paths:\n  data_root: var/\nserver:\n  cookie_secure: false\ningest:\n  min_chars_per_page: 20\n",
        encoding="utf-8",
    )
    return create_app(
        config_dir=config,
        database_path=tmp_path / "var" / "db" / "server.sqlite3",
        data_root=tmp_path / "var",
    )


def test_embedding_model_setting_is_written_once_and_preserved_on_mismatch(caplog):
    class _Settings:
        def __init__(self, value=None):
            self.values = {} if value is None else {"embedding_model_id": value}

        def get(self, key):
            return self.values.get(key)

        def set(self, key, value):
            self.values[key] = value

    settings = _Settings()
    _initialize_embedding_model_setting(settings, "embedding-v1")
    assert settings.get("embedding_model_id") == "embedding-v1"

    _initialize_embedding_model_setting(settings, "embedding-v2")
    assert settings.get("embedding_model_id") == "embedding-v1"
    assert "기존 값을 유지합니다" in caplog.text


def test_admin_device_approve_change_level_and_suspend_routes(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        assert client.post(
            "/admin/api/setup-password", json={"new_password": ADMIN_PASSWORD}
        ).status_code == 204
        assert client.post(
            "/admin/api/login", json={"password": ADMIN_PASSWORD}
        ).status_code == 204

        connection = app.state.db_connection()
        try:
            DeviceRegistryService(connection).request_registration(
                DEVICE_ID, "Test device", REG_SECRET
            )
        finally:
            connection.close()

        approved = client.post(
            f"/admin/api/devices/{DEVICE_ID}/approve",
            json={
                "device_name": "Test device",
                "access_level": 1,
                "admin_password": ADMIN_PASSWORD,
            },
        )
        assert approved.status_code == 204

        changed = client.post(
            f"/admin/api/devices/{DEVICE_ID}/access-level",
            json={"access_level": 2, "admin_password": ADMIN_PASSWORD},
        )
        assert changed.status_code == 204

        suspended = client.post(
            f"/admin/api/devices/{DEVICE_ID}/suspend",
            json={"admin_password": ADMIN_PASSWORD},
        )
        assert suspended.status_code == 204

        connection = app.state.db_connection()
        try:
            row = connection.execute(
                "SELECT status, access_level FROM devices WHERE device_id = ?",
                (DEVICE_ID,),
            ).fetchone()
            assert row["status"] == "SUSPENDED"
            assert row["access_level"] == 2
        finally:
            connection.close()


def test_admin_device_mutations_require_admin_session(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        response = client.post(
            f"/admin/api/devices/{DEVICE_ID}/approve",
            json={
                "device_name": "Test device",
                "access_level": 1,
                "admin_password": ADMIN_PASSWORD,
            },
        )
        assert response.status_code == 401
        assert response.json()["code"] == "SESSION_EXPIRED"


def test_document_registration_parse_doc_key_returns_named_fields():
    doc_key = DocumentRegistrationService.parse_doc_key("Manual_v1.2.pdf")
    assert doc_key.doc_name == "Manual"
    assert doc_key.version == "1.2"
    with pytest.raises(ValueError):
        DocumentRegistrationService.parse_doc_key("Manual.pdf")


class _FakeResponse:
    def __init__(self, body):
        self._body = body

    def raise_for_status(self):
        return None

    def json(self):
        return self._body


class _FakeStreamResponse:
    def __init__(self, chunks):
        self.chunks = chunks

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def raise_for_status(self):
        return None

    def iter_lines(self):
        for chunk in self.chunks:
            yield json.dumps(chunk)


class _FakeOllamaClient:
    def __init__(self):
        self.posts = []

    def get(self, path):
        assert path == "/api/tags"
        return _FakeResponse({"models": [{"name": "qwen2.5:7b"}]})

    def stream(self, method, path, *, json, timeout):
        assert method == "POST"
        self.posts.append((path, json, timeout))
        return _FakeStreamResponse([{
            "response": "test answer",
            "done": True,
            "total_duration": 5_000_000,
        }])


def test_ollama_engine_implements_streaming_generation_token_count_and_context():
    class _Tokenizer:
        def encode(self, text, *, add_special_tokens=False):
            assert add_special_tokens is False
            return text.split()

    client = _FakeOllamaClient()
    engine = OllamaEngine(
        model_id="qwen2.5:7b", client=client, tokenizer=_Tokenizer(), num_ctx=4096
    )
    engine.ensure_ready()
    result = engine.generate(
        "test question",
        GenerationOptions(max_tokens=128, temperature=0.0, seed=7),
    )
    assert result.text == "test answer"
    assert result.elapsed_ms == 5.0
    assert engine.count_tokens("one two three") == 3
    assert client.posts[-1][1]["stream"] is True
    assert client.posts[-1][1]["options"] == {
        "num_predict": 128,
        "temperature": 0.0,
        "num_ctx": 4096,
        "seed": 7,
    }
    engine.close()


def test_ollama_engine_stops_mid_stream_when_cancelled():
    from ondevice_rag.ragcore.domain.exceptions import GenerationCancelled

    cancelled = {"value": False}

    class _CancelStreamResponse:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def raise_for_status(self):
            return None

        def iter_lines(self):
            yield json.dumps({"response": "partial"})
            cancelled["value"] = True
            yield json.dumps({"response": "must not be consumed", "done": True})

    class _CancelClient:
        def stream(self, method, path, *, json, timeout):
            return _CancelStreamResponse()

    engine = OllamaEngine(model_id="qwen2.5:7b", client=_CancelClient())
    with pytest.raises(GenerationCancelled):
        engine.generate(
            "test question",
            GenerationOptions(max_tokens=8),
            cancel_requested=lambda: cancelled["value"],
        )
    engine.close()

def test_ollama_engine_stops_before_request_when_cancelled():
    from ondevice_rag.ragcore.domain.exceptions import GenerationCancelled

    client = _FakeOllamaClient()
    engine = OllamaEngine(model_id="qwen2.5:7b", client=client)
    with pytest.raises(GenerationCancelled):
        engine.generate(
            "test question",
            GenerationOptions(max_tokens=8),
            cancel_requested=lambda: True,
        )
    assert client.posts == []
    engine.close()

def test_pymupdf_extractor_returns_page_text_and_font_sizes(monkeypatch, tmp_path):
    class FakePage:
        def get_text(self, kind, *, sort):
            if kind == "text":
                return "A page of manual text."
            return {
                "blocks": [
                    {"lines": [{"spans": [{"size": 10.0}, {"size": 12.5}, {"size": 10.0}]}]}
                ]
            }

    class FakeDocument:
        needs_pass = False
        is_encrypted = False
        page_count = 1

        def load_page(self, index):
            assert index == 0
            return FakePage()

        def close(self):
            self.closed = True

    document = FakeDocument()
    monkeypatch.setitem(sys.modules, "fitz", SimpleNamespace(open=lambda path: document))
    pdf_path = tmp_path / "manual.pdf"
    pdf_path.write_bytes(b"fake")
    pages = PyMuPdfTextExtractor().extract_pages(pdf_path)
    assert len(pages) == 1
    assert pages[0].page_number == 1
    assert pages[0].text == "A page of manual text."
    assert pages[0].font_sizes == (10.0, 12.5)
    assert document.closed


def test_pymupdf_extractor_reports_encrypted_pdf(monkeypatch, tmp_path):
    class EncryptedDocument:
        needs_pass = True
        is_encrypted = True
        page_count = 0

        def close(self):
            self.closed = True

    document = EncryptedDocument()
    monkeypatch.setitem(sys.modules, "fitz", SimpleNamespace(open=lambda path: document))
    pdf_path = tmp_path / "encrypted.pdf"
    pdf_path.write_bytes(b"fake")
    with pytest.raises(PdfExtractionError) as error:
        PyMuPdfTextExtractor().extract_pages(pdf_path)
    assert error.value.reason is PdfFailReason.ENCRYPTED
    assert document.closed
