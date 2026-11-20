"""device.server_url(A-01, T-18) 시험: 설정 파일에서 읽어 ServerApiClient까지 전달되는 경로를 본다."""
from __future__ import annotations

import shutil
from pathlib import Path

import httpx
import pytest

from ondevice_rag.device.main import DeviceApp, DeviceConfig, DeviceConfigError
from ondevice_rag.ragcore.config import load_config

from .test_device_app import FakeCore, FakeSensor, RecordingApiClient
from .test_device_app import m as device_main

REPO_CONFIG = Path(__file__).resolve().parents[3] / "config"
MODELS = "models:\n  device_llm: q\n  embedding: e\n"


def write_config(folder: Path, base: str, local: str | None = None) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "config.yaml").write_text(base, encoding="utf-8")
    if local is not None:
        (folder / "config.local.yaml").write_text(local, encoding="utf-8")
    return folder


def device_config(folder: Path) -> DeviceConfig:
    return DeviceConfig.from_mapping(load_config(folder), base_dir=folder)


def test_config_local_yaml의_서버_주소를_읽는다(tmp_path):
    folder = write_config(tmp_path / "c", MODELS, "device:\n  server_url: https://10.0.0.5:8443\n")
    assert device_config(folder).server_url == "https://10.0.0.5:8443"


def test_config_local_yaml이_config_yaml의_서버_주소를_덮어쓴다(tmp_path):
    folder = write_config(tmp_path / "c", MODELS + "device:\n  server_url: http://base.test\n",
                          "device:\n  server_url: https://local.test\n")
    assert device_config(folder).server_url == "https://local.test"


def test_local에서_비워도_config_yaml의_값은_남는다(tmp_path):
    folder = write_config(tmp_path / "c", MODELS + "device:\n  server_url: http://base.test\n", "device:\n  server_url:\n")
    assert device_config(folder).server_url == "http://base.test"


def test_서버_주소가_없으면_config_local_yaml에_적으라고_안내한다(tmp_path):
    folder = write_config(tmp_path / "c", MODELS)
    with pytest.raises(DeviceConfigError, match=r"device\.server_url.*config\.local\.yaml"):
        device_config(folder)


def test_예시_설정을_그대로_복사하면_서버_주소가_비어_있다는_오류가_난다(tmp_path):
    # config.local.example.yaml에 device.server_url 키가 있고 값은 비어 있어야 한다(T-18: 서버 설치 후 확정)
    folder = tmp_path / "c"
    folder.mkdir()
    shutil.copy(REPO_CONFIG / "config.yaml", folder / "config.yaml")
    shutil.copy(REPO_CONFIG / "config.local.example.yaml", folder / "config.local.yaml")
    raw = load_config(folder)
    assert "server_url" in raw["device"] and raw["device"]["server_url"] is None
    with pytest.raises(DeviceConfigError, match=r"device\.server_url"):
        DeviceConfig.from_mapping(raw, base_dir=folder)


def test_서버_주소_앞뒤_공백은_버린다():
    config = DeviceConfig.from_mapping({"device": {"server_url": "  http://s  "},
                                        "models": {"device_llm": "q", "embedding": "e"}}, base_dir=Path("."))
    assert config.server_url == "http://s"


@pytest.mark.parametrize("value", ["", "   ", 8443, ["http://s"]])
def test_서버_주소가_문자열이_아니거나_비었으면_오류(value):
    with pytest.raises(DeviceConfigError, match=r"device\.server_url"):
        DeviceConfig.from_mapping({"device": {"server_url": value}, "models": {"device_llm": "q", "embedding": "e"}},
                                  base_dir=Path("."))


def test_서버_주소는_ServerApiClient의_base_url로_전달된다(tmp_path, monkeypatch):
    RecordingApiClient.made = []
    monkeypatch.setattr(device_main, "ServerApiClient", RecordingApiClient)
    config = DeviceConfig.from_mapping(
        {"device": {"server_url": "http://server.test:8000"}, "models": {"device_llm": "q", "embedding": "e"},
         "paths": {"data_root": "var"}}, base_dir=tmp_path)
    app = DeviceApp(config, core=FakeCore(), sensor=FakeSensor(),
                    transport=httpx.MockTransport(lambda request: httpx.Response(503)), allow_insecure_http=True)
    try:
        app.start()
    finally:
        app.stop()
    assert [call["base_url"] for call in RecordingApiClient.made] == ["http://server.test:8000"]
