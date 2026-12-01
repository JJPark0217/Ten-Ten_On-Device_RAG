"""admin.auth_enabled: false 시험(교수님 피드백: 캡스톤이므로 로그인 기능 제거).

끄면 관리 화면·관리 API를 로그인 없이 쓰고, 단말기 작업(승인·권한 변경·중지·토큰 재설정)도 관리자 암호를 묻지 않는다.
로그인·암호 설정·암호 변경 API는 404, 그 화면은 /admin으로 보낸다. 켜진 경우(기본값)는 기존 시험들이 본다.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from ondevice_rag.ragcore.domain import api_paths
from ondevice_rag.server.devices.device_registry_service import AdminPasswordMismatch, DeviceRegistryService
from ondevice_rag.server.main import create_app
from ondevice_rag.server.storage.device_repository import DeviceRepository

DEVICE_ID = "123e4567-e89b-42d3-a456-426614174000"
REG_SECRET = "a" * 64
BASE_CONFIG = "paths:\n  data_root: var/\nserver:\n  cookie_secure: false\ningest:\n  min_chars_per_page: 20\n"


def _make_app(tmp_path, admin_section: str = "admin:\n  auth_enabled: false\n"):
    config = tmp_path / "config"
    config.mkdir()
    (config / "config.yaml").write_text(BASE_CONFIG + admin_section, encoding="utf-8")
    return create_app(
        config_dir=config,
        database_path=tmp_path / "var" / "db" / "server.sqlite3",
        data_root=tmp_path / "var",
    )


@pytest.fixture
def client(tmp_path):
    app = _make_app(tmp_path)
    with TestClient(app) as test_client:
        yield test_client


def _status(app) -> tuple[str, int | None]:
    conn = app.state.db_connection()
    try:
        row = conn.execute("SELECT status, access_level FROM devices WHERE device_id = ?", (DEVICE_ID,)).fetchone()
        return row[0], row[1]
    finally:
        conn.close()


def _request_registration(app) -> None:
    conn = app.state.db_connection()
    try:
        DeviceRegistryService(conn).request_registration(DEVICE_ID, "단말", REG_SECRET)
    finally:
        conn.close()


def test_default_keeps_login_enabled(tmp_path):
    app = _make_app(tmp_path, admin_section="")
    assert app.state.admin_auth_enabled is True
    with TestClient(app) as test_client:
        assert test_client.get(api_paths.ADMIN_DASHBOARD).status_code == 401


def test_non_bool_value_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="auth_enabled"):
        _make_app(tmp_path, admin_section="admin:\n  auth_enabled: \"no\"\n")


def test_repository_config_turns_login_off():
    """저장소 config/config.yaml이 실제로 로그인을 끈다(교수님 피드백 반영 상태 고정)."""
    from ondevice_rag.ragcore.config import load_config
    from ondevice_rag.server.main import _admin_auth_enabled

    assert _admin_auth_enabled(load_config()) is False


def test_admin_api_and_pages_work_without_login(client):
    assert client.get(api_paths.ADMIN_DASHBOARD).status_code == 200
    assert client.get(api_paths.ADMIN_DOCUMENTS).status_code == 200
    assert client.get("/admin/api/devices").status_code == 200
    for path in ("/admin", "/admin/upload", "/admin/documents", "/admin/devices", "/admin/post-verifications"):
        response = client.get(path, follow_redirects=False)
        assert response.status_code == 200, path
        assert "로그아웃" not in response.text
        assert "/admin/password" not in response.text
    assert "admin_session" not in client.cookies


@pytest.mark.parametrize("path", ["/admin/login", "/admin/setup", "/admin/password"])
def test_login_pages_redirect_to_main(client, path):
    response = client.get(path, follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"] == "/admin"


@pytest.mark.parametrize(
    ("path", "body"),
    [
        (api_paths.ADMIN_SETUP_PASSWORD, {"new_password": "Admin1234"}),
        (api_paths.ADMIN_LOGIN, {"password": "Admin1234"}),
        (api_paths.ADMIN_PASSWORD,
         {"current_password": "Admin1234", "new_password": "Admin5678", "confirm_password": "Admin5678"}),
    ],
)
def test_login_apis_are_off(client, path, body):
    response = client.post(path, json=body)
    assert response.status_code == 404
    assert response.json()["code"] == "NOT_FOUND"


def test_devices_page_skips_password_dialog(client):
    text = client.get("/admin/devices").text
    assert "const ADMIN_AUTH_ENABLED=false;" in text
    assert 'if(!ADMIN_AUTH_ENABLED)return Promise.resolve("");' in text    # 암호 창을 띄우지 않고 빈 암호로 보낸다


def test_device_actions_without_admin_password(client):
    app = client.app
    _request_registration(app)
    base = f"/admin/api/devices/{DEVICE_ID}"
    assert client.post(f"{base}/approve", json={"device_name": "단말", "access_level": 2}).status_code == 204
    assert _status(app) == ("ACTIVE", 2)
    assert client.post(f"{base}/access-level", json={"access_level": 3}).status_code == 204
    assert _status(app) == ("ACTIVE", 3)
    assert client.post(f"{base}/reset-credential", json={}).status_code == 204
    assert client.post(f"{base}/suspend", json={}).status_code == 204
    assert _status(app)[0] == "SUSPENDED"


def test_service_still_checks_password_by_default(tmp_path):
    """require_admin_password 기본값(True)은 그대로 암호를 확인한다."""
    app = _make_app(tmp_path, admin_section="")
    _request_registration(app)
    conn = app.state.db_connection()
    try:
        DeviceRepository(conn).approve(DEVICE_ID, "단말", 2)
        conn.commit()

        class _Reject:
            def verify_password(self, password: str) -> bool:
                return False

        with pytest.raises(AdminPasswordMismatch):
            DeviceRegistryService(conn, admin_verifier=_Reject()).suspend(DEVICE_ID, "wrong")
        with pytest.raises(ValueError, match="admin_password"):
            DeviceRegistryService(conn, admin_verifier=_Reject()).suspend(DEVICE_ID, "")
    finally:
        conn.close()


def test_service_without_password_still_rejects_open_transaction(tmp_path):
    """require_admin_password=False여도 열린 트랜잭션이 있는 연결로는 부를 수 없다(암호 확인만 건너뛴다)."""
    app = _make_app(tmp_path)
    _request_registration(app)
    conn = app.state.db_connection()
    try:
        DeviceRepository(conn).approve(DEVICE_ID, "단말", 2)
        conn.commit()
        conn.execute("BEGIN")
        assert conn.in_transaction
        with pytest.raises(RuntimeError, match="트랜잭션"):
            DeviceRegistryService(conn, require_admin_password=False).suspend(DEVICE_ID, "")
        conn.rollback()
        DeviceRegistryService(conn, require_admin_password=False).suspend(DEVICE_ID, "")
        assert _status(app)[0] == "SUSPENDED"
    finally:
        conn.close()
