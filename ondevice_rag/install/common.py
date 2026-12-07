"""설치 도우미 공통 부분: 화면 입출력, 내려받기·검증, 용량, 역할(서버/단말기) 확인, Python 환경, 네트워크, 설정 쓰기.

표준 라이브러리만 쓴다(가상 환경을 만들기 전에도 돈다). 서버 쪽은 server.py, 단말기 쪽은 device.py.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import platform
import re
import shutil
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[2]
MANIFEST_PATH = PROJECT_ROOT / "deploy" / "install-manifest.json"
STATE_FILE = Path("config") / "install-state.json"        # 이 폴더를 무엇(server/device)으로 설치했는지. 커밋하지 않음
LOCAL_CONFIG = Path("config") / "config.local.yaml"
PREREQ_DIR = Path(".prereq")                                # 내려받기 스크립트가 받은 Python·Ollama·임시 파일
DOWNLOADS_DIR = PREREQ_DIR / "downloads"
# 판 전용 wheel(cp311 등)은 그 판에만 설치되므로 잠금 파일을 Python 판마다 따로 둔다(deploy/*/locks/<플랫폼>-py3XX.txt).
# 3.15는 Pi에서 확인한 판(numpy·scipy 등)에 wheel이 없어 뺐다(12-07 확인).
SUPPORTED_PYTHONS = ((3, 11), (3, 12), (3, 13), (3, 14))
PYTHON_RANGE = "3.11~3.14"
USER_AGENT = "ondevice-rag-installer/1.0"
OFFLINE_ENV = {"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "ANONYMIZED_TELEMETRY": "False",
               "PYTHONUNBUFFERED": "1"}


class InstallError(Exception):
    """설치를 이어 갈 수 없는 문제. 메시지는 사용자에게 그대로 보여 준다."""


class UserQuit(Exception):
    """사용자가 끝내기를 골랐거나 입력이 닫혔다."""


# ---------------------------------------------------------------- 화면

class UI:
    """터미널 질문과 출력. assume_yes면 예/아니오는 '예', 메뉴는 기본값으로 답한다(무인 실행용)."""

    def __init__(self, assume_yes: bool = False, input_fn: Callable[[str], str] = input,
                 output: Callable[[str], None] | None = None) -> None:
        self.assume_yes = assume_yes
        self._input = input_fn
        self._output = output or (lambda text: print(text, flush=True))

    def say(self, text: str = "") -> None:
        self._output(text)

    def step(self, title: str) -> None:
        self.say(f"\n==== {title} ====")

    def ok(self, text: str) -> None:
        self.say(f"  [확인] {text}")

    def warn(self, text: str) -> None:
        self.say(f"  [주의] {text}")

    def missing(self, text: str) -> None:
        self.say(f"  [없음] {text}")

    def ask(self, prompt: str, default: str | None = None) -> str:
        if self.assume_yes and default is not None:
            self.say(f"{prompt}{default} (자동)")
            return default
        try:
            answer = self._input(prompt)
        except (EOFError, KeyboardInterrupt):
            raise UserQuit() from None
        answer = answer.strip()
        return answer if answer or default is None else default

    def yes_no(self, question: str, default: bool = False) -> bool:
        if self.assume_yes:
            self.say(f"{question} 예 (자동)")
            return True
        hint = "[Y/n]" if default else "[y/N]"
        while True:
            answer = self.ask(f"{question} {hint} ", "y" if default else "n").lower()
            if answer in ("y", "yes", "예", "ㅇ"):
                return True
            if answer in ("n", "no", "아니오", "아니요"):
                return False
            self.say("  y(예) 또는 n(아니오)로 답해 주세요.")

    def choose(self, question: str, options: Sequence[tuple[str, str]], default: str) -> str:
        """options: (글자, 설명). 화면에는 '[R] 다시 확인'처럼 버튼 목록으로 보인다."""
        keys = {key.lower(): key for key, _ in options}
        self.say(question)
        for key, label in options:
            self.say(f"  [{key}] {label}")
        while True:
            answer = self.ask(f"고르세요 ({'/'.join(k for k, _ in options)}): ", default).lower()
            if answer in keys:
                return keys[answer]
            self.say("  목록의 글자 하나를 입력해 주세요.")


def fmt_bytes(n: int | float) -> str:
    """사람이 읽는 크기와 정확한 바이트 수. GB·MB는 10의 거듭제곱(1GB = 1,000,000,000바이트)."""
    n = int(n)
    if n >= 10**9:
        short = f"{n / 10**9:.2f}GB"
    elif n >= 10**6:
        short = f"{n / 10**6:.1f}MB"
    elif n >= 10**3:
        short = f"{n / 10**3:.1f}KB"
    else:
        short = f"{n}B"
    return f"{short} ({n:,}바이트)"


def short_bytes(n: int | float) -> str:
    return fmt_bytes(n).split(" ")[0]


# ---------------------------------------------------------------- 플랫폼·목록

def platform_key() -> str:
    """'linux-x86_64', 'linux-aarch64', 'windows-amd64' 등. 목록(install-manifest.json)의 키와 같다."""
    machine = platform.machine().lower()
    arch = {"amd64": "x86_64", "x86_64": "x86_64", "x64": "x86_64", "aarch64": "aarch64", "arm64": "aarch64"}.get(machine, machine)
    if os.name == "nt":
        return "windows-amd64" if arch == "x86_64" else f"windows-{arch}"
    system = "linux" if sys.platform.startswith("linux") else sys.platform
    return f"{system}-{arch}"


def load_manifest(path: Path = MANIFEST_PATH) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def read_requirements(path: Path) -> list[str]:
    """requirements.txt의 요구 사항 줄(주석·빈 줄·옵션 줄 제외)."""
    lines = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if line and not line.startswith("-"):
            lines.append(line)
    return lines


# ---------------------------------------------------------------- 실행·역할

def run(cmd: Sequence[str | Path], *, env: dict[str, str] | None = None, cwd: Path | None = None,
        check: bool = True, capture: bool = False, timeout: float | None = None) -> subprocess.CompletedProcess:
    full_env = None if env is None else {**os.environ, **env}
    try:
        result = subprocess.run([str(c) for c in cmd], env=full_env, cwd=cwd, timeout=timeout,
                                capture_output=capture, text=capture, encoding="utf-8" if capture else None,
                                errors="replace" if capture else None)
    except FileNotFoundError as error:
        raise InstallError(f"실행 파일을 찾지 못했습니다: {cmd[0]}") from error
    except OSError as error:                      # 망가진 실행 파일(WinError 193), 실행 권한 없음 등
        raise InstallError(f"실행하지 못했습니다: {cmd[0]} ({error})") from error
    except subprocess.TimeoutExpired as error:
        raise InstallError(f"명령이 {timeout:.0f}초 안에 끝나지 않았습니다: {' '.join(str(c) for c in cmd[:3])} …") from error
    if check and result.returncode != 0:
        tail = (result.stderr or "")[-1500:] if capture else ""
        raise InstallError(f"명령이 실패했습니다(종료 코드 {result.returncode}): {' '.join(str(c) for c in cmd[:4])} …\n{tail}")
    return result


def read_state(root: Path) -> dict[str, Any]:
    path = root / STATE_FILE
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def write_state(root: Path, state: dict[str, Any]) -> None:
    path = root / STATE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


ROLE_NAMES = {"server": "서버", "device": "단말기"}
# 다른 역할로 쓰던 폴더라는 흔적(설치 상태 파일이 없을 때). 각 역할의 DB와 그 역할만 받는 파일.
ROLE_SIGNS = {
    "server": ("var/db/server.sqlite3", "certs/server/server.key", "models/tokenizer/tokenizer.json", ".prereq/ollama",
               "models/ollama"),
    "device": ("var/db/device.sqlite3", "models/llm/*.gguf", "certs/pinned/server.crt"),
}


def role_conflict(root: Path, role: str) -> str | None:
    """이 폴더를 다른 역할로 이미 쓰고 있으면 이유를 돌려준다. 서버와 단말기는 config/config.local.yaml과 var/를
    같은 이름으로 쓰므로 한 폴더에 둘 다 설치하면 서로 덮어쓴다(12-07 결정: 같은 폴더에 두지 않는다)."""
    other = "device" if role == "server" else "server"
    state = read_state(root)
    if state.get("role") == other:
        return f"이 폴더는 {ROLE_NAMES[other]}로 설치되어 있습니다({STATE_FILE.as_posix()})."
    if state.get("role") == role:
        return None
    if state.get("prepared_for") == other:
        return (f"이 폴더에는 {ROLE_NAMES[other]}용으로 내려받거나 설치하던 것이 있습니다({STATE_FILE.as_posix()}). "
                f"{ROLE_NAMES[other]}용으로 받거나 설치한 것이 없다면 {STATE_FILE.as_posix()}를 지우고 다시 실행하세요.")
    found = [sign for sign in ROLE_SIGNS[other] if any(root.glob(sign))]
    if "certs/pinned/server.crt" in found and (root / "certs" / "server" / "server.key").exists():
        found.remove("certs/pinned/server.crt")   # 예전 서버 인증서 스크립트도 서버 폴더에 공개 인증서를 복사해 둔다
    if found:
        return f"이 폴더에 {ROLE_NAMES[other]}가 쓰던 파일이 있습니다: {', '.join(found)}"
    config = root / LOCAL_CONFIG
    if config.is_file():
        text = config.read_text(encoding="utf-8", errors="replace")
        if role == "server" and re.search(r"^\s*server_url:\s*['\"]?https?://", text, re.M):
            return f"{LOCAL_CONFIG.as_posix()}에 단말기 설정(device.server_url)이 있습니다."
        if role == "device" and re.search(r"^\s*https_port:\s*\d", text, re.M):
            return f"{LOCAL_CONFIG.as_posix()}에 서버 설정(server.https_port)이 있습니다."
    return None


def check_role(root: Path, role: str) -> None:
    reason = role_conflict(root, role)
    if reason:
        raise InstallError(
            f"{reason}\n서버와 단말기를 같은 폴더에 두지 마세요. 설정(config/config.local.yaml), 데이터(var/), "
            f"가상 환경(.venv)이 겹쳐 서로 덮어씁니다. 제출물 압축 파일을 {ROLE_NAMES[role]}용으로 다른 폴더(또는 다른 PC)에 "
            "따로 풀어 설치하세요.")


def mark_folder(root: Path, role: str) -> None:
    """이 폴더에 이 역할로 무언가를 쓰기 시작했다고 상태 파일에 적는다(내려받기를 확인한 뒤, 또는 설치가 사전 확인을 통과한 뒤).
    설치가 끝나기 전에 내려받기만 한 폴더도 다른 역할의 설치 파일이 알아보게 하려는 것이다(두 역할이 같은 .venv를 쓰므로).
    잘못 실행했다가 바로 끝낸 경우에는 적지 않는다."""
    check_role(root, role)
    state = read_state(root)
    if state.get("prepared_for") != role:
        state["prepared_for"] = role
        write_state(root, state)


# ---------------------------------------------------------------- 내려받기·검증

def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def git_blob_sha1(path: Path) -> str:
    """Git 개체 해시(Hugging Face가 LFS가 아닌 작은 파일에 주는 oid)."""
    digest = hashlib.sha1()
    digest.update(f"blob {path.stat().st_size}\0".encode())
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def file_matches(path: Path, *, size: int | None = None, sha256: str | None = None, git_oid: str | None = None) -> bool:
    if not path.is_file():
        return False
    if size is not None and path.stat().st_size != size:
        return False
    if sha256 and sha256_file(path) != sha256.lower():
        return False
    if git_oid and git_blob_sha1(path) != git_oid.lower():
        return False
    return True


def download(url: str, dest: Path, ui: UI, *, size: int | None = None, sha256: str | None = None,
             git_oid: str | None = None, label: str | None = None) -> Path:
    """url을 dest로 받는다. 끊기면 다음 실행에 이어 받고(.part), 크기·해시가 목록과 다르면 지우고 멈춘다."""
    label = label or dest.name
    if file_matches(dest, size=size, sha256=sha256, git_oid=git_oid):
        ui.ok(f"{label}: 이미 받아 두었습니다")
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    start = part.stat().st_size if part.exists() else 0
    if size is not None and start >= size:
        part.unlink()
        start = 0
    headers = {"User-Agent": USER_AGENT}
    if start:
        headers["Range"] = f"bytes={start}-"
    request = urllib.request.Request(url, headers=headers)
    try:
        response = urllib.request.urlopen(request, timeout=60)
    except urllib.error.HTTPError as error:
        if error.code == 416 and start:          # 이어 받을 것이 없다(서버 쪽 크기가 다름): 처음부터
            part.unlink()
            return download(url, dest, ui, size=size, sha256=sha256, git_oid=git_oid, label=label)
        raise InstallError(f"{label}을(를) 받지 못했습니다: HTTP {error.code} ({url})") from error
    except (urllib.error.URLError, OSError) as error:
        raise InstallError(f"{label}을(를) 받지 못했습니다(인터넷 연결 확인): {error}") from error
    with response:
        if start and response.status != 206:
            start = 0
        total = size or ((int(response.headers.get("Content-Length") or 0) + start) or None)
        done, last = start, 0.0
        with open(part, "ab" if start else "wb") as handle:
            while True:
                try:
                    block = response.read(1 << 20)
                except OSError as error:
                    raise InstallError(f"{label}을(를) 받다가 끊겼습니다. 다시 실행하면 이어 받습니다: {error}") from error
                if not block:
                    break
                handle.write(block)
                done += len(block)
                now = time.monotonic()
                if now - last >= 3:
                    last = now
                    share = f" {done * 100 // total}%" if total else ""
                    ui.say(f"    {label}: {short_bytes(done)}{' / ' + short_bytes(total) if total else ''}{share}")
    if size is not None and part.stat().st_size != size:
        got = part.stat().st_size
        if got > size:
            part.unlink()
        raise InstallError(f"{label}: 받은 크기가 목록과 다릅니다(목록 {size:,}, 받음 {got:,}). 다시 실행해 보세요.")
    if not file_matches(part, sha256=sha256, git_oid=git_oid):
        part.unlink()
        raise InstallError(f"{label}: 받은 파일의 해시가 목록과 다릅니다. 파일을 지웠습니다. 다시 실행해 보세요.")
    os.replace(part, dest)
    ui.ok(f"{label}: 받음, 해시 확인")
    return dest


def internet_available(url: str = "https://pypi.org/simple/", timeout: float = 8.0) -> bool:
    try:
        request = urllib.request.Request(url, method="HEAD", headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(request, timeout=timeout):
            return True
    except Exception:
        return False


def free_bytes(path: Path) -> int:
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    return shutil.disk_usage(probe).free


@dataclass
class PlanItem:
    """내려받기 계획 한 줄. download는 받는 크기(압축 파일), needed는 압축 파일과 푼 결과가 함께 있을 때의 공간."""
    key: str
    label: str
    download: int
    needed: int
    note: str = ""


def show_plan(ui: UI, items: Iterable[PlanItem], target: Path) -> tuple[int, int]:
    items = list(items)
    ui.say("  받을 항목                          받는 크기(압축 파일)        필요한 공간(압축 파일 + 압축 해제)")
    for item in items:
        ui.say(f"  - {item.label}")
        ui.say(f"      {fmt_bytes(item.download):<34} {fmt_bytes(item.needed)}")
        if item.note:
            ui.say(f"      ({item.note})")
    total_download = sum(i.download for i in items)
    total_needed = sum(i.needed for i in items)
    free = free_bytes(target)
    ui.say(f"  합계: 받는 크기 {fmt_bytes(total_download)}, 필요한 공간 {fmt_bytes(total_needed)}")
    ui.say(f"  설치 위치 {target} 의 남은 공간: {fmt_bytes(free)}")
    if free < total_needed:
        ui.warn("남은 공간이 필요한 공간보다 작습니다. 공간을 비우거나 다른 드라이브에 압축을 풀어 다시 실행하세요.")
    return total_download, total_needed


# ---------------------------------------------------------------- Python 환경

def venv_python(root: Path) -> Path:
    venv = root / ".venv"
    return venv / "Scripts" / "python.exe" if os.name == "nt" else venv / "bin" / "python"


def python_series(python: Path) -> tuple[int, int] | None:
    """그 Python의 (주, 부) 판. 실행하지 못하면 None."""
    try:
        result = run([python, "-c", "import sys; print(*sys.version_info[:2])"], capture=True, check=False, timeout=60)
    except InstallError:
        return None
    parts = (result.stdout or "").split()
    if result.returncode != 0 or len(parts) != 2 or not all(p.isdigit() for p in parts):
        return None
    return int(parts[0]), int(parts[1])


def install_series(root: Path) -> tuple[int, int]:
    """패키지를 설치할 Python의 판. .venv가 있으면 그 판(패키지는 .venv에 설치한다), 없으면 지금 실행 중인 Python의 판
    (그것으로 .venv를 만든다)."""
    target = venv_python(root)
    if not (target.exists() or target.is_symlink()):     # Linux의 .venv/bin/python은 링크라 원래 Python이 지워지면 끊어진다
        return sys.version_info[0], sys.version_info[1]
    series = python_series(target)
    if series is None:
        raise InstallError(f"{root / '.venv'}의 Python을 실행하지 못했습니다(만든 Python이 지워졌을 수 있음). "
                           ".venv 폴더를 지우고 다시 실행하세요.")
    return series


def package_lock(manifest: dict[str, Any], target: str, series: tuple[int, int]) -> dict[str, Any]:
    """대상(server-windows-amd64 등)과 Python 판에 맞는 잠금 파일 정보: lock(경로), count, download, unpacked, pyc_estimate."""
    key = f"{series[0]}.{series[1]}"
    locks = manifest["packages"][target]
    if key not in locks:
        raise InstallError(f".venv의 Python이 {key}입니다. 패키지 잠금 파일은 Python {PYTHON_RANGE}용만 있습니다. "
                           f".venv 폴더를 지우고 Python {PYTHON_RANGE}로 다시 실행하세요.")
    return locks[key]


def create_venv(root: Path, ui: UI) -> Path:
    target = venv_python(root)
    if target.exists() or target.is_symlink():          # 끊어진 링크면 덮어 만들지 않는다(install_series가 지우라고 안내)
        return target
    ui.say(f"  가상 환경을 만듭니다: {root / '.venv'} (Python {sys.version.split()[0]})")
    run([sys.executable, "-m", "venv", str(root / ".venv")])
    return target


_PACKAGE_CHECK = r"""
import json, sys
from importlib import metadata
try:
    from packaging.requirements import Requirement
except ImportError:
    try:
        from pip._vendor.packaging.requirements import Requirement
    except ImportError:
        Requirement = None
out = []
for line in json.loads(sys.argv[1]):
    name, spec, marker = line, None, None
    if Requirement is not None:
        req = Requirement(line)
        name, spec, marker = req.name, req.specifier, req.marker
    if marker is not None and not marker.evaluate():
        continue
    try:
        version = metadata.version(name)
    except metadata.PackageNotFoundError:
        out.append([line, None, False])
        continue
    ok = True if spec is None else spec.contains(version, prereleases=True)
    out.append([line, version, ok])
print(json.dumps(out))
"""


def check_packages(python: Path, requirements: Sequence[str]) -> list[tuple[str, str | None, bool]]:
    """python 환경에 requirements가 범위대로 있는지. (요구 줄, 설치된 판 또는 None, 만족 여부)."""
    try:
        result = run([python, "-c", _PACKAGE_CHECK, json.dumps(list(requirements))], capture=True, check=False, timeout=120)
    except InstallError:
        return [(line, None, False) for line in requirements]
    if result.returncode != 0:
        return [(line, None, False) for line in requirements]
    return [tuple(row) for row in json.loads(result.stdout.strip().splitlines()[-1])]


_TORCH_CHECK = r"""
import json
try:
    import torch
    info = {"version": torch.__version__, "cuda": bool(torch.cuda.is_available()), "cuda_build": torch.version.cuda}
    if info["cuda"]:
        info["device"] = torch.cuda.get_device_name(0)
except Exception as exc:
    info = {"error": f"{type(exc).__name__}: {exc}"}
print(json.dumps(info))
"""


def torch_info(python: Path) -> dict[str, Any]:
    try:
        result = run([python, "-c", _TORCH_CHECK], capture=True, check=False, timeout=300)
    except InstallError as error:
        return {"error": str(error)}
    try:
        return json.loads(result.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"error": (result.stderr or "").strip()[-300:] or "확인 실패"}


def pip_install_lock(python: Path, lock: Path, root: Path, ui: UI) -> None:
    """잠금 파일 그대로(주소·SHA-256) 설치한다. pip 설정 파일(Pi OS의 piwheels 등)은 끄고, 임시 파일은 설치 폴더의
    .prereq/tmp에 둔다(받는 크기만큼 같은 드라이브에 있어야 한다는 계산과 맞춤). 캐시는 남기지 않는다."""
    tmp = root / PREREQ_DIR / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    env = {"PIP_CONFIG_FILE": os.devnull, "PIP_DISABLE_PIP_VERSION_CHECK": "1",
           "TMPDIR": str(tmp), "TEMP": str(tmp), "TMP": str(tmp)}
    ui.say(f"  패키지를 설치합니다(잠금 파일 {lock.relative_to(root).as_posix()}). 수 분에서 수십 분 걸립니다.")
    run([python, "-m", "pip", "install", "--no-cache-dir", "--no-deps", "--require-hashes", "--only-binary=:all:",
         "-r", str(lock)], env=env)
    shutil.rmtree(tmp, ignore_errors=True)


def pip_check(python: Path) -> str | None:
    result = run([python, "-m", "pip", "check"], capture=True, check=False, env={"PIP_CONFIG_FILE": os.devnull})
    return None if result.returncode == 0 else (result.stdout or result.stderr).strip()


# ---------------------------------------------------------------- Hugging Face 파일

def hf_missing(folder: Path, files: Sequence[dict[str, Any]]) -> list[str]:
    """폴더에 목록의 파일이 같은 크기로 있는지(해시는 받을 때 확인한다). 빠진 파일 경로 목록."""
    return [f["path"] for f in files if not file_matches(folder / f["path"], size=f["size"])]


def hf_cache_roots() -> list[Path]:
    roots = []
    if os.environ.get("HF_HUB_CACHE"):
        roots.append(Path(os.environ["HF_HUB_CACHE"]))
    if os.environ.get("HF_HOME"):
        roots.append(Path(os.environ["HF_HOME"]) / "hub")
    if os.environ.get("XDG_CACHE_HOME"):
        roots.append(Path(os.environ["XDG_CACHE_HOME"]) / "huggingface" / "hub")
    roots.append(Path.home() / ".cache" / "huggingface" / "hub")
    return roots


def find_hf_cache(spec: dict[str, Any], *, any_revision: bool = False) -> Path | None:
    """Hugging Face 캐시에 같은 파일이 이미 있으면 그 폴더(있는 것에 연결). any_revision이면 판이 달라도 파일 이름만 맞으면 쓴다."""
    folder_name = "models--" + spec["repo"].replace("/", "--")
    for root in hf_cache_roots():
        snapshots = root / folder_name / "snapshots"
        if not snapshots.is_dir():
            continue
        candidates = [snapshots / spec["revision"]]
        if any_revision:
            candidates += sorted(p for p in snapshots.iterdir() if p.is_dir())
        for snap in candidates:
            if not snap.is_dir():
                continue
            if any_revision and snap.name != spec["revision"]:
                if all((snap / f["path"]).is_file() for f in spec["files"]):
                    return snap
            elif not hf_missing(snap, spec["files"]):
                return snap
    return None


def download_hf(spec: dict[str, Any], dest: Path, ui: UI) -> None:
    for item in spec["files"]:
        url = f"https://huggingface.co/{spec['repo']}/resolve/{spec['revision']}/{item['path']}"
        download(url, dest / item["path"], ui, size=item["size"], sha256=item.get("sha256"),
                 git_oid=None if item.get("sha256") else item.get("git_oid"), label=f"{spec['repo']}/{item['path']}")


def hf_size(spec: dict[str, Any], missing: Iterable[str] | None = None) -> int:
    wanted = None if missing is None else set(missing)
    return sum(f["size"] for f in spec["files"] if wanted is None or f["path"] in wanted)


# ---------------------------------------------------------------- 네트워크·포트

def _is_usable_ipv4(text: str) -> bool:
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return False
    return address.version == 4 and not (address.is_loopback or address.is_link_local or address.is_unspecified)


def local_addresses() -> list[str]:
    """이 PC의 IPv4 주소. 기본 경로 주소가 맨 앞(단말기에 먼저 알려 줄 주소). 루프백·링크 로컬은 뺀다."""
    found: list[str] = []
    for probe in ("10.255.255.255", "192.168.255.255", "172.31.255.255"):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.connect((probe, 9))            # UDP connect는 패킷을 보내지 않고 나갈 주소만 정한다
                found.append(sock.getsockname()[0])
        except OSError:
            pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            found.append(info[4][0])
    except OSError:
        pass
    if os.name != "nt" and shutil.which("ip"):
        try:
            result = run(["ip", "-4", "-o", "addr", "show"], capture=True, check=False, timeout=10)
            found += re.findall(r"\binet (\d+\.\d+\.\d+\.\d+)/", result.stdout or "")
        except InstallError:
            pass                                      # 위에서 찾은 주소만 쓴다
    unique: list[str] = []
    for address in found:
        if _is_usable_ipv4(address) and address not in unique:
            unique.append(address)
    return unique


_DNS_LABEL = r"[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?"


def valid_dns_name(name: str) -> bool:
    """인증서 SAN(DNSName)에 넣을 수 있는 ASCII 이름인지. 한글 등 ASCII가 아닌 이름은 cryptography가 거절한다."""
    return len(name) <= 253 and re.fullmatch(rf"{_DNS_LABEL}(?:\.{_DNS_LABEL})*", name) is not None


def host_names() -> list[str]:
    """인증서에 넣을 이 PC의 이름. ASCII가 아닌 컴퓨터 이름(예: 한글)은 넣지 않는다(단말기는 주소로 접속하면 된다)."""
    name = socket.gethostname().strip()
    if not name or name.lower() == "localhost" or not valid_dns_name(name):
        return []
    names = [name]
    if "." not in name:
        names.append(f"{name}.local")             # mDNS(Avahi·Bonjour)가 켜진 망에서 쓰는 이름
    return names


def port_free(port: int, host: str = "0.0.0.0") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        if os.name == "nt":
            sock.setsockopt(socket.SOL_SOCKET, getattr(socket, "SO_EXCLUSIVEADDRUSE", socket.SO_REUSEADDR), 1)
        try:
            sock.bind((host, port))
        except OSError:
            return False
    return True


def pick_port(preferred: int | None, start: int, end: int, *, free: Callable[[int], bool] = port_free) -> int:
    """preferred가 비어 있으면 그대로, 아니면 start~end에서 처음 빈 포트."""
    if preferred and free(preferred):
        return preferred
    for port in range(start, end + 1):
        if free(port):
            return port
    raise InstallError(f"{start}~{end} 사이에 빈 포트가 없습니다. 쓰지 않는 프로그램을 끄고 다시 실행하세요.")


# ---------------------------------------------------------------- 인증서 지문

def cert_der(pem_text: str) -> bytes:
    return ssl.PEM_cert_to_DER_cert(pem_text)


def fingerprint(der: bytes) -> str:
    """인증서(DER)의 SHA-256 지문, 대문자 16진 64자."""
    return hashlib.sha256(der).hexdigest().upper()


def short_code(fp: str) -> str:
    """서버 화면에 띄우고 단말기에서 입력하는 확인 코드: 지문 앞 16자를 4자씩 끊는다(예: 1A2B-3C4D-5E6F-7A8B)."""
    return "-".join(fp[i:i + 4] for i in range(0, 16, 4))


def colon_fingerprint(fp: str) -> str:
    return ":".join(fp[i:i + 2] for i in range(0, len(fp), 2))


def code_matches(typed: str, fp: str) -> bool:
    """입력한 코드가 지문 앞 16자(확인 코드) 또는 지문 전체와 같은지. 대소문자·'-'·':'·공백은 무시한다."""
    cleaned = re.sub(r"[^0-9A-Fa-f]", "", typed).upper()
    return cleaned in (fp[:16], fp) and len(cleaned) >= 16


# ---------------------------------------------------------------- 설정 파일(YAML) 쓰기

def _yaml_scalar(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_yaml_scalar(v) for v in value) + "]"
    return json.dumps(str(value), ensure_ascii=False)       # JSON 문자열은 YAML 큰따옴표 문자열로도 맞다


_YAML_WORDS = {"y", "n", "yes", "no", "on", "off", "true", "false", "null", "~"}   # YAML 1.1이 참·거짓·null로 읽는 말


def _yaml_key(key: str) -> str:
    plain = re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) and key.lower() not in _YAML_WORDS
    return key if plain else json.dumps(key, ensure_ascii=False)


def dump_yaml(data: dict[str, Any], indent: int = 0) -> str:
    lines = []
    for key, value in data.items():
        if isinstance(value, dict):
            lines.append(" " * indent + f"{_yaml_key(key)}:")
            lines.append(dump_yaml(value, indent + 2))
        else:
            lines.append(" " * indent + f"{_yaml_key(key)}: {_yaml_scalar(value)}")
    return "\n".join(lines)


def write_local_config(root: Path, data: dict[str, Any], header: str, ui: UI) -> Path:
    """config/config.local.yaml을 쓴다. 내용이 다른 기존 파일은 config.backup-<시각>.local.yaml로 남긴다
    (.gitignore의 *.local.yaml에 걸려 커밋되지 않는다)."""
    path = root / LOCAL_CONFIG
    text = header.rstrip() + "\n" + dump_yaml(data) + "\n"
    if path.is_file():
        old = path.read_text(encoding="utf-8", errors="replace")
        if old == text:
            ui.ok(f"{LOCAL_CONFIG.as_posix()}: 바뀐 것이 없습니다")
            return path
        backup = path.with_name(f"config.backup-{time.strftime('%Y%m%d-%H%M%S')}.local.yaml")
        shutil.copy2(path, backup)
        ui.say(f"  기존 설정을 {backup.name}으로 남겼습니다.")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    ui.ok(f"{LOCAL_CONFIG.as_posix()}를 썼습니다")
    return path


def rel_or_abs(path: Path, root: Path) -> str:
    """설정에 적을 경로: 프로그램 폴더 안이면 상대 경로(뒤에 /), 밖이면 절대 경로. 구분자는 '/'(Windows도 읽는다)."""
    try:
        return path.resolve().relative_to(root.resolve()).as_posix().rstrip("/") + "/"
    except ValueError:
        return path.resolve().as_posix()


# ---------------------------------------------------------------- 위험도 분류기

def train_classifier(python: Path, root: Path, embedding_path: Path, ui: UI) -> None:
    """위험도 분류기(C-34)를 저장소의 학습 질문셋으로 학습한다(36문항, 수십 초). 검증 결과는 var/install/에 둔다."""
    output = root / "models" / "risk_classifier" / "risk_classifier.joblib"
    if output.is_file():
        ui.ok("위험도 분류기: 이미 있습니다(models/risk_classifier/)")
        return
    report = root / "var" / "install" / "risk_classifier_validation.json"
    report.parent.mkdir(parents=True, exist_ok=True)
    ui.say("  위험도 분류기를 학습합니다(임베딩 모델 적재 포함 1분 안팎).")
    run([python, str(root / "dev" / "scripts" / "train_risk_classifier.py"),
         "--embedding-path", str(embedding_path),
         "--data", str(root / "dev" / "eval" / "classifier_train" / "questions.jsonl"),
         "--eval-data", str(root / "dev" / "eval" / "classifier_train" / "eval_questions.jsonl"),
         "--output", str(output), "--report", str(report)],
        cwd=root, env={**OFFLINE_ENV, "PYTHONPATH": str(root)})
    ui.ok("위험도 분류기: 학습해 models/risk_classifier/에 두었습니다")


# ---------------------------------------------------------------- 질문·메뉴 반복

def missing_menu(ui: UI, *, can_download: bool, download_hint: str) -> str:
    """빠진 것이 있을 때 멈추지 않고 고르게 한다. 설치를 마친 뒤 [R]을 누르면 처음부터 다시 확인해 이어 간다."""
    options = [("R", "다시 확인 (빠진 것을 설치한 뒤 누르면 그대로 이어서 진행)")]
    if can_download:
        options.append(("D", f"지금 내려받기 (인터넷 필요, 받기 전에 용량을 보여 주고 다시 묻습니다. {download_hint})"))
    options.append(("Q", "끝내기 (나중에 설치 파일을 다시 실행하면 이어서 합니다)"))
    return ui.choose("\n빠진 항목을 설치한 뒤 다시 확인하거나, 지금 내려받을 수 있습니다.", options, default="R")
