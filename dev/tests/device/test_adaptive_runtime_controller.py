"""AdaptiveRuntimeController 시험. 지금은 current_resource()(D-02)만 다룬다."""

from __future__ import annotations

import logging
import threading
from datetime import datetime

from ondevice_rag.device.runtime.adaptive_runtime_controller import AdaptiveRuntimeController
from ondevice_rag.device.runtime.resource_monitor import ResourceMonitor
from ondevice_rag.ragcore.domain.enums import ResourceLevel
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
    assert "최신 값" in caplog.text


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
