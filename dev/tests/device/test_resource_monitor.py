"""ResourceMonitor 시험(D-05 수집, D-06 등급 판정, D-02가 쓰는 wait_snapshot_after)."""

from __future__ import annotations

import threading
import time
from datetime import datetime

import pytest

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


def _monitor() -> ResourceMonitor:
    return ResourceMonitor(sensor=None)  # 수집 루프를 돌리지 않으므로 센서는 쓰지 않는다


def test_latest_before_first_snapshot_raises():
    with pytest.raises(RuntimeError):
        _monitor().latest()


def test_latest_returns_published_snapshot():
    monitor = _monitor()
    snapshot = _snapshot(30.0, ResourceLevel.GOOD)
    monitor._publish(snapshot, window_start=1.0)
    assert monitor.latest() is snapshot


def test_wait_returns_at_once_when_latest_window_already_after_since():
    monitor = _monitor()
    snapshot = _snapshot(30.0, ResourceLevel.GOOD)
    monitor._publish(snapshot, window_start=11.0)

    started = time.monotonic()
    assert monitor.wait_snapshot_after(since=10.5, timeout_s=2.0) is snapshot
    assert time.monotonic() - started < 0.5


def test_window_starting_exactly_at_since_counts():
    monitor = _monitor()
    snapshot = _snapshot(30.0, ResourceLevel.GOOD)
    monitor._publish(snapshot, window_start=10.5)
    assert monitor.wait_snapshot_after(since=10.5, timeout_s=0.1) is snapshot


def test_wait_times_out_with_none():
    monitor = _monitor()
    monitor._publish(_snapshot(97.0, ResourceLevel.CRITICAL), window_start=9.0)
    assert monitor.wait_snapshot_after(since=10.5, timeout_s=0.05) is None


def test_wait_wakes_when_matching_snapshot_arrives():
    monitor = _monitor()
    monitor._publish(_snapshot(97.0, ResourceLevel.CRITICAL), window_start=9.0)
    straddling = _snapshot(70.0, ResourceLevel.NORMAL)  # 구간이 생성 종료(10.5)에 걸침
    clean = _snapshot(15.0, ResourceLevel.GOOD)

    def collect() -> None:
        monitor._publish(straddling, window_start=10.0)
        monitor._publish(clean, window_start=11.0)

    timer = threading.Timer(0.05, collect)
    timer.start()
    try:
        assert monitor.wait_snapshot_after(since=10.5, timeout_s=2.0) is clean
    finally:
        timer.join()


# ---------------------------------------------------------------- D-06 등급 판정

G, N, C = ResourceLevel.GOOD, ResourceLevel.NORMAL, ResourceLevel.CRITICAL


@pytest.mark.parametrize(
    ("cpu", "ram", "temp", "expected"),
    [
        (30.0, 50.0, 50.0, G),
        (60.0, 70.0, 65.0, G),  # 경계값 자체는 아래 등급
        (60.1, 50.0, 50.0, N),
        (85.0, 50.0, 50.0, N),
        (85.1, 50.0, 50.0, C),
        (30.0, 70.1, 50.0, N),
        (30.0, 85.1, 50.0, C),
        (30.0, 50.0, 65.1, N),
        (30.0, 50.0, 75.1, C),
        (70.0, 30.0, 80.0, C),  # 지표 중 가장 나쁜 값
        (30.0, 75.0, None, N),  # 온도를 못 읽으면 CPU·RAM만 본다
        (30.0, 50.0, None, G),
    ],
)
def test_classify(cpu, ram, temp, expected):
    assert _monitor().classify(cpu, ram, temp) is expected


def test_classify_uses_given_bounds():
    monitor = ResourceMonitor(sensor=None, cpu_bounds=(10.0, 20.0))
    assert monitor.classify(15.0, 50.0, None) is N
    assert monitor.classify(25.0, 50.0, None) is C


# ---------------------------------------------------------------- D-05 수집

FAST_S = 0.02  # 시험용 수집 주기


class _FakeSensor:
    """정해 둔 값을 차례로 돌려주는 가짜 센서. 마지막 값은 계속 되풀이하고, 예외면 던진다."""

    def __init__(self, cpu=(30.0,), ram=(50.0,), temp=(55.0,)) -> None:
        self._cpu, self._ram, self._temp = list(cpu), list(ram), list(temp)

    @staticmethod
    def _next(values: list):
        value = values[0] if len(values) == 1 else values.pop(0)
        if isinstance(value, Exception):
            raise value
        return value

    def read_cpu_percent(self) -> float:
        return self._next(self._cpu)

    def read_ram_percent(self) -> float:
        return self._next(self._ram)

    def read_cpu_temp_c(self) -> float | None:
        return self._next(self._temp)


@pytest.fixture
def start_monitor():
    started: list[ResourceMonitor] = []

    def _start(sensor: _FakeSensor) -> ResourceMonitor:
        monitor = ResourceMonitor(sensor, interval_s=FAST_S)
        monitor.start()
        started.append(monitor)
        return monitor

    yield _start
    for monitor in started:
        monitor.stop()


def _wait_until(predicate, timeout_s: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return False


def test_start_returns_after_first_snapshot(start_monitor):
    # 첫 CPU 값 999는 기준점을 잡는 호출이라 버려져야 한다
    monitor = start_monitor(_FakeSensor(cpu=(999.0, 42.0)))
    snapshot = monitor.latest()
    assert (snapshot.cpu_percent, snapshot.ram_percent, snapshot.cpu_temp_c) == (42.0, 50.0, 55.0)
    assert snapshot.level is G
    assert snapshot.measured_at.tzinfo is not None


def test_snapshots_keep_being_replaced(start_monitor):
    monitor = start_monitor(_FakeSensor(cpu=(0.0, 10.0, 20.0, 95.0)))
    assert _wait_until(lambda: monitor.latest().cpu_percent == 95.0)
    assert monitor.latest().level is C


def test_running_loop_gives_snapshot_measured_after_given_time(start_monitor):
    monitor = start_monitor(_FakeSensor())
    since = time.monotonic()
    assert monitor.wait_snapshot_after(since, timeout_s=1.0) is not None
    assert monitor._current.window_start >= since


def test_ram_read_error_skips_only_that_collection(start_monitor, caplog):
    monitor = start_monitor(_FakeSensor(ram=(50.0, OSError("읽기 실패"), 60.0)))
    assert _wait_until(lambda: monitor.latest().ram_percent == 60.0)
    assert "건너뜁니다" in caplog.text


def test_cpu_read_error_skips_only_that_collection(start_monitor):
    monitor = start_monitor(_FakeSensor(cpu=(0.0, 30.0, OSError("읽기 실패"), 40.0)))
    assert _wait_until(lambda: monitor.latest().cpu_percent == 40.0)


def test_start_fails_when_sensor_never_works():
    monitor = ResourceMonitor(_FakeSensor(cpu=(0.0, OSError("센서 고장"))), interval_s=FAST_S)
    with pytest.raises(RuntimeError):
        monitor.start()
    assert monitor._thread is None


def test_stop_ends_collection(start_monitor):
    monitor = start_monitor(_FakeSensor())
    thread = monitor._thread
    monitor.stop()
    assert not thread.is_alive()
    last = monitor.latest()
    time.sleep(FAST_S * 5)
    assert monitor.latest() is last


def test_second_start_is_ignored(start_monitor):
    monitor = start_monitor(_FakeSensor())
    thread = monitor._thread
    monitor.start()
    assert monitor._thread is thread


class _ThreadRecordingSensor(_FakeSensor):
    """read_cpu_percent()를 부른 스레드를 기록한다."""

    def __init__(self) -> None:
        super().__init__()
        self.cpu_threads: list[int] = []

    def read_cpu_percent(self) -> float:
        self.cpu_threads.append(threading.get_ident())
        return super().read_cpu_percent()


def test_restart_waits_for_fresh_snapshot(start_monitor):
    monitor = start_monitor(_FakeSensor())
    before = monitor.latest()
    monitor.stop()
    monitor.start()
    assert monitor.latest() is not before  # 멈추기 전 값이 아니라 새로 잰 값


class _GatedSensor(_FakeSensor):
    """기준점과 첫 수집까지는 바로 답하고, 그 뒤 CPU 읽기는 gate가 열릴 때까지 멈춘다."""

    def __init__(self) -> None:
        super().__init__()
        self.gate = threading.Event()
        self.cpu_reads = 0

    def read_cpu_percent(self) -> float:
        self.cpu_reads += 1
        if self.cpu_reads > 2:
            self.gate.wait(5.0)
        return super().read_cpu_percent()


def test_start_refuses_while_stuck_thread_is_still_running():
    sensor = _GatedSensor()
    monitor = ResourceMonitor(sensor, interval_s=FAST_S)
    monitor.start()
    assert _wait_until(lambda: sensor.cpu_reads >= 3)  # 수집 스레드가 센서에서 멈춤
    monitor.stop(timeout_s=0.05)
    try:
        with pytest.raises(RuntimeError):
            monitor.start()  # 수집 스레드가 둘이 되면 안 된다
    finally:
        sensor.gate.set()
        monitor.stop()
    assert monitor._thread is None


def test_unexpected_error_does_not_end_collection(start_monitor, monkeypatch):
    monitor = start_monitor(_FakeSensor())
    original = monitor.classify
    calls = {"n": 0}

    def classify_failing_once(*args):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("예상하지 못한 오류")
        return original(*args)

    monkeypatch.setattr(monitor, "classify", classify_failing_once)
    assert _wait_until(lambda: calls["n"] >= 3)  # 오류 뒤에도 계속 수집한다
    assert monitor._thread.is_alive()


def test_cpu_baseline_is_taken_in_collection_thread(start_monitor):
    # psutil 7은 cpu_percent(interval=None)의 직전 호출을 스레드마다 기억한다.
    # 기준점을 다른 스레드에서 잡으면 첫 스냅샷의 CPU 값이 의미 없는 0.0이 된다.
    sensor = _ThreadRecordingSensor()
    monitor = start_monitor(sensor)
    assert _wait_until(lambda: len(sensor.cpu_threads) >= 3)
    assert set(sensor.cpu_threads) == {monitor._thread.ident}
