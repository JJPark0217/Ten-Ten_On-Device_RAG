#!/usr/bin/env bash
# 서버 사전 설치 항목 내려받기(Linux x86_64, 인터넷 필요). 받기 전에 크기와 필요한 공간을 보여 주고 묻습니다.
# 안내: deploy/server/INSTALL.md. 서버와 단말기를 같은 폴더에 두지 마세요.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
# shellcheck source=../../lib/python.sh
. "$ROOT/deploy/lib/python.sh"
click_launch "${BASH_SOURCE[0]}" "$@"
ensure_python "$ROOT" "$@"
cd "$ROOT"
run_last "$PY" -m ondevice_rag.install server-download "$@"
