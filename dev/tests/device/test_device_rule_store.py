"""DeviceRuleStore 시험(D-21 규칙 적재). 동기화로 받아 저장한 {version, dictionaries} 파일을 읽어 평평한 규칙 dict로 돌려주는지,
서버 RuleBundleService가 만든 파일과 양방향으로 맞는지 본다."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from ondevice_rag.device.sync.device_rule_store import (
    MAX_RULE_FILE_BYTES,
    DeviceRuleStore,
    RuleFileInvalid,
    RuleFileMissing,
)
from ondevice_rag.ragcore.analysis.rule_loader import load_rules
from ondevice_rag.ragcore.database import connect_database
from ondevice_rag.ragcore.domain.versions import MAX_RULES_VERSION
from ondevice_rag.server.sync.rule_bundle_service import RuleBundleService

ROOT = Path(__file__).resolve().parents[3]
SERVER_SCHEMA = ROOT / "ondevice_rag" / "server" / "storage" / "schema.sql"
SECRET = "비밀단어"


def flat(version: int = 3, **over) -> dict:
    data = {
        "version": version,
        "risk_keywords": {"HIGH": ["화재", "폭발"], "MEDIUM": ["누수"]},
        "synonyms": {"압력": ["PRESSURE"], "온도": "TEMP"},
        "equipment": {"MEP-803A": ["803A"], "PUMP-01": "펌프", "FAN-02": {"aliases": ["팬"]}},
        "measured_terms": ["압력", "온도"],
        "numeric_qualifier_groups": {"경보값": ["경보"]},
    }
    data.update(over)
    return data


def wrapped(flat_data: dict) -> dict:
    """서버가 주고 단말기가 그대로 저장하는 모양."""
    return {"version": flat_data["version"],
            "dictionaries": {k: v for k, v in flat_data.items() if k != "version"}}


@pytest.fixture
def rules_dir(tmp_path) -> Path:
    path = tmp_path / "rules"
    path.mkdir()
    return path


@pytest.fixture
def store(rules_dir, tmp_path) -> DeviceRuleStore:
    return DeviceRuleStore(rules_dir, packaged_path=tmp_path / "없는기본규칙.json")


def deploy(rules_dir: Path, version: int, content) -> Path:
    path = rules_dir / f"{version}.json"
    if isinstance(content, bytes):
        path.write_bytes(content)
    elif isinstance(content, str):
        path.write_text(content, encoding="utf-8")
    else:
        path.write_text(json.dumps(content, ensure_ascii=False), encoding="utf-8")
    return path


# ---- 정상
def test_load_flattens_and_keeps_every_value(store, rules_dir):
    source = flat(3)
    deploy(rules_dir, 3, wrapped(source))
    loaded = store.load(3)
    assert loaded == source and loaded["version"] == 3
    assert loaded["risk_keywords"]["HIGH"] == ["화재", "폭발"]                    # 한글 보존


def test_the_loaded_dict_passes_load_rules_and_is_not_the_stored_object(store, rules_dir, tmp_path):
    deploy(rules_dir, 3, wrapped(flat(3)))
    loaded = store.load(3)
    flat_file = tmp_path / "flat.json"
    flat_file.write_text(json.dumps(loaded, ensure_ascii=False), encoding="utf-8")
    assert load_rules(flat_file) == loaded


def test_a_file_made_by_the_real_server_service_loads(tmp_path):
    # 서버 publish가 만든 배포 파일을 단말기가 읽는다(서버·단말기 계약). 이 불일치가 xfail(strict)로 남아 있던 것이다
    db_path = tmp_path / "server.sqlite3"
    conn = connect_database(db_path)
    conn.executescript(SERVER_SCHEMA.read_text(encoding="utf-8"))
    conn.close()
    source = tmp_path / "v3.json"
    source.write_text(json.dumps(flat(3), ensure_ascii=False), encoding="utf-8")
    service = RuleBundleService(db_path, tmp_path / "data")
    service.publish(source)
    assert DeviceRuleStore(tmp_path / "data" / "rules").load(3) == flat(3)


def test_the_repository_rules_file_round_trips_through_the_server_format(tmp_path):
    original = json.loads((ROOT / "rules" / "v1.json").read_text(encoding="utf-8"))
    rules_dir = tmp_path / "rules"
    rules_dir.mkdir()
    deploy(rules_dir, original["version"], wrapped(original))
    assert DeviceRuleStore(rules_dir).load(original["version"]) == original


# ---- 거절(RuleFileInvalid, 메시지에 사전 내용 없음)
def _good_wrapped(**over) -> dict:
    return wrapped(flat(3, **over))


INVALID = {
    "깨진 JSON": "{",
    "빈 파일": "",
    "빈 객체": "{}",
    "최상위 배열": "[1]",
    "UTF-8 아님": b"\xff\xfe{}",
    "NaN": '{"version":3,"dictionaries":{"x":NaN}}',
    "Infinity": '{"version":3,"dictionaries":{"x":Infinity}}',
    "1e400": '{"version":3,"dictionaries":{"x":1e400}}',
    "중복 키(최상위)": '{"version":3,"version":3,"dictionaries":{}}',
    "중복 키(안쪽)": '{"version":3,"dictionaries":{"risk_keywords":{"HIGH":[],"HIGH":[],"MEDIUM":[]}}}',
    "최상위 키 추가": {**_good_wrapped(), "extra": 1},
    "dictionaries 없음": {"version": 3},
    "version 없음": {"dictionaries": _good_wrapped()["dictionaries"]},
    "파일 이름과 다른 version": {"version": 4, "dictionaries": _good_wrapped()["dictionaries"]},
    "version이 문자열": {"version": "3", "dictionaries": _good_wrapped()["dictionaries"]},
    "version이 bool": {"version": True, "dictionaries": _good_wrapped()["dictionaries"]},
    "version이 실수": {"version": 3.0, "dictionaries": _good_wrapped()["dictionaries"]},
    "dictionaries가 배열": {"version": 3, "dictionaries": []},
    "dictionaries에 version 키": {"version": 3, "dictionaries": {**_good_wrapped()["dictionaries"], "version": 9}},
    "risk_keywords 없음": {"version": 3, "dictionaries": {"synonyms": {}}},
    "HIGH가 문자열": _good_wrapped(risk_keywords={"HIGH": "화재", "MEDIUM": []}),
    "HIGH에 빈 문자열": _good_wrapped(risk_keywords={"HIGH": [""], "MEDIUM": []}),
    "HIGH에 공백": _good_wrapped(risk_keywords={"HIGH": [" "], "MEDIUM": []}),
    "HIGH에 숫자": _good_wrapped(risk_keywords={"HIGH": [1], "MEDIUM": []}),
    "MEDIUM에 빈 문자열": _good_wrapped(risk_keywords={"HIGH": [], "MEDIUM": [""]}),
    "measured_terms에 숫자": _good_wrapped(measured_terms=[3]),
    "synonyms 값에 빈 문자열": _good_wrapped(synonyms={"압력": ["a", ""]}),
    "synonyms 키가 비어 있음": _good_wrapped(synonyms={"": ["a"]}),
    "equipment 값에 숫자": _good_wrapped(equipment={"MEP-803A": 3}),
    "equipment aliases에 빈 문자열": _good_wrapped(equipment={"MEP-803A": {"aliases": [""]}}),
    "numeric_qualifier_groups에 빈 문자열": _good_wrapped(numeric_qualifier_groups={"경보값": [""]}),
    "5MiB 초과": json.dumps(_good_wrapped()).encode() + b" " * (MAX_RULE_FILE_BYTES + 1),
}


@pytest.mark.parametrize("name", list(INVALID))
def test_invalid_files_are_rejected_without_leaking_words(store, rules_dir, name):
    deploy(rules_dir, 3, INVALID[name])
    with pytest.raises(RuleFileInvalid) as info:
        store.load(3)
    assert "3.json" in str(info.value) or "기본" in str(info.value)


def test_error_messages_never_contain_dictionary_words(store, rules_dir):
    for content in (_good_wrapped(risk_keywords={"HIGH": [SECRET, ""], "MEDIUM": []}),
                    _good_wrapped(synonyms={SECRET: [SECRET, 3]}),
                    '{"version":3,"dictionaries":{"%s":[' % SECRET,
                    {"version": 4, "dictionaries": {SECRET: 1}}):
        deploy(rules_dir, 3, content)
        with pytest.raises(RuleFileInvalid) as info:
            store.load(3)
        assert SECRET not in str(info.value)


def test_a_missing_file_is_rulefilemissing_and_other_oserrors_pass_through(store, rules_dir):
    with pytest.raises(RuleFileMissing) as info:
        store.load(3)
    assert isinstance(info.value, FileNotFoundError)
    (rules_dir / "3.json").mkdir()                                     # 파일 대신 폴더: FileNotFoundError가 아닌 OSError
    with pytest.raises(OSError) as other:
        store.load(3)
    assert not isinstance(other.value, (FileNotFoundError, ValueError))


@pytest.mark.parametrize("bad", [0, -1, True, "3", 3.0, None, MAX_RULES_VERSION + 1])
def test_the_version_argument_is_validated(store, bad):
    with pytest.raises(ValueError):
        store.load(bad)


# ---- 서버와 양방향 일치
GOOD_FOR_BOTH = {
    "기본": flat(3),
    "빈 사전": {"version": 3, "risk_keywords": {"HIGH": [], "MEDIUM": []}},
    "equipment 여러 모양": flat(3, equipment={"A": None, "B": "b", "C": ["c"], "D": {"aliases": "d"}}),
}
BAD_FOR_BOTH = {
    "빈 키워드": flat(3, risk_keywords={"HIGH": [""], "MEDIUM": []}),
    "공백 키워드": flat(3, risk_keywords={"HIGH": ["  "], "MEDIUM": []}),
    "숫자 측정 항목": flat(3, measured_terms=[1]),
    "빈 동의어 키": flat(3, synonyms={"": ["x"]}),
    "문자열 HIGH": flat(3, risk_keywords={"HIGH": "화재", "MEDIUM": []}),
}


def _publish(tmp_path, data):
    db_path = tmp_path / "server.sqlite3"
    conn = connect_database(db_path)
    conn.executescript(SERVER_SCHEMA.read_text(encoding="utf-8"))
    conn.close()
    source = tmp_path / "src.json"
    source.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return RuleBundleService(db_path, tmp_path / "data").publish(source)


@pytest.mark.parametrize("name", list(GOOD_FOR_BOTH))
def test_what_the_server_accepts_the_device_accepts(tmp_path, name):
    data = GOOD_FOR_BOTH[name]
    _publish(tmp_path, data)
    assert DeviceRuleStore(tmp_path / "data" / "rules").load(3) == data


@pytest.mark.parametrize("name", list(BAD_FOR_BOTH))
def test_what_the_device_rejects_the_server_rejects_too(tmp_path, rules_dir, name):
    data = BAD_FOR_BOTH[name]
    with pytest.raises(ValueError):
        _publish(tmp_path, data)
    deploy(rules_dir, 3, wrapped(data))
    with pytest.raises(RuleFileInvalid):
        DeviceRuleStore(rules_dir).load(3)


# ---- 기본 규칙 파일
def test_load_packaged_reads_the_repository_file_by_default():
    # 기본 규칙은 저장소의 최신 판이다(ISS-189: default_rules_path가 rules/v<N>.json 중 가장 높은 판을 고른다)
    from ondevice_rag.ragcore.analysis.rule_loader import latest_rules_path

    original = json.loads(latest_rules_path(ROOT / "rules").read_text(encoding="utf-8"))
    assert DeviceRuleStore("없는/폴더").load_packaged() == original


def test_load_packaged_missing_is_none_and_broken_is_invalid(tmp_path):
    assert DeviceRuleStore(tmp_path, packaged_path=tmp_path / "없음.json").load_packaged() is None
    broken = tmp_path / "broken.json"
    broken.write_text("{", encoding="utf-8")
    with pytest.raises(RuleFileInvalid):
        DeviceRuleStore(tmp_path, packaged_path=broken).load_packaged()
    blank = tmp_path / "blank.json"
    blank.write_text(json.dumps(flat(1, risk_keywords={"HIGH": [""], "MEDIUM": []})), encoding="utf-8")
    with pytest.raises(RuleFileInvalid):
        DeviceRuleStore(tmp_path, packaged_path=blank).load_packaged()


def test_load_packaged_other_oserrors_pass_through(tmp_path):
    folder = tmp_path / "기본.json"
    folder.mkdir()
    with pytest.raises(OSError) as info:
        DeviceRuleStore(tmp_path, packaged_path=folder).load_packaged()
    assert not isinstance(info.value, (FileNotFoundError, ValueError))


# ---- 의존 방향
def test_the_device_modules_do_not_import_the_server_package():
    code = ("import sys; import ondevice_rag.device.sync.device_rule_store; import ondevice_rag.device.query.rule_aware_pipeline; "
            "bad = [m for m in sys.modules if m == 'ondevice_rag.server' or m.startswith('ondevice_rag.server.')]; "
            "assert not bad, bad")
    result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


# ---- 변이 시험으로 보강: 경계와 검증 밖 키
def _padded(version: int, size: int) -> bytes:
    body = json.dumps(wrapped(flat(version)), ensure_ascii=False).encode("utf-8")
    return body + b" " * (size - len(body))


def test_a_file_of_exactly_max_bytes_is_accepted_and_one_more_is_rejected(store, rules_dir):
    from ondevice_rag.device.sync.device_rule_store import MAX_RULE_FILE_BYTES
    deploy(rules_dir, 3, _padded(3, MAX_RULE_FILE_BYTES))
    assert store.load(3) == flat(3)
    deploy(rules_dir, 4, _padded(4, MAX_RULE_FILE_BYTES + 1))
    with pytest.raises(RuleFileInvalid):
        store.load(4)


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity", "1e400", "-1e400"])
def test_non_finite_numbers_are_rejected_even_in_keys_validate_rules_ignores(store, rules_dir, literal):
    text = json.dumps(wrapped(flat(3)), ensure_ascii=False)
    text = text[:-2] + ', "thresholds": {"a": ' + literal + '}}}'
    deploy(rules_dir, 3, text)
    with pytest.raises(RuleFileInvalid):
        store.load(3)


@pytest.mark.parametrize("content", ['["version","dictionaries"]', "[]", '"x"', "3", "null"])
def test_a_non_object_top_level_is_invalid(store, rules_dir, content):
    deploy(rules_dir, 3, content)
    with pytest.raises(RuleFileInvalid):
        store.load(3)


def test_a_bool_version_inside_the_file_is_invalid(store, rules_dir):
    data = wrapped(flat(1))
    data["version"] = True
    deploy(rules_dir, 1, data)
    with pytest.raises(RuleFileInvalid):
        store.load(1)


def test_the_max_version_itself_is_loadable(store, rules_dir):
    deploy(rules_dir, MAX_RULES_VERSION, wrapped(flat(MAX_RULES_VERSION)))
    assert store.load(MAX_RULES_VERSION)["version"] == MAX_RULES_VERSION


def test_invalid_utf8_inside_a_string_is_invalid(store, rules_dir):
    good_text = json.dumps(wrapped(flat(3)), ensure_ascii=False).replace("화재", "@@")
    deploy(rules_dir, 3, good_text.encode("utf-8").replace(b"@@", b"\xff\xfe"))
    with pytest.raises(RuleFileInvalid):
        store.load(3)
