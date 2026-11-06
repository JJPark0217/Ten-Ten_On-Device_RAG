"""PsutilSystemSensor 시험(D-04)."""

from __future__ import annotations

import logging
from types import SimpleNamespace

import psutil

from ondevice_rag.device.runtime.psutil_system_sensor import PsutilSystemSensor


def test_cpu_percent_reads_since_last_call_without_waiting(monkeypatch):
    calls = []

    def fake_cpu_percent(interval=0.0):
        calls.append(interval)
        return 42.0

    monkeypatch.setattr(psutil, "cpu_percent", fake_cpu_percent)
    assert PsutilSystemSensor().read_cpu_percent() == 42.0
    assert calls == [None]  # interval=None: 직전 호출과 비교, 기다리지 않음


def test_ram_percent_comes_from_virtual_memory(monkeypatch):
    monkeypatch.setattr(psutil, "virtual_memory", lambda: SimpleNamespace(percent=63.2))
    assert PsutilSystemSensor().read_ram_percent() == 63.2


def test_temperature_file_is_millidegrees(tmp_path):
    zone = tmp_path / "temp"
    zone.write_text("48312\n", encoding="ascii")
    assert PsutilSystemSensor(thermal_zone_path=zone).read_cpu_temp_c() == 48.312


def test_missing_temperature_file_gives_none_and_warns_once(tmp_path, caplog):
    sensor = PsutilSystemSensor(thermal_zone_path=tmp_path / "없음")
    with caplog.at_level(logging.WARNING):
        assert sensor.read_cpu_temp_c() is None
        assert sensor.read_cpu_temp_c() is None
    assert len([r for r in caplog.records if "온도" in r.getMessage()]) == 1


def test_warns_again_when_temperature_fails_after_recovering(tmp_path, caplog):
    zone = tmp_path / "temp"
    sensor = PsutilSystemSensor(thermal_zone_path=zone)
    with caplog.at_level(logging.WARNING):
        sensor.read_cpu_temp_c()  # 없음: 경고
        zone.write_text("50000", encoding="ascii")
        assert sensor.read_cpu_temp_c() == 50.0  # 다시 읽힘
        zone.unlink()
        sensor.read_cpu_temp_c()  # 또 없음: 다시 경고
    assert len([r for r in caplog.records if "온도" in r.getMessage()]) == 2


def test_unreadable_temperature_value_gives_none(tmp_path):
    zone = tmp_path / "temp"
    zone.write_text("not-a-number", encoding="ascii")
    assert PsutilSystemSensor(thermal_zone_path=zone).read_cpu_temp_c() is None


def test_real_psutil_values_are_percentages():
    sensor = PsutilSystemSensor()
    sensor.read_cpu_percent()  # 첫 호출은 기준점
    assert 0.0 <= sensor.read_cpu_percent() <= 100.0
    assert 0.0 <= sensor.read_ram_percent() <= 100.0
