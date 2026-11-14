"""ServerApiClient 공통 요청 처리(D-10) 테스트. httpx.MockTransport로 서버 없이 확인한다."""
from __future__ import annotations

import json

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
from ondevice_rag.ragcore.domain.api_schemas import (
    HeartbeatReply,
    RegisterRequest,
    SyncCompleteRequest,
    SyncPlanRequest,
)
from ondevice_rag.ragcore.domain.enums import ErrorCode

HEARTBEAT_JSON = {
    "device_status": "ACTIVE",
    "access_level": 2,
    "server_db_version": 7,
    "sync_required": False,
    "wipe_required": False,
    "wipe_seq": 0,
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


def test_기본_제한_시간은_호출할_때의_TIMEOUT_DEFAULT를_따른다(monkeypatch):
    """기본 인자로 묶이면 상수를 바꿔도 반영되지 않는다(register 같은 기본 제한 시간 요청)."""
    from ondevice_rag.device.remote import server_api_client as module

    seen = {}

    def handler(req):
        seen["timeout"] = req.extensions["timeout"]["read"]
        return httpx.Response(200, json={"status": "PENDING"})

    client = make_client(handler)
    monkeypatch.setattr(module, "TIMEOUT_DEFAULT", 1.5)
    client.register_device("d1", "pc", "secret")
    assert seen["timeout"] == 1.5


def test_연결_실패는_ServerUnreachable():
    def handler(req):
        raise httpx.ConnectError("refused")

    with pytest.raises(ServerUnreachable):
        get_heartbeat(make_client(handler))


def test_접속_시간_초과는_ServerUnreachable():
    def handler(req):
        raise httpx.ConnectTimeout("no route")

    with pytest.raises(ServerUnreachable) as e:
        get_heartbeat(make_client(handler))
    assert isinstance(e.value.__cause__, httpx.ConnectTimeout)


@pytest.mark.parametrize("exc", [httpx.ReadTimeout, httpx.WriteTimeout, httpx.PoolTimeout])
def test_제한_시간_초과는_ServerTimeout(exc):
    def handler(req):
        raise exc("slow")

    with pytest.raises(ServerTimeout):
        get_heartbeat(make_client(handler))


@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.heartbeat(db_version=None),
        lambda c: c.submit_query("", "cid-1"),
    ],
)
def test_잘못된_인자는_요청을_보내기_전에_ValueError(call):
    # 호출 측 프로그램 오류이므로 연결 예외로 감싸지 않고, 서버에도 보내지 않는다.
    sent = []

    def handler(req):
        sent.append(req)
        return httpx.Response(200, json=HEARTBEAT_JSON)

    with pytest.raises(ValueError) as e:
        call(make_client(handler))
    assert not isinstance(e.value, (ServerUnreachable, ServerTimeout, ServerApiError))
    assert sent == []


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
#
# 개별 메서드는 경로를 채워 _call을 한 번 부르는 얇은 메서드라서, 메서드마다 테스트를 따로 쓰지 않고
# 표 하나로 확인한다: HTTP 메서드, 경로, 쿼리, 본문, 제한 시간, 토큰 헤더, 응답 파싱.
# 가짜 서버(MockTransport)로 확인하는 것이라 서버와의 일치는 보장하지 못한다. 서버 라우터가 생기면
# TestClient로 실제 라우터와 붙여 보는 테스트로 바꾼다.

CHUNK_PAGE = {"doc_id": 12, "offset": 0, "total": 0, "items": []}
SYNC_PLAN_JSON = {"target_db_version": 8, "full_resync": False, "applied_level": 2}
SYNC_PLAN_REQ = SyncPlanRequest(
    db_version=7, doc_ids=[1, 2], applied_level=2, rules_version=None, embedding_model_id="m",
)
SYNC_COMPLETE_REQ = SyncCompleteRequest(db_version=8, applied_level=2, doc_count=10)

# id, 호출, 응답, (HTTP 메서드, 경로), 쿼리, 본문, 제한 시간, 토큰 헤더 여부, 응답 확인
API_CASES = [
    pytest.param(
        lambda c: c.register_device("d1", "단말1", "secret"),
        httpx.Response(200, json={"status": "PENDING"}),
        ("POST", "/api/v1/devices/register"), {},
        {"device_id": "d1", "device_name": "단말1", "reg_secret": "secret"},
        TIMEOUT_DEFAULT, False, lambda r: r.status.value == "PENDING",
        id="register_device",
    ),
    pytest.param(
        lambda c: c.register_device("d1", "단말1", "secret", timeout=TIMEOUT_HEARTBEAT),
        httpx.Response(200, json={"status": "PENDING"}),
        ("POST", "/api/v1/devices/register"), {},
        {"device_id": "d1", "device_name": "단말1", "reg_secret": "secret"},
        TIMEOUT_HEARTBEAT, False, lambda r: r.status.value == "PENDING",
        id="register_device-timeout",   # 토큰 복구 중 재등록은 짧은 제한 시간을 넘긴다
    ),
    pytest.param(
        lambda c: c.pickup_credential("d1", "secret"),
        httpx.Response(200, json={"status": "ACTIVE", "device_token": "T"}),
        ("POST", "/api/v1/devices/d1/credential"), {},
        {"reg_secret": "secret"},
        TIMEOUT_DEFAULT, False, lambda r: r.device_token == "T",
        id="pickup_credential",
    ),
    pytest.param(
        lambda c: c.pickup_credential("d1", "secret", timeout=TIMEOUT_HEARTBEAT),
        httpx.Response(200, json={"status": "ACTIVE"}),
        ("POST", "/api/v1/devices/d1/credential"), {},
        {"reg_secret": "secret"},
        TIMEOUT_HEARTBEAT, False, lambda r: r.device_token is None,
        id="pickup_credential-timeout",   # 토큰 복구는 짧은 제한 시간을 넘긴다
    ),
    pytest.param(
        lambda c: c.heartbeat(db_version=5, applied_level=2),
        httpx.Response(200, json=HEARTBEAT_JSON),
        ("GET", "/api/v1/devices/me/heartbeat"), {"db_version": "5", "applied_level": "2"},
        None,
        TIMEOUT_HEARTBEAT, True, lambda r: r.server_db_version == 7,
        id="heartbeat",
    ),
    pytest.param(
        lambda c: c.submit_query("질문", "cq-1"),
        httpx.Response(202, json={"job_id": "j1"}),
        ("POST", "/api/v1/queries"), {},
        {"question": "질문", "client_query_id": "cq-1"},
        TIMEOUT_DEFAULT, True, lambda r: r.job_id == "j1",
        id="submit_query",
    ),
    pytest.param(
        lambda c: c.poll_query("j1"),
        httpx.Response(200, json={"status": "RUNNING", "stage": "RETRIEVE"}),
        ("GET", "/api/v1/queries/j1"), {},
        None,
        TIMEOUT_DEFAULT, True, lambda r: r.status.value == "RUNNING",
        id="poll_query",
    ),
    pytest.param(
        lambda c: c.cancel_query("j1"),
        httpx.Response(204),
        ("DELETE", "/api/v1/queries/j1"), {},
        None,
        TIMEOUT_DEFAULT, True, lambda r: r is None,
        id="cancel_query",
    ),
    pytest.param(
        lambda c: c.request_sync_plan(SYNC_PLAN_REQ),
        httpx.Response(200, json=SYNC_PLAN_JSON),
        ("POST", "/api/v1/sync/plan"), {},
        {"db_version": 7, "doc_ids": [1, 2], "applied_level": 2, "rules_version": None,
         "embedding_model_id": "m", "catalog_damaged": False},
        TIMEOUT_DEFAULT, True, lambda r: r.target_db_version == 8,
        id="request_sync_plan",
    ),
    pytest.param(
        lambda c: c.download_chunk_page(12, offset=400, limit=200),   # offset과 limit을 다른 값으로 둔다
        httpx.Response(200, json=CHUNK_PAGE),
        ("GET", "/api/v1/sync/documents/12/chunks"), {"offset": "400", "limit": "200"},
        None,
        TIMEOUT_CHUNK, True, lambda r: r.doc_id == 12,
        id="download_chunk_page",
    ),
    pytest.param(
        lambda c: c.download_rule_bundle(3),
        httpx.Response(200, json={"version": 3, "dictionaries": {}}),
        ("GET", "/api/v1/sync/rules/3"), {},
        None,
        TIMEOUT_DEFAULT, True, lambda r: r.version == 3,
        id="download_rule_bundle",
    ),
    pytest.param(
        lambda c: c.report_sync_complete(SYNC_COMPLETE_REQ),
        httpx.Response(204),
        ("POST", "/api/v1/sync/complete"), {},
        {"db_version": 8, "applied_level": 2, "doc_count": 10, "wiped": False, "wipe_seq": None},
        TIMEOUT_DEFAULT, True, lambda r: r is None,
        id="report_sync_complete",
    ),
    pytest.param(
        lambda c: c.report_sync_complete(
            SyncCompleteRequest(db_version=0, applied_level=None, doc_count=0, wiped=True, wipe_seq=3)
        ),
        httpx.Response(204),
        ("POST", "/api/v1/sync/complete"), {},
        {"db_version": 0, "applied_level": None, "doc_count": 0, "wiped": True, "wipe_seq": 3},
        TIMEOUT_DEFAULT, True, lambda r: r is None,
        id="report_sync_complete_wiped",
    ),
]


@pytest.mark.parametrize(
    "call, response, route, query, body, timeout, with_token, check", API_CASES,
)
def test_서버_API_메서드가_보내는_요청과_응답_처리(call, response, route, query, body, timeout, with_token, check):
    seen: dict = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["req"] = req
        return response

    # 토큰이 필요 없는 메서드는 토큰이 없는 클라이언트로도 호출돼야 한다
    reply = call(make_client(handler, token="tok" if with_token else None))

    req = seen["req"]
    assert (req.method, req.url.path) == route
    assert dict(req.url.params) == query
    assert req.extensions["timeout"]["read"] == timeout
    assert req.headers.get("Authorization") == ("Bearer tok" if with_token else None)
    if body is None:
        assert req.content == b""
    else:
        assert json.loads(req.content) == body
    assert check(reply)


def test_heartbeat는_applied_level이_None이면_쿼리에서_뺀다():
    seen: dict = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["req"] = req
        return httpx.Response(200, json=HEARTBEAT_JSON)

    make_client(handler).heartbeat(db_version=5)
    assert dict(seen["req"].url.params) == {"db_version": "5"}
