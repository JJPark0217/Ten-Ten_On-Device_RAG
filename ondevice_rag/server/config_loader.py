"""Load config/config.yaml and optional config/config.local.yaml.

The local file overrides the committed defaults recursively. Environment-specific
paths and ports therefore stay out of the shared configuration.
- (번역) local 파일은 커밋된 기본값을 재귀적으로 덮어쓴다. 환경마다 다른 경로와 포트는
local 파일에 두면 되므로, 커밋되는 공유 설정에 넣지 않아도 된다.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

def _merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """base 위에 override를 '재귀적으로 덮어쓴' 새 딕셔너리를 반환한다.

    양쪽 값이 모두 딕셔너리이면 키 단위로 안쪽까지 병합하고, 그 밖의 값
    (숫자, 문자열, 리스트 등)은 'override 값으로 통째로 교체'한다.
    리스트는 이어 붙이지 않고 교체된다. 입력으로 받은 딕셔너리는 수정하지 않는다.
    """
    result = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _merge(result[key], value)
        else:
            result[key] = value
    return result

def load_config(config_dir: str | Path | None = None) -> dict[str, Any]:
    """config.yaml과 config.local.yaml을 합쳐 설정 딕셔너리를 반환한다.

    - config.yaml: 판정 기준값을 담은 필수 파일
    - config.local.yaml: 서버 주소·경로·포트처럼 환경마다 다른 값을 담은 선택 파일. 
    
    [중요] local 파일이 있으면 같은 키의 값이 config.yaml 값을 덮어쓴다.
    
    ---
    Args:
        config_dir: 설정 파일이 있는 폴더. 생략하면 저장소 루트의 config/를 쓴다.

    Returns:
        병합된 설정 딕셔너리.

    Raises:
        FileNotFoundError: config.yaml이 없을 때.
        ValueError: 두 파일 중 하나의 최상위 값이 YAML 객체(딕셔너리)가 아닐 때.
    """
    root = Path(config_dir) if config_dir else (Path(__file__).resolve().parents[2] / "config")
    base_path = root / "config.yaml"
    local_path = root / "config.local.yaml"

    if not base_path.is_file():
        raise FileNotFoundError(f"기본 설정 파일이 없습니다: {base_path}")

    with base_path.open("r", encoding="utf-8") as stream:
        base = yaml.safe_load(stream) or {} # base 객체에는 config.yaml의 내용이 딕셔너리 형태로 저장됨
    if not isinstance(base, dict):
        raise ValueError("config.yaml의 최상위 값은 YAML 객체여야 합니다.")

    if local_path.is_file():
        with local_path.open("r", encoding="utf-8") as stream:
            local = yaml.safe_load(stream) or {} # base 객체에는 config.local.yaml의 내용이 딕셔너리 형태로 저장됨
        if not isinstance(local, dict):
            raise ValueError("config.local.yaml의 최상위 값은 YAML 객체여야 합니다.")
        return _merge(base, local)
    return base
