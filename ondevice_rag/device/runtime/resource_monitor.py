"""
ResourceMonitor: 단말 자원을 1초마다 수집해 ResourceSnapshot을 통째로 교체한다(D-05, D-06, 설계서 6.2절).

관련 클래스: 센서 포트 SystemSensor(D-03), 스냅샷을 쓰는 AdaptiveRuntimeController(D-02)
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime

from ondevice_rag.device.runtime.system_sensor import SystemSensor
from ondevice_rag.ragcore.domain.enums import ResourceLevel
from ondevice_rag.ragcore.domain.objects import ResourceSnapshot

logger = logging.getLogger(__name__)

_LEVEL_ORDER = {ResourceLevel.GOOD: 0, ResourceLevel.NORMAL: 1, ResourceLevel.CRITICAL: 2}


@dataclass(frozen=True)
class _Sample:
    """스냅샷과 그 측정 구간의 시작 시각(time.monotonic 기준).

    CPU 사용률은 직전 수집 시각부터 이번 수집 시각까지의 값이므로
    window_start는 직전 수집 시각이다. D-02는 이 값으로
    '생성이 끝난 뒤에 측정을 시작한 스냅샷'인지 가린다.
    """

    snapshot: ResourceSnapshot
    window_start: float


def _level_of(value: float, bounds: tuple[float, float]) -> ResourceLevel:
    """경계값을 넘으면 한 단계 위. 예: CPU (60, 85)면 60 이하 GOOD, 85 이하 NORMAL, 그 위 CRITICAL.

    6.8절의 'RAM 70%를 넘지 않으면 평상시 GOOD'에 맞춰 경계값 자체는 아래 등급에 넣는다.
    """
    normal_above, critical_above = bounds
    if value > critical_above:
        return ResourceLevel.CRITICAL
    if value > normal_above:
        return ResourceLevel.NORMAL
    return ResourceLevel.GOOD


class ResourceMonitor:
    """1초마다 자원을 수집해 최신 스냅샷을 통째로 교체한다."""

    def __init__(
        self,
        sensor: SystemSensor,
        interval_s: float = 1.0,
        cpu_bounds: tuple[float, float] = (60.0, 85.0),  # resource.cpu_percent
        ram_bounds: tuple[float, float] = (70.0, 85.0),  # resource.ram_percent
        temp_bounds: tuple[float, float] = (65.0, 75.0),  # resource.cpu_temp_c
    ) -> None:
        self._sensor = sensor
        self._interval_s = interval_s
        self._cpu_bounds = cpu_bounds
        self._ram_bounds = ram_bounds
        self._temp_bounds = temp_bounds
        self._current: _Sample | None = None
        self._changed = threading.Condition()  # 새 스냅샷을 기다리는 쪽(start, D-02)만 쓴다
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._cpu_primed = False  # 수집 스레드에서 CPU 사용률 기준점을 잡았는지
        self._last_cpu_read_at = 0.0  # 다음 스냅샷의 측정 구간 시작 시각

    def start(self) -> None:
        """수집 스레드를 시작하고, 첫 스냅샷이 나올 때까지(약 1초) 기다린다(D-05).

        그래서 start() 이후의 latest()는 항상 값이 있다. 첫 스냅샷이
        수집 주기 3번 안에 나오지 않으면 센서 고장으로 보고 RuntimeError.
        stop()이 끝내지 못한 이전 스레드가 아직 돌고 있어도 RuntimeError.
        """
        thread = self._thread
        if thread is not None and not self._stop.is_set():  # 이미 돌고 있음
            return
        if thread is not None and thread.is_alive():
            raise RuntimeError("이전 자원 수집 스레드가 아직 끝나지 않았습니다")
        self._current = None  # 다시 켤 때는 멈추기 전 값이 아니라 새로 잰 값을 기다린다
        self._cpu_primed = False
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="resource-monitor", daemon=True)
        self._thread.start()

        with self._changed:
            ready = self._changed.wait_for(
                lambda: self._current is not None, timeout=self._interval_s * 3
            )
        if not ready:
            self.stop()
            raise RuntimeError("자원 센서에서 첫 스냅샷을 만들지 못했습니다")

    def stop(self, timeout_s: float = 2.0) -> None:
        """수집 스레드를 멈춘다. 프로그램 종료와 시험에서 쓴다.

        timeout_s 안에 끝나지 않으면(센서 읽기가 걸려 있음) 경고를 남기고 스레드를 계속 기억해 둔다.
        """
        self._stop.set()
        thread = self._thread
        if thread is None:
            return
        thread.join(timeout_s)
        if thread.is_alive():
            logger.warning("자원 수집 스레드가 %.1f초 안에 끝나지 않았습니다", timeout_s)
        else:
            self._thread = None

    def latest(self) -> ResourceSnapshot:
        """최신 스냅샷. 잠금 없이 읽는다(D-05).

        첫 스냅샷이 나오기 전(start() 전)에 부르면 RuntimeError.
        """
        sample = self._current
        if sample is None:
            raise RuntimeError("ResourceMonitor.start() 전에는 스냅샷이 없습니다")
        return sample.snapshot

    def classify(
        self, cpu_percent: float, ram_percent: float, cpu_temp_c: float | None
    ) -> ResourceLevel:
        """지표별 등급 중 가장 나쁜 값. 온도가 None이면 CPU·RAM만 본다(D-06)."""
        levels = [
            _level_of(cpu_percent, self._cpu_bounds),
            _level_of(ram_percent, self._ram_bounds),
        ]
        if cpu_temp_c is not None:
            levels.append(_level_of(cpu_temp_c, self._temp_bounds))
        return max(levels, key=_LEVEL_ORDER.__getitem__)

    def wait_snapshot_after(self, since: float, timeout_s: float) -> ResourceSnapshot | None:
        """측정 구간 전체가 since 이후인 스냅샷을 최대 timeout_s 동안 기다린다(D-02용).

        since는 time.monotonic() 값이다. 최신 스냅샷이 이미 조건에 맞으면 바로
        돌려주고, 시간 안에 나오지 않으면 None을 돌려준다.
        """
        with self._changed:
            found = self._changed.wait_for(
                lambda: self._current is not None and self._current.window_start >= since,
                timeout=timeout_s,
            )
            current = self._current
            return current.snapshot if found and current is not None else None

    def _run(self) -> None:
        """수집 루프. 처리 시간 때문에 주기가 밀리지 않도록 정해진 시각마다 수집한다."""
        self._prime_cpu()
        next_tick = time.monotonic() + self._interval_s
        while not self._stop.wait(max(0.0, next_tick - time.monotonic())):
            try:
                if self._cpu_primed:
                    self._collect_once()
                else:
                    self._prime_cpu()
            except Exception:  # 안전망: 예상하지 못한 오류로 수집 스레드가 끝나지 않게 한다
                logger.exception("자원 수집 중 예상하지 못한 오류가 났습니다. 다음 주기에 다시 수집합니다")
            next_tick += self._interval_s
            now = time.monotonic()
            if next_tick <= now:  # 수집이 한 주기 넘게 밀렸으면 지금부터 다시 센다
                next_tick = now + self._interval_s

    def _prime_cpu(self) -> None:
        """CPU 사용률 기준점만 잡고 값은 버린다. 실패하면 다음 주기에 다시 잡는다.

        psutil의 cpu_percent(interval=None)는 직전 호출과 비교한 값이고, psutil 7은 직전 호출을
        스레드마다 따로 기억한다. 그래서 기준점은 반드시 이 수집 스레드 안에서 잡아야 한다.
        """
        try:
            self._sensor.read_cpu_percent()
        except Exception:
            logger.exception("CPU 사용률 기준점을 잡지 못해 다음 주기에 다시 시도합니다")
            return
        self._last_cpu_read_at = time.monotonic()
        self._cpu_primed = True

    def _collect_once(self) -> None:
        """센서를 한 번 읽어 스냅샷을 만든다. 실패해도 스레드는 멈추지 않고 이번 수집만 건너뛴다."""
        try:
            cpu_percent = self._sensor.read_cpu_percent()
        except Exception:
            logger.exception("CPU 사용률을 읽지 못해 이번 수집을 건너뜁니다")
            return
        window_start = self._last_cpu_read_at
        self._last_cpu_read_at = time.monotonic()

        try:
            ram_percent = self._sensor.read_ram_percent()
            cpu_temp_c = self._sensor.read_cpu_temp_c()
        except Exception:
            logger.exception("메모리·온도를 읽지 못해 이번 수집을 건너뜁니다")
            return

        snapshot = ResourceSnapshot(
            cpu_percent=cpu_percent,
            ram_percent=ram_percent,
            cpu_temp_c=cpu_temp_c,
            level=self.classify(cpu_percent, ram_percent, cpu_temp_c),
            measured_at=datetime.now().astimezone(),
        )
        self._publish(snapshot, window_start)

    def _publish(self, snapshot: ResourceSnapshot, window_start: float) -> None:
        """최신 스냅샷을 통째로 바꾸고, wait_snapshot_after로 기다리는 쪽을 깨운다."""
        with self._changed:
            self._current = _Sample(snapshot, window_start)
            self._changed.notify_all()
