"""ServerApiClient 공통 요청 처리(D-10) 테스트. httpx.MockTransport로 서버 없이 확인한다."""
from __future__ import annotations

import httpx
import pytest

from ondevice_rag.device.models import (
    DeviceRejected,
    ServerApiError,
    ServerTimeout,
    ServerUnreachable,
)
from ondevice_rag.device.remote.server_api_client import (
    TIMEOUT_CHUNK,
    TIMEOUT_DEFAULT,
    TIMEOUT_HEARTBEAT,
    ServerApiClient,
)
from ondevice_rag.ragcore.domain.api_schemas import HeartbeatReply, RegisterRequest
from ondevice_rag.ragcore.domain.enums import ErrorCode

HEARTBEAT_JSON = {
    "device_status": "ACTIVE",
    "access_level": 2,
    "server_db_version": 7,
    "sync_required": False,
    "wipe_required": False,
    "stale_warning_days": 14,
    "results_ready": False,
}


def make_client(handler, token="tok") -> ServerApiClient:
    return ServerApiClient(
        "https://server.test",
        token_provider=lambda: token,
        transport=httpx.MockTransport(handler),
    )


def get_heartbeat(client: ServerApiClient, **kw):
    return client._call("GET", "/api/v1/devices/me/heartbeat", HeartbeatReply, **kw)


def test_성공_응답을_모델로_돌려준다():
    client = make_client(lambda req: httpx.Response(200, json=HEARTBEAT_JSON))
    reply = get_heartbeat(client)
    assert isinstance(reply, HeartbeatReply)
    assert reply.server_db_version == 7


def test_토큰_헤더를_붙인다():
    seen = {}

    def handler(req):
        seen["auth"] = req.headers.get("Authorization")
        return httpx.Response(200, json=HEARTBEAT_JSON)

    get_heartbeat(make_client(handler, token="abc"))
    assert seen["auth"] == "Bearer abc"


def test_auth_False면_토큰_헤더를_붙이지_않는다():
    seen = {}

    def handler(req):
        seen["auth"] = req.headers.get("Authorization")
        return httpx.Response(200, json=HEARTBEAT_JSON)

    get_heartbeat(make_client(handler), auth=False)
    assert seen["auth"] is None


def test_토큰이_없으면_요청하지_않고_TOKEN_INVALID():
    called = []
    client = make_client(lambda req: called.append(req) or httpx.Response(200), token=None)
    with pytest.raises(ServerApiError) as e:
        get_heartbeat(client)
    assert e.value.status == 401 and e.value.code is ErrorCode.TOKEN_INVALID
    assert called == []


def test_요청별_제한_시간이_전달된다():
    seen = {}

    def handler(req):
        seen["timeout"] = req.extensions["timeout"]["read"]
        return httpx.Response(200, json=HEARTBEAT_JSON)

    client = make_client(handler)
    for t in (TIMEOUT_HEARTBEAT, TIMEOUT_DEFAULT, TIMEOUT_CHUNK):
        get_heartbeat(client, timeout=t)
        assert seen["timeout"] == t


def test_연결_실패는_ServerUnreachable():
    def handler(req):
        raise httpx.ConnectError("refused")

    with pytest.raises(ServerUnreachable):
        get_heartbeat(make_client(handler))


def test_제한_시간_초과는_ServerTimeout():
    def handler(req):
        raise httpx.ReadTimeout("slow")

    with pytest.raises(ServerTimeout):
        get_heartbeat(make_client(handler))


def test_403_DEVICE_SUSPENDED는_DeviceRejected():
    body = {"code": "DEVICE_SUSPENDED", "message": "사용 중지"}
    with pytest.raises(DeviceRejected) as e:
        get_heartbeat(make_client(lambda req: httpx.Response(403, json=body)))
    assert isinstance(e.value, ServerApiError)
    assert e.value.message == "사용 중지"


def test_그_외_오류_응답은_ServerApiError():
    body = {"code": "TOKEN_INVALID", "message": "토큰 오류"}
    with pytest.raises(ServerApiError) as e:
        get_heartbeat(make_client(lambda req: httpx.Response(401, json=body)))
    assert not isinstance(e.value, DeviceRejected)
    assert (e.value.status, e.value.code) == (401, ErrorCode.TOKEN_INVALID)


def test_다른_403은_DeviceRejected가_아니다():
    body = {"code": "ADMIN_PASSWORD_MISMATCH", "message": "암호 불일치"}
    with pytest.raises(ServerApiError) as e:
        get_heartbeat(make_client(lambda req: httpx.Response(403, json=body)))
    assert not isinstance(e.value, DeviceRejected)


def test_본문이_오류_형식이_아닌_5xx는_code_None():
    with pytest.raises(ServerApiError) as e:
        get_heartbeat(make_client(lambda req: httpx.Response(500, text="Internal Server Error")))
    assert e.value.status == 500 and e.value.code is None


def test_204는_None():
    client = make_client(lambda req: httpx.Response(204))
    assert client._call("DELETE", "/api/v1/queries/x", HeartbeatReply) is None


def test_깨진_JSON은_ServerApiError로_감싼다():
    with pytest.raises(ServerApiError) as e:
        get_heartbeat(make_client(lambda req: httpx.Response(200, text="not json")))
    assert e.value.status == 200 and e.value.code is None


def test_스키마와_맞지_않는_본문은_ServerApiError로_감싼다():
    with pytest.raises(ServerApiError):
        get_heartbeat(make_client(lambda req: httpx.Response(200, json={"device_status": "ACTIVE"})))


def test_요청_본문은_JSON으로_보낸다():
    seen = {}

    def handler(req):
        seen["body"] = req.content
        seen["ctype"] = req.headers.get("Content-Type")
        return httpx.Response(200, json={"status": "PENDING"})

    from ondevice_rag.ragcore.domain.api_schemas import RegisterResponse
    client = make_client(handler)
    client._call(
        "POST", "/api/v1/devices/register", RegisterResponse,
        auth=False, body=RegisterRequest(device_id="d1", device_name="n", reg_secret="s"),
    )
    assert b'"device_id":"d1"' in seen["body"]
    assert seen["ctype"] == "application/json"


def test_with_문을_나가면_연결을_닫는다():
    with make_client(lambda req: httpx.Response(200, json=HEARTBEAT_JSON)) as client:
        get_heartbeat(client)
    assert client._http.is_closed
