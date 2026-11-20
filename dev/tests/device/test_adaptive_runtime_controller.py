"""AdaptiveRuntimeController 시험(D-01 운용 모드 결정, D-02 판정용 자원 스냅샷)."""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from ondevice_rag.device.runtime.adaptive_runtime_controller import (
    AdaptiveRuntimeController,
    snapshot_age_s,
)
from ondevice_rag.device.runtime.resource_monitor import ResourceMonitor
from ondevice_rag.ragcore.domain.enums import DeviceStatus, OperatingMode, ResourceLevel
from ondevice_rag.ragcore.domain.objects import ResourceSnapshot


def _snapshot(cpu_percent: float, level: ResourceLevel) -> ResourceSnapshot:
    return ResourceSnapshot(
        cpu_percent=cpu_percent,
        ram_percent=50.0,
        cpu_temp_c=55.0,
        level=level,
        measured_at=datetime.now(),
    )


class _FakeMonitor:
    """latest()와 wait_snapshot_after()만 흉내 내는 가짜 모니터."""

    def __init__(self, latest: ResourceSnapshot, after: ResourceSnapshot | None = None) -> None:
        self._latest = latest
        self._after = after
        self.wait_calls: list[tuple[float, float]] = []

    def latest(self) -> ResourceSnapshot:
        return self._latest

    def wait_snapshot_after(self, since: float, timeout_s: float) -> ResourceSnapshot | None:
        self.wait_calls.append((since, timeout_s))
        return self._after


def _arc(monitor, clock=lambda: 0.0) -> AdaptiveRuntimeController:
    # D-02는 설정·연결 모니터를 쓰지 않는다
    return AdaptiveRuntimeController(
        settings=None, connection_monitor=None, resource_monitor=monitor, clock=clock
    )


def test_no_generation_yet_returns_latest_without_waiting():
    latest = _snapshot(30.0, ResourceLevel.GOOD)
    monitor = _FakeMonitor(latest)
    assert _arc(monitor).current_resource() is latest
    assert monitor.wait_calls == []


def test_after_generation_waits_for_snapshot_measured_after_it():
    after = _snapshot(20.0, ResourceLevel.GOOD)
    monitor = _FakeMonitor(latest=_snapshot(95.0, ResourceLevel.CRITICAL), after=after)
    arc = _arc(monitor)
    arc.mark_generation_finished(at=100.0)
    assert arc.current_resource() is after
    assert monitor.wait_calls == [(100.0, 2.0)]


def test_mark_without_time_uses_clock():
    monitor = _FakeMonitor(
        latest=_snapshot(95.0, ResourceLevel.CRITICAL), after=_snapshot(20.0, ResourceLevel.GOOD)
    )
    arc = _arc(monitor, clock=lambda: 42.5)
    arc.mark_generation_finished()
    arc.current_resource()
    assert monitor.wait_calls == [(42.5, 2.0)]


def test_falls_back_to_latest_and_warns_when_wait_times_out(caplog):
    latest = _snapshot(95.0, ResourceLevel.CRITICAL)
    arc = _arc(_FakeMonitor(latest=latest, after=None))
    arc.mark_generation_finished(at=100.0)
    with caplog.at_level(logging.WARNING):
        assert arc.current_resource() is latest
    assert "초 전 값" in caplog.text  # 얼마나 오래된 값을 썼는지 남긴다


def test_uses_second_snapshot_after_generation_end():
    """생성이 10.5초에 끝나면 구간 [10, 11]이 아니라 [11, 12] 스냅샷을 쓴다(설계서 6.2절)."""
    monitor = ResourceMonitor(sensor=None)
    monitor._publish(_snapshot(97.0, ResourceLevel.CRITICAL), window_start=9.0)  # 생성 중
    straddling = _snapshot(70.0, ResourceLevel.NORMAL)  # 생성 종료에 걸친 첫 번째 스냅샷
    clean = _snapshot(15.0, ResourceLevel.GOOD)  # 생성 종료 뒤 두 번째 스냅샷

    arc = _arc(monitor)
    arc.mark_generation_finished(at=10.5)

    def collect() -> None:
        monitor._publish(straddling, window_start=10.0)
        monitor._publish(clean, window_start=11.0)

    timer = threading.Timer(0.05, collect)
    timer.start()
    try:
        assert arc.current_resource() is clean
    finally:
        timer.join()


# ---------------------------------------------------------------- D-01 운용 모드 결정

class _FakeConnectionMonitor:
    """current()만 흉내 내는 가짜 연결 모니터. 불린 횟수를 센다."""

    def __init__(self, reachable: bool, device_status, token_rejected: bool = False) -> None:
        self._link = SimpleNamespace(reachable=reachable, device_status=device_status, token_rejected=token_rejected)
        self.calls = 0

    def current(self):
        self.calls += 1
        return self._link


def _mode_arc(offline_locked: bool, link: _FakeConnectionMonitor) -> AdaptiveRuntimeController:
    return AdaptiveRuntimeController(
        settings=SimpleNamespace(offline_locked=offline_locked),
        connection_monitor=link,
        resource_monitor=None,  # D-01은 자원 모니터를 쓰지 않는다
    )


def test_offline_lock_wins_without_checking_connection():
    link = _FakeConnectionMonitor(reachable=True, device_status=DeviceStatus.ACTIVE)
    assert _mode_arc(True, link).decide_operating_mode() is OperatingMode.OFFLINE_LOCKED
    assert link.calls == 0


def test_connected_active_device_goes_internal():
    link = _FakeConnectionMonitor(reachable=True, device_status=DeviceStatus.ACTIVE)
    assert _mode_arc(False, link).decide_operating_mode() is OperatingMode.INTERNAL


def test_disconnected_device_goes_offline():
    link = _FakeConnectionMonitor(reachable=False, device_status=DeviceStatus.ACTIVE)
    assert _mode_arc(False, link).decide_operating_mode() is OperatingMode.OFFLINE


@pytest.mark.parametrize("status", [DeviceStatus.PENDING, DeviceStatus.SUSPENDED])
def test_connected_but_not_active_goes_offline(status):
    link = _FakeConnectionMonitor(reachable=True, device_status=status)
    assert _mode_arc(False, link).decide_operating_mode() is OperatingMode.OFFLINE


@pytest.mark.parametrize("reachable", [True, False])
def test_token_rejected_goes_offline_even_if_still_reachable(reachable):
    # 연결 끊김 판정 전(reachable=True)에도 서버 질의는 401로 실패하므로 단말기에서 답한다
    link = _FakeConnectionMonitor(reachable=reachable, device_status=DeviceStatus.ACTIVE, token_rejected=True)
    assert _mode_arc(False, link).decide_operating_mode() is OperatingMode.OFFLINE


def test_token_restored_goes_internal_again():
    link = _FakeConnectionMonitor(reachable=True, device_status=DeviceStatus.ACTIVE, token_rejected=True)
    arc = _mode_arc(False, link)
    assert arc.decide_operating_mode() is OperatingMode.OFFLINE
    link._link.token_rejected = False
    assert arc.decide_operating_mode() is OperatingMode.INTERNAL


def test_offline_lock_wins_over_token_rejected():
    link = _FakeConnectionMonitor(reachable=True, device_status=DeviceStatus.ACTIVE, token_rejected=True)
    assert _mode_arc(True, link).decide_operating_mode() is OperatingMode.OFFLINE_LOCKED


def test_status_read_back_as_plain_string_still_counts():
    # device_settings는 문자열로 저장하므로, 읽어 온 값이 열거형이 아니어도 같게 본다
    link = _FakeConnectionMonitor(reachable=True, device_status="ACTIVE")
    assert _mode_arc(False, link).decide_operating_mode() is OperatingMode.INTERNAL


# ---- ISS-005: 낡은 스냅샷은 쓰지 않고 None ----

_MEASURED = datetime(2026, 11, 21, 9, 0, 0, tzinfo=timezone.utc)


def _stale_arc(monitor, age_s, **kwargs):
    """measured_at이 _MEASURED이고 지금이 그로부터 age_s초 뒤인 ARC."""
    return AdaptiveRuntimeController(
        settings=None, connection_monitor=None, resource_monitor=monitor,
        now=lambda: _MEASURED + timedelta(seconds=age_s), **kwargs,
    )


def _measured(level=ResourceLevel.CRITICAL, at=_MEASURED):
    return ResourceSnapshot(cpu_percent=95.0, ram_percent=50.0, cpu_temp_c=55.0,
                            level=level, measured_at=at)


@pytest.mark.parametrize("age,fresh", [(0.0, True), (9.9, True), (10.0, True), (10.1, False), (600.0, False)])
def test_no_generation_yet_checks_snapshot_age(age, fresh, caplog):
    latest = _measured()
    arc = _stale_arc(_FakeMonitor(latest), age)
    with caplog.at_level(logging.WARNING):
        result = arc.current_resource()
    assert (result is latest) is fresh and (result is None) is not fresh
    assert ("기준" in caplog.text) is not fresh


def test_stale_snapshot_found_by_the_wait_is_not_used_either(caplog):
    """대기가 성공해도(이미 조건에 맞는 스냅샷) 센서가 죽어 낡았을 수 있다."""
    after = _measured(ResourceLevel.GOOD)
    arc = _stale_arc(_FakeMonitor(latest=_measured(), after=after), 898.0)
    arc.mark_generation_finished(at=100.0)
    with caplog.at_level(logging.WARNING):
        assert arc.current_resource() is None
    assert "GOOD" in caplog.text and "898" in caplog.text


def test_wait_timeout_with_recent_latest_still_uses_it(caplog):
    latest = _measured()
    arc = _stale_arc(_FakeMonitor(latest=latest, after=None), 5.0)
    arc.mark_generation_finished(at=100.0)
    with caplog.at_level(logging.WARNING):
        assert arc.current_resource() is latest
    assert "초 전 값" in caplog.text and "기준" not in caplog.text


def test_wait_timeout_with_stale_latest_returns_none():
    arc = _stale_arc(_FakeMonitor(latest=_measured(), after=None), 30.0)
    arc.mark_generation_finished(at=100.0)
    assert arc.current_resource() is None


def test_custom_max_age_is_used():
    latest = _measured()
    assert _stale_arc(_FakeMonitor(latest), 4.0, max_snapshot_age_s=3.0).current_resource() is None
    assert _stale_arc(_FakeMonitor(latest), 4.0, max_snapshot_age_s=5.0).current_resource() is latest


def test_measured_at_in_the_future_counts_as_age_zero():
    latest = _measured()
    assert _stale_arc(_FakeMonitor(latest), -30.0).current_resource() is latest


def test_snapshot_age_handles_naive_and_aware_measured_at():
    naive = datetime(2026, 11, 21, 9, 0, 0)
    aware = naive.astimezone()
    now = aware + timedelta(seconds=7)
    assert snapshot_age_s(_measured(at=naive), now) == pytest.approx(7.0)
    assert snapshot_age_s(_measured(at=aware), now) == pytest.approx(7.0)
    assert snapshot_age_s(_measured(at=now + timedelta(seconds=3)), now) == 0.0


@pytest.mark.parametrize("bad", [0, -1, float("inf"), float("nan"), True, "10", None])
def test_max_snapshot_age_is_validated(bad):
    with pytest.raises(ValueError):
        _stale_arc(_FakeMonitor(_measured()), 0.0, max_snapshot_age_s=bad)
