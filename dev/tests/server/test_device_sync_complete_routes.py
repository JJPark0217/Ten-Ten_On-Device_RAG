"""동기화 완료 보고 API 시험 (I-11 POST /api/v1/sync/complete).

파일 DB(요청마다 연결을 새로 여는 라우트라 :memory:는 쓸 수 없다)에 실제 schema.sql을 적용하고, 라우터만 올린 앱에
실제 PerRequestDeviceTokenVerifier를 붙여 본문 검사·인증·오류 변환·연결 관리를 본다. 사전 상태는 서비스로 만든다.
단말기 ServerApiClient(D-11)와의 계약과 create_app 조립도 거친다.
"""
from __future__ import annotations

import sqlite3

import pytest

fastapi = pytest.importorskip("fastapi")
httpx = pytest.importorskip("httpx")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from ondevice_rag.device.models import ServerApiError  # noqa: E402
from ondevice_rag.device.remote.server_api_client import ServerApiClient  # noqa: E402
from ondevice_rag.ragcore.database import connect_database  # noqa: E402
from ondevice_rag.ragcore.domain import api_paths  # noqa: E402
from ondevice_rag.ragcore.domain.api_schemas import SyncCompleteRequest  # noqa: E402
from ondevice_rag.ragcore.domain.enums import ErrorCode  # noqa: E402
from ondevice_rag.server.api import device_routes  # noqa: E402
from ondevice_rag.server.api.device_routes import SYNC_REPORT_DB_WAIT_S, router  # noqa: E402
from ondevice_rag.server.devices.device_registry_service import DeviceRegistryService  # noqa: E402
from ondevice_rag.server.devices.device_token_verifier import (  # noqa: E402
    DeviceTokenInvalid,
    PerRequestDeviceTokenVerifier,
)
from ondevice_rag.server.storage.device_repository import DeviceRepository  # noqa: E402
from ondevice_rag.server.sync.db_version_ledger import DbVersionLedger  # noqa: E402

from .conftest import SCHEMA_PATH  # noqa: E402

DEVICE_ID = "123e4567-e89b-42d3-a456-426614174001"
OTHER_ID = "123e4567-e89b-42d3-a456-426614174002"
SECRET = "a" * 64


class OkVerifier:
    def verify_password(self, password: str) -> bool:
        return True


class SpyConnection:
    """연결 래퍼. 닫힘을 기록하고, 쓰기(UPDATE) 실행에서 오류를 낼 수 있다."""

    def __init__(self, inner, fail_on_begin=None):
        self._inner, self._fail_on_begin = inner, fail_on_begin
        self.closed = False
        self.in_transaction_at_close = None

    def execute(self, sql, *args):
        if self._fail_on_begin is not None and sql.strip().upper().startswith("UPDATE"):
            raise self._fail_on_begin
        return self._inner.execute(sql, *args)

    def close(self):
        self.closed = True
        self.in_transaction_at_close = self._inner.in_transaction
        self._inner.close()

    def __getattr__(self, name):
        return getattr(self._inner, name)


class Env:
    def __init__(self, db_path, monkeypatch):
        self.db_path = db_path
        self.opened: list[SpyConnection] = []
        self.timeouts: list[float] = []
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
            return tuple(conn.execute("SELECT * FROM devices WHERE device_id=?", (device_id,)).fetchone())
        finally:
            conn.close()

    def record(self, device_id=DEVICE_ID):
        conn = self._raw_connect()
        try:
            return DeviceRepository(conn).get(device_id)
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

    def suspended_with_wipe(self, level=2):
        """동기화를 기록한 뒤 사용 중지해 삭제 지시(wipe_required=1, wipe_seq=1)를 만든 단말기의 토큰."""
        token = self.active(level=level)
        self.service(lambda s: s.record_sync_complete(DEVICE_ID, db_version=1, applied_level=level))
        self.service(lambda s: s.suspend(DEVICE_ID, "pw"))
        return token

    def post(self, token, body=None, **kwargs):
        headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
        return self.client.post(api_paths.SYNC_COMPLETE, json=body, headers=headers, **kwargs)


@pytest.fixture
def env(tmp_path, monkeypatch):
    db_path = tmp_path / "server.sqlite3"
    conn = connect_database(db_path)
    conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    conn.close()
    return Env(db_path, monkeypatch)


def sync_body(**overrides):
    body = {"db_version": 3, "applied_level": 2, "doc_count": 10}
    body.update(overrides)
    return body


def wipe_body(seq=1, **overrides):
    body = {"db_version": 0, "applied_level": None, "doc_count": 0, "wiped": True, "wipe_seq": seq}
    body.update(overrides)
    return body


def _assert_error(response, status, code):
    assert response.status_code == status, response.text
    body = response.json()
    assert body["code"] == code.value
    assert isinstance(body["message"], str) and body["message"]
    return body["message"]


def _busy(code=sqlite3.SQLITE_BUSY):
    error = sqlite3.OperationalError("database is locked")
    error.sqlite_errorcode = code
    return error


# ---------------------------------------------------------------- 정상 기록

def test_sync_report_is_recorded_and_returns_204_without_body(env):
    token = env.active(level=2)
    before = env.record()
    assert before.applied_level is None and before.synced_db_version is None and before.synced_at is None
    response = env.post(token, sync_body(db_version=5, applied_level=2))
    assert response.status_code == 204 and response.content == b""
    after = env.record()
    assert (after.applied_level, after.synced_db_version) == (2, 5)
    assert after.synced_at is not None
    assert (after.status, after.access_level, after.wipe_required, after.wipe_seq) == (
        before.status, before.access_level, before.wipe_required, before.wipe_seq)
    assert after.reg_secret_hash == before.reg_secret_hash and after.device_token_hash == before.device_token_hash and after.last_seen_at == before.last_seen_at


def test_applied_level_above_access_level_is_kept_as_pending_downgrade(env):
    token = env.active(level=3)
    env.service(lambda s: s.change_access_level(DEVICE_ID, 1, "pw"))
    assert env.post(token, sync_body(applied_level=3)).status_code == 204
    record = env.record()
    assert record.access_level == 1 and record.applied_level == 3


def test_applied_level_none_is_recorded_as_null(env):
    token = env.active(level=2)
    env.service(lambda s: s.record_sync_complete(DEVICE_ID, db_version=1, applied_level=2))
    assert env.post(token, sync_body(applied_level=None)).status_code == 204
    assert env.record().applied_level is None


def test_doc_count_is_accepted_but_not_stored(env):
    token = env.active()
    rows = []
    for count in (0, -5, 10 ** 12):
        assert env.post(token, sync_body(doc_count=count)).status_code == 204
        row = list(env.row())
        row[env_synced_at_index(env)] = None                # 수신 시각만 다를 수 있다
        rows.append(row)
    assert rows[0] == rows[1] == rows[2]
    assert env.record().synced_db_version == 3


def env_synced_at_index(env):
    conn = env._raw_connect()
    try:
        return [d[1] for d in conn.execute("PRAGMA table_info(devices)").fetchall()].index("synced_at")
    finally:
        conn.close()


def test_other_devices_are_untouched(env):
    token = env.active()
    env.active(device_id=OTHER_ID, secret="b" * 64)
    other_before = env.row(OTHER_ID)
    assert env.post(token, sync_body()).status_code == 204
    assert env.row(OTHER_ID) == other_before


# ---------------------------------------------------------------- 전체 삭제 완료 보고

def test_wipe_report_clears_wipe_required_and_sync_record(env):
    token = env.suspended_with_wipe()
    before = env.record()
    assert before.wipe_required and before.wipe_seq == 1 and before.applied_level == 2
    response = env.post(token, wipe_body(seq=1))
    assert response.status_code == 204 and response.content == b""
    after = env.record()
    assert after.wipe_required is False or after.wipe_required == 0
    assert after.applied_level is None and after.synced_db_version is None
    assert after.wipe_seq == 1 and after.status == before.status


@pytest.mark.parametrize("seq", [2, 5])
def test_wipe_report_with_wrong_seq_is_ignored_with_204(env, seq):
    token = env.suspended_with_wipe()
    before = env.row()
    assert env.post(token, wipe_body(seq=seq)).status_code == 204
    assert env.row() == before


def test_duplicate_wipe_report_is_ignored_with_204(env):
    token = env.suspended_with_wipe()
    assert env.post(token, wipe_body(seq=1)).status_code == 204
    after_first = env.row()
    assert env.post(token, wipe_body(seq=1)).status_code == 204
    assert env.row() == after_first


def test_wipe_report_without_wipe_instruction_is_ignored(env):
    token = env.active()
    before = env.row()
    assert env.post(token, wipe_body(seq=1)).status_code == 204
    assert env.row() == before


def test_wipe_report_is_accepted_after_reapproval(env):
    token = env.suspended_with_wipe()
    env.service(lambda s: s.approve(DEVICE_ID, "승인", 2, "pw"))
    assert env.record().wipe_required
    assert env.post(token, wipe_body(seq=1)).status_code == 204
    assert not env.record().wipe_required


def test_wipe_report_ignores_out_of_range_db_version_and_level(env):
    token = env.suspended_with_wipe()
    assert env.post(token, wipe_body(seq=1, db_version=-7, applied_level=99)).status_code == 204
    assert not env.record().wipe_required


# ---------------------------------------------------------------- 무시되는 동기화 보고

def test_sync_report_while_wipe_pending_is_ignored(env):
    token = env.active()
    env.service(lambda s: s.record_sync_complete(DEVICE_ID, db_version=1, applied_level=2))
    env.service(lambda s: s.suspend(DEVICE_ID, "pw"))
    env.service(lambda s: s.approve(DEVICE_ID, "승인", 2, "pw"))   # ACTIVE지만 삭제 지시가 남음
    before = env.row()
    assert env.post(token, sync_body(db_version=9)).status_code == 204
    assert env.row() == before


def test_suspended_device_sync_report_is_403_and_wipe_report_is_allowed(env):
    token = env.suspended_with_wipe()
    before = env.row()
    message = _assert_error(env.post(token, sync_body()), 403, ErrorCode.DEVICE_SUSPENDED)
    assert token not in message
    assert env.row() == before
    assert env.post(token, wipe_body(seq=1)).status_code == 204


# ---------------------------------------------------------------- 인증

def test_missing_and_wrong_tokens_get_401_and_change_nothing(env):
    env.active()
    before = env.row()
    for token in (None, "not-a-token", "x" * 43):
        _assert_error(env.post(token, sync_body()), 401, ErrorCode.TOKEN_INVALID)
        _assert_error(env.post(token, wipe_body()), 401, ErrorCode.TOKEN_INVALID)
    response = env.client.post(api_paths.SYNC_COMPLETE, json=sync_body(), headers={"Authorization": "Basic abc"})
    _assert_error(response, 401, ErrorCode.TOKEN_INVALID)
    assert env.row() == before


def test_pending_device_has_no_token_so_401(env):
    env.service(lambda s: s.request_registration(DEVICE_ID, "단말", SECRET))
    _assert_error(env.post("anything", sync_body()), 401, ErrorCode.TOKEN_INVALID)


def test_endpoint_follows_wiped_flag(env):
    seen = []

    class Spy:
        def authenticate(self, token, endpoint):
            seen.append(endpoint)
            raise DeviceTokenInvalid()

    env.app.state.device_token_verifier = Spy()
    env.post("t", sync_body())
    env.post("t", wipe_body())
    assert [e.value for e in seen] == ["SYNC_REPORT", "WIPE_REPORT"]


def test_other_device_token_cannot_report_for_another_device(env):
    token = env.active()
    env.active(device_id=OTHER_ID, secret="b" * 64)
    other_before = env.row(OTHER_ID)
    assert env.post(token, sync_body(db_version=7)).status_code == 204
    assert env.row(OTHER_ID) == other_before
    assert env.record().synced_db_version == 7


# ---------------------------------------------------------------- 본문 검사(422)

BAD_BODIES = [
    None,
    {},
    {"applied_level": 2, "doc_count": 1},                                   # db_version 없음
    {"db_version": 1, "doc_count": 1},                                      # applied_level 없음
    {"db_version": 1, "applied_level": 2},                                  # doc_count 없음
    {"db_version": "x", "applied_level": 2, "doc_count": 1},
    {"db_version": 1, "applied_level": "x", "doc_count": 1},
    {"db_version": 1, "applied_level": 2, "doc_count": 1, "extra": 1},      # 모르는 필드
    {"db_version": 1, "applied_level": 2, "doc_count": 1, "wiped": True},   # wipe_seq 없음
    {"db_version": 1, "applied_level": 2, "doc_count": 1, "wipe_seq": 1},   # wiped=false에 wipe_seq
    {"db_version": 0, "applied_level": None, "doc_count": 0, "wiped": True, "wipe_seq": 0},
    {"db_version": 0, "applied_level": None, "doc_count": 0, "wiped": "maybe", "wipe_seq": 1},
    [],
    "text",
]


@pytest.mark.parametrize("body", BAD_BODIES, ids=range(len(BAD_BODIES)))
def test_malformed_body_is_422_and_changes_nothing(env, body):
    token = env.active()
    before = env.row()
    opened = len(env.opened)
    _assert_error(env.post(token, body), 422, ErrorCode.INVALID_INPUT)
    assert env.row() == before and len(env.opened) == opened


def test_non_json_body_is_rejected_with_422(env):
    token = env.active()
    response = env.client.post(
        api_paths.SYNC_COMPLETE, content=b"not json", headers={"Authorization": f"Bearer {token}"}
    )
    assert response.status_code == 422


SERVICE_RANGE_ERRORS = [
    sync_body(db_version=-1),
    sync_body(db_version=2 ** 63),
    sync_body(applied_level=0),
    sync_body(applied_level=4),
    sync_body(applied_level=-1),
    wipe_body(seq=2 ** 63),
]


@pytest.mark.parametrize("body", SERVICE_RANGE_ERRORS, ids=range(len(SERVICE_RANGE_ERRORS)))
def test_service_range_errors_are_422_and_change_nothing(env, body):
    token = env.suspended_with_wipe() if body.get("wiped") else env.active()
    before = env.row()
    message = _assert_error(env.post(token, body), 422, ErrorCode.INVALID_INPUT)
    assert token not in message
    assert env.row() == before
    assert all(c.closed for c in env.opened)


def test_body_is_checked_before_authentication_so_both_wrong_gives_422(env):
    """문서화된 한계: 토큰도 틀리고 본문도 틀리면 401이 아니라 422가 먼저 나간다."""
    env.active()
    _assert_error(env.post("wrong-token", {"db_version": "x"}), 422, ErrorCode.INVALID_INPUT)
    _assert_error(env.post(None, None), 422, ErrorCode.INVALID_INPUT)
    _assert_error(env.post("wrong-token", sync_body()), 401, ErrorCode.TOKEN_INVALID)


# ---------------------------------------------------------------- 연결·DB 오류

def test_each_request_opens_and_closes_its_own_connection(env):
    token = env.active()
    for _ in range(3):
        assert env.post(token, sync_body()).status_code == 204
    assert len(env.opened) == 3 and len({id(c) for c in env.opened}) == 3
    assert all(c.closed and c.in_transaction_at_close is False for c in env.opened)


def test_ignored_report_leaves_no_open_transaction(env):
    token = env.suspended_with_wipe()
    assert env.post(token, wipe_body(seq=9)).status_code == 204
    assert [c.in_transaction_at_close for c in env.opened] == [False]


def test_route_waits_shorter_than_the_device_timeout(env):
    token = env.active()
    assert env.post(token, sync_body()).status_code == 204
    assert env.timeouts == [SYNC_REPORT_DB_WAIT_S] and SYNC_REPORT_DB_WAIT_S == 5.0


@pytest.mark.parametrize("code", [sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_BUSY_SNAPSHOT])
def test_db_lock_errors_become_503_and_connection_is_closed(env, code):
    token = env.active()
    before = env.row()
    env.fail_on_begin = _busy(code)
    response = env.post(token, sync_body())
    assert response.status_code == 503 and response.json()["detail"]
    assert all(c.closed for c in env.opened) and env.opened
    env.fail_on_begin = None
    assert env.row() == before
    assert env.post(token, sync_body()).status_code == 204     # 잠금이 풀리면 같은 보고가 받아들여진다


def test_busy_while_opening_the_connection_is_503_and_other_errors_are_500(env):
    token = env.active()
    env.fail_on_connect = _busy()
    response = env.post(token, sync_body())
    assert response.status_code == 503 and response.json()["detail"]
    env.fail_on_connect = sqlite3.OperationalError("unable to open database file")
    assert env.post(token, sync_body()).status_code == 500


def test_other_operational_errors_are_500_and_connection_is_closed(env):
    token = env.active()
    error = sqlite3.OperationalError("disk I/O error")
    error.sqlite_errorcode = sqlite3.SQLITE_IOERR
    env.fail_on_begin = error
    assert env.post(token, sync_body()).status_code == 500
    env.fail_on_begin = sqlite3.OperationalError("no errorcode attribute")
    assert env.post(token, sync_body()).status_code == 500
    assert len(env.opened) == 2 and all(c.closed for c in env.opened)


def test_write_lock_held_elsewhere_gives_503_after_waiting(env, monkeypatch):
    token = env.active()
    monkeypatch.setattr(device_routes, "SYNC_REPORT_DB_WAIT_S", 0.05)
    holder = sqlite3.connect(str(env.db_path), isolation_level=None, timeout=0, check_same_thread=False)
    holder.execute("BEGIN IMMEDIATE")
    try:
        response = env.post(token, sync_body())
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert response.status_code == 503 and response.json()["detail"]
    assert env.record().synced_db_version is None
    assert env.post(token, sync_body()).status_code == 204


def test_missing_database_path_and_verifier_are_503(env):
    token = env.active()
    env.app.state.database_path = None
    response = env.post(token, sync_body())
    assert response.status_code == 503 and response.json()["detail"]
    env.app.state.device_token_verifier = None
    assert env.post(token, sync_body()).status_code == 503


# ---------------------------------------------------------------- 로그

def test_logs_contain_no_token_and_ignored_reports_leave_no_info(env, caplog):
    token = env.active()
    with caplog.at_level("DEBUG"):
        assert env.post(token, sync_body()).status_code == 204
    assert token not in caplog.text and SECRET not in caplog.text
    assert any(r.levelname == "INFO" and "동기화 완료 보고" in r.getMessage() for r in caplog.records)
    caplog.clear()
    with caplog.at_level("DEBUG"):
        wipe_token = env.active(device_id=OTHER_ID, secret="b" * 64)
        env.post(wipe_token, wipe_body(seq=1))         # 삭제 지시가 없어 무시
    assert not [r for r in caplog.records if r.levelname in ("INFO", "WARNING") and "동기화 완료 보고" in r.getMessage()]


def test_lock_wait_logs_warning_without_secrets(env, caplog):
    token = env.active()
    env.fail_on_begin = _busy()
    with caplog.at_level("DEBUG", logger="ondevice_rag.server.api.device_routes"):
        assert env.post(token, sync_body()).status_code == 503
    assert token not in caplog.text
    assert [r for r in caplog.records if r.name == "ondevice_rag.server.api.device_routes"]


# ---------------------------------------------------------------- 라우트 등록

def test_route_is_post_only_and_not_in_the_open_body_limited_router():
    routes = [r for r in device_routes._json_router.routes if getattr(r, "path", None) == api_paths.SYNC_COMPLETE]
    assert len(routes) == 1
    assert routes[0].methods == {"POST"} and routes[0].status_code == 204
    assert type(routes[0]).__name__ == "_JsonBodyRoute"       # 본문을 직접 읽는 라우트이고 _BoundedBodyRoute(16KiB 상한)가 아니다


def test_large_authenticated_body_is_not_cut_off_by_open_route_limit(env):
    token = env.active()
    body = sync_body(doc_count=1)
    body["padding"] = "x" * (device_routes.MAX_OPEN_BODY_BYTES + 10)
    assert env.post(token, body).status_code == 422          # 413이 아니라 모르는 필드 422


# ---------------------------------------------------------------- 단말기 ServerApiClient와의 계약 (D-11~14)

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
    with _device_client(env, token) as api:
        api.report_sync_complete(SyncCompleteRequest(db_version=8, applied_level=2, doc_count=10))
        assert (env.record().synced_db_version, env.record().applied_level) == (8, 2)
        api.report_sync_complete(SyncCompleteRequest(db_version=9, applied_level=None, doc_count=0))
        assert env.record().synced_db_version == 9 and env.record().applied_level is None
        env.fail_on_begin = _busy()
        with pytest.raises(ServerApiError) as busy:
            api.report_sync_complete(SyncCompleteRequest(db_version=1, applied_level=1, doc_count=1))
        env.fail_on_begin = None
        assert (busy.value.status, busy.value.code) == (503, None)
        with pytest.raises(ServerApiError) as invalid:
            api.report_sync_complete(SyncCompleteRequest(db_version=-1, applied_level=1, doc_count=1))
        assert (invalid.value.status, invalid.value.code) == (422, ErrorCode.INVALID_INPUT)
    with _device_client(env, "wrong-token") as api:
        with pytest.raises(ServerApiError) as rejected:
            api.report_sync_complete(SyncCompleteRequest(db_version=1, applied_level=1, doc_count=1))
        assert (rejected.value.status, rejected.value.code) == (401, ErrorCode.TOKEN_INVALID)


def test_server_api_client_wipe_report_contract(env):
    token = env.suspended_with_wipe()
    with _device_client(env, token) as api:
        with pytest.raises(ServerApiError) as suspended:
            api.report_sync_complete(SyncCompleteRequest(db_version=1, applied_level=1, doc_count=1))
        assert (suspended.value.status, suspended.value.code) == (403, ErrorCode.DEVICE_SUSPENDED)
        api.report_sync_complete(
            SyncCompleteRequest(db_version=0, applied_level=None, doc_count=0, wiped=True, wipe_seq=1)
        )
    assert not env.record().wipe_required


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
def test_create_app_serves_sync_complete(tmp_path):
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
        headers = {"Authorization": f"Bearer {token}"}
        response = client.post(api_paths.SYNC_COMPLETE, json=sync_body(db_version=4, applied_level=2), headers=headers)
        assert response.status_code == 204
        conn = connect_database(db_path)
        record = DeviceRepository(conn).get(DEVICE_ID)
        conn.close()
        assert (record.synced_db_version, record.applied_level) == (4, 2)
        assert client.post(api_paths.SYNC_COMPLETE, json=sync_body()).status_code == 401


# ---------------------------------------------------------------- 응답 문구(변이 시험 보강)

def test_body_422_message_names_the_field_but_never_echoes_the_input(env):
    token = env.active()
    secret_text = "SECRET-INPUT-VALUE"
    response = env.post(token, {"db_version": secret_text, "applied_level": 2, "doc_count": 1})
    message = _assert_error(response, 422, ErrorCode.INVALID_INPUT)
    assert "db_version" in message and secret_text not in message and secret_text not in response.text


def test_service_value_error_message_is_passed_through_without_the_input(env):
    active = env.active(device_id=OTHER_ID, secret="b" * 64)
    message = _assert_error(env.post(active, sync_body(applied_level=4)), 422, ErrorCode.INVALID_INPUT)
    assert "applied_level" in message and message != "요청 본문이 올바르지 않습니다."
    suspended = env.suspended_with_wipe()
    message = _assert_error(env.post(suspended, wipe_body(seq=2 ** 63)), 422, ErrorCode.INVALID_INPUT)
    assert "wipe_seq" in message and str(2 ** 63) not in message


def test_503_detail_text_and_204_has_no_cache_header(env):
    token = env.active()
    env.fail_on_begin = _busy()
    assert env.post(token, sync_body()).json() == {"detail": "서버가 바빠 동기화 완료 보고를 처리하지 못했습니다."}
    env.app.state.database_path = None
    assert env.post(token, sync_body()).json() == {"detail": "서버 DB가 준비되지 않았습니다."}
    env.app.state.database_path = env.db_path
    env.fail_on_begin = None
    response = env.post(token, sync_body())
    assert response.status_code == 204 and "cache-control" not in response.headers
