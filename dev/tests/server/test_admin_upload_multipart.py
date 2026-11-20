"""POST /admin/api/uploads 의 실제 multipart 본문 파싱 시험 (ISS-148, I-16).

뒷단(document_registration)은 호출 인자를 기록하는 가짜로 바꾸고, 라우트가 multipart의
Form(access_level)·File(files)을 제대로 풀어 넘기는지, 인증·검증 응답이 맞는지 확인한다.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from ondevice_rag.server.main import create_app

UPLOADS = "/admin/api/uploads"


class _FakeRegistration:
    def __init__(self) -> None:
        self.calls: list[tuple[list[tuple[str, bytes]], int]] = []
        self.error: Exception | None = None

    def accept_uploads(self, files, access_level):
        if self.error is not None:
            raise self.error
        self.calls.append((list(files), access_level))
        return "batch-test-1"


def _app(tmp_path, *, configured: bool = True):
    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "config.yaml").write_text(
        "paths:\n  data_root: var/\nserver:\n  cookie_secure: false\ningest:\n  min_chars_per_page: 20\n",
        encoding="utf-8",
    )
    app = create_app(config_dir=cfg, database_path=tmp_path / "var" / "db" / "server.sqlite3",
                     data_root=tmp_path / "var")
    fake = _FakeRegistration()
    app.state.document_registration = fake
    if configured:
        worker = app.state.ingestion_worker
        worker.pdf_extractor = worker.pdf_extractor or object()
        worker.embedder = worker.embedder or object()
        worker.vector_store = worker.vector_store or object()
    return app, fake


def _login(client: TestClient) -> None:
    assert client.post("/admin/api/setup-password", json={"new_password": "Admin1234"}).status_code == 204
    assert client.post("/admin/api/login", json={"password": "Admin1234"}).status_code == 204


def test_multipart_upload_returns_202_and_passes_files_and_level(tmp_path):
    app, fake = _app(tmp_path)
    with TestClient(app) as client:
        _login(client)
        response = client.post(
            UPLOADS,
            data={"access_level": "2"},
            files=[
                ("files", ("PUMP-01_정비지침_v1.0.pdf", b"%PDF-1.4 first", "application/pdf")),
                ("files", ("MOTOR-01_운전매뉴얼_v1.0.pdf", b"%PDF-1.4 second", "application/pdf")),
            ],
        )
    assert response.status_code == 202
    assert response.json() == {"batch_id": "batch-test-1"}
    assert fake.calls == [
        ([("PUMP-01_정비지침_v1.0.pdf", b"%PDF-1.4 first"),
          ("MOTOR-01_운전매뉴얼_v1.0.pdf", b"%PDF-1.4 second")], 2),
    ]


def test_multipart_upload_missing_files_is_422(tmp_path):
    app, fake = _app(tmp_path)
    with TestClient(app) as client:
        _login(client)
        response = client.post(UPLOADS, data={"access_level": "1"})
    assert response.status_code == 422
    assert fake.calls == []


def test_multipart_upload_missing_access_level_is_422(tmp_path):
    app, fake = _app(tmp_path)
    with TestClient(app) as client:
        _login(client)
        response = client.post(UPLOADS, files={"files": ("a_v1.0.pdf", b"%PDF", "application/pdf")})
    assert response.status_code == 422
    assert fake.calls == []


def test_multipart_upload_non_numeric_access_level_is_422(tmp_path):
    app, fake = _app(tmp_path)
    with TestClient(app) as client:
        _login(client)
        response = client.post(
            UPLOADS, data={"access_level": "abc"},
            files={"files": ("a_v1.0.pdf", b"%PDF", "application/pdf")},
        )
    assert response.status_code == 422
    assert fake.calls == []


@pytest.mark.parametrize("level", ["0", "4", "-1"])
def test_multipart_upload_out_of_range_access_level_is_422_invalid_input(tmp_path, level):
    app, fake = _app(tmp_path)
    with TestClient(app) as client:
        _login(client)
        response = client.post(
            UPLOADS, data={"access_level": level},
            files={"files": ("a_v1.0.pdf", b"%PDF", "application/pdf")},
        )
    assert response.status_code == 422
    assert response.json()["code"] == "INVALID_INPUT"
    assert fake.calls == []


def test_multipart_upload_backend_value_error_is_422_invalid_input(tmp_path):
    app, fake = _app(tmp_path)
    fake.error = ValueError("잘못된 파일 이름")
    with TestClient(app) as client:
        _login(client)
        response = client.post(
            UPLOADS, data={"access_level": "1"},
            files={"files": ("a_v1.0.pdf", b"%PDF", "application/pdf")},
        )
    assert response.status_code == 422
    assert response.json()["code"] == "INVALID_INPUT"
    assert "잘못된 파일 이름" in response.json()["message"]


def test_multipart_upload_without_session_is_401(tmp_path):
    app, fake = _app(tmp_path)
    with TestClient(app) as client:
        response = client.post(
            UPLOADS, data={"access_level": "1"},
            files={"files": ("a_v1.0.pdf", b"%PDF", "application/pdf")},
        )
    assert response.status_code == 401
    assert response.json()["code"] == "SESSION_EXPIRED"
    assert fake.calls == []


@pytest.mark.parametrize("missing", ["pdf_extractor", "embedder", "vector_store"])
def test_multipart_upload_with_any_worker_component_missing_is_503(tmp_path, missing):
    app, fake = _app(tmp_path)
    setattr(app.state.ingestion_worker, missing, None)
    with TestClient(app) as client:
        _login(client)
        response = client.post(
            UPLOADS, data={"access_level": "1"},
            files={"files": ("a_v1.0.pdf", b"%PDF", "application/pdf")},
        )
    assert response.status_code == 503
    assert fake.calls == []
