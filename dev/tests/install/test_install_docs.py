"""설치 안내서(deploy/server/INSTALL.md, deploy/device/INSTALL.md)가 목록·설치 코드와 어긋나지 않는지 본다.

안내서의 용량은 deploy/install-manifest.json에서 계산한 값과 바이트까지 같아야 하고, 설치 코드가 안내하는 절(3-2절 등)이
안내서에 있어야 한다. 문장 표현은 보지 않는다.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
DEPLOY = ROOT / "deploy"
MANIFEST = json.loads((DEPLOY / "install-manifest.json").read_text(encoding="utf-8"))
SERVER_DOC = DEPLOY / "server" / "INSTALL.md"
DEVICE_DOC = DEPLOY / "device" / "INSTALL.md"
HF = MANIFEST["huggingface"]
NEWER = ["3.12", "3.13", "3.14"]          # 2-3절 표. 3.11은 2-1·2-2절(설치 파일이 받는 Python이 3.11)


def size(kind: str) -> int:
    return sum(f["size"] for f in HF[kind]["files"])


def server_rows(plat: str, series: str = "3.11") -> list[tuple[int, int, int]]:
    """(받는 크기, 필요한 공간, 설치 후 크기). 설치 코드(server.plan, python.sh·run.ps1)와 같은 계산. 첫 줄이 Python."""
    py, pk, ol = (MANIFEST["python"]["assets"][plat], MANIFEST["packages"][f"server-{plat}"][series],
                  MANIFEST["ollama"]["assets"][plat])
    llm = sum(m["download"] for m in MANIFEST["ollama_models"])
    installed = pk["unpacked"] + pk["pyc_estimate"]
    return [(py["download"], py["download"] + py["unpacked"], py["unpacked"]),
            (pk["download"], pk["download"] + installed, installed),
            (size("embedding"),) * 3, (size("tokenizer"),) * 3,
            (ol["download"], ol["download"] + ol["unpacked_assumed"], ol["unpacked_assumed"]),
            (llm, llm, llm)]


def device_rows(plat: str, mode: str, series: str = "3.11") -> list[tuple[int, int, int]]:
    py, pk, llama = MANIFEST["python"]["assets"][plat], MANIFEST["packages"][f"device-{plat}"][series], MANIFEST["llama_cpp_python"]
    installed = pk["unpacked"] + pk["pyc_estimate"]
    if mode == "native":
        s = llama["sdist"]
        llama_row = (s["download"], s["download"] + s["unpacked"] + s["build_temp_estimate"] + s["installed_estimate"], s["installed_estimate"])
    else:
        w = llama[f"wheel-{plat}"]
        llama_row = (w["download"], w["download"] + w["unpacked"], w["unpacked"])
    return [(py["download"], py["download"] + py["unpacked"], py["unpacked"]),
            (pk["download"], pk["download"] + installed, installed), llama_row,
            (size("device_llm"),) * 3, (size("embedding"),) * 3]


def assert_rows(text: str, rows: list[tuple[int, int, int]]) -> None:
    for row in rows:
        for value in row:
            assert f"{value:,}" in text, value
    for column in range(3):
        total = sum(r[column] for r in rows)
        assert f"{total:,}" in text, ("합계", column, total)
        assert f"{total - rows[0][column]:,}" in text, ("Python을 받지 않을 때", column)


def assert_newer_row(text: str, rows: list[tuple[int, int, int]]) -> None:
    """2-3절 한 줄: 패키지 세 값과 Python을 뺀 합계 세 값이 차례대로 한 줄에 있다."""
    package, rest = rows[1], rows[1:]
    values = [*package, *(sum(r[c] for r in rest) for c in range(3))]
    line = next((l for l in text.splitlines() if f"({values[0]:,})" in l), None)
    assert line is not None, values[0]
    positions = [line.find(f"({v:,})") for v in values]
    assert all(p >= 0 for p in positions) and positions == sorted(positions), (line, values)


@pytest.mark.parametrize("plat", ["windows-amd64", "linux-x86_64"])
def test_서버_안내서의_용량은_목록과_같다(plat):
    text = SERVER_DOC.read_text(encoding="utf-8")
    assert_rows(text, server_rows(plat))
    for series in NEWER:
        assert_newer_row(text, server_rows(plat, series))


def test_서버_안내서는_LLM별_크기와_Windows_실측_Ollama를_적는다():
    text = SERVER_DOC.read_text(encoding="utf-8")
    for model in MANIFEST["ollama_models"]:
        assert model["name"] in text and f"{model['download']:,}" in text
    win = MANIFEST["ollama"]["assets"]["windows-amd64"]
    assert f"{win['unpacked_measured']:,}" in text
    total = sum(r[2] for r in server_rows("windows-amd64"))
    assert f"{total - win['unpacked_assumed'] + win['unpacked_measured']:,}" in text
    assert "2배로 가정" in text and "24GB 이상" in text


@pytest.mark.parametrize("plat, mode", [("linux-aarch64", "native"), ("linux-x86_64", "wheel"), ("linux-x86_64", "native")])
def test_단말기_안내서의_용량은_목록과_같다(plat, mode):
    text = DEVICE_DOC.read_text(encoding="utf-8")
    rows = device_rows(plat, mode)
    section = text[text.index("### 2-3. Python 3.12~3.14"):text.index("### 2-4.")]
    lines = [l for l in section.splitlines() if l.startswith("| ")]
    for series in NEWER:
        newer = device_rows(plat, mode, series)
        label = {"linux-aarch64": "Raspberry Pi 5", "linux-x86_64": "AVX2 있음" if mode == "wheel" else "AVX2 없음"}[plat]
        row = next(l for l in lines if label in l and f", {series} |" in l)
        assert_newer_row(row, newer)
    if plat == "linux-x86_64" and mode == "native":       # AVX2 없는 경우는 합계만 적는다
        for column in range(3):
            total = sum(r[column] for r in rows)
            assert f"{total:,}" in text and f"{total - rows[0][column]:,}" in text
        return
    assert_rows(text, rows)


def test_설치_코드가_가리키는_절이_안내서에_있다():
    sources = {SERVER_DOC: (ROOT / "ondevice_rag" / "install" / "server.py").read_text(encoding="utf-8"),
               DEVICE_DOC: (ROOT / "ondevice_rag" / "install" / "device.py").read_text(encoding="utf-8")}
    for doc, source in sources.items():
        headings = set(re.findall(r"^#{2,3} (\d+(?:-\d+)?)\. ", doc.read_text(encoding="utf-8"), re.M))
        cited = set(re.findall(r"안내서[^\"]*?(\d+-\d+)절", source))
        assert cited, doc.name
        assert cited <= headings, (doc.name, sorted(cited - headings))


@pytest.mark.parametrize("doc", [SERVER_DOC, DEVICE_DOC], ids=lambda p: p.parent.name)
def test_안내서의_상대_링크는_있는_파일을_가리키고_같은_폴더_금지를_적는다(doc):
    text = doc.read_text(encoding="utf-8")
    links = re.findall(r"\]\(((?!https?://|#)[^)\s]+)\)", text)
    assert links
    for link in links:
        assert (doc.parent / link.split("#")[0]).resolve().exists(), link
    assert "서버와 단말기를 같은 폴더에 두지 마세요" in text


def test_안내서의_잠금_파일_명령은_있는_파일을_쓴다():
    for doc in (SERVER_DOC, DEVICE_DOC):
        for path in re.findall(r"-r (deploy[\\/][\w\\/.<>-]+\.txt)", doc.read_text(encoding="utf-8")):
            path = path.replace("\\", "/")
            if "<arch>" in path:
                for arch in ("linux-aarch64", "linux-x86_64"):
                    assert (ROOT / path.replace("<arch>", arch)).is_file(), path
            else:
                assert (ROOT / path).is_file(), path
