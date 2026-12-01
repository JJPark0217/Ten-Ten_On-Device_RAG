"""규칙 v5: 장비 사전을 시연용 매뉴얼(PU-300 가압 펌프 유닛·GN-150 디젤 발전기·CP-220 공기압축기)로 바꾼 판.

측정 항목과 수치 상태 묶음은 v4와 같고, 위험 키워드·동의어는 v4에 더하기만 했다.
"""
from __future__ import annotations

from pathlib import Path

from ondevice_rag.ragcore.analysis.query_metadata_extractor import QueryMetadataExtractor
from ondevice_rag.ragcore.analysis.rule_loader import default_rules_path, load_rules

RULES = Path(__file__).resolve().parents[3] / "rules"
V4 = load_rules(RULES / "v4.json")
V5 = load_rules(RULES / "v5.json")


def test_rule_v5_is_the_default_and_keeps_v4_numeric_rules():
    assert default_rules_path().name == "v5.json" and V5["version"] == 5
    assert V5["measured_terms"] == V4["measured_terms"]
    assert V5["numeric_qualifier_groups"] == V4["numeric_qualifier_groups"]


def test_rule_v5_only_adds_risk_keywords_and_synonyms():
    for level in ("HIGH", "MEDIUM"):
        assert V5["risk_keywords"][level][:len(V4["risk_keywords"][level])] == V4["risk_keywords"][level]
    for word, aliases in V4["synonyms"].items():
        assert V5["synonyms"][word][:len(aliases)] == aliases, word


def test_rule_v5_equipment_resolves_demo_devices():
    assert set(V5["equipment"]) == {"PU-300", "GN-150", "CP-220"}
    extractor = QueryMetadataExtractor(V5["equipment"], V5["measured_terms"])
    assert extractor.extract("가압펌프 진동 정지 값").equipment == "PU-300"
    assert extractor.extract("발전기 냉각수 온도 경보는?").equipment == "GN-150"
    assert extractor.extract("CP 220 정격 전압").equipment == "CP-220"
    assert extractor.extract("PU-301 압력 경보").unknown_codes == ("PU-301",)
    assert extractor.extract("윤활유 교체 주기는?").equipment is None
