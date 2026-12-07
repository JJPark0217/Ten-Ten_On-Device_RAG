"""설치 흐름 시험: 빠진 항목이 있을 때 멈추지 않고 [R]/[D]/[Q]로 이어 가는지, 내려받기 계획의 크기, GPU 경고.

확인(detect)과 내려받기는 가짜로 바꿔 끼운다. 실제 패키지·모델·Ollama는 쓰지 않는다.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from ondevice_rag.install import server as server_mod
from ondevice_rag.install.common import UI, InstallError, UserQuit, load_manifest
from ondevice_rag.install.common import role_conflict as common_role_conflict
from ondevice_rag.install.device import Device, llama_mode
from ondevice_rag.install.server import Item, Server

MANIFEST = load_manifest()


def scripted(*answers: str) -> tuple[UI, list[str]]:
    out: list[str] = []
    queue = list(answers)
    return UI(input_fn=lambda prompt: (out.append(prompt), queue.pop(0))[1], output=out.append), out


def fake_detect(sequence):
    calls = iter(sequence)

    def detect():
        missing = next(calls)
        return [Item(k, k, k not in missing, "", f"{k} 설치 방법") for k in ("python", "packages", "embedding", "ollama")]
    return detect


def test_빠진_항목을_설치하고_다시확인을_누르면_이어서_진행한다(tmp_path):
    ui, out = scripted("R")
    server = Server(tmp_path, ui, manifest=MANIFEST)
    server.detect = fake_detect([{"ollama"}, set()])
    server.require_all()
    text = "\n".join(out)
    assert "ollama 설치 방법" in text and "[R] 다시 확인" in text


def test_내려받기를_고르면_빠진_것만_받는다(tmp_path):
    ui, _ = scripted("D")
    server = Server(tmp_path, ui, manifest=MANIFEST)
    server.detect = fake_detect([{"packages", "ollama"}, set()])
    asked = []
    server.download = lambda only, items: asked.append(only)
    server.require_all()
    assert asked == [{"packages", "ollama"}]


def test_내려받기가_실패해도_멈추지_않고_다시_고르게_한다(tmp_path):
    ui, out = scripted("D", "Q")
    server = Server(tmp_path, ui, manifest=MANIFEST)
    server.detect = fake_detect([{"packages"}, {"packages"}])

    def fail(only, items):
        raise InstallError("인터넷에 연결되어 있지 않습니다")
    server.download = fail
    with pytest.raises(UserQuit):
        server.require_all()
    assert any("인터넷에 연결되어 있지 않습니다" in line for line in out)


def test_무인_실행은_한_번_내려받고_그래도_빠지면_멈춘다(tmp_path):
    server = Server(tmp_path, UI(assume_yes=True, output=lambda _: None), manifest=MANIFEST)
    server.detect = fake_detect([{"packages"}, {"packages"}])
    server.download = lambda only, items: None
    with pytest.raises(InstallError, match="내려받은 뒤에도"):
        server.require_all()


@pytest.mark.parametrize("plat", ["linux-x86_64", "windows-amd64"])
def test_서버_내려받기_계획의_크기는_목록에서_온다(tmp_path, plat):
    server = Server(tmp_path, UI(output=lambda _: None), manifest=MANIFEST)
    server.plat = plat
    items = {k: Item(k, k, False) for k in ("packages", "embedding", "tokenizer", "ollama", "llm")}
    plan = {p.key: p for p in server.plan(list(items), items)}
    lock = MANIFEST["packages"][f"server-{plat}"][f"{sys.version_info[0]}.{sys.version_info[1]}"]   # .venv가 없으면 지금 Python의 판
    assert plan["packages"].download == lock["download"]
    assert plan["packages"].needed == lock["download"] + lock["unpacked"] + lock["pyc_estimate"]
    ollama = MANIFEST["ollama"]["assets"][plat]
    assert plan["ollama"].needed == ollama["download"] * 3            # 압축 파일 + 그 2배(가정)
    assert plan["llm"].download == sum(m["download"] for m in MANIFEST["ollama_models"])
    assert plan["embedding"].download == sum(f["size"] for f in MANIFEST["huggingface"]["embedding"]["files"])


def test_단말기_내려받기_계획에는_llama_설치_방법이_따른다(tmp_path, monkeypatch):
    device = Device(tmp_path, UI(output=lambda _: None), manifest=MANIFEST)
    device.plat = "linux-aarch64"
    monkeypatch.setattr("ondevice_rag.install.device.board_model", lambda: "Raspberry Pi 5 Model B Rev 1.0")
    plan = {p.key: p for p in device.plan(["packages", "device_llm", "embedding"])}
    assert plan["llama"].download == MANIFEST["llama_cpp_python"]["sdist"]["download"]
    assert "소스" in plan["llama"].label
    assert plan["device_llm"].download == 1_117_320_736


@pytest.mark.parametrize("model, plat, flags, mode", [
    ("Raspberry Pi 5 Model B Rev 1.0", "linux-aarch64", set(), "native"),
    ("", "linux-aarch64", set(), "wheel"),
    ("", "linux-x86_64", {"avx", "avx2", "fma"}, "wheel"),
    ("", "linux-x86_64", {"avx"}, "native"),
])
def test_llama_설치_방법은_보드와_CPU로_정한다(monkeypatch, model, plat, flags, mode):
    monkeypatch.setattr("ondevice_rag.install.device.board_model", lambda: model)
    monkeypatch.setattr("ondevice_rag.install.device.cpu_flags", lambda: flags)
    assert llama_mode(plat)[0] == mode


def test_GPU_메모리가_24GB_미만이면_경고하고_계속할지_묻는다(tmp_path, monkeypatch):
    monkeypatch.setattr(server_mod, "nvidia_gpus", lambda: [{"name": "RTX 4070", "memory_mib": 12282, "driver": "590.10"}])
    ui, out = scripted("n")
    with pytest.raises(UserQuit):
        Server(tmp_path, ui, manifest=MANIFEST).check_gpu()
    assert any("권장(24GB 이상)" in line for line in out)
    monkeypatch.setattr(server_mod, "nvidia_gpus", lambda: [{"name": "RTX 4090", "memory_mib": 24564, "driver": "575.1"}])
    ui, out = scripted()
    Server(tmp_path, ui, manifest=MANIFEST).check_gpu()                 # 24GB면 묻지 않는다
    assert any("580 이상" in line for line in out)                       # 드라이버가 낮으면 알린다


def test_GPU가_없으면_경고하고_계속할지_묻는다(tmp_path, monkeypatch):
    monkeypatch.setattr(server_mod, "nvidia_gpus", lambda: None)
    ui, out = scripted("y")
    Server(tmp_path, ui, manifest=MANIFEST).check_gpu()
    assert any("찾지 못했습니다" in line for line in out)


def test_지원하지_않는_운영체제는_알린다(tmp_path):
    server = Server(tmp_path, UI(output=lambda _: None), manifest=MANIFEST)
    server.plat = "linux-aarch64"
    with pytest.raises(InstallError, match="Windows x64와 Linux x86_64"):
        server.download()
    device = Device(tmp_path, UI(output=lambda _: None), manifest=MANIFEST)
    device.plat = "windows-amd64"
    with pytest.raises(InstallError, match="Linux"):
        device.download()


def test_glibc가_낮은_Linux는_서버도_알린다(tmp_path, monkeypatch):
    monkeypatch.setattr(server_mod, "glibc_version", lambda: (2, 31))
    server = Server(tmp_path, UI(output=lambda _: None), manifest=MANIFEST)
    server.plat = "linux-x86_64"
    with pytest.raises(InstallError, match="glibc 2.34"):
        server.download()


def test_설치_전에는_시작과_접속_정보가_설치를_먼저_하라고_알린다(tmp_path):
    with pytest.raises(InstallError, match="설치가 끝나지 않았습니다"):
        Server(tmp_path, UI(output=lambda _: None), manifest=MANIFEST).start()
    with pytest.raises(InstallError, match="설치가 끝나지 않았습니다"):
        Server(tmp_path, UI(output=lambda _: None), manifest=MANIFEST).show_connection()
    with pytest.raises(InstallError, match="설치가 끝나지 않았습니다"):
        Device(tmp_path, UI(output=lambda _: None), manifest=MANIFEST).start()


def test_서버_설정_파일은_서버가_읽는_키를_모두_쓴다(tmp_path):
    import yaml

    server = Server(tmp_path, UI(output=lambda _: None), manifest=MANIFEST)
    server.paths = {"embedding": tmp_path / "models" / "embedding", "tokenizer": Path("D:/hf/tokenizer")}
    server.write_config(8443)
    data = yaml.safe_load((tmp_path / "config" / "config.local.yaml").read_text(encoding="utf-8"))
    assert data["server"]["https_port"] == 8443 and data["models"]["embedding_path"] == "models/embedding/"
    assert data["tls"] == {"server_cert_path": "certs/server/server.crt", "server_key_path": "certs/server/server.key"}
    assert data["answer_check"]["server"] == "ENSEMBLE"


def test_ECC를_켠_24GB_카드는_경고하지_않는다(tmp_path, monkeypatch):
    monkeypatch.setattr(server_mod, "nvidia_gpus", lambda: [{"name": "NVIDIA A10", "memory_mib": 23028, "driver": "590.1"}])
    ui, out = scripted()
    Server(tmp_path, ui, manifest=MANIFEST).check_gpu()                 # 묻지 않는다(답이 없으면 실패)
    assert not any("권장(24GB 이상)" in line for line in out)
    monkeypatch.setattr(server_mod, "nvidia_gpus", lambda: [{"name": "x", "memory_mib": 22800, "driver": "590.1"}])
    ui, out = scripted("y")
    Server(tmp_path, ui, manifest=MANIFEST).check_gpu()
    assert any("권장(24GB 이상)" in line for line in out)


def test_CPU판_torch는_패키지가_빠진_것으로_본다(tmp_path, monkeypatch):
    monkeypatch.setattr(server_mod, "read_requirements", lambda path: ["torch>=2"])
    monkeypatch.setattr(server_mod, "check_packages", lambda python, reqs: [(r, "1", True) for r in reqs])
    monkeypatch.setattr(server_mod, "torch_info", lambda python: {"version": "2.15.0+cpu", "cuda": False, "cuda_build": None})
    item = Server(tmp_path, UI(output=lambda _: None), manifest=MANIFEST)._detect_packages()
    assert not item.ok and "CPU판" in item.detail
    monkeypatch.setattr(server_mod, "torch_info", lambda python: {"version": "2.15.0+cu132", "cuda": False, "cuda_build": "13.2"})
    assert Server(tmp_path, UI(output=lambda _: None), manifest=MANIFEST)._detect_packages().ok


def test_CPU판_torch와_드라이버_문제는_다르게_안내한다(tmp_path, monkeypatch):
    server = Server(tmp_path, UI(output=lambda _: None), manifest=MANIFEST)
    out: list[str] = []
    server.ui = UI(output=out.append)
    monkeypatch.setattr(server_mod, "torch_info", lambda python: {"version": "2.15.0+cpu", "cuda": False, "cuda_build": None})
    server.check_torch()
    monkeypatch.setattr(server_mod, "torch_info", lambda python: {"version": "2.15.0", "cuda": False, "cuda_build": "13.2"})
    server.check_torch()
    assert "3-2절" in out[0] and "드라이버" in out[1]


def test_꺼진_Ollama_서비스가_있으면_Ollama와_LLM은_받지_않는다(tmp_path):
    ui, out = scripted("n")
    server = Server(tmp_path, ui, manifest=MANIFEST)
    server.ollama_service_stopped = True
    items = [Item(k, k, k not in ("ollama", "llm")) for k in ("packages", "embedding", "tokenizer", "ollama", "llm")]
    server.download(items=items)
    text = "\n".join(out)
    assert "systemctl start ollama" in text and "그 밖에 받을 것은 없습니다" in text and "모두 설치되어" not in text


def test_내려받기_중_다른_오류가_나도_멈추지_않는다(tmp_path):
    ui, out = scripted("D", "Q")
    server = Server(tmp_path, ui, manifest=MANIFEST)
    server.detect = fake_detect([{"packages"}, {"packages"}])

    def full_disk(only, items):
        raise OSError(28, "No space left on device")
    server.download = full_disk
    with pytest.raises(UserQuit):
        server.require_all()
    assert any("No space left" in line for line in out)


def test_꺼진_Ollama_서비스_대신_다른_Ollama를_켜지_않는다(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "install-state.json").write_text(
        '{"role": "server", "python": "python", "https_port": 8443}', encoding="utf-8")
    monkeypatch.setattr(server_mod, "ollama_tags", lambda url, timeout=3.0: None)
    monkeypatch.setattr(server_mod, "find_ollama_binary", lambda root: (Path("/usr/local/bin/ollama"), False))
    monkeypatch.setattr(server_mod, "systemd_ollama", lambda: True)
    server = Server(tmp_path, UI(output=lambda _: None), manifest=MANIFEST)
    server.start_ollama = lambda binary, bundled: pytest.fail("켜면 안 된다")
    with pytest.raises(InstallError, match="systemctl start ollama"):
        server.start()


def test_내려받기_명령은_GPU를_먼저_보고_켠_Ollama를_끈다(tmp_path):
    server = Server(tmp_path, UI(output=lambda _: None), manifest=MANIFEST)
    server.plat = "linux-x86_64"
    calls = []
    server.check_gpu = lambda: calls.append("gpu")
    server.download = lambda: calls.append("download")
    server.stop_ollama = lambda: calls.append("stop")
    server.download_only()
    assert calls == ["gpu", "download", "stop"]
    assert not (tmp_path / "config" / "install-state.json").exists()      # 받지 않았으면 폴더를 표시하지 않는다


@pytest.mark.parametrize("answer, marked", [("n", False), ("y", True)])
def test_폴더는_내려받기를_확인한_뒤에만_표시한다(tmp_path, monkeypatch, answer, marked):
    monkeypatch.setattr(server_mod, "internet_available", lambda: True)
    ui, _ = scripted(answer)
    server = Server(tmp_path, ui, manifest=MANIFEST)
    server._get_tokenizer = lambda: None
    items = [Item(k, k, k != "tokenizer") for k in ("packages", "embedding", "tokenizer", "ollama", "llm")]
    server.download(items=items)
    state = tmp_path / "config" / "install-state.json"
    assert state.exists() is marked


def test_지원하지_않는_PC에서_잘못_실행해도_폴더를_막지_않는다(tmp_path):
    server = Server(tmp_path, UI(output=lambda _: None), manifest=MANIFEST)
    server.plat = "linux-aarch64"                              # Pi에서 서버 설치 파일을 잘못 실행
    with pytest.raises(InstallError):
        server.install([])
    assert common_role_conflict(tmp_path, "device") is None


def test_걸러진_추가_주소_때문에_인증서를_다시_만들자고_하지_않는다(tmp_path, monkeypatch):
    monkeypatch.setattr(server_mod, "local_addresses", lambda: ["192.168.0.10"])
    server = Server(tmp_path, UI(output=lambda _: None), manifest=MANIFEST)
    (tmp_path / "certs" / "server").mkdir(parents=True)
    (tmp_path / "certs" / "server" / "server.crt").write_text("x", encoding="ascii")
    (tmp_path / "certs" / "server" / "server.key").write_text("x", encoding="ascii")
    server._cert_names = lambda: {"ip": ["192.168.0.10", "127.0.0.1"], "dns": ["localhost"]}
    out: list[str] = []
    server.ui = UI(output=out.append, input_fn=lambda prompt: pytest.fail(f"묻지 않아야 한다: {prompt}"))
    server.ensure_cert(["가상머신"])
    assert any("기존 인증서를 그대로" in line for line in out)


def _timeout(*args, **kwargs):
    raise InstallError("명령이 30초 안에 끝나지 않았습니다")


def test_nvidia_smi가_멈추면_GPU를_못_찾은_것으로_보고_묻는다(tmp_path, monkeypatch):
    monkeypatch.setattr(server_mod.shutil, "which", lambda name: "nvidia-smi")
    monkeypatch.setattr(server_mod, "run", _timeout)
    assert server_mod.nvidia_gpus() is None
    ui, out = scripted("y")
    Server(tmp_path, ui, manifest=MANIFEST).check_gpu()
    assert any("찾지 못했습니다" in line for line in out)


def test_ip_명령이_멈춰도_다른_방법으로_찾은_주소를_쓴다(monkeypatch):
    from ondevice_rag.install import common

    calls = []

    def hung(cmd, *args, **kwargs):
        calls.append(cmd)
        _timeout()

    monkeypatch.setattr(common.os, "name", "posix")
    monkeypatch.setattr(common.shutil, "which", lambda name: "/usr/sbin/ip")
    monkeypatch.setattr(common.socket, "getaddrinfo", lambda *a, **k: [(0, 0, 0, "", ("192.168.0.10", 0))])
    monkeypatch.setattr(common, "run", hung)
    assert "192.168.0.10" in common.local_addresses()             # 다른 방법으로 찾은 주소가 남는다
    assert calls == [["ip", "-4", "-o", "addr", "show"]]


def test_systemctl_확인에는_시간_제한이_있다(monkeypatch):
    seen = {}

    def fake_run(cmd, *args, **kwargs):
        seen.update(kwargs)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(server_mod.os, "name", "posix")
    monkeypatch.setattr(server_mod.shutil, "which", lambda name: "/usr/bin/systemctl")
    monkeypatch.setattr(server_mod, "run", fake_run)
    assert server_mod.systemd_ollama() is True
    assert seen.get("timeout")                                    # 멈추면 끝없이 기다리지 않고 [중단]으로 끝난다
    monkeypatch.setattr(server_mod, "run", _timeout)
    with pytest.raises(InstallError):                             # 삼키지 않고 [중단]까지 올라간다
        server_mod.systemd_ollama()


def test_llama_확인이_멈추면_패키지를_빠진_것으로_보고_계속한다(tmp_path, monkeypatch):
    from ondevice_rag.install import device as device_mod

    monkeypatch.setattr(device_mod, "read_requirements", lambda path: ["numpy"])
    monkeypatch.setattr(device_mod, "check_packages", lambda python, reqs: [(r, "1", True) for r in reqs])
    monkeypatch.setattr(device_mod, "run", _timeout)
    item = Device(tmp_path, UI(output=lambda _: None), manifest=MANIFEST)._detect_packages()
    assert not item.ok and "끝나지 않음" in item.detail


# ---------------- Python 판에 맞는 잠금 파일

def fake_venv(root: Path) -> None:
    from ondevice_rag.install.common import venv_python

    venv_python(root).parent.mkdir(parents=True)
    venv_python(root).write_text("")


@pytest.mark.parametrize("series", [(3, 11), (3, 12), (3, 13), (3, 14)])
def test_venv의_Python_판에_맞는_잠금_파일을_고른다(tmp_path, monkeypatch, series):
    from ondevice_rag.install import common

    fake_venv(tmp_path)
    monkeypatch.setattr(common, "python_series", lambda python: series)
    key = f"{series[0]}.{series[1]}"
    server = Server(tmp_path, UI(output=lambda _: None), manifest=MANIFEST)
    server.plat = "windows-amd64"
    assert server.package_lock() == (key, MANIFEST["packages"]["server-windows-amd64"][key])
    device = Device(tmp_path, UI(output=lambda _: None), manifest=MANIFEST)
    device.plat = "linux-aarch64"
    assert device.package_lock() == (key, MANIFEST["packages"]["device-linux-aarch64"][key])
    items = {k: Item(k, k, False) for k in ("packages",)}
    plan = server.plan(["packages"], items)[0]
    assert f"Python {key}용" in plan.label
    assert plan.download == MANIFEST["packages"]["server-windows-amd64"][key]["download"]


def test_venv가_없으면_지금_Python의_판을_쓴다(tmp_path):
    from ondevice_rag.install.common import install_series

    assert install_series(tmp_path) == (sys.version_info[0], sys.version_info[1])


def test_지원하지_않는_판의_venv는_지우라고_안내한다(tmp_path, monkeypatch):
    from ondevice_rag.install import common

    fake_venv(tmp_path)
    monkeypatch.setattr(common, "python_series", lambda python: (3, 10))
    server = Server(tmp_path, UI(output=lambda _: None), manifest=MANIFEST)
    with pytest.raises(InstallError, match=r"3\.10.*\.venv 폴더를 지우고"):
        server.package_lock()


def test_실행되지_않는_venv는_지우라고_안내한다(tmp_path, monkeypatch):
    from ondevice_rag.install import common

    fake_venv(tmp_path)
    monkeypatch.setattr(common, "python_series", lambda python: None)
    with pytest.raises(InstallError, match=r"\.venv 폴더를 지우고"):
        common.install_series(tmp_path)


def test_python_series는_다른_Python의_판을_읽는다():
    from ondevice_rag.install.common import python_series

    assert python_series(Path(sys.executable)) == (sys.version_info[0], sys.version_info[1])
    assert python_series(Path("없는-python-실행-파일")) is None


@pytest.mark.parametrize("role", ["server", "device"])
def test_패키지_설치는_venv_판의_잠금_파일을_쓴다(tmp_path, monkeypatch, role):
    from ondevice_rag.install import common
    from ondevice_rag.install import device as device_mod

    mod = server_mod if role == "server" else device_mod
    fake_venv(tmp_path)
    monkeypatch.setattr(common, "python_series", lambda python: (3, 13))
    monkeypatch.setattr(mod, "create_venv", lambda root, ui: Path("venv-python"))
    used = []
    monkeypatch.setattr(mod, "pip_install_lock", lambda python, lock, root, ui: used.append(lock))
    monkeypatch.setattr(mod, "pip_check", lambda python: None)
    obj = (Server if role == "server" else Device)(tmp_path, UI(output=lambda _: None), manifest=MANIFEST)
    obj.plat = "linux-x86_64"
    if role == "device":
        obj._install_llama = lambda python: None
    obj._get_packages()
    assert used == [tmp_path / MANIFEST["packages"][f"{role}-linux-x86_64"]["3.13"]["lock"]]


@pytest.mark.parametrize("version, accepted", [((3, 10), False), ((3, 11), True), ((3, 12), True), ((3, 13), True),
                                               ((3, 14), True), ((3, 15), False)])
def test_설치_도우미는_Python_3_11부터_3_14까지만_받는다(monkeypatch, capsys, version, accepted):
    from ondevice_rag.install import __main__ as main_mod

    monkeypatch.setattr(main_mod.sys, "version_info", (*version, 0, "final", 0))
    if accepted:
        with pytest.raises(SystemExit) as stop:                 # 판 확인을 지나 인자 해석(--help)까지 간다
            main_mod.main(["--help"])
        assert stop.value.code == 0
    else:
        assert main_mod.main(["--help"]) == 1
        assert "3.11~3.14" in capsys.readouterr().out


@pytest.mark.skipif(sys.platform == "win32", reason="Linux의 .venv/bin/python 링크 경우")
def test_끊어진_venv_링크는_새로_만들지_않고_지우라고_안내한다(tmp_path, monkeypatch):
    from ondevice_rag.install import common

    link = common.venv_python(tmp_path)
    link.parent.mkdir(parents=True)
    link.symlink_to(tmp_path / "없는-python3.11")
    assert not link.exists() and link.is_symlink()
    with pytest.raises(InstallError, match=r"\.venv 폴더를 지우고"):
        common.install_series(tmp_path)
    monkeypatch.setattr(common, "run", lambda *a, **k: pytest.fail("끊어진 .venv 위에 venv를 다시 만들면 안 된다"))
    assert common.create_venv(tmp_path, UI(output=lambda _: None)) == link


def test_venv가_잘못되어도_패키지_말고_나머지는_받는다(tmp_path, monkeypatch):
    from ondevice_rag.install import common

    fake_venv(tmp_path)
    monkeypatch.setattr(common, "python_series", lambda python: None)
    monkeypatch.setattr(server_mod, "internet_available", lambda: True)
    ui, out = scripted("n")
    server = Server(tmp_path, ui, manifest=MANIFEST)
    server.plat = "linux-x86_64"
    items = [Item(k, k, k in ("python", "ollama", "llm")) for k in ("python", "packages", "embedding", "tokenizer", "ollama", "llm")]
    server.download(items=items)
    text = "\n".join(out)
    assert "Python 패키지는 받지 않습니다" in text and ".venv 폴더를 지우고" in text
    assert "위 항목을 내려받을까요?" in text                     # 임베딩·토크나이저는 계속 묻는다


@pytest.mark.parametrize("role", ["server", "device"])
def test_venv가_잘못되면_나머지는_받고_패키지를_못_받았다고_끝낸다(tmp_path, monkeypatch, role):
    from ondevice_rag.install import common
    from ondevice_rag.install import device as device_mod

    mod = server_mod if role == "server" else device_mod
    fake_venv(tmp_path)
    monkeypatch.setattr(common, "python_series", lambda python: None)
    monkeypatch.setattr(mod, "internet_available", lambda: True)
    ui, out = scripted("y")
    obj = (Server if role == "server" else Device)(tmp_path, ui, manifest=MANIFEST)
    obj.plat = "linux-x86_64"
    keys = ("packages", "embedding", "tokenizer") if role == "server" else ("packages", "device_llm", "embedding")
    got = []
    for key in keys[1:]:
        setattr(obj, f"_get_{key}", lambda key=key: got.append(key))
    items = [Item(k, k, k not in keys) for k in ("python", *keys, "ollama", "llm")]
    with pytest.raises(InstallError, match="나머지는 받았지만 Python 패키지는 받지 못했습니다"):
        obj.download(items=items)
    assert got == list(keys[1:])                                  # 모델은 받았다
    assert "내려받기를 마쳤습니다." not in "\n".join(out)


@pytest.mark.parametrize("role", ["server", "device"])
def test_패키지만_빠졌고_venv가_잘못되면_받을_것이_없다고_멈춘다(tmp_path, monkeypatch, role):
    from ondevice_rag.install import common

    fake_venv(tmp_path)
    monkeypatch.setattr(common, "python_series", lambda python: None)
    obj = (Server if role == "server" else Device)(tmp_path, UI(output=lambda _: None), manifest=MANIFEST)
    obj.plat = "linux-x86_64"
    keys = ("python", "packages", "embedding", "tokenizer", "ollama", "llm") if role == "server" else ("python", "packages", "device_llm", "embedding")
    items = [Item(k, k, k != "packages") for k in keys]
    with pytest.raises(InstallError, match="Python 패키지는 받지 않습니다.*\\.venv 폴더를 지우고"):
        obj.download(items=items)


@pytest.mark.parametrize("role", ["server", "device"])
def test_확인_화면은_실행되지_않는_venv를_알려_준다(tmp_path, monkeypatch, role):
    from ondevice_rag.install import common
    from ondevice_rag.install import device as device_mod

    mod = server_mod if role == "server" else device_mod
    fake_venv(tmp_path)
    monkeypatch.setattr(common, "python_series", lambda python: None)
    monkeypatch.setattr(mod, "python_series", lambda python: None)
    monkeypatch.setattr(mod, "read_requirements", lambda path: ["numpy"])
    monkeypatch.setattr(mod, "check_packages", lambda python, reqs: [(r, None, False) for r in reqs])
    obj = (Server if role == "server" else Device)(tmp_path, UI(output=lambda _: None), manifest=MANIFEST)
    item = obj._detect_packages()
    assert not item.ok and "실행하지 못했습니다" in item.detail and ".venv 폴더를 지운 뒤" in item.fix


def test_망가진_실행_파일은_확인_단계를_멈추지_않는다(tmp_path):
    from ondevice_rag.install.common import check_packages, python_series

    broken = tmp_path / ("python.exe" if sys.platform == "win32" else "python")
    broken.write_bytes(b"")                                       # Windows: WinError 193, Linux: 실행 권한 없음
    assert python_series(broken) is None
    assert check_packages(broken, ["numpy"]) == [("numpy", None, False)]
