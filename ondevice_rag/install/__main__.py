"""설치 도우미 명령. 셸 진입점(deploy/server/linux·windows, deploy/device)이 Python 3.11~3.14를 찾은 뒤 부른다.
패키지 잠금 파일은 패키지를 설치할 Python(.venv)의 판에 맞는 것을 고른다(common.install_series, package_lock).

    python -m ondevice_rag.install server-install [--extra-address 주소 ...] [--yes]
    python -m ondevice_rag.install server-download [--yes]
    python -m ondevice_rag.install server-start
    python -m ondevice_rag.install server-show-connection
    python -m ondevice_rag.install device-install [--server 주소[:포트]] [--cert 인증서.crt] [--yes]
    python -m ondevice_rag.install device-download [--yes]
    python -m ondevice_rag.install device-start

종료 코드: 0 성공, 1 설치 문제(메시지 참고), 2 사용자가 끝냄, 130 Ctrl+C.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

from ondevice_rag.install.common import PROJECT_ROOT, PYTHON_RANGE, SUPPORTED_PYTHONS, UI, InstallError, UserQuit


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m ondevice_rag.install", description="서버·단말기 설치 도우미")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("server-install", "server-download", "server-start", "server-show-connection",
                 "device-install", "device-download", "device-start"):
        command = sub.add_parser(name)
        command.add_argument("--yes", action="store_true", help="묻는 말에 모두 '예'(무인 실행)")
        if name == "server-install":
            command.add_argument("--extra-address", action="append", default=[],
                                 help="인증서에 더 넣을 주소(예: 가상머신 NAT에서 이 PC를 부르는 10.0.2.2). 여러 번 줄 수 있음")
        if name == "device-install":
            command.add_argument("--server", help="서버 주소, 또는 주소:포트")
            command.add_argument("--cert", type=Path, help="서버에서 받아 온 인증서 파일(certs/server/server.crt)")
    return parser


def main(argv: list[str] | None = None, root: Path = PROJECT_ROOT) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    if sys.version_info[:2] not in SUPPORTED_PYTHONS:
        print(f"Python {PYTHON_RANGE}이 필요합니다(지금 {sys.version.split()[0]}). 패키지 잠금 파일이 이 판들용만 있습니다.")
        return 1
    args = build_parser().parse_args(argv)
    ui = UI(assume_yes=args.yes)
    try:
        if args.command.startswith("server-"):
            from ondevice_rag.install.server import Server
            server = Server(root, ui)
            if args.command == "server-install":
                return server.install(args.extra_address)
            if args.command == "server-download":
                server.download_only()
                return 0
            if args.command == "server-start":
                return server.start()
            ui.say(server.show_connection())
            return 0
        from ondevice_rag.install.device import Device
        device = Device(root, ui)
        if args.command == "device-install":
            return device.install(args.server, args.cert)
        if args.command == "device-download":
            device.download_only()
            return 0
        return device.start()
    except UserQuit:
        ui.say("\n끝냈습니다. 설치 파일을 다시 실행하면 확인부터 이어서 합니다.")
        return 2
    except InstallError as error:
        ui.say(f"\n[중단] {error}")
        return 1
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        ui.say(f"\n[중단] {type(error).__name__}: {error}\n설치 파일을 다시 실행하면 확인부터 이어서 합니다.")
        return 1
    except KeyboardInterrupt:
        ui.say("\n중단했습니다(Ctrl+C).")
        return 130


if __name__ == "__main__":
    sys.exit(main())
