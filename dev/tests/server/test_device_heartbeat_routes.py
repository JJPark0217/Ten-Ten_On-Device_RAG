"""heartbeat API 시험 (I-04 GET /api/v1/devices/me/heartbeat).

파일 DB(요청마다 연결을 새로 여는 라우트라 :memory:는 쓸 수 없다)에 실제 schema.sql을 적용하고, 라우터만 올린 앱에
실제 PerRequestDeviceTokenVerifier를 붙여 인증·쿼리 검사·오류 변환·연결 관리를 본다. 사전 상태는 서비스·저장소로 만든다.
단말기 ServerApiClient(D-11)와의 계약과 create_app 조립도 거친다.
"""
from __future__ import annotations

import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest

fastapi = pytest.importorskip("fastapi")
httpx = pytest.importorskip("httpx")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from ondevice_rag.device.models import ServerApiError  # noqa: E402
from ondevice_rag.device.remote.server_api_client import ServerApiClient  # noqa: E402
from ondevice_rag.ragcore.database import connect_database  # noqa: E402
from ondevice_rag.ragcore.domain import api_paths  # noqa: E402
from ondevice_rag.ragcore.domain.enums import DeviceStatus, ErrorCode  # noqa: E402
from ondevice_rag.server.api import device_auth, device_routes  # noqa: E402
from ondevice_rag.server.api.device_routes import HEARTBEAT_DB_WAIT_S, router  # noqa: E402
from ondevice_rag.server.devices.device_registry_service import DeviceRegistryService  # noqa: E402
from ondevice_rag.server.devices.device_token_verifier import (  # noqa: E402
    DeviceEndpoint,
    DeviceIdentity,
    PerRequestDeviceTokenVerifier,
)
from ondevice_rag.server.storage.device_repository import DeviceRepository  # noqa: E402
from ondevice_rag.server.sync.db_version_ledger import DbVersionLedger  # noqa: E402

from .conftest import SCHEMA_PATH  # noqa: E402

DEVICE_ID = "123e4567-e89b-42d3-a456-426614174001"
SECRET = "a" * 64
MISMATCH_MESSAGE = "등록 비밀값이 일치하지 않습니다."
TOKEN_REJECT_MESSAGE = device_auth._AUTH_ERROR_MESSAGES[ErrorCode.TOKEN_INVALID]
REPLY_FIELDS = {
    "device_status", "access_level", "server_db_version", "sync_required",
    "wipe_required", "wipe_seq", "stale_warning_days", "results_ready",
}


class OkVerifier:
    def verify_password(self, password: str) -> bool:
        return True


class SpyConnection:
    """연결 래퍼. 닫힘을 기록하고, 읽기 트랜잭션 시작(BEGIN)에서 오류를 낼 수 있다."""

    def __init__(self, inner, fail_on_begin=None):
        self._inner, self._fail_on_begin = inner, fail_on_begin
        self.closed = False
        self.busy_timeout_ms_at_close = None

    def execute(self, sql, *args):
        if self._fail_on_begin is not None and sql.strip().upper() == "BEGIN":
            raise self._fail_on_begin
        return self._inner.execute(sql, *args)

    def close(self):
        self.closed = True
        self.busy_timeout_ms_at_close = self._inner.execute("PRAGMA busy_timeout").fetchone()[0]
        self._inner.close()

    def __getattr__(self, name):
        return getattr(self._inner, name)


class Env:
    def __init__(self, db_path, monkeypatch):
        self.db_path = db_path
        self.opened: list[SpyConnection] = []     # 라우트가 연 연결(인증기의 연결은 세지 않는다)
        self.timeouts: list[float] = []           # 라우트가 연결을 열 때 요청한 timeout
        self.fail_on_begin = None
        self.fail_on_connect = None
        monkeypatch.setattr(device_routes, "connect_database", self._route_connect)
        self.app = FastAPI()
        self.app.include_router(router)
        self.app.state.database_path = db_path
        self.app.state.device_token_verifier = PerRequestDeviceTokenVerifier(self._raw_connect)
        self.client = TestClient(self.app, raise_server_exceptions=False)

    def _raw_connect(self):
        return connect_database(self.db_path, timeout=10.0, check_same_thread=False)

    def _route_connect(self, database_path, *, timeout, check_same_thread):
        if self.fail_on_connect is not None:
            raise self.fail_on_connect
        self.timeouts.append(timeout)
        spy = SpyConnection(connect_database(database_path, timeout=timeout, check_same_thread=check_same_thread),
                            self.fail_on_begin)
        self.opened.append(spy)
        return spy

    def service(self, action):
        conn = self._raw_connect()
        try:
            result = action(DeviceRegistryService(conn, admin_verifier=OkVerifier()))
            conn.commit()
            return result
        finally:
            conn.close()

    def row(self, device_id=DEVICE_ID):
        conn = self._raw_connect()
        try:
            return conn.execute("SELECT * FROM devices WHERE device_id=?", (device_id,)).fetchone()
        finally:
            conn.close()

    def bump(self, times=1):
        conn = self._raw_connect()
        try:
            for _ in range(times):
                DbVersionLedger.bump(conn, "DOC_ADDED")
            conn.commit()
            return DbVersionLedger.current_version(conn)
        finally:
            conn.close()

    def server_version(self):
        conn = self._raw_connect()
        try:
            return DbVersionLedger.current_version(conn)
        finally:
            conn.close()

    def active(self, device_id=DEVICE_ID, level=2, secret=SECRET):
        """등록·승인·토큰 수령까지 마친 단말기를 만들고 토큰을 돌려준다."""
        def build(service):
            service.request_registration(device_id, "단말", secret)
            service.approve(device_id, "승인", level, "pw")
            return service.issue_credential(device_id, secret).device_token

        return self.service(build)

    def heartbeat(self, token, query="db_version=0&applied_level=2", **kwargs):
        headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
        return self.client.get(f"{api_paths.DEVICE_HEARTBEAT}?{query}", headers=headers, **kwargs)


@pytest.fixture
def env(tmp_path, monkeypatch):
    db_path = tmp_path / "server.sqlite3"
    conn = connect_database(db_path)
    conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    conn.close()
    return Env(db_path, monkeypatch)


def _assert_error(response, status, code):
    assert response.status_code == status, response.text
    body = response.json()
    assert body["code"] == code.value
    assert isinstance(body["message"], str) and body["message"]
    return body["message"]


# ---------------------------------------------------------------- 정상 응답

def test_active_device_gets_full_reply_and_last_seen_is_recorded(env):
    token = env.active(level=2)
    version = env.server_version()
    assert env.row()["last_seen_at"] is None
    response = env.heartbeat(token, f"db_version={version}&applied_level=2")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert set(body) == REPLY_FIELDS
    assert body == {
        "device_status": "ACTIVE", "access_level": 2, "server_db_version": version, "sync_required": False,
        "wipe_required": False, "wipe_seq": 0, "stale_warning_days": 7, "results_ready": False,
    }
    assert env.row()["last_seen_at"] is not None


def test_applied_level_is_optional_and_unknown_level_requires_sync(env):
    token = env.active(level=2)
    version = env.server_version()
    omitted = env.heartbeat(token, f"db_version={version}")
    assert omitted.status_code == 200
    assert omitted.json()["sync_required"] is True and omitted.json()["access_level"] == 2
    assert env.heartbeat(token, f"db_version={version}&applied_level=2").json()["sync_required"] is False


def test_sync_required_follows_reported_values(env):
    token = env.active(level=2)
    version = env.bump()
    assert env.heartbeat(token, f"db_version={version}&applied_level=2").json()["sync_required"] is False
    assert env.heartbeat(token, f"db_version={version - 1}&applied_level=2").json()["sync_required"] is True
    assert env.heartbeat(token, f"db_version={version}&applied_level=3").json()["sync_required"] is True
    assert env.heartbeat(token, f"db_version={version + 5}&applied_level=2").json()["sync_required"] is True


def test_suspended_device_still_answers_without_sync_and_carries_wipe_seq(env):
    token = env.active(level=2)
    version = env.server_version()
    env.service(lambda s: s.record_sync_complete(DEVICE_ID, db_version=version, applied_level=2))
    env.service(lambda s: s.suspend(DEVICE_ID, "pw"))
    row = env.row()
    response = env.heartbeat(token, f"db_version={version + 3}&applied_level=1")   # 값이 달라도
    assert response.status_code == 200
    body = response.json()
    assert body["device_status"] == "SUSPENDED" and body["sync_required"] is False
    assert body["wipe_required"] is bool(row["wipe_required"]) and body["wipe_required"] is True
    assert body["wipe_seq"] == row["wipe_seq"] >= 1


def test_wipe_required_blocks_sync_required(env):
    token = env.active(level=2)
    version = env.server_version()
    env.service(lambda s: s.record_sync_complete(DEVICE_ID, db_version=version, applied_level=2))
    env.service(lambda s: s.suspend(DEVICE_ID, "pw"))
    env.service(lambda s: s.approve(DEVICE_ID, "승인", 2, "pw"))           # 재승인해도 삭제 지시는 남는다
    body = env.heartbeat(token, f"db_version={version + 3}&applied_level=1").json()
    assert body["device_status"] == "ACTIVE" and body["wipe_required"] is True
    assert body["sync_required"] is False


def test_access_level_downgrade_then_sync_report_flow(env):
    """S-24·S-27 연계: 하향 직후 sync_required, 완료 보고 뒤 해제."""
    token = env.active(level=3)
    version = env.server_version()
    env.service(lambda s: s.record_sync_complete(DEVICE_ID, db_version=version, applied_level=3))
    assert env.heartbeat(token, f"db_version={version}&applied_level=3").json()["sync_required"] is False
    env.service(lambda s: s.change_access_level(DEVICE_ID, 1, "pw"))
    after = env.heartbeat(token, f"db_version={version}&applied_level=3").json()
    assert after["access_level"] == 1 and after["sync_required"] is True
    env.service(lambda s: s.record_sync_complete(DEVICE_ID, db_version=version, applied_level=1))
    assert env.heartbeat(token, f"db_version={version}&applied_level=1").json()["sync_required"] is False


# ---------------------------------------------------------------- 인증

def test_missing_and_wrong_tokens_get_401_token_invalid(env):
    env.active()
    for token in (None, "not-a-token", "x" * 43):
        _assert_error(env.heartbeat(token), 401, ErrorCode.TOKEN_INVALID)
    response = env.client.get(f"{api_paths.DEVICE_HEARTBEAT}?db_version=0", headers={"Authorization": "Basic abc"})
    _assert_error(response, 401, ErrorCode.TOKEN_INVALID)


def test_pending_device_has_no_token_so_401(env):
    env.service(lambda s: s.request_registration(DEVICE_ID, "단말", SECRET))
    _assert_error(env.heartbeat("anything"), 401, ErrorCode.TOKEN_INVALID)


def test_suspended_token_is_accepted_here_but_rejected_elsewhere(env):
    token = env.active()
    env.service(lambda s: s.suspend(DEVICE_ID, "pw"))
    assert env.heartbeat(token).status_code == 200
    other = env.client.get(api_paths.QUERY_JOB.format(job_id="job-1"), headers={"Authorization": f"Bearer {token}"})
    _assert_error(other, 403, ErrorCode.DEVICE_SUSPENDED)


def test_device_removed_after_authentication_gets_401_token_invalid(env):
    class GhostVerifier:
        """인증은 통과시키지만 DB에는 없는 단말기(인증 뒤 레코드가 사라진 경우)."""

        def authenticate(self, token, endpoint):
            return DeviceIdentity(DEVICE_ID, DeviceStatus.ACTIVE, 2, None, False, 0)

    env.app.state.device_token_verifier = GhostVerifier()
    message = _assert_error(env.heartbeat("ghost"), 401, ErrorCode.TOKEN_INVALID)
    assert message == TOKEN_REJECT_MESSAGE and message != MISMATCH_MESSAGE


# ---------------------------------------------------------------- 쿼리 검사(422)

FORMAT_ERRORS = [
    "", "applied_level=2", "db_version=", "db_version=abc", "db_version=1.5x",
    "db_version=0&applied_level=x", "db_version=0&applied_level=", "db_version=0&extra=1",
]
RANGE_ERRORS = [
    "db_version=-1", f"db_version={2 ** 63}", "db_version=0&applied_level=0", "db_version=0&applied_level=4",
    "db_version=0&applied_level=-1",
]


@pytest.mark.parametrize("query", FORMAT_ERRORS)
def test_malformed_query_is_422_without_opening_a_connection(env, query):
    token = env.active()
    before = len(env.opened)
    _assert_error(env.heartbeat(token, query), 422, ErrorCode.INVALID_INPUT)
    assert len(env.opened) == before


@pytest.mark.parametrize("query", RANGE_ERRORS)
def test_out_of_range_values_are_422_and_leave_last_seen_untouched(env, query):
    token = env.active()
    _assert_error(env.heartbeat(token, query), 422, ErrorCode.INVALID_INPUT)
    assert env.row()["last_seen_at"] is None


def test_authentication_comes_before_query_validation(env):
    env.active()
    for query in ("", "db_version=abc", "db_version=-1"):
        _assert_error(env.heartbeat("wrong-token", query), 401, ErrorCode.TOKEN_INVALID)
        _assert_error(env.heartbeat(None, query), 401, ErrorCode.TOKEN_INVALID)


def test_duplicate_key_uses_last_value(env):
    token = env.active(level=2)
    version = env.server_version()
    body = env.heartbeat(token, f"db_version=99999&db_version={version}&applied_level=2").json()
    assert body["sync_required"] is False


# ---------------------------------------------------------------- 연결

def test_each_request_opens_and_closes_its_own_connection(env):
    token = env.active()
    for _ in range(3):
        assert env.heartbeat(token).status_code == 200
    assert len(env.opened) == 3 and len({id(c) for c in env.opened}) == 3
    assert all(c.closed for c in env.opened)


def test_route_connects_with_short_wait_below_device_timeout(env):
    token = env.active()
    assert env.heartbeat(token).status_code == 200
    assert env.timeouts == [HEARTBEAT_DB_WAIT_S] and HEARTBEAT_DB_WAIT_S < 2.0
    # 연결 뒤에 대기를 다시 늘리지 않았고 서비스가 쓰기 단계 뒤 원래 값으로 되돌렸는지(닫기 직전 값)
    assert [c.busy_timeout_ms_at_close for c in env.opened] == [int(HEARTBEAT_DB_WAIT_S * 1000)]


def test_busy_while_opening_the_connection_is_503(env):
    token = env.active()
    error = sqlite3.OperationalError("database is locked")
    error.sqlite_errorcode = sqlite3.SQLITE_BUSY
    env.fail_on_connect = error
    response = env.heartbeat(token)
    assert response.status_code == 503 and response.json()["detail"]
    env.fail_on_connect = sqlite3.OperationalError("unable to open database file")
    assert env.heartbeat(token).status_code == 500


def test_write_lock_held_elsewhere_still_answers_quickly_and_skips_last_seen(env):
    token = env.active(level=2)
    version = env.server_version()
    holder = sqlite3.connect(str(env.db_path), isolation_level=None, timeout=0, check_same_thread=False)
    holder.execute("BEGIN IMMEDIATE")
    try:
        started = time.monotonic()
        response = env.heartbeat(token, f"db_version={version}&applied_level=2")
        elapsed = time.monotonic() - started
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert response.status_code == 200 and response.json()["sync_required"] is False
    assert elapsed < 2.0
    assert env.row()["last_seen_at"] is None


def test_connection_is_closed_after_errors_too(env):
    token = env.active()
    env.fail_on_begin = sqlite3.OperationalError("boom")
    assert env.heartbeat(token).status_code == 500
    env.fail_on_begin = None
    _assert_error(env.heartbeat(token, "db_version=-1"), 422, ErrorCode.INVALID_INPUT)
    assert len(env.opened) == 2 and all(c.closed for c in env.opened)


def test_missing_database_path_and_verifier_are_503(env):
    token = env.active()
    env.app.state.database_path = None
    response = env.heartbeat(token)
    assert response.status_code == 503 and response.json()["detail"]
    env.app.state.device_token_verifier = None
    assert env.heartbeat(token).status_code == 503


@pytest.mark.parametrize("code", [sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_BUSY_SNAPSHOT])
def test_db_lock_errors_become_503(env, code):
    token = env.active()
    error = sqlite3.OperationalError("database is locked")
    error.sqlite_errorcode = code
    env.fail_on_begin = error
    response = env.heartbeat(token)
    assert response.status_code == 503 and response.json()["detail"]
    assert all(c.closed for c in env.opened)


def test_heartbeat_auth_waits_only_the_short_time_for_the_db_lock(env, monkeypatch):
    """ISS-175: 인증 연결도 heartbeat 대기(0.5초)만 기다린다. 다른 라우트는 기본 연결 설정 그대로다."""
    seen: list[int] = []
    original = PerRequestDeviceTokenVerifier.authenticate

    def spy(self, token, endpoint, *, db_wait_s=None):
        seen.append(db_wait_s)
        return original(self, token, endpoint, db_wait_s=db_wait_s)

    monkeypatch.setattr(PerRequestDeviceTokenVerifier, "authenticate", spy)
    assert env.heartbeat(env.active()).status_code == 200
    assert seen == [HEARTBEAT_DB_WAIT_S]


def test_verifier_sets_busy_timeout_only_when_asked():
    connections = []

    class Conn:
        def __init__(self):
            self.executed, self.closed = [], False
            self.in_transaction = False

        def execute(self, sql, *args):
            self.executed.append(sql)
            raise RuntimeError("stop")  # 이후 단계는 보지 않는다

        def close(self):
            self.closed = True

    def connect():
        connections.append(Conn())
        return connections[-1]

    verifier = PerRequestDeviceTokenVerifier(connect)
    with pytest.raises(RuntimeError):
        verifier.authenticate("t", DeviceEndpoint.HEARTBEAT, db_wait_s=0.5)
    assert connections[0].executed == ["PRAGMA busy_timeout = 500"] and connections[0].closed


def test_db_lock_while_authenticating_heartbeat_is_503(env):
    token = env.active()

    def busy_connect():
        raise _busy_error()

    env.app.state.device_token_verifier = PerRequestDeviceTokenVerifier(busy_connect)
    response = env.heartbeat(token)
    assert response.status_code == 503 and response.json()["detail"]


def _busy_error():
    error = sqlite3.OperationalError("database is locked")
    error.sqlite_errorcode = sqlite3.SQLITE_BUSY
    return error


def test_other_operational_errors_are_500(env):
    token = env.active()
    error = sqlite3.OperationalError("disk I/O error")
    error.sqlite_errorcode = sqlite3.SQLITE_IOERR
    env.fail_on_begin = error
    assert env.heartbeat(token).status_code == 500
    error = sqlite3.OperationalError("no errorcode attribute")
    env.fail_on_begin = error
    assert env.heartbeat(token).status_code == 500


def test_non_busy_error_while_authenticating_heartbeat_is_500(env):
    """인증 연결을 여는 중의 BUSY가 아닌 오류는 503으로 숨기지 않고 500이다."""
    token = env.active()

    def broken_connect():
        error = sqlite3.OperationalError("disk I/O error")
        error.sqlite_errorcode = sqlite3.SQLITE_IOERR
        raise error

    env.app.state.device_token_verifier = PerRequestDeviceTokenVerifier(broken_connect)
    assert env.heartbeat(token).status_code == 500


def test_verifier_does_not_touch_busy_timeout_without_db_wait(env):
    executed = []

    class Spy:
        def __init__(self, inner):
            self._inner = inner

        def execute(self, sql, *args):
            executed.append(sql)
            return self._inner.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    token = env.active()
    verifier = PerRequestDeviceTokenVerifier(lambda: Spy(env._raw_connect()))
    verifier.authenticate(token, DeviceEndpoint.HEARTBEAT)
    assert not any("busy_timeout" in sql for sql in executed)
    verifier.authenticate(token, DeviceEndpoint.HEARTBEAT, db_wait_s=0.5)
    assert "PRAGMA busy_timeout = 500" in executed


def test_lock_wait_logs_at_debug_not_warning(env, caplog):
    token = env.active()
    error = sqlite3.OperationalError("database is locked")
    error.sqlite_errorcode = sqlite3.SQLITE_BUSY
    env.fail_on_begin = error
    with caplog.at_level("DEBUG", logger="ondevice_rag.server.api.device_routes"):
        assert env.heartbeat(token).status_code == 503
    records = [r for r in caplog.records if r.name == "ondevice_rag.server.api.device_routes"]
    assert records and all(r.levelname == "DEBUG" for r in records)
    assert token not in caplog.text


def test_success_leaves_no_route_log(env, caplog):
    token = env.active()
    with caplog.at_level("DEBUG", logger="ondevice_rag.server.api.device_routes"):
        assert env.heartbeat(token).status_code == 200
    assert not [r for r in caplog.records if r.name == "ondevice_rag.server.api.device_routes"]


# ---------------------------------------------------------------- 동시성

def test_concurrent_heartbeats_each_get_their_own_device(env):
    count = 8
    tokens = {}
    for index in range(count):
        device_id = f"123e4567-e89b-42d3-a456-4266141740{index:02d}"
        tokens[device_id] = (env.active(device_id=device_id, level=(index % 3) + 1, secret=f"{index}" * 64), (index % 3) + 1)
    version = env.server_version()
    results = {}
    barrier = threading.Barrier(count)

    def go(device_id, token):
        barrier.wait()
        results[device_id] = env.heartbeat(token, f"db_version={version}&applied_level=1")

    threads = [threading.Thread(target=go, args=(d, t[0])) for d, t in tokens.items()]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(results) == count
    for device_id, (_, level) in tokens.items():
        body = results[device_id].json()
        assert results[device_id].status_code == 200
        assert body["access_level"] == level and body["sync_required"] is (level != 1)
        assert env.row(device_id)["last_seen_at"] is not None


# ---------------------------------------------------------------- 단말기 ServerApiClient와의 계약 (D-11)

def _device_client(env, token):
    def forward(request: httpx.Request) -> httpx.Response:
        response = env.client.request(
            request.method, request.url.raw_path.decode("ascii"),
            headers={k: v for k, v in request.headers.items() if k.lower() != "host"},
            content=request.content,
        )
        return httpx.Response(response.status_code, headers=response.headers, content=response.content)

    return ServerApiClient("https://server.test", lambda: token, transport=httpx.MockTransport(forward))


def test_server_api_client_contract(env):
    token = env.active(level=2)
    version = env.server_version()
    with _device_client(env, token) as api:
        reply = api.heartbeat(version, 2)
        assert reply.device_status is DeviceStatus.ACTIVE and reply.sync_required is False
        assert reply.server_db_version == version and reply.access_level == 2
        unknown = api.heartbeat(version, None)                          # applied_level 생략
        assert unknown.sync_required is True
        with pytest.raises(ServerApiError) as invalid:
            api.heartbeat(-1, 2)
        assert (invalid.value.status, invalid.value.code) == (422, ErrorCode.INVALID_INPUT)
        error = sqlite3.OperationalError("database is locked")
        error.sqlite_errorcode = sqlite3.SQLITE_BUSY
        env.fail_on_begin = error
        with pytest.raises(ServerApiError) as busy:
            api.heartbeat(version, 2)
        env.fail_on_begin = None
        assert (busy.value.status, busy.value.code) == (503, None)
    with _device_client(env, "wrong-token") as api:
        with pytest.raises(ServerApiError) as rejected:
            api.heartbeat(version, 2)
        assert (rejected.value.status, rejected.value.code) == (401, ErrorCode.TOKEN_INVALID)
    with _device_client(env, None) as api:
        with pytest.raises(ServerApiError) as missing:
            api.heartbeat(version, 2)
        assert missing.value.status == 401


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
def test_create_app_serves_heartbeat(tmp_path):
    from ondevice_rag.server.main import create_app

    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "config.yaml").write_text(
        "paths:\n  data_root: var/\nserver:\n  cookie_secure: false\ningest:\n  min_chars_per_page: 20\n",
        encoding="utf-8",
    )
    db_path = tmp_path / "var" / "db" / "server.sqlite3"
    verifier = PerRequestDeviceTokenVerifier(lambda: connect_database(db_path, timeout=10.0, check_same_thread=False))
    app = create_app(config_dir=cfg, database_path=db_path, data_root=tmp_path / "var", device_token_verifier=verifier)
    with TestClient(app) as client:
        body = {"device_id": DEVICE_ID, "device_name": "단말", "reg_secret": SECRET}
        assert client.post(api_paths.DEVICE_REGISTER, json=body).status_code == 200
        conn = connect_database(db_path)
        DeviceRepository(conn).approve(DEVICE_ID, "승인", 2)
        conn.commit()
        conn.close()
        issued = client.post(api_paths.DEVICE_CREDENTIAL.format(device_id=DEVICE_ID), json={"reg_secret": SECRET})
        token = issued.json()["device_token"]
        response = client.get(
            f"{api_paths.DEVICE_HEARTBEAT}?db_version=0&applied_level=2", headers={"Authorization": f"Bearer {token}"}
        )
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        assert response.json()["device_status"] == "ACTIVE"
        assert client.get(f"{api_paths.DEVICE_HEARTBEAT}?db_version=0").status_code == 401
