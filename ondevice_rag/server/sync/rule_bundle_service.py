"""규칙 묶음(위험 키워드·동의어·장비·측정 항목 사전) 배포 서비스 (상세설계서 v4.1 5.7절, S-32).
설계: docs/S-32_RuleBundleService_구현_설계.md.

저장
- 원본(저장소): rules/v<버전>.json. 평평한 객체(version과 사전들이 같은 최상위). 구조는 ragcore.analysis.rule_loader.load_rules가
  검증하고, 서버는 사전 내용을 해석하지 않는다.
- 배포본: <data_root>/rules/<버전>.json = {"version": N, "dictionaries": {version을 뺀 나머지}}. 버전마다 파일이 남는다.
  지워도 되는 것은 현재 버전(server_settings.rules_version)보다 낮은 파일뿐이다. 잘못 배포한 묶음은 N+1로 다시 배포해 회수한다.
- 서버 설정: rules_version(정수 문자열)과 rules_sha256(배포본 내용의 정규 JSON 해시). 둘과 RULES_UPDATED bump를 한 커밋으로 쓴다.

순서: 파일을 먼저 쓰고(os.replace), DB 커밋을 마지막에 한다. 동기화 계획은 커밋된 rules_version만 싣기 때문에 계획이 가리키는 버전의
파일은 항상 있다. 커밋이 실패하면 N.json만 남는데(고아) 어떤 계획도 가리키지 않고, 같은 원본을 다시 publish하면 덮어쓴다.

요청 스레드가 함께 쓰는 객체이므로 연결을 들고 있지 않고 호출마다 새 연결을 열어 닫는다(bundle은 DB를 열지 않는다).
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import secrets
import sqlite3
import tempfile
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from ondevice_rag.ragcore.database import connect_database
from ondevice_rag.ragcore.domain.api_schemas import RuleBundle
from ondevice_rag.ragcore.domain.versions import MAX_RULES_VERSION, parse_rules_version
from ondevice_rag.server.storage.server_settings_repository import ServerSettingsRepository
from ondevice_rag.server.sync.db_version_ledger import DbVersionLedger

logger = logging.getLogger(__name__)

MAX_SOURCE_BYTES = 5 * 1024 * 1024        # 원본 파일 상한. 사전은 작아서 이보다 크면 잘못된 파일이다
_RULES_VERSION_KEY = "rules_version"
_RULES_SHA256_KEY = "rules_sha256"
_BUNDLE_FILE = re.compile(r"[0-9]+\.json")

_OK = "ok"                # 파일이 있고 내용(해시)이 같다
_DIFFERENT = "different"  # 읽히지만 내용이 다르다
_BROKEN = "broken"        # JSON·구조가 깨졌거나 version이 파일 이름과 다르다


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
    """NaN·Infinity·1e400·중복 키를 거절하는 JSON 파싱. 조용히 마지막 값을 쓰거나 null로 바뀌면 원본·배포본·해시가 갈라진다."""
    return json.loads(
        data.decode("utf-8"),
        parse_constant=_reject_constant,
        parse_float=_finite_float,
        object_pairs_hook=_no_duplicate_keys,
    )


def _canonical(version: int, dictionaries: dict[str, Any]) -> bytes:
    return json.dumps(
        {"version": version, "dictionaries": dictionaries},
        sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"),
    ).encode("utf-8")


def _digest(version: int, dictionaries: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical(version, dictionaries)).hexdigest()


def _serialize(version: int, dictionaries: dict[str, Any]) -> bytes:
    """배포 파일 내용. 해시와 같은 파싱 객체에서 만든다(pydantic 직렬화를 거치지 않는다)."""
    return json.dumps(
        {"version": version, "dictionaries": dictionaries},
        ensure_ascii=False, allow_nan=False, separators=(",", ":"),
    ).encode("utf-8")


def _check_version_argument(version: object) -> int:
    if type(version) is not int or not 1 <= version <= MAX_RULES_VERSION:
        raise ValueError(f"규칙 버전은 1 이상 {MAX_RULES_VERSION} 이하의 정수여야 합니다.")
    return version


class RuleBundleService:
    def __init__(self, database_path: str | Path, data_root: str | Path) -> None:
        self._database_path = database_path
        self._rules_dir = Path(data_root) / "rules"

    # ---- 읽기 ----
    def current_version(self) -> int | None:
        """server_settings.rules_version을 읽는다. 없거나 깨졌으면 None(깨진 값은 warning)."""
        conn = connect_database(self._database_path)
        try:
            raw = ServerSettingsRepository(conn).get(_RULES_VERSION_KEY)
        finally:
            conn.close()
        version = parse_rules_version(raw)
        if raw is not None and version is None:
            logger.warning("server_settings.rules_version이 규칙 버전 형식이 아닙니다")
        return version

    def bundle(self, version: int) -> RuleBundle | None:
        """배포한 규칙 묶음 파일을 읽는다. 파일이 없으면 None. DB는 읽지 않는다.

        open() 시점의 FileNotFoundError만 None이고 그 밖의 OSError는 그대로 올린다. 파일 안의 version이 요청과 다르면
        RuntimeError(파일 이름과 내용이 어긋난 데이터 이상), JSON·구조가 깨졌으면 ValueError(메시지에 파일 이름만 있고
        사전 내용은 없다).
        """
        number = _check_version_argument(version)
        path = self._rules_dir / f"{number}.json"
        try:
            with path.open("rb") as source:
                data = source.read(MAX_SOURCE_BYTES + 1)
        except FileNotFoundError:
            return None
        if len(data) > MAX_SOURCE_BYTES:
            raise ValueError(f"규칙 묶음 파일이 너무 큽니다: {path.name}")
        try:
            parsed = _strict_loads(data)
        except ValueError:
            raise ValueError(f"규칙 묶음 파일을 읽을 수 없습니다: {path.name}") from None
        if not isinstance(parsed, dict):
            raise ValueError(f"규칙 묶음 파일 형식이 맞지 않습니다: {path.name}")
        stored = parsed.get("version")
        if type(stored) is not int or stored != number:
            raise RuntimeError(f"규칙 묶음 파일 {path.name}의 version이 파일 이름과 다릅니다")
        try:
            return RuleBundle.model_validate(parsed)
        except ValidationError:
            raise ValueError(f"규칙 묶음 파일 형식이 맞지 않습니다: {path.name}") from None

    def current_bundle(self) -> RuleBundle | None:
        version = self.current_version()
        return None if version is None else self.bundle(version)

    # ---- 배포 ----
    def publish(self, source: str | Path) -> int:
        """원본 파일 하나를 배포하고 그 버전 번호를 돌려준다(같은 내용을 다시 배포하면 아무것도 바꾸지 않고 같은 번호).

        ValueError: 원본이 잘못됐거나(구조·값·크기), 현재보다 낮은 버전이거나, 같은 버전에 다른 내용이거나,
        server_settings.rules_version이 깨졌다. 아무것도 쓰지 않는다. OSError: 원본·배포 폴더 입출력 오류.
        sqlite3.Error: DB 잠금 대기 초과 등(OSError도 ValueError도 아니다).
        """
        if not isinstance(source, (str, Path)):
            raise TypeError("source는 str 또는 Path여야 합니다.")
        number, dictionaries = self._read_source(Path(source))
        digest = _digest(number, dictionaries)
        content = _serialize(number, dictionaries)

        conn = connect_database(self._database_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                settings = ServerSettingsRepository(conn)
                outcome = self._decide(settings, number, digest)
                if outcome.write_file:
                    self._write_deployed(number, content)
                if outcome.set_version:
                    settings.set(_RULES_VERSION_KEY, str(number))
                if outcome.set_digest:
                    settings.set(_RULES_SHA256_KEY, digest)
                if outcome.set_version:
                    DbVersionLedger.bump(conn, "RULES_UPDATED")
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
        finally:
            conn.close()

        if outcome.set_version:
            logger.info("규칙 묶음 %d 배포 (사전 %d개, %d바이트)", number, len(dictionaries), len(content))
        elif outcome.changed:
            logger.warning("규칙 묶음 %d의 배포 파일 또는 해시를 바로잡았습니다", number)
        else:
            logger.debug("규칙 묶음 %d는 이미 배포되어 있습니다", number)
        return number

    # ---- 내부 ----
    def _read_source(self, source: Path) -> tuple[int, dict[str, Any]]:
        """원본을 검증하고 (버전, version을 뺀 사전들)을 돌려준다. 상태를 바꾸지 않는다."""
        if source.stat().st_size > MAX_SOURCE_BYTES:
            raise ValueError(f"원본 파일이 너무 큽니다(최대 {MAX_SOURCE_BYTES}바이트)")
        with source.open("rb") as handle:
            data = handle.read(MAX_SOURCE_BYTES + 1)
        if len(data) > MAX_SOURCE_BYTES:
            raise ValueError(f"원본 파일이 너무 큽니다(최대 {MAX_SOURCE_BYTES}바이트)")
        try:
            parsed = _strict_loads(data)
        except ValueError as exc:
            raise ValueError(f"원본 파일을 JSON으로 읽을 수 없습니다: {exc}") from None
        if not isinstance(parsed, dict):
            raise ValueError("원본 최상위는 JSON 객체여야 합니다.")
        number = parsed.get("version")
        if type(number) is not int or not 1 <= number <= MAX_RULES_VERSION:
            raise ValueError(f"원본의 version은 1 이상 {MAX_RULES_VERSION} 이하의 정수여야 합니다.")
        dictionaries = {key: value for key, value in parsed.items() if key != "version"}
        # 구조 검증은 load_rules 하나가 한다. 검증한 바이트와 배포하는 바이트가 같도록 읽은 바이트를 임시 파일에 써서 넘긴다
        from ondevice_rag.ragcore.analysis.rule_loader import load_rules
        with tempfile.TemporaryDirectory(prefix="rules-check-") as folder:
            checked = Path(folder) / f"v{number}.json"
            checked.write_bytes(data)
            load_rules(checked)
        RuleBundle.model_validate({"version": number, "dictionaries": dictionaries})   # 형태 확인용(직렬화에는 쓰지 않는다)
        _serialize(number, dictionaries)          # 직렬화할 수 없는 값(짝 없는 서로게이트 등)은 잠금 전에 거절
        return number, dictionaries

    def _deployed_versions(self) -> list[int]:
        try:
            names = os.listdir(self._rules_dir)
        except FileNotFoundError:
            return []
        found = []
        for name in names:
            if _BUNDLE_FILE.fullmatch(name):
                version = parse_rules_version(name[:-len(".json")])
                if version is not None:
                    found.append(version)
        return found

    def _file_state(self, number: int, digest: str) -> str | None:
        """배포 파일을 읽어 내용을 digest와 견준다. 파일이 없으면 None. 그 밖의 OSError는 그대로 올린다."""
        path = self._rules_dir / f"{number}.json"
        try:
            with path.open("rb") as handle:
                data = handle.read(MAX_SOURCE_BYTES + 1)
        except FileNotFoundError:
            return None
        if len(data) > MAX_SOURCE_BYTES:
            return _BROKEN
        try:
            parsed = _strict_loads(data)
            if (not isinstance(parsed, dict) or type(parsed.get("version")) is not int or parsed["version"] != number
                    or not isinstance(parsed.get("dictionaries"), dict) or set(parsed) != {"version", "dictionaries"}):
                return _BROKEN
            return _OK if _digest(number, parsed["dictionaries"]) == digest else _DIFFERENT
        except ValueError:
            return _BROKEN

    def _decide(self, settings: ServerSettingsRepository, number: int, digest: str) -> "_Outcome":
        raw = settings.get(_RULES_VERSION_KEY)
        stored_digest = settings.get(_RULES_SHA256_KEY)
        current = parse_rules_version(raw)
        if raw is not None and current is None:
            # 깨진 값을 '없음'으로 보면 단말기가 이미 받은 버전보다 낮은 번호로 덮어쓸 수 있다
            logger.warning("server_settings.rules_version이 규칙 버전 형식이 아닙니다")
            raise ValueError("server_settings.rules_version 값이 깨졌습니다: 운영자가 고치세요.")
        deployed = self._deployed_versions()
        newest_file = max(deployed) if deployed else None
        floor = current if current is not None else newest_file    # DB만 초기화된 경우 배포 폴더가 두 번째 증인
        if floor is not None and number < floor:
            raise ValueError(f"현재 규칙 버전 {floor}보다 낮은 {number}은 배포할 수 없습니다. 더 높은 버전으로 올리세요.")

        if current == number:
            if stored_digest == digest:
                state = self._file_state(number, digest)
                if state == _OK:
                    return _Outcome(write_file=False, set_version=False, set_digest=False)       # 멱등
                return _Outcome(write_file=True, set_version=False, set_digest=False, changed=True)   # 파일만 복구
            if stored_digest is None:
                if self._file_state(number, digest) == _OK:
                    return _Outcome(write_file=False, set_version=False, set_digest=True, changed=True)
                raise ValueError(f"규칙 버전 {number}의 해시가 없고 배포 파일도 이 원본과 같지 않습니다. 버전을 올리세요.")
            raise ValueError(f"규칙 버전 {number}은 이미 다른 내용으로 배포되어 있습니다. 버전을 올리세요.")
        if current is None and newest_file == number:
            if self._file_state(number, digest) == _OK:
                return _Outcome(write_file=False, set_version=True, set_digest=True)         # 파일은 두고 DB만 커밋
            raise ValueError(f"배포 폴더에 이미 다른 내용의 규칙 버전 {number}이 있습니다. 버전을 올리세요.")
        return _Outcome(write_file=True, set_version=True, set_digest=True)

    def _write_deployed(self, number: int, content: bytes) -> None:
        """임시 파일에 쓰고 fsync한 뒤 os.replace로 바꾼다. 읽는 쪽은 옛 파일 전체나 새 파일 전체만 본다."""
        self._rules_dir.mkdir(parents=True, exist_ok=True)
        # 잠금을 잡은 뒤에만 남은 임시 파일을 치운다(잠금 전에 지우면 다른 프로세스가 쓰는 파일을 지울 수 있다)
        for stale in self._rules_dir.glob(".*.tmp"):
            try:
                stale.unlink()
            except OSError:
                logger.warning("남은 임시 파일을 지우지 못했습니다: %s", stale.name)
        temp = self._rules_dir / f".{number}.{secrets.token_hex(8)}.tmp"
        try:
            with temp.open("xb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, self._rules_dir / f"{number}.json")
        except BaseException:
            try:
                temp.unlink()
            except OSError:
                pass
            raise
        if os.name == "posix":        # rename이 DB 커밋보다 먼저 디스크에 남아야 한다. Windows에는 폴더 fsync가 없다
            fd = os.open(self._rules_dir, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)


class _Outcome:
    __slots__ = ("write_file", "set_version", "set_digest", "changed")

    def __init__(self, *, write_file: bool, set_version: bool, set_digest: bool, changed: bool = False) -> None:
        self.write_file = write_file
        self.set_version = set_version
        self.set_digest = set_digest
        self.changed = changed
