"""POST /admin/api/devices/{device_id}/reset-credential 라우트 시험(I-45, ISS-017).

실제 create_app(관리자 세션·암호, 요청마다 새 연결)으로 부른다. 서비스 규칙 자체는 test_reset_credential.py가 본다.
"""
from __future__ import annotations

import inspect

import pytest
from fastapi.testclient import TestClient

from ondevice_rag.ragcore.domain import api_paths
from ondevice_rag.server.api.admin_routes import reset_device_credential, router
from ondevice_rag.server.devices.device_registry_service import DeviceRegistryService
from ondevice_rag.server.main import create_app
from ondevice_rag.server.storage.device_repository import DeviceRepository

DEVICE_ID = "123e4567-e89b-42d3-a456-426614174000"
UNKNOWN_ID = "123e4567-e89b-42d3-a456-426614174999"
REG_SECRET = "a" * 64
ADMIN_PASSWORD = "Admin1234"


@pytest.fixture
def env(tmp_path):
    config = tmp_path / "config"
    config.mkdir()
    (config / "config.yaml").write_text(
        "paths:\n  data_root: var/\nserver:\n  cookie_secure: false\ningest:\n  min_chars_per_page: 20\n",
        encoding="utf-8",
    )
    app = create_app(
        config_dir=config,
        database_path=tmp_path / "var" / "db" / "server.sqlite3",
        data_root=tmp_path / "var",
    )
    with TestClient(app) as client:
        assert client.post(api_paths.ADMIN_SETUP_PASSWORD, json={"new_password": ADMIN_PASSWORD}).status_code == 204
        assert client.post(api_paths.ADMIN_LOGIN, json={"password": ADMIN_PASSWORD}).status_code == 204
        yield app, client


def _db(app):
    return app.state.db_connection()


def _register(app, *, approve=True, pickup=True) -> str | None:
    """등록(→ 승인 → 토큰 수령). 수령한 토큰 원문을 돌려준다."""
    conn = _db(app)
    try:
        service = DeviceRegistryService(conn)
        service.request_registration(DEVICE_ID, "단말", REG_SECRET)
        if not approve:
            return None
        DeviceRepository(conn).approve(DEVICE_ID, "단말", 2)
        conn.commit()
        if not pickup:
            return None
        return service.issue_credential(DEVICE_ID, REG_SECRET).device_token
    finally:
        conn.close()


def _row(app):
    conn = _db(app)
    try:
        return conn.execute(
            "SELECT status, device_token_hash, credential_pickup_pending FROM devices WHERE device_id = ?",
            (DEVICE_ID,),
        ).fetchone()
    finally:
        conn.close()


def _reset(client, device_id=DEVICE_ID, password=ADMIN_PASSWORD):
    return client.post(
        api_paths.ADMIN_DEVICE_RESET_CREDENTIAL.format(device_id=device_id),
        json={"admin_password": password},
    )


def _code(response):
    return response.json()["code"]


# ---------------------------------------------------------------- 정상

def test_reset_returns_204_and_puts_device_back_to_pickup(env):
    app, client = env
    _register(app)
    assert _row(app)["device_token_hash"] is not None
    response = _reset(client)
    assert response.status_code == 204 and response.content == b""
    row = _row(app)
    assert row["status"] == "ACTIVE"
    assert row["device_token_hash"] is None and row["credential_pickup_pending"] == 1


def test_reset_roundtrip_old_token_rejected_and_new_token_picked_up_once(env):
    app, client = env
    old = _register(app)
    heartbeat = {"db_version": 0}
    assert client.get(api_paths.DEVICE_HEARTBEAT, params=heartbeat,
                      headers={"Authorization": f"Bearer {old}"}).status_code == 200
    assert _reset(client).status_code == 204
    assert client.get(api_paths.DEVICE_HEARTBEAT, params=heartbeat,
                      headers={"Authorization": f"Bearer {old}"}).status_code == 401
    credential = api_paths.DEVICE_CREDENTIAL.format(device_id=DEVICE_ID)
    first = client.post(credential, json={"reg_secret": REG_SECRET}).json()
    assert first["status"] == "ACTIVE" and first["device_token"]
    second = client.post(credential, json={"reg_secret": REG_SECRET}).json()
    assert second.get("device_token") is None                       # 다시 한 번만
    assert client.get(api_paths.DEVICE_HEARTBEAT, params=heartbeat,
                      headers={"Authorization": f"Bearer {first['device_token']}"}).status_code == 200


def test_reset_before_pickup_is_idempotent_204(env):
    app, client = env
    _register(app, pickup=False)
    assert _reset(client).status_code == 204
    assert _reset(client).status_code == 204
    assert _row(app)["credential_pickup_pending"] == 1


# ---------------------------------------------------------------- 거절(DB 무변경)

def test_without_admin_session_is_401_and_nothing_changes(env):
    app, client = env
    _register(app)
    before = dict(_row(app))
    assert client.post(api_paths.ADMIN_LOGOUT).status_code == 204
    response = _reset(client)
    assert response.status_code == 401 and _code(response) == "SESSION_EXPIRED"
    assert dict(_row(app)) == before


def test_unknown_session_cookie_is_401_and_nothing_changes(env):
    """쿠키는 있으나 서버에 없는(만료된) 세션이어도 SESSION_EXPIRED."""
    app, client = env
    _register(app)
    before = dict(_row(app))
    client.cookies.clear()                                   # 로그인 쿠키를 지우고 서버가 모르는 값만 보낸다
    client.cookies.set("admin_session", "expired-or-unknown")
    response = _reset(client)
    assert response.status_code == 401 and _code(response) == "SESSION_EXPIRED"
    assert dict(_row(app)) == before


def test_wrong_admin_password_is_403_and_nothing_changes(env):
    app, client = env
    _register(app)
    before = dict(_row(app))
    response = _reset(client, password="wrong-password")
    assert response.status_code == 403 and _code(response) == "ADMIN_PASSWORD_MISMATCH"
    assert dict(_row(app)) == before


def test_wrong_password_is_checked_before_device_existence(env):
    _, client = env
    response = _reset(client, device_id=UNKNOWN_ID, password="wrong-password")
    assert response.status_code == 403 and _code(response) == "ADMIN_PASSWORD_MISMATCH"


def test_unknown_device_is_404(env):
    _, client = env
    response = _reset(client, device_id=UNKNOWN_ID)
    assert response.status_code == 404 and _code(response) == "NOT_FOUND"


@pytest.mark.parametrize("state", ["PENDING", "SUSPENDED"])
def test_not_active_device_is_422_and_nothing_changes(env, state):
    app, client = env
    if state == "PENDING":
        _register(app, approve=False)
    else:
        _register(app)
        conn = _db(app)
        try:
            DeviceRepository(conn).suspend(DEVICE_ID)
            conn.commit()
        finally:
            conn.close()
    before = dict(_row(app))
    response = _reset(client)
    assert response.status_code == 422 and _code(response) == "INVALID_INPUT"
    assert dict(_row(app)) == before


def test_malformed_device_id_is_422(env):
    _, client = env
    response = _reset(client, device_id="not-a-uuid")
    assert response.status_code == 422 and _code(response) == "INVALID_INPUT"


def test_empty_admin_password_is_422_not_403(env):
    app, client = env
    _register(app)
    response = _reset(client, password="")
    assert response.status_code == 422 and _code(response) == "INVALID_INPUT"


@pytest.mark.parametrize("body", [{}, {"admin_password": ADMIN_PASSWORD, "extra": 1}], ids=["missing", "extra"])
def test_request_body_validation_is_422(env, body):
    app, client = env
    _register(app)
    before = dict(_row(app))
    response = client.post(api_paths.ADMIN_DEVICE_RESET_CREDENTIAL.format(device_id=DEVICE_ID), json=body)
    assert response.status_code == 422          # FastAPI 기본 검증 오류 형식(ISS-146 전이라 상태 코드만 본다)
    assert dict(_row(app)) == before


# ---------------------------------------------------------------- 라우트 등록

def test_route_is_registered_once_as_sync_post_on_the_path_constant():
    routes = [r for r in router.routes if getattr(r, "path", None) == api_paths.ADMIN_DEVICE_RESET_CREDENTIAL]
    assert len(routes) == 1 and routes[0].methods == {"POST"}
    assert not inspect.iscoroutinefunction(reset_device_credential)   # PBKDF2가 이벤트 루프를 막지 않게(I-45)
