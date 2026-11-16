"""단말기 API 공통 토큰 인증 계약 시험 (I-42).

질의 라우트에 기대지 않고, authenticate_device를 쓰는 시험용 라우트를 endpoint 종류마다 두어
(1) 헤더 파싱, (2) 실패 응답 형식 {code, message}, (3) endpoint 전달, (4) 실제 인증기와의 상태별 허용을 확인한다.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi import APIRouter, FastAPI, Request  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from ondevice_rag.ragcore.database import connect_database  # noqa: E402
from ondevice_rag.ragcore.domain.enums import ErrorCode  # noqa: E402
from ondevice_rag.server.api.device_auth import authenticate_device, bearer_token  # noqa: E402
from ondevice_rag.server.devices.device_registry_service import DeviceRegistryService  # noqa: E402
from ondevice_rag.server.devices.device_token_verifier import (  # noqa: E402
    DeviceEndpoint,
    DeviceSuspended,
    DeviceTokenInvalid,
    PerRequestDeviceTokenVerifier,
)
from ondevice_rag.server.storage.device_repository import DeviceRepository  # noqa: E402

from .conftest import SCHEMA_PATH  # noqa: E402

_SECRET = "b" * 64
_ID = "123e4567-e89b-42d3-a456-426614174101"


def _probe_app() -> FastAPI:
    """endpoint마다 경로 하나. 인증에 성공하면 단말기 id를 돌려준다."""
    router = APIRouter()

    def make(endpoint):
        def probe(request: Request):
            device = authenticate_device(request, endpoint)
            if isinstance(device, JSONResponse):
                return device
            return {"device_id": device.device_id}
        return probe

    for endpoint in DeviceEndpoint:
        router.add_api_route(f"/probe/{endpoint.value}", make(endpoint), methods=["GET"])
    app = FastAPI()
    app.include_router(router)
    return app


class _Verifier:
    def __init__(self):
        self.calls = []

    def authenticate(self, token, endpoint):
        self.calls.append((token, endpoint))
        if token == "good":
            return SimpleNamespace(device_id="dev-1")
        if token == "suspended":
            raise DeviceSuspended("x")
        raise DeviceTokenInvalid("x")


@pytest.fixture
def fake():
    app = _probe_app()
    verifier = _Verifier()
    app.state.device_token_verifier = verifier
    client = TestClient(app, raise_server_exceptions=False)
    yield SimpleNamespace(client=client, verifier=verifier, app=app)
    client.close()


def _assert_error(response, status, code):
    assert response.status_code == status
    body = response.json()
    assert set(body) == {"code", "message"}        # FastAPI 기본 {"detail": ...}이 아니다
    assert body["code"] == code.value and body["message"]


# ---------------------------------------------------------------- 헤더 파싱

@pytest.mark.parametrize("headers", [
    {},
    {"Authorization": ""},
    {"Authorization": "Basic Z29vZA=="},
    {"Authorization": "Bearer"},
    {"Authorization": "Bearer "},
    {"Authorization": "Bearer \t  "},
    {"Authorization": "good"},
    {"Authorization": "Bearergood"},
    {"Authorization": "Token good"},
])
def test_missing_or_malformed_header_is_401_with_code(fake, headers):
    r = fake.client.get("/probe/SYNC", headers=headers)
    _assert_error(r, 401, ErrorCode.TOKEN_INVALID)
    assert fake.verifier.calls == []                 # 형식이 틀린 헤더는 인증기에 넘기지 않는다


@pytest.mark.parametrize("value", ["Bearer good", "bearer good", "BEARER good", "Bearer    good",
                                   "Bearer\tgood", "  Bearer good  ", "Bearer good   "])
def test_valid_header_variants_reach_verifier_with_clean_token(fake, value):
    r = fake.client.get("/probe/SYNC", headers={"Authorization": value})
    assert r.status_code == 200 and r.json() == {"device_id": "dev-1"}
    assert fake.verifier.calls == [("good", DeviceEndpoint.SYNC)]


def test_token_with_inner_space_is_passed_on_and_rejected(fake):
    r = fake.client.get("/probe/SYNC", headers={"Authorization": "Bearer good tok"})
    _assert_error(r, 401, ErrorCode.TOKEN_INVALID)
    assert fake.verifier.calls == [("good tok", DeviceEndpoint.SYNC)]


def test_bearer_token_helper():
    assert bearer_token(SimpleNamespace(headers={})) is None
    assert bearer_token(SimpleNamespace(headers={"authorization": "Bearer abc"})) == "abc"


# ---------------------------------------------------------------- 오류 응답과 endpoint

@pytest.mark.parametrize("endpoint", list(DeviceEndpoint))
def test_every_endpoint_kind_passes_through_and_maps_errors(fake, endpoint):
    path = f"/probe/{endpoint.value}"
    assert fake.client.get(path, headers={"Authorization": "Bearer good"}).status_code == 200
    _assert_error(fake.client.get(path, headers={"Authorization": "Bearer nope"}), 401, ErrorCode.TOKEN_INVALID)
    _assert_error(fake.client.get(path, headers={"Authorization": "Bearer suspended"}), 403,
                  ErrorCode.DEVICE_SUSPENDED)
    assert [c[1] for c in fake.verifier.calls] == [endpoint] * 3
    assert all(c[1] is endpoint for c in fake.verifier.calls)


def test_missing_token_and_rejected_token_have_distinct_messages_but_same_code(fake):
    a = fake.client.get("/probe/SYNC").json()
    b = fake.client.get("/probe/SYNC", headers={"Authorization": "Bearer nope"}).json()
    assert a["code"] == b["code"] == ErrorCode.TOKEN_INVALID.value
    assert a["message"] != b["message"]


def test_no_verifier_is_503(fake):
    fake.app.state.device_token_verifier = None
    assert fake.client.get("/probe/SYNC", headers={"Authorization": "Bearer good"}).status_code == 503
    del fake.app.state.device_token_verifier
    assert fake.client.get("/probe/SYNC", headers={"Authorization": "Bearer good"}).status_code == 503


def test_unexpected_verifier_error_is_500_not_401(fake):
    class Boom:
        def authenticate(self, token, endpoint):
            raise RuntimeError("db locked")

    fake.app.state.device_token_verifier = Boom()
    r = fake.client.get("/probe/SYNC", headers={"Authorization": "Bearer good"})
    assert r.status_code == 500 and "db locked" not in r.text


# ---------------------------------------------------------------- 실제 인증기(S-28): 상태별 허용

@pytest.fixture
def real(tmp_path):
    db_path = tmp_path / "server.sqlite3"
    conn = connect_database(db_path)
    conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    service = DeviceRegistryService(conn)
    service.request_registration(_ID, "단말", _SECRET)
    DeviceRepository(conn).approve(_ID, "승인", 2)
    conn.commit()
    token = service.issue_credential(_ID, _SECRET).device_token
    conn.close()
    app = _probe_app()
    app.state.device_token_verifier = PerRequestDeviceTokenVerifier(
        lambda: connect_database(db_path, timeout=10.0, check_same_thread=False))
    client = TestClient(app, raise_server_exceptions=False)
    yield SimpleNamespace(client=client, token=token, db_path=db_path)
    client.close()


def _get(real, endpoint, token=None):
    return real.client.get(f"/probe/{endpoint.value}",
                           headers={"Authorization": f"Bearer {token or real.token}"})


def test_real_active_device_can_use_every_endpoint(real):
    for endpoint in DeviceEndpoint:
        r = _get(real, endpoint)
        assert r.status_code == 200 and r.json() == {"device_id": _ID}, endpoint


def test_real_suspended_device_is_allowed_only_heartbeat_and_wipe_report(real):
    conn = connect_database(real.db_path)
    DeviceRepository(conn).suspend(_ID)
    conn.commit()
    conn.close()
    allowed = {DeviceEndpoint.HEARTBEAT, DeviceEndpoint.WIPE_REPORT}
    for endpoint in DeviceEndpoint:
        r = _get(real, endpoint)
        if endpoint in allowed:
            assert r.status_code == 200, endpoint
        else:
            _assert_error(r, 403, ErrorCode.DEVICE_SUSPENDED)


def test_real_unknown_oversized_and_reset_tokens_are_401_with_code(real):
    for token in ["unknown-token", "x" * 600]:
        r = _get(real, DeviceEndpoint.HEARTBEAT, token)
        _assert_error(r, 401, ErrorCode.TOKEN_INVALID)
        assert token not in r.text
    conn = connect_database(real.db_path)
    DeviceRepository(conn).reset_credential(_ID)
    conn.commit()
    conn.close()
    _assert_error(_get(real, DeviceEndpoint.HEARTBEAT), 401, ErrorCode.TOKEN_INVALID)   # 옛 토큰


# ---------------------------------------------------------------- 변이 시험 보강 (Opus 검증)

@pytest.mark.parametrize("headers", [{}, {"Authorization": "Basic x"}, {"Authorization": "Bearer "}])
def test_no_verifier_is_503_even_when_header_is_missing_or_malformed(fake, headers):
    fake.app.state.device_token_verifier = None
    assert fake.client.get("/probe/SYNC", headers=headers).status_code == 503   # 401이면 단말기가 토큰 복구를 잘못 시작한다


@pytest.mark.parametrize("code", [ErrorCode.NOT_FOUND, ErrorCode.INVALID_INPUT, "NOT_FOUND", "SOMETHING"])
def test_verifier_error_with_non_auth_code_is_500(fake, code):
    class Coded(Exception):
        def __init__(self):
            super().__init__("내부 사정")
            self.code = code

    class V:
        def authenticate(self, token, endpoint):
            raise Coded()

    fake.app.state.device_token_verifier = V()
    r = fake.client.get("/probe/SYNC", headers={"Authorization": "Bearer good"})
    assert r.status_code == 500 and "내부 사정" not in r.text
