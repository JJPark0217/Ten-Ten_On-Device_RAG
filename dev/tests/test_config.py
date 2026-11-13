from __future__ import annotations

import pytest

from ondevice_rag.ragcore.config import load_config


def _write(path, content: str) -> None:
    path.write_text(content, encoding="utf-8")


def test_load_config_recursively_merges_base_and_local(tmp_path):
    _write(
        tmp_path / "config.yaml",
        """
server:
  query_workers: 2
  https_port: 8443
models:
  device_llm: qwen-local
ingest:
  batch_size: 16
""",
    )
    _write(
        tmp_path / "config.local.yaml",
        """
server:
  query_workers: 4
device:
  server_url: https://example.local
""",
    )

    config = load_config(tmp_path)

    assert config["server"] == {"query_workers": 4, "https_port": 8443}
    assert config["models"]["device_llm"] == "qwen-local"
    assert config["ingest"]["batch_size"] == 16
    assert config["device"]["server_url"] == "https://example.local"


def test_null_local_value_does_not_clear_existing_default(tmp_path):
    _write(
        tmp_path / "config.yaml",
        """
server:
  query_workers: 2
  https_port: 8443
models:
  device_llm: qwen-local
""",
    )
    _write(
        tmp_path / "config.local.yaml",
        """
server:
  query_workers: 4
  https_port:
models:
  device_llm:
""",
    )

    config = load_config(tmp_path)

    assert config["server"]["query_workers"] == 4
    assert config["server"]["https_port"] == 8443
    assert config["models"]["device_llm"] == "qwen-local"


def test_null_local_section_does_not_clear_existing_section(tmp_path):
    _write(
        tmp_path / "config.yaml",
        """
models:
  device_llm: qwen-local
  embedding: e5-small
""",
    )
    _write(tmp_path / "config.local.yaml", "models:\n")

    config = load_config(tmp_path)

    assert config["models"] == {
        "device_llm": "qwen-local",
        "embedding": "e5-small",
    }


def test_new_local_only_null_key_is_retained(tmp_path):
    _write(tmp_path / "config.yaml", "models:\n  embedding: e5-small\n")
    _write(tmp_path / "config.local.yaml", "device:\n  server_url:\n")

    config = load_config(tmp_path)

    assert config["device"]["server_url"] is None


def test_null_local_key_absent_from_base_in_existing_section_is_retained(tmp_path):
    # 양쪽에 있는 섹션 안에서, base에 없는 키를 local이 null로 둔 경우 _merge의 null 분기를 거친다
    _write(tmp_path / "config.yaml", "server:\n  query_workers: 2\n")
    _write(tmp_path / "config.local.yaml", "server:\n  https_port:\n")

    config = load_config(tmp_path)

    assert config["server"] == {"query_workers": 2, "https_port": None}


def test_comment_only_local_config_keeps_base(tmp_path):
    _write(tmp_path / "config.yaml", "server:\n  query_workers: 2\n")
    _write(tmp_path / "config.local.yaml", "# 예시 파일을 복사해 전부 주석 처리함\n")

    config = load_config(tmp_path)

    assert config == {"server": {"query_workers": 2}}


def test_missing_local_config_returns_base(tmp_path):
    _write(tmp_path / "config.yaml", "server:\n  query_workers: 2\n")

    config = load_config(tmp_path)

    assert config == {"server": {"query_workers": 2}}


def test_missing_base_config_raises_file_not_found(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_config(tmp_path)


def test_non_mapping_base_yaml_raises_value_error(tmp_path):
    _write(tmp_path / "config.yaml", "- invalid-top-level\n")

    with pytest.raises(ValueError, match="최상위 값"):
        load_config(tmp_path)


def test_non_mapping_local_yaml_raises_value_error(tmp_path):
    _write(tmp_path / "config.yaml", "server:\n  query_workers: 2\n")
    _write(tmp_path / "config.local.yaml", "- invalid-top-level\n")

    with pytest.raises(ValueError, match="최상위 값"):
        load_config(tmp_path)
