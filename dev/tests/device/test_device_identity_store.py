"""DeviceIdentityStore(D-15, D-16) 테스트. httpx.MockTransport로 서버 없이, 실제 schema.sql DB로 확인한다."""
from __future__ import annotations

import json
import logging
import sqlite3
import uuid

import httpx
import pytest

from ondevice_rag.device.models import ServerApiError, ServerTimeout, ServerUnreachable
from ondevice_rag.device.remote.device_identity_store import DeviceIdentityStore
from ondevice_rag.device.remote.server_api_client import ServerApiClient
from ondevice_rag.device.storage.device_settings_repository import DeviceSettingsRepository


class FakeServer:
    """등록·토큰 수령만 흉내 내는 가짜 서버. 요청 기록을 calls에 남긴다."""

    def __init__(self):
        self.approved = False
        self.picked_up = False
        self.down = False
        self.timeout = False            # 응답이 제한 시간 안에 오지 않는다
        self.credential_down = False    # 등록 요청은 받지만 토큰 수령 요청에서 연결이 끊긴다
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("down")
        if self.timeout:
            raise httpx.ReadTimeout("slow")
        if self.credential_down and request.url.path.endswith("/credential"):
            raise httpx.ConnectError("credential down")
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


def make_store(connect, server) -> DeviceIdentityStore:
    store = None
    api = ServerApiClient(
        "https://server.test",
        token_provider=lambda: store.token,
        transport=httpx.MockTransport(server),
    )
    store = DeviceIdentityStore(connect, api, device_name="pc-1")
    return store


def saved_settings(connect) -> dict[str, str]:
    """device_settings에 실제로 저장된 내용."""
    with connect() as conn:
        return {row["key"]: row["value"] for row in conn.execute("SELECT key, value FROM device_settings")}


# ---------------------------------------------------------------- D-15

def test_처음_실행하면_UUID와_32바이트_비밀값을_device_settings에_저장한다(connect, server):
    store = make_store(connect, server)
    store.ensure_identity()
    saved = saved_settings(connect)
    assert str(uuid.UUID(saved["device_id"])) == saved["device_id"]
    assert len(bytes.fromhex(saved["reg_secret"])) == 32
    assert saved["device_name"] == "pc-1"
    assert saved["registered"] == "0"
    assert "device_token" not in saved
    assert store.device_id == saved["device_id"]


def test_여러_번_불러도_같은_값이_유지된다(connect, server):
    store = make_store(connect, server)
    store.ensure_identity()
    first = (store.device_id, saved_settings(connect))
    store.ensure_identity()
    assert (store.device_id, saved_settings(connect)) == first


def test_다시_실행해도_저장된_값을_이어_쓴다(connect, server):
    first = make_store(connect, server)
    first.ensure_identity()
    second = make_store(connect, server)
    second.ensure_identity()
    assert second.device_id == first.device_id


def test_저장된_신원이_불완전하면_덮어쓰지_않고_오류를_낸다(connect, server):
    with connect() as conn:
        conn.execute("INSERT INTO device_settings VALUES ('device_id', 'only-id')")
    before = saved_settings(connect)
    with pytest.raises(ValueError):
        make_store(connect, server).ensure_identity()
    assert saved_settings(connect) == before


def test_신원_값은_한_트랜잭션으로_저장돼_일부만_남지_않는다(db_path, server):
    """저장 도중 실패하면 device_id만 남는 일이 없어야 한다."""
    from contextlib import contextmanager

    class Boom(Exception):
        pass

    class FailingSettings(DeviceSettingsRepository):
        def set_if_absent(self, conn, values):
            conn.execute("INSERT INTO device_settings VALUES ('device_id', 'x')")
            raise Boom

    @contextmanager
    def connect():
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    api = ServerApiClient("https://server.test", transport=httpx.MockTransport(server))
    store = DeviceIdentityStore(connect, api, settings=FailingSettings())
    with pytest.raises(Boom):
        store.ensure_identity()
    assert saved_settings(connect) == {}


# ---------------------------------------------------------------- D-16

def test_승인_전에는_False이고_토큰이_없다(connect, server):
    store = make_store(connect, server)
    assert store.try_pickup_credential() is False
    assert store.token is None


def test_등록_요청에_device_id_이름_비밀값을_보낸다(connect, server):
    store = make_store(connect, server)
    store.try_pickup_credential()
    path, body = server.calls[0]
    assert path.endswith("/register")
    assert body["device_id"] == store.device_id
    assert body["device_name"] == "pc-1"
    assert len(bytes.fromhex(body["reg_secret"])) == 32


def test_등록은_한_번만_보내고_수령_요청은_계속_보낸다(connect, server):
    store = make_store(connect, server)
    store.try_pickup_credential()
    store.try_pickup_credential()
    assert server.paths() == ["register", "credential", "credential"]


def test_등록을_마치면_registered가_1로_저장된다(connect, server):
    store = make_store(connect, server)
    store.try_pickup_credential()
    assert saved_settings(connect)["registered"] == "1"


def test_승인_뒤에는_토큰을_받아_보관하고_True(connect, server):
    store = make_store(connect, server)
    store.try_pickup_credential()
    server.approved = True
    assert store.try_pickup_credential() is True
    assert store.token == "tok-1"
    assert saved_settings(connect)["device_token"] == "tok-1"


def test_토큰이_있으면_서버에_묻지_않고_True(connect, server):
    store = make_store(connect, server)
    server.approved = True
    store.try_pickup_credential()
    count = len(server.calls)
    assert store.try_pickup_credential() is True
    assert len(server.calls) == count


def test_다시_실행해도_토큰과_등록_표시가_남아_있다(connect, server):
    first = make_store(connect, server)
    server.approved = True
    first.try_pickup_credential()
    server.calls.clear()

    second = make_store(connect, server)
    assert second.try_pickup_credential() is True
    assert second.token == "tok-1"
    assert server.calls == []  # 서버에 아무것도 보내지 않았다


def test_등록만_마치고_재시작하면_등록_요청을_다시_보내지_않는다(connect, server):
    first = make_store(connect, server)
    first.try_pickup_credential()      # 승인 전: register + credential
    server.calls.clear()

    second = make_store(connect, server)
    assert second.try_pickup_credential() is False
    assert server.paths() == ["credential"]


def test_토큰을_잃은_채_이미_수령된_경우는_False(connect, server):
    store = make_store(connect, server)
    server.approved = True
    server.picked_up = True
    assert store.try_pickup_credential() is False
    assert store.token is None


def test_서버에_연결하지_못하면_False가_아니라_예외를_그대로_올리고_나중에_이어간다(connect, server):
    """False로 바꾸면 ConnectionMonitor가 "서버에 닿았고 승인 전"으로 읽어 서버가 꺼져도 연결됨이 된다."""
    store = make_store(connect, server)
    server.down = True
    with pytest.raises(ServerUnreachable):
        store.try_pickup_credential()
    assert server.calls == []

    server.down = False
    server.approved = True
    assert store.try_pickup_credential() is True
    assert server.paths() == ["register", "credential"]  # 실패했던 등록을 이번에 보냄


def test_제한_시간_안에_응답이_없어도_ServerTimeout을_그대로_올린다(connect, server):
    store = make_store(connect, server)
    server.timeout = True
    with pytest.raises(ServerTimeout):
        store.try_pickup_credential()


def test_연결_실패를_몇_번_겪어도_계속_예외이고_서버에_닿으면_정상으로_돌아온다(connect, server):
    store = make_store(connect, server)
    server.down = True
    for _ in range(3):
        with pytest.raises(ServerUnreachable):
            store.try_pickup_credential()
    server.down = False
    assert store.try_pickup_credential() is False      # 서버에 닿았고 승인 전: 이때만 False
    assert store.token is None


def test_등록은_됐는데_수령_요청에서_연결이_끊기면_다음_호출은_수령만_보낸다(connect, server):
    store = make_store(connect, server)
    server.credential_down = True
    with pytest.raises(ServerUnreachable):
        store.try_pickup_credential()
    assert server.paths() == ["register"]
    assert saved_settings(connect)["registered"] == "1"    # 등록은 이미 끝난 것으로 기록됨

    server.credential_down = False
    server.approved = True
    assert store.try_pickup_credential() is True
    assert server.paths() == ["register", "credential"]    # 등록 요청을 다시 보내지 않았다


def test_서버가_오류_응답을_보내면_그대로_올린다(connect):
    def reject(request):
        return httpx.Response(422, json={"code": "INVALID_INPUT", "message": "bad"})

    store = make_store(connect, reject)
    with pytest.raises(ServerApiError):
        store.try_pickup_credential()


def test_토큰을_ServerApiClient가_요청마다_읽어_간다(connect, server):
    store = make_store(connect, server)
    with pytest.raises(ServerApiError):  # 토큰 받기 전
        store._api._auth_headers()
    server.approved = True
    store.try_pickup_credential()
    assert store._api._auth_headers() == {"Authorization": "Bearer tok-1"}


# ---------------------------------------------------------------- 실제 조건 확인 뒤 보완 (docs: D-15·16·37 실제 DB 조건 테스트 결과)

def test_두_보관소가_동시에_처음_실행해도_device_id가_하나로_정해진다(connect, server):
    """이슈 1. 둘 다 '없음'을 본 뒤에 저장하도록 읽기 뒤에 지연을 넣어 경합을 강제로 만든다."""
    import threading
    import time

    class SlowRead(DeviceSettingsRepository):
        def get_many(self, conn, keys):
            result = super().get_many(conn, keys)
            time.sleep(0.05)
            return result

    stores = []
    for _ in range(2):
        holder = {}
        api = ServerApiClient("https://server.test", token_provider=lambda h=holder: h["s"].token,
                              transport=httpx.MockTransport(server))
        holder["s"] = DeviceIdentityStore(connect, api, device_name="pc-1", settings=SlowRead())
        stores.append(holder["s"])

    barrier = threading.Barrier(2)
    errors = []

    def run(store):
        barrier.wait()
        try:
            store.ensure_identity()
        except Exception as e:  # pragma: no cover - 실패 시 원인 표시용
            errors.append(e)

    threads = [threading.Thread(target=run, args=(s,)) for s in stores]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    saved = saved_settings(connect)
    assert stores[0].device_id == stores[1].device_id == saved["device_id"]
    assert stores[0]._reg_secret == stores[1]._reg_secret == saved["reg_secret"]


def test_등록_표시_저장에_실패해도_예외_없이_토큰_수령을_이어간다(connect, server):
    """이슈 2. 서버 등록은 이미 끝났으므로 DB 오류를 호출 쪽(ConnectionMonitor)에 올리지 않는다."""

    class RegisteredWriteFails(DeviceSettingsRepository):
        def set_many(self, conn, values):
            if "registered" in values:
                raise sqlite3.OperationalError("database is locked")
            super().set_many(conn, values)

    api = ServerApiClient("https://server.test", transport=httpx.MockTransport(server))
    store = DeviceIdentityStore(connect, api, device_name="pc-1", settings=RegisteredWriteFails())
    server.approved = True
    assert store.try_pickup_credential() is True
    assert server.paths() == ["register", "credential"]
    saved = saved_settings(connect)
    assert saved["registered"] == "0"          # 저장은 실패했고
    assert saved["device_token"] == "tok-1"    # 토큰 저장은 이어서 됐다


def test_등록_표시_저장에_실패해도_같은_실행에서는_등록을_다시_보내지_않는다(connect, server):
    class RegisteredWriteFails(DeviceSettingsRepository):
        def set_many(self, conn, values):
            if "registered" in values:
                raise sqlite3.OperationalError("database is locked")
            super().set_many(conn, values)

    api = ServerApiClient("https://server.test", transport=httpx.MockTransport(server))
    store = DeviceIdentityStore(connect, api, device_name="pc-1", settings=RegisteredWriteFails())
    store.try_pickup_credential()
    store.try_pickup_credential()
    assert server.paths() == ["register", "credential", "credential"]


@pytest.mark.parametrize("text, registered", [("1", True), ("TRUE", True), ("true", True), ("0", False), ("False", False)])
def test_저장된_registered는_저장소_get_bool과_같은_규칙으로_읽는다(connect, server, text, registered):
    """이슈 6. 'TRUE'를 미등록으로 읽어 등록을 다시 보내던 문제."""
    with connect() as conn:
        conn.executemany("INSERT INTO device_settings VALUES (?, ?)",
                         [("device_id", "id-1"), ("reg_secret", "ab"), ("registered", text)])
    make_store(connect, server).try_pickup_credential()
    assert ("register" in server.paths()) is (not registered)


def test_registered가_깨졌으면_key를_적어_경고하고_등록을_다시_보낸_뒤_고쳐_쓴다(connect, server, caplog):
    """ISS-082: 깨진 registered 하나로 신원 전체를 거부하지 않는다. 서버 등록은 멱등이라 다시 보내도 된다."""
    with connect() as conn:
        conn.executemany("INSERT INTO device_settings VALUES (?, ?)",
                         [("device_id", "id-1"), ("reg_secret", "ab"), ("registered", "yes")])
    store = make_store(connect, server)
    with caplog.at_level(logging.WARNING, logger="ondevice_rag.device.remote.device_identity_store"):
        store.ensure_identity()
    assert store.device_id == "id-1"
    [record] = [r for r in caplog.records if "registered" in r.getMessage()]
    assert record.levelno == logging.WARNING and "'yes'" in record.getMessage()
    assert server.calls == []                                   # 읽기만으로는 서버에 묻지 않는다
    store.try_pickup_credential()
    assert "register" in server.paths()
    assert saved_settings(connect)["registered"] == "1"          # 등록 뒤 올바른 값으로 다시 썼다


def test_registered가_깨져도_토큰이_있으면_서버에_묻지_않고_그_토큰을_쓴다(connect, server):
    with connect() as conn:
        conn.executemany("INSERT INTO device_settings VALUES (?, ?)",
                         [("device_id", "id-1"), ("reg_secret", "ab"), ("registered", "maybe"),
                          ("device_token", "tok-9")])
    store = make_store(connect, server)
    assert store.try_pickup_credential() is True
    assert store.token == "tok-9" and server.calls == []


def test_registered가_BLOB이어도_신원을_거부하지_않는다(connect, server):
    with connect() as conn:
        conn.executemany("INSERT INTO device_settings VALUES (?, ?)",
                         [("device_id", "id-1"), ("reg_secret", "ab"), ("registered", b"\x01")])
    store = make_store(connect, server)
    store.ensure_identity()
    assert store.device_id == "id-1"


# ---------------------------------------------------------------- 토큰 저장 실패 후 재시도 (docs: 이슈 3)

class TokenWriteFlaky(DeviceSettingsRepository):
    """device_token을 쓰는 set_many가 fail=True인 동안 실패한다. 호출 횟수도 센다."""

    def __init__(self):
        self.fail = False
        self.token_writes = 0

    def set_many(self, conn, values):
        if "device_token" in values:
            self.token_writes += 1
            if self.fail:
                raise sqlite3.OperationalError("database is locked")
        super().set_many(conn, values)


def make_flaky_store(connect, server):
    flaky = TokenWriteFlaky()
    api = ServerApiClient("https://server.test", transport=httpx.MockTransport(server))
    return DeviceIdentityStore(connect, api, device_name="pc-1", settings=flaky), flaky


def test_토큰_저장에_실패해도_True이고_다음_호출에서_서버에_묻지_않고_다시_저장한다(connect, server):
    store, flaky = make_flaky_store(connect, server)
    server.approved = True
    flaky.fail = True
    assert store.try_pickup_credential() is True      # 서버에서 토큰은 받았고 저장은 실패
    assert "device_token" not in saved_settings(connect)
    calls_before = len(server.calls)

    flaky.fail = False
    assert store.try_pickup_credential() is True      # 다음 호출에서 저장
    assert saved_settings(connect)["device_token"] == "tok-1"
    assert len(server.calls) == calls_before          # 서버에는 다시 묻지 않았다


class ConnectFailsOnTokenWrite:
    """토큰을 쓰는 연결만 sqlite3.Error가 아닌 예외(폴더 만들기 OSError 등)로 실패하게 하는 연결 함수 감싸개."""

    def __init__(self, connect, error):
        self._connect = connect
        self.error = error
        self.fail = False

    def __call__(self):
        if self.fail:
            raise self.error
        return self._connect()


@pytest.mark.parametrize("error", [OSError("폴더를 만들 수 없음"), PermissionError("권한 없음"), RuntimeError("뜻밖의 오류")])
def test_연결_함수가_sqlite3_Error가_아닌_예외를_내도_토큰을_잃지_않고_다시_저장한다(connect, server, error, caplog):
    """ISS-081: 예전에는 sqlite3.Error만 잡아 '저장 안 됨' 표시가 남지 않았고, 예외가 올라가 토큰을 잃었다."""
    wrapped = ConnectFailsOnTokenWrite(connect, error)
    store = make_store(wrapped, server)
    store.ensure_identity()
    server.approved = True
    wrapped.fail = True
    with caplog.at_level(logging.ERROR, logger="ondevice_rag.device.remote.device_identity_store"):
        assert store.try_pickup_credential() is True
    assert store.token == "tok-1"
    assert any(r.levelno == logging.ERROR for r in caplog.records)
    calls_before = len(server.calls)
    assert store.try_pickup_credential() is True                  # 계속 실패해도 예외 없이 True
    wrapped.fail = False
    assert store.try_pickup_credential() is True                  # 다음 확인에서 저장
    assert saved_settings(connect)["device_token"] == "tok-1"
    assert len(server.calls) == calls_before                      # 서버에 다시 묻지 않았다


def test_등록_표시_저장이_sqlite3_Error가_아닌_예외로_실패해도_토큰_수령을_이어_간다(connect, server):
    wrapped = ConnectFailsOnTokenWrite(connect, OSError("폴더를 만들 수 없음"))
    store = make_store(wrapped, server)
    store.ensure_identity()
    wrapped.fail = True
    assert store.try_pickup_credential() is False                  # 승인 전. 예외는 올라오지 않는다
    assert server.paths() == ["register", "credential"]


def test_저장에_성공하면_그_뒤로는_DB에_쓰지_않는다(connect, server):
    store, flaky = make_flaky_store(connect, server)
    server.approved = True
    flaky.fail = True
    store.try_pickup_credential()
    flaky.fail = False
    store.try_pickup_credential()
    writes = flaky.token_writes
    for _ in range(3):
        assert store.try_pickup_credential() is True
    assert flaky.token_writes == writes


def test_처음부터_저장에_성공하면_재시도_쓰기가_없다(connect, server):
    store, flaky = make_flaky_store(connect, server)
    server.approved = True
    store.try_pickup_credential()
    store.try_pickup_credential()
    assert flaky.token_writes == 1


def test_계속_실패해도_예외_없이_True이고_토큰은_메모리에_유지된다(connect, server):
    store, flaky = make_flaky_store(connect, server)
    server.approved = True
    flaky.fail = True
    for _ in range(4):
        assert store.try_pickup_credential() is True
    assert store.token == "tok-1"
    assert flaky.token_writes == 4        # 호출 때마다 다시 시도했다
    assert "device_token" not in saved_settings(connect)


def test_첫_실패만_ERROR이고_재시도_실패는_DEBUG이며_성공하면_INFO(connect, server, caplog):
    import logging

    store, flaky = make_flaky_store(connect, server)
    server.approved = True
    flaky.fail = True
    with caplog.at_level(logging.DEBUG, logger="ondevice_rag.device.remote.device_identity_store"):
        store.try_pickup_credential()
        store.try_pickup_credential()
        store.try_pickup_credential()
        flaky.fail = False
        store.try_pickup_credential()
    levels = [r.levelno for r in caplog.records if "토큰" in r.getMessage()]
    assert levels.count(logging.ERROR) == 1
    assert levels.count(logging.INFO) == 1
    assert levels.count(logging.DEBUG) >= 2
    assert logging.WARNING not in levels


def test_재시도로_저장한_뒤_재시작하면_토큰을_이어_쓴다(connect, server):
    store, flaky = make_flaky_store(connect, server)
    server.approved = True
    flaky.fail = True
    store.try_pickup_credential()
    flaky.fail = False
    store.try_pickup_credential()
    server.calls.clear()

    restarted = make_store(connect, server)
    assert restarted.try_pickup_credential() is True
    assert restarted.token == "tok-1"
    assert server.calls == []


def test_저장하기_전에_재시작하면_토큰을_잃는다_알려진_한계(connect, server):
    """재시도 전에 프로세스가 끝나면 복구할 수 없다. 서버가 토큰을 한 번만 내려주기 때문이다."""
    store, flaky = make_flaky_store(connect, server)
    server.approved = True
    flaky.fail = True
    store.try_pickup_credential()

    restarted = make_store(connect, server)
    assert restarted.try_pickup_credential() is False
    assert restarted.token is None


# ---------------------------------------------------------------- 깨진 저장값을 읽다 실패해도 반쪽 상태로 남지 않는다 (PR #7 작성자 검토 3-2)

def put_identity(connect, **values):
    with connect() as conn:
        conn.executemany("INSERT INTO device_settings VALUES (?, ?)", list(values.items()))


def test_깨진_registered가_있어도_토큰까지_한꺼번에_읽고_서버에_묻지_않는다(connect, server):
    """ISS-082 뒤: 깨진 registered는 신원을 거부하지 않는다. 반쪽 상태(토큰을 모르는 채 등록을 다시 보냄)도 생기지 않는다."""
    put_identity(connect, device_id="dev-1", reg_secret="ab", registered="maybe", device_token="tok-1")
    store = make_store(connect, server)
    for _ in range(3):
        store.ensure_identity()
        assert store.try_pickup_credential() is True
    assert store.device_id == "dev-1" and store.token == "tok-1"
    assert server.calls == []          # 등록도, 수령 요청도 보내지 않았다


def test_device_id만_있는_불완전한_신원도_계속_오류이고_반쪽으로_남지_않는다(connect, server):
    put_identity(connect, device_id="dev-1")
    store = make_store(connect, server)
    for _ in range(3):
        with pytest.raises(ValueError):
            store.ensure_identity()
    assert store.device_id is None
    assert server.calls == []


# ---------------------------------------------------------------- 토큰 복구 recover_credential (서버의 관리자 토큰 재설정 뒤)

class RecoveryServer:
    """관리자 토큰 재설정을 흉내 내는 가짜 서버. 승인된 상태로 시작하고, reset()할 때마다 새 토큰을 한 번 준다."""

    def __init__(self):
        self.picked_up = False
        self.issued = 0
        self.suspended = False
        self.wrong_secret = False   # 등록 비밀값 불일치(401)
        self.missing = False        # 서버에 단말기 없음(404 NOT_FOUND). 등록 요청을 받으면 레코드가 생겨 풀린다
        self.heal_on_register = True   # False면 등록해도 계속 404(서버가 계속 없다고 답하는 경우)
        self.codeless_404 = False   # 본문에 code가 없는 404(경로 오류 등)
        self.register_status = "PENDING"
        self.register_down = False  # 등록 요청만 연결이 끊긴다
        self.approved = True        # False면 수령 요청에 승인 전(PENDING)이라고 답한다(404 뒤 재등록으로 생긴 새 레코드)
        self.down = False
        self.timeout = False
        self.calls: list[tuple[str, float]] = []   # (경로 끝, 읽기 제한 시간)

    def reset(self):
        self.picked_up = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("down")
        if self.timeout:
            raise httpx.ReadTimeout("slow")
        if self.register_down and request.url.path.endswith("/register"):
            raise httpx.ConnectError("register down")
        self.calls.append((request.url.path.rsplit("/", 1)[-1], request.extensions["timeout"]["read"]))
        if request.url.path.endswith("/register"):
            if self.missing and self.heal_on_register:
                self.missing = False
                self.picked_up = False   # 새 승인 대기 레코드: 승인 전
                self.approved = False
            return httpx.Response(200, json={"status": self.register_status})
        if self.wrong_secret:
            return httpx.Response(401, json={"code": "TOKEN_INVALID", "message": "등록 비밀값 불일치"})
        if self.codeless_404:
            return httpx.Response(404, json={"detail": "Not Found"})
        if self.missing:
            return httpx.Response(404, json={"code": "NOT_FOUND", "message": "없는 단말기"})
        if self.suspended:
            return httpx.Response(200, json={"status": "SUSPENDED"})
        if not self.approved:
            return httpx.Response(200, json={"status": "PENDING"})
        if self.picked_up:
            return httpx.Response(200, json={"status": "ACTIVE"})
        self.picked_up = True
        self.issued += 1
        return httpx.Response(200, json={"status": "ACTIVE", "device_token": f"tok-{self.issued}"})


@pytest.fixture
def rserver():
    return RecoveryServer()


def picked_store(connect, rserver):
    """첫 토큰(tok-1)을 받아 저장한 보관소. 서버 요청 기록은 비운다."""
    store = make_store(connect, rserver)
    assert store.try_pickup_credential() is True and store.token == "tok-1"
    rserver.calls.clear()
    return store


def test_재설정_뒤_복구하면_새_토큰으로_바꾸고_저장한다(connect, rserver):
    from ondevice_rag.device.remote.device_identity_store import RECOVERY_TIMEOUT_S

    store = picked_store(connect, rserver)
    rserver.reset()
    reply = store.recover_credential("tok-1")
    assert reply is not None and reply.status.value == "ACTIVE" and reply.device_token == "tok-2"
    assert store.token == "tok-2"
    assert saved_settings(connect)["device_token"] == "tok-2"
    assert rserver.calls == [("credential", RECOVERY_TIMEOUT_S)]   # 등록은 다시 보내지 않고, 서버 DB 대기보다 긴 제한 시간
    assert RECOVERY_TIMEOUT_S == 12.0 and RECOVERY_TIMEOUT_S > 10.0   # 서버 DB 잠금 대기(10초)보다 길어야 새 토큰을 잃지 않는다


def test_복구한_토큰은_재시작해도_이어_쓰고_서버에_묻지_않는다(connect, rserver):
    store = picked_store(connect, rserver)
    rserver.reset()
    store.recover_credential("tok-1")
    rserver.calls.clear()
    restarted = make_store(connect, rserver)
    assert restarted.try_pickup_credential() is True
    assert restarted.token == "tok-2"
    assert rserver.calls == []


@pytest.mark.parametrize("suspended, status", [(False, "ACTIVE"), (True, "SUSPENDED")])
def test_새_토큰이_없으면_옛_토큰을_지우지_않고_응답_상태를_돌려준다(connect, rserver, suspended, status):
    store = picked_store(connect, rserver)   # 재설정하지 않았다: 서버는 "이미 수령"
    rserver.suspended = suspended
    reply = store.recover_credential("tok-1")
    assert reply is not None and reply.status.value == status and reply.device_token is None
    assert store.token == "tok-1"
    assert saved_settings(connect)["device_token"] == "tok-1"


def test_거절된_토큰과_지금_토큰이_다르면_서버에_묻지_않고_None(connect, rserver):
    store = picked_store(connect, rserver)
    rserver.reset()
    assert store.recover_credential("old-token") is None
    assert rserver.calls == []
    assert store.token == "tok-1"


def test_복구한_뒤_같은_거절_토큰으로_다시_불러도_서버에_묻지_않는다(connect, rserver):
    store = picked_store(connect, rserver)
    rserver.reset()
    store.recover_credential("tok-1")
    rserver.calls.clear()
    assert store.recover_credential("tok-1") is None
    assert rserver.calls == [] and store.token == "tok-2"


def test_토큰이_없으면_서버에_묻지_않고_None(connect, rserver):
    store = make_store(connect, rserver)
    store.ensure_identity()
    assert store.recover_credential("tok-1") is None
    assert rserver.calls == []


@pytest.mark.parametrize(
    "flag, error, status",
    [("down", ServerUnreachable, None), ("timeout", ServerTimeout, None),
     ("wrong_secret", ServerApiError, 401), ("codeless_404", ServerApiError, 404)],
)
def test_서버_오류는_그대로_올리고_옛_토큰을_그대로_둔다(connect, rserver, flag, error, status):
    store = picked_store(connect, rserver)
    rserver.reset()
    setattr(rserver, flag, True)
    with pytest.raises(error) as e:
        store.recover_credential("tok-1")
    if status is not None:
        assert e.value.status == status
    assert store.token == "tok-1"
    assert saved_settings(connect)["device_token"] == "tok-1"


def test_복구_중_잘못된_404는_재등록하지_않는다(connect, rserver):
    store = picked_store(connect, rserver)
    rserver.codeless_404 = True
    with pytest.raises(ServerApiError):
        store.recover_credential("tok-1")
    assert [name for name, _ in rserver.calls] == ["credential"]    # 등록 요청 없음
    assert store.token == "tok-1"


def test_멈추는_중이면_404_뒤_다시_등록하지_않고_옛_토큰을_둔다(connect, rserver):
    """ISS-154 ⑥: 수령 요청과 다시 등록이 이어지면 stop()이 기다리는 시간을 넘긴다. 멈추는 중이면 다시 등록을 건너뛴다."""
    store = picked_store(connect, rserver)
    rserver.missing = True
    assert store.recover_credential("tok-1", should_stop=lambda: True) is None
    assert [name for name, _ in rserver.calls] == ["credential"]    # 등록 요청 없음
    assert store.token == "tok-1" and saved_settings(connect)["device_token"] == "tok-1"


def test_멈추는_중이_아니면_404_뒤_다시_등록한다(connect, rserver):
    store = picked_store(connect, rserver)
    rserver.missing = True
    reply = store.recover_credential("tok-1", should_stop=lambda: False)
    assert reply is not None and reply.status.value == "PENDING"
    assert [name for name, _ in rserver.calls] == ["credential", "register"]


def test_멈춤_확인은_404일_때만_부른다(connect, rserver):
    store = picked_store(connect, rserver)
    rserver.reset()
    asked = []
    reply = store.recover_credential("tok-1", should_stop=lambda: asked.append(1) or True)
    assert reply is not None and reply.device_token == "tok-2" and asked == []   # 새 토큰은 멈추는 중이어도 받아 둔다


def test_멈추는_중이면_토큰_수령_경로의_다음_요청을_보내지_않는다(connect, server):
    """ISS-154 ⑥: 등록 → 수령이 이어지는 첫 수령 경로에서도 멈추는 중이면 다음 요청을 보내지 않는다."""
    store = make_store(connect, server)
    assert store.try_pickup_credential(should_stop=lambda: True) is False
    assert server.calls == []                                    # 등록도 보내지 않았다
    calls = iter([False, True])                                  # 등록 전에는 멈추지 않음, 수령 전에는 멈춤
    assert store.try_pickup_credential(should_stop=lambda: next(calls)) is False
    assert server.paths() == ["register"]                        # 수령은 보내지 않았다
    server.approved = True
    assert store.try_pickup_credential(should_stop=lambda: False) is True   # 다음 실행에서 이어서 받는다
    assert store.token == "tok-1"


def test_토큰_없는_경로의_404_뒤에도_멈추는_중이면_다시_등록하지_않는다(connect, rserver):
    store = lost_token_store(connect, rserver)
    rserver.missing = True
    calls = iter([False, True])                                  # 첫 수령은 보내고, 404 뒤에는 멈춤
    assert store.try_pickup_credential(should_stop=lambda: next(calls)) is False
    assert [name for name, _ in rserver.calls] == ["credential"]


# ---------------------------------------------------------------- 서버에 단말기가 없을 때(404) 재등록

def test_복구_중_404면_재등록하고_옛_토큰을_지우고_승인_대기를_돌려준다(connect, rserver):
    from ondevice_rag.device.remote.device_identity_store import RECOVERY_TIMEOUT_S

    store = picked_store(connect, rserver)
    rserver.missing = True
    reply = store.recover_credential("tok-1")
    assert reply is not None and reply.status.value == "PENDING" and reply.device_token is None
    assert rserver.calls == [("credential", RECOVERY_TIMEOUT_S), ("register", RECOVERY_TIMEOUT_S)]
    assert store.token is None
    assert "device_token" not in saved_settings(connect)


def test_재등록_뒤에는_일반_승인_대기_흐름으로_새_토큰을_받는다(connect, rserver):
    store = picked_store(connect, rserver)
    rserver.missing = True
    store.recover_credential("tok-1")
    assert store.try_pickup_credential() is False          # 서버가 아직 승인 전
    assert store.last_pickup_status.value == "PENDING"
    rserver.approved = True                                 # 관리자가 다시 승인
    assert store.try_pickup_credential() is True and store.token == "tok-2"
    assert store.last_pickup_status is None
    assert saved_settings(connect)["device_token"] == "tok-2"


def test_재등록_응답이_승인_대기가_아니면_옛_토큰을_지우지_않는다(connect, rserver):
    store = picked_store(connect, rserver)
    rserver.missing = True
    rserver.register_status = "ACTIVE"
    reply = store.recover_credential("tok-1")
    assert reply.status.value == "ACTIVE"
    assert store.token == "tok-1" and saved_settings(connect)["device_token"] == "tok-1"


def test_재등록_요청이_실패하면_예외를_올리고_옛_토큰을_둔다(connect, rserver):
    store = picked_store(connect, rserver)
    rserver.missing = True
    rserver.register_down = True
    with pytest.raises(ServerUnreachable):
        store.recover_credential("tok-1")
    assert store.token == "tok-1" and saved_settings(connect)["device_token"] == "tok-1"


def test_옛_토큰을_DB에서_지우지_못해도_메모리에서는_지우고_예외가_없다(connect, rserver, caplog):
    import logging

    class DeleteFails(DeviceSettingsRepository):
        def delete_many(self, conn, keys):
            raise sqlite3.OperationalError("database is locked")

    api = ServerApiClient("https://server.test", transport=httpx.MockTransport(rserver))
    store = DeviceIdentityStore(connect, api, device_name="pc-1", settings=DeleteFails())
    assert store.try_pickup_credential() is True
    rserver.missing = True
    with caplog.at_level(logging.WARNING, logger="ondevice_rag.device.remote.device_identity_store"):
        reply = store.recover_credential("tok-1")
    assert reply.status.value == "PENDING" and store.token is None
    assert saved_settings(connect)["device_token"] == "tok-1"    # DB에는 남았다(재시작하면 401 → 다시 이 경로)
    assert "지우지 못했습니다" in caplog.text and "tok-1" not in caplog.text


def test_옛_토큰_삭제가_sqlite3_Error가_아닌_예외로_실패해도_PENDING을_돌려준다(connect, rserver, caplog):
    """ISS-081: 다시 등록 뒤 옛 토큰을 지우는 연결이 OSError 등을 내도 예외 없이 메모리에서는 지운다."""
    class DeleteFails(DeviceSettingsRepository):
        def delete_many(self, conn, keys):
            raise OSError("폴더를 만들 수 없음")

    api = ServerApiClient("https://server.test", transport=httpx.MockTransport(rserver))
    store = DeviceIdentityStore(connect, api, device_name="pc-1", settings=DeleteFails())
    assert store.try_pickup_credential() is True
    rserver.missing = True
    with caplog.at_level(logging.WARNING, logger="ondevice_rag.device.remote.device_identity_store"):
        reply = store.recover_credential("tok-1")
    assert reply.status.value == "PENDING" and store.token is None
    assert "지우지 못했습니다" in caplog.text


def lost_token_store(connect, rserver):
    """이미 등록하고 토큰을 받았다가 토큰을 잃은 보관소(registered는 참, 토큰 없음). 서버 요청 기록은 비운다."""
    store = picked_store(connect, rserver)
    store._token = None
    return store


def test_토큰_없는_경로_404면_다시_등록하고_한_번만_다시_묻는다(connect, rserver):
    store = lost_token_store(connect, rserver)
    rserver.missing = True                                   # 서버 DB가 초기화됐다
    assert store.try_pickup_credential() is False
    assert [name for name, _ in rserver.calls] == ["credential", "register", "credential"]
    assert store.last_pickup_status.value == "PENDING"


def test_재등록_뒤에도_404면_그대로_올리고_더_반복하지_않는다(connect, rserver):
    store = lost_token_store(connect, rserver)
    rserver.missing = True
    rserver.heal_on_register = False
    with pytest.raises(ServerApiError) as e:
        store.try_pickup_credential()
    assert e.value.status == 404
    assert [name for name, _ in rserver.calls] == ["credential", "register", "credential"]   # 재등록·다시 묻기 한 번씩


def test_토큰_없는_경로의_잘못된_404는_재등록하지_않는다(connect, rserver):
    store = lost_token_store(connect, rserver)
    rserver.codeless_404 = True
    with pytest.raises(ServerApiError):
        store.try_pickup_credential()
    assert [name for name, _ in rserver.calls] == ["credential"]


# ---------------------------------------------------------------- last_pickup_status

@pytest.mark.parametrize("flag, status", [("suspended", "SUSPENDED"), (None, "ACTIVE")])
def test_토큰_없는_응답의_상태를_기억한다(connect, rserver, flag, status):
    store = picked_store(connect, rserver)
    store._token = None                                      # 토큰을 잃은 단말기(서버는 이미 수령으로 기록)
    if flag:
        setattr(rserver, flag, True)
    assert store.try_pickup_credential() is False
    assert store.last_pickup_status.value == status


def test_재등록_뒤_다음_수령은_등록을_다시_보내지_않는다(connect, rserver):
    store = lost_token_store(connect, rserver)
    rserver.missing = True
    assert store.try_pickup_credential() is False
    rserver.calls.clear()
    assert store.try_pickup_credential() is False
    assert [name for name, _ in rserver.calls] == ["credential"]


def test_토큰이_생긴_뒤_가진_토큰으로_True를_줄_때도_상태를_지운다(connect, rserver):
    store = lost_token_store(connect, rserver)
    assert store.try_pickup_credential() is False and store.last_pickup_status.value == "ACTIVE"
    store._token = "tok-x"                                   # 다른 경로로 토큰이 생겼다
    assert store.try_pickup_credential() is True
    assert store.last_pickup_status is None


@pytest.mark.parametrize("status, code", [(500, "NOT_FOUND"), (403, "NOT_FOUND")])
def test_상태가_404가_아니면_NOT_FOUND_code여도_재등록하지_않는다(connect, rserver, status, code):
    store = lost_token_store(connect, rserver)
    original = rserver.__call__

    def odd(request):
        if request.url.path.endswith("/credential"):
            rserver.calls.append(("credential", 0))
            return httpx.Response(status, json={"code": code, "message": "x"})
        return original(request)

    api = ServerApiClient("https://server.test", transport=httpx.MockTransport(odd))
    store._api = api
    with pytest.raises(ServerApiError):
        store.try_pickup_credential()
    assert [name for name, _ in rserver.calls] == ["credential"]


def test_토큰을_받거나_가지고_있으면_상태는_None(connect, rserver):
    store = make_store(connect, rserver)
    assert store.last_pickup_status is None                  # 아직 묻지 않았다
    assert store.try_pickup_credential() is True             # 토큰 수령
    assert store.last_pickup_status is None
    assert store.try_pickup_credential() is True             # 이미 가짐
    assert store.last_pickup_status is None


def test_토큰이_생기면_이전에_기억한_상태를_지운다(connect, rserver):
    store = picked_store(connect, rserver)
    store._token = None
    assert store.try_pickup_credential() is False and store.last_pickup_status.value == "ACTIVE"
    rserver.reset()                                          # 관리자 토큰 재설정
    assert store.try_pickup_credential() is True
    assert store.last_pickup_status is None


def test_새_토큰_저장에_실패하면_메모리에_두고_다음_확인_때_다시_저장한다(connect, rserver, caplog):
    import logging

    store, flaky = make_flaky_store(connect, rserver)
    assert store.try_pickup_credential() is True             # tok-1 저장 성공
    rserver.reset()
    flaky.fail = True
    with caplog.at_level(logging.ERROR, logger="ondevice_rag.device.remote.device_identity_store"):
        reply = store.recover_credential("tok-1")
    assert reply.device_token == "tok-2" and store.token == "tok-2"
    assert saved_settings(connect)["device_token"] == "tok-1"   # DB에는 거절된 옛 토큰이 남았다
    assert "관리자 토큰 재설정" in caplog.text
    assert "tok-2" not in caplog.text and "tok-1" not in caplog.text
    rserver.calls.clear()

    flaky.fail = False
    assert store.try_pickup_credential() is True             # 서버에 묻지 않고 저장만 다시
    assert saved_settings(connect)["device_token"] == "tok-2"
    assert rserver.calls == []


def test_복구한_새_토큰_저장이_sqlite3_Error가_아닌_예외로_실패해도_새_토큰을_쓰고_다시_저장한다(connect, rserver, caplog):
    """ISS-081: recover_credential의 저장 실패도 모든 예외에서 '저장 안 됨'을 남긴다."""
    wrapped = ConnectFailsOnTokenWrite(connect, OSError("폴더를 만들 수 없음"))
    store = make_store(wrapped, rserver)
    assert store.try_pickup_credential() is True             # tok-1 저장 성공
    rserver.reset()
    wrapped.fail = True
    with caplog.at_level(logging.ERROR, logger="ondevice_rag.device.remote.device_identity_store"):
        reply = store.recover_credential("tok-1")
    assert reply.device_token == "tok-2" and store.token == "tok-2"
    assert any(r.levelno == logging.ERROR for r in caplog.records)
    rserver.calls.clear()
    wrapped.fail = False
    assert store.try_pickup_credential() is True             # 서버에 묻지 않고 저장만 다시
    assert saved_settings(connect)["device_token"] == "tok-2"
    assert rserver.calls == []


def test_새_토큰을_저장하면_앞서_저장하지_못한_표시도_지운다(connect, rserver):
    store, flaky = make_flaky_store(connect, rserver)
    flaky.fail = True
    store.try_pickup_credential()                            # tok-1은 메모리에만
    flaky.fail = False
    rserver.reset()
    store.recover_credential("tok-1")
    assert saved_settings(connect)["device_token"] == "tok-2"
    writes = flaky.token_writes
    assert store.try_pickup_credential() is True
    assert flaky.token_writes == writes                      # 다시 저장하지 않는다


# ---------------------------------------------------------------- ISS-226 서버 DB가 새로 생겼을 때 전체 재동기화

def test_full_resync_count_matches_the_sync_agent():
    from ondevice_rag.device.remote.device_identity_store import FULL_RESYNC_FAIL_COUNT
    from ondevice_rag.device.sync.device_sync_agent import FAIL_COUNT_FOR_FULL_RESYNC

    assert FULL_RESYNC_FAIL_COUNT == FAIL_COUNT_FOR_FULL_RESYNC


def test_recovery_404_reregistration_marks_full_resync(connect, rserver):
    """ISS-226: 토큰 복구 중 404로 다시 등록해 새 승인 대기가 되면 다음 동기화를 전체 재동기화로 표시한다."""
    store = picked_store(connect, rserver)
    rserver.missing = True
    store.recover_credential("tok-1")
    saved = saved_settings(connect)
    assert "device_token" not in saved and saved["sync_fail_count"] == "3"


def test_token_less_404_reregistration_marks_full_resync(connect, rserver):
    store = lost_token_store(connect, rserver)
    rserver.missing = True
    store.try_pickup_credential()
    assert saved_settings(connect)["sync_fail_count"] == "3"


def test_full_resync_mark_does_not_lower_a_higher_fail_count(connect, rserver):
    store = picked_store(connect, rserver)
    with connect() as conn:
        conn.execute("INSERT INTO device_settings VALUES ('sync_fail_count', '5')")
    rserver.missing = True
    store.recover_credential("tok-1")
    assert saved_settings(connect)["sync_fail_count"] == "5"


def test_reregistration_that_is_not_pending_does_not_mark_full_resync(connect, rserver):
    store = picked_store(connect, rserver)
    rserver.missing = True
    rserver.register_status = "ACTIVE"
    store.recover_credential("tok-1")
    assert "sync_fail_count" not in saved_settings(connect)
