"""동기화로 받아 저장한 규칙 묶음을 읽어 질의 파이프라인이 쓰는 평평한 dict로 돌려준다 (D-21 규칙 적재). 설계: docs/D-21_규칙_적재_구현_설계.md.

단말기는 서버가 준 RuleBundle({"version": N, "dictionaries": {…}})을 rules_dir/<버전>.json으로 그대로 저장한다(DeviceSyncAgent._save_rules).
규칙 로더(ragcore.analysis.rule_loader)는 최상위에 version과 사전이 함께 있는 평평한 형태를 검증한다. 이 모듈이 그 사이의 변환(펴기)과 검증을 맡는다:
    {"version": N, "dictionaries": D}  →  {**D, "version": N}   (D에 "version" 키가 있으면 거절)
구조·값 검증은 rule_loader.validate_rules 하나가 한다(서버 RuleBundleService.publish와 같은 기준). 이 모듈은 DB를 모르고 서버 패키지를 가져오지 않는다.
QueryPipeline(rule_bundle=dict)은 검증을 건너뛰므로 여기서 돌려주는 dict가 그 경로의 방어선이다.

예외: RuleFileMissing(FileNotFoundError) - 파일이 없음. RuleFileInvalid(ValueError) - 내용이 깨졌거나 검증에 실패함(메시지에 파일 이름과 사유만 있고
사전 내용은 없다). 그 밖의 OSError(권한·입출력)는 '깨짐'이 아니라 일시적일 수 있으므로 그대로 올린다.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from ondevice_rag.ragcore.analysis.rule_loader import default_rules_path, load_rules, validate_rules
from ondevice_rag.ragcore.domain.versions import MAX_RULES_VERSION

MAX_RULE_FILE_BYTES = 5 * 1024 * 1024      # 서버 원본 상한과 같다. 사전은 작아서 이보다 크면 잘못된 파일이다


class RuleFileMissing(FileNotFoundError):
    """규칙 파일이 없다(open() 시점의 FileNotFoundError)."""


class RuleFileInvalid(ValueError):
    """규칙 파일의 내용이 깨졌거나 규칙 형식에 맞지 않는다."""


def _reject_constant(name: str) -> Any:
    raise ValueError(f"JSON에 허용되지 않는 값입니다: {name}")


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):          # 1e400은 float('inf')가 된다
        raise ValueError("JSON에 유한하지 않은 수가 있습니다")
    return value


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("JSON에 같은 키가 두 번 있습니다")
        result[key] = value
    return result


def _strict_loads(data: bytes) -> Any:
    """NaN·Infinity·1e400·중복 키를 거절하는 JSON 파싱(서버 RuleBundleService와 같은 규칙. 단말기가 server/를 가져오지 않아 복제한다)."""
    return json.loads(data.decode("utf-8"), parse_constant=_reject_constant, parse_float=_finite_float,
                      object_pairs_hook=_no_duplicate_keys)


class DeviceRuleStore:
    def __init__(self, rules_dir: str | Path, packaged_path: str | Path | None = None) -> None:
        self._rules_dir = Path(rules_dir)
        self._packaged_path = Path(packaged_path) if packaged_path is not None else default_rules_path()

    def load(self, version: int) -> dict:
        """rules_dir/<version>.json을 읽어 {**dictionaries, "version": version}로 돌려준다.

        검증 순서: 크기 → 엄격 JSON → 최상위 키가 정확히 version·dictionaries → version이 요청과 같은 int → dictionaries가 dict이고
        "version" 키가 없음 → validate_rules. 하나라도 어기면 RuleFileInvalid."""
        if type(version) is not int or not 1 <= version <= MAX_RULES_VERSION:
            raise ValueError(f"규칙 버전은 1 이상 {MAX_RULES_VERSION} 이하의 정수여야 합니다.")
        path = self._rules_dir / f"{version}.json"
        try:
            with path.open("rb") as source:
                data = source.read(MAX_RULE_FILE_BYTES + 1)
        except FileNotFoundError:
            raise RuleFileMissing(f"규칙 파일이 없습니다: {path.name}") from None
        if len(data) > MAX_RULE_FILE_BYTES:
            raise RuleFileInvalid(f"규칙 파일이 너무 큽니다: {path.name}")
        try:
            parsed = _strict_loads(data)
        except ValueError:
            raise RuleFileInvalid(f"규칙 파일을 JSON으로 읽을 수 없습니다: {path.name}") from None
        if not isinstance(parsed, dict) or set(parsed) != {"version", "dictionaries"}:
            raise RuleFileInvalid(f"규칙 파일의 최상위 형식이 맞지 않습니다: {path.name}")
        stored = parsed["version"]
        if type(stored) is not int or stored != version:
            raise RuleFileInvalid(f"규칙 파일 {path.name}의 version이 파일 이름과 다릅니다")
        dictionaries = parsed["dictionaries"]
        if not isinstance(dictionaries, dict) or "version" in dictionaries:
            raise RuleFileInvalid(f"규칙 파일 {path.name}의 dictionaries 형식이 맞지 않습니다")
        flat = {**dictionaries, "version": version}
        try:
            return validate_rules(flat)
        except (ValueError, TypeError, AttributeError) as error:      # validate_rules의 메시지에는 사전 내용이 없다
            raise RuleFileInvalid(f"규칙 파일 {path.name}이 규칙 형식에 맞지 않습니다: {error}") from None

    def load_packaged(self) -> dict | None:
        """저장소(또는 설치 폴더)에 같이 들어 있는 기본 규칙 파일(rules/v1.json)을 읽는다. 파일이 없으면 None, 있는데 깨졌으면 RuleFileInvalid.

        동기화로 받은 규칙이 없거나 쓸 수 없을 때의 대체다. QueryPipeline에 이 판단을 맡기지 않는 까닭: 파일이 없을 때 경고 없이 내장 키워드로 돌고,
        깨졌을 때는 생성자가 예외를 내기 때문이다."""
        try:
            return load_rules(self._packaged_path)
        except FileNotFoundError:
            return None
        except ValueError as error:
            raise RuleFileInvalid(f"기본 규칙 파일이 규칙 형식에 맞지 않습니다: {self._packaged_path.name}: {error}") from None
