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


# ISS-153 N6: 두 값 사이에 홀로 놓인 상태 낱말은 앞 값에도 붙는다. 팀 결정(11-30)으로 지금 동작을 유지한다(설계서 12장 53번, #125).
# 바꾸려던 시도마다 값 뒤에 상태를 쓰는 문장에서 거짓 수치 충돌이 생겼고, 평가 매뉴얼(dev/eval/manuals)에는
# 이 꼴이 한 번도 나오지 않았다. 지금 동작을 알려진 한계로 고정해 두고, 바꿀 때는 팀 결정을 다시 받고 이 시험을 고친다.
@pytest.mark.parametrize("text", ["압력 100 kPa 경보 150 kPa", "압력 100 kPa 경보 150 kPa 정지"])
def test_lone_state_word_between_values_is_known_limit(text):
    facts = NumericFactExtractor().extract_facts(text, ("압력",))
    assert [(f.value, f.context) for f in facts] == [(100, "경보값"), (150, "경보값")]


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
