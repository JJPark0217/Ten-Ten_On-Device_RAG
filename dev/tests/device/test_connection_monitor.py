"""ConnectionMonitor 시험(D-07 heartbeat, D-08 단말기 상태 저장, D-09 멈춤·조회·알림)."""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest

from ondevice_rag.device.models import LinkStatus, ServerApiError, ServerTimeout, ServerUnreachable
from ondevice_rag.device.runtime.adaptive_runtime_controller import AdaptiveRuntimeController
from ondevice_rag.device.runtime.connection_monitor import ConnectionMonitor
from ondevice_rag.ragcore.domain.api_schemas import HeartbeatReply
from ondevice_rag.ragcore.domain.enums import DeviceStatus, ErrorCode, OperatingMode

ACTIVE, PENDING, SUSPENDED = DeviceStatus.ACTIVE, DeviceStatus.PENDING, DeviceStatus.SUSPENDED


def _reply(status=ACTIVE, db=57, sync=False, wipe=False, results=False, wipe_seq=None) -> HeartbeatReply:
    return HeartbeatReply(
        device_status=status,
        access_level=2,
        server_db_version=db,
        sync_required=sync,
        wipe_required=wipe,
        wipe_seq=(1 if wipe else 0) if wipe_seq is None else wipe_seq,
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
    """DeviceSettingsView 흉내. device_status를 쓸 때마다 기록한다."""

    def __init__(self, device_status=None, db_version=57, applied_level=2):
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

    def get_many(self, *names):
        """View.get_many 흉내: 여러 속성을 한 번에 읽는다(실제 View는 한 연결·한 SELECT)."""
        return {name: getattr(self, name) for name in names}


class _Api:
    def __init__(self, *results) -> None:
        self._results = list(results) or [_reply()]
        self.calls: list[tuple[int, int | None]] = []

    def heartbeat(self, *, db_version, applied_level):
        self.calls.append((db_version, applied_level))
        return _next(self._results)


class _Identity:
    """DeviceIdentityStore 흉내(PR #12와 같은 약속). 토큰이 있으면 서버에 묻지 않고 True를 준다.
    없으면 정해 둔 서버 응답을 차례로 돌려주고, True면 토큰이 생긴다."""

    def __init__(self, *results, token="token") -> None:
        self._results = list(results) or [False]
        self.token = token
        self.calls = 0         # try_pickup_credential 호출 수
        self.server_calls = 0  # 그중 서버에 물은 수

    def try_pickup_credential(self) -> bool:
        self.calls += 1
        if self.token is not None:  # 저장하지 못한 토큰이 있으면 실제 구현은 이때 다시 저장한다
            return True
        self.server_calls += 1
        result = _next(self._results)
        if result:
            self.token = "token"
        return result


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


def test_wipe_seq_is_copied_from_heartbeat_and_cleared_on_disconnect():
    monitor = _monitor(api=_Api(
        _reply(status=SUSPENDED, wipe=True, wipe_seq=4), ServerUnreachable("x"), ServerUnreachable("x"),
    ))
    monitor._check_once()
    assert monitor.current().wipe_required is True and monitor.current().wipe_seq == 4
    monitor._check_once()
    monitor._check_once()
    assert monitor.current().reachable is False
    assert monitor.current().wipe_required is False and monitor.current().wipe_seq == 0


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
    settings, api, identity = _Settings(), _Api(), _Identity(False, True, token=None)
    monitor = _monitor(settings, api, identity)

    monitor._check_once()  # 승인 전
    assert monitor.current() == LinkStatus(True, PENDING)
    assert api.calls == []

    monitor._check_once()  # 승인되어 토큰을 받음: 같은 확인 안에서 heartbeat로 상태를 받는다
    assert monitor.current() == LinkStatus(True, ACTIVE, server_db_version=57)
    assert api.calls == [(57, 2)]
    assert settings.status_writes == [PENDING, ACTIVE]


def test_pickup_failures_disconnect_too():
    monitor = _monitor(identity=_Identity(False, ServerUnreachable("x"), token=None))
    monitor._check_once()
    assert monitor.current().reachable
    monitor._check_once()
    monitor._check_once()
    assert not monitor.current().reachable


def test_identity_is_asked_every_check_then_heartbeat_follows():
    # 토큰이 있어도 매번 신원 저장소에 묻는다. 실제 구현은 그때 저장하지 못한 토큰을 다시 저장하고,
    # 재시작 직후에는 저장된 토큰을 읽어 온다(ServerApiClient도 같은 곳에서 토큰을 읽는다).
    api, identity = _Api(), _Identity(True, token=None)
    monitor = _monitor(api=api, identity=identity)
    for _ in range(3):
        monitor._check_once()
    assert (identity.calls, identity.server_calls) == (3, 1)  # 서버에 물은 것은 처음 한 번뿐
    assert api.calls == [(57, 2)] * 3
    assert monitor.current().reachable


def test_pickup_true_without_reaching_server_is_not_connected():
    # 신원 저장소는 토큰이 있으면 서버에 묻지 않고 True를 준다. 서버가 꺼져 있으면
    # heartbeat가 실패하므로 '연결됨'이 되지 않는다.
    monitor = _monitor(api=_Api(ServerUnreachable("x")))
    for _ in range(2):
        monitor._check_once()
        assert not monitor.current().reachable
    assert monitor._failures == 2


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


def _wait_until_quiet(api: _Api, quiet_s: float = FAST_S * 5, timeout_s: float = 2.0) -> bool:
    """quiet_s 동안 새 요청이 없을 때까지 기다린다(멈추는 사이에 나간 요청이 끝나기를 기다림)."""
    deadline = time.monotonic() + timeout_s
    count, since = len(api.calls), time.monotonic()
    while time.monotonic() < deadline:
        time.sleep(0.005)
        if len(api.calls) != count:
            count, since = len(api.calls), time.monotonic()
        elif time.monotonic() - since >= quiet_s:
            return True
    return False


def test_pause_stops_heartbeats_and_start_resumes_at_once(running):
    api = _Api()
    monitor = running(_monitor(api=api, interval_s=FAST_S))
    assert _wait_until(lambda: len(api.calls) >= 2)

    monitor.pause()
    assert _wait_until_quiet(api)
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


def test_pause_during_a_notification_is_announced_after_it():
    # 확인 스레드가 '연결됨'을 알리는 도중에 다른 스레드가 pause()를 불러도,
    # '끊김' 알림이 '연결됨' 알림을 앞지르면 안 된다(마지막 알림 = 실제 상태)
    monitor = _monitor()
    entered, release = threading.Event(), threading.Event()
    seen: list[tuple[LinkStatus, LinkStatus]] = []

    def slow(previous, new):
        if new.reachable:
            entered.set()
            release.wait(0.3)  # '연결됨' 알림을 처리하는 중

    monitor.on_change(slow)
    monitor.on_change(lambda previous, new: seen.append((previous, new)))
    checker = threading.Thread(target=monitor._check_once)
    checker.start()
    assert entered.wait(1.0)
    monitor.pause()  # 앞 알림이 끝날 때까지 기다린 뒤 끊김을 알린다
    release.set()
    checker.join()

    assert [new.reachable for _, new in seen] == [True, False]
    assert seen[1][0] == seen[0][1]
    assert seen[-1][1] == monitor.current()


def test_listener_may_pause_without_deadlock():
    monitor = _monitor()
    monitor.on_change(lambda previous, new: monitor.pause() if new.reachable else None)
    monitor._check_once()  # 연결됨 알림 안에서 pause()
    assert not monitor.current().reachable


class _BlockingApi(_Api):
    """첫 heartbeat에서 gate가 열릴 때까지 멈춘다(응답이 늦는 서버)."""

    def __init__(self) -> None:
        super().__init__()
        self.gate, self.entered = threading.Event(), threading.Event()

    def heartbeat(self, *, db_version, applied_level):
        self.entered.set()
        self.gate.wait(5.0)
        return super().heartbeat(db_version=db_version, applied_level=applied_level)


def test_status_reported_after_pause_is_saved_but_not_connected():
    # heartbeat 응답을 기다리는 사이 오프라인 고정이 켜져도, 서버가 알려 준 단말기 상태는 저장하고
    # 연결 상태(LinkStatus)에는 반영하지 않는다
    settings, api = _Settings(), _BlockingApi()
    monitor = _monitor(settings, api)
    checker = threading.Thread(target=monitor._check_once)
    checker.start()
    assert api.entered.wait(1.0)
    monitor.pause()
    api.gate.set()
    checker.join()
    assert settings.status_writes == [ACTIVE]
    assert not monitor.current().reachable


def test_start_refuses_while_stuck_thread_is_still_running():
    api = _BlockingApi()
    monitor = _monitor(api=api, interval_s=FAST_S)
    monitor.start()
    monitor.stop(timeout_s=0.05)  # heartbeat가 걸려 있어 제때 끝나지 않음
    try:
        with pytest.raises(RuntimeError):
            monitor.start()  # 확인 스레드가 둘이 되면 안 된다
    finally:
        api.gate.set()
        monitor.stop()
    assert monitor._thread is None


def test_unexpected_error_does_not_end_checking(running, monkeypatch):
    monitor = _monitor(interval_s=FAST_S)
    original = monitor._check_once
    calls = {"n": 0}

    def check_failing_once():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("예상하지 못한 오류")
        original()

    monkeypatch.setattr(monitor, "_check_once", check_failing_once)
    running(monitor)
    assert _wait_until(lambda: monitor.current().reachable)
    assert monitor._thread.is_alive()


# ---------------------------------------------------------------- 오류 처리

class _FlakySettings(_Settings):
    """device_status 쓰기를 처음 fail_writes번 실패한다(DB 잠김 흉내)."""

    def __init__(self, fail_writes: int = 1, **kwargs) -> None:
        super().__init__(**kwargs)
        self._fail_writes = fail_writes

    @_Settings.device_status.setter
    def device_status(self, value) -> None:
        if self._fail_writes > 0:
            self._fail_writes -= 1
            raise RuntimeError("database is locked")
        _Settings.device_status.fset(self, value)


def test_status_save_failure_is_retried_next_time(caplog):
    settings = _FlakySettings(fail_writes=1)
    monitor = _monitor(settings)
    with caplog.at_level(logging.ERROR):
        monitor._check_once()  # 저장 실패: 예외를 밖으로 던지지 않는다
    assert monitor.current() == LinkStatus(True, ACTIVE, server_db_version=57)
    assert settings.status_writes == []
    assert "저장하지 못했습니다" in caplog.text

    monitor._check_once()  # 다음 확인 때 다시 저장
    assert settings.status_writes == [ACTIVE]


def test_status_save_failures_are_logged_loudly_once(caplog):
    settings = _FlakySettings(fail_writes=3)
    monitor = _monitor(settings)
    with caplog.at_level(logging.ERROR):
        for _ in range(3):
            monitor._check_once()
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR and "저장하지 못했습니다" in r.getMessage()]
    assert len(errors) == 1


def test_status_changed_elsewhere_is_restored_from_server():
    # 질문 처리(D-17)가 403을 받아 SUSPENDED를 저장했는데 다음 heartbeat가 ACTIVE면 다시 맞춘다.
    # 메모리에 기억한 값이 아니라 저장된 값과 비교하므로 놓치지 않는다.
    settings = _Settings(device_status="ACTIVE")
    monitor = _monitor(settings, _Api(_reply(ACTIVE)))
    monitor._check_once()
    settings.device_status = SUSPENDED  # 다른 곳에서 바꿈
    monitor._check_once()
    assert settings.device_status == ACTIVE
    assert settings.status_writes == [SUSPENDED, ACTIVE]


class _CorruptStatusSettings(_Settings):
    """저장된 device_status가 깨진 경우. DeviceSettingsView처럼 예외 대신 None을 준다. 새로 쓰면 고쳐진다."""

    corrupt = True

    @property
    def device_status(self):
        return None if self.corrupt else self._device_status

    @device_status.setter
    def device_status(self, value) -> None:
        self.corrupt = False
        _Settings.device_status.fset(self, value)


def test_corrupt_saved_status_starts_pending_and_is_overwritten():
    settings = _CorruptStatusSettings()
    monitor = _monitor(settings)
    assert monitor.current().device_status is PENDING
    monitor._check_once()
    assert settings.status_writes == [ACTIVE]  # 서버가 알려 준 상태로 고쳐 쓴다
    assert settings.device_status == ACTIVE


class _StrictCorruptSettings(_CorruptStatusSettings):
    """깨진 device_status에 ValueError를 내는 엄격한 settings(Repository를 그대로 감싼 경우 등)."""

    @property
    def device_status(self):
        if self.corrupt:
            raise ValueError("device_settings['device_status']='BOGUS'는 단말기 상태가 아닙니다")
        return self._device_status

    @device_status.setter
    def device_status(self, value) -> None:
        _CorruptStatusSettings.device_status.fset(self, value)


def test_strict_settings_corrupt_status_is_still_overwritten():
    settings = _StrictCorruptSettings()
    monitor = _monitor(settings)  # 생성자는 예외를 잡아 PENDING으로 시작한다
    monitor._check_once()
    assert settings.status_writes == [ACTIVE]
    assert settings.device_status == ACTIVE


class _UnreadableSettings(_Settings):
    """DB 자체를 읽지 못하는 경우(잠금 시간 초과, 스키마 없음). View는 sqlite3.Error를 올린다."""

    @property
    def device_status(self):
        raise sqlite3.OperationalError("database is locked")

    @device_status.setter
    def device_status(self, value) -> None:
        _Settings.device_status.fset(self, value)


def test_unreadable_db_at_start_logs_and_starts_pending(caplog):
    with caplog.at_level(logging.ERROR):
        monitor = _monitor(_UnreadableSettings())  # 생성은 실패하지 않는다
    assert monitor.current() == LinkStatus(False, PENDING)
    assert "PENDING으로 시작" in caplog.text


def test_empty_heartbeat_reply_counts_as_failure(caplog):
    # 서버가 본문 없이(204 등) 답하면 계약 위반으로 보고 실패로 센다(AttributeError로 새지 않게)
    monitor = _monitor(api=_Api(None))
    with caplog.at_level(logging.WARNING):
        monitor._check_once()
        monitor._check_once()
    assert not monitor.current().reachable
    assert "본문이 없습니다" in caplog.text


def test_server_errors_with_different_status_are_each_logged(caplog):
    # code가 없는 서버 오류라도 HTTP 상태가 다르면 다른 종류로 보고 각각 크게 남긴다(502 다음 204)
    monitor = _monitor(api=_Api(ServerApiError(502, None, "bad gateway"), None))
    with caplog.at_level(logging.WARNING):
        monitor._check_once()
        monitor._check_once()
    warned = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("bad gateway" in m for m in warned)
    assert any("본문이 없습니다" in m for m in warned)


class _SlowSaveSettings(_Settings):
    """device_status 쓰기가 release될 때까지 멈춘다(다른 연결이 DB 쓰기 잠금을 잡고 있음)."""

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.entered, self.release = threading.Event(), threading.Event()

    @_Settings.device_status.setter
    def device_status(self, value) -> None:
        self.entered.set()
        self.release.wait(2.0)
        _Settings.device_status.fset(self, value)


def test_pause_does_not_wait_for_a_slow_status_save():
    settings = _SlowSaveSettings()
    monitor = _monitor(settings)
    checker = threading.Thread(target=monitor._check_once)
    checker.start()
    assert settings.entered.wait(1.0)
    started = time.monotonic()
    monitor.pause()  # 상태 저장은 잠금 밖이므로 DB를 기다리지 않는다
    waited = time.monotonic() - started
    settings.release.set()
    checker.join()
    assert waited < 0.5
    assert not monitor.current().reachable  # 멈춘 뒤 늦게 끝난 확인은 연결 상태에 반영하지 않는다
    assert settings.status_writes == [ACTIVE]  # 서버가 알려 준 단말기 상태는 저장한다


class _SnapshotOnlySettings(_Settings):
    """db_version·applied_level을 속성으로 따로 읽으면 실패한다. get_many로만 읽을 수 있다."""

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.get_many_calls: list[tuple[str, ...]] = []
        self._snapshot = {"db_version": self.__dict__.pop("db_version"),
                          "applied_level": self.__dict__.pop("applied_level")}

    def __getattr__(self, name):
        if name in ("db_version", "applied_level"):
            raise AssertionError(f"{name}을 따로 읽었습니다(get_many로 함께 읽어야 함)")
        raise AttributeError(name)

    def get_many(self, *names):
        self.get_many_calls.append(names)
        return {name: self._snapshot[name] for name in names}


def test_db_version_and_applied_level_are_read_together():
    # 두 값은 한 번에 읽어야 같은 시점의 값이 된다(D-25 전환과 겹쳐도 섞인 조합을 보내지 않게)
    settings, api = _SnapshotOnlySettings(db_version=61, applied_level=3), _Api()
    _monitor(settings, api)._check_once()
    assert settings.get_many_calls == [("db_version", "applied_level")]
    assert api.calls == [(61, 3)]


def test_unsynced_device_sends_db_version_zero():
    api = _Api()
    _monitor(_Settings(db_version=None, applied_level=None), api)._check_once()
    assert api.calls == [(0, None)]


class _BrokenSettings(_Settings):
    """db_version 읽기가 실패하는 설정(DB 잠김·깨진 값 흉내)."""

    broken = False

    @property
    def db_version(self):
        if self.broken:
            raise RuntimeError("database is locked")
        return 57

    @db_version.setter
    def db_version(self, value) -> None:
        pass


def test_one_settings_read_failure_keeps_connection(caplog):
    settings = _BrokenSettings()
    monitor = _monitor(settings)
    monitor._check_once()
    settings.broken = True
    with caplog.at_level(logging.ERROR):
        monitor._check_once()
    assert monitor.current().reachable  # 한 번은 그대로 둔다
    assert "설정을 읽지 못해" in caplog.text
    assert caplog.records[-1].exc_info is not None  # 첫 실패는 원인 위치를 남긴다


def test_repeated_settings_read_failures_disconnect(caplog):
    # 설정을 계속 읽지 못하면 연결을 확인할 수 없으므로 '연결됨'을 그대로 두지 않는다
    settings = _BrokenSettings()
    monitor = _monitor(settings)
    monitor._check_once()
    settings.broken = True
    with caplog.at_level(logging.ERROR):
        for _ in range(3):
            monitor._check_once()
    assert not monitor.current().reachable
    assert len([r for r in caplog.records if r.levelno >= logging.ERROR]) == 1  # 크게는 한 번만


def test_settings_failure_after_server_failures_is_still_logged_loudly(caplog):
    # 서버 끊김이 이어지는 중(DEBUG)에 생긴 로컬 설정 오류도 놓치지 않게 남긴다
    settings = _BrokenSettings()
    monitor = _monitor(settings, _Api(ServerUnreachable("x")))
    monitor._check_once()
    monitor._check_once()
    settings.broken = True
    with caplog.at_level(logging.ERROR):
        monitor._check_once()
    assert "설정을 읽지 못해" in caplog.text


def test_alternating_failure_kinds_are_logged_once_each(caplog):
    server_error = ServerApiError(500, None, "서버 오류")
    monitor = _monitor(api=_Api(*[server_error, ServerUnreachable("x")] * 10))
    with caplog.at_level(logging.WARNING):
        for _ in range(20):
            monitor._check_once()
    assert len([r for r in caplog.records if "서버 오류" in r.getMessage()]) == 1


def test_invalid_token_after_server_failures_is_still_logged_loudly(caplog):
    error = ServerApiError(401, ErrorCode.TOKEN_INVALID, "invalid token")
    monitor = _monitor(api=_Api(ServerUnreachable("x"), error))
    with caplog.at_level(logging.ERROR):
        monitor._check_once()
        monitor._check_once()
    assert "관리자 확인이 필요합니다" in caplog.text


def test_invalid_token_is_logged_as_needing_admin(caplog):
    error = ServerApiError(401, ErrorCode.TOKEN_INVALID, "invalid token")
    monitor = _monitor(api=_Api(error))
    with caplog.at_level(logging.ERROR):
        monitor._check_once()
    assert "관리자 확인이 필요합니다" in caplog.text


def test_repeated_failures_are_logged_once_per_streak(caplog):
    monitor = _monitor(api=_Api(ServerApiError(500, None, "서버 오류")))
    with caplog.at_level(logging.WARNING):
        for _ in range(5):
            monitor._check_once()
    assert len([r for r in caplog.records if r.levelno >= logging.WARNING and "서버 오류" in r.getMessage()]) == 1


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


# ---------------------------------------------------------------- TLS 실패 로그 (ISS-142)

import ssl  # noqa: E402

from ondevice_rag.device.runtime.connection_monitor import TLS_OTHER_NOTE, TLS_VERIFY_NOTE, tls_problem  # noqa: E402


def _wrapped(cause: BaseException, message="GET /api/v1/devices/me/heartbeat: 서버에 연결하지 못했습니다"):
    """ServerApiClient처럼 원인을 감싼 ServerUnreachable."""
    error = ServerUnreachable(message)
    error.__cause__ = cause
    return error


def _verify_error():
    return ssl.SSLCertVerificationError(1, "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: IP address mismatch")


@pytest.mark.parametrize("error, expected", [
    (_wrapped(_verify_error()), TLS_VERIFY_NOTE),
    (_wrapped(RuntimeError("x"), "connect failed ([SSL: CERTIFICATE_VERIFY_FAILED] self-signed)"), TLS_VERIFY_NOTE),
    (_wrapped(ssl.SSLCertVerificationError(1, "certificate verify failed")), TLS_VERIFY_NOTE),   # 형식만으로
    (_wrapped(ssl.SSLError(1, "[SSL: WRONG_VERSION_NUMBER] wrong version number")), TLS_OTHER_NOTE),
    (_wrapped(ssl.SSLEOFError(8, "EOF occurred in violation of protocol")), None),   # 연결 끊김
    (_wrapped(ssl.SSLZeroReturnError(6, "TLS/SSL connection has been closed")), None),
    (_wrapped(ssl.SSLSyscallError(5, "syscall error")), None),
    (_wrapped(ConnectionRefusedError(10061, "refused")), None),
    (ServerTimeout("heartbeat: 2초 안에 응답이 없습니다"), None),
])
def test_tls_problem_reads_the_cause_chain(error, expected):
    assert tls_problem(error) == expected


def test_tls_problem_follows_context_and_stops_on_cycles():
    inner = _verify_error()
    middle = RuntimeError("httpcore ConnectError")
    middle.__context__ = inner
    outer = _wrapped(middle)
    assert tls_problem(outer) == TLS_VERIFY_NOTE
    a, b = RuntimeError("a"), RuntimeError("b")
    a.__cause__, b.__cause__ = b, a                # 순환해도 끝난다
    assert tls_problem(a) is None


def test_tls_verify_failure_is_warned_once_per_streak(caplog):
    monitor = _monitor(api=_Api(_wrapped(_verify_error())))
    with caplog.at_level(logging.DEBUG, logger="ondevice_rag.device.runtime.connection_monitor"):
        monitor._check_once()
        monitor._check_once()
        monitor._check_once()
    tls = [r for r in caplog.records if TLS_VERIFY_NOTE in r.getMessage()]
    assert [r.levelno for r in tls] == [logging.WARNING, logging.DEBUG, logging.DEBUG]
    assert monitor.current().reachable is False


def test_plain_unreachable_stays_debug(caplog):
    monitor = _monitor(api=_Api(_wrapped(ConnectionRefusedError(10061, "refused"))))
    with caplog.at_level(logging.DEBUG, logger="ondevice_rag.device.runtime.connection_monitor"):
        monitor._check_once()
    failures = [r for r in caplog.records if "연결 확인 실패" in r.getMessage()]
    assert [r.levelno for r in failures] == [logging.DEBUG]


def test_tls_warning_comes_back_after_a_success(caplog):
    monitor = _monitor(api=_Api(_wrapped(_verify_error()), _reply(), _wrapped(_verify_error())))
    with caplog.at_level(logging.WARNING, logger="ondevice_rag.device.runtime.connection_monitor"):
        monitor._check_once()      # 실패(WARNING)
        monitor._check_once()      # 성공: 연속 실패가 끝난다
        monitor._check_once()      # 다시 실패: 새 연속 실패의 첫 회라 다시 WARNING
    assert len([r for r in caplog.records if TLS_VERIFY_NOTE in r.getMessage()]) == 2


def test_pickup_tls_failure_is_also_warned(caplog):
    identity = _Identity(_wrapped(_verify_error()), token=None)
    monitor = _monitor(identity=identity)
    with caplog.at_level(logging.WARNING, logger="ondevice_rag.device.runtime.connection_monitor"):
        monitor._check_once()
    assert any(TLS_VERIFY_NOTE in r.getMessage() for r in caplog.records)


def test_real_https_with_other_pinned_cert_is_detected(tmp_path):
    """실제 httpx·ServerApiClient로 다른 인증서를 고정했을 때 사슬에서 검증 실패를 찾는다."""
    pytest.importorskip("cryptography")
    import datetime
    import http.server

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    from ondevice_rag.device.remote.server_api_client import ServerApiClient

    def make_cert(name):
        key = ec.generate_private_key(ec.SECP256R1())
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
        now = datetime.datetime.now(datetime.timezone.utc)
        import ipaddress
        cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
                .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
                .not_valid_after(now + datetime.timedelta(days=1))
                .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False)
                .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
                .sign(key, hashes.SHA256()))
        cert_path, key_path = tmp_path / f"{name}.pem", tmp_path / f"{name}.key"
        cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                               serialization.NoEncryption()))
        return cert_path, key_path

    server_cert, server_key = make_cert("server")
    other_cert, _ = make_cert("other")
    httpd = http.server.HTTPServer(("127.0.0.1", 0), http.server.BaseHTTPRequestHandler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(server_cert, server_key)
    httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
    thread = threading.Thread(target=httpd.handle_request, daemon=True)
    thread.start()
    pinned = ssl.create_default_context(cafile=str(other_cert))
    client = ServerApiClient(f"https://127.0.0.1:{httpd.server_address[1]}", lambda: "token", verify=pinned)
    try:
        with pytest.raises(ServerUnreachable) as caught:
            client.heartbeat(db_version=0, applied_level=None)
        chain, current = [], caught.value
        while current is not None and len(chain) < 10:
            chain.append(current)
            current = current.__cause__ or current.__context__
        # 메시지가 아니라 실제 원인 사슬의 ssl 오류로 알아냈는지 본다
        assert any(isinstance(e, ssl.SSLCertVerificationError) for e in chain), [type(e).__name__ for e in chain]
        assert tls_problem(caught.value) == TLS_VERIFY_NOTE
    finally:
        client.close()
        thread.join(timeout=5)
        httpd.server_close()
