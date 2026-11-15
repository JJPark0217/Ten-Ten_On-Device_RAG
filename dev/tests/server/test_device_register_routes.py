"""단말기 등록 요청 API 시험 (I-02 POST /api/v1/devices/register).

파일 DB(요청마다 연결을 새로 여는 라우트라 :memory:는 쓸 수 없다)에 실제 schema.sql을 적용하고,
라우터만 올린 앱으로 응답 형식·오류 변환·연결 정리를 본다. 단말기 ServerApiClient(D-11)와의 계약과
create_app 조립도 한 번씩 거친다.
"""
from __future__ import annotations

import logging
import sqlite3
import threading
from collections import Counter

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
from ondevice_rag.server.api import device_auth  # noqa: E402
from ondevice_rag.server.api.device_routes import router  # noqa: E402
from ondevice_rag.server.storage.device_repository import DeviceRepository  # noqa: E402

from .conftest import SCHEMA_PATH  # noqa: E402

DEVICE_ID = "123e4567-e89b-42d3-a456-426614174001"
OTHER_ID = "123e4567-e89b-42d3-a456-426614174002"
SECRET = "a" * 64
OTHER_SECRET = "b" * 64
MISMATCH_MESSAGE = "등록 비밀값이 일치하지 않습니다."
TOKEN_REJECT_MESSAGE = device_auth._AUTH_ERROR_MESSAGES[ErrorCode.TOKEN_INVALID]


class Env:
    def __init__(self, db_path, opened, app, client):
        self.db_path = db_path
        self.opened = opened
        self.app = app
        self.client = client

    def rows(self):
        conn = connect_database(self.db_path)
        try:
            return conn.execute("SELECT * FROM devices ORDER BY device_id").fetchall()
        finally:
            conn.close()

    def repo_write(self, action):
        conn = connect_database(self.db_path)
        try:
            action(DeviceRepository(conn))
            conn.commit()
        finally:
            conn.close()


@pytest.fixture
def env(tmp_path):
    db_path = tmp_path / "server.sqlite3"
    conn = connect_database(db_path)
    conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    conn.close()
    opened = []

    def db_connect():
        c = connect_database(db_path, timeout=10.0, check_same_thread=False)
        opened.append(c)
        return c

    app = FastAPI()
    app.include_router(router)
    app.state.db_connection = db_connect
    client = TestClient(app, raise_server_exceptions=False)
    return Env(db_path, opened, app, client)


def _body(**changes):
    base = {"device_id": DEVICE_ID, "device_name": "현장 단말", "reg_secret": SECRET}
    base.update(changes)
    return {k: v for k, v in base.items() if v is not ...}


def _register(env, **changes):
    return env.client.post(api_paths.DEVICE_REGISTER, json=_body(**changes))


def _assert_error(response, status, code):
    assert response.status_code == status, response.text
    body = response.json()
    assert body["code"] == code.value
    assert isinstance(body["message"], str) and body["message"]
    return body["message"]


def _assert_connections_closed(env):
    assert env.opened, "요청이 연결을 열지 않았다"
    for c in env.opened:
        with pytest.raises(sqlite3.ProgrammingError):
            c.execute("select 1")


# ---------------------------------------------------------------- 정상 흐름

def test_new_device_is_pending_and_stores_hash_not_secret(env):
    response = _register(env, device_name="  현장 단말  ")
    assert response.status_code == 200
    assert response.json() == {"status": "PENDING"}
    (row,) = env.rows()
    assert row["device_id"] == DEVICE_ID and row["status"] == "PENDING"
    assert row["device_name"] == "현장 단말"                      # strip한 값
    assert SECRET not in "".join(str(v) for v in tuple(row))      # 원문 비밀값은 DB 어디에도 없다
    assert len(row["reg_secret_hash"]) == 64
    _assert_connections_closed(env)


def test_repeat_request_keeps_record_and_name(env):
    assert _register(env).status_code == 200
    before = [tuple(r) for r in env.rows()]
    again = _register(env, device_name="다른 이름")
    assert again.status_code == 200 and again.json() == {"status": "PENDING"}
    assert [tuple(r) for r in env.rows()] == before
    _assert_connections_closed(env)


def test_repeat_request_returns_current_status(env):
    _register(env)
    env.repo_write(lambda repo: repo.approve(DEVICE_ID, "승인", 2))
    assert _register(env).json() == {"status": "ACTIVE"}
    env.repo_write(lambda repo: repo.suspend(DEVICE_ID))
    assert _register(env).json() == {"status": "SUSPENDED"}
    assert [r["device_name"] for r in env.rows()] == ["승인"]


def test_authorization_header_is_ignored(env):
    plain = _register(env)
    with_bad = env.client.post(
        api_paths.DEVICE_REGISTER, json=_body(), headers={"Authorization": "Bearer garbage"}
    )
    assert plain.status_code == with_bad.status_code == 200
    assert with_bad.json() == {"status": "PENDING"}


# ---------------------------------------------------------------- 비밀값 불일치

def test_different_secret_is_401_with_fixed_message_and_no_change(env, caplog):
    _register(env)
    before = [tuple(r) for r in env.rows()]
    with caplog.at_level(logging.DEBUG):
        response = _register(env, reg_secret=OTHER_SECRET)
    message = _assert_error(response, 401, ErrorCode.TOKEN_INVALID)
    assert message == MISMATCH_MESSAGE
    assert message != TOKEN_REJECT_MESSAGE                         # 8.1절: 토큰 거절과 message로 구분
    assert [tuple(r) for r in env.rows()] == before
    assert SECRET not in caplog.text and OTHER_SECRET not in caplog.text
    _assert_connections_closed(env)


# ---------------------------------------------------------------- 입력 오류 422

@pytest.mark.parametrize(
    "changes",
    [
        {"device_id": "not-a-uuid"},
        {"device_id": DEVICE_ID.upper()},
        {"device_id": 12345},
        {"device_id": ...},
        {"reg_secret": "a" * 31},
        {"reg_secret": "a" * 513},
        {"reg_secret": 123},
        {"reg_secret": ...},
        {"device_name": ""},
        {"device_name": "   "},
        {"device_name": "x" * 65},
        {"device_name": "탭\t이름"},
        {"device_name": ...},
        {"extra": "필드"},
    ],
)
def test_invalid_input_is_422_without_row(env, changes):
    message = _assert_error(_register(env, **changes), 422, ErrorCode.INVALID_INPUT)
    assert SECRET not in message
    assert env.rows() == []


@pytest.mark.parametrize("body", [None, [], "문자열", 7])
def test_non_object_body_is_422(env, body):
    response = env.client.post(api_paths.DEVICE_REGISTER, json=body)
    _assert_error(response, 422, ErrorCode.INVALID_INPUT)
    assert env.rows() == []


def test_boundary_values_are_accepted(env):
    assert _register(env, reg_secret="a" * 32, device_name="x" * 64).status_code == 200
    assert _register(env, device_id=OTHER_ID, reg_secret="c" * 512).status_code == 200


@pytest.mark.parametrize("field", ["reg_secret", "device_name"])
def test_lone_surrogate_is_fixed_message_422(env, field):
    value = "a" * 40 + "\ud800" if field == "reg_secret" else "이름\ud800"
    # JSON 이스케이프(\ud800)로 보내야 파서를 통과한다(UTF-8 본문으로는 만들 수 없다)
    raw = (
        '{"device_id": "%s", "device_name": %s, "reg_secret": %s}'
        % (DEVICE_ID, '"이름\\ud800"' if field == "device_name" else '"한글"',
           '"%s\\ud800"' % ("a" * 40) if field == "reg_secret" else '"%s"' % SECRET)
    )
    response = env.client.post(
        api_paths.DEVICE_REGISTER, content=raw.encode("utf-8"), headers={"Content-Type": "application/json"}
    )
    message = _assert_error(response, 422, ErrorCode.INVALID_INPUT)
    assert "codec" not in message and "position" not in message and "ud800" not in message.lower()
    assert env.rows() == []
    _assert_connections_closed(env)


# ---------------------------------------------------------------- DB 오류

def test_db_lock_wait_timeout_is_503_and_recovers(env, tmp_path):
    def short_connect():
        c = connect_database(env.db_path, timeout=0.2, check_same_thread=False)
        env.opened.append(c)
        return c

    env.app.state.db_connection = short_connect
    blocker = connect_database(env.db_path)
    blocker.execute("BEGIN IMMEDIATE")
    try:
        response = _register(env)
        assert response.status_code == 503
        assert "detail" in response.json() and "code" not in response.json()
        _assert_connections_closed(env)
    finally:
        blocker.rollback()
        blocker.close()
    assert env.rows() == []
    assert _register(env).status_code == 200


def test_other_operational_error_is_500_and_connection_closed(env):
    conn = connect_database(env.db_path)
    conn.execute("DROP TABLE devices")
    conn.commit()
    conn.close()
    response = _register(env)
    assert response.status_code == 500
    _assert_connections_closed(env)


def test_connect_error_without_busy_code_is_500(env):
    def busy():
        raise sqlite3.OperationalError("database is locked")  # sqlite_errorcode 없음 → 잠금으로 보지 않는다

    env.app.state.db_connection = busy
    assert _register(env).status_code == 500


def test_missing_db_connection_is_503(env):
    del env.app.state.db_connection
    response = _register(env)
    assert response.status_code == 503 and "detail" in response.json()


# ---------------------------------------------------------------- 잠금 코드·로그·문구 (변이 검증 반영)

NAME = "현장 단말"


def _busy_connect(code):
    def connect():
        exc = sqlite3.OperationalError("database is locked")
        exc.sqlite_errorcode = code
        raise exc

    return connect


@pytest.mark.parametrize("code", [5, 6, 517, 262])   # BUSY, LOCKED, BUSY_SNAPSHOT, LOCKED_SHAREDCACHE
def test_busy_codes_from_connect_are_503(env, code):
    env.app.state.db_connection = _busy_connect(code)
    response = _register(env)
    assert response.status_code == 503 and "code" not in response.json()


def test_logs_have_no_secret_or_name_on_all_paths(env, caplog):
    with caplog.at_level(logging.DEBUG):
        assert _register(env).status_code == 200
        assert _register(env, reg_secret=OTHER_SECRET).status_code == 401
        env.app.state.db_connection = _busy_connect(5)
        assert _register(env).status_code == 503
    assert caplog.records
    for secret in (SECRET, OTHER_SECRET):
        assert secret not in caplog.text
    assert NAME not in caplog.text


def test_service_value_error_message_is_forwarded(env):
    message = _assert_error(_register(env, device_id="not-a-uuid"), 422, ErrorCode.INVALID_INPUT)
    assert "device_id" in message
    message = _assert_error(_register(env, reg_secret="a" * 31), 422, ErrorCode.INVALID_INPUT)
    assert "reg_secret" in message and "a" * 31 not in message


# ---------------------------------------------------------------- 동시 요청

def test_concurrent_same_secret_registers_one_row(env):
    results = []

    def go():
        results.append(_register(env).status_code)

    threads = [threading.Thread(target=go) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results == [200] * 4
    assert len(env.rows()) == 1


def test_concurrent_different_secrets_exactly_one_wins(env):
    statuses = []
    secrets_ = [SECRET, OTHER_SECRET]

    def go(secret):
        statuses.append(_register(env, reg_secret=secret).status_code)

    threads = [threading.Thread(target=go, args=(s,)) for s in secrets_ for _ in range(2)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert Counter(statuses) == {200: 2, 401: 2}
    assert len(env.rows()) == 1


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
        assert api.register_device(DEVICE_ID, "현장 단말", SECRET).status.value == "PENDING"
        assert api.register_device(DEVICE_ID, "현장 단말", SECRET).status.value == "PENDING"   # 재요청
        with pytest.raises(ServerApiError) as mismatch:
            api.register_device(DEVICE_ID, "현장 단말", OTHER_SECRET)
        assert (mismatch.value.status, mismatch.value.code) == (401, ErrorCode.TOKEN_INVALID)
        with pytest.raises(ServerApiError) as invalid:
            api.register_device("bad-id", "현장 단말", SECRET)
        assert (invalid.value.status, invalid.value.code) == (422, ErrorCode.INVALID_INPUT)
        del env.app.state.db_connection
        with pytest.raises(ServerApiError) as unavailable:
            api.register_device(DEVICE_ID, "현장 단말", SECRET)
        assert (unavailable.value.status, unavailable.value.code) == (503, None)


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
def test_create_app_serves_register(tmp_path):
    from ondevice_rag.server.main import create_app

    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "config.yaml").write_text(
        "paths:\n  data_root: var/\nserver:\n  cookie_secure: false\ningest:\n  min_chars_per_page: 20\n",
        encoding="utf-8",
    )
    app = create_app(config_dir=cfg, database_path=tmp_path / "var" / "db" / "server.sqlite3",
                     data_root=tmp_path / "var")
    with TestClient(app) as client:
        first = client.post(api_paths.DEVICE_REGISTER, json=_body())
        assert first.status_code == 200 and first.json() == {"status": "PENDING"}
        assert client.post(api_paths.DEVICE_REGISTER, json=_body(reg_secret=OTHER_SECRET)).status_code == 401
