"""
PsutilSystemSensor: SystemSensor 포트(D-03)를 psutil과 온도 파일로 구현한다(D-04, 설계서 6.2절).

관련 클래스: 이 센서를 1초마다 읽는 ResourceMonitor(D-05)
"""

from __future__ import annotations

import logging
from pathlib import Path

import psutil

logger = logging.getLogger(__name__)

THERMAL_ZONE_PATH = Path("/sys/class/thermal/thermal_zone0/temp")  # Raspberry Pi OS의 CPU 온도(밀리도)


class PsutilSystemSensor:
    def __init__(self, thermal_zone_path: Path = THERMAL_ZONE_PATH) -> None:
        self._thermal_zone_path = thermal_zone_path
        self._temp_warned = False  # 온도를 못 읽는다는 경고는 한 번만 남긴다(1초마다 읽으므로)

    def read_cpu_percent(self) -> float:
        """직전 호출부터 이번 호출까지 구간의 CPU 사용률(%).

        interval=None이라 기다리지 않는다. psutil 7은 직전 호출을 스레드마다 따로 기억하므로,
        같은 스레드에서 처음 부른 값은 의미가 없다(0.0). ResourceMonitor의 수집 스레드가
        처음에 한 번 읽고 버린다.
        """
        return psutil.cpu_percent(interval=None)

    def read_ram_percent(self) -> float:
        """메모리 사용률(%)."""
        return psutil.virtual_memory().percent

    def read_cpu_temp_c(self) -> float | None:
        """CPU 온도(°C). 온도 파일 값(밀리도)을 1000으로 나눈다. 읽지 못하면 None."""
        try:
            value = float(self._thermal_zone_path.read_text(encoding="ascii").strip()) / 1000
        except (OSError, ValueError) as error:
            if not self._temp_warned:
                logger.warning("CPU 온도를 읽지 못해 CPU·RAM만으로 판정합니다: %s", error)
                self._temp_warned = True
            return None
        self._temp_warned = False  # 다시 읽히면, 나중에 또 못 읽을 때 다시 경고한다
        return value
