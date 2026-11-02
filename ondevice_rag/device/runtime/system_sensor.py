"""
SystemSensor: 단말 CPU/RAM/온도를 읽는 포트(D-03). 단말기 패키지 소속이라 공통 코어 작업과 묶이지 않음.

관련 클래스: 구현체 PsutilSystemSensor(D-04), 이를 사용하는 ResourceMonitor(D-05)

단위는 퍼센트(0~100)와 섭씨. read_cpu_temp_c() 에서 온도를 못 읽으면 None을 반환
"""

from typing import Protocol

class SystemSensor(Protocol):
    def read_cpu_percent(self) -> float: ...
    def read_ram_percent(self) -> float: ...
    def read_cpu_temp_c(self) -> float | None: ...