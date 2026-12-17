#!/usr/bin/env bash
# 서버 설치(Linux x86_64): 사전 설치 확인 → 인증서·설정·분류기 → 방화벽 → 접속 정보 표시.
# 안내: deploy/server/INSTALL.md. 서버와 단말기를 같은 폴더에 두지 마세요.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
# shellcheck source=../../lib/python.sh
. "$ROOT/deploy/lib/python.sh"
click_launch "${BASH_SOURCE[0]}" "$@"
ensure_python "$ROOT" "$@"
cd "$ROOT"
run_last "$PY" -m ondevice_rag.install server-install "$@"
