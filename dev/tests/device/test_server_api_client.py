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


# ---------------------------------------------------------------- D-11~D-14 개별 API


def recorder(response: httpx.Response):
    """요청을 기록하고 정해진 응답을 돌려주는 핸들러. seen에 마지막 요청이 담긴다."""
    seen: dict = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["req"] = req
        return response

    return handler, seen


def test_register_device는_토큰_없이_POST():
    handler, seen = recorder(httpx.Response(200, json={"status": "PENDING"}))
    client = make_client(handler, token=None)   # 토큰이 없어도 호출할 수 있어야 한다
    reply = client.register_device("d1", "단말1", "secret")
    req = seen["req"]
    assert (req.method, req.url.path) == ("POST", "/api/v1/devices/register")
    assert "Authorization" not in req.headers
    assert reply.status.value == "PENDING"


def test_pickup_credential은_경로에_device_id를_채우고_토큰_없이_POST():
    handler, seen = recorder(httpx.Response(200, json={"status": "ACTIVE", "device_token": "T"}))
    reply = make_client(handler, token=None).pickup_credential("d1", "secret")
    req = seen["req"]
    assert (req.method, req.url.path) == ("POST", "/api/v1/devices/d1/credential")
    assert reply.device_token == "T"


def test_heartbeat는_GET이고_제한_시간_2초():
    handler, seen = recorder(httpx.Response(200, json=HEARTBEAT_JSON))
    reply = make_client(handler).heartbeat(db_version=5, applied_level=2)
    req = seen["req"]
    assert (req.method, req.url.path) == ("GET", "/api/v1/devices/me/heartbeat")
    assert dict(req.url.params) == {"db_version": "5", "applied_level": "2"}
    assert req.extensions["timeout"]["read"] == TIMEOUT_HEARTBEAT
    assert reply.server_db_version == 7


def test_heartbeat는_applied_level이_None이면_쿼리에서_뺀다():
    handler, seen = recorder(httpx.Response(200, json=HEARTBEAT_JSON))
    make_client(handler).heartbeat(db_version=5)
    assert dict(seen["req"].url.params) == {"db_version": "5"}


def test_submit_query는_POST_본문을_보낸다():
    handler, seen = recorder(httpx.Response(202, json={"job_id": "j1"}))
    reply = make_client(handler).submit_query("질문", "cq-1")
    req = seen["req"]
    assert (req.method, req.url.path) == ("POST", "/api/v1/queries")
    assert b"cq-1" in req.content
    assert reply.job_id == "j1"


def test_poll_query는_GET_경로에_job_id를_채운다():
    handler, seen = recorder(httpx.Response(200, json={"status": "RUNNING", "stage": "RETRIEVE"}))
    reply = make_client(handler).poll_query("j1")
    assert (seen["req"].method, seen["req"].url.path) == ("GET", "/api/v1/queries/j1")
    assert reply.status.value == "RUNNING"


def test_cancel_query는_DELETE_204면_None():
    handler, seen = recorder(httpx.Response(204))
    assert make_client(handler).cancel_query("j1") is None
    assert (seen["req"].method, seen["req"].url.path) == ("DELETE", "/api/v1/queries/j1")


def test_request_sync_plan은_POST():
    from ondevice_rag.ragcore.domain.api_schemas import SyncPlanRequest

    plan = {"target_db_version": 8, "full_resync": False, "applied_level": 2}
    handler, seen = recorder(httpx.Response(200, json=plan))
    request = SyncPlanRequest(
        db_version=7, doc_ids=[1, 2], applied_level=2, rules_version=None, embedding_model_id="m",
    )
    reply = make_client(handler).request_sync_plan(request)
    assert (seen["req"].method, seen["req"].url.path) == ("POST", "/api/v1/sync/plan")
    assert reply.target_db_version == 8


def test_download_chunk_page는_제한_시간_30초와_offset_limit():
    page = {"doc_id": 12, "offset": 0, "total": 0, "items": []}
    handler, seen = recorder(httpx.Response(200, json=page))
    reply = make_client(handler).download_chunk_page(12, offset=200, limit=200)
    req = seen["req"]
    assert req.url.path == "/api/v1/sync/documents/12/chunks"
    assert dict(req.url.params) == {"offset": "200", "limit": "200"}
    assert req.extensions["timeout"]["read"] == TIMEOUT_CHUNK
    assert reply.doc_id == 12


def test_download_rule_bundle은_GET_경로에_version을_채운다():
    handler, seen = recorder(httpx.Response(200, json={"version": 3, "dictionaries": {}}))
    reply = make_client(handler).download_rule_bundle(3)
    assert seen["req"].url.path == "/api/v1/sync/rules/3"
    assert reply.version == 3


def test_report_sync_complete는_POST_204면_None():
    from ondevice_rag.ragcore.domain.api_schemas import SyncCompleteRequest

    handler, seen = recorder(httpx.Response(204))
    request = SyncCompleteRequest(db_version=8, applied_level=2, doc_count=10)
    assert make_client(handler).report_sync_complete(request) is None
    assert (seen["req"].method, seen["req"].url.path) == ("POST", "/api/v1/sync/complete")
