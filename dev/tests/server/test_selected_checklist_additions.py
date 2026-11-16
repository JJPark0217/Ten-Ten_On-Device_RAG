from __future__ import annotations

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
