#!/usr/bin/env bash
# 단말기 키오스크 화면 자동 실행 (체크리스트 R-14, 옵션은 R-19, 화면은 R-05).
#
# 데스크톱 자동 로그인 뒤 Chromium을 키오스크(전체 화면, 주소창 없음)로 열어 단말기 App의 로컬 화면
# http://127.0.0.1:<device.ui_port>/ 를 띄운다. 단말기 App(웹 서버)은 따로 실행되어 있어야 한다
# (systemd 서비스 R-13). 이 스크립트는 화면이 응답할 때까지 기다린 뒤 브라우저를 열고, 브라우저가
# 꺼지면 다시 연다.
#
# 등록 예(labwc): ~/.config/labwc/autostart 에 한 줄
#     ONDEVICE_RAG_PYTHON=/opt/ondevice-rag/.venv/bin/python /opt/ondevice-rag/deploy/device/kiosk/start-kiosk.sh >>/tmp/start-kiosk.log 2>&1 &
# 자세한 절차는 deploy/device/pi-setup.md 3절.
#
# 환경 변수(모두 생략 가능):
#   ONDEVICE_RAG_UI_PORT        화면 포트. 없으면 설정(config.yaml + config.local.yaml)의 device.ui_port
#   ONDEVICE_RAG_CONFIG_DIR     설정 폴더. 기본은 저장소의 config/
#   ONDEVICE_RAG_PYTHON         설정을 읽을 Python. 기본 python3 (가상 환경이면 그 python 경로)
#   ONDEVICE_RAG_KIOSK_BROWSER  브라우저 실행 파일. 기본은 chromium-browser, chromium 순으로 찾는다
#   ONDEVICE_RAG_KIOSK_PROFILE  브라우저 프로필 폴더. 기본 ~/.local/state/ondevice-rag/kiosk-profile
#   ONDEVICE_RAG_KIOSK_WAIT_S   화면이 응답할 때까지 기다릴 최대 초. 기본 300, 0이면 기다리지 않는다
#   ONDEVICE_RAG_KIOSK_IME=1    Pi OS 입력기(fcitx5)를 쓸 때만. Wayland 입력기 옵션을 더한다(ISS-106)
#   ONDEVICE_RAG_KIOSK_DRY_RUN=1  실행하지 않고 브라우저 명령만 한 줄에 하나씩 출력한다(시험용)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../../.." && pwd)"
CONFIG_DIR="${ONDEVICE_RAG_CONFIG_DIR:-$PROJECT_ROOT/config}"
PYTHON="${ONDEVICE_RAG_PYTHON:-python3}"
PROFILE_DIR="${ONDEVICE_RAG_KIOSK_PROFILE:-${XDG_STATE_HOME:-$HOME/.local/state}/ondevice-rag/kiosk-profile}"
WAIT_S="${ONDEVICE_RAG_KIOSK_WAIT_S:-300}"
DRY_RUN="${ONDEVICE_RAG_KIOSK_DRY_RUN:-0}"

log() { echo "start-kiosk: $*" >&2; }
fail() { log "$*"; exit 1; }

# 화면 포트: 환경 변수가 먼저, 없으면 앱과 같은 설정 로더(ragcore.config.load_config)로 읽는다
read_port() {
  if [ -n "${ONDEVICE_RAG_UI_PORT:-}" ]; then
    printf '%s\n' "$ONDEVICE_RAG_UI_PORT"
    return 0
  fi
  PYTHONPATH="$PROJECT_ROOT${PYTHONPATH:+:$PYTHONPATH}" "$PYTHON" - "$CONFIG_DIR" <<'PY'
import sys
from ondevice_rag.ragcore.config import load_config
port = (load_config(sys.argv[1]).get("device") or {}).get("ui_port")
print(port if isinstance(port, int) and not isinstance(port, bool) else "")   # 앱(D-40)처럼 정수만 받는다
PY
}

find_browser() {
  if [ -n "${ONDEVICE_RAG_KIOSK_BROWSER:-}" ]; then
    printf '%s\n' "$ONDEVICE_RAG_KIOSK_BROWSER"
    return 0
  fi
  local name
  for name in chromium-browser chromium; do   # Pi OS 판에 따라 이름이 다르다
    if command -v "$name" >/dev/null 2>&1; then
      printf '%s\n' "$name"
      return 0
    fi
  done
  return 1
}

server_up() {
  if command -v curl >/dev/null 2>&1; then
    curl -fs -o /dev/null --max-time 2 "$1"
  else
    "$PYTHON" -c 'import sys, urllib.request; urllib.request.urlopen(sys.argv[1], timeout=2)' "$1" >/dev/null 2>&1
  fi
}

wait_for_server() {
  local url="$1" started=$SECONDS
  [ "$WAIT_S" -gt 0 ] || return 0
  until server_up "$url"; do
    if [ $((SECONDS - started)) -ge "$WAIT_S" ]; then   # 확인 한 번이 2초까지 걸리므로 횟수가 아니라 실제 시간으로 잰다
      log "${WAIT_S}초 동안 화면($url)이 응답하지 않았습니다. 단말기 App이 실행 중인지 확인하세요. 브라우저는 엽니다"
      return 0
    fi
    sleep 1
  done
}

# 전원이 갑자기 꺼진 뒤 Chromium이 '페이지 복구' 안내를 띄우지 않게 지난 종료를 정상으로 고친다
mark_clean_exit() {
  local prefs="$PROFILE_DIR/Default/Preferences"
  [ -f "$prefs" ] || return 0
  sed -i -e 's/"exited_cleanly":false/"exited_cleanly":true/' -e 's/"exit_type":"[^"]*"/"exit_type":"Normal"/' "$prefs" || true
}

port="$(read_port)" || fail "설정에서 device.ui_port를 읽지 못했습니다($CONFIG_DIR). ONDEVICE_RAG_PYTHON에 가상 환경의 python을 지정했는지 확인하세요"
case "$port" in
  ''|*[!0-9]*) fail "화면 포트(device.ui_port)가 없거나 숫자가 아닙니다: '${port}'. config.local.yaml에 적거나 ONDEVICE_RAG_UI_PORT로 지정하세요" ;;
esac
# 아주 긴 수는 셸 정수 비교가 넘쳐 범위 검사를 빠져나가므로 자릿수부터 본다. 08080 같은 앞자리 0은 10진수로 읽는다
if [ "${#port}" -gt 5 ] || [ $((10#$port)) -lt 1 ] || [ $((10#$port)) -gt 65535 ]; then
  fail "화면 포트가 범위(1~65535)를 벗어났습니다: $port"
fi
port=$((10#$port))
case "$WAIT_S" in
  ''|*[!0-9]*) fail "ONDEVICE_RAG_KIOSK_WAIT_S는 0 이상의 정수여야 합니다: '${WAIT_S}'" ;;
esac
[ "${#WAIT_S}" -le 6 ] || fail "ONDEVICE_RAG_KIOSK_WAIT_S가 너무 큽니다: $WAIT_S"
WAIT_S=$((10#$WAIT_S))

URL="http://127.0.0.1:${port}/"
browser="$(find_browser)" || fail "Chromium을 찾지 못했습니다(chromium-browser, chromium). ONDEVICE_RAG_KIOSK_BROWSER로 지정하세요"

flags=(
  --kiosk                              # 전체 화면, 주소창·탭 없음
  --noerrdialogs
  --disable-infobars
  --no-first-run
  # 번역 안내 막대를 띄우지 않고(Translate), 옆으로 쓸어서 뒤로 가기를 끈다(OverscrollHistoryNavigation, R-19·ISS-105).
  # --disable-features는 여러 번 주면 마지막 것만 먹으므로 한 번에 쉼표로 넣는다.
  # 예전 스위치 --overscroll-history-navigation=0은 지금 Chromium에 없어 효과가 없다
  --disable-features=Translate,OverscrollHistoryNavigation
  --password-store=basic               # 자동 로그인 뒤 키링 잠금 해제 창을 띄우지 않는다
  --disable-pinch                      # 두 손가락 확대 끄기(가상 키보드의 두 손가락 입력과 겹치지 않게)
  "--user-data-dir=$PROFILE_DIR"
)
if [ -n "${WAYLAND_DISPLAY:-}" ]; then
  flags+=(--ozone-platform=wayland)
  if [ "${ONDEVICE_RAG_KIOSK_IME:-0}" = "1" ]; then
    flags+=(--enable-wayland-ime --wayland-text-input-version=3)
  fi
elif [ "${ONDEVICE_RAG_KIOSK_IME:-0}" = "1" ]; then
  log "ONDEVICE_RAG_KIOSK_IME=1은 Wayland에서만 씁니다. 입력기 옵션을 넣지 않습니다"
fi

if [ "$DRY_RUN" = "1" ]; then
  printf '%s\n' "$browser" "${flags[@]}" "$URL"
  exit 0
fi

mkdir -p "$PROFILE_DIR"
# 같은 프로필로 두 개가 돌면 두 번째 Chromium이 첫 창에 주소만 넘기고 끝나 3초마다 창이 늘어나므로 하나만 돌게 한다
if command -v flock >/dev/null 2>&1; then
  exec 9>"$PROFILE_DIR/.start-kiosk.lock"
  flock -n 9 || fail "이미 실행 중입니다(잠금: $PROFILE_DIR/.start-kiosk.lock)"
fi
log "화면 $URL 을 기다립니다"
wait_for_server "$URL"
while :; do
  mark_clean_exit
  log "$browser 를 키오스크로 엽니다: $URL"
  # 브라우저 자체 출력은 버린다(켜져 있는 동안 로그가 끝없이 커지지 않게). 이 스크립트의 줄만 로그에 남는다
  "$browser" "${flags[@]}" "$URL" >/dev/null 2>&1 || log "브라우저가 오류로 끝났습니다(종료 코드 $?)"
  log "3초 뒤 브라우저를 다시 엽니다"
  sleep 3
done
