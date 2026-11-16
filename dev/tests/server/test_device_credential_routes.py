"""토큰 수령 API 시험 (I-03 POST /api/v1/devices/{device_id}/credential).

파일 DB(요청마다 연결을 새로 여는 라우트라 :memory:는 쓸 수 없다)에 실제 schema.sql을 적용하고, 라우터만 올린 앱으로
응답·오류 변환·DB 잠금 대기(0.5초)·동시 수령을 본다. 단말기 ServerApiClient(D-11)와의 계약과 create_app 조립도 거친다.
본문 크기 상한(413)은 I-02 라우트와 함께 여기서 본다.
"""
from __future__ import annotations

import logging
import sqlite3
import threading
import time

import pytest

fastapi = pytest.importorskip("fastapi")
httpx = pytest.importorskip("httpx")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from ondevice_rag.device.models import ServerApiError  # noqa: E402
from ondevice_rag.device.remote.server_api_client import ServerApiClient  # noqa: E402
from ondevice_rag.ragcore.database import connect_database  # noqa: E402
from ondevice_rag.ragcore.domain import api_paths  # noqa: E402
from ondevice_rag.ragcore.domain.enums import ErrorCode  # noqa: E402
from ondevice_rag.server.api import device_auth, device_routes  # noqa: E402
from ondevice_rag.server.api.device_routes import MAX_OPEN_BODY_BYTES, router  # noqa: E402
from ondevice_rag.server.devices.credential_hash import hash_credential  # noqa: E402
from ondevice_rag.server.storage.device_repository import DeviceRepository  # noqa: E402

from .conftest import SCHEMA_PATH  # noqa: E402

DEVICE_ID = "123e4567-e89b-42d3-a456-426614174001"
SECRET = "a" * 64
OTHER_SECRET = "b" * 64
MISMATCH_MESSAGE = "등록 비밀값이 일치하지 않습니다."
TOKEN_REJECT_MESSAGE = device_auth._AUTH_ERROR_MESSAGES[ErrorCode.TOKEN_INVALID]


class Env:
    def __init__(self, db_path, app, client):
        self.db_path, self.app, self.client = db_path, app, client

    def write(self, action):
        conn = connect_database(self.db_path)
        try:
            result = action(DeviceRepository(conn))
            conn.commit()
            return result
        finally:
            conn.close()

    def row(self):
        conn = connect_database(self.db_path)
        try:
            return conn.execute("SELECT * FROM devices WHERE device_id=?", (DEVICE_ID,)).fetchone()
        finally:
            conn.close()

    def register(self, approve=False):
        self.write(lambda repo: repo.register(DEVICE_ID, "단말", hash_credential(SECRET)))
        if approve:
            self.write(lambda repo: repo.approve(DEVICE_ID, "승인", 2))


@pytest.fixture
def env(tmp_path):
    db_path = tmp_path / "server.sqlite3"
    conn = connect_database(db_path)
    conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    conn.close()
    app = FastAPI()
    app.include_router(router)
    app.state.database_path = db_path
    return Env(db_path, app, TestClient(app, raise_server_exceptions=False))


def _pickup(env, device_id=DEVICE_ID, secret=SECRET, **kwargs):
    return env.client.post(
        api_paths.DEVICE_CREDENTIAL.format(device_id=device_id), json={"reg_secret": secret}, **kwargs
    )


def _assert_error(response, status, code):
    assert response.status_code == status, response.text
    body = response.json()
    assert body["code"] == code.value
    assert isinstance(body["message"], str) and body["message"]
    return body["message"]


def _hold_write_lock(db_path):
    conn = sqlite3.connect(str(db_path), isolation_level=None, timeout=0, check_same_thread=False)
    conn.execute("BEGIN IMMEDIATE")
    return conn


def _release(conn):
    conn.execute("ROLLBACK")
    conn.close()


# ---------------------------------------------------------------- 상태별 응답

def test_pending_returns_status_only_with_no_store(env):
    env.register()
    response = _pickup(env)
    assert response.status_code == 200
    assert response.json() == {"status": "PENDING", "device_token": None}
    assert response.headers["cache-control"] == "no-store"


def test_first_pickup_returns_token_once_and_stores_only_hash(env):
    env.register(approve=True)
    response = _pickup(env)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    body = response.json()
    token = body["device_token"]
    assert body["status"] == "ACTIVE" and isinstance(token, str) and len(token) >= 43
    row = env.row()
    assert row["device_token_hash"] == hash_credential(token) and not row["credential_pickup_pending"]
    stored = "".join(str(v) for v in tuple(row))
    assert token not in stored and SECRET not in stored
    again = _pickup(env)
    assert again.status_code == 200 and again.json() == {"status": "ACTIVE", "device_token": None}
    assert again.headers["cache-control"] == "no-store"


def test_token_authenticates_and_reset_gives_new_token_once(env):
    from ondevice_rag.server.devices.device_token_verifier import DeviceEndpoint, DeviceTokenVerifier

    env.register(approve=True)
    first = _pickup(env).json()["device_token"]
    env.write(lambda repo: repo.reset_credential(DEVICE_ID))
    second = _pickup(env).json()["device_token"]
    assert second and second != first
    assert _pickup(env).json()["device_token"] is None
    conn = connect_database(env.db_path)
    try:
        verifier = DeviceTokenVerifier(conn)
        assert verifier.authenticate(second, DeviceEndpoint.HEARTBEAT).device_id == DEVICE_ID
        with pytest.raises(Exception):
            verifier.authenticate(first, DeviceEndpoint.HEARTBEAT)
    finally:
        conn.close()


def test_suspended_without_wipe_gets_status_only(env):
    env.register(approve=True)
    env.write(lambda repo: repo.suspend(DEVICE_ID))
    assert _pickup(env).json() == {"status": "SUSPENDED", "device_token": None}


def test_suspended_with_wipe_pending_gets_token_once(env):
    env.register(approve=True)
    assert _pickup(env).json()["device_token"]
    env.write(lambda repo: repo.record_sync_complete(DEVICE_ID, 2, 5, False))
    env.write(lambda repo: repo.reset_credential(DEVICE_ID))
    env.write(lambda repo: repo.suspend(DEVICE_ID))
    assert env.row()["wipe_required"] == 1
    reply = _pickup(env).json()
    assert reply["status"] == "SUSPENDED" and reply["device_token"]
    assert _pickup(env).json() == {"status": "SUSPENDED", "device_token": None}


def test_reset_then_suspend_without_sync_record_gets_status_only(env):
    env.register(approve=True)
    _pickup(env)
    env.write(lambda repo: repo.reset_credential(DEVICE_ID))
    env.write(lambda repo: repo.suspend(DEVICE_ID))
    assert env.row()["wipe_required"] == 0
    assert _pickup(env).json() == {"status": "SUSPENDED", "device_token": None}


def test_reapproval_after_suspend_without_token_gives_token(env):
    env.register(approve=True)
    env.write(lambda repo: repo.suspend(DEVICE_ID))
    env.write(lambda repo: repo.approve(DEVICE_ID, "재승인", 2))
    reply = _pickup(env).json()
    assert reply["status"] == "ACTIVE" and reply["device_token"]


# ---------------------------------------------------------------- 오류

def test_unregistered_device_is_404_and_secret_mismatch_is_401_with_distinct_message(env):
    _assert_error(_pickup(env), 404, ErrorCode.NOT_FOUND)
    env.register(approve=True)
    message = _assert_error(_pickup(env, secret=OTHER_SECRET), 401, ErrorCode.TOKEN_INVALID)
    assert message == MISMATCH_MESSAGE and message != TOKEN_REJECT_MESSAGE
    row = env.row()
    assert row["credential_pickup_pending"] == 1 and row["device_token_hash"] is None   # 토큰이 나가지 않았다


@pytest.mark.parametrize("device_id", ["me", "not-a-uuid", DEVICE_ID.upper()])
def test_bad_path_device_id_is_422(env, device_id):
    env.register(approve=True)
    _assert_error(_pickup(env, device_id=device_id), 422, ErrorCode.INVALID_INPUT)
    assert env.row()["credential_pickup_pending"] == 1


@pytest.mark.parametrize("secret", ["a" * 31, "a" * 513, "", 123, None])
def test_bad_reg_secret_is_422_and_db_untouched(env, secret):
    env.register(approve=True)
    _assert_error(_pickup(env, secret=secret), 422, ErrorCode.INVALID_INPUT)
    assert env.row()["credential_pickup_pending"] == 1


def test_secret_length_boundaries_pass_validation(env):
    env.register(approve=True)
    assert _pickup(env, secret="a" * 32).status_code == 401      # 형식은 통과, 비밀값이 다름
    assert _pickup(env, secret="a" * 512).status_code == 401


@pytest.mark.parametrize("payload", [{}, {"reg_secret": SECRET, "extra": 1}, None, [SECRET], "text"])
def test_bad_bodies_are_422_without_opening_connection(env, payload, monkeypatch):
    opened = []
    real = device_routes.connect_database
    monkeypatch.setattr(device_routes, "connect_database", lambda *a, **k: opened.append(1) or real(*a, **k))
    env.register(approve=True)
    response = env.client.post(api_paths.DEVICE_CREDENTIAL.format(device_id=DEVICE_ID), json=payload)
    _assert_error(response, 422, ErrorCode.INVALID_INPUT)
    assert not opened and env.row()["credential_pickup_pending"] == 1


def test_lone_surrogate_secret_gets_fixed_message_without_leaking(env):
    env.register(approve=True)
    response = env.client.post(
        api_paths.DEVICE_CREDENTIAL.format(device_id=DEVICE_ID),
        content=b'{"reg_secret": "' + b"a" * 40 + b'\\ud800"}', headers={"content-type": "application/json"},
    )
    message = _assert_error(response, 422, ErrorCode.INVALID_INPUT)
    assert "ud800" not in message.lower() and "surrogate" not in message and "position" not in message
    assert env.row()["credential_pickup_pending"] == 1


def test_unreadable_json_does_not_echo_input(env):
    response = env.client.post(
        api_paths.DEVICE_CREDENTIAL.format(device_id=DEVICE_ID), content=b"{not json" + SECRET.encode(),
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 422 and SECRET not in response.text


def test_authorization_header_is_irrelevant(env):
    env.register(approve=True)
    first = _pickup(env, headers={"Authorization": "Bearer nonsense"})
    env.write(lambda repo: repo.reset_credential(DEVICE_ID))
    valid = first.json()["device_token"]       # 방금 받은 유효 토큰을 붙여도 결과가 같다(재설정으로 새 토큰 1회)
    assert _pickup(env, headers={"Authorization": f"Bearer {valid}"}).json()["device_token"]


def test_missing_database_path_is_503(env):
    del env.app.state.database_path
    response = _pickup(env)
    assert response.status_code == 503 and "code" not in response.json()


# ---------------------------------------------------------------- 본문 크기 상한 (I-02·I-03 공통)

def _oversize():
    return b'{"reg_secret": "' + b"a" * (MAX_OPEN_BODY_BYTES + 1) + b'"}'


def test_oversized_body_is_413_on_both_open_routes(env):
    env.register(approve=True)
    headers = {"content-type": "application/json"}
    for path in (api_paths.DEVICE_CREDENTIAL.format(device_id=DEVICE_ID), api_paths.DEVICE_REGISTER):
        _assert_error(env.client.post(path, content=_oversize(), headers=headers), 413, ErrorCode.INVALID_INPUT)
    assert env.row()["credential_pickup_pending"] == 1


def test_oversized_chunked_body_without_content_length_is_413(env):
    def chunks():
        yield b'{"reg_secret": "'
        for _ in range(MAX_OPEN_BODY_BYTES // 1024 + 2):
            yield b"a" * 1024
        yield b'"}'

    response = env.client.post(
        api_paths.DEVICE_CREDENTIAL.format(device_id=DEVICE_ID), content=chunks(),
        headers={"content-type": "application/json"},
    )
    _assert_error(response, 413, ErrorCode.INVALID_INPUT)


def test_body_just_under_limit_is_read_normally(env):
    env.register(approve=True)
    padding = " " * (MAX_OPEN_BODY_BYTES - len(b'{"reg_secret": "' + SECRET.encode() + b'"}'))
    body = b'{"reg_secret": "' + SECRET.encode() + b'"}' + padding.encode()
    assert len(body) == MAX_OPEN_BODY_BYTES
    response = env.client.post(
        api_paths.DEVICE_CREDENTIAL.format(device_id=DEVICE_ID), content=body,
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 200 and response.json()["device_token"]


def _asgi_post(app, path, headers, body):
    """TestClient는 헤더를 UTF-8로 다시 인코딩해 원시 바이트(b"\xb2")를 보낼 수 없으므로 ASGI를 직접 부른다.
    앱이 예외를 올리면(ValueError→500) 그대로 시험에 올라온다."""
    import asyncio

    sent = []

    async def run():
        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
            "path": path, "raw_path": path.encode(), "query_string": b"", "headers": headers,
            "server": ("test", 80), "client": ("127.0.0.1", 1),
        }
        state = {"done": False}

        async def receive():
            if not state["done"]:
                state["done"] = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)

        await app(scope, receive, send)

    asyncio.run(run())
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    payload = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return status, payload


# 실서버(h11·httptools)는 이런 Content-Length를 먼저 400으로 거절한다. 여기서는 앱이 500을 만들지 않는지만 본다.
@pytest.mark.parametrize("declared", [b"\xb2", b"1" * 5000, b"9" * 20])
def test_malformed_content_length_does_not_become_a_500(env, declared):
    env.register(approve=True)
    path = api_paths.DEVICE_CREDENTIAL.format(device_id=DEVICE_ID)
    body = b'{"reg_secret": "' + SECRET.encode() + b'"}'
    headers = [(b"content-type", b"application/json"), (b"content-length", declared)]
    status, payload = _asgi_post(env.app, path, headers, body)
    assert status == 200 and b"device_token" in payload          # 사전 비교를 건너뛰고 읽은 바이트로 판단한다


@pytest.mark.parametrize("declared", [b"\xb2", b"1" * 5000])
def test_malformed_content_length_still_enforces_the_stream_limit(env, declared):
    path = api_paths.DEVICE_CREDENTIAL.format(device_id=DEVICE_ID)
    headers = [(b"content-type", b"application/json"), (b"content-length", declared)]
    status, payload = _asgi_post(env.app, path, headers, _oversize())
    assert status == 413 and b"INVALID_INPUT" in payload


def test_query_route_is_not_limited_by_open_body_cap(env):
    # 질의 제출은 인증 없는 라우트가 아니다. 긴 질문은 413이 아니라 인증 단계(토큰 없음 401)까지 간다.
    response = env.client.post(api_paths.QUERIES, content=_oversize(), headers={"content-type": "application/json"})
    assert response.status_code != 413


# ---------------------------------------------------------------- 로그

def test_logs_have_no_secret_or_token(env, caplog):
    env.register(approve=True)
    with caplog.at_level(logging.DEBUG):
        token = _pickup(env).json()["device_token"]
        assert _pickup(env, secret=OTHER_SECRET).status_code == 401
        _pickup(env)
    assert caplog.records and token
    for text in (token, SECRET, OTHER_SECRET):
        assert text not in caplog.text


# ---------------------------------------------------------------- DB 잠금

def test_lock_gives_503_within_short_wait_and_token_not_issued(env):
    env.register(approve=True)
    holder = _hold_write_lock(env.db_path)
    try:
        started = time.monotonic()
        response = _pickup(env)
        elapsed = time.monotonic() - started
    finally:
        _release(holder)
    assert response.status_code == 503 and "code" not in response.json()
    assert "device_token" not in response.text
    assert 0.3 <= elapsed < 3.0, elapsed
    assert env.row()["credential_pickup_pending"] == 1
    assert _pickup(env).json()["device_token"]      # 잠금이 풀리면 그대로 수령


def test_lock_released_during_wait_still_succeeds(env):
    env.register(approve=True)
    holder = _hold_write_lock(env.db_path)
    threading.Timer(0.2, _release, args=(holder,)).start()
    response = _pickup(env)
    assert response.status_code == 200 and response.json()["device_token"]


def test_status_only_paths_do_not_wait_for_lock(env):
    env.register()                                  # PENDING은 읽기만 한다
    holder = _hold_write_lock(env.db_path)
    try:
        started = time.monotonic()
        response = _pickup(env)
        elapsed = time.monotonic() - started
    finally:
        _release(holder)
    assert response.status_code == 200 and elapsed < 0.3


def _connection_failing_commit(code):
    class Failing(sqlite3.Connection):
        def commit(self):
            error = sqlite3.OperationalError("boom")
            if code is not None:
                error.sqlite_errorcode = code
            raise error

    def connect(db_path, **kwargs):
        c = sqlite3.connect(str(db_path), factory=Failing, timeout=kwargs.get("timeout", 10.0),
                            isolation_level="DEFERRED", check_same_thread=False)
        c.row_factory = sqlite3.Row
        return c

    return connect


@pytest.mark.parametrize("code, expected", [(5, 503), (6, 503), (517, 503), (262, 503), (None, 500), (1, 500)])
def test_operational_error_codes(env, monkeypatch, code, expected):
    env.register(approve=True)
    monkeypatch.setattr(device_routes, "connect_database", _connection_failing_commit(code))
    response = _pickup(env)
    assert response.status_code == expected
    assert "device_token" not in response.text
    assert env.row()["credential_pickup_pending"] == 1


def test_busy_while_connecting_is_503(env, monkeypatch):
    def boom(*a, **k):
        error = sqlite3.OperationalError("database is locked")
        error.sqlite_errorcode = 5
        raise error

    monkeypatch.setattr(device_routes, "connect_database", boom)
    assert _pickup(env).status_code == 503


@pytest.mark.parametrize("code, expected", [(5, True), (6, True), (517, True), (262, True), (1, False), (None, False)])
def test_is_db_busy(code, expected):
    error = sqlite3.OperationalError("x")
    if code is not None:
        error.sqlite_errorcode = code
    assert device_routes._is_db_busy(error) is expected


def test_connections_are_closed(env, monkeypatch):
    opened = []
    real = device_routes.connect_database
    monkeypatch.setattr(device_routes, "connect_database", lambda *a, **k: opened.append(real(*a, **k)) or opened[-1])
    env.register(approve=True)
    _pickup(env)
    _pickup(env, secret=OTHER_SECRET)
    _pickup(env, device_id="me")
    assert len(opened) == 3
    for c in opened:
        with pytest.raises(sqlite3.ProgrammingError):
            c.execute("select 1")


def test_wait_is_the_short_constant(env, monkeypatch):
    seen = []
    real = device_routes.connect_database
    monkeypatch.setattr(device_routes, "connect_database", lambda *a, **k: seen.append(k.get("timeout")) or real(*a, **k))
    env.register()
    _pickup(env)
    assert seen == [device_routes.CREDENTIAL_DB_WAIT_S] and device_routes.CREDENTIAL_DB_WAIT_S <= 1.0


# ---------------------------------------------------------------- 동시성

def test_concurrent_pickups_issue_exactly_one_token(env):
    env.register(approve=True)
    holder = _hold_write_lock(env.db_path)
    results = []

    def go():
        response = _pickup(env)
        results.append(response)

    threads = [threading.Thread(target=go) for _ in range(8)]
    [t.start() for t in threads]
    time.sleep(0.1)
    _release(holder)
    [t.join() for t in threads]
    tokens = [r.json()["device_token"] for r in results if r.status_code == 200 and r.json()["device_token"]]
    assert len(tokens) == 1
    assert all(r.status_code in (200, 503) for r in results)
    row = env.row()
    assert row["device_token_hash"] == hash_credential(tokens[0]) and not row["credential_pickup_pending"]


# ---------------------------------------------------------------- 단말기 ServerApiClient와의 계약 (D-11)

def _device_client(env):
    def forward(request: httpx.Request) -> httpx.Response:
        response = env.client.request(
            request.method, request.url.raw_path.decode("ascii"),
            headers={k: v for k, v in request.headers.items() if k.lower() != "host"},
            content=request.content,
        )
        return httpx.Response(response.status_code, headers=response.headers, content=response.content)

    return ServerApiClient("https://server.test", None, transport=httpx.MockTransport(forward))


def test_server_api_client_contract(env):
    with _device_client(env) as api:
        with pytest.raises(ServerApiError) as missing:
            api.pickup_credential(DEVICE_ID, SECRET)
        assert (missing.value.status, missing.value.code) == (404, ErrorCode.NOT_FOUND)
        env.register()
        assert api.pickup_credential(DEVICE_ID, SECRET).device_token is None
        env.write(lambda repo: repo.approve(DEVICE_ID, "승인", 2))
        reply = api.pickup_credential(DEVICE_ID, SECRET)
        assert reply.status.value == "ACTIVE" and reply.device_token
        assert api.pickup_credential(DEVICE_ID, SECRET).device_token is None
        with pytest.raises(ServerApiError) as mismatch:
            api.pickup_credential(DEVICE_ID, OTHER_SECRET)
        assert (mismatch.value.status, mismatch.value.code) == (401, ErrorCode.TOKEN_INVALID)
        with pytest.raises(ServerApiError) as invalid:
            api.pickup_credential("bad-id", SECRET)
        assert (invalid.value.status, invalid.value.code) == (422, ErrorCode.INVALID_INPUT)
        env.write(lambda repo: repo.reset_credential(DEVICE_ID))
        holder = _hold_write_lock(env.db_path)
        try:
            with pytest.raises(ServerApiError) as busy:
                api.pickup_credential(DEVICE_ID, SECRET)
        finally:
            _release(holder)
        assert (busy.value.status, busy.value.code) == (503, None)
        assert api.pickup_credential(DEVICE_ID, SECRET).device_token


# ---------------------------------------------------------------- create_app 조립

def _has_multipart() -> bool:
    try:
        import python_multipart  # noqa: F401
    except ImportError:
        try:
            from multipart.multipart import parse_options_header  # noqa: F401
        except ImportError:
            return False
    return True


@pytest.mark.skipif(not _has_multipart(), reason="python-multipart 미설치(server.main import 불가)")
def test_create_app_serves_credential(tmp_path):
    from ondevice_rag.server.main import create_app

    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "config.yaml").write_text(
        "paths:\n  data_root: var/\nserver:\n  cookie_secure: false\ningest:\n  min_chars_per_page: 20\n",
        encoding="utf-8",
    )
    db_path = tmp_path / "var" / "db" / "server.sqlite3"
    app = create_app(config_dir=cfg, database_path=db_path, data_root=tmp_path / "var")
    with TestClient(app) as client:
        body = {"device_id": DEVICE_ID, "device_name": "단말", "reg_secret": SECRET}
        assert client.post(api_paths.DEVICE_REGISTER, json=body).status_code == 200
        pending = client.post(api_paths.DEVICE_CREDENTIAL.format(device_id=DEVICE_ID), json={"reg_secret": SECRET})
        assert pending.status_code == 200 and pending.json() == {"status": "PENDING", "device_token": None}
        conn = connect_database(db_path)
        DeviceRepository(conn).approve(DEVICE_ID, "승인", 2)
        conn.commit()
        conn.close()
        issued = client.post(api_paths.DEVICE_CREDENTIAL.format(device_id=DEVICE_ID), json={"reg_secret": SECRET})
        assert issued.status_code == 200 and issued.json()["device_token"]
