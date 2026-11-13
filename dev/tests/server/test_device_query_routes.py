"""단말기 질의 API 시험 (I-05 POST /api/v1/queries, I-06 GET, I-07 DELETE).

라우터만 올린 앱으로 응답 형식을 보고, 단말기 ServerApiClient(D-13)를 이 라우터에 바로 이어 계약도 확인한다.
create_app 조립(질의 작업판·인증기 주입)도 한 번 거친다.
"""
from __future__ import annotations

import threading
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

fastapi = pytest.importorskip("fastapi")
httpx = pytest.importorskip("httpx")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from ondevice_rag.device.remote.server_api_client import ServerApiClient  # noqa: E402
from ondevice_rag.ragcore.domain import api_paths  # noqa: E402
from ondevice_rag.ragcore.domain.api_schemas import QueryResultBody  # noqa: E402
from ondevice_rag.ragcore.domain.enums import (  # noqa: E402
    AbstainReason,
    ErrorCode,
    FinalProcessingMode,
    OperatingMode,
    ProcessedBy,
    QueryJobStatus,
    QueryStatus,
)
from ondevice_rag.ragcore.domain.objects import AbstainNotice, QueryResult, SourceRef  # noqa: E402
from ondevice_rag.server.api.device_routes import router  # noqa: E402
from ondevice_rag.server.query.query_job_board import QueryJobBoard  # noqa: E402

WAIT_S = 5.0


class AuthFailure(Exception):
    def __init__(self, code, message=""):
        super().__init__(message)
        self.code = code


class FakeVerifier:
    """S-28 DeviceTokenVerifier 대역. 토큰 → 단말기."""

    def __init__(self):
        self.devices = {
            "tok-a": SimpleNamespace(device_id="dev-a", access_level=2),
            "tok-b": SimpleNamespace(device_id="dev-b", access_level=1),
        }
        self.calls = []

    def authenticate(self, token, endpoint):
        self.calls.append((token, endpoint))
        if token == "tok-suspended":
            raise AuthFailure(ErrorCode.DEVICE_SUSPENDED, "사용 중지된 단말기입니다(대역)")
        if token == "tok-none":
            return None
        if token == "tok-boom":
            raise RuntimeError("db locked")
        if token == "tok-strcode":
            raise AuthFailure("TOKEN_INVALID")
        device = self.devices.get(token)
        if device is None:
            raise AuthFailure(ErrorCode.TOKEN_INVALID, "토큰이 맞지 않습니다(대역)")
        return device


def _result(status=QueryStatus.ANSWERED, **changes):
    base = QueryResult(
        query_id="srv-20261114-0001",
        status=status,
        processing_mode=FinalProcessingMode.SAFE if status is not QueryStatus.FAILED else FinalProcessingMode.ERROR,
        processed_by=ProcessedBy.SERVER,
        operating_mode=OperatingMode.INTERNAL,
        db_version=57,
        answer="1. 주 차단기를 내린다 [1]" if status is QueryStatus.ANSWERED else None,
        sources=(SourceRef(no=1, doc_name="MEP-803A 운용교범", version="2", page=34,
                           section="비상 정지", chunk_id="12-00034"),) if status is QueryStatus.ANSWERED else (),
    )
    return replace(base, **changes)


class ControlledRunner:
    """질문 문자열로 동작을 고른다. 'wait'가 들어 있으면 gate까지 기다린다."""

    def __init__(self):
        self.gate = threading.Event()
        self.calls = []
        self.result = _result()

    def __call__(self, device, question, *, on_stage, cancel_requested):
        self.calls.append((device.device_id, question))
        on_stage("analyze")
        on_stage("retrieve_1")
        if "wait" in question:
            assert self.gate.wait(WAIT_S)
        if "fail" in question:
            return _result(QueryStatus.FAILED)
        if "boom" in question:
            raise RuntimeError("ollama down")
        return self.result


@pytest.fixture
def env():
    app = FastAPI()
    app.include_router(router)
    verifier = FakeVerifier()
    runner = ControlledRunner()
    board = QueryJobBoard(runner, workers=2)
    app.state.device_token_verifier = verifier
    app.state.query_jobs = board
    client = TestClient(app, raise_server_exceptions=False)
    yield SimpleNamespace(app=app, client=client, verifier=verifier, runner=runner, board=board)
    runner.gate.set()
    board.shutdown()
    client.close()


def _auth(token="tok-a"):
    return {"Authorization": f"Bearer {token}"}


def _submit(env, question="냉각팬 점검", client_query_id="c-1", token="tok-a"):
    return env.client.post(api_paths.QUERIES, json={"question": question, "client_query_id": client_query_id},
                           headers=_auth(token))


def _poll_until_finished(env, job_id, token="tok-a"):
    deadline = time.monotonic() + WAIT_S
    while True:
        body = env.client.get(api_paths.QUERY_JOB.format(job_id=job_id), headers=_auth(token)).json()
        if body["status"] != "RUNNING" or time.monotonic() > deadline:
            return body
        time.sleep(0.01)


def _assert_error(response, status, code):
    assert response.status_code == status
    body = response.json()
    assert set(body) == {"code", "message"}
    assert body["code"] == code.value and body["message"]


# ---------------------------------------------------------------- 인증

@pytest.mark.parametrize("headers", [{}, {"Authorization": "Basic dG9rLWE="}, {"Authorization": "Bearer "},
                                     {"Authorization": "Bearer    "}, {"Authorization": "tok-a"}])
def test_missing_or_malformed_token_is_401(env, headers):
    r = env.client.post(api_paths.QUERIES, json={"question": "q", "client_query_id": "c"}, headers=headers)
    _assert_error(r, 401, ErrorCode.TOKEN_INVALID)
    assert env.runner.calls == []
    assert env.verifier.calls == []          # 빈 토큰은 인증기에 넘기지 않는다


def test_bearer_scheme_is_case_insensitive(env):
    r = env.client.post(api_paths.QUERIES, json={"question": "q", "client_query_id": "c"},
                        headers={"Authorization": "bearer   tok-a  "})
    assert r.status_code == 202
    assert env.verifier.calls == [("tok-a", api_paths.QUERIES)]


@pytest.mark.parametrize("method, path", [
    ("POST", api_paths.QUERIES),
    ("GET", api_paths.QUERY_JOB.format(job_id="x")),
    ("DELETE", api_paths.QUERY_JOB.format(job_id="x")),
])
def test_every_endpoint_requires_token(env, method, path):
    kwargs = {"json": {"question": "q", "client_query_id": "c"}} if method == "POST" else {}
    _assert_error(env.client.request(method, path, **kwargs), 401, ErrorCode.TOKEN_INVALID)
    _assert_error(env.client.request(method, path, headers=_auth("tok-wrong"), **kwargs), 401,
                  ErrorCode.TOKEN_INVALID)
    _assert_error(env.client.request(method, path, headers=_auth("tok-suspended"), **kwargs), 403,
                  ErrorCode.DEVICE_SUSPENDED)


def test_verifier_message_and_endpoint(env):
    r = _submit(env, token="tok-suspended")
    assert r.json()["message"] == "사용 중지된 단말기입니다(대역)"
    assert env.verifier.calls[-1] == ("tok-suspended", api_paths.QUERIES)
    env.client.get(api_paths.QUERY_JOB.format(job_id="j"), headers=_auth())
    assert env.verifier.calls[-1] == ("tok-a", api_paths.QUERY_JOB)
    env.client.delete(api_paths.QUERY_JOB.format(job_id="j"), headers=_auth("tok-b"))
    assert env.verifier.calls[-1] == ("tok-b", api_paths.QUERY_JOB)


def test_device_without_id_from_verifier_is_500_without_leaking(env):
    env.verifier.devices["tok-odd"] = SimpleNamespace(access_level=2, device_token_hash="secret-hash")
    r = _submit(env, token="tok-odd")
    assert r.status_code == 500 and "secret-hash" not in r.text
    job_id = _submit(env, question="wait q").json()["job_id"]
    r = env.client.get(api_paths.QUERY_JOB.format(job_id=job_id), headers=_auth("tok-odd"))
    assert r.status_code == 500 and "secret-hash" not in r.text


def test_string_code_and_none_result_are_token_invalid(env):
    _assert_error(_submit(env, token="tok-strcode"), 401, ErrorCode.TOKEN_INVALID)
    _assert_error(_submit(env, token="tok-none"), 401, ErrorCode.TOKEN_INVALID)
    assert env.runner.calls == []


def test_unexpected_verifier_error_is_500(env):
    assert _submit(env, token="tok-boom").status_code == 500


def test_missing_verifier_or_board_is_503(env):
    env.app.state.query_jobs = None
    assert _submit(env).status_code == 503
    env.app.state.device_token_verifier = None
    assert _submit(env).status_code == 503
    assert env.client.get(api_paths.QUERY_JOB.format(job_id="j"), headers=_auth()).status_code == 503


# ---------------------------------------------------------------- 제출 (I-05)

def test_submit_returns_202_with_job_id(env):
    r = _submit(env, question="wait 냉각팬")
    assert r.status_code == 202
    body = r.json()
    assert set(body) == {"job_id"} and body["job_id"]
    assert env.board.status(body["job_id"], env.verifier.devices["tok-a"]) is not None


@pytest.mark.parametrize("payload", [
    {"question": "q"},
    {"client_query_id": "c"},
    {"question": "", "client_query_id": "c"},
    {"question": "q", "client_query_id": "c", "extra": 1},
    {"question": 3, "client_query_id": "c"},
    ["q", "c"],
    "q",
])
def test_submit_rejects_bad_body_as_invalid_input(env, payload):
    r = env.client.post(api_paths.QUERIES, json=payload, headers=_auth())
    _assert_error(r, 422, ErrorCode.INVALID_INPUT)          # FastAPI 기본 형식({"detail"})이 아니다
    assert "본문" in r.json()["message"]
    assert env.runner.calls == []


def test_missing_or_non_json_body_is_invalid_input(env):
    _assert_error(env.client.post(api_paths.QUERIES, headers=_auth()), 422, ErrorCode.INVALID_INPUT)
    r = env.client.post(api_paths.QUERIES, content=b"question=q", headers={**_auth(), "Content-Type": "text/plain"})
    _assert_error(r, 422, ErrorCode.INVALID_INPUT)
    assert env.runner.calls == []


@pytest.mark.parametrize("payload", [{"question": "q"}, {"bogus": 1}, ["x"]])
def test_token_is_checked_before_body(env, payload):
    r = env.client.post(api_paths.QUERIES, json=payload)
    _assert_error(r, 401, ErrorCode.TOKEN_INVALID)
    _assert_error(env.client.post(api_paths.QUERIES, json=payload, headers=_auth("tok-suspended")), 403,
                  ErrorCode.DEVICE_SUSPENDED)


def test_blank_question_is_invalid_input(env):
    _assert_error(_submit(env, question="   "), 422, ErrorCode.INVALID_INPUT)
    assert env.runner.calls == []


def test_resubmit_same_client_query_id(env):
    first = _submit(env, question="wait q", client_query_id="c-9").json()["job_id"]
    assert _submit(env, question="wait q", client_query_id="c-9").json()["job_id"] == first
    _assert_error(_submit(env, question="other", client_query_id="c-9"), 422, ErrorCode.INVALID_INPUT)


def test_closed_board_is_503(env):
    env.board.shutdown()
    assert _submit(env).status_code == 503


# ---------------------------------------------------------------- 조회 (I-06)

def test_running_job_shows_stage(env):
    job_id = _submit(env, question="wait q").json()["job_id"]
    deadline = time.monotonic() + WAIT_S
    while True:
        r = env.client.get(api_paths.QUERY_JOB.format(job_id=job_id), headers=_auth())
        if r.json()["stage"] == "retrieve_1" or time.monotonic() > deadline:
            break
        time.sleep(0.01)
    assert r.status_code == 200
    assert r.json() == {"status": "RUNNING", "stage": "retrieve_1", "result": None}


def test_done_job_returns_result_in_8_2_format(env):
    job_id = _submit(env).json()["job_id"]
    body = _poll_until_finished(env, job_id)
    assert body["status"] == "DONE"
    assert body["result"] == QueryResultBody.from_domain(env.runner.result).model_dump(mode="json")
    assert body["result"]["processed_by"] == "SERVER" and body["result"]["db_version"] == 57
    assert body["result"]["sources"][0]["chunk_id"] == "12-00034"


def test_failed_job(env):
    job_id = _submit(env, question="fail").json()["job_id"]
    body = _poll_until_finished(env, job_id)
    assert body["status"] == "FAILED"
    assert body["result"]["status"] == "FAILED" and body["result"]["processing_mode"] == "ERROR"


def test_crashed_job_is_failed_with_result(env):
    job_id = _submit(env, question="boom").json()["job_id"]
    body = _poll_until_finished(env, job_id)
    assert body["status"] == "FAILED" and body["result"]["status"] == "FAILED"


def test_abstained_result_body(env):
    notice = AbstainNotice(reason=AbstainReason.NO_RESULT, message="찾지 못했습니다",
                           next_action="질문을 바꾸세요")
    env.runner.result = _result(QueryStatus.ABSTAINED, processing_mode=FinalProcessingMode.ABSTAIN,
                                abstain=notice, answer=None, sources=())
    body = _poll_until_finished(env, _submit(env).json()["job_id"])
    assert body["status"] == "DONE"
    assert body["result"]["abstain"]["reason"] == "NO_RESULT"


def test_unknown_or_other_devices_job_is_404(env):
    _assert_error(env.client.get(api_paths.QUERY_JOB.format(job_id="nope"), headers=_auth()), 404,
                  ErrorCode.NOT_FOUND)
    job_id = _submit(env, question="wait q").json()["job_id"]
    _assert_error(env.client.get(api_paths.QUERY_JOB.format(job_id=job_id), headers=_auth("tok-b")), 404,
                  ErrorCode.NOT_FOUND)


def test_lowered_level_gets_failed_instead_of_result(env):
    """등급 2로 낸 질문을 관리자가 등급 1로 내린 뒤 조회하면 결과 대신 FAILED다(NFR-12)."""
    job_id = _submit(env).json()["job_id"]
    _poll_until_finished(env, job_id)
    env.verifier.devices["tok-a"] = SimpleNamespace(device_id="dev-a", access_level=1)
    body = env.client.get(api_paths.QUERY_JOB.format(job_id=job_id), headers=_auth()).json()
    assert body["status"] == "FAILED"
    assert body["result"]["status"] == "FAILED" and body["result"]["answer"] is None
    assert body["result"]["sources"] == []


def _wait_runner_calls(env, n):
    deadline = time.monotonic() + WAIT_S
    while len(env.runner.calls) < n and time.monotonic() < deadline:
        time.sleep(0.005)
    assert len(env.runner.calls) >= n


def test_too_many_running_queries_is_429(env):
    """새 질문은 이전 작업을 취소하지만, 취소된 작업이 아직 풀에서 돌고 있으면 그 단말기의 자리를 차지한다."""
    first = _submit(env, question="wait 1", client_query_id="c-1").json()["job_id"]
    _wait_runner_calls(env, 1)
    second = _submit(env, question="wait 2", client_query_id="c-2").json()["job_id"]
    _wait_runner_calls(env, 2)
    _assert_error(env.client.get(api_paths.QUERY_JOB.format(job_id=first), headers=_auth()), 404,
                  ErrorCode.NOT_FOUND)                         # 새 질문이 이전 작업을 취소했다
    r = _submit(env, question="wait 3", client_query_id="c-3")
    assert r.status_code == 429
    assert "detail" in r.json()
    assert second not in env.board._jobs
    assert _submit(env, question="wait b", token="tok-b").status_code == 202


# ---------------------------------------------------------------- 취소 (I-07)

def test_cancel_returns_204_and_job_disappears(env):
    job_id = _submit(env, question="wait q").json()["job_id"]
    path = api_paths.QUERY_JOB.format(job_id=job_id)
    r = env.client.delete(path, headers=_auth())
    assert r.status_code == 204 and r.content == b""
    _assert_error(env.client.get(path, headers=_auth()), 404, ErrorCode.NOT_FOUND)
    _assert_error(env.client.delete(path, headers=_auth()), 404, ErrorCode.NOT_FOUND)


def test_other_device_cannot_cancel(env):
    job_id = _submit(env, question="wait q").json()["job_id"]
    path = api_paths.QUERY_JOB.format(job_id=job_id)
    _assert_error(env.client.delete(path, headers=_auth("tok-b")), 404, ErrorCode.NOT_FOUND)
    assert env.client.get(path, headers=_auth()).json()["status"] == "RUNNING"


# ---------------------------------------------------------------- 단말기 ServerApiClient와의 계약 (D-13)

def _device_client(env, token="tok-a"):
    """ServerApiClient의 요청을 TestClient로 넘기는 transport."""

    def forward(request: httpx.Request) -> httpx.Response:
        response = env.client.request(
            request.method, request.url.raw_path.decode("ascii"),
            headers={k: v for k, v in request.headers.items() if k.lower() != "host"},
            content=request.content,
        )
        return httpx.Response(response.status_code, headers=response.headers, content=response.content)

    return ServerApiClient("https://server.test", lambda: token, transport=httpx.MockTransport(forward))


def test_server_api_client_round_trip(env):
    from ondevice_rag.device.models import ServerApiError

    with _device_client(env) as api:
        job = api.submit_query("냉각팬 점검", "c-77")
        deadline = time.monotonic() + WAIT_S
        reply = api.poll_query(job.job_id)
        while reply.status is QueryJobStatus.RUNNING and time.monotonic() < deadline:
            time.sleep(0.01)
            reply = api.poll_query(job.job_id)
        assert reply.status is QueryJobStatus.DONE
        assert reply.result.query_id == "srv-20261114-0001"
        assert reply.result.answer == "1. 주 차단기를 내린다 [1]"
        assert reply.stage == "retrieve_1"

        waiting = api.submit_query("wait 질문", "c-78")
        assert api.cancel_query(waiting.job_id) is None
        with pytest.raises(ServerApiError) as err:
            api.poll_query(waiting.job_id)
        assert err.value.status == 404 and err.value.code is ErrorCode.NOT_FOUND


def test_server_api_client_maps_suspended_to_device_rejected(env):
    from ondevice_rag.device.models import DeviceRejected, ServerApiError

    with _device_client(env, token="tok-suspended") as api:
        with pytest.raises(DeviceRejected):
            api.submit_query("질문", "c-1")
    with _device_client(env, token="tok-wrong") as api:
        with pytest.raises(ServerApiError) as err:
            api.poll_query("j")
        assert err.value.status == 401 and err.value.code is ErrorCode.TOKEN_INVALID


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


# server.main은 문서 업로드 라우터 때문에 python-multipart가 있어야 import된다(dev/requirements.txt)
needs_multipart = pytest.mark.skipif(not _has_multipart(), reason="python-multipart 미설치(server.main import 불가)")


def _create_app(tmp_path, **kwargs):
    from ondevice_rag.server.main import create_app

    cfg = tmp_path / "config"
    cfg.mkdir(exist_ok=True)
    (cfg / "config.yaml").write_text(
        "paths:\n  data_root: var/\nserver:\n  cookie_secure: false\n  query_workers: 2\n"
        "ingest:\n  min_chars_per_page: 20\n",
        encoding="utf-8",
    )
    return create_app(config_dir=cfg, database_path=tmp_path / "var" / "db" / "server.sqlite3",
                      data_root=tmp_path / "var", **kwargs)


@needs_multipart
def test_create_app_wires_query_path(tmp_path):
    class Pipeline:
        def __init__(self):
            self.scopes = []

        def run(self, question, scope, resource, *, on_stage=None, cancel_requested=None):
            self.scopes.append(scope)
            on_stage("generate")
            return _result(db_version=scope.db_version)

    pipeline = Pipeline()
    app = _create_app(tmp_path, query_pipeline=pipeline, device_token_verifier=FakeVerifier())
    with TestClient(app) as client:
        board = app.state.query_jobs
        assert board._executor._max_workers == 2
        r = client.post(api_paths.QUERIES, json={"question": "q", "client_query_id": "c"}, headers=_auth())
        assert r.status_code == 202
        job_id = r.json()["job_id"]
        deadline = time.monotonic() + WAIT_S
        body = client.get(api_paths.QUERY_JOB.format(job_id=job_id), headers=_auth()).json()
        while body["status"] == "RUNNING" and time.monotonic() < deadline:
            time.sleep(0.01)
            body = client.get(api_paths.QUERY_JOB.format(job_id=job_id), headers=_auth()).json()
        assert body["status"] == "DONE" and body["stage"] == "generate"
        assert pipeline.scopes[0].access_level == 2 and pipeline.scopes[0].db_version == 0
        assert app.state.query_service is not None
    with pytest.raises(RuntimeError):            # 앱을 끄면 작업판도 닫힌다
        board.submit(SimpleNamespace(device_id="dev-a", access_level=1), "q")


@needs_multipart
def test_create_app_without_pipeline_answers_503(tmp_path):
    app = _create_app(tmp_path, device_token_verifier=FakeVerifier())
    with TestClient(app) as client:
        assert app.state.query_jobs is None
        r = client.post(api_paths.QUERIES, json={"question": "q", "client_query_id": "c"}, headers=_auth())
        assert r.status_code == 503


@needs_multipart
@pytest.mark.parametrize("workers", ["\"4\"", "true", "0"])
def test_create_app_rejects_bad_worker_count(tmp_path, workers):
    from ondevice_rag.server.main import create_app

    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "config.yaml").write_text(f"server:\n  query_workers: {workers}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="스레드 수"):
        create_app(config_dir=cfg, database_path=tmp_path / "db.sqlite3", data_root=tmp_path / "var",
                   query_pipeline=object.__new__(type("P", (), {"run": lambda self, q, s, r: None})))
