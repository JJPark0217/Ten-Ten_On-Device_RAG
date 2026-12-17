"""설치 파일(셸·cmd·PowerShell)과 받을 목록(deploy/install-manifest.json, 잠금 파일)이 서로 맞는지 본다.

실제로 내려받거나 설치하지는 않는다. bash와 PowerShell 문법 검사는 그 실행 파일이 있을 때만 한다(없으면 건너뜀).
"""
from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

from ondevice_rag.install.__main__ import build_parser
from ondevice_rag.install.common import SUPPORTED_PYTHONS, fmt_bytes, read_requirements

ROOT = Path(__file__).resolve().parents[3]
DEPLOY = ROOT / "deploy"
MANIFEST = json.loads((DEPLOY / "install-manifest.json").read_text(encoding="utf-8"))
SH_SCRIPTS = sorted([DEPLOY / "lib" / "python.sh", *(DEPLOY / "server" / "linux").glob("*.sh"),
                     *(DEPLOY / "device").glob("*.sh")])
CMD_SCRIPTS = sorted((DEPLOY / "server" / "windows").glob("*.cmd"))
RUN_PS1 = DEPLOY / "server" / "windows" / "run.ps1"
SERIES = [f"{major}.{minor}" for major, minor in SUPPORTED_PYTHONS]               # "3.11" ~ "3.14"
LOCKS = [(target, series) for target in sorted(MANIFEST["packages"]) for series in SERIES]
LINE = re.compile(r"^(?P<name>[A-Za-z0-9_.\-]+) @ (?P<url>https://\S+\.whl) --hash=sha256:(?P<sha>[0-9a-f]{64})$")


def normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def lock_entries(path: Path) -> list[re.Match]:
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line and not line.startswith("#")]
    matches = [LINE.match(line) for line in lines]
    assert all(matches), [line for line, m in zip(lines, matches) if not m][:3]
    return matches


def lock_path(target: str, series: str) -> Path:
    return ROOT / MANIFEST["packages"][target][series]["lock"]


def test_대상마다_지원하는_Python_판의_잠금_파일이_모두_있다():
    assert set(MANIFEST["packages"]) == {"server-windows-amd64", "server-linux-x86_64", "device-linux-x86_64", "device-linux-aarch64"}
    for target, locks in MANIFEST["packages"].items():
        assert sorted(locks) == SERIES, target
        role, plat = target.split("-", 1)
        for series, entry in locks.items():
            assert entry["lock"] == f"deploy/{role}/locks/{plat}-py{series.replace('.', '')}.txt"
    # 목록에 없는 잠금 파일이 남아 있지 않다(판을 붙이기 전 이름 등)
    listed = {entry["lock"] for locks in MANIFEST["packages"].values() for entry in locks.values()}
    on_disk = {p.relative_to(ROOT).as_posix() for p in (DEPLOY / "server" / "locks").glob("*.txt")}
    on_disk |= {p.relative_to(ROOT).as_posix() for p in (DEPLOY / "device" / "locks").glob("*.txt")}
    assert on_disk == listed


@pytest.mark.parametrize("target, series", LOCKS)
def test_잠금_파일은_주소와_해시가_있는_wheel만_목록의_수만큼_있다(target, series):
    entry = MANIFEST["packages"][target][series]
    matches = lock_entries(ROOT / entry["lock"])
    assert len(matches) == entry["count"]
    names = [normalize(m["name"]) for m in matches]
    assert len(names) == len(set(names)), "같은 패키지가 두 번 있다"
    assert entry["download"] < entry["unpacked"]


@pytest.mark.parametrize("target, series", LOCKS)
def test_잠금_파일은_requirements를_모두_담는다(target, series):
    role = target.split("-")[0]
    key = f"{target} {series}"
    names = {normalize(m["name"]) for m in lock_entries(lock_path(target, series))}
    for line in read_requirements(DEPLOY / role / "requirements.txt"):
        name = normalize(re.split(r"[\[<>=!~;\s]", line, maxsplit=1)[0])
        if name == "llama-cpp-python":
            assert name not in names            # 단말기 설치 파일이 CPU에 맞춰 따로 설치한다
            continue
        assert name in names, f"{key}: {name}"
    assert "torch" in names


@pytest.mark.parametrize("series", SERIES)
def test_서버_잠금은_CUDA_torch이고_단말기_잠금은_CPU_torch다(series):
    def torch_url(target):
        return next(m["url"] for m in lock_entries(lock_path(target, series)) if m["name"] == "torch")

    tag = f"cp{series.replace('.', '')}"
    assert "cu132" in torch_url("server-windows-amd64") and f"-{tag}-{tag}-" in torch_url("server-windows-amd64")
    linux = lock_entries(lock_path("server-linux-x86_64", series))
    assert any(normalize(m["name"]).startswith("nvidia-cudnn") for m in linux)      # PyPI torch 2.15.0 = CUDA 13.2
    for target in ("device-linux-aarch64", "device-linux-x86_64"):
        assert "%2Bcpu" in torch_url(target) and f"-{tag}-{tag}-" in torch_url(target)
        assert not any(normalize(m["name"]).startswith("nvidia-") for m in lock_entries(lock_path(target, series)))
        assert any(m["name"] == "diskcache" for m in lock_entries(lock_path(target, series)))


@pytest.mark.parametrize("target, series", LOCKS)
def test_잠금_파일의_wheel은_그_Python_판에만_맞고_glibc_2_34를_넘지_않는다(target, series):
    digits = series.replace(".", "")                                         # "312"
    text = lock_path(target, series).read_text(encoding="utf-8")
    assert set(re.findall(r"-cp(3\d+)-cp3\d+t?-", text)) == {digits}            # 판 전용 wheel은 이 판용만
    assert not re.search(r"-cp3\d+-cp3\d+t-", text)                           # free-threaded(3.14t 등) wheel은 쓰지 않는다
    assert all(int(v) <= int(digits[1:]) for v in re.findall(r"-cp3(\d+)-abi3", text))  # abi3는 이 판에서 쓸 수 있는 것만
    assert f"Python {series}" in text.splitlines()[0]                         # 머리글에 판을 적는다
    glibc = [int(minor) for major, minor in re.findall(r"manylinux_(\d+)_(\d+)", text)]
    assert max(glibc, default=17) <= 34                                       # 안내서·MIN_GLIBC와 같은 기준


def test_셸과_PowerShell은_Python_3_11부터_3_14까지만_찾는다():
    sh = (DEPLOY / "lib" / "python.sh").read_text(encoding="utf-8")
    ps = RUN_PS1.read_text(encoding="utf-8-sig")
    assert SERIES[0] == "3.11" and SERIES[-1] == "3.14"
    for text in (sh, ps):
        assert "(3, 11) <= sys.version_info[:2] <= (3, 14)" in text
        assert "3.15'" not in text and "python3.15" not in text
    assert "python3 python3.11 python3.12 python3.13 python3.14; do" in sh
    assert "'-3.11', '-3.12', '-3.13', '-3.14'" in ps


def test_목록의_항목에는_주소_해시_크기가_있다():
    for group in (MANIFEST["python"]["assets"], MANIFEST["ollama"]["assets"]):
        for asset in group.values():
            assert asset["url"].startswith("https://") and re.fullmatch(r"[0-9a-f]{64}", asset["sha256"])
            assert asset["download"] > 0
    for asset in MANIFEST["ollama"]["assets"].values():
        assert asset["unpacked_assumed"] == asset["download"] * 2          # 12-07 가정
    for key in ("sdist", "wheel-linux-x86_64", "wheel-linux-aarch64"):
        assert re.fullmatch(r"[0-9a-f]{64}", MANIFEST["llama_cpp_python"][key]["sha256"])
    for spec in MANIFEST["huggingface"].values():
        assert re.fullmatch(r"[0-9a-f]{40}", spec["revision"])
        for item in spec["files"]:
            assert item["size"] > 0 and (item.get("sha256") or re.fullmatch(r"[0-9a-f]{40}", item["git_oid"]))
    config_models = re.search(r"^ensemble:\n(?:.*\n)*?\s+models: \[(.*)\]", (ROOT / "config" / "config.yaml").read_text(encoding="utf-8"), re.M)
    assert [m["name"] for m in MANIFEST["ollama_models"]] == [s.strip() for s in config_models.group(1).split(",")]


def test_목록의_GGUF와_e5는_pi_setup의_판과_해시가_같다():
    setup = (DEPLOY / "device" / "pi-setup.md").read_text(encoding="utf-8")
    hf = MANIFEST["huggingface"]
    assert hf["device_llm"]["revision"] in setup and hf["embedding"]["revision"] in setup
    assert hf["device_llm"]["files"][0]["sha256"] in setup
    assert next(f for f in hf["embedding"]["files"] if f["path"] == "model.safetensors")["sha256"] in setup


def test_셸과_PowerShell의_Python_주소_해시_크기는_목록과_같다():
    sh = (DEPLOY / "lib" / "python.sh").read_text(encoding="utf-8")
    for key in ("linux-x86_64", "linux-aarch64"):
        asset = MANIFEST["python"]["assets"][key]
        assert asset["url"] in sh and asset["sha256"] in sh
        assert f"PY_DL={asset['download']}" in sh and f"PY_UNPACKED={asset['unpacked']}" in sh
    ps = RUN_PS1.read_text(encoding="utf-8-sig")
    asset = MANIFEST["python"]["assets"]["windows-amd64"]
    assert asset["url"] in ps and asset["sha256"] in ps
    assert f"$PyDownload = {asset['download']}" in ps and f"$PyUnpacked = {asset['unpacked']}" in ps


def test_셸_스크립트는_LF이고_있는_명령을_부른다():
    commands = set(build_parser()._subparsers._group_actions[0].choices)
    for script in SH_SCRIPTS:
        data = script.read_bytes()
        assert b"\r\n" not in data, script.name
        if script.name != "python.sh":
            assert data.startswith(b"#!/usr/bin/env bash\n")
            called = re.search(r"-m ondevice_rag\.install (\S+)", data.decode("utf-8")).group(1)
            assert called in commands, (script, called)
            assert called.startswith("device-" if script.parent.name == "device" else "server-")


def test_cmd_파일은_ASCII와_CRLF이고_run_ps1의_모드를_부른다():
    modes = re.search(r"ValidateSet\(([^)]*)\)", RUN_PS1.read_text(encoding="utf-8-sig")).group(1)
    for script in CMD_SCRIPTS:
        data = script.read_bytes()
        data.decode("ascii")
        assert b"\n" not in data.replace(b"\r\n", b""), script.name
        mode = re.search(r'run\.ps1" (\S+)', data.decode()).group(1)
        assert f"'{mode}'" in modes and mode == script.stem
    assert {s.stem for s in CMD_SCRIPTS} == {"install", "download", "start", "show-connection"}


def test_run_ps1은_BOM이_있다():
    assert RUN_PS1.read_bytes().startswith(b"\xef\xbb\xbf")


def test_설치_파일이_만드는_것은_커밋하지_않는다():
    ignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
    for item in (".prereq/", "config/install-state.json", "server-connection.txt", ".venv/", "models/", "certs/", "*.local.yaml"):
        assert item in ignore, item


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash가 필요합니다")
@pytest.mark.parametrize("script", SH_SCRIPTS, ids=lambda p: p.relative_to(DEPLOY).as_posix())
def test_셸_스크립트_문법(script):
    # 파일 경로 대신 표준 입력으로 넘긴다(Windows에서 bash가 WSL이면 Windows 경로를 읽지 못한다)
    result = subprocess.run(["bash", "-n"], input=script.read_bytes(), capture_output=True)
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash가 필요합니다")
@pytest.mark.parametrize("awk", ["awk", "mawk"])
def test_python_sh의_크기_표시는_설치_도우미와_같다(awk):
    # 2^31을 넘는 값(mawk의 %d가 잘릴 수 있는 범위)과 단위 경계, 반올림 경계를 함께 본다. 남은 공간도 바이트 수가
    # 나와야 한다. mawk는 Debian·Raspberry Pi OS의 기본 awk라 있으면 따로 한 번 더 돌린다.
    values = [0, 999, 1000, 999_999, 1_250_000, 49_285_206, 202_883_670, 999_999_999, 1_000_000_000,
              1_005_000_000, 2_147_483_648, 27_030_722_975, 1_007_114_805_248]
    prefix = b'command -v mawk >/dev/null || exit 99\nawk() { echo MAWK >&2; mawk "$@"; }\n' if awk == "mawk" else b""
    calls = "".join(f"bytes_text {n}; echo\n" for n in values) + "free_space_text .\n"
    script = prefix + (DEPLOY / "lib" / "python.sh").read_bytes() + b"\n" + calls.encode("ascii")
    result = subprocess.run([shutil.which("bash")], input=script, capture_output=True)
    if result.returncode == 99:
        pytest.skip("mawk가 없습니다")
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    if awk == "mawk":                                  # 나중에 python.sh가 awk를 경로로 부르게 바뀌어도 거짓 통과하지 않게
        assert result.stderr.count(b"MAWK") >= sum(n >= 1000 for n in values)
    out = result.stdout.decode("utf-8").splitlines()
    assert out[:-1] == [fmt_bytes(n) for n in values]
    assert re.fullmatch(r"(\d+\.\d+(GB|MB|KB)|\d+B) \(\d{1,3}(,\d{3})*바이트\)", out[-1]), out[-1]


# python.sh의 click_launch·run_last를 Linux bash에서 돌려 본다. 진짜 터미널 대신 받은 인자를 적어 두는 가짜를 쓰고(PATH를 가짜
# 폴더로 좁혀 진짜 창은 열리지 않음), 터미널 창 안에서 실행되는 경우는 pty로 흉내 낸다. 경로에 공백·작은따옴표·한글을 넣는다.
CLICK_HARNESS = r"""
[ "$(uname -s)" = Linux ] || exit 99
command -v python3 >/dev/null || exit 99
set -u
t="$(mktemp -d)"
trap 'rm -rf "$t"' EXIT
dir="$t/바탕 화면's"
mkdir -p "$dir" "$t/bin" "$t/pi" "$t/ubuntu" "$t/debian" "$t/none" "$t/fail" "$t/blocking" "$t/term" "$t/tmp"
for c in bash sh cat dirname basename mktemp rm sleep; do ln -s "$(command -v "$c")" "$t/bin/$c"; done
cat > "$t/python.sh" <<'PYSH_EOF'
@PYSH@
PYSH_EOF
entry="$dir/entry.sh"
cat > "$entry" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/../python.sh"
click_launch "${BASH_SOURCE[0]}" "$@"
echo "RUN tty=$([ -t 0 ] && echo y || echo n) args=$*"
run_last bash -c 'exit 3'
EOF
chmod +x "$entry"
echo "ENTRY=$entry"
# 가짜 터미널: 받은 인자를 적어 둔다. rec_fail은 창을 열지 못한 터미널(끝 코드 1), rec_run은 창 안에서 명령을 실행하고
# 끝날 때까지 기다렸다가 그 끝 코드를 돌려주는 터미널(foot 등)
cat > "$t/rec" <<'EOF'
#!/bin/sh
{ echo "IN_TERMINAL=${TENTEN_IN_TERMINAL:-}"; for a in "$@"; do echo "ARG=$a"; done; } > "$REC/$(basename "$0").args"
EOF
{ cat "$t/rec"; echo "exit 1"; } > "$t/rec_fail"
{ cat "$t/rec"; echo '[ "$1" = -e ] && shift'; echo '"$@" < /dev/null'; } > "$t/rec_run"
chmod +x "$t/rec" "$t/rec_fail" "$t/rec_run"
for n in lxterminal gnome-terminal x-terminal-emulator; do ln -s "$t/rec" "$t/pi/$n"; done
for n in gnome-terminal x-terminal-emulator; do ln -s "$t/rec" "$t/ubuntu/$n"; done
ln -s "$t/rec" "$t/debian/x-terminal-emulator"
ln -s "$t/rec_fail" "$t/fail/lxterminal"
ln -s "$t/rec" "$t/fail/gnome-terminal"
ln -s "$t/rec_run" "$t/blocking/x-terminal-emulator"
ln -s "$t/rec" "$t/blocking/xterm"
export REC="$t"
show() { awk -v p="[$1] out: " '{ print p $0 }' "$2"; }   # 마지막 줄에 줄바꿈이 없어도 다음 줄과 붙지 않게
recorded() {
  local f
  for f in "$t"/*.args; do
    [ -e "$f" ] && sed "s/^/[$1] $(basename "$f" .args): /" "$f"
  done
  rm -f "$t"/*.args
}

gui() {  # 이름, 가짜 터미널 폴더, DISPLAY, 표준 입력(null·closed·pipe), 인자...
  local name="$1" fake="$2" display="$3" mode="$4"
  shift 4
  case "$mode" in
    null) env -u WAYLAND_DISPLAY -u TENTEN_IN_TERMINAL TMPDIR="$t/tmp" DISPLAY="$display" PATH="$t/$fake:$t/bin" "$entry" "$@" < /dev/null > "$t/out" 2>&1 ;;
    closed) env -u WAYLAND_DISPLAY -u TENTEN_IN_TERMINAL TMPDIR="$t/tmp" DISPLAY="$display" PATH="$t/$fake:$t/bin" "$entry" "$@" <&- > "$t/out" 2>&1 ;;
    pipe) echo | env -u WAYLAND_DISPLAY -u TENTEN_IN_TERMINAL TMPDIR="$t/tmp" DISPLAY="$display" PATH="$t/$fake:$t/bin" "$entry" "$@" > "$t/out" 2>&1 ;;
  esac
  echo "[$name] exit=$?"
  show "$name" "$t/out"
  recorded "$name"
  echo "[$name] leftover=$(ls -A "$t/tmp" | wc -l)"          # 표시 파일이 남지 않아야 한다
  rm -rf "$t/tmp"/*
}
gui pi pi :0 null
gui pi_args pi :0 null "a b" "c'd"
gui pi_closed pi :0 closed
gui ubuntu ubuntu :0 null
gui debian debian :0 null
gui fallback fail :0 null
gui blocking blocking :0 null
gui no_terminal none :0 null
gui no_display pi "" null
gui pipe pi :0 pipe
gui yes pi :0 null --yes

# 터미널 창 흉내: pty 안에서 명령을 실행한다. 이 파일 이름이 lxterminal이라 명령의 부모 이름도 lxterminal이다.
# 'Enter를 누르면'이 보이면 0.5초 뒤에도 아직 기다리고 있는지 적고(STILL_WAITING) Enter를 보낸다.
{ echo "#!$(command -v python3)"; cat <<'EOF'
import os, pty, select, sys, time
pid, fd = pty.fork()
if pid == 0:
    os.execvp(sys.argv[1], sys.argv[1:])
prompt = "Enter를 누르면".encode()
out, status, waiting, sent = b"", None, False, False
end = time.time() + 60
while time.time() < end:
    if prompt in out and not sent:
        time.sleep(0.5)
        done, st = os.waitpid(pid, os.WNOHANG)
        if done:
            status = st
        waiting = not done
        try:
            os.write(fd, b"\n")
        except OSError:
            pass
        sent = True
    ready, _, _ = select.select([fd], [], [], 0.2)
    if not ready:
        continue
    try:
        chunk = os.read(fd, 4096)
    except OSError:
        break
    if not chunk:
        break
    out += chunk
if status is None:
    if time.time() >= end:
        os.kill(pid, 9)
    status = os.waitpid(pid, 0)[1]
sys.stdout.write(out.decode("utf-8", "replace") + "\nSTILL_WAITING=" + ("yes" if waiting else "no") + "\n")
sys.exit(os.waitstatus_to_exitcode(status))
EOF
} > "$t/term/lxterminal"
chmod +x "$t/term/lxterminal"
tty_case() {  # 이름, TENTEN_IN_TERMINAL 값, 명령... (화면은 있다고 두고 PATH는 가짜 터미널 폴더로 좁힌다)
  local name="$1" inside="$2"
  shift 2
  env -u WAYLAND_DISPLAY DISPLAY=:0 PATH="$t/pi:$t/bin" TENTEN_IN_TERMINAL="$inside" ENTRY="$entry" "$t/term/lxterminal" "$@" < /dev/null > "$t/out" 2>&1
  echo "[$name] exit=$?"
  show "$name" "$t/out"
  recorded "$name"
}
# 셸에서 친 경우(부모가 bash): 기다리지 않는다
tty_case typed "" bash -c '"$ENTRY"; exit $?'
# 터미널 창이 바로 실행한 경우(파일 관리자의 '터미널에서 실행'): 부모 이름이 lxterminal이라 Enter를 기다린다
tty_case direct "" "$entry"
# open_terminal이 다시 실행한 경우: 부모가 셸이어도 기다린다
tty_case relaunched 1 bash -c '"$ENTRY"; exit $?'
# 터미널에서 표준 입력만 /dev/null로 돌린 경우(setsid ... </dev/null 등): 출력이 터미널이면 창을 새로 열지 않는다
tty_case stdin_null "" bash -c '"$ENTRY" < /dev/null; exit $?'
"""


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash가 필요합니다")
def test_python_sh는_더블클릭으로_실행되면_터미널을_열고_끝날_때_창을_붙잡는다():
    sh = (DEPLOY / "lib" / "python.sh").read_text(encoding="utf-8")
    assert "PYSH_EOF" not in sh
    script = CLICK_HARNESS.replace("@PYSH@", sh.rstrip("\n"))
    result = subprocess.run([shutil.which("bash")], input=script.encode("utf-8"), capture_output=True, timeout=300)
    if result.returncode == 99:
        pytest.skip("Linux의 bash(python3 포함)가 필요합니다")
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    lines = [line.rstrip("\r") for line in result.stdout.decode("utf-8").splitlines()]
    entry = next(line[len("ENTRY="):] for line in lines if line.startswith("ENTRY="))

    def case(name):
        return [line[len(name) + 3:] for line in lines if line.startswith(f"[{name}] ")]

    def args(name, terminal):
        got = [line[len(terminal) + 2:] for line in case(name) if line.startswith(f"{terminal}: ")]
        assert got and got[0] == "IN_TERMINAL=1", (name, case(name))
        return [a[len("ARG="):] for a in got[1:]]

    def relaunched_terminal(name):
        return any(": IN_TERMINAL" in line for line in case(name))

    # 터미널 없이 실행됨 → 터미널 창을 열어 다시 실행한다(그 자리에서는 설치 도우미를 부르지 않는다)
    for name in ("pi", "pi_closed"):
        got = args(name, "lxterminal")
        assert got[0] == "-e" and len(got) == 2 and shlex.split(got[1]) == ["bash", entry], got
        assert case(name)[0] == "exit=0" and not any(line.startswith("out: RUN") for line in case(name))
    assert shlex.split(args("pi_args", "lxterminal")[1]) == ["bash", entry, "a b", "c'd"]
    assert args("ubuntu", "gnome-terminal") == ["--", "bash", entry]
    assert args("debian", "x-terminal-emulator") == ["-e", "bash", entry]
    # 첫 터미널이 창을 열지 못하면 다음 터미널을 쓴다
    assert args("fallback", "lxterminal")[0] == "-e" and args("fallback", "gnome-terminal") == ["--", "bash", entry]
    assert case("fallback")[0] == "exit=0"
    # 창이 닫힐 때까지 기다렸다가 설치의 끝 코드(3)를 돌려주는 터미널: 창에서 한 번만 실행하고 다음 후보(xterm)는 쓰지 않는다
    assert args("blocking", "x-terminal-emulator") == ["-e", "bash", entry]
    assert case("blocking")[0] == "exit=3" and not any(line.startswith("xterm: ") for line in case("blocking"))
    assert sum(line.startswith("out: RUN") for line in case("blocking")) == 1, case("blocking")
    for name in ("pi", "pi_args", "pi_closed", "ubuntu", "debian", "fallback", "blocking", "no_terminal", "no_display",
                 "pipe", "yes"):
        assert "leftover=0" in case(name), case(name)
    # 터미널이 없거나, 화면이 없거나, 답을 파이프로 넘기거나, --yes면 그대로 실행한다
    for name, extra in (("no_terminal", ""), ("no_display", ""), ("pipe", ""), ("yes", "--yes")):
        assert case(name)[0] == "exit=3" and f"out: RUN tty=n args={extra}" in case(name), case(name)
        assert not relaunched_terminal(name), case(name)
    # 터미널 안: 셸에서 친 명령과 표준 입력만 돌린 실행은 기다리지 않고, 터미널 창이 바로 실행했거나 다시 실행한 것은
    # Enter를 기다린다(0.5초 뒤에도 끝나지 않고 있었음). 끝 코드는 그대로다
    assert "out: RUN tty=y args=" in case("typed")
    assert "out: RUN tty=n args=" in case("stdin_null")
    for name in ("typed", "stdin_null"):
        assert "out: STILL_WAITING=no" in case(name) and not any("Enter를" in line for line in case(name)), case(name)
    for name in ("direct", "relaunched"):
        assert "out: RUN tty=y args=" in case(name), case(name)
        assert any("Enter를 누르면 창을 닫습니다." in line for line in case(name)), case(name)
        assert "out: STILL_WAITING=yes" in case(name), case(name)
    for name in ("typed", "direct", "relaunched", "stdin_null"):
        assert case(name)[0] == "exit=3", case(name)
        assert not relaunched_terminal(name), case(name)


def test_진입_셸_스크립트는_실행_권한으로_저장소에_들어_있다():
    # 더블클릭으로 실행하려면 압축(git archive 등)에 실행 권한이 남아 있어야 한다. 아직 git에 넣기 전이면 건너뛴다
    names = sorted(p.relative_to(ROOT).as_posix() for p in SH_SCRIPTS if p.name != "python.sh")
    try:
        result = subprocess.run(["git", "ls-files", "-s", "--", *names], cwd=ROOT, capture_output=True, text=True)
    except OSError:
        pytest.skip("git이 없습니다")
    if result.returncode != 0 or not result.stdout.strip():
        pytest.skip("진입 스크립트를 아직 git에 넣지 않았습니다")
    modes = {line.split("\t")[1]: line.split()[0] for line in result.stdout.splitlines()}
    assert modes == {name: "100755" for name in names}


@pytest.mark.skipif(shutil.which("powershell") is None, reason="Windows PowerShell이 필요합니다")
def test_run_ps1의_크기_표시는_설치_도우미와_같다():
    # 단위 경계, 정확히 가운데인 값(Python은 double의 이진값으로 반올림: 1,015,000,000 → 1.01GB, 1,250,000 → 1.2MB),
    # 1TB 이상을 본다. 문화권을 de-DE로 바꿔도 쉼표·점이 바뀌지 않아야 한다.
    values = [0, 999, 1000, 1_250, 999_999, 1_250_000, 1_750_000, 49_285_206, 202_883_670, 999_999_999,
              1_000_000_000, 1_005_000_000, 1_015_000_000, 1_125_000_000, 1_135_000_000, 2_147_483_648,
              27_030_722_975, 1_007_114_805_248, 999_999_999_999_999]
    command = (
        "$e=$null; $a=[System.Management.Automation.Language.Parser]::ParseFile("
        f"'{RUN_PS1}', [ref]$null, [ref]$e); "
        "foreach ($f in $a.FindAll({param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and "
        "$n.Name -in 'Format-Bytes', 'Format-Fixed'}, $true)) { Invoke-Expression $f.Extent.Text }; "
        "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
        "& { [Threading.Thread]::CurrentThread.CurrentCulture = [Globalization.CultureInfo]'de-DE'; "
        "Write-Output (1.5).ToString(); "
        f"foreach ($n in @({', '.join(str(n) for n in values)})) {{ Write-Output (Format-Bytes $n) }}; "
        "Write-Output (2.5).ToString() }")
    result = subprocess.run(["powershell", "-NoProfile", "-Command", command], capture_output=True)
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    out = result.stdout.decode("utf-8").splitlines()
    assert out[0] == "1,5" and out[-1] == "2,5"                  # 문화권이 처음부터 끝까지 바뀌어 있었다
    assert out[1:-1] == [fmt_bytes(n) for n in values]


@pytest.mark.skipif(shutil.which("powershell") is None, reason="Windows PowerShell이 필요합니다")
def test_PowerShell_문법():
    command = ("$e=$null; [void][System.Management.Automation.Language.Parser]::ParseFile("
               f"'{RUN_PS1}', [ref]$null, [ref]$e); if ($e) {{ $e | % {{ $_.Message }}; exit 1 }}")
    result = subprocess.run(["powershell", "-NoProfile", "-Command", command], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(shutil.which("powershell") is None, reason="Windows PowerShell이 필요합니다")
def test_run_ps1은_Python_경로를_16진수로_받아_한글이_깨지지_않는다():
    ps = RUN_PS1.read_text(encoding="utf-8-sig")
    assert "sys.executable.encode('utf-8').hex()" in ps
    path = "C:\\Users\\홍길동\\바탕 화면\\종합설계\\.prereq\\python\\python.exe"
    command = (
        "$e=$null; $a=[System.Management.Automation.Language.Parser]::ParseFile("
        f"'{RUN_PS1}', [ref]$null, [ref]$e); "
        "$f=$a.FindAll({param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and "
        "$n.Name -eq 'ConvertFrom-Utf8Hex'}, $true); Invoke-Expression $f[0].Extent.Text; "
        "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
        f"Write-Output (ConvertFrom-Utf8Hex '{path.encode('utf-8').hex()}')")
    result = subprocess.run(["powershell", "-NoProfile", "-Command", command], capture_output=True)
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    assert result.stdout.decode("utf-8").strip() == path


def test_run_ps1은_켜_둔_가상_환경의_python을_py보다_먼저_찾고_yes를_따른다():
    ps = RUN_PS1.read_text(encoding="utf-8-sig")
    find = ps[ps.index("function Find-Python"):ps.index("function Format-Bytes")]
    assert find.index("'python', 'python3'") < find.index("'-3.11'")       # 켜 둔 환경의 python이 먼저
    assert "$OriginalPath +" in find                       # PATH를 덮어쓰지 않고 뒤에 덧붙인다
    assert "$AutoYes = $Rest -contains '--yes'" in ps and ps.count("if ($AutoYes)") >= 2
