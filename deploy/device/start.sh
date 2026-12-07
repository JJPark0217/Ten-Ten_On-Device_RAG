#!/usr/bin/env bash
# 단말기 App 손으로 시작(서비스로 등록했다면 systemctl을 씁니다: pi-setup.md 1-1절). 끝내려면 Ctrl+C.
# 안내: deploy/device/INSTALL.md. 서버와 단말기를 같은 폴더에 두지 마세요.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck source=../lib/python.sh
. "$ROOT/deploy/lib/python.sh"
click_launch "${BASH_SOURCE[0]}" "$@"
ensure_python "$ROOT" "$@"
cd "$ROOT"
run_last "$PY" -m ondevice_rag.install device-start "$@"
