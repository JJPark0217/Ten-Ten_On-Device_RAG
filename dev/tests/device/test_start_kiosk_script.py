"""키오스크 실행 스크립트 deploy/device/kiosk/start-kiosk.sh 시험 (R-14, R-19).

브라우저를 띄우지 않고 ONDEVICE_RAG_KIOSK_DRY_RUN=1로 만들어질 명령만 본다. bash가 없으면 건너뛴다
(Windows에서는 Git for Windows의 bash를 쓴다. WSL의 System32\\bash.exe는 쓰지 않는다).
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "deploy" / "device" / "kiosk" / "start-kiosk.sh"


def _find_bash() -> str | None:
    candidates = [os.environ.get("ONDEVICE_RAG_TEST_BASH"), shutil.which("bash")]
    if os.name == "nt":
        candidates.append(r"C:\Program Files\Git\bin\bash.exe")
    for path in candidates:
        if path and Path(path).is_file() and "system32" not in path.lower():
            return path
    return None


BASH = _find_bash()
pytestmark = pytest.mark.skipif(BASH is None, reason="bash가 없어 셸 스크립트 시험을 건너뜁니다")


def _run_script(env: dict[str, str], timeout: float = 60) -> subprocess.CompletedProcess:
    """스크립트를 돌린다. 시간이 넘으면 프로세스 트리째 끝낸다(Windows의 Git Bash 실행기는 진짜 bash를 자식으로
    띄우므로 실행기만 죽이면 반복 루프가 남아 출력 파이프를 붙잡고 시험이 멈춘다)."""
    kwargs = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
    proc = subprocess.Popen([BASH, str(SCRIPT)], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, encoding="utf-8", errors="replace", **kwargs)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
        else:
            import signal
            os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate()
        pytest.fail(f"start-kiosk.sh가 {timeout}초 안에 끝나지 않았습니다")
    return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)


def run(env_extra: dict[str, str] | None = None, drop: tuple[str, ...] = ()) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("ONDEVICE_RAG_") and k not in drop}
    env.update({"ONDEVICE_RAG_KIOSK_DRY_RUN": "1", "ONDEVICE_RAG_KIOSK_BROWSER": "chromium-browser",
                "ONDEVICE_RAG_PYTHON": sys.executable, "PYTHONIOENCODING": "utf-8"})
    env.update(env_extra or {})
    return _run_script(env)


def lines(result: subprocess.CompletedProcess) -> list[str]:
    assert result.returncode == 0, result.stderr
    return result.stdout.splitlines()


def test_script_uses_lf_line_endings():
    assert b"\r\n" not in SCRIPT.read_bytes()


def test_port_from_env_opens_local_screen_in_kiosk():
    out = lines(run({"ONDEVICE_RAG_UI_PORT": "8765"}, drop=("WAYLAND_DISPLAY",)))
    assert out[0] == "chromium-browser"
    assert out[-1] == "http://127.0.0.1:8765/"
    for flag in ("--kiosk", "--noerrdialogs", "--password-store=basic", "--disable-pinch", "--no-first-run"):
        assert flag in out
    # 쓸어서 뒤로 가기는 기능으로 끈다. --disable-features는 마지막 것만 먹으므로 하나여야 한다
    assert [x for x in out if x.startswith("--disable-features")] == [
        "--disable-features=Translate,OverscrollHistoryNavigation"]
    assert any(x.startswith("--user-data-dir=") for x in out)
    assert not any(x.startswith("--ozone-platform") for x in out)   # Wayland가 아니면 넣지 않는다


def test_port_from_config_local(tmp_path):
    (tmp_path / "config.yaml").write_text("device:\n  heartbeat_interval_s: 5\n", encoding="utf-8")
    (tmp_path / "config.local.yaml").write_text("device:\n  ui_port: 8123\n", encoding="utf-8")
    out = lines(run({"ONDEVICE_RAG_CONFIG_DIR": str(tmp_path)}))
    assert out[-1] == "http://127.0.0.1:8123/"


def test_env_port_wins_over_config(tmp_path):
    (tmp_path / "config.yaml").write_text("device:\n  ui_port: 8123\n", encoding="utf-8")
    out = lines(run({"ONDEVICE_RAG_CONFIG_DIR": str(tmp_path), "ONDEVICE_RAG_UI_PORT": "9000"}))
    assert out[-1] == "http://127.0.0.1:9000/"


@pytest.mark.parametrize("local", ["device:\n  ui_port:\n", "device:\n  ui_port: \"8080\"\n",
                                   "device:\n  ui_port: true\n", "{}\n"])
def test_missing_or_non_integer_port_in_config_fails(tmp_path, local):
    (tmp_path / "config.yaml").write_text("device:\n  heartbeat_interval_s: 5\n", encoding="utf-8")
    (tmp_path / "config.local.yaml").write_text(local, encoding="utf-8")
    result = run({"ONDEVICE_RAG_CONFIG_DIR": str(tmp_path)})
    assert result.returncode != 0
    assert "device.ui_port" in result.stderr
    assert result.stdout == ""


@pytest.mark.parametrize("port", ["abc", "0", "65536", "80a", "-1", "99999999999999999999", "0008080", "00000"])
def test_bad_env_port_fails(port):
    result = run({"ONDEVICE_RAG_UI_PORT": port})
    assert result.returncode != 0
    assert result.stdout == ""


def test_leading_zero_port_is_read_as_decimal():
    assert lines(run({"ONDEVICE_RAG_UI_PORT": "08080"}))[-1] == "http://127.0.0.1:8080/"


def test_script_is_executable_in_git():
    # autostart가 스크립트를 바로 실행하므로 저장소에 실행 권한(100755)으로 들어가야 한다
    git = shutil.which("git")
    if git is None:
        pytest.skip("git이 없습니다")
    rel = SCRIPT.relative_to(ROOT).as_posix()
    out = subprocess.run([git, "ls-files", "-s", "--", rel], cwd=ROOT, capture_output=True, text=True)
    if out.returncode != 0 or not out.stdout.strip():
        pytest.skip("스크립트가 아직 git에 올라가지 않았습니다")
    assert out.stdout.split()[0] == "100755"


def test_unreadable_config_fails_with_hint(tmp_path):
    result = run({"ONDEVICE_RAG_CONFIG_DIR": str(tmp_path / "없음")})   # config.yaml이 없다
    assert result.returncode != 0
    assert "ONDEVICE_RAG_PYTHON" in result.stderr


def test_bad_wait_value_fails():
    for wait in ("soon", "99999999999999999999"):
        result = run({"ONDEVICE_RAG_UI_PORT": "8765", "ONDEVICE_RAG_KIOSK_WAIT_S": wait})
        assert result.returncode != 0
        assert "ONDEVICE_RAG_KIOSK_WAIT_S" in result.stderr


def test_wayland_adds_ozone_and_ime_only_when_asked():
    plain = lines(run({"ONDEVICE_RAG_UI_PORT": "8765", "WAYLAND_DISPLAY": "wayland-0"}))
    assert "--ozone-platform=wayland" in plain
    assert "--enable-wayland-ime" not in plain
    ime = lines(run({"ONDEVICE_RAG_UI_PORT": "8765", "WAYLAND_DISPLAY": "wayland-0", "ONDEVICE_RAG_KIOSK_IME": "1"}))
    assert {"--enable-wayland-ime", "--wayland-text-input-version=3"} <= set(ime)


def test_ime_without_wayland_is_ignored_with_note():
    result = run({"ONDEVICE_RAG_UI_PORT": "8765", "ONDEVICE_RAG_KIOSK_IME": "1"}, drop=("WAYLAND_DISPLAY",))
    assert "--enable-wayland-ime" not in lines(result)
    assert "Wayland" in result.stderr


def test_profile_dir_can_be_set():
    out = lines(run({"ONDEVICE_RAG_UI_PORT": "8765", "ONDEVICE_RAG_KIOSK_PROFILE": "/srv/kiosk"}))
    assert "--user-data-dir=/srv/kiosk" in out


def test_missing_browser_fails():
    # 브라우저를 지정하지 않고, PATH에는 스크립트가 쓰는 기본 명령(dirname)만 둔다
    dirname = shutil.which("dirname") or "/usr/bin/dirname"
    bin_dir = str(Path(dirname).parent)
    if shutil.which("chromium-browser", path=bin_dir) or shutil.which("chromium", path=bin_dir):
        pytest.skip("기본 명령 폴더에 Chromium이 있습니다")
    env = {k: v for k, v in os.environ.items() if not k.startswith("ONDEVICE_RAG_")}
    env.update({"ONDEVICE_RAG_KIOSK_DRY_RUN": "1", "ONDEVICE_RAG_UI_PORT": "8765", "PATH": bin_dir})
    result = _run_script(env)
    assert result.returncode != 0
    assert "Chromium" in result.stderr


def _free_port() -> int:
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _fake_browser(tmp_path: Path, fail_first: bool = False) -> Path:
    """받은 인자를 args.txt에 적고 실행 횟수를 runs.txt에 센다. fail_first면 첫 실행은 종료 코드 1로 끝나고,
    그 밖에는 다시 열기 반복을 끝내려고 부모(start-kiosk.sh)를 끝낸다."""
    fake = tmp_path / "fake-browser.sh"
    body = ['#!/usr/bin/env bash', 'd="$(dirname "$0")"', 'for a in "$@"; do echo "$a"; done > "$d/args.txt"',
            'echo run >> "$d/runs.txt"']
    if fail_first:
        body.append('if [ "$(wc -l < "$d/runs.txt")" -eq 1 ]; then exit 1; fi')
    body.append('kill "$PPID"')
    fake.write_text("\n".join(body) + "\n", encoding="utf-8", newline="\n")
    fake.chmod(0o755)
    return fake


def _real_run(tmp_path: Path, port: int, wait_s: str, fail_first: bool = False) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("ONDEVICE_RAG_")}
    env.update({"ONDEVICE_RAG_UI_PORT": str(port), "ONDEVICE_RAG_KIOSK_WAIT_S": wait_s,
                "ONDEVICE_RAG_KIOSK_BROWSER": str(_fake_browser(tmp_path, fail_first)),
                "ONDEVICE_RAG_KIOSK_PROFILE": str(tmp_path / "profile"), "ONDEVICE_RAG_PYTHON": sys.executable})
    return _run_script(env)


def test_real_run_waits_then_opens_and_clears_crash_notice(tmp_path):
    prefs = tmp_path / "profile" / "Default" / "Preferences"
    prefs.parent.mkdir(parents=True)
    prefs.write_text('{"profile":{"exit_type":"Crashed","exited_cleanly":false}}', encoding="utf-8")
    port = _free_port()                                    # 아무도 듣지 않는 포트: 1초 기다린 뒤 그래도 연다
    result = _real_run(tmp_path, port, "1")
    args = (tmp_path / "args.txt").read_text(encoding="utf-8").splitlines()
    assert args[-1] == f"http://127.0.0.1:{port}/"
    assert "--kiosk" in args and "--disable-features=Translate,OverscrollHistoryNavigation" in args
    assert "응답하지 않았습니다" in result.stderr
    text = prefs.read_text(encoding="utf-8")
    assert '"exit_type":"Normal"' in text and '"exited_cleanly":true' in text


def test_real_run_does_not_warn_when_screen_answers(tmp_path):
    import http.server
    import threading
    server = http.server.HTTPServer(("127.0.0.1", 0), http.server.SimpleHTTPRequestHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        result = _real_run(tmp_path, server.server_address[1], "5")
    finally:
        server.shutdown()
        server.server_close()
    assert (tmp_path / "args.txt").is_file()
    assert "응답하지 않았습니다" not in result.stderr
    assert (tmp_path / "profile").is_dir()                 # 프로필 폴더를 만든다


def test_wait_zero_opens_at_once_without_checking(tmp_path):
    result = _real_run(tmp_path, _free_port(), "0")
    assert (tmp_path / "args.txt").is_file()
    assert "응답하지 않았습니다" not in result.stderr


def test_browser_crash_is_logged_and_reopened(tmp_path):
    # 첫 실행이 종료 코드 1로 끝나도 스크립트가 같이 끝나지 않고(set -e) 3초 뒤 다시 연다
    result = _real_run(tmp_path, _free_port(), "0", fail_first=True)
    assert (tmp_path / "runs.txt").read_text(encoding="utf-8").split() == ["run", "run"]
    assert "종료 코드 1" in result.stderr
    assert "다시 엽니다" in result.stderr


@pytest.mark.skipif(os.name == "nt", reason="flock은 Linux(Pi)에서만 확인한다")
def test_second_instance_is_refused_while_first_holds_lock(tmp_path):
    import fcntl
    if shutil.which("flock") is None:
        pytest.skip("flock이 없습니다")
    profile = tmp_path / "profile"
    profile.mkdir()
    with open(profile / ".start-kiosk.lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)        # 첫 인스턴스가 잡고 있는 것처럼
        result = _real_run(tmp_path, _free_port(), "0")
    assert result.returncode != 0
    assert "이미 실행 중" in result.stderr
    assert not (tmp_path / "args.txt").exists()
