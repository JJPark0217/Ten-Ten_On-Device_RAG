"""단말기 App systemd 서비스 파일 deploy/device/systemd/ondevice-rag-device.service 시험 (R-13).

실제 systemd 없이 파일 내용만 본다. 확인하는 것: 실행 명령이 단말기 App 진입점을 가리키는지, 개발용 옵션이 없는지,
root가 아닌 계정으로 도는지, 다시 띄우기·종료 설정, 폐쇄망 설정, systemd가 받지 않는 줄 끝 주석이 없는지,
설치 경로가 키오스크 스크립트·pi-setup.md와 같은지. Pi에서 실제로 도는지는 pi-setup.md 1-1절 절차로 확인한다.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
UNIT = ROOT / "deploy" / "device" / "systemd" / "ondevice-rag-device.service"
KIOSK = ROOT / "deploy" / "device" / "kiosk" / "start-kiosk.sh"
PI_SETUP = ROOT / "deploy" / "device" / "pi-setup.md"
DEVICE_MAIN = ROOT / "ondevice_rag" / "device" / "main.py"
INSTALL_DIR = "/opt/ondevice-rag"


def _parse(text: str) -> dict[str, dict[str, list[str]]]:
    """systemd 단위 파일을 {섹션: {키: [값, ...]}}로 읽는다. 같은 키가 여러 번 나오면 차례대로 모은다.
    줄 끝 역슬래시(이어 쓰기)는 다음 줄과 공백 하나로 잇는다."""
    sections: dict[str, dict[str, list[str]]] = {}
    current: dict[str, list[str]] | None = None
    pending = ""
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if line.startswith(("#", ";")) or (not pending and not line):   # 이어 쓰는 줄 사이의 주석도 systemd는 무시한다
            continue
        if line.endswith("\\"):
            pending += line[:-1].rstrip() + " "
            continue
        line, pending = pending + line, ""
        if line.startswith("[") and line.endswith("]"):
            current = sections.setdefault(line[1:-1], {})
            continue
        assert current is not None, f"{number}행: 섹션 밖의 설정 {raw!r}"
        key, sep, value = line.partition("=")
        assert sep, f"{number}행: '키=값' 형식이 아님 {raw!r}"
        current.setdefault(key.strip(), []).append(value.strip())
    return sections


@pytest.fixture(scope="module")
def text() -> str:
    return UNIT.read_bytes().decode("utf-8")


@pytest.fixture(scope="module")
def unit(text: str) -> dict[str, dict[str, list[str]]]:
    return _parse(text)


def _one(unit: dict, section: str, key: str) -> str:
    values = unit[section].get(key, [])
    assert len(values) == 1, f"[{section}] {key}는 한 번만 있어야 함: {values}"
    return values[0]


def _seconds(value: str) -> float:
    """systemd 시간 값(예: 10, 10s, 1min, 1min 30s)을 초로."""
    units = {"": 1, "s": 1, "sec": 1, "m": 60, "min": 60, "h": 3600}
    parts = re.findall(r"(\d+(?:\.\d+)?)\s*([a-z]*)", value)
    assert parts and "".join(n + u for n, u in parts) == value.replace(" ", ""), f"시간 값을 읽지 못함: {value!r}"
    return sum(float(number) * units[unit] for number, unit in parts)


def _environment(unit: dict) -> dict[str, str]:
    env: dict[str, str] = {}
    for value in unit["Service"].get("Environment", []):
        name, sep, setting = value.partition("=")
        assert sep and " " not in value, f"Environment 한 줄에 변수 하나(따옴표·공백 없음): {value!r}"
        env[name] = setting
    return env


def test_sections_and_lf_line_endings(text, unit):
    assert "\r" not in text, "Pi에 그대로 복사하므로 줄 끝은 LF여야 함"
    assert set(unit) == {"Unit", "Service", "Install"}


def test_gitattributes_keeps_service_files_lf():
    rules = (ROOT / ".gitattributes").read_text(encoding="utf-8").splitlines()
    assert "*.service text eol=lf" in rules


def test_no_trailing_comments_in_settings(text):
    """systemd는 줄 끝 주석을 받지 않는다(# 뒤가 값에 들어간다). 주석은 따로 한 줄로 써야 한다.
    값 안의 #·;(예: 문서 주소의 #절)는 받으므로, 공백 뒤에 오는 #·;만 줄 끝 주석으로 본다."""
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if line.startswith(("#", ";")) or "=" not in line:
            continue
        assert not re.search(r"\s[#;]", line), f"{number}행: 설정 줄 끝에 주석 {raw!r}"


def test_exec_start_runs_device_app_without_dev_flags(unit):
    argv = _one(unit, "Service", "ExecStart").split()
    assert argv == [f"{INSTALL_DIR}/.venv/bin/python", "-m", "ondevice_rag.device.main"], \
        "개발용 옵션(--allow-missing-core, --allow-insecure-http)은 덮어쓰기 파일로만 붙인다"
    source = DEVICE_MAIN.read_text(encoding="utf-8")
    assert 'if __name__ == "__main__"' in source and "sys.exit(main())" in source


def test_working_directory_is_install_dir(unit):
    """python -m은 작업 폴더를 모듈 검색 경로 앞에 넣는다. 작업 폴더가 프로그램 폴더여야 ondevice_rag를 찾는다."""
    assert _one(unit, "Service", "WorkingDirectory") == INSTALL_DIR
    assert (ROOT / "ondevice_rag" / "__init__.py").is_file()


def test_runs_as_unprivileged_service_account(unit):
    assert _one(unit, "Service", "User") == "ondevice-rag"
    assert _one(unit, "Service", "NoNewPrivileges") == "yes"
    assert _one(unit, "Service", "UMask") == "0077"
    # strict이면 /opt도 읽기 전용이라 ReadWritePaths 없이는 var/에 쓰지 못한다. full은 /usr·/boot·/etc만 막는다
    assert _one(unit, "Service", "ProtectSystem") == "full"
    assert _one(unit, "Service", "ProtectHome") == "yes"


def test_restart_policy_stops_after_repeated_failures(unit):
    assert _one(unit, "Service", "Type") == "exec"
    assert _one(unit, "Service", "Restart") == "on-failure"
    restart_s = _seconds(_one(unit, "Service", "RestartSec"))
    burst = int(_one(unit, "Unit", "StartLimitBurst"))
    interval_s = _seconds(_one(unit, "Unit", "StartLimitIntervalSec"))
    assert restart_s > 0
    # 빨리 실패하는 경우(설정 오류) 한도 안에 burst번이 들어가야 다시 띄우기가 실제로 멈춘다
    assert burst * restart_s < interval_s
    assert _seconds(_one(unit, "Service", "TimeoutStopSec")) >= 10


def test_seconds_reads_systemd_time_spans():
    assert [_seconds(v) for v in ("10", "10s", "1min", "1min 30s", "2h")] == [10, 10, 60, 90, 7200]


def test_does_not_wait_for_network_or_clock(unit):
    """폐쇄망·서버가 꺼진 때에도 단말기 답변은 되어야 한다. 서버 연결은 App의 연결 모니터가 맡는다.
    시계 동기화(time-sync.target)를 기다리면 systemd-time-wait-sync를 켠 단말기가 NTP 없이 뜨지 않는다(ISS-131)."""
    ordering = " ".join(unit["Unit"].get("After", []) + unit["Unit"].get("Wants", []) + unit["Unit"].get("Requires", []))
    assert "network-online.target" not in ordering
    assert "time-sync.target" not in ordering


def test_offline_and_cache_environment(unit):
    env = _environment(unit)
    assert env["HF_HUB_OFFLINE"] == "1"
    assert env["TRANSFORMERS_OFFLINE"] == "1"
    assert env["ANONYMIZED_TELEMETRY"] == "False"
    assert env["PYTHONUNBUFFERED"] == "1"
    cache_dir = _one(unit, "Service", "CacheDirectory")
    assert env["XDG_CACHE_HOME"] == f"%C/{cache_dir}", "캐시는 systemd가 서비스 계정 소유로 만드는 폴더에 둔다"


def test_starts_at_boot(unit):
    assert _one(unit, "Install", "WantedBy") == "multi-user.target"


def test_paths_and_account_match_kiosk_and_setup_doc(unit):
    kiosk = KIOSK.read_text(encoding="utf-8")
    setup = PI_SETUP.read_text(encoding="utf-8")
    assert f"{INSTALL_DIR}/deploy/device/kiosk/start-kiosk.sh" in kiosk
    assert f"{INSTALL_DIR}/.venv/bin/python" in setup
    assert "deploy/device/systemd/ondevice-rag-device.service" in setup
    user = _one(unit, "Service", "User")
    assert f"--shell /usr/sbin/nologin {user}" in setup
    assert f"-o {user} -g {user} -m 700 {INSTALL_DIR}/var" in setup
    # 문서의 개발용 덮어쓰기 예시가 서비스 파일의 실행 명령에서 옵션만 더한 것인지
    assert f"ExecStart={_one(unit, 'Service', 'ExecStart')} --allow-insecure-http" in setup
