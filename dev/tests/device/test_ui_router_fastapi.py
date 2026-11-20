"""화면 API 라우터 연결 시험(ui_routes.create_ui_router·mount_ui, 8.4절).

엔드포인트 본체(UiEndpoints)는 test_ui_endpoints.py가 본다. 여기서는 FastAPI가 경로·메서드·본문·상태 코드를 본체와
제대로 잇는지만 본다. FastAPI가 없는 환경(dev/requirements.txt 설치 전)에서는 건너뛴다.
"""
from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from ondevice_rag.device.ui.ui_routes import UiReply, mount_ui  # noqa: E402


class StubEndpoints:
    """받은 인자를 기록하고 정해 둔 UiReply를 돌려준다."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def post_query(self, body):
        self.calls.append(("post_query", body))
        return UiReply(202, {"job_id": "j1", "question": "q"})

    def get_query(self, job_id):
        self.calls.append(("get_query", job_id))
        return UiReply(404, {"code": "JOB_NOT_FOUND", "message": "질문을 찾지 못했습니다."})

    def cancel_query(self, job_id):
        self.calls.append(("cancel_query", job_id))
        return UiReply(200, {"job_id": job_id, "state": "RUNNING"})

    def get_status(self):
        self.calls.append(("get_status",))
        return UiReply(200, {"mode_label": "내부망"})

    def post_offline_lock(self, body):
        self.calls.append(("post_offline_lock", body))
        return UiReply(503, {"code": "SETTINGS_WRITE_FAILED", "message": "설정을 저장하지 못했습니다."})

    def post_sync(self):
        self.calls.append(("post_sync",))
        return UiReply(409, {"code": "SYNC_RUNNING", "message": "이미 동기화 중입니다."})


@pytest.fixture
def client_and_stub():
    app = FastAPI()
    stub = StubEndpoints()
    mount_ui(app, stub)
    with TestClient(app) as client:
        yield client, stub


def test_chat_page_and_static_files(client_and_stub):
    client, _ = client_and_stub
    page = client.get("/")
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
    assert 'id="chat-app"' in page.text and 'data-autostart="1"' in page.text
    assert "/static/chat.js" in page.text and "/static/style.css" in page.text
    for name in ("chat.js", "style.css"):
        assert client.get(f"/static/{name}").status_code == 200


def test_routes_pass_bodies_and_status_codes(client_and_stub):
    client, stub = client_and_stub
    r = client.post("/ui/query", json={"question": "질문", "equipment": None})
    assert (r.status_code, r.json()) == (202, {"job_id": "j1", "question": "q"})
    assert r.headers["cache-control"] == "no-store"
    assert client.post("/ui/query").status_code == 202                 # 본문이 없어도 본체가 판단한다
    assert client.get("/ui/query/abc").status_code == 404
    assert client.post("/ui/query/abc/cancel").json() == {"job_id": "abc", "state": "RUNNING"}
    assert client.get("/ui/status").json() == {"mode_label": "내부망"}
    assert client.post("/ui/offline-lock", json={"locked": True}).status_code == 503
    assert client.post("/ui/sync").status_code == 409
    assert stub.calls == [
        ("post_query", {"question": "질문", "equipment": None}), ("post_query", None), ("get_query", "abc"),
        ("cancel_query", "abc"), ("get_status",), ("post_offline_lock", {"locked": True}), ("post_sync",),
    ]


def test_ui_routes_match_design_list(client_and_stub):
    # 8.4절의 단말기 화면 API 중 이 작업 범위(I-24~I-29)의 6개 + 대화 화면
    # app.routes를 읽지 않는다: FastAPI 0.162부터 include_router로 붙인 경로가 _IncludedRouter 안에 들어가 한 겹 읽기로는
    # 보이지 않는다. 공개된 app.openapi()로 /ui 경로를 보고, 대화 화면(GET /)은 include_in_schema=False라 openapi에
    # 없으므로 요청으로 확인한다.
    client, _ = client_and_stub
    paths = client.app.openapi()["paths"]
    routes = {(method.upper(), path) for path, item in paths.items() for method in item}
    for route in [("POST", "/ui/query"), ("GET", "/ui/query/{job_id}"), ("POST", "/ui/query/{job_id}/cancel"),
                  ("GET", "/ui/status"), ("POST", "/ui/offline-lock"), ("POST", "/ui/sync")]:
        assert route in routes, route
    assert client.get("/").status_code == 200
