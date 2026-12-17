"""서버 자체 서명 인증서 만들기·읽기 (A-03). 서버 가상 환경의 cryptography로 돈다(Windows에는 openssl이 없어서).

    python -m ondevice_rag.install.certgen make --dir certs/server --dns 이름 ... --ip 192.0.2.10 ...
    python -m ondevice_rag.install.certgen show --cert certs/server/server.crt      # SAN을 JSON으로 출력

deploy/server/scripts/generate-self-signed-cert.sh(openssl, SAN 하나)와 같은 형태(RSA 3072, SHA-256, 3650일,
basicConstraints CA:TRUE critical)에 SAN을 여러 개 넣는다. 서버의 여러 IP·이름 어느 것으로 접속해도 단말기의 고정 검증
(호스트 이름 확인 포함)이 통과하게 하려는 것이다. 단말기는 이 인증서 파일 하나만 신뢰한다(A-05).
"""
from __future__ import annotations

import argparse
import datetime as dt
import ipaddress
import json
import os
import sys
from pathlib import Path


def make(cert_dir: Path, dns_names: list[str], ip_addresses: list[str], days: int = 3650) -> tuple[Path, Path]:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    if not dns_names and not ip_addresses:
        raise ValueError("SAN에 넣을 이름이나 IP가 하나는 있어야 합니다")
    key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    common_name = (dns_names or ip_addresses)[0]
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    san = [x509.DNSName(name) for name in dns_names] + [x509.IPAddress(ipaddress.ip_address(ip)) for ip in ip_addresses]
    now = dt.datetime.now(dt.timezone.utc)
    builder = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=365))   # 시계가 늦은 단말기(RTC 없는 Pi 등)에서도 "아직 유효하지 않음"이 안 나게
        .not_valid_after(now + dt.timedelta(days=days))
        .add_extension(x509.SubjectAlternativeName(san), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False, key_encipherment=True,
                                     data_encipherment=False, key_agreement=False, key_cert_sign=True, crl_sign=False,
                                     encipher_only=False, decipher_only=False), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(key.public_key()), critical=False)
    )
    cert = builder.sign(key, hashes.SHA256())
    cert_dir.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(cert_dir, 0o700)
    key_path, cert_path = cert_dir / "server.key", cert_dir / "server.crt"
    key_bytes = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                  serialization.NoEncryption())
    fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(key_bytes)
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    if os.name != "nt":
        os.chmod(key_path, 0o600)
        os.chmod(cert_path, 0o644)
    return cert_path, key_path


def show(cert_path: Path) -> dict[str, list[str]]:
    from cryptography import x509

    cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
    try:
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except x509.ExtensionNotFound:
        return {"dns": [], "ip": []}
    return {"dns": san.get_values_for_type(x509.DNSName),
            "ip": [str(ip) for ip in san.get_values_for_type(x509.IPAddress)],
            "not_after": cert.not_valid_after_utc.isoformat()}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    make_parser = sub.add_parser("make")
    make_parser.add_argument("--dir", type=Path, required=True)
    make_parser.add_argument("--dns", action="append", default=[])
    make_parser.add_argument("--ip", action="append", default=[])
    make_parser.add_argument("--days", type=int, default=3650)
    show_parser = sub.add_parser("show")
    show_parser.add_argument("--cert", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == "make":
        cert_path, key_path = make(args.dir, args.dns, args.ip, args.days)
        print(json.dumps({"cert": str(cert_path), "key": str(key_path)}))
    else:
        print(json.dumps(show(args.cert)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
