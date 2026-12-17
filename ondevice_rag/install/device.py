"""단말기 설치·내려받기·서버 연결·시작 (Raspberry Pi OS 64bit, 또는 PC 가상머신의 Linux).

설치 순서(install):
  1. 폴더 확인: 서버로 쓰던 폴더면 멈춘다(같은 폴더에 두지 않는다).
  2. 사전 설치 확인: Python 3.11~3.14, 패키지(llama-cpp-python 포함, 잠금 파일은 Python 판에 맞는 것), 단말기 sLLM(GGUF), 임베딩 모델.
     빠졌으면 [R] 다시 확인 / [D] 내려받기 / [Q] 끝내기를 고르게 한다.
  3. 위험도 분류기를 학습한다.
  4. 서버 연결: 서버 화면에 뜬 주소와 포트를 묻고(주소:포트로 한 번에 넣어도 됨), 서버 인증서를 받아
     서버 화면의 확인 코드와 같은지 사용자가 입력해 맞춘 뒤 고정한다(A-05). 인증서 파일을 따로 받았으면 그 파일을 쓴다.
  5. 화면 포트를 고르고(8080부터 빈 포트) config/config.local.yaml을 쓴다.
"""
from __future__ import annotations

import ipaddress
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ondevice_rag.install.common import (
    DOWNLOADS_DIR, OFFLINE_ENV, PREREQ_DIR, InstallError, PlanItem, UI, UserQuit, cert_der, check_packages, check_role,
    code_matches, colon_fingerprint, create_venv, download, download_hf, find_hf_cache, fingerprint, fmt_bytes,
    hf_missing, hf_size, install_series, internet_available, load_manifest, mark_folder, missing_menu, package_lock,
    pick_port, pip_check, pip_install_lock, python_series,
    platform_key, port_free, read_requirements, read_state, rel_or_abs, run, short_code, show_plan, train_classifier,
    venv_python, write_local_config, write_state,
)

ROLE = "device"
SUPPORTED = ("linux-aarch64", "linux-x86_64")
MIN_GLIBC = (2, 34)          # 잠금 파일 wheel 중 가장 높은 manylinux 꼬리표(manylinux_2_34)
UI_PORT_RANGE = (8080, 8099)
PINNED_CERT = Path("certs") / "pinned" / "server.crt"
CONFIG_HEADER = """# 단말기 설치 파일(deploy/device/install.sh)이 만든 파일입니다.
# 다시 설치하면 새로 쓰고, 내용이 다른 기존 파일은 config.backup-<시각>.local.yaml로 남깁니다.
# 기본값과 설명: config/config.local.example.yaml, deploy/README.md 3절.
"""


@dataclass
class Item:
    key: str
    label: str
    ok: bool
    detail: str = ""
    fix: str = ""


# ---------------------------------------------------------------- 주소·인증서

def parse_address(text: str) -> tuple[str, int | None]:
    """'192.168.0.10', '192.168.0.10:8443', 'https://이름:8443/admin', '[fe80::1]:8443', 'fe80::1' → (주소, 포트 또는 None)."""
    value = text.strip()
    value = re.sub(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", "", value)
    value = value.split("/", 1)[0].strip()
    if not value:
        raise ValueError("주소가 비어 있습니다")
    port: str | None = None
    if value.startswith("["):
        host, _, rest = value[1:].partition("]")
        if rest.startswith(":"):
            port = rest[1:]
        elif rest:
            raise ValueError(f"주소 형식이 이상합니다: {text}")
    elif value.count(":") == 1:
        host, port = value.split(":")
    else:
        host = value                                # IPv6(괄호 없음) 또는 포트 없는 주소
    host = host.strip()
    if not host or any(ch.isspace() for ch in host):
        raise ValueError(f"주소 형식이 이상합니다: {text}")
    if port is None or port == "":
        return host, None
    return host, parse_port(port)


def parse_port(text: str) -> int:
    try:
        port = int(text.strip())
    except ValueError:
        raise ValueError(f"포트는 숫자여야 합니다: {text}") from None
    if not 1 <= port <= 65535:
        raise ValueError(f"포트는 1~65535입니다: {text}")
    return port


def server_url(host: str, port: int) -> str:
    try:
        is_v6 = ipaddress.ip_address(host).version == 6
    except ValueError:
        is_v6 = False
    return f"https://[{host}]:{port}" if is_v6 else f"https://{host}:{port}"


def fetch_certificate(host: str, port: int, timeout: float = 10.0) -> str:
    """서버가 내보이는 인증서(PEM)를 검증 없이 받는다. 믿을지는 사용자가 확인 코드로 정한다."""
    try:
        return ssl.get_server_certificate((host, port), timeout=timeout)
    except (OSError, ssl.SSLError) as error:
        raise InstallError(f"{host}:{port}에 접속하지 못했습니다: {error}\n"
                           "서버가 켜져 있는지, 주소·포트가 서버 화면과 같은지, 서버 PC 방화벽이 열렸는지 확인하세요.") from error


def verify_pinned(host: str, port: int, pem: str, timeout: float = 10.0) -> None:
    """고정한 인증서 하나만 믿고(단말기 App의 _tls_verify와 같은 방식) 호스트 이름까지 확인해 접속해 본다."""
    with tempfile.TemporaryDirectory() as folder:
        cafile = Path(folder) / "pinned.crt"
        cafile.write_text(pem, encoding="ascii")
        context = ssl.create_default_context(cafile=str(cafile))
        try:
            with socket.create_connection((host, port), timeout=timeout) as sock:
                with context.wrap_socket(sock, server_hostname=host):
                    pass
        except ssl.SSLCertVerificationError as error:
            message = getattr(error, "verify_message", "") or str(error)
            if "mismatch" in message.lower():
                raise InstallError(f"입력한 주소 {host}가 서버 인증서에 없습니다. 서버 화면에 나온 주소 중 하나를 쓰거나, "
                                   "서버에서 설치 파일을 다시 실행해(인증서에 지금 주소를 넣음) 다시 연결하세요.") from error
            raise InstallError(f"고정한 인증서로 검증하지 못했습니다: {message}") from error
        except OSError as error:
            raise InstallError(f"{host}:{port}에 다시 접속하지 못했습니다: {error}") from error


def glibc_version() -> tuple[int, int] | None:
    try:
        text = os.confstr("CS_GNU_LIBC_VERSION") or ""
    except (AttributeError, ValueError, OSError):
        return None
    match = re.search(r"(\d+)\.(\d+)", text)
    return (int(match.group(1)), int(match.group(2))) if match else None


def board_model() -> str:
    try:
        return Path("/proc/device-tree/model").read_text(errors="replace").strip("\x00 \n")
    except OSError:
        return ""


def cpu_flags() -> set[str]:
    try:
        text = Path("/proc/cpuinfo").read_text(errors="replace")
    except OSError:
        return set()
    match = re.search(r"^flags\s*:\s*(.*)$", text, re.M)
    return set(match.group(1).split()) if match else set()


def llama_mode(plat: str) -> tuple[str, str]:
    """llama-cpp-python 설치 방법. Pi 5는 dotprod를 켠 소스 빌드(ISS-198·224 ①, 약 4배 빠름), AVX2가 없는 x86은
    소스 빌드(미리 빌드된 wheel은 AVX2를 쓴다), 나머지는 미리 빌드된 CPU wheel."""
    if "Raspberry Pi 5" in board_model():
        return "native", "Raspberry Pi 5: dotprod를 켠 소스 빌드(pi-setup.md 1절, Pi 5에서 약 24분)"
    if plat == "linux-x86_64" and "avx2" not in cpu_flags():
        return "native", "CPU에 AVX2가 보이지 않아 이 CPU에 맞춰 소스 빌드"
    return "wheel", "미리 빌드된 CPU wheel(abetlen)"


# ---------------------------------------------------------------- 단말기

class Device:
    def __init__(self, root: Path, ui: UI, manifest: dict[str, Any] | None = None) -> None:
        self.root = root
        self.ui = ui
        self.manifest = manifest or load_manifest(root / "deploy" / "install-manifest.json")
        self.plat = platform_key()
        self.state = read_state(root)
        self.python: Path | None = None
        self.paths: dict[str, Path] = {}

    def _require_supported(self) -> None:
        if self.plat not in SUPPORTED:
            raise InstallError(f"단말기 설치 파일은 Linux aarch64(Raspberry Pi OS 64bit)·x86_64용입니다(이 PC: {self.plat}).")
        version = glibc_version()
        if version is not None and version < MIN_GLIBC:
            raise InstallError(f"glibc {version[0]}.{version[1]}: 패키지가 glibc {MIN_GLIBC[0]}.{MIN_GLIBC[1]} 이상을 요구합니다. "
                               "Raspberry Pi OS Bookworm(64bit)이나 Debian 12·Ubuntu 22.04 이상을 쓰세요.")

    def package_lock(self) -> tuple[str, dict[str, Any]]:
        """패키지를 설치할 Python(.venv, 없으면 지금 Python)의 판과 그 판의 잠금 파일 정보."""
        series = install_series(self.root)
        return f"{series[0]}.{series[1]}", package_lock(self.manifest, f"device-{self.plat}", series)

    @property
    def gguf_spec(self) -> dict[str, Any]:
        return self.manifest["huggingface"]["device_llm"]

    # ---------------- 확인
    def detect(self) -> list[Item]:
        items = [Item("python", "Python 3.11~3.14", True, f"{sys.version.split()[0]} ({sys.executable})")]
        items.append(self._detect_packages())
        items.append(self._detect_gguf())
        items.append(self._detect_embedding())
        return items

    def _detect_packages(self) -> Item:
        label = "Python 패키지(llama-cpp-python 포함)"
        reqs = read_requirements(self.root / "deploy" / "device" / "requirements.txt")
        candidates = ([Path(self.state["python"])] if self.state.get("python") else []) + [venv_python(self.root), Path(sys.executable)]
        report = None
        for candidate in dict.fromkeys(candidates):
            if not candidate.is_file():
                continue
            rows = check_packages(candidate, reqs)
            if all(ok for _, _, ok in rows):
                try:
                    probe = run([candidate, "-c", "import llama_cpp; print(llama_cpp.llama_print_system_info().decode())"],
                                capture=True, check=False, timeout=120)
                except InstallError as error:
                    return Item("packages", label, False, f"llama_cpp 확인이 끝나지 않음: {error}",
                                "내려받기로 이 CPU에 맞는 llama-cpp-python을 다시 설치")
                if probe.returncode != 0:
                    return Item("packages", label, False, f"llama_cpp를 불러오지 못함: {(probe.stderr or '').strip()[-200:]}",
                                "내려받기로 이 CPU에 맞는 llama-cpp-python을 다시 설치")
                self.python = candidate
                dotprod = " (DOTPROD = 1)" if "DOTPROD = 1" in (probe.stdout or "") else ""
                return Item("packages", label, True, f"{candidate}{dotprod}")
            if report is None:
                report = (candidate, [line if v is None else f"{line} (있음: {v})" for line, v, ok in rows if not ok])
        venv = venv_python(self.root)
        if (venv.exists() or venv.is_symlink()) and python_series(venv) is None:
            return Item("packages", label, False, f"{self.root / '.venv'}의 Python을 실행하지 못했습니다(만든 Python이 지워졌을 수 있음)",
                        ".venv 폴더를 지운 뒤 [D]로 다시 받거나 패키지를 다시 설치")
        detail = "가상 환경이 없습니다" if report is None else f"{report[0]}에 없거나 판이 다름: {', '.join(report[1][:4])}"
        return Item("packages", label, False, detail,
                    "bash deploy/device/download.sh로 받거나, 안내서(deploy/device/INSTALL.md) 3-2절대로 설치")

    def _detect_gguf(self) -> Item:
        spec = self.gguf_spec
        label = "단말기 sLLM(Qwen2.5-1.5B-Instruct Q4_K_M GGUF)"
        folder = self.root / "models" / "llm"
        others = [p.name for p in folder.glob("*.gguf") if p.name != spec["files"][0]["path"]] if folder.is_dir() else []
        if others:
            return Item("device_llm", label, False, f"models/llm/에 다른 .gguf가 있음: {', '.join(others)}",
                        "models/llm/에는 .gguf 파일 하나만 둡니다. 다른 파일을 옮긴 뒤 [R]")
        if not hf_missing(folder, spec["files"]):
            return Item("device_llm", label, True, "models/llm/")
        return Item("device_llm", label, False, "models/llm/에 없음",
                    "bash deploy/device/download.sh로 받거나, 안내서 3-3절대로 models/llm/에 둠")

    def _detect_embedding(self) -> Item:
        spec = self.manifest["huggingface"]["embedding"]
        label = "임베딩 모델(intfloat/multilingual-e5-small)"
        local = self.root / "models" / "embedding"
        missing = hf_missing(local, spec["files"])
        if not missing:
            self.paths["embedding"] = local
            return Item("embedding", label, True, "models/embedding/")
        cached = find_hf_cache(spec)
        if cached:
            self.paths["embedding"] = cached
            return Item("embedding", label, True, f"Hugging Face 캐시에 있는 것을 씁니다: {cached}")
        return Item("embedding", label, False, f"models/embedding/에 {len(missing)}개 파일이 없음",
                    "bash deploy/device/download.sh로 받거나, 안내서 3-3절대로 models/embedding/에 둠")

    def print_items(self, items: list[Item]) -> None:
        for item in items:
            (self.ui.ok if item.ok else self.ui.missing)(f"{item.label}: {item.detail}")

    def require_all(self) -> None:
        tried_download = False
        while True:
            self.ui.step("사전 설치 확인")
            items = self.detect()
            self.print_items(items)
            missing = [i for i in items if not i.ok]
            if not missing:
                return
            self.ui.say("\n빠진 항목과 설치 방법:")
            for item in missing:
                self.ui.say(f"  - {item.label}: {item.fix}")
            if self.ui.assume_yes:
                if tried_download:
                    raise InstallError("내려받은 뒤에도 빠진 항목이 있습니다. 위 안내를 보고 직접 설치하세요.")
                choice, tried_download = "D", True
            else:
                choice = missing_menu(self.ui, can_download=True, download_hint="bash deploy/device/download.sh와 같음")
            if choice == "Q":
                raise UserQuit()
            if choice == "D":
                try:
                    self.download(only={i.key for i in missing}, items=items)
                except (InstallError, OSError, ValueError, subprocess.SubprocessError) as error:
                    self.ui.warn(f"내려받기를 마치지 못했습니다: {error}")

    # ---------------- 내려받기
    def plan(self, keys: list[str]) -> list[PlanItem]:
        plan = []
        for key in keys:
            if key == "packages":
                series, lock = self.package_lock()
                installed = lock["unpacked"] + lock["pyc_estimate"]
                plan.append(PlanItem(key, f"Python {series}용 패키지 {lock['count']}개(torch CPU 포함)", lock["download"],
                                     lock["download"] + installed,
                                     f"설치 후 {fmt_bytes(installed)}, 이 중 .pyc {fmt_bytes(lock['pyc_estimate'])}는 추정"))
                mode, why = llama_mode(self.plat)
                llama = self.manifest["llama_cpp_python"]
                if mode == "native":
                    sdist = llama["sdist"]
                    plan.append(PlanItem("llama", "llama-cpp-python 0.3.36 소스(이 CPU에 맞춰 빌드)", sdist["download"],
                                         sdist["download"] + sdist["unpacked"] + sdist["build_temp_estimate"] + sdist["installed_estimate"],
                                         f"{why}. 빌드 임시 공간 {fmt_bytes(sdist['build_temp_estimate'])}와 설치 후 크기는 추정. "
                                         "빌드 도구(cmake 등)를 PyPI에서 더 받음"))
                else:
                    wheel = llama[f"wheel-{self.plat}"]
                    plan.append(PlanItem("llama", "llama-cpp-python 0.3.36", wheel["download"], wheel["download"] + wheel["unpacked"], why))
            elif key == "device_llm":
                size = hf_size(self.gguf_spec)
                plan.append(PlanItem(key, "단말기 sLLM GGUF", size, size, "압축 없이 그대로 씀"))
            elif key == "embedding":
                spec = self.manifest["huggingface"]["embedding"]
                size = hf_size(spec, hf_missing(self.root / "models" / "embedding", spec["files"]))
                plan.append(PlanItem(key, "임베딩 모델(multilingual-e5-small)", size, size, "압축 없이 그대로 씀"))
        return plan

    def download(self, only: set[str] | None = None, items: list[Item] | None = None) -> None:
        self._require_supported()
        self.ui.step("내려받기")
        by_key = {i.key: i for i in (items or self.detect())}
        keys = [k for k in ("packages", "device_llm", "embedding") if not by_key[k].ok and (only is None or k in only)]
        if not keys:
            self.ui.ok("받을 것이 없습니다. 모두 설치되어 있습니다.")
            return
        skipped = None
        if "packages" in keys:
            try:
                self.package_lock()
            except InstallError as error:                 # .venv가 잘못되어도 나머지(모델 등)는 받는다
                skipped = error
                keys = [k for k in keys if k != "packages"]
                if not keys:
                    raise InstallError(f"Python 패키지는 받지 않습니다: {error}") from error
                self.ui.warn(f"Python 패키지는 받지 않습니다: {error}")
        show_plan(self.ui, self.plan(keys), self.root)
        if not internet_available():
            raise InstallError("인터넷에 연결되어 있지 않습니다. 인터넷이 되는 곳에서 받거나, 안내서대로 직접 설치하세요.")
        if not self.ui.yes_no("위 항목을 내려받을까요?", default=False):
            self.ui.say("  받지 않았습니다.")
            return
        mark_folder(self.root, ROLE)
        for key in keys:
            getattr(self, f"_get_{key}")()
        if skipped is not None:                           # 내려받기 명령이 성공(0)으로 끝나지 않게 한다
            raise InstallError(f"나머지는 받았지만 Python 패키지는 받지 못했습니다: {skipped}")
        self.ui.ok("내려받기를 마쳤습니다.")

    def download_only(self) -> None:
        """내려받기 명령(download.sh). 서버 폴더가 아닌지 본 뒤 받는다."""
        self._require_supported()
        check_role(self.root, ROLE)
        self.download()

    def _get_packages(self) -> None:
        python = create_venv(self.root, self.ui)
        _, lock = self.package_lock()
        pip_install_lock(python, self.root / lock["lock"], self.root, self.ui)
        self._install_llama(python)
        problem = pip_check(python)
        if problem:
            self.ui.warn(f"pip check: {problem}")
        self.python = python

    def _install_llama(self, python: Path) -> None:
        mode, why = llama_mode(self.plat)
        llama = self.manifest["llama_cpp_python"]
        tmp = self.root / PREREQ_DIR / "tmp"
        tmp.mkdir(parents=True, exist_ok=True)
        env = {"PIP_CONFIG_FILE": os.devnull, "PIP_DISABLE_PIP_VERSION_CHECK": "1", "TMPDIR": str(tmp)}
        if mode == "native":
            if not (shutil.which("gcc") and shutil.which("g++")):
                raise InstallError("llama-cpp-python을 빌드하려면 C/C++ 컴파일러가 필요합니다. "
                                   "'sudo apt install -y build-essential cmake'를 한 뒤 다시 하세요.")
            sdist = llama["sdist"]
            archive = download(sdist["url"], self.root / DOWNLOADS_DIR / sdist["url"].rsplit("/", 1)[-1], self.ui,
                               size=sdist["download"], sha256=sdist["sha256"], label="llama-cpp-python 0.3.36 소스")
            self.ui.say(f"  llama-cpp-python을 빌드합니다({why}). 끝날 때까지 기다려 주세요.")
            env.update({"CMAKE_ARGS": "-DGGML_NATIVE=ON", "CMAKE_BUILD_PARALLEL_LEVEL": str(os.cpu_count() or 4)})
            run([python, "-m", "pip", "install", "--no-cache-dir", "--no-deps", str(archive)], env=env)
        else:
            wheel = llama[f"wheel-{self.plat}"]
            archive = download(wheel["url"], self.root / DOWNLOADS_DIR / wheel["url"].rsplit("/", 1)[-1], self.ui,
                               size=wheel["download"], sha256=wheel["sha256"], label="llama-cpp-python 0.3.36")
            run([python, "-m", "pip", "install", "--no-cache-dir", "--no-deps", str(archive)], env=env)
        archive.unlink(missing_ok=True)
        shutil.rmtree(tmp, ignore_errors=True)

    def _get_device_llm(self) -> None:
        download_hf(self.gguf_spec, self.root / "models" / "llm", self.ui)

    def _get_embedding(self) -> None:
        download_hf(self.manifest["huggingface"]["embedding"], self.root / "models" / "embedding", self.ui)

    # ---------------- 서버 연결
    def ask_address(self, preset: str | None) -> tuple[str, int]:
        text = preset
        while True:
            if not text:
                text = self.ui.ask("서버 주소(서버 화면의 '주소'. 주소:포트로 한 번에 넣어도 됩니다): ")
            try:
                host, port = parse_address(text)
            except ValueError as error:
                self.ui.warn(str(error))
                text = None
                continue
            while port is None:
                try:
                    port = parse_port(self.ui.ask("서버 포트(서버 화면의 '포트'): "))
                except ValueError as error:
                    self.ui.warn(str(error))
            return host, port

    def pair(self, server: str | None, cert_file: Path | None) -> str:
        self.ui.step("서버 연결(인증서 고정)")
        pinned = self.root / PINNED_CERT
        current = self.state.get("server_url")
        if current and pinned.is_file() and not server and not cert_file:
            fp = fingerprint(cert_der(pinned.read_text(encoding="ascii")))
            self.ui.say(f"  이미 {current}에 연결되어 있습니다(확인 코드 {short_code(fp)}).")
            if self.ui.yes_no("그대로 쓸까요?", default=True):
                return current
        while True:
            host, port = self.ask_address(server)
            server = None
            try:
                if cert_file:
                    pem = self._pem_from_file(cert_file, host, port)
                else:
                    pem = self._pem_from_server(host, port)
                if not cert_file or self._reachable(host, port):
                    verify_pinned(host, port, pem)
            except InstallError as error:
                self.ui.warn(str(error))
                if self.ui.assume_yes or not self.ui.yes_no("주소를 다시 입력할까요?", default=True):
                    raise UserQuit() from None
                continue
            pinned.parent.mkdir(parents=True, exist_ok=True)
            pinned.write_text(pem if pem.endswith("\n") else pem + "\n", encoding="ascii")
            if os.name != "nt":
                os.chmod(pinned, 0o644)
            url = server_url(host, port)
            self.ui.ok(f"서버 인증서를 고정했습니다: {PINNED_CERT.as_posix()} → {url}")
            return url

    def _pem_from_server(self, host: str, port: int) -> str:
        pem = fetch_certificate(host, port)
        fp = fingerprint(cert_der(pem))
        self.ui.say(f"  {host}:{port}의 인증서를 받았습니다.")
        for attempt in range(3):
            typed = self.ui.ask("서버 화면에 나온 확인 코드(예: 1A2B-3C4D-5E6F-7A8B)를 입력하세요: ")
            if code_matches(typed, fp):
                self.ui.ok(f"확인 코드가 맞습니다({short_code(fp)})")
                return pem
            self.ui.warn("확인 코드가 다릅니다." + (" 다시 입력하세요." if attempt < 2 else ""))
        raise InstallError("확인 코드가 세 번 달랐습니다. 다른 서버이거나 주소를 잘못 넣었을 수 있습니다. "
                           f"이 주소가 보여 준 인증서의 지문: {colon_fingerprint(fp)}")

    def _pem_from_file(self, cert_file: Path, host: str, port: int) -> str:
        try:
            pem = cert_file.read_text(encoding="ascii")
            fp = fingerprint(cert_der(pem))
        except (OSError, ValueError, UnicodeDecodeError) as error:
            raise InstallError(f"인증서 파일을 읽지 못했습니다(PEM 형식이어야 함): {cert_file}: {error}") from error
        self.ui.say(f"  인증서 파일 {cert_file}을 씁니다(확인 코드 {short_code(fp)}). 서버 화면의 확인 코드와 같은지 보세요.")
        if self._reachable(host, port):
            served = fingerprint(cert_der(fetch_certificate(host, port)))
            if served != fp:
                raise InstallError(f"{host}:{port}의 서버가 내보이는 인증서가 파일과 다릅니다(서버 쪽 코드 {short_code(served)}).")
        else:
            self.ui.warn(f"{host}:{port}에 지금 접속할 수 없어 서버와 비교하지 못했습니다. 서버를 켠 뒤 연결을 확인하세요.")
        return pem

    @staticmethod
    def _reachable(host: str, port: int) -> bool:
        try:
            with socket.create_connection((host, port), timeout=5):
                return True
        except OSError:
            return False

    # ---------------- 설치·시작
    def install(self, server: str | None, cert_file: Path | None) -> int:
        self.ui.step("단말기 설치")
        model = board_model()
        self.ui.say(f"  설치 폴더: {self.root}\n  운영체제: {self.plat}{' / ' + model if model else ''}")
        self._require_supported()
        check_role(self.root, ROLE)
        self.require_all()
        mark_folder(self.root, ROLE)
        self.ui.step("위험도 분류기")
        train_classifier(self.python, self.root, self.paths["embedding"], self.ui)
        url = self.pair(server, cert_file)
        ui_port = pick_port(self.state.get("ui_port") or UI_PORT_RANGE[0], *UI_PORT_RANGE,
                            free=lambda p: p == self.state.get("ui_port") or port_free(p, "127.0.0.1"))
        self.ui.ok(f"화면 포트: {ui_port}")
        self.ui.step("설정 파일")
        data = {
            "paths": {"data_root": "var/"},
            "models": {"device_llm_path": "models/llm/", "embedding_path": rel_or_abs(self.paths["embedding"], self.root),
                       "risk_classifier_path": "models/risk_classifier/"},
            "tls": {"pinned_cert_path": PINNED_CERT.as_posix()},
            "device": {"server_url": url, "ui_port": ui_port},
        }
        write_local_config(self.root, data, CONFIG_HEADER, self.ui)
        self.state.update({"role": ROLE, "python": str(self.python), "server_url": url, "ui_port": ui_port,
                           "installed_at": time.strftime("%Y-%m-%d %H:%M:%S")})
        write_state(self.root, self.state)
        self.ui.step("설치 완료")
        admin = url + "/admin"
        self.ui.say(f"  단말기를 처음 켜면 '승인 대기 중' 화면이 나옵니다. 서버 관리 화면({admin})의 단말기 목록에서 승인하세요.")
        self.ui.say(f"  화면 주소: http://127.0.0.1:{ui_port}/ (이 단말기의 브라우저)")
        self.ui.say("  다시 시작: bash deploy/device/start.sh   Pi 5 서비스·키오스크 등록: deploy/device/pi-setup.md 1-1·3절")
        if self.ui.yes_no("지금 단말기 App을 시작할까요?", default=True):
            return self.start()
        return 0

    def start(self) -> int:
        state = read_state(self.root)
        if state.get("role") != ROLE or not state.get("python"):
            raise InstallError("단말기 설치가 끝나지 않았습니다. 먼저 bash deploy/device/install.sh를 실행하세요.")
        self.ui.step("단말기 App 시작")
        self.ui.say(f"  화면: http://127.0.0.1:{state.get('ui_port')}/ (모델 적재에 수십 초). 끝내려면 Ctrl+C.")
        env = {**os.environ, **OFFLINE_ENV}
        process = subprocess.Popen([state["python"], "-m", "ondevice_rag.device.main"], cwd=self.root, env=env)
        try:
            return process.wait()
        except KeyboardInterrupt:
            try:
                return process.wait(timeout=30)
            except (subprocess.TimeoutExpired, KeyboardInterrupt):
                process.kill()
                return 130
