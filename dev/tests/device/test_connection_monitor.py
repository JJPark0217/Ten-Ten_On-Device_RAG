"""ConnectionMonitor 시험(D-07 heartbeat, D-08 단말기 상태 저장, D-09 멈춤·조회·알림)."""

from __future__ import annotations

import logging
import time
from types import SimpleNamespace

import pytest

from ondevice_rag.device.models import LinkStatus, ServerApiError, ServerTimeout, ServerUnreachable
from ondevice_rag.device.runtime.adaptive_runtime_controller import AdaptiveRuntimeController
from ondevice_rag.device.runtime.connection_monitor import ConnectionMonitor
from ondevice_rag.ragcore.domain.api_schemas import HeartbeatReply
from ondevice_rag.ragcore.domain.enums import DeviceStatus, OperatingMode

ACTIVE, PENDING, SUSPENDED = DeviceStatus.ACTIVE, DeviceStatus.PENDING, DeviceStatus.SUSPENDED


def _reply(status=ACTIVE, db=57, sync=False, wipe=False, results=False) -> HeartbeatReply:
    return HeartbeatReply(
        device_status=status,
        access_level=2,
        server_db_version=db,
        sync_required=sync,
        wipe_required=wipe,
        stale_warning_days=7,
        results_ready=results,
    )


def _next(results: list):
    """정해 둔 결과를 차례로 꺼낸다. 마지막 것은 계속 되풀이하고, 예외면 던진다."""
    result = results[0] if len(results) == 1 else results.pop(0)
    if isinstance(result, Exception):
        raise result
    return result


class _Settings:
    """device_settings 흉내. device_status를 쓸 때마다 기록한다."""

    def __init__(self, device_token="token", device_status=None, db_version=57, applied_level=2):
        self.device_token = device_token
        self.db_version = db_version
        self.applied_level = applied_level
        self._device_status = device_status
        self.status_writes: list[DeviceStatus] = []

    @property
    def device_status(self):
        return self._device_status

    @device_status.setter
    def device_status(self, value) -> None:
        self._device_status = value
        self.status_writes.append(value)


class _Api:
    def __init__(self, *results) -> None:
        self._results = list(results) or [_reply()]
        self.calls: list[tuple[int, int | None]] = []

    def heartbeat(self, *, db_version, applied_level):
        self.calls.append((db_version, applied_level))
        return _next(self._results)


class _Identity:
    def __init__(self, *results) -> None:
        self._results = list(results) or [False]
        self.calls = 0

    def try_pickup_credential(self) -> bool:
        self.calls += 1
        return _next(self._results)


def _monitor(settings=None, api=None, identity=None, interval_s=5.0) -> ConnectionMonitor:
    return ConnectionMonitor(
        settings or _Settings(), api or _Api(), identity or _Identity(), interval_s=interval_s
    )


# ---------------------------------------------------------------- 처음 상태

def test_starts_disconnected_with_saved_status():
    assert _monitor(_Settings(device_status="ACTIVE")).current() == LinkStatus(False, ACTIVE)


def test_never_checked_device_starts_pending():
    assert _monitor(_Settings(device_status=None)).current().device_status is PENDING


# ---------------------------------------------------------------- D-07 heartbeat, D-08 상태 저장

def test_heartbeat_success_connects_and_saves_status():
    settings, api = _Settings(), _Api(_reply(db=61, sync=True))
    monitor = _monitor(settings, api)
    monitor._check_once()
    assert monitor.current() == LinkStatus(True, ACTIVE, server_db_version=61, sync_required=True)
    assert settings.status_writes == [ACTIVE]
    assert api.calls == [(57, 2)]  # 단말기가 가진 DB 버전과 반영 등급을 보낸다


def test_status_is_saved_only_when_it_changes():
    settings = _Settings(device_status="ACTIVE")
    monitor = _monitor(settings, _Api(_reply(ACTIVE), _reply(ACTIVE), _reply(SUSPENDED)))
    monitor._check_once()
    monitor._check_once()
    assert settings.status_writes == []
    monitor._check_once()
    assert settings.status_writes == [SUSPENDED]
    assert monitor.current().device_status is SUSPENDED


def test_one_failure_keeps_connection():
    monitor = _monitor(api=_Api(_reply(), ServerUnreachable("x")))
    monitor._check_once()
    monitor._check_once()
    assert monitor.current().reachable


def test_two_failures_in_a_row_disconnect_but_keep_last_status():
    monitor = _monitor(api=_Api(_reply(db=61, sync=True), ServerUnreachable("x"), ServerTimeout("x")))
    for _ in range(3):
        monitor._check_once()
    # 단말기 상태와 서버 DB 버전은 남기고, 동기화 지시는 지운다
    assert monitor.current() == LinkStatus(False, ACTIVE, server_db_version=61)


def test_success_resets_failure_count():
    monitor = _monitor(
        api=_Api(_reply(), ServerUnreachable("x"), _reply(), ServerUnreachable("x"))
    )
    for _ in range(4):
        monitor._check_once()
    assert monitor.current().reachable


def test_server_error_reply_counts_as_failure(caplog):
    monitor = _monitor(api=_Api(_reply(), ServerApiError(500, None, "서버 오류")))
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            monitor._check_once()
    assert not monitor.current().reachable
    assert "서버 오류" in caplog.text


def test_no_token_checks_by_credential_pickup():
    settings, api, identity = _Settings(device_token=None), _Api(), _Identity(False, True)
    monitor = _monitor(settings, api, identity)

    monitor._check_once()  # 승인 전
    assert monitor.current() == LinkStatus(True, PENDING)
    assert api.calls == []

    monitor._check_once()  # 승인되어 토큰을 받음
    assert monitor.current().device_status is ACTIVE
    assert settings.status_writes == [PENDING, ACTIVE]


def test_pickup_failures_disconnect_too():
    monitor = _monitor(_Settings(device_token=None), identity=_Identity(True, ServerUnreachable("x")))
    for _ in range(3):
        monitor._check_once()
    assert not monitor.current().reachable


# ---------------------------------------------------------------- D-09 알림·멈춤

def test_listener_gets_previous_and_new_only_on_change():
    monitor = _monitor(api=_Api(_reply(), _reply(), _reply(sync=True)))
    seen = []
    monitor.on_change(lambda previous, new: seen.append((previous, new)))

    monitor._check_once()
    monitor._check_once()  # 같은 응답이면 알리지 않는다
    assert len(seen) == 1
    assert (seen[0][0].reachable, seen[0][1].reachable) == (False, True)

    monitor._check_once()
    assert len(seen) == 2
    assert seen[1][1].sync_required


def test_failing_listener_does_not_stop_the_others(caplog):
    monitor = _monitor()
    seen = []

    def broken(previous, new):
        raise RuntimeError("화면 오류")

    monitor.on_change(broken)
    monitor.on_change(lambda previous, new: seen.append(new))
    with caplog.at_level(logging.ERROR):
        monitor._check_once()
    assert len(seen) == 1
    assert "알림" in caplog.text


def test_pause_disconnects_and_ignores_late_results():
    monitor = _monitor()
    seen = []
    monitor.on_change(lambda previous, new: seen.append(new))
    monitor._check_once()
    assert monitor.current().reachable

    monitor.pause()
    assert not monitor.current().reachable
    assert not seen[-1].reachable

    monitor._check_once()  # 멈추기 직전에 나간 heartbeat의 응답이 늦게 와도 반영하지 않는다
    assert not monitor.current().reachable


# ---------------------------------------------------------------- 확인 스레드

FAST_S = 0.02


def _wait_until(predicate, timeout_s: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return False


@pytest.fixture
def running():
    started: list[ConnectionMonitor] = []

    def _start(monitor: ConnectionMonitor) -> ConnectionMonitor:
        monitor.start()
        started.append(monitor)
        return monitor

    yield _start
    for monitor in started:
        monitor.stop()


def test_start_checks_at_once_and_repeats(running):
    api = _Api()
    monitor = running(_monitor(api=api, interval_s=FAST_S))
    assert _wait_until(lambda: monitor.current().reachable, timeout_s=0.5)
    assert _wait_until(lambda: len(api.calls) >= 3)


def test_pause_stops_heartbeats_and_start_resumes_at_once(running):
    api = _Api()
    monitor = running(_monitor(api=api, interval_s=FAST_S))
    assert _wait_until(lambda: len(api.calls) >= 2)

    monitor.pause()
    time.sleep(FAST_S * 3)  # 멈추는 사이에 나간 요청이 끝나기를 기다린다
    paused_calls = len(api.calls)
    time.sleep(FAST_S * 5)
    assert len(api.calls) == paused_calls
    assert not monitor.current().reachable

    monitor.start()
    assert _wait_until(lambda: monitor.current().reachable, timeout_s=0.5)


def test_stop_ends_thread(running):
    monitor = running(_monitor(interval_s=FAST_S))
    thread = monitor._thread
    monitor.stop()
    assert not thread.is_alive()


# ---------------------------------------------------------------- D-01과 함께

def test_operating_mode_follows_connection():
    monitor = _monitor(api=_Api(_reply(), ServerUnreachable("x"), ServerUnreachable("x")))
    arc = AdaptiveRuntimeController(
        settings=SimpleNamespace(offline_locked=False),
        connection_monitor=monitor,
        resource_monitor=None,
    )
    monitor._check_once()
    assert arc.decide_operating_mode() is OperatingMode.INTERNAL
    monitor._check_once()
    assert arc.decide_operating_mode() is OperatingMode.INTERNAL  # 1회 실패로는 바꾸지 않는다
    monitor._check_once()
    assert arc.decide_operating_mode() is OperatingMode.OFFLINE
