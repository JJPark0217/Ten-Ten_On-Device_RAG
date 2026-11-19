"""Focused numeric extraction regressions for PR #48 review P0/P2/P5/N7/N9."""
from __future__ import annotations

import pytest

from ondevice_rag.ragcore.safe.numeric_fact_extractor import NumericFactExtractor


@pytest.mark.parametrize("a,b", [
    ("압력 100~150 kPa", "압력 범위 100~200 kPa"),
    ("운전 압력 범위 100~150 kPa", "압력 범위 100~200 kPa"),
    ("허용 압력 범위는 100~150 kPa", "운전 압력 100~200 kPa"),
])
def test_explicit_ranges_share_operating_context(a, b):
    extractor = NumericFactExtractor()
    a_contexts = {fact.context for fact in extractor.extract_facts(a, ("압력",))}
    b_contexts = {fact.context for fact in extractor.extract_facts(b, ("압력",))}
    assert a_contexts == b_contexts == {"운전값/범위"}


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
