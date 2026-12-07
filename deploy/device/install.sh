#!/usr/bin/env bash
# 단말기 설치(Raspberry Pi OS 64bit, 또는 가상머신의 Linux): 사전 설치 확인 → 분류기 → 서버 연결 → 설정.
# 안내: deploy/device/INSTALL.md. 서버와 단말기를 같은 폴더에 두지 마세요.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck source=../lib/python.sh
. "$ROOT/deploy/lib/python.sh"
click_launch "${BASH_SOURCE[0]}" "$@"
ensure_python "$ROOT" "$@"
cd "$ROOT"
run_last "$PY" -m ondevice_rag.install device-install "$@"
