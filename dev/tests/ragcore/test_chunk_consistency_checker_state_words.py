"""문서 사이 수치 충돌: 정격값(ISS-195 ④), 두 값 사이 상태 낱말(ISS-153 N6), 말로 쓴 범위의 쉼표·'이고'(ISS-195 ①).

예전에는 아래 '충돌' 사례가 모두 통과해(진짜 충돌을 놓침) 다른 판의 값으로 답할 수 있었다.
"""
import pytest

from ondevice_rag.ragcore.analysis.rule_loader import default_rules_path, load_rules
from ondevice_rag.ragcore.domain.enums import AbstainReason
from ondevice_rag.ragcore.domain.objects import QueryMeta
from ondevice_rag.ragcore.safe.chunk_consistency_checker import ChunkConsistencyChecker
from ondevice_rag.ragcore.safe.numeric_fact_extractor import NumericFactExtractor
from .test_haoqian_hardening import _chunk


def _checkers():
    rules = load_rules(default_rules_path())
    return (ChunkConsistencyChecker(),
            ChunkConsistencyChecker(NumericFactExtractor(
                qualifier_groups=rules.get("numeric_qualifier_groups"))))


def _conflict(checker, left, right, term):
    report = checker.check((_chunk(1, "A", left), _chunk(2, "B", right)), QueryMeta(measured_terms=(term,)))
    return report.reason is AbstainReason.VALUE_CONFLICT


@pytest.mark.parametrize("left,right,term,conflict", [
    # ISS-195 ④: 정격 5가 운전값 묶음에 섞이면 B의 운전 5와 맞아 운전 4 대 5를 가린다
    ("정격 전류 5 A, 운전 전류 4 A", "운전 전류 5 A", "전류", True),
    ("운전 전류 4 A", "운전 전류 5 A", "전류", True),
    ("정격 전류 5 A", "운전 전류 4 A", "전류", False),
    ("정격 전류 5 A", "정격 전류 6 A", "전류", True),
    # ISS-153 N6: '압력 100 kPa 경보 150 kPa'의 100은 운전값
    ("압력 100 kPa 경보 150 kPa", "정상 압력 120 kPa", "압력", True),
    ("압력 100 kPa 경보 150 kPa", "압력 경보 100 kPa", "압력", True),
    ("압력 100 kPa 경보 150 kPa", "최대 압력 90 kPa", "압력", True),
    ("압력 100 kPa 경보 150 kPa", "정상 압력 100 kPa, 경보 압력 150 kPa", "압력", False),
    # 예전 시도(#124·#125)에서 거짓 충돌이 났던 짝: 다음 라벨 앞의 상태 낱말이 있어도 같은 값으로 읽는다
    ("압력 100 kPa 경보 150 kPa", "압력 100 kPa 경보 150 kPa 정지 온도 80 °C", "압력", False),
    ("압력 100 kPa 경보 150 kPa", "압력 100 kPa 경보 150 kPa 정지", "압력", False),
    ("압력 100 kPa 경보 150 kPa 정지됨", "정상 압력 100 kPa", "압력", False),
    # ISS-195 ①: 쉼표·'이고'로 이어 쓴 말 범위도 구간이다
    ("운전 압력 100 kPa 이상, 150 kPa 이하", "운전 압력 100~200 kPa", "압력", True),
    ("운전 압력은 100 kPa 이상이고 150 kPa 이하이다", "운전 압력 100~200 kPa", "압력", True),
    ("운전 압력 100 kPa 이상, 150 kPa 이하", "운전 압력 100~150 kPa", "압력", False),
    ("운전 압력은 100 kPa 이상이고 150 kPa 이하이다", "운전 압력 120 kPa", "압력", False),
    # ISS-228 A-1: 한쪽에 정격만, 다른 쪽에 수식어 없는 값만 있으면 '정격'을 빼고 적은 판일 수 있어 비교한다
    ("정격 전류 5 A", "전류 6 A", "전류", True),
    ("모터 정격 전류는 5 A이다.", "모터 전류는 6 A이다.", "전류", True),
    ("정격 전류 5 A", "전류 5 A", "전류", False),
    ("흡입 정격 압력 100 kPa", "흡입 압력 120 kPa", "압력", True),
    # '운전'을 밝힌 값이나 같은 문서의 운전값이 있으면 정격과 비교하지 않는다(정격과 운전값은 달라도 정상)
    ("정격 전류 5 A", "운전 전류 4 A", "전류", False),
    ("정격 전류 5 A, 운전 전류 4 A", "전류 4 A", "전류", False),
    ("정격 전류 5 A", "정격 전류 5 A, 전류 6 A", "전류", False),
    ("정격 전류 5 A", "전류 6 A를 넘으면 경보", "전류", False),
    ("정격 전류 5 A", "MEP-803A 전류 6 A", "전류", True),
    ("정격 전류 5 A", "전류: 6 A", "전류", True),
    # 한쪽 값이 다른 쪽에 다 들어 있으면 통과(단일값 집합 규칙)
    ("정격 전류 5 A, 정격 전류 6 A", "전류 6 A", "전류", False),
    # 사전에 없는 수식어·방향·허용 오차가 붙은 값은 '수식어 없는 값'이 아니다(정격과 비교하지 않음)
    ("정격 전류 5 A", "무부하 전류 2 A", "전류", False),
    ("정격 전압 380 V", "전원 전압 220 V", "전압", False),
    ("정격 전류 5 A", "전류 6 A 이하", "전류", False),
    ("정격 온도 40 °C", "주위 온도 40 °C, 베어링 온도 80 °C", "온도", False),
    ("정격 전류 5 A", "측정 전류 4.8 A", "전류", False),
    ("정격 전류 5 A", "전류 측정 결과 6 A", "전류", False),
    ("정격 전류 5 A", "기동 전류 30 A", "전류", False),
    ("정격 전류 5 A", "전류 6 A ±0.5 A", "전류", False),
    # ISS-228 B-1: 마지막 값에 조건으로 묶인 상태('시 정지', '에서 정지')는 그 값의 것이고 앞 값은 운전값이다
    ("압력 100 kPa 경보 150 kPa", "압력 100 kPa 경보 150 kPa 시 정지", "압력", False),
    ("압력 100 kPa 경보 150 kPa", "압력 100 kPa 경보 150 kPa에서 정지", "압력", False),
    ("압력 100 kPa 경보 150 kPa", "압력 100 kPa 경보 150 kPa 초과 시 정지", "압력", False),
    ("압력 100 kPa 경보 150 kPa", "압력 100 kPa 경보 150 kPa 시에는 정지", "압력", False),
    ("압력 100 kPa 경보 150 kPa", "압력 100 kPa 경보 150 kPa 시에 정지", "압력", False),
    ("정상 압력 120 kPa", "압력 100 kPa 경보 150 kPa 시 정지", "압력", True),
])
def test_state_words_and_ranges_between_documents(left, right, term, conflict):
    for checker in _checkers():
        assert _conflict(checker, left, right, term) is conflict
