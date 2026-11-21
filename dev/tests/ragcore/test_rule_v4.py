"""규칙 v4(ISS-189): 시험·기동·설계 값, 효율점, 변화량, 계기·환경 범위, 경보·트립 상한을 한계·운전값 비교에서 가른다.

규칙 데이터(rules/v4.json)와 코드(numeric_fact_extractor의 우선순위)가 함께 바뀐다. 코드가 규칙보다 먼저 배포돼도(v3 규칙으로
돌 때) 오류 없이 예전 동작이고, 규칙이 코드보다 먼저 가면 새 그룹이 기본 우선순위(2)로 부분만 작동한다.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from ondevice_rag.ragcore.analysis.rule_loader import default_rules_path, latest_rules_path, load_rules
from ondevice_rag.ragcore.domain.enums import AbstainReason
from ondevice_rag.ragcore.domain.objects import QueryMeta
from ondevice_rag.ragcore.safe.chunk_consistency_checker import ChunkConsistencyChecker
from ondevice_rag.ragcore.safe.numeric_fact_extractor import NumericFactExtractor

from .test_haoqian_hardening import _chunk

RULES = Path(__file__).resolve().parents[3] / "rules"
# 배포된 판은 고치지 않는다(바뀌면 새 판으로 낸다). core.autocrlf 체크아웃의 CRLF는 LF로 맞춰 해시한다.
V3_SHA256 = "6a00409165e527cbbe115766f552ff5676870f8a0352a866ca19c71f98a70ec8"
V4_SHA256 = "ec04aa6a0d9cbebb2c8747414c2721f33c619a1cb81e671b84aab260ab6c5a6b"

V3 = load_rules(RULES / "v3.json")["numeric_qualifier_groups"]
V4 = load_rules(RULES / "v4.json")["numeric_qualifier_groups"]


def _sha(name: str) -> str:
    return hashlib.sha256((RULES / name).read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def contexts(text: str, term: str = "압력", groups=V4) -> list[str]:
    extractor = NumericFactExtractor(qualifier_groups=groups)
    return [fact.context for fact in extractor.extract_facts(text, (term,))]


def check(left: str, right: str, terms=("압력",), groups=V4):
    checker = ChunkConsistencyChecker(NumericFactExtractor(qualifier_groups=groups))
    return checker.check((_chunk(1, "A", left), _chunk(2, "B", right)), QueryMeta(measured_terms=terms))


# ------------------------------------------------------------ 규칙 파일

def test_published_rule_v3_and_v4_have_unchanged_bytes():
    assert _sha("v3.json") == V3_SHA256
    assert _sha("v4.json") == V4_SHA256


def test_rule_v4_extends_v3_without_touching_other_keys():
    v3, v4 = load_rules(RULES / "v3.json"), load_rules(RULES / "v4.json")
    assert (v3["version"], v4["version"]) == (3, 4)
    assert {k: v for k, v in v4.items() if k not in ("version", "numeric_qualifier_groups")} == \
        {k: v for k, v in v3.items() if k not in ("version", "numeric_qualifier_groups")}
    # v3의 모든 그룹이 그대로 있고(경보값·차단값은 복합어만 더함), 새 그룹이 있다
    for name, words in V3.items():
        assert V4[name][:len(words)] == words, name
    assert set(V4) - set(V3) == {"시험값", "기동값", "설계값", "효율점", "변화량", "계기범위"}
    assert V4["경보값"][len(V3["경보값"]):] == ["경보 상한", "경보 하한", "알람 상한", "알람 하한"]
    assert V4["차단값"][len(V3["차단값"]):] == ["트립 상한", "트립 하한", "차단 상한", "차단 하한"]
    assert V4["시험값"] == ["시험"] and V4["기동값"] == ["기동", "시동"] and V4["설계값"] == ["설계"]
    assert V4["효율점"] == ["최대 효율점", "최고 효율점", "효율점"]
    assert V4["변화량"] == ["강하", "상승", "손실", "차압"]
    assert V4["계기범위"] == ["계 범위", "계 눈금", "측정 범위", "보관", "주위", "외기"]


def test_latest_rules_path_picks_the_highest_numeric_version(tmp_path):
    for name in ("v1.json", "v2.json", "v9.json", "v10.json", "v4b.json", "v99b.json", "vv99.json", "v100.json.bak", "vX.json",
                 "v11.json.bak", "notes.json"):
        (tmp_path / name).write_text("{}", encoding="utf-8")
    assert latest_rules_path(tmp_path).name == "v10.json"          # 문자열 정렬이면 v9


def test_latest_rules_path_without_any_version_is_an_error(tmp_path):
    (tmp_path / "readme.txt").write_text("x", encoding="utf-8")
    with pytest.raises(FileNotFoundError):
        latest_rules_path(tmp_path)


def test_default_rules_path_is_the_repository_latest_version():
    assert default_rules_path() == latest_rules_path(RULES)
    assert default_rules_path().name == "v4.json"


def test_server_publishes_the_same_version_the_default_path_picks():
    from ondevice_rag.server.run import _latest_rule_source

    assert _latest_rule_source(RULES.parent) == default_rules_path()


# ------------------------------------------------------------ 분류

@pytest.mark.parametrize("text, term, expected", [
    ("시험 압력 450 kPa", "압력", "시험값"),
    ("내압 시험 압력 450 kPa", "압력", "시험값"),
    ("수압 시험 압력 450 kPa", "압력", "시험값"),
    ("기동 전류 30 A", "전류", "기동값"),
    ("설계 압력 300 kPa", "압력", "설계값"),
    ("최대 효율점 압력 150 kPa", "압력", "효율점"),
    ("허용 압력 강하 50 kPa", "압력", "변화량"),
    ("허용 온도 상승 40 °C", "온도", "변화량"),
    ("허용 전압 강하 5 V", "전압", "변화량"),
    ("경보 상한 압력 150 kPa", "압력", "경보값"),
    ("트립 상한 압력 200 kPa", "압력", "차단값"),
    ("압력 상한 경보 150 kPa", "압력", "경보값"),
])
def test_v4_classifies_the_new_contexts(text, term, expected):
    assert contexts(text, term) == [expected]


@pytest.mark.parametrize("text, term", [
    ("압력계 범위 0~1000 kPa", "압력"),
    ("보관 온도 -20~60 °C", "온도"),
    ("주위 온도 0~40 °C", "온도"),
])
def test_v4_instrument_and_environment_ranges_leave_the_operating_bundle(text, term):
    assert contexts(text, term) == ["계기범위/범위", "계기범위/범위"]


@pytest.mark.parametrize("text, expected", [
    # 미탐 방지: 안전 문구·가까운 운전 단어는 예전 분류를 지킨다
    ("경고: 최대 사용 압력 150 kPa", "상한"),
    ("최고 사용 압력 300 kPa", "상한"),
    ("기동 후 정상 운전 압력 150 kPa", "운전값"),
    ("시험 운전 압력 100 kPa", "운전값"),
    ("설계 운전 압력 300 kPa", "운전값"),          # 설계값은 가까운 운전 단어에 진다
    ("설계 정상 압력 300 kPa", "운전값"),
    # 변화량(우선순위 1)은 상한·경보(0)를 이기지 못한다
    ("최대 압력 상승 20 kPa", "상한"),
    ("경보 압력 상승 20 kPa", "경보값"),
    ("압력계가 150 kPa를 가리키면 정상", "운전값"),
])
def test_v4_keeps_the_old_classification_where_the_new_words_do_not_apply(text, expected):
    assert contexts(text) == [expected]


@pytest.mark.parametrize("text, term, expected", [
    # 알려진 한계(ISS-189 Q5, 설계서 12장 47번): 문장 모양이 좁아 받아들이는 미탐
    ("압력을 상승시켜 150 kPa로 운전", "압력", "변화량"),
    ("주위 온도가 높으면 운전 온도 80 °C", "온도", "계기범위"),
])
def test_known_limits_of_the_new_words(text, term, expected):
    assert contexts(text, term) == [expected]


def test_post_value_state_words_also_apply_to_new_groups():
    # '150 kPa에서 기동'처럼 값 뒤 상태 단어도 새 그룹을 본다(무해하지만 고정)
    assert contexts("압력 150 kPa에서 기동") == ["기동값"]


# ------------------------------------------------------------ 규칙 판과 코드 배포 순서

@pytest.mark.parametrize("text, term, v3_expected", [
    ("시험 압력 450 kPa", "압력", "운전값"),
    ("최대 효율점 압력 150 kPa", "압력", "상한"),
    ("허용 압력 강하 50 kPa", "압력", "허용값"),
    ("경보 상한 압력 150 kPa", "압력", "상한"),
])
def test_new_code_with_v3_rules_behaves_as_before(text, term, v3_expected):
    """코드가 규칙보다 먼저 배포된 구간: 새 그룹이 없으면 아무 영향이 없다."""
    assert contexts(text, term, groups=V3) == [v3_expected]


# ------------------------------------------------------------ 검사기: 새 그룹은 한계 비교에서 빠지고 진짜 모순은 남는다

@pytest.mark.parametrize("left, right", [
    ("최고 사용 압력 300 kPa", "수압 시험 압력 450 kPa"),
    ("허용 압력 150 kPa", "내압 시험 압력 300 kPa"),
    ("허용 압력 150 kPa", "설계 압력 300 kPa"),
    ("허용 압력 150 kPa", "압력계 범위 0~1000 kPa"),
    ("허용 압력 150 kPa", "최대 효율점 압력 300 kPa"),
    ("허용 압력 150 kPa", "필터 압력 강하 300 kPa"),
])
def test_v4_new_contexts_do_not_conflict_with_limits(left, right):
    for a, b in ((left, right), (right, left)):
        assert check(a, b).passed


def test_v4_instrument_range_of_temperature_does_not_conflict():
    assert check("허용 온도 0~40 °C", "보관 온도 -20~60 °C", terms=("온도",)).passed
    assert check("허용 온도 0~40 °C", "주위 온도 -20~60 °C", terms=("온도",)).passed


@pytest.mark.parametrize("left, right", [
    ("허용 압력 200 kPa", "운전 압력 250 kPa"),
    ("최대 압력 150 kPa", "운전 압력 180 kPa"),
    ("허용 압력 100~150 kPa", "운전 압력 100~200 kPa"),
])
def test_v4_still_catches_real_conflicts(left, right):
    for a, b in ((left, right), (right, left)):
        assert check(a, b).reason is AbstainReason.VALUE_CONFLICT


def test_v4_same_new_context_in_two_documents_is_still_compared():
    assert check("시험 압력 450 kPa", "시험 압력 500 kPa").reason is AbstainReason.VALUE_CONFLICT
    assert check("시험 압력 450 kPa", "시험 압력 450 kPa").passed
