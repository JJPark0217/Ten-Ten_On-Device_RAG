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


# ---- ISS-193: 말로 쓴 범위('이상…이하'·'부터…까지'·'에서…사이'·'와…사이')도 '~' 범위와 같은 구간이다

def _facts(text, terms=("압력",)):
    from ondevice_rag.ragcore.safe.numeric_fact_extractor import NumericFactExtractor
    return NumericFactExtractor().extract_facts(text, terms)


@pytest.mark.parametrize("left,right", [
    # #64 뒤로 '범위'라는 말이 들어가면 두 끝값이 '범위' 단일값으로 남아 '~' 범위와 비교되지 않았다
    ("압력 범위 100 kPa 이상 200 kPa 이하", "압력 100~150 kPa"),
    ("운전 압력 범위 100 kPa 이상 200 kPa 이하", "운전 압력 범위 100~150 kPa"),
    ("사용 압력 범위는 100 kPa부터 200 kPa까지", "사용 압력 범위 100~150 kPa"),
    ("압력 범위 100 kPa 초과 200 kPa 미만", "압력 범위 100~150 kPa"),
    ("압력 범위는 100 kPa와 200 kPa 사이", "압력 범위 100~150 kPa"),
    ("압력 범위는 100 kPa에서 200 kPa 사이", "압력 범위 100~150 kPa"),
    # '범위'라는 말이 없어도 다른 범위끼리는 충돌이다(구간끼리 비교, main은 놓침)
    ("운전 압력 100 kPa 이상 150 kPa 이하", "운전 압력 100~200 kPa"),
    ("흡입 압력 100 kPa 이상 120 kPa 이하", "흡입 압력 100~200 kPa"),
    ("압력은 흡입측 100 kPa 이상 150 kPa 이하", "흡입 압력 100~200 kPa"),
    # 닫는 말 뒤에 말이 더 붙어도 구간이다
    ("압력은 100 kPa 이상 150 kPa 이하로 유지", "압력 100~200 kPa"),
    ("압력 100 kPa부터 150 kPa까지 유지", "압력 100~200 kPa"),
    ("운전 압력은 100 kPa에서 150 kPa까지이다", "운전 압력 100~200 kPa"),
    ("압력 100 kPa에서 150 kPa까지는 정상", "압력 100~200 kPa"),
    ("압력 100 kPa부터 150 kPa까지 운전", "압력 100~200 kPa"),
    ("압력 100 kPa부터 150 kPa까지 사용", "압력 100~200 kPa"),
    ("압력 100 kPa부터 150 kPa까지 (정상)", "압력 100~200 kPa"),
    # 앞 값의 '허용 오차'가 뒤 운전 범위를 허용 오차로 만들지 않는다
    ("압력 허용 오차 2 kPa 범위 100~150 kPa", "압력 범위 100~200 kPa"),
])
def test_spoken_range_is_compared_with_tilde_range(left, right):
    for a, b in ((left, right), (right, left)):
        assert _result(a, b).reason is AbstainReason.VALUE_CONFLICT


@pytest.mark.parametrize("left,right", [
    ("압력 범위 100 kPa 이상 150 kPa 이하", "압력 100~150 kPa"),
    ("사용 압력 범위는 100 kPa부터 150 kPa까지", "사용 압력 범위 100~150 kPa"),
    ("압력 범위는 100 kPa와 150 kPa 사이", "압력 범위 100~150 kPa"),
    ("운전 온도 10 °C 이상 40 °C 이하", "운전 온도 10~40 °C"),
    ("흡입 압력 100 kPa 이상 120 kPa 이하", "토출 압력 200 kPa"),
    # 구간 안의 운전 단일값은 같은 값(말로 쓴 범위도 '~' 범위와 같게)
    ("운전 압력 120 kPa", "운전 압력 100 kPa 이상 150 kPa 이하"),
    # 수식어가 라벨 뒤에 와도 같은 경보 구간이다
    ("압력 경보 150 kPa 이상 200 kPa 이하", "경보 압력 150~200 kPa"),
])
def test_spoken_range_equal_to_the_same_interval_passes(left, right):
    terms = ("온도",) if "온도" in left else ("압력",)
    for a, b in ((left, right), (right, left)):
        assert _result(a, b, terms=terms).passed


def test_operating_value_outside_a_spoken_range_conflicts():
    assert _result("운전 압력 180 kPa", "운전 압력 100 kPa 이상 150 kPa 이하").reason is AbstainReason.VALUE_CONFLICT


@pytest.mark.parametrize("operating,passed", [
    # 말로 쓴 허용 범위는 허용 구간이다: 운전 범위가 그 안이면 정상, 벗어나면 모순
    ("운전 압력 100~150 kPa", True),
    ("운전 압력 100~250 kPa", False),
    ("운전 압력 50 kPa", False),
])
def test_spoken_allowed_range_is_an_allowed_interval(operating, passed):
    report = _result("허용 압력 100 kPa 이상 200 kPa 이하", operating)
    assert report.passed is passed
    if not passed:
        assert report.reason is AbstainReason.VALUE_CONFLICT


def test_spoken_allowed_ranges_differing_from_each_other_conflict():
    assert _result("허용 압력 100 kPa 이상 200 kPa 이하", "허용 압력 80~200 kPa").reason is AbstainReason.VALUE_CONFLICT


@pytest.mark.parametrize("text,context", [
    ("압력 범위 100 kPa 이상 200 kPa 이하", "운전값/범위"),
    ("압력 경보 150 kPa 이상 200 kPa 이하", "경보값/범위"),
    ("흡입 압력 경보 150 kPa 이상 200 kPa 이하", "흡입/경보값/범위"),
    ("허용 압력 100 kPa 이상 200 kPa 이하", "허용값/범위"),
])
def test_spoken_range_endpoints_share_one_interval_and_context(text, context):
    facts = _facts(text)
    assert [f.context for f in facts] == [context, context]
    assert facts[0].range_id is not None and facts[0].range_id == facts[1].range_id


@pytest.mark.parametrize("text,terms", [
    # 두 번째 값에만 경보·차단·상한 같은 자기 수식어가 붙으면 구간이 아니라 따로 읽은 두 값이다(네 형태 모두)
    ("압력 150 kPa 이상 200 kPa 이하에서 경보", ("압력",)),
    ("압력 100 kPa 초과 150 kPa 미만에서 경보", ("압력",)),
    ("압력 100 kPa에서 150 kPa 사이에서 경보", ("압력",)),
    ("압력 100 kPa와 150 kPa 사이에서 경보", ("압력",)),
    ("압력 100 kPa부터 150 kPa 사이에서 경보", ("압력",)),
    ("압력 100 kPa에서 150 kPa 사이에서 차단", ("압력",)),
    ("압력이 100 kPa에서 150 kPa까지 오르면 차단", ("압력",)),
    ("압력 100 kPa 이상 최대 150 kPa 이하", ("압력",)),
    # 사이의 말과 뒤의 말이 짝으로 맞지 않으면 구간이 아니다
    ("압력 100 kPa 이상 150 kPa에서 운전", ("압력",)),
    ("압력 100 kPa 이상 150 kPa까지", ("압력",)),
    ("압력 100 kPa와 150 kPa까지 두 단계로 시험", ("압력",)),
    ("압력 100 kPa 이상 150 kPa에서 운전하고 200 kPa 이하에서 정지", ("압력",)),
    ("압력 100 kPa 이상에서 밸브를 열고 150 kPa 이하에서 닫는다", ("압력",)),
    ("하한 압력 50 kPa 이상, 상한 압력 150 kPa 이하", ("압력",)),
    # 단위가 다르면 구간이 아니다
    ("진동 2 mm/s 이상 50 Hz 이하", ("진동",)),
    # 값이 바뀌는 절차·변화 문장은 범위가 아니다('까지' 뒤 변화 동사), '사이클'의 '사이'는 닫는 말이 아니다
    ("압력을 100 kPa에서 150 kPa까지 올린다", ("압력",)),
    ("압력을 150 kPa에서 100 kPa까지 낮춘다", ("압력",)),
    ("압력을 100 kPa에서 150 kPa까지 올려 10 분간 유지한다", ("압력",)),
    ("압력이 100 kPa에서 150 kPa까지 상승하면 밸브를 연다", ("압력",)),
    ("기동 시 압력을 0 kPa에서 150 kPa까지 서서히 올린다", ("압력",)),
    ("온도를 20 °C에서 80 °C까지 가열한다", ("온도",)),
    ("온도가 20 °C에서 80 °C까지 올라가면 팬이 돈다", ("온도",)),
    # 활용형·한자어 동사·부사가 끼어도 절차 문장이다('까지' 뒤가 마디 끝이거나 정적인 말일 때만 범위)
    ("압력이 100 kPa에서 150 kPa까지 높아지면 밸브를 연다", ("압력",)),
    ("압력을 100 kPa에서 150 kPa까지 올렸다", ("압력",)),
    ("압력을 100 kPa에서 150 kPa까지 가압한다", ("압력",)),
    ("압력을 150 kPa에서 100 kPa까지 줄인다", ("압력",)),
    ("온도를 20 °C에서 80 °C까지 승온한다", ("온도",)),
    ("압력을 100 kPa에서 150 kPa까지 천천히 그리고 아주 조심스럽게 올린다", ("압력",)),
    ("온도를 80 °C에서 20 °C까지 냉각한다", ("온도",)),
    ("압력이 150 kPa에서 100 kPa까지 떨어지면 정상", ("압력",)),
    ("압력이 100 kPa에서 150 kPa까지 도달하면 밸브를 연다", ("압력",)),
    ("압력 100 kPa에서 150 kPa 사이클 10회", ("압력",)),
    ("압력 100 kPa와 150 kPa 사이클로 반복 시험", ("압력",)),
    # 한쪽 끝값이 라벨에서 너무 멀어 빠지면 짝을 짓지 않는다(남은 끝값이 혼자 구간이 되지 않게)
    ("압력은 펌프를 켠 뒤 충분히 안정된 상태가 되었을 때 100 kPa 이상 150 kPa 이하", ("압력",)),
    ("100 kPa 이상 150 kPa 이하를 유지해야 하는 장비의 정상 운전 시 압력", ("압력",)),
])
def test_values_that_only_look_like_a_spoken_range_stay_separate(text, terms):
    assert all(f.range_id is None for f in _facts(text, terms))


def test_second_value_with_its_own_alarm_qualifier_keeps_it():
    facts = _facts("압력 150 kPa 이상 200 kPa 이하에서 경보")
    assert facts[-1].value == 200.0 and facts[-1].context == "경보값"


@pytest.mark.parametrize("left,right", [
    # 절차 문장은 더 넓은 운전 범위와 충돌하지 않는다(main과 같음)
    ("압력을 100 kPa에서 150 kPa까지 올린다", "운전 압력 100~200 kPa"),
    ("온도를 20 °C에서 80 °C까지 가열한다", "운전 온도 10~90 °C"),
    # 한쪽 끝값만 남은 구간이 같은 값과 충돌하지 않는다
    ("압력은 펌프를 켠 뒤 충분히 안정된 상태가 되었을 때 100 kPa 이상 150 kPa 이하", "압력 100~150 kPa"),
    ("압력은 펌프를 켠 뒤 충분히 안정된 상태가 되었을 때 100 kPa 이상 150 kPa 이하", "압력 100 kPa"),
])
def test_sentences_that_are_not_ranges_do_not_create_new_conflicts(left, right):
    terms = ("온도",) if "온도" in left else ("압력",)
    for a, b in ((left, right), (right, left)):
        assert _result(a, b, terms=terms).passed


def test_range_right_endpoint_never_takes_another_measurements_context():
    """'~' 범위의 첫 끝값이 라벨에서 멀어 빠져도, 남은 끝값이 앞 문장의 다른 측정값(경보 온도) 맥락을 물려받지 않는다."""
    facts = _facts("경보 온도 80 °C. 100 kPa~150 kPa를 꾸준히 유지하도록 관리해야 하는 장비의 정상 운전 시 압력",
                   ("압력", "온도"))
    pressure = [f for f in facts if f.term == "압력"]
    assert pressure and all(f.context == "운전값/범위" for f in pressure)


@pytest.mark.parametrize("left,right", [
    # 상한·하한끼리는 짝을 짓지 않아 한계 검사(ISS-186)를 그대로 받는다(main과 같음)
    ("압력은 최소 100 kPa 이상 200 kPa 이하", "운전 압력 80 kPa"),
    ("압력 최대 150 kPa 이상 200 kPa 이하", "운전 압력 250 kPa"),
])
def test_spoken_upper_and_lower_limits_keep_the_limit_check(left, right):
    for a, b in ((left, right), (right, left)):
        assert _result(a, b).reason is AbstainReason.VALUE_CONFLICT


@pytest.mark.parametrize("tolerance", [
    "압력 허용 오차 -5 kPa 이상 +5 kPa 이하",
    "압력 허용 오차 -5~+5 kPa",
    # '허용 오차 범위'처럼 일반 '범위'가 값에 더 가까워도 허용 오차다
    "압력 허용 오차 범위 -5 kPa 이상 +5 kPa 이하",
    "압력 허용 오차 범위 -5~+5 kPa",
    "압력 허용 편차 범위 -5~+5 kPa",
    "압력 허용 오차의 범위 -5 kPa 이상 +5 kPa 이하",
    "압력 허용 오차의 범위 -5~+5 kPa",
    "압력 허용 오차(범위) -5~+5 kPa",
])
def test_tolerance_interval_is_not_an_operating_range(tolerance):
    for operating in ("운전 압력 100 kPa", "운전 압력 100~150 kPa"):
        for a, b in ((tolerance, operating), (operating, tolerance)):
            assert _result(a, b).passed
    facts = _facts(tolerance)
    assert [f.context for f in facts] == ["허용오차/범위", "허용오차/범위"]


def test_tolerance_intervals_differing_from_each_other_conflict():
    assert _result("압력 허용 오차 -5~+5 kPa", "압력 허용 오차 -2 kPa 이상 +2 kPa 이하").reason is AbstainReason.VALUE_CONFLICT


# ISS-153 N6 (#125 검토): 값 뒤에 상태를 쓰는 문장은 앞 값을 운전값으로 바꾸지 않는다.
@pytest.mark.parametrize("left,right", [
    ("압력 100 kPa 경보 150 kPa 정지", "정상 압력 120 kPa"),
    ("압력 100 kPa 경보 150 kPa 정지", "압력 100 kPa 경보, 150 kPa 정지"),
])
def test_states_after_values_do_not_create_operating_conflict(left, right):
    assert _result(left, right).passed


def test_temperature_trip_sentence_does_not_conflict_with_normal_value():
    assert _result("온도 80 °C 경보 90 °C 트립", "정상 온도 60 °C", terms=("온도",)).passed


def test_state_before_next_value_still_finds_real_operating_conflict():
    # 상태 앞 꼴('경보 150 kPa')은 옮겨지므로, 두 문서의 운전값 120과 100은 충돌이다.
    assert _result("정상 압력 120 kPa 경보 150 kPa", "정상 압력 100 kPa").reason is AbstainReason.VALUE_CONFLICT
