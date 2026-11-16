"""rule_loader.validate_rules 시험(D-21 규칙 적재 설계의 'C 영역 파일 수정'). 파일 검증(load_rules)과 dict 검증(validate_rules)이
같은 기준인지, 위험 쪽 구멍(빈 문자열·공백·글자 단위로 쪼개지는 문자열·숫자 원소)을 막는지 본다.
기존 load_rules의 오류 종류·정상 입력은 그대로여야 한다."""
from __future__ import annotations

import copy
import json

import pytest

from ondevice_rag.ragcore.analysis.rule_loader import default_rules_path, load_rules, validate_rules
from ondevice_rag.ragcore.analysis.keyword_risk_rule import KeywordRiskRule
from ondevice_rag.ragcore.domain.enums import RiskLevel

SECRET = "비밀단어"


def good(**over) -> dict:
    data = {
        "version": 3,
        "risk_keywords": {"HIGH": ["화재", "폭발"], "MEDIUM": ["누수"]},
        "synonyms": {"압력": ["PRESSURE"], "온도": "TEMP"},
        "equipment": {"MEP-803A": ["803A"], "PUMP-01": "펌프", "FAN-02": {"aliases": ["팬"]}, "AIR-03": None},
        "measured_terms": ["압력", "온도"],
        "numeric_qualifier_groups": {"경보값": ["경보"]},
    }
    data.update(over)
    return data


def test_returns_the_same_object_and_accepts_every_form_the_consumers_accept():
    data = good()
    assert validate_rules(data) is data
    assert validate_rules({"version": 1, "risk_keywords": {"HIGH": [], "MEDIUM": []}}) is not None   # 사전은 비어 있어도 된다


def test_the_repository_rules_file_passes():
    data = json.loads(default_rules_path().read_text(encoding="utf-8"))
    assert validate_rules(data) is data
    assert load_rules(default_rules_path()) == data


def test_load_rules_and_validate_rules_agree(tmp_path):
    for name, data in (("ok", good()), ("blank", good(risk_keywords={"HIGH": [" "], "MEDIUM": []})),
                       ("shape", good(equipment=[1]))):
        path = tmp_path / f"{name}.json"
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        try:
            expected = validate_rules(copy.deepcopy(data))
        except ValueError as error:
            with pytest.raises(ValueError) as info:
                load_rules(path)
            assert str(info.value) == str(error)
        else:
            assert load_rules(path) == expected


# ---- 예전부터 거절하던 것은 같은 ValueError로 계속 거절한다
@pytest.mark.parametrize("data", [
    {}, [], "문자열", None, 3,
    {"risk_keywords": {"HIGH": [], "MEDIUM": []}},                                  # version 없음
    {"version": 1},                                                                 # risk_keywords 없음
    {"version": 1, "risk_keywords": []},
    {"version": 1, "risk_keywords": {"HIGH": []}},                                  # MEDIUM 없음
    {"version": 1, "risk_keywords": {"HIGH": "화재", "MEDIUM": []}},                # 목록 아님
    {"version": 1, "risk_keywords": {"HIGH": [], "MEDIUM": []}, "equipment": []},
    {"version": 1, "risk_keywords": {"HIGH": [], "MEDIUM": []}, "synonyms": "x"},
    {"version": 1, "risk_keywords": {"HIGH": [], "MEDIUM": []}, "measured_terms": "압력"},
    {"version": 1, "risk_keywords": {"HIGH": [], "MEDIUM": []}, "numeric_qualifier_groups": {"g": [""]}},
    {"version": 1, "risk_keywords": {"HIGH": [], "MEDIUM": []}, "numeric_qualifier_groups": []},
])
def test_old_rejections_stay(data):
    with pytest.raises(ValueError):
        validate_rules(data)


# ---- 새로 거절하는 것(위험 쪽 구멍)
BAD = {
    "HIGH에 빈 문자열": good(risk_keywords={"HIGH": [""], "MEDIUM": []}),
    "HIGH에 공백": good(risk_keywords={"HIGH": ["화재", "  "], "MEDIUM": []}),
    "HIGH에 탭·줄바꿈": good(risk_keywords={"HIGH": ["\t\n"], "MEDIUM": []}),
    "MEDIUM에 빈 문자열": good(risk_keywords={"HIGH": [], "MEDIUM": [""]}),
    "HIGH에 숫자": good(risk_keywords={"HIGH": [1], "MEDIUM": []}),
    "HIGH에 None": good(risk_keywords={"HIGH": [None], "MEDIUM": []}),
    "HIGH에 중첩 목록": good(risk_keywords={"HIGH": [["화재"]], "MEDIUM": []}),
    "measured_terms에 빈 문자열": good(measured_terms=["압력", ""]),
    "measured_terms에 숫자": good(measured_terms=[3]),
    "synonyms 키가 비어 있음": good(synonyms={"": ["x"]}),
    "synonyms 키가 공백": good(synonyms={" ": ["x"]}),
    "synonyms 값이 빈 문자열": good(synonyms={"압력": ""}),
    "synonyms 값 목록에 빈 문자열": good(synonyms={"압력": ["a", ""]}),
    "synonyms 값이 숫자": good(synonyms={"압력": 3}),
    "synonyms 값이 dict": good(synonyms={"압력": {"a": 1}}),
    "synonyms 값 목록에 숫자": good(synonyms={"압력": [1]}),
    "equipment 키가 비어 있음": good(equipment={"": ["a"]}),
    "equipment 값 목록에 빈 문자열": good(equipment={"MEP-803A": ["803A", ""]}),
    "equipment 값 빈 문자열": good(equipment={"MEP-803A": " "}),
    "equipment 값이 숫자": good(equipment={"MEP-803A": 3}),
    "equipment aliases에 숫자": good(equipment={"MEP-803A": {"aliases": [1]}}),
    "equipment aliases가 빈 문자열": good(equipment={"MEP-803A": {"aliases": ""}}),
    "equipment aliases가 dict": good(equipment={"MEP-803A": {"aliases": {"a": 1}}}),
}


@pytest.mark.parametrize("name", list(BAD))
def test_blank_and_mistyped_words_are_rejected(name):
    with pytest.raises(ValueError):
        validate_rules(BAD[name])


def test_messages_never_contain_the_words():
    for data in (good(risk_keywords={"HIGH": [SECRET, ""], "MEDIUM": []}),
                 good(synonyms={SECRET: [SECRET, 3]}),
                 good(equipment={SECRET: {"aliases": [SECRET, ""]}}),
                 good(measured_terms=[SECRET, None])):
        with pytest.raises(ValueError) as info:
            validate_rules(data)
        assert SECRET not in str(info.value)


def test_a_blank_keyword_would_have_made_every_question_high():
    # 검사가 막는 구멍 그 자체: 빈 문자열 키워드는 모든 질문을 HIGH로 만든다
    assert KeywordRiskRule([""], []).match_level("오늘 점심 뭐지") is RiskLevel.HIGH
    with pytest.raises(ValueError):
        validate_rules(good(risk_keywords={"HIGH": [""], "MEDIUM": []}))


def test_a_string_instead_of_a_list_is_rejected_before_it_is_split_into_characters():
    assert KeywordRiskRule(list("화재"), []).match_level("화면 밝기") is RiskLevel.HIGH      # 글자 단위로 쪼개진 모습
    with pytest.raises(ValueError):
        validate_rules(good(risk_keywords={"HIGH": "화재", "MEDIUM": []}))


def test_file_errors_keep_their_types(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_rules(tmp_path / "없음.json")
    broken = tmp_path / "broken.json"
    broken.write_text("{", encoding="utf-8")
    with pytest.raises(ValueError):                                            # JSONDecodeError는 ValueError의 하위
        load_rules(broken)
    array = tmp_path / "array.json"
    array.write_text("[1]", encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid rule bundle"):
        load_rules(array)


def test_numeric_qualifier_group_words_must_not_be_blank():
    for blank in (" ", "\t", ""):
        with pytest.raises(ValueError):
            validate_rules(good(numeric_qualifier_groups={"g": [blank]}))


def test_numeric_qualifier_group_names_must_be_strings():
    with pytest.raises(ValueError):
        validate_rules(good(numeric_qualifier_groups={1: ["a"]}))


def test_equipment_entry_without_aliases_is_accepted():
    for entry in ({"aliases": None}, {}):
        data = good(equipment={"MEP-803A": entry})
        assert validate_rules(data) is data
