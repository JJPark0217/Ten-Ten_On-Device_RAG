"""Load config/config.yaml and optional config/config.local.yaml.

The local file overrides the committed defaults recursively. Environment-specific
paths and ports therefore stay out of the shared configuration.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml


def _merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _merge(result[key], value)
        else:
            result[key] = value
    return result


def load_config(config_dir: str | Path | None = None) -> dict[str, Any]:
    root = Path(config_dir) if config_dir else Path(__file__).resolve().parents[2] / "config"
    base_path = root / "config.yaml"
    local_path = root / "config.local.yaml"

    if not base_path.is_file():
        raise FileNotFoundError(f"기본 설정 파일이 없습니다: {base_path}")

    with base_path.open("r", encoding="utf-8") as stream:
        base = yaml.safe_load(stream) or {}
    if not isinstance(base, dict):
        raise ValueError("config.yaml의 최상위 값은 YAML 객체여야 합니다.")

    if local_path.is_file():
        with local_path.open("r", encoding="utf-8") as stream:
            local = yaml.safe_load(stream) or {}
        if not isinstance(local, dict):
            raise ValueError("config.local.yaml의 최상위 값은 YAML 객체여야 합니다.")
        return _merge(base, local)
    return base
