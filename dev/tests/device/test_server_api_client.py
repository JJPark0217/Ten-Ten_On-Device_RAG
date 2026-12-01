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
    TokenMissing,
)
from ondevice_rag.device.remote.server_api_client import (
    NO_RETRY,
    RETRY_IDEMPOTENT,
    RETRY_QUERY_SUBMIT,
    RETRY_UPLOAD,
    RetryPolicy,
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

CONNECT_ONLY = RetryPolicy(delays=(1.0, 2.0))   # 요청이 닿기 전 실패만 재시도하는 정책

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


def make_client(handler, token="tok", sleeps=None) -> ServerApiClient:
    """sleeps 리스트를 주면 재시도 대기를 기다리지 않고 거기에 기록한다. 안 주면 대기 없이 넘어간다."""
    return ServerApiClient(
        "https://server.test",
        token_provider=lambda: token,
        transport=httpx.MockTransport(handler),
        sleep=(sleeps.append if sleeps is not None else (lambda s: None)),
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
    assert isinstance(e.value, TokenMissing)          # 서버의 거절과 안내를 가르는 표시(ISS-154 ④)
    assert called == []


def test_서버가_준_401_TOKEN_INVALID는_TokenMissing이_아니다():
    body = {"code": "TOKEN_INVALID", "message": "x"}
    with pytest.raises(ServerApiError) as e:
        get_heartbeat(make_client(lambda req: httpx.Response(401, json=body)))
    assert e.value.code is ErrorCode.TOKEN_INVALID and not isinstance(e.value, TokenMissing)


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


def test_본문을_기대하지_않는_요청의_204는_None():
    client = make_client(lambda req: httpx.Response(204))
    assert client._call("DELETE", "/api/v1/queries/x", None) is None


def test_본문이_필요한_요청에_204가_오면_ServerApiError():
    """ISS-087: None을 돌려주면 호출 측이 reply.device_token 등에서 AttributeError로 멈췄다."""
    client = make_client(lambda req: httpx.Response(204))
    with pytest.raises(ServerApiError) as e:
        client._call("GET", "/api/v1/devices/me/heartbeat", HeartbeatReply)
    assert e.value.status == 204 and e.value.code is None


def test_토큰_수령에_204가_오면_ServerApiError():
    client = make_client(lambda req: httpx.Response(204), token=None)
    with pytest.raises(ServerApiError) as e:
        client.pickup_credential("dev-1", "ab" * 32)
    assert e.value.status == 204 and not isinstance(e.value, TokenMissing)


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
        lambda c: c.poll_query("j1", timeout=2.5),
        httpx.Response(200, json={"status": "RUNNING", "stage": "RETRIEVE"}),
        ("GET", "/api/v1/queries/j1"), {},
        None,
        2.5, True, lambda r: r.status.value == "RUNNING",
        id="poll_query-timeout",   # 남은 마감 시간에 맞춘 호출별 제한 시간(ISS-127)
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
        lambda c: c.cancel_query("j1", timeout=3.0),
        httpx.Response(204),
        ("DELETE", "/api/v1/queries/j1"), {},
        None,
        3.0, True, lambda r: r is None,
        id="cancel_query-timeout",   # 취소·마감 경로가 오래 막히지 않게 짧게(ISS-121 ③)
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


# ---------------------------------------------------------------- 재시도 정책 (A-06·A-07)


def _flaky(failures, then_ok=None):
    """앞의 failures개 호출은 예외를 던지고 그 뒤에는 200을 준다. 호출 횟수를 calls에 센다."""
    calls = []

    def handler(req):
        calls.append(req)
        if len(calls) <= len(failures):
            raise failures[len(calls) - 1]
        return httpx.Response(200, json=then_ok or HEARTBEAT_JSON)

    return handler, calls


def test_정책이_없으면_한_번만_보낸다():
    handler, calls = _flaky([httpx.ConnectError("x")] * 5)
    sleeps = []
    with pytest.raises(ServerUnreachable):
        get_heartbeat(make_client(handler, sleeps=sleeps))
    assert len(calls) == 1 and sleeps == []


def test_연결_전_실패는_모든_정책에서_재시도한다():
    handler, calls = _flaky([httpx.ConnectError("x"), httpx.ConnectTimeout("y")])
    sleeps = []
    reply = get_heartbeat(make_client(handler, sleeps=sleeps), retry=CONNECT_ONLY)
    assert reply.server_db_version == 7
    assert len(calls) == 3 and sleeps == [1.0, 2.0]


def test_보낸_뒤_실패는_연결_전용_정책이면_재시도하지_않는다():
    for exc in (httpx.ReadTimeout("slow"), httpx.ReadError("cut")):
        handler, calls = _flaky([exc] * 3)
        with pytest.raises((ServerTimeout, ServerUnreachable)):
            get_heartbeat(make_client(handler), retry=CONNECT_ONLY)
        assert len(calls) == 1


def test_멱등_정책은_시간_초과와_끊김도_재시도한다():
    handler, calls = _flaky([httpx.ReadTimeout("slow"), httpx.ReadError("cut")])
    sleeps = []
    get_heartbeat(make_client(handler, sleeps=sleeps), retry=RETRY_IDEMPOTENT)
    assert len(calls) == 3 and sleeps == [1.0, 2.0]


def test_재시도를_다_쓰면_마지막_예외를_올린다():
    handler, calls = _flaky([httpx.ReadTimeout("slow")] * 10)
    sleeps = []
    with pytest.raises(ServerTimeout):
        get_heartbeat(make_client(handler, sleeps=sleeps), retry=RETRY_IDEMPOTENT)
    assert len(calls) == 3 and sleeps == [1.0, 2.0]


@pytest.mark.parametrize("status", [401, 403, 404, 500, 503])
def test_서버가_응답한_오류는_재시도하지_않는다(status):
    calls = []

    def handler(req):
        calls.append(req)
        return httpx.Response(status, json={"code": "TOKEN_INVALID", "message": "x"})

    with pytest.raises(ServerApiError):
        get_heartbeat(make_client(handler), retry=RETRY_IDEMPOTENT)
    assert len(calls) == 1


def test_정책_값():
    assert NO_RETRY.delays == ()
    assert RETRY_QUERY_SUBMIT.retry_timeouts is False and RETRY_QUERY_SUBMIT.on_any_transport is True
    assert RETRY_IDEMPOTENT.on_any_transport is True and RETRY_IDEMPOTENT.retry_timeouts is True
    assert RETRY_UPLOAD.delays == (2.0, 4.0)


@pytest.mark.parametrize(
    "call, expected_calls",
    [
        (lambda c: c.heartbeat(db_version=1), 1),            # 연결 판정과 겹치지 않게 재시도 없음
        (lambda c: c.register_device("d", "n", "secret-secret"), 1),
        (lambda c: c.pickup_credential("d", "secret-secret"), 1),   # 토큰은 한 번만 준다
        (lambda c: c.poll_query("j"), 1),                    # 호출 측이 1초마다 다시 부른다
        (lambda c: c.download_chunk_page(1, 0, 10), 3),
        (lambda c: c.download_rule_bundle(1), 3),
    ],
)
def test_API별_재시도_횟수(call, expected_calls):
    calls = []

    def handler(req):
        calls.append(req)
        raise httpx.ReadTimeout("slow")

    with pytest.raises(ServerTimeout):
        call(make_client(handler))
    assert len(calls) == expected_calls


def test_질의_제출은_시간_초과는_재시도하지_않고_빨리_실패한_것만_재시도한다():
    def run(exc):
        calls = []

        def handler(req):
            calls.append(req)
            raise exc

        with pytest.raises((ServerTimeout, ServerUnreachable)):
            make_client(handler).submit_query("질문", "cid-1")
        return len(calls)

    assert run(httpx.ReadTimeout("slow")) == 1        # 같은 시간을 또 기다리면 질의 마감(30초)을 넘는다
    assert run(httpx.ConnectTimeout("no route")) == 1
    assert run(httpx.ConnectError("refused")) == 3
    assert run(httpx.ReadError("Server disconnected")) == 3   # 오래 쉰 연결이 끊긴 경우. 서버가 client_query_id로 중복을 걸러낸다
    assert run(httpx.RemoteProtocolError("closed")) == 3


def test_질의_제출_재시도는_같은_본문과_토큰을_보낸다():
    calls = []

    def handler(req):
        calls.append(req)
        if len(calls) < 3:
            raise httpx.ConnectError("refused")
        return httpx.Response(202, json={"job_id": "j1"})

    make_client(handler).submit_query("질문", "cid-1")
    assert len(calls) == 3
    assert len({c.content for c in calls}) == 1
    assert json.loads(calls[0].content)["client_query_id"] == "cid-1"
    assert {c.headers["authorization"] for c in calls} == {"Bearer tok"}


def test_질의_취소는_재시도하지_않는다():
    calls = []

    def handler(req):
        calls.append(req)
        raise httpx.ConnectError("refused")

    with pytest.raises(ServerUnreachable):
        make_client(handler).cancel_query("j1")
    assert len(calls) == 1


@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.request_sync_plan(SYNC_PLAN_REQ),
        lambda c: c.report_sync_complete(SYNC_COMPLETE_REQ),
    ],
)
def test_동기화_계획과_완료_보고는_재시도한다(call):
    calls = []

    def handler(req):
        calls.append(req)
        raise httpx.ReadTimeout("slow")

    with pytest.raises(ServerTimeout):
        call(make_client(handler))
    assert len(calls) == 3


def test_TLS_검증_실패는_재시도하지_않는다():
    import ssl

    calls = []

    def handler(req):
        calls.append(req)
        err = httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed")
        err.__cause__ = ssl.SSLCertVerificationError("certificate verify failed")
        raise err

    with pytest.raises(ServerUnreachable) as e:
        get_heartbeat(make_client(handler), retry=RETRY_IDEMPOTENT)
    assert len(calls) == 1 and e.value.tls_failure is True


def test_TLS_도중_끊김은_망_문제라_재시도한다():
    import ssl

    calls = []

    def handler(req):
        calls.append(req)
        err = httpx.ConnectError("eof")
        err.__cause__ = ssl.SSLEOFError("EOF")
        raise err

    with pytest.raises(ServerUnreachable):
        get_heartbeat(make_client(handler), retry=RETRY_IDEMPOTENT)
    assert len(calls) == 3


@pytest.mark.parametrize(
    "exc, never_sent, timed_out",
    [
        (httpx.ConnectError("x"), True, False),
        (httpx.ConnectTimeout("x"), True, True),
        (httpx.ReadTimeout("x"), False, True),
        (httpx.WriteTimeout("x"), False, True),
        (httpx.PoolTimeout("x"), False, True),
        (httpx.ReadError("x"), False, False),
        (httpx.RemoteProtocolError("x"), False, False),
    ],
)
def test_예외_분류(exc, never_sent, timed_out):
    def handler(req):
        raise exc

    with pytest.raises((ServerTimeout, ServerUnreachable)) as e:
        get_heartbeat(make_client(handler))
    assert (e.value.never_sent, e.value.timed_out) == (never_sent, timed_out)


def test_전송_실패_뒤_5xx가_오면_더_재시도하지_않는다():
    calls = []

    def handler(req):
        calls.append(req)
        if len(calls) == 1:
            raise httpx.ReadTimeout("slow")
        return httpx.Response(503, json={"code": "SERVER_BUSY", "message": "x"})

    with pytest.raises(ServerApiError):
        get_heartbeat(make_client(handler), retry=RETRY_IDEMPOTENT)
    assert len(calls) == 2


def test_재시도를_다_쓴_뒤_원래_예외의_원인_사슬이_남는다():
    def handler(req):
        raise httpx.ConnectTimeout("no route")

    with pytest.raises(ServerUnreachable) as e:
        get_heartbeat(make_client(handler), retry=RETRY_IDEMPOTENT)
    assert isinstance(e.value.__cause__, httpx.ConnectTimeout)   # ConnectionMonitor의 TLS 판별이 기대는 사슬


def test_close를_하면_재시도_대기가_깨어나_더_보내지_않는다():
    import threading

    calls = []

    def handler(req):
        calls.append(req)
        raise httpx.ConnectError("refused")

    client = ServerApiClient(
        "https://server.test", token_provider=lambda: "tok", transport=httpx.MockTransport(handler),
    )   # 기본 대기(깨울 수 있는 대기). 첫 대기는 1초
    result = []
    t = threading.Thread(target=lambda: result.append(_catch(lambda: get_heartbeat(client, retry=RETRY_IDEMPOTENT))))
    t.start()
    while not calls:
        pass
    client._closing.set()   # close()는 연결도 닫으므로 대기 깨우기만 따로 확인한다
    t.join(timeout=0.9)     # 첫 대기(1초)가 끝나기 전에 끝나야 한다
    assert not t.is_alive()
    assert isinstance(result[0], ServerUnreachable) and len(calls) == 1


def _catch(fn):
    try:
        fn()
    except Exception as e:  # noqa: BLE001
        return e


def test_재시도할_때마다_토큰을_다시_읽는다():
    token = ["old"]
    seen = []

    def handler(req):
        seen.append(req.headers["authorization"])
        if len(seen) == 1:
            token[0] = "new"   # 첫 실패 뒤 토큰 복구가 끝났다고 가정
            raise httpx.ConnectError("refused")
        return httpx.Response(200, json=HEARTBEAT_JSON)

    client = ServerApiClient(
        "https://server.test", token_provider=lambda: token[0],
        transport=httpx.MockTransport(handler), sleep=lambda s: None,
    )
    get_heartbeat(client, retry=RETRY_IDEMPOTENT)
    assert seen == ["Bearer old", "Bearer new"]


def test_재시도_도중_토큰이_사라지면_보내지_않고_TOKEN_INVALID():
    token = ["old"]
    calls = []

    def handler(req):
        calls.append(req)
        token[0] = None
        raise httpx.ConnectError("refused")

    client = ServerApiClient(
        "https://server.test", token_provider=lambda: token[0],
        transport=httpx.MockTransport(handler), sleep=lambda s: None,
    )
    with pytest.raises(ServerApiError) as e:
        get_heartbeat(client, retry=RETRY_IDEMPOTENT)
    assert e.value.code is ErrorCode.TOKEN_INVALID and len(calls) == 1


# ---------------------------------------------------------------- 재시도 보강 (변이 시험에서 살아남은 구멍)


def test_질의_제출_정책_값():
    assert RETRY_QUERY_SUBMIT.delays == (1.0, 2.0)
    assert RETRY_QUERY_SUBMIT.on_any_transport is True and RETRY_QUERY_SUBMIT.retry_timeouts is False


def test_업로드_정책_값():
    assert RETRY_UPLOAD.delays == (2.0, 4.0)
    assert RETRY_UPLOAD.on_any_transport is True and RETRY_UPLOAD.retry_timeouts is True


def test_질의_제출_재시도_간격():
    calls = []

    def handler(req):
        calls.append(req)
        raise httpx.ConnectError("refused")

    sleeps = []
    with pytest.raises(ServerUnreachable):
        make_client(handler, sleeps=sleeps).submit_query("질문", "cid-1")
    assert sleeps == [1.0, 2.0] and len(calls) == 3


@pytest.mark.parametrize("status", [500, 502, 503])
def test_5xx는_오류로_올라오고_재시도하지_않는다(status):
    calls = []

    def handler(req):
        calls.append(req)
        return httpx.Response(status, json={"code": "TOKEN_INVALID", "message": "x"})

    with pytest.raises(ServerApiError) as e:
        make_client(handler).download_rule_bundle(1)   # RETRY_IDEMPOTENT 를 쓰는 API
    # code 가 있어야 오류 응답 본문에서 온 것이다(5xx 를 성공으로 잘못 넘기면 본문 해석 실패로 code=None 이 된다)
    assert e.value.status == status and e.value.code is ErrorCode.TOKEN_INVALID and len(calls) == 1


@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.heartbeat(db_version=1),
        lambda c: c.poll_query("j"),
        lambda c: c.cancel_query("j"),
        lambda c: c.register_device("d", "n", "secret-secret"),
        lambda c: c.pickup_credential("d", "secret-secret"),
    ],
)
@pytest.mark.parametrize("exc", [httpx.ConnectError("refused"), httpx.ReadTimeout("slow"), httpx.ReadError("cut")])
def test_재시도_없는_API는_어떤_전송_실패에도_한_번만_보낸다(call, exc):
    calls = []

    def handler(req):
        calls.append(req)
        raise exc

    with pytest.raises((ServerUnreachable, ServerTimeout)):
        call(make_client(handler))
    assert len(calls) == 1


def test_close가_닫힘_표시를_켠다():
    client = make_client(lambda req: httpx.Response(200, json=HEARTBEAT_JSON))
    assert not client._closing.is_set()
    client.close()
    assert client._closing.is_set()


def test_이미_닫히는_중이면_첫_실패_뒤_대기하지_않고_올린다():
    calls = []

    def handler(req):
        calls.append(req)
        raise httpx.ConnectError("refused")

    sleeps = []
    client = make_client(handler, sleeps=sleeps)
    client._closing.set()
    with pytest.raises(ServerUnreachable):
        get_heartbeat(client, retry=RETRY_IDEMPOTENT)
    assert len(calls) == 1 and sleeps == []


def test_기본_대기는_close로_깨울_수_있다():
    import time

    client = ServerApiClient("https://server.test", token_provider=lambda: "tok",
                             transport=httpx.MockTransport(lambda req: httpx.Response(200)))
    client._closing.set()
    start = time.monotonic()
    client._sleep(30)   # 이미 켜져 있으면 바로 돌아온다(기본 대기가 time.sleep 이면 30초를 잔다)
    assert time.monotonic() - start < 1


def test_쉬는_연결은_서버가_닫기_전에_버린다():
    """서버(uvicorn 기본 timeout_keep_alive 5초)가 닫는 순간과 겹친 연결 재사용이 'Server disconnected without sending a
    response'로 실패해 결과 조회 한 번에 질문이 단말기 처리로 넘어가던 문제(12-01 RunPod 측정에서 110문항 중 6번)."""
    import uvicorn

    from ondevice_rag.device.remote.server_api_client import KEEPALIVE_EXPIRY_S, ServerApiClient

    server_keep_alive = uvicorn.Config(app=None).timeout_keep_alive   # 서버 run.py는 기본값을 쓴다
    assert KEEPALIVE_EXPIRY_S <= server_keep_alive - 2   # 왕복 지연(RunPod 약 0.2초)과 heartbeat 주기를 넉넉히 덮는다
    client = ServerApiClient("https://server.test", token_provider=lambda: "tok")   # 실제 실행처럼 transport 없이
    try:
        pool = client._http._transport._pool
        assert pool._keepalive_expiry == KEEPALIVE_EXPIRY_S
        assert (pool._max_connections, pool._max_keepalive_connections) == (100, 20)   # httpx 기본 한도는 그대로
    finally:
        client.close()
