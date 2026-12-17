"""서버 인증서 만들기와 단말기 연결(확인 코드로 인증서 고정) 시험.

127.0.0.1에 실제 TLS 서버를 띄워 단말기 설치 도우미가 인증서를 받고, 확인 코드를 맞추고, 고정한 인증서로 호스트 이름까지
검증하는지 본다. 인증서는 서버 설치 도우미와 같은 certgen으로 만든다(cryptography 필요, dev/requirements.txt에 있음).
"""
from __future__ import annotations

import json
import socket
import ssl
import sys
import threading
from pathlib import Path

import pytest

pytest.importorskip("cryptography")

from ondevice_rag.install import certgen  # noqa: E402
from ondevice_rag.install.common import (  # noqa: E402
    UI, InstallError, UserQuit, cert_der, fingerprint, load_manifest, short_code,
)
from ondevice_rag.install.device import Device, parse_address, server_url, verify_pinned  # noqa: E402
from ondevice_rag.install.server import Server  # noqa: E402


def scripted(*answers: str) -> tuple[UI, list[str]]:
    out: list[str] = []
    queue = list(answers)
    return UI(input_fn=lambda prompt: (out.append(prompt), queue.pop(0))[1], output=out.append), out


class TlsServer:
    """인증서를 내보이고 핸드셰이크만 하는 127.0.0.1 TLS 서버."""

    def __init__(self, cert: Path, key: Path) -> None:
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.load_cert_chain(cert, key)
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen()
        self.sock.settimeout(0.2)
        self.port = self.sock.getsockname()[1]
        self.running = True
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self) -> None:
        while self.running:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                continue
            try:
                conn.settimeout(5)
                with self.context.wrap_socket(conn, server_side=True):
                    pass
            except (OSError, ssl.SSLError):
                pass

    def close(self) -> None:
        self.running = False
        self.thread.join(timeout=2)
        self.sock.close()


@pytest.fixture()
def server_cert(tmp_path):
    cert, key = certgen.make(tmp_path / "server", ["localhost", "test-host"], ["127.0.0.1"])
    tls = TlsServer(cert, key)
    yield cert, tls
    tls.close()


# ---------------------------------------------------------------- 주소

@pytest.mark.parametrize("text, expected", [
    ("192.168.0.10", ("192.168.0.10", None)),
    ("192.168.0.10:8443", ("192.168.0.10", 8443)),
    ("https://server-pc.local:8444/admin", ("server-pc.local", 8444)),
    (" 10.0.2.2:8443 ", ("10.0.2.2", 8443)),
    ("[fe80::1]:8443", ("fe80::1", 8443)),
    ("fe80::1", ("fe80::1", None)),
])
def test_주소는_주소만_또는_주소와_포트로_받는다(text, expected):
    assert parse_address(text) == expected


@pytest.mark.parametrize("text", ["", "192.168.0.10:abc", "192.168.0.10:70000", "a b:1"])
def test_이상한_주소는_거절한다(text):
    with pytest.raises(ValueError):
        parse_address(text)


def test_서버_주소는_IPv6를_괄호로_감싼다():
    assert server_url("fe80::1", 8443) == "https://[fe80::1]:8443"
    assert server_url("192.168.0.10", 8443) == "https://192.168.0.10:8443"


# ---------------------------------------------------------------- 인증서

def test_인증서에는_여러_주소와_이름이_들어간다(tmp_path):
    cert, key = certgen.make(tmp_path, ["server-pc", "server-pc.local"], ["192.168.0.10", "10.0.2.2"])
    names = certgen.show(cert)
    assert names["dns"] == ["server-pc", "server-pc.local"]
    assert names["ip"] == ["192.168.0.10", "10.0.2.2"]
    assert key.read_bytes().startswith(b"-----BEGIN PRIVATE KEY-----")


def test_고정한_인증서로_SAN의_IP와_이름_모두_검증이_통과한다(server_cert):
    cert, tls = server_cert
    pem = cert.read_text(encoding="ascii")
    verify_pinned("127.0.0.1", tls.port, pem)


def test_인증서에_없는_주소로_접속하면_알려_준다(tmp_path):
    cert, key = certgen.make(tmp_path, ["only-name.example"], [])
    tls = TlsServer(cert, key)
    try:
        with pytest.raises(InstallError, match="인증서에 없습니다"):
            verify_pinned("127.0.0.1", tls.port, cert.read_text(encoding="ascii"))
    finally:
        tls.close()


def test_다른_인증서를_고정하면_검증에_실패한다(tmp_path, server_cert):
    _, tls = server_cert
    other, _ = certgen.make(tmp_path / "other", ["localhost"], ["127.0.0.1"])
    with pytest.raises(InstallError):
        verify_pinned("127.0.0.1", tls.port, other.read_text(encoding="ascii"))


# ---------------------------------------------------------------- 단말기 연결

def test_확인_코드가_맞으면_인증서를_고정하고_서버_주소를_돌려준다(tmp_path, server_cert):
    cert, tls = server_cert
    code = short_code(fingerprint(cert_der(cert.read_text(encoding="ascii"))))
    ui, out = scripted(f"127.0.0.1:{tls.port}", code.lower())
    device = Device(tmp_path, ui, manifest=load_manifest())
    url = device.pair(None, None)
    assert url == f"https://127.0.0.1:{tls.port}"
    assert (tmp_path / "certs" / "pinned" / "server.crt").read_text(encoding="ascii").strip() == \
        cert.read_text(encoding="ascii").strip()


def test_포트를_따로_묻는다(tmp_path, server_cert):
    cert, tls = server_cert
    code = short_code(fingerprint(cert_der(cert.read_text(encoding="ascii"))))
    ui, out = scripted("127.0.0.1", "포트", str(tls.port), code)
    assert Device(tmp_path, ui, manifest=load_manifest()).pair(None, None).endswith(f":{tls.port}")
    assert any("포트는 숫자" in line for line in out)


def test_확인_코드가_세_번_다르면_고정하지_않는다(tmp_path, server_cert):
    _, tls = server_cert
    ui, out = scripted(f"127.0.0.1:{tls.port}", "0000-0000-0000-0000", "1111", "2222-2222-2222-2222", "n")
    with pytest.raises(UserQuit):
        Device(tmp_path, ui, manifest=load_manifest()).pair(None, None)
    assert not (tmp_path / "certs" / "pinned" / "server.crt").exists()
    assert any("세 번" in line for line in out)


def test_인증서_파일을_주면_그_파일을_쓰고_서버와_같은지_본다(tmp_path, server_cert):
    cert, tls = server_cert
    ui, _ = scripted()
    url = Device(tmp_path, ui, manifest=load_manifest()).pair(f"127.0.0.1:{tls.port}", cert)
    assert url == f"https://127.0.0.1:{tls.port}"
    other, _ = certgen.make(tmp_path / "other", ["localhost"], ["127.0.0.1"])
    ui, out = scripted("n")
    with pytest.raises(UserQuit):
        Device(tmp_path / "x", ui, manifest=load_manifest()).pair(f"127.0.0.1:{tls.port}", other)
    assert any("파일과 다릅니다" in line for line in out)


def test_접속할_수_없으면_서버_상태를_확인하라고_알린다(tmp_path):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        closed_port = probe.getsockname()[1]
    ui, out = scripted(f"127.0.0.1:{closed_port}", "n")
    with pytest.raises(UserQuit):
        Device(tmp_path, ui, manifest=load_manifest()).pair(None, None)
    assert any("서버가 켜져 있는지" in line for line in out)


# ---------------------------------------------------------------- 서버 인증서·접속 정보

def test_서버는_지금_주소로_인증서를_만들고_접속_정보를_보인다(tmp_path):
    ui = UI(assume_yes=True, output=lambda _: None)
    server = Server(tmp_path, ui, manifest=load_manifest())
    server.python = Path(sys.executable)
    server.ensure_cert(["10.0.2.2"])
    names = server._cert_names()
    assert "127.0.0.1" in names["ip"] and "10.0.2.2" in names["ip"] and "localhost" in names["dns"]
    server.state.update({"role": "server", "python": sys.executable, "https_port": 8443})
    text = server.show_connection()
    fp = fingerprint(cert_der((tmp_path / "certs" / "server" / "server.crt").read_text(encoding="ascii")))
    assert f"확인 코드: {short_code(fp)}" in text and "포트: 8443" in text
    assert (tmp_path / "server-connection.txt").read_text(encoding="utf-8").strip() == text.strip()
    out: list[str] = []
    again = Server(tmp_path, UI(assume_yes=True, output=out.append), manifest=load_manifest())
    again.python = Path(sys.executable)
    again.state = {"extra_addresses": ["10.0.2.2"]}
    again.ensure_cert([])
    assert any("기존 인증서를 그대로" in line for line in out)


def test_인증서_만들기_명령행이_JSON을_낸다(tmp_path, capsys):
    assert certgen.main(["make", "--dir", str(tmp_path), "--dns", "a", "--ip", "127.0.0.1"]) == 0
    made = json.loads(capsys.readouterr().out)
    assert Path(made["cert"]).is_file()
    assert certgen.main(["show", "--cert", made["cert"]]) == 0
    assert json.loads(capsys.readouterr().out)["ip"] == ["127.0.0.1"]


def test_인증서_시작_시각은_시계가_늦은_단말기를_위해_넉넉히_과거다(tmp_path):
    import datetime as dt

    from cryptography import x509

    cert, _ = certgen.make(tmp_path, ["localhost"], ["127.0.0.1"])
    loaded = x509.load_pem_x509_certificate(cert.read_bytes())
    now = dt.datetime.now(dt.timezone.utc)
    assert loaded.not_valid_before_utc <= now - dt.timedelta(days=300)
    assert loaded.not_valid_after_utc >= now + dt.timedelta(days=3640)


def test_IP도_영문_이름도_아닌_추가_주소는_빼고_알린다(tmp_path):
    out: list[str] = []
    server = Server(tmp_path, UI(assume_yes=True, output=out.append), manifest=load_manifest())
    server.python = Path(sys.executable)
    server.ensure_cert(["10.0.2.2", "가상머신", "vm-host"])
    names = server._cert_names()
    assert "10.0.2.2" in names["ip"] and "vm-host" in names["dns"] and "가상머신" not in names["dns"]
    assert any("'가상머신'" in line for line in out)
