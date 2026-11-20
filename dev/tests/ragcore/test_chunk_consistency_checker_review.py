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


@pytest.mark.parametrize("allowed,operating", [
    # 방향 단어가 붙어도 상한 문장이면 상한으로 읽는다
    ("허용 압력 150 kPa 초과 금지", "운전 압력 200 kPa"),
    ("허용 압력 150 kPa 이상에서 운전 금지", "운전 압력 200 kPa"),
    ("허용 압력 150 kPa 초과 운전 불가", "운전 압력 200 kPa"),
])
def test_prohibiting_phrases_keep_the_upper_limit_reading(allowed, operating):
    assert _result(allowed, operating).reason is AbstainReason.VALUE_CONFLICT


@pytest.mark.parametrize("allowed,operating", [
    ("AC 220 V (±10%)", "운전 전압 230 V"),
    ("허용 전압 220 V, ±10%", "운전 전압 230 V"),
    ("허용 전압 ±10% (220 V 기준)", "운전 전압 230 V"),
])
def test_tolerance_mark_anywhere_around_the_value_is_not_a_limit(allowed, operating):
    allowed = allowed if "허용" in allowed else "허용 전압 " + allowed
    assert _result(allowed, operating, terms=("전압",)).passed


def test_nominal_value_with_tolerance_is_not_compared_with_tolerance_sizes():
    assert _result("허용 전압 220 V ±10%", "정격 전압 220 V, 허용 편차 ±10 V",
                   terms=("전압",)).passed
    assert _result("허용 전압 220 V ±10%", "전압 허용 오차 22 V", terms=("전압",)).passed


def _values(report):
    return [(c.value, c.chunk_id) for c in report.conflicts[0].values]


@pytest.mark.parametrize("allowed,operating,expected", [
    # (허용 쪽 값, 운전 쪽 값): 실제로 어긴 끝값을 보고한다
    ("허용 압력 범위는 100~150 kPa", "운전 압력 100~200 kPa", (150.0, 200.0)),
    ("허용 압력 200 kPa", "압력 범위 100~250 kPa", (200.0, 250.0)),
    ("허용 압력 100~150 kPa", "운전 압력 80~120 kPa", (100.0, 80.0)),
    ("허용 압력 200 kPa", "운전 압력 0~250 kPa", (200.0, 250.0)),
])
def test_conflict_reports_the_endpoints_that_break_the_limit(allowed, operating, expected):
    report = _result(allowed, operating)
    assert tuple(c.value for c in report.conflicts[0].values) == expected
    assert [c.chunk_id.split("-")[0] for c in report.conflicts[0].values] == ["1", "2"]


def _check(*chunks, terms=("압력",)):
    return ChunkConsistencyChecker().check(chunks, QueryMeta(measured_terms=terms))


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_conflict_report_does_not_depend_on_allowed_chunk_order(order):
    texts = ["허용 압력 100~150 kPa", "허용 압력 300 kPa"]
    report = _check(_chunk(1, "A", texts[order[0]]), _chunk(1, "A", texts[order[1]]),
                    _chunk(2, "B", "운전 압력 400 kPa"))
    # 400은 두 허용 한계를 모두 넘는다. 덜 어긴 쪽(300)과 400을 보고한다.
    assert tuple(c.value for c in report.conflicts[0].values) == (300.0, 400.0)


def test_value_inside_any_of_several_allowed_limits_passes():
    report = _check(_chunk(1, "A", "허용 압력 100~150 kPa"),
                    _chunk(1, "A", "허용 압력 300 kPa"),
                    _chunk(2, "B", "운전 압력 250 kPa"))
    assert report.passed


def test_same_document_operating_value_outside_its_own_allowed_limit_is_not_checked():
    report = _check(_chunk(1, "A", "허용 압력 100~150 kPa. 운전 압력 400 kPa"))
    assert report.passed


def test_single_located_operating_value_is_checked_against_same_location_limit():
    assert _result("흡입 허용 압력 100~150 kPa", "흡입 압력 200 kPa").reason is         AbstainReason.VALUE_CONFLICT
    assert _result("흡입 허용 압력 100~150 kPa", "토출 압력 200 kPa").passed


@pytest.mark.parametrize("operating,passed", [
    ("운전 압력 151 kPa", True),    # 1% 안(허용 150): 같은 값으로 본다
    ("운전 압력 153 kPa", False),
    ("운전 압력 99 kPa", True),     # 하한 100의 1% 안
    ("운전 압력 97 kPa", False),
])
def test_tolerance_of_one_percent_applies_at_both_limits(operating, passed):
    assert _result("허용 압력 100~150 kPa", operating).passed is passed


# ---- ISS-186 후속: 방향이 있는 한계(상한·하한)와 허용값끼리 비교 ----

def _reported(report):
    return tuple(c.value for c in report.conflicts[0].values)


@pytest.mark.parametrize("limit,operating,expected", [
    ("최대 압력 150 kPa", "운전 압력 100~180 kPa", (150.0, 180.0)),
    ("최대 허용 압력 1.0 MPa", "운전 압력 1.2 MPa", (1000.0, 1200.0)),
    ("허용 상한 압력 150 kPa", "운전 압력 160 kPa", (150.0, 160.0)),
    ("최대 토출 압력 300 kPa", "토출 압력 350 kPa", (300.0, 350.0)),
    ("최소 압력 50 kPa", "운전 압력 30~100 kPa", (50.0, 30.0)),
    ("최소 압력 50 kPa", "운전 압력 30~200 kPa", (50.0, 30.0)),
    ("흡입 허용 압력 50 kPa 이상", "흡입 압력 30 kPa", (50.0, 30.0)),
    ("압력 최대 150 kPa", "운전 압력 153 kPa", (150.0, 153.0)),
    ("최소 압력 100 kPa", "운전 압력 97 kPa", (100.0, 97.0)),
])
def test_upper_and_lower_limits_conflict_with_operating_values_outside(limit, operating, expected):
    for left, right in ((limit, operating), (operating, limit)):
        report = _result(left, right)
        assert report.reason is AbstainReason.VALUE_CONFLICT
        assert _reported(report) == expected


@pytest.mark.parametrize("limit,operating", [
    ("최대 압력 150 kPa", "운전 압력 100~150 kPa"),
    ("최대 압력 150 kPa", "운전 압력 151 kPa"),        # 1% 안
    ("최소 압력 100 kPa", "운전 압력 99 kPa"),         # 1% 안
    ("최대 압력 100~150 kPa", "운전 압력 200 kPa"),    # 구간은 한계로 쓰지 않는다
    ("최대 토출 압력 300 kPa", "흡입 압력 350 kPa"),   # 위치가 다르면 비교하지 않는다
    # 알려진 한계 L4: 위치 없는 한계는 위치 있는 운전값과 비교하지 않는다
    ("최대 압력 300 kPa", "토출 압력 350 kPa"),
    # 경보·차단 계열은 한계가 아니다
    ("압력 상한 경보 150 kPa", "운전 압력 160 kPa"),
    ("경보 압력 150 kPa", "운전 압력 160 kPa"),
    ("최대 압력 150 kPa", "운전 압력 120 kPa. 경보 압력 160 kPa"),
])
def test_upper_and_lower_limits_leave_compatible_documents_alone(limit, operating):
    for left, right in ((limit, operating), (operating, limit)):
        assert _result(left, right).passed


def test_upper_and_lower_limit_groups_are_combined_with_and():
    both = "최소 운전 압력 50 kPa, 최대 운전 압력 150 kPa"
    report = _result(both, "운전 압력 200 kPa")
    assert report.reason is AbstainReason.VALUE_CONFLICT and _reported(report) == (150.0, 200.0)
    report = _result(both, "운전 압력 30 kPa")
    assert report.reason is AbstainReason.VALUE_CONFLICT and _reported(report) == (50.0, 30.0)
    assert _result(both, "운전 압력 100 kPa").passed


def test_allowed_group_keeps_any_semantics_but_is_and_with_the_upper_group():
    assert _result("허용 압력 100~150 kPa. 최대 압력 140 kPa",
                   "운전 압력 145 kPa").reason is AbstainReason.VALUE_CONFLICT
    # 같은 묶음 안은 any: 허용 300(상한)이 50을 받아 주므로 통과(기존 동작 유지)
    assert _result("허용 압력 100~150 kPa. 허용 압력 300 kPa", "운전 압력 50 kPa").passed


def test_limits_of_other_documents_do_not_cover_each_other():
    # 문서 C의 느슨한 상한이 문서 B의 위반을 덮지 않는다
    report = _check(_chunk(1, "A", "운전 압력 100 kPa"),
                    _chunk(2, "B", "최대 압력 150 kPa"),
                    _chunk(3, "C", "최대 압력 150 kPa"))
    assert report.passed
    report = _check(_chunk(1, "A", "운전 압력 160 kPa"),
                    _chunk(2, "B", "최대 압력 150 kPa"),
                    _chunk(3, "C", "최대 압력 300 kPa"))
    assert report.reason is AbstainReason.VALUE_CONFLICT


def test_same_limit_values_are_reported_once_by_the_plain_comparison():
    report = _check(_chunk(1, "A", "최대 압력 150 kPa"),
                    _chunk(2, "B", "최대 압력 200 kPa. 운전 압력 250 kPa"))
    assert len(report.conflicts) == 1 and _reported(report) == (150.0, 200.0)


@pytest.mark.parametrize("left,right", [
    ("압력 하한 50 kPa 상한 150 kPa", "운전 압력 100 kPa"),
    ("압력 최소 50 kPa 최대 150 kPa", "운전 압력 100 kPa"),
])
def test_direction_word_before_the_next_value_belongs_to_that_value(left, right):
    assert _result(left, right).passed


def test_extractor_assigns_direction_words_to_the_following_value():
    from ondevice_rag.ragcore.safe.numeric_fact_extractor import NumericFactExtractor
    ex = NumericFactExtractor()

    def contexts(text):
        return [(f.value, f.context) for f in ex.extract_facts(text, ("압력",))]

    assert contexts("압력 하한 50 kPa 상한 150 kPa") == [(50.0, "하한"), (150.0, "상한")]
    assert contexts("압력 최소 50 kPa 최대 150 kPa") == [(50.0, "하한"), (150.0, "상한")]
    assert contexts("운전 압력 100 kPa 최대 150 kPa") == [(100.0, "운전값"), (150.0, "상한")]


@pytest.mark.parametrize("left,right,expected", [
    # 단일 허용값은 상한이므로 구간의 상한과 같아야 같은 값이다
    ("허용 압력 80~200 kPa", "허용 압력 150 kPa", (200.0, 150.0)),
    ("허용 압력 80~200 kPa", "허용 압력 80 kPa", (200.0, 80.0)),
])
def test_single_allowed_value_must_equal_the_interval_upper_end(left, right, expected):
    for a, b in ((left, right), (right, left)):
        report = _result(a, b)
        assert report.reason is AbstainReason.VALUE_CONFLICT
        assert set(_reported(report)) == set(expected)


@pytest.mark.parametrize("right", ["허용 압력 200 kPa", "허용 압력 199 kPa"])
def test_single_allowed_value_at_the_interval_upper_end_is_the_same_value(right):
    assert _result("허용 압력 80~200 kPa", right).passed


def test_operating_value_inside_interval_stays_equivalent():
    assert _result("운전 압력 120 kPa", "운전 압력 100~150 kPa").passed
