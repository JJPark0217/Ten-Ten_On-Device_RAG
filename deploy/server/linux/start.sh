#!/usr/bin/env bash
# 서버 시작(Linux). Ollama가 꺼져 있으면 함께 켭니다. 끝내려면 Ctrl+C.
# 안내: deploy/server/INSTALL.md. 서버와 단말기를 같은 폴더에 두지 마세요.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
# shellcheck source=../../lib/python.sh
. "$ROOT/deploy/lib/python.sh"
click_launch "${BASH_SOURCE[0]}" "$@"
ensure_python "$ROOT" "$@"
cd "$ROOT"
run_last "$PY" -m ondevice_rag.install server-start "$@"
