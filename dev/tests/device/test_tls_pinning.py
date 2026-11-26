"""고정 인증서(A-05) 실제 TLS 핸드셰이크 시험.

서버 인증서가 아직 없어서(A-03·A-04) openssl 명령으로 임시 자체 서명 인증서를 만들어 127.0.0.1 HTTPS 서버를 띄우고,
운영 경로(DeviceApp._tls_verify → ServerApiClient)가 그 인증서만 믿는지 실제 핸드셰이크로 본다. openssl 명령이 없으면
건너뛴다. 만료 인증서만 cryptography 패키지로 만든다(openssl 3.0의 `req`가 시작·만료 일시를 받지 못함, ISS-199).

확인하는 것
    - 고정한 인증서면 접속되고, 다른 인증서나 같은 키로 재발급한 인증서는 거절된다.
    - 서버 인증서 SAN에 접속 IP가 없으면(CN만, DNS만) 거절된다(설계서 1.4절: IP로 접속하면 SAN에 그 IP를 넣는다).
    - TLS 검증 실패는 재시도하지 않는다(A-06). 연결 거부는 재시도한다(대조).
    - A-03이 발급할 인증서 형태(openssl 기본, CA:TRUE·FALSE, ECDSA, IP+DNS SAN)가 모두 고정 검증을 통과한다.

주의
    - openssl 명령이 PATH에 있어야 돈다. 없으면 건너뛰므로 "건너뜀"을 통과로 읽지 말 것(Windows에서는 PowerShell 대신 Git Bash에 있다).
    - "CA:FALSE 리프가 통과한다" 같은 결과는 ssl 모듈의 기본 검증 플래그(Python 3.13: X509_STRICT·PARTIAL_CHAIN)와 OpenSSL 버전에
      따른 값이다. 운영 단말기(Raspberry Pi OS의 Python·OpenSSL)에서 실제 인증서로 한 번 더 확인해야 한다(A-02 이후).
    - 재시도 제외(tls_failure)는 검증 실패뿐 아니라 프로토콜·인증서 형식 같은 TLS 오류 전부에 적용된다(연결이 끊긴 SSLEOFError 계열만 재시도).
"""
from __future__ import annotations

import contextlib
import http.server
import json
import os
import shutil
import socket
import ssl
import subprocess
import threading
import time
from pathlib import Path

import pytest

from ondevice_rag.device.models import ServerUnreachable
from ondevice_rag.device.remote.server_api_client import ServerApiClient
from ondevice_rag.device.runtime.connection_monitor import TLS_VERIFY_NOTE, tls_problem

from .test_device_app import FakeCore, tls_config
from .test_device_app import m as device_main   # ondevice_rag.device.main (DeviceApp 이 있는 모듈)
from .test_server_api_client import HEARTBEAT_JSON

pytestmark = pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl 명령이 필요합니다")

DeviceApp = device_main.DeviceApp


@pytest.fixture(autouse=True)
def _no_proxy(monkeypatch):
    """프록시 환경 변수가 있으면 127.0.0.1 요청이 프록시로 가 시험이 달라진다."""
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")


def run_openssl(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(["openssl", *args], capture_output=True, text=True)


def make_cert(folder: Path, name: str, *, san: str | None = "IP:127.0.0.1", ca: bool | None = None,
              key_args: tuple[str, ...] = ("-newkey", "rsa:2048"), key_file: Path | None = None,
              extra: tuple[str, ...] = ()) -> tuple[Path, Path]:
    """자체 서명 인증서(PEM)와 개인 키를 만든다. key_file을 주면 그 키로 다시 발급한다(재발급 시험)."""
    folder.mkdir(parents=True, exist_ok=True)
    cert, key = folder / f"{name}.pem", folder / f"{name}.key"
    cmd = ["req", "-x509", "-out", str(cert), "-days", "30", "-subj", f"/CN={name}"]
    if key_file is None:
        cmd += [*key_args, "-nodes", "-keyout", str(key)]
    else:
        cmd += ["-key", str(key_file)]
        key = key_file
    if san:
        cmd += ["-addext", f"subjectAltName={san}"]
    if ca is not None:
        cmd += ["-addext", f"basicConstraints=critical,CA:{'TRUE' if ca else 'FALSE'}"]
    cmd += list(extra)
    result = run_openssl(cmd)
    if result.returncode != 0:
        pytest.skip(f"openssl이 이 인증서 형태를 만들지 못했습니다: {result.stderr.strip()[-120:]}")
    return cert, key


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps(HEARTBEAT_JSON).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class _CountingServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    accepts = 0   # 핸드셰이크에 이른 접속 시도 수(성공·실패 모두)

    def get_request(self):
        try:
            return super().get_request()   # 감싼 소켓의 accept 안에서 핸드셰이크를 하므로 실패하면 여기서 예외가 난다
        finally:
            self.accepts += 1


@contextlib.contextmanager
def https_server(cert: Path, key: Path):
    server = _CountingServer(("127.0.0.1", 0), _Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def settled_accepts(server, minimum: int = 1) -> int:
    """서버 스레드가 접속을 다 센 뒤의 접속 시도 수. 클라이언트는 서버가 접속을 세기 전에 실패를 돌려줄 수 있어
    최소 minimum 번을 기다린 다음 잠깐 더 기다려 늦게 오는 재시도가 없는지 본다."""
    deadline = time.monotonic() + 3
    while server.accepts < minimum and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.2)
    return server.accepts


def pinned_verify(tmp_path: Path, pinned_cert: Path, port: int) -> ssl.SSLContext:
    """certs/pinned/ 폴더에 고정할 인증서 하나만 두고, 운영 경로(DeviceApp._tls_verify)로 SSLContext를 얻는다."""
    folder = tmp_path / "certs" / "pinned"
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.iterdir():
        old.unlink()
    shutil.copy(pinned_cert, folder / "server.pem")
    app = DeviceApp(tls_config(tmp_path, f"https://127.0.0.1:{port}", "certs/pinned/"), core=FakeCore())
    return app._tls_verify()


def make_client(port: int, verify, sleeps: list[float]) -> ServerApiClient:
    return ServerApiClient(f"https://127.0.0.1:{port}", token_provider=lambda: "tok", verify=verify,
                           sleep=sleeps.append)


def unused_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ---------------------------------------------------------------- 고정한 인증서


def test_고정한_인증서면_접속된다(tmp_path):
    cert, key = make_cert(tmp_path / "srv", "server")
    with https_server(cert, key) as server:
        client = make_client(server.server_address[1], pinned_verify(tmp_path, cert, server.server_address[1]), [])
        try:
            assert client.heartbeat(db_version=1).server_db_version == 7
        finally:
            client.close()


@pytest.mark.parametrize("label, kwargs", [
    ("openssl 기본(CA 미지정)", {}),
    ("CA:TRUE", {"ca": True}),
    ("CA:FALSE 리프", {"ca": False}),
    ("ECDSA P-256", {"key_args": ("-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1")}),
    ("IP+DNS SAN", {"san": "IP:127.0.0.1,DNS:server.local"}),
])
def test_발급_형태가_달라도_고정_검증을_통과한다(tmp_path, label, kwargs):
    cert, key = make_cert(tmp_path / "srv", "server", **kwargs)
    with https_server(cert, key) as server:
        port = server.server_address[1]
        client = make_client(port, pinned_verify(tmp_path, cert, port), [])
        try:
            assert client.heartbeat(db_version=1).server_db_version == 7, label
        finally:
            client.close()


# ---------------------------------------------------------------- 거절되는 경우(재시도 없음)


def assert_rejected_once(server, port, verify, call):
    sleeps: list[float] = []
    client = make_client(port, verify, sleeps)
    try:
        with pytest.raises(ServerUnreachable) as caught:
            call(client)
    finally:
        client.close()
    assert caught.value.tls_failure is True and caught.value.never_sent is True
    assert tls_problem(caught.value) == TLS_VERIFY_NOTE
    assert settled_accepts(server) == 1 and sleeps == [], "TLS 검증 실패는 재시도하지 않는다"


@pytest.mark.parametrize("call", [
    lambda c: c.heartbeat(db_version=1),            # 재시도 없는 API
    lambda c: c.download_rule_bundle(1),            # 재시도 정책이 있는 API(RETRY_IDEMPOTENT)
    lambda c: c.submit_query("질문", "cid-1"),       # 재시도 정책이 있는 API(RETRY_QUERY_SUBMIT)
])
def test_다른_인증서를_고정하면_거절되고_재시도하지_않는다(tmp_path, call):
    server_cert, server_key = make_cert(tmp_path / "srv", "server")
    other_cert, _ = make_cert(tmp_path / "other", "other")
    with https_server(server_cert, server_key) as server:
        port = server.server_address[1]
        assert_rejected_once(server, port, pinned_verify(tmp_path, other_cert, port), call)


def test_같은_키로_재발급한_인증서도_옛_인증서를_고정했으면_거절된다(tmp_path):
    old_cert, key = make_cert(tmp_path / "old", "server")
    new_cert, _ = make_cert(tmp_path / "new", "server", key_file=key)
    assert old_cert.read_bytes() != new_cert.read_bytes()
    with https_server(new_cert, key) as server:
        port = server.server_address[1]
        assert_rejected_once(server, port, pinned_verify(tmp_path, old_cert, port), lambda c: c.download_rule_bundle(1))
    with https_server(new_cert, key) as server:   # 새 인증서를 고정하면 접속된다
        port = server.server_address[1]
        client = make_client(port, pinned_verify(tmp_path, new_cert, port), [])
        try:
            assert client.heartbeat(db_version=1).server_db_version == 7
        finally:
            client.close()


@pytest.mark.parametrize("label, san", [("SAN 없음(CN만)", None), ("DNS SAN만", "DNS:server.local")])
def test_접속_IP가_SAN에_없으면_거절된다(tmp_path, label, san):
    cert, key = make_cert(tmp_path / "srv", "server", san=san)
    with https_server(cert, key) as server:
        port = server.server_address[1]
        assert_rejected_once(server, port, pinned_verify(tmp_path, cert, port), lambda c: c.download_rule_bundle(1))


def make_expired_cert(folder: Path, name: str) -> tuple[Path, Path]:
    """만료된 자체 서명 인증서(SAN IP:127.0.0.1)와 키. openssl 3.0(Pi)의 `req`는 -not_before·-not_after를 받지 못해
    cryptography로 만든다(ISS-199). cryptography는 dev/requirements.txt에 있다."""
    pytest.importorskip("cryptography")
    import datetime
    import ipaddress

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    folder.mkdir(parents=True, exist_ok=True)
    cert, key = folder / f"{name}.pem", folder / f"{name}.key"
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject).issuer_name(subject)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(datetime.datetime(2020, 1, 1, tzinfo=datetime.timezone.utc))
        .not_valid_after(datetime.datetime(2020, 1, 2, tzinfo=datetime.timezone.utc))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
        .sign(private_key, hashes.SHA256())
    )
    cert.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key.write_bytes(private_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                              serialization.NoEncryption()))
    return cert, key


def test_만료된_인증서는_거절된다(tmp_path):
    cert, key = make_expired_cert(tmp_path / "srv", "server")
    with https_server(cert, key) as server:
        port = server.server_address[1]
        assert_rejected_once(server, port, pinned_verify(tmp_path, cert, port), lambda c: c.download_rule_bundle(1))


# ---------------------------------------------------------------- 대조: 연결 거부는 재시도한다


def test_연결_거부는_재시도한다(tmp_path):
    cert, _ = make_cert(tmp_path / "srv", "server")
    port = unused_port()
    sleeps: list[float] = []
    client = make_client(port, pinned_verify(tmp_path, cert, port), sleeps)
    try:
        with pytest.raises(ServerUnreachable) as caught:
            client.download_rule_bundle(1)
    finally:
        client.close()
    assert caught.value.tls_failure is False and tls_problem(caught.value) is None
    assert sleeps == [1.0, 2.0]


# ---------------------------------------------------------------- A-03 발급 스크립트(ISS-144)

CERT_SCRIPT = Path(__file__).resolve().parents[3] / "deploy" / "server" / "scripts" / "generate-self-signed-cert.sh"


def _bash() -> str:
    bash = shutil.which("bash")
    if bash is None or "system32" in bash.lower().replace("\\", "/"):
        pytest.skip("bash가 필요합니다(Windows의 WSL bash는 쓰지 않습니다)")
    return bash


def run_cert_script(tmp_path: Path, address: str) -> tuple[Path, Path, subprocess.CompletedProcess]:
    """실제 발급 스크립트를 돌려 (서버 인증서, 고정용 인증서, 실행 결과)를 돌려준다."""
    server_dir, pinned_dir = tmp_path / "script" / "server", tmp_path / "script" / "pinned"
    env = {**os.environ, "SERVER_ADDRESS": address,
           "SERVER_CERT_DIR": server_dir.as_posix(), "PINNED_CERT_DIR": pinned_dir.as_posix(),
           "MSYS_NO_PATHCONV": "1", "MSYS2_ARG_CONV_EXCL": "*"}   # Git Bash가 -subj "/CN=…"를 경로로 바꾸지 않게
    result = subprocess.run([_bash(), CERT_SCRIPT.as_posix()], env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
                            check=True)
    return server_dir / "server.crt", pinned_dir / "server.crt", result


def test_발급_스크립트로_만든_IP_인증서를_단말기가_고정해_접속한다(tmp_path):
    crt, pinned, result = run_cert_script(tmp_path, "127.0.0.1")
    assert "IP Address:127.0.0.1" in result.stdout   # 스크립트가 SAN을 보여 준다
    with https_server(crt, crt.with_suffix(".key")) as server:
        port = server.server_address[1]
        client = make_client(port, pinned_verify(tmp_path, pinned, port), [])
        try:
            assert client.heartbeat(db_version=1).server_db_version == 7
        finally:
            client.close()


def test_이름으로_만든_인증서는_IP_접속을_거절한다(tmp_path):
    crt, pinned, result = run_cert_script(tmp_path, "server.local")
    assert "DNS:server.local" in result.stdout and "IP Address" not in result.stdout
    with https_server(crt, crt.with_suffix(".key")) as server:
        port = server.server_address[1]
        assert_rejected_once(server, port, pinned_verify(tmp_path, pinned, port),
                             lambda client: client.heartbeat(db_version=1))


def test_발급_스크립트는_python3_없이도_IP를_판별한다():
    """python3로 판별하면 python3가 없을 때 오류 없이 DNS:<IP> 인증서가 만들어져 단말기가 반드시 거절한다."""
    lines = [l for l in CERT_SCRIPT.read_text(encoding="utf-8").splitlines() if not l.lstrip().startswith("#")]
    assert not any("python" in l for l in lines)   # 주석 밖에서는 python을 부르지 않는다


@pytest.mark.skipif(os.name != "posix", reason="POSIX 파일 권한")
def test_발급_스크립트는_키를_0600으로_두고_고정용_인증서를_그대로_복사한다(tmp_path):
    crt, pinned, _ = run_cert_script(tmp_path, "127.0.0.1")
    assert crt.with_suffix(".key").stat().st_mode & 0o777 == 0o600
    assert pinned.read_bytes() == crt.read_bytes()
