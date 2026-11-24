"""사후 검증 결과 라우트 시험 (P-15 GET /api/v1/post-verifications, P-16 GET /admin/api/post-verifications).

단말기 라우트는 라우터만 올린 앱에 실제 PerRequestDeviceTokenVerifier를 붙여 인증·오류 변환·연결 관리를 보고, 관리
API는 create_app 전체 앱에서 세션 확인·쿼리 검사·응답 형식을 본다. 계산 자체는 test_post_verification_reporter.py가 맡는다.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

fastapi = pytest.importorskip("fastapi")
httpx = pytest.importorskip("httpx")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from ondevice_rag.ragcore.database import connect_database  # noqa: E402
from ondevice_rag.ragcore.domain import api_paths  # noqa: E402
from ondevice_rag.ragcore.domain.enums import ErrorCode, Verdict  # noqa: E402
from ondevice_rag.server.api import device_routes  # noqa: E402
from ondevice_rag.server.api.device_routes import router  # noqa: E402
from ondevice_rag.server.devices.device_registry_service import DeviceRegistryService  # noqa: E402
from ondevice_rag.server.devices.device_token_verifier import PerRequestDeviceTokenVerifier  # noqa: E402
from ondevice_rag.server.main import create_app  # noqa: E402
from ondevice_rag.server.storage.offline_record_repository import utc_text  # noqa: E402
from ondevice_rag.server.storage.post_verification_repository import PostVerificationRepository  # noqa: E402
from ondevice_rag.server.verification import post_verification_reporter  # noqa: E402

from .conftest import SCHEMA_PATH  # noqa: E402

DEVICE_ID = "123e4567-e89b-42d3-a456-426614174001"
OTHER_ID = "123e4567-e89b-42d3-a456-426614174002"
SECRET = "a" * 64
NOW = datetime(2026, 11, 24, 3, 0, tzinfo=timezone.utc)
KST = timezone(timedelta(hours=9))


class OkVerifier:
    def verify_password(self, password: str) -> bool:
        return True


def _busy():
    error = sqlite3.OperationalError("database is locked")
    error.sqlite_errorcode = sqlite3.SQLITE_BUSY
    return error


def _add_verdict(conn, device_id, verdict, asked_at=NOW, n=[0]):
    n[0] += 1
    rid = f"rec-{n[0]:05d}"
    conn.execute(
        """INSERT INTO offline_records(record_id, device_id, asked_at, question, processing_mode, answer_text,
               evidence_json, db_version, access_level_at_query, received_at, verify_status)
           VALUES (?, ?, ?, '질문', 'OFFLINE', '오프라인 답', '[]', 1, 2, ?, 'DONE')""",
        (rid, device_id, utc_text(asked_at), utc_text(NOW)),
    )
    PostVerificationRepository(conn).save(rid, verdict, server_answer="서버 답", server_sources=[],
                                          server_processing_mode="SERVER", ensemble=None, verified_at=NOW)
    conn.commit()
    return rid


# ================================================================ 단말기 라우트 (P-15)

class Env:
    def __init__(self, db_path, monkeypatch):
        self.db_path = db_path
        self.opened = []
        self.timeouts = []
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
        conn = connect_database(database_path, timeout=timeout, check_same_thread=check_same_thread)
        self.opened.append(conn)
        return conn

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

    def active(self, device_id=DEVICE_ID, level=2):
        def build(service):
            service.request_registration(device_id, "단말", SECRET)
            service.approve(device_id, "승인", level, "pw")
            return service.issue_credential(device_id, SECRET).device_token

        return self.service(build)

    def get(self, token, cursor=None):
        headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
        params = {"cursor": cursor} if cursor is not None else {}
        return self.client.get(api_paths.POST_VERIFICATIONS, headers=headers, params=params)


@pytest.fixture
def env(tmp_path, monkeypatch):
    db_path = tmp_path / "server.sqlite3"
    conn = connect_database(db_path)
    conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    conn.close()
    return Env(db_path, monkeypatch)


def _assert_error(response, status, code):
    assert response.status_code == status, response.text
    assert response.json()["code"] == code.value


def test_device_route_requires_token(env):
    env.active()
    _assert_error(env.get(None), 401, ErrorCode.TOKEN_INVALID)
    _assert_error(env.get("wrong-token"), 401, ErrorCode.TOKEN_INVALID)
    assert env.opened == []


def test_device_route_suspended_is_403(env):
    token = env.active()
    env.service(lambda s: s.suspend(DEVICE_ID, "pw"))
    _assert_error(env.get(token), 403, ErrorCode.DEVICE_SUSPENDED)


def test_device_route_pages_and_acknowledges(env):
    token = env.active()
    env.active(OTHER_ID)
    a = env.run(lambda c: _add_verdict(c, DEVICE_ID, Verdict.MATCH))
    env.run(lambda c: _add_verdict(c, OTHER_ID, Verdict.MATCH))
    first = env.get(token)
    assert first.status_code == 200, first.text
    assert first.headers["cache-control"] == "no-store"
    body = first.json()
    assert [r["record_id"] for r in body["results"]] == [a]
    assert body["results"][0]["verdict"] == "MATCH" and body["results"][0]["server_answer"] == "서버 답"
    db_id = env.run(lambda c: c.execute(
        "SELECT value FROM server_settings WHERE key = 'verification_db_id'").fetchone()[0])
    seq = env.run(lambda c: c.execute("SELECT rowid FROM post_verifications WHERE record_id = ?", (a,)).fetchone()[0])
    assert body["next_cursor"] == f"{db_id}:{seq}"
    second = env.get(token, body["next_cursor"])
    assert second.status_code == 200 and second.json() == {"results": [], "next_cursor": body["next_cursor"]}
    delivered = env.run(lambda c: c.execute(
        "SELECT delivered_at FROM post_verifications WHERE record_id = ?", (a,)).fetchone()[0])
    assert delivered is not None
    for c in env.opened:                       # 요청마다 연 연결은 모두 닫혔다
        with pytest.raises(sqlite3.ProgrammingError):
            c.execute("SELECT 1")
    assert env.timeouts and all(t < 10.0 for t in env.timeouts)


def test_device_route_broken_cursor_restarts(env):
    token = env.active()
    a = env.run(lambda c: _add_verdict(c, DEVICE_ID, Verdict.MISMATCH))
    response = env.get(token, "깨진-커서")
    assert response.status_code == 200
    assert [r["record_id"] for r in response.json()["results"]] == [a]


def test_device_route_without_database_is_503(env):
    token = env.active()
    env.app.state.database_path = None
    response = env.get(token)
    assert response.status_code == 503 and "code" not in response.json()


def test_device_route_busy_is_503_other_errors_500(env):
    token = env.active()
    env.fail_on_connect = _busy()
    response = env.get(token)
    assert response.status_code == 503 and response.json()["detail"]
    env.fail_on_connect = sqlite3.OperationalError("disk I/O error")
    assert env.get(token).status_code == 500


# ================================================================ 관리 API (P-16)

def _app(tmp_path):
    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "config.yaml").write_text(
        "paths:\n  data_root: var/\nserver:\n  cookie_secure: false\ningest:\n  min_chars_per_page: 20\n",
        encoding="utf-8",
    )
    return create_app(config_dir=cfg, database_path=tmp_path / "var" / "db" / "server.sqlite3",
                      data_root=tmp_path / "var")


@pytest.fixture
def admin(tmp_path, monkeypatch):
    monkeypatch.setattr(post_verification_reporter, "_local_tz", lambda: KST)
    app = _app(tmp_path)
    with TestClient(app) as client:
        conn = app.state.db_connection()
        try:
            service = DeviceRegistryService(conn, admin_verifier=OkVerifier())
            for did in (DEVICE_ID, OTHER_ID):
                service.request_registration(did, "단말", SECRET)
                service.approve(did, "승인", 2, "pw")
            _add_verdict(conn, DEVICE_ID, Verdict.MATCH, asked_at=datetime(2026, 11, 23, 15, 0, tzinfo=timezone.utc))
            _add_verdict(conn, DEVICE_ID, Verdict.MISMATCH, asked_at=datetime(2026, 11, 23, 14, 0, tzinfo=timezone.utc))
            _add_verdict(conn, OTHER_ID, Verdict.SERVER_UNCONFIRMED)
        finally:
            conn.close()
        yield client


def _login(client):
    assert client.post("/admin/api/setup-password", json={"new_password": "Admin1234"}).status_code == 204
    assert client.post("/admin/api/login", json={"password": "Admin1234"}).status_code == 204


def test_admin_summary_requires_session(admin):
    response = admin.get(api_paths.ADMIN_POST_VERIFICATIONS)
    _assert_error(response, 401, ErrorCode.SESSION_EXPIRED)


def test_admin_summary_all_and_filters(admin):
    _login(admin)
    response = admin.get(api_paths.ADMIN_POST_VERIFICATIONS)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["counts"] == {"MATCH": 1, "MISMATCH": 1, "NEW_ANSWER": 0, "BOTH_ABSTAINED": 0,
                              "SERVER_UNCONFIRMED": 1}
    assert body["agreement_rate"] == pytest.approx(1 / 3)
    assert body["failed"] == 0 and body["pending"] == 0
    assert [m["verdict"] for m in body["mismatches"]] == ["SERVER_UNCONFIRMED", "MISMATCH"]
    mine = admin.get(api_paths.ADMIN_POST_VERIFICATIONS, params={"device_id": DEVICE_ID}).json()
    assert mine["counts"]["SERVER_UNCONFIRMED"] == 0 and mine["agreement_rate"] == 0.5
    # 2026-11-24(KST)에는 MISMATCH(11-23 23:00 KST)가 빠진다
    day = admin.get(api_paths.ADMIN_POST_VERIFICATIONS,
                    params={"device_id": DEVICE_ID, "date_from": "2026-11-24", "date_to": "2026-11-24"}).json()
    assert day["counts"]["MATCH"] == 1 and day["counts"]["MISMATCH"] == 0 and day["agreement_rate"] == 1.0
    nothing = admin.get(api_paths.ADMIN_POST_VERIFICATIONS, params={"date_to": "2026-11-01"}).json()
    assert nothing["agreement_rate"] is None and nothing["mismatches"] == []


@pytest.mark.parametrize("params", [
    {"date_from": "2026/11/24"},
    {"date_to": "20261124"},
    {"date_from": "2026-13-01"},
    {"date_to": "2026-02-30"},
    {"date_from": "2026-11-25", "date_to": "2026-11-24"},
])
def test_admin_summary_invalid_dates_are_422(admin, params):
    _login(admin)
    response = admin.get(api_paths.ADMIN_POST_VERIFICATIONS, params=params)
    _assert_error(response, 422, ErrorCode.INVALID_INPUT)
    assert response.json()["message"]


@pytest.mark.parametrize("params", [{"date_from": ""}, {"date_to": ""}, {"device_id": ""}])
def test_admin_summary_empty_params_mean_no_filter(admin, params):
    """폼이 빈 칸을 보내도(date_from= 등) 필터 없음이다. 빈 device_id는 전체 단말기다."""
    _login(admin)
    response = admin.get(api_paths.ADMIN_POST_VERIFICATIONS, params=params)
    assert response.status_code == 200, response.text
    assert sum(response.json()["counts"].values()) == 3


@pytest.mark.parametrize("params", [
    {"date_from": "0001-01-01"},
    {"date_to": "9999-12-31"},
    {"date_from": "0001-01-01", "date_to": "9999-12-31"},
])
def test_admin_summary_extreme_dates_are_200(admin, params):
    """날짜 범위 끝값(0001-01-01·9999-12-31)도 500이 아니라 전체 기간으로 계산된다."""
    _login(admin)
    response = admin.get(api_paths.ADMIN_POST_VERIFICATIONS, params=params)
    assert response.status_code == 200, response.text
    assert sum(response.json()["counts"].values()) == 3
