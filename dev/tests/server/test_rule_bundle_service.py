"""RuleBundleService 시험(S-32). 파일 DB + 실제 schema.sql + 임시 data_root. 설계: docs/S-32_RuleBundleService_구현_설계.md.

원본은 tmp_path에 만든 평평한 JSON(한글 사전 포함)이다. 판정(상태 불변)은 설정·ledger·배포 폴더 전체를 비교한다.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from ondevice_rag.ragcore.analysis.rule_loader import load_rules
from ondevice_rag.ragcore.database import connect_database
from ondevice_rag.ragcore.domain.api_schemas import RuleBundle, RuleRef
from ondevice_rag.ragcore.domain.versions import MAX_RULES_VERSION, parse_rules_version
from ondevice_rag.server.storage.server_settings_repository import ServerSettingsRepository
from ondevice_rag.server.sync import rule_bundle_service as module
from ondevice_rag.server.sync.db_version_ledger import DbVersionLedger
from ondevice_rag.server.sync.rule_bundle_service import MAX_SOURCE_BYTES, RuleBundleService
from ondevice_rag.server.sync.sync_planner import _rules_ref

ROOT = Path(__file__).resolve().parents[3]
SCHEMA = (ROOT / "ondevice_rag" / "server" / "storage" / "schema.sql").read_text(encoding="utf-8")
LOGGER = "ondevice_rag.server.sync.rule_bundle_service"
WORDS = ("화재", "폭발", "누수", "압력", "경보값")        # 사전 내용. 로그에 나오면 안 된다


def flat(version: int = 1, **over) -> dict:
    data = {
        "version": version,
        "risk_keywords": {"HIGH": ["화재", "폭발"], "MEDIUM": ["누수"]},
        "synonyms": {"압력": ["PRESSURE"]},
        "equipment": {"MEP-803A": ["803A"]},
        "measured_terms": ["압력"],
        "numeric_qualifier_groups": {"경보값": ["경보"]},
    }
    data.update(over)
    return data


def canonical_hash(version: int, dictionaries: dict) -> str:
    text = json.dumps({"version": version, "dictionaries": dictionaries}, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest.fixture
def db_path(tmp_path) -> Path:
    path = tmp_path / "server.db"
    conn = connect_database(path)
    conn.executescript(SCHEMA)
    conn.close()
    return path


@pytest.fixture
def data_root(tmp_path) -> Path:
    return tmp_path / "data"


@pytest.fixture
def rules_dir(data_root) -> Path:
    return data_root / "rules"


@pytest.fixture
def service(db_path, data_root) -> RuleBundleService:
    return RuleBundleService(db_path, data_root)


@pytest.fixture
def src(tmp_path):
    """원본을 만들어 경로를 돌려주는 함수. data가 dict면 JSON으로, str·bytes면 그대로 쓴다."""
    counter = iter(range(1, 10_000))

    def make(data=None, *, indent=None) -> Path:
        path = tmp_path / "source" / f"v{next(counter)}.json"
        path.parent.mkdir(exist_ok=True)
        payload = flat() if data is None else data
        if isinstance(payload, bytes):
            path.write_bytes(payload)
        elif isinstance(payload, str):
            path.write_text(payload, encoding="utf-8")
        else:
            path.write_text(json.dumps(payload, ensure_ascii=False, indent=indent), encoding="utf-8")
        return path
    return make


def settings_of(db_path) -> dict:
    conn = connect_database(db_path)
    try:
        return {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM server_settings ORDER BY key")}
    finally:
        conn.close()


def ledger_of(db_path) -> list[tuple]:
    conn = connect_database(db_path)
    try:
        return [(r["version"], r["change_type"]) for r in conn.execute("SELECT * FROM db_versions ORDER BY version")]
    finally:
        conn.close()


def files_of(rules_dir) -> dict:
    if not rules_dir.is_dir():
        return {}
    return {p.name: (p.read_bytes() if p.is_file() else "<dir>") for p in sorted(rules_dir.iterdir())}


def snapshot(db_path, rules_dir):
    return settings_of(db_path), ledger_of(db_path), files_of(rules_dir)


def put_setting(db_path, key, value) -> None:
    conn = connect_database(db_path)
    try:
        conn.execute("INSERT INTO server_settings(key, value) VALUES (?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))
        conn.commit()
    finally:
        conn.close()


def drop_setting(db_path, key) -> None:
    conn = connect_database(db_path)
    try:
        conn.execute("DELETE FROM server_settings WHERE key = ?", (key,))
        conn.commit()
    finally:
        conn.close()


def wipe_db(db_path) -> None:
    """DB만 초기화된 상태(설정·ledger 없음, 배포 폴더는 그대로)."""
    conn = connect_database(db_path)
    try:
        conn.execute("DELETE FROM server_settings")
        conn.execute("DELETE FROM db_versions")
        conn.commit()
    finally:
        conn.close()


def no_temp_files(rules_dir) -> bool:
    return not rules_dir.is_dir() or not [p for p in rules_dir.iterdir() if p.name.endswith(".tmp")]


# ---- 1. 정상 publish ----
def test_publish_writes_bundle_setting_hash_and_one_ledger_row(service, src, db_path, rules_dir):
    assert service.publish(src(flat(3))) == 3
    published = json.loads((rules_dir / "3.json").read_text(encoding="utf-8"))
    dictionaries = {k: v for k, v in flat(3).items() if k != "version"}
    assert published == {"version": 3, "dictionaries": dictionaries}
    assert "version" not in published["dictionaries"]
    assert "화재" in (rules_dir / "3.json").read_text(encoding="utf-8")        # \uXXXX로 이스케이프하지 않는다
    settings = settings_of(db_path)
    assert settings["rules_version"] == "3"
    assert settings["rules_sha256"] == canonical_hash(3, dictionaries)
    assert ledger_of(db_path) == [(1, "RULES_UPDATED")]
    assert service.current_version() == 3
    assert service.bundle(3) == RuleBundle(version=3, dictionaries=dictionaries)
    assert service.current_bundle() == service.bundle(3)


def test_publish_accepts_str_and_path(service, src):
    path = src(flat(2))
    assert service.publish(str(path)) == 2
    assert service.publish(path) == 2


# ---- 2. 첫 배포 전 ----
def test_before_first_publish(service, db_path, rules_dir):
    assert service.current_version() is None
    assert service.current_bundle() is None
    assert service.bundle(1) is None
    assert not rules_dir.exists() and not rules_dir.parent.exists()
    assert settings_of(db_path) == {} and ledger_of(db_path) == []


# ---- 3. 버전 올림 ----
def test_publish_newer_version_keeps_old_file(service, src, db_path, rules_dir):
    service.publish(src(flat(3)))
    service.publish(src(flat(4, measured_terms=["온도"])))
    assert service.bundle(3).dictionaries["measured_terms"] == ["압력"]
    assert service.bundle(4).dictionaries["measured_terms"] == ["온도"]
    assert service.current_version() == 4
    assert [row[1] for row in ledger_of(db_path)] == ["RULES_UPDATED", "RULES_UPDATED"]
    assert sorted(files_of(rules_dir)) == ["3.json", "4.json"]


# ---- 4. 멱등 ----
def test_republish_same_content_changes_nothing(service, src, db_path, rules_dir):
    path = src(flat(3))
    service.publish(path)
    old = rules_dir / "3.json"
    os.utime(old, (1_000_000_000, 1_000_000_000))
    before = snapshot(db_path, rules_dir)
    assert service.publish(path) == 3
    assert snapshot(db_path, rules_dir) == before
    assert old.stat().st_mtime == 1_000_000_000                   # 파일을 다시 쓰지 않는다


def test_same_content_with_other_key_order_and_indent_is_idempotent(service, src, db_path, rules_dir):
    service.publish(src(flat(3)))
    reordered = dict(reversed(list(flat(3).items())))
    reordered["risk_keywords"] = {"MEDIUM": ["누수"], "HIGH": ["화재", "폭발"]}
    before = snapshot(db_path, rules_dir)
    assert service.publish(src(reordered, indent=4)) == 3
    assert snapshot(db_path, rules_dir) == before


@pytest.mark.parametrize("changed", [1.0, True, "1", [1], None])
def test_value_type_change_is_different_content(service, src, db_path, rules_dir, changed):
    # 1, 1.0, true는 파이썬에서 ==이지만 JSON으로는 다른 값이다. dict 비교가 아니라 정규 JSON 해시로 견준다
    service.publish(src(flat(3, thresholds={"a": 1})))
    before = snapshot(db_path, rules_dir)
    with pytest.raises(ValueError):
        service.publish(src(flat(3, thresholds={"a": changed})))
    assert snapshot(db_path, rules_dir) == before


# ---- 5. 거절(상태 불변) ----
def _huge() -> bytes:
    return json.dumps(flat()).encode() + b" " * (MAX_SOURCE_BYTES + 1)


BAD_SOURCES = {
    "version 없음": {k: v for k, v in flat().items() if k != "version"},
    "version 0": flat(0), "version 음수": flat(-1), "version bool": flat(True), "version 문자열": flat("3"),
    "version 실수": flat(3.0), "version 상한 초과": flat(MAX_RULES_VERSION + 1),
    "risk_keywords 구조": flat(3, risk_keywords={"HIGH": "화재", "MEDIUM": []}),
    "risk_keywords 없음": {k: v for k, v in flat(3).items() if k != "risk_keywords"},
    "JSON 깨짐": "{",
    "빈 파일": "",
    "최상위 배열": "[1]",
    "NaN": '{"version":3,"risk_keywords":{"HIGH":[],"MEDIUM":[]},"x":NaN}',
    "Infinity": '{"version":3,"risk_keywords":{"HIGH":[],"MEDIUM":[]},"x":Infinity}',
    "큰 실수 1e400": '{"version":3,"risk_keywords":{"HIGH":[],"MEDIUM":[]},"x":1e400}',
    "큰 실수 -1e400": '{"version":3,"risk_keywords":{"HIGH":[],"MEDIUM":[]},"x":-1e400}',
    "중복 키(최상위)": '{"version":3,"version":4,"risk_keywords":{"HIGH":[],"MEDIUM":[]}}',
    "중복 키(안쪽)": '{"version":3,"risk_keywords":{"HIGH":[],"HIGH":["a"],"MEDIUM":[]}}',
    "UTF-8 아님": b"\xff\xfe{}",
    "짝 없는 서로게이트": '{"version":3,"risk_keywords":{"HIGH":[],"MEDIUM":[]},"x":"\\ud800"}',
    "5MiB 초과": _huge(),
}


@pytest.mark.parametrize("name", list(BAD_SOURCES))
def test_bad_source_is_rejected_and_nothing_changes(service, src, db_path, rules_dir, name):
    path = src(BAD_SOURCES[name])
    before = snapshot(db_path, rules_dir)
    with pytest.raises(ValueError):
        service.publish(path)
    assert snapshot(db_path, rules_dir) == before
    assert not rules_dir.exists()


def test_bad_source_after_a_publish_keeps_the_good_state(service, src, db_path, rules_dir):
    service.publish(src(flat(3)))
    before = snapshot(db_path, rules_dir)
    for bad in (flat(4, risk_keywords={}), "{", flat(2)):
        with pytest.raises(ValueError):
            service.publish(src(bad))
    assert snapshot(db_path, rules_dir) == before
    assert no_temp_files(rules_dir)


def test_missing_source_file_is_an_oserror(service, tmp_path, db_path, rules_dir):
    with pytest.raises(FileNotFoundError):
        service.publish(tmp_path / "없는파일.json")
    assert snapshot(db_path, rules_dir) == ({}, [], {})


@pytest.mark.parametrize("bad", [["rules/v1.json"], None, 3, b"x.json"])
def test_source_must_be_str_or_path(service, bad):
    with pytest.raises(TypeError):
        service.publish(bad)


def test_size_cap_is_checked_before_reading(service, src, monkeypatch):
    path = src(_huge())
    monkeypatch.setattr(Path, "open", lambda *a, **k: pytest.fail("읽기 전에 거절해야 합니다"))
    with pytest.raises(ValueError, match="너무 큽니다"):
        service.publish(path)


def test_size_cap_is_checked_on_what_was_read_too(service, src, monkeypatch):
    # stat 뒤에 파일이 커져도(검사와 읽기 사이 변경) 읽은 양으로 다시 막는다
    path = src(_huge())
    monkeypatch.setattr(Path, "stat", lambda self, **k: type("S", (), {"st_size": 10})())
    with pytest.raises(ValueError, match="너무 큽니다"):
        service.publish(path)


# ---- 6. 복구 ----
def _published(service, src, db_path, rules_dir, version=3):
    path = src(flat(version))
    service.publish(path)
    return path, snapshot(db_path, rules_dir)


@pytest.mark.parametrize("how", ["missing", "broken", "hand_edited"])
def test_recovery_rewrites_only_the_file(service, src, db_path, rules_dir, caplog, how):
    path, before = _published(service, src, db_path, rules_dir)
    target = rules_dir / "3.json"
    if how == "missing":
        target.unlink()
    elif how == "broken":
        target.write_bytes(b"{")
    else:
        target.write_text(json.dumps({"version": 3, "dictionaries": {"x": 1}}), encoding="utf-8")
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        assert service.publish(path) == 3
    assert snapshot(db_path, rules_dir) == before                      # DB(설정·ledger)는 그대로, 파일만 원래대로
    assert any(r.levelno == logging.WARNING for r in caplog.records)


def test_no_recovery_when_the_source_changed(service, src, db_path, rules_dir):
    _published(service, src, db_path, rules_dir)
    (rules_dir / "3.json").unlink()
    before = snapshot(db_path, rules_dir)
    with pytest.raises(ValueError):
        service.publish(src(flat(3, measured_terms=["온도"])))        # 해시가 다르면 복구가 아니라 거절
    assert snapshot(db_path, rules_dir) == before


def test_recovery_does_not_swallow_other_oserrors(service, src, db_path, rules_dir):
    path, _ = _published(service, src, db_path, rules_dir)
    (rules_dir / "3.json").unlink()
    (rules_dir / "3.json").mkdir()                                     # 읽으려 하면 PermissionError/IsADirectoryError
    before = snapshot(db_path, rules_dir)
    with pytest.raises(OSError) as info:
        service.publish(path)
    assert not isinstance(info.value, FileNotFoundError)
    assert snapshot(db_path, rules_dir) == before and (rules_dir / "3.json").is_dir()


# ---- 7. 판정표 ----
@pytest.mark.parametrize("raw", ["abc", "0", " 3", "+3", "3_0", "005", "", str(MAX_RULES_VERSION + 1), " 5", "-1"])
def test_broken_rules_version_is_rejected_without_touching_anything(service, src, db_path, rules_dir, raw):
    service.publish(src(flat(5)))
    put_setting(db_path, "rules_version", raw)
    before = snapshot(db_path, rules_dir)
    for version in (3, 5, 6):                                          # 낮은 버전도, 같은 버전도, 높은 버전도 거절
        with pytest.raises(ValueError, match="깨졌습니다"):
            service.publish(src(flat(version)))
    assert snapshot(db_path, rules_dir) == before
    assert (rules_dir / "5.json").exists() and not (rules_dir / "3.json").exists()


def test_older_version_than_current_is_rejected(service, src, db_path, rules_dir):
    service.publish(src(flat(5)))
    before = snapshot(db_path, rules_dir)
    with pytest.raises(ValueError, match="낮은"):
        service.publish(src(flat(4)))
    assert snapshot(db_path, rules_dir) == before


def test_same_version_other_content_is_rejected(service, src, db_path, rules_dir):
    service.publish(src(flat(5)))
    before = snapshot(db_path, rules_dir)
    with pytest.raises(ValueError, match="다른 내용"):
        service.publish(src(flat(5, measured_terms=["온도"])))
    assert snapshot(db_path, rules_dir) == before


def test_db_reset_with_leftover_files_uses_the_newest_file_as_the_floor(service, src, db_path, rules_dir):
    service.publish(src(flat(7)))
    wipe_db(db_path)
    before = snapshot(db_path, rules_dir)
    with pytest.raises(ValueError, match="낮은"):
        service.publish(src(flat(3)))
    assert snapshot(db_path, rules_dir) == before

    # 같은 내용이면 파일은 두고 DB만 다시 쓴다
    os.utime(rules_dir / "7.json", (1_000_000_000, 1_000_000_000))
    files = files_of(rules_dir)
    assert service.publish(src(flat(7))) == 7
    assert files_of(rules_dir) == files and (rules_dir / "7.json").stat().st_mtime == 1_000_000_000
    assert settings_of(db_path)["rules_version"] == "7"
    assert ledger_of(db_path) == [(1, "RULES_UPDATED")]


def test_db_reset_never_overwrites_a_deployed_version_with_other_content(service, src, db_path, rules_dir):
    service.publish(src(flat(7)))
    wipe_db(db_path)
    before = snapshot(db_path, rules_dir)
    with pytest.raises(ValueError, match="다른 내용"):
        service.publish(src(flat(7, measured_terms=["온도"])))
    assert snapshot(db_path, rules_dir) == before


def test_db_reset_then_a_higher_version_proceeds(service, src, db_path, rules_dir):
    service.publish(src(flat(7)))
    wipe_db(db_path)
    assert service.publish(src(flat(8))) == 8
    assert service.current_version() == 8 and sorted(files_of(rules_dir)) == ["7.json", "8.json"]


def test_orphan_file_above_current_is_overwritten(service, src, db_path, rules_dir):
    service.publish(src(flat(5)))
    (rules_dir / "7.json").write_text("고아", encoding="utf-8")        # 커밋 실패로 남은 고아(어떤 계획도 가리킨 적 없음)
    assert service.publish(src(flat(7))) == 7
    assert service.bundle(7) == RuleBundle(version=7, dictionaries={k: v for k, v in flat(7).items() if k != "version"})
    assert service.current_version() == 7


def test_orphan_file_above_current_does_not_block_a_lower_new_version(service, src, db_path, rules_dir):
    service.publish(src(flat(5)))
    (rules_dir / "7.json").write_text("고아", encoding="utf-8")
    assert service.publish(src(flat(6))) == 6                          # 하한은 DB의 현재 버전(5)이다
    assert (rules_dir / "7.json").read_text(encoding="utf-8") == "고아"


def test_missing_hash_with_matching_file_only_fills_the_hash(service, src, db_path, rules_dir):
    path, before = _published(service, src, db_path, rules_dir)
    drop_setting(db_path, "rules_sha256")
    files = files_of(rules_dir)
    assert service.publish(path) == 3
    assert settings_of(db_path) == before[0] and ledger_of(db_path) == before[1]     # bump 없음
    assert files_of(rules_dir) == files


def test_missing_hash_with_other_file_content_is_rejected(service, src, db_path, rules_dir):
    path, _ = _published(service, src, db_path, rules_dir)
    drop_setting(db_path, "rules_sha256")
    (rules_dir / "3.json").write_text(json.dumps({"version": 3, "dictionaries": {"x": 1}}), encoding="utf-8")
    before = snapshot(db_path, rules_dir)
    with pytest.raises(ValueError):
        service.publish(path)
    assert snapshot(db_path, rules_dir) == before


def test_missing_hash_with_missing_file_is_rejected(service, src, db_path, rules_dir):
    path, _ = _published(service, src, db_path, rules_dir)
    drop_setting(db_path, "rules_sha256")
    (rules_dir / "3.json").unlink()
    before = snapshot(db_path, rules_dir)
    with pytest.raises(ValueError):
        service.publish(path)
    assert snapshot(db_path, rules_dir) == before


def test_other_stored_hash_with_same_version_is_rejected_even_if_the_file_matches(service, src, db_path, rules_dir):
    path, _ = _published(service, src, db_path, rules_dir)
    put_setting(db_path, "rules_sha256", "0" * 64)
    before = snapshot(db_path, rules_dir)
    with pytest.raises(ValueError):
        service.publish(path)
    assert snapshot(db_path, rules_dir) == before


def test_decisions_are_made_inside_the_write_lock(service, src, db_path, rules_dir, monkeypatch):
    # 다른 연결이 쓰기 잠금을 쥔 동안 publish는 기다린다. 그 사이 상태가 바뀌어도(5 배포) 잠금 안에서 판정해 낮은 3을 거절한다
    real = module.connect_database
    monkeypatch.setattr(module, "connect_database", lambda p: real(p, timeout=5))
    holder = connect_database(db_path)
    holder.execute("BEGIN IMMEDIATE")
    result: dict = {}

    def run():
        try:
            result["value"] = service.publish(src(flat(3)))
        except BaseException as exc:          # noqa: BLE001
            result["error"] = exc

    thread = threading.Thread(target=run)
    thread.start()
    time.sleep(0.3)
    holder.execute("INSERT INTO server_settings(key, value) VALUES ('rules_version', '5')")
    holder.commit()
    thread.join(10)
    assert isinstance(result.get("error"), ValueError) and "낮은" in str(result["error"])


# ---- 8. 원자성 ----
def test_replace_failure_leaves_no_state_and_no_temp_file(service, src, db_path, rules_dir, monkeypatch):
    def broken(*args, **kwargs):
        raise OSError("replace 실패")
    monkeypatch.setattr(module.os, "replace", broken)
    with pytest.raises(OSError, match="replace"):
        service.publish(src(flat(3)))
    assert settings_of(db_path) == {} and ledger_of(db_path) == []
    assert no_temp_files(rules_dir) and not (rules_dir / "3.json").exists()


def test_fsync_failure_cleans_the_temp_file(service, src, db_path, rules_dir, monkeypatch):
    def broken(*args, **kwargs):
        raise OSError("fsync 실패")
    monkeypatch.setattr(module.os, "fsync", broken)
    with pytest.raises(OSError, match="fsync"):
        service.publish(src(flat(3)))
    assert settings_of(db_path) == {} and ledger_of(db_path) == []
    assert no_temp_files(rules_dir) and not (rules_dir / "3.json").exists()


def test_mkdir_failure_leaves_no_state(service, src, db_path, data_root):
    data_root.mkdir()
    (data_root / "rules").write_text("폴더가 아니라 파일", encoding="utf-8")
    with pytest.raises(OSError):
        service.publish(src(flat(3)))
    assert settings_of(db_path) == {} and ledger_of(db_path) == []


class _CommitProxy:
    """연결을 감싸 commit을 가로챈다(sqlite3.Connection의 속성은 바꿀 수 없다)."""

    def __init__(self, real, events, fail):
        self._real, self._events, self._fail = real, events, fail

    def __getattr__(self, name):
        return getattr(self._real, name)

    def commit(self):
        self._events.append("commit")
        if self._fail:
            raise sqlite3.OperationalError("disk I/O error")
        return self._real.commit()


def test_commit_failure_leaves_an_orphan_file_and_a_retry_works(service, src, db_path, rules_dir, monkeypatch):
    real = module.connect_database
    state = {"fail": True}
    monkeypatch.setattr(module, "connect_database", lambda p: _CommitProxy(real(p), [], state["fail"]))
    path = src(flat(3))
    with pytest.raises(sqlite3.OperationalError):
        service.publish(path)
    assert settings_of(db_path) == {} and ledger_of(db_path) == []     # DB는 그대로
    assert (rules_dir / "3.json").exists() and no_temp_files(rules_dir)  # 파일 N.json만 남는다(고아, 지우지 않는다)
    assert service.bundle(3) is not None and service.current_version() is None   # 계획은 이 버전을 가리키지 않는다
    state["fail"] = False
    assert service.publish(path) == 3                                  # 같은 원본으로 다시 배포하면 덮어쓰고 커밋한다
    assert settings_of(db_path)["rules_version"] == "3" and ledger_of(db_path) == [(1, "RULES_UPDATED")]


def test_ledger_failure_rolls_the_settings_back(service, src, db_path, rules_dir, monkeypatch):
    def broken(conn, change_type, doc_id=None):
        raise sqlite3.IntegrityError("bump 실패")
    monkeypatch.setattr(DbVersionLedger, "bump", staticmethod(broken))
    with pytest.raises(sqlite3.IntegrityError):
        service.publish(src(flat(3)))
    assert settings_of(db_path) == {} and ledger_of(db_path) == []     # 설정만 커밋되는 일이 없다
    assert (rules_dir / "3.json").exists()                             # 고아


@pytest.mark.skipif(os.name != "posix", reason="폴더 fsync는 POSIX에만 있다")
def test_directory_fsync_happens_after_replace_and_before_commit(service, src, db_path, monkeypatch):
    events: list[str] = []
    real_replace, real_fsync, real_connect = os.replace, os.fsync, module.connect_database
    monkeypatch.setattr(module.os, "replace", lambda a, b: (events.append("replace"), real_replace(a, b))[1])
    monkeypatch.setattr(module.os, "fsync", lambda fd: (events.append("fsync"), real_fsync(fd))[1])
    monkeypatch.setattr(module, "connect_database", lambda p: _CommitProxy(real_connect(p), events, False))
    service.publish(src(flat(3)))
    assert events == ["fsync", "replace", "fsync", "commit"]


# ---- 9. 임시 파일 정리 위치 ----
def test_stale_temp_files_are_removed_only_after_the_lock_is_taken(service, src, db_path, rules_dir, monkeypatch):
    rules_dir.mkdir(parents=True)
    stale = rules_dir / ".9.deadbeef.tmp"
    stale.write_text("다른 프로세스가 쓰는 중", encoding="utf-8")
    real = module.connect_database
    monkeypatch.setattr(module, "connect_database", lambda p: real(p, timeout=5))
    holder = connect_database(db_path)
    holder.execute("BEGIN IMMEDIATE")
    thread = threading.Thread(target=lambda: service.publish(src(flat(3))))
    thread.start()
    time.sleep(0.4)
    assert stale.exists()                                              # 잠금을 기다리는 동안은 건드리지 않는다
    holder.rollback()
    thread.join(10)
    assert not thread.is_alive() and not stale.exists() and (rules_dir / "3.json").exists()


# ---- 10. bundle() 읽기 ----
def _deploy_raw(rules_dir, version, content) -> None:
    rules_dir.mkdir(parents=True, exist_ok=True)
    data = content if isinstance(content, bytes) else (content if isinstance(content, str) else json.dumps(content))
    (rules_dir / f"{version}.json").write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))


def test_bundle_missing_file_is_none_even_if_exists_lies(service, rules_dir, monkeypatch):
    assert service.bundle(5) is None
    monkeypatch.setattr(Path, "exists", lambda self: True)             # exists()를 먼저 보지 않는다
    assert service.bundle(5) is None


def test_bundle_does_not_trust_exists(service, rules_dir, monkeypatch):
    _deploy_raw(rules_dir, 5, {"version": 5, "dictionaries": {"a": 1}})
    monkeypatch.setattr(Path, "exists", lambda self: False)
    assert service.bundle(5) == RuleBundle(version=5, dictionaries={"a": 1})


def test_bundle_other_oserrors_are_raised_not_none(service, rules_dir):
    (rules_dir / "5.json").mkdir(parents=True)                         # 파일 대신 폴더: FileNotFoundError가 아닌 OSError
    with pytest.raises(OSError) as info:
        service.bundle(5)
    assert not isinstance(info.value, FileNotFoundError)


@pytest.mark.parametrize("content", [
    {"version": 4, "dictionaries": {}}, {"version": "5", "dictionaries": {}}, {"version": True, "dictionaries": {}},
    {"version": 5.0, "dictionaries": {}}, {"dictionaries": {}}, {"version": None, "dictionaries": {}},
])
def test_bundle_version_inside_the_file_must_match_the_name(service, rules_dir, content):
    _deploy_raw(rules_dir, 5, content)
    with pytest.raises(RuntimeError):
        service.bundle(5)


@pytest.mark.parametrize("content", [
    "{", "", "[1]", '{"version":5,"dictionaries":{"x":NaN}}', '{"version":5,"dictionaries":{"x":1e400}}',
    '{"version":5,"version":5,"dictionaries":{}}', {"version": 5, "dictionaries": ["화재"]},
    {"version": 5, "dictionaries": "화재"}, {"version": 5}, b"\xff",
])
def test_bundle_broken_content_is_a_valueerror_without_dictionary_text(service, rules_dir, content):
    _deploy_raw(rules_dir, 5, content)
    with pytest.raises(ValueError) as info:
        service.bundle(5)
    assert "화재" not in str(info.value) and "5.json" in str(info.value)


def test_bundle_too_large_file_is_a_valueerror(service, rules_dir):
    _deploy_raw(rules_dir, 5, b'{"version":5,"dictionaries":{}}' + b" " * (MAX_SOURCE_BYTES + 1))
    with pytest.raises(ValueError, match="너무 큽니다"):
        service.bundle(5)


@pytest.mark.parametrize("bad", [True, False, 0, -1, "3", 3.0, None, MAX_RULES_VERSION + 1, "../x", "1/../2"])
def test_bundle_argument_is_validated(service, bad):
    with pytest.raises(ValueError):
        service.bundle(bad)


def test_bundle_accepts_the_upper_bound_argument(service):
    assert service.bundle(MAX_RULES_VERSION) is None


def test_bundle_has_no_current_version_restriction(service, src):
    service.publish(src(flat(3)))
    service.publish(src(flat(4)))
    assert service.bundle(3) is not None and service.bundle(4) is not None


# ---- 11. 동시성 ----
def test_readers_never_see_a_partial_file_while_publishing(service, src, rules_dir):
    service.publish(src(flat(1)))
    expected = service.bundle(1)
    stop = threading.Event()
    seen: list = []

    def reader():
        while not stop.is_set():
            try:
                seen.append(service.bundle(1))
            except BaseException as exc:      # noqa: BLE001
                seen.append(exc)

    threads = [threading.Thread(target=reader) for _ in range(4)]
    for t in threads:
        t.start()
    for version in range(2, 7):
        service.publish(src(flat(version)))
    stop.set()
    for t in threads:
        t.join(10)
    assert seen and all(item == expected for item in seen)
    assert service.current_version() == 6


def test_two_concurrent_publishes_of_the_same_version_bump_once(service, src, db_path, rules_dir):
    path = src(flat(3))
    barrier = threading.Barrier(2)
    results: list = []

    def run():
        barrier.wait()
        try:
            results.append(service.publish(path))
        except BaseException as exc:          # noqa: BLE001
            results.append(exc)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert results == [3, 3]
    assert ledger_of(db_path) == [(1, "RULES_UPDATED")] and service.bundle(3) is not None


def test_publish_under_a_db_write_lock_raises_sqlite_error_and_changes_nothing(service, src, db_path, rules_dir, monkeypatch):
    # S-40 인계의 근거: 잠금 대기 초과는 OSError도 ValueError도 아닌 sqlite3.OperationalError다
    real = module.connect_database
    monkeypatch.setattr(module, "connect_database", lambda p: real(p, timeout=0.2))
    holder = connect_database(db_path)
    holder.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(sqlite3.OperationalError) as info:
            service.publish(src(flat(3)))
    finally:
        holder.rollback()
        holder.close()
    assert not isinstance(info.value, (OSError, ValueError))
    assert snapshot(db_path, rules_dir) == ({}, [], {})


# ---- 12. 연결 관리 ----
class _Spy:
    def __init__(self, real, log):
        self._real, self._log = real, log

    def __getattr__(self, name):
        return getattr(self._real, name)

    def close(self):
        self._log.append("close")
        return self._real.close()


def _spy_connect(monkeypatch):
    log: list[str] = []
    real = module.connect_database

    def connect(path):
        log.append("open")
        return _Spy(real(path), log)
    monkeypatch.setattr(module, "connect_database", connect)
    return log


def test_bundle_never_opens_a_database_connection(service, src, monkeypatch):
    service.publish(src(flat(3)))
    log = _spy_connect(monkeypatch)
    service.bundle(3)
    service.bundle(9)
    assert log == []


def test_each_call_opens_and_closes_its_own_connection(service, src, monkeypatch):
    log = _spy_connect(monkeypatch)
    service.publish(src(flat(3)))
    assert log == ["open", "close"]
    log.clear()
    service.current_version()
    assert log == ["open", "close"]
    log.clear()
    service.current_bundle()
    assert log == ["open", "close"]
    log.clear()
    service.publish(src(flat(3)))                                      # 멱등 경로도 닫는다
    with pytest.raises(ValueError):
        service.publish(src(flat(2)))                                  # 예외 경로도 닫는다
    assert log == ["open", "close", "open", "close"]


def test_read_only_calls_do_not_change_the_database(service, src, db_path, rules_dir):
    service.publish(src(flat(3)))
    before = snapshot(db_path, rules_dir)
    service.current_version(); service.current_bundle(); service.bundle(3); service.bundle(4)
    assert snapshot(db_path, rules_dir) == before


# ---- 13. 로그 ----
def test_logs_never_contain_dictionary_words(service, src, db_path, rules_dir, caplog):
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        service.publish(src(flat(3)))
        service.publish(src(flat(3)))
        (rules_dir / "3.json").unlink()
        service.publish(src(flat(3)))
        with pytest.raises(ValueError):
            service.publish(src(flat(2)))
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert text and not any(word in text for word in WORDS)


def test_success_logs_info_once_and_idempotent_logs_no_info(service, src, caplog):
    path = src(flat(3))
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        service.publish(path)
        infos = [r for r in caplog.records if r.levelno == logging.INFO]
        assert len(infos) == 1 and "3" in infos[0].getMessage()
        caplog.clear()
        service.publish(path)
    assert not [r for r in caplog.records if r.levelno >= logging.INFO]


# ---- 14. 해석 일치 ----
PARSE_CASES = [
    ("3", 3), (" 3", None), ("+3", None), ("3_0", None), ("007", None), ("１２", None), ("", None), (None, None),
    ("0", None), ("-1", None), ("1" * 4300, None), ("1" * 4301, None), (str(MAX_RULES_VERSION), MAX_RULES_VERSION),
    (str(MAX_RULES_VERSION + 1), None), ("3 ", None), ("3\n", None), ("²", None), ("1", 1), ("3.0", None),
    ("9" * 19, None), ("9" * 20, None), (3, None),
]


@pytest.mark.parametrize("raw,expected", PARSE_CASES)
def test_parse_rules_version(raw, expected):
    assert parse_rules_version(raw) == expected


@pytest.mark.parametrize("raw,expected", [c for c in PARSE_CASES if isinstance(c[0], (str, type(None)))])
def test_planner_and_service_read_rules_version_the_same_way(service, db_path, raw, expected):
    if raw is not None:
        put_setting(db_path, "rules_version", raw)
    conn = connect_database(db_path)
    try:
        ref = _rules_ref(ServerSettingsRepository(conn))
    finally:
        conn.close()
    assert service.current_version() == expected
    assert ref == (None if expected is None else RuleRef(version=expected))


@pytest.mark.parametrize("raw", [" 3", "abc", "0", "007"])
def test_current_version_warns_on_a_broken_value_but_not_on_a_missing_one(service, db_path, caplog, raw):
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        assert service.current_version() is None
    assert not caplog.records
    put_setting(db_path, "rules_version", raw)
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        assert service.current_version() is None
    assert [r.levelno for r in caplog.records] == [logging.WARNING]


def test_planner_module_does_not_pull_in_the_rule_service_or_loader():
    code = ("import sys; import ondevice_rag.server.sync.sync_planner; "
            "bad = [m for m in ('ondevice_rag.server.sync.rule_bundle_service', 'ondevice_rag.ragcore.analysis.rule_loader') "
            "if m in sys.modules]; assert not bad, bad")
    result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_importing_the_service_does_not_load_the_rule_loader():
    code = ("import sys; import ondevice_rag.server.sync.rule_bundle_service; "
            "assert 'ondevice_rag.ragcore.analysis.rule_loader' not in sys.modules")
    result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


# ---- 15. 계획 연결(S-33) ----
def test_plan_points_at_the_published_version_and_its_file_exists(service, src, db_path):
    def ref():
        conn = connect_database(db_path)
        try:
            return _rules_ref(ServerSettingsRepository(conn))
        finally:
            conn.close()

    assert ref() is None
    service.publish(src(flat(3)))
    assert ref() == RuleRef(version=3) and service.bundle(ref().version) is not None
    service.publish(src(flat(4)))
    assert ref() == RuleRef(version=4) and service.bundle(ref().version) is not None
    assert service.bundle(3) is not None                               # 계획 뒤 새 버전을 배포해도 옛 파일은 남는다


# ---- 16. 단말기 연결 ----
def test_bundle_json_round_trips_as_the_device_stores_it(service, src):
    service.publish(src(flat(3)))
    bundle = service.bundle(3)
    assert RuleBundle.model_validate_json(bundle.model_dump_json()) == bundle


def test_deployed_file_is_not_flat_so_load_rules_rejects_it_and_the_device_flattens_it_first(service, src, rules_dir):
    # 서버가 배포하는 {version, dictionaries}는 load_rules가 읽는 평평한 형태가 아니다. 단말기 적재 코드(DeviceRuleStore)가
    # {**dictionaries, "version": N}로 펴서 validate_rules에 넘긴다(D-21). 이 계약이 바뀌면 이 시험이 알려 준다
    from ondevice_rag.device.sync.device_rule_store import DeviceRuleStore
    service.publish(src(flat(3)))
    with pytest.raises(ValueError):
        load_rules(rules_dir / "3.json")
    assert DeviceRuleStore(rules_dir).load(3) == flat(3)


def test_flattened_deployed_bundle_is_accepted_by_load_rules(service, src, tmp_path):
    service.publish(src(flat(3)))
    bundle = service.bundle(3)
    assert "version" not in bundle.dictionaries                        # 펼칠 때 version 키가 겹치지 않는다
    flattened = tmp_path / "flat.json"
    flattened.write_text(json.dumps({**bundle.dictionaries, "version": bundle.version}, ensure_ascii=False), encoding="utf-8")
    assert load_rules(flattened)["risk_keywords"]["HIGH"] == ["화재", "폭발"]


def test_publishing_the_repository_rules_file_works(service, db_path, rules_dir):
    source = ROOT / "rules" / "v1.json"
    assert service.publish(source) == 1
    original = json.loads(source.read_text(encoding="utf-8"))
    assert service.bundle(1).dictionaries == {k: v for k, v in original.items() if k != "version"}
    assert service.publish(source) == 1 and ledger_of(db_path) == [(1, "RULES_UPDATED")]


# ---- 변이 시험(Sonnet)에서 살아남은 구멍을 막는 시험 ----
def test_db_reset_floor_is_the_highest_leftover_file(service, src, db_path, rules_dir):
    service.publish(src(flat(3)))
    service.publish(src(flat(5)))
    wipe_db(db_path)
    before = snapshot(db_path, rules_dir)
    with pytest.raises(ValueError, match="낮은"):
        service.publish(src(flat(4)))                                  # 가장 낮은 파일(3)이 아니라 가장 높은 파일(5)이 하한
    assert snapshot(db_path, rules_dir) == before
    assert service.publish(src(flat(5))) == 5                          # 같은 내용이면 DB만 복구
    assert service.publish(src(flat(6))) == 6


def test_file_names_that_are_not_canonical_versions_do_not_set_the_floor(service, src, db_path, rules_dir):
    rules_dir.mkdir(parents=True)
    for name in ("007.json", "5.json.bak", "0.json", f"{'9' * 25}.json", f"{MAX_RULES_VERSION + 1}.json", "x.json"):
        (rules_dir / name).write_text("{}", encoding="utf-8")
    assert service.publish(src(flat(3))) == 3                          # 하한 없음으로 진행


def _republish_restores(service, src, db_path, rules_dir, damage) -> None:
    path = src(flat(5))
    service.publish(path)
    target = rules_dir / "5.json"
    original = target.read_bytes()
    before = settings_of(db_path), ledger_of(db_path)
    damage(target, original)
    assert service.publish(path) == 5
    assert target.read_bytes() == original                             # 정확한 바이트로 복구
    assert (settings_of(db_path), ledger_of(db_path)) == before        # DB는 그대로


def test_recovery_rewrites_a_file_whose_inner_version_differs_from_its_name(service, src, db_path, rules_dir):
    def damage(target, original):
        data = json.loads(original)
        data["version"] = 6
        target.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    _republish_restores(service, src, db_path, rules_dir, damage)


def test_recovery_rewrites_a_file_with_an_extra_top_level_key(service, src, db_path, rules_dir):
    def damage(target, original):
        data = json.loads(original)
        data["extra"] = 1
        target.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    _republish_restores(service, src, db_path, rules_dir, damage)


def test_recovery_rewrites_an_oversized_deployed_file(service, src, db_path, rules_dir):
    _republish_restores(service, src, db_path, rules_dir,
                        lambda target, original: target.write_bytes(original + b" " * (MAX_SOURCE_BYTES + 1)))


def test_temp_file_is_created_next_to_the_target(service, src, rules_dir, monkeypatch):
    real, seen = os.replace, []

    def spy(a, b):
        seen.append((Path(a).parent, Path(b).parent, Path(b).name))
        return real(a, b)
    monkeypatch.setattr(module.os, "replace", spy)
    service.publish(src(flat(3)))
    assert seen == [(rules_dir, rules_dir, "3.json")]                  # 같은 폴더여야 replace가 원자적이다


def test_deployed_bytes_are_exactly_json_dumps_of_the_parsed_object(service, src, rules_dir):
    # 지수 표기가 pydantic(1e-7)과 json.dumps(1e-07)에서 다르다. 해시와 같은 객체에서 json.dumps로 만든다
    source = flat(3, thresholds={"a": 1e-7, "b": 1.5, "c": 10**20})
    service.publish(src(source))
    dictionaries = {k: v for k, v in source.items() if k != "version"}
    expected = json.dumps({"version": 3, "dictionaries": dictionaries}, ensure_ascii=False, allow_nan=False,
                          separators=(",", ":")).encode("utf-8")
    assert (rules_dir / "3.json").read_bytes() == expected


def test_bundle_unparsable_json_message_has_no_content(service, rules_dir):
    _deploy_raw(rules_dir, 5, '{"version":5,"dictionaries":{"비밀단어":[')
    with pytest.raises(ValueError) as info:
        service.bundle(5)
    assert "비밀단어" not in str(info.value) and "5.json" in str(info.value)


def test_publish_with_a_broken_rules_version_logs_one_warning(service, src, db_path, caplog):
    put_setting(db_path, "rules_version", " 5")
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        with pytest.raises(ValueError):
            service.publish(src(flat(6)))
    assert [r.levelno for r in caplog.records] == [logging.WARNING]


def test_the_validated_object_is_the_deployed_object(service, src, rules_dir, monkeypatch):
    # 원본을 두 번 읽지 않는다: validate_rules가 받은 파싱 결과와 배포 파일의 내용이 같은 객체에서 나온다
    from ondevice_rag.ragcore.analysis import rule_loader
    real, seen = rule_loader.validate_rules, []

    def spy(data):
        seen.append(json.loads(json.dumps(data)))            # 호출 순간의 값을 복사해 둔다
        return real(data)
    monkeypatch.setattr(rule_loader, "validate_rules", spy)
    source = flat(3, thresholds={"a": 1e-7})
    service.publish(src(source))
    assert seen == [source]
    deployed = json.loads((rules_dir / "3.json").read_text(encoding="utf-8"))
    assert deployed == {"version": 3, "dictionaries": {k: v for k, v in source.items() if k != "version"}}


@pytest.mark.parametrize("bad", [
    flat(3, risk_keywords={"HIGH": [""], "MEDIUM": []}),          # 빈 키워드(모든 질문을 HIGH로 만든다)
    flat(3, risk_keywords={"HIGH": [" "], "MEDIUM": []}),
    flat(3, measured_terms=["압력", 3]),
    flat(3, synonyms={"": ["x"]}),
    flat(3, equipment={"MEP-803A": ["803A", ""]}),
])
def test_publish_rejects_blank_or_mistyped_words(service, src, db_path, rules_dir, bad):
    before = snapshot(db_path, rules_dir)
    with pytest.raises(ValueError):
        service.publish(src(bad))
    assert snapshot(db_path, rules_dir) == before and not rules_dir.exists()


def test_publish_deploys_exactly_what_was_validated_even_if_the_source_changes(service, src, rules_dir, monkeypatch):
    # 검증 직후 원본이 바뀌어도(원본을 다시 읽는 구현이면) 검증한 내용이 아닌 것이 배포된다
    from ondevice_rag.ragcore.analysis import rule_loader
    real = rule_loader.validate_rules
    source = flat(3)
    path = src(source)

    def spy(data):
        result = real(data)
        path.write_text(json.dumps(flat(3, risk_keywords={"HIGH": ["바뀐단어"], "MEDIUM": []}), ensure_ascii=False),
                        encoding="utf-8")
        return result
    monkeypatch.setattr(rule_loader, "validate_rules", spy)
    service.publish(path)
    deployed = json.loads((rules_dir / "3.json").read_text(encoding="utf-8"))
    assert deployed["dictionaries"] == {k: v for k, v in source.items() if k != "version"}
