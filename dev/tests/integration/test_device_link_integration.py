"""통합 시험: 단말기 연결 확인을 실제 부품으로 엮어 돌린다 (ISS-008, D-07~D-09·D-15·D-16·D-12).

단위 시험(dev/tests/device/test_connection_monitor.py)은 가짜 설정·가짜 신원·가짜 API만 쓴다. 여기서는
실제 단말기 DB(schema.sql), DeviceSettingsView, DeviceIdentityStore, ServerApiClient, ConnectionMonitor를
D-40 조립(device/main.py)과 같은 방식으로 잇고, 상대는 계약대로 답하는 가짜 서버(fake_device_server)다.
시간에 기대지 않게 확인 스레드 대신 ConnectionMonitor._check_once()를 한 번씩 부른다.
"""
from __future__ import annotations

import httpx
import pytest

from ondevice_rag.device.main import SCHEMA_PATH, SqliteConnector
from ondevice_rag.device.remote.device_identity_store import DeviceIdentityStore
from ondevice_rag.device.remote.server_api_client import ServerApiClient
from ondevice_rag.device.runtime.connection_monitor import ConnectionMonitor
from ondevice_rag.device.storage.device_settings_repository import DeviceSettingsView
from ondevice_rag.ragcore.database_initializer import initialize_database
from ondevice_rag.ragcore.domain.enums import DeviceStatus

from .fake_device_server import FakeDeviceServer


class Device:
    """D-40처럼 엮은 단말기 한 대. restart()는 같은 DB로 부품을 새로 만든다(재부팅)."""

    def __init__(self, db_path, server: FakeDeviceServer) -> None:
        self.db_path = db_path
        self.server = server
        initialize_database(db_path, SCHEMA_PATH)
        self.connect = SqliteConnector(db_path)
        self._build()

    def _build(self) -> None:
        holder: dict[str, DeviceIdentityStore] = {}
        self.api = ServerApiClient("http://server.test", token_provider=lambda: holder["identity"].token,
                                   transport=httpx.MockTransport(self.server.handle))
        self.identity = holder["identity"] = DeviceIdentityStore(self.connect, self.api, device_name="단말기-시험")
        self.settings = DeviceSettingsView(self.connect)
        self.identity.ensure_identity()
        self.monitor = ConnectionMonitor(self.settings, self.api, self.identity, interval_s=60.0)

    def restart(self) -> None:
        self.api.close()
        self._build()

    def check(self, times: int = 1):
        for _ in range(times):
            self.monitor._check_once()
        return self.monitor.current()

    def close(self) -> None:
        self.api.close()


@pytest.fixture
def server():
    return FakeDeviceServer(server_db_version=7, stale_warning_days=30)


@pytest.fixture
def device(tmp_path, server):
    d = Device(tmp_path / "device.db", server)
    yield d
    d.close()


def approved(device: Device) -> None:
    """등록 → 관리자 승인 → 토큰 수령까지 마친다."""
    device.check()
    device.server.approve(access_level=2)
    link = device.check()
    assert link.device_status is DeviceStatus.ACTIVE


# ---------------------------------------------------------------- 등록·승인 (5.5절)

def test_첫_실행은_등록_요청_뒤_승인_대기(device, server):
    link = device.check()
    registered = server.only_device()
    assert registered.device_id == device.identity.device_id and registered.device_name == "단말기-시험"
    assert link.reachable and link.device_status is DeviceStatus.PENDING
    assert device.settings.device_status is DeviceStatus.PENDING          # 실제 DB에 저장됨
    assert device.identity.token is None and device.settings.device_token is None


def test_승인되면_토큰을_받아_저장하고_heartbeat로_ACTIVE(device, server):
    device.check()
    server.approve(access_level=2)
    link = device.check()
    token = server.only_device().token
    assert token and device.identity.token == token and device.settings.device_token == token
    assert link.reachable and link.device_status is DeviceStatus.ACTIVE
    assert link.server_db_version == 7 and link.wipe_required is False and link.token_rejected is False
    assert device.settings.device_status is DeviceStatus.ACTIVE
    assert server.only_device().heartbeats[-1] == {"db_version": "0"}     # 동기화 전이면 0, 등급은 보내지 않음


def test_재시작해도_저장한_토큰으로_바로_연결(device, server):
    approved(device)
    token = server.only_device().token
    device.restart()
    before = len([r for r in server.requests if r[1].endswith("/credential")])
    link = device.check()
    assert link.reachable and link.device_status is DeviceStatus.ACTIVE
    assert device.identity.token == token
    assert len([r for r in server.requests if r[1].endswith("/credential")]) == before   # 다시 받지 않음


# ---------------------------------------------------------------- 연결 끊김 (D-07)

def test_서버가_꺼지면_두_번째_실패에서_끊김_마지막_상태는_유지(device, server):
    approved(device)
    server.down = True
    assert device.check().reachable is True                               # 한 번은 그대로
    link = device.check()
    assert link.reachable is False
    assert link.device_status is DeviceStatus.ACTIVE                      # 마지막으로 확인한 상태(6.3절)
    assert device.settings.device_status is DeviceStatus.ACTIVE
    server.down = False
    assert device.check().reachable is True                               # 돌아오면 바로 연결됨


# ---------------------------------------------------------------- 사용 중지 (5.5절)

def test_사용_중지되면_SUSPENDED를_저장하고_전체_삭제_지시를_받는다(device, server):
    approved(device)
    server.suspend()
    link = device.check()
    assert link.device_status is DeviceStatus.SUSPENDED
    assert link.wipe_required is True and link.wipe_seq == 1
    assert device.settings.device_status is DeviceStatus.SUSPENDED


# ---------------------------------------------------------------- 토큰 재설정·분실 (D-16)

def test_관리자가_토큰을_재설정하면_새_토큰으로_복구(device, server):
    approved(device)
    old = server.only_device().token
    server.reset_token()
    device.check()                                                        # heartbeat 401 → 새 토큰 수령
    new = server.only_device().token
    assert new and new != old
    assert device.identity.token == new and device.settings.device_token == new
    link = device.check()                                                 # 새 토큰으로 heartbeat
    assert link.reachable and link.device_status is DeviceStatus.ACTIVE and link.token_rejected is False


def test_토큰을_잃으면_token_rejected_상태는_ACTIVE로_저장(device, server):
    approved(device)
    with device.connect() as conn:                                        # 단말기 DB에서 토큰을 잃음
        conn.execute("DELETE FROM device_settings WHERE key = 'device_token'")
        conn.execute("UPDATE device_settings SET value = 'PENDING' WHERE key = 'device_status'")   # 저장 여부를 가리려고
    device.restart()
    link = device.check()
    assert link.token_rejected is True                                    # 관리자 토큰 재설정이 필요
    assert device.settings.device_status is DeviceStatus.ACTIVE           # 서버가 알려 준 사실은 저장
    server.reset_token()
    link = device.check()                                                 # 재설정 뒤 수령과 heartbeat가 한 번에
    assert link.token_rejected is False and link.reachable and device.identity.token == server.only_device().token


# ---------------------------------------------------------------- 오래된 DB 경고 기간 (D-08, ISS-130)

def test_heartbeat의_경고_기간을_저장한다(device, server):
    server.stale_warning_days = 14
    approved(device)
    with device.connect() as conn:
        row = conn.execute("SELECT value FROM device_settings WHERE key = 'stale_warning_days'").fetchone()
    assert row is not None and int(row[0]) == 14
    assert device.settings.stale_warning_days == 14
    server.stale_warning_days = 30                                        # 서버 설정이 바뀌면 다음 확인에서 따라감
    device.check()
    assert device.settings.stale_warning_days == 30


# ---------------------------------------------------------------- 등록 멱등·서버 DB 초기화

def test_같은_비밀값으로_다시_등록하면_현재_상태를_돌려받는다(device, server):
    approved(device)
    with device.connect() as conn:
        conn.execute("UPDATE device_settings SET value = 'false' WHERE key = 'registered'")
    device.restart()
    assert device.check().device_status is DeviceStatus.ACTIVE
    assert len(server.devices) == 1                                       # 새 단말기로 늘지 않음


def test_서버_DB가_초기화돼_단말기가_없으면_다시_등록한다(device, server):
    device.check()
    server.devices.clear()                                                # 서버가 단말기를 잊음(404 NOT_FOUND)
    device.check(times=2)
    assert server.only_device().device_id == device.identity.device_id    # 같은 신원으로 다시 등록
    assert server.only_device().status is DeviceStatus.PENDING



def test_저장한_경고_기간을_상태_표시가_읽는다(device, server):
    # D-08이 저장한 값으로 D-34(DeviceStatusPresenter)가 오래된 DB 경고를 판단한다
    from types import SimpleNamespace
    from ondevice_rag.device.ui.device_status_presenter import DeviceStatusPresenter
    from ondevice_rag.ragcore.domain.enums import OperatingMode
    server.stale_warning_days = 21
    approved(device)
    presenter = DeviceStatusPresenter(
        runtime=SimpleNamespace(decide_operating_mode=lambda: OperatingMode.INTERNAL),
        resources=SimpleNamespace(latest=lambda: None), link=device.monitor, connect=device.connect)
    assert presenter.snapshot().stale_warning_days == 21
