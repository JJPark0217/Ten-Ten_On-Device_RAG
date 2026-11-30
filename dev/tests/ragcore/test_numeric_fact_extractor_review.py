"""Focused numeric extraction regressions for PR #48 review P0/P2/P5/N7/N9."""
from __future__ import annotations

import pytest

from ondevice_rag.ragcore.safe.numeric_fact_extractor import NumericFactExtractor


@pytest.mark.parametrize("a,b", [
    ("압력 100~150 kPa", "압력 범위 100~200 kPa"),
    ("운전 압력 범위 100~150 kPa", "압력 범위 100~200 kPa"),
])
def test_explicit_ranges_share_operating_context(a, b):
    extractor = NumericFactExtractor()
    a_contexts = {fact.context for fact in extractor.extract_facts(a, ("압력",))}
    b_contexts = {fact.context for fact in extractor.extract_facts(b, ("압력",))}
    assert a_contexts == b_contexts == {"운전값/범위"}


# 허용 한계 값은 운전 값과 다른 묶음(허용값)이고, 허용 오차·편차는 범위 묶음에 남는다.
V2_GROUPS = {
    "운전값": ["정상", "운전", "기준", "상용"], "경보값": ["경보", "경고", "알람"],
    "상한": ["최대", "최고", "상한"], "하한": ["최소", "최저", "하한"],
    "설정값": ["설정", "목표"], "차단값": ["차단", "트립", "정지"],
    "흡입": ["흡입"], "토출": ["토출"], "입력": ["입력"], "출력": ["출력"],
    "범위": ["허용 범위", "허용", "범위"],
}
V3_GROUPS = {**{k: v for k, v in V2_GROUPS.items() if k != "범위"},
             "허용값": ["허용 범위", "허용"], "범위": ["범위"]}

ALLOWED_CONTEXTS = [
    ("허용 압력 80~200 kPa", "허용값/범위"),
    ("허용 압력 200 kPa", "허용값"),
    ("허용 압력 범위 80~200 kPa", "허용값/범위"),
    ("압력 범위 100~200 kPa", "운전값/범위"),
    ("운전 허용 압력 100~150 kPa", "허용값/범위"),
    ("허용 운전 압력 100~150 kPa", "허용값/범위"),
    ("경보 허용 압력 200 kPa", "경보값"),
    ("흡입 허용 압력 80~200 kPa", "흡입/허용값/범위"),
    ("최대 허용 압력 200 kPa", "상한"),
    # 허용 오차·편차는 한계 값이 아니므로 기존대로 범위 묶음(공백 변형 포함)
    ("압력 허용 오차 2 kPa", "범위"),
    ("압력 허용오차 2 kPa", "범위"),
    ("압력 허용  편차 2 kPa", "범위"),
    ("허용 오차 압력 2 kPa", "범위"),
]


@pytest.mark.parametrize("text,expected", ALLOWED_CONTEXTS)
@pytest.mark.parametrize("groups", [None, V3_GROUPS], ids=["default-table", "rules-v3"])
def test_allowed_limit_has_its_own_bundle(text, expected, groups):
    extractor = NumericFactExtractor(qualifier_groups=groups)
    assert {fact.context for fact in extractor.extract_facts(text, ("압력",))} == {expected}


@pytest.mark.parametrize("text,expected", [
    ("압력 허용 오차 2 kPa", "범위"),
    ("압력 허용오차 2 kPa", "범위"),
    # the default table's 허용값 is merged over v2's 범위, so a plain 허용 acts as in v3
    ("허용 압력 200 kPa", "허용값"),
])
def test_rules_v2_with_new_code_keeps_tolerance_in_range_bundle(text, expected):
    """v2 puts every 허용 into the 범위 bundle; the new default table is merged on top."""
    extractor = NumericFactExtractor(qualifier_groups=V2_GROUPS)
    assert {fact.context for fact in extractor.extract_facts(text, ("압력",))} == {expected}


@pytest.mark.parametrize("text", [
    "압력 100 kPa이면 허용 오차 2 kPa",
    "압력 100 kPa에서 허용 오차 2 kPa",
])
def test_tolerance_after_a_post_value_predicate_stays_in_range_bundle(text):
    """A '허용' after '이면'/'에서' is read as the value's state; tolerance must not become 허용값."""
    facts = NumericFactExtractor().extract_facts(text, ("압력",))
    assert facts and facts[0].value == 100 and facts[0].context == "범위"


def test_allowed_range_sentence_is_not_an_operating_range():
    extractor = NumericFactExtractor()
    allowed = {f.context for f in extractor.extract_facts("허용 압력 범위는 100~150 kPa", ("압력",))}
    operating = {f.context for f in extractor.extract_facts("운전 압력 100~200 kPa", ("압력",))}
    assert allowed == {"허용값/범위"} and operating == {"운전값/범위"}


def test_location_qualified_range_keeps_location_but_normalizes_operating_state():
    extractor = NumericFactExtractor()
    facts = extractor.extract_facts("흡입 운전 압력 100~120 kPa", ("압력",))
    assert len(facts) == 2
    assert {fact.context for fact in facts} == {"흡입/운전값/범위"}


def test_discover_evidence_terms_is_available_to_verification_consumer():
    extractor = NumericFactExtractor(known_terms=("압력", "온도", "시간"))
    texts = iter(["AL05 경보 압력 150 kPa", "정상 온도 30°C"])
    assert extractor.discover_evidence_terms(texts) == ("압력", "온도")
    # Verification callers may pass a single string rather than an iterable.
    assert extractor.discover_evidence_terms("AL05 경보 압력 150 kPa") == ("압력",)
    assert extractor.discover_evidence_terms(("AL05 상태",)) == ()


def test_post_value_state_uses_nearest_state_not_later_alarm_state():
    extractor = NumericFactExtractor()
    facts = extractor.extract_facts("압력이 100 kPa이면 정상이며 경보는 150 kPa", ("압력",))
    assert [(fact.value, fact.context) for fact in facts] == [
        (100, "운전값"), (150, "경보값")
    ]


def test_partial_custom_qualifiers_keep_unmodified_location_groups():
    extractor = NumericFactExtractor(qualifier_groups={"경보값": ["경보", "알람"]})
    contexts = [extractor.extract_facts(text, ("압력",))[0].context
                for text in ("흡입 압력 100 kPa", "토출 압력 300 kPa")]
    assert contexts == ["흡입", "토출"]


def test_unsafe_word_is_not_shutdown_qualifier_in_current_default():
    facts = NumericFactExtractor().extract_facts("안전 압력 100 kPa", ("압력",))
    assert facts and facts[0].context == "운전값"


# ISS-153 N6: 두 값 사이에 홀로 놓인 상태 낱말은 같은 항목의 마지막 값 뒤에 상태 낱말이 없으면(상태가 값 앞에 오는 꼴)
# 뒤 값의 것이다. 앞 값에도 붙이면 100이 경보값이 되어 '정상 압력 120 kPa'·'압력 경보 100 kPa'·'최대 압력 90 kPa'와의
# 진짜 충돌을 모두 놓친다. 다음 항목 라벨 바로 앞의 상태 낱말('… 정지 온도 80 °C')은 그 라벨의 것이라 같은 꼴로 읽는다.
@pytest.mark.parametrize("text", [
    "압력 100 kPa 경보 150 kPa",
    "압력 100 kPa 경보 150 kPa이다",
    "압력 100 kPa 경보 150 kPa 정지 온도 80 °C",
    "운전 중 압력 100 kPa 경보 150 kPa",
    "정상 압력 100 kPa 경보 150 kPa",
])
def test_state_word_between_values_belongs_to_next_value(text):
    facts = NumericFactExtractor().extract_facts(text, ("압력",))
    assert [(f.value, f.context) for f in facts] == [(100, "운전값"), (150, "경보값")]


def test_state_word_between_values_with_later_label_keeps_every_value():
    # 150이 가까운 '온도'에 붙은 뒤 단위가 맞지 않아 버려지던 결함
    facts = NumericFactExtractor().extract_facts("압력 100 kPa 경보 150 kPa 정지 온도 80 °C", ("압력", "온도"))
    assert [(f.term, f.value, f.context) for f in facts] == [
        ("압력", 100, "운전값"), ("압력", 150, "경보값"), ("온도", 80, "차단값")]


def test_states_written_before_each_value_follow_their_value():
    facts = NumericFactExtractor().extract_facts("경보 압력 100 kPa 정지 150 kPa", ("압력",))
    assert [(f.value, f.context) for f in facts] == [(100, "경보값"), (150, "차단값")]


# 값 뒤에 상태를 쓰는 꼴('… 150 kPa 정지', '… 정지됨')은 어느 값의 상태인지 문장만으로 가를 수 없다. 옮기면 같은 뜻의
# 문서끼리 거짓 충돌이 생겨(#124·#125 시도) 예전처럼 앞 값에도 붙인다(알려진 한계).
@pytest.mark.parametrize("text", ["압력 100 kPa 경보 150 kPa 정지", "압력 100 kPa 경보 150 kPa 정지됨"])
def test_state_after_last_value_is_known_limit(text):
    facts = NumericFactExtractor().extract_facts(text, ("압력",))
    assert [(f.value, f.context) for f in facts] == [(100, "경보값"), (150, "경보값")]


@pytest.mark.parametrize("text,expected", [
    # 마지막 값에 조건으로 묶인 상태는 그 값의 것이라 값 앞 상태 꼴로 읽는다(ISS-228 B-1)
    ("압력 100 kPa 경보 150 kPa 시 정지", [(100, "운전값"), (150, "차단값")]),
    ("압력 100 kPa 경보 150 kPa에서 정지", [(100, "운전값"), (150, "차단값")]),
    # '도달 시'는 값 뒤 조건 목록에 없어 150은 앞의 '경보'를 따른다(예전부터). 100이 운전값인지만 본다
    ("압력 100 kPa 경보 150 kPa 도달 시 정지", [(100, "운전값"), (150, "경보값")]),
])
def test_state_bound_to_last_value_by_condition(text, expected):
    facts = NumericFactExtractor().extract_facts(text, ("압력",))
    assert [(f.value, f.context) for f in facts] == expected


@pytest.mark.parametrize("text,bare", [
    ("전류 6 A", [True]),
    ("운전 전류 6 A", [False]),
    ("정격 전류 6 A", [False]),
    ("흡입 압력 100 kPa", [True]),
    ("전류가 6 A이면 정상", [False]),
    ("압력 100~150 kPa", [False, False]),
    ("모터의 전류는 6 A", [True]),
    ("무부하 전류 2 A", [False]),
    ("전류 6 A 이하", [False]),
])
def test_bare_marks_values_without_any_qualifier(text, bare):
    facts = NumericFactExtractor().extract_facts(text, ("전류", "압력"))
    assert [f.bare for f in facts] == bare


@pytest.mark.parametrize("text,expected", [
    ("압력 100 kPa에서 경보 150 kPa", [(100, "경보값"), (150, "경보값")]),
    ("압력 100 kPa에서 경보, 150 kPa에서 정지", [(100, "경보값"), (150, "차단값")]),
])
def test_post_value_condition_keeps_its_state(text, expected):
    facts = NumericFactExtractor().extract_facts(text, ("압력",))
    assert [(f.value, f.context) for f in facts] == expected


@pytest.mark.parametrize("text,expected", [
    ("정지 값은 온도 90 ℃, 진동 11.2 mm/s이다", [("온도", 90, "차단값"), ("진동", 11.2, "차단값")]),
    ("경보 시 압력 150 kPa, 온도 90 °C", [("압력", 150, "경보값"), ("온도", 90, "경보값")]),
    # 머리 상태가 없으면 쉼표 뒤 항목은 운전값 그대로다
    ("경보 압력 150 kPa, 온도 80 °C", [("압력", 150, "경보값"), ("온도", 80, "운전값")]),
    # 쉼표 뒤 항목이 제 상태를 쓰면 그것을 따른다
    ("정지 값은 온도 90 ℃, 정상 진동 4.5 mm/s", [("온도", 90, "차단값"), ("진동", 4.5, "운전값")]),
    # 라벨 앞에 목록 밖의 말이 있으면 머리 상태를 물려받지 않는다
    ("정지 시 압력 150 kPa, 평상시 온도 80 °C", [("압력", 150, "차단값"), ("온도", 80, "운전값")]),
    # 허용·범위는 상태가 아니라 머리로 쓰지 않는다
    ("허용 값은 압력 100 kPa, 온도 80 °C", [("압력", 100, "허용값"), ("온도", 80, "운전값")]),
])
def test_heading_state_covers_later_comma_items(text, expected):
    facts = NumericFactExtractor().extract_facts(text, ("압력", "온도", "진동"))
    assert [(f.term, f.value, f.context) for f in facts] == expected


def test_rated_value_is_its_own_bundle():
    facts = NumericFactExtractor().extract_facts("정격 전류 5 A, 운전 전류 4 A", ("전류",))
    assert [(f.value, f.context) for f in facts] == [(5, "정격값"), (4, "운전값")]
    facts = NumericFactExtractor().extract_facts("정격 운전 전류 5 A", ("전류",))
    assert [(f.value, f.context) for f in facts] == [(5, "정격값")]


@pytest.mark.parametrize("text", [
    "운전 압력 100 kPa 이상, 150 kPa 이하",
    "운전 압력은 100 kPa 이상이고 150 kPa 이하이다",
    "운전 압력은 100 kPa 이상이며, 150 kPa 이하",
])
def test_spoken_range_across_comma_or_connective(text):
    facts = NumericFactExtractor().extract_facts(text, ("압력",))
    assert [(f.value, f.context) for f in facts] == [(100, "운전값/범위"), (150, "운전값/범위")]
    assert facts[0].range_id is not None and facts[0].range_id == facts[1].range_id


def test_comma_after_lower_bound_without_upper_bound_still_splits():
    facts = NumericFactExtractor().extract_facts("운전 압력 100 kPa 이상, 경보 압력 150 kPa", ("압력",))
    assert [(f.value, f.context, f.range_id) for f in facts] == [(100, "운전값", None), (150, "경보값", None)]


# 평가 매뉴얼에 나오는 꼴: 상태와 값의 짝이 분명하다.
@pytest.mark.parametrize("text", [
    "압력이 650 kPa을 넘으면 경보가 울리고 700 kPa에 도달하면 정지한다",
    "압력 경보는 650 kPa, 정지는 700 kPa로 설정한다",
])
def test_manual_style_alarm_and_trip_sentences(text):
    facts = NumericFactExtractor().extract_facts(text, ("압력",))
    assert [(f.value, f.context) for f in facts] == [(650, "경보값"), (700, "차단값")]


def test_manual_style_trip_value_sentence_keeps_temperature_trip():
    facts = NumericFactExtractor().extract_facts("정지 값은 온도 90 ℃, 진동 11.2 mm/s이다", ("온도", "진동"))
    assert (90, "차단값") in [(f.value, f.context) for f in facts if f.term == "온도"]


def test_model_code_digits_are_not_a_measurement():
    # 'MEP-803A'의 803A는 전류 803 A가 아니다. 하이픈 범위('100-150 kPa')는 그대로 값이다
    facts = NumericFactExtractor().extract_facts("MEP-803A 전류 6 A, 압력 100-150 kPa", ("전류", "압력"))
    assert [(f.term, f.value) for f in facts] == [("전류", 6), ("압력", 100), ("압력", 150)]
