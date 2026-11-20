"""Strict cross-document interval comparisons and SAFE evidence term discovery."""
import pytest

from ondevice_rag.ragcore.domain.enums import AbstainReason
from ondevice_rag.ragcore.domain.objects import QueryMeta
from ondevice_rag.ragcore.safe.chunk_consistency_checker import ChunkConsistencyChecker
from .test_haoqian_hardening import _chunk


def _result(left, right, *, terms=("압력",)):
    return ChunkConsistencyChecker().check(
        (_chunk(1, "A", left), _chunk(2, "B", right)),
        QueryMeta(measured_terms=terms),
    )


@pytest.mark.parametrize("left,right", [
    ("운전 압력 100 kPa 이상 150 kPa 이하", "운전 압력 100~150 kPa"),
    ("운전 압력 100 kPa에서 150 kPa 사이", "운전 압력 100~150 kPa"),
    ("운전 압력 100 kPa부터 150 kPa까지", "운전 압력 100~150 kPa"),
    ("정상 압력 100~150 kPa", "정상 압력 100~150 kPa. 정상 압력 120 kPa"),
    ("운전 압력 120 kPa", "운전 압력 100~150 kPa"),
])
def test_scalars_inside_explicit_interval_do_not_trigger_conflict(left, right):
    assert _result(left, right).passed


@pytest.mark.parametrize("left,right", [
    ("압력 100~150 kPa", "압력 범위 100~200 kPa"),
    ("운전 압력 범위 100~150 kPa", "압력 범위 100~200 kPa"),
    ("흡입 압력 100~120 kPa", "흡입 압력 200 kPa"),
    ("운전 압력 200 kPa", "운전 압력 100~150 kPa"),
])
def test_different_range_boundary_or_outside_scalar_rejected(left, right):
    assert _result(left, right).reason is AbstainReason.VALUE_CONFLICT


def test_location_remains_distinct_between_suction_and_discharge():
    assert _result("흡입 압력 100~150 kPa", "토출 압력 300 kPa").passed


def test_question_without_measurement_term_still_checks_evidence():
    assert _result("AL05 경보 압력 150 kPa", "AL05 경보 압력 160 kPa", terms=()).reason is AbstainReason.VALUE_CONFLICT


def test_explicit_pressure_does_not_compare_unrelated_temperature():
    assert _result("압력 100 kPa 온도 30°C", "압력 100 kPa 온도 50°C").passed


@pytest.mark.parametrize("left,right,terms", [
    ("허용 압력 200 kPa", "운전 압력 100 kPa", ("압력",)),
    ("허용 압력 200 kPa", "압력 100 kPa", ("압력",)),
    ("허용 전류 10 A", "정격 전류 5 A", ("전류",)),
    ("흡입 허용 압력 200 kPa", "흡입 압력 100 kPa", ("압력",)),
])
def test_single_allowed_value_is_not_compared_with_operating_value(left, right, terms):
    """PR #48 regression: only an explicit interval joins the operating-value bundle."""
    assert _result(left, right, terms=terms).passed


def test_single_allowed_values_still_conflict_with_each_other():
    assert _result("허용 압력 200 kPa", "허용 압력 300 kPa").reason is AbstainReason.VALUE_CONFLICT


@pytest.mark.parametrize("left,right", [
    # 허용 범위가 운전 범위를 포함하는 것은 정상이다.
    ("허용 압력 80~200 kPa", "운전 압력 100~150 kPa"),
    # 한 문서만 허용 범위를 더 적은 경우
    ("운전 압력 100~150 kPa. 허용 압력 80~200 kPa", "운전 압력 100~150 kPa"),
    # 허용 구간 안·끝의 단일 허용값은 같은 값
    ("허용 압력 80~200 kPa", "허용 압력 200 kPa"),
    ("허용 압력 80~200 kPa", "허용 압력 150 kPa"),
    ("허용 압력 범위 80~200 kPa", "허용 압력 80~200 kPa"),
    # 허용 오차·편차는 한계 값이 아니라 범위 묶음: 허용 구간과 같은 문서에 있어도 충돌 없음
    ("허용 압력 80~200 kPa. 압력 허용 오차 2 kPa", "허용 압력 80~200 kPa"),
    ("허용 압력 80~200 kPa. 압력 허용오차 2 kPa", "허용 압력 80~200 kPa"),
])
def test_allowed_range_is_not_compared_with_operating_range(left, right):
    assert _result(left, right).passed


def test_single_range_word_value_with_location_is_not_merged_into_the_location_bundle():
    """Only a real interval drops '/범위'; '흡입 압력 범위 100 kPa' is no suction value."""
    assert _result("흡입 압력 범위 100 kPa", "흡입 압력 120 kPa").passed


@pytest.mark.parametrize("left,right", [
    ("허용 압력 80~200 kPa", "허용 압력 80~250 kPa"),
    ("허용 압력 300 kPa", "허용 압력 80~250 kPa"),
    ("압력 범위 100~200 kPa", "운전 압력 100~150 kPa"),
])
def test_allowed_ranges_differing_from_each_other_still_conflict(left, right):
    assert _result(left, right).reason is AbstainReason.VALUE_CONFLICT


@pytest.mark.parametrize("allowed,operating", [
    # ISS-186: 운전값이 다른 문서의 허용 한계 밖이면 모순이다.
    ("허용 압력 범위는 100~150 kPa", "운전 압력 100~200 kPa"),
    ("허용 압력 100~150 kPa", "운전 압력 100~300 kPa"),
    ("허용 압력 200 kPa", "압력 범위 100~250 kPa"),
    ("허용 압력 100~150 kPa", "운전 압력 90~120 kPa"),       # 아래로 벗어남
    ("허용 압력 100~150 kPa", "운전 압력 180 kPa"),          # 단일 운전값
    ("허용 압력 200 kPa", "운전 압력 250 kPa"),
    ("흡입 허용 압력 100~150 kPa", "흡입 압력 100~200 kPa"),  # 같은 위치끼리
])
def test_operating_value_outside_allowed_limit_conflicts(allowed, operating):
    for left, right in ((allowed, operating), (operating, allowed)):
        report = _result(left, right)
        assert report.reason is AbstainReason.VALUE_CONFLICT
        assert report.conflicts[0].term == "압력"


@pytest.mark.parametrize("allowed,operating", [
    ("허용 압력 100~150 kPa", "운전 압력 100~150 kPa"),
    ("허용 압력 100~150 kPa", "운전 압력 120 kPa"),
    ("허용 압력 100~150 kPa", "운전 압력 100.5~149.5 kPa"),
    ("허용 압력 200 kPa", "운전 압력 100~200 kPa"),
    ("허용 압력 200 kPa", "운전 압력 150 kPa"),
    # 위치가 다르면 비교하지 않는다
    ("토출 허용 압력 100~150 kPa", "흡입 압력 100~300 kPa"),
    # 같은 문서 안의 값은 이 검사 대상이 아니다(문서 간 모순만 본다)
    ("허용 압력 100~150 kPa. 운전 압력 100~120 kPa", "운전 압력 100~120 kPa"),
    # 경보값은 허용 한계와 비교하지 않는다
    ("허용 압력 100~150 kPa", "경보 압력 200 kPa"),
])
def test_operating_value_within_allowed_limit_passes(allowed, operating):
    for left, right in ((allowed, operating), (operating, allowed)):
        assert _result(left, right).passed


@pytest.mark.parametrize("allowed,operating", [
    # 단일 허용값은 상한이지만, 뒤에 '이상·초과'가 오면 하한, '±'가 오면 한계가 아니다.
    ("허용 압력 50 kPa 이상", "운전 압력 100 kPa"),
    ("허용 압력 50 kPa 초과", "운전 압력 100~150 kPa"),
    ("허용 전압 220 V ±10%", "운전 전압 230 V"),
    ("허용 전압 220 V ±10%", "운전 전압 210~230 V"),
    ("허용 압력 200 kPa 이하", "운전 압력 150 kPa"),
])
def test_allowed_value_direction_and_tolerance_words(allowed, operating):
    terms = ("압력", "전압")
    for left, right in ((allowed, operating), (operating, allowed)):
        assert _result(left, right, terms=terms).passed


def test_known_gap_lower_allowed_value_is_not_compared_with_operating_value():
    # 알려진 한계(미탐): '이상'이 붙은 허용값은 하한 묶음으로 가서 운전값과 비교하지 않는다.
    # 하한 위반(30 < 50)이지만 지금은 통과한다. 바꾸면 이 시험을 충돌 기대로 고친다.
    assert _result("흡입 허용 압력 50 kPa 이상", "흡입 압력 30 kPa").passed
