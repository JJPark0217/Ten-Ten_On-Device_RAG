# shellcheck shell=bash
# 설치 파일이 함께 쓰는 Python 찾기·내려받기와 더블클릭 실행(서버 Linux, 단말기). 진입 스크립트가 source한 뒤
# click_launch, ensure_python을 부르고, 마지막에 exec 대신 run_last로 설치 도우미를 실행한다.
#
# Python 3.11~3.14 중 venv(ensurepip)를 쓸 수 있는 것을 찾는다. 이 폴더에 받아 둔 것(.prereq/python), python3,
# python3.11~python3.14 순서다. 패키지 잠금 파일이 판마다 따로 있어(deploy/*/locks/<플랫폼>-py3XX.txt) 설치 도우미가
# .venv의 판에 맞는 것을 고른다. 3.10 이하와 3.15 이상은 쓰지 않는다. 없으면 멈추지 않고 [R] 다시 확인 / [D] 내려받기 /
# [Q] 끝내기를 고르게 한다. [D]로 받는 Python은 python-build-standalone 3.11.18이다. 주소·SHA-256·크기는 deploy/install-manifest.json의 python 항목과
# 같아야 한다(dev/tests/install/test_install_scripts.py가 맞춰 본다).

ASSUME_YES=0

python_asset() {
  case "$(uname -m)" in
    x86_64|amd64)
      PY_URL="https://github.com/astral-sh/python-build-standalone/releases/download/20261201/cpython-3.11.18%2B20261201-x86_64-unknown-linux-gnu-install_only.tar.gz"
      PY_SHA="5d3be3d499b5b68b95f06e310a1d79fddaad5012b0b657f292e649bda355b749"
      PY_DL=49285206
      PY_UNPACKED=153598464
      ;;
    aarch64|arm64)
      PY_URL="https://github.com/astral-sh/python-build-standalone/releases/download/20261201/cpython-3.11.18%2B20261201-aarch64-unknown-linux-gnu-install_only.tar.gz"
      PY_SHA="31f663075b70b09f97363be3caa84dee1fc394735188f9db476355fe5fada6a9"
      PY_DL=49509723
      PY_UNPACKED=157026304
      ;;
    *) return 1 ;;
  esac
}

py_ok() {
  "$1" -c 'import sys, venv, ensurepip; sys.exit(0 if (3, 11) <= sys.version_info[:2] <= (3, 14) else 1)' >/dev/null 2>&1
}

find_python() {
  local root="$1" cand path
  for cand in "$root/.prereq/python/bin/python3" python3 python3.11 python3.12 python3.13 python3.14; do
    path="$(command -v "$cand" 2>/dev/null || true)"
    [ -z "$path" ] && [ -x "$cand" ] && path="$cand"
    if [ -n "$path" ] && py_ok "$path"; then
      PY="$path"
      return 0
    fi
  done
  return 1
}

# 크기 표시는 설치 도우미(ondevice_rag/install/common.py의 fmt_bytes)와 같은 모양이다: GB·MB는 10의 거듭제곱,
# 괄호 안은 쉼표를 넣은 정확한 바이트 수. 쉼표 넣기와 단위 고르기는 bash에서 하고(mawk의 %d는 2^31을 넘으면
# 잘릴 수 있다) awk는 나눗셈 한 번만 찍는다.
bytes_text() {
  local n="$1" digits="$1" grouped="" fmt div
  while [ "${#digits}" -gt 3 ]; do
    grouped=",${digits:${#digits}-3}$grouped"
    digits="${digits:0:${#digits}-3}"
  done
  grouped="$digits$grouped"
  if [ "$n" -ge 1000000000 ]; then fmt="%.2fGB"; div=1000000000
  elif [ "$n" -ge 1000000 ]; then fmt="%.1fMB"; div=1000000
  elif [ "$n" -ge 1000 ]; then fmt="%.1fKB"; div=1000
  else
    printf '%sB (%s바이트)' "$n" "$grouped"
    return 0
  fi
  awk -v n="$n" -v d="$div" -v f="$fmt" 'BEGIN { printf f, n / d }'
  printf ' (%s바이트)' "$grouped"
}

# 남은 공간(바이트). Python 쪽 shutil.disk_usage().free와 같은 값이다. --output을 써서 파일 시스템 이름에 공백이
# 있어도 칸이 밀리지 않게 하고, 읽지 못하면(오래된 df 등) "알 수 없음"으로 둔다.
free_space_text() {
  local free
  free="$(df -B1 --output=avail "$1" 2>/dev/null | awk 'NR == 2 { print $1 }')" || free=""
  case "$free" in
    ''|*[!0-9]*) printf '%s' "알 수 없음" ;;
    *) bytes_text "$free" ;;
  esac
}

download_python() {
  local root="$1" dl file answer
  if ! python_asset; then
    echo "  이 CPU($(uname -m))용 Python 내려받기는 없습니다. 배포판 패키지로 Python 3.11~3.14를 설치하세요."
    return 1
  fi
  echo "  받을 항목: Python 3.11.18 (python-build-standalone, 이 폴더의 .prereq/python에 설치)"
  echo "    받는 크기(압축 파일): $(bytes_text "$PY_DL")"
  echo "    필요한 공간(압축 파일 + 압축 해제): $(bytes_text $((PY_DL + PY_UNPACKED)))"
  echo "    남은 공간: $(free_space_text "$root")"
  if [ "$ASSUME_YES" = 1 ]; then
    answer=y
  else
    read -r -p "내려받을까요? [y/N] " answer || return 1
  fi
  case "$answer" in y|Y|yes|예) ;; *) echo "  받지 않았습니다."; return 1 ;; esac
  command -v curl >/dev/null || { echo "  curl이 필요합니다(sudo apt install -y curl)."; return 1; }
  dl="$root/.prereq/downloads"
  file="$dl/python-3.11.18.tar.gz"
  mkdir -p "$dl"
  if ! { [ -f "$file" ] && echo "$PY_SHA  $file" | sha256sum -c --status; }; then
    curl -fL --retry 3 -o "$file" "$PY_URL" || { echo "  받지 못했습니다(인터넷 연결 확인)."; return 1; }
  fi
  if ! echo "$PY_SHA  $file" | sha256sum -c --status; then
    rm -f "$file"
    echo "  받은 파일의 해시가 목록과 다릅니다. 지웠습니다. 다시 실행해 보세요."
    return 1
  fi
  rm -rf "$root/.prereq/python"
  tar -xzf "$file" -C "$root/.prereq" || { echo "  압축을 풀지 못했습니다."; return 1; }
  rm -f "$file"
  echo "  [확인] Python 3.11.18을 $root/.prereq/python에 설치했습니다."
}

ensure_python() {
  local root="$1" choice arg
  shift
  for arg in "$@"; do
    [ "$arg" = "--yes" ] && ASSUME_YES=1
  done
  while ! find_python "$root"; do
    echo "Python 3.11~3.14(venv 포함)를 찾지 못했습니다. 3.10 이하와 3.15 이상은 쓰지 않습니다(패키지 잠금 파일이 3.11~3.14용)."
    echo "  설치 방법: Raspberry Pi OS·Debian 12·13, Ubuntu 24.04는 'sudo apt install -y python3 python3-venv',"
    echo "            Python이 3.10 이하인 배포판(Ubuntu 22.04 등)은 아래 [D]로 이 폴더 안에 Python 3.11을 받습니다."
    echo "  [R] 다시 확인 (설치한 뒤 누르면 그대로 이어서 진행)"
    echo "  [D] 지금 내려받기 (인터넷 필요, 받기 전에 용량을 보여 주고 다시 묻습니다)"
    echo "  [Q] 끝내기"
    if [ "$ASSUME_YES" = 1 ]; then
      download_python "$root" || exit 1
      continue
    fi
    read -r -p "고르세요 (R/D/Q): " choice || exit 2
    case "$choice" in
      d|D) download_python "$root" || true ;;
      q|Q) exit 2 ;;
      *) ;;
    esac
  done
  export PYTHONUTF8=1
}
# ---------------------------------------------------------------- 파일 관리자에서 더블클릭으로 실행할 때
# - 터미널 없이 실행되면(파일 관리자의 '실행'·'프로그램으로 실행': 표준 입력이 /dev/null이거나 닫혀 있고 출력도 터미널이 아님)
#   질문에 답할 수 없으므로 터미널 창을 열어 같은 스크립트를 다시 실행한다. 답을 파이프·파일로 넘기는 실행, 화면이 없는 곳(SSH 등),
#   --yes는 그대로 둔다. 화면이 있는 곳에서 창 없이 돌릴 때(nohup 등)는 TENTEN_IN_TERMINAL=1을 주면 다시 열지 않는다.
#   (알려진 한계: 터미널에서 띄운 파일 관리자로 실행하면 출력이 그 터미널이라 새 창을 열지 않는다.)
# - 셸에서 친 명령이 아니면(파일 관리자의 '터미널에서 실행'처럼 터미널 창이 스크립트를 바로 실행한 경우, 위에서 다시 실행한 경우)
#   끝날 때 창이 바로 닫히지 않게 Enter를 기다린다(Windows의 .cmd 끝의 pause와 같음).
HOLD_WINDOW=0

shell_quote() {
  printf "'%s'" "${1//\'/\'\\\'\'}"
}

# 터미널을 실행해 본다. 창을 열었으면 이 실행을 끝내고(설치는 새 창에서 진행), 열지 못했으면(화면 연결 실패 등) 돌아와
# 다음 후보를 쓴다. 창이 닫힐 때까지 기다렸다가 설치의 끝 코드(Q로 끝내면 2 등)를 그대로 돌려주는 터미널도 있어, 끝 코드만으로는
# 판단하지 않는다. 미리 만든 표시 파일을 새 창의 설치 파일이 시작하자마자 지우므로, 지워졌으면 창을 연 것이다.
try_terminal() {
  local status=0
  "$@" || status=$?
  if [ "$status" != 0 ] && [ -n "$TENTEN_LAUNCH_MARK" ] && [ -e "$TENTEN_LAUNCH_MARK" ]; then
    sleep 1                                               # 창은 열렸는데 아직 시작하지 않았을 수 있다
  fi
  if [ "$status" = 0 ] || { [ -n "$TENTEN_LAUNCH_MARK" ] && [ ! -e "$TENTEN_LAUNCH_MARK" ]; }; then
    [ -z "$TENTEN_LAUNCH_MARK" ] || rm -f "$TENTEN_LAUNCH_MARK"
    exit "$status"
  fi
  return 0
}

open_terminal() {
  local script="$1" arg line
  shift
  export TENTEN_IN_TERMINAL=1
  TENTEN_LAUNCH_MARK="$(mktemp "${TMPDIR:-/tmp}/tenten-launch.XXXXXX" 2>/dev/null)" || TENTEN_LAUNCH_MARK=""
  export TENTEN_LAUNCH_MARK
  if command -v lxterminal >/dev/null 2>&1; then          # Raspberry Pi OS. -e 뒤의 문자열 하나를 셸 문법으로 나눈다
    line="bash $(shell_quote "$script")"
    for arg in "$@"; do
      line="$line $(shell_quote "$arg")"
    done
    try_terminal lxterminal -e "$line"
  fi
  if command -v gnome-terminal >/dev/null 2>&1; then      # Ubuntu 데스크톱
    try_terminal gnome-terminal -- bash "$script" "$@"
  fi
  if command -v x-terminal-emulator >/dev/null 2>&1; then # Debian 계열 공통(-e 뒤는 명령과 인자)
    try_terminal x-terminal-emulator -e bash "$script" "$@"
  fi
  if command -v xterm >/dev/null 2>&1; then
    try_terminal xterm -e bash "$script" "$@"
  fi
  [ -z "$TENTEN_LAUNCH_MARK" ] || rm -f "$TENTEN_LAUNCH_MARK"
  unset TENTEN_IN_TERMINAL TENTEN_LAUNCH_MARK
  return 1
}

click_launch() {
  local script="$1" arg parent
  shift
  if [ -n "${TENTEN_LAUNCH_MARK:-}" ]; then              # open_terminal이 연 새 창에서 시작했다고 알린다(try_terminal)
    case "$TENTEN_LAUNCH_MARK" in
      */tenten-launch.*) rm -f "$TENTEN_LAUNCH_MARK" ;;   # 우리가 만든 이름일 때만 지운다
    esac
    unset TENTEN_LAUNCH_MARK
  fi
  for arg in "$@"; do
    [ "$arg" = "--yes" ] && return 0
  done
  if [ ! -t 0 ] && [ ! -t 1 ] && { [ -c /dev/stdin ] || [ ! -e /dev/stdin ]; } && [ -z "${TENTEN_IN_TERMINAL:-}" ] \
     && [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]; then
    script="$(cd "$(dirname "$script")" && pwd)/$(basename "$script")"
    open_terminal "$script" "$@" || true                  # 터미널이 없으면 그대로 진행한다(질문에는 답할 수 없음)
  fi
  [ -t 0 ] || return 0
  parent="$(cat "/proc/$PPID/comm" 2>/dev/null || true)"
  if [ -z "${TENTEN_IN_TERMINAL:-}" ]; then
    case "$parent" in
      bash|sh|dash|zsh|fish|ksh|mksh|tcsh|csh|sudo|su|doas|sshd|sshd-session) return 0 ;;
    esac
  fi
  HOLD_WINDOW=1
  trap 'hold_window $?' EXIT
}

hold_window() {
  trap - EXIT
  echo
  read -r -p "Enter를 누르면 창을 닫습니다. " _ || true
  exit "$1"
}

# 진입 스크립트의 마지막 명령. 창을 붙잡아야 하면 exec 대신 자식으로 실행해 끝난 뒤 hold_window가 Enter를 기다리게 한다.
run_last() {
  local status=0
  if [ "$HOLD_WINDOW" = 1 ]; then
    "$@" || status=$?
    exit "$status"
  fi
  exec "$@"
}
