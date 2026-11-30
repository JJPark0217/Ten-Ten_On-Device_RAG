from __future__ import annotations

import json
import logging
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
from ondevice_rag.server.devices.device_token_verifier import PerRequestDeviceTokenVerifier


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

        reset = client.post(
            f"/admin/api/devices/{DEVICE_ID}/reset-credential",
            json={"admin_password": ADMIN_PASSWORD},
        )
        assert reset.status_code == 204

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


def test_fastapi_validation_errors_use_shared_error_response(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        response = client.post("/admin/api/login", json={})
    assert response.status_code == 422
    assert response.json() == {
        "code": "INVALID_INPUT",
        "message": "요청 형식이 올바르지 않습니다.",
    }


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
    assert client.posts[-1][0] == "/api/chat"
    assert client.posts[-1][1]["messages"] == [
        {"role": "user", "content": "test question"},
    ]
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

 

def test_create_app_defaults_per_request_device_verifier_and_records_embedding_model(tmp_path):
    config = tmp_path / "config"
    config.mkdir()
    (config / "config.yaml").write_text(
        "paths:\n  data_root: var/\nserver:\n  cookie_secure: false\n",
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
        assert isinstance(app.state.device_token_verifier, PerRequestDeviceTokenVerifier)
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


def test_device_admin_server_error_uses_standard_error_response():
    import json

    from ondevice_rag.ragcore.domain.enums import ErrorCode
    from ondevice_rag.server.api.admin_routes import _device_action_error

    response = _device_action_error(RuntimeError("database failure"))
    assert response.status_code == 500
    body = json.loads(response.body)
    assert body["code"] == ErrorCode.INTERNAL_ERROR.value
    assert body["message"] == "단말기 정보를 변경하지 못했습니다."


def test_data_layout_creates_all_runtime_directories_with_private_posix_modes(tmp_path):
    import os
    import stat

    from ondevice_rag.server.storage.data_layout import DATA_DIRECTORIES, ensure_data_layout

    root = tmp_path / "runtime"
    created = ensure_data_layout(root)

    assert all((root / relative).is_dir() for relative in DATA_DIRECTORIES)
    if os.name == "posix":
        assert stat.S_IMODE(root.stat().st_mode) & 0o077 == 0
        assert all(stat.S_IMODE(path.stat().st_mode) & 0o077 == 0 for path in created)


def test_registration_batch_reports_invalid_filename_code(tmp_path):
    from pathlib import Path

    from ondevice_rag.ragcore.database_initializer import initialize_database
    from ondevice_rag.ragcore.database import connect_database
    from ondevice_rag.server.documents.document_registration_service import (
        DocumentRegistrationService,
        UploadBatchStore,
    )
    from ondevice_rag.server.documents.original_file_store import OriginalFileStore

    database_path = tmp_path / "var" / "db" / "server.sqlite3"
    schema_path = Path(__file__).resolve().parents[3] / "ondevice_rag" / "server" / "storage" / "schema.sql"
    initialize_database(database_path, schema_path)

    def db_connect():
        return connect_database(database_path)

    class Worker:
        def enqueue(self, *args, **kwargs):
            raise AssertionError("invalid filename must not be queued")

    service = DocumentRegistrationService(
        db_connect=db_connect,
        original_store=OriginalFileStore(tmp_path / "var"),
        ingestion_worker=Worker(),
        batch_store=UploadBatchStore(),
    )
    batch_id = service.accept_uploads([("not-a-versioned-name.pdf", b"%PDF")], 1)
    batch = service.get_batch(batch_id)
    assert batch is not None
    assert batch.completed
    assert batch.failure_count == 1
    assert batch.files[0].status == "FAILED"
    assert batch.files[0].reason == "FILENAME_INVALID"


def test_ingestion_failure_codes_use_typed_reason_values():
    from ondevice_rag.server.documents.ingestion_worker import (
        IngestionFailure,
        IngestionFailureReason,
        _failure_details,
    )

    error = IngestionFailure(IngestionFailureReason.NO_TEXT, "no extractable text")
    assert _failure_details(error) == ("NO_TEXT", "텍스트를 추출할 수 없습니다.")
    assert _failure_details(ValueError("NO_TEXT in unrelated diagnostic text")) == (
        "INDEXING_ERROR",
        "문서 등록 중 오류가 발생했습니다.",
    )


def test_equipment_resolver_prefers_filename_then_uses_body_as_fallback():
    from ondevice_rag.server.run import _equipment_resolver

    resolve = _equipment_resolver({
        "MEP-803A": {"aliases": ["803A"]},
        "PUMP-01": {"aliases": []},
    })
    # The resolver receives doc_name: the upload name without the required _v<version>.pdf suffix
    # (ingestion_worker.py), so the inputs below are doc_name values, not upload filenames.
    # Filename matching: underscores and spaces separate metadata/equipment entries.
    assert resolve("MEP-803A_maintenance", ["PUMP-01 occurs in the body"]) == "MEP-803A"
    assert resolve("maintenance_MEP-803A", ["PUMP-01 occurs in the body"]) == "MEP-803A"
    assert resolve("803A-정비", ["PUMP-01 occurs in the body"]) == "MEP-803A"
    assert resolve("정비-MEP-803A", ["PUMP-01 occurs in the body"]) == "MEP-803A"
    assert resolve("정비-803A", ["PUMP-01 occurs in the body"]) == "MEP-803A"
    assert resolve("MEP-803A-정비", ["PUMP-01 occurs in the body"]) == "MEP-803A"
    assert resolve("MEP-803A_1호기", ["PUMP-01 occurs in the body"]) == "MEP-803A"
    assert resolve("MEP-803A_PUMP-01", ["unrelated body"]) == "공통"

    # Do not parse ASCII-hyphenated version/number/multiple-equipment suffixes:
    # use "_" or whitespace so those separators cannot be confused with model codes.
    assert resolve("MEP-803A-v1", ["unrelated body"]) == "공통"
    assert resolve("MEP-803A-1호기", ["unrelated body"]) == "공통"
    assert resolve("MEP-803A-PUMP-01", ["unrelated body"]) == "공통"
    assert resolve("X-803A", ["unrelated body"]) == "공통"

    # In filenames, "_" is a delimiter, so the short equipment alias is recognized.
    assert resolve("SN_803A", ["unrelated text"]) == "MEP-803A"

    # ASCII-alphanumeric prefixes joined with "-" are not filename boundaries.
    # Use "_" when a prefix must be included in the document name.
    assert resolve("maintenance-MEP-803A", ["PUMP-01 occurs in the body"]) == "PUMP-01"
    assert resolve("2026-11-17-MEP-803A", ["PUMP-01 occurs in the body"]) == "PUMP-01"
    assert resolve("maintenance_MEP-803A", ["PUMP-01 occurs in the body"]) == "MEP-803A"
    assert resolve("2026-11-17_MEP-803A", ["PUMP-01 occurs in the body"]) == "MEP-803A"

    # PDF body matching keeps stricter boundaries to avoid matches inside identifiers.
    assert resolve("maintenance", ["SN_803A"]) == "공통"
    assert resolve("maintenance", ["TAG_PUMP-01"]) == "공통"
    assert resolve("maintenance", ["803A-정비 PUMP-01 점검"]) == "PUMP-01"
    assert resolve("maintenance", [{"text": "PUMP-01 service procedure"}]) == "PUMP-01"
    assert resolve("803A-REV", ["PUMP-01 service procedure"]) == "PUMP-01"


def test_equipment_resolver_ignores_case_in_filename_and_body():
    from ondevice_rag.server.run import _equipment_resolver

    resolve = _equipment_resolver({
        "MEP-803A": {"aliases": ["803A"]},
        "PUMP-01": {"aliases": []},
    })
    # Filename: a lower-case code or alias still wins over the body equipment.
    assert resolve("mep-803a_maintenance", ["PUMP-01 occurs in the body"]) == "MEP-803A"
    assert resolve("정비-803a", ["PUMP-01 occurs in the body"]) == "MEP-803A"
    # Body fallback: a lower-case code in the body is still found.
    assert resolve("maintenance", ["pump-01 service procedure"]) == "PUMP-01"


def test_ollama_readiness_retries_without_failing_the_api_startup(monkeypatch):
    from ondevice_rag.server import run as server_run

    class FlakyEngine:
        model_id = "qwen2.5:7b"

        def __init__(self):
            self.calls = 0

        def ensure_ready(self):
            self.calls += 1
            if self.calls < 3:
                raise ConnectionError("Ollama is starting")

    engine = FlakyEngine()
    monkeypatch.setattr(server_run.time, "sleep", lambda _seconds: None)
    assert server_run._ensure_ollama_ready(engine, attempts=3, retry_delay_s=0.01)
    assert engine.calls == 3


def test_https_port_validation_rejects_privileged_ports():
    from ondevice_rag.server.run import _validated_https_port

    assert _validated_https_port("8443") == 8443
    with pytest.raises(ValueError):
        _validated_https_port(443)
    with pytest.raises(ValueError):
        _validated_https_port("not-a-port")


# ---------------------------------------------------------------- 서버 시작: 사후 검증 판정기 생성(run.build_runtime_app)

class _FakeEngine:
    instances: list = []

    def __init__(self, **kwargs):
        self.model_id = kwargs.get("model_id")
        self.kwargs = kwargs
        self.closed = False
        _FakeEngine.instances.append(self)

    def close(self):
        self.closed = True


def _wire_runtime(monkeypatch, tmp_path, *, agreement, answer_check):
    """build_runtime_app을 모델·DB 없이 돌리도록 바깥 의존을 가짜로 바꾼다. create_app 인자를 모아 돌려준다."""
    from ondevice_rag.server import run as server_run

    embedding_dir = tmp_path / "embedding"
    embedding_dir.mkdir()
    config = {
        "paths": {"data_root": str(tmp_path / "var")},
        "models": {"embedding_path": str(embedding_dir), "server_llm": "primary"},
        "agreement": agreement,
        "answer_check": {"server": answer_check},
        "ensemble": {"primary": "primary", "models": ["primary", "second"]},
    }
    created: dict = {}
    _FakeEngine.instances = []
    stub = lambda *a, **k: None  # noqa: E731
    monkeypatch.setattr(server_run, "load_config", lambda config_dir=None: config)
    monkeypatch.setattr(server_run, "ensure_data_layout", stub)
    monkeypatch.setattr(server_run, "initialize_database", stub)
    monkeypatch.setattr(server_run, "_latest_rule_source", lambda root: "rules")
    monkeypatch.setattr(server_run, "load_rules", lambda source: {})
    monkeypatch.setattr(server_run, "RuleBundleService", lambda *a, **k: type("S", (), {"publish": stub})())
    monkeypatch.setattr(server_run, "SentenceTransformerEmbedder", lambda **k: type("E", (), {"dimension": 3})())
    monkeypatch.setattr(server_run, "_load_tokenizer", lambda root, cfg: None)
    monkeypatch.setattr(server_run, "ChromaVectorStore", lambda *a, **k: object())
    monkeypatch.setattr(server_run, "PyMuPdfTextExtractor", lambda: object())
    monkeypatch.setattr(server_run, "OllamaEngine", _FakeEngine)
    monkeypatch.setattr(server_run, "_ensure_ollama_ready", lambda *a, **k: True)
    monkeypatch.setattr(server_run, "SklearnRiskClassifier", lambda *a, **k: object())
    monkeypatch.setattr(server_run, "QueryPipeline", lambda **k: object())
    monkeypatch.setattr(server_run, "PerRequestDeviceTokenVerifier", lambda factory: object())
    monkeypatch.setattr(server_run, "_equipment_resolver", lambda equipment: None)
    monkeypatch.setattr(server_run, "create_app",
                        lambda **k: created.update(k) or type("A", (), {"state": type("T", (), {})()})())
    return server_run, created


def test_runtime_bad_agreement_with_checker_none_starts_without_judge(monkeypatch, tmp_path, caplog):
    """answer_check.server=NONE이면 agreement 설정이 틀려도 서버는 시작하고 사후 검증 판정기만 없다(워커 없이 시작)."""
    server_run, created = _wire_runtime(monkeypatch, tmp_path, agreement={"semantic_min": 2.0}, answer_check="NONE")
    with caplog.at_level(logging.ERROR, logger="ondevice_rag.server.run"):
        server_run.build_runtime_app()
    assert created["post_verification_judge"] is None
    assert "agreement" in caplog.text
    assert not any(e.closed for e in _FakeEngine.instances)       # 정상 시작이라 엔진은 열려 있다


def test_runtime_bad_agreement_with_ensemble_fails_and_closes_primary(monkeypatch, tmp_path):
    """앙상블은 판정기를 쓰므로 agreement 설정 오류는 그대로 올라오고, 이미 만든 primary 엔진은 닫는다."""
    server_run, created = _wire_runtime(monkeypatch, tmp_path, agreement={"semantic_min": 2.0}, answer_check="ENSEMBLE")
    with pytest.raises(ValueError):
        server_run.build_runtime_app()
    assert created == {}
    assert _FakeEngine.instances and all(e.closed for e in _FakeEngine.instances)


def test_runtime_good_agreement_passes_judge_to_create_app(monkeypatch, tmp_path):
    server_run, created = _wire_runtime(monkeypatch, tmp_path, agreement={"semantic_min": 0.9}, answer_check="NONE")
    server_run.build_runtime_app()
    judge = created["post_verification_judge"]
    assert judge is not None and judge.semantic_min == 0.9
    assert judge.embedder is None            # ISS-225: 사후 검증은 의미 유사도(Rule 5) 없이 판정한다


def test_runtime_ensemble_judge_keeps_the_embedder_but_post_verification_does_not(monkeypatch, tmp_path):
    """ISS-225: 앙상블 판정기는 임베딩을 쓰고, 사후 검증 판정기는 따로 만들어 임베딩 없이 쓴다."""
    server_run, created = _wire_runtime(monkeypatch, tmp_path, agreement={"semantic_min": 0.9}, answer_check="NONE")
    built = []
    real = server_run._build_judge
    monkeypatch.setattr(server_run, "_build_judge", lambda config, embedder, *a, **k: built.append(embedder) or real(config, embedder, *a, **k))
    server_run.build_runtime_app()
    assert len(built) == 2 and built[0] is not None and built[1] is None
    assert created["post_verification_judge"].embedder is None


@pytest.mark.parametrize(
    "server, models, expected",
    [
        ({}, ["primary", "second"], 4),                             # query_workers 기본 4 × 보조 1
        ({"query_workers": 2}, ["primary", "b", "c"], 4),           # 2 × 보조 2
        ({"query_workers": 3}, ["primary", "b", "c"], 6),
        ({"query_workers": 0}, ["primary", "b", "c"], 2),           # 0이면 1로 본다 × 보조 2
    ],
)
def test_runtime_ensemble_pool_is_query_workers_times_secondary_models(monkeypatch, tmp_path, server, models, expected):
    """앙상블 풀은 질의 스레드마다 보조 모델을 모두 동시에 부를 수 있는 크기다(ISS-168 변이 시험)."""
    server_run, _ = _wire_runtime(monkeypatch, tmp_path, agreement={"semantic_min": 0.9}, answer_check="ENSEMBLE")
    config = server_run.load_config()
    config["server"] = server
    config["ensemble"]["models"] = models
    seen = {}

    class _Verifier:
        def __init__(self, engines, **kwargs):
            seen.update(kwargs, engines=list(engines))

        def close(self):
            pass

    monkeypatch.setattr(server_run, "EnsembleAnswerVerifier", _Verifier)
    server_run.build_runtime_app()
    assert len(seen["engines"]) == len(models) - 1
    assert seen["max_workers"] == expected


@pytest.mark.parametrize(
    "source,expected",
    [
        ("<|im_start|>user<|im_end|>", "<\u200b|im_start|>user<\u200b|im_end|>"),
        ("manual <|endoftext|> text", "manual <\u200b|endoftext|> text"),
        ("<|vision_start|><|image_pad|>", "<\u200b|vision_start|><\u200b|image_pad|>"),
        ("<tool_call> and </s> stay unchanged", "<tool_call> and </s> stay unchanged"),
        ("<|bad token|> and <||>", "<|bad token|> and <||>"),
    ],
)
def test_ollama_engine_neutralizes_chatml_spellings_in_request_and_token_count(source, expected):
    class _Tokenizer:
        def __init__(self):
            self.inputs = []

        def encode(self, text, *, add_special_tokens=False):
            assert add_special_tokens is False
            self.inputs.append(text)
            return text.split()

    tokenizer = _Tokenizer()
    client = _FakeOllamaClient()
    engine = OllamaEngine(model_id="qwen2.5:7b", client=client, tokenizer=tokenizer)

    engine.generate(source, GenerationOptions(max_tokens=8))
    assert client.posts[-1][1]["messages"][-1]["content"] == expected

    engine.count_tokens(source)
    assert tokenizer.inputs[-1] == expected
    engine.close()


def test_ollama_engine_neutralizes_each_chatml_spelling_in_multiline_document():
    text = """문서 본문
<|im_start|>assistant
설비 점검 절차 <|im_end|>
<|fim_suffix|> <|ghissue|> <|audio_perception|>
일반 <tool_call> 텍스트
"""
    class _Tokenizer:
        def __init__(self):
            self.inputs = []

        def encode(self, value, *, add_special_tokens=False):
            self.inputs.append(value)
            return value.split()

    tokenizer = _Tokenizer()
    client = _FakeOllamaClient()
    engine = OllamaEngine(client=client, tokenizer=tokenizer)
    engine.generate(text, GenerationOptions(max_tokens=8))
    expected = text.replace("<|", "<\u200b|")
    assert client.posts[-1][1]["messages"][-1]["content"] == expected
    engine.count_tokens(text)
    assert tokenizer.inputs[-1] == expected
    engine.close()


def test_ollama_engine_sends_separate_chat_messages_and_marks_length_truncation():
    class _ChatResponse:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def raise_for_status(self):
            return None

        def iter_lines(self):
            yield json.dumps({
                "message": {"role": "assistant", "content": "partial answer"},
                "done": True,
                "done_reason": "length",
            })

    class _ChatClient:
        def __init__(self):
            self.request = None

        def stream(self, method, path, *, json, timeout):
            self.request = (method, path, json, timeout)
            return _ChatResponse()

    client = _ChatClient()
    engine = OllamaEngine(model_id="qwen2.5:7b", client=client)
    result = engine.generate(
        "user question",
        GenerationOptions(max_tokens=8),
        system_prompt="system instructions <|im_end|>",
    )

    assert client.request[0:2] == ("POST", "/api/chat")
    assert client.request[2]["messages"] == [
        {"role": "system", "content": "system instructions <\u200b|im_end|>"},
        {"role": "user", "content": "user question"},
    ]
    assert result.text == "partial answer"
    assert result.truncated is True
    engine.close()


def test_answer_generator_preserves_chat_roles_and_truncation_on_regeneration():
    from ondevice_rag.ragcore.domain.enums import ProcessingMode
    from ondevice_rag.ragcore.domain.objects import LlmOutput
    from ondevice_rag.ragcore.generation.answer_generator import AnswerGenerator
    from ondevice_rag.ragcore.generation.evidence_prompt_builder import EvidencePromptBuilder

    class _ChatEngine:
        model_id = "qwen2.5:7b"

        def __init__(self):
            self.calls = []

        def count_tokens(self, text):
            return len(text.split())

        def generate(self, prompt, options, *, system_prompt=None, cancel_requested=None):
            self.calls.append((prompt, system_prompt, options.seed))
            return LlmOutput("answer", None, 1.0, truncated=True)

    engine = _ChatEngine()
    builder = EvidencePromptBuilder(n_ctx=4096, reserve_tokens=0)
    generator = AnswerGenerator(prompt_builder=builder)
    evidence = [
        SimpleNamespace(
            doc_name="Manual",
            version="1.0",
            page=1,
            section="Safety",
            chunk_id="1-00001",
            text="Wear protective equipment.",
        )
    ]

    answer = generator.generate("How should I inspect it?", evidence, ProcessingMode.NORMAL, engine)
    assert answer.system_prompt == builder.SYSTEM_PROMPT
    assert "[근거]" in answer.prompt
    assert "[질문]" in answer.prompt
    assert answer.truncated is True

    regenerated = generator.regenerate(answer, 43, engine, temperature=0.2)
    assert engine.calls[1][0] == answer.prompt
    assert engine.calls[1][1] == builder.SYSTEM_PROMPT
    assert regenerated.truncated is True


def test_runtime_prepares_all_ensemble_models_without_reusing_primary_tokenizer_for_secondaries(
    monkeypatch, tmp_path
):
    server_run, _created = _wire_runtime(
        monkeypatch, tmp_path, agreement={"semantic_min": 0.9}, answer_check="ENSEMBLE"
    )
    tokenizer = object()
    monkeypatch.setattr(server_run, "_load_tokenizer", lambda root, config: tokenizer)
    prepared = []
    monkeypatch.setattr(
        server_run,
        "_ensure_ollama_ready",
        lambda engine, **kwargs: prepared.append(engine) or True,
    )

    server_run.build_runtime_app()

    assert len(_FakeEngine.instances) == 2
    assert _FakeEngine.instances[0].kwargs["tokenizer"] is tokenizer
    assert _FakeEngine.instances[1].kwargs.get("tokenizer") is None
    assert prepared == _FakeEngine.instances
