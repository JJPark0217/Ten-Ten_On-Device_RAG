"""설치 도우미 공통 부분 시험 (ondevice_rag/install/common.py).

내려받기는 127.0.0.1의 작은 HTTP 서버로 본다(인터넷을 쓰지 않음). 실제 설치(수 GB 내려받기)는 여기서 하지 않는다.
"""
from __future__ import annotations

import hashlib
import http.server
import json
import socket
import threading
from pathlib import Path

import pytest
import yaml

from ondevice_rag.install import common
from ondevice_rag.install.common import (
    UI, InstallError, PlanItem, code_matches, colon_fingerprint, dump_yaml, file_matches, fmt_bytes, git_blob_sha1,
    pick_port, read_requirements, rel_or_abs, role_conflict, short_code, show_plan, write_local_config,
)


def scripted(*answers: str) -> tuple[UI, list[str]]:
    """정해 둔 답을 차례로 내는 UI와, 화면에 나온 글."""
    out: list[str] = []
    queue = list(answers)
    return UI(input_fn=lambda prompt: (out.append(prompt), queue.pop(0))[1], output=out.append), out


# ---------------------------------------------------------------- 화면

def test_크기는_짧은_표기와_정확한_바이트를_함께_보인다():
    assert fmt_bytes(3_244_969_648) == "3.24GB (3,244,969,648바이트)"
    assert fmt_bytes(49_285_206) == "49.3MB (49,285,206바이트)"
    assert fmt_bytes(512) == "512B (512바이트)"


def test_메뉴는_목록의_글자만_받고_대소문자는_가리지_않는다():
    ui, out = scripted("x", "d")
    assert ui.choose("고르기", [("R", "다시 확인"), ("D", "내려받기"), ("Q", "끝내기")], default="R") == "D"
    assert any("목록의 글자" in line for line in out)


def test_예아니오의_기본값은_빈_입력에_쓰인다():
    ui, _ = scripted("")
    assert ui.yes_no("계속?", default=True) is True
    ui, _ = scripted("")
    assert ui.yes_no("계속?", default=False) is False


def test_입력이_닫히면_끝내기로_다룬다():
    def closed(prompt):
        raise EOFError

    with pytest.raises(common.UserQuit):
        UI(input_fn=closed, output=lambda _: None).ask("질문: ")


def test_빠진_항목_메뉴는_다시확인_내려받기_끝내기를_보인다():
    ui, out = scripted("r")
    assert common.missing_menu(ui, can_download=True, download_hint="x") == "R"
    text = "\n".join(out)
    assert "[R] 다시 확인" in text and "[D] 지금 내려받기" in text and "[Q] 끝내기" in text


def test_내려받기_계획은_받는_크기와_필요한_공간_합계를_보인다(tmp_path):
    ui, out = scripted()
    total_download, total_needed = show_plan(ui, [PlanItem("a", "가", 100, 300), PlanItem("b", "나", 50, 50)], tmp_path)
    assert (total_download, total_needed) == (150, 350)
    assert any("받는 크기 150B" in line and "필요한 공간 350B" in line for line in out)


# ---------------------------------------------------------------- 지문·주소

def test_확인_코드는_지문_앞_16자를_4자씩_끊는다():
    fp = hashlib.sha256(b"x").hexdigest().upper()
    assert short_code(fp) == f"{fp[0:4]}-{fp[4:8]}-{fp[8:12]}-{fp[12:16]}"
    assert colon_fingerprint(fp).count(":") == 31


@pytest.mark.parametrize("typed", ["{c}", "{c_lower}", "{c_nodash}", " {c} ", "{full}", "{full_colon}"])
def test_확인_코드는_대소문자_구분자를_무시하고_맞춘다(typed):
    fp = hashlib.sha256(b"cert").hexdigest().upper()
    values = {"c": short_code(fp), "c_lower": short_code(fp).lower(), "c_nodash": fp[:16], "full": fp,
              "full_colon": colon_fingerprint(fp)}
    assert code_matches(typed.format(**values), fp)


@pytest.mark.parametrize("typed", ["", "1234", "0000-0000-0000-0000"])
def test_틀리거나_짧은_코드는_받지_않는다(typed):
    fp = hashlib.sha256(b"cert").hexdigest().upper()
    assert not code_matches(typed, fp)


def test_빈_포트를_찾는다():
    with socket.socket() as busy:
        busy.bind(("0.0.0.0", 0))
        busy.listen()
        taken = busy.getsockname()[1]
        assert pick_port(taken, 1024, 1024, free=lambda p: p != taken) == 1024
    assert pick_port(9000, 1, 2, free=lambda p: True) == 9000
    with pytest.raises(InstallError):
        pick_port(None, 10, 12, free=lambda p: False)


# ---------------------------------------------------------------- 역할(같은 폴더 금지)

def test_서버로_쓰던_폴더에는_단말기를_설치하지_않는다(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "install-state.json").write_text(json.dumps({"role": "server"}), encoding="utf-8")
    assert "서버" in role_conflict(tmp_path, "device")
    assert role_conflict(tmp_path, "server") is None
    with pytest.raises(InstallError, match="같은 폴더"):
        common.check_role(tmp_path, "device")


def test_상태_파일이_없어도_다른_역할의_흔적을_찾는다(tmp_path):
    assert role_conflict(tmp_path, "server") is None
    (tmp_path / "var" / "db").mkdir(parents=True)
    (tmp_path / "var" / "db" / "device.sqlite3").write_bytes(b"")
    assert "단말기" in role_conflict(tmp_path, "server")
    other = tmp_path / "other"
    (other / "config").mkdir(parents=True)
    (other / "config" / "config.local.yaml").write_text("server:\n  https_port: 8443\n", encoding="utf-8")
    assert "server.https_port" in role_conflict(other, "device")


def test_내려받기만_한_폴더도_다른_역할이_알아본다(tmp_path):
    common.mark_folder(tmp_path, "device")
    assert "단말기" in role_conflict(tmp_path, "server") and "지우고 다시 실행" in role_conflict(tmp_path, "server")
    with pytest.raises(InstallError, match="같은 폴더"):
        common.mark_folder(tmp_path, "server")
    common.mark_folder(tmp_path, "device")                  # 같은 역할은 다시 해도 된다


@pytest.mark.parametrize("sign, role", [
    ("models/llm/a.gguf", "server"), ("certs/pinned/server.crt", "server"),
    ("models/tokenizer/tokenizer.json", "device"), (".prereq/ollama/ollama.exe", "device"),
])
def test_각_역할만_받는_파일도_흔적으로_본다(tmp_path, sign, role):
    (tmp_path / sign).parent.mkdir(parents=True)
    (tmp_path / sign).write_bytes(b"")
    assert role_conflict(tmp_path, role)


def test_서버_키가_있으면_고정_인증서는_단말기_흔적으로_보지_않는다(tmp_path):
    for name in ("certs/pinned/server.crt", "certs/server/server.key"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_bytes(b"")
    assert role_conflict(tmp_path, "server") is None        # 예전 서버 인증서 스크립트가 만든 모양


@pytest.mark.parametrize("name, expected", [
    ("server-pc", ["server-pc", "server-pc.local"]), ("gpu.lab.example", ["gpu.lab.example"]),
    ("홍길동-PC", []), ("localhost", []), ("bad name", []),
])
def test_인증서에는_ASCII_컴퓨터_이름만_넣는다(monkeypatch, name, expected):
    monkeypatch.setattr(common.socket, "gethostname", lambda: name)
    assert common.host_names() == expected


# ---------------------------------------------------------------- 내려받기

class _Handler(http.server.BaseHTTPRequestHandler):
    payload = b""

    def do_GET(self):   # noqa: N802 - http.server 규약
        data, status, start = self.payload, 200, 0
        if self.headers.get("Range"):
            start = int(self.headers["Range"].split("=")[1].split("-")[0])
            status = 206
        body = data[start:]
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture()
def http_file():
    payload = bytes(range(256)) * 4000
    handler = type("H", (_Handler,), {"payload": payload})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}/f.bin", payload
    server.shutdown()


def test_내려받기는_해시를_확인하고_이어받는다(tmp_path, http_file):
    url, payload = http_file
    sha = hashlib.sha256(payload).hexdigest()
    dest = tmp_path / "d" / "f.bin"
    dest.parent.mkdir()
    (dest.parent / "f.bin.part").write_bytes(payload[:1000])       # 끊긴 내려받기
    ui, out = scripted()
    common.download(url, dest, ui, size=len(payload), sha256=sha)
    assert dest.read_bytes() == payload
    assert not (dest.parent / "f.bin.part").exists()
    common.download(url, dest, ui, size=len(payload), sha256=sha)
    assert any("이미 받아 두었습니다" in line for line in out)


def test_해시가_다르면_지우고_멈춘다(tmp_path, http_file):
    url, payload = http_file
    dest = tmp_path / "f.bin"
    with pytest.raises(InstallError, match="해시"):
        common.download(url, dest, scripted()[0], size=len(payload), sha256="0" * 64)
    assert not dest.exists() and not (tmp_path / "f.bin.part").exists()


def test_git_개체_해시는_git과_같다(tmp_path):
    path = tmp_path / "a.txt"
    path.write_bytes(b"hello\n")
    assert git_blob_sha1(path) == "ce013625030ba8dba906f756967f9e9ca394464a"   # git hash-object로 확인한 값
    assert file_matches(path, size=6, git_oid="ce013625030ba8dba906f756967f9e9ca394464a")
    assert not file_matches(path, size=7)


# ---------------------------------------------------------------- 설정

def test_설정_파일은_YAML로_읽히고_기존_파일은_백업한다(tmp_path):
    data = {"models": {"embedding_path": "C:/모델 폴더/e5/", "tokenizer_path": "models/tokenizer/"},
            "server": {"https_port": 8443, "ollama_url": "http://127.0.0.1:11434"},
            "answer_check": {"server": "ENSEMBLE"}, "flags": {"on": True, "none": None, "list": ["a", 1]}}
    ui, out = scripted()
    path = write_local_config(tmp_path, data, "# 머리말\n", ui)
    assert yaml.safe_load(path.read_text(encoding="utf-8")) == data
    write_local_config(tmp_path, {"paths": {"data_root": "var/"}}, "# 머리말\n", ui)
    backups = list((tmp_path / "config").glob("config.backup-*.local.yaml"))
    assert len(backups) == 1 and yaml.safe_load(backups[0].read_text(encoding="utf-8")) == data


def test_YAML_문자열은_따옴표와_역슬래시를_보존한다():
    text = dump_yaml({"a": {"b": 'x"y\\z: #w'}})
    assert yaml.safe_load(text) == {"a": {"b": 'x"y\\z: #w'}}


def test_설정에_적는_경로는_폴더_안이면_상대_경로다(tmp_path):
    assert rel_or_abs(tmp_path / "models" / "embedding", tmp_path) == "models/embedding/"
    outside = tmp_path.parent / "elsewhere"
    assert rel_or_abs(outside, tmp_path) == outside.resolve().as_posix()


def test_requirements_줄을_읽는다(tmp_path):
    path = tmp_path / "r.txt"
    path.write_text("# 주석\nPyYAML>=6.0  # 설명\n\n-r other.txt\nuvicorn[standard]>=0.27\n", encoding="utf-8")
    assert read_requirements(path) == ["PyYAML>=6.0", "uvicorn[standard]>=0.27"]


def test_패키지_확인은_범위를_맞춰_본다():
    import sys

    rows = common.check_packages(Path(sys.executable), ["pytest>=1", "pytest<1", "no-such-package-xyz"])
    assert [ok for _, _, ok in rows] == [True, False, False]
    assert rows[2][1] is None
