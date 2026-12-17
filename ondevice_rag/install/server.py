"""서버 설치·내려받기·시작·접속 정보 (Windows x64·Linux x86_64 공통).

설치 순서(install):
  1. 폴더 확인: 단말기로 쓰던 폴더면 멈춘다(같은 폴더에 두지 않는다).
  2. GPU 메모리 24GB(24×10⁹바이트) 미만이거나 GPU가 없으면 경고하고 계속할지 묻는다(큰 내려받기 전에 묻는다).
  3. 사전 설치 확인: Python 3.11~3.14, 패키지(CUDA판 torch 포함, 잠금 파일은 Python 판에 맞는 것), 임베딩, 토크나이저, Ollama, 서버 LLM 3개.
     있으면 그것에 연결하고, 빠졌으면 무엇을 어떻게 설치할지 보여 준 뒤 [R] 다시 확인 / [D] 내려받기 / [Q] 끝내기를 고르게 한다.
     torch가 CUDA를 못 쓰면(드라이버) 경고한다(임베딩만 CPU로 돈다).
  4. HTTPS 포트를 고르고(8443부터 빈 포트), 이 PC의 IP·이름을 모두 SAN에 넣은 인증서를 만든다.
  5. config/config.local.yaml을 쓰고 위험도 분류기를 학습한다.
  6. 방화벽에 포트를 연다(Windows: 관리자 권한 요청 창, Linux: ufw·firewalld가 켜져 있을 때 sudo).
  7. 접속 정보(주소·포트·확인 코드)를 화면에 띄우고 server-connection.txt에 남긴다.
"""
from __future__ import annotations

import base64
import ipaddress
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ondevice_rag.install.common import (
    DOWNLOADS_DIR, OFFLINE_ENV, PREREQ_DIR, PROJECT_ROOT, InstallError, PlanItem, UI, UserQuit, cert_der, check_packages, check_role,
    colon_fingerprint, create_venv, download, download_hf, find_hf_cache, fingerprint, fmt_bytes, hf_missing, hf_size,
    host_names, install_series, internet_available, load_manifest, local_addresses, mark_folder, missing_menu,
    package_lock, pick_port, pip_check, pip_install_lock, python_series, valid_dns_name,
    platform_key, port_free, read_requirements, read_state, rel_or_abs, run, short_code, show_plan, torch_info,
    train_classifier, venv_python, write_local_config, write_state,
)
from ondevice_rag.install.device import MIN_GLIBC, glibc_version   # 단말기와 같은 기준(manylinux_2_34)

ROLE = "server"
SUPPORTED = ("linux-x86_64", "windows-amd64")
OLLAMA_URL = "http://127.0.0.1:11434"
PORT_RANGE = (8443, 8499)
MIN_GPU_BYTES = 24 * 10**9   # 권장 24GB(안내서와 같이 GB = 10⁹바이트) = 22,888MiB. ECC를 켠 24GB 카드(A10 23,028MiB 등)도 넘는다
MIN_DRIVER = 580             # torch 2.15.0(CUDA 13.2)이 도는 최소 드라이버 계열(CUDA 13.x 소수 판 호환)
CONNECTION_FILE = "server-connection.txt"
FIREWALL_RULE = "OnDevice RAG Server TCP {port}"
CONFIG_HEADER = """# 서버 설치 파일(deploy/server/linux/install.sh, deploy/server/windows/install.cmd)이 만든 파일입니다.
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


def scripts_dir(plat: str) -> str:
    return "deploy\\server\\windows\\" if plat.startswith("windows") else "deploy/server/linux/"


def command_name(plat: str, name: str) -> str:
    return f"{scripts_dir(plat)}{name}.cmd" if plat.startswith("windows") else f"bash {scripts_dir(plat)}{name}.sh"


# ---------------------------------------------------------------- Ollama

def ollama_tags(base_url: str, timeout: float = 3.0) -> list[str] | None:
    """Ollama가 응답하면 설치된 모델 이름 목록, 응답이 없으면 None."""
    try:
        with urllib.request.urlopen(f"{base_url.rstrip('/')}/api/tags", timeout=timeout) as response:
            body = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError):
        return None
    return [m.get("name") for m in body.get("models", []) if isinstance(m, dict) and isinstance(m.get("name"), str)]


def bundled_ollama(root: Path) -> Path:
    folder = root / PREREQ_DIR / "ollama"
    return folder / "ollama.exe" if os.name == "nt" else folder / "bin" / "ollama"


def find_ollama_binary(root: Path) -> tuple[Path | None, bool]:
    """(실행 파일, 내려받기 스크립트가 설치 폴더에 받은 것인지). 이미 설치된 Ollama를 먼저 쓰지는 않는다:
    설치 폴더 안의 것이 있으면 그것, 없으면 PATH, Windows 기본 설치 위치 순."""
    bundled = bundled_ollama(root)
    if bundled.is_file():
        return bundled, True
    found = shutil.which("ollama")
    if found:
        return Path(found), False
    if os.name == "nt" and os.environ.get("LOCALAPPDATA"):
        default = Path(os.environ["LOCALAPPDATA"]) / "Programs" / "Ollama" / "ollama.exe"
        if default.is_file():
            return default, False
    return None, False


def systemd_ollama() -> bool:
    """Linux에서 Ollama가 systemd 서비스(공식 설치 스크립트)로 설치되어 있는지. 그 Ollama는 서비스 계정의 모델 폴더를 쓰므로
    설치 도우미가 현재 사용자로 대신 켜지 않는다(켜면 빈 모델 폴더의 Ollama가 뜬다)."""
    return (os.name != "nt" and bool(shutil.which("systemctl"))
            and run(["systemctl", "cat", "ollama.service"], capture=True, check=False, timeout=30).returncode == 0)


def ollama_pull(base_url: str, name: str, ui: UI) -> None:
    ui.say(f"  {name}을(를) 받습니다(Ollama 레지스트리).")
    request = urllib.request.Request(f"{base_url.rstrip('/')}/api/pull", data=json.dumps({"model": name, "stream": True}).encode(),
                                     headers={"Content-Type": "application/json"})
    last = 0.0
    try:
        with urllib.request.urlopen(request, timeout=600) as response:
            for raw in response:
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                event = json.loads(line)
                if event.get("error"):
                    raise InstallError(f"{name}을(를) 받지 못했습니다: {event['error']}")
                now = time.monotonic()
                if now - last >= 3 or event.get("status") == "success":
                    last = now
                    total, done = event.get("total"), event.get("completed")
                    share = f" {done * 100 // total}%" if total and done else ""
                    ui.say(f"    {name}: {event.get('status', '')}{share}")
    except (urllib.error.URLError, OSError) as error:
        raise InstallError(f"{name}을(를) 받다가 끊겼습니다. 다시 실행하면 이어 받습니다: {error}") from error


def nvidia_gpus() -> list[dict[str, Any]] | None:
    """nvidia-smi로 본 GPU 목록. nvidia-smi가 없으면 None."""
    exe = shutil.which("nvidia-smi")
    if not exe:
        return None
    try:
        result = run([exe, "--query-gpu=name,memory.total,driver_version", "--format=csv,noheader,nounits"],
                     capture=True, check=False, timeout=30)
    except InstallError:
        return None                                   # 응답하지 않는 nvidia-smi는 GPU를 못 찾은 것으로 본다(경고하고 묻는다)
    gpus = []
    for line in (result.stdout or "").splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) == 3:
            try:
                gpus.append({"name": parts[0], "memory_mib": int(float(parts[1])), "driver": parts[2]})
            except ValueError:
                continue
    return gpus


# ---------------------------------------------------------------- 서버

class Server:
    def __init__(self, root: Path, ui: UI, manifest: dict[str, Any] | None = None) -> None:
        self.root = root
        self.ui = ui
        self.manifest = manifest or load_manifest(root / "deploy" / "install-manifest.json")
        self.plat = platform_key()
        self.state = read_state(root)
        self.python: Path | None = None
        self.paths: dict[str, Path] = {}
        self.ollama_url = self.state.get("ollama_url") or OLLAMA_URL
        self.ollama_proc: subprocess.Popen | None = None
        self.ollama_binary: Path | None = None
        self.ollama_bundled = False
        self.ollama_log = None
        self.ollama_service_stopped = False
        self.tags: list[str] | None = None

    # ---------------- 공통
    def _require_supported(self) -> None:
        if self.plat not in SUPPORTED:
            raise InstallError(f"서버 설치 파일은 Windows x64와 Linux x86_64만 지원합니다(이 PC: {self.plat}).")
        version = glibc_version() if self.plat.startswith("linux") else None
        if version is not None and version < MIN_GLIBC:
            raise InstallError(f"glibc {version[0]}.{version[1]}: 패키지가 glibc {MIN_GLIBC[0]}.{MIN_GLIBC[1]} 이상을 요구합니다. "
                               "Ubuntu 22.04·Debian 12 이상을 쓰세요.")

    def package_lock(self) -> tuple[str, dict[str, Any]]:
        """패키지를 설치할 Python(.venv, 없으면 지금 Python)의 판과 그 판의 잠금 파일 정보."""
        series = install_series(self.root)
        return f"{series[0]}.{series[1]}", package_lock(self.manifest, f"server-{self.plat}", series)

    @property
    def model_names(self) -> list[str]:
        return [m["name"] for m in self.manifest["ollama_models"]]

    # ---------------- 확인
    def detect(self) -> list[Item]:
        items = [Item("python", "Python 3.11~3.14", True, f"{sys.version.split()[0]} ({sys.executable})")]
        items.append(self._detect_packages())
        items.append(self._detect_hf("embedding", "임베딩 모델(intfloat/multilingual-e5-small)"))
        items.append(self._detect_hf("tokenizer", "토크나이저(Qwen/Qwen2.5-1.5B-Instruct)"))
        ollama = self._detect_ollama()
        items.append(ollama)
        items.append(self._detect_models(ollama.ok))
        return items

    def _detect_packages(self) -> Item:
        label = "Python 패키지(torch CUDA 포함)"
        reqs = read_requirements(self.root / "deploy" / "server" / "requirements.txt")
        candidates = []
        if self.state.get("python"):
            candidates.append(Path(self.state["python"]))
        candidates += [venv_python(self.root), Path(sys.executable)]
        detail = None
        for candidate in dict.fromkeys(candidates):
            if not candidate.is_file():
                continue
            rows = check_packages(candidate, reqs)
            bad = [line if version is None else f"{line} (있음: {version})" for line, version, ok in rows if not ok]
            if not bad:
                torch = torch_info(candidate)
                if torch.get("cuda_build"):
                    self.python = candidate
                    return Item("packages", label, True, f"{candidate} (torch {torch['version']})")
                problem = torch.get("error") or f"torch {torch.get('version')}가 CPU판입니다(CUDA판이 필요)"
                detail = detail or f"{candidate}: {problem}"
                continue
            detail = detail or f"{candidate}에 없거나 판이 다름: {', '.join(bad[:4])}" + (" 외" if len(bad) > 4 else "")
        venv = venv_python(self.root)
        if (venv.exists() or venv.is_symlink()) and python_series(venv) is None:
            return Item("packages", label, False, f"{self.root / '.venv'}의 Python을 실행하지 못했습니다(만든 Python이 지워졌을 수 있음)",
                        ".venv 폴더를 지운 뒤 [D]로 다시 받거나 패키지를 다시 설치")
        detail = detail or "가상 환경이 없습니다"
        return Item("packages", label, False, detail,
                    f"{command_name(self.plat, 'download')}로 받거나, 안내서(deploy/server/INSTALL.md) 3-2절의 pip 명령으로 설치")

    def _detect_hf(self, kind: str, label: str) -> Item:
        spec = self.manifest["huggingface"][kind]
        local = self.root / "models" / kind
        missing = hf_missing(local, spec["files"])
        if not missing:
            self.paths[kind] = local
            return Item(kind, label, True, f"models/{kind}/")
        cached = find_hf_cache(spec, any_revision=(kind == "tokenizer"))
        if cached:
            self.paths[kind] = cached
            return Item(kind, label, True, f"Hugging Face 캐시에 있는 것을 씁니다: {cached}")
        return Item(kind, label, False, f"models/{kind}/에 {len(missing)}개 파일이 없음({', '.join(missing[:3])})",
                    f"{command_name(self.plat, 'download')}로 받거나, 안내서 3-3절대로 models/{kind}/에 둠")

    def _detect_ollama(self) -> Item:
        label = "Ollama"
        self.ollama_service_stopped = False
        self.tags = ollama_tags(self.ollama_url)
        if self.tags is not None:
            return Item("ollama", label, True, f"실행 중({self.ollama_url})")
        binary, bundled = find_ollama_binary(self.root)
        if binary is None:
            return Item("ollama", label, False, "설치되어 있지 않거나 꺼져 있음",
                        f"{command_name(self.plat, 'download')}로 받거나, 안내서 3-4절대로 Ollama {self.manifest['ollama']['version']}을 설치해 켬")
        if not bundled and systemd_ollama():
            self.ollama_service_stopped = True
            return Item("ollama", label, False, f"서비스로 설치되어 있지만 꺼져 있음({binary})",
                        "sudo systemctl start ollama 로 켠 뒤 [R] 다시 확인(내려받기로는 받지 않음)")
        if self.start_ollama(binary, bundled):
            return Item("ollama", label, True, f"꺼져 있어서 켰습니다({binary})")
        return Item("ollama", label, False, f"{binary}를 켰지만 응답하지 않음(로그: var/logs/ollama.log)",
                    "로그를 확인하고 Ollama를 직접 켠 뒤 [R] 다시 확인")

    def _detect_models(self, ollama_ok: bool) -> Item:
        label = f"서버 LLM {len(self.model_names)}개({', '.join(self.model_names)})"
        if not ollama_ok or self.tags is None:
            return Item("llm", label, False, "Ollama가 없어 확인하지 못함", "Ollama를 먼저 설치·실행")
        missing = [name for name in self.model_names if name not in self.tags]
        if not missing:
            return Item("llm", label, True, "모두 있음")
        return Item("llm", label, False, f"없음: {', '.join(missing)}",
                    f"{command_name(self.plat, 'download')}로 받거나, " + " / ".join(f"ollama pull {m}" for m in missing))

    def start_ollama(self, binary: Path, bundled: bool) -> bool:
        """ollama serve를 이 설치 도우미의 자식으로 띄운다. 설치 폴더에 받은 Ollama면 모델도 설치 폴더(models/ollama)에 둔다."""
        env = {**os.environ, "OLLAMA_HOST": self.ollama_url.split("://", 1)[-1], "OLLAMA_MAX_LOADED_MODELS": "3",
               "OLLAMA_NUM_PARALLEL": "1"}
        if bundled:
            env["OLLAMA_MODELS"] = str(self.root / "models" / "ollama")
            (self.root / "models" / "ollama").mkdir(parents=True, exist_ok=True)
        self.stop_ollama()                      # 앞서 켰지만 응답하지 않던 것이 있으면 먼저 끈다
        log_path = self.root / "var" / "logs" / "ollama.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        self.ui.say(f"  Ollama를 켭니다: {binary} serve (로그 {log_path.relative_to(self.root).as_posix()})")
        self.ollama_log = open(log_path, "ab")
        self.ollama_proc = subprocess.Popen([str(binary), "serve"], stdout=self.ollama_log, stderr=subprocess.STDOUT, env=env)
        self.ollama_binary, self.ollama_bundled = binary, bundled
        for _ in range(60):
            if self.ollama_proc.poll() is not None:
                return False
            tags = ollama_tags(self.ollama_url, timeout=1)
            if tags is not None:
                self.tags = tags
                return True
            time.sleep(1)
        return False

    def stop_ollama(self) -> None:
        if self.ollama_proc and self.ollama_proc.poll() is None:
            self.ollama_proc.terminate()
            try:
                self.ollama_proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.ollama_proc.kill()
        self.ollama_proc = None
        if self.ollama_log is not None:
            self.ollama_log.close()
            self.ollama_log = None

    def print_items(self, items: list[Item]) -> None:
        for item in items:
            (self.ui.ok if item.ok else self.ui.missing)(f"{item.label}: {item.detail}")

    def require_all(self) -> None:
        """빠진 것이 없을 때까지 확인한다. 빠졌으면 멈추지 않고 [R]/[D]/[Q]를 고르게 한다(12-07 결정)."""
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
                choice = missing_menu(self.ui, can_download=True, download_hint=f"{command_name(self.plat, 'download')}와 같음")
            if choice == "Q":
                raise UserQuit()
            if choice == "D":
                try:
                    self.download(only={i.key for i in missing}, items=items)
                except (InstallError, OSError, ValueError, subprocess.SubprocessError) as error:
                    self.ui.warn(f"내려받기를 마치지 못했습니다: {error}")

    # ---------------- 내려받기
    def plan(self, keys: list[str], items: dict[str, Item]) -> list[PlanItem]:
        plan = []
        for key in keys:
            if key == "packages":
                series, lock = self.package_lock()
                installed = lock["unpacked"] + lock["pyc_estimate"]
                plan.append(PlanItem(key, f"Python {series}용 패키지 {lock['count']}개(torch CUDA 포함)", lock["download"],
                                     lock["download"] + installed,
                                     f"설치 후 {fmt_bytes(installed)}, 이 중 .pyc {fmt_bytes(lock['pyc_estimate'])}는 추정"))
            elif key in ("embedding", "tokenizer"):
                spec = self.manifest["huggingface"][key]
                size = hf_size(spec, hf_missing(self.root / "models" / key, spec["files"]))
                plan.append(PlanItem(key, f"{items[key].label}", size, size, "압축 없이 그대로 씀"))
            elif key == "ollama":
                asset = self.manifest["ollama"]["assets"][self.plat]
                note = "설치 후 크기는 압축 파일의 2배로 가정(12-07)"
                if asset.get("unpacked_measured"):
                    note += f". 실제 압축 해제 크기는 {fmt_bytes(asset['unpacked_measured'])}"
                plan.append(PlanItem(key, f"Ollama {self.manifest['ollama']['version']}", asset["download"],
                                     asset["download"] + asset["unpacked_assumed"], note))
            elif key == "llm":
                wanted = [m for m in self.manifest["ollama_models"] if self.tags is None or m["name"] not in self.tags]
                size = sum(m["download"] for m in wanted)
                plan.append(PlanItem(key, f"서버 LLM {', '.join(m['name'] for m in wanted)}", size, size,
                                     "Ollama 모델 폴더에 그대로 저장"))
        return plan

    def download(self, only: set[str] | None = None, items: list[Item] | None = None) -> None:
        self._require_supported()
        self.ui.step("내려받기")
        items_by_key = {i.key: i for i in (items or self.detect())}
        keys = [k for k in ("packages", "embedding", "tokenizer", "ollama", "llm")
                if not items_by_key[k].ok and (only is None or k in only)]
        if self.ollama_service_stopped and {"ollama", "llm"} & set(keys):
            self.ui.warn("Ollama가 서비스로 설치되어 있지만 꺼져 있어 Ollama와 서버 LLM은 받지 않습니다. "
                         "'sudo systemctl start ollama'로 켠 뒤 [R]을 누르세요.")
            keys = [k for k in keys if k not in ("ollama", "llm")]
            if not keys:
                self.ui.say("  그 밖에 받을 것은 없습니다.")
                return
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
        show_plan(self.ui, self.plan(keys, items_by_key), self.root)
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
        """내려받기 명령(download.cmd·download.sh). 단말기 폴더가 아닌지 보고, 큰 내려받기 전에 GPU를 확인한다."""
        self._require_supported()
        check_role(self.root, ROLE)
        try:
            self.check_gpu()
            self.download()
        finally:
            self.stop_ollama()

    def _get_packages(self) -> None:
        python = create_venv(self.root, self.ui)
        _, lock = self.package_lock()
        pip_install_lock(python, self.root / lock["lock"], self.root, self.ui)
        problem = pip_check(python)
        if problem:
            self.ui.warn(f"pip check: {problem}")
        self.python = python

    def _get_embedding(self) -> None:
        download_hf(self.manifest["huggingface"]["embedding"], self.root / "models" / "embedding", self.ui)

    def _get_tokenizer(self) -> None:
        download_hf(self.manifest["huggingface"]["tokenizer"], self.root / "models" / "tokenizer", self.ui)

    def _get_ollama(self) -> None:
        asset = self.manifest["ollama"]["assets"][self.plat]
        archive = download(asset["url"], self.root / DOWNLOADS_DIR / asset["url"].rsplit("/", 1)[-1], self.ui,
                           size=asset["download"], sha256=asset["sha256"], label=f"Ollama {self.manifest['ollama']['version']}")
        dest = self.root / PREREQ_DIR / "ollama"
        shutil.rmtree(dest, ignore_errors=True)
        dest.mkdir(parents=True)
        self.ui.say(f"  압축을 풉니다: {dest}")
        if asset["format"] == "zip":
            with zipfile.ZipFile(archive) as bundle:
                bundle.extractall(dest)
        else:
            zstd = shutil.which("zstd")
            if not zstd:
                raise InstallError("Ollama 압축(.tar.zst)을 풀려면 zstd가 필요합니다. 'sudo apt install zstd'를 한 뒤 다시 하세요.")
            unpack = subprocess.Popen([zstd, "-dc", str(archive)], stdout=subprocess.PIPE)
            result = subprocess.run(["tar", "-xf", "-", "-C", str(dest)], stdin=unpack.stdout)
            unpack.stdout.close()
            if unpack.wait() != 0 or result.returncode != 0:
                raise InstallError("Ollama 압축을 풀지 못했습니다.")
        archive.unlink()
        self.ui.ok(f"Ollama: {dest}에 설치했습니다")
        if self.ollama_proc is None and not self.start_ollama(bundled_ollama(self.root), True):
            raise InstallError("받은 Ollama가 켜지지 않았습니다(로그: var/logs/ollama.log).")

    def _get_llm(self) -> None:
        if ollama_tags(self.ollama_url) is None:
            binary, bundled = find_ollama_binary(self.root)
            if binary is None or not self.start_ollama(binary, bundled):
                raise InstallError("Ollama가 실행 중이 아니라 모델을 받을 수 없습니다.")
        for name in [m["name"] for m in self.manifest["ollama_models"]]:
            if name not in (ollama_tags(self.ollama_url) or []):
                ollama_pull(self.ollama_url, name, self.ui)
        self.tags = ollama_tags(self.ollama_url)

    # ---------------- 설치
    def check_gpu(self) -> None:
        self.ui.step("GPU 확인")
        gpus = nvidia_gpus()
        if not gpus:
            self.ui.warn("NVIDIA GPU(nvidia-smi)를 찾지 못했습니다. 서버 LLM이 CPU로 돌아 답변이 매우 느립니다. "
                         "권장 사양은 GPU 메모리 24GB 이상입니다.")
            if not self.ui.yes_no("그래도 계속할까요?", default=False):
                raise UserQuit()
            return
        best = max(gpus, key=lambda g: g["memory_mib"])
        for gpu in gpus:
            self.ui.ok(f"{gpu['name']}, 메모리 {gpu['memory_mib']:,}MiB, 드라이버 {gpu['driver']}")
        if best["memory_mib"] * 2**20 < MIN_GPU_BYTES:
            self.ui.warn(f"GPU 메모리가 {best['memory_mib']:,}MiB({best['memory_mib'] * 2**20 / 1e9:.1f}GB)로 권장(24GB 이상)보다 "
                         "작습니다. 서버 LLM 3개(약 15GB)를 함께 올리지 못해 모델을 번갈아 올리며 느려지거나 메모리가 모자랄 수 있습니다.")
            if not self.ui.yes_no("그래도 계속할까요?", default=False):
                raise UserQuit()
        try:
            major = int(best["driver"].split(".")[0])
        except ValueError:
            major = MIN_DRIVER
        if major < MIN_DRIVER:
            self.ui.warn(f"NVIDIA 드라이버 {best['driver']}: torch(CUDA 13.2)는 {MIN_DRIVER} 이상이 필요해 임베딩 모델이 CPU로 돕니다. "
                         "Ollama(서버 LLM)는 자체 CUDA 12 라이브러리로 GPU를 씁니다. 드라이버를 올리면 임베딩도 GPU를 씁니다.")

    def check_torch(self) -> None:
        info = torch_info(self.python)
        if info.get("error"):
            raise InstallError(f"torch를 불러오지 못했습니다: {info['error']}")
        if info.get("cuda"):
            self.ui.ok(f"torch {info['version']}: CUDA 사용({info.get('device')})")
        elif not info.get("cuda_build"):
            self.ui.warn(f"torch {info['version']}는 CPU판이라 임베딩 모델이 CPU로 돕니다. GPU를 쓰려면 안내서 3-2절의 잠금 파일로 "
                         "CUDA판을 설치하세요.")
        else:
            self.ui.warn(f"torch {info['version']}(CUDA {info['cuda_build']}): GPU를 쓸 수 없어 임베딩 모델이 CPU로 돕니다(동작은 하지만 "
                         f"문서 등록·검색이 느림). NVIDIA GPU와 드라이버 {MIN_DRIVER} 이상이 필요합니다.")

    def choose_port(self) -> int:
        current = self.state.get("https_port")
        if current and not port_free(current):
            self.ui.warn(f"포트 {current}를 다른 프로그램(또는 켜져 있는 서버)이 쓰고 있습니다. 서버가 켜져 있으면 끄고 다시 실행하세요.")
            if not self.ui.yes_no("다른 빈 포트로 바꿀까요? (바꾸면 연결한 단말기를 다시 연결해야 합니다)", default=False):
                return current
            current = None
        port = pick_port(current or PORT_RANGE[0], *PORT_RANGE)
        self.ui.ok(f"HTTPS 포트: {port}")
        return port

    def _cert_names(self) -> dict[str, list[str]]:
        result = run([self.python, "-m", "ondevice_rag.install.certgen", "show", "--cert",
                      str(self.root / "certs" / "server" / "server.crt")], capture=True, cwd=self.root, check=False,
                     env={"PYTHONPATH": str(PROJECT_ROOT)})
        try:
            return json.loads(result.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return {"dns": [], "ip": []}

    def _valid_extra(self, values: list[str]) -> list[str]:
        """인증서에 더 넣을 주소 중 IP나 ASCII 이름만 남긴다(한글 이름은 SAN에 넣을 수 없음)."""
        valid = []
        for value in dict.fromkeys(values):
            if _looks_ip(value) or valid_dns_name(value):
                valid.append(value)
            else:
                self.ui.warn(f"'{value}'는 IP 주소도 영문 이름도 아니라 인증서에 넣지 않습니다.")
        return valid

    def ensure_cert(self, extra: list[str]) -> None:
        self.ui.step("서버 인증서")
        addresses = local_addresses()
        extra = self._valid_extra(extra + self.state.get("extra_addresses", []))
        cert, key = self.root / "certs" / "server" / "server.crt", self.root / "certs" / "server" / "server.key"
        if cert.is_file() and key.is_file():
            names = self._cert_names()
            present = set(names.get("ip", [])) | set(names.get("dns", []))
            absent = [a for a in addresses + extra if a not in present]
            if not absent:
                self.ui.ok(f"기존 인증서를 그대로 씁니다(주소 {', '.join(names.get('ip', []))})")
                return
            self.ui.warn(f"기존 인증서에 지금 주소 {', '.join(absent)}가 없습니다(주소가 바뀌었거나 추가됨). "
                         "새로 만들면 이미 연결한 단말기는 다시 연결해야 합니다.")
            if not self.ui.yes_no("인증서를 새로 만들까요?", default=True):
                return
        if not self.ui.assume_yes:
            typed = self.ui.ask("인증서에 더 넣을 주소가 있으면 쉼표로 적으세요(예: 가상머신 NAT에서 이 PC를 부르는 10.0.2.2). "
                                "없으면 Enter: ", "")
            extra = self._valid_extra(extra + [a.strip() for a in typed.split(",") if a.strip()])
        ips, dns = [], []
        for value in addresses + ["127.0.0.1"] + extra:
            (ips if _looks_ip(value) else dns).append(value)
        dns += host_names() + ["localhost"]
        ips, dns = list(dict.fromkeys(ips)), list(dict.fromkeys(dns))
        cmd = [self.python, "-m", "ondevice_rag.install.certgen", "make", "--dir", str(self.root / "certs" / "server")]
        for value in dns:
            cmd += ["--dns", value]
        for value in ips:
            cmd += ["--ip", value]
        run(cmd, cwd=self.root, env={"PYTHONPATH": str(PROJECT_ROOT)})
        self.state["extra_addresses"] = extra
        self.ui.ok(f"인증서를 만들었습니다: certs/server/ (IP {', '.join(ips)} / 이름 {', '.join(dns)})")

    def write_config(self, port: int) -> None:
        self.ui.step("설정 파일")
        data = {
            "paths": {"data_root": "var/"},
            "models": {"embedding_path": rel_or_abs(self.paths["embedding"], self.root),
                       "tokenizer_path": rel_or_abs(self.paths["tokenizer"], self.root),
                       "risk_classifier_path": "models/risk_classifier/"},
            "tls": {"server_cert_path": "certs/server/server.crt", "server_key_path": "certs/server/server.key"},
            "server": {"ollama_url": self.ollama_url, "ollama_timeout_s": 60, "num_ctx": 4096, "https_port": port},
            "answer_check": {"server": "ENSEMBLE"},   # 서버 LLM 3개로 답변 확인(config.yaml ensemble.models)
        }
        write_local_config(self.root, data, CONFIG_HEADER, self.ui)

    def open_firewall(self, port: int) -> None:
        self.ui.step("방화벽")
        if os.name == "nt":
            self._open_windows_firewall(port)
        else:
            self._open_linux_firewall(port)

    def _open_windows_firewall(self, port: int) -> None:
        name = FIREWALL_RULE.format(port=port)
        check = f"if (Get-NetFirewallRule -DisplayName '{name}' -ErrorAction SilentlyContinue) {{ exit 0 }} else {{ exit 1 }}"
        if run(["powershell", "-NoProfile", "-Command", check], check=False, capture=True).returncode == 0:
            self.ui.ok(f"Windows 방화벽 규칙이 이미 있습니다: {name}")
            return
        self.ui.say(f"  단말기가 접속하려면 Windows 방화벽에서 TCP {port}를 열어야 합니다(같은 네트워크의 기기만 허용).")
        self.ui.say("  계속하면 Windows의 관리자 권한 요청 창(사용자 계정 컨트롤)이 뜹니다. '예'를 누르세요.")
        if not self.ui.yes_no("방화벽 규칙을 추가할까요?", default=True):
            self.ui.warn("방화벽을 열지 않았습니다. 다른 PC·가상머신의 단말기가 접속하지 못할 수 있습니다.")
            return
        inner = (f"New-NetFirewallRule -DisplayName '{name}' -Direction Inbound -Protocol TCP -LocalPort {port} "
                 "-Action Allow -Profile Any -RemoteAddress LocalSubnet | Out-Null")
        encoded = base64.b64encode(inner.encode("utf-16-le")).decode()
        outer = (f"Start-Process -FilePath powershell -Verb RunAs -Wait -WindowStyle Hidden "
                 f"-ArgumentList '-NoProfile','-EncodedCommand','{encoded}'")
        run(["powershell", "-NoProfile", "-Command", outer], check=False, capture=True)
        if run(["powershell", "-NoProfile", "-Command", check], check=False, capture=True).returncode == 0:
            self.ui.ok(f"Windows 방화벽 규칙을 추가했습니다: {name}")
        else:
            self.ui.warn("규칙이 추가되지 않았습니다(권한 요청을 거절했거나 실패). 안내서 4-3절의 명령을 관리자 PowerShell에서 실행하세요.")

    def _open_linux_firewall(self, port: int) -> None:
        ufw_conf = Path("/etc/ufw/ufw.conf")
        ufw_on = ufw_conf.is_file() and "ENABLED=yes" in ufw_conf.read_text(errors="replace")
        firewalld_on = bool(shutil.which("systemctl")) and run(
            ["systemctl", "is-active", "--quiet", "firewalld"], check=False).returncode == 0
        if not ufw_on and not firewalld_on:
            self.ui.ok("켜진 방화벽(ufw·firewalld)이 없어 그대로 둡니다")
            return
        tool = "ufw" if ufw_on else "firewalld"
        self.ui.say(f"  {tool}가 켜져 있습니다. 단말기가 접속하려면 TCP {port}를 열어야 합니다(sudo 암호를 물을 수 있음).")
        if not self.ui.yes_no("포트를 열까요?", default=True):
            self.ui.warn("방화벽을 열지 않았습니다. 다른 기기의 단말기가 접속하지 못할 수 있습니다.")
            return
        commands = ([["sudo", "ufw", "allow", f"{port}/tcp"]] if ufw_on else
                    [["sudo", "firewall-cmd", "--permanent", f"--add-port={port}/tcp"], ["sudo", "firewall-cmd", "--reload"]])
        for command in commands:
            if run(command, check=False).returncode != 0:
                self.ui.warn(f"실패: {' '.join(command)}. 직접 실행하세요.")
                return
        self.ui.ok(f"{tool}에서 TCP {port}를 열었습니다")

    def install(self, extra_addresses: list[str]) -> int:
        self.ui.step("서버 설치")
        self.ui.say(f"  설치 폴더: {self.root}\n  운영체제: {self.plat}")
        self._require_supported()
        check_role(self.root, ROLE)
        try:
            self.check_gpu()
            self.require_all()
            mark_folder(self.root, ROLE)
            self.check_torch()
            port = self.choose_port()
            self.ensure_cert(extra_addresses)
            self.write_config(port)
            self.ui.step("위험도 분류기")
            train_classifier(self.python, self.root, self.paths["embedding"], self.ui)
            self.open_firewall(port)
            self.state.update({"role": ROLE, "python": str(self.python), "https_port": port, "ollama_url": self.ollama_url,
                               "ollama_binary": str(self.ollama_binary) if self.ollama_binary else None,
                               "ollama_bundled": self.ollama_bundled, "installed_at": time.strftime("%Y-%m-%d %H:%M:%S")})
            write_state(self.root, self.state)
            self.ui.step("설치 완료: 단말기에 입력할 접속 정보")
            self.ui.say(self.show_connection(quiet_header=True))
            start_now = self.ui.yes_no("지금 서버를 시작할까요?", default=True)
        finally:
            self.stop_ollama()
        if start_now:
            return self.start()
        self.ui.say(f"\n나중에 시작: {command_name(self.plat, 'start')}")
        return 0

    # ---------------- 접속 정보·시작
    def connection_info(self) -> dict[str, Any]:
        state = self.state or read_state(self.root)
        cert = self.root / "certs" / "server" / "server.crt"
        if state.get("role") != ROLE or not cert.is_file():
            raise InstallError(f"서버 설치가 끝나지 않았습니다. 먼저 {command_name(self.plat, 'install')}를 실행하세요.")
        fp = fingerprint(cert_der(cert.read_text(encoding="ascii")))
        if self.python is None:
            self.python = Path(state["python"])
        names = self._cert_names()
        in_cert = names.get("ip", []) + [n for n in names.get("dns", []) if n != "localhost"]
        current = local_addresses()
        usable = [a for a in current if a in in_cert] + [n for n in names.get("dns", []) if n != "localhost"]
        extra = [a for a in names.get("ip", []) if a not in current and a != "127.0.0.1"]
        return {"port": state["https_port"], "fingerprint": fp, "code": short_code(fp),
                "addresses": list(dict.fromkeys(usable + extra)), "not_in_cert": [a for a in current if a not in in_cert]}

    def show_connection(self, quiet_header: bool = False) -> str:
        info = self.connection_info()
        primary = info["addresses"][0] if info["addresses"] else "(주소 없음)"
        lines = [] if quiet_header else ["==== 서버 접속 정보 ===="]
        lines += [
            f"  주소: {primary}",
            f"  다른 주소: {', '.join(info['addresses'][1:]) or '없음'}  (단말기에서 닿는 주소 하나를 쓰면 됩니다)",
            f"  포트: {info['port']}",
            f"  확인 코드: {info['code']}",
            f"  인증서 지문(SHA-256): {colon_fingerprint(info['fingerprint'])}",
            f"  관리 화면: https://{primary}:{info['port']}/admin  (브라우저의 인증서 경고는 '고급 → 계속')",
            "",
            "  단말기 설치 파일이 주소와 포트를 물으면 위 값을 넣고, 확인 코드를 물으면 위 코드를 넣습니다.",
            f"  이 정보 다시 보기: {command_name(self.plat, 'show-connection')}  (파일: {CONNECTION_FILE})",
        ]
        if info["not_in_cert"]:
            lines.append(f"  [주의] 지금 주소 {', '.join(info['not_in_cert'])}가 인증서에 없습니다. 그 주소로 연결하려면 "
                         f"{command_name(self.plat, 'install')}를 다시 실행해 인증서를 새로 만드세요.")
        text = "\n".join(lines)
        (self.root / CONNECTION_FILE).write_text(text + "\n", encoding="utf-8")
        return text

    def start(self) -> int:
        state = read_state(self.root)
        if state.get("role") != ROLE or not state.get("python"):
            raise InstallError(f"서버 설치가 끝나지 않았습니다. 먼저 {command_name(self.plat, 'install')}를 실행하세요.")
        self.state, self.python = state, Path(state["python"])
        self.ollama_url = state.get("ollama_url") or OLLAMA_URL
        self.ui.step("서버 시작")
        if ollama_tags(self.ollama_url) is None:
            binary = Path(state["ollama_binary"]) if state.get("ollama_binary") else None
            if binary is None or not binary.is_file():
                binary, bundled = find_ollama_binary(self.root)
            else:
                bundled = bool(state.get("ollama_bundled"))
            if binary is not None and not bundled and systemd_ollama():
                raise InstallError("Ollama 서비스가 꺼져 있습니다. 'sudo systemctl start ollama'로 켠 뒤 다시 시작하세요.")
            if binary is None or not self.start_ollama(binary, bundled):
                raise InstallError("Ollama가 꺼져 있고 켜지 못했습니다. Ollama를 켠 뒤 다시 시작하세요(로그: var/logs/ollama.log).")
        try:
            self.ui.say(self.show_connection())
        except InstallError as error:
            self.ui.warn(str(error))
        self.ui.say("\n  서버를 켭니다(모델 적재·예열에 1~3분). 끝내려면 이 창에서 Ctrl+C를 누르세요.\n")
        env = {**os.environ, **OFFLINE_ENV, "PYTHONPATH": str(self.root)}
        process = subprocess.Popen([str(self.python), "-m", "ondevice_rag.server.run"], cwd=self.root, env=env)
        try:
            return process.wait()
        except KeyboardInterrupt:
            try:
                return process.wait(timeout=30)
            except (subprocess.TimeoutExpired, KeyboardInterrupt):
                process.kill()
                return 130
        finally:
            self.stop_ollama()


def _looks_ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        return False
