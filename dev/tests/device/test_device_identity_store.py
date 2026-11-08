"""DeviceIdentityStore(D-15, D-16) 테스트. httpx.MockTransport로 서버 없이 확인한다."""
from __future__ import annotations

import json
import os
import stat
import uuid

import httpx
import pytest

from ondevice_rag.device.models import ServerApiError
from ondevice_rag.device.remote.device_identity_store import DeviceIdentityStore
from ondevice_rag.device.remote.server_api_client import ServerApiClient


class FakeServer:
    """등록·토큰 수령만 흉내 내는 가짜 서버. 요청 기록을 calls에 남긴다."""

    def __init__(self):
        self.approved = False
        self.picked_up = False
        self.down = False
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("down")
        body = json.loads(request.content)
        self.calls.append((request.url.path, body))
        if request.url.path.endswith("/register"):
            return httpx.Response(200, json={"status": "PENDING"})
        if not self.approved:
            return httpx.Response(200, json={"status": "PENDING"})
        if self.picked_up:
            return httpx.Response(200, json={"status": "ACTIVE"})
        self.picked_up = True
        return httpx.Response(200, json={"status": "ACTIVE", "device_token": "tok-1"})

    def paths(self):
        return [p.rsplit("/", 1)[-1] for p, _ in self.calls]


@pytest.fixture
def server():
    return FakeServer()


def make_store(tmp_path, server) -> DeviceIdentityStore:
    store = None
    api = ServerApiClient(
        "https://server.test",
        token_provider=lambda: store.token,
        transport=httpx.MockTransport(server),
    )
    store = DeviceIdentityStore(tmp_path / "identity.json", api, device_name="pc-1")
    return store


# ---------------------------------------------------------------- D-15

def test_처음_실행하면_UUID와_32바이트_비밀값을_만든다(tmp_path, server):
    store = make_store(tmp_path, server)
    store.ensure_identity()
    data = json.loads((tmp_path / "identity.json").read_text(encoding="utf-8"))
    assert str(uuid.UUID(data["device_id"])) == data["device_id"]
    assert len(bytes.fromhex(data["reg_secret"])) == 32
    assert store.device_id == data["device_id"]


def test_여러_번_불러도_같은_값이_유지된다(tmp_path, server):
    store = make_store(tmp_path, server)
    store.ensure_identity()
    first = (store.device_id, (tmp_path / "identity.json").read_text(encoding="utf-8"))
    store.ensure_identity()
    assert (store.device_id, (tmp_path / "identity.json").read_text(encoding="utf-8")) == first


def test_다시_실행해도_파일의_값을_이어_쓴다(tmp_path, server):
    first = make_store(tmp_path, server)
    first.ensure_identity()
    second = make_store(tmp_path, server)
    second.ensure_identity()
    assert second.device_id == first.device_id


@pytest.mark.skipif(os.name == "nt", reason="Windows는 600 권한 개념이 없다")
def test_파일_권한은_소유자만_읽고_쓴다(tmp_path, server):
    make_store(tmp_path, server).ensure_identity()
    assert stat.S_IMODE((tmp_path / "identity.json").stat().st_mode) == 0o600


def test_파일이_깨졌으면_덮어쓰지_않고_오류를_낸다(tmp_path, server):
    path = tmp_path / "identity.json"
    path.write_text("not json", encoding="utf-8")
    with pytest.raises(ValueError):
        make_store(tmp_path, server).ensure_identity()
    assert path.read_text(encoding="utf-8") == "not json"


# ---------------------------------------------------------------- D-16

def test_승인_전에는_False이고_토큰이_없다(tmp_path, server):
    store = make_store(tmp_path, server)
    assert store.try_pickup_credential() is False
    assert store.token is None


def test_등록_요청에_device_id_이름_비밀값을_보낸다(tmp_path, server):
    store = make_store(tmp_path, server)
    store.try_pickup_credential()
    path, body = server.calls[0]
    assert path.endswith("/register")
    assert body["device_id"] == store.device_id
    assert body["device_name"] == "pc-1"
    assert len(bytes.fromhex(body["reg_secret"])) == 32


def test_등록은_한_번만_보내고_수령_요청은_계속_보낸다(tmp_path, server):
    store = make_store(tmp_path, server)
    store.try_pickup_credential()
    store.try_pickup_credential()
    assert server.paths() == ["register", "credential", "credential"]


def test_승인_뒤에는_토큰을_받아_보관하고_True(tmp_path, server):
    store = make_store(tmp_path, server)
    store.try_pickup_credential()
    server.approved = True
    assert store.try_pickup_credential() is True
    assert store.token == "tok-1"


def test_토큰이_있으면_서버에_묻지_않고_True(tmp_path, server):
    store = make_store(tmp_path, server)
    server.approved = True
    store.try_pickup_credential()
    count = len(server.calls)
    assert store.try_pickup_credential() is True
    assert len(server.calls) == count


def test_다시_실행해도_토큰과_등록_표시가_남아_있다(tmp_path, server):
    first = make_store(tmp_path, server)
    server.approved = True
    first.try_pickup_credential()
    server.calls.clear()

    second = make_store(tmp_path, server)
    assert second.try_pickup_credential() is True
    assert second.token == "tok-1"
    assert server.calls == []  # 서버에 아무것도 보내지 않았다


def test_토큰을_잃은_채_이미_수령된_경우는_False(tmp_path, server):
    store = make_store(tmp_path, server)
    server.approved = True
    server.picked_up = True
    assert store.try_pickup_credential() is False
    assert store.token is None


def test_서버에_연결하지_못하면_예외_없이_False이고_나중에_이어간다(tmp_path, server):
    store = make_store(tmp_path, server)
    server.down = True
    assert store.try_pickup_credential() is False
    assert server.calls == []

    server.down = False
    server.approved = True
    assert store.try_pickup_credential() is True
    assert server.paths() == ["register", "credential"]  # 실패했던 등록을 이번에 보냄


def test_서버가_오류_응답을_보내면_그대로_올린다(tmp_path):
    def reject(request):
        return httpx.Response(422, json={"code": "INVALID_INPUT", "message": "bad"})

    store = make_store(tmp_path, reject)
    with pytest.raises(ServerApiError):
        store.try_pickup_credential()


def test_토큰을_ServerApiClient가_요청마다_읽어_간다(tmp_path, server):
    store = make_store(tmp_path, server)
    with pytest.raises(ServerApiError):  # 토큰 받기 전
        store._api._auth_headers()
    server.approved = True
    store.try_pickup_credential()
    assert store._api._auth_headers() == {"Authorization": "Bearer tok-1"}
