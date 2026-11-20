"""동기화 계획 API 시험 (I-08 POST /api/v1/sync/plan).

파일 DB에 실제 schema.sql을 적용하고, 라우터만 올린 앱에 실제 PerRequestDeviceTokenVerifier를 붙여 인증·본문 검사·
오류 변환·연결 관리를 본다. 계획 계산 자체(S-33)는 test_sync_planner.py가 맡고 여기서는 라우트가 정하는 것만 본다.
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

from ondevice_rag.device.models import DeviceRejected, ServerApiError  # noqa: E402
from ondevice_rag.device.remote.server_api_client import ServerApiClient  # noqa: E402
from ondevice_rag.ragcore.database import connect_database  # noqa: E402
from ondevice_rag.ragcore.domain import api_paths  # noqa: E402
from ondevice_rag.ragcore.domain.api_schemas import SyncCompleteRequest, SyncPlanRequest  # noqa: E402
from ondevice_rag.ragcore.domain.enums import ErrorCode  # noqa: E402
from ondevice_rag.server.api import device_auth, device_routes  # noqa: E402
from ondevice_rag.server.api.device_routes import SYNC_PLAN_DB_WAIT_S, router  # noqa: E402
from ondevice_rag.server.devices.device_registry_service import DeviceNotRegistered, DeviceRegistryService  # noqa: E402
from ondevice_rag.server.devices.device_token_verifier import (  # noqa: E402
    DeviceSuspended,
    PerRequestDeviceTokenVerifier,
)
from ondevice_rag.server.storage.device_repository import DeviceRepository  # noqa: E402
from ondevice_rag.server.storage.server_settings_repository import ServerSettingsRepository  # noqa: E402
from ondevice_rag.server.sync import sync_planner  # noqa: E402
from ondevice_rag.server.sync.db_version_ledger import DbVersionLedger  # noqa: E402
from ondevice_rag.server.sync.sync_planner import SyncPlanner, SyncPlanUnavailable  # noqa: E402

from .conftest import SCHEMA_PATH  # noqa: E402

DEVICE_ID = "123e4567-e89b-42d3-a456-426614174001"
OTHER_ID = "123e4567-e89b-42d3-a456-426614174002"
SECRET = "a" * 64
MODEL = "multilingual-e5-small"
PLAN_FIELDS = {"target_db_version", "full_resync", "applied_level", "add", "remove", "rules"}
SUSPENDED_MESSAGE = device_auth._AUTH_ERROR_MESSAGES[ErrorCode.DEVICE_SUSPENDED]
TOKEN_REJECT_MESSAGE = device_auth._AUTH_ERROR_MESSAGES[ErrorCode.TOKEN_INVALID]


class OkVerifier:
    def verify_password(self, password: str) -> bool:
        return True


class SpyConnection:
    """연결 래퍼. 닫힘을 기록하고, 읽기 트랜잭션 시작(BEGIN)에서 오류를 낼 수 있다."""

    def __init__(self, inner, fail_on_begin=None):
        self._inner, self._fail_on_begin = inner, fail_on_begin
        self.closed = False
        self.in_transaction_at_close = None

    def execute(self, sql, *args):
        if self._fail_on_begin is not None and sql.strip().upper() == "BEGIN":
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

    def run(self, action):
        conn = self._raw_connect()
        try:
            result = action(conn)
            conn.commit()
            return result
        finally:
            conn.close()

    def service(self, action):
        return self.run(lambda conn: action(DeviceRegistryService(conn, admin_verifier=OkVerifier())))

    def active(self, device_id=DEVICE_ID, level=2, secret=SECRET):
        def build(service):
            service.request_registration(device_id, "단말", secret)
            service.approve(device_id, "승인", level, "pw")
            return service.issue_credential(device_id, secret).device_token

        return self.service(build)

    def setting(self, key, value):
        self.run(lambda conn: ServerSettingsRepository(conn).set(key, value))

    def doc(self, level=1, name=None, version="1", chunks=3):
        def insert(conn):
            n = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
            cur = conn.execute(
                """INSERT INTO documents(doc_name, version, access_level, status, chunk_count, original_path, file_hash,
                   uploaded_at) VALUES (?, ?, ?, 'REGISTERED', ?, 'p', 'h', '2026-01-01T00:00:00')""",
                (name or f"문서{n}", version, level, chunks),
            )
            DbVersionLedger.bump(conn, "DOC_ADDED", doc_id=cur.lastrowid)
            return cur.lastrowid

        return self.run(insert)

    def server_version(self):
        return self.run(DbVersionLedger.current_version)

    def snapshot(self):
        conn = self._raw_connect()
        try:
            return {
                table: [tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()]
                for table in ("devices", "documents", "db_versions", "server_settings")
            }
        finally:
            conn.close()

    def plan(self, token, body=None, **kwargs):
        headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
        payload = _body() if body is None else body
        if isinstance(payload, (bytes, str)):
            return self.client.post(api_paths.SYNC_PLAN, content=payload, headers=headers, **kwargs)
        return self.client.post(api_paths.SYNC_PLAN, json=payload, headers=headers, **kwargs)


def _body(doc_ids=(), db_version=0, applied_level=2, rules_version=None, model=MODEL, damaged=False):
    return {"db_version": db_version, "doc_ids": list(doc_ids), "applied_level": applied_level,
            "rules_version": rules_version, "embedding_model_id": model, "catalog_damaged": damaged}


@pytest.fixture
def env(tmp_path, monkeypatch):
    db_path = tmp_path / "server.sqlite3"
    conn = connect_database(db_path)
    conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    conn.close()
    e = Env(db_path, monkeypatch)
    e.setting("embedding_model_id", MODEL)
    return e


def _assert_error(response, status, code):
    assert response.status_code == status, response.text
    body = response.json()
    assert body["code"] == code.value
    assert isinstance(body["message"], str) and body["message"]
    return body["message"]


def _assert_detail_503(response):
    assert response.status_code == 503, response.text
    body = response.json()
    assert body["detail"] and "code" not in body


# ---------------------------------------------------------------- 정상 응답

def test_incremental_plan_reply(env):
    token = env.active(level=2)
    d1, d2, d3 = env.doc(1, "가"), env.doc(2, "나"), env.doc(3, "다")      # 3은 등급 초과
    version = env.server_version()
    response = env.plan(token, _body(doc_ids=[d1], db_version=version - 2))
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert set(body) == PLAN_FIELDS
    assert body["full_resync"] is False and body["remove"] == [] and body["rules"] is None
    assert body["target_db_version"] == version and body["applied_level"] == 2
    assert [d["doc_id"] for d in body["add"]] == [d2]
    assert body["add"][0] == {"doc_id": d2, "doc_name": "나", "version": "1", "access_level": 2, "chunk_count": 3}
    assert d3 not in [d["doc_id"] for d in body["add"]]


def test_remove_and_downgrade_through_route(env):
    token = env.active(level=1)
    d1 = env.doc(1)
    env.doc(2)
    response = env.plan(token, _body(doc_ids=[d1, 999], applied_level=3))
    body = response.json()
    assert body["full_resync"] is False and body["remove"] == [999] and body["add"] == []
    assert body["applied_level"] == 1            # 보고값이 아니라 현재 등급


@pytest.mark.parametrize("override", [{"model": "other-model"}, {"damaged": True}, {"doc_ids": []}])
def test_full_resync_replies_have_empty_remove(env, override):
    token = env.active(level=2)
    d1 = env.doc(1)
    env.doc(2)
    args = {"doc_ids": [d1, 999], **override}
    body = env.plan(token, _body(**args)).json()
    assert body["full_resync"] is True and body["remove"] == [] and len(body["add"]) == 2


def test_rules_reference_when_server_version_differs(env):
    token = env.active()
    d1 = env.doc(1)
    env.setting("rules_version", "6")
    assert env.plan(token, _body(doc_ids=[d1], rules_version=5)).json()["rules"] == {"version": 6}
    assert env.plan(token, _body(doc_ids=[d1], rules_version=6)).json()["rules"] is None


# ---------------------------------------------------------------- 인증

@pytest.mark.parametrize("header", [None, "Basic abc", "Bearer", "Bearer wrong-token"])
def test_missing_and_wrong_tokens_get_401(env, header):
    env.active()
    before = env.snapshot()
    headers = {"Authorization": header} if header else {}
    response = env.client.post(api_paths.SYNC_PLAN, json=_body(), headers=headers)
    _assert_error(response, 401, ErrorCode.TOKEN_INVALID)
    assert env.snapshot() == before and env.opened == []


def test_pending_device_has_no_token_so_401(env):
    env.service(lambda s: s.request_registration(DEVICE_ID, "단말", SECRET))
    _assert_error(env.plan("anything"), 401, ErrorCode.TOKEN_INVALID)


def test_suspended_token_gets_403_with_code(env):
    token = env.active()
    env.service(lambda s: s.suspend(DEVICE_ID, "pw"))
    before = env.snapshot()
    message = _assert_error(env.plan(token), 403, ErrorCode.DEVICE_SUSPENDED)
    assert message == SUSPENDED_MESSAGE
    assert env.snapshot() == before and env.opened == []


def test_missing_verifier_is_503_detail(env):
    env.app.state.device_token_verifier = None
    _assert_detail_503(env.plan("token"))


def test_authentication_comes_before_body_validation(env):
    env.active()
    _assert_error(env.client.post(api_paths.SYNC_PLAN, json={"junk": 1}), 401, ErrorCode.TOKEN_INVALID)
    _assert_error(env.client.post(api_paths.SYNC_PLAN, content=b"{broken"), 401, ErrorCode.TOKEN_INVALID)
    # FastAPI 판과 무관하게(0.115는 본문을 먼저 해석했다, ISS-165 ②) 깨진 JSON·JSON 아닌 본문도 인증이 먼저다
    broken = {"content": b"{broken", "headers": {"content-type": "application/json"}}
    _assert_error(env.client.post(api_paths.SYNC_PLAN, **broken), 401, ErrorCode.TOKEN_INVALID)
    _assert_error(env.client.post(api_paths.SYNC_PLAN, content=bytes([0xFF, 0xFE]), headers=broken["headers"]),
                  401, ErrorCode.TOKEN_INVALID)
    _assert_error(env.client.post(api_paths.QUERIES, **broken), 401, ErrorCode.TOKEN_INVALID)


def test_missing_database_path_is_503(env):
    token = env.active()
    env.app.state.database_path = None
    _assert_detail_503(env.plan(token))


# ---------------------------------------------------------------- 인증 뒤 상태 변화

def _authenticate_then(env, monkeypatch, action):
    """인증이 끝난 뒤 plan_for가 레코드를 읽기 직전에 action을 한 번 실행한다."""
    original = sync_planner.SyncPlanner.plan_for

    def wrapped(self, device, report):
        action()
        return original(self, device, report)

    monkeypatch.setattr(sync_planner.SyncPlanner, "plan_for", wrapped)


def test_device_removed_after_authentication_gets_401_not_404(env, monkeypatch):
    token = env.active()
    _authenticate_then(env, monkeypatch, lambda: env.run(
        lambda c: c.execute("DELETE FROM devices WHERE device_id=?", (DEVICE_ID,))))
    message = _assert_error(env.plan(token), 401, ErrorCode.TOKEN_INVALID)
    assert message == TOKEN_REJECT_MESSAGE


def test_device_suspended_after_authentication_gets_403(env, monkeypatch):
    token = env.active()
    _authenticate_then(env, monkeypatch, lambda: env.service(lambda s: s.suspend(DEVICE_ID, "pw")))
    message = _assert_error(env.plan(token), 403, ErrorCode.DEVICE_SUSPENDED)
    assert message == SUSPENDED_MESSAGE


def test_suspended_helper_matches_authenticator_message():
    response = device_auth.device_suspended_response()
    assert response.status_code == 403
    assert response.body == device_auth._auth_error(ErrorCode.DEVICE_SUSPENDED).body


# ---------------------------------------------------------------- 본문

@pytest.mark.parametrize("body", [
    {},
    {"db_version": 0},
    {**_body(), "extra": 1},
    {**_body(), "db_version": "x"},
    {**_body(), "doc_ids": "1,2"},
    {**_body(), "embedding_model_id": None},
    {**_body(), "catalog_damaged": "maybe"},
    None,
    [],
])
def test_bad_body_is_422_without_opening_a_connection(env, body):
    token = env.active()
    response = env.client.post(api_paths.SYNC_PLAN, json=body, headers={"Authorization": f"Bearer {token}"})
    _assert_error(response, 422, ErrorCode.INVALID_INPUT)
    assert env.opened == []


def test_very_deeply_nested_json_is_401_without_token_and_422_with_it(env):
    """깊은 중첩은 json.loads가 RecursionError를 낸다. 인증 전에 500이 되지 않고 인증이 먼저다."""
    token = env.active()
    deep = b"[" * 200_000
    headers = {"content-type": "application/json"}
    _assert_error(env.client.post(api_paths.SYNC_PLAN, content=deep, headers=headers), 401, ErrorCode.TOKEN_INVALID)
    response = env.client.post(api_paths.SYNC_PLAN, content=deep, headers={**headers, "Authorization": f"Bearer {token}"})
    _assert_error(response, 422, ErrorCode.INVALID_INPUT)


def test_json_suffix_media_type_must_be_application(env):
    token = env.active()
    body = b'{"db_version": 0, "doc_ids": [], "applied_level": 2, "rules_version": null, "embedding_model_id": "m"}'
    auth = {"Authorization": f"Bearer {token}"}

    def post(content_type):
        return env.client.post(api_paths.SYNC_PLAN, content=body, headers={**auth, "content-type": content_type})

    baseline = post("application/json")
    assert baseline.status_code != 422                      # 이 본문은 형식상 올바르다
    assert post("application/foo+json").status_code == baseline.status_code
    _assert_error(post("text/foo+json"), 422, ErrorCode.INVALID_INPUT)


def test_non_json_body_is_422(env):
    token = env.active()
    response = env.plan(token, b"{broken")
    assert response.status_code == 422
    assert env.opened == []


@pytest.mark.parametrize("override", [
    {"db_version": -5}, {"db_version": 10**12}, {"applied_level": 0}, {"applied_level": 99}, {"applied_level": None},
    {"doc_ids": [3, 3, -1, 999]},
])
def test_odd_values_are_not_errors(env, override):
    token = env.active()
    env.doc(1)
    response = env.plan(token, {**_body(), **override})
    assert response.status_code == 200, response.text
    assert response.json()["applied_level"] == 2


# ---------------------------------------------------------------- 서버 쪽 오류

@pytest.mark.parametrize("value", [None, "", "   "])
def test_missing_embedding_setting_is_503_detail(env, value, caplog):
    token = env.active()
    env.doc(1)
    if value is None:
        env.run(lambda c: c.execute("DELETE FROM server_settings WHERE key='embedding_model_id'"))
    else:
        env.setting("embedding_model_id", value)
    before = env.snapshot()
    with caplog.at_level(logging.WARNING, logger="ondevice_rag.server.api.device_routes"):
        response = env.plan(token)
    _assert_detail_503(response)
    assert env.snapshot() == before
    assert [r for r in caplog.records if r.levelno == logging.WARNING]


def _busy():
    error = sqlite3.OperationalError("database is locked")
    error.sqlite_errorcode = sqlite3.SQLITE_BUSY
    return error


def test_busy_on_connect_and_in_plan_are_503_other_errors_500(env, monkeypatch):
    token = env.active()
    env.fail_on_connect = _busy()
    _assert_detail_503(env.plan(token))
    env.fail_on_connect = sqlite3.OperationalError("unable to open database file")
    assert env.plan(token).status_code == 500
    env.fail_on_connect = None
    env.fail_on_begin = _busy()
    _assert_detail_503(env.plan(token))
    env.fail_on_begin = sqlite3.OperationalError("disk I/O error")
    assert env.plan(token).status_code == 500


def test_write_lock_elsewhere_does_not_block_the_read(env):
    token = env.active()
    env.doc(1)
    holder = env._raw_connect()
    holder.execute("BEGIN IMMEDIATE")
    try:
        started = time.monotonic()
        response = env.plan(token)
        assert response.status_code == 200
        assert time.monotonic() - started < SYNC_PLAN_DB_WAIT_S
    finally:
        holder.rollback()
        holder.close()


def test_route_connects_with_configured_wait_below_device_timeout(env):
    token = env.active()
    assert env.plan(token).status_code == 200
    assert env.timeouts == [SYNC_PLAN_DB_WAIT_S] and SYNC_PLAN_DB_WAIT_S < 10.0


@pytest.mark.parametrize("error", [
    RuntimeError("계약 위반"), ValueError("등급 이상"), KeyError("x"),
])
def test_planner_internal_errors_are_500_not_422(env, monkeypatch, error, caplog):
    token = env.active()

    def boom(self, device, report):
        raise error

    monkeypatch.setattr(SyncPlanner, "plan_for", boom)
    with caplog.at_level(logging.ERROR, logger="ondevice_rag.server.api.device_routes"):
        response = env.plan(token)
    assert response.status_code == 500
    assert "code" not in (response.json() if response.headers.get("content-type", "").startswith("application/json") else {})
    if isinstance(error, RuntimeError):
        assert any(r.levelno == logging.ERROR and DEVICE_ID in r.getMessage() for r in caplog.records)


def test_pydantic_error_inside_planner_is_500_not_422(env, monkeypatch):
    token = env.active()
    from ondevice_rag.ragcore.domain.api_schemas import SyncDocEntry

    def boom(self, device, report):
        SyncDocEntry(doc_id="x", doc_name=1, version=2, access_level="a", chunk_count="b")   # 서버 데이터 이상 흉내

    monkeypatch.setattr(SyncPlanner, "plan_for", boom)
    assert env.plan(token).status_code == 500


def test_unavailable_exception_type_is_translated(env, monkeypatch):
    token = env.active()
    monkeypatch.setattr(SyncPlanner, "plan_for", lambda self, d, r: (_ for _ in ()).throw(SyncPlanUnavailable("x")))
    _assert_detail_503(env.plan(token))
    monkeypatch.setattr(SyncPlanner, "plan_for", lambda self, d, r: (_ for _ in ()).throw(DeviceNotRegistered("x")))
    _assert_error(env.plan(token), 401, ErrorCode.TOKEN_INVALID)
    monkeypatch.setattr(SyncPlanner, "plan_for", lambda self, d, r: (_ for _ in ()).throw(DeviceSuspended("x")))
    _assert_error(env.plan(token), 403, ErrorCode.DEVICE_SUSPENDED)


# ---------------------------------------------------------------- 연결·읽기 전용·로그

def test_each_request_opens_and_closes_its_own_connection(env):
    token = env.active()
    for _ in range(3):
        assert env.plan(token).status_code == 200
    assert len(env.opened) == 3 and len({id(c) for c in env.opened}) == 3
    assert all(c.closed and c.in_transaction_at_close is False for c in env.opened)


def test_connection_is_closed_after_errors(env, monkeypatch):
    token = env.active()
    env.fail_on_begin = _busy()
    assert env.plan(token).status_code == 503
    env.fail_on_begin = sqlite3.OperationalError("disk I/O error")
    assert env.plan(token).status_code == 500
    env.fail_on_begin = None
    env.setting("embedding_model_id", "")
    assert env.plan(token).status_code == 503
    assert len(env.opened) == 3 and all(c.closed for c in env.opened)


def test_route_is_read_only_and_leaves_other_devices_alone(env):
    token = env.active(DEVICE_ID, level=2)
    env.active(OTHER_ID, level=1, secret="b" * 64)
    env.doc(1)
    env.doc(2)
    before = env.snapshot()
    assert env.plan(token).status_code == 200
    assert env.snapshot() == before


def test_logs_have_no_token_and_success_is_quiet(env, caplog):
    token = env.active()
    env.doc(1)
    with caplog.at_level(logging.DEBUG):
        assert env.plan(token).status_code == 200
    assert token not in caplog.text
    assert not [r for r in caplog.records if r.name.startswith("ondevice_rag.server.api") and r.levelno >= logging.INFO]


def test_large_doc_ids_request_is_fast_enough(env):
    token = env.active()
    for i in range(300):
        env.doc(1, f"문서{i:04d}")
    started = time.monotonic()
    response = env.plan(token, _body(doc_ids=list(range(1, 5001))))
    assert response.status_code == 200
    assert time.monotonic() - started < 5.0
    body = response.json()
    assert body["full_resync"] is False and len(body["remove"]) == 4700 and body["add"] == []   # 1~300은 서버 문서


def test_concurrent_requests_each_get_their_own_plan(env):
    t1 = env.active(DEVICE_ID, level=1)
    t2 = env.active(OTHER_ID, level=3, secret="b" * 64)
    env.doc(1)
    env.doc(3)
    results: dict[str, object] = {}

    def go(name, token):
        results[name] = env.plan(token, _body(doc_ids=[999])).json()

    threads = [threading.Thread(target=go, args=(n, t)) for n, t in (("a", t1), ("b", t2))]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results["a"]["applied_level"] == 1 and results["b"]["applied_level"] == 3
    assert results["a"]["remove"] == [999] == results["b"]["remove"]
    assert len(results["a"]["add"]) == 1 and len(results["b"]["add"]) == 2


# ---------------------------------------------------------------- 단말기 ServerApiClient와의 계약

def _device_client(env, token):
    def forward(request: httpx.Request) -> httpx.Response:
        response = env.client.request(
            request.method, request.url.raw_path.decode("ascii"),
            headers={k: v for k, v in request.headers.items() if k.lower() != "host"},
            content=request.content,
        )
        return httpx.Response(response.status_code, headers=response.headers, content=response.content)

    return ServerApiClient("https://server.test", lambda: token, transport=httpx.MockTransport(forward))


def _request(**over) -> SyncPlanRequest:
    return SyncPlanRequest(**{"db_version": 0, "doc_ids": [], "applied_level": 2, "rules_version": None,
                              "embedding_model_id": MODEL, **over})


def test_server_api_client_contract_and_sync_loop_closes(env):
    token = env.active(level=2)
    env.doc(1)
    env.doc(2)
    with _device_client(env, token) as api:
        plan = api.request_sync_plan(_request())
        assert plan.full_resync is True and len(plan.add) == 2 and plan.rules is None
        # 계획의 값을 I-11로 보고하면 heartbeat의 sync_required가 꺼진다(S-33/S-29 계약)
        api.report_sync_complete(SyncCompleteRequest(
            db_version=plan.target_db_version, applied_level=plan.applied_level, doc_count=len(plan.add)))
        row = env.run(lambda c: DeviceRepository(c).get(DEVICE_ID))
        assert (row.applied_level, row.synced_db_version) == (plan.applied_level, plan.target_db_version)
        env.setting("embedding_model_id", "")
        with pytest.raises(ServerApiError) as unavailable:
            api.request_sync_plan(_request())
        assert (unavailable.value.status, unavailable.value.code) == (503, None)
    with _device_client(env, "wrong-token") as api:
        with pytest.raises(ServerApiError) as rejected:
            api.request_sync_plan(_request())
        assert (rejected.value.status, rejected.value.code) == (401, ErrorCode.TOKEN_INVALID)
    env.service(lambda s: s.suspend(DEVICE_ID, "pw"))
    with _device_client(env, token) as api:
        with pytest.raises(DeviceRejected):
            api.request_sync_plan(_request())


# ---------------------------------------------------------------- 라우트 등록·조립

def test_route_is_registered_as_post_only_on_the_authenticated_router():
    routes = [r for r in device_routes._json_router.routes if getattr(r, "path", None) == api_paths.SYNC_PLAN]
    assert len(routes) == 1 and routes[0].methods == {"POST"}
    assert type(routes[0]).__name__ == "_JsonBodyRoute"  # 본문을 직접 읽는 라우트이고 _BoundedBodyRoute(16KiB 상한)가 아니다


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
def test_create_app_serves_sync_plan(tmp_path):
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
        ServerSettingsRepository(conn).set("embedding_model_id", MODEL)
        conn.commit()
        conn.close()
        token = client.post(api_paths.DEVICE_CREDENTIAL.format(device_id=DEVICE_ID),
                            json={"reg_secret": SECRET}).json()["device_token"]
        response = client.post(api_paths.SYNC_PLAN, json=_body(), headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        assert response.json()["full_resync"] is True
        assert client.post(api_paths.SYNC_PLAN, json=_body()).status_code == 401
