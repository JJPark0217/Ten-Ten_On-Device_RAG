"""Shared application configuration loading utilities.

Load config.yaml plus optional config.local.yaml. Values left blank in the local
file do not erase existing defaults; new local-only keys may remain None until
the application supplies or validates them.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml


def _merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge override values without mutating the base mapping.

    Nested mappings are merged by key. Non-None local values replace defaults.
    A None value preserves an existing non-None default, while a new local-only
    key with None is retained so the application can validate it at startup.
    """
    merged = dict(base)
    for key, value in override.items():
        current = merged.get(key)

        if value is None and current is not None:
            continue

        if isinstance(current, dict) and isinstance(value, dict):
            merged[key] = _merge(current, value)
        else:
            merged[key] = value
    return merged


def load_config(config_dir: str | Path | None = None) -> dict[str, Any]:
    """Load config.yaml and optional config.local.yaml."""
    root = (
        Path(config_dir)
        if config_dir is not None
        else Path(__file__).resolve().parents[2] / "config"
    )
    base_path = root / "config.yaml"
    local_path = root / "config.local.yaml"

    if not base_path.is_file():
        raise FileNotFoundError(f"기본 설정 파일이 없습니다: {base_path}")

    with base_path.open("r", encoding="utf-8") as stream:
        base = yaml.safe_load(stream) or {}
    if not isinstance(base, dict):
        raise ValueError("config.yaml의 최상위 값은 YAML 객체여야 합니다.")

    if not local_path.is_file():
        return base

    with local_path.open("r", encoding="utf-8") as stream:
        local = yaml.safe_load(stream) or {}
    if not isinstance(local, dict):
        raise ValueError("config.local.yaml의 최상위 값은 YAML 객체여야 합니다.")

    return _merge(base, local)
