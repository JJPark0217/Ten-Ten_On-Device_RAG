from __future__ import annotations

from fastapi.testclient import TestClient

from ondevice_rag.server.main import create_app


def _app(tmp_path):
    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "config.yaml").write_text(
        "paths:\n  data_root: var/\nserver:\n  cookie_secure: false\ningest:\n  min_chars_per_page: 20\n",
        encoding="utf-8",
    )
    return create_app(config_dir=cfg, database_path=tmp_path / "var" / "db" / "server.sqlite3",
                     data_root=tmp_path / "var")


def test_setup_login_dashboard_and_logout(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        assert client.post("/admin/api/setup-password", json={"new_password": "Admin1234"}).status_code == 204
        assert client.post("/admin/api/login", json={"password": "Admin1234"}).status_code == 204
        dashboard = client.get("/admin/api/dashboard")
        assert dashboard.status_code == 200
        assert dashboard.json() == {"db_version": 0, "doc_count": 0, "connected_devices": 0}
        assert client.post("/admin/api/logout").status_code == 204
        assert client.get("/admin/api/dashboard").status_code == 401


def test_password_policy_and_authentication_guard(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        weak = client.post("/admin/api/setup-password", json={"new_password": "12345678"})
        assert weak.status_code == 422
        assert client.get("/admin/api/documents").status_code == 401
        assert client.get("/admin/api/devices").status_code == 401
        assert client.get("/admin/upload", follow_redirects=False).status_code == 302


def test_document_list_filters_registered_and_deleting(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        client.post("/admin/api/setup-password", json={"new_password": "Admin1234"})
        client.post("/admin/api/login", json={"password": "Admin1234"})
        conn = app.state.db_connection()
        try:
            conn.executemany(
                """INSERT INTO documents(
                   doc_name, version, access_level, equipment, status, chunk_count,
                   original_path, file_hash, uploaded_at, registered_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""",
                [
                    ("MEP Manual", "1", 2, "MEP", "REGISTERED", 5, "a.pdf", "a"),
                    ("MEP Manual", "2", 3, "MEP", "DELETING", 6, "b.pdf", "b"),
                    ("Draft", "1", 1, "공통", "PROCESSING", 0, "c.pdf", "c"),
                ],
            )
            conn.commit()
        finally:
            conn.close()
        r = client.get("/admin/api/documents", params={"keyword": "MEP", "access_level": 3})
        assert r.status_code == 200
        assert r.json()["total"] == 1
        assert r.json()["items"][0]["status"] == "DELETING"
