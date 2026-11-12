from __future__ import annotations

from ondevice_rag.server.auth.admin_auth_service import AdminAuthService
from ondevice_rag.server.auth.admin_session_store import AdminSessionStore
from ondevice_rag.server.storage.server_settings_repository import ServerSettingsRepository
from ondevice_rag.ragcore.database import connect_database
from ondevice_rag.ragcore.database_initializer import initialize_database


def _service(tmp_path):
    path = tmp_path / "server.sqlite3"
    schema = __import__("pathlib").Path(__file__).resolve().parents[3] / "ondevice_rag" / "server" / "storage" / "schema.sql"
    initialize_database(path, schema)
    connection = connect_database(path)
    return connection, AdminAuthService(ServerSettingsRepository(connection))


def test_admin_password_hash_verify_and_policy(tmp_path):
    connection, service = _service(tmp_path)
    try:
        assert not service.is_initialized()
        service.initialize_password("Admin1234")
        assert service.is_initialized()
        assert service.verify_password("Admin1234")
        assert not service.verify_password("Wrong1234")
        assert service._settings.get("admin_password_hash") != "Admin1234"
        assert len(bytes.fromhex(service._settings.get("admin_password_salt"))) == 16
        assert AdminAuthService.is_valid_password("Admin1234")
        assert not AdminAuthService.is_valid_password("12345678")
        assert not AdminAuthService.is_valid_password("abcdefgh")
        connection.commit()
    finally:
        connection.close()


def test_admin_password_cannot_be_initialized_twice(tmp_path):
    import pytest
    connection, service = _service(tmp_path)
    try:
        service.initialize_password("Admin1234")
        with pytest.raises(RuntimeError):
            service.initialize_password("Other1234")
    finally:
        connection.close()


def test_admin_password_change_checks_current_and_confirmation(tmp_path):
    connection, service = _service(tmp_path)
    try:
        service.initialize_password("Admin1234")
        assert not service.change_password("Wrong1234", "Newpass123", "Newpass123").success
        assert not service.change_password("Admin1234", "Newpass123", "Different123").success
        assert service.change_password("Admin1234", "Newpass123", "Newpass123").success
        assert service.verify_password("Newpass123")
        assert not service.verify_password("Admin1234")
    finally:
        connection.close()


def test_admin_session_open_touch_close_and_idle_timeout(monkeypatch):
    import ondevice_rag.server.auth.admin_session_store as module
    now = [100.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: now[0])
    sessions = AdminSessionStore(idle_timeout_seconds=600)
    token = sessions.open_session()
    assert sessions.touch(token)
    now[0] = 701.0
    assert not sessions.touch(token)
    sessions.close(token)
