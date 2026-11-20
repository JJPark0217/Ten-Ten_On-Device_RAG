"""deploy/README.md(R-15)가 서비스 파일·설정·코드와 어긋나지 않는지 본다.

문서에 적은 경로·폴더·설정 키는 바뀌어도 문서가 그대로 남기 쉽다. 서비스 파일과 설정 예시, 데이터 폴더 목록을
기준으로 문서가 같은 값을 적고 있는지만 확인한다(문장 표현은 보지 않는다).
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from ondevice_rag.server.storage.data_layout import DATA_DIRECTORIES

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy"
README = DEPLOY / "README.md"
SERVER_UNIT = DEPLOY / "server" / "systemd" / "ondevice-rag-server.service"
DEVICE_UNIT = DEPLOY / "device" / "systemd" / "ondevice-rag-device.service"
OLLAMA_DROPIN = DEPLOY / "server" / "ollama" / "override.conf"

# 코드에 기본값만 있고 설정 예시에는 없는 선택 키(README 3절 각주)
CODE_ONLY_KEYS = {"server.host", "server.log_level"}
# 설정 키처럼 보이지만 인증서 파일 이름인 것
FILE_NAMES = {"server.crt", "server.key"}
DEVICE_VAR_ITEMS = ("db/device.sqlite3", "chroma/", "rules/", "logs/app/")


@pytest.fixture(scope="module")
def text() -> str:
    return README.read_text(encoding="utf-8")


def unit_value(unit: Path, key: str) -> str:
    for line in unit.read_text(encoding="utf-8").splitlines():
        if line.startswith(f"{key}="):
            return line.split("=", 1)[1].strip()
    raise AssertionError(f"{unit.name}에 {key}=가 없습니다")


def test_readme는_비어_있지_않다(text):
    assert len(text) > 1000


def test_readme의_상대_링크는_모두_실제_파일을_가리킨다(text):
    links = re.findall(r"\]\(((?!https?://|#)[^)\s]+)\)", text)
    assert links, "문서 지도에 링크가 있어야 한다"
    for link in links:
        assert (README.parent / link.split("#")[0]).resolve().exists(), link


@pytest.mark.parametrize("unit", [SERVER_UNIT, DEVICE_UNIT], ids=lambda u: u.parent.parent.name)
def test_서비스_파일의_경로와_계정을_적고_있다(text, unit):
    for key in ("WorkingDirectory", "User"):
        assert unit_value(unit, key) in text, f"{unit.name}의 {key}"
    python = unit_value(unit, "ExecStart").split()[0]
    assert python in text or python.replace("/opt/ondevice-rag/", "") in text
    assert unit.name in text


def test_서버_쓰기_경로와_Ollama_모델_경로를_적고_있다(text):
    assert unit_value(SERVER_UNIT, "ReadWritePaths") in text
    models = re.search(r"OLLAMA_MODELS=([^\"\s]+)", OLLAMA_DROPIN.read_text(encoding="utf-8")).group(1)
    assert models in text


def test_서버_데이터_폴더를_모두_적고_있다(text):
    for relative in DATA_DIRECTORIES:
        assert relative.split("/")[-1] in text, relative
    assert "db/server.sqlite3" in text


def test_단말기_데이터_폴더를_적고_있다(text):
    for item in DEVICE_VAR_ITEMS:
        assert item in text, item


def test_설정_키_표기는_모두_실제_설정에_있다(text):
    config = yaml.safe_load((ROOT / "config" / "config.yaml").read_text(encoding="utf-8"))
    local = yaml.safe_load((ROOT / "config" / "config.local.example.yaml").read_text(encoding="utf-8"))
    known = {f"{section}.{key}" for source in (config, local) for section, body in source.items()
             if isinstance(body, dict) for key in body}
    mentioned = set(re.findall(r"`((?:paths|models|tls|server|device)\.[a-z_]+)`", text)) - FILE_NAMES
    assert mentioned, "설정 키 표가 있어야 한다"
    assert not (mentioned - known - CODE_ONLY_KEYS), sorted(mentioned - known - CODE_ONLY_KEYS)


def test_설정_예시의_경로_키를_모두_설명한다(text):
    local = yaml.safe_load((ROOT / "config" / "config.local.example.yaml").read_text(encoding="utf-8"))
    for section in ("paths", "models", "tls"):
        for key in local[section]:
            assert f"{section}.{key}" in text or key in text, f"{section}.{key}"


def test_개발용_옵션은_서비스_파일에_넣지_말라고_안내한다(text):
    assert "--allow-insecure-http" in text and "--allow-missing-core" in text
    for unit in (SERVER_UNIT, DEVICE_UNIT):
        assert "--allow-" not in unit_value(unit, "ExecStart")
