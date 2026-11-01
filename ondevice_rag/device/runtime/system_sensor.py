"""
SystemSensor(D-03)는 단말기 패키지 소속이라 공통 코어 작업과 묶이지 않음.

PsutilSystemSensor(D-04)와 ResourceMonitor(D-05)를 만들 때 SystemSensor 클래스가 필요함.
"""
# 나중에 수정 부탁해요! - 윤찬혁
from typing import Protocol

class SystemSensor(Protocol):
    def read_cpu_percent(self) -> float: ...
    def read_ram_percent(self) -> float: ...
    def read_cpu_temp_c(self) -> float | None: ...  # 못 읽으면 None